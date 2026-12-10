from app.errors import Conflict, Missing
from app.inventory import change_number, rows_at_head, snapshot_digest
from app.jsoncodec import dump, integer, load
from app.policies import get
from app.postings import build


def active(db):
    row = db.execute("SELECT releases.* FROM releases JOIN live USING(generation)").fetchone()
    return dict(row) if row else None


def require_generation(db, expected):
    integer(expected, "expected_generation")
    current = active(db)
    observed = current["generation"] if current else 0
    if observed != expected:
        raise Conflict("Publication changed", details={"generation": observed})
    return current


def get_release(db, generation):
    integer(generation, "generation", 1)
    row = db.execute("SELECT * FROM releases WHERE generation=?", (generation,)).fetchone()
    if row is None:
        raise Missing("Release does not exist")
    return dict(row)


def all_releases(db):
    return [dict(row) for row in db.execute("SELECT * FROM releases ORDER BY generation DESC LIMIT 100")]


def _scope_water(db, scope):
    if not scope:
        return 0
    placeholders = ",".join("?" for _ in scope)
    row = db.execute(
        f"SELECT COALESCE(MAX(change_no),0) FROM changes WHERE document_id IN ({placeholders})",
        tuple(scope),
    ).fetchone()
    return row[0]


def materialized(db, generation):
    return [(row["document_id"], row["sequence"], load(row["body"])) for row in db.execute(
        "SELECT * FROM release_documents WHERE generation=? ORDER BY document_id", (generation,))]


def checked_snapshot(db, release):
    rows = materialized(db, release["generation"])
    if snapshot_digest(rows) != release["checksum"]:
        raise Conflict("Published snapshot does not match its checksum")
    return rows


def publish(db, revision, expected, actor, reason="publish", target=None, only=None):
    previous = require_generation(db, expected)
    get(db, revision)
    high_water = change_number(db)
    if target is None:
        head = rows_at_head(db)
        if only is None:
            records = head
        else:
            # 选择性补登：只有本组单据采用草稿头，其余单据沿用上一版快照。
            scope = set(only)
            template = checked_snapshot(db, previous) if previous else []
            merged = {key: (sequence, body) for key, sequence, body in template if key not in scope}
            for key, sequence, body in head:
                if key in scope:
                    merged[key] = (sequence, body)
            records = [(key, *merged[key]) for key in sorted(merged)]
            high_water = max(previous["high_water"] if previous else 0,
                             _scope_water(db, scope))
    else:
        template = checked_snapshot(db, get_release(db, target))
        current_by_id = {key: (seq, body) for key, seq, body in rows_at_head(db)}
        # A new value, ACL or withdrawal supersedes the historical value even during rollback.
        records = [(key, *current_by_id[key]) for key, _, _ in template if key in current_by_id]
    signature = snapshot_digest(records)
    if previous and reason == "publish" and only is None and all(
        previous[key] == value for key, value in
        (("checksum", signature), ("revision", revision), ("high_water", high_water))
    ):
        return previous
    generation = db.execute(
        "INSERT INTO releases(revision,parent,high_water,checksum,reason,actor) VALUES (?,?,?,?,?,?)",
        (revision, previous["generation"] if previous else None, high_water, signature, reason, actor)
    ).lastrowid
    db.executemany("INSERT INTO release_documents VALUES (?,?,?,?)",
                   [(generation, key, sequence, dump(body)) for key, sequence, body in records])
    build(db, generation, previous["generation"] if previous else None, records)
    db.execute("INSERT INTO live VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET generation=excluded.generation",
               (generation,))
    return get_release(db, generation)
