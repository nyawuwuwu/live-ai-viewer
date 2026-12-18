import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from live_ai_viewer.holdout_preflight import main

_ROOT = Path(__file__).resolve().parents[1]
_FIXTURE = Path(__file__).parent / "fixtures" / "holdout-synthetic-witnesses.jsonl"
_REQUIRED = {
    "provenance": "synthetic_fixture",
    "speaker": "viewer",
    "addressee": "none",
    "form": "statement",
    "nickname": "absent",
    "continuation": "none",
    "host_audience": "none",
    "peak": "none",
}
_ERROR = "holdout-preflight: invalid synthetic fixture; no report produced\n"


def _run_cli(*args, cwd):
    local_env = {
        name: os.environ[name]
        for name in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
        if name in os.environ
    }
    return subprocess.run(
        [sys.executable, "-m", "live_ai_viewer.holdout_preflight", *map(str, args)],
        cwd=cwd,
        env={**local_env, "PYTHONPATH": str(_ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=6,
        check=False,
    )


def test_inventory_real_cli_has_deterministic_exact_aggregate_not_rows(tmp_path):
    old = _FIXTURE.read_bytes()
    run = _run_cli("--fixture", _FIXTURE, cwd=tmp_path)
    assert run.returncode == 0, run.stderr
    assert not run.stderr
    value = json.loads(run.stdout)
    assert set(value) == {
        "version", "scope", "cases", "category_counts", "needs_review_reason_counts",
        "labels_produced", "model_requests",
    }
    assert value["scope"] == "declared_synthetic_witness_inventory_only"
    assert value["model_requests"] == value["labels_produced"] == 0
    assert value["version"] == 2 and value["cases"] == 22
    assert value["category_counts"] == {
        "direct_nickname": 1,
        "same_exchange_continuation": 1,
        "host_audience_prompt": 1,
        "host_audience_announcement": 1,
        "general_prompt": 1,
        "prompt_directed_elsewhere": 1,
        "quoted_nickname": 1,
        "third_person_reference": 1,
        "shared_peak_witness": 1,
        "noise": 1,
        "ordinary_observation": 1,
        "needs_review": 11,
    }
    assert value["needs_review_reason_counts"] == {
        "speaker_or_target_ambiguity": 1,
        "unknown_witness": 1,
        "conflicting_witness": 1,
        "unclear_continuation": 2,
        "missing_direct_address_witness": 1,
        "missing_host_audience_witness": 2,
        "peak_hearsay_only": 1,
        "peak_not_corroborated": 1,
        "peak_episode_mismatch": 1,
    }
    second = _run_cli("--fixture", _FIXTURE, cwd=tmp_path)
    assert second.returncode == 0 and second.stdout == run.stdout
    assert _FIXTURE.read_bytes() == old and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "extra",
    [
        {"note": "synthetic-content-must-not-echo"},
        {"speaker": "real-name-not-accepted"},
        {"provenance": "authentic_room"},
        {"label": "reply"},
        {"predicted": "silence"},
        {"room_id": "mock-room"},
        {"timestamp": 1},
        {"hash": "my-message-fingerprint"},
        {"headers": {"Authorization": "mock-not-a-real-credential"}},
        {"input_audio": {"data": "audio-fixture"}},
        {"url": "http://invalid.test"},
    ],
)
def test_unknown_fields_free_form_real_provenance_and_label_fields_are_not_evidence(
    tmp_path, capsys, extra
):
    path = tmp_path / "fixture.jsonl"
    path.write_text(json.dumps(_REQUIRED | extra), encoding="utf-8")
    assert main(["--fixture", str(path)]) == 2
    result = capsys.readouterr()
    assert result.err == _ERROR and not result.out
    assert sorted(p.name for p in tmp_path.iterdir()) == ["fixture.jsonl"]


@pytest.mark.parametrize(
    "rows",
    [
        lambda row: "",
        lambda row: row + "\n" + "\n",
        lambda row: row + "\n" + "unable-to-parse-private-marker" + "\n",
        lambda row: row[:-1] + ', "speaker": "host"}\n',
        lambda row: row[:-1] + ', "extra": "' + "x" * 600 + '"}\n',
        lambda row: (row + "\n") * 129,
    ],
)
def test_duplicate_keys_limits_and_bad_later_row_give_no_partial_report(tmp_path, capsys, rows):
    path = tmp_path / "synthetic.jsonl"
    path.write_text(rows(json.dumps(_REQUIRED)), encoding="utf-8")
    assert main(["--fixture", str(path)]) == 2
    result = capsys.readouterr()
    assert result.err == _ERROR and not result.out


def test_partial_design_retains_missing_coverage_as_zero_instead_of_failing(tmp_path, capsys):
    path = tmp_path / "minimal.jsonl"
    path.write_text(json.dumps(_REQUIRED | {"peak": "corroborated_visible_same_episode"}), encoding="utf-8")
    assert main(["--fixture", str(path)]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["cases"] == 1
    assert value["category_counts"]["shared_peak_witness"] == 1
    assert value["category_counts"]["needs_review"] == 0
    assert value["needs_review_reason_counts"]["peak_hearsay_only"] == 0
    assert value["needs_review_reason_counts"]["speaker_or_target_ambiguity"] == 0


def test_conflicting_typed_witness_never_becomes_an_automatic_positive(tmp_path, capsys):
    bad_pairs = [
        {"addressee": "host", "form": "request",
         "continuation": "linked_prior_turn_same_author_and_ai_same_episode"},
        {"addressee": "audience", "form": "question", "host_audience": "explicit_address"},
        {"addressee": "assistant", "form": "question", "nickname": "quoted"},
    ]
    path = tmp_path / "conflicts.jsonl"
    path.write_text(
        "".join(json.dumps(_REQUIRED | fields) + "\n" for fields in bad_pairs),
        encoding="utf-8",
    )
    assert main(["--fixture", str(path)]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["cases"] == value["needs_review_reason_counts"]["conflicting_witness"] == 3
    assert value["category_counts"]["needs_review"] == 3
    assert value["category_counts"]["host_audience_prompt"] == 0
    assert value["category_counts"]["same_exchange_continuation"] == 0


def test_remote_or_unsupported_cli_options_refused_without_echo(tmp_path):
    for args in (
        ("--fixture", "https://invalid.test/synthetic-secret"),
        ("--fixture", "//invalid.test/share"),
        ("--fixture", _FIXTURE, "--model-endpoint", "http://invalid.test/private"),
    ):
        run = _run_cli(*args, cwd=tmp_path)
        assert run.returncode == 2
        assert not run.stdout and run.stderr == _ERROR


@pytest.mark.parametrize(
    ("case", "review_reason"),
    [
        (
            {"addressee": "assistant", "form": "question", "continuation": "same_participants_adjacent"},
            "unclear_continuation",
        ),
        ({"form": "reaction", "peak": "shared_visible_peak"}, "peak_not_corroborated"),
        ({"form": "reaction", "peak": "different_episode"}, "peak_episode_mismatch"),
        ({"form": "reaction", "peak": "hearsay"}, "peak_hearsay_only"),
        (
            {"speaker": "host", "addressee": "audience", "form": "question",
             "host_audience": "explicit_address"},
            "missing_host_audience_witness",
        ),
        ({"speaker": "host", "form": "question"}, "missing_host_audience_witness"),
    ],
)
def test_weak_but_well_formed_rubric_motif_remains_review(tmp_path, capsys, case, review_reason):
    fixture = tmp_path / "weak-witness.jsonl"
    fixture.write_text(json.dumps(_REQUIRED | case), encoding="utf-8")
    assert main(["--fixture", str(fixture)]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["cases"] == value["category_counts"]["needs_review"] == 1
    assert value["needs_review_reason_counts"][review_reason] == 1
    assert value["labels_produced"] == 0


@pytest.mark.parametrize("name", ["//test/share", r"/a\??\COM1", "file:ordinary?", "NUL", "nested/LpT2.txt"])
def test_namespace_or_reserved_name_rejected_without_access(monkeypatch, capsys, name):
    def must_not_stat(*_args, **_kwargs):
        pytest.fail("unsupported locator reached the filesystem")

    monkeypatch.setattr(Path, "lstat", must_not_stat)
    assert main(["--fixture", name]) == 2
    captured = capsys.readouterr()
    assert captured.err == _ERROR and captured.out == ""


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires a synthetic POSIX named pipe")
def test_nonregular_fixture_is_rejected_before_an_open(tmp_path, monkeypatch, capsys):
    fifo = tmp_path / "only-a-synthetic-named-pipe"
    os.mkfifo(fifo)

    def must_not_open(*_args, **_kwargs):
        pytest.fail("nonregular file reached os.open")

    monkeypatch.setattr(os, "open", must_not_open)
    assert main(["--fixture", str(fifo)]) == 2
    assert capsys.readouterr().err == _ERROR


def test_between_stat_and_open_different_regular_inode_is_rejected(tmp_path, monkeypatch, capsys):
    original = tmp_path / "original"
    replacement = tmp_path / "replacement"
    original.write_text(json.dumps(_REQUIRED), encoding="utf-8")
    replacement.write_text(json.dumps(_REQUIRED | {"peak": "hearsay"}), encoding="utf-8")
    native_open = os.open

    def changed_open(path, flags, *args, **kwargs):
        target = replacement if Path(path) == original else path
        return native_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", changed_open)
    assert main(["--fixture", str(original)]) == 2
    observed = capsys.readouterr()
    assert not observed.out and observed.err == _ERROR
