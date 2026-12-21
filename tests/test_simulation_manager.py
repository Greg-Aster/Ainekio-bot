from __future__ import annotations

import asyncio
import base64
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from websockets.legacy.client import connect
from websockets.legacy.server import serve

from gateway.dashboard.server import start_dashboard_server
from gateway.depth_motion import rigid
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.environment_adapter.speech_transport import SPEECH_AUDIO_MAGIC, parse_speech_audio_message
from gateway.environment_adapter.translation import translate_environment_action
from gateway.plugins import (
    CameraFramePlugin,
    virtual_default_camera_settings,
    virtual_default_depth_settings,
)
from gateway.security import DashboardPasswordStore, RobotTokenStore
from gateway.server.service import GatewayError, GatewayService, GatewayServiceConfig
from gateway.simulation import (
    SimulationManager,
    default_simulator_dist_dir,
    find_chrome_binary,
)


class SimulationManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_static_server_serves_wasm_and_blocks_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("<!doctype html><title>Sim</title>", encoding="utf-8")
            (dist / "sim").mkdir()
            (dist / "sim" / "test.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")
            secret = Path(tmp) / "outside.txt"
            secret.write_text("top-secret", encoding="utf-8")

            token_store = RobotTokenStore(Path(tmp) / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}))
            mgr = SimulationManager(
                gateway=gw,
                event_loop=asyncio.get_running_loop(),
                token_store=token_store,
                simulator_port=0,
                dist_dir=dist,
                chrome_bin=None,
            )
            try:
                port = mgr.ensure_local_server()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/")
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/html", resp.getheader("Content-Type", ""))
                    self.assertIn(b"<title>Sim</title>", resp.read())

                    conn.request("GET", "/sim/test.wasm")
                    resp2 = conn.getresponse()
                    self.assertEqual(resp2.status, 200)
                    self.assertEqual(resp2.getheader("Content-Type"), "application/wasm")
                    self.assertEqual(resp2.read(), b"\x00asm\x01\x00\x00\x00")

                    conn.request("GET", "/../outside.txt")
                    resp3 = conn.getresponse()
                    resp3.read()
                    self.assertIn(resp3.status, (403, 404))
                finally:
                    conn.close()
            finally:
                mgr.close()

    async def test_prepare_rotate_revoke_preserves_physical_tokens_and_encodes_pairing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_store = RobotTokenStore(Path(tmp) / "tokens.json")
            physical_token = token_store.generate("ainekio-p4-physical")
            gw = GatewayService(GatewayServiceConfig(tokens=token_store.snapshot()))

            dist = Path(tmp) / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("ok", encoding="utf-8")

            mgr = SimulationManager(
                gateway=gw,
                event_loop=asyncio.get_running_loop(),
                token_store=token_store,
                gateway_port=8790,
                simulator_port=0,
                dist_dir=dist,
            )
            try:
                res = mgr.prepare(
                    {
                        "model": "v3",
                        "level": "observatory",
                        "mp": "host",
                        "room": "Wander Lab",
                        "display_name": "Ainekio V3",
                        "remote_ws_url": "robot-gateway.ainek.io",
                    },
                    request_host="192.168.0.44:8791",
                )
                self.assertEqual(res["settings"]["robot_id"], "ainekio-v3-sim")
                self.assertEqual(res["settings"]["room"], "wander-lab")
                self.assertEqual(res["links"]["room_invite_url"], "https://simulator.ainek.io/?room=wander-lab")

                launch = res["launch"]
                self.assertTrue(launch["local_simulator_url"].startswith("http://192.168.0.44:"))
                self.assertIn("#", launch["local_simulator_url"])
                self.assertIn("bc=ws%3A%2F%2F192.168.0.44%3A8790%2Frobot", launch["local_simulator_url"])
                self.assertTrue(launch["pairing_code"].startswith("ainekio-pair:"))

                b64 = launch["pairing_code"].split("ainekio-pair:", 1)[1]
                padded = b64 + "=" * (-len(b64) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded))
                self.assertEqual(decoded["bc"], "wss://robot-gateway.ainek.io/robot")
                self.assertEqual(decoded["robotId"], "ainekio-v3-sim")
                self.assertEqual(decoded["model"], "v3")
                self.assertEqual(decoded["level"], "observatory")
                self.assertEqual(decoded["mp"], "host")
                self.assertEqual(decoded["room"], "wander-lab")
                first_token = decoded["token"]

                # Physical robot token untouched
                self.assertEqual(token_store.snapshot()["ainekio-p4-physical"], physical_token)

                # Rotate virtual token
                rotated = mgr.prepare({"model": "v3"}, rotate=True)
                b64_2 = rotated["launch"]["pairing_code"].split("ainekio-pair:", 1)[1]
                decoded_2 = json.loads(base64.urlsafe_b64decode(b64_2 + "=" * (-len(b64_2) % 4)))
                self.assertNotEqual(decoded_2["token"], first_token)
                self.assertEqual(token_store.snapshot()["ainekio-p4-physical"], physical_token)

                # Revoke virtual token
                after_revoke = mgr.revoke_virtual_token("ainekio-v3-sim")
                self.assertFalse(after_revoke["robot"]["paired"])
                self.assertNotIn("ainekio-v3-sim", token_store.snapshot())
                self.assertEqual(token_store.snapshot()["ainekio-p4-physical"], physical_token)
            finally:
                mgr.close()

    async def test_dashboard_simulation_endpoints_require_auth_and_expose_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pw = DashboardPasswordStore(Path(tmp) / "auth.json")
            pw.set_password("secret-pass")
            tok = RobotTokenStore(Path(tmp) / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}))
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
            port = srv.server_address[1]
            try:
                def _run_http_checks() -> tuple[int, dict, dict]:
                    # Unauthenticated rejected
                    c0 = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                    c0.request("GET", "/api/simulation")
                    r0 = c0.getresponse()
                    r0.read()
                    c0.close()

                    # Login
                    c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                    c1.request(
                        "POST",
                        "/api/login",
                        body=json.dumps({"password": "secret-pass"}),
                        headers={"Content-Type": "application/json"},
                    )
                    r_login = c1.getresponse()
                    cookie = r_login.getheader("Set-Cookie", "").split(";", 1)[0]
                    csrf = json.loads(r_login.read())["csrf"]
                    c1.close()

                    # Status does not leak secrets
                    c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                    c2.request("GET", "/api/status", headers={"Cookie": cookie})
                    st_res = json.loads(c2.getresponse().read())
                    c2.close()

                    # Prepare returns launch links & pairing code
                    c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                    c3.request(
                        "POST",
                        "/api/simulation",
                        body=json.dumps({"op": "prepare", "model": "v2", "mp": "join", "room": "lab-alpha"}),
                        headers={"Cookie": cookie, "X-Ainekio-CSRF": csrf, "Content-Type": "application/json"},
                    )
                    prep_res = json.loads(c3.getresponse().read())
                    c3.close()
                    return r0.status, st_res, prep_res

                status_401, st, prep = await asyncio.to_thread(_run_http_checks)
                self.assertEqual(status_401, 401)
                self.assertIn("simulation", st)
                self.assertNotIn("launch", st["simulation"])
                self.assertIn("launch", prep)
                self.assertTrue(prep["launch"]["pairing_code"].startswith("ainekio-pair:"))
                self.assertEqual(prep["settings"]["room"], "lab-alpha")
            finally:
                srv.shutdown()
                srv.server_close()

    def _write_fake_cloudflared(self, path: Path) -> Path:
        path.write_text(
            "#!" + sys.executable + "\n"
            "import http.server, os, pathlib, signal, sys, threading, time\n"
            "args = sys.argv[1:]\n"
            "if 'validate' in args:\n"
            "    sys.exit(0)\n"
            "if 'rule' in args:\n"
            "    cfg_text = pathlib.Path(args[args.index('--config') + 1]).read_text(encoding='utf-8')\n"
            "    if args[-1].endswith('/robot'):\n"
            "        print(next(line.strip() for line in cfg_text.splitlines() if 'service: http://' in line))\n"
            "    else:\n"
            "        print('service: http_status:404')\n"
            "    sys.exit(0)\n"
            "if 'run' in args:\n"
            "    metrics_addr = args[args.index('--metrics') + 1]\n"
            "    host, port_s = metrics_addr.rsplit(':', 1)\n"
            "    pidfile = pathlib.Path(args[args.index('--pidfile') + 1])\n"
            "    ready = False\n"
            "    class Handler(http.server.BaseHTTPRequestHandler):\n"
            "        def log_message(self, fmt, *a):\n"
            "            return\n"
            "        def do_GET(self):\n"
            "            if self.path == '/ready' and ready:\n"
            "                self.send_response(200)\n"
            "                self.end_headers()\n"
            "                self.wfile.write(b'{\"status\":200,\"readyConnections\":1}')\n"
            "            else:\n"
            "                self.send_response(503)\n"
            "                self.end_headers()\n"
            "    srv = http.server.ThreadingHTTPServer((host, int(port_s)), Handler)\n"
            "    threading.Thread(target=srv.serve_forever, daemon=True).start()\n"
            "    time.sleep(0.15)\n"
            "    ready = True\n"
            "    pidfile.write_text(str(os.getpid()), encoding='utf-8')\n"
            "    stop_ev = threading.Event()\n"
            "    for sig in (signal.SIGTERM, signal.SIGINT):\n"
            "        signal.signal(sig, lambda *_: stop_ev.set())\n"
            "    stop_ev.wait()\n"
            "    srv.shutdown()\n"
            "    sys.exit(0)\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    async def test_open_remote_starts_managed_relay_enforces_robot_only_ingress_and_stops_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_repo = base / "repo"
            fake_repo.mkdir()
            dist = fake_repo / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("ok", encoding="utf-8")

            outside_creds = base / "outside-creds.json"
            outside_creds.write_text("{}", encoding="utf-8")
            inside_creds = fake_repo / "leaked-creds.json"
            inside_creds.write_text("{}", encoding="utf-8")
            fake_cf = self._write_fake_cloudflared(base / "cloudflared")

            tunnel_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            token_store = RobotTokenStore(base / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}))

            # 1. Credentials inside repo must be refused
            with patch.dict(
                os.environ,
                {
                    "AINEKIO_CLOUDFLARE_TUNNEL_ID": tunnel_id,
                    "AINEKIO_CLOUDFLARE_CREDENTIALS_FILE": str(inside_creds),
                    "AINEKIO_CLOUDFLARE_ROBOT_HOSTNAME": "robot-gateway.ainek.io",
                },
                clear=False,
            ):
                bad_mgr = SimulationManager(
                    gateway=gw,
                    event_loop=asyncio.get_running_loop(),
                    token_store=token_store,
                    gateway_port=8790,
                    simulator_port=0,
                    dist_dir=dist,
                    cloudflared_bin=str(fake_cf),
                    repo_root=fake_repo,
                )
                try:
                    st_bad = bad_mgr.status()
                    self.assertFalse(st_bad["relay"]["configured"])
                    self.assertIn("inside the repository", str(st_bad["relay"]["error"]))
                    with self.assertRaises(GatewayError):
                        bad_mgr.ensure_remote_relay()
                finally:
                    bad_mgr.close()

            # 2. Valid outside-repo credentials via repo `.env` fallback: one-click `open_remote`
            (fake_repo / ".env").write_text(
                f"AINEKIO_CLOUDFLARE_TUNNEL_ID={tunnel_id}\n"
                f"AINEKIO_CLOUDFLARE_CREDENTIALS_FILE='{outside_creds}'\n"
                "AINEKIO_CLOUDFLARE_ROBOT_HOSTNAME=robot-gateway.ainek.io\n",
                encoding="utf-8",
            )
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AINEKIO_CLOUDFLARE_")}
            with patch.dict(os.environ, clean_env, clear=True):
                mgr = SimulationManager(
                    gateway=gw,
                    event_loop=asyncio.get_running_loop(),
                    token_store=token_store,
                    gateway_port=9870,
                    simulator_port=0,
                    dist_dir=dist,
                    cloudflared_bin=str(fake_cf),
                    repo_root=fake_repo,
                    relay_ready_timeout=5.0,
                )
                try:
                    initial = mgr.status(request_host="127.0.0.1:8791", client_host="127.0.0.1")
                    self.assertTrue(initial["relay"]["configured"])
                    self.assertFalse(initial["relay"]["running"])

                    opened = await asyncio.to_thread(
                        mgr.prepare,
                        {"model": "v2", "level": "v2_lab", "mp": "solo"},
                        request_host="127.0.0.1:8791",
                        client_host="127.0.0.1",
                        for_tab=True,
                        ensure_relay=True,
                    )
                    self.assertTrue(opened["relay"]["running"])
                    self.assertTrue(opened["relay"]["ready"])
                    self.assertFalse(opened["relay"]["external"])
                    self.assertTrue(opened["launch"].get("started_relay"))
                    self.assertIn(
                        "bc=wss%3A%2F%2Frobot-gateway.ainek.io%2Frobot",
                        opened["launch"]["remote_simulator_url"],
                    )
                    relay_pid = opened["relay"]["pid"]
                    self.assertIsInstance(relay_pid, int)

                    cfg_file = fake_repo / "build" / "gateway" / "cloudflare" / "ainekio-robot.yml"
                    cfg_text = cfg_file.read_text(encoding="utf-8")
                    self.assertEqual(cfg_file.stat().st_mode & 0o777, 0o600)
                    self.assertIn("hostname: robot-gateway.ainek.io\n    path: ^/robot$", cfg_text)
                    self.assertIn("service: http://127.0.0.1:9870", cfg_text)
                    self.assertNotIn("8791", cfg_text)
                    self.assertNotIn("/environment", cfg_text)
                    self.assertTrue(cfg_text.endswith("  - service: http_status:404\n"))

                    # Second open_remote reuses active relay without restarting it
                    opened_again = await asyncio.to_thread(
                        mgr.prepare,
                        {"model": "v2", "level": "v2_lab", "mp": "solo"},
                        request_host="127.0.0.1:8791",
                        client_host="127.0.0.1",
                        for_tab=True,
                        ensure_relay=True,
                    )
                    self.assertEqual(opened_again["relay"]["pid"], relay_pid)
                    self.assertFalse(opened_again["launch"].get("started_relay", False))

                    # Stop relay terminates child process cleanly
                    stopped = await asyncio.to_thread(mgr.stop_remote_relay)
                    self.assertFalse(stopped["relay"]["running"])
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        try:
                            os.kill(relay_pid, 0)
                        except ProcessLookupError:
                            break
                        await asyncio.sleep(0.05)
                    else:
                        self.fail(f"Managed cloudflared PID {relay_pid} still alive after stop_remote_relay()")
                finally:
                    mgr.close()

    async def test_dashboard_open_remote_and_relay_controls_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_repo = base / "repo"
            fake_repo.mkdir()
            outside_creds = base / "creds.json"
            outside_creds.write_text("{}", encoding="utf-8")
            fake_cf = self._write_fake_cloudflared(base / "cloudflared")
            tunnel_id = "11111111-2222-3333-4444-555555555555"

            pw = DashboardPasswordStore(base / "auth.json")
            pw.set_password("secret-pass")
            tok = RobotTokenStore(base / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}))

            with patch.dict(
                os.environ,
                {
                    "AINEKIO_CLOUDFLARE_BIN": str(fake_cf),
                    "AINEKIO_CLOUDFLARE_TUNNEL_ID": tunnel_id,
                    "AINEKIO_CLOUDFLARE_CREDENTIALS_FILE": str(outside_creds),
                    "AINEKIO_CLOUDFLARE_ROBOT_HOSTNAME": "robot-gateway.ainek.io",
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
                srv.simulation._repo_root = fake_repo
                srv.simulation._relay_runtime_dir = fake_repo / "build" / "gateway" / "cloudflare"
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                port = srv.server_address[1]
                try:
                    def _exercise_dashboard() -> tuple[str, dict, dict, dict]:
                        c_login = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                        c_login.request(
                            "POST",
                            "/api/login",
                            body=json.dumps({"password": "secret-pass"}),
                            headers={"Content-Type": "application/json"},
                        )
                        r_login = c_login.getresponse()
                        cookie = r_login.getheader("Set-Cookie", "").split(";", 1)[0]
                        csrf = json.loads(r_login.read())["csrf"]
                        c_login.close()

                        c_html = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                        c_html.request("GET", "/", headers={"Cookie": cookie})
                        html = c_html.getresponse().read().decode("utf-8")
                        c_html.close()

                        headers = {"Cookie": cookie, "X-Ainekio-CSRF": csrf, "Content-Type": "application/json"}

                        c_open = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                        c_open.request(
                            "POST",
                            "/api/simulation",
                            body=json.dumps({"op": "open_remote", "model": "v2", "level": "v2_lab", "mp": "solo"}),
                            headers=headers,
                        )
                        open_res = json.loads(c_open.getresponse().read())
                        c_open.close()

                        c_st = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                        c_st.request("GET", "/api/status", headers={"Cookie": cookie})
                        st_res = json.loads(c_st.getresponse().read())
                        c_st.close()

                        c_stop = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                        c_stop.request(
                            "POST",
                            "/api/simulation",
                            body=json.dumps({"op": "stop_relay"}),
                            headers=headers,
                        )
                        stop_res = json.loads(c_stop.getresponse().read())
                        c_stop.close()
                        return html, open_res, st_res, stop_res

                    html, open_res, st_res, stop_res = await asyncio.to_thread(_exercise_dashboard)
                    self.assertIn('id="sim-remote-relay-button"', html)
                    self.assertTrue(open_res["relay"]["running"])
                    self.assertTrue(open_res["relay"]["ready"])
                    self.assertIn(
                        "bc=wss%3A%2F%2Frobot-gateway.ainek.io%2Frobot",
                        open_res["launch"]["remote_simulator_url"],
                    )
                    self.assertTrue(st_res["simulation"]["relay"]["running"])
                    self.assertNotIn("launch", st_res["simulation"])
                    self.assertNotIn(str(outside_creds), json.dumps(st_res))
                    self.assertFalse(stop_res["relay"]["running"])
                finally:
                    srv.shutdown()
                    srv.server_close()

    async def test_room_chat_bridge_and_device_agnostic_v3_translation(self) -> None:
        # 1. Device-agnostic V3 move translation matches V2 ongoing turn & crab distance
        turn_v3 = translate_environment_action({"type": "move", "direction": "left"}, model="v3-12servo")
        self.assertIsNotNone(turn_v3)
        assert turn_v3 is not None
        self.assertEqual(turn_v3.params["steps"], 0)

        crab_v3 = translate_environment_action(
            {
                "type": "move",
                "gait": "crab",
                "locomotionGoal": {"kind": "distance", "direction": "left", "meters": 0.5},
            },
            model="v3-12servo",
        )
        self.assertIsNotNone(crab_v3)

        # SpeechAudioMessage optional text parsing
        meta = json.dumps(
            {
                "type": "audio.speech",
                "version": 1,
                "sessionId": "s1",
                "actionId": "act1",
                "speechId": "sp1",
                "format": "pcm_s16le",
                "sampleRateHz": 16000,
                "channels": 1,
                "frameBytes": 640,
                "durationMs": 20,
                "pcmBytes": 640,
                "text": "Hello explorer!",
            }
        ).encode("utf-8")
        import struct

        pkt = SPEECH_AUDIO_MAGIC + struct.pack("<I", len(meta)) + meta + (b"\x00" * 640)
        parsed_speech = parse_speech_audio_message(pkt, expected_session_id="s1")
        self.assertEqual(parsed_speech.text, "Hello explorer!")

        # 2. Bidirectional room_chat <-> assistant_text only on room_chat_v1 bodies
        with tempfile.TemporaryDirectory() as tmp:
            tokens = {"sim-bot": "tok-sim", "phys-bot": "tok-phys"}
            gw = GatewayService(GatewayServiceConfig(tokens=tokens))
            adapter = EnvironmentAdapter(
                gw,
                EnvironmentAdapterConfig(
                    token="bridge-tok-1234567890",
                    receipt_path=str(Path(tmp) / "receipts.sqlite"),
                    session_id="s1",
                ),
            )
            ws_srv = await serve(gw.handler, "127.0.0.1", 0, ping_interval=None)
            port = ws_srv.sockets[0].getsockname()[1]
            try:
                async with (
                    connect(f"ws://127.0.0.1:{port}/robot") as sim_ws,
                    connect(f"ws://127.0.0.1:{port}/robot") as phys_ws,
                ):
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "hello",
                                "ver": 1,
                                "id": "sim-bot",
                                "auth": "tok-sim",
                                "fw": "virtual-v2",
                                "model": "v2-12servo",
                                "features": ["body_capabilities_v1", "room_chat_v1"],
                                "capabilities": {
                                    "motion": True,
                                    "speaker": True,
                                    "microphone": True,
                                    "camera": True,
                                    "display": True,
                                },
                            }
                        )
                    )
                    welcome_sim = json.loads(await sim_ws.recv())
                    self.assertEqual(welcome_sim["t"], "welcome")

                    await phys_ws.send(
                        json.dumps(
                            {
                                "t": "hello",
                                "ver": 1,
                                "id": "phys-bot",
                                "auth": "tok-phys",
                                "fw": "p4",
                                "model": "v2-12servo",
                                "features": ["body_capabilities_v1"],
                                "capabilities": {
                                    "motion": True,
                                    "speaker": True,
                                    "microphone": True,
                                    "camera": True,
                                    "display": True,
                                },
                            }
                        )
                    )
                    welcome_phys = json.loads(await phys_ws.recv())
                    self.assertEqual(welcome_phys["t"], "welcome")

                    robots_snap = gw.status()["robots"]
                    self.assertTrue(robots_snap["sim-bot"]["virtual"])
                    self.assertFalse(robots_snap["phys-bot"]["virtual"])
                    with self.assertRaises(GatewayError):
                        await gw.maintenance_address("sim-bot")

                    for model_name in ("v1-8servo", "v2-12servo", "v3-12servo"):
                        dcfg = virtual_default_depth_settings(model_name)
                        self.assertEqual(dcfg["mode"], "moge-open3d")
                        rigid(dcfg["cameraToBody"])
                    cam_plugin = CameraFramePlugin(gw, None)
                    self.assertEqual(cam_plugin._effective_depth_config("sim-bot")["mode"], "moge-open3d")
                    self.assertEqual(cam_plugin._effective_depth_config("phys-bot"), {})

                    # Inbound room_chat from simulator peer -> recorded in EnvironmentAdapter text stream
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "event",
                                "name": "room_chat",
                                "id": "msg-42",
                                "room": "observatory",
                                "sender": "Greggles",
                                "text": "Where are you heading?",
                            }
                        )
                    )
                    await asyncio.sleep(0.05)
                    stream_msgs = adapter.connection_status()["messages"]
                    self.assertTrue(
                        any(m["text"] == "Where are you heading?" for m in stream_msgs),
                        stream_msgs,
                    )

                    # Outbound assistant reply -> delivered ONLY to sim_ws (room_chat_v1), NOT phys_ws, and deduplicated
                    await gw.publish_transcript(
                        {
                            "source": "environment_adapter",
                            "session_id": "s1",
                            "text": "Exploring the upper ramp!",
                        }
                    )
                    await gw.publish_transcript(
                        {
                            "source": "environment_adapter",
                            "session_id": "s1",
                            "text": "Exploring the upper ramp!",
                        }
                    )
                    rx = json.loads(await asyncio.wait_for(sim_ws.recv(), timeout=2.0))
                    self.assertEqual(rx, {"t": "event", "name": "assistant_text", "text": "Exploring the upper ramp!"})
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(sim_ws.recv(), timeout=0.1)
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(phys_ws.recv(), timeout=0.1)

                    # Outbound user_transcript (voice STT / Body Control chat) -> delivered to sim_ws
                    await gw.publish_transcript(
                        {
                            "source": "environment_adapter",
                            "session_id": "s1",
                            "role": "user",
                            "text": "Hey Ainekio!",
                        }
                    )
                    rx_user = json.loads(await asyncio.wait_for(sim_ws.recv(), timeout=2.0))
                    self.assertEqual(rx_user, {"t": "event", "name": "user_transcript", "text": "Hey Ainekio!"})

                    # Outbound system voice notice (e.g. ignored/failed utterance) -> delivered with source="system" without 15s dedup suppression
                    await gw.publish_transcript(
                        {
                            "source": "environment_adapter",
                            "session_id": "s1",
                            "role": "system",
                            "text": "No speech detected.",
                        }
                    )
                    rx_sys = json.loads(await asyncio.wait_for(sim_ws.recv(), timeout=2.0))
                    self.assertEqual(
                        rx_sys,
                        {
                            "t": "event",
                            "name": "assistant_text",
                            "source": "system",
                            "text": "No speech detected.",
                        },
                    )
            finally:
                ws_srv.close()
                await ws_srv.wait_closed()

    async def test_headless_chrome_boots_wasm_and_connects_to_gateway(self) -> None:
        dist = default_simulator_dist_dir()
        chrome = find_chrome_binary()
        if not (dist / "index.html").is_file() or not chrome:
            self.skipTest("Built simulator dist or Chrome binary not present")

        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            tok = RobotTokenStore(temp_dir / "tokens.json")
            password = DashboardPasswordStore(temp_dir / "auth.json")
            password.set_password("simctl-test-password")
            gw = GatewayService(GatewayServiceConfig(tokens={}))
            adapter = EnvironmentAdapter(gw, EnvironmentAdapterConfig(
                token="simctl-bridge-token",
                receipt_path=str(temp_dir / "receipts.sqlite"),
            ))
            frames_seen: list[int] = []
            gw.subscribe_frames(lambda f: frames_seen.append(int(f.get("frame_type", 0))))

            ws_srv = await serve(gw.handler, "127.0.0.1", 0, ping_interval=None)
            gw_port = ws_srv.sockets[0].getsockname()[1]
            bridge_srv = await serve(adapter.handler, "127.0.0.1", 0, ping_interval=None)
            bridge_port = bridge_srv.sockets[0].getsockname()[1]
            with patch.dict(os.environ, {"AINEKIO_GATEWAY_PORT": str(gw_port), "AINEKIO_SIMULATOR_PORT": "0", "AINEKIO_DASHBOARD_NO_LOGIN": "0"}):
                dashboard = start_dashboard_server(
                    "127.0.0.1", 0, gateway=gw, event_loop=asyncio.get_running_loop(),
                    password_store=password, token_store=tok, environment_adapter=adapter,
                )
            mgr = dashboard.simulation
            dashboard_thread = threading.Thread(target=dashboard.serve_forever, daemon=True)
            dashboard_thread.start()

            async def simctl(command: str, *, expected: int = 0) -> str:
                path = Path(__file__).resolve().parents[1] / "Master" / "simctl"
                process = await asyncio.create_subprocess_exec(
                    sys.executable, str(path), command, "--port", str(dashboard.server_address[1]),
                    env={**os.environ, "AINEKIO_DASHBOARD_PASSWORD": "simctl-test-password"},
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await process.communicate()
                self.assertEqual(process.returncode, expected, (stdout.decode(), stderr.decode()))
                return stdout.decode()

            bridge = await connect(f"ws://127.0.0.1:{bridge_port}/environment")
            try:
                await bridge.send(json.dumps({"type": "bridge.connect", "version": 1, "token": "simctl-bridge-token"}))
                self.assertEqual(json.loads(await bridge.recv())["type"], "bridge.ready")
                self.assertIn("offline", await simctl("status", expected=1))
                # Competing starts share one Body Control-owned simulator.
                first, second = await asyncio.gather(simctl("start"), simctl("start"))
                self.assertEqual(first, second)
                self.assertIn("MetaHuman: selected ainekio-v2-sim", first)
                started = mgr.status()
                self.assertTrue(started["headless"]["running"])
                self.assertEqual(mgr.start_headless({"reuse_running": True})["headless"]["pid"], started["headless"]["pid"])
                deadline = time.monotonic() + 15.0
                connected = False
                has_imu = False
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.25)
                    st = mgr.status()
                    r_entry = gw.status().get("robots", {}).get("ainekio-v2-sim")
                    if st["robot"]["connected"] and r_entry:
                        connected = True
                        if (r_entry.get("status") or {}).get("imu"):
                            has_imu = True
                            break
                self.assertTrue(connected, f"Headless Chrome did not connect to /robot: {mgr.status()}")
                self.assertTrue(has_imu, "Headless Chrome connected but did not stream 50 Hz IMU telemetry")

                # Same-host browser via LAN IP gets 127.0.0.1 secure-context URLs; distinct LAN client keeps LAN IP
                same_host = mgr.status(request_host="192.168.0.44:8791", client_host="192.168.0.44", include_secrets=True)
                self.assertTrue(same_host["launch"]["local_simulator_url"].startswith("http://127.0.0.1:"))
                other_lan = mgr.status(request_host="192.168.0.44:8791", client_host="192.168.0.99", include_secrets=True)
                self.assertTrue(other_lan["launch"]["local_simulator_url"].startswith("http://192.168.0.44:"))

                # Opening an interactive tab while Solo headless is running automatically stops Solo headless
                tab_prep = mgr.prepare({"model": "v2", "level": "v2_lab", "mp": "solo"}, for_tab=True)
                self.assertTrue(tab_prep["launch"]["stopped_solo_headless"])
                self.assertFalse(tab_prep["headless"]["running"])

                self.assertIn("MetaHuman: selected ainekio-v2-sim", await simctl("start"))
                self.assertIn("Background simulator stopped.", await simctl("stop"))
                self.assertIn("No Body Control background simulator is running.", await simctl("stop"))
            finally:
                await bridge.close()
                await asyncio.to_thread(dashboard.shutdown)
                dashboard.server_close()
                bridge_srv.close()
                await bridge_srv.wait_closed()
                ws_srv.close()
                await ws_srv.wait_closed()

    async def test_headless_browser_reaped_and_profile_cleaned_when_owner_sigkilled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist = tmp_path / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("<!doctype html><title>Sim</title>", encoding="utf-8")

            child_pid_file = tmp_path / "gpu_worker.pid"
            argv_file = tmp_path / "chrome_argv.json"
            fake_chrome = tmp_path / "fake-chrome.py"
            fake_chrome.write_text(
                f"#!{sys.executable}\n"
                "import json, os, subprocess, sys, time\n"
                f"with open({str(argv_file)!r}, 'w', encoding='utf-8') as fh:\n"
                "    json.dump(sys.argv[1:], fh)\n"
                "gpu = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                f"with open({str(child_pid_file)!r}, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(gpu.pid))\n"
                "time.sleep(120)\n",
                encoding="utf-8",
            )
            fake_chrome.chmod(0o755)

            owner_script = (
                "import asyncio, json, sys, threading, time\n"
                "from pathlib import Path\n"
                "from gateway.security import RobotTokenStore\n"
                "from gateway.server.service import GatewayService, GatewayServiceConfig\n"
                "from gateway.simulation import SimulationManager\n"
                "tmp = Path(sys.argv[1])\n"
                "loop = asyncio.new_event_loop()\n"
                "mgr = SimulationManager(\n"
                "    gateway=GatewayService(GatewayServiceConfig(tokens={})),\n"
                "    event_loop=loop,\n"
                "    token_store=RobotTokenStore(tmp / 'tokens.json'),\n"
                "    simulator_port=0,\n"
                "    dist_dir=tmp / 'dist',\n"
                "    chrome_bin=str(tmp / 'fake-chrome.py'),\n"
                ")\n"
                "info = {}\n"
                "def start_on_short_lived_worker_thread():\n"
                "    st = mgr.start_headless({'model': 'v2', 'level': 'v2_lab', 'mp': 'solo'})\n"
                "    info['browser_pid'] = st['headless']['pid']\n"
                "    info['watchdog_pid'] = mgr._headless_proc.pid\n"
                "    info['profile_dir'] = str(mgr._headless_profile_dir)\n"
                "t = threading.Thread(target=start_on_short_lived_worker_thread)\n"
                "t.start()\n"
                "t.join()\n"
                "print(json.dumps(info), flush=True)\n"
                "time.sleep(120)\n"
            )
            owner = subprocess.Popen(
                [sys.executable, "-c", owner_script, str(tmp_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert owner.stdout is not None
                line = await asyncio.to_thread(owner.stdout.readline)
                if not line.strip():
                    err_out = owner.stderr.read() if owner.stderr else ""
                    self.fail(f"Owner exited early: {err_out}")
                info = json.loads(line)
                browser_pid = int(info["browser_pid"])
                watchdog_pid = int(info["watchdog_pid"])
                profile_dir = Path(info["profile_dir"])

                deadline = time.monotonic() + 5.0
                while not child_pid_file.is_file() and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertTrue(child_pid_file.is_file(), "Fake Chrome did not spawn GPU child")
                self.assertIn(
                    "--use-fake-ui-for-media-stream",
                    json.loads(argv_file.read_text(encoding="utf-8")),
                )
                gpu_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

                # Short-lived HTTP worker thread already exited; browser & child must still be alive.
                await asyncio.sleep(0.2)
                os.kill(browser_pid, 0)
                os.kill(gpu_pid, 0)
                self.assertTrue(profile_dir.is_dir())

                # Abrupt SIGKILL of the owner Python process (skips finally / atexit).
                owner.kill()
                await asyncio.to_thread(owner.wait, 5.0)

                def _pid_alive(pid: int) -> bool:
                    try:
                        os.kill(pid, 0)
                        return True
                    except ProcessLookupError:
                        return False

                reap_deadline = time.monotonic() + 6.0
                while time.monotonic() < reap_deadline:
                    if (
                        not _pid_alive(browser_pid)
                        and not _pid_alive(gpu_pid)
                        and not _pid_alive(watchdog_pid)
                        and not profile_dir.exists()
                    ):
                        break
                    await asyncio.sleep(0.05)

                self.assertFalse(_pid_alive(browser_pid), "Headless browser survived owner SIGKILL")
                self.assertFalse(_pid_alive(gpu_pid), "Headless GPU subprocess survived owner SIGKILL")
                self.assertFalse(_pid_alive(watchdog_pid), "Headless watchdog survived owner SIGKILL")
                self.assertFalse(profile_dir.exists(), "Headless profile dir leaked after owner SIGKILL")
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.wait(timeout=2.0)
                if owner.stdout is not None:
                    owner.stdout.close()
                if owner.stderr is not None:
                    owner.stderr.close()

    def test_virtual_firmware_utterance_snapshot_and_camera_boot_parity(self) -> None:
        import numpy as np
        from gateway.neural_gait.native import BodyModel, VirtualBody
        from tests.test_neural_gait_sensors import robot_fixture

        self.assertEqual(
            virtual_default_camera_settings(),
            {
                "on": True,
                "fps": 1,
                "resolution": "VGA",
                "snapshot_resolution": "960P",
                "max_exposure_us": 0,
            },
        )

        robot = robot_fixture()
        robot["feedback"]["stand_enabled"] = True
        body = BodyModel(robot)
        pose = np.array([0.0, -5.46, -62.08] * 4)
        now_us = 1_000_000
        fw = VirtualBody(
            body,
            pose,
            joint_speed_deg_s=60.0 / 0.11,
            motion_rate=1.0,
            balance=False,
            heading_feedback=False,
            balance_tuning=(1.0, 1.0, 0.0, 0.0),
            idle_rest_seconds=0,
            now_us=now_us,
            full_parity=True,
        )
        try:
            fw.lib.virtual_body_open(1, now_us)
            fw.receive({"t": "welcome", "ver": 1, "epoch": 1, "profile": "home", "command_deadline_v1": True}, 1, now_us)
            fake_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

            # 1. Camera boots OFF matching physical ESP32-P4 camera.c
            boot_stream = fw.camera_frame(now_us, fake_jpeg, origin="none", res="VGA")
            self.assertEqual(boot_stream["packet"], b"")
            self.assertIsNone(boot_stream["meta"])

            # 2. Gateway 1 FPS VGA camera command enables streaming & 960P still resolution
            now_us += 20_000
            ack = fw.receive(
                {
                    "t": "cam",
                    "seq": 1,
                    "epoch": 1,
                    "deadline_ms": 5000,
                    "on": True,
                    "fps": 1,
                    "res": "VGA",
                    "snapshot_res": "960P",
                },
                1,
                now_us,
            )
            self.assertEqual(ack[0]["t"], "ack")
            cam_actions = fw.media_actions()
            self.assertEqual(cam_actions[0]["kind"], "camera")
            self.assertEqual(cam_actions[0]["fps"], 1)
            live_stream = fw.camera_frame(now_us, fake_jpeg, origin="none", res="VGA", frame_completed_us=now_us, boot_id=7)
            self.assertEqual(live_stream["meta"]["fps"], 1)
            self.assertEqual(live_stream["meta"]["res"], "VGA")
            self.assertEqual(live_stream["meta"]["boot_id"], 7)
            self.assertTrue(len(live_stream["packet"]) > len(fake_jpeg))

            # 3. Utterance 1 (>= 300 ms): origin_id matches first PCM counter (0) and triggers 960P audio snapshot
            vad_open_1 = fw.mic_gate(now_us, open=True)
            self.assertEqual(vad_open_1, {"t": "event", "name": "vad_open", "origin_id": 0})
            tone_pcm = (np.full(320, 4096, dtype="<i2")).tobytes()
            for _ in range(16):
                now_us += 20_000
                pkt = fw.mic_frame(now_us, tone_pcm)
                self.assertEqual(len(pkt), 645)
            hb = fw.heartbeat(now_us, pong=True)
            self.assertTrue(hb["audio"]["capturing"])
            self.assertGreater(hb["audio"]["rms"], 0.05)

            vad_close_1 = fw.mic_gate(now_us, open=False)
            self.assertEqual(vad_close_1, {"t": "event", "name": "vad_close", "origin_id": 0})
            snap_actions = fw.media_actions()
            self.assertEqual(len(snap_actions), 1)
            self.assertEqual(snap_actions[0]["kind"], "snapshot")
            self.assertEqual(snap_actions[0]["origin"], "audio")
            self.assertEqual(snap_actions[0]["origin_id"], 0)
            self.assertEqual(snap_actions[0]["res"], "960P")

            audio_still = fw.camera_frame(
                now_us,
                fake_jpeg,
                origin="audio",
                origin_id=snap_actions[0]["origin_id"],
                res=snap_actions[0]["res"],
                frame_completed_us=now_us,
                boot_id=7,
            )
            self.assertEqual(audio_still["meta"]["origin"], "audio")
            self.assertEqual(audio_still["meta"]["origin_id"], 0)
            self.assertEqual(audio_still["meta"]["fps"], 0)
            self.assertEqual(audio_still["meta"]["res"], "960P")
            self.assertIsNone(audio_still["done"])

            # 4. Utterance 2 picks up monotonic microphone_counter = 16
            now_us += 20_000
            vad_open_2 = fw.mic_gate(now_us, open=True)
            self.assertEqual(vad_open_2, {"t": "event", "name": "vad_open", "origin_id": 16})
            now_us += 320_000
            vad_close_2 = fw.mic_gate(now_us, open=False)
            self.assertEqual(vad_close_2, {"t": "event", "name": "vad_close", "origin_id": 16})
            snap_actions_2 = fw.media_actions()
            self.assertEqual(snap_actions_2[0]["origin_id"], 16)
        finally:
            fw.close()

    async def test_typed_room_chat_and_operator_text_attach_firmware_snapshot_visual(self) -> None:
        import numpy as np
        from gateway.neural_gait.native import BodyModel, VirtualBody
        from tests.test_neural_gait_sensors import robot_fixture

        fake_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        robot = robot_fixture()
        robot["feedback"]["stand_enabled"] = True
        body = BodyModel(robot)
        pose = np.array([0.0, -5.46, -62.08] * 4)
        now_us = 1_000_000
        fw = VirtualBody(
            body,
            pose,
            joint_speed_deg_s=60.0 / 0.11,
            motion_rate=1.0,
            balance=False,
            heading_feedback=False,
            balance_tuning=(1.0, 1.0, 0.0, 0.0),
            idle_rest_seconds=0,
            now_us=now_us,
            full_parity=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            gw = GatewayService(GatewayServiceConfig(tokens={"ainekio-v2-sim": "tok-sim"}))
            adapter = EnvironmentAdapter(
                gw,
                EnvironmentAdapterConfig(
                    token="bridge-tok-1234567890",
                    receipt_path=str(Path(tmp) / "receipts.sqlite"),
                    session_id="s1",
                ),
            )

            async def route(ws, path):
                if path == "/environment":
                    await adapter.handler(ws)
                else:
                    await gw.handler(ws, path)

            ws_srv = await serve(route, "127.0.0.1", 0, ping_interval=None)
            port = ws_srv.sockets[0].getsockname()[1]
            robot_pump_task: asyncio.Task[None] | None = None
            try:
                async with (
                    connect(f"ws://127.0.0.1:{port}/robot") as sim_ws,
                    connect(f"ws://127.0.0.1:{port}/environment") as env_ws,
                ):
                    fw.lib.virtual_body_open(1, now_us)
                    hello = fw.hello("ainekio-v2-sim", "tok-sim", now_us)
                    hello["features"] = [*hello["features"], "room_chat_v1"]
                    await sim_ws.send(json.dumps(hello))
                    welcome_raw = await sim_ws.recv()
                    fw.receive(welcome_raw, 1, now_us)
                    await sim_ws.send(json.dumps(fw.status(now_us)))

                    async def pump_robot():
                        nonlocal now_us
                        while True:
                            incoming = await sim_ws.recv()
                            if isinstance(incoming, str):
                                now_us += 20_000
                                for reply in fw.receive(incoming, 1, now_us):
                                    await sim_ws.send(json.dumps(reply))
                                for act in fw.media_actions():
                                    if act.get("kind") == "snapshot":
                                        res = fw.camera_frame(
                                            now_us,
                                            fake_jpeg,
                                            origin=act.get("origin", "request"),
                                            origin_id=int(act.get("origin_id") or act.get("seq") or 0),
                                            res=str(act.get("res") or "960P"),
                                            frame_completed_us=now_us,
                                            boot_id=1,
                                        )
                                        if res["meta"]:
                                            await sim_ws.send(json.dumps(res["meta"]))
                                        if res["packet"]:
                                            await sim_ws.send(res["packet"])
                                        if res["done"]:
                                            await sim_ws.send(json.dumps(res["done"]))

                    robot_pump_task = asyncio.create_task(pump_robot())

                    # Authenticate Environment Bridge
                    await env_ws.send(json.dumps({"type": "bridge.connect", "version": 1, "token": "bridge-tok-1234567890"}))
                    ready_msg = json.loads(await asyncio.wait_for(env_ws.recv(), timeout=2.0))
                    self.assertEqual(ready_msg["type"], "bridge.ready")

                    async def next_player_observation() -> dict[str, object]:
                        while True:
                            raw_msg = await asyncio.wait_for(env_ws.recv(), timeout=3.0)
                            if not isinstance(raw_msg, str):
                                continue
                            msg = json.loads(raw_msg)
                            if msg.get("type") == "environment.observation":
                                obs = msg["observation"]
                                await env_ws.send(
                                    json.dumps(
                                        {
                                            "type": "environment.observation.ack",
                                            "version": 1,
                                            "observationId": obs["id"],
                                        }
                                    )
                                )
                                if obs.get("text"):
                                    return obs

                    # 1. Body Control typed turn -> captures firmware still and pairs visual with text
                    send_task = asyncio.create_task(adapter.submit_operator_text("what do toy see?"))
                    obs1 = await next_player_observation()
                    await send_task
                    self.assertEqual(obs1["text"][0]["text"], "what do toy see?")
                    self.assertIsNotNone(obs1.get("visual"))
                    self.assertTrue(str(obs1["visual"]["dataUrl"]).startswith("data:image/jpeg;base64,"))
                    self.assertEqual(obs1["visual"]["metadata"]["correlationId"], obs1["text"][0]["id"])

                    # 2. Simulator room_chat turn -> captures firmware still and pairs visual with text
                    await sim_ws.send(
                        json.dumps(
                            {
                                "t": "event",
                                "name": "room_chat",
                                "id": "sim-turn-2",
                                "sender": "Operator",
                                "text": "please walk forward",
                            }
                        )
                    )
                    obs2 = await next_player_observation()
                    self.assertEqual(obs2["text"][0]["text"], "please walk forward")
                    self.assertNotIn("[Operator]", obs2["text"][0]["text"])
                    self.assertIsNotNone(obs2.get("visual"))
                    self.assertEqual(obs2["visual"]["metadata"]["correlationId"], "room-chat:sim-turn-2")
            finally:
                if robot_pump_task is not None:
                    robot_pump_task.cancel()
                    await asyncio.gather(robot_pump_task, return_exceptions=True)
                ws_srv.close()
                await ws_srv.wait_closed()
                fw.close()

    async def test_simultaneous_body_control_and_local_cockpit_locomotion(self) -> None:
        chrome = find_chrome_binary()
        dist = default_simulator_dist_dir()
        if chrome is None or not (dist / "index.html").is_file():
            self.skipTest("Chrome binary or built simulator dist unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tok = RobotTokenStore(tmp_path / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}), token_store=tok)
            ws_srv = await serve(gw.handler, "127.0.0.1", 0, ping_interval=None)
            gw_port = ws_srv.sockets[0].getsockname()[1]
            mgr = SimulationManager(
                gateway=gw,
                event_loop=asyncio.get_running_loop(),
                token_store=tok,
                gateway_port=gw_port,
                simulator_port=0,
                dist_dir=dist,
                chrome_bin=chrome,
            )
            import socket

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                cdp_port = s.getsockname()[1]

            profile_dir = tmp_path / "chrome-profile"
            proc: subprocess.Popen[bytes] | None = None
            try:
                mgr.prepare({"model": "v2", "level": "v2_lab", "mp": "solo"}, for_tab=True)
                mgr.ensure_local_server()
                launch_url = mgr.status(include_secrets=True)["launch"]["local_simulator_url"]
                self.assertIsNotNone(launch_url)
                proc = subprocess.Popen(
                    [
                        chrome,
                        "--headless=new",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-gpu-sandbox",
                        "--enable-webgl",
                        "--ignore-gpu-blocklist",
                        "--enable-unsafe-swiftshader",
                        "--window-size=960,720",
                        f"--user-data-dir={profile_dir}",
                        f"--remote-debugging-port={cdp_port}",
                        str(launch_url),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )

                # Wait for simulator to connect to GatewayService (/robot)
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    r_entry = gw.status().get("robots", {}).get("ainekio-v2-sim")
                    if r_entry and r_entry.get("connected") and (r_entry.get("status") or {}).get("imu"):
                        break
                    await asyncio.sleep(0.2)
                else:
                    self.fail(f"Simulator did not connect to GatewayService: {gw.status()}")

                def _fetch_page_ws() -> str:
                    conn = http.client.HTTPConnection("127.0.0.1", cdp_port, timeout=5)
                    try:
                        conn.request("GET", "/json")
                        targets = json.loads(conn.getresponse().read())
                    finally:
                        conn.close()
                    for t in targets:
                        if t.get("type") == "page" and str(t.get("url", "")).startswith("http://127.0.0.1:"):
                            return str(t["webSocketDebuggerUrl"])
                    raise AssertionError(f"Simulator page target not found in {targets}")

                cdp_ws_url = await asyncio.to_thread(_fetch_page_ws)
                cdp_id = 0

                async with connect(cdp_ws_url) as cdp:
                    async def eval_js(expression: str) -> object:
                        nonlocal cdp_id
                        cdp_id += 1
                        req_id = cdp_id
                        await cdp.send(
                            json.dumps(
                                {
                                    "id": req_id,
                                    "method": "Runtime.evaluate",
                                    "params": {"expression": expression, "returnByValue": True},
                                }
                            )
                        )
                        while True:
                            msg = json.loads(await asyncio.wait_for(cdp.recv(), timeout=5.0))
                            if msg.get("id") == req_id:
                                res = msg.get("result", {}).get("result", {})
                                return res.get("value")

                    # 1. Wait until Cockpit UI & Body Control session are both ready and enabled
                    ui_state: dict[str, object] | None = None
                    ui_deadline = time.monotonic() + 10.0
                    while time.monotonic() < ui_deadline:
                        cand_ui = await eval_js(
                            """(() => {
                                const snap = window.__ainekioSim?.getSnapshot?.();
                                if (!snap) return null;
                                const walkBtn = document.querySelector('[data-testid="btn-walk-fwd"]');
                                const standBtn = document.querySelector('[data-testid="btn-stand"]');
                                const stopBtn = document.querySelector('[data-testid="btn-stop"]');
                                const faceBtn = document.querySelector('[data-testid="face-happy"]');
                                return {
                                    ready: snap.ready,
                                    bcConnected: snap.control.connected,
                                    mode: snap.control.mode,
                                    walkDisabled: walkBtn ? walkBtn.disabled : true,
                                    standDisabled: standBtn ? standBtn.disabled : true,
                                    stopDisabled: stopBtn ? stopBtn.disabled : true,
                                    faceDisabled: faceBtn ? faceBtn.disabled : true,
                                    rootPos: snap.state ? snap.state.rootPosMj : null,
                                    simTimeS: snap.state ? snap.state.simTimeS : 0,
                                };
                            })()"""
                        )
                        if (
                            isinstance(cand_ui, dict)
                            and cand_ui.get("ready")
                            and cand_ui.get("bcConnected")
                            and cand_ui.get("rootPos") is not None
                        ):
                            ui_state = cand_ui
                            break
                        await asyncio.sleep(0.1)
                    assert isinstance(ui_state, dict), f"Cockpit UI never became ready: {ui_state}"
                    self.assertTrue(ui_state["ready"])
                    self.assertTrue(ui_state["bcConnected"])
                    self.assertEqual(ui_state["mode"], "body-control")
                    self.assertFalse(ui_state["walkDisabled"])
                    self.assertFalse(ui_state["standDisabled"])
                    self.assertFalse(ui_state["stopDisabled"])
                    self.assertFalse(ui_state["faceDisabled"])
                    start_pos = ui_state["rootPos"]
                    assert isinstance(start_pos, list)

                    # Verify default icon-first HUD workspace, Comms open by default,
                    # low default music volume, & top-right hamburger menu
                    hud_dom = await eval_js(
                        """(() => {
                            const snap = window.__ainekioSim?.getSnapshot?.();
                            const root = document.querySelector('.sim-root');
                            const defaultMode = root?.getAttribute('data-label-mode');
                            const driveOpen = Boolean(document.querySelector('[data-testid="panel-drive"]'));
                            const posesOpen = Boolean(document.querySelector('[data-testid="panel-poses"]'));
                            const visionOpen = Boolean(document.querySelector('[data-testid="panel-vision"]'));
                            const telemetryOpen = Boolean(document.querySelector('[data-testid="panel-telemetry"]'));
                            const sandboxOpen = Boolean(document.querySelector('[data-testid="panel-sandbox"]'));
                            const commsOpen = Boolean(document.querySelector('[data-testid="comms-hud"]'));
                            document.querySelector('[data-testid="hamburger-menu-btn"]').click();
                            return {
                                defaultMode,
                                driveOpen,
                                posesOpen,
                                visionOpen,
                                telemetryOpen,
                                sandboxOpen,
                                commsOpen,
                                musicVolume: snap?.audio?.musicVolume,
                                ambienceVolume: snap?.audio?.ambienceVolume,
                                sfxVolume: snap?.audio?.sfxVolume,
                            };
                        })()"""
                    )
                    assert isinstance(hud_dom, dict)
                    self.assertEqual(hud_dom["defaultMode"], "icons")
                    self.assertTrue(hud_dom["driveOpen"])
                    self.assertTrue(hud_dom["posesOpen"])
                    self.assertFalse(hud_dom["visionOpen"])
                    self.assertFalse(hud_dom["telemetryOpen"])
                    self.assertFalse(hud_dom["sandboxOpen"])
                    self.assertTrue(hud_dom["commsOpen"])
                    self.assertLessEqual(float(hud_dom["musicVolume"]), 0.2)
                    self.assertAlmostEqual(float(hud_dom["ambienceVolume"]), 0.45, places=2)
                    self.assertAlmostEqual(float(hud_dom["sfxVolume"]), 0.8, places=2)

                    await asyncio.sleep(0.05)
                    menu_dom = await eval_js(
                        """(() => {
                            const menu = document.querySelector('[data-testid="hamburger-menu"]');
                            const docsHref = menu?.querySelector('[data-testid="docs-site-link"]')?.getAttribute('href');
                            const engineHref = menu?.querySelector('[data-testid="github-engine-star-link"]')?.getAttribute('href');
                            const botHref = menu?.querySelector('[data-testid="github-star-link"]')?.getAttribute('href');
                            menu?.querySelector('[data-testid="toggle-show-labels"]')?.click();
                            return { open: Boolean(menu), docsHref, engineHref, botHref };
                        })()"""
                    )
                    assert isinstance(menu_dom, dict)
                    self.assertTrue(menu_dom["open"])
                    self.assertEqual(menu_dom["docsHref"], "https://ainek.io/")
                    self.assertEqual(menu_dom["engineHref"], "https://github.com/Greg-Aster/ainekio-engine")
                    self.assertEqual(menu_dom["botHref"], "https://github.com/Greg-Aster/Ainekio-bot")
                    await asyncio.sleep(0.05)
                    toggled_mode = await eval_js(
                        """(() => {
                            const mode = document.querySelector('.sim-root')?.getAttribute('data-label-mode');
                            document.querySelector('[data-testid="toggle-show-labels"]')?.click();
                            document.querySelector('[data-testid="hamburger-menu-btn"]')?.click();
                            return mode;
                        })()"""
                    )
                    self.assertEqual(toggled_mode, "labels")

                    # 2. Click ▲ Walk in Cockpit while Body Control is connected
                    await eval_js("""document.querySelector('[data-testid="btn-walk-fwd"]').click()""")
                    walk_state: dict[str, object] | None = None
                    walk_deadline = time.monotonic() + 15.0
                    while time.monotonic() < walk_deadline:
                        await asyncio.sleep(0.2)
                        cand = await eval_js(
                            """(() => {
                                const snap = window.__ainekioSim.getSnapshot();
                                return {
                                    bcConnected: snap.control.connected,
                                    log: snap.lastCommandLog,
                                    role: snap.state.neural.activeRole,
                                    hostSamples: snap.state.neural.hostSamplesSent,
                                    hostNaks: snap.state.neural.hostNakCount,
                                    face: snap.state.face.name,
                                    rootPos: snap.state.rootPosMj,
                                };
                            })()"""
                        )
                        if isinstance(cand, dict) and int(cand["hostSamples"]) >= 60:
                            walk_state = cand
                            break
                    assert isinstance(walk_state, dict), "Timed out waiting for 60 Neural Gait samples"
                    self.assertTrue(walk_state["bcConnected"], walk_state)
                    self.assertEqual(walk_state["role"], "gait", walk_state)
                    self.assertEqual(walk_state["hostNaks"], 0)
                    dx = float(walk_state["rootPos"][0]) - float(start_pos[0])
                    dy = float(walk_state["rootPos"][1]) - float(start_pos[1])
                    self.assertGreater((dx * dx + dy * dy) ** 0.5, 0.03)

                    # Concurrent Body Control face expression while local walk is actively running
                    face_seq = await gw.queue_intent(
                        "face",
                        {"expr": "love", "timeout_ms": 8000},
                        robot_id="ainekio-v2-sim",
                    )
                    face_res = await gw.wait_terminal(face_seq, robot_id="ainekio-v2-sim", timeout=6.0)
                    self.assertEqual(face_res["t"], "done", face_res)
                    after_face: dict[str, object] | None = None
                    face_deadline = time.monotonic() + 3.0
                    while time.monotonic() < face_deadline:
                        cand_face = await eval_js("""window.__ainekioSim.getSnapshot().state""")
                        if (
                            isinstance(cand_face, dict)
                            and (cand_face.get("face") or {}).get("name") == "love"
                        ):
                            after_face = cand_face
                            break
                        await asyncio.sleep(0.05)
                    assert isinstance(after_face, dict), f"Face did not update to love: {cand_face}"
                    self.assertEqual(after_face["neural"]["activeRole"], "gait")
                    self.assertEqual(after_face["face"]["name"], "love", after_face)

                    # 3. Body Control walk command replaces local walk cleanly, and Cockpit Stop
                    # cancels the Body Control walk with an authentic cancelled receipt (zero stale NAKs).
                    bc_walk_seq = await gw.queue_intent(
                        "walk",
                        {"dir": "fwd", "steps": 0, "gait": "walk", "speed": 80, "forward": 80, "turn": 0},
                        robot_id="ainekio-v2-sim",
                    )
                    ack_res = await gw._connection("ainekio-v2-sim").wait_acknowledged(
                        bc_walk_seq, timeout=6.0
                    )
                    self.assertEqual(ack_res["t"], "ack", ack_res)
                    await eval_js("""document.querySelector('[data-testid="btn-stop"]').click()""")
                    terminal = await gw.wait_terminal(bc_walk_seq, robot_id="ainekio-v2-sim", timeout=6.0)
                    self.assertEqual(terminal["t"], "cancelled", terminal)
                    self.assertEqual(terminal["code"], "stop")

                    # 4. Subsequent Body Control command still succeeds (monotonic sequence preserved)
                    stand_seq = await gw.queue_intent("stand", robot_id="ainekio-v2-sim")
                    stand_done = await gw.wait_terminal(stand_seq, robot_id="ainekio-v2-sim", timeout=6.0)
                    self.assertEqual(stand_done["t"], "done")
                    self.assertTrue(gw.status()["robots"]["ainekio-v2-sim"]["connected"])
            finally:
                if proc is not None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                    except OSError:
                        proc.terminate()
                    try:
                        await asyncio.to_thread(proc.wait, 5.0)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        except OSError:
                            proc.kill()
                        await asyncio.to_thread(proc.wait, 5.0)
                mgr.close()
                ws_srv.close()
                await ws_srv.wait_closed()

    async def test_cross_origin_static_body_control_bearer_auth_and_cors_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pw_store = DashboardPasswordStore(tmp_path / "auth.json")
            pw_store.set_password("static-web-secret-2026")
            token_store = RobotTokenStore(tmp_path / "tokens.json")
            gw = GatewayService(GatewayServiceConfig(tokens={}), token_store=token_store)
            srv = start_dashboard_server(
                "127.0.0.1",
                0,
                gateway=gw,
                event_loop=asyncio.get_running_loop(),
                password_store=pw_store,
                token_store=token_store,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            port = int(srv.server_address[1])
            try:
                def run_http():
                    # 1. Preflight from https://simulator.ainek.io succeeds
                    c1 = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c1.request(
                        "OPTIONS",
                        "/api/status",
                        headers={
                            "Origin": "https://simulator.ainek.io",
                            "Access-Control-Request-Method": "POST",
                            "Access-Control-Request-Headers": "Authorization, X-Ainekio-CSRF, Content-Type",
                        },
                    )
                    r1 = c1.getresponse()
                    r1.read()
                    acao = r1.getheader("Access-Control-Allow-Origin")
                    c1.close()

                    # 2. Untrusted cross-origin POST is rejected with 403
                    c_bad = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c_bad.request(
                        "POST",
                        "/api/login",
                        body=json.dumps({"password": "static-web-secret-2026"}),
                        headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
                    )
                    r_bad = c_bad.getresponse()
                    r_bad.read()
                    c_bad.close()

                    # 3. Login from https://simulator.ainek.io returns Bearer token + CSRF
                    c2 = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c2.request(
                        "POST",
                        "/api/login",
                        body=json.dumps({"password": "static-web-secret-2026"}),
                        headers={"Origin": "https://simulator.ainek.io", "Content-Type": "application/json"},
                    )
                    r2 = c2.getresponse()
                    login_body = json.loads(r2.read())
                    c2.close()

                    # 4. Authenticated GET & POST using Authorization: Bearer <token> (zero Cookie header!)
                    c3 = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c3.request(
                        "GET",
                        "/api/status",
                        headers={
                            "Origin": "https://simulator.ainek.io",
                            "Authorization": f"Bearer {login_body['token']}",
                        },
                    )
                    r3 = c3.getresponse()
                    status_body = json.loads(r3.read())
                    c3.close()

                    c4 = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    c4.request(
                        "POST",
                        "/api/simulation",
                        body=json.dumps({"op": "set_standby", "room": "ainekio-world", "auto_standby": True}),
                        headers={
                            "Origin": "https://simulator.ainek.io",
                            "Authorization": f"Bearer {login_body['token']}",
                            "X-Ainekio-CSRF": login_body["csrf"],
                            "Content-Type": "application/json",
                        },
                    )
                    r4 = c4.getresponse()
                    sim_body = json.loads(r4.read())
                    c4.close()
                    return r1.status, acao, r_bad.status, r2.status, login_body, r3.status, status_body, r4.status, sim_body

                s1, acao, s_bad, s2, login_body, s3, status_body, s4, sim_body = await asyncio.to_thread(run_http)
                self.assertEqual(s1, 204)
                self.assertEqual(acao, "https://simulator.ainek.io")
                self.assertEqual(s_bad, 403)
                self.assertEqual(s2, 200)
                self.assertTrue(login_body.get("token"))
                self.assertTrue(login_body.get("csrf"))
                self.assertEqual(s3, 200)
                self.assertIn("simulation", status_body)
                self.assertEqual(s4, 200)
                self.assertTrue(sim_body["standby"]["auto_standby"])
                self.assertEqual(sim_body["settings"]["room"], "ainekio-world")
            finally:
                srv.shutdown()
                srv.server_close()

    async def test_standby_supervisor_defaults_off_across_physical_connect_and_disconnect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist = tmp_path / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("<!doctype html><title>Sim</title>", encoding="utf-8")

            fake_chrome = tmp_path / "fake-chrome.py"
            fake_chrome.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(120)\n", encoding="utf-8")
            fake_chrome.chmod(0o755)

            token_store = RobotTokenStore(tmp_path / "tokens.json")
            phys_token = token_store.generate("ainekio-01")
            gw = GatewayService(GatewayServiceConfig(tokens=token_store.snapshot()), token_store=token_store)
            ws_srv = await serve(gw.handler, "127.0.0.1", 0)
            gw_port = int(ws_srv.sockets[0].getsockname()[1])

            mgr = SimulationManager(
                gateway=gw,
                event_loop=asyncio.get_running_loop(),
                token_store=token_store,
                gateway_port=gw_port,
                simulator_port=0,
                dist_dir=dist,
                chrome_bin=str(fake_chrome),
                initial_settings={"standby_resume_delay_s": 0.05},
            )
            try:
                self.assertFalse(mgr.status()["standby"]["auto_standby"])
                mgr.start_standby_supervisor(poll_interval_s=0.05)
                await asyncio.sleep(0.2)
                self.assertFalse(mgr.status()["headless"]["running"])
                self.assertFalse(mgr.status()["local_server"]["running"])

                # Connect and disconnect physical robot -> headless simulator must remain OFF
                phys_ws = await connect(f"ws://127.0.0.1:{gw_port}/robot", ping_interval=None)
                await phys_ws.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "ver": 1,
                            "id": "ainekio-01",
                            "auth": phys_token,
                            "fw": "p4-0.9.0",
                            "model": "v2-12servo",
                            "features": ["walk_v1"],
                        }
                    )
                )
                self.assertEqual(json.loads(await phys_ws.recv())["t"], "welcome")
                await asyncio.sleep(0.1)
                await phys_ws.close()
                await asyncio.sleep(0.25)
                self.assertFalse(mgr.status()["headless"]["running"])
                self.assertFalse(mgr.status()["standby"]["auto_standby"])
            finally:
                mgr.close()
                ws_srv.close()
                await ws_srv.wait_closed()

    async def test_standby_supervisor_auto_starts_room_parks_for_physical_robot_and_auto_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dist = tmp_path / "dist"
            dist.mkdir()
            (dist / "index.html").write_text("<!doctype html><title>Sim</title>", encoding="utf-8")

            fake_chrome = tmp_path / "fake-chrome.py"
            fake_chrome.write_text(
                "#!/usr/bin/env python3\n"
                "import time\n"
                "time.sleep(120)\n",
                encoding="utf-8",
            )
            fake_chrome.chmod(0o755)

            token_store = RobotTokenStore(tmp_path / "tokens.json")
            phys_token = token_store.generate("ainekio-01")
            sim_token = token_store.generate("ainekio-v2-sim")
            gw = GatewayService(GatewayServiceConfig(tokens=token_store.snapshot()), token_store=token_store)
            adapter = EnvironmentAdapter(
                gw,
                EnvironmentAdapterConfig(
                    token="env-token-standby-test",
                    receipt_path=str(tmp_path / "receipts.sqlite"),
                    session_id="ainekio-01",
                ),
            )
            # Simulate a pinned virtual robot preference to verify physical takeover clears it
            adapter._preferred_robot_id = "ainekio-v2-sim"

            ws_srv = await serve(gw.handler, "127.0.0.1", 0)
            gw_port = int(ws_srv.sockets[0].getsockname()[1])

            mgr = SimulationManager(
                gateway=gw,
                event_loop=asyncio.get_running_loop(),
                token_store=token_store,
                gateway_port=gw_port,
                simulator_port=0,
                dist_dir=dist,
                chrome_bin=str(fake_chrome),
                initial_settings={"auto_standby": True, "standby_resume_delay_s": 0.15},
            )
            try:
                mgr.start_standby_supervisor(poll_interval_s=0.05)

                # 1. Auto-starts 24/7 multiplayer room 'ainekio-world' immediately on boot
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st = mgr.status()
                    if st["headless"]["running"]:
                        break
                    await asyncio.sleep(0.05)
                st = mgr.status()
                self.assertTrue(st["headless"]["running"])
                self.assertEqual(st["headless"]["config"]["mp"], "host")
                self.assertEqual(st["headless"]["config"]["room"], "ainekio-world")
                self.assertNotIn("room_key", st["settings"])
                st_sec = mgr.status(include_secrets=True)
                self.assertTrue(st_sec["launch"]["room_key"])
                self.assertIn("roomKey=", st_sec["launch"]["remote_viewer_url"])

                # Connect a virtual /robot session alongside headless to verify disconnect_virtual_robots
                sim_ws = await connect(f"ws://127.0.0.1:{gw_port}/robot", ping_interval=None)
                await sim_ws.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "ver": 1,
                            "id": "ainekio-v2-sim",
                            "auth": sim_token,
                            "fw": "virtual-wasm-v2",
                            "model": "v2-12servo",
                            "features": ["walk_v1", "room_chat_v1"],
                        }
                    )
                )
                sim_welcome = json.loads(await sim_ws.recv())
                self.assertEqual(sim_welcome["t"], "welcome")
                self.assertEqual(adapter._selected_robot()[0], "ainekio-v2-sim")

                # 2. Physical robot powers on & connects -> headless stops, virtual socket disconnects, adapter selects ainekio-01!
                phys_ws = await connect(f"ws://127.0.0.1:{gw_port}/robot", ping_interval=None)
                await phys_ws.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "ver": 1,
                            "id": "ainekio-01",
                            "auth": phys_token,
                            "fw": "p4-0.9.0",
                            "model": "v2-12servo",
                            "features": ["walk_v1"],
                        }
                    )
                )
                phys_welcome = json.loads(await phys_ws.recv())
                self.assertEqual(phys_welcome["t"], "welcome")

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st_phys = mgr.status()
                    if (
                        not st_phys["headless"]["running"]
                        and st_phys["standby"]["parked_for_physical"]
                        and "ainekio-v2-sim" not in gw.status()["robots"]
                    ):
                        break
                    await asyncio.sleep(0.05)
                st_phys = mgr.status()
                self.assertFalse(st_phys["headless"]["running"])
                self.assertTrue(st_phys["standby"]["parked_for_physical"])
                self.assertEqual(adapter._selected_robot()[0], "ainekio-01")
                self.assertIsNone(adapter._preferred_robot_id)

                # 3. Physical robot disconnects -> after resume_delay_s (0.15s), 24/7 standby simulator automatically resumes!
                await phys_ws.close()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st_resumed = mgr.status()
                    if st_resumed["headless"]["running"] and not st_resumed["standby"]["parked_for_physical"]:
                        break
                    await asyncio.sleep(0.05)
                st_resumed = mgr.status()
                self.assertTrue(st_resumed["headless"]["running"])
                self.assertEqual(st_resumed["headless"]["config"]["room"], "ainekio-world")

                # 4. Manual stop_headless permanently disables auto_standby across future physical disconnects
                stopped = mgr.stop_headless()
                self.assertFalse(stopped["headless"]["running"])
                self.assertFalse(stopped["standby"]["auto_standby"])
                phys_ws2 = await connect(f"ws://127.0.0.1:{gw_port}/robot", ping_interval=None)
                await phys_ws2.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "ver": 1,
                            "id": "ainekio-01",
                            "auth": phys_token,
                            "fw": "p4-0.9.0",
                            "model": "v2-12servo",
                            "features": ["walk_v1"],
                        }
                    )
                )
                self.assertEqual(json.loads(await phys_ws2.recv())["t"], "welcome")
                await asyncio.sleep(0.1)
                await phys_ws2.close()
                await asyncio.sleep(0.3)
                self.assertFalse(mgr.status()["headless"]["running"])
            finally:
                mgr.close()
                await adapter.aclose()
                ws_srv.close()
                await ws_srv.wait_closed()


if __name__ == "__main__":
    unittest.main()
