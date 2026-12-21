#!/usr/bin/env python3
"""Claude Code PostToolUse hook: hands a working session the restart notice that --prepare-restart left for it, once.

A running Claude turn takes no messages from outside, so this is how the notice reaches it. Keep it importable on the
system Python 3.9 and free of server.py: it runs after tool calls while a notice waits."""
import fcntl
import json
import os
from pathlib import Path
import re
import sys
from datetime import datetime, timezone

PAUSE_DIR = Path(os.environ.get('LOCAL_REVIEW_RESTART_PAUSE_DIR') or Path.home() / '.local' / 'state' / 'local-review' / 'restart-pause')


def record_delivery(notice):
    store = Path(notice.get('store') or '')
    plan_path = store / 'restart.json'
    if not plan_path.is_file():
        return
    with (store / 'restart.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        plan = json.loads(plan_path.read_text())
        for entry in plan.get('sessions', []):
            if entry.get('review') == notice.get('review'):
                entry['pause'] = {**(entry.get('pause') or {}), 'status': 'delivered', 'summary': 'Claude got the notice after a tool call.',
                                  'deliveredAt': datetime.now(timezone.utc).isoformat()}
        temporary = plan_path.with_name(plan_path.name + '.hook.tmp')
        temporary.write_text(json.dumps(plan, indent=2))
        temporary.replace(plan_path)


def notice_for(event):
    """The hook's answer for one PostToolUse event, or None. Subagents keep working; their session pauses at its own next call."""
    session = event.get('session_id')
    if not isinstance(session, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,80}', session) or event.get('agent_id'):
        return None
    marker = PAUSE_DIR / f'{session}.json'
    try:
        notice = json.loads(marker.read_text())
        marker.unlink()
    except (OSError, ValueError):
        return None
    try:
        record_delivery(notice)
    except (OSError, ValueError):
        pass
    return {'decision': 'block', 'reason': notice['message']}


if __name__ == '__main__':
    try:
        answer = notice_for(json.load(sys.stdin))
    except ValueError:
        answer = None
    if answer:
        print(json.dumps(answer))
