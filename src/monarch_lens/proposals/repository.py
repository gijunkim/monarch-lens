"""Stateful, encrypted, local-only proposal storage."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from monarch_lens.storage import EncryptedDatabase
from monarch_lens.storage.errors import StorageError

ProposalState = Literal[
    "draft",
    "presented",
    "approved",
    "applying",
    "verified",
    "failed",
    "expired",
]
ProposalKind = Literal["budget"]

_BUDGET_BY_ID = "SELECT * FROM proposals WHERE proposal_kind = 'budget' AND proposal_id = ?"
_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}\Z")
_METHOD_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}\Z")
_ACTOR_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
_STATES = frozenset({"draft", "presented", "approved", "applying", "verified", "failed", "expired"})
_KINDS = frozenset({"budget"})
_TRANSITIONS: dict[ProposalState, frozenset[ProposalState]] = {
    "draft": frozenset({"presented", "expired"}),
    "presented": frozenset({"approved", "expired"}),
    "approved": frozenset({"expired"}),
    "applying": frozenset(),
    "verified": frozenset(),
    "failed": frozenset(),
    "expired": frozenset(),
}


class ProposalError(StorageError):
    """A local proposal could not be safely created or transitioned."""


@dataclass(frozen=True, slots=True)
class ProposalEvent:
    event_id: int
    proposal_id: str
    from_state: ProposalState | None
    to_state: ProposalState
    occurred_at: datetime
    actor: str
    details: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ProposalRecord:
    proposal_id: str
    proposal_kind: ProposalKind
    state: ProposalState
    created_at: datetime
    expires_at: datetime
    evidence_range_start: str
    evidence_range_end: str
    method_version: str
    proposal_hash: bytes
    payload: Mapping[str, object]


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise ProposalError("Stored proposal timestamp is invalid.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ProposalError("Stored proposal timestamp is invalid.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ProposalError("Stored proposal timestamp is invalid.")
    return parsed.astimezone(UTC)


def _timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ProposalError("Proposal timestamps must include a timezone.")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _identifier(value: object, *, label: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ProposalError(f"The proposal {label} is invalid.")
    return value


def canonical_payload(payload: Mapping[str, object]) -> tuple[str, bytes]:
    """Canonicalize a bounded JSON object and derive its immutable hash."""

    if not isinstance(payload, Mapping) or len(payload) > 200:
        raise ProposalError("The proposal payload is invalid.")
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError):
        raise ProposalError("The proposal payload is invalid.") from None
    if len(encoded.encode("utf-8")) > 65_536:
        raise ProposalError("The proposal payload is too large.")
    return encoded, hashlib.sha256(encoded.encode("utf-8")).digest()


def _record_from_row(row: Mapping[str, object]) -> ProposalRecord:
    kind = row["proposal_kind"]
    state = row["state"]
    if kind not in _KINDS or state not in _STATES:
        raise ProposalError("Stored proposal state is invalid.")
    raw_hash = row["proposal_hash"]
    if not isinstance(raw_hash, bytes) or len(raw_hash) != 32:
        raise ProposalError("Stored proposal hash is invalid.")
    raw_payload = row["payload_json"]
    if not isinstance(raw_payload, str):
        raise ProposalError("Stored proposal payload is invalid.")
    try:
        payload: object = json.loads(raw_payload)
    except (json.JSONDecodeError, RecursionError):
        raise ProposalError("Stored proposal payload is invalid.") from None
    if not isinstance(payload, dict):
        raise ProposalError("Stored proposal payload is invalid.")
    canonical_text, expected_hash = canonical_payload(payload)
    if raw_payload != canonical_text or not hmac.compare_digest(raw_hash, expected_hash):
        raise ProposalError("Stored proposal payload integrity check failed.")
    return ProposalRecord(
        proposal_id=_identifier(row["proposal_id"], label="identifier", pattern=_ID_PATTERN),
        proposal_kind=cast(ProposalKind, kind),
        state=cast(ProposalState, state),
        created_at=_parse_timestamp(row["created_at"]),
        expires_at=_parse_timestamp(row["expires_at"]),
        evidence_range_start=_identifier(
            row["evidence_range_start"],
            label="evidence start",
            pattern=re.compile(r"\d{4}-\d{2}-\d{2}\Z"),
        ),
        evidence_range_end=_identifier(
            row["evidence_range_end"],
            label="evidence end",
            pattern=re.compile(r"\d{4}-\d{2}-\d{2}\Z"),
        ),
        method_version=_identifier(
            row["method_version"], label="method version", pattern=_METHOD_PATTERN
        ),
        proposal_hash=raw_hash,
        payload=cast(Mapping[str, object], payload),
    )


class ProposalRepository:
    """Persist only local, redacted proposal documents inside SQLCipher."""

    def __init__(self, database: EncryptedDatabase) -> None:
        self._database = database

    def create_draft(
        self,
        *,
        proposal_id: str,
        proposal_kind: ProposalKind,
        created_at: datetime,
        expires_at: datetime,
        evidence_range_start: str,
        evidence_range_end: str,
        method_version: str,
        payload: Mapping[str, object],
        actor: str = "budget_engine",
        supersede_existing_drafts: bool = True,
    ) -> ProposalRecord:
        proposal_id = _identifier(proposal_id, label="identifier", pattern=_ID_PATTERN)
        if proposal_kind not in _KINDS:
            raise ProposalError("The proposal kind is invalid.")
        method_version = _identifier(
            method_version, label="method version", pattern=_METHOD_PATTERN
        )
        actor = _identifier(actor, label="actor", pattern=_ACTOR_PATTERN)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", evidence_range_start) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", evidence_range_end
        ):
            raise ProposalError("The proposal evidence range is invalid.")
        created_text = _timestamp(created_at)
        expires_text = _timestamp(expires_at)
        encoded, proposal_hash = canonical_payload(payload)
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    existing = connection.execute(
                        _BUDGET_BY_ID,
                        (proposal_id,),
                    ).fetchone()
                    if existing is not None:
                        record = _record_from_row(existing)
                        if record.proposal_hash != proposal_hash:
                            raise ProposalError(
                                "The proposal identifier already has different content."
                            )
                    else:
                        superseded = []
                        if supersede_existing_drafts:
                            superseded = connection.execute(
                                """
                                SELECT proposal_id
                                FROM proposals
                                WHERE proposal_kind = ?
                                  AND state = 'draft'
                                  AND evidence_range_start = ?
                                  AND evidence_range_end = ?
                                  AND proposal_id <> ?
                                """,
                                (
                                    proposal_kind,
                                    evidence_range_start,
                                    evidence_range_end,
                                    proposal_id,
                                ),
                            ).fetchall()
                        for old_row in superseded:
                            old_id = old_row["proposal_id"]
                            connection.execute(
                                "UPDATE proposals SET state = 'expired' WHERE proposal_id = ?",
                                (old_id,),
                            )
                            connection.execute(
                                """
                                INSERT INTO proposal_events (
                                    proposal_id, from_state, to_state, occurred_at,
                                    actor, details_json
                                ) VALUES (?, 'draft', 'expired', ?, ?, ?)
                                """,
                                (
                                    old_id,
                                    created_text,
                                    actor,
                                    '{"reason":"superseded_by_new_budget_draft"}',
                                ),
                            )
                        connection.execute(
                            """
                            INSERT INTO proposals (
                                proposal_id, proposal_kind, state, created_at, expires_at,
                                evidence_range_start, evidence_range_end, method_version,
                                proposal_hash, payload_json
                            ) VALUES (?, ?, 'draft', ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                proposal_id,
                                proposal_kind,
                                created_text,
                                expires_text,
                                evidence_range_start,
                                evidence_range_end,
                                method_version,
                                proposal_hash,
                                encoded,
                            ),
                        )
                        connection.execute(
                            """
                            INSERT INTO proposal_events (
                                proposal_id, from_state, to_state, occurred_at, actor, details_json
                            ) VALUES (?, NULL, 'draft', ?, ?, '{}')
                            """,
                            (proposal_id, created_text, actor),
                        )
                        row = connection.execute(
                            _BUDGET_BY_ID,
                            (proposal_id,),
                        ).fetchone()
                        if row is None:
                            raise ProposalError("The draft proposal could not be read back safely.")
                        record = _record_from_row(row)
                    connection.execute("COMMIT")
                    return record
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
        except ProposalError:
            raise
        except StorageError:
            raise
        except Exception:
            raise ProposalError("The local proposal could not be stored safely.") from None

    def get(self, proposal_id: str) -> ProposalRecord | None:
        proposal_id = _identifier(proposal_id, label="identifier", pattern=_ID_PATTERN)
        try:
            with self._database.connection() as connection:
                row = connection.execute(
                    _BUDGET_BY_ID,
                    (proposal_id,),
                ).fetchone()
        except StorageError:
            raise
        except Exception:
            raise ProposalError("The local proposal could not be read safely.") from None
        return _record_from_row(row) if row is not None else None

    def list(self, *, limit: int = 50) -> tuple[ProposalRecord, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ProposalError("The proposal list limit is invalid.")
        try:
            with self._database.connection() as connection:
                rows = connection.execute(
                    """
                    SELECT * FROM proposals WHERE proposal_kind = 'budget'
                    ORDER BY created_at DESC, proposal_id COLLATE BINARY
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        except StorageError:
            raise
        except Exception:
            raise ProposalError("The local proposals could not be read safely.") from None
        return tuple(_record_from_row(row) for row in rows)

    def transition(
        self,
        proposal_id: str,
        *,
        to_state: ProposalState,
        actor: str,
        details: Mapping[str, object] | None = None,
    ) -> ProposalRecord:
        proposal_id = _identifier(proposal_id, label="identifier", pattern=_ID_PATTERN)
        actor = _identifier(actor, label="actor", pattern=_ACTOR_PATTERN)
        if to_state not in _STATES:
            raise ProposalError("The proposal target state is invalid.")
        encoded_details, _ = canonical_payload(details or {})
        occurred = _timestamp(datetime.now(UTC))
        try:
            with self._database.connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    row = connection.execute(
                        _BUDGET_BY_ID,
                        (proposal_id,),
                    ).fetchone()
                    if row is None:
                        raise ProposalError("The proposal does not exist.")
                    current = _record_from_row(row)
                    if to_state not in _TRANSITIONS[current.state]:
                        raise ProposalError("The proposal state transition is not allowed.")
                    connection.execute(
                        "UPDATE proposals SET state = ? WHERE proposal_id = ? AND state = ?",
                        (to_state, proposal_id, current.state),
                    )
                    connection.execute(
                        """
                        INSERT INTO proposal_events (
                            proposal_id, from_state, to_state, occurred_at, actor, details_json
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (proposal_id, current.state, to_state, occurred, actor, encoded_details),
                    )
                    updated = connection.execute(
                        _BUDGET_BY_ID,
                        (proposal_id,),
                    ).fetchone()
                    if updated is None:
                        raise ProposalError("The transitioned proposal could not be read safely.")
                    result = _record_from_row(updated)
                    connection.execute("COMMIT")
                    return result
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
        except ProposalError:
            raise
        except StorageError:
            raise
        except Exception:
            raise ProposalError("The proposal transition could not be stored safely.") from None
