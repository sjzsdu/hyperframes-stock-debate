"""Login gate release must not depend on stdout EOF from every descendant."""
import os
import threading

from stocktalk.platform.login_flow import LoginFlow


def test_preparation_timeout_releases_gate_even_if_stdout_writer_remains_open(tmp_path):
    reader, writer = os.pipe()
    class Process:
        returncode = None
        stdout = os.fdopen(reader, 'r')
        def poll(self): return self.returncode
        def wait(self, timeout=None): return self.returncode
    process = Process()
    released = threading.Event()
    flow = LoginFlow(timeout=5, qrcode_timeout=0.1, browser_dir=tmp_path / 'browser',
                     popen=lambda *args, **kw: process)
    flow._kill = lambda p: setattr(p, 'returncode', -9)
    try:
        session = flow.start(platform='bilibili', account='fixture', owner='fixture',
                             command=['fixture'], cwd=tmp_path, code_path=tmp_path / 'code',
                             release=released.set)
        assert released.wait(1), 'Login gate still depends on a pipe held by a descendant'
        assert flow.status(session.session_id, 'fixture')['state'] == 'timeout'
    finally:
        os.close(writer)
        flow.close()
        released.wait(1)
