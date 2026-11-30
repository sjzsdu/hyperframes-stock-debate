"""AC-02/03/06/07/09: HTTP contract plus real readable fixture media, no external APIs."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import shutil

import pytest

from stocktalk.platform.demo import DemoPipeline, DemoPublisher
from stocktalk.platform.desktop import viewer_url
from stocktalk.platform.server import create_app, dialogue_models
from stocktalk.platform.store import Conflict, Store
from stocktalk.pipeline import load_config
from stocktalk.modules.publisher import PLATFORM_LABELS

ORIGIN='http://127.0.0.1:8765'


@pytest.fixture
def app(tmp_path):
    config=load_config();type_root=tmp_path/'types';shutil.copytree(Path(__file__).resolve().parents[1]/'examples/video_types',type_root);config['video_types_dir']=str(type_root)
    app=create_app(config,root=tmp_path,models=lambda:['fixture-model'],pipeline_factory=DemoPipeline,publisher_factory=DemoPublisher)
    app.config['TESTING']=True
    return app


def browser(app):
    client=app.test_client()
    page=client.get('/',base_url=ORIGIN)
    assert page.status_code==200
    with client.session_transaction(base_url=ORIGIN) as session: token=session['csrf']
    headers={'X-CSRF-Token':token,'Origin':ORIGIN,'Idempotency-Key':'fixture'}
    return client,headers


def submit(client,headers,**overrides):
    data={'stock':'000001','type_id':'market-brief','model':'fixture-model',**overrides}
    return client.post('/api/tasks',base_url=ORIGIN,headers=headers,json=data)


def test_http_generation_review_preflight_publication_and_shared_view(app):
    client,headers=browser(app)
    created=submit(client,headers)
    assert created.status_code==202
    task_id=created.json['id']
    assert submit(client,headers).json['id']==task_id
    assert submit(client,headers,stock='000002').status_code==409
    assert app.extensions['worker'].once()
    task=client.get('/api/tasks/'+task_id,base_url=ORIGIN).json
    assert task['status']=='succeeded'
    assert task['result']['approved_script']['type_id']=='market-brief'
    assert {t['speaker'] for t in task['result']['approved_script']['turns']}=={'host'}
    assert 'snapshot' not in task and str(app.extensions['store'].root) not in json.dumps(task)
    video=next(a for a in task['artifacts'] if a['kind']=='mp4')
    downloaded=client.get(f'/api/tasks/{task_id}/artifacts/{video["id"]}',base_url=ORIGIN)
    assert downloaded.status_code==200 and downloaded.mimetype=='video/mp4'
    path=app.extensions['store'].artifact(video['id'],task_id)
    decoded=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_streams','-of','json',str(path)]))
    assert {stream['codec_type'] for stream in decoded['streams']}=={'audio','video'}
    check=client.post('/api/preflight',base_url=ORIGIN,headers=headers,json={'platforms':['bilibili']})
    assert check.json['platforms']['bilibili']['ok']
    publication=client.post(f'/api/tasks/{task_id}/publications',base_url=ORIGIN,headers=headers,json={'platform':'bilibili','reviewed':True,'ai_declaration':True})
    assert publication.status_code==202
    assert app.extensions['worker'].once()
    report=client.get(f'/api/tasks/{task_id}/publications',base_url=ORIGIN).json
    assert report['task_id']==task_id and report['publications'][0]['status']=='succeeded'
    duplicate=client.post(f'/api/tasks/{task_id}/publications',base_url=ORIGIN,headers=headers,json={'platform':'bilibili','reviewed':True,'ai_declaration':True})
    assert duplicate.status_code==409
    desktop=client.get('/desktop',base_url=ORIGIN)
    assert desktop.status_code==200 and '发布仍请用 Web'.encode() in desktop.data
    assert b'id="create-form"' in desktop.data and b'id="param-fields"' in desktop.data
    assert b'class="publish-form"' not in desktop.data
    assert viewer_url(ORIGIN)==ORIGIN+'/desktop'
    assert client.get('/api/tasks?type_id=market-brief&stock=000001&status=succeeded&since=2000-01-01&until=2100-01-01',base_url=ORIGIN).json['tasks'][0]['id']==task_id
    assert client.get('/api/tasks?stock=000002',base_url=ORIGIN).json['tasks']==[]


def test_workspace_uses_dialogs_instead_of_inline_detail(app):
    """详情/筛选/须知都是弹窗，主视图不再有常驻右栏长卷。"""
    client, headers = browser(app)
    for path in ('/', '/desktop'):
        page = client.get(path, base_url=ORIGIN)
        assert page.status_code == 200
        body = page.data
        for marker in (b'id="task-dialog"', b'id="task-body"', b'id="filter-dialog"',
                       b'id="guide-dialog"', b'id="create-dialog"', b'js-open-create',
                       b'id="task-stats"', b'id="quick-search"',
                       b'class="dialog-tab"', b'data-pane="overview"', b'data-pane="media"',
                       b'data-pane="publish"'):
            assert marker in body, (path, marker)
        assert b'class="workspace"' not in body and b'id="detail"' not in body
        assert b'data-view="create"' not in body
    # 发布表单只在 Web 端，且位于详情弹窗的发布分区里。
    assert b'class="publish-form"' in client.get('/', base_url=ORIGIN).data
    assert b'class="publish-form"' not in client.get('/desktop', base_url=ORIGIN).data


@pytest.mark.parametrize('bad_origin',['http://evil.invalid','null'])
def test_cross_origin_and_csrf_rejected(app,bad_origin):
    client,headers=browser(app)
    headers['Origin']=bad_origin
    assert submit(client,headers).status_code==403
    assert submit(client,{}).status_code==403
    assert client.get('/api/tasks',base_url='http://evil.invalid').status_code==403
    assert app.extensions['store'].list({})==[]


def test_validation_artifact_escape_and_missing_dependency(app,tmp_path):
    client,headers=browser(app)
    assert submit(client,headers,stock='../../file').status_code==400
    assert submit(client,headers,type_id='unknown').status_code==400
    assert submit(client,headers,model='unauthorized').status_code==503
    assert client.get('/api/tasks/nope',base_url=ORIGIN).status_code==404
    created=submit(client,headers); task_id=created.json['id']
    assert app.extensions['worker'].once()
    store=app.extensions['store'];task=store.get(task_id,private=True)
    video=next(a for a in task['artifacts'] if a['kind']=='mp4')
    path=store.root/video['path'];path.unlink(); path.symlink_to(Path('/etc/hosts'))
    assert client.get(f'/api/tasks/{task_id}/artifacts/{video["id"]}',base_url=ORIGIN).status_code==404


def test_model_list_excludes_non_dialogue_models_and_uses_config_default(app):
    """网关清单混着 TTS/embedding/生图：默认选中 chat 会让每次生成超时。"""
    assert "chat" not in dialogue_models(["chat", "qwen-plus", "text-embedding-v3",
                                          "qwen-audio-3.1-tts-flash", "wan2.7-image"])
    assert dialogue_models(["chat", "qwen-plus", "qwen3-vl-embedding"]) == ["qwen-plus"]
    client = app.test_client()
    result = client.get("/api/models", base_url=ORIGIN).json
    assert result["source"] == "oneapi"
    assert {m["id"] for m in result["models"]} == {"fixture-model"}
    assert result["default"] == "fixture-model"


def test_param_specs_follow_type_contract(app):
    client = app.test_client()
    result = client.get('/api/params?type_id=market-brief', base_url=ORIGIN)
    assert result.status_code == 200
    data = result.json
    assert data['type_id'] == 'market-brief'
    specs = {item['name']: item for item in data['params']}
    assert set(specs) == {'arc', 'duration_minutes', 'max_line_chars', 'message',
                          'canvas', 'risk_exchange', 'news_limit'}
    # 独白类型只给独白骨架，不给对辩骨架——选了不生效的参数等于没落地。
    assert [choice['value'] for choice in specs['arc']['choices']] == ['auto', 'deep_dive']
    assert (specs['duration_minutes']['min'], specs['duration_minutes']['max']) == (1, 1)
    assert client.get('/api/params?type_id=missing', base_url=ORIGIN).status_code == 400


def test_generation_params_are_validated_and_frozen_per_task(app):
    client, headers = browser(app)
    base = {'stock': '000001', 'type_id': 'market-brief', 'model': 'fixture-model'}

    def post(key, params):
        return client.post('/api/tasks', base_url=ORIGIN, headers={**headers, 'Idempotency-Key': key},
                           json={**base, 'params': params})

    assert post('bad-field', {'api_key': 'x'}).status_code == 400
    assert post('bad-arc', {'arc': 'mainline'}).status_code == 400
    assert post('bad-minutes', {'duration_minutes': 3}).status_code == 400
    assert post('bad-number', {'news_limit': '5'}).status_code == 400
    chosen = {'arc': 'deep_dive', 'duration_minutes': 1, 'max_line_chars': 120,
              'message': '重点讲海外收入', 'canvas': 'vertical',
              'risk_exchange': True, 'news_limit': 5}
    first = post('params-a', chosen)
    assert first.status_code == 202
    assert post('params-a', chosen).json['id'] == first.json['id']
    assert post('params-b', {**chosen, 'message': '另一版'}).json['id'] != first.json['id']
    assert post('params-a', {**chosen, 'message': '不同'}).status_code == 409
    task = app.extensions['store'].get(first.json['id'], private=True)
    config = task['snapshot']['config']
    assert config['dialogue']['arc'] == 'deep_dive'
    assert config['dialogue']['message'] == '重点讲海外收入'
    assert config['dialogue']['max_line_chars'] == 120
    assert config['dialogue']['risk_exchange'] is True
    assert config['video']['canvas'] == 'vertical'
    assert config['stock_data']['news_limit'] == 5
    assert task['snapshot']['params'] == chosen
    public = client.get('/api/tasks/' + first.json['id'], base_url=ORIGIN).json
    assert public['params'] == chosen and 'snapshot' not in public


def test_duration_override_writes_both_dialogue_layers():
    from stocktalk.platform.server import apply_params
    config = {'dialogue': {}, 'video': {}, 'stock_data': {}}
    apply_params(config, {'duration_minutes': 3, 'arc': 'crack', 'message': '看现金流'})
    assert config['dialogue']['min_duration_seconds'] == 180
    assert config['dialogue']['max_duration_seconds'] == 180
    assert config['dialogue']['monologue']['min_duration_seconds'] == 180
    assert config['dialogue']['monologue']['max_duration_seconds'] == 180
    assert config['dialogue']['arc'] == 'crack'


def test_publish_status_reports_one_shared_account_without_side_effects(app):
    client = app.test_client()
    result = client.get("/api/publish/status", base_url=ORIGIN)
    assert result.status_code == 200
    data = result.json
    assert {p["id"] for p in data["platforms"]} == set(PLATFORM_LABELS)
    assert data["account"] == "default" and "default" in data["accounts"]
    for item in data["platforms"]:
        assert "account" not in item and "accounts" not in item
        assert item["login_command"] == f"sau {item['id']} login"
        assert item["state"] in {"ready", "action_required", "unknown", "unchecked", "unavailable"}
    assert data["checked_at"] is None


def test_preflight_without_sau_returns_status_instead_of_error(app):
    """缺外置工具是「查不了」，不是接口故障：返回可操作状态，不再抛 503。"""

    class NoSau:
        def __init__(self, config):
            self.config = config

        def _require_sau(self):
            raise RuntimeError("sau CLI not found")

        def check_platforms(self, platforms):
            raise AssertionError("缺工具时不应执行探活")

    local = create_app({}, root=app.extensions["store"].root,
                       models=lambda: ["fixture-model"], publisher_factory=NoSau)
    local.config["TESTING"] = True
    client, headers = browser(local)
    response = client.post("/api/preflight", base_url=ORIGIN, headers=headers,
                           json={"platforms": ["bilibili"], "account": "main"})
    assert response.status_code == 200
    assert response.json["tool_ready"] is False and response.json["account"] == "main"
    assert response.json["platforms"]["bilibili"]["code"] == "DEPENDENCY_MISSING"
    status = client.get("/api/publish/status?account=main", base_url=ORIGIN).json
    assert status["account"] == "main" and status["tool_ready"] is False
    assert all(p["state"] == "unavailable" for p in status["platforms"])


def test_web_login_runs_sau_and_invalidates_probe(tmp_path):
    """网页一键登录：服务端代执行 sau login，成功后旧探活结论作废。"""
    config = load_config()
    config["video_types_dir"] = str(Path(__file__).resolve().parents[1] / "examples/video_types")
    config["publish"]["sau_dir"] = str(tmp_path)
    bin_dir = tmp_path / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    fake = bin_dir / "sau"
    fake.write_text("#!/bin/sh\necho args:$*\nexit 0\n")
    fake.chmod(0o755)
    local = create_app(config, root=tmp_path / "platform", models=lambda: ["fixture-model"])
    local.config["TESTING"] = True
    client, headers = browser(local)
    local.extensions["probe"] = {"douyin": {"ok": False, "checked_at": "stale"}}
    local.extensions["probe_account"] = "default"
    response = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                           json={"platform": "douyin", "account": "main"})
    assert response.status_code == 200
    assert response.json["ok"] is True and response.json["tool_ready"] is True
    assert response.json["account"] == "main"
    # 非 default 账号必须显式带 --account，否则登录写进 default，切换了也白切。
    assert response.json["detail"] == "args:douyin login --account main"
    assert "douyin" not in local.extensions["probe"]


def test_web_login_without_sau_returns_structured_result(app):
    """服务端缺工具时返回可读状态，不把登录按钮变成红色报错。"""

    class NoSau:
        def __init__(self, config):
            self.config = config

        def _require_sau(self):
            raise RuntimeError("sau CLI not found")

    local = create_app({}, root=app.extensions["store"].root,
                       models=lambda: ["fixture-model"], publisher_factory=NoSau)
    local.config["TESTING"] = True
    client, headers = browser(local)
    response = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                           json={"platform": "bilibili"})
    assert response.status_code == 200
    assert response.json["tool_ready"] is False and response.json["ok"] is False
    assert response.json["code"] == "DEPENDENCY_MISSING"


def test_web_login_rejects_unknown_platform_and_concurrent_runs(app):
    import threading
    client, headers = browser(app)
    assert client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                       json={"platform": "wechat"}).status_code == 400
    lock = threading.Lock()
    lock.acquire()
    app.extensions["login_lock"] = lock
    busy = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                       json={"platform": "bilibili"})
    assert busy.status_code == 409
    lock.release()


def test_account_is_shared_across_all_channels(app):
    """切换账号只需一次：状态、登录命令和预检都带同一个账号。"""
    seen = []

    class RecordingPublisher(DemoPublisher):
        def __init__(self, config):
            super().__init__(config)
            seen.append(config["publish"]["accounts"])

    local = create_app({"publish": {"account": "main", "platforms": ["douyin", "bilibili"]}},
                       root=app.extensions["store"].root, publisher_factory=RecordingPublisher)
    client, headers = browser(local)
    status = client.get("/api/publish/status", base_url=ORIGIN).json
    assert status["account"] == "main"
    assert all(p["login_command"].endswith("login --account main") for p in status["platforms"])
    client.post("/api/preflight", base_url=ORIGIN, headers=headers,
                json={"platforms": ["douyin", "bilibili"], "account": "main"})
    assert seen and all(set(accounts.values()) == {"main"} for accounts in seen)


def test_one_global_account_picker_for_all_channels(app):
    client, _ = browser(app)
    page = client.get("/", base_url=ORIGIN).data
    assert b'id="global-account"' in page
    assert page.count(b'name="account"') == 1
    assert b'<input type="hidden" name="account"' in page
    # 登录是网页按钮（服务端代执行），不再向用户展示要手动敲的命令。
    assert b'id="wizard-login"' in page and b'id="copy-command"' not in page
    source = (Path(__file__).resolve().parents[1] / "frontend/workbench.ts").read_text(encoding="utf-8")
    assert "stocktalk.account." not in source  # 不再按渠道各存一份账号


def test_param_specs_include_help_text(app):
    client = app.test_client()
    specs = client.get("/api/params?type_id=market-brief", base_url=ORIGIN).json["params"]
    assert specs and all(spec.get("help") for spec in specs)
    message = next(spec for spec in specs if spec["name"] == "message")
    assert "不会编造数字" in message["help"]


def test_failure_diagnosis_and_explicit_retry(app):
    client, headers = browser(app)
    store = app.extensions["store"]
    task_id = submit(client, headers, params={"message": "只看现金流"}).json["id"]
    store.fail(task_id, {"code": "UPSTREAM_TIMEOUT", "message": "网关超时"})
    diagnosis = client.get(f"/api/tasks/{task_id}/diagnosis", base_url=ORIGIN).json
    assert diagnosis["title"] == "网关生成超时"
    assert diagnosis["retryable"] is True and diagnosis["require_ack"] is True
    assert any("确认" in action for action in diagnosis["actions"])
    # 结果未知类必须先确认，防止重复生成造成损失。
    unacknowledged = client.post(f"/api/tasks/{task_id}/retry", base_url=ORIGIN, headers=headers, json={})
    assert unacknowledged.status_code == 409
    retried = client.post(f"/api/tasks/{task_id}/retry", base_url=ORIGIN, headers=headers,
                          json={"acknowledge_unknown": True})
    assert retried.status_code == 202
    assert retried.json["from_task"] == task_id and retried.json["id"] != task_id
    new_task = store.get(retried.json["id"], private=True)
    assert new_task["stock"] == "000001"
    assert new_task["snapshot"]["params"]["message"] == "只看现金流"
    assert store.get(task_id)["status"] == "failed"
    # 成功任务不允许重试。
    second_headers = {**headers, "Idempotency-Key": "retry-success-second"}
    succeeded = submit(client, second_headers, stock="000002").json["id"]
    app.extensions["worker"].once()
    assert client.post(f"/api/tasks/{succeeded}/retry", base_url=ORIGIN, headers=headers,
                       json={"acknowledge_unknown": True}).status_code == 409


def test_publish_status_carries_login_guidance(app):
    client = app.test_client()
    data = client.get("/api/publish/status", base_url=ORIGIN).json
    for item in data["platforms"]:
        assert item["login_command"] == f"sau {item['id']} login"
        assert item["next_action"]


def app_with_cookies(tmp_path, accounts):
    """隔离的 cookie 目录：所有渠道都登录了 accounts 里的账号。"""
    config = load_config()
    config["video_types_dir"] = str(Path(__file__).resolve().parents[1] / "examples/video_types")
    config["publish"]["sau_dir"] = str(tmp_path)
    cookies = tmp_path / "cookies"
    cookies.mkdir()
    for platform in config["publish"]["platforms"]:
        for account in accounts:
            (cookies / f"{platform}_{account}.json").write_text("{}")
    local = create_app(config, root=tmp_path / "platform", models=lambda: ["fixture-model"],
                       publisher_factory=DemoPublisher, pipeline_factory=DemoPipeline)
    local.config["TESTING"] = True
    return local


def test_publication_uses_shared_account_from_request(tmp_path):
    local = app_with_cookies(tmp_path, ["main"])
    client, headers = browser(local)
    task_id = submit(client, headers).json["id"]
    assert local.extensions["worker"].once()
    headers["Idempotency-Key"] = "account-choice"
    created = client.post(f"/api/tasks/{task_id}/publications", base_url=ORIGIN, headers=headers,
                          json={"platform": "bilibili", "account": "main", "reviewed": True, "ai_declaration": True})
    assert created.status_code == 202
    assert client.get(f"/api/tasks/{task_id}/publications", base_url=ORIGIN).json["publications"][0]["account"] == "main"


def test_publication_rejects_account_without_cookies(tmp_path):
    local = app_with_cookies(tmp_path, ["default"])
    client, headers = browser(local)
    task_id = submit(client, headers).json["id"]
    assert local.extensions["worker"].once()
    created = client.post(f"/api/tasks/{task_id}/publications", base_url=ORIGIN, headers=headers,
                          json={"platform": "bilibili", "account": "main", "reviewed": True, "ai_declaration": True})
    # 已有 cookie 目录时，未登录过的账号必须被拒绝，不能悄悄回落到 default。
    assert created.status_code == 400
    assert "cookie" in created.json["error"]["message"]


def test_snapshot_survives_type_removal_and_config_changes(app):
    client,headers=browser(app)
    task_id=submit(client,headers).json['id']
    task=app.extensions['store'].get(task_id,private=True)
    assert task['snapshot']['config']['_frozen_type']['id']=='market-brief'
    assert 'ONEAPI_API_KEY' not in task['snapshot']
    shutil.rmtree(Path(task['snapshot']['config']['video_types_dir']))
    assert app.extensions['worker'].once()
    assert app.extensions['store'].get(task_id)['status']=='succeeded'


def test_recovery_no_replay_and_targeted_retry(tmp_path):
    store=Store(tmp_path)
    task_id,_=store.create('key',{'stock':'000001','type_id':'debate','model':'m'},{})
    assert store.claim()['attempt']==1
    pub=store.publish(task_id,'bilibili','default',{'ai_declaration':True})
    assert store.claim_publication()['id']==pub
    assert store.recover()
    assert store.get(task_id)['status']=='interrupted'
    assert store.publications(task_id)[0]['status']=='outcome_unknown'
    assert store.claim() is None and store.claim_publication() is None
    with pytest.raises(Conflict): store.publish(task_id,'bilibili','default',{},pub)
    failed=store.publish(task_id,'douyin','default',{})
    store.finish_publication(failed,'failed',{'code':'EXPLICIT_REJECTION'})
    retry=store.publish(task_id,'douyin','default',{},failed)
    assert retry!=failed
    with pytest.raises(Conflict):store.publish(task_id,'kuaishou','default',{},failed)
    assert store.publications(task_id)[0]['status']=='outcome_unknown'


@pytest.mark.parametrize('url',['https://evil.invalid','http://localhost:8765','file:///tmp/index','http://127.0.0.1:8765/other','http://user@127.0.0.1:8765'])
def test_desktop_address_is_local(url):
    with pytest.raises(ValueError):viewer_url(url)


def test_two_renders_have_separate_immutable_outputs(app):
    client,headers=browser(app)
    first=submit(client,headers).json['id'];assert app.extensions['worker'].once()
    before=app.extensions['store'].get(first,private=True)
    first_path=Path(before['result']['video_path']);first_bytes=first_path.read_bytes()
    headers['Idempotency-Key']='second'
    second=submit(client,headers,stock='000002').json['id'];assert app.extensions['worker'].once()
    after=app.extensions['store'].get(second,private=True)
    assert first!=second and first_path!=Path(after['result']['video_path'])
    assert first_path.read_bytes()==first_bytes


def test_concurrent_idempotent_creation_has_single_winner(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store=Store(tmp_path)
    request={'stock':'000001','type_id':'debate','model':'m'}
    with ThreadPoolExecutor(max_workers=4) as pool:
        result=list(pool.map(lambda _:store.create('same',request,{}),range(8)))
    assert len({task_id for task_id,created in result})==1
    assert sum(created for task_id,created in result)==1


def test_inline_credentials_rejected_before_database_is_created(tmp_path):
    config=load_config();config['tts'].setdefault('options',{})['api_key']='fixture-secret'
    with pytest.raises(ValueError,match='凭据只能'):
        create_app(config,root=tmp_path/'private',models=lambda:['m'])
    assert not (tmp_path/'private/tasks.sqlite3').exists()


@pytest.mark.parametrize('query', ['type=market-brief', 'unknown=value', 'stock=000001&typo=x'])
def test_unknown_task_filters_rejected(app, query):
    client, headers = browser(app)
    assert submit(client, headers).status_code == 202
    result = client.get('/api/tasks?' + query, base_url=ORIGIN)
    assert result.status_code == 400
    assert result.json['error']['code'] == 'INVALID_INPUT'


@pytest.mark.parametrize('query,count,start', [
    ('limit=20&offset=0', 20, 104),
    ('type_id=market-brief&limit=200&offset=0', 100, 104),
    ('stock=000001&limit=20&offset=20', 20, 84),
])
def test_workbench_task_pagination(app, query, count, start):
    store = app.extensions['store']
    task_ids = [store.create(str(index), {'stock': '000001', 'type_id': 'market-brief', 'model': 'fixture-model'}, {})[0]
                for index in range(105)]
    with store.connection() as db:
        for index, task_id in enumerate(task_ids):
            db.execute('UPDATE task SET created_at=? WHERE id=?', (f'2026-01-01T00:{index // 60:02}:{index % 60:02}Z', task_id))
    client, _ = browser(app)
    result = client.get('/api/tasks?' + query, base_url=ORIGIN)
    assert result.status_code == 200
    tasks = result.json['tasks']
    assert len(tasks) == count
    assert [task['created_at'] for task in tasks] == [
        f'2026-01-01T00:{index // 60:02}:{index % 60:02}Z'
        for index in range(start, start - count, -1)
    ]
