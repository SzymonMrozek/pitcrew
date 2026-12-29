"""Sources turn what they read into inbox items. They only read: nothing here resolves, comments on or changes a source."""
import configparser
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import time
import urllib.parse
import urllib.request

from store import CLOSED, item_id, log, now, parse_time, read_json, slug

HTTP_TIMEOUT = 20
# A recording still being written has a meta.json that changes; one this old is finished.
RECORDING_SETTLE_SECONDS = 60
TRANSCRIPT_LIMIT = 120_000
FRAME_LIMIT = 30
DESCRIPTION_LIMIT = 40_000
COMMENT_LIMIT = 20


def tls_context():
    """python.org builds ship without CA certificates; the system bundle makes TLS work either way."""
    context = ssl.create_default_context()
    for bundle in ('/etc/ssl/cert.pem', '/etc/ssl/certs/ca-certificates.crt'):
        if Path(bundle).exists():
            context.load_verify_locations(bundle)
            break
    return context


def http_json(url, token):
    request = urllib.request.Request(url, headers={'Authorization': f'Bearer {token}', 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT, context=tls_context()) as response:
        return json.loads(response.read())


def sentry_token():
    """The token sentry-cli already uses. It's read on every request and never written to the store."""
    token = os.environ.get('SENTRY_AUTH_TOKEN')
    if token:
        return token
    parser = configparser.ConfigParser()
    parser.read(Path(os.environ.get('SENTRY_CLI_CONFIG') or Path.home() / '.sentryclirc'))
    token = parser.get('auth', 'token', fallback=None)
    if not token:
        raise ValueError('No Sentry token: set SENTRY_AUTH_TOKEN or run sentry-cli login')
    return token


class SentrySource:
    name = 'sentry'

    def __init__(self, config, fetch=http_json, token=sentry_token):
        self.config = config
        self.fetch = fetch
        self.token = token
        self.base = config.get('url', 'https://sentry.io').rstrip('/')

    def api(self, path, **query):
        url = f'{self.base}/api/0/{path}'
        return self.fetch(url + ('?' + urllib.parse.urlencode(query) if query else ''), self.token())

    def poll(self, store):
        org, project = self.config['org'], self.config['project']
        issues = self.api(f'projects/{org}/{project}/issues/', query=self.config.get('query', 'is:unresolved'),
                          statsPeriod=self.config.get('period', '14d'), sort='freq', limit=self.config.get('limit', 25))
        minimum = self.config.get('min-events', 1)
        for issue in issues:
            if int(issue.get('count') or 0) >= minimum:
                self.ingest(store, issue)
        return len(issues)

    @staticmethod
    def signal(issue):
        return {
            'issue': str(issue['id']), 'shortId': issue.get('shortId'), 'url': issue.get('permalink'),
            'title': issue.get('title'), 'culprit': issue.get('culprit'), 'level': issue.get('level'),
            'substatus': issue.get('substatus'), 'events': int(issue.get('count') or 0), 'users': int(issue.get('userCount') or 0),
            'firstSeen': issue.get('firstSeen'), 'lastSeen': issue.get('lastSeen'),
            'firstRelease': ((issue.get('firstRelease') or {}).get('shortVersion') or (issue.get('firstRelease') or {}).get('version')),
        }

    def ingest(self, store, issue):
        signal = self.signal(issue)

        def create():
            return {'source': 'sentry', 'title': f"{signal['shortId']}: {signal['title']}"[:200], 'signal': signal}

        def update(item):
            previous = item.get('signal', {})
            if {key: previous.get(key) for key in signal} == signal:
                return False
            item['signal'] = signal
            reason = reopen_reason(item, signal)
            if reason:
                item['state'] = 'new'
                item.pop('triage', None)
                log(item, 'reopened', reason)
            return True

        return store.upsert(f'sentry:{signal["issue"]}', create, update)

    def details(self, item):
        """The newest event's stack and tags, fetched fresh for triage and never stored with the item."""
        org = self.config['org']
        event = self.api(f'organizations/{org}/issues/{item["signal"]["issue"]}/events/latest/')
        return format_event(event)


def reopen_reason(item, signal):
    """A closed crash comes back only on real news: Sentry calls it regressed after the decision, or its events doubled."""
    if item.get('state') not in CLOSED:
        return None
    decided = item.get('decision') or {}
    decided_at = parse_time(decided.get('at') or item.get('updatedAt') or '')
    last_seen = parse_time(signal.get('lastSeen') or '')
    if signal.get('substatus') == 'regressed' and decided_at and last_seen and last_seen > decided_at:
        return 'Sentry marked it regressed after it was closed'
    before = int(decided.get('events') or 0)
    if before and signal['events'] >= 2 * before and signal['events'] - before >= 10:
        return f'Events grew from {before} to {signal["events"]} after it was closed'
    return None


def frames_text(frames):
    chosen = [frame for frame in frames if frame.get('inApp')] or frames
    lines = []
    for frame in chosen[-FRAME_LIMIT:][::-1]:
        place = frame.get('filename') or frame.get('absPath') or frame.get('module') or '?'
        line = f":{frame['lineNo']}" if frame.get('lineNo') else ''
        package = f" [{Path(frame['package']).name}]" if frame.get('package') else ''
        lines.append(f"  {frame.get('function') or '?'} ({place}{line}){package}")
    return '\n'.join(lines)


def format_event(event):
    parts = []
    tags = {tag.get('key'): tag.get('value') for tag in event.get('tags') or []}
    interesting = ('release', 'environment', 'os', 'os.name', 'device', 'device.family', 'level', 'handled', 'mechanism')
    parts.append('Tags: ' + ', '.join(f'{key}={tags[key]}' for key in interesting if tags.get(key)))
    for entry in event.get('entries') or []:
        data = entry.get('data') or {}
        if entry.get('type') == 'exception':
            for value in data.get('values') or []:
                parts.append(f"Exception {value.get('type')}: {value.get('value')}")
                parts.append(frames_text(((value.get('stacktrace') or {}).get('frames')) or []))
        elif entry.get('type') == 'threads':
            for thread in data.get('values') or []:
                if thread.get('crashed') or thread.get('current'):
                    parts.append(f"Thread {thread.get('name') or thread.get('id')} (crashed={bool(thread.get('crashed'))}):")
                    parts.append(frames_text(((thread.get('stacktrace') or {}).get('frames')) or []))
        elif entry.get('type') == 'breadcrumbs':
            crumbs = (data.get('values') or [])[-15:]
            parts.append('Last breadcrumbs:\n' + '\n'.join(
                f"  {crumb.get('timestamp', '')} {crumb.get('category', '')}: {str(crumb.get('message') or crumb.get('data') or '')[:200]}"
                for crumb in crumbs))
    return '\n'.join(part for part in parts if part)[:40_000]


def transcript(meta):
    """Superwhisper keeps word-level segments; consecutive ones from one speaker become one turn. The mic is the Mac's owner."""
    speakers = {speaker.get('number'): speaker for speaker in meta.get('speakers') or []}

    def label(number):
        speaker = speakers.get(number) or {}
        name = speaker.get('name') or f'Speaker {number}'
        return f'{name} (me)' if speaker.get('channel') == 'mic' else name

    turns, current, words = [], None, []
    for segment in meta.get('segments') or []:
        speaker = segment.get('speaker', current)
        if speaker != current and words:
            turns.append(f'{label(current)}: ' + ' '.join(' '.join(words).split()))
            words = []
        current = speaker
        words.append(segment.get('text') or '')
    if words:
        turns.append(f'{label(current)}: ' + ' '.join(' '.join(words).split()))
    text = '\n'.join(turns) or meta.get('result') or meta.get('rawResult') or ''
    return text[:TRANSCRIPT_LIMIT]


class SuperwhisperSource:
    name = 'superwhisper'

    def __init__(self, config, clock=time.time):
        self.config = config
        self.clock = clock
        self.recordings = Path(os.path.expanduser(config.get('recordings', '~/Documents/superwhisper/recordings')))

    def poll(self, store):
        """Finds finished meeting recordings newer than the cutoff fixed at the first poll; dictation is ignored."""
        state = store.record('meetings')
        cutoff = state.get('cutoff')
        if cutoff is None:
            cutoff = self.clock() - 86400 * self.config.get('since-days', 7)
            store.edit_record('meetings', lambda value: value.update(cutoff=cutoff, meetings=value.get('meetings', {})))
        known = state.get('meetings', {})
        found = 0
        for folder in self.recordings.iterdir() if self.recordings.is_dir() else []:
            meta_path = folder / 'meta.json'
            try:
                modified = meta_path.stat().st_mtime
            except OSError:
                continue
            if folder.name in known or modified < cutoff or self.clock() - modified < RECORDING_SETTLE_SECONDS:
                continue
            meta = read_json(meta_path, None)
            if not isinstance(meta, dict) or meta.get('kind') != 'meeting' or not (meta.get('segments') or meta.get('result')):
                continue
            meeting = {'status': 'pending', 'datetime': meta.get('datetime'), 'duration': meta.get('duration'),
                       'speakers': sorted({s.get('name') for s in meta.get('speakers') or [] if s.get('name')}), 'items': [], 'foundAt': now()}
            store.edit_record('meetings', lambda value: value.setdefault('meetings', {}).__setitem__(folder.name, meeting))
            found += 1
        return found

    def meeting_text(self, recording):
        meta = read_json(self.recordings / recording / 'meta.json', {})
        summary = (meta.get('llmResult') or '').strip()
        return (f"Recorded {meta.get('datetime')}, {round((meta.get('duration') or 0) / 60000)} minutes.\n"
                + (f'Superwhisper summary:\n{summary}\n\n' if summary else '') + 'Transcript:\n' + transcript(meta))

    @staticmethod
    def ingest(store, recording, meeting, action):
        def create():
            return {'source': 'superwhisper', 'title': action['title'][:200],
                    'signal': {'recording': recording, 'datetime': meeting.get('datetime'), 'quote': action.get('quote', '')[:1500],
                               'speaker': action.get('speaker'), 'owner': action.get('owner'), 'mine': bool(action.get('mine')),
                               'detail': action.get('detail', '')[:3000]}}
        return store.upsert(f'superwhisper:{recording}:{slug(action["title"])}', create, lambda item: False)


def manual_item(store, title, text, clock=time.time):
    fingerprint = f'manual:{slug(title)}:{int(clock() * 1000)}'
    return store.upsert(fingerprint, lambda: {'source': 'manual', 'title': title[:200], 'signal': {'detail': text[:20_000]}},
                        lambda item: False)


class GitLabSource:
    """Work items another team marks with a label once its side is published, such as a backend contract that is live."""
    name = 'gitlab'
    # News sends these back to research; an item an agent or a review holds only notes it.
    WAITING = ('new', 'triaging', 'needs-you', 'covered', 'ready', 'elsewhere')
    # An item nobody works on yet: closing the work item ends it, and withdrawing it holds it back.
    IDLE = (*WAITING, 'split', 'snoozed', 'failed')
    HELD_UNTIL = 10 ** 11

    def __init__(self, config, api=None):
        self.config = config
        self.base = config.get('url', 'https://gitlab.com').rstrip('/')
        self.api = api or self.glab
        self.username = None

    def glab(self, path):
        """glab keeps and refreshes its own token, so the inbox never holds one."""
        cli = self.config.get('cli') or shutil.which('glab')
        if not cli:
            raise ValueError('glab CLI not found; install it and run glab auth login')
        result = subprocess.run([cli, 'api', '--hostname', urllib.parse.urlsplit(self.base).netloc, path], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=HTTP_TIMEOUT)
        if result.returncode:
            raise ValueError(f"glab api failed: {(result.stderr or result.stdout).strip()[:300] or 'no output'}")
        return json.loads(result.stdout)

    def project(self, path, **query):
        project = urllib.parse.quote(self.config['project'], safe='')
        return self.api(f'projects/{project}/{path}?{urllib.parse.urlencode(query)}')

    def me(self):
        self.username = self.username or self.api('user')['username']
        return self.username

    def poll(self, store):
        """Reads closed items too, so work finished in GitLab leaves the inbox."""
        issues = self.project('issues', labels=','.join(self.config['labels']), order_by='updated_at', sort='desc',
                              per_page=self.config.get('limit', 50))
        issues += self.unlisted(store, issues)
        for issue in issues:
            self.ingest(store, issue)
        return sum(issue['state'] == 'opened' and self.published(issue) for issue in issues)

    def published(self, issue):
        labels = set(issue.get('labels') or [])
        return labels >= set(self.config['labels']) and not labels & set(self.config.get('skip-labels', []))

    def unlisted(self, store, issues):
        """Work items that could still start but dropped out of the poll, such as one that lost its label."""
        found = {issue['iid'] for issue in issues}
        missing = [item['signal']['iid'] for item in store.items() if item['source'] == 'gitlab' and item['state'] in self.IDLE
                   and not self.held(item) and item['signal']['project'] == self.config['project'] and item['signal']['iid'] not in found]
        return self.api(f"projects/{urllib.parse.quote(self.config['project'], safe='')}/issues?"
                        + urllib.parse.urlencode([('iids[]', iid) for iid in missing[:100]] + [('per_page', 100)])) if missing else []

    @staticmethod
    def held(item):
        return (item.get('decision') or {}).get('kind') == 'withdrawn'

    def fingerprint(self, issue):
        return f"gitlab:{self.base}:{issue['project_id']}:{issue['iid']}"

    def ingest(self, store, issue):
        fingerprint = self.fingerprint(issue)
        known = store.get(item_id(fingerprint))
        if known is None and not (issue['state'] == 'opened' and self.published(issue)):
            return None
        if known and known['signal'].get('updatedAt') == issue['updated_at']:
            return known
        signal = self.signal(issue)
        return store.upsert(fingerprint, lambda: {'source': 'gitlab', 'title': issue['title'][:200], 'signal': signal},
                            lambda item: self.update(item, signal))

    def signal(self, issue):
        path = f"issues/{issue['iid']}"
        notes = self.project(f'{path}/notes', order_by='created_at', sort='desc', per_page=100)
        labels = self.project(f'{path}/resource_label_events', per_page=100)
        comments = [{'by': note['author']['username'], 'mine': note['author']['username'] == self.me(), 'at': note['created_at'],
                     'text': self.text(note['body'], issue)[:8000]} for note in notes if not note.get('system')]
        return {'project': self.config['project'], 'iid': issue['iid'], 'url': issue['web_url'], 'title': issue['title'],
                'author': issue['author']['username'], 'state': issue['state'], 'labels': issue.get('labels') or [],
                'publishedBy': self.config['labels'], 'updatedAt': issue['updated_at'],
                'description': self.text(issue.get('description'), issue)[:DESCRIPTION_LIMIT],
                'comments': comments[:COMMENT_LIMIT][::-1], 'news': self.news(notes, labels)}

    def text(self, body, issue):
        """GitLab writes uploads relative to the project and sizes images with attributes that only it understands."""
        body = re.sub(r'\]\(/uploads/', f"]({self.base}/-/project/{issue['project_id']}/uploads/", str(body or ''))
        return re.sub(r'(!\[[^\]]*\]\([^)\s]+\))\{[^}\n]*\}', r'\1', body)

    def news(self, notes, label_events):
        """The newest thing someone else did: the person's own comments and edits are never news to them."""
        published, skipped = set(self.config['labels']), set(self.config.get('skip-labels', []))
        found = []
        for note in notes:
            if not note.get('system'):
                found.append((note, note['author'], 'commented'))
            elif note['body'].startswith('changed the description'):
                found.append((note, note['author'], 'changed the description'))
        for event in label_events:
            name = (event.get('label') or {}).get('name')
            if name in (published if event['action'] == 'add' else skipped):
                found.append((event, event['user'], f"{'added' if event['action'] == 'add' else 'removed'} {name}"))
        found = [{'at': entry['created_at'], 'text': f"{author['username']} {what}"} for entry, author, what in found
                 if author['username'] != self.me()]
        return max(found, key=lambda entry: entry['at'], default=None)

    def update(self, item, signal):
        previous = item['signal']
        item.update(signal=signal, title=signal['title'][:200])
        state = item['state']
        if signal['state'] != 'opened':
            if previous['state'] == 'opened' and state in self.IDLE and not item.get('kickoff'):
                item.update(state='done', decision={'kind': 'done', 'at': now(), 'previous': state})
                log(item, 'done', 'closed in GitLab')
            return True
        if not self.published(signal):
            if state in self.IDLE and not self.held(item) and not item.get('kickoff'):
                item.update(state='snoozed', decision={'kind': 'withdrawn', 'until': self.HELD_UNTIL, 'at': now(), 'previous': state})
                log(item, 'held back', f"GitLab labels are now {', '.join(signal['labels']) or 'none'}")
            return True
        if self.held(item):
            item.update(state='new')
            item.pop('decision')
            log(item, 'published again', (signal['news'] or {}).get('text', ''))
            return True
        news, before = signal['news'], previous.get('news') or {}
        reason = ('It was reopened in GitLab' if previous['state'] != 'opened' and state in CLOSED
                  else news['text'] if news and news['at'] > before.get('at', '') else None)
        if not reason:
            return True
        if state in (*CLOSED, *self.WAITING):
            item['state'] = 'new'
            item.pop('decision', None)
            if state in CLOSED:
                item.pop('triage', None)
        log(item, 'reopened' if state in CLOSED else 'news from GitLab', reason)
        return True


def recent(stamp, hours):
    parsed = parse_time(stamp or '')
    return bool(parsed and datetime.now(timezone.utc) - parsed < timedelta(hours=hours))
