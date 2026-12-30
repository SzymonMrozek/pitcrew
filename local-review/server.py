#!/usr/bin/env python3
"""Local, persistent Git review. Python standard library only."""
import argparse
from contextlib import closing, contextmanager
import copy
import difflib
from datetime import datetime, timezone
import fcntl
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver
import ssl
from urllib.parse import parse_qs, quote, urlparse

# Bump with every local-review release tag, so launchers can order running servers.
RELEASE = '0.35.1'
ASSETS = Path(__file__).resolve().parent
AGENT_RUNTIME = ASSETS
# The Python files a merge or review delivery runs, copied into the runtime folder that outlives the launching worktree.
RUNTIME_SCRIPTS = ('server.py', 'agent.py', 'connector_gate.py')
GIT = 'git'
WEB_ASSETS = ('index.html', 'app.mjs', 'context.mjs', 'definitions.mjs', 'diff.mjs', 'highlight.mjs', 'modules.mjs', 'review-time.mjs', 'stats.mjs', 'summary.mjs', 'files.mjs', 'element-feedback.mjs', 'comment-cursor.svg', 'style.css', 'queue.html', 'queue.mjs', 'overview.html', 'overview.mjs', 'markdown.mjs', 'vendor/marked.mjs', 'vendor/mermaid.min.js')
DEFAULTS = {
    "hideLocalization": True, "hideTests": True, "hideViews": False, "hideManifests": True, "hideGenerated": True,
    "exclude": [], "imageScale": 70, "diffMode": "split",
    "rubric": "Score review importance from 0 to 1. Prioritize changes affecting business logic, correctness, security, data integrity, concurrency, and application performance. Significant UI changes affecting interactions, accessibility, or user behavior need attention. Pure view styling and navigation changes usually have low importance because lint covers much of them. Do not penalize a performance or business-logic fix just because it is in a view. Localization and unit tests have low review importance. Snapshot changes deserve visual review. Evaluate the actual diff, not only the filename.",
}
MAX_TEXT = 2_000_000
# QuickTime Player opens these containers; a demo must also carry a finished movie header.
DEMO_TYPES = ('.mov', '.mp4', '.m4v')
MAX_DEMO = 4_000_000_000
APPEARANCES = ('dark', 'light')
DEMO_CHECK_RESULTS = ('pass', 'fail')
# A fixed status bar keeps the clock, signal and battery from changing between recordings.
STATUS_BARS = ('fixed', 'live')
FIXED_STATUS_BAR = ('--time', '9:41', '--dataNetwork', 'wifi', '--wifiMode', 'active', '--wifiBars', '3', '--cellularMode', 'active',
                    '--cellularBars', '4', '--operatorName', '', '--batteryState', 'charged', '--batteryLevel', '100')
# Seconds [demos] verify may take before the recording is refused.
DEMO_VERIFY_TIMEOUT = 180
# A demo's app log keeps its last bytes beyond this; collecting it may take this many seconds.
MAX_DEMO_LOG = 5_000_000
DEMO_LOG_TIMEOUT = 60
# The content sizes `simctl ui <device> content_size` accepts, smallest first.
TEXT_SIZES = ('extra-small', 'small', 'medium', 'large', 'extra-large', 'extra-extra-large', 'extra-extra-extra-large',
              'accessibility-medium', 'accessibility-large', 'accessibility-extra-large', 'accessibility-extra-extra-large',
              'accessibility-extra-extra-extra-large')
# QuickTime and MPEG-4 share a container. Browsers report no QuickTime support, so H.264 movies are served as MPEG-4.
DEMO_MEDIA_TYPE = 'video/mp4'
MAX_RUN_DESTINATIONS = 100
FEEDBACK_CONTEXT_LIMIT = 20_000
# The page shows the end of a run's log; build output can be far longer.
MAX_RUN_LOG = 200_000
RUN_LOCK = threading.Lock()
MAX_SEARCH_RESULTS = 500
# Priority paths (for example module interfaces) sort near the top regardless of evaluation.
PRIORITY_SCORE = 95
# Data model types shape everything built on them, even when their diff looks like plain declarations.
MODEL_SCORE = 85
REVIEWER_PROVIDERS = ('claude', 'codex')
# Agents whose conversations can receive review feedback and approvals.
ORIGIN_PROVIDERS = ('claude', 'codex', 'antigravity')
CONVENTIONAL_TITLE = r'(feat|fix|chore|refactor|perf|test|docs|build|ci|style|revert)\([a-z0-9-]+\)!?: [^\r\n]{1,220}'
AGENT_LABELS = {'claude': 'Claude', 'codex': 'Codex', 'antigravity': 'Antigravity'}
ANTIGRAVITY_DATA_DIR = Path.home() / '.gemini' / 'antigravity'
# Session markers inherited from whichever agent started the review server.
AGENT_MARKERS = ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CODEX_APP_TOOLS_PIPE_PATH', 'CODEX_INTERNAL_ORIGINATOR_OVERRIDE',
                 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_CHILD_SESSION', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_PID',
                 'ANTIGRAVITY_AGENT', 'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_TRAJECTORY_ID')
# The only tools a Claude reviewer has: it reads the diff and the worktree. Even read-like Git commands can
# write (git diff --output), so it gets no shell; Codex reviews in its read-only sandbox instead.
AGENT_REVIEW_TOOLS = ('Read', 'Glob', 'Grep')
# The agent's change summary is data the Summary tab draws, so its text stays short and factual.
SUMMARY_LIMITS = {'headline': 120, 'text': 160, 'changes': 12, 'files': 8, 'nodes': 20, 'edges': 40, 'label': 40, 'note': 60, 'edge': 24, 'focus': 5,
                  'since': 200, 'scope': 6, 'rules': 8, 'rule': 120, 'tests': 5, 'flows': 2, 'mermaid': 4000, 'interface': 4, 'snippets': 3,
                  'excerpt': 40, 'device': 5, 'rest': 12}
SUMMARY_CHANGE_KINDS = ('added', 'changed', 'removed', 'fixed')
# What the person asked for, what the agent added on its own, what it removed or changed that already existed, and what it left for later.
SUMMARY_SCOPE_KINDS = ('asked', 'extra', 'removed', 'deferred')
# Who decided a behavior rule; the page flags rules the agent decided without being asked.
SUMMARY_RULE_SOURCES = ('request', 'design', 'existing', 'agent')
# Diagram types the Summary tab draws. Mermaid renders them with securityLevel strict.
SUMMARY_MERMAID_TYPES = ('flowchart', 'graph', 'sequenceDiagram', 'stateDiagram', 'stateDiagram-v2', 'classDiagram')
SUMMARY_NODE_KINDS = ('module', 'type', 'protocol', 'view', 'service', 'data', 'external')
SUMMARY_STATUSES = ('added', 'changed', 'removed', 'unchanged')
# Prose only: words that carry no fact. Code in backticks and node labels name real things and are never checked.
SUMMARY_FILLER = re.compile(r'\b(seamless(ly)?|robust(ly|ness)?|comprehensive(ly)?|streamlin\w*|holistic\w*|cutting-edge|'
                            r'best-in-class|world-class|state-of-the-art|delv(e|es|ing)|empower\w*|game-?chang\w*)\b', re.I)
MODULE_GRAPH_TIMEOUT = 120
AGENT_REVIEW_TIMEOUT = 1200
# Strict, so Codex accepts it as an output schema: every property required, no extras.
AGENT_REVIEW_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['summary', 'findings'],
    'properties': {
        'summary': {'type': 'string'},
        'findings': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['path', 'line', 'endLine', 'severity', 'category', 'text'],
            'properties': {
                'path': {'type': 'string'},
                'line': {'type': ['integer', 'null']},
                'endLine': {'type': ['integer', 'null']},
                'severity': {'type': 'string', 'enum': ['important', 'nit']},
                'category': {'type': 'string', 'enum': ['bugs', 'security', 'compliance']},
                'text': {'type': 'string'},
            }}},
    }}
AGENT_REVIEW_DEFAULT_INSTRUCTIONS = '''Review in three passes and tag each finding with its pass:
- bugs: logic errors, unhandled failures, races, broken edge cases and regressions in behavior.
- security: injection, missing authentication or authorization, secrets or personal data in logs, unsafe storage.
- compliance: the change does not do what the request asked, or breaks the repository's documented conventions.
Important is for behavior, data, security or policy breaks. Everything else is a nit.
Skip formatting and anything the repository's linters and tests already enforce.'''
CONFIG_PATH = '.config/local-review.toml'
# Repository settings; .config/local-review.toml overrides any of them. Path patterns are Python
# regular expressions searched case-insensitively, except modules, which the browser evaluates.
CONFIG = {
    # Names the state directory in the Git common directory, the private ref namespace and the
    # <NAME>_HANDOFF / <NAME>_QUEUE_PID environment variables.
    'name': 'local-review',
    # Brand word shown before "review" in the page header and browser tab.
    'title': 'Local',
    # How people and agents invoke this CLI; merge agents receive commands built from it.
    'launcher': '',
    'files': {
        'snapshot': [r'(^|/)__snapshots__/'],
        'image': [r'\.(png|jpe?g|webp)$'],
        'asset-metadata': [r'(^|/)[^/]+\.xcassets/(?:[^./]+/)*(?:[^/]+\.(?:imageset|appiconset)/)?Contents\.json$'],
        'localization': [r'\.lproj/', r'\.(strings|stringsdict|xcstrings)$', r'/generated/strings', r'(^|/)l10n\.swift$'],
        # Protocol Buffers and gRPC output (review the .proto change instead) and the Mix lockfile.
        'generated': [r'\.(pb|grpc)\.swift$', r'\.pb(\.gw)?\.go$', r'_pb2(_grpc)?\.pyi?$', r'\.pb\.(h|cc)$',
                      r'\.pbobjc\.[hm]$', r'\.pb(json|enum|server)?\.dart$', r'_pb\.(js|d\.ts)$', r'(^|/)mix\.lock$'],
        'manifest': [r'(^|/)Project\.swift$', r'(^|/)mix\.exs$'],
        'test': [r'tests\.swift$', r'(^|/)tests?/', r'\.test\.mjs$', r'(^|/)test[_-][^/]*$', r'_test\.exs$'],
        'view': [r'(^|/)(views|navigation)/', r'(view|coordinator|router)\.swift$'],
        # Code on these paths is a data model and never scores below MODEL_SCORE.
        'model': [r'(^|/)(models?|entities|dto)/', r'(model|content|state|entity|dto)\.(swift|kt|java|ts|py|go|rs)$'],
        # Fallback scores rank code paths matching this higher while no evaluator is available.
        'important': r'interactor|service|repository|resource|provider|stream|cache|auth',
    },
    # [{pattern, label}]: code changes on matching paths never score below PRIORITY_SCORE.
    # Ecto migrations change production data.
    'priority': [{'pattern': r'(^|/)priv/repo/migrations/', 'label': 'Migration'}],
    # [{pattern}]: JavaScript regular expressions with named groups name, and optionally group and target.
    'modules': [],
    'simulator': {'metadata': '.worktree-simulator/simulator.env',
                  'udid-key': 'WORKTREE_SIMULATOR_UDID', 'name-key': 'WORKTREE_SIMULATOR_NAME'},
    'merge': {
        # {target} is replaced with the merge target branch.
        'command': ['wt', 'merge', '{target}', '--no-commit', '--no-rebase'],
        # [{paths, command}]: run before committing when any changed path matches.
        'checks': [],
        # Content preparation (for example formatting), before freezing and checking it.
        'prepare': [],
        # Project rules appended to the merge agent's instructions.
        'instructions': '',
        # Seconds a Codex conversation may take to inspect its delivered approval before the queue moves on; 0 waits.
        'pickup-timeout': 600,
        # How many approvals agents prepare at the same time; the others wait for one to be ready to merge or to stop.
        'parallel': 3,
        # Seconds a stopped merge may sit before its agent, which has not noticed, is told; 0 never tells it.
        'stalled-after': 300,
        # Says whether a commit on main may be pushed, for checks that run after merges; {commit} is that commit. Exit
        # status 0 passed, 75 not finished yet, anything else failed; what it prints is shown on the queue page.
        'target-check': [],
        # Up to max waiting approvals are stacked onto the target and validated once by command, where {commit} is the
        # stacked commit and {target} the merge target. A member whose final commit has the tree validated for it merges
        # with env added, where {batch} is the batch ID. max 1 turns batching off.
        'batch': {'max': 1, 'command': [], 'env': {}},
    },
    # Project rules appended to the request that asks the agent to discard its branch and remove what it created.
    'discard': {'instructions': ''},
    # Changes on these paths alter what people see in the app, so the review expects a demo recording.
    # Simulator recordings switch the device to this appearance, dark or light, and restore it afterwards.
    # status-bar "fixed" shows 9:41, full signal and battery while recording; text-size sets a content size
    # such as "accessibility-large" for the recording, and "" leaves the device's own.
    # verify runs in the worktree before each recording, with {udid} replaced by the simulator's; a non-zero exit
    # refuses the recording, and the last line it prints describes what it verified.
    # log is a unified logging predicate: --stop-demo saves the simulator's matching log for the recording next to it.
    'demos': {'paths': [], 'appearance': 'dark', 'status-bar': 'live', 'text-size': '', 'verify': [], 'log': ''},
    # Run builds and launches the app from the review page. destinations prints a JSON array of
    # {id, name, kind, detail}; command runs in the worktree with {destination} replaced by the chosen id.
    'run': {'destinations': [], 'command': []},
    # --agent-review hands the diff to a fresh, read-only reviewer agent before the person sees it.
    # reviewer is "opposite" (the other provider than the change's author, Claude for Antigravity), "claude" or "codex";
    # instructions is the repository's review policy, relative to its root; nits caps minor findings.
    'agent-review': {'reviewer': 'opposite', 'instructions': 'REVIEW.md', 'nits': 5},
    # The Summary tab diffs the module graph when a scope changes a file matching manifests. command runs
    # once per side with {root} replaced by a directory holding that side's manifests at their paths, and
    # prints {"nodes": [{id, module?, group?}], "edges": [{from, to}]}.
    'module-graph': {'manifests': [], 'command': []},
}


IGNORED_SETTINGS = set()


def owns_config(root):
    """Whether this copy of the tool is the one checked out in root, the build its configuration was written for.

    The shared server serves every worktree with the build that launched it, and merge workers run a copy
    stored in the Git common directory, so either can read settings that a newer build added."""
    try:
        return '.git' not in ASSETS.relative_to(Path(root).resolve()).parts
    except ValueError:
        return False


def load_config(root, strict=None):
    """Merge the repository configuration over the defaults; a removed worktree keeps the defaults.

    Unknown settings are typos for the build that owns the configuration, and settings from a newer
    build for any other; those are skipped with a warning so an older build keeps working."""
    config = json.loads(json.dumps(CONFIG))
    path = Path(os.environ.get('LOCAL_REVIEW_CONFIG') or Path(root) / CONFIG_PATH)
    try:
        with path.open('rb') as file:
            custom = tomllib.load(file)
    except FileNotFoundError:
        return config
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f'Invalid {path}: {error}')
    strict = owns_config(root) if strict is None else strict
    unknown = []
    for key, value in custom.items():
        if key not in config:
            unknown.append(key)
            continue
        if isinstance(config[key], dict):
            if not isinstance(value, dict):
                raise ValueError(f'[{key}] in {path} must be a table')
            unknown += [f'{key}.{name}' for name in value if name not in config[key]]
            config[key].update({name: setting for name, setting in value.items() if name in config[key]})
        else:
            config[key] = value
    if unknown and strict:
        raise ValueError(f'Unknown setting {", ".join(map(repr, unknown))} in {path}')
    if unknown and (ignored := (str(path.resolve()), *unknown)) not in IGNORED_SETTINGS:
        IGNORED_SETTINGS.add(ignored)
        print(f'Ignoring settings this build does not know, {", ".join(unknown)}, in {path}', file=sys.stderr)
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,40}', config['name']):
        raise ValueError(f'name in {path} must be lowercase letters, digits and dashes')
    for kind, patterns in config['files'].items():
        for pattern in [patterns] if isinstance(patterns, str) else patterns:
            re.compile(pattern)
    for item in config['priority']:
        re.compile(item['pattern'])
    batch = config['merge']['batch'] = {**CONFIG['merge']['batch'], **config['merge']['batch']}
    if set(batch) - set(CONFIG['merge']['batch']):
        raise ValueError(f'Unknown [merge.batch] setting in {path}')
    if type(batch['max']) is not int or batch['max'] < 1:
        raise ValueError(f'[merge.batch] max in {path} must be a positive integer')
    if not isinstance(batch['command'], list) or not all(isinstance(arg, str) for arg in batch['command']):
        raise ValueError(f'[merge.batch] command in {path} must be a list of strings')
    if batch['max'] > 1 and not any('{commit}' in arg for arg in batch['command']):
        raise ValueError(f'[merge.batch] in {path} needs a command that uses {{commit}} when max is above 1')
    if not isinstance(batch['env'], dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in batch['env'].items()):
        raise ValueError(f'[merge.batch] env in {path} must map names to strings')
    if type(config['merge']['pickup-timeout']) is not int or config['merge']['pickup-timeout'] < 0:
        raise ValueError(f'[merge] pickup-timeout in {path} must be a non-negative number of seconds')
    if type(config['merge']['parallel']) is not int or config['merge']['parallel'] < 1:
        raise ValueError(f'[merge] parallel in {path} must be a positive integer')
    if type(config['merge']['stalled-after']) is not int or config['merge']['stalled-after'] < 0:
        raise ValueError(f'[merge] stalled-after in {path} must be a non-negative number of seconds')
    target_check = config['merge']['target-check']
    if not isinstance(target_check, list) or not all(isinstance(arg, str) for arg in target_check):
        raise ValueError(f'[merge] target-check in {path} must be a list of strings')
    if target_check and not any('{commit}' in arg for arg in target_check):
        raise ValueError(f'[merge] target-check in {path} needs a command that uses {{commit}}')
    for check in [*config['merge']['prepare'], *config['merge']['checks']]:
        if not check.get('command') or not all(isinstance(arg, str) for arg in check['command']):
            raise ValueError(f'Each merge check in {path} needs a command list')
        for pattern in check.get('paths', []):
            re.compile(pattern)
    if not isinstance(config['discard']['instructions'], str):
        raise ValueError(f'[discard] instructions in {path} must be a string')
    for pattern in config['demos']['paths']:
        re.compile(pattern)
    if config['demos']['appearance'] not in APPEARANCES:
        raise ValueError(f'[demos] appearance in {path} must be dark or light')
    if config['demos']['status-bar'] not in STATUS_BARS:
        raise ValueError(f'[demos] status-bar in {path} must be fixed or live')
    if config['demos']['text-size'] not in ('', *TEXT_SIZES):
        raise ValueError(f'[demos] text-size in {path} must be empty or one of {", ".join(TEXT_SIZES)}')
    if not isinstance(config['demos']['verify'], list) or not all(isinstance(arg, str) for arg in config['demos']['verify']):
        raise ValueError(f'[demos] verify in {path} must be a list of strings')
    if not isinstance(config['demos']['log'], str):
        raise ValueError(f'[demos] log in {path} must be a log predicate string')
    run = config['run']
    for key in ('destinations', 'command'):
        if not isinstance(run[key], list) or not all(isinstance(arg, str) for arg in run[key]):
            raise ValueError(f'[run] {key} in {path} must be a list of strings')
    if bool(run['destinations']) != bool(run['command']) or (run['command'] and not any('{destination}' in arg for arg in run['command'])):
        raise ValueError(f'[run] in {path} needs both destinations and a command that uses {{destination}}')
    graph = config['module-graph']
    for key in ('manifests', 'command'):
        if not isinstance(graph[key], list) or not all(isinstance(arg, str) for arg in graph[key]):
            raise ValueError(f'[module-graph] {key} in {path} must be a list of strings')
    if bool(graph['manifests']) != bool(graph['command']) or (graph['command'] and not any('{root}' in arg for arg in graph['command'])):
        raise ValueError(f'[module-graph] in {path} needs both manifests and a command that uses {{root}}')
    for pattern in graph['manifests']:
        re.compile(pattern)
    agent_review = config['agent-review']
    if agent_review['reviewer'] not in REVIEWER_PROVIDERS + ('opposite',):
        raise ValueError(f'[agent-review] reviewer in {path} must be opposite, claude or codex')
    if not isinstance(agent_review['instructions'], str) or type(agent_review['nits']) is not int or agent_review['nits'] < 0:
        raise ValueError(f'[agent-review] in {path} needs an instructions path and a non-negative nits count')
    return config


def unsent_replies(comment):
    """The person's replies in a comment's thread that no handoff has delivered yet."""
    return [reply for reply in comment.get('replies') or [] if reply.get('author') == 'person' and not reply.get('sentAt')]


def agent_answered(comment):
    return any(reply.get('author') != 'person' for reply in comment.get('replies') or [])


def sendable(comment):
    """A person's unresolved comment not yet sent, or any comment with a reply of theirs not yet sent. The authoring agent
    already answered agent review findings, so those go back only with a reply; an answer that arrives later never hides it."""
    return bool(unsent_replies(comment)) or (not comment['resolved'] and not comment.get('sentAt')
                                             and (comment.get('author') or {}).get('kind') != 'agent-review')


def reviewable(files):
    """Paths a reviewer agent reads: text changes, without generated code."""
    return [f['path'] for f in files if f['kind'] != 'generated' and not f['binary'] and not f['limited']]


def parse_agent_review(text, provider):
    """A reviewer's report from its CLI output: Claude wraps it in a result event, Codex writes it alone."""
    def decode(raw):
        raw = raw.strip()
        start, end = raw.find('{'), raw.rfind('}')
        return json.loads(raw[start:end + 1]) if start >= 0 and end > start else None
    try:
        report = json.loads(text)
        if provider == 'claude':
            report = report.get('structured_output') or decode(report.get('result') or '')
    except (ValueError, AttributeError) as error:
        raise ValueError(f'The reviewer did not return JSON: {error}') from error
    if not isinstance(report, dict) or not isinstance(report.get('summary'), str) or not isinstance(report.get('findings'), list):
        raise ValueError('The reviewer report has no summary and findings')
    nullable_int = lambda value: value is None or type(value) is int
    report['findings'] = [f for f in report['findings'] if isinstance(f, dict) and isinstance(f.get('path'), str) and isinstance(f.get('text'), str)
                          and f.get('severity') in ('important', 'nit') and f.get('category') in ('bugs', 'security', 'compliance')
                          and nullable_int(f.get('line')) and nullable_int(f.get('endLine'))]
    return report


def env_prefix(name):
    return re.sub(r'[^A-Z0-9]', '_', name.upper())


def clean_env():
    env = dict(os.environ)
    for name in AGENT_MARKERS:
        env.pop(name, None)
    return env


def valid_feedback_context(context):
    if not isinstance(context, dict) or len(json.dumps(context, ensure_ascii=False)) > FEEDBACK_CONTEXT_LIMIT:
        return False
    path, content = context.get('componentPath', []), context.get('content')
    return (isinstance(path, list) and all(isinstance(name, str) for name in path)
            and all(isinstance(context.get(key), (str, type(None))) for key in ('tab', 'dialog'))
            and context.get('subject') in (None, 'content', 'interface')
            and (content is None or isinstance(content, dict) and all(isinstance(content.get(key), str) for key in ('source', 'field', 'quote'))))


def feedback_report(entry):
    lines = [f"{entry['id']}  {entry['status']:<11}  {entry['createdAt'][:10]}  {entry.get('path') or '-'}", f"    {entry['text']}"]
    if context := entry.get('context'):
        where = ' › '.join(filter(None, [context.get('tab'), context.get('dialog'), *context.get('componentPath', [])]))
        lines.append(f"    About: {context.get('subject') or 'interface'}")
        if content := context.get('content'):
            lines.append(f"    Content: {content['source']} {content['field']}: {content['quote']}")
        lines += [f'    Where: {where}', f"    Seen on: {entry.get('branch') or 'detached HEAD'}, release {entry.get('release')}",
                  f'    Context: {json.dumps(context, ensure_ascii=False)}']
    return '\n'.join(lines)


def launcher(config):
    return config['launcher'] or shlex.join([Path(sys.executable).name, str(ASSETS / 'server.py')])
# Type declarations that jump-to-definition can open; nested types are indexed by their own name.
SWIFT_DECLARATION = re.compile(r'^\s*(?:@[\w.]+(?:\([^)]*\))?\s+)*(?:(?:public|private|fileprivate|internal|open|package|final|indirect|nonisolated|static|(?:public|private|fileprivate|internal|package)\(set\))\s+)*(class|struct|enum|protocol|actor|typealias)\s+([A-Z]\w*)')
ELIXIR_MODULE = re.compile(r'\s*(defmodule|defprotocol|defimpl)\s+([A-Z][\w.]*)(?:\s*,\s*for:\s*([A-Z][\w.]*))?')
ELIXIR_FUNCTION = re.compile(r'\s*(defp?|defmacrop?|defguardp?|defdelegate)\s+([a-z_]\w*[?!]?)')
ELIXIR_PRIVATE = ('defp', 'defmacrop', 'defguardp')


class SwiftNavigation:
    """Type declarations for jump-to-definition, and calls by method name; nested types are indexed by their own name."""
    paths = ('*.swift',)
    name = re.compile(r'[A-Z]\w{0,200}')
    caller = re.compile(r'[A-Za-z_]\w{0,200}')

    def index(self, grep):
        index = {}
        for path, number, text in grep(r'(class|struct|enum|protocol|actor|typealias)[[:space:]]+[A-Z]', *self.paths):
            if match := SWIFT_DECLARATION.match(text):
                index.setdefault(match[2], []).append({'path': path, 'line': number, 'kind': match[1]})
        return index

    def callers(self, grep, name, path, index, read):
        declaration = re.compile(rf'\bfunc\s+{name}\b')
        for found, number, text in grep(rf'(^|[^[:alnum:]_]){name}[[:space:]]*[({{]', *self.paths):
            if not declaration.search(text) and not text.lstrip().startswith('//'):
                yield found, number, text


def elixir_scopes(lines):
    """Yield (number, text, module) with the innermost module open at each numbered line.

    Formatted Elixir indents a module's body deeper than its defmodule line, so a line indented no deeper
    than an open module closes it. A defimpl opens a scope named like the module Elixir generates."""
    stack = []
    for number, text in lines:
        if text.strip():
            indent = len(text) - len(text.lstrip())
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if match := ELIXIR_MODULE.match(text):
                parent = stack[-1][1] if stack else None
                if match[1] == 'defimpl':
                    module = f'{match[2]}.{match[3] or parent}'
                else:
                    module = f'{parent}.{match[2]}' if parent else match[2]
                stack.append((indent, module))
        yield number, text, stack[-1][1] if stack else None


def dotted_suffixes(module):
    parts = module.split('.')
    return ['.'.join(parts[start:]) for start in range(len(parts))]


class ElixirNavigation:
    """Modules and functions for jump-to-definition, and calls by name within the declaring module.

    Aliases resolve by dotted suffix, so Articles.create finds Later.Articles.create. Text matching cannot
    follow `alias ..., as:` or `import`; private functions are only reachable without a module."""
    paths = ('*.ex', '*.exs')
    name = re.compile(r'(?:[A-Z]\w*\.)*(?:[A-Z]\w*|[a-z_]\w*[?!]?)')
    caller = re.compile(r'[a-z_]\w{0,200}[?!]?')

    def index(self, grep):
        index, seen, lines = {}, set(), {}
        for path, number, text in grep(r'^[[:space:]]*def(module|protocol|impl|p?|macrop?|guardp?|delegate)[[:space:]]', *self.paths):
            lines.setdefault(path, []).append((number, text))
        for path, numbered in lines.items():
            for number, text, module in elixir_scopes(numbered):
                if (match := ELIXIR_MODULE.match(text)) and match[1] != 'defimpl':
                    for key in dotted_suffixes(module):
                        index.setdefault(key, []).append({'path': path, 'line': number, 'kind': match[1].removeprefix('def')})
                elif (match := ELIXIR_FUNCTION.match(text)) and (path, module, match[2]) not in seen:
                    # Multi-clause functions link to their first clause.
                    seen.add((path, module, match[2]))
                    keys = [match[2]] if match[1] in ELIXIR_PRIVATE or not module else [match[2], *(f'{alias}.{match[2]}' for alias in dotted_suffixes(module))]
                    for key in keys:
                        index.setdefault(key, []).append({'path': path, 'line': number, 'kind': match[1], 'module': module})
        return index

    def callers(self, grep, name, path, index, read):
        # The modules declaring this function in the reading file; without one, any module's call counts.
        modules = {entry['module'] for entry in index.get(name, []) if entry['path'] == path and entry.get('module')}
        escaped = re.escape(name)
        remote = re.compile(rf'(?<![\w.])((?:[A-Z]\w*\.)*[A-Z]\w*|__MODULE__)\.{escaped}(?![\w?!])')
        local = re.compile(rf'(?<![\w.:@?!]){escaped}(?![\w?!:])\s*\(|&{escaped}/\d|\|>\s*{escaped}(?![\w?!(])')
        skipped = re.compile(rf'\s*(?:#|@(?:spec|callback|macrocallback)\b|(?:defp?|defmacrop?|defguardp?|defdelegate)\s+{escaped}(?![\w?!]))')
        scopes = {}
        def scope(found, number):
            if found not in scopes:
                scopes[found] = [module for _, _, module in elixir_scopes(enumerate(read(found), 1))]
            return scopes[found][number - 1] if number <= len(scopes[found]) else None
        def own(found, number):
            return scope(found, number) in modules if modules else found == path
        ere = name.replace('?', '\\?')
        for found, number, text in grep(rf'(^|[^[:alnum:]_]){ere}([^[:alnum:]_?!]|$)', *self.paths):
            if skipped.match(text):
                continue
            qualified = any(own(found, number) if alias == '__MODULE__' else not modules or any(module == alias or module.endswith('.' + alias) for module in modules)
                            for alias in (match[1] for match in remote.finditer(text)))
            if qualified or (local.search(text) and own(found, number)):
                yield found, number, text


# Code navigation by the language the page highlights; see definitions.mjs for which tokens link.
NAVIGATION = {'swift': SwiftNavigation(), 'elixir': ElixirNavigation()}


def git_executable():
    """The Git binary itself. macOS's /usr/bin/git is an xcrun shim that adds tens of milliseconds to every call."""
    global GIT
    # Resolved again if it disappears, such as after switching Xcode, because the shared server runs for days.
    if GIT == 'git' or not os.access(GIT, os.X_OK):
        try:
            result = subprocess.run(['git', '--exec-path'], capture_output=True, text=True, timeout=10)
            path = Path(result.stdout.strip()) / 'git'
            GIT = str(path) if not result.returncode and os.access(path, os.X_OK) else 'git'
        except (OSError, subprocess.SubprocessError):
            GIT = 'git'
    return GIT


def tree_entries(git, tree):
    """Map each path in a tree to its mode, type and object ID, with one Git call."""
    entries = {}
    for line in git('ls-tree', '-r', '-z', '--full-tree', tree, binary=True).split(b'\0'):
        if line:
            info, _, path = line.partition(b'\t')
            mode, kind, oid = info.decode().split()
            entries[path.decode('utf-8', 'surrogateescape')] = (int(mode, 8), kind, oid)
    return entries


def read_blobs(git, oids):
    """Read many blobs through one cat-file process instead of one git show per file."""
    oids = list(dict.fromkeys(oids))
    if not oids:
        return {}
    output, blobs, offset = git('cat-file', '--batch', binary=True, data=''.join(oid + '\n' for oid in oids).encode()), {}, 0
    for oid in oids:
        end = output.index(b'\n', offset)
        header = output[offset:end].split()
        if header[-1] == b'missing':
            raise ValueError(f'Git object {oid} is missing')
        size = int(header[2])
        blobs[oid] = output[end + 1:end + 1 + size]
        offset = end + 2 + size
    return blobs


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


POLLED_JSON = {}
POLLED_JSON_LOCK = threading.Lock()
POLLED_JSON_IDLE_SECONDS = 600
# Bound at import so tests that script `time.monotonic` for other code don't have their clock read by every poll.
polled_json_clock = time.monotonic
polled_json_swept = 0.0


def read_polled_json(path, default):
    """`read_json` for the store files every queue and reviews poll walks: a file whose inode, size and modification
    time match its last read isn't opened again. Hundreds of reviews make that walk thousands of file reads, which a
    loaded machine can stretch past a client's timeout. A file no poll asked for in ten minutes, such as the session of
    a review that closed, is forgotten. Returns a copy, so callers may change it."""
    global polled_json_swept
    now = polled_json_clock()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return default
    key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    with POLLED_JSON_LOCK:
        cached = POLLED_JSON.get(path)
    if cached is None or cached[0] != key:
        value = read_json(path, None)
        if value is None:
            return default
        # Keyed by the stat taken before the read: a file replaced in between is read again on the next poll.
        cached = (key, value, now)
    with POLLED_JSON_LOCK:
        POLLED_JSON[path] = (cached[0], cached[1], now)
        if now - polled_json_swept > POLLED_JSON_IDLE_SECONDS:
            polled_json_swept = now
            for idle in [entry for entry, (_, _, used) in POLLED_JSON.items() if now - used > POLLED_JSON_IDLE_SECONDS]:
                del POLLED_JSON[idle]
    return copy.deepcopy(cached[1])


def process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_group_alive(pgid):
    """Whether any process still runs in the group, such as a merge command its exited session leader started."""
    if not isinstance(pgid, int) or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as file:
        file.write(json.dumps(value, indent=2) + '\n')
        temp = Path(file.name)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def movie_duration(path):
    """Seconds in a finished QuickTime or MPEG-4 movie header, or None when recording never finalized the file."""
    def atoms(file, start, end):
        offset = start
        while offset + 8 <= end:
            file.seek(offset)
            size, kind = struct.unpack('>I4s', file.read(8))
            header = 8
            if size == 1:
                size, header = struct.unpack('>Q', file.read(8))[0], 16
            elif size == 0:
                size = end - offset
            if size < header or offset + size > end:
                return
            yield kind, offset + header, offset + size
            offset += size
    with path.open('rb') as file:
        end = file.seek(0, os.SEEK_END)
        for kind, start, stop in atoms(file, 0, end):
            if kind != b'moov':
                continue
            for child, body, child_end in atoms(file, start, stop):
                if child != b'mvhd' or child_end - body < 32:
                    continue
                file.seek(body)
                long = file.read(1) == b'\1'
                file.seek(body + (20 if long else 12))
                timescale, duration = struct.unpack('>IQ' if long else '>II', file.read(12 if long else 8))
                return duration / timescale if timescale else None
    return None


def queue_requests(store):
    requests = []
    paths = list((store / 'queue-history').glob('*.json')) + list(store.glob('*-merge-request.json'))
    for path in paths:
        request = read_polled_json(path, None)
        if not request:
            continue
        request = {**request, 'path': str(path)}
        if request['status'] in ('pending', 'working'):
            pids = [pid for pid in (request.get('workerPid'), request.get('mergePid')) if pid]
            if pids and not any(process_alive(pid) for pid in pids):
                # Nothing else records a merge whose worker and delivery both exited after it landed, so scheduled pushes find it here.
                if fields := landed_fields(store.parent, request):
                    request.update(record_landed_merge(path, wait=False, common=store.parent) or fields, path=str(path))
                else:
                    request.update(status='blocked', summary='Merge worker stopped. Inspect and resume the same approval; no validation is running.')
        elif request['status'] == 'blocked' and (fields := landed_fields(store.parent, request)):
            request.update(record_landed_merge(path, wait=False, common=store.parent) or fields, path=str(path))
        requests.append(request)
    return sorted({r['id']: r for r in requests}.values(), key=lambda r: (r['requestedAt'], r['id']))


def common_git(common, *args):
    """Git in the repository's common directory, which outlives the worktree a merge removes."""
    result = subprocess.run([git_executable(), '--git-dir', str(common), *args], cwd=common, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout.strip()


def landed_merge(common, request):
    """The fields that record a working approval as merged when its exited worker landed the prepared commit on the target.

    The landed commit is the first one on the target's first-parent history since the prepared target that is the prepared
    commit, merges it, or repeats its tree and message. Returns None when nothing landed or the merge command may still run."""
    if request['status'] != 'working' or not request.get('preparedCommit') or not request.get('preparedTarget') \
            or process_alive(request.get('mergePid')) or process_group_alive(request.get('mergePid')):
        return None
    prepared = request['preparedCommit']
    # A series landed only when its tip did; a squash that repeats the last commit's tree and message is not the series.
    keep = request.get('keepCommits')
    try:
        tree = common_git(common, 'rev-parse', prepared + '^{tree}')
        message = common_git(common, 'log', '-1', '--format=%B', prepared)
        history = common_git(common, 'log', '--first-parent', '--reverse', '--format=%H %T %P', f'{request["preparedTarget"]}..{request["target"]}')
        landed = next((commit for commit, commit_tree, *parents in (line.split() for line in history.splitlines())
                       if commit == prepared or prepared in parents
                       or (not keep and commit_tree == tree and common_git(common, 'log', '-1', '--format=%B', commit) == message)), None)
    except ValueError:
        return None
    if not landed:
        return None
    if request.get('keepCommits'):
        return {'status': 'merged', 'mergePid': None, 'mergedCommit': landed, 'finishedAt': datetime.now(timezone.utc).isoformat(),
                'mergedCommits': landed_commits(common, request['preparedTarget'], landed),
                'summary': f'The commits landed with {landed[:12]} as the tip, but the worker exited before recording it; recorded from the target\'s history.'}
    title, _, description = message.partition('\n')
    return {'status': 'merged', 'mergePid': None, 'mergedCommit': landed, 'title': title, 'description': description.strip(),
            'finishedAt': datetime.now(timezone.utc).isoformat(),
            'summary': f'The merge landed as {landed[:12]}, but its worker exited before recording it; recorded from the target\'s history.'}


@lru_cache(maxsize=4096)
def approval_in(common, commit, base, snapshot):
    """What merging the approved snapshot into this commit would do: nothing ('held'), bring its change ('missing') or
    conflict ('changed'). Commits never change, so neither does the answer."""
    try:
        merged = common_git(common, 'merge-tree', '--write-tree', '--merge-base', base, commit, snapshot)
    except ValueError:
        return 'changed'
    return 'held' if merged.splitlines()[0] == common_git(common, 'rev-parse', commit + '^{tree}') else 'missing'


def landed_outside(common, request):
    """The fields that record a stopped approval as merged when its changes reached the target without it, such as by a merge
    run from the agent's chat.

    Looks for the first commit on the target's first-parent history since the approval that holds every approved change. A
    landing from before the approval counts only while the target approved against still had it, so approving a change again
    after a revert starts over. Nothing landed either while the target's tip would still take the change. Returns None while a
    process of the approval lives."""
    pids = [pid for pid in (request.get('workerPid'), request.get('mergePid')) if pid]
    if request['status'] not in ('blocked', 'pending', 'working') or request['status'] != 'blocked' and not pids \
            or any(process_alive(pid) for pid in pids) or process_group_alive(request.get('mergePid')):
        return None
    base, snapshot, approved_on = (request.get(key) for key in ('snapshotBase', 'snapshotCommit', 'targetHead'))
    if not (base and snapshot and approved_on):
        return None
    try:
        tip = common_git(common, 'rev-parse', '--verify', request['target'] + '^{commit}')
        if common_git(common, 'rev-parse', base + '^{tree}') == common_git(common, 'rev-parse', snapshot + '^{tree}') \
                or approval_in(common, tip, base, snapshot) == 'missing':
            return None
        start = base if approval_in(common, approved_on, base, snapshot) == 'held' else approved_on
        # Not limited to the approved paths: after a rename, the commit that completes the change can touch another one.
        history = common_git(common, 'rev-list', '--first-parent', '--reverse', f'{start}..{tip}').splitlines()
        landed = next((commit for commit in history if approval_in(common, commit, base, snapshot) == 'held'), None)
        if not landed:
            return None
        landed_at, _, subject = common_git(common, 'log', '-1', '--format=%ct %s', landed).partition(' ')
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    return {'status': 'merged', 'mergePid': None, 'mergedCommit': landed, 'title': request.get('title') or subject,
            'finishedAt': datetime.fromtimestamp(int(landed_at), timezone.utc).isoformat(),
            'summary': f'The approved changes landed as {landed[:12]} without this approval; recorded from the target\'s history.'}


def landed_fields(common, request):
    return landed_merge(common, request) or landed_outside(common, request)


def landed_commits(common, before, after):
    """Every commit a keep-commits merge added to the target, oldest first."""
    return [dict(zip(('commit', 'subject'), line.split('\x1f', 1)))
            for line in common_git(common, 'log', '--reverse', '--format=%H%x1f%s', f'{before}..{after}').splitlines()]


def record_landed_merge(path, wait=True, common=None):
    """Record an approval as merged when its exited worker or a merge outside it landed it; returns the updated request or None.

    Without wait it gives up when another process holds the approval's lock."""
    path = Path(path)
    with path.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        request = read_json(path, None)
        fields = request and landed_fields(common or path.parent.parent, request)
        if not fields:
            return None
        request.update(fields)
        write_json(path, request)
        return request


def stopped_fields(summary):
    """The fields that return an approval to pending after an attempt that did not merge it. Its turn goes to the next ready one."""
    return {'status': 'pending', 'mergePid': None, 'readyAt': None, 'stoppedAt': datetime.now(timezone.utc).isoformat(),
            'stopSeenAt': None, 'summary': summary}


INTERRUPTED = ('The previous merge attempt stopped before finishing because its process exited. '
               'Inspect the worktree, validate and execute the same request again.')


# No attempt runs this long, so an older record's process group ID belongs to something else by now.
LONGEST_MERGE_MS = 4 * 3600 * 1000


def command_left_running(request):
    """Whether the exited execution of this approval left its merge command running, which may still land it."""
    pid, merging = request.get('mergePid'), request.get('mergingAt')
    if not pid or process_alive(pid) or not process_group_alive(pid):
        return False
    return not merging or time.time() * 1000 - epoch_ms(merging) < LONGEST_MERGE_MS


def try_lock(lock, seconds=0):
    """Take a lock without waiting for its holder: an execution keeps its approval's while it rebases."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(.05)


def settle_interrupted_merge(path):
    """Record what became of an execution that exited without saying: its merge landed, or it stopped. Returns the request.

    A merge command the exited worker left running may still land, so until it ends the approval stays as it is."""
    path = Path(path)

    def interrupted(request):
        return bool(request and request.get('mergePid') and request['status'] in ('pending', 'working')
                    and not process_alive(request['mergePid']) and not command_left_running(request))

    request = read_json(path, None)
    if not interrupted(request):
        return request
    with path.with_suffix('.lock').open('a') as lock:
        # Whoever holds it is about to change the approval, so the next look settles it.
        if not try_lock(lock):
            return request
        request = read_json(path, None)
        if interrupted(request):
            request.update(landed_fields(path.parent.parent, request) or stopped_fields(INTERRUPTED))
            write_json(path, request)
        return request


def acknowledge_stop(path, name):
    """Note that the approval's own conversation learned its merge stopped, so nobody has to tell it."""
    agent = detect_agent(name)
    path = Path(path)
    with path.with_suffix('.lock').open('a') as lock:
        if not try_lock(lock, seconds=2):
            return
        request = read_json(path, None)
        if request and agent and request.get('stoppedAt') and not request.get('stopSeenAt') and \
                all(agent.get(key) == (request.get('agent') or {}).get(key) for key in ('provider', 'sessionId')):
            request['stopSeenAt'] = datetime.now(timezone.utc).isoformat()
            write_json(path, request)


def ready_order(request):
    # An execution an older build started records no time.
    return request.get('readyAt') or request['requestedAt'], request['id']


def ready_requests(requests):
    """Approvals whose execution runs, first ready first: the one that merges and the ones waiting for its turn to end."""
    return sorted((r for r in requests if r['status'] in ('pending', 'working') and process_alive(r.get('mergePid'))), key=ready_order)


def merge_left_running(requests):
    """Whether a merge command still runs whose worker, which held the queue for it, exited."""
    return any(r['status'] in ('pending', 'working', 'blocked') and r.get('mergingAt') and command_left_running(r) for r in requests)


@contextmanager
def queue_slot(store, request_id, wait=False, conversation=None):
    """Hold the merge turn from validation through cleanup. It goes to the approval that has been ready longest, not to
    the one approved first, so an approval whose agent still prepares or fixes it holds up nobody."""
    owner_path = store / 'queue-owner.json'

    def held_for_me():
        # A delivery process, of an older build or for an older build's execution, can hold the turn for its conversation.
        owner = read_json(owner_path, {})
        if owner.get('id') != request_id or not process_alive(owner.get('pid')):
            return False
        agent = detect_agent(store.name) if owner.get('conversation') else None
        same_conversation = agent and all(agent.get(key) == owner['conversation'].get(key) for key in ('provider', 'sessionId'))
        return bool(same_conversation) or owner['pid'] == int(os.environ.get(env_prefix(store.name) + '_QUEUE_PID', '0'))

    if held_for_me():
        yield
        return

    def first_ready():
        requests = queue_requests(store)
        mine = next((r for r in requests if r['id'] == request_id and r['status'] in ('pending', 'working')), None)
        if not mine:
            raise ValueError('No matching active approval in the merge queue')
        return not any(r['id'] != request_id and ready_order(r) < ready_order(mine) for r in ready_requests(requests)) \
            and not merge_left_running(requests)

    with (store / 'queue.lock').open('a') as lock:
        while True:
            if held_for_me():
                # Its own delivery process took the turn while this execution already waited for it.
                yield
                return
            acquired = False
            if first_ready():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    pass
            if acquired:
                # Look again after locking: an approval may have become ready, finished or been withdrawn.
                try:
                    if first_ready():
                        break
                except ValueError:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    raise
                fcntl.flock(lock, fcntl.LOCK_UN)
            if not wait:
                raise ValueError('Another merge is ahead of this request. Wait for its queue turn before rebasing or validating.')
            time.sleep(.5)
        write_json(owner_path, {'id': request_id, 'pid': os.getpid(), 'conversation': conversation})
        try:
            yield
        finally:
            owner_path.unlink(missing_ok=True)
            fcntl.flock(lock, fcntl.LOCK_UN)


PREPARE_NOW = ('Prepare this request now. Other approvals can be prepared at the same time, and they merge in the order they are ready, '
               'not in the order they were approved: preparing reserves nothing and holds up nobody. Execute as soon as the branch is ready. '
               'The detached execution waits for the merges that were ready earlier, then rebases onto the target it finds when that needs no '
               'conflict resolution. An attempt that stops returns the request to pending and gives its turn to the next ready approval, '
               'so fix the cause and execute again. If the delivery process of this request has stopped, resume the SAME request with --resume-merge-request. ')
KEEP_TARGET = ('Rebase this worktree branch onto the local target as it is now, and leave the local target branch itself where it is: another approval '
               'may be validating against it, whatever the queue shows. Do not fetch into it or integrate its upstream; when the upstream has '
               'commits it lacks, say so in your final reply. ')
# Approvals an older build saved tell the agent it owns the queue while it prepares.
OLDER_TURN = re.compile(r'The delivery process has reserved the repository merge queue\..*?through preparation, validation and cleanup\. ', re.S)
OLDER_TARGET = re.compile(r'First fetch the merge target’s configured upstream if it has one\..*?use its latest local commit\. ', re.S)


def delivery_prompt(request):
    return OLDER_TARGET.sub(lambda _: KEEP_TARGET, OLDER_TURN.sub(lambda _: PREPARE_NOW, request.get('prompt', '')))


def stopped_prompt(request, interrupted):
    """What the approval's conversation is told about an attempt that stopped without it noticing."""
    return (f'The merge attempt of request {request["id"]} (branch {request["branch"]}) stopped at {request["stoppedAt"]} without merging, and you have '
            'not looked at it since. Nothing is running for it now. '
            + ('Your previous turn was still waiting, so it was ended together with the commands it was running. ' if interrupted else '')
            + 'The approval is still valid and the merge is still yours to finish: verify the request is pending, fix the cause and execute the SAME request '
            'again, following the instructions you got with it. Then wait for it with '
            + request.get('waitCommand', f'--wait-merge-request {request["id"]}') + ', which returns as soon as the merge lands or stops. If finishing it needs the person\'s decision, '
            'do not execute; end your turn with that question.\n\n'
            f'Why it stopped, from the end of its log{" at " + request["executionLog"] if request.get("executionLog") else ""}:\n'
            + (request.get('summary') or '').strip()[-4000:] + '\n')


KEEP_COMMITS = ('The user approved landing this branch as its own series of commits instead of one squashed commit. Keep that series: '
                'rebase it with its commits intact, fold each correction into the commit it belongs to or add it as its own commit, '
                'keep it linear without merge commits, and give every commit a final Conventional Commit message. Execution lands '
                'these commits as they are and amends any uncommitted content, including files the merge preparation writes, into the last one. '
                'The --title and --description summarize the series for the queue record and are not written into any commit. '
                'Pass --keep-commits again whenever you finish an interaction on this branch. ')


def active_requests(store):
    return [r for r in queue_requests(store) if r['status'] in ('pending', 'working')]


# Redelivery starts over with the same approval: its ID, approval time, snapshot and conversation stay.
REDELIVERED = {'status': 'pending', 'delivery': 'not_sent', 'workerPid': None, 'mergePid': None, 'pickedUpAt': None, 'preparingAt': None,
               'readyAt': None, 'stoppedAt': None, 'stopSeenAt': None, 'summary': 'Approval resumed. Waiting for its agent.'}


def restart_blocker(store, request):
    """Why a page cannot restart this blocked approval right now, if anything stops it."""
    session_id = request.get('sessionId')
    if (read_json(store / f'{session_id}-merge-request.json', None) or {}).get('id') != request['id']:
        return 'A newer approval of this worktree replaced this one.'
    git_dir = checkout_git_dir(request['repo'])
    # A worktree recreated after the approval, with the same path and branch, is not the approved one.
    commondir = git_dir and git_dir / 'commondir'
    if checked_out_branch(git_dir) != request['branch'] or commondir.exists() and commondir.stat().st_mtime * 1000 > epoch_ms(request['requestedAt']):
        return 'Its worktree is gone or on another branch.'
    # The merge command can outlive the attempt that started it, and may still land.
    if process_alive(request.get('workerPid')) or process_alive(request.get('mergePid')) or process_group_alive(request.get('mergePid')):
        return 'Its last attempt is still stopping. Restart the merge once it has.'
    # A failed attempt usually leaves its own interaction open, and the restarted one continues it.
    pending = (read_json(store / f'{session_id}.json', None) or {}).get('pendingIteration')
    if pending and pending['id'] != 'merge-' + request['id']:
        return 'The agent is still working on another request. Restart the merge after it finishes its turn.'
    handoff = read_json(store / f'{session_id}-review-handoff.json', None)
    if handoff and handoff['status'] == 'running' and (not handoff.get('workerPid') or process_alive(handoff['workerPid'])):
        return 'The agent is still handling a sent review. Restart the merge after it finishes.'
    return None


def restart_request(store, request_id):
    """Return an approval that needs attention to the queue and deliver it to its conversation again."""
    def blocked():
        request = next((r for r in queue_requests(store) if r['id'] == request_id), None)
        if not request or request['status'] != 'blocked':
            raise ValueError('That merge no longer needs attention')
        if blocker := restart_blocker(store, request):
            raise ValueError(blocker)
        return request
    with Path(blocked()['path']).with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Re-read after locking: another page or the CLI may have restarted it.
        request = {**blocked(), **REDELIVERED}
        write_json(Path(request['path']), request)
        notify_merge_request(request)
    if request['status'] == 'blocked':
        raise ValueError(request['summary'])


def notify_merge_request(request):
    """Start the process that delivers the approval to its conversation and follows it until it merges."""
    path = Path(request['path'])
    try:
        with (path.parent / f'{request["id"]}-delivery.log').open('a') as log:
            subprocess.Popen([sys.executable, str(AGENT_RUNTIME / 'agent.py'), request['path']],
                             stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as error:
        request.update(status='blocked', delivery='failed', summary=f'Approval saved, but agent delivery failed: {error}. Resume the saved request from its worktree.')
        write_json(path, request)


def preparing(request):
    return bool(request.get('preparingAt')) and process_alive(request.get('workerPid')) and not process_alive(request.get('mergePid'))


def start_preparing(store, request_id, limit):
    """Whether this approval's agent may start now: at most limit prepare at the same time, first approved first.

    One stops counting once it is ready to merge, and counts again while its agent fixes a stopped attempt. The limit is on
    starting: that agent goes on at once even when others took its place, and nobody else starts until the count is below it."""
    with (store / 'prepare.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        active = [r for r in active_requests(store) if process_alive(r.get('workerPid'))]
        if not any(r['id'] == request_id for r in active):
            raise ValueError('No matching active approval in the merge queue')
        free = max(0, limit - sum(map(preparing, active)))
        request = next((r for r in [r for r in active if not r.get('preparingAt')][:free] if r['id'] == request_id), None)
        if not request:
            return False
        path = Path(request['path'])
        with path.with_suffix('.lock').open('a') as request_lock:
            fcntl.flock(request_lock, fcntl.LOCK_EX)
            current = read_json(path, None)
            if not current or current['id'] != request_id or current['status'] != 'pending':
                raise ValueError('No matching pending approval')
            write_json(path, {**current, 'preparingAt': datetime.now(timezone.utc).isoformat()})
        return True


def find_request(store, request_id):
    return next((r for r in queue_requests(store) if r['id'] == request_id), None)


def merge_outcome(request):
    """What a wait for this approval reports: 'merged', 'stopped' with nothing left to wait for, or None while its execution runs."""
    if request['status'] == 'merged':
        return 'merged'
    # An execution that exited keeps its PID until settle_interrupted_merge records what became of it.
    if request['status'] in ('pending', 'working') and request.get('mergePid'):
        return None
    return 'stopped'


def wait_for_merge(store, request_id, seconds, name, poll=2.0, report=print):
    """Follow an approval from any checkout until its merge lands or stops; returns the exit status: 0, 1, or 3 after `seconds`."""
    deadline, said = time.monotonic() + seconds, None
    while True:
        request = find_request(store, request_id)
        if not request:
            raise ValueError('No matching merge request')
        if request['status'] in ('pending', 'working', 'blocked'):
            request = settle_interrupted_merge(request['path']) or request
        outcome = merge_outcome(request)
        if outcome == 'merged':
            report(f'MERGED: {request["branch"]} landed on {request["target"]} as {(request.get("mergedCommit") or "")[:12]}.')
            return 0
        if outcome == 'stopped':
            acknowledge_stop(request['path'], name)
            summary = (request.get('summary') or '').strip()[-4000:]
            if request['status'] == 'cancelled':
                report('STOPPED: the approval was withdrawn. It must not merge.')
            elif request['status'] == 'blocked':
                report(f'STOPPED: the approval needs attention.\n{summary}')
            elif request.get('stoppedAt'):
                report(f'STOPPED: the attempt ended at {request["stoppedAt"]} without merging and nothing is running. Fix the cause and execute '
                       f'the same request again.\nLog: {request.get("executionLog")}\n{summary}')
            else:
                report('STOPPED: no execution is running for this approval. Execute it first, then wait.')
            return 1
        entry = next((r for r in merge_queue(store)['pending'] if r['id'] == request_id), None)
        ahead = entry['position'] - 1 if entry else 0
        now = entry and ({'ready': f'Ready. Approvals that merge before it: {ahead}.', 'batching': 'Validating with the approvals ready behind it.'}
                         .get(entry['phase'], 'Validating and merging.'))
        if now and now != said:
            report(now)
            said = now
        if time.monotonic() >= deadline:
            report('RUNNING: the merge has neither landed nor stopped yet. Run this again to keep waiting.')
            return 3
        time.sleep(min(poll, max(.01, deadline - time.monotonic())))


def stack_batch(root, requests, target, limit):
    """Apply approved snapshots in queue order onto the target; stop at the first one that does not merge cleanly."""
    def git(*args):
        result = subprocess.run([git_executable(), *args], cwd=root, capture_output=True, text=True, timeout=120)
        return result.returncode, result.stdout.strip()
    status, current = git('rev-parse', '--verify', target + '^{commit}')
    if status:
        return None, []
    target_head, members = current, []
    for request in requests[:limit]:
        if request.get('target') != target or not request.get('snapshotCommit') or not request.get('snapshotBase'):
            break
        status, output = git('merge-tree', '--write-tree', '--merge-base', request['snapshotBase'], current, request['snapshotCommit'])
        if status:
            break
        tree = output.splitlines()[0]
        status, commit = git('commit-tree', tree, '-p', current, '-m', f'Merge batch member {request["id"]}: {request.get("title") or request["branch"]}')
        if status:
            break
        members.append({'id': request['id'], 'branch': request['branch'], 'tree': tree, 'commit': commit})
        current = commit
    return target_head, members


def settle_batch(path, batch):
    """A batch still validating after the execution attempt running it exited: stop its validator, whose result
    nobody records, and once that is gone record the batch as failed and interrupted."""
    if batch['status'] != 'validating' or process_alive(batch.get('pid')):
        return batch
    # The attempt may have recorded its result just before exiting.
    batch = read_json(path, None) or batch
    if batch['status'] != 'validating':
        return batch
    if process_alive(batch.get('validatorPid')):
        try:
            os.killpg(batch['validatorPid'], signal.SIGTERM)
        except OSError:
            pass
        return batch
    batch.update(status='failed', interrupted=True, finishedAt=datetime.now(timezone.utc).isoformat())
    write_json(path, batch)
    return batch


def batch_for(store, request_id):
    """Batches this approval is a member of; an interrupted batch neither shows as validating nor counts as a result."""
    for path in sorted((store / 'batches').glob('*.json')):
        batch = read_json(path, None)
        if batch and any(member['id'] == request_id for member in batch['members']):
            yield settle_batch(path, batch)


def batched(store, request_id):
    """An approval joins one batch that reached a result; an interrupted batch validated nothing."""
    return any(not batch.get('interrupted') for batch in batch_for(store, request_id))


def validating_batch(store, request_id):
    return any(batch['status'] == 'validating' and batch['members'][0]['id'] == request_id for batch in batch_for(store, request_id))


def withdrawable(store, request):
    """Withdrawal stays possible until the merge command can start: while pending, and while the leader's batch validates."""
    return request['status'] == 'pending' or request['status'] == 'working' and validating_batch(store, request['id'])


def validate_batch(store, root, config, leader_id, leader=None):
    """Validate the leader, which holds the merge turn, and the approvals ready behind it as one stacked commit; record
    which trees passed. An approval still being prepared would change after the batch, so it stays out.

    leader replaces the leader's approved snapshot with its prepared commit ({snapshotCommit, snapshotBase}),
    so the batch validates exactly the tree the leader is about to merge."""
    settings = config['merge']['batch']
    if settings['max'] < 2 or batched(store, leader_id):
        return None
    active = active_requests(store)
    merging = next((r for r in active if r['id'] == leader_id), None)
    if not merging:
        return None
    waiting = [{**merging, **(leader or {})}]
    for request in ready_requests(active):
        if request['id'] == leader_id:
            continue
        if request['status'] != 'pending' or batched(store, request['id']):
            break
        # The content its agent prepared, which the approved snapshot no longer matches once tests were added or fixed.
        waiting.append({**request, 'snapshotCommit': request.get('readyCommit') or request.get('snapshotCommit'),
                        'snapshotBase': request.get('readyBase') or request.get('snapshotBase')})
    target_head, members = stack_batch(root, waiting, merging['target'], settings['max'])
    if len(members) < 2:
        return None
    batch_id = secrets.token_hex(8)
    tip = members[-1]['commit']
    subprocess.run([git_executable(), 'update-ref', f'refs/{config["name"]}/batch/{batch_id}', tip], cwd=root, capture_output=True, timeout=30)
    path = store / 'batches' / f'{batch_id}.json'
    log_path = store / 'batches' / f'{batch_id}.log'
    batch = {'id': batch_id, 'status': 'validating', 'target': merging['target'], 'targetHead': target_head, 'commit': tip,
             'members': members, 'log': str(log_path), 'pid': os.getpid(), 'startedAt': datetime.now(timezone.utc).isoformat()}
    write_json(path, batch)
    status = validator = None
    try:
        command = [arg.replace('{commit}', tip).replace('{target}', batch['target']) for arg in settings['command']]
        with log_path.open('w') as log:
            log.write(f'Validating merge batch {batch_id} at {tip}: {", ".join(m["branch"] for m in members)}\n')
            log.flush()
            try:
                # Its own process group, so a validator left behind by an exited attempt can be stopped as a whole.
                validator = subprocess.Popen(command, cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                batch['validatorPid'] = validator.pid
                write_json(path, batch)
                status = validator.wait()
            except Exception as error:
                log.write(f'{error}\n')
                status = 1
    finally:
        if status is None and validator and validator.poll() is None:
            try:
                os.killpg(validator.pid, signal.SIGTERM)
            except OSError:
                pass
        batch.update(status='passed' if status == 0 else 'failed', finishedAt=datetime.now(timezone.utc).isoformat(),
                     **({'interrupted': True} if status is None else {}))
        write_json(path, batch)
    return batch


def validated_batch_env(store, config, request_id, tree):
    """Extra merge environment when this commit's tree is the one its passed batch validated."""
    for batch in batch_for(store, request_id):
        member = next(m for m in batch['members'] if m['id'] == request_id)
        if batch['status'] == 'passed' and member['tree'] == tree:
            return batch['id'], {name: value.replace('{batch}', batch['id']) for name, value in config['merge']['batch']['env'].items()}
    return None, {}


def repository_root(store):
    """The checkout that owns the review store, where repository hooks expect to run."""
    common = store.parent
    return common.parent if common.name == '.git' else common


def push_destination(root, target):
    """The remote and branch a target pushes to: its configured upstream, otherwise the same branch on origin."""
    def config(key):
        result = subprocess.run([git_executable(), 'config', '--get', key], cwd=root, capture_output=True, text=True, timeout=30)
        return result.stdout.strip() if result.returncode == 0 else ''
    remote, merge = config(f'branch.{target}.remote'), config(f'branch.{target}.merge')
    if remote and remote != '.' and merge.startswith('refs/heads/'):
        return remote, merge.removeprefix('refs/heads/')
    if config('remote.origin.url'):
        return 'origin', target
    raise ValueError(f'{target} has no upstream and the repository has no origin remote to push to.')


def schedule_push(store, after=None, target='main'):
    """Push `target` once the queue is empty, or the target of the approval `after` once it leaves the queue; replaces an earlier schedule."""
    with (store / 'scheduled-push.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = read_json(store / 'scheduled-push.json', None)
        if current and current['status'] == 'pushing':
            raise ValueError('A push is running. Schedule the next one after it finishes.')
        active = active_requests(store)
        if after is not None:
            entry = next((r for r in active if r['id'] == after), None)
            if entry is None:
                raise ValueError('That approval is no longer waiting in the queue')
            target = entry['target']
        elif not isinstance(target, str) or target.startswith('-') or not re.fullmatch(r'[A-Za-z0-9_./-]+', target):
            raise ValueError('Choose a local branch to push')
        remote, branch = push_destination(repository_root(store), target)
        push = {'id': secrets.token_hex(8), 'status': 'scheduled', 'after': after, 'afterTitle': (entry.get('title') or entry['branch']) if after else None,
                'target': target, 'remote': remote, 'branch': branch, 'requestedAt': datetime.now(timezone.utc).isoformat()}
        write_json(store / 'scheduled-push.json', push)
        return push


def cancel_push(store):
    with (store / 'scheduled-push.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        push = read_json(store / 'scheduled-push.json', None)
        if not push or push['status'] != 'scheduled':
            raise ValueError('No push is scheduled')
        push.update(status='cancelled', finishedAt=datetime.now(timezone.utc).isoformat())
        write_json(store / 'scheduled-push.json', push)
        return push


CHECKED_TARGET = 'main'
CHECK_UNFINISHED = 75
CHECK_AGAIN = 10.0


def commit_check(root, command, commit):
    """What the repository's target-check says about a commit: its status (passed, running or failed) and what it printed."""
    try:
        result = subprocess.run([arg.replace('{commit}', commit) for arg in command], cwd=root, capture_output=True, text=True,
                                encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 'failed', f'The target check could not run: {error}'
    return ({0: 'passed', CHECK_UNFINISHED: 'running'}.get(result.returncode, 'failed'),
            (result.stdout.strip() or result.stderr.strip() or f'The target check ended with status {result.returncode}.')[-4000:])


def refresh_target_check(store, clock=time.time):
    """Keep the check result of the target's latest commit for the queue page: asked at once when a merge lands, then
    again every few seconds until it passed, because a failed check can be repeated."""
    path, root = store / 'target-check.json', repository_root(store)
    command, known = load_config(root, strict=False)['merge']['target-check'], read_json(path, None)
    if not command:
        path.unlink(missing_ok=True)
        return None
    commit = subprocess.run([git_executable(), 'rev-parse', '--verify', '--quiet', f'refs/heads/{CHECKED_TARGET}^{{commit}}'], cwd=root,
                            capture_output=True, text=True, timeout=30).stdout.strip()
    if not commit:
        return None
    if known and known['commit'] == commit and (known['status'] == 'passed' or 0 <= clock() - known['askedAt'] < CHECK_AGAIN):
        return known
    status, summary = commit_check(root, command, commit)
    check = {'target': CHECKED_TARGET, 'commit': commit, 'status': status, 'summary': summary, 'askedAt': clock()}
    write_json(path, check)
    return check


def push_may_run(push, root, commit, path, clock):
    """Whether the target check lets a due push of main go; one that waits says why, and a failed check fails the push."""
    command = load_config(root, strict=False)['merge']['target-check']
    if not command or push['target'] != CHECKED_TARGET:
        return True
    if push.get('checkedCommit') == commit and 0 <= clock() - push['checkedAt'] < CHECK_AGAIN:
        return False
    status, summary = commit_check(root, command, commit)
    for key in ('waitingFor', 'checkedCommit', 'checkedAt'):
        push.pop(key, None)
    if status == 'passed':
        return True
    if status == 'failed':
        push.update(status='failed', commit=commit, log=summary, finishedAt=datetime.now(timezone.utc).isoformat())
    else:
        push.update(waitingFor=summary, checkedCommit=commit, checkedAt=clock())
    write_json(path, push)
    return False


def run_due_push(store, clock=time.time):
    """Push the target when its scheduled point in the queue has passed and its check passed; returns the record when it ran."""
    with (store / 'scheduled-push.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = store / 'scheduled-push.json'
        push = read_json(path, None)
        if push and push['status'] == 'pushing' and not process_alive(push.get('pid')):
            push.update(status='failed', log='The review server stopped during the push. Schedule it again.', finishedAt=datetime.now(timezone.utc).isoformat())
            write_json(path, push)
        if not push or push['status'] != 'scheduled':
            return None
        active = [r['id'] for r in active_requests(store)]
        if (push['after'] in active) if push['after'] else active:
            return None
        root = repository_root(store)
        # The approval's own merge commit, so a later merge that already landed is not published with it.
        merged = next((r.get('mergedCommit') for r in queue_requests(store) if push['after'] and r['id'] == push['after']), None)
        commit = merged or subprocess.run([git_executable(), 'rev-parse', '--verify', push['target'] + '^{commit}'], cwd=root, capture_output=True, text=True, timeout=30).stdout.strip()
        if not commit:
            # An empty source would make the refspec delete the remote branch.
            push.update(status='failed', log=f'{push["target"]} does not exist.', finishedAt=datetime.now(timezone.utc).isoformat())
            write_json(path, push)
            return push
        if not push_may_run(push, root, commit, path, clock):
            return push if push['status'] == 'failed' else None
        push.update(status='pushing', pid=os.getpid(), commit=commit, startedAt=datetime.now(timezone.utc).isoformat())
        write_json(path, push)
    status, log = 'failed', ''
    try:
        result = subprocess.run([git_executable(), 'push', push['remote'], f'{commit}:refs/heads/{push["branch"]}'], cwd=root, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', stdin=subprocess.DEVNULL, timeout=900, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
        status, log = ('pushed' if result.returncode == 0 else 'failed'), (result.stdout + result.stderr).strip()
    except Exception as error:  # Any failure must still leave a finished record, or the schedule stays stuck at pushing.
        log = f'{type(error).__name__}: {error}'
    finally:
        push.update(status=status, log=log[-4000:], finishedAt=datetime.now(timezone.utc).isoformat())
        write_json(path, push)
    return push


def push_scheduler(store, interval=2.0):
    while True:
        for name, step in (('Scheduled push', run_due_push), ('Target check', refresh_target_check)):
            try:
                step(store)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f'{name} failed: {error}', file=sys.stderr, flush=True)
        time.sleep(interval)


def queue_phase(store, request, owner):
    if request['status'] not in ('pending', 'working'):
        return request['status']
    owns = owner.get('id') == request['id'] and process_alive(owner.get('pid'))
    if validating_batch(store, request['id']):
        return 'batching'
    if request['status'] == 'working' or owns and process_alive(request.get('mergePid')):
        return 'merging'
    if process_alive(request.get('mergePid')):
        return 'ready'
    if request.get('stoppedAt'):
        return 'stopped'
    # A delivery process of an older build owns the queue while its agent prepares.
    return 'preparing' if owns or request.get('preparingAt') else 'waiting'


# The order approvals are expected to merge in: the running one, then the ready ones, then the ones agents still work on.
QUEUE_ORDER = {'batching': 0, 'merging': 0, 'ready': 1, 'stopped': 2, 'preparing': 2, 'waiting': 3}


def merge_queue(store):
    owner = read_json(store / 'queue-owner.json', {})
    entries = []
    requests = queue_requests(store)
    # A review's own record holds its latest approval, and queue-history the ones it replaced. Their times can't tell: a clock can go back.
    latest = {request.get('sessionId'): request['id'] for request in requests if Path(request['path']).parent == store}
    requests = [(queue_phase(store, request, owner), request) for request in requests]
    requests.sort(key=lambda item: (QUEUE_ORDER.get(item[0], 4), ready_order(item[1]) if item[0] == 'ready' else (item[1]['requestedAt'], item[1]['id'])))
    for phase, request in requests:
        entries.append({key: request.get(key) for key in ('id', 'branch', 'target', 'repo', 'requestedAt', 'finishedAt',
                        'title', 'sessionId', 'snapshotRef', 'snapshotCommit', 'snapshotBase', 'changedPaths', 'commits', 'mergedCommits', 'stoppedAt')} |
                       {'status': request['status'], 'phase': phase, 'provider': request.get('agent', {}).get('provider'), 'keepCommits': bool(request.get('keepCommits')),
                        'summary': request.get('summary', '')[-2000:] if request['status'] == 'blocked' else '',
                        'restartBlocker': restart_blocker(store, request) if request['status'] == 'blocked' else None})
    pending = [r for r in entries if r['status'] in ('pending', 'working')]
    for position, request in enumerate(pending, 1):
        request['position'] = position
    return {'pending': pending,
            # Approving a review again answers its blocked approval, which stays in the history as it ended.
            'attention': [r for r in entries if r['status'] == 'blocked' and latest.get(r['sessionId'], r['id']) == r['id']],
            'recent': sorted([r for r in entries if r['status'] == 'merged'],
                             key=lambda r: r['finishedAt'] or r['requestedAt'], reverse=True)[:20],
            'current': next((r['id'] for r in pending if r['phase'] in ('batching', 'merging') or r['id'] == owner.get('id')), None),
            'next': pending[0]['id'] if pending else None,
            'push': {k: v for k, v in push.items() if k not in ('pid', 'checkedAt', 'checkedCommit')} if (push := read_json(store / 'scheduled-push.json', None)) else None,
            'targetCheck': {k: v for k, v in check.items() if k != 'askedAt'} if (check := read_json(store / 'target-check.json', None)) else None,
            'pushDestinations': push_destinations(store, {'main', *(r['target'] for r in pending)})}


def checkout_git_dir(repo):
    """A checkout's Git directory, read from its `.git` without starting Git; None when the checkout is gone."""
    dot_git = Path(repo) / '.git'
    try:
        return dot_git if dot_git.is_dir() else Path(repo) / dot_git.read_text().split('gitdir:', 1)[1].strip()
    except (OSError, IndexError):
        return None


def checked_out_branch(git_dir):
    """The branch checked out in a Git directory; None when it is gone or detached."""
    try:
        head = (git_dir / 'HEAD').read_text().strip()
    except (OSError, TypeError):
        return None
    return head.removeprefix('ref: refs/heads/') if head.startswith('ref: refs/heads/') else None


def review_identities(repo, branch, target, git_dir):
    """The identities `Review.review_identity` gives a checkout now, its worktree's own first, then the legacy one."""
    legacy = digest((repo + branch + target).encode())[:24]
    try:
        created = datetime.fromtimestamp((git_dir / 'commondir').stat().st_mtime, timezone.utc)
    except OSError:
        return [legacy]
    return [digest((repo + branch + target + '\0' + created.isoformat()).encode())[:24], legacy]


def remote_names(common):
    try:
        return set(re.findall(r'^\s*\[remote "([^"]+)"\]', (Path(common) / 'config').read_text(), re.MULTILINE))
    except OSError:
        return set()


def reviews_own_target(branch, target, remotes):
    """A review of the target branch against itself, its upstream or HEAD: a look at local changes, with nothing to merge."""
    remote, _, name = target.removeprefix('refs/remotes/').partition('/')
    return target == 'HEAD' or branch == target.removeprefix('refs/heads/') \
        or (branch == name and (target.startswith('refs/remotes/') or remote in remotes))


def epoch_ms(stamp):
    try:
        return int(datetime.fromisoformat(stamp).timestamp() * 1000)
    except (TypeError, ValueError):
        return 0


REMOTE_HOST = re.compile(r'(?=.{1,253}(?::\d{1,5})?$)[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+(?::\d{1,5})?')


def remote_host(store):
    """The name an HTTPS proxy on this Mac, such as `tailscale serve`, forwards the server under, or None."""
    host = read_json(store / 'remote.json', {}).get('host')
    return host if isinstance(host, str) and REMOTE_HOST.fullmatch(host) else None


def set_remote_host(store, host):
    if host is None:
        (store / 'remote.json').unlink(missing_ok=True)
        return None
    host = host.strip().lower().removeprefix('https://').rstrip('/')
    if not REMOTE_HOST.fullmatch(host) or host.split(':')[0] in ('localhost', '127.0.0.1'):
        raise ValueError(f'{host!r} is not a host name like mac.example.ts.net, optionally with :port')
    write_json(store / 'remote.json', {'host': host})
    return host


def active_reviews(store):
    """Reviews whose worktree still has their branch checked out and that haven't merged, latest activity first.

    The state tells what the review waits for: `working` while the agent has an interaction open, `answering` while a sent
    review reaches the agent, `ready` when the latest interaction finished and no review page was active on it since, `open`
    once one was, `merging` while an approval is queued and `attention` when the approval or the sent review failed."""
    requests = {request.get('sessionId'): request for request in queue_requests(store)}
    remotes = remote_names(store.parent)
    candidates = {}
    for path in (store / 'reviews').glob('*.json'):
        saved = read_polled_json(path, None)
        if not saved or not saved.get('branch') or reviews_own_target(saved['branch'], saved.get('target') or '', remotes):
            continue
        git_dir = checkout_git_dir(saved['repo'])
        if checked_out_branch(git_dir) != saved['branch']:
            continue
        session = read_polled_json(store / f'{saved["sessionId"]}.json', None)
        request = requests.get(saved['sessionId'])
        if session is None or (request and request['status'] == 'merged'):
            continue
        candidates.setdefault((saved['repo'], saved['branch'], saved.get('target') or ''), []).append((saved, session, request, git_dir))
    reviews = []
    for (repo, branch, target), found in candidates.items():
        # A worktree recreated with a removed one's path and branch has a new review identity; the older review is stale.
        identities = review_identities(repo, branch, target, found[0][3])
        def preference(item):
            session_id = item[0]['sessionId']
            rank = identities.index(session_id) if session_id in identities else len(identities)
            return rank, -(store / f'{session_id}.json').stat().st_mtime
        saved, session, request, _ = min(found, key=preference)
        reviews.append(review_activity(store, saved, session, request))
    return sorted(reviews, key=lambda review: epoch_ms(review['activityAt']), reverse=True)


def review_activity(store, saved, session, request):
    iterations = session.get('iterations') or []
    latest = iterations[-1] if iterations else None
    pending = session.get('pendingIteration')
    handoff = read_polled_json(store / f'{saved["sessionId"]}-review-handoff.json', None)
    if handoff and handoff['status'] == 'running' and handoff.get('workerPid') and not process_alive(handoff['workerPid']):
        handoff = {**handoff, 'status': 'failed', 'summary': handoff.get('summary') or 'The agent stopped before reporting back.'}
    # Time on an earlier interaction, in a tab left open on it, doesn't show the latest one.
    seen_scopes = {'full', 'thread', 'branch-start', 'target', latest and latest['id']}
    reviewed = max((end for scope, clients in (session.get('reviewTimeIntervals') or {}).items() if scope in seen_scopes
                    for intervals in clients.values() for _, end in intervals), default=0)
    finished = epoch_ms(latest and latest.get('finishedAt'))
    unseen = bool(latest) and reviewed < finished
    answered_after_approval = unseen and request and finished > epoch_ms(request.get('requestedAt'))
    failed_handoff = handoff and handoff['status'] == 'failed' and (not latest or epoch_ms(handoff.get('sentAt')) > finished)
    previous_finished = epoch_ms(iterations[-2].get('finishedAt')) if len(iterations) > 1 else 0
    answers_review = bool(latest and handoff and handoff['status'] != 'failed'
                          and previous_finished <= epoch_ms(handoff.get('sentAt')) <= epoch_ms(latest.get('startedAt') or latest.get('finishedAt')))
    if request and request['status'] in ('pending', 'working'):
        state = 'merging'
    elif request and request['status'] == 'blocked' and not answered_after_approval:
        state = 'attention'
    elif pending:
        state = 'working'
    elif handoff and handoff['status'] == 'running':
        state = 'answering'
    elif failed_handoff:
        state = 'attention'
    else:
        state = 'ready' if unseen else 'open'
    title = (session.get('mergeDraft') or {}).get('title') or ((pending or {}).get('request') or '').split('\n')[0][:200] or saved['branch']
    activity = [latest and latest.get('finishedAt'), pending and pending.get('startedAt'), handoff and handoff.get('sentAt'),
                request and request.get('requestedAt')]
    return {
        'sessionId': saved['sessionId'], 'branch': saved['branch'], 'target': saved.get('target'), 'repo': saved['repo'],
        'title': title, 'provider': (session.get('agent') or {}).get('provider'), 'state': state,
        'iterations': len(iterations),
        'latest': latest and {'id': latest['id'], 'number': latest.get('number', len(iterations)), 'summary': latest.get('summary', '')[:500],
                              'startedAt': latest.get('startedAt'), 'finishedAt': latest.get('finishedAt'), 'answersReview': answers_review},
        'pending': pending and {'id': pending['id'], 'request': pending.get('request', '')[:500], 'startedAt': pending.get('startedAt')},
        'handoff': handoff and {key: handoff.get(key) for key in ('id', 'kind', 'status', 'sentAt', 'finishedAt')} | {'summary': (handoff.get('summary') or '')[-500:]},
        'merge': request and {'id': request['id'], 'status': request['status'], 'summary': (request.get('summary') or '')[-500:]},
        'openComments': sum(1 for comment in session.get('comments') or [] if not comment.get('resolved')),
        'activityAt': max((stamp for stamp in activity if stamp), key=epoch_ms, default=None),
    }


# Claude sessions read their pause notice from here through restart_hook.py; nothing else reaches a running Claude turn.
RESTART_PAUSE_DIR = Path(os.environ.get('LOCAL_REVIEW_RESTART_PAUSE_DIR') or Path.home() / '.local' / 'state' / 'local-review' / 'restart-pause')
RESTART_BUSY_STATES = ('working', 'answering')
RESTART_SESSION = re.compile(r'[A-Za-z0-9-]{1,80}')

RESTART_PAUSE_PROMPT = (
    'The user is about to restart this computer and asked every working agent to pause. Stop at the next safe point: '
    'start no new builds, tests, demo recordings or other long commands, and stop the background commands you started. '
    'Leave the worktree as it is, uncommitted changes included, and keep the open review interaction open: do not finish it. '
    'End your turn with a short note of what is done and what remains. You will get a message to continue after the restart.')


def restart_resume_prompt(entry):
    return (f'The computer has restarted since you paused for it. Continue the task you paused on branch {entry["branch"]} in {entry["repo"]}: '
            'read your last note, check the worktree, and run again whatever the restart stopped, such as builds, tests, '
            'simulators or demo recordings. Then finish the interaction as usual.')


@contextmanager
def restart_lock(store):
    with (store / 'restart.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def restart_pause_marker(agent):
    session = (agent or {}).get('sessionId')
    return RESTART_PAUSE_DIR / f'{session}.json' if isinstance(session, str) and RESTART_SESSION.fullmatch(session) else None


def launch_restart_worker(store, review, phase):
    with (store / f'restart-{review}-{phase}-delivery.log').open('a') as log:
        return subprocess.Popen([sys.executable, str(AGENT_RUNTIME / 'agent.py'), '--restart', str(store / 'restart.json'), review, phase],
                                stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True).pid


def prepare_restart(store):
    """Ask every agent that works on a live review to pause for a restart, and remember them in `restart.json` to resume later.

    A Claude session can't be messaged during its turn, so it gets a notice that restart_hook.py hands it after its next tool
    call; Codex and Antigravity conversations take the message directly. Approvals that merge keep going."""
    reviews = active_reviews(store)
    now = datetime.now(timezone.utc).isoformat()
    added = []
    with restart_lock(store):
        plan = read_json(store / 'restart.json', None)
        if not plan or plan.get('status') != 'prepared':
            plan = {'id': secrets.token_hex(8), 'status': 'prepared', 'sessions': []}
        plan['preparedAt'] = now
        known = {entry['review'] for entry in plan['sessions']}
        for review in reviews:
            if review['state'] not in RESTART_BUSY_STATES or review['sessionId'] in known:
                continue
            session = read_json(store / f'{review["sessionId"]}.json', {})
            agent = (session.get('pendingIteration') or {}).get('agent') or session.get('agent')
            entry = {'review': review['sessionId'], 'branch': review['branch'], 'title': review['title'], 'repo': review['repo'],
                     'state': review['state'], 'agent': agent, 'pause': None, 'resume': None}
            provider = (agent or {}).get('provider')
            if provider == 'claude' and (marker := restart_pause_marker(agent)):
                RESTART_PAUSE_DIR.mkdir(parents=True, exist_ok=True)
                write_json(marker, {'message': RESTART_PAUSE_PROMPT, 'store': str(store), 'review': review['sessionId'], 'createdAt': now})
                entry['pause'] = {'status': 'waiting', 'summary': 'Claude reads the notice after its next tool call.'}
            elif provider in ORIGIN_PROVIDERS and agent.get('sessionId'):
                entry['pause'] = {'status': 'sending', 'summary': f'Sending the notice to {AGENT_LABELS[provider]}.'}
                added.append(entry)
            else:
                entry['pause'] = {'status': 'unreachable', 'summary': 'No agent conversation is recorded for this review.'}
            plan['sessions'].append(entry)
        write_json(store / 'restart.json', plan)
    start_restart_workers(store, [entry['review'] for entry in added], 'pause')
    return {'restart': read_json(store / 'restart.json', plan),
            'merging': [review['title'] for review in reviews if review['state'] == 'merging']}


def start_restart_workers(store, reviews, phase, wait=15):
    """Start a delivery worker per review, then wait up to `wait` seconds so the report shows queued messages as delivered.

    A Claude turn resumed in the background takes as long as its work, so a report can still say sending."""
    pids = []
    for review in reviews:
        try:
            pid = launch_restart_worker(store, review, phase)
            update_restart_entry(store, review, phase, workerPid=pid)
            pids.append(pid)
        except OSError as error:
            update_restart_entry(store, review, phase, status='failed', summary=f'Could not start the delivery: {error}')
    deadline = time.monotonic() + wait
    while pids and time.monotonic() < deadline:
        sending = [entry for entry in (read_json(store / 'restart.json', None) or {}).get('sessions', [])
                   if entry['review'] in reviews and (entry.get(phase) or {}).get('status') == 'sending']
        if all((entry['agent'] or {}).get('provider') == 'claude' for entry in sending):
            return
        time.sleep(.2)


def update_restart_entry(store, review, phase, **fields):
    with restart_lock(store):
        plan = read_json(store / 'restart.json', None)
        entry = next((entry for entry in (plan or {}).get('sessions', []) if entry['review'] == review), None)
        if not entry:
            return None
        entry[phase] = {**(entry.get(phase) or {}), **fields}
        write_json(store / 'restart.json', plan)
        return entry


def busy_claude_sessions():
    """Claude sessions in the middle of a turn, which a resumed turn would run alongside; none when the CLI can't say."""
    cli = shutil.which('claude')
    if not cli:
        return set()
    try:
        result = subprocess.run([cli, 'agents', '--json'], capture_output=True, text=True, timeout=15, env=claude_cli_env())
        return {item['sessionId'] for item in json.loads(result.stdout) if item.get('status') == 'busy'}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return set()


def resume_pending(entry):
    """Whether resuming still owes this entry a message: never tried, or tried and failed or interrupted."""
    resume = entry.get('resume') or {}
    return not resume or resume.get('status') == 'failed' or (resume.get('status') == 'sending' and not process_alive(resume.get('workerPid')))


def resume_after_restart(store):
    """Message every agent the last prepare paused, the way Send to agent does. Running it again retries only the
    deliveries that failed or were interrupted, such as an Antigravity conversation before the app was open."""
    started = []
    with restart_lock(store):
        plan = read_json(store / 'restart.json', None)
        if not plan or plan.get('status') not in ('prepared', 'resumed') or not any(map(resume_pending, plan['sessions'])):
            return {'restart': None, 'resumed': 0}
        live = {review['sessionId']: review for review in active_reviews(store)}
        pending = [entry for entry in plan['sessions'] if resume_pending(entry)]
        busy = busy_claude_sessions() if any((entry['agent'] or {}).get('provider') == 'claude' for entry in pending) else set()
        for entry in pending:
            if (marker := restart_pause_marker(entry['agent'])) and marker.exists():
                marker.unlink(missing_ok=True)
                entry['pause'] = {**(entry.get('pause') or {}), 'status': 'missed', 'summary': 'The agent ran no tool call before the restart.'}
            provider = (entry['agent'] or {}).get('provider')
            review = live.get(entry['review'])
            if provider not in ORIGIN_PROVIDERS or not entry['agent'].get('sessionId'):
                entry['resume'] = {'status': 'unreachable', 'summary': 'No agent conversation is recorded for this review.'}
            elif not review or review['repo'] != entry['repo'] or review['branch'] != entry['branch']:
                entry['resume'] = {'status': 'skipped', 'summary': 'The review is no longer live in its worktree: '
                                   'the worktree is gone, has another branch, was recreated, or the review merged.'}
            elif entry['agent']['sessionId'] in busy:
                entry['resume'] = {'status': 'skipped', 'summary': 'The session is still working, so it never stopped for the restart.'}
            else:
                entry['resume'] = {'status': 'sending', 'summary': f'Sending the continue message to {AGENT_LABELS[provider]}.'}
                started.append(entry['review'])
        plan.update(status='resumed', resumedAt=datetime.now(timezone.utc).isoformat())
        write_json(store / 'restart.json', plan)
    start_restart_workers(store, started, 'resume')
    return {'restart': read_json(store / 'restart.json', plan), 'resumed': len(started)}

def push_destinations(store, targets):
    """Where each target would be pushed, shown before anyone schedules a push."""
    destinations = {}
    for target in sorted(targets):
        try:
            remote, branch = push_destination(repository_root(store), target)
            destinations[target] = f'{remote}/{branch}'
        except (OSError, ValueError, subprocess.SubprocessError):
            destinations[target] = None
    return destinations


def parent_agent(with_cli=False):
    binaries = {str(Path(cli).resolve()): provider for provider, cli in (
        ('codex', os.environ.get('CODEX_CLI_PATH') or shutil.which('codex')), ('claude', shutil.which('claude'))
        ) if cli}
    pid = os.getppid()
    for _ in range(16):
        try:
            result = subprocess.run(['ps', '-ww', '-o', 'ppid=,comm=', '-p', str(pid)],
                                    capture_output=True, text=True, timeout=1)
            parent, command = result.stdout.strip().split(None, 1)
            name = Path(command).name.lower()
            provider = name if name in ('codex', 'claude') else binaries.get(command)
            if provider:
                return {'provider': provider, 'cli': command} if with_cli else provider
            pid = int(parent)
            if pid <= 1:
                break
        except (ValueError, OSError, subprocess.SubprocessError):
            break
    return None


CLAUDE_CLI_MARKERS = ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_CHILD_SESSION', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_PID',
                      'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CODEX_APP_TOOLS_PIPE_PATH', 'CODEX_INTERNAL_ORIGINATOR_OVERRIDE')


def claude_cli_env():
    # A CLI launched with these markers believes it runs inside the server's own agent session.
    return {name: value for name, value in os.environ.items() if name not in CLAUDE_CLI_MARKERS}


def claude_opens_desktop(cli, env, cwd):
    # The shared server outlives the worktree that launched it, and the CLI refuses to start from a removed directory.
    result = subprocess.run([cli, '--help'], cwd=cwd, capture_output=True, text=True, timeout=15, env=env)
    if result.returncode:
        raise ValueError(result.stderr.strip() or 'Cannot inspect Claude CLI capabilities')
    return bool(re.search(r'^\s*--desktop(?:\s|$)', result.stdout, re.M))


def detect_agent(name=CONFIG['name']):
    if os.environ.get(env_prefix(name) + '_HANDOFF') == '1':
        return None  # A merge worker must not replace the originating conversation.
    claude_session = os.environ.get('CLAUDE_CODE_SESSION_ID')
    claude = bool(claude_session) or os.environ.get('CLAUDECODE', '').lower() in ('1', 'true', 'yes', 'on')
    codex_session = os.environ.get('CODEX_THREAD_ID') or os.environ.get('CODEX_SESSION_ID')
    # Both markers can be inherited when one agent launches the other.
    active_parent = parent_agent() if claude and codex_session else None
    if claude and active_parent != 'codex':
        return {'provider': 'claude', 'sessionId': claude_session, 'cli': shutil.which('claude')}
    if codex_session:
        cli = os.environ.get('CODEX_CLI_PATH')
        if not cli:
            parent = parent_agent(with_cli=True)
            # A desktop chat can run a newer bundled CLI than the executable on PATH.
            cli = parent['cli'] if isinstance(parent, dict) and parent['provider'] == 'codex' else shutil.which('codex')
        return {'provider': 'codex', 'sessionId': codex_session,
                'cli': cli}
    if antigravity_session := os.environ.get('ANTIGRAVITY_CONVERSATION_ID'):
        # Antigravity runs each command with its conversation ID and the agentapi executable that messages it.
        return {'provider': 'antigravity', 'sessionId': antigravity_session,
                'cli': os.environ.get('ANTIGRAVITY_AGENTAPI_EXE') or shutil.which('agentapi'),
                'dataDir': os.environ.get('ANTIGRAVITY_APP_DATA_DIR') or str(ANTIGRAVITY_DATA_DIR)}
    return None


def build_identity(store, agent):
    """The agent thread's build number: allocated from 1 the first time a thread builds, then the same for every build it makes."""
    if not agent or not agent.get('sessionId'):
        return None
    thread = f'{agent["provider"]}:{agent["sessionId"]}'
    path = store / 'build-numbers.json'
    with (store / 'build-numbers.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        numbers = read_json(path, {})
        if thread not in numbers:
            numbers[thread] = max(numbers.values(), default=0) + 1
            write_json(path, numbers)
    return {'number': numbers[thread], 'provider': agent['provider'], 'sessionId': agent['sessionId'], 'label': thread}


TITLE_SCANS = {}
TITLE_SCAN_LOCK = threading.Lock()


def last_jsonl_title(path, marker, field, entry_id=None):
    # Agents append title records to growing logs; read only what was added since the last poll.
    with TITLE_SCAN_LOCK:
        try:
            size = path.stat().st_size
        except OSError:
            return None
        key = (str(path), marker)
        offset, title = TITLE_SCANS.get(key, (0, None))
        if size < offset:
            offset, title = 0, None
        try:
            with path.open('rb') as file:
                file.seek(offset)
                remaining, pending = size - offset, b''
                while remaining > 0 and (chunk := file.read(min(4 << 20, remaining))):
                    remaining -= len(chunk)
                    lines = (pending + chunk).split(b'\n')
                    pending = lines.pop()
                    for line in lines:
                        if marker not in line:
                            continue
                        try:
                            entry = json.loads(line)
                        except ValueError:
                            continue
                        value = entry.get(field) if isinstance(entry, dict) and (entry_id is None or entry.get('id') == entry_id) else None
                        if isinstance(value, str) and value.strip():
                            title = value.strip()
                offset = size - remaining - len(pending)
        except OSError:
            return title
        TITLE_SCANS[key] = (offset, title)
        return title


def antigravity_title(data_dir, conversation):
    database = data_dir / 'conversation_summaries.db'
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)) as connection:
            row = connection.execute('SELECT title FROM conversation_summaries WHERE conversation_id = ?', (conversation,)).fetchone()
    except sqlite3.Error:
        return None
    return row[0].strip() or None if row and isinstance(row[0], str) else None


def thread_title(agent):
    if not agent or not agent.get('sessionId'):
        return None
    session = agent['sessionId']
    if agent['provider'] == 'codex':
        index = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'session_index.jsonl'
        return last_jsonl_title(index, session.encode(), 'thread_name', session)
    if agent['provider'] == 'antigravity':
        return antigravity_title(Path(agent.get('dataDir') or ANTIGRAVITY_DATA_DIR), session)
    if not re.fullmatch(r'[A-Za-z0-9-]{1,80}', session):
        return None
    projects = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
    try:
        logs = sorted(projects.glob(f'*/{session}.jsonl'), key=lambda log: log.stat().st_mtime, reverse=True)
    except OSError:
        return None
    return last_jsonl_title(logs[0], b'"custom-title"', 'customTitle') if logs else None


def category(path, config=CONFIG):
    for kind in ('snapshot', 'image', 'asset-metadata', 'localization', 'generated', 'manifest', 'test', 'view'):
        if any(re.search(pattern, path, re.I) for pattern in config['files'][kind]):
            return kind
    return 'code'


def priority(path, config=CONFIG):
    """Return the (label, minimum score) that keeps this path near the top, if any."""
    kind = category(path, config)
    if kind not in ('code', 'view'):
        return None
    label = next((item.get('label', 'Prioritized path') for item in config['priority'] if re.search(item['pattern'], path)), None)
    if label:
        return label, PRIORITY_SCORE
    if kind == 'code' and any(re.search(pattern, path, re.I) for pattern in config['files']['model']):
        return 'Data model', MODEL_SCORE
    return None


SYSTEM_CA_FILES = ('/etc/ssl/cert.pem', '/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt')


def tls_context(system_ca_files=SYSTEM_CA_FILES):
    context = ssl.create_default_context()
    # Python's own store can be empty (python.org builds before "Install Certificates") or stale; the system bundle joins it.
    for path in system_ca_files:
        try:
            context.load_verify_locations(cafile=path)
            break
        except (OSError, ssl.SSLError):
            continue
    return context


def error_detail(error, secret):
    if not isinstance(error, OSError):
        frame = error.__traceback__
        while frame and frame.tb_next:
            frame = frame.tb_next
        return f'{type(error).__name__} at line {frame.tb_lineno if frame else 0}'
    text = f'{type(error).__name__}: {error}'
    return (text.replace(secret, '<JEV_API_KEY>') if secret else text)[:300]


def fallback_reason(error):
    if isinstance(error, urllib.error.HTTPError):
        return f'HTTP {error.code}'
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(cause, ssl.SSLCertVerificationError):
        return 'TLS certificate not trusted'
    if isinstance(cause, ssl.SSLError):
        return 'TLS error'
    if isinstance(cause, TimeoutError):
        return 'timeout'
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return 'invalid answer'
    return 'connection failed'


def fallback_score(path, config=CONFIG, *, comment_only=False):
    kind = category(path, config)
    if comment_only or kind in ('localization', 'generated', 'test', 'manifest', 'asset-metadata'):
        return 10
    if floor := priority(path, config):
        return floor[1]
    if kind == 'view':
        return 25
    if kind in ('snapshot', 'image'):
        return 40
    if config['files']['important'] and re.search(config['files']['important'], path, re.I):
        return 85
    return 60


def diff_rows(old, new):
    rows, old_line, new_line = [], 0, 0
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), n=4, lineterm=''):
        if line.startswith(('---', '+++')) and not rows:
            continue
        if line.startswith('@@'):
            match = re.match(r'@@ -(\d+)(?:,\d+)? \+(\d+)', line)
            old_line, new_line = map(int, match.groups())
            rows.append({'type': 'hunk', 'text': line, 'old': None, 'new': None})
            continue
        kind = {'+': 'add', '-': 'delete', ' ': 'context'}[line[0]]
        rows.append({'type': kind, 'text': line[1:], 'old': old_line if kind != 'add' else None, 'new': new_line if kind != 'delete' else None})
        old_line += kind != 'add'
        new_line += kind != 'delete'
    if not rows and old != new:
        rows.append({'type': 'hunk', 'text': 'End-of-file newline or line endings changed', 'old': None, 'new': None})
    return rows


def swift_comment_only(path, old, new, rows):
    if not path.lower().endswith('.swift'):
        return False
    changed = [row['text'].strip() for row in rows if row['type'] in ('add', 'delete')]
    if not any(changed) or not all(not line or line.startswith('//') for line in changed):
        return False
    if any(re.match(r'//+\s*(?:[\w-]+:|swift-format-ignore\b)', line) or '/*' in line or '*/' in line for line in changed):
        return False  # Tool directives can change lint, formatting or generation.
    # A line starting with // can be literal data inside a multiline string or regex.
    return not any(marker in old or marker in new for marker in (b'"""', b'#/'))


def summary_text(value, field, limit, prose=True):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit or '\n' in value.strip():
        raise ValueError(f'{field} must be one line of at most {limit} characters')
    if prose and (match := SUMMARY_FILLER.search(re.sub(r'`[^`]+`', '', value))):
        raise ValueError(f'{field} uses filler ("{match[0]}"). State what changed and why, in plain words')
    return value.strip()


def summary_fields(value, field, allowed):
    if not isinstance(value, dict):
        raise ValueError(f'{field} must be an object')
    if unknown := sorted(set(value) - set(allowed)):
        raise ValueError(f'{field} has unknown field {", ".join(unknown)}; allowed: {", ".join(allowed)}')
    return value


def summary_files(value, field):
    limit = SUMMARY_LIMITS['files']
    if not isinstance(value, list) or len(value) > limit or not all(isinstance(f, str) and 0 < len(f) <= 400 for f in value):
        raise ValueError(f'{field} must list at most {limit} repository paths')
    return value


def summary_list(data, key, limit, what):
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f'{key} must list at most {limit} {what}; keep the most consequential and name the rest in rest')
    return value


def summary_code_ref(ref, field, why=False):
    """A pointer to changed lines; the tool quotes them from the diff, so the agent never retypes code."""
    summary_fields(ref, field, ('file', 'start', 'end', 'side', 'why') if why else ('file', 'start', 'end', 'side'))
    if not isinstance(ref.get('file'), str) or not 0 < len(ref['file']) <= 400:
        raise ValueError(f'{field}.file must be a repository path')
    start, end, side = ref.get('start'), ref.get('end', ref.get('start')), ref.get('side', 'new')
    if not all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in (start, end)) or end < start:
        raise ValueError(f'{field} needs a start line and an end line at or after it')
    if end - start >= SUMMARY_LIMITS['excerpt']:
        raise ValueError(f'{field} spans {end - start + 1} lines; point at the {SUMMARY_LIMITS["excerpt"]} or fewer that matter')
    if side not in ('new', 'old'):
        raise ValueError(f'{field}.side must be new or old')
    item = {'file': ref['file'], 'start': start, 'end': end, 'side': side}
    if why:
        item['why'] = summary_text(ref.get('why'), f'{field}.why', SUMMARY_LIMITS['text'])
    return item


def validate_change_summary(data):
    """Check an agent's change summary and return it normalized: short, factual, drawable."""
    limits = SUMMARY_LIMITS
    summary_fields(data, 'Summary', ('headline', 'since', 'scope', 'rules', 'focus', 'flows', 'design', 'interface', 'snippets',
                                     'device', 'changes', 'rest'))
    result = {'headline': summary_text(data.get('headline'), 'headline', limits['headline'])}
    if data.get('since') is not None:
        result['since'] = summary_text(data['since'], 'since', limits['since'])
    if (scope := data.get('scope')) is not None:
        summary_fields(scope, 'scope', SUMMARY_SCOPE_KINDS)
        result['scope'] = {}
        for kind in SUMMARY_SCOPE_KINDS:
            items = scope.get(kind)
            if items is None:
                continue
            if not isinstance(items, list) or len(items) > limits['scope']:
                raise ValueError(f'scope.{kind} must list at most {limits["scope"]} items; keep the most consequential and fold the rest into one line')
            entries = []
            for index, entry in enumerate(items, 1):
                field = f'scope.{kind}[{index}]'
                summary_fields(entry, field, ('text', 'files'))
                entries.append({'text': summary_text(entry.get('text'), f'{field}.text', limits['text']),
                                'files': summary_files(entry.get('files', []), f'{field}.files')})
            if entries:
                result['scope'][kind] = entries
        if not result['scope'].get('asked'):
            raise ValueError('scope.asked must list what the person asked for and what was done about it')
    changes = data.get('changes')
    if changes is not None or 'scope' not in result:
        if not isinstance(changes, list) or not (0 if 'scope' in result else 1) <= len(changes) <= limits['changes']:
            raise ValueError(f'changes must list 1 to {limits["changes"]} changes, unless scope describes the change')
        result['changes'] = []
        for index, change in enumerate(changes, 1):
            summary_fields(change, f'changes[{index}]', ('kind', 'text', 'files'))
            if change.get('kind') not in SUMMARY_CHANGE_KINDS:
                raise ValueError(f'changes[{index}].kind must be one of {", ".join(SUMMARY_CHANGE_KINDS)}')
            result['changes'].append({'kind': change['kind'], 'text': summary_text(change.get('text'), f'changes[{index}].text', limits['text']),
                                      'files': summary_files(change.get('files', []), f'changes[{index}].files')})
    if (rules := summary_list(data, 'rules', limits['rules'], 'behavior rules')) is not None:
        result['rules'] = []
        for index, rule in enumerate(rules, 1):
            field = f'rules[{index}]'
            summary_fields(rule, field, ('when', 'then', 'decidedBy', 'tests'))
            if rule.get('decidedBy') not in SUMMARY_RULE_SOURCES:
                raise ValueError(f'{field}.decidedBy must be one of {", ".join(SUMMARY_RULE_SOURCES)}')
            tests = rule.get('tests', [])
            if not isinstance(tests, list) or len(tests) > limits['tests']:
                raise ValueError(f'{field}.tests must list at most {limits["tests"]} test names')
            result['rules'].append({'when': summary_text(rule.get('when'), f'{field}.when', limits['rule']),
                                    'then': summary_text(rule.get('then'), f'{field}.then', limits['rule']),
                                    'decidedBy': rule['decidedBy'],
                                    'tests': [summary_text(test, f'{field}.tests', limits['rule'], prose=False) for test in tests]})
    if (focus := summary_list(data, 'focus', limits['focus'], 'things for the reviewer to check')) is not None:
        result['focus'] = [summary_text(item, f'focus[{index}]', limits['text']) for index, item in enumerate(focus, 1)]
    if (flows := summary_list(data, 'flows', limits['flows'], 'diagrams')) is not None:
        result['flows'] = []
        for index, flow in enumerate(flows, 1):
            field = f'flows[{index}]'
            summary_fields(flow, field, ('title', 'mermaid'))
            source = flow.get('mermaid')
            if not isinstance(source, str) or not source.strip() or len(source) > limits['mermaid']:
                raise ValueError(f'{field}.mermaid must be Mermaid source of at most {limits["mermaid"]} characters')
            lines = [line.strip() for line in source.strip().splitlines() if line.strip() and not line.strip().startswith('%%')]
            if not lines or lines[0].split()[0] not in SUMMARY_MERMAID_TYPES:
                raise ValueError(f'{field}.mermaid must start with one of {", ".join(SUMMARY_MERMAID_TYPES)}')
            if any(re.match(r'(click|href|callback|classDef|class|style|linkStyle)\b', line) for line in lines) or '%%{' in source or ':::' in source:
                raise ValueError(f'{field}.mermaid must not use click handlers, links, init directives or styling (classDef, class, style, linkStyle, :::)')
            if ';' in source:
                raise ValueError(f'{field}.mermaid uses ";", which Mermaid reads as a line break; use a comma or a new line')
            result['flows'].append({'title': summary_text(flow.get('title'), f'{field}.title', limits['label']), 'mermaid': source.strip()})
    if (design := data.get('design')) is not None:
        summary_fields(design, 'design', ('title', 'nodes', 'edges'))
        nodes, edges = design.get('nodes'), design.get('edges', [])
        if not isinstance(nodes, list) or not 2 <= len(nodes) <= limits['nodes']:
            raise ValueError(f'design.nodes must list 2 to {limits["nodes"]} nodes')
        if not isinstance(edges, list) or len(edges) > limits['edges']:
            raise ValueError(f'design.edges must list at most {limits["edges"]} edges')
        result['design'] = {'nodes': [], 'edges': []}
        if 'title' in design:
            result['design']['title'] = summary_text(design['title'], 'design.title', limits['label'])
        for index, node in enumerate(nodes, 1):
            field = f'design.nodes[{index}]'
            summary_fields(node, field, ('id', 'label', 'kind', 'status', 'note', 'file'))
            if not isinstance(node.get('id'), str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,60}', node['id']):
                raise ValueError(f'{field}.id must be 1 to 60 letters, digits or _.:-')
            if any(n['id'] == node['id'] for n in result['design']['nodes']):
                raise ValueError(f'{field}.id {node["id"]} is not unique')
            if node.get('kind', 'type') not in SUMMARY_NODE_KINDS or node.get('status', 'unchanged') not in SUMMARY_STATUSES:
                raise ValueError(f'{field} kind must be one of {", ".join(SUMMARY_NODE_KINDS)} and status one of {", ".join(SUMMARY_STATUSES)}')
            item = {'id': node['id'], 'label': summary_text(node.get('label', node['id']), f'{field}.label', limits['label'], prose=False),
                    'kind': node.get('kind', 'type'), 'status': node.get('status', 'unchanged')}
            if node.get('note') is not None:
                item['note'] = summary_text(node['note'], f'{field}.note', limits['note'])
            if node.get('file') is not None:
                if not isinstance(node['file'], str) or not 0 < len(node['file']) <= 400:
                    raise ValueError(f'{field}.file must be a repository path')
                item['file'] = node['file']
            result['design']['nodes'].append(item)
        ids = {n['id'] for n in result['design']['nodes']}
        for index, edge in enumerate(edges, 1):
            field = f'design.edges[{index}]'
            summary_fields(edge, field, ('from', 'to', 'label', 'status'))
            if edge.get('from') not in ids or edge.get('to') not in ids:
                raise ValueError(f'{field} must connect two design node ids')
            if edge.get('status', 'unchanged') not in ('added', 'removed', 'unchanged'):
                raise ValueError(f'{field}.status must be one of added, removed or unchanged')
            item = {'from': edge['from'], 'to': edge['to'], 'status': edge.get('status', 'unchanged')}
            if edge.get('label') is not None:
                item['label'] = summary_text(edge['label'], f'{field}.label', limits['edge'])
            result['design']['edges'].append(item)
    for key, why in (('interface', False), ('snippets', True)):
        if (refs := summary_list(data, key, limits[key], 'line ranges')) is not None:
            result[key] = [summary_code_ref(ref, f'{key}[{index}]', why=why) for index, ref in enumerate(refs, 1)]
    if (device := summary_list(data, 'device', limits['device'], 'things to check in the running app')) is not None:
        result['device'] = []
        for index, check in enumerate(device, 1):
            field = f'device[{index}]'
            summary_fields(check, field, ('text', 'demo', 'at'))
            item = {'text': summary_text(check.get('text'), f'{field}.text', limits['text'])}
            if check.get('demo') is not None:
                item['demo'] = summary_text(check['demo'], f'{field}.demo', limits['text'], prose=False)
            if check.get('at') is not None:
                if not isinstance(check['at'], (int, float)) or isinstance(check['at'], bool) or not math.isfinite(check['at']) or check['at'] < 0:
                    raise ValueError(f'{field}.at must be the seconds into the demo where it shows')
                item['at'] = check['at']
            result['device'].append(item)
    if (rest := summary_list(data, 'rest', limits['rest'], 'minor changes')) is not None:
        result['rest'] = [summary_text(item, f'rest[{index}]', limits['text']) for index, item in enumerate(rest, 1)]
    return result


TEST_DECLARATIONS = (re.compile(r'\bfunc\s+(test\w*)\s*\('), re.compile(r'@Test\s*\(\s*"([^"]+)"'), re.compile(r'\bdef\s+(test_\w+)'),
                     re.compile(r'^\s*(?:test|it)\s*\(\s*[\'"`]([^\'"`]+)'), re.compile(r'^\s*test\s+"([^"]+)"'))


def added_tests(rows):
    """Names of the tests a diff adds: XCTest and Swift Testing functions, pytest, node:test or Jest, and ExUnit."""
    names, after_attribute = [], False
    for row in rows:
        if row['type'] != 'add':
            after_attribute = False
            continue
        text = row['text']
        if match := next((m for pattern in TEST_DECLARATIONS if (m := pattern.search(text))), None):
            names.append(match[1])
            after_attribute = False
            continue
        function = re.search(r'\bfunc\s+(\w+)\s*\(', text)
        if function and (after_attribute or re.match(r'\s*@Test\b', text)):
            names.append(function[1])
            after_attribute = False
        elif re.match(r'\s*@Test\b', text):
            # A multi-line @Test(arguments: ...) attribute runs until the function it marks.
            after_attribute = True
        elif function:
            after_attribute = False
    return list(dict.fromkeys(names))


def excerpt_rows(old, new, side, start, end):
    """The diff rows for one line range of a file, with deletions kept where they sit between the range's new lines."""
    old_lines, new_lines = old.splitlines(), new.splitlines()
    if end > len(new_lines if side == 'new' else old_lines):
        return None
    lines = list(difflib.unified_diff(old_lines, new_lines, n=max(len(old_lines), len(new_lines)), lineterm=''))
    # One hunk covers the whole file, so only the first three lines are headers; a body line can start with --- or +++.
    body = lines[3:] if lines else [' ' + text for text in new_lines]
    rows, old_line, new_line = [], 1, 1
    for line in body:
        kind = {'+': 'add', '-': 'delete', ' ': 'context'}.get(line[:1])
        if kind is None:
            continue
        rows.append({'type': kind, 'text': line[1:], 'old': old_line if kind != 'add' else None, 'new': new_line if kind != 'delete' else None,
                     'anchor': new_line})
        old_line += kind != 'add'
        new_line += kind != 'delete'
    number = 'new' if side == 'new' else 'old'
    picked = [row for row in rows if (row[number] is not None and start <= row[number] <= end)
              or (side == 'new' and row['type'] == 'delete' and start <= row['anchor'] <= end)]
    return [{key: row[key] for key in ('type', 'text', 'old', 'new')} for row in picked]


def resolve_summary_code(summary, files, blobs, submodule_blob=None):
    """Quote every interface and snippet range from the branch diff; a range must exist and touch a changed line.
    A path inside a pinned submodule is read at the submodule's old and new commits through submodule_blob."""
    by_path = {file['path']: file for file in files}
    for key in ('interface', 'snippets'):
        for index, ref in enumerate(summary.get(key, []), 1):
            field = f'{key}[{index}]'
            file = by_path.get(ref['file'])
            parent = None if file else next((f for f in files if f['submodule'] and ref['file'].startswith(f['path'] + '/')), None)
            if parent and submodule_blob:
                inner = ref['file'][len(parent['path']) + 1:]
                commits = [blobs[parent['id']][side].decode().strip() for side in ('old', 'new')]
                old, new = (submodule_blob(parent['path'], commit, inner) if commit else b'' for commit in commits)
                fingerprint = digest(old + b'\0' + new)
            elif file and not (file['binary'] or file['limited'] or file['submodule']):
                old, new, fingerprint = blobs[file['id']]['old'], blobs[file['id']]['new'], file['fingerprint']
            elif file:
                raise ValueError(f'{field}.file {ref["file"]} has no text diff to quote')
            else:
                raise ValueError(f'{field}.file {ref["file"]} is not changed on this branch')
            rows = excerpt_rows(old.decode(errors='replace'), new.decode(errors='replace'), ref['side'], ref['start'], ref['end'])
            if rows is None:
                raise ValueError(f'{field} lines {ref["start"]}-{ref["end"]} run past the end of {ref["file"]} ({ref["side"]} side)')
            if not any(row['type'] != 'context' for row in rows):
                raise ValueError(f'{field} lines {ref["start"]}-{ref["end"]} ({ref["side"]} side) of {ref["file"]} contain no changed line')
            ref['rows'], ref['fingerprint'] = rows, fingerprint
    return summary


def read_module_graph(data):
    """Normalize a module graph command's output to node attributes and a set of edges."""
    if not isinstance(data, dict) or not isinstance(data.get('nodes', []), list) or not isinstance(data.get('edges', []), list):
        raise ValueError('The module graph command must print {"nodes": [...], "edges": [...]}')
    nodes = {}
    for node in data.get('nodes', []):
        if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not node['id']:
            raise ValueError('Each module graph node needs a string id')
        nodes[node['id']] = {'module': str(node.get('module') or node['id']), 'group': str(node.get('group') or '')}
    edges = set()
    for edge in data.get('edges', []):
        if not isinstance(edge, dict) or not isinstance(edge.get('from'), str) or not isinstance(edge.get('to'), str):
            raise ValueError('Each module graph edge needs string from and to ids')
        edges.add((edge['from'], edge['to']))
        for end in (edge['from'], edge['to']):
            nodes.setdefault(end, {'module': end, 'group': ''})
    return nodes, edges


def diff_module_graphs(before, after):
    """Changed modules, their changed nodes and dependencies, and the totals on each side."""
    (old_nodes, old_edges), (new_nodes, new_edges) = before, after
    added_edges, removed_edges = sorted(new_edges - old_edges), sorted(old_edges - new_edges)
    attributes = {**old_nodes, **new_nodes}
    old_groups = {info['module']: info['group'] for info in old_nodes.values()}
    new_groups = {info['module']: info['group'] for info in new_nodes.values()}
    changed = {}
    # A module's status and group come from both sides' module maps, never from whichever target is visited first.
    def module(name):
        if name not in changed:
            old, new = old_groups.get(name), new_groups.get(name)
            status = 'added' if name not in old_groups else 'removed' if name not in new_groups else 'moved' if old != new else 'changed'
            changed[name] = {'name': name, 'group': new if name in new_groups else old, 'status': status, 'targets': {}}
            if status == 'moved':
                changed[name]['from'] = old
        return changed[name]
    def target(node_id):
        status = 'added' if node_id not in old_nodes else 'removed' if node_id not in new_nodes else 'changed'
        return module(attributes[node_id]['module'])['targets'].setdefault(node_id, {'id': node_id, 'status': status, 'added': [], 'removed': []})
    for node_id in sorted(set(old_nodes) ^ set(new_nodes)):
        target(node_id)
    # A module emptied or created by moving targets has no target of its own in the diff.
    for name in sorted(set(old_groups) ^ set(new_groups)):
        module(name)
    # A target whose module or group changed moved, even when its dependencies did not.
    for node_id in sorted(set(old_nodes) & set(new_nodes)):
        if old_nodes[node_id] != new_nodes[node_id]:
            old = old_nodes[node_id]
            target(node_id).update(status='moved', **{'from': f'{old["group"]}/{old["module"]}' if old['group'] else old['module']})
    for source, dependency in added_edges:
        target(source)['added'].append(dependency)
    for source, dependency in removed_edges:
        target(source)['removed'].append(dependency)
    groups = {group: 0 for group in (*old_groups.values(), *new_groups.values())}
    for group in new_groups.values():
        groups[group] += 1
    involved = {end for edge in added_edges + removed_edges for end in edge} | (set(old_nodes) ^ set(new_nodes))
    order = {'added': 0, 'removed': 1, 'moved': 2, 'changed': 3}
    return {
        'before': {'modules': len(old_groups), 'nodes': len(old_nodes), 'edges': len(old_edges)},
        'after': {'modules': len(new_groups), 'nodes': len(new_nodes), 'edges': len(new_edges)},
        'groups': groups,
        'modules': [{**module, 'targets': sorted(module['targets'].values(), key=lambda t: (order[t['status']], t['id']))}
                    for module in sorted(changed.values(), key=lambda m: (m['group'], order[m['status']], m['name']))],
        'edges': {'added': [list(edge) for edge in added_edges], 'removed': [list(edge) for edge in removed_edges]},
        'nodes': {node_id: {**attributes[node_id], 'status': 'added' if node_id not in old_nodes else 'removed' if node_id not in new_nodes else 'unchanged'}
                  for node_id in sorted(involved)},
    }


class Review:
    def __init__(self, repo, target, state_dir=None, auto_rank=True, saved=None, identity_only=False):
        self.repo = Path(repo).resolve()
        self.target = target
        self.auto_rank = auto_rank
        self.historical = {}
        common = Path(saved['common']) if saved else Path(self.git('rev-parse', '--path-format=absolute', '--git-common-dir').strip())
        self.common = common
        self.config = load_config(self.repo if self.repo.exists() else common.parent)
        self.store = state_dir or common / self.config['name']
        self.store.mkdir(parents=True, exist_ok=True)
        self.settings = {**DEFAULTS, **read_json(self.store / 'settings.json', {})}
        self.cache = read_json(self.store / 'scores.json', {})
        self.lock = threading.RLock()
        self.files = []
        self.blobs = {}
        self.job = {'status': 'idle', 'log': ''}
        # The serving process's token; demo URLs are signed with it. None outside a server.
        self.media_secret = None
        self.ranking = {'status': 'idle', 'fallbacks': 0, 'reasons': {}}
        self.rank_again = False
        self.definitions = {}
        self.module_graphs = {}
        if saved:
            self.branch, self.session_id = saved['branch'], saved['sessionId']
            self.head, self.target_head = saved['head'], saved['targetHead']
            self.session = read_json(self.store / f'{self.session_id}.json', {'comments': [], 'viewed': {}, 'iterations': [], 'mergeDraft': {}})
            captured = self.capture(saved['base'], saved['tree'])
            self.base, self.files, self.blobs, self.revision = captured[2:]
            if self.worktree_available():
                self.remember_branch_start()
            self.apply_scores()
        elif identity_only:
            # Reads which review this worktree has without capturing a diff or recording anything for it.
            self.branch = self.git('branch', '--show-current').strip()
            self.session_id = self.review_identity(self.branch)
            self.session = read_json(self.store / f'{self.session_id}.json', {})
        else:
            self.git('rev-parse', '--verify', target + '^{commit}')
            self.refresh()

    def git(self, *args, binary=False, check=True, data=None):
        result = subprocess.run([git_executable(), *args] if self.repo.exists() else [git_executable(), '--git-dir', str(self.common), *args],
                                cwd=self.repo if self.repo.exists() else self.common, input=data, capture_output=True, timeout=30)
        if check and result.returncode:
            raise ValueError(result.stderr.decode(errors='replace').strip())
        return result.stdout if binary else result.stdout.decode(errors='replace')

    def work_blob(self, path):
        file = self.repo / path
        if file.is_symlink():
            return os.readlink(file).encode()
        if not file.resolve().is_relative_to(self.repo):
            raise ValueError('Path escapes the worktree')
        if file.is_dir():
            result = subprocess.run([git_executable(), '-C', str(file), 'rev-parse', 'HEAD'], capture_output=True, timeout=10)
            return result.stdout
        return file.read_bytes() if file.is_file() else b''

    def lfs_blob(self, blob):
        if blob.startswith(b'version https://git-lfs.github.com/spec/v1\n'):
            match = re.search(rb'oid sha256:([a-f0-9]{64})\n', blob)
            if match:
                oid = match[1].decode()
                file = self.common / 'lfs/objects' / oid[:2] / oid[2:4] / oid
                if file.is_file():
                    return file.read_bytes()
        return blob

    def capture(self, before=None, after=None):
        head = after or self.git('rev-parse', 'HEAD').strip()
        target_head = before or self.git('rev-parse', self.target).strip()
        base = before or self.git('merge-base', self.target, 'HEAD').strip()
        names = self.git('diff', '--name-status', '--no-ext-diff', '--no-renames', '-z', base, *([after] if after else []), '--', binary=True).split(b'\0')
        changed = [(names[i].decode(), names[i + 1].decode('utf-8', 'surrogateescape')) for i in range(0, len(names) - 1, 2)]
        untracked = [] if after else self.git('ls-files', '--others', '--exclude-standard', '-z', binary=True).split(b'\0')
        changed += [('?', path.decode('utf-8', 'surrogateescape')) for path in untracked if path]
        # Two tree listings and one cat-file process read every side, instead of up to three Git calls per file.
        old_entries = tree_entries(self.git, base) if changed else {}
        new_entries = tree_entries(self.git, after) if after and changed else {}
        sides = [(old_entries.get(path) if status not in ('A', '?') else None, new_entries.get(path) if status != 'D' else None) for status, path in changed]
        contents = read_blobs(self.git, [entry[2] for pair in sides for entry in pair if entry and entry[1] == 'blob'])
        blob = lambda entry: contents[entry[2]] if entry and entry[1] == 'blob' else b''
        files, blobs = [], {}
        for status, path in sorted(changed, key=lambda item: item[1]):
            old = blob(old_entries.get(path)) if status not in ('A', '?') else b''
            tree_entry = new_entries.get(path) if after and status != 'D' else None
            if after and status != 'D' and not tree_entry:
                raise ValueError(f'{path} is missing from snapshot {after}')
            submodule = bool(tree_entry and tree_entry[0] == 0o160000) if after else (self.repo / path).is_dir() and not (self.repo / path).is_symlink()
            # A saved tree's gitlink names a commit inside the submodule, which cat-file cannot read here.
            new = (blob(tree_entry) if after else self.work_blob(path)) if status != 'D' and not submodule else b''
            submodule_dirty = False
            if submodule:
                old = (old_entries[path][2] + '\n').encode() if status not in ('A', '?') and path in old_entries else b''
                if after:
                    new = (tree_entry[2] + '\n').encode()
                else:
                    new = self.work_blob(path)
                    result = subprocess.run([git_executable(), '-C', str(self.repo / path), 'status', '--porcelain'], capture_output=True, timeout=30)
                    submodule_dirty = bool(result.returncode or result.stdout)
            # Executable-bit and symlink changes matter even with identical bytes.
            # Working files use Git's modes, so they fingerprint like a snapshot of them.
            if after:
                mode = tree_entry[0] if tree_entry else 0
            elif submodule:
                mode = 0o160000
            elif (self.repo / path).is_symlink():
                mode = 0o120000
            elif (self.repo / path).exists():
                mode = 0o100755 if (self.repo / path).stat().st_mode & 0o100 else 0o100644
            else:
                mode = 0
            # Git LFS stores pointers; compare the image bytes that the reviewer sees.
            old, new = self.lfs_blob(old), self.lfs_blob(new)
            file_id = digest(path.encode('utf-8', 'surrogateescape'))[:20]
            fingerprint = digest(old + b'\0' + new + b'\0' + str(mode).encode())
            kind = category(path, self.config)
            image = Path(path).suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp')
            binary = image or b'\0' in old[:8192] + new[:8192]
            limited = not binary and max(len(old), len(new)) > MAX_TEXT
            rows = [] if binary or limited else diff_rows(old.decode(errors='replace'), new.decode(errors='replace'))
            comment_only = (status == 'M' and old_entries[path][0] == mode and mode in (0o100644, 0o100755)
                            and swift_comment_only(path, old, new, rows))
            patch = '\n'.join(('+' if row['type'] == 'add' else '-' if row['type'] == 'delete' else ' ') + row['text'] for row in rows)
            files.append({'id': file_id, 'path': path, 'status': status, 'kind': kind, 'image': image,
                          'binary': binary, 'limited': limited, 'submodule': submodule, 'submoduleDirty': submodule_dirty, 'fingerprint': fingerprint, 'patch': patch,
                          'rows': rows, 'added': sum(row['type'] == 'add' for row in rows), 'commentOnly': comment_only,
                          'deleted': sum(row['type'] == 'delete' for row in rows),
                          'score': fallback_score(path, self.config, comment_only=comment_only), 'scorer': 'Fallback'})
            blobs[file_id] = {'old': old, 'new': new}
        revision = digest(json.dumps([head, target_head, [(f['path'], f['fingerprint']) for f in files]]).encode())
        return head, target_head, base, files, blobs, revision

    def score_key(self, file):
        return digest(('jev-review-v1' + file['path'] + file['fingerprint'] + self.settings['rubric']).encode())

    def refresh(self):
        with self.lock:
            if not self.repo.exists():
                return  # Removed worktrees retain their last saved diff and interaction trees.
            if self.job['status'] == 'running':
                raise ValueError('Wait for the merge to finish')
            self.config = load_config(self.repo)
            self.settings = {**DEFAULTS, **read_json(self.store / 'settings.json', {})}
            self.cache = read_json(self.store / 'scores.json', {})
            self.head, self.target_head, self.base, self.files, self.blobs, self.revision = self.capture()
            self.definitions = {}
            self.module_graphs = {}  # Refresh also picks up a changed graph command.
            self.historical.clear()
            if self.job['status'] == 'failed':
                self.job = {'status': 'idle', 'log': ''}
            branch = self.git('branch', '--show-current').strip()
            self.branch = branch
            self.session_id = self.review_identity(branch)
            self.session = read_json(self.store / f'{self.session_id}.json', {'comments': [], 'viewed': {}})
            self.session.setdefault('iterations', [])
            self.session.setdefault('mergeDraft', {'title': '', 'description': ''})
            self.remember_branch_start()
            self.apply_scores()
            self.start_ranking()

    def remember_branch_start(self):
        if self.session.get('branchStart') or not self.branch or self.branch == self.target:
            return
        entries = self.git('reflog', 'show', '--format=%H%x00%gs', 'refs/heads/' + self.branch, check=False).splitlines()
        if not entries:
            return
        commit, _, message = entries[-1].partition('\0')
        if not message.startswith('branch: Created from '):
            return  # An expired creation entry cannot be reconstructed from today's merge base.
        self.git('update-ref', f'refs/{self.config["name"]}/{self.session_id}/branch-start', commit)
        self.session['branchStart'] = commit
        self.save_session('branchStart')

    def worktree_created(self):
        # Merging removes a Worktrunk worktree; recreating it reuses the path and branch name but not this file.
        marker = Path(self.git('rev-parse', '--path-format=absolute', '--git-dir').strip()) / 'commondir'
        try:
            return datetime.fromtimestamp(marker.stat().st_mtime, timezone.utc)
        except OSError:
            return None  # The main worktree has no per-worktree administrative directory.

    def review_identity(self, branch):
        legacy = digest((str(self.repo) + branch + self.target).encode())[:24]
        created = self.worktree_created()
        if created is None:
            return legacy
        current = digest((str(self.repo) + branch + self.target + '\0' + created.isoformat()).encode())[:24]
        if (self.store / f'{current}.json').exists():
            return current
        session = read_json(self.store / f'{legacy}.json', None)
        request = read_json(self.store / f'{legacy}-merge-request.json', None)
        if session is None and request is None and not (self.store / 'reviews' / f'{legacy}.json').exists():
            return current  # Never reviewed before, so no existing link or data needs the legacy identity.
        iterations = (session or {}).get('iterations', [])
        def earlier(stamp):
            try:
                return datetime.fromisoformat(stamp) < created
            except (TypeError, ValueError):
                return False
        if not earlier((request or {}).get('requestedAt')) and not any(earlier(item.get('finishedAt')) for item in iterations):
            return legacy  # Reviews started before identities included the worktree keep their links and data.
        # A previous worktree with this name owns the legacy review; carry over only this worktree's interactions.
        carried = [item for item in iterations if not earlier(item.get('finishedAt'))]
        pending = (session or {}).get('pendingIteration')
        if pending:
            # An interaction begins only after the previous one finished, so one recorded before startedAt existed follows the latest finished one.
            started = pending.get('startedAt') or max((item['finishedAt'] for item in iterations if item.get('finishedAt')), default=None)
            if started is None or earlier(started):
                pending = None  # Another agent's unfinished interaction in the previous worktree must not block this one.
        if carried or pending:
            fresh = {'comments': [], 'viewed': {}, 'iterations': [{**item, 'number': number} for number, item in enumerate(carried, 1)],
                     'mergeDraft': session['mergeDraft'] if carried else {'title': '', 'description': ''}}
            if pending:
                fresh['pendingIteration'] = pending
            for key in ('agent', 'threadId'):
                if key in session:
                    fresh[key] = session[key]
            write_json(self.store / f'{current}.json', fresh)
        return current

    def apply_scores(self, files=None):
        files = self.files if files is None else files
        for file in files:
            if file.get('commentOnly') or file['kind'] in ('asset-metadata', 'image'):
                continue
            score = self.cache.get(self.score_key(file))
            if score is not None:
                file.update(**score, scorer='Jev')
            if floor := priority(file['path'], self.config):
                file.update(score=max(file['score'], floor[1]), priority=floor[0])
        files.sort(key=lambda file: (-file['score'], file['path']))

    def view(self, iteration=None):
        if not iteration or iteration == 'full':
            return self.files, self.blobs, self.revision, self.base
        if iteration in ('branch-start', 'target'):
            if iteration not in self.historical:
                before = self.session.get('branchStart') if iteration == 'branch-start' else self.git('rev-parse', self.target + '^{commit}').strip()
                if not before:
                    raise ValueError('The branch creation commit is unavailable. Use Latest local target or Full diff.')
                saved = read_json(self.store / 'reviews' / f'{self.session_id}.json', {})
                after = self.snapshot('comparison-live') if self.worktree_available() else saved['tree']
                self.historical[iteration] = self.capture(before, after)
                self.start_ranking()
            captured = self.historical[iteration]
            self.apply_scores(captured[3])
            return captured[3], captured[4], captured[5], captured[2]
        if iteration == 'thread':
            return self.thread_view()
        item = next((i for i in self.session['iterations'] if i['id'] == iteration), None)
        if item is None:
            raise ValueError('Unknown interaction iteration')
        if iteration not in self.historical:
            captured = self.capture(item['before'], item['after'])
            self.historical[iteration] = captured
            if len(self.historical) > 3:
                self.historical.pop(next(iter(self.historical)))
            self.start_ranking()
        captured = self.historical[iteration]
        self.apply_scores(captured[3])
        return captured[3], captured[4], captured[5], captured[2]

    def thread_iterations(self):
        agent = self.origin_agent()
        items = [*self.session['iterations']]
        if pending := self.session.get('pendingIteration'):
            items.append(pending)
        return [item for item in items if agent and agent.get('sessionId') and (item.get('agent') or {}).get('provider') == agent['provider']
                and (item.get('agent') or {}).get('sessionId') == agent['sessionId']]

    def worktree_available(self):
        return self.repo.exists() and self.git('branch', '--show-current').strip() == self.branch

    def thread_view(self):
        items = self.thread_iterations()
        if not items:
            raise ValueError('This review has no recorded interaction baseline. Use Full diff.')
        if 'thread' not in self.historical:
            saved = read_json(self.store / 'reviews' / f'{self.session_id}.json', {})
            after = self.snapshot('thread-live') if self.worktree_available() else saved['tree']
            items = [{**item, 'after': item.get('after', after)} for item in items]
            # Undo only this chat's recorded edits in a private index. Dependencies imported
            # between interactions remain on both sides, including edits in the same file.
            with tempfile.TemporaryDirectory(dir=self.store) as directory:
                env = {**os.environ, 'GIT_INDEX_FILE': str(Path(directory) / 'index')}
                def git(*args, data=None):
                    result = subprocess.run([git_executable(), '--git-dir', str(self.common), *args], env=env,
                                            input=data, capture_output=True, timeout=60)
                    if result.returncode:
                        raise ValueError('Cannot isolate recorded thread changes after overlapping updates. Use Full diff. ' + result.stderr.decode(errors='replace').strip())
                    return result.stdout
                git('read-tree', after)
                for item in reversed(items):
                    patch = self.git('diff', '--binary', '--full-index', '--unified=0', '--no-ext-diff', '--no-renames', item['before'], item['after'], binary=True)
                    if patch:
                        git('apply', '--cached', '--reverse', '--unidiff-zero', data=patch)
                before = git('write-tree').decode().strip()
            self.historical['thread'] = self.capture(before, after)
            self.start_ranking()
        captured = self.historical['thread']
        self.apply_scores(captured[3])
        return captured[3], captured[4], captured[5], captured[2]

    def approval_revision(self):
        # Approval follows reviewed file content; the target can advance before the worker rebases.
        return digest(json.dumps(sorted((file['path'], file['fingerprint']) for file in self.files)).encode())

    def state(self, iteration=None, merge_id=None):
        with self.lock:
            self.settings = {**DEFAULTS, **read_json(self.store / 'settings.json', {})}
            files, _, revision, base = self.view(iteration)
            scope = iteration or 'full'
            comments = [c for c in self.session['comments'] if c.get('scope', 'full') == scope]
            viewed = {k.split(':', 1)[-1]: v for k, v in self.session['viewed'].items() if k.startswith(scope + ':') or (scope == 'full' and ':' not in k)}
            live = self.worktree_available()
            clean = not self.git('status', '--porcelain', '--untracked-files=all').strip() if live else True
            agent = self.origin_agent()
            merge_blocker = self.merge_blocker(merge_id)
            return {'repo': str(self.repo), 'branch': self.branch, 'target': self.target, 'head': self.head,
                    'base': base, 'revision': revision, 'scope': scope, 'files': [{k: v for k, v in f.items() if k not in ('patch', 'rows')} for f in files],
                    'reviewTime': self.review_time(),
                    'settings': self.settings, 'session': {'comments': comments, 'viewed': viewed}, 'job': self.job, 'ranking': self.ranking,
                    'iterations': self.session['iterations'], 'pendingIteration': self.session.get('pendingIteration'),
                    'threadScopeAvailable': bool(self.thread_iterations()),
                    'branchStart': self.session.get('branchStart'),
                    'sessionId': self.session_id,
                    'threadId': self.session.get('threadId'),
                    'agent': agent,
                    'conversation': None if merge_id else self.conversation_link(self.scope_author(scope)),
                    'threadTitle': thread_title(agent) or self.session['mergeDraft'].get('title') or None,
                    'mergeRequest': (request := self.merge_request(merge_id)) and {**self.queued_request(request), 'withdrawable': withdrawable(self.store, request)},
                    'handoff': None if merge_id else self.handoff_state(),
                    'merge': {'revision': self.approval_revision(), 'fileCount': len(self.files), 'unresolved': sum(not c['resolved'] for c in self.session['comments']), 'draft': self.session['mergeDraft'],
                              'keepCommits': (keep := bool(self.session['mergeDraft'].get('keepCommits'))),
                              'commits': self.drafted_commits() if keep else []},
                    'dirty': not clean, 'jevAvailable': bool(os.environ.get('JEV_API_KEY')),
                    'tool': self.tool_info(),
                    'simulator': self.simulator() if live else None,
                    'demos': self.demo_state(iteration),
                    'run': self.run_state(live),
                    'mergeBlocker': merge_blocker,
                    'discardBlocker': self.discard_blocker(merge_id),
                    # Pages loaded before the server upgraded still read canMerge.
                    'canMerge': merge_blocker is None}

    def feedback(self):
        directory = self.store / 'feedback'
        return {'directory': str(directory), 'entries': [{'status': 'open', **read_json(path, {})} for path in sorted(directory.glob('*.json'), reverse=True)]}

    def set_feedback_status(self, entry_id, implemented):
        if not isinstance(entry_id, str) or not re.fullmatch(r'[0-9a-f]{32}', entry_id) or type(implemented) is not bool:
            raise ValueError('Unknown feedback')
        paths = list((self.store / 'feedback').glob(f'*-{entry_id}.json'))
        if len(paths) != 1:
            raise ValueError('Unknown feedback')
        entry = read_json(paths[0], {})
        for key in ('implementedAt', 'implementedBranch'):
            entry.pop(key, None)
        entry['status'] = 'implemented' if implemented else 'open'
        if implemented:
            entry.update(implementedAt=datetime.now(timezone.utc).isoformat(), implementedBranch=self.branch or None)
        write_json(paths[0], entry)
        return self.feedback()

    def save_feedback(self, text, file_id=None, iteration=None, context=None):
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 10000:
            raise ValueError('Feedback must contain 1–10000 characters')
        if context is not None and not valid_feedback_context(context):
            raise ValueError('Invalid feedback context')
        file = self.file(file_id, iteration) if file_id is not None else None
        if file_id is not None and file is None:
            if not isinstance(file_id, str) or not re.fullmatch(r'[0-9a-f]{20}', file_id):
                raise ValueError('Invalid feedback file')
            # Tool feedback is repository-wide; a stale optional file must not discard it.
            file = next((f for f in self.files if f['id'] == file_id), None)
        entry = {'id': secrets.token_hex(16), 'createdAt': datetime.now(timezone.utc).isoformat(),
                 'text': text.strip(), 'branch': self.branch, 'target': self.target,
                 'scope': iteration or 'full', 'revision': self.revision,
                 'repo': str(self.repo), 'sessionId': self.session_id, 'path': file['path'] if file else None,
                 'release': RELEASE, 'context': context}
        write_json(self.store / 'feedback' / (entry['createdAt'].replace(':', '-') + '-' + entry['id'] + '.json'), entry)
        return self.feedback()

    def simulator(self):
        if sys.platform != 'darwin':
            return None
        settings = self.config['simulator']
        metadata = self.repo / settings['metadata']
        if not metadata.is_file() or not metadata.resolve().is_relative_to(self.repo):
            return None
        try:
            values = dict(line.split('=', 1) for line in metadata.read_text().splitlines() if '=' in line)
            udid = shlex.split(values.get(settings['udid-key'], ''))
            if len(udid) != 1 or not re.fullmatch(r'[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}', udid[0]):
                return None
            name = ' '.join(shlex.split(values.get(settings['name-key'], 'Worktree simulator')))
            return {'id': udid[0], 'name': name, 'url': 'devices:///manage/select?id=' + udid[0]}
        except ValueError:
            return None

    def simctl(self, *args):
        result = subprocess.run(['xcrun', 'simctl', *args], cwd=self.repo, capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise ValueError('simctl failed: ' + (result.stderr.strip() or result.stdout.strip())[-2000:])
        return result.stdout

    def simulator_device(self):
        """The worktree's assigned simulator and its simctl device entry; never another device."""
        simulator = self.simulator()
        if not simulator:
            raise ValueError('This worktree has no assigned macOS simulator')
        try:
            groups = json.loads(self.simctl('list', 'devices', '--json'))['devices'].values()
        except (ValueError, KeyError, AttributeError):
            raise ValueError('simctl returned an unreadable device list')
        device = next((d for devices in groups for d in devices
                       if d.get('udid', '').lower() == simulator['id'].lower() and d.get('isAvailable', True)), None)
        if device is None:
            raise ValueError('The assigned simulator is unavailable or was removed. Recreate it with the worktree.')
        return simulator, device

    def open_simulator(self):
        simulator, device = self.simulator_device()
        if device.get('state') != 'Booted':
            self.simctl('boot', simulator['id'])
        # Simulator.app has no per-device argument; Xcode's Devices window selects the exact device.
        result = subprocess.run(['/usr/bin/open', simulator['url']], capture_output=True, text=True, timeout=15)
        if result.returncode:
            raise ValueError('Could not open Xcode Devices: ' + result.stderr.strip()[-2000:])
        return simulator

    def trigger_dev_menu(self):
        simulator, device = self.simulator_device()
        if device.get('state') != 'Booted':
            raise ValueError(f'{simulator["name"]} is not booted. Launch the app on it before triggering Dev Menu.')
        simulator = self.open_simulator()
        self.simctl('spawn', simulator['id'], 'notifyutil', '-p', 'com.apple.UIKit.SimulatorShake')
        return simulator

    def demo_directory(self):
        # The Git common directory keeps recordings outside the diff and after the worktree is removed.
        return self.store / 'demos' / self.session_id

    def saved_demos(self):
        return read_json(self.store / f'{self.session_id}.json', self.session).get('demos', [])

    def edit_session(self, change):
        """Apply change to the latest saved session under its lock, so concurrent CLI calls never drop an entry."""
        path = self.store / f'{self.session_id}.json'
        with (self.store / f'{self.session_id}.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            latest = read_json(path, dict(self.session))
            result = change(latest)
            write_json(path, latest)
            self.session = latest
        return result

    @staticmethod
    def validate_demo_title(title):
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200 or '\n' in title or '\r' in title:
            raise ValueError('Name the demo scenario in 1–200 characters on one line')
        return title.strip()

    def add_demo(self, title, source, recording=None):
        """Keep a finished movie as a demo of this review; a recording's temporary file is moved, any other file copied."""
        title = self.validate_demo_title(title)
        source = Path(source).expanduser().resolve()
        if not source.is_file() or source.suffix.lower() not in DEMO_TYPES:
            raise ValueError('Attach a .mov, .mp4 or .m4v movie file')
        size = source.stat().st_size
        if not 0 < size <= MAX_DEMO:
            raise ValueError('Demo movies must be between 1 byte and 4 GB')
        try:
            duration = movie_duration(source)
        except (OSError, struct.error):
            duration = None
        if duration is None:
            raise ValueError(f'{source.name} is not a finished QuickTime or MPEG-4 movie')
        demo_id = (recording or {}).get('id') or secrets.token_hex(8)
        directory = self.demo_directory()
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / (demo_id + source.suffix.lower())
        if recording:
            source.replace(target)
        else:
            shutil.copyfile(source, target)
        pending = (self.session.get('pendingIteration') or {}).get('id')
        demo = {'id': demo_id, 'title': title, 'file': target.name, 'bytes': size, 'durationSeconds': round(duration, 2),
                'recordedAt': (recording or {}).get('startedAt') or datetime.now(timezone.utc).isoformat(),
                # Interaction boundaries are recorded, never inferred: a demo outside one belongs to none.
                'iteration': (recording or {}).get('iteration', pending),
                'source': 'simulator' if recording else 'file', 'device': (recording or {}).get('device'),
                'appearance': (recording or {}).get('appearance')}
        if recording:
            demo.update(statusBar=recording.get('statusBar'), textSize=recording.get('textSize'))
            if recording.get('verified'):
                demo['verified'] = recording['verified']
            if recording.get('appLog'):
                demo['log'] = recording['appLog']
            if recording.get('logError'):
                demo['logError'] = recording['logError']
        if (recording or {}).get('checks'):
            demo['checks'] = recording['checks']
        self.edit_session(lambda session: session.setdefault('demos', []).append(demo))
        return demo

    def remove_demo(self, demo_id):
        def remove(session):
            demo = next((d for d in session.get('demos', []) if d['id'] == demo_id), None)
            if demo is None:
                raise ValueError('Unknown demo')
            session['demos'].remove(demo)
            return demo
        demo = self.edit_session(remove)
        (self.demo_directory() / demo['file']).unlink(missing_ok=True)
        if demo.get('log'):
            (self.demo_directory() / demo['log']['file']).unlink(missing_ok=True)
        return demo

    def skip_demo(self, reason):
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 2000:
            raise ValueError('Explain in at most 2000 characters why this change needs no demo')
        skipped = {'reason': reason.strip(), 'iteration': (self.session.get('pendingIteration') or {}).get('id'),
                   'at': datetime.now(timezone.utc).isoformat()}
        self.edit_session(lambda session: session.update(demoSkipped=skipped))
        return skipped

    def demo_recording(self):
        """The running simulator recording, or None. A reused PID never counts as the recorder."""
        recording = read_json(self.demo_directory() / 'recording.json', None)
        if not recording or not process_alive(recording.get('pid')):
            return recording and {**recording, 'running': False}
        try:
            command = subprocess.run(['ps', '-ww', '-o', 'command=', '-p', str(recording['pid'])],
                                     capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            command = ''
        return {**recording, 'running': 'recordVideo' in command and recording['path'] in command}

    def simulator_appearance(self, udid, appearance=None):
        """The device's light or dark appearance, after setting it when appearance is given; None if unsupported."""
        if appearance:
            self.simctl('ui', udid, 'appearance', appearance)
        current = self.simctl('ui', udid, 'appearance').strip()
        return current if current in APPEARANCES else None

    def status_bar_overridden(self, udid):
        """Whether the device's status bar already has an override; `simctl status_bar list` prints one line per overridden value."""
        lines = [line.strip() for line in self.simctl('status_bar', udid, 'list').splitlines()]
        return any(line and not line.startswith('Current Status Bar Overrides') and set(line) != {'='} for line in lines)

    def simulator_text_size(self, udid, size=None):
        """The device's content size, after setting it when size is given; None if the runtime has none."""
        if size:
            self.simctl('ui', udid, 'content_size', size)
        try:
            current = self.simctl('ui', udid, 'content_size').strip()
        except ValueError:
            return None
        return current if current in TEXT_SIZES else None

    def verify_demo_app(self, simulator):
        """Run [demos] verify for the simulator; what its last line says it verified, or why the recording can't start."""
        command = [arg.replace('{udid}', simulator['id']) for arg in self.config['demos']['verify']]
        refused = f'The app on {simulator["name"]} did not pass [demos] verify: '
        try:
            # Its own process group, so a timeout also stops the tools it started and nothing holds the output open.
            process = subprocess.Popen(command, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                       text=True, errors='replace', start_new_session=True)
        except OSError as error:
            raise ValueError(refused + str(error))
        try:
            stdout, stderr = process.communicate(timeout=DEMO_VERIFY_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
            raise ValueError(refused + (f'timed out after {DEMO_VERIFY_TIMEOUT} s\n' + stdout + stderr).strip()[-2000:])
        except BaseException:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        if process.returncode:
            raise ValueError(refused + ((stdout + stderr).strip()[-2000:] or f'exit status {process.returncode}'))
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        return lines[-1][:300] if lines else 'Passed [demos] verify'

    def start_demo_recording(self, title, appearance=None, status_bar=None, text_size=None):
        title = self.validate_demo_title(title)
        appearance = appearance or self.config['demos']['appearance']
        if appearance not in APPEARANCES:
            raise ValueError('Record demos in dark or light appearance')
        status_bar = status_bar or self.config['demos']['status-bar']
        if status_bar not in STATUS_BARS:
            raise ValueError('Record demos with a fixed or live status bar')
        text_size = text_size or self.config['demos']['text-size'] or None
        if text_size is not None and text_size not in TEXT_SIZES:
            raise ValueError('Record demos in one of the text sizes ' + ', '.join(TEXT_SIZES))
        if sys.platform != 'darwin':
            raise ValueError('Simulator recording requires macOS. Attach a movie with --add-demo instead.')
        current = self.demo_recording()
        if current and current['running']:
            raise ValueError(f'Demo "{current["title"]}" is still recording. Stop it first.')
        simulator, device = self.simulator_device()
        if device.get('state') != 'Booted':
            raise ValueError(f'{simulator["name"]} is not booted. Launch the app on it before recording.')
        verified = self.verify_demo_app(simulator) if self.config['demos']['verify'] else None
        previous = self.simulator_appearance(simulator['id'])
        if previous is None:
            appearance = None  # The runtime has no appearance setting; record it as it is.
        # What restore_device puts back, filled in before each change so a failed start undoes a partial one.
        device_state = {'udid': simulator['id'], 'appearance': appearance, 'previousAppearance': previous}
        demo_id = secrets.token_hex(8)
        try:
            settle = False
            if previous is not None and previous != appearance:
                if self.simulator_appearance(simulator['id'], appearance) != appearance:
                    raise ValueError(f'{simulator["name"]} cannot switch to {appearance} appearance')
                settle = True
            if status_bar == 'fixed' and self.status_bar_overridden(simulator['id']):
                status_bar = None  # Someone else's override stays, and stopping leaves it in place.
            elif status_bar == 'fixed':
                device_state['statusBar'] = 'fixed'
                self.simctl('status_bar', simulator['id'], 'override', *FIXED_STATUS_BAR)
                settle = True
            if text_size:
                previous_size = self.simulator_text_size(simulator['id'])
                if previous_size is None:
                    text_size = None  # The runtime has no content size setting; record it as it is.
                elif previous_size != text_size:
                    device_state.update(textSize=text_size, previousTextSize=previous_size)
                    if self.simulator_text_size(simulator['id'], text_size) != text_size:
                        raise ValueError(f'{simulator["name"]} cannot switch to text size {text_size}')
                    settle = True
            if settle:
                time.sleep(.5)  # Lets the app finish its appearance, status bar and text size transitions before the first frame.
            directory = self.demo_directory()
            directory.mkdir(parents=True, exist_ok=True)
            path, log_path = directory / f'recording-{demo_id}.mov', directory / f'recording-{demo_id}.log'
            with log_path.open('w') as log:
                # A separate session keeps recording after this command returns; --stop-demo sends SIGINT to finalize the movie.
                process = subprocess.Popen(['xcrun', 'simctl', 'io', simulator['id'], 'recordVideo', '--codec=h264', '--force', str(path)],
                                           cwd=self.repo, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
            deadline = time.monotonic() + 15
            while 'Recording started' not in log_path.read_text(errors='replace'):
                if process.poll() is not None or time.monotonic() > deadline:
                    if process.poll() is None:
                        process.kill()
                    raise ValueError('Simulator recording did not start: ' + log_path.read_text(errors='replace').strip()[-2000:])
                time.sleep(.1)
            recording = {'id': demo_id, 'title': title, 'pid': process.pid, 'path': str(path), 'log': str(log_path),
                         'device': simulator['name'], 'udid': simulator['id'],
                         'appearance': appearance, 'previousAppearance': previous,
                         'statusBar': status_bar, 'textSize': text_size, 'previousTextSize': device_state.get('previousTextSize'), 'verified': verified,
                         'iteration': (self.session.get('pendingIteration') or {}).get('id'),
                         'startedAt': datetime.now(timezone.utc).isoformat()}
            with self.recording_lock():
                write_json(directory / 'recording.json', recording)
        except BaseException:
            self.restore_device(device_state)
            self.demo_checks_path({'id': demo_id}).unlink(missing_ok=True)
            raise
        return recording

    def demo_checks_path(self, recording):
        return self.demo_directory() / f'recording-{recording["id"]}.checks.jsonl'

    def add_demo_check(self, text, result, detail=None):
        """Note what the agent verified at this second of the running recording. Drivers check unconditionally, so no recording is no error."""
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 300 or '\n' in text or '\r' in text:
            raise ValueError('Describe the check in 1–300 characters on one line')
        if result not in DEMO_CHECK_RESULTS:
            raise ValueError('A check result is pass or fail')
        if detail is not None and (not isinstance(detail, str) or len(detail.strip()) > 2000):
            raise ValueError('Keep a check detail to at most 2000 characters')
        recording = self.demo_recording()
        if not recording or not recording['running']:
            return {'attached': False}
        started = datetime.fromisoformat(recording['startedAt'])
        check = {'at': round(max(0.0, (datetime.now(timezone.utc) - started).total_seconds()), 1), 'text': text.strip(), 'result': result}
        if detail and detail.strip():
            check['detail'] = detail.strip()
        path = self.demo_checks_path(recording)
        with path.open('a') as file:
            # One line per check under the file's lock: concurrent checks never drop one, and --stop-demo collects under the same lock.
            fcntl.flock(file, fcntl.LOCK_EX)
            current = self.demo_recording()
            if not os.fstat(file.fileno()).st_nlink or not current or not current['running'] or current['id'] != recording['id']:
                if os.fstat(file.fileno()).st_nlink and not os.fstat(file.fileno()).st_size:
                    path.unlink(missing_ok=True)
                return {'attached': False}
            file.write(json.dumps(check) + '\n')
        return {'attached': True, 'demo': recording['title'], 'at': check['at']}

    def collect_demo_checks(self, recording):
        """The running recording's checks in time order; the file is gone afterwards, so a late check reports it wasn't attached."""
        path = self.demo_checks_path(recording)
        try:
            with path.open() as file:
                fcntl.flock(file, fcntl.LOCK_EX)
                lines = file.read().splitlines()
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            return []
        checks = []
        for line in lines:
            try:
                check = json.loads(line)
            except ValueError:
                continue  # A line cut short by a crash.
            if isinstance(check, dict) and isinstance(check.get('at'), (int, float)) and isinstance(check.get('text'), str) and check.get('result') in DEMO_CHECK_RESULTS:
                checks.append(check)
        return sorted(checks, key=lambda check: check['at'])

    def stop_demo_recording(self):
        recording = self.demo_recording()
        if not recording:
            raise ValueError('No demo is recording for this review')
        # The app log ends here: restoring the device afterwards logs too.
        stopped_at = datetime.now(timezone.utc)
        if recording['running']:
            os.kill(recording['pid'], signal.SIGINT)
            def exited():
                try:
                    if os.waitpid(recording['pid'], os.WNOHANG)[0]:
                        return True  # Reaped: the recorder was started by this process.
                except ChildProcessError:
                    pass
                return not process_alive(recording['pid'])
            deadline = time.monotonic() + 60
            while not exited():
                if time.monotonic() > deadline:
                    raise ValueError('The simulator recorder is still writing the movie. Run the stop command again.')
                time.sleep(.1)
        directory, path, log = self.demo_directory(), Path(recording['path']), Path(recording['log'])
        self.restore_device(recording)
        try:
            checks = self.collect_demo_checks(recording)
            if not path.is_file():
                raise ValueError('The recording stopped without a movie: ' + (log.read_text(errors='replace').strip()[-2000:] if log.is_file() else 'no recorder output'))
            app_log = self.collect_demo_log(recording, stopped_at) if self.config['demos']['log'] else {}
            try:
                return self.add_demo(recording['title'], path, {**recording, 'checks': checks, **app_log})
            except BaseException:
                if app_log.get('appLog'):
                    (directory / app_log['appLog']['file']).unlink(missing_ok=True)
                raise
        finally:
            for leftover in (path, log, self.demo_checks_path(recording)):
                leftover.unlink(missing_ok=True)
            # Reading the log can take a minute, long enough for the next --record-demo to start; its metadata stays.
            with self.recording_lock():
                if (read_json(directory / 'recording.json', None) or {}).get('id') == recording['id']:
                    (directory / 'recording.json').unlink(missing_ok=True)

    @contextmanager
    def recording_lock(self):
        """Serializes writing and removing recording.json. The demo directory itself is locked, so no lock file is left behind."""
        directory = self.demo_directory()
        directory.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def collect_demo_log(self, recording, stopped_at):
        """The simulator's [demos] log since the recording started, saved next to its movie: {'appLog': ...}, or {'logError': ...}
        when it can't be read. The movie is kept either way."""
        target = self.demo_directory() / f'{recording["id"]}.log'
        partial = target.with_name(target.name + '.partial')
        try:
            # log show reads local time with second precision, so the window opens at most a second early and closes at most a second late.
            start = datetime.fromisoformat(recording['startedAt']).astimezone().strftime('%Y-%m-%d %H:%M:%S')
            end = datetime.fromtimestamp(math.ceil(stopped_at.timestamp())).strftime('%Y-%m-%d %H:%M:%S')
            command = ['xcrun', 'simctl', 'spawn', recording['udid'], 'log', 'show', '--style', 'compact', '--info',
                       '--start', start, '--end', end, '--predicate', self.config['demos']['log']]
            with partial.open('wb') as output:
                result = subprocess.run(command, cwd=self.repo, stdout=output, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=DEMO_LOG_TIMEOUT)
            if result.returncode:
                # Simulator processes can't resolve the host user; log show says so on every run.
                error = '\n'.join(line for line in result.stderr.decode(errors='replace').splitlines() if not line.startswith('getpwuid_r'))
                raise ValueError(error.strip()[-2000:] or f'log show exited with status {result.returncode}')
            size = partial.stat().st_size
            if size > MAX_DEMO_LOG:
                with partial.open('rb') as file:
                    file.seek(size - MAX_DEMO_LOG)
                    kept = file.read().split(b'\n', 1)[-1]
                partial.write_bytes(f'[Truncated: the log had {size / 1e6:.1f} MB, this file keeps its last {len(kept) / 1e6:.1f} MB]\n'.encode() + kept)
            partial.replace(target)
            data = target.read_bytes()
            return {'appLog': {'file': target.name, 'bytes': len(data), 'lines': data.count(b'\n') + (not data.endswith(b'\n') and bool(data))}}
        except subprocess.TimeoutExpired:
            return {'logError': f'Reading the simulator log took longer than {DEMO_LOG_TIMEOUT} s'}
        except (ValueError, OSError, KeyError, TypeError) as error:
            return {'logError': f'Could not read the simulator log: {error}'}
        finally:
            partial.unlink(missing_ok=True)

    def restore_device(self, recording):
        """Best effort: put the worktree simulator back in the appearance, status bar and text size it had before recording."""
        udid, changes = recording.get('udid'), []
        previous = recording.get('previousAppearance')
        if previous in APPEARANCES and previous != recording.get('appearance'):
            changes.append(('ui', udid, 'appearance', previous))
        if recording.get('statusBar') == 'fixed':
            changes.append(('status_bar', udid, 'clear'))
        previous = recording.get('previousTextSize')
        if previous in TEXT_SIZES and previous != recording.get('textSize'):
            changes.append(('ui', udid, 'content_size', previous))
        for change in changes if udid else []:
            try:
                self.simctl(*change)
            except (ValueError, OSError, subprocess.SubprocessError):
                pass

    def demo_state(self, iteration=None):
        demos = self.saved_demos()
        if iteration == 'thread':
            ids = {item['id'] for item in self.thread_iterations()}
            demos = [d for d in demos if d.get('iteration') in ids]
        elif iteration and iteration not in ('full', 'branch-start', 'target'):
            demos = [d for d in demos if d.get('iteration') == iteration]
        patterns = self.config['demos']['paths']
        ui_paths = [f['path'] for f in self.files if f['kind'] not in ('test', 'generated', 'manifest')
                    and any(re.search(pattern, f['path']) for pattern in patterns)]
        recording = self.demo_recording() if self.worktree_available() else None
        return {'items': [{**d, 'available': (self.demo_directory() / d['file']).is_file(), 'src': self.demo_source(d['id']), **self.demo_log_state(d)} for d in demos],
                'total': len(self.saved_demos()), 'uiPaths': ui_paths,
                'skipped': read_json(self.store / f'{self.session_id}.json', self.session).get('demoSkipped'),
                'recording': {key: recording.get(key) for key in ('title', 'startedAt', 'device', 'appearance', 'statusBar', 'textSize', 'verified')} if recording and recording['running'] else None,
                'canOpen': sys.platform == 'darwin'}

    def demo_log_state(self, demo):
        """A demo's app log with its absolute path for agents and a signed URL for the page; nothing for a demo without one."""
        if not isinstance(demo.get('log'), dict):
            return {}
        return {'log': {**demo['log'], 'path': str(self.demo_directory() / demo['log']['file'])},
                'logSrc': self.demo_source(demo['id']).replace('/demo?', '/demo-log?', 1) if self.media_secret else None}

    def demo_log_file(self, demo_id, key):
        if not self.media_secret or not isinstance(key, str) or not hmac.compare_digest(key, self.demo_key(demo_id)):
            raise PermissionError('Reload the review page to open this log')
        demo = next((d for d in self.saved_demos() if d['id'] == demo_id), None)
        path = demo and isinstance(demo.get('log'), dict) and self.demo_directory() / demo['log']['file']
        if not path or not path.is_file():
            raise FileNotFoundError('Demo log is missing')
        return path

    def demo_key(self, demo_id):
        return hmac.new(self.media_secret, f'{self.session_id}:{demo_id}'.encode(), hashlib.sha256).hexdigest()[:32]

    def demo_source(self, demo_id):
        """A playable URL for one demo. A <video> element can't send the review token, so the URL carries a key for that movie only."""
        if not self.media_secret:
            return None
        return f'/demo?review={self.session_id}&id={demo_id}&key={self.demo_key(demo_id)}'

    def demo_file(self, demo_id, key):
        if not self.media_secret or not isinstance(key, str) or not hmac.compare_digest(key, self.demo_key(demo_id)):
            raise PermissionError('Reload the review page to play this demo')
        demo = next((d for d in self.saved_demos() if d['id'] == demo_id), None)
        path = demo and self.demo_directory() / demo['file']
        if not path or not path.is_file():
            raise FileNotFoundError('Demo file is missing')
        return path

    def demo_reminder(self):
        """What an agent finishing an interaction still owes the reviewer about demos, if anything."""
        demos, reminders = self.demo_state(), []
        if demos['recording']:
            reminders.append(f'Demo "{demos["recording"]["title"]}" is still recording. Stop it so the reviewer can play it.')
        elif demos['uiPaths'] and not demos['total'] and not demos['skipped']:
            count = len(demos['uiPaths'])
            reminders.append(('1 changed file affects' if count == 1 else f'{count} changed files affect') + ' the app UI, but this review has no demo recording. '
                             'Record each reasonable scenario, or explain why no demo is needed.')
        failed = [(demo['title'], sum(check.get('result') == 'fail' for check in demo.get('checks') or [])) for demo in demos['items']]
        if failed := [f'"{title}" ({count} failed)' for title, count in failed if count]:
            reminders.append(('1 demo has' if len(failed) == 1 else f'{len(failed)} demos have') + ' failed checks: ' + ', '.join(failed) + '. '
                             'Fix the app and record the scenario again, or tell the reviewer why the failure is expected.')
        return ' '.join(reminders) or None

    def open_demos(self, ids):
        if sys.platform != 'darwin':
            raise ValueError('Opening demos in QuickTime Player requires macOS')
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError('Choose a demo to open')
        demos = {d['id']: d for d in self.saved_demos()}
        if any(i not in demos for i in ids):
            raise ValueError('Unknown demo')
        paths = [self.demo_directory() / demos[i]['file'] for i in dict.fromkeys(ids)]
        if missing := [p.name for p in paths if not p.is_file()]:
            raise ValueError('Demo file is missing: ' + ', '.join(missing))
        result = subprocess.run(['/usr/bin/open', '-a', 'QuickTime Player', *map(str, paths)], capture_output=True, text=True, timeout=15)
        if result.returncode:
            raise ValueError('Could not open QuickTime Player: ' + result.stderr.strip()[-2000:])
        return {'opened': len(paths)}

    def run_paths(self):
        directory = self.store / 'runs'
        return directory / f'{self.session_id}.json', directory / f'{self.session_id}.log'

    def run_destinations(self):
        """Where Run can launch the app, as the repository's listing command prints them."""
        command = self.config['run']['destinations']
        if not command:
            raise ValueError('Running the app is not configured. Add [run] to ' + CONFIG_PATH)
        if not self.worktree_available():
            raise ValueError('This worktree was removed or now belongs to another branch')
        try:
            result = subprocess.run(command, cwd=self.repo, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise ValueError('Listing run destinations took longer than a minute')
        if result.returncode:
            raise ValueError('Could not list run destinations: ' + (result.stderr.strip() or result.stdout.strip())[-2000:])
        try:
            listed = json.loads(result.stdout)
        except ValueError:
            listed = None
        if not isinstance(listed, list):
            raise ValueError('The [run] destinations command must print a JSON array')
        destinations = []
        for item in listed[:MAX_RUN_DESTINATIONS]:
            if not isinstance(item, dict) or not all(isinstance(item.get(key), str) and item[key].strip() for key in ('id', 'name')):
                raise ValueError('Each run destination needs a string id and name')
            destinations.append({'id': item['id'], 'name': item['name'], 'kind': str(item.get('kind') or ''), 'detail': str(item.get('detail') or '')})
        return destinations

    @staticmethod
    def run_process_alive(run):
        """Whether the run's command still owns its PID; a reused PID never counts."""
        if not process_alive(run.get('pid')):
            return False
        try:
            command = subprocess.run(['ps', '-ww', '-o', 'command=', '-p', str(run['pid'])], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        return run['destination']['id'] in command

    def run_state(self, live):
        if not self.config['run']['command']:
            return None
        run = read_json(self.run_paths()[0], None)
        if run and run['status'] == 'running' and not self.run_process_alive(run):
            # The server that waited for it restarted, so its exit status is unknown.
            run = {**run, 'status': 'ended'}
        return {'available': live, 'last': run and {key: run.get(key) for key in ('id', 'destination', 'status', 'startedAt', 'finishedAt', 'exitCode')}}

    def start_run(self, destination_id):
        """Build and launch the app on one listed destination in the background; one run per review at a time."""
        if not isinstance(destination_id, str):
            raise ValueError('Choose a destination')
        path, log_path = self.run_paths()
        with RUN_LOCK:
            current = read_json(path, None)
            if current and current['status'] == 'running' and self.run_process_alive(current):
                raise ValueError(f'The app is still building for {current["destination"]["name"]}. Cancel that run first.')
        destination = next((d for d in self.run_destinations() if d['id'] == destination_id), None)
        if destination is None:
            raise ValueError('That destination is no longer available. Reopen Run to refresh the list.')
        command = [arg.replace('{destination}', destination['id']) for arg in self.config['run']['command']]
        path.parent.mkdir(parents=True, exist_ok=True)
        with RUN_LOCK:
            with log_path.open('w') as log:
                log.write(f'$ {shlex.join(command)}\n')
                log.flush()
                # Its own process group lets Cancel stop the build tools it starts too.
                # Without the server's inherited agent markers, a build names the thread that owns this review.
                process = subprocess.Popen(command, cwd=self.repo, stdout=log, stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, start_new_session=True,
                                           env={**clean_env(), env_prefix(self.config['name']) + '_REVIEW_TARGET': self.target})
            run = {'id': secrets.token_hex(8), 'pid': process.pid, 'destination': destination, 'status': 'running',
                   'startedAt': datetime.now(timezone.utc).isoformat()}
            write_json(path, run)
        threading.Thread(target=self.finish_run, args=(process, run['id']), daemon=True).start()
        return run

    def finish_run(self, process, run_id):
        code = process.wait()
        path = self.run_paths()[0]
        with RUN_LOCK:
            run = read_json(path, None)
            if not run or run['id'] != run_id:
                return
            status = 'cancelled' if run.get('cancelled') else 'succeeded' if code == 0 else 'failed'
            run.update(status=status, exitCode=code, finishedAt=datetime.now(timezone.utc).isoformat())
            write_json(path, run)

    def cancel_run(self):
        path = self.run_paths()[0]
        with RUN_LOCK:
            run = read_json(path, None)
            if not run or run['status'] != 'running' or not self.run_process_alive(run):
                raise ValueError('Nothing is running for this review')
            run['cancelled'] = True
            write_json(path, run)
            os.killpg(run['pid'], signal.SIGTERM)
        return run

    def run_log(self):
        log = self.run_paths()[1]
        if not log.is_file():
            return b''
        with log.open('rb') as file:
            size = file.seek(0, os.SEEK_END)
            file.seek(max(0, size - MAX_RUN_LOG))
            return file.read()

    def tool_info(self):
        return {'title': self.config['title'], 'launcher': launcher(self.config),
                'modules': [item['pattern'] for item in self.config['modules']]}

    def file(self, file_id, iteration=None):
        return next((file for file in self.view(iteration)[0] if file['id'] == file_id), None)

    def file_lines(self, file_id, iteration=None):
        # Full text of both sides lets the page expand unchanged context around hunks.
        file = self.file(file_id, iteration)
        if file is None:
            raise ValueError('Unknown file')
        if file['binary'] or file['limited']:
            return {'old': [], 'new': []}
        blobs = self.view(iteration)[1][file['id']]
        return {side: blobs[side].decode(errors='replace').splitlines() for side in ('old', 'new')}

    def grep(self, pattern, *paths):
        """Yield (path, line, text) for extended-regex matches; the worktree, including untracked files, matches the review's new side."""
        if not self.repo.exists():
            return
        for line in self.git('grep', '-n', '-I', '-E', '--untracked', '--null', pattern, '--', *paths, check=False).splitlines():
            parts = line.split('\0', 2)
            if len(parts) == 3 and parts[1].isdigit():
                yield parts[0], int(parts[1]), parts[2]

    def navigation(self, language):
        if language not in NAVIGATION:
            raise ValueError('Code navigation does not support this language')
        return NAVIGATION[language]

    def definition_index(self, language='swift'):
        navigation = self.navigation(language)
        with self.lock:
            if language in self.definitions:
                return self.definitions[language]
        index = navigation.index(self.grep)
        with self.lock:
            self.definitions[language] = index
        return index

    def definition(self, name, language='swift'):
        navigation = self.navigation(language)
        if not isinstance(name, str) or len(name) > 300 or not navigation.name.fullmatch(name):
            raise ValueError('Unknown declaration name')
        return {'name': name, 'locations': self.definition_index(language).get(name, [])}

    def source(self, path):
        # Only files Git would show (tracked or untracked but not ignored) are readable.
        if not isinstance(path, str) or not path or path.startswith('/') or '\0' in path or not self.repo.exists():
            raise ValueError('Unknown source file')
        listed = self.git('ls-files', '--cached', '--others', '--exclude-standard', '-z', '--', ':(literal)' + path, binary=True).split(b'\0')
        if path.encode('utf-8', 'surrogateescape') not in listed or not (self.repo / path).is_file():
            raise ValueError('Unknown source file')
        blob = self.work_blob(path)
        if len(blob) > MAX_TEXT or b'\0' in blob[:8192]:
            raise ValueError('Source file is too large or binary to preview')
        return {'path': path, 'lines': blob.decode(errors='replace').splitlines()}

    def submodule_lines(self, submodule, commit, path):
        prefix = submodule + '/'
        directory = (self.repo / submodule).resolve()
        if (not path.startswith(prefix) or not directory.is_relative_to(self.repo) or not directory.is_dir()
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', commit)
                or any(part in ('', '.', '..') for part in path[len(prefix):].split('/'))):
            raise ValueError('The reviewed submodule source is unavailable')
        if self.git('-C', str(directory), 'rev-parse', '--show-toplevel', check=False).strip() != str(directory):
            raise ValueError('The reviewed submodule is no longer checked out')
        blob = self.git('-C', str(directory), 'cat-file', 'blob', f'{commit}:{path[len(prefix):]}', binary=True)
        if len(blob) > MAX_TEXT or b'\0' in blob[:8192]:
            raise ValueError('The reviewed source file is too large or binary to preview')
        return blob.decode(errors='replace').splitlines()

    def comment_source(self, comment_id, iteration):
        comment = next((c for c in self.session['comments'] if c['id'] == comment_id and c.get('scope', 'full') == (iteration or 'full')), None)
        if not comment or not comment.get('sourceCommit'):
            raise ValueError('This comment has no pinned source')
        return {'lines': self.submodule_lines(comment['submodule'], comment['sourceCommit'], comment['path']),
                'commit': comment['sourceCommit']}

    def search(self, query, scope='diff', match_case=False, iteration=None):
        if not isinstance(query, str) or not 1 <= len(query) <= 200 or '\0' in query or '\n' in query:
            raise ValueError('Search for 1–200 characters on one line')
        if scope not in ('diff', 'files', 'project'):
            raise ValueError('Search scope must be diff, files or project')
        needle = query if match_case else query.lower()
        found = (lambda text: needle in text) if match_case else (lambda text: needle in text.lower())
        results = []
        if scope in ('diff', 'files'):
            files, blobs = self.view(iteration)[:2]
            for file in sorted(files, key=lambda file: file['path']):
                if file['binary'] or file['limited']:
                    continue
                # Diff searches the hunks as displayed; files searches complete new contents. Deleted lines exist only on the old side.
                if scope == 'diff':
                    matches = [('old', row['old'], row['text']) if row['type'] == 'delete' else ('new', row['new'], row['text'])
                               for row in file['rows'] if row['type'] != 'hunk' and found(row['text'])]
                else:
                    new = blobs[file['id']]['new'].decode(errors='replace').splitlines()
                    matches = [('new', number, text) for number, text in enumerate(new, 1) if found(text)]
                    matches += [('old', row['old'], row['text']) for row in file['rows'] if row['type'] == 'delete' and found(row['text'])]
                results += [{'path': file['path'], 'file': file['id'], 'side': side, 'line': number, 'text': text[:500]} for side, number, text in matches]
        elif self.repo.exists():
            output = self.git('grep', '-n', '-I', '-F', '--untracked', '--null', *(() if match_case else ('-i',)), '-e', query, check=False)
            for line in output.splitlines():
                parts = line.split('\0', 2)
                if len(parts) == 3 and parts[1].isdigit():
                    results.append({'path': parts[0], 'line': int(parts[1]), 'text': parts[2][:500]})
                if len(results) > MAX_SEARCH_RESULTS:
                    break
        return {'query': query, 'scope': scope, 'results': results[:MAX_SEARCH_RESULTS], 'truncated': len(results) > MAX_SEARCH_RESULTS}

    def callers(self, name, language='swift', path=''):
        # Text matching cannot resolve overloads or receivers; the page ranks call sites nearest the declaration first.
        # path is the file declaring the function, which tells languages with modules whose calls to count.
        navigation = self.navigation(language)
        if not isinstance(name, str) or not navigation.caller.fullmatch(name):
            raise ValueError('Unknown method name')
        results = []
        read = lambda found: self.work_blob(found).decode(errors='replace').splitlines()
        for found, number, text in navigation.callers(self.grep, name, path if isinstance(path, str) else '', self.definition_index(language), read):
            results.append({'path': found, 'line': number, 'text': text.strip()[:500]})
            if len(results) > MAX_SEARCH_RESULTS:
                break
        return {'name': name, 'results': results[:MAX_SEARCH_RESULTS], 'truncated': len(results) > MAX_SEARCH_RESULTS}

    def snapshot(self, name):
        # A private index writes immutable Git trees without staging or committing branch changes.
        with tempfile.TemporaryDirectory(dir=self.store) as directory:
            index = Path(directory) / 'index'
            env = {**os.environ, 'GIT_INDEX_FILE': str(index)}
            def git(*args):
                result = subprocess.run([git_executable(), *args], cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
                if result.returncode:
                    raise ValueError(result.stderr.strip())
                return result.stdout.strip()
            # A copy of the worktree's index keeps its file stat data, so git add rehashes only changed
            # files. A fresh index would run every tracked file, Git LFS ones included, through its filters.
            # The copy keeps the index's mtime, which Git compares with entry mtimes to catch racily clean files.
            try:
                shutil.copy2(self.git('rev-parse', '--path-format=absolute', '--git-path', 'index').strip(), index)
            except OSError:
                git('read-tree', 'HEAD')
            git('add', '--all')
            tree = git('write-tree')
            ref = f'refs/{self.config["name"]}/{self.session_id}/{name}'
            git('update-ref', ref, tree)
            return tree

    def origin_agent(self):
        saved = read_json(self.store / f'{self.session_id}.json', self.session)
        return saved.get('agent') or ({'provider': 'codex', 'sessionId': saved['threadId']}
                                     if saved.get('threadId') else None)

    def record_agent(self):
        agent = detect_agent(self.config['name'])
        if agent:
            self.session['agent'] = agent
            self.session['threadId'] = agent['sessionId'] if agent['provider'] == 'codex' else None
            self.save_session('agent', 'threadId')

    def begin_iteration(self, iteration, request):
        if iteration in ('full', 'thread', 'branch-start', 'target') or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', iteration) or not isinstance(request, str) or not 1 <= len(request.strip()) <= 10000:
            raise ValueError('Provide an iteration ID and a user-request summary of at most 10000 characters')
        pending = self.session.get('pendingIteration')
        if pending:
            if pending['id'] == iteration:
                return  # Repeated tool calls within one interaction do not add iterations.
            raise ValueError('Finish the pending interaction before beginning another')
        if any(i['id'] == iteration for i in self.session['iterations']):
            return
        self.record_agent()
        self.session['pendingIteration'] = {'id': iteration, 'request': request.strip(), 'before': self.snapshot('pending-' + iteration),
                                           'agent': self.origin_agent(), 'startedAt': datetime.now(timezone.utc).isoformat()}
        self.save_session('pendingIteration')

    def finish_iteration(self, iteration, summary, title, description, change_summary=None, keep_commits=False):
        self.validate_message(title, description)
        if change_summary is not None:
            change_summary = validate_change_summary(change_summary)
        if not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 10000:
            raise ValueError('Provide a completion summary of at most 10000 characters')
        existing = next((i for i in self.session['iterations'] if i['id'] == iteration), None)
        pending = self.session.get('pendingIteration')
        if (not pending or pending['id'] != iteration) and not existing:
            raise ValueError('Begin the user interaction before making changes; no baseline was recorded')
        if pending and pending['id'] != iteration:
            raise ValueError('A different user interaction is pending')
        after = self.snapshot('iteration-' + iteration)
        self.require_agent_review(pending, after)
        if change_summary is not None and (change_summary.get('interface') or change_summary.get('snippets')):
            captured = self.capture(self.base, after)
            resolve_summary_code(change_summary, captured[3], captured[4], self.submodule_blob)
        item = {**(existing or pending), 'number': existing['number'] if existing else len(self.session['iterations']) + 1,
                'after': after, 'summary': summary.strip(), 'finishedAt': datetime.now(timezone.utc).isoformat()}
        item.setdefault('agent', self.origin_agent())
        if change_summary is not None:
            item['changeSummary'] = change_summary
            self.session['changeSummary'] = {**change_summary, 'iteration': iteration}
        if existing:
            self.session['iterations'][self.session['iterations'].index(existing)] = item
        else:
            self.session['iterations'].append(item)
        self.session.pop('pendingIteration', None)
        self.session['mergeDraft'] = {'title': title.strip(), 'description': description.strip(), **({'keepCommits': True} if keep_commits else {})}
        self.historical.pop(iteration, None)
        self.historical.pop('thread', None)
        self.save_session('iterations', 'pendingIteration', 'mergeDraft', 'changeSummary')

    def change_summary(self, iteration=None):
        """The agent's summary of the whole branch: the latest one, or the one written when an interaction finished."""
        item = next((i for i in self.session['iterations'] if i['id'] == iteration), None)
        if item:
            return {**item['changeSummary'], 'iteration': item['id']} if item.get('changeSummary') else None
        return self.session.get('changeSummary')

    def module_graph_side(self, files):
        graph = self.config['module-graph']
        with tempfile.TemporaryDirectory(dir=self.store) as directory:
            for path, data in files.items():
                file = Path(directory) / path
                if not file.resolve().is_relative_to(Path(directory).resolve()):
                    raise ValueError(f'Manifest path {path} escapes the graph directory')
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
            command = [arg.replace('{root}', directory) for arg in graph['command']]
            # A removed worktree's review runs the command from the main checkout, where relative scripts still resolve.
            checkout = self.repo if self.repo.exists() else self.common.parent
            if not checkout.is_dir():
                raise ValueError('The module graph command needs a checkout of the repository')
            result = subprocess.run(command, cwd=checkout, capture_output=True, text=True,
                                    timeout=MODULE_GRAPH_TIMEOUT, env=clean_env())
            if result.returncode:
                raise ValueError(f'The module graph command failed: {(result.stderr or result.stdout).strip()[-2000:]}')
            try:
                return read_module_graph(json.loads(result.stdout))
            except json.JSONDecodeError as error:
                raise ValueError(f'The module graph command printed invalid JSON: {error}')

    def module_graph(self, iteration=None):
        """How the scope changes the module graph, built from each side's manifests; None when no manifest changed."""
        graph = self.config['module-graph']
        if not graph['command']:
            return None
        files, blobs, _, base = self.view(iteration)
        manifest = lambda path: any(re.search(pattern, path, re.I) for pattern in graph['manifests'])
        changed = [file for file in files if manifest(file['path'])]
        if not changed:
            return None
        key = digest(json.dumps([base, graph, [(file['path'], file['fingerprint']) for file in changed]]).encode())
        if key not in self.module_graphs:
            try:
                entries = {path: entry for path, entry in tree_entries(self.git, base).items() if entry[1] == 'blob' and manifest(path)}
                contents = read_blobs(self.git, [entry[2] for entry in entries.values()])
                before = {path: contents[entry[2]] for path, entry in entries.items()}
                after = dict(before)
                for file in changed:
                    if file['status'] == 'D':
                        after.pop(file['path'], None)
                    else:
                        after[file['path']] = blobs[file['id']]['new']
                result = diff_module_graphs(self.module_graph_side(before), self.module_graph_side(after))
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                result = {'error': str(error)}
            result['manifests'] = [file['path'] for file in changed]
            self.module_graphs = {key: result}
        return self.module_graphs[key]

    def submodule_blob(self, path, commit, inner):
        result = subprocess.run([git_executable(), '-C', str(self.repo / path), 'show', f'{commit}:{inner}'], capture_output=True, timeout=30)
        return result.stdout if result.returncode == 0 else b''

    def summary_quotes_current(self, summary):
        """Marks quotes whose file changed after the summary was written, so the live Summary never passes them off as current."""
        fingerprints = {file['path']: file['fingerprint'] for file in self.files}
        submodules = [file for file in self.files if file['submodule']]
        for key in ('interface', 'snippets'):
            for ref in summary.get(key, []):
                if 'fingerprint' not in ref:
                    continue
                parent = next((f for f in submodules if ref['file'].startswith(f['path'] + '/')), None)
                if parent and not self.repo.exists():
                    continue  # A removed worktree has no submodule checkout to compare against; its quotes stay as written.
                if parent:
                    old, new = (self.blobs[parent['id']][side].decode().strip() for side in ('old', 'new'))
                    inner = ref['file'][len(parent['path']) + 1:]
                    current = digest((self.submodule_blob(parent['path'], old, inner) if old else b'') + b'\0' + (self.submodule_blob(parent['path'], new, inner) if new else b''))
                else:
                    current = fingerprints.get(ref['file'])
                ref['stale'] = current != ref['fingerprint']
        return summary

    def summary(self, iteration=None):
        with self.lock:
            files = self.view(iteration)[0]
            tests = [{'path': f['path'], 'kind': f['kind'], 'added': f['added'], 'deleted': f['deleted'], 'names': added_tests(f['rows'])}
                     for f in files if f['kind'] in ('test', 'snapshot')]
            summary = self.change_summary(iteration)
            if summary and iteration in (None, 'full', 'branch-start', 'target', 'thread'):
                summary = self.summary_quotes_current(json.loads(json.dumps(summary)))
            demos = [{'id': d['id'], 'title': d['title'], 'src': self.demo_source(d['id']),
                      'available': (self.demo_directory() / d['file']).is_file()} for d in self.saved_demos()]
            return {'summary': summary, 'moduleGraph': self.module_graph(iteration), 'tests': tests, 'demos': demos}

    def agent_review_paths(self):
        directory = self.store / 'agent-reviews'
        directory.mkdir(exist_ok=True)
        return sorted(directory.glob(f'{self.session_id}-*.json'))

    def agent_reviews(self):
        """This review's agent reviews, oldest first; one whose process exited unfinished is marked failed."""
        reviews = []
        for path in self.agent_review_paths():
            record = read_json(path, None)
            if not record:
                continue
            if record['status'] == 'running' and not process_alive(record.get('pid')):
                record.update(status='failed', summary='The reviewer process exited before reporting. See its log.')
                write_json(path, record)
            reviews.append(record)
        return sorted(reviews, key=lambda record: record['startedAt'])

    def recorded_cli(self, provider):
        """The executable this repository's agents of provider last ran from, like a desktop app's bundled CLI, which PATH can lag behind."""
        for path in sorted(self.store.glob('*.json'), key=lambda path: path.stat().st_mtime, reverse=True)[:200]:
            agent = read_json(path, {}).get('agent') if re.fullmatch(r'[0-9a-f]{24}\.json', path.name) else None
            if isinstance(agent, dict) and agent.get('provider') == provider and agent.get('cli') and os.access(agent['cli'], os.X_OK):
                return agent['cli']
        return None

    def agent_reviewer(self, author):
        """The provider and CLI that review a change; the provider other than its author unless configured."""
        choice = self.config['agent-review']['reviewer']
        provider = {'claude': 'codex', 'codex': 'claude'}.get(author, 'claude') if choice == 'opposite' else choice
        cli = (os.environ.get('CODEX_CLI_PATH') if provider == 'codex' else None) or self.recorded_cli(provider) or shutil.which(provider)
        if not cli:
            # A same-provider review shares the author's blind spots, so it is a configuration choice, never a fallback.
            raise ValueError(f'The {provider} CLI is unavailable for agent review. Install it, choose a reviewer in [agent-review], '
                             'or record why this interaction has none with --skip-agent-review "<reason>".')
        return provider, cli

    def start_agent_review(self, scope='iteration'):
        """Start or retrieve the read-only review for this interaction."""
        with (self.store / f'{self.session_id}.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            session = read_json(self.store / f'{self.session_id}.json', self.session)
            return self._start_agent_review(scope, session)

    def _start_agent_review(self, scope, session):
        if not self.worktree_available():
            raise ValueError('Agent review needs the live worktree')
        pending = session.get('pendingIteration')
        interaction = pending or (session['iterations'] or [None])[-1]
        reviews = self.agent_reviews()
        if interaction and (pending or scope == 'iteration'):
            started = interaction.get('startedAt', '')
            finished = interaction.get('finishedAt')
            reviews = [r for r in reviews if r['startedAt'] >= started
                       and (not finished or r['startedAt'] <= finished or r['scope'] == 'iteration')]
            existing = next((r for r in reversed(reviews) if r['reviewed'] and r['status'] in ('running', 'finished')), None)
            if existing:
                return existing
        after = self.snapshot('agent-review')
        if scope == 'iteration' and interaction:
            before, label = interaction['before'], 'the changes made during the current user request'
        else:
            before, label, scope = self.base, f'the full branch against its merge base with {self.target}', 'full'
        captured = self.capture(before, after)
        scoped = captured[3]
        revision = digest(json.dumps([scope, [(f['path'], f['fingerprint']) for f in scoped]]).encode())
        latest = reviews[-1] if reviews else None
        if latest and latest['revision'] == revision and latest['status'] in ('running', 'finished'):
            return latest
        reviewed = reviewable(scoped)
        author = ((interaction or {}).get('agent') or self.origin_agent() or {}).get('provider')
        provider, cli = self.agent_reviewer(author)
        review_id = secrets.token_hex(8)
        path = self.store / 'agent-reviews' / f'{self.session_id}-{review_id}.json'
        diff = path.with_suffix('.diff')
        # A submodule's diff is otherwise two commit hashes, and the reviewer can't run Git to expand it.
        diff.write_text(self.git('diff', '--no-ext-diff', '--no-renames', '--submodule=diff', before, after, '--', *reviewed) if reviewed else '')
        # Findings become comments on the Full review the page opens with, so they carry its file IDs and fingerprints.
        comment_scope = 'full'
        full = captured if before == self.base else self.capture(self.base, after)
        files = {}
        for file in full[3]:
            if file['path'] not in reviewed:
                continue
            blob = full[4][file['id']]['new']
            location = {'id': file['id'], 'fingerprint': file['fingerprint'],
                        'lines': 0 if file['submodule'] else len(blob.decode(errors='replace').splitlines())}
            if file['submodule']:
                location['commit'] = blob.decode().strip()
            files[file['path']] = location
        record = {'id': review_id, 'path': str(path), 'sessionId': self.session_id, 'scope': scope, 'commentScope': comment_scope, 'label': label,
                  'request': (interaction or {}).get('request', ''), 'revision': revision, 'reviewer': provider, 'cli': cli,
                  'author': author, 'reviewed': reviewed, 'diff': str(diff), 'log': str(path.with_suffix('.log')), 'files': files,
                  'status': 'running' if reviewed else 'finished', 'startedAt': datetime.now(timezone.utc).isoformat(),
                  'summary': '' if reviewed else 'No reviewable changes.', 'findings': []}
        write_json(path, record)
        if reviewed:
            with open(record['log'], 'a') as log:
                record['pid'] = subprocess.Popen([sys.executable, str(ASSETS / 'server.py'), '--repo', self.repo, '--base', self.target,
                    '--agent-review-worker', str(path)], cwd=self.repo, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True).pid
            write_json(path, record)
        return record

    def agent_review_prompt(self, record):
        instructions = self.repo / self.config['agent-review']['instructions']
        policy = instructions.read_text() if instructions.is_file() else AGENT_REVIEW_DEFAULT_INSTRUCTIONS
        source = self.config['agent-review']['instructions'] if instructions.is_file() else 'default'
        author = AGENT_LABELS.get(record['author'], 'another coding agent')
        return (
            f'You are an independent code reviewer. {author} wrote a change in the Git worktree {self.repo}, and a person reviews it after you. '
            'Find the problems they would otherwise have to find. You only review: never edit, create or delete files, '
            'never stage or commit, and never run builds, tests, formatters or the review tool.\n\n'
            + (f'The request the change answers:\n{record["request"]}\n\n' if record['request'] else '')
            + f'The diff to review, {record["label"]}, is in {record["diff"]}. '
            'Read the surrounding code, callers, tests and repository instructions in the worktree whenever you need context.\n\n'
            f'Review instructions ({source}):\n{policy.strip()}\n\n'
            'Answer with JSON matching the schema. For each finding give the repository-relative path of a file in the diff, '
            'the exact new-side line number from the supplied diff or source file, with endLine for a range, or null for the whole file. '
            'For a change inside a submodule, give the full path from the parent repository and take line numbers only from '
            'the supplied diff of the pinned commits. Use null if that diff does not show the line. '
            'severity important or nit, category bugs, security or compliance, and text saying what is wrong, why it matters and '
            f'how to fix it, in at most 120 words. Report at most {self.config["agent-review"]["nits"]} nits. '
            'Report only problems you can point to in the code, not guesses. An empty findings list is a valid answer. '
            'summary is one or two sentences on the change and the review.\n')

    def run_agent_review(self, path):
        """Worker: run the reviewer agent, then add its findings to the review as comments."""
        path = Path(path)
        record = read_json(path, None)
        if not record or record['status'] != 'running' or record['sessionId'] != self.session_id:
            return
        try:
            schema = path.with_suffix('.schema')
            write_json(schema, AGENT_REVIEW_SCHEMA)
            output = path.with_suffix('.out')
            if record['reviewer'] == 'claude':
                # Restricted mode ignores the person's settings files, so their allow rules can't widen these tools.
                command = [record['cli'], '--print', '--output-format', 'json', '--no-session-persistence', '--restricted', '--strict-mcp-config',
                           '--permission-mode', 'dontAsk', '--add-dir', str(path.parent), '--json-schema', json.dumps(AGENT_REVIEW_SCHEMA),
                           '--tools', *AGENT_REVIEW_TOOLS, '--allowedTools', *AGENT_REVIEW_TOOLS]
            else:
                command = [record['cli'], 'exec', '--cd', str(self.repo), '--sandbox', 'read-only', '-c', 'approval_policy="never"',
                           '--output-schema', str(schema), '--output-last-message', str(output), '-']
            env = clean_env()
            # A reviewer that runs the review CLI must not become this review's originating agent.
            env[env_prefix(self.config['name']) + '_HANDOFF'] = '1'
            result = subprocess.run(command, cwd=self.repo, input=self.agent_review_prompt(record), capture_output=True,
                                    text=True, env=env, timeout=AGENT_REVIEW_TIMEOUT)
            print(result.stderr[-20000:], flush=True)
            if result.returncode:
                # The CLI echoes the prompt to stderr; its error lines say why it stopped.
                output = (result.stderr or result.stdout).strip()
                errors = [line for line in output.splitlines() if line.startswith(('ERROR', 'Error', 'error'))]
                raise ValueError(f'The reviewer exited with status {result.returncode}: {(errors[-1] if errors else output[-2000:])}')
            report = parse_agent_review(result.stdout if record['reviewer'] == 'claude' else output.read_text(), record['reviewer'])
            comments = self.agent_review_comments(record, report['findings'])
            self.edit_session(lambda session: session.setdefault('comments', []).extend(comments))
            record.update(status='finished', summary=report['summary'].strip()[:2000],
                          findings=[{key: c[key] for key in ('id', 'severity', 'category', 'path', 'side', 'line', 'endLine', 'text')} for c in comments])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            record.update(status='failed', summary=str(error)[:4000])
        record['finishedAt'] = datetime.now(timezone.utc).isoformat()
        write_json(path, record)

    def agent_review_comments(self, record, findings):
        """A comment per finding. One on a file the page doesn't show, such as a caller outside the diff, is a file comment there too."""
        comments, nits = [], 0
        for finding in sorted(findings, key=lambda finding: finding['severity'] != 'important'):
            text = finding['text'].strip()[:10000]
            if not text:
                continue
            if finding['severity'] == 'nit':
                nits += 1
                if nits > self.config['agent-review']['nits']:
                    continue
            path = finding['path'].strip().removeprefix('./')
            if not path or path.startswith('/') or '..' in Path(path).parts:
                continue
            file = record['files'].get(path)
            source = {}
            if file is None:
                for parent in Path(path).parents:
                    submodule = parent.as_posix()
                    if (entry := record['files'].get(submodule)) and (commit := entry.get('commit')):
                        file = entry
                        try:
                            lines = self.submodule_lines(submodule, commit, path)
                        except (OSError, ValueError, subprocess.SubprocessError):
                            break
                        file = {**entry, 'lines': len(lines)}
                        source = {'submodule': submodule, 'sourceCommit': commit}
                        break
            file = file or {'id': digest(path.encode('utf-8', 'surrogateescape'))[:20], 'fingerprint': '', 'lines': 0}
            line, end = finding['line'], finding['endLine'] if finding['endLine'] is not None else finding['line']
            ranged = type(line) is int and type(end) is int and 1 <= line <= end <= file['lines']
            comments.append({'id': secrets.token_hex(8), 'file': file['id'], 'path': path, 'side': 'new' if ranged else 'file',
                             'line': line if ranged else 0, 'endLine': end if ranged else 0, 'text': text, 'resolved': False,
                             'fingerprint': file['fingerprint'], 'scope': record['commentScope'], 'severity': finding['severity'], 'category': finding['category'],
                             'author': {'kind': 'agent-review', 'provider': record['reviewer'], 'review': record['id']}, 'replies': [], **source})
        return comments

    def wait_agent_review(self, record, seconds):
        deadline = time.monotonic() + seconds
        while record['status'] == 'running' and time.monotonic() < deadline:
            time.sleep(1)
            record = next((r for r in self.agent_reviews() if r['id'] == record['id']), record)
        return record

    def reply_comment(self, comment_id, text, resolve=False):
        """Record the authoring agent's answer to a comment, optionally resolving it."""
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 10000:
            raise ValueError('Provide a reply of at most 10000 characters')
        agent = detect_agent(self.config['name']) or self.origin_agent() or {}
        def reply(session):
            comment = next((c for c in session.get('comments', []) if c['id'] == comment_id), None)
            if comment is None:
                raise ValueError('Unknown comment ' + comment_id)
            comment.setdefault('replies', []).append({'provider': agent.get('provider'), 'text': text.strip(),
                                                      'at': datetime.now(timezone.utc).isoformat()})
            comment['resolved'] = comment['resolved'] or resolve
            return comment
        return self.edit_session(reply)

    def reply_as_person(self, comment_id, text):
        """Record the person's answer to a comment's thread, which reopens it and makes it sendable again."""
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 10000:
            raise ValueError('Provide a reply of at most 10000 characters')
        def reply(session):
            comment = next((c for c in session.get('comments', []) if c['id'] == comment_id), None)
            if comment is None:
                raise ValueError('Unknown comment')
            comment.setdefault('replies', []).append({'author': 'person', 'text': text.strip(),
                                                      'at': datetime.now(timezone.utc).isoformat()})
            comment['resolved'] = False
        self.edit_session(reply)

    def require_agent_review(self, pending, after):
        """Finishing waits for running agent reviews and an answer to each finding. With review instructions in the
        repository, an interaction that changed files also needs a finished review or a reason it has none."""
        reviews = self.agent_reviews()
        if running := [r['id'] for r in reviews if r['status'] == 'running']:
            raise ValueError(f'Agent review {", ".join(running)} is still running. Wait for it with --agent-review, then answer its findings.')
        comments = read_json(self.store / f'{self.session_id}.json', self.session).get('comments', [])
        if open_findings := [c['id'] for c in comments if (c.get('author') or {}).get('kind') == 'agent-review' and not c['resolved'] and not agent_answered(c)]:
            raise ValueError(f'Answer agent review findings {", ".join(open_findings)} first: fix them, then reply with '
                             f'{launcher(self.config)} --reply-comment <id> --reply "<what changed>" --resolve, '
                             'or reply without --resolve to explain why not.')
        if (not pending or pending.get('agentReviewSkipped') or after == pending['before']
                or not (self.repo / self.config['agent-review']['instructions']).is_file()):
            return
        changed = reviewable(self.capture(pending['before'], after)[3])
        if not changed:
            return  # Generated code and images only; the reviewer is never given those.
        current = [r for r in reviews if r['startedAt'] >= pending.get('startedAt', '') and r['reviewed']]
        if any(r['status'] == 'finished' for r in current):
            return
        failure = f'; the last review failed: {current[-1]["summary"]}' if current and current[-1]['status'] == 'failed' else ''
        raise ValueError('This interaction has changes without a finished agent review. Run --agent-review and answer its findings'
                         + failure + '. If no reviewer can run, record why with --skip-agent-review "<reason>".')

    def skip_agent_review(self, reason):
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 1000:
            raise ValueError('Explain in at most 1000 characters why this interaction has no agent review')
        def skip(session):
            if not session.get('pendingIteration'):
                raise ValueError('Begin the user interaction first; agent review skips belong to one interaction')
            session['pendingIteration']['agentReviewSkipped'] = reason.strip()
        self.edit_session(skip)

    @staticmethod
    def validate_message(title, description):
        if not isinstance(title, str) or not re.fullmatch(CONVENTIONAL_TITLE, title):
            raise ValueError('Provide a Conventional Commit title, e.g. feat(review): add local review tool')
        if not isinstance(description, str) or not 1 <= len(description.strip()) <= 20000:
            raise ValueError('Provide a description of the final change and its validation (at most 20000 characters)')

    def branch_commits(self, base, head='HEAD'):
        """The commits after base, oldest first, as a keep-commits merge lands them."""
        lines = self.git('log', '--reverse', '--format=%H%x1f%P%x1f%s', f'{base}..{head}').splitlines()
        return [{'commit': commit, 'subject': subject, 'merge': len(parents.split()) > 1}
                for commit, parents, subject in (line.split('\x1f', 2) for line in lines)]

    def drafted_commits(self):
        """The series the page shows before approval; a removed worktree whose history is gone shows none."""
        try:
            return self.branch_commits(self.base, self.head)
        except ValueError:
            return []

    def commit_series(self, base):
        """The branch commits a keep-commits merge lands: at least one, linear, each titled as a Conventional Commit."""
        commits = self.branch_commits(base)
        if not commits:
            raise ValueError('The approval keeps the branch commits, but the branch has none. Commit the changes as the series to land, validate and retry the same request.')
        for commit in commits:
            if commit['merge']:
                raise ValueError(f'Commit {commit["commit"][:12]} is a merge commit. A keep-commits merge lands a linear series: rebase without merge commits, validate and retry the same request.')
            if not re.fullmatch(CONVENTIONAL_TITLE, commit['subject']):
                raise ValueError(f'Commit {commit["commit"][:12]} "{commit["subject"]}" is not titled as a Conventional Commit. Reword it, validate and retry the same request.')
        return commits

    def save_session(self, *fields):
        # The CLI records interactions while the browser can still save comments.
        path = self.store / f'{self.session_id}.json'
        with (self.store / f'{self.session_id}.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            latest = read_json(path, dict(self.session))
            for key in fields or ('comments', 'viewed'):
                if key in self.session:
                    latest[key] = self.session[key]
                else:
                    latest.pop(key, None)
            write_json(path, latest)
            self.session = latest

    def review_time(self):
        # Read the shared store so other tabs and CLI updates remain visible.
        saved = read_json(self.store / f'{self.session_id}.json', self.session)
        scopes = saved.get('reviewTime', {})
        by_scope = {scope: sum(clients.values()) for scope, clients in scopes.items()}
        return {'totalMs': sum(by_scope.values()), 'byScope': by_scope}

    def record_review_time(self, client, scope, elapsed_ms, intervals=None):
        if (not isinstance(client, str) or not re.fullmatch(r'[a-f0-9-]{36}', client)
                or not isinstance(scope, str) or type(elapsed_ms) is not int
                or not 0 <= elapsed_ms <= 2**53 - 1):
            raise ValueError('Invalid active review time')
        if intervals is not None and (not isinstance(intervals, list) or len(intervals) > 500 or not all(
                isinstance(i, list) and len(i) == 2 and all(type(t) is int and 0 <= t <= 2**53 - 1 for t in i) and i[0] <= i[1]
                for i in intervals)):
            raise ValueError('Invalid active review intervals')
        path = self.store / f'{self.session_id}.json'
        with (self.store / f'{self.session_id}.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            latest = read_json(path, self.session)
            if scope not in ('full', 'thread', 'branch-start', 'target') and not any(i['id'] == scope for i in latest.get('iterations', [])):
                raise ValueError('Unknown review time scope')
            clients = latest.setdefault('reviewTime', {}).setdefault(scope, {})
            # Cumulative counters make retries and out-of-order requests idempotent.
            if intervals is not None and elapsed_ms >= clients.get(client, 0):
                # Epoch-millisecond stretches explain each counter; only the newest cumulative list is kept.
                latest.setdefault('reviewTimeIntervals', {}).setdefault(scope, {})[client] = intervals
            clients[client] = max(clients.get(client, 0), elapsed_ms)
            write_json(path, latest)
            self.session = latest
        return self.review_time()

    def update_settings(self, settings):
        if not settings or set(settings) - set(DEFAULTS):
            raise ValueError('Unknown or missing setting')
        # Reviews in separate worktrees share defaults; a single preference must not overwrite the others.
        with (self.store / 'settings.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = {**DEFAULTS, **read_json(self.store / 'settings.json', {})}
            settings = {**previous, **settings}
            self.validate_settings(settings)
            write_json(self.store / 'settings.json', settings)
        self.settings = settings
        if settings['rubric'] == previous['rubric']:
            return
        self.historical.clear()
        for file in self.files:
            file.update(score=fallback_score(file['path'], self.config, comment_only=file.get('commentOnly')), scorer='Fallback')
            file.pop('signals', None)
        self.apply_scores()
        self.start_ranking()

    @staticmethod
    def validate_settings(settings):
        if settings['diffMode'] not in ('split', 'unified'):
            raise ValueError('Diff mode must be split or unified')
        if any(type(settings[key]) is not bool for key in ('hideLocalization', 'hideTests', 'hideViews', 'hideManifests', 'hideGenerated')):
            raise ValueError('Filter flags must be booleans')
        if type(settings['imageScale']) is not int or not 25 <= settings['imageScale'] <= 100:
            raise ValueError('Image scale must be between 25 and 100')
        if not isinstance(settings['exclude'], list) or len(settings['exclude']) > 100 or any(not isinstance(p, str) or len(p) > 500 for p in settings['exclude']):
            raise ValueError('Provide at most 100 exclusion globs')
        if not isinstance(settings['rubric'], str) or not 1 <= len(settings['rubric']) <= 6000:
            raise ValueError('Importance instructions must be 1–6000 characters')

    def start_ranking(self):
        if not self.auto_rank or not os.environ.get('JEV_API_KEY', '').strip():
            return
        if self.ranking['status'] == 'running':
            self.rank_again = True
            return
        self.ranking = {'status': 'running', 'fallbacks': 0, 'reasons': {}}
        threading.Thread(target=self.rank, daemon=True).start()

    def rank(self):
        key = os.environ.get('JEV_API_KEY', '').strip()
        if not key:
            raise ValueError('JEV_API_KEY is missing from the review server environment.')
        context = None
        details = {}
        def evaluate(file):
            with self.lock:
                cache_key = self.score_key(file)
                if cache_key in self.cache:
                    return None
                rubric = self.settings['rubric']
            if file.get('commentOnly') or file['kind'] in ('generated', 'asset-metadata', 'image'):
                return None
            if re.search(r"\b(password|secret|credential|api[_-]?key|dsn)\b", file['patch'], re.I):
                return 'sensitive diff kept local'
            if file['limited']:
                return 'diff too large'  # Never silently judge a truncated patch.
            chunks, chunk = [], ''
            for line in file['patch'].splitlines(keepends=True):
                if len(line.encode()) > 18000:
                    return 'diff too large'
                if len((chunk + line).encode()) > 18000:
                    chunks.append(chunk)
                    chunk = ''
                chunk += line
            chunks.append(chunk or '[binary or mode-only change; image pixels are reviewed locally]')
            questions = {
                'business': 'Could this change significantly affect business logic, correctness, security, or data integrity and need human attention?',
                'performance': 'Could this change significantly affect app performance, latency, memory, concurrency, or resource use and need human attention?',
                'ui': 'Does this change significantly alter visible behavior, interaction, accessibility, or UX and need human attention? Routine styling and navigation generally score low; lint already covers many presentation conventions.',
            }
            values = dict.fromkeys(questions, 0)
            for index, chunk in enumerate(chunks):
                payload = {'model': 'jev-latest', 'state': {'path': file['path'], 'status': file['status'],
                           'diff': chunk, 'part': index + 1, 'parts': len(chunks), 'category': file['kind']},
                           'questions': {name: {'type': 'noul', 'instructions': instructions + '\nPreferences: ' + rubric + '\nReturn likelihood of significance from 0 to 1. Stay uncertain when context is missing.'} for name, instructions in questions.items()}}
                request = urllib.request.Request('https://api.typesafe.ai/v1/systemone',
                           data=json.dumps(payload).encode(), headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'})
                try:
                    with urllib.request.urlopen(request, timeout=15, context=context) as response:
                        result = json.load(response)
                    part_values = {name: result['answers'][name]['noul'] for name in questions}
                    if any(type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 1 for v in part_values.values()):
                        raise ValueError('Invalid score')
                except (OSError, ValueError, KeyError, TypeError) as error:
                    reason = fallback_reason(error)
                    details.setdefault(reason, error_detail(error, key))
                    return reason
                values = {name: max(values[name], v) for name, v in part_values.items()}
            with self.lock:
                with (self.store / 'scores.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.cache = {**read_json(self.store / 'scores.json', {}), cache_key: {'score': round(max(values.values()) * 100), 'signals': {name: round(v * 100) for name, v in values.items()}}}
                    write_json(self.store / 'scores.json', self.cache)
                self.apply_scores()
            return None
        try:
            context = tls_context()
            with ThreadPoolExecutor(max_workers=3) as pool:
                candidates = list({self.score_key(f): f for f in [*self.files, *(f for view in list(self.historical.values()) for f in view[3])]}.values())
                counts = {}
                for reason in pool.map(evaluate, candidates):
                    if reason:
                        counts[reason] = counts.get(reason, 0) + 1
            reasons = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
            for reason, count in reasons.items():
                print(f'Jev kept fallback scores for {count} of {len(candidates)} files: {reason}' + (f' ({details[reason]})' if reason in details else ''), file=sys.stderr, flush=True)
            with self.lock:
                self.ranking = {'status': 'done', 'fallbacks': sum(reasons.values()), 'reasons': reasons}
                if self.rank_again:
                    self.rank_again = False
                    self.start_ranking()
        except Exception as error:
            print(f'Jev ranking failed: {error_detail(error, key)}', file=sys.stderr, flush=True)
            with self.lock:
                self.ranking = {'status': 'done', 'fallbacks': len(self.files), 'reasons': {'ranking failed': len(self.files)}}

    def start_merge(self, revision, title, description):
        with self.lock:
            if revision != self.revision or self.capture()[-1] != revision:
                raise ValueError('Changes or target moved since this review. Refresh and review again.')
            if self.branch == self.target or not self.branch or not self.files:
                raise ValueError('No branch changes to merge')
            if self.git('branch', '--show-current').strip() != self.branch:
                raise ValueError('The checked-out branch changed')
            if self.job['status'] == 'running':
                raise ValueError('Merge already running')
            if any(f['submoduleDirty'] for f in self.files):
                raise ValueError('Commit uncommitted submodule changes inside the submodule, validate and retry this merge request.')
            self.validate_message(title, description)
            if self.git('merge-base', self.target, 'HEAD').strip() != self.target_head:
                raise ValueError('Rebase onto the target, resolve conflicts, validate and retry this merge request.')
            self.job = {'status': 'running', 'log': 'Agent is validating the prepared merge…\n'}
            threading.Thread(target=self.merge, args=(revision, title, description), daemon=True).start()

    def merge_request(self, request_id=None):
        if request_id is None:
            return read_json(self.store / f'{self.session_id}-merge-request.json', None)
        if not re.fullmatch(r'[0-9a-f]{24}', request_id):
            raise ValueError('Invalid merge request ID')
        for path in list(self.store.glob('*-merge-request.json')) + list((self.store / 'queue-history').glob('*.json')):
            request = read_json(path, None)
            if request and request['id'] == request_id:
                return request
        raise ValueError('Unknown merge request')

    def queued_request(self, request):
        """The approval as the queue shows it: one whose processes all stopped needs attention, whatever its record says."""
        if request['status'] not in ('pending', 'working', 'blocked'):
            return request
        return next((r for r in queue_requests(self.store) if r['id'] == request['id']), request)

    def merge_log_path(self, request_id=None):
        request = self.merge_request(request_id)
        if not request or not re.fullmatch(r'[0-9a-f]{24}', request['id']):
            raise ValueError('No matching merge log')
        path = self.store / (request['id'] + '-agent.log')
        if path.is_symlink():
            raise ValueError('Invalid merge log path')
        return path

    def merge_progress(self, request_id=None):
        request = self.merge_request(request_id)
        path = self.merge_log_path(request_id)
        size, head, tail = 0, '', ''
        try:
            with path.open('rb') as log:
                size = os.fstat(log.fileno()).st_size
                head = log.read(16384).decode(errors='replace')
                log.seek(max(0, size - 65536))
                tail = log.read(65536).decode(errors='replace')
        except FileNotFoundError:
            pass  # Delivery has not opened the log yet.
        origin = request.get('agent', {}).get('provider', 'codex' if request.get('threadId') else None)
        worker = re.search(r'^session id: ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$', head, re.M) if origin == 'codex' else None
        session_id = worker.group(1) if worker else request.get('workerSessionId')
        if not isinstance(session_id, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', session_id):
            session_id = None
        if origin == 'claude' and not session_id:
            for line in head.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'system' and event.get('subtype') == 'init':
                    candidate = event.get('session_id', '')
                    if isinstance(candidate, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', candidate):
                        session_id = candidate
                        break
        # Claude emits newline-delimited events; preserve the raw stream in the downloadable log.
        if origin == 'claude':
            lines = []
            for line in tail.splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    lines.append(line)
                    continue
                if not isinstance(event, dict):
                    lines.append(line)
                    continue
                for block in event.get('message', {}).get('content', []) if isinstance(event.get('message'), dict) else []:
                    if isinstance(block, dict) and block.get('type') == 'text':
                        lines.append(block.get('text', ''))
                    elif isinstance(block, dict) and block.get('type') in ('tool_use', 'tool_result'):
                        lines.append(block.get('name', 'Tool result') + '\n' + json.dumps(block.get('input', block.get('content')), ensure_ascii=False, indent=2))
                if event.get('result'):
                    lines.append(str(event['result']))
                if event.get('type') == 'system' and event.get('subtype') == 'init':
                    lines.append('Claude session: ' + str(event.get('session_id', '')))
            tail = '\n'.join(lines)
        tail = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', tail)
        resume_target = session_id
        if origin == 'claude' and session_id:
            history = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
            transcripts = [p for p in history.glob('*/' + session_id + '.jsonl') if p.is_file() and not p.is_symlink()]
            if transcripts:
                resume_target = str(max(transcripts, key=lambda p: p.stat().st_mtime))
        return {'id': request['id'], 'log': tail, 'truncated': size > 65536,
                'provider': origin, 'workerSessionId': session_id,
                'resumeTarget': resume_target,
                'resumeCommand': shlex.join(['claude', '--resume', resume_target]) if origin == 'claude' and resume_target else None,
                'workerThreadId': worker.group(1) if worker else None,
                'running': request['status'] == 'pending' or (request['status'] == 'working' and process_alive(request.get('mergePid'))) or (request.get('delivery') == 'started' and not path.with_name(request['id'] + '-agent-response.txt').exists())}

    def open_claude_conversation(self, request_id=None):
        request = self.merge_request(request_id)
        progress = self.merge_progress(request_id)
        if progress['provider'] != 'claude' or not progress['workerSessionId']:
            raise ValueError('No Claude worker session is available yet')
        if progress['running']:
            raise ValueError('The merge is still running. Follow its live output here; open the conversation after it finishes.')
        if sys.platform != 'darwin':
            raise ValueError('Native conversation opening requires macOS. Use the Copy resume command button.')
        cli = request['agent'].get('cli') or shutil.which('claude')
        if not cli or not Path(cli).is_file():
            raise ValueError('Claude CLI is unavailable. Use the Copy resume command button.')
        # The original worktree may have been removed by a successful merge.
        repo = next((Path(request[key]) for key in ('repo', 'mergeRoot') if Path(request[key]).is_dir()), None)
        if repo is None:
            raise ValueError('The session repository is unavailable. Use the Copy resume command button.')
        env = claude_cli_env()
        markers = CLAUDE_CLI_MARKERS
        if Path(request['repo']).is_dir() and claude_opens_desktop(cli, env, repo):
            result = subprocess.run([cli, '--desktop', '--resume', progress['workerSessionId']],
                                    cwd=repo, capture_output=True, text=True, timeout=15, env=env)
            destination = 'Claude Desktop'
        else:
            command = self.store / (request['id'] + '-resume-claude.command')
            script = '#!/bin/sh\ncd ' + shlex.quote(str(repo)) + ' || exit 1\n'
            script += 'unset ' + ' '.join(markers) + '\n'
            script += 'exec ' + shlex.join([str(Path(cli).resolve()), '--resume', progress['resumeTarget']]) + '\n'
            # Replace any stale script or symlink rather than following it.
            command.unlink(missing_ok=True)
            command.write_text(script)
            command.chmod(0o700)
            result = subprocess.run(['/usr/bin/open', '-a', 'Terminal', str(command)], capture_output=True, text=True, timeout=15)
            destination = 'Claude in Terminal'
        if result.returncode:
            raise ValueError(result.stderr.strip() or f'Could not open {destination}')
        return {'destination': destination}

    def conversation_link(self, agent):
        session = (agent or {}).get('sessionId')
        if not session:
            return None
        if agent['provider'] == 'codex':
            return {'provider': 'codex', 'url': 'codex://threads/' + quote(session, safe='')}
        if agent['provider'] == 'claude' and sys.platform == 'darwin' and re.fullmatch(r'[A-Za-z0-9-]{1,80}', session):
            return {'provider': 'claude', 'available': self.repo.is_dir()}
        return None

    def scope_author(self, scope):
        recorded = next((item.get('agent') for item in self.session['iterations'] if item.get('id') == scope), None)
        return recorded or self.origin_agent()

    def open_origin_conversation(self, iteration=None):
        agent = self.scope_author(iteration or 'full')
        link = self.conversation_link(agent)
        if not link or link['provider'] != 'claude':
            raise ValueError('No Claude conversation is recorded for this review')
        if not link['available']:
            raise ValueError('The worktree that holds this conversation is gone')
        resume = shlex.join(['claude', '--resume', agent['sessionId']])
        cli = agent.get('cli') or shutil.which('claude')
        if not cli or not Path(cli).is_file():
            raise ValueError(f'Claude CLI is unavailable. Run {resume} in {self.repo}')
        env = claude_cli_env()
        if not claude_opens_desktop(cli, env, self.repo):
            raise ValueError(f'This Claude CLI cannot open Claude Desktop. Run {resume} in {self.repo}')
        result = subprocess.run([cli, '--desktop', '--resume', agent['sessionId']], cwd=self.repo, capture_output=True, text=True, timeout=15, env=env)
        if result.returncode:
            raise ValueError(result.stderr.strip() or 'Could not open Claude Desktop')
        return {'destination': 'Claude Desktop'}

    @contextmanager
    def merge_request_lock(self):
        with (self.store / f'{self.session_id}-merge-request.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def merge_queue(self):
        return merge_queue(self.store)

    def request_merge(self, revision, title, description, instructions='', keep_commits=None, commits=None):
        with self.merge_request_lock():
            return self.save_merge_request(revision, title, description, instructions, keep_commits, commits)

    def save_merge_request(self, revision, title, description, instructions='', keep_commits=None, commits=None):
        branch = self.branch
        if self.git('branch', '--show-current').strip() != self.branch:
            raise ValueError('The checked-out branch changed')
        self.refresh()
        if self.branch != branch or self.git('branch', '--show-current').strip() != branch:
            raise ValueError('The checked-out branch changed')
        if revision != self.approval_revision():
            raise ValueError('Reviewed files changed. Refresh and review the updated diff before approving.')
        if not self.branch or self.branch == self.target or not self.files:
            raise ValueError('No branch changes to merge')
        if any(file['submoduleDirty'] for file in self.files):
            raise ValueError('Commit uncommitted submodule changes inside the submodule, then refresh and approve.')
        if self.git('branch', '--show-current').strip() != self.branch:
            raise ValueError('The checked-out branch changed')
        if not isinstance(title, str) or len(title) > 250 or not isinstance(description, str) or len(description) > 20000:
            raise ValueError('Invalid merge notes')
        if not isinstance(instructions, str) or len(instructions) > 10000:
            raise ValueError('Invalid merge instructions')
        drafted = bool(self.session['mergeDraft'].get('keepCommits'))
        if keep_commits is not None and not isinstance(keep_commits, bool):
            raise ValueError('Invalid merge mode')
        # The person approves the mode the page showed; a page from before the agent changed it must refresh first.
        if keep_commits is not None and keep_commits != drafted:
            raise ValueError('The agent changed whether the branch lands as separate commits. Refresh and review before approving.')
        if commits is not None and (not isinstance(commits, list) or not all(isinstance(commit, str) for commit in commits)):
            raise ValueError('Invalid commit list')
        # Approval follows content, but a keep-commits approval also lands the series the confirmation listed.
        if drafted and commits is not None and commits != [c['commit'] for c in self.branch_commits(self.git('merge-base', self.target, 'HEAD').strip())]:
            raise ValueError('The branch\'s commits changed since the page loaded. Refresh and review the series before approving.')
        previous = self.merge_request()
        if previous and previous['status'] == 'cancelled' and process_alive(previous.get('mergePid')):
            raise ValueError('The withdrawn approval\'s merge attempt is still stopping. Approve again once it ends.')
        if previous and previous['status'] in ('pending', 'working'):
            expected = revision if 'reviewedRevision' in previous else self.revision
            if previous.get('reviewedRevision', previous['revision']) != expected:
                raise ValueError('Withdraw the previous approval before approving a different diff')
            return previous
        agent = self.origin_agent()
        if not agent or agent.get('provider') not in ORIGIN_PROVIDERS or not agent.get('sessionId'):
            raise ValueError(f'No originating agent conversation detected. Start {launcher(self.config)} from your Codex, Claude or Antigravity session first.')
        if blocker := self.handoff_blocker(merging=True):
            raise ValueError(blocker)
        if previous:
            write_json(self.store / 'queue-history' / (previous['id'] + '.json'), previous)
        request = {'id': secrets.token_hex(12), 'status': 'pending', 'delivery': 'not_sent', 'deliveryMode': 'conversation',
                   'requestedAt': datetime.now(timezone.utc).isoformat(), 'revision': self.revision, 'reviewedRevision': revision,
                   'branch': self.branch, 'target': self.target, 'head': self.head, 'targetHead': self.target_head,
                   'repo': str(self.repo), 'mergeRoot': str(self.common.parent), 'sessionId': self.session_id,
                   'threadId': agent.get('sessionId') if agent['provider'] == 'codex' else None,
                   'agent': agent,
                   'title': title.strip(), 'description': description.strip(), 'instructions': instructions.strip(),
                   'comments': self.session['comments'], 'summary': 'Approval saved. Waiting for an agent.',
                   'pickupTimeout': self.config['merge']['pickup-timeout'], 'parallel': self.config['merge']['parallel'],
                   'stalledAfter': self.config['merge']['stalled-after'], 'keepCommits': drafted}
        # A private commit exposes the complete approved diff, including uncommitted files.
        tree = self.snapshot('queue-' + request['id'])
        request['snapshotBase'] = self.git('merge-base', self.target, 'HEAD').strip()
        request['snapshotCommit'] = self.git('commit-tree', tree, '-p', request['snapshotBase'],
                                           '-m', 'Approved pending changes for ' + self.branch).strip()
        request['snapshotRef'] = f'refs/{self.config["name"]}/queue/' + request['id']
        self.git('update-ref', request['snapshotRef'], request['snapshotCommit'])
        request['changedPaths'] = [f['path'] for f in self.files]
        if drafted:
            request['commits'] = [{key: c[key] for key in ('commit', 'subject')} for c in self.branch_commits(request['snapshotBase'])]
        snapshot_files = self.capture(before=request['snapshotBase'], after=request['snapshotCommit'])[3]
        if (self.capture()[-1] != self.revision or
                [(f['path'], f['fingerprint']) for f in snapshot_files] !=
                [(f['path'], f['fingerprint']) for f in sorted(self.files, key=lambda f: f['path'])]):
            raise ValueError('Files changed while saving the pending snapshot. Refresh and review before approving.')
        path = self.store / f'{self.session_id}-merge-request.json'
        request['path'] = str(path)
        cli = launcher(self.config)
        # The runtime's own copy, because the launcher runs whatever build a checkout has, which can be an older one.
        request['waitCommand'] = shlex.join([sys.executable, str(AGENT_RUNTIME / 'server.py'), '--repo', request['mergeRoot'],
                                             '--wait-merge-request', request['id']])
        request['prompt'] = (f'The user approved the full local review and delegated completing the local merge. '
            f'Read merge request {request["id"]} at {path} and verify it is still pending. '
            'This request was sent to the conversation that wrote the change, just like review comments. '
            + PREPARE_NOW + KEEP_TARGET +
            'Do not run git pull on the feature branch. '
            'Resolve conflicts yourself, preserving the feature intent and unrelated changes. After updating the branch, inspect the complete diff and current review comments. '
            'Handle release readiness and required validation yourself: address actionable comments, fix failing checks, '
            'rebase onto the target and resolve conflicts as needed. Unresolved comment flags are not merge blockers. '
            'This approval authorizes corrections needed to finish the existing task; do not ask for fresh approval for fixes or rebasing. '
            'Do not stop at a list of tests, comments or rebase work for the user. Keep fixing and retrying until merged. '
            'Preserve unrelated edits, do not add unrelated features, and do not weaken tests or bypass validation to make checks pass. '
            'Execution runs the configured merge checks and the Worktrunk merge hooks on the prepared branch. '
            'Do not run the same validation immediately beforehand on unchanged content just to run it again; '
            'run extra checks only for an actual correction or unresolved concern. '
            'Before each attempt, verify the request is still pending and the branch and target are the intended ones. '
            'A withdrawn approval must never merge. Use Worktrunk hooks and default cleanup; do not push. '
            "Do not open review or queue pages in any browser, including Chrome, any agent's built-in browser and Computer Use; "
            'the user opens them manually, and the CLI commands below provide the approval, comments and merge status. '
            f'Use {cli} --base {self.target} --merge-request {request["id"]} to inspect the approval and latest comments. '
            f'After validation, use {cli} --base {self.target} --execute-merge-request {request["id"]} '
            '--title "<final Conventional Commit title>" --description-file /absolute/path/to/final-description.txt. '
            + (KEEP_COMMITS if drafted else 'Prepare one sensible commit describing the complete final behavior and validation. ') +
            'If execution fails, inspect its log, correct the cause and execute the SAME request again; the approval remains pending. '
            'Execution starts a detached process that survives shell time limits. Do not start another attempt while its mergePid is alive. '
            f'Right after each execution, wait for it with {request["waitCommand"]}, as a background command when your shell limits how long a command '
            'may run, and without hiding its output. It returns as soon as the merge lands (exit status 0) or stops (1), and says why it stopped. '
            'It works from every directory, also once the merge removed this worktree. '
            'Do not write your own polling loop, and keep handling the request until it finishes. Read executionLog for validation output. '
            'Work in this existing worktree; do not create another. '
            f'Record this approval as one user interaction named merge-{request["id"]}; finish/update its snapshot after corrections '
            'and before merging removes the worktree. Internal retries are not new user interactions. '
            'Only report a blocker if completion truly requires unavailable credentials, an external service, or a decision outside this task. '
            'If completion requires an external decision, mark the saved request blocked with a clear summary so the queue can continue. '
            'Report success only after the saved request status is merged, and reply in this conversation.'
            + (' ' + self.config['merge']['instructions'].strip() if self.config['merge']['instructions'].strip() else ''))
        if request['instructions']:
            request['prompt'] += '\n\nAdditional merge instructions from the user:\n' + request['instructions']
        write_json(path, request)
        self.notify_merge_request(request)
        return request

    def notify_merge_request(self, request):
        notify_merge_request(request)

    def cancel_merge_request(self, request_id):
        with self.merge_request_lock():
            request = self.merge_request()
            if not request or request['id'] != request_id or not withdrawable(self.store, request):
                raise ValueError('Only a pending approval, or one whose merge batch still validates, can be withdrawn')
            request.update(status='cancelled', summary='Approval withdrawn. The agent must not merge this request.')
            write_json(Path(request['path']), request)

    def review_handoff(self):
        handoff = read_json(self.store / f'{self.session_id}-review-handoff.json', None)
        if handoff and handoff['status'] == 'running' and handoff.get('workerPid') and not process_alive(handoff['workerPid']):
            handoff.update(status='failed', summary=handoff.get('summary') or 'The agent stopped before reporting back. Copy the request into its chat.')
        if handoff and handoff['status'] == 'failed':
            comments = read_json(self.store / f'{self.session_id}.json', self.session).get('comments', [])
            retry = [c for c in comments if c.get('handoff') == handoff['id'] and c.get('sentAt')]
            replies = [r for c in comments for r in c.get('replies') or [] if r.get('handoff') == handoff['id'] and r.get('sentAt')]
            if retry or replies:
                for item in retry + replies:
                    item.pop('sentAt', None)
                    item.pop('handoff', None)
                self.session['comments'] = comments
                self.save_session('comments')
        return handoff

    def merge_blocker(self, merge_id=None):
        """Why Approve & merge is unavailable right now, if anything stops it. The page shows it next to the button."""
        if merge_id:
            return 'This page shows a queued merge request. Approve from its live review.'
        if self.job['status'] == 'merged':
            return f'Already merged into {self.target}.'
        if self.job['status'] == 'running':
            return 'A merge is running.'
        request = self.merge_request()
        if request and request['status'] in ('pending', 'working'):
            return 'A merge is already requested.'
        if not self.worktree_available():
            return 'Only the live worktree can be merged. It is gone or on another branch.'
        if not self.branch:
            return 'No branch is checked out.'
        if self.branch == self.target:
            return f'The checked-out branch is the merge target, {self.target}.'
        if not self.files:
            return f'No changes against {self.target} to merge.'
        if dirty := next((file['path'] for file in self.files if file['submoduleDirty']), None):
            return f'Commit the uncommitted changes inside {dirty}, then refresh.'
        if self.discard_pending():
            return 'You asked the agent to discard this branch. Send it a note with Send to agent to change your mind.'
        return self.handoff_blocker(merging=True)

    def handoff_blocker(self, merging=False):
        """Why the reviewer cannot send review comments, or approve the merge when merging, to the agent right now, if anything stops it."""
        if not self.worktree_available():
            return 'Only the live worktree review can be sent to its agent.'
        agent = self.origin_agent()
        if not agent or agent.get('provider') not in ORIGIN_PROVIDERS or not agent.get('sessionId'):
            return f'No originating agent conversation detected. Start {launcher(self.config)} from your Codex, Claude or Antigravity session first.'
        if read_json(self.store / f'{self.session_id}.json', self.session).get('pendingIteration'):
            return f"The agent is still working on its current request. {'Approve' if merging else 'Send the review'} after it finishes its turn."
        request = self.merge_request()
        if request and request['status'] in ('pending', 'working'):
            return 'A merge is requested; the merge agent receives every comment.'
        handoff = self.review_handoff()
        if handoff and handoff['status'] == 'running':
            return 'The agent is still handling the previous review.'
        return None

    def discard_blocker(self, merge_id=None):
        """Why Discard is unavailable right now, if anything stops it. The page shows it as the button's title."""
        if merge_id:
            return 'This page shows a queued merge request. Discard from its live review.'
        request = self.merge_request()
        if self.job['status'] in ('running', 'merged') or (request and request['status'] == 'merged'):
            return 'This branch is merging or already merged.'
        if request and request['status'] in ('pending', 'working'):
            return 'A merge is requested. Withdraw it from the merge queue before discarding the branch.'
        if request and request['status'] == 'cancelled' and process_alive(request.get('mergePid')):
            return 'The withdrawn approval\'s merge attempt is still stopping. Discard once it ends.'
        if not self.worktree_available():
            return self.handoff_blocker()
        if reviews_own_target(self.branch, self.target, remote_names(self.common)):
            return f'This review compares {self.branch} with its own target, {self.target}. Only a branch reviewed against another target can be discarded.'
        git_dir = checkout_git_dir(self.repo)
        if git_dir is None or git_dir.resolve() == self.common.resolve():
            return "This is the repository's main checkout. Only a linked worktree can be discarded."
        current, legacy = review_identities(str(self.repo), self.branch, self.target, git_dir)
        if self.session_id not in (current, legacy) or (self.session_id == legacy and (self.store / f'{current}.json').exists()):
            return 'This review belongs to an earlier worktree at this path. Discard from the review of the current one.'
        return self.handoff_blocker()

    def discard_pending(self):
        """A discard request queued in a Codex or Antigravity conversation that hasn't removed the worktree yet."""
        handoff = self.review_handoff()
        return bool(handoff and handoff.get('kind') == 'discard' and handoff['status'] == 'delivered' and self.worktree_available())

    def request_discard(self, branch):
        """Ask the conversation that wrote the change to drop the branch and remove its worktree and resources.

        The page asks the person to type the branch name; it must match here too, so no request discards by accident."""
        if blocker := self.discard_blocker():
            raise ValueError(blocker)
        if not isinstance(branch, str) or branch.strip() != self.branch:
            raise ValueError(f'Type the branch name, {self.branch}, to confirm discarding it.')
        instructions = self.config['discard']['instructions'].strip()
        handoff = {'id': secrets.token_hex(12), 'kind': 'discard', 'status': 'running', 'sentAt': datetime.now(timezone.utc).isoformat(),
                   'agent': self.origin_agent(), 'repo': str(self.repo), 'branch': self.branch, 'target': self.target,
                   'comments': [], 'note': '', 'summary': ''}
        handoff['prompt'] = (f'The user reviewed branch {self.branch} (targeting {self.target}) in {self.repo} and decided to discard it. '
            'Handle this as if they had typed it in this conversation. Do not merge, approve or request a merge, do not commit or push, '
            'do not finish the open review interaction or begin a new one, and do not open review or queue pages in any browser. '
            'Stop the background commands you started for this work, such as builds, tests, app runs and demo recordings. '
            f'Then remove the worktree at {self.repo}, uncommitted and untracked files included, delete the branch {self.branch} '
            'even though it is not merged, and remove the resources created for it, such as its simulator and caches. Use the '
            "repository's worktree tool so its removal hooks run. "
            f'Leave {self.target}, every other branch and every other worktree untouched. '
            'End with a short note of what you removed and anything you could not remove.\n'
            + (f'\nRepository instructions:\n{instructions}\n' if instructions else ''))
        path = self.store / f'{self.session_id}-review-handoff.json'
        handoff['path'] = str(path)
        with path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            write_json(path, handoff)
            try:
                handoff['workerPid'] = self.launch_review_worker(path, handoff['id'])
            except OSError as error:
                handoff.update(status='failed', summary=f'Could not start the agent: {error}. Ask it to discard the branch in its chat.')
            write_json(path, handoff)
        return handoff

    def handoff_state(self):
        handoff = self.review_handoff()
        comments = read_json(self.store / f'{self.session_id}.json', self.session).get('comments', [])
        return {'last': {k: v for k, v in handoff.items() if k != 'prompt'} if handoff else None, 'blocker': self.handoff_blocker(),
                'unsent': sum(map(sendable, comments))}

    def send_review(self, note):
        """Send the reviewer's new comments to the conversation that wrote the change."""
        if not isinstance(note, str) or len(note) > 10000:
            raise ValueError('The note for the agent must be at most 10000 characters')
        if blocker := self.handoff_blocker():
            raise ValueError(blocker)
        comments = [c for c in self.session['comments'] if sendable(c)]
        if not comments and not note.strip():
            raise ValueError('No new unresolved comments to send. Add a comment or a note for the agent.')
        current = {f['path']: f['fingerprint'] for f in self.files}
        def location(comment):
            where = 'whole file' if comment['side'] == 'file' else f"{comment['side']} side, line {comment['line']}" + (
                f"–{comment['endLine']}" if comment.get('endLine', comment['line']) != comment['line'] else '')
            if comment.get('scope', 'full') != 'full':
                where += ', reviewed in ' + ({'thread': 'this thread', 'branch-start': 'branch start', 'target': f'latest local {self.target}'}.get(comment['scope']) or f"interaction {comment['scope']}")
            if current.get(comment['path']) != comment['fingerprint']:
                where += ', written against an earlier version of the file'
            finding = (comment.get('author') or {}).get('kind') == 'agent-review'
            thread = [('Agent review finding:' if finding else None, comment['text'])] + [
                ('Reviewer replied:' if reply.get('author') == 'person' else 'You replied:', reply['text']) for reply in comment.get('replies') or []]
            return f"- [{comment['id']}] {comment['path']} ({where})\n" + '\n'.join(
                '\n'.join((['  ' + speaker] if speaker else []) + ['  ' + ('  ' if speaker else '') + line for line in text.splitlines()])
                for speaker, text in thread)
        cli = launcher(self.config)
        agent = self.origin_agent()
        handoff = {'id': secrets.token_hex(12), 'status': 'running', 'sentAt': datetime.now(timezone.utc).isoformat(),
                   'agent': agent, 'repo': str(self.repo), 'branch': self.branch, 'target': self.target,
                   'comments': [c['id'] for c in comments], 'note': note.strip(), 'summary': ''}
        handoff['prompt'] = (f'The user finished a review pass of branch {self.branch} (merging into {self.target}) in {self.repo} '
            'and sent you their review feedback. Handle it as if they had typed it in this conversation: address each actionable comment '
            'in this worktree. Treat this as one new user interaction and follow the repository agent instructions, including '
            f'{cli} --base {self.target} --begin-iteration <new id> --request "<summary>" before changing files, the usual validation, and '
            f'{cli} --base {self.target} --finish-iteration <same id> with an updated title and description afterwards. '
            'Line numbers refer to the old or new side of the reviewed diff. If a comment asks a question or you disagree with it, '
            'answer it instead of changing code. A comment with replies is a conversation: answer its latest reviewer reply. '
            'Do not merge, approve or request a merge, and do not open review or queue pages in any browser; the user opens them. '
            f'Record a short reply to each comment with {cli} --base {self.target} --reply-comment <id> --reply "<reply>", adding --resolve '
            'when it is fully addressed, so the reviewer can answer it on the page, and end with the same replies by comment ID.\n\n'
            + (f'Reviewer note:\n{note.strip()}\n\n' if note.strip() else '')
            + ('Review comments:\n' + '\n'.join(location(c) for c in comments) if comments else 'No line comments.') + '\n')
        path = self.store / f'{self.session_id}-review-handoff.json'
        handoff['path'] = str(path)
        with path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            write_json(path, handoff)
            try:
                handoff['workerPid'] = self.launch_review_worker(path, handoff['id'])
            except OSError as error:
                handoff.update(status='failed', summary=f'Could not start the agent: {error}. Copy the request into its chat.')
            write_json(path, handoff)
        if handoff['status'] == 'running':
            for comment in comments:
                if replies := unsent_replies(comment):
                    comment['resolved'] = False
                    for reply in replies:
                        reply.update(sentAt=handoff['sentAt'], handoff=handoff['id'])
                comment.update(sentAt=handoff['sentAt'], handoff=handoff['id'])
            self.save_session('comments')
        return handoff

    def launch_review_worker(self, path, handoff_id):
        with (self.store / f'{handoff_id}-review-delivery.log').open('a') as log:
            return subprocess.Popen([sys.executable, str(AGENT_RUNTIME / 'agent.py'), '--review', str(path)],
                                    stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True).pid

    def recover_interrupted_merge(self, request):
        """Record an approval that already landed as merged; return any other interrupted one to pending."""
        if request and (fields := landed_fields(self.common, request)):
            request.update(fields)
            write_json(Path(request['path']), request)
        if request and (request['status'] == 'working' or (request['status'] == 'pending' and request.get('executionLog') and request.get('mergePid'))) and not process_alive(request.get('mergePid')) \
                and not command_left_running(request):
            request.update(stopped_fields(INTERRUPTED))
            write_json(Path(request['path']), request)
        return request

    def launch_merge_request(self, request_id, title, description):
        with self.merge_request_lock():
            request = self.recover_interrupted_merge(self.merge_request())
            if not request or request['id'] != request_id or request['status'] not in ('pending', 'working'):
                raise ValueError('No matching pending approval')
            if process_alive(request.get('mergePid')):
                return {key: request.get(key) for key in ('id', 'status', 'mergePid', 'executionLog')}
            if command_left_running(request):
                raise ValueError(f'The merge command of the previous attempt still runs in process group {request["mergePid"]} and may land this approval. '
                                 'Wait for the request again; execute it only once that attempt is recorded as stopped.')
            if self.branch != request['branch'] or self.target != request['target']:
                raise ValueError('The approved branch or target changed')
            self.validate_message(title, description)
            ready = self.ready_snapshot(request_id)
            message = self.store / (request_id + '-execution-message.txt')
            message.write_text(description)
            log_path = self.store / (request_id + '-execution.log')
            with log_path.open('a') as log:
                process = subprocess.Popen([sys.executable, str(ASSETS / 'server.py'), '--repo', self.repo,
                    '--base', self.target, '--execute-merge-request', request_id, '--merge-worker',
                    '--title', title, '--description-file', str(message)], cwd=self.repo,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True)
            request.update(mergePid=process.pid, executionLog=str(log_path), readyAt=datetime.now(timezone.utc).isoformat(), **ready,
                           pickedUpAt=request.get('pickedUpAt') or datetime.now(timezone.utc).isoformat(), stoppedAt=None, stopSeenAt=None, summary='Detached merge execution started. Wait for it with --wait-merge-request.')
            write_json(Path(request['path']), request)
            return {**{key: request[key] for key in ('id', 'status', 'mergePid', 'executionLog')},
                    'wait': request.get('waitCommand') or f'{launcher(self.config)} --wait-merge-request {request_id}'}

    def ready_snapshot(self, request_id):
        """A private commit of the prepared content, which a batch stacks behind the approval that merges first."""
        base = self.git('merge-base', self.target, 'HEAD').strip()
        return {'readyBase': base, 'readyCommit': self.git('commit-tree', self.snapshot('ready-' + request_id), '-p', base,
                                                           '-m', 'Prepared changes for ' + self.branch).strip()}

    def validate_merge_batch(self, request_id):
        """With the prepared commit frozen and the queue turn held, validate it once together with the approvals waiting behind it."""
        head = self.git('rev-parse', 'HEAD').strip()
        try:
            batch = validate_batch(self.store, repository_root(self.store), self.config, request_id,
                                   leader={'snapshotCommit': head, 'snapshotBase': self.target_head})
        except Exception as error:
            self.log_merge(f'Merge batch validation could not run ({error}); merging with full validation.\n')
            return
        if batch:
            others = ', '.join(member['branch'] for member in batch['members'][1:])
            self.log_merge(f'Merge batch {batch["id"]} with {others} {batch["status"]}; its log is {batch["log"]}\n')

    def execute_merge_request(self, request_id, title, description, wait=False):
        with self.merge_request_lock():
            request = self.recover_interrupted_merge(self.merge_request())
            if not request or request['id'] != request_id or request['status'] != 'pending':
                raise ValueError('No matching pending approval')
            if request.get('workerPid') and not process_alive(request['workerPid']):
                request.update(workerPid=None)
            request.update(mergePid=os.getpid(), readyAt=request.get('readyAt') or datetime.now(timezone.utc).isoformat(), stoppedAt=None, stopSeenAt=None,
                           summary='Ready. The execution waits for the merges that were ready earlier.')
            write_json(Path(request['path']), request)
        try:
            with queue_slot(self.store, request_id, wait=wait):
                self.execute_queued_merge(request_id, title, description)
        except Exception as error:
            with self.merge_request_lock():
                request = self.merge_request()
                # A finished attempt recorded its own result; anything else that ends one is a stop, too.
                if request and request['id'] == request_id and request['status'] == 'pending' and request.get('mergePid') == os.getpid():
                    request.update(stopped_fields(str(error)))
                    write_json(Path(request['path']), request)
            raise

    def execute_queued_merge(self, request_id, title, description):
        with self.merge_request_lock():
            request = self.recover_interrupted_merge(self.merge_request())
            if not request or request['id'] != request_id or request['status'] != 'pending':
                raise ValueError('No matching pending approval')
            if self.git('branch', '--show-current').strip() != request['branch'] or self.target != request['target']:
                raise ValueError('The approved branch or target changed')
            # Approval covers completing the task; freeze the agent's prepared content for this attempt.
            self.refresh()
            self.merge_keep_commits = bool(request.get('keepCommits'))
            if self.git('merge-base', self.target, 'HEAD').strip() != self.target_head:
                self.rebase_onto_target(request_id)
                self.refresh()
            self.merge_backup_head = request['head']
            self.merge_request_id = request_id
            self.start_merge(self.revision, title, description)
            request.update(status='working', summary='The agent is validating and merging the prepared changes.',
                           preparedRevision=self.revision, mergePid=os.getpid(), mergingAt=datetime.now(timezone.utc).isoformat())
            write_json(Path(request['path']), request)
        while self.job['status'] == 'running':
            time.sleep(.1)
        with self.merge_request_lock():
            request = self.merge_request()
            if not request or request['id'] != request_id or request['status'] == 'cancelled':
                if request and request['id'] == request_id:
                    request.update(preparedRevision=self.revision, mergePid=None)
                    write_json(Path(request['path']), request)
                raise ValueError('Approval withdrawn during merge batch validation; the merge stopped before its command ran.')
            if self.job['status'] != 'merged':
                request.update(stopped_fields(self.job['log'][-10000:]), preparedRevision=self.revision)
            else:
                request.update(status='merged', preparedRevision=self.revision, summary=self.job['log'][-10000:])
                # The queue lock is still held, so the target is exactly this merge; a scheduled push publishes this commit.
                # The merge command may have removed this worktree, so read the target from the common directory.
                request.update(finishedAt=datetime.now(timezone.utc).isoformat(), title=title, description=description,
                               mergedCommit=common_git(self.common, 'rev-parse', self.target))
                if request.get('keepCommits'):
                    request['mergedCommits'] = landed_commits(self.common, request.get('preparedTarget') or self.target_head, request['mergedCommit'])
            write_json(Path(request['path']), request)
        if request['status'] != 'merged':
            raise ValueError('Merge attempt failed; fix the cause and retry the same request: ' + request['summary'])

    def update_request(self, request_id, **fields):
        with self.merge_request_lock():
            request = self.merge_request()
            if request and request['id'] == request_id and request['status'] == 'pending':
                request.update(fields)
                write_json(Path(request['path']), request)

    def rebase_onto_target(self, request_id):
        """Move prepared content onto a target that advanced, without conflict resolution or touching the approved changes.

        The merge squashes the branch into one commit anyway, so the worktree's complete content, uncommitted files
        included, is merged with the new target and becomes a single commit on it. A keep-commits merge replays each
        branch commit instead and leaves uncommitted content uncommitted on top."""
        base = self.git('merge-base', self.target, 'HEAD').strip()
        if any(line.split()[0] == ':160000' or line.split()[1] == '160000'
               for line in self.git('diff', '--raw', '--no-abbrev', base, self.target_head).splitlines() if line.startswith(':')):
            raise ValueError('The target moved a submodule pin. Rebase, update the submodule checkout, validate and retry the same request.')
        if getattr(self, 'merge_keep_commits', False):
            return self.replay_onto_target(request_id, base)
        branch, head = self.git('branch', '--show-current').strip(), self.git('rev-parse', 'HEAD').strip()
        prepared = self.snapshot('pre-rebase-' + request_id)
        merged = subprocess.run([git_executable(), 'merge-tree', '--write-tree', '--merge-base', base, self.target_head,
                                 self.git('commit-tree', prepared, '-p', 'HEAD', '-m', 'Prepared content').strip()],
                                cwd=self.repo, capture_output=True, text=True, timeout=120)
        if merged.returncode:
            raise ValueError('The target moved and the prepared changes conflict with it. Rebase, resolve, validate and retry the same request.')
        commit = self.git('commit-tree', merged.stdout.splitlines()[0], '-p', self.target_head,
                          '-m', f'Prepared {self.branch} on {self.target}').strip()
        # Merging can take a while; anything saved meanwhile must not be overwritten.
        if (self.git('branch', '--show-current').strip(), self.git('rev-parse', 'HEAD').strip()) != (branch, head) or \
                self.snapshot('pre-rebase-' + request_id) != prepared:
            raise ValueError('Files or the branch changed while moving onto the target. Inspect, validate and retry the same request.')
        self.git('reset', '--hard', commit)
        self.log_merge(f'Rebased the prepared changes onto {self.target} at {self.target_head[:12]}; the snapshot before it is {prepared}.\n')

    def replay_onto_target(self, request_id, base):
        """Replay each branch commit onto a target that advanced, like a rebase that stops at the first conflict
        without touching the worktree. Uncommitted content stays uncommitted on the replayed tip."""
        conflict = 'The target moved and the prepared changes conflict with it. Rebase, resolve, validate and retry the same request.'
        branch, head = self.git('branch', '--show-current').strip(), self.git('rev-parse', 'HEAD').strip()
        commits = self.commit_series(base)
        prepared = self.snapshot('pre-rebase-' + request_id)
        def merge_tree(merge_base, ours, theirs):
            result = subprocess.run([git_executable(), 'merge-tree', '--write-tree', '--merge-base', merge_base, ours, theirs],
                                    cwd=self.repo, capture_output=True, text=True, timeout=120)
            if result.returncode:
                raise ValueError(conflict)
            return result.stdout.splitlines()[0]
        tip = self.target_head
        for commit in commits:
            tree = merge_tree(commit['commit'] + '^', tip, commit['commit'])
            author = self.git('log', '-1', '--date=raw', '--format=%an%x00%ae%x00%ad', commit['commit']).rstrip('\n').split('\0')
            message = self.git('log', '-1', '--format=%B', commit['commit'], binary=True)
            result = subprocess.run([git_executable(), 'commit-tree', tree, '-p', tip, '-F', '-'], cwd=self.repo, input=message,
                                    capture_output=True, timeout=30, env={**os.environ, 'GIT_AUTHOR_NAME': author[0],
                                    'GIT_AUTHOR_EMAIL': author[1], 'GIT_AUTHOR_DATE': author[2]})
            if result.returncode:
                raise ValueError(result.stderr.decode(errors='replace').strip())
            tip = result.stdout.decode().strip()
        content = self.git('rev-parse', tip + '^{tree}').strip()
        if prepared != self.git('rev-parse', 'HEAD^{tree}').strip():
            content = merge_tree('HEAD', tip, self.git('commit-tree', prepared, '-p', 'HEAD', '-m', 'Prepared content').strip())
        if (self.git('branch', '--show-current').strip(), self.git('rev-parse', 'HEAD').strip()) != (branch, head) or \
                self.snapshot('pre-rebase-' + request_id) != prepared:
            raise ValueError('Files or the branch changed while moving onto the target. Inspect, validate and retry the same request.')
        # The index and worktree take the content first, staged, so force-added files stay tracked; the branch then moves
        # to the replayed tip, and an exit in between leaves the old commits with the replayed content uncommitted on top.
        self.git('read-tree', '-u', '--reset', content)
        self.git('update-ref', '-m', f'Replay onto {self.target}', 'HEAD', tip, head)
        self.log_merge(f'Replayed {len(commits)} commits onto {self.target} at {self.target_head[:12]}; the snapshot before it is {prepared}.\n')

    def log_merge(self, text):
        if getattr(self, 'stream_merge_log', False):
            print(text, end='', flush=True)
        with self.lock:
            self.job['log'] = (self.job['log'] + text)[-100000:]

    def command(self, args, env=None):
        with subprocess.Popen(args, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, stdin=subprocess.DEVNULL, env={**os.environ, 'NO_COLOR': '1', **(env or {})}) as process:
            for line in process.stdout:
                if getattr(self, 'stream_merge_log', False):
                    print(line, end='', flush=True)
                with self.lock:
                    self.job['log'] = (self.job['log'] + line)[-100000:]
            if process.wait():
                raise ValueError(f'Command failed: {args[0]} (see log)')

    def merge(self, revision, title, description):
        try:
            branch, target_head = self.branch, self.target_head
            merge_command = self.config['merge']['command']
            if getattr(self, 'merge_keep_commits', False) and merge_command[:2] == ['wt', 'merge'] and not {'--no-commit', '--no-squash'} & set(merge_command):
                raise ValueError('The configured merge command squashes the branch, so it cannot land these commits as they are. '
                                 'Add --no-commit or --no-squash to [merge] command, or ask for one squashed commit.')
            for preparation in self.config['merge']['prepare']:
                if any(re.search(pattern, f['path']) for pattern in preparation.get('paths', ['']) for f in self.files):
                    self.command([arg.replace('{target}', self.target) for arg in preparation['command']])
            if self.config['merge']['prepare']:
                with self.lock:
                    prepared = self.capture()
                    if self.git('branch', '--show-current').strip() != branch or prepared[1] != target_head:
                        raise ValueError('Branch or target moved during preparation. Rebase and retry the same request.')
                    self.head, self.target_head, self.base, self.files, self.blobs, self.revision = prepared
                    revision = self.revision
            for check in self.config['merge']['checks']:
                if any(re.search(pattern, f['path']) for pattern in check.get('paths', ['']) for f in self.files):
                    self.command(check['command'])
            # Freeze reviewed content again after validation, before touching the index.
            if self.capture()[-1] != revision:
                raise ValueError('Files changed during validation. Inspect the changes, validate and retry the same request.')
            if self.git('branch', '--show-current').strip() != self.branch:
                raise ValueError('The checked-out branch changed')
            self.command(['git', 'add', '--all'])
            if self.capture()[-1] != revision:
                raise ValueError('Files changed while staging. Merge stopped; staged changes remain available.')
            result = subprocess.run(['git', 'diff', '--quiet'], cwd=self.repo)
            if result.returncode:
                raise ValueError('Unstaged changes appeared during approval. Merge stopped.')
            self.validate_message(title, description)
            message = self.store / f'{self.session_id}-merge-message.txt'
            message.write_text(title.strip() + '\n\n' + description.strip() + '\n')
            # Preserve the original tip before making the final commits; iteration trees are separate.
            self.command(['git', 'update-ref', 'refs/wt-backup/' + self.branch, getattr(self, 'merge_backup_head', self.head)])
            keep_commits = getattr(self, 'merge_keep_commits', False)
            if keep_commits:
                commits = self.commit_series(self.target_head)
                if subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=self.repo).returncode:
                    self.log_merge(f'Amending uncommitted content into the last commit, {commits[-1]["subject"]}.\n')
                    self.command(['git', 'commit', '--amend', '--no-edit'])
                self.log_merge(f'Landing {len(commits)} commits as they are instead of one squashed commit.\n')
            else:
                self.command(['git', 'reset', '--soft', self.target_head])
                self.command(['git', 'commit', '--file', str(message)])
            prepared_files = [(f['path'], f['fingerprint']) for f in sorted(self.files, key=lambda f: f['path'])]
            if [(f['path'], f['fingerprint']) for f in self.capture()[3]] != prepared_files:
                raise ValueError('Commit hooks changed prepared files. Inspect the changes, validate and retry the same request.')
            committed = self.git('rev-parse', 'HEAD').strip()
            # The agent prepares rebases; Worktrunk runs validation and cleanup on the frozen attempt.
            if self.git('rev-parse', self.target).strip() != self.target_head:
                raise ValueError('Target moved during validation. Rebase, validate and retry the same request.')
            request_id = getattr(self, 'merge_request_id', None)
            if request_id and self.config['merge']['batch']['max'] > 1:
                self.validate_merge_batch(request_id)
                # Batch validation takes minutes; merge only the commit, files and target frozen before it.
                if self.git('branch', '--show-current').strip() != self.branch or self.git('rev-parse', 'HEAD').strip() != committed or \
                        [(f['path'], f['fingerprint']) for f in self.capture()[3]] != prepared_files or \
                        self.git('rev-parse', self.target).strip() != self.target_head:
                    raise ValueError('The branch, its files or the target changed during batch validation. Inspect, validate and retry the same request.')
                # The batch no longer validates, so a withdrawal either landed before this check or is refused after it.
                with self.merge_request_lock():
                    approval = self.merge_request()
                    if not approval or approval['id'] != request_id or approval['status'] not in ('pending', 'working'):
                        raise ValueError('The approval was withdrawn during batch validation. The merge stopped before its command ran.')
            if request_id:
                # A worker that exits after the merge command lands it is recorded from these by record_landed_merge.
                with self.merge_request_lock():
                    approval = self.merge_request()
                    if approval and approval['id'] == request_id:
                        approval.update(preparedCommit=committed, preparedTarget=self.target_head)
                        write_json(Path(approval['path']), approval)
            batch_id, env = validated_batch_env(self.store, self.config, request_id, self.git('rev-parse', 'HEAD^{tree}').strip()) if request_id else (None, {})
            if batch_id:
                self.log_merge(f'Merge batch {batch_id} validated this exact tree; merging with {", ".join(sorted(env)) or "no extra environment"}.\n')
            self.command([arg.replace('{target}', self.target) for arg in self.config['merge']['command']], **({'env': env} if env else {}))
            if keep_commits:
                try:
                    common_git(self.common, 'merge-base', '--is-ancestor', committed, self.target)
                except ValueError:
                    if common_git(self.common, 'rev-parse', self.target) == self.target_head:
                        raise ValueError(f'The merge command finished, but {self.target} does not contain the branch tip {committed[:12]}. '
                                         'Check that the merge command lands the branch without squashing or rewriting commits.')
                    # The content landed and the command may have removed the worktree, so the attempt cannot be retried.
                    self.log_merge(f'The merge command rewrote the commits: {self.target} moved but does not contain the branch tip {committed[:12]}. '
                                   'Recorded as merged with the commits that landed; check the merge command.\n')
            self.job['status'] = 'merged'
        except Exception as error:
            with self.lock:
                self.job['status'] = 'failed'
                self.job['log'] += f'\n{error}\n'


class ReviewRegistry:
    def __init__(self, store):
        self.store = store
        self.reviews = {}
        self.lock = threading.RLock()

    def get(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(r'[0-9a-f]{24}', session_id):
            raise ValueError('Open a review link with its review identity')
        with self.lock:
            saved = read_json(self.store / 'reviews' / f'{session_id}.json', None)
            if not saved:
                request = next((r for r in queue_requests(self.store) if r.get('sessionId') == session_id), None)
                if not request or not request.get('snapshotCommit'):
                    raise ValueError('Unknown review')
                # Queue approvals predating the shared server already have durable Git snapshots.
                saved = {'sessionId': session_id, 'repo': request['repo'], 'common': str(self.store.parent),
                         'branch': request['branch'], 'target': request['target'], 'head': request['snapshotCommit'],
                         'targetHead': request['snapshotBase'], 'base': request['snapshotBase'], 'tree': request['snapshotCommit']}
                write_json(self.store / 'reviews' / f'{session_id}.json', saved)
            if session_id not in self.reviews:
                # Always start from the saved branch identity, even if the checkout was removed
                # or has since switched to a different branch.
                self.reviews[session_id] = Review(saved['repo'], saved['target'], state_dir=self.store, saved=saved)
            return self.reviews[session_id]


def register_review(review):
    tree = review.snapshot('server-live')
    write_json(review.store / 'reviews' / f'{review.session_id}.json', {
        'sessionId': review.session_id, 'repo': str(review.repo), 'common': str(review.common),
        'branch': review.branch, 'target': review.target, 'head': review.head,
        'targetHead': review.target_head, 'base': review.base, 'tree': tree})


class ReviewServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer resolves the host's FQDN while binding, a reverse DNS lookup that can stall for
        # minutes on some machines. A loopback server never needs it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, status, data, content_type='application/json'):
        if content_type == 'application/json':
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        target = urlparse(self.path)
        if not self.path.startswith('/') or target.scheme or target.netloc:
            self.send(400, {'error': 'Send the request target as a path'})
            return False
        local = f'127.0.0.1:{self.server.server_port}'
        registry = getattr(self.server, 'registry', None)
        remote = registry and remote_host(registry.store)
        host = self.headers.get('Host')
        forwarded_host = (self.headers.get('X-Forwarded-Host') or '').removesuffix(':443')
        # A proxy that rewrites Host to this address still marks what it forwards.
        forwarded = any(self.headers.get(name) for name in ('Forwarded', 'X-Forwarded-For', 'X-Forwarded-Host', 'X-Forwarded-Proto'))
        if forwarded and (not remote or forwarded_host not in ('', remote)):
            self.send(403, {'error': 'Remote access is off. Run the launcher with --remote-host to turn it on.'})
            return False
        if host != local and (not remote or host.removesuffix(':443') != remote):
            self.send(403, {'error': 'Invalid host'})
            return False
        if target.path.startswith('/api/'):
            if not secrets.compare_digest(self.headers.get('X-Review-Token', '').encode(), self.server.token.encode()):
                self.send(403, {'error': 'Open the review URL printed by the launcher'})
                return False
            if self.headers.get('Origin') not in (None, 'http://' + local, remote and 'https://' + remote):
                self.send(403, {'error': 'Invalid origin'})
                return False
        return True

    def selected_review(self, url):
        if not hasattr(self.server, 'registry'):
            self.server.review.media_secret = self.server.token.encode()
            return self.server.review  # Single-review test servers and older callers.
        query = parse_qs(url.query)
        session_id = query.get('review', [None])[0]
        if not session_id and (merge_id := query.get('merge', [None])[0]):
            request = next((r for r in queue_requests(self.server.registry.store) if r['id'] == merge_id), None)
            session_id = request.get('sessionId') if request else None
        review = self.server.registry.get(session_id)
        review.media_secret = self.server.token.encode()
        with review.lock:
            latest = read_json(review.store / f'{review.session_id}.json', review.session)
            if (latest.get('iterations'), latest.get('pendingIteration'), latest.get('agent')) != (review.session.get('iterations'), review.session.get('pendingIteration'), review.session.get('agent')):
                review.historical.clear()
            review.session = latest
        return review

    def send_movie(self, path):
        """Stream a movie with byte ranges, which video elements need to seek and Safari needs to play at all."""
        size = path.stat().st_size
        start, end, status = 0, size - 1, 200
        if requested := self.headers.get('Range'):
            match = re.fullmatch(r'bytes=(\d*)-(\d*)', requested.strip())
            if match and match.group(1):
                start, end = int(match.group(1)), min(int(match.group(2) or size - 1), size - 1)
            elif match and match.group(2):
                start = max(0, size - int(match.group(2)))
            if not match or not any(match.groups()) or start > end:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            status = 206
        self.send_response(status)
        self.send_header('Content-Type', DEMO_MEDIA_TYPE)
        self.send_header('Content-Length', str(end - start + 1))
        self.send_header('Accept-Ranges', 'bytes')
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        # A demo ID always names the same movie.
        self.send_header('Cache-Control', 'private, max-age=86400')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        try:
            with path.open('rb') as file:
                file.seek(start)
                remaining = end - start + 1
                while remaining and (chunk := file.read(min(1 << 20, remaining))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Players abandon ranges whenever someone seeks.

    def do_GET(self):
        if not self.authorized():
            return
        try:
            url = urlparse(self.path)
            if url.path == '/demo':
                query = parse_qs(url.query)
                try:
                    movie = self.selected_review(url).demo_file(query.get('id', [''])[0], query.get('key', [''])[0])
                except PermissionError as error:
                    self.send(403, {'error': str(error)})
                    return
                except FileNotFoundError as error:
                    self.send(404, {'error': str(error)})
                    return
                self.send_movie(movie)
                return
            if url.path == '/demo-log':
                query = parse_qs(url.query)
                try:
                    log = self.selected_review(url).demo_log_file(query.get('id', [''])[0], query.get('key', [''])[0])
                except PermissionError as error:
                    self.send(403, {'error': str(error)})
                    return
                except FileNotFoundError as error:
                    self.send(404, {'error': str(error)})
                    return
                self.send(200, log.read_bytes(), 'text/plain; charset=utf-8')
                return
            iteration = parse_qs(url.query).get('iteration', [None])[0]
            if url.path == '/' or url.path[1:] in WEB_ASSETS[1:]:
                name = 'index.html' if url.path == '/' else url.path[1:]
                self.send(200, self.server.assets[name], mimetypes.guess_type(name)[0] or 'text/javascript')
                return
            if url.path == '/api/health':
                # Legacy launchers reuse the upgraded server instead of replacing it with old code.
                self.send(200, {'version': getattr(self.server, 'legacy_version', self.server.version),
                                'runtimeVersion': self.server.version, 'release': RELEASE})
                return
            if url.path == '/api/queue' and hasattr(self.server, 'registry'):
                self.send(200, {**merge_queue(self.server.registry.store), 'tool': self.server.tool})
                return
            if url.path == '/api/reviews' and hasattr(self.server, 'registry'):
                self.send(200, {'reviews': active_reviews(self.server.registry.store), 'tool': self.server.tool})
                return
            review = self.selected_review(url)
            if url.path == '/api/state':
                self.send(200, review.state(iteration, parse_qs(url.query).get('merge', [None])[0]))
            elif url.path == '/api/queue':
                self.send(200, review.merge_queue())
            elif url.path == '/api/feedback':
                self.send(200, review.feedback())
            elif url.path == '/api/summary':
                self.send(200, review.summary(iteration))
            elif url.path == '/api/merge-progress':
                self.send(200, review.merge_progress(parse_qs(url.query).get('merge', [None])[0]))
            elif url.path == '/api/run/destinations':
                self.send(200, {'destinations': review.run_destinations()})
            elif url.path == '/api/run/log':
                self.send(200, review.run_log(), 'text/plain; charset=utf-8')
            elif url.path == '/api/merge-log':
                self.send(200, review.merge_log_path(parse_qs(url.query).get('merge', [None])[0]).read_bytes(), 'text/plain; charset=utf-8')
            elif url.path == '/api/file':
                file = review.file(parse_qs(url.query).get('id', [''])[0], iteration)
                if file is None:
                    raise ValueError('Unknown file')
                lines = review.file_lines(file['id'], iteration)
                self.send(200, {'rows': file['rows'], 'limited': file['limited'], 'binary': file['binary'],
                                'oldCount': len(lines['old']), 'newCount': len(lines['new'])})
            elif url.path == '/api/file-lines':
                self.send(200, review.file_lines(parse_qs(url.query).get('id', [''])[0], iteration))
            elif url.path == '/api/definitions':
                self.send(200, {'languages': {language: sorted(review.definition_index(language)) for language in NAVIGATION}})
            elif url.path == '/api/definition':
                query = parse_qs(url.query)
                self.send(200, review.definition(query.get('name', [''])[0], query.get('language', ['swift'])[0]))
            elif url.path == '/api/source':
                self.send(200, review.source(parse_qs(url.query).get('path', [''])[0]))
            elif url.path == '/api/comment-source':
                self.send(200, review.comment_source(parse_qs(url.query).get('id', [''])[0], iteration))
            elif url.path == '/api/search':
                query = parse_qs(url.query)
                self.send(200, review.search(query.get('q', [''])[0], query.get('scope', ['diff'])[0], query.get('case', [''])[0] == '1', iteration))
            elif url.path == '/api/callers':
                query = parse_qs(url.query)
                self.send(200, review.callers(query.get('name', [''])[0], query.get('language', ['swift'])[0], query.get('path', [''])[0]))
            elif url.path == '/api/image':
                query = parse_qs(url.query)
                file = review.file(query.get('id', [''])[0], iteration)
                side = query.get('side', [''])[0]
                if file is None or not file['image'] or side not in ('old', 'new'):
                    raise ValueError('Unknown image')
                blob = review.view(iteration)[1][file['id']][side]
                if not blob:
                    self.send(404, {'error': 'No image on this side'})
                elif not (blob.startswith(b'\x89PNG\r\n\x1a\n') or blob.startswith(b'\xff\xd8\xff') or (blob.startswith(b'RIFF') and blob[8:12] == b'WEBP')):
                    self.send(422, {'error': 'Image unavailable. A Git LFS object may be missing locally; run git lfs pull.'})
                else:
                    self.send(200, blob, mimetypes.guess_type(file['path'])[0])
            elif url.path == '/api/export':
                self.send(200, {'branch': review.branch, 'revision': review.revision, **review.session})
            else:
                self.send(404, {'error': 'Not found'})
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            self.send(400, {'error': str(error)})

    def do_POST(self):
        if not self.authorized():
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= 100000 or self.headers.get('Content-Type') != 'application/json':
                raise ValueError('Expected bounded JSON request')
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError('Expected an object')
            url = urlparse(self.path)
            route = url.path
            if route in ('/api/queue/push', '/api/queue/push/cancel', '/api/queue/restart'):
                if not hasattr(self.server, 'registry'):
                    raise ValueError('Changing the merge queue needs the shared review server')
                store = self.server.registry.store
                if route == '/api/queue/restart':
                    restart_request(store, body.get('id'))
                elif route == '/api/queue/push':
                    if body.get('after') is not None and not isinstance(body['after'], str):
                        raise ValueError('Choose an approval in the queue')
                    schedule_push(store, body.get('after'), body.get('target', 'main'))
                else:
                    cancel_push(store)
                self.send(200, {**merge_queue(store), 'tool': self.server.tool})
                return
            if route == '/api/shutdown' and hasattr(self.server, 'registry'):
                if any(r.job['status'] == 'running' for r in self.server.registry.reviews.values()):
                    raise ValueError('Wait for the merge to finish')
                if (read_json(self.server.registry.store / 'scheduled-push.json', None) or {}).get('status') == 'pushing':
                    raise ValueError('Wait for the scheduled push to finish')
                self.send(200, {'status': 'stopping'})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            review = self.selected_review(url)
            if parse_qs(url.query).get('merge') and route in ('/api/merge', '/api/merge/cancel'):
                raise ValueError('Saved merge views are read-only')
            iteration = parse_qs(url.query).get('iteration', [None])[0]
            scope = iteration or 'full'
            if route == '/api/review-time':
                with review.lock:
                    timing = review.record_review_time(body.get('clientId'), body.get('scope'), body.get('elapsedMs'), body.get('intervals'))
                self.send(200, timing)
                return
            if route == '/api/rank':
                with review.lock:
                    review.start_ranking()
                self.send(200, review.state(iteration, parse_qs(url.query).get('merge', [None])[0]))
                return
            if route in ('/api/run', '/api/run/cancel'):
                # Listing destinations can take seconds, so it runs outside the review lock.
                if parse_qs(url.query).get('merge'):
                    raise ValueError('Saved merge views are read-only')
                if route == '/api/run':
                    if review.job['status'] == 'running':
                        raise ValueError('Wait for the merge to finish')
                    review.start_run(body.get('destination'))
                else:
                    review.cancel_run()
                self.send(200, review.state(iteration))
                return
            with review.lock:
                if route == '/api/feedback':
                    self.send(200, review.save_feedback(body.get('text'), body.get('file'), iteration, body.get('context')))
                    return
                if route == '/api/feedback/status':
                    self.send(200, review.set_feedback_status(body.get('id'), body.get('implemented')))
                    return
                if route == '/api/demos/open':
                    self.send(200, review.open_demos(body.get('ids')))
                    return
                if review.job['status'] == 'running':
                    raise ValueError('Wait for the merge to finish')
                if route == '/api/shutdown':
                    self.send(200, {'status': 'stopping'})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return
                if route == '/api/simulator':
                    self.send(200, {'simulator': review.open_simulator()})
                    return
                if route == '/api/simulator/dev-menu':
                    self.send(200, {'simulator': review.trigger_dev_menu()})
                    return

                if route == '/api/review/send':
                    if parse_qs(url.query).get('merge'):
                        raise ValueError('Saved merge views are read-only')
                    review.send_review(body.get('note', ''))
                    self.send(200, review.state(iteration))
                    return
                if route == '/api/discard':
                    if parse_qs(url.query).get('merge'):
                        raise ValueError('Saved merge views are read-only')
                    review.request_discard(body.get('branch'))
                    self.send(200, review.state(iteration))
                    return
                if route == '/api/conversation':
                    self.send(200, review.open_origin_conversation(iteration))
                    return
                if route == '/api/merge-conversation':
                    self.send(200, review.open_claude_conversation(parse_qs(url.query).get('merge', [None])[0]))
                    return
                if route == '/api/refresh':
                    if review.repo.exists() and review.git('branch', '--show-current').strip() != review.branch:
                        raise ValueError('This checkout now belongs to another branch. The saved review remains available.')
                    review.refresh()
                    if hasattr(self.server, 'registry') and review.repo.exists():
                        register_review(review)
                elif route == '/api/settings':
                    review.update_settings(body)
                elif route == '/api/comment':
                    file = review.file(body.get('file'), iteration)
                    side, line, text = body.get('side'), body.get('line'), body.get('text')
                    end_line = body.get('endLine', line)
                    if file is None or side not in ('old', 'new', 'file') or type(line) is not int or type(end_line) is not int or line < 0 or end_line < line or not isinstance(text, str) or not 1 <= len(text.strip()) <= 10000:
                        raise ValueError('Invalid comment')
                    if body.get('fingerprint') != file['fingerprint']:
                        raise ValueError('File changed in another review tab. Refresh before commenting.')
                    # Expanded context makes every line of a text side commentable, not only diff hunks.
                    count = len(review.file_lines(file['id'], iteration)[side]) if side != 'file' and file['rows'] else 0
                    if (side == 'file' and (line, end_line) != (0, 0)) or (side != 'file' and not 1 <= line <= end_line <= count):
                        raise ValueError('Comment range is outside the file')
                    # Reviewer workers and CLI replies write comments too, so change the saved session, not this process's copy.
                    comment = {'id': secrets.token_hex(8), 'file': file['id'], 'path': file['path'], 'side': side, 'line': line,
                               'endLine': end_line, 'text': text.strip(), 'resolved': False, 'fingerprint': file['fingerprint'], 'scope': scope}
                    review.edit_session(lambda session: session.setdefault('comments', []).append(comment))
                elif route == '/api/comment/reply':
                    review.reply_as_person(body.get('id'), body.get('text'))
                elif route == '/api/resolve':
                    def resolve(session):
                        comment = next((c for c in session.get('comments', []) if c['id'] == body.get('id')), None)
                        if comment is None or type(body.get('resolved')) is not bool:
                            raise ValueError('Unknown comment')
                        comment['resolved'] = body['resolved']
                    review.edit_session(resolve)
                elif route == '/api/viewed':
                    file = review.file(body.get('file'), iteration)
                    if file is None or type(body.get('viewed')) is not bool:
                        raise ValueError('Unknown file')
                    if body.get('fingerprint') != file['fingerprint']:
                        raise ValueError('File changed in another review tab. Refresh before marking Viewed.')
                    def mark(session):
                        viewed = session.setdefault('viewed', {})
                        if body['viewed']:
                            viewed[scope + ':' + file['id']] = file['fingerprint']
                        else:
                            viewed.pop(scope + ':' + file['id'], None)
                            if scope == 'full':
                                viewed.pop(file['id'], None)
                    review.edit_session(mark)
                elif route == '/api/merge':
                    review.request_merge(body.get('revision'), body.get('title', ''), body.get('description', ''), body.get('instructions', ''),
                                         body.get('keepCommits'), body.get('commits'))
                elif route == '/api/merge/cancel':
                    review.cancel_merge_request(body.get('id'))
                else:
                    self.send(404, {'error': 'Not found'})
                    return
            self.send(200, review.state(iteration, parse_qs(url.query).get('merge', [None])[0]))
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            self.send(400, {'error': str(error)})


def newer_release(release):
    """Whether a running server's release is newer than this launcher's, which then reuses it."""
    try:
        return tuple(map(int, release.split('.'))) > tuple(map(int, RELEASE.split('.')))
    except (AttributeError, ValueError):
        return False


def runtime_version():
    return digest(b''.join((ASSETS / name).read_bytes() for name in (*RUNTIME_SCRIPTS, *WEB_ASSETS)))


def shared_server(store, root, base, version):
    """The running shared server's URL, after starting it or replacing an older one; the caller holds server-launch.lock."""
    url = read_json(store / 'shared-server.json', {}).get('url')
    if url:
        try:
            headers = {'X-Review-Token': url.split('#')[1]}
            origin = url.split('#')[0]
            request = urllib.request.Request(origin + 'api/health', headers=headers)
            with urllib.request.urlopen(request, timeout=2) as response:
                running = json.load(response)
            if running.get('runtimeVersion', running['version']) != version and not newer_release(running.get('release')):
                request = urllib.request.Request(origin + 'api/shutdown', data=b'{}',
                    headers={**headers, 'Content-Type': 'application/json'})
                with urllib.request.urlopen(request, timeout=2):
                    pass
                url = None
        except (OSError, ValueError, urllib.error.HTTPError):
            url = None
    if not url:
        with (store / 'shared-server.log').open('a') as log:
            process = subprocess.Popen([sys.executable, str(ASSETS / 'server.py'), '--serve', '--repo', root, '--base', base],
                                       stdout=subprocess.PIPE, stderr=log, start_new_session=True, text=True)
            url = process.stdout.readline().strip()
            process.stdout.close()
            if not url.startswith('http://127.0.0.1:'):
                raise SystemExit(f'Review server failed; see {log.name}')
    return url


def restart_checkout(common, root):
    """The main checkout, which outlives the worktree that started the server."""
    return Path(common).parent if Path(common).name == '.git' else Path(root)


def restart_launcher(config, checkout, root):
    """The launcher to run from the main checkout. Without a configured one, the tool's own server.py at the same path in
    the main checkout, when it has one, since the worktree that started the server may be removed."""
    if config['launcher']:
        return config['launcher']
    try:
        same = Path(checkout) / (ASSETS / 'server.py').resolve().relative_to(Path(root).resolve())
    except ValueError:
        same = None
    return shlex.join([Path(sys.executable).name, str(same if same and same.is_file() else ASSETS / 'server.py')])


def main():
    global AGENT_RUNTIME
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--base', default='main', help='Local merge target (default: main)')
    parser.add_argument('--serve', action='store_true', help=argparse.SUPPRESS)
    # Review pages are only opened by the user; the flag stays accepted for older commands.
    parser.add_argument('--no-open', action='store_true', help=argparse.SUPPRESS)
    iterations = parser.add_mutually_exclusive_group()
    iterations.add_argument('--begin-iteration', metavar='ID')
    iterations.add_argument('--finish-iteration', metavar='ID')
    iterations.add_argument('--merge-request', metavar='ID', help='Inspect a pending user approval without merging')
    iterations.add_argument('--wait-merge-request', metavar='ID', help='Wait from any checkout until a merge lands (exit 0) or stops (exit 1); 3 when --wait ends first')
    iterations.add_argument('--execute-merge-request', metavar='ID', help='Agent-only: validate and merge a matching approval')
    parser.add_argument('--merge-worker', action='store_true', help=argparse.SUPPRESS)
    iterations.add_argument('--feedback', metavar='N', nargs='?', type=int, const=0, help='List open review tool feedback with its page context, newest first; N keeps the latest N')
    iterations.add_argument('--queue', action='store_true', help='Print repository merge queue and pending Git snapshots as JSON')
    iterations.add_argument('--queue-page', action='store_true', help='Open the lightweight repository merge queue page')
    iterations.add_argument('--overview-page', action='store_true', help="Print the URL of the page listing the repository's active reviews and its merge queue")
    iterations.add_argument('--remote-host', metavar='HOST', help='Accept requests that an HTTPS proxy on this Mac, such as tailscale serve, forwards as HOST, '
                            'and print the overview URL to open there; "off" stops accepting them')
    iterations.add_argument('--prepare-restart', action='store_true',
                            help='Ask every agent working on a live review to pause before a computer restart, and print who was asked as JSON')
    iterations.add_argument('--resume-after-restart', action='store_true',
                            help='After a restart: start the shared review server and message every agent --prepare-restart paused to continue')
    iterations.add_argument('--resume-merge-request', metavar='ID', help='Resume an interrupted or blocked approval in its existing worktree')
    iterations.add_argument('--implement-feedback', metavar='ID', action='append', help='Mark review tool feedback implemented (repeatable)')
    iterations.add_argument('--reopen-feedback', metavar='ID', action='append', help='Return review tool feedback to the open inbox (repeatable)')
    iterations.add_argument('--record-demo', metavar='SCENARIO', help="Start recording a demo of SCENARIO on the worktree's simulator")
    iterations.add_argument('--stop-demo', action='store_true', help='Stop the running demo recording and attach it to the review')
    iterations.add_argument('--demo-check', metavar='TEXT', help='Note a check with --result at this second of the running demo recording; '
                            'prints {"attached": false} when nothing is recording')
    iterations.add_argument('--add-demo', metavar='SCENARIO', help='Attach an existing movie (--file) as a demo of SCENARIO')
    iterations.add_argument('--remove-demo', metavar='ID', help='Delete a demo recording from the review')
    iterations.add_argument('--skip-demo', metavar='REASON', help='Explain why changes to UI paths need no demo recording')
    iterations.add_argument('--demos', action='store_true', help="Print this review's demo recordings as JSON")
    iterations.add_argument('--build-identity', action='store_true',
                            help="Print the agent thread's build number and label as JSON: the calling agent's, else the review's origin; null without one")
    iterations.add_argument('--agent-review', nargs='?', const='iteration', choices=('iteration', 'full'), metavar='SCOPE',
                            help='Have a fresh reviewer agent review this interaction (default) or the full branch, and print its findings as JSON')
    iterations.add_argument('--skip-agent-review', metavar='REASON', help='Explain why this interaction finishes without an agent review')
    iterations.add_argument('--reply-comment', metavar='ID', help='Answer a review comment with --reply, and --resolve it when fixed')
    parser.add_argument('--agent-review-worker', metavar='PATH', help=argparse.SUPPRESS)
    parser.add_argument('--wait', type=int, help='Seconds --agent-review waits for findings (default: 540), or --wait-merge-request for the merge (default: 7200)')
    parser.add_argument('--reply', default='', help='Reply text for --reply-comment')
    parser.add_argument('--resolve', action='store_true', help='Resolve the comment answered with --reply-comment')
    parser.add_argument('--request', default='')
    parser.add_argument('--summary', default='')
    parser.add_argument('--title', default='')
    parser.add_argument('--description-file', type=Path)
    parser.add_argument('--summary-file', type=Path, help='JSON change summary for the Summary tab, with --finish-iteration')
    parser.add_argument('--keep-commits', action='store_true',
                        help='With --finish-iteration: the next approval lands the branch as its own series of commits instead of one squashed commit')
    parser.add_argument('--file', type=Path, help='Movie for --add-demo')
    parser.add_argument('--appearance', choices=APPEARANCES, help='Appearance for --record-demo (default: [demos] appearance, dark)')
    parser.add_argument('--status-bar', choices=STATUS_BARS, help='Status bar for --record-demo: fixed shows 9:41 with full signal and battery (default: [demos] status-bar, live)')
    parser.add_argument('--text-size', choices=TEXT_SIZES, metavar='SIZE',
                        help='Content size for --record-demo, such as large or accessibility-large (default: [demos] text-size, the device\'s own)')
    parser.add_argument('--result', choices=DEMO_CHECK_RESULTS, help='Whether the --demo-check passed or failed')
    parser.add_argument('--detail', help='What --demo-check saw, such as the failure (at most 2000 characters)')
    args = parser.parse_args()
    if args.merge_worker and not args.execute_merge_request:
        parser.error('--merge-worker requires --execute-merge-request')
    if args.base.startswith('-') or not re.fullmatch(r'[A-Za-z0-9_./-]+', args.base):
        parser.error('Use a local branch name for --base')
    if args.appearance and not args.record_demo:
        parser.error('--appearance applies to --record-demo')
    if (args.status_bar or args.text_size) and not args.record_demo:
        parser.error('--status-bar and --text-size apply to --record-demo')
    if args.demo_check is not None and not args.result:
        parser.error('--demo-check needs --result pass or fail')
    if (args.result or args.detail is not None) and args.demo_check is None:
        parser.error('--result and --detail apply to --demo-check')
    if args.keep_commits and not args.finish_iteration:
        parser.error('--keep-commits applies to --finish-iteration')
    root =subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=args.repo, capture_output=True, text=True, check=True).stdout.strip()
    common = subprocess.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], cwd=root, capture_output=True, text=True, check=True).stdout.strip()
    config = load_config(root)
    store = Path(common) / config['name']
    store.mkdir(parents=True, exist_ok=True)
    metadata = store / 'shared-server.json'
    if args.queue:
        print(json.dumps(merge_queue(store), indent=2))
        return
    if args.wait_merge_request:
        try:
            status = wait_for_merge(store, args.wait_merge_request, 7200 if args.wait is None else max(args.wait, 0), config['name'],
                                    report=lambda text: print(text, flush=True))
        except ValueError as error:
            parser.error(str(error))
        raise SystemExit(status)
    if args.merge_request and (saved := find_request(store, args.merge_request)):
        # An approval belongs to its own worktree, wherever its agent asks from.
        git_dir = checkout_git_dir(saved['repo'])
        if git_dir and checked_out_branch(git_dir) == saved['branch']:
            root, args.base = saved['repo'], saved['target']
    if args.prepare_restart:
        print(json.dumps(prepare_restart(store), indent=2))
        return
    if args.resume_after_restart:
        with (store / 'server-launch.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            url = shared_server(store, root, args.base, runtime_version())
        print(json.dumps({**resume_after_restart(store), 'server': url.split('#')[0]}, indent=2))
        return
    if args.remote_host:
        try:
            host = set_remote_host(store, None if args.remote_host == 'off' else args.remote_host)
        except ValueError as error:
            parser.error(str(error))
        token = urlparse(read_json(metadata, {}).get('url', '')).fragment
        if not host:
            print('The review server accepts local requests only.')
        elif token:
            print(f'https://{host}/overview.html#{token}')
        else:
            print(f'Accepting {host}. Start a review, then run --remote-host again for the overview URL.')
        return
    if args.build_identity:
        target = os.environ.get(env_prefix(config['name']) + '_REVIEW_TARGET') or args.base
        agent = detect_agent(config['name']) or Review(root, target, identity_only=True).origin_agent()
        print(json.dumps(build_identity(store, agent)))
        return
    if args.demo_check is not None:
        try:
            result = Review(root, args.base, identity_only=True).add_demo_check(args.demo_check, args.result, args.detail)
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps(result))
        return
    if not args.serve:
        review = Review(root, args.base, auto_rank=False)
        if args.resume_merge_request:
            with review.merge_request_lock():
                request = review.merge_request()
                if (not request or request['id'] != args.resume_merge_request or request['status'] not in ('blocked', 'pending', 'working')
                        or process_alive(request.get('workerPid')) or process_alive(request.get('mergePid')) or command_left_running(request)):
                    parser.error('No matching stopped approval to resume')
                if review.branch != request['branch'] or review.target != request['target']:
                    parser.error('The approved branch or target changed')
                origin, saved = detect_agent(config['name']), request.get('agent') or {}
                if origin and all(origin.get(key) == saved.get(key) for key in ('provider', 'sessionId')):
                    request['agent'] = {**saved, 'cli': origin.get('cli') or saved.get('cli')}
                request.update(REDELIVERED)
                write_json(Path(request['path']), request)
            review.notify_merge_request(request)
            print('Resumed merge request ' + request['id'])
            return
        if args.feedback is not None or args.implement_feedback or args.reopen_feedback:
            if (args.feedback or 0) < 0:
                parser.error('--feedback N cannot be negative')
            for entry_id in args.implement_feedback or []:
                review.set_feedback_status(entry_id, True)
            for entry_id in args.reopen_feedback or []:
                review.set_feedback_status(entry_id, False)
            changed = (args.implement_feedback or []) + (args.reopen_feedback or [])
            entries = review.feedback()['entries']
            listed = [e for e in entries if e['status'] == 'open'][:args.feedback or None] if args.feedback is not None else []
            for entry in [e for e in entries if e['id'] in changed] + listed:
                print(feedback_report(entry))
            return
        if args.record_demo or args.stop_demo or args.add_demo or args.remove_demo or args.skip_demo or args.demos:
            if args.record_demo:
                recording = review.start_demo_recording(args.record_demo, args.appearance, args.status_bar, args.text_size)
                conditions = ''.join([', with a fixed status bar' if recording['statusBar'] == 'fixed' else
                                      ', keeping the status bar override already on the device' if recording['statusBar'] is None else '',
                                      f', text size {recording["textSize"]}' if recording['textSize'] else ''])
                if recording['verified']:
                    print(f'[demos] verify passed: {recording["verified"]}')
                print(f'Recording "{recording["title"]}" on {recording["device"]} in {recording["appearance"]} appearance{conditions}. '
                      f'Run the scenario, then stop with: {launcher(config)} --base {args.base} --stop-demo')
            elif args.stop_demo or args.add_demo:
                if args.add_demo and not args.file:
                    parser.error('--add-demo needs --file PATH')
                demo = review.stop_demo_recording() if args.stop_demo else review.add_demo(args.add_demo, args.file)
                print(f'Attached demo {demo["id"]} "{demo["title"]}" ({demo["durationSeconds"]:.1f} s) to this review.')
            elif args.remove_demo:
                print(f'Removed demo {review.remove_demo(args.remove_demo)["id"]}.')
            elif args.skip_demo:
                review.skip_demo(args.skip_demo)
                print('Recorded why this review has no demo.')
            else:
                print(json.dumps(review.demo_state(), indent=2))
            return
        if args.agent_review_worker:
            review.run_agent_review(args.agent_review_worker)
            return
        if args.agent_review or args.reply_comment or args.skip_agent_review:
            if args.skip_agent_review:
                review.skip_agent_review(args.skip_agent_review)
                print('Recorded why this interaction has no agent review.')
                return
            if args.reply_comment:
                comment = review.reply_comment(args.reply_comment, args.reply, args.resolve)
                print(f'Replied to comment {comment["id"]}' + (' and resolved it.' if comment['resolved'] else '.'))
                return
            record = review.wait_agent_review(review.start_agent_review(args.agent_review), 540 if args.wait is None else max(args.wait, 0))
            print(json.dumps({key: record.get(key) for key in ('id', 'status', 'reviewer', 'scope', 'summary', 'findings', 'log')}, indent=2))
            if record['status'] == 'running':
                print(f'The reviewer is still running. Run {launcher(config)} --base {args.base} --agent-review {record["scope"]} again to keep waiting.', file=sys.stderr)
            elif record['findings']:
                print(f'Fix each important finding, then answer every finding with {launcher(config)} --base {args.base} '
                      '--reply-comment <id> --reply "<what changed>" --resolve, or reply without --resolve to explain why not.',
                      file=sys.stderr)
            return
        if not args.merge_request and not args.execute_merge_request:
            review.record_agent()
    if args.begin_iteration or args.finish_iteration or args.merge_request or args.execute_merge_request:
        if args.merge_request:
            with review.merge_request_lock():
                request = review.recover_interrupted_merge(review.merge_request())
                if request and request['id'] == args.merge_request and request['status'] == 'pending' and not request.get('pickedUpAt'):
                    request['pickedUpAt'] = datetime.now(timezone.utc).isoformat()
                    write_json(Path(request['path']), request)
            if not request or request['id'] != args.merge_request:
                if not saved:
                    parser.error('No matching merge request')
                acknowledge_stop(saved['path'], config['name'])
                print(json.dumps({**saved, 'worktree': 'gone or on another branch'}, indent=2))
                return
            acknowledge_stop(request['path'], config['name'])
            print(json.dumps({**request, 'currentRevision': review.revision,
                              'changedSinceApproval': request['revision'] != review.revision, 'currentComments': review.session['comments']}, indent=2))
            return
        if args.execute_merge_request:
            description = args.description_file.read_text() if args.description_file else ''
            if args.merge_worker:
                review.stream_merge_log = True
                try:
                    review.execute_merge_request(args.execute_merge_request, args.title, description, wait=True)
                finally:
                    print(review.job['log'], flush=True)
            else:
                print(json.dumps(review.launch_merge_request(args.execute_merge_request, args.title, description)))
            return
        if args.begin_iteration:
            review.begin_iteration(args.begin_iteration, args.request)
            if not (review.store / 'reviews' / f'{review.session_id}.json').exists():
                register_review(review)  # Lists the review as active before its first interaction finishes.
            print('Recorded baseline for user interaction ' + args.begin_iteration)
            return
        description = args.description_file.read_text() if args.description_file else ''
        change_summary = None
        if args.summary_file:
            try:
                change_summary = json.loads(args.summary_file.read_text())
            except (OSError, json.JSONDecodeError) as error:
                parser.error(f'--summary-file: {error}')
        review.finish_iteration(args.finish_iteration, args.summary, args.title, description, change_summary, args.keep_commits)
        if not review.session.get('changeSummary'):
            print(f'Summary reminder: this review has no change summary. Pass --summary-file to {launcher(config)} --finish-iteration; '
                  'see the Summary tab section of the local-review README.', file=sys.stderr)
        if reminder := review.demo_reminder():
            print(f'Demo reminder: {reminder} See {launcher(config)} --help for --record-demo, --stop-demo and --skip-demo.', file=sys.stderr)
    def show_url(url):
        page = 'queue.html' if args.queue_page else 'overview.html' if args.overview_page else ''
        url = url.replace('/#', '/' + page + '?review=' + review.session_id + '#')
        print(url, flush=True)
        if args.finish_iteration:
            print(url.replace('#', '&iteration=' + args.finish_iteration + '#'), flush=True)
    version = runtime_version()
    if not args.serve:
        register_review(review)
        # All worktrees serialize launch/restart and reuse one persisted port and token.
        with (store / 'server-launch.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            url = shared_server(store, root, args.base, version)
            request = urllib.request.Request(url.split('#')[0] + 'api/refresh?review=' + review.session_id, data=b'{}',
                headers={'X-Review-Token': url.split('#')[1], 'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, timeout=60):
                pass
        show_url(url)
        return
    previous = read_json(metadata, {})
    parsed = urlparse(previous.get('url', ''))
    port = parsed.port if parsed.hostname == '127.0.0.1' else 8732
    for attempt in range(50):
        try:
            server = ReviewServer(('127.0.0.1', port), Handler)
            break
        except OSError:
            if attempt == 49:
                raise ValueError(f'Review port {port} is occupied. Stop its owner and restart; saved links keep this port.')
            time.sleep(.1)
    server.registry = ReviewRegistry(store)
    threading.Thread(target=push_scheduler, args=(store,), daemon=True).start()
    server.tool = {'title': config['title'], 'launcher': launcher(config)}
    server.token = parsed.fragment or secrets.token_urlsafe(32)
    server.version = version
    server.legacy_version = previous.get('legacyVersion', previous.get('version', version))
    # The shared server must still launch merge workers after its source worktree is removed.
    AGENT_RUNTIME = store / 'runtime' / version
    AGENT_RUNTIME.mkdir(parents=True, exist_ok=True)
    for name in RUNTIME_SCRIPTS:
        (AGENT_RUNTIME / name).write_bytes((ASSETS / name).read_bytes())
    # Keep assets in memory so merging this tool's own worktree can remove it safely.
    server.assets = {name: (ASSETS / name).read_bytes() for name in WEB_ASSETS}
    url = f'http://127.0.0.1:{server.server_port}/#{server.token}'
    # The menu bar app runs the launcher from here to prepare for a restart and to start this server again after it.
    restart = {'cwd': str(restart_checkout(common, root)), 'launcher': restart_launcher(config, restart_checkout(common, root), root)}
    write_json(metadata, {'url': url, 'pid': os.getpid(), 'version': version, 'legacyVersion': server.legacy_version, 'restart': restart})
    print(url, flush=True)
    sys.stdout.close()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
