"""Synthetic authority sequencing only; no real/pretended Open Live success."""

from copy import copy
from dataclasses import asdict, dataclass, replace

import pytest

from live_ai_viewer.platforms.bilibili._readiness import (
    _MAX_PENDING_INGRESS,
    _IngressCapacityReached,
    _IngressStamp,
    _official_snapshot,
    _OfficialObservationSnapshot,
    _ReadinessContract,
)


@dataclass
class _Clock:
    now: object = 100

    def __call__(self) -> float:
        return self.now


def _bound():
    authority = object()
    clock = _Clock()
    audit = _ReadinessContract(authority, monotonic=clock)
    run = audit._begin_run(authority)
    socket = audit._begin_socket(authority, run)
    assert run is not None and socket is not None
    return authority, clock, audit, run, socket


def _received(authority, audit, run, socket):
    assert audit._acknowledge(authority, run, socket)
    stamp = audit._ingress(authority, run, socket)
    assert stamp is not None
    assert audit._normalized(authority, stamp, "chat_message")
    return stamp


def _public_is_unavailable():
    assert asdict(_official_snapshot()) == {"phase": "unavailable"}


def test_ack_and_normalized_event_are_separate_with_no_sdk_or_formal_success():
    authority, _, audit, run, socket = _bound()
    assert audit._synthetic_audit(authority).candidate == "empty"
    assert audit._ingress(authority, run, socket) is None
    assert not audit._acknowledge(object(), run, socket)
    assert audit._acknowledge(authority, run, socket)
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    _public_is_unavailable()
    rejected = audit._ingress(authority, run, socket)
    assert not audit._normalized(authority, rejected, "ordinary page message")
    assert not audit._normalized(authority, rejected, "chat_message")
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    accepted = audit._ingress(authority, run, socket)
    assert audit._normalized(authority, accepted, "chat_message")
    assert not audit._normalized(authority, accepted, "chat_message")
    assert audit._synthetic_audit(authority).candidate == "normalized_event"
    assert not audit._synthetic_audit(authority).saw_another_ack
    _public_is_unavailable()
    with pytest.raises(TypeError):
        _official_snapshot(audit)
    for reserved in ("authorized_no_events", "observed_events"):
        with pytest.raises(ValueError, match="no current trusted issuer"):
            _OfficialObservationSnapshot(reserved)


def test_old_parse_after_reack_never_promotes_current_socket_or_clears_it():
    authority, clock, audit, run, old_socket = _bound()
    assert audit._acknowledge(authority, run, old_socket)
    # One frame is already waiting for its asynchronous decode when this old
    # socket closes. Its original witness remains immutable before parser return.
    old_frame = audit._ingress(authority, run, old_socket)
    assert audit._socket_lost(authority, run, old_socket)
    assert audit._synthetic_audit(authority).candidate == "empty"
    clock.now += 1
    current = audit._begin_socket(authority, run)
    assert current is not None and current is not old_socket
    assert not audit._acknowledge(authority, run, old_socket)
    assert audit._acknowledge(authority, run, current)
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    assert audit._synthetic_audit(authority).saw_another_ack
    assert audit._synthetic_audit(authority).controlled_restart == "not_attempted"
    assert not audit._socket_lost(authority, run, old_socket)
    assert not audit._normalized(authority, old_frame, "room_status")
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    new_frame = audit._ingress(authority, run, current)
    assert audit._normalized(authority, new_frame, "room_status")
    assert audit._synthetic_audit(authority).candidate == "normalized_event"
    _public_is_unavailable()


def test_separate_scope_and_stale_run_never_mutate_current():
    authority, _, audit, run, socket = _bound()
    foreign_owner, _, foreign, foreign_run, foreign_socket = _bound()
    foreign_stamp = _received(foreign_owner, foreign, foreign_run, foreign_socket)
    assert audit._synthetic_audit(foreign_owner) is None
    assert not audit._normalized(authority, foreign_stamp, "chat_message")
    assert not audit._close_run(authority, foreign_run)
    assert not audit._acknowledge(foreign_owner, run, socket)
    _received(authority, audit, run, socket)
    before = audit._ingress(authority, run, socket)
    assert audit._close_run(authority, run)
    assert audit._cleanup_result(authority, run, result="verified")
    new_run = audit._begin_run(authority)
    new_socket = audit._begin_socket(authority, new_run)
    assert audit._acknowledge(authority, new_run, new_socket)
    assert not audit._socket_lost(authority, run, socket)
    assert not audit._cleanup_result(authority, run, result="failed")
    assert not audit._normalized(authority, before, "chat_message")
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    _public_is_unavailable()


def test_freshness_is_exclusive_at_30_seconds_and_duplicate_ack_cannot_extend_it():
    authority, clock, audit, run, socket = _bound()
    assert audit._acknowledge(authority, run, socket)
    clock.now = 129.99
    stamp = audit._ingress(authority, run, socket)
    assert stamp is not None and not audit._acknowledge(authority, run, socket)
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    clock.now = 130.0
    assert not audit._normalized(authority, stamp, "chat_message")
    assert audit._ingress(authority, run, socket) is None
    assert audit._synthetic_audit(authority).candidate == "empty"
    assert not audit._acknowledge(authority, run, socket)
    _public_is_unavailable()


@pytest.mark.parametrize("invalid", [True, 99, float("nan"), float("inf"), 1 << 50, "101"])
def test_non_monotonic_or_non_finite_clock_fails_closed_and_subsequent_run_cannot_revive(invalid):
    authority, clock, audit, run, socket = _bound()
    _received(authority, audit, run, socket)
    pending = audit._ingress(authority, run, socket)
    clock.now = invalid
    assert not audit._normalized(authority, pending, "chat_message")
    assert audit._synthetic_audit(authority).candidate == "empty"
    clock.now = 102
    assert audit._socket_lost(authority, run, socket)
    assert audit._begin_socket(authority, run) is None
    assert audit._close_run(authority, run)
    assert audit._cleanup_result(authority, run, result="verified")
    assert audit._begin_run(authority) is None
    _public_is_unavailable()


@pytest.mark.parametrize(
    "before_event,cleanup_result",
    [(True, "verified"), (True, "failed"), (True, "unknown"), (False, "verified")],
)
def test_controlled_restart_separate_from_reauth_needs_both_events_and_verified_cleanup(
    before_event, cleanup_result,
):
    authority, clock, audit, run, socket = _bound()
    if before_event:
        _received(authority, audit, run, socket)
    else:
        assert audit._acknowledge(authority, run, socket)
    assert audit._close_run(authority, run, controlled_restart=True)
    assert not audit._socket_lost(authority, run, socket)
    assert not audit._cleanup_result(authority, run, result=1)
    assert audit._begin_run(authority) is None
    later = audit._synthetic_audit(authority)
    assert later.candidate == "empty" and later.controlled_restart == "unverified"
    assert later.cleanup == "pending"
    assert audit._cleanup_result(authority, run, result=cleanup_result)
    assert not audit._cleanup_result(authority, run, result="verified")
    clock.now += 1
    joined = audit._begin_run(authority)
    if cleanup_result != "verified":
        assert joined is None
        assert audit._synthetic_audit(authority).cleanup == cleanup_result
        assert audit._synthetic_audit(authority).controlled_restart == "unverified"
    else:
        assert joined is not None and joined is not run
        new_socket = audit._begin_socket(authority, joined)
        assert audit._acknowledge(authority, joined, new_socket)
        assert audit._synthetic_audit(authority).controlled_restart == "unverified"
        later_stamp = audit._ingress(authority, joined, new_socket)
        assert audit._normalized(authority, later_stamp, "room_status")
        later = audit._synthetic_audit(authority)
        assert later.controlled_restart == ("verified" if before_event else "unverified")
        assert not later.saw_another_ack
        assert not audit._close_run(authority, joined, controlled_restart=True)
    _public_is_unavailable()


def test_only_the_exact_registered_stamp_can_be_consumed_or_released():
    authority, _, audit, run, socket = _bound()
    assert audit._acknowledge(authority, run, socket)
    assert not audit._normalized(authority, _IngressStamp(run, socket), "chat_message")
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    genuine = audit._ingress(authority, run, socket)
    for distinct in (copy(genuine), replace(genuine)):
        assert distinct is not genuine
        assert not audit._normalized(authority, distinct, "chat_message")
        assert not audit._abandon_ingress(authority, distinct)
    assert not audit._abandon_ingress(object(), genuine)
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    assert audit._normalized(authority, genuine, "chat_message")
    assert not audit._normalized(authority, genuine, "chat_message")
    assert not audit._abandon_ingress(authority, genuine)
    _public_is_unavailable()


def test_ingress_pressure_explicitly_refuses_and_only_exact_resolution_frees_space():
    authority, _, audit, run, socket = _bound()
    assert audit._acknowledge(authority, run, socket)
    stamps = [audit._ingress(authority, run, socket) for _ in range(_MAX_PENDING_INGRESS)]
    assert None not in stamps and len(set(stamps)) == _MAX_PENDING_INGRESS
    for _ in range(_MAX_PENDING_INGRESS * 2):
        with pytest.raises(_IngressCapacityReached, match="at capacity"):
            audit._ingress(authority, run, socket)
    assert len(audit._pending_ingress) == _MAX_PENDING_INGRESS
    assert not audit._abandon_ingress(authority, replace(stamps[0]))
    with pytest.raises(_IngressCapacityReached):
        audit._ingress(authority, run, socket)
    assert audit._abandon_ingress(authority, stamps[0])
    assert not audit._normalized(authority, stamps[0], "chat_message")
    assert audit._synthetic_audit(authority).candidate == "current_ack"
    replacement = audit._ingress(authority, run, socket)
    assert replacement is not None and replacement is not stamps[0]
    assert not audit._normalized(authority, replacement, "raw_web_page")
    assert not audit._normalized(authority, replacement, "chat_message")
    newest = audit._ingress(authority, run, socket)
    assert audit._normalized(authority, newest, "chat_message")
    assert len(audit._pending_ingress) == _MAX_PENDING_INGRESS - 1


@pytest.mark.parametrize("invalidate", ["expire", "clock_fail", "socket_lost", "close"])
def test_revoked_registrations_free_pressure_and_cannot_clear_a_new_generation(invalidate):
    authority, clock, audit, run, socket = _bound()
    assert audit._acknowledge(authority, run, socket)
    stale = [audit._ingress(authority, run, socket) for _ in range(_MAX_PENDING_INGRESS)]
    if invalidate == "expire":
        clock.now = 130
        assert audit._ingress(authority, run, socket) is None
        assert audit._socket_lost(authority, run, socket)
    elif invalidate == "clock_fail":
        clock.now = float("nan")
        assert not audit._normalized(authority, stale[0], "chat_message")
        assert audit._begin_socket(authority, run) is None
    elif invalidate == "socket_lost":
        assert audit._socket_lost(authority, run, socket)
    else:
        assert audit._close_run(authority, run)
        assert audit._cleanup_result(authority, run, result="verified")
        run = audit._begin_run(authority)
    assert not audit._pending_ingress
    assert audit._synthetic_audit(authority).candidate == "empty"
    if invalidate != "clock_fail":
        new_socket = audit._begin_socket(authority, run)
        assert new_socket is not socket and audit._acknowledge(authority, run, new_socket)
        active = [audit._ingress(authority, run, new_socket) for _ in range(_MAX_PENDING_INGRESS)]
        assert all(not audit._abandon_ingress(authority, stamp) for stamp in stale)
        assert all(not audit._normalized(authority, stamp, "chat_message") for stamp in stale)
        assert set(audit._pending_ingress) == set(active)
        assert not audit._socket_lost(authority, run, socket)
        assert audit._normalized(authority, active[0], "chat_message")
    _public_is_unavailable()
