"""End-to-end and fault tests for Workflow IR v2 `media.generate/v1` (ComfyUI backend)."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import uuid
import pytest

from relay import media_comfyui as mc, workflow_engine as eng, workflow_ir_v2 as ir2

PNG_A = b'\x89PNG\r\n\x1a\n' + b'A' * 48
PNG_B = b'\x89PNG\r\n\x1a\n' + b'B' * 48
PNG_BASE = b'\x89PNG\r\n\x1a\n' + b'BASE' * 12


@contextmanager
def mock_gateway(*, require_token: str | None = None):
    state = {
        'uploads': [],
        'submissions': [],
        'jobs': {},          # job_id -> {'statuses': [...], 'outputs': [bytes, ...]}
        'next_submit_error': None,  # (http_code, dict_body)
        'auth_headers': [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, code: int, body: dict):
            raw = json.dumps(body).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = self.headers.get('Authorization')
            state['auth_headers'].append(auth)
            if require_token and auth != f'Bearer {require_token}':
                self._send_json(401, {'error': {'type': 'unauthorized', 'message': 'bad token'}})
                return False
            return True

        def do_POST(self):
            if not self._check_auth():
                return
            length = int(self.headers.get('Content-Length', '0'))
            raw = self.rfile.read(length) if length > 0 else b''

            if self.path == '/v1/images/inputs':
                fname = f'tare-input-{uuid.uuid4().hex[:10]}.png'
                state['uploads'].append({
                    'name': fname,
                    'content_type': self.headers.get('Content-Type'),
                    'x_filename': self.headers.get('X-Tare-Filename'),
                    'bytes': raw,
                })
                self._send_json(200, {'name': fname, 'subfolder': '', 'type': 'input',
                                      'mime_type': 'image/png', 'size_bytes': len(raw)})
                return

            if self.path == '/v1/images/jobs':
                if state['next_submit_error'] is not None:
                    code, err_body = state['next_submit_error']
                    state['next_submit_error'] = None
                    self._send_json(code, err_body)
                    return
                payload = json.loads(raw.decode('utf-8'))
                job_id = str(uuid.uuid4()).lower()
                state['submissions'].append({'job_id': job_id, 'payload': payload})
                state['jobs'][job_id] = {
                    'statuses': ['QUEUED', 'RUNNING', 'COMPLETED'],
                    'outputs': [PNG_A, PNG_B],
                }
                self._send_json(200, {'id': job_id, 'status': 'QUEUED', 'model': payload.get('model'), 'backend': 'comfyui'})
                return

            self._send_json(404, {'error': {'message': 'not found'}})

        def do_GET(self):
            if not self._check_auth():
                return
            if self.path.startswith('/v1/images/jobs/'):
                rest = self.path[len('/v1/images/jobs/'):]
                if '/outputs/' in rest:
                    job_id, idx_s = rest.split('/outputs/', 1)
                    idx = int(idx_s)
                    job = state['jobs'].get(job_id)
                    if not job or idx >= len(job['outputs']):
                        self._send_json(404, {'error': {'message': 'output not found'}})
                        return
                    data = job['outputs'][idx]
                    self.send_response(200)
                    self.send_header('Content-Type', 'image/png')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                job_id = rest.strip('/')
                job = state['jobs'].get(job_id)
                if not job:
                    self._send_json(200, {'id': job_id, 'status': 'UNKNOWN', 'outputs': []})
                    return
                st = job['statuses'].pop(0) if len(job['statuses']) > 1 else job['statuses'][0]
                outs = ([{'index': i, 'filename': f'out_{i}.png', 'subfolder': '', 'type': 'output',
                          'url': f'/v1/images/jobs/{job_id}/outputs/{i}'}
                         for i in range(len(job['outputs']))]
                        if st == 'COMPLETED' else [])
                self._send_json(200, {'id': job_id, 'status': st, 'outputs': outs})
                return
            self._send_json(404, {'error': {'message': 'not found'}})

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    host, port = srv.server_address
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://{host}:{port}', state
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_img2img_workflow_pipeline_with_upload_typed_overrides_gate_and_export(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    ws.mkdir()
    (ws / 'scripts').mkdir()
    (ws / 'comfy').mkdir()

    # Step 1 script renders a base PNG into run_dir (simulating pxl / base sprite render).
    (ws / 'scripts' / 'make_base.py').write_text(
        'import sys, pathlib\n'
        f'(pathlib.Path(sys.argv[1]) / "base.png").write_bytes({PNG_BASE!r})\n',
        encoding='utf-8',
    )
    # Step 4 script exports the gate-selected image to workspace.
    (ws / 'scripts' / 'export.py').write_text(
        'import sys, pathlib\n'
        'src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n'
        'dst.parent.mkdir(parents=True, exist_ok=True)\n'
        'dst.write_bytes(src.read_bytes())\n',
        encoding='utf-8',
    )
    # ComfyUI API workflow JSON with LoadImage + KSampler + CLIPTextEncode.
    comfy_wf = {
        '3': {'class_type': 'KSampler', 'inputs': {'seed': 1, 'steps': 20, 'denoise': 0.6}},
        '6': {'class_type': 'CLIPTextEncode', 'inputs': {'text': 'old prompt'}},
        '12': {'class_type': 'LoadImage', 'inputs': {'image': 'placeholder.png'}},
    }
    (ws / 'comfy' / 'img2img.json').write_text(json.dumps(comfy_wf), encoding='utf-8')

    plan = {
        'schema': ir2.SCHEMA,
        'id': 'comfy-img2img-pipeline',
        'revision': 1,
        'params': {
            'prompt': {'type': 'string', 'required': True},
            'seed': {'type': 'int', 'default': 1337},
        },
        'nodes': [
            {
                'id': 'render_base',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['scripts/make_base.py', '{node_dir}']},
                'outputs': {'base': {'path': 'base.png', 'scope': 'run'}},
            },
            {
                'id': 'gen_variants',
                'operator_ref': ir2.OP_MEDIA,
                'depends_on': ['render_base'],
                'spec': {
                    'backend': 'comfyui',
                    'mode': 'workflow',
                    'gateway': 'aaaaa',
                    'workflow_file': 'comfy/img2img.json',
                    'input_artifacts': {'sketch': '{artifact:render_base.base}'},
                    'overrides': {
                        '6.inputs.text': '{param:prompt}',
                        '3.inputs.seed': '{param:seed}',
                        '12.inputs.image': '{uploaded:sketch}',
                    },
                    'expected_outputs': 2,
                },
            },
            {
                'id': 'pick',
                'operator_ref': ir2.OP_HUMAN,
                'depends_on': ['gen_variants'],
                'spec': {
                    'prompt': 'Pick winning sprite for {param:prompt}',
                    'review_artifacts': ['{artifact:gen_variants.image_0}', '{artifact:gen_variants.image_1}'],
                    'choices': {
                        'v0': '{artifact:gen_variants.image_0}',
                        'v1': '{artifact:gen_variants.image_1}',
                    },
                },
            },
            {
                'id': 'export_asset',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': ['pick'],
                'spec': {
                    'runtime': 'python',
                    'argv': ['scripts/export.py', '{artifact:pick.selected}', '{workspace}/assets/hero.png'],
                    'mutating': True,
                },
                'outputs': {'hero': {'path': 'assets/hero.png', 'scope': 'workspace'}},
            },
        ],
    }

    secret_token = 'top-secret-node-token-xyz'
    with mock_gateway(require_token=secret_token) as (origin, gw):
        monkeypatch.setenv('TARE_MEDIA_GATEWAY_AAAAA', origin)
        monkeypatch.setenv('TARE_GPU_TOKEN', secret_token)
        monkeypatch.setattr(mc, 'DEFAULT_POLL_INTERVAL_S', 0.01)

        run_dir = tmp_path / 'run1'
        eng.create_run(plan, workspace_root=ws, run_dir=run_dir,
                       params={'prompt': 'pixel frog knight', 'seed': '777'}, from_cli=True, allow_write=True)
        paused = eng.execute_run(run_dir)
        assert paused['status'] == 'WAITING', paused
        assert paused['nodes']['gen_variants']['status'] == 'SUCCEEDED'
        assert len(gw['uploads']) == 1
        assert gw['uploads'][0]['bytes'] == PNG_BASE
        assert len(gw['submissions']) == 1

        submitted_wf = gw['submissions'][0]['payload']['workflow']
        # Native int type preserved for KSampler seed!
        assert submitted_wf['3']['inputs']['seed'] == 777
        assert type(submitted_wf['3']['inputs']['seed']) is int
        assert submitted_wf['6']['inputs']['text'] == 'pixel frog knight'
        assert submitted_wf['12']['inputs']['image'] == gw['uploads'][0]['name']

        # Token must never leak into persisted state or media_job.json.
        assert secret_token not in (run_dir / eng.STATE_FILE).read_text(encoding='utf-8')
        job_json = (run_dir / 'nodes' / 'gen_variants' / 'media-e1' / mc.MEDIA_JOB_FILE).read_text(encoding='utf-8')
        assert secret_token not in job_json

        # Approve v1 -> export_asset writes PNG_B into workspace.
        token = paused['nodes']['pick']['gate']['request_sha256']
        eng.answer_gate(run_dir, 'pick', token, 'approve', select='v1')
        done = eng.execute_run(run_dir)
        assert done['status'] == 'COMPLETED', done
        assert (ws / 'assets' / 'hero.png').read_bytes() == PNG_B

        # retry-node on gen_variants allocates fresh media-e2 dir without colliding with media-e1.
        eng.retry_node(run_dir, 'gen_variants', param_overrides={'seed': '888'}, from_cli=True)
        paused2 = eng.execute_run(run_dir)
        assert paused2['status'] == 'WAITING'
        assert (run_dir / 'nodes' / 'gen_variants' / 'media-e2' / mc.MEDIA_JOB_FILE).is_file()
        assert gw['submissions'][-1]['payload']['workflow']['3']['inputs']['seed'] == 888


def test_media_preset_crash_recovery_without_duplicate_submission_and_unknown_faults(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    ws.mkdir()
    preset_plan = {
        'schema': ir2.SCHEMA,
        'id': 'preset-comfy',
        'revision': 1,
        'params': {'seed': {'type': 'int', 'default': 42}},
        'nodes': [{
            'id': 'gen',
            'operator_ref': ir2.OP_MEDIA,
            'depends_on': [],
            'spec': {
                'backend': 'comfyui',
                'mode': 'preset',
                'model': 'juggernaut-xl',
                'prompt': 'blue teapot',
                'seed': '{param:seed}',
                'expected_outputs': 1,
            },
            'outputs': {'teapot': {'path': 'teapot-{param:seed}.png', 'scope': 'run'}},
        }],
    }

    with mock_gateway() as (origin, gw):
        monkeypatch.setenv('TARE_LOCAL_GATEWAY', origin)
        monkeypatch.delenv('TARE_GPU_TOKEN', raising=False)
        monkeypatch.setattr(mc, 'DEFAULT_POLL_INTERVAL_S', 0.01)

        # 1. Crash recovery: pre-seed RUNNING + media_job.json with SUBMITTED job_id -> resumes via poll with ZERO re-submissions.
        run_rec = tmp_path / 'run_rec'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=run_rec)
        existing_job_id = str(uuid.uuid4()).lower()
        gw['jobs'][existing_job_id] = {'statuses': ['RUNNING', 'COMPLETED'], 'outputs': [PNG_A]}
        media_dir = run_rec / 'nodes' / 'gen' / 'media-e1'
        media_dir.mkdir(parents=True)
        (media_dir / mc.MEDIA_JOB_FILE).write_text(json.dumps({
            'schema': mc.MEDIA_JOB_SCHEMA, 'node_id': 'gen', 'revision_epoch': 1,
            'gateway': 'default', 'gateway_origin': origin, 'mode': 'preset',
            'job_id': existing_job_id, 'status': 'SUBMITTED',
        }), encoding='utf-8')
        sp = run_rec / eng.STATE_FILE
        st = json.loads(sp.read_text(encoding='utf-8'))
        st['nodes']['gen']['status'] = 'RUNNING'
        sp.write_text(json.dumps(st), encoding='utf-8')

        recovered = eng.execute_run(run_rec)
        assert recovered['status'] == 'COMPLETED', recovered
        assert len(gw['submissions']) == 0  # NEVER re-submitted!
        assert Path(recovered['nodes']['gen']['artifacts']['teapot']['path']).read_bytes() == PNG_A
        assert recovered['nodes']['gen']['artifacts']['teapot']['rel_path'] == 'teapot-42.png'

        # 2. 503 uncertain_submission preserves job_id and halts in NEEDS_RECONCILIATION (UNKNOWN).
        run_unc = tmp_path / 'run_unc'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=run_unc)
        attempted_id = str(uuid.uuid4()).lower()
        gw['next_submit_error'] = (503, {'error': {
            'type': 'uncertain_submission', 'message': 'timeout', 'job_id': attempted_id,
        }})
        unc = eng.execute_run(run_unc)
        assert unc['status'] == 'NEEDS_RECONCILIATION'
        assert unc['nodes']['gen']['status'] == 'UNKNOWN'
        assert attempted_id in unc['nodes']['gen']['reason']

        # 3. 503 gpu_reserved is a definitive non-submitted refusal -> FAILED (BLOCKED), not UNKNOWN.
        run_res = tmp_path / 'run_res'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=run_res)
        gw['next_submit_error'] = (503, {'error': {'type': 'gpu_reserved', 'message': 'reserved for bench'}})
        res = eng.execute_run(run_res)
        assert res['status'] == 'BLOCKED'
        assert res['nodes']['gen']['status'] == 'FAILED'

        # 4. Backend restart (missing history -> UNKNOWN status) halts fail-closed as UNKNOWN.
        run_lost = tmp_path / 'run_lost'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=run_lost)
        lost_id = str(uuid.uuid4()).lower()
        # Not in gw['jobs'] -> GET returns UNKNOWN.
        mdir_lost = run_lost / 'nodes' / 'gen' / 'media-e1'
        mdir_lost.mkdir(parents=True)
        (mdir_lost / mc.MEDIA_JOB_FILE).write_text(json.dumps({
            'schema': mc.MEDIA_JOB_SCHEMA, 'node_id': 'gen', 'revision_epoch': 1,
            'gateway': 'default', 'gateway_origin': origin, 'mode': 'preset',
            'job_id': lost_id, 'status': 'SUBMITTED',
        }), encoding='utf-8')
        sp_lost = run_lost / eng.STATE_FILE
        st_lost = json.loads(sp_lost.read_text(encoding='utf-8'))
        st_lost['nodes']['gen']['status'] = 'RUNNING'
        sp_lost.write_text(json.dumps(st_lost), encoding='utf-8')
        lost = eng.execute_run(run_lost)
        assert lost['status'] == 'NEEDS_RECONCILIATION'
        assert lost['nodes']['gen']['status'] == 'UNKNOWN'


def test_codex_pr2_regressions_token_leak_malformed_ack_truncated_download_completed_recovery_and_collision(
    tmp_path, monkeypatch
):
    ws = tmp_path / 'project'
    ws.mkdir()
    preset_plan = {
        'schema': ir2.SCHEMA, 'id': 'pr2-regressions', 'revision': 1,
        'nodes': [{
            'id': 'gen', 'operator_ref': ir2.OP_MEDIA, 'depends_on': [],
            'spec': {'backend': 'comfyui', 'mode': 'preset', 'model': 'juggernaut-xl',
                     'prompt': 'test', 'expected_outputs': 2},
        }],
    }

    with mock_gateway() as (origin, gw):
        monkeypatch.setenv('TARE_LOCAL_GATEWAY', origin)
        monkeypatch.setattr(mc, 'DEFAULT_POLL_INTERVAL_S', 0.01)

        # #1: Token containing newline is refused without leaking secret into workflow_state.json.
        canary = 'CANARY_SECRET_TOKEN_98765'
        monkeypatch.setenv('TARE_GPU_TOKEN', canary + '\n')
        r_tok = tmp_path / 'r_tok'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=r_tok)
        res_tok = eng.execute_run(r_tok)
        assert res_tok['status'] == 'BLOCKED'
        assert 'WORKFLOW_V2_MEDIA_TOKEN_INVALID' in res_tok['nodes']['gen']['reason']
        assert canary not in (r_tok / eng.STATE_FILE).read_text(encoding='utf-8')
        monkeypatch.delenv('TARE_GPU_TOKEN', raising=False)

        # #2: Malformed JSON ack on POST /v1/images/jobs persists UNKNOWN (never definitive FAILED).
        orig_http_json = mc._http_json

        def broken_ack(url, **kw):
            if url.endswith('/v1/images/jobs') and kw.get('method') == 'POST':
                raise json.JSONDecodeError('truncated ack', '{', 1)
            return orig_http_json(url, **kw)

        monkeypatch.setattr(mc, '_http_json', broken_ack)
        r_ack = tmp_path / 'r_ack'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=r_ack)
        res_ack = eng.execute_run(r_ack)
        assert res_ack['status'] == 'NEEDS_RECONCILIATION'
        assert res_ack['nodes']['gen']['status'] == 'UNKNOWN'
        monkeypatch.setattr(mc, '_http_json', orig_http_json)

        # #3: Truncated image download (< Content-Length) fails closed as UNKNOWN.
        def truncated_binary(url, **kw):
            raise mc._DownloadIncompleteError('truncated image body: received 15 of 1000 bytes')

        orig_http_bin = mc._http_binary
        monkeypatch.setattr(mc, '_http_binary', truncated_binary)
        r_trunc = tmp_path / 'r_trunc'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=r_trunc)
        res_trunc = eng.execute_run(r_trunc)
        assert res_trunc['status'] == 'NEEDS_RECONCILIATION'
        assert res_trunc['nodes']['gen']['status'] == 'UNKNOWN'
        assert 'COMFYUI_OUTPUT_INCOMPLETE' in res_trunc['nodes']['gen']['reason']
        monkeypatch.setattr(mc, '_http_binary', orig_http_bin)

        # #4: Interrupted RUNNING after media_job.json already recorded COMPLETED recovers with 0 re-submissions.
        subs_before = len(gw['submissions'])
        r_comp = tmp_path / 'r_comp'
        eng.create_run(preset_plan, workspace_root=ws, run_dir=r_comp)
        comp_id = str(uuid.uuid4()).lower()
        gw['jobs'][comp_id] = {'statuses': ['COMPLETED'], 'outputs': [PNG_A, PNG_B]}
        mdir = r_comp / 'nodes' / 'gen' / 'media-e1'
        mdir.mkdir(parents=True)
        (mdir / mc.MEDIA_JOB_FILE).write_text(json.dumps({
            'schema': mc.MEDIA_JOB_SCHEMA, 'node_id': 'gen', 'revision_epoch': 1,
            'gateway': 'default', 'gateway_origin': origin, 'mode': 'preset',
            'job_id': comp_id, 'status': 'COMPLETED',
        }), encoding='utf-8')
        sp = r_comp / eng.STATE_FILE
        st = json.loads(sp.read_text(encoding='utf-8'))
        st['nodes']['gen']['status'] = 'RUNNING'
        sp.write_text(json.dumps(st), encoding='utf-8')
        rec_comp = eng.execute_run(r_comp)
        assert rec_comp['status'] == 'COMPLETED', rec_comp
        assert len(gw['submissions']) == subs_before
        assert Path(rec_comp['nodes']['gen']['artifacts']['image_0']['path']).read_bytes() == PNG_A
        assert Path(rec_comp['nodes']['gen']['artifacts']['image_1']['path']).read_bytes() == PNG_B

        # #5: Output alias colliding with image_1.png (direct or ancestor/descendant) is refused before writing.
        for bad_path in ('image_1.png', 'image_1.png/nested.png'):
            collide_plan = {
                'schema': ir2.SCHEMA, 'id': 'alias-collision', 'revision': 1,
                'nodes': [{
                    'id': 'gen', 'operator_ref': ir2.OP_MEDIA, 'depends_on': [],
                    'spec': {'backend': 'comfyui', 'mode': 'preset', 'model': 'juggernaut-xl',
                             'prompt': 'test', 'expected_outputs': 2},
                    'outputs': {'bad_alias': {'path': bad_path, 'scope': 'run'}},
                }],
            }
            r_col = tmp_path / f'r_col_{bad_path.replace("/", "_")}'
            eng.create_run(collide_plan, workspace_root=ws, run_dir=r_col)
            res_col = eng.execute_run(r_col)
            assert res_col['status'] == 'BLOCKED'
            assert 'WORKFLOW_V2_MEDIA_OUTPUT_COLLISION' in res_col['nodes']['gen']['reason']

        # Also prove IncompleteRead inside _http_binary converts to _DownloadIncompleteError.
        import http.client

        class _PartialResp:
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, *a): raise http.client.IncompleteRead(b'partial')

        monkeypatch.setattr(mc.urllib_request, 'urlopen', lambda *a, **kw: _PartialResp())
        with pytest.raises(mc._DownloadIncompleteError):
            mc._http_binary('http://127.0.0.1/output')


def test_media_reserved_auto_alias_rejected_before_gateway_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ws = tmp_path / 'ws'
    ws.mkdir()
    with mock_gateway() as (origin, gw):
        monkeypatch.setenv('TARE_LOCAL_GATEWAY', origin)
        node = {
            'id': 'gen',
            'operator_ref': ir2.OP_MEDIA,
            'depends_on': [],
            'spec': {'backend': 'comfyui', 'mode': 'preset', 'model': 'juggernaut-xl', 'prompt': 'frog', 'expected_outputs': 2},
            'outputs': {
                'a_first': {'path': 'first.png', 'scope': 'run'},
                'image_0': {'path': 'second.png', 'scope': 'run'},
            },
        }
        state = {'params': {}, 'nodes': {'gen': {'revision_epoch': 1, 'artifacts': {}}}}
        node_dir = tmp_path / 'run' / 'nodes' / 'gen'
        node_dir.mkdir(parents=True)
        with pytest.raises(ValueError, match='WORKFLOW_V2_MEDIA_OUTPUT_NAME_RESERVED'):
            mc.run_media_node(
                node=node,
                state=state,
                workspace_root=ws,
                run_dir=tmp_path / 'run',
                node_dir=node_dir,
                attempt_dir=node_dir / 'attempt-1',
            )
        assert gw['submissions'] == []
