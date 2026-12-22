import asyncio
import base64
import json
import importlib.util
import math
import os
from pathlib import Path
import tempfile
import threading
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from gateway.depth_motion import DepthMotion, settings, spatial_depth, worker_environment, frame_attitude
from gateway.depth_motion_worker import Estimator, FeatureMap, camera_position, body_pose, pose_motion, OPTICAL_TO_FORWARD, known_rotation_translation, quaternion_rotation, configure_worker_cuda_visibility
from gateway.dashboard.server import DashboardHttpServer
from gateway.plugins import CameraFramePlugin, _CameraInput


@unittest.skipUnless(importlib.util.find_spec("mujoco"), "Use the gait-training environment for optical simulation")
class SimulatedDepthTests(unittest.TestCase):
    def test_odometry_latency_reference_and_tracking_loss_are_independent_of_depth(self):
        from gateway.neural_gait.depth import DepthCamera, project_depth
        profile = dict(self.profile, odometry=dict(position_noise_std_m=0.,
            rotation_noise_std_rad=0., log_scale_std=0., dropout_probability=0.))
        self.camera = DepthCamera(profile)
        self.capture(0)
        self.assertFalse(project_depth(self.capture(.2), .2, "robot", 2)["available"])
        self.data.qpos[0] = .1
        self.mujoco.mj_forward(self.model, self.data)
        self.capture(.5)
        moved = self.capture(.7)
        projected = project_depth(moved, .7, "robot", 2)
        self.assertTrue(projected["available"])
        np.testing.assert_allclose(projected["velocity_body_m_s"], [.2, 0, 0])
        self.assertAlmostEqual(moved["path_length_m"], .1)
        self.assertFalse(projected["metric_accuracy_verified"])
        self.camera.odometry["dropout_probability"] = 1.
        self.capture(1.)
        lost = self.capture(1.2)
        self.assertFalse(project_depth(lost, 1.2, "robot", 2)["available"])
        self.assertTrue(project_depth(lost, 1.2, "robot", 2)["depth_available"])
        self.camera.odometry["dropout_probability"] = 0.
        self.data.qpos[0] = .4
        self.mujoco.mj_forward(self.model, self.data)
        self.capture(1.5)
        reacquired = self.capture(1.7)
        self.assertNotEqual(moved["referenceId"], reacquired["referenceId"])
        self.assertFalse(reacquired["available"], "Do not bridge lost tracking with fabricated velocity")
        self.assertEqual(reacquired["path_length_m"], 0.)

    def setUp(self):
        import mujoco
        from gateway.neural_gait.depth import DepthCamera
        self.mujoco = mujoco
        self.model = mujoco.MjModel.from_xml_string('''<mujoco><worldbody>
          <geom name="wall" type="box" pos="0 0 2.5" size="3 3 .5"/>
          <geom name="inactive" type="box" pos="0 0 1" size="3 3 .1" rgba="1 1 1 0"/>
          <body name="torso"><freejoint/><geom type="sphere" size=".2"/>
            <body pos="0 0 .6"><geom type="sphere" size=".3"/></body>
          </body></worldbody></mujoco>''')
        self.data = mujoco.MjData(self.model)
        mujoco.mj_forward(self.model,self.data)
        self.profile = dict(cameraMatrix=[[4,0,4],[0,4,4],[0,0,1]],imageSize=[8,8],
            cameraToBody=np.eye(4).tolist(),capture_hz=2.,latency_s=.2,
            dropout_probability=0.,noise_std_m=0.,provenance={"kind":"test fixture"})
        self.camera = DepthCamera(self.profile)
        self.rng = np.random.default_rng(4)

    def capture(self, time):
        self.data.time = time
        return self.camera.update(self.model,self.data,self.rng,robot_id="robot",epoch=2,gateway_instance="fixture")

    def test_cold_worker_coalesces_frames_and_odometry_uses_only_processed_captures(self):
        from gateway.neural_gait.depth import DepthCamera, project_depth
        self.camera = DepthCamera({**self.profile, "startup_latency_s":1.3,
            "max_frame_age_s":.5, "odometry":dict(position_noise_std_m=0.,
                rotation_noise_std_rad=0., log_scale_std=0., dropout_probability=0.)})
        self.assertFalse(self.capture(0)["frameCurrent"])
        self.data.qpos[0] = .8
        self.mujoco.mj_forward(self.model,self.data)
        self.assertFalse(self.capture(.5)["frameCurrent"])
        self.data.qpos[0] = .2
        self.mujoco.mj_forward(self.model,self.data)
        self.assertFalse(self.capture(1.)["frameCurrent"])
        self.data.qpos[0] = 1.
        self.mujoco.mj_forward(self.model,self.data)
        first = self.capture(1.3)
        self.assertEqual(first["frameCounter"],1)
        self.assertEqual(first["receivedAtMonotonic"],0.)
        self.assertEqual(first["deliveryAtSimulationS"],1.3)
        self.assertFalse(project_depth(first,1.3,"robot",2)["depth_available"])
        latest = self.capture(1.5)
        self.assertEqual(latest["frameCounter"],3, "The intermediate frame was never processed")
        self.assertEqual(latest["receivedAtMonotonic"],1.)
        self.assertEqual(latest["processingStartedAtSimulationS"],1.3)
        self.assertEqual(latest["deliveryAtSimulationS"],1.5)
        self.assertTrue(project_depth(latest,1.5,"robot",2)["depth_available"])
        np.testing.assert_allclose(latest["velocity_body_m_s"],[.2,0,0],atol=1e-12)
        self.assertAlmostEqual(latest["path_length_m"],.2,
            msg="Dropped frames and delivery-time poses must not extend measured travel")
        warm = self.capture(1.7)
        self.assertEqual(warm["frameCounter"],4)
        self.assertAlmostEqual(warm["inferenceMs"],200.)

    def test_startup_range_samples_once_per_reset_and_zero_preserves_rng(self):
        from gateway.neural_gait.depth import DepthCamera
        profile = {**self.profile,"noise_std_m":.01,"dropout_probability":.2,
            "odometry":dict(position_noise_std_m=.002,rotation_noise_std_rad=.005,
                log_scale_std=.15,dropout_probability=.05)}
        default = DepthCamera(profile)
        zero = DepthCamera({**profile,"startup_latency_s":[0,0]})
        rng_default, rng_zero = np.random.default_rng(42), np.random.default_rng(42)
        for now in (0,.2,.5,.7,1.,1.2):
            args = dict(robot_id="robot",epoch=2,gateway_instance="fixture",now_s=now)
            self.assertEqual(default.update(self.model,self.data,rng_default,**args),
                zero.update(self.model,self.data,rng_zero,**args))
            self.assertEqual(rng_default.bit_generator.state,rng_zero.bit_generator.state)
        camera = DepthCamera({**self.profile,"startup_latency_s":[1.,2.]})
        rng, expected = np.random.default_rng(9), np.random.default_rng(9)
        for _ in range(2):
            camera.reset()
            camera.update(self.model,self.data,rng,robot_id="robot",epoch=2,
                gateway_instance="fixture",now_s=0.)
            delay = camera.pending[0][0]
            self.assertAlmostEqual(delay,expected.uniform(1.,2.))
            for now in (.5,delay,delay+.2):
                camera.update(self.model,self.data,rng,robot_id="robot",epoch=2,
                    gateway_instance="fixture",now_s=now)
            self.assertEqual(rng.bit_generator.state,expected.bit_generator.state,
                "Warm jobs do not sample another startup delay")
        for invalid in (-1,[2,1],[1],True,[0,float("inf")]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError,"startup latency"):
                DepthCamera({**self.profile,"startup_latency_s":invalid})

    def test_actual_optical_z_rays_exclude_robot_and_preserve_capture_latency(self):
        from gateway.neural_gait.depth import project_depth
        self.assertFalse(self.capture(0)["frameCurrent"])
        self.assertFalse(self.capture(.1)["frameCurrent"])
        first = self.capture(.2)
        np.testing.assert_allclose(first["depthSpatial"]["values"],2.)
        self.assertEqual(first["receivedAtMonotonic"],0.)
        self.assertEqual(first["deliveryAtSimulationS"],.2)
        projected = project_depth(first,.2,"robot",2)
        self.assertTrue(projected["depth_available"])
        self.assertAlmostEqual(projected["age_s"],.2)
        self.assertFalse(first["available"], "Depth does not invent odometry")
        self.data.qpos[2] = .5
        self.mujoco.mj_forward(self.model,self.data)
        held = self.capture(.5)
        self.assertEqual(held["frameId"],first["frameId"])
        second = self.capture(.7)
        np.testing.assert_allclose(second["depthSpatial"]["values"],1.5)
        self.assertNotEqual(second["frameId"],first["frameId"])
        self.assertAlmostEqual(project_depth(second,.7,"robot",2)["age_s"],.2)
        self.assertFalse(project_depth(second,.7,"robot",3)["depth_available"])
        self.assertFalse(project_depth({**second,"frameCurrent":False},.7,"robot",2)["depth_available"])

    def test_dropout_missing_rays_and_seeded_noise_do_not_create_fake_ranges(self):
        from gateway.neural_gait.depth import DepthCamera, project_depth
        camera = DepthCamera({**self.profile,"latency_s":0,"dropout_probability":1.})
        missing = camera.update(self.model,self.data,self.rng,robot_id="robot",epoch=2,gateway_instance="fixture")
        self.assertEqual(missing["depthSpatial"]["valid"],[False]*64)
        self.assertFalse(project_depth(missing,0,"robot",2)["depth_available"])
        camera = DepthCamera({**self.profile,"latency_s":0})
        missing = camera.update(self.model,self.data,self.rng,robot_id="robot",epoch=2,gateway_instance="fixture",
            geom_mask=np.zeros(self.model.ngeom,dtype=bool))
        self.assertEqual(missing["depthSpatial"]["values"],[None]*64)
        profile = {**self.profile,"latency_s":0,"noise_std_m":.01,"dropout_probability":.2}
        one = DepthCamera(profile).update(self.model,self.data,np.random.default_rng(5),robot_id="r",epoch=1,gateway_instance="s")
        two = DepthCamera(profile).update(self.model,self.data,np.random.default_rng(5),robot_id="r",epoch=1,gateway_instance="s")
        self.assertEqual(one,two)
        self.assertNotEqual(one["depthSpatial"]["values"],[2.]*64)
        json.dumps(one,allow_nan=False)
        expiring = DepthCamera({**self.profile,"max_frame_age_s":.3})
        for now in (0,.2,.4):
            latest = expiring.update(self.model,self.data,self.rng,robot_id="r",epoch=1,
                gateway_instance="s",now_s=now)
        self.assertFalse(latest["frameCurrent"])
        self.assertAlmostEqual(project_depth(latest,.4,"r",1)["age_s"],.4)
        self.assertFalse(project_depth(latest,.4,"r",1)["depth_available"])

    def test_assumed_ray_pose_does_not_publish_unknown_physical_extrinsics(self):
        from gateway.neural_gait.depth import DepthCamera, project_depth
        from gateway.neural_gait.contract import spatial_features
        transform = np.eye(4)
        transform[2,3] = .25
        camera = DepthCamera({**self.profile,"latency_s":0,
            "cameraToBody":transform.tolist(),"publish_camera_to_body":False})
        measurement = camera.update(self.model,self.data,self.rng,
            robot_id="robot",epoch=2,gateway_instance="fixture")
        grid = measurement["depthSpatial"]
        np.testing.assert_allclose(grid["values"],1.75)
        self.assertIsNone(grid["cameraToBody"])
        self.assertEqual(grid["extrinsicsSource"],"unavailable")
        features = spatial_features(project_depth(measurement,0,"robot",2))
        self.assertEqual(features[-15:-3],[0.]*12)
        self.assertEqual(features[-3:],[1.,0.,0.])
        self.assertEqual(self.camera._encode()["cameraToBody"],np.eye(4).tolist())


class DepthWorkerLifecycleTests(unittest.TestCase):
    def test_new_frame_can_start_after_worker_exit_and_releases_old_pipes(self):
        real_popen = subprocess.Popen
        for fail_first in (False, True):
            with self.subTest(fail_first=fail_first):
                workers = []
                client = DepthMotion("fixture")

                def spawn(*args, **kwargs):
                    fail = fail_first and not workers
                    script = ("import json,sys\n"
                        "request=json.loads(sys.stdin.readline())\n"
                        + ("sys.exit(17)\n" if fail else
                           "print(json.dumps({'robotId':request['robot'],'frameCounter':request['counter']}),flush=True)\n"))
                    worker = real_popen([sys.executable, "-u", "-c", script],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
                    workers.append(worker)
                    return worker

                try:
                    with patch("gateway.depth_motion.subprocess.Popen", side_effect=spawn):
                        if fail_first:
                            with self.assertRaisesRegex(RuntimeError, "Depth worker exited"):
                                client.process("robot",1,1,10.,b"jpg","stamp",{})
                        else:
                            self.assertEqual(client.process("robot",1,1,10.,b"jpg","stamp",{}),
                                {"robotId":"robot","frameCounter":1})
                        workers[0].wait(timeout=3)
                        second = client.process("robot",1,2,11.,b"next jpg","next stamp",{})
                        self.assertEqual(second, {"robotId":"robot","frameCounter":2})
                        self.assertEqual(len(workers), 2, "Each independent request starts at most one worker")
                        self.assertTrue(workers[0].stdin.closed)
                        self.assertTrue(workers[0].stdout.closed)
                finally:
                    client.close()
                    for worker in workers:
                        if worker.poll() is None:
                            worker.terminate()
                        worker.wait(timeout=3)
                        worker.stdin.close()
                        worker.stdout.close()


class DepthGeometryTests(unittest.TestCase):
    def test_known_rotation_translation_with_outliers_and_mount_lever_arm(self):
        import cv2
        rng = np.random.default_rng(14)
        points = rng.uniform([-1,-.7,2.], [1,.7,4.], (100,3))
        k = np.array([[350.,0,160],[0,350.,120],[0,0,1.]])
        mount = OPTICAL_TO_FORWARD.copy(); mount[:3,3] = [.105,0,-.014]
        body = np.eye(4); body[:3,:3] = cv2.Rodrigues(np.array([.12,-.08,.3]))[0]
        for translation in ([0.,0.,0.], [.08,-.03,.01]):
            body[:3,3] = translation
            camera = np.linalg.inv(mount) @ body @ mount
            inverse = np.linalg.inv(camera)
            pixels = cv2.projectPoints(points,cv2.Rodrigues(inverse[:3,:3])[0],inverse[:3,3],k,None)[0].reshape(-1,2)
            pixels[:20] += rng.uniform(80,150,(20,2))
            t, keep, error = known_rotation_translation(points,pixels,k,inverse[:3,:3])
            np.testing.assert_allclose(t,inverse[:3,3],atol=1e-8)
            self.assertEqual(len(keep),80)
            self.assertLess(error,1e-7)
            fitted = inverse.copy(); fitted[:3,3] = t
            np.testing.assert_allclose(body_pose(np.linalg.inv(fitted),mount),body,atol=1e-8)
        with self.assertRaisesRegex(ValueError,'pose fit|unobservable'):
            known_rotation_translation(np.tile([0.,0.,2.],(20,1)),np.tile([160.,120.],(20,1)),k,np.eye(3))

    def test_frame_attitude_interpolates_source_clock_and_quaternion_sign(self):
        before = dict(boot_id=0,timestamp_us=100,available=True,fresh=True,startup=False,
                      orientation_wxyz=[1.,0,0,0])
        after = {**before,'timestamp_us':200,'orientation_wxyz':[-math.cos(.2),0,0,-math.sin(.2)]}
        value = frame_attitude([before,after],dict(frame_completed_us=150,boot_id=0))
        self.assertTrue(value['available'])
        np.testing.assert_allclose(value['orientation_wxyz'],[math.cos(.1),0,0,math.sin(.1)])
        self.assertEqual(value['bracket_us'],[100,200])
        self.assertFalse(value['exposure_alignment_verified'])
        self.assertFalse(frame_attitude([before,after],dict(frame_completed_us=201,boot_id=0))['available'])
        self.assertFalse(frame_attitude([before,after],dict(frame_completed_us=150,boot_id=1))['available'])
        self.assertFalse(frame_attitude([before,after],{})['available'])
        self.assertFalse(frame_attitude([before,{**after,'available':False}],dict(frame_completed_us=150,boot_id=0))['available'])


    def test_spatial_projection_uses_camera_freshness_identity_and_receipt_age(self):
        from gateway.neural_gait.depth import project_depth
        grid = spatial_depth(np.ones((8,8)),np.eye(3),units="estimated-metres",
            scale_source="learned-metric-estimate",intrinsics_source="model-estimated")
        measurement = dict(depthSpatial=grid,robotId="robot",epoch=2,frameCurrent=True,
            receivedAtMonotonic=10.,available=False)
        result = project_depth(measurement,10.2,"robot",2)
        self.assertTrue(result["depth_available"])
        self.assertAlmostEqual(result["age_s"],.2)
        self.assertEqual(result["depth_min_m"],1.)
        self.assertEqual(result["depthSpatial"]["units"],"estimated-metres")
        moving = dict(measurement, available=True, coordinateOrigin="body", velocity_body_m_s=[.1,0,0])
        self.assertTrue(project_depth(moving,10.2,"robot",2)["available"])
        self.assertTrue(project_depth({**moving,"depthSpatial":None},10.2,"robot",2)["available"])
        self.assertFalse(project_depth({**moving,"coordinateOrigin":"camera"},10.2,"robot",2)["available"])
        for changes in ({"robotId":"other"},{"epoch":3},{"frameCurrent":False},
                        {"receivedAtMonotonic":11.},{"receivedAtMonotonic":float("nan")},
                        {"receivedAtMonotonic":float("inf")},{"receivedAtMonotonic":None}):
            with self.subTest(changes=changes):
                self.assertFalse(project_depth({**measurement,**changes},10.2,"robot",2)["depth_available"])
                self.assertFalse(project_depth({**moving,**changes},10.2,"robot",2)["available"])

    def test_spatial_grid_keeps_optical_depth_pixels_and_missing_readings(self):
        depth = np.arange(16*24, dtype=float).reshape(16,24)+1
        depth[1,1], depth[1,4], depth[1,7], depth[1,10] = np.nan, np.inf, 0, -1
        k = np.array([[30.,0,12],[0,31.,8],[0,0,1.]])
        grid = spatial_depth(depth, k, units="estimated-metres",
            scale_source="learned-metric-estimate", intrinsics_source="model-estimated")
        self.assertEqual((grid["rows"],grid["columns"],grid["imageSize"]),(8,8,[24,16]))
        self.assertEqual(grid["samplePixels"][:5], [[1,1],[4,1],[7,1],[10,1],[13,1]])
        self.assertEqual(grid["values"][:4], [None]*4)
        self.assertEqual(grid["valid"][:5], [False]*4+[True])
        self.assertEqual(grid["values"][4], depth[1,13])
        self.assertEqual(grid["values"][-1], depth[15,22])
        np.testing.assert_array_equal(grid["cameraMatrix"], k)
        self.assertIsNone(grid["cameraToBody"])
        self.assertFalse(grid["metricAccuracyVerified"])
        self.assertEqual(grid["depthKind"],"optical-axis-z")
        json.dumps(grid, allow_nan=False)
        missing = spatial_depth(np.zeros((16,24)), k, units="metres",
            scale_source="simulation-geometry", intrinsics_source="explicit-simulation-config")
        self.assertFalse(missing["available"])
        self.assertEqual(missing["values"], [None]*64)

    def test_depth_grid_survives_odometry_failure_with_existing_frame_identity(self):
        import cv2
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = np.array([[150.,0,80],[0,150.,60],[0,0,1.]])
        estimator.depth = Mock(return_value=(np.full((120,160),2.,np.float32),k))
        jpeg = cv2.imencode('.jpg',np.ones((120,160,3),np.uint8)*100)[1].tobytes()
        request = dict(robot="robot",instance="gateway",epoch=7,counter=42,received=123.,
            timestamp="2026-10-28T10:00:00+00:00", jpeg=base64.b64encode(jpeg).decode(),
            config=settings({"mode":"moge-open3d","cameraToBody":OPTICAL_TO_FORWARD.tolist()}),
            attitude=dict(available=True,boot_id=0,frame_completed_us=1000000,orientation_wxyz=[1,0,0,0],bracket_us=[1000000,1000000]))
        with patch.object(FeatureMap,"process",side_effect=ValueError("tracking lost")):
            result = estimator.process(request)
        self.assertFalse(result["available"], "Odometry remains unavailable")
        self.assertTrue(result["depthSpatial"]["available"], "Independent depth pixels remain observations")
        self.assertEqual(result["depthSpatial"]["values"], [2.]*64)
        self.assertEqual(result["depthSpatial"]["cameraToBody"],OPTICAL_TO_FORWARD.tolist())
        self.assertEqual(result["depthSpatial"]["extrinsicsSource"],"configured-transform")
        self.assertFalse(result["depthSpatial"]["metricAccuracyVerified"])
        self.assertEqual(result["frameCounter"],42)
        self.assertEqual(result["epoch"],7)
        self.assertEqual(result["frameId"],"ainekio-camera-gateway-robot-7-42")
        self.assertEqual(result["receivedAtMonotonic"],123.)
        self.assertEqual(result["observedAt"],request["timestamp"])

    def test_cpu_recognition_cannot_hide_depth_gpu_allocation(self):
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": ""}, clear=True):
            with patch("gateway.depth_motion._LAUNCH_CUDA_VISIBLE_DEVICES", None):
                self.assertNotIn("CUDA_VISIBLE_DEVICES", worker_environment())
            with patch("gateway.depth_motion._LAUNCH_CUDA_VISIBLE_DEVICES", "2"):
                self.assertEqual(worker_environment()["CUDA_VISIBLE_DEVICES"], "2")
                os.environ["AINEKIO_DEPTH_CUDA_VISIBLE_DEVICES"] = "1"
                self.assertEqual(worker_environment()["CUDA_VISIBLE_DEVICES"], "1")
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "")

    def test_worker_selects_gpu_with_most_free_vram_and_falls_back_to_cpu(self):
        env = {}
        selected = configure_worker_cuda_visibility(env, gpu_free_mib=[(0, 499.0), (1, 1450.0)], min_free_mib=1200.0)
        self.assertEqual(selected, "cuda:1")
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "1")

        # Best-fit when both GPUs are idle: choose the smaller qualifying GPU (GPU 1)
        # so the larger primary LLM GPU (GPU 0) remains unfragmented for LLM wake-ups.
        env_both_free = {}
        selected_both = configure_worker_cuda_visibility(
            env_both_free, gpu_free_mib=[(0, 15625.0), (1, 5743.0)], min_free_mib=1200.0
        )
        self.assertEqual(selected_both, "cuda:1")
        self.assertEqual(env_both_free["CUDA_VISIBLE_DEVICES"], "1")

        # Measured fp16 MoGe-2 (~655 MiB) fits on GPU 1 when >= 700 MiB is free.
        env_default = {}
        self.assertEqual(
            configure_worker_cuda_visibility(env_default, gpu_free_mib=[(0, 185.0), (1, 813.0)]),
            "cuda:1",
        )
        self.assertEqual(env_default["CUDA_VISIBLE_DEVICES"], "1")

        # When all GPUs are below threshold, fall back cleanly to CPU.
        env_low = {}
        selected_low = configure_worker_cuda_visibility(env_low, gpu_free_mib=[(0, 499.0), (1, 900.0)], min_free_mib=1200.0)
        self.assertEqual(selected_low, "cpu")
        self.assertEqual(env_low["CUDA_VISIBLE_DEVICES"], "")

        # Respect explicit operator subset / CPU override.
        env_subset = {"CUDA_VISIBLE_DEVICES": "0"}
        self.assertEqual(
            configure_worker_cuda_visibility(env_subset, gpu_free_mib=[(0, 499.0), (1, 4000.0)], min_free_mib=1200.0),
            "cpu",
        )
        env_cpu = {"AINEKIO_DEPTH_DEVICE": "cpu"}
        self.assertEqual(configure_worker_cuda_visibility(env_cpu, gpu_free_mib=[(0, 16000.0)]), "cpu")
        self.assertEqual(env_cpu["CUDA_VISIBLE_DEVICES"], "")

    def test_estimator_depth_falls_back_to_cpu_on_runtime_cuda_oom(self):
        import torch
        estimator = object.__new__(Estimator)
        estimator.torch = torch
        estimator.device = torch.device("cuda:0")
        estimator.device_label = "cuda:1"
        estimator.model = SimpleNamespace(load_device=torch.device("cuda:0"), dtype=torch.float16, patcher=SimpleNamespace(load_device=torch.device("cuda:0"), offload_device=torch.device("cpu")), model=Mock())
        expected = (np.ones((8, 8), dtype=np.float32), np.eye(3))
        calls = []
        def fake_run(rgb, level, intrinsics):
            calls.append(estimator.device.type)
            if len(calls) == 1:
                raise RuntimeError("CUDA error: out of memory")
            return expected
        estimator._run_depth_pass = fake_run
        out = estimator.depth(np.zeros((8, 8, 3), dtype=np.uint8), 0, None)
        self.assertEqual(calls, ["cuda", "cpu"])
        self.assertEqual(estimator.device.type, "cpu")
        self.assertEqual(estimator.device_label, "cpu")
        self.assertIs(out, expected)
        estimator.model.model.to.assert_called_once_with(device=torch.device("cpu"), dtype=torch.float32)

    def test_forward_backward_and_turn_signs(self):
        for forward in (.3, -.3):
            # Static world points move toward the camera when it advances.
            world_points_to_current = np.eye(4)
            world_points_to_current[2, 3] = -forward
            p = camera_position(np.linalg.inv(world_points_to_current))
            self.assertAlmostEqual(p["xMetres"], forward)
            self.assertAlmostEqual(p["yMetres"], 0)
        for angle in (.2, -.2):
            body = np.eye(4)
            body[:2, :2] = [[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]]
            camera = np.linalg.inv(OPTICAL_TO_FORWARD) @ body @ OPTICAL_TO_FORWARD
            p = camera_position(camera)
            self.assertAlmostEqual(p["headingDegrees"], math.degrees(angle))

    def test_measured_lever_arm_does_not_turn_into_false_body_travel(self):
        mounting = OPTICAL_TO_FORWARD.copy()
        mounting[:3, 3] = [.08, .02, .04]
        body = np.eye(4)
        body[:2, :2] = [[0, -1], [1, 0]]
        camera = np.linalg.inv(mounting) @ body @ mounting
        p = camera_position(camera, mounting)
        np.testing.assert_allclose([p["xMetres"], p["yMetres"], p["zMetres"]], 0, atol=1e-10)
        self.assertAlmostEqual(p["headingDegrees"], 90)
        self.assertNotAlmostEqual(camera_position(camera)["xMetres"], 0)

    def test_pose_velocity_and_turn_use_the_body_origin(self):
        mounting = OPTICAL_TO_FORWARD.copy()
        mounting[:3, 3] = [.105, 0., -.014]
        body = np.eye(4)
        body[:2, :2] = [[0, -1], [1, 0]]
        camera = np.linalg.inv(mounting) @ body @ mounting
        motion = pose_motion(np.eye(4), body_pose(camera, mounting), 2.)
        np.testing.assert_allclose(motion["velocity_body_m_s"], 0., atol=1e-10)
        self.assertAlmostEqual(motion["yaw_rate_rad_s"], math.pi/4)
        body[:3, 3] = [.1, .2, 0.]
        motion = pose_motion(np.eye(4), body, 2.)
        np.testing.assert_allclose(motion["velocity_body_m_s"], [.1, -.05, 0.])
        self.assertAlmostEqual(motion["travelled_m"], math.hypot(.1,.2))

    def test_v2_body_applies_default_camera_lever_arm_eliminating_pure_yaw_parallax(self):
        import cv2
        from gateway.depth_motion_worker import V2_CAMERA_TO_BODY
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = np.array([[150., 0, 80], [0, 150, 60], [0, 0, 1.]])
        estimator.depth = Mock(return_value=(np.ones((120, 160), np.float32), k))
        jpeg_b64 = base64.b64encode(cv2.imencode(".jpg", np.ones((120, 160, 3), np.uint8) * 120)[1].tobytes()).decode()
        # Pure 90 deg CCW body yaw around body origin: camera arcs by V2 lever arm in world frame
        body_turn = np.eye(4)
        body_turn[:2, :2] = [[0.0, -1.0], [1.0, 0.0]]
        cam_pose = np.linalg.inv(V2_CAMERA_TO_BODY) @ body_turn @ V2_CAMERA_TO_BODY
        cfg_no_explicit = settings({"mode": "moge-open3d"})
        q_yaw90 = [math.cos(math.pi / 4), 0.0, 0.0, math.sin(math.pi / 4)]
        with patch.object(FeatureMap, "process", side_effect=[(np.eye(4), {}), (cam_pose, {})]):
            first = estimator.process({
                "robot": "ainekio-p4-e6ebe5", "instance": "gw", "epoch": 1, "counter": 1,
                "received": 1.0, "timestamp": "t0", "jpeg": jpeg_b64, "config": cfg_no_explicit,
                "attitude": {"available": True, "boot_id": 1, "frame_completed_us": 1_000_000, "orientation_wxyz": [1, 0, 0, 0]},
            })
            turned = estimator.process({
                "robot": "ainekio-p4-e6ebe5", "instance": "gw", "epoch": 1, "counter": 2,
                "received": 2.0, "timestamp": "t1", "jpeg": jpeg_b64, "config": cfg_no_explicit,
                "attitude": {"available": True, "boot_id": 1, "frame_completed_us": 2_000_000, "orientation_wxyz": q_yaw90},
            })
        self.assertTrue(first["available"] and turned["available"])
        self.assertEqual(turned["mounting"], "v2-cad-default")
        self.assertEqual(turned["coordinateOrigin"], "body")
        self.assertAlmostEqual(turned["path_length_m"], 0.0, places=9)
        self.assertAlmostEqual(turned["position"]["xMetres"], 0.0, places=9)
        self.assertAlmostEqual(turned["position"]["yMetres"], 0.0, places=9)
        self.assertAlmostEqual(turned["position"]["headingDegrees"], 90.0, places=6)

    def test_settings_preserve_optional_measured_transform(self):
        self.assertEqual(settings({})["mode"], "ground-plane")
        self.assertIsNone(settings({"mode": "moge-open3d"})["cameraToBody"])
        self.assertEqual(settings({"cameraToBody": OPTICAL_TO_FORWARD.tolist()})["cameraToBody"],
                         OPTICAL_TO_FORWARD.tolist())
        for invalid in ({"mode": "automatic-fallback"}, {"resolution_level": 10},
                        {"cameraToBody": np.zeros((4, 4)).tolist()}):
            with self.assertRaises(ValueError):
                settings(invalid)

    def test_landmarks_track_translation_despite_changing_predicted_depth(self):
        import cv2
        rng = np.random.default_rng(4)
        texture = cv2.GaussianBlur(rng.integers(0, 256, (240, 320, 3), dtype=np.uint8), (3, 3), 0)
        k = np.array([[300., 0, 160], [0, 300, 120], [0, 0, 1]])
        tracker = FeatureMap()
        for shift, scale in ((0,1.), (0,1.7), (6,.6), (12,2.)):
            target = cv2.warpAffine(texture, np.array([[1., 0, -shift], [0, 1, 0]]), (320, 240))
            pose, quality = tracker.process(target, np.full((240,320),scale,np.float32), k, np.eye(3))
            position = camera_position(pose)
            self.assertAlmostEqual(position["yMetres"], -shift/300., delta=.001)
            self.assertAlmostEqual(position["xMetres"], 0., delta=.001)
            self.assertAlmostEqual(position["headingDegrees"], 0., delta=.1)

    def test_featureless_frame_cannot_report_zero_motion(self):
        with self.assertRaisesRegex(ValueError, "Insufficient image features"):
            FeatureMap().process(np.zeros((120,160,3),np.uint8), np.ones((120,160)), np.eye(3), np.eye(3))

    def test_missing_capture_attitude_preserves_depth_without_free_pose_fallback(self):
        import cv2
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = np.array([[150.,0,80],[0,150.,60],[0,0,1.]])
        estimator.depth = Mock(return_value=(np.ones((120,160),np.float32),k))
        jpeg=cv2.imencode('.jpg',np.ones((120,160,3),np.uint8)*100)[1].tobytes()
        request=dict(robot="robot",instance="gateway",epoch=1,counter=1,received=1.,timestamp="now",
            jpeg=base64.b64encode(jpeg).decode(),config=settings({"mode":"moge-open3d","cameraToBody":OPTICAL_TO_FORWARD.tolist()}))
        with patch.object(FeatureMap,"process") as process:
            result=estimator.process(request)
        process.assert_not_called()
        self.assertFalse(result['available'])
        self.assertIsNone(result['position'])
        self.assertIsNone(result['path_length_m'])
        self.assertTrue(result['depthSpatial']['available'])

    def test_reconnection_resets_position_but_preserves_unchanged_optics(self):
        import cv2
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = np.array([[150.,0,80],[0,150,60],[0,0,1.]])
        estimator.depth = Mock(return_value=(np.ones((120,160),np.float32),k))
        jpeg=cv2.imencode('.jpg',np.ones((120,160,3),np.uint8)*100)[1].tobytes()
        request=dict(robot="robot",instance="gateway",epoch=1,counter=1,received=1.,timestamp="now",
                     jpeg=base64.b64encode(jpeg).decode(),config=settings({"mode":"moge-open3d","cameraToBody":OPTICAL_TO_FORWARD.tolist()}),
                     attitude=dict(available=True,boot_id=0,frame_completed_us=1000000,orientation_wxyz=[1,0,0,0],bracket_us=[1000000,1000000]))
        with patch.object(FeatureMap,"process",return_value=(np.eye(4),{})):
            first=estimator.process(request)
            resumed=estimator.process({**request,"epoch":2})
            np.testing.assert_array_equal(estimator.depth.call_args.args[2],k)
            self.assertNotEqual(first["referenceId"],resumed["referenceId"])
            self.assertEqual(first["calibrationId"],resumed["calibrationId"])
            estimator.process({**request,"epoch":3,"config":settings({"mode":"moge-open3d","resolution_level":1})})
            self.assertIsNone(estimator.depth.call_args.args[2])
            # The preview returns after a still frame/source-mode change.
            estimator.depth.return_value=(np.ones((120,160),np.float32),k*2)
            returned=estimator.process({**request,"epoch":3})
            np.testing.assert_array_equal(estimator.depth.call_args.args[2],k)
            self.assertEqual(first["calibrationId"],returned["calibrationId"])
            estimator.states.pop("robot")  # Reference reset retains optics.
            reset=estimator.process({**request,"epoch":4})
            self.assertEqual(first["calibrationId"],reset["calibrationId"])

    def test_lost_tracking_references_next_image_without_fabricating_gap_distance(self):
        import cv2
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = np.array([[150.,0,80],[0,150,60],[0,0,1.]])
        estimator.depth = Mock(return_value=(np.ones((120,160),np.float32),k))
        jpeg = cv2.imencode('.jpg',np.ones((120,160,3),np.uint8)*100)[1].tobytes()
        request = dict(robot="robot",instance="gateway",epoch=1,counter=1,received=1.,timestamp="now",
                       jpeg=base64.b64encode(jpeg).decode(),config=settings({"mode":"moge-open3d","cameraToBody":OPTICAL_TO_FORWARD.tolist()}),
                     attitude=dict(available=True,boot_id=0,frame_completed_us=1000000,orientation_wxyz=[1,0,0,0],bracket_us=[1000000,1000000]))
        quality = dict(matches=30, inliers=28, reprojectionPixels=.4)
        pose=np.eye(4);pose[2,3]=.02
        fits=[(np.eye(4),quality), ValueError("Camera landmark pose fit failed"),
              (np.eye(4),quality), (pose,quality)]
        with patch.object(FeatureMap,"process",side_effect=fits):
            first = estimator.process(request)
            lost = estimator.process({**request,"counter":2})
            resumed=estimator.process({**request,"counter":3})
        self.assertFalse(lost["available"])
        self.assertIsNone(lost["position"])
        self.assertNotEqual(lost["referenceId"],first["referenceId"])
        self.assertEqual(lost["calibrationId"],first["calibrationId"])
        self.assertTrue(resumed["available"])
        self.assertEqual(resumed["referenceId"],lost["referenceId"])
        self.assertEqual(resumed["calibrationId"],first["calibrationId"])
        self.assertAlmostEqual(resumed["position"]["xMetres"],.02)

    def test_selected_ground_contact_range_and_optical_flow_tracking(self):
        import cv2
        rng = np.random.default_rng(9)
        texture = cv2.GaussianBlur(rng.integers(0, 256, (120, 160, 3), dtype=np.uint8), (3, 3), 0)
        shifted = cv2.warpAffine(texture, np.array([[1., 0, 8.], [0, 1, 0]]), (160, 120))
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-model"
        k = np.array([[160., 0, 80.], [0, 160., 60.], [0, 0, 1.]])
        depth_map = np.full((120, 160), 1.5, np.float32)
        estimator.depth = Mock(return_value=(depth_map, k))
        encode = lambda img: base64.b64encode(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 98])[1].tobytes()).decode()
        base_req = dict(robot="robot", instance="gateway", epoch=1, counter=10, received=5.,
                        timestamp="2026-11-07T10:00:00+00:00", jpeg=encode(texture),
                        config=settings({"mode": "moge-open3d", "cameraToBody": OPTICAL_TO_FORWARD.tolist()}))
        first = estimator.process(base_req)
        ranged = estimator.range({"frameId": first["frameId"], "point": {"x": 0.5, "y": 0.5}, "instance": "gateway"})
        self.assertTrue(ranged["available"])
        self.assertEqual(ranged["source"], "selected-ground-contact-moge2-depth")
        self.assertAlmostEqual(ranged["rangeMetres"], 1.5, places=3)
        self.assertAlmostEqual(ranged["horizontalOffset"], 0.0, places=3)
        self.assertEqual(ranged["referenceFrameId"], first["frameId"])
        self.assertEqual(ranged["referencePoint"], {"x": 0.5, "y": 0.5})
        second = estimator.process({**base_req, "counter": 11, "received": 5.2, "jpeg": encode(shifted)})
        tracked = estimator.range({"frameId": first["frameId"], "point": {"x": 0.5, "y": 0.5}, "instance": "gateway"})
        self.assertTrue(tracked["available"])
        self.assertEqual(tracked["frameId"], second["frameId"])
        self.assertEqual(tracked["referenceFrameId"], first["frameId"])
        self.assertEqual(tracked["referencePoint"], {"x": 0.5, "y": 0.5})
        self.assertLess(tracked["horizontalOffset"], -0.03)
        # A small 5x5 specular corruption at the exact center pixel does not drop the 9-point patch,
        # whereas a completely blank frame fails forward-backward consistency cleanly.
        corrupted = shifted.copy()
        corrupted[58:63, 86:91] = 255
        third = estimator.process({**base_req, "counter": 12, "received": 5.4, "jpeg": encode(corrupted)})
        survived = estimator.range({"frameId": first["frameId"], "point": {"x": 0.5, "y": 0.5}, "instance": "gateway"})
        self.assertTrue(survived["available"])
        self.assertEqual(survived["frameId"], third["frameId"])
        blank = np.zeros_like(shifted)
        estimator.process({**base_req, "counter": 13, "received": 5.6, "jpeg": encode(blank)})
        lost_blank = estimator.range({"frameId": first["frameId"], "point": {"x": 0.5, "y": 0.5}, "instance": "gateway"})
        self.assertFalse(lost_blank["available"])


class DepthIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = SimpleNamespace(instance_id="test", subscribe_frames=Mock(),
            unsubscribe_frames=Mock(), clock=lambda: 10.,
            configure_camera_attitude_history=Mock(), camera_frame_attitude=Mock(return_value={"available":False,"reason":"fixture has no timed attitude"}),
            status=lambda: {"robots": {"robot": {"epoch": 1, "connection_state": "online"}}},
            _publish_event=AsyncMock())
        self.camera = CameraFramePlugin(self.gateway, None)
        self.addAsyncCleanup(self.camera.aclose)

    async def test_metric_frame_owns_source_attitude_before_worker_runs(self):
        self.camera._depth_settings['robot'] = settings({'mode':'moge-open3d'})
        self.camera._metric_consumers['fixture'] = 'robot'
        original = dict(available=True,boot_id=0,frame_completed_us=150,
                        bracket_us=[100,200],orientation_wxyz=[1,0,0,0])
        self.gateway.camera_frame_attitude.return_value = original
        frame = _CameraInput('robot',1,7,10.,b'jpg',camera_metadata=dict(boot_id=0,frame_completed_us=150))
        captured = []
        def process(item, stamp):
            captured.append(item.attitude)
            return dict(available=False,robotId='robot',epoch=1,reason='fixture')
        self.camera._process_metric = process
        self.camera._queue_metric(frame,'2026-11-04T00:00:00+00:00')
        self.gateway.camera_frame_attitude.return_value = dict(available=False,reason='history pruned')
        await self.camera._metric_queue.join()
        self.gateway.camera_frame_attitude.assert_called_once_with('robot',1,frame.camera_metadata)
        self.assertEqual(captured,[original])

    async def test_each_body_keeps_its_requested_measurement_while_latest_frames_replace_only_that_body(self):
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE
        robots = {name:{"epoch":1, "connection_state":"online"} for name in ("robot", "other", "third")}
        self.gateway.status = lambda: {"robots":robots}
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        processed = []

        def process(frame, timestamp):
            processed.append((frame.robot_id, frame.counter))
            if frame.robot_id == "robot":
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(3):
                    raise AssertionError("Fixture depth inference was not released")
            return {"available":True, "robotId":frame.robot_id, "epoch":frame.epoch,
                "frameCounter":frame.counter, "receivedAtMonotonic":frame.received_at}

        self.camera._process_metric = process
        for robot in robots:
            await self.camera._handle_frame({"frame_type":CAMERA_JPEG_FRAME_TYPE,
                "robot_id":robot, "epoch":1, "counter":1, "received_at":10., "payload":b"jpg"})
        pending = [asyncio.create_task(self.camera.depth_demand("robot", "nav-robot", True))]
        try:
            await asyncio.wait_for(entered.wait(), 1)
            for robot in ("other", "third"):
                pending.append(asyncio.create_task(self.camera.depth_demand(robot, "nav-"+robot, True)))
                await asyncio.sleep(0)
            await self.camera._handle_frame({"frame_type":CAMERA_JPEG_FRAME_TYPE,
                "robot_id":"other", "epoch":1, "counter":2, "received_at":10., "payload":b"new jpg"})
            release.set()
            await asyncio.wait_for(self.camera._metric_queue.join(), 1)
            for robot in robots:
                self.assertNotIn(robot, self.camera._metric_ready,
                    "A body's requested measurement cannot vanish behind another body's frame")
            results = await asyncio.gather(*pending)
            self.assertEqual([result["measurement"]["robotId"] for result in results], list(robots))
            self.assertEqual(results[1]["measurement"]["frameCounter"], 2)
            self.assertCountEqual(processed, [("robot",1), ("other",2), ("third",1)])
        finally:
            release.set()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def test_explicit_source_selection_and_model_release_without_commands(self):
        ground = Mock()
        ground.process.return_value = {"source": "ground"}
        self.camera._ground_plane = ground
        frame = _CameraInput("robot", 1, 1, 10., b"jpg")
        self.assertEqual(self.camera._process_metric(frame, "stamp"), {"source": "ground"})
        depth = Mock()
        depth.process.return_value = {"source": "depth"}
        self.camera._depth_motion = depth
        self.camera._metric_consumers["navigation"] = "robot"
        await self.camera.configure_depth("robot", {"mode": "moge-open3d"})
        self.assertEqual(self.camera._process_metric(frame, "stamp"), {"source": "depth"})
        self.assertEqual(ground.process.call_count, 1)
        await self.camera.configure_depth("other", {"mode": "moge-open3d"})
        self.camera._metric_consumers["other-navigation"] = "other"
        await self.camera.configure_depth("robot", {"mode": "ground-plane"})
        depth.close.assert_not_called()  # Other robot still uses the model.
        await self.camera.configure_depth("other", {"mode": "ground-plane"})
        depth.close.assert_called_once()
        self.assertIsNone(self.camera._depth_motion)

    async def test_depth_errors_are_reported_not_replaced_by_other_source(self):
        self.camera._metric_consumers["navigation"] = "robot"
        self.camera._depth_settings["robot"] = settings({"mode": "moge-open3d"})
        self.camera._depth_motion = Mock()
        self.camera._depth_motion.process.side_effect = ValueError("No image correspondences")
        self.camera._ground_plane = Mock()
        self.camera._metric_queue.put_nowait((_CameraInput("robot", 1, 1, 10., b"jpg"),
                                               "2026-10-20T00:00:00+00:00"))
        self.camera._metric_worker = asyncio.create_task(self.camera._run_metrics())
        await self.camera._metric_queue.join()
        self.camera._ground_plane.process.assert_not_called()
        m = self.camera.locomotion_measurement("robot")
        self.assertFalse(m["available"])
        # Original diagnostic must remain visible to the operator.
        self.assertEqual(self.camera._metric_latest["robot"]["reason"], "No image correspondences")

    async def test_save_depth_preserves_other_settings(self):
        with tempfile.TemporaryDirectory() as root:
            server = object.__new__(DashboardHttpServer)
            server.control_settings_path = Path(root)/"settings.json"
            server.control_settings = {"recognition": False, "cameras": {"other": {"on": True}}}
            server.camera_recognition = self.camera
            await server.depth_motion("robot", {"mode": "moge-open3d"})
            saved = json.loads(server.control_settings_path.read_text())
            self.assertEqual(saved["cameras"], {"other": {"on": True}})
            self.assertFalse(saved["recognition"])
            self.assertEqual(saved["depth_motion"]["robot"]["mode"], "moge-open3d")

    async def test_receipt_time_stays_original_and_preview_is_not_logged_in_events(self):
        self.camera._metric_consumers["navigation"] = "robot"
        self.camera._process_metric = Mock(return_value={
            "available": True, "robotId": "robot", "epoch": 1, "receivedAtMonotonic": 10.,
            "scaleSource": "learned-metric-estimate", "depthPreview": "png"})
        self.camera._metric_queue.put_nowait((_CameraInput("robot", 1, 1, 10., b"jpg"),
                                               "2026-10-20T00:00:00+00:00"))
        self.camera._metric_worker = asyncio.create_task(self.camera._run_metrics())
        await self.camera._metric_queue.join()
        event = self.gateway._publish_event.await_args.args[0]["measurement"]
        self.assertNotIn("depthPreview", event)
        self.assertEqual(event["receivedAtMonotonic"], 10.)
        self.assertEqual(event["scaleSource"], "learned-metric-estimate")
        self.assertEqual(self.camera.locomotion_measurement("robot")["depthPreview"], "png")
        self.gateway.clock = lambda: 12.
        self.assertFalse(self.camera.locomotion_measurement("robot")["available"])

    async def test_idle_camera_does_not_process_depth_and_consumers_share_one_lifetime(self):
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE
        self.camera._depth_settings["robot"] = settings({"mode": "moge-open3d"})
        self.camera._process_metric = Mock(return_value={"available": True, "robotId": "robot", "epoch": 1,
            "receivedAtMonotonic": 10., "source": "fixture", "observedAt": "2026-10-22T00:00:00+00:00"})
        frame = {"frame_type": CAMERA_JPEG_FRAME_TYPE, "robot_id": "robot", "epoch": 1,
            "counter": 1, "received_at": 10., "payload": b"jpg"}
        await self.camera._handle_frame(frame)
        self.camera._process_metric.assert_not_called()
        self.assertIsNone(self.camera._metric_worker)
        self.assertTrue(self.camera.camera_measurement("robot")["available"])
        depth = Mock()
        self.camera._depth_motion = depth
        first = await self.camera.depth_demand("robot", "task-a", True)
        self.assertTrue(first["measurement"]["available"])
        await self.camera.depth_demand("robot", "task-b", True)
        self.assertEqual(self.camera._process_metric.call_count, 1)
        await self.camera.depth_demand("robot", "task-a", False)
        depth.close.assert_not_called()
        await self.camera.depth_demand("robot", "task-b", False)
        depth.close.assert_called_once()
        self.assertIsNone(self.camera._depth_motion)
        self.assertFalse(self.camera.locomotion_measurement("robot")["available"])
        await self.camera._handle_frame({**frame, "counter": 2})
        self.assertEqual(self.camera._process_metric.call_count, 1)
        await self.camera.depth_demand("robot", "task-c", True)
        self.assertEqual(self.camera._process_metric.call_count, 2, "new demand starts a fresh measurement")
        await self.camera.depth_demand("robot", "task-c", False)

    async def test_dashboard_sample_releases_its_consumer_even_if_measurement_fails(self):
        server = object.__new__(DashboardHttpServer)
        server.camera_recognition = SimpleNamespace(depth_demand=AsyncMock(side_effect=[ValueError("measurement failed"), {"enabled": False}]))
        with self.assertRaisesRegex(ValueError, "measurement failed"):
            await server.depth_motion("robot", {"operation": "sample"})
        calls = server.camera_recognition.depth_demand.await_args_list
        self.assertEqual(calls[0].args[1], calls[1].args[1])
        self.assertEqual([call.args[2] for call in calls], [True, False])

    async def test_body_disconnect_during_first_measurement_finishes_the_read(self):
        self.camera._metric_frames["robot"] = (_CameraInput("robot", 1, 1, 10., b"jpg"),
            "2026-10-22T00:00:00+00:00")
        def process(*args, **kwargs):
            self.gateway.status = lambda: {"robots": {}}
            return {"available": True, "robotId": "robot", "epoch": 1}
        self.camera._process_metric = process
        result = await self.camera.depth_demand("robot", "navigation", True)
        self.assertFalse(result["measurement"]["available"])
        self.assertIn("disconnected", result["measurement"]["reason"])
        self.assertNotIn("robot", self.camera._metric_ready)
        self.assertNotIn("robot", self.camera._metric_latest)
        await self.camera.depth_demand("robot", "navigation", False)


    async def held_depth(self, *, fail_first=False):
        entered, release = asyncio.Event(), threading.Event()
        self.addCleanup(release.set)
        loop = asyncio.get_running_loop()
        calls = 0
        def process(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(10):
                    raise AssertionError("Test did not release depth inference")
                if fail_first:
                    raise ValueError("Old depth generation failed")
            return {"available": True, "robotId": "robot", "epoch": 1,
                "receivedAtMonotonic": 10., "referenceId": f"reference-{calls}"}
        depth = Mock(process=Mock(side_effect=process))
        self.camera._depth_motion = depth
        self.camera._depth_settings["robot"] = settings({"mode": "moge-open3d"})
        self.camera._metric_frames["robot"] = (_CameraInput("robot", 1, 1, 10., b"jpg"),
            "2026-10-22T00:00:00+00:00")
        result = await self.camera.depth_demand("robot", "recorder", True, wait_for_measurement=False)
        self.assertFalse(result["measurement"]["available"])
        await asyncio.wait_for(entered.wait(), 1)
        return depth, release

    async def test_cancelled_release_still_unloads_after_inflight_inference(self):
        depth, finish_inference = await self.held_depth()
        release = asyncio.create_task(self.camera.depth_demand("robot", "recorder", False))
        await asyncio.sleep(0)
        self.assertFalse(self.camera._metric_consumers)
        self.assertFalse(release.done())
        release.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await release
        depth.close.assert_not_called()
        finish_inference.set()
        await self.camera._metric_queue.join()
        await asyncio.get_running_loop().run_in_executor(self.camera._metric_executor, lambda: None)
        depth.close.assert_called_once()
        self.assertIsNone(self.camera._depth_motion)
        self.assertNotIn("robot", self.camera._metric_latest)

    async def test_old_failed_inference_does_not_resolve_new_navigation_read(self):
        depth, finish_inference = await self.held_depth(fail_first=True)
        await self.camera.depth_demand("robot", "recorder", False, wait_for_measurement=False)
        navigation = asyncio.create_task(self.camera.depth_demand("robot", "navigation", True))
        await asyncio.sleep(0)
        self.assertIn("robot", self.camera._metric_ready)
        with self.assertLogs("gateway.plugins", level="WARNING"):
            finish_inference.set()
            result = await asyncio.wait_for(navigation, 1)
        self.assertTrue(result["measurement"]["available"])
        self.assertEqual(result["measurement"]["referenceId"], "reference-2")
        depth.reset.assert_called_once_with("robot")
        depth.close.assert_not_called()
        self.assertEqual(self.camera._metric_consumers, {"navigation": "robot"})
        await self.camera.depth_demand("robot", "navigation", False)
        depth.close.assert_called_once()

    async def test_passive_release_reports_cleanup_failure(self):
        self.camera._metric_consumers["recorder"] = "robot"
        depth = self.camera._depth_motion = Mock()
        depth.close.side_effect = RuntimeError("Depth unload failed")
        try:
            with self.assertLogs("gateway.plugins", level="ERROR") as observed:
                result = await self.camera.depth_demand("robot", "recorder", False, wait_for_measurement=False)
                await asyncio.get_running_loop().run_in_executor(self.camera._metric_executor, lambda: None)
            self.assertEqual(result, {"enabled": False})
            self.assertFalse(self.camera._metric_consumers)
            self.assertIn("Depth unload failed", observed.output[0])
        finally:
            depth.close.side_effect = None

    async def test_selected_ground_range_routes_to_moge_depth_when_configured(self):
        self.camera._depth_settings["robot"] = settings({"mode": "moge-open3d"})
        self.camera._metric_latest["robot"] = {
            "available": False, "robotId": "robot", "epoch": 1, "receivedAtMonotonic": 10.,
            "frameId": "ainekio-camera-test-robot-1-5",
            "expiresAt": "2026-11-07T10:00:05+00:00",
            "depthSpatial": {"available": True},
        }
        depth = Mock()
        depth.range.return_value = {
            "available": True, "robotId": "robot", "epoch": 1,
            "frameId": "ainekio-camera-test-robot-1-5",
            "referenceFrameId": "ainekio-camera-test-robot-1-5",
            "groundContact": {"x": 0.4, "y": 0.6},
            "referencePoint": {"x": 0.4, "y": 0.6},
            "horizontalOffset": 0.1, "rangeMetres": 0.85,
        }
        self.camera._depth_motion = depth
        ranged = await self.camera.selected_ground_range(
            "ainekio-camera-test-robot-1-5", {"x": 0.4, "y": 0.6})
        self.assertTrue(ranged["available"])
        self.assertEqual(ranged["rangeMetres"], 0.85)
        self.assertEqual(ranged["horizontalOffset"], 0.1)
        self.assertEqual(ranged["expiresAt"], "2026-11-07T10:00:05+00:00")
        depth.range.assert_called_once_with("ainekio-camera-test-robot-1-5", {"x": 0.4, "y": 0.6}, None)

    async def test_depth_demand_recovers_from_epoch_reconnect_and_pre_demand_warmup(self):
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE
        self.camera._depth_settings["robot"] = settings({"mode": "moge-open3d"})
        entered_first, release_first = asyncio.Event(), threading.Event()
        entered_second, release_second = asyncio.Event(), threading.Event()
        self.addCleanup(release_first.set)
        self.addCleanup(release_second.set)
        loop = asyncio.get_running_loop()
        seen = []

        def process(frame, timestamp):
            seen.append((frame.epoch, frame.counter))
            if (frame.epoch, frame.counter) == (1, 1):
                loop.call_soon_threadsafe(entered_first.set)
                if not release_first.wait(3):
                    raise AssertionError("First depth inference was not released")
                return {"available": False, "robotId": "robot", "epoch": 1,
                        "receivedAtMonotonic": frame.received_at,
                        "reason": "Camera frame has no capture-aligned IMU attitude"}
            if (frame.epoch, frame.counter) == (1, 2):
                loop.call_soon_threadsafe(entered_second.set)
                if not release_second.wait(3):
                    raise AssertionError("Second depth inference was not released")
                return {"available": True, "robotId": "robot", "epoch": 1,
                        "receivedAtMonotonic": frame.received_at}
            return {"available": True, "robotId": "robot", "epoch": frame.epoch,
                    "frameCounter": frame.counter, "receivedAtMonotonic": frame.received_at}

        self.camera._process_metric = process
        await self.camera._handle_frame({"frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "robot", "epoch": 1, "counter": 1, "received_at": 10., "payload": b"jpg-1"})
        demand = asyncio.create_task(self.camera.depth_demand("robot", "navigation", True))
        await asyncio.wait_for(entered_first.wait(), 1)
        self.gateway.clock = lambda: 10.5
        await self.camera._handle_frame({"frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "robot", "epoch": 1, "counter": 2, "received_at": 10.5, "payload": b"jpg-2"})
        release_first.set()
        await asyncio.wait_for(entered_second.wait(), 1)
        self.gateway.clock = lambda: 11.
        self.gateway.status = lambda: {"robots": {"robot": {"epoch": 2, "connection_state": "online"}}}
        await self.camera._handle_frame({"frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "robot", "epoch": 2, "counter": 1, "received_at": 11., "payload": b"jpg-epoch2"})
        release_second.set()
        result = await asyncio.wait_for(demand, 1)
        self.assertTrue(result["measurement"]["available"])
        self.assertEqual(result["measurement"]["epoch"], 2)
        self.assertEqual(seen, [(1, 1), (1, 2), (2, 1)])
        await self.camera.depth_demand("robot", "navigation", False)

    async def test_depth_demand_bounds_expired_inference_retries_on_slow_cpu_fallback(self):
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE
        self.camera._depth_settings["robot"] = settings({"mode": "moge-open3d"})
        clock = [10.0]
        self.gateway.clock = lambda: clock[0]
        entered = [threading.Event(), threading.Event()]
        release = [threading.Event(), threading.Event()]
        self.addCleanup(release[0].set)
        self.addCleanup(release[1].set)
        calls = []

        def slow_process(frame, timestamp):
            idx = len(calls)
            calls.append(frame.counter)
            if idx < 2:
                entered[idx].set()
                release[idx].wait(2.0)
            # Simulate inference slower than max_frame_age_s (e.g. CPU fallback).
            clock[0] += self.camera.max_frame_age_s + 2.0
            return {
                "available": True,
                "robotId": "robot",
                "epoch": frame.epoch,
                "frameCounter": frame.counter,
                "receivedAtMonotonic": frame.received_at,
            }

        self.camera._process_metric = slow_process
        await self.camera._handle_frame({"frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "robot", "epoch": 1, "counter": 1, "received_at": 10.0, "payload": b"jpg-1"})
        demand = asyncio.create_task(self.camera.depth_demand("robot", "navigation", True))
        await asyncio.to_thread(entered[0].wait, 2.0)
        # Fresh frame arrives while frame 1 is in slow inference (cold-start retry).
        await self.camera._handle_frame({"frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "robot", "epoch": 1, "counter": 2, "received_at": clock[0] + self.camera.max_frame_age_s + 2.0, "payload": b"jpg-2"})
        release[0].set()
        await asyncio.to_thread(entered[1].wait, 2.0)
        # Another fresh frame arrives while retry frame 2 is also slow — must NOT livelock.
        await self.camera._handle_frame({"frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "robot", "epoch": 1, "counter": 3, "received_at": clock[0] + self.camera.max_frame_age_s + 2.0, "payload": b"jpg-3"})
        release[1].set()
        result = await asyncio.wait_for(demand, 2.0)
        self.assertTrue(result["measurement"]["available"])
        self.assertEqual(result["measurement"]["frameCounter"], 2)
        await self.camera.depth_demand("robot", "navigation", False)

    async def test_virtual_capture_without_demand_stays_idle_and_virtual_ground_range_bridges_retained_analysis(self):
        import cv2
        from gateway.perception import RecognitionResult
        from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE

        self.gateway.status = lambda: {
            "robots": {
                "ainekio-v2-sim": {
                    "epoch": 2,
                    "connection_state": "online",
                    "virtual": True,
                    "model": "v2-12servo",
                }
            }
        }
        self.camera.consume = lambda _jpeg: RecognitionResult("owlv2", "fixture", "1 detection", (), (), "q-duck")
        self.camera.enabled = True

        # Create a textured 960P frame (frame 10) and a slightly shifted VGA preview frame (frame 12)
        base_vga = np.zeros((480, 640, 3), dtype=np.uint8)
        cv2.rectangle(base_vga, (280, 220), (340, 280), (255, 255, 255), -1)
        still_960p = cv2.resize(base_vga, (1280, 960), interpolation=cv2.INTER_LINEAR)
        shifted_vga = cv2.warpAffine(base_vga, np.array([[1.0, 0.0, 6.0], [0.0, 1.0, 4.0]]), (640, 480))
        jpeg_960p = cv2.imencode(".jpg", still_960p, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()
        jpeg_vga = cv2.imencode(".jpg", shifted_vga, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()

        # 1. capture() with empty _depth_settings and NO depth_demand must NOT run _process_metric
        metric_calls = []
        self.camera._process_metric = Mock(side_effect=lambda f, ts: metric_calls.append(f.counter))
        fut = self.camera.capture({
            "frame_type": CAMERA_JPEG_FRAME_TYPE,
            "robot_id": "ainekio-v2-sim",
            "epoch": 2,
            "counter": 10,
            "received_at": 10.0,
            "payload": jpeg_960p,
        })
        analysis_10 = await asyncio.wait_for(fut, 2.0)
        self.assertIsNone(analysis_10.error)
        self.assertEqual(metric_calls, [], "capture() without depth_demand must not spawn MoGe-2")
        frame_10_id = "ainekio-camera-test-ainekio-v2-sim-2-10"
        self.assertIsNotNone(self.camera.analysis_by_frame_id(frame_10_id))

        # 2. Virtual V2 groundRange with empty _depth_settings routes to DepthMotion (not empty GroundPlane)
        #    and tracks the retained 960P frame 10 point onto the active VGA MoGe-2 frame 12.
        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-moge"
        k_vga = np.array([[420.0, 0.0, 320.0], [0.0, 420.0, 240.0], [0.0, 0.0, 1.0]])
        estimator.depth = Mock(return_value=(np.full((480, 640), 1.25, dtype=np.float32), k_vga))
        cfg = self.camera._effective_depth_config("ainekio-v2-sim")
        with patch.object(FeatureMap, "process", return_value=(np.eye(4), {})):
            m12 = estimator.process({
                "robot": "ainekio-v2-sim",
                "instance": "test",
                "epoch": 2,
                "counter": 12,
                "received": 10.2,
                "timestamp": "2026-11-30T17:00:00+00:00",
                "jpeg": base64.b64encode(jpeg_vga).decode("ascii"),
                "config": cfg,
            })
        self.camera._metric_latest["ainekio-v2-sim"] = {
            **m12,
            "expiresAt": "2026-11-30T17:00:02+00:00",
        }
        depth_client = Mock()
        depth_client.range.side_effect = lambda fid, pt, sf=None: estimator.range({
            "frameId": fid, "point": pt, "sourceFrame": sf, "instance": "test",
        })
        self.camera._depth_motion = depth_client

        ranged = await self.camera.selected_ground_range(frame_10_id, {"x": 280 / 640, "y": 220 / 480})
        self.assertTrue(ranged["available"], f"Expected virtual V2 groundRange to succeed, got: {ranged}")
        self.assertEqual(ranged["referenceFrameId"], frame_10_id)
        self.assertEqual(ranged["frameId"], "ainekio-camera-test-ainekio-v2-sim-2-12")
        self.assertGreater(ranged["rangeMetres"], 0.5)

    def test_depth_worker_stationary_and_walking_low_texture_floor_correspondence(self):
        import cv2

        def proving_lab_rgb(shift_x=0.0, shift_y=0.0):
            img = np.zeros((480, 640, 3), dtype=np.uint8)
            for col in range(6):
                x0 = 40 + col * 95
                cv2.rectangle(img, (x0, 35), (x0 + 55, 115), (0, 220, 240), 2)
                cv2.line(img, (x0, 35), (x0 + 55, 115), (180, 200, 255), 2)
                cv2.circle(img, (x0 + 28, 175), 18, (40, 60, 240), -1)
                cv2.rectangle(img, (x0 + 10, 220), (x0 + 42, 265), (210, 210, 210), -1)
            cv2.polylines(img, [np.array([[20, 460], [150, 280], [185, 280], [90, 460]])], True, (255, 240, 60), 3)
            cv2.polylines(img, [np.array([[620, 460], [490, 280], [455, 280], [550, 460]])], True, (255, 240, 60), 3)
            if shift_x != 0.0 or shift_y != 0.0:
                img = cv2.warpAffine(img, np.array([[1.0, 0.0, shift_x], [0.0, 1.0, shift_y]]), (640, 480))
            return img

        estimator = object.__new__(Estimator)
        estimator.states, estimator.optics, estimator.model_id = {}, {}, "test-moge"
        k_vga = np.array([[420.0, 0.0, 320.0], [0.0, 420.0, 240.0], [0.0, 0.0, 1.0]])
        estimator.depth = Mock(return_value=(np.full((480, 640), 0.90, dtype=np.float32), k_vga))
        cfg = settings({"mode": "moge-open3d", "cameraToBody": OPTICAL_TO_FORWARD.tolist()})

        def encode_rgb(img):
            return base64.b64encode(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()).decode("ascii")

        frame1_b64 = encode_rgb(proving_lab_rgb())
        frame2_b64 = encode_rgb(proving_lab_rgb())
        frame3_b64 = encode_rgb(proving_lab_rgb(shift_x=7.0, shift_y=3.0))

        # 1. Stationary robot: frame 141 inspected, frame 155 is current MoGe-2 frame; target [496, 742] is solid black floor.
        with patch.object(FeatureMap, "process", side_effect=ValueError("no imu")):
            estimator.process({
                "robot": "ainekio-v2-sim", "instance": "test", "epoch": 3, "counter": 141,
                "received": 10.0, "timestamp": "2026-12-07T09:21:55+00:00",
                "jpeg": frame1_b64, "config": cfg,
            })
            estimator.process({
                "robot": "ainekio-v2-sim", "instance": "test", "epoch": 3, "counter": 155,
                "received": 10.5, "timestamp": "2026-12-07T09:21:56+00:00",
                "jpeg": frame2_b64, "config": cfg,
            })

        source_fid = "ainekio-camera-test-ainekio-v2-sim-3-141"
        floor_pt = {"x": 0.496, "y": 0.742}
        ranged = estimator.range({"frameId": source_fid, "point": floor_pt, "instance": "test"})
        self.assertTrue(ranged["available"], f"Stationary low-texture floor approach should succeed, got: {ranged}")
        self.assertEqual(ranged["frameId"], "ainekio-camera-test-ainekio-v2-sim-3-155")
        self.assertEqual(ranged["referenceFrameId"], source_fid)
        self.assertGreater(ranged["rangeMetres"], 0.5)
        np.testing.assert_allclose(
            [ranged["groundContact"]["x"], ranged["groundContact"]["y"]],
            [0.496, 0.742],
            atol=0.005,
        )

        # 2. Walking starts: next frame shifts across the room while floor patch stays black.
        with patch.object(FeatureMap, "process", side_effect=ValueError("no imu")):
            estimator.process({
                "robot": "ainekio-v2-sim", "instance": "test", "epoch": 3, "counter": 156,
                "received": 10.8, "timestamp": "2026-12-07T09:21:57+00:00",
                "jpeg": frame3_b64, "config": cfg,
            })
        tracked = estimator.range({"frameId": source_fid, "point": floor_pt, "instance": "test"})
        self.assertTrue(tracked["available"], f"Low-texture floor tracking during motion should stay alive, got: {tracked}")
        self.assertEqual(tracked["frameId"], "ainekio-camera-test-ainekio-v2-sim-3-156")
        np.testing.assert_allclose(
            [tracked["groundContact"]["x"] * 640, tracked["groundContact"]["y"] * 480],
            [0.496 * 640 + 7.0, 0.742 * 480 + 3.0],
            atol=1.5,
        )

        # 3. Genuine unrecoverable correspondence loss after large unmeasured scene change still fails honestly.
        rng = np.random.default_rng(123)
        unrelated_b64 = encode_rgb(rng.integers(0, 256, (480, 640, 3), dtype=np.uint8))
        with patch.object(FeatureMap, "process", side_effect=ValueError("no imu")):
            estimator.process({
                "robot": "ainekio-v2-sim", "instance": "test", "epoch": 3, "counter": 200,
                "received": 20.0, "timestamp": "2026-12-07T09:22:07+00:00",
                "jpeg": unrelated_b64, "config": cfg,
            })
        lost = estimator.range({
            "frameId": "ainekio-camera-test-ainekio-v2-sim-3-141",
            "point": {"x": 0.45, "y": 0.75},
            "sourceFrame": {
                "frameId": "ainekio-camera-test-ainekio-v2-sim-3-141",
                "robotId": "ainekio-v2-sim",
                "epoch": 3,
                "gatewayInstance": "test",
                "frameTimestamp": "2026-12-07T09:21:55+00:00",
                "jpeg": frame1_b64,
            },
            "instance": "test",
        })
        self.assertFalse(lost["available"])
        self.assertEqual(lost["reason"], "Selected source-to-current optical correspondence lost")
        self.assertNotIn("rangeMetres", lost)


if __name__ == "__main__":
    unittest.main()
