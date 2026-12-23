from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import re
from time import monotonic
from typing import Awaitable, Callable, Mapping
from uuid import uuid4


UTTERANCE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_.:-]{1,200}$")
EXECUTION_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_.:-]{1,160}$")

DEFAULT_ARM_TIMEOUT_MS = 900
MAX_ARM_TIMEOUT_MS = 1000
DEFAULT_FACE_TAIL_HOLD_SECONDS = 0.180
DEFAULT_FACE_HARDWARE_CEILING_MS = 15_000
DEFAULT_MAX_BEAT_SERIALIZATION_SECONDS = 12.0
DEFAULT_PLACEHOLDER_ARRIVAL_TIMEOUT_SECONDS = 1.200
DEFAULT_SYNTHESIS_LEASE_SECONDS = 10.0
DEFAULT_PLAYBACK_WATCHDOG_GRACE_SECONDS = 3.0
COMPLETED_ENVELOPE_HISTORY_LIMIT = 64


def _current_task_or_none() -> asyncio.Task[object] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass(frozen=True)
class ActionCoarticulation:
    utterance_id: str
    execution_id: str | None = None
    beat_index: int = 0
    after_utterance_id: str | None = None
    sync_on: str = "speech_onset"
    arm_timeout_ms: int = DEFAULT_ARM_TIMEOUT_MS
    sustain_face: bool = True
    has_explicit_face: bool = False


def parse_action_coarticulation(
    action: Mapping[str, object],
) -> ActionCoarticulation | None:
    raw = action.get("coarticulation")
    if not isinstance(raw, Mapping):
        return None
    raw_utterance_id = raw.get("utteranceId")
    if not isinstance(raw_utterance_id, str):
        return None
    utterance_id = raw_utterance_id.strip()
    if not utterance_id or UTTERANCE_ID_PATTERN.fullmatch(utterance_id) is None:
        return None

    raw_exec = raw.get("executionId")
    if not isinstance(raw_exec, str) or not raw_exec.strip():
        lease = action.get("bodyLease")
        raw_exec = lease.get("executionId") if isinstance(lease, Mapping) else None
    execution_id = (
        raw_exec.strip()
        if isinstance(raw_exec, str)
        and raw_exec.strip()
        and EXECUTION_ID_PATTERN.fullmatch(raw_exec.strip()) is not None
        else None
    )

    raw_beat = raw.get("beatIndex")
    beat_index = raw_beat if type(raw_beat) is int and 0 <= raw_beat <= 1024 else 0

    raw_after = raw.get("afterUtteranceId")
    after_utterance_id = (
        raw_after.strip()
        if isinstance(raw_after, str)
        and raw_after.strip()
        and raw_after.strip() != utterance_id
        and UTTERANCE_ID_PATTERN.fullmatch(raw_after.strip()) is not None
        else None
    )

    raw_sync = raw.get("syncOn")
    sync_on = (
        raw_sync.strip()
        if isinstance(raw_sync, str) and raw_sync.strip() in {"speech_onset", "immediate"}
        else "speech_onset"
    )

    raw_timeout = raw.get("armTimeoutMs")
    if type(raw_timeout) is int:
        arm_timeout_ms = max(0, min(MAX_ARM_TIMEOUT_MS, raw_timeout))
    else:
        arm_timeout_ms = DEFAULT_ARM_TIMEOUT_MS if sync_on == "speech_onset" else 0

    raw_sustain = raw.get("sustainFaceUntilSpeechEnd")
    sustain_face = (
        raw_sustain
        if type(raw_sustain) is bool
        else (sync_on == "speech_onset")
    )

    has_explicit_face = raw.get("hasExplicitFace") is True

    return ActionCoarticulation(
        utterance_id=utterance_id,
        execution_id=execution_id,
        beat_index=beat_index,
        after_utterance_id=after_utterance_id,
        sync_on=sync_on,
        arm_timeout_ms=arm_timeout_ms,
        sustain_face=sustain_face,
        has_explicit_face=has_explicit_face,
    )


@dataclass
class CoarticulatedActionHandle:
    action_id: str
    robot_id: str
    epoch: int | None
    kind: str
    name: str | None
    spec: ActionCoarticulation
    envelope: UtteranceEnvelope
    cancelled_event: asyncio.Event = field(default_factory=asyncio.Event)
    trigger: str = "pending"
    released_at: float | None = None
    completed: bool = False


@dataclass
class UtteranceEnvelope:
    robot_id: str
    epoch: int | None
    scope_key: str
    utterance_id: str
    execution_id: str | None
    beat_index: int
    created_at: float
    face_token: str
    is_placeholder: bool = False
    expects_speech: bool = False
    sustain_face: bool = False
    head_of_line: bool = False
    arm_started_at: float | None = None
    arm_timed_out: bool = False
    synthesizing: bool = False
    watchdog_deadline: float | None = None
    speech_seen: bool = False
    speech_active: bool = False
    speech_finished: bool = False
    expected_chunks: int = 1
    active_chunks: set[int] = field(default_factory=set)
    completed_chunks: set[int] = field(default_factory=set)
    active_actions: dict[str, CoarticulatedActionHandle] = field(default_factory=dict)
    seen_actions: bool = False
    face_submitted: bool = False
    face_released: bool = False
    last_face_expr: str | None = None
    serialization_done: bool = False
    cancelled: bool = False
    head_of_line_event: asyncio.Event = field(default_factory=asyncio.Event)
    speech_onset_event: asyncio.Event = field(default_factory=asyncio.Event)
    synth_ended_event: asyncio.Event = field(default_factory=asyncio.Event)
    fail_open_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled_event: asyncio.Event = field(default_factory=asyncio.Event)
    placeholder_task: asyncio.Task[None] | None = None
    synth_lease_task: asyncio.Task[None] | None = None
    serialization_watchdog_task: asyncio.Task[None] | None = None
    tail_release_task: asyncio.Task[None] | None = None


class UtteranceCoarticulator:
    """Tier-2 deterministic speech/face/motion beat synchronizer with fail-open leases."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        release_face: Callable[[str, int | None, str], Awaitable[None]],
        renew_face: Callable[[str, int | None, str, str, int], Awaitable[None]],
        face_tail_hold_s: float = DEFAULT_FACE_TAIL_HOLD_SECONDS,
        face_hardware_ceiling_ms: int = DEFAULT_FACE_HARDWARE_CEILING_MS,
        max_beat_serialization_s: float = DEFAULT_MAX_BEAT_SERIALIZATION_SECONDS,
        placeholder_arrival_timeout_s: float = DEFAULT_PLACEHOLDER_ARRIVAL_TIMEOUT_SECONDS,
        synth_lease_s: float = DEFAULT_SYNTHESIS_LEASE_SECONDS,
        playback_watchdog_grace_s: float = DEFAULT_PLAYBACK_WATCHDOG_GRACE_SECONDS,
    ) -> None:
        self.clock = clock
        self._release_face = release_face
        self._renew_face = renew_face
        self.face_tail_hold_s = max(0.0, float(face_tail_hold_s))
        self.face_hardware_ceiling_ms = max(1000, int(face_hardware_ceiling_ms))
        self.max_beat_serialization_s = max(0.1, float(max_beat_serialization_s))
        self.placeholder_arrival_timeout_s = max(0.05, float(placeholder_arrival_timeout_s))
        self.synth_lease_s = max(0.05, float(synth_lease_s))
        self.playback_watchdog_grace_s = max(0.05, float(playback_watchdog_grace_s))

        self._envelopes: dict[tuple[str, str], UtteranceEnvelope] = {}
        self._scope_queues: dict[tuple[str, str], deque[UtteranceEnvelope]] = {}
        self._actions: dict[str, CoarticulatedActionHandle] = {}
        self._completed_utterances: OrderedDict[tuple[str, str], bool] = OrderedDict()
        self._background_tasks: set[asyncio.Task[None]] = set()

    def _spawn(self, coro: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _remember_completed(self, key: tuple[str, str]) -> None:
        self._completed_utterances[key] = True
        self._completed_utterances.move_to_end(key)
        while len(self._completed_utterances) > COMPLETED_ENVELOPE_HISTORY_LIMIT:
            self._completed_utterances.popitem(last=False)

    @staticmethod
    def _scope_key(execution_id: str | None, utterance_id: str) -> str:
        if execution_id:
            return f"exec:{execution_id}"
        if ":step:" in utterance_id:
            return f"exec:{utterance_id.split(':step:', 1)[0]}"
        return f"utt:{utterance_id}"

    def _get_or_create_envelope(
        self,
        *,
        robot_id: str,
        epoch: int | None,
        utterance_id: str,
        execution_id: str | None = None,
        beat_index: int = 0,
        is_placeholder: bool = False,
        expects_speech: bool = False,
        sustain_face: bool = False,
        insert_before_utterance_id: str | None = None,
    ) -> UtteranceEnvelope:
        key = (robot_id, utterance_id)
        existing = self._envelopes.get(key)
        if existing is not None:
            if epoch is not None and existing.epoch is None:
                existing.epoch = epoch
            if execution_id and not existing.execution_id:
                existing.execution_id = execution_id
            if expects_speech:
                existing.expects_speech = True
            if sustain_face:
                existing.sustain_face = True
            if existing.is_placeholder and not is_placeholder:
                existing.is_placeholder = False
                if existing.placeholder_task is not None and not existing.placeholder_task.done():
                    existing.placeholder_task.cancel()
                existing.placeholder_task = None
            if insert_before_utterance_id:
                self._ensure_ordered_before(
                    robot_id,
                    existing.scope_key,
                    existing,
                    insert_before_utterance_id,
                )
            self._promote_scope(robot_id, existing.scope_key)
            return existing

        scope_key = self._scope_key(execution_id, utterance_id)
        env = UtteranceEnvelope(
            robot_id=robot_id,
            epoch=epoch,
            scope_key=scope_key,
            utterance_id=utterance_id,
            execution_id=execution_id,
            beat_index=beat_index,
            created_at=self.clock(),
            face_token="ca_" + uuid4().hex[:24],
            is_placeholder=is_placeholder,
            expects_speech=expects_speech,
            sustain_face=sustain_face,
        )
        self._envelopes[key] = env
        queue = self._scope_queues.setdefault((robot_id, scope_key), deque())
        inserted = False
        if insert_before_utterance_id:
            for idx, item in enumerate(queue):
                if item.utterance_id == insert_before_utterance_id:
                    queue.insert(idx, env)
                    inserted = True
                    break
        if not inserted:
            queue.append(env)
        if is_placeholder:
            env.placeholder_task = self._spawn(self._expire_placeholder(env))
        self._promote_scope(robot_id, scope_key)
        return env

    def _ensure_ordered_before(
        self,
        robot_id: str,
        scope_key: str,
        predecessor: UtteranceEnvelope,
        successor_utterance_id: str,
    ) -> None:
        queue = self._scope_queues.get((robot_id, scope_key))
        if not queue:
            return
        items = list(queue)
        pred_idx = next((i for i, e in enumerate(items) if e is predecessor), None)
        succ_idx = next((i for i, e in enumerate(items) if e.utterance_id == successor_utterance_id), None)
        if pred_idx is None or succ_idx is None or pred_idx < succ_idx:
            return
        items.pop(pred_idx)
        items.insert(succ_idx, predecessor)
        queue.clear()
        queue.extend(items)

    def _promote_scope(self, robot_id: str, scope_key: str) -> None:
        skey = (robot_id, scope_key)
        queue = self._scope_queues.get(skey)
        if not queue:
            self._scope_queues.pop(skey, None)
            return
        while queue and (queue[0].serialization_done or queue[0].cancelled):
            queue.popleft()
        if not queue:
            self._scope_queues.pop(skey, None)
            return
        for idx, item in enumerate(queue):
            if idx > 0 and item.head_of_line and not item.active_actions and not item.speech_seen:
                item.head_of_line = False
                item.arm_started_at = None
                item.head_of_line_event.clear()
        head = queue[0]
        if head.is_placeholder:
            return
        if not head.head_of_line:
            head.head_of_line = True
            head.arm_started_at = self.clock()
            head.head_of_line_event.set()
            default_budget = (
                max(self.max_beat_serialization_s, self.synth_lease_s + self.playback_watchdog_grace_s)
                if head.synthesizing
                else self.max_beat_serialization_s
            )
            default_deadline = self.clock() + default_budget
            if head.watchdog_deadline is not None and not head.active_actions:
                target_deadline = max(head.watchdog_deadline, self.clock() + 0.05)
            else:
                target_deadline = max(head.watchdog_deadline or 0.0, default_deadline)
            self._reset_serialization_watchdog(head, target_deadline)

    def _reset_serialization_watchdog(self, env: UtteranceEnvelope, deadline: float) -> None:
        if env.serialization_done or env.cancelled:
            return
        env.watchdog_deadline = deadline
        if (
            env.serialization_watchdog_task is not None
            and not env.serialization_watchdog_task.done()
            and env.serialization_watchdog_task is not _current_task_or_none()
        ):
            env.serialization_watchdog_task.cancel()
        env.serialization_watchdog_task = self._spawn(
            self._serialization_watchdog(env, deadline)
        )

    async def _expire_placeholder(self, env: UtteranceEnvelope) -> None:
        try:
            await asyncio.sleep(self.placeholder_arrival_timeout_s)
        except asyncio.CancelledError:
            return
        if not env.is_placeholder or env.cancelled or env.serialization_done:
            return
        env.is_placeholder = False
        env.arm_timed_out = True
        env.fail_open_event.set()
        self._mark_serialization_done(env)
        self._maybe_finalize_envelope(env)

    async def _expire_synthesis_lease(self, env: UtteranceEnvelope, lease_s: float) -> None:
        try:
            await asyncio.sleep(lease_s)
        except asyncio.CancelledError:
            return
        if not env.synthesizing or env.speech_seen or env.cancelled or env.serialization_done:
            return
        self._fail_open_speech_expectation(env)

    def _fail_open_speech_expectation(self, env: UtteranceEnvelope) -> None:
        if env.cancelled or env.serialization_done:
            return
        if env.placeholder_task is not None and not env.placeholder_task.done():
            env.placeholder_task.cancel()
        env.placeholder_task = None
        if env.is_placeholder:
            env.is_placeholder = False
        if (
            env.synth_lease_task is not None
            and not env.synth_lease_task.done()
            and env.synth_lease_task is not _current_task_or_none()
        ):
            env.synth_lease_task.cancel()
        env.synth_lease_task = None
        env.synthesizing = False
        env.synth_ended_event.set()
        if not env.speech_seen:
            env.expects_speech = False
            env.arm_timed_out = True
            env.fail_open_event.set()
        self._promote_scope(env.robot_id, env.scope_key)
        self._check_envelope_progress(env)

    async def _serialization_watchdog(self, env: UtteranceEnvelope, deadline: float) -> None:
        try:
            await asyncio.sleep(max(0.0, deadline - self.clock()))
        except asyncio.CancelledError:
            return
        if env.serialization_done or env.cancelled or env.watchdog_deadline != deadline:
            return
        env.synthesizing = False
        env.synth_ended_event.set()
        env.speech_active = False
        env.arm_timed_out = True
        env.fail_open_event.set()
        self._mark_serialization_done(env)
        self._maybe_finalize_envelope(env)

    def _mark_serialization_done(self, env: UtteranceEnvelope) -> None:
        if env.serialization_done:
            return
        env.serialization_done = True
        env.synthesizing = False
        env.synth_ended_event.set()
        if env.placeholder_task is not None and not env.placeholder_task.done():
            env.placeholder_task.cancel()
        if (
            env.synth_lease_task is not None
            and not env.synth_lease_task.done()
            and env.synth_lease_task is not _current_task_or_none()
        ):
            env.synth_lease_task.cancel()
        if (
            env.serialization_watchdog_task is not None
            and not env.serialization_watchdog_task.done()
            and env.serialization_watchdog_task is not _current_task_or_none()
        ):
            env.serialization_watchdog_task.cancel()
        self._promote_scope(env.robot_id, env.scope_key)

    def register_action(
        self,
        *,
        action_id: str,
        robot_id: str,
        epoch: int | None,
        kind: str,
        name: str | None,
        spec: ActionCoarticulation,
    ) -> CoarticulatedActionHandle:
        if (
            spec.after_utterance_id
            and (robot_id, spec.after_utterance_id) not in self._completed_utterances
        ):
            self._get_or_create_envelope(
                robot_id=robot_id,
                epoch=epoch,
                utterance_id=spec.after_utterance_id,
                execution_id=spec.execution_id,
                beat_index=max(0, spec.beat_index - 1),
                is_placeholder=(robot_id, spec.after_utterance_id) not in self._envelopes,
                expects_speech=True,
                sustain_face=False,
                insert_before_utterance_id=spec.utterance_id,
            )

        # Cancel any lingering face-tail timer on older finished envelopes for the same robot
        # only when the new beat activates on the robot, never while queued behind active speech.
        env = self._get_or_create_envelope(
            robot_id=robot_id,
            epoch=epoch,
            utterance_id=spec.utterance_id,
            execution_id=spec.execution_id,
            beat_index=spec.beat_index,
            is_placeholder=False,
            expects_speech=(spec.sync_on == "speech_onset"),
            sustain_face=spec.sustain_face,
        )
        env.seen_actions = True
        handle = CoarticulatedActionHandle(
            action_id=action_id,
            robot_id=robot_id,
            epoch=epoch,
            kind=kind,
            name=name,
            spec=spec,
            envelope=env,
        )
        env.active_actions[action_id] = handle
        self._actions[action_id] = handle
        if env.head_of_line:
            min_action_deadline = self.clock() + self.max_beat_serialization_s
            if (env.watchdog_deadline or 0.0) < min_action_deadline:
                self._reset_serialization_watchdog(env, min_action_deadline)
        return handle

    def notify_speech_pending(
        self,
        robot_id: str,
        epoch: int | None = None,
        *,
        utterance_id: str,
        execution_id: str | None = None,
        beat_index: int = 0,
        after_utterance_id: str | None = None,
        synth_lease_s: float | None = None,
    ) -> UtteranceEnvelope | None:
        clean_utt = (
            utterance_id.strip()
            if isinstance(utterance_id, str)
            and utterance_id.strip()
            and UTTERANCE_ID_PATTERN.fullmatch(utterance_id.strip()) is not None
            else None
        )
        if clean_utt is None or (robot_id, clean_utt) in self._completed_utterances:
            return None
        clean_exec = (
            execution_id.strip()
            if isinstance(execution_id, str)
            and execution_id.strip()
            and EXECUTION_ID_PATTERN.fullmatch(execution_id.strip()) is not None
            else None
        )
        clean_after = (
            after_utterance_id.strip()
            if isinstance(after_utterance_id, str)
            and after_utterance_id.strip()
            and after_utterance_id.strip() != clean_utt
            and UTTERANCE_ID_PATTERN.fullmatch(after_utterance_id.strip()) is not None
            else None
        )
        if clean_after and (robot_id, clean_after) not in self._completed_utterances:
            self._get_or_create_envelope(
                robot_id=robot_id,
                epoch=epoch,
                utterance_id=clean_after,
                execution_id=clean_exec,
                beat_index=max(0, beat_index - 1),
                is_placeholder=(robot_id, clean_after) not in self._envelopes,
                expects_speech=True,
                sustain_face=False,
                insert_before_utterance_id=clean_utt,
            )

        env = self._get_or_create_envelope(
            robot_id=robot_id,
            epoch=epoch,
            utterance_id=clean_utt,
            execution_id=clean_exec,
            beat_index=beat_index,
            is_placeholder=False,
            expects_speech=True,
        )
        if env.cancelled or env.serialization_done:
            return None
        if not env.speech_seen and not env.speech_finished:
            lease = max(0.05, float(synth_lease_s)) if synth_lease_s is not None else self.synth_lease_s
            env.synthesizing = True
            env.arm_timed_out = False
            env.synth_ended_event.clear()
            env.fail_open_event.clear()
            if env.synth_lease_task is not None and not env.synth_lease_task.done():
                env.synth_lease_task.cancel()
            env.synth_lease_task = self._spawn(self._expire_synthesis_lease(env, lease))
            min_deadline = self.clock() + max(
                self.max_beat_serialization_s,
                lease + self.playback_watchdog_grace_s,
            )
            if env.head_of_line:
                self._reset_serialization_watchdog(env, max(env.watchdog_deadline or 0.0, min_deadline))
            else:
                env.watchdog_deadline = max(env.watchdog_deadline or 0.0, min_deadline)
        return env

    def release_speech_expectation(
        self,
        robot_id: str | None = None,
        *,
        execution_id: str | None = None,
        utterance_id: str | None = None,
    ) -> int:
        matched: list[UtteranceEnvelope] = []
        for env in list(self._envelopes.values()):
            if robot_id is not None and env.robot_id != robot_id:
                continue
            if utterance_id is not None and env.utterance_id != utterance_id:
                continue
            if execution_id is not None:
                env_exec = env.execution_id
                if env_exec != execution_id and env.scope_key != f"exec:{execution_id}":
                    continue
            matched.append(env)
        for env in matched:
            self._fail_open_speech_expectation(env)
        return len(matched)

    async def await_actuation_gate(
        self,
        handle: CoarticulatedActionHandle,
    ) -> tuple[str, float, str]:
        """Wait for preceding beats and either `speech_onset` or the fail-open arm lease."""
        env = handle.envelope
        if env.cancelled or handle.cancelled_event.is_set():
            raise asyncio.CancelledError("coarticulated action was cancelled")

        if not env.head_of_line_event.is_set():
            head_task = asyncio.create_task(env.head_of_line_event.wait())
            env_cancel_task = asyncio.create_task(env.cancelled_event.wait())
            act_cancel_task = asyncio.create_task(handle.cancelled_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {head_task, env_cancel_task, act_cancel_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if env_cancel_task in done or act_cancel_task in done or env.cancelled:
                    raise asyncio.CancelledError("coarticulated action cancelled while queued")
            finally:
                for waiter in (head_task, env_cancel_task, act_cancel_task):
                    if not waiter.done():
                        waiter.cancel()

        if env.cancelled or handle.cancelled_event.is_set():
            raise asyncio.CancelledError("coarticulated action was cancelled")

        if handle.spec.sync_on == "immediate":
            handle.trigger = "immediate"
            handle.released_at = self.clock()
            return handle.trigger, handle.released_at, env.face_token

        while not env.speech_onset_event.is_set():
            if env.cancelled or handle.cancelled_event.is_set():
                raise asyncio.CancelledError("coarticulated action was cancelled")
            if env.synthesizing:
                onset_task = asyncio.create_task(env.speech_onset_event.wait())
                synth_end_task = asyncio.create_task(env.synth_ended_event.wait())
                fail_open_task = asyncio.create_task(env.fail_open_event.wait())
                env_cancel_task = asyncio.create_task(env.cancelled_event.wait())
                act_cancel_task = asyncio.create_task(handle.cancelled_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        {onset_task, synth_end_task, fail_open_task, env_cancel_task, act_cancel_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if env_cancel_task in done or act_cancel_task in done or env.cancelled:
                        raise asyncio.CancelledError("coarticulated action cancelled while synthesizing")
                finally:
                    for waiter in (onset_task, synth_end_task, fail_open_task, env_cancel_task, act_cancel_task):
                        if not waiter.done():
                            waiter.cancel()
                if env.speech_onset_event.is_set():
                    break
                if env.arm_timed_out:
                    handle.trigger = "lease_timeout"
                    handle.released_at = self.clock()
                    return handle.trigger, handle.released_at, env.face_token
                continue

            if env.arm_timed_out:
                handle.trigger = "lease_timeout"
                handle.released_at = self.clock()
                return handle.trigger, handle.released_at, env.face_token

            arm_origin = env.arm_started_at if env.arm_started_at is not None else self.clock()
            deadline = arm_origin + (handle.spec.arm_timeout_ms / 1000.0)
            remaining = max(0.0, deadline - self.clock())
            if remaining <= 0.0:
                env.arm_timed_out = True
                env.fail_open_event.set()
                handle.trigger = "lease_timeout"
                handle.released_at = self.clock()
                return handle.trigger, handle.released_at, env.face_token

            onset_task = asyncio.create_task(env.speech_onset_event.wait())
            fail_open_task = asyncio.create_task(env.fail_open_event.wait())
            env_cancel_task = asyncio.create_task(env.cancelled_event.wait())
            act_cancel_task = asyncio.create_task(handle.cancelled_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {onset_task, fail_open_task, env_cancel_task, act_cancel_task},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if env_cancel_task in done or act_cancel_task in done or env.cancelled:
                    raise asyncio.CancelledError("coarticulated action cancelled while armed")
                if onset_task in done or env.speech_onset_event.is_set():
                    break
                if env.synthesizing:
                    continue
                env.arm_timed_out = True
                env.fail_open_event.set()
                handle.trigger = "lease_timeout"
                handle.released_at = self.clock()
                return handle.trigger, handle.released_at, env.face_token
            finally:
                for waiter in (onset_task, fail_open_task, env_cancel_task, act_cancel_task):
                    if not waiter.done():
                        waiter.cancel()

        handle.trigger = "speech_onset"
        handle.released_at = self.clock()
        return handle.trigger, handle.released_at, env.face_token

    def record_face_submission(
        self,
        handle: CoarticulatedActionHandle,
        *,
        expression: str,
        face_token: str | None = None,
    ) -> None:
        env = handle.envelope
        if face_token:
            env.face_token = face_token
        env.last_face_expr = expression
        env.face_submitted = True

    async def adopt_freestyle_face_lease(
        self,
        handle: CoarticulatedActionHandle,
        face_token: str,
        last_expression: str | None = None,
    ) -> bool:
        """Accept face-release ownership from Freestyle if speech is still active or sustaining."""
        env = handle.envelope
        if env.cancelled or not handle.spec.sustain_face:
            return False
        env.face_token = face_token
        env.face_submitted = True
        if last_expression:
            env.last_face_expr = last_expression
        if env.speech_active or (env.speech_seen and not env.speech_finished):
            return True
        if env.speech_seen and env.speech_finished and self.face_tail_hold_s > 0:
            return True
        # Speech never arrived (e.g. lease timeout with dropped TTS): let Freestyle release now.
        env.face_released = True
        return False

    def complete_action(
        self,
        handle: CoarticulatedActionHandle,
        *,
        succeeded: bool = True,
    ) -> None:
        if handle.completed:
            return
        handle.completed = True
        self._actions.pop(handle.action_id, None)
        env = handle.envelope
        env.active_actions.pop(handle.action_id, None)
        if not succeeded and not env.active_actions and not env.speech_active and env.face_submitted:
            self._schedule_immediate_face_release(env)
        self._check_envelope_progress(env)

    def notify_speech_onset(
        self,
        robot_id: str,
        epoch: int | None = None,
        *,
        utterance_id: str | None,
        execution_id: str | None = None,
        beat_index: int = 0,
        chunk_index: int = 0,
        chunk_count: int = 1,
        duration_ms: int | None = None,
    ) -> UtteranceEnvelope | None:
        env: UtteranceEnvelope | None = None
        if utterance_id:
            env = self._get_or_create_envelope(
                robot_id=robot_id,
                epoch=epoch,
                utterance_id=utterance_id,
                execution_id=execution_id,
                beat_index=beat_index,
                is_placeholder=False,
                expects_speech=True,
            )
        else:
            env = self._match_unattributed_speech_envelope(robot_id, execution_id=execution_id)
        if env is None or env.cancelled:
            return None

        if env.tail_release_task is not None and not env.tail_release_task.done():
            env.tail_release_task.cancel()
            env.tail_release_task = None
        if env.synth_lease_task is not None and not env.synth_lease_task.done():
            env.synth_lease_task.cancel()
            env.synth_lease_task = None

        env.synthesizing = False
        env.synth_ended_event.set()
        env.expects_speech = True
        env.speech_seen = True
        env.speech_active = True
        env.speech_finished = False
        env.expected_chunks = max(env.expected_chunks, max(1, int(chunk_count)))
        env.active_chunks.add(max(0, int(chunk_index)))
        env.speech_onset_event.set()

        if duration_ms is not None and duration_ms > 0:
            chunk_deadline = self.clock() + (float(duration_ms) / 1000.0) + self.playback_watchdog_grace_s
            new_deadline = (
                max(env.watchdog_deadline or 0.0, chunk_deadline)
                if env.active_actions
                else chunk_deadline
            )
            if env.head_of_line:
                self._reset_serialization_watchdog(env, new_deadline)
            else:
                env.watchdog_deadline = new_deadline

        if (
            chunk_index > 0
            and env.sustain_face
            and env.face_submitted
            and not env.face_released
            and env.last_face_expr
        ):
            self._spawn(
                self._safe_renew_face(
                    env.robot_id,
                    env.epoch,
                    env.last_face_expr,
                    env.face_token,
                )
            )
        return env

    def notify_speech_chunk_end(
        self,
        robot_id: str,
        epoch: int | None = None,
        *,
        utterance_id: str | None,
        execution_id: str | None = None,
        chunk_index: int = 0,
        chunk_count: int = 1,
        cancelled: bool = False,
    ) -> None:
        env: UtteranceEnvelope | None = None
        if utterance_id:
            env = self._envelopes.get((robot_id, utterance_id))
        if env is None and utterance_id is None:
            env = self._match_active_speech_envelope(robot_id, execution_id=execution_id)
        if env is None:
            return
        if epoch is not None and env.epoch is None:
            env.epoch = epoch

        idx = max(0, int(chunk_index))
        env.expected_chunks = max(env.expected_chunks, max(1, int(chunk_count)))
        env.active_chunks.discard(idx)
        env.completed_chunks.add(idx)

        if cancelled:
            env.speech_active = False
            env.speech_finished = True
            self._schedule_immediate_face_release(env)
            self._check_envelope_progress(env)
            return

        if not env.active_chunks and idx >= env.expected_chunks - 1:
            env.speech_active = False
            env.speech_finished = True
            self._check_envelope_progress(env)

    def notify_external_speech(
        self,
        robot_id: str,
        *,
        active: bool,
        epoch: int | None = None,
        utterance_id: str | None = None,
        execution_id: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        clean_utt = (
            utterance_id.strip()
            if isinstance(utterance_id, str)
            and utterance_id.strip()
            and UTTERANCE_ID_PATTERN.fullmatch(utterance_id.strip()) is not None
            else None
        )
        clean_exec = (
            execution_id.strip()
            if isinstance(execution_id, str)
            and execution_id.strip()
            and EXECUTION_ID_PATTERN.fullmatch(execution_id.strip()) is not None
            else None
        )
        if active:
            self.notify_speech_onset(
                robot_id,
                epoch,
                utterance_id=clean_utt,
                execution_id=clean_exec,
                chunk_index=0,
                chunk_count=1,
                duration_ms=duration_ms,
            )
        else:
            self.notify_speech_chunk_end(
                robot_id,
                epoch,
                utterance_id=clean_utt,
                execution_id=clean_exec,
                chunk_index=0,
                chunk_count=1,
                cancelled=False,
            )

    def _match_unattributed_speech_envelope(
        self,
        robot_id: str,
        *,
        execution_id: str | None = None,
    ) -> UtteranceEnvelope | None:
        for (r_id, _), queue in self._scope_queues.items():
            if r_id != robot_id or not queue:
                continue
            head = queue[0]
            if execution_id and head.execution_id and head.execution_id != execution_id:
                continue
            if not head.cancelled and head.expects_speech and not head.speech_seen:
                return head
        return None

    def _match_active_speech_envelope(
        self,
        robot_id: str,
        *,
        execution_id: str | None = None,
    ) -> UtteranceEnvelope | None:
        for env in self._envelopes.values():
            if env.robot_id != robot_id or env.cancelled:
                continue
            if execution_id and env.execution_id and env.execution_id != execution_id:
                continue
            if env.speech_active:
                return env
        return None

    def _check_envelope_progress(self, env: UtteranceEnvelope) -> None:
        if env.cancelled:
            return
        actions_done = not env.active_actions and (
            env.seen_actions or env.speech_seen or env.arm_timed_out
        )
        speech_ready_to_advance = (
            env.speech_finished
            or (not env.expects_speech and not env.speech_active)
            or (env.arm_timed_out and not env.speech_seen)
        )
        if actions_done and speech_ready_to_advance:
            self._mark_serialization_done(env)
            self._maybe_finalize_envelope(env)

    def _maybe_finalize_envelope(self, env: UtteranceEnvelope) -> None:
        if env.active_actions or env.speech_active:
            return
        if (
            env.sustain_face
            and env.face_submitted
            and not env.face_released
            and not env.cancelled
        ):
            if env.speech_seen and self.face_tail_hold_s > 0.0:
                if env.tail_release_task is None:
                    env.tail_release_task = self._spawn(self._release_face_after_tail(env))
                return
            self._schedule_immediate_face_release(env)
            return
        self._retire_envelope(env)

    def _retire_envelope(self, env: UtteranceEnvelope) -> None:
        key = (env.robot_id, env.utterance_id)
        if self._envelopes.get(key) is env:
            self._envelopes.pop(key, None)
            self._remember_completed(key)
        self._promote_scope(env.robot_id, env.scope_key)

    async def _release_face_after_tail(self, env: UtteranceEnvelope) -> None:
        try:
            await asyncio.sleep(self.face_tail_hold_s)
        except asyncio.CancelledError:
            return
        if not env.face_released:
            env.face_released = True
            await self._safe_release_face(env.robot_id, env.epoch, env.face_token)
        self._retire_envelope(env)

    def _schedule_immediate_face_release(self, env: UtteranceEnvelope) -> None:
        if env.tail_release_task is not None and not env.tail_release_task.done():
            env.tail_release_task.cancel()
            env.tail_release_task = None
        if env.face_submitted and not env.face_released:
            env.face_released = True
            self._spawn(self._safe_release_face(env.robot_id, env.epoch, env.face_token))
        self._retire_envelope(env)

    async def _safe_release_face(
        self,
        robot_id: str,
        epoch: int | None,
        face_token: str,
    ) -> None:
        try:
            await self._release_face(robot_id, epoch, face_token)
        except Exception:
            pass

    async def _safe_renew_face(
        self,
        robot_id: str,
        epoch: int | None,
        expression: str,
        face_token: str,
    ) -> None:
        try:
            await self._renew_face(
                robot_id,
                epoch,
                expression,
                face_token,
                self.face_hardware_ceiling_ms,
            )
        except Exception:
            pass

    def cancel_action(self, action_id: str, *, release_wire: bool = True) -> None:
        handle = self._actions.pop(action_id, None)
        if handle is None:
            return
        handle.completed = True
        handle.cancelled_event.set()
        env = handle.envelope
        env.active_actions.pop(action_id, None)
        if not env.active_actions and not env.speech_active:
            self.cancel_scope(
                robot_id=env.robot_id,
                utterance_id=env.utterance_id,
                release_wire=release_wire,
            )

    def cancel_scope(
        self,
        robot_id: str | None = None,
        *,
        execution_id: str | None = None,
        utterance_id: str | None = None,
        release_wire: bool = True,
    ) -> int:
        matched: list[UtteranceEnvelope] = []
        for env in list(self._envelopes.values()):
            if robot_id is not None and env.robot_id != robot_id:
                continue
            if utterance_id is not None and env.utterance_id != utterance_id:
                continue
            if execution_id is not None:
                env_exec = env.execution_id
                if env_exec != execution_id and env.scope_key != f"exec:{execution_id}":
                    continue
            matched.append(env)

        for env in matched:
            env.cancelled = True
            env.synthesizing = False
            env.synth_ended_event.set()
            env.speech_active = False
            env.cancelled_event.set()
            for act_id, handle in list(env.active_actions.items()):
                handle.completed = True
                handle.cancelled_event.set()
                self._actions.pop(act_id, None)
            env.active_actions.clear()
            if env.placeholder_task is not None and not env.placeholder_task.done():
                env.placeholder_task.cancel()
            if env.synth_lease_task is not None and not env.synth_lease_task.done():
                env.synth_lease_task.cancel()
            if env.serialization_watchdog_task is not None and not env.serialization_watchdog_task.done():
                env.serialization_watchdog_task.cancel()
            if env.tail_release_task is not None and not env.tail_release_task.done():
                env.tail_release_task.cancel()
            if release_wire and env.face_submitted and not env.face_released:
                env.face_released = True
                self._spawn(self._safe_release_face(env.robot_id, env.epoch, env.face_token))
            else:
                env.face_released = True
            self._mark_serialization_done(env)
            self._retire_envelope(env)
        return len(matched)

    async def aclose(self) -> None:
        self.cancel_scope(release_wire=False)
        tasks = [task for task in tuple(self._background_tasks) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
