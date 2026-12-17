import json

import pytest

from live_ai_viewer.evaluation import main, score


def records(p, field, rows):
    p.write_text("".join(json.dumps({"item_id": k, field: v}) + "\n" for k, v in rows))
    return p


def test_real_decision_metrics_have_independent_denominators(tmp_path):
    a = records(
        tmp_path / "a", "expected", [(str(i), "reply" if i < 2 else "silence") for i in range(5)]
    )
    b = records(
        tmp_path / "b",
        "predicted",
        [(str(i), "reply" if i in {0, 3} else "silence") for i in range(4, -1, -1)],
    )
    assert score(a, b) == dict(
        items=5,
        labeled_reply=2,
        labeled_silence=3,
        false_reply=1,
        missed_reply=1,
        correct_reply=1,
        correct_silence=2,
        false_reply_rate=1 / 3,
        missed_reply_rate=0.5,
    )


def test_empty_class_is_not_evidence_of_perfect_score(tmp_path):
    a = records(tmp_path / "a", "expected", [("x", "silence")])
    b = records(tmp_path / "b", "predicted", [("x", "silence")])
    assert score(a, b)["missed_reply_rate"] is None


@pytest.mark.parametrize(
    "bad",
    [
        '{"item_id":"wrong","predicted":"reply"}',
        '{"item_id":"x","predicted":"silence","predicted":"reply"}',
        '{"item_id":"x","predicted":"gift"}',
        "",
        '{"item_id":"x","predicted":"silence"}\n{"item_id":"x","predicted":"silence"}',
    ],
)
def test_bad_or_mismatched_inputs_fail_without_data_disclosure(tmp_path, capsys, bad):
    a = records(tmp_path / "a", "expected", [("x", "reply")])
    b = tmp_path / "b"
    b.write_text(bad)
    assert main([str(a), str(b)]) == 2
    out = capsys.readouterr()
    assert not out.out and "wrong" not in out.err
