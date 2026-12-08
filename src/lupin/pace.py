"""Quota pacing facts for `route()` (issue #36).

Quota is shared by the whole fleet -- never a per-machine signal. This
module takes quota rows (`quota.quota_usage()`'s shape) and a timestamp,
and answers two questions for one provider at a time: is it blocked, and
should a task lean in (route up one tier to use a surplus before it
resets)?

A provider can have more than one account. Rows then have an `account`
label. `omp` picks the account for each session. So a provider is blocked
only when every account is blocked. A blocked account never counts for
lean-in or headroom.

This module has no stored state or Redis access. It reads provider targets from
`LUPIN_WEEKLY_QUOTA_DAILY_TARGETS`; all other facts come from quota rows and a
timestamp. `route.py` and `loop_runtime.py` use the same rules for model and
profile choices.

The short-window rules come from issue #36. The 30-minute surplus rule comes
from issue #99. Weekly windows with a configured daily target use a linear
target across the window.

At an exact weekly target, Lupin allows use. A value above it is blocked.
Other reserve and lean-in boundaries stay conservative: `>=` is blocked and
`<` is required to lean in.
"""

import json
import math
import os

from .quota import QuotaDuration

RESERVE_PCT = 95
RESERVE_GRACE_MS = 3 * 60 * 60 * 1000  # 3 hours
CLAUDE_WEEKLY_BLOCK_PCT = 90
LEAN_IN_SOON_MS = 30 * 60 * 1000  # 30 minutes
LEAN_IN_LOW_USE_PCT = 50
LEAN_IN_LOW_USE_WINDOW_MS = 24 * 60 * 60 * 1000  # 24 hours

WEEKLY_DAILY_TARGETS_SETTING = "LUPIN_WEEKLY_QUOTA_DAILY_TARGETS"
DEFAULT_WEEKLY_DAILY_TARGETS = {"claude": CLAUDE_WEEKLY_BLOCK_PCT / 7}
DAY_MS = 24 * 60 * 60 * 1000


class PacingConfigError(ValueError):
    """A weekly quota target setting is invalid."""


def weekly_daily_targets() -> dict[str, float]:
    """Return the default targets with any provider overrides."""
    raw = os.environ.get(WEEKLY_DAILY_TARGETS_SETTING)
    if raw is None:
        return dict(DEFAULT_WEEKLY_DAILY_TARGETS)
    try:
        configured = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PacingConfigError(
            f"{WEEKLY_DAILY_TARGETS_SETTING} must be a JSON object: {exc.msg}"
        ) from None
    if not isinstance(configured, dict):
        raise PacingConfigError(
            f"{WEEKLY_DAILY_TARGETS_SETTING} must be a JSON object of provider names and daily percentages"
        )
    targets = dict(DEFAULT_WEEKLY_DAILY_TARGETS)
    for provider, daily_pct in configured.items():
        if not isinstance(provider, str) or not provider or provider.strip() != provider:
            raise PacingConfigError(
                f"{WEEKLY_DAILY_TARGETS_SETTING} has an invalid provider name"
            )
        if (
            isinstance(daily_pct, bool)
            or not isinstance(daily_pct, (int, float))
            or not 0 <= daily_pct <= 100
            or not math.isfinite(daily_pct)
        ):
            raise PacingConfigError(
                f"{WEEKLY_DAILY_TARGETS_SETTING} value for {provider!r} must be a number from 0 to 100"
            )
        targets[provider] = float(daily_pct)
    return targets


def _weekly_targets(value: dict[str, float] | None) -> dict[str, float]:
    return weekly_daily_targets() if value is None else value


def _usable_rows(
    rows: list[dict], provider: str, weekly_targets: dict[str, float]
) -> list[dict]:
    """Rows with a usable percentage and reset, or a configured weekly target."""
    return [
        row for row in rows
        if row.get("provider") == provider
        and isinstance(row.get("used_pct"), (int, float))
        and (
            isinstance(row.get("resets_at"), (int, float))
            or (
                row.get("duration") == QuotaDuration.WEEKLY
                and provider in weekly_targets
            )
        )
    ]


def _weekly_ceiling(provider: str) -> int:
    return CLAUDE_WEEKLY_BLOCK_PCT if provider == "claude" else RESERVE_PCT


def _pct_texts(*values: float) -> list[str]:
    """Percent texts for a reason, with one shared precision.

    Starts at two decimals and adds more only when needed. Each text must
    keep the facts: distinct values print distinct texts, and a value
    under 100 never prints 100. `repr` is exact, so it is the last resort.
    """
    for digits in range(2, 16):
        texts = [f"{value:.{digits}f}" for value in values]
        if len(set(texts)) == len(texts) and all(
            (value >= 100) == (float(text) >= 100)
            for value, text in zip(values, texts)
        ):
            return texts
    return [repr(value) for value in values]


def _window_block_reason(
    row: dict, now_ms: float, weekly_targets: dict[str, float]
) -> str | None:
    """Why one quota window blocks use, or None when it does not."""
    used_pct = row["used_pct"]
    provider = row.get("provider")
    duration = row.get("duration")
    label = duration.label if isinstance(duration, QuotaDuration) else str(duration)
    if duration == QuotaDuration.WEEKLY and provider in weekly_targets:
        resets_at = row.get("resets_at")
        if not isinstance(resets_at, (int, float)):
            return f"{label}: no reset time, so the pace cannot be checked"
        duration_ms = duration.milliseconds
        elapsed_ms = max(0, min(duration_ms, duration_ms - (resets_at - now_ms)))
        ceiling = _weekly_ceiling(provider)
        daily_pct = weekly_targets[provider]
        target_pct = min(ceiling, daily_pct * elapsed_ms / DAY_MS)
        if used_pct > target_pct:
            used_text, target_text = _pct_texts(used_pct, target_pct)
            (daily_text,) = _pct_texts(daily_pct)
            return (
                f"{label}: {used_text}% used, over the {target_text}% pace target "
                f"({elapsed_ms / DAY_MS:.2f} days elapsed, {daily_text}%/day)"
            )
        return None
    if used_pct >= 100:
        (used_text,) = _pct_texts(used_pct)
        return f"{label}: {used_text}% used, limit reached"
    if used_pct >= RESERVE_PCT:
        remaining_ms = row["resets_at"] - now_ms
        if remaining_ms >= RESERVE_GRACE_MS:
            (used_text,) = _pct_texts(used_pct)
            return (
                f"{label}: {used_text}% used, reset in {remaining_ms / 3_600_000:.1f} h "
                f"(blocked until 3 h before reset)"
            )
    return None


def _window_blocked(
    row: dict, now_ms: float, weekly_targets: dict[str, float]
) -> bool:
    """True when one quota window is over its target or reserve."""
    return _window_block_reason(row, now_ms, weekly_targets) is not None


def _accounts(
    rows: list[dict], provider: str, weekly_targets: dict[str, float]
) -> list[list[dict]]:
    """`provider`'s usable rows, one list for each account."""
    accounts: dict[str | None, list[dict]] = {}
    for row in _usable_rows(rows, provider, weekly_targets):
        accounts.setdefault(row.get("account"), []).append(row)
    return list(accounts.values())


def _account_block_reasons(
    account_rows: list[dict], now_ms: float, weekly_targets: dict[str, float]
) -> list[str]:
    """Every reason one account is blocked. Empty when it is open."""
    provider = account_rows[0].get("provider")
    reasons = []
    if provider in weekly_targets and not any(
        row.get("duration") == QuotaDuration.WEEKLY for row in account_rows
    ):
        reasons.append("no 7 days window row, so the pace cannot be checked")
    for row in account_rows:
        reason = _window_block_reason(row, now_ms, weekly_targets)
        if reason is not None:
            reasons.append(reason)
    return reasons


def _account_blocked(
    account_rows: list[dict], now_ms: float, weekly_targets: dict[str, float]
) -> bool:
    return bool(_account_block_reasons(account_rows, now_ms, weekly_targets))


def block_reasons(
    rows: list[dict],
    provider: str,
    now_ms: float,
    *,
    weekly_targets: dict[str, float] | None = None,
) -> list[str]:
    """Why one account's rows block `provider`. Empty when it is open or unknown.

    Uses the same rules as `account_state()`, so a reason exists exactly
    when the account is blocked.
    """
    targets = _weekly_targets(weekly_targets)
    usable = _usable_rows(rows, provider, targets)
    return _account_block_reasons(usable, now_ms, targets) if usable else []


def account_state(
    account_rows: list[dict],
    provider: str,
    now_ms: float,
    *,
    weekly_targets: dict[str, float] | None = None,
) -> str:
    """`blocked`, `open`, or `unknown` for the rows of one account.

    `unknown` means no usable row, the same test `blocked` uses.
    """
    targets = _weekly_targets(weekly_targets)
    usable = _usable_rows(account_rows, provider, targets)
    if not usable:
        return "unknown"
    return "blocked" if _account_blocked(usable, now_ms, targets) else "open"


def blocked(
    rows: list[dict],
    provider: str,
    now_ms: float,
    *,
    weekly_targets: dict[str, float] | None = None,
) -> bool:
    """True if every account with usable rows for `provider` is blocked."""
    targets = _weekly_targets(weekly_targets)
    accounts = _accounts(rows, provider, targets)
    return bool(accounts) and all(
        _account_blocked(account_rows, now_ms, targets) for account_rows in accounts
    )


def headroom(
    rows: list[dict],
    provider: str,
    now_ms: float,
    *,
    weekly_targets: dict[str, float] | None = None,
) -> float | None:
    """The most quota left on one account that is not blocked."""
    targets = _weekly_targets(weekly_targets)
    open_accounts = [
        account_rows for account_rows in _accounts(rows, provider, targets)
        if not _account_blocked(account_rows, now_ms, targets)
    ]
    if not open_accounts:
        return None
    return max(
        min(100 - row["used_pct"] for row in account_rows)
        for account_rows in open_accounts
    )


def _longest_window(account_rows: list[dict]) -> dict | None:
    """One account's longest window with real data and a known length.

    `QuotaDuration.OTHER` has no `.milliseconds` -- a window of unknown
    length can't be compared to another, so it's excluded here (it still
    counts for `blocked()`, which doesn't need a length).
    """
    candidates = [
        row for row in account_rows
        if (
            isinstance(row.get("duration"), QuotaDuration)
            and row["duration"].milliseconds
            and isinstance(row.get("resets_at"), (int, float))
        )
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda row: row["duration"].milliseconds)


def _account_leans_in(account_rows: list[dict], now_ms: float) -> bool:
    window = _longest_window(account_rows)
    if window is None:
        return False
    remaining = window["resets_at"] - now_ms
    duration_ms = window["duration"].milliseconds
    # Surplus: used_pct is below the percent of the window already elapsed.
    elapsed_pct = 100 * (duration_ms - remaining) / duration_ms
    has_surplus = window["used_pct"] < elapsed_pct
    if remaining < LEAN_IN_SOON_MS and has_surplus:
        return True
    return window["used_pct"] < LEAN_IN_LOW_USE_PCT and remaining < LEAN_IN_LOW_USE_WINDOW_MS


def lean_in(
    rows: list[dict],
    provider: str,
    now_ms: float,
    *,
    weekly_targets: dict[str, float] | None = None,
) -> bool:
    """True if every open account of `provider` has earned a one-tier-up lean-in."""
    targets = _weekly_targets(weekly_targets)
    open_accounts = [
        account_rows for account_rows in _accounts(rows, provider, targets)
        if not _account_blocked(account_rows, now_ms, targets)
    ]
    return bool(open_accounts) and all(
        _account_leans_in(account_rows, now_ms) for account_rows in open_accounts
    )


def _window_available_at(row: dict, weekly_targets: dict[str, float]) -> float:
    reset_at = row["resets_at"]
    provider = row.get("provider")
    if row.get("duration") != QuotaDuration.WEEKLY or provider not in weekly_targets:
        return reset_at

    daily_target = weekly_targets[provider]
    used_pct = row["used_pct"]
    if daily_target == 0 or used_pct > _weekly_ceiling(provider):
        return reset_at

    week_start = reset_at - QuotaDuration.WEEKLY.milliseconds
    catches_up_at = week_start + used_pct * DAY_MS / daily_target
    return min(reset_at, catches_up_at)


def earliest_reset(
    rows: list[dict],
    providers: list[str],
    now_ms: float,
    *,
    weekly_targets: dict[str, float] | None = None,
) -> float | None:
    """Earliest time a blocked window can be used again."""
    targets = _weekly_targets(weekly_targets)
    waits = [
        _window_available_at(row, targets)
        for provider in providers
        for row in _usable_rows(rows, provider, targets)
        if isinstance(row.get("resets_at"), (int, float))
        and _window_blocked(row, now_ms, targets)
    ]
    return min(waits) if waits else None
