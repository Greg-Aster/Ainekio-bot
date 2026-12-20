from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
for extra in (REPO_ROOT / "Master", REPO_ROOT / "Slave" / "software"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from gateway.dashboard.server import start_dashboard_server
from gateway.environment_adapter.server import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.security import DashboardPasswordStore, RobotTokenStore
from gateway.server.service import GatewayError, GatewayService, GatewayServiceConfig


class _FakeRobotSocket:
    def __init__(self, incoming: list[str]) -> None:
        self._incoming = list(incoming)
        self.sent: list[str] = []
        self.local_address = ("127.0.0.1", 8790)
        self.remote_address = ("127.0.0.1", 55100)
        self.closed = False
        self._hold = asyncio.Event()

    def __aiter__(self):
        return self

    async def recv(self) -> str:
        if self._incoming:
            return self._incoming.pop(0)
        await self._hold.wait()
        raise EOFError("closed")

    async def __anext__(self) -> str:
        if self._incoming:
            return self._incoming.pop(0)
        await self._hold.wait()
        raise StopAsyncIteration

    async def send(self, data: str | bytes) -> None:
        if isinstance(data, str):
            self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self._hold.set()


class FaceThemeSlice3Tests(unittest.TestCase):
    def test_gateway_service_validates_and_forwards_face_style_v1_intents(self) -> None:
        async def scenario() -> None:
            token = "tok-p4-v2-secret"
            legacy_token = "tok-p4-legacy-secret"
            gateway = GatewayService(
                GatewayServiceConfig(tokens={"p4-v2": token, "p4-legacy": legacy_token}),
            )

            hello_style = json.dumps(
                {
                    "t": "hello",
                    "ver": 1,
                    "fw": "0.9.0",
                    "id": "p4-v2",
                    "auth": token,
                    "model": "v2-12servo",
                    "features": ["body_capabilities_v1", "face_feedback_v1", "face_style_v1"],
                    "capabilities": {
                        "motion": True,
                        "camera": True,
                        "microphone": True,
                        "speaker": True,
                        "wake": True,
                        "profile": True,
                        "power": True,
                        "storage": False,
                        "display": True,
                        "commands": ["stop", "stand", "face", "say"],
                    },
                }
            )
            ws_style = _FakeRobotSocket([hello_style])
            task_style = asyncio.create_task(gateway.handler(ws_style, "/robot"))

            hello_legacy = json.dumps(
                {
                    "t": "hello",
                    "ver": 1,
                    "fw": "0.8.0",
                    "id": "p4-legacy",
                    "auth": legacy_token,
                    "model": "v2-12servo",
                    "features": ["body_capabilities_v1", "face_feedback_v1"],
                    "capabilities": {
                        "motion": True,
                        "camera": False,
                        "microphone": False,
                        "speaker": False,
                        "wake": False,
                        "profile": True,
                        "power": True,
                        "storage": False,
                        "display": True,
                        "commands": ["stop", "stand", "face"],
                    },
                }
            )
            ws_legacy = _FakeRobotSocket([hello_legacy])
            task_legacy = asyncio.create_task(gateway.handler(ws_legacy, "/robot"))

            for _ in range(50):
                if set(gateway.status()["robots"]) == {"p4-v2", "p4-legacy"}:
                    break
                await asyncio.sleep(0.01)

            # Theme-only intent (omitting expr) forwards cleanly to face_style_v1 robot
            seq1 = await gateway.queue_intent(
                "face",
                {"style": "retro_oled", "hue_deg": 38, "tint_all": True, "save": False},
                robot_id="p4-v2",
            )
            sent1 = json.loads(ws_style.sent[-1])
            self.assertEqual(sent1["seq"], seq1)
            self.assertEqual(sent1["name"], "face")
            self.assertNotIn("expr", sent1)
            self.assertEqual(sent1["style"], "retro_oled")
            self.assertEqual(sent1["hue_deg"], 38)
            self.assertIs(sent1["tint_all"], True)
            self.assertIs(sent1["save"], False)

            # Combined expr + theme intent forwards cleanly
            seq2 = await gateway.queue_intent(
                "face",
                {"expr": "happy", "style": "aperture", "hue_deg": "auto", "save": True},
                robot_id="p4-v2",
            )
            sent2 = json.loads(ws_style.sent[-1])
            self.assertEqual(sent2["seq"], seq2)
            self.assertEqual(sent2["expr"], "happy")
            self.assertEqual(sent2["style"], "aperture")
            self.assertEqual(sent2["hue_deg"], "auto")
            self.assertIs(sent2["save"], True)

            # Legacy firmware without face_style_v1 rejects theme parameters before sequence allocation
            with self.assertRaisesRegex(GatewayError, "face_style_v1"):
                await gateway.queue_intent(
                    "face",
                    {"style": "cyclops"},
                    robot_id="p4-legacy",
                )

            await ws_style.close()
            await ws_legacy.close()
            await asyncio.gather(task_style, task_legacy, return_exceptions=True)

        asyncio.run(scenario())

    def test_environment_adapter_projects_face_theme_status_fields(self) -> None:
        async def scenario() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tokens = RobotTokenStore(Path(tmp) / "tokens.json")
                gateway = GatewayService(
                    GatewayServiceConfig(tokens=tokens.snapshot()),
                    token_store=tokens,
                )
                adapter = EnvironmentAdapter(
                    gateway,
                    EnvironmentAdapterConfig(token="secret", receipt_path=":memory:"),
                )
                captured: list[tuple[str, dict[str, object]]] = []

                async def capture_telemetry(kind: str, data: dict[str, object]) -> None:
                    captured.append((kind, dict(data)))

                adapter._send_telemetry = capture_telemetry  # type: ignore[method-assign]
                await adapter._handle_gateway_event(
                    {
                        "t": "status",
                        "robot_id": "p4-v2",
                        "epoch": 3,
                        "vbat": 8.12,
                        "rssi": -44,
                        "state": "idle",
                        "uptime": 120,
                        "heap": 4200000,
                        "sd": True,
                        "cam_drops": 0,
                        "camera_ready": True,
                        "spk_underruns": 0,
                        "mic_drops": 0,
                        "wake_enabled": True,
                        "wake_model": "ainekio",
                        "wake_ready": True,
                        "display_ready": True,
                        "face": "curious",
                        "face_style": "mecha_slit",
                        "face_hue": 350,
                        "face_tint_all": False,
                        "face_style_saved": True,
                        "unlisted_private_field": "must_not_leak",
                    }
                )
                self.assertEqual(len(captured), 1)
                kind, payload = captured[0]
                self.assertEqual(kind, "robot.status")
                self.assertIs(payload["display_ready"], True)
                self.assertEqual(payload["face"], "curious")
                self.assertEqual(payload["face_style"], "mecha_slit")
                self.assertEqual(payload["face_hue"], 350)
                self.assertIs(payload["face_tint_all"], False)
                self.assertIs(payload["face_style_saved"], True)
                self.assertNotIn("unlisted_private_field", payload)

        asyncio.run(scenario())

    def test_dashboard_serves_face_preview_wasm_and_csp_headers(self) -> None:
        loop = asyncio.new_event_loop()
        loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
        loop_thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                tokens = RobotTokenStore(tmp_path / "tokens.json")
                passwords = DashboardPasswordStore(tmp_path / "dashboard-auth.json")
                passwords.set_password("CorrectHorseBattery99!")
                gateway = GatewayService(
                    GatewayServiceConfig(tokens=tokens.snapshot()),
                    token_store=tokens,
                )
                server = start_dashboard_server(
                    "127.0.0.1",
                    0,
                    gateway=gateway,
                    event_loop=loop,
                    password_store=passwords,
                    token_store=tokens,
                )
                srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
                srv_thread.start()
                port = server.server_address[1]
                try:
                    with urlopen(Request(f"http://127.0.0.1:{port}/assets/face-preview.wasm")) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(resp.headers.get("Content-Type"), "application/wasm")
                        csp = resp.headers.get("Content-Security-Policy", "")
                        self.assertIn("'wasm-unsafe-eval'", csp)
                        wasm_bytes = resp.read()
                        self.assertEqual(wasm_bytes[:4], b"\x00asm")

                    with urlopen(Request(f"http://127.0.0.1:{port}/assets/face-theme.js")) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("javascript", resp.headers.get("Content-Type", ""))
                        js_text = resp.read().decode("utf-8")
                        self.assertIn("createAinekioFaceTheme", js_text)
                finally:
                    server.shutdown()
                    server.server_close()
        finally:
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=2)
            loop.close()


if __name__ == "__main__":
    unittest.main()
