"""Versioned escalation policy with a change trail and maker-checker.

The durable sweep (durable.py) uses this module when a policy is attached to
the handler. Without a policy the sweep behaves exactly as before.

What it covers
--------------
1. Versioned policy
   - policy_versions: append-only, one row per approved window change.
   - unknown_entries: the policy version and window in force when a
     payment first became Unknown (first record wins).
   - applied window = the strictest window in force at any time since the
     payment first became Unknown: the window it was stamped with and every
     policy version approved after that. Tightening reaches payments already
     waiting, and loosening never gives an existing payment more time, even
     if a tightening was reversed before the next sweep.
   - governed_escalations: entry_window, sweep_window, applied_window,
     entry and current policy versions, the policy version that set the
     applied window, release hash, time of decision. One escalation per
     payment.

2. Change trail and maker-checker
   - A change is proposed by one person and approved by another.
   - Initial policy also needs two distinct people.
   - Resolvers must be granted by someone else.
   - Anyone who proposed or approved the policy versions applied to an
     escalation cannot resolve that escalation.

Limits (lab, not production)
----------------------------
- SQLite triggers make tables append-only against normal SQL; they are a
  guard, not tamper-proofing. Someone with file access can still edit.
- Identities are plain strings passed by the caller. Nothing here
  authenticates who is calling.
- The release hash is whatever get_release_hash() returns (git HEAD of the
  process's working directory by default); it records the code, not the
  deployed environment.
"""

from __future__ import annotations

import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_release_hash() -> str:
    """Current git commit, or 'unknown' if git is unavailable."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


class PolicyError(Exception):
    """Base error for policy governance violations."""


class SegregationOfDutiesError(PolicyError):
    """The same person is on both sides of a check."""


class NotAuthorizedError(PolicyError):
    """The person has no grant for this action."""


@dataclass(frozen=True)
class PolicyVersion:
    version: int
    window_minutes: int
    proposed_by: str
    approved_by: str
    effective_from: datetime
    reason: str


@dataclass(frozen=True)
class EscalationDecision:
    payment_key: str
    unknown_since: datetime
    entry_policy_version: int
    entry_window_minutes: int
    sweep_policy_version: int
    sweep_window_minutes: int
    applied_window_minutes: int
    due: bool
    applied_policy_version: int = 0


@dataclass(frozen=True)
class EscalationRecord:
    payment_key: str
    reason: str
    entry_policy_version: int
    entry_window_minutes: int
    sweep_policy_version: int
    sweep_window_minutes: int
    applied_window_minutes: int
    release_hash: str
    escalated_at: datetime
    applied_policy_version: Optional[int] = None  # None on rows written before it existed


_SCHEMA = """
CREATE TABLE IF NOT EXISTS policy_proposals (
    proposal_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    window_minutes  INTEGER NOT NULL CHECK (window_minutes > 0),
    proposed_by     TEXT NOT NULL CHECK (length(trim(proposed_by)) > 0),
    reason          TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    proposed_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policy_versions (
    version         INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id     INTEGER UNIQUE REFERENCES policy_proposals(proposal_id),
    window_minutes  INTEGER NOT NULL CHECK (window_minutes > 0),
    proposed_by     TEXT NOT NULL,
    approved_by     TEXT NOT NULL,
    effective_from  TEXT NOT NULL,
    reason          TEXT NOT NULL,
    CHECK (proposed_by <> approved_by)
);

CREATE TABLE IF NOT EXISTS unknown_entries (
    payment_key           TEXT PRIMARY KEY,
    entry_policy_version  INTEGER NOT NULL REFERENCES policy_versions(version),
    entry_window_minutes  INTEGER NOT NULL,
    entered_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS governed_escalations (
    payment_key             TEXT PRIMARY KEY,
    reason                  TEXT NOT NULL,
    entry_policy_version    INTEGER NOT NULL,
    entry_window_minutes    INTEGER NOT NULL,
    sweep_policy_version    INTEGER NOT NULL,
    sweep_window_minutes    INTEGER NOT NULL,
    applied_window_minutes  INTEGER NOT NULL,
    release_hash            TEXT NOT NULL,
    escalated_at            TEXT NOT NULL,
    applied_policy_version  INTEGER
);

CREATE TABLE IF NOT EXISTS resolver_grants (
    resolver    TEXT PRIMARY KEY,
    granted_by  TEXT NOT NULL,
    granted_at  TEXT NOT NULL,
    CHECK (resolver <> granted_by)
);
"""

_APPEND_ONLY = (
    "policy_proposals",
    "policy_versions",
    "unknown_entries",
    "governed_escalations",
    "resolver_grants",
)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat()


def _parse(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _clean(name: str, field: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{field} must be a non-empty name")
    return name.strip()


class EscalationPolicy:
    """Governed escalation thresholds for Unknown payments."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        clock: Clock = _utcnow,
        release_hash: Callable[[], str] = get_release_hash,
    ) -> None:
        self._conn = conn
        self._clock = clock
        self._release_hash = release_hash
        self._init_schema()

    @property
    def connection(self) -> sqlite3.Connection:
        """The connection this policy reads and writes through."""
        return self._conn

    def release_hash(self) -> str:
        """The release hash that would be recorded on an escalation now."""
        return self._release_hash()

    # ---------------------------------------------------------------- schema
    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(_SCHEMA)
            for table in _APPEND_ONLY:
                for op in ("UPDATE", "DELETE"):
                    self._conn.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{op.lower()} "
                        f"BEFORE {op} ON {table} BEGIN "
                        f"SELECT RAISE(ABORT, '{table} is append-only'); END;"
                    )
            self._add_missing_columns()

    def _add_missing_columns(self) -> None:
        """Add columns introduced after a database was first created."""
        existing = {r[1] for r in self._conn.execute("PRAGMA table_info(governed_escalations)")}
        if "applied_policy_version" not in existing:
            try:
                self._conn.execute(
                    "ALTER TABLE governed_escalations ADD COLUMN applied_policy_version INTEGER")
            except sqlite3.OperationalError as exc:
                # Another connection added it between our check and our ALTER.
                if "duplicate column" not in str(exc).lower():
                    raise

    # ------------------------------------------------------- policy changes
    def seed_initial(self, window_minutes: int, proposed_by: str,
                     approved_by: str, reason: str = "initial policy") -> PolicyVersion:
        """Create the first policy version. Still needs two people."""
        if self._latest_version_row() is not None:
            raise PolicyError("policy already seeded; use propose/approve")
        pid = self.propose_change(window_minutes, proposed_by, reason)
        return self.approve_change(pid, approved_by)

    def propose_change(self, window_minutes: int, proposed_by: str,
                       reason: str) -> int:
        if not isinstance(window_minutes, int) or window_minutes <= 0:
            raise ValueError("window_minutes must be a positive integer")
        proposed_by = _clean(proposed_by, "proposed_by")
        reason = _clean(reason, "reason")
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO policy_proposals "
                "(window_minutes, proposed_by, reason, proposed_at) "
                "VALUES (?, ?, ?, ?)",
                (window_minutes, proposed_by, reason, _iso(self._clock())),
            )
        return int(cur.lastrowid)

    def approve_change(self, proposal_id: int, approved_by: str) -> PolicyVersion:
        approved_by = _clean(approved_by, "approved_by")
        row = self._conn.execute(
            "SELECT window_minutes, proposed_by, reason FROM policy_proposals "
            "WHERE proposal_id = ?", (proposal_id,),
        ).fetchone()
        if row is None:
            raise PolicyError(f"no proposal {proposal_id}")
        window, proposed_by, reason = row
        if approved_by == proposed_by:
            raise SegregationOfDutiesError(
                "a policy change cannot be approved by the person who proposed it")
        if self._conn.execute(
            "SELECT 1 FROM policy_versions WHERE proposal_id = ?", (proposal_id,)
        ).fetchone():
            raise PolicyError(f"proposal {proposal_id} already approved")
        now = self._clock()
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO policy_versions (proposal_id, window_minutes, "
                "proposed_by, approved_by, effective_from, reason) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (proposal_id, window, proposed_by, approved_by, _iso(now), reason),
            )
        return PolicyVersion(int(cur.lastrowid), window, proposed_by,
                             approved_by, now, reason)

    def current(self) -> PolicyVersion:
        row = self._latest_version_row()
        if row is None:
            raise PolicyError("no escalation policy has been approved")
        return self._to_version(row)

    def version(self, version: int) -> PolicyVersion:
        row = self._conn.execute(
            "SELECT version, window_minutes, proposed_by, approved_by, "
            "effective_from, reason FROM policy_versions WHERE version = ?",
            (version,),
        ).fetchone()
        if row is None:
            raise PolicyError(f"no policy version {version}")
        return self._to_version(row)

    def history(self) -> list[PolicyVersion]:
        rows = self._conn.execute(
            "SELECT version, window_minutes, proposed_by, approved_by, "
            "effective_from, reason FROM policy_versions ORDER BY version"
        ).fetchall()
        return [self._to_version(r) for r in rows]

    def _latest_version_row(self):
        return self._conn.execute(
            "SELECT version, window_minutes, proposed_by, approved_by, "
            "effective_from, reason FROM policy_versions "
            "ORDER BY version DESC LIMIT 1"
        ).fetchone()

    @staticmethod
    def _to_version(row) -> PolicyVersion:
        v, w, p, a, eff, r = row
        return PolicyVersion(v, w, p, a, _parse(eff), r)

    # ----------------------------------------------------- unknown entries
    def record_entry(self, payment_key: str,
                     unknown_since: Optional[datetime] = None) -> None:
        """Stamp the policy in force when the payment became Unknown.

        First record wins; later calls for the same key are ignored so a
        policy change cannot rewrite what a waiting payment entered under.
        """
        payment_key = _clean(payment_key, "payment_key")
        policy = self.current()
        entered = unknown_since or self._clock()
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO unknown_entries (payment_key, "
                "entry_policy_version, entry_window_minutes, entered_at) "
                "VALUES (?, ?, ?, ?)",
                (payment_key, policy.version, policy.window_minutes, _iso(entered)),
            )

    def _entry(self, payment_key: str):
        row = self._conn.execute(
            "SELECT entry_policy_version, entry_window_minutes, entered_at "
            "FROM unknown_entries WHERE payment_key = ?", (payment_key,),
        ).fetchone()
        if row is None:
            raise PolicyError(f"no entry recorded for {payment_key}")
        return int(row[0]), int(row[1]), _parse(row[2])

    # ----------------------------------------------------------- decisions
    def _strictest_since_entry(self, entry_version: int, entry_window: int,
                               entered: datetime) -> tuple:
        """The strictest window in force at any time since the payment entered Unknown.

        Candidates are the window the payment was stamped with and the window of
        every policy version approved after that, either later than the entry
        time or numbered above the stamped version (the version number breaks
        ties when a change lands at the same instant as the entry). A version
        that was already replaced before the payment entered does not count.
        Returns (window_minutes, policy_version): the shortest window, and the
        earliest version that carries it.
        """
        candidates = [(entry_window, entry_version)]
        for v in self.history():
            if v.version > entry_version or v.effective_from > entered:
                candidates.append((v.window_minutes, v.version))
        return min(candidates)

    def evaluate(self, payment_key: str,
                 since: Optional[datetime] = None) -> EscalationDecision:
        """Decide whether a waiting payment is due.

        The applied window is the strictest one in force since the payment first
        became Unknown, so a tightening cannot be undone by a later loosening.
        ``since`` overrides the time the age is measured from. The durable
        sweep passes the payment's own last status change, so the policy and
        the sweep agree on how old an Unknown payment is. Which windows count
        is still measured from the first entry, because the entry stamp is
        first-record-wins.
        """
        entry_version, entry_window, entered = self._entry(payment_key)
        since = since if since is not None else entered
        policy = self.current()
        applied, applied_version = self._strictest_since_entry(
            entry_version, entry_window, entered)
        due = self._clock() - since >= timedelta(minutes=applied)
        return EscalationDecision(payment_key, since, entry_version, entry_window,
                                  policy.version, policy.window_minutes, applied, due,
                                  applied_version)

    def due_for_escalation(self, payment_keys: Iterable[str]) -> list[EscalationDecision]:
        """Decisions for keys that are due and not already escalated."""
        out = []
        for key in payment_keys:
            if self.escalation(key) is not None:
                continue
            d = self.evaluate(key)
            if d.due:
                out.append(d)
        return out

    def _build_record(self, decision: EscalationDecision, reason: str,
                      release_hash: str) -> EscalationRecord:
        if not decision.due:
            raise PolicyError(f"{decision.payment_key} is not due for escalation")
        if self.escalation(decision.payment_key) is not None:
            raise PolicyError(f"{decision.payment_key} already escalated")
        return EscalationRecord(
            decision.payment_key, _clean(reason, "reason"),
            decision.entry_policy_version, decision.entry_window_minutes,
            decision.sweep_policy_version, decision.sweep_window_minutes,
            decision.applied_window_minutes, release_hash, self._clock(),
            decision.applied_policy_version,
        )

    def _insert_escalation(self, rec: EscalationRecord) -> None:
        self._conn.execute(
            "INSERT INTO governed_escalations (payment_key, reason, "
            "entry_policy_version, entry_window_minutes, sweep_policy_version, "
            "sweep_window_minutes, applied_window_minutes, release_hash, "
            "escalated_at, applied_policy_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rec.payment_key, rec.reason, rec.entry_policy_version,
             rec.entry_window_minutes, rec.sweep_policy_version,
             rec.sweep_window_minutes, rec.applied_window_minutes,
             rec.release_hash, _iso(rec.escalated_at), rec.applied_policy_version),
        )

    def record_escalation(self, decision: EscalationDecision,
                          reason: str = "unknown_past_threshold") -> EscalationRecord:
        rec = self._build_record(decision, reason, self._release_hash())
        with self._conn:
            self._insert_escalation(rec)
        return rec

    def record_escalation_in_transaction(self, decision: EscalationDecision,
                                         reason: str,
                                         release_hash: str) -> EscalationRecord:
        """Write the escalation inside a transaction the caller already opened.

        It never commits or rolls back. The durable store calls it between its
        own BEGIN and COMMIT so the escalation, its notification and this
        policy evidence are written together or not at all. The caller passes
        the release hash in, so no subprocess runs while the write lock is held.
        """
        rec = self._build_record(decision, reason, release_hash)
        self._insert_escalation(rec)
        return rec

    def escalation(self, payment_key: str) -> Optional[EscalationRecord]:
        row = self._conn.execute(
            "SELECT payment_key, reason, entry_policy_version, entry_window_minutes, "
            "sweep_policy_version, sweep_window_minutes, applied_window_minutes, "
            "release_hash, escalated_at, applied_policy_version FROM governed_escalations "
            "WHERE payment_key = ?", (payment_key,),
        ).fetchone()
        if row is None:
            return None
        return EscalationRecord(*row[:8], _parse(row[8]), row[9])

    # ----------------------------------------------------------- resolvers
    def grant_resolver(self, resolver: str, granted_by: str) -> None:
        resolver = _clean(resolver, "resolver")
        granted_by = _clean(granted_by, "granted_by")
        if resolver == granted_by:
            raise SegregationOfDutiesError("a person cannot grant themselves resolver rights")
        with self._conn:
            self._conn.execute(
                "INSERT INTO resolver_grants (resolver, granted_by, granted_at) "
                "VALUES (?, ?, ?)", (resolver, granted_by, _iso(self._clock())),
            )

    def authorize_resolver(self, payment_key: str, resolver: str) -> None:
        """Raise unless resolver may resolve this escalation.

        Call this before durable resolve_unknown(). It checks the grant and
        that the resolver had no hand in the policy versions applied.
        """
        resolver = _clean(resolver, "resolver")
        rec = self.escalation(payment_key)
        if rec is None:
            raise PolicyError(f"{payment_key} has not been escalated")
        if not self._conn.execute(
            "SELECT 1 FROM resolver_grants WHERE resolver = ?", (resolver,)
        ).fetchone():
            raise NotAuthorizedError(f"{resolver} has no resolver grant")
        for v in {rec.entry_policy_version, rec.sweep_policy_version}:
            pv = self.version(v)
            if resolver in (pv.proposed_by, pv.approved_by):
                raise SegregationOfDutiesError(
                    f"{resolver} proposed or approved policy version {v} "
                    f"applied to {payment_key}")
