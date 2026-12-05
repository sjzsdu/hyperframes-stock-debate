"""Background SAU login sessions for the workbench.

The HTTP request must not block for the whole QR scan (old behaviour: up to
300s in ``subprocess.run``).  A session is created immediately, then a reader
thread consumes the bridge's JSON-lines event stream and exposes the latest
state for polling.  Only one login may run at a time; the HTTP layer owns the
gate lock and passes its ``release`` here so it is held exactly as long as the
bridge process.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import base64
import codecs
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import subprocess
import threading
import time
import math
from typing import Any, Callable

from stocktalk.modules.browser_runtime import browser_process_env

TERMINAL_STATES = frozenset({"success", "failed", "timeout", "cancelled"})
ACTIVE_STATES = frozenset({"pending", "qrcode", "awaiting_code"})
CODE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ACTION_TYPES = frozenset({"refresh", "click"})
DEFAULT_TIMEOUT = 300.0
MAX_QR_BYTES = 2 * 1024 * 1024


@dataclass
class LoginSession:
    session_id: str
    platform: str
    account: str
    owner: str
    state: str = "pending"
    detail: str = "登录已启动，正在等待二维码…"
    qrcode: str = ""
    code_path: Path | None = None
    action_path: Path | None = None
    process: subprocess.Popen | None = None
    started: float = field(default_factory=time.monotonic)
    log_tail: str = ""
    # 活页面画面走独立图片接口，不塞进轮询 JSON；版本号变化才让前端换 src。
    page_view: str = ""
    view_version: int = 0
    released: threading.Event = field(default_factory=threading.Event, repr=False)

    def public(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "qrcode": self.qrcode,
            "detail": self.detail,
            "platform": self.platform,
            "account": self.account,
            "view_version": self.view_version,
        }


class LoginFlow:
    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT,
                 qrcode_timeout: float = 60.0, browser_dir: Path | None = None,
                 on_success: Callable[[str, str], None] | None = None,
                 max_sessions: int = 48,
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen):
        self.timeout = float(timeout)
        self.qrcode_timeout = float(qrcode_timeout)
        if not math.isfinite(self.qrcode_timeout) or self.qrcode_timeout <= 0:
            raise ValueError('login_qrcode_timeout_seconds must be finite and positive')
        self.browser_dir = browser_dir
        self.on_success = on_success
        self.max_sessions = max(4, int(max_sessions))
        self._popen = popen
        self._sessions: dict[str, LoginSession] = {}
        self._lock = threading.RLock()

    def start(self, *, platform: str, account: str, owner: str, command: list[str],
              cwd: Path, code_path: Path, release: Callable[[], None],
              session_id: str | None = None, action_path: Path | None = None) -> LoginSession:
        """Spawn the bridge and return immediately.  ``release`` is the gate lock."""
        session = LoginSession(
            session_id=session_id or secrets.token_urlsafe(18),
            platform=platform, account=account, owner=owner,
            code_path=code_path, action_path=action_path)
        with self._lock:
            self._sessions[session.session_id] = session
            self._prune()
        try:
            env = browser_process_env(self.browser_dir)
            env["PYTHONPATH"] = str(cwd)
            session.process = self._popen(
                command, cwd=str(cwd), env=env,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                errors="replace", bufsize=1, start_new_session=True)
        except Exception:
            # 会话留在 failed 状态供诊断；gate 的 release 由调用方统一负责。
            self._finish(session, "failed", "登录进程启动失败，请检查外置 SAU 运行时")
            raise
        thread = threading.Thread(
            target=self._observe, args=(session, release),
            name=f"sau-login-{session.session_id[:8]}", daemon=True)
        thread.start()
        return session

    def status(self, session_id: str, owner: str) -> dict[str, Any]:
        session = self._find(session_id, owner)
        return session.public()

    def close(self) -> None:
        """服务退出时别把无头浏览器/桥脚本留在后台。"""
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            if session.process is not None and session.process.poll() is None:
                self._kill(session.process)

    def submit_code(self, session_id: str, owner: str, code: str) -> dict[str, Any]:
        session = self._find(session_id, owner)
        if not isinstance(code, str) or not CODE_PATTERN.fullmatch(code.strip()):
            raise ValueError("验证码只能是 1–32 位字母、数字、下划线或连字符")
        if session.state in TERMINAL_STATES:
            raise ValueError("本次登录已结束，请重新发起登录后再提交验证码")
        assert session.code_path is not None
        path = session.code_path
        path.parent.mkdir(parents=True, exist_ok=True)
        # 验证码是临时凭据：仅当前用户可读写，且提交后由 SAU 自己消费/删除。
        path.write_text(code.strip() + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return {"ok": True, "state": session.state}

    def submit_action(self, session_id: str, owner: str, action: dict[str, Any]) -> dict[str, Any]:
        """给桥脚本发一条页面内指令：刷新二维码，或在活页面上按坐标点击。"""
        session = self._find(session_id, owner)
        if session.state in TERMINAL_STATES:
            raise ValueError("本次登录已结束，请重新发起登录后再操作")
        if not isinstance(action, dict) or action.get("type") not in ACTION_TYPES:
            raise ValueError("不支持的登录操作")
        payload: dict[str, Any] = {"type": action["type"]}
        if action["type"] == "click":
            try:
                x, y = float(action["x"]), float(action["y"])
            except (KeyError, TypeError, ValueError):
                raise ValueError("点击坐标不合法") from None
            if not (0 <= x <= 4000 and 0 <= y <= 4000):
                raise ValueError("点击坐标超出页面范围")
            payload.update(x=x, y=y)
        if session.action_path is None:
            raise ValueError("登录会话未配置页面指令通道")
        path = session.action_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)  # 原子替换，桥脚本不会读到半截 JSON
        return {"ok": True, "state": session.state}

    def cancel(self, session_id: str, owner: str) -> dict[str, Any]:
        """用户关掉登录弹窗就立刻收工，别让互斥锁和浏览器再空转 5 分钟。"""
        session = self._find(session_id, owner)
        if session.state in TERMINAL_STATES:
            session.released.wait(timeout=1)
            return {"ok": True, "state": session.state}
        if session.process is not None and session.process.poll() is None:
            self._kill(session.process)
        self._finish(session, "cancelled", "已取消登录，可以立即重新发起")
        session.released.wait(timeout=1)
        return {"ok": True, "state": "cancelled"}

    def view(self, session_id: str, owner: str) -> tuple[bytes, str] | None:
        """活页面 JPEG；没有画面时返回 None（前端据 view_version 判断要不要请求）。"""
        session = self._find(session_id, owner)
        url = session.page_view
        if not url.startswith("data:image/jpeg;base64,"):
            return None
        try:
            return base64.b64decode(url.split(",", 1)[1], validate=True), "image/jpeg"
        except (ValueError, TypeError):
            return None

    def _find(self, session_id: str, owner: str) -> LoginSession:
        with self._lock:
            session = self._sessions.get(session_id or "")
        if session is None or not owner or not secrets.compare_digest(session.owner, owner):
            # 未知会话/别人的会话一律 404：二维码与验证码入口不能靠猜 session id 命中。
            raise LookupError("登录会话不存在")
        return session

    def _prune(self) -> None:
        finished = [s for s in self._sessions.values() if s.state in TERMINAL_STATES]
        if len(self._sessions) <= self.max_sessions:
            return
        for session in sorted(finished, key=lambda s: s.started)[:len(self._sessions) - self.max_sessions]:
            self._sessions.pop(session.session_id, None)

    def _finish(self, session: LoginSession, state: str, detail: str) -> None:
        with self._lock:
            if session.state in TERMINAL_STATES:
                return
            session.state = state
            session.detail = detail[:800]
        if state == "success" and self.on_success is not None:
            try:
                self.on_success(session.platform, session.account)
            except Exception:
                pass  # 通知/清缓存是旁路，不能把登录成功翻成失败。

    def _apply(self, session: LoginSession, event: dict[str, Any]) -> None:
        name = event.get("event")
        if not isinstance(name, str):
            return
        if name == "qrcode":
            url = event.get("image_data_url")
            if not url:
                path = Path(str(event.get("path") or ""))
                url = self._png_data_url(path)
            if url:
                session.qrcode = url
                if session.state in ACTIVE_STATES:
                    session.detail = "已生成二维码，请用对应 App 扫码，并在手机上点「确认登录」（约 5 分钟内有效）"
                if session.state == "pending":
                    session.state = "qrcode"
        elif name == "awaiting_code":
            if session.state in ACTIVE_STATES:
                session.state = "awaiting_code"
                session.detail = str(event.get("detail") or "需要短信验证码，请在下方输入")
        elif name == "page_view":
            url = event.get("image_data_url")
            if isinstance(url, str) and url.startswith("data:image/") and len(url) <= MAX_QR_BYTES:
                session.page_view = url
                session.view_version += 1
        elif name == "status":
            # 二维码刷新 / 页面点击的回执：只更新文案，不改会话状态。
            if session.state in ACTIVE_STATES:
                session.detail = str(event.get("detail") or session.detail)[:800]
        elif name == "success":
            self._finish(session, "success",
                         str(event.get("detail") or "登录成功，正在复核状态…"))
        elif name in ("failed", "timeout"):
            self._finish(session, name if name == "timeout" else "failed",
                         str(event.get("detail") or "登录未成功，请重试"))

    @staticmethod
    def _png_data_url(path: Path) -> str:
        if not path.name.lower().endswith(".png") or not path.is_file():
            return ""
        try:
            if path.stat().st_size > MAX_QR_BYTES:
                return ""
            data = path.read_bytes()
        except OSError:
            return ""
        return "data:image/png;base64," + base64.b64encode(data).decode("ascii")

    def _observe(self, session: LoginSession, release: Callable[[], None]) -> None:
        process = session.process
        assert process is not None and process.stdout is not None
        deadline = time.monotonic() + self.timeout
        selector = selectors.DefaultSelector()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""

        def consume(raw: str) -> None:
            line = raw.strip()
            if not line:
                return
            if line.startswith("{"):
                try:
                    event = json.loads(line)
                except (ValueError, TypeError):
                    return
                if isinstance(event, dict):
                    self._apply(session, event)
            else:
                session.log_tail = (session.log_tail + line)[-300:]

        try:
            # A descendant may keep the pipe open after its parent was killed.
            # Never let a blocking readline hold the global login gate forever.
            fd = process.stdout.fileno()
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ)
            while True:
                if session.state in TERMINAL_STATES:
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        self._kill(process)
                    break
                now = time.monotonic()
                preparing_expired = (session.state == "pending" and not session.qrcode
                                     and now - session.started >= self.qrcode_timeout)
                if now >= deadline or preparing_expired:
                    self._kill(process)
                    if preparing_expired:
                        detail = (f"二维码准备超时（{self.qrcode_timeout:g}s，尚未获取二维码）；"
                                  f"最后阶段：{session.detail}。请检查平台页面与服务端网络。")
                    else:
                        tail = f"；服务端日志：{session.log_tail}" if session.log_tail else ""
                        detail = f"登录超时（{self.timeout:g}s 未完成），请复核平台页面后重试" + tail
                    self._finish(session, "timeout", detail)
                    break
                ready = selector.select(timeout=0.1)
                if not ready:
                    if process.poll() is not None:
                        break
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    consume(pending + decoder.decode(b"", final=True))
                    break
                pending += decoder.decode(chunk)
                lines = pending.split("\n")
                pending = lines.pop()
                for line in lines:
                    consume(line)
        except (OSError, ValueError):
            pass
        finally:
            selector.close()
            process.stdout.close()
            if process.poll() is None:
                self._kill(process)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._kill(process)
            code = process.poll()
            if session.state in ACTIVE_STATES:
                detail = session.log_tail or (f"登录进程退出（code={code}）" if code else "")
                self._finish(session, "failed", detail or "登录未成功，请重试")
            try:
                release()
            finally:
                session.released.set()

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except OSError:
                pass
