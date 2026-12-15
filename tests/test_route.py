import copy
import itertools
import json
import os
import time
import unittest
from datetime import datetime, timezone
from importlib import resources
from unittest import mock

from lupin import route
from lupin.quota import QuotaDuration


def _route_with_prices(category, size, *, tiers=None, **kwargs):
    return route.route(category, size, tiers=tiers, **kwargs)


HOUR_MS = 60 * 60 * 1000
MIN_MS = 60 * 1000

_PROVIDERS = ("claude", "opencode-go", "openai")
_SIZES = ("size-xs", "size-s", "size-m", "size-l", "size-xl", "size-?")
_STATES = ("normal", "blocked", "surplus")


def _grid_rows(states):
    """quota_rows for one grid point: `states` gives each provider's state."""
    now_ms = time.time() * 1000
    rows = []
    for provider, state in zip(_PROVIDERS, states):
        if state == "blocked":
            rows.append({"provider": provider, "duration": QuotaDuration.FIVE_HOURS,
                         "used_pct": 100, "resets_at": now_ms + 10 * HOUR_MS})
        elif state == "surplus":
            rows.append({"provider": provider, "duration": QuotaDuration.FIVE_HOURS,
                         "used_pct": 10, "resets_at": now_ms + HOUR_MS})
    return rows


_TIERS = {
    "coding": {
        "tiers": {
            "tier0": [
                {"provider": "bmo", "effort": "low"},
                {"provider": "local", "effort": "low"},
            ],
            "tier1": [
                {"provider": "claude", "effort": "medium"},
                {"provider": "claude", "effort": "high"},
            ],
            "tier2": [
                {"provider": "claude", "effort": "high"},
                {"provider": "claude", "effort": "xhigh"},
            ],
        }
    },
    "frontend-ui": {
        "tiers": {
            "tier1": [{"provider": "claude", "effort": "high"}],
            "tier2": [
                {"provider": "claude", "effort": "high"},
                {"provider": "claude", "effort": "xhigh"},
            ],
        }
    },
    "translation": {
        "tiers": {
            "tier0": [{"provider": "local", "effort": "medium"}],
            "tier1": [{"provider": "claude", "effort": "medium"}],
            "tier2": [{"provider": "claude", "effort": "high"}],
        }
    },
    "cad-spatial": {
        "tiers": {
            # Mirrors cad-spatial's real shape in model-tiers.json: local is
            # listed first, bmo second -- the opposite order from "coding"/
            # "general". A bmo-dependency check that only looks at index 0
            # would miss this row entirely.
            "tier0": [
                {"provider": "local", "effort": "medium"},
                {"provider": "bmo", "effort": "medium"},
            ],
            "tier1": [{"provider": "claude", "effort": "high"}],
            "tier2": [{"provider": "claude", "effort": "high"}],
        }
    },
    "prose": {
        "tiers": {
            # tier2 lists opus and fable. Both run on the claude account.
            "tier1": [{"provider": "claude", "effort": "high"}],
            "tier2": [
                {"provider": "claude", "effort": "high"},
                {"provider": "claude", "effort": "high"},
            ],
        }
    },
}

# prose with a second account in tier2. The fallback tests inject this row.
_PROSE_OTHER_ACCOUNT = {
    "prose": {
        "tiers": {
            "tier0": [{"provider": "claude", "effort": "high"}],
            "tier1": [
                {"provider": "claude", "effort": "high"},
                {"provider": "opencode-go", "effort": "high"},
            ],
        }
    },
}


class RouteTests(unittest.TestCase):
    def test_unknown_category_raises_naming_the_valid_ones(self):
        with self.assertRaisesRegex(ValueError, "unknown category 'code'.*coding"):
            route.route("code", "size-m", tiers=_TIERS, quota_rows=[])

        # The packaged model-tiers.json has a "_comment" note key. It is not a category.
        with self.assertRaisesRegex(ValueError, "unknown category '_comment'") as caught:
            route.route("_comment", "size-m", quota_rows=[])
        self.assertNotIn("valid: _comment", str(caught.exception))

        with self.assertRaisesRegex(route.RouteInputError, "unknown size 'm'.*size-m"):
            route.route("coding", "m", tiers=_TIERS, quota_rows=[])

    def test_small_coding_issue_gets_tier0_bmo(self):
        result = route.route("coding", "size-xs", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier0", "provider": "bmo", "effort": "low"})

    def test_medium_coding_issue_gets_tier1_sonnet(self):
        result = route.route("coding", "size-m", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_large_coding_issue_stays_on_tier1(self):
        result = route.route("coding", "size-l", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_xl_coding_issue_stays_on_tier1(self):
        result = route.route("coding", "size-xl", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_translation_lookup_uses_its_own_row(self):
        result = route.route("translation", "size-xs", tiers=_TIERS, quota_rows=[])

        self.assertEqual(
            result, {"tier": "tier0", "provider": "local", "effort": "medium"}
        )

    def test_no_tier0_row_escalates_small_issue_to_tier1(self):
        # frontend-ui has no tier0 -- a small UI issue still lands on tier1,
        # not a KeyError and not a silent drop to a cheaper, nonexistent tier.
        result = route.route("frontend-ui", "size-xs", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "high"})

    def test_bmo_timeout_falls_back_to_tier1_not_local(self):
        # Small/mechanical coding issue would normally get bmo (tier0). A
        # timed-out bmo lock skips tier0 entirely and lands on tier1 Sonnet,
        # per #179 -- not on tier0's own local fallback entry.
        result = route.route(
            "coding", "size-xs", bmo_available=False, tiers=_TIERS, quota_rows=[]
        )

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_bmo_available_keeps_tier0_pick(self):
        result = route.route(
            "coding", "size-xs", bmo_available=True, tiers=_TIERS, quota_rows=[]
        )

        self.assertEqual(result, {"tier": "tier0", "provider": "bmo", "effort": "low"})

    def test_non_bmo_tier0_is_unaffected_by_bmo_availability(self):
        # translation's tier0 is local-only; a bmo timeout has nothing to do
        # with it, so it should not get bumped to tier1.
        result = route.route(
            "translation", "size-xs", bmo_available=False, tiers=_TIERS, quota_rows=[]
        )

        self.assertEqual(
            result, {"tier": "tier0", "provider": "local", "effort": "medium"}
        )

    def test_bmo_timeout_falls_back_even_when_bmo_is_not_tier0s_first_entry(self):
        # Regression for the index-0 bug: cad-spatial's tier0 lists local
        # first and bmo second. A check that only looked at row["tier0"][0]
        # would see "local:..." and wrongly conclude this row has no bmo
        # dependency, skipping the fallback and returning a bmo model
        # anyway. It must still fall back to tier1 here.
        result = route.route(
            "cad-spatial", "size-xs", bmo_available=False, tiers=_TIERS, quota_rows=[]
        )

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "high"})

    def test_bmo_timeout_does_not_return_bmo_after_provider_exclusions(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier0": [{"provider": "bmo", "effort": "low"}],
                    "tier1": [
                        {"provider": "claude", "effort": "medium"},
                        {"provider": "opencode-go", "effort": "medium"},
                        {"provider": "openai", "effort": "medium"},
                    ],
                }
            }
        }
        with self.assertRaisesRegex(route.RouteInputError, "no model"):
            route.route(
                "coding",
                "size-xs",
                bmo_available=False,
                tiers=tiers,
                quota_rows=[],
                excluded_providers=["claude", "opencode-go", "openai"],
            )


    def test_high_effort_primary_does_not_escalate_the_review(self):
        # The primary pass already ran at "high". The review still gets
        # tier1's base entry (medium), not the high-effort entry -- it
        # doesn't need to match, by design (#179 §4).
        result = route.route(
            "coding", "size-m", primary_effort="high", tiers=_TIERS, quota_rows=[]
        )

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_xhigh_effort_primary_does_not_escalate_the_review(self):
        result = route.route(
            "coding", "size-l", primary_effort="xhigh", tiers=_TIERS, quota_rows=[]
        )

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_unknown_size_defaults_to_tier1(self):
        # Unknown is the least certain case -- it gets the top tier, not
        # the cheapest. This was a bug (silently landed on tier1)
        # fixed independently of the tier0-widening question below.
        result = route.route("coding", "size-?", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_loads_the_real_model_tiers_json(self):
        # No injected tiers dict -- confirms the default path actually
        # resolves to the packaged model-tiers.json.
        result = route.route("coding", "size-m", quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "opencode-go", "effort": "high"})

    def test_excluded_providers_select_a_remaining_model(self):
        result = route.route(
            "coding",
            "size-m",
            excluded_providers={"claude", "opencode-go"},
            quota_rows=[],
        )

        self.assertEqual(result, {"tier": "tier1", "provider": "openai", "effort": "high"})

    def test_exclusions_use_lower_tiers_but_never_higher_tiers(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier0": [{"provider": "openai", "effort": "low"}],
                    "tier1": [{"provider": "claude", "effort": "medium"}],
                    "tier2": [{"provider": "openai", "effort": "high"}],
                }
            }
        }
        result = route.route(
            "coding", "size-m", tiers=tiers, excluded_providers={"claude"}, quota_rows=[]
        )

        self.assertEqual(result, {"tier": "tier0", "provider": "openai", "effort": "low"})

    def test_excluding_every_model_at_or_below_the_tier_fails(self):
        tiers = {"coding": {"tiers": {"tier1": [{"provider": "claude", "effort": "medium"}]}}}

        with self.assertRaisesRegex(route.RouteInputError, "no model .* remains"):
            route.route(
                "coding", "size-m", tiers=tiers, excluded_providers={"claude"}, quota_rows=[]
            )

    def test_unknown_excluded_provider_is_rejected(self):
        with self.assertRaisesRegex(route.RouteInputError, "unknown excluded provider"):
            route.route(
                "coding", "size-m", tiers=_TIERS, excluded_providers={"claudee"}, quota_rows=[]
            )

class ProviderForModelTests(unittest.TestCase):
    """Which quota provider a routed model runs on (issue #241)."""

    def test_the_codex_prefix_maps_to_the_openai_provider(self):
        # "openai-codex/" is the real prefix for the OpenAI (Codex)
        # subscription. It has to land on the "openai" provider, the name
        # quota.py tracks that account under.
        self.assertEqual(route.provider_for_model("openai-codex/gpt-6.1-sol"), "openai")
        self.assertEqual(route.provider_for_model("openai-codex/gpt-5.6-terra"), "openai")

    def test_the_openai_alias_maps_to_the_same_provider(self):
        self.assertEqual(route.provider_for_model("openai/gpt-6-luna"), "openai")


class RoutePacingTests(unittest.TestCase):
    """Exercise fleet-wide quota pacing through route's tier and fallback logic."""

    def setUp(self):
        env = mock.patch.dict("os.environ")
        env.start()
        os.environ.pop(route.pace.WEEKLY_DAILY_TARGETS_SETTING, None)
        self.addCleanup(env.stop)

    def _row(self, provider, used_pct, resets_in_ms, duration=QuotaDuration.FIVE_HOURS):
        # route() uses the real clock internally (it has no `now` override),
        # so fixtures here anchor `resets_at` to the real current time too.
        return {
            "provider": provider,
            "duration": duration,
            "used_pct": used_pct,
            "resets_at": time.time() * 1000 + resets_in_ms,
        }

    def test_blocked_provider_falls_back_to_next_tiers_other_provider(self):
        # The injected tier1 lists opus (claude) then opencode-go/glm-5.3.
        # Claude blocked -> falls to the opencode-go model, not a wait and not
        # a local/bmo model (prose's tier1 has no local/bmo entry anyway, but
        # this exercises the "other entry in the same tier" branch either
        # way).
        rows = [self._row("claude", 100, 10 * HOUR_MS)]
        result = _route_with_prices("prose", "size-l", tiers=_PROSE_OTHER_ACCOUNT, quota_rows=rows)

        self.assertEqual(result["provider"], "opencode-go")
        self.assertEqual(result["downgraded_from"], {"tier": "tier1", "provider": "claude", "effort": "high"})

    def test_a_codex_tier_entry_is_blocked_when_the_openai_quota_is_blocked(self):
        # "openai-codex/" models run on the OpenAI account, so a blocked
        # openai quota blocks them too. The pick must move off the codex
        # model instead of running it while the account is out of quota.
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [
                        {"provider": "openai", "effort": "high"},
                        {"provider": "claude", "effort": "high"},
                    ],
                }
            }
        }
        rows = [self._row("openai", 100, 10 * HOUR_MS)]
        result = _route_with_prices("coding", "size-l", tiers=tiers, quota_rows=rows)

        self.assertEqual(result["provider"], "claude")
        self.assertEqual(
            result["downgraded_from"],
            {"tier": "tier1", "provider": "openai", "effort": "high"},
        )

    def test_a_blocked_codex_tier_entry_waits_when_no_other_provider_is_open(self):
        # Every provider is blocked, so there is nothing to fall to. The
        # route reports a wait on the codex model. It must not hand back a
        # model it knows is blocked.
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [
                        {"provider": "openai", "effort": "high"},
                        {"provider": "claude", "effort": "high"},
                    ],
                }
            }
        }
        rows = [
            self._row("openai", 100, 10 * HOUR_MS),
            self._row("claude", 100, 10 * HOUR_MS),
        ]
        result = _route_with_prices("coding", "size-l", tiers=tiers, quota_rows=rows)

        self.assertEqual(result["provider"], "openai")
        self.assertNotIn("downgraded_from", result)
        self.assertIsNotNone(result["wait_seconds"])

    def test_fable_on_a_blocked_claude_account_is_not_a_fallback(self):
        # fable is served by the claude account, the same account as opus.
        # Claude blocked -> no other account to fall to. Route must report a
        # wait on opus. It must not return fable.
        rows = [self._row("claude", 100, 10 * HOUR_MS)]
        tiers = {
            "prose": {
                "tiers": {
                    "tier0": [{"provider": "claude", "effort": "high"}],
                    "tier1": [
                        {"provider": "claude", "effort": "high"},
                        {"provider": "claude", "effort": "high"},
                    ],
                }
            }
        }
        result = _route_with_prices("prose", "size-l", tiers=tiers, quota_rows=rows)

        self.assertEqual(result["provider"], "claude")
        self.assertNotIn("downgraded_from", result)
        self.assertIsNotNone(result["wait_seconds"])

    def test_quota_fallback_skips_excluded_providers(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [
                        {"provider": "claude", "effort": "medium"},
                        {"provider": "opencode-go", "effort": "high"},
                        {"provider": "openai", "effort": "medium"},
                    ]
                }
            }
        }
        rows = [self._row("claude", 100, 10 * HOUR_MS)]
        result = _route_with_prices(
            "coding",
            "size-m",
            tiers=tiers,
            quota_rows=rows,
            excluded_providers={"opencode-go"},
        )

        self.assertEqual(result["provider"], "openai")
        self.assertEqual(result["downgraded_from"], {"tier": "tier1", "provider": "claude", "effort": "medium"})

    def test_blocked_tier1_does_not_fall_back_to_a_tier2_on_the_same_blocked_account(self):
        # The bug this issue fixes: coding's tier1 (sonnet) and tier2 (opus)
        # are both "claude". A naive one-tier-down drop (the old
        # quota_exhausted behavior) would have landed on tier2's opus --
        # still claude, still blocked. The new fallback must recognize that
        # and keep searching instead of silently returning a blocked model.
        rows = [self._row("claude", 100, 10 * HOUR_MS)]
        result = _route_with_prices("coding", "size-m", tiers=_TIERS, quota_rows=rows)

        # coding has no other provider at any tier in this fixture -- every
        # candidate is claude, so route() must report a wait, not a model
        # it knows is still blocked.
        self.assertEqual(result["provider"], "claude")
        self.assertIn("wait_seconds", result)
        self.assertIsNotNone(result["wait_seconds"])

    def test_weekly_claude_quota_without_reset_is_still_blocked(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        rows = [{
            "provider": "claude",
            "duration": QuotaDuration.WEEKLY,
            "used_pct": 91,
            "resets_at": None,
        }]

        result = _route_with_prices("coding", "size-m", tiers=tiers, quota_rows=rows)

        self.assertEqual(result["provider"], "claude")
        self.assertEqual(result["reason"], "all allowed models are blocked by quota")
        self.assertIsNone(result["wait_seconds"])

    def test_weekly_claude_target_controls_route_at_midweek(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        allowed = route.route(
            "coding",
            "size-m",
            tiers=tiers,
            quota_rows=[self._row("claude", 45, 3.5 * 24 * HOUR_MS, QuotaDuration.WEEKLY)],
        )
        blocked = route.route(
            "coding",
            "size-m",
            tiers=tiers,
            quota_rows=[self._row("claude", 46, 3.5 * 24 * HOUR_MS, QuotaDuration.WEEKLY)],
        )

        self.assertEqual(allowed["provider"], "claude")
        self.assertEqual(blocked["reason"], "all allowed models are blocked by quota")

    def test_invalid_weekly_target_configuration_is_a_route_input_error(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        row = self._row("claude", 1, 3 * 24 * HOUR_MS, QuotaDuration.WEEKLY)
        with mock.patch.dict(
            "os.environ",
            {route.pace.WEEKLY_DAILY_TARGETS_SETTING: "[]"},
        ):
            with self.assertRaises(route.RouteInputError):
                route.route("coding", "size-m", tiers=tiers, quota_rows=[row])

    def test_route_blocks_claude_when_weekly_row_is_missing(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        row = self._row("claude", 1, 2 * HOUR_MS)

        result = route.route("coding", "size-m", tiers=tiers, quota_rows=[row])

        self.assertEqual(result["reason"], "all allowed models are blocked by quota")
        self.assertIsNone(result["wait_seconds"])

    def test_weekly_target_wait_reports_when_usage_catches_up(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        row = self._row("claude", 50, 3.5 * 24 * HOUR_MS, QuotaDuration.WEEKLY)

        result = route.route("coding", "size-m", tiers=tiers, quota_rows=[row])

        self.assertEqual(result["reason"], "all allowed models are blocked by quota")
        self.assertAlmostEqual(result["wait_seconds"], 9 * 60 * 60 + 20 * 60, delta=2)

    def test_weekly_target_wait_uses_the_earliest_blocked_window(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        rows = [
            self._row("claude", 50, 3.5 * 24 * HOUR_MS, QuotaDuration.WEEKLY),
            self._row("claude", 100, 4 * HOUR_MS),
        ]

        result = route.route("coding", "size-m", tiers=tiers, quota_rows=rows)

        self.assertAlmostEqual(result["wait_seconds"], 4 * 60 * 60, delta=2)

    def test_weekly_target_wait_is_bounded_by_reset_above_its_ceiling(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        reset_ms = 3.5 * 24 * HOUR_MS
        row = self._row("claude", 91, reset_ms, QuotaDuration.WEEKLY)

        result = route.route("coding", "size-m", tiers=tiers, quota_rows=[row])

        self.assertAlmostEqual(result["wait_seconds"], reset_ms / 1000, delta=2)

    def test_zero_weekly_target_waits_until_reset(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        reset_ms = 3.5 * 24 * HOUR_MS
        row = self._row("claude", 1, reset_ms, QuotaDuration.WEEKLY)
        with mock.patch.dict(
            "os.environ",
            {route.pace.WEEKLY_DAILY_TARGETS_SETTING: '{"claude": 0}'},
        ):
            result = route.route("coding", "size-m", tiers=tiers, quota_rows=[row])

        self.assertAlmostEqual(result["wait_seconds"], reset_ms / 1000, delta=2)

    def test_openai_short_window_does_not_require_a_weekly_row(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "openai", "effort": "high"}],
                }
            }
        }
        row = self._row("openai", 50, 2 * HOUR_MS)

        result = route.route("coding", "size-m", tiers=tiers, quota_rows=[row])

        self.assertEqual(result, {"tier": "tier1", "provider": "openai", "effort": "high"})

    def test_wait_reports_the_earliest_reset_among_everything_tried(self):
        rows = [
            self._row("claude", 100, 5 * HOUR_MS),
            self._row("opencode-go", 100, 20 * MIN_MS),
        ]
        result = _route_with_prices("prose", "size-l", tiers=_PROSE_OTHER_ACCOUNT, quota_rows=rows)

        # opus (claude) is blocked, falls to opencode-go/glm-5.3 -- also
        # blocked, resetting sooner than claude. The wait must reflect that
        # sooner reset, not claude's (seen first).
        self.assertAlmostEqual(result["wait_seconds"], 20 * 60, delta=2)

    def test_claude_weekly_over_90_uses_open_lower_tier_model(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier0": [{"provider": "openai", "effort": "high"}],
                    "tier1": [{"provider": "claude", "effort": "high"}],
                }
            }
        }
        rows = [
            self._row("claude", 91, 6 * 24 * HOUR_MS, QuotaDuration.WEEKLY),
            self._row("openai", 10, 6 * 24 * HOUR_MS, QuotaDuration.WEEKLY),
        ]

        result = _route_with_prices("coding", "size-l", tiers=tiers, quota_rows=rows)

        self.assertEqual(result["provider"], "openai")
        self.assertEqual(
            result["downgraded_from"], {"tier": "tier1", "provider": "claude", "effort": "high"}
        )

    def test_blocked_route_does_not_fall_back_to_a_higher_tier(self):
        tiers = {
            "coding": {
                "tiers": {
                    "tier1": [{"provider": "claude", "effort": "high"}],
                    "tier2": [{"provider": "opencode-go", "effort": "high"}],
                }
            }
        }
        rows = [
            self._row("claude", 100, 6 * 24 * HOUR_MS, QuotaDuration.WEEKLY),
            self._row("opencode-go", 10, 6 * 24 * HOUR_MS, QuotaDuration.WEEKLY),
        ]

        result = _route_with_prices("coding", "size-m", tiers=tiers, quota_rows=rows)

        self.assertEqual(result["provider"], "claude")
        self.assertIsNotNone(result["wait_seconds"])
        self.assertEqual(result["reason"], "all allowed models are blocked by quota")

    def test_does_not_fall_back_to_a_local_or_bmo_model_to_dodge_a_wait(self):
        # coding's tier0 is bmo/local, tier1 sonnet (claude), both blocked.
        # Decision 3 forbids landing on tier0 to avoid the wait.
        rows = [self._row("claude", 100, 3 * HOUR_MS)]
        result = _route_with_prices("coding", "size-m", tiers=_TIERS, quota_rows=rows)

        self.assertNotIn("bmo:", result["provider"])
        self.assertNotIn("local:", result["provider"])
        self.assertIsNotNone(result.get("wait_seconds"))

    def test_empty_quota_rows_is_a_no_op(self):
        result = route.route("coding", "size-m", tiers=_TIERS, quota_rows=[])

        self.assertEqual(result, {"tier": "tier1", "provider": "claude", "effort": "medium"})


_OPENAI_THEN_CLAUDE = {
    "coding": {
        "tiers": {
            "tier1": [{"provider": "openai", "effort": "high"}],
            "tier2": [{"provider": "claude", "effort": "high"}],
        }
    },
}

_OPENAI_LEAN_IN = {
    "coding": {
        "tiers": {
            "tier1": [{"provider": "openai", "effort": "high"}],
            "tier2": [{"provider": "openai", "effort": "high"}],
        }
    },
}


class RouteMultiAccountTests(unittest.TestCase):
    """One provider with two logins, for example a free and a paid OpenAI
    account. `omp` picks the login for each session, so route() treats the
    provider as blocked only when every login is blocked. test_pace.py
    covers the rules themselves.
    """

    def _row(self, account, used_pct, resets_in_ms, duration=QuotaDuration.FIVE_HOURS, provider="openai"):
        row = {
            "provider": provider,
            "duration": duration,
            "used_pct": used_pct,
            "resets_at": time.time() * 1000 + resets_in_ms,
        }
        if account:
            row["account"] = account
        return row

    def _free_used_up(self):
        return self._row("free", 100, 20 * 24 * HOUR_MS, QuotaDuration.MONTHLY)

    def test_a_used_up_login_does_not_move_the_pick_off_its_provider(self):
        rows = [self._free_used_up(), self._row("plus", 60, 4 * HOUR_MS)]
        result = _route_with_prices("coding", "size-m", tiers=_OPENAI_THEN_CLAUDE, quota_rows=rows)

        self.assertEqual(result, {"tier": "tier1", "provider": "openai", "effort": "high"})

    def test_every_login_blocked_defers_instead_of_upgrading(self):
        rows = [self._free_used_up(), self._row("plus", 100, 4 * HOUR_MS)]
        result = _route_with_prices("coding", "size-m", tiers=_OPENAI_THEN_CLAUDE, quota_rows=rows)

        self.assertEqual(result["provider"], "openai")
        self.assertEqual(result["reason"], "all allowed models are blocked by quota")
        self.assertIsNotNone(result["wait_seconds"])

    def test_wait_uses_the_soonest_reset_of_any_login(self):
        rows = [
            self._free_used_up(),
            self._row("plus", 100, 4 * HOUR_MS),
            self._row(None, 100, 10 * HOUR_MS, provider="claude"),
        ]
        result = _route_with_prices("coding", "size-m", tiers=_OPENAI_THEN_CLAUDE, quota_rows=rows)

        self.assertEqual(result["provider"], "openai")
        self.assertAlmostEqual(result["wait_seconds"], 4 * 60 * 60, delta=2)

if __name__ == "__main__":
    unittest.main()
