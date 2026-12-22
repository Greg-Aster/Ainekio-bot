"""Persistent receipts at the adapter's physical acceptance boundary."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import threading
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from time import time
from typing import Any, AsyncIterator, Callable, Iterator, Mapping

from gateway.server.service import GatewayError


class ActionConflictError(GatewayError):
    """A delivery cannot replace the immutable action bearing this ID."""


def encoded(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def compact_action_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Replace raw speechAudio PCM blobs with deterministic digest metadata once dispatched."""
    out = dict(payload)
    if out.get("type") == "speechAudio" and isinstance(out.get("pcm"), str):
        pcm_b64 = out.pop("pcm")
        try:
            raw_bytes = base64.b64decode(pcm_b64, validate=False)
            out["pcmBytes"] = len(raw_bytes)
            out["pcmSha256"] = hashlib.sha256(raw_bytes).hexdigest()
        except Exception:
            out["pcmChars"] = len(pcm_b64)
            out["pcmSha256"] = hashlib.sha256(pcm_b64.encode("utf-8")).hexdigest()
    return out


class ActionReceipts:
    def __init__(self, path: str) -> None:
        if not path:
            raise ValueError("adapter receipt database path is required")
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS body_owner (
              body_id TEXT PRIMARY KEY, generation INTEGER NOT NULL, execution_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS actions (
              id TEXT PRIMARY KEY, payload TEXT NOT NULL, accepted TEXT NOT NULL,
              state TEXT NOT NULL, wire TEXT, result TEXT, updated REAL NOT NULL, observation_recorded INTEGER NOT NULL DEFAULT 0,
              cancellation_only INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS delivery (
              id TEXT PRIMARY KEY, action_id TEXT, envelope TEXT NOT NULL, created REAL NOT NULL);
        """)
        if "cancellation_only" not in {row[1] for row in self.db.execute("PRAGMA table_info(actions)")}:
            self.db.execute("ALTER TABLE actions ADD COLUMN cancellation_only INTEGER NOT NULL DEFAULT 0")
        self._compact_dispatched_speech_payloads()
        if path != ":memory:":
            os.chmod(path, 0o600)

    def _compact_dispatched_speech_payloads(self) -> int:
        rows = self.db.execute(
            "SELECT id, payload FROM actions WHERE state != 'received' AND instr(payload, '\"pcm\":') > 0"
        ).fetchall()
        if not rows:
            return 0
        with self.transaction():
            updated = 0
            for row in rows:
                parsed = json.loads(row["payload"])
                compacted = encoded(compact_action_payload(parsed))
                if compacted != row["payload"]:
                    self.db.execute("UPDATE actions SET payload=? WHERE id=?", (compacted, row["id"]))
                    updated += 1
            return updated

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def action(self, action_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._action(action_id)

    def _action(self, action_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()

    def _assert_owner(self, action: Mapping[str, Any], *, advance: bool) -> None:
        lease = action.get("bodyLease")
        if action.get("type") == "speechAudio":
            return
        if not isinstance(lease, dict) or not isinstance(lease.get("bodyId"), str) or not isinstance(lease.get("executionId"), str) or type(lease.get("generation")) is not int or lease["generation"] < 1:
            raise GatewayError("physical action requires a Coordinator body lease")
        owner_key = encoded([lease["bodyId"], "display"]) if action.get("type") == "faceExpression" else lease["bodyId"]
        current = self.db.execute("SELECT * FROM body_owner WHERE body_id=?", (owner_key,)).fetchone()
        if current and (lease["generation"] < current["generation"] or (lease["generation"] == current["generation"] and lease["executionId"] != current["execution_id"])):
            raise GatewayError("stale body ownership")
        if not advance and (not current or current["generation"] != lease["generation"] or current["execution_id"] != lease["executionId"]):
            raise GatewayError("body ownership changed before dispatch")
        if advance:
            self.db.execute("INSERT INTO body_owner VALUES (?,?,?) ON CONFLICT(body_id) DO UPDATE SET generation=excluded.generation, execution_id=excluded.execution_id", (owner_key, lease["generation"], lease["executionId"]))

    def receive(self, action: dict[str, Any], accepted: Mapping[str, object]) -> dict[str, Any]:
        payload = {key: value for key, value in action.items() if key != "timing"}
        comparable = encoded(compact_action_payload(payload))
        with self.transaction():
            previous = self._action(str(action["id"]))
            if previous:
                if previous["cancellation_only"]:
                    if json.loads(previous["payload"])["bodyLease"] != payload.get("bodyLease"):
                        raise ActionConflictError("cancelled action id reused for a different body owner")
                    return json.loads(previous["result"])
                if encoded(compact_action_payload(json.loads(previous["payload"]))) != comparable:
                    raise ActionConflictError("action id reused with different content")
                return json.loads(previous["result"] or previous["accepted"])
            self._assert_owner(payload, advance=True)
            # Keep raw PCM only while state == 'received' so pre-admission reconnect
            # can still play unstarted speech; begin() and terminal feedback compact it.
            self.db.execute("INSERT INTO actions(id,payload,accepted,state,updated) VALUES (?,?,?,'received',?)", (action["id"], encoded(payload), encoded(accepted), time()))
            return dict(accepted)

    def begin(self, action_id: str, wire: Mapping[str, object]) -> None:
        with self.transaction():
            row = self._action(action_id)
            if row is None or row["state"] != "received":
                raise GatewayError("action was already started or completed")
            parsed_payload = json.loads(row["payload"])
            self._assert_owner(parsed_payload, advance=False)
            compacted = encoded(compact_action_payload(parsed_payload))
            self.db.execute(
                "UPDATE actions SET state='started',payload=?,wire=?,updated=? WHERE id=?",
                (compacted, encoded(wire), time(), action_id),
            )

    def request_cancel(self, action_id: str, lease: object, cancelled: Mapping[str, object]) -> sqlite3.Row:
        with self.transaction():
            row = self._action(action_id)
            if row is None:
                if not isinstance(lease, dict) or not isinstance(lease.get("bodyId"), str) or not isinstance(lease.get("executionId"), str) or type(lease.get("generation")) is not int or lease["generation"] < 1:
                    raise ActionConflictError("cancellation requires the dispatched body lease")
                # Cancellation may overtake the original delivery. Persist its
                # receipt before ACK so a late original can never execute.
                self.db.execute("INSERT INTO actions(id,payload,accepted,state,result,updated,cancellation_only) VALUES (?,?,?,'terminal',?,?,1)",
                    (action_id, encoded({"id": action_id, "bodyLease": lease}), encoded(cancelled), encoded(cancelled), time()))
                return self._action(action_id)
            payload = json.loads(row["payload"])
            if payload.get("type") != "speechAudio" and payload.get("bodyLease") != lease:
                raise ActionConflictError("cancellation identifies a different body owner")
            if row["state"] != "terminal":
                self._assert_owner(payload, advance=False)
                self.db.execute("UPDATE actions SET state='cancelling',updated=? WHERE id=?", (time(), action_id))
            return row

    def _acquire_dispatch(self, action_id: str, expected_state: str = "started") -> None:
        self._lock.acquire()
        try:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._action(action_id)
            if row is None or row["state"] != expected_state:
                raise GatewayError("action is not awaiting wire dispatch")
            self._assert_owner(json.loads(row["payload"]), advance=False)
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            self._lock.release()
            raise

    def _release_dispatch(self) -> None:
        try:
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        finally:
            self._lock.release()

    @asynccontextmanager
    async def dispatch(self, action_id: str, wire: Mapping[str, object],
        before_send: Callable[[], None] | None = None, *, body_command: bool = False) -> AsyncIterator[None]:
        # This commit precedes any physical send, so a crash can never replay a
        # possibly accepted action. The following transaction fences the actual
        # bounded socket send, not merely preparation before an await.
        await asyncio.to_thread(self.begin, action_id, wire)
        async with self._wire_guard(action_id, "started"):
            if before_send is not None:
                before_send()
            if body_command:
                row = self._action(action_id)
                saved, payload = json.loads(row["wire"]), json.loads(row["payload"])
                if isinstance(payload.get("sessionId"), str):
                    # Capture only this admitted dispatch, while both the wire
                    # lock and receipt guard are held. Never sample a newer
                    # manual command when its delayed terminal receipt arrives.
                    saved["interpretationBody"] = [payload["sessionId"], saved.get("gatewayInstance"),
                        saved.get("robotId"), saved.get("epoch"), saved.get("sequence")]
                    self.db.execute("UPDATE actions SET wire=?,updated=? WHERE id=?", (encoded(saved), time(), action_id))
            yield

    def _prepare_walk_update(self, action_id: str, lease: object, context: Mapping[str, object],
        revision: int, sequence: int) -> None:
        with self.transaction():
            row = self._action(action_id)
            if row is None or row["state"] != "started" or row["wire"] is None:
                raise GatewayError("walk action is not active")
            payload, wire = json.loads(row["payload"]), json.loads(row["wire"])
            if payload.get("bodyLease") != lease:
                raise ActionConflictError("walk update identifies a different body owner")
            self._assert_owner(payload, advance=False)
            if any(wire.get(key) != value for key, value in context.items()):
                raise ActionConflictError("walk update belongs to a different control session")
            previous = wire.get("walkUpdate", {})
            if revision <= previous.get("revision", 0):
                raise ActionConflictError("walk update revision was already consumed")
            wire["walkUpdate"] = {"revision": revision, "sequence": sequence, "dispatched": False}
            self.db.execute("UPDATE actions SET wire=?,updated=? WHERE id=?", (encoded(wire), time(), action_id))

    @asynccontextmanager
    async def walk_update_dispatch(self, action_id: str, lease: object, context: Mapping[str, object],
        revision: int, sequence: int, before_send: Callable[[], None]) -> AsyncIterator[None]:
        # Reserve the revision durably before any physical send. Updates retain
        # the original command's receipt and never create a second body lease.
        await asyncio.to_thread(self._prepare_walk_update, action_id, lease, context, revision, sequence)
        async with self._wire_guard(action_id, "started"):
            row = self._action(action_id)
            wire = json.loads(row["wire"])
            update = wire["walkUpdate"]
            if update["revision"] != revision or update["sequence"] != sequence:
                raise ActionConflictError("walk update was superseded before dispatch")
            before_send()
            update["dispatched"] = True
            self.db.execute("UPDATE actions SET wire=?,updated=? WHERE id=?", (encoded(wire), time(), action_id))
            yield

    @asynccontextmanager
    async def cancellation_dispatch(self, action_id: str, before_send: Callable[[], None] | None = None,
        sequence: int | None = None) -> AsyncIterator[None]:
        async with self._wire_guard(action_id, "cancelling"):
            if before_send is not None:
                before_send()
            if sequence is not None:
                row = self._action(action_id)
                wire, payload = json.loads(row["wire"]), json.loads(row["payload"])
                wire["cancellationBody"] = [payload.get("sessionId"), wire.get("gatewayInstance"),
                    wire.get("robotId"), wire.get("epoch"), sequence]
                wire["interpretationBody"] = wire["cancellationBody"]
                self.db.execute("UPDATE actions SET wire=?,updated=? WHERE id=?", (encoded(wire), time(), action_id))
            yield

    @asynccontextmanager
    async def _wire_guard(self, action_id: str, state: str) -> AsyncIterator[None]:
        acquisition = asyncio.create_task(asyncio.to_thread(self._acquire_dispatch, action_id, state))
        try:
            await asyncio.shield(acquisition)
        except asyncio.CancelledError:
            # Cancelling a coroutine cannot cancel SQLite's worker thread.
            # Transfer cleanup to the acquisition itself: another cancellation
            # must not interrupt an await and abandon a subsequently held lock.
            def release_acquired(task: asyncio.Task[None]) -> None:
                if not task.cancelled() and task.exception() is None:
                    self._release_dispatch()
            acquisition.add_done_callback(release_acquired)
            raise
        try:
            yield
        finally:
            # This thread already owns the guard transaction. Pool
            # workers can all be waiting for its lock; release must not queue
            # behind those waiters. COMMIT performs no robot or network I/O.
            self._release_dispatch()

    def queue_feedback(self, envelope: dict[str, Any]) -> dict[str, Any]:
        feedback = envelope["feedback"]
        with self.transaction():
            row = self._action(str(feedback.get("actionId", "")))
            if row and feedback["type"] != "accepted":
                wire = json.loads(row["wire"]) if row["wire"] else {}
                for evidence in ("cancellationBody", "interpretationBody"):
                    if evidence in wire:
                        feedback = {**feedback, "data": {**feedback.get("data", {}), evidence: wire[evidence]}}
                previous = json.loads(row["result"]) if row["result"] else None
                reconciles_ended = (previous is not None and previous["type"] == "outcome_unknown"
                    and previous.get("data", {}).get("executionEnded") is True and feedback["type"] != "outcome_unknown")
                if previous and (row["state"] == "terminal" and not reconciles_ended or previous["id"] == feedback["id"]):
                    # Natural completion and cancellation can race. The first
                    # committed terminal receipt is returned to both callers.
                    feedback = previous
                compacted = encoded(compact_action_payload(json.loads(row["payload"])))
                self.db.execute("UPDATE actions SET state=?,payload=?,result=?,observation_recorded=?,updated=? WHERE id=?", (
                    "outcome_unknown" if feedback["type"] == "outcome_unknown" and feedback.get("data", {}).get("executionEnded") is not True else "terminal",
                    compacted, encoded(feedback), row["observation_recorded"] if previous == feedback else 0,
                    time(), feedback["actionId"]))
                # A later Stop receipt is not a correlated terminal receipt for
                # an earlier action. Preserve that action's explicit uncertainty.
            message = {**envelope, "feedback": feedback}
            return self._queue(str(feedback["id"]), feedback.get("actionId"), message)

    def _queue(self, message_id: str, action_id: str | None, envelope: Mapping[str, object]) -> dict[str, Any]:
        previous = self.db.execute("SELECT envelope FROM delivery WHERE id=?", (message_id,)).fetchone()
        if previous:
            if previous[0] != encoded(envelope):
                raise GatewayError("delivery id reused with different content")
            return json.loads(previous[0])
        self.db.execute("INSERT INTO delivery VALUES (?,?,?,?)", (message_id, action_id, encoded(envelope), time()))
        if action_id and envelope.get("type") == "environment.observation":
            self.db.execute("UPDATE actions SET observation_recorded=1 WHERE id=?", (action_id,))
        return dict(envelope)

    def queue(self, message_id: str, action_id: str | None, envelope: Mapping[str, object]) -> dict[str, Any]:
        with self.transaction():
            return self._queue(message_id, action_id, envelope)

    def acknowledge(self, message_id: str) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM delivery WHERE id=?", (message_id,))

    def pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT envelope FROM delivery ORDER BY created,id")]

    def recoverable(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.db.execute("SELECT * FROM actions WHERE state != 'terminal' OR observation_recorded=0 ORDER BY updated"))

    def acknowledge_synthetic_actions(self, prefix: str = "qual-") -> int:
        if not isinstance(prefix, str) or not prefix:
            raise ValueError("synthetic action prefix must be non-empty")
        like_pattern = f"{prefix}%"
        with self.transaction():
            marked = self.db.execute(
                "UPDATE actions SET observation_recorded=1 WHERE id LIKE ? AND state='terminal' AND observation_recorded=0",
                (like_pattern,),
            ).rowcount
            cleared = self.db.execute(
                "DELETE FROM delivery WHERE action_id LIKE ?",
                (like_pattern,),
            ).rowcount
            self.db.execute(
                "DELETE FROM body_owner WHERE execution_id LIKE ?",
                (like_pattern,),
            )
            return marked + cleared

    def prune(self, before: float) -> None:
        with self.transaction():
            self.db.execute("DELETE FROM actions WHERE state='terminal' AND observation_recorded=1 AND updated<? AND NOT EXISTS (SELECT 1 FROM delivery WHERE action_id=actions.id)", (before,))

    def close(self) -> None:
        with self._lock:
            self.db.close()
