"""交接单场景回归：按组待补账、先补建议、按组补登、同一版目录与性能门槛。

业务剧本：
- 甲组一张 90 分钟单，乙组三张 20 分钟单，各占一台仪器。
- 每登记一张就用故障单把目录回滚到四张单登记之前的版本，网上查不到新单，
  但按变更记录核出的“新增上线机时”仍从 90 变成 150。
- 翻看变更记录每页都带交接单；“待补单数/待补分钟”按组列；同单改多次按最后一次；
  已撤回的不占机时。
- 只够补一个组；先补机时多的组，另一组承担推迟场数与搁置分钟；两组补齐后写明已无待补单。
"""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app import handover, inventory, policies, releases
from app.access import Actor
from app.domain.contracts import POLICY
from app.errors import BusinessError, Conflict, Forbidden
from tests.support import CatalogCase, VIEWER


STAFF = Actor("shift-desk", "publisher")
CLERK = Actor("shift-clerk", "editor")

P95_LIMIT_MS = 40.0
SLOT_COUNT = 5000
BATCH = 2000


def ticket(slot, group, minutes, instrument="Rig-A", start=None):
    start = 0 if start is None else start
    return {"id": slot, "instrument": instrument, "start": start, "end": start + minutes,
            "group": group, "holders": ["powder"], "training": "xrd-level-one",
            "team": "public", "released": True, "sequence": 1}


def ingest(db, records, sequence=1):
    accepted = []
    for offset in range(0, len(records), BATCH):
        chunk = records[offset:offset + BATCH]
        accepted += inventory.ingest(
            db, [{"id": row["id"], "sequence": sequence, "record": row} for row in chunk]
        )["accepted"]
    return accepted


def publish(db, expected, actor="shift-seed"):
    revision = policies.stage(db, POLICY, actor)["revision"]
    return releases.publish(db, revision, expected, actor)


def pending_view(slip):
    return {group: count for group, count in slip["待补单数"].items() if count}


def percentile(samples, fraction):
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


FOUR = [ticket("XR-JIA-90", "甲组", 90, "Rig-A", 100),
        ticket("XR-YI-20A", "乙组", 20, "Rig-B", 300),
        ticket("XR-YI-20B", "乙组", 20, "Rig-C", 400),
        ticket("XR-YI-20C", "乙组", 20, "Rig-D", 500)]


class HandoverScenarioTests(CatalogCase):
    def baseline(self):
        return self.seed()

    def register(self, rows, sequence=1):
        with self.catalog.store.transaction(write=True) as db:
            return ingest(db, rows, sequence)

    def test_prompt_story_four_registrations_with_rollback_after_each(self):
        """甲组一张 90 分钟、乙组三张各 20 分钟；每登记一张就回滚到登记前。

        网上查不到新单，但按变更记录核出的新增机时是 90+60=150；交接单据此给出
        先补甲组、乙组推迟 3 场搁置 60 分钟。
        """
        baseline = self.seed()
        registrations = [("XR-JIA-90", "甲组", 90, "Rig-A"),
                         ("XR-YI-20A", "乙组", 20, "Rig-B"),
                         ("XR-YI-20B", "乙组", 20, "Rig-C"),
                         ("XR-YI-20C", "乙组", 20, "Rig-D")]
        for slot, group, minutes, instrument in registrations:
            self.register([ticket(slot, group, minutes, instrument, 100)])
            current = self.catalog.status()["generation"]
            self.edit("rollback", {"expected_generation": current, "target_generation": baseline},
                      f"fault-{slot}")
        # 线上仍查不到任何一张新单。
        query = {"start": 0, "end": 10080, "holder": "powder",
                 "training": ["xrd-level-one"], "duration": 5}
        online = {item["id"] for item in self.catalog.search(VIEWER, query)["items"]}
        self.assertFalse(online & {row[0] for row in registrations})
        # 变更记录能核出四张新单共 150 分钟。
        with self.catalog.store.transaction() as db:
            changes = db.execute("SELECT changes.body FROM changes WHERE document_id LIKE 'XR-JIA-90' "
                                 "OR document_id LIKE 'XR-YI-20%'").fetchall()
        total = sum(handover.ticket_minutes(__import__("app.jsoncodec", fromlist=["load"]).load(
            row["body"])) for row in changes)
        self.assertEqual(total, 150)
        slip = self.catalog.handover(STAFF)
        self.assertEqual(slip["待补分钟"]["甲组"], 90)
        self.assertEqual(slip["待补分钟"]["乙组"], 60)
        self.assertEqual(slip["先补组"], "甲组")
        self.assertEqual(slip["推迟场数"], 3)
        self.assertEqual(slip["搁置分钟"], 60)

    def test_shift_slip_counts_groups_and_recommends_the_bigger_recovery(self):
        baseline = self.seed()
        self.register(FOUR)
        slip = self.catalog.handover(STAFF)
        self.assertFalse(slip["本班已无待补单"])
        self.assertEqual(slip["generation"], baseline)
        self.assertEqual(pending_view(slip), {"乙组": 3, "甲组": 1})
        self.assertEqual(slip["待补分钟"]["乙组"], 60)
        self.assertEqual(slip["待补分钟"]["甲组"], 90)
        self.assertEqual(slip["待补合计"], {"单数": 4, "分钟": 150})
        # 机房想多追机时：先补 90 分钟的甲组；乙组承担 3 场、60 分钟。
        self.assertEqual(slip["先补组"], "甲组")
        self.assertEqual(slip["推迟场数"], 3)
        self.assertEqual(slip["搁置分钟"], 60)
        handover.verify_receipt(slip)

    def test_repeated_rollbacks_keep_the_pending_account(self):
        """每登记一张就回滚到登记前：网上查不到新单，交接账仍按草稿头核对。"""
        baseline = self.seed()
        groups = [("XR-JIA-90", "甲组", 90, "Rig-A"),
                  ("XR-YI-20A", "乙组", 20, "Rig-B"),
                  ("XR-YI-20B", "乙组", 20, "Rig-C")]
        seen = []
        for slot, group, minutes, instrument in groups:
            self.register([ticket(slot, group, minutes, instrument, 100)])
            slip = self.catalog.handover(STAFF)
            seen.append((slip["待补合计"]["单数"], slip["待补合计"]["分钟"]))
            live = self.catalog.status()["generation"]
            # 故障回滚到本班四张单登记之前的版本：新单不在线上，但仍在草稿头待补。
            self.edit("rollback", {"expected_generation": live, "target_generation": baseline},
                      f"fault-rollback-{slot}")
            self.assertNotIn(slot, {item["id"] for item in self.catalog.search(
                VIEWER, {"start": 0, "end": 10080, "holder": "powder",
                         "training": ["xrd-level-one"], "duration": 5}, )["items"]})
        self.assertEqual(seen, [(1, 90), (2, 110), (3, 130)])
        final = self.catalog.handover(STAFF)
        self.assertEqual(pending_view(final), {"甲组": 1, "乙组": 2})
        self.assertEqual(final["待补分钟"]["甲组"], 90)
        self.assertEqual(final["待补分钟"]["乙组"], 40)

    def test_last_registration_wins_and_withdrawn_does_not_hold_minutes(self):
        self.seed()
        self.register(FOUR)
        # 同一张单再登记一次，以最后一次 30 分钟为准。
        self.register([ticket("XR-JIA-90", "甲组", 30, "Rig-A", 100)], sequence=2)
        self.assertEqual(self.catalog.handover(STAFF)["待补分钟"]["甲组"], 30)
        # 撤回一张：不计单数、不占分钟。
        with self.catalog.store.transaction(write=True) as db:
            inventory.ingest(db, [{"id": "XR-YI-20C", "sequence": 2, "withdrawn": True}])
        slip = self.catalog.handover(STAFF)
        self.assertEqual(slip["待补单数"]["乙组"], 2)
        self.assertEqual(slip["待补分钟"]["乙组"], 40)
        self.assertEqual(slip["待补单数"]["甲组"], 1)
        # 改组后以最后一次登记的组为准，旧组不再背这张单。
        self.register([ticket("XR-YI-20A", "甲组", 20, "Rig-B", 300)], sequence=2)
        moved = self.catalog.handover(STAFF)
        self.assertEqual(pending_view(moved), {"甲组": 2, "乙组": 1})
        self.assertEqual(moved["待补分钟"]["甲组"], 50)
        self.assertEqual(moved["待补分钟"]["乙组"], 20)

    def test_backfill_one_group_publishes_all_its_pending_tickets_at_once(self):
        baseline = self.seed()
        self.register(FOUR)
        result = self.edit("backfill", {"group": "甲组", "expected_generation": baseline},
                           "backfill-jia")
        self.assertEqual(result["backfilled"], 1)
        self.assertEqual(result["tickets"], ["XR-JIA-90"])
        self.assertEqual(result["minutes"], 90)
        slip = result["handover"]
        self.assertEqual(slip["待补单数"]["甲组"], 0)
        self.assertEqual(slip["待补单数"]["乙组"], 3)
        self.assertEqual(slip["先补组"], "乙组")
        self.assertEqual(slip["推迟场数"], 0)
        self.assertEqual(slip["搁置分钟"], 0)
        # 线上确实只多了甲组那一张。
        query = {"start": 0, "end": 10080, "holder": "powder",
                 "training": ["xrd-level-one"], "duration": 5}
        ids = {item["id"] for item in self.catalog.search(VIEWER, query)["items"]}
        self.assertIn("XR-JIA-90", ids)
        self.assertNotIn("XR-YI-20A", ids)
        # 变更记录按内容核对：甲组那张已在线上，乙组三张仍是待补。
        page = self.catalog.deltas(STAFF, limit=100)
        flags = {row["id"]: row["after_publication"] for row in page["changes"]}
        self.assertFalse(flags["XR-JIA-90"])
        self.assertTrue(all(flags[key] for key in ("XR-YI-20A", "XR-YI-20B", "XR-YI-20C")))

    def test_backfill_both_groups_then_slip_states_there_is_nothing_pending(self):
        baseline = self.seed()
        self.register(FOUR)
        jia = self.edit("backfill", {"group": "甲组", "expected_generation": baseline}, "b1")
        yi = self.edit("backfill", {"group": "乙组", "expected_generation": jia["generation"]}, "b2")
        self.assertEqual(yi["backfilled"], 3)
        self.assertEqual(yi["handover"]["待补合计"], {"单数": 0, "分钟": 0})
        self.assertTrue(yi["handover"]["本班已无待补单"])
        self.assertEqual(yi["handover"]["message"], handover.CLEAR_MESSAGE)
        handover.verify_receipt(yi["handover"])

    def test_backfill_is_idempotent_and_retries_do_not_recount_minutes(self):
        baseline = self.seed()
        self.register([ticket("XR-JIA-90", "甲组", 90, "Rig-A", 100),
                       ticket("XR-YI-20A", "乙组", 20, "Rig-B", 300)])
        first = self.edit("backfill", {"group": "甲组", "expected_generation": baseline}, "same-key")
        retry = self.edit("backfill", {"group": "甲组", "expected_generation": baseline}, "same-key")
        self.assertEqual(retry, first)
        # 新键、带当前代数重复补登同一组：该组已无待补单，返回 0 且不换版。
        again = self.edit("backfill", {"group": "甲组", "expected_generation": first["generation"]},
                          "fresh-key")
        self.assertEqual(again["backfilled"], 0)
        self.assertEqual(again["generation"], first["generation"])
        with self.catalog.store.transaction() as db:
            head = releases.active(db)["generation"]
            all_releases = db.execute("SELECT COUNT(*) FROM releases").fetchone()[0]
        self.assertEqual(head, first["generation"])
        # 基线 + 一次补登 = 两次发布；同键重试与新键空操作都不再换版。
        self.assertEqual(all_releases, 2)

    def test_backfill_applies_only_that_groups_withdrawals(self):
        baseline = self.catalog.seed()
        self.register(FOUR)
        # 四张先全部上线，再在草稿里各撤一张：撤回尚未发布。
        live = self.edit("publish", {"expected_generation": self.catalog.status()["generation"],
                                     "revision": 1}, "publish-four")
        with self.catalog.store.transaction(write=True) as db:
            inventory.ingest(db, [{"id": "XR-JIA-90", "sequence": 2, "withdrawn": True}])
        with self.catalog.store.transaction(write=True) as db:
            inventory.ingest(db, [{"id": "XR-YI-20C", "sequence": 2, "withdrawn": True}])
        self.assertEqual(self.catalog.handover(STAFF)["待补合计"], {"单数": 0, "分钟": 0})
        result = self.edit("backfill", {"group": "甲组", "expected_generation": live["generation"]},
                           "b-withdraw")
        # 甲组一次发布把自己的撤回带上线；乙组那条撤回仍留在草稿里。
        self.assertEqual(result["withdrawn"], ["XR-JIA-90"])
        self.assertEqual(result["backfilled"], 0)
        query = {"start": 0, "end": 10080, "holder": "powder",
                 "training": ["xrd-level-one"], "duration": 5}
        ids = {item["id"] for item in self.catalog.search(VIEWER, query)["items"]}
        self.assertNotIn("XR-JIA-90", ids)
        self.assertIn("XR-YI-20C", ids)
        # 乙组补登后才把自己那条撤下。
        yi = self.edit("backfill", {"group": "乙组", "expected_generation": result["generation"]},
                       "b-withdraw-yi")
        self.assertEqual(yi["withdrawn"], ["XR-YI-20C"])
        ids = {item["id"] for item in self.catalog.search(VIEWER, query)["items"]}
        self.assertNotIn("XR-YI-20C", ids)

    def test_backfill_requires_publisher_and_known_group(self):
        baseline = self.seed()
        with self.assertRaises(Forbidden):
            self.edit("backfill", {"group": "甲组", "expected_generation": baseline},
                      "clerk-denied", actor=CLERK)
        with self.assertRaises(BusinessError):
            self.edit("backfill", {"group": "", "expected_generation": baseline}, "empty-group")
        clear = self.edit("backfill", {"group": "丙组", "expected_generation": baseline}, "no-group")
        self.assertEqual(clear["backfilled"], 0)

    def test_every_delta_page_carries_the_same_snapshot_slip(self):
        baseline = self.seed()
        self.register([ticket(f"XR-YI-020{chr(65 + index)}", "乙组", 20, f"Rig-{index % 4}")
                       for index in range(6)])
        self.register([ticket("XR-JIA-90", "甲组", 90, "Rig-A", 100)])
        first = self.catalog.deltas(STAFF, limit=2)
        second = self.catalog.deltas(STAFF, first["after"], first["ceiling"], 2)
        for page in (first, second):
            self.assertIn("handover", page)
            self.assertEqual(pending_view(page["handover"]), {"乙组": 6, "甲组": 1})
            self.assertEqual(page["handover"]["待补分钟"]["乙组"], 120)
            self.assertEqual(page["handover"]["待补分钟"]["甲组"], 90)
            self.assertEqual(page["handover"]["generation"], baseline)
        self.assertEqual(first["handover"]["receipt_checksum"],
                         second["handover"]["receipt_checksum"])
        handover.verify_receipt(first["handover"])

    def test_receipt_checksum_detects_tampering(self):
        self.seed()
        self.register([ticket("XR-YI-20A", "乙组", 20, "Rig-B", 300),
                       ticket("XR-JIA-90", "甲组", 90, "Rig-A", 100)])
        slip = self.catalog.handover(STAFF)
        tampered = dict(slip, 待补分钟={"甲组": 999, "乙组": 20})
        with self.assertRaises(BusinessError):
            handover.verify_receipt(tampered)
        missing = {key: value for key, value in slip.items() if key != "先补组"}
        with self.assertRaises(BusinessError):
            handover.verify_receipt(missing)
        handover.verify_receipt(slip)

    def test_tie_in_minutes_prefers_fewer_postponed_experiments(self):
        self.seed()
        # 机时相同（60 对 60）时，优先让另一个组少推迟几场实验。
        self.register([ticket("XR-YI-60", "乙组", 60, "Rig-B", 300)])
        self.register([ticket("XR-JIA-A", "甲组", 20, "Rig-A", 100)])
        self.register([ticket("XR-JIA-B", "甲组", 20, "Rig-C", 500)])
        self.register([ticket("XR-JIA-C", "甲组", 20, "Rig-D", 600)])
        slip = self.catalog.handover(STAFF)
        self.assertEqual(slip["待补分钟"]["乙组"], 60)
        self.assertEqual(slip["待补分钟"]["甲组"], 60)
        # 先补 3 张的甲组，留在乙组的只有 1 场；若先补乙组，甲组要推迟 3 场。
        self.assertEqual(slip["先补组"], "甲组")
        self.assertEqual(slip["推迟场数"], 1)
        self.assertEqual(slip["搁置分钟"], 60)


class HandoverConcurrencyAndLatencyTests(CatalogCase):
    def test_slip_matches_one_published_catalog_under_concurrent_batch_publish(self):
        generation = self.seed()
        rows = [ticket(f"XZ-{index:04d}", "甲组" if index % 2 else "乙组", 20,
                       f"Rig-{index % 4}") for index in range(200)]
        with self.catalog.store.transaction(write=True) as db:
            ingest(db, rows)
            first = releases.active(db)
        self.assertEqual(first["generation"], generation)
        gate = Barrier(4)
        slips, errors = [], []

        def read(_):
            gate.wait(timeout=10)
            for _ in range(5):
                try:
                    slips.append(self.catalog.handover(STAFF))
                except Exception as error:  # noqa: BLE001
                    errors.append(repr(error))

        def backfill():
            gate.wait(timeout=10)
            try:
                self.edit("backfill", {"group": "甲组", "expected_generation": first["generation"]},
                          "concurrent-backfill")
            except Conflict:
                pass

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(read, index) for index in range(3)] + [pool.submit(backfill)]
            for future in futures:
                future.result(timeout=30)
        self.assertFalse(errors, errors[:3])
        self.assertTrue(slips)
        with self.catalog.store.transaction() as db:
            checksums = {row["generation"]: row["checksum"]
                         for row in db.execute("SELECT generation,checksum FROM releases")}
        for slip in slips:
            # 同一张交接单内部的组别、单数、分钟与建议必须自洽且对应同一版目录。
            self.assertEqual(slip["待补合计"]["单数"], sum(slip["待补单数"].values()))
            self.assertEqual(slip["待补合计"]["分钟"], sum(slip["待补分钟"].values()))
            chosen = slip["先补组"]
            pending = {group: (count, slip["待补分钟"][group])
                       for group, count in slip["待补单数"].items() if count}
            self.assertEqual(chosen, handover.advise(pending)["先补组"])
            if chosen is not None:
                others = [group for group in slip["待补单数"] if group != chosen]
                self.assertEqual(slip["推迟场数"],
                                 sum(slip["待补单数"][group] for group in others))
                self.assertEqual(slip["搁置分钟"],
                                 sum(slip["待补分钟"][group] for group in others))
                self.assertEqual(pending[chosen][1], max(value for _, value in pending.values()))
            # 每张交接单的 generation 与 snapshot 都来自同一版线上目录。
            self.assertEqual(slip["snapshot"], checksums[slip["generation"]])
            handover.verify_receipt(slip)
        # 并发补登完成后，新开交接单应反映已补登的结果。
        final = self.catalog.handover(STAFF)
        self.assertEqual(final["generation"], first["generation"] + 1)
        self.assertEqual(pending_view(final), {"乙组": 100})
        self.assertEqual(final["待补分钟"]["乙组"], 2000)
        self.assertEqual(final["先补组"], "乙组")

    def test_four_concurrent_readers_see_p95_at_most_40ms_on_5000_tickets(self):
        generation = self.seed()
        rows = [ticket(f"XR-{index:05d}", "甲组" if index < 1500 else "乙组", 20 + index % 30,
                       f"Rig-{index % 4}") for index in range(SLOT_COUNT)]
        with self.catalog.store.transaction(write=True) as db:
            ingest(db, rows)
            publish(db, generation, "bench")
        workers, rounds = 4, 15
        gate = Barrier(workers)
        latencies = []

        def reader(_):
            gate.wait(timeout=10)
            for _ in range(rounds):
                started = time.perf_counter()
                self.catalog.deltas(STAFF, limit=25)
                latencies.append((time.perf_counter() - started) * 1000)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(reader, range(workers)))
        self.assertEqual(len(latencies), workers * rounds)
        p95 = percentile(latencies, 0.95)
        self.assertLessEqual(p95, P95_LIMIT_MS, f"p95={p95:.2f}ms samples={len(latencies)}")

    def test_heavy_group_backfill_publishes_in_one_generation(self):
        generation = self.seed()
        rows = [ticket(f"XB-{index:04d}", "甲组", 20, f"Rig-{index % 4}") for index in range(300)]
        with self.catalog.store.transaction(write=True) as db:
            ingest(db, rows)
            first = releases.active(db)
        result = self.edit("backfill", {"group": "甲组", "expected_generation": first["generation"]},
                           "bulk-backfill")
        self.assertEqual(result["backfilled"], 300)
        self.assertEqual(result["generation"], first["generation"] + 1)
        self.assertTrue(result["handover"]["本班已无待补单"])


class HandoverHttpAndCliTests(CatalogCase):
    def register(self, rows, sequence=1):
        with self.catalog.store.transaction(write=True) as db:
            return ingest(db, rows, sequence)

    TOKENS = {"handover-viewer-token-local-0001": Actor("http-viewer", "viewer"),
              "handover-editor-token-local-0002": Actor("http-clerk", "editor"),
              "handover-publisher-token-local-0003": Actor("http-lead", "publisher")}

    def test_http_handover_and_backfill_share_the_same_snapshot(self):
        import http.client
        import json
        from threading import Thread
        from app.http_api import create_server

        server = create_server(("127.0.0.1", 0), self.catalog, self.TOKENS)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(verb, path, token, body=None):
            headers = {"Authorization": f"Bearer {token}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
                headers["Idempotency-Key"] = "http-backfill-key"
            client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                client.request(verb, path, json.dumps(body) if body is not None else None, headers)
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()

        generation = self.seed()
        self.register(FOUR)
        status, slip = call("GET", "/v1/handover", "handover-editor-token-local-0002")
        self.assertEqual(status, 200)
        self.assertEqual(slip["待补单数"]["甲组"], 1)
        self.assertEqual(slip["待补单数"]["乙组"], 3)
        self.assertEqual(slip["先补组"], "甲组")
        status, _ = call("GET", "/v1/handover", "handover-viewer-token-local-0001")
        self.assertEqual(status, 403)
        status, denied = call("POST", "/v1/backfill", "handover-editor-token-local-0002",
                              {"group": "甲组", "expected_generation": generation})
        self.assertEqual(status, 403)
        status, result = call("POST", "/v1/backfill", "handover-publisher-token-local-0003",
                              {"group": "甲组", "expected_generation": generation})
        self.assertEqual(status, 200)
        self.assertEqual(result["backfilled"], 1)
        self.assertEqual(result["handover"]["待补单数"]["甲组"], 0)

    def test_cli_handover_prints_the_slip(self):
        import json
        import subprocess
        import sys

        self.seed()
        self.register(FOUR)
        result = subprocess.run([sys.executable, "-m", "app", "--db", str(self.database),
                                 "--role", "editor", "handover"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        slip = json.loads(result.stdout)
        self.assertEqual(slip["先补组"], "甲组")
        self.assertEqual(slip["待补合计"], {"单数": 4, "分钟": 150})
