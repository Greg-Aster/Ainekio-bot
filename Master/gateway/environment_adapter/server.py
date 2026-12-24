from __future__ import annotations

import asyncio
import base64
import hmac
import json
import math
from copy import deepcopy
from pathlib import Path
import struct
from collections import deque
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Any, AsyncContextManager, Callable, Mapping
from uuid import uuid4
from time import time

from gateway.plugins import (
    CameraAnalysis,
    AudioUtterance,
    AudioUtterancePlugin,
    robot_utterance_id,
)
from gateway.security import _atomic_secure_json, _read_json
from gateway.perception import RecognitionResult
from gateway.server.service import CONTROL_STALE_SECONDS, ActionExpiredError, GatewayError, GatewayService
from gateway.body_capabilities import body_commands, expression_library
from gateway.spatial_curiosity import SECTOR_COUNT, SpatialCuriosityTracker
from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE, MIC_PCM_FRAME_TYPE
from protocol.control_v1 import COMMAND_DEADLINE_FEATURE, LOCOMOTION_FEATURE, WALK_STEERING_FEATURE, WALK_LATERAL_FEATURE, MAX_SEQUENCE, ProtocolValidationError, validate_walk_controls
from websockets.exceptions import ConnectionClosed

from .speech_transport import (
    SpeechAudioMessage,
    play_computer_speech,
    paced_speaker_frames,
    parse_speech_audio_message,
)
from .translation import (
    BridgeAction,
    translate_environment_action,
    is_locomotion_translation,
    locomotion_commands,
    valid_locomotion_goal,
)
from .action_receipts import ActionConflictError, ActionReceipts
from .coarticulator import (
    CoarticulatedActionHandle,
    UtteranceCoarticulator,
    parse_action_coarticulation,
)


ADAPTER_PROTOCOL_VERSION = 1
MAX_AUDIO_UTTERANCE_MESSAGE_BYTES = 512 * 1024
AUDIO_UTTERANCE_MAGIC = b"AIKAUD01"
AUDIO_UTTERANCE_HEADER_BYTES = len(AUDIO_UTTERANCE_MAGIC) + 4
MICROPHONE_LEVEL_INTERVAL_SECONDS = 0.1
BRIDGE_SEND_TIMEOUT_SECONDS = 2.0
CAMERA_DELIVERY_QUEUE_LENGTH = 1
MAX_WALK_UPDATE_VALIDITY_MS = 2000
WALK_UPDATE_ACK_TIMEOUT_SECONDS = 2.0
CANCELLATION_TIMEOUT_SECONDS = 2.0
CONTINUOUS_LOCOMOTION_ORPHAN_TIMEOUT_SECONDS = 8.0
EXTERNAL_SPEECH_MAX_LEASE_SECONDS = 90.0
PENDING_BOOT_WAKE_TTL_SECONDS = 120.0
PENDING_BOOT_WAKE_PHOTO_MAX_AGE_SECONDS = 8.0


@dataclass(frozen=True)
class EnvironmentAdapterConfig:
    token: str
    receipt_path: str
    session_id: str = "ainekio-01"
    environment_id: str = "ainekio"
    adapter_id: str = "ainekio-gateway"
    robot_id: str | None = None
    max_utterance_ms: int = 15000
    freestyle_enabled: bool = True

    def __post_init__(self) -> None:
        if not self.token.strip() or len(self.token) > 512:
            raise ValueError("a bounded environment adapter token is required")
        if not 20 <= self.max_utterance_ms <= 15000 or self.max_utterance_ms % 20:
            raise ValueError("max utterance duration must be a 20 ms multiple up to 15 seconds")
def encode_audio_utterance_message(
    utterance: AudioUtterance,
    *,
    session_id: str,
) -> bytes:
    metadata = json.dumps(
        utterance.metadata(session_id=session_id),
        separators=(",", ":"),
    ).encode("utf-8")
    wav = utterance.wav_bytes()
    encoded = (
        AUDIO_UTTERANCE_MAGIC
        + struct.pack("<I", len(metadata))
        + metadata
        + wav
    )
    if len(encoded) > MAX_AUDIO_UTTERANCE_MESSAGE_BYTES:
        raise GatewayError("audio utterance exceeds its bridge size limit")
    return encoded


class EnvironmentAdapter:
    def __init__(
        self,
        gateway: GatewayService,
        config: EnvironmentAdapterConfig,
        *,
        clock: Callable[[], float] = monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        continuous_locomotion_orphan_timeout_s: float = CONTINUOUS_LOCOMOTION_ORPHAN_TIMEOUT_SECONDS,
        external_speech_max_lease_s: float = EXTERNAL_SPEECH_MAX_LEASE_SECONDS,
    ) -> None:
        self.gateway = gateway
        self.config = config
        self.clock = clock
        self.utcnow = utcnow
        self._continuous_orphan_timeout_s = continuous_locomotion_orphan_timeout_s
        self._external_speech_max_lease_s = external_speech_max_lease_s
        self._orphan_walk_task: asyncio.Task[None] | None = None
        self.receipts = ActionReceipts(config.receipt_path)
        self._speech_settings_path = Path(config.receipt_path).with_name('speech-output.json') if config.receipt_path != ':memory:' else None
        self._speech_target = (_read_json(self._speech_settings_path)['playbackTarget']
            if self._speech_settings_path and self._speech_settings_path.exists() else 'robot')
        self._computer_device = (_read_json(self._speech_settings_path).get('computerDevice', '')
            if self._speech_settings_path and self._speech_settings_path.exists() else '')
        self._computer_speech: dict[str, asyncio.Task[None]] = {}
        self._bridge_external_speech: dict[
            int,
            dict[str, tuple[str, asyncio.Task[None] | None, str | None, str | None]],
        ] = {}
        self._coarticulator = UtteranceCoarticulator(
            clock=self.clock,
            release_face=self._release_coarticulated_face,
            renew_face=self._renew_coarticulated_face,
        )
        self._locomotion_yaw: dict[str, dict[str, object]] = {}
        self._spatial_curiosity = SpatialCuriosityTracker()
        self._ground_range_selection: dict[str, object] | None = None
        self._ground_range_measurement: dict[str, object] | None = None
        self.locomotion_measurement: Callable[..., dict[str, object]] | None = None
        self.selected_ground_range: Callable[..., dict[str, object]] | None = None
        self.depth_demand = None
        self._depth_consumers: dict[int, dict[str, str]] = {}
        self.recognition_status: Callable[[], dict[str, object]] | None = None
        self.camera_analysis: Callable[[str | None], CameraAnalysis | None] | None = None
        self.camera_analysis_by_frame_id: Callable[[str, str | None], CameraAnalysis | None] | None = None
        self.camera_capture: Callable[[dict[str, object]], asyncio.Future[CameraAnalysis] | None] | None = None
        self.vision_operation = None
        self._analysis_waiters: list[tuple[Callable[[CameraAnalysis], bool], asyncio.Future[CameraAnalysis]]] = []
        self._websocket: Any | None = None
        self._availability_watchers: set[Any] = set()
        self._send_lock = asyncio.Lock()
        self._cancelling_actions: set[str] = set()
        self._camera_observation_count = 0
        self._latest_camera_frame: dict[str, object] | None = None
        self._pending_snapshot_context: dict[str, object] | None = None
        self._pending_snapshot_key: tuple[str, int, int] | None = None
        self._robot_action_contexts: dict[
            tuple[str, int, int],
            dict[str, object],
        ] = {}
        self._robot_snapshot_contexts: dict[
            tuple[str, int, int],
            dict[str, object],
        ] = {}
        self._pending_action_visuals: dict[
            str,
            asyncio.Future[dict[str, object] | None],
        ] = {}
        self._camera_delivery_queue: asyncio.Queue[
            tuple[dict[str, object], dict[str, object]]
        ] | None = None
        self._camera_delivery_task: asyncio.Task[None] | None = None
        self._snapshot_in_flight = False
        self._snapshot_lock = asyncio.Lock()
        self._last_microphone_level_at = float("-inf")
        self._microphone_level_task: asyncio.Task[None] | None = None
        self._last_audio_result: dict[str, object] | None = None
        self._text_stream: deque[dict[str, object]] = deque(maxlen=80)
        self._text_stream_ids: deque[str] = deque(maxlen=160)
        self._action_tasks: set[asyncio.Task[None]] = set()
        self._active_action_ids: set[str] = set()
        self._motion_stall_aborts: dict[
            str,
            tuple[str | None, int | None, int | None, str | None, asyncio.Future[dict[str, object]]],
        ] = {}
        self._walk_update_task: asyncio.Task[None] | None = None
        self._bridge_ready = False
        self._announced_camera_ready: tuple[str, int | None, bool] | None = None
        self._pending_boot_wake_ttl_s = PENDING_BOOT_WAKE_TTL_SECONDS
        self._pending_boot_wake: dict[str, Any] | None = None
        self._preferred_robot_id: str | None = None
        self._fenced_robot_ids: set[str] = getattr(gateway, "_fenced_robot_ids", set())
        self.behavior_enabled: bool = True
        self._settings_requests: dict[str, asyncio.Future[dict[str, object]]] = {}
        self._audio_utterances = AudioUtterancePlugin(
            gateway,
            self._handle_gateway_utterance,
            max_duration_ms=config.max_utterance_ms,
            utcnow=utcnow,
        )
        if hasattr(gateway, "environment_adapter"):
            gateway.environment_adapter = self
        gateway.subscribe_events(self._handle_gateway_event)
        gateway.subscribe_frames(self._handle_gateway_frame)
        gateway.subscribe_transcripts(self._handle_gateway_transcript)

    def is_robot_fenced(self, robot_id: str | None) -> bool:
        return isinstance(robot_id, str) and robot_id in self._fenced_robot_ids

    async def set_robot_fenced(self, robot_id: str, fenced: bool) -> dict[str, object]:
        set_fn = getattr(self.gateway, "set_robot_fenced", None)
        if callable(set_fn):
            return await set_fn(robot_id, fenced)
        clean_id = robot_id.strip()
        changed = (clean_id in self._fenced_robot_ids) != bool(fenced)
        if fenced:
            self._fenced_robot_ids.add(clean_id)
        else:
            self._fenced_robot_ids.discard(clean_id)
        await self.on_robot_fence_changed(clean_id, bool(fenced), changed=changed)
        return {
            "robot_id": clean_id,
            "ai_fenced": bool(fenced),
            "fenced_robots": sorted(self._fenced_robot_ids),
        }

    async def on_robot_fence_changed(
        self,
        robot_id: str,
        fenced: bool,
        *,
        changed: bool = True,
    ) -> None:
        if fenced:
            self._release_fenced_bridge_external_speech(robot_id)
            self._coarticulator.cancel_scope(robot_id)
            sel_id, _ = self._selected_robot()
            if sel_id == robot_id:
                for task in tuple(self._computer_speech.values()):
                    if not task.done():
                        task.cancel()
            pending_wake = self._pending_boot_wake
            if pending_wake is not None and pending_wake.get("robot_id") == robot_id:
                self._pending_boot_wake = None

            cancelled_wire = False
            try:
                recoverable = await asyncio.to_thread(self.receipts.recoverable)
            except Exception:
                recoverable = []
            for row in recoverable:
                if row["state"] == "terminal":
                    continue
                try:
                    payload = json.loads(row["payload"]) if row.get("payload") else {}
                    wire = json.loads(row["wire"]) if row.get("wire") else None
                except Exception:
                    continue
                wire_robot = wire.get("robotId") if isinstance(wire, Mapping) else None
                target_match = (
                    wire_robot == robot_id
                    or (wire_robot is None and sel_id == robot_id)
                )
                if not target_match:
                    continue
                if isinstance(wire, Mapping) and wire.get("kind") in ("intent", "freestyle"):
                    cancelled_wire = True
                try:
                    await self._cancel_action(
                        {
                            "actionId": row["id"],
                            "cancellationId": f"{row['id']}:standalone-fence",
                            "bodyLease": payload.get("bodyLease") if isinstance(payload, Mapping) else None,
                            "reason": "robot_fenced_standalone_control",
                        }
                    )
                except Exception:
                    pass

            # Ensure standing-hold stop (`detach=False`) if an EnvironmentAdapter-owned walk or
            # active Freestyle job is still running on `robot_id`.
            cancel_fs = getattr(self.gateway, "freestyle_cancel", None)
            bridge_owner = getattr(cancel_fs, "__self__", None) if cancel_fs is not None else None
            active_fs = getattr(bridge_owner, "active", None)
            active_job_id = active_fs.get(robot_id) if isinstance(active_fs, Mapping) else None
            if isinstance(active_job_id, str) and active_job_id and callable(cancel_fs):
                try:
                    await cancel_fs(active_job_id)
                    cancelled_wire = True
                except Exception:
                    pass
            robot_info = (self.gateway.status().get("robots") or {}).get(robot_id)
            if isinstance(robot_info, Mapping) and robot_info.get("connected") is True:
                if cancelled_wire or robot_info.get("active_walk_sequence") is not None:
                    try:
                        await self.gateway.estop(robot_id=robot_id, detach=False)
                    except Exception:
                        pass

        if changed:
            await self._publish_availability()
            if self._bridge_ready and self._websocket is not None:
                await self._send_observation()

    def _release_fenced_bridge_external_speech(self, fenced_robot_id: str) -> None:
        for ws_id, socket_leases in list(self._bridge_external_speech.items()):
            for scoped_owner, (leased_robot_id, expiry_task, prev_utt, prev_exec) in list(socket_leases.items()):
                if leased_robot_id == fenced_robot_id:
                    socket_leases.pop(scoped_owner, None)
                    if expiry_task is not None and not expiry_task.done():
                        expiry_task.cancel()
                    self.gateway.set_external_speech(leased_robot_id, scoped_owner, False)
                    self._coarticulator.notify_external_speech(
                        leased_robot_id,
                        active=False,
                        utterance_id=prev_utt,
                        execution_id=prev_exec,
                    )
            if not socket_leases:
                self._bridge_external_speech.pop(ws_id, None)

    async def _broadcast_gateway_bridge_status(self, robot_id: str | None = None) -> None:
        fn = getattr(self.gateway, "broadcast_bridge_status", None)
        if callable(fn):
            await fn(robot_id)

    async def aclose(self) -> None:
        self._bridge_ready = False
        if getattr(self.gateway, "environment_adapter", None) is self:
            self.gateway.environment_adapter = None
        self._announced_camera_ready = None
        self._pending_boot_wake = None
        self._release_bridge_external_speech()
        self._disconnect_settings()
        self._cancel_orphan_walk_timer()
        unsubscribe_events = getattr(self.gateway, "unsubscribe_events", None)
        if callable(unsubscribe_events):
            unsubscribe_events(self._handle_gateway_event)
        unsubscribe_frames = getattr(self.gateway, "unsubscribe_frames", None)
        if callable(unsubscribe_frames):
            unsubscribe_frames(self._handle_gateway_frame)
        pending_tasks = [
            task
            for task in (
                *self._action_tasks,
                *self._computer_speech.values(),
                self._camera_delivery_task,
                self._microphone_level_task,
                self._walk_update_task,
            )
            if task is not None and not task.done()
        ]
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._action_tasks.clear()
        self._computer_speech.clear()
        await self._coarticulator.aclose()
        await asyncio.to_thread(self.receipts.close)

    async def _release_coarticulated_face(
        self,
        robot_id: str,
        epoch: int | None,
        face_token: str,
    ) -> None:
        robot = self.gateway.status().get("robots", {}).get(robot_id)
        if (
            not isinstance(robot, Mapping)
            or robot.get("connected") is not True
            or (epoch is not None and robot.get("epoch") != epoch)
            or "face_feedback_v1" not in (robot.get("features") or ())
        ):
            return
        await self.gateway.queue_intent(
            "face",
            {"release": True, "token": face_token, "if_token": face_token},
            robot_id=robot_id,
            received_at=self.clock(),
        )

    async def _renew_coarticulated_face(
        self,
        robot_id: str,
        epoch: int | None,
        expression: str,
        face_token: str,
        timeout_ms: int,
    ) -> None:
        robot = self.gateway.status().get("robots", {}).get(robot_id)
        if (
            not isinstance(robot, Mapping)
            or robot.get("connected") is not True
            or (epoch is not None and robot.get("epoch") != epoch)
            or "face_feedback_v1" not in (robot.get("features") or ())
        ):
            return
        await self.gateway.queue_intent(
            "face",
            {
                "expr": expression,
                "token": face_token,
                "if_token": face_token,
                "background": False,
                "timeout_ms": timeout_ms,
            },
            robot_id=robot_id,
            received_at=self.clock(),
        )

    async def _request_settings(self, kind: str, values: dict[str, object]) -> dict[str, object]:
        if not self._bridge_ready or self._websocket is None:
            raise GatewayError("MetaHuman Environment Bridge is disconnected")
        request_id = str(uuid4())
        future = asyncio.get_running_loop().create_future()
        self._settings_requests[request_id] = future
        try:
            if not await self._send({"type": kind, "version": ADAPTER_PROTOCOL_VERSION,
                    "requestId": request_id, **values}):
                raise GatewayError("MetaHuman Environment Bridge disconnected")
            try:
                result = await asyncio.wait_for(future, timeout=5.0)
            except asyncio.TimeoutError as exc:
                raise GatewayError("MetaHuman settings request unconfirmed; refresh its state before retrying") from exc
            if result.get("error"):
                raise GatewayError(str(result["error"]))
            if result.get("type") != kind + ".result":
                raise GatewayError("MetaHuman returned mismatched settings")
            return result
        finally:
            self._settings_requests.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def speech_output_settings(self, playback_target: str | None = None, *, computer_device: str | None = None) -> dict[str, object]:
        if playback_target is not None:
            if playback_target not in {'robot', 'computer'}:
                raise ValueError('playbackTarget must be robot or computer')
            device = self._computer_device if computer_device is None else computer_device
            if not isinstance(device, str) or '\0' in device:
                raise ValueError('computerDevice must be an audio output name')
            if self._speech_settings_path:
                await asyncio.to_thread(_atomic_secure_json, self._speech_settings_path,
                    {'playbackTarget': playback_target, 'computerDevice': device})
            self._speech_target = playback_target
            self._computer_device = device
            await self._send_observation()
        return {'playbackTarget': self._speech_target, **({'computerDevice':self._computer_device} if self._computer_device else {})}

    def record_text_stream_message(self, raw: Mapping[str, object]) -> dict[str, object] | None:
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        msg_id = str(raw.get("id") or f"mh-text-{uuid4().hex[:16]}").strip()
        if msg_id in self._text_stream_ids:
            return None
        role_raw = str(raw.get("role") or "assistant").strip().lower()
        role = role_raw if role_raw in {"assistant", "user", "system"} else "assistant"
        entry: dict[str, object] = {
            "id": msg_id,
            "text": text.strip()[:4000],
            "role": role,
            "timestamp": (
                str(raw["timestamp"]).strip()
                if isinstance(raw.get("timestamp"), str) and str(raw["timestamp"]).strip()
                else self.utcnow().isoformat()
            ),
        }
        for key in ("source", "cognitiveMode", "executionId"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                entry[key] = val.strip()[:80]
        self._text_stream_ids.append(msg_id)
        self._text_stream.append(entry)
        return entry

    def clear_text_stream(self) -> None:
        self._text_stream.clear()

    async def _capture_turn_visual(self, correlation_id: str) -> dict[str, object] | None:
        _, robot = self._selected_robot()
        if robot is None or robot.get("connection_state") != "online":
            return None
        capabilities = robot.get("capabilities")
        if not isinstance(capabilities, Mapping) or capabilities.get("camera") is not True:
            return None
        action_id = f"{correlation_id}:photo"
        visual_future = asyncio.get_running_loop().create_future()
        self._remember_action_visual(action_id, visual_future)
        try:
            capture = await self.handle_action({"id": action_id, "type": "captureImage"})
            if capture.get("type") == "completed" and visual_future.done():
                visual = await self._complete_camera_visual(visual_future.result())
                if visual is not None:
                    visual["metadata"].pop("actionId", None)
                    visual["metadata"]["correlationId"] = correlation_id
                    return visual
        except (GatewayError, ConnectionClosed, OSError):
            return None
        finally:
            self._pending_action_visuals.pop(action_id, None)
            if not visual_future.done():
                visual_future.cancel()
        return None

    async def submit_operator_text(
        self,
        raw_text: str,
        *,
        sender: str = "Operator",
        channel: str = "body-control",
    ) -> dict[str, object]:
        clean = raw_text.strip()[:500]
        if not clean:
            raise ValueError("Message text must not be empty")
        if not (self._bridge_ready and self._websocket is not None and not self._websocket.closed):
            raise GatewayError("MetaHuman Environment Bridge is disconnected")
        robot_id, _ = self._selected_robot()
        self._spatial_curiosity.record_human_activity(robot_id, self.clock())
        event_id = f"operator-text:{uuid4()}"
        timestamp = self.utcnow().isoformat()
        entry = self.record_text_stream_message(
            {
                "id": event_id,
                "text": clean,
                "role": "user",
                "source": channel,
                "timestamp": timestamp,
            }
        )
        visual = await self._capture_turn_visual(event_id)
        await self._send_observation(
            visual=visual,
            text=[
                {
                    "id": event_id,
                    "source": "player",
                    "text": clean,
                    "timestamp": timestamp,
                    "senderId": robot_id or "operator",
                    "senderName": sender[:32] or "Operator",
                    "channel": channel[:32],
                }
            ],
        )
        if channel == "body-control":
            await self.gateway.publish_transcript(
                {
                    "source": "environment_adapter",
                    "session_id": self.config.session_id,
                    "robot_id": robot_id,
                    "role": "user",
                    "text": clean,
                }
            )
        return entry or {"id": event_id, "text": clean, "role": "user", "timestamp": timestamp}

    def connection_status(self) -> dict[str, object]:
        websocket = self._websocket
        selected_id = self._selected_robot()[0]
        return {
            "connected": bool(self._bridge_ready and websocket is not None and not websocket.closed),
            "robotId": selected_id,
            "aiFenced": self.is_robot_fenced(selected_id),
            "fencedRobots": sorted(self._fenced_robot_ids),
            "behaviorEnabled": self.behavior_enabled,
            "lastAudioResult": dict(self._last_audio_result) if self._last_audio_result else None,
            "messages": list(self._text_stream),
        }

    async def behavior_settings(self, enabled: bool | None = None) -> dict[str, object]:
        result = await self._request_settings("behavior.settings", {} if enabled is None else {"enabled": enabled})
        if type(result.get("enabled")) is not bool:
            raise GatewayError("MetaHuman returned invalid behavior settings")
        prev_enabled = self.behavior_enabled
        self.behavior_enabled = bool(result["enabled"])
        if prev_enabled != self.behavior_enabled:
            await self._broadcast_gateway_bridge_status()
        return {key: result[key] for key in ("enabled", "username", "executions", "unresolvedActions") if key in result}

    def _disconnect_settings(self) -> None:
        for future in self._settings_requests.values():
            if not future.done():
                future.set_result({"error": "MetaHuman Environment Bridge disconnected"})
        self._settings_requests.clear()

    async def handler(self, websocket: Any) -> None:
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=5.0)
            hello = self._decode_message(raw)
        except Exception:
            await websocket.close(code=4002, reason="malformed environment handshake")
            return

        supplied = hello.get("token")
        if (
            hello.get("type") not in {"bridge.connect", "bridge.watch"}
            or hello.get("version") != ADAPTER_PROTOCOL_VERSION
            or not isinstance(supplied, str)
            or not hmac.compare_digest(self.config.token, supplied)
        ):
            await websocket.close(code=4001, reason="environment authentication failed")
            return

        if hello["type"] == "bridge.watch":
            self._availability_watchers.add(websocket)
            try:
                await websocket.send(json.dumps(self._availability()))
                await websocket.wait_closed()
            finally:
                self._availability_watchers.discard(websocket)
            return

        previous = self._websocket
        self._disconnect_settings()
        previous_camera_task = self._camera_delivery_task
        previous_microphone_level_task = self._microphone_level_task
        self._websocket = websocket
        self._bridge_ready = False
        self._announced_camera_ready = None
        self._camera_delivery_queue = asyncio.Queue(
            maxsize=CAMERA_DELIVERY_QUEUE_LENGTH
        )
        self._camera_delivery_task = asyncio.create_task(
            self._camera_delivery_worker(websocket)
        )
        self._microphone_level_task = None
        if previous_camera_task is not None:
            previous_camera_task.cancel()
            await asyncio.gather(previous_camera_task, return_exceptions=True)
        if previous_microphone_level_task is not None:
            previous_microphone_level_task.cancel()
            await asyncio.gather(
                previous_microphone_level_task,
                return_exceptions=True,
            )
        if previous is not None and previous is not websocket:
            self._release_bridge_external_speech(id(previous))
            await previous.close(code=4000, reason="new authenticated environment connection")

        initial_observation = self._observation()
        ready_sent = await self._send(
            {
                "type": "bridge.ready",
                "version": ADAPTER_PROTOCOL_VERSION,
                "sessionId": self.config.session_id,
                "observation": initial_observation,
            }
        )
        self._bridge_ready = ready_sent
        if ready_sent:
            self._record_announced_camera_ready(initial_observation)
            self._cancel_orphan_walk_timer()
            await self._broadcast_gateway_bridge_status()
        try:
            async with asyncio.TaskGroup() as tasks:
                recovery = tasks.create_task(self._restore_connection(websocket)) if ready_sent else None
                try:
                    await self._receive_messages(websocket)
                except ConnectionClosed:
                    pass
                finally:
                    if recovery is not None:
                        recovery.cancel()
        finally:
            self._release_bridge_external_speech(id(websocket))
            if self.depth_demand is not None:
                for consumer_id, robot_id in self._depth_consumers.pop(id(websocket), {}).items():
                    await self.depth_demand(robot_id, consumer_id, False)
            if self._websocket is websocket:
                self._bridge_ready = False
                self._announced_camera_ready = None
                self._disconnect_settings()
                self._websocket = None
                if self._camera_delivery_task is not None:
                    self._camera_delivery_task.cancel()
                    await asyncio.gather(
                        self._camera_delivery_task,
                        return_exceptions=True,
                    )
                self._camera_delivery_task = None
                self._camera_delivery_queue = None
                if self._microphone_level_task is not None:
                    self._microphone_level_task.cancel()
                    await asyncio.gather(
                        self._microphone_level_task,
                        return_exceptions=True,
                    )
                self._microphone_level_task = None
                try:
                    await asyncio.to_thread(self.receipts.acknowledge_synthetic_actions, "qual-")
                except Exception:
                    pass
                await self._broadcast_gateway_bridge_status()
                await self._schedule_orphan_continuous_locomotion_check()

    @staticmethod
    def _is_continuous_locomotion_payload(payload: Mapping[str, object]) -> bool:
        if str(payload.get("type") or "").strip().lower() != "move":
            return False
        return payload.get("continuous") is True or payload.get("locomotionGoal") is not None

    def _cancel_orphan_walk_timer(self) -> None:
        task = self._orphan_walk_task
        if task is not None:
            self._orphan_walk_task = None
            if not task.done():
                task.cancel()

    async def _schedule_orphan_continuous_locomotion_check(self) -> None:
        try:
            recoverable = await asyncio.to_thread(self.receipts.recoverable)
        except Exception:
            return
        has_active_continuous = any(
            row["state"] == "started"
            and self._is_continuous_locomotion_payload(json.loads(row["payload"]))
            for row in recoverable
        )
        if not has_active_continuous:
            return
        self._cancel_orphan_walk_timer()
        task = asyncio.create_task(self._enforce_orphan_continuous_locomotion_lease())
        self._orphan_walk_task = task
        task.add_done_callback(self._orphan_walk_finished)

    def _orphan_walk_finished(self, task: asyncio.Task[None]) -> None:
        if self._orphan_walk_task is task:
            self._orphan_walk_task = None
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                task.get_loop().call_exception_handler({
                    "message": "Orphaned continuous locomotion lease check failed",
                    "exception": error,
                    "task": task,
                })

    async def _enforce_orphan_continuous_locomotion_lease(self) -> None:
        try:
            timeout_s = max(0.0, float(self._continuous_orphan_timeout_s))
            deadline = self.clock() + timeout_s
            while True:
                remaining = deadline - self.clock()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(remaining, 0.05))
                if self._bridge_ready:
                    return
            if self._bridge_ready:
                return
            recoverable = await asyncio.to_thread(self.receipts.recoverable)
            for row in recoverable:
                if self._bridge_ready:
                    return
                if row["state"] != "started":
                    continue
                payload = json.loads(row["payload"])
                if not self._is_continuous_locomotion_payload(payload):
                    continue
                await self._cancel_action(
                    {
                        "actionId": row["id"],
                        "cancellationId": f"{row['id']}:bridge-orphan",
                        "bodyLease": payload.get("bodyLease"),
                        "reason": "Environment Bridge disconnected; stopping orphaned continuous locomotion",
                    }
                )
        except asyncio.CancelledError:
            return

    async def _restore_connection(self, websocket: Any) -> None:
        # Read ACKs concurrently with replay; recovery produces only missing
        # results after the pre-existing delivery snapshot has been sent.
        await self._replay_pending_feedback(websocket)
        if self._websocket is websocket and not websocket.closed:
            await self._recover_action_receipts()
        if self._websocket is websocket and not websocket.closed:
            await self._deliver_pending_boot_wake(websocket)

    async def _deliver_pending_boot_wake(self, websocket: Any) -> None:
        pending = self._pending_boot_wake
        if pending is None:
            return
        self._pending_boot_wake = None
        if self._websocket is not websocket or websocket.closed:
            return
        age = self.clock() - float(pending["queued_at"])
        if not math.isfinite(age) or age < 0 or age > float(self._pending_boot_wake_ttl_s):
            return
        robot_id, robot = self._selected_robot()
        if (
            robot is None
            or robot_id != pending.get("robot_id")
            or robot.get("epoch") != pending.get("epoch")
            or robot.get("connection_state") == "stale"
        ):
            return
        visual = deepcopy(pending.get("visual"))
        body_event = deepcopy(pending["body_event"])
        if age > PENDING_BOOT_WAKE_PHOTO_MAX_AGE_SECONDS and self._camera_ready():
            event_id = body_event.get("event_id")
            action_id = f"wake:{event_id}:attach-photo"
            visual_future = asyncio.get_running_loop().create_future()
            self._remember_action_visual(action_id, visual_future)
            try:
                capture = await self.handle_action({"id": action_id, "type": "captureImage"})
                if capture.get("type") == "completed" and visual_future.done():
                    refreshed = await self._complete_camera_visual(visual_future.result())
                    if refreshed is not None:
                        refreshed["metadata"].pop("actionId", None)
                        refreshed["metadata"].pop("correlationId", None)
                        refreshed["metadata"]["bodyEventId"] = event_id
                        visual = refreshed
                        startup = body_event.get("data", {}).get("startup")
                        if isinstance(startup, dict):
                            startup.update(capture=capture, imageAvailable=True)
            finally:
                self._pending_action_visuals.pop(action_id, None)
                if not visual_future.done():
                    visual_future.cancel()
            if self._websocket is not websocket or websocket.closed:
                return
            robot_id, robot = self._selected_robot()
            if (
                robot is None
                or robot_id != pending.get("robot_id")
                or robot.get("epoch") != pending.get("epoch")
                or robot.get("connection_state") == "stale"
            ):
                return
        await self._send_observation(
            visual=visual if isinstance(visual, dict) else None,
            body_event=body_event,
            metadata={"perceptionEvent": "body_event"},
        )

    async def _receive_messages(self, websocket: Any) -> None:
        async for raw in websocket:
            if isinstance(raw, bytes):
                try:
                    speech = parse_speech_audio_message(
                        raw,
                        expected_session_id=self.config.session_id,
                    )
                except ValueError:
                    await websocket.close(
                        code=1002,
                        reason="malformed environment speech frame",
                    )
                    return
                accepted = self._feedback(
                    speech.action_id,
                    "accepted",
                    "accepted",
                    command="speak",
                )
                try:
                    speech_payload: dict[str, object] = {
                        "id": speech.action_id,
                        "type": "speechAudio",
                        "sessionId": speech.session_id,
                        "speechId": speech.speech_id,
                        "durationMs": speech.duration_ms,
                        "pcm": base64.b64encode(speech.pcm).decode("ascii"),
                    }
                    if speech.text is not None:
                        speech_payload["text"] = speech.text
                    if speech.utterance_id is not None:
                        speech_payload["utteranceId"] = speech.utterance_id
                    if speech.execution_id is not None:
                        speech_payload["executionId"] = speech.execution_id
                    if speech.beat_index:
                        speech_payload["beatIndex"] = speech.beat_index
                    speech_payload["chunkIndex"] = speech.chunk_index
                    speech_payload["chunkCount"] = speech.chunk_count
                    accepted = await asyncio.to_thread(self.receipts.receive, speech_payload, accepted)
                except ActionConflictError as error:
                    await self._send({"type": "environment.protocol_error", "version": ADAPTER_PROTOCOL_VERSION,
                        "actionId": speech.action_id, "message": str(error)})
                    continue
                await self._send_feedback(accepted)
                continue
            message = self._decode_message(raw)
            if message.get("type") == "environment.visual.read":
                task = asyncio.create_task(self._read_camera_visual(message, websocket=websocket))
                self._action_tasks.add(task)
                task.add_done_callback(self._action_finished)
                continue
            if message.get("type") == "behavior.settings.result":
                request_id = message.get("requestId")
                future = self._settings_requests.get(request_id) if isinstance(request_id, str) else None
                if self._websocket is websocket and future is not None and not future.done():
                    future.set_result(message)
                continue
            if message.get("type") == "environment.feedback.ack":
                feedback_id = message.get("feedbackId")
                if isinstance(feedback_id, str):
                    await self._acknowledge_feedback(
                        feedback_id,
                        admitted=message.get("admitted") is True,
                    )
                continue
            if message.get("type") == "audio.utterance.result":
                self._last_audio_result = {
                    key: value
                    for key, value in message.items()
                    if key in {"utteranceId", "status", "message", "timestamp", "transcript"}
                }
                status_val = message.get("status")
                transcript_text = message.get("transcript")
                if status_val == "completed" and isinstance(transcript_text, str) and transcript_text.strip():
                    utt_id = message.get("utteranceId")
                    self.record_text_stream_message(
                        {
                            "id": f"voice:{utt_id}" if isinstance(utt_id, str) and utt_id else None,
                            "text": transcript_text,
                            "role": "user",
                            "source": "voice",
                            "timestamp": message.get("timestamp"),
                        }
                    )
                    await self.gateway.publish_transcript(
                        {
                            "source": "environment_adapter",
                            "session_id": self.config.session_id,
                            "robot_id": self._selected_robot()[0],
                            "role": "user",
                            "text": transcript_text.strip(),
                        }
                    )
                elif status_val in {"ignored", "failed"}:
                    notice = message.get("message")
                    notice_text = (
                        notice.strip()
                        if isinstance(notice, str) and notice.strip()
                        else ("No speech detected." if status_val == "ignored" else "Voice transcription failed.")
                    )
                    await self.gateway.publish_transcript(
                        {
                            "source": "environment_adapter",
                            "session_id": self.config.session_id,
                            "robot_id": self._selected_robot()[0],
                            "role": "system",
                            "text": notice_text,
                        }
                    )
                continue
            if message.get("type") == "environment.text_stream":
                payload_msg = message.get("message")
                if isinstance(payload_msg, Mapping):
                    sel_id = self._selected_robot()[0]
                    if self.is_robot_fenced(sel_id):
                        continue
                    recorded = self.record_text_stream_message(payload_msg)
                    if recorded and recorded.get("role") == "assistant" and isinstance(recorded.get("text"), str):
                        await self.gateway.publish_transcript(
                            {
                                "source": "environment_adapter",
                                "session_id": self.config.session_id,
                                "robot_id": sel_id,
                                "role": "assistant",
                                "text": recorded["text"],
                            }
                        )
                continue
            if message.get("type") == "environment.external_speech":
                self._handle_external_speech(message, websocket)
                continue
            if message.get("type") == "environment.observation.ack":
                if message.get("admitted") is True and isinstance(message.get("observationId"), str):
                    await asyncio.to_thread(self.receipts.acknowledge, message["observationId"])
                continue
            if message.get("type") == "environment.coarticulation.expect":
                if message.get("sessionId") == self.config.session_id:
                    raw_utt = message.get("utteranceId")
                    raw_exec = message.get("executionId")
                    raw_after = message.get("afterUtteranceId")
                    raw_beat = message.get("beatIndex")
                    raw_lease_ms = message.get("synthLeaseMs")
                    raw_robot = message.get("robotId")
                    sel_id, sel_robot = self._selected_robot()
                    target_robot = (
                        raw_robot.strip()
                        if isinstance(raw_robot, str) and raw_robot.strip()
                        else (sel_id or self.config.robot_id)
                    )
                    robot_epoch = (
                        sel_robot.get("epoch")
                        if isinstance(sel_robot, Mapping)
                        and sel_id == target_robot
                        and type(sel_robot.get("epoch")) is int
                        else None
                    )
                    synth_lease_s = (
                        float(raw_lease_ms) / 1000.0
                        if isinstance(raw_lease_ms, (int, float))
                        and not isinstance(raw_lease_ms, bool)
                        and math.isfinite(float(raw_lease_ms))
                        and float(raw_lease_ms) > 0
                        else None
                    )
                    if (
                        isinstance(target_robot, str)
                        and target_robot
                        and not self.is_robot_fenced(target_robot)
                        and isinstance(raw_utt, str)
                        and raw_utt.strip()
                    ):
                        self._coarticulator.notify_speech_pending(
                            target_robot,
                            robot_epoch,
                            utterance_id=raw_utt.strip(),
                            execution_id=raw_exec.strip() if isinstance(raw_exec, str) and raw_exec.strip() else None,
                            beat_index=raw_beat if type(raw_beat) is int and 0 <= raw_beat <= 1024 else 0,
                            after_utterance_id=raw_after.strip() if isinstance(raw_after, str) and raw_after.strip() else None,
                            synth_lease_s=synth_lease_s,
                        )
                continue
            if message.get("type") == "environment.coarticulation.cancel":
                if message.get("sessionId") == self.config.session_id:
                    raw_exec = message.get("executionId")
                    raw_utt = message.get("utteranceId")
                    raw_robot = message.get("robotId")
                    target_robot = (
                        raw_robot.strip()
                        if isinstance(raw_robot, str) and raw_robot.strip()
                        else (self._selected_robot()[0] or self.config.robot_id)
                    )
                    clean_robot = target_robot if isinstance(target_robot, str) and target_robot else None
                    clean_exec = raw_exec.strip() if isinstance(raw_exec, str) and raw_exec.strip() else None
                    clean_utt = raw_utt.strip() if isinstance(raw_utt, str) and raw_utt.strip() else None
                    if message.get("failOpen") is True:
                        self._coarticulator.release_speech_expectation(
                            clean_robot,
                            execution_id=clean_exec,
                            utterance_id=clean_utt,
                        )
                    else:
                        self._coarticulator.cancel_scope(
                            clean_robot,
                            execution_id=clean_exec,
                            utterance_id=clean_utt,
                        )
                continue
            if message.get("type") == "environment.cancel":
                task = asyncio.create_task(self._cancel_action(message))
                self._action_tasks.add(task)
                task.add_done_callback(self._action_finished)
                continue
            if message.get("type") == "environment.action.update":
                await self._schedule_walk_update(message, websocket)
                continue
            if message.get("type") != "environment.action":
                continue
            action = message.get("action")
            if not isinstance(action, dict):
                continue
            action_id = action.get("id")
            if isinstance(action_id, str) and action_id:
                accepted = self._feedback(
                    action_id,
                    "accepted",
                    "accepted",
                    command=str(action.get("type", "environment.action")),
                )
                try:
                    accepted = await asyncio.to_thread(self.receipts.receive, action, accepted)
                except ActionConflictError as error:
                    await self._send({"type": "environment.protocol_error", "version": ADAPTER_PROTOCOL_VERSION,
                        "actionId": action_id, "message": str(error)})
                    continue
                except GatewayError as error:
                    # Rejection is a delivery response, not a replacement for
                    # an existing action's immutable terminal receipt.
                    await self._send({"type": "environment.feedback", "version": ADAPTER_PROTOCOL_VERSION,
                        "sessionId": self.config.session_id, "feedback": self._feedback(action_id, "rejected", str(error))})
                    continue
                await self._send_feedback(accepted)

    def _handle_external_speech(self, message: Mapping[str, object], websocket: Any) -> None:
        if (
            type(message.get("version")) is not int
            or message.get("version") != ADAPTER_PROTOCOL_VERSION
            or message.get("sessionId") != self.config.session_id
            or type(message.get("active")) is not bool
        ):
            return
        if self._websocket is not websocket or getattr(websocket, "closed", False):
            return
        raw_owner = message.get("owner")
        raw_source = message.get("source")
        owner_token = (
            raw_owner.strip()
            if isinstance(raw_owner, str) and raw_owner.strip()
            else (
                raw_source.strip()
                if isinstance(raw_source, str) and raw_source.strip()
                else "browser-tts"
            )
        )[:80]
        raw_utterance_id = message.get("utteranceId")
        utterance_id = (
            raw_utterance_id.strip()
            if isinstance(raw_utterance_id, str) and raw_utterance_id.strip()
            else None
        )
        raw_execution_id = message.get("executionId")
        execution_id = (
            raw_execution_id.strip()
            if isinstance(raw_execution_id, str) and raw_execution_id.strip()
            else None
        )
        ws_id = id(websocket)
        scoped_owner = f"bridge:{ws_id}:{owner_token}"
        active = bool(message["active"])
        socket_leases = self._bridge_external_speech.get(ws_id)
        existing = socket_leases.pop(scoped_owner, None) if socket_leases is not None else None
        if existing is not None and existing[1] is not None and not existing[1].done():
            existing[1].cancel()
        if socket_leases is not None and not socket_leases:
            self._bridge_external_speech.pop(ws_id, None)

        if not active:
            if existing is not None:
                self.gateway.set_external_speech(existing[0], scoped_owner, False)
                self._coarticulator.notify_external_speech(
                    existing[0],
                    active=False,
                    utterance_id=utterance_id or existing[2],
                    execution_id=execution_id or existing[3],
                )
            elif isinstance(self._selected_robot()[0], str):
                self._coarticulator.notify_external_speech(
                    str(self._selected_robot()[0]),
                    active=False,
                    utterance_id=utterance_id,
                    execution_id=execution_id,
                )
            return

        selected_id, selected_robot = self._selected_robot()
        raw_robot_id = message.get("robotId")
        msg_robot_id = (
            raw_robot_id.strip()
            if isinstance(raw_robot_id, str) and raw_robot_id.strip()
            else None
        )
        robot_id = selected_id or msg_robot_id or self.config.robot_id
        if not isinstance(robot_id, str) or not robot_id or self.is_robot_fenced(robot_id):
            if existing is not None:
                self.gateway.set_external_speech(existing[0], scoped_owner, False)
                self._coarticulator.notify_external_speech(
                    existing[0],
                    active=False,
                    utterance_id=existing[2],
                    execution_id=existing[3],
                )
            return
        if existing is not None and existing[0] != robot_id:
            self.gateway.set_external_speech(existing[0], scoped_owner, False)
            self._coarticulator.notify_external_speech(
                existing[0],
                active=False,
                utterance_id=existing[2],
                execution_id=existing[3],
            )
        elif existing is not None and existing[2] and utterance_id and existing[2] != utterance_id:
            self._coarticulator.notify_external_speech(
                existing[0],
                active=False,
                utterance_id=existing[2],
                execution_id=existing[3],
            )

        raw_duration = message.get("durationMs")
        if (
            isinstance(raw_duration, (int, float))
            and not isinstance(raw_duration, bool)
            and math.isfinite(float(raw_duration))
            and float(raw_duration) > 0
        ):
            duration_ms = int(round(float(raw_duration)))
        else:
            duration_ms = 0

        self.gateway.set_external_speech(
            robot_id,
            scoped_owner,
            True,
            duration_ms=duration_ms,
        )
        robot_epoch = (
            selected_robot.get("epoch")
            if isinstance(selected_robot, Mapping) and type(selected_robot.get("epoch")) is int
            else None
        )
        self._coarticulator.notify_external_speech(
            robot_id,
            active=True,
            epoch=robot_epoch,
            utterance_id=utterance_id,
            execution_id=execution_id,
            duration_ms=duration_ms,
        )
        lease_s = max(0.0, float(self._external_speech_max_lease_s))
        expiry_task: asyncio.Task[None] | None = None
        if lease_s > 0.0:
            expiry_task = asyncio.create_task(
                self._expire_bridge_external_speech(ws_id, scoped_owner, robot_id, lease_s)
            )
        self._bridge_external_speech.setdefault(ws_id, {})[scoped_owner] = (
            robot_id,
            expiry_task,
            utterance_id,
            execution_id,
        )

    async def _expire_bridge_external_speech(
        self,
        websocket_id: int,
        scoped_owner: str,
        robot_id: str,
        lease_s: float,
    ) -> None:
        try:
            await asyncio.sleep(lease_s)
        except asyncio.CancelledError:
            return
        socket_leases = self._bridge_external_speech.get(websocket_id)
        if not socket_leases:
            return
        current = socket_leases.get(scoped_owner)
        if current is None or current[0] != robot_id or current[1] is not asyncio.current_task():
            return
        socket_leases.pop(scoped_owner, None)
        if not socket_leases:
            self._bridge_external_speech.pop(websocket_id, None)
        self.gateway.set_external_speech(robot_id, scoped_owner, False)
        self._coarticulator.notify_external_speech(
            robot_id,
            active=False,
            utterance_id=current[2],
            execution_id=current[3],
        )

    def _release_bridge_external_speech(self, websocket_id: int | None = None) -> None:
        target_ids = (
            [websocket_id]
            if websocket_id is not None
            else list(self._bridge_external_speech.keys())
        )
        for ws_id in target_ids:
            socket_leases = self._bridge_external_speech.pop(ws_id, None)
            if not socket_leases:
                continue
            for scoped_owner, (leased_robot_id, expiry_task, prev_utt, prev_exec) in list(socket_leases.items()):
                if expiry_task is not None and not expiry_task.done():
                    expiry_task.cancel()
                self.gateway.set_external_speech(leased_robot_id, scoped_owner, False)
                self._coarticulator.notify_external_speech(
                    leased_robot_id,
                    active=False,
                    utterance_id=prev_utt,
                    execution_id=prev_exec,
                )

    def _release_unselected_bridge_external_speech(self, active_robot_id: str | None) -> None:
        for ws_id, socket_leases in list(self._bridge_external_speech.items()):
            for scoped_owner, (leased_robot_id, expiry_task, prev_utt, prev_exec) in list(socket_leases.items()):
                if leased_robot_id != active_robot_id:
                    socket_leases.pop(scoped_owner, None)
                    if expiry_task is not None and not expiry_task.done():
                        expiry_task.cancel()
                    self.gateway.set_external_speech(leased_robot_id, scoped_owner, False)
                    self._coarticulator.notify_external_speech(
                        leased_robot_id,
                        active=False,
                        utterance_id=prev_utt,
                        execution_id=prev_exec,
                    )
            if not socket_leases:
                self._bridge_external_speech.pop(ws_id, None)

    async def _schedule_walk_update(self, request: dict[str, Any], websocket: Any) -> None:
        # Backpressure is explicit: one in-flight update, no update task queue.
        # A sender must await its result before supplying the next revision.
        if self._walk_update_task is not None and not self._walk_update_task.done():
            await self._send_walk_update_result(websocket, request, "rejected", "a walk update is already in flight")
            return
        task = asyncio.create_task(self._update_walk(request, websocket, self.clock()))
        self._walk_update_task = task
        self._action_tasks.add(task)
        task.add_done_callback(self._action_finished)

    def _walk_update_robot(self, request: Mapping[str, object]) -> Mapping[str, object]:
        robot_id, robot = self._selected_robot()
        if self.is_robot_fenced(robot_id) or self.is_robot_fenced(
            request.get("robotId") if isinstance(request.get("robotId"), str) else None
        ):
            raise GatewayError("robot_fenced_standalone_control")
        if (request.get("gatewayInstance") != self.gateway.instance_id
            or robot is None or robot_id != request.get("robotId") or robot.get("epoch") != request.get("epoch")):
            raise GatewayError("walk update belongs to an ended control session")
        if (robot.get("model") not in ("v1-8servo", "v2-12servo", "v3-12servo")
            or not {LOCOMOTION_FEATURE, COMMAND_DEADLINE_FEATURE}.issubset(robot.get("features", []))
            or robot.get("connection_state") != "online"
            or not isinstance(robot.get("capabilities"), Mapping) or robot["capabilities"].get("motion") is not True):
            raise GatewayError("body is not ready for active walk updates")
        return robot

    async def _update_walk(self, request: dict[str, Any], websocket: Any, received_at: float) -> None:
        sequence: int | None = None
        dispatched = False
        try:
            if request.get("version") != ADAPTER_PROTOCOL_VERSION or type(request.get("version")) is not int:
                raise GatewayError("walk update requires adapter protocol version 1")
            if request.get("sessionId") != self.config.session_id:
                raise GatewayError("walk update identifies a different environment session")
            action_id, revision, validity_ms = request.get("actionId"), request.get("revision"), request.get("validForMs")
            if not isinstance(action_id, str) or not 1 <= len(action_id) <= 256:
                raise GatewayError("walk update requires bounded action identity")
            if type(revision) is not int or not 1 <= revision <= MAX_SEQUENCE:
                raise GatewayError("walk update requires a positive revision")
            if type(validity_ms) is not int or not 1 <= validity_ms <= MAX_WALK_UPDATE_VALIDITY_MS:
                raise GatewayError("walk update validity must be between 1 and 2000 ms")
            if type(request.get("epoch")) is not int:
                raise GatewayError("walk update requires the robot epoch")
            controls = request.get("controls")
            if not isinstance(controls, dict) or set(controls) - {"forward", "turn", "lateral"} not in ({"speed"}, {"stride", "rate"}):
                raise GatewayError("walk update controls require speed OR stride and rate, optionally forward, turn and lateral")
            robot = self._walk_update_robot(request)
            row = await asyncio.to_thread(self.receipts.action, action_id)
            if row is None or row["state"] != "started" or row["wire"] is None:
                raise GatewayError("walk action is not active")
            payload, wire = json.loads(row["payload"]), json.loads(row["wire"])
            if payload.get("bodyLease") != request.get("bodyLease"):
                raise GatewayError("walk update identifies a different body owner")
            original_sequence = wire.get("sequence")
            active = robot.get("active_walk")
            if (wire.get("gatewayInstance") != self.gateway.instance_id or wire.get("robotId") != request["robotId"]
                or wire.get("epoch") != request["epoch"] or wire.get("kind") != "intent"
                or robot.get("body_command_sequence") != original_sequence
                or robot.get("active_walk_sequence") != original_sequence
                or not isinstance(active, Mapping) or active.get("steps") != 0):
                raise GatewayError("update does not identify this action's ongoing walk")
            if revision <= wire.get("walkUpdate", {}).get("revision", 0):
                raise GatewayError("walk update revision was already consumed")
            previous = wire.get("walkUpdate", {})
            if previous.get("dispatched") is True:
                try:
                    await self.gateway.wait_terminal(previous["sequence"], robot_id=request["robotId"],
                        epoch=request["epoch"], timeout=0)
                except (GatewayError, TimeoutError) as error:
                    raise GatewayError("previous walk update has no terminal acknowledgement") from error
            params = {"dir": active["dir"], "steps": 0, "update": original_sequence,
                "gait": active.get("gait", "walk"), **controls}
            validate_walk_controls(params)
            context = {key: wire[key] for key in ("gatewayInstance", "robotId", "epoch", "sequence", "kind")}

            def before_send() -> None:
                nonlocal dispatched
                age_ms = (self.clock() - received_at) * 1000
                if not math.isfinite(age_ms) or not 0 <= age_ms <= validity_ms:
                    raise ActionExpiredError("walk update expired before dispatch")
                if self._websocket is not websocket or websocket.closed:
                    raise GatewayError("walk update bridge session ended before dispatch")
                current = self._walk_update_robot(request)
                if current.get("active_walk_sequence") != original_sequence or current.get("body_command_sequence") != original_sequence:
                    raise GatewayError("walk action ended before update dispatch")
                dispatched = True

            def guard(assigned: int):
                nonlocal sequence
                sequence = assigned
                return self.receipts.walk_update_dispatch(action_id, request.get("bodyLease"), context,
                    revision, assigned, before_send)

            dispatch_timeout_s = max(WALK_UPDATE_ACK_TIMEOUT_SECONDS, validity_ms / 1000.0)
            await asyncio.wait_for(
                self.gateway.queue_intent("walk", params, robot_id=request["robotId"],
                    received_at=received_at, on_sequence=guard, valid_for_ms=validity_ms),
                timeout=dispatch_timeout_s,
            )
            terminal = await self.gateway.wait_terminal(sequence, robot_id=request["robotId"],
                epoch=request["epoch"], timeout=WALK_UPDATE_ACK_TIMEOUT_SECONDS)
            status = "acknowledged" if terminal.get("t") == "ack" else "rejected"
            message = str(terminal.get("code", terminal.get("t")))
        except (GatewayError, ProtocolValidationError, TimeoutError, ConnectionClosed, OSError) as error:
            status = "outcome_unknown" if dispatched else "rejected"
            message = str(error) or (
                "walk update acknowledgement timed out" if dispatched else "walk update expired before dispatch"
            )
        await self._send_walk_update_result(websocket, request, status, message, sequence=sequence)

    async def _send_walk_update_result(self, websocket: Any, request: Mapping[str, object],
        status: str, message: str, *, sequence: int | None = None) -> None:
        if self._websocket is not websocket or websocket.closed:
            return
        # This is a control update receipt, not the parent action's completion.
        # It is never admitted as cognitive work or replayed after reconnection.
        result = {"type": "environment.action.update.result", "version": ADAPTER_PROTOCOL_VERSION,
            "sessionId": self.config.session_id,
            "actionId": request["actionId"] if isinstance(request.get("actionId"), str) and len(request["actionId"]) <= 256 else None,
            "revision": request["revision"] if type(request.get("revision")) is int and 1 <= request["revision"] <= MAX_SEQUENCE else None,
            "status": status, "message": message,
            "sequence": sequence, "timestamp": self.utcnow().isoformat()}
        await self._send_payload(websocket, json.dumps(result, separators=(",", ":")))

    async def _process_speech_audio(self, speech: SpeechAudioMessage) -> None:
        robot_id, robot = self._selected_robot()
        if self.is_robot_fenced(robot_id):
            if isinstance(robot_id, str) and speech.utterance_id:
                self._coarticulator.notify_speech_chunk_end(
                    robot_id,
                    None,
                    utterance_id=speech.utterance_id,
                    execution_id=speech.execution_id,
                    chunk_index=speech.chunk_index,
                    chunk_count=speech.chunk_count,
                    cancelled=True,
                )
            feedback = self._feedback(
                speech.action_id,
                "rejected",
                "robot_fenced_standalone_control",
                command="speak",
                robot_id=robot_id,
            )
            feedback = await self._send_feedback(feedback)
            await self._send_observation(feedback=[feedback])
            return
        if isinstance(speech.text, str) and speech.text.strip():
            await self.gateway.publish_transcript(
                {
                    "source": "environment_adapter",
                    "session_id": self.config.session_id,
                    "robot_id": robot_id,
                    "role": "assistant",
                    "text": speech.text.strip(),
                }
            )
        if self._speech_target == 'computer':
            await self._process_computer_speech(speech)
            return
        if robot is None:
            if isinstance(robot_id, str) and speech.utterance_id:
                self._coarticulator.notify_speech_chunk_end(
                    robot_id,
                    None,
                    utterance_id=speech.utterance_id,
                    execution_id=speech.execution_id,
                    chunk_index=speech.chunk_index,
                    chunk_count=speech.chunk_count,
                    cancelled=True,
                )
            feedback = self._feedback(
                speech.action_id,
                "rejected",
                "requested robot is not connected",
                command="speak",
            )
        else:
            onset_notified = False
            epoch = robot["epoch"]

            async def _frames_with_onset():
                nonlocal onset_notified
                async for pcm_frame in paced_speaker_frames(speech.pcm):
                    if not onset_notified and isinstance(robot_id, str):
                        onset_notified = True
                        self._coarticulator.notify_speech_onset(
                            robot_id,
                            epoch if type(epoch) is int else None,
                            utterance_id=speech.utterance_id,
                            execution_id=speech.execution_id,
                            beat_index=speech.beat_index,
                            chunk_index=speech.chunk_index,
                            chunk_count=speech.chunk_count,
                            duration_ms=speech.duration_ms,
                        )
                    yield pcm_frame

            status = "rejected"
            try:
                sequence = await self.gateway.tts_speak(
                    _frames_with_onset(),
                    robot_id=robot_id,
                    received_at=self.clock(),
                    on_sequence=lambda assigned: self.receipts.dispatch(speech.action_id,
                        {"robotId": robot_id, "epoch": epoch, "sequence": assigned,
                         "gatewayInstance": self.gateway.instance_id, "kind": "speech"}),
                )
                terminal = await self.gateway.wait_terminal(
                    sequence,
                    robot_id=robot_id,
                    epoch=epoch,
                    timeout=max(5.0, speech.duration_ms / 1_000 + 5.0),
                )
                terminal_type = str(terminal.get("t"))
                status = {
                    "done": "completed",
                    "cancelled": "cancelled",
                }.get(terminal_type, "rejected")
                feedback = self._feedback(
                    speech.action_id,
                    status,
                    "speech_played" if status == "completed"
                    else str(terminal.get("code", terminal_type)),
                    command="speak",
                    sequence=sequence,
                    robot_id=robot_id,
                    epoch=epoch,
                )
            except asyncio.CancelledError:
                status = "cancelled"
                feedback = self._feedback(speech.action_id, "cancelled", "speech delivery interrupted", command="speak")
            except (GatewayError, TimeoutError, ConnectionClosed, OSError) as error:
                status = "outcome_unknown"
                feedback = self._feedback(
                    speech.action_id,
                    "outcome_unknown",
                    str(error),
                    command="speak",
                    robot_id=robot_id,
                )
            finally:
                if isinstance(robot_id, str) and (onset_notified or speech.utterance_id):
                    self._coarticulator.notify_speech_chunk_end(
                        robot_id,
                        epoch if type(epoch) is int else None,
                        utterance_id=speech.utterance_id,
                        execution_id=speech.execution_id,
                        chunk_index=speech.chunk_index,
                        chunk_count=speech.chunk_count,
                        cancelled=(status != "completed"),
                    )
        feedback = await self._send_feedback(feedback)
        await self._send_observation(feedback=[feedback])

    async def _process_computer_speech(self, speech: SpeechAudioMessage) -> None:
        previous = list(self._computer_speech.values())
        self._computer_speech[speech.action_id] = asyncio.current_task()
        sel_id, sel_robot = self._selected_robot()
        robot_id = sel_id or self.config.robot_id
        if self.is_robot_fenced(robot_id):
            self._computer_speech.pop(speech.action_id, None)
            if robot_id and speech.utterance_id:
                self._coarticulator.notify_speech_chunk_end(
                    robot_id,
                    None,
                    utterance_id=speech.utterance_id,
                    execution_id=speech.execution_id,
                    chunk_index=speech.chunk_index,
                    chunk_count=speech.chunk_count,
                    cancelled=True,
                )
            feedback = self._feedback(
                speech.action_id,
                "rejected",
                "robot_fenced_standalone_control",
                command="speak",
                robot_id=robot_id,
            )
            feedback["data"]["playbackTarget"] = "computer"
            feedback = await self._send_feedback(feedback)
            await self._send_observation(feedback=[feedback])
            return
        robot_epoch = (
            sel_robot.get("epoch")
            if isinstance(sel_robot, Mapping) and type(sel_robot.get("epoch")) is int
            else None
        )
        owner = uuid4().hex
        onset_notified = False
        status = "rejected"
        if robot_id:
            self.gateway.set_external_speech(robot_id, owner, True, duration_ms=(len(speech.pcm) + 31) // 32)
        try:
            try:
                for task in previous:
                    task.cancel()
                if previous:
                    await asyncio.gather(*previous, return_exceptions=True)
                async with self.receipts.dispatch(speech.action_id,
                        {'kind': 'computer-speech', 'gatewayInstance': self.gateway.instance_id}):
                    # Playback starts only after this action's dispatch is recorded.
                    pass
                try:
                    if robot_id:
                        pcm_duration_ms = (
                            speech.duration_ms
                            if speech.duration_ms > 0
                            else (len(speech.pcm) + 31) // 32
                        )
                        self.gateway.set_external_speech(
                            robot_id, owner, True, duration_ms=pcm_duration_ms
                        )
                        onset_notified = True
                        self._coarticulator.notify_speech_onset(
                            robot_id,
                            robot_epoch,
                            utterance_id=speech.utterance_id,
                            execution_id=speech.execution_id,
                            beat_index=speech.beat_index,
                            chunk_index=speech.chunk_index,
                            chunk_count=speech.chunk_count,
                            duration_ms=pcm_duration_ms,
                        )
                    if self._computer_device:
                        await play_computer_speech(speech.pcm, device=self._computer_device)
                    else:
                        await play_computer_speech(speech.pcm)
                finally:
                    if robot_id:
                        self.gateway.set_external_speech(robot_id, owner, False)
                status = 'completed'
                feedback = self._feedback(speech.action_id, 'completed', 'speech_played', command='speak')
            except asyncio.CancelledError:
                status = 'cancelled'
                feedback = self._feedback(speech.action_id, 'cancelled', 'computer speech cancelled', command='speak')
            except (OSError, GatewayError) as error:
                status = 'rejected'
                feedback = self._feedback(speech.action_id, 'rejected', str(error), command='speak')
            finally:
                if robot_id and (onset_notified or speech.utterance_id):
                    self._coarticulator.notify_speech_chunk_end(
                        robot_id,
                        robot_epoch,
                        utterance_id=speech.utterance_id,
                        execution_id=speech.execution_id,
                        chunk_index=speech.chunk_index,
                        chunk_count=speech.chunk_count,
                        cancelled=(status != 'completed'),
                    )
            feedback['data']['playbackTarget'] = 'computer'
            feedback = await self._send_feedback(feedback)
            await self._send_observation(feedback=[feedback])
        finally:
            if robot_id:
                self.gateway.set_external_speech(robot_id, owner, False)
            self._computer_speech.pop(speech.action_id, None)

    async def _process_environment_action(self, action: dict[str, Any], *, resume: dict[str, Any] | None = None) -> None:
        action_id = action.get("id")
        visual_future: asyncio.Future[dict[str, object] | None] | None = None
        translated = translate_environment_action(action, model=(self._selected_robot()[1] or {}).get("model"))
        if (
            isinstance(action_id, str)
            and translated is not None
            and translated.kind in {"intent", "snapshot"}
            and translated.name != "face"
        ):
            visual_future = asyncio.get_running_loop().create_future()
            self._remember_action_visual(action_id, visual_future)
        recovered_context_key: tuple[str, int, int] | None = None
        recovered_snapshot = False
        try:
            if resume is not None:
                wire = json.loads(resume["wire"])
                context = self._snapshot_context(action)
                if (wire.get("gatewayInstance") == self.gateway.instance_id and context is not None
                    and isinstance(wire.get("robotId"), str) and type(wire.get("epoch")) is int
                    and type(wire.get("sequence")) is int):
                    recovered_context_key = (wire["robotId"], wire["epoch"], wire["sequence"])
                    self._robot_action_contexts[recovered_context_key] = context
                    if wire.get("kind") == "snapshot":
                        await self._snapshot_lock.acquire()
                        recovered_snapshot = self._snapshot_in_flight = True
                        self._pending_snapshot_context = context
                        self._pending_snapshot_key = None
                feedback = await self._resume_action_receipt(resume)
            else:
                feedback = await self.handle_action(action)
            row = await asyncio.to_thread(self.receipts.action, action_id) if isinstance(action_id, str) else None
            if row is not None and row["state"] == "terminal" and row["result"]:
                feedback = json.loads(row["result"])
            elif row is not None and feedback["type"] == "outcome_unknown":
                feedback = self._ended_action_session(row) or feedback
            if (resume is not None and row is not None and row["result"]
                and row["observation_recorded"] and json.loads(row["result"])["id"] == feedback["id"]):
                return
            visual: dict[str, object] | None = None
            if visual_future is not None and feedback.get("type") == "completed" and visual_future.done():
                visual = await self._complete_camera_visual(visual_future.result())
            feedback = await self._send_feedback(feedback)
            if visual is not None:
                await self._send_observation(
                    visual=visual,
                    metadata=self._snapshot_context(action),
                    feedback=[feedback],
                )
                self._camera_observation_count += 1
            else:
                await self._send_observation(feedback=[feedback])
        finally:
            if recovered_snapshot:
                self._pending_snapshot_context = self._pending_snapshot_key = None
                self._snapshot_in_flight = False
                self._snapshot_lock.release()
            if recovered_context_key is not None:
                self._robot_action_contexts.pop(recovered_context_key, None)
            if isinstance(action_id, str):
                pending = self._pending_action_visuals.pop(action_id, None)
                if pending is not None and not pending.done():
                    pending.cancel()

    async def handle_action(
        self,
        action: dict[str, Any],
        *,
        received_at: float | None = None,
    ) -> dict[str, object]:
        action_id = str(action["id"]) if action.get("id") else None
        sel_robot_id, sel_robot = self._selected_robot()
        explicit_robot_id = (
            action.get("robotId").strip()
            if isinstance(action.get("robotId"), str) and action.get("robotId").strip()
            else None
        )
        fenced_check_id = explicit_robot_id or sel_robot_id
        translated = translate_environment_action(action, model=(sel_robot or {}).get("model"))
        if self.is_robot_fenced(fenced_check_id):
            cmd_label = (
                (translated.name or translated.kind)
                if translated is not None
                else str(action.get("type") or "environment.action")
            )
            return self._feedback(
                action_id,
                "rejected",
                "robot_fenced_standalone_control",
                command=cmd_label,
                robot_id=fenced_check_id,
            )
        if translated is None:
            return self._feedback(
                action_id,
                "rejected",
                f"unsupported_action:{action.get('type')}",
            )
        if is_locomotion_translation(translated) and str(action.get("type") or "").strip().lower() == "move":
            goal = action.get("locomotionGoal")
            if not valid_locomotion_goal(goal):
                return self._feedback(action_id, "rejected", "locomotion_goal_required")
            if ("units" in action or "amount" in action or action.get("durationMs", 0) != 0
                or action.get("continuous", True) is not True):
                return self._feedback(action_id, "rejected", "locomotion_goal_conflicts_with_finite_controls")
            # Goal completion belongs to the existing task owner, which sends Finish.
            # Manual translation keeps its finite-cycle semantics.
            translated = translate_environment_action({**action, "continuous": True}, model=(self._selected_robot()[1] or {}).get("model"))
        if translated.kind == "text":
            self.record_text_stream_message(
                {
                    "id": f"action:{action_id}" if action_id else None,
                    "text": translated.params.get("text"),
                    "role": "assistant",
                    "source": "environment-bridge",
                }
            )
            await self.gateway.publish_transcript(
                {
                    "source": "environment_adapter",
                    "session_id": self.config.session_id,
                    **translated.params,
                }
            )
            return self._feedback(action_id, "completed", "text_received", command="sendText")

        robot_id, robot = self._selected_robot()
        if robot is None:
            return self._feedback(
                action_id,
                "rejected",
                "requested robot is not connected",
                command=translated.name or translated.kind,
            )
        if translated.kind == "snapshot" and not self._camera_ready():
            return self._feedback(
                action_id,
                "rejected",
                "camera is not ready",
                command=translated.name,
            )
        robot_epoch = robot.get("epoch")

        accepted_at = self.clock() if received_at is None else received_at
        snapshot_lock_acquired = False
        snapshot_context = self._snapshot_context(action)
        sequence: int | None = None
        action_context_key: tuple[str, int, int] | None = None
        recorded_sequence: int | None = None
        receipt = await asyncio.to_thread(self.receipts.action, action_id) if isinstance(action_id, str) else None
        def check_interpretation_owner():
            metadata = action.get("metadata")
            fence = metadata.get("interpretationBody") if isinstance(metadata, Mapping) else None
            if fence is None or translated.kind in {"snapshot", "speech"} or translated.name == "face":
                return
            current = self.gateway.status().get("robots", {}).get(robot_id, {})
            expected = [self.config.session_id, self.gateway.instance_id, robot_id,
                current.get("epoch"), current.get("body_command_sequence")]
            if fence != expected:
                raise GatewayError("instruction interpretation belongs to an ended body owner or session")

        def remember_sequence(assigned_sequence: int):
            nonlocal action_context_key, recorded_sequence
            if recorded_sequence == assigned_sequence:
                return
            recorded_sequence = assigned_sequence
            if (
                snapshot_context is None
                or not isinstance(robot_id, str)
                or type(robot_epoch) is not int
            ):
                pass
            else:
                action_context_key = (robot_id, robot_epoch, assigned_sequence)
                self._robot_action_contexts[action_context_key] = snapshot_context
            if receipt is not None:
                return self.receipts.dispatch(action_id, {"sequence": assigned_sequence, "robotId": robot_id,
                    "epoch": robot_epoch, "kind": translated.kind, "gatewayInstance": self.gateway.instance_id},
                    check_interpretation_owner, body_command=(translated.kind == "stop"
                        or translated.kind == "intent" and translated.name not in {"face", "say"}))

        coart_spec = parse_action_coarticulation(action)
        coart_handle: CoarticulatedActionHandle | None = None
        if (
            coart_spec is not None
            and isinstance(robot_id, str)
            and (
                translated.kind == "request_motion"
                or (translated.kind == "intent" and translated.name != "say")
            )
        ):
            coart_handle = self._coarticulator.register_action(
                action_id=action_id or f"anon-coart-{uuid4().hex}",
                robot_id=robot_id,
                epoch=robot_epoch if type(robot_epoch) is int else None,
                kind=translated.kind,
                name=translated.name,
                spec=coart_spec,
            )

        def _attach_coarticulation_data(fb: dict[str, object]) -> dict[str, object]:
            if coart_handle is not None and isinstance(fb.get("data"), dict):
                fb["data"]["coarticulation"] = {
                    "utteranceId": coart_handle.spec.utterance_id,
                    "beatIndex": coart_handle.spec.beat_index,
                    "trigger": coart_handle.trigger,
                    **(
                        {"releasedAtMs": round(coart_handle.released_at * 1000)}
                        if coart_handle.released_at is not None
                        else {}
                    ),
                }
            return fb

        if translated.kind == "request_motion" or (
            translated.kind == "intent" and translated.name not in {"face", "say"}
        ):
            self._spatial_curiosity.record_motion(
                robot_id,
                robot_epoch if type(robot_epoch) is int else None,
                self.clock(),
            )
        if translated.kind == "request_motion":
            motion_succeeded = False
            try:
                def remember_job(job_id):
                    return self.receipts.dispatch(action_id, {"jobId": job_id, "robotId": robot_id,
                        "epoch": robot_epoch, "kind": "freestyle", "gatewayInstance": self.gateway.instance_id},
                        check_interpretation_owner)
                motion_opts: dict[str, object] = {
                    "robot_id": robot_id,
                    "job_id": action_id,
                    "on_job": remember_job if receipt is not None else None,
                }
                if translated.params.get("intent") is not None:
                    motion_opts["intent"] = translated.params["intent"]
                if translated.params.get("dsl") is not None:
                    motion_opts["dsl"] = translated.params["dsl"]
                if coart_handle is not None:
                    async def _before_motion_execute(_job: dict[str, object]) -> None:
                        await self._coarticulator.await_actuation_gate(coart_handle)
                        cur_id, cur_robot = self._selected_robot()
                        if cur_robot is None or cur_id != robot_id or cur_robot.get("epoch") != robot_epoch:
                            raise GatewayError("coarticulated motion belongs to an ended robot session")
                        check_interpretation_owner()

                    async def _on_face_lease(face_tok: str, last_expr: str | None) -> bool:
                        return await self._coarticulator.adopt_freestyle_face_lease(
                            coart_handle,
                            face_tok,
                            last_expr,
                        )

                    motion_opts["before_execute"] = _before_motion_execute
                    motion_opts["defer_takeover"] = True
                    motion_opts["sustain_face"] = coart_handle.spec.sustain_face
                    motion_opts["suppress_default_face"] = coart_handle.spec.has_explicit_face
                    motion_opts["face_timeout_ms"] = self._coarticulator.face_hardware_ceiling_ms
                    if coart_handle.spec.sustain_face:
                        motion_opts["face_token"] = coart_handle.envelope.face_token
                        motion_opts["on_face_lease"] = _on_face_lease
                submission = await self.gateway.request_motion(
                    str(translated.params["description"]),
                    **motion_opts,
                )
                result = await self._await_motion_with_stall_abort(
                    action_id,
                    robot_id,
                    robot_epoch if type(robot_epoch) is int else None,
                    self.gateway.freestyle_result(submission["jobId"]),
                    job_id=str(submission["jobId"]),
                )
                fb = _attach_coarticulation_data(self._motion_result(action_id, result))
                motion_succeeded = fb.get("type") == "completed"
                return fb
            except asyncio.CancelledError:
                if coart_handle is not None:
                    self._coarticulator.complete_action(coart_handle, succeeded=False)
                raise
            except (GatewayError, ConnectionClosed, OSError, KeyError, ValueError) as error:
                row = await asyncio.to_thread(self.receipts.action, action_id) if receipt is not None else None
                return _attach_coarticulation_data(
                    self._feedback(action_id, "outcome_unknown" if row and row["wire"] else "rejected",
                        str(error), command="requestMotion", robot_id=robot_id, epoch=robot_epoch)
                )
            finally:
                if coart_handle is not None:
                    self._coarticulator.complete_action(coart_handle, succeeded=motion_succeeded)
                if action_context_key is not None:
                    self._robot_action_contexts.pop(action_context_key, None)

        if translated.kind == "stop":
            if isinstance(robot_id, str):
                self._coarticulator.cancel_scope(robot_id)
            for playback in tuple(self._computer_speech.values()):
                if not playback.done():
                    playback.cancel()
            await self._send_telemetry(
                "movement.stop",
                {
                    "actionId": action_id,
                    "status": "requested",
                    **({"detach": True} if translated.params.get("detach") is True else {}),
                },
            )
        intent_succeeded = False
        try:
            if coart_handle is not None and translated.kind == "intent" and translated.name != "say":
                try:
                    _, released_at, face_token = await self._coarticulator.await_actuation_gate(coart_handle)
                except asyncio.CancelledError:
                    return _attach_coarticulation_data(
                        self._feedback(
                            action_id,
                            "cancelled",
                            "coarticulated action cancelled before actuation gate",
                            command=translated.name or "intent",
                            robot_id=robot_id,
                            epoch=robot_epoch,
                        )
                    )
                cur_id, cur_robot = self._selected_robot()
                if cur_robot is None or cur_id != robot_id or cur_robot.get("epoch") != robot_epoch:
                    raise GatewayError("coarticulated action belongs to an ended robot session")
                if isinstance(action_id, str):
                    latest_row = await asyncio.to_thread(self.receipts.action, action_id)
                    if latest_row is not None and latest_row["state"] == "terminal":
                        return _attach_coarticulation_data(json.loads(latest_row["result"]))
                accepted_at = released_at
                if (
                    translated.name == "face"
                    and coart_handle.spec.sustain_face
                    and translated.params.get("release") is not True
                    and "face_feedback_v1" in (cur_robot.get("features") or ())
                ):
                    face_params = {
                        **translated.params,
                        "background": False,
                        "token": face_token,
                        "timeout_ms": self._coarticulator.face_hardware_ceiling_ms,
                    }
                    translated = BridgeAction("intent", "face", face_params)
                    self._coarticulator.record_face_submission(
                        coart_handle,
                        expression=str(face_params.get("expr") or ""),
                        face_token=face_token,
                    )
            if translated.kind == "snapshot":
                await self._snapshot_lock.acquire()
                snapshot_lock_acquired = True
                self._snapshot_in_flight = True
                self._pending_snapshot_context = snapshot_context
                self._pending_snapshot_key = None
            sequence = await self._dispatch(
                translated,
                accepted_at,
                robot_id=robot_id,
                on_sequence=remember_sequence,
            )
            if action_context_key is None:
                remember_sequence(sequence)
            wait_coro = self.gateway.wait_terminal(
                sequence,
                robot_id=robot_id,
                epoch=robot_epoch,
                timeout=None,
            )
            if translated.kind == "intent" and translated.name not in {"face", "say"}:
                terminal = await self._await_motion_with_stall_abort(
                    action_id,
                    robot_id,
                    robot_epoch if type(robot_epoch) is int else None,
                    wait_coro,
                    sequence=sequence,
                )
            else:
                terminal = await wait_coro
            assert sequence is not None
            final_fb = _attach_coarticulation_data(
                self._terminal_feedback(action_id, terminal, command=translated.name or translated.kind,
                    sequence=sequence, robot_id=robot_id, epoch=robot_epoch)
            )
            intent_succeeded = final_fb.get("type") == "completed"
        except (GatewayError, TimeoutError, ConnectionClosed, OSError) as exc:
            receipt = await asyncio.to_thread(self.receipts.action, action_id) if isinstance(action_id, str) else None
            status = "outcome_unknown" if receipt is not None and receipt["wire"] is not None else "rejected"
            return _attach_coarticulation_data(
                self._feedback(action_id, status, str(exc) or type(exc).__name__, command=translated.name,
                    robot_id=robot_id, epoch=robot_epoch, sequence=sequence)
            )
        finally:
            if coart_handle is not None and translated.kind == "intent" and translated.name != "say":
                self._coarticulator.complete_action(coart_handle, succeeded=intent_succeeded)
            if snapshot_lock_acquired:
                if self._pending_snapshot_context is snapshot_context:
                    self._pending_snapshot_context = None
                self._pending_snapshot_key = None
                self._snapshot_in_flight = False
                self._snapshot_lock.release()
            if action_context_key is not None:
                self._robot_action_contexts.pop(action_context_key, None)

        if coart_handle is not None and not intent_succeeded and coart_handle.envelope.face_submitted:
            self._coarticulator.cancel_scope(
                robot_id=coart_handle.robot_id,
                utterance_id=coart_handle.spec.utterance_id,
            )
        return final_fb

    async def _await_motion_with_stall_abort(
        self,
        action_id: str | None,
        robot_id: str | None,
        epoch: int | None,
        coro: Coroutine[Any, Any, dict[str, object]],
        *,
        sequence: int | None = None,
        job_id: str | None = None,
    ) -> dict[str, object]:
        key = action_id or f"anon:{uuid4().hex}"
        loop = asyncio.get_running_loop()
        abort_future: asyncio.Future[dict[str, object]] = loop.create_future()
        self._motion_stall_aborts[key] = (robot_id, epoch, sequence, job_id, abort_future)
        main_task = asyncio.ensure_future(coro)
        try:
            done, _ = await asyncio.wait(
                {main_task, abort_future},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if main_task in done:
                return main_task.result()
            stall_info = abort_future.result()
            main_task.cancel()
            await asyncio.gather(main_task, return_exceptions=True)
            if job_id is not None:
                if getattr(self.gateway, "freestyle_cancel", None) is not None:
                    try:
                        await self.gateway.freestyle_cancel(job_id)
                    except Exception:
                        pass
                return {
                    "id": job_id,
                    "robot_id": robot_id,
                    "epoch": epoch,
                    "state": "error",
                    "error": str(stall_info["error"]),
                    "error_evidence": dict(stall_info["data"]),
                    "receipts": [],
                }
            return {
                "t": "cancelled",
                "seq": sequence,
                "code": "servo_stall",
                "outputs_released": True,
                "execution_error": str(stall_info["error"]),
            }
        finally:
            self._motion_stall_aborts.pop(key, None)
            if not main_task.done():
                main_task.cancel()
                await asyncio.gather(main_task, return_exceptions=True)

    def _abort_released_stall_waiters(self, event: Mapping[str, object]) -> None:
        data = event.get("data") if isinstance(event.get("data"), Mapping) else {}
        if data.get("kind") != "servo_stall" or data.get("outputs_released") is not True:
            return
        ev_robot = event.get("robot_id")
        ev_epoch = event.get("epoch")
        ev_seq = data.get("command_sequence")
        conn = getattr(self.gateway, "_connections", {}).get(ev_robot) if isinstance(ev_robot, str) else None
        if conn is not None and hasattr(conn, "_abort_pending_motion_on_stall"):
            conn._abort_pending_motion_on_stall(event)
        joints = [
            str(item.get("name") or item.get("id"))
            for item in (data.get("joints") or [])
            if isinstance(item, Mapping)
        ]
        detail = f" ({', '.join(joints)})" if joints else ""
        error_msg = f"servo_stall: body released servo outputs{detail}"
        aborted_waiter = False
        aborted_freestyle = False
        for r_id, ep, seq, _job_id, fut in tuple(self._motion_stall_aborts.values()):
            if fut.done():
                continue
            if r_id is not None and ev_robot is not None and r_id != ev_robot:
                continue
            if ep is not None and type(ev_epoch) is int and ep != ev_epoch:
                continue
            if seq is not None and type(ev_seq) is int and ev_seq > 0 and seq != ev_seq:
                continue
            aborted_waiter = True
            if _job_id:
                aborted_freestyle = True
            fut.set_result({"error": error_msg, "data": dict(data)})
        if aborted_waiter and isinstance(data, dict):
            data["motion_stopped"] = True
            stopped = [str(item) for item in (data.get("stopped_commands") or []) if item]
            label = "requestMotion" if aborted_freestyle else ("move" if not stopped else "")
            if label and label not in stopped:
                stopped.append(label)
            if stopped:
                data["stopped_commands"] = stopped

    def _motion_result(self, action_id, result):
        status = {"completed": "completed", "superseded": "cancelled", "error": "failed"}[result["state"]]
        released_stall = (
            isinstance(result.get("error_evidence"), Mapping)
            and result["error_evidence"].get("outputs_released") is True
        )
        if (
            status == "failed"
            and not released_stall
            and type(result.get("last_sequence")) is int
            and not any(receipt.get("seq") == result["last_sequence"] for receipt in result.get("receipts", []))
        ):
            status = "outcome_unknown"
        feedback = self._feedback(action_id, status, result.get("error") or result["state"],
            command="requestMotion", robot_id=result["robot_id"], epoch=result["epoch"])
        if type(result.get("last_sequence")) is int:
            feedback["data"]["interpretationBody"] = [self.config.session_id, self.gateway.instance_id,
                result["robot_id"], result["epoch"], result["last_sequence"]]
        feedback["data"].update(motionSystem="freestyle", jobId=result["id"],
            actionResults=result.get("receipts", []), observation=result.get("observation"))
        if status == "outcome_unknown":
            feedback["data"]["executionEnded"] = True
        return feedback

    async def _dispatch(
        self,
        action: BridgeAction,
        received_at: float,
        *,
        robot_id: str | None = None,
        on_sequence: Callable[[int], AsyncContextManager[None] | None] | None = None,
    ) -> int:
        if action.kind == "stop":
            return await self.gateway.estop(
                robot_id=robot_id,
                received_at=received_at,
                on_sequence=on_sequence,
                **({"detach": True} if action.params.get("detach") is True else {}),
            )
        if action.kind == "intent" and action.name is not None:
            return await self.gateway.queue_intent(
                action.name,
                action.params,
                robot_id=robot_id,
                received_at=received_at,
                on_sequence=on_sequence,
            )
        if action.kind == "snapshot":
            return await self.gateway.request_snap(
                robot_id=robot_id,
                on_sequence=on_sequence,
            )
        raise GatewayError("unsupported translated environment action")

    def _snapshot_context(
        self,
        action: Mapping[str, object],
    ) -> dict[str, object] | None:
        metadata = action.get("metadata")
        robot_observer = (
            metadata.get("robotObserver")
            if isinstance(metadata, Mapping)
            else None
        )
        correlation_id = action.get("correlationId") or action.get("id")
        action_id = action.get("id")
        if not isinstance(robot_observer, Mapping) and not isinstance(
            correlation_id, str
        ):
            return None
        context: dict[str, object] = {}
        if isinstance(correlation_id, str) and correlation_id.strip():
            context["correlationId"] = correlation_id.strip()
        if isinstance(action_id, str) and action_id.strip():
            context["actionId"] = action_id.strip()
        if isinstance(robot_observer, Mapping):
            context["robotObserver"] = dict(robot_observer)
        return context or None

    @staticmethod
    def _snapshot_key(
        message: Mapping[str, object],
        counter: int,
    ) -> tuple[str, int, int] | None:
        robot_id = message.get("robot_id")
        epoch = message.get("epoch")
        if not isinstance(robot_id, str) or type(epoch) is not int:
            return None
        return (robot_id, epoch, counter)

    @staticmethod
    def _remember_bounded(
        values: dict[tuple[str, int, int], dict[str, object]],
        key: tuple[str, int, int],
        value: dict[str, object],
        *,
        maximum: int = 32,
    ) -> None:
        values[key] = value
        while len(values) > maximum:
            del values[next(iter(values))]

    def _remember_action_visual(
        self,
        action_id: str,
        future: asyncio.Future[dict[str, object] | None],
    ) -> None:
        previous = self._pending_action_visuals.pop(action_id, None)
        if previous is not None and not previous.done():
            previous.cancel()
        self._pending_action_visuals[action_id] = future

    def _clear_robot_correlations(
        self,
        robot_id: str,
        epoch: int | None,
    ) -> None:
        self._coarticulator.cancel_scope(robot_id, release_wire=False)
        for values in (
            self._robot_action_contexts,
            self._robot_snapshot_contexts,
        ):
            for key in tuple(values):
                if key[0] == robot_id and (epoch is None or key[1] != epoch):
                    values.pop(key, None)
        if (
            self._pending_snapshot_key is not None
            and self._pending_snapshot_key[0] == robot_id
            and (
                epoch is None
                or self._pending_snapshot_key[1] != epoch
            )
        ):
            self._pending_snapshot_key = None
            self._pending_snapshot_context = None
        pending_wake = self._pending_boot_wake
        if (
            pending_wake is not None
            and pending_wake.get("robot_id") == robot_id
            and (epoch is None or pending_wake.get("epoch") != epoch)
        ):
            self._pending_boot_wake = None

    def _availability(self) -> dict[str, object]:
        robot_id, robot = self._selected_robot()
        fenced = self.is_robot_fenced(robot_id)
        return {"type": "bridge.availability", "version": ADAPTER_PROTOCOL_VERSION,
                "sessionId": self.config.session_id, "gatewayInstance": self.gateway.instance_id,
                "robotId": robot_id, "connected": robot is not None and not fenced}

    async def _publish_availability(self) -> None:
        message = json.dumps(self._availability())
        async def send(websocket: Any) -> None:
            try:
                await websocket.send(message)
            except ConnectionClosed:
                self._availability_watchers.discard(websocket)
        await asyncio.gather(*(send(websocket) for websocket in tuple(self._availability_watchers)))

    async def _handle_gateway_event(self, event: dict[str, object]) -> None:
        if event.get("t") == "connection":
            if event.get("status") == "connected" and self._preferred_robot_id is not None:
                event_robot_id = event.get("robot_id")
                robots = self.gateway.status().get("robots")
                if isinstance(event_robot_id, str) and isinstance(robots, Mapping):
                    new_entry = robots.get(event_robot_id)
                    pref_entry = robots.get(self._preferred_robot_id, {})
                    if (
                        isinstance(new_entry, Mapping)
                        and not self._is_virtual_robot(event_robot_id, new_entry)
                        and self._is_virtual_robot(
                            self._preferred_robot_id,
                            pref_entry if isinstance(pref_entry, Mapping) else {},
                        )
                    ):
                        # Automatically hand control from virtual standby body to physical hardware.
                        self._preferred_robot_id = None
            self._release_unselected_bridge_external_speech(self._selected_robot()[0])
            await self._publish_availability()
            await self._broadcast_gateway_bridge_status()
        if event.get("t") == "motion_system":
            if event.get("robot_id") == self._selected_robot()[0]:
                await self._send_observation()
            return
        if event.get("t") == "locomotion_measurement":
            if event.get("robot_id") == self._selected_robot()[0]:
                if self._ground_range_selection is not None and self.selected_ground_range is not None:
                    selected = self._ground_range_selection
                    measurement = await self.selected_ground_range(selected["frameId"], selected["groundContact"])
                    self._ground_range_measurement = {**measurement, **{key: selected[key] for key in ("trackId", "queryId") if key in selected}}
                await self._send_telemetry("robot.status", {"robot_id": event.get("robot_id"), "epoch": event.get("epoch"),
                    "locomotionMeasurement": self._observation()["state"]["locomotionMeasurement"]})
            return
        if event.get("t") == "imu":
            if event.get("robot_id") == self._selected_robot()[0]:
                await self._send_telemetry("robot.status", {**{key: event[key]
                    for key in ("robot_id", "epoch", "imu") if key in event},
                    "locomotionMeasurement": self._observation()["state"]["locomotionMeasurement"]})
            return
        if event.get("t") == "servo_feedback":
            robot_id, robot = self._selected_robot()
            if (robot is not None and event.get("robot_id") == robot_id
                    and event.get("epoch") == robot.get("epoch")):
                await self._send_telemetry("robot.status", {
                    "robot_id": robot_id, "epoch": event["epoch"], "servo_feedback": event["data"],
                })
            return
        if event.get("name") == "body_event" and self.is_robot_fenced(
            event.get("robot_id") if isinstance(event.get("robot_id"), str) else None
        ):
            data = event.get("data") or {}
            if data.get("kind") == "servo_stall" and data.get("outputs_released") is True:
                self._abort_released_stall_waiters(event)
            return
        if event.get("name") == "body_event":
            selected_robot_id, selected_robot = self._selected_robot()
            if event.get("robot_id") != selected_robot_id:
                return
            data = event.get("data") or {}
            if data.get("kind") == "servo_stall":
                if (
                    isinstance(data, Mapping)
                    and isinstance(selected_robot_id, str)
                    and self._is_locomotion_stall(
                        selected_robot if isinstance(selected_robot, Mapping) else None,
                        data,
                    )
                ):
                    now_clock = self.clock()
                    event_epoch = event.get("epoch")
                    if isinstance(selected_robot, Mapping):
                        yaw = self._yaw_measurement(selected_robot_id, selected_robot)
                        if yaw.get("available") is True:
                            self._spatial_curiosity.snapshot(
                                selected_robot_id,
                                selected_robot,
                                now=now_clock,
                                yaw_measurement=yaw,
                            )
                    self._spatial_curiosity.record_obstruction(
                        selected_robot_id,
                        event_epoch if type(event_epoch) is int else None,
                        now_clock,
                    )
                if data.get("outputs_released") is not True:
                    return
                self._abort_released_stall_waiters(event)
        if event.get("name") == "body_event" and (event.get("data") or {}).get("kind") == "wake":
            self._track_action(f"wake:{event['event_id']}", self._process_wake(event, self._websocket))
            return
        if event.get("t") == "status":
            await self._send_telemetry(
                "robot.status",
                {
                    key: value
                    for key, value in event.items()
                    if key in {
                        "robot_id",
                        "epoch",
                        "vbat",
                        "rssi",
                        "state",
                        "uptime",
                        "heap",
                        "sd",
                        "cam_drops",
                        "camera_ready",
                        "spk_underruns",
                        "mic_drops",
                        "wake_enabled",
                        "wake_model",
                        "wake_ready",
                        "output_ready",
                        "output_armed",
                        "output_fault",
                        "power_monitor_ready",
                        "display_ready",
                        "face",
                        "face_style",
                        "face_hue",
                        "face_tint_all",
                        "face_style_saved",
                        "status_received_at",
                        "imu",
                        "balance",
                    }
                },
            )
            if self._bridge_ready and "camera_ready" in event:
                robot_id, robot = self._selected_robot()
                if (
                    isinstance(robot_id, str)
                    and robot is not None
                    and event.get("robot_id") == robot_id
                    and event.get("epoch") == robot.get("epoch")
                ):
                    epoch = robot.get("epoch") if type(robot.get("epoch")) is int else None
                    current_ready = self._camera_ready()
                    previous = self._announced_camera_ready
                    if previous is None or previous[:2] != (robot_id, epoch):
                        self._announced_camera_ready = (robot_id, epoch, current_ready)
                    elif previous[2] != current_ready:
                        await self._send_observation()
            return
        if event.get("t") == "cam_meta":
            counter = event.get("counter_base")
            origin = event.get("origin")
            origin_id = event.get("origin_id")
            if (
                type(counter) is int
                and origin in {"request", "action"}
                and type(origin_id) is int
            ):
                snapshot_key = self._snapshot_key(event, counter)
                robot_id = event.get("robot_id")
                epoch = event.get("epoch")
                action_key = (
                    (robot_id, epoch, origin_id)
                    if isinstance(robot_id, str) and type(epoch) is int
                    else None
                )
                context = (
                    self._robot_action_contexts.get(action_key)
                    if action_key is not None
                    else None
                )
                if context is not None and snapshot_key is not None:
                    self._remember_bounded(
                        self._robot_snapshot_contexts,
                        snapshot_key,
                        context,
                    )
                    return
            if (
                type(counter) is int
                and origin == "audio"
                and type(origin_id) is int
                and isinstance(event.get("robot_id"), str)
                and type(event.get("epoch")) is int
            ):
                utterance_id = robot_utterance_id(
                    str(event["robot_id"]),
                    int(event["epoch"]),
                    origin_id,
                )
                snapshot_key = self._snapshot_key(event, counter)
                if snapshot_key is not None:
                    self._remember_bounded(
                        self._robot_snapshot_contexts,
                        snapshot_key,
                        {
                            "correlationId": utterance_id,
                            "audioUtteranceId": utterance_id,
                            "robotId": event["robot_id"],
                            "epoch": event["epoch"],
                            "perceptionEvent": "audio_utterance",
                        },
                    )
                return
            if (
                self._snapshot_in_flight
                and event.get("fps") == 0
                and type(counter) is int
            ):
                self._pending_snapshot_key = self._snapshot_key(event, counter)
            return
        if event.get("t") not in {"connection", "event"}:
            return
        if event.get("t") == "connection":
            robot_id = event.get("robot_id")
            epoch = event.get("epoch")
            if isinstance(robot_id, str):
                next_epoch = (
                    epoch
                    if event.get("status") == "connected" and type(epoch) is int
                    else None
                )
                self._clear_robot_correlations(robot_id, next_epoch)
                self._spatial_curiosity.reset_placement(robot_id, next_epoch, self.clock())
        if event.get("t") == "event" and event.get("name") == "body_event":
            event_data = event.get("data")
            event_robot_id = event.get("robot_id")
            if (
                isinstance(event_data, Mapping)
                and event_data.get("kind") in {"tipped", "rapid_movement"}
                and isinstance(event_robot_id, str)
            ):
                event_epoch = event.get("epoch")
                self._spatial_curiosity.reset_placement(
                    event_robot_id,
                    event_epoch if type(event_epoch) is int else None,
                    self.clock(),
                )
        if event.get("t") == "event" and event.get("name") in {
            "vad_open",
            "vad_close",
            "wake_word",
        }:
            ev_robot = event.get("robot_id") if isinstance(event.get("robot_id"), str) else None
            if self.is_robot_fenced(ev_robot):
                return
            if event.get("name") == "wake_word":
                wake_robot = event.get("robot_id")
                self._spatial_curiosity.record_human_activity(
                    wake_robot if isinstance(wake_robot, str) else None,
                    self.clock(),
                )
            if event.get("name") == "vad_close":
                await self._send_telemetry(
                    "audio.level",
                    {
                        "robot_id": event.get("robot_id"),
                        "epoch": event.get("epoch"),
                        "level": 0.0,
                    },
                )
            return
        if event.get("t") == "event" and event.get("name") == "room_chat":
            raw_text = event.get("text")
            if isinstance(raw_text, str) and raw_text.strip():
                from gateway.sim_router import (
                    execute_body_sim_command,
                    execute_freestyle_sim_command,
                    parse_routed_text_prefix,
                )

                chat_robot = event.get("robot_id") if isinstance(event.get("robot_id"), str) else None
                prefix, stripped_text = parse_routed_text_prefix(raw_text)
                msg_id = event.get("id")
                req_id = str(msg_id or f"chat-{uuid4().hex[:10]}")[:80]
                connections = getattr(self.gateway, "_connections", {})
                chat_conn = connections.get(chat_robot) if isinstance(connections, Mapping) and chat_robot else None

                if prefix == "freestyle":
                    if chat_conn is not None:
                        self._track_action(
                            f"sim-fs:{req_id}",
                            execute_freestyle_sim_command(
                                self.gateway,
                                chat_conn,
                                req_id=req_id,
                                op="submit",
                                raw_text=stripped_text,
                            ),
                        )
                    return
                if prefix == "body":
                    if chat_conn is not None:
                        self._track_action(
                            f"sim-body:{req_id}",
                            execute_body_sim_command(
                                self.gateway,
                                chat_conn,
                                req_id=req_id,
                                op="text",
                                raw_text=stripped_text,
                            ),
                        )
                    return
                if prefix == "room":
                    return

                sender = event.get("sender")
                room = event.get("room")
                clean_text = (stripped_text if prefix == "ainekio" else raw_text.strip())[:400]
                if not clean_text:
                    return
                clean_sender = sender.strip()[:32] if isinstance(sender, str) and sender.strip() else ""
                clean_room = room.strip()[:32] if isinstance(room, str) and room.strip() else ""

                if self.is_robot_fenced(chat_robot):
                    if prefix == "ainekio" or not clean_room:
                        await self.gateway.publish_transcript(
                            {
                                "source": "environment_adapter",
                                "session_id": self.config.session_id,
                                "robot_id": chat_robot,
                                "role": "system",
                                "text": "Ainekio OS is muted (Standalone lock active) — use @freestyle or @body, or unmute AI.",
                            }
                        )
                    return

                self._spatial_curiosity.record_human_activity(chat_robot, self.clock())
                event_id = f"room-chat:{msg_id}" if isinstance(msg_id, str) and msg_id else f"room-chat:{uuid4()}"
                self.record_text_stream_message(
                    {
                        "id": event_id,
                        "text": clean_text,
                        "role": "user",
                        "source": "multiplayer-room" if clean_room else "simulator-chat",
                    }
                )

                bridge_online = bool(
                    self._bridge_ready and self._websocket is not None and not self._websocket.closed
                )
                if not bridge_online or not self.behavior_enabled:
                    if prefix == "ainekio" or not clean_room:
                        offline_msg = (
                            "Ainekio OS is offline — use @freestyle or @body for standalone control."
                            if not bridge_online
                            else "Ainekio OS robot control is disabled in Body Control — use @freestyle or @body."
                        )
                        await self.gateway.publish_transcript(
                            {
                                "source": "environment_adapter",
                                "session_id": self.config.session_id,
                                "robot_id": chat_robot,
                                "role": "system",
                                "text": offline_msg,
                            }
                        )
                    return

                text_event: dict[str, object] = {
                    "id": event_id,
                    "source": "player",
                    "text": clean_text,
                    "timestamp": self.utcnow().isoformat(),
                    "senderId": str(event.get("sender_id") or chat_robot or "simulator")[:64],
                    **({"senderName": clean_sender} if clean_sender and clean_sender.lower() != "operator" else {}),
                    "channel": "multiplayer-room" if clean_room else "simulator-chat",
                    **({"metadata": {"room": clean_room}} if clean_room else {}),
                }
                self._track_action(
                    event_id,
                    self._deliver_room_chat(text_event, event_id, self._websocket),
                )
            return
        await self._send_observation(body_event=event, metadata=(
            {"perceptionEvent": "body_event"} if event.get("name") == "body_event" else None
        ))
        if event.get("t") == "connection":
            await self._recover_action_receipts()

    async def _deliver_room_chat(
        self,
        text_event: dict[str, object],
        correlation_id: str,
        recipient: Any | None,
    ) -> None:
        visual = await self._capture_turn_visual(correlation_id)
        if recipient is not None and recipient is self._websocket and not recipient.closed:
            await self._send_observation(visual=visual, text=[text_event])

    async def _process_wake(self, event: dict[str, object], recipient: Any | None = None) -> None:
        # Submit the Freestyle request without waiting for the camera. Only
        # the fresh image is needed before greeting generation; neither
        # motion generation nor completion is a camera/greeting dependency.
        startup = {}
        robot_id, robot = self._selected_robot()
        if robot_id != event["robot_id"] or not robot or robot.get("epoch") != event["epoch"]:
            startup["stretch"] = {"state": "not_dispatched", "reason": "body_session_ended"}
        else:
            try:
                submission = await self.gateway.request_motion("Perform a whole-body stretch.", robot_id=robot_id)
                startup["stretch"] = {"state": "dispatched", **submission,
                    "robotId": robot_id, "epoch": event["epoch"], "timestamp": self.utcnow().isoformat()}
            except (GatewayError, ConnectionClosed, OSError) as exc:
                startup["stretch"] = {"state": "dispatch_failed", "error": str(exc)}
        action_id = f"wake:{event['event_id']}:photo"
        visual_future = asyncio.get_running_loop().create_future()
        self._remember_action_visual(action_id, visual_future)
        try:
            capture = await self.handle_action({"id": action_id, "type": "captureImage"})
            visual = None
            if capture["type"] == "completed" and visual_future.done():
                visual = await self._complete_camera_visual(visual_future.result())
            if visual is not None:
                visual["metadata"].pop("actionId", None)
                visual["metadata"].pop("correlationId", None)
                visual["metadata"]["bodyEventId"] = event["event_id"]
            startup.update(capture=capture, imageAvailable=visual is not None)
            wake_body_event = {**event, "data": {**event["data"], "startup": startup}}
            current_robot_id, current_robot = self._selected_robot()
            session_active = (
                current_robot is not None
                and current_robot_id == event.get("robot_id")
                and current_robot.get("epoch") == event.get("epoch")
                and current_robot.get("connection_state") != "stale"
            )
            is_boot_wake = isinstance(event.get("data"), Mapping) and event["data"].get("reason") == "boot"
            if recipient is not None and recipient is self._websocket and not recipient.closed:
                if self._pending_boot_wake and self._pending_boot_wake.get("robot_id") == event.get("robot_id"):
                    self._pending_boot_wake = None
                await self._send_observation(
                    visual=visual,
                    body_event=wake_body_event,
                    metadata={"perceptionEvent": "body_event"},
                )
            elif is_boot_wake and session_active:
                if self._bridge_ready and self._websocket is not None and not self._websocket.closed:
                    self._pending_boot_wake = None
                    await self._send_observation(
                        visual=visual,
                        body_event=wake_body_event,
                        metadata={"perceptionEvent": "body_event"},
                    )
                else:
                    self._pending_boot_wake = {
                        "robot_id": current_robot_id,
                        "epoch": event.get("epoch"),
                        "queued_at": self.clock(),
                        "visual": deepcopy(visual),
                        "body_event": deepcopy(wake_body_event),
                    }
        finally:
            self._pending_action_visuals.pop(action_id, None)
            if not visual_future.done():
                visual_future.cancel()

    async def _handle_gateway_utterance(self, utterance: AudioUtterance) -> None:
        if self.config.robot_id is not None and utterance.robot_id != self.config.robot_id:
            return
        if self.is_robot_fenced(utterance.robot_id):
            self._last_audio_result = {
                "utteranceId": utterance.utterance_id,
                "status": "ignored",
                "message": "Standalone lock active (AI muted); voice utterance was not sent to Ainekio OS.",
                "timestamp": self.utcnow().isoformat(),
            }
            return
        self._spatial_curiosity.record_human_activity(utterance.robot_id, self.clock())
        websocket = self._websocket
        self._last_audio_result = {
            "utteranceId": utterance.utterance_id,
            "status": "pending",
            "message": "Waiting for MetaHuman transcription and admission.",
            "timestamp": self.utcnow().isoformat(),
        }
        if websocket is not None and not websocket.closed:
            encoded = encode_audio_utterance_message(utterance, session_id=self.config.session_id)
            if await self._send_payload(websocket, encoded):
                return
        self._last_audio_result = {
            "utteranceId": utterance.utterance_id,
            "status": "failed",
            "message": "MetaHuman is disconnected; this voice command was not delivered.",
            "timestamp": self.utcnow().isoformat(),
        }

    async def _handle_gateway_transcript(self, transcript: dict[str, object]) -> None:
        if transcript.get("source") == "environment_adapter":
            return
        text = transcript.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        self._spatial_curiosity.record_human_activity(self._selected_robot()[0], self.clock())
        text_event = {
            "id": f"ainekio-text-{uuid4()}",
            "source": "player",
            "text": text,
            "timestamp": self.utcnow().isoformat(),
        }
        await self._send_observation(text=[text_event])

    async def _handle_gateway_frame(self, frame: dict[str, object]) -> None:
        if frame.get("frame_type") == MIC_PCM_FRAME_TYPE:
            if self.is_robot_fenced(
                frame.get("robot_id") if isinstance(frame.get("robot_id"), str) else None
            ):
                return
            payload = frame.get("payload")
            now = self.clock()
            if (
                isinstance(payload, bytes)
                and len(payload) == 640
                and now - self._last_microphone_level_at
                >= MICROPHONE_LEVEL_INTERVAL_SECONDS
            ):
                samples = struct.unpack("<320h", payload)
                level = math.sqrt(
                    sum(sample * sample for sample in samples) / len(samples)
                ) / 32768.0
                self._last_microphone_level_at = now
                self._schedule_microphone_level(
                    {
                        "robot_id": frame.get("robot_id"),
                        "epoch": frame.get("epoch"),
                        "counter": frame.get("counter"),
                        "level": round(level, 4),
                    }
                )
            return
        if frame.get("frame_type") != CAMERA_JPEG_FRAME_TYPE:
            return
        payload = frame.get("payload")
        if not isinstance(payload, bytes):
            return
        counter = frame.get("counter")
        if type(counter) is not int:
            return
        robot_id, robot = self._selected_robot()
        if robot is not None and frame.get("robot_id") == robot_id and frame.get("epoch") == robot.get("epoch"):
            self._latest_camera_frame = {**frame, "timestamp": self._frame_timestamp(frame)}
        snapshot_key = self._snapshot_key(frame, counter)
        snapshot_context = (
            self._robot_snapshot_contexts.pop(snapshot_key, None)
            if snapshot_key is not None
            else None
        )
        if (
            snapshot_context is None
            and self._snapshot_in_flight
            and snapshot_key == self._pending_snapshot_key
        ):
            snapshot_context = self._pending_snapshot_context
        if snapshot_context is None:
            return
        self._pending_snapshot_context = None
        self._pending_snapshot_key = None
        analysis = self.camera_capture(frame) if self.camera_capture else None
        frame = {**frame, "_recognition_result": analysis}
        # Only this still depends on recognition; robot receive and other actions
        # continue while the existing camera worker produces its paired result.
        action_id = snapshot_context.get("actionId")
        if isinstance(action_id, str):
            pending = self._pending_action_visuals.get(action_id)
            if pending is not None and not pending.done():
                visual = self._camera_visual(frame, snapshot_context)
                if analysis is not None:
                    visual["_recognition_result"] = analysis
                pending.set_result(visual)
            return
        queue = self._camera_delivery_queue
        if queue is None:
            if analysis is None:
                await self._deliver_camera_frame(frame, snapshot_context)
            else:
                task = asyncio.create_task(self._deliver_camera_frame(frame, snapshot_context))
                self._action_tasks.add(task)
                task.add_done_callback(self._action_finished)
            return
        item = (dict(frame), snapshot_context)
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            discarded_frame, _ = queue.get_nowait()
            del discarded_frame
            queue.task_done()
            queue.put_nowait(item)

    async def _camera_delivery_worker(self, websocket: Any) -> None:
        while self._websocket is websocket:
            queue = self._camera_delivery_queue
            if queue is None:
                return
            frame, snapshot_context = await queue.get()
            try:
                await self._deliver_camera_frame(frame, snapshot_context)
            except Exception as exc:
                asyncio.get_running_loop().call_exception_handler({
                    "message": "Environment camera delivery failed", "exception": exc,
                })
            finally:
                queue.task_done()

    def _camera_visual(
        self,
        frame: Mapping[str, object],
        snapshot_context: dict[str, object],
    ) -> dict[str, object]:
        payload = frame["payload"]
        timestamp = frame.get("timestamp") or self._frame_timestamp(frame)
        frame_id = f"ainekio-camera-{self.gateway.instance_id}-{frame.get('robot_id')}-{frame.get('epoch')}-{frame.get('counter')}"
        analysis = self.camera_analysis(str(frame.get("robot_id"))) if self.camera_analysis else None
        if (
            (
                analysis is None
                or analysis.robot_id != frame.get("robot_id")
                or analysis.epoch != frame.get("epoch")
                or analysis.counter != frame.get("counter")
            )
            and self.camera_analysis_by_frame_id is not None
        ):
            analysis = self.camera_analysis_by_frame_id(frame_id, str(frame.get("robot_id")))
        recognition = {**self._camera_recognition(analysis), "observedAt": timestamp} if (
            analysis is not None and analysis.robot_id == frame.get("robot_id")
            and analysis.epoch == frame.get("epoch") and analysis.counter == frame.get("counter")
        ) else None
        return {
            "id": frame_id,
            "timestamp": timestamp,
            "mimeType": "image/jpeg",
            "dataUrl": f"data:image/jpeg;base64,{base64.b64encode(payload).decode('ascii')}",
            "source": "robot-camera",
            "metadata": {
                "robotId": frame.get("robot_id"),
                "gatewayInstance": self.gateway.instance_id,
                "epoch": frame.get("epoch"),
                "counter": frame.get("counter"),
                "bytes": len(payload),
                **({"recognition": recognition} if recognition is not None else {}),
                **{
                    key: snapshot_context[key]
                    for key in ("correlationId", "audioUtteranceId", "actionId")
                    if snapshot_context is not None
                    and isinstance(snapshot_context.get(key), str)
                },
            },
        }

    async def _complete_camera_visual(self, visual: dict[str, object] | None) -> dict[str, object] | None:
        if visual is None:
            return None
        pending = visual.pop("_recognition_result", None)
        if pending is not None:
            analysis = await asyncio.shield(pending)
            if analysis.error is not None:
                visual["metadata"]["recognitionFailure"] = {"reason": analysis.error}
            else:
                visual["metadata"]["recognition"] = {**self._camera_recognition(analysis), "observedAt": visual["timestamp"]}
        return visual

    def _gateway_clock(self) -> float:
        return self.gateway.clock() if hasattr(self.gateway, "clock") else self.clock()

    def _frame_timestamp(self, frame: Mapping[str, object]) -> str:
        received_at = frame.get("received_at")
        now_s = self._gateway_clock()
        age = now_s - received_at if isinstance(received_at, (int, float)) else 0
        return (self.utcnow() - timedelta(seconds=age)).isoformat()

    def _notify_analysis_waiters(self, analysis: CameraAnalysis) -> None:
        if not self._analysis_waiters or analysis.error is not None:
            return
        remaining: list[tuple[Callable[[CameraAnalysis], bool], asyncio.Future[CameraAnalysis]]] = []
        for predicate, waiter in self._analysis_waiters:
            if waiter.done():
                continue
            matched = False
            try:
                matched = bool(predicate(analysis))
            except Exception:
                matched = False
            if matched:
                waiter.set_result(analysis)
            else:
                remaining.append((predicate, waiter))
        self._analysis_waiters = remaining

    def _is_fresh_camera_frame(
        self,
        frame: Mapping[str, object] | None,
        *,
        robot_id: str | None,
        epoch: int | None,
        min_observed_at: str | None = None,
        max_age_s: float = 2.5,
    ) -> bool:
        if (
            frame is None
            or robot_id is None
            or epoch is None
            or not self._camera_ready()
            or frame.get("robot_id") != robot_id
            or frame.get("epoch") != epoch
        ):
            return False
        received_at = frame.get("received_at")
        if not isinstance(received_at, (int, float)):
            return False
        now_s = self._gateway_clock()
        age_s = now_s - float(received_at)
        if age_s < -0.05 or age_s > max_age_s:
            return False
        if isinstance(min_observed_at, str) and min_observed_at.strip():
            try:
                min_ts = datetime.fromisoformat(
                    min_observed_at.strip().replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                min_ts = None
            if min_ts is not None:
                observed_s = (
                    self.utcnow() - timedelta(seconds=max(0.0, age_s))
                ).timestamp()
                if observed_s < min_ts - 0.005:
                    return False
        return True

    async def _snap_fresh_perception_visual(
        self,
        request_id: object,
        *,
        robot_id: str | None,
        robot: Mapping[str, object] | None,
        epoch: int | None,
        min_observed_at: str | None = None,
    ) -> dict[str, object] | None:
        status = robot.get("status") if isinstance(robot, Mapping) else None
        if (
            robot_id is None
            or epoch is None
            or not isinstance(robot, Mapping)
            or robot.get("connected") is not True
            or not isinstance(status, Mapping)
            or status.get("camera_ready") is not True
        ):
            return None
        req_token = (
            request_id.strip()
            if isinstance(request_id, str) and request_id.strip()
            else uuid4().hex
        )
        action_id = f"fresh-perception:{req_token}"
        visual_future: asyncio.Future[dict[str, object] | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._remember_action_visual(action_id, visual_future)
        try:
            capture = await self.handle_action({"id": action_id, "type": "captureImage"})
            visual: dict[str, object] | None = None
            if capture.get("type") == "completed" and visual_future.done():
                visual = await self._complete_camera_visual(visual_future.result())
            if visual is not None:
                meta = visual.get("metadata")
                if isinstance(meta, dict):
                    meta.pop("actionId", None)
                    meta.pop("correlationId", None)
                return visual
            if self._is_fresh_camera_frame(
                self._latest_camera_frame,
                robot_id=robot_id,
                epoch=epoch,
                min_observed_at=min_observed_at,
            ):
                assert self._latest_camera_frame is not None
                return self._camera_visual(self._latest_camera_frame, {})
            return None
        finally:
            self._pending_action_visuals.pop(action_id, None)
            if not visual_future.done():
                visual_future.cancel()

    async def _await_fresh_camera_analysis(
        self,
        robot_id: str | None,
        epoch: int | None,
        *,
        query_id: str | None = None,
        min_observed_at: str | None = None,
        timeout_s: float = 1.8,
        max_age_s: float = 2.5,
    ) -> CameraAnalysis | None:
        if robot_id is None or epoch is None or not self._camera_ready():
            return None
        if self.camera_analysis is None and self.camera_capture is None:
            return None
        min_ts: float | None = None
        if isinstance(min_observed_at, str) and min_observed_at.strip():
            try:
                min_ts = datetime.fromisoformat(min_observed_at.strip().replace("Z", "+00:00")).timestamp()
            except ValueError:
                min_ts = None

        def matches(candidate: CameraAnalysis) -> bool:
            if (
                candidate.error is not None
                or candidate.robot_id != robot_id
                or candidate.epoch != epoch
                or not self._camera_ready()
            ):
                return False
            age = self._gateway_clock() - candidate.received_at
            if not (0.0 <= age <= max_age_s):
                return False
            if query_id is not None and getattr(candidate.result, "query_id", None) != query_id:
                return False
            if min_ts is not None:
                observed_s = (self.utcnow() - timedelta(seconds=age)).timestamp()
                if observed_s < min_ts - 0.002:
                    return False
            return True

        current = self.camera_analysis(robot_id) if self.camera_analysis else None
        if current is not None and matches(current):
            return current

        waiter: asyncio.Future[CameraAnalysis] = asyncio.get_running_loop().create_future()
        entry = (matches, waiter)
        self._analysis_waiters.append(entry)
        try:
            latest_raw = self._latest_camera_frame
            if (
                latest_raw is not None
                and self.camera_capture is not None
                and latest_raw.get("robot_id") == robot_id
                and latest_raw.get("epoch") == epoch
                and isinstance(latest_raw.get("received_at"), (int, float))
                and 0 <= self._gateway_clock() - float(latest_raw["received_at"]) <= min(0.6, max_age_s)
            ):
                raw_age = max(0.0, self._gateway_clock() - float(latest_raw["received_at"]))
                raw_observed_s = (self.utcnow() - timedelta(seconds=raw_age)).timestamp()
                if min_ts is None or raw_observed_s >= min_ts - 0.002:
                    capture_fut = self.camera_capture(latest_raw)
                    if capture_fut is not None:
                        try:
                            direct = await asyncio.wait_for(asyncio.shield(capture_fut), timeout=timeout_s)
                            if matches(direct):
                                return direct
                        except (asyncio.TimeoutError, Exception):
                            pass
            return await asyncio.wait_for(waiter, timeout=timeout_s)
        except asyncio.TimeoutError:
            fallback = self.camera_analysis(robot_id) if self.camera_analysis else None
            return fallback if fallback is not None and matches(fallback) else None
        finally:
            if not waiter.done():
                waiter.cancel()
            try:
                self._analysis_waiters.remove(entry)
            except ValueError:
                pass

    async def _read_camera_visual(self, message: Mapping[str, object], *, websocket=None) -> None:
        websocket = websocket if websocket is not None else self._websocket
        response: dict[str, object] = {
            "type": "environment.visual.result", "version": ADAPTER_PROTOCOL_VERSION,
            "requestId": message.get("requestId"), "sessionId": self.config.session_id,
        }
        if message.get("version") != ADAPTER_PROTOCOL_VERSION or message.get("sessionId") != self.config.session_id:
            response["error"] = "Camera read does not match this bridge session"
        elif message.get("operation") is not None:
            try:
                if message.get("operation") == "depthDemand":
                    if self.depth_demand is None:
                        raise ValueError("Depth demand is not configured")
                    consumer, enabled = message.get("consumerId"), message.get("enabled")
                    if not isinstance(consumer, str) or not consumer or type(enabled) is not bool:
                        raise ValueError("Depth demand requires consumerId and boolean enabled")
                    robot_id, robot = self._selected_robot()
                    if enabled and robot is None:
                        raise ValueError("No selected robot is connected")
                    owned_id = f"bridge:{id(websocket)}:{consumer}"
                    consumers = self._depth_consumers.setdefault(id(websocket), {})
                    if enabled:
                        consumers[owned_id] = robot_id
                    else:
                        robot_id = consumers.pop(owned_id, robot_id)
                    await self.depth_demand(robot_id, owned_id, enabled)
                    response["vision"] = {"operation": "depthDemand", "consumerId": consumer,
                        "enabled": enabled, "locomotionMeasurement": self._observation()["state"]["locomotionMeasurement"]}
                elif message.get("operation") == "groundRange":
                    if self.selected_ground_range is None:
                        robot_id, robot = self._selected_robot()
                        response["vision"] = {"locomotionMeasurement": {"target": {"available": False,
                            "reason": "ground_range_unavailable", "robotId": robot_id, "sessionId": self.config.session_id,
                            "epoch": robot.get("epoch") if robot else None, "gatewayInstance": self.gateway.instance_id}}}
                    else:
                        selected = {key: message[key] for key in ("frameId", "groundContact", "trackId", "queryId") if key in message}
                        measurement = await self.selected_ground_range(selected["frameId"], selected["groundContact"], message["sourceFrame"]) if "sourceFrame" in message else await self.selected_ground_range(selected["frameId"], selected["groundContact"])
                        self._ground_range_selection = selected
                        self._ground_range_measurement = {**measurement, **{key: selected[key] for key in ("trackId", "queryId") if key in selected}}
                        response["vision"] = {"locomotionMeasurement": {"target": self._observation()["state"]["locomotionMeasurement"]["target"]}}
                elif message.get("operation") == "pointRanges":
                    raw_points = message.get("points")
                    if not isinstance(raw_points, list) or not raw_points or len(raw_points) > 16:
                        raise ValueError("pointRanges requires 1..16 points")
                    robot_id, robot = self._selected_robot()
                    obs_state = self._observation().get("state", {})
                    loc_pos = (obs_state.get("locomotionMeasurement") or {}).get("position") or {}
                    frame_id = (
                        message.get("frameId").strip()
                        if isinstance(message.get("frameId"), str) and message.get("frameId").strip()
                        else (loc_pos.get("frameId") if isinstance(loc_pos, Mapping) and isinstance(loc_pos.get("frameId"), str) else None)
                    )
                    if not frame_id and self._latest_camera_frame is not None and robot is not None:
                        if (
                            self._latest_camera_frame.get("robot_id") == robot_id
                            and self._latest_camera_frame.get("epoch") == robot.get("epoch")
                        ):
                            frame_id = f"ainekio-camera-{self.gateway.instance_id}-{robot_id}-{robot.get('epoch')}-{self._latest_camera_frame.get('counter')}"
                    projected: list[dict[str, object]] = []
                    for entry in raw_points:
                        if not isinstance(entry, Mapping):
                            raise ValueError("pointRanges entries must be objects")
                        label = str(entry.get("label") or "").strip()
                        pt = entry.get("point")
                        if (
                            not label
                            or not isinstance(pt, list)
                            or len(pt) != 2
                            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in pt)
                        ):
                            raise ValueError("Each point entry requires non-empty label and finite [x, y] in [0..1000]")
                        raw_x = float(pt[0])
                        raw_y = float(pt[1])
                        if raw_x < 0.0 or raw_x > 1000.0 or raw_y < 0.0 or raw_y > 1000.0:
                            projected.append({
                                "label": label,
                                "point": [int(round(raw_x)), int(round(raw_y))],
                                "available": False,
                                "reason": "invalid_point",
                            })
                            continue
                        if self.selected_ground_range is None or not frame_id:
                            projected.append({
                                "label": label,
                                "point": [int(round(raw_x)), int(round(raw_y))],
                                "available": False,
                                "reason": "ground_range_unavailable" if self.selected_ground_range is None else "no_retained_frame",
                            })
                            continue
                        meas = await self.selected_ground_range(frame_id, {"x": raw_x / 1000.0, "y": raw_y / 1000.0})
                        if isinstance(meas, Mapping) and meas.get("available") is True:
                            bearing = meas.get("bearingDegrees")
                            if not isinstance(bearing, (int, float)):
                                horiz = float(meas.get("horizontalOffset", 0.5 - raw_x / 1000.0))
                                bearing = horiz * 62.0
                            unc = meas.get("uncertaintyMetres")
                            entry_out: dict[str, object] = {
                                "label": label,
                                "point": [int(round(raw_x)), int(round(raw_y))],
                                "available": True,
                                "range_m": round(float(meas["rangeMetres"]), 2),
                                "bearing_deg": round(float(bearing), 1),
                            }
                            if isinstance(unc, (int, float)) and not isinstance(unc, bool) and math.isfinite(float(unc)):
                                entry_out["uncertainty_m"] = round(float(unc), 2)
                            resolved_fid = meas.get("frameId", frame_id)
                            if isinstance(resolved_fid, str) and resolved_fid:
                                entry_out["frame_id"] = resolved_fid
                            projected.append(entry_out)
                        else:
                            projected.append({
                                "label": label,
                                "point": [int(round(raw_x)), int(round(raw_y))],
                                "available": False,
                                "reason": str((meas or {}).get("reason") or "unavailable"),
                            })
                    response["vision"] = {"operation": "pointRanges", "frameId": frame_id, "points": projected}
                elif message.get("operation") == "markInspected":
                    raw_ids = message.get("trackIds")
                    if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
                        raise ValueError("markInspected requires trackIds list of strings")
                    robot_id, robot = self._selected_robot()
                    marked = self._spatial_curiosity.mark_inspected(
                        robot_id, list(raw_ids)
                    )
                    locomotion_for_curiosity = self._locomotion_for_curiosity(robot_id, robot)
                    spatial_curiosity = self._spatial_curiosity.snapshot(
                        robot_id,
                        robot,
                        now=self.clock(),
                        yaw_measurement=self._yaw_measurement(robot_id, robot),
                        locomotion_measurement=locomotion_for_curiosity,
                    )
                    response["vision"] = {
                        "operation": "markInspected",
                        "markedTrackIds": marked,
                        **({"spatialCuriosity": spatial_curiosity} if spatial_curiosity is not None else {}),
                    }
                elif message.get("operation") == "markObstructed":
                    raw_heading = message.get("headingDeg")
                    raw_sector = message.get("sector")
                    raw_max_floor = message.get("maxFreeFloorMeters")
                    if raw_heading is not None and (
                        not isinstance(raw_heading, (int, float))
                        or isinstance(raw_heading, bool)
                        or not math.isfinite(float(raw_heading))
                    ):
                        raise ValueError("markObstructed headingDeg must be a finite number")
                    if raw_sector is not None and (
                        type(raw_sector) is not int or not 0 <= raw_sector < SECTOR_COUNT
                    ):
                        raise ValueError(f"markObstructed sector must be an integer between 0 and {SECTOR_COUNT - 1}")
                    if raw_max_floor is None:
                        max_free_floor = 0.25
                    elif (
                        isinstance(raw_max_floor, (int, float))
                        and not isinstance(raw_max_floor, bool)
                        and math.isfinite(float(raw_max_floor))
                        and float(raw_max_floor) >= 0.0
                    ):
                        max_free_floor = float(raw_max_floor)
                    else:
                        raise ValueError("markObstructed maxFreeFloorMeters must be a non-negative finite number")
                    robot_id, robot = self._selected_robot()
                    now_clock = self.clock()
                    yaw = self._yaw_measurement(robot_id, robot)
                    locomotion_for_curiosity = self._locomotion_for_curiosity(robot_id, robot)
                    if robot_id is not None and robot is not None:
                        self._spatial_curiosity.snapshot(
                            robot_id,
                            robot,
                            now=now_clock,
                            yaw_measurement=yaw,
                            locomotion_measurement=locomotion_for_curiosity,
                        )
                    heading_deg: float | None = None
                    if raw_heading is not None:
                        heading_deg = float(raw_heading)
                    elif raw_sector is not None:
                        heading_deg = float(raw_sector) * 45.0
                    elif (
                        yaw.get("available") is True
                        and isinstance(yaw.get("degrees"), (int, float))
                        and not isinstance(yaw.get("degrees"), bool)
                        and math.isfinite(float(yaw["degrees"]))
                    ):
                        heading_deg = float(yaw["degrees"])
                    robot_epoch = (
                        robot.get("epoch")
                        if isinstance(robot, Mapping) and type(robot.get("epoch")) is int
                        else None
                    )
                    obstructed_sector = self._spatial_curiosity.record_obstruction(
                        robot_id,
                        robot_epoch,
                        now_clock,
                        heading_deg=heading_deg,
                        max_free_floor_meters=max_free_floor,
                    )
                    spatial_curiosity = self._spatial_curiosity.snapshot(
                        robot_id,
                        robot,
                        now=now_clock,
                        yaw_measurement=yaw,
                    )
                    response["vision"] = {
                        "operation": "markObstructed",
                        "sector": obstructed_sector,
                        **({"spatialCuriosity": spatial_curiosity} if spatial_curiosity is not None else {}),
                    }
                elif message.get("operation") == "freshPerception":
                    robot_id, robot = self._selected_robot()
                    epoch = robot.get("epoch") if isinstance(robot, Mapping) and type(robot.get("epoch")) is int else None
                    min_obs = message.get("minObservedAt") if isinstance(message.get("minObservedAt"), str) else None
                    include_any_visual = (
                        message.get("includeVisual") is True
                        or message.get("includeAnyVisual") is True
                    )
                    analysis = await self._await_fresh_camera_analysis(
                        robot_id, epoch, min_observed_at=min_obs,
                    )
                    analysis_age = (
                        self._gateway_clock() - analysis.received_at
                        if analysis is not None and isinstance(analysis.result, RecognitionResult)
                        else None
                    )
                    if (
                        analysis is not None
                        and isinstance(analysis.result, RecognitionResult)
                        and analysis_age is not None
                        and 0.0 <= analysis_age <= 2.5
                    ):
                        perception = {
                            **self._camera_recognition(analysis),
                            "expiresAt": (self.utcnow() + timedelta(seconds=2.5 - analysis_age)).isoformat(),
                        }
                        frame_id = f"ainekio-camera-{self.gateway.instance_id}-{analysis.robot_id}-{analysis.epoch}-{analysis.counter}"
                        response["vision"] = {"operation": "freshPerception", "frameId": frame_id, "perception": perception}
                        if (
                            analysis.jpeg is not None
                            and (include_any_visual or (message.get("includeMatchedVisual") is True and perception.get("objects")))
                        ):
                            response["visual"] = self._camera_visual({
                                "robot_id": analysis.robot_id, "epoch": analysis.epoch,
                                "counter": analysis.counter, "received_at": analysis.received_at,
                                "payload": analysis.jpeg,
                            }, {})
                    elif (
                        include_any_visual
                        and robot is not None
                        and self._is_fresh_camera_frame(
                            self._latest_camera_frame,
                            robot_id=robot_id,
                            epoch=epoch,
                            min_observed_at=min_obs,
                        )
                    ):
                        assert self._latest_camera_frame is not None
                        visual = self._camera_visual(self._latest_camera_frame, {})
                        response["vision"] = {"operation": "freshPerception", "frameId": visual["id"], "perception": None}
                        response["visual"] = visual
                    elif include_any_visual:
                        snapped_visual = await self._snap_fresh_perception_visual(
                            message.get("requestId"),
                            robot_id=robot_id,
                            robot=robot if isinstance(robot, Mapping) else None,
                            epoch=epoch,
                            min_observed_at=min_obs,
                        )
                        if snapped_visual is not None:
                            response["vision"] = {
                                "operation": "freshPerception",
                                "frameId": snapped_visual["id"],
                                "perception": None,
                            }
                            response["visual"] = snapped_visual
                        else:
                            response["vision"] = {"operation": "freshPerception", "frameId": None, "perception": None}
                    else:
                        response["vision"] = {"operation": "freshPerception", "frameId": None, "perception": None}
                else:
                    if self.vision_operation is None:
                        raise ValueError("Vision target configuration is not available")
                    await_fresh = message.get("awaitFreshAnalysis") is True
                    include_visual = message.get("includeMatchedVisual") is True
                    min_obs = message.get("minObservedAt") if isinstance(message.get("minObservedAt"), str) else None
                    op_payload = {
                        k: v for k, v in message.items()
                        if k not in {"awaitFreshAnalysis", "includeMatchedVisual", "minObservedAt"}
                    }
                    vision_receipt = await self.vision_operation(op_payload)
                    if await_fresh and message.get("operation") == "search" and isinstance(vision_receipt, dict):
                        robot_id, robot = self._selected_robot()
                        epoch = robot.get("epoch") if isinstance(robot, Mapping) and type(robot.get("epoch")) is int else None
                        qid = vision_receipt.get("queryId") if isinstance(vision_receipt.get("queryId"), str) else None
                        analysis = await self._await_fresh_camera_analysis(
                            robot_id, epoch, query_id=qid, min_observed_at=min_obs,
                        )
                        if analysis is not None and isinstance(analysis.result, RecognitionResult):
                            age = self._gateway_clock() - analysis.received_at
                            if 0.0 <= age <= 2.5:
                                perception = {
                                    **self._camera_recognition(analysis),
                                    "expiresAt": (self.utcnow() + timedelta(seconds=2.5 - age)).isoformat(),
                                }
                                frame_id = f"ainekio-camera-{self.gateway.instance_id}-{analysis.robot_id}-{analysis.epoch}-{analysis.counter}"
                                vision_receipt = {**vision_receipt, "frameId": frame_id, "perception": perception}
                                if include_visual and perception.get("objects") and analysis.jpeg is not None:
                                    response["visual"] = self._camera_visual({
                                        "robot_id": analysis.robot_id, "epoch": analysis.epoch,
                                        "counter": analysis.counter, "received_at": analysis.received_at,
                                        "payload": analysis.jpeg,
                                    }, {})
                    response["vision"] = vision_receipt
            except Exception as error:
                response["error"] = str(error)
        else:
            robot_id, robot = self._selected_robot()
            requested_frame_id = message.get("frameId").strip() if isinstance(message.get("frameId"), str) and message.get("frameId").strip() else None
            if requested_frame_id is not None:
                matched_analysis = (
                    self.camera_analysis_by_frame_id(requested_frame_id, robot_id)
                    if self.camera_analysis_by_frame_id is not None
                    else None
                )
                if matched_analysis is None and self.camera_analysis is not None:
                    latest_an = self.camera_analysis(robot_id)
                    if (
                        latest_an is not None
                        and f"ainekio-camera-{self.gateway.instance_id}-{latest_an.robot_id}-{latest_an.epoch}-{latest_an.counter}" == requested_frame_id
                    ):
                        matched_analysis = latest_an
                if matched_analysis is not None and matched_analysis.jpeg is not None and robot is not None and matched_analysis.epoch == robot.get("epoch"):
                    response["visual"] = self._camera_visual({
                        "robot_id": matched_analysis.robot_id, "epoch": matched_analysis.epoch,
                        "counter": matched_analysis.counter, "received_at": matched_analysis.received_at,
                        "payload": matched_analysis.jpeg,
                    }, {})
                elif (
                    self._latest_camera_frame is not None
                    and robot is not None
                    and self._latest_camera_frame.get("robot_id") == robot_id
                    and self._latest_camera_frame.get("epoch") == robot.get("epoch")
                    and f"ainekio-camera-{self.gateway.instance_id}-{self._latest_camera_frame.get('robot_id')}-{self._latest_camera_frame.get('epoch')}-{self._latest_camera_frame.get('counter')}" == requested_frame_id
                ):
                    response["visual"] = self._camera_visual(self._latest_camera_frame, {})
                else:
                    response["visual"] = None
            else:
                frame = self._latest_camera_frame
                # Recognition owns an immutable result and the JPEG it analyzed.
                # Read that pair together; never label a newer raw frame with it.
                analysis = self.camera_analysis(robot_id) if self.camera_analysis else None
                if analysis is not None and analysis.jpeg is not None:
                    frame = {"robot_id": analysis.robot_id, "epoch": analysis.epoch,
                        "counter": analysis.counter, "received_at": analysis.received_at,
                        "payload": analysis.jpeg}
                response["visual"] = self._camera_visual(frame, {}) if (
                    frame is not None and robot is not None
                    and frame.get("robot_id") == robot_id and frame.get("epoch") == robot.get("epoch")
                ) else None
        await self._send(response, websocket=websocket)

    async def _deliver_camera_frame(
        self,
        frame: Mapping[str, object],
        snapshot_context: dict[str, object],
    ) -> None:
        if not isinstance(frame.get("payload"), bytes):
            return
        visual = self._camera_visual(frame, snapshot_context)
        if frame.get("_recognition_result") is not None:
            visual["_recognition_result"] = frame["_recognition_result"]
        visual = await self._complete_camera_visual(visual)
        await self._send_observation(
            visual=visual,
            metadata=snapshot_context,
        )
        self._camera_observation_count += 1

    def _schedule_microphone_level(self, data: dict[str, object]) -> None:
        task = self._microphone_level_task
        if task is not None and not task.done():
            return
        task = asyncio.create_task(self._send_telemetry("audio.level", data))
        self._microphone_level_task = task
        task.add_done_callback(self._microphone_level_finished)

    def _microphone_level_finished(self, task: asyncio.Task[None]) -> None:
        if self._microphone_level_task is task:
            self._microphone_level_task = None
        if not task.cancelled():
            task.exception()

    async def _send_telemetry(
        self,
        kind: str,
        data: Mapping[str, object],
    ) -> None:
        await self._send(
            {
                "type": "environment.telemetry",
                "version": ADAPTER_PROTOCOL_VERSION,
                "sessionId": self.config.session_id,
                "telemetry": {
                    "kind": kind,
                    "timestamp": self.utcnow().isoformat(),
                    **data,
                },
            }
        )

    def _camera_recognition(self, analysis: CameraAnalysis) -> dict[str, object]:
        # Frame-bound evidence retains its receipt time; it is not a new observation.
        age = self._gateway_clock() - analysis.received_at
        return {"version": 1, "robotId": analysis.robot_id, "epoch": analysis.epoch,
            "gatewayInstance": self.gateway.instance_id, "frameCounter": analysis.counter,
            "timeBasis": "gateway_receipt", "observedAt": (self.utcnow() - timedelta(seconds=age)).isoformat(),
            **analysis.result.message()}

    async def publish_camera_analysis(self, analysis: CameraAnalysis, *, max_frame_age_s: float) -> None:
        """Send compact current recognition on the existing local bridge, without pixels or replay."""
        robot_id, robot = self._selected_robot()
        age = self.gateway.clock() - analysis.received_at
        if (not self._bridge_ready or robot is None or robot_id != analysis.robot_id
            or robot.get("epoch") != analysis.epoch or robot.get("connection_state") != "online"):
            return
        if analysis.error is not None:
            # Use the existing observation route so MetaHuman receives an
            # explicit failure without fabricating perception or body feedback.
            await self._send_observation(metadata={"recognitionFailure": {
                "robotId": robot_id, "epoch": analysis.epoch, "frameCounter": analysis.counter,
                "gatewayInstance": self.gateway.instance_id, "reason": analysis.error,
                **({"processing": analysis.processing} if analysis.processing is not None else {}),
            }})
            return
        if not 0 <= age < max_frame_age_s:
            return
        if not isinstance(analysis.result, RecognitionResult):
            raise ValueError("camera recognition backend must return RecognitionResult")
        self._notify_analysis_waiters(analysis)
        # These wall times describe host receipt, not sensor acquisition.
        now = self.utcnow()
        perception = {**self._camera_recognition(analysis),
            "expiresAt": (now + timedelta(seconds=max_frame_age_s - age)).isoformat()}
        now_clock = self.clock()
        raw_locomotion = self.locomotion_measurement(robot_id) if self.locomotion_measurement is not None else None
        locomotion_for_curiosity = (
            {"position": raw_locomotion}
            if isinstance(raw_locomotion, Mapping)
            and robot is not None
            and raw_locomotion.get("robotId") == robot_id
            and raw_locomotion.get("epoch") == robot.get("epoch")
            else None
        )
        self._spatial_curiosity.snapshot(
            robot_id,
            robot,
            now=now_clock,
            yaw_measurement=self._yaw_measurement(robot_id, robot),
            locomotion_measurement=locomotion_for_curiosity,
        )
        self._spatial_curiosity.record_camera_observation(
            robot_id,
            analysis.epoch,
            max(0.0, now_clock - age),
            recognition=perception,
            locomotion_measurement=locomotion_for_curiosity,
            close_capture=False,
        )
        await self._send_telemetry("vision.recognition", {"perception": perception,
            **({"processing": analysis.processing} if analysis.processing is not None else {})})

    def _record_announced_camera_ready(self, observation: Mapping[str, object]) -> None:
        state = observation.get("state")
        body = state.get("body") if isinstance(state, Mapping) else None
        robot_id = body.get("robotId") if isinstance(body, Mapping) else None
        if isinstance(robot_id, str) and robot_id:
            gateway_state = state.get("gateway") if isinstance(state, Mapping) else None
            robots = gateway_state.get("robots") if isinstance(gateway_state, Mapping) else None
            robot = robots.get(robot_id) if isinstance(robots, Mapping) else None
            epoch = robot.get("epoch") if isinstance(robot, Mapping) and type(robot.get("epoch")) is int else None
            self._announced_camera_ready = (robot_id, epoch, bool(body.get("cameraReady") is True))
        else:
            self._announced_camera_ready = None

    async def _send_observation(
        self,
        *,
        text: list[dict[str, object]] | None = None,
        visual: dict[str, object] | None = None,
        body_event: dict[str, object] | None = None,
        metadata: dict[str, object] | None = None,
        feedback: list[dict[str, object]] | None = None,
    ) -> None:
        action_id = str(feedback[0]["actionId"]) if feedback and feedback[0].get("actionId") else None
        websocket = self._websocket
        # New input needs a recipient at admission. Already accepted action
        # results retain their existing delivery/recovery lifecycle.
        if not action_id and (websocket is None or websocket.closed):
            return
        observation = self._observation(text=text, visual=visual, body_event=body_event, metadata=metadata, feedback=feedback)
        self._record_announced_camera_ready(observation)
        observation["id"] = str(uuid4())
        envelope = {
                "type": "environment.observation",
                "version": ADAPTER_PROTOCOL_VERSION,
                "sessionId": self.config.session_id,
                "observation": observation,
        }
        if action_id or text or visual or (body_event and body_event.get("name") == "body_event"):
            envelope = await asyncio.to_thread(self.receipts.queue, str(observation["id"]), action_id, envelope)
        await self._send(envelope, websocket=websocket)

    def _locomotion_for_curiosity(
        self,
        robot_id: str | None,
        robot: Mapping[str, object] | None,
    ) -> dict[str, object] | None:
        if robot_id is None or robot is None:
            return None
        result: dict[str, object] = {}
        raw_locomotion = (
            self.locomotion_measurement(robot_id)
            if self.locomotion_measurement is not None
            else None
        )
        if (
            isinstance(raw_locomotion, Mapping)
            and raw_locomotion.get("robotId") == robot_id
            and raw_locomotion.get("epoch") == robot.get("epoch")
        ):
            position = {
                **raw_locomotion,
                **(raw_locomotion.get("position") if isinstance(raw_locomotion.get("position"), Mapping) else {}),
                "observedAt": raw_locomotion.get("frameTimestamp", raw_locomotion.get("observedAt")),
            }
            position.pop("position", None)
            result["position"] = position
        if (
            isinstance(self._ground_range_measurement, Mapping)
            and self._ground_range_measurement.get("robotId") == robot_id
            and self._ground_range_measurement.get("epoch") == robot.get("epoch")
        ):
            result["target"] = dict(self._ground_range_measurement)
        return result or None

    def _yaw_measurement(self, robot_id: str | None, robot: Mapping[str, object] | None) -> dict[str, object]:
        status = robot.get("status") if robot else None
        imu = status.get("imu") if isinstance(status, Mapping) else None
        base = {"source": "body-imu", "robotId": robot_id, "sessionId": self.config.session_id,
            "gatewayInstance": self.gateway.instance_id,
            "epoch": robot.get("epoch") if robot else None, "uncertaintyDegrees": None}
        if robot is not None and robot.get("connection_state") == "stale":
            self._locomotion_yaw.pop(str(robot_id), None)
            return {**base, "available": False, "reason": "body_connection_stale"}
        if not isinstance(imu, Mapping):
            self._locomotion_yaw.pop(str(robot_id), None)
            return {**base, "available": False, "reason": "imu_unavailable"}
        base.update({"observedAt": imu.get("received_at"), "timestampUs": imu.get("timestamp_us"),
            "bootId": imu.get("boot_id"), "clock": "gateway-receipt", "imu": dict(imu)})
        received_at = imu.get("received_at")
        try:
            observed_at = datetime.fromisoformat(received_at.replace("Z", "+00:00")) if isinstance(received_at, str) else None
        except ValueError:
            observed_at = None
        if observed_at is None or observed_at.tzinfo is None:
            self._locomotion_yaw.pop(str(robot_id), None)
            return {**base, "available": False, "reason": "body_orientation_timestamp_unavailable"}
        expires_at = observed_at + timedelta(seconds=CONTROL_STALE_SECONDS)
        base["expiresAt"] = expires_at.isoformat()
        if self.utcnow() >= expires_at:
            self._locomotion_yaw.pop(str(robot_id), None)
            return {**base, "available": False, "reason": "body_orientation_expired"}
        quaternion = imu.get("orientation_wxyz")
        if (imu.get("available") is not True or imu.get("fresh") is not True
            or imu.get("frame") != "body_nominal" or not isinstance(quaternion, list) or len(quaternion) != 4):
            self._locomotion_yaw.pop(str(robot_id), None)
            return {**base, "available": False, "reason": "body_orientation_unavailable"}
        w, x, y, z = quaternion
        heading = math.degrees(math.atan2(2 * (w*z + x*y), 1 - 2 * (y*y + z*z)))
        key = (robot.get("epoch"), imu.get("boot_id"))
        previous = self._locomotion_yaw.get(str(robot_id))
        if previous is None or previous["key"] != key or observed_at >= previous["expiresAt"]:
            previous = {"key": key, "heading": heading, "degrees": heading,
                "timestamp": imu.get("timestamp_us"),
                "referenceId": f"{self.gateway.instance_id}:{robot_id}:{key}:{imu.get('timestamp_us')}"}
        elif imu.get("timestamp_us") != previous["timestamp"]:
            previous = {**previous, "degrees": previous["degrees"] + (heading - previous["heading"] + 180) % 360 - 180,
                "heading": heading, "timestamp": imu.get("timestamp_us")}
        previous["expiresAt"] = expires_at
        self._locomotion_yaw[str(robot_id)] = previous
        return {**base, "available": True, "referenceId": previous["referenceId"], "degrees": previous["degrees"]}

    def _observation(
        self,
        *,
        text: list[dict[str, object]] | None = None,
        visual: dict[str, object] | None = None,
        body_event: dict[str, object] | None = None,
        metadata: dict[str, object] | None = None,
        feedback: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        gateway_status = self.gateway.status()
        robot_id, robot = self._selected_robot(gateway_status)
        robot_fenced = self.is_robot_fenced(robot_id)
        body_authenticated = robot is not None
        declared = robot.get("capabilities") if robot is not None else None
        supported = body_commands(
            str(robot.get("model", "v1-8servo")), robot.get("features", []),
            declared if isinstance(declared, Mapping) else None,
        ) if robot is not None else ()
        motion_ready = body_authenticated and not robot_fenced and (supported is None or any(name != "stop" for name in supported))
        updates_available = bool(motion_ready and robot and robot.get("model") in ("v1-8servo", "v2-12servo", "v3-12servo")
            and isinstance(declared, Mapping) and declared.get("motion") is True
            and {LOCOMOTION_FEATURE, COMMAND_DEADLINE_FEATURE}.issubset(robot.get("features", []))
            and robot.get("connection_state") == "online")
        speaker_ready = (not robot_fenced) and (self._speech_target == "computer" or (body_authenticated and (not isinstance(declared, Mapping) or declared.get("speaker") is True)))
        body_status = robot.get("status") if robot is not None else None
        camera_ready = (
            body_authenticated
            and isinstance(body_status, Mapping)
            and body_status.get("camera_ready") is True
        )
        heartbeat_age_ms = robot.get("heartbeat_age_ms") if robot is not None else None
        selected_joint_contract = (
            robot.get("joint_contract")
            if isinstance(robot, Mapping) and isinstance(robot.get("joint_contract"), Mapping)
            else None
        )
        gateway_payload = (
            {**gateway_status, "joint_contract": selected_joint_contract}
            if selected_joint_contract is not None and gateway_status.get("joint_contract") != selected_joint_contract
            else gateway_status
        )
        state: dict[str, object] = {
            "transport": "protocol-v1",
            "safety": "body-owned",
            "adapterConnected": True,
            "body": {
                "authenticated": body_authenticated,
                "robotId": robot_id,
                "aiFenced": robot_fenced,
                "heartbeatAgeMs": heartbeat_age_ms
                if type(heartbeat_age_ms) is int
                else None,
                "motionAvailable": motion_ready,
                "cameraReady": camera_ready,
                "microphoneReady": declared.get("microphone") if isinstance(declared, Mapping) else None,
                "speakerReady": speaker_ready,
                "speechPlaybackTarget": self._speech_target,
            },
            "gateway": gateway_payload,
            "recognition": ({**self.recognition_status(), "reportedAt": self.utcnow().isoformat()}
                            if self.recognition_status is not None else None),
            "freestyleMovement": self._freestyle_movement_status(gateway_status),
            "activeMovementUpdates": {
                "version": 1,
                "available": updates_available,
                "gatewayInstance": self.gateway.instance_id,
                "maxValidityMs": MAX_WALK_UPDATE_VALIDITY_MS,
                "controls": (["speed", "stride", "rate"] + (["forward", "turn"]
                    if WALK_STEERING_FEATURE in robot.get("features", []) else []) + (["lateral"]
                    if {WALK_STEERING_FEATURE, WALK_LATERAL_FEATURE}.issubset(robot.get("features", [])) else [])) if updates_available else [],
                "robotId": robot_id, "epoch": robot.get("epoch") if robot else None,
                "maxInFlight": 1,
            },
        }
        if body_event is not None:
            state["bodyEvent"] = {
                key: value
                for key, value in body_event.items()
                if key in {"t", "name", "status", "robot_id", "epoch", "event_id", "data"}
            }
        if self._last_audio_result is not None:
            state["lastAudioResult"] = dict(self._last_audio_result)
        actions = ["sendText"]
        expressions = expression_library(robot) if body_authenticated else []
        expression_feedback = bool(expressions and robot and "face_feedback_v1" in robot.get("features", []))
        if expression_feedback:
            actions.append("faceExpression")
        state["body"]["motionSystem"] = "freestyle"
        if motion_ready:
            actions.extend(["requestMotion", "stop"])
        gait_commands = locomotion_commands(list(supported or ()), str(robot.get("model")) if robot else None) if motion_ready else []
        if gait_commands:
            actions.append("move")
        measurement = self.locomotion_measurement(robot_id) if self.locomotion_measurement is not None else {
            "available": False, "reason": "locomotion_measurement_not_configured", "robotId": robot_id}
        position = {**measurement, **(measurement.get("position") if isinstance(measurement.get("position"), Mapping) else {}),
            "sessionId": self.config.session_id, "observedAt": measurement.get("frameTimestamp", measurement.get("observedAt"))}
        position.pop("position", None)
        position.pop("camera", None)
        # Dashboard image content stays with CameraFramePlugin; this field carries
        # physical measurements and their provenance, not encoded preview pixels.
        position.pop("depthPreview", None)
        if robot is None or measurement.get("robotId") != robot_id or measurement.get("epoch") != robot.get("epoch"):
            position.update({"available": False, "reason": position.get("reason") or "measurement_session_changed"})
        position.update({"sourceRobotId": measurement.get("robotId"), "sourceEpoch": measurement.get("epoch"),
            "robotId": robot_id, "epoch": robot.get("epoch") if robot else None, "gatewayInstance": self.gateway.instance_id})
        state["locomotionMeasurement"] = {"position": position, "yaw": self._yaw_measurement(robot_id, robot)}
        if isinstance(measurement.get("camera"), Mapping):
            camera = {**measurement["camera"], "sessionId": self.config.session_id}
            if robot is None or camera.get("robotId") != robot_id or camera.get("epoch") != robot.get("epoch"):
                camera.update({"available": False, "reason": camera.get("reason") or "measurement_session_changed"})
            camera.update({"sourceRobotId": camera.get("robotId"), "sourceEpoch": camera.get("epoch"),
                "robotId": robot_id, "epoch": robot.get("epoch") if robot else None, "gatewayInstance": self.gateway.instance_id})
            state["locomotionMeasurement"]["camera"] = camera
        if self._ground_range_measurement is not None:
            target = {**self._ground_range_measurement, "sessionId": self.config.session_id}
            if robot is None or target.get("robotId") != robot_id or target.get("epoch") != robot.get("epoch"):
                target.update({"available": False, "reason": target.get("reason") or "measurement_session_changed"})
            target.update({"sourceRobotId": target.get("robotId"), "sourceEpoch": target.get("epoch"),
                "robotId": robot_id, "epoch": robot.get("epoch") if robot else None, "gatewayInstance": self.gateway.instance_id})
            state["locomotionMeasurement"]["target"] = target
        now_clock = self.clock()
        self._spatial_curiosity.snapshot(
            robot_id,
            robot,
            now=now_clock,
            yaw_measurement=state["locomotionMeasurement"]["yaw"],
            locomotion_measurement=state["locomotionMeasurement"],
            freestyle_status=state["freestyleMovement"],
        )
        if visual is not None and robot_id is not None:
            vis_meta = visual.get("metadata") if isinstance(visual.get("metadata"), Mapping) else {}
            vis_rec = vis_meta.get("recognition") if isinstance(vis_meta, Mapping) else None
            self._spatial_curiosity.record_camera_observation(
                robot_id,
                robot.get("epoch") if robot and type(robot.get("epoch")) is int else None,
                now_clock,
                recognition=vis_rec if isinstance(vis_rec, Mapping) else None,
                locomotion_measurement=state["locomotionMeasurement"],
                close_capture=True,
            )
        spatial_curiosity = self._spatial_curiosity.snapshot(
            robot_id,
            robot,
            now=now_clock,
            yaw_measurement=state["locomotionMeasurement"]["yaw"],
            locomotion_measurement=state["locomotionMeasurement"],
            freestyle_status=state["freestyleMovement"],
        )
        if spatial_curiosity is not None:
            state["spatialCuriosity"] = spatial_curiosity
        if camera_ready:
            actions.append("captureImage")
        observation: dict[str, object] = {
            "environmentId": self.config.environment_id,
            "adapter": self.config.adapter_id,
            "sessionId": self.config.session_id,
            "timestamp": self.utcnow().isoformat(),
            "capabilities": {
                "actions": actions,
                "expressionLibrary": expressions,
                "expressionFeedback": expression_feedback,
                "locomotion": {"commands": gait_commands, "lateral": bool(robot and {LOCOMOTION_FEATURE, WALK_STEERING_FEATURE, WALK_LATERAL_FEATURE}.issubset(robot.get("features", []))), "goalKinds": ["distance", "relativeTurn", "approach", "follow", "visual"] if gait_commands else []},
                "text": True,
                "movement": motion_ready,
                "visual": camera_ready,
                "map": False,
            },
            "state": state,
        }
        if text:
            observation["text"] = text
        if visual:
            observation["visual"] = visual
        if metadata:
            observation["metadata"] = dict(metadata)
        if feedback:
            observation["feedback"] = feedback
        return observation

    async def select_robot(self, robot_id: str | None) -> dict[str, object]:
        normalized = robot_id.strip() if isinstance(robot_id, str) and robot_id.strip() else None
        self._preferred_robot_id = normalized
        active_id, active_robot = self._selected_robot()
        self._release_unselected_bridge_external_speech(active_id)
        await self._publish_availability()
        if self._bridge_ready and self._websocket is not None:
            await self._send_observation()
        await self._broadcast_gateway_bridge_status()
        return {
            "robotId": active_id,
            "connected": active_robot is not None,
            "preferredRobotId": self._preferred_robot_id,
        }

    @staticmethod
    def _is_locomotion_stall(
        robot: Mapping[str, object] | None,
        event_data: Mapping[str, object],
    ) -> bool:
        if isinstance(robot, Mapping):
            if robot.get("active_walk"):
                return True
            status = robot.get("status")
            imu = status.get("imu") if isinstance(status, Mapping) else None
            motion = imu.get("motion") if isinstance(imu, Mapping) else None
            if (
                isinstance(motion, Mapping)
                and motion.get("activity") == "locomotion"
                and motion.get("phase") in {"entry", "motion", "replanning"}
            ):
                return True
        stopped = event_data.get("stopped_commands")
        if isinstance(stopped, list) and any(
            item in {"walk", "walk_target", "run", "crawl", "crab"}
            for item in stopped
        ):
            return True
        return False

    @staticmethod
    def _is_virtual_robot(robot_id: str, robot: Mapping[str, object]) -> bool:
        return robot.get("virtual") is True or robot_id.endswith("-sim")

    def _selected_robot(
        self,
        gateway_status: Mapping[str, object] | None = None,
    ) -> tuple[str | None, Mapping[str, object] | None]:
        status = gateway_status if gateway_status is not None else self.gateway.status()
        robots = status.get("robots")
        if not isinstance(robots, Mapping):
            return None, None
        if self.config.robot_id is not None:
            robot = robots.get(self.config.robot_id)
            return (
                self.config.robot_id,
                robot if isinstance(robot, Mapping) and robot.get("connected") is True else None,
            )
        connected = [(robot_id, robot) for robot_id, robot in robots.items()
                     if isinstance(robot_id, str) and isinstance(robot, Mapping) and robot.get("connected") is True]
        if not connected:
            return None, None
        if len(connected) == 1:
            return connected[0]
        if self._preferred_robot_id is not None:
            for robot_id, robot in connected:
                if robot_id == self._preferred_robot_id:
                    return robot_id, robot
        return min(
            connected,
            key=lambda item: (
                1 if item[1].get("connection_state") == "stale" else 0,
                1 if self._is_virtual_robot(item[0], item[1]) else 0,
                0 if item[1].get("model") in ("v2-12servo", "v3-12servo") else 1,
                item[0],
            ),
        )

    def _camera_ready(self) -> bool:
        _, robot = self._selected_robot()
        status = robot.get("status") if robot is not None else None
        return isinstance(status, Mapping) and status.get("camera_ready") is True

    def _freestyle_movement_status(
        self,
        gateway_status: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        _, robot = self._selected_robot(gateway_status)
        if robot is None:
            return {
                "supported": False,
                "enabled": self.config.freestyle_enabled,
                "available": False,
            }
        features = robot.get("features")
        v2 = robot.get("model") in ("v2-12servo", "v3-12servo")
        feature = "motion_targets_v1" if v2 else "motion_plan_v1"
        supported = isinstance(features, list) and feature in features
        details = {}
        if v2:
            from protocol.joints_v2 import joint_contract
            details = {"jointMap": joint_contract(), "feature": feature,
                       "frameRate": "speedDegS", "completion": "measured_target_arrival"}
        return {
            **details,
            "supported": supported,
            "enabled": self.config.freestyle_enabled,
            "available": supported and self.config.freestyle_enabled,
        }

    async def _send_feedback(self, feedback: Mapping[str, object]) -> dict[str, Any]:
        feedback_id = feedback.get("id")
        if not isinstance(feedback_id, str) or not feedback_id:
            raise GatewayError("environment feedback requires an id")
        envelope = await asyncio.to_thread(self.receipts.queue_feedback, {
            "type": "environment.feedback", "version": ADAPTER_PROTOCOL_VERSION,
            "sessionId": self.config.session_id, "feedback": dict(feedback),
        })
        if self._bridge_ready:
            await self._send(envelope)
        return envelope["feedback"]

    async def _recover_action_receipts(self) -> None:
        for row in await asyncio.to_thread(self.receipts.recoverable):
            if row["id"] in self._active_action_ids:
                continue
            if row["result"]:
                wire = json.loads(row["wire"]) if row["wire"] else {}
                # Keep historical uncertainty without replaying it. A newly
                # authenticated body session can now end the old ownership.
                if row["state"] == "terminal" or (wire.get("gatewayInstance") != self.gateway.instance_id
                    and self._ended_action_session(row) is None):
                    if not row["observation_recorded"]:
                        await self._send_observation(feedback=[json.loads(row["result"])], metadata={"actionId": row["id"]})
                    continue
            if row["state"] == "received":
                await self._send_feedback(json.loads(row["accepted"]))
            elif row["state"] != "terminal" and row["wire"]:
                self._track_action(row["id"], self._process_environment_action(json.loads(row["payload"]), resume=dict(row)))
            else:
                feedback = json.loads(row["result"]) if row["result"] else self._feedback(row["id"], "outcome_unknown", "adapter restarted before terminal acknowledgement")
                feedback = await self._send_feedback(feedback)
                await self._send_observation(feedback=[feedback], metadata={"actionId": row["id"]})
        await asyncio.to_thread(self.receipts.prune, time() - 30 * 86400)

    def _ended_action_session(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """Report ended execution separately from its unobserved physical outcome."""
        wire = json.loads(row["wire"]) if row["wire"] else {}
        previous = {key: wire.get(key) for key in ("gatewayInstance", "robotId", "epoch")}
        same_gateway = wire.get("gatewayInstance") == self.gateway.instance_id
        if wire.get("kind") == "computer-speech":
            if same_gateway:
                return None
            current = {"gatewayInstance": self.gateway.instance_id}
        else:
            if not isinstance(wire.get("robotId"), str) or type(wire.get("epoch")) is not int or (wire.get("kind") != "freestyle" and type(wire.get("sequence")) is not int):
                return None
            robot = self.gateway.status().get("robots", {}).get(wire["robotId"])
            if not isinstance(robot, Mapping) or robot.get("connected") is not True or type(robot.get("epoch")) is not int:
                return None
            if same_gateway and robot["epoch"] == wire["epoch"]:
                return None
            current = {"gatewayInstance": self.gateway.instance_id, "robotId": wire["robotId"], "epoch": robot["epoch"]}
        command = json.loads(row["payload"])
        feedback = self._feedback(row["id"], "outcome_unknown",
            "Execution session ended; earlier physical effect remains unverified",
            command=command.get("command", command.get("type")),
            robot_id=wire.get("robotId"), epoch=wire.get("epoch"), sequence=wire.get("sequence"))
        # This is new evidence, not a rewrite of the earlier uncertain receipt.
        feedback["id"] += "-execution-ended"
        feedback["data"].update(executionEnded=True, earlierEffectUnknown=True,
            sessionReplacement={"previous": previous, "current": current},
            priorOutcome=json.loads(row["result"]) if row["result"] else None)
        return feedback

    async def _resume_action_receipt(self, row: dict[str, Any]) -> dict[str, object]:
        """Follow the recorded wire command, never dispatch its payload again."""
        wire = json.loads(row["wire"])
        robot_id, epoch, sequence = wire.get("robotId"), wire.get("epoch"), wire.get("sequence")
        action_id = row["id"]
        command = json.loads(row["payload"])
        try:
            if wire.get("kind") == "freestyle":
                if wire.get("gatewayInstance") != self.gateway.instance_id:
                    raise GatewayError("previous gateway session ended; awaiting authenticated robot reconnection")
                resumed_result = await self._await_motion_with_stall_abort(
                    action_id,
                    robot_id if isinstance(robot_id, str) else None,
                    epoch if type(epoch) is int else None,
                    self.gateway.freestyle_result(wire["jobId"]),
                    job_id=str(wire["jobId"]),
                )
                return self._motion_result(action_id, resumed_result)
            if wire.get("kind") == "computer-speech":
                raise GatewayError("Body Control restarted before computer playback completion was recorded")
            if not isinstance(robot_id, str) or type(epoch) is not int or type(sequence) is not int:
                raise GatewayError("saved action lacks its robot/session/sequence identity")
            if wire.get("gatewayInstance") != self.gateway.instance_id:
                # Epochs and wire sequences can be reused by a new gateway.
                raise GatewayError("previous gateway session ended; awaiting authenticated robot reconnection")
            wait_coro = self.gateway.wait_terminal(sequence, robot_id=robot_id, epoch=epoch, timeout=None)
            if wire.get("kind") == "intent" and command.get("type") != "faceExpression":
                terminal = await self._await_motion_with_stall_abort(
                    action_id, robot_id, epoch, wait_coro, sequence=sequence
                )
            else:
                terminal = await wait_coro
            feedback = self._terminal_feedback(action_id, terminal,
                command=command.get("command", command.get("type")), robot_id=robot_id, epoch=epoch, sequence=sequence)
        except (GatewayError, TimeoutError, ConnectionClosed, OSError, KeyError, ValueError) as error:
            feedback = self._feedback(action_id, "outcome_unknown", str(error) or type(error).__name__,
                command=command.get("command", command.get("type")), robot_id=robot_id, epoch=epoch, sequence=sequence)
        if feedback["type"] == "outcome_unknown":
            return self._ended_action_session(row) or feedback
        return feedback

    async def _replay_pending_feedback(self, websocket: Any) -> None:
        for envelope in await asyncio.to_thread(self.receipts.pending):
            sent = await self._send(envelope, websocket=websocket)
            if not sent:
                return

    async def _cancel_action(self, request: dict[str, Any]) -> None:
        action_id = request.get("actionId")
        if not isinstance(action_id, str) or not isinstance(request.get("cancellationId"), str):
            raise GatewayError("cancellation requires action and request identity")
        if action_id in self._cancelling_actions:
            return
        self._cancelling_actions.add(action_id)
        try:
            self._coarticulator.cancel_action(action_id)
            try:
                row = await asyncio.to_thread(self.receipts.request_cancel, action_id, request.get("bodyLease"),
                    self._feedback(action_id, "cancelled", str(request.get("reason") or "cancelled by Coordinator")))
            except GatewayError as error:
                await self._send({"type": "environment.protocol_error", "version": ADAPTER_PROTOCOL_VERSION,
                    "actionId": action_id, "message": str(error)})
                return
            try:
                cancelled_payload = json.loads(row["payload"]) if row.get("payload") else {}
            except Exception:
                cancelled_payload = {}
            if isinstance(cancelled_payload, Mapping):
                if cancelled_payload.get("type") == "speechAudio" and isinstance(cancelled_payload.get("utteranceId"), str):
                    self._coarticulator.cancel_scope(utterance_id=cancelled_payload["utteranceId"])
                elif request.get("cancelScope") == "execution":
                    lease = request.get("bodyLease")
                    exec_id = lease.get("executionId") if isinstance(lease, Mapping) else None
                    if isinstance(exec_id, str) and exec_id.strip():
                        self._coarticulator.cancel_scope(execution_id=exec_id.strip())
            ended = self._ended_action_session(row)
            if row["state"] == "terminal":
                feedback = json.loads(row["result"])
            elif ended is not None:
                feedback = await self._resume_action_receipt(row)
            else:
                try:
                    if row["wire"] is not None:
                        wire = json.loads(row["wire"])
                        if wire.get("kind") == "freestyle":
                            if wire.get("gatewayInstance") != self.gateway.instance_id:
                                raise GatewayError("Cancellation belongs to a previous gateway instance; outcome unknown")
                            result = await self.gateway.freestyle_cancel(wire["jobId"])
                            feedback = await self._send_feedback(self._motion_result(action_id, result))
                            await self._send_observation(feedback=[feedback])
                            return
                        if wire.get('kind') == 'computer-speech':
                            playback = self._computer_speech.get(action_id)
                            if playback is not None:
                                playback.cancel()
                                await asyncio.shield(playback)
                                return
                            raise GatewayError('Computer playback belongs to an ended Body Control instance; outcome unknown')
                        robot_id, epoch, original = wire.get("robotId"), wire.get("epoch"), wire.get("sequence")
                        if not isinstance(robot_id, str) or type(epoch) is not int or type(original) is not int:
                            raise GatewayError("Saved cancellation lacks its original wire identity")
                        if wire.get("gatewayInstance") != self.gateway.instance_id:
                            raise GatewayError("Cancellation belongs to a previous gateway instance; outcome unknown")
                        speech = json.loads(row["payload"]).get("type") == "speechAudio"
                        # Natural termination may have won the race while its
                        # feedback was in transit. Reuse that receipt, not Stop.
                        try:
                            terminal = await self.gateway.wait_terminal(original, robot_id=robot_id, epoch=epoch, timeout=0)
                        except (GatewayError, TimeoutError):
                            terminal = None
                        if terminal is not None:
                            feedback = self._terminal_feedback(action_id, terminal, command=wire.get("kind"),
                                robot_id=robot_id, epoch=epoch, sequence=original)
                            if feedback["type"] != "outcome_unknown":
                                feedback = await self._send_feedback(feedback)
                                await self._send_observation(feedback=[feedback])
                                return

                        def before_send() -> None:
                            robot = self.gateway.status().get("robots", {}).get(robot_id, {})
                            if (wire.get("gatewayInstance") != self.gateway.instance_id
                                or robot.get("epoch") != epoch or not robot.get("connected")):
                                raise GatewayError("Cancellation belongs to an ended body session; outcome unknown")
                            if not speech and robot.get("body_command_sequence") != original:
                                raise GatewayError("Body control was replaced; old cleanup cannot stop the current owner")
                            if speech and robot.get("active_speech_sequence") != original:
                                raise GatewayError("Speech control was replaced; old cleanup cannot cancel the current speaker")

                        async with asyncio.timeout(CANCELLATION_TIMEOUT_SECONDS):
                            # The receipt owner and the wire fence are checked while
                            # holding the same send lock as dashboard/manual commands.
                            guard = lambda sequence: self.receipts.cancellation_dispatch(action_id, before_send,
                                sequence=None if speech else sequence)
                            if speech:
                                await self.gateway.cancel_speech(robot_id=robot_id, on_sequence=guard)
                            elif wire.get("kind") != "snapshot" and json.loads(row["payload"]).get("type") != "faceExpression":
                                await self.gateway.estop(robot_id=robot_id, received_at=self.clock(), on_sequence=guard)
                            terminal = await self.gateway.wait_terminal(original, robot_id=robot_id, epoch=epoch, timeout=None)
                            feedback = self._terminal_feedback(action_id, terminal,
                                command=wire.get("kind"), robot_id=robot_id, epoch=epoch, sequence=original)
                        if feedback["type"] not in {"completed", "cancelled", "rejected"}:
                            raise GatewayError("Original command termination remains unconfirmed")
                    else:
                        # Cancellation overtook dispatch: no physical command was sent.
                        feedback = self._feedback(action_id, "cancelled", str(request.get("reason") or "cancelled by Coordinator"))
                except (GatewayError, TimeoutError, ConnectionClosed, OSError) as error:
                    feedback = self._feedback(action_id, "outcome_unknown", str(error) or "Original command termination was not confirmed within the cancellation deadline")
            feedback = await self._send_feedback(feedback)
            await self._send_observation(feedback=[feedback])
        finally:
            self._cancelling_actions.discard(action_id)

    async def _acknowledge_feedback(self, feedback_id: str, *, admitted: bool) -> None:
        await asyncio.to_thread(self.receipts.acknowledge, feedback_id)
        pending = next((row for row in await asyncio.to_thread(self.receipts.recoverable) if json.loads(row["accepted"])["id"] == feedback_id
            and row["state"] == "received" and row["id"] not in self._active_action_ids), None)
        if pending is None:
            return
        payload = json.loads(pending["payload"])
        if not admitted:
            feedback = self._feedback(payload["id"], "cancelled", "Coordinator declined admission")
            feedback = await self._send_feedback(feedback)
            await self._send_observation(feedback=[feedback])
            return
        if payload["type"] == "speechAudio":
            speech = SpeechAudioMessage(
                payload["sessionId"],
                payload["id"],
                payload["speechId"],
                payload["durationMs"],
                base64.b64decode(payload["pcm"]),
                text=payload.get("text") if isinstance(payload.get("text"), str) else None,
                utterance_id=payload.get("utteranceId") if isinstance(payload.get("utteranceId"), str) else None,
                execution_id=payload.get("executionId") if isinstance(payload.get("executionId"), str) else None,
                beat_index=payload.get("beatIndex") if type(payload.get("beatIndex")) is int else 0,
                chunk_index=payload.get("chunkIndex") if type(payload.get("chunkIndex")) is int else 0,
                chunk_count=payload.get("chunkCount") if type(payload.get("chunkCount")) is int else 1,
            )
            processing = self._process_speech_audio(speech)
        else:
            processing = self._process_environment_action(payload)
        self._track_action(str(payload["id"]), processing)

    def _track_action(self, action_id: str, processing: Coroutine[Any, Any, None]) -> None:
        self._active_action_ids.add(action_id)
        task = asyncio.create_task(processing)
        task.add_done_callback(lambda _: self._active_action_ids.discard(action_id))
        self._action_tasks.add(task)
        task.add_done_callback(self._action_finished)

    def _action_finished(self, task: asyncio.Task[None]) -> None:
        self._action_tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                task.get_loop().call_exception_handler({
                    "message": "Environment operation processing failed",
                    "exception": error,
                    "task": task,
                })

    async def _send(self, message: Mapping[str, object], *, websocket: Any | None = None) -> bool:
        websocket = websocket if websocket is not None else self._websocket
        if websocket is None or self._websocket is not websocket or websocket.closed:
            return False
        # Older durable receipts duplicated a single image in both fields.
        # Preserve every distinct frame, but send that image only once on replay.
        observation = message.get("observation")
        if isinstance(observation, dict) and observation.get("visual") and observation.get("visuals") == [observation["visual"]]:
            message = {**message, "observation": {
                key: value for key, value in observation.items() if key != "visuals"
            }}
        encoded = json.dumps(message, separators=(",", ":"))
        return await self._send_payload(websocket, encoded)

    async def _send_payload(self, websocket: Any, payload: str | bytes) -> bool:
        async with self._send_lock:
            try:
                await asyncio.wait_for(
                    websocket.send(payload),
                    timeout=BRIDGE_SEND_TIMEOUT_SECONDS,
                )
                return True
            except (asyncio.TimeoutError, ConnectionClosed, OSError, RuntimeError):
                if self._websocket is websocket:
                    try:
                        await asyncio.wait_for(
                            websocket.close(
                                code=1011,
                                reason="environment bridge send timeout",
                            ),
                            timeout=0.25,
                        )
                    except (
                        asyncio.TimeoutError,
                        ConnectionClosed,
                        OSError,
                        RuntimeError,
                    ):
                        pass
                return False

    def _decode_message(self, raw: object) -> dict[str, Any]:
        if not isinstance(raw, str):
            raise ValueError("invalid environment adapter message")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("environment adapter message must be an object")
        return value

    def _terminal_feedback(self, action_id: str | None, terminal: Mapping[str, object], *,
        command: str | None, sequence: int, robot_id: str, epoch: int) -> dict[str, object]:
        terminal_type = str(terminal.get("t"))
        status = {"ack": "completed", "done": "completed", "cancelled": "cancelled"}.get(terminal_type, "rejected")
        if terminal.get("execution_error"):
            status = "failed"
        if terminal.get("seq") != sequence or terminal.get("outcome_unknown") or terminal.get("code") in {"disconnect", "superseded"}:
            status = "outcome_unknown"
        feedback = self._feedback(action_id, status, str(terminal.get("execution_error") or terminal.get("msg", terminal.get("code", terminal_type))),
            command=command, sequence=sequence, robot_id=robot_id, epoch=epoch)
        if terminal.get("execution_error"):
            feedback["data"]["executionError"] = terminal["execution_error"]
            feedback["data"]["bodyTerminal"] = dict(terminal)
        if "code" in terminal:
            feedback["data"]["code"] = terminal["code"]
        if "position_verified" in terminal:
            feedback["data"]["position_verified"] = terminal["position_verified"]
        if "target_adjusted_joints" in terminal:
            feedback["data"]["target_adjusted_joints"] = terminal["target_adjusted_joints"]
        return feedback

    def _feedback(
        self,
        action_id: str | None,
        status: str,
        message: str,
        *,
        command: str | None = None,
        sequence: int | None = None,
        robot_id: str | None = None,
        epoch: int | None = None,
    ) -> dict[str, object]:
        return {
            "id": f"ainekio-result-{action_id or int(self.clock() * 1000)}-{status}",
            "timestamp": self.utcnow().isoformat(),
            "type": status,
            "message": message,
            "actionId": action_id,
            "data": {
                "command": command,
                "sequence": sequence,
                "robotId": robot_id,
                "epoch": epoch,
            },
        }
