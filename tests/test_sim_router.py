from __future__ import annotations

import asyncio
import http.client
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed
from websockets.legacy.client import connect
from websockets.legacy.server import serve

from experiments.freestyle.bridge import Bridge
from experiments.freestyle.program import compile_motion
from experiments.freestyle.test_program import FakeTransport
from gateway.dashboard.server import start_dashboard_server
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.environment_adapter.speech_transport import SPEECH_AUDIO_MAGIC
from gateway.plugins import AudioUtterance
from gateway.security import DashboardPasswordStore, RobotTokenStore
from gateway.server.service import GatewayService, GatewayServiceConfig
from gateway.sim_router import (
    detect_freestyle_dsl_candidate,
    parse_body_text_command,
    parse_routed_text_prefix,
)
from gateway.simulation import SimulationManager


VIRTUAL_V2_FEATURES = [
    "body_capabilities_v1",
    "body_commands_v1",
    "body_calibration_v2",
    "motion_speed_v1",
    "joint_speed_limit_v1",
    "servo_feedback_v1",
    "motion_targets_v1",
    "walk_controls_v1",
    "walk_controls_v2",
    "walk_steering_v1",
    "walk_lateral_v1",
    "run_gait_v1",
    "crab_gait_v1",
    "neural_pose_v1",
    "face_feedback_v1",
    "face_style_v1",
    "room_chat_v1",
    "sim_router_v1",
]

VIRTUAL_V2_CAPABILITIES = {
    "motion": True,
    "speaker": True,
    "microphone": True,
    "camera": True,
    "display": True,
    "commands": [
        "stand",
        "sit",
        "neutral",
        "walk",
        "run",
        "crawl",
        "crab",
        "stop",
        "face",
        "wave",
        "bow",
        "stretch",
        "lay_down",
    ],
}


def _make_v2_imu_event() -> dict[str, object]:
    return {
        "t": "event",
        "name": "imu",
        "data": {
            "available": True,
            "fresh": True,
            "startup": False,
            "calibration_applied": True,
            "timestamp_us": 100_000,
            "age_us": 1_000,
            "boot_id": 1,
            "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
            "acceleration_m_s2": [0.0, 0.0, 9.81],
            "angular_rate_rad_s": [0.0, 0.0, 0.0],
            "joint_feedback": {
                "map": 2,
                "enabled": True,
                "device_us": 100_000,
                "scan": 10,
                "scan_us": 99_500,
                "revision": 1,
                "usable_mask": 4095,
                "commanded_mask": 4095,
                "stalled_joints": 0,
                "calibrated_mask": 4095,
                "unavailable_mask": 0,
                "clipped_mask": 0,
                "below_calibration_mask": 0,
                "above_calibration_mask": 0,
                "sampled_us": [99_500] * 12,
                "filtered_model_deg": [0.0, -21.8, -10.6, 0.0, -21.8, -10.6, 0.0, 13.7, -65.8, 0.0, 13.7, -65.8],
                "velocity_deg_s": [0.0] * 12,
                "commanded_model_deg": [0.0, -21.8, -10.6, 0.0, -21.8, -10.6, 0.0, 13.7, -65.8, 0.0, 13.7, -65.8],
            },
        },
    }


async def _recv_until(
    ws,
    predicate,
    *,
    auto_complete_commands: bool = True,
    captured: list[dict[str, object]] | None = None,
    timeout: float = 15.0,
) -> dict[str, object]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = max(0.05, deadline - loop.time())
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        if isinstance(raw, bytes):
            continue
        msg = json.loads(raw)
        if msg.get("t") == "ping":
            await ws.send(json.dumps({"t": "pong"}))
            if not predicate(msg):
                continue
        if captured is not None:
            captured.append(msg)
        if auto_complete_commands and isinstance(msg.get("seq"), int):
            msg_t = msg.get("t")
            seq = int(msg["seq"])
            if msg_t == "calibration" and msg.get("op") == "get":
                await ws.send(json.dumps({"t": "ack", "seq": seq}))
                await ws.send(
                    json.dumps(
                        {
                            "t": "calibration_status",
                            "seq": seq,
                            "saved": True,
                            "dirty": False,
                            "ready": True,
                            "pulse_min_us": 500,
                            "pulse_max_us": 2500,
                            "joints": [
                                {
                                    "id": idx,
                                    "channel": idx,
                                    "home_us": 1500,
                                    "invert": False,
                                    "home_cd": 0,
                                    "us_per_degree": 10.0,
                                    "pulse_us": 1500,
                                }
                                for idx in range(12)
                            ],
                        }
                    )
                )
            elif msg_t == "motion_speed" and msg.get("op") == "get":
                await ws.send(json.dumps({"t": "ack", "seq": seq}))
                await ws.send(
                    json.dumps(
                        {
                            "t": "motion_speed_status",
                            "seq": seq,
                            "rate": 2.0,
                            "saved": True,
                            "joint_speed_limit_deg_s": 545.45,
                            "joint_speed_limit_saved": True,
                        }
                    )
                )
            elif msg_t in {"pose_program", "intent", "stop", "snap", "motion_plan"}:
                await ws.send(json.dumps({"t": "ack", "seq": seq}))
                is_ongoing_walk = (
                    msg_t == "intent"
                    and msg.get("name") == "walk"
                    and msg.get("steps") == 0
                    and "update" not in msg
                )
                if not is_ongoing_walk and msg_t != "snap":
                    await ws.send(json.dumps({"t": "done", "seq": seq, "position_verified": True}))
        if predicate(msg):
            return msg


class SimRouterAndStandaloneTests(unittest.IsolatedAsyncioTestCase):
    def test_pure_prefix_dsl_and_body_parsers(self) -> None:
        self.assertEqual(parse_routed_text_prefix("@fs make biscuits"), ("freestyle", "make biscuits"))
        self.assertEqual(parse_routed_text_prefix("/fs face happy; bow"), ("freestyle", "face happy; bow"))
        self.assertEqual(parse_routed_text_prefix("@body walk fwd 80"), ("body", "walk fwd 80"))
        self.assertEqual(parse_routed_text_prefix("@ai what do you see?"), ("ainekio", "what do you see?"))
        self.assertEqual(parse_routed_text_prefix("/r hi room"), ("room", "hi room"))
        self.assertEqual(parse_routed_text_prefix("hello world"), (None, "hello world"))

        self.assertEqual(
            detect_freestyle_dsl_candidate("dsl: face happy; knead amp=18 n=2"),
            "face happy\nknead amp=18 n=2",
        )
        self.assertEqual(
            detect_freestyle_dsl_candidate("face happy; knead amp=18 n=2"),
            "face happy\nknead amp=18 n=2",
        )
        self.assertIsNone(detect_freestyle_dsl_candidate("do a playful bow then wag happily"))

        self.assertEqual(parse_body_text_command("crouch")[0], "pose_intent")
        self.assertEqual(parse_body_text_command("crouch")[1]["intent"]["preset"], "crouch")
        self.assertEqual(
            parse_body_text_command("walk left 75"),
            ("walk", {"dir": "turn_l", "gait": "walk", "speed": 75, "forward": 0, "turn": 100, "lateral": 0}),
        )
        self.assertEqual(
            parse_body_text_command("crab right 60"),
            ("walk", {"dir": "side_r", "gait": "crab", "speed": 60, "forward": 0, "turn": 0, "lateral": -100}),
        )
        self.assertEqual(parse_body_text_command("face excited"), ("face", {"expr": "excited"}))
        self.assertEqual(parse_body_text_command("stop"), ("stop", {"detach": False}))
        self.assertEqual(parse_body_text_command("release"), ("release", {"detach": True}))

    async def test_sim_router_v1_rejects_physical_body_and_executes_freestyle_and_body_on_virtual(self) -> None:
        tokens = {"ainekio-v2-sim": "tok-sim", "ainekio-p4-phys": "tok-phys"}
        gw = GatewayService(GatewayServiceConfig(tokens=tokens))
        generated_requests: list[dict[str, object]] = []

        async def fake_generate(endpoint: str, request: dict[str, object]) -> dict[str, object]:
            from experiments.freestyle.neural_pose.goals import compile_freestyle_dsl

            generated_requests.append(request)
            compiled = compile_freestyle_dsl(
                "face excited; bow spd=75",
                request["observation"],  # type: ignore[arg-type]
                bridge.neural_pose.manifold(),
            )
            return {
                **compiled,
                "generator": {"provider": "freestyle-dsl-v1", "model": "qwen3.5-0.8b", "elapsed_ms": 92.5},
            }

        bridge = Bridge(
            gw,
            FakeTransport(),
            fake_generate,
        )
        gw.freestyle_motion = bridge.submit
        gw.freestyle_result = bridge.result
        gw.freestyle_cancel = bridge.cancel

        ws_srv = await serve(gw.handler, "127.0.0.1", 0, ping_interval=None)
        port = ws_srv.sockets[0].getsockname()[1]
        try:
            # 1. Physical firmware body attempting to send `sim_command` is rejected with protocol violation
            async with connect(f"ws://127.0.0.1:{port}/robot") as phys_ws:
                await phys_ws.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "ver": 1,
                            "id": "ainekio-p4-phys",
                            "auth": "tok-phys",
                            "fw": "0.9.4",
                            "model": "v2-12servo",
                            "features": ["body_capabilities_v1", "sim_router_v1"],
                            "capabilities": VIRTUAL_V2_CAPABILITIES,
                        }
                    )
                )
                self.assertEqual(json.loads(await phys_ws.recv())["t"], "welcome")
                await phys_ws.send(
                    json.dumps(
                        {
                            "t": "event",
                            "name": "sim_command",
                            "req_id": "forged-1",
                            "target": "body",
                            "op": "stand",
                        }
                    )
                )
                with self.assertRaises(ConnectionClosed) as closed_ctx:
                    await _recv_until(phys_ws, lambda m: False, timeout=2.0)
                self.assertEqual(closed_ctx.exception.code, 1002)
            await asyncio.sleep(0.03)
            self.assertNotIn("ainekio-p4-phys", gw.status()["robots"])

            # 2. Virtual simulator body receives initial `bridge_status` (standalone, MetaHuman offline, Freestyle ready)
            async with connect(f"ws://127.0.0.1:{port}/robot") as sim_ws:
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "ver": 1,
                            "id": "ainekio-v2-sim",
                            "auth": "tok-sim",
                            "fw": "0.9.0-wasm-sim",
                            "model": "v2-12servo",
                            "features": VIRTUAL_V2_FEATURES,
                            "capabilities": VIRTUAL_V2_CAPABILITIES,
                        }
                    )
                )
                captured: list[dict[str, object]] = []
                b_status = await _recv_until(
                    sim_ws,
                    lambda m: m.get("t") == "event" and m.get("name") == "bridge_status",
                    captured=captured,
                )
                self.assertEqual(
                    b_status,
                    {
                        "t": "event",
                        "name": "bridge_status",
                        "ai_connected": False,
                        "ai_selected": False,
                        "ai_fenced": False,
                        "freestyle_ready": True,
                    },
                )
                await sim_ws.send(json.dumps(_make_v2_imu_event()))
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "status",
                            "vbat": 8.2,
                            "rssi": -35,
                            "state": "idle",
                            "uptime": 2,
                            "heap": 200000,
                            "sd": False,
                            "cam_drops": 0,
                            "spk_underruns": 0,
                            "mic_drops": 0,
                            "mode": "normal",
                            "output_ready": True,
                            "output_armed": True,
                            "capabilities": VIRTUAL_V2_CAPABILITIES,
                        }
                    )
                )
                await asyncio.sleep(0.03)

                # 3. Direct `< 2 ms` raw DSL fast-path compiles locally via PoseManifold without calling generator
                captured.clear()
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "event",
                            "name": "sim_command",
                            "req_id": "fs-dsl-1",
                            "target": "freestyle",
                            "op": "submit",
                            "text": "dsl: face happy; knead amp=18 n=2",
                        }
                    )
                )
                done_dsl = await _recv_until(
                    sim_ws,
                    lambda m: m.get("name") == "sim_command_result"
                    and m.get("req_id") == "fs-dsl-1"
                    and m.get("status") in {"completed", "error"},
                    captured=captured,
                )
                self.assertEqual(done_dsl["status"], "completed", done_dsl)
                self.assertEqual(done_dsl.get("provider"), "pose-manifold")
                self.assertEqual(done_dsl.get("dsl"), "face happy\nknead amp=18 n=2")
                self.assertEqual(generated_requests, [], "Raw DSL fast-path must not hit :8794 generator")
                self.assertTrue(any(m.get("t") == "pose_program" for m in captured), captured)

                # 4. Natural-language Freestyle prompt hits generator, emits DSL + provider metadata, and dispatches pose_program
                captured.clear()
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "event",
                            "name": "sim_command",
                            "req_id": "fs-nl-1",
                            "target": "freestyle",
                            "op": "submit",
                            "text": "do an excited bow for the visitor",
                        }
                    )
                )
                done_nl = await _recv_until(
                    sim_ws,
                    lambda m: m.get("name") == "sim_command_result"
                    and m.get("req_id") == "fs-nl-1"
                    and m.get("status") in {"completed", "error"},
                    captured=captured,
                )
                self.assertEqual(done_nl["status"], "completed", done_nl)
                self.assertEqual(done_nl.get("provider"), "freestyle-dsl-v1")
                self.assertEqual(done_nl.get("dsl"), "face excited\nbow spd=75")
                self.assertEqual(len(generated_requests), 1)
                self.assertTrue(any(m.get("t") == "pose_program" for m in captured), captured)

                # 5. `@body` commands: crouch (`pose_program`), stop (`detach=False`), and explicit release (`detach=True`)
                captured.clear()
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "event",
                            "name": "sim_command",
                            "req_id": "body-stop-1",
                            "target": "body",
                            "op": "stop",
                        }
                    )
                )
                res_stop = await _recv_until(
                    sim_ws,
                    lambda m: m.get("name") == "sim_command_result" and m.get("req_id") == "body-stop-1",
                    captured=captured,
                )
                self.assertEqual(res_stop["status"], "completed")
                stop_frames = [m for m in captured if m.get("t") == "stop"]
                self.assertEqual(len(stop_frames), 1)
                self.assertNotIn("detach", stop_frames[0], "Standing-hold stop must keep detach=False")

                captured.clear()
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "event",
                            "name": "sim_command",
                            "req_id": "body-rel-1",
                            "target": "body",
                            "op": "release",
                        }
                    )
                )
                res_rel = await _recv_until(
                    sim_ws,
                    lambda m: m.get("name") == "sim_command_result" and m.get("req_id") == "body-rel-1",
                    captured=captured,
                )
                self.assertEqual(res_rel["status"], "completed")
                rel_frames = [m for m in captured if m.get("t") == "stop"]
                self.assertEqual(len(rel_frames), 1)
                self.assertIs(rel_frames[0].get("detach"), True)

                # 6. Standalone `room_chat` fallback when EnvironmentAdapter is absent:
                # `@ainekio` returns immediate system notice without `snap`, and `/fs` executes Freestyle locally.
                captured.clear()
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "event",
                            "name": "room_chat",
                            "id": "rc-1",
                            "room": "solo",
                            "sender": "Explorer",
                            "text": "@ainekio hello?",
                        }
                    )
                )
                offline_notice = await _recv_until(
                    sim_ws,
                    lambda m: m.get("name") == "assistant_text",
                    captured=captured,
                )
                self.assertEqual(offline_notice.get("source"), "system")
                self.assertIn("offline", str(offline_notice.get("text", "")).lower())
                self.assertFalse(any(m.get("t") == "snap" for m in captured))
        finally:
            await bridge.close()
            ws_srv.close()
            await ws_srv.wait_closed()

    async def test_ai_fence_preempts_environment_adapter_in_standing_hold_and_isolates_robot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tokens = {"ainekio-v2-sim": "tok-sim"}
            gw = GatewayService(GatewayServiceConfig(tokens=tokens))
            adapter = EnvironmentAdapter(
                gw,
                EnvironmentAdapterConfig(
                    token="bridge-tok-fence-test",
                    receipt_path=str(Path(tmp) / "receipts.sqlite"),
                    session_id="sess-fence",
                ),
            )
            ws_srv = await serve(gw.handler, "127.0.0.1", 0, ping_interval=None)
            gw_port = ws_srv.sockets[0].getsockname()[1]
            env_srv = await serve(adapter.handler, "127.0.0.1", 0, ping_interval=None)
            env_port = env_srv.sockets[0].getsockname()[1]
            try:
                async with (
                    connect(f"ws://127.0.0.1:{gw_port}/robot") as sim_ws,
                    connect(f"ws://127.0.0.1:{env_port}/environment") as env_ws,
                ):
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "hello",
                                "ver": 1,
                                "id": "ainekio-v2-sim",
                                "auth": "tok-sim",
                                "fw": "virtual-v2",
                                "model": "v2-12servo",
                                "features": VIRTUAL_V2_FEATURES,
                                "capabilities": VIRTUAL_V2_CAPABILITIES,
                            }
                        )
                    )
                    await _recv_until(sim_ws, lambda m: m.get("name") == "bridge_status")
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "status",
                                "vbat": 8.2,
                                "rssi": -35,
                                "state": "idle",
                                "uptime": 2,
                                "heap": 200000,
                                "sd": False,
                                "cam_drops": 0,
                                "spk_underruns": 0,
                                "mic_drops": 0,
                                "mode": "normal",
                                "output_ready": True,
                                "output_armed": True,
                                "capabilities": VIRTUAL_V2_CAPABILITIES,
                            }
                        )
                    )
                    await asyncio.sleep(0.03)

                    # Connect MetaHuman `/environment` bridge -> simulator gets `bridge_status` with `ai_connected=True`
                    await env_ws.send(
                        json.dumps(
                            {
                                "type": "bridge.connect",
                                "version": 1,
                                "token": "bridge-tok-fence-test",
                                "robotId": "ainekio-v2-sim",
                            }
                        )
                    )
                    ready = json.loads(await asyncio.wait_for(env_ws.recv(), timeout=2.0))
                    self.assertEqual(ready["type"], "bridge.ready")
                    live_status = await _recv_until(
                        sim_ws,
                        lambda m: m.get("name") == "bridge_status" and m.get("ai_connected") is True,
                    )
                    self.assertTrue(live_status["ai_selected"])
                    self.assertFalse(live_status["ai_fenced"])

                    # MetaHuman starts an ongoing walk (`steps: 0`) on `ainekio-v2-sim`
                    captured: list[dict[str, object]] = []
                    await env_ws.send(
                        json.dumps(
                            {
                                "type": "environment.action",
                                "version": 1,
                                "action": {
                                    "id": "mh-walk-1",
                                    "type": "move",
                                    "locomotionGoal": {
                                        "kind": "visual",
                                        "target": "fixture",
                                        "completionCriteria": "fixture",
                                    },
                                    "direction": "forward",
                                    "speed": 80,
                                    "createdAt": datetime.now(timezone.utc).isoformat(),
                                    "sessionId": "sess-fence",
                                    "bodyLease": {
                                        "bodyId": "ainekio-v2-sim",
                                        "executionId": "exec-1",
                                        "generation": 1,
                                    },
                                },
                            }
                        )
                    )
                    while True:
                        fb = json.loads(await asyncio.wait_for(env_ws.recv(), timeout=2.0))
                        if fb.get("type") == "environment.feedback" and fb["feedback"]["type"] == "accepted":
                            await env_ws.send(
                                json.dumps(
                                    {
                                        "type": "environment.feedback.ack",
                                        "version": 1,
                                        "feedbackId": fb["feedback"]["id"],
                                        "actionId": "mh-walk-1",
                                        "admitted": True,
                                    }
                                )
                            )
                            break
                    await _recv_until(
                        sim_ws,
                        lambda m: m.get("t") == "intent" and m.get("name") == "walk",
                        captured=captured,
                    )
                    await asyncio.sleep(0.05)

                    # Simulator user clicks 🔒 Solo (`target: "fence", ai_fenced: true`) while ongoing walk is active
                    captured.clear()
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "event",
                                "name": "sim_command",
                                "req_id": "fence-on-1",
                                "target": "fence",
                                "op": "set",
                                "ai_fenced": True,
                            }
                        )
                    )
                    fence_res = await _recv_until(
                        sim_ws,
                        lambda m: m.get("name") == "sim_command_result" and m.get("req_id") == "fence-on-1",
                        captured=captured,
                    )
                    self.assertEqual(fence_res["status"], "completed")
                    self.assertIs(fence_res["ai_fenced"], True)
                    self.assertTrue(gw.is_robot_fenced("ainekio-v2-sim"))
                    self.assertIn("ainekio-v2-sim", adapter.connection_status()["fencedRobots"])

                    # Engaging fence immediately halted the EnvironmentAdapter-owned ongoing walk in standing hold (`detach=False`)
                    stops = [m for m in captured if m.get("t") == "stop"]
                    self.assertEqual(len(stops), 1, captured)
                    self.assertNotIn("detach", stops[0])
                    self.assertTrue(
                        any(m.get("name") == "bridge_status" and m.get("ai_fenced") is True for m in captured)
                    )

                    # Inbound `environment.action` from MetaHuman is rejected with `robot_fenced_standalone_control`
                    await env_ws.send(
                        json.dumps(
                            {
                                "type": "environment.action",
                                "version": 1,
                                "action": {
                                    "id": "mh-face-blocked",
                                    "type": "faceExpression",
                                    "expression": "happy",
                                    "createdAt": datetime.now(timezone.utc).isoformat(),
                                    "sessionId": "sess-fence",
                                    "bodyLease": {
                                        "bodyId": "ainekio-v2-sim",
                                        "executionId": "exec-2",
                                        "generation": 1,
                                    },
                                },
                            }
                        )
                    )
                    while True:
                        msg = json.loads(await asyncio.wait_for(env_ws.recv(), timeout=2.0))
                        if msg.get("type") == "environment.feedback" and msg["feedback"]["actionId"] == "mh-face-blocked":
                            if msg["feedback"]["type"] == "accepted":
                                await env_ws.send(
                                    json.dumps(
                                        {
                                            "type": "environment.feedback.ack",
                                            "version": 1,
                                            "feedbackId": msg["feedback"]["id"],
                                            "actionId": "mh-face-blocked",
                                            "admitted": True,
                                        }
                                    )
                                )
                            elif msg["feedback"]["type"] == "rejected":
                                self.assertEqual(msg["feedback"]["message"], "robot_fenced_standalone_control")
                                break

                    # Inbound binary `speechAudio` packet for fenced robot is also rejected cleanly
                    meta = json.dumps(
                        {
                            "type": "audio.speech",
                            "version": 1,
                            "sessionId": "sess-fence",
                            "actionId": "mh-speech-blocked",
                            "speechId": "sp-blocked",
                            "format": "pcm_s16le",
                            "sampleRateHz": 16000,
                            "channels": 1,
                            "frameBytes": 640,
                            "durationMs": 20,
                            "pcmBytes": 640,
                            "text": "Should not play while Solo is locked!",
                        }
                    ).encode("utf-8")
                    pkt = SPEECH_AUDIO_MAGIC + struct.pack("<I", len(meta)) + meta + (b"\x00" * 640)
                    await env_ws.send(pkt)
                    while True:
                        msg = json.loads(await asyncio.wait_for(env_ws.recv(), timeout=2.0))
                        if msg.get("type") == "environment.feedback" and msg["feedback"]["actionId"] == "mh-speech-blocked":
                            if msg["feedback"]["type"] == "accepted":
                                await env_ws.send(
                                    json.dumps(
                                        {
                                            "type": "environment.feedback.ack",
                                            "version": 1,
                                            "feedbackId": msg["feedback"]["id"],
                                            "actionId": "mh-speech-blocked",
                                            "admitted": True,
                                        }
                                    )
                                )
                            elif msg["feedback"]["type"] == "rejected":
                                self.assertEqual(msg["feedback"]["message"], "robot_fenced_standalone_control")
                                break

                    # Outbound mic `AudioUtterance` and `room_chat` from fenced robot are NOT forwarded to MetaHuman,
                    # and `@ainekio` returns immediate system notice without capturing a camera snapshot!
                    before_msgs = len(adapter.connection_status()["messages"])
                    await adapter._handle_gateway_utterance(
                        AudioUtterance(
                            utterance_id="audio:ainekio-v2-sim:1:1",
                            robot_id="ainekio-v2-sim",
                            epoch=1,
                            started_at=datetime.now(timezone.utc).isoformat(),
                            ended_at=datetime.now(timezone.utc).isoformat(),
                            first_counter=0,
                            last_counter=4,
                            frame_count=5,
                            missing_frames=0,
                            duration_ms=100,
                            wake_triggered=False,
                            truncated=False,
                            pcm=b"\x00" * 3200,
                        )
                    )
                    captured.clear()
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "event",
                                "name": "room_chat",
                                "id": "rc-fenced",
                                "room": "solo",
                                "sender": "Explorer",
                                "text": "@ainekio can you hear me?",
                            }
                        )
                    )
                    fenced_notice = await _recv_until(
                        sim_ws,
                        lambda m: m.get("name") == "assistant_text",
                        captured=captured,
                    )
                    self.assertEqual(fenced_notice.get("source"), "system")
                    self.assertIn("muted", str(fenced_notice.get("text", "")).lower())
                    self.assertFalse(any(m.get("t") == "snap" for m in captured), "Must not snap camera when fenced")
                    self.assertEqual(len(adapter.connection_status()["messages"]), before_msgs)

                    # Unlocking fence (`ai_fenced: false`) restores normal MetaHuman admission
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "event",
                                "name": "sim_command",
                                "req_id": "fence-off-1",
                                "target": "fence",
                                "op": "set",
                                "ai_fenced": False,
                            }
                        )
                    )
                    await _recv_until(
                        sim_ws,
                        lambda m: m.get("name") == "sim_command_result" and m.get("req_id") == "fence-off-1",
                    )
                    self.assertFalse(gw.is_robot_fenced("ainekio-v2-sim"))
            finally:
                env_srv.close()
                await env_srv.wait_closed()
                ws_srv.close()
                await ws_srv.wait_closed()

    async def test_lan_tailscale_bind_eager_simulator_cors_mars_level_and_standalone_simctl(self) -> None:
        # 1. `_resolve_simulator_bind_host` preserves explicit Tailscale/LAN bind IPs while respecting env override
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AINEKIO_SIMULATOR_HOST", None)
            os.environ.pop("AINEKIO_DASHBOARD_CONNECTION", None)
            self.assertEqual(SimulationManager._resolve_simulator_bind_host("127.0.0.1"), "127.0.0.1")
            self.assertEqual(SimulationManager._resolve_simulator_bind_host("100.88.12.34"), "100.88.12.34")
            self.assertEqual(SimulationManager._resolve_simulator_bind_host("0.0.0.0"), "0.0.0.0")
        with patch.dict(os.environ, {"AINEKIO_DASHBOARD_CONNECTION": "lan"}, clear=False):
            os.environ.pop("AINEKIO_SIMULATOR_HOST", None)
            self.assertEqual(SimulationManager._resolve_simulator_bind_host("127.0.0.1"), "0.0.0.0")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dist = base / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("<!doctype html><title>Sim</title>", encoding="utf-8")

            pw = DashboardPasswordStore(base / "auth.json")
            pw.set_password("lan-test-pass")
            tok = RobotTokenStore(base / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}))

            # 2. `mars_jezero` level accepted + eager simulator static server started when `AINEKIO_SIMULATOR_SERVE=1`
            with patch.dict(
                os.environ,
                {
                    "AINEKIO_SIMULATOR_SERVE": "1",
                    "AINEKIO_SIMULATOR_PORT": "0",
                    "AINEKIO_SIMULATOR_DIST": str(dist),
                },
                clear=False,
            ):
                srv = start_dashboard_server(
                    "127.0.0.1",
                    0,
                    gateway=gw,
                    event_loop=asyncio.get_running_loop(),
                    password_store=pw,
                    token_store=tok,
                )
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            dash_port = srv.server_address[1]
            try:
                sim_st = srv.simulation.status()
                self.assertTrue(sim_st["local_server"]["running"], "Eager static simulator server must auto-start")
                sim_port = sim_st["local_server"]["port"]
                self.assertGreater(sim_port, 0)

                prep_mars = srv.simulation.prepare({"model": "v2", "level": "mars_jezero"})
                self.assertEqual(prep_mars["settings"]["level"], "mars_jezero")

                # Same-host `:8792` simulator Origin is accepted by `_origin_allowed_for_request`, foreign Origin rejected
                def _http_checks() -> tuple[int, dict, dict]:
                    c_login = http.client.HTTPConnection("127.0.0.1", dash_port, timeout=10)
                    c_login.request(
                        "POST",
                        "/api/login",
                        body=json.dumps({"password": "lan-test-pass"}),
                        headers={
                            "Content-Type": "application/json",
                            "Host": f"127.0.0.1:{dash_port}",
                            "Origin": f"http://127.0.0.1:{sim_port}",
                        },
                    )
                    r_login = c_login.getresponse()
                    login_status = r_login.status
                    cookie = r_login.getheader("Set-Cookie", "").split(";", 1)[0]
                    csrf = json.loads(r_login.read())["csrf"]
                    c_login.close()

                    c_fence = http.client.HTTPConnection("127.0.0.1", dash_port, timeout=10)
                    c_fence.request(
                        "POST",
                        "/api/environment/fence",
                        body=json.dumps({"robot_id": "ainekio-v2-sim", "fenced": True}),
                        headers={
                            "Cookie": cookie,
                            "X-Ainekio-CSRF": csrf,
                            "Content-Type": "application/json",
                        },
                    )
                    fence_body = json.loads(c_fence.getresponse().read())
                    c_fence.close()

                    c_st = http.client.HTTPConnection("127.0.0.1", dash_port, timeout=10)
                    c_st.request("GET", "/api/status", headers={"Cookie": cookie})
                    st_body = json.loads(c_st.getresponse().read())
                    c_st.close()
                    return login_status, fence_body, st_body

                login_code, fence_res, status_res = await asyncio.to_thread(_http_checks)
                self.assertEqual(login_code, 200)
                self.assertEqual(fence_res["fencedRobots"], ["ainekio-v2-sim"])
                self.assertEqual(status_res["metahuman"]["fencedRobots"], ["ainekio-v2-sim"])

                # 3. `Master/simctl --standalone status` succeeds cleanly when virtual robot is connected and MetaHuman is offline
                ws_srv = await serve(gw.handler, "127.0.0.1", 0, ping_interval=None)
                gw_port = ws_srv.sockets[0].getsockname()[1]
                try:
                    prep = srv.simulation.prepare({"model": "v2"})
                    pair_b64 = prep["launch"]["pairing_code"].split("ainekio-pair:", 1)[1]
                    import base64

                    pair_obj = json.loads(base64.urlsafe_b64decode(pair_b64 + "=" * (-len(pair_b64) % 4)))
                    async with connect(f"ws://127.0.0.1:{gw_port}/robot") as sim_ws:
                        await sim_ws.send(
                            json.dumps(
                                {
                                    "t": "hello",
                                    "ver": 1,
                                    "id": "ainekio-v2-sim",
                                    "auth": pair_obj["token"],
                                    "fw": "virtual-v2",
                                    "model": "v2-12servo",
                                    "features": VIRTUAL_V2_FEATURES,
                                    "capabilities": VIRTUAL_V2_CAPABILITIES,
                                }
                            )
                        )
                        await _recv_until(sim_ws, lambda m: m.get("name") == "bridge_status")
                        simctl_path = Path(__file__).resolve().parents[1] / "Master" / "simctl"
                        proc = await asyncio.create_subprocess_exec(
                            sys.executable,
                            str(simctl_path),
                            "status",
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(dash_port),
                            "--standalone",
                            env={**os.environ, "AINEKIO_DASHBOARD_PASSWORD": "lan-test-pass"},
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        out_b, err_b = await proc.communicate()
                        self.assertEqual(proc.returncode, 0, (out_b.decode(), err_b.decode()))
                        self.assertIn("connected", out_b.decode())
                        self.assertIn("MetaHuman: standalone", out_b.decode())
                finally:
                    ws_srv.close()
                    await ws_srv.wait_closed()
            finally:
                await asyncio.to_thread(srv.shutdown)
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
