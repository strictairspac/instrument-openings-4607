from app import deltas, feedback, handover, inventory, journal, observability, policies, release_checks, releases
from app.access import Actor
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import integer, load, object_value
import platform
from app.mutations import operate
from app.search import live_search


def _pending_rows(db, ids):
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    return [(row["id"], row["sequence"], load(row["body"])) for row in db.execute(
        f"SELECT id,sequence,body FROM documents WHERE id IN ({placeholders})", tuple(ids))]


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                handover.ensure_facts(db)
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def handover(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            handover.ensure_facts(db)
            current = releases.active(db)
            return handover.receipt(db, current)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    def backfill(self, db, actor, body):
        """按组把该组所有待补单一并发布上线，其余组维持现状。

        一次发布同时带上该组的新登记与撤回：有效单进入线上，草稿里已撤回的单
        也从线上撤下，该组因此彻底对齐；其他组即使有草稿变化也不会被顺带上线。
        """
        actor.require("publish")
        group = handover.validate_group(body)
        current = releases.require_generation(db, body.get("expected_generation"))
        if current is None:
            raise BusinessError("Publish a catalog before backfilling")
        effective, withdrawn = handover.group_status(db, group, current["generation"])
        ids = effective + withdrawn
        if not ids:
            return {"group": group, "backfilled": 0, "tickets": [], "minutes": 0,
                    "withdrawn": [], "generation": current["generation"],
                    "revision": current["revision"], "already_clear": True}
        released = releases.publish(db, current["revision"], current["generation"], actor.name,
                                    reason="backfill", only=ids)
        receipt = handover.receipt(db, released)
        return {"group": group, "backfilled": len(effective), "withdrawn": withdrawn,
                "tickets": effective,
                "minutes": sum(handover.ticket_minutes(row[2])
                               for row in _pending_rows(db, effective)),
                "generation": released["generation"], "revision": released["revision"],
                "handover": receipt}

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback", "backfill"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "backfill":
                    output = self.backfill(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items()
                                           if name not in {"response", "handover"}}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
