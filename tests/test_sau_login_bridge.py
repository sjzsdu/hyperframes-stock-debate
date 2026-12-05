"""桥脚本的事件契约：stdout 只出 JSON 行，二维码是 png 路径/data URL。"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import textwrap
import threading
import time
import types

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / 'runtime' / 'sau_login_bridge.py'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 48


def load_bridge():
    spec = importlib.util.spec_from_file_location('sau_login_bridge_fixture', BRIDGE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_launch_error_keeps_stderr_instead_of_chromium_flags():
    module = load_bridge()
    error = ('TargetClosedError: BrowserType.launch: browser closed\nBrowser logs:\n'
             '<launching> /opt/sau/chrome ' + '--long-browser-flag ' * 100 + '\n'
             '[pid=311][err] chrome_crashpad_handler: --database is required\n'
             '[pid=311] <process did exit: exitCode=null, signal=SIGTRAP>\n'
             'Call log:\n' + '  - cleanup temporary directory\n' * 30)
    detail = module._detail(error, '登录进程异常')
    assert '--database is required' in detail
    assert 'SIGTRAP' in detail
    assert '--long-browser-flag' not in detail
    assert len(detail) <= 600


def test_qrcode_callback_emits_single_json_line():
    module = load_bridge()
    stream = io.StringIO()
    module.EVENT_STREAM = stream
    png = Path('/tmp/fake-qrcode.png')
    module._QR_PATHS.clear()
    module.qrcode_callback({'image_path': str(png), 'image_data_url': 'data:image/png;base64,AAAA'})
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert rows == [{'event': 'qrcode', 'path': str(png),
                     'image_data_url': 'data:image/png;base64,AAAA'}]


def test_cookie_dir_fallback_and_cleanup(tmp_path):
    module = load_bridge()
    stream = io.StringIO()
    module.EVENT_STREAM = stream
    module._QR_PATHS.clear()
    cookies = tmp_path / 'cookies'
    cookies.mkdir()
    qr = cookies / 'douyin_main_ks_login_qrcode_20260101_000000.png'
    qr.write_bytes(PNG)
    stop = threading.Event()
    watcher = threading.Thread(target=module.watch_cookie_qrcodes,
                               args=(cookies, 'douyin_main_*login_qrcode_*.png', stop),
                               daemon=True)
    watcher.start()
    try:
        deadline = time.monotonic() + 2
        while not stream.getvalue() and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        stop.set()
        watcher.join(timeout=2)
    rows = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert rows and rows[0]['event'] == 'qrcode' and rows[0]['path'] == str(qr)
    module._cleanup_qrcodes()
    assert not qr.exists() and not module._QR_PATHS


def _fake_biliup(tmp_path: Path, body: str) -> Path:
    """假 biliup：shebang 指向当前解释器，避免测试依赖 PATH 里的 python3。"""
    script = tmp_path / 'fake-biliup'
    script.write_text(f'#!{sys.executable}\n' + textwrap.dedent(body), encoding='utf-8')
    script.chmod(0o755)
    return script


def _events(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_bilibili_menu_steps_ignores_pty_blank_redraw_lines():
    """PTY 里每个菜单项之间夹一个空行；数错一步就会误选「浏览器登录」。"""
    module = load_bridge()
    menu = ('? 选择一种登录方式 ›\n\n  账号密码\n\n❯ 短信登录\n\n  扫码登录\n\n'
            '  浏览器登录\n\n  网页Cookie登录1\n\n  网页Cookie登录2\n')
    assert module._bilibili_menu_steps(menu) == 1


def test_bilibili_login_emits_qrcode_and_success(tmp_path):
    """B站不再直接拒绝：PTY 选扫码登录 → 回传 qrcode.png → 退出码决定 success。"""
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    module._QR_PATHS.clear()
    module._biliup_binary = lambda: _fake_biliup(tmp_path, f'''
        import os, pathlib, select, sys, time
        args = sys.argv[1:]
        cookie = args[args.index("-u") + 1]
        print("? 选择一种登录方式 ›", flush=True)
        print("  账号密码", flush=True)
        print("❯ 短信登录", flush=True)
        print("  扫码登录", flush=True)
        print("  浏览器登录", flush=True)
        print("  网页Cookie登录1", flush=True)
        print("  网页Cookie登录2", flush=True)
        time.sleep(0.3)
        select.select([0], [], [], 5)          # 等桥脚本发来方向键 + 回车
        try: os.read(0, 64)
        except OSError: pass
        print("✔ 选择一种登录方式 · 扫码登录", flush=True)
        pathlib.Path("qrcode.png").write_bytes({PNG!r})
        pathlib.Path(cookie).write_text("{{}}", encoding="utf-8")
        time.sleep(1.2)   # 留给桥脚本 0.4s 轮询窗口，别在回传前就退出
        sys.exit(0)
    ''')
    code = asyncio.run(module._login('bilibili', 'main', str(tmp_path), True))
    rows = _events(module.EVENT_STREAM)
    assert code == 0
    assert any(r['event'] == 'qrcode' and r['path'].endswith('qrcode.png') for r in rows)
    assert rows[-1]['event'] == 'success'
    assert all('网页暂不支持' not in str(r) for r in rows)
    assert (tmp_path / 'cookies' / 'bilibili_main.json').is_file()
    assert not (tmp_path / 'qrcode.png').exists()   # 临时二维码随会话清理


def test_bilibili_login_failure_reports_actionable_detail(tmp_path):
    """biliup 自己失败时，网页要看到可读原因，而不是「网页暂不支持」。"""
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    module._QR_PATHS.clear()
    module._biliup_binary = lambda: _fake_biliup(tmp_path, '''
        import sys
        print("not a terminal", flush=True)
        sys.exit(1)
    ''')
    code = asyncio.run(module._login('bilibili', 'main', str(tmp_path), True))
    rows = _events(module.EVENT_STREAM)
    assert code == 1 and rows[-1]['event'] == 'failed'
    assert '网页暂不支持' not in rows[-1]['detail']
    assert 'biliup code=1' in rows[-1]['detail']


def test_bilibili_handles_cursor_query_and_reduced_menu(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    module._QR_PATHS.clear()
    module.BILIBILI_MENU_TIMEOUT = 2.0
    module._biliup_binary = lambda: _fake_biliup(tmp_path, f'''
        import os, pathlib, select, sys, termios, tty, time
        tty.setraw(0)
        os.write(1, b"\\x1b[6n")
        if not select.select([0], [], [], 1)[0]: sys.exit(2)
        if b"R" not in os.read(0, 64): sys.exit(3)
        print("? 选择一种登录方式 ›\\n❯ 短信登录\\n  扫码登录", flush=True)
        if not select.select([0], [], [], 1)[0]: sys.exit(4)
        os.read(0, 64)
        print("✔ 选择一种登录方式 · 扫码登录", flush=True)
        pathlib.Path("qrcode.png").write_bytes({PNG!r})
        pathlib.Path(sys.argv[2]).write_text("{{}}")
        time.sleep(0.8)
    ''')
    result = module._bilibili_login(tmp_path / 'bilibili_fixture.json', tmp_path)
    assert result['success'] is True
    assert any(r['event'] == 'qrcode' for r in _events(module.EVENT_STREAM))


def _tencent_fixture(module, tmp_path, *, missing_qr=False):
    calls = []

    class Page:
        url = 'https://channels.weixin.qq.com/'
        async def goto(self, url, **kwargs):
            calls.append(('goto', kwargs))
        async def screenshot(self, **kwargs):
            return b'fixture-jpeg'

    page = Page()
    class Context:
        async def new_page(self): return page
        async def storage_state(self, path):
            Path(path).write_text('{}')
        async def close(self): calls.append(('context_closed', True))
    class Browser:
        async def new_context(self): return Context()
        async def close(self): calls.append(('browser_closed', True))
    async def launch(**kwargs): return Browser()
    @contextlib.asynccontextmanager
    async def factory():
        yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=launch))
    async def save(page, account_file, **kwargs):
        if missing_qr:
            raise RuntimeError('iframe QR image missing')
        kwargs['qrcode_callback']({'image_data_url': 'data:image/png;base64,AAAA'})
        return {'image_path': '', 'image_data_url': 'data:image/png;base64,AAAA'}
    async def wait(page, account_file, info, **kwargs):
        calls.append(('wait', kwargs))
        return {'success': True, 'status': 'success', 'message': '扫码成功'}
    async def auth(path): return True
    tencent = types.SimpleNamespace(
        async_playwright=factory, _build_launch_kwargs=lambda **kw: kw,
        TENCENT_LOGIN_URL=page.url, _save_tencent_qrcode=save,
        _wait_for_tencent_login=wait, cookie_auth=auth,
        _build_login_result=lambda ok, status, message, *a: {
            'success': ok, 'status': status, 'message': message})
    return tencent, calls


def test_tencent_emits_qr_and_live_view_before_waiting(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    tencent, calls = _tencent_fixture(module, tmp_path)
    result = asyncio.run(module._tencent_login(tencent, str(tmp_path / 'account.json'),
                                              True, 300, module.qrcode_callback))
    assert result['success']
    assert {'qrcode', 'page_view'} <= {r['event'] for r in _events(module.EVENT_STREAM)}
    assert dict(calls)['goto']['wait_until'] == 'domcontentloaded'
    assert dict(calls)['wait']['max_checks'] * 3 < 300
    assert dict(calls)['browser_closed']


def test_tencent_missing_qr_fails_instead_of_waiting_for_invisible_scan(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    tencent, calls = _tencent_fixture(module, tmp_path, missing_qr=True)
    result = asyncio.run(module._tencent_login(tencent, str(tmp_path / 'account.json'),
                                              True, 300, module.qrcode_callback))
    assert not result['success']
    assert '二维码' in result['message'] and 'iframe QR image missing' in result['message']
    assert 'wait' not in dict(calls)
    assert dict(calls)['browser_closed']


def test_tencent_scan_in_wechat_iframe_reaches_web_status(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    iframe = object()
    page = types.SimpleNamespace(url='https://channels.weixin.qq.com/login.html', frames=[iframe])
    async def scanned(target): return target is iframe
    async def completed(target): return False
    tencent = types.SimpleNamespace(_is_tencent_qrcode_scanned=scanned)
    progress = {}
    assert not asyncio.run(module._tencent_scan_feedback(
        tencent, page, None, str(tmp_path / 'account.json'), completed, progress))
    assert any('手机微信上确认' in r.get('detail', '') for r in _events(module.EVENT_STREAM))
    page.frames = []  # iframe disappears while the parent waits for its callback
    assert not asyncio.run(module._tencent_scan_feedback(
        tencent, page, None, str(tmp_path / 'account.json'), completed, progress))
    assert progress['state'] == 'scanned'


def test_tencent_detects_wechat_scan_text_with_different_markup(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    class Frame:
        def locator(self, selector): return self
        async def inner_text(self, **kwargs): return '扫描成功\n请在手机上确认登录'
    page = types.SimpleNamespace(url='https://channels.weixin.qq.com/login.html', frames=[Frame()])
    async def scanned(target): return False  # vendor selectors no longer match
    async def completed(target): return False
    assert not asyncio.run(module._tencent_scan_feedback(
        types.SimpleNamespace(_is_tencent_qrcode_scanned=scanned), page, None,
        str(tmp_path / 'account.json'), completed, {}))
    assert any('已扫描二维码' in r.get('detail', '') for r in _events(module.EVENT_STREAM))


def test_tencent_home_redirect_requires_fresh_cookie_verification(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    account = tmp_path / 'tencent_main.json'
    account.write_text('original-cookie-fixture')
    checked = []
    page = types.SimpleNamespace(url='https://channels.weixin.qq.com/platform', frames=[])
    async def scanned(target): return False
    async def completed(target): return False  # old checker misses this route
    class Context:
        async def storage_state(self, path): Path(path).write_text('new-cookie-fixture')
    async def auth(path):
        checked.append(Path(path))
        assert Path(path).read_text() == 'new-cookie-fixture'
        return True
    progress = {}
    result = asyncio.run(module._tencent_scan_feedback(
        types.SimpleNamespace(_is_tencent_qrcode_scanned=scanned, cookie_auth=auth),
        page, Context(), str(account), completed, progress))
    assert result is True and progress['verified'] is True
    assert account.read_text() == 'original-cookie-fixture'
    assert checked and all(not path.exists() for path in checked)


def test_tencent_redirect_alone_is_not_success(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    page = types.SimpleNamespace(url='https://channels.weixin.qq.com/platform', frames=[])
    async def scanned(target): return False
    async def completed(target): return False
    class Context:
        async def storage_state(self, path): Path(path).write_text('unverified-cookie')
    async def auth(path): return False
    progress = {}
    assert not asyncio.run(module._tencent_scan_feedback(
        types.SimpleNamespace(_is_tencent_qrcode_scanned=scanned, cookie_auth=auth),
        page, Context(), str(tmp_path / 'account.json'), completed, progress))
    assert not progress.get('verified')
    assert not list(tmp_path.glob('*.json'))
    assert any('尚未通过' in r.get('detail', '') for r in _events(module.EVENT_STREAM))


def test_tencent_post_scan_hook_verifies_once_and_restores_vendor_predicate(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    tencent, calls = _tencent_fixture(module, tmp_path)
    verified_paths = []
    async def completed(page): return False
    async def scanned(page): return False
    async def auth(path):
        verified_paths.append(Path(path))
        return True
    async def wait(page, account_file, info, **kwargs):
        page.url = 'https://channels.weixin.qq.com/platform'
        assert await tencent._is_tencent_login_completed(page)
        return {'success': True, 'status': 'success', 'message': '扫码成功'}
    tencent._is_tencent_login_completed = completed
    tencent._is_tencent_qrcode_scanned = scanned
    tencent.cookie_auth = auth
    tencent._wait_for_tencent_login = wait
    account = tmp_path / 'account.json'
    result = asyncio.run(module._tencent_login(tencent, str(account), True, 300, module.qrcode_callback))
    assert result['success'] and account.read_text() == '{}'
    assert len(verified_paths) == 1 and not verified_paths[0].exists()
    assert tencent._is_tencent_login_completed is completed


def test_tencent_scan_timeout_reports_mobile_confirmation_stage(tmp_path):
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    tencent, calls = _tencent_fixture(module, tmp_path)
    async def completed(page): return False
    scanned_now = [True]
    async def scanned(page): return scanned_now[0]
    async def wait(page, account_file, info, **kwargs):
        assert not await tencent._is_tencent_login_completed(page)
        # Refresh invalidates the old confirmation phase rather than telling
        # the operator to confirm a QR that has already been replaced.
        scanned_now[0] = False
        kwargs['qrcode_callback']({'image_data_url': 'data:image/png;base64,AAAA'})
        assert not await tencent._is_tencent_login_completed(page)
        assert '正在等待微信扫码' in _events(module.EVENT_STREAM)[-1]['detail']
        scanned_now[0] = True
        assert not await tencent._is_tencent_login_completed(page)
        return {'success': False, 'status': 'timeout', 'message': 'generic timeout'}
    tencent._is_tencent_login_completed = completed
    tencent._is_tencent_qrcode_scanned = scanned
    tencent._wait_for_tencent_login = wait
    account = tmp_path / 'account.json'
    result = asyncio.run(module._tencent_login(tencent, str(account), True, 300, module.qrcode_callback))
    assert not result['success'] and '最后阶段' in result['message']
    assert '手机微信上确认' in result['message']
    assert not account.exists()


def test_login_budget_finishes_before_the_watchdog():
    """桥脚本必须比服务端 300s watchdog 早收尾，否则带诊断的 timeout 发不出来。"""
    module = load_bridge()
    checks = module._login_max_checks(300)
    assert 1 <= checks < 100                       # 原实现 100×3s=300s，永远被硬杀
    assert checks * 3 + 12 + 25 <= 300             # 抓码预留 12s、守卫 25s 都要留够
    assert module._login_max_checks(0.4) == 1      # 极小预算也不能退化成 0 轮
    assert module._login_max_checks(30) >= 1


def test_action_file_is_consumed_once(tmp_path):
    module = load_bridge()
    module._ACTION_FILE = tmp_path / 'login_action.json'
    module._ACTION_FILE.write_text('{"type":"click","x":10,"y":20}', encoding='utf-8')
    assert module._read_action() == {'type': 'click', 'x': 10, 'y': 20}
    assert module._read_action() == {}            # 读过即删，不能重复点
    module._ACTION_FILE.write_text('not json', encoding='utf-8')
    assert module._read_action() == {}


def test_action_coords_reject_out_of_range_and_non_numeric():
    module = load_bridge()
    assert module._action_coords({'x': 10, 'y': 20}) == (10.0, 20.0)
    assert module._action_coords({'x': -1, 'y': 0}) is None
    assert module._action_coords({'x': 5000, 'y': 0}) is None
    assert module._action_coords({'x': 'a', 'y': 0}) is None
    assert module._action_coords({}) is None


def _install_fake_douyin(*, save, completed, build):
    """把 uploader.douyin_uploader.main 换成假模块，避免测试真的开浏览器。"""
    names = ('uploader', 'uploader.douyin_uploader', 'uploader.douyin_uploader.main')
    saved = {name: sys.modules.get(name) for name in names}
    pkg = types.ModuleType('uploader'); pkg.__path__ = []
    sub = types.ModuleType('uploader.douyin_uploader'); sub.__path__ = []
    main = types.ModuleType('uploader.douyin_uploader.main')
    main._save_douyin_qrcode = save
    main._is_douyin_login_completed = completed
    main._build_login_result = build
    sub.main = main
    pkg.douyin_uploader = sub
    sys.modules.update({'uploader': pkg, 'uploader.douyin_uploader': sub,
                        'uploader.douyin_uploader.main': main})
    return saved, names


def test_douyin_wait_drives_page_actions_and_streams_page_view(tmp_path):
    """网页发刷新/点击指令时，等待循环要真的执行，并把活页面画面回传。"""
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    module.VIEW_MIN_INTERVAL = 0.0
    module._VIEW_HASH, module._VIEW_AT = '', 0.0
    module._ACTION_FILE = tmp_path / 'login_action.json'
    module._ACTION_FILE.write_text('{"type":"refresh"}', encoding='utf-8')

    calls: list[tuple] = []

    class FakeLocator:
        @property
        def first(self):
            return self

        def locator(self, selector):
            return self

        async def count(self):
            return 0

        async def is_visible(self):
            return False

    class FakeMouse:
        async def click(self, x, y):
            calls.append(('click', round(x, 1), round(y, 1)))

    class FakePage:
        url = 'https://creator.douyin.com/'
        mouse = FakeMouse()

        def get_by_text(self, text, exact=False):
            return FakeLocator()

        def locator(self, selector):
            return FakeLocator()

        async def screenshot(self, **kwargs):
            return b'\xff\xd8\xff\xe0' + b'0' * 40     # JPEG 头，够走 base64

    async def fake_save(page, account_file, previous=None, qrcode_callback=None):
        calls.append(('refresh',))
        return {'image_path': '', 'image_data_url': ''}

    async def fake_completed(page):
        return False

    def fake_build(success, status, message, account_file, qrcode=None, current_url=''):
        return {'success': success, 'status': status, 'message': message,
                'account_file': str(account_file), 'qrcode': qrcode, 'current_url': current_url}

    saved, names = _install_fake_douyin(save=fake_save,
                                        completed=fake_completed, build=fake_build)
    try:
        result = asyncio.run(module._wait_douyin_with_code(
            FakePage(), str(tmp_path / 'c.json'), {'image_path': ''},
            poll_interval=1, max_checks=2))
    finally:
        for name in names:
            if saved[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved[name]

    rows = _events(module.EVENT_STREAM)
    assert ('refresh',) in calls
    assert any(r['event'] == 'status' and '刷新' in r['detail'] for r in rows)
    views = [r for r in rows if r['event'] == 'page_view']
    assert views and views[0]['image_data_url'].startswith('data:image/jpeg;base64,')
    # timeout 由 _login 统一 emit；这里直接调等待循环，所以看返回值里的诊断。
    assert result['status'] == 'timeout' and '刷新二维码 1 次' in result['message']
    assert '最后页面' in result['message']


def _install_fake_kuaishou(*, page, start_timeout=True):
    """把 uploader.ks_uploader.main 换成假模块，避免测试真的开浏览器。"""
    names = ('uploader', 'uploader.ks_uploader', 'uploader.ks_uploader.main')
    saved = {name: sys.modules.get(name) for name in names}
    pkg = types.ModuleType('uploader'); pkg.__path__ = []
    sub = types.ModuleType('uploader.ks_uploader'); sub.__path__ = []
    main = types.ModuleType('uploader.ks_uploader.main')
    seen: dict[str, object] = {}

    async def cookie_auth(account_file):
        return False

    async def save_qrcode(page_, account_file, previous=None, qrcode_callback=None):
        seen['qrcode_page'] = page_
        return {'image_path': '', 'image_data_url': 'data:image/png;base64,AAAA'}

    def build(success, status, message, account_file, qrcode=None, current_url=''):
        return {'success': success, 'status': status, 'message': message,
                'account_file': str(account_file), 'qrcode': qrcode,
                'current_url': current_url}

    async def get_ks_cookie(account_file, qrcode_callback=None, headless=True,
                            poll_interval=3, max_checks=100, cdp_url=None):
        seen['max_checks'] = max_checks
        await main._save_ks_qrcode(page, account_file, None, qrcode_callback)
        await asyncio.sleep(0.6)          # 留时间给观察者推第一帧
        if not start_timeout:
            return build(True, 'success', '快手扫码登录成功', account_file)
        return build(False, 'timeout', '等待快手扫码登录超时', account_file)

    main.cookie_auth = cookie_auth
    main._save_ks_qrcode = save_qrcode
    main._build_login_result = build
    main.get_ks_cookie = get_ks_cookie
    sub.main = main
    pkg.ks_uploader = sub
    sys.modules.update({'uploader': pkg, 'uploader.ks_uploader': sub,
                        'uploader.ks_uploader.main': main})
    return saved, names, seen


def test_kuaishou_login_passes_budget_and_streams_page_view(tmp_path):
    """快手必须带上 watchdog 预算（原 100×3s 会被硬杀），并回传活页面。"""
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    module.VIEW_MIN_INTERVAL = 0.0
    module._VIEW_HASH, module._VIEW_AT = '', 0.0
    module._ACTION_FILE = None

    class FakePage:
        url = 'https://passport.kuaishou.com/pc/account/login/'

        def locator(self, selector):
            class Loc:
                first = property(lambda self: self)

                async def count(self):
                    return 0

                async def inner_text(self):
                    return '扫描成功\n请在手机上确认登录'
            return Loc()

        async def screenshot(self, **kwargs):
            return b'\xff\xd8\xff\xe0' + b'0' * 40

    saved, names, seen = _install_fake_kuaishou(page=FakePage())
    try:
        result = asyncio.run(module._kuaishou_login(
            sys.modules['uploader.ks_uploader.main'], str(tmp_path / 'c.json'),
            True, 300.0, None))
    finally:
        for name in names:
            if saved[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved[name]

    rows = _events(module.EVENT_STREAM)
    assert seen['max_checks'] == module._login_max_checks(300)
    assert seen['max_checks'] < 100
    views = [r for r in rows if r['event'] == 'page_view']
    assert views and views[0]['image_data_url'].startswith('data:image/jpeg;base64,')
    # 超时文案要把「最后页面 + 页面提示」带出来，否则用户只看到泛化的「登录超时」。
    assert result['status'] == 'timeout'
    assert '最后页面' in result['message']
    assert '请在手机上确认登录' in result['message']


def test_kuaishou_login_keeps_valid_cookie_without_opening_browser(tmp_path):
    """已有有效 cookie 时沿用 ks_setup 语义：直接返回有效，不重启扫码。"""
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    account = tmp_path / 'c.json'
    account.write_text('{}', encoding='utf-8')
    saved, names, seen = _install_fake_kuaishou(page=None)
    fake = sys.modules['uploader.ks_uploader.main']
    fake.cookie_auth = lambda _: asyncio.sleep(0, result=True)
    try:
        result = asyncio.run(module._kuaishou_login(fake, str(account), True, 300.0, None))
    finally:
        for name in names:
            if saved[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved[name]
    assert result['success'] is True and result['status'] == 'cookie_valid'
    assert 'max_checks' not in seen


def test_bilibili_menu_timeout_gives_local_command(tmp_path):
    """菜单没选出二维码时早失败，并给出带 --account 的本机兜底命令。"""
    module = load_bridge()
    module.EVENT_STREAM = io.StringIO()
    module._QR_PATHS.clear()
    module.BILIBILI_MENU_TIMEOUT = 1.0
    module._biliup_binary = lambda: _fake_biliup(tmp_path, '''
        import select, time
        print("? 选择一种登录方式 ›", flush=True)
        print("❯ 短信登录", flush=True)
        print("  扫码登录", flush=True)
        time.sleep(10)
    ''')
    code = asyncio.run(module._login('bilibili', 'main', str(tmp_path), True))
    rows = _events(module.EVENT_STREAM)
    assert code == 1 and rows[-1]['event'] == 'failed'
    assert 'sau bilibili login --account' in rows[-1]['detail']
    assert '扫码登录' in rows[-1]['detail']
