from __future__ import annotations

import argparse
import asyncio
import base64
import http.client
import inspect
import json
import logging
import math
import os
import signal
import sys
import threading
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import websockets
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close

from gateway.dashboard.auth import AuditLog
from gateway.dashboard.server import DashboardHttpServer, start_dashboard_server
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.hotspot import RobotHotspot
from gateway.perception import VisionBackend
from gateway.plugins import CameraFramePlugin
from gateway.security import DashboardPasswordStore, RobotTokenStore, _read_json
from gateway.server.__main__ import (
    DASHBOARD_SHUTDOWN_TIMEOUT_SECONDS,
    MicrophoneFrameAudit,
    _audit_fields,
    _seed_environment_token,
)
from gateway.server.service import (
    GatewayService,
    GatewayServiceConfig,
    MAX_WEBSOCKET_MESSAGE_BYTES,
)

UPLINK_BINARY_MAGIC = 0xB1
UPLINK_CHANNEL_ID_BYTES = 36
UPLINK_BINARY_HEADER_BYTES = 1 + UPLINK_CHANNEL_ID_BYTES


class VirtualChannelWebSocket:
    """WebSocket duck-type multiplexing `/robot` or `/environment` over Cloud Uplink."""

    def __init__(
        self,
        *,
        channel_id: str,
        path: str,
        remote_ip: str,
        send_text: Callable[[str, str], asyncio.Future[Any] | Any],
        send_binary: Callable[[str, bytes], asyncio.Future[Any] | Any],
        send_close: Callable[[str, int, str], asyncio.Future[Any] | Any],
    ) -> None:
        self.channel_id = channel_id
        self.path = path
        self.remote_address = (remote_ip or "cloud", 0)
        self._send_text = send_text
        self._send_binary = send_binary
        self._send_close = send_close
        self._inbox: asyncio.Queue[str | bytes | None] = asyncio.Queue()
        self._closed = False
        self._close_code = 1000
        self._close_reason = ""
        self._closed_event = asyncio.Event()
        self._close_sent = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def open(self) -> bool:
        return not self._closed

    def feed_message(self, payload: str | bytes) -> None:
        if not self._closed:
            self._inbox.put_nowait(payload)

    def feed_remote_close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        self._closed = True
        self._close_code = int(code) if isinstance(code, int) else 1000
        self._close_reason = str(reason or "")
        self._closed_event.set()
        self._inbox.put_nowait(None)

    def _raise_closed(self) -> None:
        close_frame = Close(self._close_code, self._close_reason)
        if self._close_code in (1000, 1001):
            raise ConnectionClosedOK(close_frame, close_frame, True)
        raise ConnectionClosedError(close_frame, close_frame, True)

    async def recv(self) -> str | bytes:
        if self._closed and self._inbox.empty():
            self._raise_closed()
        item = await self._inbox.get()
        if item is None:
            self._raise_closed()
        return item

    async def __aiter__(self):
        try:
            while True:
                yield await self.recv()
        except ConnectionClosedOK:
            return

    async def send(self, payload: str | bytes | bytearray | memoryview) -> None:
        if self._closed:
            self._raise_closed()
        if isinstance(payload, str):
            await self._send_text(self.channel_id, payload)
        else:
            raw = bytes(payload)
            await self._send_binary(self.channel_id, raw)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if not self._closed:
            self._closed = True
            self._close_code = int(code)
            self._close_reason = str(reason or "")
            self._closed_event.set()
            self._inbox.put_nowait(None)
        if not self._close_sent:
            self._close_sent = True
            try:
                await self._send_close(self.channel_id, self._close_code, self._close_reason)
            except Exception:
                pass

    async def wait_closed(self) -> None:
        await self._closed_event.wait()


def encode_uplink_binary_frame(channel_id: str, payload: bytes) -> bytes:
    ch_bytes = channel_id.encode("ascii")
    if len(ch_bytes) != UPLINK_CHANNEL_ID_BYTES:
        raise ValueError(f"Invalid channel_id length: {len(ch_bytes)}")
    return bytes([UPLINK_BINARY_MAGIC]) + ch_bytes + payload


def decode_uplink_binary_frame(raw: bytes) -> tuple[str, bytes] | None:
    if len(raw) < UPLINK_BINARY_HEADER_BYTES or raw[0] != UPLINK_BINARY_MAGIC:
        return None
    channel_id = raw[1:UPLINK_BINARY_HEADER_BYTES].decode("ascii", errors="replace")
    return channel_id, raw[UPLINK_BINARY_HEADER_BYTES:]


def _dispatch_internal_dashboard_http(
    port: int,
    session_token: str,
    session_csrf: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20.0)
    try:
        req_headers = {
            k: v
            for k, v in headers.items()
            if k.lower() not in {"host", "cookie", "authorization", "x-ainekio-csrf", "content-length"}
        }
        req_headers["Cookie"] = f"ainekio_dashboard_session={session_token}"
        req_headers["X-Ainekio-CSRF"] = session_csrf
        if body:
            req_headers["Content-Length"] = str(len(body))
        conn.request(method, path, body=body if body else None, headers=req_headers)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = {k: v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


def _build_uplink_sync_payload(
    *,
    password_store_path: Path,
    token_store: RobotTokenStore,
    dashboard: DashboardHttpServer,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "robot_tokens": token_store.snapshot(),
    }
    if password_store_path.exists():
        try:
            raw_auth = _read_json(password_store_path)
            if isinstance(raw_auth, dict) and raw_auth.get("algorithm") == "pbkdf2-sha256":
                payload["auth_verifier"] = raw_auth
        except Exception:
            pass
    if hasattr(dashboard, "simulation"):
        sim_status = dashboard.simulation.status(include_secrets=True)
        settings = sim_status.get("settings", {})
        launch = sim_status.get("launch", {})
        payload["simulation"] = {
            "model": settings.get("model", "v2"),
            "level": settings.get("level", "v2_lab"),
            "mp": settings.get("mp", "host"),
            "room": settings.get("room", "ainekio-world"),
            "room_key": launch.get("room_key", ""),
            "name": settings.get("display_name", "Ainekio"),
            "auto_standby": settings.get("auto_standby", True),
            "standby_resume_delay_s": settings.get("standby_resume_delay_s", 10.0),
        }
    return payload


async def run_uplink_session(
    *,
    uplink_url: str,
    adapter_token: str,
    gateway_instance: str,
    service: GatewayService,
    adapter: EnvironmentAdapter,
    dashboard: DashboardHttpServer,
    password_store_path: Path,
    token_store: RobotTokenStore,
    stop_future: asyncio.Future[None],
) -> None:
    internal_token, internal_session = dashboard.sessions.create()
    dashboard_port = int(dashboard.server_address[1])
    channels: dict[str, VirtualChannelWebSocket] = {}
    channel_tasks: set[asyncio.Task[Any]] = set()
    send_lock = asyncio.Lock()

    ws_connect = websockets.connect(
        uplink_url,
        max_size=max(MAX_WEBSOCKET_MESSAGE_BYTES + 128, 16 * 1024 * 1024),
        ping_interval=20.0,
        ping_timeout=20.0,
    )

    async with ws_connect as uplink_ws:
        sync_data = _build_uplink_sync_payload(
            password_store_path=password_store_path,
            token_store=token_store,
            dashboard=dashboard,
        )
        hello_msg = {
            "op": "uplink.hello",
            "version": 1,
            "token": adapter_token,
            "gateway_instance": gateway_instance,
            **sync_data,
        }
        await uplink_ws.send(json.dumps(hello_msg, separators=(",", ":")))
        raw_welcome = await asyncio.wait_for(uplink_ws.recv(), timeout=10.0)
        if not isinstance(raw_welcome, str):
            raise RuntimeError("Unexpected binary welcome from Body Control Hub")
        welcome = json.loads(raw_welcome)
        if welcome.get("op") != "uplink.welcome":
            raise RuntimeError(f"Unexpected Body Control Hub handshake response: {welcome}")

        print(f"Cloud Uplink connected to {uplink_url} (instance={gateway_instance})", flush=True)

        async def send_json(obj: dict[str, Any]) -> None:
            encoded = json.dumps(obj, separators=(",", ":"))
            async with send_lock:
                await uplink_ws.send(encoded)

        async def send_channel_text(ch_id: str, data: str) -> None:
            await send_json({"op": "ws.text", "ch": ch_id, "data": data})

        async def send_channel_binary(ch_id: str, data: bytes) -> None:
            frame = encode_uplink_binary_frame(ch_id, data)
            async with send_lock:
                await uplink_ws.send(frame)

        async def send_channel_close(ch_id: str, code: int, reason: str) -> None:
            channels.pop(ch_id, None)
            await send_json({"op": "ws.close", "ch": ch_id, "code": code, "reason": reason[:120]})

        async def run_channel(vws: VirtualChannelWebSocket) -> None:
            try:
                if vws.path == "/robot":
                    await service.handler(vws, "/robot", transport="cloud")
                elif vws.path == "/environment":
                    await adapter.handler(vws)
                else:
                    await vws.close(code=1008, reason="unsupported path")
            except Exception:
                pass
            finally:
                channels.pop(vws.channel_id, None)
                if not vws.closed:
                    await vws.close(code=1000, reason="")

        async def handle_http_req(msg: dict[str, Any]) -> None:
            req_id = str(msg.get("id", ""))
            method = str(msg.get("method", "GET"))
            path = str(msg.get("path", "/api/status"))
            headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
            body_b64 = msg.get("body_b64")
            body = base64.b64decode(body_b64) if isinstance(body_b64, str) and body_b64 else b""
            try:
                status_code, resp_headers, resp_body = await asyncio.to_thread(
                    _dispatch_internal_dashboard_http,
                    dashboard_port,
                    internal_token,
                    internal_session.csrf_token,
                    method,
                    path,
                    {str(k): str(v) for k, v in headers.items()},
                    body,
                )
                await send_json(
                    {
                        "op": "http.res",
                        "id": req_id,
                        "status": status_code,
                        "headers": resp_headers,
                        "body_b64": base64.b64encode(resp_body).decode("ascii"),
                    }
                )
                if method == "POST" and path.startswith(("/api/tokens", "/api/settings/password", "/api/simulation")):
                    await send_json(
                        {
                            "op": "uplink.sync",
                            **_build_uplink_sync_payload(
                                password_store_path=password_store_path,
                                token_store=token_store,
                                dashboard=dashboard,
                            ),
                        }
                    )
            except Exception as exc:
                err_bytes = json.dumps({"error": str(exc)}).encode("utf-8")
                await send_json(
                    {
                        "op": "http.res",
                        "id": req_id,
                        "status": 502,
                        "headers": {"Content-Type": "application/json"},
                        "body_b64": base64.b64encode(err_bytes).decode("ascii"),
                    }
                )

        async def reader_loop() -> None:
            async for raw in uplink_ws:
                if isinstance(raw, (bytes, bytearray, memoryview)):
                    decoded = decode_uplink_binary_frame(bytes(raw))
                    if decoded is None:
                        continue
                    ch_id, payload = decoded
                    vws = channels.get(ch_id)
                    if vws is not None:
                        vws.feed_message(payload)
                    continue

                msg = json.loads(raw)
                op = msg.get("op")
                if op == "ws.open":
                    ch_id = str(msg.get("ch", ""))
                    path = str(msg.get("path", ""))
                    remote_ip = str(msg.get("remote", "cloud"))
                    if len(ch_id) != UPLINK_CHANNEL_ID_BYTES or path not in ("/robot", "/environment"):
                        continue
                    vws = VirtualChannelWebSocket(
                        channel_id=ch_id,
                        path=path,
                        remote_ip=remote_ip,
                        send_text=send_channel_text,
                        send_binary=send_channel_binary,
                        send_close=send_channel_close,
                    )
                    channels[ch_id] = vws
                    task = asyncio.create_task(run_channel(vws))
                    channel_tasks.add(task)
                    task.add_done_callback(channel_tasks.discard)
                elif op == "ws.text":
                    vws = channels.get(str(msg.get("ch", "")))
                    if vws is not None and isinstance(msg.get("data"), str):
                        vws.feed_message(msg["data"])
                elif op == "ws.close":
                    ch_id = str(msg.get("ch", ""))
                    vws = channels.pop(ch_id, None)
                    if vws is not None:
                        vws.feed_remote_close(int(msg.get("code", 1000)), str(msg.get("reason", "")))
                elif op == "http.req":
                    task = asyncio.create_task(handle_http_req(msg))
                    channel_tasks.add(task)
                    task.add_done_callback(channel_tasks.discard)

        reader_task = asyncio.create_task(reader_loop())
        try:
            done, _ = await asyncio.wait(
                [reader_task, stop_future],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if reader_task in done:
                reader_task.result()
        finally:
            reader_task.cancel()
            for vws in list(channels.values()):
                vws.feed_remote_close(1001, "uplink shutting down")
            channels.clear()
            if channel_tasks:
                await asyncio.gather(*channel_tasks, return_exceptions=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Connect Ainekio Brain Compute Engine outbound to Body Control Online (Cloudflare Durable Object)."
    )
    parser.add_argument(
        "--uplink-url",
        default=os.environ.get("AINEKIO_CLOUD_UPLINK_URL", "wss://body.ainek.io/uplink"),
        help="Body Control Hub /uplink WebSocket URL",
    )
    parser.add_argument(
        "--cloud-robot-ws-url",
        default=os.environ.get("AINEKIO_CLOUD_ROBOT_WS_URL", ""),
        help="Public /robot WebSocket URL for 24/7 standby simulator (defaults to same host /robot)",
    )
    parser.add_argument(
        "--cloud-simulator-url",
        default=os.environ.get("AINEKIO_CLOUD_SIMULATOR_URL", "https://simulator.ainek.io/"),
        help="Hosted simulator base URL for 24/7 headless standby runner",
    )
    parser.add_argument("--profile", choices=("home", "tether"), default="home")
    parser.add_argument("--data-dir", type=Path, default=Path("build/gateway/physical"))
    parser.add_argument("--environment-session-id", default=os.environ.get("AINEKIO_ENVIRONMENT_SESSION_ID", "ainekio-01"))
    parser.add_argument("--vision-url", default=os.environ.get("AINEKIO_VISION_URL"))
    parser.add_argument("--vision-model", default=os.environ.get("AINEKIO_VISION_MODEL"))
    parser.add_argument("--vision-detector-weights", default=os.environ.get("AINEKIO_VISION_DETECTOR_WEIGHTS"))
    parser.add_argument("--vision-detector-device", default=os.environ.get("AINEKIO_VISION_DETECTOR_DEVICE", "cpu"))
    parser.add_argument("--vision-detector-image-size", type=int, default=os.environ.get("AINEKIO_VISION_DETECTOR_IMAGE_SIZE", "640"))
    parser.add_argument("--vision-detector-tracker", default=os.environ.get("AINEKIO_VISION_DETECTOR_TRACKER"))
    parser.add_argument("--vision-open-vocab-model", default=os.environ.get("AINEKIO_VISION_OPEN_VOCAB_MODEL"))
    parser.add_argument("--vision-open-vocab-device", default=os.environ.get("AINEKIO_VISION_OPEN_VOCAB_DEVICE"))
    parser.add_argument("--vision-face-detector", default=os.environ.get("AINEKIO_VISION_FACE_DETECTOR"))
    parser.add_argument("--vision-face-recognizer", default=os.environ.get("AINEKIO_VISION_FACE_RECOGNIZER"))
    parser.add_argument("--vision-timeout-s", type=float, default=2.0)
    parser.add_argument("--vision-max-frame-age-s", type=float, default=float(os.environ.get("AINEKIO_VISION_MAX_FRAME_AGE_S", "2.5")))
    return parser


async def _run_cloud_uplink(args: argparse.Namespace) -> None:
    adapter_token = (
        os.environ.get("AINEKIO_ENVIRONMENT_ADAPTER_TOKEN", "").strip()
        or os.environ.get("MH_ENVIRONMENT_ADAPTER_TOKEN", "").strip()
    )
    if not adapter_token:
        raise ValueError("AINEKIO_ENVIRONMENT_ADAPTER_TOKEN / MH_ENVIRONMENT_ADAPTER_TOKEN is required for Cloud Uplink")

    parsed_uplink = urlsplit(args.uplink_url)
    robot_ws_url = args.cloud_robot_ws_url.strip() or f"{parsed_uplink.scheme}://{parsed_uplink.netloc}/robot"

    detector_weights = getattr(args, "vision_detector_weights", None)
    backend = (
        VisionBackend(
            args.vision_url,
            args.vision_model,
            timeout_s=args.vision_timeout_s,
            api_key=os.environ.get("AINEKIO_VISION_API_KEY", ""),
        )
        if args.vision_url and not detector_weights
        else None
    )
    if detector_weights:
        print("  Cloud Uplink: loading local perception models...", flush=True)
        from gateway.detector_backend import DetectorBackend

        backend = DetectorBackend(
            detector_weights,
            device=args.vision_detector_device,
            open_vocab_device=getattr(args, "vision_open_vocab_device", None),
            image_size=args.vision_detector_image_size,
            tracker=args.vision_detector_tracker,
            open_vocab_model=args.vision_open_vocab_model,
        )

    args.data_dir.mkdir(parents=True, exist_ok=True)
    face_detector, face_recognizer = getattr(args, "vision_face_detector", None), getattr(args, "vision_face_recognizer", None)
    if detector_weights and face_detector and face_recognizer:
        from gateway.person_identity import FaceGallery, LocalFaces, PersonIdentityBackend

        faces = LocalFaces(face_detector, face_recognizer)
        backend = PersonIdentityBackend(backend, faces, FaceGallery(args.data_dir / "known-people.json", faces.model_hash))

    password_store = DashboardPasswordStore(args.data_dir / "dashboard-auth.json")
    if not password_store.path.exists():
        password_store.set_password(os.environ.get("AINEKIO_DASHBOARD_PASSWORD") or uuid4().hex)
    token_store = RobotTokenStore(args.data_dir / "robot-tokens.json")
    _seed_environment_token(token_store)
    audit_log = AuditLog(args.data_dir / "operations.jsonl")

    gateway_instance = uuid4().hex[:8]
    service = adapter = dashboard = camera = None
    dashboard_thread = None
    dashboard_started = False
    signal_installed = False

    loop = asyncio.get_running_loop()
    stopped: asyncio.Future[None] = loop.create_future()

    def request_stop() -> None:
        if not stopped.done():
            stopped.set_result(None)

    previous_sigterm = signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(request_stop))
    signal_installed = True

    try:
        service = GatewayService(
            GatewayServiceConfig(tokens=token_store.snapshot(), profile=args.profile),
            token_store=token_store,
        )
        service.subscribe_commands(lambda command: audit_log.record("gateway_command", **_audit_fields(command)))
        service.subscribe_events(
            lambda event: audit_log.record("body_event", **_audit_fields(event)) if event.get("t") != "imu" else None
        )
        service.subscribe_diagnostics(
            lambda diagnostic: audit_log.record(str(diagnostic["event"]), **_audit_fields(diagnostic))
        )
        service.subscribe_frames(MicrophoneFrameAudit(audit_log).record)

        adapter = EnvironmentAdapter(
            service,
            EnvironmentAdapterConfig(
                token=adapter_token,
                receipt_path=str(args.data_dir / "environment-actions.sqlite"),
                session_id=args.environment_session_id,
                freestyle_enabled=os.environ.get("AINEKIO_FREESTYLE_ENABLED", "1") == "1",
            ),
        )
        hotspot = RobotHotspot()
        # Ephemeral loopback-only port (`127.0.0.1:0`) strictly for internal Cloud Uplink HTTP dispatch;
        # zero public or fixed ports (:8790/:8791/:8792) are opened!
        dashboard = start_dashboard_server(
            "127.0.0.1",
            0,
            gateway=service,
            event_loop=loop,
            password_store=password_store,
            token_store=token_store,
            audit_log=audit_log,
            hotspot=hotspot,
            environment_adapter=adapter,
        )
        dashboard.simulation.configure_cloud_target(
            robot_ws_url=robot_ws_url,
            simulator_url=args.cloud_simulator_url,
        )
        dashboard.start_freestyle()
        dashboard_thread = threading.Thread(
            target=dashboard.serve_forever,
            name="ainekio-cloud-uplink-dashboard",
            daemon=True,
        )
        dashboard_thread.start()
        dashboard_started = True

        async def publish_recognition(analysis: Any) -> None:
            await adapter.publish_camera_analysis(analysis, max_frame_age_s=args.vision_max_frame_age_s)

        camera = CameraFramePlugin(
            service,
            backend,
            observe=publish_recognition if backend else None,
            max_frame_age_s=args.vision_max_frame_age_s,
        )
        adapter.recognition_status = camera.metrics if backend is not None else None
        adapter.camera_analysis = camera.latest_analysis
        adapter.camera_analysis_by_frame_id = camera.analysis_by_frame_id
        adapter.camera_capture = camera.capture
        adapter.vision_operation = camera.configure_vision if backend is not None else None
        dashboard.camera_recognition = camera
        camera.set_enabled(bool(backend) and dashboard.control_settings["recognition"])
        await camera.restore_ground_plane(dashboard.control_settings.get("ground_calibrations", {}))
        await camera.restore_depth(dashboard.control_settings.get("depth_motion", {}))
        service.locomotion_measurement = camera.locomotion_measurement
        service.depth_demand = camera.depth_demand
        adapter.locomotion_measurement = camera.locomotion_measurement
        adapter.selected_ground_range = camera.selected_ground_range
        adapter.depth_demand = camera.depth_demand
        if hasattr(dashboard, "start_presence"):
            dashboard.start_presence()
        service.subscribe_events(dashboard.restore_camera)

        standby_started = False
        failures = 0
        while not stopped.done():
            try:
                if not standby_started:
                    dashboard.simulation.start_standby_supervisor()
                    standby_started = True
                await run_uplink_session(
                    uplink_url=args.uplink_url,
                    adapter_token=adapter_token,
                    gateway_instance=gateway_instance,
                    service=service,
                    adapter=adapter,
                    dashboard=dashboard,
                    password_store_path=password_store.path,
                    token_store=token_store,
                    stop_future=stopped,
                )
                failures = 0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stopped.done():
                    break
                failures += 1
                delay = min(15.0, 1.0 * (2 ** min(failures - 1, 4)))
                logging.getLogger(__name__).warning(
                    "Cloud Uplink disconnected (%s); reconnecting in %.1fs",
                    exc,
                    delay,
                )
                try:
                    await asyncio.wait_for(asyncio.shield(stopped), timeout=delay)
                except TimeoutError:
                    pass
    finally:
        if dashboard is not None and hasattr(dashboard, "simulation"):
            try:
                dashboard.simulation.close()
            except Exception:
                pass
        if dashboard is not None:
            try:
                if dashboard_started:
                    try:
                        await asyncio.wait_for(
                            asyncio.to_thread(dashboard.shutdown),
                            timeout=DASHBOARD_SHUTDOWN_TIMEOUT_SECONDS,
                        )
                    except TimeoutError:
                        pass
            finally:
                try:
                    dashboard.server_close()
                finally:
                    if dashboard_started and dashboard_thread is not None:
                        dashboard_thread.join(timeout=2.0)
        if service is not None:
            await service.close()
        if signal_installed:
            signal.signal(signal.SIGTERM, previous_sigterm)
        aclose_adapter = getattr(adapter, "aclose", None) if adapter is not None else None
        if inspect.iscoroutinefunction(aclose_adapter):
            await aclose_adapter()
        if dashboard is not None and hasattr(dashboard, "close_presence"):
            await dashboard.close_presence()
        if dashboard is not None:
            await dashboard.close_freestyle()
        if camera is not None:
            await camera.aclose()
        if dashboard is not None:
            await dashboard.host_audio.close()


def main() -> int:
    if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    args = _parser().parse_args()
    try:
        asyncio.run(_run_cloud_uplink(args))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
