from __future__ import annotations

import asyncio
import base64
from collections import deque
import inspect
import io
import logging
import math
import wave
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE, MAX_JPEG_BYTES, MIC_PCM_FRAME_TYPE

from .server.service import GatewayService
from .depth_motion import DepthMotion, settings as depth_settings


AUDIO_FRAME_BYTES = 640
AUDIO_FRAME_DURATION_MS = 20
AUDIO_SAMPLE_RATE_HZ = 16000
AUDIO_CHANNELS = 1
AUDIO_SAMPLE_WIDTH_BYTES = 2
DEFAULT_MAX_UTTERANCE_MS = 15000
MAX_BINARY_COUNTER = (1 << 32) - 1
MAX_RETAINED_CAMERA_ANALYSES = 16
SCENE_GRID_WIDTH = 64
SCENE_GRID_HEIGHT = 48
SCENE_TILE_SIZE = 4
UNCHANGED_SCENE_MEAN_DIFF_MAX = 1.5
UNCHANGED_SCENE_TILE_DIFF_MAX = 6.0
UNCHANGED_SCENE_REVERIFY_S = 15.0


def virtual_default_camera_settings() -> dict[str, object]:
    """1 FPS VGA preview + 960P still defaults matching physical P4 Body Control settings."""
    return {
        "on": True,
        "fps": 1,
        "resolution": "VGA",
        "snapshot_resolution": "960P",
        "max_exposure_us": 0,
    }


def virtual_default_depth_settings(model: str | None) -> dict[str, object]:
    """CAD chin-camera rigid transform + MoGe-2 depth defaults for virtual bodies."""
    if model == "v3-12servo":
        pitch_down = 0.06
        tx, ty, tz = 0.196, 0.0, 0.018
    elif model == "v1-8servo":
        pitch_down = 0.04
        tx, ty, tz = 0.064, 0.0, -0.0064
    else:
        pitch_down = 0.08
        tx, ty, tz = 0.115, 0.0, 0.055
    c, s = math.cos(pitch_down), math.sin(pitch_down)
    return {
        "mode": "moge-open3d",
        "resolution_level": 0,
        "cameraToBody": [
            [0.0, -s, c, tx],
            [-1.0, 0.0, 0.0, ty],
            [0.0, -c, -s, tz],
            [0.0, 0.0, 0.0, 1.0],
        ],
    }

TranscriptFunction = Callable[[bytes], str | None | Awaitable[str | None]]
CameraFunction = Callable[[bytes], object | Awaitable[object]]

def robot_utterance_id(robot_id: str, epoch: int, origin_id: int) -> str:
    """Return the stable bridge identifier for one firmware-owned utterance."""
    return f"audio:{robot_id}:{epoch}:{origin_id}"


@dataclass(frozen=True)
class AudioUtterance:
    utterance_id: str
    robot_id: str
    epoch: int
    started_at: str
    ended_at: str
    first_counter: int
    last_counter: int
    frame_count: int
    missing_frames: int
    duration_ms: int
    wake_triggered: bool
    truncated: bool
    pcm: bytes

    def wav_bytes(self) -> bytes:
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(AUDIO_CHANNELS)
            wav.setsampwidth(AUDIO_SAMPLE_WIDTH_BYTES)
            wav.setframerate(AUDIO_SAMPLE_RATE_HZ)
            wav.writeframes(self.pcm)
        return output.getvalue()

    def metadata(self, *, session_id: str) -> dict[str, object]:
        return {
            "type": "audio.utterance",
            "version": 1,
            "sessionId": session_id,
            "utteranceId": self.utterance_id,
            "robotId": self.robot_id,
            "epoch": self.epoch,
            "startedAt": self.started_at,
            "endedAt": self.ended_at,
            "firstCounter": self.first_counter,
            "lastCounter": self.last_counter,
            "frameCount": self.frame_count,
            "missingFrames": self.missing_frames,
            "durationMs": self.duration_ms,
            "wakeTriggered": self.wake_triggered,
            "truncated": self.truncated,
            "format": "wav",
            "sampleRateHz": AUDIO_SAMPLE_RATE_HZ,
            "channels": AUDIO_CHANNELS,
            "bitsPerSample": AUDIO_SAMPLE_WIDTH_BYTES * 8,
        }


UtteranceFunction = Callable[
    [AudioUtterance], object | Awaitable[object]
]


@dataclass
class _PendingUtterance:
    utterance_id: str
    origin_id: int | None
    robot_id: str
    epoch: int
    started_at: str
    wake_triggered: bool
    pcm: bytearray = field(default_factory=bytearray)
    first_counter: int | None = None
    last_counter: int | None = None
    frame_count: int = 0
    missing_frames: int = 0


class AudioUtteranceAssembler:
    """Assemble protocol PCM frames into one bounded VAD-delimited utterance."""

    def __init__(
        self,
        consume: UtteranceFunction,
        *,
        max_duration_ms: int = DEFAULT_MAX_UTTERANCE_MS,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        id_factory: Callable[[], str] = lambda: str(uuid4()),
    ) -> None:
        if (
            max_duration_ms < AUDIO_FRAME_DURATION_MS
            or max_duration_ms % AUDIO_FRAME_DURATION_MS != 0
        ):
            raise ValueError("max utterance duration must be a positive 20 ms multiple")
        self.consume = consume
        self.max_frames = max_duration_ms // AUDIO_FRAME_DURATION_MS
        self.utcnow = utcnow
        self.id_factory = id_factory
        self._pending: dict[tuple[str, int], _PendingUtterance] = {}
        self._blocked: set[tuple[str, int]] = set()
        self._pending_wake: set[tuple[str, int]] = set()

    def external_speech(self, robot_id: str, epoch: int, active: bool) -> None:
        key = (robot_id, epoch)
        self._pending.pop(key, None)
        self._pending_wake.discard(key)
        if active:
            self._blocked.add(key)
        else:
            self._blocked.discard(key)
            # An older body or a lost notification may leave its VAD stream
            # open. Accept subsequent real PCM without waiting for a new edge.
            # This is a fresh host segment, with no invented firmware origin.
            self._pending[key] = _PendingUtterance(self.id_factory(), None, robot_id,
                epoch, self.utcnow().isoformat(), False)

    async def handle_event(self, event: dict[str, object]) -> None:
        key = self._key(event)
        if key is None:
            return
        if event.get("t") == "connection" and event.get("status") == "disconnected":
            self._pending.pop(key, None)
            self._blocked.discard(key)
            self._pending_wake.discard(key)
            return
        if event.get("t") != "event":
            return

        name = event.get("name")
        if name == "wake_word":
            pending = self._pending.get(key)
            if pending is not None:
                pending.wake_triggered = True
            else:
                self._pending_wake.add(key)
            return
        if name == "vad_open":
            if key in self._pending:
                await self._finish(key, truncated=True)
            self._blocked.discard(key)
            origin_id = self._event_origin_id(event)
            self._pending[key] = _PendingUtterance(
                utterance_id=(
                    robot_utterance_id(key[0], key[1], origin_id)
                    if origin_id is not None
                    else self.id_factory()
                ),
                origin_id=origin_id,
                robot_id=key[0],
                epoch=key[1],
                started_at=self.utcnow().isoformat(),
                wake_triggered=key in self._pending_wake,
            )
            self._pending_wake.discard(key)
            return
        if name == "vad_close":
            pending = self._pending.get(key)
            origin_id = self._event_origin_id(event)
            if (
                pending is not None
                and pending.origin_id is not None
                and origin_id != pending.origin_id
            ):
                return
            self._blocked.discard(key)
            self._pending_wake.discard(key)
            await self._finish(key, truncated=False)

    async def handle_frame(self, frame: dict[str, object]) -> None:
        if frame.get("frame_type") != MIC_PCM_FRAME_TYPE:
            return
        key = self._key(frame)
        if key is None or key in self._blocked:
            return
        pending = self._pending.get(key)
        payload = frame.get("payload")
        counter = frame.get("counter")
        if (
            pending is None
            or not isinstance(payload, bytes)
            or len(payload) != AUDIO_FRAME_BYTES
            or type(counter) is not int
            or not 0 <= counter <= MAX_BINARY_COUNTER
        ):
            return

        if pending.last_counter is not None:
            expected = (pending.last_counter + 1) & MAX_BINARY_COUNTER
            gap = (counter - expected) & MAX_BINARY_COUNTER
            if gap >= (1 << 31):
                return
            if gap:
                remaining = self.max_frames - self._total_frames(pending)
                inserted = min(gap, remaining)
                pending.pcm.extend(bytes(AUDIO_FRAME_BYTES * inserted))
                pending.missing_frames += inserted
                if inserted < gap or self._total_frames(pending) >= self.max_frames:
                    await self._finish(key, truncated=True)
                    self._blocked.add(key)
                    return

        if pending.first_counter is None:
            pending.first_counter = counter
        pending.last_counter = counter
        pending.frame_count += 1
        pending.pcm.extend(payload)
        if self._total_frames(pending) >= self.max_frames:
            await self._finish(key, truncated=True)
            self._blocked.add(key)

    @staticmethod
    def _key(value: dict[str, object]) -> tuple[str, int] | None:
        robot_id = value.get("robot_id")
        epoch = value.get("epoch")
        if not isinstance(robot_id, str) or not robot_id or type(epoch) is not int:
            return None
        return robot_id, epoch

    @staticmethod
    def _event_origin_id(value: dict[str, object]) -> int | None:
        origin_id = value.get("origin_id")
        return (
            origin_id
            if type(origin_id) is int and 0 <= origin_id <= MAX_BINARY_COUNTER
            else None
        )

    @staticmethod
    def _total_frames(pending: _PendingUtterance) -> int:
        return len(pending.pcm) // AUDIO_FRAME_BYTES

    async def _finish(self, key: tuple[str, int], *, truncated: bool) -> None:
        pending = self._pending.pop(key, None)
        if (
            pending is None
            or pending.frame_count == 0
            or pending.first_counter is None
            or pending.last_counter is None
        ):
            return
        utterance = AudioUtterance(
            utterance_id=pending.utterance_id,
            robot_id=pending.robot_id,
            epoch=pending.epoch,
            started_at=pending.started_at,
            ended_at=self.utcnow().isoformat(),
            first_counter=pending.first_counter,
            last_counter=pending.last_counter,
            frame_count=pending.frame_count,
            missing_frames=pending.missing_frames,
            duration_ms=self._total_frames(pending) * AUDIO_FRAME_DURATION_MS,
            wake_triggered=pending.wake_triggered,
            truncated=truncated,
            pcm=bytes(pending.pcm),
        )
        result = self.consume(utterance)
        if inspect.isawaitable(result):
            await result


class AudioUtterancePlugin:
    def __init__(
        self,
        gateway: GatewayService,
        consume: UtteranceFunction,
        *,
        max_duration_ms: int = DEFAULT_MAX_UTTERANCE_MS,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        id_factory: Callable[[], str] = lambda: str(uuid4()),
    ) -> None:
        self.assembler = AudioUtteranceAssembler(
            consume,
            max_duration_ms=max_duration_ms,
            utcnow=utcnow,
            id_factory=id_factory,
        )
        gateway.subscribe_events(self.assembler.handle_event)
        gateway.subscribe_frames(self.assembler.handle_frame)
        gateway.subscribe_external_speech(self.assembler.external_speech)


class AudioTranscriptPlugin:
    """Optional gateway-local transcription, invoked once per complete utterance."""

    def __init__(
        self,
        gateway: GatewayService,
        transcribe: TranscriptFunction,
        *,
        max_duration_ms: int = DEFAULT_MAX_UTTERANCE_MS,
    ) -> None:
        self.gateway = gateway
        self.transcribe = transcribe
        self.utterances = AudioUtterancePlugin(
            gateway,
            self._handle_utterance,
            max_duration_ms=max_duration_ms,
        )

    async def _handle_utterance(self, utterance: AudioUtterance) -> None:
        result = self.transcribe(utterance.wav_bytes())
        transcript = await result if inspect.isawaitable(result) else result
        if not transcript:
            return
        await self.gateway.publish_transcript(
            {
                "source": "gateway_transcriber",
                "robot_id": utterance.robot_id,
                "epoch": utterance.epoch,
                "utterance_id": utterance.utterance_id,
                "first_counter": utterance.first_counter,
                "last_counter": utterance.last_counter,
                "duration_ms": utterance.duration_ms,
                "wake_triggered": utterance.wake_triggered,
                "text": transcript,
            }
        )


@dataclass(frozen=True)
class CameraAnalysis:
    """Backend output tied to its source frame and local monotonic times.

    received_at is gateway receipt time, not sensor capture time. result remains
    backend-owned: a detector and a vision LLM need not return the same format.
    """

    robot_id: str
    epoch: int
    counter: int
    received_at: float
    completed_at: float
    result: object
    error: str | None = None
    processing: dict[str, object] | None = None
    jpeg: bytes | None = None


@dataclass
class _CameraInput:
    robot_id: str
    epoch: int
    counter: int
    received_at: float
    payload: bytes
    camera_metadata: dict | None = None
    attitude: dict | None = None
    requested: bool = False
    result: asyncio.Future[CameraAnalysis] | None = None
    metric_result: asyncio.Future[object] | None = None


@dataclass(frozen=True)
class _CachedSceneInference:
    robot_id: str
    epoch: int
    generation: int
    gallery_revision: object
    inferred_at: float
    payload: bytes
    thumbnail: object | None
    raw_result: object


def _is_jpeg_header(payload: bytes) -> bool:
    return len(payload) >= 4 and payload[:2] == b"\xff\xd8"


def _extract_scene_thumbnail(payload: bytes) -> object | None:
    """Decode a compact 64x48 luminance grid for fast spatial scene-change gating."""
    if not _is_jpeg_header(payload):
        return None
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    buf = np.frombuffer(payload, dtype=np.uint8)
    gray = cv2.imdecode(buf, getattr(cv2, "IMREAD_REDUCED_GRAYSCALE_8", cv2.IMREAD_GRAYSCALE))
    if gray is None or gray.size == 0:
        return None
    if gray.shape[0] < SCENE_GRID_HEIGHT or gray.shape[1] < SCENE_GRID_WIDTH:
        full_gray = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
        if full_gray is not None and full_gray.size > 0:
            gray = full_gray
    interp = (
        cv2.INTER_AREA
        if gray.shape[0] >= SCENE_GRID_HEIGHT and gray.shape[1] >= SCENE_GRID_WIDTH
        else cv2.INTER_LINEAR
    )
    return cv2.resize(gray, (SCENE_GRID_WIDTH, SCENE_GRID_HEIGHT), interpolation=interp)


def _evaluate_scene_change(payload: bytes, cached: _CachedSceneInference) -> tuple[bool, object | None]:
    """Return (is_unchanged, current_thumbnail) using whole-frame mean and 16x12 local tile deltas."""
    if payload == cached.payload:
        return True, cached.thumbnail
    thumb = _extract_scene_thumbnail(payload)
    if thumb is None or cached.thumbnail is None:
        return False, thumb
    import numpy as np

    diff = np.abs(thumb.astype(np.int16) - cached.thumbnail.astype(np.int16))
    if float(diff.mean()) >= UNCHANGED_SCENE_MEAN_DIFF_MAX:
        return False, thumb
    tiles = diff.reshape(
        SCENE_GRID_HEIGHT // SCENE_TILE_SIZE,
        SCENE_TILE_SIZE,
        SCENE_GRID_WIDTH // SCENE_TILE_SIZE,
        SCENE_TILE_SIZE,
    ).mean(axis=(1, 3))
    return float(tiles.max()) < UNCHANGED_SCENE_TILE_DIFF_MAX, thumb


CameraObserver = Callable[[CameraAnalysis], object | Awaitable[object]]


class CameraFramePlugin:
    """Process one image at a time without awaiting inference in robot receive.

    There is one waiting preview; newer previews replace it. Requested stills
    retain their own result on this same worker. Synchronous callbacks
    run on one private worker thread, while async callbacks must yield normally.
    This plugin observes images and has no movement or task authority.
    Owners must await aclose() when removing the plugin or shutting down.
    """

    def __init__(
        self,
        gateway: GatewayService,
        consume: CameraFunction | None,
        *,
        observe: CameraObserver | None = None,
        robot_id: str | None = None,
        max_frame_age_s: float = 1.0,
    ) -> None:
        if not math.isfinite(max_frame_age_s) or max_frame_age_s <= 0:
            raise ValueError("max_frame_age_s must be finite and positive")
        self.gateway = gateway
        self.consume = consume
        self.observe = observe
        self.robot_id = robot_id
        self.max_frame_age_s = max_frame_age_s
        self.dropped_frames = 0
        self.stale_frames = 0
        self.errors = 0
        self.received_frames = 0
        self.processed_frames = 0
        self.reused_frames = 0
        self.fresh_results = 0
        self._started_at: float | None = None
        self._last_received_at: float | None = None
        self._last_queue_wait_ms: float | None = None
        self._last_inference_ms: float | None = None
        self._queue: asyncio.Queue[_CameraInput] = asyncio.Queue()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ainekio-camera")
        self._worker: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._closed = False
        self.enabled = consume is not None
        self._generation = 0
        self._latest_analysis: CameraAnalysis | None = None
        self._recent_analyses: deque[CameraAnalysis] = deque(maxlen=MAX_RETAINED_CAMERA_ANALYSES)
        self._scene_cache: dict[str, _CachedSceneInference] = {}
        self._inflight: dict[tuple[str, int, int], _CameraInput] = {}
        self._metric_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ainekio-ground-plane")
        self._metric_queue = asyncio.Queue()
        self._metric_worker = None
        self._ground_plane = None
        self._depth_motion = None
        self._depth_settings = {}
        self._metric_generation = {}
        self._metric_latest = {}
        self._metric_consumers = {}
        self._metric_frames = {}
        self._metric_ready = {}
        self._metric_pre_demand_frame = {}
        self._metric_expired_retries = {}
        self._camera_latest = {}
        gateway.subscribe_frames(self._handle_frame)

    def set_enabled(self, enabled: bool) -> None:
        if enabled and self.consume is None:
            raise ValueError("Camera recognition is not configured")
        if self.enabled == enabled:
            return
        self.enabled = enabled
        self._generation += 1
        self._last_received_at = None
        self._latest_analysis = None
        self._recent_analyses.clear()
        self._scene_cache.clear()
        while not self._queue.empty():
            self._resolve(self._queue.get_nowait(), error="Recognition disabled")
            self._queue.task_done()

    def _frame_input(self, frame: dict[str, object]) -> _CameraInput | None:
        if self._closed or frame.get("frame_type") != CAMERA_JPEG_FRAME_TYPE:
            return
        payload = frame.get("payload")
        robot_id, epoch, counter = frame.get("robot_id"), frame.get("epoch"), frame.get("counter")
        received_at = frame.get("received_at", self.gateway.clock())
        if (
            not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_JPEG_BYTES
            or not isinstance(robot_id, str) or not robot_id
            or (self.robot_id is not None and robot_id != self.robot_id)
            or type(epoch) is not int or epoch < 1
            or type(counter) is not int or not 0 <= counter <= MAX_BINARY_COUNTER
            or type(received_at) not in {int, float} or not math.isfinite(received_at)
        ):
            return
        return self._inflight.get((robot_id, epoch, counter)) or _CameraInput(robot_id, epoch, counter, received_at, payload, camera_metadata=frame.get("camera_metadata"))

    def capture(self, frame: dict[str, object]) -> asyncio.Future[CameraAnalysis] | None:
        """Join this exact still's inference; never take a second picture."""
        if not self.enabled:
            return None
        item = self._frame_input(frame)
        if item is None:
            return None
        item.requested = True
        if (
            item.metric_result is None
            and item.robot_id in self._metric_consumers.values()
            and self._effective_depth_config(item.robot_id).get("mode") == "moge-open3d"
        ):
            item.metric_result = asyncio.get_running_loop().create_future()
            received_iso = (
                datetime.now(timezone.utc) - timedelta(seconds=self.gateway.clock() - item.received_at)
            ).isoformat()
            self._queue_metric(item, received_iso)
        self._submit(item)
        return item.result

    async def _handle_frame(self, frame: dict[str, object]) -> None:
        item = self._frame_input(frame)
        if item is None:
            return
        robot_id, epoch, counter, received_at = item.robot_id, item.epoch, item.counter, item.received_at
        received_iso = (datetime.now(timezone.utc) - timedelta(seconds=self.gateway.clock() - received_at)).isoformat()
        if self._body_current(item):
            self._sync_attitude_history(robot_id)
            self._camera_latest[robot_id] = {"available": True, "source": "gateway-camera",
                "robotId": robot_id, "epoch": epoch, "gatewayInstance": self.gateway.instance_id,
                "referenceId": f"{self.gateway.instance_id}:{robot_id}:{epoch}",
                "frameId": f"ainekio-camera-{self.gateway.instance_id}-{robot_id}-{epoch}-{counter}",
                "frameCounter": counter, "observedAt": received_iso, "clock": "gateway-receipt",
                "receivedAtMonotonic": received_at,
                "expiresAt": (datetime.fromisoformat(received_iso) + timedelta(seconds=self.max_frame_age_s)).isoformat()}
            await self.gateway._publish_event({"t": "locomotion_measurement", "robot_id": robot_id,
                "epoch": epoch, "measurement": {"camera": self.camera_measurement(robot_id)}})
        self._metric_frames[robot_id] = (item, received_iso)
        if robot_id in self._metric_consumers.values():
            self._queue_metric(item, received_iso)
        if not self.enabled:
            return
        self._submit(item)

    def _submit(self, item: _CameraInput) -> None:
        if item.result is not None:
            return
        item.result = asyncio.get_running_loop().create_future()
        previous = self._latest_analysis
        if previous is not None and (previous.robot_id, previous.epoch, previous.counter) == (item.robot_id, item.epoch, item.counter):
            item.result.set_result(previous)
            return
        self._inflight[(item.robot_id, item.epoch, item.counter)] = item
        self.received_frames += 1
        if self._started_at is None:
            self._started_at = self.gateway.clock()
        retained = []
        while not self._queue.empty():
            waiting = self._queue.get_nowait()
            self._queue.task_done()
            if waiting.requested:
                retained.append(waiting)
            else:
                self._resolve(waiting, error="Preview replaced before recognition")
                self.dropped_frames += 1
        for waiting in retained:
            self._queue.put_nowait(waiting)
        self._queue.put_nowait(item)
        if self._worker is None:
            self._worker = asyncio.create_task(self._consume_frames())

    def _resolve(self, frame: _CameraInput, *, result=None, error=None) -> CameraAnalysis:
        analysis = CameraAnalysis(frame.robot_id, frame.epoch, frame.counter,
            frame.received_at, self.gateway.clock(), result, error=error,
            processing=self.metrics(), jpeg=frame.payload)
        if frame.result is not None and not frame.result.done():
            frame.result.set_result(analysis)
        key = (frame.robot_id, frame.epoch, frame.counter)
        if self._inflight.get(key) is frame:
            del self._inflight[key]
        return analysis

    def _body_current(self, frame: _CameraInput) -> bool:
        robot = self.gateway.status()["robots"].get(frame.robot_id)
        return (
            not self._closed and robot is not None
            and robot.get("epoch") == frame.epoch
            and robot.get("connection_state") == "online"
        )

    def _current(self, frame: _CameraInput) -> bool:
        return self.enabled and self._body_current(frame)

    def _fresh(self, frame: _CameraInput) -> bool:
        age = self.gateway.clock() - frame.received_at
        return self._current(frame) and 0 <= age <= self.max_frame_age_s

    async def _call(self, callback: Callable, argument: object) -> object:
        if inspect.iscoroutinefunction(callback):
            result = callback(argument)
        else:
            result = await asyncio.get_running_loop().run_in_executor(self._executor, callback, argument)
        return await result if inspect.isawaitable(result) else result

    def metrics(self) -> dict[str, object]:
        """Host-receipt age and throughput since the first frame, not capture latency."""
        now = self.gateway.clock()
        elapsed = now - self._started_at if self._started_at is not None else 0
        return {"enabled": self.enabled, "maxFrameAgeMs": self.max_frame_age_s * 1000,
            "visionOperations": getattr(self.consume, "vision_operations", lambda: [])(),
            "visionTarget": getattr(self.consume, "vision_target", lambda: None)(),
            "receivedFrames": self.received_frames, "processedFrames": self.processed_frames,
            "reusedFrames": self.reused_frames,
            "freshResults": self.fresh_results, "droppedFrames": self.dropped_frames,
            "staleFrames": self.stale_frames, "errors": self.errors,
            "queueDepth": self._queue.qsize(), "queueWaitMs": self._last_queue_wait_ms,
            "inferenceMs": self._last_inference_ms,
            "observationAgeMs": (now - self._last_received_at) * 1000 if self._last_received_at is not None else None,
            "processedFps": self.processed_frames / elapsed if elapsed > 0 else 0,
            "freshFps": self.fresh_results / elapsed if elapsed > 0 else 0}

    def identity_status(self) -> dict[str, object]:
        status = getattr(self.consume, "status", None)
        return status() if status else {"configured": False}

    def latest_analysis(self, robot_id: str | None = None) -> CameraAnalysis | None:
        """Return the retained image/result pair with its original source time."""
        analysis = self._latest_analysis
        if analysis is not None and analysis.error is None and (robot_id is None or analysis.robot_id == robot_id):
            robot = self.gateway.status()["robots"].get(analysis.robot_id, {})
            if self.enabled and robot.get("epoch") == analysis.epoch and robot.get("connection_state") == "online":
                return analysis
        return None

    def current_analysis(self, robot_id: str | None = None) -> CameraAnalysis | None:
        analysis = self.latest_analysis(robot_id)
        if analysis is not None and 0 <= self.gateway.clock() - analysis.received_at <= self.max_frame_age_s:
            return analysis
        return None

    def analysis_frame_id(self, analysis: CameraAnalysis) -> str:
        return f"ainekio-camera-{self.gateway.instance_id}-{analysis.robot_id}-{analysis.epoch}-{analysis.counter}"

    def analysis_by_frame_id(self, frame_id: str, robot_id: str | None = None) -> CameraAnalysis | None:
        if not isinstance(frame_id, str) or not frame_id.strip():
            return None
        target_id = frame_id.strip()
        robots = self.gateway.status().get("robots", {})
        candidates = list(reversed(self._recent_analyses))
        if self._latest_analysis is not None and all(item is not self._latest_analysis for item in candidates):
            candidates.insert(0, self._latest_analysis)
        for analysis in candidates:
            if analysis.error is not None or analysis.jpeg is None:
                continue
            if robot_id is not None and analysis.robot_id != robot_id:
                continue
            if self.analysis_frame_id(analysis) != target_id:
                continue
            robot = robots.get(analysis.robot_id, {})
            if self.enabled and robot.get("epoch") == analysis.epoch and robot.get("connection_state") == "online":
                return analysis
        return None

    def recognition_status(self) -> dict[str, object]:
        analysis = self.current_analysis()
        return {"configured": self.consume is not None, "maxAgeMs": self.max_frame_age_s * 1000,
            **self.metrics(), "observation": self.analysis_observation(analysis) if analysis else None}

    def analysis_observation(self, analysis: CameraAnalysis) -> dict[str, object]:
        return {
            **analysis.result.message(), "robotId": analysis.robot_id, "epoch": analysis.epoch,
            "gatewayInstance": self.gateway.instance_id, "frameCounter": analysis.counter,
            "ageMs": (self.gateway.clock() - analysis.received_at) * 1000,
        }

    def _metric_owner(self):
        if self._ground_plane is None:
            from .ground_plane import GroundPlane
            self._ground_plane = GroundPlane(self.gateway.instance_id)
        return self._ground_plane

    async def _metric_call(self, operation, *args):
        return await asyncio.get_running_loop().run_in_executor(
            self._metric_executor, lambda: getattr(self._metric_owner(), operation)(*args))

    async def configure_ground_plane(self, robot_id, request):
        frame = self._metric_frames.get(robot_id)
        if frame is not None and self._body_current(frame[0]):
            item, stamp = frame
            await self._metric_call("process", item.robot_id, item.epoch, item.counter,
                item.received_at, item.payload, stamp)
        result = await self._metric_call("calibration", robot_id, request)
        if result.get("measurement") and request.get("operation") != "status":
            measurement = result["measurement"]
            timestamp = measurement.get("observedAt")
            if timestamp:
                measurement["expiresAt"] = (datetime.fromisoformat(timestamp) + timedelta(seconds=self.max_frame_age_s)).isoformat()
            self._metric_latest[robot_id] = measurement
            await self.gateway._publish_event({"t": "locomotion_measurement", "robot_id": robot_id,
                                               "epoch": measurement.get("epoch"), "measurement": measurement})
        return result

    async def restore_ground_plane(self, calibrations):
        await self._metric_call("restore", calibrations)

    async def configure_depth(self, robot_id, request):
        config = depth_settings(request)
        self._metric_generation[robot_id] = self._metric_generation.get(robot_id, 0)+1
        # Serialized with camera inference, while the gateway remains async.
        def update():
            self._depth_settings[robot_id] = config
            if self._depth_motion is not None:
                if any(self._effective_depth_config(robot).get("mode") == "moge-open3d"
                       for robot in self._metric_consumers.values()):
                    self._depth_motion.reset(robot_id)
                else:
                    self._depth_motion.close()
                    self._depth_motion = None
            self._metric_latest.pop(robot_id, None)
        await asyncio.get_running_loop().run_in_executor(self._metric_executor, update)
        self._sync_attitude_history(robot_id)
        self._metric_pre_demand_frame.pop(robot_id, None)
        ready = self._metric_ready.pop(robot_id, None)
        if ready is not None and not ready.done():
            ready.set_result({"available": False, "robotId": robot_id, "reason": "Depth configuration changed"})
        return config

    async def restore_depth(self, configurations):
        self._depth_settings = {robot: depth_settings(config) for robot, config in configurations.items()}
        for robot in self._depth_settings:
            self._sync_attitude_history(robot)

    def _sync_attitude_history(self, robot_id: str | None) -> None:
        if not robot_id:
            return
        configure_history = getattr(self.gateway, "configure_camera_attitude_history", None)
        if not callable(configure_history):
            return
        keep = (
            not self._closed
            and (
                robot_id in self._metric_consumers.values()
                or self._effective_depth_config(robot_id).get("mode") == "moge-open3d"
            )
        )
        configure_history(robot_id, self.max_frame_age_s if keep else 0.0)

    def _effective_depth_config(self, robot_id: str | None) -> dict[str, object]:
        if robot_id and robot_id in self._depth_settings:
            return self._depth_settings[robot_id]
        if robot_id:
            robot = self.gateway.status().get("robots", {}).get(robot_id)
            if isinstance(robot, dict) and robot.get("virtual") is True:
                return virtual_default_depth_settings(str(robot.get("model") or "v2-12servo"))
        return {}

    def _queue_metric(self, frame, timestamp):
        if frame.attitude is None and self._effective_depth_config(frame.robot_id).get("mode") == "moge-open3d":
            frame.attitude = self.gateway.camera_frame_attitude(frame.robot_id, frame.epoch, frame.camera_metadata)
        waiting = []
        while not self._metric_queue.empty():
            waiting.append(self._metric_queue.get_nowait())
        # Each active body keeps its latest frame on the existing metric
        # worker. Another body's preview cannot strand its measurement read.
        for pending in waiting:
            if pending[0].robot_id != frame.robot_id:
                self._metric_queue.put_nowait(pending)
            elif pending[0].metric_result is not None and not pending[0].metric_result.done():
                pending[0].metric_result.set_result(None)
        self._metric_queue.put_nowait((frame, timestamp))
        # Admit replacements before retiring the old queue entries so join()
        # cannot observe a false completed interval during coalescing.
        for _ in waiting:
            self._metric_queue.task_done()
        if self._metric_worker is None:
            self._metric_worker = asyncio.create_task(self._run_metrics())

    async def depth_demand(self, robot_id, consumer_id, enabled, *, wait_for_measurement=True):
        """Register depth use; passive recorders do not wait for inference or unload.

        Cleanup stays on the existing metric executor, after any native inference.
        Navigation keeps the default first-measurement and release completion.
        """
        if not isinstance(consumer_id, str) or not consumer_id or type(enabled) is not bool:
            raise ValueError("Depth demand requires a consumer identifier and boolean enabled")
        had_consumer = robot_id in self._metric_consumers.values()
        previous = self._metric_consumers.get(consumer_id)
        if enabled:
            self._metric_consumers[consumer_id] = robot_id
        else:
            self._metric_consumers.pop(consumer_id, None)
        for robot in {previous, robot_id} - {None}:
            self._sync_attitude_history(robot)
        released_robots = {robot for robot in {previous, robot_id} - {None}
                           if robot not in self._metric_consumers.values()}
        for released in released_robots:
            self._metric_generation[released] = self._metric_generation.get(released, 0) + 1
            self._metric_latest.pop(released, None)
            self._metric_pre_demand_frame.pop(released, None)
            self._metric_expired_retries.pop(released, None)
            ready = self._metric_ready.pop(released, None)
            if ready is not None and not ready.done():
                ready.set_result({"available": False, "reason": "Depth demand released", "robotId": released})
        def release_unused_model():
            if self._depth_motion is not None and not any(
                    self._effective_depth_config(robot).get("mode") == "moge-open3d"
                    for robot in self._metric_consumers.values()):
                self._depth_motion.close()
                self._depth_motion = None
            elif self._depth_motion is not None:
                for released in released_robots:
                    self._depth_motion.reset(released)
        if released_robots:
            release = asyncio.get_running_loop().run_in_executor(self._metric_executor, release_unused_model)
            release.add_done_callback(self._depth_release_finished)
            if wait_for_measurement:
                # Caller cancellation must not cancel queued model/reference release.
                await asyncio.shield(release)
        if not enabled:
            return {"enabled": False}
        measurement = self.locomotion_measurement(robot_id)
        if measurement.get("available"):
            return {"enabled": True, "measurement": measurement}
        frame = self._metric_frames.get(robot_id)
        if frame is None or not self._body_current(frame[0]):
            return {"enabled": True, "measurement": measurement}
        ready = self._metric_ready.get(robot_id)
        if ready is None or ready.done():
            ready = self._metric_ready[robot_id] = asyncio.get_running_loop().create_future()
            self._metric_expired_retries[robot_id] = 0
            if not had_consumer and self._effective_depth_config(robot_id).get("mode") == "moge-open3d":
                self._metric_pre_demand_frame[robot_id] = frame[0]
            self._queue_metric(*frame)
        if not wait_for_measurement:
            return {"enabled": True, "measurement": measurement}
        return {"enabled": True, "measurement": await asyncio.shield(ready)}

    @staticmethod
    def _depth_release_finished(release):
        error = release.exception()
        if error is not None:
            logging.getLogger(__name__).error("Camera depth release failed: %s", error)

    def _process_metric(self, frame, received_iso):
        config = self._effective_depth_config(frame.robot_id)
        if config.get("mode") == "moge-open3d":
            if self._depth_motion is None:
                self._depth_motion = DepthMotion(self.gateway.instance_id)
            return self._depth_motion.process(frame.robot_id, frame.epoch, frame.counter,
                frame.received_at, frame.payload, received_iso, config, attitude=frame.attitude)
        return self._metric_owner().process(frame.robot_id, frame.epoch, frame.counter,
                                             frame.received_at, frame.payload, received_iso)

    def camera_measurement(self, robot_id):
        camera = self._camera_latest.get(robot_id)
        if camera is None:
            return {"available": False, "source": "gateway-camera", "robotId": robot_id,
                "reason": "No camera observation"}
        robot = self.gateway.status().get("robots", {}).get(robot_id, {})
        if self._closed or robot.get("epoch") != camera["epoch"] or robot.get("connection_state") != "online":
            return {**camera, "available": False, "reason": "Camera observation belongs to disconnected body epoch"}
        if not 0 <= self.gateway.clock() - camera["receivedAtMonotonic"] <= self.max_frame_age_s:
            return {**camera, "available": False, "reason": "Camera observation exceeds configured camera freshness"}
        return dict(camera)

    def locomotion_measurement(self, robot_id=None):
        selected = robot_id or self.robot_id
        candidates = self._camera_latest.keys() | self._metric_latest.keys()
        if selected is None and len(candidates) == 1:
            selected = next(iter(candidates))
        camera = self.camera_measurement(selected)
        measurement = self._metric_latest.get(selected)
        if measurement is None:
            return {"available": False, "frameCurrent": False, "reason": "No metric camera observation", "robotId": selected, "camera": camera}
        measurement = {**measurement, "camera": camera}
        robot = self.gateway.status().get("robots", {}).get(selected, {})
        if robot.get("epoch") != measurement.get("epoch") or robot.get("connection_state") != "online":
            return {**measurement, "available": False, "frameCurrent": False, "reason": "Metric observation belongs to disconnected body epoch"}
        if self.gateway.clock() - measurement.get("receivedAtMonotonic", 0) > self.max_frame_age_s:
            return {**measurement, "available": False, "frameCurrent": False, "reason": "Camera observation exceeds configured camera freshness"}
        return {**measurement, "frameCurrent": True}

    def _range_metric(self, frame_id, point, source_frame=None):
        robot = (source_frame or {}).get("robotId")
        if robot is None:
            prefix = f"ainekio-camera-{self.gateway.instance_id}-"
            if isinstance(frame_id, str) and frame_id.startswith(prefix):
                parts = frame_id[len(prefix):].rsplit("-", 2)
                if len(parts) == 3:
                    robot = parts[0]
        if robot is None:
            for candidate, measurement in self._metric_latest.items():
                if measurement.get("frameId") == frame_id:
                    robot = candidate
                    break
        if source_frame is None and isinstance(frame_id, str):
            latest_metric_frame_id = (self._metric_latest.get(robot) or {}).get("frameId") if robot is not None else None
            if latest_metric_frame_id != frame_id:
                retained = self.analysis_by_frame_id(frame_id, robot)
                if retained is not None and retained.jpeg is not None:
                    received_iso = (
                        datetime.now(timezone.utc) - timedelta(seconds=self.gateway.clock() - retained.received_at)
                    ).isoformat()
                    source_frame = {
                        "frameId": frame_id,
                        "robotId": retained.robot_id,
                        "epoch": retained.epoch,
                        "gatewayInstance": self.gateway.instance_id,
                        "frameTimestamp": received_iso,
                        "jpeg": base64.b64encode(retained.jpeg).decode("ascii"),
                    }
                    robot = retained.robot_id
        known_robots = set(self._depth_settings) | set(self._camera_latest) | set(self._metric_latest) | set(self._metric_consumers.values())
        uses_moge = (
            self._effective_depth_config(robot).get("mode") == "moge-open3d"
            if robot is not None
            else any(self._effective_depth_config(candidate).get("mode") == "moge-open3d" for candidate in known_robots)
        )
        if uses_moge:
            if self._depth_motion is None:
                return {"available": False, "reason": "Depth worker has no retained camera frame"}
            return self._depth_motion.range(frame_id, point, source_frame)
        return self._metric_owner().range(frame_id, point, source_frame)

    async def selected_ground_range(self, frame_id, point, source_frame=None):
        result = await asyncio.get_running_loop().run_in_executor(
            self._metric_executor, self._range_metric, frame_id, point, source_frame)
        if not result.get("available"):
            return result
        measurement = self.locomotion_measurement(result.get("robotId"))
        if not (measurement.get("frameCurrent") and (
                measurement.get("available") or (measurement.get("depthSpatial") or {}).get("available"))):
            return {**result, "available": False, "reason": measurement.get("reason")}
        return {**result, "expiresAt": measurement.get("expiresAt")}

    async def _run_metrics(self):
        while True:
            frame, received_iso = await self._metric_queue.get()
            generation = self._metric_generation.get(frame.robot_id, 0)
            try:
                if frame.robot_id not in self._metric_consumers.values():
                    continue
                result = await asyncio.get_running_loop().run_in_executor(
                    self._metric_executor, self._process_metric, frame, received_iso)
                pre_demand_frame = (
                    self._metric_pre_demand_frame.pop(frame.robot_id, None)
                    if self._metric_pre_demand_frame.get(frame.robot_id) is frame
                    else None
                )
                if generation == self._metric_generation.get(frame.robot_id, 0):
                    latest = self._metric_frames.get(frame.robot_id)
                    has_fresh_replacement = (
                        latest is not None
                        and latest[0] is not frame
                        and self._body_current(latest[0])
                        and 0 <= self.gateway.clock() - latest[0].received_at <= self.max_frame_age_s
                    )
                    expired_during_inference = not (
                        0 <= self.gateway.clock() - frame.received_at <= self.max_frame_age_s
                    )
                    if not self._body_current(frame):
                        if has_fresh_replacement:
                            if not any(item is latest[0] for item, _ in self._metric_queue._queue):
                                self._queue_metric(*latest)
                        else:
                            ready = self._metric_ready.pop(frame.robot_id, None)
                            if ready is not None and not ready.done():
                                ready.set_result({"available": False, "robotId": frame.robot_id,
                                    "reason": "Depth observation belongs to disconnected body epoch"})
                    else:
                        result["expiresAt"] = (datetime.fromisoformat(received_iso) + timedelta(seconds=self.max_frame_age_s)).isoformat()
                        self._metric_latest[frame.robot_id] = result
                        retry_expired = expired_during_inference and self._metric_expired_retries.get(frame.robot_id, 0) < 1
                        if has_fresh_replacement and (
                                retry_expired or (pre_demand_frame is frame and not result.get("available"))):
                            if retry_expired:
                                self._metric_expired_retries[frame.robot_id] = self._metric_expired_retries.get(frame.robot_id, 0) + 1
                            if not any(item is latest[0] for item, _ in self._metric_queue._queue):
                                self._queue_metric(*latest)
                        else:
                            self._metric_expired_retries.pop(frame.robot_id, None)
                            ready = self._metric_ready.pop(frame.robot_id, None)
                            if ready is not None and not ready.done():
                                ready.set_result(result)
                        await self.gateway._publish_event({"t": "locomotion_measurement", "robot_id": frame.robot_id,
                            "epoch": frame.epoch, "measurement": {k: v for k, v in result.items() if k != "depthPreview"}})
            except Exception as error:
                failed = {"available": False, "robotId": frame.robot_id, "epoch": frame.epoch,
                    "observedAt": received_iso, "frameTimestamp": received_iso, "reason": str(error),
                    "receivedAtMonotonic": frame.received_at, "frameCounter": frame.counter,
                    "frameId": f"ainekio-camera-{self.gateway.instance_id}-{frame.robot_id}-{frame.epoch}-{frame.counter}"}
                logging.getLogger(__name__).warning("Camera motion measurement failed: %s", error)
                if generation == self._metric_generation.get(frame.robot_id, 0):
                    ready = self._metric_ready.pop(frame.robot_id, None)
                    if ready is not None and not ready.done():
                        ready.set_result(failed)
                if self._body_current(frame) and generation == self._metric_generation.get(frame.robot_id, 0):
                    self._metric_latest[frame.robot_id] = failed
                    await self.gateway._publish_event({"t": "locomotion_measurement", "robot_id": frame.robot_id,
                                                       "epoch": frame.epoch, "measurement": failed})
            finally:
                if frame.metric_result is not None and not frame.metric_result.done():
                    frame.metric_result.set_result(self._metric_latest.get(frame.robot_id))
                self._metric_queue.task_done()

    async def enroll_person(self, payload: dict[str, object]) -> object:
        enroll = getattr(self.consume, "enroll", None)
        if enroll is None:
            raise ValueError("Named-person recognition is not configured")
        result = await self._call(enroll, payload)
        self._scene_cache.clear()
        return result

    async def configure_vision(self, request: dict[str, object]) -> object:
        configure = getattr(self.consume, "configure_vision", None)
        if configure is None:
            raise ValueError("The configured recognition backend does not support target configuration")
        self._generation += 1
        self._latest_analysis = None
        self._scene_cache.clear()
        # Same executor as inference: no concurrent mutation of model prompts.
        try:
            return await self._call(configure, request)
        finally:
            self._generation += 1
            self._latest_analysis = None
            self._scene_cache.clear()

    async def forget_person(self, person_id: str) -> dict[str, object]:
        gallery = getattr(self.consume, "gallery", None)
        if gallery is None:
            raise ValueError("Named-person recognition is not configured")
        await self._call(gallery.forget, person_id)
        self._latest_analysis = None
        self._recent_analyses.clear()
        self._scene_cache.clear()
        return {"ok": True, "people": gallery.list()}

    async def _consume_frames(self) -> None:
        while True:
            frame = await self._queue.get()
            generation = self._generation
            try:
                if not (self._current(frame) if frame.requested else self._fresh(frame)):
                    self.stale_frames += 1
                    self._resolve(frame, error="Camera owner closed" if self._closed else "Recognition source is no longer current")
                    continue
                started_at = self.gateway.clock()
                self._last_queue_wait_ms = (started_at - frame.received_at) * 1000
                gallery_rev = getattr(getattr(self.consume, "gallery", None), "revision", None)
                cached = self._scene_cache.get(frame.robot_id)
                can_reuse = (
                    not frame.requested
                    and cached is not None
                    and cached.epoch == frame.epoch
                    and cached.generation == generation
                    and cached.gallery_revision == gallery_rev
                    and 0 <= frame.received_at - cached.inferred_at < UNCHANGED_SCENE_REVERIFY_S
                )
                unchanged = False
                thumb = None
                thumb_computed = False
                if can_reuse:
                    if frame.payload == cached.payload:
                        unchanged = True
                        thumb = cached.thumbnail
                        thumb_computed = True
                    elif _is_jpeg_header(frame.payload) and cached.thumbnail is not None:
                        unchanged, thumb = await asyncio.get_running_loop().run_in_executor(
                            self._executor, _evaluate_scene_change, frame.payload, cached
                        )
                        thumb_computed = True

                if unchanged:
                    result = cached.raw_result
                    self.reused_frames += 1
                    self._last_inference_ms = (self.gateway.clock() - started_at) * 1000
                else:
                    try:
                        result = await self._call(self.consume, frame.payload)
                    except Exception as error:
                        self.errors += 1
                        self.processed_frames += 1
                        self._scene_cache.pop(frame.robot_id, None)
                        self._last_inference_ms = (self.gateway.clock() - started_at) * 1000
                        reason = f"{type(error).__name__}: {error}"
                        logging.getLogger(__name__).warning("Camera processing failed (%s)", reason)
                        analysis = self._resolve(frame, error=reason)
                        self._latest_analysis = analysis
                        # A timed-out frame is not a fresh observation, but its
                        # failure still belongs to the current connected body.
                        if generation == self._generation and self._current(frame) and self.observe is not None:
                            await self._call(self.observe, analysis)
                        continue
                    self.processed_frames += 1
                    self._last_inference_ms = (self.gateway.clock() - started_at) * 1000

                if generation != self._generation or not (self._current(frame) if frame.requested else self._fresh(frame)):
                    self.stale_frames += 1
                    self._resolve(frame, error="Recognition source changed during analysis")
                    continue
                if not unchanged:
                    if not thumb_computed and _is_jpeg_header(frame.payload):
                        thumb = await asyncio.get_running_loop().run_in_executor(
                            self._executor, _extract_scene_thumbnail, frame.payload
                        )
                    self._scene_cache[frame.robot_id] = _CachedSceneInference(
                        robot_id=frame.robot_id,
                        epoch=frame.epoch,
                        generation=generation,
                        gallery_revision=gallery_rev,
                        inferred_at=frame.received_at,
                        payload=frame.payload,
                        thumbnail=thumb,
                        raw_result=result,
                    )
                finalize = getattr(self.consume, "finalize_frame", None)
                if finalize is not None:
                    result = finalize(result, (frame.robot_id, frame.epoch, generation), frame.counter, frame.received_at)
                if self._fresh(frame):
                    self.fresh_results += 1
                else:
                    self.stale_frames += 1
                self._last_received_at = frame.received_at
                if frame.metric_result is not None and not frame.metric_result.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(frame.metric_result), timeout=5.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
                self._latest_analysis = self._resolve(frame, result=result)
                if self._latest_analysis.error is None and self._latest_analysis.jpeg is not None:
                    self._recent_analyses.append(self._latest_analysis)
                if self.observe is not None:
                    await self._call(self.observe, self._latest_analysis)
            except Exception as error:
                self.errors += 1
                logging.getLogger(__name__).warning("Camera processing failed (%s)", type(error).__name__)
                self._resolve(frame, error=f"{type(error).__name__}: {error}")
            finally:
                if frame.result is not None and not frame.result.done():
                    self._resolve(frame, error="Camera owner closed")
                self._queue.task_done()

    async def aclose(self) -> None:
        if self._close_task is None:
            self._closed = True
            self.gateway.unsubscribe_frames(self._handle_frame)
            self._close_task = asyncio.create_task(self._finish_close())
        await asyncio.shield(self._close_task)

    async def _finish_close(self) -> None:
        configure_history = getattr(self.gateway, "configure_camera_attitude_history", None)
        if callable(configure_history):
            for robot in set(self._metric_consumers.values()):
                configure_history(robot, 0.)
        self._metric_consumers.clear()
        for ready in self._metric_ready.values():
            if not ready.done():
                ready.set_result({"available": False, "reason": "Camera owner closed"})
        self._metric_ready.clear()
        if self._metric_worker is not None:
            self._metric_worker.cancel()
            await asyncio.gather(self._metric_worker, return_exceptions=True)
        def close_depth():
            if self._depth_motion is not None:
                self._depth_motion.close()
        try:
            await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(self._metric_executor, close_depth),
                timeout=5.0,
            )
            await asyncio.wait_for(
                asyncio.to_thread(self._metric_executor.shutdown, wait=True, cancel_futures=True),
                timeout=5.0,
            )
        except TimeoutError:
            self._metric_executor.shutdown(wait=False, cancel_futures=True)
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        while not self._queue.empty():
            self._resolve(self._queue.get_nowait(), error="Camera owner closed")
            self._queue.task_done()
        # Cancellation cannot interrupt native inference already on the thread.
        # Wait for it without blocking the event loop; its result is discarded.
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._executor.shutdown, wait=True, cancel_futures=True),
                timeout=5.0,
            )
        except TimeoutError:
            self._executor.shutdown(wait=False, cancel_futures=True)
