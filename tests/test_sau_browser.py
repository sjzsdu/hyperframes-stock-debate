"""Deployment configuration must survive restarts without touching account data."""
import importlib.util
from pathlib import Path
import runpy

import pytest


def load_runtime():
    path = Path(__file__).resolve().parents[1] / 'runtime' / 'sau_browser.py'
    spec = importlib.util.spec_from_file_location('sau_browser_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_configure_browser_preserves_custom_configuration_and_cookies(tmp_path):
    module = load_runtime()
    root = tmp_path / 'sau'
    root.mkdir()
    conf = root / 'conf.py'
    conf.write_text('BASE_DIR = "custom-root"\nLOCAL_CHROME_PATH = ""\nDEBUG_MODE = False\n')
    conf.chmod(0o640)
    cookie = root / 'cookies' / 'tencent_main.json'
    cookie.parent.mkdir()
    cookie.write_text('fixture-account-data')
    executable = tmp_path / 'chromium'
    executable.write_text('#!/bin/sh\nexit 0\n')
    executable.chmod(0o755)

    assert module.configure(root, executable) is True
    first = conf.read_text()
    assert module.configure(root, executable) is False
    assert conf.read_text() == first
    config = runpy.run_path(str(conf))
    assert config['LOCAL_CHROME_PATH'] == str(executable)
    assert config['BASE_DIR'] == 'custom-root' and config['DEBUG_MODE'] is False
    assert conf.stat().st_mode & 0o777 == 0o640
    assert cookie.read_text() == 'fixture-account-data'


def test_configure_rejects_unusable_browser_without_changing_conf(tmp_path):
    module = load_runtime()
    conf = tmp_path / 'conf.py'
    conf.write_text('LOCAL_CHROME_PATH = ""\n')
    with pytest.raises(ValueError, match='executable'):
        module.configure(tmp_path, tmp_path / 'missing-chromium')
    assert conf.read_text() == 'LOCAL_CHROME_PATH = ""\n'
