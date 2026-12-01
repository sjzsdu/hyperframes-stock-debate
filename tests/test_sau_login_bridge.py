"""桥脚本的事件契约：stdout 只出 JSON 行，二维码是 png 路径/data URL。"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
from pathlib import Path
import sys
import textwrap
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / 'runtime' / 'sau_login_bridge.py'
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 48


def load_bridge():
    spec = importlib.util.spec_from_file_location('sau_login_bridge_fixture', BRIDGE)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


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
