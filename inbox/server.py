#!/usr/bin/env python3
"""inbox: pulls crashes, meeting action items and GitLab work items into one local page, researches each with a read-only agent, and starts
the clear ones as planned work in their own worktree. Python standard library only."""
import argparse
import copy
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
from pathlib import Path
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import traceback
import urllib.parse
import urllib.request
import uuid

TOOL = Path(__file__).resolve().parent
ASSETS = {'/': ('index.html', 'text/html'), '/app.mjs': ('app.mjs', 'text/javascript'),
          '/view.mjs': ('view.mjs', 'text/javascript'), '/style.css': ('style.css', 'text/css'),
          '/markdown.mjs': ('markdown.mjs', 'text/javascript'),
          # Shared with local-review, which vendors both with their licenses.
          '/vendor/marked.mjs': ('../local-review/vendor/marked.mjs', 'text/javascript'),
          '/vendor/mermaid.min.js': ('../local-review/vendor/mermaid.min.js', 'text/javascript')}


def source_fingerprint():
    """The code of the server and its page as it is on disk, or None while a checkout is replacing it."""
    digest = hashlib.sha256()
    try:
        for path in (*sorted(TOOL.glob('*.py')), TOOL.parent / 'local-review' / 'connector_gate.py', *(TOOL / name for name, _ in ASSETS.values())):
            digest.update(path.name.encode() + b'\0' + path.read_bytes() + b'\0')
    except OSError:
        return None
    return digest.hexdigest()


# Read before the modules below load, so a change that lands while they do still counts as one.
LOADED = source_fingerprint()
# The page this server was written with. Read from disk on each load instead, a newer page could send an option this server
# drops without a word: a start asked to implement was planned that way.
PAGE = {route: ((TOOL / name).read_bytes(), kind) for route, (name, kind) in ASSETS.items()}

sys.path.insert(0, str(TOOL))
from kickoff import Kickoff, broker_status, gate, git, open_work  # noqa: E402
from sources import GitLabSource, SentrySource, SuperwhisperSource, manual_item  # noqa: E402
from store import (ACTIVE_KICKOFF, CLOSED, COMMENT_SECTIONS, RESEARCH_SECTIONS, Store, item_id as store_id, log, now, parse_time, read_json,  # noqa: E402
                   release_comments, take_comments, write_json)  # noqa: E402
from triage import (EXTRACT_SCHEMA, TRIAGE_SCHEMA, extract_prompt, run_structured, score, source_text, stop_research,  # noqa: E402
                    triage_prompt, triaged_state, validate_triage)

DEFAULTS = {
    'name': 'inbox', 'port': 8740, 'target': 'main', 'web': '', 'launcher': '',
    'triage': {'agent': 'claude', 'cli': '', 'model': '', 'timeout': 900},
    'kickoff': {'auto': False, 'threshold': 0.8, 'branch': 'inbox/{slug}-{short}',
                'agent': 'claude', 'cli': '', 'max-running': 2, 'max-per-day': 4, 'max-worktrees': 8, 'min-idle-cores': 2.0,
                'require-connectors': [],
                'broker': '~/Library/Application Support/pitcrew/resource-broker/resource-broker'},
    'sources': {
        'sentry': {'url': 'https://sentry.io', 'org': '', 'project': '', 'query': 'is:unresolved', 'period': '14d',
                   'limit': 25, 'min-events': 1, 'interval': 600},
        'superwhisper': {'recordings': '~/Documents/superwhisper/recordings', 'since-days': 7, 'interval': 120},
        'gitlab': {'url': 'https://gitlab.com', 'project': '', 'labels': [], 'skip-labels': [], 'limit': 50, 'cli': '', 'interval': 600},
    },
}
SOURCE_TYPES = {'sentry': SentrySource, 'superwhisper': SuperwhisperSource, 'gitlab': GitLabSource}
KICKOFF_INTERVAL = 15
START_TIMEOUT = 60
WORK_CACHE_SECONDS = 60
MEETING_ATTEMPTS = 3
MEETING_RETRY_SECONDS = 600
UPDATE_INTERVAL = 5
UPDATE_RETRY_SECONDS = 60


def merge_config(defaults, values, where='inbox'):
    """Unknown keys fail loudly: a typo in a threshold must not silently fall back to the default."""
    merged = copy.deepcopy(defaults)
    for key, value in values.items():
        if key not in defaults:
            raise ValueError(f'Unknown setting {where}.{key}')
        merged[key] = merge_config(defaults[key], value, f'{where}.{key}') if isinstance(defaults[key], dict) else value
    return merged


def load_config(repo, path=None):
    path = Path(path) if path else Path(repo) / '.config' / 'inbox.toml'
    values = tomllib.loads(path.read_text()) if path.exists() else {}
    sources = values.pop('sources', {})
    config = merge_config({key: value for key, value in DEFAULTS.items() if key != 'sources'}, values)
    config['sources'] = {}
    for name, settings in sources.items():
        if name not in DEFAULTS['sources']:
            raise ValueError(f'Unknown source {name}; inbox knows {", ".join(DEFAULTS["sources"])}')
        config['sources'][name] = merge_config(DEFAULTS['sources'][name], settings, f'sources.{name}')
    required = config['kickoff']['require-connectors']
    if not isinstance(required, list) or not all(isinstance(name, str) and name.strip() for name in required):
        raise ValueError('kickoff.require-connectors needs a list of server names')
    if 'sentry' in config['sources'] and not (config['sources']['sentry']['org'] and config['sources']['sentry']['project']):
        raise ValueError('sources.sentry needs org and project')
    gitlab = config['sources'].get('gitlab')
    if gitlab:
        if not gitlab['project']:
            raise ValueError('sources.gitlab needs project')
        for key in ('labels', 'skip-labels'):
            if not isinstance(gitlab[key], list) or not all(isinstance(name, str) and name.strip() for name in gitlab[key]):
                raise ValueError(f'sources.gitlab.{key} needs a list of label names')
        if not gitlab['labels']:
            raise ValueError('sources.gitlab needs labels: the ones that mark an item as published')
    return config


def web_url(repo, configured=''):
    """The repository's web address for file and commit links: the configured one, or one read from origin."""
    if configured:
        return configured.rstrip('/')
    try:
        origin = git(repo, 'remote', 'get-url', 'origin').strip()
    except (ValueError, subprocess.SubprocessError):
        return ''
    match = (re.match(r'^(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?/?$', origin)
             or re.match(r'^https?://(?:[^@/]+@)?([^/]+)/(.+?)(?:\.git)?/?$', origin))
    return f'https://{match[1]}/{match[2]}' if match else ''


def researchable(item, only=None):
    """Research again only while no agent works on the item and no review waits on it; checked under the store lock."""
    if (only and item.get('state') != only) or item.get('state') in ('triaging', 'planning', 'plan-ready', 'implementing', 'replying', 'in-review'):
        raise ValueError(f"Can't research an item that is {item.get('state')} again")


def host_summary(host):
    """What the page shows of the host, rounded so idle-core noise doesn't redraw the page on every pass."""
    if not host:
        return None
    return {'idleCores': round(float(host.get('idleCores') or 0)), 'capacity': host.get('capacity'),
            'pressure': host.get('pressure'), 'thermal': host.get('thermal'), 'swapping': host.get('swapping')}


def store_path(repo, name):
    common = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip())
    return common / name


class Inbox:
    def __init__(self, repo, config, store=None):
        self.repo = Path(repo).resolve()
        self.config = config
        self.store = store or Store(store_path(self.repo, config['name']))
        self.sources = {name: SOURCE_TYPES[name](settings) for name, settings in config['sources'].items()}
        self.kickoff = Kickoff(self.store, self.repo, config['kickoff'], config['target'])
        self.gates, self.host, self.work, self.work_at = {}, None, [], 0
        self.wake = threading.Event()
        self.acting = threading.Lock()
        self.updating = self.researching = self.polling = False
        self.poll_requests = set()
        self.web = web_url(self.repo, config['web'])

    # Settings the person changes on the page; the configuration only supplies the first value.
    def settings(self):
        return {'auto': self.config['kickoff']['auto'], **self.store.record('settings')}

    def recover(self):
        """Triage and extraction only read, so ones a stopped server left half done simply run again."""
        self.kickoff.inherit(self.store.items())
        for item in self.store.items():
            if item['state'] == 'triaging':
                self.store.edit(item['id'], lambda i: (i.update(state='new'), log(i, 'triage restarted')))

        def reset(record):
            for meeting in record.get('meetings', {}).values():
                if meeting.get('status') == 'extracting':
                    meeting['status'] = 'pending'
        self.store.edit_record('meetings', reset)

    # Sources

    def poll_sources(self):
        status = self.store.record('sources')
        for name, source in self.sources.items():
            last = (status.get(name) or {}).get('polledAt', 0)
            if name not in self.poll_requests and time.time() - last < self.config['sources'][name]['interval']:
                continue
            self.poll_requests.discard(name)
            try:
                found = source.poll(self.store)
                entry = {'polledAt': time.time(), 'ok': True, 'found': found, 'error': None}
            except Exception as error:  # noqa: BLE001 - one broken source must not stop the others
                entry = {'polledAt': time.time(), 'ok': False, 'found': 0, 'error': f'{type(error).__name__}: {error}'[:500]}
            self.store.edit_record('sources', lambda record: record.__setitem__(name, entry))

    # Triage

    def context(self, item):
        target = self.config['target']
        try:
            commits = git(self.repo, 'log', '--format=%h %ad %s', '--date=short', '-60', target)
        except (ValueError, subprocess.SubprocessError):
            commits = ''
        work = self.open_work(fresh=True) or []
        others = [o for o in self.store.items() if o['id'] != item['id'] and o['state'] not in CLOSED]
        return {
            'commits': commits.strip(),
            'worktrees': '\n'.join(f"- {w.get('branch') or w['path']}: {', '.join(w['paths'][:25]) or 'no changes yet'}" for w in work),
            'items': '\n'.join(f"- {o['id']} [{o['state']}] {o['title']}" for o in others[-60:]),
        }

    def triage(self, item_id):
        run = uuid.uuid4().hex
        comments = []

        def begin(item):
            item.update(state='triaging', triageRun=run)
            comments.extend(take_comments(item, RESEARCH_SECTIONS, 'research', run))
            log(item, 'triage started', f'with {len(comments)} comment(s)' if comments else '')
        item = self.store.edit(item_id, begin)
        workdir = self.store.root / 'runs' / item_id
        try:
            details = self.sources['sentry'].details(item) if item['source'] == 'sentry' and 'sentry' in self.sources else ''
            prompt = triage_prompt(item, details, self.context(item), self.repo.name, comments)
            result = validate_triage(run_structured(self.config['triage'], prompt, TRIAGE_SCHEMA, self.repo, workdir))

            def finish(item):
                item['triage'] = {**result, 'status': 'finished', 'finishedAt': now(), 'agent': self.config['triage']['agent']}
                item['score'] = score(item)
                item['state'] = triaged_state(result)
                log(item, 'triaged', f"{item['state']}, score {item['score']['value']:.0%}")
        except Exception as error:  # noqa: BLE001 - any failure leaves a retryable item instead of a crashed worker
            message = f'{type(error).__name__}: {error}'[:2000]

            def finish(item):
                release_comments(item, run)
                item['triage'] = {'status': 'failed', 'error': message, 'finishedAt': now()}
                item['state'] = 'failed'
                log(item, 'triage failed', message)

        def apply(item):
            # A dismissal, snooze or new answer while research ran wins over the result.
            if item.get('state') != 'triaging' or item.get('triageRun') != run:
                release_comments(item, run)
                log(item, 'triage result discarded', f"the item became {item.get('state')} meanwhile")
            else:
                finish(item)
        self.store.edit(item_id, apply)

    def split_off(self, parent_id, index, run):
        """One subtask of a split item becomes an item of its own that shares the research, so it plans, builds and is
        reviewed in its own session and worktree. The parent keeps a link, so the same subtask can't start twice."""
        created = []

        def split(parent):
            triage = parent.get('triage') or {}
            subtasks = triage.get('subtasks') or []
            if parent.get('state') != 'split' or triage.get('status') != 'finished':
                raise ValueError(f"Only a split item's subtasks start on their own; this one is {parent.get('state')}")
            if run != parent.get('triageRun'):
                raise ValueError('Research changed these subtasks since the page loaded; look again and start one')
            if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(subtasks):
                raise ValueError('Unknown subtask')
            subtask = subtasks[index]
            if subtask.get('item') and self.store.get(subtask['item']):
                raise ValueError(f"{subtask['title']} has already started")
            fingerprint = f"subtask:{parent['id']}:{parent.get('triageRun', '')}:{index}"
            own = {key: value for key, value in subtask.items() if key != 'item'}
            child = {'state': 'ready', 'source': 'subtask', 'title': subtask['title'], 'parent': parent['id'],
                     'signal': {'detail': subtask['goal'], 'parentTitle': parent['title'], 'parentText': source_text(parent),
                                'others': [other['title'] for other in subtasks if other is not subtask]},
                     'triage': {**triage, 'summary': subtask['goal'], 'paths': subtask['paths'] or triage.get('paths', []),
                                'size': subtask['size'], 'subtasks': [own], 'approach': '', 'steps': [], 'diagram': ''},
                     'answers': parent.get('answers', []), 'score': parent.get('score'), 'id': store_id(fingerprint), 'fingerprint': fingerprint, 'createdAt': now()}
            log(child, 'split off', f"from {parent['id']}")
            self.store.save(child)
            subtask['item'] = child['id']
            log(parent, 'subtask started', subtask['title'])
            created.append(child['id'])
        self.store.edit(parent_id, split)
        return created[0]

    def extract(self, recording):
        source = self.sources['superwhisper']
        self.store.edit_record('meetings', lambda r: r['meetings'][recording].update(status='extracting'))
        try:
            workdir = self.store.root / 'runs' / f'meeting-{recording}'
            result = run_structured(self.config['triage'], extract_prompt(source.meeting_text(recording)), EXTRACT_SCHEMA,
                                    workdir, workdir, tools=False)
            meeting = self.store.record('meetings')['meetings'][recording]
            ids = [source.ingest(self.store, recording, meeting, action)['id']
                   for action in result.get('actions', []) if isinstance(action, dict) and str(action.get('title', '')).strip()]
            update = {'status': 'extracted', 'items': ids, 'error': None}
        except Exception as error:  # noqa: BLE001
            attempts = self.store.record('meetings')['meetings'][recording].get('attempts', 0) + 1
            update = {'status': 'failed', 'error': f'{type(error).__name__}: {error}'[:1000], 'attempts': attempts}
        self.store.edit_record('meetings', lambda r: r['meetings'][recording].update(update, extractedAt=now()))

    def retry_meetings(self):
        """Poll now gives every failed meeting a fresh set of attempts; actions already extracted stay, one item each."""
        def requeue(record):
            for meeting in record.get('meetings', {}).values():
                if meeting.get('status') == 'failed':
                    meeting.update(status='pending', attempts=0)
        self.store.edit_record('meetings', requeue)

    def next_job(self):
        meetings = self.store.record('meetings').get('meetings', {})
        pending = sorted(key for key, meeting in meetings.items() if meeting.get('status') == 'pending')
        pending += sorted(key for key, meeting in meetings.items() if self.retry_due(meeting))
        if pending and 'superwhisper' in self.sources:
            return 'extract', pending[0]
        fresh = [item for item in self.store.items() if item['state'] == 'new']
        return ('triage', fresh[0]['id']) if fresh else (None, None)

    @staticmethod
    def retry_due(meeting):
        failed = parse_time(meeting.get('extractedAt', ''))
        return (meeting.get('status') == 'failed' and meeting.get('attempts', 0) < MEETING_ATTEMPTS and failed is not None
                and time.time() - failed.timestamp() >= MEETING_RETRY_SECONDS)

    def triage_worker(self):
        while True:
            # Taken under the lock a restart holds, so a job either starts before the restart looks or not at all.
            with self.store.lock:
                kind, key = (None, None) if self.updating else self.next_job()
                self.researching = kind is not None
            if kind:
                try:
                    (self.extract if kind == 'extract' else self.triage)(key)
                finally:
                    self.researching = False
            else:
                self.wake.wait(3)
                self.wake.clear()

    def busy(self):
        """Work a restart would lose or pay for twice: research under way, even for an item dismissed meanwhile, a poll the
        person asked for, or a start whose agent has no PID yet."""
        return (self.researching or self.polling or bool(self.poll_requests)
                or any(item['state'] in ACTIVE_KICKOFF and not (item.get('kickoff') or {}).get('pid') for item in self.store.items()))

    # Kickoff

    def open_work(self, fresh=False):
        if fresh or time.time() - self.work_at > WORK_CACHE_SECONDS:
            try:
                self.work = open_work(self.repo, self.config['target'])
            except (ValueError, subprocess.SubprocessError):
                self.work = None
            self.work_at = time.time()
        return self.work

    def kickoff_tick(self):
        items = self.store.items()
        self.kickoff.reconcile(items)
        self.wake_snoozed(items)
        items = self.store.items()
        host = broker_status(self.config['kickoff']['broker'])
        work, settings = self.open_work(), self.settings()
        gates = {item['id']: gate(item, items, settings, self.config['kickoff'], host, work)
                 for item in items if item['state'] in ('ready', 'needs-you', 'covered')}
        if gates != self.gates or host_summary(host) != host_summary(self.host):
            self.store.revision += 1
        self.gates, self.host = gates, host
        ready = sorted((item for item in items if item['state'] == 'ready'), key=lambda item: -(item.get('score') or {}).get('value', 0))
        for item in ready:
            if all(check['ok'] for check in gates[item['id']]):
                # The cached worktree list may predate a start a moment ago: check once more against a fresh one.
                fresh = gate(item, self.store.items(), settings, self.config['kickoff'], host, self.open_work(fresh=True))
                if not all(check['ok'] for check in fresh):
                    self.gates[item['id']] = fresh
                    self.store.revision += 1
                    break
                # One automatic start per pass: the next pass sees its worktree and the host's new load.
                self.kickoff.claim(item['id'], auto=True)
                threading.Thread(target=self.kickoff.prepare, args=(item['id'],), daemon=True).start()
                break

    def wake_snoozed(self, items):
        for item in items:
            decision = item.get('decision') or {}
            if item['state'] == 'snoozed' and decision.get('until', 0) <= time.time():
                self.store.edit(item['id'], lambda i: (i.update(state=i['decision'].get('previous', 'ready')), i.pop('decision'),
                                                       log(i, 'snooze ended')))

    def scheduler(self):
        last_kickoff = 0
        while True:
            try:
                self.polling = True
                try:
                    self.poll_sources()
                finally:
                    self.polling = False
                if time.time() - last_kickoff >= KICKOFF_INTERVAL or self.poll_requests:
                    last_kickoff = time.time()
                    self.kickoff_tick()
            except Exception:  # noqa: BLE001 - the scheduler must survive any single bad pass
                traceback.print_exc()
            self.wake.set()
            time.sleep(2)

    # Actions from the page

    def act(self, item_id, action, body):
        if action == 'start':
            self.kickoff.claim(item_id, auto=False, implement=body.get('implement') is True)
            threading.Thread(target=self.kickoff.prepare, args=(item_id,), daemon=True).start()
        elif action == 'start-subtask':
            child = self.split_off(item_id, body.get('index'), body.get('run'))
            self.kickoff.claim(child, auto=False, implement=body.get('implement') is True)
            threading.Thread(target=self.kickoff.prepare, args=(child,), daemon=True).start()
        elif action == 'message':
            self.kickoff.message(item_id, str(body.get('text', '')).strip()[:8000])
        elif action == 'approve':
            self.kickoff.approve(item_id, str(body.get('note', ''))[:4000])
        elif action == 'reply':
            self.kickoff.reply(item_id, str(body.get('text', '')).strip()[:4000])
        elif action == 'comment':
            text, section = str(body.get('text', '')).strip()[:4000], str(body.get('section', 'general'))
            if not text:
                raise ValueError('Write a comment first')
            if section not in COMMENT_SECTIONS:
                raise ValueError(f'Unknown section {section}')
            occurrence = body.get('occurrence', 0)
            comment = {'id': uuid.uuid4().hex[:10], 'at': now(), 'section': section, 'quote': str(body.get('quote', '')).strip()[:1000],
                       'occurrence': occurrence if isinstance(occurrence, int) and 0 <= occurrence < 10_000 else 0, 'text': text}
            self.store.edit(item_id, lambda i: i.setdefault('comments', []).append(comment))
        elif action == 'uncomment':
            def remove(item):
                comments = item.get('comments', [])
                kept = [c for c in comments if c['id'] != body.get('comment') or c.get('sentAt')]
                if len(kept) == len(comments):
                    raise ValueError('Only a comment no agent has read yet can be deleted')
                item['comments'] = kept
            self.store.edit(item_id, remove)
        elif action == 'stop':
            self.kickoff.stop(item_id)
        elif action == 'connectors':
            self.kickoff.connectors(item_id, body.get('answer'), body.get('run'))
        elif action == 'answer':
            answers = [{'question': str(a.get('question', ''))[:1000], 'answer': str(a.get('answer', '')).strip()[:4000], 'at': now()}
                       for a in body.get('answers', []) if isinstance(a, dict) and str(a.get('answer', '')).strip()]
            if not answers:
                raise ValueError('Answer at least one question')
            self.store.edit(item_id, lambda i: (researchable(i, 'needs-you'), i.setdefault('answers', []).extend(answers),
                                                i.update(state='new'), log(i, 'answered', f'{len(answers)} answer(s)')))
        elif action == 'retriage':
            self.store.edit(item_id, lambda i: (researchable(i), i.update(state='new'), log(i, 'triage requested')))
        elif action == 'dismiss':
            reason = str(body.get('reason', '')).strip()[:1000]
            self.store.edit(item_id, lambda i: (i.update(state='dismissed', decision={
                'kind': 'dismissed', 'reason': reason, 'at': now(), 'events': (i.get('signal') or {}).get('events'), 'previous': i['state']}),
                log(i, 'dismissed', reason)))
        elif action == 'snooze':
            days = max(1, min(90, int(body.get('days', 1))))
            self.store.edit(item_id, lambda i: (i.update(state='snoozed', decision={
                'kind': 'snoozed', 'until': time.time() + days * 86400, 'at': now(), 'previous': i['state']}),
                log(i, 'snoozed', f'{days} day(s)')))
        elif action == 'restore':
            def restore(item):
                if item['state'] not in ('dismissed', 'snoozed', 'done', 'elsewhere', 'covered'):
                    raise ValueError(f"Can't restore an item that is {item['state']}")
                item['state'] = (item.get('decision') or {}).get('previous') or ('ready' if item.get('triage', {}).get('status') == 'finished' else 'new')
                if item['state'] in ('triaging', 'planning', 'implementing', 'replying', 'plan-ready', 'in-review', 'snoozed', 'dismissed'):
                    item['state'] = 'new'
                item.pop('decision', None)
                log(item, 'restored')
            self.store.edit(item_id, restore)
        else:
            raise ValueError(f'Unknown action {action}')
        self.wake.set()

    def view(self):
        items = self.store.items()
        for item in items:
            item['gate'] = self.gates.get(item['id'])
        return {
            'revision': self.store.revision, 'items': items, 'sources': self.store.record('sources'),
            'configuredSources': list(self.sources), 'meetings': self.store.record('meetings').get('meetings', {}),
            'settings': self.settings(), 'threshold': self.config['kickoff']['threshold'],
            'host': host_summary(self.host),
            'repository': self.repo.name, 'web': self.web, 'target': self.config['target'],
        }


# What a glance at the inbox needs, in the page's own groups and order; `ready` lists only the best-scored few.
SUMMARY_GROUPS = (('needs-you', ('plan-ready', 'needs-you', 'split', 'failed', 'covered')), ('review', ('in-review',)),
                  ('working', ('triaging', 'new', 'planning', 'implementing', 'replying')), ('ready', ('ready',)))
SUMMARY_READY_LIMIT = 5


def first_line(text):
    return next((line.strip() for line in str(text or '').splitlines() if line.strip()), '')


def score_value(item):
    value = (item.get('score') or {}).get('value')
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else -1


def summary_detail(item, ids=frozenset()):
    triage, kickoff = item.get('triage') or {}, item.get('kickoff') or {}
    state = item['state']
    if state == 'needs-you':
        count = len(triage.get('questions') or [])
        return f'{count} question' + ('' if count == 1 else 's') if count else 'Has questions'
    if state == 'split':
        # As the page counts them: a subtask is started once its linked item exists.
        left = sum(1 for subtask in triage.get('subtasks') or [] if subtask.get('item') not in ids)
        return f'{left} subtask' + ('' if left == 1 else 's') + ' to start' if left else 'Every subtask started'
    if state == 'failed':
        return first_line(kickoff.get('error') or triage.get('error')) or 'Failed'
    if held(item):
        return 'Waiting for ' + ', '.join(entry['name'] for entry in kickoff['waitingFor'].get('missing', []))
    if state in ('planning', 'implementing', 'replying', 'plan-ready', 'in-review'):
        return kickoff.get('branch') or ''
    return ''


def held(item):
    """A run waiting for its connectors may need a sign-in only the person can do, so it counts as needing them."""
    return item.get('state') in ACTIVE_KICKOFF and bool((item.get('kickoff') or {}).get('waitingFor'))


def summarize(items, settings, repository, sources=None):
    """The menu bar's glance at the inbox: counts per group and the items worth a click, most urgent first."""
    order = {state: index for _, states in SUMMARY_GROUPS for index, state in enumerate(states)}
    ids = frozenset(item['id'] for item in items)
    groups = []
    for key, states in SUMMARY_GROUPS:
        members = [item for item in items if (key == 'needs-you' if held(item) else item.get('state') in states)]
        # The page's order: by state, then best score (none last), then most recently updated.
        members.sort(key=lambda item: str(item.get('updatedAt') or ''), reverse=True)
        members.sort(key=lambda item: (order.get(item['state'], len(order)), -score_value(item)))
        shown = members[:SUMMARY_READY_LIMIT] if key == 'ready' else members
        groups.append({'key': key, 'count': len(members), 'items': [{
            'id': item['id'], 'title': item.get('title') or '', 'state': item['state'], 'source': item.get('source'),
            'score': (item.get('score') or {}).get('value'), 'detail': summary_detail(item, ids),
            'since': (item.get('kickoff') or {}).get('startedAt') if item['state'] in ('planning', 'implementing') else item.get('updatedAt'),
        } for item in shown]})
    failing = [{'name': name, 'error': first_line(entry.get('error'))} for name, entry in sorted((sources or {}).items())
               if isinstance(entry, dict) and entry.get('ok') is False]
    return {'repository': repository, 'auto': bool(settings.get('auto')), 'groups': groups, 'sourceErrors': failing}


class Handler(BaseHTTPRequestHandler):
    inbox = None
    token = None
    port = None

    def log_message(self, *args):
        pass

    def send(self, status, body, kind='application/json'):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', f'{kind}; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; object-src 'none'; "
                                                    "base-uri 'none'; frame-ancestors 'none'")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        """Only plain paths on this server's own host name; the token guards the API, the host check guards DNS rebinding."""
        if not self.path.startswith('/'):
            return False
        return self.headers.get('Host') in (f'127.0.0.1:{self.port}', f'localhost:{self.port}')

    def authorized(self):
        return secrets.compare_digest(self.headers.get('X-Inbox-Token', ''), self.token)

    def do_GET(self):
        if not self.allowed():
            return self.send(403, {'error': 'forbidden'})
        path = urllib.parse.urlsplit(self.path).path
        if path in PAGE:
            return self.send(200, *PAGE[path])
        if path == '/api/health':
            return self.send(200, {'ok': True})
        if not self.authorized():
            return self.send(401, {'error': 'missing or wrong token'})
        if path == '/api/state':
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if query.get('revision', [''])[0] == str(self.inbox.store.revision):
                return self.send(200, {'revision': self.inbox.store.revision, 'unchanged': True})
            return self.send(200, self.inbox.view())
        parts = path.strip('/').split('/')
        if len(parts) in (4, 5) and parts[:2] == ['api', 'items'] and parts[3] in ('session', 'attachment'):
            try:
                item = self.inbox.store.get(parts[2])
                if item is None or not item.get('kickoff'):
                    raise KeyError(parts[2])
                if parts[3] == 'session' and len(parts) == 4:
                    data = self.inbox.kickoff.session(item)
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    if query.get('version', [''])[0] == data['version']:
                        return self.send(200, {'version': data['version'], 'unchanged': True})
                    return self.send(200, data)
                if parts[3] == 'attachment' and len(parts) == 5:
                    content, media, _ = self.inbox.kickoff.attachment(item, parts[4])
                    return self.send(200, content, media)
            except KeyError:
                return self.send(404, {'error': 'no such item or attachment'})
            except (ValueError, OSError) as error:
                return self.send(400, {'error': str(error)})
        if path == '/api/summary':
            inbox = self.inbox
            return self.send(200, summarize(inbox.store.items(), inbox.settings(), inbox.repo.name, inbox.store.record('sources')))
        self.send(404, {'error': 'not found'})

    def do_POST(self):
        if not self.allowed():
            return self.send(403, {'error': 'forbidden'})
        if not self.authorized():
            return self.send(401, {'error': 'missing or wrong token'})
        try:
            length = int(self.headers.get('Content-Length') or 0)
            if length > 1_000_000:
                raise ValueError('Request too large')
            body = json.loads(self.rfile.read(length) or b'{}')
            with self.inbox.acting:
                self.post(body)
        except KeyError:
            self.send(404, {'error': 'no such item'})
        except (ValueError, TypeError) as error:
            self.send(400, {'error': str(error)})

    def post(self, body):
        parts = urllib.parse.urlsplit(self.path).path.strip('/').split('/')
        if parts == ['api', 'items']:
            title = str(body.get('title', '')).strip()
            if not title:
                raise ValueError('Give the task a title')
            item = manual_item(self.inbox.store, title, str(body.get('text', '')))
            self.inbox.wake.set()
            return self.send(200, {'id': item['id']})
        if len(parts) == 4 and parts[:2] == ['api', 'items']:
            self.inbox.store.path(parts[2])
            self.inbox.act(parts[2], parts[3], body)
            return self.send(200, {'ok': True})
        if parts == ['api', 'poll']:
            names = [body['source']] if body.get('source') else list(self.inbox.sources)
            self.inbox.poll_requests.update(name for name in names if name in self.inbox.sources)
            if 'superwhisper' in names and 'superwhisper' in self.inbox.sources:
                self.inbox.retry_meetings()
            return self.send(200, {'ok': True})
        if parts == ['api', 'settings']:
            self.inbox.store.edit_record('settings', lambda record: record.update(auto=bool(body.get('auto'))))
            return self.send(200, {'ok': True})
        return self.send(404, {'error': 'not found'})


def server_record(store):
    return read_json(store.root / 'server.json', {})


def healthy(port):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=2) as response:
            return response.status == 200
    except OSError:
        return False


class Updater:
    """Restarts the server when its own code or its page's changes, so an update reaches a server left running for days."""

    def __init__(self, inbox, loaded, start_error, restart, fingerprint=source_fingerprint):
        self.inbox, self.loaded, self.start_error = inbox, loaded, start_error
        self.restart, self.fingerprint = restart, fingerprint
        self.seen, self.verified, self.refused, self.retry_at = loaded, None, None, 0

    def ready(self):
        """New code counts once two passes read the same files and that code starts: a half-done checkout or a broken edit
        must not take down a working server."""
        current, previous = self.fingerprint(), self.seen
        self.seen = current
        if current is None or current == self.loaded or current != previous:
            return False
        if current == self.verified:
            return True
        if current == self.refused and time.time() < self.retry_at:
            return False
        error = self.start_error()
        if error:
            if current != self.refused:
                print(f'The inbox code changed but does not start, so this server stays on the old one: {error}', flush=True)
            self.refused, self.retry_at = current, time.time() + UPDATE_RETRY_SECONDS
            return False
        self.verified = current
        return True

    def check(self):
        self.inbox.updating = self.ready()
        if not self.inbox.updating:
            return
        # Holding both locks through the restart means no click goes unanswered and no launch goes unrecorded.
        with self.inbox.acting, self.inbox.store.lock:
            if not self.inbox.busy() and self.fingerprint() == self.verified:
                self.restart()

    def run(self):
        while True:
            time.sleep(UPDATE_INTERVAL)
            try:
                self.check()
            except Exception:  # noqa: BLE001 - a failed check must not end the ones after it
                traceback.print_exc()


def start_error(repo, config_path):
    """Why the code on disk can't replace this server, or '' when it can."""
    command = [sys.executable, str(TOOL / 'server.py'), '--repo', str(repo), *(['--config', str(config_path)] if config_path else []), 'check']
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        return f'{type(error).__name__}: {error}'
    return (result.stderr.strip().splitlines() or [f'exit status {result.returncode}'])[-1][:500] if result.returncode else ''


def check_startup(repo, config):
    """Takes a start as far as it goes without the port, on an empty store, so the running server's items stay untouched."""
    with tempfile.TemporaryDirectory() as folder:
        inbox = Inbox(repo, config, store=Store(folder))
        inbox.recover()
        json.dumps(inbox.view())
    return 0


def restart_in_place():
    """The same process runs the new code, so whatever started the server still owns it. Its port and lock close on exec."""
    print('The inbox code changed; restarting', flush=True)
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


def restart_record(store, repo, config, config_path=None, tool=TOOL):
    """How to start this server again after a restart of the Mac: from the main checkout, and with the tool's copy there
    when it has one, since the worktree that started the server may be removed."""
    common = store.root.parent
    checkout = common.parent if common.name == '.git' else common
    script = Path(tool) / 'server.py'
    if script.is_relative_to(repo) and (checkout / script.relative_to(repo)).is_file():
        script = checkout / script.relative_to(repo)
    command = [Path(sys.executable).name, str(script), *(['--config', str(Path(config_path).resolve())] if config_path else []), 'start']
    return {'cwd': str(checkout), 'launcher': config['launcher'] or shlex.join(command)}


def start(repo, config, config_path=None, timeout=START_TIMEOUT):
    """Runs serve in the background, in its own session so it outlives whatever started it, and waits until it answers."""
    root = store_path(repo, config['name'])
    root.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(TOOL / 'server.py'), '--repo', str(repo),
               *(['--config', str(Path(config_path).resolve())] if config_path else []), 'serve', '--background']
    path = root / 'server.log'
    with path.open('ab') as output:
        begin = output.tell()
        process = subprocess.Popen(command, cwd=repo, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = process.poll()
        record = read_json(root / 'server.json', {})
        # A server that finds another one running exits with 0; that one may still be on its way to answering.
        if (code == 0 or record.get('pid') == process.pid) and record.get('port') and healthy(record['port']):
            print(record.get('url', ''))
            return 0
        if code:
            with path.open('rb') as log_file:
                log_file.seek(begin)
                lines = log_file.read().decode(errors='replace').strip().splitlines()
            print(f'The inbox server did not start: {lines[-1] if lines else f"exit status {code}"} (see {path})', file=sys.stderr)
            return 1
        time.sleep(0.1)
    print(f'The inbox server has not answered after {timeout} seconds; see {path}', file=sys.stderr)
    return 1


def serve(repo, config, config_path=None, background=False):
    inbox = Inbox(repo, config)
    lock = open(inbox.store.root / 'server.lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # A background server's output is a log, which the token in the URL stays out of.
        print('An inbox server is already running' + ('' if background else f": {server_record(inbox.store).get('url', '')}"))
        return 0
    record = server_record(inbox.store)
    # The port and token persist, so a link keeps working after a restart.
    token = record.get('token') or secrets.token_urlsafe(24)
    port = record.get('port') or config['port']
    Handler.inbox, Handler.token, Handler.port = inbox, token, port
    httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    url = f'http://127.0.0.1:{port}/#{token}'
    write_json(inbox.store.root / 'server.json', {'tool': 'inbox', 'repository': str(repo), 'url': url, 'port': port, 'token': token,
                                                  'pid': os.getpid(), 'startedAt': now(),
                                                  'restart': restart_record(inbox.store, inbox.repo, config, config_path)})
    inbox.recover()

    def shutdown(number, frame):
        # Kickoff agents keep running on purpose: they own a worktree and the next server picks them up by PID.
        stop_research()
        raise SystemExit(128 + number)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    updater = Updater(inbox, LOADED, lambda: start_error(repo, config_path), restart_in_place)
    for target in (inbox.scheduler, inbox.triage_worker, updater.run):
        threading.Thread(target=target, daemon=True).start()
    print(f'Serving on port {port}' if background else url, flush=True)
    httpd.serve_forever()


def request(record, path, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{record['port']}{path}", data=data, method='POST',
                                 headers={'X-Inbox-Token': record['token'], 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.loads(response.read())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', default='.', help='the repository the inbox works for (default: current directory)')
    parser.add_argument('--config', help='settings file (default: <repo>/.config/inbox.toml)')
    commands = parser.add_subparsers(dest='command', required=True)
    serving = commands.add_parser('serve', help='run the server and its pollers in the foreground')
    serving.add_argument('--background', action='store_true', help=argparse.SUPPRESS)
    commands.add_parser('start', help='run the server in the background, unless one runs already')
    commands.add_parser('check', help='check that this version starts, without touching the store or a running server')
    commands.add_parser('url', help="print the running server's page address")
    add = commands.add_parser('add', help='add a task by hand')
    add.add_argument('title')
    add.add_argument('--text', default='')
    poll = commands.add_parser('poll', help='poll sources now')
    poll.add_argument('source', nargs='?')
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    config = load_config(repo, args.config)
    if args.command == 'serve':
        return serve(repo, config, args.config, args.background)
    if args.command == 'start':
        return start(repo, config, args.config)
    if args.command == 'check':
        return check_startup(repo, config)
    record = read_json(store_path(repo, config['name']) / 'server.json', {})
    if not record or not healthy(record.get('port')):
        print('The inbox server is not running; start it with: server.py start', file=sys.stderr)
        return 1
    if args.command == 'url':
        print(record['url'])
    elif args.command == 'add':
        print(request(record, '/api/items', {'title': args.title, 'text': args.text})['id'])
    elif args.command == 'poll':
        request(record, '/api/poll', {'source': args.source} if args.source else {})
    return 0


if __name__ == '__main__':
    sys.exit(main())
