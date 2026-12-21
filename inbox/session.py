"""What a started item's session said and made. The conversation comes from each run's own prompt and stream-json log,
so it needs nothing from the agent CLI's private files. Attachments are the documents the session made for the person:
every file in the item's attachments folder, and the documents it wrote outside the repository's checkouts. Both are
read from disk on every request, so the page shows each file as it is now, not as it was first written."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading

# Documents a session writes for people rather than for the build. Scripts and notes such as a review description are
# left out: they sit beside the documents in scratch folders and would bury them.
DOCUMENT_KINDS = {'.md': 'markdown', '.markdown': 'markdown', '.html': 'text', '.htm': 'text', '.proto': 'text', '.csv': 'text',
                  '.mmd': 'text', '.pdf': 'pdf', '.png': 'image', '.jpg': 'image', '.jpeg': 'image', '.gif': 'image', '.webp': 'image',
                  '.svg': 'image'}
MEDIA_TYPES = {'pdf': 'application/pdf', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
               '.webp': 'image/webp', '.svg': 'image/svg+xml'}
WRITING_TOOLS = ('Write', 'Edit', 'MultiEdit', 'NotebookEdit')
TEXT_LIMIT = 200_000
FILE_LIMIT = 20_000_000
FOLDER_LIMIT = 50
PROMPT_LIMIT = 20_000

_cache = {}
_cache_lock = threading.Lock()


def attachments_folder(store, item_id):
    return store.root / 'attachments' / item_id


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec='seconds')


def tool_line(block):
    data = block.get('input') if isinstance(block.get('input'), dict) else {}
    detail = next((str(data[key]) for key in ('description', 'file_path', 'command', 'skill', 'url', 'pattern', 'query', 'prompt')
                   if data.get(key)), '')
    return {'name': str(block.get('name') or 'tool'), 'detail': detail.strip().split('\n')[0][:200]}


def parse_log(path):
    """The agent's own words in order, its tool calls grouped between them, the files it wrote and its final result.
    A subagent's messages stay inside its tool call, as they do in a session the person watches."""
    entries, writes, result = [], [], None
    try:
        handle = open(path, errors='replace')
    except OSError:
        return entries, writes, result
    with handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get('type') == 'result':
                result = event
            if event.get('type') != 'assistant':
                continue
            nested = bool(event.get('parent_tool_use_id'))
            for block in (event.get('message') or {}).get('content') or []:
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'tool_use' and block.get('name') in WRITING_TOOLS and isinstance(block.get('input'), dict):
                    target = block['input'].get('file_path') or block['input'].get('notebook_path')
                    if target:
                        content = block['input'].get('content') if block['name'] == 'Write' else None
                        writes.append((str(target), content if isinstance(content, str) else None))
                if nested:
                    continue
                if block.get('type') == 'text' and str(block.get('text', '')).strip():
                    entries.append({'kind': 'text', 'text': str(block['text'])[:40_000]})
                elif block.get('type') == 'tool_use':
                    if not entries or entries[-1]['kind'] != 'tools':
                        entries.append({'kind': 'tools', 'calls': []})
                    entries[-1]['calls'].append(tool_line(block))
    return entries, writes, result


def read_log(path):
    """A log is parsed again only when it grew or changed, so a page polling a long build costs one stat per run."""
    try:
        info = Path(path).stat()
    except OSError:
        return [], [], None
    key = (info.st_mtime_ns, info.st_size)
    with _cache_lock:
        cached = _cache.get(str(path))
        if cached and cached[0] == key:
            return cached[1]
    parsed = parse_log(path)
    with _cache_lock:
        _cache[str(path)] = (key, parsed)
    return parsed


def runs(store, item_id):
    """An item's runs in the order they started: each one's prompt is written once, right before it launches."""
    logs = []
    for log in store.logs.glob(f'{item_id}-*.log'):
        prompt = log.with_suffix('.prompt')
        try:
            started = prompt.stat().st_mtime if prompt.exists() else log.stat().st_mtime
        except OSError:
            continue
        logs.append((started, log))
    return [log for _, log in sorted(logs)]


def phase_of(log, item_id):
    return log.stem[len(item_id) + 1:].rsplit('-', 1)[0]


def conversation(store, item):
    kickoff = item.get('kickoff') or {}
    turns = []
    for log in runs(store, item['id']):
        prompt_file = log.with_suffix('.prompt')
        try:
            prompt = prompt_file.read_text(errors='replace')[:PROMPT_LIMIT]
            started = prompt_file.stat().st_mtime
        except OSError:
            prompt, started = '', 0
        entries, _, result = read_log(log)
        final = str((result or {}).get('result') or '')
        # The result repeats the agent's last message; it's shown once, and on its own only when the run failed.
        if result and final.strip() and not any(entry['kind'] == 'text' and entry['text'].strip() == final.strip() for entry in entries[-2:]):
            entries = entries + [{'kind': 'error' if result.get('is_error') else 'text', 'text': final[:40_000]}]
        current = kickoff.get('log') == str(log)
        turns.append({'phase': phase_of(log, item['id']), 'at': stamp(started) if started else '', 'prompt': prompt, 'entries': entries,
                      'running': current and item.get('state') in ('planning', 'implementing', 'replying'),
                      'ended': result is not None, 'failed': bool(result and result.get('is_error'))})
    return turns


def in_folder(path, folder):
    """A regular file under the item's folder, never a link: a link could hand the page a file from anywhere."""
    try:
        relative = path.relative_to(folder)
    except ValueError:
        return False
    return (not any(part.startswith('.') for part in relative.parts) and not path.is_symlink() and path.is_file()
            and folder.resolve() in path.resolve().parents)


def inside(path, roots):
    return any(path == root or root in path.parents for root in roots)


def describe(path, source, saved=None):
    kind = DOCUMENT_KINDS.get(path.suffix.lower())
    entry = {'key': hashlib.sha256(str(path).encode()).hexdigest()[:16], 'name': path.name, 'path': str(path), 'source': source}
    try:
        info = path.stat()
    except OSError:
        info = None
    if info is None:
        # A file the session wrote and later removed is still worth reading: the copy it wrote stays in its log.
        return {**entry, 'kind': kind or 'text', 'missing': True, 'size': len(saved or ''), 'updatedAt': '',
                'text': saved[:TEXT_LIMIT] if saved is not None and kind in (None, 'markdown', 'text') else None}
    # The revision tells an edit apart within the same second, so neither the page nor its cached copy of an image
    # keeps an old file.
    entry.update(missing=False, size=info.st_size, updatedAt=stamp(info.st_mtime), revision=f'{info.st_mtime_ns}-{info.st_size}')
    if kind in ('image', 'pdf'):
        return {**entry, 'kind': kind, 'text': None}
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(TEXT_LIMIT + 1)
        text = raw[:TEXT_LIMIT].decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return {**entry, 'kind': 'file', 'text': None}
    return {**entry, 'kind': kind or 'text', 'text': text, 'truncated': len(raw) > TEXT_LIMIT}


def attachments(store, item, checkouts):
    """Files in the item's folder, then documents the session wrote outside every checkout and every hidden folder,
    such as a contract drafted in a scratch folder. Code it changed in a checkout belongs to the review, not here."""
    found = {}
    folder = attachments_folder(store, item['id'])
    if folder.is_dir() and not folder.is_symlink():
        for path in sorted(folder.rglob('*')):
            if len(found) < FOLDER_LIMIT and in_folder(path, folder):
                found[path] = ('folder', None)
    roots = [Path(root).resolve() for root in checkouts if root]
    for log in runs(store, item['id']):
        for target, content in read_log(log)[1]:
            path = Path(target).expanduser()
            if not path.is_absolute() or path.suffix.lower() not in DOCUMENT_KINDS:
                continue
            resolved = path.resolve()
            if any(part.startswith('.') for part in resolved.parts) or inside(resolved, roots):
                continue
            source, saved = found.get(resolved, ('conversation', None))
            found[resolved] = (source, content if content is not None else saved)
    return [describe(path, source, saved) for path, (source, saved) in found.items()]


def view(store, item, checkouts):
    data = {'conversation': conversation(store, item), 'attachments': attachments(store, item, checkouts),
            'folder': str(attachments_folder(store, item['id']))}
    data['version'] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
    return data


def attachment_file(store, item, key, checkouts):
    """Only a file the attachment list names can be read, by its key: the page never sends a path."""
    entry = next((entry for entry in attachments(store, item, checkouts) if entry['key'] == key and not entry['missing']), None)
    if entry is None:
        raise KeyError(key)
    path = Path(entry['path'])
    if entry['source'] == 'folder' and not in_folder(path, attachments_folder(store, item['id'])):
        raise KeyError(key)
    with open(path, 'rb') as handle:
        content = handle.read(FILE_LIMIT + 1)
    if len(content) > FILE_LIMIT:
        raise ValueError(f"{entry['name']} is larger than {FILE_LIMIT // 1_000_000} MB")
    media = MEDIA_TYPES.get(entry['kind']) or MEDIA_TYPES.get(path.suffix.lower()) or 'application/octet-stream'
    return content, media, entry['name']

