#!/usr/bin/env python3
"""把 SAU 登录过程翻译成逐行 JSON 事件，供工作台网页读取二维码/验证码状态。

由服务进程用 SAU 自身的 venv python 启动，并设置 PYTHONPATH=<sau_dir>：

    <sau_dir>/.venv/bin/python runtime/sau_login_bridge.py \
        --platform douyin --account default --circuit-dir <sau_dir> --headless

stdout 只写事件（{"event": ...}），SAU 的终端二维码与日志重定向到 stderr，
避免 ASCII 二维码混进事件流。`--circuit-dir` 是 SAU 运行时根目录：
cookies/ 与 verify_code.txt 都在这里（conf.BASE_DIR 也指向它）。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import threading
import time
from typing import Any

# 在 redirect_stdout 之前捕获，保证事件始终写到真正的 stdout。
EVENT_STREAM = sys.stdout
_EVENT_LOCK = threading.Lock()
_QR_PATHS: set[Path] = set()
_CODE_FILE: Path | None = None
_MAX_DETAIL = 600

# 这些平台的 setup/cookie_gen 支持 qrcode_callback；其余平台走 cookies 目录轮询。
CALLBACK_PLATFORMS = frozenset({
    "douyin", "kuaishou", "tencent", "xiaohongshu",
    "baijiahao", "alipay", "weibo", "hupu",
})


def emit(event: str, **payload: Any) -> None:
    line = json.dumps({"event": event, **payload}, ensure_ascii=False, default=str)
    with _EVENT_LOCK:
        EVENT_STREAM.write(line + "\n")
        EVENT_STREAM.flush()


def _detail(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return (text or fallback)[:_MAX_DETAIL]


def qrcode_callback(payload: dict) -> None:
    """SAU 各 uploader 的统一回调：payload = {image_path, image_data_url}。"""
    if not isinstance(payload, dict):
        return
    raw_path = str(payload.get("image_path") or "")
    data_url = str(payload.get("image_data_url") or "")
    if raw_path:
        path = Path(raw_path)
        _QR_PATHS.add(path)
        emit("qrcode", path=raw_path, image_data_url=data_url)
    elif data_url:
        emit("qrcode", path="", image_data_url=data_url)


def watch_cookie_qrcodes(cookies: Path, pattern: str, stop: threading.Event) -> None:
    """无 callback 的平台兜底：盯住 cookies 目录里最新的二维码 png。"""
    seen: set[Path] = set()
    while not stop.is_set():
        try:
            for path in sorted(cookies.glob(pattern)):
                if path in seen or not path.is_file():
                    continue
                seen.add(path)
                _QR_PATHS.add(path)
                emit("qrcode", path=str(path))
        except OSError:
            pass
        stop.wait(0.5)


def _read_code() -> str:
    if _CODE_FILE is None:
        return ""
    try:
        return _CODE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _clear_code() -> None:
    if _CODE_FILE is None:
        return
    try:
        _CODE_FILE.unlink()
    except OSError:
        pass


def _cleanup_qrcodes() -> None:
    """登录结束即删临时二维码；cookie json 是账号资产，绝不在这里删。"""
    try:
        from utils.login_qrcode import remove_qrcode_file
    except Exception:
        remove_qrcode_file = None
    for path in list(_QR_PATHS):
        try:
            if remove_qrcode_file is not None:
                remove_qrcode_file(path)
            elif path.exists():
                path.unlink()
        except OSError:
            pass
        _QR_PATHS.discard(path)


async def _submit_douyin_code(page: Any, code: str) -> None:
    """把网页提交的短信验证码填进抖音的安全验证组件。"""
    field = page.locator(
        'input[placeholder*="验证码"], input[type="tel"], '
        'input[placeholder*="短信"], input[placeholder*="手机号"]').first
    await field.click()
    await field.fill(code)
    verify = page.locator('div.uc-ui-verify_sms-verify_button:has-text("验证")').first
    if await verify.count() and await verify.is_visible():
        try:
            await verify.click(force=True)
        except Exception:
            await page.eval_on_selector('div.uc-ui-verify_sms-verify_button',
                                        'el => el.click()')
    else:
        await page.keyboard.press("Enter")
    _clear_code()


async def _wait_douyin_with_code(page: Any, account_file: str, qrcode_info: dict,
                                 qrcode_callback: Any = None, poll_interval: int = 3,
                                 max_checks: int = 100, context: Any = None) -> dict:
    """SAU 的抖音登录等待循环 + 网页短信验证码分支。

    SAU 原版检测到短信验证只打印「请在弹出的浏览器里手动输入」；服务端无显示环境，
    所以这里补上读取 verify_code.txt 并代填的逻辑，其余判定全部复用 SAU 的辅助函数。
    """
    from uploader.douyin_uploader import main as douyin

    qrcode_path = Path(qrcode_info.get("image_path") or "") or None
    original_url = page.url
    saw_2fa = False
    for _ in range(max_checks):
        if context is not None:
            try:
                cookies = await context.cookies()
                if any(c.get("name") == "sessionid" and c.get("value") for c in cookies):
                    return douyin._build_login_result(True, "success", "抖音扫码登录成功",
                                                      account_file, qrcode_info, page.url)
            except Exception:
                pass
        if await douyin._is_douyin_login_completed(page):
            return douyin._build_login_result(True, "success", "抖音扫码登录成功",
                                              account_file, qrcode_info, page.url)
        if page.url != original_url:
            sms_input = page.locator(
                'input[placeholder*="验证码"], input[type="tel"], '
                'input[placeholder*="短信"], input[placeholder*="手机号"]')
            if await sms_input.count() > 0:
                try:
                    visible = await sms_input.first.is_visible()
                except Exception:
                    visible = False
                if visible:
                    if not saw_2fa:
                        emit("awaiting_code", detail="抖音要求短信二次验证，请输入收到的验证码")
                        saw_2fa = True
                    code = _read_code()
                    if code:
                        try:
                            await _submit_douyin_code(page, code)
                        except Exception as exc:
                            emit("failed", detail=f"提交短信验证码失败：{exc}")
        try:
            expired = page.get_by_text("二维码失效", exact=True).locator("..").first
            if await expired.count() and await expired.is_visible():
                await expired.click()
                await asyncio.sleep(1)
                qrcode_info = await douyin._save_douyin_qrcode(
                    page, account_file, qrcode_path, qrcode_callback=qrcode_callback)
                qrcode_path = Path(qrcode_info.get("image_path") or "") or None
        except Exception:
            pass
        await asyncio.sleep(poll_interval)
    waited = max_checks * poll_interval
    return douyin._build_login_result(
        False, "timeout",
        f"等待扫码登录超时（{waited // 60} 分钟）。若手机已确认仍超时，可能是风控验证，请重试。",
        account_file, qrcode_info, page.url)


# ── B站：biliup 只认真实 TTY，且登录前还要在 TUI 菜单里选「扫码登录」 ──────
# 实测（2026-11-30，macOS biliup）：`biliup -u <cookie> login` 先打印
#   ? 选择一种登录方式 › 账号密码 / ❯ 短信登录 / 扫码登录 / 浏览器登录 / ...
# 默认停在「短信登录」，必须主动发一次下箭头 + 回车才会走扫码分支，然后才把
# 二维码写到当前工作目录的 ./qrcode.png（不是 cookies/ 下那套命名）。
BILIBILI_QR_NAME = "qrcode.png"
BILIBILI_MENU_TIMEOUT = 60.0
BILIBILI_POLL_INTERVAL = 0.4
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _biliup_binary() -> Path:
    """biliup 不在 sau_dir 里，路径交给 SAU 运行时模块解析；测试可覆盖本函数。"""
    from uploader.bilibili_uploader.runtime import ensure_biliup_binary
    return Path(ensure_biliup_binary(force_check=False))


def _strip_ansi(raw: bytes) -> str:
    return _ANSI_RE.sub("", raw.decode("utf-8", errors="replace")).replace("\r", "\n")


def _readable_tail(raw: bytes, limit: int = 300) -> str:
    """PTY 里全是 ANSI 重绘和 ASCII 二维码方块；失败时只留可读文字做 detail。"""
    lines = []
    for line in _strip_ansi(raw).splitlines():
        line = line.strip()
        if not line or len(line) > 200 or set(line) <= set("█▀▄ "):
            continue
        lines.append(line)
    return " / ".join(lines[-8:])[-limit:]


def _bilibili_menu_steps(text: str) -> int:
    """算「从当前高亮项到扫码登录还差几下方向键」；解析不出来就按实测默认 1。

    PTY 输出会把每个菜单项之间塞一个空行（\\r\\n 重绘），必须先丢掉空行再数
    行号，否则「短信登录 → 扫码登录」会被算成 2 步，误选到「浏览器登录」。
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    scan = None
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if "✔" in line or "选择一种登录方式" in line:
            continue
        if "扫码登录" in line:
            scan = index
            break
    if scan is None:
        return 1
    current = None
    for index in range(len(lines) - 1, -1, -1):
        if "❯" in lines[index]:
            current = index
            break
    if current is None:
        return 1
    return max(-6, min(6, scan - current))


def _bilibili_login(account_file: Path, root: Path) -> dict:
    """在桥进程内部给 biliup 造 PTY，自动选扫码登录，把 qrcode.png 回传网页。

    服务端是用 stdin=DEVNULL / stdout=PIPE 拉起桥脚本的，所以 TTY 只能在这里
    为 biliup 子进程单独创建。子进程**不要** start_new_session：留在桥脚本进程组里，
    服务端 watchdog 的 killpg 才能把它一起带走，避免留下等扫码的孤儿进程。
    """
    try:
        import pty
    except ImportError:
        return {"success": False,
                "message": "当前系统没有 pty，无法网页登录 B站；请在服务主机终端执行 sau bilibili login --account <账号>"}
    try:
        binary = _biliup_binary()
    except Exception as exc:
        return {"success": False,
                "message": f"biliup 不可用：{exc}；请在服务主机安装后复核"}
    qr = root / BILIBILI_QR_NAME
    try:
        qr.unlink()  # 清掉上一次残留，别把旧图当成新二维码
    except OSError:
        pass
    try:
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [str(binary), "-u", str(account_file), "login"],
            stdin=slave, stdout=slave, stderr=slave,
            cwd=str(root), close_fds=True)
    except OSError as exc:
        return {"success": False, "message": f"启动 biliup 失败：{exc}"}
    os.close(slave)

    chunks: list[bytes] = []
    chunks_lock = threading.Lock()

    def reader() -> None:
        while True:
            try:
                ready, _, _ = select.select([master], [], [], 0.5)
                if not ready:
                    continue
                data = os.read(master, 65536)
                if not data:
                    return
                with chunks_lock:
                    chunks.append(data)
            except OSError:
                return  # master 关闭 / PTY EIO，正常收尾

    watcher = threading.Thread(target=reader, name="biliup-pty-reader", daemon=True)
    watcher.start()
    chose_menu = False
    qr_stamp: tuple[int, int] | None = None
    qr_seen = False
    started = time.monotonic()
    try:
        while proc.poll() is None:
            with chunks_lock:
                raw = b"".join(chunks)
            clean = _strip_ansi(raw)
            # 等菜单整块渲染完再算步数，别拿半截输出按错方向键。
            menu_ready = (all(mark in clean for mark in (
                "选择一种登录方式", "账号密码", "短信登录", "扫码登录", "浏览器登录"))
                and "❯" in clean)
            if not chose_menu and menu_ready:
                steps = _bilibili_menu_steps(clean)
                keys = (b"\x1b[B" * steps if steps >= 0 else b"\x1b[A" * (-steps)) + b"\r"
                try:
                    os.write(master, keys)
                    chose_menu = True
                except OSError:
                    pass
            # 菜单顺序若随 biliup 版本变化，确认行会暴露选错的方式；早失败比让用户干等 5 分钟好。
            if chose_menu and not qr_seen and "✔" in clean:
                confirmed = clean.rsplit("✔", 1)[-1][:120]
                if "扫码登录" not in confirmed:
                    return {"success": False,
                            "message": "biliup 自动选中了其它登录方式（菜单顺序可能已变化）；"
                                       "请在服务主机终端执行 sau bilibili login --account <账号>，手动选「扫码登录」"}
            if qr.is_file():
                try:
                    stamp = (qr.stat().st_mtime_ns, qr.stat().st_size)
                except OSError:
                    stamp = None
                if stamp and stamp != qr_stamp:
                    qr_stamp = stamp
                    qr_seen = True
                    _QR_PATHS.add(qr)
                    emit("qrcode", path=str(qr))
            if not qr_seen and time.monotonic() - started > BILIBILI_MENU_TIMEOUT:
                return {"success": False,
                        "message": "biliup 未生成二维码（登录菜单自动选择可能未生效）；"
                                   "请在服务主机终端执行 sau bilibili login --account <账号>，手动选「扫码登录」"}
            time.sleep(BILIBILI_POLL_INTERVAL)
        code = proc.wait(timeout=5)
    except Exception as exc:
        return {"success": False,
                "message": f"B站登录进程异常：{type(exc).__name__}: {exc}"}
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            os.close(master)
        except OSError:
            pass
        watcher.join(timeout=1)
    with chunks_lock:
        raw = b"".join(chunks)
    tail = _readable_tail(raw)
    ok = code == 0
    cookie_note = "已写入 cookie" if account_file.is_file() else "未发现 cookie 文件"
    detail = f"B站扫码登录{'成功' if ok else '未成功'}（biliup code={code}，{cookie_note}）"
    if tail and not ok:
        detail += f"；{tail}"
    return {"success": ok, "message": detail}


async def _login(platform: str, account: str, circuit_dir: str, headless: bool) -> int:
    root = Path(circuit_dir).expanduser().resolve()
    cookies = root / "cookies"
    cookies.mkdir(parents=True, exist_ok=True)
    global _CODE_FILE
    _CODE_FILE = root / "verify_code.txt"
    account_file = cookies / f"{platform}_{account}.json"

    stop = threading.Event()
    watcher = None
    # B站的二维码落在 root/qrcode.png，不走 cookies/ 下那套 *_login_qrcode_*.png。
    if platform not in CALLBACK_PLATFORMS and platform != "bilibili":
        watcher = threading.Thread(
            target=watch_cookie_qrcodes,
            args=(cookies, f"{platform}_{account}_*login_qrcode_*.png", stop),
            daemon=True, name="sau-qrcode-watcher")
        watcher.start()

    try:
        if platform == "bilibili":
            result = await asyncio.to_thread(_bilibili_login, account_file, root)
        elif platform == "douyin":
            from uploader.douyin_uploader import main as douyin
            douyin._wait_for_douyin_login = _wait_douyin_with_code
            result = await douyin.douyin_cookie_gen(
                str(account_file), qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "kuaishou":
            from uploader.ks_uploader import main as kuaishou
            result = await kuaishou.ks_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "tencent":
            from uploader.tencent_uploader import main as tencent
            result = await tencent.tencent_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "xiaohongshu":
            from uploader.xiaohongshu_uploader import main as xhs
            result = await xhs.xiaohongshu_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "baijiahao":
            from uploader.baijiahao_uploader import main as baijiahao
            result = await baijiahao.baijiahao_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "alipay":
            from uploader.alipay_uploader import main as alipay
            result = await alipay.alipay_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "weibo":
            from uploader.weibo_uploader import main as weibo
            result = await weibo.weibo_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        elif platform == "hupu":
            from uploader.hupu_uploader import main as hupu
            result = await hupu.hupu_setup(
                str(account_file), handle=True, return_detail=True,
                qrcode_callback=qrcode_callback, headless=headless)
        else:
            emit("failed", detail=f"暂不支持网页扫码登录的平台：{platform}")
            return 1

        status = str(result.get("status") or "") if isinstance(result, dict) else ""
        ok = bool(result.get("success") or status in {"success", "cookie_valid"}) \
            if isinstance(result, dict) else bool(result)
        detail = _detail(result.get("message") if isinstance(result, dict) else "",
                         "登录成功" if ok else "登录未成功")
        event = "success" if ok else ("timeout" if status == "timeout" else "failed")
        emit(event, detail=detail)
        return 0 if ok else 1
    except Exception as exc:
        emit("failed", detail=_detail(f"{type(exc).__name__}: {exc}", "登录进程异常"))
        return 1
    finally:
        stop.set()
        if watcher is not None:
            watcher.join(timeout=1)
        _cleanup_qrcodes()


def main() -> None:
    parser = argparse.ArgumentParser(description="SAU login event bridge for the workbench")
    parser.add_argument("--platform", required=True)
    parser.add_argument("--account", default="default")
    parser.add_argument("--circuit-dir", required=True,
                        help="SAU runtime root containing cookies/ and verify_code.txt")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--headless", dest="headless", action="store_true")
    mode.add_argument("--headed", dest="headless", action="store_false")
    parser.set_defaults(headless=True)
    args = parser.parse_args()
    with contextlib.redirect_stdout(sys.stderr):
        code = asyncio.run(_login(args.platform, args.account, args.circuit_dir, args.headless))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
