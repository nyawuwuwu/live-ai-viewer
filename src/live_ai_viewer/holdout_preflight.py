"""Inventory declared witnesses in closed, synthetic-only holdout planning fixtures."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .evaluation import _unique

_MAX_CASES = 128
_MAX_LINE_BYTES = 512
_RESERVED_LOCATORS = frozenset(
    {"AUX", "CON", "CONIN$", "CONOUT$", "NUL", "PRN"}
    | {f"{kind}{n}" for kind in ("COM", "LPT") for n in "123456789¹²³"}
)
_CATEGORIES = (
    "direct_nickname",
    "same_exchange_continuation",
    "host_audience_prompt",
    "host_audience_announcement",
    "general_prompt",
    "prompt_directed_elsewhere",
    "quoted_nickname",
    "third_person_reference",
    "shared_peak_witness",
    "noise",
    "ordinary_observation",
    "needs_review",
)
_REVIEW_REASONS = (
    "speaker_or_target_ambiguity",
    "unknown_witness",
    "conflicting_witness",
    "unclear_continuation",
    "missing_direct_address_witness",
    "missing_host_audience_witness",
    "peak_hearsay_only",
    "peak_not_corroborated",
    "peak_episode_mismatch",
)


class _Witness(BaseModel):
    """Closed declarations, not text, an identity claim, or annotation gold."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    provenance: Literal["synthetic_fixture"]
    speaker: Literal["host", "viewer", "unknown"]
    addressee: Literal["assistant", "audience", "host", "other", "none", "unknown"]
    form: Literal["question", "request", "statement", "reaction", "noise", "unknown"]
    nickname: Literal["direct_call", "quoted", "third_person", "absent", "unknown"]
    continuation: Literal[
        "linked_prior_turn_same_author_and_ai_same_episode",
        "same_participants_adjacent",
        "unresolved",
        "none",
        "unknown",
    ]
    host_audience: Literal["explicit_room_solicitation", "explicit_address", "none", "unknown"]
    peak: Literal[
        "corroborated_visible_same_episode",
        "shared_visible_peak",
        "different_episode",
        "hearsay",
        "none",
        "unknown",
    ]


def _declared_route(row: _Witness) -> tuple[str, str | None]:
    """Choose a review bucket from this row's assertions, never a reply label."""
    if row.speaker == "unknown" or row.addressee == "unknown":
        return "needs_review", "speaker_or_target_ambiguity"
    if "unknown" in (row.form, row.nickname, row.continuation, row.host_audience, row.peak):
        return "needs_review", "unknown_witness"

    same_exchange = row.continuation == "linked_prior_turn_same_author_and_ai_same_episode"
    direct = row.nickname == "direct_call"
    host_address = row.host_audience != "none"
    room_solicitation = row.host_audience == "explicit_room_solicitation"
    prompt = row.form in ("question", "request")
    if (
        ((direct or same_exchange) and row.addressee != "assistant")
        or (host_address and not (row.speaker == "host" and row.addressee == "audience"))
        or (room_solicitation and not prompt)
        or (row.addressee == "assistant" and row.nickname in ("quoted", "third_person"))
        or (
            row.form == "noise"
            and (
                row.addressee != "none"
                or row.nickname != "absent"
                or row.continuation != "none"
                or host_address
                or row.peak != "none"
            )
        )
    ):
        return "needs_review", "conflicting_witness"
    if row.continuation in ("same_participants_adjacent", "unresolved"):
        return "needs_review", "unclear_continuation"
    if row.peak == "hearsay":
        return "needs_review", "peak_hearsay_only"
    if row.peak == "shared_visible_peak":
        return "needs_review", "peak_not_corroborated"
    if row.peak == "different_episode":
        return "needs_review", "peak_episode_mismatch"
    if row.addressee == "assistant" and not (direct or same_exchange):
        return "needs_review", "missing_direct_address_witness"
    if (
        row.speaker == "host"
        and row.addressee in ("audience", "none")
        and prompt
        and not room_solicitation
    ):
        return "needs_review", "missing_host_audience_witness"

    if direct:
        return "direct_nickname", None
    if same_exchange:
        return "same_exchange_continuation", None
    if row.nickname == "quoted":
        return "quoted_nickname", None
    if row.nickname == "third_person":
        return "third_person_reference", None
    if host_address:
        return ("host_audience_prompt" if prompt else "host_audience_announcement"), None
    if prompt:
        other = row.addressee in ("host", "other")
        return ("prompt_directed_elsewhere" if other else "general_prompt"), None
    if row.peak == "corroborated_visible_same_episode":
        return "shared_peak_witness", None
    return ("noise" if row.form == "noise" else "ordinary_observation"), None


def _fixture_path(value: str) -> Path:
    if not value or not value.isprintable() or value.replace("\\", "/").startswith("//"):
        raise ValueError("ordinary local fixture file required")
    if os.name == "nt":
        # Accept a local drive prefix, never a drive-relative path or named stream.
        rest = value[2:] if re.match(r"^[a-zA-Z]:[\\/]", value) else value
        if ":" in rest or "?" in rest:
            raise ValueError("ordinary local fixture file required")
    elif ":" in value or "\\" in value:
        raise ValueError("ordinary local fixture file required")
    path = Path(value)
    if any(
        part.split(".", 1)[0].rstrip().upper() in _RESERVED_LOCATORS for part in path.parts
    ):
        raise ValueError("ordinary local fixture file required")
    if os.name == "nt":
        from .server.private_state import assert_local_state_location

        assert_local_state_location(path)
    return path


def _counts(path: str) -> dict[str, object]:
    fixture_path = _fixture_path(path)
    before = fixture_path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("expected a regular fixture file")
    fd = os.open(
        fixture_path,
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0),
    )
    cases = 0
    categories: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    with os.fdopen(fd, "rb") as fixture:
        opened = os.fstat(fixture.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("expected a stable regular fixture file")
        while line := fixture.readline(_MAX_LINE_BYTES + 1):
            if len(line) > _MAX_LINE_BYTES or cases >= _MAX_CASES:
                raise ValueError("synthetic fixture limit reached")
            row = _Witness.model_validate(json.loads(line.decode("utf-8"), object_pairs_hook=_unique))
            category, reason = _declared_route(row)
            categories[category] += 1
            if reason is not None:
                reasons[reason] += 1
            cases += 1
    if cases == 0:
        raise ValueError("empty synthetic fixture")
    return {
        "version": 2,
        "scope": "declared_synthetic_witness_inventory_only",
        "cases": cases,
        "category_counts": {name: categories[name] for name in _CATEGORIES},
        "needs_review_reason_counts": {reason: reasons[reason] for reason in _REVIEW_REASONS},
        "labels_produced": 0,
        "model_requests": 0,
    }


_REJECTION = "holdout-preflight: invalid synthetic fixture; no report produced"


class _Parser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        self.exit(2, _REJECTION + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument("--fixture", required=True, help="local synthetic enum-only witness JSONL")
    args = parser.parse_args(argv)
    try:
        report = _counts(args.fixture)
    except (ValueError, OSError, RecursionError):
        print(_REJECTION, file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
