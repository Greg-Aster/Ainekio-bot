"""Integration tests for Tier-2 UtteranceCoarticulator in Body Control."""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from experiments.freestyle.bridge import Bridge
from experiments.freestyle.program import compile_motion
from experiments.freestyle.test_program import FakeGateway, FakeTransport
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.environment_adapter.speech_transport import (
    SPEECH_AUDIO_MAGIC,
    SpeechAudioMessage,
    parse_speech_audio_message,
)
from gateway.server.service import ActionExpiredError, GatewayService


def build_speech_frame(
    *,
    session_id: str = "fixture",
    action_id: str = "speech-1",
    speech_id: str = "utt-speech-1",
    duration_ms: int = 40,
    utterance_id: str | None = None,
    execution_id: str | None = None,
    beat_index: int = 0,
    chunk_index: int = 0,
    chunk_count: int = 1,
) -> bytes:
    pcm = bytes(duration_ms * 32)
    meta: dict[str, object] = {
        "type": "audio.speech",
        "version": 1,
        "sessionId": session_id,
        "actionId": action_id,
        "speechId": speech_id,
        "format": "pcm_s16le",
        "sampleRateHz": 16000,
        "channels": 1,
        "frameBytes": 640,
        "durationMs": duration_ms,
        "pcmBytes": len(pcm),
        "beatIndex": beat_index,
        "chunkIndex": chunk_index,
        "chunkCount": chunk_count,
    }
    if utterance_id is not None:
        meta["utteranceId"] = utterance_id
    if execution_id is not None:
        meta["executionId"] = execution_id
    encoded_meta = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    return SPEECH_AUDIO_MAGIC + struct.pack("<I", len(encoded_meta)) + encoded_meta + pcm


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, payload: str) -> None:
        self.sent.append(payload)


class CoarticulationGateway(FakeGateway):
    instance_id = "fixture-gateway"
    ensure_normal_mode = GatewayService.ensure_normal_mode
    request_motion = GatewayService.request_motion

    def __init__(self) -> None:
        super().__init__()
        self.features.extend(["face_feedback_v1", "motion_curves_v1", "neural_pose_v1"])
        self.motion_systems = {"robot": "freestyle"}
        self.face_commands: list[tuple[float, dict[str, object]]] = []
        self.motion_dispatches: list[float] = []
        self.external_speech: set[tuple[str, str]] = set()
        self.max_action_age_s = 2.0
        self.tts_done_events: dict[int, asyncio.Event] = {}
        self.motion_hold_s = 0.015

    def subscribe_external_speech(self, callback):
        pass

    def subscribe_frames(self, callback):
        pass

    def subscribe_transcripts(self, callback):
        pass

    def set_external_speech(self, robot, owner, active, *, duration_ms=0):
        if active:
            self.external_speech.add((robot, owner))
        else:
            self.external_speech.discard((robot, owner))

    def _connection(self, robot):
        return SimpleNamespace(
            robot_id=robot or "robot",
            mode="normal",
            epoch=1,
            features=("body_commands_v1", "face_feedback_v1", "motion_targets_v1", "neural_pose_v1"),
            pending={},
        )

    def status(self):
        return {
            "robots": {
                "robot": {
                    "connected": True,
                    "connection_state": "online",
                    "epoch": 1,
                    "model": "v2-12servo",
                    "features": list(self.features),
                    "status": {"imu": {"orientation_wxyz": [1.0, 0.0, 0.0, 0.0]}},
                    "capabilities": {"motion": True, "display": True, "speaker": True, "commands": ["wave", "stop"]},
                }
            }
        }

    async def queue_intent(self, name, params=None, *, robot_id=None, received_at=None, on_sequence=None, **_kw):
        now = asyncio.get_running_loop().time()
        if received_at is not None and (now - received_at) > self.max_action_age_s:
            raise ActionExpiredError("stale received_at hit gateway wire")
        self.seq += 1
        if on_sequence is not None:
            guard = on_sequence(self.seq)
            if guard is not None:
                async with guard:
                    pass
        payload = dict(params or {})
        if name == "face":
            self.face_commands.append((now, payload))
        else:
            self.sent.append((name, payload))
        return self.seq

    async def queue_motion_plan(self, frames, **kwargs):
        now = asyncio.get_running_loop().time()
        self.motion_dispatches.append(now)
        return await super().queue_motion_plan(frames, **kwargs)

    async def queue_pose_program(self, segments, *, robot_id=None, received_at=None, on_sequence=None):
        now = asyncio.get_running_loop().time()
        if received_at is not None and (now - received_at) > self.max_action_age_s:
            raise ActionExpiredError("stale received_at hit gateway wire")
        self.seq += 1
        if on_sequence is not None:
            guard = on_sequence(self.seq)
            if guard is not None:
                async with guard:
                    pass
        self.motion_dispatches.append(now)
        self.sent.append(("pose_program", segments))
        return self.seq

    def body_sensor_observation(self, robot):
        from experiments.freestyle.neural_pose.contract import JOINTS
        from experiments.freestyle.neural_pose.goals import STAND_ANGLES_DEG

        return {
            "epoch": 1,
            "joints": {
                j: {
                    "model_deg": STAND_ANGLES_DEG[idx],
                    "filtered_model_deg": STAND_ANGLES_DEG[idx],
                    "commanded_model_deg": STAND_ANGLES_DEG[idx],
                    "velocity_deg_s": 0.0,
                    "feedback_usable": True,
                    "feedback_faults": [],
                }
                for idx, j in enumerate(JOINTS)
            },
            "imu": {
                "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
                "angular_rate_rad_s": [0.0, 0.0, 0.0],
                "acceleration_m_s2": [0.0, 0.0, 9.81],
            },
            "feedback": {
                "device_us": 1_000_000,
                "scan_us": 1000,
                "enabled": True,
                "stalled_joints": [],
                "waiting_joints": 0,
                "health": {"calibrated_mask": 0xFFF, "usable_mask": 0xFFF},
            },
        }

    async def tts_speak(self, frames, *, robot_id=None, received_at=None, on_sequence=None):
        self.seq += 1
        seq = self.seq
        if on_sequence is not None:
            async with on_sequence(seq):
                pass
        done_ev = asyncio.Event()
        self.tts_done_events[seq] = done_ev
        _ = [frame async for frame in frames]
        return seq

    async def wait_terminal(self, seq, **kwargs):
        if seq in self.tts_done_events:
            await self.tts_done_events[seq].wait()
            return {"t": "done", "seq": seq}
        await asyncio.sleep(self.motion_hold_s)
        return {"t": "done", "seq": seq}

    async def estop(self, **kwargs):
        self.seq += 1
        if kwargs.get("on_sequence"):
            guard = kwargs["on_sequence"](self.seq)
            if guard is not None:
                async with guard:
                    pass
        self.sent.append("stop")
        return self.seq


class UtteranceCoarticulatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        loop = asyncio.get_running_loop()
        self.gateway = CoarticulationGateway()
        self.compile_started: list[float] = []

        async def generate(endpoint, request):
            self.compile_started.append(loop.time())
            await asyncio.sleep(0.030)
            return {
                "program": [
                    {
                        "name": "move",
                        "arguments": {
                            "joint": "front_right_shoulder",
                            "angle_deg": 15,
                            "reference": "current",
                            "speed_pct": 60,
                        },
                    }
                ]
            }

        self.bridge = Bridge(self.gateway, FakeTransport(), generate)
        self.gateway.freestyle_motion = self.bridge.submit
        self.gateway.freestyle_result = self.bridge.result
        self.gateway.freestyle_cancel = self.bridge.cancel
        self.adapter = EnvironmentAdapter(
            self.gateway,
            EnvironmentAdapterConfig(
                token="fixture",
                receipt_path=":memory:",
                session_id="fixture",
            ),
            clock=loop.time,
        )
        self.adapter._coarticulator.face_tail_hold_s = 0.040
        self.ws = FakeSocket()
        self.adapter._websocket = self.ws
        self.adapter._bridge_ready = True

    async def asyncTearDown(self) -> None:
        await self.adapter.aclose()
        await self.bridge.close()

    def _register_receipt(self, action: dict[str, object], *, generation: int = 1) -> None:
        if action.get("type") != "speechAudio" and "bodyLease" not in action:
            action["bodyLease"] = {
                "bodyId": "robot",
                "executionId": (
                    (action.get("coarticulation") or {}).get("executionId")  # type: ignore[union-attr]
                    if isinstance(action.get("coarticulation"), dict)
                    else None
                )
                or "fixture-execution",
                "generation": generation,
            }
        self.adapter.receipts.receive(
            action,
            self.adapter._feedback(str(action["id"]), "accepted", "accepted"),
        )

    def test_speech_transport_parses_coarticulation_metadata(self) -> None:
        raw = build_speech_frame(
            utterance_id="exec-1:step:2:beat:1",
            execution_id="exec-1",
            beat_index=1,
            chunk_index=1,
            chunk_count=2,
        )
        parsed = parse_speech_audio_message(raw, expected_session_id="fixture")
        self.assertEqual(parsed.utterance_id, "exec-1:step:2:beat:1")
        self.assertEqual(parsed.execution_id, "exec-1")
        self.assertEqual(parsed.beat_index, 1)
        self.assertEqual(parsed.chunk_index, 1)
        self.assertEqual(parsed.chunk_count, 2)

    async def test_parallel_compile_arms_until_speech_onset_and_sustains_face_across_chunks(self) -> None:
        loop = asyncio.get_running_loop()
        utt_id = "exec-dmv:step:1:beat:0"
        lease = {"bodyId": "robot", "executionId": "exec-dmv", "generation": 1}

        face_action = {
            "id": "face-1",
            "type": "faceExpression",
            "expression": "talk_angry",
            "displayBackground": True,  # Coarticulator must upgrade to foreground (background=False)
            "bodyLease": lease,
            "coarticulation": {
                "utteranceId": utt_id,
                "executionId": "exec-dmv",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 900,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        motion_action = {
            "id": "motion-1",
            "type": "requestMotion",
            "description": "Wave paw angrily",
            "bodyLease": lease,
            "coarticulation": {
                "utteranceId": utt_id,
                "executionId": "exec-dmv",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 900,
                "sustainFaceUntilSpeechEnd": True,
                "hasExplicitFace": True,
            },
        }
        self._register_receipt(face_action)
        self._register_receipt(motion_action)

        # Tighten max_action_age_s so a stale pre-hold timestamp would fail if not restamped!
        self.gateway.max_action_age_s = 0.060
        t0 = loop.time()
        face_task = asyncio.create_task(self.adapter.handle_action(face_action, received_at=t0))
        motion_task = asyncio.create_task(self.adapter.handle_action(motion_action, received_at=t0))

        # :8794 generator compiles immediately in parallel BEFORE speech arrives!
        await asyncio.sleep(0.050)
        self.assertEqual(len(self.compile_started), 1)
        self.assertEqual(self.gateway.face_commands, [], "Face must wait while armed before speech_onset")
        self.assertEqual(self.gateway.motion_dispatches, [], "Pose must wait while armed before speech_onset")

        # Chunk 0 arrives at +110 ms (> 60 ms max_action_age_s, proving dispatch_at restamp!)
        await asyncio.sleep(0.060)
        chunk0 = SpeechAudioMessage(
            session_id="fixture",
            action_id="spk-c0",
            speech_id="spk-0",
            duration_ms=20,
            pcm=bytes(640),
            utterance_id=utt_id,
            execution_id="exec-dmv",
            beat_index=0,
            chunk_index=0,
            chunk_count=2,
        )
        self._register_receipt({"id": "spk-c0", "type": "speechAudio"})
        t_onset = loop.time()
        spk0_task = asyncio.create_task(self.adapter._process_speech_audio(chunk0))

        for _ in range(50):
            if self.gateway.face_commands and self.gateway.motion_dispatches:
                break
            await asyncio.sleep(0.002)

        self.assertEqual(len(self.gateway.face_commands), 1)
        self.assertEqual(len(self.gateway.motion_dispatches), 1)
        face_t, face_wire = self.gateway.face_commands[0]
        motion_t = self.gateway.motion_dispatches[0]
        self.assertLess(abs(face_t - t_onset), 0.035)
        self.assertLess(abs(motion_t - t_onset), 0.035)
        self.assertIs(face_wire.get("background"), False, "Conversational face must use foreground layer")
        self.assertEqual(face_wire.get("timeout_ms"), 15000)
        sustained_token = face_wire["token"]

        face_res, motion_res = await asyncio.gather(face_task, motion_task)
        self.assertEqual(face_res["type"], "completed")
        self.assertEqual(face_res["data"]["coarticulation"]["trigger"], "speech_onset")
        self.assertEqual(motion_res["type"], "completed")
        self.assertEqual(motion_res["data"]["coarticulation"]["trigger"], "speech_onset")

        # Finish chunk 0: face MUST remain sustained (no release yet because chunk_count == 2!)
        for ev in self.gateway.tts_done_events.values():
            ev.set()
        await spk0_task
        await asyncio.sleep(0.060)
        releases_after_c0 = [cmd for _, cmd in self.gateway.face_commands if cmd.get("release") is True]
        self.assertEqual(releases_after_c0, [], "Multi-chunk utterance must sustain face across chunk gap")

        # Chunk 1 arrives -> renews 15s timeout_ms and releases +40ms after chunk 1 completes
        chunk1 = SpeechAudioMessage(
            session_id="fixture",
            action_id="spk-c1",
            speech_id="spk-1",
            duration_ms=20,
            pcm=bytes(640),
            utterance_id=utt_id,
            execution_id="exec-dmv",
            beat_index=0,
            chunk_index=1,
            chunk_count=2,
        )
        self._register_receipt({"id": "spk-c1", "type": "speechAudio"})
        spk1_task = asyncio.create_task(self.adapter._process_speech_audio(chunk1))
        await asyncio.sleep(0.015)
        for ev in self.gateway.tts_done_events.values():
            ev.set()
        await spk1_task

        # Wait past tail hold (40 ms)
        await asyncio.sleep(0.065)
        releases = [cmd for _, cmd in self.gateway.face_commands if cmd.get("release") is True]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0]["token"], sustained_token)
        self.assertEqual(releases[0]["if_token"], sustained_token)

    async def test_fail_open_lease_fires_motion_when_tts_is_slow_or_dropped(self) -> None:
        utt_id = "exec-timeout:step:1:beat:0"
        motion_action = {
            "id": "motion-timeout",
            "type": "requestMotion",
            "description": "Nod once",
            "coarticulation": {
                "utteranceId": utt_id,
                "executionId": "exec-timeout",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 90,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        self._register_receipt(motion_action)
        res = await self.adapter.handle_action(motion_action)
        self.assertEqual(res["type"], "completed")
        self.assertEqual(res["data"]["coarticulation"]["trigger"], "lease_timeout")
        self.assertEqual(len(self.gateway.motion_dispatches), 1)

    async def test_preset_wave_suppresses_trailing_stand_reset_and_explicit_dsl_end_face_is_preserved(self) -> None:
        # 1. Preset wave with sustainFaceUntilSpeechEnd omits trailing stand face reset
        utt_wave = "exec-wave:step:1:beat:0"
        self.adapter._handle_external_speech(
            {
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": "fixture",
                "active": True,
                "utteranceId": utt_wave,
                "executionId": "exec-wave",
                "durationMs": 2000,
            },
            self.ws,
        )
        wave_action = {
            "id": "wave-preset",
            "type": "requestMotion",
            "intent": {"preset": "wave"},
            "coarticulation": {
                "utteranceId": utt_wave,
                "executionId": "exec-wave",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 200,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        self._register_receipt(wave_action)
        res_wave = await self.adapter.handle_action(wave_action)
        self.assertEqual(res_wave["type"], "completed")
        submitted_exprs = [cmd.get("expr") for _, cmd in self.gateway.face_commands if "expr" in cmd]
        self.assertEqual(submitted_exprs, ["wave"], "Synthetic trailing face('stand') must be omitted while sustaining")
        releases_mid_speech = [cmd for _, cmd in self.gateway.face_commands if cmd.get("release") is True]
        self.assertEqual(releases_mid_speech, [], "Freestyle must transfer face lease while external speech is active")

        # End Browser external speech -> releases after tail hold
        self.adapter._handle_external_speech(
            {
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": "fixture",
                "active": False,
                "utteranceId": utt_wave,
                "executionId": "exec-wave",
            },
            self.ws,
        )
        await asyncio.sleep(0.060)
        self.assertEqual(len([cmd for _, cmd in self.gateway.face_commands if cmd.get("release") is True]), 1)

        # 2. Explicit end-of-DSL `(face wink)` authored by model IS preserved and sustained!
        self.gateway.face_commands.clear()
        utt_dsl = "exec-dsl:step:1:beat:0"
        self.adapter._handle_external_speech(
            {
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": "fixture",
                "active": True,
                "utteranceId": utt_dsl,
                "executionId": "exec-dsl",
                "durationMs": 2000,
            },
            self.ws,
        )
        dsl_action = {
            "id": "dsl-end-face",
            "type": "requestMotion",
            "dsl": "face angry; wave fr n=1; face cute",
            "coarticulation": {
                "utteranceId": utt_dsl,
                "executionId": "exec-dsl",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 200,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        self._register_receipt(dsl_action, generation=2)
        res_dsl = await self.adapter.handle_action(dsl_action)
        self.assertEqual(res_dsl["type"], "completed")
        dsl_exprs = [cmd.get("expr") for _, cmd in self.gateway.face_commands if "expr" in cmd]
        self.assertEqual(dsl_exprs, ["angry", "cute"])
        self.assertEqual([cmd for _, cmd in self.gateway.face_commands if cmd.get("release") is True], [])

    async def test_multibeat_and_trailing_post_speech_gesture_serialize_in_order(self) -> None:
        utt0 = "exec-multi:step:1:beat:0"
        utt1 = "exec-multi:step:1:beat:1"
        utt2 = "exec-multi:step:1:beat:2"

        beat0_motion = {
            "id": "beat0-sigh",
            "type": "requestMotion",
            "intent": {"preset": "shrug", "face": "bored"},
            "coarticulation": {
                "utteranceId": utt0,
                "executionId": "exec-multi",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 500,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        beat1_motion = {
            "id": "beat1-wave",
            "type": "requestMotion",
            "intent": {"preset": "wave", "face": "angry"},
            "coarticulation": {
                "utteranceId": utt1,
                "executionId": "exec-multi",
                "beatIndex": 1,
                "afterUtteranceId": utt0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 500,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        beat2_trailing = {
            "id": "beat2-turn-away",
            "type": "requestMotion",
            "intent": {"preset": "orient", "yaw_deg": -15.0},
            "coarticulation": {
                "utteranceId": utt2,
                "executionId": "exec-multi",
                "beatIndex": 2,
                "afterUtteranceId": utt1,
                "syncOn": "immediate",
                "armTimeoutMs": 0,
                "sustainFaceUntilSpeechEnd": False,
            },
        }
        for act in (beat0_motion, beat1_motion, beat2_trailing):
            self._register_receipt(act)

        # Dispatch out of order (Beat 2 and Beat 1 arrive before Beat 0) to verify afterUtteranceId ordering!
        t2 = asyncio.create_task(self.adapter.handle_action(beat2_trailing))
        t1 = asyncio.create_task(self.adapter.handle_action(beat1_motion))
        t0 = asyncio.create_task(self.adapter.handle_action(beat0_motion))

        await asyncio.sleep(0.030)
        self.assertEqual(self.gateway.motion_dispatches, [], "No beat should actuate before Beat 0 speech onset")

        # Start Beat 0 speech -> only Beat 0 actuates
        self.adapter._handle_external_speech(
            {"type": "environment.external_speech", "version": 1, "sessionId": "fixture", "active": True, "utteranceId": utt0, "executionId": "exec-multi"},
            self.ws,
        )
        await t0
        self.assertEqual(len(self.gateway.motion_dispatches), 1)
        self.assertFalse(t1.done(), "Beat 1 must remain queued while Beat 0 speech is still playing")
        self.assertFalse(t2.done(), "Trailing Beat 2 must remain queued behind Beat 1")

        # Finish Beat 0 speech -> Beat 1 arms on Beat 1 speech onset
        self.adapter._handle_external_speech(
            {"type": "environment.external_speech", "version": 1, "sessionId": "fixture", "active": False, "utteranceId": utt0, "executionId": "exec-multi"},
            self.ws,
        )
        await asyncio.sleep(0.025)
        self.assertFalse(t1.done(), "Beat 1 is now armed awaiting Beat 1 speech_onset")

        # Start Beat 1 speech -> Beat 1 actuates; Beat 2 still waits for Beat 1 speech end!
        self.adapter._handle_external_speech(
            {"type": "environment.external_speech", "version": 1, "sessionId": "fixture", "active": True, "utteranceId": utt1, "executionId": "exec-multi"},
            self.ws,
        )
        await t1
        self.assertFalse(t2.done(), "Trailing post-speech Beat 2 must wait until Beat 1 speech finishes")

        # End Beat 1 speech -> Trailing Beat 2 (`syncOn: immediate`) fires immediately!
        self.adapter._handle_external_speech(
            {"type": "environment.external_speech", "version": 1, "sessionId": "fixture", "active": False, "utteranceId": utt1, "executionId": "exec-multi"},
            self.ws,
        )
        res2 = await asyncio.wait_for(t2, timeout=0.5)
        self.assertEqual(res2["type"], "completed")
        self.assertEqual(res2["data"]["coarticulation"]["trigger"], "immediate")

    async def test_barge_in_cancel_scope_aborts_armed_beats_and_releases_sustained_face(self) -> None:
        utt0 = "exec-barge:step:1:beat:0"
        utt1 = "exec-barge:step:1:beat:1"
        lease = {"bodyId": "robot", "executionId": "exec-barge", "generation": 1}

        face0 = {
            "id": "barge-face0",
            "type": "faceExpression",
            "expression": "excited",
            "bodyLease": lease,
            "coarticulation": {
                "utteranceId": utt0,
                "executionId": "exec-barge",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 900,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        motion1 = {
            "id": "barge-motion1",
            "type": "requestMotion",
            "description": "Queued second beat gesture",
            "bodyLease": lease,
            "coarticulation": {
                "utteranceId": utt1,
                "executionId": "exec-barge",
                "beatIndex": 1,
                "afterUtteranceId": utt0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 900,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        self._register_receipt(face0)
        self._register_receipt(motion1)

        # Start Beat 0 speech so face0 is sustaining on LCD, while motion1 is queued
        self.adapter._handle_external_speech(
            {"type": "environment.external_speech", "version": 1, "sessionId": "fixture", "active": True, "utteranceId": utt0, "executionId": "exec-barge"},
            self.ws,
        )
        res_face0 = await self.adapter.handle_action(face0)
        self.assertEqual(res_face0["type"], "completed")
        t_motion1 = asyncio.create_task(self.adapter.handle_action(motion1))
        await asyncio.sleep(0.040)

        # Trigger execution-wide barge-in cancellation
        self.adapter._coarticulator.cancel_scope("robot", execution_id="exec-barge")
        res_motion1 = await asyncio.wait_for(t_motion1, timeout=0.5)
        self.assertEqual(res_motion1["type"], "cancelled")
        self.assertEqual(self.gateway.motion_dispatches, [], "Queued Beat 1 must never actuate after barge-in")
        await asyncio.sleep(0.015)
        releases = [cmd for _, cmd in self.gateway.face_commands if cmd.get("release") is True]
        self.assertEqual(len(releases), 1, "Sustained face must release immediately on barge-in")

    async def _wait_for_tts_started(self, expected_count: int = 1) -> None:
        for _ in range(100):
            if len(self.gateway.tts_done_events) >= expected_count:
                return
            await asyncio.sleep(0.005)
        self.fail(f"Expected {expected_count} active tts_speak stream(s), got {len(self.gateway.tts_done_events)}")

    async def test_synthesis_expect_holds_post_speech_and_cospeech_motions_across_1_6s_kokoro_render(self) -> None:
        utt_speech = "exec-lincoln:step:2:beat:0"
        utt_arm2 = "exec-lincoln:step:2:beat:1"

        # Pre-register synthesis expectation (Kokoro render > 1.5 s, exceeding 1.2 s placeholder & 900 ms arm timeout)
        self.adapter._coarticulator.notify_speech_pending(
            "robot",
            1,
            utterance_id=utt_speech,
            execution_id="exec-lincoln",
            beat_index=0,
            synth_lease_s=5.0,
        )

        cospeech_face = {
            "id": "lincoln-face",
            "type": "faceExpression",
            "expression": "talk",
            "coarticulation": {
                "utteranceId": utt_speech,
                "executionId": "exec-lincoln",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 900,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        arm2_motion = {
            "id": "lincoln-arm2",
            "type": "requestMotion",
            "description": "Raise second arm",
            "coarticulation": {
                "utteranceId": utt_arm2,
                "executionId": "exec-lincoln",
                "beatIndex": 1,
                "afterUtteranceId": utt_speech,
                "syncOn": "immediate",
                "armTimeoutMs": 0,
                "sustainFaceUntilSpeechEnd": False,
            },
        }
        self._register_receipt(cospeech_face)
        self._register_receipt(arm2_motion)

        t_face = asyncio.create_task(self.adapter.handle_action(cospeech_face))
        t_arm2 = asyncio.create_task(self.adapter.handle_action(arm2_motion))

        # Wait 1.60 s (> 1.5 s): neither co-speech face nor post-speech Arm 2 may fire prematurely!
        await asyncio.sleep(1.60)
        self.assertEqual(self.gateway.face_commands, [], "Co-speech face must wait for speech_onset during >1.5s synthesis")
        self.assertEqual(self.gateway.motion_dispatches, [], "Post-speech Arm 2 must not fire during >1.5s Kokoro synthesis")
        self.assertFalse(t_arm2.done())

        # Speech audio arrives at +1.60 s -> co-speech face fires immediately; Arm 2 still waits for speech_finished!
        chunk0 = SpeechAudioMessage(
            session_id="fixture",
            action_id="lincoln-c0",
            speech_id="lincoln-s0",
            duration_ms=200,
            pcm=bytes(640),
            utterance_id=utt_speech,
            execution_id="exec-lincoln",
            beat_index=0,
            chunk_index=0,
            chunk_count=1,
        )
        self._register_receipt({"id": "lincoln-c0", "type": "speechAudio"})
        spk_task = asyncio.create_task(self.adapter._process_speech_audio(chunk0))
        await self._wait_for_tts_started(1)

        res_face = await asyncio.wait_for(t_face, timeout=0.5)
        self.assertEqual(res_face["type"], "completed")
        self.assertEqual(res_face["data"]["coarticulation"]["trigger"], "speech_onset")
        self.assertEqual(self.gateway.motion_dispatches, [], "Arm 2 must remain held while Lincoln speech plays")

        for ev in self.gateway.tts_done_events.values():
            ev.set()
        await asyncio.wait_for(spk_task, timeout=0.5)

        res_arm2 = await asyncio.wait_for(t_arm2, timeout=0.5)
        self.assertEqual(res_arm2["type"], "completed")
        self.assertEqual(res_arm2["data"]["coarticulation"]["trigger"], "immediate")
        self.assertEqual(len(self.gateway.motion_dispatches), 1)

    async def test_20s_multichunk_speech_extends_serialization_watchdog_and_fails_open_on_stall(self) -> None:
        # 1) Verify exact 20s (2 x 10,000 ms) deadline math with default 3.0s grace (> 12s ceiling)
        now_box = [100.0]
        from gateway.environment_adapter.coarticulator import UtteranceCoarticulator

        async def _noop_release(*_a):
            return None

        async def _noop_renew(*_a):
            return None

        math_coart = UtteranceCoarticulator(
            clock=lambda: now_box[0],
            release_face=_noop_release,
            renew_face=_noop_renew,
        )
        try:
            env20 = math_coart.notify_speech_onset(
                "robot",
                1,
                utterance_id="exec-math:step:2:beat:0",
                execution_id="exec-math",
                chunk_index=0,
                chunk_count=2,
                duration_ms=10_000,
            )
            assert env20 is not None
            self.assertAlmostEqual(env20.watchdog_deadline or 0.0, 113.0, places=3)
            now_box[0] = 110.0
            math_coart.notify_speech_chunk_end(
                "robot",
                1,
                utterance_id="exec-math:step:2:beat:0",
                execution_id="exec-math",
                chunk_index=0,
                chunk_count=2,
            )
            self.assertFalse(env20.serialization_done, "20s speech must remain active after chunk 0 (10s)")
            math_coart.notify_speech_onset(
                "robot",
                1,
                utterance_id="exec-math:step:2:beat:0",
                execution_id="exec-math",
                chunk_index=1,
                chunk_count=2,
                duration_ms=10_000,
            )
            self.assertAlmostEqual(env20.watchdog_deadline or 0.0, 123.0, places=3)
            now_box[0] = 120.0
            math_coart.notify_speech_chunk_end(
                "robot",
                1,
                utterance_id="exec-math:step:2:beat:0",
                execution_id="exec-math",
                chunk_index=1,
                chunk_count=2,
            )
            self.assertTrue(env20.serialization_done, "20s speech retires cleanly when final chunk ends at 20s")
        finally:
            await math_coart.aclose()

        # 2) Live asyncio execution across 2 chunks exceeding max_beat_serialization_s (0.12s):
        utt_speech = "exec-20s:step:2:beat:0"
        utt_arm2 = "exec-20s:step:2:beat:1"
        self.adapter._coarticulator.max_beat_serialization_s = 0.12
        self.adapter._coarticulator.playback_watchdog_grace_s = 0.12

        self.adapter._coarticulator.notify_speech_pending(
            "robot",
            1,
            utterance_id=utt_speech,
            execution_id="exec-20s",
            beat_index=0,
            synth_lease_s=1.0,
        )
        arm2 = {
            "id": "arm2-after-long-speech",
            "type": "requestMotion",
            "description": "Raise second arm after speech",
            "coarticulation": {
                "utteranceId": utt_arm2,
                "executionId": "exec-20s",
                "beatIndex": 1,
                "afterUtteranceId": utt_speech,
                "syncOn": "immediate",
                "armTimeoutMs": 0,
                "sustainFaceUntilSpeechEnd": False,
            },
        }
        self._register_receipt(arm2)
        t_arm2 = asyncio.create_task(self.adapter.handle_action(arm2))

        c0 = SpeechAudioMessage(
            session_id="fixture",
            action_id="long-c0",
            speech_id="long-s0",
            duration_ms=180,
            pcm=bytes(640),
            utterance_id=utt_speech,
            execution_id="exec-20s",
            beat_index=0,
            chunk_index=0,
            chunk_count=2,
        )
        self._register_receipt({"id": "long-c0", "type": "speechAudio"})
        t_c0 = asyncio.create_task(self.adapter._process_speech_audio(c0))
        await self._wait_for_tts_started(1)
        await asyncio.sleep(0.18)
        self.assertEqual(self.gateway.motion_dispatches, [], "Chunk 0 durationMs must extend past 0.12s ceiling")
        for ev in self.gateway.tts_done_events.values():
            ev.set()
        await asyncio.wait_for(t_c0, timeout=0.5)

        c1 = SpeechAudioMessage(
            session_id="fixture",
            action_id="long-c1",
            speech_id="long-s1",
            duration_ms=180,
            pcm=bytes(640),
            utterance_id=utt_speech,
            execution_id="exec-20s",
            beat_index=0,
            chunk_index=1,
            chunk_count=2,
        )
        self._register_receipt({"id": "long-c1", "type": "speechAudio"})
        self.gateway.tts_done_events.clear()
        t_c1 = asyncio.create_task(self.adapter._process_speech_audio(c1))
        await self._wait_for_tts_started(1)
        await asyncio.sleep(0.18)
        self.assertEqual(self.gateway.motion_dispatches, [], "Chunk 1 durationMs must hold Arm 2 at 0.36s (>3x ceiling)")
        for ev in self.gateway.tts_done_events.values():
            ev.set()
        await asyncio.wait_for(t_c1, timeout=2.0)

        res_arm2 = await asyncio.wait_for(t_arm2, timeout=2.0)
        self.assertEqual(res_arm2["type"], "completed")

        # 3) Verify stalled playback fails open at chunk_duration_s + grace without deadlocking successor motion!
        utt_stall = "exec-stall:step:1:beat:0"
        utt_after_stall = "exec-stall:step:1:beat:1"
        self.adapter._handle_external_speech(
            {
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": "fixture",
                "active": True,
                "utteranceId": utt_stall,
                "executionId": "exec-stall",
                "durationMs": 60,
            },
            self.ws,
        )
        after_stall = {
            "id": "motion-after-stall",
            "type": "requestMotion",
            "description": "Raise arm after stalled speech",
            "coarticulation": {
                "utteranceId": utt_after_stall,
                "executionId": "exec-stall",
                "beatIndex": 1,
                "afterUtteranceId": utt_stall,
                "syncOn": "immediate",
                "armTimeoutMs": 0,
                "sustainFaceUntilSpeechEnd": False,
            },
        }
        self._register_receipt(after_stall, generation=2)
        res_after_stall = await asyncio.wait_for(self.adapter.handle_action(after_stall), timeout=2.0)
        self.assertEqual(res_after_stall["type"], "completed")

    async def test_muted_or_failed_tts_cancel_fail_open_unblocks_cospeech_and_post_speech_motions(self) -> None:
        utt0 = "exec-muted:step:1:beat:0"
        utt1 = "exec-muted:step:1:beat:1"

        # Pre-register synthesis expectation via WebSocket schema, then fail-open cancel (muted / TTS error)
        self.adapter._coarticulator.notify_speech_pending(
            "robot",
            1,
            utterance_id=utt0,
            execution_id="exec-muted",
            beat_index=0,
            synth_lease_s=10.0,
        )
        cospeech_motion = {
            "id": "muted-cospeech",
            "type": "requestMotion",
            "description": "Wave right arm",
            "coarticulation": {
                "utteranceId": utt0,
                "executionId": "exec-muted",
                "beatIndex": 0,
                "syncOn": "speech_onset",
                "armTimeoutMs": 900,
                "sustainFaceUntilSpeechEnd": True,
            },
        }
        trailing_motion = {
            "id": "muted-trailing",
            "type": "requestMotion",
            "description": "Wave left arm",
            "coarticulation": {
                "utteranceId": utt1,
                "executionId": "exec-muted",
                "beatIndex": 1,
                "afterUtteranceId": utt0,
                "syncOn": "immediate",
                "armTimeoutMs": 0,
                "sustainFaceUntilSpeechEnd": False,
            },
        }
        self._register_receipt(cospeech_motion)
        self._register_receipt(trailing_motion)

        t0 = asyncio.create_task(self.adapter.handle_action(cospeech_motion))
        t1 = asyncio.create_task(self.adapter.handle_action(trailing_motion))
        await asyncio.sleep(0.030)
        self.assertEqual(self.gateway.motion_dispatches, [])

        # Release speech expectation (failOpen: True) -> both motions execute sequentially without waiting 10s!
        self.adapter._coarticulator.release_speech_expectation(
            "robot",
            execution_id="exec-muted",
            utterance_id=utt0,
        )
        r0, r1 = await asyncio.wait_for(asyncio.gather(t0, t1), timeout=0.6)
        self.assertEqual(r0["type"], "completed")
        self.assertEqual(r0["data"]["coarticulation"]["trigger"], "lease_timeout")
        self.assertEqual(r1["type"], "completed")
        self.assertEqual(r1["data"]["coarticulation"]["trigger"], "immediate")
        self.assertEqual(len(self.gateway.motion_dispatches), 2)

        # Also exercise the exact /environment WebSocket JSON wire handlers (expect + cancel failOpen=True)
        # and verify locomotion `move` intents honor `afterUtteranceId` barriers.
        class OneShotBridgeSocket(FakeSocket):
            def __init__(self, payloads: list[dict[str, object]]) -> None:
                super().__init__()
                self._q: asyncio.Queue[str | None] = asyncio.Queue()
                for p in payloads:
                    self._q.put_nowait(json.dumps(p))

            def push(self, p: dict[str, object]) -> None:
                self._q.put_nowait(json.dumps(p))

            def close_stream(self) -> None:
                self._q.put_nowait(None)

            def __aiter__(self):
                return self

            async def __anext__(self) -> str:
                nxt = await self._q.get()
                if nxt is None:
                    raise StopAsyncIteration
                return nxt

        self.gateway.features.extend(["locomotion_v1", "command_deadline_v1"])
        ws_stream = OneShotBridgeSocket([
            {
                "type": "environment.coarticulation.expect",
                "version": 1,
                "sessionId": "fixture",
                "utteranceId": "exec-wire:step:1:beat:0",
                "executionId": "exec-wire",
                "beatIndex": 0,
                "synthLeaseMs": 8000,
            }
        ])
        self.adapter._websocket = ws_stream
        recv_task = asyncio.create_task(self.adapter._receive_messages(ws_stream))
        try:
            await asyncio.sleep(0.020)
            move_after_speech = {
                "id": "move-after-wire-speech",
                "type": "move",
                "direction": "forward",
                "continuous": True,
                "locomotionGoal": {"kind": "visual", "target": "chair", "completionCriteria": "Near the chair"},
                "coarticulation": {
                    "utteranceId": "exec-wire:step:1:beat:1",
                    "executionId": "exec-wire",
                    "beatIndex": 1,
                    "afterUtteranceId": "exec-wire:step:1:beat:0",
                    "syncOn": "immediate",
                    "armTimeoutMs": 0,
                    "sustainFaceUntilSpeechEnd": False,
                },
            }
            self._register_receipt(move_after_speech, generation=2)
            t_move = asyncio.create_task(self.adapter.handle_action(move_after_speech))
            await asyncio.sleep(0.040)
            self.assertFalse(t_move.done(), "Locomotion move must wait behind expected speech")
            ws_stream.push({
                "type": "environment.coarticulation.cancel",
                "version": 1,
                "sessionId": "fixture",
                "utteranceId": "exec-wire:step:1:beat:0",
                "executionId": "exec-wire",
                "failOpen": True,
            })
            res_move = await asyncio.wait_for(t_move, timeout=0.6)
            self.assertEqual(res_move["type"], "completed")
            self.assertEqual(res_move["data"]["coarticulation"]["trigger"], "immediate")
        finally:
            ws_stream.close_stream()
            await asyncio.wait_for(recv_task, timeout=0.5)


if __name__ == "__main__":
    unittest.main()
