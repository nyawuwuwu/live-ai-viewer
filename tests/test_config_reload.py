from __future__ import annotations

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from live_ai_viewer import config_reload
from live_ai_viewer.config import AppConfig, RulesConfig, load_config, load_rules
from live_ai_viewer.config_reload import ConfigReloader, ConfigReloadError

pytestmark = pytest.mark.skipif(os.name != "posix", reason="explicit POSIX-only reloader")


def _yaml(body: str, generation: int) -> str:
    return f"{body}\n# live-ai-viewer-config-generation: {generation:032x}\n...\n"


def _save(path: Path, body: str = "{}", *, generation: int = 1, complete: bool = True) -> None:
    tmp = path.with_suffix(".new")
    with tmp.open("x", encoding="utf-8", newline="\n") as file:
        os.chmod(tmp, 0o600)
        file.write(body if not complete else _yaml(body, generation))
    tmp.replace(path)


@pytest.fixture
def selected(tmp_path: Path) -> tuple[Path, Path]:
    private = tmp_path / "operator"
    private.mkdir(mode=0o700)
    paths = (private / "config.yaml", private / "rules.yml")
    for path in paths:
        _save(path)
    return paths


def test_two_typed_documents_published_together_and_semantically_idempotent(selected):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    assert previous.generation == 1
    assert previous.app == load_config(app) == AppConfig()
    assert previous.rules == load_rules(rules) == RulesConfig()
    assert item.reload().snapshot is previous

    tuning = "trigger: {decision_cooldown_sec: 11, priority_ttl_sec: 20}"
    _save(app, tuning, generation=2)
    _save(rules, "max_daily_messages: 32\nmax_single_gift_amount_cents: 70", generation=2)
    result = item.reload()
    assert result.status == "applied" and result.reason is None
    assert result.snapshot is item.snapshot
    assert result.snapshot.generation == 2
    assert result.snapshot.app.trigger.decision_cooldown_sec == 11
    assert result.snapshot.rules.max_daily_messages == 32
    assert result.snapshot.rules.max_single_gift_amount_cents == 70
    assert previous.generation == 1
    assert previous.app.trigger.decision_cooldown_sec == 15
    assert previous.rules.max_daily_messages == 60

    _save(app, tuning, generation=3)
    _save(
        rules,
        "# Formatting change\nmax_single_gift_amount_cents: 70\nmax_daily_messages: 32",
        generation=3,
    )
    repeated = item.reload()
    assert repeated.status == "unchanged" and repeated.snapshot is result.snapshot


def test_snapshot_never_shares_mutable_typed_children(selected):
    app, rules = selected
    _save(app, "trigger: {mention_keywords: [小橘]}")
    _save(rules, "allowed_gift_ids: {mock: [synthetic-rose]}\nblocked_patterns: ['例子']")
    item = ConfigReloader(app, rules)
    snapshot = item.snapshot
    snapshot.app.trigger.mention_keywords.append("alien")
    snapshot.rules.allowed_gift_ids["mock"].clear()
    snapshot.rules.blocked_patterns.append("example")
    assert snapshot.app.trigger.mention_keywords == ["小橘"]
    assert snapshot.rules.allowed_gift_ids == {"mock": ["synthetic-rose"]}
    assert snapshot.rules.blocked_patterns == ["例子"]
    with pytest.raises(FrozenInstanceError):
        snapshot.generation = 10


def test_valid_prefix_without_final_document_marker_never_changes_either_file(selected):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    _save(app, "trigger: {decision_cooldown_sec: 14}", generation=2)
    _save(rules, "max_daily_messages: 7\n", complete=False)
    assert load_rules(rules).max_daily_messages == 7  # valid but incomplete under reload protocol
    result = item.reload()
    assert result.status == "rejected" and result.reason == "yaml_end_marker_required"
    assert item.snapshot is result.snapshot is previous

    _save(rules, "max_daily_messages: 7", generation=2)
    result = item.reload()
    assert result.status == "applied" and result.snapshot.generation == 2
    assert result.snapshot.app.trigger.decision_cooldown_sec == 14
    assert result.snapshot.rules.max_daily_messages == 7


def test_valid_single_crlf_document_and_repeated_payload_byte_digest(selected, monkeypatch):
    app, rules = selected
    item = ConfigReloader(app, rules)
    app.write_bytes(_yaml("trigger: {heartbeat_sec: 25}", 2).replace("\n", "\r\n").encode())
    _save(rules, generation=2)
    assert item.reload().snapshot.app.trigger.heartbeat_sec == 25

    def deny_parse(*_args):
        raise AssertionError("unchanged digest shouldn't parse")

    monkeypatch.setattr(config_reload, "_candidate", deny_parse)
    result = item.reload()
    assert result.status == "unchanged" and result.snapshot.generation == 2


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("max_daily_messages: 8\nmax_daily_messages: 9", "invalid_yaml"),
        ("max_daily_messages: [8", "invalid_yaml"),
        ("max_daily_messages: 8\n...\n---\nmax_daily_messages: 9", "yaml_end_marker_required"),
        ("api_key: SYNTHETIC-DO-NOT-DISPLAY", "invalid_yaml"),
        ("max_daily_gift_amount_cents: 1.5", "invalid_yaml"),
        ("max_daily_gift_amount_cents: true", "invalid_yaml"),
        ("max_daily_gift_amount_cents: -1", "invalid_yaml"),
        ("blocked_patterns: ['[']", "invalid_yaml"),
        ("blocked_patterns: &a [sample]\nallowed_gift_ids: {mock: *a}", "yaml_complexity"),
        ("blocked_patterns: !!seq [example]", "yaml_complexity"),
        ("blocked_patterns: " + "[" * 20 + "x" + "]" * 20, "yaml_complexity"),
        ("blocked_patterns: [ " + "x," * 4500 + "]", "yaml_complexity"),
        pytest.param("#" + "x" * (64 * 1024), "yaml_size", id="oversize-yaml"),
        ("execution_mode: live", "live_not_supported"),
    ],
)
def test_invalid_or_unbounded_update_retains_last_good_and_sanitizes(selected, body, reason):
    app, rules = selected
    item = ConfigReloader(app, rules)
    _save(app, generation=2)
    _save(rules, body, generation=2)
    result = item.reload()
    assert result.status == "rejected" and result.reason == reason
    assert result.snapshot is item.snapshot and result.snapshot.generation == 1
    assert "SYNTHETIC-DO-NOT-DISPLAY" not in repr(result)
    assert str(rules) not in repr(result)


@pytest.mark.parametrize(
    ("doc", "body", "reason"),
    [
        (0, "target: {room_id: another-room}", "restart_required"),
        (0, "runtime: {mode: agent_bridge}", "restart_required"),
        (0, "server: {host: localhost, port: 8090}", "restart_required"),
        (0, "server: {api_token_env: OTHER_TOKEN}", "restart_required"),
        (0, "server: {agent_webhook_url: 'http://127.0.0.1:9999/report'}", "restart_required"),
        (
            0,
            "server: {agent_webhook_url: 'http://127.0.0.1:9999/report?k=secret'}",
            "credentials_not_allowed",
        ),
        (
            0,
            "llm: {provider: openai_compat, base_url: 'http://127.0.0.1:8080/v1'}",
            "restart_required",
        ),
        (0, "llm: {capabilities: {supports_vision: true}}", "restart_required"),
        (0, "perception: {vision_enabled: true}", "restart_required"),
        (0, "perception: {mode: asr_plus_vision}", "restart_required"),
        (0, "trigger: {mention_keywords: [new-name]}", "restart_required"),
        (0, "trigger: {decision_cooldown_sec: 0.001}", "tuning_out_of_bounds"),
        (0, "trigger: {decision_cooldown_sec: 30, priority_ttl_sec: 30}", "invalid_yaml"),
        (0, "trigger: {debounce_sec: .nan}", "invalid_yaml"),
        (0, "perception: {vad_max_clip_sec: 61}", "tuning_out_of_bounds"),
        (0, "perception: {vad_silence_ms: 60001}", "tuning_out_of_bounds"),
        (0, "perception: {frame_interval_sec: 0.01}", "tuning_out_of_bounds"),
        (1, "allowed_gift_ids: {mock: [gift-7]}", "restart_required"),
        (1, "blocked_patterns: ['synthetic-pattern']", "restart_required"),
        (1, "dedup_window_size: 1", "restart_required"),
        (1, "decision_cooldown_sec: 5", "invalid_yaml"),
        (1, "execution_mode: dry_run", "permission_increase"),
        (1, "enable_message: true", "permission_increase"),
        (1, "enable_gift: true", "permission_increase"),
        (1, "max_single_gift_amount_cents: 101", "permission_increase"),
        (1, "max_daily_gift_amount_cents: 501", "permission_increase"),
        (1, "max_daily_messages: 61", "permission_increase"),
        (1, "min_message_interval_sec: 59", "permission_increase"),
        (1, "min_gift_interval_sec: 299", "permission_increase"),
        (1, "circuit_breaker_sec: 599", "permission_increase"),
    ],
)
def test_updates_cannot_change_destinations_authorization_or_expand_budgets(
    selected, doc, body, reason
):
    item = ConfigReloader(*selected)
    _save(selected[doc], body, generation=2)
    _save(selected[1 - doc], generation=2)
    result = item.reload()
    assert (result.status, result.reason, result.snapshot.generation) == ("rejected", reason, 1)


def test_valid_tuning_and_multiple_tightenings_cannot_be_reverted_by_defaults(selected):
    app, rules = selected
    _save(rules, "execution_mode: dry_run\nenable_message: true")
    item = ConfigReloader(app, rules)
    _save(
        app,
        "trigger: {debounce_sec: 0, heartbeat_sec: 40}\n"
        "perception: {frame_interval_sec: 5, vad_min_clip_sec: 1, vad_max_clip_sec: 9,"
        "vad_silence_ms: 600, frame_diff_threshold: 0.2}",
        generation=2,
    )
    _save(
        rules,
        "min_message_interval_sec: 65\nmin_gift_interval_sec: 305\ncircuit_breaker_sec: 620\n"
        "max_daily_messages: 59\nmax_daily_gift_amount_cents: 450\nmax_single_gift_amount_cents: 90",
        generation=2,
    )
    result = item.reload()
    assert result.status == "applied"
    assert result.snapshot.rules.execution_mode == "proposal_only"
    assert result.snapshot.rules.enable_message is False
    assert result.snapshot.app.trigger.debounce_sec == 0
    assert result.snapshot.app.perception.frame_diff_threshold == 0.2
    assert result.snapshot.app.perception.vad_max_clip_sec == 9
    _save(app, generation=3)
    _save(rules, generation=3)  # Defaults are less restrictive than the last good snapshot.
    assert item.reload().reason == "permission_increase" and item.snapshot is result.snapshot


@pytest.mark.parametrize("kind", ["shared_file", "shared_parent", "symlink", "hardlink", "fifo"])
def test_fs_guard_never_rewrites_permissions_or_opens_special_files(selected, kind):
    app, rules = selected
    item = ConfigReloader(app, rules)
    if kind == "shared_file":
        app.chmod(0o640)
    elif kind == "shared_parent":
        app.parent.chmod(0o750)
    else:
        held = rules.with_suffix(".held")
        rules.rename(held)
        if kind == "symlink":
            rules.symlink_to(held)
        elif kind == "hardlink":
            rules.hardlink_to(held)
        else:
            os.mkfifo(rules, mode=0o600)
    result = item.reload()
    assert result.status == "rejected" and result.reason == "private_path_required"
    assert result.snapshot.generation == 1
    if kind == "shared_file":
        assert stat.S_IMODE(app.stat().st_mode) == 0o640
    elif kind == "shared_parent":
        assert stat.S_IMODE(app.parent.stat().st_mode) == 0o750


def test_symlink_ancestor_invalid_at_boot_even_with_private_leaf(selected):
    app, rules = selected
    alias = app.parent.parent / "linked"
    alias.symlink_to(app.parent, target_is_directory=True)
    with pytest.raises(ConfigReloadError, match="^private_file_unavailable$"):
        ConfigReloader(alias / app.name, alias / rules.name)


def test_initial_error_contains_only_safe_reason(selected):
    app, rules = selected
    _save(app, "llm: {api_key: TOP-SECRET-SYNTHETIC-VALUE}")
    with pytest.raises(ConfigReloadError, match="^invalid_yaml$") as error:
        ConfigReloader(app, rules)
    assert "TOP-SECRET" not in repr(error.value)
    assert error.value.__suppress_context__
    assert error.value.__cause__ is None
    with pytest.raises(ConfigReloadError, match="^distinct_files_required$"):
        ConfigReloader(rules, rules)
    with pytest.raises(ConfigReloadError, match="^private_path_required$"):
        ConfigReloader(f"{app.parent}/../operator/config.yaml", rules)


def test_atomic_replace_during_validation_rejects_both_then_recovers(selected, monkeypatch):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    _save(app, "trigger: {heartbeat_sec: 33}", generation=2)
    _save(rules, "max_daily_messages: 21", generation=2)
    original = config_reload._candidate

    def replace_between_checks(*args, **kwargs):
        _save(rules, "max_daily_messages: 20", generation=2)
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(config_reload, "_candidate", replace_between_checks)
        result = item.reload()
        assert result.status == "rejected" and result.reason == "changed_during_read"
        assert result.snapshot is previous
    result = item.reload()
    assert result.status == "applied" and result.snapshot.generation == 2
    assert result.snapshot.app.trigger.heartbeat_sec == 33
    assert result.snapshot.rules.max_daily_messages == 20


def test_coincident_reload_calls_publish_one_complete_revision(selected):
    app, rules = selected
    item = ConfigReloader(app, rules)
    _save(app, "trigger: {heartbeat_sec: 22}", generation=2)
    _save(rules, "max_daily_messages: 22", generation=2)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: item.reload(), range(24)))
    assert sum(result.status == "applied" for result in results) == 1
    assert all(result.snapshot is item.snapshot for result in results)
    assert item.snapshot.generation == 2
    assert item.snapshot.app.trigger.heartbeat_sec == item.snapshot.rules.max_daily_messages == 22


def test_two_valid_documents_are_not_mixed_between_publisher_replacements(selected):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot

    _save(app, "trigger: {heartbeat_sec: 43}", generation=2)
    assert load_config(app).trigger.heartbeat_sec == 43
    assert load_rules(rules).max_daily_messages == 60
    between = item.reload()
    assert (between.status, between.reason) == ("rejected", "generation_mismatch")
    assert between.snapshot is previous
    assert between.snapshot.app.trigger.heartbeat_sec == 60
    assert between.snapshot.rules.max_daily_messages == 60

    _save(rules, "max_daily_messages: 43", generation=2)
    complete = item.reload()
    assert (complete.status, complete.reason) == ("applied", None)
    assert complete.snapshot.generation == 2
    assert complete.snapshot.app.trigger.heartbeat_sec == 43
    assert complete.snapshot.rules.max_daily_messages == 43


@pytest.mark.parametrize(
    "malformed",
    [
        "{}\n...\n",
        "{}\n# live-ai-viewer-config-generation: 02\n...\n",
        "{}\n# live-ai-viewer-config-generation: " + "A" * 32 + "\n...\n",
        "{}\n# live-ai-viewer-config-generation: " + "a" * 32 + " \n...\n",
        "{}\n# live-ai-viewer-config-generation: " + "a" * 32 + "\n# extra\n...\n",
        _yaml("# live-ai-viewer-config-generation: " + "a" * 32 + "\n{}", 2),
        _yaml("#  live-ai-viewer-config-generation: " + "a" * 32 + "\n{}", 2),
    ],
)
def test_malformed_missing_and_duplicate_generation_markers_fail_closed(selected, malformed):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    _save(app, generation=2)
    _save(rules, malformed, complete=False)
    result = item.reload()
    assert result.status == "rejected" and result.reason == "invalid_generation_marker"
    assert result.snapshot is previous
    assert "a" * 32 not in repr(result)


def test_reject_initial_mixed_generations_without_echoing_them(selected):
    first = int("0123456789abcdef" * 2, 16)
    second = first + 1
    _save(selected[0], generation=first)
    _save(selected[1], generation=second)
    with pytest.raises(ConfigReloadError, match="^generation_mismatch$") as exc:
        ConfigReloader(*selected)
    assert f"{first:032x}" not in repr(exc.value)
    assert f"{second:032x}" not in repr(exc.value)


def test_same_counter_requires_same_bytes_and_older_publications_are_rejected(selected):
    app, rules = selected
    latest = int("a0" * 16, 16)
    _save(app, generation=latest)
    _save(rules, generation=latest)
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    assert item.reload().status == "unchanged"
    _save(app, "# Changed bytes, same model\n{}", generation=latest)
    same = item.reload()
    assert (same.status, same.reason, same.snapshot) == ("rejected", "generation_reused", previous)
    _save(app, "trigger: {heartbeat_sec: 45}", generation=latest - 1)
    _save(rules, "max_daily_messages: 40", generation=latest - 1)
    stale = item.reload()
    assert (stale.status, stale.reason, stale.snapshot) == (
        "rejected",
        "generation_not_new",
        previous,
    )
    assert f"{latest:032x}" not in repr(stale)
    assert item.snapshot is previous


def test_unchanged_new_publication_locks_counter_and_invalid_new_pair_does_not(selected):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    _save(app, generation=2)
    _save(rules, generation=2)
    assert item.reload().status == "unchanged" and item.snapshot is previous
    _save(app, "trigger: {heartbeat_sec: 32}", generation=2)
    assert item.reload().reason == "generation_reused"
    _save(app, "trigger: {heartbeat_sec: 32}", generation=3)
    _save(rules, "max_daily_messages: 61", generation=3)
    assert item.reload().reason == "permission_increase"
    _save(rules, "max_daily_messages: 30", generation=3)
    assert item.reload().status == "applied"
    assert item.snapshot.rules.max_daily_messages == 30


@pytest.mark.parametrize(
    ("regex", "native_error"),
    [
        ("synthetic{9999999999999999999999999}", OverflowError),
        ("(" * 900 + "synthetic" + ")" * 900, RecursionError),
    ],
)
def test_native_regex_validation_exceptions_are_sanitized_at_boot_and_update(
    selected, regex, native_error
):
    app, rules = selected
    item = ConfigReloader(app, rules)
    previous = item.snapshot
    with pytest.raises(native_error):
        config_reload.re.compile(regex)
    _save(app, generation=2)
    _save(rules, f"blocked_patterns: ['{regex}']", generation=2)
    result = item.reload()
    assert result.status == "rejected" and result.reason == "invalid_yaml"
    assert result.snapshot is previous
    assert "synthetic" not in repr(result)
    with pytest.raises(ConfigReloadError, match="^invalid_yaml$") as error:
        ConfigReloader(app, rules)
    assert "synthetic" not in repr(error.value)
