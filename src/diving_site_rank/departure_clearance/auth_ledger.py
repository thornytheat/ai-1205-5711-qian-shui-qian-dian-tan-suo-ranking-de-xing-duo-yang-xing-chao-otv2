"""Tech-schedule authorization ledger with mid-scheduling revocation support."""

from __future__ import annotations

import threading

from ..core.marine_store import utc_now_iso
from .contracts import (
    TECH_AUTH_ACTIVE,
    TECH_AUTH_NOT_REQUESTED,
    TECH_AUTH_REVOKED,
    TECH_AUTH_UNTRACKED,
    TechAuthRecord,
)


class TechAuthorizationLedger:
    """Tracks grant/revoke state for tech-schedule reverse-profile exemptions.

    An untracked schedule that requests ``is_tech_schedule`` keeps the legacy
    implicit-grant behavior; once a schedule is explicitly revoked, the
    reverse-profile interception exemption can never be overridden again for
    that schedule until an explicit re-grant lands.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, TechAuthRecord] = {}

    def grant(self, schedule_id: str, *, reason: str = "") -> TechAuthRecord:
        """Grant or re-grant the tech-schedule exemption for one schedule."""
        record = TechAuthRecord(
            schedule_id=str(schedule_id),
            state=TECH_AUTH_ACTIVE,
            reason=reason or "grant",
            updated_at=utc_now_iso(),
        )
        with self._lock:
            self._records[record.schedule_id] = record
        return record

    def revoke(self, schedule_id: str, *, reason: str = "") -> TechAuthRecord:
        """Revoke the tech-schedule exemption; takes effect on the next decision."""
        record = TechAuthRecord(
            schedule_id=str(schedule_id),
            state=TECH_AUTH_REVOKED,
            reason=reason or "revoke",
            updated_at=utc_now_iso(),
        )
        with self._lock:
            self._records[record.schedule_id] = record
        return record

    def status(self, schedule_id: str) -> str:
        """Return ACTIVE, REVOKED, or UNTRACKED for one schedule."""
        with self._lock:
            record = self._records.get(str(schedule_id))
        if record is None:
            return TECH_AUTH_UNTRACKED
        return record.state

    def effective_exemption(self, schedule_id: str, requested: bool) -> tuple[bool, str]:
        """Resolve whether the reverse-profile exemption applies right now.

        Returns ``(is_exempt, status)`` where status is one of NOT_REQUESTED,
        ACTIVE, UNTRACKED (implicit grant), or REVOKED.
        """
        if not requested:
            return (False, TECH_AUTH_NOT_REQUESTED)
        state = self.status(schedule_id)
        if state == TECH_AUTH_REVOKED:
            return (False, TECH_AUTH_REVOKED)
        return (True, state)

    def snapshot(self) -> dict[str, dict[str, str]]:
        """Return a JSON-friendly copy of all ledger records for audit."""
        with self._lock:
            return {
                sid: {"state": rec.state, "reason": rec.reason, "updated_at": rec.updated_at}
                for sid, rec in self._records.items()
            }
