"""Deterministic status-transition rules.

Single source of truth for legal claim status transitions. Used by the triage
engine (to apply its decision) and by tests (to validate event history,
including the invalid transitions planted by the generator).
"""

from __future__ import annotations

from typing import FrozenSet

SUBMITTED = "SUBMITTED"
VALIDATED = "VALIDATED"
UNDER_REVIEW = "UNDER_REVIEW"
APPROVED = "APPROVED"
REJECTED = "REJECTED"

ALL_STATUSES: FrozenSet[str] = frozenset(
    {SUBMITTED, VALIDATED, UNDER_REVIEW, APPROVED, REJECTED}
)

VALID_TRANSITIONS: dict[str, FrozenSet[str]] = {
    SUBMITTED: frozenset({VALIDATED, UNDER_REVIEW, REJECTED}),
    VALIDATED: frozenset({UNDER_REVIEW, APPROVED, REJECTED}),
    UNDER_REVIEW: frozenset({APPROVED, REJECTED}),
    APPROVED: frozenset(),   # terminal
    REJECTED: frozenset(),   # terminal
}

TERMINAL_STATUSES: FrozenSet[str] = frozenset({APPROVED, REJECTED})


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def can_transition(frm: str | None, to: str) -> bool:
    """None (new claim) -> SUBMITTED is the only implicit transition."""
    if frm is None:
        return to == SUBMITTED
    if frm not in VALID_TRANSITIONS:
        return False
    return to in VALID_TRANSITIONS[frm]


def validate_transition(frm: str | None, to: str) -> None:
    if not can_transition(frm, to):
        allowed = sorted(VALID_TRANSITIONS.get(frm or "", frozenset()))
        raise ValueError(
            f"invalid status transition {frm or '<new>'} -> {to}; "
            f"allowed from {frm or 'new'}: {allowed or 'none (terminal)'}"
        )
