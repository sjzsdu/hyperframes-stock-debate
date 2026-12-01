"""Configure the external SAU browser and check it without loading any accounts."""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

BEGIN = '# BEGIN STOCKTALK BROWSER CONFIG'
END = '# END STOCKTALK BROWSER CONFIG'


def configure(root: Path, executable: Path) -> bool:
    if not executable.is_absolute() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f'Browser must be an absolute executable file: {executable}')
    conf = root / 'conf.py'
    if conf.is_symlink():
        raise ValueError('SAU conf.py must not be a symlink')
    original = conf.read_text(encoding='utf-8')
    text = original
    if BEGIN in text or END in text:
        if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(END) < text.index(BEGIN):
            raise ValueError('Malformed managed browser configuration in conf.py')
        start, end = text.index(BEGIN), text.index(END) + len(END)
        text = text[:start] + text[end:].lstrip('\n')
    block = f'{BEGIN}\nLOCAL_CHROME_PATH = {str(executable)!r}\n{END}\n'
    updated = text.rstrip('\n') + '\n\n' + block
    if updated == original:
        return False
    # Atomic replacement prevents a simultaneous SAU import seeing half a file.
    original_stat = conf.stat()
    mode = stat.S_IMODE(original_stat.st_mode)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root,
                                     prefix='.conf-browser-', delete=False) as output:
        pending = Path(output.name)
        try:
            output.write(updated)
            output.flush()
            os.chmod(pending, mode)
            if hasattr(os, 'geteuid') and os.geteuid() == 0:
                os.chown(pending, original_stat.st_uid, original_stat.st_gid)
            os.replace(pending, conf)
        finally:
            pending.unlink(missing_ok=True)
    return True


async def check(executable: Path) -> bool:
    ok = True
    # Douyin/XHS login still select the downloaded patchright channel; the
    # configured executable alone is therefore not sufficient acceptance.
    cases = [('patchright', {'channel': 'chromium'}),
             ('patchright', {'executable_path': str(executable)}),
             ('playwright', {'executable_path': str(executable)})]
    for engine, options in cases:
        try:
            factory = importlib.import_module(f'{engine}.async_api').async_playwright
            async with factory() as driver:
                browser = await driver.chromium.launch(headless=True, timeout=15000, **options)
                try:
                    page = await browser.new_page()
                    await page.goto('about:blank', timeout=10000)
                    await page.screenshot(timeout=10000)
                finally:
                    await browser.close()
            print(json.dumps({'engine': engine, **options, 'ok': True}), flush=True)
        except Exception as exc:
            ok = False
            # This check visits about:blank only and never reads cookie files.
            print(json.dumps({'engine': engine, **options, 'ok': False}), flush=True)
            print(str(exc), file=sys.stderr, flush=True)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['configure', 'check'])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--sau-dir', type=Path)
    source.add_argument('--config', type=Path)
    parser.add_argument('--browser-path', type=Path, required=True)
    args = parser.parse_args()
    root = args.sau_dir
    if args.config:
        import yaml
        config = yaml.safe_load(args.config.read_text(encoding='utf-8')) or {}
        configured = (config.get('publish') or {}).get('sau_dir')
        if not configured:
            if args.action == 'check':
                parser.error('SAU directory is required for the browser check')
            print('SAU directory not configured; skipping browser configuration')
            return 0
        root = Path(configured).expanduser().resolve()
    if args.action == 'configure':
        changed = configure(root, args.browser_path)
        print('SAU browser configured' if changed else 'SAU browser already configured')
        return 0
    if Path(sys.prefix).resolve() != (root / '.venv').resolve():
        parser.error('check must run with the configured SAU .venv/bin/python')
    if (root / '.browsers').is_dir():
        os.environ['PATCHRIGHT_BROWSERS_PATH'] = str(root / '.browsers')
        os.environ['PLAYWRIGHT_BROWSERS_PATH'] = str(root / '.browsers')
    return 0 if asyncio.run(check(args.browser_path)) else 1


if __name__ == '__main__':
    raise SystemExit(main())
