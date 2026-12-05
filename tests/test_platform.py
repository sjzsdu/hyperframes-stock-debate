"""AC-02/03/06/07/09: HTTP contract plus real readable fixture media, no external APIs."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import shutil
from types import SimpleNamespace

import pytest

import stocktalk.platform.server as server_module
from stocktalk.modules.topic_picker import TopicError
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


PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'\x00' * 96


def login_app(tmp_path, script, *, publish_options=None):
    """假 SAU 运行时：venv python 就是假桥脚本，逐行吐 JSON 事件。"""
    sau = tmp_path / 'sau'
    (sau / 'cookies').mkdir(parents=True)
    bin_dir = sau / '.venv' / 'bin'
    bin_dir.mkdir(parents=True)
    cli = bin_dir / 'sau'
    cli.write_text('#!/bin/sh\nexit 0\n')
    cli.chmod(0o755)
    bridge_python = bin_dir / 'python'
    bridge_python.write_text(script if script.startswith('#!') else '#!/bin/sh\n' + script)
    bridge_python.chmod(0o755)
    qr = tmp_path / 'qr.png'
    qr.write_bytes(PNG_BYTES)
    config = load_config()
    config['video_types_dir'] = str(Path(__file__).resolve().parents[1] / 'examples/video_types')
    config['publish']['sau_dir'] = str(sau)
    config['publish'].update(publish_options or {})
    local = create_app(config, root=tmp_path / 'platform', models=lambda: ['fixture-model'])
    local.config['TESTING'] = True
    return local, sau, qr


def wait_state(client, session_id, expected, *, attempts=40, interval=0.05):
    import time
    for _ in range(attempts):
        state = client.get(f'/api/publish/login/status?session={session_id}', base_url=ORIGIN).json
        if state['state'] == expected:
            return state
        time.sleep(interval)
    raise AssertionError(f'login session never reached {expected}: {state}')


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


def test_topic_pool_reads_tongstock_without_faking_empty_data(tmp_path, monkeypatch):
    """选题池：榜单/自选走服务端适配器；tongstock 失败必须显式报 503。"""
    class FakePicker:
        def __init__(self, config):
            assert config["topics"]["executable"] == "/fixture/tongstock"

        def ledger(self):
            return {"603773": {"published": True, "runs": 2}}

        def topics(self, top=10, *, refresh=False):
            return [SimpleNamespace(rank=1, code="603773", name="沃格光电", mentions=28, hot_score=654,
                                    headlines=({"title": "2连板沃格光电：拟定增募资不超15亿元",
                                                "summary": "财联社11月30日电，公司拟向特定对象发行A股股票…",
                                                "source": "财联社",
                                                "publishTime": "2026-11-30T03:14:16-08:00",
                                                "url": "https://api3.cls.cn/share/article/2548546",
                                                "matchReason": "数据源原生关联"},))]

    class FakeClient:
        def __init__(self, config):
            pass

        def get_watchlist(self, group):
            assert group == "谈股论金"
            return [
                {"code": "600180", "name": "*ST瑞茂", "note": "tangulunjin 2026-11-29",
                 "added_at": "2026-11-29T21:28:37-08:00", "auto_added": True},
                {"code": "000001", "name": "平安银行", "note": "手动", "added_at": "2026-11-20T10:00:00+08:00",
                 "auto_added": False},
            ]

    monkeypatch.setattr(server_module, "TopicPicker", FakePicker)
    monkeypatch.setattr(server_module, "StockDataClient", FakeClient)
    monkeypatch.setattr(server_module, "_tongstock_executable", lambda configured: "/fixture/tongstock")
    config = load_config()
    config["video_types_dir"] = str(Path(__file__).resolve().parents[1] / "examples/video_types")
    local = create_app(config, root=tmp_path, models=lambda: ["fixture-model"],
                       pipeline_factory=DemoPipeline, publisher_factory=DemoPublisher)
    local.config["TESTING"] = True
    client, _ = browser(local)

    topics = client.get("/api/topics", base_url=ORIGIN)
    assert topics.status_code == 200
    first = topics.json["items"][0]
    assert {k: first[k] for k in ("rank", "code", "name", "mentions", "hot_score", "published", "runs")} == {
        "rank": 1, "code": "603773", "name": "沃格光电", "mentions": 28, "hot_score": 654,
        "published": True, "runs": 2}
    # 资讯随榜单一起下发（tongstock topic 的 headlines），并统一成前端直接消费的 snake_case。
    assert first["headlines"] == [{"title": "2连板沃格光电：拟定增募资不超15亿元",
                                   "summary": "财联社11月30日电，公司拟向特定对象发行A股股票…",
                                   "source": "财联社", "publish_time": "2026-11-30T03:14:16-08:00",
                                   "url": "https://api3.cls.cn/share/article/2548546",
                                   "match_reason": "数据源原生关联"}]
    assert topics.json["limit"] == 10
    watchlist = client.get("/api/watchlist", base_url=ORIGIN)
    assert watchlist.status_code == 200
    assert watchlist.json["group"] == "谈股论金" and watchlist.json["total"] == 2
    assert [item["auto_added"] for item in watchlist.json["items"]] == [True, False]

    def fail(self, top=10, *, refresh=False):
        assert refresh is True
        raise TopicError("tongstock topic 超时（120s），今日榜单取不到。")

    monkeypatch.setattr(FakePicker, "topics", fail)
    broken = client.get("/api/topics?force=1", base_url=ORIGIN)
    assert broken.status_code == 503
    assert broken.json["error"]["code"] == "TONGSTOCK_UNAVAILABLE"
    assert "超时" in broken.json["error"]["message"]

    page = client.get("/", base_url=ORIGIN).data
    for marker in (b'data-view="topics"', b'data-view="watchlist"', b'id="topic-list"',
                   b'id="news-list"', b'id="news-add"', b'id="topic-limit"',
                   b'id="watchlist-list"', b'id="show-auto"', b'id="refresh-topics"'):
        assert marker in page, marker
    root = Path(__file__).resolve().parents[1]
    js = (root / "stocktalk/platform/static/workbench.js").read_text(encoding="utf-8")
    source = (root / "frontend/workbench.ts").read_text(encoding="utf-8")
    for text in ("/api/topics?limit=", "/api/watchlist", "show-auto", "news-list", "headlines"):
        assert text in js and text in source, text


def test_topic_pool_limit_is_part_of_the_cache_key(tmp_path, monkeypatch):
    """改条数就是换一份榜单：limit 必须进缓存键，否则 10→20 会拿到 10 条的旧结果。"""
    seen: list[tuple[int, bool]] = []

    class FakePicker:
        def __init__(self, config):
            pass

        def ledger(self):
            return {}

        def topics(self, top=10, *, refresh=False):
            seen.append((top, refresh))
            return [SimpleNamespace(rank=i, code=f"{i:06d}", name=f"股票{i}", mentions=i,
                                    hot_score=float(i), headlines=())
                    for i in range(1, top + 1)]

    class FakeClient:
        def __init__(self, config):
            pass

        def get_watchlist(self, group):
            return []

    monkeypatch.setattr(server_module, "TopicPicker", FakePicker)
    monkeypatch.setattr(server_module, "StockDataClient", FakeClient)
    monkeypatch.setattr(server_module, "_tongstock_executable", lambda configured: "/fixture/tongstock")
    config = load_config()
    config["video_types_dir"] = str(Path(__file__).resolve().parents[1] / "examples/video_types")
    local = create_app(config, root=tmp_path, models=lambda: ["fixture-model"],
                       pipeline_factory=DemoPipeline, publisher_factory=DemoPublisher)
    local.config["TESTING"] = True
    client, _ = browser(local)

    narrow = client.get("/api/topics", base_url=ORIGIN).json
    assert len(narrow["items"]) == 10 and narrow["limit"] == 10
    wide = client.get("/api/topics?limit=20", base_url=ORIGIN).json
    assert len(wide["items"]) == 20 and wide["limit"] == 20
    # 同参数第二次命中缓存，不会重复拉起 CLI
    assert client.get("/api/topics?limit=20", base_url=ORIGIN).json["items"][0]["code"] == "000001"
    assert seen == [(10, False), (20, False)]
    forced = client.get("/api/topics?limit=20&force=1", base_url=ORIGIN)
    assert forced.status_code == 200
    assert seen[-1] == (20, True)
    # 非法条数是 400，不能变成 500，也不能悄悄吞掉
    for bad_limit in ("abc", "0", "999"):
        bad = client.get(f"/api/topics?limit={bad_limit}", base_url=ORIGIN)
        assert bad.status_code == 400, bad_limit
        assert bad.json["error"]["code"] == "INVALID_INPUT"


def test_login_modal_wires_async_qrcode_and_code_endpoints(app):
    """登录从同步阻塞改成弹窗 + 轮询；页面文案不能再许诺服务端浏览器窗口。"""
    client, _ = browser(app)
    page = client.get('/', base_url=ORIGIN).data
    for marker in (b'id="login-dialog"', b'id="login-qrcode"', b'id="login-code-box"',
                   b'id="login-code"', b'id="login-retry"'):
        assert marker in page, marker
    assert '在弹出的浏览器窗口'.encode() not in page
    root = Path(__file__).resolve().parents[1]
    js = (root / 'stocktalk/platform/static/workbench.js').read_text(encoding='utf-8')
    source = (root / 'frontend/workbench.ts').read_text(encoding='utf-8')
    for text in ('/api/publish/login/status', '/api/publish/login/code', 'setInterval', '2000'):
        assert text in js and text in source, text


def test_favicon_assets_are_declared_and_served(app):
    """Web 与桌面共用一套标签页图标：页面声明 + 静态资源 + 根路径兜底。"""
    client, _ = browser(app)
    for path in ('/', '/desktop'):
        page = client.get(path, base_url=ORIGIN)
        assert page.status_code == 200
        for marker in (b'rel="icon" type="image/svg+xml" href="/static/favicon.svg"',
                       b'rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png"',
                       b'rel="alternate icon" href="/favicon.ico"',
                       b'rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png"'):
            assert marker in page.data, (path, marker)
    expected = {'/static/favicon.svg': 'image/svg+xml',
                '/static/favicon-16.png': 'image/png',
                '/static/favicon-32.png': 'image/png',
                '/static/favicon-192.png': 'image/png',
                '/static/apple-touch-icon.png': 'image/png'}
    for url, mimetype in expected.items():
        resp = client.get(url, base_url=ORIGIN)
        assert resp.status_code == 200, url
        assert resp.mimetype == mimetype, (url, resp.mimetype)
        assert len(resp.data) > 100, url
    ico = client.get('/favicon.ico', base_url=ORIGIN)
    assert ico.status_code == 200
    assert ico.mimetype in ('image/x-icon', 'image/vnd.microsoft.icon')
    assert ico.data.startswith(b'\x00\x00\x01\x00')


def test_param_grid_uses_uniform_slots():
    """参数网格必须每个字段都有标题/控件/脚注三槽位，别退回「范围提示只给数字字段」的错位版式。"""
    root = Path(__file__).resolve().parents[1]
    js = (root / 'stocktalk/platform/static/workbench.js').read_text(encoding='utf-8')
    css = (root / 'stocktalk/platform/static/workbench.css').read_text(encoding='utf-8')
    template = (root / 'stocktalk/platform/templates/index.html').read_text(encoding='utf-8')
    for marker in ('param-head', 'param-control', 'param-note', 'param-switch',
                   'field.append(wrap, textNode("small", note, "param-note"))',
                   'param-group', 'param-advanced', 'currentParamValues',
                   'paramLabels', 'paramKinds', 'dataset.default'):
        assert marker in js, marker
    assert 'id="param-fields" class="param-stack"' in template
    assert '.param-note' in css and '.param-help' in css
    assert '.param-head:hover .param-help' not in css, '帮助气泡不应由整行悬停触发'
    assert '.param-advanced' in css and '.param-group-title' in css
    assert 'paramNames' not in js, '参数摘要不该再硬编码一份 label 映射'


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
    assert data['strategy'] == 'monologue'
    assert [g['id'] for g in data['groups']] == ['script', 'visual', 'data', 'publish']
    assert data['labels']['arc'] == '叙事骨架'
    specs = {item['name']: item for item in data['params']}
    # 独白形态：没有第二个人可接话，片尾接力 / 短回应 / 抖音快评版都不该出现。
    assert set(specs) == {'arc', 'duration_minutes', 'max_line_chars', 'message', 'canvas',
                          'news_limit', 'temperature', 'max_tokens', 'opening_gate',
                          'subtitles', 'cover_style', 'news_days'}
    assert all('group' in s and 'advanced' in s and s.get('help') for s in specs.values())
    # 独白类型只给独白骨架，不给对辩骨架——选了不生效的参数等于没落地。
    assert [choice['value'] for choice in specs['arc']['choices']] == ['auto', 'deep_dive']
    assert (specs['duration_minutes']['min'], specs['duration_minutes']['max']) == (1, 1)
    assert specs['duration_minutes']['value'] == 1
    # 独白是连讲的长段落，默认值与范围都不能沿用对辩的短交锋。
    assert specs['max_line_chars']['value'] == 220
    assert (specs['max_line_chars']['min'], specs['max_line_chars']['max']) == (80, 300)
    assert client.get('/api/params?type_id=missing', base_url=ORIGIN).status_code == 400


def test_params_change_with_video_type(app):
    """切一次视频类型，参数集合、默认值、范围、骨架选项都要真的换一组。"""
    client = app.test_client()
    debate = {s['name']: s for s in client.get('/api/params?type_id=debate', base_url=ORIGIN).json['params']}
    mono = {s['name']: s for s in client.get('/api/params?type_id=monologue', base_url=ORIGIN).json['params']}
    debate_only = {'risk_exchange', 'short_line_chars', 'short_form_enabled', 'short_form_max_seconds'}
    assert debate_only <= set(debate) and not (debate_only & set(mono))
    assert debate['max_line_chars']['value'] == 80 and mono['max_line_chars']['value'] == 220
    assert (debate['max_line_chars']['min'], debate['max_line_chars']['max']) == (30, 150)
    assert (mono['max_line_chars']['min'], mono['max_line_chars']['max']) == (80, 300)
    assert (debate['duration_minutes']['min'], debate['duration_minutes']['max']) == (2, 5)
    assert (mono['duration_minutes']['min'], mono['duration_minutes']['max']) == (2, 4)
    assert 'crack' in [c['value'] for c in debate['arc']['choices']]
    assert [c['value'] for c in mono['arc']['choices']] == ['auto', 'deep_dive']
    # 核心项常显、进阶项折叠，两组都要有分组与帮助文案。
    assert any(s['advanced'] for s in debate.values()) and any(not s['advanced'] for s in debate.values())


def test_param_defaults_match_generator_effective_values():
    """页面默认值必须等于生成器真正吃到的值，别做「显示 80、实际 220」的假参数。"""
    from copy import deepcopy
    from stocktalk.pipeline import load_config
    from stocktalk.video_types import TypeCatalog, bind_type
    from stocktalk.modules.dialogue_generator import create_dialogue_generator
    from stocktalk.platform.server import param_specs
    config = load_config()
    config['video_types_dir'] = str(Path(__file__).resolve().parents[1] / 'examples/video_types')
    catalog = TypeCatalog(config['video_types_dir'])
    for type_id in ('debate', 'monologue', 'market-brief'):
        t = catalog.get(type_id)
        specs = {s['name']: s for s in param_specs(t, config)}
        effective = deepcopy(config)
        effective.setdefault('dialogue', {})['type_id'] = type_id
        bind_type(effective)
        cfg = create_dialogue_generator(effective).config
        assert specs['max_line_chars']['value'] == cfg.max_line_chars, type_id
        assert specs['duration_minutes']['value'] == round(cfg.max_duration_seconds / 60), type_id
        assert specs['arc']['value'] == cfg.arc, type_id
        assert float(specs['temperature']['value']) == cfg.temperature, type_id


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
    # 对辩专属参数不能混进独白任务：白名单按形态收窄，不是一张全局表。
    assert post('cross-strategy', {'risk_exchange': True}).status_code == 400
    chosen = {'arc': 'deep_dive', 'duration_minutes': 1, 'max_line_chars': 120,
              'message': '重点讲海外收入', 'canvas': 'vertical',
              'news_limit': 5, 'subtitles': 'full'}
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
    assert config['video']['canvas'] == 'vertical'
    assert config['video']['subtitles'] == 'full'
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


def test_new_generation_params_land_in_real_config_paths(app):
    """新暴露的变量必须写进流水线真正读取的路径，不能只进快照不生效。"""
    client, headers = browser(app)
    params = {'duration_minutes': 3, 'max_line_chars': 100, 'short_line_chars': 30,
              'temperature': '1.2', 'max_tokens': 12000, 'opening_gate': False,
              'subtitles': 'full', 'cover_style': 'monologue', 'news_days': 7,
              'short_form_enabled': False, 'short_form_max_seconds': 75}
    resp = client.post('/api/tasks', base_url=ORIGIN, headers=headers,
                       json={'stock': '000001', 'type_id': 'debate', 'model': 'fixture-model',
                             'params': params})
    assert resp.status_code == 202, resp.json
    snapshot = app.extensions['store'].get(resp.json['id'], private=True)['snapshot']
    cfg = snapshot['config']
    d, v, stock, cover = (cfg['dialogue'], cfg['video'], cfg['stock_data'], cfg['cover'])
    short = cfg['publish']['short_form']
    assert d['short_line_chars'] == 30 and d['temperature'] == 1.2 and d['max_tokens'] == 12000
    assert d['opening_gate'] is False and d['max_line_chars'] == 100
    assert d['min_duration_seconds'] == 180 and d['monologue']['min_duration_seconds'] == 180
    assert d['monologue']['max_line_chars'] == 100  # 独白层同步，否则切形态时被默认值盖掉
    assert v['subtitles'] == 'full' and stock['news_days'] == 7
    assert cover['style'] == 'monologue'
    assert short['enabled'] is False and short['max_seconds'] == 75
    assert snapshot['params']['temperature'] == 1.2  # 下拉字符串在服务端转成真数值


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
    local.extensions["store"].add_account("main")
    client, headers = browser(local)
    response = client.post("/api/preflight", base_url=ORIGIN, headers=headers,
                           json={"platforms": ["bilibili"], "account": "main"})
    assert response.status_code == 200
    assert response.json["tool_ready"] is False and response.json["account"] == "main"
    assert response.json["platforms"]["bilibili"]["code"] == "DEPENDENCY_MISSING"
    status = client.get("/api/publish/status?account=main", base_url=ORIGIN).json
    assert status["account"] == "main" and status["tool_ready"] is False
    assert all(p["state"] == "unavailable" for p in status["platforms"])


def test_web_login_streams_qrcode_and_success(tmp_path):
    """pending→qrcode→success：POST 立即返回会话，二维码/data URL 由轮询取回。"""
    script = (f'echo \'{{"event":"qrcode","path":"{tmp_path}/qr.png"}}\'\n'
              'sleep 0.1\n'
              'echo \'{"event":"success","detail":"扫码成功"}\'\n')
    local, sau, qr = login_app(tmp_path, script)
    local.extensions["store"].add_account("main")
    client, headers = browser(local)
    local.extensions["probe"] = {"douyin": {"ok": False, "checked_at": "stale"}}
    local.extensions["probe_account"] = "main"
    response = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                           json={"platform": "douyin", "account": "main"})
    assert response.status_code == 202
    assert response.json["tool_ready"] is True and response.json["account"] == "main"
    session_id = response.json["session_id"]
    assert wait_state(client, session_id, "qrcode")["qrcode"].startswith("data:image/png;base64,")
    success = wait_state(client, session_id, "success")
    assert success["detail"] == "扫码成功"
    assert success["platform"] == "douyin" and success["account"] == "main"
    # 登录态变了，该账号旧探活结论作废。
    assert "douyin" not in local.extensions["probe"]


def test_login_bridge_path_resolves_installed_layout(tmp_path, monkeypatch):
    """模拟 pip 非 editable 安装：源码树候选不存在，桥脚本在 $STOCKTALK_APP_DIR/runtime。"""
    installed = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "stocktalk" / "platform" / "server.py"
    installed.parent.mkdir(parents=True)
    monkeypatch.setattr(server_module, "__file__", str(installed))
    app_dir = tmp_path / "app"
    bridge = app_dir / "runtime" / "sau_login_bridge.py"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("# installed bridge\n")
    monkeypatch.setenv("STOCKTALK_APP_DIR", str(app_dir))
    assert server_module._login_bridge_path() == bridge
    assert server_module._login_bridge_candidates() == (
        tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "runtime" / "sau_login_bridge.py",
        bridge,
    )


def test_login_bridge_path_falls_back_to_source_tree(tmp_path, monkeypatch):
    """两个候选都不存在时退回源码树路径，错误信息能点名它。"""
    installed = tmp_path / "venv" / "site-packages" / "stocktalk" / "platform" / "server.py"
    monkeypatch.setattr(server_module, "__file__", str(installed))
    app_dir = tmp_path / "empty-app"
    app_dir.mkdir()
    monkeypatch.setenv("STOCKTALK_APP_DIR", str(app_dir))
    source = tmp_path / "venv" / "site-packages" / "runtime" / "sau_login_bridge.py"
    assert server_module._login_bridge_path() == source
    assert not source.is_file()


def test_web_login_uses_installed_app_bridge(tmp_path, monkeypatch):
    """已安装布局下真正发起登录：必须解析到 $STOCKTALK_APP_DIR 里的桥。"""
    script = (f'echo \'{{"event":"qrcode","path":"{tmp_path}/qr.png"}}\'\n'
              'sleep 1\n'
              'echo \'{"event":"success"}\'\n')
    local, _, _ = login_app(tmp_path, script)
    client, headers = browser(local)
    installed = tmp_path / "venv" / "site-packages" / "stocktalk" / "platform" / "server.py"
    monkeypatch.setattr(server_module, "__file__", str(installed))
    app_dir = tmp_path / "app"
    bridge = app_dir / "runtime" / "sau_login_bridge.py"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("# installed bridge\n")
    monkeypatch.setenv("STOCKTALK_APP_DIR", str(app_dir))
    response = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                           json={"platform": "douyin"})
    assert response.status_code == 202 and response.json["tool_ready"] is True
    session_id = response.json["session_id"]
    assert wait_state(client, session_id, "qrcode")["qrcode"].startswith("data:image/png;base64,")
    assert wait_state(client, session_id, "success")["detail"] == "登录成功，正在复核状态…"


def test_login_without_qrcode_has_separate_preparation_deadline(tmp_path):
    local, _, _ = login_app(tmp_path, 'echo \'{"event":"status","detail":"正在准备B站工具"}\'\nsleep 10\n',
                            publish_options={'login_qrcode_timeout_seconds': 0.15})
    client, headers = browser(local)
    started = client.post('/api/publish/login', base_url=ORIGIN, headers=headers,
                          json={'platform': 'bilibili'}).json
    result = wait_state(client, started['session_id'], 'timeout', attempts=40)
    assert '二维码准备超时' in result['detail']
    assert '正在准备B站工具' in result['detail']
    assert '二维码可能已失效' not in result['detail']


def test_web_login_missing_bridge_detail_lists_candidates(tmp_path, monkeypatch):
    local, _, _ = login_app(tmp_path, 'echo \'{"event":"success"}\'\n')
    client, headers = browser(local)
    # app 建好后再切到「已安装」布局，避免 __file__ 影响模板/静态目录定位。
    installed = tmp_path / "venv" / "site-packages" / "stocktalk" / "platform" / "server.py"
    monkeypatch.setattr(server_module, "__file__", str(installed))
    app_dir = tmp_path / "empty-app"
    app_dir.mkdir()
    monkeypatch.setenv("STOCKTALK_APP_DIR", str(app_dir))
    response = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                           json={"platform": "douyin"})
    assert response.status_code == 200
    assert response.json["code"] == "DEPENDENCY_MISSING" and response.json["tool_ready"] is False
    detail = response.json["detail"]
    assert str(tmp_path / "venv" / "site-packages" / "runtime" / "sau_login_bridge.py") in detail
    assert str(app_dir / "runtime" / "sau_login_bridge.py") in detail
    assert str(tmp_path / "sau" / ".venv" / "bin" / "python") in detail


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


def test_web_login_rejects_unknown_platform_and_concurrent_runs(tmp_path):
    import threading
    local, _, _ = login_app(tmp_path, 'echo \'{"event":"qrcode"}\'\n')
    client, headers = browser(local)
    assert client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                       json={"platform": "wechat"}).status_code == 400
    lock = threading.Lock()
    lock.acquire()
    local.extensions["login_lock"] = lock
    busy = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                       json={"platform": "bilibili"})
    assert busy.status_code == 409
    assert busy.json["error"]["code"] == "CONFLICT"
    lock.release()


def test_web_login_releases_gate_when_bridge_cannot_spawn(tmp_path):
    local, _, _ = login_app(tmp_path, 'echo \'{"event":"qrcode"}\'\n')
    flow = local.extensions['login_flow']
    original = flow._popen

    def broken(*args, **kwargs):
        raise OSError('no exec')

    flow._popen = broken
    client, headers = browser(local)
    assert client.post('/api/publish/login', base_url=ORIGIN, headers=headers,
                       json={'platform': 'douyin'}).status_code == 500
    flow._popen = original
    # 启动失败不能把互斥锁永久占住。
    assert client.post('/api/publish/login', base_url=ORIGIN, headers=headers,
                       json={'platform': 'douyin'}).status_code == 202


def test_web_login_reports_failure_detail(tmp_path):
    local, _, _ = login_app(tmp_path,
                            'echo \'{"event":"failed","detail":"二维码已被刷新"}\'\n')
    client, headers = browser(local)
    session_id = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                             json={"platform": "tencent"}).json["session_id"]
    failed = wait_state(client, session_id, "failed")
    assert failed["detail"] == "二维码已被刷新"
    assert failed["qrcode"] == ""


def test_web_login_times_out_and_releases_gate(tmp_path):
    local, _, _ = login_app(tmp_path, 'sleep 5\n',
                            publish_options={"login_timeout_seconds": 0.4})
    client, headers = browser(local)
    session_id = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                             json={"platform": "douyin"}).json["session_id"]
    timed_out = wait_state(client, session_id, "timeout", attempts=40)
    assert "超时" in timed_out["detail"]
    # 超时后互斥锁必须还给下一个人。
    retry = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                        json={"platform": "douyin"})
    assert retry.status_code == 202 and retry.json["session_id"] != session_id


def test_web_login_code_lands_in_sau_verify_code_file(tmp_path):
    script = ('echo \'{"event":"qrcode"}\'\n'
              'echo \'{"event":"awaiting_code","detail":"需要短信验证码"}\'\n'
              'sleep 1\n'
              'echo \'{"event":"success"}\'\n')
    local, sau, _ = login_app(tmp_path, script)
    client, headers = browser(local)
    session_id = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                             json={"platform": "douyin"}).json["session_id"]
    awaiting = wait_state(client, session_id, "awaiting_code")
    assert awaiting["detail"] == "需要短信验证码"
    written = client.post("/api/publish/login/code", base_url=ORIGIN, headers=headers,
                          json={"session": session_id, "code": " 483920 "})
    assert written.status_code == 200 and written.json["ok"] is True
    code_file = sau / "verify_code.txt"
    assert code_file.read_text(encoding="utf-8").strip() == "483920"
    assert code_file.stat().st_mode & 0o077 == 0
    assert client.post("/api/publish/login/code", base_url=ORIGIN, headers=headers,
                       json={"session": session_id, "code": "bad code!"}).status_code == 400
    assert client.get("/api/publish/login/status?session=missing", base_url=ORIGIN).status_code == 404


def test_web_login_actions_and_cancel_release_the_gate(tmp_path):
    """网页刷新二维码/点画面走指令文件；关弹窗取消会话要立刻放锁。"""
    import time
    local, sau, _ = login_app(tmp_path, 'echo \'{"event":"qrcode"}\'\nsleep 30\n')
    client, headers = browser(local)
    session_id = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                             json={"platform": "douyin"}).json["session_id"]
    time.sleep(0.15)  # 让假桥脚本先跑起来；指令通道不依赖二维码事件

    assert client.post("/api/publish/login/action", base_url=ORIGIN, headers=headers,
                       json={"session": session_id, "type": "refresh"}).status_code == 200
    assert json.loads((sau / "login_action.json").read_text(encoding="utf-8")) == {"type": "refresh"}

    assert client.post("/api/publish/login/action", base_url=ORIGIN, headers=headers,
                       json={"session": session_id, "type": "click", "x": 12.5, "y": 34}).status_code == 200
    assert json.loads((sau / "login_action.json").read_text(encoding="utf-8")) == \
        {"type": "click", "x": 12.5, "y": 34.0}

    # 越界坐标与未知动作必须被拦在服务端，不能把网页输入直接喂给鼠标事件。
    assert client.post("/api/publish/login/action", base_url=ORIGIN, headers=headers,
                       json={"session": session_id, "type": "click", "x": 9999, "y": 0}).status_code == 400
    assert client.post("/api/publish/login/action", base_url=ORIGIN, headers=headers,
                       json={"session": session_id, "type": "exec"}).status_code == 400

    cancelled = client.post("/api/publish/login/cancel", base_url=ORIGIN, headers=headers,
                            json={"session": session_id})
    assert cancelled.status_code == 200 and cancelled.json["state"] == "cancelled"
    wait_state(client, session_id, "cancelled")
    again = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                        json={"platform": "douyin"})
    assert again.status_code == 202


def test_web_login_serves_live_page_frame(tmp_path):
    """活页面截图走独立接口；轮询 JSON 只带版本号，不塞图片。"""
    import time
    script = ('echo \'{"event":"qrcode"}\'\n'
              'echo \'{"event":"page_view","image_data_url":"data:image/jpeg;base64,/9j/4AAQ"}\'\n'
              'sleep 30\n')
    local, _, _ = login_app(tmp_path, script)
    client, headers = browser(local)
    session_id = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                             json={"platform": "douyin"}).json["session_id"]
    state = {"view_version": 0}
    for _ in range(40):
        state = client.get(f"/api/publish/login/status?session={session_id}",
                           base_url=ORIGIN).json
        if state["view_version"]:
            break
        time.sleep(0.05)
    assert state["view_version"] == 1 and "page_view" not in state

    view = client.get(f"/api/publish/login/view?session={session_id}", base_url=ORIGIN)
    assert view.status_code == 200 and view.mimetype == "image/jpeg"
    assert view.data == b"\xff\xd8\xff\xe0\x00\x10"
    assert client.get("/api/publish/login/view?session=missing", base_url=ORIGIN).status_code == 404


def test_web_login_timeout_keeps_bridge_log_tail(tmp_path):
    """watchdog 硬杀时也要把 SAU 日志带回来，不能只丢一句空泛的「超时」。"""
    local, _, _ = login_app(tmp_path, 'echo "SAU: waiting for scan"\nsleep 5\n',
                            publish_options={"login_timeout_seconds": 0.4})
    client, headers = browser(local)
    session_id = client.post("/api/publish/login", base_url=ORIGIN, headers=headers,
                             json={"platform": "douyin"}).json["session_id"]
    timed_out = wait_state(client, session_id, "timeout", attempts=40)
    assert "SAU: waiting for scan" in timed_out["detail"]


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
    assert b'id="add-account"' in page and b'id="account-dialog"' in page
    assert b'id="account-list"' in page and b'name="account"' in page
    source = (Path(__file__).resolve().parents[1] / "frontend/workbench.ts").read_text(encoding="utf-8")
    assert "stocktalk.account." not in source  # 不再按渠道各存一份账号
    assert "/api/accounts" in source  # 新增账号走注册表接口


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


def test_bilibili_status_points_to_web_scan_not_terminal(app):
    """B站掉线时网页要引导扫码，不能再暗示「网页不支持、去开终端」。"""
    app.extensions["probe"] = {"bilibili": {"ok": False, "checked_at": "2026-11-30T00:00:00Z"}}
    app.extensions["probe_account"] = "default"
    data = app.test_client().get("/api/publish/status", base_url=ORIGIN).json
    item = next(p for p in data["platforms"] if p["id"] == "bilibili")
    assert item["state"] == "action_required"
    assert "网页会显示 B站二维码" in item["next_action"]
    assert "无需打开终端" in item["next_action"]


def test_browser_crash_preflight_does_not_request_relogin(app):
    class BrokenBrowser(DemoPublisher):
        def check_platforms(self, platforms):
            return {p: {'ok': False, 'runtime_error': True, 'timed_out': False,
                        'detail': 'BrowserType.launch: SIGTRAP'} for p in platforms}

    local = create_app({}, root=app.extensions['store'].root, publisher_factory=BrokenBrowser)
    client, headers = browser(local)
    preflight = client.post('/api/preflight', base_url=ORIGIN, headers=headers,
                            json={'platforms': ['kuaishou']})
    assert preflight.json['platforms']['kuaishou']['code'] == 'RUNTIME_ERROR'
    assert '需要登录' not in preflight.json['platforms']['kuaishou']['message']
    data = client.get('/api/publish/status', base_url=ORIGIN).json
    item = next(p for p in data['platforms'] if p['id'] == 'kuaishou')
    assert item['state'] == 'unknown'
    assert '运行环境' in item['next_action']
    assert 'SIGTRAP' in item['message']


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
    added = client.post("/api/accounts", base_url=ORIGIN, headers=headers, json={"name": "main"})
    assert added.status_code == 201 and added.json["name"] == "main"
    created = client.post(f"/api/tasks/{task_id}/publications", base_url=ORIGIN, headers=headers,
                          json={"platform": "bilibili", "account": "main", "reviewed": True, "ai_declaration": True})
    # 已有 cookie 目录时，未登录过的账号必须被拒绝，不能悄悄回落到 default。
    assert created.status_code == 400
    assert "cookie" in created.json["error"]["message"]


def test_account_registry_crud_and_status_options(tmp_path):
    """新增账号落库后立即可选；删除只移出列表，默认账号受保护。"""
    local = app_with_cookies(tmp_path, ["default"])
    client, headers = browser(local)
    listing = client.get("/api/accounts", base_url=ORIGIN).json
    assert listing["current"] == "default" and listing["default"] == "default"
    assert [a["name"] for a in listing["accounts"]] == ["default"]
    created = client.post("/api/accounts", base_url=ORIGIN, headers=headers, json={"name": "branch_a"})
    assert created.status_code == 201 and created.json["created"] is True
    again = client.post("/api/accounts", base_url=ORIGIN, headers=headers, json={"name": "branch_a"})
    assert again.status_code == 200 and again.json["created"] is False
    assert client.post("/api/accounts", base_url=ORIGIN, headers=headers,
                       json={"name": "bad name"}).status_code == 400
    assert client.post("/api/accounts", base_url=ORIGIN, headers=headers,
                       json={"name": "x", "extra": 1}).status_code == 400
    selected = client.get("/api/accounts?account=branch_a", base_url=ORIGIN).json
    record = next(a for a in selected["accounts"] if a["name"] == "branch_a")
    assert selected["current"] == "branch_a" and record["logged_in"] == []
    assert record["total"] == len(load_config()["publish"]["platforms"])
    assert record["default"] is False
    status = client.get("/api/publish/status?account=branch_a", base_url=ORIGIN).json
    assert {p["id"] for p in status["platforms"]} == set(PLATFORM_LABELS)
    assert "branch_a" in status["accounts"] and "default" in status["accounts"]
    assert client.delete("/api/accounts/default", base_url=ORIGIN, headers=headers).status_code == 409
    assert client.delete("/api/accounts/branch_a", base_url=ORIGIN, headers=headers).status_code == 200
    assert client.get("/api/publish/status?account=branch_a", base_url=ORIGIN).status_code == 400
    assert client.delete("/api/accounts/branch_a", base_url=ORIGIN, headers=headers).status_code == 404


def test_worker_publishes_with_account_from_publication_record(tmp_path):
    """发布记录里的账号必须真正下发到 sau，不能被任务快照的 default 覆盖。"""
    local = app_with_cookies(tmp_path, ["branch_b"])
    seen = []

    class CapturePublisher(DemoPublisher):
        def __init__(self, config):
            super().__init__(config)
            seen.append((config["publish"]["account"], dict(config["publish"]["accounts"])))

    local.extensions["worker"].publisher_factory = CapturePublisher
    client, headers = browser(local)
    task_id = submit(client, headers).json["id"]
    assert local.extensions["worker"].once()
    created = client.post(f"/api/tasks/{task_id}/publications", base_url=ORIGIN, headers=headers,
                          json={"platform": "douyin", "account": "branch_b", "reviewed": True, "ai_declaration": True})
    assert created.status_code == 202
    assert local.extensions["worker"].once()
    assert seen and seen[-1][0] == "branch_b"
    assert set(seen[-1][1].values()) == {"branch_b"}
    assert client.get(f"/api/tasks/{task_id}/publications", base_url=ORIGIN).json["publications"][0]["status"] == "succeeded"


def test_publication_only_requires_cookie_for_selected_platform(tmp_path):
    """多账号只登录了一个平台时，仍可发布到该平台；其他平台要先登录。"""
    sau = tmp_path / "sau"
    (sau / "cookies").mkdir(parents=True)
    (sau / "cookies" / "douyin_branch_c.json").write_text("{}")
    config = load_config()
    config["video_types_dir"] = str(Path(__file__).resolve().parents[1] / "examples/video_types")
    config["publish"]["sau_dir"] = str(sau)
    local = create_app(config, root=tmp_path / "platform", models=lambda: ["fixture-model"],
                       pipeline_factory=DemoPipeline, publisher_factory=DemoPublisher)
    local.config["TESTING"] = True
    client, headers = browser(local)
    assert client.post("/api/accounts", base_url=ORIGIN, headers=headers,
                       json={"name": "branch_c"}).status_code in (200, 201)  # 历史 cookie 首启已迁入
    task_id = submit(client, headers).json["id"]
    assert local.extensions["worker"].once()
    allowed = client.post(f"/api/tasks/{task_id}/publications", base_url=ORIGIN, headers=headers,
                          json={"platform": "douyin", "account": "branch_c", "reviewed": True, "ai_declaration": True})
    assert allowed.status_code == 202
    blocked = client.post(f"/api/tasks/{task_id}/publications", base_url=ORIGIN, headers=headers,
                          json={"platform": "bilibili", "account": "branch_c", "reviewed": True, "ai_declaration": True})
    assert blocked.status_code == 400 and "cookie" in blocked.json["error"]["message"]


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
