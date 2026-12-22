from __future__ import annotations

import asyncio
import base64
import http.client
import io
import json
import struct
import tempfile
import threading
import unittest
from collections.abc import AsyncIterable
from pathlib import Path
from typing import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from gateway.dashboard.server import start_dashboard_server
from gateway.body_events import BodyEvents
from gateway.dashboard.auth import AuditLog
from gateway.hotspot import RobotHotspot
from gateway.server.service import ActionExpiredError, GatewayError
from gateway.security import DashboardPasswordStore, RobotTokenStore
from protocol.binary_helpers import CAMERA_JPEG_FRAME_TYPE
from protocol.joints_v1 import joint_contract


class FakeGateway:
    def __init__(self) -> None:
        self.next_sequence = 1
        self.body_events = BodyEvents()
        self.tokens: dict[str, str] = {}
        self.calls: list[tuple[str, object]] = []
        self.frame_callbacks: list[Callable[[dict[str, object]], object]] = []
        self.published_events: list[dict[str, object]] = []
        self.audio_input: dict[str, object] | None = None

    async def _publish_event(self, event: dict[str, object]) -> None:
        self.published_events.append(event)

    def subscribe_frames(
        self,
        callback: Callable[[dict[str, object]], object],
    ) -> None:
        self.frame_callbacks.append(callback)

    async def status_snapshot(self) -> dict[str, object]:
        return {
            "joint_contract": joint_contract(),
            "robots": {
                "ainekio-test-01": {
                    "connected": True,
                    "connection_state": "online",
                    "epoch": 3,
                    "next_sequence": self.next_sequence,
                    "pending": 0,
                    **({"audio_input": dict(self.audio_input)} if self.audio_input is not None else {}),
                    "status": {
                        "t": "status",
                        "vbat": 4.1,
                        "rssi": -42,
                        "state": "active",
                        "uptime": 30,
                        "heap": 100000,
                        "sd": True,
                        "cam_drops": 0,
                        "spk_underruns": 0,
                        "mic_drops": 0,
                        "wake_enabled": False,
                        "wake_model": "ainekio",
                        "wake_ready": False,
                        "face": "default",
                    },
                }
            }
        }

    async def queue_intent(self, name: str, params: object = None, **kwargs: object) -> int:
        return self._record("intent", (name, params, kwargs))

    async def estop(self, **kwargs: object) -> int:
        return self._record("stop", kwargs)

    async def set_profile(self, name: str, **kwargs: object) -> int:
        return self._record("profile", (name, kwargs))

    async def set_state(self, name: str, sleep_s: int | None, **kwargs: object) -> int:
        return self._record("state", (name, sleep_s, kwargs))

    async def request_snap(self, **kwargs: object) -> int:
        return self._record("snap", kwargs)

    async def set_camera(self, **kwargs: object) -> int:
        kwargs.pop("wait_for_ack", None)  # This fixture immediately acknowledges camera settings.
        return self._record("camera", kwargs)

    async def set_microphone(self, **kwargs: object) -> int:
        return self._record("microphone", kwargs)

    async def set_speaker_volume(self, **kwargs: object) -> int:
        return self._record("speaker", kwargs)

    async def set_wake_configuration(self, **kwargs: object) -> int:
        return self._record("wake", kwargs)

    async def tts_speak(self, frames: object, **kwargs: object) -> int:
        if isinstance(frames, AsyncIterable):
            received_frames = [frame async for frame in frames]
        else:
            received_frames = list(frames)  # type: ignore[arg-type]
        return self._record("tts", (received_frames, kwargs))

    async def set_calibration_mode(self, name: str, **kwargs: object) -> int:
        return self._record("mode", (name, kwargs))

    async def set_servo(self, *args: object, **kwargs: object) -> int:
        return self._record("servo", (args, kwargs))

    async def set_servo_limits(self, *args: object, **kwargs: object) -> int:
        return self._record("limits", (args, kwargs))

    async def save_calibration(self, **kwargs: object) -> int:
        return self._record("cal_save", kwargs)

    async def body_calibration(self, operation, values=None, **kwargs):
        from tests.test_body_calibration import calibration_status
        sequence = self._record("body_calibration", (operation, values, kwargs))
        return calibration_status(sequence)

    async def body_balance(self, operation, values=None, **kwargs):
        seq = self._record("balance", (operation, values, kwargs))
        return {"t":"balance_status", "seq":seq, "enabled":(values or {}).get("enabled",True),
                "saved":True, "active":False}

    async def body_motion_speed(self, operation, values=None, **kwargs):
        seq = self._record("motion_speed", (operation, values, kwargs))
        return {"t":"motion_speed_status", "seq":seq, "rate":2, "saved":True,
                "joint_speed_limit_deg_s":(values or {}).get("joint_speed_limit_deg_s",545.4545),
                "joint_speed_limit_saved":operation=="save"}

    async def body_robot_settings(self, operation, values=None, **kwargs):
        sequence = self._record("robot_settings", (operation, values, kwargs))
        return {"t": "robot_settings_status", "seq": sequence, "revision": 1,
                "active_index": 0, "pending_restart": True, "setup_open": False, "networks": []}

    async def body_storage(self, operation, **kwargs):
        from tests.test_body_storage import storage_status
        return storage_status(self._record("storage", (operation, kwargs)))

    async def maintenance_address(self, robot_id: str) -> str:
        self.calls.append(("maintenance_address", robot_id))
        return "192.0.2.23"

    async def revoke_token(self, robot_id: str) -> None:
        self.tokens.pop(robot_id, None)
        self.calls.append(("revoke_token", robot_id))

    def set_token(self, robot_id: str, token: str) -> None:
        self.tokens[robot_id] = token

    def _record(self, name: str, value: object) -> int:
        sequence = self.next_sequence
        self.next_sequence += 1
        self.calls.append((name, value))
        return sequence


class GatewayDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_neural_walking_source_is_explicit_persisted_and_does_not_start_motion(self):
        cookie, csrf = await self._login()
        profile = {"source":"neural","forward_m_s":.015,"lateral_m_s":.01,"yaw_rad_s":.12}
        payload = {"op":"walking-source","robot_id":"ainekio-test-01","profile":profile}
        route = "/api/neural-gait"
        self.assertEqual((await self._request("POST",route,payload,cookie=cookie))[0],403)
        code,result,_ = await self._request("POST",route,payload,cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result["profile"],profile)
        self.assertEqual(self.gateway.calls,[])
        saved = json.loads(self.server.control_settings_path.read_text())
        self.assertEqual(saved["walking_sources"], {"ainekio-test-01":profile})
        self.gateway.walking_sources = {}
        reloaded = start_dashboard_server("127.0.0.1",0,gateway=self.gateway,
            event_loop=asyncio.get_running_loop(),password_store=self.password_store,token_store=self.token_store)
        try:
            self.assertEqual(self.gateway.walking_sources,saved["walking_sources"])
        finally:
            reloaded.server_close()
        invalid = {**payload,"profile":{"source":"neural"}}
        self.assertEqual((await self._request("POST",route,invalid,cookie=cookie,csrf=csrf))[0],400)
        self.assertEqual(self.gateway.walking_sources,saved["walking_sources"])
        await self._request("POST",route,{**payload,"profile":{"source":"native"}},cookie=cookie,csrf=csrf)
        self.assertEqual(self.gateway.walking_sources["ainekio-test-01"],{"source":"native"})
        self.assertEqual(self.gateway.calls,[])

    async def test_named_request_uses_freestyle_owner_with_existing_csrf(self):
        from unittest.mock import AsyncMock
        self.gateway.request_motion=AsyncMock(return_value={"system":"freestyle","jobId":"motion-job"})
        cookie,csrf=await self._login()
        payload={"robot_id":"ainekio-test-01","description":"stand"}
        self.assertEqual((await self._request("POST","/api/request-motion",payload,cookie=cookie))[0],403)
        self.gateway.request_motion.assert_not_awaited()
        code,result,_=await self._request("POST","/api/request-motion",payload,cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result["jobId"],"motion-job")
        self.gateway.request_motion.assert_awaited_once_with("stand",robot_id="ainekio-test-01")
        self.assertEqual(self.gateway.calls,[])

    async def test_motion_system_selection_is_authenticated_saved_and_robot_scoped(self):
        cookie, csrf = await self._login()
        payload = {"robot_id": "ainekio-test-01", "system": "freestyle"}
        self.assertEqual((await self._request("POST", "/api/motion-system", payload, cookie=cookie))[0], 403)
        code, result, _ = await self._request("POST", "/api/motion-system", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(code, 200)
        self.assertEqual(result, payload)
        saved = json.loads(self.server.control_settings_path.read_text())
        self.assertEqual(saved["motion_systems"], {"ainekio-test-01": "freestyle"})
        self.assertEqual(self.gateway.motion_systems, saved["motion_systems"])
        self.assertEqual(self.gateway.calls, [], "Changing the selector must not start movement")
        self.assertEqual(self.gateway.published_events[-1], {
            "t": "motion_system", "robot_id": "ainekio-test-01", "system": "freestyle"})
        _, status, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertEqual(status["motion_systems"], saved["motion_systems"])
        self.gateway.motion_systems = {}
        reloaded = start_dashboard_server("127.0.0.1", 0, gateway=self.gateway,
            event_loop=asyncio.get_running_loop(), password_store=self.password_store, token_store=self.token_store)
        try:
            self.assertEqual(self.gateway.motion_systems, saved["motion_systems"])
        finally:
            reloaded.server_close()
        await self._request("POST", "/api/motion-system", {**payload, "system": "library"}, cookie=cookie, csrf=csrf)
        self.assertEqual(self.gateway.motion_systems["ainekio-test-01"], "library")

    async def test_motion_library_authentication_save_and_direct_draft_playback(self):
        from experiments.freestyle.test_motion_library import dataset
        root = self.server.password_store.path.parent
        source, program = dataset(root)
        library = self.server.motion_library()
        library.import_dataset(source)
        route = '/api/motion-library'
        self.assertEqual((await self._request('GET', route))[0], 401)
        self.assertEqual((await self._request('GET', route+'/export'))[0], 401)
        self.assertEqual((await self._request('GET', '/assets/motion-library.js'))[0], 401)
        cookie, csrf = await self._login()
        code, listing, _ = await self._request('GET', route, cookie=cookie)
        self.assertEqual((code, listing['total']), (200, 1))
        code, sorted_list, _ = await self._request('GET', route+'?page=999&sort=added_desc', cookie=cookie)
        self.assertEqual((code, sorted_list['sort'], sorted_list['page']), (200, 'added_desc', 1))
        self.assertIsNotNone(sorted_list['items'][0]['added_at'])
        self.assertIsNone(sorted_list['items'][0]['edited_at'])
        self.assertEqual((await self._request('GET', route+'?sort=unknown', cookie=cookie))[0], 400)
        identifier = listing['items'][0]['id']
        code, original, _ = await self._request('GET', route+'?id='+identifier, cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(original['answers'], program)
        payload = {'operation': 'save', 'id': identifier, 'revision': original['revision'],
                   'title': 'My wiggle', 'query': 'Wiggle quickly', 'answers': program}
        self.assertEqual((await self._request('POST', route, payload, cookie=cookie))[0], 403)
        code, saved, _ = await self._request('POST', route, payload, cookie=cookie, csrf=csrf)
        self.assertEqual((code, saved['revision']), (200, 2))
        self.assertEqual(self.gateway.calls, [])
        self.assertIsNone(self.server.freestyle, 'Browsing/editing does not start the executor')
        service = SimpleNamespace(submit=AsyncMock(return_value={'job_id': 'library-trial'}))
        self.server.freestyle = service
        draft = [['face', 'surprised'], *program[1:]]
        code, result, _ = await self._request('POST', route, {'operation': 'run', 'id': identifier,
            'robot_id': 'selected-other-robot', 'answers': draft, 'query': 'Try this draft'}, cookie=cookie, csrf=csrf)
        self.assertEqual((code, result['job_id']), (200, 'library-trial'))
        service.submit.assert_awaited_once_with('selected-other-robot', 'Try this draft', True,
            program=library.execution_program(draft), source={'kind': 'motion_library', 'example_id': identifier, 'revision': 2,
                                   'title': 'My wiggle', 'unsaved_draft': True})
        self.assertEqual(library.get(identifier)['answers'], program, 'Playing drafts must not save them')
        service.submit.reset_mock()
        code, _, _ = await self._request('POST', route, {'operation': 'run', 'id': identifier,
            'robot_id': 'selected-other-robot'}, cookie=cookie, csrf=csrf)
        self.assertEqual(code, 200)
        self.assertEqual(service.submit.call_args.kwargs['program'], library.execution_program(program))
        self.assertFalse(service.submit.call_args.kwargs['source']['unsaved_draft'])
        code, _, _ = await self._request('POST', route, {'operation': 'run', 'id': identifier,
            'robot_id': 'selected-other-robot', 'answers': [{'name': 'unknown', 'arguments': {}}]}, cookie=cookie, csrf=csrf)
        self.assertEqual(code, 400)
        self.assertEqual(service.submit.await_count, 1)

    async def test_motion_library_accepts_complete_large_training_programs(self):
        from experiments.freestyle.test_motion_library import dataset
        source, program = dataset(self.server.password_store.path.parent)
        library = self.server.motion_library()
        library.import_dataset(source)
        cookie, csrf = await self._login()
        large = program * 600
        payload = {'operation': 'save', 'id': 'example-00000', 'revision': 1,
                   'title': 'Long sequence', 'query': 'Do the full sequence', 'answers': large}
        self.assertGreater(len(json.dumps(payload)), 16384)
        code, saved, _ = await self._request('POST', '/api/motion-library', payload, cookie=cookie, csrf=csrf)
        self.assertEqual(code, 200)
        self.assertEqual(saved['answers'], large)
        self.assertEqual(self.gateway.calls, [])

    async def test_motion_editor_named_program_pause_and_release_use_existing_owners(self):
        from experiments.freestyle.test_motion_library import dataset
        source,_=dataset(self.server.password_store.path.parent)
        library=self.server.motion_library();library.import_dataset(source)
        cookie,csrf=await self._login()
        code,example,_=await self._request('GET','/api/motion-library?id=example-00000',cookie=cookie)
        self.assertEqual(example['program'],library.execution_program(example['answers']))
        self.assertEqual(len(example['joint_names']),12)
        program=[{'name':'pose','arguments':{'joints':['front_left_carrier','front_right_carrier'],
            'angles_deg':[-32.5,-33.25],'reference':'absolute','speed_pct':50,'taper_deg':0}}]
        code,saved,_=await self._request('POST','/api/motion-library',{'operation':'save','id':example['id'],
            'revision':example['revision'],'title':example['title'],'query':example['query'],'program':program},cookie=cookie,csrf=csrf)
        self.assertEqual((code,saved['program']),(200,program))
        code,created,_=await self._request('POST','/api/motion-library',{'operation':'create',
            'title':'Wave right hand','query':'Wave with your right hand.','program':program},cookie=cookie,csrf=csrf)
        self.assertEqual((code,created['program']),(200,program))
        code,ordinary_list,_=await self._request('GET','/api/motion-library?category=ordinary',cookie=cookie)
        self.assertEqual((code,ordinary_list['total']),(200,2))
        code,recovery_list,_=await self._request('GET','/api/motion-library?category=recovery',cookie=cookie)
        self.assertEqual((code,recovery_list['total']),(200,0))
        code,meta,_=await self._request('GET','/api/motion-library?meta=1',cookie=cookie)
        self.assertEqual((code,len(meta['joint_names'])),(200,12))
        self.assertEqual(self.gateway.calls,[])
        service=SimpleNamespace(submit=AsyncMock(return_value={'job_id':'editor-job'}),
            pause=AsyncMock(return_value={'pause_state':'paused','operation_index':0}),
            jobs={'editor-job':{'robot_id':'selected-body','source':{'example_id':example['id']}},
                  'draft-job':{'robot_id':'selected-body','source':{'example_id':'__draft__'}}})
        self.server.freestyle=service
        for operation in ('pause','release'):
            payload={'operation':operation,'id':example['id'],'robot_id':'selected-body','job_id':'editor-job'}
            self.assertEqual((await self._request('POST','/api/motion-library',payload,cookie=cookie))[0],403)
            code,result,_=await self._request('POST','/api/motion-library',payload,cookie=cookie,csrf=csrf)
            self.assertEqual(code,200)
            service.pause.assert_awaited_with('editor-job',release=operation=='release')
        code,draft_pause,_=await self._request('POST','/api/motion-library',
            {'operation':'pause','robot_id':'selected-body','job_id':'draft-job'},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        wrong={'operation':'release','id':example['id'],'robot_id':'another-body','job_id':'editor-job'}
        self.assertEqual((await self._request('POST','/api/motion-library',wrong,cookie=cookie,csrf=csrf))[0],400)
        draft=[{'name':'hold','arguments':{'seconds':.1}},*program]
        code,result,_=await self._request('POST','/api/motion-library',{'operation':'run','id':example['id'],
            'robot_id':'selected-body','program':draft,'start_index':1},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(service.submit.call_args.kwargs['program'],draft)
        self.assertEqual(service.submit.call_args.kwargs['start_index'],1)
        code,unsaved_run,_=await self._request('POST','/api/motion-library',{'operation':'run',
            'robot_id':'selected-body','query':'Unsaved test','program':draft},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(service.submit.call_args.kwargs['source']['example_id'],'__draft__')
        self.assertEqual(library.execution_program(library.get(example['id'])['answers']),program)

    async def test_editor_play_pause_release_replace_with_simulated_actuators(self):
        from experiments.freestyle.bridge import Bridge
        from experiments.freestyle.program import compile_motion
        from experiments.freestyle.test_program import FakeGateway as MotionGateway, FakeTransport
        from experiments.freestyle.test_motion_library import dataset
        source,_=dataset(self.server.password_store.path.parent)
        library=self.server.motion_library();library.import_dataset(source)
        cookie,csrf=await self._login()
        example=library.get('example-00000');gateway=MotionGateway()
        entered=asyncio.Event();stops=[];blocked=True
        async def compiler(*args):return compile_motion(*args)
        async def stop(**kwargs):
            gateway.seq+=1;seq=gateway.seq
            if kwargs.get('on_sequence'):kwargs['on_sequence'](seq)
            stops.append((seq,kwargs.get('detach',False)))
            for callback in gateway.commands:await callback({'t':'stop','robot_id':'robot','seq':seq})
            return seq
        async def receipt(seq,**kwargs):
            if seq in [item[0] for item in stops]:return {'t':'ack','seq':seq}
            if blocked:entered.set();await asyncio.Future()
            return {'t':'done','seq':seq}
        gateway.estop=stop;gateway.wait_terminal=receipt
        bridge=Bridge(gateway,FakeTransport(),compiler=compiler)
        self.server.freestyle=bridge
        program=[{'name':'hold','arguments':{'seconds':0}},
                 {'name':'pose','arguments':{'joints':['front_left_carrier','front_right_carrier'],
                  'angles_deg':[-32.5,-33.25],'reference':'absolute','speed_pct':50,'taper_deg':0}}]
        try:
            code,submitted,_=await self._request('POST','/api/motion-library',{'operation':'run','id':example['id'],
                'robot_id':'robot','program':program},cookie=cookie,csrf=csrf)
            self.assertEqual(code,200)
            await entered.wait();identifier=submitted['job_id']
            self.assertEqual(bridge.status()['jobs'][identifier]['operation_index'],1)
            for operation,state in [('pause','paused'),('release','released')]:
                code,result,_=await self._request('POST','/api/motion-library',{'operation':operation,
                    'id':example['id'],'robot_id':'robot','job_id':identifier},cookie=cookie,csrf=csrf)
                self.assertEqual((code,result['pause_state']),(200,state))
                self.assertEqual(result['operation_index'],1)
            self.assertEqual([detach for seq,detach in stops],[False,True])
            program[1]['arguments']['angles_deg']=[-40,-41]
            code,saved,_=await self._request('POST','/api/motion-library',{'operation':'save','id':example['id'],
                'revision':example['revision'],'title':example['title'],'query':example['query'],'program':program},cookie=cookie,csrf=csrf)
            self.assertEqual((code,saved['program']),(200,program))
            self.assertEqual(library.execution_program(library.get(example['id'])['answers']),program)
            self.assertEqual(len(gateway.sent),1,'Editing and replacing does not execute another motion')
            blocked=False
            code,continued,_=await self._request('POST','/api/motion-library',{'operation':'run','id':example['id'],
                'robot_id':'robot','program':program,'start_index':1},cookie=cookie,csrf=csrf)
            self.assertEqual(code,200)
            result=await bridge.result(continued['job_id'])
            self.assertEqual(result['state'],'completed_section')
            self.assertEqual(len(gateway.sent),2)
            self.assertEqual(gateway.sent[-1][-1][1][7],-4000)
            self.assertEqual(gateway.sent[-1][-1][1][10],-4100)
        finally:await bridge.close()

    async def test_motion_training_target_preview_uses_exact_training_encoder_without_saving(self):
        from experiments.freestyle.test_motion_library import dataset
        from experiments.freestyle.runtime import compact
        source,_=dataset(self.server.password_store.path.parent)
        library=self.server.motion_library();library.import_dataset(source)
        before=library.get('example-00000');cookie,csrf=await self._login()
        program=[{'name':'pose','arguments':{'joints':['front_left_carrier','front_right_carrier'],
            'angles_deg':[-32.5,-33.25],'reference':'absolute','speed_pct':50,'taper_deg':0}}]
        payload={'operation':'preview','id':before['id'],'program':program}
        self.assertEqual((await self._request('POST','/api/motion-library',payload,cookie=cookie))[0],403)
        code,result,_=await self._request('POST','/api/motion-library',payload,cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result['target'],compact(library.encode_program(program)))
        self.assertEqual('['+','.join(result['operations'])+']',result['target'])
        code,draft_preview,_=await self._request('POST','/api/motion-library',{'operation':'preview','program':program},cookie=cookie,csrf=csrf)
        self.assertEqual((code,draft_preview['target']),(200,result['target']))
        self.assertEqual(library.get(before['id']),before)
        self.assertEqual(self.gateway.calls,[])
        self.assertIsNone(self.server.freestyle)
        program[0]['arguments']['angles_deg']=[-0.0,10.0]
        stored=library.save(before['id'],before['revision'],before['title'],before['query'],library.encode_program(program))
        code,result,_=await self._request('POST','/api/motion-library',{'operation':'preview','id':before['id']},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result['target'],compact(stored['answers']))
        self.assertIn('-0.0',result['target'])
        self.assertIn('10.0',result['target'])
        self.assertEqual(library.get(before['id']),stored)

    async def test_freestyle_cancel_uses_existing_owner_without_submitting_motion(self):
        cookie,csrf=await self._login()
        service=SimpleNamespace(cancel=AsyncMock(return_value={'id':'idle-job','state':'superseded'}),
                                submit=AsyncMock())
        self.server.freestyle=service
        payload={'operation':'cancel','robot_id':'ainekio-test-01','job_id':'idle-job'}
        self.assertEqual((await self._request('POST','/api/freestyle',payload,cookie=cookie))[0],403)
        service.cancel.assert_not_awaited()
        code,result,_=await self._request('POST','/api/freestyle',payload,cookie=cookie,csrf=csrf)
        self.assertEqual(code,200,result)
        self.assertEqual(result,{'id':'idle-job','state':'superseded'})
        service.cancel.assert_awaited_once_with('idle-job')
        service.submit.assert_not_awaited()
        self.assertEqual(self.gateway.calls,[])

    async def test_freestyle_trial_export_does_not_submit_motion(self):
        cookie,csrf=await self._login()
        service=SimpleNamespace(trial=Mock(return_value={'job':{'id':'trial-1','execute':False}}),
                                submit=AsyncMock())
        self.server.freestyle=service
        code,result,_=await self._request('POST','/api/freestyle',{
            'operation':'trial','robot_id':'ainekio-test-01','job_id':'trial-1'},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result['job']['id'],'trial-1')
        service.trial.assert_called_once_with('ainekio-test-01','trial-1')
        service.submit.assert_not_awaited()
        self.assertEqual(self.gateway.calls,[])

    async def test_freestyle_saved_correction_listing_and_trial_use_existing_owner(self):
        cookie,csrf=await self._login()
        service=SimpleNamespace(corrections=AsyncMock(return_value=[{
            'id':'review-1','job_id':'original','request':'Wave to an audience',
            'payload':{'title':'Wave trial'}}]),
            test_correction=AsyncMock(return_value={'job_id':'corrected-trial'}), submit=AsyncMock())
        self.server.freestyle=service
        payload={'operation':'corrections','robot_id':'ainekio-test-01'}
        self.assertEqual((await self._request('POST','/api/freestyle',payload,cookie=cookie))[0],403)
        code,result,_=await self._request('POST','/api/freestyle',payload,cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result['corrections'][0]['review_id'],'review-1')
        self.assertEqual(result['corrections'][0]['title'],'Wave trial')
        code,result,_=await self._request('POST','/api/freestyle',{
            'operation':'test-correction','robot_id':'ainekio-test-01','review_id':'review-1'},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result['job_id'],'corrected-trial')
        service.test_correction.assert_awaited_once_with('ainekio-test-01','review-1')
        service.submit.assert_not_awaited()

    async def test_freestyle_lazy_loader_configures_without_contacting_robot(self):
        events,commands,diagnostics=[],[],[]
        self.gateway.subscribe_events=events.append
        self.gateway.unsubscribe_events=events.remove
        self.gateway.subscribe_commands=commands.append
        self.gateway.unsubscribe_commands=commands.remove
        self.gateway.subscribe_diagnostics=diagnostics.append
        self.gateway.unsubscribe_diagnostics=diagnostics.remove
        self.assertIsNone(self.server.freestyle)
        cookie,csrf=await self._login()
        code,result,_=await self._request('POST','/api/freestyle',{
            'operation':'configure','robot_id':'ainekio-test-01',
            'endpoint':'http://127.0.0.1:8794'},cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.assertEqual(result['settings']['ainekio-test-01'],{'endpoint':'http://127.0.0.1:8794'})
        self.assertEqual(self.gateway.calls,[])
        self.assertEqual((len(events),len(commands),len(diagnostics)),(2,2,1))
        self.assertTrue(result['recording']['enabled'])
        await self.server.close_freestyle()
        self.assertEqual((len(events),len(commands),len(diagnostics)),(0,0,0))

    async def test_freestyle_is_optional_authenticated_and_selected_robot_scoped(self):
        route='/api/freestyle'
        cookie,csrf=await self._login()
        service=SimpleNamespace(configure=AsyncMock(return_value={'configured':True}),
                                submit=AsyncMock(return_value={'job_id':'test-job'}))
        self.server.freestyle=service
        payload={'robot_id':'ainekio-test-01','request':'a new greeting','execute':False}
        self.assertEqual((await self._request('POST',route,payload,cookie=cookie))[0],403)
        code,result,_=await self._request('POST',route,payload,cookie=cookie,csrf=csrf)
        self.assertEqual((code,result),(200,{'job_id':'test-job'}))
        service.submit.assert_awaited_once_with('ainekio-test-01','a new greeting',False)
        with tempfile.TemporaryDirectory() as removed:
            with patch('gateway.dashboard.server.FREESTYLE_ROOT',Path(removed)):
                code,_,_=await self._request('POST',route,payload,cookie=cookie,csrf=csrf)
                self.assertEqual(code,409)
                code,result,_=await self._request('GET','/api/status',cookie=cookie)
                self.assertEqual(code,200)
                self.assertNotIn('freestyle',result)
        self.assertEqual(self.gateway.calls,[])

    async def test_trial_status_preserves_camera_owner_availability(self):
        measured = {'available': False, 'reason': 'Measured calibration required', 'robotId': 'ainekio-test-01'}
        self.server.camera_recognition = SimpleNamespace(locomotion_measurement=lambda robot: dict(measured))
        result = await self.server.trial_status()
        self.assertEqual(result['robots']['ainekio-test-01']['locomotion_measurement'], measured)
        self.assertEqual(self.gateway.calls, [])

    async def test_neural_gait_routes_are_authenticated_and_do_not_command_robot(self):
        self.server.neural_gait = SimpleNamespace(call=AsyncMock(return_value={'state':'starting'}))
        route = '/api/neural-gait'
        payload = {'op':'train','steps':50000}
        self.assertEqual((await self._request('POST',route,payload))[0],401)
        cookie,csrf = await self._login()
        self.assertEqual((await self._request('POST',route,payload,cookie=cookie))[0],403)
        code,result,_ = await self._request('POST',route,payload,cookie=cookie,csrf=csrf)
        self.assertEqual((code,result['state']),(200,'starting'))
        self.server.neural_gait.call.assert_awaited_once_with('/train', {'steps':50000})
        self.server.neural_gait.call.reset_mock()
        selection = {'op':'load','model_id':'abc','checkpoint_id':'000065536'}
        code,_,_ = await self._request('POST',route,selection,cookie=cookie,csrf=csrf)
        self.assertEqual(code,200)
        self.server.neural_gait.call.assert_awaited_once_with('/load',
            {'model_id':'abc','checkpoint_id':'000065536'})
        self.assertEqual(self.gateway.calls,[])
        code,_,_ = await self._request('GET','/api/neural-gait/replay?id=abc')
        self.assertEqual(code,401)

    async def test_neural_preview_consumes_streamed_observation_without_freestyle_or_http(self):
        from protocol.joints_v2 import JOINT_LABELS
        from gateway.neural_gait.contract import SCHEMA, DEPTH_SCHEMAS
        source = {"epoch": 3, "joints": {name: {"filtered_model_deg": 12.,
            "velocity_deg_s": 2., "commanded_model_deg": 15., "feedback_usable": True,
            "sampled_us": 990000} for name in JOINT_LABELS},
            "imu": {"orientation_wxyz": [1, 0, 0, 0], "angular_rate_rad_s": [0, 0, 0],
                "acceleration_m_s2": [0, 0, 9.80665], "timestamp_us": 995000},
            "feedback": {"device_us": 1000000}}
        self.gateway.body_sensor_observation = Mock(return_value=source)
        connection = SimpleNamespace(neural_walk=None)
        self.gateway._connection = Mock(return_value=connection)
        self.gateway.clock = lambda: 10.
        grid = dict(schema="ainekio-depth-grid-v1", rows=8, columns=8, frame="camera-optical",
            depthKind="optical-axis-z", units="estimated-metres", available=True,
            values=[.5]*64, valid=[True]*64, imageSize=[640,480],
            cameraMatrix=[[550,0,320],[0,550,240],[0,0,1]], cameraToBody=None,
            metricAccuracyVerified=False)
        measurement = dict(robotId="ainekio-test-01", epoch=3, frameId="depth-1",
            frameCurrent=True, receivedAtMonotonic=9.8, available=False, depthSpatial=grid)
        self.server.camera_recognition = SimpleNamespace(locomotion_measurement=Mock(return_value=measurement))
        for schema in (SCHEMA, *sorted(DEPTH_SCHEMAS)):
            with self.subTest(schema=schema):
                self.gateway.body_sensor_observation.reset_mock()
                model = {"environment": {"target_limits_deg": [[-90, 90]]*12, "observation_schema":schema}}
                self.server.neural_gait = SimpleNamespace(call=AsyncMock(side_effect=[model, {"execution": "preview_only"}]))
                with patch.object(self.server, "_setup_freestyle", side_effect=AssertionError("Preview cannot start Freestyle")):
                    await self.server.neural_gait_request({"op": "preview", "robot_id": "ainekio-test-01"})
                self.gateway.body_sensor_observation.assert_called_once_with("ainekio-test-01")
                path, payload = self.server.neural_gait.call.await_args.args
                self.assertEqual(path, "/infer")
                observed = payload["observation"]
                self.assertEqual(observed["joint_deg"], [12.]*12)
                self.assertEqual(observed["joint_sample_age_s"], [.01]*12)
                self.assertEqual(bool(observed["vision"].get("depth_available")), schema in DEPTH_SCHEMAS)
                if schema in DEPTH_SCHEMAS:
                    self.assertEqual(observed["vision"]["depth_frame_id"], "depth-1")
                    self.assertEqual(observed["vision"]["depthSpatial"]["values"], [.5]*64)
                self.assertEqual(self.gateway.calls, [])
        self.gateway.body_sensor_observation.side_effect = GatewayError("This robot has not supplied joint feedback telemetry")
        self.server.neural_gait.call = AsyncMock(return_value=model)
        with self.assertRaisesRegex(GatewayError, "not supplied joint feedback"):
            await self.server.neural_gait_request({"op": "preview", "robot_id": "ainekio-test-01"})
        self.server.neural_gait.call.assert_awaited_once_with("/status?history=0")

    async def test_freestyle_route_uses_existing_authenticated_motion_owner(self):
        cookie,csrf=await self._login()
        self.gateway.queue_motion_plan=AsyncMock(return_value=42)
        payload={"robot_id":"ainekio-test-01","frames":[[100,[-11768]*12]],"end":"hold"}
        status,_,_=await self._request("POST","/api/motion-plan",payload)
        self.assertEqual(status,401)
        status,result,_=await self._request("POST","/api/motion-plan",payload,cookie=cookie,csrf=csrf)
        self.assertEqual(status,200)
        self.assertEqual(result,{"ok":True,"seq":42})
        self.gateway.queue_motion_plan.assert_awaited_once_with(payload["frames"],end="hold",control=None,robot_id="ainekio-test-01")

    async def test_recognition_view_pairs_boxes_with_the_analyzed_frame_and_requires_login(self):
        from gateway.plugins import CameraFramePlugin
        from gateway.perception import RecognitionResult, RecognizedObject
        now = 10.0
        self.gateway.clock = lambda: now
        self.gateway.instance_id = "test-gateway"
        self.gateway.status = lambda: {"robots": {"ainekio-test-01": {"epoch": 3, "connection_state": "online"}}}
        self.gateway.unsubscribe_frames = self.gateway.frame_callbacks.remove
        result = RecognitionResult("fixture", "test-objects", "keys",
            (RecognizedObject("keys", .9, (.2, .3, .1, .1)),), ())
        plugin = CameraFramePlugin(self.gateway, lambda jpeg: result)
        self.addAsyncCleanup(plugin.aclose)
        self.server.camera_recognition = plugin
        route = "/api/camera/frame?robot_id=ainekio-test-01&view=recognition"
        status, _, _ = await self._request("GET", route)
        self.assertEqual(status, 401)
        cookie, _ = await self._login()
        frame = {"robot_id": "ainekio-test-01", "epoch": 3, "counter": 7,
            "frame_type": CAMERA_JPEG_FRAME_TYPE, "received_at": now, "payload": b"analyzed-image"}
        await plugin._handle_frame(frame)
        await plugin._queue.join()
        self.server._record_camera_frame({**frame, "counter": 8, "payload": b"newer-unprocessed-image"})
        status, snapshot, _ = await self._request("GET", route, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(base64.b64decode(snapshot["jpeg"]), b"analyzed-image")
        self.assertEqual(snapshot["id"], "test-gateway:ainekio-test-01:3:7")
        self.assertEqual(snapshot["observation"]["frameCounter"], 7)
        self.assertEqual(snapshot["observation"]["objects"][0]["label"], "keys")
        _, unchanged, _ = await self._request("GET", route + "&after_id=" + snapshot["id"], cookie=cookie)
        self.assertNotIn("jpeg", unchanged, "unchanged images are not retransmitted")
        self.assertEqual(unchanged["observation"], snapshot["observation"])
        _, state, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertFalse(state["person_recognition"]["configured"])
        self.assertEqual(state["recognition"]["observation"], snapshot["observation"])
        now += 2
        _, stale, _ = await self._request("GET", route, cookie=cookie)
        self.assertIsNone(stale)
        self.assertEqual(self.gateway.calls, [], "viewing recognition never moves the robot")

    async def test_people_enrollment_uses_authenticated_owner_without_robot_commands(self) -> None:
        cookie, csrf = await self._login()
        camera = SimpleNamespace(enroll_person=AsyncMock(return_value={"ok": True, "people": []}),
            forget_person=AsyncMock(return_value={"ok": True, "people": []}))
        self.server.camera_recognition = camera
        payload = {"name": "Alice", "jpeg": "a" * 20000}
        self.assertEqual((await self._request("POST", "/api/people/enroll", payload))[0], 401)
        self.assertEqual((await self._request("POST", "/api/people/enroll", payload, cookie=cookie))[0], 403)
        self.assertEqual((await self._request("POST", "/api/people/enroll", payload, cookie=cookie, csrf=csrf))[0], 200)
        camera.enroll_person.assert_awaited_once_with(payload)
        self.assertEqual((await self._request("POST", "/api/people/forget", {"personId": "alice"}, cookie=cookie, csrf=csrf))[0], 200)
        camera.forget_person.assert_awaited_once_with("alice")
        self.assertEqual(self.gateway.calls, [])

    async def test_speaker_volume_uses_robot_owner_and_existing_auth(self) -> None:
        status, _, _ = await self._request("POST", "/api/speaker", {"volume_percent": 37})
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/speaker", {"volume_percent": 37}, cookie=cookie)
        self.assertEqual(status, 403)
        for volume in (0, 37, 100):
            status, result, _ = await self._request("POST", "/api/speaker", {"volume_percent": volume, "robot_id": "ainekio-test-01"}, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertIn("seq", result)
            self.assertEqual(self.gateway.calls[-1], ("speaker", {"volume_percent": volume, "robot_id": "ainekio-test-01"}))
        for volume in (-1, 101, True, 1.5):
            status, _, _ = await self._request("POST", "/api/speaker", {"volume_percent": volume}, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 400)
        self.assertEqual(len(self.gateway.calls), 3)

    async def test_speech_output_uses_body_control_preference_and_existing_auth(self) -> None:
        preference = {"playbackTarget": "computer"}
        async def settings(target=None, *, computer_device=None):
            if target is not None:
                preference["playbackTarget"] = target
            if computer_device is not None: preference['computerDevice']=computer_device
            return dict(preference)
        bridge = SimpleNamespace(speech_output_settings=AsyncMock(side_effect=settings))
        self.server.environment_adapter = bridge
        status, _, _ = await self._request("GET", "/api/speech-output")
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, result, _ = await self._request("GET", "/api/speech-output", cookie=cookie)
        self.assertEqual((status, result["playbackTarget"]), (200, "computer"))
        status, _, _ = await self._request("POST", "/api/speech-output", {"playbackTarget": "robot"}, cookie=cookie)
        self.assertEqual(status, 403)
        for target in ("robot", "computer"):
            status, result, _ = await self._request("POST", "/api/speech-output", {"playbackTarget": target}, cookie=cookie, csrf=csrf)
            self.assertEqual((status, result["playbackTarget"]), (200, target))
        status, _, _ = await self._request("POST", "/api/speech-output", {"playbackTarget": "invalid"}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 400)
        self.assertEqual(preference["playbackTarget"], "computer")
        status,result,_ = await self._request('POST','/api/speech-output',
            {'playbackTarget':'computer','computerDevice':'bluez_output.speaker'},cookie=cookie,csrf=csrf)
        self.assertEqual(status,200)
        self.assertEqual(result['computerDevice'],'bluez_output.speaker')
        bridge.speech_output_settings.side_effect = GatewayError("Bridge disconnected")
        status, result, _ = await self._request("GET", "/api/speech-output", cookie=cookie)
        self.assertEqual((status, result["error"]), (503, "Bridge disconnected"))
        self.assertEqual(self.gateway.calls, [], "Destination preferences must not issue robot commands")

    async def test_host_audio_routes_require_authentication_and_do_not_send_robot_commands(self):
        audio=SimpleNamespace(snapshot=AsyncMock(return_value={'outputs':[],'devices':[],'errors':[]}),
            submit=AsyncMock(return_value={'job':'pairing'}))
        self.server.host_audio=audio
        self.assertEqual((await self._request('GET','/api/host-audio'))[0],401)
        cookie,csrf=await self._login()
        self.assertEqual((await self._request('GET','/api/host-audio',cookie=cookie))[0],200)
        payload={'op':'pair','address':'AA:BB:CC:DD:EE:FF'}
        self.assertEqual((await self._request('POST','/api/host-audio',payload,cookie=cookie))[0],403)
        code,result,_=await self._request('POST','/api/host-audio',payload,cookie=cookie,csrf=csrf)
        self.assertEqual((code,result),(200,{'job':'pairing'}))
        audio.submit.assert_awaited_once_with('pair',payload['address'])
        self.assertFalse(self.gateway.calls)

    async def asyncSetUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self.temporary_directory.name)
        self.password = "operator-test-password"
        self.password_store = DashboardPasswordStore(root / "dashboard-auth.json")
        self.password_store.initialize(password=self.password)
        self.token_store = RobotTokenStore(root / "robot-tokens.json")
        self.gateway = FakeGateway()
        self.hotspot = RobotHotspot(root / ".env", enabled=False)
        self.server = start_dashboard_server(
            "127.0.0.1",
            0,
            gateway=self.gateway,  # type: ignore[arg-type]
            event_loop=asyncio.get_running_loop(),
            password_store=self.password_store,
            token_store=self.token_store,
            hotspot=self.hotspot,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    async def asyncTearDown(self) -> None:
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.temporary_directory.cleanup()

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        cookie: str | None = None,
        csrf: str | None = None,
    ) -> tuple[int, dict[str, object], dict[str, str]]:
        status, raw, response_headers = await self._raw_request(
            method,
            path,
            payload,
            cookie=cookie,
            csrf=csrf,
        )
        return status, json.loads(raw), response_headers

    async def _raw_request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        cookie: str | None = None,
        csrf: str | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        def perform() -> tuple[int, bytes, dict[str, str]]:
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            headers: dict[str, str] = {}
            body = None
            if payload is not None:
                body = payload if isinstance(payload, bytes) else json.dumps(payload)
                headers["Content-Type"] = "application/octet-stream" if isinstance(payload, bytes) else "application/json"
            if cookie:
                headers["Cookie"] = cookie
            if csrf:
                headers["X-Ainekio-CSRF"] = csrf
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            response_headers = {name.lower(): value for name, value in response.getheaders()}
            connection.close()
            return response.status, raw, response_headers

        return await asyncio.to_thread(perform)

    async def _login(self) -> tuple[str, str]:
        status, payload, headers = await self._request(
            "POST",
            "/api/login",
            {"password": self.password},
        )
        self.assertEqual(status, 200)
        cookie = headers["set-cookie"].split(";", 1)[0]
        return cookie, str(payload["csrf"])

    async def _restart_dashboard(self) -> None:
        await asyncio.to_thread(self.server.shutdown)
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.server = start_dashboard_server(
            "127.0.0.1", 0, gateway=self.gateway,
            event_loop=asyncio.get_running_loop(), password_store=self.password_store,
            token_store=self.token_store,
            hotspot=self.hotspot,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    async def test_robot_maintenance_authenticated_streams_and_selected_peer(self) -> None:
        route = "/api/robot/recordings?robot_id=ainekio-test-01"
        self.assertEqual((await self._request("GET", route))[0], 401)
        cookie, csrf = await self._login()
        self.assertEqual((await self._request("POST", "/api/robot/firmware?robot_id=ainekio-test-01",
                         b"firmware", cookie=cookie))[0], 403)
        self.token_store.set("ainekio-test-01", "private-pair-token")
        real_connection = http.client.HTTPConnection
        transfers = []
        reply = {"bytes": b'{"state":"staged"}', "status": 200, "headers": {}}
        class RobotHTTP:
            def __init__(self): self.sent = []; self.headers = {}; transfers.append(self)
            def request(self, method, target, body=None, headers=None):
                self.method, self.target, self.body, self.headers = method, target, body, headers
            def putrequest(self, method, target): self.method, self.target = method, target
            def putheader(self, key, value): self.headers[key] = value
            def endheaders(self): pass
            def send(self, chunk): self.sent.append(chunk)
            def getresponse(self):
                stream = io.BytesIO(reply["bytes"])
                return SimpleNamespace(status=reply["status"], read=stream.read,
                    getheader=lambda key, default=None: reply["headers"].get(key, default))
            def close(self): self.closed = True
        def connection(host, *args, **kwargs):
            return RobotHTTP() if host == "192.0.2.23" else real_connection(host, *args, **kwargs)
        with patch("gateway.dashboard.server.http.client.HTTPConnection", side_effect=connection):
            blob = bytes(range(256)) * 901
            status, result, _ = await self._request("POST", "/api/robot/firmware?robot_id=ainekio-test-01",
                blob, cookie=cookie, csrf=csrf)
            self.assertEqual((status, result["state"]), (200, "staged"))
            upload = transfers[-1]
            self.assertEqual(b"".join(upload.sent), blob)
            self.assertLessEqual(max(map(len, upload.sent)), 65536)
            self.assertEqual(upload.headers["Authorization"], "Bearer private-pair-token")
            self.assertEqual(upload.target, "/api/firmware")
            self.assertTrue(upload.closed)
            await self._request("POST", "/api/robot/recording?robot_id=ainekio-test-01",
                {"op":"start"}, cookie=cookie, csrf=csrf)
            self.assertEqual((transfers[-1].target, transfers[-1].body), ("/api/recording", "start"))
            feedback_route = "/api/robot/servo-feedback?robot_id=ainekio-test-01"
            self.assertEqual((await self._request("GET", feedback_route))[0], 401)
            self.assertEqual((await self._request("POST", feedback_route, {"op":"configure"}, cookie=cookie))[0], 403)
            await self._request("GET", feedback_route, cookie=cookie)
            self.assertEqual(transfers[-1].target, "/api/servo-feedback")
            capture = {"op":"capture", "joint":11, "point":1, "pulse_us":1650,
                       "raw":2111, "scan":45, "revision":3}
            await self._request("POST", feedback_route, capture, cookie=cookie, csrf=csrf)
            self.assertEqual(transfers[-1].target, "/api/servo-feedback")
            self.assertEqual(json.loads(transfers[-1].body), capture)
            self.assertEqual(transfers[-1].headers["Content-Type"], "application/json")
            self.assertEqual(transfers[-1].headers["Authorization"], "Bearer private-pair-token")
            rest_route = "/api/robot/idle-rest?robot_id=ainekio-test-01"
            self.assertEqual((await self._request("GET", rest_route))[0], 401)
            rest = {"op": "configure", "seconds": 240}
            self.assertEqual((await self._request("POST", rest_route, rest, cookie=cookie))[0], 403)
            await self._request("POST", rest_route, rest, cookie=cookie, csrf=csrf)
            self.assertEqual(transfers[-1].target, "/api/idle-rest")
            self.assertEqual(json.loads(transfers[-1].body), rest)
            name = "video-1234abcd-00000001.avi"
            reply.update(bytes=blob, headers={"Content-Type":"video/x-msvideo", "X-Recording-Bytes":str(len(blob))})
            status, raw, headers = await self._raw_request("GET", route + "&name=" + name, cookie=cookie)
            self.assertEqual((status, raw), (200, blob))
            self.assertEqual(headers["content-length"], str(len(blob)))
            self.assertIn(name, headers["content-disposition"])
            self.assertEqual(transfers[-1].target, "/api/recordings?name=" + name)
            reply.update(bytes=b"previous boot: panic\ncurrent boot: accepted\n", headers={"Content-Type":"text/plain"})
            status, raw, headers = await self._raw_request("GET", "/api/robot/logs?robot_id=ainekio-test-01", cookie=cookie)
            self.assertEqual((status, raw), (200, reply["bytes"]))
            self.assertEqual(transfers[-1].target, "/api/logs")
            self.assertEqual(headers["content-type"], "text/plain")
            count = len(transfers)
            self.assertEqual((await self._request("GET", route + "&name=../settings", cookie=cookie))[0], 409)
            self.assertEqual(len(transfers), count)
            reply.update(bytes=b'{"error":"pairing_token_required"}', status=401, headers={})
            status, result, _ = await self._request("GET", route, cookie=cookie)
            self.assertEqual((status, result["error"]), (502, "pairing_token_required"))
        self.assertTrue(all(call == ("maintenance_address", "ainekio-test-01") for call in self.gateway.calls))

    async def test_login_survives_restart_and_logout_stays_revoked(self) -> None:
        cookie, csrf = await self._login()
        await self._restart_dashboard()
        status, payload, _ = await self._request("GET", "/api/session", cookie=cookie)
        self.assertEqual((status, payload["csrf"]), (200, csrf))
        status, _, headers = await self._raw_request("GET", "/login", cookie=cookie)
        self.assertEqual((status, headers["location"]), (303, "/"))
        status, _, _ = await self._request("POST", "/api/logout", {}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        await self._restart_dashboard()
        status, _, _ = await self._request("GET", "/api/session", cookie=cookie)
        self.assertEqual(status, 401)

    async def test_network_toggle_uses_existing_auth_and_persists_without_robot_commands(self):
        process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        with patch("gateway.hotspot.asyncio.create_subprocess_exec", AsyncMock(return_value=process)) as execute, \
                patch.object(self.hotspot, "_availability", return_value=None):
            status, _, _ = await self._request("POST", "/api/settings/network", {"hotspot": True})
            self.assertEqual(status, 401)
            cookie, csrf = await self._login()
            status, _, _ = await self._request("POST", "/api/settings/network", {"hotspot": True}, cookie=cookie)
            self.assertEqual(status, 403)
            execute.assert_not_awaited()
            status, payload, _ = await self._request("POST", "/api/settings/network", {"hotspot": True}, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 200)
            self.assertEqual(payload["host_network"], {"hotspot": True, "available": True, "error": None})
            self.assertEqual(self.hotspot.env_file.read_text(), "AINEKIO_HOTSPOT=1\n")
            status, snapshot, _ = await self._request("GET", "/api/status", cookie=cookie)
            self.assertEqual(snapshot["host_network"], {"hotspot": True, "available": True, "error": None})
            self.assertEqual(self.gateway.calls, [])
            self.assertEqual(execute.await_args.args, ("systemctl", "--no-ask-password", "start", "ainekio-hotspot.target", "ainekio-hotspot-dhcp.service"))

    async def test_status_exposes_sleep_stale_hotspot_instead_of_claiming_enabled_means_working(self):
        cookie, _ = await self._login()
        self.hotspot.enabled = True
        with patch.object(self.hotspot, "_availability", return_value="Robot hotspot is not broadcasting"):
            status, payload, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(payload["host_network"], {
            "hotspot": True, "available": False, "error": "Robot hotspot is not broadcasting",
        })

    async def test_network_service_failure_is_visible_and_preserves_saved_mode(self):
        process = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", b"Missing hotspot service")))
        cookie, csrf = await self._login()
        with patch("gateway.hotspot.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            status, payload, _ = await self._request("POST", "/api/settings/network", {"hotspot": True}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 409)
        self.assertIn("Missing hotspot service", payload["error"])
        self.assertFalse(self.hotspot.enabled)
        self.assertFalse(self.hotspot.env_file.exists())

    async def test_status_labels_each_robot_by_its_connection_not_selected_hotspot_mode(self):
        robots = {
            "hotspot-robot": {"local_address": "10.42.77.1", "transport": "lan"},
            "home-robot": {"local_address": "192.168.0.88", "transport": "lan"},
            "remote-robot": {"local_address": "10.42.77.1", "transport": "relay"},
            "unknown-network": {"local_address": "127.0.0.1", "transport": "lan"},
        }
        cookie, _ = await self._login()
        with patch.object(self.gateway, "status_snapshot", AsyncMock(return_value={"robots": robots})), \
             patch.object(self.hotspot, "connection_networks", return_value={
                 "10.42.77.1": "Ainekio-Robot", "192.168.0.88": "CenturyLink3059",
             }):
            status, payload, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(payload["robots"]["hotspot-robot"]["connection_ssid"], "Ainekio-Robot")
        self.assertEqual(payload["robots"]["home-robot"]["connection_ssid"], "CenturyLink3059")
        self.assertNotIn("connection_ssid", payload["robots"]["remote-robot"])
        self.assertNotIn("connection_ssid", payload["robots"]["unknown-network"])
        self.assertEqual(self.gateway.calls, [])

    async def test_dashboard_error_is_saved_without_request_credentials(self) -> None:
        path = Path(self.temporary_directory.name) / "operations.jsonl"
        self.server.audit_log = AuditLog(path)

        async def reject(*_args, **_kwargs):
            raise ActionExpiredError("fresh body clock required before dispatch")

        self.gateway.queue_intent = reject
        cookie, csrf = await self._login()
        status, response, _ = await self._request("POST", "/api/intent",
            {"name": "walk", "params": {"speed": 150}, "password": "do-not-save"},
            cookie=cookie, csrf=csrf)
        self.assertEqual(status, 409)
        self.assertEqual(response["error"], "fresh body clock required before dispatch")
        saved = path.read_text()
        row = json.loads(saved.splitlines()[-1])
        self.assertEqual(row["event"], "dashboard_request_failed")
        self.assertEqual(row["path"], "/api/intent")
        self.assertEqual(row["name"], "walk")
        self.assertEqual(row["error_type"], "ActionExpiredError")
        self.assertNotIn("do-not-save", saved)

    async def test_password_change_requires_session_csrf_and_current_password(self) -> None:
        payload = {"current_password": self.password, "new_password": "new-operator-password", "confirm_password": "new-operator-password"}
        status, _, _ = await self._request("POST", "/api/settings/password", payload)
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/settings/password", payload, cookie=cookie)
        self.assertEqual(status, 403)
        for changes, expected in [
            ({"current_password": "incorrect-password"}, 403),
            ({"confirm_password": "different-password"}, 400),
            ({"new_password": None}, 400),
            ({"current_password": None}, 400),
        ]:
            status, _, _ = await self._request("POST", "/api/settings/password", {**payload, **changes}, cookie=cookie, csrf=csrf)
            self.assertEqual(status, expected)
            self.assertTrue(self.password_store.verify(self.password))

    async def test_owner_chosen_passwords_can_be_saved_and_used_after_restart(self) -> None:
        cookie, csrf = await self._login()
        current = self.password
        for password in (self.password, "a", "long" * 100, "  café 🔑  ", "", "after-blank"):
            with self.subTest(password_length=len(password)):
                status, _, _ = await self._request("POST", "/api/settings/password", {
                    "current_password": current, "new_password": password, "confirm_password": password,
                }, cookie=cookie, csrf=csrf)
                self.assertEqual(status, 200)
                await self._restart_dashboard()
                status, _, _ = await self._request("POST", "/api/login", {"password": password})
                self.assertEqual(status, 200)
                status, _, _ = await self._request("POST", "/api/login", {"password": password + "incorrect"})
                self.assertEqual(status, 401)
                current = password

    async def test_password_change_keeps_current_browser_and_revokes_others_across_restart(self) -> None:
        cookie, csrf = await self._login()
        other_cookie, _ = await self._login()
        new_password = "new-operator-password"
        status, _, _ = await self._request("POST", "/api/settings/password", {
            "current_password": self.password, "new_password": new_password, "confirm_password": new_password,
        }, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertTrue(self.password_store.verify(new_password))
        self.assertFalse(self.password_store.verify(self.password))
        entries = self.server.audit_log.entries()
        self.assertTrue(any(entry["event"] == "dashboard_password_changed" for entry in entries))
        audit = json.dumps(entries)
        self.assertNotIn(self.password, audit)
        self.assertNotIn(new_password, audit)
        self.password_store.initialize(password=self.password)
        await self._restart_dashboard()
        self.assertTrue(self.password_store.verify(new_password))
        status, payload, _ = await self._request("GET", "/api/session", cookie=cookie)
        self.assertEqual((status, payload["csrf"]), (200, csrf))
        status, _, _ = await self._request("GET", "/api/session", cookie=other_cookie)
        self.assertEqual(status, 401)
        status, _, _ = await self._request("POST", "/api/login", {"password": self.password})
        self.assertEqual(status, 401)
        status, _, _ = await self._request("POST", "/api/login", {"password": new_password})
        self.assertEqual(status, 200)

    async def test_robot_settings_requires_auth_csrf_and_explicit_restart(self):
        payload = {"op": "security", "robot_id": "ainekio-test-01", "revision": 0, "setup_password": "setup-secret"}
        status, _, _ = await self._request("POST", "/api/settings/robot", payload)
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/settings/robot", payload, cookie=cookie)
        self.assertEqual(status, 403)
        status, response, _ = await self._request("POST", "/api/settings/robot", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertTrue(response["settings"]["pending_restart"])
        self.assertNotIn("setup-secret", json.dumps(self.server.audit_log.entries()))
        restart = {"op": "apply", "robot_id": "ainekio-test-01", "revision": 1}
        status, _, _ = await self._request("POST", "/api/settings/robot", restart, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 400)
        status, _, _ = await self._request("POST", "/api/settings/robot", {**restart, "confirmed": True}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)

    async def test_self_leveling_save_returns_selected_robot_readback(self):
        payload={"robot_id":"ainekio-test-01","op":"save","enabled":False}
        status,_,_=await self._request("POST","/api/balance",payload)
        self.assertEqual(status,401)
        cookie,csrf=await self._login()
        status,_,_=await self._request("POST","/api/balance",payload,cookie=cookie)
        self.assertEqual(status,403)
        status,response,_=await self._request("POST","/api/balance",payload,cookie=cookie,csrf=csrf)
        self.assertEqual(status,200)
        self.assertFalse(response["balance"]["enabled"])
        self.assertTrue(response["balance"]["saved"])
        self.assertEqual(response["seq"],response["balance"]["seq"])
        self.assertEqual(self.gateway.calls[-1],("balance",("save",{"enabled":False},{"robot_id":"ainekio-test-01"})))

    async def test_joint_speed_limit_save_requires_login_and_csrf_and_returns_readback(self):
        payload={"robot_id":"ainekio-test-01","op":"save","joint_speed_limit_deg_s":900}
        status,_,_=await self._request("POST","/api/motion-speed",payload)
        self.assertEqual(status,401)
        cookie,csrf=await self._login()
        status,_,_=await self._request("POST","/api/motion-speed",payload,cookie=cookie)
        self.assertEqual(status,403)
        status,response,_=await self._request("POST","/api/motion-speed",payload,cookie=cookie,csrf=csrf)
        self.assertEqual(status,200)
        self.assertEqual(response["motion_speed"]["joint_speed_limit_deg_s"],900)
        self.assertTrue(response["motion_speed"]["joint_speed_limit_saved"])
        self.assertEqual(response["seq"],response["motion_speed"]["seq"])
        self.assertEqual(self.gateway.calls[-1],("motion_speed",("save",{"joint_speed_limit_deg_s":900},{"robot_id":"ainekio-test-01"})))

    async def test_camera_controls_forward_independent_snapshot_resolution(self):
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/camera",
            {"robot_id": "ainekio-test-01", "on": True, "fps": 5, "res": "QVGA", "snapshot_res": "XGA"},
            cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(self.gateway.calls[-1], ("camera", {"robot_id": "ainekio-test-01", "on": True,
            "fps": 5, "resolution": "QVGA", "snapshot_resolution": "XGA"}))

    async def test_visual_target_configuration_keeps_source_pixels_and_uses_existing_authentication(self):
        from types import SimpleNamespace
        import base64
        requests = []
        async def configure(request):
            requests.append(request)
            return {"operation": request["operation"], "queryId": request["requestId"], "classes": ["keys"], "tracking": True}
        self.server.camera_recognition = SimpleNamespace(configure_vision=configure)
        data_url = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8" + b"x" * 20000 + b"\xff\xd9").decode()
        payload = {"operation": "select", "description": "keys", "box": {"x": .1, "y": .2, "width": .3, "height": .4},
                   "frame": {"id": "retained-browser-frame", "dataUrl": data_url}}
        status, _, _ = await self._request("POST", "/api/vision/target", payload)
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/vision/target", payload, cookie=cookie)
        self.assertEqual(status, 403)
        status, response, _ = await self._request("POST", "/api/vision/target", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(requests[0]["frame"], payload["frame"])
        self.assertEqual(response["queryId"], requests[0]["requestId"])
        self.assertEqual(self.gateway.calls, [])

    async def test_login_sets_bounded_hardened_session_cookie(self) -> None:
        status, payload, headers = await self._request(
            "POST",
            "/api/login",
            {"password": self.password},
        )

        self.assertEqual(status, 200)
        self.assertTrue(payload["csrf"])
        cookie = headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Max-Age=2592000", cookie)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["x-frame-options"], "DENY")

    async def test_session_and_csrf_are_required_for_commands(self) -> None:
        status, payload, _headers = await self._request("POST", "/api/stop", {})
        self.assertEqual((status, payload["error"]), (401, "authentication_required"))

        cookie, csrf = await self._login()
        status, payload, _headers = await self._request(
            "POST",
            "/api/stop",
            {},
            cookie=cookie,
        )
        self.assertEqual((status, payload["error"]), (403, "csrf"))

        status, payload, _headers = await self._request(
            "POST",
            "/api/stop",
            {"robot_id": "ainekio-test-01"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["seq"], 1)
        self.assertEqual(
            self.gateway.calls[0],
            (
                "stop",
                {"robot_id": "ainekio-test-01", "detach": False},
            ),
        )

        status, payload, _headers = await self._request(
            "POST",
            "/api/detach",
            {"robot_id": "ainekio-test-01"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["seq"], 2)
        self.assertEqual(
            self.gateway.calls[1],
            (
                "stop",
                {"robot_id": "ainekio-test-01", "detach": True},
            ),
        )

    async def test_body_calibration_requires_operator_session_and_returns_readback(self) -> None:
        payload = {"op": "move", "id": 11, "pulse_us": 1505, "robot_id": "p4"}
        status, _, _ = await self._request("POST", "/api/calibration/body", payload)
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/calibration/body", payload, cookie=cookie)
        self.assertEqual(status, 403)
        self.assertEqual(self.gateway.calls, [])
        status, response, _ = await self._request("POST", "/api/calibration/body", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(len(response["calibration"]["joints"]), 12)
        self.assertEqual(self.gateway.calls[0], ("body_calibration", ("move", {"id": 11, "pulse_us": 1505}, {"robot_id": "p4"})))
        mapping = {"id": 7, "channel": 7, "home_us": 1505,
                   "invert": True, "home_cd": -1245, "us_per_degree": 11.111111}
        status, response, _ = await self._request("POST", "/api/calibration/body",
            {"op": "set", "robot_id": "p4", **mapping}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(self.gateway.calls[-1], ("body_calibration", ("set", mapping, {"robot_id": "p4"})))
        status, _, _ = await self._request("POST", "/api/diagnostics/output", {"op": "run"}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 400)

    async def test_storage_clear_requires_session_csrf_and_explicit_confirmation(self) -> None:
        status, _, _ = await self._request("POST", "/api/storage", {"op": "clear", "confirmed": True})
        self.assertEqual(status, 401)
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/storage", {"op": "clear", "confirmed": True}, cookie=cookie)
        self.assertEqual(status, 403)
        status, _, _ = await self._request("POST", "/api/storage", {"op": "clear"}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 400)
        self.assertEqual(self.gateway.calls, [])
        status, response, _ = await self._request("POST", "/api/storage", {"op": "clear", "confirmed": True, "robot_id": "p4"}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertTrue(response["storage"]["mounted"])
        self.assertEqual(self.gateway.calls[0], ("storage", ("clear", {"robot_id": "p4"})))

    async def test_login_is_rate_limited_after_five_failures(self) -> None:
        for _ in range(5):
            status, _payload, _headers = await self._request(
                "POST",
                "/api/login",
                {"password": "incorrect-password"},
            )
            self.assertEqual(status, 401)

        status, payload, _headers = await self._request(
            "POST",
            "/api/login",
            {"password": self.password},
        )
        self.assertEqual((status, payload["error"]), (429, "rate_limited"))

    async def test_generated_robot_token_is_returned_once_and_persisted(self) -> None:
        cookie, csrf = await self._login()
        status, payload, _headers = await self._request(
            "POST",
            "/api/tokens/generate",
            {"robot_id": "new-body"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(status, 200)
        token = str(payload["token"])
        self.assertEqual(self.token_store.snapshot(), {"new-body": token})

        await asyncio.sleep(0)
        self.assertEqual(self.gateway.tokens, {"new-body": token})
        status, status_payload, _headers = await self._request(
            "GET",
            "/api/status",
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(status_payload["token_robot_ids"], ["new-body"])
        self.assertNotIn(token, json.dumps(status_payload))

    async def test_calibration_diagnostics_use_named_joints_and_calibration_messages(self) -> None:
        cookie, csrf = await self._login()

        for path, payload in (
            ("/api/calibration/mode", {"mode": "calibrate"}),
            ("/api/calibration/servo", {"id": 4, "deg": 93.5, "ms": 400}),
            (
                "/api/calibration/limits",
                {"id": 4, "min": 20.0, "center": 91.0, "max": 160.0, "invert": True},
            ),
            ("/api/calibration/neutral", {}),
            ("/api/calibration/save", {}),
            ("/api/calibration/detach", {}),
        ):
            status, _payload, _headers = await self._request(
                "POST",
                path,
                {**payload, "robot_id": "ainekio-test-01"},
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(status, 200, path)

        call_names = [name for name, _value in self.gateway.calls]
        self.assertEqual(call_names.count("servo"), 9)
        self.assertIn("mode", call_names)
        self.assertIn("limits", call_names)
        self.assertIn("cal_save", call_names)
        self.assertEqual(call_names[-1], "stop")
        self.assertEqual(
            self.gateway.calls[-1][1],
            {"robot_id": "ainekio-test-01", "detach": True},
        )

        status, payload, _headers = await self._request(
            "GET",
            "/api/status",
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            [joint["label"] for joint in payload["joint_contract"]["joints"]],
            ["R1", "R2", "L1", "L2", "R4", "R3", "L3", "L4"],
        )

    async def test_audio_adjustment_api_forwards_optional_settings(self) -> None:
        cookie, csrf = await self._login()
        status, _, _ = await self._request("POST", "/api/microphone",
            {"robot_id": "ainekio-test-01", "on": True, "gate": "wake", "gain_db": 36,
                "vad_mode": 1, "silence_ms": 2000, "max_recording_ms": 15000}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(self.gateway.calls[-1], ("microphone", {"robot_id": "ainekio-test-01",
            "on": True, "gate": "wake", "gain_db": 36, "vad_mode": 1, "silence_ms": 2000, "max_recording_ms": 15000}))

        # When microphone is already on, /api/wake sends only wake configuration.
        self.gateway.audio_input = {"on": True, "gate": "wake", "wake_enabled": False}
        status, _, _ = await self._request("POST", "/api/wake",
            {"robot_id": "ainekio-test-01", "enabled": True, "model": "ainekio", "threshold": 0.4}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(self.gateway.calls[-1], ("wake", {"robot_id": "ainekio-test-01",
            "enabled": True, "model": "ainekio", "threshold": 0.4}))

        # When microphone is off, enabling /api/wake also arms the microphone in wake-gated mode.
        self.gateway.audio_input = {"on": False, "gate": "wake", "wake_enabled": True}
        status, _, _ = await self._request("POST", "/api/wake",
            {"robot_id": "ainekio-test-01", "enabled": True, "model": "ainekio", "threshold": 0.4}, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertEqual(self.gateway.calls[-2:], [
            ("wake", {"robot_id": "ainekio-test-01", "enabled": True, "model": "ainekio", "threshold": 0.4}),
            ("microphone", {"robot_id": "ainekio-test-01", "on": True, "gate": "wake"}),
        ])
        for path, values in (
            ("/api/microphone", {"on": True, "gate": "wake", "gain_db": True}),
            ("/api/microphone", {"on": True, "gate": "wake", "silence_ms": True}),
            ("/api/wake", {"enabled": True, "model": "ainekio", "threshold": "high"}),
        ):
            status, _, _ = await self._request("POST", path, values, cookie=cookie, csrf=csrf)
            self.assertEqual(status, 400)

    async def test_wake_configuration_api_requires_auth_and_forwards_model(self) -> None:
        cookie, csrf = await self._login()
        status, payload, _headers = await self._request(
            "POST",
            "/api/wake",
            {
                "robot_id": "ainekio-test-01",
                "enabled": False,
                "model": "ainekio",
            },
            cookie=cookie,
            csrf=csrf,
        )

        self.assertEqual(status, 200)
        self.assertEqual(payload["seq"], 1)
        self.assertEqual(
            self.gateway.calls[-1],
            (
                "wake",
                {
                    "enabled": False,
                    "model": "ainekio",
                    "robot_id": "ainekio-test-01",
                },
            ),
        )

    async def test_speaker_test_accepts_bounded_variable_volume(self) -> None:
        cookie, csrf = await self._login()
        status, payload, _headers = await self._request(
            "POST",
            "/api/speaker-test",
            {
                "robot_id": "ainekio-test-01",
                "volume_percent": 25,
            },
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["seq"], 1)
        call_name, call_value = self.gateway.calls[-1]
        self.assertEqual(call_name, "tts")
        frames, kwargs = call_value
        self.assertEqual(len(frames), 100)
        self.assertEqual(kwargs, {"robot_id": "ainekio-test-01"})
        samples = struct.unpack("<320h", frames[0])
        self.assertGreater(max(abs(sample) for sample in samples), 8000)
        self.assertLessEqual(max(abs(sample) for sample in samples), 8192)

        status, _payload, _headers = await self._request(
            "POST", "/api/speaker-test",
            {"robot_id": "ainekio-test-01", "volume_percent": 100},
            cookie=cookie, csrf=csrf,
        )
        self.assertEqual(status, 200)
        full_frames, _kwargs = self.gateway.calls[-1][1]
        full_samples = struct.unpack("<320h", full_frames[0])
        self.assertEqual(max(full_samples), 32767)
        self.assertEqual(min(full_samples), -32767)

        for invalid_volume in (0, 101):
            status, invalid_payload, _headers = await self._request(
                "POST",
                "/api/speaker-test",
                {
                    "robot_id": "ainekio-test-01",
                    "volume_percent": invalid_volume,
                },
                cookie=cookie,
                csrf=csrf,
            )
            self.assertEqual(status, 400)
            self.assertIn("between 1 and 100", str(invalid_payload["error"]))

    async def test_dashboard_serves_latest_authenticated_camera_frame(self) -> None:
        status, payload, _headers = await self._request(
            "GET",
            "/api/camera/frame?robot_id=ainekio-test-01",
        )
        self.assertEqual((status, payload["error"]), (401, "authentication_required"))

        cookie, _csrf = await self._login()
        jpeg = b"\xff\xd8camera-frame\xff\xd9"
        for callback in self.gateway.frame_callbacks:
            callback(
                {
                    "robot_id": "ainekio-test-01",
                    "frame_type": CAMERA_JPEG_FRAME_TYPE,
                    "counter": 17,
                    "payload": jpeg,
                }
            )

        status, body, headers = await self._raw_request(
            "GET",
            "/api/camera/frame?robot_id=ainekio-test-01",
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, jpeg)
        self.assertEqual(headers["content-type"], "image/jpeg")
        self.assertEqual(headers["x-ainekio-camera-counter"], "17")
        self.assertIn("img-src 'self' blob:", headers["content-security-policy"])

    async def test_requested_snapshot_survives_preview_and_requires_matching_epoch(self):
        cookie, _ = await self._login()
        frame = {'robot_id': 'ainekio-test-01', 'frame_type': CAMERA_JPEG_FRAME_TYPE,
                 'epoch': 8, 'counter': 20, 'payload': b'still',
                 'camera_metadata': {'origin': 'request', 'origin_id': 42}}
        self.server._record_camera_frame(frame)
        self.server._record_camera_frame({**frame, 'counter': 21, 'payload': b'preview', 'camera_metadata': {}})
        status, body, headers = await self._raw_request('GET',
            '/api/camera/frame?robot_id=ainekio-test-01&epoch=8&request_seq=42', cookie=cookie)
        self.assertEqual((status, body), (200, b'still'))
        self.assertEqual(headers['x-ainekio-camera-origin-id'], '42')
        self.assertEqual(headers['x-ainekio-camera-epoch'], '8')
        self.assertIsNone(self.server.wait_for_camera_frame('ainekio-test-01', None,
            timeout=0, request_sequence=42, epoch=9))
        self.assertIsNone(self.server.wait_for_camera_frame('ainekio-test-01', None,
            timeout=0, request_sequence=43, epoch=8))

    async def test_dashboard_defaults_to_physical_camera_panel(self) -> None:
        cookie, _csrf = await self._login()
        status, body, _headers = await self._raw_request("GET", "/", cookie=cookie)

        self.assertEqual(status, 200)
        html = body.decode("utf-8")
        self.assertIn('id="camera-view-title"', html)
        self.assertNotIn('id="simulator-frame"', html)
        self.assertIn('id="speaker-test-form"', html)
        self.assertIn('id="speaker-test-volume"', html)
        self.assertIn('name="volume_percent"', html)
        for form in ("camera-form", "recognition-form", "behavior-control-form"):
            self.assertIn(f'id="{form}"', html)
        for workspace in ("camera", "recognition", "events", "metahuman", "recordings", "firmware", "calibration"):
            self.assertIn(f'data-workspace="{workspace}"', html)
            self.assertIn(f'data-workspace-panel="{workspace}"', html)
        self.assertIn('data-intent="sit">Sit · bored</button>', html)
        self.assertIn('data-emote="number_one">#1 · hydrant</button>', html)
        self.assertIn('data-emote="number_two">#2 · squat</button>', html)

    async def test_hd_exposure_settings_are_saved_and_restored_through_camera_owner(self):
        cookie, csrf = await self._login()
        payload = {"robot_id": "robot", "on": True, "fps": 3, "res": "960P", "snapshot_res": "AUTO",
            "exposure_us": 50000, "gain_x16": 64, "jpeg_quality": 85}
        status, _, _ = await self._request("POST", "/api/camera", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        saved = self.server.control_settings["cameras"]["robot"]
        self.assertEqual(saved["gain_x16"], 64)
        self.assertEqual(saved["exposure_us"], 50000)
        self.assertEqual(saved["resolution"], "960P")
        await self.server.restore_camera({"t": "connection", "status": "connected", "robot_id": "robot"})
        self.assertEqual(self.gateway.calls[-1], ("camera", {"robot_id": "robot", **saved}))
        self.assertTrue(all(call[0] == "camera" for call in self.gateway.calls))

    async def test_motion_exposure_is_saved_restored_and_rejections_preserve_saved_settings(self):
        cookie, csrf = await self._login()
        payload = {"robot_id": "robot", "on": True, "fps": 5, "res": "VGA", "max_exposure_us": 10000}
        self.assertEqual((await self._request("POST", "/api/camera", payload, cookie=cookie))[0], 403)
        self.assertNotIn("robot", self.server.control_settings["cameras"])
        code, _, _ = await self._request("POST", "/api/camera", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(code, 200)
        saved = self.server.control_settings["cameras"]["robot"]
        self.assertEqual(saved, {"on": True, "fps": 5, "resolution": "VGA", "max_exposure_us": 10000})
        self.assertEqual(json.loads(self.server.control_settings_path.read_text())["cameras"]["robot"], saved)
        await self.server.restore_camera({"t": "connection", "status": "connected", "robot_id": "robot"})
        self.assertEqual(self.gateway.calls[-1], ("camera", {"robot_id": "robot", **saved}))
        self.assertTrue(all(call[0] == "camera" for call in self.gateway.calls))
        original = self.gateway.set_camera
        for error in ("camera_motion_exposure_v1 is required", "Exposure ceiling is shorter than a sensor line"):
            self.gateway.set_camera = AsyncMock(side_effect=GatewayError(error))
            code, result, _ = await self._request("POST", "/api/camera", {**payload, "max_exposure_us": 1}, cookie=cookie, csrf=csrf)
            self.assertEqual(code, 409)
            self.assertIn(error, result["error"])
            self.gateway.set_camera.assert_awaited_once_with(robot_id="robot", wait_for_ack=True,
                on=True, fps=5, resolution="VGA", max_exposure_us=1)
            self.assertEqual(json.loads(self.server.control_settings_path.read_text())["cameras"]["robot"], saved)
        self.gateway.set_camera = original
        code, _, _ = await self._request("POST", "/api/camera", {**payload, "max_exposure_us": 0}, cookie=cookie, csrf=csrf)
        self.assertEqual(code, 200)
        self.assertEqual(self.server.control_settings["cameras"]["robot"]["max_exposure_us"], 0)

    async def test_body_event_controls_are_authenticated_saved_and_applied_per_robot(self):
        from gateway.body_events import DEFAULTS
        cookie, csrf = await self._login()
        settings = {**DEFAULTS, "tip_degrees": 65, "rapid_enabled": False, "motion_cooldown_s": 2.5}
        payload = {"robot_id": "p4", "settings": settings}
        self.assertEqual((await self._request("POST", "/api/body-events", payload, cookie=cookie))[0], 403)
        result = await self._request("POST", "/api/body-events", payload, cookie=cookie, csrf=csrf)
        self.assertEqual(result[0], 200)
        self.assertEqual(self.gateway.body_events.config("p4"), settings)
        self.assertEqual(self.gateway.body_events.config("other"), DEFAULTS)
        self.assertEqual(self.gateway.calls, [])
        reloaded = start_dashboard_server("127.0.0.1", 0, gateway=self.gateway,
            event_loop=asyncio.get_running_loop(), password_store=self.password_store, token_store=self.token_store)
        try:
            self.assertEqual(reloaded.control_settings["body_events"]["p4"], settings)
            self.assertEqual(self.gateway.body_events.config("p4"), settings)
        finally:
            reloaded.server_close()
        invalid = {**payload, "settings": {**settings, "tip_clear_degrees": 70}}
        self.assertEqual((await self._request("POST", "/api/body-events", invalid, cookie=cookie, csrf=csrf))[0], 400)
        self.assertEqual(self.gateway.body_events.config("p4"), settings)

    async def test_recognition_switch_and_camera_choices_persist_without_movement(self) -> None:
        cookie, csrf = await self._login()
        plugin = SimpleNamespace(enabled=True, max_frame_age_s=1, metrics=lambda: {})
        plugin.set_enabled = lambda value: setattr(plugin, "enabled", value)
        self.server.camera_recognition = plugin
        self.assertEqual((await self._request("POST", "/api/recognition", {"enabled": False}, cookie=cookie))[0], 403)
        self.assertEqual((await self._request("POST", "/api/recognition", {"enabled": False}, cookie=cookie, csrf=csrf))[0], 200)
        self.assertFalse(plugin.enabled)
        self.assertEqual(self.gateway.calls, [])
        response = await self._request("POST", "/api/camera", {"robot_id": "robot-1", "on": False,
            "fps": 2, "res": "QVGA"}, cookie=cookie, csrf=csrf)
        self.assertEqual(response[0], 200)
        self.assertTrue(response[1]["saved"])
        reloaded = start_dashboard_server("127.0.0.1", 0, gateway=self.gateway,
            event_loop=asyncio.get_running_loop(), password_store=self.password_store, token_store=self.token_store)
        try:
            self.assertFalse(reloaded.control_settings["recognition"])
            self.assertFalse(reloaded.control_settings["cameras"]["robot-1"]["on"])
            before = len(self.gateway.calls)
            await reloaded.restore_camera({"t": "connection", "status": "connected", "robot_id": "robot-1"})
            self.assertEqual(len(self.gateway.calls), before + 1)
            self.assertEqual(self.gateway.calls[-1][0], "camera")
        finally:
            reloaded.server_close()

        status, body, _headers = await self._raw_request(
            "GET",
            "/assets/dashboard.css",
            cookie=cookie,
        )
        self.assertEqual(status, 200)
        css = body.decode("utf-8")
        self.assertIn(".camera-frame { width: 100%; height: auto;", css)
        self.assertNotIn(".camera-frame { width: 100%; height: 100%;", css)

    async def test_face_library_assets_and_independent_expression_command(self) -> None:
        cookie, csrf = await self._login()
        status, body, _ = await self._raw_request("GET", "/assets/faces/catalog.json", cookie=cookie)
        self.assertEqual(status, 200)
        catalog = json.loads(body)
        names = {face["name"] for face in catalog}
        import re
        definitions = Path(__file__).resolve().parents[1] / "Slave/software/faces/faces.def"
        self.assertEqual(names, set(re.findall(r"^FACE\((\w+),", definitions.read_text(), re.MULTILINE)))
        self.assertTrue({"default", "happy", "love", "curious", "run"}.issubset(names))
        for name in names:
            for extension, signature in (("png", b"\x89PNG"), ("webp", b"RIFF")):
                status, image, _ = await self._raw_request("GET", f"/assets/faces/{name}.{extension}", cookie=cookie)
                self.assertEqual(status, 200)
                self.assertTrue(image.startswith(signature))
        before = len(self.gateway.calls)
        status, result, _ = await self._request("POST", "/api/intent",
            {"robot_id": "ainekio-test-01", "name": "face", "params": {"expr": "run"}},
            cookie=cookie, csrf=csrf)
        self.assertEqual(status, 200)
        self.assertIn("seq", result)
        self.assertEqual(len(self.gateway.calls), before + 1)
        name, payload = self.gateway.calls[-1]
        self.assertEqual(name, "intent")
        self.assertEqual(payload[0], "face")
        self.assertEqual(payload[1], {"expr": "run"})

    async def test_cockpit_metahuman_stream_status_and_clear_endpoint(self) -> None:
        stream_messages = [
            {
                "id": "msg-1",
                "text": "Camera feed online. Ready in Cockpit.",
                "role": "assistant",
                "source": "environment",
                "timestamp": "2026-11-16T18:05:00Z",
            }
        ]
        bridge = SimpleNamespace(
            connection_status=lambda: {
                "connected": True,
                "lastAudioResult": None,
                "messages": list(stream_messages),
            },
            clear_text_stream=lambda: stream_messages.clear(),
        )
        self.server.environment_adapter = bridge

        self.assertEqual((await self._request("POST", "/api/metahuman-stream", {"op": "clear"}))[0], 401)
        cookie, csrf = await self._login()

        status_code, status_payload, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertEqual(status_code, 200)
        self.assertTrue(status_payload["metahuman"]["connected"])
        self.assertEqual(len(status_payload["metahuman"]["messages"]), 1)
        self.assertEqual(status_payload["metahuman"]["messages"][0]["text"], "Camera feed online. Ready in Cockpit.")

        self.assertEqual((await self._request("POST", "/api/metahuman-stream", {"op": "clear"}, cookie=cookie))[0], 403)
        self.assertEqual(
            (await self._request("POST", "/api/metahuman-stream", {"op": "invalid"}, cookie=cookie, csrf=csrf))[0],
            400,
        )
        clear_code, clear_payload, _ = await self._request(
            "POST",
            "/api/metahuman-stream",
            {"op": "clear"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(clear_code, 200)
        self.assertEqual(clear_payload, {"ok": True, "messages": []})
        _, status_after, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertEqual(status_after["metahuman"]["messages"], [])
        self.assertEqual(self.gateway.calls, [], "Cockpit stream controls must never send physical robot commands")

        html_code, html_bytes, _ = await self._raw_request("GET", "/", cookie=cookie)
        self.assertEqual(html_code, 200)
        html = html_bytes.decode("utf-8")
        self.assertIn('id="cockpit-stream-panel"', html)
        self.assertIn('id="cockpit-stream-toggle"', html)

        css_code, css_bytes, _ = await self._raw_request("GET", "/assets/dashboard.css", cookie=cookie)
        self.assertEqual(css_code, 200)
        css = css_bytes.decode("utf-8")
        self.assertIn(".cockpit-stream-panel {", css)
        self.assertIn("background: rgba(10, 16, 22, 0.34);", css)

    async def test_recent_episodes_endpoint_and_cli_projection(self) -> None:
        from gateway.environment_adapter.action_receipts import ActionReceipts
        from gateway.episodes import read_recent_episodes
        from gateway.dashboard.server import freestyle_module

        data_dir = self.server.password_store.path.parent
        receipts = ActionReceipts(str(data_dir / "environment-actions.sqlite"))
        recorder = freestyle_module("recordings").Recorder(data_dir / "freestyle-recordings.sqlite")
        try:
            lease = {"bodyId": "ainekio-01", "executionId": "exec-1", "generation": 1}
            face_lease = {"bodyId": "ainekio-01", "channel": "display", "executionId": "exec-1", "generation": 1}
            # 1) Background faceExpression (excluded by default, included with include_faces=1)
            receipts.receive(
                {"id": "face-1", "type": "faceExpression", "expression": "thinking", "bodyLease": face_lease,
                 "createdAt": "2026-11-25T03:00:00Z"},
                {"id": "ack-face-1", "actionId": "face-1", "type": "accepted"},
            )
            receipts.begin("face-1", {"robotId": "ainekio-test-01", "epoch": 3, "sequence": 1, "kind": "intent", "gatewayInstance": "g1"})
            receipts.queue_feedback({"type": "environment.feedback", "feedback": {
                "id": "res-face-1", "actionId": "face-1", "type": "completed", "message": "done", "timestamp": "2026-11-25T03:00:00.200Z"}})

            # 2) Speech action (PCM compacted on begin)
            receipts.receive(
                {"id": "speech-1", "type": "speechAudio", "sessionId": "s1", "speechId": "sp-1", "durationMs": 600,
                 "pcm": base64.b64encode(b"\x00\x01" * 9600).decode("ascii")},
                {"id": "ack-sp-1", "actionId": "speech-1", "type": "accepted"},
            )
            receipts.begin("speech-1", {"kind": "computer-speech", "gatewayInstance": "g1"})
            receipts.queue_feedback({"type": "environment.feedback", "feedback": {
                "id": "res-sp-1", "actionId": "speech-1", "type": "completed", "message": "speech_played",
                "timestamp": "2026-11-25T03:00:02.000Z", "data": {"playbackTarget": "computer"}}})

            # 3) Freestyle requestMotion action with IMU yaw turn + 4th-wire tracking lag
            job_id = "motion-ep-1"
            receipts.receive(
                {"id": job_id, "type": "requestMotion", "description": "turn right ninety degrees",
                 "bodyLease": {**lease, "generation": 2}, "correlationId": "exec-turn-90",
                 "createdAt": "2026-11-25T03:01:00.000Z"},
                {"id": "ack-m-1", "actionId": job_id, "type": "accepted"},
            )
            receipts.begin(job_id, {"jobId": job_id, "robotId": "ainekio-test-01", "epoch": 3, "kind": "freestyle", "gatewayInstance": "g1"})
            receipts.queue_feedback({"type": "environment.feedback", "feedback": {
                "id": "res-m-1", "actionId": job_id, "type": "completed", "message": "completed",
                "timestamp": "2026-11-25T03:01:04.500Z"}})

            recorder.record("job_started", {"id": job_id, "robot_id": "ainekio-test-01", "epoch": 3,
                "request": "turn right ninety degrees", "state": "executing"},
                robot_id="ainekio-test-01", epoch=3, job_id=job_id)
            recorder.record("generation_completed", {"generation_index": 0, "result": {"program": [
                {"name": "gait", "arguments": {"command": "right", "cycles": 9, "speed_pct": 80}},
            ]}}, robot_id="ainekio-test-01", epoch=3, job_id=job_id)
            recorder.command({"t": "intent", "name": "walk", "dir": "right", "steps": 9, "robot_id": "ainekio-test-01", "epoch": 3, "seq": 50})
            recorder.event({"t": "imu", "robot_id": "ainekio-test-01", "epoch": 3, "imu": {
                "orientation_wxyz": [1.0, 0.0, 0.0, 0.0],
                "joint_feedback": {"map": 2, "usable_mask": 0xFFF, "stalled_joints": 0,
                    "filtered_model_deg": [0.0] * 12, "commanded_model_deg": [6.5] + [0.0] * 11}}})
            recorder.event({"t": "imu", "robot_id": "ainekio-test-01", "epoch": 3, "imu": {
                "orientation_wxyz": [0.70710678, 0.0, 0.0, -0.70710678],
                "joint_feedback": {"map": 2, "usable_mask": 0xFFF, "stalled_joints": 0,
                    "filtered_model_deg": [0.0] * 12, "commanded_model_deg": [0.0] * 12}}})
            recorder.diagnostic({"event": "command_result", "command_type": "intent", "t": "done", "robot_id": "ainekio-test-01", "epoch": 3, "seq": 50})
            recorder.record("operation_completed", {"generation_index": 0, "action_index": 0,
                "before": {"action": {"name": "gait", "arguments": {"command": "right", "cycles": 9, "speed_pct": 80}}, "imu": {"orientation_wxyz": [1.0, 0.0, 0.0, 0.0]}, "joints": {}},
                "after": {"imu": {"orientation_wxyz": [0.70710678, 0.0, 0.0, -0.70710678]}, "joints": {}, "receipts": [{"t": "done", "seq": 50}]}},
                robot_id="ainekio-test-01", epoch=3, job_id=job_id)
            recorder.record("job_finished", {"state": "completed", "error": None, "execute": True},
                robot_id="ainekio-test-01", epoch=3, job_id=job_id)
            recorder.flush()
        finally:
            recorder.close()
            receipts.close()

        import sqlite3 as _sqlite3
        with _sqlite3.connect(data_dir / "freestyle-recordings.sqlite") as _db:
            _db.execute(
                "INSERT INTO evidence (time_ns, kind, robot_id, epoch, sequence, payload) VALUES (?, 'body_event', ?, 3, 50, ?)",
                (1_000_000_000, "ainekio-test-01", json.dumps({"t": "imu", "robot_id": "ainekio-test-01", "epoch": 3,
                    "imu": {"orientation_wxyz": [0.0, 0.0, 0.0, 1.0],
                            "joint_feedback": {"map": 2, "usable_mask": 0xFFF, "stalled_joints": 0,
                                "filtered_model_deg": [0.0] * 12, "commanded_model_deg": [88.0] + [0.0] * 11}}}).encode("utf-8")),
            )

        self.assertEqual((await self._request("GET", "/api/episodes"))[0], 401)
        cookie, _ = await self._login()
        self.assertEqual((await self._request("GET", "/api/episodes?limit=0", cookie=cookie))[0], 400)

        code, body, _ = await self._request("GET", "/api/episodes?limit=10", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(body["schema"], "ainekio_recent_episodes_v1")
        ids = [ep["id"] for ep in body["episodes"]]
        self.assertEqual(ids, ["motion-ep-1", "speech-1"])

        motion_ep = body["episodes"][0]
        self.assertEqual(motion_ep["freestyle"]["program_summary"], ["gait(right, cycles=9, speed=80%)"])
        self.assertAlmostEqual(motion_ep["motion_summary"]["net_turn_deg"], -90.0, places=1)
        self.assertEqual(motion_ep["motion_summary"]["max_tracking_error_deg"], {"rear_left_shoulder": 6.5})
        self.assertEqual(body["episodes"][1]["request"]["pcmBytes"], 19200)
        self.assertNotIn("pcm", body["episodes"][1]["request"])

        # Motion-only filter and single-episode detail view
        _, motion_only, _ = await self._request("GET", "/api/episodes?types=motion", cookie=cookie)
        self.assertEqual([ep["id"] for ep in motion_only["episodes"]], ["motion-ep-1"])
        detail = read_recent_episodes(data_dir, episode_id="motion-ep-1")
        self.assertEqual(len(detail["episodes"][0]["freestyle"]["operations"]), 1)
        with_faces = read_recent_episodes(data_dir, include_faces=True)
        self.assertIn("face-1", [ep["id"] for ep in with_faces["episodes"]])

    async def test_robot_display_names_persist_and_clear(self) -> None:
        self.assertEqual((await self._request("POST", "/api/robot-names", {"robot_id": "ainekio-p4-e6ebe5", "name": "V2 Berkowitz"}))[0], 401)
        cookie, csrf = await self._login()
        self.assertEqual((await self._request("POST", "/api/robot-names", {"robot_id": "ainekio-p4-e6ebe5", "name": "V2 Berkowitz"}, cookie=cookie))[0], 403)

        code, body, _ = await self._request(
            "POST",
            "/api/robot-names",
            {"robot_id": "ainekio-p4-e6ebe5", "name": "V2 Berkowitz"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["robot_names"], {"ainekio-p4-e6ebe5": "V2 Berkowitz"})

        code, body, _ = await self._request(
            "POST",
            "/api/robot-names",
            {"robot_id": "v2-kanzagroth", "name": "V2 Kanzagroth"},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(code, 200)
        self.assertEqual(
            body["robot_names"],
            {"ainekio-p4-e6ebe5": "V2 Berkowitz", "v2-kanzagroth": "V2 Kanzagroth"},
        )

        _, status_payload, _ = await self._request("GET", "/api/status", cookie=cookie)
        self.assertEqual(
            status_payload["robot_names"],
            {"ainekio-p4-e6ebe5": "V2 Berkowitz", "v2-kanzagroth": "V2 Kanzagroth"},
        )

        code, body, _ = await self._request(
            "POST",
            "/api/robot-names",
            {"robot_id": "v2-kanzagroth", "name": ""},
            cookie=cookie,
            csrf=csrf,
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["robot_names"], {"ainekio-p4-e6ebe5": "V2 Berkowitz"})


if __name__ == "__main__":
    unittest.main()
