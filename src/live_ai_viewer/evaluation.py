"""Score independently labeled *text reply decisions*, without calling a model.

python -m live_ai_viewer.evaluation LABELS.jsonl PREDICTIONS.jsonl
See docs/text-model-evaluation.md for the two schemas and denominators.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_MAX_ROWS = 100_000
_MAX_LINE = 1024
_CHOICES = {"reply", "silence"}


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON keys")
        result[key] = value
    return result


def _load(path: Path, key: str) -> dict[str, str]:
    rows: dict[str, str] = {}
    with path.open("rb") as stream:
        while raw := stream.readline(_MAX_LINE + 1):
            if len(raw) > _MAX_LINE or len(rows) >= _MAX_ROWS:
                raise ValueError("input exceeds record limit")
            row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            if not isinstance(row, dict) or set(row) != {"item_id", key}:
                raise ValueError("unexpected record fields")
            name, tag = row["item_id"], row[key]
            if (
                not isinstance(name, str)
                or not name.isprintable()
                or not name.strip()
                or len(name) > 128
            ):
                raise ValueError("invalid item identifier")
            if name in rows or not isinstance(tag, str) or tag not in _CHOICES:
                raise ValueError("duplicate identifier or invalid decision")
            rows[name] = tag
    if not rows:
        raise ValueError("empty dataset")
    return rows


def score(labels_path: Path, predictions_path: Path) -> dict[str, int | float | None]:
    labels = _load(labels_path, "expected")
    predictions = _load(predictions_path, "predicted")
    if labels.keys() != predictions.keys():
        raise ValueError("all item identifiers must match exactly between the two sets")
    n = len(labels)
    actual_reply = sum(tag == "reply" for tag in labels.values())
    actual_silence = n - actual_reply
    false_reply = sum(tag == "silence" and predictions[k] == "reply" for k, tag in labels.items())
    missed = sum(tag == "reply" and predictions[k] == "silence" for k, tag in labels.items())
    return {
        "items": n,
        "labeled_reply": actual_reply,
        "labeled_silence": actual_silence,
        "false_reply": false_reply,
        "missed_reply": missed,
        "correct_reply": actual_reply - missed,
        "correct_silence": actual_silence - false_reply,
        "false_reply_rate": false_reply / actual_silence if actual_silence else None,
        "missed_reply_rate": missed / actual_reply if actual_reply else None,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("labels", type=Path)
    p.add_argument("predictions", type=Path)
    args = p.parse_args(argv)
    try:
        result = score(args.labels, args.predictions)
    except (ValueError, OSError, RecursionError):
        print("evaluation: invalid or incomplete input; no metrics computed", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
