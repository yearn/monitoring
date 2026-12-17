"""Tests for recognizing duration arguments (utils/llm/durations.py)."""

import unittest

from utils.llm.durations import MAX_DURATION_SECONDS, duration_length, is_duration_param

SCHEDULE_BATCH = "scheduleBatch(address[],uint256[],bytes[],bytes32,bytes32,uint256)"


class TestIsDurationParam(unittest.TestCase):
    def test_known_signature_needs_no_name(self) -> None:
        self.assertTrue(is_duration_param(SCHEDULE_BATCH, 5, None, "uint256"))
        self.assertTrue(is_duration_param("updateDelay(uint256)", 0, None, "uint256"))

    def test_known_signature_other_index_is_not_a_duration(self) -> None:
        self.assertFalse(is_duration_param(SCHEDULE_BATCH, 1, None, "uint256[]"))

    def test_duration_words_in_any_name_style(self) -> None:
        for name in ("delay", "_minDelay", "MIN_DELAY", "rewardsDuration", "cooldownPeriod", "maxStaleness"):
            with self.subTest(name=name):
                self.assertTrue(is_duration_param("setX(uint256)", 0, name, "uint256"))

    def test_block_counts_and_timestamps_are_excluded(self) -> None:
        for name in ("votingDelay", "newVotingPeriod", "delayBlocks", "epochDuration", "periodFinish", "deadline"):
            with self.subTest(name=name):
                self.assertFalse(is_duration_param("setX(uint256)", 0, name, "uint256"))

    def test_only_scalar_uints_qualify(self) -> None:
        self.assertFalse(is_duration_param("setX(bytes32)", 0, "delay", "bytes32"))
        self.assertFalse(is_duration_param("setX(uint256[])", 0, "delays", "uint256[]"))
        self.assertFalse(is_duration_param("setX(int256)", 0, "delay", "int256"))

    def test_unnamed_unknown_call_is_not_a_duration(self) -> None:
        self.assertFalse(is_duration_param("setX(uint256)", 0, None, "uint256"))


class TestDurationLength(unittest.TestCase):
    def test_lengths(self) -> None:
        self.assertEqual(duration_length(86400), "1d")
        self.assertEqual(duration_length(2 * 86400 + 4 * 3600), "2d 4h")
        self.assertEqual(duration_length(5400), "1h 30m")
        self.assertEqual(duration_length(45), "45s")
        self.assertEqual(duration_length(0), "none")

    def test_sentinels_and_non_ints_get_no_length(self) -> None:
        self.assertEqual(duration_length(2**256 - 1), "")
        self.assertEqual(duration_length(MAX_DURATION_SECONDS + 1), "")
        self.assertEqual(duration_length(True), "")
        self.assertEqual(duration_length("86400"), "")


if __name__ == "__main__":
    unittest.main()
