from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from uuid import uuid4

import websockets

from gateway.cloud_uplink import (
    decode_uplink_binary_frame,
    encode_uplink_binary_frame,
    run_uplink_session,
)
from gateway.dashboard.auth import AuditLog
from gateway.dashboard.server import start_dashboard_server
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.hotspot import RobotHotspot
from gateway.security import DashboardPasswordStore, RobotTokenStore
from gateway.server.service import GatewayService, GatewayServiceConfig


class CloudUplinkEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_uplink_multiplexes_robot_environment_and_dashboard_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            password_store = DashboardPasswordStore(data_dir / "dashboard-auth.json")
            password_store.set_password("operator-test-password-123")
            token_store = RobotTokenStore(data_dir / "robot-tokens.json")
            robot_token = token_store.generate("ainekio-01")
            adapter_token = "env-adapter-secret-token"
            audit_log = AuditLog(data_dir / "operations.jsonl")

            loop = asyncio.get_running_loop()
            service = GatewayService(
                GatewayServiceConfig(tokens=token_store.snapshot(), profile="home"),
                token_store=token_store,
            )
            adapter = EnvironmentAdapter(
                service,
                EnvironmentAdapterConfig(
                    token=adapter_token,
                    receipt_path=str(data_dir / "environment-actions.sqlite"),
                    session_id="ainekio-01",
                ),
            )
            dashboard = start_dashboard_server(
                "127.0.0.1",
                0,
                gateway=service,
                event_loop=loop,
                password_store=password_store,
                token_store=token_store,
                audit_log=audit_log,
                hotspot=RobotHotspot(),
                environment_adapter=adapter,
            )
            dashboard.simulation.configure_cloud_target(
                robot_ws_url="wss://body.ainek.io/robot",
                simulator_url="https://simulator.ainek.io/",
            )
            dash_thread = threading.Thread(target=dashboard.serve_forever, daemon=True)
            dash_thread.start()

            hub_received: asyncio.Queue[str | bytes] = asyncio.Queue()
            hub_ws_holder: list[websockets.WebSocketServerProtocol] = []

            async def mock_hub_handler(ws):
                raw_hello = await ws.recv()
                hello = json.loads(raw_hello)
                self.assertEqual(hello["op"], "uplink.hello")
                self.assertEqual(hello["token"], adapter_token)
                self.assertIn("ainekio-01", hello["robot_tokens"])
                self.assertTrue(hello["simulation"]["room_key"])
                await ws.send(
                    json.dumps(
                        {
                            "op": "uplink.welcome",
                            "version": 1,
                            "public_origin": "https://body.ainek.io",
                        }
                    )
                )
                hub_ws_holder.append(ws)
                try:
                    async for frame in ws:
                        await hub_received.put(frame)
                except Exception:
                    pass

            hub_server = await websockets.serve(mock_hub_handler, "127.0.0.1", 0)
            hub_port = hub_server.sockets[0].getsockname()[1]
            stop_future: asyncio.Future[None] = loop.create_future()

            uplink_task = asyncio.create_task(
                run_uplink_session(
                    uplink_url=f"ws://127.0.0.1:{hub_port}/uplink",
                    adapter_token=adapter_token,
                    gateway_instance="testinst",
                    service=service,
                    adapter=adapter,
                    dashboard=dashboard,
                    password_store_path=password_store.path,
                    token_store=token_store,
                    stop_future=stop_future,
                )
            )

            try:
                for _ in range(100):
                    if uplink_task.done():
                        uplink_task.result()
                    if hub_ws_holder:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(hub_ws_holder, "Uplink did not connect to mock hub")
                hub_ws = hub_ws_holder[0]

                # 1. Multiplex a /robot connection over /uplink
                robot_ch = str(uuid4())
                await hub_ws.send(
                    json.dumps({"op": "ws.open", "ch": robot_ch, "path": "/robot", "remote": "203.0.113.5"})
                )
                await hub_ws.send(
                    json.dumps(
                        {
                            "op": "ws.text",
                            "ch": robot_ch,
                            "data": json.dumps(
                                {
                                    "t": "hello",
                                    "ver": 1,
                                    "id": "ainekio-01",
                                    "auth": robot_token,
                                    "fw": "test-fw-1.0",
                                    "clock_ms": 1000,
                                    "features": ["command_deadline_v1"],
                                }
                            ),
                        }
                    )
                )
                welcome_reply = json.loads(await asyncio.wait_for(hub_received.get(), timeout=5.0))
                self.assertEqual(welcome_reply["op"], "ws.text")
                self.assertEqual(welcome_reply["ch"], robot_ch)
                welcome_data = json.loads(welcome_reply["data"])
                self.assertEqual(welcome_data["t"], "welcome")
                self.assertEqual(welcome_data["epoch"], 1)

                # 2. Multiplex an /environment bridge.watch connection over /uplink
                env_ch = str(uuid4())
                await hub_ws.send(
                    json.dumps({"op": "ws.open", "ch": env_ch, "path": "/environment", "remote": "198.51.100.9"})
                )
                await hub_ws.send(
                    json.dumps(
                        {
                            "op": "ws.text",
                            "ch": env_ch,
                            "data": json.dumps({"type": "bridge.watch", "version": 1, "token": adapter_token}),
                        }
                    )
                )
                avail_reply = json.loads(await asyncio.wait_for(hub_received.get(), timeout=5.0))
                self.assertEqual(avail_reply["op"], "ws.text")
                self.assertEqual(avail_reply["ch"], env_ch)
                avail_data = json.loads(avail_reply["data"])
                self.assertEqual(avail_data["type"], "bridge.availability")
                self.assertEqual(avail_data["connected"], True)
                self.assertEqual(avail_data["robotId"], "ainekio-01")

                # 3. Proxy an authenticated GET /api/simulation HTTP request over /uplink
                await hub_ws.send(
                    json.dumps(
                        {
                            "op": "http.req",
                            "id": "req-1",
                            "method": "GET",
                            "path": "/api/simulation",
                            "headers": {},
                        }
                    )
                )
                while True:
                    msg = json.loads(await asyncio.wait_for(hub_received.get(), timeout=5.0))
                    if msg.get("op") == "http.res" and msg.get("id") == "req-1":
                        break
                self.assertEqual(msg["status"], 200)
                sim_json = json.loads(base64.b64decode(msg["body_b64"]).decode("utf-8"))
                self.assertTrue(sim_json["launch"]["room_key"])
                self.assertEqual(sim_json["links"]["remote_ws_url"], "wss://body.ainek.io/robot")

                # 4. Binary frame round-trip sanity check
                encoded_bin = encode_uplink_binary_frame(robot_ch, b"\x02\x01\x00\x00\x00\xff\xd8\xff\xd9")
                ch_out, payload_out = decode_uplink_binary_frame(encoded_bin)
                self.assertEqual(ch_out, robot_ch)
                self.assertTrue(payload_out.endswith(b"\xff\xd8\xff\xd9"))
            finally:
                if not stop_future.done():
                    stop_future.set_result(None)
                await asyncio.gather(uplink_task, return_exceptions=True)
                hub_server.close()
                await hub_server.wait_closed()
                dashboard.shutdown()
                dashboard.server_close()
                dash_thread.join(timeout=2.0)
                await service.close()
                await adapter.aclose()


if __name__ == "__main__":
    unittest.main()
