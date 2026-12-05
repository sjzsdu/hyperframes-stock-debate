"""Browser children must not depend on a deployment entrypoint's XDG variables."""
import os
from pathlib import Path

import pytest

import stocktalk.modules.browser_runtime as runtime_module
from stocktalk.modules.browser_runtime import browser_process_env


def test_child_uses_private_xdg_dirs_and_preserves_home_and_tool_cache(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_CONFIG_HOME', '/root/.config')
    monkeypatch.setenv('XDG_CACHE_HOME', '/root/.cache')
    env = browser_process_env(tmp_path / 'runtime')
    assert env['HOME'] == str(home)
    for name in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME'):
        directory = Path(env[name])
        assert directory.is_relative_to(tmp_path / 'runtime')
        assert directory.stat().st_mode & 0o777 == 0o700
        assert os.access(directory, os.W_OK)
    assert os.environ['XDG_CONFIG_HOME'] == '/root/.config'


def test_child_repairs_missing_home_and_rejects_symlink_state(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'absent-home'))
    env = browser_process_env(tmp_path / 'runtime')
    assert Path(env['HOME']).is_dir()
    link = tmp_path / 'state-link'
    link.symlink_to(tmp_path / 'runtime', target_is_directory=True)
    with pytest.raises(ValueError, match='private'):
        browser_process_env(link)


def test_linux_child_preserves_browser_binary_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module.sys, 'platform', 'linux')
    monkeypatch.delenv('PLAYWRIGHT_BROWSERS_PATH', raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'original-cache'))
    env = browser_process_env(tmp_path / 'runtime')
    assert env['PLAYWRIGHT_BROWSERS_PATH'] == str(tmp_path / 'original-cache' / 'ms-playwright')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', '/opt/sau/.browsers')
    assert browser_process_env(tmp_path / 'runtime')['PLAYWRIGHT_BROWSERS_PATH'] == '/opt/sau/.browsers'
