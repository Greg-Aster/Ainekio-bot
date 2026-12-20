from __future__ import annotations

import json
import asyncio
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
import base64
import struct
import unittest

from gateway.environment_adapter.server import (
    EnvironmentAdapter,
    EnvironmentAdapterConfig,
)
from gateway.environment_adapter.speech_transport import (
    SPEECH_AUDIO_MAGIC,
    SpeechAudioMessage,
    parse_speech_audio_message,
    play_computer_speech,
)


def speech_packet(*, session_id: str = "ainekio-01", duration_ms: int = 20) -> bytes:
    pcm = bytes(duration_ms * 32)
    metadata = json.dumps(
        {
            "type": "audio.speech",
            "version": 1,
            "sessionId": session_id,
            "actionId": "speech-action-1",
            "speechId": "speech-1",
            "format": "pcm_s16le",
            "sampleRateHz": 16000,
            "channels": 1,
            "frameBytes": 640,
            "durationMs": duration_ms,
            "pcmBytes": len(pcm),
        },
        separators=(",", ":"),
    ).encode()
    return SPEECH_AUDIO_MAGIC + struct.pack("<I", len(metadata)) + metadata + pcm


class FakeWebSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, value: str) -> None:
        self.sent.append(value)


class FakeGateway:
    def __init__(self) -> None:
        self.instance_id = "fixture-gateway"
        self.frames: list[bytes] = []
        self.external_speech = set()

    def set_external_speech(self, robot, owner, active, *, duration_ms=0):
        if active:
            self.external_speech.add((robot,owner))
        else:
            self.external_speech.discard((robot,owner))

    def subscribe_events(self, _callback: object) -> None:
        pass

    def subscribe_external_speech(self, callback):
        pass

    def subscribe_frames(self, _callback: object) -> None:
        pass

    def subscribe_transcripts(self, _callback: object) -> None:
        pass

    def status(self) -> dict[str, object]:
        return {
            "robots": {
                "ainekio-body": {
                    "connected": True,
                    "epoch": 3,
                    "status": {},
                }
            }
        }

    async def tts_speak(self, frames: object, **_kwargs: object) -> int:
        async with _kwargs["on_sequence"](7):
            pass
        self.frames = [frame async for frame in frames]  # type: ignore[union-attr]
        return 7

    async def wait_terminal(self, _sequence: int, **_kwargs: object) -> dict[str, object]:
        return {"t": "done", "seq": 7}


class EnvironmentSpeechTests(unittest.IsolatedAsyncioTestCase):
    async def test_external_playback_suppresses_without_robot_reply_and_releases_on_failure(self):
        gateway = FakeGateway()
        adapter = EnvironmentAdapter(gateway, EnvironmentAdapterConfig(receipt_path=':memory:',token='secret'))
        await adapter.speech_output_settings('computer', computer_device='bluez_output.test')
        speech = SpeechAudioMessage('ainekio-01','external-audio','utterance',20,bytes(640))
        adapter.receipts.receive({'id':speech.action_id,'type':'speechAudio'},adapter._feedback(speech.action_id,'accepted','accepted'))
        async def play(pcm, *, device):
            self.assertTrue(gateway.external_speech)
            self.assertEqual(device,'bluez_output.test')
            raise OSError('Bluetooth disconnected')
        gateway.wait_terminal = AsyncMock(side_effect=AssertionError('must not await robot'))
        with patch('gateway.environment_adapter.server.play_computer_speech',side_effect=play):
            await adapter._process_speech_audio(speech)
        self.assertFalse(gateway.external_speech)
        gateway.wait_terminal.assert_not_called()
        self.assertEqual(json.loads(adapter.receipts.action(speech.action_id)['result'])['type'],'rejected')

    def test_long_reply_keeps_every_audio_frame(self) -> None:
        # Exceeds the former duration, PCM and outer WebSocket cutoffs.
        parsed = parse_speech_audio_message(
            speech_packet(duration_ms=180_000),
            expected_session_id="ainekio-01",
        )
        self.assertEqual(parsed.duration_ms, 180_000)
        self.assertEqual(parsed.pcm, bytes(180_000 * 32))

    def test_binary_contract_is_session_authenticated(self) -> None:
        parsed = parse_speech_audio_message(
            speech_packet(),
            expected_session_id="ainekio-01",
        )
        self.assertEqual(parsed.action_id, "speech-action-1")
        self.assertEqual(len(parsed.pcm), 640)
        with self.assertRaises(ValueError):
            parse_speech_audio_message(
                speech_packet(session_id="wrong-session"),
                expected_session_id="ainekio-01",
            )

    async def test_duplicate_saved_image_does_not_block_the_speech_connection(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(),
            EnvironmentAdapterConfig(receipt_path=":memory:", token="adapter-secret"))
        adapter._websocket, adapter._bridge_ready = FakeWebSocket(), True
        visual = {"dataUrl": "data:image/jpeg;base64," + base64.b64encode(bytes(256 * 1024)).decode()}
        observation = adapter._observation(visual=visual)
        self.assertNotIn("visuals", observation)
        # Exercise an already-persisted receipt from before the correction.
        envelope = {"type": "environment.observation", "observation": {
            "id": "saved-camera", "visual": visual, "visuals": [visual],
        }}
        adapter.receipts.queue("saved-camera", None, envelope)
        await adapter._replay_pending_feedback(adapter._websocket)
        delivered = json.loads(adapter._websocket.sent[0])["observation"]
        self.assertEqual(delivered["visual"], visual)
        self.assertNotIn("visuals", delivered)
        self.assertEqual(envelope["observation"]["visuals"], [visual])

    async def test_adapter_reuses_gateway_speaker_and_reports_completion(self) -> None:
        gateway = FakeGateway()
        adapter = EnvironmentAdapter(  # type: ignore[arg-type]
            gateway,
            EnvironmentAdapterConfig(receipt_path=":memory:", token="adapter-secret"),
        )
        websocket = FakeWebSocket()
        adapter._websocket = websocket
        adapter._bridge_ready = True
        speech = SpeechAudioMessage(
            session_id="ainekio-01",
            action_id="speech-action-1",
            speech_id="speech-1",
            duration_ms=20,
            pcm=bytes(640),
        )
        adapter.receipts.receive({"id": speech.action_id, "type": "speechAudio", "sessionId": speech.session_id,
            "speechId": speech.speech_id, "durationMs": speech.duration_ms, "pcm": base64.b64encode(speech.pcm).decode("ascii")},
            adapter._feedback(speech.action_id, "accepted", "accepted"))
        await adapter._process_speech_audio(speech)
        self.assertEqual(gateway.frames, [bytes(640)])
        feedback = json.loads(websocket.sent[0])["feedback"]
        self.assertEqual(feedback["actionId"], "speech-action-1")
        self.assertEqual(feedback["type"], "completed")
        wire = json.loads(adapter.receipts.action(speech.action_id)["wire"])
        self.assertEqual(wire, {"robotId": "ainekio-body", "epoch": 3, "sequence": 7,
                                "gatewayInstance": "fixture-gateway", "kind": "speech"})

    async def test_cancel_before_receipt_survives_reconnect_and_blocks_late_speech(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(),
            EnvironmentAdapterConfig(receipt_path=":memory:", token="adapter-secret"))
        adapter._websocket, adapter._bridge_ready = FakeWebSocket(), True
        lease = {"bodyId": "ainekio-01", "executionId": "fixture-execution", "generation": 1}
        await adapter._cancel_action({"actionId": "lost-speech", "cancellationId": "cancel-lost", "bodyLease": lease})
        feedback = json.loads(adapter.receipts.action("lost-speech")["result"])
        self.assertEqual(feedback["type"], "cancelled")
        adapter._websocket = FakeWebSocket()
        await adapter._recover_action_receipts()
        await adapter._replay_pending_feedback(adapter._websocket)
        self.assertTrue(any(json.loads(value).get("feedback", {}).get("id") == feedback["id"]
                            for value in adapter._websocket.sent))
        from gateway.environment_adapter.action_receipts import ActionConflictError
        with self.assertRaises(ActionConflictError):
            adapter.receipts.receive({"id": "lost-speech", "type": "speechAudio"},
                adapter._feedback("lost-speech", "accepted", "accepted"))
        self.assertEqual(adapter.gateway.frames, [])

    async def test_computer_process_streams_pcm_and_is_reaped_on_cancellation(self) -> None:
        started, stopped = threading.Event(), threading.Event()
        process = Mock(returncode=None)
        captured = []
        def communicate(pcm):
            captured.append(pcm)
            started.set()
            stopped.wait()
            return None, b''
        def terminate():
            process.returncode = -15
            stopped.set()
        process.communicate.side_effect = communicate
        process.poll.side_effect = lambda: process.returncode
        process.terminate.side_effect = terminate
        with patch('gateway.environment_adapter.speech_transport.subprocess.Popen', return_value=process) as spawn:
            playback = asyncio.create_task(play_computer_speech(bytes(640)))
            await asyncio.to_thread(started.wait)
            playback.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await playback
        process.terminate.assert_called_once()
        self.assertEqual(captured, [bytes(640)])
        self.assertIn('--rate=16000', spawn.call_args.args[0])
        self.assertIn('--channels=1', spawn.call_args.args[0])

    async def test_computer_target_persists_without_metahuman_connection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = EnvironmentAdapterConfig(receipt_path=str(Path(directory) / 'receipts.sqlite'), token='adapter-secret')
            adapter = EnvironmentAdapter(FakeGateway(), config)
            self.assertEqual(await adapter.speech_output_settings(), {'playbackTarget': 'robot'})
            await adapter.speech_output_settings('computer')
            adapter.receipts.close()
            restored = EnvironmentAdapter(FakeGateway(), config)
            self.assertEqual(await restored.speech_output_settings(), {'playbackTarget': 'computer'})
            restored.receipts.close()

    async def test_computer_playback_uses_same_receipt_without_robot_audio(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(receipt_path=':memory:', token='adapter-secret'))
        await adapter.speech_output_settings('computer')
        adapter.gateway.status = lambda: {'robots': {}}
        self.assertTrue(adapter._observation()['state']['body']['speakerReady'])
        speech = SpeechAudioMessage('ainekio-01', 'host-speech', 'utterance', 20, bytes(640))
        adapter.receipts.receive({'id': speech.action_id, 'type': 'speechAudio'}, adapter._feedback(speech.action_id, 'accepted', 'accepted'))
        with patch('gateway.environment_adapter.server.play_computer_speech', new_callable=AsyncMock) as play:
            await adapter._process_speech_audio(speech)
        play.assert_awaited_once_with(speech.pcm)
        self.assertEqual(adapter.gateway.frames, [])
        row = adapter.receipts.action(speech.action_id)
        self.assertEqual(json.loads(row['result'])['type'], 'completed')
        self.assertEqual(json.loads(row['wire'])['kind'], 'computer-speech')

    async def test_computer_cancellation_waits_for_playback_owner(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(receipt_path=':memory:', token='adapter-secret'))
        await adapter.speech_output_settings('computer')
        speech = SpeechAudioMessage('ainekio-01', 'cancel-host', 'utterance', 20, bytes(640))
        adapter.receipts.receive({'id': speech.action_id, 'type': 'speechAudio'}, adapter._feedback(speech.action_id, 'accepted', 'accepted'))
        started = asyncio.Event()
        async def play(_pcm):
            started.set()
            await asyncio.Future()
        with patch('gateway.environment_adapter.server.play_computer_speech', side_effect=play):
            task = asyncio.create_task(adapter._process_speech_audio(speech))
            await started.wait()
            await adapter._cancel_action({'actionId': speech.action_id, 'cancellationId': 'cancel-host'})
            await task
        self.assertEqual(json.loads(adapter.receipts.action(speech.action_id)['result'])['type'], 'cancelled')
        self.assertEqual(adapter.gateway.frames, [])

    async def test_new_computer_speech_interrupts_previous_playback(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(receipt_path=':memory:', token='adapter-secret'))
        await adapter.speech_output_settings('computer')
        started = asyncio.Event()
        async def play(pcm):
            if pcm == b'old':
                started.set()
                await asyncio.Future()
        messages = [SpeechAudioMessage('ainekio-01', name, name, 20, name.encode()) for name in ['old', 'new']]
        for message in messages:
            adapter.receipts.receive({'id': message.action_id, 'type': 'speechAudio'},
                adapter._feedback(message.action_id, 'accepted', 'accepted'))
        with patch('gateway.environment_adapter.server.play_computer_speech', side_effect=play):
            old = asyncio.create_task(adapter._process_speech_audio(messages[0]))
            await started.wait()
            await asyncio.wait_for(adapter._process_speech_audio(messages[1]), 1)
            await old
        self.assertEqual(json.loads(adapter.receipts.action('old')['result'])['type'], 'cancelled')
        self.assertEqual(json.loads(adapter.receipts.action('new')['result'])['type'], 'completed')

    async def test_computer_failure_reports_error_and_recovery_never_replays(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(), EnvironmentAdapterConfig(receipt_path=':memory:', token='adapter-secret'))
        await adapter.speech_output_settings('computer')
        speech = SpeechAudioMessage('ainekio-01', 'failed-host', 'utterance', 20, bytes(640))
        adapter.receipts.receive({'id': speech.action_id, 'type': 'speechAudio'}, adapter._feedback(speech.action_id, 'accepted', 'accepted'))
        with patch('gateway.environment_adapter.server.play_computer_speech', side_effect=FileNotFoundError('paplay unavailable')):
            await adapter._process_speech_audio(speech)
        self.assertEqual(json.loads(adapter.receipts.action(speech.action_id)['result'])['type'], 'rejected')
        result = await adapter._resume_action_receipt(adapter.receipts.action(speech.action_id))
        self.assertEqual(result['type'], 'outcome_unknown')
        self.assertEqual(adapter.gateway.frames, [])

    async def test_saved_speech_recovers_its_result_without_replaying_audio(self) -> None:
        adapter = EnvironmentAdapter(FakeGateway(),
            EnvironmentAdapterConfig(receipt_path=":memory:", token="adapter-secret"))
        for restarted in (False, True):
            action_id = f"saved-speech-{restarted}"
            adapter.receipts.receive({"id": action_id, "type": "speechAudio"},
                adapter._feedback(action_id, "accepted", "accepted"))
            adapter.receipts.begin(action_id, {"robotId": "ainekio-body", "epoch": 3, "sequence": 7,
                "gatewayInstance": "previous-gateway" if restarted else "fixture-gateway", "kind": "speech"})
            feedback = await adapter._resume_action_receipt(adapter.receipts.action(action_id))
            self.assertEqual(feedback["type"], "outcome_unknown" if restarted else "completed")
            if restarted:
                self.assertTrue(feedback['data']['executionEnded'])
                self.assertTrue(feedback['data']['earlierEffectUnknown'])
                self.assertEqual(feedback['data']['sessionReplacement']['previous']['gatewayInstance'], 'previous-gateway')
            self.assertEqual(adapter.gateway.frames, [])

    async def test_speech_receipt_compacts_pcm_after_dispatch_preserving_conflict_detection(self) -> None:
        from gateway.environment_adapter.action_receipts import ActionConflictError, ActionReceipts

        with tempfile.TemporaryDirectory() as directory:
            db_path = str(Path(directory) / "receipts.sqlite")
            gateway = FakeGateway()
            adapter = EnvironmentAdapter(
                gateway,
                EnvironmentAdapterConfig(receipt_path=db_path, token="adapter-secret"),
            )
            adapter._websocket, adapter._bridge_ready = FakeWebSocket(), True
            pcm = b"\x01\x02" * 16000  # 32 KB raw (~43 KB base64)
            b64_pcm = base64.b64encode(pcm).decode("ascii")
            speech = SpeechAudioMessage("ainekio-01", "compact-speech-1", "utt-1", 1000, pcm)
            action_payload = {
                "id": speech.action_id,
                "type": "speechAudio",
                "sessionId": speech.session_id,
                "speechId": speech.speech_id,
                "durationMs": speech.duration_ms,
                "pcm": b64_pcm,
            }
            accepted = adapter._feedback(speech.action_id, "accepted", "accepted", command="speak")
            adapter.receipts.receive(action_payload, accepted)
            # Pre-dispatch row retains PCM so unstarted speech survives reconnect before admission ACK.
            received_payload = json.loads(adapter.receipts.action(speech.action_id)["payload"])
            self.assertIn("pcm", received_payload)

            await adapter._process_speech_audio(speech)
            terminal_row = adapter.receipts.action(speech.action_id)
            stored_raw = terminal_row["payload"]
            stored_payload = json.loads(stored_raw)
            self.assertNotIn("pcm", stored_payload)
            self.assertLess(len(stored_raw), 400)
            self.assertEqual(stored_payload["type"], "speechAudio")
            self.assertEqual(stored_payload["pcmBytes"], len(pcm))
            self.assertTrue(stored_payload["pcmSha256"])

            # Duplicate delivery with identical PCM returns terminal receipt; altered PCM conflicts.
            dup = adapter.receipts.receive(action_payload, accepted)
            self.assertEqual(dup["type"], "completed")
            with self.assertRaises(ActionConflictError):
                adapter.receipts.receive(
                    {**action_payload, "pcm": base64.b64encode(b"\x03\x04" * 16000).decode("ascii")},
                    accepted,
                )

            # Legacy terminal rows containing raw PCM are compacted automatically on open.
            adapter.receipts.db.execute(
                "INSERT INTO actions(id,payload,accepted,state,result,updated) VALUES (?,?,?,'terminal',?,1.0)",
                ("legacy-speech", json.dumps({**action_payload, "id": "legacy-speech"}), json.dumps(accepted), json.dumps(dup)),
            )
            adapter.receipts.close()
            reopened = ActionReceipts(db_path)
            try:
                migrated = json.loads(reopened.action("legacy-speech")["payload"])
                self.assertNotIn("pcm", migrated)
                self.assertEqual(migrated["pcmBytes"], len(pcm))
            finally:
                reopened.close()

    async def test_bridge_external_speech_toggles_p4_duplex_suppression_with_committed_schema(self) -> None:
        from gateway.server.service import GatewayConnection, GatewayService, GatewayServiceConfig
        from protocol.binary_helpers import MIC_PCM_FRAME_TYPE, encode_binary_frame

        now = [10.0]
        robot_id = "ainekio-p4-e6ebe5"
        session_id = "ainekio-gateway-01"
        service = GatewayService(
            GatewayServiceConfig(tokens={robot_id: "robot-secret"}, ping_interval_s=1.0),
            clock=lambda: now[0],
        )

        class P4Socket:
            closed = False

            def __init__(self) -> None:
                self.sent: list[dict[str, object]] = []

            async def send(self, raw: str) -> None:
                self.sent.append(json.loads(raw))

        p4_socket = P4Socket()
        connection = GatewayConnection(service, p4_socket, robot_id, 1, model="v2-12servo")
        service._connections[robot_id] = connection
        published_frames: list[dict[str, object]] = []
        service.subscribe_frames(published_frames.append)

        class BridgeStreamSocket:
            def __init__(self) -> None:
                self.closed = False
                self.sent: list[str] = []
                self.ready_received = asyncio.Event()
                self._inbox: asyncio.Queue[str | None] = asyncio.Queue()

            def push(self, payload: dict[str, object]) -> None:
                self._inbox.put_nowait(json.dumps(payload))

            def finish(self) -> None:
                self._inbox.put_nowait(None)

            async def recv(self) -> str:
                item = await self._inbox.get()
                assert item is not None
                return item

            def __aiter__(self):
                return self

            async def __anext__(self) -> str:
                item = await self._inbox.get()
                if item is None:
                    raise StopAsyncIteration
                return item

            async def send(self, raw: str) -> None:
                self.sent.append(raw)
                if '"bridge.ready"' in raw:
                    self.ready_received.set()

            async def close(self, code: int = 1000, reason: str = "") -> None:
                self.closed = True
                self._inbox.put_nowait(None)

        adapter = EnvironmentAdapter(
            service,
            EnvironmentAdapterConfig(
                receipt_path=":memory:",
                token="adapter-secret",
                session_id=session_id,
            ),
            clock=lambda: now[0],
        )
        self.addCleanup(adapter.receipts.close)

        bridge_ws = BridgeStreamSocket()
        bridge_ws.push({"type": "bridge.connect", "version": 1, "token": "adapter-secret"})
        handler_task = asyncio.create_task(adapter.handler(bridge_ws))
        try:
            await asyncio.wait_for(bridge_ws.ready_received.wait(), 1.0)

            # Mismatched sessionId or invalid version is ignored safely.
            bridge_ws.push({
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": "wrong-session",
                "robotId": robot_id,
                "active": True,
                "source": "browser-tts",
                "timestamp": "2026-12-20T20:10:00.000Z",
                "durationMs": 2450,
            })
            await asyncio.sleep(0.02)
            self.assertFalse(service.external_speech_active(robot_id))

            # Exact committed Session 3 payload activates P4 external_speech suppression.
            bridge_ws.push({
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": session_id,
                "robotId": robot_id,
                "active": True,
                "source": "browser-tts",
                "timestamp": "2026-12-20T20:10:00.000Z",
                "durationMs": 2450,
            })
            for _ in range(20):
                if service.external_speech_active(robot_id):
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(service.external_speech_active(robot_id))
            self.assertEqual(service.external_speech_remaining_ms(robot_id), 4450)
            if connection._external_speech_notification is not None:
                await connection._external_speech_notification
            self.assertEqual(
                p4_socket.sent[-1],
                {"t": "pong", "external_speech": True, "external_speech_ms": 4450},
            )

            # P4 mic frames are dropped while browser-tts is active.
            await connection._handle_binary(encode_binary_frame(MIC_PCM_FRAME_TYPE, 1, bytes(640)))
            self.assertEqual(published_frames, [])

            # Sending active=False releases P4 mic immediately.
            bridge_ws.push({
                "type": "environment.external_speech",
                "version": 1,
                "sessionId": session_id,
                "robotId": robot_id,
                "active": False,
                "source": "browser-tts",
                "timestamp": "2026-12-20T20:10:02.450Z",
                "durationMs": 2450,
            })
            for _ in range(20):
                if not service.external_speech_active(robot_id):
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(service.external_speech_active(robot_id))
            if connection._external_speech_notification is not None:
                await connection._external_speech_notification
            self.assertEqual(p4_socket.sent[-1], {"t": "pong", "external_speech": False})

            await connection._handle_binary(encode_binary_frame(MIC_PCM_FRAME_TYPE, 2, bytes(640)))
            self.assertEqual(len(published_frames), 1)
        finally:
            bridge_ws.finish()
            await asyncio.wait_for(handler_task, 1.0)

    async def test_bridge_external_speech_overlaps_cleanly_with_local_computer_speech(self) -> None:
        from gateway.server.service import GatewayConnection, GatewayService, GatewayServiceConfig

        robot_id = "ainekio-p4-e6ebe5"
        service = GatewayService(GatewayServiceConfig(tokens={robot_id: "robot-secret"}))

        class P4Socket:
            closed = False

            async def send(self, _raw: str) -> None:
                pass

        service._connections[robot_id] = GatewayConnection(service, P4Socket(), robot_id, 1, model="v2-12servo")
        adapter = EnvironmentAdapter(
            service,
            EnvironmentAdapterConfig(receipt_path=":memory:", token="adapter-secret", session_id="ainekio-01"),
        )
        self.addCleanup(adapter.receipts.close)
        await adapter.speech_output_settings("computer")
        ws = FakeWebSocket()
        adapter._websocket = ws
        adapter._bridge_ready = True

        play_started = asyncio.Event()
        release_play = asyncio.Event()

        async def fake_play(_pcm: bytes) -> None:
            play_started.set()
            await release_play.wait()

        speech = SpeechAudioMessage("ainekio-01", "overlap-host", "utt-overlap", 20, bytes(640))
        adapter.receipts.receive(
            {"id": speech.action_id, "type": "speechAudio"},
            adapter._feedback(speech.action_id, "accepted", "accepted"),
        )

        with patch("gateway.environment_adapter.server.play_computer_speech", side_effect=fake_play):
            host_task = asyncio.create_task(adapter._process_speech_audio(speech))
            await asyncio.wait_for(play_started.wait(), 1.0)
            self.assertTrue(service.external_speech_active(robot_id))

            # Browser TTS starts concurrently, then stops while host playback is still active.
            adapter._handle_external_speech(
                {
                    "type": "environment.external_speech",
                    "version": 1,
                    "sessionId": "ainekio-01",
                    "robotId": robot_id,
                    "active": True,
                    "source": "browser-tts",
                },
                ws,
            )
            self.assertTrue(service.external_speech_active(robot_id))
            adapter._handle_external_speech(
                {
                    "type": "environment.external_speech",
                    "version": 1,
                    "sessionId": "ainekio-01",
                    "robotId": robot_id,
                    "active": False,
                    "source": "browser-tts",
                },
                ws,
            )
            # Host playback still owns suppression.
            self.assertTrue(service.external_speech_active(robot_id))

            # Browser TTS starts again; host playback finishes first.
            adapter._handle_external_speech(
                {
                    "type": "environment.external_speech",
                    "version": 1,
                    "sessionId": "ainekio-01",
                    "robotId": robot_id,
                    "active": True,
                    "source": "browser-tts",
                },
                ws,
            )
            release_play.set()
            await asyncio.wait_for(host_task, 1.0)
            # Browser TTS still owns suppression until its own active=False arrives.
            self.assertTrue(service.external_speech_active(robot_id))

            adapter._handle_external_speech(
                {
                    "type": "environment.external_speech",
                    "version": 1,
                    "sessionId": "ainekio-01",
                    "robotId": robot_id,
                    "active": False,
                    "source": "browser-tts",
                },
                ws,
            )
            self.assertFalse(service.external_speech_active(robot_id))

    async def test_bridge_external_speech_releases_on_disconnect_replacement_switch_expiry_and_aclose(self) -> None:
        from gateway.server.service import GatewayConnection, GatewayService, GatewayServiceConfig

        robot_a = "ainekio-p4-a"
        robot_b = "ainekio-p4-b"
        service = GatewayService(GatewayServiceConfig(tokens={robot_a: "sec-a", robot_b: "sec-b"}))

        class P4Socket:
            closed = False

            async def send(self, _raw: str) -> None:
                pass

        service._connections[robot_a] = GatewayConnection(service, P4Socket(), robot_a, 1, model="v2-12servo")
        service._connections[robot_b] = GatewayConnection(service, P4Socket(), robot_b, 1, model="v2-12servo")

        class BridgeStreamSocket:
            def __init__(self) -> None:
                self.closed = False
                self.sent: list[str] = []
                self.ready_received = asyncio.Event()
                self._inbox: asyncio.Queue[str | None] = asyncio.Queue()

            def push(self, payload: dict[str, object]) -> None:
                self._inbox.put_nowait(json.dumps(payload))

            def finish(self) -> None:
                self._inbox.put_nowait(None)

            async def recv(self) -> str:
                item = await self._inbox.get()
                assert item is not None
                return item

            def __aiter__(self):
                return self

            async def __anext__(self) -> str:
                item = await self._inbox.get()
                if item is None:
                    raise StopAsyncIteration
                return item

            async def send(self, raw: str) -> None:
                self.sent.append(raw)
                if '"bridge.ready"' in raw:
                    self.ready_received.set()

            async def close(self, code: int = 1000, reason: str = "") -> None:
                self.closed = True
                self._inbox.put_nowait(None)

        adapter = EnvironmentAdapter(
            service,
            EnvironmentAdapterConfig(
                receipt_path=":memory:",
                token="adapter-secret",
                session_id="ainekio-01",
            ),
            external_speech_max_lease_s=0.05,
        )

        # 1) Abrupt bridge WS disconnect releases active external_speech lease.
        ws1 = BridgeStreamSocket()
        ws1.push({"type": "bridge.connect", "version": 1, "token": "adapter-secret"})
        task1 = asyncio.create_task(adapter.handler(ws1))
        await asyncio.wait_for(ws1.ready_received.wait(), 1.0)
        ws1.push({
            "type": "environment.external_speech",
            "version": 1,
            "sessionId": "ainekio-01",
            "active": True,
            "source": "browser-tts",
        })
        for _ in range(20):
            if service.external_speech_active(robot_a):
                break
            await asyncio.sleep(0.005)
        self.assertTrue(service.external_speech_active(robot_a))
        ws1.finish()
        await asyncio.wait_for(task1, 1.0)
        self.assertFalse(service.external_speech_active(robot_a))
        self.assertEqual(adapter._bridge_external_speech, {})

        # 2) Socket replacement by a new bridge.connect releases the previous socket's lease.
        adapter._external_speech_max_lease_s = 10.0
        ws2 = BridgeStreamSocket()
        ws2.push({"type": "bridge.connect", "version": 1, "token": "adapter-secret"})
        task2 = asyncio.create_task(adapter.handler(ws2))
        await asyncio.wait_for(ws2.ready_received.wait(), 1.0)
        ws2.push({
            "type": "environment.external_speech",
            "version": 1,
            "sessionId": "ainekio-01",
            "active": True,
            "source": "browser-tts",
        })
        for _ in range(20):
            if service.external_speech_active(robot_a):
                break
            await asyncio.sleep(0.005)
        self.assertTrue(service.external_speech_active(robot_a))

        ws3 = BridgeStreamSocket()
        ws3.push({"type": "bridge.connect", "version": 1, "token": "adapter-secret"})
        task3 = asyncio.create_task(adapter.handler(ws3))
        await asyncio.wait_for(ws3.ready_received.wait(), 1.0)
        await asyncio.wait_for(task2, 1.0)
        self.assertFalse(service.external_speech_active(robot_a))

        # 3) Robot switch (select_robot) releases the old robot's active lease.
        await adapter.select_robot(robot_a)
        ws3.push({
            "type": "environment.external_speech",
            "version": 1,
            "sessionId": "ainekio-01",
            "active": True,
            "source": "browser-tts",
        })
        for _ in range(20):
            if service.external_speech_active(robot_a):
                break
            await asyncio.sleep(0.005)
        self.assertTrue(service.external_speech_active(robot_a))
        await adapter.select_robot(robot_b)
        self.assertFalse(service.external_speech_active(robot_a))
        self.assertFalse(service.external_speech_active(robot_b))

        # 4) Crashed browser tab expires cleanly on protocol safety TTL while WS stays open.
        adapter._external_speech_max_lease_s = 0.04
        ws3.push({
            "type": "environment.external_speech",
            "version": 1,
            "sessionId": "ainekio-01",
            "active": True,
            "source": "browser-tts",
            "durationMs": 2450,
        })
        for _ in range(20):
            if service.external_speech_active(robot_b):
                break
            await asyncio.sleep(0.005)
        self.assertTrue(service.external_speech_active(robot_b))
        await asyncio.sleep(0.08)
        self.assertFalse(service.external_speech_active(robot_b))

        # 5) aclose() releases any remaining active lease immediately.
        adapter._external_speech_max_lease_s = 10.0
        ws3.push({
            "type": "environment.external_speech",
            "version": 1,
            "sessionId": "ainekio-01",
            "active": True,
            "source": "browser-tts",
        })
        for _ in range(20):
            if service.external_speech_active(robot_b):
                break
            await asyncio.sleep(0.005)
        self.assertTrue(service.external_speech_active(robot_b))
        await adapter.aclose()
        self.assertFalse(service.external_speech_active(robot_b))
        ws3.finish()
        await asyncio.wait_for(task3, 1.0)


if __name__ == "__main__":
    unittest.main()
