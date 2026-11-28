import json

import pytest

from lupin import model_tiers, route


def _write_tiers(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def test_setting_selects_a_file_and_defaults_to_the_bundled_file(tmp_path, monkeypatch):
    monkeypatch.delenv(model_tiers.SETTING, raising=False)
    assert model_tiers.path() == model_tiers.default_path()

    custom = tmp_path / "my-tiers.json"
    monkeypatch.setenv(model_tiers.SETTING, str(custom))
    assert model_tiers.path() == str(custom)


def test_route_uses_the_configured_file_and_reports_a_missing_category(tmp_path, monkeypatch):
    custom = tmp_path / "my-tiers.json"
    _write_tiers(custom, {
        "coding": {"tiers": {"tier1": [{"model": "opencode-go/custom", "effort": "high"}]}}
    })
    monkeypatch.setenv(model_tiers.SETTING, str(custom))

    assert route.route("coding", "size-m", quota_rows=[]) == {
        "tier": "tier1", "model": "opencode-go/custom", "effort": "high"
    }
    with pytest.raises(route.RouteInputError, match="unknown category 'prose'") as caught:
        route.route("prose", "size-m", quota_rows=[])
    assert str(custom) in str(caught.value)
    assert "coding" in str(caught.value)
    with pytest.raises(route.RouteInputError, match="no tier at or above 'tier2'") as caught:
        route.route("coding", "size-l", quota_rows=[])
    assert str(custom) in str(caught.value)


def test_unavailable_bmo_reports_missing_fallback_tier(tmp_path, monkeypatch):
    custom = tmp_path / "bmo-tiers.json"
    _write_tiers(custom, {
        "coding": {"tiers": {"tier0": [{"model": "bmo:qwen", "effort": "low"}]}}
    })
    monkeypatch.setenv(model_tiers.SETTING, str(custom))

    with pytest.raises(route.RouteInputError, match="no tier at or above 'tier1'") as caught:
        route.route("coding", "size-xs", bmo_available=False, quota_rows=[])
    assert str(custom) in str(caught.value)


@pytest.mark.parametrize(
    ("value", "detail"),
    [
        ([], "expected a JSON object"),
        ({"coding": {}}, "needs a non-empty 'tiers' object"),
        ({"coding": {"tiers": {"tier1": [{"model": "custom"}]}}}, "needs an effort"),
        ({"coding": {"tiers": {"tier1": [{"model": "custom", "effort": []}]}}}, "needs an effort"),
    ],
)
def test_load_rejects_bad_shapes_with_the_path(tmp_path, monkeypatch, value, detail):
    custom = tmp_path / "bad-tiers.json"
    _write_tiers(custom, value)
    monkeypatch.setenv(model_tiers.SETTING, str(custom))

    with pytest.raises(model_tiers.ModelTiersError, match=detail) as caught:
        model_tiers.load()
    assert str(custom) in str(caught.value)


def _row_keys(config):
    """(category, tier, provider, effort) for each entry in the file."""
    return [
        (category, tier, route.provider_for_model(entry["model"]), entry["effort"])
        for category, row in config.items()
        if isinstance(row, dict) and "tiers" in row
        for tier, entries in row["tiers"].items()
        for entry in entries
    ]


def test_bundled_file_keys_each_row_by_category_tier_provider_and_effort():
    # route's output names a tier, provider and effort. The agent looks up
    # the one matching row. Two entries with the same key would make that
    # lookup ambiguous.
    keys = _row_keys(model_tiers.load(model_tiers.default_path()))
    assert keys
    assert sorted({key for key in keys if keys.count(key) > 1}) == []
