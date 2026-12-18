"""Sources turn what they read into inbox items. They only read: nothing here resolves, comments on or changes a source."""
import configparser
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import ssl
import time
import urllib.parse
import urllib.request

from store import CLOSED, log, now, parse_time, read_json, slug

HTTP_TIMEOUT = 20
# A recording still being written has a meta.json that changes; one this old is finished.
RECORDING_SETTLE_SECONDS = 60
TRANSCRIPT_LIMIT = 120_000
FRAME_LIMIT = 30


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


def recent(stamp, hours):
    parsed = parse_time(stamp or '')
    return bool(parsed and datetime.now(timezone.utc) - parsed < timedelta(hours=hours))
