"""Inject regressions into a real result in memory. Run with a path to a measured JSON record."""
import argparse
from contextlib import redirect_stdout
import copy
import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compare
import memory
import nam


class RegressionChecks(unittest.TestCase):
    base = None

    def setUp(self):
        if self.base is None:
            self.skipTest("run test_policy.py with a measured JSON record")
        self.candidate = copy.deepcopy(self.base)

    def test_instruction_and_capacity_changes_are_advisory(self):
        series = self.candidate["nam"]["C4"]["counts"]["e1/32"]
        series[0] *= 2
        # Model a single 64-byte module alignment step even on a build at its limit.
        original = copy.deepcopy(self.base)
        original["memory"]["free"]["ITCM"] += 64
        result = compare.compare(original, self.candidate)
        self.assertCountEqual(result["warnings"], ["C4/e1/32", "ITCM"])
        self.assertFalse(result["audio_failures"])
        self.assertFalse(compare.compare(original, self.candidate, 100, 64)["warnings"])
        reverse = compare.compare(self.candidate, original)
        self.assertLess(reverse["instructions"]["C4/e1/32"]["percent"], 0)
        self.assertEqual(reverse["free"]["ITCM"], 64)

    def test_audio_change_fails_even_with_loose_thresholds(self):
        self.candidate["nam"]["A2"]["audio"]["e0/stream"] = "0" * 64
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "audio changed"):
                args = argparse.Namespace(warn_percent=100, warn_bytes=4096)
                compare.report(self.base, self.candidate, args, Path(tmp))
            self.assertIn("A2/e0/stream", (Path(tmp) / "comparison.md").read_text())

    def test_nonfinite_samples(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.assertRaisesRegex(ValueError, "non-finite"):
                nam._finite(struct.pack("<f", value), "injected")

    def test_incompatible_inputs(self):
        self.candidate["environment"]["unicorn"] = "different"
        with self.assertRaisesRegex(ValueError, "unicorn"):
            compare.compare(self.base, self.candidate)
        self.candidate["environment"] = self.base["environment"]
        self.candidate["nam"]["C2"]["counts"]["e0/32"].append(1)
        with self.assertRaisesRegex(ValueError, "sampling"):
            compare.compare(self.base, self.candidate)
        del self.candidate["nam"]["C3"]
        with self.assertRaisesRegex(ValueError, "fixtures"):
            compare.compare(self.base, self.candidate)

    def test_hard_memory_loss_and_overlapping_sections(self):
        self.candidate["memory"]["free"]["DTCM"] = -1
        with self.assertRaisesRegex(ValueError, "headroom"):
            compare.compare(self.base, self.candidate)
        with self.assertRaisesRegex(ValueError, "overlap"):
            memory.disjoint([(0, 64, ".vectors"), (60, 128, ".text")], "injected")

    def test_failed_or_changed_chain(self):
        steps = self.candidate["memory"]["chain"]["steps"]
        steps[-1]["state"] = 3
        with self.assertRaisesRegex(ValueError, "failed effect-chain"):
            compare.compare(self.base, self.candidate)
        steps[-1]["state"] = 2
        steps[-1]["type"] += 1
        with self.assertRaisesRegex(ValueError, "incompatible effect chains"):
            compare.compare(self.base, self.candidate)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("measurement", type=Path)
    RegressionChecks.base = compare.read(parser.parse_args().measurement)
    unittest.main(argv=[sys.argv[0]])
