import pytest

from handoff_status.handoff import ChainStopped, Status, gate, screen


def clean(subject, version):
    return []


def hit(subject, version):
    return ["match"]


def timeout(subject, version):
    raise TimeoutError


def no_answer(subject, version):
    return None


def test_completed_clear_passes_the_gate():
    r = screen("ACME Ltd", clean, "2026-12-01")
    gate(r, "ACME Ltd", "2026-12-01")
    assert r.status is Status.CLEAR


def test_timeout_is_unknown_and_stops_the_chain():
    r = screen("ACME Ltd", timeout, "2026-12-01")
    assert r.status is Status.UNKNOWN
    with pytest.raises(ChainStopped, match="unknown"):
        gate(r, "ACME Ltd", "2026-12-01")


def test_no_answer_is_not_checked_not_clear():
    r = screen("ACME Ltd", no_answer, "2026-12-01")
    assert r.status is Status.NOT_CHECKED
    with pytest.raises(ChainStopped, match="not_checked"):
        gate(r, "ACME Ltd", "2026-12-01")


def test_hit_stops_the_chain():
    with pytest.raises(ChainStopped, match="hit"):
        gate(screen("ACME Ltd", hit, "2026-12-01"), "ACME Ltd", "2026-12-01")


def test_clear_against_an_old_list_stops_the_chain():
    with pytest.raises(ChainStopped, match="old list"):
        gate(screen("ACME Ltd", clean, "2026-11-01"), "ACME Ltd", "2026-12-01")


def test_clear_for_a_different_subject_stops_the_chain():
    with pytest.raises(ChainStopped, match="different subject"):
        gate(screen("ACME Holdings", clean, "2026-12-01"), "ACME Ltd", "2026-12-01")
