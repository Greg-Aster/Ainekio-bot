from __future__ import annotations

import argparse
import asyncio
import errno
import inspect
import ipaddress
import logging
import math
import os
import signal
import sys
import threading
import warnings
from collections.abc import Callable
from pathlib import Path
from time import monotonic

import websockets
with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from websockets.legacy.server import WebSocketServerProtocol, serve

from gateway.dashboard.auth import AuditLog
from gateway.dashboard.server import start_dashboard_server
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.hotspot import RobotHotspot
from gateway.perception import VisionBackend
from gateway.plugins import CameraFramePlugin
from gateway.security import DashboardPasswordStore, RobotTokenStore
from protocol.binary_helpers import MIC_PCM_FRAME_TYPE

from .service import GatewayService, GatewayServiceConfig, MAX_WEBSOCKET_MESSAGE_BYTES

WEBSOCKET_OPEN_TIMEOUT_SECONDS = 10.0
WEBSOCKET_CLOSE_TIMEOUT_SECONDS = 3.0
WEBSOCKET_HANDLER_SHUTDOWN_TIMEOUT_SECONDS = 3.0
DASHBOARD_SHUTDOWN_TIMEOUT_SECONDS = 3.0
MICROPHONE_AUDIT_INTERVAL_SECONDS = 1.0
EXPECTED_DISCONNECT_ERRNOS = frozenset(
    error_number
    for error_number in (
        getattr(errno, "ECONNABORTED", None),
        getattr(errno, "ECONNRESET", None),
        getattr(errno, "EHOSTDOWN", None),
        getattr(errno, "EHOSTUNREACH", None),
        getattr(errno, "ENETDOWN", None),
        getattr(errno, "ENETUNREACH", None),
        getattr(errno, "ENOTCONN", None),
        getattr(errno, "EPIPE", None),
        getattr(errno, "ETIMEDOUT", None),
    )
    if error_number is not None
)


class ConciseWebSocketDisconnectFilter(logging.Filter):
    """Keep expected network loss visible without an internal library traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg != "data transfer failed" or record.exc_info is None:
            return True
        error = record.exc_info[1]
        if (
            not isinstance(error, OSError)
            or error.errno not in EXPECTED_DISCONNECT_ERRNOS
        ):
            return True
        record.levelno = logging.WARNING
        record.levelname = "WARNING"
        record.msg = "WebSocket peer disconnected: %s"
        record.args = (error,)
        record.exc_info = None
        record.exc_text = None
        return True


def _websocket_logger() -> logging.Logger:
    logger = logging.getLogger("ainekio.gateway.websocket")
    if not any(
        isinstance(existing, ConciseWebSocketDisconnectFilter)
        for existing in logger.filters
    ):
        logger.addFilter(ConciseWebSocketDisconnectFilter())
    return logger


class MicrophoneFrameAudit:
    """Keep microphone evidence without doing disk I/O for every PCM frame."""

    def __init__(
        self,
        audit_log: AuditLog,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._audit_log = audit_log
        self._clock = clock
        self._last_microphone_at: dict[str, tuple[object, float]] = {}

    def record(self, frame: dict[str, object]) -> None:
        if frame.get("frame_type") == MIC_PCM_FRAME_TYPE:
            robot_id = str(frame.get("robot_id", ""))
            epoch = frame.get("epoch")
            now = self._clock()
            previous = self._last_microphone_at.get(robot_id)
            if (
                previous is not None
                and previous[0] == epoch
                and now - previous[1] < MICROPHONE_AUDIT_INTERVAL_SECONDS
            ):
                return
            self._last_microphone_at[robot_id] = (epoch, now)
        self._audit_log.record("media_frame", **_audit_fields(frame))


class BoundedHandshakeProtocol(WebSocketServerProtocol):
    async def process_request(self, path: str, request_headers: object):
        # Speech replies have no whole-message size ceiling. The adapter
        # validates their format and streams small PCM frames to the robot.
        if path == "/environment":
            self.max_size = None
        return await super().process_request(path, request_headers)

    async def handshake(self, *args: object, **kwargs: object) -> str:
        try:
            return await asyncio.wait_for(
                super().handshake(*args, **kwargs),
                timeout=WEBSOCKET_OPEN_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise websockets.exceptions.InvalidHandshake(
                "opening handshake timed out"
            ) from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the Ainekio protocol-v1 gateway.")
    parser.add_argument("--host", default="127.0.0.1", help="Robot WebSocket bind address")
    parser.add_argument("--port", type=int, default=8790, help="Robot WebSocket port")
    parser.add_argument("--profile", choices=("home", "tether"), default="home")
    parser.add_argument("--dashboard-host", default="127.0.0.1")
    parser.add_argument("--dashboard-port", type=int, default=8791)
    parser.add_argument("--data-dir", type=Path, default=Path("build/gateway"))
    parser.add_argument("--vision-url", default=os.environ.get("AINEKIO_VISION_URL"),
                        help="Configured Chat Completions endpoint (remote requires authenticated HTTPS); disabled when omitted")
    parser.add_argument("--vision-model", default=os.environ.get("AINEKIO_VISION_MODEL"))
    parser.add_argument("--vision-detector-weights", default=os.environ.get("AINEKIO_VISION_DETECTOR_WEIGHTS"),
                        help="Explicit local Apache-2.0 RT-DETRv2 .onnx file or directory; optional offline detector instead of the configured URL")
    parser.add_argument("--vision-detector-device", default=os.environ.get("AINEKIO_VISION_DETECTOR_DEVICE", "auto"))
    parser.add_argument("--vision-detector-image-size", type=int, default=os.environ.get("AINEKIO_VISION_DETECTOR_IMAGE_SIZE", "640"))
    parser.add_argument("--vision-detector-tracker", default=os.environ.get("AINEKIO_VISION_DETECTOR_TRACKER"),
                        help="Optional IoU continuity tracker ('iou' or local .json config)")
    parser.add_argument("--vision-open-vocab-model", default=os.environ.get("AINEKIO_VISION_OPEN_VOCAB_MODEL"),
                        help="Existing local Apache-2.0 OWLv2 directory for prompted text search and visual region selection")
    parser.add_argument("--vision-open-vocab-device", default=os.environ.get("AINEKIO_VISION_OPEN_VOCAB_DEVICE"),
                        help="Optional PyTorch device for open-vocabulary OWLv2 when ONNX detector uses CPU")
    parser.add_argument("--vision-face-detector", default=os.environ.get("AINEKIO_VISION_FACE_DETECTOR"), help="Local YuNet ONNX file for enrolled people")
    parser.add_argument("--vision-face-recognizer", default=os.environ.get("AINEKIO_VISION_FACE_RECOGNIZER"), help="Local SFace ONNX file; no automatic downloads")
    parser.add_argument("--vision-timeout-s", type=float, default=2.0)
    parser.add_argument("--vision-max-frame-age-s", type=float, default=float(os.environ.get("AINEKIO_VISION_MAX_FRAME_AGE_S", "1.0")))
    parser.add_argument(
        "--environment-session-id",
        default=os.environ.get("AINEKIO_ENVIRONMENT_SESSION_ID", "ainekio-01"),
        help="Session ID exposed by the authenticated environment adapter",
    )
    return parser


def _advertised_host(bind_host: str) -> str | None:
    configured = os.environ.get("AINEKIO_GATEWAY_ADVERTISED_HOST", "").strip()
    if configured:
        return configured
    if bind_host not in {"0.0.0.0", "::"}:
        return bind_host
    return None


def _request_uses_relay(websocket: object) -> bool:
    headers = getattr(websocket, "request_headers", None)
    return headers is not None and (
        headers.get("CF-Ray") is not None
        or headers.get("CF-Connecting-IP") is not None
    )


def _robot_transport(websocket: object) -> str:
    return "relay" if _request_uses_relay(websocket) else "lan"


def _peer_is_loopback(websocket: object) -> bool:
    remote_address = getattr(websocket, "remote_address", None)
    if not isinstance(remote_address, tuple) or not remote_address:
        return False
    try:
        return ipaddress.ip_address(str(remote_address[0])).is_loopback
    except ValueError:
        return False


def _print_gateway_addresses(
    *, bind_host: str, port: int, environment_enabled: bool
) -> None:
    print(f"Ainekio gateway bind: {bind_host}:{port}", flush=True)
    host = _advertised_host(bind_host)
    if host is None:
        print("Ainekio robot setup URL unavailable; configure an advertised host.", flush=True)
    else:
        print(f"Ainekio robot setup URL: ws://{host}:{port}/robot", flush=True)
    print(
        f"Ainekio environment URL: ws://127.0.0.1:{port}/environment"
        if environment_enabled
        else "Ainekio environment: disabled",
        flush=True,
    )


async def _close_established_websocket(websocket: object) -> None:
    try:
        await asyncio.wait_for(
            websocket.close(1001, "gateway stopped"),
            timeout=WEBSOCKET_CLOSE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        transport = getattr(websocket, "transport", None)
        if transport is not None:
            transport.close()


def _close_websocket_server(server: object) -> None:
    close = server.close
    try:
        params = inspect.signature(close).parameters
    except (TypeError, ValueError):
        close(close_connections=False)
        return
    if "close_connections" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    ):
        close(close_connections=False)
    else:
        close()


async def _wait_websocket_server_closed(server: object) -> None:
    try:
        await asyncio.wait_for(
            server.wait_closed(),
            timeout=WEBSOCKET_HANDLER_SHUTDOWN_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        _websocket_logger().warning(
            "WebSocket handlers did not exit within %.1fs; cancelling remaining tasks",
            WEBSOCKET_HANDLER_SHUTDOWN_TIMEOUT_SECONDS,
        )
        handler_tasks = []
        for websocket in tuple(getattr(server, "websockets", ())):
            transport = getattr(websocket, "transport", None)
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            handler_task = getattr(websocket, "handler_task", None)
            if handler_task is not None and not handler_task.done():
                handler_task.cancel()
                handler_tasks.append(handler_task)
        if handler_tasks:
            await asyncio.gather(*handler_tasks, return_exceptions=True)
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=1.0)
        except TimeoutError:
            close_task = getattr(server, "close_task", None)
            if close_task is not None and not close_task.done():
                close_task.cancel()
                await asyncio.gather(close_task, return_exceptions=True)


async def _run_production(args: argparse.Namespace) -> None:
    adapter_token = os.environ.get("AINEKIO_ENVIRONMENT_ADAPTER_TOKEN", "").strip()
    detector_weights = getattr(args, "vision_detector_weights", None)
    if detector_weights and (args.vision_url or args.vision_model):
        raise ValueError("select local detector weights or a vision URL/model, not both")
    if bool(args.vision_url) != bool(args.vision_model):
        raise ValueError("vision requires both --vision-url and --vision-model")
    if (args.vision_url or detector_weights) and not adapter_token:
        raise ValueError("recognition requires the authenticated Environment Bridge")
    if (args.vision_url or detector_weights) and (not math.isfinite(args.vision_max_frame_age_s) or not 0.1 <= args.vision_max_frame_age_s <= 30):
        raise ValueError("vision frame age must be between 0.1 and 30 seconds")
    backend = VisionBackend(args.vision_url, args.vision_model,
        timeout_s=args.vision_timeout_s, api_key=os.environ.get("AINEKIO_VISION_API_KEY", "")) if args.vision_url else None
    if detector_weights:
        print("  Vision backend:    loading local perception models...", flush=True)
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
    if face_detector or face_recognizer:
        if not (detector_weights and face_detector and face_recognizer):
            raise ValueError("Named people require local detector, YuNet and SFace model paths")
        from gateway.person_identity import FaceGallery, LocalFaces, PersonIdentityBackend
        faces = LocalFaces(face_detector, face_recognizer)
        backend = PersonIdentityBackend(backend, faces, FaceGallery(args.data_dir / "known-people.json", faces.model_hash))
    password_store = DashboardPasswordStore(args.data_dir / "dashboard-auth.json")
    password_store.initialize(
        output=sys.stdout,
        password=os.environ.get("AINEKIO_DASHBOARD_PASSWORD"),
    )
    token_store = RobotTokenStore(args.data_dir / "robot-tokens.json")
    _seed_environment_token(token_store)

    audit_log = AuditLog(args.data_dir / "operations.jsonl")
    service = adapter = dashboard = camera = server = hotspot = None
    dashboard_thread = None
    dashboard_started = False
    signal_installed = False
    try:
        service = GatewayService(
            GatewayServiceConfig(tokens=token_store.snapshot(), profile=args.profile), token_store=token_store
        )
        service.subscribe_commands(
            lambda command: audit_log.record("gateway_command", **_audit_fields(command))
        )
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
                # AINEKIO_ROBOT_ID seeds pairing, not bridge device selection.
                # The bridge follows the single connected V1 or V2 body.
                freestyle_enabled=os.environ.get("AINEKIO_FREESTYLE_ENABLED", "1") == "1",
            ),
        ) if adapter_token else None
        hotspot = RobotHotspot()
        dashboard = start_dashboard_server(
            args.dashboard_host,
            args.dashboard_port,
            gateway=service,
            event_loop=asyncio.get_running_loop(),
            password_store=password_store,
            token_store=token_store,
            audit_log=audit_log,
            hotspot=hotspot,
            environment_adapter=adapter,
        )
        dashboard.start_freestyle()
        dashboard_thread = threading.Thread(
            target=dashboard.serve_forever,
            name="ainekio-dashboard",
            daemon=True,
        )
        dashboard_thread.start()
        dashboard_started = True
        async def publish_recognition(analysis):
            await adapter.publish_camera_analysis(analysis, max_frame_age_s=args.vision_max_frame_age_s)

        camera = CameraFramePlugin(service, backend, observe=publish_recognition if backend else None,
            max_frame_age_s=args.vision_max_frame_age_s)
        if adapter is not None:
            adapter.recognition_status = camera.metrics if backend is not None else None
            adapter.camera_analysis = camera.latest_analysis
            adapter.camera_analysis_by_frame_id = camera.analysis_by_frame_id
            adapter.camera_capture = camera.capture
            adapter.vision_operation = camera.configure_vision if backend is not None else None
        dashboard.camera_recognition = camera
        if camera is not None:
            camera.set_enabled(bool(backend) and dashboard.control_settings["recognition"])
            await camera.restore_ground_plane(dashboard.control_settings.get("ground_calibrations", {}))
            await camera.restore_depth(dashboard.control_settings.get("depth_motion", {}))
            service.locomotion_measurement = camera.locomotion_measurement
            service.depth_demand = camera.depth_demand
            if adapter is not None:
                adapter.locomotion_measurement = camera.locomotion_measurement
                adapter.selected_ground_range = camera.selected_ground_range
                adapter.depth_demand = camera.depth_demand
        service.subscribe_events(dashboard.restore_camera)

        async def route(websocket: object, path: str) -> None:
            if path == "/robot":
                await service.handler(
                    websocket,
                    path,
                    transport=_robot_transport(websocket),
                )
                return
            if (
                path == "/environment"
                and adapter is not None
                and _peer_is_loopback(websocket)
                and not _request_uses_relay(websocket)
            ):
                await adapter.handler(websocket)
                return
            await websocket.close(code=1008, reason="wrong or unavailable endpoint")

        loop = asyncio.get_running_loop()
        stopped = loop.create_future()
        def request_stop() -> None:
            if not stopped.done():
                stopped.set_result(None)
        previous_sigterm = signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(request_stop))
        signal_installed = True
        await hotspot.start()
        server = await serve(
            route,
            args.host,
            args.port,
            max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
            max_queue=32,
            ping_interval=None,
            close_timeout=1.0,
            create_protocol=BoundedHandshakeProtocol,
            logger=_websocket_logger(),
        )
        if dashboard is not None and hasattr(dashboard, "simulation"):
            dashboard.simulation.start_standby_supervisor()
        _print_gateway_addresses(
            bind_host=args.host,
            port=args.port,
            environment_enabled=adapter is not None,
        )
        dashboard_display_host = _advertised_host(args.dashboard_host) or (
            "127.0.0.1" if args.dashboard_host in {"0.0.0.0", "::"} else args.dashboard_host
        )
        print(f"Ainekio dashboard:    http://{dashboard_display_host}:{args.dashboard_port}/", flush=True)
        print("Body Control ready — listening for robot, dashboard, and Environment Bridge connections.", flush=True)
        await stopped
    finally:
        # Stop new HTTP accepts before releasing the owners used by requests.
        # Existing daemon request workers retain their own in-flight lifetime.
        try:
            if dashboard is not None:
                try:
                    is_alive = getattr(dashboard_thread, "is_alive", None)
                    if dashboard_started and (not callable(is_alive) or is_alive()):
                        try:
                            await asyncio.wait_for(
                                asyncio.to_thread(dashboard.shutdown),
                                timeout=DASHBOARD_SHUTDOWN_TIMEOUT_SECONDS,
                            )
                        except TimeoutError:
                            logging.getLogger(__name__).warning(
                                "Dashboard HTTP shutdown timed out after %.1fs",
                                DASHBOARD_SHUTDOWN_TIMEOUT_SECONDS,
                            )
                finally:
                    try:
                        dashboard.server_close()
                    finally:
                        if dashboard_started:
                            dashboard_thread.join(timeout=2.0)
        finally:
            try:
                try:
                    if server is not None:
                        _close_websocket_server(server)
                finally:
                    try:
                        if service is not None:
                            await service.close()
                    finally:
                        if server is not None:
                            try:
                                # Release environment and unfinished-handshake
                                # sockets before waiting for all handlers.
                                established = []
                                errors = []
                                for websocket in tuple(server.websockets):
                                    if websocket.open:
                                        established.append(_close_established_websocket(websocket))
                                    elif not websocket.closed:
                                        try:
                                            websocket.transport.close()
                                        except Exception as error:
                                            errors.append(error)
                                # Drain every concurrent close before reporting
                                # failures, including synchronous handshake errors.
                                results = await asyncio.gather(*established, return_exceptions=True)
                                errors.extend(error for error in results if isinstance(error, BaseException))
                                if len(errors) == 1:
                                    raise errors[0]
                                if errors:
                                    raise BaseExceptionGroup("WebSocket shutdown failed", errors)
                            finally:
                                await _wait_websocket_server_closed(server)
            finally:
                try:
                    if signal_installed:
                        signal.signal(signal.SIGTERM, previous_sigterm)
                finally:
                    try:
                        aclose_adapter = getattr(adapter, "aclose", None) if adapter is not None else None
                        if inspect.iscoroutinefunction(aclose_adapter):
                            await aclose_adapter()
                    finally:
                        try:
                            if dashboard is not None:
                                await dashboard.close_freestyle()
                        finally:
                            try:
                                if camera is not None:
                                    await camera.aclose()
                            finally:
                                try:
                                    if dashboard is not None:
                                        await dashboard.host_audio.close()
                                finally:
                                    if hotspot is not None and hasattr(hotspot, "stop"):
                                        await hotspot.stop()


def _seed_environment_token(token_store: RobotTokenStore) -> None:
    token = os.environ.get("AINEKIO_ROBOT_TOKEN")
    if not token:
        return
    robot_id = os.environ.get("AINEKIO_ROBOT_ID", "ainekio-emulator-01")
    if robot_id not in token_store.snapshot():
        token_store.set(robot_id, token)


def _audit_fields(payload: dict[str, object]) -> dict[str, object]:
    allowed = {
        "robot_id",
        "epoch",
        "seq",
        "t",
        "name",
        "op",
        "code",
        "frame_type",
        "counter",
        "status",
        "close_code",
        "close_reason",
        "control_frames_received",
        "json_pings_sent",
        "last_control_type",
        "rssi",
        "mic_drops",
        "msg", "error", "command_type", "dir", "gait", "steps", "speed",
        "stride", "rate", "forward", "turn", "update", "playback_rate",
        "body_clock_ms", "clock_age_ms", "clock_samples", "clock_max_gap_ms",
        "clock_gap_ms", "clock_advance_ms", "action_age_ms", "clock_ms",
        "motion_timing", "output_timing", "controller_queue_depth",
        "output_ready", "output_armed", "output_fault",
    }
    return {key: value for key, value in payload.items() if key in allowed}


def main() -> int:
    if signal.getsignal(signal.SIGINT) == signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    args = _parser().parse_args()
    try:
        asyncio.run(_run_production(args))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
