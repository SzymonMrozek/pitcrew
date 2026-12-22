"""Durable inbox state: one JSON file per item, plus small records for sources, meetings and settings."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time

HISTORY_LIMIT = 100

# Where an item waits. Triage moves new items to needs-you, covered, ready, split or elsewhere; kickoff takes ready ones
# further. A split item stays put: each of its subtasks becomes an item of its own when the person starts it. An item is
# replying while its session answers a message from the person, and goes back to where it waited when the answer ends.
STATES = ('new', 'triaging', 'needs-you', 'covered', 'ready', 'split', 'elsewhere', 'planning', 'plan-ready', 'implementing', 'in-review',
          'replying', 'done', 'dismissed', 'snoozed', 'failed')
ACTIVE_KICKOFF = ('planning', 'implementing', 'replying')
CLOSED = ('done', 'dismissed')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def parse_time(stamp):
    try:
        parsed = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, value):
    """Readers never see a half-written file: the new content replaces the old one in a single rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False))
    os.replace(temporary, path)


def item_id(fingerprint):
    return hashlib.sha256(fingerprint.encode()).hexdigest()[:12]


def slug(text, limit=40):
    words = re.sub(r'[^a-z0-9]+', '-', str(text).lower()).strip('-')
    return words[:limit].rstrip('-') or 'task'


COMMENT_SECTIONS = ('source', 'research', 'score', 'plan', 'result', 'general')
RESEARCH_SECTIONS = ('source', 'research', 'score', 'general')
PLAN_SECTIONS = ('plan', 'general')
FIRST_PLAN_SECTIONS = ('source', 'research', 'score', 'plan', 'general')


def take_comments(item, sections, recipient, run):
    """The person's comments not yet sent, for one agent run: marked sent to that run, so the next one doesn't repeat them."""
    taken = [c for c in item.get('comments', []) if c.get('section') in sections and not c.get('sentAt')]
    for comment in taken:
        comment.update(sentAt=now(), sentTo=recipient, run=run)
    return taken


def release_comments(item, run):
    """A run that never answered didn't read its comments: the next run takes them again."""
    for comment in item.get('comments', []):
        if run and comment.get('run') == run:
            for key in ('sentAt', 'sentTo', 'run'):
                comment.pop(key, None)


def claim_comments(item, run, launched):
    for comment in item.get('comments', []):
        if comment.get('run') == run:
            comment['run'] = launched


def comment_notes(comments):
    labels = {'source': 'the original task', 'research': 'your research', 'score': 'the score', 'plan': 'your plan',
              'result': 'your result', 'general': 'the task'}
    return ''.join(f"\n- On {labels.get(c['section'], c['section'])}"
                   + (f' at "{c["quote"]}"' if c.get('quote') else '') + f": {c['text']}" for c in comments)


def log(item, event, detail=''):
    item.setdefault('history', []).append({'at': now(), 'event': event, 'detail': str(detail)[:1000]})
    del item['history'][:-HISTORY_LIMIT]


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.items_dir = self.root / 'items'
        self.logs = self.root / 'logs'
        self.lock = threading.RLock()
        # Counts on from the clock: a page still open from before a restart must never find its old number reached again.
        self.revision = time.time_ns() // 1_000_000
        self.items_dir.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        # The store holds the page token and meeting transcripts: only its owner may enter it, whatever the umask.
        self.root.chmod(0o700)

    def path(self, identifier):
        if not re.fullmatch(r'[0-9a-f]{12}', str(identifier)):
            raise KeyError(identifier)
        return self.items_dir / f'{identifier}.json'

    def items(self):
        with self.lock:
            items = (read_json(path, None) for path in self.items_dir.glob('*.json'))
            return sorted((item for item in items if isinstance(item, dict)), key=lambda item: item['createdAt'])

    def get(self, identifier):
        with self.lock:
            return read_json(self.path(identifier), None)

    def save(self, item):
        with self.lock:
            item['updatedAt'] = now()
            write_json(self.path(item['id']), item)
            self.revision += 1
            return item

    def edit(self, identifier, change):
        """Reads, changes and writes one item under the lock, so a poll and a click never lose each other's edits."""
        with self.lock:
            item = self.get(identifier)
            if item is None:
                raise KeyError(identifier)
            change(item)
            return self.save(item)

    def upsert(self, fingerprint, create, update):
        """One item per source fingerprint: seeing the same signal again updates it instead of adding another."""
        with self.lock:
            identifier = item_id(fingerprint)
            item = self.get(identifier)
            if item is None:
                item = {'state': 'new', **create(), 'id': identifier, 'fingerprint': fingerprint, 'createdAt': now()}
                log(item, 'created', item.get('source', ''))
            elif not update(item):
                return item
            return self.save(item)

    def record(self, name, default=None):
        with self.lock:
            return read_json(self.root / f'{name}.json', {} if default is None else default)

    def edit_record(self, name, change):
        with self.lock:
            value = self.record(name)
            change(value)
            write_json(self.root / f'{name}.json', value)
            self.revision += 1
            return value
