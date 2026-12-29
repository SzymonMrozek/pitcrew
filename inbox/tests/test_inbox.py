"""Tests use temporary stores and Git repositories, fake agents and fake HTTP; nothing reaches a real source or agent."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

TOOL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL))
import kickoff  # noqa: E402
import server  # noqa: E402
import sources  # noqa: E402
import triage  # noqa: E402
from store import Store, item_id, log, write_json  # noqa: E402


def stamp(hours_ago=0):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def issue(**overrides):
    value = {'id': '42', 'shortId': 'APP-1', 'permalink': 'https://sentry.example/issues/42/', 'title': 'Crash in Foo',
             'culprit': 'Foo.bar', 'level': 'fatal', 'substatus': 'new', 'count': '120', 'userCount': 30,
             'firstSeen': stamp(48), 'lastSeen': stamp(1), 'firstRelease': {'shortVersion': '1.2.0'}}
    value.update(overrides)
    return value


TRIAGE = {'summary': 'Fix the crash.', 'forThisRepo': True, 'worth': 0.9, 'reasons': ['Many users'],
          'evidence': [{'text': 'Force unwrap', 'ref': 'Sources/Foo.swift:10'}], 'duplicates': [], 'questions': [],
          'approach': 'Guard the optional.', 'steps': [{'text': 'Guard the optional', 'path': 'Sources/Foo.swift'}],
          'diagram': 'flowchart LR\n  View --> Foo:::changed', 'paths': ['Sources/Foo'], 'size': 'S'}


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout


def make_repo(root):
    repo = Path(root) / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q', '-b', 'main')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'Sources').mkdir()
    (repo / 'Sources' / 'Foo.swift').write_text('let foo = 1\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-q', '-m', 'init')
    return repo


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'store')

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_fingerprint_updates_one_item(self):
        source = sources.SentrySource({'org': 'o', 'project': 'p'})
        source.ingest(self.store, issue())
        source.ingest(self.store, issue(count='150'))
        items = self.store.items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['signal']['events'], 150)

    def test_a_reopened_store_never_repeats_a_revision_a_page_has_seen(self):
        for _ in range(3):
            self.store.edit_record('settings', lambda record: record.update(auto=True))
        time.sleep(0.01)
        self.assertGreater(Store(self.store.root).revision, self.store.revision)

    def test_unchanged_signal_writes_nothing(self):
        source = sources.SentrySource({'org': 'o', 'project': 'p'})
        same = issue()
        source.ingest(self.store, same)
        revision = self.store.revision
        source.ingest(self.store, dict(same))
        self.assertEqual(self.store.revision, revision)

    def test_only_the_owner_can_enter_the_store(self):
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)

    def test_rejects_ids_that_are_not_item_ids(self):
        with self.assertRaises(KeyError):
            self.store.path('../settings')


class SentryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'store')
        self.source = sources.SentrySource({'org': 'o', 'project': 'p'})

    def tearDown(self):
        self.tmp.cleanup()

    def close(self, events, hours_ago=2):
        self.source.ingest(self.store, issue(count=str(events)))
        identifier = item_id('sentry:42')
        decided = stamp(hours_ago)
        self.store.edit(identifier, lambda item: item.update(state='dismissed', decision={'kind': 'dismissed', 'at': decided, 'events': events}))
        return identifier

    def test_dismissed_issue_stays_closed_on_ordinary_growth(self):
        identifier = self.close(100)
        self.source.ingest(self.store, issue(count='130', substatus='ongoing'))
        self.assertEqual(self.store.get(identifier)['state'], 'dismissed')

    def test_dismissed_issue_reopens_when_events_double(self):
        identifier = self.close(100)
        self.source.ingest(self.store, issue(count='200', substatus='ongoing'))
        item = self.store.get(identifier)
        self.assertEqual(item['state'], 'new')
        self.assertIn('100 to 200', item['history'][-1]['detail'])

    def test_dismissed_issue_reopens_when_regressed_after_the_decision(self):
        identifier = self.close(100, hours_ago=5)
        self.source.ingest(self.store, issue(count='101', substatus='regressed', lastSeen=stamp(1)))
        self.assertEqual(self.store.get(identifier)['state'], 'new')

    def test_poll_skips_issues_below_the_minimum(self):
        source = sources.SentrySource({'org': 'o', 'project': 'p', 'min-events': 5},
                                      fetch=lambda url, token: [issue(id='1', count='3'), issue(id='2', count='9')], token=lambda: 't')
        source.poll(self.store)
        self.assertEqual([item['signal']['issue'] for item in self.store.items()], ['2'])

    def test_poll_reads_the_configured_project(self):
        urls = []
        source = sources.SentrySource({'org': 'acme', 'project': 'ios', 'query': 'is:unresolved', 'period': '14d', 'limit': 5},
                                      fetch=lambda url, token: urls.append((url, token)) or [], token=lambda: 'secret')
        source.poll(self.store)
        self.assertIn('/api/0/projects/acme/ios/issues/?query=is%3Aunresolved', urls[0][0])
        self.assertEqual(urls[0][1], 'secret')

    def test_event_text_puts_the_crashing_frame_first_and_prefers_app_frames(self):
        event = {'tags': [{'key': 'release', 'value': '1.2.0'}], 'entries': [{'type': 'exception', 'data': {'values': [{
            'type': 'NSInvalidArgumentException', 'value': 'bad', 'stacktrace': {'frames': [
                {'function': 'main', 'filename': 'main.swift', 'lineNo': 1, 'inApp': True},
                {'function': 'objc_msgSend', 'filename': 'libobjc', 'inApp': False},
                {'function': 'Foo.bar()', 'filename': 'Foo.swift', 'lineNo': 10, 'inApp': True}]}}]}}]}
        text = sources.format_event(event)
        self.assertIn('release=1.2.0', text)
        self.assertLess(text.index('Foo.bar()'), text.index('main ('))
        self.assertNotIn('objc_msgSend', text)

    def test_token_comes_from_sentry_cli_config(self):
        with tempfile.NamedTemporaryFile('w', suffix='rc') as config:
            config.write('[auth]\ntoken=from-file\n')
            config.flush()
            env = {key: value for key, value in os.environ.items() if key != 'SENTRY_AUTH_TOKEN'}
            env['SENTRY_CLI_CONFIG'] = config.name
            with unittest.mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(sources.sentry_token(), 'from-file')


class GitLabTests(unittest.TestCase):
    """The person is `me`; `backend` publishes contracts."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'store')
        self.issue = {'project_id': 9, 'iid': 58, 'title': 'Low balance card', 'state': 'opened', 'labels': ['BE Ready'], 'updated_at': '01',
                      'web_url': 'https://gitlab.com/a/b/-/work_items/58', 'author': {'username': 'me'},
                      'description': '![Card](/uploads/abc/card.png){width=370}\nmessage A {}'}
        self.notes, self.labels, self.paths = [], [self.label('add', 'BE Ready', '01')], []
        self.source = sources.GitLabSource({'project': 'a/b', 'labels': ['BE Ready'], 'skip-labels': ['Needs BE update'], 'limit': 50}, api=self.api)
        self.identifier = item_id('gitlab:https://gitlab.com:9:58')

    def tearDown(self):
        self.tmp.cleanup()

    def api(self, path):
        self.paths.append(path)
        return ({'username': 'me'} if path == 'user' else self.notes[::-1] if '/notes?' in path
                else self.labels if '/resource_label_events?' in path
                else [self.issue] if 'iids' in path or 'BE Ready' in self.issue['labels'] else [])

    @staticmethod
    def label(action, name, at, by='backend'):
        return {'action': action, 'label': {'name': name}, 'created_at': at, 'user': {'username': by}}

    def note(self, body, at, by='backend', system=False):
        self.notes.append({'body': body, 'created_at': at, 'author': {'username': by}, 'system': system})
        self.issue['updated_at'] = at

    def poll(self):
        self.source.poll(self.store)
        return self.store.get(self.identifier)

    def put(self, state, **extra):
        self.store.edit(self.identifier, lambda item: item.update(state=state, **extra))

    def test_a_published_work_item_becomes_an_item_with_its_contract_and_comments(self):
        self.note('Live on staging', '02')
        self.note('Thanks', '03', by='me')
        item = self.poll()
        self.assertEqual((item['state'], item['title'], item['signal']['iid']), ('new', 'Low balance card', 58))
        self.assertEqual(item['signal']['description'], '![Card](https://gitlab.com/-/project/9/uploads/abc/card.png)\nmessage A {}')
        self.assertEqual([(c['by'], c['mine']) for c in item['signal']['comments']], [('backend', False), ('me', True)])
        self.assertEqual(item['signal']['news'], {'at': '02', 'text': 'backend commented'})
        self.assertIn('projects/a%2Fb/issues?labels=BE+Ready', self.paths[0])
        text = triage.source_text(item)
        for part in ('a/b#58', 'message A {}', 'Live on staging', 'me (the person running the inbox), 03'):
            self.assertIn(part, text)

    def test_an_unchanged_work_item_costs_one_request_and_writes_nothing(self):
        self.poll()
        self.paths.clear()
        revision = self.store.revision
        self.poll()
        self.assertEqual((len(self.paths), self.store.revision), (1, revision))

    def test_news_from_someone_else_sends_a_closed_or_waiting_item_back_to_research(self):
        self.poll()
        for at, state in enumerate(('done', 'dismissed', 'ready', 'covered', 'needs-you', 'elsewhere', 'triaging'), 2):
            self.put(state, decision={'kind': state})
            self.note('Contract update', f'0{at}')
            item = self.poll()
            self.assertEqual(item['state'], 'new', state)
            self.assertNotIn('decision', item)
            self.assertEqual(item['history'][-1]['detail'], 'backend commented')

    def test_the_persons_own_changes_are_not_news(self):
        self.poll()
        self.put('dismissed')
        self.note('Looks good', '02', by='me')
        self.note('changed the description', '03', by='me', system=True)
        self.note('mentioned in issue #59', '04', system=True)
        self.assertEqual(self.poll()['state'], 'dismissed')

    def test_news_never_interrupts_work_under_way(self):
        self.poll()
        for at, state in enumerate(('planning', 'plan-ready', 'implementing', 'in-review', 'split', 'snoozed'), 2):
            self.put(state)
            self.note('changed the description', f'0{at}', system=True)
            item = self.poll()
            self.assertEqual((item['state'], item['history'][-1]['event']), (state, 'news from GitLab'))

    def test_an_item_waiting_on_the_backend_is_left_alone_until_the_label_goes(self):
        self.issue['labels'].append('Needs BE update')
        self.assertIsNone(self.poll())
        self.issue['labels'].remove('Needs BE update')
        self.labels.append(self.label('remove', 'Needs BE update', '02'))
        self.assertEqual(self.poll()['signal']['news']['text'], 'backend removed Needs BE update')

    def test_a_withdrawn_work_item_cannot_start_until_it_is_published_again(self):
        for withdraw, publish in ((lambda labels: labels.append('Needs BE update'), lambda labels: labels.remove('Needs BE update')),
                                  (lambda labels: labels.remove('BE Ready'), lambda labels: labels.append('BE Ready'))):
            self.poll()
            self.put('ready')
            withdraw(self.issue['labels'])
            self.issue['updated_at'] += '1'
            item = self.poll()
            self.assertEqual((item['state'], item['decision']['previous']), ('snoozed', 'ready'))
            self.assertGreater(item['decision']['until'], time.time() + 86400 * 365)
            publish(self.issue['labels'])
            self.issue['updated_at'] += '1'
            item = self.poll()
            self.assertEqual(item['state'], 'new')
            self.assertNotIn('decision', item)

    def test_withdrawing_a_work_item_leaves_a_session_working_on_it(self):
        self.poll()
        self.put('plan-ready', kickoff={'branch': 'x'})
        self.issue.update(labels=['BE Ready', 'Needs BE update'], updated_at='02')
        self.assertEqual(self.poll()['state'], 'plan-ready')

    def test_a_work_item_closed_in_gitlab_is_done_unless_a_session_works_on_it(self):
        self.poll()
        self.put('ready')
        self.issue.update(state='closed', updated_at='02')
        self.assertEqual(self.poll()['state'], 'done')
        self.issue.update(state='opened', updated_at='03')
        self.assertEqual(self.poll()['state'], 'new')
        self.put('in-review', kickoff={'branch': 'x'})
        self.issue.update(state='closed', updated_at='04')
        self.assertEqual(self.poll()['state'], 'in-review')

    def test_a_work_item_closed_before_the_inbox_saw_it_is_ignored(self):
        self.issue['state'] = 'closed'
        self.assertIsNone(self.poll())

    def test_glab_makes_the_request_and_its_error_is_reported(self):
        script = Path(self.tmp.name) / 'glab'
        script.write_text('#!/bin/sh\n[ "$4" = user ] && echo "{\\"host\\": \\"$3\\"}" || { echo "401 Unauthorized" >&2; exit 1; }\n')
        script.chmod(0o755)
        source = sources.GitLabSource({'url': 'https://git.example', 'project': 'a/b', 'labels': ['x'], 'cli': str(script)})
        self.assertEqual(source.api('user'), {'host': 'git.example'})
        with self.assertRaisesRegex(ValueError, '401 Unauthorized'):
            source.poll(self.store)


class SuperwhisperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'store')
        self.recordings = self.root / 'recordings'
        self.recordings.mkdir()
        self.now = time.time()

    def tearDown(self):
        self.tmp.cleanup()

    def recording(self, name, kind='meeting', age=3600):
        folder = self.recordings / name
        folder.mkdir()
        meta = {'kind': kind, 'datetime': '2026-12-15T10:00:00', 'duration': 600000,
                'speakers': [{'number': 0, 'name': 'Ann', 'channel': 'sys'}, {'number': 1, 'name': 'Sam', 'channel': 'mic'}],
                'segments': [{'speaker': 0, 'text': 'Can you'}, {'speaker': 0, 'text': 'fix login?'}, {'speaker': 1, 'text': 'Yes,'},
                             {'text': 'tomorrow.'}], 'llmResult': 'Login fix agreed.'}
        (folder / 'meta.json').write_text(json.dumps(meta))
        os.utime(folder / 'meta.json', (self.now - age, self.now - age))

    def source(self):
        return sources.SuperwhisperSource({'recordings': str(self.recordings), 'since-days': 7}, clock=lambda: self.now)

    def test_finds_finished_meetings_only(self):
        self.recording('1', kind='meeting')
        self.recording('2', kind='dictation')
        self.recording('3', kind='meeting', age=10)
        self.recording('4', kind='meeting', age=86400 * 30)
        self.assertEqual(self.source().poll(self.store), 1)
        self.assertEqual(list(self.store.record('meetings')['meetings']), ['1'])

    def test_a_meeting_is_found_once(self):
        self.recording('1')
        self.source().poll(self.store)
        self.assertEqual(self.source().poll(self.store), 0)

    def test_transcript_joins_turns_and_marks_the_mic_speaker(self):
        self.recording('1')
        text = self.source().meeting_text('1')
        self.assertIn('Ann: Can you fix login?', text)
        self.assertIn('Sam (me): Yes, tomorrow.', text)
        self.assertIn('Login fix agreed.', text)


class TriageTests(unittest.TestCase):
    def test_claude_result_comes_from_structured_output(self):
        stdout = json.dumps({'type': 'result', 'structured_output': TRIAGE})
        result = triage.parse_structured('claude', stdout, '/nonexistent')
        self.assertEqual(result['worth'], 0.9)

    def test_research_has_the_access_of_a_session_with_bypassed_permissions(self):
        command = triage.research_command('claude', 'claude', triage.TRIAGE_SCHEMA, 's', 'o')
        self.assertIn('--dangerously-skip-permissions', command)
        self.assertIn('--no-session-persistence', command)
        self.assertFalse(set(command) & set(('--tools', '--allowedTools', '--disallowedTools', '--restricted', '--strict-mcp-config', '--permission-mode', '--sandbox')))

    def test_meeting_extraction_gets_no_tools(self):
        command = triage.research_command('claude', 'claude', triage.EXTRACT_SCHEMA, 's', 'o', tools=False)
        self.assertNotIn('--dangerously-skip-permissions', command)
        self.assertEqual(command[command.index('--tools') + 1], '')
        self.assertIn('--strict-mcp-config', command)
        codex = triage.research_command('codex', 'codex', triage.EXTRACT_SCHEMA, 's', 'o', tools=False)
        self.assertEqual(codex[codex.index('--sandbox') + 1], 'read-only')

    def test_codex_research_bypasses_approvals_and_the_sandbox(self):
        command = triage.research_command('codex', 'codex', triage.TRIAGE_SCHEMA, 's', 'o')
        self.assertIn('--dangerously-bypass-approvals-and-sandbox', command)
        self.assertFalse(set(command) & set(('--tools', '--allowedTools', '--disallowedTools', '--restricted', '--strict-mcp-config', '--permission-mode', '--sandbox')))

    def test_validation_clamps_and_trims(self):
        result = triage.validate_triage({**TRIAGE, 'worth': 3, 'size': 'XL', 'questions': ['  ', 'Which screen?']})
        self.assertEqual(result['worth'], 1.0)
        self.assertEqual(result['size'], 'M')
        self.assertEqual(result['questions'], ['Which screen?'])

    def test_diagrams_without_links_or_own_styling_survive(self):
        self.assertEqual(triage.clean_diagram('```mermaid\nflowchart LR\n  A:::new --> B\n```'), 'flowchart LR\n  A:::new --> B')
        for bad in ('flowchart LR\n  A --> B\n  click A "https://x"', 'flowchart LR\n  A --> B\n  style A fill:red',
                    '%%{init: {"securityLevel": "loose"}}%%\nflowchart LR\n  A --> B', 'pie\n  "a": 1', 'x' * 10):
            self.assertEqual(triage.clean_diagram(bad), '')
        result = triage.validate_triage({key: value for key, value in TRIAGE.items() if key not in ('steps', 'diagram')})
        self.assertEqual((result['steps'], result['diagram']), ([], ''))

    def test_research_prompt_carries_the_persons_comments(self):
        comments = [{'section': 'research', 'quote': 'Guard the optional', 'text': 'Crash is in the view model, not the view'}]
        prompt = triage.triage_prompt({**sources_item(), 'answers': []}, '', {}, 'repo', comments)
        self.assertIn('On your research at "Guard the optional": Crash is in the view model', prompt)

    def test_research_leaves_the_work_as_one_subtask_unless_parts_are_unrelated_or_too_big(self):
        prompt = triage.triage_prompt({'source': 'manual', 'title': 'KMS upgrade', 'signal': {}}, '', {}, 'app')
        self.assertIn('Prefer exactly one subtask that covers everything left', prompt)
        self.assertIn('unrelated', prompt)
        self.assertIn('too big to', prompt)

    def test_subtasks_are_validated_and_too_many_fail_the_research_instead_of_being_dropped(self):
        part = lambda n: {'title': f'Part {n}', 'goal': 'Do it', 'paths': ['A', ' '], 'size': 'XL', 'separate': ''}
        result = triage.validate_triage({**TRIAGE, 'subtasks': [part(n) for n in range(triage.SUBTASK_LIMIT - 1)] + ['junk']})
        self.assertEqual(len(result['subtasks']), triage.SUBTASK_LIMIT - 1)
        self.assertEqual(result['subtasks'][0], {'title': 'Part 0', 'goal': 'Do it', 'paths': ['A'], 'size': 'M', 'separate': ''})
        with self.assertRaisesRegex(ValueError, 'at most'):
            triage.validate_triage({**TRIAGE, 'subtasks': [part(n) for n in range(triage.SUBTASK_LIMIT + 1)]})
        self.assertEqual(triage.TRIAGE_SCHEMA['properties']['subtasks']['maxItems'], triage.SUBTASK_LIMIT)
        self.assertNotIn('subtasks', triage.validate_triage(TRIAGE))

    def test_research_checks_facts_itself_and_changes_nothing(self):
        prompt = triage.triage_prompt({**sources_item(), 'answers': []}, '', {}, 'repo')
        self.assertIn("package registry's latest release", prompt)
        self.assertIn("don't change any file, branch, worktree or outside service", prompt)

    def test_validation_rejects_missing_fields(self):
        with self.assertRaises(ValueError):
            triage.validate_triage({'summary': 'x'})

    def test_sentry_score_blends_agent_and_signal(self):
        item = {'source': 'sentry', 'signal': sources.SentrySource.signal(issue()),
                'triage': {**TRIAGE, 'status': 'finished'}}
        result = triage.score(item)
        self.assertEqual(result['formula'], '0.6 × agent + 0.4 × signal')
        self.assertAlmostEqual(result['value'], round(0.6 * 0.9 + 0.4 * result['signal'], 3))
        self.assertEqual(set(result['parts']), {'volume', 'reach', 'severity', 'fresh', 'recency'})

    def test_work_for_another_repository_scores_zero(self):
        item = {'source': 'superwhisper', 'triage': {**TRIAGE, 'forThisRepo': False, 'status': 'finished'}}
        self.assertEqual(triage.score(item)['value'], 0.0)

    def test_run_structured_reports_the_agent_error(self):
        runner = lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout='', stderr='boom\nError: quota\n')
        with tempfile.TemporaryDirectory() as workdir, self.assertRaisesRegex(ValueError, 'quota'):
            triage.run_structured({'agent': 'claude', 'cli': '/bin/echo'}, 'p', triage.TRIAGE_SCHEMA, workdir, workdir, runner=runner)

    def test_tracked_research_is_stopped_with_its_group(self):
        started = threading.Event()
        result = {}

        def run():
            try:
                triage.run_tracked(['sh', '-c', 'sleep 30 & wait'], cwd='.', input='', env=dict(os.environ), timeout=60)
            except Exception as error:  # noqa: BLE001
                result['error'] = error
            started.set()
        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.time() + 5
        while not triage.RUNNING and time.time() < deadline:
            time.sleep(0.05)
        triage.stop_research()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(triage.RUNNING, set())

    def test_research_drops_inherited_agent_markers(self):
        with unittest.mock.patch.dict(os.environ, {'CLAUDECODE': '1', 'CODEX_THREAD_ID': 'x'}):
            env = triage.clean_env()
        self.assertNotIn('CLAUDECODE', env)
        self.assertNotIn('CODEX_THREAD_ID', env)
        self.assertEqual(env['INBOX_HANDOFF'], '1')


KICKOFF_CONFIG = {**server.DEFAULTS['kickoff'], 'auto': True, 'threshold': 0.8, 'cli': '/bin/echo'}
HOST = {'idleCores': 8.0, 'pressure': 'normal', 'thermal': 'nominal', 'swapping': False, 'queue': []}


def sources_item():
    return {'id': 'a' * 12, 'source': 'manual', 'title': 'Fix it', 'signal': {'detail': 'details'}}


def ready_item(**overrides):
    item = {'id': 'a' * 12, 'state': 'ready', 'source': 'manual', 'title': 'Fix it', 'triage': {**TRIAGE, 'status': 'finished'},
            'score': {'value': 0.9}}
    item.update(overrides)
    return item


class GateTests(unittest.TestCase):
    def failing(self, item, items=None, settings=None, host=HOST, work=()):
        checks = kickoff.gate(item, items or [item], settings or {'auto': True}, KICKOFF_CONFIG, host, list(work))
        return [check['check'] for check in checks if not check['ok']]

    def test_a_clear_item_passes(self):
        self.assertEqual(self.failing(ready_item()), [])

    def test_auto_off_blocks(self):
        self.assertEqual(self.failing(ready_item(), settings={'auto': False}), ['Automatic start is on'])

    def test_questions_block(self):
        item = ready_item(state='needs-you', triage={**TRIAGE, 'status': 'finished', 'questions': ['Which?']})
        self.assertIn('Triaged with no open questions', self.failing(item))

    def test_low_score_blocks(self):
        self.assertEqual(self.failing(ready_item(score={'value': 0.5})), ['Score at least 80%'])

    def test_duplicate_blocks(self):
        item = ready_item(triage={**TRIAGE, 'status': 'finished', 'duplicates': [{'ref': 'abc123', 'note': 'fixed'}]})
        self.assertEqual(self.failing(item), ['No duplicate found'])

    def test_work_already_done_in_part_does_not_block_what_is_left(self):
        subtask = {'title': 'Add backup codes', 'goal': 'New codes', 'paths': [], 'size': 'M', 'separate': ''}
        partly = ready_item(triage={**TRIAGE, 'status': 'finished', 'subtasks': [subtask],
                                    'duplicates': [{'ref': 'abc123', 'note': 'ML-KEM already shipped'}]})
        self.assertEqual(self.failing(partly), [])
        nothing = ready_item(triage={**TRIAGE, 'status': 'finished', 'subtasks': []})
        self.assertEqual(self.failing(nothing), ['Work left to do'])

    def test_busy_host_blocks(self):
        self.assertEqual(self.failing(ready_item(), host={**HOST, 'idleCores': 0.5}), ['Host has room'])
        self.assertEqual(self.failing(ready_item(), host=None), ['Host has room'])
        self.assertEqual(self.failing(ready_item(), host={**HOST, 'thermal': 'serious'}), ['Host has room'])

    def test_running_and_daily_limits_block(self):
        running = [ready_item(id=str(n) * 12, state='planning') for n in range(2)]
        self.assertIn('Inbox tasks running', self.failing(ready_item(), items=[ready_item(), *running]))
        today = [ready_item(id=str(n) * 12, state='done', kickoff={'auto': True, 'startedAt': stamp()}) for n in range(4)]
        self.assertIn('Automatic starts today', self.failing(ready_item(), items=[ready_item(), *today]))

    def test_overlapping_worktree_blocks(self):
        work = [{'branch': 'feature', 'path': '/w', 'paths': ['Sources/Foo/Bar.swift']}]
        self.assertEqual(self.failing(ready_item(), work=work), ['No open work touches the same files'])
        self.assertEqual(self.failing(ready_item(), work=[{'branch': 'x', 'path': '/w', 'paths': ['Sources/Foobar.swift']}]), [])

    def test_too_many_worktrees_block(self):
        work = [{'branch': f'b{n}', 'path': f'/w{n}', 'paths': []} for n in range(8)]
        self.assertEqual(self.failing(ready_item(), work=work), ['Open worktrees'])

    def test_starts_still_creating_their_worktree_count_as_open(self):
        work = [{'branch': f'b{n}', 'path': f'/w{n}', 'paths': []} for n in range(7)]
        creating = ready_item(id='b' * 12, state='planning', kickoff={'branch': 'inbox/x'})
        self.assertEqual(self.failing(ready_item(), items=[ready_item(), creating], work=work), ['Open worktrees'])

    def test_a_running_start_whose_worktree_is_listed_counts_once(self):
        work = [{'branch': f'b{n}', 'path': f'/w{n}', 'paths': []} for n in range(7)]
        planning = ready_item(id='b' * 12, state='planning', kickoff={'branch': 'b6'})
        self.assertEqual(self.failing(ready_item(), items=[ready_item(), planning], work=work), [])

    def test_an_unreadable_worktree_list_blocks(self):
        checks = kickoff.gate(ready_item(), [ready_item()], {'auto': True}, KICKOFF_CONFIG, HOST, None)
        self.assertEqual([check['check'] for check in checks if not check['ok']],
                         ['Open worktrees', 'No open work touches the same files'])


class KickoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.store = Store(Path(self.tmp.name) / 'store')
        self.kickoff = kickoff.Kickoff(self.store, self.repo, dict(KICKOFF_CONFIG))
        cli_config = Path(self.tmp.name) / 'claude-config'
        cli_config.mkdir()
        environment = unittest.mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(cli_config)})
        environment.start()
        self.addCleanup(environment.stop)
        self.fast_gate()
        item = ready_item()
        item.update(createdAt=stamp(), history=[], fingerprint='manual:x')
        self.store.save(item)
        self.id = item['id']

    def tearDown(self):
        self.tmp.cleanup()

    def fast_gate(self, list_wait=.3):
        """The gate runs as its own process, so its timing is set by a wrapper script rather than a patch."""
        script = Path(self.tmp.name) / f'fast-gate-{list_wait}.py'
        script.write_text(f'import sys\nsys.path.insert(0, {str(Path(kickoff.connector_gate.__file__).parent)!r})\nimport connector_gate\n'
                          f'connector_gate.LIST_WAIT, connector_gate.POLL, connector_gate.RELAUNCH_PAUSES = {list_wait}, .05, (0, 0)\n'
                          'raise SystemExit(connector_gate.main())\n')
        patcher = unittest.mock.patch.object(kickoff, 'CONNECTOR_GATE', script)
        patcher.start()
        self.addCleanup(patcher.stop)

    def connector_cli(self, lists):
        """A fake claude whose nth launch reports the nth connector list and records its PID and the prompt it got."""
        state = Path(self.tmp.name) / 'cli-state'
        state.mkdir()
        cli = Path(self.tmp.name) / 'claude'
        cli.write_text('#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n'
                       f'state, lists = Path({str(state)!r}), {lists!r}\n'
                       'launch = len(list(state.glob("launch-*")))\n(state / f"launch-{launch}").write_text(str(os.getpid()))\n'
                       'servers = lists[min(launch, len(lists) - 1)]\n'
                       'for line in sys.stdin:\n'
                       '    event = json.loads(line)\n'
                       '    if event["type"] == "control_request":\n'
                       '        print(json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": event["request_id"],'
                       ' "response": {"mcpServers": servers}}}), flush=True)\n'
                       '    elif event["type"] == "user":\n'
                       '        (state / "prompt").write_text(event["message"]["content"])\n'
                       '        print(json.dumps({"type": "result", "result": "Planned"}), flush=True)\n')
        cli.chmod(0o755)
        self.kickoff.config['cli'] = str(cli)
        return state

    def wait_for(self, path, timeout=20):
        deadline = time.monotonic() + timeout
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        return path.exists()

    def test_claim_starts_an_item_once(self):
        self.kickoff.claim(self.id)
        with self.assertRaisesRegex(ValueError, 'planning'):
            self.kickoff.claim(self.id)

    def test_planning_and_implementing_share_one_session_with_bypassed_permissions(self):
        plan = kickoff.session_command('claude', 'sid', resume=False)
        self.assertEqual(plan[plan.index('--session-id') + 1], 'sid')
        work = kickoff.session_command('claude', 'sid', resume=True)
        self.assertEqual(work[work.index('--resume') + 1], 'sid')
        for command in (plan, work):
            self.assertIn('--dangerously-skip-permissions', command)
            self.assertFalse(set(command) & set(('--tools', '--allowedTools', '--disallowedTools', '--restricted', '--strict-mcp-config', '--permission-mode', '--sandbox')))

    def plan_ready(self):
        self.store.edit(self.id, lambda item: item.update(state='plan-ready', kickoff={
            'branch': 'b', 'worktree': str(self.repo), 'session': 'sid', 'replies': [], 'plan': '## Steps\n1. Guard it'}))
        prompts = []
        self.kickoff.launch = lambda item_id, worktree, prompt, *args, **kwargs: prompts.append(prompt) or (999999, '/nonexistent')
        return prompts

    def test_plan_comments_go_with_the_reply_and_an_empty_reply_needs_one(self):
        prompts = self.plan_ready()
        with self.assertRaisesRegex(ValueError, 'reply or comment'):
            self.kickoff.reply(self.id, '')
        self.store.edit(self.id, lambda item: item.update(comments=[
            {'id': 'c1', 'section': 'plan', 'quote': 'Guard it', 'text': 'Use a typed error instead', 'at': stamp()},
            {'id': 'c2', 'section': 'research', 'quote': '', 'text': 'For research only', 'at': stamp()}]))
        self.kickoff.reply(self.id, '')
        self.assertIn('On your plan at "Guard it": Use a typed error instead', prompts[0])
        self.assertNotIn('For research only', prompts[0])
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'planning')
        self.assertEqual([c.get('sentTo') for c in item['comments']], ['planning agent', None])

    def test_plan_comments_go_with_the_approval(self):
        prompts = self.plan_ready()
        self.store.edit(self.id, lambda item: item.update(comments=[{'id': 'c1', 'section': 'plan', 'quote': '', 'text': 'Add a snapshot test', 'at': stamp()}]))
        self.kickoff.approve(self.id)
        self.assertIn('Add a snapshot test', prompts[0])
        self.assertEqual(self.store.get(self.id)['state'], 'implementing')

    def test_plan_comments_come_back_when_the_run_ends_without_a_result(self):
        self.plan_ready()
        self.store.edit(self.id, lambda item: item.update(comments=[{'id': 'c1', 'section': 'plan', 'quote': '', 'text': 'Add a snapshot test', 'at': stamp()}]))
        self.kickoff.approve(self.id)
        self.assertEqual(self.store.get(self.id)['comments'][0]['run'], '/nonexistent')
        self.kickoff.finish(self.store.get(self.id))
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'failed')
        self.assertNotIn('sentAt', item['comments'][0])

    def test_the_first_plan_takes_the_comments_on_the_task_and_research(self):
        self.store.edit(self.id, lambda item: item.update(comments=[{'id': 'c1', 'section': 'research', 'quote': '', 'text': 'Skip the iPad layout', 'at': stamp()}]))
        prompts = []
        self.kickoff.launch = lambda item_id, worktree, prompt, *args, **kwargs: prompts.append(prompt) or (999999, '/nonexistent')
        self.kickoff.claim(self.id)
        self.kickoff.prepare(self.id)
        self.assertIn('Skip the iPad layout', prompts[0])
        self.assertEqual(self.store.get(self.id)['comments'][0]['sentTo'], 'planning agent')

    def test_a_branch_belongs_to_one_item(self):
        other = ready_item(id='b' * 12, createdAt=stamp(), history=[], fingerprint='manual:y',
                           kickoff={'branch': self.kickoff.branch_for(self.store.get(self.id))})
        self.store.save(other)
        with self.assertRaisesRegex(ValueError, 'belongs to another item'):
            self.kickoff.claim(self.id)
        self.assertNotEqual(self.kickoff.branch_for(self.store.get(self.id)), self.kickoff.branch_for(ready_item(id='c' * 12)))

    def test_each_run_reads_only_its_own_log(self):
        script = Path(self.tmp.name) / 'fake-claude'
        script.write_text('#!/bin/sh\nif [ -f "$0.quiet" ]; then exit 1; fi\nprintf \'{"type":"result","result":"first plan"}\\n\'\n')
        script.chmod(0o755)
        self.kickoff.config = {**self.kickoff.config, 'cli': str(script)}
        first = self.kickoff.launch(self.id, str(self.repo), 'plan', 'sid', resume=False, implement=False, phase='plan')[1]
        self.kickoff.processes[self.id].wait(10)
        Path(f'{script}.quiet').touch()
        second = self.kickoff.launch(self.id, str(self.repo), 'revise', 'sid', resume=True, implement=False, phase='plan')[1]
        self.kickoff.processes[self.id].wait(10)
        self.assertNotEqual(first, second)
        self.assertEqual(kickoff.final_result(first)['result'], 'first plan')
        self.assertIsNone(kickoff.final_result(second))

    def test_a_start_whose_attachments_folder_cannot_be_made_fails_with_the_cause(self):
        self.kickoff.claim(self.id)
        with unittest.mock.patch.object(kickoff.session_view, 'attachments_folder',
                                        return_value=unittest.mock.Mock(mkdir=unittest.mock.Mock(side_effect=PermissionError('read-only store')))):
            self.kickoff.prepare(self.id)
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'failed')
        self.assertIn('read-only store', item['kickoff']['error'])

    def test_an_unexpected_error_fails_the_start_instead_of_leaving_it_planning(self):
        self.kickoff.claim(self.id)
        with unittest.mock.patch.object(kickoff, 'main_checkout', lambda repo: {}['missing']):
            self.kickoff.prepare(self.id)
        self.assertEqual(self.store.get(self.id)['state'], 'failed')

    def test_a_start_opens_the_session_in_the_main_checkout_where_the_agent_makes_its_worktree(self):
        linked = Path(self.tmp.name) / 'server-checkout'
        git(self.repo, 'worktree', 'add', '-q', '-b', 'server', str(linked))
        self.kickoff = kickoff.Kickoff(self.store, linked, dict(KICKOFF_CONFIG))
        self.kickoff.claim(self.id)
        branch = self.store.get(self.id)['kickoff']['branch']
        launched = []

        def launch(item_id, cwd, prompt, session, resume, implement, phase):
            launched.append((cwd, prompt, resume))
            git(self.repo, 'worktree', 'add', '-q', '-b', branch, str(Path(self.tmp.name) / 'agent-made'))
            log_path = self.store.logs / f'{item_id}-{phase}.log'
            log_path.write_text(json.dumps({'type': 'result', 'result': '## Goal\nFix it', 'is_error': False}) + '\n')
            return 999999, str(log_path)

        self.kickoff.launch = launch
        self.kickoff.prepare(self.id)
        cwd, prompt, resume = launched[0]
        self.assertEqual(Path(cwd).resolve(), self.repo.resolve())
        self.assertIn(f"Set up a worktree for it the way the repository's\ninstructions say, on branch {branch}", prompt)
        self.assertFalse(resume)
        self.kickoff.reconcile(self.store.items())
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'plan-ready')
        self.assertEqual(Path(item['kickoff']['worktree']).resolve(), (Path(self.tmp.name) / 'agent-made').resolve())
        self.assertEqual(Path(item['kickoff']['cwd']).resolve(), self.repo.resolve())
        self.kickoff.launch = lambda item_id, cwd, prompt, *args, **kwargs: launched.append((cwd, prompt, True)) or (999999, '/nonexistent')
        self.kickoff.approve(self.id)
        self.assertEqual(Path(launched[1][0]).resolve(), self.repo.resolve())
        self.assertIn(f'in your worktree on {branch}', launched[1][1])

    def test_a_worktree_on_the_branch_that_the_item_never_started_is_not_adopted(self):
        branch = self.kickoff.branch_for(self.store.get(self.id))
        git(self.repo, 'worktree', 'add', '-q', '-b', branch, str(Path(self.tmp.name) / 'someone-else'))
        with self.assertRaisesRegex(ValueError, 'did not start'):
            self.kickoff.claim(self.id)
        self.store.edit(self.id, lambda item: item.update(state='failed', kickoff={'branch': branch}))
        self.kickoff.claim(self.id)
        self.assertEqual(self.store.get(self.id)['state'], 'planning')

    def test_a_plan_that_left_no_worktree_on_its_branch_cannot_be_approved(self):
        log_path = self.store.logs / 'plan.log'
        log_path.write_text(json.dumps({'type': 'result', 'result': 'Setup failed; plan follows', 'is_error': False}) + '\n')
        self.store.edit(self.id, lambda item: item.update(state='planning', kickoff={'branch': 'nowhere', 'pid': 999999, 'log': str(log_path)}))
        self.kickoff.reconcile(self.store.items())
        item = self.store.get(self.id)
        self.assertEqual((item['state'], item['kickoff']['plan']), ('failed', 'Setup failed; plan follows'))
        with self.assertRaisesRegex(ValueError, 'no plan waiting'):
            self.kickoff.approve(self.id)

    def test_a_finished_run_does_not_overwrite_a_stop_made_while_it_was_read(self):
        log_path = self.store.logs / 'plan.log'
        log_path.write_text(json.dumps({'type': 'result', 'result': 'Plan', 'is_error': False}) + '\n')
        self.store.edit(self.id, lambda item: item.update(state='planning', kickoff={'branch': 'b', 'pid': 999999, 'log': str(log_path)}))
        lookup = self.kickoff.worktree_of

        def stop_during_lookup(branch):
            self.kickoff.stop(self.id)
            return lookup(branch)
        self.kickoff.worktree_of = stop_during_lookup
        self.kickoff.finish(self.store.get(self.id))
        item = self.store.get(self.id)
        self.assertEqual((item['state'], item['kickoff']['error']), ('failed', 'Stopped by the person'))
        self.assertNotIn('plan', item['kickoff'])

    def test_a_stop_before_the_launch_prevents_it(self):
        self.kickoff.claim(self.id)
        main = kickoff.main_checkout

        def stop_then_find(repo):
            self.kickoff.stop(self.id)
            return main(repo)
        launched = []
        self.kickoff.launch = lambda *args, **kwargs: launched.append(args) or (999999, '/nonexistent')
        with unittest.mock.patch.object(kickoff, 'main_checkout', stop_then_find):
            self.kickoff.prepare(self.id)
        item = self.store.get(self.id)
        self.assertEqual(launched, [])
        self.assertEqual((item['state'], item['kickoff']['error']), ('failed', 'Stopped by the person'))

    def test_an_implementation_that_left_no_worktree_on_its_branch_fails_instead_of_waiting_in_review(self):
        log_path = self.store.logs / 'done.log'
        log_path.write_text(json.dumps({'type': 'result', 'result': 'Changed it', 'is_error': False}) + '\n')
        self.store.edit(self.id, lambda item: item.update(state='implementing', kickoff={'branch': 'nowhere', 'pid': 999999, 'log': str(log_path)}))
        self.kickoff.reconcile(self.store.items())
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'failed')
        self.assertIn('no worktree is on nowhere', item['kickoff']['error'])
        self.assertEqual(item['kickoff']['summary'], 'Changed it')

    def test_a_start_whose_agent_never_launched_fails(self):
        self.store.edit(self.id, lambda item: item.update(state='planning', kickoff={'startedAt': stamp(hours_ago=2)}))
        self.kickoff.reconcile(self.store.items())
        self.assertEqual(self.store.get(self.id)['state'], 'failed')

    def test_the_agent_gets_its_prompt_as_its_first_stream_json_message(self):
        script = Path(self.tmp.name) / 'fake-claude'
        script.write_text('#!/usr/bin/env python3\nimport json, sys\n'
                          'assert sys.argv[-2:] == ["--input-format", "stream-json"]\n'
                          'for line in sys.stdin:\n'
                          '    event = json.loads(line)\n'
                          '    if event["type"] == "control_request":\n'
                          '        print(json.dumps({"type": "control_response", "response": {"subtype": "success",'
                          ' "request_id": event["request_id"], "response": {"mcpServers": []}}}), flush=True)\n'
                          '    else:\n'
                          '        print(json.dumps({"type": "result", "result": event["message"]["content"]}), flush=True)\n')
        script.chmod(0o755)
        self.kickoff.config = {**self.kickoff.config, 'cli': str(script)}
        pid, log_path = self.kickoff.launch(self.id, str(self.repo), 'plan this', 'sid', resume=False, implement=False, phase='plan')
        self.kickoff.processes[self.id].wait(10)
        self.assertEqual(kickoff.final_result(log_path)['result'], 'plan this')

    def test_a_finished_run_of_a_server_that_restarted_in_place_is_not_taken_for_running(self):
        with subprocess.Popen(['sleep', '30']) as process:
            item = {'id': self.id, 'kickoff': {'pid': process.pid}}
            self.assertTrue(self.kickoff.running(item))
            process.kill()
            deadline = time.time() + 5
            while self.kickoff.running(item) and time.time() < deadline:
                time.sleep(0.02)
            self.assertFalse(self.kickoff.running(item))

    def test_an_inherited_run_is_waited_for_after_its_item_was_stopped(self):
        with subprocess.Popen(['sleep', '30'], start_new_session=True) as process:
            self.store.edit(self.id, lambda item: item.update(state='planning', kickoff={'pid': process.pid, 'branch': 'b'}))
            self.kickoff.inherit(self.store.items())
            self.kickoff.stop(self.id)
            deadline = time.time() + 5
            while self.kickoff.inherited and time.time() < deadline:
                self.kickoff.reconcile(self.store.items())
                time.sleep(0.02)
            self.assertEqual(self.kickoff.inherited, set())
            with self.assertRaises(ChildProcessError):
                os.waitpid(process.pid, os.WNOHANG)

    def test_a_run_without_a_result_fails(self):
        self.store.edit(self.id, lambda item: item.update(state='planning', kickoff={'pid': 999999, 'log': '/nonexistent'}))
        self.kickoff.reconcile(self.store.items())
        self.assertEqual(self.store.get(self.id)['state'], 'failed')

    def test_review_is_done_once_the_worktree_is_gone(self):
        self.store.edit(self.id, lambda item: item.update(state='in-review', kickoff={'branch': 'gone', 'worktree': '/nonexistent'}))
        self.kickoff.reconcile(self.store.items())
        self.assertEqual(self.store.get(self.id)['state'], 'done')

    def review_left(self, commit):
        git(self.repo, 'branch', 'left')
        if commit:
            git(self.repo, 'worktree', 'add', '-q', str(Path(self.tmp.name) / 'left'), 'left')
            (Path(self.tmp.name) / 'left' / 'New.swift').write_text('x')
            git(Path(self.tmp.name) / 'left', 'add', '.')
            git(Path(self.tmp.name) / 'left', 'commit', '-qm', 'work')
            git(self.repo, 'worktree', 'remove', str(Path(self.tmp.name) / 'left'))
        self.store.edit(self.id, lambda item: item.update(state='in-review', kickoff={'branch': 'left', 'worktree': '/nonexistent'}))
        self.kickoff.reconcile(self.store.items())
        return self.store.get(self.id)

    def test_a_removed_worktree_with_an_unmerged_branch_goes_back_to_the_person(self):
        item = self.review_left(commit=True)
        self.assertEqual(item['state'], 'failed')
        self.assertIn('not merged', item['kickoff']['error'])

    def test_a_removed_worktree_with_a_merged_branch_is_done(self):
        self.assertEqual(self.review_left(commit=False)['state'], 'done')

    def test_open_work_lists_linked_worktrees_with_their_changes(self):
        git(self.repo, 'worktree', 'add', '-q', '-b', 'feature', str(Path(self.tmp.name) / 'feature'))
        (Path(self.tmp.name) / 'feature' / 'Sources' / 'New.swift').write_text('x')
        work = kickoff.open_work(self.repo, 'main')
        self.assertEqual([entry['branch'] for entry in work], ['feature'])
        self.assertEqual(work[0]['paths'], ['Sources/New.swift'])


    def test_a_relaunch_for_a_missing_connector_list_keeps_the_run_pid(self):
        """The first agent never gets the connector list; the second does and alone receives the prompt. The item keeps
        the gate's PID throughout, so no poll can read the killed first launch as the run ending."""
        figma = [{'name': 'claude.ai Figma', 'status': 'connected', 'scope': 'claudeai'}]
        state = self.connector_cli([[], figma])
        (self.store.root / 'claude-connectors.json').write_text('{}')
        self.kickoff.claim(self.id)
        self.kickoff.prepare(self.id)
        pid = self.store.get(self.id)['kickoff']['pid']
        self.assertTrue(self.wait_for(state / 'prompt'))
        self.kickoff.processes[self.id].wait(10)
        self.assertEqual(self.store.get(self.id)['kickoff']['pid'], pid)
        self.assertFalse(kickoff.alive(int((state / 'launch-0').read_text())))
        self.assertIn('the task', (state / 'prompt').read_text())
        self.assertEqual(kickoff.connector_gate.last_note(self.store.get(self.id)['kickoff']['log'])['connected'], ['claude.ai Figma'])

    def test_stopping_a_run_that_waits_for_connectors_stops_its_agent(self):
        self.fast_gate(list_wait=30)
        state = self.connector_cli([[]])
        self.kickoff.claim(self.id)
        self.kickoff.prepare(self.id)
        self.assertTrue(self.wait_for(state / 'launch-0'))
        gate = self.kickoff.processes[self.id]
        self.kickoff.stop(self.id)
        gate.wait(10)
        deadline = time.monotonic() + 10
        while kickoff.alive(int((state / 'launch-0').read_text())) and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertFalse(kickoff.alive(int((state / 'launch-0').read_text())))
        self.assertFalse((state / 'prompt').exists())

    def held_run(self):
        self.kickoff.config['require-connectors'] = ['Figma']
        state = self.connector_cli([[{'name': 'claude.ai Figma', 'status': 'needs-auth', 'scope': 'claudeai'}]])
        self.kickoff.claim(self.id)
        self.kickoff.prepare(self.id)
        log_path = self.store.get(self.id)['kickoff']['log']
        self.assertTrue(self.wait_for(kickoff.connector_gate.hold_files(log_path)[0]))
        self.kickoff.reconcile(self.store.items())
        return state

    def test_a_run_without_a_required_connector_waits_and_says_why(self):
        state = self.held_run()
        item = self.store.get(self.id)
        process = self.kickoff.processes[self.id]
        self.kickoff.stop(self.id)
        process.wait(10)
        self.assertEqual(item['state'], 'planning')
        self.assertEqual(item['kickoff']['waitingFor']['missing'], [{'name': 'Figma', 'reason': 'needs you to sign in'}])
        self.assertIn(('waiting for connectors', 'Figma: needs you to sign in'), [(e['event'], e.get('detail')) for e in item['history']])
        groups = {group['key']: group for group in server.summarize([item], {}, 'repo')['groups']}
        self.assertEqual([entry['detail'] for entry in groups['needs-you']['items']], ['Waiting for Figma'])
        self.assertEqual(groups['working']['count'], 0)
        self.assertFalse((state / 'prompt').exists())

    def test_start_anyway_runs_the_held_agent(self):
        state = self.held_run()
        run = self.store.get(self.id)['kickoff']['log']
        with self.assertRaisesRegex(ValueError, "isn't waiting"):
            self.kickoff.connectors(self.id, 'start', 'an-earlier-run.log')
        self.assertFalse(kickoff.connector_gate.hold_files(run)[1].exists())
        self.kickoff.connectors(self.id, 'start', run)
        self.assertTrue(self.wait_for(state / 'prompt'))
        self.kickoff.processes[self.id].wait(10)
        self.kickoff.reconcile(self.store.items())
        self.assertNotIn('waitingFor', self.store.get(self.id)['kickoff'])
        with self.assertRaisesRegex(ValueError, "isn't waiting"):
            self.kickoff.connectors(self.id, 'retry', run)

    def test_history_records_each_new_reason_a_run_is_held_for(self):
        log_path = str(self.store.logs / f'{self.id}-plan-1.log')
        self.store.edit(self.id, lambda item: item.update(state='planning', kickoff={'log': log_path, 'pid': os.getpid()}))
        waiting = kickoff.connector_gate.hold_files(log_path)[0]
        for reason, check in (('list failed', 1), ('list failed', 2), ('needs you to sign in', 3)):
            waiting.write_text(json.dumps({'missing': [{'name': 'Figma', 'reason': reason}], 'since': 0, 'nextCheck': check}))
            self.kickoff.reconcile(self.store.items())
        self.assertEqual([entry['detail'] for entry in self.store.get(self.id)['history'] if entry['event'] == 'waiting for connectors'],
                         ['Figma: list failed', 'Figma: needs you to sign in'])

    def test_stopping_a_held_run_clears_what_it_waits_for(self):
        state = self.held_run()
        process = self.kickoff.processes[self.id]
        self.kickoff.stop(self.id)
        process.wait(10)
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'failed')
        self.assertNotIn('waitingFor', item['kickoff'])
        self.assertFalse((state / 'prompt').exists())

    def test_unavailable_connectors_are_noted_when_the_run_finishes(self):
        state = self.connector_cli([[{'name': 'claude.ai Google Drive', 'status': 'needs-auth', 'scope': 'claudeai'}]])
        self.kickoff.claim(self.id)
        self.kickoff.prepare(self.id)
        self.kickoff.processes[self.id].wait(20)
        self.assertTrue((state / 'prompt').exists())
        self.kickoff.reconcile(self.store.items())
        history = self.store.get(self.id)['history']
        self.assertIn(('claude.ai connectors unavailable', 'claude.ai Google Drive'), [(entry['event'], entry['detail']) for entry in history])

    def launched_runs(self):
        launched = []

        def launch(item_id, cwd, prompt, session, resume, implement, phase):
            launched.append({'cwd': cwd, 'prompt': prompt, 'session': session, 'resume': resume, 'implement': implement, 'phase': phase})
            log_path = self.store.logs / f'{item_id}-{phase}-{len(launched):08x}.log'
            log_path.write_text('')
            return 999999, str(log_path)
        self.kickoff.launch = launch
        return launched

    def finish_run(self, result='Done', error=False, worktree=None):
        if worktree:
            git(self.repo, 'worktree', 'add', '-q', '-b', self.store.get(self.id)['kickoff']['branch'], str(worktree))
        Path(self.store.get(self.id)['kickoff']['log']).write_text(json.dumps({'type': 'result', 'result': result, 'is_error': error}) + '\n')
        self.kickoff.reconcile(self.store.items())
        return self.store.get(self.id)

    def test_a_start_without_a_plan_implements_in_one_run_and_waits_in_review(self):
        launched = self.launched_runs()
        self.kickoff.claim(self.id, implement=True)
        self.assertEqual(self.store.get(self.id)['state'], 'implementing')
        self.kickoff.prepare(self.id)
        run = launched[0]
        self.assertEqual((run['phase'], run['implement'], run['resume']), ('implement', True, False))
        self.assertIn('skip a separate plan: implement the task now', run['prompt'])
        self.assertIn(str(self.store.root / 'attachments' / self.id), run['prompt'])
        self.assertTrue((self.store.root / 'attachments' / self.id).is_dir())
        item = self.finish_run('Changed it', worktree=Path(self.tmp.name) / 'direct')
        self.assertEqual((item['state'], item['kickoff']['summary']), ('in-review', 'Changed it'))
        self.assertTrue(item['kickoff']['direct'])
        self.assertIn('started without a plan', [entry['event'] for entry in item['history']])

    def test_an_automatic_start_always_plans_first(self):
        self.kickoff.claim(self.id, auto=True, implement=True)
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'planning')
        self.assertNotIn('direct', item['kickoff'])

    def test_the_plan_prompt_names_the_attachments_folder(self):
        launched = self.launched_runs()
        self.kickoff.claim(self.id)
        self.kickoff.prepare(self.id)
        self.assertIn(f"go in {self.store.root / 'attachments' / self.id}", launched[0]['prompt'])

    def test_a_message_resumes_the_session_with_the_persons_words_and_the_plan_waits_as_it_was(self):
        self.plan_ready()
        launched = self.launched_runs()
        self.store.edit(self.id, lambda item: item['kickoff'].update(log=str(self.store.logs / 'plan.log')))
        self.kickoff.message(self.id, 'Why not cache it?')
        run = launched[0]
        self.assertEqual((run['prompt'], run['session'], run['resume'], run['phase']), ('Why not cache it?', 'sid', True, 'message'))
        item = self.store.get(self.id)
        self.assertEqual((item['state'], item['kickoff']['waiting']), ('replying', 'plan-ready'))
        with self.assertRaisesRegex(ValueError, 'replying'):
            self.kickoff.message(self.id, 'And another thing')
        item = self.finish_run('Caching would hide the bug.')
        self.assertEqual((item['state'], item['kickoff']['plan']), ('plan-ready', '## Steps\n1. Guard it'))
        self.assertNotIn('waiting', item['kickoff'])
        self.assertIn('Claude answered', [entry['event'] for entry in item['history']])

    def test_a_message_needs_words_and_a_session_that_has_run(self):
        self.plan_ready()
        with self.assertRaisesRegex(ValueError, 'Write a message'):
            self.kickoff.message(self.id, '')
        with self.assertRaisesRegex(ValueError, 'no conversation'):
            self.kickoff.message(self.id, 'Hi')
        self.store.edit(self.id, lambda item: (item.update(state='implementing'), item['kickoff'].update(log='/logs/a.log')))
        with self.assertRaisesRegex(ValueError, 'implementing'):
            self.kickoff.message(self.id, 'Hi')

    def test_a_failed_answer_leaves_the_item_where_it_waited(self):
        self.plan_ready()
        self.launched_runs()
        self.store.edit(self.id, lambda item: (item.update(state='in-review'), item['kickoff'].update(log='/logs/a.log', summary='Built')))
        self.kickoff.message(self.id, 'Add a test')
        item = self.finish_run('Rate limited', error=True)
        self.assertEqual(item['state'], 'in-review')
        self.assertIn('answer failed', [entry['event'] for entry in item['history']])

    def test_a_failed_item_stays_failed_with_its_error_after_an_answer(self):
        self.launched_runs()
        branch = self.kickoff.branch_for(self.store.get(self.id))
        self.store.edit(self.id, lambda item: (item.update(state='failed', kickoff={
            'branch': branch, 'session': 'sid', 'log': '/logs/a.log', 'cwd': str(self.repo), 'plan': 'Plan', 'error': 'Setup failed'}),
            log(item, 'plan approved')))
        self.kickoff.message(self.id, 'What went wrong?')
        item = self.finish_run('The submodule clone needs credentials.', worktree=Path(self.tmp.name) / 'made-meanwhile')
        self.assertEqual((item['state'], item['kickoff']['error']), ('failed', 'Setup failed'))

    def test_stopping_an_answer_leaves_the_item_where_it_waited(self):
        self.plan_ready()
        self.launched_runs()
        self.store.edit(self.id, lambda item: item['kickoff'].update(log='/logs/a.log'))
        self.kickoff.message(self.id, 'Explain step 2')
        self.kickoff.stop(self.id)
        item = self.store.get(self.id)
        self.assertEqual(item['state'], 'plan-ready')
        self.assertNotIn('error', item['kickoff'])


def stream(*events):
    return ''.join(json.dumps(event) + '\n' for event in events)


def said(*blocks, parent=None):
    return {'type': 'assistant', 'parent_tool_use_id': parent, 'message': {'content': list(blocks)}}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = make_repo(self.tmp.name)
        self.scratch = root / 'scratch'
        self.scratch.mkdir()
        self.store = Store(root / 'store')
        self.item = {'id': 'a' * 12, 'state': 'plan-ready', 'kickoff': {'session': 'sid'}}

    def tearDown(self):
        self.tmp.cleanup()

    def run_log(self, phase, prompt, *events, started=0):
        log = self.store.logs / f"{self.item['id']}-{phase}-{started:08x}.log"
        log.with_suffix('.prompt').write_text(prompt)
        os.utime(log.with_suffix('.prompt'), (1_700_000_000 + started, 1_700_000_000 + started))
        log.write_text(stream(*events))
        return log

    def view(self):
        return __import__('session').view(self.store, self.item, [str(self.repo)])

    def test_the_conversation_is_each_run_with_what_was_sent_and_what_claude_said(self):
        contract = self.scratch / 'contract.md'
        self.run_log('plan', "You're starting work", said({'type': 'text', 'text': 'Reading the code.'}),
                     said({'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'ls', 'description': 'List files'}}),
                     said({'type': 'text', 'text': 'A subagent note'}, parent='tool-1'),
                     said({'type': 'text', 'text': '## Goal\nFix it'}),
                     {'type': 'result', 'result': '## Goal\nFix it', 'is_error': False}, started=1)
        self.run_log('message', 'Draft the contract', said({'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(contract), 'content': '# v1'}}),
                     {'type': 'result', 'result': 'Rate limited', 'is_error': True}, started=2)
        turns = self.view()['conversation']
        self.assertEqual([turn['phase'] for turn in turns], ['plan', 'message'])
        self.assertEqual(turns[1]['prompt'], 'Draft the contract')
        self.assertEqual([entry['kind'] for entry in turns[0]['entries']], ['text', 'tools', 'text'])
        self.assertEqual(turns[0]['entries'][1]['calls'], [{'name': 'Bash', 'detail': 'List files'}])
        self.assertNotIn('A subagent note', json.dumps(turns))
        self.assertEqual(turns[1]['entries'][-1], {'kind': 'error', 'text': 'Rate limited'})
        self.assertTrue(turns[1]['failed'])

    def test_attachments_are_the_folder_and_documents_written_outside_every_checkout_as_they_are_now(self):
        folder = self.store.root / 'attachments' / self.item['id']
        folder.mkdir(parents=True)
        (folder / 'design.md').write_text('# Design')
        contract, gone, script = self.scratch / 'contract.md', self.scratch / 'old.md', self.scratch / 'tool.py'
        hidden = Path(self.tmp.name) / '.claude' / 'memory.md'
        writes = [(contract, '# v1'), (gone, '# Saved copy'), (script, 'print()'), (self.repo / 'README.md', '# Code'), (hidden, '# Memory')]
        self.run_log('implement', 'Build it', *[said({'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(path), 'content': text}})
                                                for path, text in writes], started=1)
        contract.write_text('# v2, edited since')
        attachments = {entry['name']: entry for entry in self.view()['attachments']}
        self.assertEqual(sorted(attachments), ['contract.md', 'design.md', 'old.md'])
        self.assertEqual((attachments['design.md']['source'], attachments['design.md']['text']), ('folder', '# Design'))
        self.assertEqual((attachments['contract.md']['source'], attachments['contract.md']['text']), ('conversation', '# v2, edited since'))
        self.assertEqual((attachments['old.md']['missing'], attachments['old.md']['text']), (True, '# Saved copy'))

    def test_a_link_in_the_folder_is_never_an_attachment(self):
        folder = self.store.root / 'attachments' / self.item['id']
        folder.mkdir(parents=True)
        secret = Path(self.tmp.name) / 'secret.md'
        secret.write_text('# Not for the page')
        (folder / 'link.md').symlink_to(secret)
        (folder / 'real.md').write_text('# Real')
        self.assertEqual([entry['name'] for entry in self.view()['attachments']], ['real.md'])

    def test_an_edit_within_the_same_second_gets_a_new_revision(self):
        image = self.scratch / 'flow.png'
        image.write_bytes(b'aaaa')
        os.utime(image, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        self.run_log('implement', 'Build it', said({'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(image), 'content': ''}}))
        first = self.view()['attachments'][0]['revision']
        image.write_bytes(b'bbbb')
        os.utime(image, ns=(1_700_000_000_000_000_500, 1_700_000_000_000_000_500))
        self.assertNotEqual(self.view()['attachments'][0]['revision'], first)

    def test_a_large_document_previews_only_its_start(self):
        big = self.scratch / 'big.md'
        big.write_text('x' * (__import__('session').TEXT_LIMIT + 10))
        self.run_log('implement', 'Build it', said({'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(big), 'content': ''}}))
        entry = self.view()['attachments'][0]
        self.assertEqual((len(entry['text']), entry['truncated']), (__import__('session').TEXT_LIMIT, True))

    def test_only_a_listed_attachment_can_be_read_and_only_by_its_key(self):
        image = self.scratch / 'flow.png'
        image.write_bytes(b'\x89PNG')
        self.run_log('implement', 'Build it', said({'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(image), 'content': ''}}))
        session = __import__('session')
        entry = self.view()['attachments'][0]
        self.assertEqual((entry['kind'], entry['text']), ('image', None))
        self.assertEqual(session.attachment_file(self.store, self.item, entry['key'], [str(self.repo)])[:2], (b'\x89PNG', 'image/png'))
        with self.assertRaises(KeyError):
            session.attachment_file(self.store, self.item, 'ffffffffffffffff', [str(self.repo)])

    def test_the_version_changes_only_when_the_conversation_or_a_file_does(self):
        log = self.run_log('plan', 'Plan it', said({'type': 'text', 'text': 'Reading.'}))
        first = self.view()['version']
        self.assertEqual(self.view()['version'], first)
        with open(log, 'a') as handle:
            handle.write(stream(said({'type': 'text', 'text': 'Still reading.'})))
        self.assertNotEqual(self.view()['version'], first)


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(self.tmp.name)
        self.inbox = server.Inbox(self.repo, server.load_config(self.repo), store=Store(Path(self.tmp.name) / 'store'))
        self.answer = dict(TRIAGE)
        triage_module = sys.modules['server']
        self.original = triage_module.run_structured
        triage_module.run_structured = lambda *args, **kwargs: self.answer

    def tearDown(self):
        sys.modules['server'].run_structured = self.original
        self.tmp.cleanup()

    def add(self, title='Fix login'):
        return sources.manual_item(self.inbox.store, title, 'details')['id']

    def test_triage_routes_by_answer(self):
        first = self.add('one')
        self.inbox.triage(first)
        self.assertEqual(self.inbox.store.get(first)['state'], 'ready')
        self.answer = {**TRIAGE, 'questions': ['Which screen?']}
        second = self.add('two')
        self.inbox.triage(second)
        self.assertEqual(self.inbox.store.get(second)['state'], 'needs-you')
        self.answer = {**TRIAGE, 'forThisRepo': False}
        third = self.add('three')
        self.inbox.triage(third)
        self.assertEqual(self.inbox.store.get(third)['state'], 'elsewhere')
        self.answer = {**TRIAGE, 'duplicates': [{'ref': '8e4d98be3', 'note': 'already fixed'}]}
        fourth = self.add('four')
        self.inbox.triage(fourth)
        self.assertEqual(self.inbox.store.get(fourth)['state'], 'covered')

    def test_research_leaves_an_item_covered_only_when_no_subtask_is_left(self):
        subtask = lambda title: {'title': title, 'goal': f'{title} done', 'paths': ['Sources/A'], 'size': 'M', 'separate': ''}
        done = [{'ref': '285450f2c', 'note': 'ML-KEM already shipped'}]
        cases = [([subtask('Backup codes')], 'ready'), ([subtask('Backup codes'), subtask('Agent approval')], 'split'), ([], 'covered')]
        for subtasks, expected in cases:
            self.answer = {**TRIAGE, 'duplicates': done, 'subtasks': subtasks}
            identifier = self.add(f'KMS upgrade {expected}')
            self.inbox.triage(identifier)
            self.assertEqual(self.inbox.store.get(identifier)['state'], expected)

    def test_each_subtask_of_a_split_item_starts_once_as_an_item_with_the_shared_research(self):
        self.inbox.kickoff.prepare = lambda item_id: None
        self.answer = {**TRIAGE, 'subtasks': [
            {'title': 'Add backup codes', 'goal': 'Settings makes new codes', 'paths': ['Modules/KMS'], 'size': 'M', 'separate': ''},
            {'title': 'Approve agents', 'goal': 'Agent approval works', 'paths': [], 'size': 'L', 'separate': 'Unrelated screens'}]}
        parent = self.add('KMS upgrade')
        self.inbox.store.edit(parent, lambda i: i.update(answers=[{'question': 'Which screen?', 'answer': 'Settings', 'at': 'x'}]))
        self.inbox.triage(parent)
        with self.assertRaisesRegex(ValueError, 'subtasks instead'):
            self.inbox.act(parent, 'start', {})
        run = self.inbox.store.get(parent)['triageRun']
        with self.assertRaisesRegex(ValueError, 'Research changed'):
            self.inbox.act(parent, 'start-subtask', {'index': 1, 'run': 'an earlier run'})
        self.inbox.act(parent, 'start-subtask', {'index': 1, 'run': run})
        link = self.inbox.store.get(parent)['triage']['subtasks'][1]['item']
        child = self.inbox.store.get(link)
        self.assertEqual((child['state'], child['source'], child['parent'], child['title']), ('planning', 'subtask', parent, 'Approve agents'))
        self.assertEqual(child['triage']['subtasks'], [self.answer['subtasks'][1]])
        self.assertEqual(child['triage']['paths'], TRIAGE['paths'])
        self.assertEqual((child['triage']['approach'], child['triage']['steps'], child['triage']['diagram']), ('', [], ''))
        self.assertEqual(child['signal']['others'], ['Add backup codes'])
        brief = kickoff.brief(child)
        self.assertIn('This part: Approve agents', brief)
        self.assertIn('leave them out:\n- Add backup codes', brief)
        self.assertIn('Scope: Agent approval works', brief)
        self.assertIn('Which screen? → Settings', brief)
        with self.assertRaisesRegex(ValueError, 'already started'):
            self.inbox.act(parent, 'start-subtask', {'index': 1, 'run': run})
        for index in (2, True, '0'):
            with self.assertRaisesRegex(ValueError, 'Unknown subtask'):
                self.inbox.act(parent, 'start-subtask', {'index': index, 'run': run})
        self.assertEqual(self.inbox.store.get(parent)['state'], 'split')

    def test_an_item_with_questions_and_several_subtasks_never_starts_whole(self):
        self.answer = {**TRIAGE, 'questions': ['Which screen?'], 'subtasks': [
            {'title': title, 'goal': title, 'paths': [], 'size': 'M', 'separate': ''} for title in ('One', 'Two')]}
        identifier = self.add('Two parts')
        self.inbox.triage(identifier)
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'needs-you')
        with self.assertRaisesRegex(ValueError, 'subtasks instead'):
            self.inbox.act(identifier, 'start', {})

    def test_failed_triage_is_retryable(self):
        self.answer = {'summary': 'incomplete'}
        identifier = self.add()
        self.inbox.triage(identifier)
        item = self.inbox.store.get(identifier)
        self.assertEqual(item['state'], 'failed')
        self.inbox.act(identifier, 'retriage', {})
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'new')

    def test_answers_send_an_item_back_to_research(self):
        identifier = self.add()
        with self.assertRaisesRegex(ValueError, 'new again'):
            self.inbox.act(identifier, 'answer', {'answers': [{'question': 'Which?', 'answer': 'Login'}]})
        self.inbox.store.edit(identifier, lambda item: item.update(state='needs-you'))
        self.inbox.act(identifier, 'answer', {'answers': [{'question': 'Which?', 'answer': 'Login'}]})
        item = self.inbox.store.get(identifier)
        self.assertEqual(item['state'], 'new')
        self.assertIn('Login', server.triage_prompt(item, '', {}, 'repo'))

    def test_dismiss_and_restore(self):
        identifier = self.add()
        self.inbox.triage(identifier)
        self.inbox.act(identifier, 'dismiss', {'reason': 'noise'})
        item = self.inbox.store.get(identifier)
        self.assertEqual((item['state'], item['decision']['reason']), ('dismissed', 'noise'))
        self.inbox.act(identifier, 'restore', {})
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'ready')

    def test_snooze_ends_on_its_own(self):
        identifier = self.add()
        self.inbox.triage(identifier)
        self.inbox.act(identifier, 'snooze', {'days': 1})
        self.inbox.store.edit(identifier, lambda item: item['decision'].update(until=time.time() - 1))
        self.inbox.wake_snoozed(self.inbox.store.items())
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'ready')

    def test_a_dismissal_during_research_wins_over_its_result(self):
        identifier = self.add()

        def dismiss_meanwhile(*args, **kwargs):
            self.inbox.act(identifier, 'dismiss', {'reason': 'noise'})
            return self.answer
        sys.modules['server'].run_structured = dismiss_meanwhile
        self.inbox.triage(identifier)
        item = self.inbox.store.get(identifier)
        self.assertEqual(item['state'], 'dismissed')
        self.assertEqual(item['history'][-1]['event'], 'triage result discarded')

    def test_research_takes_the_comments_once_and_gives_them_back_when_it_fails(self):
        identifier = self.add()
        self.inbox.act(identifier, 'comment', {'section': 'source', 'quote': 'details', 'text': 'Only on iPad'})
        self.inbox.act(identifier, 'comment', {'section': 'plan', 'text': 'Not for research'})
        prompts = []
        sys.modules['server'].run_structured = lambda config, prompt, *args, **kwargs: prompts.append(prompt) or {'summary': 'broken'}
        self.inbox.triage(identifier)
        self.assertIn('Only on iPad', prompts[0])
        self.assertNotIn('Not for research', prompts[0])
        self.assertFalse(any(c.get('sentAt') for c in self.inbox.store.get(identifier)['comments']))
        sys.modules['server'].run_structured = lambda config, prompt, *args, **kwargs: prompts.append(prompt) or self.answer
        self.inbox.triage(identifier)
        self.inbox.triage(identifier)
        self.assertIn('Only on iPad', prompts[1])
        self.assertNotIn('Only on iPad', prompts[2])
        sent = [c for c in self.inbox.store.get(identifier)['comments'] if c['section'] == 'source'][0]
        self.assertEqual(sent['sentTo'], 'research')

    def test_a_discarded_research_result_gives_its_comments_back(self):
        identifier = self.add()
        self.inbox.act(identifier, 'comment', {'section': 'research', 'text': 'Only on iPad'})

        def dismiss_meanwhile(*args, **kwargs):
            self.inbox.act(identifier, 'dismiss', {'reason': 'later'})
            return self.answer
        sys.modules['server'].run_structured = dismiss_meanwhile
        self.inbox.triage(identifier)
        item = self.inbox.store.get(identifier)
        self.assertEqual(item['state'], 'dismissed')
        self.assertFalse(item['comments'][0].get('sentAt'))

    def test_an_item_an_agent_works_on_is_not_researched_again(self):
        identifier = self.add()
        self.inbox.store.edit(identifier, lambda item: item.update(state='planning'))
        with self.assertRaisesRegex(ValueError, 'planning again'):
            self.inbox.act(identifier, 'retriage', {})

    def test_only_an_unread_comment_can_be_deleted(self):
        identifier = self.add()
        self.inbox.act(identifier, 'comment', {'section': 'research', 'text': 'Check the iPad layout'})
        comment = self.inbox.store.get(identifier)['comments'][0]
        self.inbox.triage(identifier)
        with self.assertRaisesRegex(ValueError, 'no agent has read'):
            self.inbox.act(identifier, 'uncomment', {'comment': comment['id']})
        self.inbox.act(identifier, 'comment', {'section': 'research', 'text': 'Second thought'})
        second = self.inbox.store.get(identifier)['comments'][1]
        self.inbox.act(identifier, 'uncomment', {'comment': second['id']})
        self.assertEqual(len(self.inbox.store.get(identifier)['comments']), 1)
        with self.assertRaisesRegex(ValueError, 'Write a comment'):
            self.inbox.act(identifier, 'comment', {'section': 'research', 'text': ' '})
        with self.assertRaisesRegex(ValueError, 'Unknown section'):
            self.inbox.act(identifier, 'comment', {'section': 'nowhere', 'text': 'x'})

    def test_repository_web_address_comes_from_origin(self):
        for origin, web in [('git@github.com:org/app.git', 'https://github.com/org/app'),
                            ('https://user@gitlab.com/group/sub/app.git', 'https://gitlab.com/group/sub/app'),
                            ('ssh://git@github.com/org/app', 'https://github.com/org/app')]:
            git(self.repo, 'remote', 'remove', 'origin') if 'origin' in git(self.repo, 'remote') else None
            git(self.repo, 'remote', 'add', 'origin', origin)
            self.assertEqual(server.web_url(self.repo), web)
        self.assertEqual(server.web_url(self.repo, 'https://code.example/app/'), 'https://code.example/app')

    def test_an_automatic_start_rechecks_a_fresh_worktree_list(self):
        identifier = self.add()
        self.inbox.triage(identifier)
        self.inbox.store.edit(identifier, lambda item: item.update(score={'value': 0.95}))
        self.inbox.store.edit_record('settings', lambda record: record.update(auto=True))
        self.inbox.work, self.inbox.work_at = [], time.time()
        full = [{'branch': f'b{n}', 'path': f'/w{n}', 'paths': []} for n in range(8)]
        with unittest.mock.patch.object(server, 'broker_status', return_value=HOST), \
                unittest.mock.patch.object(server, 'open_work', return_value=full):
            self.inbox.kickoff_tick()
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'ready')
        self.assertIn('Open worktrees', [check['check'] for check in self.inbox.gates[identifier] if not check['ok']])

    def test_a_failed_meeting_is_retried_later_and_on_poll(self):
        self.inbox.sources['superwhisper'] = sources.SuperwhisperSource({'recordings': self.tmp.name})
        self.inbox.store.edit_record('meetings', lambda r: r.update(meetings={'7': {'status': 'pending', 'datetime': 'd'}}))
        sys.modules['server'].run_structured = unittest.mock.Mock(side_effect=ValueError('busy'))
        self.inbox.sources['superwhisper'].meeting_text = lambda recording: 'text'
        self.inbox.extract('7')
        meeting = self.inbox.store.record('meetings')['meetings']['7']
        self.assertEqual((meeting['status'], meeting['attempts']), ('failed', 1))
        self.assertEqual(self.inbox.next_job(), (None, None))
        old = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat()
        self.inbox.store.edit_record('meetings', lambda r: r['meetings']['7'].update(extractedAt=old))
        self.assertEqual(self.inbox.next_job(), ('extract', '7'))
        self.inbox.store.edit_record('meetings', lambda r: r['meetings']['7'].update(attempts=3))
        self.assertEqual(self.inbox.next_job(), (None, None))
        self.inbox.retry_meetings()
        self.assertEqual(self.inbox.next_job(), ('extract', '7'))

    def test_recover_restarts_interrupted_triage(self):
        identifier = self.add()
        self.inbox.store.edit(identifier, lambda item: item.update(state='triaging'))
        self.inbox.recover()
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'new')

    def test_meeting_actions_become_items(self):
        recordings = Path(self.tmp.name) / 'recordings' / '7'
        recordings.mkdir(parents=True)
        (recordings / 'meta.json').write_text(json.dumps({'kind': 'meeting', 'segments': [{'speaker': 0, 'text': 'hi'}]}))
        self.inbox.sources['superwhisper'] = sources.SuperwhisperSource({'recordings': str(recordings.parent)})
        self.inbox.store.edit_record('meetings', lambda r: r.update(meetings={'7': {'status': 'pending', 'datetime': 'd'}}))
        self.answer = {'actions': [{'title': 'Add retry to login', 'detail': '', 'quote': 'retry', 'speaker': 'Ann',
                                    'owner': '', 'mine': True}, {'title': '  ', 'detail': '', 'quote': '', 'speaker': '', 'owner': '', 'mine': False}]}
        self.assertEqual(self.inbox.next_job(), ('extract', '7'))
        self.inbox.extract('7')
        meeting = self.inbox.store.record('meetings')['meetings']['7']
        self.assertEqual(meeting['status'], 'extracted')
        self.assertEqual([item['title'] for item in self.inbox.store.items()], ['Add retry to login'])


class StartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = make_repo(Path(self.tmp.name).resolve())
        self.record = self.repo / '.git' / 'inbox' / 'server.json'
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            self.port = free.getsockname()[1]
        self.config = self.repo / '.config' / 'inbox.toml'
        self.config.parent.mkdir()
        self.config.write_text(f'port = {self.port}\n')
        self.pids = set()

    def tearDown(self):
        for pid in self.pids:
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                pass
        self.tmp.cleanup()

    def start(self, *options):
        result = subprocess.run([sys.executable, str(TOOL / 'server.py'), '--repo', str(self.repo), *options, 'start'],
                                capture_output=True, text=True, timeout=90)
        if self.record.exists():
            self.pids.add(json.loads(self.record.read_text())['pid'])
        return result

    def test_start_leaves_one_server_running_after_it_returns(self):
        first = self.start()
        self.assertEqual(first.returncode, 0, first.stderr)
        record = json.loads(self.record.read_text())
        self.assertEqual(first.stdout.strip(), record['url'])
        self.assertTrue(server.healthy(self.port))
        self.assertNotIn(record['token'], (self.record.parent / 'server.log').read_text())
        self.assertEqual(os.getsid(record['pid']), record['pid'])
        again = self.start()
        self.assertEqual((again.returncode, again.stdout.strip()), (0, record['url']))
        self.assertEqual(json.loads(self.record.read_text())['pid'], record['pid'])

    def test_start_waits_for_the_other_server_it_found_to_answer(self):
        self.record.parent.mkdir()
        write_json(self.record, {'port': self.port, 'pid': os.getpid(), 'url': 'other'})
        exited = SimpleNamespace(pid=1, poll=lambda: 0)
        with unittest.mock.patch.object(server.subprocess, 'Popen', return_value=exited), \
                unittest.mock.patch.object(server, 'store_path', return_value=self.record.parent), \
                unittest.mock.patch.object(server, 'healthy', side_effect=[False, False, True]) as healthy:
            self.assertEqual(server.start(self.repo, {'name': 'inbox'}), 0)
            self.assertEqual(healthy.call_count, 3)
            healthy.side_effect = lambda port: False
            self.assertEqual(server.start(self.repo, {'name': 'inbox'}, timeout=0.3), 1)

    def test_start_says_why_the_server_exited(self):
        with socket.socket() as taken:
            taken.bind(('127.0.0.1', self.port))
            taken.listen()
            result = self.start()
        self.assertEqual(result.returncode, 1)
        self.assertIn('Address already in use', result.stderr)

    def test_the_record_says_how_to_start_the_server_again_from_the_main_checkout(self):
        store = SimpleNamespace(root=self.repo / '.git' / 'inbox')
        self.assertEqual(server.restart_record(store, self.repo, {'launcher': 'make inbox'}), {'cwd': str(self.repo), 'launcher': 'make inbox'})
        default = server.restart_record(store, self.repo, server.load_config(self.repo))
        self.assertTrue(default['launcher'].endswith('inbox/server.py start'), default)
        self.assertIn(f'--config {self.config}', server.restart_record(store, self.repo, {'launcher': ''}, self.config)['launcher'])
        worktree = Path(self.tmp.name).resolve() / 'worktree'
        in_worktree = lambda: server.restart_record(store, worktree, {'launcher': ''}, tool=worktree / 'inbox')['launcher']  # noqa: E731
        self.assertIn(str(worktree / 'inbox/server.py'), in_worktree())
        (self.repo / 'inbox').mkdir()
        (self.repo / 'inbox/server.py').touch()
        self.assertIn(str(self.repo / 'inbox/server.py'), in_worktree())


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        repo = make_repo(self.tmp.name)
        self.inbox = server.Inbox(repo, server.load_config(repo), store=Store(Path(self.tmp.name) / 'store'))
        self.disk, self.error, self.trials, self.restarts = 'old', '', 0, 0
        self.updater = server.Updater(self.inbox, 'old', self.trial, self.restart, fingerprint=lambda: self.disk)

    def trial(self):
        self.trials += 1
        return self.error

    def restart(self):
        self.restarts += 1

    def check(self, times=1):
        for _ in range(times):
            self.updater.check()
        return self.restarts

    def test_unchanged_code_never_restarts(self):
        self.assertEqual(self.check(3), 0)
        self.assertEqual(self.trials, 0)

    def test_changed_code_restarts_once_two_checks_read_the_same(self):
        self.disk = None
        self.assertEqual(self.check(2), 0)
        self.disk = 'half'
        self.assertEqual(self.check(), 0)
        self.disk = 'new'
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.check(), 1)

    def test_code_that_does_not_start_leaves_the_server_running_and_is_tried_again_later(self):
        self.disk, self.error = 'new', 'SyntaxError'
        with unittest.mock.patch('builtins.print') as printed:
            self.assertEqual(self.check(4), 0)
            self.assertEqual((self.trials, printed.call_count, self.inbox.updating), (1, 1, False))
            self.updater.retry_at = 0
            self.check()
            self.assertEqual((self.trials, printed.call_count), (2, 1))
        self.updater.retry_at, self.error = 0, ''
        self.assertEqual(self.check(), 1)

    def test_code_that_changes_after_its_trial_does_not_restart(self):
        self.disk = 'new'
        self.check()
        reads = iter(['new', 'newer'])
        self.updater.fingerprint = lambda: next(reads)
        self.assertEqual(self.check(), 0)
        self.updater.fingerprint = lambda: 'newer'
        self.assertEqual(self.check(2), 1)
        self.assertEqual(self.trials, 2)

    def test_a_restart_waits_for_a_start_without_a_pid(self):
        identifier = sources.manual_item(self.inbox.store, 'Fix login', '')['id']
        self.disk = 'new'
        self.inbox.store.edit(identifier, lambda item: item.update(state='planning', kickoff={'phase': 'starting'}))
        self.assertEqual(self.check(2), 0)
        self.inbox.store.edit(identifier, lambda item: item.update(kickoff={'pid': 1}))
        self.assertEqual(self.check(), 1)

    def test_a_restart_waits_for_research_even_when_its_item_was_dismissed_and_takes_no_new_research(self):
        identifier = sources.manual_item(self.inbox.store, 'Fix login', '')['id']
        started, release, ran = threading.Event(), threading.Event(), []

        def research(item_id):
            ran.append(item_id)
            started.set()
            release.wait(5)
        with unittest.mock.patch.object(self.inbox, 'triage', research):
            threading.Thread(target=self.inbox.triage_worker, daemon=True).start()
            self.assertTrue(started.wait(5))
            self.inbox.act(identifier, 'dismiss', {})
            self.disk = 'new'
            self.assertEqual(self.check(2), 0)
            sources.manual_item(self.inbox.store, 'Another', '')
            release.set()
            deadline = time.time() + 5
            while self.inbox.researching and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.check(), 1)
            self.assertEqual(ran, [identifier])

    def test_a_restart_waits_for_a_poll_the_person_asked_for(self):
        self.disk = 'new'
        self.inbox.poll_requests.add('sentry')
        self.assertEqual(self.check(2), 0)
        self.inbox.poll_requests.clear()
        self.assertEqual(self.check(), 1)

    def test_the_startup_check_leaves_the_running_servers_items_alone_and_finds_a_failing_start(self):
        identifier = sources.manual_item(self.inbox.store, 'Fix login', '')['id']
        self.inbox.store.edit(identifier, lambda item: item.update(state='triaging'))
        self.assertEqual(server.check_startup(self.inbox.repo, self.inbox.config), 0)
        self.assertEqual(self.inbox.store.get(identifier)['state'], 'triaging')
        with unittest.mock.patch.object(server.Inbox, 'recover', side_effect=ValueError('bad')), self.assertRaises(ValueError):
            server.check_startup(self.inbox.repo, self.inbox.config)

    def test_the_process_replaces_itself_when_its_code_or_page_changes_and_keeps_its_link(self):
        root = Path(self.tmp.name)
        tool = root / 'tools' / 'inbox'
        shutil.copytree(server.TOOL, tool, ignore=shutil.ignore_patterns('tests', '__pycache__'))
        shutil.copytree(server.TOOL.parent / 'local-review', tool.parent / 'local-review',
                        ignore=lambda folder, names: [name for name in names if name not in ('connector_gate.py', 'vendor', 'marked.mjs', 'mermaid.min.js')])
        code = tool / 'server.py'
        code.write_text(code.read_text().replace('UPDATE_INTERVAL = 5\n', 'UPDATE_INTERVAL = 0.2\n'))
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = free.getsockname()[1]
        config = root / 'inbox.toml'
        config.write_text(f'port = {port}\n')
        record_path = server.store_path(self.inbox.repo, 'inbox') / 'server.json'
        process = subprocess.Popen([sys.executable, str(code), '--repo', str(self.inbox.repo), '--config', str(config), 'serve'],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        # Ends the reads below when an expected line never comes.
        limit = threading.Timer(60, process.kill)
        limit.start()
        self.addCleanup(limit.cancel)
        link = process.stdout.readline()
        self.assertIn(f':{port}/#', link)
        first = json.loads(record_path.read_text())
        with code.open('a') as source:
            source.write('\n# A later version.\n')
        self.assertEqual(process.stdout.readline(), 'The inbox code changed; restarting\n')
        self.assertEqual(process.stdout.readline(), link)
        second = json.loads(record_path.read_text())
        self.assertEqual((second['pid'], second['token']), (process.pid, first['token']))
        deadline = time.time() + 10
        while not server.healthy(port) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(server.healthy(port))
        with (tool / 'view.mjs').open('a') as source:
            source.write('// A later page.\n')
        self.assertEqual(process.stdout.readline(), 'The inbox code changed; restarting\n')
        self.assertEqual(process.stdout.readline(), link)
        while not server.healthy(port) and time.time() < deadline:
            time.sleep(0.05)
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/view.mjs', timeout=5) as response:
            self.assertTrue(response.read().endswith(b'// A later page.\n'))


class ConfigTests(unittest.TestCase):
    def write(self, text):
        handle = tempfile.NamedTemporaryFile('w', suffix='.toml', delete=False)
        handle.write(text)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_unknown_settings_fail(self):
        with self.assertRaisesRegex(ValueError, 'kickoff.treshold'):
            server.load_config('.', self.write('[kickoff]\ntreshold = 0.5\n'))

    def test_sentry_needs_org_and_project(self):
        with self.assertRaisesRegex(ValueError, 'org and project'):
            server.load_config('.', self.write('[sources.sentry]\norg = "a"\n'))

    def test_gitlab_needs_a_project_and_the_labels_that_mark_an_item_published(self):
        for text, error in (('labels = ["x"]', 'needs project'), ('project = "a/b"', 'needs labels'), ('project = "a/b"\nlabels = "x"', 'list of label')):
            with self.assertRaisesRegex(ValueError, error):
                server.load_config('.', self.write(f'[sources.gitlab]\n{text}\n'))

    def test_defaults_fill_in(self):
        config = server.load_config('.', self.write('[sources.superwhisper]\nsince-days = 3\n[kickoff]\nthreshold = 0.7\n'))
        self.assertEqual(config['sources']['superwhisper']['since-days'], 3)
        self.assertEqual(config['sources']['superwhisper']['interval'], 120)
        self.assertEqual(config['kickoff']['threshold'], 0.7)
        self.assertEqual(config['kickoff']['max-worktrees'], 8)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        repo = make_repo(self.tmp.name)
        inbox = server.Inbox(repo, server.load_config(repo), store=Store(Path(self.tmp.name) / 'store'))
        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.port = self.httpd.server_address[1]
        server.Handler.inbox, server.Handler.token, server.Handler.port = inbox, 'tok', self.port
        threading.Thread(target=self.httpd.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def call(self, path, body=None, token='tok', host=None):
        request = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method='POST' if body is not None else 'GET',
                                         data=json.dumps(body).encode() if body is not None else None,
                                         headers={'X-Inbox-Token': token, **({'Host': host} if host else {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b'{}') if 'json' in response.headers['Content-Type'] else None
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read() or b'{}')

    def test_the_page_is_the_one_the_server_started_with_whatever_is_on_disk(self):
        with unittest.mock.patch.object(server, 'TOOL', Path(self.tmp.name)):
            for route in server.ASSETS:
                with urllib.request.urlopen(f'http://127.0.0.1:{self.port}{route}', timeout=5) as response:
                    self.assertEqual(response.read(), server.PAGE[route][0])

    def test_api_needs_the_token(self):
        self.assertEqual(self.call('/api/state', token='wrong')[0], 401)
        self.assertEqual(self.call('/api/state')[0], 200)

    def test_foreign_host_is_refused(self):
        self.assertEqual(self.call('/api/state', host='evil.example')[0], 403)

    def test_unchanged_revision_returns_no_items(self):
        status, state = self.call('/api/state')
        _, again = self.call(f"/api/state?revision={state['revision']}")
        self.assertEqual(again, {'revision': state['revision'], 'unchanged': True})

    def test_add_item_and_act_on_it(self):
        status, created = self.call('/api/items', {'title': 'Add retry', 'text': 'why'})
        self.assertEqual(status, 200)
        self.assertEqual(self.call(f"/api/items/{created['id']}/dismiss", {'reason': 'later'})[0], 200)
        _, state = self.call('/api/state')
        self.assertEqual(state['items'][0]['state'], 'dismissed')

    def test_bad_requests_are_explained(self):
        self.assertEqual(self.call('/api/items', {'title': ''}), (400, {'error': 'Give the task a title'}))
        self.assertEqual(self.call('/api/items/zzz/dismiss', {})[0], 404)
        self.assertEqual(self.call('/api/items/' + 'a' * 12 + '/dismiss', {})[0], 404)

    def test_a_started_items_session_and_attachments_need_the_token_and_a_listed_key(self):
        inbox = server.Handler.inbox
        status, created = self.call('/api/items', {'title': 'Contract', 'text': 'why'})
        identifier = created['id']
        self.assertEqual(self.call(f'/api/items/{identifier}/session')[0], 404)
        document = Path(self.tmp.name) / 'notes.md'
        document.write_text('# Contract')
        log = inbox.store.logs / f'{identifier}-plan-00000001.log'
        log.with_suffix('.prompt').write_text('Plan it')
        log.write_text(stream(said({'type': 'tool_use', 'name': 'Write', 'input': {'file_path': str(document), 'content': '# Contract'}})))
        inbox.store.edit(identifier, lambda item: item.update(state='plan-ready', kickoff={'session': 'sid', 'log': str(log)}))
        self.assertEqual(self.call(f'/api/items/{identifier}/session', token='wrong')[0], 401)
        status, data = self.call(f'/api/items/{identifier}/session')
        self.assertEqual((status, data['attachments'][0]['text']), (200, '# Contract'))
        self.assertEqual(self.call(f"/api/items/{identifier}/session?version={data['version']}")[1], {'version': data['version'], 'unchanged': True})
        key = data['attachments'][0]['key']
        self.assertEqual(self.call(f'/api/items/{identifier}/attachment/{key}')[0], 200)
        self.assertEqual(self.call(f'/api/items/{identifier}/attachment/{document}')[0], 404)

    def test_summary_lists_what_needs_the_person_first_and_only_the_best_ready_items(self):
        store = server.Handler.inbox.store
        def put(title, state, value=0.5, **extra):
            identifier = self.call('/api/items', {'title': title})[1]['id']
            store.edit(identifier, lambda item: item.update(state=state, score={'value': value}, **extra))
            return identifier
        for index in range(7):
            put(f'Ready {index}', 'ready', value=index / 10)
        put('Crash', 'failed', kickoff={'error': 'Clone failed\nsecond line'})
        plan = put('Plan', 'plan-ready', kickoff={'branch': 'claude/inbox-plan'})
        put('Asks', 'needs-you', triage={'questions': ['Which screen?', 'Which build?']})
        put('Building', 'implementing', kickoff={'branch': 'claude/inbox-build', 'startedAt': '2026-12-18T08:00:00+00:00'})
        put('Gone', 'dismissed')
        store.edit_record('sources', lambda record: record.update(sentry={'ok': False, 'error': 'HTTPError: 401'}, superwhisper={'ok': True}))
        status, summary = self.call('/api/summary')
        self.assertEqual(status, 200)
        groups = {group['key']: group for group in summary['groups']}
        self.assertEqual([group['key'] for group in summary['groups']], ['needs-you', 'review', 'working', 'ready'])
        self.assertEqual([item['title'] for item in groups['needs-you']['items']], ['Plan', 'Asks', 'Crash'])
        self.assertEqual([item['detail'] for item in groups['needs-you']['items']], ['claude/inbox-plan', '2 questions', 'Clone failed'])
        self.assertEqual(groups['needs-you']['items'][0]['id'], plan)
        self.assertEqual(groups['working']['items'][0]['since'], '2026-12-18T08:00:00+00:00')
        self.assertEqual(groups['ready']['count'], 7)
        self.assertEqual([item['title'] for item in groups['ready']['items']], [f'Ready {index}' for index in (6, 5, 4, 3, 2)])
        self.assertEqual(summary['sourceErrors'], [{'name': 'sentry', 'error': 'HTTPError: 401'}])
        self.assertEqual(self.call('/api/summary', token='wrong')[0], 401)

    def test_summary_breaks_score_ties_like_the_page_and_counts_only_subtasks_left_to_start(self):
        store = server.Handler.inbox.store
        def put(title, state, value, updated, **extra):
            identifier = self.call('/api/items', {'title': title})[1]['id']
            item = {**store.get(identifier), 'state': state, 'score': {'value': value}, 'updatedAt': updated, **extra}
            write_json(store.path(identifier), item)
            return identifier
        for index in range(6):
            put(f'Tied {index}', 'ready', 0.6, f'2026-12-18T08:0{index}:00+00:00')
        put('Unscored', 'ready', None, '2026-12-18T09:00:00+00:00')
        child = put('Backup codes', 'planning', 0.6, '2026-12-18T08:00:00+00:00')
        subtasks = [{'title': 'Backup codes', 'item': child}, {'title': 'Agents'}, {'title': 'Limits', 'item': 'gone00000000'}]
        put('KMS upgrade', 'split', 0.6, '2026-12-18T08:00:00+00:00', triage={'subtasks': subtasks})
        put('All started', 'split', 0.6, '2026-12-18T07:00:00+00:00', triage={'subtasks': [{'title': 'Only', 'item': child}]})
        groups = {group['key']: group for group in self.call('/api/summary')[1]['groups']}
        self.assertEqual([item['title'] for item in groups['ready']['items']], [f'Tied {index}' for index in (5, 4, 3, 2, 1)])
        self.assertEqual([item['detail'] for item in groups['needs-you']['items']], ['2 subtasks to start', 'Every subtask started'])


if __name__ == '__main__':
    unittest.main()
