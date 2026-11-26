import sys
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from src.domain.dual import (  # noqa: E402
    BudgetExceeded,
    DualVerificationService,
    HandoffBlocked,
    SharedOrder,
    TrialInterrupted,
    minimum_change_ids,
)
from src.domain.fixtures import FIXTURES  # noqa: E402
from src.domain.tickets import ticket_rows  # noqa: E402


def t(tid, workshop, code, serial):
    return {"id": tid, "workshop": workshop, "code": code, "serial": serial}


class MinimumChangeTests(unittest.TestCase):
    def test_one_change_can_resolve_overlap_between_two_rules(self):
        tickets = [
            t("A", "间", "a", 1),
            t("B", "间", "b", 2),
            t("C", "间", "c", 3),
        ]
        primary_groups = {"a": "g1", "b": "g1"}
        standby_groups = {"b": "h2", "c": "h2"}
        primary = lambda ticket: primary_groups.get(ticket["code"], ticket["code"])
        standby = lambda ticket: standby_groups.get(ticket["code"], ticket["code"])
        changed = minimum_change_ids(tickets, primary, standby)
        self.assertEqual(changed, ["B"])

    def test_fixture_keeps_earliest_and_assigns_expected_second_alias(self):
        payload = next(item["payload"] for item in FIXTURES if item["code"] == "SET-1124-NORTH")
        tickets = ticket_rows(payload)
        order = SharedOrder.plan(
            tickets,
            6,
            primary_rule="utf8mb4_0900_ai_ci",
            standby_rule="utf8mb4_0900_as_ci",
            primary_version="ai-ci-v1",
            standby_version="as-ci-v1",
        )
        self.assertEqual(order.data["required_count"], 2)
        self.assertIn("N002", order.data["changed_ids"])
        self.assertIn("N004", order.data["changed_ids"])
        by_id = {item["ticket_id"]: item for item in order.data["items"]}
        self.assertEqual(by_id["N001"]["target_code"], "ÉCLAT-27")
        self.assertEqual(by_id["N002"]["target_code"], "R-N002-2")
        self.assertEqual(by_id["W001"]["target_code"], "eclat-27")


class RecoveryAndVersionTests(unittest.TestCase):
    def setUp(self):
        tickets = [
            t("A", "北间", "a", 1),
            t("B", "北间", "A", 2),
            t("C", "南间", "c", 3),
            t("D", "南间", "C", 4),
        ]
        self.order = SharedOrder.plan(
            tickets,
            6,
            primary_rule="utf8mb4_0900_ai_ci",
            standby_rule="utf8mb4_0900_as_cs",
            primary_version="p1",
            standby_version="s1",
        )

    def test_interrupted_side_resumes_and_other_verified_side_counts(self):
        calls = []

        def verifier(item, state, side):
            calls.append((side, item["ticket_id"]))
            return True

        with self.assertRaises(TrialInterrupted):
            self.order.verify_side("primary", verifier, fail_after=2)
        self.assertEqual(self.order.side_state("primary")["status"], "interrupted")
        checked = set(self.order.side_state("primary")["checked_ids"])
        self.assertEqual(len(checked), 2)

        # 另一边已经验讫；序列化/恢复后结论仍在。
        self.order.verify_side("standby", verifier)
        snapshot = self.order.snapshot()
        restored = SharedOrder.restore(snapshot)
        self.assertTrue(restored.is_side_valid("standby"))
        self.assertFalse(restored.is_side_valid("primary"))

        before = len(calls)
        restored.verify_side("primary", verifier)
        # 已检查的两张票不重复调用验证器。
        resumed_primary_calls = [call for call in calls[before:] if call[0] == "primary"]
        self.assertEqual(len(resumed_primary_calls), 2)
        self.assertTrue(restored.both_verified())
        document = restored.handoff_document()
        self.assertEqual(document["order_hash"], restored.data["order_hash"])

    def test_rule_update_invalidates_only_that_side(self):
        self.order.verify_side("primary")
        self.order.verify_side("standby")
        self.assertTrue(self.order.can_handoff())

        self.order.update_rule("primary", "p2")
        self.assertFalse(self.order.is_side_valid("primary"))
        self.assertTrue(self.order.is_side_valid("standby"))
        self.assertFalse(self.order.can_handoff())
        with self.assertRaises(HandoffBlocked):
            self.order.handoff_document()

        self.order.verify_side("primary", rule_version="p2")
        self.assertTrue(self.order.can_handoff())

    def test_budget_hold_blocks_verification_and_handoff(self):
        order = SharedOrder.plan(
            [t("A", "间", "a", 1), t("B", "间", "A", 2)],
            0,
            primary_rule="utf8mb4_0900_ai_ci",
            standby_rule="utf8mb4_0900_bin",
        )
        self.assertEqual(order.data["status"], "budget_hold")
        with self.assertRaises(BudgetExceeded):
            order.verify_side("primary")
        with self.assertRaises(HandoffBlocked):
            order.handoff_document()

    def test_service_persists_snapshot_between_sessions(self):
        service = DualVerificationService(
            primary_rule="utf8mb4_0900_ai_ci",
            standby_rule="utf8mb4_0900_bin",
        )
        created = service.create([t("A", "间", "a", 1), t("B", "间", "A", 2)], 6)
        oid = created.data["order_id"]
        with self.assertRaises(TrialInterrupted):
            service.verify(oid, "主库", fail_after=1)
        reloaded = service._loaded(oid)
        self.assertEqual(reloaded.side_state("primary")["status"], "interrupted")
        service.verify(oid, "primary")
        service.verify(oid, "备用库")
        document = service.handoff(oid)
        self.assertIn("digest", document)


if __name__ == "__main__":
    unittest.main(verbosity=2)
