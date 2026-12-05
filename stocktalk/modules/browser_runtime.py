"""Private browser directories for subprocesses, independent of container startup."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile


def browser_process_env(state_dir: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    if state_dir is None:
        configured = env.get('STOCKTALK_STATE_DIR')
        state_dir = (Path(configured) / 'browser-runtime' if configured else
                     Path(tempfile.gettempdir()) / f'stocktalk-browser-{os.getuid()}')

    def private(directory: Path) -> Path:
        if directory.is_symlink():
            raise ValueError('Browser runtime requires a private directory, not a symlink')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.stat().st_uid != os.getuid():
            raise ValueError('Browser runtime requires a private directory owned by the application user')
        directory.chmod(0o700)
        return directory

    root = private(state_dir)
    if sys.platform == 'linux' and 'PLAYWRIGHT_BROWSERS_PATH' not in env:
        # Playwright/Patchright resolve downloaded binaries through the original
        # cache. Moving Chromium's writable cache must not move its executables.
        cache = Path(env.get('XDG_CACHE_HOME') or Path.home() / '.cache')
        env['PLAYWRIGHT_BROWSERS_PATH'] = str(cache / 'ms-playwright')
    # Preserve a usable HOME: biliup caches its executable there. Only repair it
    # when missing/unwritable, while isolating Chromium's XDG paths every time.
    home = Path(env.get('HOME') or '~').expanduser()
    if not home.is_dir() or not os.access(home, os.W_OK | os.X_OK):
        env['HOME'] = str(private(root / 'home'))
    env['XDG_CONFIG_HOME'] = str(private(root / 'config'))
    env['XDG_CACHE_HOME'] = str(private(root / 'cache'))
    private(root / 'config' / 'chromium')
    private(root / 'cache' / 'chromium')
    return env
