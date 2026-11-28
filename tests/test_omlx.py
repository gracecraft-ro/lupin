"""The Mac (`omlx/`) is picked only when it is on, and holds one fleet slot."""

from __future__ import annotations

import pytest

from lupin import free_gate, loop_runtime, route, slots_redis

OMLX = "omlx/Qwen3.8-27B-4bit"


def _pick(size, *, on, **kwargs):
    return route.route(
        "coding", size, omlx_available=on, quota_rows=[], **kwargs
    )["model"]


def test_route_picks_the_mac_only_after_bmo_for_small_tasks():
    assert _pick("size-s", on=True).startswith("bmo:")
    assert _pick("size-s", on=True, bmo_available=False) == OMLX
    assert _pick("size-s", on=True, excluded_providers=["bmo"]) == OMLX
    assert _pick("size-s", on=False, bmo_available=False) != OMLX
    assert _pick("size-m", on=True, bmo_available=False) != OMLX


def test_route_does_not_check_health_when_bmo_is_the_pick(monkeypatch):
    monkeypatch.setattr(route, "omlx_healthy", lambda: pytest.fail("checked"))
    assert route.route("coding", "size-s", quota_rows=[])["model"].startswith("bmo:")


def test_gate_holds_one_slot_and_falls_to_the_next_pick(
    redis_port, flush_redis, monkeypatch
):
    monkeypatch.setattr(route, "omlx_healthy", lambda: True)
    connection = {"redis_host": "127.0.0.1", "redis_port": redis_port}

    def gate(holder):
        return free_gate.gate(
            "coding", "size-s", holder, inline=False, bmo_available=False,
            quota_rows=[], connection=connection,
        )

    first, second = gate("first"), gate("second")
    assert first["pick"]["model"] == OMLX
    assert first["lease"] == "omlx:first"
    assert second["pick"]["model"] != OMLX
    assert second["lease"] is None
    slots_redis.release(first["lease"], **connection)


def test_loop_gives_the_mac_its_own_slot_and_no_quota_provider():
    assert loop_runtime._model_slot(OMLX) == ("omlx", 0.0)
    assert loop_runtime._model_slot("bmo/x") == ("bmo", loop_runtime.BMO_WAIT_S)
    assert loop_runtime._active_quota_provider({"model": OMLX}) is None
