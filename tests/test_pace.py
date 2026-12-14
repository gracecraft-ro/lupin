"""Tests for fleet-wide quota pacing and weekly targets in `pace.py`."""

import os
import random
import unittest
from unittest.mock import patch

from lupin import pace
from lupin.quota import QuotaDuration

HOUR_MS = 60 * 60 * 1000
MIN_MS = 60 * 1000
DAY_MS = 24 * HOUR_MS

_TARGET_ENV = patch.dict("os.environ")


def setUpModule():
    _TARGET_ENV.start()
    os.environ.pop(pace.WEEKLY_DAILY_TARGETS_SETTING, None)


def tearDownModule():
    _TARGET_ENV.stop()


def _row(provider, used_pct, resets_in_ms, duration=QuotaDuration.FIVE_HOURS, now_ms=0):
    return {
        "provider": provider,
        "duration": duration,
        "used_pct": used_pct,
        "resets_at": now_ms + resets_in_ms,
    }


class BlockedTests(unittest.TestCase):
    """Weekly targets grow with elapsed time; short windows use a 95% reserve.
    Other windows keep their three-hour grace; missing weekly resets block.
    """

    def test_under_95_percent_is_never_blocked(self):
        rows = [_row("openai", 94, 10 * HOUR_MS)]
        self.assertFalse(pace.blocked(rows, "openai", 0))

    def test_95_percent_with_just_over_3h_left_is_blocked(self):
        rows = [_row("openai", 95, 3 * HOUR_MS + MIN_MS)]
        self.assertTrue(pace.blocked(rows, "openai", 0))

    def test_95_percent_with_just_under_3h_left_is_not_blocked(self):
        rows = [_row("openai", 95, 3 * HOUR_MS - MIN_MS)]
        self.assertFalse(pace.blocked(rows, "openai", 0))

    def test_95_percent_with_exactly_3h_left_is_blocked(self):
        # Exact boundary falls on the conservative (blocked) side.
        rows = [_row("openai", 95, 3 * HOUR_MS)]
        self.assertTrue(pace.blocked(rows, "openai", 0))

    def test_100_percent_with_minutes_left_is_still_blocked(self):
        # The 3h exception only lifts the 95-100% reserve band -- it never
        # applies past 100%, which is always blocked.
        rows = [_row("openai", 100, MIN_MS)]
        self.assertTrue(pace.blocked(rows, "openai", 0))

    def test_100_percent_far_from_reset_is_blocked(self):
        rows = [_row("openai", 100, 10 * HOUR_MS)]
        self.assertTrue(pace.blocked(rows, "openai", 0))

    def test_any_blocked_window_blocks_the_whole_provider(self):
        rows = [
            _row("claude", 10, 10 * HOUR_MS, duration=QuotaDuration.FIVE_HOURS),
            _row("claude", 100, 10 * HOUR_MS, duration=QuotaDuration.WEEKLY),
        ]
        self.assertTrue(pace.blocked(rows, "claude", 0))

    def test_rows_with_no_usable_data_are_skipped_not_treated_as_0_percent(self):
        rows = [{"provider": "claude", "note": "quota unavailable"}]
        self.assertFalse(pace.blocked(rows, "claude", 0))

    def test_other_providers_rows_do_not_affect_this_provider(self):
        rows = [_row("openai", 100, MIN_MS)]
        self.assertFalse(pace.blocked(rows, "claude", 0))

    def test_claude_weekly_usage_above_90_percent_is_blocked_at_week_end(self):
        rows = [_row("claude", 91, 0, QuotaDuration.WEEKLY)]
        self.assertTrue(pace.blocked(rows, "claude", 0))

    def test_claude_weekly_usage_at_90_percent_is_allowed_at_week_end(self):
        rows = [_row("claude", 90, 0, QuotaDuration.WEEKLY)]
        self.assertFalse(pace.blocked(rows, "claude", 0))

    def test_claude_weekly_usage_at_90_percent_is_blocked_before_week_end(self):
        rows = [_row("claude", 90, 2 * HOUR_MS, QuotaDuration.WEEKLY)]
        self.assertTrue(pace.blocked(rows, "claude", 0))

    def test_weekly_target_tracks_elapsed_time_and_allows_exact_boundary(self):
        cases = [
            ("start", 7 * DAY_MS, 0),
            ("middle", 3.5 * DAY_MS, 45),
            ("end", 0, 90),
        ]
        for label, resets_in_ms, target in cases:
            with self.subTest(label=label):
                self.assertFalse(pace.blocked(
                    [_row("claude", target, resets_in_ms, QuotaDuration.WEEKLY)],
                    "claude",
                    0,
                ))
                if target:
                    self.assertFalse(pace.blocked(
                        [_row("claude", target - 0.1, resets_in_ms, QuotaDuration.WEEKLY)],
                        "claude",
                        0,
                    ))
                self.assertTrue(pace.blocked(
                    [_row("claude", target + 0.1, resets_in_ms, QuotaDuration.WEEKLY)],
                    "claude",
                    0,
                ))

    def test_provider_daily_target_overrides_default_rate(self):
        setting = pace.WEEKLY_DAILY_TARGETS_SETTING
        with patch.dict("os.environ", {setting: '{"claude": 12, "openai": 20}'}):
            self.assertFalse(pace.blocked(
                [_row("openai", 70, 3.5 * DAY_MS, QuotaDuration.WEEKLY)],
                "openai",
                0,
            ))
            self.assertTrue(pace.blocked(
                [_row("openai", 71, 3.5 * DAY_MS, QuotaDuration.WEEKLY)],
                "openai",
                0,
            ))
            self.assertTrue(pace.blocked(
                [_row("claude", 43, 3.5 * DAY_MS, QuotaDuration.WEEKLY)],
                "claude",
                0,
            ))

    def test_weekly_row_without_reset_fails_closed(self):
        rows = [{
            "provider": "claude",
            "duration": QuotaDuration.WEEKLY,
            "used_pct": 0,
            "resets_at": None,
        }]
        self.assertTrue(pace.blocked(rows, "claude", 0))
        self.assertIsNone(pace.headroom(rows, "claude", 0))

    def test_invalid_daily_target_configuration_is_rejected(self):
        setting = pace.WEEKLY_DAILY_TARGETS_SETTING
        for value in ("[]", '{"claude": 101}', '{"claude": true}', "not-json"):
            with self.subTest(value=value), patch.dict("os.environ", {setting: value}):
                with self.assertRaises(pace.PacingConfigError):
                    pace.weekly_daily_targets()


class EarliestResetTests(unittest.TestCase):
    def test_returns_the_minimum_across_providers_regardless_of_order(self):
        rows = [
            _row("claude", 100, 5 * HOUR_MS),
            _row("opencode-go", 100, 30 * MIN_MS),
            _row("openai", 100, 2 * HOUR_MS),
        ]
        # Pass providers in an order where the true minimum (opencode-go)
        # is checked last, confirming it's not "whichever was seen first".
        result = pace.earliest_reset(rows, ["claude", "openai", "opencode-go"], 0)
        self.assertEqual(result, 30 * MIN_MS)

    def test_ignores_an_unblocked_providers_window(self):
        rows = [
            _row("claude", 10, 5 * HOUR_MS),  # not blocked
            _row("openai", 100, 2 * HOUR_MS),  # blocked
        ]
        result = pace.earliest_reset(rows, ["claude", "openai"], 0)
        self.assertEqual(result, 2 * HOUR_MS)

    def test_no_blocked_candidates_returns_none(self):
        rows = [_row("claude", 10, 5 * HOUR_MS)]
        self.assertIsNone(pace.earliest_reset(rows, ["claude"], 0))

    def test_blocked_provider_with_no_resets_at_is_ignored(self):
        rows = [{"provider": "claude", "used_pct": 100, "resets_at": None}]
        self.assertIsNone(pace.earliest_reset(rows, ["claude"], 0))


def _acct(account, *args, **kwargs):
    return {**_row(*args, **kwargs), "account": account}


class AccountTests(unittest.TestCase):
    """A provider can have more than one account. `omp` picks the account,
    so only an all-accounts-blocked provider is blocked."""

    def test_one_blocked_account_does_not_block_the_provider(self):
        rows = [
            _acct("free", "openai", 100, 20 * 24 * HOUR_MS, duration=QuotaDuration.MONTHLY),
            _acct("plus", "openai", 1, 2 * HOUR_MS),
        ]
        self.assertFalse(pace.blocked(rows, "openai", 0))

    def test_provider_is_blocked_when_every_account_is_blocked(self):
        rows = [
            _acct("free", "openai", 100, 20 * 24 * HOUR_MS, duration=QuotaDuration.MONTHLY),
            _acct("plus", "openai", 100, 4 * HOUR_MS),
        ]
        self.assertTrue(pace.blocked(rows, "openai", 0))

    def test_a_blocked_window_still_blocks_its_own_account(self):
        # plus is fine on 5 hours but used up on 7 days, so plus is blocked.
        rows = [
            _acct("plus", "openai", 1, 2 * HOUR_MS),
            _acct("plus", "openai", 100, 50 * HOUR_MS, duration=QuotaDuration.WEEKLY),
        ]
        self.assertTrue(pace.blocked(rows, "openai", 0))

    def test_an_account_with_no_usable_rows_is_not_counted(self):
        rows = [
            _acct("free", "openai", 100, 4 * HOUR_MS),
            {"provider": "openai", "account": "plus", "note": "no usage"},
        ]
        self.assertTrue(pace.blocked(rows, "openai", 0))

class BlockReasonTests(unittest.TestCase):
    """`block_reasons()` gives the rule that blocks, with its numbers."""

    def test_weekly_pace_reason_gives_used_target_and_elapsed_time(self):
        rows = [_row("claude", 1, 7 * DAY_MS - HOUR_MS, QuotaDuration.WEEKLY)]
        self.assertEqual(
            pace.block_reasons(rows, "claude", 0),
            ["7 days: 1.00% used, over the 0.54% pace target (0.04 days elapsed, 12.86%/day)"],
        )

    def test_reason_numbers_stay_distinct_near_the_pace_target(self):
        elapsed_ms = 0.49 * 7 / 90 * DAY_MS
        rows = [_row("claude", 0.52, 7 * DAY_MS - elapsed_ms, QuotaDuration.WEEKLY)]
        self.assertEqual(
            pace.block_reasons(rows, "claude", 0),
            ["7 days: 0.52% used, over the 0.49% pace target (0.04 days elapsed, 12.86%/day)"],
        )

    def test_reason_shows_a_difference_of_hundredths_at_the_ceiling(self):
        rows = [_row("claude", 90.04, 0, QuotaDuration.WEEKLY)]
        self.assertEqual(
            pace.block_reasons(rows, "claude", 0),
            ["7 days: 90.04% used, over the 90.00% pace target (7.00 days elapsed, 12.86%/day)"],
        )

    def test_reserve_reason_never_prints_100_for_a_value_under_100(self):
        rows = [_row("openai", 99.996, 4 * HOUR_MS)]
        self.assertEqual(
            pace.block_reasons(rows, "openai", 0),
            ["5 hours: 99.996% used, reset in 4.0 h (blocked until 3 h before reset)"],
        )

    def test_reserve_reason_gives_used_and_hours_to_reset(self):
        rows = [_row("openai", 96, 4 * HOUR_MS)]
        self.assertEqual(
            pace.block_reasons(rows, "openai", 0),
            ["5 hours: 96.00% used, reset in 4.0 h (blocked until 3 h before reset)"],
        )

    def test_missing_weekly_row_gives_a_reason(self):
        rows = [_row("claude", 10, 2 * HOUR_MS)]
        self.assertEqual(
            pace.block_reasons(rows, "claude", 0),
            ["no 7 days window row, so the pace cannot be checked"],
        )

    def test_open_account_has_no_reason(self):
        rows = [
            _row("claude", 10, 2 * HOUR_MS),
            _row("claude", 10, 3.5 * DAY_MS, QuotaDuration.WEEKLY),
        ]
        self.assertEqual(pace.block_reasons(rows, "claude", 0), [])

    def test_a_reason_exists_exactly_when_the_account_is_blocked(self):
        cases = [
            [_row("claude", 1, 7 * DAY_MS - HOUR_MS, QuotaDuration.WEEKLY)],
            [_row("claude", 10, 3.5 * DAY_MS, QuotaDuration.WEEKLY)],
            [_row("claude", 91, 0, QuotaDuration.WEEKLY)],
            [{"provider": "claude", "duration": QuotaDuration.WEEKLY, "used_pct": 1, "resets_at": None}],
            [_row("claude", 10, 2 * HOUR_MS)],
            [_row("openai", 100, 2 * HOUR_MS)],
            [_row("openai", 96, 4 * HOUR_MS)],
            [_row("openai", 96, HOUR_MS)],
            [{"provider": "claude", "note": "quota unavailable"}],
        ]
        for rows in cases:
            with self.subTest(rows=rows):
                provider = rows[0]["provider"]
                self.assertEqual(
                    bool(pace.block_reasons(rows, provider, 0)),
                    pace.blocked(rows, provider, 0),
                )


class PctTextTests(unittest.TestCase):
    """`_pct_texts()` keeps reason numbers honest at any input."""

    def test_numbers_that_look_equal_at_two_decimals_stay_distinct(self):
        self.assertEqual(pace._pct_texts(0.52, 0.49), ["0.52", "0.49"])
        self.assertEqual(pace._pct_texts(90.001, 90), ["90.001", "90.000"])
        self.assertEqual(pace._pct_texts(0.001, 0.0), ["0.001", "0.000"])

    def test_value_under_100_never_prints_100(self):
        self.assertEqual(pace._pct_texts(99.996), ["99.996"])
        self.assertEqual(pace._pct_texts(99.99999999999999), ["99.99999999999999"])
        self.assertEqual(pace._pct_texts(100), ["100.00"])

    def test_tiny_values_fall_back_to_exact_text(self):
        self.assertEqual(pace._pct_texts(1e-20, 0.0), ["1e-20", "0.0"])

    def test_close_pairs_keep_their_order_and_differ(self):
        rng = random.Random(433)
        for _ in range(500):
            low = rng.uniform(0, 99)
            high = low + 10 ** -rng.randint(1, 14)
            with self.subTest(low=low, high=high):
                high_text, low_text = pace._pct_texts(high, low)
                self.assertNotEqual(high_text, low_text)
                self.assertGreater(float(high_text), float(low_text))
                self.assertLess(float(high_text), 100)


class HeadroomTests(unittest.TestCase):
    def test_one_account_uses_its_most_used_window(self):
        rows = [
            _row("claude", 30, 4 * HOUR_MS),
            _row("claude", 60, 50 * HOUR_MS, duration=QuotaDuration.WEEKLY),
        ]
        self.assertEqual(pace.headroom(rows, "claude", 0), 40)

    def test_best_open_account_wins(self):
        rows = [
            _acct("a", "openai", 70, 4 * HOUR_MS),
            _acct("b", "openai", 20, 4 * HOUR_MS),
        ]
        self.assertEqual(pace.headroom(rows, "openai", 0), 80)

    def test_a_blocked_account_never_sets_the_headroom(self):
        rows = [
            _acct("free", "openai", 100, 20 * 24 * HOUR_MS, duration=QuotaDuration.MONTHLY),
            _acct("plus", "openai", 10, 4 * HOUR_MS),
        ]
        self.assertEqual(pace.headroom(rows, "openai", 0), 90)

    def test_none_when_blocked_or_when_there_is_no_data(self):
        self.assertIsNone(pace.headroom([_row("claude", 100, 4 * HOUR_MS)], "claude", 0))
        self.assertIsNone(pace.headroom([], "claude", 0))
        self.assertIsNone(pace.headroom(
            [{"provider": "claude", "note": "no key"}], "claude", 0,
        ))


if __name__ == "__main__":
    unittest.main()
