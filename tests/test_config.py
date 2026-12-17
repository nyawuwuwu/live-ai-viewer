from pathlib import Path

import pytest
from pydantic import ValidationError

from live_ai_viewer.config import AppConfig, RulesConfig, load_config, load_rules, mask_secrets

CONFIGS = Path(__file__).resolve().parents[1] / "configs"


def test_examples_match_fail_closed_defaults():
    app = load_config(CONFIGS / "config.example.yaml")
    rules = load_rules(CONFIGS / "rules.example.yaml")
    defaults = AppConfig()
    example_trigger = defaults.trigger.model_copy(update={"mention_keywords": ["小龙娘", "助手"]})
    assert app == defaults.model_copy(update={"trigger": example_trigger})
    assert rules == RulesConfig()
    assert (app.target.platform, app.llm.provider, app.perception.mode) == (
        "mock",
        "fake",
        "text_only",
    )
    assert rules.execution_mode == "proposal_only"
    assert not rules.enable_message and not rules.enable_gift
    assert rules.allowed_gift_ids == {}
    assert not any(app.llm.capabilities.model_dump().values())


def test_cooldowns_have_independent_clocks_and_units():
    app, rules = AppConfig(), RulesConfig()
    assert (app.trigger.decision_cooldown_sec, app.trigger.priority_ttl_sec) == (15, 30)
    assert rules.min_message_interval_sec == 60
    assert rules.max_single_gift_amount_cents == 100
    assert rules.max_daily_gift_amount_cents == 500


@pytest.mark.parametrize("ttl", [14.9, 15, float("inf")])
def test_priority_ttl_strictly_exceeds_decision_cooldown(ttl):
    with pytest.raises(ValidationError):
        AppConfig.model_validate(
            {"trigger": {"decision_cooldown_sec": 15, "priority_ttl_sec": ttl}}
        )


@pytest.mark.parametrize("amount", [1.01, 1.0, "100", -1, True])
def test_money_must_be_nonnegative_integer_minor_units(amount):
    with pytest.raises(ValidationError):
        RulesConfig.model_validate({"max_single_gift_amount_cents": amount})


def test_reject_obsolete_major_unit_keys():
    with pytest.raises(ValidationError):
        RulesConfig.model_validate({"max_single_gift_amount": 1.0})


def test_model_audio_must_be_supported_or_explicitly_degraded():
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"perception": {"mode": "omni_direct"}})
    assert AppConfig.model_validate(
        {"perception": {"mode": "omni_direct", "fallback_to_asr": True}}
    ).perception.fallback_to_asr


def test_invalid_clip_or_room_id_is_rejected():
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"perception": {"vad_min_clip_sec": 15, "vad_max_clip_sec": 12}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"target": {"room_id": 123}})


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "enable_gift: false\nenable_gift: true",
        "enabled_gift: true",
        "enable_gift: 'true'",
        "blocked_patterns: ['[']",
        "x: !unexpected tag",
    ],
)
def test_bad_rules_fail_closed(tmp_path, content):
    path = tmp_path / "rules.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_rules(path)


def test_no_credentials_or_nonlocal_admin_listener():
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"llm": {"base_url": "https://u:p@server/v1"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"server": {"host": "0.0.0.0"}})


def test_redaction_never_mutates_input_or_resolves_env(monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "do-not-resolve")
    raw = {
        "llm": [{"api_key_env": "TEST_API_KEY", "api_key": "sensitive"}],
        "Cookie": "sid=x",
        "Authorization": "Bearer x",
        "other": 123,
    }
    masked = mask_secrets(raw)
    assert masked == {
        "llm": [{"api_key_env": "TEST_API_KEY", "api_key": "***"}],
        "Cookie": "***",
        "Authorization": "***",
        "other": 123,
    }
    assert raw["llm"][0]["api_key"] == "sensitive"
    assert mask_secrets(AppConfig())["server"]["api_token_env"] == "LIVE_AI_VIEWER_API_TOKEN"


def test_zero_decision_cooldown_is_rejected():
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"trigger": {"decision_cooldown_sec": 0}})


@pytest.mark.parametrize("whitespace", [" ", "\t\n", "\u3000"])
def test_reject_whitespace_only_room_or_mention(whitespace):
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"target": {"room_id": whitespace}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"trigger": {"mention_keywords": ["主播", whitespace]}})


@pytest.mark.parametrize("field", ["max_single_gift_amount_cents", "max_daily_gift_amount_cents"])
def test_money_cents_fit_sqlite_integer(field):
    assert getattr(RulesConfig.model_validate({field: 2**63 - 1}), field) == 2**63 - 1
    with pytest.raises(ValidationError):
        RulesConfig.model_validate({field: 2**63})
