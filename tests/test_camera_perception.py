from __future__ import annotations

import asyncio
import json
import threading
import unittest

from gateway.plugins import CameraAnalysis, CameraFramePlugin
from gateway.environment_adapter import EnvironmentAdapter, EnvironmentAdapterConfig
from gateway.server.service import GatewayConnection, GatewayService, GatewayServiceConfig
from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE, MAX_JPEG_BYTES, MIC_PCM_FRAME_TYPE


class Socket:
    closed = False


class CameraPerceptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cached_image_keeps_dated_recognition_after_live_expiry(self):
        import base64
        from datetime import datetime, timedelta, timezone
        from gateway.perception import RecognitionResult, RecognizedObject

        class BridgeSocket:
            closed = False

            def __init__(self):
                self.sent = []

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        identity = {"state": "face_match", "personId": "fixture-person", "name": "Fixture Person",
                    "trackId": "fixture-track", "faceAgeMs": 0, "similarity": .8}

        async def recognize(jpeg):
            calls.append(jpeg)
            if jpeg == b"new-frame":
                started.set()
                await release.wait()
            return RecognitionResult("fixture", "fixture", "one face match",
                (RecognizedObject("person", .9, (.1, .1, .5, .8), identity),), ())

        camera = self.plugin(recognize)
        adapter = EnvironmentAdapter(self.gateway, EnvironmentAdapterConfig(token="fixture", receipt_path=":memory:"),
            utcnow=lambda: datetime(2026, 10, 26, tzinfo=timezone.utc) + timedelta(seconds=self.now - 10))
        self.addCleanup(adapter.receipts.close)
        socket = BridgeSocket()
        adapter._websocket = socket
        adapter.camera_analysis = camera.latest_analysis
        await self.frame(9, payload=b"analyzed-frame")
        await camera._queue.join()
        self.now += 1.4
        self.assertIsNone(camera.recognition_status()["observation"], "Live status must still report expiry")

        async def read(request_id):
            await adapter._read_camera_visual({"version": 1, "requestId": request_id,
                "sessionId": adapter.config.session_id})
            return socket.sent[-1]["visual"]

        try:
            for request_id in ("first", "repeat"):
                visual = await read(request_id)
                self.assertEqual(visual["metadata"]["recognition"]["objects"][0]["identity"], identity)
                self.assertEqual(visual["metadata"]["recognition"]["frameCounter"], 9)
                self.assertEqual(visual["metadata"]["recognition"]["observedAt"], visual["timestamp"])
                self.assertEqual(visual["timestamp"], "2026-10-26T00:00:00+00:00")
                self.assertEqual(base64.b64decode(visual["dataUrl"].split(",")[1]), b"analyzed-frame")

            await self.frame(10, payload=b"new-frame")
            await started.wait()
            visual = await read("during-next-inference")
            self.assertEqual(visual["metadata"]["counter"], 9, "An unfinished frame cannot replace the analyzed pair")
            self.assertFalse(release.is_set(), "Cached reads do not wait for another inference")
            release.set()
            await camera._queue.join()
            visual = await read("next-pair")
            self.assertEqual(visual["metadata"]["counter"], 10)
            self.assertEqual(visual["metadata"]["recognition"]["frameCounter"], 10)
            self.assertEqual(base64.b64decode(visual["dataUrl"].split(",")[1]), b"new-frame")
            self.assertEqual(calls, [b"analyzed-frame", b"new-frame"])
            camera.set_enabled(False)
            self.assertNotIn("recognition", (await read("disabled"))["metadata"])
            self.gateway._connections["robot"].epoch = 2
            self.assertIsNone(await read("reconnected"), "Previous-session pixels must not cross reconnects")
        finally:
            release.set()

    async def test_requested_frame_keeps_its_recognition_while_preview_advances(self):
        from gateway.perception import RecognitionResult
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def consume(jpeg):
            calls.append(jpeg)
            if jpeg == b"1":
                started.set()
                await release.wait()
            return RecognitionResult("fixture", "fixture", jpeg.decode(), (), ())
        plugin = self.plugin(consume)
        await self.frame(1)
        await started.wait()
        frame = {"robot_id": "robot", "epoch": 1, "counter": 2,
            "frame_type": CAMERA_JPEG_FRAME_TYPE, "payload": b"2", "received_at": self.now}
        result = plugin.capture(frame)
        await self.gateway._publish_frame(frame)
        await self.frame(3)
        await self.frame(4)
        self.assertFalse(result.done())
        release.set()
        analysis = await asyncio.wait_for(result, 1)
        await plugin._queue.join()
        self.assertEqual(calls, [b"1", b"2", b"4"])
        self.assertEqual((analysis.counter, analysis.jpeg, analysis.result.summary), (2, b"2", "2"))
        self.assertEqual(plugin.current_analysis().counter, 4)

    async def test_capture_joins_the_same_inference_even_after_frame_admission(self):
        from gateway.perception import RecognitionResult
        started, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def consume(jpeg):
            calls.append(jpeg)
            started.set()
            await release.wait()
            return RecognitionResult("fixture", "fixture", "one frame", (), ())
        plugin = self.plugin(consume)
        frame = {"robot_id": "robot", "epoch": 1, "counter": 5,
            "frame_type": CAMERA_JPEG_FRAME_TYPE, "payload": b"5", "received_at": self.now}
        await self.gateway._publish_frame(frame)
        await started.wait()
        result = plugin.capture(frame)
        release.set()
        self.assertEqual((await result).counter, 5)
        self.assertEqual(calls, [b"5"])

    async def test_complete_recognition_failure_reaches_requested_image_and_bridge(self):
        message = "failed model diagnostic "*40 + "original failure detail at the end"

        def broken(jpeg):
            raise ValueError(message)

        class BridgeSocket:
            closed = False

            def __init__(self):
                self.sent = []

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        adapter = EnvironmentAdapter(self.gateway,
            EnvironmentAdapterConfig(token="fixture", receipt_path=":memory:"))
        self.addCleanup(adapter.receipts.close)
        socket = BridgeSocket()
        adapter._websocket, adapter._bridge_ready = socket, True

        async def observe(analysis):
            await adapter.publish_camera_analysis(analysis, max_frame_age_s=1)

        plugin = self.plugin(broken, observe=observe)
        frame = {"robot_id":"robot", "epoch":1, "counter":6,
            "frame_type":CAMERA_JPEG_FRAME_TYPE, "payload":b"6", "received_at":self.now}
        with self.assertLogs("gateway.plugins", level="WARNING"):
            analysis = await plugin.capture(frame)
            await plugin._queue.join()
        self.assertEqual(analysis.jpeg, b"6")
        self.assertEqual(analysis.error, "ValueError: " + message)
        observations = [item["observation"] for item in socket.sent
            if item["type"] == "environment.observation"]
        self.assertEqual(len(observations), 1)
        failure = observations[0]["metadata"]["recognitionFailure"]
        self.assertEqual(failure["reason"], analysis.error)
        self.assertEqual((failure["robotId"], failure["epoch"], failure["frameCounter"]), ("robot",1,6))
        self.assertIsNone(plugin.current_analysis(), "A failure must not become a recognized scene")

    async def test_capture_reports_failure_and_owner_close_without_losing_the_image(self):
        def broken(jpeg):
            raise ValueError("fixture recognition failure")
        plugin = self.plugin(broken)
        frame = {"robot_id": "robot", "epoch": 1, "counter": 6,
            "frame_type": CAMERA_JPEG_FRAME_TYPE, "payload": b"6", "received_at": self.now}
        analysis = await plugin.capture(frame)
        self.assertEqual(analysis.jpeg, b"6")
        self.assertIn("fixture recognition failure", analysis.error)
        plugin.set_enabled(False)
        self.assertIsNone(plugin.capture({**frame, "counter": 7}))
        plugin.set_enabled(True)
        result = plugin.capture({k: v for k, v in {**frame, "counter": 8}.items() if not k.startswith("_")})
        await plugin.aclose()
        self.assertIn("closed", (await result).error)
        self.assertEqual(plugin._inflight, {})

    async def test_capture_finishes_with_its_dated_evidence_or_explicit_source_change(self):
        from gateway.perception import RecognitionResult
        for disconnected in (False, True):
            started, release = asyncio.Event(), asyncio.Event()
            async def consume(jpeg):
                started.set()
                await release.wait()
                return RecognitionResult("fixture", "fixture", "a person", (), ())
            plugin = self.plugin(consume)
            frame = {"robot_id": "robot", "epoch": self.gateway._connections["robot"].epoch, "counter": 9,
                "frame_type": CAMERA_JPEG_FRAME_TYPE, "payload": b"9", "received_at": self.now}
            pending = plugin.capture(frame)
            await started.wait()
            self.now += 2
            if disconnected:
                self.gateway._connections["robot"].epoch += 1
            release.set()
            result = await asyncio.wait_for(pending, 1)
            self.assertEqual(result.received_at, frame["received_at"])
            self.assertEqual(result.jpeg, b"9")
            if disconnected:
                self.assertIn("source changed", result.error)
            else:
                self.assertEqual(result.result.summary, "a person")
                self.assertIsNone(result.error)
                self.assertIsNone(plugin.current_analysis(), "An analyzed still does not renew live freshness")
                self.assertIs(plugin.latest_analysis(), result, "The dated still retains its own recognition")
                self.assertEqual(plugin.fresh_results, 0)
            self.assertEqual(plugin._inflight, {})

    async def test_prompt_configuration_shares_inference_executor_and_replaces_accepted_generation(self):
        from gateway.perception import RecognitionResult
        started, release = threading.Event(), threading.Event()
        calls, commits = [], []
        class Backend:
            query = None
            def __call__(self, jpeg):
                calls.append(("frame", jpeg, threading.get_ident()))
                if jpeg == b"1":
                    started.set(); release.wait(2)
                return RecognitionResult("fixture", "fixture", "", (), (), self.query)
            def configure_vision(self, request):
                calls.append(("configure", request, threading.get_ident()))
                self.query = request["requestId"]
                return {"queryId": self.query}
            def finalize_frame(self, result, source, counter, received_at):
                commits.append(counter)
                return result
        plugin = self.plugin(Backend())
        await self.frame(1)
        await asyncio.to_thread(started.wait, 1)
        configuration = asyncio.create_task(plugin.configure_vision({"operation": "search", "requestId": "keys"}))
        await asyncio.sleep(0)
        release.set()
        self.assertEqual(await configuration, {"queryId": "keys"})
        await plugin._queue.join()
        self.assertEqual(commits, [], "inference begun before a target change cannot commit afterward")
        await self.frame(2)
        await plugin._queue.join()
        self.assertEqual(plugin.recognition_status()["observation"]["queryId"], "keys")
        self.assertEqual(commits, [2])
        self.assertEqual(len({call[2] for call in calls}), 1, "configuration must not create a second model worker")

    async def test_identity_commits_only_fresh_current_generation_on_existing_camera_worker(self):
        started, release = threading.Event(), threading.Event()
        commits = []
        class Backend:
            def __call__(self, jpeg):
                started.set()
                release.wait(2)
                return jpeg

            def finalize_frame(self, result, source, counter, received_at):
                commits.append((result, source, counter, received_at))
                from gateway.perception import RecognitionResult
                return RecognitionResult("fixture", "fixture", "", (), ())

        plugin = self.plugin(Backend())
        await self.frame(1)
        await asyncio.to_thread(started.wait, 1)
        plugin.set_enabled(False)
        plugin.set_enabled(True)
        release.set()
        await asyncio.wait_for(plugin._queue.join(), 2)
        self.assertEqual(commits, [], "discarded native inference must not update identity tracks")
        await self.frame(2)
        await asyncio.wait_for(plugin._queue.join(), 2)
        self.assertEqual(commits[0][1:], (("robot", 1, 2), 2, 10.0))
        self.assertEqual(plugin.recognition_status()["observation"]["frameCounter"], 2)
        self.now += 2
        self.assertIsNone(plugin.recognition_status()["observation"], "stale names must disappear from the UI")

    async def test_generic_recognition_retains_exact_image_and_complete_source_without_face_backend(self):
        from gateway.perception import RecognitionResult, RecognizedObject
        result = RecognitionResult("fixture", "objects", "Keys on a table",
            (RecognizedObject("keys", .8, (.2, .3, .1, .05)),), ())
        plugin = self.plugin(lambda jpeg: result)
        await self.frame(9)
        await plugin._queue.join()
        analysis = plugin.current_analysis("robot")
        self.assertEqual(analysis.jpeg, b"9")
        observation = plugin.recognition_status()["observation"]
        self.assertEqual((observation["robotId"], observation["epoch"], observation["frameCounter"]), ("robot", 1, 9))
        self.assertEqual(observation["gatewayInstance"], self.gateway.instance_id)
        self.assertEqual(observation["objects"][0]["label"], "keys")
        self.assertFalse(plugin.identity_status()["configured"])
        self.assertIsNone(plugin.current_analysis("other"))
        self.gateway._connections["robot"].epoch = 2
        self.assertIsNone(plugin.current_analysis("robot"), "a new session cannot borrow previous boxes or pixels")

    def setUp(self) -> None:
        self.now = 10.0
        self.gateway = GatewayService(
            GatewayServiceConfig(tokens={"robot": "test-token"}), clock=lambda: self.now,
        )
        self.gateway._connections["robot"] = GatewayConnection(self.gateway, Socket(), "robot", 1)

    def plugin(self, consume, **kwargs) -> CameraFramePlugin:
        plugin = CameraFramePlugin(self.gateway, consume, **kwargs)
        self.addAsyncCleanup(plugin.aclose)
        return plugin

    async def frame(self, frame_counter: int, **overrides) -> None:
        await self.gateway._publish_frame({
            "robot_id": "robot", "epoch": 1, "counter": frame_counter,
            "frame_type": CAMERA_JPEG_FRAME_TYPE, "payload": str(frame_counter).encode(),
            "received_at": self.now, **overrides,
        })

    async def test_local_video_and_correlated_remote_still_share_camera_transport(self) -> None:
        class BridgeSocket:
            closed = False

            def __init__(self):
                self.sent = []

            async def send(self, raw):
                self.sent.append(json.loads(raw))

        adapter = EnvironmentAdapter(self.gateway, EnvironmentAdapterConfig(token="test", receipt_path=":memory:"))
        self.addCleanup(adapter.receipts.close)
        bridge = BridgeSocket()
        adapter._websocket = bridge
        local_frames = []

        async def consume(payload):
            local_frames.append(payload)

        plugin = self.plugin(consume)
        adapter.locomotion_measurement = plugin.locomotion_measurement
        await self.gateway._publish_event({"t": "cam_meta", "robot_id": "robot", "epoch": 1,
            "res": "QVGA", "fps": 5, "counter_base": 1})
        await self.frame(1)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertTrue(bridge.sent)
        for message in bridge.sent:
            self.assertEqual(message["type"], "environment.telemetry", "preview pixels must remain outside the remote snapshot path")
            camera = message["telemetry"]["locomotionMeasurement"]["camera"]
            self.assertTrue(camera["available"])
            self.assertEqual(camera["frameCounter"], 1)
            self.assertNotIn("jpeg", json.dumps(message))
        # Earlier P4 metadata carried preview FPS on its explicitly tagged still.
        await self.gateway._publish_event({"t": "cam_meta", "robot_id": "robot", "epoch": 1,
            "res": "XGA", "fps": 5, "counter_base": 2, "origin": "audio", "origin_id": 73})
        await self.frame(2)
        await asyncio.wait_for(plugin._queue.join(), 1)
        await self.frame(3)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(local_frames, [b"1", b"2", b"3"])
        observations = [message["observation"] for message in bridge.sent if message["type"] == "environment.observation"]
        self.assertEqual(len(observations), 1)
        self.assertEqual(observations[0]["visual"]["metadata"]["counter"], 2)
        self.assertIn("audioUtteranceId", observations[0]["visual"]["metadata"])

    async def test_requested_and_action_stills_use_origin_even_when_preview_is_enabled(self) -> None:
        adapter = EnvironmentAdapter(self.gateway, EnvironmentAdapterConfig(token="test", receipt_path=":memory:"))
        self.addCleanup(adapter.receipts.close)
        for origin in ("request", "action"):
            action_id = "capture-" + origin
            result = asyncio.get_running_loop().create_future()
            adapter._pending_action_visuals[action_id] = result
            adapter._robot_action_contexts[("robot", 1, 77)] = {"actionId": action_id}
            await self.gateway._publish_event({"t": "cam_meta", "robot_id": "robot", "epoch": 1,
                "res": "VGA", "fps": 5, "counter_base": 4, "origin": origin, "origin_id": 77})
            await self.frame(4)
            visual = await asyncio.wait_for(result, 1)
            self.assertEqual(visual["metadata"]["actionId"], action_id)

    async def test_keeps_newest_waiting_frame_and_correlates_backend_output(self) -> None:
        started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        processed, observations = [], []

        async def consume(payload):
            processed.append(payload)
            if payload == b"1":
                started.set()
                await release.wait()
            return {"description": "keys on table", "source": "replay"}

        async def observe(analysis):
            observations.append(analysis)
            if analysis.counter == 3:
                done.set()

        plugin = self.plugin(consume, observe=observe)
        await self.frame(1)
        await asyncio.wait_for(started.wait(), 1)
        await self.frame(2)
        await self.frame(3)
        release.set()
        await asyncio.wait_for(done.wait(), 1)
        self.assertEqual(processed, [b"1", b"3"])
        self.assertEqual(plugin.dropped_frames, 1)
        self.assertEqual([(item.robot_id, item.epoch, item.counter) for item in observations],
                         [("robot", 1, 1), ("robot", 1, 3)])
        self.assertIsInstance(observations[0], CameraAnalysis)
        self.assertEqual(observations[0].received_at, 10.0)
        self.assertEqual(observations[0].result["description"], "keys on table")

    async def test_synchronous_inference_does_not_block_receive_or_other_subscribers(self) -> None:
        started, release = threading.Event(), threading.Event()
        done = asyncio.Event()
        received, worker_threads = [], []
        event_loop_thread = threading.get_ident()

        def consume(payload):
            worker_threads.append(threading.get_ident())
            started.set()
            if not release.wait(2):
                raise TimeoutError("test inference was not released")
            return "keys"

        async def observe(analysis):
            done.set()

        async def subscriber(frame):
            received.append(frame["counter"])

        self.plugin(consume, observe=observe)
        self.gateway.subscribe_frames(subscriber)
        try:
            await asyncio.wait_for(self.frame(1), 1)
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            await asyncio.wait_for(self.frame(2), 1)
            self.assertEqual(received, [1, 2])
            self.assertNotEqual(worker_threads[0], event_loop_thread)
        finally:
            release.set()
        await asyncio.wait_for(done.wait(), 1)

    async def test_discards_expired_and_future_frames_before_inference(self) -> None:
        processed = []

        async def consume(payload):
            processed.append(payload)

        plugin = self.plugin(consume)
        for timestamp in (8.0, 11.0):
            await self.frame(1, received_at=timestamp)
            await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(processed, [])
        self.assertEqual(plugin.stale_frames, 2)

    async def test_discards_result_that_ages_during_inference(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        observations = []

        async def consume(payload):
            started.set()
            await release.wait()
            return "keys"

        plugin = self.plugin(consume, observe=observations.append)
        await self.frame(1)
        await asyncio.wait_for(started.wait(), 1)
        self.now += 1.1
        release.set()
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(observations, [])
        self.assertEqual(plugin.stale_frames, 1)

    async def test_old_session_result_cannot_be_applied_to_reconnected_robot(self) -> None:
        started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        observations = []

        async def consume(payload):
            if payload == b"1":
                started.set()
                await release.wait()
            return "candidate"

        async def observe(analysis):
            observations.append(analysis)
            done.set()

        plugin = self.plugin(consume, observe=observe)
        await self.frame(1)
        await asyncio.wait_for(started.wait(), 1)
        self.gateway._connections["robot"] = GatewayConnection(self.gateway, Socket(), "robot", 2)
        await self.frame(2, epoch=2)
        release.set()
        await asyncio.wait_for(done.wait(), 1)
        self.assertEqual([(item.epoch, item.counter) for item in observations], [(2, 2)])
        self.assertEqual(plugin.stale_frames, 1)

    async def test_disconnected_or_stale_connection_does_not_receive_results(self) -> None:
        processed = []

        async def consume(payload):
            processed.append(payload)

        plugin = self.plugin(consume, max_frame_age_s=10)
        self.now += 4.0  # Gateway control heartbeat is stale even though image is fresh.
        await self.frame(1)
        await asyncio.wait_for(plugin._queue.join(), 1)
        del self.gateway._connections["robot"]
        await self.frame(2)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(processed, [])
        self.assertEqual(plugin.stale_frames, 2)

    async def test_failed_inference_or_observer_does_not_kill_next_frame(self) -> None:
        processed, observed, failures = [], [], []

        async def consume(payload):
            processed.append(payload)
            if payload == b"1":
                raise ValueError("fixture inference failure")
            return "candidate"

        async def observe(analysis):
            if analysis.error is not None:
                failures.append(analysis)
                return
            if analysis.counter == 2:
                raise RuntimeError("fixture observer failure")
            observed.append(analysis.counter)

        plugin = self.plugin(consume, observe=observe)
        with self.assertLogs("gateway.plugins", level="WARNING"):
            for counter in (1, 2):
                await self.frame(counter)
                await asyncio.wait_for(plugin._queue.join(), 1)
        await self.frame(3)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(processed, [b"1", b"2", b"3"])
        self.assertEqual(observed, [3])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].counter, 1)
        self.assertIsNone(failures[0].result)
        self.assertIn("fixture inference failure", failures[0].error)
        self.assertEqual(plugin.errors, 2)

    async def test_close_unsubscribes_discards_results_and_joins_native_worker(self) -> None:
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        observations, processed = [], []

        def consume(payload):
            processed.append(payload)
            started.set()
            release.wait(2)
            finished.set()
            return "candidate"

        plugin = self.plugin(consume, observe=observations.append)
        await self.frame(1)
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        closing = asyncio.create_task(plugin.aclose())
        try:
            await asyncio.sleep(0)
            await self.frame(2)
            self.assertNotIn(plugin._handle_frame, self.gateway._frame_callbacks)
            self.assertFalse(closing.done())
            closing.cancel()  # Caller cancellation must not abandon shutdown.
            await asyncio.gather(closing, return_exceptions=True)
        finally:
            release.set()
        await asyncio.wait_for(plugin.aclose(), 1)
        self.assertTrue(finished.is_set())
        self.assertEqual(processed, [b"1"])
        self.assertEqual(observations, [])

    async def test_invalid_frames_and_other_robots_do_not_start_processing(self) -> None:
        plugin = self.plugin(lambda payload: self.fail("unexpected inference"), robot_id="robot")
        for overrides in (
            {"frame_type": MIC_PCM_FRAME_TYPE}, {"robot_id": "other"}, {"epoch": True},
            {"counter": -1}, {"payload": b"x" * (MAX_JPEG_BYTES + 1)},
            {"received_at": float("nan")}, {"received_at": True},
        ):
            await self.frame(1, **overrides)
        self.assertIsNone(plugin._worker)

    def test_freshness_limit_must_be_positive_and_finite(self) -> None:
        for value in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                CameraFramePlugin(self.gateway, lambda payload: None, max_frame_age_s=value)

    async def test_metrics_distinguish_processing_throughput_from_fresh_publication(self) -> None:
        observed = []

        async def consume(payload):
            self.now += 0.25 if payload == b"1" else 1.1
            return "candidate"

        plugin = self.plugin(consume, observe=observed.append)
        await self.frame(1)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertAlmostEqual(observed[0].processing["inferenceMs"], 250)
        self.assertAlmostEqual(observed[0].processing["observationAgeMs"], 250)
        await self.frame(2)
        await asyncio.wait_for(plugin._queue.join(), 1)
        metrics = plugin.metrics()
        self.assertEqual(len(observed), 1, "Expired inference cannot publish an observation")
        self.assertEqual((metrics["receivedFrames"], metrics["processedFrames"], metrics["freshResults"]), (2, 2, 1))
        self.assertEqual(metrics["staleFrames"], 1)
        self.assertAlmostEqual(metrics["observationAgeMs"], 1350)
        self.assertAlmostEqual(metrics["processedFps"], 2 / 1.35)
        self.assertAlmostEqual(metrics["freshFps"], 1 / 1.35)
        self.assertEqual(metrics["queueDepth"], 0)

    async def test_switch_off_discards_queued_and_inflight_results_even_after_reenable(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        observed, processed = [], []
        async def consume(payload):
            processed.append(payload)
            if payload == b"1":
                started.set()
                await release.wait()
            return payload
        plugin = self.plugin(consume, observe=observed.append)
        await self.frame(1)
        await asyncio.wait_for(started.wait(), 1)
        await self.frame(2)
        plugin.set_enabled(False)
        await self.frame(3)
        self.assertEqual(plugin.metrics()["queueDepth"], 0)
        plugin.set_enabled(True)
        await self.frame(4)
        release.set()
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(processed, [b"1", b"4"])
        self.assertEqual([event.counter for event in observed], [4])

    async def test_unchanged_scene_reuses_detection_until_local_motion_capture_or_reverify(self) -> None:
        import cv2
        import numpy as np
        from gateway.perception import RecognitionResult, RecognizedObject

        inferred_counters: list[int] = []
        finalized_counters: list[int] = []
        observed: list[CameraAnalysis] = []

        class Backend:
            def __call__(self, payload: bytes):
                inferred_counters.append(len(inferred_counters) + 1)
                return RecognitionResult(
                    "fixture",
                    "fixture",
                    f"pass-{len(inferred_counters)}",
                    (RecognizedObject("chair", 0.88, (0.2, 0.3, 0.25, 0.4)),),
                    (),
                )

            def finalize_frame(self, result, _source, counter, _received_at):
                finalized_counters.append(counter)
                return result

        def make_jpeg(img: np.ndarray) -> bytes:
            ok, encoded = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
            self.assertTrue(ok)
            return encoded.tobytes()

        base_img = np.full((480, 640, 3), 96, dtype=np.uint8)
        noisy_static_img = base_img.copy()
        noisy_static_img[::4, ::4] = 98  # minor sensor / compression grain

        changed_corner_img = base_img.copy()
        changed_corner_img[20:68, 20:68] = 200  # small 48x48 localized object change (<0.8% of VGA area)

        base_jpeg = make_jpeg(base_img)
        noisy_jpeg = make_jpeg(noisy_static_img)
        changed_jpeg = make_jpeg(changed_corner_img)

        plugin = self.plugin(Backend(), observe=observed.append, max_frame_age_s=2.5)

        # Frame 1: initial scene runs full inference.
        await self.frame(1, payload=base_jpeg)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(len(inferred_counters), 1)
        self.assertEqual(plugin.reused_frames, 0)

        # Frame 2 & 3: identical bytes and minor sensor noise skip neural inference while keeping live analysis fresh.
        self.now += 1.0
        self.gateway._connections["robot"].last_control_at = self.now
        await self.frame(2, payload=base_jpeg)
        await asyncio.wait_for(plugin._queue.join(), 1)

        self.now += 1.0
        self.gateway._connections["robot"].last_control_at = self.now
        await self.frame(3, payload=noisy_jpeg)
        await asyncio.wait_for(plugin._queue.join(), 1)

        self.assertEqual(len(inferred_counters), 1, "unchanged static frames must not re-run neural inference")
        self.assertEqual(plugin.reused_frames, 2)
        self.assertEqual(plugin.fresh_results, 3)
        self.assertEqual(finalized_counters, [1, 2, 3], "tracker continuity must still advance per accepted frame")
        self.assertEqual([item.counter for item in observed], [1, 2, 3])
        self.assertIsNotNone(plugin.current_analysis("robot"))
        self.assertEqual(plugin.current_analysis("robot").counter, 3)

        # Frame 4: small localized object appearing in a corner triggers immediate full inference.
        self.now += 1.0
        self.gateway._connections["robot"].last_control_at = self.now
        await self.frame(4, payload=changed_jpeg)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(len(inferred_counters), 2, "localized scene change must run full inference immediately")

        # Frame 5: explicit requested capture() always runs full inference even on identical pixels.
        self.now += 0.5
        self.gateway._connections["robot"].last_control_at = self.now
        still = await asyncio.wait_for(
            plugin.capture(
                {
                    "robot_id": "robot",
                    "epoch": 1,
                    "counter": 5,
                    "frame_type": CAMERA_JPEG_FRAME_TYPE,
                    "payload": changed_jpeg,
                    "received_at": self.now,
                }
            ),
            1,
        )
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(still.counter, 5)
        self.assertEqual(len(inferred_counters), 3, "explicit still capture must never reuse cached preview output")

        # Frame 6: after UNCHANGED_SCENE_REVERIFY_S (15s), even static pixels run a periodic verification pass.
        self.now += 15.5
        self.gateway._connections["robot"].last_control_at = self.now
        await self.frame(6, payload=changed_jpeg)
        await asyncio.wait_for(plugin._queue.join(), 1)
        self.assertEqual(len(inferred_counters), 4, "periodic re-verification must run after 15s of static frames")


class DashboardCameraIdentityTests(unittest.TestCase):
    def test_body_metadata_cannot_replace_gateway_connection_epoch(self):
        from gateway.dashboard.server import DashboardHttpServer

        dashboard = object.__new__(DashboardHttpServer)
        dashboard._closing = False
        dashboard._camera_condition = threading.Condition()
        dashboard._camera_frames = {}
        dashboard._camera_snapshots = {}
        metadata = {"epoch": 999, "origin": "request", "origin_id": 31,
                    "counter_base": 40, "exposure_us": 15000}
        DashboardHttpServer._record_camera_frame(dashboard, {
            "robot_id": "robot", "frame_type": CAMERA_JPEG_FRAME_TYPE,
            "epoch": 7, "counter": 40, "payload": b"complete-requested-jpeg",
            "camera_metadata": metadata,
        })
        frame = dashboard.wait_for_camera_frame("robot", None, timeout=0,
                                                request_sequence=31, epoch=7)
        self.assertIsNotNone(frame, "The gateway connection owns the snapshot epoch")
        self.assertEqual(frame, (40, b"complete-requested-jpeg", {**metadata, "epoch": 7}))
        self.assertEqual(metadata["epoch"], 999, "Do not mutate received body evidence")
        self.assertIsNone(dashboard.wait_for_camera_frame("robot", None, timeout=0,
                                                        request_sequence=31, epoch=999))


class DetectorBackdropFilterTests(unittest.TestCase):
    def test_upper_horizon_sky_ceiling_backdrop_bands_are_filtered(self):
        from gateway.detector_backend import (
            _UPPER_HORIZON_BACKDROP_CLASSES,
            _is_panoramic_background_false_positive,
        )

        self.assertEqual(
            _UPPER_HORIZON_BACKDROP_CLASSES,
            frozenset({"train", "airplane", "boat", "bus", "truck", "tvmonitor", "microwave", "oven", "refrigerator"}),
        )
        # Exact Cycle 5 live upper-sky horizontal "train" strip (area=0.3249, y+h=0.4283, score=0.56).
        self.assertTrue(
            _is_panoramic_background_false_positive("train", 0.56, 0.7698, 0.4221, box_y=0.0062)
        )
        # Ceiling-flush "microwave" and "tvmonitor" horizontal bands.
        self.assertTrue(
            _is_panoramic_background_false_positive("microwave", 0.61, 0.68, 0.38, box_y=0.0)
        )
        self.assertTrue(
            _is_panoramic_background_false_positive("tvmonitor", 0.65, 0.72, 0.40, box_y=0.02)
        )
        # Backwards-compatible 4-argument call preserves whole-frame filtering rules.
        self.assertTrue(_is_panoramic_background_false_positive("oven", 0.45, 0.99, 0.95))
        self.assertTrue(_is_panoramic_background_false_positive("tvmonitor", 0.60, 0.90, 0.45))

    def test_localized_indoor_objects_high_confidence_and_persons_are_preserved(self):
        from gateway.detector_backend import _is_panoramic_background_false_positive

        # Localized indoor objects must never be filtered.
        for label in ("chair", "pottedplant", "cup", "couch", "bottle"):
            with self.subTest(localized_label=label):
                self.assertFalse(
                    _is_panoramic_background_false_positive(label, 0.52, 0.35, 0.30, box_y=0.20)
                )
                # Even a wide upper-edge non-backdrop indoor object stays preserved unless whole-frame.
                self.assertFalse(
                    _is_panoramic_background_false_positive(label, 0.56, 0.75, 0.42, box_y=0.01)
                )

        # Localized "tvmonitor" away from top edge is preserved.
        self.assertFalse(
            _is_panoramic_background_false_positive("tvmonitor", 0.58, 0.35, 0.30, box_y=0.20)
        )
        # Mid-frame wide "tvmonitor" (y=0.20 > 0.04) is not a top-edge ceiling band.
        self.assertFalse(
            _is_panoramic_background_false_positive("tvmonitor", 0.58, 0.68, 0.38, box_y=0.20)
        )

        # High-confidence (>= 0.75) detections on the same geometry are preserved.
        self.assertFalse(
            _is_panoramic_background_false_positive("train", 0.75, 0.7698, 0.4221, box_y=0.0062)
        )
        self.assertFalse(
            _is_panoramic_background_false_positive("tvmonitor", 0.80, 0.72, 0.40, box_y=0.01)
        )

        # All "person" boxes are preserved regardless of position, size, or score.
        self.assertFalse(
            _is_panoramic_background_false_positive("person", 0.42, 0.7698, 0.4221, box_y=0.0062)
        )
        self.assertFalse(
            _is_panoramic_background_false_positive("person", 0.40, 0.99, 0.99, box_y=0.0)
        )

    def test_detect_hf_passes_box_y_and_filters_only_upper_horizon_backdrop_bands(self):
        import contextlib
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import numpy as np
        from gateway.detector_backend import DetectorBackend

        class FakeTensor:
            def __init__(self, values, device="cpu"):
                self.values = np.asarray(values, dtype=np.float32)
                self.device = device

            def detach(self):
                return self

            def cpu(self):
                return self

            def to(self, *args, **kwargs):
                return self

            def tolist(self):
                return self.values.tolist()

        width, height = 640, 480
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        fake_cv2 = SimpleNamespace(
            COLOR_BGR2RGB=4,
            cvtColor=lambda img, _code: img,
        )
        fake_torch = SimpleNamespace(
            no_grad=contextlib.nullcontext,
            tensor=lambda values, device="cpu": FakeTensor(values, device=device),
        )

        def xywh_to_px(x: float, y: float, w: float, h: float) -> list[float]:
            return [x * width, y * height, (x + w) * width, (y + h) * height]

        hf_processor = Mock(return_value={"pixel_values": FakeTensor([[[[0.0]]]])})
        hf_processor.post_process_object_detection = Mock(
            return_value=[
                {
                    "scores": FakeTensor([0.56, 0.61, 0.65, 0.58, 0.55, 0.51, 0.53, 0.54, 0.52, 0.80, 0.44]),
                    "labels": FakeTensor([6, 68, 62, 62, 56, 58, 41, 57, 39, 6, 0]),
                    "boxes": FakeTensor([
                        xywh_to_px(0.2293, 0.0062, 0.7698, 0.4221),  # Cycle 5 upper-sky train -> DROP
                        xywh_to_px(0.10, 0.00, 0.68, 0.38),          # ceiling-flush microwave -> DROP
                        xywh_to_px(0.12, 0.02, 0.72, 0.40),          # ceiling-flush tvmonitor -> DROP
                        xywh_to_px(0.20, 0.20, 0.35, 0.30),          # localized tvmonitor -> KEEP
                        xywh_to_px(0.05, 0.40, 0.20, 0.35),          # chair -> KEEP
                        xywh_to_px(0.70, 0.35, 0.18, 0.30),          # pottedplant -> KEEP
                        xywh_to_px(0.45, 0.60, 0.08, 0.12),          # cup -> KEEP
                        xywh_to_px(0.15, 0.50, 0.45, 0.35),          # couch -> KEEP
                        xywh_to_px(0.80, 0.55, 0.07, 0.18),          # bottle -> KEEP
                        xywh_to_px(0.2293, 0.0062, 0.7698, 0.4221),  # high-confidence train (0.80 >= 0.78) -> KEEP
                        xywh_to_px(0.05, 0.00, 0.80, 0.45),          # upper-frame person -> KEEP
                    ]),
                }
            ]
        )
        backend = DetectorBackend.__new__(DetectorBackend)
        backend.device = "cpu"
        backend.image_size = 640
        backend.confidence = 0.40
        backend.classes = {
            0: "person",
            6: "train",
            39: "bottle",
            41: "cup",
            56: "chair",
            57: "couch",
            58: "pottedplant",
            62: "tvmonitor",
            68: "microwave",
        }
        backend._hf_processor = hf_processor
        backend._hf_detector = Mock(return_value=SimpleNamespace(logits=SimpleNamespace(device="cpu")))

        with patch.dict("sys.modules", {"cv2": fake_cv2, "torch": fake_torch}):
            objects = backend._detect_hf(frame)

        self.assertEqual(
            [(obj["label"], round(obj["score"], 2)) for obj in objects],
            [
                ("train", 0.80),
                ("tvmonitor", 0.58),
                ("chair", 0.55),
                ("couch", 0.54),
                ("cup", 0.53),
                ("bottle", 0.52),
                ("pottedplant", 0.51),
                ("person", 0.44),
            ],
        )

    def test_outdoor_class_misfire_helper_filters_low_confidence_outdoor_only(self):
        from gateway.detector_backend import (
            _OUTDOOR_CLASS_MIN_CONFIDENCE,
            _OUTDOOR_HIGH_CONFIDENCE_CLASSES,
            _is_low_confidence_outdoor_class_misfire,
        )

        self.assertEqual(_OUTDOOR_CLASS_MIN_CONFIDENCE, 0.78)
        self.assertEqual(
            _OUTDOOR_HIGH_CONFIDENCE_CLASSES,
            frozenset({
                "fire hydrant",
                "parking meter",
                "traffic light",
                "stop sign",
                "surfboard",
                "skateboard",
                "snowboard",
                "skis",
                "kite",
                "train",
                "airplane",
                "boat",
                "bus",
                "truck",
                "car",
                "motorcycle",
                "giraffe",
                "zebra",
                "elephant",
                "bear",
                "cow",
                "sheep",
                "horse",
            }),
        )

        # Physical-hardware indoor misfires (< 0.78) must be filtered.
        for label, score in (
            ("fire hydrant", 0.65),
            ("skateboard", 0.65),
            ("surfboard", 0.49),
            ("car", 0.55),
            ("fire hydrant", 0.779),
        ):
            with self.subTest(misfire=(label, score)):
                self.assertTrue(_is_low_confidence_outdoor_class_misfire(label, score))

        # High-confidence outdoor detections (>= 0.78) must pass through.
        for label, score in (
            ("fire hydrant", 0.78),
            ("fire hydrant", 0.82),
            ("skateboard", 0.80),
            ("car", 0.85),
        ):
            with self.subTest(high_conf_outdoor=(label, score)):
                self.assertFalse(_is_low_confidence_outdoor_class_misfire(label, score))

        # Indoor, household, pet, and person classes at normal 0.42..0.65 scores must never be filtered.
        for label, score in (
            ("person", 0.42),
            ("cat", 0.52),
            ("dog", 0.50),
            ("bird", 0.46),
            ("chair", 0.48),
            ("couch", 0.55),
            ("bed", 0.50),
            ("diningtable", 0.52),
            ("pottedplant", 0.51),
            ("tvmonitor", 0.58),
            ("laptop", 0.49),
            ("book", 0.46),
            ("cup", 0.45),
            ("bottle", 0.50),
            ("vase", 0.47),
            ("backpack", 0.53),
        ):
            with self.subTest(indoor_or_pet=(label, score)):
                self.assertFalse(_is_low_confidence_outdoor_class_misfire(label, score))

    def test_outdoor_class_filter_applies_to_fixed_class_onnx_and_hf_but_not_open_vocab(self):
        import contextlib
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        import numpy as np
        from gateway.detector_backend import DetectorBackend

        class FakeTensor:
            def __init__(self, values, device="cpu"):
                self.values = np.asarray(values, dtype=np.float32)
                self.device = device

            def detach(self):
                return self

            def cpu(self):
                return self

            def float(self):
                return self

            def to(self, *args, **kwargs):
                return self

            def tolist(self):
                return self.values.tolist()

        width, height = 640, 480
        frame = np.zeros((height, width, 3), dtype=np.uint8)
        fake_cv2 = SimpleNamespace(
            COLOR_BGR2RGB=4,
            INTER_LINEAR=1,
            cvtColor=lambda img, _code: img,
            resize=lambda _img, size, interpolation=None: np.zeros((size[1], size[0], 3), dtype=np.uint8),
        )
        fake_torch = SimpleNamespace(
            no_grad=contextlib.nullcontext,
            tensor=lambda values, device="cpu": FakeTensor(values, device=device),
        )

        classes = {
            0: "person",
            2: "car",
            10: "fire hydrant",
            15: "cat",
            16: "dog",
            36: "skateboard",
            37: "surfboard",
            41: "cup",
            56: "chair",
        }
        # Non-overlapping localized boxes for every detection so NMS does not confound filter results.
        cases = [
            # Physical-hardware misfires -> DROP in fixed-class modes
            (10, 0.65, (0.02, 0.25, 0.10, 0.45)),  # fire hydrant (0.65)
            (36, 0.65, (0.12, 0.25, 0.22, 0.45)),  # skateboard (0.65)
            (37, 0.49, (0.24, 0.25, 0.34, 0.45)),  # surfboard (0.49)
            (2, 0.55, (0.36, 0.25, 0.48, 0.45)),   # car (0.55)
            # High-confidence outdoor detections -> KEEP
            (10, 0.82, (0.50, 0.25, 0.60, 0.45)),  # fire hydrant (0.82)
            (36, 0.80, (0.62, 0.25, 0.72, 0.45)),  # skateboard (0.80)
            (2, 0.85, (0.74, 0.25, 0.86, 0.45)),   # car (0.85)
            # Indoor / pet / person classes at normal scores -> KEEP
            (0, 0.42, (0.02, 0.55, 0.14, 0.85)),   # person (0.42)
            (15, 0.52, (0.18, 0.55, 0.30, 0.80)),  # cat (0.52)
            (16, 0.50, (0.34, 0.55, 0.46, 0.80)),  # dog (0.50)
            (56, 0.48, (0.50, 0.55, 0.64, 0.85)),  # chair (0.48)
            (41, 0.45, (0.68, 0.60, 0.76, 0.75)),  # cup (0.45)
        ]
        expected_fixed = [
            ("car", 0.85),
            ("fire hydrant", 0.82),
            ("skateboard", 0.80),
            ("cat", 0.52),
            ("dog", 0.50),
            ("chair", 0.48),
            ("cup", 0.45),
            ("person", 0.42),
        ]

        # 1) Fixed-class ONNX path
        onnx_backend = DetectorBackend.__new__(DetectorBackend)
        onnx_backend.image_size = 640
        onnx_backend.confidence = 0.40
        onnx_backend.classes = dict(classes)
        onnx_backend._onnx_meta = {"input_name": "pixel_values", "rescale_factor": 1.0 / 255.0, "do_normalize": False}
        onnx_backend._onnx_session = SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="pixel_values")],
            run=Mock(
                return_value=[
                    np.asarray([[list(box) for _, _, box in cases]], dtype=np.float32),
                    np.asarray([[score for _, score, _ in cases]], dtype=np.float32),
                    np.asarray([[cls_id for cls_id, _, _ in cases]], dtype=np.int64),
                ]
            ),
        )
        with patch.dict("sys.modules", {"cv2": fake_cv2}):
            onnx_objects = onnx_backend._detect_onnx(frame)
        self.assertEqual([(obj["label"], round(obj["score"], 2)) for obj in onnx_objects], expected_fixed)

        # 2) Fixed-class HF path
        hf_processor = Mock(return_value={"pixel_values": FakeTensor([[[[0.0]]]])})
        hf_processor.post_process_object_detection = Mock(
            return_value=[
                {
                    "scores": FakeTensor([score for _, score, _ in cases]),
                    "labels": FakeTensor([cls_id for cls_id, _, _ in cases]),
                    "boxes": FakeTensor([
                        [x1 * width, y1 * height, x2 * width, y2 * height]
                        for _, _, (x1, y1, x2, y2) in cases
                    ]),
                }
            ]
        )
        hf_backend = DetectorBackend.__new__(DetectorBackend)
        hf_backend.device = "cpu"
        hf_backend.image_size = 640
        hf_backend.confidence = 0.40
        hf_backend.classes = dict(classes)
        hf_backend._hf_processor = hf_processor
        hf_backend._hf_detector = Mock(return_value=SimpleNamespace(logits=SimpleNamespace(device="cpu")))
        with patch.dict("sys.modules", {"cv2": fake_cv2, "torch": fake_torch}):
            hf_objects = hf_backend._detect_hf(frame)
        self.assertEqual([(obj["label"], round(obj["score"], 2)) for obj in hf_objects], expected_fixed)

        # 3) Open-vocabulary OWLv2 path must NOT suppress explicitly searched outdoor classes at 0.49..0.65.
        class FakeOutputs(dict):
            pass

        ov_labels = ["fire hydrant", "skateboard", "surfboard", "car"]
        ov_scores = [0.65, 0.65, 0.49, 0.55]
        ov_boxes = [
            [x1 * width, y1 * height, x2 * width, y2 * height]
            for _, _, (x1, y1, x2, y2) in cases[:4]
        ]
        ov_processor = Mock(return_value={"pixel_values": FakeTensor([[[[0.0]]]])})
        ov_processor.post_process_grounded_object_detection = Mock(
            return_value=[
                {
                    "scores": FakeTensor(ov_scores),
                    "labels": FakeTensor([0, 1, 2, 3]),
                    "boxes": FakeTensor(ov_boxes),
                }
            ]
        )
        ov_backend = DetectorBackend.__new__(DetectorBackend)
        ov_backend.device = "cpu"
        ov_backend.open_vocab_device = "cpu"
        ov_backend._open_vocab_resident_device = "cpu"
        ov_backend.search_confidence = 0.12
        ov_backend._mode = "search"
        ov_backend._search_labels = ov_labels
        ov_backend.classes = {idx: name for idx, name in enumerate(ov_labels)}
        ov_backend._open_vocab_processor = ov_processor
        ov_detector = Mock(return_value=FakeOutputs(logits=FakeTensor([ov_scores])))
        ov_detector.parameters = lambda: iter(())
        ov_backend._open_vocab_detector = ov_detector
        with patch.dict("sys.modules", {"cv2": fake_cv2, "torch": fake_torch}):
            ov_objects = ov_backend._detect_open_vocab(frame)
        self.assertEqual(
            [(obj["label"], round(obj["score"], 2)) for obj in ov_objects],
            [
                ("fire hydrant", 0.65),
                ("skateboard", 0.65),
                ("car", 0.55),
                ("surfboard", 0.49),
            ],
        )
