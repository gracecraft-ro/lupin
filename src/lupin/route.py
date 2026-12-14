"""Pick a {tier, provider, effort} for a (category, size) pair from model-tiers.json.

Moved from ghostbook.nix's hosts/jesus/loopgui/route.py (issue #203, part of
#198's plan) at source commit 12c007705e63b08c363062487195c8003d5347d3.
The tiers file comes from `LUPIN_MODEL_TIERS` when set. Otherwise, Lupin
uses the bundled resource.

`category`/`size` come from classify.classify() (issue #183). This looks up
the matching row in model-tiers.json (issue #182), turns size into a tier,
and applies three adjustments:

- bmo can cold-sleep for ~300s. A caller that already tried the bmo lock with
  a short timeout (~20-30s) and gave up passes bmo_available=False here. If
  tier0 has a bmo: entry, tier0 is skipped and tier1 is used -- no block
  (#179 research).
- A review call doesn't need to match the primary pass's effort. If the
  primary ran at high/xhigh, the review still gets the tier's base (lowest)
  effort, to ease pressure on shared quota (#179 §4).
- Quota is fleet-wide, not per-machine (every provider is one account shared
  by the whole fleet, confirmed in issue #36) -- so this is also where quota
  pacing happens, via `pace.py`. `_apply_pacing` uses window reserves,
  configured weekly targets, and safe quota fallback. Spare quota never moves
  a pick to a higher tier.

- `omlx/` models run on the Mac, which is off by default. Lupin picks one only
  for a tier0 size, and only when `/health` returns 200.

This module only decides; it never touches a lock, a scheduler, or a machine
itself.
"""

from __future__ import annotations

import functools
import http.client
import time
import urllib.request
from collections.abc import Callable

from . import pace
from . import model_tiers as tiers_config
from . import quota as quota_mod

# Size -> tier. size-xs and size-s use tier0. All other sizes use tier1, the
# top tier.
_SIZE_TO_TIER = {
    "size-xs": "tier0",
    "size-s": "tier0",
    "size-m": "tier1",
    "size-l": "tier1",
    "size-xl": "tier1",
    "size-?": "tier1",
}

_TIER_ORDER = tiers_config.TIER_ORDER

# The Mac's oMLX server. This request needs no key.
OMLX_HEALTH_URL = "https://omlx.in.human.tube/health"
OMLX_HEALTH_TIMEOUT_S = 3.0


def omlx_healthy() -> bool:
    """True only when the Mac's server answers 200 within the time limit."""
    try:
        with urllib.request.urlopen(OMLX_HEALTH_URL, timeout=OMLX_HEALTH_TIMEOUT_S) as reply:
            return reply.status == 200
    except (OSError, ValueError, http.client.HTTPException):
        return False


class RouteInputError(ValueError):
    """Invalid route input or model-tier configuration."""


def provider_for_model(model: str) -> str:
    """Map a model selector that a user typed to its quota provider.

    A selector is `PROVIDER/MODEL` or `bmo:MODEL`. A bare name has no
    provider, and is returned unchanged.
    """
    if model.startswith(("bmo:", "bmo/")):
        return "bmo"
    if model.startswith("local:"):
        return "local"
    prefix, slash, _ = model.partition("/")
    if not slash:
        return model
    return "openai" if prefix == "openai-codex" else prefix


def _load_tiers(source: str | None = None) -> dict:
    try:
        return tiers_config.load(source)
    except tiers_config.ModelTiersError as error:
        raise RouteInputError(str(error)) from error


def _resolve_tier(tiers: dict, tier: str) -> str:
    """Return `tier` if this category has it, else the next higher one.

    Some rows (frontend-ui) skip tier0 on purpose -- see the "note"
    field in model-tiers.json. Escalating up is the safe direction; there is
    no silent downgrade to a cheaper model the matrix didn't ask for.
    """
    for candidate in _TIER_ORDER[_TIER_ORDER.index(tier) :]:
        if candidate in tiers:
            return candidate
    raise KeyError(f"no tier at or above {tier!r} in this row")


def _fallback_entries(
    row: dict,
    tier: str,
    *,
    start_index: int = 1,
    excluded_providers: frozenset[str] | set[str] = frozenset(),
) -> list[tuple[str, dict]]:
    """(tier, entry) pairs route() can try after `tier`'s selected entry.

    Order: the rest of `tier`'s list first, then lower tiers (nearest
    first). A higher tier is not a fallback. Skip bmo:, local:, and omlx/
    entries so a blocked cloud provider waits for its reset rather than quietly
    using a free local model.
    """
    tier_index = _TIER_ORDER.index(tier)
    tier_walk = (tier,) + tuple(reversed(_TIER_ORDER[:tier_index]))
    entries = []
    for candidate_tier in tier_walk:
        if candidate_tier not in row:
            continue
        candidate_entries = (
            row[candidate_tier][start_index:]
            if candidate_tier == tier else row[candidate_tier]
        )
        for entry in candidate_entries:
            if entry["provider"] in excluded_providers:
                continue
            if entry["provider"] in ("bmo", "local", "omlx"):
                continue
            entries.append((candidate_tier, entry))
    return entries


def _initial_entry(
    row: dict,
    tier: str,
    excluded_providers: frozenset[str],
    *,
    bmo_available: bool = True,
    omlx_usable: Callable[[], bool],
) -> tuple[str, int, dict] | None:
    """First allowed entry in `tier`, or the nearest lower tier.

    An `omlx/` entry is allowed only if `tier` is tier0 and the Mac is usable.
    """
    tier_index = _TIER_ORDER.index(tier)
    tier_walk = (tier,) + tuple(reversed(_TIER_ORDER[:tier_index]))
    for candidate_tier in tier_walk:
        for index, entry in enumerate(row.get(candidate_tier, [])):
            if entry["provider"] in excluded_providers:
                continue
            if not bmo_available and entry["provider"] == "bmo":
                continue
            if entry["provider"] == "omlx" and not (
                tier == "tier0" and omlx_usable()
            ):
                continue
            return candidate_tier, index, entry
    return None



def _apply_pacing(
    row: dict,
    tier: str,
    quota_rows: list[dict],
    weekly_targets: dict[str, float] | None,
    excluded_providers: frozenset[str] = frozenset(),
    *,
    bmo_available: bool = True,
    omlx_usable: Callable[[], bool],
) -> dict:
    """Apply quota pacing and safe fallback rules.

    Weekly targets use elapsed time since the quota window's reset.
    Returns `{"tier", "provider", "effort"}`. It adds `"downgraded_from"` when
    it moves off a blocked pick. It adds `wait_seconds` and `reason` when no
    allowed provider has quota. The caller must not run a deferred pick.
    """
    selected = _initial_entry(
        row, tier, excluded_providers,
        bmo_available=bmo_available, omlx_usable=omlx_usable,
    )
    if selected is None:
        providers = ", ".join(sorted(excluded_providers))
        raise RouteInputError(
            f"no model in {tier!r} or a lower tier remains after excluding "
            f"provider(s): {providers}"
        )
    choice_tier, choice_index, choice = selected
    if not quota_rows:
        return {"tier": choice_tier, "provider": choice["provider"], "effort": choice["effort"]}

    now_ms = time.time() * 1000
    provider = choice["provider"]
    is_blocked = pace.blocked(
        quota_rows, provider, now_ms, weekly_targets=weekly_targets
    )

    if not is_blocked:
        return {"tier": choice_tier, "provider": choice["provider"], "effort": choice["effort"]}

    blocked_choice = {
        "tier": choice_tier, "provider": choice["provider"], "effort": choice["effort"],
    }
    fallback_entries = _fallback_entries(
        row,
        choice_tier,
        start_index=choice_index + 1,
        excluded_providers=excluded_providers,
    )
    examined = [provider]
    for entry_tier, entry in fallback_entries:
        entry_provider = entry["provider"]
        if pace.blocked(
            quota_rows, entry_provider, now_ms, weekly_targets=weekly_targets
        ):
            examined.append(entry_provider)
            continue
        return {
            "tier": entry_tier,
            "provider": entry_provider,
            "effort": entry["effort"],
            "downgraded_from": blocked_choice,
        }

    earliest = pace.earliest_reset(
        quota_rows, examined, now_ms, weekly_targets=weekly_targets
    )
    wait_seconds = max(0.0, (earliest - now_ms) / 1000) if earliest is not None else None
    return {
        **blocked_choice,
        "wait_seconds": wait_seconds,
        "reason": "all allowed models are blocked by quota",
    }


def route(
    category: str,
    size: str,
    *,
    bmo_available: bool = True,
    omlx_available: bool | None = None,
    primary_effort: str | None = None,
    tiers: dict | None = None,
    quota_rows: list[dict] | None = None,
    excluded_providers: list[str] | tuple[str, ...] | set[str] | frozenset[str] = (),
) -> dict:
    """Return a provider and effort, or a quota deferral with its reason.

    `bmo_available=False` models a timed-out bmo lock: if tier0 has a bmo:
    entry and no usable `omlx/` entry, skip tier0 and use tier1.
    `omlx_available=None` (the default) checks the Mac's `/health`, only when
    an `omlx/` entry can be the pick. `primary_effort` is the primary
    pass's effort level ("low"/"medium"/"high"/"xhigh"); it is accepted so
    a caller can log or assert on it, but it never escalates the result --
    a review call always gets the tier's base effort, never matching a
    high/xhigh primary. That de-escalation is the point (#179 §4), not an
    edge case.

    `excluded_providers` removes providers from the selected tier and lower
    tiers. It never upgrades to a higher tier. Unknown providers are rejected.
    `quota_rows` is `quota.quota_usage()`'s row shape. `None` (the default)
    reads live quota for real; pass `[]` for "no data, don't change
    anything" (every pre-#36 test does this, to keep testing this
    function's tier/bmo logic undisturbed by live quota). See
    `_apply_pacing` for the quota behavior.

    Raises `RouteInputError` for a bad route input or model-tier file.
    """
    source = tiers_config.path() if tiers is None else None
    all_tiers = tiers if tiers is not None else _load_tiers(source)
    # Keys that start with "_" (like "_comment") are notes, not categories.
    valid = sorted(key for key in all_tiers if not key.startswith("_"))
    if category not in valid:
        location = f" in {source!r}" if source is not None else ""
        raise RouteInputError(
            f"unknown category {category!r}{location}; valid: {', '.join(valid)}"
        )
    if size not in _SIZE_TO_TIER:
        raise RouteInputError(f"unknown size {size!r}; valid: {', '.join(_SIZE_TO_TIER)}")
    excluded = {provider.strip().lower() for provider in excluded_providers}
    if "" in excluded:
        raise RouteInputError("excluded provider cannot be empty")
    if excluded:
        known_providers = {
            entry["provider"]
            for name in valid
            for entries in all_tiers[name]["tiers"].values()
            for entry in entries
        }
        unknown = excluded - known_providers
        if unknown:
            raise RouteInputError(
                f"unknown excluded provider(s) {', '.join(sorted(unknown))!r}; "
                f"valid: {', '.join(sorted(known_providers))}"
            )
    row = all_tiers[category]["tiers"]
    omlx_usable = functools.cache(
        lambda: omlx_healthy() if omlx_available is None else omlx_available
    )

    needed_tier = _SIZE_TO_TIER[size]
    try:
        tier = _resolve_tier(row, needed_tier)
        if (
            tier == "tier0"
            and not bmo_available
            and any(entry["provider"] == "bmo" for entry in row["tier0"])
            and not (
                "omlx" not in excluded
                and any(entry["provider"] == "omlx" for entry in row["tier0"])
                and omlx_usable()
            )
        ):
            needed_tier = "tier1"
            tier = _resolve_tier(row, needed_tier)
    except KeyError as error:
        location = f" in {source!r}" if source is not None else ""
        raise RouteInputError(
            f"category {category!r}{location} has no tier at or above {needed_tier!r}"
        ) from error

    live_quota_rows = quota_mod.quota_usage() if quota_rows is None else quota_rows
    weekly_targets = None
    if live_quota_rows:
        try:
            weekly_targets = pace.weekly_daily_targets()
        except pace.PacingConfigError as exc:
            raise RouteInputError(str(exc)) from exc
    return _apply_pacing(
        row,
        tier,
        live_quota_rows,
        weekly_targets,
        frozenset(excluded),
        bmo_available=bmo_available,
        omlx_usable=omlx_usable,
    )
