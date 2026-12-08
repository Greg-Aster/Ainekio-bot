from __future__ import annotations

import asyncio
import io
import json
import struct
import threading
import unittest
import wave
from collections.abc import Mapping
from pathlib import Path
from time import monotonic

import websockets
from websockets.legacy.server import serve
from websockets.legacy.client import connect

from gateway.server.service import (
    ActionExpiredError,
    GatewayError,
    GatewayClock,
    GatewayConnection,
    GatewayService,
    GatewayServiceConfig,
    RobotOfflineError,
)
from gateway.plugins import AudioTranscriptPlugin, CameraFramePlugin
from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE, MIC_PCM_FRAME_TYPE, encode_binary_frame
from protocol.control_v1 import CAMERA_PROFILES_FEATURE, CAMERA_ADAPTIVE_FEATURE, COMMAND_DEADLINE_FEATURE


class _TestRobotPeer:
    """Minimal protocol-v1 WebSocket body peer for GatewayService transport tests."""

    def __init__(
        self,
        endpoint: str,
        *,
        robot_id: str = "ainekio-test-01",
        auth_token: str = "test-token",
        features: tuple[str, ...] = ("motion_plan_v1",),
        camera_frame: bytes | None = None,
        vad_frames: list[bytes] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.robot_id = robot_id
        self.auth_token = auth_token
        self.features = list(features)
        self.camera_frame = camera_frame
        self.vad_frames = vad_frames
        self.wake_settings: dict[str, object] | None = None
        self.received_binary: list[bytes] = []
        self._tts_start_seq: int | None = None

    async def run_once(self) -> None:
        async with connect(self.endpoint, ping_interval=None) as ws:
            await ws.send(
                json.dumps(
                    {
                        "t": "hello",
                        "ver": 1,
                        "fw": "0.1.0-test",
                        "id": self.robot_id,
                        "auth": self.auth_token,
                        "features": self.features,
                    }
                )
            )
            first = json.loads(await ws.recv())
            if first.get("t") != "welcome":
                raise RuntimeError(f"handshake rejected: {first}")
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        self.received_binary.append(raw)
                        continue
                    msg = json.loads(raw)
                    kind = msg.get("t")
                    seq = msg.get("seq")
                    if kind == "ping":
                        await ws.send(json.dumps({"t": "pong"}))
                    elif kind in ("intent", "motion_plan"):
                        await ws.send(json.dumps({"t": "ack", "seq": seq}))
                        await ws.send(json.dumps({"t": "done", "seq": seq}))
                    elif kind == "wake":
                        self.wake_settings = {
                            "enabled": bool(msg.get("enabled")),
                            "model": msg.get("model"),
                            "ready": False,
                        }
                        await ws.send(json.dumps({"t": "ack", "seq": seq}))
                    elif kind == "tts":
                        op = msg.get("op")
                        await ws.send(json.dumps({"t": "ack", "seq": seq}))
                        if op == "start":
                            self._tts_start_seq = seq
                        elif op == "end" and self._tts_start_seq is not None:
                            await ws.send(json.dumps({"t": "done", "seq": self._tts_start_seq}))
                            self._tts_start_seq = None
                    elif kind == "cam":
                        await ws.send(json.dumps({"t": "ack", "seq": seq}))
                        if msg.get("on") and self.camera_frame is not None:
                            await ws.send(encode_binary_frame(CAMERA_JPEG_FRAME_TYPE, 0, self.camera_frame))
                    elif kind == "mic":
                        await ws.send(json.dumps({"t": "ack", "seq": seq}))
                        if msg.get("on") and self.vad_frames:
                            await ws.send(json.dumps({"t": "event", "name": "vad_open"}))
                            for idx, frame in enumerate(self.vad_frames):
                                await ws.send(encode_binary_frame(MIC_PCM_FRAME_TYPE, idx, frame))
                            await ws.send(json.dumps({"t": "event", "name": "vad_close"}))
                    elif seq is not None:
                        await ws.send(json.dumps({"t": "ack", "seq": seq}))
            except websockets.exceptions.ConnectionClosed:
                return


class LifecycleSocket:
    def __init__(self, *, clock_ms=10000, acknowledge=False):
        self.closed = False
        self.sent = []
        self.incoming = asyncio.Queue()
        self.incoming.put_nowait(json.dumps({'t': 'hello', 'ver': 1, 'fw': 'fixture',
            'id': 'fixture-body', 'auth': 'test', 'features': [COMMAND_DEADLINE_FEATURE], 'clock_ms': clock_ms}))
        self.welcomed = asyncio.Event()
        self.pong = asyncio.Event()
        self.close_started = asyncio.Event()
        self.close_release = None
        self.acknowledge = acknowledge

    async def recv(self):
        value = await self.incoming.get()
        if value is None:
            raise websockets.exceptions.ConnectionClosedOK(None, None)
        return value

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        if message['t'] == 'welcome':
            self.welcomed.set()
        if message['t'] == 'pong':
            self.pong.set()
        if self.acknowledge and 'seq' in message:
            for kind in ['ack', 'done']:
                self.incoming.put_nowait(json.dumps({'t': kind, 'seq': message['seq']}))

    async def close(self, code=1000, reason=''):
        self.close_started.set()
        if self.close_release is not None:
            await self.close_release.wait()
        self.closed = True
        self.incoming.put_nowait(None)


class GatewayServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_speech_expiry_uses_pcm_duration_and_existing_heartbeat_cadence(self):
        now = [0.0]
        service = GatewayService(GatewayServiceConfig(tokens={'robot':'test'}, ping_interval_s=1), clock=lambda:now[0])
        service.set_external_speech('robot', 'first', True, duration_ms=5000)
        self.assertEqual(service.external_speech_remaining_ms('robot'), 7000)
        now[0] = 4.0
        self.assertEqual(service.external_speech_remaining_ms('robot'), 3000)
        now[0] = 6.0  # Playback process is still draining; no speech timeout.
        self.assertTrue(service.external_speech_active('robot'))
        self.assertEqual(service.external_speech_remaining_ms('robot'), 2000)
        service.set_external_speech('robot', 'replacement', True, duration_ms=10000)
        service.set_external_speech('robot', 'first', False)
        self.assertEqual(service.external_speech_remaining_ms('robot'), 12000)
        service.set_external_speech('robot', 'replacement', False)
        self.assertEqual(service.external_speech_remaining_ms('robot'), 0)

    async def test_dropped_resume_is_repeated_by_regular_heartbeat(self):
        service = GatewayService(GatewayServiceConfig(tokens={'robot':'test'}))
        class Socket:
            closed = False
            fail = False
            def __init__(self): self.sent = []
            async def send(self, raw):
                if self.fail: raise OSError('resume notification lost')
                self.sent.append(json.loads(raw))
        socket = Socket()
        connection = GatewayConnection(service, socket, 'robot', 1, model='v2-12servo')
        service._connections['robot'] = connection
        service.set_external_speech('robot', 'speech', True)
        await connection._external_speech_notification
        self.assertTrue(socket.sent[-1]['external_speech'])
        socket.fail = True
        service.set_external_speech('robot', 'speech', False)
        await connection._external_speech_notification
        self.assertIn('lost', connection.external_speech_error)
        socket.fail = False
        await connection._handle_control({'t':'ping'})
        self.assertEqual(socket.sent[-1], {'t':'pong', 'external_speech':False})
        self.assertIsNone(connection.external_speech_error)
        self.assertFalse(connection.pending)

    async def test_notification_failure_does_not_hold_host_capture_off(self):
        from gateway.plugins import AudioUtteranceAssembler
        service=GatewayService(GatewayServiceConfig(tokens={'robot':'test'}))
        class Socket:
            closed=False
            async def send(self,raw): raise OSError('link unavailable')
        connection=GatewayConnection(service,Socket(),'robot',1,model='v2-12servo')
        service._connections['robot']=connection
        captured=[];assembler=AudioUtteranceAssembler(captured.append)
        service.subscribe_external_speech(assembler.external_speech)
        service.set_external_speech('robot','one',True)
        await connection._external_speech_notification
        self.assertIn('link unavailable',connection.external_speech_error)
        service.set_external_speech('robot','one',False)
        self.assertNotIn(('robot',1),assembler._blocked)
        await connection._external_speech_notification
        from protocol.binary_helpers import MIC_PCM_FRAME_TYPE
        await assembler.handle_frame({'robot_id':'robot','epoch':1,'frame_type':MIC_PCM_FRAME_TYPE,'counter':5,'payload':bytes(640)})
        await assembler.handle_event({'robot_id':'robot','epoch':1,'t':'event','name':'vad_close'})
        self.assertEqual(len(captured),1)
        self.assertFalse(service.external_speech_active('robot'))

    async def test_external_speech_notification_never_waits_for_ack_and_uses_latest_state(self):
        service = GatewayService(GatewayServiceConfig(tokens={'robot':'test'}))
        class Socket:
            closed=False
            def __init__(self): self.sent=[]
            async def send(self,raw): self.sent.append(json.loads(raw))
        socket=Socket()
        connection=GatewayConnection(service,socket,'robot',1,model='v2-12servo')
        service._connections['robot']=connection
        await connection._send_lock.acquire()
        service.set_external_speech('robot','old',True)
        await asyncio.sleep(0)
        self.assertTrue(service.external_speech_active('robot'))
        self.assertFalse(connection.pending)
        service.set_external_speech('robot','new',True)
        service.set_external_speech('robot','old',False)
        self.assertTrue(service.external_speech_active('robot'))
        connection._send_lock.release()
        await connection._external_speech_notification
        self.assertTrue(socket.sent[-1]['external_speech'])
        self.assertNotIn('seq',socket.sent[-1])
        service.set_external_speech('robot','new',False)
        await connection._external_speech_notification
        self.assertFalse(socket.sent[-1]['external_speech'])
        self.assertFalse(connection.pending)

    async def test_external_speech_drops_microphone_but_not_camera_and_resumes_new_utterance(self):
        from protocol.binary_helpers import encode_binary_frame, MIC_PCM_FRAME_TYPE, CAMERA_JPEG_FRAME_TYPE
        service=GatewayService(GatewayServiceConfig(tokens={'robot':'test'}))
        class Socket:
            closed=False
            async def send(self,raw): pass
        connection=GatewayConnection(service,Socket(),'robot',1,model='v2-12servo')
        service._connections['robot']=connection
        frames=[];events=[]
        service.subscribe_frames(frames.append);service.subscribe_events(events.append)
        service.set_external_speech('robot','speech',True)
        await connection._handle_binary(encode_binary_frame(MIC_PCM_FRAME_TYPE,1,bytes(640)))
        await connection._handle_binary(encode_binary_frame(CAMERA_JPEG_FRAME_TYPE,1,b'\xff\xd8test\xff\xd9'))
        self.assertEqual(len(frames),1)
        self.assertEqual(frames[0]['frame_type'],CAMERA_JPEG_FRAME_TYPE)
        await connection._handle_control({'t':'event','name':'wake_word'})
        self.assertFalse(any(e.get('name')=='wake_word' for e in events))
        service.set_external_speech('robot','speech',False)
        await connection._external_speech_notification
        await connection._handle_binary(encode_binary_frame(MIC_PCM_FRAME_TYPE,2,bytes(640)))
        self.assertEqual(len(frames),2)
        await connection._handle_control({'t':'event','name':'vad_open'})
        await connection._handle_binary(encode_binary_frame(MIC_PCM_FRAME_TYPE,3,bytes(640)))
        self.assertEqual(len(frames),3)

    async def test_disconnect_preserves_protocol_failure_without_peer_close_reply(self):
        from websockets.frames import Close
        from websockets.exceptions import ConnectionClosedError, ProtocolError
        class FailedSocket(LifecycleSocket):
            async def recv(self):
                if not self.incoming.empty():
                    return await super().recv()
                raise ConnectionClosedError(None, Close(1002, "")) from ProtocolError("invalid opcode")
        service = GatewayService(GatewayServiceConfig(tokens={"fixture-body": "test"}))
        events = []
        service.subscribe_events(events.append)
        await service.handler(FailedSocket(), '/robot')
        closed = next(event for event in events if event.get('status') == 'disconnected')
        self.assertEqual(closed['close_code'], 1002)
        self.assertEqual(closed['close_reason'], 'invalid opcode')

    async def test_invalid_control_reports_owning_protocol_error_on_disconnect(self):
        service = GatewayService(GatewayServiceConfig(tokens={"fixture-body": "test"}))
        socket = LifecycleSocket()
        socket.incoming.put_nowait('{')
        events = []
        service.subscribe_events(events.append)
        await service.handler(socket, '/robot')
        closed = next(event for event in events if event.get('status') == 'disconnected')
        self.assertEqual(closed['close_code'], 1002)
        self.assertEqual(closed['close_reason'], 'malformed control frame: invalid JSON')

    async def test_automatic_requests_use_freestyle_and_library_stays_manual(self):
        from unittest.mock import AsyncMock
        service = GatewayService(GatewayServiceConfig(tokens={}))
        for robot in ("one", "two"):
            service._connections[robot] = GatewayConnection(service, LifecycleSocket(), robot, 1)
        service.queue_intent = AsyncMock(return_value=17)
        service.freestyle_motion = AsyncMock(return_value={"job_id": "model-motion"})
        service.motion_systems["one"] = "library"
        for robot in ("one", "two"):
            self.assertEqual(await service.request_motion("stretch", robot_id=robot),
                             {"system": "freestyle", "jobId": "model-motion", "state": "submitted"})
        service.queue_intent.assert_not_awaited()
        self.assertEqual(service.freestyle_motion.await_count, 2)
        # The retained native API is still available for explicit manual control.
        await service.emote("wave", robot_id="one")
        service.queue_intent.assert_awaited_once()
        service.queue_intent.reset_mock()
        service.freestyle_motion = None
        with self.assertRaisesRegex(GatewayError, "Freestyle"):
            await service.request_motion("stand", robot_id="one")
        service.queue_intent.assert_not_awaited()

    async def test_camera_chunks_deliver_audio_before_complete_image_and_preserve_metadata(self):
        from protocol.binary_helpers import encode_binary_frame, CAMERA_CHUNK_FRAME_TYPE, MIC_PCM_FRAME_TYPE
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        frames = []
        async def received(frame):
            frames.append(frame)
        service.subscribe_frames(received)
        connection = GatewayConnection(service, LifecycleSocket(), "robot", 1)
        jpeg = b"\xff\xd8" + bytes(range(256)) * 40 + b"\xff\xd9"
        connection.camera_metadata = {"counter_base": 42, "origin": "request", "origin_id": 7}
        for offset in range(0, len(jpeg), 4083):
            chunk = struct.pack("<II", len(jpeg), offset) + jpeg[offset:offset+4083]
            await connection._handle_binary(encode_binary_frame(CAMERA_CHUNK_FRAME_TYPE, 42, chunk))
            await connection._handle_binary(encode_binary_frame(MIC_PCM_FRAME_TYPE, offset, bytes(640)))
            if offset + 4083 < len(jpeg):
                self.assertTrue(all(frame["frame_type"] == MIC_PCM_FRAME_TYPE for frame in frames))
        image = next(frame for frame in frames if frame["frame_type"] == 2)
        self.assertEqual(image["payload"], jpeg)
        self.assertEqual(image["camera_metadata"]["origin_id"], 7)
        self.assertEqual(connection.camera_frames_received, 1)
        self.assertEqual(len(frames), 4)
        self.assertIsNone(connection.camera_chunks)

    async def test_camera_chunks_do_not_cross_connections_or_publish_incomplete_images(self):
        from protocol.binary_helpers import encode_binary_frame, CAMERA_CHUNK_FRAME_TYPE
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        frames = []
        async def received(frame):
            frames.append(frame)
        service.subscribe_frames(received)
        old = GatewayConnection(service, LifecycleSocket(), "robot", 1)
        new = GatewayConnection(service, LifecycleSocket(), "robot", 2)
        def chunk(counter, total, offset, data):
            return encode_binary_frame(CAMERA_CHUNK_FRAME_TYPE, counter, struct.pack("<II", total, offset) + data)
        await old._handle_binary(chunk(1, 6, 0, b"\xff\xd8"))
        await new._handle_binary(chunk(1, 6, 2, b"ab\xff\xd9"))
        self.assertEqual(frames, [])
        await new._handle_binary(chunk(2, 6, 0, b"\xff\xd8"))
        await new._handle_binary(chunk(2, 6, 3, b"b\xff\xd9"))
        self.assertEqual(frames, [])
        await new._handle_binary(chunk(3, 4, 0, b"\xff\xd8\xff\xd9"))
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["counter"], 3)
        self.assertEqual(frames[0]["epoch"], 2)

    async def test_calibration_readback_preserves_body_command_ownership(self):
        from protocol.control_v1 import BODY_CALIBRATION_FEATURE
        class Socket:
            closed=False
            async def send(self,raw):pass
        service=GatewayService(GatewayServiceConfig(tokens={'robot':'test'}))
        connection=GatewayConnection(service,Socket(),'robot',1,model='v2-12servo',features=(BODY_CALIBRATION_FEATURE,))
        connection.body_command_sequence=321
        connection.body_command={'t':'intent','name':'walk','seq':321}
        await connection.send_command({'t':'calibration','op':'get'},received_at=service.clock())
        self.assertEqual(connection.body_command_sequence,321)
        self.assertEqual(connection.body_command['name'],'walk')
        connection.cancel_pending()

    async def test_camera_metadata_is_matched_once_to_its_binary_frame(self):
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE, encode_binary_frame
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        connection = GatewayConnection(service, object(), "robot", 4)
        frames = []
        service.subscribe_frames(frames.append)
        await connection._handle_control({'t': 'cam_meta', 'res': 'VGA', 'fps': 1,
            'counter_base': 17, 'origin': 'request', 'origin_id': 31, 'boot_id':0, 'frame_completed_us':123456})
        await connection._handle_binary(encode_binary_frame(CAMERA_JPEG_FRAME_TYPE, 17, b'\xff\xd8jpeg\xff\xd9'))
        await connection._handle_binary(encode_binary_frame(CAMERA_JPEG_FRAME_TYPE, 18, b'\xff\xd8preview\xff\xd9'))
        self.assertEqual(frames[0]['camera_metadata']['origin_id'], 31)
        self.assertEqual(frames[0]['camera_metadata']['boot_id'], 0)
        self.assertEqual(frames[0]['camera_metadata']['frame_completed_us'], 123456)
        self.assertEqual(frames[0]['epoch'], 4)
        self.assertNotIn('camera_metadata', frames[1])
        await connection._handle_control({'t': 'cam_meta', 'res': 'VGA', 'fps': 1,
            'counter_base': 19, 'origin': 'request', 'origin_id': 32})
        await connection._handle_binary(encode_binary_frame(CAMERA_JPEG_FRAME_TYPE, 20, b'\xff\xd8other\xff\xd9'))
        self.assertNotIn('camera_metadata', frames[2])

    async def test_walking_feedback_does_not_change_leveling_or_motion(self):
        class Socket:
            closed = False
            def __init__(self): self.sent = []
            async def send(self, raw): self.sent.append(json.loads(raw))
        service = GatewayService(GatewayServiceConfig(tokens={"robot":"test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo",
                                       features=("balance_control_v1", "walking_feedback_v1"))
        service._connections["robot"] = connection
        connection.body_command_sequence = 321
        task = asyncio.create_task(service.body_balance("walking", {"enabled":True}, robot_id="robot"))
        while not socket.sent: await asyncio.sleep(0)
        self.assertEqual(socket.sent[-1], {"t":"balance", "op":"walking", "enabled":True, "seq":1})
        await connection._handle_control({"t":"ack", "seq":1})
        reply = {"t":"balance_status", "seq":1, "enabled":False, "saved":True, "active":False,
                 "walking_enabled":True, "walking_saved":True}
        await connection._handle_control(reply)
        self.assertEqual(await task, reply)
        self.assertEqual(connection.body_command_sequence, 321)
        self.assertFalse(connection.last_balance["enabled"])

    async def test_balance_readback_preserves_motion_owner(self):
        class Socket:
            closed = False
            def __init__(self): self.sent = []
            async def send(self, raw): self.sent.append(json.loads(raw))
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo",
                                       features=("balance_control_v1",))
        service._connections["robot"] = connection
        connection.body_command_sequence = 321
        connection.body_command_source = "manual"
        connection.body_command = {"t":"intent", "name":"walk", "seq":321}
        task = asyncio.create_task(service.body_balance("save", {"enabled":False}, robot_id="robot"))
        while not socket.sent: await asyncio.sleep(0)
        message = socket.sent[-1]
        self.assertEqual(message, {"t":"balance", "seq":1, "op":"save", "enabled":False})
        result = {"t":"balance_status", "seq":1, "enabled":False, "saved":True, "active":False}
        await connection._handle_control(result)  # Not a receipt before ACK.
        self.assertIsNone(connection.last_balance)
        await connection._handle_control({"t":"ack", "seq":1})
        self.assertFalse(task.done())
        await connection._handle_control({**result, "seq":999})
        self.assertIsNone(connection.last_balance)
        await connection._handle_control(result)
        self.assertEqual(await task, result)
        self.assertEqual(service.status()["robots"]["robot"]["balance_settings"], result)
        self.assertEqual(connection.body_command_sequence, 321)
        self.assertEqual(connection.body_command["name"], "walk")
        self.assertEqual(len(socket.sent), 1)
        with self.assertRaisesRegex(GatewayError, "unknown self-leveling"):
            await service.body_balance("save", {"angle":10}, robot_id="robot")
        connection.features = ()
        with self.assertRaisesRegex(GatewayError, "firmware"):
            await service.body_balance("get", robot_id="robot")
        self.assertEqual(len(socket.sent), 1)

    async def test_gyro_calibration_preserves_motion_and_uses_receipts(self):
        class Socket:
            closed = False
            def __init__(self): self.sent = []
            async def send(self, raw): self.sent.append(json.loads(raw))
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo",
                                       features=("balance_control_v1",))
        service._connections["robot"] = connection
        connection.body_command_sequence = 321
        with self.assertRaisesRegex(GatewayError, "stationary gyro"):
            await service.body_balance("calibrate_gyro", robot_id="robot")
        self.assertEqual(socket.sent, [])
        connection.features += ("balance_feedback_v1",)
        task = asyncio.create_task(service.body_balance("calibrate_gyro", robot_id="robot"))
        while not socket.sent: await asyncio.sleep(0)
        self.assertEqual(socket.sent[-1], {"t":"balance", "op":"calibrate_gyro", "seq":1})
        await connection._handle_control({"t":"ack", "seq":1})
        reply = {"t":"balance_status", "seq":1, "enabled":False, "saved":True, "active":False}
        await connection._handle_control(reply)
        self.assertEqual(await task, reply)
        self.assertEqual(connection.body_command_sequence, 321)
        self.assertEqual(len(socket.sent), 1)

    async def test_balance_tuning_negotiation_and_atomic_readback(self):
        class Socket:
            closed = False
            def __init__(self): self.sent = []
            async def send(self,raw): self.sent.append(json.loads(raw))
        service=GatewayService(GatewayServiceConfig(tokens={"robot":"test"}))
        socket=Socket()
        connection=GatewayConnection(service,socket,"robot",1,model="v2-12servo",features=("balance_control_v1",))
        service._connections["robot"]=connection
        fields={"enabled":False,"strength":1.75,"damping":.6,"roll_deg":-2,"pitch_deg":3}
        with self.assertRaisesRegex(GatewayError,"tune self-leveling"):
            await service.body_balance("save",fields,robot_id="robot")
        self.assertEqual(socket.sent,[])
        connection.features+=("balance_tuning_v1",)
        task=asyncio.create_task(service.body_balance("save",fields,robot_id="robot"))
        while not socket.sent: await asyncio.sleep(0)
        self.assertEqual(socket.sent[-1],{"t":"balance","op":"save","seq":1,**fields})
        await connection._handle_control({"t":"ack","seq":1})
        result={"t":"balance_status","seq":1,"saved":True,"active":False,"tuning_saved":True,**fields}
        await connection._handle_control(result)
        self.assertEqual(await task,result)

    async def test_maintenance_address_uses_selected_remote_peer(self) -> None:
        from types import SimpleNamespace
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = SimpleNamespace(remote_address=("192.0.2.7", 32100), local_address=("192.0.2.1", 8790))
        connection = GatewayConnection(service, socket, "robot", 1)
        service._connections["robot"] = connection
        self.assertEqual(await service.maintenance_address("robot"), "192.0.2.7")
        with self.assertRaises(RobotOfflineError): await service.maintenance_address("other")
        connection.transport = "bridge"
        with self.assertRaises(GatewayError): await service.maintenance_address("robot")

    async def test_speech_cancellation_uses_audio_command_and_preserves_dispatch_receipt(self) -> None:
        from contextlib import asynccontextmanager
        messages, dispatches = [], []

        class Socket:
            closed = False
            async def send(self, raw):
                message = json.loads(raw)
                self_test.assertEqual(dispatches, [message["seq"]])
                messages.append(message)
                await connection._handle_control({"t": "ack", "seq": message["seq"]})

        @asynccontextmanager
        async def record(sequence):
            dispatches.append(sequence)
            yield

        self_test = self
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        connection = GatewayConnection(service, Socket(), "robot", 1)
        service._connections["robot"] = connection
        sequence = await service.cancel_speech(robot_id="robot", on_sequence=record)
        self.assertEqual((messages[0]["t"], messages[0]["op"]), ("tts", "cancel"))
        self.assertEqual((await service.wait_terminal(sequence, robot_id="robot"))["t"], "ack")

    async def test_audio_controls_and_pre_gate_meter(self) -> None:
        class Socket:
            closed = False
            def __init__(self):
                self.sent = []
            async def send(self, raw):
                self.sent.append(json.loads(raw))

        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo",
                                       capabilities={"microphone": True, "wake": True, "speaker": True})
        service._connections["robot"] = connection
        with self.assertRaisesRegex(GatewayError, "audio input adjustments"):
            await service.set_microphone(on=True, gate="wake", gain_db=36, robot_id="robot")
        with self.assertRaisesRegex(GatewayError, "audio input adjustments"):
            await service.set_wake_configuration(enabled=True, model="ainekio", threshold=0.4, robot_id="robot")
        self.assertEqual(socket.sent, [])
        self.assertEqual(connection.next_sequence, 1)
        with self.assertRaisesRegex(GatewayError, "saved speaker volume"):
            await service.set_speaker_volume(volume_percent=37, robot_id="robot")
        connection.features = ("audio_input_v1",)
        with self.assertRaisesRegex(GatewayError, "recording timing"):
            await service.set_microphone(on=True, gate="wake", silence_ms=2000, robot_id="robot")
        seq = await service.set_microphone(on=True, gate="wake", gain_db=36, robot_id="robot")
        self.assertEqual(socket.sent[-1], {"t": "mic", "seq": seq, "on": True, "gate": "wake", "gain_db": 36})
        await connection._handle_control({"t": "ack", "seq": seq})
        seq = await service.set_wake_configuration(enabled=True, model="ainekio", threshold=0.4, robot_id="robot")
        self.assertEqual(socket.sent[-1]["threshold"], 0.4)
        await connection._handle_control({"t": "ack", "seq": seq})
        audio = {"on": True, "listening": True, "gate": "wake", "gain_db": 36,
                 "wake_enabled": True, "wake_threshold": 0.4, "rms": 0.08, "peak": 0.24,
                 "speaker_volume_percent": 37}
        audio.update(vad_mode=2, silence_ms=2000, max_recording_ms=15000)
        # Meter updates without a wake event or any transmitted microphone PCM.
        await connection._handle_control({"t": "ping", "clock_ms": 12000, "audio": audio})
        self.assertEqual(socket.sent[-1], {"t": "pong", "external_speech": False})
        entry = service.status()["robots"]["robot"]
        self.assertEqual(entry["audio_input"], audio)
        self.assertEqual(entry["microphone_level"], 0.08)
        self.assertLess(entry["audio_input_age_ms"], 100)
        seq = await service.set_microphone(on=True, gate="wake", vad_mode=1, silence_ms=2400,
            max_recording_ms=10000, robot_id="robot")
        self.assertEqual({key: socket.sent[-1][key] for key in ("vad_mode", "silence_ms", "max_recording_ms")},
            {"vad_mode": 1, "silence_ms": 2400, "max_recording_ms": 10000})
        await connection._handle_control({"t": "ack", "seq": seq})
        for volume in (0, 37, 100):
            seq = await service.set_speaker_volume(volume_percent=volume, robot_id="robot")
            self.assertEqual(socket.sent[-1], {"t": "speaker", "seq": seq, "volume_percent": volume})
        # Gated PCM does not overwrite the pre-gate meter on upgraded bodies.
        await connection._handle_binary(b"\x01" + struct.pack("<I320h", 1, *([0] * 320)))
        self.assertEqual(connection.microphone_level, 0.08)
        await connection._handle_control({"t": "pong", "audio": {**audio, "listening": False}})
        self.assertEqual(connection.microphone_level, 0)

    async def test_independent_camera_profiles_require_negotiation_before_sending(self) -> None:
        class Socket:
            closed = False
            sent = []

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo", capabilities={"camera": True})
        service._connections["robot"] = connection
        with self.assertRaisesRegex(GatewayError, "independent snapshot"):
            await service.set_camera(on=True, fps=5, resolution="QVGA", snapshot_resolution="XGA", robot_id="robot")
        self.assertEqual(socket.sent, [])
        self.assertEqual(connection.next_sequence, 1)
        connection.features = (CAMERA_PROFILES_FEATURE,)
        for resolution in ("AUTO", "960P", "FHD"):
            with self.assertRaisesRegex(GatewayError, "adaptive/high-resolution"):
                await service.set_camera(on=False, fps=0, resolution="VGA", snapshot_resolution=resolution, robot_id="robot")
        self.assertEqual(socket.sent, [])
        self.assertEqual(connection.next_sequence, 1)
        sequence = await service.set_camera(on=True, fps=5, resolution="QVGA", snapshot_resolution="XGA", robot_id="robot")
        self.assertEqual(socket.sent, [{"t": "cam", "seq": sequence, "on": True, "fps": 5, "res": "QVGA", "snapshot_res": "XGA"}])
        await connection._handle_control({"t": "ack", "seq": sequence})

        connection.features = (CAMERA_PROFILES_FEATURE, CAMERA_ADAPTIVE_FEATURE)
        for resolution in ("AUTO", "960P", "FHD"):
            sequence = await service.set_camera(on=False, fps=0, resolution="VGA", snapshot_resolution=resolution, robot_id="robot")
            self.assertEqual(socket.sent[-1]["snapshot_res"], resolution)
            await connection._handle_control({"t": "ack", "seq": sequence})
        self.assertEqual((await service.wait_terminal(sequence))["t"], "ack")
        # Existing stream callers retain their envelope and leave the still profile alone.
        sequence = await service.set_camera(on=False, fps=0, resolution="VGA", robot_id="robot")
        self.assertNotIn("snapshot_res", socket.sent[-1])
        await connection._handle_control({"t": "ack", "seq": sequence})

    async def test_hd_camera_controls_negotiate_and_preserve_exact_manual_values(self):
        class Socket:
            closed = False
            def __init__(self): self.sent = []
            async def send(self, raw): self.sent.append(json.loads(raw))
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo", capabilities={"camera": True})
        service._connections["robot"] = connection
        settings = dict(on=True, fps=3, resolution="960P", exposure_us=50000, gain_x16=64, jpeg_quality=85, robot_id="robot")
        with self.assertRaisesRegex(GatewayError, "camera_controls_v1"):
            await service.set_camera(**settings)
        self.assertEqual(socket.sent, [])
        connection.features = ("camera_controls_v1",)
        for resolution in ("XGA", "960P", "FHD"):
            sequence = await service.set_camera(**{**settings, "resolution": resolution})
            self.assertEqual(socket.sent[-1], {"t": "cam", "seq": sequence, "on": True, "fps": 3, "res": resolution,
                "exposure_us": 50000, "gain_x16": 64, "jpeg_quality": 85})
            await connection._handle_control({"t": "ack", "seq": sequence})
        before = len(socket.sent)
        for changes in ({"exposure_us": 99}, {"gain_x16": 1}, {"jpeg_quality": 101}, {"gain_x16": None}):
            with self.assertRaises(ValueError):
                await service.set_camera(**{**settings, **changes})
        self.assertEqual(len(socket.sent), before)
        sequence = await service.set_camera(**{**settings, "exposure_us": 0, "gain_x16": 0})
        self.assertEqual(socket.sent[-1]["gain_x16"], 0)
        await connection._handle_control({"t": "ack", "seq": sequence})

    async def test_camera_motion_exposure_has_independent_negotiation_and_correlated_receipt(self):
        class Socket:
            closed = False
            def __init__(self): self.sent = []
            async def send(self, raw): self.sent.append(json.loads(raw))
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 1, model="v2-12servo", capabilities={"camera": True})
        service._connections["robot"] = connection
        settings = dict(on=True, fps=5, resolution="VGA", max_exposure_us=10000, robot_id="robot")
        for features in ((), ("camera_controls_v1",)):
            connection.features = features
            with self.assertRaisesRegex(GatewayError, "camera_motion_exposure_v1"):
                await service.set_camera(**settings)
        self.assertEqual(socket.sent, [])
        self.assertEqual(connection.next_sequence, 1)
        connection.features = ("camera_motion_exposure_v1",)
        for value in (-1, 4294967296, 1.5, True):
            with self.assertRaises(ValueError):
                await service.set_camera(**{**settings, "max_exposure_us": value})
        self.assertEqual(socket.sent, [])
        for value in (10000, 4294967295, 0):
            pending = asyncio.create_task(service.set_camera(**{**settings, "max_exposure_us": value}, wait_for_ack=True))
            await asyncio.sleep(0)
            self.assertFalse(pending.done())
            seq = socket.sent[-1]["seq"]
            self.assertEqual(socket.sent[-1], {"t": "cam", "seq": seq, "on": True, "fps": 5,
                "res": "VGA", "max_exposure_us": value})
            await connection._handle_control({"t": "ack", "seq": seq})
            self.assertEqual(await pending, seq)
        pending = asyncio.create_task(service.set_camera(**settings, wait_for_ack=True))
        await asyncio.sleep(0)
        await connection._handle_control({"t": "nak", "seq": socket.sent[-1]["seq"],
            "code": "range", "msg": "Exposure ceiling is shorter than a sensor line"})
        with self.assertRaisesRegex(GatewayError, "shorter than a sensor line"):
            await pending
        # Legacy callers omit the ceiling and keep the existing asynchronous API.
        sequence = await service.set_camera(on=True, fps=5, resolution="VGA", robot_id="robot")
        self.assertNotIn("max_exposure_us", socket.sent[-1])
        await connection._handle_control({"t": "ack", "seq": sequence})

    def test_gateway_liveness_defaults_match_physical_body_contract(self) -> None:
        config = GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        self.assertEqual(config.ping_interval_s, 1.0)
        with self.assertRaisesRegex(ValueError, "between 0.01 and 60"):
            GatewayServiceConfig(
                tokens={"ainekio-test-01": "test-token"},
                ping_interval_s=0.0,
            )

    def test_gateway_reports_stale_before_transport_disconnects(self) -> None:
        class Socket:
            closed = False

        now = [10.0]
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"}),
            clock=lambda: now[0],
        )
        service._connections["ainekio-test-01"] = GatewayConnection(
            service,
            Socket(),
            "ainekio-test-01",
            1,
        )

        fresh = service.status()["robots"]["ainekio-test-01"]
        self.assertEqual(fresh["connection_state"], "online")
        self.assertEqual(fresh["heartbeat_age_ms"], 0)

        now[0] += 4.0
        stale = service.status()["robots"]["ainekio-test-01"]
        self.assertEqual(stale["connection_state"], "stale")
        self.assertEqual(stale["heartbeat_age_ms"], 4000)

    async def test_gateway_api_tracks_command_lifecycle(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(f"ws://127.0.0.1:{port}/robot")
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")

            for expected_sequence, (intent, params) in enumerate(
                (("stand", None), ("emote", {"asset": "curious"})), start=1
            ):
                sequence = await service.queue_intent(intent, params)
                terminal = await service.wait_terminal(
                    sequence, robot_id="ainekio-test-01", epoch=1, timeout=None
                )

                self.assertEqual(sequence, expected_sequence)
                self.assertEqual(terminal, {"t": "done", "seq": sequence})
                self.assertEqual(service.terminals[-1]["epoch"], 1)

            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_p4_freestyle_selects_map_two_and_keeps_completion_pending(self):
        class Socket:
            closed=False
            def __init__(self): self.sent=[]
            async def send(self,raw): self.sent.append(json.loads(raw))
        service=GatewayService(GatewayServiceConfig(tokens={"robot":"test"}))
        socket=Socket()
        connection=GatewayConnection(service,socket,"robot",1,model="v2-12servo",features=("motion_targets_v1",))
        service._connections["robot"]=connection
        seq=await service.queue_motion_plan([[12000,[-11768]*12]],end="hold",control="targets",robot_id="robot")
        self.assertEqual(socket.sent[-1]["map"],2)
        self.assertEqual(socket.sent[-1]["control"],"targets")
        self.assertEqual(socket.sent[-1]["frames"],[[12000,[-11768]*12]])
        self.assertTrue(connection.pending[seq].needs_done)
        self.assertFalse(connection.pending[seq].future.done())
        next_seq=connection.next_sequence
        with self.assertRaises(ValueError):
            await service.queue_motion_plan([[100,[9000]*8]],end="hold",control="targets",robot_id="robot")
        self.assertEqual(connection.next_sequence,next_seq)

    async def test_gateway_motion_plan_requires_feature_and_tracks_done(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(f"ws://127.0.0.1:{port}/robot")
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")

            self.assertEqual(
                service.status()["robots"]["ainekio-test-01"]["features"],
                ["motion_plan_v1"],
            )
            sequence = await service.queue_motion_plan(
                [[300, [9000] * 8]],
                end="hold",
            )
            self.assertEqual(
                await service.wait_terminal(sequence),
                {"t": "done", "seq": sequence},
            )

            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_freshness_is_checked_before_sequence_assignment(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(
                tokens={"ainekio-test-01": "test-token"},
                max_action_age_ms=100,
            )
        )

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(f"ws://127.0.0.1:{port}/robot")
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")

            with self.assertRaises(ActionExpiredError):
                await service.queue_intent("stand", received_at=monotonic() - 1.0)

            sequence = await service.set_profile("tether")
            terminal = await service.wait_terminal(sequence)
            self.assertEqual(sequence, 1)
            self.assertEqual(terminal, {"t": "ack", "seq": 1})

            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_gateway_persists_disabled_wake_configuration_on_body(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(f"ws://127.0.0.1:{port}/robot")
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")

            sequence = await service.set_wake_configuration(
                enabled=False,
                model="ainekio",
            )
            self.assertEqual(
                await service.wait_terminal(sequence),
                {"t": "ack", "seq": sequence},
            )
            self.assertEqual(
                client.wake_settings,
                {"enabled": False, "model": "ainekio", "ready": False},
            )

            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_tts_api_preserves_start_frames_end_order(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(f"ws://127.0.0.1:{port}/robot")
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")

            start_sequence = await service.tts_speak([bytes(640), bytes(640)])
            terminal = await service.wait_terminal(start_sequence)

            self.assertEqual(start_sequence, 1)
            self.assertEqual(terminal, {"t": "done", "seq": 1})
            self.assertEqual(service.terminals[-1]["seq"], 1)
            self.assertEqual(len(client.received_binary), 2)

            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_tts_waits_for_start_ack_before_sending_pcm(self) -> None:
        class Socket:
            closed = False

            def __init__(self) -> None:
                self.sent: list[object] = []

            async def send(self, payload: object) -> None:
                self.sent.append(payload)

        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )
        socket = Socket()
        connection = GatewayConnection(
            service,
            socket,
            "ainekio-test-01",
            1,
        )
        service._connections["ainekio-test-01"] = connection

        send_task = asyncio.create_task(service.tts_speak([bytes(640)]))
        await asyncio.sleep(0)

        self.assertEqual(len(socket.sent), 1)
        self.assertEqual(
            json.loads(str(socket.sent[0])),
            {"t": "tts", "op": "start", "seq": 1},
        )

        await connection._handle_control({"t": "ack", "seq": 1})
        self.assertEqual(await send_task, 1)
        self.assertEqual(len(socket.sent), 3)
        self.assertIsInstance(socket.sent[1], bytes)
        self.assertEqual(len(socket.sent[1]), 645)
        self.assertEqual(
            json.loads(str(socket.sent[2])),
            {"t": "tts", "op": "end", "seq": 2},
        )

    async def test_wrong_token_and_offline_actions_are_rejected(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "correct-token"})
        )
        with self.assertRaises(RobotOfflineError):
            await service.queue_intent("stand")

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(
                f"ws://127.0.0.1:{port}/robot",
                auth_token="wrong-token",
            )
            with self.assertRaises(RuntimeError):
                await client.run_once()

    async def test_replacement_reads_heartbeats_while_previous_socket_closes(self) -> None:
        now = [0.0]
        service = GatewayService(GatewayServiceConfig(tokens={'fixture-body': 'test'}), clock=lambda: now[0])
        old, new = LifecycleSocket(), LifecycleSocket(acknowledge=True)
        old_task = asyncio.create_task(service.handler(old, '/robot'))
        await asyncio.wait_for(old.welcomed.wait(), 1)
        old_sequence = await service.queue_intent('stand')
        old.close_release = asyncio.Event()
        new_task = asyncio.create_task(service.handler(new, '/robot'))
        try:
            await asyncio.wait_for(old.close_started.wait(), 1)
            await asyncio.wait_for(new.welcomed.wait(), 1)
            self.assertFalse(old.closed)
            now[0] = 2.0
            new.incoming.put_nowait(json.dumps({'t': 'ping', 'clock_ms': 12000}))
            await asyncio.wait_for(new.pong.wait(), 1)
            sequence = await service.queue_intent('stand')
            terminal = await service.wait_terminal(sequence, robot_id='fixture-body', timeout=1)
            self.assertEqual(terminal['t'], 'done')
            self.assertEqual(service._connections['fixture-body'].body_clock_ms, 12000)
            old_results = [item for item in service.terminals if item['epoch'] == 1 and item['seq'] == old_sequence]
            self.assertEqual(old_results[-1]['result']['code'], 'reconnect')
        finally:
            old.close_release.set()
            await old.close()
            await new.close()
            await asyncio.gather(old_task, new_task)

    async def test_lost_heartbeats_close_the_old_session_and_allow_reconnect(self) -> None:
        now = [0.0]
        service = GatewayService(GatewayServiceConfig(tokens={'fixture-body': 'test'}), clock=lambda: now[0])
        old = LifecycleSocket()
        old_task = asyncio.create_task(service.handler(old, '/robot'))
        await asyncio.wait_for(old.welcomed.wait(), 1)
        old_sequence = await service.queue_intent('stand')
        now[0] = 3.0
        old.incoming.put_nowait(json.dumps({'t': 'ping', 'clock_ms': 13000}))
        await asyncio.wait_for(old.pong.wait(), 1)
        now[0] = 6.8
        await asyncio.sleep(0.15)
        self.assertFalse(old.closed)  # Silence from the user is not lost robot liveness.
        now[0] = 7.1
        await asyncio.wait_for(old.close_started.wait(), 1)
        await asyncio.wait_for(old_task, 1)
        self.assertNotIn('fixture-body', service._connections)
        self.assertTrue(any(item['seq'] == old_sequence and item['result']['outcome_unknown']
                            for item in service.terminals))

        replacement = LifecycleSocket(acknowledge=True)
        replacement_task = asyncio.create_task(service.handler(replacement, '/robot'))
        try:
            await asyncio.wait_for(replacement.welcomed.wait(), 1)
            self.assertFalse(any(item.get('t') == 'intent' for item in replacement.sent))
            sequence = await service.queue_intent('stand')
            terminal = await service.wait_terminal(sequence, robot_id='fixture-body', timeout=1)
            self.assertEqual(terminal['t'], 'done')
        finally:
            await replacement.close()
            await replacement_task

    async def test_connected_callback_can_receive_its_command_receipt(self) -> None:
        service = GatewayService(GatewayServiceConfig(tokens={'fixture-body': 'test'}))
        socket = LifecycleSocket(acknowledge=True)
        completed = asyncio.Event()
        async def connected(event):
            if event.get('status') != 'connected':
                return
            sequence = await service.queue_intent('stand')
            terminal = await service.wait_terminal(sequence, robot_id='fixture-body', timeout=1)
            self.assertEqual(terminal['t'], 'done')
            completed.set()
        service.subscribe_events(connected)
        task = asyncio.create_task(service.handler(socket, '/robot'))
        try:
            await asyncio.wait_for(completed.wait(), 1)
        finally:
            await socket.close()
            await task

    async def test_duplicate_connection_cancels_old_epoch_and_closes_4000(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )
        first_disconnected = asyncio.Event()
        events: list[dict[str, object]] = []

        def record_event(event: dict[str, object]) -> None:
            events.append(event)
            if (
                event.get("t") == "connection"
                and event.get("status") == "disconnected"
                and event.get("epoch") == 1
            ):
                first_disconnected.set()

        service.subscribe_events(record_event)
        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            uri = f"ws://127.0.0.1:{port}/robot"
            first = await connect(uri, ping_interval=None)
            await first.send(
                json.dumps(
                    {
                        "t": "hello",
                        "ver": 1,
                        "fw": "test",
                        "id": "ainekio-test-01",
                        "auth": "test-token",
                    }
                )
            )
            self.assertEqual(json.loads(await first.recv())["epoch"], 1)
            sequence = await service.queue_intent("stand")
            command = json.loads(await first.recv())
            self.assertEqual(command["seq"], sequence)
            await first.send(json.dumps({"t": "ack", "seq": sequence}))

            second = await connect(uri, ping_interval=None)
            await second.send(
                json.dumps(
                    {
                        "t": "hello",
                        "ver": 1,
                        "fw": "test",
                        "id": "ainekio-test-01",
                        "auth": "test-token",
                    }
                )
            )
            self.assertEqual(json.loads(await second.recv())["epoch"], 2)
            await first.wait_closed()

            self.assertEqual(first.close_code, 4000)
            await asyncio.wait_for(first_disconnected.wait(), timeout=1.0)
            self.assertIn(
                {
                    "t": "connection",
                    "status": "disconnected",
                    "robot_id": "ainekio-test-01",
                    "epoch": 1,
                    "transport": "lan",
                    "close_code": 4000,
                    "close_reason": "new authenticated connection",
                },
                events,
            )
            self.assertEqual(
                service.terminals[-1]["result"],
                {"t": "cancelled", "seq": sequence, "code": "reconnect", "outcome_unknown": True},
            )
            await second.close()

    async def test_gateway_tolerates_brief_control_gap(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(
                tokens={"ainekio-test-01": "test-token"},
                ping_interval_s=0.05,
            )
        )
        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            socket = await connect(
                f"ws://127.0.0.1:{port}/robot",
                ping_interval=None,
            )
            await socket.send(
                json.dumps(
                    {
                        "t": "hello",
                        "ver": 1,
                        "fw": "test",
                        "id": "ainekio-test-01",
                        "auth": "test-token",
                    }
                )
            )
            self.assertEqual(json.loads(await socket.recv())["t"], "welcome")

            self.assertEqual(json.loads(await socket.recv())["t"], "ping")
            # A response can arrive after multiple scheduler ticks without
            # converting an idle but healthy session into an outage.
            await asyncio.sleep(0.1)
            await socket.send(json.dumps({"t": "pong"}))
            self.assertFalse(socket.closed)
            self.assertEqual(json.loads(await socket.recv())["t"], "ping")
            await socket.send(json.dumps({"t": "pong"}))
            await socket.close()

    async def test_silent_controller_is_not_disconnected_by_idle_timer(self) -> None:
        events: list[dict[str, object]] = []
        service = GatewayService(
            GatewayServiceConfig(
                tokens={"ainekio-test-01": "test-token"},
                ping_interval_s=0.05,
            )
        )
        service.subscribe_events(events.append)
        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            socket = await connect(
                f"ws://127.0.0.1:{port}/robot",
                ping_interval=None,
            )
            await socket.send(
                json.dumps(
                    {
                        "t": "hello",
                        "ver": 1,
                        "fw": "test",
                        "id": "ainekio-test-01",
                        "auth": "test-token",
                    }
                )
            )
            self.assertEqual(json.loads(await socket.recv())["t"], "welcome")
            # Staying silent for several heartbeat periods must not turn an
            # established home-companion session into an outage.
            for _ in range(4):
                self.assertEqual(json.loads(await socket.recv())["t"], "ping")
            self.assertFalse(socket.closed)
            self.assertIn("ainekio-test-01", service.status()["robots"])
            self.assertFalse(
                any(event.get("status") == "disconnected" for event in events)
            )
            await socket.close()

    async def test_token_revocation_closes_active_socket_and_rejects_reconnect(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )
        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            uri = f"ws://127.0.0.1:{port}/robot"
            socket = await connect(uri, ping_interval=None)
            hello = {
                "t": "hello",
                "ver": 1,
                "fw": "test",
                "id": "ainekio-test-01",
                "auth": "test-token",
            }
            await socket.send(json.dumps(hello))
            await socket.recv()

            await service.revoke_token("ainekio-test-01")
            await socket.wait_closed()
            self.assertEqual(socket.close_code, 4001)

            rejected = await connect(uri, ping_interval=None)
            await rejected.send(json.dumps(hello))
            self.assertEqual(json.loads(await rejected.recv()), {"t": "err", "code": "auth"})
            await rejected.wait_closed()
            self.assertEqual(rejected.close_code, 4001)

    async def test_vad_pcm_reaches_stubbed_transcriber(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )
        transcript_ready = asyncio.Event()
        transcripts: list[dict[str, object]] = []

        def receive_transcript(transcript: dict[str, object]) -> None:
            transcripts.append(transcript)
            transcript_ready.set()

        service.subscribe_transcripts(receive_transcript)
        transcribed_audio: list[bytes] = []

        def transcribe(payload: bytes) -> str:
            transcribed_audio.append(payload)
            return "fixture transcript"

        AudioTranscriptPlugin(service, transcribe)
        vad_frames = [struct.pack("<320h", *([1200] * 320))] + [bytes(640) for _ in range(5)]

        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(
                f"ws://127.0.0.1:{port}/robot",
                vad_frames=vad_frames,
            )
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")
            sequence = await service.set_microphone(on=True, gate="vad")
            self.assertEqual(await service.wait_terminal(sequence), {"t": "ack", "seq": sequence})
            await asyncio.wait_for(transcript_ready.wait(), timeout=2.0)

            self.assertEqual(transcripts[0]["text"], "fixture transcript")
            self.assertEqual(transcripts[0]["first_counter"], 0)
            self.assertEqual(transcripts[0]["last_counter"], 5)
            self.assertEqual(transcripts[0]["duration_ms"], 120)
            with wave.open(io.BytesIO(transcribed_audio[0]), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getsampwidth(), 2)
                self.assertEqual(wav.getframerate(), 16000)
                self.assertEqual(wav.getnframes(), 1920)
            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_camera_frame_reaches_camera_plugin(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"})
        )
        frame_ready = asyncio.Event()
        payloads: list[bytes] = []
        loop = asyncio.get_running_loop()

        def consume(payload: bytes) -> None:
            payloads.append(payload)
            loop.call_soon_threadsafe(frame_ready.set)

        plugin = CameraFramePlugin(service, consume)
        self.addAsyncCleanup(plugin.aclose)
        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(
                f"ws://127.0.0.1:{port}/robot",
                camera_frame=b"\xff\xd8fixture\xff\xd9",
            )
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")
            sequence = await service.set_camera(on=True, fps=5, resolution="VGA")
            self.assertEqual(await service.wait_terminal(sequence), {"t": "ack", "seq": sequence})
            await asyncio.wait_for(frame_ready.wait(), timeout=2.0)

            self.assertEqual(payloads, [b"\xff\xd8fixture\xff\xd9"])
            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_slow_camera_inference_preserves_command_and_stop_receipts(self) -> None:
        service = GatewayService(GatewayServiceConfig(tokens={"ainekio-test-01": "test-token"}))
        inference_started, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def consume(payload: bytes) -> str:
            loop.call_soon_threadsafe(inference_started.set)
            if not release.wait(5):
                raise TimeoutError("test inference was not released")
            return "replayed scene"

        plugin = CameraFramePlugin(service, consume)
        self.addAsyncCleanup(plugin.aclose)
        async with serve(service.handler, "127.0.0.1", 0, ping_interval=None) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(
                f"ws://127.0.0.1:{port}/robot",
                camera_frame=b"\xff\xd8fixture\xff\xd9",
            )
            client_task = asyncio.create_task(client.run_once())
            try:
                await service.wait_connected("ainekio-test-01")
                camera_sequence = await service.set_camera(on=True, fps=5, resolution="VGA")
                self.assertEqual(await service.wait_terminal(camera_sequence, timeout=1),
                                 {"t": "ack", "seq": camera_sequence})
                await asyncio.wait_for(inference_started.wait(), 1)
                sequence = await service.queue_intent("stand")
                self.assertEqual(await service.wait_terminal(sequence, timeout=1),
                                 {"t": "done", "seq": sequence})
                stop_sequence = await service.estop()
                self.assertEqual(await service.wait_terminal(stop_sequence, timeout=1),
                                 {"t": "ack", "seq": stop_sequence})
                self.assertFalse(release.is_set())
            finally:
                release.set()
                await service.revoke_token("ainekio-test-01")
                await client_task

    async def test_gateway_allows_explicit_media_in_tether(self) -> None:
        service = GatewayService(
            GatewayServiceConfig(
                tokens={"ainekio-test-01": "test-token"},
                profile="tether",
            )
        )
        async with serve(
            service.handler,
            "127.0.0.1",
            0,
            ping_interval=None,
        ) as server:
            port = server.sockets[0].getsockname()[1]
            client = _TestRobotPeer(f"ws://127.0.0.1:{port}/robot")
            client_task = asyncio.create_task(client.run_once())
            await service.wait_connected("ainekio-test-01")

            sequence = await service.set_camera(on=True, fps=15, resolution="QVGA")
            self.assertEqual(await service.wait_terminal(sequence), {"t": "ack", "seq": 1})
            sequence = await service.set_microphone(on=True, gate="open")
            self.assertEqual(await service.wait_terminal(sequence), {"t": "ack", "seq": 2})
            caps = service.status()["robots"]["ainekio-test-01"]["effective_caps"]
            self.assertEqual(caps["camera_max_fps"], 15)
            self.assertIn("open", caps["microphone_gates"])
            await service.revoke_token("ainekio-test-01")
            await client_task

    async def test_wall_clock_jump_does_not_change_monotonic_freshness(self) -> None:
        class Socket:
            closed = False

            def __init__(self) -> None:
                self.sent: list[object] = []

            async def send(self, payload: object) -> None:
                self.sent.append(payload)

        now = [10.0]
        clock = GatewayClock(
            monotonic_clock=lambda: now[0],
            wall_clock=lambda: 1000.0,
        )
        service = GatewayService(
            GatewayServiceConfig(
                tokens={"ainekio-test-01": "test-token"},
                max_action_age_ms=100,
            ),
            clock_source=clock,
        )
        connection = GatewayConnection(service, Socket(), "ainekio-test-01", 1)
        service._connections["ainekio-test-01"] = connection

        service.jump_wall_clock(86400.0)
        self.assertEqual(clock.wall_time(), 87400.0)
        self.assertEqual(
            await service.queue_intent("stand", received_at=10.0),
            1,
        )

        now[0] = 10.2
        with self.assertRaises(ActionExpiredError):
            await service.queue_intent("stand", received_at=10.0)

    async def test_reentrant_command_subscriber_cannot_deadlock_send_lock_or_pong(self) -> None:
        service = GatewayService(GatewayServiceConfig(tokens={"fixture-body": "test"}))
        socket = LifecycleSocket(acknowledge=True)
        sync_order: list[int] = []
        service.subscribe_commands(lambda cmd: sync_order.append(int(cmd["seq"])))

        async def release_face_on_stand(cmd: dict[str, object]) -> None:
            if cmd.get("t") == "intent" and cmd.get("name") == "stand":
                await service.queue_intent("face", {"expr": "neutral"}, robot_id="fixture-body")

        service.subscribe_commands(release_face_on_stand)
        handler_task = asyncio.create_task(service.handler(socket, "/robot"))
        try:
            await asyncio.wait_for(socket.welcomed.wait(), 1.0)
            stand_seq = await asyncio.wait_for(service.queue_intent("stand", robot_id="fixture-body"), 1.0)
            self.assertEqual(stand_seq, 1)
            self.assertEqual(sync_order, [1, 2])
            socket.pong.clear()
            socket.incoming.put_nowait(json.dumps({"t": "ping", "clock_ms": 10500}))
            await asyncio.wait_for(socket.pong.wait(), 1.0)
            self.assertEqual((await service.wait_terminal(stand_seq, robot_id="fixture-body", timeout=1.0))["t"], "done")
        finally:
            await socket.close()
            await asyncio.wait_for(handler_task, 1.0)

    async def test_blocked_subscriber_vs_simulator_disconnect_preserves_receipts_and_cleanup(self) -> None:
        now = [0.0]
        service = GatewayService(GatewayServiceConfig(tokens={"fixture-body": "test"}), clock=lambda: now[0])
        socket = LifecycleSocket(acknowledge=True)
        subscriber_entered = asyncio.Event()
        release_subscriber = asyncio.Event()
        delivered_imus: list[int] = []
        sync_events: list[dict[str, object]] = []

        service.subscribe_events(sync_events.append)

        async def slow_or_blocked_subscriber(event: dict[str, object]) -> None:
            if event.get("t") == "imu":
                subscriber_entered.set()
                await release_subscriber.wait()
                delivered_imus.append(int(event["imu"]["timestamp_us"]))

        service.subscribe_events(slow_or_blocked_subscriber)
        handler_task = asyncio.create_task(service.handler(socket, "/robot"))
        try:
            await asyncio.wait_for(socket.welcomed.wait(), 1.0)
            def make_imu(ts_us: int) -> str:
                return json.dumps(
                    {
                        "t": "event",
                        "name": "imu",
                        "data": {
                            "boot_id": 1,
                            "timestamp_us": ts_us,
                            "age_us": 1000,
                            "available": True,
                            "fresh": True,
                            "startup": False,
                            "calibration_applied": True,
                            "gyro_recovery": False,
                            "acceleration_recovery": False,
                            "accelerometer_ignored": False,
                            "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
                            "acceleration_m_s2": [0.0, 0.0, 9.80665],
                            "angular_rate_rad_s": [0.0, 0.0, 0.0],
                        },
                    }
                )

            socket.incoming.put_nowait(make_imu(100_000))
            await asyncio.wait_for(subscriber_entered.wait(), 1.0)
            for ts_us in (120_000, 140_000, 160_000):
                socket.incoming.put_nowait(make_imu(ts_us))

            # 1. Blocked/slow subscriber must NOT block command dispatch, stop receipts, or heartbeats
            stand_seq = await asyncio.wait_for(service.queue_intent("stand", robot_id="fixture-body"), 1.0)
            self.assertEqual(await service.wait_terminal(stand_seq, robot_id="fixture-body", timeout=1.0), {"t": "done", "seq": stand_seq})
            stop_seq = await asyncio.wait_for(service.estop(robot_id="fixture-body"), 1.0)
            self.assertEqual((await service.wait_terminal(stop_seq, robot_id="fixture-body", timeout=1.0))["t"], "ack")

            # 2. Slow host equipment: clock jumps past CONTROL_STALE_SECONDS while a robot ping is buffered -> NO false disconnect
            socket.pong.clear()
            socket.incoming.put_nowait(json.dumps({"t": "ping", "clock_ms": 15000}))
            now[0] = 5.5
            await asyncio.wait_for(socket.pong.wait(), 1.0)
            self.assertFalse(socket.closed)
            self.assertEqual(service.status()["robots"]["fixture-body"]["connection_state"], "online")

            # Unblocking slow subscriber delivers first + coalesced freshest IMU rather than every stale intermediate
            release_subscriber.set()
            for _ in range(20):
                if delivered_imus == [100_000, 160_000]:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(delivered_imus, [100_000, 160_000])

            # 3. Re-block subscriber, leave a command pending, then simulate genuine robot disconnect (heartbeat silence)
            release_subscriber.clear()
            subscriber_entered.clear()
            socket.acknowledge = False
            pending_seq = await service.queue_intent("stand", robot_id="fixture-body")
            socket.incoming.put_nowait(
                json.dumps(
                    {
                        "t": "event",
                        "name": "imu",
                        "data": {
                            "boot_id": 1,
                            "timestamp_us": 200_000,
                            "age_us": 1000,
                            "available": True,
                            "fresh": True,
                            "startup": False,
                            "calibration_applied": True,
                            "gyro_recovery": False,
                            "acceleration_recovery": False,
                            "accelerometer_ignored": False,
                            "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
                            "acceleration_m_s2": [0.0, 0.0, 9.80665],
                            "angular_rate_rad_s": [0.0, 0.0, 0.0],
                        },
                    }
                )
            )
            await asyncio.wait_for(subscriber_entered.wait(), 1.0)

            now[0] = 10.0  # > CONTROL_STALE_SECONDS with empty socket -> true heartbeat loss
            await asyncio.wait_for(socket.close_started.wait(), 1.0)
            await asyncio.wait_for(handler_task, 1.5)
            self.assertNotIn("fixture-body", service._connections)
            self.assertTrue(
                any(
                    ev.get("t") == "connection" and ev.get("status") == "disconnected" and ev.get("epoch") == 1
                    for ev in sync_events
                )
            )
            self.assertTrue(
                any(item["seq"] == pending_seq and item["result"]["outcome_unknown"] for item in service.terminals)
            )
        finally:
            release_subscriber.set()
            await socket.close()
            if not handler_task.done():
                await asyncio.wait_for(handler_task, 1.5)


class SensorTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_cold_camera_delivers_latest_depth_to_moving_neural_walk(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from gateway.neural_gait.contract import HISTORY_SCHEMA
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE

        service, connection, socket, requests = self.neural_fixture()
        now = [service.clock()]
        service.clock = lambda: now[0]
        original_call = service.neural_gait.call
        async def call(path, payload=None):
            result = await original_call(path, payload)
            if path == "/status?history=0":
                result["environment"]["observation_schema"] = HISTORY_SCHEMA
            return result
        service.neural_gait.call = call
        camera = CameraFramePlugin(service, None)
        service.depth_demand = camera.depth_demand
        service.locomotion_measurement = camera.locomotion_measurement
        camera._depth_settings["robot"] = {"mode": "moge-open3d"}
        entered = [asyncio.Event(), asyncio.Event()]
        released = [threading.Event(), threading.Event()]
        processed, events = [], []
        loop = asyncio.get_running_loop()
        grid = dict(schema="ainekio-depth-grid-v1", rows=8, columns=8,
            frame="camera-optical", depthKind="optical-axis-z", units="estimated-metres",
            available=True, values=[.5]*64, valid=[True]*64, imageSize=[640,480],
            cameraMatrix=[[550,0,320],[0,550,240],[0,0,1]], cameraToBody=None)
        def process(robot, epoch, counter, received, jpeg, stamp, config, attitude=None):
            index = len(processed)
            processed.append(counter)
            loop.call_soon_threadsafe(entered[index].set)
            if not released[index].wait(3):
                raise AssertionError("Test did not release camera inference")
            return dict(available=True, robotId=robot, epoch=epoch, frameCounter=counter,
                frameId=f"depth-{counter}", receivedAtMonotonic=received,
                coordinateOrigin="body", depthSpatial=grid,
                velocity_body_m_s=None if index == 0 else [.02,0,0])
        depth = SimpleNamespace(process=process, close=Mock(), reset=Mock())
        camera._depth_motion = depth
        service.subscribe_events(events.append)
        async def frame(counter):
            await service._publish_frame(dict(frame_type=CAMERA_JPEG_FRAME_TYPE,
                robot_id="robot", epoch=7, counter=counter,
                received_at=now[0], payload=b"fixture-jpeg"))
        producer = None
        try:
            await frame(1)
            walk = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
            producer = connection.neural_walk.task
            await asyncio.wait_for(entered[0].wait(), 1)
            await self.neural_packet(connection, walk, 1)
            first, result = await asyncio.wait_for(requests.get(), 1)
            self.assertFalse(first["observation"]["vision"]["depth_available"])
            result.set_result({"model_id":"selected","action":[.1]*12})
            target = await asyncio.wait_for(socket.targets.get(), 1)
            self.assertFalse(released[0].is_set(), "Movement must not await cold camera inference")
            now[0] += 14.8
            # This fixture feeds _handle_control directly, below the socket
            # receive loop that timestamps the continuing body packets.
            connection.last_control_at = now[0]
            await frame(2)
            await frame(3)
            released[0].set()
            await asyncio.wait_for(entered[1].wait(), 1)
            stale = camera.locomotion_measurement("robot")
            self.assertFalse(stale["frameCurrent"])
            self.assertEqual(stale["frameCounter"], 1)
            self.assertAlmostEqual(now[0]-stale["receivedAtMonotonic"], 14.8)
            released[1].set()
            await asyncio.wait_for(camera._metric_queue.join(), 1)
            await self.neural_packet(connection, walk, 2, target["sample"])
            fresh, _ = await asyncio.wait_for(requests.get(), 1)
            vision = fresh["observation"]["vision"]
            self.assertTrue(vision["depth_available"])
            self.assertTrue(vision["available"])
            self.assertEqual(vision["depth_frame_id"], "depth-3")
            self.assertEqual(vision["velocity_body_m_s"], [.02,0,0])
            self.assertEqual(processed, [1,3], "Cold start retains the latest queued frame, not a backlog")
            published = [e["measurement"] for e in events
                if e.get("t") == "locomotion_measurement" and "depthSpatial" in e["measurement"]]
            self.assertEqual([m["frameCounter"] for m in published], [1,3])
        finally:
            for release in released:
                release.set()
            connection.cancel_pending()
            if producer is not None:
                await asyncio.gather(producer, return_exceptions=True)
            await camera.aclose()
        depth.close.assert_called_once()
        self.assertFalse(camera._metric_consumers)

    async def test_neural_depth_uses_camera_owner_without_waiting_and_releases_on_cancel(self):
        from gateway.neural_gait.contract import DEPTH_SCHEMA
        service, connection, socket, requests = self.neural_fixture()
        original_call = service.neural_gait.call
        async def call(path, payload=None):
            result = await original_call(path, payload)
            if path == "/status?history=0":
                result["environment"]["observation_schema"] = DEPTH_SCHEMA
            return result
        service.neural_gait.call = call
        demands = []
        async def demand(robot, consumer, enabled, **kwargs):
            demands.append((robot,consumer,enabled,kwargs))
            return {"enabled":enabled,"measurement":{"available":False}}
        service.depth_demand = demand
        grid = dict(schema="ainekio-depth-grid-v1",rows=8,columns=8,frame="camera-optical",
            depthKind="optical-axis-z",units="estimated-metres",available=True,values=[.5]*64,valid=[True]*64,
            imageSize=[640,480],cameraMatrix=[[550,0,320],[0,550,240],[0,0,1]],
            cameraToBody=None,metricAccuracyVerified=False)
        frame = dict(robotId="robot",epoch=7,frameId="depth-1",frameCurrent=True,
            receivedAtMonotonic=service.clock(), available=False,depthSpatial=grid)
        service.locomotion_measurement = lambda robot: frame
        walk = await service.queue_intent("walk",{"dir":"fwd","steps":0,"speed":50},robot_id="robot")
        await connection._handle_control({"t":"ack","seq":walk})
        await self.neural_packet(connection,walk,1)
        first, result = await asyncio.wait_for(requests.get(),1)
        self.assertEqual(first["observation"]["schema"],DEPTH_SCHEMA)
        self.assertTrue(first["observation"]["vision"]["depth_available"],
                        "Depth can be valid while odometry is unavailable")
        self.assertEqual(first["observation"]["vision"]["depth_frame_id"],"depth-1")
        self.assertEqual(demands[0][3],{"wait_for_measurement":False})
        producer=connection.neural_walk.task
        connection.cancel_pending()
        await asyncio.gather(producer,return_exceptions=True)
        self.assertEqual([row[2] for row in demands],[True,False])
        self.assertEqual(demands[0][1],demands[1][1])
        self.assertTrue(all(row[3]=={"wait_for_measurement":False} for row in demands))

    """Firmware-rate packets reach the existing gateway observation owner."""

    def neural_fixture(self, *, resist_cancel=False):
        from types import SimpleNamespace
        from protocol.control_v1 import BODY_COMMANDS_FEATURE, LOCOMOTION_FEATURE, WALK_NOMINAL_FEATURE, WALK_STEERING_FEATURE
        service = GatewayService(GatewayServiceConfig(tokens={"robot":"test"}))
        class Socket:
            closed = False
            def __init__(self):
                self.sent = []
                self.targets = asyncio.Queue()
                self.messages = asyncio.Queue()
            async def send(self, raw):
                value = json.loads(raw); self.sent.append(value)
                self.messages.put_nowait(value)
                if value["t"] == "walk_target":
                    self.targets.put_nowait(value)
            async def close(self, **kwargs):
                self.closed = True
        socket = Socket()
        connection = GatewayConnection(service, socket, "robot", 7, model="v2-12servo",
            features=(BODY_COMMANDS_FEATURE, LOCOMOTION_FEATURE, WALK_NOMINAL_FEATURE, WALK_STEERING_FEATURE),
            capabilities={"motion":True,"display":True,"commands":["walk","stand","stop"]})
        service._connections["robot"] = connection
        profile = {"source":"neural","forward_m_s":.015,"lateral_m_s":.01,"yaw_rad_s":.12}
        service.walking_sources["robot"] = profile
        requests = asyncio.Queue()
        async def call(path, payload=None):
            if path == "/status?history=0":
                return {"model_id":"selected", "kind":"microduck-mjlab", "environment":{
                    "reference_joint_deg":[0.]*12, "target_limits_deg":[[-90,90]]*12,
                    "foot_action_scale_mm":[30,20,30]}}
            future = asyncio.get_running_loop().create_future()
            requests.put_nowait((payload, future))
            if not resist_cancel:
                return await future
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                # A worker/backend may complete after the host cancels its wait.
                return await future
        service.neural_gait = SimpleNamespace(call=call)
        return service, connection, socket, requests

    async def neural_packet(self, connection, walk, scan, sample=0, quaternion=None):
        packet = self.packet(scan)
        if quaternion is not None:
            packet["data"]["orientation_wxyz"] = quaternion
        packet["data"]["motion"] = {"sequence":walk,"connection":4,"walk_source":"host",
            "nominal_sample":sample,"sampled_us":999000+20000*scan,"started_us":1000000,
            "command":"walk","activity":"moving","phase":"moving","expected_up":[0,0,1]}
        await connection._handle_control(packet)

    async def test_camera_attitude_history_is_bounded_by_camera_freshness_and_boot(self):
        service, connection, _, _ = self.neural_fixture()
        service.configure_camera_attitude_history("robot", .04)
        for scan in range(1,6):
            await connection._handle_control(self.packet(scan))
        stamps = [s['timestamp_us'] for s in connection.camera_attitudes]
        self.assertEqual(stamps,[1039000,1059000,1079000,1099000])
        result = service.camera_frame_attitude("robot",7,dict(boot_id=71,frame_completed_us=1069000))
        self.assertTrue(result['available'])
        self.assertEqual(result['bracket_us'],[1059000,1079000])
        self.assertFalse(service.camera_frame_attitude("robot",8,dict(boot_id=71,frame_completed_us=1069000))['available'])
        packet = self.packet(6); packet['data']['boot_id']=72
        await connection._handle_control(packet)
        self.assertEqual(len(connection.camera_attitudes),1)
        self.assertFalse(service.camera_frame_attitude("robot",7,dict(boot_id=71,frame_completed_us=1069000))['available'])
        service.configure_camera_attitude_history("robot",0.)
        self.assertFalse(connection.camera_attitudes)
        # Previously attached frame evidence is independent of later pruning.
        self.assertEqual(result['bracket_us'],[1059000,1079000])
        connection.cancel_pending()

    async def test_neural_orientation_reference_preserves_tilt_and_quaternion_continuity(self):
        import math
        from gateway.neural_gait.client import observation, walking_orientation_reference
        def quaternion(yaw, pitch=.2, roll=-.3):
            cy,sy,cp,sp,cr,sr = math.cos(yaw/2),math.sin(yaw/2),math.cos(pitch/2),math.sin(pitch/2),math.cos(roll/2),math.sin(roll/2)
            return [cr*cp*cy+sr*sp*sy, sr*cp*cy-cr*sp*sy, cr*sp*cy+sr*cp*sy, cr*cp*sy-sr*sp*cy]
        for sign in (1,-1):
            service, connection, _, _ = self.neural_fixture()
            packet = self.packet()
            packet["data"]["orientation_wxyz"] = [sign*x for x in quaternion(.7)]
            packet["data"]["angular_rate_rad_s"] = [.1,.2,.3]
            packet["data"]["acceleration_m_s2"] = [1,2,9]
            await connection._handle_control(packet)
            source = service.body_sensor_observation("robot")
            reference = walking_orientation_reference(source["imu"]["orientation_wxyz"])
            value = observation(source, {"target_limits_deg":[[-90,90]]*12}, [.015,0,0], orientation_reference=reference)
            for actual, expected in zip(value["orientation_wxyz"], quaternion(0)):
                self.assertAlmostEqual(actual, expected)
            self.assertEqual(value["angular_rate_rad_s"], [.1,.2,.3])
            self.assertEqual(value["acceleration_m_s2"], [1,2,9])
            source["imu"]["orientation_wxyz"] = [sign*x for x in quaternion(.7+3.6)]
            turned = observation(source, {"target_limits_deg":[[-90,90]]*12}, [.015,0,0], orientation_reference=reference)
            for actual, expected in zip(turned["orientation_wxyz"], quaternion(3.6)):
                self.assertAlmostEqual(actual, expected)
            self.assertLess(turned["orientation_wxyz"][0], 0, "Quaternion sign is fixed at admission, not flipped at 180 degrees")
            connection.cancel_pending()

    async def test_neural_orientation_reference_survives_steering_and_resets_for_new_walk(self):
        import math
        def quaternion(yaw):
            return [-math.cos(yaw/2),0,0,-math.sin(yaw/2)]
        service, connection, socket, requests = self.neural_fixture()
        diagnostics = []
        service.subscribe_diagnostics(diagnostics.append)
        walk = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
        await self.neural_packet(connection, walk, 1, quaternion=quaternion(.7))
        first, result = await asyncio.wait_for(requests.get(), 1)
        self.assertAlmostEqual(first["observation"]["orientation_wxyz"][0], 1)
        reference = connection.neural_walk.orientation_reference
        result.set_result({"model_id":"selected","action":[.1]*12})
        target = await asyncio.wait_for(socket.targets.get(), 1)
        await self.neural_packet(connection, walk, 2, target["sample"], quaternion(1.1))
        second, result = await asyncio.wait_for(requests.get(), 1)
        self.assertAlmostEqual(second["observation"]["orientation_wxyz"][3], math.sin(.2))
        await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":70,"forward":100,"turn":20,"update":walk}, robot_id="robot")
        result.set_result({"model_id":"selected","action":[.2]*12})
        changed, result = await asyncio.wait_for(requests.get(), 1)
        self.assertEqual(connection.neural_walk.orientation_reference, reference)
        self.assertAlmostEqual(changed["observation"]["orientation_wxyz"][3], math.sin(.2))
        replacement = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
        await self.neural_packet(connection, replacement, 3, quaternion=quaternion(1.1))
        fresh, _ = await asyncio.wait_for(requests.get(), 1)
        self.assertAlmostEqual(fresh["observation"]["orientation_wxyz"][0], 1)
        self.assertAlmostEqual(fresh["observation"]["orientation_wxyz"][3], 0)
        self.assertNotEqual(connection.neural_walk.orientation_reference, reference)
        row = next(row for row in diagnostics if row.get("event") == "neural_gait" and "action" in row)
        self.assertEqual((row["orientation_reference_yaw_rad"], row["orientation_reference_sign"]), reference)
        connection.cancel_pending()

    async def test_neural_walk_consumption_updates_and_finish_share_original_owner(self):
        service, connection, socket, requests = self.neural_fixture()
        diagnostics = []
        service.subscribe_diagnostics(diagnostics.append)
        walk = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
        self.assertEqual(socket.sent[0]["source"], "host")
        self.assertEqual(socket.sent[0]["twist"], [.0075,0,0])
        await connection._handle_control({"t":"ack","seq":walk})
        await self.neural_packet(connection, walk, 1)
        first, result = await asyncio.wait_for(requests.get(), 1)
        self.assertEqual(first["observation"]["previous_action"], [0.]*12)
        # Sensor receipt and unrelated display commands remain live while model waits.
        await self.neural_packet(connection, walk, 2)
        await service.queue_intent("face", {"expr":"neutral"}, robot_id="robot")
        result.set_result({"model_id":"selected","action":[.1]*12})
        target = await asyncio.wait_for(socket.targets.get(), 1)
        self.assertEqual(target["walk"], walk)
        self.assertEqual(target["feet_mm"], [3,2,3]*4)
        await connection._handle_control({"t":"ack","seq":target["seq"]})
        self.assertIn(walk, connection.pending)
        self.assertNotIn(target["seq"], connection.pending)
        pending, slow = await asyncio.wait_for(requests.get(), 1)
        self.assertEqual(pending["observation"]["previous_action"], [0.]*12)
        await self.neural_packet(connection, walk, 3, target["sample"])
        slow.set_result({"model_id":"selected","action":[.2]*12})
        overlapping = await asyncio.wait_for(socket.targets.get(), 1)
        self.assertEqual(overlapping["sample"], target["sample"]+1,
            "New consumption during inference does not discard a valid result")
        self.assertEqual(overlapping["feet_mm"], [6,4,6]*4)
        consumed, result = await asyncio.wait_for(requests.get(), 1)
        self.assertEqual(consumed["observation"]["previous_action"], [.1]*12)
        update = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":80,
            "forward":50,"turn":25,"update":walk}, robot_id="robot")
        self.assertEqual(socket.sent[-1]["twist"], [.006,0,.024])
        self.assertNotIn("reference_cd", socket.sent[-1])
        result.set_result({"model_id":"selected","action":[.2]*12})
        changed, result = await asyncio.wait_for(requests.get(), 1)
        self.assertEqual(changed["observation"]["command"], [.006,0,.024])
        result.set_result({"model_id":"selected","action":[.3]*12})
        target2 = await asyncio.wait_for(socket.targets.get(), 1)
        self.assertEqual(target2["walk"], walk)
        await self.neural_packet(connection, walk, 4, target2["sample"])
        _, unfinished = await asyncio.wait_for(requests.get(), 1)
        # Body Control's Finish uses the shared native one-cycle sentinel.
        # Source translation must produce a valid host Finish, not reject it.
        await service.queue_intent("walk", {"dir":"fwd","steps":1,"speed":0,"update":walk}, robot_id="robot")
        self.assertEqual(socket.sent[-1]["steps"], 0)
        self.assertEqual(socket.sent[-1]["source"], "host")
        self.assertEqual(socket.sent[-1]["twist"], [0., 0., 0.])
        await asyncio.sleep(0)
        self.assertIsNone(connection.neural_walk)
        self.assertTrue(unfinished.cancelled())
        self.assertTrue(socket.targets.empty())
        self.assertIn(walk, connection.pending, "Finish still awaits the original body's actual terminal")
        await service.queue_intent("walk", {"dir":"fwd","steps":1,"speed":0,"update":walk}, robot_id="robot")
        self.assertEqual(socket.sent[-1]["twist"], [0., 0., 0.])
        self.assertEqual(socket.sent[-1]["update"], walk)
        self.assertIn(walk, connection.pending, "Repeated Finish must retain the landing owner")
        await connection._handle_control({"t":"done","seq":walk})
        self.assertNotIn(walk, connection.pending)
        inference = [row for row in diagnostics if row.get("event") == "neural_gait" and "action" in row]
        self.assertEqual(len(inference), 3)
        self.assertEqual(inference[1]["consumed_sample"], 0,
            "The result retains consumption at observation time")
        self.assertEqual(inference[2]["consumed_sample"], target["sample"])
        self.assertEqual(inference[2]["source_profile"], service.walking_sources["robot"])
        connection.cancel_pending()

    async def test_neural_inference_cannot_restart_after_stop_replacement_or_reconnect(self):
        for transition in ("stop", "release", "replacement", "reconnect"):
            with self.subTest(transition=transition):
                service, connection, socket, requests = self.neural_fixture(resist_cancel=True)
                walk = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
                await self.neural_packet(connection, walk, 1)
                _, result = await asyncio.wait_for(requests.get(), 1)
                if transition in {"stop","release"}:
                    await service.estop(robot_id="robot", detach=transition=="release")
                elif transition == "replacement":
                    await service.queue_intent("stand", robot_id="robot")
                else:
                    await connection.close(1000, "reconnect", cancel_code="disconnect")
                    service._connections["robot"] = GatewayConnection(service, socket, "robot", 8)
                await asyncio.sleep(0)
                self.assertFalse(result.cancelled())
                result.set_result({"model_id":"selected","action":[.4]*12})
                await asyncio.sleep(0)
                self.assertIsNone(connection.neural_walk)
                self.assertFalse(any(row["t"] == "walk_target" for row in socket.sent))
                connection.cancel_pending()

    async def test_neural_producer_failures_finish_original_walk_and_keep_actual_terminal(self):
        for failure in ("inference", "model_changed", "checkpoint_changed", "target_nak", "unknown_consumption"):
            with self.subTest(failure=failure):
                service, connection, socket, requests = self.neural_fixture()
                diagnostics = []
                service.subscribe_diagnostics(diagnostics.append)
                walk = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
                await connection._handle_control({"t":"ack","seq":walk})
                await self.neural_packet(connection, walk, 1)
                _, result = await asyncio.wait_for(requests.get(), 1)
                producer = connection.neural_walk.task
                original = connection.pending[walk]
                if failure == "inference":
                    result.set_exception(ValueError("backend failure"))
                elif failure == "model_changed":
                    result.set_result({"model_id":"replacement","action":[.1]*12})
                elif failure == "checkpoint_changed":
                    result.set_result({"model_id":"selected","checkpoint_id":"newer","action":[.1]*12})
                elif failure == "unknown_consumption":
                    await self.neural_packet(connection, walk, 2, 99)
                else:
                    result.set_result({"model_id":"selected","action":[.1]*12})
                    target = await asyncio.wait_for(socket.targets.get(), 1)
                    await connection._handle_control({"t":"nak","seq":target["seq"],"code":"invalid"})
                # Finish dispatch is async, but no replacement inference or
                # invented device completion is allowed on failure.
                for _ in range(20):
                    if any("finish_sequence" in row for row in diagnostics):
                        break
                    await asyncio.sleep(0)
                finished = [row for row in diagnostics if "finish_sequence" in row]
                self.assertEqual(len(finished), 1)
                if failure in {"inference", "model_changed", "checkpoint_changed"}:
                    self.assertEqual(finished[0]["scan"], 1)
                    self.assertEqual(finished[0]["consumed_sample"], 0)
                    self.assertEqual(finished[0]["orientation_reference_yaw_rad"], 0.)
                finish = socket.sent[-1]
                self.assertEqual((finish["name"], finish["update"], finish["speed"]), ("walk", walk, 0))
                self.assertEqual(finish["twist"], [0.,0.,0.])
                self.assertIsNone(connection.neural_walk)
                self.assertIn(walk, connection.pending)
                self.assertFalse(original.future.done())
                self.assertTrue(original.producer_error)
                with self.assertRaisesRegex(GatewayError, "producer failed"):
                    await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50,"update":walk}, robot_id="robot")
                await connection._handle_control({"t":"ack","seq":finish["seq"]})
                self.assertFalse(original.future.done(), "Finish ACK is not original physical completion")
                await connection._handle_control({"t":"done","seq":walk})
                self.assertEqual(original.future.result()["t"], "done")
                self.assertEqual(original.future.result()["execution_error"], original.producer_error)
                await asyncio.gather(producer, return_exceptions=True)
                connection.cancel_pending()

    async def test_late_neural_target_rejection_does_not_finish_replacement_walk(self):
        service, connection, socket, requests = self.neural_fixture()
        walk = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot")
        await self.neural_packet(connection, walk, 1)
        _, result = await asyncio.wait_for(requests.get(), 1)
        result.set_result({"model_id":"selected","action":[.1]*12})
        target = await asyncio.wait_for(socket.targets.get(), 1)
        replacement = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":60}, robot_id="robot")
        await connection._handle_control({"t":"nak","seq":target["seq"],"code":"invalid"})
        await asyncio.sleep(0)
        self.assertEqual(connection.neural_walk.sequence, replacement)
        self.assertFalse(any(row.get("speed") == 0 for row in socket.sent))
        connection.cancel_pending()

    async def test_neural_failure_reaches_environment_goal_owner_after_body_finish(self):
        from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
        service, connection, socket, requests = self.neural_fixture()
        adapter = EnvironmentAdapter(service, EnvironmentAdapterConfig(token="fixture", receipt_path=":memory:", robot_id="robot"))
        self.addCleanup(adapter.receipts.close)
        task = asyncio.create_task(adapter.handle_action({"id":"cup", "type":"move", "direction":"forward",
            "locomotionGoal":{"kind":"visual","target":"coffee cup","completionCriteria":"at the cup"}}))
        start = await asyncio.wait_for(socket.messages.get(), 1)
        walk = start["seq"]
        self.assertEqual((start["name"], start["source"], start["steps"]), ("walk", "host", 0))
        await connection._handle_control({"t":"ack","seq":walk})
        await self.neural_packet(connection, walk, 1)
        _, result = await asyncio.wait_for(requests.get(), 1)
        result.set_exception(ValueError("inference unavailable"))
        finish = await asyncio.wait_for(socket.messages.get(), 1)
        self.assertEqual((finish["update"], finish["speed"]), (walk, 0))
        self.assertFalse(task.done())
        await connection._handle_control({"t":"ack","seq":finish["seq"]})
        await connection._handle_control({"t":"done","seq":walk})
        feedback = await asyncio.wait_for(task, 1)
        self.assertEqual(feedback["type"], "failed")
        self.assertEqual(feedback["message"], "inference unavailable")
        self.assertEqual(feedback["data"]["sequence"], walk)
        self.assertEqual(feedback["data"]["bodyTerminal"]["t"], "done")
        self.assertEqual(feedback["data"]["bodyTerminal"]["seq"], walk)
        connection.cancel_pending()

    async def test_neural_start_metadata_cannot_overtake_stop_and_native_remains_explicit(self):
        from types import SimpleNamespace
        service, connection, socket, requests = self.neural_fixture()
        original = service.neural_gait
        waiting, metadata = asyncio.Event(), asyncio.get_running_loop().create_future()
        async def delayed(path, payload=None):
            waiting.set()
            await metadata
            return await original.call(path, payload)
        service.neural_gait = SimpleNamespace(call=delayed)
        start = asyncio.create_task(service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50}, robot_id="robot"))
        await waiting.wait()
        await service.estop(robot_id="robot")
        metadata.set_result(None)
        with self.assertRaisesRegex(GatewayError, "replaced during"):
            await start
        self.assertEqual([row["t"] for row in socket.sent], ["stop"])
        native = await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50,"source":"native"}, robot_id="robot")
        self.assertEqual(socket.sent[-1]["source"], "native")
        self.assertIsNone(connection.neural_walk)
        with self.assertRaisesRegex(GatewayError, "cannot change"):
            await service.queue_intent("walk", {"dir":"fwd","steps":0,"speed":50,"source":"host",
                "twist":[.01,0,0],"update":native}, robot_id="robot")
        connection.cancel_pending()

    def packet(self, scan=1):
        clock = 1000000 + 20000 * scan
        return {"t": "event", "name": "imu", "data": {
            "boot_id": 71, "timestamp_us": clock - 1000, "age_us": 1000,
            "available": True, "fresh": True, "startup": False,
            "calibration_applied": False, "gyro_recovery": False,
            "acceleration_recovery": False, "accelerometer_ignored": False,
            "orientation_wxyz": [1, 0, 0, 0], "acceleration_m_s2": [0, 0, 9.80665],
            "angular_rate_rad_s": [0, 0, 0],
            "joint_feedback": {"map": 2, "device_us": clock, "scan": scan,
                "scan_us": 18000, "revision": 4, "enabled": True,
                "usable_mask": 4094, "commanded_mask": 4093, "stalled_joints": 4,
                "calibrated_mask": 4095, "unavailable_mask": 0, "clipped_mask": 1,
                "below_calibration_mask": 0, "above_calibration_mask": 1,
                "sampled_us": [clock - 16000 + 1000*j for j in range(12)],
                "filtered_model_deg": [None] + [float(scan + j) for j in range(1, 12)],
                "velocity_deg_s": [None] + [2.] * 11,
                "commanded_model_deg": [0., None] + [float(20+j) for j in range(2, 12)]}}}

    async def test_sensor_packets_project_current_scan_without_health_events_or_commands(self):
        from gateway.neural_gait.client import observation
        from protocol.control_v1 import validate_control_message
        from protocol.joints_v2 import JOINT_LABELS
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        connection = GatewayConnection(service, object(), "robot", 7, model="v2-12servo")
        service._connections["robot"] = connection
        events = []
        service.subscribe_events(events.append)
        health = {"sentinel": "independent slower health event"}
        connection.last_status = {"servo_feedback": health}
        connection.body_command_sequence = 123
        previous = None
        for scan in range(1, 51):
            packet = self.packet(scan)
            validate_control_message(packet)
            await connection._handle_control(packet)
            source = service.body_sensor_observation("robot")
            self.assertEqual(source["epoch"], 7)
            self.assertEqual(source["feedback"]["scan"], scan)
            self.assertEqual(source["joints"][JOINT_LABELS[1]]["filtered_model_deg"], scan+1)
            value = observation(source, {"target_limits_deg": [[-90, 90]]*12}, [.08, 0, 0])
            self.assertEqual(value["joint_sample_age_s"], [(16000-1000*j)/1e6 for j in range(12)])
            self.assertEqual(value["imu_sample_age_s"], .001)
            self.assertFalse(value["joint_usable"][0])
            self.assertEqual(value["joint_velocity_deg_s"][0], 0)
            self.assertIsNone(source["joints"][JOINT_LABELS[0]]["filtered_model_deg"])
            self.assertEqual(source["joints"][JOINT_LABELS[0]]["feedback_faults"], ["clipped", "above_calibration"])
            self.assertTrue(value["events"]["jam"])
            self.assertFalse(value["imu_quality"]["calibration_applied"])
            self.assertEqual(connection.last_status["servo_feedback"], health)
            if previous is not None:
                self.assertEqual(previous["feedback"]["scan"], scan-1)
            previous = source
        self.assertEqual(connection.body_command_sequence, 123)
        self.assertEqual([event["t"] for event in events], ["imu"]*50)
        self.assertEqual(source["feedback"]["health"]["clipped_mask"], 1)
        await connection._handle_control({"t": "status", "vbat": 0, "rssi": -40,
            "state": "idle", "uptime": 10, "heap": 10000, "sd": False,
            "cam_drops": 0, "spk_underruns": 0, "mic_drops": 0})
        self.assertEqual(service.body_sensor_observation("robot")["feedback"]["scan"], 50)
        self.assertEqual(connection.last_status["servo_feedback"], health)

    async def test_acquired_out_of_range_joint_readings_remain_visible(self):
        from protocol.control_v1 import validate_control_message
        from protocol.joints_v2 import JOINT_LABELS
        service=GatewayService(GatewayServiceConfig(tokens={"robot":"test"}))
        connection=GatewayConnection(service,object(),"robot",7,model="v2-12servo")
        service._connections["robot"]=connection
        packet=self.packet();feedback=packet["data"]["joint_feedback"]
        feedback["filtered_model_deg"][0]=-26.05
        feedback["velocity_deg_s"][0]=.02
        feedback["raw_adc"]=[400]*12
        feedback["signal_millivolts"]=[286]*12
        validate_control_message(packet)
        await connection._handle_control(packet)
        joint=service.body_sensor_observation("robot")["joints"][JOINT_LABELS[0]]
        self.assertEqual(joint["filtered_model_deg"],-26.05)
        self.assertEqual(joint["raw_adc"],400)
        self.assertEqual(joint["signal_millivolts"],286)
        self.assertFalse(joint["feedback_usable"])
        self.assertEqual(joint["feedback_faults"],["clipped","above_calibration"])

    async def test_old_firmware_and_reconnect_never_inherit_old_joint_observations(self):
        from protocol.control_v1 import validate_control_message
        service = GatewayService(GatewayServiceConfig(tokens={"robot": "test"}))
        first = GatewayConnection(service, object(), "robot", 3, model="v2-12servo")
        service._connections["robot"] = first
        await first._handle_control(self.packet())
        self.assertEqual(service.body_sensor_observation("robot")["epoch"], 3)
        second = GatewayConnection(service, object(), "robot", 4, model="v2-12servo")
        service._connections["robot"] = second
        with self.assertRaisesRegex(GatewayError, "not supplied joint feedback"):
            service.body_sensor_observation("robot")
        old = self.packet()
        del old["data"]["joint_feedback"]
        validate_control_message(old)
        await second._handle_control(old)
        with self.assertRaisesRegex(GatewayError, "not supplied joint feedback"):
            service.body_sensor_observation("robot")
        await second._handle_control(self.packet(2))
        self.assertEqual(service.body_sensor_observation("robot")["epoch"], 4)
        # An older-format packet replaces the paired observation; it must not
        # quietly combine its IMU with joint angles from an earlier packet.
        await second._handle_control(old)
        with self.assertRaisesRegex(GatewayError, "not supplied joint feedback"):
            service.body_sensor_observation("robot")

    def test_compact_schema_rejects_incoherent_columns_and_preserves_old_imu(self):
        from protocol.control_v1 import validate_control_message, ProtocolValidationError
        from copy import deepcopy
        from pathlib import Path
        from Slave.software.tests.protocol.test_contracts import assert_matches_schema, SchemaMismatch
        schema = json.loads((Path(__file__).resolve().parents[1] /
            "Slave/software/protocol/schemas/control-v1.schema.json").read_text())
        original = self.packet()
        assert_matches_schema(original, schema, schema)
        old = deepcopy(original)
        del old["data"]["joint_feedback"]
        assert_matches_schema(old, schema, schema)
        validate_control_message(old)
        for key, value in (("map", 1), ("sampled_us", [0]*11),
                           ("filtered_model_deg", ["not a number"]*12)):
            bad = deepcopy(original)
            bad["data"]["joint_feedback"][key] = value
            with self.assertRaises(SchemaMismatch):
                assert_matches_schema(bad, schema, schema)
        invalid = [("map", 1), ("sampled_us", [0]*11),
                   ("sampled_us", [original["data"]["joint_feedback"]["device_us"]+1]*12),
                   ("raw_adc", [4096]*12), ("velocity_deg_s", [None]*12),
                   ("commanded_model_deg", [None, None]+[0.]*10),
                   ("usable_mask", 4096), ("filtered_model_deg", [None, float("nan")]+[0.]*10)]
        for key, value in invalid:
            with self.subTest(key=key, value=value):
                packet = deepcopy(original)
                packet["data"]["joint_feedback"][key] = value
                with self.assertRaises(ProtocolValidationError):
                    validate_control_message(packet)

    async def test_normal_motion_commands_exit_latched_calibrate_mode_on_ack(self):
        service = GatewayService(GatewayServiceConfig(tokens={"p4": "test"}), clock=lambda: 100.0)
        sent: list[dict[str, object]] = []
        connection_ref: list[GatewayConnection] = []

        class AckingSocket:
            closed = False

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                sent.append(msg)
                asyncio.get_running_loop().call_soon(
                    lambda seq=msg["seq"]: asyncio.create_task(
                        connection_ref[0]._handle_control({"t": "ack", "seq": seq})
                    )
                )

        conn = GatewayConnection(service, AckingSocket(), "p4", 1, ("body_calibration_v2",))
        connection_ref.append(conn)
        service._connections["p4"] = conn

        # 1. Queueing Stand while latched in `calibrate` exits calibrate mode on ACK before sending Stand
        conn.mode = "calibrate"
        stand_seq = await service.queue_intent("stand", robot_id="p4")
        self.assertEqual(conn.mode, "normal")
        self.assertEqual([m["t"] for m in sent], ["mode", "intent"])
        self.assertEqual(sent[0]["name"], "normal")
        self.assertEqual(sent[1]["name"], "stand")
        self.assertEqual(stand_seq, sent[1]["seq"])

        # 2. Freestyle `request_motion` also exits `calibrate` mode before executing
        sent.clear()
        conn.mode = "calibrate"
        ran_in_mode: list[str] = []

        async def fake_freestyle(robot_id: str, name: str, *, execute: bool = True, **_kw):
            ran_in_mode.append(conn.mode)
            return {"job_id": "job-1"}

        service.freestyle_motion = fake_freestyle
        res = await service.request_motion("wave", robot_id="p4")
        self.assertEqual(res["jobId"], "job-1")
        self.assertEqual(conn.mode, "normal")
        self.assertEqual(ran_in_mode, ["normal"])
        self.assertEqual([m["t"] for m in sent], ["mode"])
        conn.cancel_pending()

    async def test_neural_walk_reverse_unsnags_after_1800ms_lag_and_respects_2500ms_cooldown(self):
        from protocol.control_v1 import (
            BODY_CAPABILITIES_FEATURE,
            BODY_COMMANDS_FEATURE,
            LOCOMOTION_FEATURE,
            WALK_CONTROLS_FEATURE,
            WALK_NOMINAL_FEATURE,
            WALK_STEERING_FEATURE,
        )

        t_now = [10.0]
        service = GatewayService(GatewayServiceConfig(tokens={"p4": "test"}), clock=lambda: t_now[0])
        sent: list[dict[str, object]] = []
        connection_ref: list[GatewayConnection] = []

        class AckingSocket:
            closed = False

            async def send(self, raw: str) -> None:
                msg = json.loads(raw)
                sent.append(msg)
                asyncio.get_running_loop().call_soon(
                    lambda seq=msg["seq"]: asyncio.create_task(
                        connection_ref[0]._handle_control({"t": "ack", "seq": seq})
                    )
                )

        conn = GatewayConnection(
            service,
            AckingSocket(),
            "p4",
            1,
            (
                BODY_CAPABILITIES_FEATURE,
                BODY_COMMANDS_FEATURE,
                LOCOMOTION_FEATURE,
                WALK_CONTROLS_FEATURE,
                WALK_STEERING_FEATURE,
                WALK_NOMINAL_FEATURE,
            ),
            model="v2-12servo",
            capabilities={
                "motion": True,
                "commands": ["stand", "walk", "backward", "left", "right"],
                "camera": False,
                "microphone": False,
                "speaker": False,
            },
        )
        connection_ref.append(conn)
        service._connections["p4"] = conn
        service.walking_sources["p4"] = {
            "source": "neural",
            "forward_m_s": 0.40,
            "lateral_m_s": 0.20,
            "yaw_rad_s": 1.00,
        }

        inferred_commands: list[tuple[float, list[float]]] = []

        async def fake_neural_call(path: str, payload=None):
            if path.startswith("/status"):
                return {
                    "model_id": "microduck-test",
                    "checkpoint_id": "ckpt-1",
                    "kind": "microduck-mjlab",
                    "environment": {
                        "observation_schema": "ainekio-neural-gait-v3",
                        "reference_joint_deg": [0.0, 0.94, -21.25] * 4,
                        "target_limits_deg": [[-90.0, 90.0]] * 12,
                        "foot_action_scale_mm": [30.0, 20.0, 25.0],
                    },
                }
            assert path == "/infer"
            inferred_commands.append((round(t_now[0], 3), list(payload["observation"]["command"])))
            return {"model_id": "microduck-test", "checkpoint_id": "ckpt-1", "action": [0.0] * 12}

        service.neural_gait.call = fake_neural_call

        def make_imu_packet(scan: int, *, jammed: bool, sample: int = 0) -> dict:
            pkt = self.packet(scan)
            fb = pkt["data"]["joint_feedback"]
            fb["usable_mask"] = 0xFFF
            fb["clipped_mask"] = 0
            fb["above_calibration_mask"] = 0
            fb["below_calibration_mask"] = 0
            fb["unavailable_mask"] = 0
            fb["filtered_model_deg"] = [0.0] * 12
            fb["commanded_model_deg"] = ([18.0] + [0.0] * 11) if jammed else [0.0] * 12
            fb["velocity_deg_s"] = ([2.0] + [0.0] * 11) if jammed else [25.0] * 12
            pkt["data"]["motion"] = {
                "sequence": walk_seq,
                "phase": "motion",
                "started_us": 1000,
                "sampled_us": 1000 + scan * 20_000,
                "walk_source": "host",
                "nominal_sample": sample,
            }
            pkt["data"]["timestamp_us"] = 1000 + scan * 20_000
            fb["device_us"] = pkt["data"]["timestamp_us"]
            fb["sampled_us"] = [fb["device_us"]] * 12
            return pkt

        walk_seq = await service.queue_intent("walk", {"dir": "fwd", "speed": 50, "steps": 0}, robot_id="p4")
        await asyncio.sleep(0)

        # Feed jammed samples from t=10.0 to t=11.6 (< 1.8 s): still forward [0.2, 0.0, 0.0]
        scan_id = 1
        for dt in (0.0, 0.6, 1.2, 1.6):
            t_now[0] = 10.0 + dt
            await conn._handle_control(make_imu_packet(scan_id, jammed=True, sample=conn.neural_walk.sample))
            scan_id += 1
            await asyncio.sleep(0.005)
        self.assertTrue(all(cmd == [0.2, 0.0, 0.0] for _, cmd in inferred_commands))

        # At t=11.8 (1.8 s sustained lag): switches to reverse unsnag [-0.45, 0.0, 0.0] for 1.8 s (until t=13.6)
        inferred_commands.clear()
        for dt in (1.8, 2.5, 3.5):
            t_now[0] = 10.0 + dt
            await conn._handle_control(make_imu_packet(scan_id, jammed=True, sample=conn.neural_walk.sample))
            scan_id += 1
            await asyncio.sleep(0.005)
        self.assertEqual([cmd for _, cmd in inferred_commands], [[-0.45, 0.0, 0.0]] * 3)

        # At t=13.7 (past 1.8 s backup, inside 2.5 s cooldown until t=16.1): resumes forward twist [0.2, 0.0, 0.0]
        # and does NOT re-trigger even after 2.0 s inside cooldown (t=15.7)
        inferred_commands.clear()
        for dt in (3.7, 4.7, 5.7):
            t_now[0] = 10.0 + dt
            await conn._handle_control(make_imu_packet(scan_id, jammed=True, sample=conn.neural_walk.sample))
            scan_id += 1
            await asyncio.sleep(0.005)
        self.assertEqual([cmd for _, cmd in inferred_commands], [[0.2, 0.0, 0.0]] * 3)

        conn.cancel_pending()

    async def test_released_servo_stall_forwards_body_event_and_fails_active_move_and_request_motion(self):
        from gateway.environment_adapter.server import EnvironmentAdapter, EnvironmentAdapterConfig
        from protocol.control_v1 import (
            BODY_CAPABILITIES_FEATURE,
            BODY_COMMANDS_FEATURE,
            LOCOMOTION_FEATURE,
            MOTION_TARGETS_FEATURE,
            WALK_CONTROLS_FEATURE,
        )
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            service = GatewayService(GatewayServiceConfig(tokens={"p4": "test"}), clock=lambda: 50.0)

            class AckingSocket:
                closed = False

                async def send(self, raw: str) -> None:
                    msg = json.loads(raw)
                    asyncio.get_running_loop().call_soon(
                        lambda seq=msg["seq"]: asyncio.create_task(
                            conn._handle_control({"t": "ack", "seq": seq})
                        )
                    )

            conn = GatewayConnection(
                service,
                AckingSocket(),
                "p4",
                1,
                (
                    BODY_CAPABILITIES_FEATURE,
                    BODY_COMMANDS_FEATURE,
                    LOCOMOTION_FEATURE,
                    WALK_CONTROLS_FEATURE,
                    MOTION_TARGETS_FEATURE,
                ),
                model="v2-12servo",
                capabilities={
                    "motion": True,
                    "commands": ["stand", "walk", "backward", "left", "right"],
                    "camera": False,
                    "microphone": False,
                    "speaker": False,
                },
            )
            service._connections["p4"] = conn
            adapter = EnvironmentAdapter(
                service,
                EnvironmentAdapterConfig(token="secret", receipt_path=f"{tmp}/receipts.db", robot_id="p4"),
                clock=service.clock,
            )
            forwarded_events: list[dict] = []
            orig_send_obs = adapter._send_observation

            async def spy_send_obs(**kwargs):
                if kwargs.get("body_event"):
                    forwarded_events.append(kwargs["body_event"])
                return await orig_send_obs(**kwargs)

            adapter._send_observation = spy_send_obs

            # 1. Active `move` action terminates with `failed` when P4 thermal fuse releases outputs
            move_task = asyncio.create_task(
                adapter.handle_action(
                    {
                        "id": "move-stall-1",
                        "type": "move",
                        "command": "walk",
                        "direction": "forward",
                        "speed": 60,
                        "continuous": True,
                        "locomotionGoal": {"kind": "distance", "direction": "forward", "metres": 1.0, "tolerance": 0.1},
                    }
                )
            )
            await asyncio.sleep(0.02)
            self.assertFalse(move_task.done())

            await conn._handle_control(
                {
                    "t": "event",
                    "name": "servo_stall",
                    "event_id": "1:5000000",
                    "clock_us": 5_000_000,
                    "seq": conn.body_command_sequence,
                    "joint_mask": 1 << 4,
                    "outputs_released": True,
                }
            )
            move_feedback = await asyncio.wait_for(move_task, timeout=1.0)
            self.assertEqual(move_feedback["type"], "failed")
            self.assertIn("servo_stall", move_feedback["message"])
            self.assertEqual(len(forwarded_events), 1)
            self.assertTrue(forwarded_events[0]["data"]["outputs_released"])
            self.assertTrue(forwarded_events[0]["data"]["motion_stopped"])
            self.assertEqual(forwarded_events[0]["data"]["stopped_commands"], ["walk"])

            # 2. Active `requestMotion` action also terminates with `failed` when outputs are released
            freestyle_wait = asyncio.get_running_loop().create_future()
            service.freestyle_motion = lambda robot_id, desc, **kw: asyncio.sleep(0, result={"job_id": "fs-job-1"})
            service.freestyle_result = lambda job_id: freestyle_wait
            cancelled_jobs: list[str] = []

            async def fake_cancel(job_id: str):
                cancelled_jobs.append(job_id)
                return {"id": job_id, "state": "superseded"}

            service.freestyle_cancel = fake_cancel

            motion_task = asyncio.create_task(
                adapter.handle_action(
                    {"id": "req-motion-1", "type": "requestMotion", "description": "stretch forward"}
                )
            )
            await asyncio.sleep(0.02)
            self.assertFalse(motion_task.done())

            await conn._handle_control(
                {
                    "t": "event",
                    "name": "servo_stall",
                    "event_id": "1:6000000",
                    "clock_us": 6_000_000,
                    "seq": 0,
                    "joint_mask": 1 << 10,
                    "outputs_released": True,
                }
            )
            motion_feedback = await asyncio.wait_for(motion_task, timeout=1.0)
            self.assertEqual(motion_feedback["type"], "failed")
            self.assertIn("servo_stall", motion_feedback["message"])
            self.assertEqual(cancelled_jobs, ["fs-job-1"])
            self.assertEqual(len(forwarded_events), 2)
            self.assertTrue(forwarded_events[1]["data"]["motion_stopped"])
            self.assertEqual(forwarded_events[1]["data"]["stopped_commands"], ["requestMotion"])
            conn.cancel_pending()

    def test_status_joint_contract_matches_connected_v2_and_v1_bodies(self) -> None:
        from protocol.joints_v1 import JOINT_LABELS as V1_LABELS
        from protocol.joints_v2 import JOINT_LABELS as V2_LABELS

        service = GatewayService(GatewayServiceConfig(tokens={}))

        # No body connected defaults to active V2 12-servo contract.
        idle_status = service.status()
        self.assertEqual(idle_status["joint_contract"]["version"], 2)
        self.assertEqual(
            [j["label"] for j in idle_status["joint_contract"]["joints"]],
            list(V2_LABELS),
        )

        # Connected V2 12-servo body emits 12-joint V2 contract at top-level and per-robot.
        v2_conn = GatewayConnection(service, object(), "ainekio-v2-sim", 1, model="v2-12servo", firmware="virtual-v2")
        service._connections["ainekio-v2-sim"] = v2_conn
        v2_status = service.status()
        self.assertEqual(v2_status["joint_contract"]["version"], 2)
        self.assertEqual(v2_status["joint_contract"]["units"], "signed_model_degrees")
        self.assertEqual(
            [j["label"] for j in v2_status["joint_contract"]["joints"]],
            list(V2_LABELS),
        )
        self.assertEqual(
            v2_status["robots"]["ainekio-v2-sim"]["joint_contract"],
            v2_status["joint_contract"],
        )

        # Connected V1 8-servo body emits 8-joint V1 contract when it is the active body.
        service._connections.clear()
        v1_conn = GatewayConnection(service, object(), "ainekio-v1-01", 1, model="v1-8servo")
        service._connections["ainekio-v1-01"] = v1_conn
        v1_status = service.status()
        self.assertEqual(v1_status["joint_contract"]["version"], 1)
        self.assertEqual(
            [j["label"] for j in v1_status["joint_contract"]["joints"]],
            list(V1_LABELS),
        )
        self.assertEqual(
            v1_status["robots"]["ainekio-v1-01"]["joint_contract"],
            v1_status["joint_contract"],
        )


if __name__ == "__main__":
    unittest.main()
