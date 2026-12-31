"""A screening handoff that says what was checked, not just 'no hit'.

Clear, Hit, NotChecked and Unknown are different results. Only a Clear that
names the subject, list version and a completed check lets the chain continue.
Lab model with a fake screening function; not a real sanctions service.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Status(str, Enum):
    CLEAR = "clear"
    HIT = "hit"
    NOT_CHECKED = "not_checked"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ScreeningResult:
    subject: str
    status: Status
    list_version: str | None
    completed: bool
    detail: str = ""


class ChainStopped(Exception):
    def __init__(self, reason: str, result: ScreeningResult):
        super().__init__(reason)
        self.reason = reason
        self.result = result


def screen(subject: str, screener, list_version: str) -> ScreeningResult:
    try:
        hits = screener(subject, list_version)
    except TimeoutError:
        return ScreeningResult(subject, Status.UNKNOWN, list_version, False, "timed out")
    except Exception as exc:  # noqa: BLE001
        return ScreeningResult(subject, Status.NOT_CHECKED, list_version, False, repr(exc))
    if hits is None:
        return ScreeningResult(subject, Status.NOT_CHECKED, list_version, False, "no answer")
    return ScreeningResult(subject, Status.HIT if hits else Status.CLEAR, list_version, True)


def gate(result: ScreeningResult, expected_subject: str, minimum_list_version: str) -> None:
    if result.subject != expected_subject:
        raise ChainStopped("result is about a different subject", result)
    if result.status is Status.HIT:
        raise ChainStopped("screening hit", result)
    if result.status is not Status.CLEAR or not result.completed:
        raise ChainStopped(f"not a completed clear: {result.status.value}", result)
    if result.list_version is None or result.list_version < minimum_list_version:
        raise ChainStopped("screened against an old list", result)
