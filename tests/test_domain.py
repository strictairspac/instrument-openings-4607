from unittest import TestCase

from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply

CONTEXT = {"actor": "demo-viewer", "role": "viewer", "generation": 1, "revision": 1}


class WorkflowTests(TestCase):
    def result(self, query, records=RECORDS, policy=POLICY):
        return evaluate(query, records, policy, CONTEXT)

    def test_live_change_recomputes_result(self):
        query = {'start': 80, 'end': 300, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 35}
        change = apply('withdraw_opening', {'slot': 'XR-1', 'sequence': 3, 'ticket': 'LAB-7005'}, RECORDS, POLICY, CONTEXT)
        by_id = {row["id"]: row for row in RECORDS}
        for record in change.get("changes", []):
            if record.get("withdrawn"):
                by_id.pop(record["id"], None)
            else:
                by_id[record["id"]] = record
        before = self.result(query)["items"]
        after = self.result(query, list(by_id.values()), change.get("policy", POLICY))["items"]
        key = lambda matches: matches[0]["id"] if matches else None
        self.assertEqual(key(after), 'XR-2')
        self.assertNotEqual(key(before), key(after))

    def test_overlap_is_one_unavailable_span(self):
        query = {'start': 80, 'end': 300, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 35}
        result = self.result(query)
        self.assertEqual(result["items"][0]["sample_start"], 180)

    def test_short_run_fits_earlier_gap(self):
        query = {'start': 80, 'end': 300, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 20}
        result = self.result(query)
        self.assertEqual(result["items"][0]["sample_start"], 110)

    def test_exact_duration_plus_setup_accepted(self):
        query = {'start': 80, 'end': 130, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 20}
        result = self.result(query)
        self.assertEqual(result["items"][0]["sample_end"], 130)

    def test_unqualified_team_training(self):
        query = {'start': 80, 'end': 300, 'holder': 'powder', 'training': [], 'duration': 35}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_different_array_holder_excluded(self):
        query = {'start': 80, 'end': 300, 'holder': 'thin-film', 'training': ['xrd-level-one'], 'duration': 35}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_malformed_range_not_coerced(self):
        query = {'start': 80, 'end': False, 'holder': 'powder', 'training': ['xrd-level-one'], 'duration': 35}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_irregular_label_rejected(self):
        query = {'start': 80, 'end': 300, 'holder': 'powder', 'training': ['PHD / xrd'], 'duration': 35}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_withdraw_requires_contiguous_sequence(self):
        payload = {'slot': 'XR-1', 'sequence': 4, 'ticket': 'LAB-7005'}
        with self.assertRaisesRegex(ValueError, '连续'):
            apply('withdraw_opening', payload, RECORDS, POLICY, CONTEXT)
