from __future__ import annotations

import asyncio
import copy
import hmac
import inspect
import json
import math
import struct
import threading
import time
from collections import deque
from collections.abc import AsyncIterable, Awaitable, Callable, Iterable, Mapping, MutableMapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, AsyncContextManager
from uuid import uuid4
from datetime import datetime, timezone

from gateway.security import RobotTokenStore
from gateway.body_events import BodyEvents
from gateway.neural_gait.contract import ObservationHistory

from protocol.binary_helpers import (
    MAX_JPEG_BYTES,
    CAMERA_JPEG_FRAME_TYPE,
    CAMERA_CHUNK_FRAME_TYPE,
    BinaryFrameError,
    MIC_PCM_FRAME_TYPE,
    SPEAKER_PCM_FRAME_TYPE,
    encode_binary_frame,
)
from protocol.control_v1 import (
    BODY_CAPABILITIES_FEATURE,
    WALK_CONTROLS_FEATURE,
    LOCOMOTION_FEATURE,
    WALK_STEERING_FEATURE,
    WALK_LATERAL_FEATURE,
    WALK_NOMINAL_FEATURE,
    NEURAL_POSE_FEATURE,
    RUN_GAIT_FEATURE,
    CRAB_GAIT_FEATURE,
    ROOM_CHAT_FEATURE,
    SIM_ROUTER_FEATURE,
    COMMAND_DEADLINE_FEATURE,
    CAMERA_PROFILES_FEATURE,
    CAMERA_ADAPTIVE_FEATURE,
    CAMERA_CONTROLS_FEATURE,
    CAMERA_MOTION_EXPOSURE_FEATURE,
    AUDIO_INPUT_FEATURE,
    FACE_FEEDBACK_FEATURE,
    FACE_STYLE_FEATURE,
    BODY_CALIBRATION_FEATURE,
    STORAGE_CONTROL_FEATURE,
    ROBOT_SETTINGS_FEATURE,
    GATEWAY_SWITCHING_FEATURE,
    MOTION_SPEED_FEATURE,
    BALANCE_CONTROL_FEATURE,
    BALANCE_TUNING_FEATURE,
    BALANCE_TUNING_FIELDS,
    JOINT_SPEED_LIMIT_FEATURE,
    MAX_SEQUENCE,
    MOTION_PLAN_FEATURE,
    MOTION_PLAN_V2_FEATURE,
    MOTION_TARGETS_FEATURE,
    MOTION_CURVES_FEATURE,
    MOTION_PLAN_V2_JOINT_MAP,
    MOTION_PLAN_JOINT_MAP,
    PROTOCOL_VERSION,
    ProtocolValidationError,
    validate_binary_frame,
    validate_control_message,
)
from protocol.joints_v1 import joint_contract as v1_joint_contract
from protocol.joints_v2 import JOINT_LABELS as V2_JOINT_LABELS, joint_contract as v2_joint_contract
from gateway.body_capabilities import body_command_available, body_commands, movement_command, CRAB_DIRECTIONS
from websockets.exceptions import ConnectionClosed


MAX_WEBSOCKET_MESSAGE_BYTES = MAX_JPEG_BYTES + 5
DEFAULT_PING_INTERVAL_SECONDS = 1.0
CONTROL_STALE_SECONDS = 4.0
BODY_CLOCK_GAP_LOG_SECONDS = 1.0
TTS_START_ACK_TIMEOUT_SECONDS = 2.0
SPEAKER_FRAME_SECONDS = 0.020
SPEAKER_PREBUFFER_FRAMES = 5

GatewayCallback = Callable[[dict[str, object]], Awaitable[None] | None]


class GatewayError(RuntimeError):
    pass


class RobotOfflineError(GatewayError):
    pass


class ActionExpiredError(GatewayError):
    pass


class _NeuralSampleSuperseded(GatewayError):
    pass


class GatewayClock:
    def __init__(
        self,
        *,
        monotonic_clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._monotonic = monotonic_clock
        self._wall = wall_clock
        self._wall_offset = 0.0
        self._lock = threading.Lock()

    def monotonic(self) -> float:
        return self._monotonic()

    def wall_time(self) -> float:
        with self._lock:
            return self._wall() + self._wall_offset

    def jump_wall_clock(self, seconds: float) -> None:
        if not math.isfinite(seconds) or abs(seconds) > 10 * 365 * 86400:
            raise ValueError("wall clock jump is out of range")
        with self._lock:
            self._wall_offset += seconds

    @property
    def wall_offset(self) -> float:
        with self._lock:
            return self._wall_offset


@dataclass(frozen=True)
class GatewayServiceConfig:
    tokens: Mapping[str, str]
    profile: str = "home"
    max_action_age_ms: int = 2000
    ping_interval_s: float = DEFAULT_PING_INTERVAL_SECONDS

    def __post_init__(self) -> None:
        if self.profile not in {"home", "tether"}:
            raise ValueError("profile must be home or tether")
        if not 1 <= self.max_action_age_ms <= 60000:
            raise ValueError("max_action_age_ms must be between 1 and 60000")
        if not 0.01 <= self.ping_interval_s <= 60.0:
            raise ValueError("ping_interval_s must be between 0.01 and 60")


@dataclass
class PendingCommand:
    command: dict[str, object]
    needs_done: bool
    future: asyncio.Future[dict[str, object]]
    acknowledgement: asyncio.Future[dict[str, object]]
    acknowledged: bool = False
    finishing: bool = False
    producer_error: str | None = None


@dataclass
class _QueuedPublication:
    coalesce_key: str | None
    payload: dict[str, object]
    callbacks: tuple[GatewayCallback, ...]
    awaitables: tuple[Awaitable[Any], ...]
    camera_preview: bool = False
    mic_pcm: bool = False


@dataclass
class NeuralWalk:
    model_id: str
    environment: dict
    profile: dict
    controls: dict
    geometry: str
    checkpoint_id: str | None = None
    record_observation: bool = False
    sequence: int = 0
    revision: int = 0
    sample: int = 0
    consumed: int = 0
    previous_action: list = field(default_factory=lambda: [0.0]*12)
    orientation_reference: tuple[float, int] | None = None
    observation_history: ObservationHistory = field(default_factory=ObservationHistory)
    sent_actions: dict = field(default_factory=dict)
    latest: dict | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None


class GatewayConnection:
    def __init__(
        self,
        service: "GatewayService",
        websocket: Any,
        robot_id: str,
        epoch: int,
        features: tuple[str, ...] = (),
        transport: str = "lan",
        model: str = "v1-8servo",
        capabilities: Mapping[str, object] | None = None,
        firmware: str = "",
    ) -> None:
        self.service = service
        self.websocket = websocket
        self.robot_id = robot_id
        self.epoch = epoch
        self.features = features
        self.transport = transport
        socket_address = getattr(websocket, "local_address", None)
        self.local_address = socket_address[0] if isinstance(socket_address, tuple) and socket_address else None
        self.model = model
        self.capabilities = dict(capabilities) if capabilities is not None else None
        self.firmware = firmware
        self.is_virtual = firmware.startswith("virtual-") or "room_chat_v1" in features
        self.body_clock_ms: int | None = None
        self.body_clock_received_at = 0.0
        self.body_clock_samples = 0
        self.body_clock_max_gap_ms = 0
        self.next_sequence = 1
        self.pending: dict[int, PendingCommand] = {}
        self.completed: dict[int, dict[str, object]] = {}
        self.last_status: dict[str, object] | None = None
        self.last_calibration: dict[str, object] | None = None
        self.last_storage: dict[str, object] | None = None
        self.last_balance: dict[str, object] | None = None
        self.last_motion_speed: dict[str, object] | None = None
        self.last_robot_settings: dict[str, object] | None = None
        self.mode = "normal"
        self.last_command: dict[str, object] | None = None
        # Dispatch fence, not physical position or motion-completion state.
        self.camera_frames_received = 0
        self.camera_received_at: float | None = None
        self.camera_frame_counter: int | None = None
        self.camera_attitudes = deque()
        self.camera_metadata: dict[str, object] | None = None
        self.camera_chunks: tuple[int, int, bytearray] | None = None
        self.body_command_sequence: int | None = None
        self.body_command_source: str | None = None
        self.body_command: dict[str, object] | None = None
        self.speech_command_sequence: int | None = None
        self.profile = service.config.profile
        self.microphone_level = 0.0
        self.audio_input: dict[str, object] | None = None
        self.audio_input_received_at = 0.0
        self.connected_at = service.clock()
        self.last_control_at = self.connected_at
        self.last_sent_at = self.connected_at
        self.control_frames_received = 0
        self.json_pings_sent = 0
        self.last_control_type: str | None = None
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._send_lock = asyncio.Lock()
        self._speaker_lock = asyncio.Lock()
        self._speaker_task: asyncio.Task[Any] | None = None
        self.external_speech_error: str | None = None
        self._external_speech_notification: asyncio.Task | None = None
        self._external_speech_revision = 0
        self._cancel_code = "disconnect"
        self.neural_walk: NeuralWalk | None = None
        self._publication_queue: deque[_QueuedPublication | None] | None = None
        self._publication_event = asyncio.Event()
        self._receive_task: asyncio.Task[None] | None = None
        self._subscriber_task: asyncio.Task[None] | None = None
        self._closing = False

    def _owns_walk(self, sequence):
        return (self.body_command_sequence == sequence or
                (self.body_command or {}).get("update") == sequence)

    def _cancel_neural_walk(self, outcome="truncated", evidence=None):
        state, self.neural_walk = self.neural_walk, None
        if state:
            pending = self.pending.get(state.sequence)
            if pending is not None and not pending.future.done():
                pending.finishing = True
            self._record_neural_outcome(state, outcome, evidence)
        if state and state.task and state.task is not asyncio.current_task():
            state.task.cancel()

    def _neural_observation(self, state, source, *, history=None, command_override=None):
        from gateway.neural_gait.client import observation, walking_orientation_reference
        from gateway.neural_gait.contract import DEPTH_SCHEMAS
        if state.orientation_reference is None:
            state.orientation_reference = walking_orientation_reference(source["imu"]["orientation_wxyz"])
        vision = None
        if state.environment.get("observation_schema") in DEPTH_SCHEMAS and self.service.locomotion_measurement is not None:
            from gateway.neural_gait.depth import project_depth
            vision = project_depth(self.service.locomotion_measurement(self.robot_id),
                self.service.clock(), self.robot_id, self.epoch)
        twist = state.controls["twist"] if command_override is None else command_override
        return observation(source, state.environment, twist, vision=vision,
            previous_action=state.previous_action, orientation_reference=state.orientation_reference,
            history=state.observation_history if history is None else history)

    def _record_neural_outcome(self, state, outcome, evidence=None):
        """Retain final measured state without issuing another policy target."""
        if not state.record_observation or state.latest is None:
            return
        from gateway.neural_gait.contract import recorded_observation
        source = state.latest
        row = dict(event="neural_gait", robot_id=self.robot_id, epoch=self.epoch,
            walk=state.sequence, model_id=state.model_id, checkpoint_id=state.checkpoint_id,
            revision=state.revision,
            feedback_revision=source["feedback"]["revision"], consumed_sample=state.consumed,
            observation_device_us=source["feedback"]["device_us"], observation_boot_id=source["imu"].get("boot_id"),
            observation_received_at=source.get("received_monotonic_s"),
            outcome=outcome, outcome_evidence=evidence)
        try:
            row["policy_observation"] = recorded_observation(self._neural_observation(
                state, source, history=copy.deepcopy(state.observation_history)))
        except Exception as error:
            row.update(outcome="unknown", error=str(error))
        self.service._record_diagnostic(row)

    def _record_neural_body_event(self, event):
        state = self.neural_walk
        if state is None or not state.record_observation:
            return
        data = event.get("data", {})
        sequence = data.get("command_sequence", (data.get("motion") or {}).get("sequence"))
        if data.get("kind") in {"tipped", "servo_stall"} and sequence == state.sequence:
            self._record_neural_outcome(state, "failure", {
                "kind": data["kind"], "event_id": event.get("event_id"), "sequence": sequence})

    def _abort_pending_motion_on_stall(self, event: Mapping[str, object]) -> list[str]:
        pending_map = getattr(self, "pending", None)
        if not pending_map:
            return []
        data = event.get("data") if isinstance(event.get("data"), MutableMapping) else (
            event.get("data") if isinstance(event.get("data"), Mapping) else {}
        )
        seq = data.get("command_sequence")
        joints = [
            str(item.get("name") or item.get("id"))
            for item in (data.get("joints") or [])
            if isinstance(item, Mapping)
        ]
        detail = f" ({', '.join(joints)})" if joints else ""
        error_msg = f"servo_stall: body released servo outputs{detail}"
        stopped_commands: list[str] = []
        for cand_seq, pending in tuple(pending_map.items()):
            if pending.future.done():
                continue
            cmd = pending.command
            is_motion = cmd.get("t") in {"motion_plan", "pose_program", "servo", "walk_target"} or (
                cmd.get("t") == "intent" and cmd.get("name") in {"walk", "stand", "emote"}
            )
            if not is_motion:
                continue
            if (
                type(seq) is int
                and seq > 0
                and cand_seq != seq
                and cmd.get("walk") != seq
                and cmd.get("update") != seq
            ):
                continue
            label = str(cmd.get("name") if cmd.get("t") == "intent" else cmd.get("t") or "motion")
            if label and label not in stopped_commands:
                stopped_commands.append(label)
            self._finish_pending(
                cand_seq,
                {
                    "t": "cancelled",
                    "seq": cand_seq,
                    "code": "servo_stall",
                    "outputs_released": True,
                    "execution_error": error_msg,
                },
            )
        if stopped_commands and isinstance(data, MutableMapping):
            data["motion_stopped"] = True
            existing = [str(item) for item in (data.get("stopped_commands") or []) if item]
            for label in stopped_commands:
                if label not in existing:
                    existing.append(label)
            data["stopped_commands"] = existing
        return stopped_commands

    def _neural_current(self, state):
        return (self.neural_walk is state and self._owns_walk(state.sequence)
                and state.sequence in self.pending and not self.websocket.closed
                and self.service._connections.get(self.robot_id) is self)

    async def _prepare_neural_walk(self, command):
        from gateway.neural_gait.client import walking_profile, walking_reference, walking_twist
        message = dict(command)
        if message.get("t") != "intent" or message.get("name") != "walk":
            return message, None
        active = self.pending.get(message.get("update"))
        if active is not None:
            if active.producer_error and message.get("speed") != 0:
                raise GatewayError(f"Original Walk producer failed and is finishing: {active.producer_error}")
            if active.command.get("source") == "host":
                message.setdefault("source", "host")
                # Finish is the shared speed=0 command. A native caller may
                # include its one-cycle sentinel, but a host Walk has no cycles.
                # Keep the original owner and let its body finish contact entry.
                if message.get("speed") == 0:
                    message["steps"] = 0
                    message["twist"] = [0., 0., 0.]
                elif not self.neural_walk or message.get("update") != self.neural_walk.sequence:
                    raise GatewayError("Host Walk is already finishing")
            if self.neural_walk and message.get("update") == self.neural_walk.sequence:
                state = self.neural_walk
                controls = {**state.controls, **message}
                message["twist"] = walking_twist(controls, state.profile)
                controls["twist"] = message["twist"]
                return message, controls
            return message, None
        profile = walking_profile(self.service.walking_sources.get(self.robot_id, {"source": "native"}))
        if message.get("source") in {"native", "host"} or profile["source"] != "neural":
            return message, None
        # Inference metadata lookup is asynchronous; admission below rechecks
        # the existing motion owner so an intervening Stop/replacement wins.
        status = await self.service.neural_gait.call("/status?history=0")
        reference = walking_reference(status)
        twist = walking_twist(message, profile)
        message.update(source="host", twist=twist, **reference)
        state = NeuralWalk(status["model_id"], status["environment"], profile,
                           dict(message), reference["geometry"],
                           checkpoint_id=status.get("checkpoint_id"),
                           record_observation=status.get("kind") == "microduck-mjlab")
        return message, state

    def _neural_sensor(self):
        state = self.neural_walk
        if state is None or not self._neural_current(state):
            return
        imu = (self.last_status or {}).get("imu") or {}
        motion = imu.get("motion") or {}
        if motion.get("sequence") != state.sequence or motion.get("walk_source") != "host" or not imu.get("joint_feedback"):
            return
        sample = motion.get("nominal_sample", 0)
        if sample < state.consumed:
            return
        if sample > state.consumed:
            if sample not in state.sent_actions:
                asyncio.create_task(self._fail_neural_walk(state,
                    f"Consumed action {sample} has no matching host inference"))
                return
            state.previous_action = state.sent_actions[sample]
            state.consumed = sample
            state.sent_actions = {key: value for key, value in state.sent_actions.items() if key > sample}
        state.latest = self.service.body_sensor_observation(self.robot_id)
        state.changed.set()

    async def _produce_neural_walk(self, state):
        from gateway.neural_gait.contract import foot_offsets, DEPTH_SCHEMAS, recorded_observation
        source, consumed = None, 0
        depth_consumer = f"neural-walk:{self.robot_id}:{self.epoch}:{state.sequence}"
        uses_depth = state.environment.get("observation_schema") in DEPTH_SCHEMAS
        try:
            if uses_depth and self.service.depth_demand is not None:
                await self.service.depth_demand(self.robot_id, depth_consumer, True, wait_for_measurement=False)
            while self._neural_current(state):
                await state.changed.wait()
                state.changed.clear()
                source = state.latest
                if source is None:
                    continue
                revision, consumed = state.revision, state.consumed
                started = self.service.clock()
                data = self._neural_observation(state, source)
                inference = {"observation": data, "walk_context": {
                    "gateway_instance": self.service.instance_id, "robot_id": self.robot_id,
                    "epoch": self.epoch, "walk": state.sequence, "revision": revision}}
                result = await self.service.neural_gait.call("/infer", inference)
                if not self._neural_current(state):
                    return
                if state.revision != revision:
                    continue
                if (result.get("model_id"), result.get("checkpoint_id")) != (state.model_id, state.checkpoint_id):
                    raise GatewayError("Selected inference model changed during the active Walk")
                action = list(result["action"])
                feet = foot_offsets(action, state.environment["foot_action_scale_mm"])
                state.sample += 1
                state.sent_actions[state.sample] = action
                try:
                    await self.send_command(dict(t="walk_target", walk=state.sequence,
                        sample=state.sample, geometry=state.geometry, feet_mm=feet),
                        received_at=self.service.clock(), neural_owner=(state, revision))
                except _NeuralSampleSuperseded:
                    state.sent_actions.pop(state.sample, None)
                    continue
                self.service._record_diagnostic(dict(event="neural_gait", robot_id=self.robot_id,
                    epoch=self.epoch, walk=state.sequence, sample=state.sample, model_id=state.model_id,
                    checkpoint_id=state.checkpoint_id,
                    action=action, requested_foot_offset_mm=feet,
                    observation_device_us=source["feedback"]["device_us"], observation_boot_id=source["imu"].get("boot_id"),
                    observation_received_at=(source.get("received_monotonic_s", source["received_at"])
                        if state.record_observation else source["received_at"]), scan=source["feedback"]["scan"],
                    inference_elapsed_s=self.service.clock()-started, source_profile=state.profile,
                    consumed_sample=consumed,
                    orientation_reference_yaw_rad=state.orientation_reference[0],
                    orientation_reference_sign=state.orientation_reference[1],
                    **(dict(revision=revision,
                            feedback_revision=source["feedback"]["revision"],
                            **({"raw_action": result["raw_action"]} if "raw_action" in result else {}),
                            **({"motor_targets_rad": result["motor_targets_rad"]} if "motor_targets_rad" in result else {}),
                            policy_observation=recorded_observation(data))
                       if state.record_observation else {})))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._fail_neural_walk(state, str(error), source=source, consumed=consumed)
        finally:
            if uses_depth and self.service.depth_demand is not None:
                await self.service.depth_demand(self.robot_id, depth_consumer, False, wait_for_measurement=False)

    async def _fail_neural_walk(self, state, error, *, source=None, consumed=None):
        """End failed production through the original Walk's existing Finish."""
        if not self._neural_current(state):
            return
        if self.pending[state.sequence].producer_error:
            return
        self.pending[state.sequence].producer_error = error
        self._record_neural_outcome(state, "unknown", {"kind":"inference_failure", "error":error})
        if state.task and state.task is not asyncio.current_task():
            state.task.cancel()
        result = dict(event="neural_gait", robot_id=self.robot_id, epoch=self.epoch,
            walk=state.sequence, model_id=state.model_id, checkpoint_id=state.checkpoint_id,
            error=error, source_profile=state.profile)
        if source is not None:
            result.update(observation_device_us=source["feedback"]["device_us"], observation_boot_id=source["imu"].get("boot_id"),
                observation_received_at=source["received_at"], scan=source["feedback"]["scan"],
                consumed_sample=consumed)
        if state.orientation_reference is not None:
            result.update(orientation_reference_yaw_rad=state.orientation_reference[0],
                orientation_reference_sign=state.orientation_reference[1])
        try:
            finish = {"t":"intent", "name":"walk", "dir":state.controls.get("dir","fwd"),
                      "gait":state.controls.get("gait","walk"), "steps":0, "speed":0,
                      "source":"host", "twist":[0.,0.,0.], "update":state.sequence}
            result["finish_sequence"] = await self.send_command(finish,
                received_at=self.service.clock(), neural_owner=(state,state.revision))
        except _NeuralSampleSuperseded:
            result["finish_superseded"] = True
        except Exception as finish_error:
            self._cancel_neural_walk()
            result["finish_error"] = str(finish_error)
        self.service._record_diagnostic(result)

    def observe_body_clock(self, message: Mapping[str, object]) -> None:
        if COMMAND_DEADLINE_FEATURE not in self.features:
            return
        value = message.get("clock_ms")
        if type(value) is int and (self.body_clock_ms is None or value >= self.body_clock_ms):
            now = self.service.clock()
            if self.body_clock_ms is not None:
                gap_ms = round((now - self.body_clock_received_at) * 1000)
                self.body_clock_max_gap_ms = max(self.body_clock_max_gap_ms, gap_ms)
                if gap_ms >= BODY_CLOCK_GAP_LOG_SECONDS * 1000:
                    self.service._record_diagnostic({
                        "event": "body_clock_gap", "robot_id": self.robot_id,
                        "epoch": self.epoch, "clock_gap_ms": gap_ms,
                        "clock_advance_ms": value - self.body_clock_ms,
                        "body_clock_ms": value,
                    })
            self.body_clock_ms = value
            self.body_clock_received_at = now
            self.body_clock_samples += 1

    def clock_diagnostics(self) -> dict[str, object]:
        return {
            "body_clock_ms": self.body_clock_ms,
            "clock_age_ms": (round((self.service.clock() - self.body_clock_received_at) * 1000)
                             if self.body_clock_ms is not None else None),
            "clock_samples": self.body_clock_samples,
            "clock_max_gap_ms": self.body_clock_max_gap_ms,
        }

    def _deadline(self, received_at: float, validity_ms: int) -> int:
        now = self.service.clock()
        if self.body_clock_ms is None:
            raise ActionExpiredError("body clock missing from authenticated session")
        age_ms = (now - received_at) * 1000.0
        remaining = min(1000, math.floor(validity_ms - age_ms)) - 5
        if remaining <= 0:
            raise ActionExpiredError("action validity exhausted before dispatch")
        # Both monotonic clocks advance while a sample is cached. Add only the
        # measured time since its receipt, leaving unknown network delay
        # uncompensated. Remaining upstream validity uses this same host instant.
        elapsed_ms = math.floor((now - self.body_clock_received_at) * 1000.0)
        return self.body_clock_ms + elapsed_ms + remaining

    @property
    def is_p4_body(self) -> bool:
        return self.model in ("v2-12servo", "v3-12servo") or (
            self.model == "v1-8servo"
            and (
                BODY_CALIBRATION_FEATURE in self.features
                or (self.is_virtual and BODY_CAPABILITIES_FEATURE in self.features)
            )
        )

    async def send_control(self, message: Mapping[str, object]) -> None:
        async with self._send_lock:
            message = dict(message)
            if message.get("t") in {"welcome", "ping", "pong"} and self.is_p4_body:
                # Snapshot at actual send time, not when a notification was
                # scheduled. A late end cannot unmute newer speech.
                message["external_speech"] = self.service.external_speech_active(self.robot_id)
                if message["external_speech"]:
                    message["external_speech_ms"] = self.service.external_speech_remaining_ms(self.robot_id)
            validate_control_message(message)
            encoded = json.dumps(message, separators=(",", ":"))
            await self.websocket.send(encoded)
            if "external_speech" in message:
                self.external_speech_error = None
            self.last_sent_at = self.service.clock()
            self.last_command = dict(message)

    async def send_command(
        self,
        command: Mapping[str, object],
        *,
        received_at: float,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
        valid_for_ms: int | None = None,
        neural_owner=None,
    ) -> int:
        owner_at_request = self.body_command_sequence
        # Normalize existing manual gait aliases before choosing its configured
        # source; semantic goal admission remains in MetaHuman/Environment Bridge.
        command = dict(command)
        if (
            self.is_p4_body
            and command.get("t") == "intent"
            and command.get("name") == "emote"
            and not ({"forward", "turn", "lateral"} & command.keys())
        ):
            extra = {k: v for k, v in command.items() if k not in {"t", "name", "asset"}}
            if command.get("asset") == "run":
                command = {**extra, "t": "intent", "name": "walk", "dir": "fwd", "steps": 0, "gait": "walk", "speed": 150}
            elif CRAB_GAIT_FEATURE in self.features and command.get("asset") in CRAB_DIRECTIONS:
                command = {**extra, "t": "intent", "name": "walk", "dir": CRAB_DIRECTIONS[command["asset"]], "steps": 0, "gait": "crab", "speed": 50}
        command, neural = await self._prepare_neural_walk(command)
        async with self._send_lock:
            if neural_owner is not None:
                state, revision = neural_owner
                if not self._neural_current(state) or state.revision != revision:
                    raise _NeuralSampleSuperseded("Newer Walk state superseded this inference")
            if isinstance(neural, NeuralWalk) and self.body_command_sequence != owner_at_request:
                raise GatewayError("Walk replaced during neural source admission")
            validity_ms = self.service.config.max_action_age_ms
            if valid_for_ms is not None:
                if type(valid_for_ms) is not int or not 1 <= valid_for_ms <= 60000:
                    raise GatewayError("command validity must be between 1 and 60000 ms")
                validity_ms = min(validity_ms, valid_for_ms)
            age_ms = (self.service.clock() - received_at) * 1000.0
            if not math.isfinite(age_ms) or age_ms < 0 or age_ms > validity_ms:
                raise ActionExpiredError("action expired before sequence assignment")
            if self.websocket.closed:
                raise RobotOfflineError(f"robot {self.robot_id} is offline")
            if self.next_sequence > MAX_SEQUENCE:
                await self.websocket.close(code=1002, reason="sequence exhausted")
                raise GatewayError("session sequence space exhausted")

            message = dict(command)
            if message.get("t") == "speaker" and "speaker_volume_percent" not in (self.audio_input or {}):
                raise GatewayError("body firmware does not report saved speaker volume; update the robot firmware")
            if message.get("t") == "mic" and any(key in message for key in ("vad_mode", "silence_ms", "max_recording_ms")):
                if not all(key in (self.audio_input or {}) for key in ("vad_mode", "silence_ms", "max_recording_ms")):
                    raise GatewayError("Update the robot firmware to edit speech detection and recording timing")
                validate_control_message({**message, "seq": 1})
            if message.get("t") == "intent" and ("forward" in message or "turn" in message or "lateral" in message):
                if message.get("name") != "walk":
                    raise GatewayError("steering requires a walk command")
                if not self.is_p4_body or not {LOCOMOTION_FEATURE, WALK_STEERING_FEATURE}.issubset(self.features):
                    raise GatewayError("body does not support composed steering (walk_steering_v1 required)")
            if "lateral" in message and WALK_LATERAL_FEATURE not in self.features:
                raise GatewayError("body does not support lateral steering (walk_lateral_v1 required)")
            if ((message.get("t") == "mic" and "gain_db" in message) or
                (message.get("t") == "wake" and "threshold" in message)):
                if AUDIO_INPUT_FEATURE not in self.features:
                    raise GatewayError("body firmware does not support audio input adjustments")
                validate_control_message({**message, "seq": 1})
            if message.get("t") == "cam" and "snapshot_res" in message:
                if CAMERA_PROFILES_FEATURE not in self.features:
                    raise GatewayError("body does not support independent snapshot settings")
                if message["snapshot_res"] in {"AUTO", "960P", "FHD"} and CAMERA_ADAPTIVE_FEATURE not in self.features:
                    raise GatewayError("body does not support adaptive/high-resolution camera settings")
            if message.get("t") == "cam" and (message.get("res") not in {"QVGA", "VGA"} or
                    any(key in message for key in ("exposure_us", "gain_x16", "jpeg_quality"))):
                if CAMERA_CONTROLS_FEATURE not in self.features:
                    raise GatewayError("body firmware needs camera_controls_v1 for HD streaming and exposure/gain controls")
            if message.get("t") == "cam" and "max_exposure_us" in message:
                if CAMERA_MOTION_EXPOSURE_FEATURE not in self.features:
                    raise GatewayError("Update the robot firmware: camera_motion_exposure_v1 is required to set an automatic exposure ceiling")
            if message.get("t") == "balance":
                if not self.is_p4_body or BALANCE_CONTROL_FEATURE not in self.features:
                    raise GatewayError("Update the P4 firmware to configure self-leveling")
                if BALANCE_TUNING_FIELDS.intersection(message) and BALANCE_TUNING_FEATURE not in self.features:
                    raise GatewayError("Update the P4 firmware to tune self-leveling response")
                if message.get("op") == "walking" and "walking_feedback_v1" not in self.features:
                    raise GatewayError("Update the P4 firmware for walking trajectory feedback")
                if message.get("op") == "calibrate_gyro" and "balance_feedback_v1" not in self.features:
                    raise GatewayError("Update the P4 firmware for stationary gyro calibration")
                validate_control_message({**message, "seq": 1})
            if message.get("t") == "motion_speed" or "playback_rate" in message:
                if not self.is_p4_body or MOTION_SPEED_FEATURE not in self.features:
                    raise GatewayError("body does not support saved motion speed")
                if "joint_speed_limit_deg_s" in message and JOINT_SPEED_LIMIT_FEATURE not in self.features:
                    raise GatewayError("body firmware does not support a configurable joint speed limit")
                validate_control_message({**message, "seq": 1})
                if "playback_rate" in message and (message.get("t") != "intent" or
                    message.get("name") not in {"sit", "stand", "emote"} or
                    message.get("asset") in {"run", *CRAB_DIRECTIONS}):
                    raise GatewayError("use walking controls for ongoing gaits")
            # V1 S3 keeps its preprogrammed Run asset. P4 Run is the same ongoing
            # walking command with Speed above 100; feature admission follows.
            if message.get("t") == "pose_program":
                if not self.is_p4_body or NEURAL_POSE_FEATURE not in self.features:
                    raise GatewayError("body does not support neural_pose_v1 pose_program")
                if self.capabilities is not None and self.capabilities.get("motion") is not True:
                    reasons = self.capabilities.get("reasons", {})
                    reason = reasons.get("motion") if isinstance(reasons, dict) else None
                    raise GatewayError(str(reason or "motion is unavailable on this body"))
            if message.get("t") == "walk_target" or (message.get("t") == "intent" and
                    message.get("name") == "walk" and message.get("source") == "host"):
                if not self.is_p4_body or WALK_NOMINAL_FEATURE not in self.features:
                    raise GatewayError("body does not support host nominal Walk targets")
                if message.get("t") == "walk_target":
                    active = self.pending.get(message.get("walk"))
                    if (active is None or active.command.get("name") != "walk" or
                            active.command.get("source") != "host" or not self._owns_walk(message.get("walk"))):
                        raise GatewayError("host nominal target has no active owning Walk")
            if message.get("t") == "intent" and message.get("name") == "walk" and (
                message.get("steps") == 0 or any(key in message for key in
                    ("speed", "stride", "rate", "forward", "turn", "lateral", "update", "gait", "speed_percent", "stride_percent", "motion_rate"))
            ):
                if not self.is_p4_body or not {WALK_CONTROLS_FEATURE, LOCOMOTION_FEATURE}.intersection(self.features):
                    raise GatewayError("body does not support variable walking controls")
                if (message.get("steps") == 0 or "gait" in message or message.get("dir") != "fwd") and LOCOMOTION_FEATURE not in self.features:
                    raise GatewayError("body does not support ongoing directional locomotion")
                # Validate before allocating a sequence or creating pending work.
                validate_control_message({**message, "seq": 1})
                if "update" in message:
                    active = self.pending.get(message["update"])
                    if active is None or active.future.done() or active.command.get("name") != "walk" or "update" in active.command:
                        raise GatewayError("walk update does not identify an active walk")
                    if active.finishing and message.get("speed") != 0:
                        raise GatewayError(
                            "Host Walk is already finishing"
                            if active.command.get("source") == "host"
                            else "Walk is already finishing"
                        )
                    if message.get("source", "native") != active.command.get("source", "native"):
                        raise GatewayError("Walk update cannot change its native/host source")
                    if message.get("dir") != active.command.get("dir") or message.get("gait", "walk") != active.command.get("gait", "walk"):
                        raise GatewayError("finish the active walk before changing direction or gait")
            supported = body_commands(self.model, self.features, self.capabilities)
            if message.get("name") == "walk" and message.get("gait") == "crawl" and not body_command_available("crawl", supported):
                raise GatewayError("crawl is unavailable on this body")
            if message.get("name") == "walk" and (message.get("gait") == "run" or message.get("speed", 0) > 100):
                if RUN_GAIT_FEATURE not in self.features or not body_command_available("run", supported):
                    raise GatewayError("body does not support the bounding Run gait")
            if message.get("name") == "walk" and message.get("gait") == "crab":
                if CRAB_GAIT_FEATURE not in self.features or not body_command_available("crab", supported):
                    raise GatewayError("body does not support ongoing Crab")
            movement = movement_command(message)
            if movement is not None and not body_command_available(movement, supported):
                raise GatewayError(f"{movement} is unavailable on body {self.robot_id} ({self.model})")
            if self.is_p4_body and message.get("t") in {"servo", "limits", "pose_save", "cal_save"}:
                raise GatewayError("this body does not support the legacy eight-servo S3 calibration contract")
            if message.get("t") == "calibration" and (
                not self.is_p4_body or BODY_CALIBRATION_FEATURE not in self.features
            ):
                raise GatewayError("body does not support P4 joint calibration")
            if message.get("t") == "robot_settings" and (not self.is_p4_body or ROBOT_SETTINGS_FEATURE not in self.features):
                raise GatewayError("Update the P4 firmware to manage robot settings here")
            if message.get("t") == "robot_settings" and message.get("op") == "network" and GATEWAY_SWITCHING_FEATURE not in self.features:
                saved = self.last_robot_settings
                if saved is None or saved["revision"] != message.get("revision"):
                    raise GatewayError("Read robot settings before editing this firmware's network profiles")
                if any(p["ssid"] == message.get("ssid") and p["index"] != message.get("index")
                       for p in saved["networks"]):
                    raise GatewayError("This firmware cannot switch computers on the same Wi-Fi; update the P4 firmware")
            if message.get("t") == "storage" and (
                not self.is_p4_body or STORAGE_CONTROL_FEATURE not in self.features
            ):
                raise GatewayError("body does not support storage control")
            # Feature checks and validation precede sequence allocation: a
            # rejected operator request never creates pending device work.
            capability = {
                "cam": "camera", "snap": "camera", "mic": "microphone",
                "wake": "wake", "tts": "speaker", "speaker": "speaker", "profile": "profile", "state": "power", "storage": "storage",
            }.get(message.get("t"))
            if message.get("t") == "intent":
                capability = {"face": "display", "say": "speaker"}.get(message.get("name"))
                if message.get("name") == "face":
                    if any(
                        key in message for key in ("token", "if_token", "timeout_ms", "background", "release")
                    ) and FACE_FEEDBACK_FEATURE not in self.features:
                        raise GatewayError("Timed/releasable expressions require face_feedback_v1 firmware")
                    if any(
                        key in message for key in ("style", "hue_deg", "tint_all", "save")
                    ) and FACE_STYLE_FEATURE not in self.features:
                        raise GatewayError("Face skins and hue controls require face_style_v1 firmware")
            if self.is_p4_body and capability and (
                self.capabilities is None or self.capabilities.get(capability) is not True
            ):
                reasons = (self.capabilities or {}).get("reasons", {})
                reason = reasons.get(capability) if isinstance(reasons, dict) else None
                raise GatewayError(str(reason or f"{capability} is unavailable on this body"))
            validate_control_message({**message, "seq": 1})
            if COMMAND_DEADLINE_FEATURE in self.features:
                message["epoch"] = self.epoch
                if message.get("t") != "stop":
                    try:
                        message["deadline_ms"] = self._deadline(received_at, validity_ms)
                    except ActionExpiredError as error:
                        self.service._record_diagnostic({
                            **message, **self.clock_diagnostics(),
                            "event": "dispatch_rejected", "robot_id": self.robot_id,
                            "epoch": self.epoch, "error": str(error),
                            "action_age_ms": round(age_ms),
                        })
                        raise
            sequence = self.next_sequence
            self.next_sequence += 1
            message["seq"] = sequence
            validate_control_message(message)
            future: asyncio.Future[dict[str, object]] = (
                asyncio.get_running_loop().create_future()
            )
            acknowledgement: asyncio.Future[dict[str, object]] = (
                asyncio.get_running_loop().create_future()
            )
            finishing_target: PendingCommand | None = None
            previous_finishing = False
            self.pending[sequence] = PendingCommand(
                command=message,
                needs_done=_command_needs_done(message),
                future=future,
                acknowledgement=acknowledgement,
                finishing=(
                    message.get("t") == "intent"
                    and message.get("name") == "walk"
                    and "update" not in message
                    and message.get("speed") == 0
                ),
            )
            try:
                guard = on_sequence(sequence) if on_sequence is not None else None
                async with guard if guard is not None else nullcontext():
                    if (message.get("t") == "tts" and message.get("op") in {"start", "cancel"}
                        or message.get("t") == "intent" and message.get("name") == "say"):
                        self.speech_command_sequence = sequence
                    if (message.get("t") in {"stop", "motion_plan", "pose_program", "servo", "mode", "state"}
                        or message.get("t") == "calibration" and message.get("op") != "get"
                        or message.get("t") == "intent" and message.get("name") not in {"face", "say"}):
                        # Adapter updates retain the original owner. Unguarded dashboard
                        # updates are manual takeover, even before any device receipt.
                        self.body_command_sequence = (message["update"] if "update" in message and on_sequence is not None else sequence)
                        self.body_command_source = "coordinator" if on_sequence is not None else "manual"
                        self.body_command = dict(message)
                        if (message.get("t") == "intent" and message.get("name") == "walk"
                            and "update" in message and message.get("speed") == 0):
                            target = self.pending.get(message["update"])
                            if target is not None:
                                finishing_target = target
                                previous_finishing = target.finishing
                                target.finishing = True
                        if self.neural_walk and (message.get("update") != self.neural_walk.sequence
                                                 or message.get("speed") == 0):
                            self._cancel_neural_walk()
                    await asyncio.wait_for(self.websocket.send(json.dumps(message, separators=(",", ":"))), timeout=5.0)
                    sent_monotonic_s = self.service.clock()
            except Exception:
                if finishing_target is not None:
                    finishing_target.finishing = previous_finishing
                self.pending.pop(sequence, None)
                raise
            if isinstance(neural, NeuralWalk):
                neural.sequence = sequence
                self.neural_walk = neural
                neural.task = asyncio.create_task(self._produce_neural_walk(neural))
                self._neural_sensor()
            elif neural is not None and self.neural_walk:
                self.neural_walk.controls = neural
                self.neural_walk.revision += 1
                self.neural_walk.changed.set()
            self.last_sent_at = self.service.clock()
            published = {
                "robot_id": self.robot_id,
                "epoch": self.epoch,
                **message,
                **({'sent_monotonic_s': sent_monotonic_s} if message.get('t') == 'walk_target' else {}),
            }
        await self.service._publish_command(published)
        return sequence

    async def send_tts(
        self,
        pcm_stream: Iterable[bytes] | AsyncIterable[bytes],
        *,
        received_at: float,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        current = asyncio.current_task()
        previous = self._speaker_task
        self._speaker_task = current
        if previous is not None and previous is not current and not previous.done():
            previous.cancel()
        # Serialize only the sender handoff: the previous producer is cancelled,
        # so this never waits for its audio duration or a terminal receipt.
        async with self._speaker_lock:
            start_sequence = await self.send_command(
                {"t": "tts", "op": "start"},
                received_at=received_at,
                on_sequence=on_sequence,
            )
            try:
                await self.wait_acknowledged(
                    start_sequence,
                    timeout=TTS_START_ACK_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as error:
                try:
                    await self.send_command(
                        {"t": "tts", "op": "cancel"},
                        received_at=self.service.clock(),
                    )
                except Exception:
                    pass
                raise GatewayError(
                    f"robot {self.robot_id} did not acknowledge TTS start"
                ) from error
            counter = 0
            loop = asyncio.get_running_loop()
            lead = (SPEAKER_PREBUFFER_FRAMES - 1) * SPEAKER_FRAME_SECONDS
            next_frame_at = loop.time() - lead

            async def send_frame(payload: bytes) -> None:
                nonlocal counter, next_frame_at
                # Bound both initial prebuffer and catch-up after a slow source.
                # The scheduler clock is independent of host wall-clock tests.
                next_frame_at = max(next_frame_at, loop.time() - lead)
                await asyncio.sleep(max(0.0, next_frame_at - loop.time()))
                await self._send_speaker_frame(counter, payload, start_sequence=start_sequence)
                next_frame_at += SPEAKER_FRAME_SECONDS
                counter = (counter + 1) & 0xFFFFFFFF

            try:
                if isinstance(pcm_stream, AsyncIterable):
                    async for payload in pcm_stream:
                        await send_frame(payload)
                else:
                    for payload in pcm_stream:
                        await send_frame(payload)
                self._check_speaker_session(start_sequence)
                await self.send_command(
                    {"t": "tts", "op": "end"},
                    received_at=self.service.clock(),
                )
            except (Exception, asyncio.CancelledError):
                # Producer failure or caller cancellation must not leave the
                # device waiting forever for the remainder of this utterance.
                if start_sequence in self.pending and not self.websocket.closed:
                    try:
                        await self.send_command({"t": "tts", "op": "cancel"}, received_at=self.service.clock())
                    except Exception:
                        pass
                raise
            return start_sequence

    def _check_speaker_session(self, start_sequence: int) -> None:
        pending = self.pending.get(start_sequence)
        if (self.websocket.closed or self.service._connections.get(self.robot_id) is not self or
                self.service.clock() - self.last_control_at >= CONTROL_STALE_SECONDS):
            raise RobotOfflineError("speaker body connection is offline, replaced or stale")
        if pending is None or pending.future.done() or not pending.acknowledged:
            raise GatewayError("speaker stream was cancelled or completed")

    async def _send_speaker_frame(self, counter: int, payload: bytes, *, start_sequence: int) -> None:
        self._check_speaker_session(start_sequence)
        frame = encode_binary_frame(SPEAKER_PCM_FRAME_TYPE, counter, payload)
        async with self._send_lock:
            self._check_speaker_session(start_sequence)
            await self.websocket.send(frame)
            self.last_sent_at = self.service.clock()

    def _start_publication_queue(self) -> None:
        self._publication_queue = deque()
        self._publication_event.clear()

    def _close_unawaited_publications(self) -> None:
        queue = getattr(self, "_publication_queue", None)
        if queue is None:
            return
        while queue:
            item = queue.popleft()
            if item is None:
                continue
            for awaitable in item.awaitables:
                close_fn = getattr(awaitable, "close", None)
                if callable(close_fn):
                    close_fn()

    def _enqueue_publication(
        self,
        callbacks: Iterable[GatewayCallback],
        payload: dict[str, object],
        *,
        coalesce_key: str | None = None,
        camera_preview: bool = False,
        mic_pcm: bool = False,
    ) -> None:
        assert self._publication_queue is not None
        async_callbacks: list[GatewayCallback] = []
        awaitables: list[Awaitable[Any]] = []
        for callback in tuple(callbacks):
            if inspect.iscoroutinefunction(callback):
                async_callbacks.append(callback)
            else:
                result = callback(dict(payload))
                if inspect.isawaitable(result):
                    awaitables.append(result)
        if not async_callbacks and not awaitables:
            return
        if self._closing:
            for awaitable in awaitables:
                close_fn = getattr(awaitable, "close", None)
                if callable(close_fn):
                    close_fn()
            return
        effective_coalesce = coalesce_key if not awaitables else None
        item = _QueuedPublication(
            coalesce_key=effective_coalesce,
            payload=dict(payload),
            callbacks=tuple(async_callbacks),
            awaitables=tuple(awaitables),
            camera_preview=camera_preview and not awaitables,
            mic_pcm=mic_pcm and not awaitables,
        )
        if effective_coalesce is not None:
            for index, existing in enumerate(self._publication_queue):
                if existing is not None and existing.coalesce_key == effective_coalesce:
                    self._publication_queue[index] = item
                    self._publication_event.set()
                    return
        elif item.camera_preview:
            preview_indices = [
                idx for idx, existing in enumerate(self._publication_queue)
                if existing is not None and existing.camera_preview
            ]
            if len(preview_indices) >= 4:
                del self._publication_queue[preview_indices[0]]
        elif item.mic_pcm:
            pcm_indices = [
                idx for idx, existing in enumerate(self._publication_queue)
                if existing is not None and existing.mic_pcm
            ]
            if len(pcm_indices) >= 1024:
                del self._publication_queue[pcm_indices[0]]
        self._publication_queue.append(item)
        self._publication_event.set()

    async def _publish_event(
        self,
        event: dict[str, object],
        *,
        coalesce_key: str | None = None,
    ) -> None:
        if getattr(self, "_publication_queue", None) is None:
            await self.service._publish_event(event)
            return
        self._enqueue_publication(
            self.service._event_callbacks,
            event,
            coalesce_key=coalesce_key,
        )

    async def _publish_frame(self, frame: dict[str, object]) -> None:
        if getattr(self, "_publication_queue", None) is None:
            await self.service._publish_frame(frame)
            return
        origin = (frame.get("camera_metadata") or {}).get("origin") if isinstance(frame.get("camera_metadata"), Mapping) else None
        is_preview = (
            frame.get("frame_type") == CAMERA_JPEG_FRAME_TYPE
            and origin not in {"request", "action", "audio"}
        )
        is_mic = frame.get("frame_type") == MIC_PCM_FRAME_TYPE
        self._enqueue_publication(
            self.service._frame_callbacks,
            frame,
            camera_preview=is_preview,
            mic_pcm=is_mic,
        )

    async def _deliver_publications(self) -> None:
        assert self._publication_queue is not None
        try:
            while True:
                while self._publication_queue:
                    item = self._publication_queue.popleft()
                    if item is None:
                        return
                    for awaitable in item.awaitables:
                        await awaitable
                    for callback in item.callbacks:
                        result = callback(dict(item.payload))
                        if inspect.isawaitable(result):
                            await result
                self._publication_event.clear()
                if self._publication_queue:
                    continue
                await self._publication_event.wait()
        except asyncio.CancelledError:
            if self._closing:
                return
            raise
        finally:
            self._close_unawaited_publications()

    async def run(self) -> None:
        while True:
            now = self.service.clock()
            stale = now - self.last_control_at >= CONTROL_STALE_SECONDS
            if not stale and now - self.last_sent_at >= self.service.config.ping_interval_s:
                await self.send_control({"t": "ping"})
                self.json_pings_sent += 1

            try:
                raw = await asyncio.wait_for(
                    self.websocket.recv(),
                    timeout=0.001 if stale else 0.1,
                )
            except asyncio.TimeoutError:
                if self.service.clock() - self.last_control_at >= CONTROL_STALE_SECONDS:
                    await self.close(1001, "control heartbeat lost", cancel_code="disconnect")
                    return
                continue
            if isinstance(raw, bytes):
                await self._handle_binary(raw)
                continue

            try:
                message = json.loads(raw)
                validate_control_message(message)
            except (json.JSONDecodeError, ProtocolValidationError) as error:
                reason = error.reason if isinstance(error, ProtocolValidationError) else "invalid JSON"
                await self.close(1002, "malformed control frame: " + reason, cancel_code="disconnect")
                return
            if not isinstance(message, dict):
                await self.close(1002, "control frame must be an object", cancel_code="disconnect")
                return
            self.last_control_at = self.service.clock()
            self.control_frames_received += 1
            self.last_control_type = str(message.get("t"))
            if message.get("t") in {"ping", "pong", "status"}:
                self.observe_body_clock(message)
            await self._handle_control(message)

    async def _handle_binary(self, raw: bytes) -> None:
        try:
            frame = validate_binary_frame(raw)
        except ProtocolValidationError:
            return
        if not frame.known_type:
            return
        if frame.frame_type == CAMERA_CHUNK_FRAME_TYPE:
            total, offset = struct.unpack_from("<II", raw, 5)
            if offset == 0:
                self.camera_chunks = (frame.counter, total, bytearray())
            current = self.camera_chunks
            if current is None or current[0] != frame.counter or current[1] != total or len(current[2]) != offset:
                self.camera_chunks = None
                return
            current[2].extend(raw[13:])
            if len(current[2]) != total:
                return
            self.camera_chunks = None
            try:
                raw = encode_binary_frame(CAMERA_JPEG_FRAME_TYPE, frame.counter, bytes(current[2]))
                frame = validate_binary_frame(raw)
            except (BinaryFrameError, ProtocolValidationError):
                return
        elif frame.frame_type == CAMERA_JPEG_FRAME_TYPE:
            self.camera_chunks = None
        if frame.frame_type == MIC_PCM_FRAME_TYPE and AUDIO_INPUT_FEATURE not in self.features:
            samples = struct.unpack("<320h", raw[5:])
            self.microphone_level = math.sqrt(
                sum(sample * sample for sample in samples) / len(samples)
            ) / 32768.0
        if frame.frame_type == MIC_PCM_FRAME_TYPE and self.service.external_speech_active(self.robot_id):
            self.microphone_level = 0.0
            return
        camera_metadata = None
        if frame.frame_type == CAMERA_JPEG_FRAME_TYPE:
            self.camera_frames_received += 1
            self.camera_received_at = self.service.clock()
            self.camera_frame_counter = frame.counter
            if (self.camera_metadata or {}).get("counter_base") == frame.counter:
                camera_metadata = self.camera_metadata
            self.camera_metadata = None
        await self._publish_frame(
            {
                "robot_id": self.robot_id,
                "epoch": self.epoch,
                "frame_type": frame.frame_type,
                "counter": frame.counter,
                "payload": raw[5:],
                "received_at": self.service.clock(),
                **({"camera_metadata": camera_metadata} if camera_metadata is not None else {}),
            }
        )

    async def _handle_control(self, message: dict[str, object]) -> None:
        message_type = message.get("t")
        if message_type == "event" and message.get("name") in {"wake_word", "vad_open", "vad_close"}:
            if self.service.external_speech_active(self.robot_id):
                return
        if message_type in {"ping", "pong"} and "audio" in message and AUDIO_INPUT_FEATURE in self.features:
            self.audio_input = dict(message["audio"])
            self.audio_input_received_at = self.service.clock()
            self.microphone_level = float(self.audio_input["rms"]) if self.audio_input["listening"] else 0.0
        if message_type == "ping":
            await self.send_control({"t": "pong"})
            return
        if message_type == "status":
            validate_control_message(message)
            previous = self.last_status or {}
            imu = previous.get("imu")
            self.last_status = {**message, "status_received_at": datetime.now(timezone.utc).isoformat()}
            if imu is not None:
                self.last_status["imu"] = imu
            if "servo_feedback" in previous:
                self.last_status["servo_feedback"] = previous["servo_feedback"]
            if BODY_CAPABILITIES_FEATURE in self.features and "capabilities" in message:
                self.capabilities = dict(message["capabilities"])
            if message.get("mode") in {"normal", "calibrate"}:
                self.mode = str(message["mode"])
            await self._publish_event(
                {"robot_id": self.robot_id, "epoch": self.epoch, **message,
                 "status_received_at": self.last_status["status_received_at"],
                 **self.clock_diagnostics()},
                coalesce_key="status",
            )
            return
        if message_type == "event" and message.get("name") == "imu":
            imu = {**message["data"], "received_at": datetime.now(timezone.utc).isoformat(),
                   "received_monotonic_s": self.service.clock()}
            self.last_status = {**(self.last_status or {}), "imu": imu}
            window = self.service._camera_attitude_windows.get(self.robot_id, 0.)
            history = self.camera_attitudes
            if (not window or (history and (history[-1].get("boot_id") != imu.get("boot_id")
                    or imu["timestamp_us"] < history[-1]["timestamp_us"]))):
                history.clear()
            if window:
                if not history or imu["timestamp_us"] > history[-1]["timestamp_us"]:
                    history.append(dict(imu))
                cutoff = imu["timestamp_us"] - window*1e6
                while len(history) > 1 and history[1]["timestamp_us"] < cutoff:
                    history.popleft()  # Keep the preceding interpolation sample.
            body_events = self.service.body_events.observe(
                self.robot_id,
                self.epoch,
                imu,
                body_command=getattr(self, "body_command", None),
                body_command_sequence=getattr(self, "body_command_sequence", None),
            )
            self._neural_sensor()
            await self._publish_event(
                {"t": "imu", "robot_id": self.robot_id, "epoch": self.epoch, "imu": imu},
                coalesce_key="imu",
            )
            for event in body_events:
                self._record_neural_body_event(event)
                await self._publish_event(event)
            return
        if message_type == "event" and message.get("name") == "servo_feedback":
            health = message["data"]
            self.last_status = {**(self.last_status or {}), "servo_feedback": health}
            await self._publish_event(
                {"t": "servo_feedback", "robot_id": self.robot_id, "epoch": self.epoch, "data": health},
                coalesce_key="servo_feedback",
            )
            output_armed = self.last_status.get("output_armed") is not False
            for event in self.service.body_events.observe_feedback(
                self.robot_id, self.epoch, health, output_armed=output_armed
            ):
                await self._publish_event(event)
            return
        if message_type == "event" and message.get("name") == "servo_stall":
            event = self.service.body_events.servo_stall(self.robot_id, self.epoch, message)
            self._record_neural_body_event(event)
            if message.get("outputs_released") is True:
                self._abort_pending_motion_on_stall(event)
            await self._publish_event(event)
            return
        if message_type == "event" and message.get("name") in {"boot", "wake"}:
            event = self.service.body_events.wake(self.robot_id, self.epoch,
                str(message.get("reason", message["name"])), message.get("event_id"), message.get("clock_us"))
            if event is not None:
                await self._publish_event(event)
            return
        if message_type == "event" and message.get("name") == "sim_command":
            if not (self.is_virtual and SIM_ROUTER_FEATURE in self.features):
                await self.close(
                    1002,
                    "malformed control frame: sim_command requires virtual sim_router_v1",
                    cancel_code="disconnect",
                )
                return
            self.service._spawn_sim_router_task(self, dict(message))
            return
        if message_type in {"event", "cam_meta"}:
            if message_type == "cam_meta":
                self.camera_metadata = dict(message)
            await self._publish_event(
                {"robot_id": self.robot_id, "epoch": self.epoch, **message}
            )
            if (
                message_type == "event"
                and message.get("name") == "room_chat"
                and self.is_virtual
                and self.service.environment_adapter is None
            ):
                self.service._handle_standalone_room_chat(self, dict(message))
            return
        if message_type in {"pong"}:
            return

        sequence = message.get("seq")
        if type(sequence) is not int:
            return
        pending = self.pending.get(sequence)
        if pending is None:
            return
        if message_type == "calibration_status":
            if pending.command.get("t") != "calibration" or not pending.acknowledged:
                return
            validate_control_message(message)
            self.last_calibration = dict(message)
            self._finish_pending(sequence, message)
            return
        if message_type == "balance_status":
            if pending.command.get("t") != "balance" or not pending.acknowledged:
                return
            validate_control_message(message)
            self.last_balance = dict(message)
            self._finish_pending(sequence, message)
            return
        if message_type == "motion_speed_status":
            if pending.command.get("t") != "motion_speed" or not pending.acknowledged:
                return
            validate_control_message(message)
            self.last_motion_speed = dict(message)
            self._finish_pending(sequence, message)
            return
        if message_type == "robot_settings_status":
            if pending.command.get("t") != "robot_settings" or not pending.acknowledged:
                return
            validate_control_message(message)
            self.last_robot_settings = dict(message)
            self._finish_pending(sequence, message)
            return
        if message_type == "storage_status":
            if pending.command.get("t") != "storage" or not pending.acknowledged:
                return
            validate_control_message(message)
            self.last_storage = dict(message)
            self._finish_pending(sequence, message)
            return
        if message_type == "ack":
            pending.acknowledged = True
            if not pending.acknowledgement.done():
                pending.acknowledgement.set_result(dict(message))
            if not pending.needs_done:
                self._finish_pending(sequence, message)
            return
        if message_type == "nak":
            self._finish_pending(sequence, message)
            return
        if message_type in {"done", "cancelled"} and pending.acknowledged:
            self._finish_pending(sequence, message)

    def _finish_pending(self, sequence: int, result: dict[str, object]) -> None:
        pending = self.pending.pop(sequence, None)
        if pending is None:
            return
        if self.neural_walk and sequence == self.neural_walk.sequence:
            self._cancel_neural_walk("unknown" if result.get("outcome_unknown") else
                "failure" if result.get("t") == "nak" else "truncated", result)
        elif (self.neural_walk and pending.command.get("t") == "walk_target"
              and pending.command.get("walk") == self.neural_walk.sequence
              and result.get("t") == "nak"):
            asyncio.create_task(self._fail_neural_walk(self.neural_walk, str(result)))
        if pending.producer_error:
            result = {**result, "execution_error": pending.producer_error}
        if not pending.acknowledgement.done():
            pending.acknowledgement.set_result(dict(result))
        if pending.future.done():
            return
        if (
            result.get("t") == "ack"
            and pending.command.get("t") == "profile"
        ):
            self.profile = str(pending.command["name"])
        if result.get("t") == "ack" and pending.command.get("t") == "mode":
            self.mode = str(pending.command["name"])
        pending.future.set_result(dict(result))
        self.completed[sequence] = dict(result)
        while len(self.completed) > 256:
            del self.completed[next(iter(self.completed))]
        self.service._record_terminal(self, sequence, result, pending.command)
        # A Stop ACK confirms that command only. Earlier actions need their own
        # terminal receipts; do not manufacture their cancellation here.

    async def wait_acknowledged(
        self,
        sequence: int,
        *,
        timeout: float,
    ) -> dict[str, object]:
        completed = self.completed.get(sequence)
        if completed is not None:
            if completed.get("t") != "ack":
                raise GatewayError(
                    f"sequence {sequence} ended before acknowledgement"
                )
            return dict(completed)
        pending = self.pending.get(sequence)
        if pending is None:
            raise GatewayError(
                f"sequence {sequence} is not pending in epoch {self.epoch}"
            )
        result = await asyncio.wait_for(
            asyncio.shield(pending.acknowledgement),
            timeout=timeout,
        )
        if result.get("t") != "ack":
            raise GatewayError(
                f"sequence {sequence} ended before acknowledgement"
            )
        return dict(result)

    async def wait_terminal(
        self,
        sequence: int,
        *,
        timeout: float | None,
    ) -> dict[str, object]:
        completed = self.completed.get(sequence)
        if completed is not None:
            return dict(completed)
        pending = self.pending.get(sequence)
        if pending is None:
            raise GatewayError(f"sequence {sequence} is not pending in epoch {self.epoch}")
        return await asyncio.wait_for(asyncio.shield(pending.future), timeout=timeout)

    async def close(self, code: int, reason: str, *, cancel_code: str) -> None:
        self._closing = True
        self._cancel_code = cancel_code
        self.close_code = code
        self.close_reason = reason
        self.cancel_pending(cancel_code)
        if not self.websocket.closed:
            await self.websocket.close(code=code, reason=reason)
        receive_task = getattr(self, "_receive_task", None)
        if (
            receive_task is not None
            and receive_task is not asyncio.current_task()
            and not receive_task.done()
        ):
            await asyncio.sleep(0)
            if not receive_task.done():
                receive_task.cancel()

    def cancel_pending(self, code: str | None = None) -> None:
        self._cancel_neural_walk("unknown", {"kind": code or self._cancel_code})
        cancellation_code = code or self._cancel_code
        for sequence, pending in tuple(self.pending.items()):
            if pending.future.done():
                continue
            result = {"t": "cancelled", "seq": sequence, "code": cancellation_code, "outcome_unknown": True}
            self._finish_pending(sequence, result)


class GatewayService:
    def __init__(
        self,
        config: GatewayServiceConfig,
        *,
        clock: Callable[[], float] | None = None,
        clock_source: GatewayClock | None = None,
        token_store: RobotTokenStore | None = None,
    ) -> None:
        if clock is not None and clock_source is not None:
            raise ValueError("provide clock or clock_source, not both")
        self.config = config
        self.clock_source = clock_source or GatewayClock(
            monotonic_clock=clock or monotonic
        )
        self.clock = self.clock_source.monotonic
        self.instance_id = uuid4().hex[:8]
        self.body_events = BodyEvents()
        self._tokens = dict(config.tokens)
        self.token_store = token_store
        self._connections: dict[str, GatewayConnection] = {}
        self._external_speech: dict[str, dict[str, float]] = {}
        self._external_speech_callbacks: list[Callable[[str, int, bool], None]] = []
        self._epochs: dict[str, int] = {}
        self._lock = asyncio.Lock()
        self._closing = False
        self._event_callbacks: list[GatewayCallback] = []
        self._frame_callbacks: list[GatewayCallback] = []
        self._last_assistant_broadcast: tuple[str, float] | None = None
        self._transcript_callbacks: list[GatewayCallback] = []
        self._command_callbacks: list[GatewayCallback] = []
        self._diagnostic_callbacks: list[Callable[[dict[str, object]], None]] = []
        self.terminals: list[dict[str, object]] = []
        self.motion_systems: dict[str, str] = {}
        self.walking_sources: dict[str, dict] = {}
        from gateway.neural_gait.client import Client
        self.neural_gait = Client()
        self.locomotion_measurement = None
        self.depth_demand = None
        self._camera_attitude_windows = {}
        self.freestyle_motion: Callable[..., Awaitable[dict[str, object]]] | None = None
        self.freestyle_result: Callable[..., Awaitable[dict[str, object]]] | None = None
        self.freestyle_cancel: Callable[..., Awaitable[dict[str, object]]] | None = None
        self.environment_adapter: Any | None = None
        self._fenced_robot_ids: set[str] = set()
        self._sim_router_tasks: set[asyncio.Task[None]] = set()

    @property
    def fenced_robots(self) -> frozenset[str]:
        return frozenset(self._fenced_robot_ids)

    def is_robot_fenced(self, robot_id: str | None) -> bool:
        return isinstance(robot_id, str) and robot_id in self._fenced_robot_ids

    def bridge_status_for(self, robot_id: str) -> dict[str, object]:
        adapter = self.environment_adapter
        ai_connected = False
        ai_selected = False
        if adapter is not None:
            conn_status = adapter.connection_status()
            ai_connected = bool(conn_status.get("connected") is True)
            behavior_on = getattr(adapter, "behavior_enabled", True) is not False
            ai_selected = bool(
                ai_connected
                and behavior_on
                and conn_status.get("robotId") == robot_id
                and not self.is_robot_fenced(robot_id)
            )
        return {
            "t": "event",
            "name": "bridge_status",
            "ai_connected": ai_connected,
            "ai_selected": ai_selected,
            "ai_fenced": self.is_robot_fenced(robot_id),
            "freestyle_ready": self.freestyle_motion is not None,
        }

    async def broadcast_bridge_status(self, robot_id: str | None = None) -> None:
        for rid, conn in tuple(self._connections.items()):
            if robot_id is not None and rid != robot_id:
                continue
            if not conn.is_virtual or SIM_ROUTER_FEATURE not in conn.features or conn.websocket.closed:
                continue
            try:
                await conn.send_control(self.bridge_status_for(rid))
            except (ConnectionClosed, OSError):
                pass

    async def set_robot_fenced(self, robot_id: str, fenced: bool) -> dict[str, object]:
        clean_id = robot_id.strip()
        if not clean_id or len(clean_id) > 64:
            raise ValueError("robot_id must contain 1 to 64 characters")
        changed = (clean_id in self._fenced_robot_ids) != bool(fenced)
        if fenced:
            self._fenced_robot_ids.add(clean_id)
        else:
            self._fenced_robot_ids.discard(clean_id)
        adapter = self.environment_adapter
        if adapter is not None and hasattr(adapter, "on_robot_fence_changed"):
            await adapter.on_robot_fence_changed(clean_id, bool(fenced), changed=changed)
        await self.broadcast_bridge_status(clean_id)
        return {
            "robot_id": clean_id,
            "ai_fenced": bool(fenced),
            "fenced_robots": sorted(self._fenced_robot_ids),
        }

    def _track_sim_task(self, coro: Awaitable[None]) -> None:
        task = asyncio.create_task(coro)
        self._sim_router_tasks.add(task)
        task.add_done_callback(self._sim_router_tasks.discard)

    def _spawn_sim_router_task(
        self,
        connection: GatewayConnection,
        message: dict[str, object],
    ) -> None:
        from gateway.sim_router import handle_sim_command
        self._track_sim_task(handle_sim_command(self, connection, message))

    def _handle_standalone_room_chat(
        self,
        connection: GatewayConnection,
        message: dict[str, object],
    ) -> None:
        from gateway.sim_router import (
            execute_body_sim_command,
            execute_freestyle_sim_command,
            parse_routed_text_prefix,
        )

        raw_text = message.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            return
        prefix, stripped = parse_routed_text_prefix(raw_text)
        req_id = str(message.get("id") or f"chat-{uuid4().hex[:10]}")[:80]
        if prefix == "freestyle":
            self._track_sim_task(
                execute_freestyle_sim_command(
                    self,
                    connection,
                    req_id=req_id,
                    op="submit",
                    raw_text=stripped,
                )
            )
            return
        if prefix == "body":
            self._track_sim_task(
                execute_body_sim_command(
                    self,
                    connection,
                    req_id=req_id,
                    op="text",
                    raw_text=stripped,
                )
            )
            return
        if prefix == "room":
            return
        if ROOM_CHAT_FEATURE in connection.features and not connection.websocket.closed:
            async def _reply_offline() -> None:
                try:
                    await connection.send_control(
                        {
                            "t": "event",
                            "name": "assistant_text",
                            "source": "system",
                            "text": "Ainekio OS is offline — use @freestyle or @body for standalone control.",
                        }
                    )
                except (ConnectionClosed, OSError):
                    pass

            self._track_sim_task(_reply_offline())

    async def handler(
        self,
        websocket: Any,
        path: str,
        *,
        transport: str = "lan",
    ) -> None:
        if path != "/robot":
            await websocket.close(code=1008, reason="wrong endpoint")
            return
        try:
            hello = await _receive_hello(websocket)
        except Exception:
            await websocket.close(code=1002, reason="malformed hello")
            return

        if hello.get("ver") != PROTOCOL_VERSION:
            await _send_control(websocket, {"t": "err", "code": "ver"})
            await websocket.close(code=4002, reason="unsupported protocol version")
            return
        robot_id = str(hello["id"])
        expected_token = self._tokens.get(robot_id)
        supplied_token = str(hello["auth"])
        valid_token = self.token_store.matches(robot_id, supplied_token) if self.token_store else (
            expected_token is not None and hmac.compare_digest(expected_token.encode(), supplied_token.encode()))
        if not valid_token:
            await _send_control(websocket, {"t": "err", "code": "auth"})
            await websocket.close(code=4001, reason="authentication failed")
            return

        async with self._lock:
            if self._closing:
                await websocket.close(code=1001, reason="gateway stopped")
                return
            previous = self._connections.get(robot_id)
            epoch = self._epochs.get(robot_id, 0) + 1
            self._epochs[robot_id] = epoch
            features = tuple(str(feature) for feature in hello.get("features", []))
            connection = GatewayConnection(
                self,
                websocket,
                robot_id,
                epoch,
                features,
                transport,
                str(hello["model"]) if BODY_CAPABILITIES_FEATURE in features else "v1-8servo",
                hello.get("capabilities") if BODY_CAPABILITIES_FEATURE in features else None,
                str(hello.get("fw", "")),
            )
            connection.observe_body_clock(hello)
            await connection.send_control(
                {
                    "t": "welcome",
                    "ver": PROTOCOL_VERSION,
                    "epoch": epoch,
                    "profile": self.config.profile,
                    **({COMMAND_DEADLINE_FEATURE: True} if COMMAND_DEADLINE_FEATURE in features else {}),
                }
            )
            self._connections[robot_id] = connection

        connection._start_publication_queue()

        async def receive() -> None:
            try:
                await connection.run()
            except asyncio.CancelledError:
                if not connection._closing:
                    raise
            except ConnectionClosed as error:
                if connection.close_code is None:
                    # A peer that drops TCP without completing the close
                    # handshake otherwise hides our actual protocol failure
                    # behind 1006. Retain the close frame we sent or received.
                    close = error.rcvd or error.sent
                    connection.close_code = close.code if close is not None else error.code
                    connection.close_reason = ((close.reason if close is not None else error.reason)
                                               or (str(error.__cause__) if error.__cause__ is not None else ""))
            finally:
                connection._closing = True
                connection.cancel_pending()
                if connection._publication_queue is not None:
                    connection._publication_queue.append(None)
                    connection._publication_event.set()
                subscriber = connection._subscriber_task
                if subscriber is not None and not subscriber.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(subscriber), timeout=0.5)
                    except asyncio.TimeoutError:
                        subscriber.cancel()

        try:
            # The replacement epoch owns dispatch immediately after welcome.
            # Its reader must run during old-socket teardown and callbacks that
            # may issue commands and await their receipts on this connection.
            async with asyncio.TaskGroup() as tasks:
                if previous is not None:
                    tasks.create_task(previous.close(4000, "new authenticated connection", cancel_code="reconnect"))
                connection._subscriber_task = tasks.create_task(connection._deliver_publications())
                connection._receive_task = tasks.create_task(receive())
                await connection._publish_event(
                    {
                        "t": "connection",
                        "status": "connected",
                        "robot_id": robot_id,
                        "epoch": epoch,
                        "features": list(connection.features),
                        "transport": connection.transport,
                    }
                )
                if connection.is_virtual and SIM_ROUTER_FEATURE in connection.features:
                    try:
                        await connection.send_control(self.bridge_status_for(robot_id))
                    except (ConnectionClosed, OSError):
                        pass
        finally:
            connection._closing = True
            connection._close_unawaited_publications()
            connection.cancel_pending()
            async with self._lock:
                if self._connections.get(robot_id) is connection:
                    del self._connections[robot_id]
            disconnected: dict[str, object] = {
                "t": "connection",
                "status": "disconnected",
                "robot_id": robot_id,
                "epoch": epoch,
                "transport": connection.transport,
            }
            if connection.close_code is not None:
                disconnected["close_code"] = connection.close_code
            if connection.close_reason:
                disconnected["close_reason"] = connection.close_reason
            await self._publish_event(disconnected)

    async def wait_connected(self, robot_id: str, *, timeout: float = 3.0) -> None:
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            if robot_id in self._connections:
                return
            await asyncio.sleep(0.01)
        raise TimeoutError(f"robot {robot_id} did not connect")

    async def close(self) -> None:
        """Release body sessions before the server waits for its sockets to close."""
        async with self._lock:
            self._closing = True
            connections = tuple(self._connections.values())
        sim_tasks = [t for t in tuple(self._sim_router_tasks) if not t.done()]
        for t in sim_tasks:
            t.cancel()
        if sim_tasks:
            await asyncio.gather(*sim_tasks, return_exceptions=True)
        await asyncio.gather(*(connection.close(1001, "gateway stopped", cancel_code="disconnect")
                               for connection in connections))

    async def ensure_normal_mode(
        self,
        *,
        robot_id: str | None = None,
        received_at: float | None = None,
    ) -> None:
        """Exit joint calibration mode before executing normal body motion."""
        connection = self._connection(robot_id)
        if connection.mode != "calibrate":
            return
        sequence = await connection.send_command(
            {"t": "mode", "name": "normal"},
            received_at=self.clock() if received_at is None else received_at,
        )
        await connection.wait_acknowledged(sequence, timeout=2.0)

    async def request_motion(self, name: str, *, robot_id: str | None = None,
                             job_id: str | None = None, on_job=None,
                             intent: Mapping[str, object] | None = None,
                             dsl: str | None = None,
                             before_execute=None,
                             defer_takeover: bool = False,
                             sustain_face: bool = False,
                             suppress_default_face: bool = False,
                             face_token: str | None = None,
                             face_timeout_ms: int = 15000,
                             on_face_lease=None) -> dict[str, object]:
        """Submit a motion request to Freestyle; native commands are manual/primitives.

        The Body Control library selector affects its explicit manual controls,
        never autonomous requests, startup behavior or MetaHuman dispatch.
        """
        connection = self._connection(robot_id)
        robot_id = connection.robot_id
        if self.freestyle_motion is None:
            raise GatewayError("Freestyle motion is not loaded")
        await self.ensure_normal_mode(robot_id=robot_id)
        options: dict[str, object] = {}
        if job_id is not None:
            options["job_id"] = job_id
        if on_job is not None:
            options["on_start"] = on_job
        if intent is not None:
            options["intent"] = intent
        if dsl is not None:
            options["dsl"] = dsl
        extra_options: dict[str, object] = {}
        if before_execute is not None:
            extra_options["before_execute"] = before_execute
        if defer_takeover:
            extra_options["defer_takeover"] = True
        if sustain_face:
            extra_options["sustain_face"] = True
            extra_options["face_timeout_ms"] = face_timeout_ms
        if suppress_default_face:
            extra_options["suppress_default_face"] = True
        if face_token is not None:
            extra_options["face_token"] = face_token
        if on_face_lease is not None:
            extra_options["on_face_lease"] = on_face_lease
        if extra_options:
            try:
                sig = inspect.signature(self.freestyle_motion)
                accepts_var_kw = any(
                    param.kind == inspect.Parameter.VAR_KEYWORD
                    for param in sig.parameters.values()
                )
                for key, val in extra_options.items():
                    if accepts_var_kw or key in sig.parameters:
                        options[key] = val
            except (TypeError, ValueError):
                options.update(extra_options)
        result = await self.freestyle_motion(robot_id, name, execute=True, **options)
        return {"system": "freestyle", "jobId": result["job_id"], "state": "submitted"}

    async def queue_intent(
        self,
        name: str,
        params: Mapping[str, object] | None = None,
        *,
        robot_id: str | None = None,
        received_at: float | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
        valid_for_ms: int | None = None,
    ) -> int:
        if name in {"stand", "walk", "emote"} and "update" not in (params or {}):
            await self.ensure_normal_mode(robot_id=robot_id, received_at=received_at)
        command: dict[str, object] = {"t": "intent", "name": name}
        if params:
            command.update(params)
        return await self._send(
            command,
            robot_id=robot_id,
            received_at=received_at,
            on_sequence=on_sequence,
            valid_for_ms=valid_for_ms,
        )

    async def emote(
        self,
        asset: str,
        *,
        robot_id: str | None = None,
        received_at: float | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        return await self.queue_intent(
            "emote",
            {"asset": asset},
            robot_id=robot_id,
            received_at=received_at,
            on_sequence=on_sequence,
        )

    async def queue_motion_plan(
        self,
        frames: list[object],
        *,
        end: str,
        control: str | None = None,
        trajectory_token: str | None = None,
        robot_id: str | None = None,
        received_at: float | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        connection = self._connection(robot_id)
        v2 = connection.model in ("v2-12servo", "v3-12servo")
        feature = (MOTION_CURVES_FEATURE if control == "trajectory" else
                   MOTION_TARGETS_FEATURE if control == "targets" else MOTION_PLAN_V2_FEATURE if v2 else MOTION_PLAN_FEATURE)
        if feature not in connection.features:
            raise GatewayError(f"robot {connection.robot_id} does not advertise {feature}")
        return await connection.send_command(
            {
                "t": "motion_plan",
                "map": MOTION_PLAN_V2_JOINT_MAP if v2 else MOTION_PLAN_JOINT_MAP,
                **({"trajectory":trajectory_token} if control == "trajectory" else {"frames":frames}),
                "end": end,
                **({"control": control} if control is not None else {}),
            },
            received_at=self.clock() if received_at is None else received_at,
            on_sequence=on_sequence,
        )

    async def queue_pose_program(
        self,
        segments: list[dict[str, object]],
        *,
        robot_id: str | None = None,
        received_at: float | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        connection = self._connection(robot_id)
        if NEURAL_POSE_FEATURE not in connection.features:
            raise GatewayError(f"robot {connection.robot_id} does not advertise {NEURAL_POSE_FEATURE}")
        return await connection.send_command(
            {
                "t": "pose_program",
                "segments": segments,
            },
            received_at=self.clock() if received_at is None else received_at,
            on_sequence=on_sequence,
        )

    async def estop(
        self,
        *,
        robot_id: str | None = None,
        received_at: float | None = None,
        detach: bool = False,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        command: dict[str, object] = {"t": "stop"}
        if detach:
            command["detach"] = True
        return await self._send(
            command,
            robot_id=robot_id,
            received_at=received_at,
            on_sequence=on_sequence,
        )

    async def set_profile(self, profile: str, *, robot_id: str | None = None) -> int:
        return await self._send(
            {"t": "profile", "name": profile},
            robot_id=robot_id,
        )

    async def set_state(
        self,
        name: str,
        sleep_s: int | None = None,
        *,
        robot_id: str | None = None,
    ) -> int:
        command: dict[str, object] = {"t": "state", "name": name}
        if sleep_s is not None:
            command["sleep_s"] = sleep_s
        return await self._send(command, robot_id=robot_id)

    async def request_snap(
        self,
        *,
        robot_id: str | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        return await self._send(
            {"t": "snap"},
            robot_id=robot_id,
            on_sequence=on_sequence,
        )

    async def set_camera(
        self,
        *,
        on: bool,
        fps: int,
        resolution: str,
        robot_id: str | None = None,
        snapshot_resolution: str | None = None,
        exposure_us: int | None = None,
        gain_x16: int | None = None,
        jpeg_quality: int | None = None,
        max_exposure_us: int | None = None,
        wait_for_ack: bool = False,
    ) -> int:
        command: dict[str, object] = {"t": "cam", "on": on, "fps": fps, "res": resolution}
        if snapshot_resolution is not None:
            command["snapshot_res"] = snapshot_resolution
        for key, value in (("exposure_us", exposure_us), ("gain_x16", gain_x16), ("jpeg_quality", jpeg_quality),
                           ("max_exposure_us", max_exposure_us)):
            if value is not None:
                command[key] = value
        connection = self._connection(robot_id)
        sequence = await connection.send_command(command, received_at=self.clock())
        if wait_for_ack:
            result = await connection.wait_terminal(sequence, timeout=None)
            if result.get("t") != "ack":
                raise GatewayError(str(result.get("msg") or result.get("code") or "Camera settings were not acknowledged"))
        return sequence

    async def set_microphone(
        self,
        *,
        on: bool,
        gate: str,
        robot_id: str | None = None,
        gain_db: int | None = None,
        vad_mode: int | None = None,
        silence_ms: int | None = None,
        max_recording_ms: int | None = None,
    ) -> int:
        command = {"t": "mic", "on": on, "gate": gate}
        if gain_db is not None:
            command["gain_db"] = gain_db
        for name, value in (("vad_mode", vad_mode), ("silence_ms", silence_ms), ("max_recording_ms", max_recording_ms)):
            if value is not None:
                command[name] = value
        return await self._send(command, robot_id=robot_id)

    def external_speech_active(self, robot_id: str) -> bool:
        return bool(self._external_speech.get(robot_id))

    def external_speech_remaining_ms(self, robot_id: str) -> int:
        owners = self._external_speech.get(robot_id)
        if not owners:
            return 0
        # PCM duration estimates the end. While the playback process is still
        # draining, existing heartbeats cover the next interval plus one missed
        # heartbeat. This is a local microphone expiry, never a playback timeout.
        remaining = max(0.0, max(owners.values()) - self.clock())
        return math.ceil((remaining + 2 * self.config.ping_interval_s) * 1000)

    def subscribe_external_speech(self, callback: Callable[[str, int, bool], None]) -> None:
        self._external_speech_callbacks.append(callback)

    def set_external_speech(
        self,
        robot_id: str,
        owner: str,
        active: bool,
        *,
        duration_ms: int = 0,
    ) -> None:
        """Audio-only state notification. Never await transport or a body reply."""
        owners = self._external_speech.setdefault(robot_id, {})
        before = bool(owners)
        now = self.clock()
        if active:
            owners[owner] = now + duration_ms / 1000
        else:
            owners.pop(owner, None)
        if not owners:
            self._external_speech.pop(robot_id, None)
        if not before and not owners:
            return
        connection = self._connections.get(robot_id)
        if connection is None:
            return
        # Capture state changes synchronously and independently of the socket.
        # A blocked/failed notification cannot hold host listening suppressed.
        if before != bool(owners):
            for callback in self._external_speech_callbacks:
                callback(robot_id, connection.epoch, bool(owners))
        connection._external_speech_revision += 1
        async def notify():
            try:
                while True:
                    revision = connection._external_speech_revision
                    if connection.is_p4_body:
                        await connection.send_control({"t":"pong"})
                    connection.external_speech_error = None
                    if revision == connection._external_speech_revision:
                        return
            except Exception as error:
                # Playback and motion continue. The regular heartbeat also
                # carries current state; no acknowledgement/retry timer exists.
                connection.external_speech_error = str(error)
        pending = connection._external_speech_notification
        if pending is None or pending.done():
            connection._external_speech_notification = asyncio.create_task(notify())

    async def set_speaker_volume(self, *, volume_percent: int, robot_id: str | None = None) -> int:
        return await self._send({"t": "speaker", "volume_percent": volume_percent}, robot_id=robot_id)

    async def set_wake_configuration(
        self,
        *,
        enabled: bool,
        model: str,
        robot_id: str | None = None,
        threshold: float | None = None,
    ) -> int:
        command = {"t": "wake", "enabled": enabled, "model": model}
        if threshold is not None:
            command["threshold"] = threshold
        return await self._send(command, robot_id=robot_id)

    async def set_calibration_mode(
        self,
        mode: str,
        *,
        robot_id: str | None = None,
    ) -> int:
        return await self._send(
            {"t": "mode", "name": mode},
            robot_id=robot_id,
        )

    async def set_servo(
        self,
        servo_id: int,
        degrees: float,
        duration_ms: int,
        *,
        robot_id: str | None = None,
    ) -> int:
        return await self._send(
            {
                "t": "servo",
                "id": servo_id,
                "deg": degrees,
                "ms": duration_ms,
            },
            robot_id=robot_id,
        )

    async def body_calibration(
        self, operation: str, values: Mapping[str, object] | None = None,
        *, robot_id: str | None = None,
    ) -> dict[str, object]:
        """Operator service only; return correlated device readback, never a host echo."""
        connection = self._connection(robot_id)
        fields = dict(values or {})
        if set(fields) - {"id", "channel", "home_us", "invert", "pulse_us", "home_cd", "us_per_degree"}:
            raise GatewayError("unknown calibration fields")
        sequence = await connection.send_command(
            {**fields, "t": "calibration", "op": operation}, received_at=self.clock(),
        )
        try:
            result = await connection.wait_terminal(sequence, timeout=5.0)
        except TimeoutError as error:
            connection.last_calibration = None
            connection._finish_pending(sequence, {"t": "cancelled", "seq": sequence, "code": "disconnect"})
            raise GatewayError("calibration readback timed out; refresh from the body before continuing") from error
        if result.get("t") != "calibration_status":
            raise GatewayError(str(result.get("msg") or result.get("code") or "calibration did not complete"))
        return result

    async def body_balance(self, operation: str, values: Mapping[str, object] | None = None,
                           *, robot_id: str | None = None) -> dict[str, object]:
        connection = self._connection(robot_id)
        fields = dict(values or {})
        if set(fields) - {"enabled", *BALANCE_TUNING_FIELDS}:
            raise GatewayError("unknown self-leveling fields")
        sequence = await connection.send_command(
            {**fields, "t": "balance", "op": operation}, received_at=self.clock())
        try:
            result = await connection.wait_terminal(sequence, timeout=5.0)
        except TimeoutError as error:
            connection.last_balance = None
            connection._finish_pending(sequence, {"t": "cancelled", "seq": sequence, "code": "disconnect"})
            raise GatewayError("self-leveling readback timed out; read from robot again") from error
        if result.get("t") != "balance_status":
            raise GatewayError(str(result.get("msg") or result.get("code") or "self-leveling setting did not complete"))
        return result

    async def body_motion_speed(self, operation: str, values: Mapping[str, object] | None = None,
                                *, robot_id: str | None = None) -> dict[str, object]:
        connection = self._connection(robot_id)
        fields = dict(values or {})
        if set(fields) - {"rate", "joint_speed_limit_deg_s"}:
            raise GatewayError("unknown motion speed fields")
        sequence = await connection.send_command(
            {**fields, "t": "motion_speed", "op": operation}, received_at=self.clock())
        try:
            result = await connection.wait_terminal(sequence, timeout=5.0)
        except TimeoutError as error:
            connection.last_motion_speed = None
            connection._finish_pending(sequence, {"t": "cancelled", "seq": sequence, "code": "disconnect"})
            raise GatewayError("motion speed readback timed out; read from robot again") from error
        if result.get("t") != "motion_speed_status":
            raise GatewayError(str(result.get("msg") or result.get("code") or "motion speed did not complete"))
        return result

    async def body_robot_settings(self, operation: str, values: Mapping[str, object] | None = None,
                                  *, robot_id: str | None = None) -> dict[str, object]:
        connection = self._connection(robot_id)
        if not connection.is_p4_body or ROBOT_SETTINGS_FEATURE not in connection.features:
            raise GatewayError("Update the P4 firmware to manage robot settings here")
        message = {**dict(values or {}), "t": "robot_settings", "op": operation}
        validate_control_message({**message, "seq": 1})
        if operation == "network" and GATEWAY_SWITCHING_FEATURE not in connection.features:
            await self.body_robot_settings("get", robot_id=connection.robot_id)
            if self._connection(connection.robot_id) is not connection:
                raise GatewayError("Body session changed before saving the network; read its settings again")
        token = message.get("robot_token")
        if token is not None:
            if self.token_store is None:
                raise GatewayError("Persistent pairing storage is required to change the robot token")
            # Persist both credentials before sending. Even an ambiguous timeout
            # or host restart must not strand a body which saved the new token.
            self.token_store.stage(connection.robot_id, str(token))
        sequence = await connection.send_command(message, received_at=self.clock())
        try:
            result = await connection.wait_terminal(sequence, timeout=8.0)
        except TimeoutError as error:
            connection._finish_pending(sequence, {"t": "cancelled", "seq": sequence, "code": "disconnect"})
            raise GatewayError("Settings result is unknown; reconnect and read from the robot before retrying") from error
        if result.get("t") != "robot_settings_status":
            raise GatewayError(str(result.get("msg") or result.get("code") or "robot settings did not complete"))
        return result

    async def body_storage(self, operation: str, *, robot_id: str | None = None) -> dict[str, object]:
        """Storage operations are operator-owned and settle only on device readback."""
        connection = self._connection(robot_id)
        if operation == "clear":
            # Read current readiness before starting a destructive operation;
            # a stale dashboard snapshot cannot establish mount/busy state.
            status = await self.body_storage("get", robot_id=connection.robot_id)
            if self._connection(connection.robot_id) is not connection:
                raise GatewayError("body session changed before storage clear; read its status again")
            if not status["available"] or not status["mounted"] or status["busy"]:
                raise GatewayError("storage must be mounted and idle before clearing logs and captures")
        sequence = await connection.send_command(
            {"t": "storage", "op": operation}, received_at=self.clock(),
        )
        try:
            result = await connection.wait_terminal(sequence, timeout=5.0)
        except TimeoutError as error:
            connection.last_storage = None
            connection._finish_pending(sequence, {"t": "cancelled", "seq": sequence, "code": "disconnect"})
            raise GatewayError("storage result timed out; read status from the body before continuing") from error
        if result.get("t") != "storage_status":
            raise GatewayError(str(result.get("msg") or result.get("code") or "storage operation did not complete"))
        return result

    async def set_servo_limits(
        self,
        servo_id: int,
        minimum: float,
        maximum: float,
        center: float,
        invert: bool,
        *,
        robot_id: str | None = None,
    ) -> int:
        return await self._send(
            {
                "t": "limits",
                "id": servo_id,
                "min": minimum,
                "max": maximum,
                "center": center,
                "invert": invert,
            },
            robot_id=robot_id,
        )

    async def save_calibration(self, *, robot_id: str | None = None) -> int:
        return await self._send({"t": "cal_save"}, robot_id=robot_id)

    async def save_pose(
        self,
        name: str,
        servos: list[list[object]],
        *,
        robot_id: str | None = None,
    ) -> int:
        return await self._send(
            {"t": "pose_save", "name": name, "servos": servos},
            robot_id=robot_id,
        )

    async def tts_speak(
        self,
        pcm_stream: Iterable[bytes] | AsyncIterable[bytes],
        *,
        robot_id: str | None = None,
        received_at: float | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        connection = self._connection(robot_id)
        return await connection.send_tts(
            pcm_stream,
            received_at=self.clock() if received_at is None else received_at,
            on_sequence=on_sequence,
        )

    async def cancel_speech(
        self,
        *,
        robot_id: str,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        return await self._send({"t": "tts", "op": "cancel"},
            robot_id=robot_id, on_sequence=on_sequence)

    async def wait_terminal(
        self,
        sequence: int,
        *,
        robot_id: str | None = None,
        epoch: int | None = None,
        timeout: float | None = 5.0,
    ) -> dict[str, object]:
        if epoch is not None:
            for receipt in reversed(self.terminals):
                if receipt["robot_id"] == robot_id and receipt["epoch"] == epoch and receipt["seq"] == sequence:
                    return dict(receipt["result"])
        connection = self._connection(robot_id)
        if epoch is not None and connection.epoch != epoch:
            raise GatewayError(f"command belongs to ended robot session {epoch}, not {connection.epoch}")
        return await connection.wait_terminal(sequence, timeout=timeout)

    async def revoke_token(self, robot_id: str) -> None:
        if self.token_store is not None:
            self.token_store.revoke(robot_id)
        self._tokens.pop(robot_id, None)
        connection = self._connections.get(robot_id)
        if connection is not None:
            await connection.close(4001, "token revoked", cancel_code="disconnect")

    async def disconnect_virtual_robots(self, reason: str = "physical robot connected") -> list[str]:
        disconnected: list[str] = []
        for robot_id, connection in tuple(self._connections.items()):
            if connection.is_virtual or robot_id.endswith("-sim"):
                disconnected.append(robot_id)
                await connection.close(4010, reason, cancel_code="disconnect")
        return disconnected

    def set_token(self, robot_id: str, token: str) -> None:
        if not robot_id or not token or len(token) > 128:
            raise ValueError("robot_id and bounded token are required")
        if self.token_store is not None:
            self.token_store.set(robot_id, token)
        self._tokens[robot_id] = token

    def subscribe_events(self, callback: GatewayCallback) -> None:
        self._event_callbacks.append(callback)

    def unsubscribe_events(self, callback: GatewayCallback) -> None:
        if callback in self._event_callbacks:
            self._event_callbacks.remove(callback)

    def subscribe_frames(self, callback: GatewayCallback) -> None:
        self._frame_callbacks.append(callback)

    def unsubscribe_frames(self, callback: GatewayCallback) -> None:
        if callback in self._frame_callbacks:
            self._frame_callbacks.remove(callback)

    def subscribe_transcripts(self, callback: GatewayCallback) -> None:
        self._transcript_callbacks.append(callback)

    def subscribe_commands(self, callback: GatewayCallback) -> None:
        self._command_callbacks.append(callback)

    def unsubscribe_commands(self, callback: GatewayCallback) -> None:
        if callback in self._command_callbacks:
            self._command_callbacks.remove(callback)

    def subscribe_diagnostics(self, callback: Callable[[dict[str, object]], None]) -> None:
        self._diagnostic_callbacks.append(callback)

    def unsubscribe_diagnostics(self, callback: Callable[[dict[str, object]], None]) -> None:
        if callback in self._diagnostic_callbacks:
            self._diagnostic_callbacks.remove(callback)

    def _record_diagnostic(self, diagnostic: dict[str, object]) -> None:
        for callback in tuple(self._diagnostic_callbacks):
            callback(dict(diagnostic))

    async def publish_transcript(self, transcript: dict[str, object]) -> None:
        await _publish(self._transcript_callbacks, transcript)
        if transcript.get("source") == "environment_adapter":
            text = transcript.get("text")
            if isinstance(text, str) and text.strip():
                clean = text.strip()[:2000]
                role = str(transcript.get("role") or "assistant").strip().lower()
                event_name = "user_transcript" if role == "user" else "assistant_text"
                now = self.clock()
                if event_name == "assistant_text" and role != "system":
                    prev = self._last_assistant_broadcast
                    if prev is not None and prev[0] == clean and (now - prev[1]) < 15.0:
                        return
                    self._last_assistant_broadcast = (clean, now)
                event_payload: dict[str, object] = {
                    "t": "event",
                    "name": event_name,
                    "text": clean,
                }
                if role == "system":
                    event_payload["source"] = "system"
                target_id = transcript.get("robot_id")
                for rid, connection in tuple(self._connections.items()):
                    if target_id is not None and rid != target_id:
                        continue
                    if "room_chat_v1" not in connection.features:
                        continue
                    try:
                        await connection.send_control(event_payload)
                    except (ConnectionClosed, OSError):
                        pass

    def _active_joint_contract(self, now: float) -> dict[str, object]:
        if not self._connections:
            return v2_joint_contract()
        primary_id, primary = min(
            self._connections.items(),
            key=lambda item: (
                1 if now - item[1].last_control_at >= CONTROL_STALE_SECONDS else 0,
                1 if (item[1].is_virtual or item[0].endswith("-sim")) else 0,
                0 if item[1].model in ("v2-12servo", "v3-12servo") else 1,
                item[0],
            ),
        )
        return v1_joint_contract() if primary.model == "v1-8servo" else v2_joint_contract()

    def status(self) -> dict[str, object]:
        now = self.clock()
        return {
            "profile": self.config.profile,
            "effective_caps": _profile_caps(self.config.profile),
            "joint_contract": self._active_joint_contract(now),
            "faults": {"wall_clock_offset_s": self.clock_source.wall_offset},
            "robots": {
                robot_id: {
                    "connected": True,
                    "connection_state": (
                        "stale"
                        if now - connection.last_control_at >= CONTROL_STALE_SECONDS
                        else "online"
                    ),
                    "epoch": connection.epoch,
                    "next_sequence": connection.next_sequence,
                    "profile": connection.profile,
                    "mode": connection.mode,
                    "transport": connection.transport,
                    "local_address": connection.local_address,
                    "features": list(connection.features),
                    "model": connection.model,
                    "joint_contract": (
                        v1_joint_contract()
                        if connection.model == "v1-8servo"
                        else v2_joint_contract()
                    ),
                    "firmware": connection.firmware,
                    "virtual": connection.is_virtual,
                    "capabilities": connection.capabilities,
                    "robot_commands": body_commands(connection.model, connection.features, connection.capabilities),
                    "body_command_sequence": connection.body_command_sequence,
                    "camera_frames": {"received": connection.camera_frames_received,
                        "counter": connection.camera_frame_counter,
                        "age_ms": (max(0.0, now - connection.camera_received_at) * 1000
                                   if connection.camera_received_at is not None else None)},
                    "body_command_source": connection.body_command_source,
                    "body_command": connection.body_command,
                    "active_speech_sequence": connection.speech_command_sequence,
                    "active_walk_sequence": next((seq for seq, item in connection.pending.items()
                        if not item.future.done() and item.command.get("name") == "walk" and "update" not in item.command), None),
                    "active_walk_finishing": next((
                        bool(item.finishing or item.producer_error)
                        for item in connection.pending.values()
                        if not item.future.done() and item.command.get("name") == "walk" and "update" not in item.command
                    ), False),
                    "active_walk": next((dict(item.command) for item in connection.pending.values()
                        if not item.future.done() and item.command.get("name") == "walk" and "update" not in item.command), None),
                    "effective_caps": _profile_caps(connection.profile),
                    "pending": sum(
                        not command.future.done() for command in connection.pending.values()
                    ),
                    "pending_sequences": sorted(connection.pending),
                    "heartbeat_age_ms": int(
                        max(0.0, now - connection.last_control_at) * 1000
                    ),
                    "heartbeat": {
                        "ping_interval_s": self.config.ping_interval_s,
                        "control_frames_received": connection.control_frames_received,
                        "json_pings_sent": connection.json_pings_sent,
                        "last_control_type": connection.last_control_type,
                    },
                    "last_terminal": (
                        next(reversed(connection.completed.values()))
                        if connection.completed
                        else None
                    ),
                    "last_command": connection.last_command,
                    "body_clock": connection.clock_diagnostics(),
                    "microphone_level": round(connection.microphone_level, 6),
                    "audio_input": connection.audio_input,
                    "external_speech_active": self.external_speech_active(robot_id),
                    "external_speech_error": connection.external_speech_error,
                    "audio_input_age_ms": (round((self.clock() - connection.audio_input_received_at) * 1000)
                                           if connection.audio_input is not None else None),
                    "status": connection.last_status,
                    "calibration": connection.last_calibration,
                    "storage": connection.last_storage,
                    "motion_speed": connection.last_motion_speed,
                    "balance_settings": connection.last_balance,
                    "walking_source": self.walking_sources.get(robot_id, {"source": "native"}),
                    "ai_fenced": self.is_robot_fenced(robot_id),
                }
                for robot_id, connection in self._connections.items()
            }
        }

    def jump_wall_clock(self, seconds: float) -> None:
        self.clock_source.jump_wall_clock(seconds)

    async def status_snapshot(self) -> dict[str, object]:
        async with self._lock:
            return self.status()

    def configure_camera_attitude_history(self, robot_id, window_s):
        """Camera metric owner supplies its existing frame freshness window."""
        if window_s:
            self._camera_attitude_windows[robot_id] = window_s
        else:
            self._camera_attitude_windows.pop(robot_id, None)
            connection = self._connections.get(robot_id)
            if connection is not None:
                connection.camera_attitudes.clear()

    def camera_frame_attitude(self, robot_id, epoch, metadata):
        from gateway.depth_motion import frame_attitude
        connection = self._connections.get(robot_id)
        if connection is None or connection.epoch != epoch:
            return dict(available=False, reason="Camera attitude belongs to disconnected body epoch")
        return frame_attitude(list(connection.camera_attitudes), metadata)

    def body_sensor_observation(self, robot_id: str) -> dict[str, object]:
        """Latest paired sensor packet from this connection, without HTTP polling.

        Device scan/sample clocks describe acquisition; received_at describes host
        receipt. Neither establishes measured network delay or foot contact. No
        freshness cutoff or movement admission policy belongs in this projection.
        """
        connection = self._connection(robot_id)
        imu = (connection.last_status or {}).get("imu") or {}
        feedback = imu.get("joint_feedback")
        if feedback is None:
            raise GatewayError("This robot has not supplied joint feedback telemetry")
        labels = ("R1", "R2", "L1", "L2", "R4", "R3", "L3", "L4") if feedback.get("map") == 1 else V2_JOINT_LABELS
        joint_count = len(labels)
        joints = {}
        for index, name in enumerate(labels):
            joints[name] = {
                "raw_adc": feedback.get("raw_adc",[None]*joint_count)[index],
                "signal_millivolts": feedback.get("signal_millivolts",[None]*joint_count)[index],
                "filtered_model_deg": feedback["filtered_model_deg"][index],
                "velocity_deg_s": feedback["velocity_deg_s"][index],
                "commanded_model_deg": feedback["commanded_model_deg"][index],
                "sampled_us": feedback["sampled_us"][index],
                "feedback_usable": bool(feedback["usable_mask"] & (1 << index)),
                "feedback_faults": [name for name in (
                    "unavailable", "clipped", "below_calibration", "above_calibration")
                    if feedback[name + "_mask"] & (1 << index)],
            }
        events = self.body_events.observation(robot_id,connection.epoch,imu)
        return {"epoch": connection.epoch, "model": connection.model, "joints": joints,
                "events":events,
                "imu": {key: value for key, value in imu.items() if key != "joint_feedback"},
                "feedback": {**{key: feedback[key] for key in (
                    "device_us", "scan", "scan_us", "revision", "enabled", "stalled_joints")},
                    "health": {key: feedback[key] for key in ("enabled", "calibrated_mask",
                        "unavailable_mask", "clipped_mask", "below_calibration_mask", "above_calibration_mask")}},
                "received_at": imu["received_at"], "received_monotonic_s": imu.get("received_monotonic_s")}

    async def maintenance_address(self, robot_id: str) -> str:
        """Resolve HTTP maintenance from the selected authenticated LAN peer."""
        connection = self._connection(robot_id)
        if connection.is_virtual:
            raise GatewayError("Virtual simulation bodies do not expose ESP32 Wi-Fi HTTP maintenance")
        peer = getattr(connection.websocket, "remote_address", None)
        if connection.transport != "lan" or not isinstance(peer, tuple) or not peer:
            raise GatewayError("This robot connection does not expose its Wi-Fi maintenance address")
        return str(peer[0])

    async def _send(
        self,
        command: Mapping[str, object],
        *,
        robot_id: str | None,
        received_at: float | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
        valid_for_ms: int | None = None,
    ) -> int:
        connection = self._connection(robot_id)
        return await connection.send_command(
            command,
            received_at=self.clock() if received_at is None else received_at,
            on_sequence=on_sequence,
            valid_for_ms=valid_for_ms,
        )

    def _connection(self, robot_id: str | None) -> GatewayConnection:
        if robot_id is not None:
            connection = self._connections.get(robot_id)
        elif len(self._connections) == 1:
            connection = next(iter(self._connections.values()))
        else:
            connection = None
        if connection is None:
            raise RobotOfflineError("requested robot is not connected")
        return connection

    def _record_terminal(
        self,
        connection: GatewayConnection,
        sequence: int,
        result: Mapping[str, object],
        command: Mapping[str, object],
    ) -> None:
        self.terminals.append(
            {
                "robot_id": connection.robot_id,
                "epoch": connection.epoch,
                "seq": sequence,
                "result": dict(result),
            }
        )
        self._record_diagnostic({
            **command, **result, **connection.clock_diagnostics(),
            "event": "command_result", "robot_id": connection.robot_id,
            "epoch": connection.epoch, "seq": sequence,
            "command_type": command.get("t"),
        })

    async def _publish_event(self, event: dict[str, object]) -> None:
        await _publish(self._event_callbacks, event)

    async def _publish_frame(self, frame: dict[str, object]) -> None:
        await _publish(self._frame_callbacks, frame)

    async def _publish_command(self, command: dict[str, object]) -> None:
        if command.get("t") == "robot_settings":
            command = {key: value for key, value in command.items() if key not in {"wifi_password", "setup_password", "robot_token"}}
        await _publish(self._command_callbacks, command)


async def _receive_hello(websocket: Any) -> dict[str, object]:
    raw = await asyncio.wait_for(websocket.recv(), timeout=3.0)
    if not isinstance(raw, str):
        raise RuntimeError("hello must be a text frame")
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("t") != "hello":
        raise RuntimeError("first body message must be hello")
    try:
        validate_control_message(value)
    except ProtocolValidationError as error:
        if error.reason != "range:ver" or type(value.get("ver")) is not int:
            raise
    return value


async def _send_control(websocket: Any, message: Mapping[str, object]) -> None:
    validate_control_message(message)
    await websocket.send(json.dumps(message, separators=(",", ":")))


def _command_needs_done(command: Mapping[str, object]) -> bool:
    message_type = command.get("t")
    if message_type == "intent" and command.get("name") == "walk" and "update" in command:
        return False  # settings acknowledgement; original walk owns completion
    return (
        message_type in {"intent", "motion_plan", "pose_program", "snap", "calibration", "storage", "motion_speed", "robot_settings", "balance"}
        or (message_type == "tts" and command.get("op") == "start")
        or (message_type == "state" and command.get("name") == "sleep")
    )


async def _publish(callbacks: list[GatewayCallback], payload: dict[str, object]) -> None:
    for callback in tuple(callbacks):
        result = callback(dict(payload))
        if inspect.isawaitable(result):
            await result


def _profile_caps(profile: str) -> dict[str, object]:
    return {
        "camera_max_fps": 15,
        "camera_default_resolution": "QVGA" if profile == "tether" else "VGA",
        "microphone_gates": ["open", "vad", "wake"],
        "status_interval_s": 30 if profile == "tether" else 5,
    }
