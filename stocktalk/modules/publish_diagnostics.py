"""Bounded browser diagnostics shared by login and cookie checks (stdlib only)."""
from __future__ import annotations

import re


def browser_runtime_failed(text: str) -> bool:
    return any(marker in text for marker in (
        'BrowserType.launch', 'TargetClosedError', 'chrome_crashpad_handler',
        'error while loading shared libraries', 'signal=SIGTRAP',
        "Executable doesn't exist", 'Missing X server'))


def diagnostic_summary(text: str, limit: int = 600) -> str:
    text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text).strip()
    if not browser_runtime_failed(text):
        return text[:limit]
    lines = text.splitlines()
    # Launch flags and repeated call logs can hide the actual stderr thousands
    # of characters later. Prefer fatal diagnostics, then the exit signal.
    important = [line.strip() for line in lines if re.search(
        r'FATAL|crashpad|error while loading|Permission denied|Missing X server|'
        r'signal=|distribution .*not found|Executable doesn.t exist', line)
        and '<launching>' not in line]
    errors = [line.strip() for line in lines if '[err]' in line or 'ERROR:' in line]
    selected = [lines[0][:140]]
    for line in important + errors:
        if line not in selected:
            selected.append(line[:220])
    return '\n'.join(selected)[:limit]
