"""桥脚本的事件契约：stdout 只出 JSON 行，二维码是 png 路径/data URL。"""
from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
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
