"""Standalone compact-program client/server usable by either host application."""
import argparse
import asyncio
import copy
import json
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from uuid import uuid4
from urllib.parse import urlsplit, quote
from pathlib import Path

FREESTYLE_API_UNIT = 'ainekio-freestyle-api.service'
FREESTYLE_LOCAL_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})

from .runtime import compact, JOINTS
from .observations import enrich
from .compact_wire import DSL_FORMAT, FORMAT, RECOVERY_EVENTS, SUPPORTED_FORMATS, ProgramEncoding, model_query


def argument_schema(tool):
    """Express the executor's existing corresponding-target requirements."""
    parameters = tool['parameters']
    paired = {'feet':('legs','offsets_mm',0,4),
              'body':('legs','foot_offsets_mm',0,4),
              'pose':('joints','angles_deg',0,len(JOINTS))}.get(tool['name'])
    if paired is None:
        return parameters
    names,targets,minimum,maximum=paired
    variants = []
    for count in range(minimum,maximum+1):
        variant = copy.deepcopy(parameters)
        for name in (names,targets):
            variant['properties'][name].update(minItems=count, maxItems=count)
        variants.append(variant)
    return {'oneOf':variants}


class IncompleteProgram(ValueError):
    def __init__(self, result, elapsed_s, identity):
        choice=result['choices'][0]
        super().__init__('Model returned an incomplete program: '+str(choice['finish_reason']))
        self.evidence={'finish_reason':choice['finish_reason'],
                       'content':choice['message'].get('content'),
                       'usage':result.get('usage'),'elapsed_s':elapsed_s,'generator':identity}


def _optional_path(value):
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return Path(value)


def _optional_positive_int(value):
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        value = int(stripped)
    if type(value) is not int or value <= 0:
        raise ValueError('max_tokens must be a positive integer')
    return value


class Generator:
    def __init__(self, endpoint, model, contract, model_file=None, adapter_file=None, *, big_brother=None, max_tokens=None, compute_telemetry=None):
        self.endpoint, self.model = endpoint.rstrip('/'), model
        model_path = _optional_path(model_file)
        adapter_path = _optional_path(adapter_file)
        self.adapter_file = str(adapter_path.resolve()) if adapter_path is not None else None
        self.big_brother = big_brother
        self.max_tokens = _optional_positive_int(max_tokens)
        self.system = (Path(contract)/'system.txt').read_text()
        tools = json.loads((Path(contract)/'tools.json').read_text())
        wire_path = Path(contract)/'wire.json'
        self.encoding = None
        self.wire_format = FORMAT
        self.grammar = None
        self._dsl_manifold = None
        if wire_path.exists() and big_brother is None:
            wire = json.loads(wire_path.read_text())
            if wire['format'] not in SUPPORTED_FORMATS:
                raise ValueError('Unknown Freestyle model representation: '+wire['format'])
            self.wire_format = wire['format']
            self.encoding = ProgramEncoding(tools)
            if self.wire_format == DSL_FORMAT:
                from .neural_pose.goals import FREESTYLE_DSL_GBNF_PATH
                contract_gbnf = Path(contract)/'grammar.gbnf'
                gbnf_path = contract_gbnf if contract_gbnf.exists() else FREESTYLE_DSL_GBNF_PATH
                self.grammar = gbnf_path.read_text()
        self.identity = {'model_alias':model,
                         'contract_sha256':hashlib.sha256(self.system.encode()).hexdigest(),
                         'tools_sha256':hashlib.sha256((Path(contract)/'tools.json').read_bytes()).hexdigest(),
                         **({'max_tokens': self.max_tokens} if self.max_tokens is not None else {}),
                         **({'compute': dict(compute_telemetry)} if compute_telemetry is not None else {})}
        if model_path is not None:
            with model_path.open('rb') as stream:
                self.identity['configured_model_sha256']=hashlib.file_digest(stream,'sha256').hexdigest()
        if self.adapter_file is not None:
            with Path(self.adapter_file).open('rb') as stream:
                self.identity['configured_adapter_sha256']=hashlib.file_digest(stream,'sha256').hexdigest()
            self.identity['adapter_path']=self.adapter_file
        self.schema = {'type':'array','items':{'oneOf':[
            {'type':'object','additionalProperties':False,'required':['name','arguments'],
             'properties':{'name':{'type':'string','const':t['name']},'arguments':argument_schema(t)}}
            for t in tools]}}
        if big_brother is not None:
            # General models use the existing named contract, not the numeric
            # serialization learned by the local fine-tune.
            for variant, tool in zip(self.schema['items']['oneOf'], tools):
                variant['description'] = tool.get('description', '')
            self.identity.update(provider='big-brother', profile=big_brother.profile,
                                 format='named-motion-calls')
        if self.encoding:
            self.schema = self.encoding.schema(argument_schema)
            self.identity['format'] = wire['format']
            self.identity['encoding_sha256'] = hashlib.sha256(Path(__file__).with_name('compact_wire.py').read_bytes()).hexdigest()
            if self.grammar is not None:
                self.identity['grammar_sha256'] = hashlib.sha256(self.grammar.encode()).hexdigest()
        self.identity['response_schema_sha256']=hashlib.sha256(
            (self.grammar if self.grammar is not None else compact(self.schema)).encode()
        ).hexdigest()

    def _get_dsl_manifold(self):
        if self._dsl_manifold is None:
            from .neural_pose.goals import PoseManifold
            self._dsl_manifold = PoseManifold()
        return self._dsl_manifold

    def _is_recovery_event(self, event):
        if not isinstance(event, dict):
            return False
        return (event.get('type') or event.get('kind')) in RECOVERY_EVENTS

    def _prepare_request(self, request, observation=None, event=None, history=None, motion_goal=None):
        query = request if observation is None and event is None and not history and motion_goal is None else {
            'request':request,'event':event,'observation':observation,'history':history or [],
            **({'motion_goal':motion_goal} if motion_goal is not None else {})}
        if isinstance(query,str):
            try:
                decoded=json.loads(query)
            except ValueError:
                pass
            else:
                if isinstance(decoded,dict):query=decoded
        raw_obs = query.get('observation') if isinstance(query, dict) else observation
        raw_event = query.get('event') if isinstance(query, dict) else event
        use_dsl_grammar = (self.wire_format == DSL_FORMAT and self.grammar is not None and not self._is_recovery_event(raw_event))
        if self.encoding:
            if isinstance(query, str):
                query = {'request': query}
            query = model_query(query, self.encoding, wire_format=self.wire_format)
        else:
            query = enrich(query)
        if not isinstance(query, str):
            query = compact(query)
        payload = {'model':self.model,'lora':[],'temperature':0,'chat_template_kwargs':{'enable_thinking':False},
                   'messages':([{'role':'system','content':self.system}] if self.system else [])+[
                       {'role':'user','content':query}]}
        if use_dsl_grammar:
            payload['grammar'] = self.grammar
        else:
            payload['response_format'] = {'type':'json_schema','json_schema':{
                'name':'motion_program','strict':True,'schema':self.schema}}
        if self.max_tokens is not None:
            payload['max_tokens'] = self.max_tokens
        return payload, raw_obs, use_dsl_grammar

    def _payload(self, request, observation=None, event=None, history=None, motion_goal=None):
        return self._prepare_request(request, observation, event, history, motion_goal=motion_goal)[0]

    def _adapter_endpoint(self):
        return self.endpoint.removesuffix('/v1')+'/lora-adapters?model='+quote(self.model,safe='')

    def _request_lora(self, loaded):
        adapter=next((item for item in loaded if item['path']==self.adapter_file),None)
        if adapter is None:
            raise ValueError('Freestyle LoRA is not loaded: '+self.adapter_file)
        return [{'id':adapter['id'],'scale':1}]

    def generate(self, request, observation=None, event=None, history=None, motion_goal=None):
        if self.big_brother is not None:
            return asyncio.run(self.async_generate(request, observation, event, history, motion_goal=motion_goal))
        payload, raw_obs, use_dsl = self._prepare_request(request, observation, event, history, motion_goal=motion_goal)
        started = time.perf_counter()
        if self.adapter_file is not None:
            with urllib.request.urlopen(self._adapter_endpoint()) as response:
                payload['lora']=self._request_lora(json.load(response))
        req = urllib.request.Request(self.endpoint+'/chat/completions',data=compact(payload).encode(),
                                     headers={'Content-Type':'application/json'})
        with urllib.request.urlopen(req) as response:
            result = json.load(response)
        return self._program(result, started, observation=raw_obs, is_dsl=use_dsl)

    async def async_generate(self, request, observation=None, event=None, history=None, motion_goal=None):
        payload, raw_obs, use_dsl = self._prepare_request(request, observation, event, history, motion_goal=motion_goal)
        started = time.perf_counter()
        if self.big_brother is not None:
            result = await self.big_brother.complete(payload)
        else:
            if self.adapter_file is not None:
                payload['lora']=self._request_lora(await _async_json(self._adapter_endpoint(),method='GET'))
            result = await _async_json(self.endpoint+'/chat/completions', payload)
        return self._program(result, started, observation=raw_obs, is_dsl=use_dsl)

    def _program(self, result, started, *, observation=None, is_dsl=False):
        choice = result['choices'][0]
        if choice['finish_reason'] != 'stop':
            raise IncompleteProgram(result,time.perf_counter()-started,self.identity)
        dsl_out = None
        compiled_meta = {}
        try:
            if is_dsl:
                from .neural_pose.goals import compile_freestyle_dsl
                raw_text = (choice['message'].get('content') or '').strip()
                compiled = compile_freestyle_dsl(
                    raw_text,
                    observation if isinstance(observation, dict) else {'joints': {}},
                    self._get_dsl_manifold(),
                )
                program = compiled['program']
                dsl_out = compiled['dsl']
                compiled_meta = {'stance': compiled['stance'], 'target_stance': compiled['target_stance']}
            else:
                program = json.loads(choice['message']['content'])
                if self.encoding:
                    program = self.encoding.decode(program)
        except (ValueError, TypeError) as error:
            error.evidence = {'response':result, 'generator':self.identity,
                              'elapsed_s':time.perf_counter()-started}
            raise
        identity = dict(self.identity)
        if self.big_brother is not None:
            identity['model_alias'] = result['model']
        return {'program':program,
                **({'dsl': dsl_out, **compiled_meta} if dsl_out is not None else {}),
                'elapsed_s':time.perf_counter()-started, 'usage':result.get('usage'),
                'generator':identity}


def _is_local_freestyle_url(url) -> bool:
    return url.scheme == 'http' and url.hostname in FREESTYLE_LOCAL_HOSTS and (url.port or 80) == 8794


def _start_local_freestyle_unit() -> bool:
    systemctl = shutil.which('systemctl')
    if not systemctl:
        return False
    check = subprocess.run([systemctl, '--user', 'cat', FREESTYLE_API_UNIT],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if check.returncode != 0:
        return False
    started = subprocess.run([systemctl, '--user', 'start', FREESTYLE_API_UNIT],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return started.returncode == 0


def _ensure_local_service_sync(endpoint: str) -> bool:
    url = urlsplit(endpoint)
    if not _is_local_freestyle_url(url) or not _start_local_freestyle_unit():
        return False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((url.hostname, 8794), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.05)
    return False


async def _ensure_local_service_async(url) -> bool:
    if not _is_local_freestyle_url(url):
        return False
    if not await asyncio.to_thread(_start_local_freestyle_unit):
        return False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection(url.hostname, 8794)
            writer.close()
            await writer.wait_closed()
            return True
        except OSError:
            await asyncio.sleep(0.05)
    return False


def remote_generate(endpoint, request, *, job_id=None):
    headers = {'Content-Type':'application/json'}
    if job_id:
        headers['X-Freestyle-Job-Id'] = str(job_id)
    target_url = endpoint.rstrip('/')+'/generate'
    body = compact(request).encode()
    try:
        req = urllib.request.Request(target_url, data=body, headers=headers)
        with urllib.request.urlopen(req) as response:
            return json.load(response)
    except urllib.error.URLError as error:
        if not isinstance(error.reason, ConnectionRefusedError) or not _ensure_local_service_sync(target_url):
            raise
        req = urllib.request.Request(target_url, data=body, headers=headers)
        with urllib.request.urlopen(req) as response:
            return json.load(response)


async def async_remote_generate(endpoint, request, *, job_id=None):
    """Cancellable HTTP to this service and its downstream model request."""
    headers = {'X-Freestyle-Job-Id': str(job_id)} if job_id else None
    return await _async_json(endpoint.rstrip('/')+'/generate', request, extra_headers=headers)


async def _async_json(endpoint, request=None, method='POST', extra_headers=None):
    url=urlsplit(endpoint)
    port = url.port or (443 if url.scheme=='https' else 80)
    try:
        reader,writer=await asyncio.open_connection(url.hostname,port,ssl=url.scheme=='https')
    except ConnectionRefusedError:
        if not await _ensure_local_service_async(url):
            raise
        reader,writer=await asyncio.open_connection(url.hostname,port,ssl=url.scheme=='https')
    try:
        body=compact(request).encode() if method=='POST' else b''
        target=(url.path or '/')+('?' + url.query if url.query else '')
        extra=''.join(f'{k}: {v}\r\n' for k,v in (extra_headers or {}).items())
        writer.write((f'{method} {target} HTTP/1.1\r\nHost: {url.netloc}\r\n'
                      f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n'
                      f'{extra}Connection: close\r\n\r\n').encode()+body)
        await writer.drain()
        status_line=await reader.readline()
        parts=status_line.split()
        if len(parts)<2:
            raise ConnectionError('Freestyle HTTP connection closed before response status')
        status=int(parts[1])
        headers={}
        while True:
            line=await reader.readline()
            if line in (b'\r\n',b''):break
            name,value=line.decode().split(':',1);headers[name.lower()]=value.strip()
        if headers.get('transfer-encoding','').lower()=='chunked':
            chunks=[]
            while True:
                chunk_line=await reader.readline()
                if not chunk_line:
                    raise ConnectionError('Freestyle HTTP chunked response truncated')
                size=int(chunk_line.split(b';',1)[0],16)
                if not size:break
                chunks.append(await reader.readexactly(size));await reader.readexactly(2)
            data=b''.join(chunks)
        elif 'content-length' in headers:
            data=await reader.readexactly(int(headers['content-length']))
        else:
            data=await reader.read()
        result=json.loads(data)
        if status!=200:
            error=ValueError(result.get('error',f'Freestyle HTTP {status}'))
            error.evidence=result.get('evidence')
            raise error
        return result
    finally:
        writer.close()


def _load_compute_policy():
    try:
        from gateway import compute_policy
        return compute_policy
    except ModuleNotFoundError:
        master_dir = str(Path(__file__).resolve().parents[2] / 'Master')
        if master_dir not in sys.path:
            sys.path.insert(0, master_dir)
        from gateway import compute_policy
        return compute_policy


def build_standalone_llama_server_command(
    binary,
    *,
    model_file,
    alias,
    port,
    host='127.0.0.1',
    adapter_file=None,
    ctx_size=2240,
    threads=None,
    device_policy='auto',
    required_vram_mib=1155.0,
    min_free_vram_mib=768.0,
    gpus=None,
    env=None,
    log=True,
):
    """Build standalone llama-server CLI command using adaptive smallest-fit GPU/CPU policy."""
    binary_path = Path(binary).expanduser().resolve(strict=True)
    model_path = Path(model_file).expanduser().resolve(strict=True)
    compute_policy = _load_compute_policy()
    device_args, selection = compute_policy.resolve_llama_server_device_args(
        device_policy,
        required_vram_mib=required_vram_mib,
        min_free_vram_mib=min_free_vram_mib,
        strategy='smallest_fit',
        gpus=gpus,
        env=env,
        workload='freestyle-0.8b',
        log=log,
    )
    cpu_threads = int(threads) if threads is not None else min(8, max(2, (os.cpu_count() or 4) // 2))
    command = [
        str(binary_path),
        '--host', str(host),
        '--port', str(int(port)),
        '--alias', str(alias),
        '--model', str(model_path),
        '--ctx-size', str(int(ctx_size)),
        '--cache-type-k', 'q8_0',
        '--cache-type-v', 'q8_0',
        '--batch-size', '512',
        '--ubatch-size', '512',
        '--parallel', '1',
        '--kv-unified',
        '--jinja',
        '--reasoning', 'off',
        '--threads', str(cpu_threads),
        '--threads-batch', str(cpu_threads),
        *device_args,
    ]
    if adapter_file is not None:
        adapter_path = Path(adapter_file).expanduser().resolve(strict=True)
        command.extend(['--lora-scaled', f'{adapter_path}:0'])
    return command, selection.telemetry()


class ManagedLlamaServer:
    """Lifecycle owner for a standalone local Freestyle llama-server instance."""

    def __init__(
        self,
        binary,
        *,
        model_file,
        alias,
        host='127.0.0.1',
        port=0,
        adapter_file=None,
        device_policy='auto',
        min_free_vram_mib=768.0,
        startup_timeout_s=60.0,
    ):
        if int(port) == 0:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind((host, 0))
                port = sock.getsockname()[1]
        self.host = host
        self.port = int(port)
        self.endpoint = f'http://{self.host}:{self.port}/v1'
        self.command, self.telemetry = build_standalone_llama_server_command(
            binary,
            model_file=model_file,
            alias=alias,
            port=self.port,
            host=self.host,
            adapter_file=adapter_file,
            device_policy=device_policy,
            min_free_vram_mib=min_free_vram_mib,
            log=True,
        )
        child_env = os.environ.copy()
        bin_dir = str(Path(self.command[0]).parent)
        existing_ld = child_env.get('LD_LIBRARY_PATH', '')
        child_env['LD_LIBRARY_PATH'] = f'{bin_dir}:{existing_ld}' if existing_ld else bin_dir
        self._process = subprocess.Popen(self.command, env=child_env)
        deadline = time.monotonic() + float(startup_timeout_s)
        health_url = f'http://{self.host}:{self.port}/health'
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                raise RuntimeError(f'Standalone Freestyle llama-server exited early ({self._process.returncode})')
            try:
                with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.15)
        self.close()
        raise TimeoutError(f'Standalone Freestyle llama-server did not become ready within {startup_timeout_s}s')

    def close(self):
        proc = getattr(self, '_process', None)
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)


def create_app(generator, recorder=None, managed_server=None):
    from aiohttp import web

    async def generate(request):
        request_id = request.headers.get('X-Freestyle-Job-Id') or uuid4().hex
        def record(kind, payload):
            if recorder:
                recorder.record(kind, payload, job_id=request_id)
        try:
            payload = await request.json()
            record('inference_requested', {'request':payload, 'generator':generator.identity})
            result = await generator.async_generate(**payload)
            result['inference_id'] = request_id
            record('inference_completed', result)
            return web.json_response(result)
        except asyncio.CancelledError:
            record('inference_cancelled', {'generator':generator.identity})
            raise
        except Exception as error:
            failure = {'error':str(error), 'evidence':getattr(error,'evidence',None),
                       'inference_id':request_id}
            record('inference_failed', failure)
            return web.json_response(failure, status=400)

    async def health(request):
        return web.json_response({'service':'freestyle','model':generator.model,
                                  'robot_transport':False,'generator':generator.identity,
                                  'recording':recorder.status() if recorder else {'enabled':False}})

    # A replaced request has no recipient. Cancel its inference connection too,
    # instead of leaving a blocking worker to occupy a model slot. Full request
    # history remains intact; no application byte, token or elapsed-time cap.
    app = web.Application(client_max_size=0, handler_args={'handler_cancellation':True})
    app.router.add_post('/generate',generate)
    app.router.add_get('/health',health)
    if recorder:
        async def cleanup(app):
            await asyncio.to_thread(recorder.close)
        app.on_cleanup.append(cleanup)
    if managed_server is not None:
        async def cleanup_server(app):
            await asyncio.to_thread(managed_server.close)
        app.on_cleanup.append(cleanup_server)
    return app


def serve(generator, host, port, recorder=None, managed_server=None):
    from aiohttp import web
    web.run_app(create_app(generator, recorder, managed_server), host=host, port=port,
                handler_cancellation=True, print=None)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    provider = p.add_mutually_exclusive_group(required=True)
    provider.add_argument('--endpoint')
    provider.add_argument('--llama-server', type=_optional_path,
                          help='Standalone llama-server binary for self-hosted Body Control')
    provider.add_argument('--big-brother-ssh', help='SSH target of the installed Ainekio OS Big Brother owner')
    p.add_argument('--metahuman-root', help='Ainekio OS checkout on the SSH host')
    p.add_argument('--profile', help='Existing Ainekio OS profile used for Big Brother configuration')
    p.add_argument('--ssh-option', action='append', default=[], help='SSH option, e.g. HostName=10.77.42.1')
    p.add_argument('--model',required=True)
    p.add_argument('--contract',type=Path,required=True)
    p.add_argument('--model-file',type=_optional_path,help='Configured artifact identity for saved trial provenance')
    p.add_argument('--adapter-file',type=_optional_path,help='LoRA selected only for each Freestyle inference request')
    p.add_argument('--device-policy', default=os.environ.get('FREESTYLE_DEVICE_POLICY', 'auto'),
                   help='Compute policy for standalone --llama-server (auto, gpu, cpu, cuda:N)')
    p.add_argument('--min-free-vram-mib', type=float,
                   default=float(os.environ.get('FREESTYLE_MIN_FREE_VRAM_MIB', '768')))
    p.add_argument('--llama-port', type=int, default=0,
                   help='Local port for standalone --llama-server (0 selects an ephemeral port)')
    p.add_argument('--host',default=os.environ.get('FREESTYLE_HOST') or '127.0.0.1');p.add_argument('--port',type=int,default=int(os.environ.get('FREESTYLE_PORT') or '8794'))
    p.add_argument('--recordings',type=Path,help='Local SQLite store for requests and generated outputs')
    p.add_argument('--max-tokens',type=_optional_positive_int,default=None,help='Optional maximum generated token budget per motion program')
    a=p.parse_args()
    a.host = (a.host or '').strip() or '127.0.0.1'
    big_brother = None
    managed_llama = None
    endpoint = a.endpoint or ''
    compute_telemetry = None
    if a.big_brother_ssh:
        if not a.metahuman_root or not a.profile:
            p.error('--big-brother-ssh requires --metahuman-root and --profile')
        from .big_brother import BigBrotherClient
        big_brother = BigBrotherClient(a.big_brother_ssh, a.metahuman_root, a.profile,
                                      [part for option in a.ssh_option for part in ('-o',option)])
    elif a.llama_server:
        if not a.model_file:
            p.error('--llama-server requires --model-file')
        managed_llama = ManagedLlamaServer(
            a.llama_server,
            model_file=a.model_file,
            alias=a.model,
            port=a.llama_port,
            adapter_file=a.adapter_file,
            device_policy=a.device_policy,
            min_free_vram_mib=a.min_free_vram_mib,
        )
        endpoint = managed_llama.endpoint
        compute_telemetry = managed_llama.telemetry
    from .recordings import Recorder
    try:
        serve(Generator(endpoint,a.model,a.contract,a.model_file,a.adapter_file,
                        big_brother=big_brother,max_tokens=a.max_tokens,
                        compute_telemetry=compute_telemetry),a.host,a.port,
              Recorder(a.recordings) if a.recordings else None,
              managed_server=managed_llama)
    finally:
        if managed_llama is not None:
            managed_llama.close()
