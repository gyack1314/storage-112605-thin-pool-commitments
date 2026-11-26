"""薄置备块池核心语义与 JSONL 演练测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scenario_runner import ReplayEngine
from thinpool import OperationRejected, SyntheticBlockDevice, ThinPool


class GuaranteeTests(unittest.TestCase):
    def test_new_commitment_must_fit_physical_and_logical_limits(self):
        pool = ThinPool([0, 1, 2])
        pool.create_volume("a", 2, guarantee=2)

        # 物理上只剩一个未预留槽。
        with self.assertRaises(OperationRejected) as ctx:
            pool.create_volume("b", 5, guarantee=2)
        self.assertEqual(ctx.exception.code, "insufficient_physical_capacity")

        pool.create_volume("b", 5, guarantee=1)
        # 逻辑上只有 5 个未分配地址，但已有 1 个承诺；不能再加 5 个。
        with self.assertRaises(OperationRejected) as ctx:
            pool.change_guarantee("g", "b", 5)
        self.assertEqual(ctx.exception.code, "guarantee_exceeds_unallocated_addresses")

    def test_protected_commitment_is_owned_and_best_effort_cannot_touch_it(self):
        pool = ThinPool([0, 1])
        pool.create_volume("protected", 4, guarantee=1)
        pool.create_volume("bulk", 4, guarantee=0)

        result = pool.write("b1", "bulk", 0, "best")
        self.assertEqual(result["slot"], 1)  # 槽 0 已预留给 protected
        pool.ack_write("b1", 1, "stored")

        with self.assertRaises(OperationRejected) as ctx:
            pool.write("b2", "bulk", 1, "no-space")
        self.assertEqual(ctx.exception.code, "no_allocatable_block")

        protected = pool.write("p1", "protected", 0, "safe")
        self.assertEqual(protected["slot"], 0)
        self.assertTrue(protected["protected"])
        pool.ack_write("p1", 0, "stored")
        self.assertEqual(pool.read("protected", 0), "safe")

    def test_only_unused_commitments_move_and_recipient_logical_cap_is_enforced(self):
        pool = ThinPool([7, 8, 9, 10])
        pool.create_volume("a", 4, guarantee=2)
        pool.create_volume("b", 2, guarantee=1)
        pool.write("x", "a", 3, "pending")

        # 一个名额被未决写占用；只能移走另一个未用名额。
        with self.assertRaises(OperationRejected) as ctx:
            pool.move_commitment("m2", "a", "b", 2)
        self.assertEqual(ctx.exception.code, "source_has_insufficient_unused_commitments")

        moved = pool.move_commitment("m1", "a", "b", 1)
        self.assertEqual(moved["units"], 1)
        self.assertEqual(pool.inspect_volume("a")["unused_guarantees"], 0)
        self.assertEqual(pool.inspect_volume("b")["unused_guarantees"], 2)

        # b 的两个未分配地址已被两个承诺覆盖，不能再接收。
        with self.assertRaises(OperationRejected) as ctx:
            pool.move_commitment("m3", "a", "b", 1)
        self.assertEqual(ctx.exception.code, "source_has_insufficient_unused_commitments")

    def test_shrink_releases_commitment_held_by_removed_write(self):
        pool = ThinPool([0, 1, 2, 3])
        pool.create_volume("v", 4, guarantee=2)
        pool.write("old", "v", 3, "late")
        self.assertEqual(pool.inspect_volume("v")["unused_guarantees"], 1)

        result = pool.resize_volume("shrink", "v", 1)
        self.assertIn(result["erase_slots"], [[0]])
        report = pool.inspect_volume("v")
        # 两个承诺中只有一个还能用于唯一合法且未分配的偏移。
        self.assertEqual(report["unused_guarantees"], 1)
        self.assertEqual(report["unallocated_addresses"], 1)
        self.assertEqual(pool.slots[0]["state"], "erase_pending")

        pool.ack_write("old", 0, "stored")
        with self.assertRaises(OperationRejected):
            pool.read("v", 3)
        pool.ack_erase("shrink", 0, "done")

    def test_recipient_cap_blocks_transfer_even_when_source_has_two(self):
        pool = ThinPool([7, 8, 9, 10])
        pool.create_volume("a", 4, guarantee=2)
        pool.create_volume("b", 2, guarantee=1)
        with self.assertRaises(OperationRejected) as ctx:
            pool.move_commitment("transfer", "a", "b", 2)
        self.assertEqual(ctx.exception.code,
                         "recipient_would_exceed_unallocated_addresses")

    def test_shrink_releases_only_unusable_commitments(self):
        pool = ThinPool(range(6))
        pool.create_volume("v", 4, guarantee=3)
        pool.resize_volume("r", "v", 1)
        report = pool.inspect_volume("v")
        self.assertEqual(report["size"], 1)
        self.assertEqual(report["unallocated_addresses"], 1)
        self.assertEqual(report["unused_guarantees"], 1)


class WriteReceiptAndRestartTests(unittest.TestCase):
    def test_unknown_write_occupies_space_until_restarted_conclusion(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "pool.json"
            pool = ThinPool([0, 1])
            pool.save(state)

            pool = ThinPool.load(state)
            pool.create_volume("v", 2, guarantee=0)
            pool.write("w", "v", 0, "data")
            pool.ack_write("w", 0, "unknown")
            pool.save(state)

            restarted = ThinPool.load(state)
            report = restarted.inspect()["pool"]
            self.assertEqual(report["writing_slots"], [0])
            self.assertEqual(report["free"], [1])

            # 重复 unknown 不改变占用；之后 absent 才决定槽可复用。
            restarted.ack_write("w", 0, "unknown")
            restarted.ack_write("w", 0, "absent")
            self.assertIn(0, restarted.inspect()["pool"]["free"])
            again = restarted.write("w2", "v", 1, "reuse")
            self.assertEqual(again["slot"], 0)

    def test_protected_absent_returns_commitment_as_reserved_slot(self):
        pool = ThinPool([9])
        pool.create_volume("v", 1, guarantee=1)
        pool.write("w", "v", 0, "x")
        pool.ack_write("w", 9, "unknown")
        pool = pool.restart()
        pool.ack_write("w", 9, "absent")
        report = pool.inspect_volume("v")
        self.assertEqual(report["unused_guarantees"], 1)
        self.assertEqual(report["reserved_slots"], [9])
        self.assertIsNone(pool.read("v", 0))

    def test_duplicate_stored_receipt_is_idempotent(self):
        device = SyntheticBlockDevice([3])
        pool = ThinPool(device=device)
        pool.create_volume("v", 1, guarantee=1)
        pool.write("w", "v", 0, "hello")
        first = pool.ack_write("w", 3, "stored")
        second = pool.ack_write("w", 3, "stored")
        self.assertFalse(first.get("duplicate", False))
        self.assertTrue(second["duplicate"])
        self.assertEqual(pool.read("v", 0), "hello")
        self.assertEqual(device.read_media(3), "hello")
        self.assertEqual(pool.inspect_volume("v")["unused_guarantees"], 0)

    def test_overwrite_reuses_original_slot(self):
        pool = ThinPool([0])
        pool.create_volume("v", 2, guarantee=0)
        pool.write("w1", "v", 0, "old")
        pool.ack_write("w1", 0, "stored")
        before = pool.inspect()["pool"]["allocated_slots"]
        w2 = pool.write("w2", "v", 0, "new")
        self.assertEqual(w2["slot"], 0)
        pool.ack_write("w2", 0, "stored")
        self.assertEqual(pool.read("v", 0), "new")
        self.assertEqual(pool.inspect()["pool"]["allocated_slots"], before)


class ShrinkFenceTests(unittest.TestCase):
    def test_late_old_write_after_shrink_and_reextend_does_not_resurrect(self):
        pool = ThinPool([7, 8, 9, 10])
        pool.create_volume("station-a", 4, guarantee=2)
        pool.create_volume("station-b", 2, guarantee=1)
        pool.write("x", "station-a", 3, "obsolete")
        pool.ack_write("x", 7, "unknown")

        pool.resize_volume("lower", "station-a", 3)
        pool.resize_volume("raise", "station-a", 4)
        restarted = pool.restart()

        ack = restarted.ack_write("x", 7, "stored")
        self.assertFalse(ack["visible"])
        self.assertIsNone(restarted.read("station-a", 3))

        report = restarted.inspect_volume("station-a")
        self.assertEqual(report["erase_pending_slots"], [7])
        restarted.ack_erase("lower", 7, "done")
        self.assertIn(7, restarted.inspect()["pool"]["free"])
        self.assertIsNone(restarted.read("station-a", 3))

    def test_discard_erase_pending_slot_is_not_reused_before_done(self):
        pool = ThinPool([0, 1, 2])
        pool.create_volume("protected", 2, guarantee=2)
        pool.create_volume("bulk", 3, guarantee=0)
        pool.write("w", "protected", 0, "value")
        pool.ack_write("w", 0, "stored")
        pool.discard("d", "protected", 0, keep_guarantee=True)

        report = pool.inspect()["pool"]
        self.assertEqual(report["erase_pending_slots"], [0])
        # 另一个健康槽立即为继续有效的承诺背书，因此普通写仍不能挪用。
        self.assertEqual(report["free"], [])
        with self.assertRaises(OperationRejected):
            pool.write("y", "bulk", 0, "extra")

        pool.retire_slot(1)
        protected = pool.inspect_volume("protected")
        self.assertEqual(protected["gap"], 1)
        self.assertEqual(protected["erase_pending_slots"], [0])
        with self.assertRaises(OperationRejected) as ctx:
            pool.write("y", "bulk", 0, "extra")
        self.assertIn(ctx.exception.code,
                      {"no_allocatable_block", "unprotected_write_stopped_for_guarantee_gap"})

        pool.ack_erase("d", 0, "done")
        protected = pool.inspect_volume("protected")
        self.assertEqual(protected["gap"], 0)
        self.assertEqual(protected["reserved_slots"], [0, 2])


class EraseAndRetireTests(unittest.TestCase):
    def test_duplicate_erase_ack_does_not_release_reused_slot(self):
        pool = ThinPool([0])
        pool.create_volume("v", 1, guarantee=0)
        pool.write("w", "v", 0, "data")
        pool.ack_write("w", 0, "stored")
        pool.discard("d", "v", 0, keep_guarantee=False)
        pool.ack_erase("d", 0, "done")
        self.assertIn(0, pool.inspect()["pool"]["free"])

        pool.write("w2", "v", 0, "new")
        pool.ack_write("w2", 0, "stored")
        again = pool.ack_erase("d", 0, "done")
        self.assertTrue(again["duplicate"])
        slot = pool.slots[0]
        self.assertEqual(slot["state"], "allocated")
        self.assertEqual(pool.read("v", 0), "new")

    def test_erase_done_waits_for_unknown_write_conclusion(self):
        pool = ThinPool([0])
        pool.create_volume("v", 1, guarantee=0)
        pool.write("w", "v", 0, "data")
        pool.ack_write("w", 0, "unknown")
        pool.discard("d", "v", 0, keep_guarantee=False)

        pool.ack_erase("d", 0, "done")
        self.assertNotIn(0, pool.inspect()["pool"]["free"])
        volume = pool.inspect_volume("v")
        self.assertEqual(volume["erase_pending"], 0)
        self.assertEqual(volume["in_flight"], 1)
        self.assertEqual(volume["erase_done_waiting_write_slots"], [0])

        pool = pool.restart()
        pool.ack_write("w", 0, "stored")
        self.assertIn(0, pool.inspect()["pool"]["free"])

    def test_failed_erase_remains_unavailable_and_can_retry(self):
        pool = ThinPool([0, 1])
        pool.create_volume("v", 1, guarantee=0)
        pool.write("w", "v", 0, "data")
        pool.ack_write("w", 0, "stored")
        pool.discard("d", "v", 0, keep_guarantee=False)
        pool.ack_erase("d", 0, "failed")
        self.assertEqual(pool.slots[0]["state"], "erase_failed")
        self.assertNotIn(0, pool.inspect()["pool"]["free"])
        pool.retry_erase("d", 0)
        pool.ack_erase("d", 0, "done")
        self.assertIn(0, pool.inspect()["pool"]["free"])


class ScenarioReplayTests(unittest.TestCase):
    def inspect_reports(self, path: str):
        with tempfile.TemporaryDirectory() as td:
            engine = ReplayEngine(state_path=Path(td) / "state.json")
            outputs = engine.run_file(Path(__file__).with_name("examples") / path)
            inspections = [e["result"] for e in outputs if e["kind"] == "inspect"]
            reads = [e["result"] for e in outputs if e["kind"] == "read"]
            return outputs, inspections, reads

    def test_shrink_scenario_contract(self):
        outputs, inspections, reads = self.inspect_reports("shrink-before-late-write.jsonl")
        move = next(e for e in outputs if e["kind"] == "move")
        self.assertFalse(move["ok"])
        self.assertEqual(move["error"]["code"],
                         "recipient_would_exceed_unallocated_addresses")
        self.assertIsNone(reads[0]["text"])
        before_erase, after_erase = inspections
        self.assertEqual(before_erase["pool"]["erase_pending_slots"], [7])
        self.assertEqual(before_erase["volumes"]["station-a"]["gap"], 0)
        self.assertEqual(after_erase["pool"]["free"], [7])

    def test_retirement_scenario_contract(self):
        outputs, inspections, _ = self.inspect_reports("retirement-during-erase.jsonl")
        write = next(e for e in outputs if e["kind"] == "write" and not e["ok"])
        self.assertFalse(write["ok"])
        during, recovered = inspections
        self.assertEqual(during["pool"]["retired_slots"], [1])
        self.assertEqual(during["pool"]["erase_pending_slots"], [0])
        self.assertEqual(during["volumes"]["protected"]["gap"], 1)
        self.assertEqual(recovered["volumes"]["protected"]["gap"], 0)
        self.assertEqual(recovered["volumes"]["protected"]["reserved_slots"], [0, 2])


if __name__ == "__main__":
    unittest.main()
