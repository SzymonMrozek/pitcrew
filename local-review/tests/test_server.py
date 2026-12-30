"""Tests use throwaway Git repositories and never merge the real project."""
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import shutil
import secrets
import shlex
import signal
import socket
import ssl
import struct
import time
import threading
import unittest
import urllib.request
import urllib.error
from contextlib import redirect_stderr
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

TOOL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL))
from agent import (STOP_NOTICES, StalledMerge, deliver, deliver_restart, deliver_review, hold_turn_for_older_execution,
                   require_codex_queue, unfinished_merge)  # noqa: E402
import connector_gate  # noqa: E402
import restart_hook  # noqa: E402

spec = importlib.util.spec_from_file_location('review_server', TOOL / 'server.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
parent_agent_impl = m.parent_agent


def run_launcher(args, store, timeout=30):
    """Run the launcher; on a hang, dump launcher and server stacks so CI shows where it waits."""
    import signal
    env = {**os.environ, 'PYTHONFAULTHANDLER': '1'}
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        servers = [int(line.split()[0]) for line in subprocess.run(['ps', '-ax', '-o', 'pid,command'], capture_output=True, text=True).stdout.splitlines()
                   if '--serve' in line and 'server.py' in line]
        for pid in (process.pid, *servers):
            if pid:
                try:
                    os.kill(pid, signal.SIGABRT)
                except OSError:
                    pass
        stdout, stderr = process.communicate()
        time.sleep(1)
        log = (store / 'shared-server.log').read_text() if (store / 'shared-server.log').exists() else ''
        ps = subprocess.run(['ps', '-ax', '-o', 'pid,ppid,stat,etime,command'], capture_output=True, text=True).stdout
        raise AssertionError(f'Launcher hung.\nstdout:\n{stdout}\nstderr:\n{stderr}\nserver log:\n{log}\n'
                             f'metadata: {read_json_safely(store / "shared-server.json")}\nprocesses:\n'
                             + '\n'.join(line for line in ps.splitlines() if 'python' in line or 'git' in line))
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def movie(seconds, long=False, timescale=600):
    """A minimal finished QuickTime file: ftyp, media data and a movie header with the given duration."""
    if long:
        header = b'\1\0\0\0' + bytes(16) + struct.pack('>IQ', timescale, round(seconds * timescale))
    else:
        header = bytes(12) + struct.pack('>II', timescale, round(seconds * timescale))
    mvhd = struct.pack('>I4s', 8 + len(header) + 80, b'mvhd') + header + bytes(80)
    return (struct.pack('>I4s', 16, b'ftyp') + b'qt  ' + bytes(4) + struct.pack('>I4s', 12, b'mdat') + bytes(4)
            + struct.pack('>I4s', 8 + len(mvhd), b'moov') + mvhd)


# Stands in for `simctl io recordVideo`: announces the recording and writes the movie only when interrupted.
FAKE_RECORDER = '''
import signal, sys, time
def stop(*_):
    sys.stderr.write('Recording completed. Writing to disk.\\n')
    open(sys.argv[-1], 'wb').write(MOVIE)
    sys.exit(0)
signal.signal(signal.SIGINT, stop)
sys.stderr.write('Recording started\\n')
sys.stderr.flush()
while True:
    time.sleep(.05)
'''.replace('MOVIE', repr(movie(4.25)))


def read_json_safely(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def as_gated_run(fake):
    """Claude deliveries go through connector_gate.run_to_end; this hands a subprocess.run-style fake the command, prompt
    and log that run gets."""
    def run(command, *, cwd, env, prompt, log_path, seen_path, wanted=None, interrupt=None, fresh_log=True):
        assert Path(seen_path).name == 'claude-connectors.json'
        with open(log_path, 'w' if fresh_log else 'a') as log:
            return fake(command, cwd=cwd, env=env, input=prompt, stdout=log).returncode
    return run


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init', '-b', 'main')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'user.name', 'Test')
        self.write('Interactor.swift', 'let value = 1\n')
        self.git('add', '.')
        self.git('commit', '-m', 'feat(test): initial')
        self.git('checkout', '-b', 'feature')
        self.write('Interactor.swift', 'let value = 2\n')
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop('JEV_API_KEY', None)
        for name in ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'LOCAL_REVIEW_HANDOFF', 'LOCAL_REVIEW_CONFIG'):
            os.environ.pop(name, None)
        homes = tempfile.TemporaryDirectory()
        self.addCleanup(homes.cleanup)
        self.homes = Path(homes.name)
        os.environ.update(CODEX_THREAD_ID='original-codex-chat', CODEX_CLI_PATH='/fake/codex',
                          CODEX_HOME=str(self.homes / 'codex'), CLAUDE_CONFIG_DIR=str(self.homes / 'claude'))
        ancestry = patch.object(m, 'parent_agent', return_value=None)
        ancestry.start()
        self.addCleanup(ancestry.stop)
        self.addCleanup(self.env.stop)
        probe = patch('agent.require_codex_queue')
        probe.start()
        self.addCleanup(probe.stop)
        self.review = m.Review(self.root, 'main')
        self.review.record_agent()
        self.notifier = patch.object(m.Review, 'notify_merge_request')
        self.notify = self.notifier.start()
        self.addCleanup(self.notifier.stop)

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def test_capture_includes_committed_staged_unstaged_untracked_deleted_and_modes(self):
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): committed')
        self.write('Interactor.swift', 'let value = 3\n')
        self.git('add', '.')
        self.write('Interactor.swift', 'let value = 4\n')
        self.write('new.txt', 'untracked\n')
        self.review.refresh()
        self.assertEqual(len(self.review.files), 2)
        self.assertIn('let value = 4', self.review.files[0]['patch'])
        self.assertIn('let value = 1', self.review.files[0]['patch'])
        self.assertNotIn('let value = 3', self.review.files[0]['patch'])
        original = self.review.revision
        self.git('add', '--all')
        self.review.refresh()
        self.assertEqual(self.review.revision, original, 'Staging alone must not invalidate content approval')
        (self.root / 'Interactor.swift').chmod(0o755)
        self.review.refresh()
        self.assertNotEqual(self.review.revision, original)
        (self.root / 'Interactor.swift').unlink()
        self.review.refresh()
        self.assertEqual(self.review.files[0]['status'], 'D')

    def test_diff_has_correct_side_line_numbers(self):
        rows = m.diff_rows('a\nb\nc\n', 'a\nB\nc\nd\n')
        removed = next(row for row in rows if row['type'] == 'delete')
        added = next(row for row in rows if row['type'] == 'add')
        self.assertEqual((removed['old'], removed['new']), (2, None))
        self.assertEqual((added['old'], added['new']), (None, 2))
        self.assertEqual(rows[-1]['new'], 4)
        self.assertEqual(m.diff_rows('', 'first\n')[-1]['new'], 1)
        self.assertIn('newline', m.diff_rows('a', 'a\n')[0]['text'])

    def test_branch_start_survives_rebase_reflog_expiry_and_restart(self):
        start = self.git('rev-parse', 'main')
        self.assertEqual(self.review.state()['branchStart'], start)
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): feature')
        self.git('checkout', 'main')
        self.write('Upstream.swift', 'upstream\n')
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): upstream')
        self.git('checkout', 'feature')
        self.git('rebase', 'main')
        self.git('reflog', 'expire', '--expire=now', '--all')
        self.write('Untracked.swift', 'new\n')
        self.review.refresh()
        self.assertEqual(self.review.state()['branchStart'], start)
        self.assertEqual(self.git('rev-parse', f'refs/local-review/{self.review.session_id}/branch-start'), start)
        files, blobs, _, base = self.review.view('branch-start')
        self.assertEqual(base, start)
        self.assertEqual({f['path'] for f in files}, {'Interactor.swift', 'Upstream.swift', 'Untracked.swift'})
        file = next(f for f in files if f['path'] == 'Interactor.swift')
        self.assertEqual(blobs[file['id']], {'old': b'let value = 1\n', 'new': b'let value = 2\n'})
        self.assertNotIn('Upstream.swift', {f['path'] for f in self.review.files})
        self.review.record_review_time('a' * 36, 'branch-start', 1000)
        m.register_review(self.review)
        self.git('checkout', 'main')
        restarted = m.ReviewRegistry(self.review.store).get(self.review.session_id)
        self.assertEqual({f['path'] for f in restarted.view('branch-start')[0]}, {f['path'] for f in files})

    def test_latest_target_compares_directly_with_current_local_tip(self):
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): feature')
        self.git('checkout', 'main')
        self.write('Upstream.swift', 'upstream\n')
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): upstream')
        self.git('checkout', 'feature')
        self.review.refresh()
        approval = self.review.approval_revision()
        state = self.review.state('target')
        self.assertEqual(state['base'], self.git('rev-parse', 'main'))
        self.assertEqual({f['path']: f['status'] for f in state['files']}, {'Interactor.swift': 'M', 'Upstream.swift': 'D'})
        self.assertEqual(state['merge']['revision'], approval)
        self.assertEqual({f['path'] for f in self.review.view('full')[0]}, {'Interactor.swift'})
        self.git('update-ref', 'refs/heads/main', self.git('rev-parse', 'feature'))
        self.review.refresh()
        self.assertEqual(self.review.state('target')['files'], [])
        self.review.record_review_time('a' * 36, 'target', 1000)

    def test_missing_creation_history_never_guesses_a_branch_start(self):
        self.review.session.pop('branchStart')
        self.review.save_session('branchStart')
        self.git('reflog', 'expire', '--expire=now', 'refs/heads/feature')
        restarted = m.Review(self.root, 'main')
        self.assertIsNone(restarted.state()['branchStart'])
        with self.assertRaisesRegex(ValueError, 'creation commit is unavailable'):
            restarted.view('branch-start')
        self.assertTrue(restarted.view('target')[0])
        for reserved in ('full', 'thread', 'target', 'branch-start'):
            with self.assertRaises(ValueError):
                restarted.begin_iteration(reserved, 'Reserved scope')

    def test_filters_keep_snapshots_visible_under_tests(self):
        self.assertEqual(m.category('Modules/Tests/__Snapshots__/a.tests/image.png'), 'snapshot')
        self.assertEqual(m.category('__Snapshots__/root.dark.PNG'), 'snapshot')
        asset = 'Services/Auth/Assets.xcassets/Hero.imageset/hero.dark.png'
        self.assertEqual(m.category(asset), 'image')
        self.assertEqual(m.fallback_score(asset), 40)
        text_snapshot = 'Auth/AuthTests/__Snapshots__/example.txt'
        self.assertEqual(m.category(text_snapshot), 'snapshot')
        self.assertEqual(m.fallback_score(text_snapshot), 40)
        self.assertEqual(m.category('Assets.xcassets/Group/Contents.json'), 'asset-metadata')
        self.assertEqual(m.category('Assets.xcassets/Group/Brand.colorset/Contents.json'), 'code')
        self.assertEqual(m.category('Assets.xcassets/Data.dataset/Contents.json'), 'code')
        self.assertEqual(m.category('Modules/Sources/X.tests.swift'), 'test')
        self.assertEqual(m.category('Resources/en.lproj/Localizable.strings'), 'localization')
        self.assertEqual(m.category('Sources/Generated/Strings.swift'), 'localization')
        self.assertEqual(m.category('Views/Thing.swift'), 'view')
        self.assertEqual(m.category('Modules/X/Views/Thing.swift'), 'view')
        self.assertEqual(m.category('Modules/Scenes/Accounts/Implementation/Sources/L10n.swift'), 'localization')
        self.assertEqual(m.category('Modules/Models/Asset/Project.swift'), 'manifest')
        self.assertEqual(m.category('Project.swift'), 'manifest')
        self.assertEqual(m.category('Sources/ProjectSettings.swift'), 'code')
        self.assertTrue(m.DEFAULTS['hideManifests'])

    def test_comments_and_asset_metadata_keep_low_scores_even_with_priority_and_jev_cache(self):
        self.git('restore', 'Interactor.swift')
        self.write('.config/local-review.toml', "[[priority]]\npattern = '/Interface/'\n")
        interface = 'Scenes/Interface/Accounts.swift'
        metadata = 'Models/Assets.xcassets/Avatar.imageset/Contents.json'
        old = '/// Coordinates account actions.\nprotocol Accounts {}\n'
        self.write(interface, old)
        self.git('add', interface, '.config/local-review.toml')
        self.git('commit', '-m', 'Add interface')
        self.git('branch', '-f', 'main', 'HEAD')
        self.write(interface, 'protocol Accounts {}\n')
        self.write(metadata, '{"images": []}\n')
        self.review.refresh()
        files = {f['path']: f for f in self.review.files}
        for path in (interface, metadata):
            self.review.cache[self.review.score_key(files[path])] = {'score': 95}
        self.review.apply_scores()
        self.assertEqual([(f['score'], f['scorer']) for f in files.values()], [(10, 'Fallback'), (10, 'Fallback')])
        self.review.update_settings({'rubric': 'Prioritize user-visible behavior'})
        self.assertEqual([(f['score'], f['scorer']) for f in self.review.files], [(10, 'Fallback'), (10, 'Fallback')])
        self.review.cache.clear()
        with patch.dict(os.environ, {'JEV_API_KEY': 'test'}), patch.object(m.urllib.request, 'urlopen') as urlopen:
            self.review.rank()
        urlopen.assert_not_called()
        self.write(interface, 'protocol Accounts { func refresh() }\n')
        self.review.refresh()
        file = next(f for f in self.review.files if f['path'] == interface)
        self.assertEqual((file['score'], file['priority']), (m.PRIORITY_SCORE, 'Prioritized path'))

    def test_swift_literals_and_directives_are_not_plain_comments(self):
        examples = [
            ('let example = """\n// before\n"""\n', 'let example = """\n// after\n"""\n'),
            ('let example = #/\n// before\n/#\n', 'let example = #/\n// after\n/#\n'),
            ('// swiftlint:disable all\nlet count = 1\n', 'let count = 1\n'),
            ('// swift-format-ignore-file\nlet count = 1\n', 'let count = 1\n'),
            ('/*\n// end */\nlet count = 1\n', '/*\n// still open\nlet count = 1\n'),
        ]
        for old, new in examples:
            with self.subTest(old=old):
                self.assertFalse(m.swift_comment_only('Example.swift', old.encode(), new.encode(), m.diff_rows(old, new)))

    def test_generated_protobuf_code_is_hidden_and_ranked_lowest(self):
        for path in ('Modules/Models/Proto/Sources/Generated/user/v2/user.pb.swift', 'Sources/Generated/api.grpc.swift',
                     'api/user.pb.go', 'api/user_grpc.pb.go', 'service/user_pb2.py', 'web/user_pb.d.ts'):
            self.assertEqual(m.category(path), 'generated', path)
            self.assertEqual(m.fallback_score(path), 10, path)
        self.assertEqual(m.category('Sources/ProtobufMapping.swift'), 'code')
        self.assertTrue(m.DEFAULTS['hideGenerated'])
        with self.assertRaises(ValueError):
            self.review.update_settings({'hideGenerated': 'yes'})
        self.write('Sources/user.pb.swift', 'struct User {}\n')
        self.review.refresh()
        file = next(f for f in self.review.files if f['path'] == 'Sources/user.pb.swift')
        self.assertEqual(file['kind'], 'generated')
        with patch.dict(os.environ, {'JEV_API_KEY': 'test'}), patch.object(m.urllib.request, 'urlopen') as urlopen:
            self.review.files = [file]
            self.review.rank()
        urlopen.assert_not_called()
        self.assertEqual((self.review.ranking['fallbacks'], file['scorer']), (0, 'Fallback'))

    def test_queue_snapshot_matches_a_live_submodule_pin_and_rejects_dirty_execution(self):
        dependency = self.root / 'Tools/Dependency'
        dependency.mkdir(parents=True)
        self.git('-C', str(dependency), 'init', '-b', 'main')
        self.git('-C', str(dependency), 'config', 'user.name', 'Test')
        self.git('-C', str(dependency), 'config', 'user.email', 'test@example.com')
        self.write('Tools/Dependency/version.txt', 'one\n')
        self.git('-C', str(dependency), 'add', '.')
        self.git('-C', str(dependency), 'commit', '-m', 'feat(test): first release')
        first = self.git('-C', str(dependency), 'rev-parse', 'HEAD')
        self.git('update-index', '--add', '--cacheinfo', f'160000,{first},Tools/Dependency')
        self.git('commit', '-m', 'chore(test): pin first release')
        self.git('update-ref', 'refs/heads/main', 'HEAD')
        self.write('Tools/Dependency/version.txt', 'two\n')
        self.git('-C', str(dependency), 'commit', '-am', 'feat(test): second release')
        second = self.git('-C', str(dependency), 'rev-parse', 'HEAD')
        self.review.refresh()
        self.assertIsNone(self.review.state()['mergeBlocker'])
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        live = next(file for file in self.review.files if file['path'] == 'Tools/Dependency')
        captured = self.review.capture(before=request['snapshotBase'], after=request['snapshotCommit'])
        saved = next(file for file in captured[3] if file['path'] == 'Tools/Dependency')
        self.assertEqual(live['fingerprint'], saved['fingerprint'])
        self.assertEqual(self.review.blobs[live['id']]['new'], (second + '\n').encode())
        self.assertEqual(captured[4][saved['id']]['new'], (second + '\n').encode())
        self.assertEqual(self.git('rev-parse', request['snapshotRef'] + ':Tools/Dependency'), second)
        self.write('Tools/Dependency/version.txt', 'uncommitted\n')
        self.review.refresh()
        self.assertEqual(self.review.state()['mergeBlocker'], 'A merge is already requested.')
        with self.assertRaisesRegex(ValueError, 'uncommitted submodule'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        with self.assertRaisesRegex(ValueError, 'uncommitted submodule'):
            self.review.start_merge(self.review.revision, 'fix(test): pin dependency', 'Keep dirty submodules out.')

    def test_saved_trees_with_submodule_commits_are_readable(self):
        # The superproject never has the submodule's commit objects; only the gitlink.
        old_link, new_link = '1' * 40, '2' * 40
        self.git('checkout', 'main')
        self.git('update-index', '--add', '--cacheinfo', f'160000,{old_link},vendor/tool')
        self.git('commit', '-m', 'chore(test): add submodule')
        base = self.git('rev-parse', 'HEAD')
        self.git('update-index', '--cacheinfo', f'160000,{new_link},vendor/tool')
        self.git('commit', '-m', 'chore(test): bump submodule')
        _, _, _, files, blobs, _ = self.review.capture(base, self.git('rev-parse', 'HEAD'))
        link = next(f for f in files if f['path'] == 'vendor/tool')
        blobs = blobs[link['id']]
        self.assertEqual((blobs['old'].strip(), blobs['new'].strip()), (old_link.encode(), new_link.encode()))

    def test_priority_paths_keep_high_priority_over_evaluated_scores(self):
        interface = 'Modules/Scenes/Accounts/Interface/Sources/AccountsInterface.swift'
        self.assertEqual(m.fallback_score(interface), 60, 'Nothing is prioritized without configuration')
        self.write('.config/local-review.toml', "[[priority]]\npattern = '^Modules/[^/]+/[^/]+/Interface/'\nlabel = 'Interface target'\n")
        config = m.load_config(self.root)
        self.assertEqual(m.fallback_score(interface, config), m.PRIORITY_SCORE)
        self.assertEqual(m.fallback_score('Modules/Scenes/Accounts/Interface/Tests/AccountsTests.swift', config), 10)
        self.assertEqual(m.fallback_score('Modules/Scenes/Accounts/Implementation/Sources/Thing.swift', config), 60)
        self.write(interface, 'public protocol Accounts {}\n')
        self.write('Sources/AuthService.swift', 'let auth = 1\n')
        self.review.refresh()
        file = next(f for f in self.review.files if f['path'] == interface)
        self.review.cache[self.review.score_key(file)] = {'score': 12, 'signals': {'business': 12, 'performance': 0, 'ui': 0}}
        self.review.apply_scores()
        self.assertEqual((file['score'], file['scorer'], file['priority']), (m.PRIORITY_SCORE, 'Jev', 'Interface target'))
        self.assertEqual(self.review.files[0]['path'], interface)
        self.assertNotIn('priority', next(f for f in self.review.files if f['path'] == 'Sources/AuthService.swift'))

    def test_data_models_keep_high_priority_over_evaluated_scores(self):
        model = 'Modules/Scenes/Portfolio/Implementation/Sources/Scenes/PortfolioDashboard/PortfolioDashboardContent.swift'
        for path in (model, 'Modules/Models/UserPortfolio/Sources/UserPortfolio.swift', 'Sources/AccountState.swift', 'app/models/user.py'):
            self.assertEqual(m.priority(path), ('Data model', m.MODEL_SCORE), path)
            self.assertEqual(m.fallback_score(path), m.MODEL_SCORE, path)
        for path in ('Sources/ContentView.swift', 'Modules/Models/Proto/Sources/user.pb.swift', 'Modules/Models/Asset/Tests/AssetTests.swift',
                     'Sources/ContentLoader.swift'):
            self.assertIsNone(m.priority(path), path)
        self.write('.config/local-review.toml', "[[priority]]\npattern = '/Interface/'\nlabel = 'Interface target'\n")
        self.assertEqual(m.priority('Modules/Accounts/Interface/AccountState.swift', m.load_config(self.root)), ('Interface target', m.PRIORITY_SCORE))
        self.write('.config/local-review.toml', "[files]\nmodel = []\n")
        self.assertIsNone(m.priority(model, m.load_config(self.root)))
        (self.root / '.config/local-review.toml').unlink()
        self.write(model, 'struct PortfolioDashboardContent {}\n')
        self.review.refresh()
        file = next(f for f in self.review.files if f['path'] == model)
        self.review.cache[self.review.score_key(file)] = {'score': 20, 'signals': {'business': 20, 'performance': 0, 'ui': 0}}
        self.review.apply_scores()
        self.assertEqual((file['score'], file['scorer'], file['priority']), (m.MODEL_SCORE, 'Jev', 'Data model'))
        self.review.cache[self.review.score_key(file)] = {'score': 92, 'signals': {'business': 92, 'performance': 0, 'ui': 0}}
        self.review.apply_scores()
        self.assertEqual(file['score'], 92, 'A higher evaluated score is kept')

    def test_configuration_overrides_defaults_and_rejects_unknown_settings(self):
        self.write('.config/local-review.toml', "name = 'team-review'\ntitle = 'Team'\nlauncher = 'make review --'\n"
                   "[files]\nmanifest = ['(^|/)BUILD$']\n[[modules]]\npattern = '^Packages/(?<name>[^/]+)/'\n"
                   "[merge]\ncommand = ['git', 'merge', '{target}']\n")
        config = m.load_config(self.root)
        self.assertEqual(m.category('Sources/BUILD', config), 'manifest')
        self.assertEqual(m.category('Project.swift', config), 'code')
        self.assertEqual(config['files']['test'], m.CONFIG['files']['test'], 'Unset keys keep their defaults')
        review = m.Review(self.root, 'main')
        self.assertEqual(review.store, Path(self.git('rev-parse', '--path-format=absolute', '--git-common-dir')) / 'team-review')
        self.assertEqual(review.state()['tool'], {'title': 'Team', 'launcher': 'make review --', 'modules': ['^Packages/(?<name>[^/]+)/']})
        review.snapshot('probe')
        self.assertTrue(self.git('rev-parse', f'refs/team-review/{review.session_id}/probe'))
        self.assertEqual(m.env_prefix(config['name']), 'TEAM_REVIEW')
        with patch.dict(os.environ, {'LOCAL_REVIEW_CONFIG': str(TOOL / 'examples/local-review.toml')}):
            example = m.load_config(self.root)
        self.assertEqual((example['title'], example['merge']['checks'][0]['command']), ('MyApp', ['mise', 'run', 'app:run:worktree']))
        self.assertEqual(example['demos']['paths'], ['^(App|Modules)/'])
        for invalid in ("unknown = 1\n", "[merge]\nunknown = 1\n", "name = 'Bad Name'\n", "[files]\nview = ['(']\n", "name = \n",
                        "[demos]\npaths = ['(']\n", "[demos]\nunknown = 1\n"):
            self.write('.config/local-review.toml', invalid)
            with self.assertRaises((ValueError, m.re.error)):
                m.load_config(self.root, strict=True)

    def test_builds_that_do_not_own_the_configuration_skip_settings_they_do_not_know(self):
        self.write('.config/local-review.toml', "title = 'Team'\nfuture = 1\n[merge]\ninstructions = 'Rebase first.'\nlater = 1\n"
                   "[launch]\ncommand = ['run']\n")
        with self.assertRaisesRegex(ValueError, "Unknown setting 'future', 'merge.later', 'launch'"):
            m.load_config(self.root, strict=True)
        with patch.object(m, 'ASSETS', self.root.resolve() / 'Tools/review'):
            self.assertTrue(m.owns_config(self.root), 'The checked-out tool owns its repository configuration')
            with self.assertRaisesRegex(ValueError, 'Unknown setting'):
                m.load_config(self.root)
        with patch.object(m, 'ASSETS', self.root.resolve() / '.git/local-review/runtime/v1'):
            self.assertFalse(m.owns_config(self.root), 'Merge workers run a copy stored in the Git common directory')
        self.assertFalse(m.owns_config(self.root), 'A shared server launched from another worktree')
        with patch('sys.stderr', new=io.StringIO()) as stderr:
            config = m.load_config(self.root)
            m.Review(self.root, 'main').refresh()
        self.assertEqual((config['title'], config['merge']['instructions']), ('Team', 'Rebase first.'), 'Known settings still apply')
        self.assertNotIn('future', config)
        self.assertNotIn('later', config['merge'])
        self.assertEqual(stderr.getvalue().count('Ignoring settings'), 1, 'Each refresh rereads the file; the warning appears once')
        self.assertIn('future, merge.later, launch', stderr.getvalue())
        self.write('.config/local-review.toml', "merge = 'wt merge'\n")
        with self.assertRaisesRegex(ValueError, r'\[merge\] .* must be a table'):
            m.load_config(self.root)

    def test_settings_and_viewed_state_persist_and_revision_changes(self):
        self.review.update_settings({**m.DEFAULTS, 'exclude': ['*/Generated/*'], 'imageScale': 60})
        file = self.review.files[0]
        self.review.session['viewed'][file['id']] = file['fingerprint']
        self.review.save_session()
        second = m.Review(self.root, 'main')
        self.assertEqual(second.settings['imageScale'], 60)
        self.assertEqual(second.session['viewed'][file['id']], file['fingerprint'])
        self.write('Interactor.swift', 'changed\n')
        second.refresh()
        self.assertNotEqual(second.files[0]['fingerprint'], second.session['viewed'][file['id']])

    def test_feedback_is_shared_and_survives_worktree_removal(self):
        worktree = self.root / 'temporary-review'
        self.git('worktree', 'add', '-b', 'feedback-branch', str(worktree))
        (worktree / 'Interactor.swift').write_text('let value = 7\n')
        review = m.Review(worktree, 'main', auto_rank=False)
        file = review.files[0]
        inbox = review.save_feedback('  Make snapshot review faster  ', file['id'])
        directory = Path(inbox['directory'])
        self.assertFalse(directory.is_relative_to(worktree))
        self.assertEqual(inbox['entries'][0]['path'], 'Interactor.swift')
        self.git('worktree', 'remove', '--force', str(worktree))
        second = m.Review(self.root, 'main', auto_rank=False)
        entries = second.feedback()['entries']
        self.assertEqual(entries[0]['text'], 'Make snapshot review faster')
        self.assertEqual(entries[0]['branch'], 'feedback-branch')
        second.save_feedback('Keep code scrolling too')
        self.assertEqual(len(review.feedback()['entries']), 2)
        for text in ('', '  ', 7, 'a' * 10001):
            with self.assertRaises(ValueError):
                second.save_feedback(text)
        with self.assertRaisesRegex(ValueError, 'Invalid feedback file'):
            second.save_feedback('Invalid context', '../../outside')

    def test_tool_feedback_keeps_page_context_and_lists_the_latest(self):
        context = {'tab': 'Changes', 'dialog': None, 'componentPath': ['Header', 'Button "Refresh"'], 'selector': 'header > button#refresh'}
        self.review.save_feedback('Older note')
        entry = self.review.save_feedback('Refresh is too far away', context=context)['entries'][0]
        self.assertEqual(entry['context'], context)
        self.assertEqual(entry['release'], m.RELEASE)
        report = m.feedback_report(entry)
        self.assertIn('Where: Changes › Header › Button "Refresh"', report)
        self.assertIn('"selector": "header > button#refresh"', report)
        self.assertNotIn('Where:', m.feedback_report(self.review.feedback()['entries'][1]))
        self.review.save_feedback('Non-ASCII page text fits', context={'html': '語' * 5000})
        about = {**context, 'subject': 'content', 'content': {'source': 'agent-summary', 'field': 'changes[1]', 'quote': 'Adds a cursor'}}
        note = self.review.save_feedback('Too much detail for a summary', context=about)['entries'][0]
        self.assertIn('About: content', m.feedback_report(note))
        self.assertIn('Content: agent-summary changes[1]: Adds a cursor', m.feedback_report(note))
        self.assertIn('About: interface', report)
        for bad in ('text', ['list'], {'html': 'x' * m.FEEDBACK_CONTEXT_LIMIT}, {'componentPath': 1}, {'componentPath': [1]}, {'tab': 3}, {'dialog': []}, {'subject': 'other'}, {'content': 'text'}, {'content': {'source': 'agent-summary'}}):
            with self.assertRaisesRegex(ValueError, 'Invalid feedback context'):
                self.review.save_feedback('Bad context', context=bad)

    def test_tool_feedback_accepts_stale_optional_file_context(self):
        file_id = self.review.files[0]['id']
        self.git('checkout', '--', 'Interactor.swift')
        self.review.refresh()
        entry = self.review.save_feedback('Keep my feedback even after the file disappears', file_id)['entries'][0]
        self.assertIsNone(entry['path'])
        self.assertEqual(entry['text'], 'Keep my feedback even after the file disappears')

    def test_thread_scope_excludes_dependencies_including_same_file_between_interactions(self):
        self.write('Dependency.swift', 'imported dependency\n')
        self.write('Interactor.swift', 'dependency before\n' + '\n'.join(f'line {n}' for n in range(20)) + '\nthread before\n')
        self.review.refresh()
        self.review.begin_iteration('first', 'First edit')
        self.write('Interactor.swift', (self.root / 'Interactor.swift').read_text().replace('thread before', 'thread after'))
        self.review.finish_iteration('first', 'First done', 'fix(test): first', 'First interaction')
        self.write('Interactor.swift', (self.root / 'Interactor.swift').read_text().replace('dependency before', 'dependency after'))
        self.write('OtherDependency.swift', 'another imported dependency\n')
        self.review.refresh()
        self.review.begin_iteration('second', 'Second edit')
        self.write('Own.swift', 'own file\n')
        self.review.refresh()
        files, blobs, _, _ = self.review.view('thread')
        self.assertEqual({f['path'] for f in files}, {'Interactor.swift', 'Own.swift'})
        file = next(f for f in files if f['path'] == 'Interactor.swift')
        self.assertTrue(blobs[file['id']]['old'].startswith(b'dependency after'))
        self.assertTrue(blobs[file['id']]['new'].startswith(b'dependency after'))
        self.assertIn('-thread before', file['patch'])
        self.assertIn('+thread after', file['patch'])
        self.assertEqual({f['path'] for f in self.review.files}, {'Interactor.swift', 'Own.swift', 'Dependency.swift', 'OtherDependency.swift'})
        self.assertEqual(self.git('diff', '--cached'), '')
        self.review.record_review_time('a' * 36, 'thread', 1000)
        self.assertEqual(self.review.review_time()['byScope']['thread'], 1000)

    def test_thread_scope_rejects_missing_or_ambiguous_history(self):
        with self.assertRaisesRegex(ValueError, 'no recorded interaction baseline'):
            self.review.view('thread')
        self.review.begin_iteration('first', 'Change value')
        self.write('Interactor.swift', 'let value = 3\n')
        self.review.finish_iteration('first', 'Done', 'fix(test): change', 'Change value')
        self.write('Interactor.swift', 'overlapping external update\n')
        self.review.refresh()
        with self.assertRaisesRegex(ValueError, 'Cannot isolate'):
            self.review.view('thread')
        self.review.save_feedback('Tool feedback still works when isolation fails', iteration='thread')

    def test_thread_scope_uses_chat_identity_on_a_reused_branch(self):
        self.review.begin_iteration('first', 'First chat edit')
        self.write('First.swift', 'first chat\n')
        self.review.finish_iteration('first', 'Done', 'fix(test): first', 'First chat change')
        os.environ['CODEX_THREAD_ID'] = 'another-chat'
        self.review.refresh()
        self.review.begin_iteration('second', 'Second chat edit')
        self.write('Second.swift', 'second chat\n')
        self.review.refresh()
        self.assertEqual([f['path'] for f in self.review.view('thread')[0]], ['Second.swift'])

    def change_summary(self, **overrides):
        return {'headline': 'Reorder retries a failed `OrderService` call once', 'changes': [
            {'kind': 'fixed', 'text': 'A failed reorder retries once before showing an error', 'files': ['Interactor.swift']}], **overrides}

    def test_finish_iteration_keeps_the_agents_change_summary_for_the_branch_and_the_interaction(self):
        self.review.begin_iteration('first', 'Retry reorders')
        self.write('Interactor.swift', 'let value = 3\n')
        design = {'title': 'Reproduction path', 'nodes': [{'id': 'interactor', 'label': 'ReorderInteractor', 'status': 'changed', 'file': 'Interactor.swift'},
                            {'id': 'service', 'label': 'OrderService', 'kind': 'protocol'}],
                  'edges': [{'from': 'interactor', 'to': 'service', 'label': 'retries', 'status': 'added'}]}
        self.review.finish_iteration('first', 'Done', 'fix(test): retry', 'Retry reorders. Tests pass.', self.change_summary(design=design, focus=['Retry count is fixed at one']))
        summary = self.review.summary()['summary']
        self.assertEqual(summary['iteration'], 'first')
        self.assertEqual(summary['design']['title'], 'Reproduction path')
        self.assertEqual(summary['design']['nodes'][1], {'id': 'service', 'label': 'OrderService', 'kind': 'protocol', 'status': 'unchanged'})
        self.assertEqual(summary['design']['edges'], [{'from': 'interactor', 'to': 'service', 'status': 'added', 'label': 'retries'}])
        self.review.begin_iteration('second', 'Polish')
        self.write('Interactor.swift', 'let value = 4\n')
        self.review.finish_iteration('second', 'Done', 'fix(test): retry', 'Retry reorders. Tests pass.', self.change_summary(headline='Reorder retries once, then shows the error'))
        self.assertEqual(self.review.summary()['summary']['headline'], 'Reorder retries once, then shows the error')
        self.assertEqual(self.review.summary('first')['summary']['headline'], 'Reorder retries a failed `OrderService` call once')
        self.review.begin_iteration('third', 'No summary this time')
        self.review.finish_iteration('third', 'Done', 'fix(test): retry', 'Retry reorders. Tests pass.')
        self.assertEqual(self.review.summary()['summary']['iteration'], 'second', 'An interaction without a summary keeps the latest one')
        self.assertIsNone(self.review.summary('third')['summary'])
        self.assertIsNone(self.review.summary()['moduleGraph'], 'No module graph without configuration')

    def test_change_summaries_stay_short_factual_and_drawable(self):
        valid = self.change_summary()
        self.assertEqual(m.validate_change_summary(valid)['changes'][0]['kind'], 'fixed')
        invalid = [
            ({**valid, 'headline': 'x' * 121}, 'headline must be one line'),
            ({**valid, 'headline': 'Two\nlines'}, 'headline must be one line'),
            ({**valid, 'headline': 'Seamlessly handle reorders'}, 'filler'),
            ({**valid, 'changes': [{**valid['changes'][0], 'text': 'A robust retry'}]}, 'filler'),
            ({**valid, 'changes': []}, 'changes must list 1 to 12'),
            ({**valid, 'changes': [{**valid['changes'][0], 'kind': 'improved'}]}, 'kind must be one of'),
            ({**valid, 'changes': [{**valid['changes'][0], 'why': 'because'}]}, 'unknown field why'),
            ({**valid, 'focus': ['a'] * 6}, 'focus must list at most 5'),
            ({**valid, 'design': {'nodes': [{'id': 'a'}]}}, 'design.nodes must list 2 to 20'),
            ({**valid, 'design': {'nodes': [{'id': 'a'}, {'id': 'a'}]}}, 'not unique'),
            ({**valid, 'design': {'nodes': [{'id': 'a'}, {'id': 'b', 'kind': 'class'}]}}, 'kind must be one of'),
            ({**valid, 'design': {'nodes': [{'id': 'a'}, {'id': 'b'}], 'edges': [{'from': 'a', 'to': 'c'}]}}, 'connect two design node ids'),
            ({**valid, 'design': {'nodes': [{'id': 'a'}, {'id': 'b'}], 'edges': [{'from': 'a', 'to': 'b', 'status': 'changed'}]}}, 'added, removed or unchanged'),
            ({**valid, 'extra': 1}, 'unknown field extra'),
            ({**valid, 'focus': ['A comprehensive check']}, 'filler'),
        ]
        for data, message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                m.validate_change_summary(data)
        domain = m.validate_change_summary({**valid, 'headline': 'Fix `RobustRetry` rounding in leverage selection',
                                            'design': {'nodes': [{'id': 'a', 'label': 'SeamlessScroller'}, {'id': 'b'}]}})
        self.assertEqual(domain['design']['nodes'][0]['label'], 'SeamlessScroller', 'Names in code and labels are not prose')
        self.review.begin_iteration('first', 'Change')
        with self.assertRaisesRegex(ValueError, 'filler'):
            self.review.finish_iteration('first', 'Done', 'fix(test): change', 'Change. Tests pass.', {**valid, 'headline': 'Seamless retries'})
        self.assertEqual(self.review.session['pendingIteration']['id'], 'first', 'A rejected summary leaves the interaction pending')

    def test_ledger_summaries_validate_rules_flows_code_refs_and_device_checks(self):
        ledger = {'headline': 'Reorder retries once', 'scope': {'asked': [{'text': 'Retry a failed reorder', 'files': ['Interactor.swift']}],
                                                                  'extra': [{'text': 'Retry count shown in the error'}], 'removed': []},
                  'rules': [{'when': 'The first call fails', 'then': 'Retry once', 'decidedBy': 'request', 'tests': ['retriesOnce']},
                            {'when': 'The retry fails', 'then': 'Show the error', 'decidedBy': 'agent'}],
                  'flows': [{'title': 'Reorder flow', 'mermaid': 'sequenceDiagram\n  View->>Interactor: reorder()'}],
                  'interface': [{'file': 'Interactor.swift', 'start': 1, 'end': 3}],
                  'snippets': [{'file': 'Interactor.swift', 'start': 2, 'end': 2, 'why': 'The only retry'}],
                  'device': [{'text': 'Error appears after the retry', 'demo': 'Reorder fails', 'at': 4.5}],
                  'rest': ['Analytics event `reorder_retry`'], 'since': 'Retries once instead of twice'}
        result = m.validate_change_summary(ledger)
        self.assertNotIn('changes', result, 'A ledger summary needs no change cards')
        self.assertEqual(result['scope'], {'asked': [{'text': 'Retry a failed reorder', 'files': ['Interactor.swift']}],
                                           'extra': [{'text': 'Retry count shown in the error', 'files': []}]})
        self.assertEqual(result['rules'][1], {'when': 'The retry fails', 'then': 'Show the error', 'decidedBy': 'agent', 'tests': []})
        self.assertEqual(result['interface'], [{'file': 'Interactor.swift', 'start': 1, 'end': 3, 'side': 'new'}])
        self.assertEqual(result['device'], [{'text': 'Error appears after the retry', 'demo': 'Reorder fails', 'at': 4.5}])
        invalid = [
            ({**ledger, 'scope': {'extra': [{'text': 'x'}]}}, 'scope.asked must list'),
            ({**ledger, 'scope': {'asked': [{'text': 'x'}], 'surprise': []}}, 'unknown field surprise'),
            ({**ledger, 'rules': [{'when': 'a', 'then': 'b', 'decidedBy': 'me'}]}, 'decidedBy must be one of'),
            ({**ledger, 'rules': [{'when': 'a', 'then': 'b', 'decidedBy': 'agent'}] * 9}, 'rules must list at most 8'),
            ({**ledger, 'flows': [{'title': 'x', 'mermaid': 'pie\n  "a": 1'}]}, 'must start with one of'),
            ({**ledger, 'flows': [{'title': 'x', 'mermaid': 'flowchart TD\n  a-->b\n  click a "https://example.com"'}]}, 'click handlers'),
            ({**ledger, 'flows': [{'title': 'x', 'mermaid': '%%{init: {"securityLevel": "loose"}}%%\nflowchart TD\n  a-->b'}]}, 'init directives'),
            ({**ledger, 'flows': [{'title': 'x', 'mermaid': 'sequenceDiagram\n  A->>B: guard; retry'}]}, 'line break'),
            ({**ledger, 'interface': [{'file': 'Interactor.swift', 'start': 5, 'end': 4}]}, 'start line and an end line'),
            ({**ledger, 'interface': [{'file': 'Interactor.swift', 'start': 1, 'end': 41}]}, 'spans 41 lines'),
            ({**ledger, 'snippets': [{'file': 'Interactor.swift', 'start': 1, 'end': 2}]}, 'why must be one line'),
            ({**ledger, 'device': [{'text': 'x', 'at': -1}]}, 'seconds into the demo'),
            ({**ledger, 'device': [{'text': 'x', 'at': float('inf')}]}, 'seconds into the demo'),
            ({**ledger, 'flows': [{'title': 'x', 'mermaid': 'flowchart TD\n  a-->b\n  classDef x fill:red'}]}, 'styling'),
            ({**ledger, 'flows': [{'title': 'x', 'mermaid': 'flowchart TD\n  a:::x-->b'}]}, 'styling'),
            ({**ledger, 'rules': [{'when': 'a', 'then': 'b', 'decidedBy': 'agent'}] * 9}, 'name the rest in rest'),
            ({'headline': 'No changes or ledger'}, 'changes must list 1 to 12'),
        ]
        for data, message in invalid:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                m.validate_change_summary(data)

    def test_finish_iteration_quotes_code_refs_from_the_branch_diff(self):
        self.write('Interactor.swift', 'struct Interactor {\n    let retries = 0\n    func reorder() {}\n}\n')
        self.review.refresh()
        self.review.begin_iteration('first', 'Retry reorders')
        self.write('Interactor.swift', 'struct Interactor {\n    let retries = 1\n    func reorder() {}\n    func retry() {}\n}\n')
        summary = {'headline': 'Reorder retries once', 'scope': {'asked': [{'text': 'Retry a failed reorder'}]},
                   'interface': [{'file': 'Interactor.swift', 'start': 2, 'end': 4}]}
        self.review.finish_iteration('first', 'Done', 'fix(test): retry', 'Retry reorders. Tests pass.', summary)
        rows = self.review.summary()['summary']['interface'][0]['rows']
        self.assertEqual([(row['type'], row['text']) for row in rows if row['type'] != 'context'][-1], ('add', '    func retry() {}'))
        self.assertIn(('add', '    let retries = 1', None, 2), [(r['type'], r['text'], r['old'], r['new']) for r in rows])
        self.review.begin_iteration('second', 'Point at nothing')
        for ref, message in (({'file': 'Missing.swift', 'start': 1, 'end': 1}, 'is not changed on this branch'),
                             ({'file': 'Interactor.swift', 'start': 5, 'end': 5, 'side': 'old'}, 'run past the end'),
                             ({'file': 'Interactor.swift', 'start': 2, 'end': 9}, 'run past the end')):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.review.finish_iteration('second', 'Done', 'fix(test): retry', 'Retry reorders. Tests pass.', {**summary, 'interface': [ref]})
        unchanged = {'path': 'Same.swift', 'id': 'same', 'fingerprint': 'f', 'binary': False, 'limited': False, 'submodule': False}
        with self.assertRaisesRegex(ValueError, 'contain no changed line'):
            m.resolve_summary_code({'interface': [{'file': 'Same.swift', 'start': 1, 'end': 1, 'side': 'new'}]}, [unchanged],
                                   {'same': {'old': b'a\nb\n', 'new': b'a\nc\n'}})
        self.review.refresh()
        self.assertFalse(self.review.summary()['summary']['interface'][0]['stale'])
        self.write('Interactor.swift', 'struct Interactor {\n    let retries = 2\n    func reorder() {}\n    func retry() {}\n}\n')
        self.review.refresh()
        self.assertTrue(self.review.summary()['summary']['interface'][0]['stale'], 'An edited quoted file marks the live quote outdated')
        self.assertNotIn('stale', self.review.summary('first')['summary']['interface'][0], 'The interaction keeps its quote as written')

    def test_quotes_keep_line_numbers_after_deleted_lines_that_look_like_headers(self):
        old = 'title\n---\n+++ plus\nbody\nend\n'
        new = 'title\nbody\nend changed\n'
        rows = m.excerpt_rows(old, new, 'new', 2, 3)
        self.assertEqual([(r['type'], r['text'], r['old'], r['new']) for r in rows],
                         [('delete', '---', 2, None), ('delete', '+++ plus', 3, None), ('context', 'body', 4, 2),
                          ('delete', 'end', 5, None), ('add', 'end changed', None, 3)])
        self.assertIsNone(m.excerpt_rows(old, new, 'new', 3, 4))
        self.assertEqual([r['old'] for r in m.excerpt_rows(old, new, 'old', 2, 3)], [2, 3])

    def test_quotes_read_files_inside_a_pinned_submodule(self):
        dependency = self.root / 'Tools/Dependency'
        dependency.mkdir(parents=True)
        for args in (('init', '-b', 'main'), ('config', 'user.name', 'Test'), ('config', 'user.email', 'test@example.com')):
            self.git('-C', str(dependency), *args)
        self.write('Tools/Dependency/Sources/Tool.swift', 'func tool() {}\n')
        self.git('-C', str(dependency), 'add', '.')
        self.git('-C', str(dependency), 'commit', '-m', 'feat(test): first release')
        first = self.git('-C', str(dependency), 'rev-parse', 'HEAD')
        self.git('update-index', '--add', '--cacheinfo', f'160000,{first},Tools/Dependency')
        self.git('commit', '-m', 'chore(test): pin first release')
        self.git('update-ref', 'refs/heads/main', 'HEAD')
        self.write('Tools/Dependency/Sources/Tool.swift', 'func tool() {}\nfunc retry() {}\n')
        self.git('-C', str(dependency), 'commit', '-am', 'feat(test): second release')
        self.review.refresh()
        self.review.begin_iteration('first', 'Bump the tool')
        summary = {'headline': 'Bump the tool', 'scope': {'asked': [{'text': 'Retry in the tool'}]},
                   'snippets': [{'file': 'Tools/Dependency/Sources/Tool.swift', 'start': 2, 'end': 2, 'why': 'The new call'}]}
        self.review.finish_iteration('first', 'Done', 'fix(test): bump', 'Bump the tool. Tests pass.', summary)
        quote = self.review.summary()['summary']['snippets'][0]
        self.assertEqual([(r['type'], r['text']) for r in quote['rows']], [('add', 'func retry() {}')])
        self.assertFalse(quote['stale'])

    def test_summary_lists_test_changes_with_the_tests_they_add(self):
        self.write('Tests/OrderTests.swift', 'import Testing\n@Test("reorders once")\nfunc a() {}\n@Test\nfunc retriesAfterFailure() async {}\n'
                   '@Test(arguments: [\n    1,\n    2,\n])\nfunc formats(value: Int) {}\nfunc helper() {}\n')
        self.review.refresh()
        tests = self.review.summary()['tests']
        self.assertEqual([(t['path'], t['kind'], t['names']) for t in tests],
                         [('Tests/OrderTests.swift', 'test', ['reorders once', 'retriesAfterFailure', 'formats'])])

    def write_graph_tool(self):
        # Each manifest line "A -> B" declares a dependency; the module is the manifest's directory.
        self.write('graph.py', 'import json, sys\nfrom pathlib import Path\nnodes, edges = {}, []\n'
                   'for manifest in Path(sys.argv[1]).rglob("deps.txt"):\n'
                   '    module = manifest.parent.name\n'
                   '    for line in manifest.read_text().split("\\n"):\n'
                   '        if "->" in line:\n'
                   '            a, b = (part.strip() for part in line.split("->"))\n'
                   '            nodes[a] = {"id": a, "module": module, "group": manifest.parent.parent.name}\n'
                   '            edges.append({"from": a, "to": b})\n'
                   'print(json.dumps({"nodes": list(nodes.values()), "edges": edges}))\n')
        self.write('.config/local-review.toml', "[module-graph]\nmanifests = ['(^|/)deps\\.txt$']\ncommand = ['python3', 'graph.py', '{root}']\n")

    def test_module_graph_diffs_dependencies_declared_on_each_side(self):
        self.write_graph_tool()
        self.write('Modules/Scenes/Home/deps.txt', 'HomeImplementation -> HomeInterface\nHomeImplementation -> AssetsList\n')
        self.write('Modules/Shared/AssetsList/deps.txt', 'AssetsList -> Coordinator\n')
        self.write('Modules/Shared/Untouched/deps.txt', 'Untouched -> Coordinator\n')
        self.git('add', '.')
        self.git('commit', '-m', 'feat(test): modules')
        self.git('checkout', 'main')
        self.git('merge', '--ff-only', 'feature')
        self.git('checkout', 'feature')
        self.review.refresh()
        self.assertIsNone(self.review.summary()['moduleGraph'], 'No manifest changed')
        self.write('Modules/Scenes/Home/deps.txt', 'HomeImplementation -> HomeInterface\nHomeImplementation -> Portfolio\n')
        self.write('Modules/Scenes/Portfolio/deps.txt', 'Portfolio -> Coordinator\n')
        self.git('rm', '-q', 'Modules/Shared/AssetsList/deps.txt')
        self.review.refresh()
        graph = self.review.summary()['moduleGraph']
        self.assertEqual(graph['before'], {'modules': 5, 'nodes': 5, 'edges': 4}, 'Undeclared dependencies count as their own modules')
        self.assertEqual(graph['after'], {'modules': 5, 'nodes': 5, 'edges': 4})
        self.assertEqual(graph['edges'], {'added': [['HomeImplementation', 'Portfolio'], ['Portfolio', 'Coordinator']],
                                          'removed': [['AssetsList', 'Coordinator'], ['HomeImplementation', 'AssetsList']]})
        modules = {module['name']: module for module in graph['modules']}
        self.assertEqual(modules['Home']['status'], 'changed')
        self.assertEqual(modules['Home']['targets'], [{'id': 'HomeImplementation', 'status': 'changed', 'added': ['Portfolio'], 'removed': ['AssetsList']}])
        self.assertEqual(modules['Portfolio']['status'], 'added')
        self.assertEqual((modules['AssetsList']['status'], modules['AssetsList']['targets']), ('removed', [{'id': 'AssetsList', 'status': 'removed', 'added': [], 'removed': ['Coordinator']}]))
        self.assertNotIn('Untouched', modules)
        self.assertEqual(graph['groups'], {'Scenes': 2, 'Shared': 1, '': 2})
        self.assertEqual(graph['nodes']['Portfolio']['status'], 'added')
        self.assertEqual(sorted(graph['manifests']), ['Modules/Scenes/Home/deps.txt', 'Modules/Scenes/Portfolio/deps.txt', 'Modules/Shared/AssetsList/deps.txt'])
        self.assertIs(self.review.summary()['moduleGraph'], graph, 'Unchanged manifests reuse the computed graph')
        self.write('graph.py', 'print(\'{"nodes": [], "edges": []}\')\n')
        self.assertIs(self.review.summary()['moduleGraph'], graph)
        self.review.refresh()
        self.assertEqual(self.review.summary()['moduleGraph']['after'], {'modules': 0, 'nodes': 0, 'edges': 0}, 'Refresh reruns a changed command')

    def test_module_graph_shows_modules_moved_between_groups(self):
        before = ({'Feed': {'module': 'Feed', 'group': 'Scenes'}, 'Coordinator': {'module': 'Coordinator', 'group': 'Utilities'}}, {('Feed', 'Coordinator')})
        after = ({'Feed': {'module': 'Feed', 'group': 'Features'}, 'Coordinator': {'module': 'Coordinator', 'group': 'Utilities'}}, {('Feed', 'Coordinator')})
        graph = m.diff_module_graphs(before, after)
        self.assertEqual(graph['modules'], [{'name': 'Feed', 'group': 'Features', 'status': 'moved', 'from': 'Scenes',
                                             'targets': [{'id': 'Feed', 'status': 'moved', 'added': [], 'removed': [], 'from': 'Scenes/Feed'}]}])
        self.assertEqual(graph['groups'], {'Scenes': 0, 'Features': 1, 'Utilities': 1})
        retargeted = m.diff_module_graphs(({'FeedKit': {'module': 'Feed', 'group': 'Scenes'}}, set()), ({'FeedKit': {'module': 'FeedCore', 'group': 'Scenes'}}, set()))
        self.assertEqual([(module['name'], module['status']) for module in retargeted['modules']], [('FeedCore', 'added'), ('Feed', 'removed')])
        self.assertEqual(retargeted['modules'][0]['targets'][0]['from'], 'Scenes/Feed')
        # Moved and split at once: no target survives, and the removed target is visited first.
        split = m.diff_module_graphs(({'Foo': {'module': 'Foo', 'group': 'Scenes'}}, set()),
                                     ({'FooInterface': {'module': 'Foo', 'group': 'Features'}, 'FooImplementation': {'module': 'Foo', 'group': 'Features'}}, set()))
        self.assertEqual([(module['name'], module['group'], module['status'], module.get('from')) for module in split['modules']], [('Foo', 'Features', 'moved', 'Scenes')])
        self.assertEqual([(t['id'], t['status']) for t in split['modules'][0]['targets']], [('FooImplementation', 'added'), ('FooInterface', 'added'), ('Foo', 'removed')])

    def test_module_graph_of_a_removed_worktree_runs_from_the_main_checkout(self):
        self.write_graph_tool()
        worktree = self.root / 'removed-worktree'
        self.git('worktree', 'add', '-q', '-b', 'graph-feature', str(worktree), 'main')
        (worktree / '.config').mkdir()
        shutil.copy(self.root / '.config/local-review.toml', worktree / '.config/local-review.toml')
        (worktree / 'Modules/Scenes/Home').mkdir(parents=True)
        (worktree / 'Modules/Scenes/Home/deps.txt').write_text('Home -> Coordinator\n')
        review = m.Review(worktree, 'main', auto_rank=False)
        shutil.rmtree(worktree)
        graph = review.summary()['moduleGraph']
        self.assertNotIn('error', graph)
        self.assertEqual(graph['edges']['added'], [['Home', 'Coordinator']])

    def test_module_graph_reports_a_failing_command_instead_of_failing_the_summary(self):
        self.write('.config/local-review.toml', "[module-graph]\nmanifests = ['deps\\.txt$']\ncommand = ['python3', '-c', 'import sys; sys.exit(\"broken {root}\")']\n")
        self.write('deps.txt', 'A -> B\n')
        self.review.refresh()
        graph = self.review.summary()['moduleGraph']
        self.assertIn('module graph command failed', graph['error'])
        self.assertEqual(graph['manifests'], ['deps.txt'])
        for invalid in ("[module-graph]\nmanifests = ['x']\n", "[module-graph]\ncommand = ['tool', '{root}']\n",
                        "[module-graph]\nmanifests = ['x']\ncommand = ['tool']\n", "[module-graph]\nmanifests = ['(']\ncommand = ['tool', '{root}']\n"):
            self.write('.config/local-review.toml', invalid)
            with self.subTest(invalid=invalid), self.assertRaises((ValueError, m.re.error)):
                m.load_config(self.root, strict=True)

    def test_shared_registry_routes_reviews_and_restores_removed_worktrees(self):
        m.register_review(self.review)
        worktree = self.root / 'another-review'
        self.git('worktree', 'add', '-b', 'other-feature', str(worktree), 'main')
        (worktree / 'Interactor.swift').write_text('other branch\n')
        other = m.Review(worktree, 'main', auto_rank=False)
        other.begin_iteration('other', 'Other request')
        (worktree / 'Own.swift').write_text('other own edit\n')
        other.finish_iteration('other', 'Done', 'fix(test): other', 'Other change')
        m.register_review(other)
        def serve():
            server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
            server.registry = m.ReviewRegistry(self.review.store)
            server.token, server.version, server.assets = 'stable-token', 'test-version', {}
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            return server
        server = serve()
        def request(server, session_id, path='state', body=None):
            url = f'http://127.0.0.1:{server.server_port}/api/{path}?review={session_id}'
            with urllib.request.urlopen(urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                    headers={'X-Review-Token': 'stable-token', 'Content-Type': 'application/json'})) as response:
                return json.load(response)
        self.assertEqual(request(server, self.review.session_id)['branch'], 'feature')
        self.assertEqual(request(server, other.session_id)['branch'], 'other-feature')
        request(server, other.session_id, 'feedback', {'text': 'Tool feedback without a selected file'})
        self.git('worktree', 'remove', '--force', str(worktree))
        # A new registry represents a server restart; no old in-memory review is reused.
        restarted = serve()
        state = request(restarted, other.session_id)
        self.assertEqual(state['branch'], 'other-feature')
        self.assertEqual(state['mergeBlocker'], 'Only the live worktree can be merged. It is gone or on another branch.')
        self.assertEqual({f['path'] for f in state['files']}, {'Interactor.swift', 'Own.swift'})
        state = request(restarted, other.session_id + '&iteration=thread')
        self.assertEqual([f['path'] for f in state['files']], ['Own.swift'])
        self.assertEqual(request(restarted, self.review.session_id)['branch'], 'feature')
        with self.assertRaises(urllib.error.HTTPError):
            request(restarted, '../outside')

    def test_server_binds_without_resolving_the_host_name(self):
        # HTTPServer's default bind runs a reverse DNS lookup that hung CI runners.
        with patch.object(socket, 'getfqdn', side_effect=AssertionError('reverse DNS lookup')):
            server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        self.addCleanup(server.server_close)
        self.assertEqual((server.server_name, server.server_port), ('127.0.0.1', server.server_address[1]))

    def test_shared_launcher_reuses_port_token_and_review_identity_after_restart(self):
        probe = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        origin = f'http://127.0.0.1:{probe.server_port}/'
        probe.server_close()
        metadata = self.review.store / 'shared-server.json'
        m.write_json(metadata, {'url': origin + '#persisted-token'})
        def stop():
            saved = m.read_json(metadata, {})
            if saved.get('pid') and m.process_alive(saved['pid']):
                os.kill(saved['pid'], 15)
        self.addCleanup(stop)
        def launch(repo):
            # Launching never opens a browser, so the user opens the printed URL manually.
            result = run_launcher([sys.executable, str(Path(m.__file__)), '--repo', str(repo)], self.review.store)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        first = launch(self.root)
        self.assertEqual(first, origin + '?review=' + self.review.session_id + '#persisted-token')
        runtime = self.review.store / 'runtime' / m.read_json(metadata, {})['version']
        for name in m.RUNTIME_SCRIPTS:
            self.assertEqual((runtime / name).read_bytes(), (m.ASSETS / name).read_bytes())
        worktree = self.root / 'second-review'
        self.git('worktree', 'add', '-b', 'second-feature', str(worktree), 'main')
        second = launch(worktree)
        self.assertTrue(second.startswith(origin + '?review='))
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith('#persisted-token'))
        stop()
        time.sleep(.2)
        self.assertEqual(launch(self.root), first)
        with urllib.request.urlopen(urllib.request.Request(origin + 'api/state?' + second.split('?', 1)[1].split('#')[0],
                headers={'X-Review-Token': 'persisted-token'})) as response:
            self.assertEqual(json.load(response)['branch'], 'second-feature')

    def restart_pause_dir(self):
        directory = self.homes / 'restart-pause'
        for target in (patch.object(m, 'RESTART_PAUSE_DIR', directory), patch.object(restart_hook, 'PAUSE_DIR', directory)):
            target.start()
            self.addCleanup(target.stop)
        return directory

    def test_prepare_restart_pauses_working_agents_and_resume_continues_them(self):
        self.restart_pause_dir()
        store = self.review.store
        m.register_review(self.review)
        with patch.object(m, 'start_restart_workers') as launch:
            self.assertEqual(m.prepare_restart(store)['restart']['sessions'], [], 'A review whose agent finished its turn is left alone')
            launch.assert_called_once_with(store, [], 'pause')
        self.review.begin_iteration('long-task', 'Rename the value')
        with patch.object(m, 'start_restart_workers') as launch:
            prepared = m.prepare_restart(store)
            [entry] = prepared['restart']['sessions']
            self.assertEqual((entry['review'], entry['state'], entry['agent']['sessionId'], entry['pause']['status']),
                             (self.review.session_id, 'working', 'original-codex-chat', 'sending'))
            launch.assert_called_once_with(store, [self.review.session_id], 'pause')
            m.prepare_restart(store)
            self.assertEqual(launch.call_args.args, (store, [], 'pause'))
        self.assertEqual(len(m.read_json(store / 'restart.json', {})['sessions']), 1, 'Preparing again asks each agent once')

        def codex(prompt):
            def run(command, **kwargs):
                self.assertEqual(command, ['/fake/codex', 'queue', '--thread', 'original-codex-chat', '--message', prompt])
                self.assertEqual(kwargs['cwd'], str(self.review.repo))
                return subprocess.CompletedProcess(command, 0)
            return run
        with patch('agent.subprocess.run', side_effect=codex(m.RESTART_PAUSE_PROMPT)):
            deliver_restart(store / 'restart.json', self.review.session_id, 'pause')
        [entry] = m.read_json(store / 'restart.json', {})['sessions']
        self.assertEqual((entry['pause']['status'], entry['pause']['summary']), ('delivered', 'Queued in the Codex conversation.'))

        with patch.object(m, 'start_restart_workers') as launch, patch.object(m, 'busy_claude_sessions', side_effect=AssertionError):
            resumed = m.resume_after_restart(store)
            launch.assert_called_once_with(store, [self.review.session_id], 'resume')
        self.assertEqual((resumed['resumed'], resumed['restart']['status']), (1, 'resumed'))
        with patch('agent.subprocess.run', side_effect=codex(m.restart_resume_prompt(entry))):
            deliver_restart(store / 'restart.json', self.review.session_id, 'resume')
        self.assertEqual(m.read_json(store / 'restart.json', {})['sessions'][0]['resume']['status'], 'delivered')
        with patch.object(m, 'start_restart_workers') as launch:
            self.assertEqual(m.resume_after_restart(store), {'restart': None, 'resumed': 0}, 'A delivered resume is not sent again')
            launch.assert_not_called()
        m.update_restart_entry(store, self.review.session_id, 'resume', status='failed', summary='Antigravity is not running.')
        with patch.object(m, 'start_restart_workers') as launch:
            self.assertEqual(m.resume_after_restart(store)['resumed'], 1, 'A failed delivery is retried')
            launch.assert_called_once_with(store, [self.review.session_id], 'resume')
        m.update_restart_entry(store, self.review.session_id, 'resume', status='sending', workerPid=2 ** 22 + 1)
        with patch.object(m, 'start_restart_workers'), patch.object(m, 'process_alive', return_value=False):
            self.assertEqual(m.resume_after_restart(store)['resumed'], 1, 'So is one whose worker stopped')
        self.git('checkout', '-q', '-b', 'other-task')
        m.update_restart_entry(store, self.review.session_id, 'resume', status='failed')
        with patch.object(m, 'start_restart_workers') as launch:
            [entry] = m.resume_after_restart(store)['restart']['sessions']
            launch.assert_called_once_with(store, [], 'resume')
        self.assertEqual(entry['resume']['status'], 'skipped', 'A worktree that moved to another branch gets no continue message')

    def test_claude_sessions_get_the_restart_notice_from_the_hook_after_a_tool_call(self):
        directory = self.restart_pause_dir()
        store = self.review.store
        self.review.begin_iteration('long-task', 'Rename the value')
        claude = {'provider': 'claude', 'sessionId': 'claude-session-1', 'cli': '/fake/claude'}
        self.review.session['agent'] = claude
        self.review.session['pendingIteration']['agent'] = claude
        self.review.save_session('agent', 'pendingIteration')
        m.register_review(self.review)
        with patch.object(m, 'start_restart_workers') as launch:
            [entry] = m.prepare_restart(store)['restart']['sessions']
            launch.assert_called_once_with(store, [], 'pause')
        self.assertEqual(entry['pause']['status'], 'waiting')
        self.assertTrue((directory / 'claude-session-1.json').exists())

        self.assertIsNone(restart_hook.notice_for({'session_id': 'claude-session-1', 'agent_id': 'subagent'}), 'Subagents keep working')
        self.assertIsNone(restart_hook.notice_for({'session_id': 'other-session'}))
        self.assertIsNone(restart_hook.notice_for({'session_id': '../claude-session-1'}))
        self.assertEqual(restart_hook.notice_for({'session_id': 'claude-session-1', 'tool_name': 'Bash'}),
                         {'decision': 'block', 'reason': m.RESTART_PAUSE_PROMPT})
        self.assertIsNone(restart_hook.notice_for({'session_id': 'claude-session-1'}), 'The notice is handed over once')
        self.assertEqual(m.read_json(store / 'restart.json', {})['sessions'][0]['pause']['status'], 'delivered')

        hook = subprocess.run([sys.executable, str(TOOL / 'restart_hook.py')], input='{"session_id": "claude-session-1"}',
                              capture_output=True, text=True, timeout=10)
        self.assertEqual((hook.returncode, hook.stdout), (0, ''))

        with patch.object(m, 'start_restart_workers') as launch, patch.object(m, 'busy_claude_sessions', return_value={'claude-session-1'}):
            [entry] = m.resume_after_restart(store)['restart']['sessions']
            launch.assert_called_once_with(store, [], 'resume')
        self.assertEqual(entry['resume']['status'], 'skipped', 'A session still in its turn never stopped')

        with patch.object(m, 'start_restart_workers'):
            m.prepare_restart(store)
        with patch.object(m, 'start_restart_workers') as launch, patch.object(m, 'busy_claude_sessions', return_value=set()):
            [entry] = m.resume_after_restart(store)['restart']['sessions']
            launch.assert_called_once_with(store, [self.review.session_id], 'resume')
        self.assertEqual(entry['pause']['status'], 'missed', 'A session that ran no tool call before the restart is still resumed')
        self.assertFalse((directory / 'claude-session-1.json').exists(), 'A stale notice never reaches the resumed session')

        def resume(command, **kwargs):
            self.assertEqual(command[:3], ['/fake/claude', '--resume', 'claude-session-1'])
            self.assertEqual(kwargs['input'], m.restart_resume_prompt(entry))
            kwargs['stdout'].write(json.dumps({'type': 'result', 'result': 'Continued and finished.'}) + '\n')
            return subprocess.CompletedProcess(command, 0)
        with patch('agent.connector_gate.run_to_end', side_effect=as_gated_run(resume)):
            deliver_restart(store / 'restart.json', self.review.session_id, 'resume')
        resume = m.read_json(store / 'restart.json', {})['sessions'][0]['resume']
        self.assertEqual((resume['status'], resume['summary']), ('finished', 'Continued and finished.'))

    def test_resume_after_restart_starts_the_shared_server_and_records_how_to_launch_it(self):
        self.restart_pause_dir()
        metadata = self.review.store / 'shared-server.json'
        def stop():
            saved = m.read_json(metadata, {})
            if saved.get('pid') and m.process_alive(saved['pid']):
                os.kill(saved['pid'], 15)
        self.addCleanup(stop)
        result = run_launcher([sys.executable, str(Path(m.__file__)), '--repo', str(self.root), '--resume-after-restart'], self.review.store)
        self.assertEqual(result.returncode, 0, result.stderr)
        printed = json.loads(result.stdout)
        saved = m.read_json(metadata, {})
        self.assertEqual((printed['resumed'], printed['server']), (0, saved['url'].split('#')[0]))
        self.assertNotIn('#', result.stdout, 'The token stays out of the output')
        self.assertTrue(m.process_alive(saved['pid']))
        self.assertEqual(saved['restart'], {'cwd': str(self.root.resolve()), 'launcher': m.launcher(m.load_config(self.root))})
        prepared = run_launcher([sys.executable, str(Path(m.__file__)), '--repo', str(self.root), '--prepare-restart'], self.review.store)
        self.assertEqual((prepared.returncode, json.loads(prepared.stdout)['merging']), (0, []), prepared.stderr)

    def test_restart_workers_wait_for_queued_deliveries_but_not_for_claude_turns(self):
        store = self.review.store
        m.write_json(store / 'restart.json', {'status': 'prepared', 'sessions': [
            {'review': 'codex-review', 'agent': {'provider': 'codex'}, 'pause': {'status': 'sending'}},
            {'review': 'claude-review', 'agent': {'provider': 'claude'}, 'pause': {'status': 'sending'}}]})
        def launch(store, review, phase):
            if review == 'codex-review':
                threading.Timer(.3, m.update_restart_entry, (store, review, phase), {'status': 'delivered'}).start()
            return 4242
        started = time.monotonic()
        with patch.object(m, 'launch_restart_worker', side_effect=launch):
            m.start_restart_workers(store, ['codex-review', 'claude-review'], 'pause', wait=10)
        self.assertLess(time.monotonic() - started, 5)
        codex, claude = m.read_json(store / 'restart.json', {})['sessions']
        self.assertEqual((codex['pause']['status'], claude['pause']['status'], claude['pause']['workerPid']), ('delivered', 'sending', 4242))
        with patch.object(m, 'launch_restart_worker', side_effect=OSError('no python')):
            m.start_restart_workers(store, ['claude-review'], 'resume', wait=10)
        self.assertEqual(m.read_json(store / 'restart.json', {})['sessions'][1]['resume']['status'], 'failed')

    def test_restart_launcher_survives_removing_the_worktree_that_started_the_server(self):
        checkout, worktree = self.root / 'main-checkout', self.root / 'worktree'
        (checkout / 'tool').mkdir(parents=True)
        (checkout / 'tool' / 'server.py').write_text('')
        with patch.object(m, 'ASSETS', worktree / 'tool'):
            self.assertEqual(m.restart_launcher({'launcher': 'review --'}, checkout, worktree), 'review --')
            self.assertEqual(m.restart_launcher({'launcher': ''}, checkout, worktree),
                             shlex.join([Path(sys.executable).name, str(checkout / 'tool' / 'server.py')]))
            self.assertEqual(m.restart_launcher({'launcher': ''}, self.root / 'elsewhere', worktree),
                             shlex.join([Path(sys.executable).name, str(worktree / 'tool' / 'server.py')]))
        self.assertEqual(m.restart_checkout(self.root / '.git', worktree), self.root)

    def test_shared_registry_imports_existing_queue_snapshot(self):
        self.review.request_merge(self.review.approval_revision(), 'fix(test): approval', 'Existing queue snapshot')
        restored = m.ReviewRegistry(self.review.store).get(self.review.session_id)
        self.assertEqual(restored.branch, 'feature')
        self.assertEqual(restored.file_lines(restored.files[0]['id'])['new'], ['let value = 2'])

    def test_legacy_launcher_cannot_replace_the_upgraded_running_server(self):
        metadata = self.review.store / 'shared-server.json'
        legacy_assets = self.review.common / 'legacy-review-tool'
        for name in (*m.RUNTIME_SCRIPTS, *m.WEB_ASSETS):
            destination = legacy_assets / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes((m.ASSETS / name).read_bytes())
        source = (legacy_assets / 'server.py').read_text()
        (legacy_assets / 'server.py').write_text(source.replace(
            "running.get('runtimeVersion', running['version']) != version", "running['version'] != version"))
        probe = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        origin = f'http://127.0.0.1:{probe.server_port}/'
        probe.server_close()
        m.write_json(metadata, {'url': origin + '#persisted-token'})
        def stop():
            saved = m.read_json(metadata, {})
            if saved.get('pid') and m.process_alive(saved['pid']):
                os.kill(saved['pid'], 15)
        self.addCleanup(stop)
        def launch(script):
            result = run_launcher([sys.executable, str(script), '--repo', str(self.root), '--no-open'], self.review.store)
            self.assertEqual(result.returncode, 0, result.stderr)
        launch(legacy_assets / 'server.py')
        legacy = m.read_json(metadata, {})
        launch(Path(m.__file__))
        upgraded = m.read_json(metadata, {})
        self.assertNotEqual(upgraded['version'], legacy['version'])
        self.assertNotEqual(upgraded['pid'], legacy['pid'])
        launch(legacy_assets / 'server.py')
        self.assertEqual(m.read_json(metadata, {}), upgraded)
        with urllib.request.urlopen(urllib.request.Request(origin + 'api/health',
                headers={'X-Review-Token': 'persisted-token'})) as response:
            health = json.load(response)
        self.assertEqual(health['version'], legacy['version'])
        self.assertEqual(health['runtimeVersion'], upgraded['version'])

    def test_older_release_launcher_reuses_the_newer_running_server(self):
        metadata = self.review.store / 'shared-server.json'
        def copy_tool(name, release):
            assets = self.review.common / name
            for asset in (*m.RUNTIME_SCRIPTS, *m.WEB_ASSETS):
                destination = assets / asset
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((m.ASSETS / asset).read_bytes())
            source = (assets / 'server.py').read_text()
            (assets / 'server.py').write_text(source.replace(f"RELEASE = '{m.RELEASE}'", f"RELEASE = '{release}'"))
            return assets / 'server.py'
        older = copy_tool('older-review-tool', '0.0.1')
        same_release = copy_tool('edited-review-tool', m.RELEASE)
        (same_release.parent / 'agent.py').write_text((m.ASSETS / 'agent.py').read_text() + '\n# local edit\n')
        probe = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        origin = f'http://127.0.0.1:{probe.server_port}/'
        probe.server_close()
        m.write_json(metadata, {'url': origin + '#persisted-token'})
        def stop():
            saved = m.read_json(metadata, {})
            if saved.get('pid') and m.process_alive(saved['pid']):
                os.kill(saved['pid'], 15)
        self.addCleanup(stop)
        def launch(script):
            result = run_launcher([sys.executable, str(script), '--repo', str(self.root), '--no-open'], self.review.store)
            self.assertEqual(result.returncode, 0, result.stderr)
            return m.read_json(metadata, {})
        downgraded = launch(older)
        current = launch(Path(m.__file__))
        self.assertNotEqual(current['pid'], downgraded['pid'])
        self.assertEqual(launch(older), current)
        with urllib.request.urlopen(urllib.request.Request(origin + 'api/health',
                headers={'X-Review-Token': 'persisted-token'})) as response:
            self.assertEqual(json.load(response)['release'], m.RELEASE)
        edited = launch(same_release)
        self.assertNotEqual(edited['pid'], current['pid'])

    def test_release_ordering_is_numeric_and_ignores_missing_releases(self):
        major, minor, patch = map(int, m.RELEASE.split('.'))
        self.assertTrue(m.newer_release(f'{major}.{minor + 10}.0'))
        self.assertTrue(m.newer_release(f'{major}.{minor}.{patch + 1}'))
        self.assertFalse(m.newer_release(m.RELEASE))
        self.assertFalse(m.newer_release('0.0.1'))
        for release in (None, '', 'next', 7):
            self.assertFalse(m.newer_release(release))

    def test_feedback_can_be_marked_implemented_and_reopened(self):
        first = self.review.save_feedback('Expand context')['entries'][0]
        self.review.save_feedback('Jump to definition')
        self.assertEqual({entry['status'] for entry in self.review.feedback()['entries']}, {'open'})
        inbox = self.review.set_feedback_status(first['id'], True)
        entry = next(e for e in inbox['entries'] if e['id'] == first['id'])
        self.assertEqual((entry['status'], entry['implementedBranch'], entry['text']), ('implemented', 'feature', 'Expand context'))
        self.assertIn('implementedAt', entry)
        # Status lives in the shared inbox, so another checkout sees it.
        self.assertEqual(next(e for e in m.Review(self.root, 'main', auto_rank=False).feedback()['entries'] if e['id'] == first['id'])['status'], 'implemented')
        entry = next(e for e in self.review.set_feedback_status(first['id'], False)['entries'] if e['id'] == first['id'])
        self.assertEqual(entry['status'], 'open')
        self.assertNotIn('implementedAt', entry)
        for bad_id, implemented in (('../settings', True), ('0' * 32, True), (first['id'], 'yes'), (None, True)):
            with self.assertRaises(ValueError):
                self.review.set_feedback_status(bad_id, implemented)

    def test_swift_definitions_index_worktree_types(self):
        self.write('Sources/Models.swift', 'import Foundation\n\n@MainActor public final class Store {\n    class func make() {}\n    enum State { case idle }\n}\nprotocol Loading {}\ntypealias Handler = () -> Void\n')
        self.write('Sources/Draft.swift', 'struct Draft {}\nextension Store {}\n')
        self.write('.gitignore', 'Derived/\n')
        self.write('Derived/Generated.swift', 'struct Generated {}\n')
        self.review.refresh()
        index = self.review.definition_index()
        self.assertEqual(index['Store'], [{'path': 'Sources/Models.swift', 'line': 3, 'kind': 'class'}])
        self.assertEqual(index['State'][0]['kind'], 'enum')
        self.assertEqual(index['Draft'], [{'path': 'Sources/Draft.swift', 'line': 1, 'kind': 'struct'}])
        self.assertEqual({'Loading', 'Handler'} <= set(index), True)
        self.assertNotIn('Generated', index)
        self.assertNotIn('func', index)
        self.assertEqual(self.review.definition('Missing')['locations'], [])
        with self.assertRaises(ValueError):
            self.review.definition('lowercase')
        self.assertEqual(self.review.source('Sources/Draft.swift')['lines'], ['struct Draft {}', 'extension Store {}'])
        for path in ('Derived/Generated.swift', '../outside.swift', '/etc/hosts', 'Sources', 'Missing.swift', 'Sources/*.swift'):
            with self.assertRaises(ValueError, msg=path):
                self.review.source(path)

    def test_elixir_definitions_index_modules_and_functions(self):
        self.write('lib/later/articles.ex', 'defmodule Later.Articles do\n  @moduledoc "Articles."\n  alias Later.Repo\n\n'
                   '  def create(attrs), do: insert(attrs)\n  def create(attrs, opts), do: insert(attrs)\n\n  defp insert(attrs), do: Repo.insert(attrs)\n\n'
                   '  defmodule Draft do\n    defstruct [:title]\n    def valid?(draft), do: draft.title != nil\n  end\n\n  defmacro schema, do: nil\nend\n')
        self.write('lib/later/printable.ex', 'defprotocol Later.Printable do\n  def print(value)\nend\n\ndefimpl Later.Printable, for: Later.Articles.Draft do\n  def print(draft), do: draft.title\nend\n')
        self.review.refresh()
        index = self.review.definition_index('elixir')
        articles = {'path': 'lib/later/articles.ex', 'line': 1, 'kind': 'module'}
        self.assertEqual((index['Later.Articles'], index['Articles']), ([articles], [articles]))
        self.assertEqual(index['Later.Articles.Draft'], [{'path': 'lib/later/articles.ex', 'line': 10, 'kind': 'module'}])
        self.assertEqual(index['Draft'], index['Later.Articles.Draft'])
        create = {'path': 'lib/later/articles.ex', 'line': 5, 'kind': 'def', 'module': 'Later.Articles'}
        self.assertEqual((index['create'], index['Articles.create'], index['Later.Articles.create']), ([create], [create], [create]), 'Later clauses repeat no location')
        self.assertEqual(index['insert'], [{'path': 'lib/later/articles.ex', 'line': 8, 'kind': 'defp', 'module': 'Later.Articles'}])
        self.assertNotIn('Articles.insert', index, 'Private functions are only called without a module')
        self.assertEqual(index['Draft.valid?'][0]['module'], 'Later.Articles.Draft', 'Nested modules carry their parent name')
        self.assertEqual(index['Articles.schema'][0]['kind'], 'defmacro', 'Functions after a nested module belong to the outer one')
        self.assertEqual(index['Later.Printable'][0]['kind'], 'protocol')
        self.assertEqual({entry['module'] for entry in index['print']}, {'Later.Printable', 'Later.Printable.Later.Articles.Draft'})
        self.assertNotIn('Later.Articles', self.review.definition_index('swift'), 'Each language keeps its own names')
        self.assertEqual(self.review.definition('Articles.create', 'elixir')['locations'], [create])
        for name, language in (('lower case', 'elixir'), ('Articles.', 'elixir'), ('create', 'swift'), ('Articles', 'cobol')):
            with self.assertRaises(ValueError, msg=(name, language)):
                self.review.definition(name, language)

    def test_elixir_callers_match_module_calls_and_local_calls_in_the_declaring_module(self):
        self.write('lib/later/articles.ex', 'defmodule Later.Articles do\n  @spec create(map()) :: :ok\n  def create(attrs), do: attrs\n'
                   '  def import_all(list), do: Enum.map(list, &create/1)\n  def again(attrs), do: attrs |> create()\n  def self(attrs), do: __MODULE__.create(attrs)\n'
                   '  # create(attrs) is a comment\n\n  defmodule Draft do\n    def create(draft), do: draft\n    def copy(draft), do: create(draft)\n  end\nend\n')
        self.write('lib/later_web/controllers/article_controller.ex', 'defmodule LaterWeb.ArticleController do\n  alias Later.Articles\n\n'
                   '  def create(conn, params) do\n    Articles.create(params)\n    Later.Articles.create(params)\n    Other.create(params)\n    Articles.created(params)\n    create(conn)\n  end\nend\n')
        self.write('lib/later/notes.md', 'Articles.create(params)\n')
        self.review.refresh()
        result = self.review.callers('create', 'elixir', 'lib/later/articles.ex')
        self.assertEqual([(r['path'], r['line']) for r in result['results']], [
            ('lib/later/articles.ex', 4), ('lib/later/articles.ex', 5), ('lib/later/articles.ex', 6),
            # The file declares create in both modules, so the nested module's local call counts too.
            ('lib/later/articles.ex', 11),
            ('lib/later_web/controllers/article_controller.ex', 5), ('lib/later_web/controllers/article_controller.ex', 6)])
        self.assertEqual([(r['path'], r['line']) for r in self.review.callers('create', 'elixir', 'lib/later_web/controllers/article_controller.ex')['results']],
                         [('lib/later_web/controllers/article_controller.ex', 9)])
        for name in ('', 'Create', 'create??', None):
            with self.assertRaises(ValueError, msg=name):
                self.review.callers(name, 'elixir')

    def test_elixir_file_kinds(self):
        self.assertEqual(m.category('server/test/later/articles_test.exs'), 'test')
        self.assertEqual(m.category('server/test/support/data_case.ex'), 'test')
        self.assertEqual(m.category('server/mix.lock'), 'generated')
        self.assertEqual(m.category('server/mix.exs'), 'manifest')
        self.assertEqual(m.category('server/lib/later/articles.ex'), 'code')
        migration = 'server/priv/repo/migrations/20261030120000_create_articles.exs'
        self.assertEqual((m.category(migration), m.priority(migration), m.fallback_score(migration)), ('code', ('Migration', m.PRIORITY_SCORE), m.PRIORITY_SCORE))

    def test_code_search_covers_changed_files_or_the_whole_project(self):
        self.git('checkout', 'main')
        self.write('Old.swift', 'let removedNeedle = 1\nlet kept = 2\n')
        self.write('Untouched.swift', 'let Needle = 3\n')
        self.write('Far.swift', 'let farNeedle = 0\n' + ''.join(f'let line{n} = {n}\n' for n in range(2, 21)))
        self.git('add', '.')
        self.git('commit', '-m', 'feat(test): search fixtures')
        self.git('checkout', 'feature')
        self.git('merge', 'main')
        self.write('Old.swift', 'let kept = 2\nlet addedNeedle = 4\n')
        self.write('New.swift', 'let needle = 5\n')
        self.write('Far.swift', 'let farNeedle = 0\n' + ''.join(f'let line{n} = {n if n != 20 else 0}\n' for n in range(2, 21)))
        self.review.refresh()
        diff = self.review.search('needle')
        self.assertEqual([(r['path'], r['side'], r['line']) for r in diff['results']],
                         [('New.swift', 'new', 1), ('Old.swift', 'old', 1), ('Old.swift', 'new', 2)])
        self.assertEqual(diff['results'][0]['file'], next(f['id'] for f in self.review.files if f['path'] == 'New.swift'))
        self.assertEqual([r['line'] for r in self.review.search('line16')['results']], [16])
        self.assertEqual([r['path'] for r in self.review.search('needle', match_case=True)['results']], ['New.swift'])
        files = self.review.search('needle', 'files')
        self.assertEqual([(r['path'], r['side'], r['line']) for r in files['results']],
                         [('Far.swift', 'new', 1), ('New.swift', 'new', 1), ('Old.swift', 'new', 2), ('Old.swift', 'old', 1)])
        project = self.review.search('needle', 'project')
        self.assertEqual({(r['path'], r['line']) for r in project['results']}, {('Far.swift', 1), ('New.swift', 1), ('Old.swift', 2), ('Untouched.swift', 1)})
        self.assertNotIn('file', project['results'][0])
        self.assertEqual([r['path'] for r in self.review.search('Needle', 'project', match_case=True)['results']], ['Far.swift', 'Old.swift', 'Untouched.swift'])
        self.assertFalse(project['truncated'])
        self.write('Many.swift', 'needle\n' * (m.MAX_SEARCH_RESULTS + 5))
        self.review.refresh()
        many = self.review.search('needle', 'project')
        self.assertEqual((len(many['results']), many['truncated']), (m.MAX_SEARCH_RESULTS, True))
        for query, scope in (('', 'files'), ('a\nb', 'diff'), ('x' * 201, 'diff'), ('needle', 'everywhere'), (None, 'diff')):
            with self.assertRaises(ValueError, msg=(query, scope)):
                self.review.search(query, scope)

    def test_recreated_worktree_with_a_merged_branch_name_starts_a_fresh_review(self):
        path = self.root.resolve() / 'topic-worktree'
        self.git('worktree', 'add', '-b', 'topic', str(path), 'main')
        first = m.Review(path, 'main', auto_rank=False)
        legacy = m.digest((str(path) + 'topic' + 'main').encode())[:24]
        self.assertNotEqual(first.session_id, legacy)
        m.write_json(first.store / f'{first.session_id}-merge-request.json', {'id': 'old', 'status': 'merged', 'requestedAt': '2020-01-01T00:00:00+00:00'})
        first.session['comments'].append({'id': 'c', 'text': 'Old comment'})
        first.save_session()
        self.git('worktree', 'remove', '--force', str(path))
        self.git('branch', '-D', 'topic')
        time.sleep(0.05)
        self.git('worktree', 'add', '-b', 'topic', str(path), 'main')
        second = m.Review(path, 'main', auto_rank=False)
        self.assertNotEqual(second.session_id, first.session_id)
        self.assertIsNone(second.merge_request())
        self.assertEqual(second.session['comments'], [])
        self.assertEqual(m.Review(path, 'main', auto_rank=False).session_id, second.session_id)
        self.assertEqual(self.review.session_id, m.digest((str(self.root.resolve()) + 'feature' + 'main').encode())[:24])

    def test_legacy_review_identity_is_kept_unless_it_predates_the_worktree(self):
        path = self.root.resolve() / 'legacy-worktree'
        self.git('worktree', 'add', '-b', 'legacy', str(path), 'main')
        store = self.review.store
        legacy = m.digest((str(path) + 'legacy' + 'main').encode())[:24]
        now = m.datetime.now(m.timezone.utc).isoformat()
        m.write_json(store / 'reviews' / f'{legacy}.json', {'sessionId': legacy})
        self.assertEqual(m.Review(path, 'main', auto_rank=False).session_id, legacy)
        m.write_json(store / f'{legacy}.json', {'comments': [{'id': 'c'}], 'viewed': {}, 'iterations': [{'id': 'current', 'number': 1, 'finishedAt': now}]})
        self.assertEqual(m.Review(path, 'main', auto_rank=False).session_id, legacy)
        m.write_json(store / f'{legacy}.json', {'comments': [{'id': 'old'}], 'viewed': {'x': 'y'}, 'mergeDraft': {'title': 'feat(x): now', 'description': 'Now'},
                                                 'iterations': [{'id': 'old', 'number': 1, 'finishedAt': '2020-01-01T00:00:00+00:00'}, {'id': 'current', 'number': 2, 'finishedAt': now}],
                                                 'pendingIteration': {'id': 'next', 'request': 'Next'}, 'agent': {'provider': 'claude', 'sessionId': 's'}})
        m.write_json(store / f'{legacy}-merge-request.json', {'id': 'old', 'status': 'merged', 'requestedAt': '2020-01-01T00:00:00+00:00'})
        review = m.Review(path, 'main', auto_rank=False)
        self.assertNotEqual(review.session_id, legacy)
        self.assertIsNone(review.merge_request())
        self.assertEqual([(i['id'], i['number']) for i in review.session['iterations']], [('current', 1)])
        self.assertEqual((review.session['pendingIteration']['id'], review.session['comments'], review.session['viewed']), ('next', [], {}))
        self.assertEqual(review.session['mergeDraft']['title'], 'feat(x): now')

    def test_recreated_worktree_drops_the_previous_worktrees_pending_interaction(self):
        path = self.root.resolve() / 'pending-worktree'
        self.git('worktree', 'add', '-b', 'pending', str(path), 'main')
        store = self.review.store
        legacy = m.digest((str(path) + 'pending' + 'main').encode())[:24]
        old = {'comments': [], 'viewed': {}, 'mergeDraft': {'title': 'feat(x): old', 'description': 'Old'},
               'iterations': [{'id': 'old', 'number': 1, 'finishedAt': '2020-01-01T00:00:00+00:00'}], 'agent': {'provider': 'claude', 'sessionId': 'old-chat'}}
        m.write_json(store / f'{legacy}-merge-request.json', {'id': 'old', 'status': 'merged', 'requestedAt': '2020-01-01T00:00:00+00:00'})
        for pending in ({'id': 'stale', 'request': 'Old'}, {'id': 'stale', 'request': 'Old', 'startedAt': '2020-01-02T00:00:00+00:00'}):
            m.write_json(store / f'{legacy}.json', {**old, 'pendingIteration': pending})
            review = m.Review(path, 'main', auto_rank=False)
            self.assertNotEqual(review.session_id, legacy)
            self.assertNotIn('pendingIteration', review.session)
            self.assertEqual(review.session['iterations'], [])
        review.begin_iteration('fresh', 'New request')
        self.assertEqual(review.session['pendingIteration']['id'], 'fresh')
        self.assertFalse(m.datetime.fromisoformat(review.session['pendingIteration']['startedAt']) < review.worktree_created())
        self.assertEqual(m.read_json(store / f'{legacy}.json', {})['pendingIteration']['id'], 'stale')
        (store / f'{review.session_id}.json').unlink()
        started = m.datetime.now(m.timezone.utc).isoformat()
        m.write_json(store / f'{legacy}.json', {**old, 'pendingIteration': {'id': 'current', 'request': 'Now', 'startedAt': started}})
        review = m.Review(path, 'main', auto_rank=False)
        self.assertEqual((review.session['pendingIteration']['id'], review.session['iterations']), ('current', []))

    def test_callers_list_call_sites_without_declarations_or_comments(self):
        self.write('Sources/Loader.swift', 'final class Loader {\n    func load(id: Int) {}\n    func reload() { load(id: 1) }\n}\n')
        self.write('Sources/Screen.swift', 'let loader = Loader()\n// load(id: 0) is not a call\nloader.load (id: 2)\nloader.load { }\npreload(id: 3)\n')
        self.write('Sources/Notes.md', 'load(id: 4)\n')
        self.review.refresh()
        result = self.review.callers('load')
        self.assertEqual([(r['path'], r['line']) for r in result['results']],
                         [('Sources/Loader.swift', 3), ('Sources/Screen.swift', 3), ('Sources/Screen.swift', 4)])
        self.assertEqual(result['results'][0]['text'], 'func reload() { load(id: 1) }')
        for name in ('', '1load', 'load(', 'a' * 202, None):
            with self.assertRaises(ValueError, msg=name):
                self.review.callers(name)

    def test_expanded_context_lines_accept_comments(self):
        self.git('checkout', 'main')
        self.write('Long.swift', ''.join(f'let line{n} = {n}\n' for n in range(1, 41)))
        self.git('add', '.')
        self.git('commit', '-m', 'feat(test): long file')
        self.git('checkout', 'feature')
        self.git('merge', 'main')
        self.write('Long.swift', ''.join(f'let line{n} = {n if n != 20 else 0}\n' for n in range(1, 41)))
        self.review.refresh()
        file = next(f for f in self.review.files if f['path'] == 'Long.swift')
        self.assertNotIn(1, {row['new'] for row in file['rows']})
        lines = self.review.file_lines(file['id'])
        self.assertEqual((len(lines['old']), len(lines['new']), lines['new'][19]), (40, 40, 'let line20 = 0'))
        server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        server.review, server.token, server.assets = self.review, 'test-token', {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(path, body=None):
            return urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{server.server_port}{path}', data=None if body is None else json.dumps(body).encode(), headers={'X-Review-Token': 'test-token', 'Content-Type': 'application/json'}))
        with request('/api/file?id=' + file['id']) as response:
            self.assertEqual((lambda data: (data['oldCount'], data['newCount']))(json.load(response)), (40, 40))
        with request('/api/comment', {'file': file['id'], 'fingerprint': file['fingerprint'], 'side': 'old', 'line': 1, 'endLine': 3, 'text': 'Expanded context'}) as response:
            self.assertEqual(json.load(response)['session']['comments'][-1]['endLine'], 3)
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/comment', {'file': file['id'], 'fingerprint': file['fingerprint'], 'side': 'new', 'line': 40, 'endLine': 41, 'text': 'Past the end'})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        feedback = self.review.save_feedback('Mark me')['entries'][0]
        with request('/api/feedback/status', {'id': feedback['id'], 'implemented': True}) as response:
            self.assertEqual(json.load(response)['entries'][0]['status'], 'implemented')
        with request('/api/definition?name=Missing') as response:
            self.assertEqual(json.load(response), {'name': 'Missing', 'locations': []})
        self.write('lib/thing.ex', 'defmodule Thing do\n  def run, do: :ok\n  def again, do: run()\nend\n')
        self.review.refresh()
        with request('/api/definitions') as response:
            names = json.load(response)['languages']
            self.assertEqual((names['elixir'], 'Thing' in names['swift']), (['Thing', 'Thing.again', 'Thing.run', 'again', 'run'], False))
        with request('/api/definition?name=Thing.run&language=elixir') as response:
            self.assertEqual(json.load(response)['locations'], [{'path': 'lib/thing.ex', 'line': 2, 'kind': 'def', 'module': 'Thing'}])
        with request('/api/callers?name=run&language=elixir&path=lib/thing.ex') as response:
            self.assertEqual([r['line'] for r in json.load(response)['results']], [3])
        with request('/api/source?path=Long.swift') as response:
            self.assertEqual(len(json.load(response)['lines']), 40)

    def test_thread_title_follows_the_latest_agent_title_record(self):
        state = self.review.state()
        self.assertIsNone(state['threadTitle'])
        index = self.homes / 'codex' / 'session_index.jsonl'
        index.parent.mkdir(parents=True)
        index.write_text(json.dumps({'id': 'original-codex-chat', 'thread_name': 'Add review titles'}) + '\n'
                         + json.dumps({'id': 'other-chat', 'thread_name': 'Unrelated'}) + '\n')
        self.assertEqual(self.review.state()['threadTitle'], 'Add review titles')
        with index.open('a') as file:
            file.write(json.dumps({'id': 'original-codex-chat', 'thread_name': 'Renamed thread'}) + '\n{"id": "original-codex-chat", "thread_na')
        self.assertEqual(self.review.state()['threadTitle'], 'Renamed thread')
        with index.open('a') as file:
            file.write('me": "Completed later"}\n')
        self.assertEqual(self.review.state()['threadTitle'], 'Completed later')

        os.environ.update(CLAUDECODE='1', CLAUDE_CODE_SESSION_ID='claude-session-1')
        self.review.record_agent()
        log = self.homes / 'claude' / 'projects' / '-repo' / 'claude-session-1.jsonl'
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({'type': 'user', 'message': 'custom-title'}) + '\n'
                       + json.dumps({'type': 'custom-title', 'customTitle': 'Claude thread', 'sessionId': 'claude-session-1'}) + '\n')
        self.assertEqual(self.review.state()['threadTitle'], 'Claude thread')
        log.unlink()
        self.review.session['mergeDraft'] = {'title': 'feat(review): fallback title', 'description': 'd'}
        self.assertEqual(self.review.state()['threadTitle'], 'feat(review): fallback title')

    def test_settings_validate_types(self):
        for override in [{'imageScale': 500}, {'hideTests': 'true'}, {'hideManifests': 1}, {'exclude': [4]}, {'rubric': ''}, {'diffMode': 'sideways'}, {'diffMode': None}]:
            with self.assertRaises(ValueError):
                self.review.update_settings({**m.DEFAULTS, **override})

    def test_diff_mode_is_shared_across_reviews_without_overwriting_other_defaults(self):
        worktree = self.root / 'other-review'
        self.git('worktree', 'add', '-b', 'other-review', str(worktree), 'main')
        other = m.Review(worktree, 'main', auto_rank=False)
        self.review.update_settings({'imageScale': 60})
        other.update_settings({'diffMode': 'unified'})
        self.assertEqual(self.review.state()['settings']['diffMode'], 'unified')
        self.assertEqual(other.settings['imageScale'], 60)
        restarted = m.Review(worktree, 'main', auto_rank=False)
        self.assertEqual(restarted.settings['diffMode'], 'unified')
        self.review.update_settings({'hideTests': False})
        self.assertEqual(other.state()['settings']['diffMode'], 'unified')
        with self.assertRaises(ValueError):
            self.review.update_settings({'unknown': True})
        self.assertEqual(m.read_json(self.review.store / 'settings.json', {})['diffMode'], 'unified')

    def test_interactions_are_immutable_and_do_not_change_head_or_index(self):
        self.git('add', 'Interactor.swift')
        self.write('Interactor.swift', 'let value = 3\n')
        head, staged = self.git('rev-parse', 'HEAD'), self.git('diff', '--cached')
        self.review.begin_iteration('user-1', 'Change the business calculation')
        self.review.begin_iteration('user-1', 'Internal retry must not add an iteration')
        self.write('Interactor.swift', 'let value = 4\n')
        self.write('new.txt', 'new file\n')
        self.review.finish_iteration('user-1', 'Changed calculation and added data', 'feat(test): update calculation', 'Update calculation and add data.\n\nValidation: tests.')
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.git('diff', '--cached'), staged)
        iteration = self.review.session['iterations'][0]
        self.assertEqual(self.git('show', iteration['before'] + ':Interactor.swift'), 'let value = 3')
        files, blobs, _, _ = self.review.view('user-1')
        file = next(f for f in files if f['path'] == 'Interactor.swift')
        self.assertEqual(blobs[file['id']]['old'], b'let value = 3\n')
        self.assertEqual(blobs[file['id']]['new'], b'let value = 4\n')
        self.write('Interactor.swift', 'let value = 99\n')
        self.review.refresh()
        self.assertEqual(self.review.view('user-1')[1][file['id']]['new'], b'let value = 4\n')
        self.review.finish_iteration('user-1', 'Completed same user turn after verification', 'feat(test): update calculation', 'Final change and tests.')
        self.assertEqual(len(self.review.session['iterations']), 1)
        self.assertEqual(self.review.view('user-1')[1][file['id']]['new'], b'let value = 99\n')

    def test_snapshots_start_from_the_worktree_index_but_record_the_worktree(self):
        self.write('Staged.swift', 'staged\n')
        self.git('add', 'Staged.swift')
        self.write('Staged.swift', 'edited after staging\n')
        self.git('rm', '-q', '--cached', 'Interactor.swift')
        self.write('new.txt', 'untracked\n')
        staged = self.git('diff', '--cached')
        tree = self.review.snapshot('seeded')
        self.assertEqual(self.git('diff', '--cached'), staged)
        self.assertEqual(self.git('show', tree + ':Staged.swift'), 'edited after staging')
        self.assertEqual(self.git('show', tree + ':Interactor.swift'), 'let value = 2')
        self.assertEqual(self.git('show', tree + ':new.txt'), 'untracked')
        Path(self.git('rev-parse', '--path-format=absolute', '--git-path', 'index')).unlink()
        self.assertEqual(self.review.snapshot('without-index'), tree)

    def test_snapshots_see_same_size_edits_made_while_the_index_was_written(self):
        # An edit in the same instant as the index write matches the entry's stat data; only the index's mtime marks it racy.
        self.git('config', 'core.trustctime', 'false')
        index, file, stamp = Path(self.git('rev-parse', '--path-format=absolute', '--git-path', 'index')), self.root / 'Interactor.swift', 1_700_000_000 * 10**9
        os.utime(file, ns=(stamp, stamp))
        self.git('add', 'Interactor.swift')
        os.utime(index, ns=(stamp, stamp))
        self.write('Interactor.swift', 'let value = 7\n')
        os.utime(file, ns=(stamp, stamp))
        self.assertEqual(self.git('show', self.review.snapshot('racy') + ':Interactor.swift'), 'let value = 7')

    def test_git_is_resolved_again_when_its_binary_disappears(self):
        with patch.object(m, 'GIT', '/missing/git'):
            self.assertEqual(Path(m.git_executable()).name, 'git')
            self.assertTrue(m.GIT == 'git' or os.access(m.GIT, os.X_OK))

    def test_cli_iterations_and_browser_comments_do_not_overwrite_each_other(self):
        browser = m.Review(self.root, 'main', auto_rank=False)
        self.review.begin_iteration('one', 'Change calculation')
        browser.session['comments'].append({'id': 'browser-comment', 'resolved': False})
        browser.save_session()
        self.write('Interactor.swift', 'let value = 3\n')
        self.review.finish_iteration('one', 'Changed', 'fix(test): calculation', 'Change calculation. Tests pass.')
        saved = m.read_json(self.review.store / f'{self.review.session_id}.json', {})
        self.assertEqual(saved['comments'][0]['id'], 'browser-comment')
        self.assertEqual(len(saved['iterations']), 1)
        self.assertNotIn('pendingIteration', saved)
        browser.session['viewed']['file'] = 'fingerprint'
        browser.save_session()
        saved = m.read_json(self.review.store / f'{self.review.session_id}.json', {})
        self.assertEqual(len(saved['iterations']), 1)
        self.assertEqual(saved['mergeDraft']['title'], 'fix(test): calculation')
        self.assertNotIn('pendingIteration', saved)

    def test_iteration_boundaries_and_historical_deletions(self):
        with self.assertRaisesRegex(ValueError, 'baseline'):
            self.review.finish_iteration('missing', 'Done', 'fix(test): change', 'Change and tests.')
        self.review.begin_iteration('one', 'Add a file')
        with self.assertRaisesRegex(ValueError, 'pending'):
            self.review.begin_iteration('two', 'Internal tool step')
        self.write('added.txt', 'first version\n')
        self.review.finish_iteration('one', 'Added file', 'feat(test): add file', 'Add file. Tests pass.')
        self.review.begin_iteration('two', 'Remove the file')
        (self.root / 'added.txt').unlink()
        self.review.finish_iteration('two', 'Removed file', 'fix(test): remove file', 'Remove obsolete file. Tests pass.')
        removed = self.review.view('two')[0][0]
        self.assertEqual((removed['path'], removed['status']), ('added.txt', 'D'))
        self.assertEqual(self.review.view('two')[1][removed['id']]['old'], b'first version\n')
        self.review.begin_iteration('three', 'Re-add the file')
        self.write('added.txt', 'second version\n')
        self.review.finish_iteration('three', 'Re-added file', 'fix(test): restore file', 'Restore file with updated behavior. Tests pass.')
        self.assertEqual(self.review.view('three')[1][removed['id']]['new'], b'second version\n')
        self.assertEqual(self.review.view('one')[1][removed['id']]['new'], b'first version\n')
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            self.review.state('../../outside')
        with self.assertRaises(ValueError):
            self.review.begin_iteration('../../outside', 'Bad ID')

    def simulator_metadata(self, udid='063F4A18-E330-4371-910E-D104A89F189B'):
        self.write('.worktree-simulator/simulator.env', f'WORKTREE_SIMULATOR_UDID={udid}\nWORKTREE_SIMULATOR_NAME=App\\ feature\n')
        return udid

    def test_simulator_metadata_is_local_validated_and_unavailable_after_cleanup(self):
        with patch.object(m.sys, 'platform', 'darwin'):
            self.assertIsNone(self.review.simulator())
            udid = self.simulator_metadata()
            with patch.dict(os.environ, {'WORKTREE_SIMULATOR_UDID': 'inherited-wrong-device'}):
                self.assertEqual(self.review.simulator(), {'id': udid, 'name': 'App feature', 'url': 'devices:///manage/select?id=' + udid})
            for invalid in ['$(touch /tmp/unsafe)', 'bad-id', '\"unterminated']:
                self.simulator_metadata(invalid)
                self.assertIsNone(self.review.simulator())
            (self.root / '.worktree-simulator/simulator.env').unlink()
            self.assertIsNone(self.review.simulator())
        with patch.object(m.sys, 'platform', 'linux'):
            self.simulator_metadata()
            self.assertIsNone(self.review.simulator())

    def test_open_simulator_boots_exact_device_and_uses_native_deep_link(self):
        udid = self.simulator_metadata()
        other = {'udid': '11111111-2222-3333-4444-555555555555', 'state': 'Shutdown', 'isAvailable': True}
        listed = {'devices': {'iOS': [other, {'udid': udid, 'state': 'Shutdown', 'isAvailable': True}]}}
        def result(value):
            return subprocess.CompletedProcess([], 0, json.dumps(value) if value is not None else '', '')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[result(listed), result(None), result(None)]) as run:
            self.assertEqual(self.review.open_simulator()['id'], udid)
            self.assertEqual(run.call_args_list[1].args[0], ['xcrun', 'simctl', 'boot', udid])
            self.assertEqual(run.call_args_list[2].args[0], ['/usr/bin/open', 'devices:///manage/select?id=' + udid])
        listed['devices']['iOS'][1]['state'] = 'Booted'
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[result(listed), result(None)]) as run:
            self.review.open_simulator()
            self.assertEqual(run.call_count, 2, 'Opening an already booted device must be repeatable')
        unavailable = {'devices': {'iOS': [{'udid': udid, 'state': 'Shutdown', 'isAvailable': False}]}}
        for output in [subprocess.CompletedProcess([], 1, '', 'Simulator service unavailable'), result({'devices': {}}), result(unavailable), result(None)]:
            with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', return_value=output) as run:
                with self.assertRaises(ValueError):
                    self.review.open_simulator()
                self.assertEqual(run.call_count, 1, 'Failure must never open a different device')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[result(listed), subprocess.CompletedProcess([], 1, '', 'No URL handler')]):
            with self.assertRaisesRegex(ValueError, 'No URL handler'):
                self.review.open_simulator()

    def test_trigger_dev_menu_shakes_only_the_assigned_booted_simulator(self):
        udid = self.simulator_metadata()
        listed = {'devices': {'iOS': [
            {'udid': '11111111-2222-3333-4444-555555555555', 'state': 'Booted'},
            {'udid': udid, 'state': 'Booted'},
        ]}}
        success = subprocess.CompletedProcess([], 0, '', '')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[
            subprocess.CompletedProcess([], 0, json.dumps(listed), ''),
            subprocess.CompletedProcess([], 0, json.dumps(listed), ''), success, success,
        ]) as run:
            self.assertEqual(self.review.trigger_dev_menu()['id'], udid)
            self.assertEqual(run.call_args_list[2].args[0], ['/usr/bin/open', 'devices:///manage/select?id=' + udid])
            self.assertEqual(run.call_args_list[3].args[0],
                             ['xcrun', 'simctl', 'spawn', udid, 'notifyutil', '-p', 'com.apple.UIKit.SimulatorShake'])
        listed['devices']['iOS'][1]['state'] = 'Shutdown'
        for devices, message in [(listed, 'not booted'), ({'devices': {}}, 'unavailable')]:
            with self.subTest(message=message), patch.object(m.sys, 'platform', 'darwin'), \
                    patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, json.dumps(devices), '')) as run:
                with self.assertRaisesRegex(ValueError, message):
                    self.review.trigger_dev_menu()
                self.assertEqual(run.call_count, 1)
        listed['devices']['iOS'][1]['state'] = 'Booted'
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[
            subprocess.CompletedProcess([], 0, json.dumps(listed), ''),
            subprocess.CompletedProcess([], 0, json.dumps(listed), ''), success,
            subprocess.CompletedProcess([], 1, '', 'Shake failed'),
        ]):
            with self.assertRaisesRegex(ValueError, 'Shake failed'):
                self.review.trigger_dev_menu()
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[
            subprocess.CompletedProcess([], 0, json.dumps(listed), ''),
            subprocess.CompletedProcess([], 0, json.dumps(listed), ''),
            subprocess.CompletedProcess([], 1, '', 'No URL handler'),
        ]) as run:
            with self.assertRaisesRegex(ValueError, 'No URL handler'):
                self.review.trigger_dev_menu()
            self.assertEqual(run.call_count, 3, 'Failure to open must not send a shake')
        (self.root / '.worktree-simulator/simulator.env').unlink()
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'no assigned'):
                self.review.trigger_dev_menu()
            run.assert_not_called()

    def write_movie(self, name, seconds=2, **options):
        path = self.homes / name
        path.write_bytes(movie(seconds, **options))
        return path

    def test_movie_duration_reads_finished_headers_and_rejects_unfinished_recordings(self):
        self.assertEqual(m.movie_duration(self.write_movie('short.mov', 12.5)), 12.5)
        self.assertEqual(m.movie_duration(self.write_movie('long.mp4', 3, long=True, timescale=90000)), 3)
        complete = movie(5)
        for name, data in [('unfinished.mov', complete[:28]), ('truncated.mov', complete[:-20]), ('text.mov', b'not a movie at all')]:
            (self.homes / name).write_bytes(data)
            self.assertIsNone(m.movie_duration(self.homes / name), name)

    def test_demos_attach_to_the_current_interaction_and_follow_review_scopes(self):
        self.review.begin_iteration('one', 'Add a reorder button')
        source = self.write_movie('reorder.mov', 7.5)
        first = self.review.add_demo('  Reorder from history  ', source)
        self.assertEqual((first['title'], first['iteration'], first['source'], first['durationSeconds']), ('Reorder from history', 'one', 'file', 7.5))
        stored = self.review.store / 'demos' / self.review.session_id / first['file']
        self.assertEqual(stored.read_bytes(), source.read_bytes())
        self.assertTrue(source.exists(), 'Attaching a file copies it')
        self.assertTrue(stored.is_relative_to(Path(self.git('rev-parse', '--path-format=absolute', '--git-common-dir'))), 'Demos stay outside the diff')
        self.review.finish_iteration('one', 'Added', 'feat(test): reorder', 'Reorder')
        self.review.begin_iteration('two', 'Handle a failed reorder')
        second = self.review.add_demo('Reorder fails offline', self.write_movie('failure.mp4', 3))
        self.review.finish_iteration('two', 'Handled', 'feat(test): reorder', 'Reorder')
        outside = self.review.add_demo('Outside an interaction', self.write_movie('outside.m4v'))
        self.assertIsNone(outside['iteration'], 'A demo outside an interaction is never attributed to one')
        titles = lambda scope: [d['title'] for d in self.review.state(scope)['demos']['items']]
        self.assertEqual(titles(None), ['Reorder from history', 'Reorder fails offline', 'Outside an interaction'])
        self.assertEqual(titles('one'), ['Reorder from history'])
        self.assertEqual(titles('two'), ['Reorder fails offline'])
        self.assertEqual(titles('thread'), ['Reorder from history', 'Reorder fails offline'])
        self.assertEqual(self.review.state('two')['demos']['total'], 3)
        restarted = m.Review(self.root, 'main')
        self.assertEqual([d['id'] for d in restarted.saved_demos()], [first['id'], second['id'], outside['id']])
        self.assertTrue(all(d['available'] for d in restarted.state()['demos']['items']))
        for title, path in [('Notes', self.homes / 'notes.txt'), ('', source), ('Two\nlines', source),
                            ('Unfinished', self.homes / 'unfinished.mov'), ('Missing', self.homes / 'missing.mov')]:
            if path.name in ('notes.txt', 'unfinished.mov'):
                path.write_bytes(movie(1)[:28])
            with self.assertRaises(ValueError, msg=title):
                restarted.add_demo(title, path)
        self.assertEqual(len(restarted.saved_demos()), 3, 'Rejected movies are never kept')
        restarted.remove_demo(first['id'])
        self.assertFalse(stored.exists())
        self.assertEqual([d['id'] for d in restarted.saved_demos()], [second['id'], outside['id']])
        with self.assertRaisesRegex(ValueError, 'Unknown demo'):
            restarted.remove_demo(first['id'])

    def test_demo_reminder_follows_configured_ui_paths_and_the_agents_reason(self):
        self.write('App/Screen.swift', 'struct Screen {}\n')
        self.write('App/ScreenTests.swift', 'final class ScreenTests {}\n')
        self.review.refresh()
        self.assertEqual(self.review.demo_state()['uiPaths'], [], 'Without configured paths no demo is expected')
        self.assertIsNone(self.review.demo_reminder())
        self.write('.config/local-review.toml', "[demos]\npaths = ['^App/']\n")
        self.review.refresh()
        self.assertEqual(self.review.demo_state()['uiPaths'], ['App/Screen.swift'], 'Tests never require a demo')
        self.assertRegex(self.review.demo_reminder(), r'^1 changed file affects the app UI')
        self.review.skip_demo('Renames a private type; nothing on screen changes.')
        self.assertIsNone(self.review.demo_reminder())
        self.assertEqual(self.review.state()['demos']['skipped']['reason'], 'Renames a private type; nothing on screen changes.')
        with self.assertRaises(ValueError):
            self.review.skip_demo('   ')
        self.review.edit_session(lambda session: session.pop('demoSkipped'))
        self.review.add_demo('Screen appears', self.write_movie('screen.mov'))
        self.assertIsNone(self.review.demo_reminder())
        recording = {'title': 'Error state', 'startedAt': 'now', 'device': 'App feature', 'running': True}
        with patch.object(m.Review, 'demo_recording', return_value=recording):
            self.assertRegex(self.review.demo_reminder(), 'Error state" is still recording')

    def test_open_demos_plays_stored_files_in_quicktime_only(self):
        first = self.review.add_demo('Happy path', self.write_movie('happy.mov'))
        second = self.review.add_demo('Empty state', self.write_movie('empty.mp4'))
        directory = self.review.store / 'demos' / self.review.session_id
        real_run, opened = subprocess.run, []
        def run(args, **options):
            if args[0] != '/usr/bin/open':
                return real_run(args, **options)
            opened.append(args)
            return subprocess.CompletedProcess(args, 0, '', '')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=run):
            self.assertEqual(self.review.open_demos([first['id'], second['id'], first['id']]), {'opened': 2})
            self.assertEqual(opened, [['/usr/bin/open', '-a', 'QuickTime Player', str(directory / first['file']), str(directory / second['file'])]])
            for ids in [[], 'all', ['../outside'], [first['id'], 'unknown']]:
                with self.assertRaises(ValueError):
                    self.review.open_demos(ids)
            (directory / second['file']).unlink()
            with self.assertRaisesRegex(ValueError, 'missing'):
                self.review.open_demos([second['id']])
            self.assertFalse(self.review.state()['demos']['items'][1]['available'])
            self.assertEqual(len(opened), 1, 'Invalid requests never open anything')
            m.register_review(self.review)
            server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
            server.registry = m.ReviewRegistry(self.review.store)
            server.token, server.version, server.assets = 'demo-token', 'test-version', {}
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            url = f'http://127.0.0.1:{server.server_port}/api/demos/open?review={self.review.session_id}'
            request = urllib.request.Request(url, data=json.dumps({'ids': [first['id']]}).encode(),
                                             headers={'X-Review-Token': 'demo-token', 'Content-Type': 'application/json'})
            with urllib.request.urlopen(request) as response:
                self.assertEqual(json.load(response), {'opened': 1})
            self.assertEqual(opened[-1][-1], str(directory / first['file']))
        with patch.object(m.sys, 'platform', 'linux'), self.assertRaisesRegex(ValueError, 'macOS'):
            self.review.open_demos([first['id']])

    def fake_appearance(self, value):
        """Stands in for `simctl ui <udid> appearance [dark|light]` and records every change."""
        device = {'value': value, 'set': []}
        def simctl(review, *args):
            if args[0] != 'ui':
                raise AssertionError(f'Unexpected simctl call {args}')
            if len(args) == 4:
                device['set'].append(args[3])
                device['value'] = args[3]
            return device['value'] + '\n'
        stub = patch.object(m.Review, 'simctl', autospec=True, side_effect=simctl)
        stub.start()
        self.addCleanup(stub.stop)
        return device

    def test_simulator_recording_starts_on_the_worktree_device_and_attaches_on_stop(self):
        udid = self.simulator_metadata()
        simulator = {'id': udid, 'name': 'App feature', 'url': ''}
        real_popen, launched = subprocess.Popen, []
        def recorder(args, **options):
            if args[0] != 'xcrun':
                return real_popen(args, **options)  # subprocess.run uses Popen too
            launched.append(args)
            return real_popen([sys.executable, '-c', FAKE_RECORDER, *args[1:]], **options)
        self.review.begin_iteration('demo', 'Show the new screen')
        directory = self.review.store / 'demos' / self.review.session_id
        appearance = self.fake_appearance('light')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'Popen', side_effect=recorder), \
                patch.object(m.Review, 'simulator_device', return_value=(simulator, {'state': 'Shutdown'})):
            with self.assertRaisesRegex(ValueError, 'not booted'):
                self.review.start_demo_recording('Open the screen')
            self.assertEqual(launched, [])
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'Popen', side_effect=recorder), \
                patch.object(m.Review, 'simulator_device', return_value=(simulator, {'state': 'Booted'})):
            recording = self.review.start_demo_recording('Open the screen')
            self.assertEqual(launched[0][:6], ['xcrun', 'simctl', 'io', udid, 'recordVideo', '--codec=h264'])
            self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
            self.assertEqual(self.review.state()['demos']['recording']['title'], 'Open the screen')
            with self.assertRaisesRegex(ValueError, 'still recording'):
                self.review.start_demo_recording('Another scenario')
            self.assertRegex(self.review.demo_reminder(), 'still recording')
            demo = m.Review(self.root, 'main').stop_demo_recording()
            self.assertFalse(m.process_alive(recording['pid']))
            self.assertEqual((demo['title'], demo['iteration'], demo['source'], demo['device'], demo['durationSeconds'], demo['appearance']),
                             ('Open the screen', 'demo', 'simulator', 'App feature', 4.25, 'dark'))
            self.assertEqual(appearance, {'value': 'light', 'set': ['dark', 'light']}, 'Recording defaults to dark and restores the device afterwards')
            self.assertEqual(sorted(p.name for p in directory.iterdir()), [demo['file']], 'Recorder files are cleaned up')
            self.assertIsNone(self.review.state()['demos']['recording'])
            with self.assertRaisesRegex(ValueError, 'No demo is recording'):
                self.review.stop_demo_recording()
        def failing(args, **options):
            if args[0] != 'xcrun':
                return real_popen(args, **options)
            return real_popen([sys.executable, '-c', 'import sys; sys.stderr.write("Invalid device state"); sys.exit(1)'], **options)
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'Popen', side_effect=failing), \
                patch.object(m.Review, 'simulator_device', return_value=(simulator, {'state': 'Booted'})):
            with self.assertRaisesRegex(ValueError, 'Invalid device state'):
                self.review.start_demo_recording('Broken recorder')
            self.assertFalse((directory / 'recording.json').exists())
        # A reused PID is never signalled, and a recording that never produced a movie is discarded.
        m.write_json(directory / 'recording.json', {'id': 'f' * 16, 'title': 'Lost', 'pid': os.getpid(),
                     'path': str(directory / 'recording-lost.mov'), 'log': str(directory / 'recording-lost.log'), 'iteration': None})
        self.assertFalse(self.review.demo_recording()['running'])
        with self.assertRaisesRegex(ValueError, 'without a movie'):
            self.review.stop_demo_recording()
        self.assertFalse((directory / 'recording.json').exists())
        self.assertEqual([d['title'] for d in self.review.saved_demos()], ['Open the screen'])

    def fake_recording(self, simulator, state='Booted'):
        """Patches simctl recordVideo with FAKE_RECORDER on a device in state; other simctl calls go to the test's own stub."""
        real_popen = subprocess.Popen
        def recorder(args, **options):
            if args[0] != 'xcrun':
                return real_popen(args, **options)
            return real_popen([sys.executable, '-c', FAKE_RECORDER, *args[1:]], **options)
        for stub in (patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'Popen', side_effect=recorder),
                     patch.object(m.Review, 'simulator_device', return_value=(simulator, {'state': state}))):
            stub.start()
            self.addCleanup(stub.stop)

    def test_demo_checks_attach_to_the_running_recording_in_time_order(self):
        simulator = {'id': self.simulator_metadata(), 'name': 'App feature', 'url': ''}
        directory = self.review.store / 'demos' / self.review.session_id
        self.assertEqual(self.review.add_demo_check('Nothing is recording', 'pass'), {'attached': False}, 'Drivers check unconditionally')
        for text, result, detail in [('', 'pass', None), ('Two\nlines', 'pass', None), ('x' * 301, 'pass', None),
                                     ('Valid', 'skipped', None), ('Valid', 'fail', 'x' * 2001)]:
            with self.assertRaises(ValueError, msg=text[:20]):
                self.review.add_demo_check(text, result, detail)
        self.fake_appearance('dark')
        self.fake_recording(simulator)
        recording = self.review.start_demo_recording('Reorder')
        self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
        started = datetime.fromisoformat(recording['startedAt'])
        m.write_json(directory / 'recording.json', {**recording, 'startedAt': (started - timedelta(seconds=6.4)).isoformat()})
        attached = self.review.add_demo_check('  Total shows $12  ', 'pass', '  ')
        self.assertEqual((attached['attached'], attached['demo']), (True, 'Reorder'))
        self.assertTrue(6.4 <= attached['at'] < 9, attached)
        m.write_json(directory / 'recording.json', {**recording, 'startedAt': (started - timedelta(seconds=2)).isoformat()})
        threads = [threading.Thread(target=self.review.add_demo_check, args=(f'Row {index} appears', 'fail' if index % 3 == 0 else 'pass'),
                                    kwargs={'detail': f'Row {index} missing' if index % 3 == 0 else None}) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        demo = m.Review(self.root, 'main').stop_demo_recording()
        checks = demo['checks']
        self.assertEqual(len(checks), 9, 'Concurrent checks never drop one')
        self.assertEqual(checks[-1], {'at': attached['at'], 'text': 'Total shows $12', 'result': 'pass'}, 'Checks sort by time; a blank detail is dropped')
        self.assertEqual(sorted(c['text'] for c in checks[:-1]), [f'Row {index} appears' for index in range(8)])
        self.assertEqual({c['text']: c.get('detail') for c in checks if c['result'] == 'fail'},
                         {'Row 0 appears': 'Row 0 missing', 'Row 3 appears': 'Row 3 missing', 'Row 6 appears': 'Row 6 missing'})
        self.assertEqual(self.review.state()['demos']['items'][0]['checks'], checks)
        self.assertEqual(sorted(p.name for p in directory.iterdir()), [demo['file']], 'The checks file is cleaned up with the recorder files')
        self.assertEqual(self.review.add_demo_check('Too late', 'pass'), {'attached': False})
        self.assertEqual(sorted(p.name for p in directory.iterdir()), [demo['file']], 'A late check leaves nothing behind')
        self.assertRegex(self.review.demo_reminder(), r'^1 demo has failed checks: "Reorder" \(3 failed\)\. ')
        plain = self.review.add_demo('Empty state', self.write_movie('empty.mov'))
        self.assertNotIn('checks', plain, 'Demos without checks keep their earlier shape')
        # An interrupted recording discards its checks with its other files.
        m.write_json(directory / 'recording.json', {'id': 'f' * 16, 'title': 'Lost', 'pid': os.getpid(), 'path': str(directory / 'recording-lost.mov'),
                                                    'log': str(directory / 'recording-lost.log'), 'iteration': None})
        (directory / f'recording-{"f" * 16}.checks.jsonl').write_text('{"at": 1, "text": "x", "result": "pass"}\n')
        with self.assertRaisesRegex(ValueError, 'without a movie'):
            self.review.stop_demo_recording()
        self.assertFalse((directory / f'recording-{"f" * 16}.checks.jsonl').exists())

    def test_demo_check_cli_requires_a_result_and_reports_when_nothing_records(self):
        argv = ['server.py', '--repo', str(self.root), '--demo-check', 'Total shows', '--result', 'pass', '--detail', 'Seen']
        with patch.object(sys, 'argv', argv), patch('sys.stdout', new=io.StringIO()) as output:
            m.main()
        self.assertEqual(json.loads(output.getvalue()), {'attached': False})
        for invalid in (['--demo-check', 'Total shows'], ['--result', 'pass'], ['--stop-demo', '--detail', 'x'],
                        ['--demo-check', 'x', '--result', 'maybe'], ['--demo-check', '', '--result', 'pass']):
            with patch.object(sys, 'argv', ['server.py', '--repo', str(self.root), *invalid]), patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit, msg=invalid):
                    m.main()

    def test_recording_appearance_follows_the_flag_then_config_and_rejects_others(self):
        simulator = {'id': self.simulator_metadata(), 'name': 'App feature', 'url': ''}
        self.assertEqual(self.review.config['demos']['appearance'], 'dark')
        self.write('.config/local-review.toml', "[demos]\nappearance = 'light'\n")
        self.assertEqual(m.load_config(self.root)['demos']['appearance'], 'light')
        for invalid in ["[demos]\nappearance = 'sepia'\n", "[demos]\nappearance = 1\n"]:
            self.write('.config/local-review.toml', invalid)
            with self.assertRaisesRegex(ValueError, 'dark or light'):
                m.load_config(self.root)
        self.write('.config/local-review.toml', "[demos]\nappearance = 'light'\n")
        review = m.Review(self.root, 'main')
        device = self.fake_appearance('light')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.Review, 'simulator_device', return_value=(simulator, {'state': 'Booted'})), \
                patch.object(m.subprocess, 'Popen', side_effect=OSError('recorder not started')):
            for flag in [None, 'dark']:
                with self.assertRaisesRegex(OSError, 'recorder not started'):
                    review.start_demo_recording('Scenario', flag)
            with self.assertRaisesRegex(ValueError, 'dark or light'):
                review.start_demo_recording('Scenario', 'sepia')
        self.assertEqual(device, {'value': 'light', 'set': ['dark', 'light']},
                         'The configured appearance leaves a matching device alone, the flag overrides it, and a failed start restores it')
        device.update(value='unsupported', set=[])
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.Review, 'simulator_device', return_value=(simulator, {'state': 'Booted'})), \
                patch.object(m.subprocess, 'Popen', side_effect=OSError('recorder not started')):
            with self.assertRaisesRegex(OSError, 'recorder not started'):
                review.start_demo_recording('Scenario', 'dark')
        self.assertEqual(device['set'], [], 'Runtimes without an appearance setting still record')

    def test_fixed_status_bar_leaves_an_override_already_on_the_device_alone(self):
        simulator = {'id': self.simulator_metadata(), 'name': 'App feature', 'url': ''}
        device = self.fake_device()
        self.fake_recording(simulator)
        device['statusBar'] = ['Battery State: 2, Battery Level: 50, Not Charging: 0']
        recording = self.review.start_demo_recording('Someone else\'s override', 'light', 'fixed')
        self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
        self.assertIsNone(recording['statusBar'])
        demo = self.review.stop_demo_recording()
        self.assertEqual((demo['statusBar'], device['changes']), (None, []), 'An existing override is neither replaced nor cleared')
        device['statusBar'] = []
        recording = self.review.start_demo_recording('No override yet', 'light', 'fixed')
        self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
        self.assertEqual(self.review.stop_demo_recording()['statusBar'], 'fixed')
        self.assertEqual(device['changes'], [('override', *m.FIXED_STATUS_BAR), ('clear',)])
        for listed, overridden in [('Current Status Bar Overrides:\n=============================\n', False),
                                   ('Current Status Bar Overrides:\n=============================\nTime: 10:10\n', True),
                                   ('', False)]:
            with patch.object(m.Review, 'simctl', return_value=listed):
                self.assertEqual(self.review.status_bar_overridden(simulator['id']), overridden, listed)

    def fake_device(self, appearance='light', text_size='large'):
        """Stands in for simctl ui appearance and content_size, and status_bar; records every change. text_size None has no content size."""
        device = {'appearance': appearance, 'textSize': text_size, 'statusBar': [], 'changes': []}
        def simctl(review, *args):
            if args[0] == 'status_bar' and args[2] == 'list':
                return 'Current Status Bar Overrides:\n=============================\n' + ''.join(line + '\n' for line in device['statusBar'])
            if args[0] == 'status_bar':
                device['changes'].append(args[2:])
                device['statusBar'] = ['Time: 09:41'] if args[2] == 'override' else []
                return ''
            if args[0] != 'ui' or args[2] not in ('appearance', 'content_size'):
                raise AssertionError(f'Unexpected simctl call {args}')
            key = 'appearance' if args[2] == 'appearance' else 'textSize'
            if device[key] is None:
                raise ValueError('simctl failed: Unrecognized subcommand')
            if len(args) == 4:
                device['changes'].append(args[2:])
                device[key] = args[3]
            return device[key] + '\n'
        stub = patch.object(m.Review, 'simctl', autospec=True, side_effect=simctl)
        stub.start()
        self.addCleanup(stub.stop)
        return device

    def test_recording_conditions_fix_the_status_bar_and_text_size_then_restore_them(self):
        simulator = {'id': self.simulator_metadata(), 'name': 'App feature', 'url': ''}
        self.assertEqual((self.review.config['demos']['status-bar'], self.review.config['demos']['text-size']), ('live', ''))
        self.write('.config/local-review.toml', "[demos]\nstatus-bar = 'fixed'\ntext-size = 'accessibility-large'\n")
        self.assertEqual(m.load_config(self.root)['demos']['text-size'], 'accessibility-large')
        for invalid, message in [("[demos]\nstatus-bar = 'frozen'\n", 'fixed or live'), ("[demos]\ntext-size = 'huge'\n", 'text-size'),
                                 ("[demos]\ntext-size = 3\n", 'text-size')]:
            self.write('.config/local-review.toml', invalid)
            with self.assertRaisesRegex(ValueError, message):
                m.load_config(self.root)
        self.write('.config/local-review.toml', '')
        device = self.fake_device()
        self.fake_recording(simulator)
        recording = self.review.start_demo_recording('Default conditions', 'light')
        self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
        demo = self.review.stop_demo_recording()
        self.assertEqual((demo['statusBar'], demo['textSize'], device['changes']), ('live', None, []), 'By default nothing on the device changes')
        with patch.object(m.time, 'sleep') as sleep:
            recording = self.review.start_demo_recording('Large text', 'light', 'fixed', 'accessibility-large')
            self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
            self.assertIn(unittest.mock.call(.5), sleep.call_args_list, 'The app settles before the first frame')
        self.assertEqual(device['changes'], [('override', *m.FIXED_STATUS_BAR), ('content_size', 'accessibility-large')])
        self.assertEqual(m.FIXED_STATUS_BAR[:2], ('--time', '9:41'))
        self.assertEqual({key: self.review.state()['demos']['recording'][key] for key in ('statusBar', 'textSize')},
                         {'statusBar': 'fixed', 'textSize': 'accessibility-large'})
        demo = m.Review(self.root, 'main').stop_demo_recording()
        self.assertEqual((demo['statusBar'], demo['textSize'], demo['appearance']), ('fixed', 'accessibility-large', 'light'))
        self.assertEqual(device['changes'][2:], [('clear',), ('content_size', 'large')], 'Stopping clears the override and restores the text size')
        self.assertEqual(device['textSize'], 'large')
        self.assertNotIn('statusBar', self.review.add_demo('From a file', self.write_movie('file.mov')), 'Attached movies have no known conditions')
        device['changes'].clear()
        with patch.object(m.subprocess, 'Popen', side_effect=OSError('recorder not started')):
            with self.assertRaisesRegex(OSError, 'recorder not started'):
                self.review.start_demo_recording('Scenario', 'dark', 'fixed', 'extra-small')
        self.assertEqual(device['changes'], [('appearance', 'dark'), ('override', *m.FIXED_STATUS_BAR), ('content_size', 'extra-small'),
                                             ('appearance', 'light'), ('clear',), ('content_size', 'large')], 'A failed start restores every condition')
        device.update(textSize=None, changes=[])
        recording = self.review.start_demo_recording('Old runtime', 'light', None, 'small')
        self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
        self.assertIsNone(recording['textSize'], 'Runtimes without a content size still record')
        self.review.stop_demo_recording()
        self.assertEqual(device['changes'], [])
        for invalid in [('live', 'huge'), ('frozen', None)]:
            with self.assertRaises(ValueError):
                self.review.start_demo_recording('Scenario', 'dark', *invalid)
        for flags in (['--status-bar', 'fixed'], ['--text-size', 'large'], ['--record-demo', 'x', '--text-size', 'huge']):
            with patch.object(sys, 'argv', ['server.py', '--repo', str(self.root), *flags]), patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit, msg=flags):
                    m.main()

    def test_demo_verify_runs_before_recording_and_refuses_an_app_that_fails_it(self):
        simulator = {'id': self.simulator_metadata(), 'name': 'App feature', 'url': ''}
        script = self.homes / 'verify.py'
        script.write_text('import os, sys, time\n'
                          'open(os.environ["VERIFY_SEEN"], "w").write(os.getcwd() + " " + sys.argv[1])\n'
                          'mode = sys.argv[2]\n'
                          'print("Build 1.2 (45)")\n'
                          'if mode == "pass": print("App 1.2 (45) installed, launched in 0.8 s  \\n\\n")\n'
                          'if mode == "long": print("x" * 400)\n'
                          'if mode == "fail": print("log: " + "y" * 3000); sys.stderr.write("Not installed\\n"); sys.exit(3)\n'
                          'if mode == "hang": sys.stdout.flush(); time.sleep(60)\n')
        seen = self.homes / 'verify-seen'
        configure = lambda mode: self.write('.config/local-review.toml', f"[demos]\nverify = [{json.dumps(sys.executable)}, {json.dumps(str(script))}, '{{udid}}', '{mode}']\n")
        self.write('.config/local-review.toml', "[demos]\nverify = 'make verify'\n")
        with self.assertRaisesRegex(ValueError, 'verify .* must be a list of strings'):
            m.load_config(self.root)
        device = self.fake_device()
        self.fake_recording(simulator)
        with patch.dict(os.environ, {'VERIFY_SEEN': str(seen)}):
            configure('pass')
            recording = m.Review(self.root, 'main').start_demo_recording('Verified', 'dark')
            self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
            self.assertEqual(seen.read_text(), f'{self.root.resolve()} {simulator["id"]}', 'It runs in the worktree with the simulator UDID')
            self.assertEqual(self.review.state()['demos']['recording']['verified'], 'App 1.2 (45) installed, launched in 0.8 s')
            demo = self.review.stop_demo_recording()
            self.assertEqual(demo['verified'], 'App 1.2 (45) installed, launched in 0.8 s', 'The last non-empty line describes the check')
            configure('long')
            recording = m.Review(self.root, 'main').start_demo_recording('Long line', 'light')
            self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
            self.assertEqual(self.review.stop_demo_recording()['verified'], 'x' * 300)
            device['changes'].clear()
            configure('fail')
            with self.assertRaises(ValueError) as refused:
                m.Review(self.root, 'main').start_demo_recording('Broken build', 'dark')
            message = str(refused.exception)
            self.assertTrue(message.startswith('The app on App feature did not pass [demos] verify: '), message)
            self.assertTrue(message.endswith('y' * 100 + '\nNot installed'), message[-200:])
            self.assertLess(len(message), 2100)
            configure('hang')
            with patch.object(m, 'DEMO_VERIFY_TIMEOUT', 1):
                started = time.monotonic()
                with self.assertRaisesRegex(ValueError, r'did not pass \[demos\] verify: timed out after 1 s\nBuild 1\.2'):
                    m.Review(self.root, 'main').start_demo_recording('Hanging check', 'dark')
                self.assertLess(time.monotonic() - started, 20)
            self.write('.config/local-review.toml', f"[demos]\nverify = ['/nonexistent/verify-app']\n")
            with self.assertRaisesRegex(ValueError, 'did not pass \\[demos\\] verify: .*nonexistent'):
                m.Review(self.root, 'main').start_demo_recording('Missing tool', 'dark')
        self.assertEqual(device['changes'], [], 'A refused recording changes nothing on the device')
        self.assertFalse((self.review.store / 'demos' / self.review.session_id / 'recording.json').exists())
        self.assertNotIn('verified', self.review.add_demo('From a file', self.write_movie('file.mov')))
        self.write('.config/local-review.toml', '')
        recording = m.Review(self.root, 'main').start_demo_recording('Unverified', 'dark')
        self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
        self.assertNotIn('verified', self.review.stop_demo_recording(), 'Without [demos] verify nothing runs or is stored')

    def serve(self, review=None):
        """A registry server on a free port for this test's review."""
        review = review or self.review
        m.register_review(review)
        server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        server.registry = m.ReviewRegistry(review.store)
        server.token, server.version, server.assets = 'test-token', 'test-version', {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, path, headers=None, data=None):
        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}{path}', data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, dict(error.headers), error.read()

    def test_demo_movies_stream_by_signed_url_with_byte_ranges(self):
        self.review.add_demo('Happy path', self.write_movie('happy.mov'))
        server = self.serve()
        api = {'X-Review-Token': 'test-token'}
        status, _, body = self.request(server, f'/api/state?review={self.review.session_id}', api)
        demo = json.loads(body)['demos']['items'][0]
        stored = (self.review.store / 'demos' / self.review.session_id / demo['file']).read_bytes()
        self.assertRegex(demo['src'], rf'^/demo\?review={self.review.session_id}&id={demo["id"]}&key=[0-9a-f]{{32}}$')
        self.assertNotIn('test-token', demo['src'], 'The page token never appears in a media URL')
        status, headers, body = self.request(server, demo['src'])
        self.assertEqual((status, headers['Content-Type'], headers['Accept-Ranges'], body), (200, 'video/mp4', 'bytes', stored))
        for header, expected in [('bytes=0-9', stored[:10]), ('bytes=10-', stored[10:]), ('bytes=-8', stored[-8:]), (f'bytes=5-{len(stored) + 50}', stored[5:])]:
            status, headers, body = self.request(server, demo['src'], {'Range': header})
            self.assertEqual((status, body), (206, expected), header)
            self.assertTrue(headers['Content-Range'].endswith(f'/{len(stored)}'), header)
        for header in [f'bytes={len(stored)}-', 'bytes=9-2', 'bytes=-', 'items=0-1']:
            status, headers, _ = self.request(server, demo['src'], {'Range': header})
            self.assertEqual((status, headers['Content-Range']), (416, f'bytes */{len(stored)}'), header)
        other = m.Review(self.root, 'main')
        other.media_secret = b'another-server'
        self.assertNotEqual(other.demo_source(demo['id']), demo['src'], 'Keys depend on the serving token')
        forged = demo['src'][:-32] + '0' * 32
        for path, expected in [(forged, 403), (demo['src'].replace('&key=', '&ignored='), 403),
                               (demo['src'].replace(demo['id'], 'f' * 16), 403)]:
            self.assertEqual(self.request(server, path)[0], expected, path)
        unsigned = m.Review(self.root, 'main')
        self.assertIsNone(unsigned.state()['demos']['items'][0]['src'], 'Without a server there is nothing to play')
        (self.review.store / 'demos' / self.review.session_id / demo['file']).unlink()
        self.assertEqual(self.request(server, demo['src'])[0], 404)

    def test_demo_app_log_is_collected_on_stop_served_signed_and_never_costs_the_movie(self):
        simulator = {'id': self.simulator_metadata(), 'name': 'App feature', 'url': ''}
        directory = self.review.store / 'demos' / self.review.session_id
        predicate = 'subsystem == "com.example.app"'
        self.write('.config/local-review.toml', "[demos]\nlog = 1\n")
        with self.assertRaisesRegex(ValueError, 'log predicate'):
            m.load_config(self.root)
        self.write('.config/local-review.toml', '')
        self.fake_device()
        self.fake_recording(simulator)
        real_run, shown = subprocess.run, []
        log = {'output': b'Timestamp               Ty Process[PID:TID]\n2026-12-16 10:00:01.000 I  App[1:2] Loaded cart\n2026-12-16 10:00:02.000 E  App[1:2] Banner hidden',
               'code': 0, 'error': None, 'during': None}
        def run(args, **options):
            if args[:3] != ['xcrun', 'simctl', 'spawn']:
                return real_run(args, **options)
            shown.append(args)
            if log['during']:
                log['during']()
            if log['error']:
                raise log['error']
            options['stdout'].write(log['output'])
            return subprocess.CompletedProcess(args, log['code'], None, b'log: Invalid predicate' if log['code'] else b'')
        stub = patch.object(m.subprocess, 'run', side_effect=run)
        stub.start()
        self.addCleanup(stub.stop)
        stops = []
        def record(title):
            review = m.Review(self.root, 'main')
            recording = review.start_demo_recording(title, 'light')
            self.addCleanup(lambda: m.process_alive(recording['pid']) and os.kill(recording['pid'], 9))
            stops.append(time.time())
            return recording, review.stop_demo_recording()
        recording, demo = record('Without a predicate')
        self.assertEqual((shown, 'log' in demo, 'logError' in demo), ([], False, False), 'Without [demos] log nothing is read')
        self.write('.config/local-review.toml', f"[demos]\nlog = '{predicate}'\n")
        recording, demo = record('Cart')
        start = m.datetime.fromisoformat(recording['startedAt']).astimezone().strftime('%Y-%m-%d %H:%M:%S')
        end = shown[-1][shown[-1].index('--end') + 1]
        self.assertEqual(shown[-1], ['xcrun', 'simctl', 'spawn', simulator['id'], 'log', 'show', '--style', 'compact', '--info',
                                     '--start', start, '--end', end, '--predicate', predicate])
        ends = {m.datetime.fromtimestamp(second).strftime('%Y-%m-%d %H:%M:%S') for second in range(int(stops[-1]), int(stops[-1]) + 3)}
        self.assertIn(end, ends, 'The log ends when the stop began, rounded up to the next second, before the device is restored')
        self.assertEqual(demo['log'], {'file': demo['id'] + '.log', 'bytes': len(log['output']), 'lines': 3})
        self.assertEqual((directory / demo['log']['file']).read_bytes(), log['output'])
        listed = next(d for d in self.review.demo_state()['items'] if d['id'] == demo['id'])
        self.assertEqual(listed['log']['path'], str(directory / demo['log']['file']), 'Agents get the absolute path')
        self.assertIsNone(listed['logSrc'], 'Without a server there is nothing to open')
        server, api = self.serve(), {'X-Review-Token': 'test-token'}
        items = json.loads(self.request(server, f'/api/state?review={self.review.session_id}', api)[2])['demos']['items']
        source = next(d for d in items if d['id'] == demo['id'])['logSrc']
        self.assertRegex(source, rf'^/demo-log\?review={self.review.session_id}&id={demo["id"]}&key=[0-9a-f]{{32}}$')
        status, headers, body = self.request(server, source)
        self.assertEqual((status, headers['Content-Type'], body), (200, 'text/plain; charset=utf-8', log['output']))
        for path in [source[:-32] + '0' * 32, source.replace('&key=', '&ignored='), source.replace(demo['id'], 'f' * 16)]:
            self.assertEqual(self.request(server, path)[0], 403, path)
        movie_source = next(d for d in items if d['id'] == demo['id'])['src']
        plain = next(d for d in items if 'log' not in d)
        self.assertEqual(self.request(server, movie_source.replace('/demo?', '/demo-log?').replace(demo['id'], plain['id'])
                                      .replace(movie_source.rsplit('=', 1)[1], plain['src'].rsplit('=', 1)[1]))[0], 404, 'A demo without a log has none to serve')
        with patch.object(m, 'MAX_DEMO_LOG', 60):
            _, truncated = record('Long log')
        text = (directory / truncated['log']['file']).read_text()
        self.assertRegex(text.splitlines()[0], r'^\[Truncated: the log had 0\.0 MB, this file keeps its last 0\.0 MB\]$')
        self.assertEqual(text.splitlines()[1:], ['2026-12-16 10:00:02.000 E  App[1:2] Banner hidden'], 'The end of the log is kept from a line start')
        def next_recording_starts():
            m.write_json(directory / 'recording.json', {'id': 'e' * 16, 'title': 'Next scenario', 'pid': os.getpid(),
                                                        'path': str(directory / 'recording-next.mov'), 'log': str(directory / 'recording-next.log')})
        log['during'] = next_recording_starts
        _, overlapped = record('Overlapping start')
        log['during'] = None
        self.assertEqual(m.read_json(directory / 'recording.json', None)['id'], 'e' * 16,
                         'A recording started while the log was read keeps its metadata')
        (directory / 'recording.json').unlink()
        self.review.remove_demo(overlapped['id'])
        log['code'] = 1
        _, failed = record('Bad predicate')
        self.assertEqual((failed['logError'], 'log' in failed), ('Could not read the simulator log: log: Invalid predicate', False))
        self.assertTrue((directory / failed['file']).is_file(), 'The movie is kept without its log')
        log.update(code=0, error=subprocess.TimeoutExpired('log', 60))
        _, slow = record('Slow log')
        self.assertEqual(slow['logError'], 'Reading the simulator log took longer than 60 s')
        self.assertEqual(sorted(p.name for p in directory.iterdir() if not p.name.endswith('.mov')), sorted([demo['log']['file'], truncated['log']['file']]),
                         'Partial logs are never left behind')
        self.review.remove_demo(demo['id'])
        self.assertFalse((directory / demo['log']['file']).exists(), 'Removing a demo deletes its log')
        self.assertEqual(self.request(server, source)[0], 404, 'A removed demo has no log to serve')

    def configure_run(self, destinations, exit_code=0, sleep=0):
        """Points [run] at small Python scripts: one prints destinations, the other records its argument."""
        scripts = self.homes / 'run'
        scripts.mkdir(exist_ok=True)
        (scripts / 'list.py').write_text(f'import json; print(json.dumps({destinations!r}))\n')
        (scripts / 'launch.py').write_text(f'import os, sys, time\nprint("building for", sys.argv[1], "as", os.environ.get("CODEX_THREAD_ID"), "for", os.environ.get("LOCAL_REVIEW_REVIEW_TARGET"), flush=True)\n'
                                           f'time.sleep({sleep})\nsys.exit({exit_code})\n')
        self.write('.config/local-review.toml', '[run]\n' + f'destinations = ["{sys.executable}", "{scripts / "list.py"}"]\n'
                   + f'command = ["{sys.executable}", "{scripts / "launch.py"}", "{{destination}}"]\n')
        return m.Review(self.root, 'main')

    def wait_for_run(self, review, status):
        deadline = time.monotonic() + 10
        while review.state()['run']['last']['status'] != status:
            if time.monotonic() > deadline:
                raise AssertionError(f'Run never became {status}: {review.state()["run"]}')
            time.sleep(.05)
        return review.state()['run']['last']

    def test_run_is_off_until_configured_and_config_needs_both_commands(self):
        self.assertIsNone(self.review.state()['run'])
        with self.assertRaisesRegex(ValueError, 'not configured'):
            self.review.run_destinations()
        for invalid, message in [('[run]\ncommand = ["run", "{destination}"]\n', 'needs both'),
                                 ('[run]\ndestinations = ["list"]\ncommand = ["run"]\n', 'needs both'),
                                 ('[run]\ndestinations = "list"\ncommand = ["run", "{destination}"]\n', 'list of strings'),
                                 ('[run]\nscheme = "App"\n', 'Unknown setting')]:
            self.write('.config/local-review.toml', invalid)
            with self.assertRaisesRegex(ValueError, message, msg=invalid):
                m.load_config(self.root, strict=True)

    def test_run_lists_destinations_and_launches_only_a_listed_one(self):
        phone = {'id': '00008120-PHONE', 'name': 'My iPhone', 'kind': 'device', 'detail': 'iPhone 17 · iOS 27.0'}
        review = self.configure_run([phone, {'id': 'SIM-1', 'name': 'iPhone 17 Simulator', 'extra': True}])
        self.assertEqual(review.state()['run'], {'available': True, 'last': None})
        self.assertEqual(review.run_destinations(), [phone, {'id': 'SIM-1', 'name': 'iPhone 17 Simulator', 'kind': '', 'detail': ''}])
        for destination in ['UNLISTED', None, ['00008120-PHONE']]:
            with self.assertRaises(ValueError, msg=destination):
                review.start_run(destination)
        self.assertIsNone(review.state()['run']['last'], 'Rejected destinations never start anything')
        review.start_run('00008120-PHONE')
        last = self.wait_for_run(review, 'succeeded')
        self.assertEqual((last['destination'], last['exitCode']), (phone, 0))
        log = review.run_log().decode()
        self.assertIn('launch.py 00008120-PHONE\n', log.splitlines()[0] + '\n', 'The log starts with the command')
        self.assertIn('building for 00008120-PHONE as None for main', log, "A run doesn't inherit the agent that started the server, and names its review's target")
        self.assertEqual(m.Review(self.root, 'main').state()['run']['last']['status'], 'succeeded', 'Run results outlive the server')

    def test_run_reports_failures_and_rejects_bad_destination_lists(self):
        review = self.configure_run([{'id': 'SIM-1', 'name': 'Simulator'}], exit_code=65)
        review.start_run('SIM-1')
        self.assertEqual(self.wait_for_run(review, 'failed')['exitCode'], 65)
        for listed in [{'id': 'SIM-1'}, [{'id': 'SIM-1'}], [{'id': '', 'name': 'Blank'}], 'not json']:
            review = self.configure_run(listed)
            if listed == 'not json':
                (self.homes / 'run' / 'list.py').write_text('print("Simulators:")\n')
            with self.assertRaises(ValueError, msg=listed):
                review.run_destinations()
        (self.homes / 'run' / 'list.py').write_text('import sys; sys.stderr.write("devicectl unavailable"); sys.exit(1)\n')
        with self.assertRaisesRegex(ValueError, 'devicectl unavailable'):
            review.run_destinations()

    def test_run_allows_one_build_at_a_time_and_cancel_stops_it(self):
        review = self.configure_run([{'id': 'SIM-1', 'name': 'Simulator'}], sleep=30)
        server = self.serve(review)
        api = {'X-Review-Token': 'test-token', 'Content-Type': 'application/json'}
        path = f'/api/run?review={review.session_id}'
        status, _, body = self.request(server, path, api, json.dumps({'destination': 'SIM-1'}).encode())
        self.assertEqual((status, json.loads(body)['run']['last']['status']), (200, 'running'))
        pid = m.read_json(review.run_paths()[0], {})['pid']
        self.addCleanup(lambda: m.process_alive(pid) and os.killpg(pid, 9))
        status, _, body = self.request(server, path, api, json.dumps({'destination': 'SIM-1'}).encode())
        self.assertEqual(status, 400)
        self.assertRegex(json.loads(body)['error'], 'still building for Simulator')
        status, _, body = self.request(server, f'/api/run/cancel?review={review.session_id}', api, b'{}')
        self.assertEqual(status, 200)
        self.assertEqual(self.wait_for_run(review, 'cancelled')['exitCode'], -15)
        self.assertFalse(m.process_alive(pid))
        with self.assertRaisesRegex(ValueError, 'Nothing is running'):
            review.cancel_run()
        # A run whose server restarted has no recorded exit status, and a reused PID never counts as it.
        m.write_json(review.run_paths()[0], {'id': 'lost', 'pid': os.getpid(), 'destination': {'id': 'SIM-1', 'name': 'Simulator'},
                                             'status': 'running', 'startedAt': 'earlier'})
        self.assertEqual(review.state()['run']['last']['status'], 'ended')
        review.start_run('SIM-1')
        self.addCleanup(lambda: m.process_alive(m.read_json(review.run_paths()[0], {})['pid']) and os.killpg(m.read_json(review.run_paths()[0], {})['pid'], 9))
        self.assertEqual(review.state()['run']['last']['status'], 'running')
        review.cancel_run()
        self.wait_for_run(review, 'cancelled')

    def test_browser_merge_saves_durable_approval_without_git_mutations(self):
        head, index = self.git('rev-parse', 'HEAD'), self.git('diff', '--cached')
        self.review.session['comments'].append({'id': 'review-comment', 'text': 'check does this work?', 'resolved': False})
        self.review.save_session()
        with patch.object(self.review, 'start_merge') as merge:
            request = self.review.request_merge(self.review.approval_revision(), '', '')
            duplicate = self.review.request_merge(self.review.approval_revision(), '', '')
            merge.assert_not_called()
        self.assertEqual(request['id'], duplicate['id'])
        self.notify.assert_called_once()
        self.assertEqual(request['status'], 'pending')
        self.assertEqual(request['comments'][0]['text'], 'check does this work?')
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.git('diff', '--cached'), index)
        reopened = m.Review(self.root, 'main', auto_rank=False)
        self.assertEqual(reopened.merge_request()['id'], request['id'])
        self.assertEqual(reopened.state()['mergeRequest']['revision'], self.review.revision)

    def test_merge_instructions_survive_http_approval_reopen_and_retry(self):
        self.write('.config/local-review.toml', '[merge]\ninstructions = "Repository merge guidance."\n')
        self.review.refresh()
        instructions = 'Check the release notes.\nKeep the worktree.'
        server = self.serve(self.review)
        api = {'X-Review-Token': 'test-token', 'Content-Type': 'application/json'}
        status, _, body = self.request(server, f'/api/merge?review={self.review.session_id}', api,
            json.dumps({'revision': self.review.approval_revision(), 'title': 'fix(test): change',
                        'description': 'Commit description.', 'instructions': '  ' + instructions + '\n  '}).encode())
        self.assertEqual(status, 200, body)
        request = self.review.merge_request()
        self.assertEqual(request['instructions'], instructions)
        self.assertEqual(request['description'], 'Commit description.')
        self.assertIn('Repository merge guidance.', request['prompt'])
        self.assertTrue(request['prompt'].endswith('Additional merge instructions from the user:\n' + instructions))
        reopened = m.Review(self.root, 'main', auto_rank=False)
        self.assertEqual(reopened.merge_request()['instructions'], instructions)
        duplicate = reopened.request_merge(reopened.approval_revision(), '', '', 'Different instructions')
        self.assertEqual(duplicate['prompt'], request['prompt'])
        self.notify.assert_called_once()
        with patch('agent.agent_cli', return_value=('codex', 'Codex', '/fake/codex')), patch('agent.subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 1, '', '')
            deliver(request['path'])
        self.assertIn(instructions, run.call_args.args[0][run.call_args.args[0].index('--message') + 1])

    def test_merge_instructions_are_optional_and_validated(self):
        for instructions in (None, [], {}, 42, 'x' * 10001):
            with self.subTest(instructions=type(instructions).__name__):
                with self.assertRaisesRegex(ValueError, 'Invalid merge instructions'):
                    self.review.request_merge(self.review.approval_revision(), '', '', instructions)
                self.assertIsNone(self.review.merge_request())
        self.notify.assert_not_called()
        request = self.review.request_merge(self.review.approval_revision(), '', '', ' \n ')
        self.assertEqual(request['instructions'], '')
        self.assertNotIn('Additional merge instructions from the user:', request['prompt'])

    def test_first_browser_approval_survives_main_advancing_and_server_refresh(self):
        reviewed = self.review.state()['merge']['revision']
        original = self.review.revision
        newer_main = self.git('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'another worktree advanced main')
        self.git('branch', '-f', 'main', newer_main)
        request = self.review.request_merge(reviewed, '', '')
        self.assertNotEqual(self.review.revision, original)
        self.assertEqual(request['targetHead'], newer_main)
        self.review.refresh()
        duplicate = self.review.request_merge(reviewed, '', '')
        self.assertEqual(request['id'], duplicate['id'])
        self.notify.assert_called_once()
        self.assertIn('Rebase this worktree branch onto the local target as it is now', request['prompt'])
        self.assertIn('Do not fetch into it or integrate its upstream', request['prompt'])
        with self.assertRaisesRegex(ValueError, 'Rebase onto the target'):
            self.review.start_merge(self.review.revision, 'fix(test): prepared', 'Validation still requires the latest target.')

    def test_approval_must_match_the_diff_and_can_be_withdrawn(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.write('Interactor.swift', 'changed after approval\n')
        with self.assertRaisesRegex(ValueError, 'Reviewed files changed'):
            self.review.request_merge(request['reviewedRevision'], '', '')
        self.review.refresh()
        with self.assertRaisesRegex(ValueError, 'Withdraw'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.cancel_merge_request(request['id'])
        with self.assertRaisesRegex(ValueError, 'pending approval'):
            self.review.execute_merge_request(request['id'], 'fix(test): change', 'Description')
        self.assertEqual(self.review.merge_request()['status'], 'cancelled')
        updated = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertNotEqual(updated['id'], request['id'])

    def test_approval_cannot_follow_unreviewed_content_after_another_tab_refreshes(self):
        reviewed = self.review.state()['merge']['revision']
        self.write('Interactor.swift', 'unreviewed change\n')
        self.review.refresh()
        with self.assertRaisesRegex(ValueError, 'Reviewed files changed'):
            self.review.request_merge(reviewed, '', '')
        self.notify.assert_not_called()

    def test_approval_survives_committing_the_reviewed_content(self):
        reviewed = self.review.state()['merge']['revision']
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): record reviewed content')
        request = self.review.request_merge(reviewed, '', '')
        self.assertEqual(request['head'], self.git('rev-parse', 'HEAD'))
        self.assertEqual(request['reviewedRevision'], reviewed)

    def test_approval_snapshot_matches_new_symlinks_and_group_writable_files(self):
        (self.root / 'skills').symlink_to('Interactor.swift')
        self.write('Shared.swift', 'let shared = 1\n')
        (self.root / 'Shared.swift').chmod(0o664)
        self.review.refresh()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertIn('skills', request['changedPaths'])
        self.assertIn('Shared.swift', request['changedPaths'])

    def test_approval_does_not_follow_a_branch_switch_during_refresh(self):
        reviewed = self.review.approval_revision()
        refresh = self.review.refresh
        def switch_branch():
            self.git('checkout', '-b', 'other')
            refresh()
        with patch.object(self.review, 'refresh', side_effect=switch_branch):
            with self.assertRaisesRegex(ValueError, 'branch changed'):
                self.review.request_merge(reviewed, '', '')
        self.notify.assert_not_called()

    def test_only_an_agent_can_execute_a_matching_request_and_report_result(self):
        with self.assertRaisesRegex(ValueError, 'pending approval'):
            self.review.execute_merge_request('missing', 'fix(test): change', 'Description')
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        def agent_merge(revision, title, description):
            self.assertEqual(revision, request['revision'])
            self.review.job = {'status': 'merged', 'log': 'Validated and merged'}
        with patch.object(self.review, 'start_merge', side_effect=agent_merge) as merge:
            self.review.execute_merge_request(request['id'], 'fix(test): change', 'Description')
            merge.assert_called_once()
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        with self.assertRaises(ValueError):
            self.review.execute_merge_request(request['id'], 'fix(test): change', 'Description')

    def test_launch_detaches_and_does_not_duplicate_a_running_execution(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        with patch.object(m.subprocess, 'Popen') as launch, patch.object(self.review, 'ready_snapshot', return_value={}):
            launch.return_value.pid = os.getpid()
            result = self.review.launch_merge_request(request['id'], 'fix(test): detached', 'Validation survives its shell.')
            self.assertEqual(result['mergePid'], os.getpid())
            self.assertTrue(launch.call_args.kwargs['start_new_session'])
            self.assertEqual(launch.call_args.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotEqual(launch.call_args.kwargs['stdout'], subprocess.PIPE)
            self.assertIn('--merge-worker', launch.call_args.args[0])
            self.review.launch_merge_request(request['id'], 'fix(test): detached', 'Validation survives its shell.')
            launch.assert_called_once()
        self.review.cancel_merge_request(request['id'])
        with self.assertRaisesRegex(ValueError, 'pending approval'):
            self.review.launch_merge_request(request['id'], 'fix(test): detached', 'Withdrawn approval stays withdrawn.')

    def test_detached_execution_finishes_after_launching_process_exits(self):
        self.write('.config/local-review.toml', "[merge]\ncommand = ['git', 'status', '--short']\n"
                   "[[merge.prepare]]\ncommand = ['python3', '-c', 'from pathlib import Path; Path(\"Interactor.swift\").write_text(\"let value = 3\")']\n"
                   "[[merge.checks]]\ncommand = ['python3', '-c', 'from pathlib import Path; import time; assert Path(\"Interactor.swift\").read_text() == \"let value = 3\"; time.sleep(.4)']\n")
        self.review.refresh()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        description = self.root / '.git/description.txt'
        description.write_text('Survive the short-lived launching shell.')
        with m.queue_slot(self.review.store, request['id'], conversation=request['agent']):
            result = subprocess.run([sys.executable, str(TOOL / 'server.py'), '--repo', str(self.root),
                '--execute-merge-request', request['id'], '--title', 'fix(test): durable',
                '--description-file', str(description)], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            execution = json.loads(result.stdout)
            for _ in range(200):
                saved = self.review.merge_request()
                if saved['status'] == 'merged':
                    break
                time.sleep(.05)
        self.assertEqual(saved['status'], 'merged', Path(execution['executionLog']).read_text())
        self.assertEqual(self.git('log', '-1', '--format=%s'), 'fix(test): durable')

    def test_failed_attempt_can_be_withdrawn_before_retry(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.write('Modules/App.swift', 'agent correction\n')
        with patch.object(self.review, 'command', side_effect=ValueError('build failed')):
            with self.assertRaisesRegex(ValueError, 'retry the same request'):
                self.review.execute_merge_request(request['id'], 'fix(test): corrected', 'Final behavior and validation.')
        self.assertEqual(self.review.merge_request()['status'], 'pending')
        self.review.cancel_merge_request(request['id'])
        with patch.object(self.review, 'start_merge') as merge:
            with self.assertRaisesRegex(ValueError, 'pending approval'):
                self.review.execute_merge_request(request['id'], 'fix(test): corrected', 'Final behavior and validation.')
            merge.assert_not_called()

    def test_delegated_approval_never_follows_a_different_branch(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.git('checkout', '-b', 'other')
        with patch.object(self.review, 'start_merge') as merge:
            with self.assertRaisesRegex(ValueError, 'branch or target changed'):
                self.review.execute_merge_request(request['id'], 'fix(test): corrected', 'Final behavior and validation.')
            merge.assert_not_called()
        self.assertEqual(self.review.merge_request()['status'], 'pending')

    def test_interrupted_attempt_returns_to_pending_and_can_be_retried(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        exited = subprocess.Popen([sys.executable, '-c', 'pass'])
        exited.wait()
        m.write_json(Path(request['path']), {**request, 'status': 'working', 'mergePid': exited.pid})
        def agent_merge(revision, title, description):
            self.assertEqual(self.review.merge_request()['status'], 'pending')
            self.review.job = {'status': 'merged', 'log': 'Validated and merged'}
        with patch.object(self.review, 'start_merge', side_effect=agent_merge):
            self.review.execute_merge_request(request['id'], 'fix(test): change', 'Description')
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        self.assertEqual(self.review.merge_request()['mergePid'], os.getpid())

    def test_running_attempt_is_not_recovered(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        m.write_json(Path(request['path']), {**request, 'status': 'working', 'mergePid': os.getpid()})
        with patch.object(self.review, 'start_merge') as merge:
            with self.assertRaisesRegex(ValueError, 'pending approval'):
                self.review.execute_merge_request(request['id'], 'fix(test): change', 'Description')
            merge.assert_not_called()
        self.assertEqual(self.review.merge_request()['status'], 'working')
        self.assertTrue(self.review.merge_progress(request['id'])['running'])

    def test_review_pages_are_never_opened_automatically(self):
        self.assertNotIn('webbrowser', vars(m))
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertIn('Do not open review or queue pages in any browser', request['prompt'])
        self.assertIn('the user opens them manually', request['prompt'])

    def test_worker_prompt_waits_for_the_detached_execution_without_duplicate_attempts(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertIn('survives shell time limits', request['prompt'])
        self.assertIn('Do not start another attempt while its mergePid is alive', request['prompt'])
        self.assertTrue(request['waitCommand'].endswith(' --wait-merge-request ' + request['id']))
        self.assertIn(request['waitCommand'], request['prompt'])
        self.assertIn(str(m.AGENT_RUNTIME / 'server.py'), request['waitCommand'], 'A launcher runs whatever build its checkout has')
        waited = subprocess.run(shlex.split(request['waitCommand']) + ['--wait', '0'], cwd='/', capture_output=True, text=True, timeout=30)
        self.assertEqual((waited.returncode, waited.stdout.split(':')[0]), (1, 'STOPPED'), waited.stderr)
        self.assertIn('Do not write your own polling loop', request['prompt'])
        self.assertIn('keep handling the request until it finishes', request['prompt'])

    def queued_pair(self):
        first = self.review.request_merge(self.review.approval_revision(), '', '')
        second = {**first, 'id': 'b' * 24, 'sessionId': 'other', 'requestedAt': '9999-01-01T00:00:00+00:00',
                  'path': str(self.review.store / 'other-merge-request.json')}
        m.write_json(Path(second['path']), second)
        return first, second

    def test_queue_snapshot_includes_committed_and_dirty_changes_without_staging(self):
        self.git('add', '.')
        self.git('commit', '-m', 'fix(test): committed change')
        self.write('Interactor.swift', 'let value = 3\n')
        self.write('new.txt', 'approved untracked file\n')
        before = self.git('rev-parse', 'HEAD'), self.git('diff', '--cached'), self.git('status', '--porcelain')
        self.review.refresh()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertEqual(before, (self.git('rev-parse', 'HEAD'), self.git('diff', '--cached'), self.git('status', '--porcelain')))
        self.assertEqual(self.git('show', request['snapshotRef'] + ':Interactor.swift'), 'let value = 3')
        self.assertEqual(self.git('show', request['snapshotRef'] + ':new.txt'), 'approved untracked file')
        self.assertEqual(self.git('rev-parse', request['snapshotRef'] + '^'), request['snapshotBase'])
        self.assertEqual(request['changedPaths'], ['Interactor.swift', 'new.txt'])
        with tempfile.TemporaryDirectory() as directory:
            consumer = Path(directory) / 'consumer'
            self.git('worktree', 'add', '-b', 'consumer', str(consumer), 'main')
            self.git('-C', str(consumer), 'merge', '--no-edit', request['snapshotRef'])
            self.assertEqual((consumer / 'Interactor.swift').read_text(), 'let value = 3\n')

    def test_queue_snapshot_accepts_lfs_images_with_identical_reviewed_content(self):
        image = b'\x89PNG\r\n\x1a\nsnapshot image bytes\n'
        oid = m.digest(image)
        pointer = f'version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(image)}\n'
        object_path = self.review.common / 'lfs/objects' / oid[:2] / oid[2:4] / oid
        object_path.parent.mkdir(parents=True)
        object_path.write_bytes(image)
        # Model Git LFS's clean filter without requiring git-lfs in the test environment.
        clean = shlex.join([sys.executable, '-c', 'import sys; sys.stdin.buffer.read(); sys.stdout.write(' + repr(pointer) + ')'])
        self.git('config', 'filter.test-lfs.clean', clean)
        self.write('.gitattributes', '*.png filter=test-lfs -text\n')
        (self.root / 'snapshot.png').write_bytes(image)
        self.review.refresh()
        reviewed = self.review.approval_revision()

        request = self.review.request_merge(reviewed, '', '')

        self.assertEqual(self.git('show', request['snapshotRef'] + ':snapshot.png'), pointer.strip())
        captured = self.review.capture(before=request['snapshotBase'], after=request['snapshotCommit'])
        snapshot_file = next(file for file in captured[3] if file['path'] == 'snapshot.png')
        live_file = next(file for file in self.review.files if file['path'] == 'snapshot.png')
        self.assertEqual(snapshot_file['fingerprint'], live_file['fingerprint'])
        self.assertEqual(captured[4][snapshot_file['id']]['new'], image)
        self.write('Interactor.swift', 'changed after approval\n')
        with self.assertRaisesRegex(ValueError, 'Reviewed files changed'):
            self.review.request_merge(reviewed, '', '')

    def test_later_execution_does_not_start_validation_and_history_survives_reapproval(self):
        first, second = self.queued_pair()
        m.write_json(Path(first['path']), {**first, 'mergePid': os.getpid(), 'readyAt': '2026-10-13T09:00:00+00:00'})
        self.review.session_id = 'other'
        with patch.object(self.review, 'start_merge') as merge:
            with self.assertRaisesRegex(ValueError, 'ahead of this request'):
                self.review.execute_merge_request(second['id'], 'fix(test): later', 'Do not validate before the first merge.')
            merge.assert_not_called()
        queue = self.review.merge_queue()
        self.assertEqual([r['id'] for r in queue['pending']], [first['id'], second['id']])
        self.assertEqual([r['position'] for r in queue['pending']], [1, 2])
        self.review.session_id = first['sessionId']
        m.write_json(Path(first['path']), {**first, 'status': 'merged', 'finishedAt': '2026-10-13T10:00:00+00:00'})
        self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertEqual(self.review.merge_queue()['recent'][0]['id'], first['id'])
        self.assertEqual(self.review.merge_request(first['id'])['status'], 'merged')
        self.assertEqual(self.review.merge_progress(first['id'])['id'], first['id'])

    def test_dead_worker_does_not_block_queue_or_hide_a_live_execution(self):
        first, second = self.queued_pair()
        exited = subprocess.Popen([sys.executable, '-c', 'pass'])
        exited.wait()
        m.write_json(Path(first['path']), {**first, 'workerPid': exited.pid})
        queue = self.review.merge_queue()
        self.assertEqual(queue['next'], second['id'])
        self.assertEqual(queue['attention'][0]['id'], first['id'])
        m.write_json(Path(first['path']), {**first, 'status': 'working', 'workerPid': exited.pid, 'mergePid': os.getpid()})
        self.assertEqual(self.review.merge_queue()['current'], first['id'])

    def test_polled_json_reads_each_change_and_hands_out_copies(self):
        path = self.review.store / 'polled.json'
        reads = []
        read_json = m.read_json
        def counted(read_path, default):
            reads.append(read_path)
            return read_json(read_path, default)
        with patch.object(m, 'read_json', counted):
            self.assertEqual(m.read_polled_json(path, 'missing'), 'missing')
            m.write_json(path, {'status': 'pending', 'commits': ['a']})
            first = m.read_polled_json(path, None)
            first['commits'].append('changed by a caller')
            self.assertEqual(m.read_polled_json(path, None), {'status': 'pending', 'commits': ['a']}, 'A caller\'s change stays its own')
            self.assertEqual(len(reads), 1, 'An unchanged file is read once')
            m.write_json(path, {'status': 'merged', 'commits': ['a']})
            self.assertEqual(m.read_polled_json(path, None)['status'], 'merged', 'A replaced file is read again')
            self.assertEqual(len(reads), 2)

        other = self.review.store / 'other.json'
        m.write_json(other, {'status': 'pending'})
        m.read_polled_json(other, None)
        later = m.polled_json_clock() + m.POLLED_JSON_IDLE_SECONDS + 1
        with patch.object(m, 'polled_json_clock', return_value=later):
            m.read_polled_json(path, None)
        self.assertNotIn(other, m.POLLED_JSON, 'A file no poll asked for in a while is forgotten')
        self.assertIn(path, m.POLLED_JSON)
        stat = path.stat()
        path.write_text(path.read_text().replace('merged', 'failed'))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
        self.assertEqual(m.read_polled_json(path, None)['status'], 'failed', 'A file rewritten in place with the same size is read again')
        path.unlink()
        self.assertIsNone(m.read_polled_json(path, None))

    def test_active_reviews_tell_what_each_live_review_waits_for(self):
        store = self.review.store
        state = lambda: [(r['branch'], r['state']) for r in m.active_reviews(store)]
        self.assertEqual(state(), [], 'An unregistered review is not listed')
        self.review.begin_iteration('first', 'Change the value\nwith details')
        m.register_review(self.review)
        [review] = m.active_reviews(store)
        self.assertEqual((review['state'], review['title'], review['pending']['id'], review['iterations']), ('working', 'Change the value', 'first', 0))

        self.review.finish_iteration('first', 'Changed the value', 'fix(test): change', 'Change value')
        [review] = m.active_reviews(store)
        self.assertEqual((review['state'], review['title'], review['latest']['id'], review['latest']['number']), ('ready', 'fix(test): change', 'first', 1))
        self.assertEqual((review['activityAt'], review['latest']['answersReview']), (review['latest']['finishedAt'], False))

        finished = m.epoch_ms(review['latest']['finishedAt'])
        self.review.record_review_time('a' * 36, 'full', 1000, [[finished - 5000, finished - 1000]])
        self.assertEqual(state(), [('feature', 'ready')], 'Reading before the interaction finished leaves it unseen')
        self.review.record_review_time('a' * 36, 'full', 2000, [[finished - 5000, finished - 1000], [finished + 10, finished + 1010]])
        self.assertEqual(state(), [('feature', 'open')])

        handoff = store / f'{self.review.session_id}-review-handoff.json'
        m.write_json(handoff, {'id': 'h1', 'status': 'running', 'sentAt': '2999-01-01T00:00:00+00:00'})
        self.assertEqual(state(), [('feature', 'answering')])
        m.write_json(handoff, {'id': 'h1', 'status': 'failed', 'sentAt': '2999-01-01T00:00:00+00:00', 'summary': 'Agent offline'})
        [review] = m.active_reviews(store)
        self.assertEqual((review['state'], review['handoff']['summary'], review['activityAt']), ('attention', 'Agent offline', '2999-01-01T00:00:00+00:00'))
        handoff.unlink()

        request = {'id': 'r1', 'sessionId': self.review.session_id, 'status': 'pending', 'branch': 'feature', 'target': 'main',
                   'requestedAt': '2026-12-01T10:00:00Z'}
        m.write_json(store / f'{self.review.session_id}-merge-request.json', request)
        self.assertEqual(state(), [('feature', 'merging')])
        m.write_json(store / f'{self.review.session_id}-merge-request.json', {**request, 'status': 'blocked', 'summary': 'Tests failed'})
        self.assertEqual(state(), [('feature', 'attention')])
        m.write_json(store / f'{self.review.session_id}-merge-request.json', {**request, 'status': 'merged'})
        self.assertEqual(state(), [], 'A merged review is not active')
        m.write_json(store / f'{self.review.session_id}-merge-request.json', {**request, 'status': 'blocked'})

        session_path = store / f'{self.review.session_id}.json'
        m.write_json(session_path, {key: value for key, value in m.read_json(session_path, None).items() if key != 'reviewTimeIntervals'})
        m.write_json(handoff, {'id': 'h2', 'status': 'finished', 'sentAt': m.datetime.now(m.timezone.utc).isoformat()})
        self.review.begin_iteration('second', 'Handle the review')
        self.review.finish_iteration('second', 'Answered the review', 'fix(test): change', 'Change value')
        [review] = m.active_reviews(store)
        self.assertEqual((review['state'], review['latest']['answersReview']), ('ready', True),
                         'An interaction finished after a blocked approval is ready, and it answers the review sent before it began')
        self.review.record_review_time('b' * 36, 'first', 5000, [[m.epoch_ms(review['latest']['finishedAt']) + 10, m.epoch_ms(review['latest']['finishedAt']) + 5010]])
        self.assertEqual(state(), [('feature', 'ready')], 'A tab left on an earlier interaction has not seen the latest one')
        self.review.begin_iteration('third', 'Typed in the chat')
        self.review.finish_iteration('third', 'Done', 'fix(test): change', 'Change value')
        self.assertFalse(m.active_reviews(store)[0]['latest']['answersReview'], 'A later chat request does not answer the earlier review')
        handoff.unlink()
        (store / f'{self.review.session_id}-merge-request.json').unlink()

        self.git('checkout', '-q', '-b', 'other')
        self.assertEqual(state(), [], 'A checkout that moved to another branch no longer holds the review')
        self.git('checkout', '-q', 'feature')
        stale = {**m.read_json(store / 'reviews' / f'{self.review.session_id}.json', None), 'sessionId': 'b' * 24}
        m.write_json(store / 'reviews' / f'{"b" * 24}.json', stale)
        m.write_json(store / f'{"b" * 24}.json', {'comments': [], 'iterations': []})
        self.assertEqual([r['sessionId'] for r in m.active_reviews(store)], [self.review.session_id],
                         'Of two reviews of one checkout and branch, the one with the checkout\'s identity is current, even when the other changed later')
        self.git('remote', 'add', 'origin', 'https://example.invalid/app.git')
        for session_id, target in (('c' * 24, 'origin/feature'), ('d' * 24, 'release/feature')):
            m.write_json(store / 'reviews' / f'{session_id}.json', {**stale, 'sessionId': session_id, 'target': target})
            m.write_json(store / f'{session_id}.json', {'comments': [], 'iterations': []})
        self.assertEqual(sorted(r['target'] for r in m.active_reviews(store)), ['main', 'release/feature'],
                         'A branch reviewed against its own upstream has nothing to merge; a local branch that only ends the same does')

    def test_active_reviews_are_served_beside_the_queue(self):
        m.register_review(self.review)
        server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        server.registry = m.ReviewRegistry(self.review.store)
        server.token, server.tool = 'token', {'title': 'App'}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/reviews', headers={'X-Review-Token': 'token'})
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.load(response)
        self.assertEqual(([r['sessionId'] for r in body['reviews']], body['tool']), ([self.review.session_id], {'title': 'App'}))

    def test_remote_host_is_accepted_only_while_configured_and_only_from_its_https_origin(self):
        m.register_review(self.review)
        store = self.review.store
        server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        server.registry = m.ReviewRegistry(store)
        server.token, server.tool, server.assets = 'token', {'title': 'App'}, {'overview.html': b'overview'}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        local, remote = f'127.0.0.1:{server.server_port}', 'mac.example.ts.net'
        def status(path, host, **headers):
            request = urllib.request.Request(f'http://{local}{path}', headers={'X-Review-Token': 'token', 'Host': host, **headers})
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status
            except urllib.error.HTTPError as error:
                error.close()
                return error.code
        self.assertEqual((status('/overview.html', remote), status('/api/reviews', remote)), (403, 403), 'A forwarded host needs the setting')
        self.assertEqual(m.set_remote_host(store, 'https://Mac.Example.ts.net/'), remote)
        self.assertEqual(m.remote_host(store), remote)
        self.assertEqual(status('/overview.html', remote), 200)
        self.assertEqual(status('/api/reviews', remote, Origin='https://' + remote), 200)
        self.assertEqual(status('/api/reviews', local, Origin='http://' + local), 200, 'Local pages keep working')
        self.assertEqual(status('/api/reviews', local, Origin='https://' + remote), 200, 'A proxy may forward its own address as the host')
        for host, origin in ((remote, 'http://' + remote), (remote, 'https://evil.example'), ('evil.example', None)):
            self.assertEqual(status('/api/reviews', host, **({'Origin': origin} if origin else {})), 403, (host, origin))
        self.assertEqual(status('/api/reviews', remote, **{'X-Review-Token': 'bad'}), 403, 'The token still guards a forwarded host')
        for invalid in ('localhost', '127.0.0.1:8732', 'mac', 'bad host.ts.net', 'mac.ts.net/path', ''):
            with self.assertRaises(ValueError, msg=invalid):
                m.set_remote_host(store, invalid)
        self.assertEqual(m.remote_host(store), remote, 'A rejected value keeps the setting')
        self.assertEqual(status('/api/reviews', local, **{'X-Forwarded-For': '100.64.0.2', 'X-Forwarded-Host': remote}), 200)
        self.assertEqual(status('/api/reviews', local, **{'X-Forwarded-Host': 'other.example.ts.net'}), 403)
        m.set_remote_host(store, None)
        self.assertEqual(status('/api/reviews', remote), 403)
        for header in ('Forwarded', 'X-Forwarded-For', 'X-Forwarded-Host', 'X-Forwarded-Proto'):
            self.assertEqual(status('/overview.html', local, **{header: 'for=100.64.0.2'}), 403,
                             f'With remote access off, a proxy that rewrites Host to loopback is still refused ({header})')
        with socket.create_connection(('127.0.0.1', server.server_port), timeout=5) as connection:
            connection.sendall(f'GET http://{local}/api/reviews HTTP/1.1\r\nHost: {local}\r\nConnection: close\r\n\r\n'.encode())
            reply = connection.makefile('rb').readline()
        self.assertIn(b' 400 ', reply, 'An absolute-form target would skip the token check for /api/ paths')

    def test_remote_host_command_prints_the_overview_url_with_the_saved_token(self):
        store = self.review.store
        launch = lambda value: run_launcher([sys.executable, str(Path(m.__file__)), '--repo', str(self.root), '--remote-host', value], store)
        result = launch('mac.example.ts.net')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('Start a review', result.stdout)
        m.write_json(store / 'shared-server.json', {'url': 'http://127.0.0.1:8732/#saved-token'})
        result = launch('mac.example.ts.net:8443')
        self.assertEqual(result.stdout.strip(), 'https://mac.example.ts.net:8443/overview.html#saved-token')
        result = launch('not a host')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(m.remote_host(store), 'mac.example.ts.net:8443')
        result = launch('off')
        self.assertEqual((result.returncode, m.remote_host(store)), (0, None), result.stderr)

    def test_scheduled_push_waits_for_its_point_in_the_queue(self):
        store = self.review.store
        self.assertEqual(m.repository_root(store).resolve(), self.root.resolve())
        with self.assertRaisesRegex(ValueError, 'no origin remote'):
            m.schedule_push(store)
        remote = Path(self.temp.name + '-remote.git')
        self.addCleanup(shutil.rmtree, remote, True)
        subprocess.run(['git', 'init', '--bare', '-b', 'main', str(remote)], capture_output=True, check=True)
        self.git('remote', 'add', 'origin', str(remote))
        self.git('push', 'origin', 'main:published')
        self.git('config', 'branch.main.remote', 'origin')
        self.git('config', 'branch.main.merge', 'refs/heads/published')
        remote_head = lambda: subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', 'published'], capture_output=True, text=True).stdout.strip()
        def approval(name):
            request = {'id': name, 'status': 'pending', 'branch': name, 'target': 'main', 'requestedAt': f'2026-12-01T10:00:0{len(list(store.glob("*-merge-request.json")))}Z'}
            m.write_json(store / f'{name}-merge-request.json', request)
            return request
        first, second = approval('first'), approval('second')
        self.git('update-ref', 'refs/heads/main', self.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'merged first'))
        with self.assertRaisesRegex(ValueError, 'no longer waiting'):
            m.schedule_push(store, 'missing')
        push = m.schedule_push(store, 'second')
        self.assertEqual((push['remote'], push['branch'], push['target'], push['afterTitle']), ('origin', 'published', 'main', 'second'))
        push = m.schedule_push(store, 'first')
        self.assertEqual(m.merge_queue(store)['push']['after'], 'first', 'A new schedule replaces the earlier one')
        self.assertIsNone(m.run_due_push(store))
        m.write_json(store / 'first-merge-request.json', {**first, 'status': 'merged'})
        published = remote_head()
        pushed = m.run_due_push(store)
        self.assertEqual((pushed['status'], pushed['commit'], remote_head()), ('pushed', self.git('rev-parse', 'main'), self.git('rev-parse', 'main')))
        self.assertNotEqual(published, remote_head())
        merged = self.git('rev-parse', 'main')
        self.git('update-ref', 'refs/heads/main', self.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'merged later'))
        m.write_json(store / 'second-merge-request.json', {**second, 'status': 'pending'})
        third = approval('third')
        m.schedule_push(store, 'third')
        m.write_json(store / 'third-merge-request.json', {**third, 'status': 'merged', 'mergedCommit': merged})
        self.assertEqual((m.run_due_push(store)['commit'], remote_head()), (merged, merged), 'The approval\'s own merge is pushed, not a later one')
        self.assertEqual(m.merge_queue(store)['pushDestinations'], {'main': 'origin/published'})
        with self.assertRaisesRegex(ValueError, 'Choose a local branch'):
            m.schedule_push(store, None, '--force')
        self.assertNotIn('pid', m.merge_queue(store)['push'])
        self.assertIsNone(m.run_due_push(store), 'A push runs once')
        with self.assertRaisesRegex(ValueError, 'No push is scheduled'):
            m.cancel_push(store)
        m.schedule_push(store)
        self.git('update-ref', 'refs/heads/main', self.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'merged second'))
        self.assertIsNone(m.run_due_push(store), 'The queue still holds an approval')
        self.assertEqual(m.cancel_push(store)['status'], 'cancelled')
        m.write_json(store / 'second-merge-request.json', {**second, 'status': 'blocked'})
        self.assertIsNone(m.run_due_push(store), 'A cancelled push never runs')
        m.schedule_push(store)
        self.assertEqual(m.run_due_push(store)['status'], 'pushed', 'An empty queue pushes right away')
        self.assertEqual(remote_head(), self.git('rev-parse', 'main'))
        m.write_json(store / 'scheduled-push.json', {**m.schedule_push(store), 'status': 'pushing', 'pid': 2 ** 22 + 12345})
        with self.assertRaisesRegex(ValueError, 'A push is running'):
            m.schedule_push(store)
        self.assertIsNone(m.run_due_push(store))
        self.assertIn('server stopped', m.merge_queue(store)['push']['log'])
        self.git('config', 'branch.main.merge', 'refs/heads/main')
        self.git('remote', 'set-url', 'origin', str(remote) + '-missing')
        m.schedule_push(store)
        failed = m.run_due_push(store)
        self.assertEqual(failed['status'], 'failed')
        self.assertTrue(failed['log'])
        run = subprocess.run
        def broken(command, *args, **kwargs):
            if 'push' in command:
                raise UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')
            return run(command, *args, **kwargs)
        m.schedule_push(store)
        with patch.object(m.subprocess, 'run', side_effect=broken):
            self.assertEqual(m.run_due_push(store)['status'], 'failed')
        self.assertIn('UnicodeDecodeError', m.merge_queue(store)['push']['log'])
        m.schedule_push(store)

    def target_check(self, *outcomes):
        """Configure a target check that answers each commit with its (exit status, text) and notes what it was asked."""
        answers = Path(self.temp.name + '-answers.json')
        self.addCleanup(answers.unlink, True)
        script = ('import json, sys\nfrom pathlib import Path\npath = Path(sys.argv[1]); state = json.loads(path.read_text())\n'
                  'state["asked"].append(sys.argv[2]); path.write_text(json.dumps(state))\n'
                  'status, text = state["answers"].get(sys.argv[2], [75, "not started"])\nprint(text)\nsys.exit(status)\n')
        config = self.root / '.config/local-review.toml'
        config.parent.mkdir(exist_ok=True)
        config.write_text('[merge]\ntarget-check = ' + json.dumps([sys.executable, '-c', script, str(answers), '{commit}']) + '\n')
        def answer(**commits):
            state = json.loads(answers.read_text()) if answers.exists() else {'asked': [], 'answers': {}}
            state['answers'].update({commit.removeprefix('c'): list(value) for commit, value in commits.items()})
            answers.write_text(json.dumps(state))
        answer()
        return answer, lambda: json.loads(answers.read_text())['asked']

    def test_a_due_push_waits_for_the_target_check(self):
        store = self.review.store
        remote = Path(self.temp.name + '-remote.git')
        self.addCleanup(shutil.rmtree, remote, True)
        subprocess.run(['git', 'init', '--bare', '-b', 'main', str(remote)], capture_output=True, check=True)
        self.git('remote', 'add', 'origin', str(remote))
        remote_head = lambda: subprocess.run(['git', '--git-dir', str(remote), 'rev-parse', '--verify', '--quiet', 'main'], capture_output=True, text=True).stdout.strip()
        answer, asked = self.target_check()
        head = self.git('rev-parse', 'main')
        now = [1000.0]
        run_due_push = lambda: m.run_due_push(store, lambda: now[0])
        answer(**{'c' + head: (75, 'E2E is running')})
        m.schedule_push(store)
        self.assertIsNone(run_due_push())
        push = m.merge_queue(store)['push']
        self.assertEqual((push['status'], push['waitingFor'], remote_head()), ('scheduled', 'E2E is running', ''))
        self.assertFalse({'checkedAt', 'checkedCommit', 'pid'} & push.keys(), 'The page redraws only when something it shows changes')
        self.assertIsNone(run_due_push())
        self.assertEqual(asked(), [head], 'The check is not asked again on every poll')
        later = self.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'landed meanwhile')
        self.git('update-ref', 'refs/heads/main', later)
        answer(**{'c' + later: (0, 'E2E passed')})
        pushed = run_due_push()
        self.assertEqual((pushed['status'], remote_head()), ('pushed', later), 'A new commit is asked about at once')
        self.assertNotIn('waitingFor', pushed)
        self.assertEqual(m.schedule_push(store)['status'], 'scheduled')
        failing = self.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'broken')
        self.git('update-ref', 'refs/heads/main', failing)
        answer(**{'c' + failing: (1, 'E2E failed: LoginFlowTests')})
        failed = run_due_push()
        self.assertEqual((failed['status'], failed['log'], failed['commit'], remote_head()), ('failed', 'E2E failed: LoginFlowTests', failing, later))
        self.assertNotIn('waitingFor', failed)
        m.schedule_push(store)
        answer(**{'c' + failing: (75, 'E2E is running again')})
        self.assertIsNone(run_due_push())
        answer(**{'c' + failing: (0, 'E2E passed')})
        self.assertIsNone(run_due_push())
        now[0] += m.CHECK_AGAIN
        self.assertEqual((run_due_push()['status'], remote_head()), ('pushed', failing))
        m.schedule_push(store, None, 'main')
        m.cancel_push(store)
        self.git('branch', 'release', later)
        before = len(asked())
        m.schedule_push(store, None, 'release')
        self.assertEqual(run_due_push()['status'], 'pushed')
        self.assertEqual(len(asked()), before, 'Only main has a check')

    def test_the_queue_shows_the_check_of_the_latest_target_commit(self):
        store, now = self.review.store, [1000.0]
        self.assertIsNone(m.refresh_target_check(store), 'No check is configured')
        self.assertIsNone(m.merge_queue(store)['targetCheck'])
        answer, asked = self.target_check()
        head = self.git('rev-parse', 'main')
        refresh = lambda: m.refresh_target_check(store, lambda: now[0])
        refresh()
        self.assertEqual(m.merge_queue(store)['targetCheck'], {'target': 'main', 'commit': head, 'status': 'running', 'summary': 'not started'})
        refresh()
        self.assertEqual(len(asked()), 1)
        answer(**{'c' + head: (1, 'broken')})
        now[0] += m.CHECK_AGAIN
        self.assertEqual(refresh()['status'], 'failed')
        answer(**{'c' + head: (0, 'fine after a retry')})
        now[0] += m.CHECK_AGAIN
        self.assertEqual((refresh()['status'], refresh()['summary']), ('passed', 'fine after a retry'))
        now[0] += 100 * m.CHECK_AGAIN
        refresh()
        self.assertEqual(len(asked()), 3, 'A passed commit is not asked about again')
        later = self.git('commit-tree', 'main^{tree}', '-p', 'main', '-m', 'merged')
        self.git('update-ref', 'refs/heads/main', later)
        self.assertEqual((refresh()['commit'], refresh()['status']), (later, 'running'))
        now[0] -= 10_000
        refresh()
        self.assertEqual(len(asked()), 5, 'A clock set back does not stop the check')
        config = self.root / '.config/local-review.toml'
        config.write_text('[merge]\ntarget-check = ["/missing/check", "{commit}"]\n')
        now[0] += m.CHECK_AGAIN
        broken = refresh()
        self.assertEqual(broken['status'], 'failed', 'A check that cannot run never lets a push through')
        self.assertIn('could not run', broken['summary'])
        for invalid in ('"check {commit}"', '["check"]', '[1]'):
            config.write_text(f'[merge]\ntarget-check = {invalid}\n')
            with self.assertRaisesRegex(ValueError, 'target-check'):
                m.load_config(self.root)

    def test_queue_worker_reservation_allows_only_its_execution_child(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        with m.queue_slot(self.review.store, request['id']):
            self.assertEqual(self.review.merge_queue()['current'], request['id'])
            with self.assertRaisesRegex(ValueError, 'ahead of this request'):
                with m.queue_slot(self.review.store, request['id']):
                    self.fail('A second process must not steal preparation')
            with patch.dict(os.environ, {'LOCAL_REVIEW_QUEUE_PID': str(os.getpid())}):
                with m.queue_slot(self.review.store, request['id']):
                    self.assertTrue((self.review.store / 'queue-owner.json').exists())
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_snapshot_cannot_capture_files_changed_after_approval(self):
        snapshot = self.review.snapshot
        def changing_snapshot(name):
            self.write('Interactor.swift', 'let value = 99\n')
            return snapshot(name)
        with patch.object(self.review, 'snapshot', side_effect=changing_snapshot):
            with self.assertRaisesRegex(ValueError, 'Files changed while saving'):
                self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertIsNone(self.review.merge_request())
        self.notify.assert_not_called()

    def test_resume_cli_reuses_stopped_approval_and_rejects_live_or_withdrawn_worker(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        m.write_json(Path(request['path']), {**request, 'status': 'blocked', 'workerPid': None, 'pickedUpAt': 'earlier', 'preparingAt': 'earlier', 'stoppedAt': 'earlier'})
        argv = ['server.py', '--repo', str(self.root), '--resume-merge-request', request['id']]
        with patch.object(sys, 'argv', argv), patch('sys.stdout', new=io.StringIO()):
            m.main()
        resumed = self.review.merge_request()
        self.assertEqual(resumed['status'], 'pending')
        self.assertEqual({key: resumed[key] for key in m.REDELIVERED}, m.REDELIVERED, 'Redelivery starts over with a fresh pickup and preparation')
        for field in ('id', 'requestedAt', 'snapshotRef', 'snapshotCommit'):
            self.assertEqual(resumed[field], request[field])
        self.assertEqual(self.notify.call_count, 2)
        for fields in ({'workerPid': os.getpid()}, {'status': 'cancelled'}):
            m.write_json(Path(request['path']), {**resumed, **fields})
            with patch.object(sys, 'argv', argv), patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit):
                    m.main()
        self.assertEqual(self.notify.call_count, 2)

    def test_page_restarts_a_merge_that_needs_attention_once_and_explains_when_it_cannot(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        path, store = Path(request['path']), self.review.store
        exited = subprocess.Popen(['true'])
        exited.wait()
        session_path, handoff_path = store / f'{self.review.session_id}.json', store / f'{self.review.session_id}-review-handoff.json'
        failed = {**request, 'status': 'blocked', 'summary': 'Tests failed', 'workerPid': exited.pid, 'pickedUpAt': 'earlier', 'preparingAt': 'earlier', 'stoppedAt': 'earlier'}
        session = m.read_json(session_path, {})

        def refused(reason):
            before = path.read_text()
            self.assertRegex(m.merge_queue(store)['attention'][0]['restartBlocker'], reason)
            with patch.object(m, 'notify_merge_request') as notify, self.assertRaisesRegex(ValueError, reason):
                m.restart_request(store, request['id'])
            notify.assert_not_called()
            self.assertEqual(path.read_text(), before)

        m.write_json(path, {**failed, 'workerPid': os.getpid()})
        refused('still stopping')
        m.write_json(path, {**failed, 'mergePid': exited.pid})
        with patch.object(m, 'process_group_alive', return_value=True):
            refused('still stopping')
        m.write_json(path, failed)
        for other in ('another-request', 'merge-conflict-fix'):
            m.write_json(session_path, {**session, 'pendingIteration': {'id': other, 'request': 'More'}})
            refused('another request')
        m.write_json(session_path, {**session, 'pendingIteration': {'id': 'merge-' + request['id'], 'request': 'Merge'}})
        m.write_json(handoff_path, {'id': 'h', 'status': 'running', 'workerPid': os.getpid()})
        refused('sent review')
        handoff_path.unlink()
        self.git('checkout', '-b', 'elsewhere')
        refused('gone or on another branch')
        self.git('checkout', 'feature')
        # Only a linked worktree has a commondir file; one newer than the approval belongs to a recreated worktree.
        (self.root / '.git' / 'commondir').write_text('.\n')
        with patch.object(m, 'epoch_ms', return_value=1):
            refused('gone or on another branch')
        (self.root / '.git' / 'commondir').unlink()
        m.write_json(store / 'queue-history' / (request['id'] + '.json'), failed)
        m.write_json(path, {**failed, 'id': 'f' * 24, 'status': 'cancelled'})
        with self.assertRaisesRegex(ValueError, 'newer approval'):
            m.restart_request(store, request['id'])
        (store / 'queue-history' / (request['id'] + '.json')).unlink()

        # A record left pending or working by stopped processes needs attention on both pages and restarts the same way.
        for status in ('blocked', 'pending', 'working'):
            with self.subTest(status=status), patch.object(m, 'notify_merge_request') as notify:
                m.write_json(path, {**failed, 'status': status})
                self.assertEqual(self.review.state()['mergeRequest']['status'], 'blocked')
                m.restart_request(store, request['id'])
                restarted = self.review.merge_request()
                self.assertEqual({key: restarted[key] for key in m.REDELIVERED}, m.REDELIVERED)
                for field in ('id', 'requestedAt', 'agent', 'prompt', 'snapshotCommit'):
                    self.assertEqual(restarted[field], request[field])
                with self.assertRaisesRegex(ValueError, 'no longer needs attention'):
                    m.restart_request(store, request['id'])
                notify.assert_called_once()

        m.write_json(path, failed)
        server = self.serve()
        server.tool = {'title': 'App'}
        post = lambda: self.request(server, '/api/queue/restart', {'X-Review-Token': 'test-token', 'Content-Type': 'application/json'},
                                    json.dumps({'id': request['id']}).encode())
        with patch.object(m, 'notify_merge_request'):
            status, _, body = post()
            self.assertEqual((status, [r['id'] for r in json.loads(body)['pending']], json.loads(body)['attention']), (200, [request['id']], []))
            self.assertEqual(post()[0], 400)
        m.write_json(path, failed)
        with patch.object(m.subprocess, 'Popen', side_effect=OSError('No more processes')), patch.object(m, 'push_destinations', return_value={}):
            status, _, body = post()
        self.assertEqual((status, self.review.merge_request()['status']), (400, 'blocked'))
        self.assertIn('No more processes', json.loads(body)['error'], 'A delivery that never started is not a restart')

    def test_resume_refreshes_cli_only_for_the_original_conversation(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        argv = ['server.py', '--repo', str(self.root), '--resume-merge-request', request['id']]
        for provider, session, expected_cli in (
            ('codex', 'original-codex-chat', '/desktop/codex'),
            ('codex', 'another-chat', '/fake/codex'),
            ('claude', 'original-codex-chat', '/fake/codex'),
        ):
            m.write_json(Path(request['path']), {**request, 'status': 'blocked', 'workerPid': None})
            origin = {'provider': provider, 'sessionId': session, 'cli': '/desktop/codex'}
            with patch.object(sys, 'argv', argv), patch.object(m, 'detect_agent', return_value=origin), patch('sys.stdout', new=io.StringIO()):
                m.main()
            resumed = self.review.merge_request()
            self.assertEqual(resumed['agent'], {**request['agent'], 'cli': expected_cli})
            for field in ('id', 'requestedAt', 'revision', 'snapshotRef', 'snapshotCommit'):
                self.assertEqual(resumed[field], request[field])

    def test_real_delivery_waits_before_launch_and_skips_withdrawn_queue_item(self):
        self.check_delivery_queue(cancel_later=True)

    def test_real_delivery_launches_second_worker_only_after_first_finishes(self):
        self.check_delivery_queue(cancel_later=False)

    def test_real_deliveries_prepare_at_the_same_time_up_to_the_limit(self):
        self.check_delivery_queue(cancel_later=False, parallel=2)

    def check_delivery_queue(self, cancel_later, parallel=1):
        first, second = self.queued_pair()
        cli = self.review.store / 'fake-worker'
        cli.write_text('''#!/usr/bin/env python3
import fcntl, json, os, re, sys, time
from pathlib import Path
if sys.argv[1:] == ['queue', '--help']:
    print('Usage: codex queue --thread THREAD --message TEXT')
    sys.exit(0)
prompt = sys.argv[sys.argv.index("--message") + 1] if sys.argv[1] == "queue" else sys.stdin.read()
path = Path(re.search(r" at (.*?) and verify", prompt).group(1))
request = json.loads(path.read_text())
with (path.parent / 'queue.lock').open('a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Raises when a preparing approval holds the merge turn.
(path.parent / (request['id'] + '-started')).touch()
deadline = time.monotonic() + 10
while not (path.parent / 'release').exists():
    if time.monotonic() > deadline:
        raise AssertionError('Timed out waiting for test release')
    time.sleep(.05)
request.update(status='merged', summary='Validated once after preparation')
temp = path.with_suffix('.tmp')
temp.write_text(json.dumps(request))
temp.replace(path)
if '--output-last-message' in sys.argv:
    Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('Merged')
''')
        cli.chmod(0o755)
        for request in (first, second):
            request['agent'] = {**request['agent'], 'cli': str(cli)}
            request['parallel'] = parallel
            request['prompt'] = request['prompt'].replace(first['path'], request['path'])
            m.write_json(Path(request['path']), request)
        processes = []
        def launch(request):
            process = subprocess.Popen([sys.executable, str(m.ASSETS / 'agent.py'), request['path']],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            processes.append(process)
            return process
        def cleanup():
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)
        self.addCleanup(cleanup)
        def until(predicate):
            deadline = time.monotonic() + 5
            while not predicate():
                if time.monotonic() > deadline:
                    self.fail('Queue state did not arrive')
                time.sleep(.05)
        earlier = launch(first)
        until(lambda: (self.review.store / (first['id'] + '-started')).exists())
        later = launch(second)
        if parallel > 1:
            until(lambda: (self.review.store / (second['id'] + '-started')).exists())
        else:
            until(lambda: m.read_json(Path(second['path']), {})['delivery'] == 'queued')
            self.assertFalse((self.review.store / (second['id'] + '-started')).exists())
        queue = self.review.merge_queue()
        self.assertEqual((queue['current'], [entry['phase'] for entry in queue['pending']]),
                         (None, ['preparing', 'preparing' if parallel > 1 else 'waiting']))
        if cancel_later:
            m.write_json(Path(second['path']), {**m.read_json(Path(second['path']), {}), 'status': 'cancelled'})
            later.wait(timeout=5)
            self.assertFalse((self.review.store / (second['id'] + '-started')).exists())
        (self.review.store / 'release').touch()
        earlier.wait(timeout=5)
        later.wait(timeout=5)
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        if not cancel_later:
            self.assertTrue((self.review.store / (second['id'] + '-started')).exists())
            self.assertEqual(m.read_json(Path(second['path']), {})['status'], 'merged')
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_agent_delivery_uses_saved_context_and_preserves_result(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        request.pop('deliveryMode')
        m.write_json(Path(request['path']), request)
        def worker(command, **kwargs):
            self.assertIn('danger-full-access', command)
            self.assertIn('approval_policy="never"', command)
            self.assertIn(str(self.review.repo), command)
            self.assertEqual(kwargs['input'], request['prompt'])
            self.assertNotIn('CODEX_THREAD_ID', kwargs['env'])
            current = self.review.merge_request()
            self.assertEqual(current['delivery'], 'started')
            m.write_json(Path(request['path']), {**current, 'status': 'merged', 'summary': 'Done'})
            return subprocess.CompletedProcess(command, 0)
        with patch.dict(os.environ, {'CODEX_CLI_PATH': '/fake/codex', 'CODEX_THREAD_ID': 'original-chat'}), patch('agent.subprocess.run', side_effect=worker):
            deliver(request['path'])
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        self.assertEqual(self.review.merge_request()['summary'], 'Done')

    def approved_commit(self, base, path, text, gitlink=None):
        """A snapshot-like commit on base that changes one file or submodule pin, as a queued approval stores it."""
        blob = gitlink or subprocess.run(['git', 'hash-object', '-w', '--stdin'], cwd=self.root, input=text, capture_output=True, text=True, check=True).stdout.strip()
        index = self.root / '.git' / 'test-index'
        env = {**os.environ, 'GIT_INDEX_FILE': str(index)}
        subprocess.run(['git', 'read-tree', base], cwd=self.root, env=env, check=True)
        subprocess.run(['git', 'update-index', '--add', '--cacheinfo', f'{"160000" if gitlink else "100644"},{blob},{path}'], cwd=self.root, env=env, check=True)
        tree = subprocess.run(['git', 'write-tree'], cwd=self.root, env=env, capture_output=True, text=True, check=True).stdout.strip()
        index.unlink()
        return self.git('commit-tree', tree, '-p', base, '-m', 'approved')

    def queued_batch(self, *changes):
        base = self.git('rev-parse', 'main')
        requests = []
        for number, (path, text) in enumerate(changes):
            request = {'id': f'{number:024x}', 'status': 'pending', 'branch': f'feature-{number}', 'target': 'main',
                       'requestedAt': f'2026-01-01T00:00:0{number}+00:00', 'sessionId': f'session-{number}', 'title': f'fix(test): change {number}',
                       'snapshotBase': base, 'snapshotCommit': self.approved_commit(base, path, text),
                       'path': str(self.review.store / f'session-{number}-merge-request.json'), 'workerPid': os.getpid(),
                       'mergePid': os.getpid(), 'readyAt': f'9999-01-01T00:00:0{number}+00:00'}
            m.write_json(Path(request['path']), request)
            requests.append(request)
        return requests

    def batch_config(self, command, max_size=4):
        config = json.loads(json.dumps(m.CONFIG))
        config['merge']['batch'] = {'max': max_size, 'command': command, 'env': {'SKIP_TESTS': '1', 'BATCH': '{batch}'}}
        return config

    def test_batch_config_defaults_and_validation(self):
        config = m.load_config(self.root)
        self.assertEqual(config['merge']['batch'], {'max': 1, 'command': [], 'env': {}})
        self.assertEqual(config['merge']['pickup-timeout'], 600)
        self.assertEqual((config['merge']['parallel'], config['merge']['stalled-after']), (3, 300))
        settings = self.root / 'review.toml'
        os.environ['LOCAL_REVIEW_CONFIG'] = str(settings)
        settings.write_text('[merge.batch]\nmax = 3\ncommand = ["validate", "{commit}"]\n')
        self.assertEqual(m.load_config(self.root)['merge']['batch'], {'max': 3, 'command': ['validate', '{commit}'], 'env': {}})
        for text in ('[merge.batch]\nmax = 3\ncommand = ["validate"]\n', '[merge.batch]\nmax = 0\n',
                     '[merge.batch]\nenv = { SKIP = 1 }\n', '[merge.batch]\nsize = 2\n', '[merge]\npickup-timeout = -1\n',
                     '[merge]\nparallel = 0\n', '[merge]\nparallel = true\n', '[merge]\nstalled-after = -1\n', '[merge]\nstalled-after = "5m"\n'):
            settings.write_text(text)
            with self.assertRaises(ValueError, msg=text):
                m.load_config(self.root)

    def test_batch_stacks_waiting_approvals_validates_once_and_skips_only_matching_trees(self):
        first, second, conflicting, later = self.queued_batch(('a.txt', 'a\n'), ('b.txt', 'b\n'), ('a.txt', 'other\n'), ('c.txt', 'c\n'))
        record = self.root / 'validated'
        config = self.batch_config(['sh', '-c', f'git ls-tree --name-only {{commit}} > {record}; echo {{target}} >> {record}'])
        batch = m.validate_batch(self.review.store, self.root, config, first['id'])
        self.assertEqual(batch['status'], 'passed')
        self.assertEqual([member['id'] for member in batch['members']], [first['id'], second['id']], 'Stacking stops at the first conflict to keep queue order')
        self.assertIn('a.txt', record.read_text())
        self.assertIn('b.txt', record.read_text())
        self.assertTrue(record.read_text().endswith('main\n'))
        self.assertEqual(self.git('rev-parse', f'refs/local-review/batch/{batch["id"]}'), batch['commit'])
        self.assertEqual(self.git('rev-parse', batch['members'][0]['commit'] + '^'), self.git('rev-parse', 'main'))
        self.assertIsNone(m.validate_batch(self.review.store, self.root, config, first['id']), 'An approval joins one batch')
        member = batch['members'][1]
        self.assertEqual(m.validated_batch_env(self.review.store, config, second['id'], member['tree']), (batch['id'], {'SKIP_TESTS': '1', 'BATCH': batch['id']}))
        self.assertEqual(m.validated_batch_env(self.review.store, config, second['id'], batch['members'][0]['tree']), (None, {}))
        self.assertEqual(m.validated_batch_env(self.review.store, config, later['id'], member['tree']), (None, {}))
        for request in (first, second):
            m.write_json(Path(request['path']), {**request, 'status': 'merged'})
        failing = m.validate_batch(self.review.store, self.root, self.batch_config(['false']), conflicting['id'])
        self.assertEqual((failing['status'], [m['id'] for m in failing['members']]), ('failed', [conflicting['id'], later['id']]))
        self.assertEqual(m.validated_batch_env(self.review.store, config, later['id'], failing['members'][1]['tree']), (None, {}))

    def test_batch_needs_two_ready_members_and_takes_what_their_agents_prepared(self):
        first, second = self.queued_batch(('a.txt', 'a\n'), ('b.txt', 'b\n'))
        config = self.batch_config(['true', '{commit}'])
        self.assertIsNone(m.validate_batch(self.review.store, self.root, config, 'missing'), 'Only an active approval forms a batch')
        self.assertIsNone(m.validate_batch(self.review.store, self.root, self.batch_config(['true', '{commit}'], max_size=1), first['id']))
        for fields in ({'status': 'cancelled'}, {'mergePid': None, 'readyAt': None}):
            m.write_json(Path(second['path']), {**second, **fields})
            self.assertIsNone(m.validate_batch(self.review.store, self.root, config, first['id']), 'A batch never waits for or guesses unfinished work')
        self.assertFalse((self.review.store / 'batches').exists() and any((self.review.store / 'batches').glob('*.json')))
        prepared = self.approved_commit(self.git('rev-parse', 'main'), 'b.txt', 'b with the tests its agent added\n')
        m.write_json(Path(second['path']), {**second, 'readyCommit': prepared, 'readyBase': self.git('rev-parse', 'main')})
        batch = m.validate_batch(self.review.store, self.root, config, first['id'])
        self.assertEqual(self.git('show', batch['commit'] + ':b.txt'), 'b with the tests its agent added')

    def test_merge_adds_batch_environment_only_for_the_validated_tree(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.merge_request_id = request['id']
        self.review.config = self.batch_config(['true', '{commit}'])
        self.review.config['merge']['command'] = ['wt', 'merge', '{target}']
        self.git('add', '--all')
        tree = self.git('write-tree')
        self.git('reset', '-q')
        batch = {'id': 'feed' * 4, 'status': 'passed', 'members': [{'id': request['id'], 'tree': tree}]}
        m.write_json(self.review.store / 'batches' / 'feedfeedfeedfeed.json', batch)
        calls = []
        def command(args, **kwargs):
            calls.append((args, kwargs.get('env')))
            if args[0] == 'git':
                self.git(*args[1:])
        with patch.object(self.review, 'command', side_effect=command):
            self.review.start_merge(self.review.revision, 'fix(test): batched', 'Validated in a batch.')
            for _ in range(200):
                if self.review.job['status'] != 'running':
                    break
                time.sleep(.05)
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        self.assertEqual(calls[-1], (['wt', 'merge', 'main'], {'SKIP_TESTS': '1', 'BATCH': 'feed' * 4}))
        self.assertIn('validated this exact tree', self.review.job['log'])

    def test_pickup_timeout_releases_a_codex_conversation_that_never_inspects(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertEqual(request['pickupTimeout'], 600)
        m.write_json(Path(request['path']), {**request, 'pickupTimeout': 1})
        clock = iter([0, 0.5, 2])
        with patch('agent.subprocess.run', return_value=subprocess.CompletedProcess([], 0)), \
                patch('agent.time.monotonic', side_effect=lambda: next(clock)), patch('agent.time.sleep'):
            deliver(request['path'])
        saved = self.review.merge_request()
        self.assertEqual(saved['status'], 'blocked')
        self.assertIn('did not inspect this approval', saved['summary'])
        self.assertFalse((self.review.store / 'queue-owner.json').exists(), 'The queue moves on')

    def test_pickup_that_wins_the_race_with_the_timeout_keeps_the_turn(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        m.write_json(Path(request['path']), {**request, 'pickupTimeout': 1})
        times = iter([0, 5])
        def clock():
            value = next(times, 10)
            if value == 5:
                m.write_json(Path(request['path']), {**self.review.merge_request(), 'pickedUpAt': 'now'})
            return value
        def finish(_):
            m.write_json(Path(request['path']), {**self.review.merge_request(), 'status': 'merged'})
        with patch('agent.subprocess.run', return_value=subprocess.CompletedProcess([], 0)), \
                patch('agent.time.monotonic', side_effect=clock), patch('agent.time.sleep', side_effect=finish):
            deliver(request['path'])
        self.assertEqual(self.review.merge_request()['status'], 'merged')

    def test_inspecting_the_request_counts_as_pickup(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        argv = ['server.py', '--repo', str(self.root), '--merge-request', request['id']]
        with patch.object(sys, 'argv', argv), patch('sys.stdout', new=io.StringIO()):
            m.main()
        picked = self.review.merge_request()
        self.assertTrue(picked['pickedUpAt'])
        m.write_json(Path(request['path']), {**picked, 'pickupTimeout': 1})
        clock = iter([0, 5, 10])
        def finish(_):
            saved = self.review.merge_request()
            m.write_json(Path(request['path']), {**saved, 'status': 'merged'})
        with patch('agent.subprocess.run', return_value=subprocess.CompletedProcess([], 0)), \
                patch('agent.time.monotonic', side_effect=lambda: next(clock)), patch('agent.time.sleep', side_effect=finish):
            deliver(request['path'])
        self.assertEqual(self.review.merge_request()['status'], 'merged')

    def exited_pid(self):
        process = subprocess.Popen(['true'])
        process.wait()
        return process.pid

    def update(self, request, **fields):
        m.write_json(Path(request['path']), {**m.read_json(Path(request['path']), {}), **fields})

    def test_approvals_merge_in_the_order_they_are_ready_and_preparing_ones_hold_up_nobody(self):
        first, second = self.queued_pair()
        third = {**second, 'id': 'c' * 24, 'sessionId': 'third', 'path': str(self.review.store / 'third-merge-request.json')}
        m.write_json(Path(third['path']), third)
        for request in (first, second, third):
            self.update(request, workerPid=os.getpid(), preparingAt='2026-01-01T00:00:00+00:00')
        self.update(third, mergePid=os.getpid(), readyAt='2026-01-01T00:05:00+00:00')
        self.update(second, mergePid=os.getpid(), readyAt='2026-01-01T00:06:00+00:00')
        self.assertEqual([(r['id'], r['phase'], r['position']) for r in self.review.merge_queue()['pending']],
                         [(third['id'], 'ready', 1), (second['id'], 'ready', 2), (first['id'], 'preparing', 3)])
        with self.assertRaisesRegex(ValueError, 'ahead of this request'):
            with m.queue_slot(self.review.store, second['id']):
                self.fail('The one that was ready first merges first')
        order = []
        def execute(request):
            with m.queue_slot(self.review.store, request['id'], wait=True):
                order.append(request['id'])
                queue = self.review.merge_queue()
                self.assertEqual((queue['current'], queue['pending'][0]['phase']), (request['id'], 'merging'))
                self.update(request, status='merged', mergePid=None)
        waiting = [threading.Thread(target=execute, args=(request,)) for request in (second, third)]
        for thread in waiting:
            thread.start()
        for thread in waiting:
            thread.join(timeout=10)
        self.assertEqual(order, [third['id'], second['id']], 'The approval still being prepared came first and held up neither')
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_a_ready_approval_withdrawn_while_it_waits_never_gets_the_turn(self):
        first, second = self.queued_pair()
        self.update(second, mergePid=os.getpid(), readyAt='2026-01-01T00:05:00+00:00')
        failures = []
        def execute():
            try:
                with m.queue_slot(self.review.store, second['id'], wait=True):
                    failures.append('merged')
            except ValueError as error:
                failures.append(str(error))
        with patch.object(m, 'merge_left_running', return_value=True):
            waiting = threading.Thread(target=execute)
            waiting.start()
            time.sleep(.2)
            self.assertEqual(failures, [])
            self.update(second, status='cancelled')
            waiting.join(timeout=5)
        self.assertEqual(failures, ['No matching active approval in the merge queue'])

    def test_a_stopped_attempt_gives_its_turn_to_the_next_ready_approval(self):
        self.write('.config/local-review.toml', "[merge]\ncommand = ['git', 'status']\n[[merge.checks]]\ncommand = ['false']\n")
        self.review = m.Review(self.root, 'main')
        self.review.record_agent()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.update(request, workerPid=os.getpid(), preparingAt='2026-01-01T00:00:00+00:00', readyAt='2026-01-01T00:01:00+00:00')
        (behind,) = self.queued_batch(('b.txt', 'b\n'))
        with self.assertRaisesRegex(ValueError, 'Merge attempt failed'):
            self.review.execute_merge_request(request['id'], 'fix(test): broken', 'Fails its check.')
        stopped = self.review.merge_request()
        self.assertEqual((stopped['status'], stopped['mergePid'], stopped['readyAt'], stopped['stopSeenAt']), ('pending', None, None, None))
        self.assertTrue(stopped['stoppedAt'])
        self.assertIn('Command failed: false', stopped['summary'])
        self.assertEqual([(r['id'], r['phase']) for r in self.review.merge_queue()['pending']], [(behind['id'], 'ready'), (request['id'], 'stopped')])
        with m.queue_slot(self.review.store, behind['id']):
            pass

    def test_no_merge_starts_while_a_command_whose_worker_exited_still_runs(self):
        first, second = self.queued_pair()
        leader = subprocess.Popen([sys.executable, '-c', 'import subprocess, sys; print(subprocess.Popen([sys.executable, "-c", '
                                   '"import time; time.sleep(60)"], stdout=subprocess.DEVNULL).pid, flush=True)'], stdout=subprocess.PIPE, text=True, start_new_session=True)
        command_pid = int(leader.stdout.readline())
        self.addCleanup(lambda: m.process_alive(command_pid) and os.kill(command_pid, signal.SIGKILL))
        leader.wait()
        leader.stdout.close()
        self.update(first, status='working', workerPid=os.getpid(), mergePid=leader.pid, mergingAt=datetime.now().astimezone().isoformat())
        self.update(second, mergePid=os.getpid(), readyAt='2026-01-01T00:05:00+00:00')
        with self.assertRaisesRegex(ValueError, 'ahead of this request'):
            with m.queue_slot(self.review.store, second['id']):
                self.fail('Two merges must never run at the same time')
        self.assertEqual(m.settle_interrupted_merge(first['path'])['status'], 'working', 'It may still land')
        self.assertIsNone(m.merge_outcome(m.read_json(Path(first['path']), None)))
        self.update(first, status='pending', executionLog='/logs/execution.log')
        with patch.object(m.subprocess, 'Popen') as retry, self.assertRaisesRegex(ValueError, 'previous attempt still runs'):
            self.review.launch_merge_request(first['id'], 'fix(test): change', 'Description')
        retry.assert_not_called()
        self.assertEqual(self.review.merge_request()['mergePid'], leader.pid, 'The queue still sees the command')
        self.update(first, status='working')
        self.update(first, mergingAt='2026-01-01T00:00:00+00:00')
        with m.queue_slot(self.review.store, second['id']):
            pass  # An old record's process group ID belongs to something else by now.
        os.kill(command_pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while m.process_group_alive(leader.pid) and time.monotonic() < deadline:
            time.sleep(.05)
        settled = m.settle_interrupted_merge(first['path'])
        self.assertEqual((settled['status'], settled['mergePid'], settled['summary']), ('pending', None, m.INTERRUPTED))
        self.assertTrue(settled['stoppedAt'])

    def test_agents_prepare_up_to_the_limit_in_approval_order_and_a_ready_one_frees_its_place(self):
        first, second = self.queued_pair()
        third = {**second, 'id': 'c' * 24, 'requestedAt': '9999-01-02T00:00:00+00:00', 'path': str(self.review.store / 'third-merge-request.json')}
        m.write_json(Path(third['path']), third)
        for request in (first, second, third):
            self.update(request, workerPid=os.getpid())
        start = lambda request, limit=2: m.start_preparing(self.review.store, request['id'], limit)
        self.assertFalse(start(third), 'Two approvals came first')
        self.assertEqual((start(first), start(second), start(third)), (True, True, False))
        self.update(first, mergePid=os.getpid(), readyAt='2026-01-01T00:05:00+00:00')
        self.assertTrue(start(third), 'The first is ready, so its agent no longer prepares')
        self.update(third, preparingAt=None)
        self.update(first, mergePid=None, readyAt=None, stoppedAt='2026-01-01T00:06:00+00:00')
        self.assertFalse(start(third), 'The agent of a stopped attempt works on it again')
        self.update(third, preparingAt='2026-01-01T00:05:30+00:00')
        self.assertEqual(sum(m.preparing(r) for r in m.active_requests(self.review.store)), 3, 'It goes on although its place was taken meanwhile')
        fourth = {**third, 'id': 'd' * 24, 'requestedAt': '9999-01-03T00:00:00+00:00', 'path': str(self.review.store / 'fourth-merge-request.json'), 'preparingAt': None}
        m.write_json(Path(fourth['path']), {**fourth, 'workerPid': os.getpid()})
        self.assertFalse(start(fourth))
        self.update(first, mergePid=os.getpid(), readyAt='2026-01-01T00:07:00+00:00')
        self.assertFalse(start(fourth), 'Two still prepare, so nobody else starts')
        self.update(first, mergePid=None, readyAt=None)
        self.update(fourth, status='cancelled')
        self.update(third, preparingAt=None)
        self.update(second, workerPid=self.exited_pid())
        self.assertTrue(start(third), 'A delivery that died prepares nothing')
        self.update(third, status='cancelled')
        with self.assertRaisesRegex(ValueError, 'No matching active approval'):
            start(third)

    def test_an_execution_of_an_older_build_gets_the_turn_from_its_delivery_process(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        execution = subprocess.Popen(['sleep', '30'])
        self.addCleanup(execution.kill)
        self.update(request, mergePid=execution.pid)
        holder = threading.Thread(target=hold_turn_for_older_execution, args=(Path(request['path']), request, .05))
        holder.start()
        owner = {}
        deadline = time.monotonic() + 5
        while not owner and time.monotonic() < deadline:
            owner = m.read_json(self.review.store / 'queue-owner.json', {})
            time.sleep(.02)
        self.assertEqual((owner['id'], owner['pid'], owner['conversation']['sessionId']), (request['id'], os.getpid(), 'original-codex-chat'))
        execution.kill()
        execution.wait()
        self.update(request, status='merged')
        holder.join(timeout=5)
        self.assertFalse(holder.is_alive())
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_an_approval_saved_by_an_older_build_is_delivered_with_the_current_rules(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        older = ('The delivery process has reserved the repository merge queue. Inspect the request and queue to confirm that reservation is still alive. '
                 'Keep the reservation through preparation, validation and cleanup. '
                 'First fetch the merge target’s configured upstream if it has one. Integrate its latest commits into the local target '
                 'without dropping local commits. If the target has no configured upstream, use its latest local commit. ')
        saved = {**request, 'prompt': request['prompt'].replace(m.PREPARE_NOW + m.KEEP_TARGET, older)}
        self.assertIn('has reserved the repository merge queue', saved['prompt'])
        self.assertEqual(m.delivery_prompt(saved), request['prompt'])

    def wait_command(self, request, *args, cwd=None, option='--wait-merge-request'):
        return subprocess.run([sys.executable, str(TOOL / 'server.py'), option, request['id'], *args], cwd=cwd or self.root,
                              capture_output=True, text=True, timeout=30)

    def test_waiting_for_a_merge_works_from_any_checkout_and_says_how_it_ended(self):
        elsewhere = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        self.git('worktree', 'add', '-q', '--detach', str(elsewhere / 'main'), 'main')
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        wait = lambda *args: self.wait_command(request, *args, cwd=elsewhere / 'main')
        idle = wait()
        self.assertEqual((idle.returncode, idle.stdout.split(':')[0]), (1, 'STOPPED'), idle.stderr)
        self.assertIn('no execution is running', idle.stdout)
        self.update(request, mergePid=os.getpid(), readyAt='2026-01-01T00:05:00+00:00')
        running = wait('--wait', '0')
        self.assertEqual((running.returncode, running.stdout.splitlines()[-1].split(':')[0]), (3, 'RUNNING'), running.stderr)
        self.update(request, **m.stopped_fields('SwiftLint: line too long'), executionLog='/logs/execution.log')
        with patch.dict(os.environ, {'CODEX_THREAD_ID': 'someone-else'}):
            self.assertEqual(wait().returncode, 1)
        self.assertIsNone(self.review.merge_request()['stopSeenAt'], 'Somebody else looking does not mean its agent knows')
        stopped = wait()
        self.assertEqual(stopped.returncode, 1)
        for text in ('without merging and nothing is running', '/logs/execution.log', 'SwiftLint: line too long'):
            self.assertIn(text, stopped.stdout)
        self.assertTrue(self.review.merge_request()['stopSeenAt'])
        self.update(request, status='merged', mergedCommit='a' * 40)
        merged = wait()
        self.assertEqual((merged.returncode, merged.stdout), (0, f'MERGED: feature landed on main as {"a" * 12}.\n'))
        self.assertEqual(self.wait_command({'id': 'f' * 24}).returncode, 2)

    def test_waiting_never_waits_for_an_execution_that_holds_its_approval(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        wait = lambda: m.wait_for_merge(self.review.store, request['id'], 0, 'local-review', report=said.append)
        with Path(request['path']).with_suffix('.lock').open('a') as lock:
            m.fcntl.flock(lock, m.fcntl.LOCK_EX)
            for pid in (os.getpid(), self.exited_pid()):
                m.write_json(Path(request['path']), {**request, 'mergePid': pid, 'readyAt': '2026-01-01T00:05:00+00:00'})
                said, started = [], time.monotonic()
                self.assertEqual(wait(), 3)
                self.assertLess(time.monotonic() - started, 1)
                self.assertIn('RUNNING', said[-1])
        said = []
        self.assertEqual(wait(), 1)
        self.assertIn(m.INTERRUPTED, said[-1])

    def test_waiting_returns_when_the_execution_dies_without_a_word(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        execution = subprocess.Popen(['sleep', '30'], start_new_session=True)
        self.addCleanup(execution.kill)
        self.update(request, workerPid=os.getpid(), mergePid=execution.pid, readyAt='2026-01-01T00:05:00+00:00')
        said, status = [], []
        waiting = threading.Thread(target=lambda: status.append(m.wait_for_merge(self.review.store, request['id'], 20, 'local-review', poll=.05, report=said.append)))
        waiting.start()
        time.sleep(.3)
        self.assertEqual((status, said), ([], ['Ready. Approvals that merge before it: 0.']))
        execution.kill()
        execution.wait()
        waiting.join(timeout=5)
        self.assertEqual(status, [1])
        self.assertIn(m.INTERRUPTED, said[-1])

    def test_a_request_can_be_inspected_from_any_checkout(self):
        elsewhere = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, elsewhere, ignore_errors=True)
        self.git('worktree', 'add', '-q', '--detach', str(elsewhere / 'main'), 'main')
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        inspect = lambda: self.wait_command(request, cwd=elsewhere / 'main', option='--merge-request')
        shown = inspect()
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual((json.loads(shown.stdout)['id'], json.loads(shown.stdout)['changedSinceApproval']), (request['id'], False))
        self.assertTrue(self.review.merge_request()['pickedUpAt'])
        self.git('checkout', '-q', '-b', 'moved-on')
        gone = json.loads(inspect().stdout)
        self.assertEqual((gone['id'], gone['worktree']), (request['id'], 'gone or on another branch'))

    def claude_approval(self, stalled_after=1):
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'}), patch.object(m.shutil, 'which', return_value='/fake/claude'):
            self.review.record_agent()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.update(request, stalledAfter=stalled_after)
        return self.review.merge_request()

    def assistant_event(self, seconds=0):
        return json.dumps({'type': 'assistant', 'timestamp': (datetime.now().astimezone() + timedelta(seconds=seconds)).isoformat()}) + '\n'

    def test_a_turn_that_goes_on_waiting_for_a_stopped_merge_is_ended_and_told_why(self):
        """The real gate and a CLI that waits blindly, as two agents did for two hours each."""
        request = self.claude_approval()
        cli, runs = self.review.store / 'claude', self.review.store / 'runs'
        runs.mkdir()
        cli.write_text(f'''#!{sys.executable}
import json, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path
runs, path = Path({str(runs)!r}), Path({request['path']!r})
def say(event):
    print(json.dumps(event), flush=True)
for line in sys.stdin:
    message = json.loads(line)
    if message['type'] == 'control_request':
        say({{'type': 'control_response', 'response': {{'request_id': message['request_id'], 'subtype': 'success',
             'response': {{'mcpServers': [{{'name': 'claude.ai Figma', 'status': 'connected', 'scope': 'claudeai'}}]}}}}}})
        continue
    number = len(list(runs.glob('*.txt')))
    (runs / f'{{number}}.txt').write_text(json.dumps(message))
    saved = json.loads(path.read_text())
    if number == 0:
        command = subprocess.Popen(['sleep', '60'], start_new_session=True)
        detached = subprocess.run(['sh', '-c', 'sleep 60 >/dev/null 2>&1 & echo $!'], capture_output=True, text=True).stdout
        (runs / 'pids').write_text(f'{{command.pid}} {{detached}}')
        say({{'type': 'assistant', 'timestamp': datetime.now(timezone.utc).isoformat()}})
        time.sleep(.1)
        saved.update(status='pending', stoppedAt=datetime.now(timezone.utc).isoformat(), stopSeenAt=None, summary='SwiftLint: line too long')
        path.write_text(json.dumps(saved))
        while True:
            say({{'type': 'tool_progress'}})
            time.sleep(.2)
    saved.update(status='merged')
    path.write_text(json.dumps(saved))
    say({{'type': 'result', 'result': 'Fixed the line and merged.'}})
    break
''')
        cli.chmod(0o755)
        self.update(request, agent={**request['agent'], 'cli': str(cli)})
        started = time.monotonic()
        with patch.object(connector_gate, 'POLL', .05), patch.object(connector_gate, 'INTERRUPT_POLL', .1):
            deliver(request['path'])
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        self.assertEqual(len(list(runs.glob('*.txt'))), 2)
        told = (runs / '1.txt').read_text()
        for text in ('stopped at', 'SwiftLint: line too long', 'Your previous turn was still waiting', '--wait-merge-request ' + request['id']):
            self.assertIn(text, told)
        self.assertIn('tool_progress', (self.review.store / (request['id'] + '-agent.log')).read_text(), 'The log keeps the turn that was ended')
        command, detached = map(int, (runs / 'pids').read_text().split())
        self.addCleanup(lambda: m.process_alive(detached) and os.kill(detached, signal.SIGKILL))
        self.assertFalse(m.process_alive(command), 'A command in a session of its own would overlap the resumed turn')
        self.assertTrue(m.process_alive(detached), 'Detached work, such as a merge execution, goes on')

    def test_a_stop_is_only_brought_up_when_its_agent_missed_it(self):
        request = self.claude_approval(stalled_after=60)
        log = self.review.store / 'agent.log'
        stop = lambda ago, **fields: self.update(request, **m.stopped_fields('Failed') | {
            'stoppedAt': (datetime.now().astimezone() - timedelta(seconds=ago)).isoformat(), **fields})
        stalled = lambda: StalledMerge(request['path'], log).unnoticed()
        log.write_text(self.assistant_event(-300))
        stop(30)
        self.assertFalse(stalled(), 'It may be about to look')
        stop(90)
        self.assertTrue(stalled())
        stop(90, stopSeenAt='2026-01-01T00:00:00+00:00')
        self.assertFalse(stalled(), 'It asked for the request, so it knows')
        stop(200)
        log.write_text(self.assistant_event(-90))
        self.assertFalse(stalled(), 'It did something since, such as starting a long test run')
        stop(900)
        log.write_text(self.assistant_event(-400))
        self.assertTrue(stalled(), 'Nothing for far longer than a test run takes')
        stop(900, stalledAfter=0)
        self.assertFalse(stalled(), 'Turned off')
        self.update(request, stalledAfter=60, mergePid=os.getpid())
        self.assertFalse(stalled(), 'A new attempt runs')

    def run_claude_turns(self, request, *turns):
        prompts = []
        def resumed(command, **kwargs):
            prompts.append(kwargs['input'])
            turns[min(len(prompts), len(turns)) - 1](kwargs['stdout'])
            return subprocess.CompletedProcess(command, 0)
        with patch('agent.connector_gate.run_to_end', side_effect=as_gated_run(resumed)):
            deliver(request['path'])
        return prompts

    def test_a_merge_that_stops_after_its_agents_turn_ended_goes_back_to_the_agent(self):
        request = self.claude_approval()
        def leaves_it_running(log):
            log.write(self.assistant_event())
            log.write(json.dumps({'type': 'result', 'result': 'The merge runs; I will report back.'}) + '\n')
            time.sleep(.05)
            self.update(request, **m.stopped_fields('Tests failed'))
        prompts = self.run_claude_turns(request, leaves_it_running, lambda _: self.update(request, status='merged'))
        self.assertEqual(len(prompts), 2)
        self.assertIn('Tests failed', prompts[1])
        self.assertNotIn('Your previous turn was still waiting', prompts[1])
        self.assertEqual(self.review.merge_request()['status'], 'merged')

    def test_an_agent_that_ends_its_turn_with_a_question_after_a_stop_is_left_alone(self):
        request = self.claude_approval()
        def asks(log):
            self.update(request, **m.stopped_fields('The snapshot changed'))
            time.sleep(.05)
            log.write(self.assistant_event())
            log.write(json.dumps({'type': 'result', 'result': 'Should the empty state keep its button?'}) + '\n')
        self.assertEqual(len(self.run_claude_turns(request, asks)), 1)
        saved = self.review.merge_request()
        self.assertEqual((saved['status'], saved['summary']), ('blocked', 'Should the empty state keep its button?'))

    def test_an_agent_that_never_fixes_its_merge_is_told_a_limited_number_of_times(self):
        request = self.claude_approval()
        prompts = self.run_claude_turns(request, lambda _: self.update(request, **m.stopped_fields('Still broken')))
        self.assertEqual(len(prompts), 1 + STOP_NOTICES)
        self.assertEqual(self.review.merge_request()['status'], 'blocked')

    def test_a_codex_conversation_is_told_once_per_stopped_attempt(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.update(request, stalledAfter=60)
        messages, ticks = [], []
        def queued(command, **kwargs):
            messages.append(command[command.index('--message') + 1])
            return subprocess.CompletedProcess(command, 0)
        def tick(_):
            ticks.append(True)
            if len(ticks) in (1, 4):
                self.update(request, **m.stopped_fields(f'Tests failed {len(ticks)}') | {'stoppedAt': '2026-01-01T00:00:00+00:00'})
            elif len(ticks) == 7:
                self.update(request, status='merged')
        with patch('agent.subprocess.run', side_effect=queued), patch('agent.time.sleep', side_effect=tick):
            deliver(request['path'])
        self.assertEqual(len(messages), 3)
        self.assertIn('Tests failed 1', messages[1])
        self.assertIn('Tests failed 4', messages[2])

    def codex_stops(self, returncode, again):
        """Deliver to a Codex conversation whose merge stops, and stops again after each notice when `again`."""
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.update(request, stalledAfter=60)
        messages, now = [], [1000.0]
        def queued(command, **kwargs):
            messages.append(command[command.index('--message') + 1])
            if len(messages) > 1:
                kwargs['stdout'].write('Codex is not running\n' if returncode else '')
            return subprocess.CompletedProcess(command, returncode if len(messages) > 1 else 0)
        def tick(_):
            now[0] += 30
            saved = self.review.merge_request()
            if not saved.get('stoppedAt') or again and saved.get('stopSeenAt'):
                self.update(request, **m.stopped_fields('Tests failed') | {'stoppedAt': '2026-01-01T00:00:00+00:00'})
            self.assertLess(now[0], 5000, 'It never ends')
        with patch('agent.subprocess.run', side_effect=queued), patch('agent.time.sleep', side_effect=tick), patch('agent.time.monotonic', side_effect=lambda: now[0]):
            deliver(request['path'])
        return messages, self.review.merge_request()

    def test_a_notice_that_cannot_be_sent_is_sent_again_and_then_needs_attention(self):
        messages, saved = self.codex_stops(returncode=1, again=False)
        self.assertEqual(len(messages), 1 + STOP_NOTICES)
        self.assertEqual((saved['status'], saved['delivery'], saved['stopSeenAt']), ('blocked', 'failed', None))
        for text in ('could not be sent', 'Codex is not running', 'Tests failed'):
            self.assertIn(text, saved['summary'])

    def test_a_codex_merge_that_keeps_stopping_unnoticed_needs_attention(self):
        messages, saved = self.codex_stops(returncode=0, again=True)
        self.assertEqual(len(messages), 1 + STOP_NOTICES)
        self.assertEqual(saved['status'], 'blocked')
        for text in (f'was told {STOP_NOTICES} times', 'Tests failed'):
            self.assertIn(text, saved['summary'])

    def test_execution_rebases_prepared_changes_onto_an_advanced_target(self):
        self.write('notes.txt', 'uncommitted approved file\n')
        self.review.refresh()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.git('checkout', '-q', 'main')
        main = self.git('rev-parse', 'HEAD')
        self.git('checkout', '-q', 'feature')
        advanced = self.approved_commit(main, 'other.txt', 'landed meanwhile\n')
        self.git('update-ref', 'refs/heads/main', advanced)
        self.review.refresh()
        self.review.rebase_onto_target(request['id'])
        self.assertEqual(self.git('rev-parse', 'HEAD^'), advanced)
        self.assertEqual((self.root / 'Interactor.swift').read_text(), 'let value = 2\n')
        self.assertEqual((self.root / 'notes.txt').read_text(), 'uncommitted approved file\n')
        self.assertEqual((self.root / 'other.txt').read_text(), 'landed meanwhile\n')
        self.assertEqual(self.git('status', '--porcelain'), '')
        conflicting = self.approved_commit(advanced, 'Interactor.swift', 'let value = 9\n')
        self.git('update-ref', 'refs/heads/main', conflicting)
        self.review.refresh()
        before = self.git('rev-parse', 'HEAD')
        with self.assertRaisesRegex(ValueError, 'conflict'):
            self.review.rebase_onto_target(request['id'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), before, 'A conflict leaves the prepared branch untouched')
        pinned = self.approved_commit(advanced, 'proto', None, gitlink=advanced)
        self.git('update-ref', 'refs/heads/main', pinned)
        self.review.refresh()
        with self.assertRaisesRegex(ValueError, 'submodule pin'):
            self.review.rebase_onto_target(request['id'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), before, 'A moved pin needs its checkout updated by the agent')

    def commit_series(self):
        """Two commits on the feature branch; the second keeps its own author, date and body."""
        self.git('commit', '-qam', 'feat(test): first')
        self.write('b.txt', 'b\n')
        self.git('add', 'b.txt')
        subprocess.run(['git', 'commit', '-qm', 'fix(test): second\n\nKeeps its body.'], cwd=self.root, check=True,
                       env={**os.environ, 'GIT_AUTHOR_NAME': 'Author', 'GIT_AUTHOR_EMAIL': 'author@example.com', 'GIT_AUTHOR_DATE': '1000000000 +0100'})
        return self.git('rev-parse', 'HEAD~1'), self.git('rev-parse', 'HEAD')

    def keep_commits_approval(self):
        self.review.session['mergeDraft'] = {'title': '', 'description': '', 'keepCommits': True}
        self.review.save_session('mergeDraft')
        self.review.refresh()
        return self.review.request_merge(self.review.approval_revision(), '', '', '', True)

    def execute_keep_commits(self, request, merge_command=None, command_line=('wt', 'merge', '{target}', '--no-commit', '--no-rebase')):
        """Execute with a merge command that fast-forwards the target to the branch, like wt merge --no-commit --no-rebase."""
        config = json.loads(json.dumps(m.CONFIG))
        config['merge']['command'] = list(command_line)
        calls, failure = [], None
        def command(args, **kwargs):
            calls.append(args)
            if args[0] == 'git':
                self.git(*args[1:])
            else:
                (merge_command or (lambda: self.git('update-ref', 'refs/heads/main', 'HEAD')))()
        with patch.object(self.review, 'command', side_effect=command), patch.object(m, 'load_config', return_value=config):
            try:
                self.review.execute_queued_merge(request['id'], 'feat(test): series', 'Lands the series.')
            except ValueError as error:
                failure = error
        return calls, failure

    def subjects(self, revisions):
        return self.git('log', '--reverse', '--format=%s', revisions).splitlines()

    def test_keep_commits_is_drafted_by_the_agent_shown_and_frozen_in_the_approval(self):
        first, second = self.commit_series()
        self.review.begin_iteration('series', 'Split per screen')
        self.review.finish_iteration('series', 'Done', 'feat(test): series', 'Lands as two commits.', keep_commits=True)
        self.review.refresh()
        merge = self.review.state()['merge']
        self.assertTrue(merge['keepCommits'])
        self.assertEqual([(c['commit'], c['subject'], c['merge']) for c in merge['commits']],
                         [(first, 'feat(test): first', False), (second, 'fix(test): second', False)])
        with self.assertRaisesRegex(ValueError, 'changed whether the branch lands as separate commits'):
            self.review.request_merge(self.review.approval_revision(), '', '', '', False)
        with self.assertRaisesRegex(ValueError, 'commits changed since the page loaded'):
            self.review.request_merge(self.review.approval_revision(), '', '', '', True, [second, first])
        request = self.review.request_merge(self.review.approval_revision(), '', '', '', True, [first, second])
        self.assertTrue(request['keepCommits'])
        self.assertEqual(request['commits'], [{'commit': first, 'subject': 'feat(test): first'}, {'commit': second, 'subject': 'fix(test): second'}])
        self.assertIn(m.KEEP_COMMITS, request['prompt'])
        self.assertNotIn('Prepare one sensible commit', request['prompt'])
        entry = m.merge_queue(self.review.store)['pending'][0]
        self.assertEqual((entry['keepCommits'], len(entry['commits'])), (True, 2))
        self.review.begin_iteration('squash', 'Squash after all')
        self.review.finish_iteration('squash', 'Done', 'feat(test): series', 'Lands as one commit.')
        self.assertNotIn('keepCommits', self.review.session['mergeDraft'], 'Each interaction states the mode again')
        self.assertTrue(self.review.merge_request()['keepCommits'], 'The approval keeps the mode the person approved')

    def test_squashing_stays_the_default(self):
        self.commit_series()
        self.review.refresh()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertFalse(request['keepCommits'])
        self.assertNotIn('commits', request)
        self.assertEqual(self.review.state()['merge']['commits'], [])
        self.assertIn('Prepare one sensible commit', request['prompt'])
        calls, failure = self.execute_keep_commits(request)
        self.assertIsNone(failure)
        self.assertEqual(self.subjects('HEAD~1..main'), ['feat(test): series'])
        self.assertNotIn('mergedCommits', self.review.merge_request())

    def test_keep_commits_execution_lands_each_commit_and_amends_uncommitted_content(self):
        first, second = self.commit_series()
        start = self.git('rev-parse', 'main')
        self.write('notes.txt', 'uncommitted approved file\n')
        request = self.keep_commits_approval()
        calls, failure = self.execute_keep_commits(request)
        self.assertIsNone(failure, self.review.job['log'])
        self.assertNotIn(['git', 'reset', '--soft', start], calls, 'Nothing is squashed')
        self.assertIn(['git', 'commit', '--amend', '--no-edit'], calls)
        self.assertEqual(self.subjects(f'{start}..main'), ['feat(test): first', 'fix(test): second'])
        self.assertEqual(self.git('rev-parse', 'main~1'), first, 'Commits before the last land unchanged')
        self.assertIn('notes.txt', self.git('show', '--name-only', '--format=', 'main'), 'Uncommitted content joins the last commit')
        self.assertEqual(self.git('log', '-1', '--format=%ae %B', 'main'), 'author@example.com fix(test): second\n\nKeeps its body.')
        saved = self.review.merge_request()
        self.assertEqual(saved['status'], 'merged')
        self.assertEqual(saved['mergedCommit'], self.git('rev-parse', 'main'))
        self.assertEqual(saved['mergedCommits'], [{'commit': first, 'subject': 'feat(test): first'},
                                                  {'commit': self.git('rev-parse', 'main'), 'subject': 'fix(test): second'}])
        self.assertIn('Landing 2 commits as they are', saved['summary'])
        landed = m.landed_merge(self.review.common, {**saved, 'status': 'working', 'mergePid': None})
        self.assertEqual(landed['mergedCommits'], saved['mergedCommits'], 'A worker that exits after landing is recorded with every commit')

    def test_keep_commits_replays_the_series_onto_a_moved_target(self):
        first, second = self.commit_series()
        self.write('notes.txt', 'uncommitted approved file\n')
        (self.root / '.git' / 'info' / 'exclude').write_text('forced.txt\n')
        self.write('forced.txt', 'force-added\n')
        self.git('add', '-f', 'forced.txt')
        request = self.keep_commits_approval()
        advanced = self.approved_commit(self.git('rev-parse', 'main'), 'other.txt', 'landed meanwhile\n')
        self.git('update-ref', 'refs/heads/main', advanced)
        self.review.refresh()
        self.review.merge_keep_commits = True
        self.review.rebase_onto_target(request['id'])
        self.assertEqual(self.git('rev-parse', 'HEAD~2'), advanced)
        self.assertEqual(self.subjects(f'{advanced}..HEAD'), ['feat(test): first', 'fix(test): second'])
        self.assertEqual(self.git('log', '-1', '--format=%an <%ae> %ad %B', '--date=raw', 'HEAD'),
                         'Author <author@example.com> 1000000000 +0100 fix(test): second\n\nKeeps its body.')
        self.assertEqual(self.git('status', '--porcelain'), 'A  forced.txt\nA  notes.txt', 'Uncommitted content stays uncommitted, staged, on the replayed tip')
        self.assertNotIn('Prepared content', self.git('reflog', '--format=%s', 'feature'), 'No synthetic commit is ever the branch tip')
        self.assertEqual((self.root / 'other.txt').read_text(), 'landed meanwhile\n')
        self.assertIn('Replayed 2 commits', self.review.job['log'])
        conflicting = self.approved_commit(advanced, 'b.txt', 'other b\n')
        self.git('update-ref', 'refs/heads/main', conflicting)
        self.review.refresh()
        before = self.git('rev-parse', 'HEAD')
        with self.assertRaisesRegex(ValueError, 'Rebase, resolve, validate and retry the same request'):
            self.review.rebase_onto_target(request['id'])
        self.assertEqual((self.git('rev-parse', 'HEAD'), self.git('status', '--porcelain')), (before, 'A  forced.txt\nA  notes.txt'),
                         'A conflict leaves the prepared branch untouched')

    def test_keep_commits_execution_rebases_and_records_the_landed_series(self):
        self.commit_series()
        request = self.keep_commits_approval()
        advanced = self.approved_commit(self.git('rev-parse', 'main'), 'other.txt', 'landed meanwhile\n')
        self.git('update-ref', 'refs/heads/main', advanced)
        calls, failure = self.execute_keep_commits(request)
        self.assertIsNone(failure, self.review.job['log'])
        self.assertEqual(self.subjects(f'{advanced}..main'), ['feat(test): first', 'fix(test): second'])
        self.assertEqual([c['subject'] for c in self.review.merge_request()['mergedCommits']], ['feat(test): first', 'fix(test): second'])
        self.assertNotIn(['git', 'commit', '--amend', '--no-edit'], calls, 'A clean worktree adds nothing to the last commit')
        self.assertEqual(self.git('show', 'main:other.txt'), 'landed meanwhile', 'The landed tip keeps what the target gained meanwhile')

    def test_keep_commits_refuses_merges_unconventional_titles_and_a_squashing_merge_command(self):
        self.commit_series()
        self.git('commit', '-q', '--allow-empty', '-m', 'wip')
        request = self.keep_commits_approval()
        _, failure = self.execute_keep_commits(request)
        self.assertRegex(str(failure), '"wip" is not titled as a Conventional Commit')
        self.assertEqual(self.review.merge_request()['status'], 'pending')
        self.git('reset', '-q', '--hard', 'HEAD~1')
        self.git('checkout', '-q', '-b', 'side', 'main')
        self.write('c.txt', 'c\n')
        self.git('add', 'c.txt')
        self.git('commit', '-qm', 'feat(test): side')
        self.git('checkout', '-q', 'feature')
        self.git('merge', '-q', '--no-ff', '-m', 'chore(test): merge side', 'side')
        self.review.refresh()
        _, failure = self.execute_keep_commits(request)
        self.assertRegex(str(failure), 'is a merge commit')
        self.git('reset', '-q', '--hard', 'HEAD~1')
        self.review.refresh()
        _, failure = self.execute_keep_commits(request, command_line=('wt', 'merge', '{target}'))
        self.assertRegex(str(failure), 'squashes the branch')
        _, failure = self.execute_keep_commits(request, merge_command=lambda: None)
        self.assertRegex(str(failure), 'does not contain the branch tip')
        self.assertEqual(self.review.merge_request()['status'], 'pending', 'A target the command left alone can be retried')
        start = self.git('rev-parse', 'main')
        squash = lambda: self.git('update-ref', 'refs/heads/main', self.git('commit-tree', 'HEAD^{tree}', '-p', 'main', '-m', 'feat(test): squashed'))
        _, failure = self.execute_keep_commits(request, merge_command=squash)
        self.assertIsNone(failure)
        saved = self.review.merge_request()
        self.assertEqual((saved['status'], [c['subject'] for c in saved['mergedCommits']]), ('merged', ['feat(test): squashed']),
                         'Content the command landed rewritten is recorded as it landed, since its worktree may be gone')
        self.assertIn('rewrote the commits', saved['summary'])
        tip = self.git('rev-parse', 'HEAD')
        repeat = self.git('commit-tree', 'HEAD^{tree}', '-p', start, '-m', self.git('log', '-1', '--format=%B', 'HEAD'))
        self.git('update-ref', 'refs/heads/main', repeat)
        interrupted = {**saved, 'status': 'working', 'mergePid': None, 'preparedCommit': tip, 'preparedTarget': start}
        self.assertIsNone(m.landed_merge(self.review.common, interrupted), 'A squash repeating the tip\'s tree and message is not the series')
        self.assertEqual(m.landed_merge(self.review.common, {**interrupted, 'keepCommits': False})['mergedCommit'], repeat)

    def test_keep_commits_leader_validates_its_tip_with_the_batch(self):
        self.commit_series()
        request = self.keep_commits_approval()
        (follower,) = self.queued_batch(('c.txt', 'c\n'))
        m.write_json(Path(follower['path']), {**follower, 'requestedAt': '9999-01-01T00:00:00+00:00'})
        config = self.batch_config(['true', '{commit}'])
        config['merge']['command'] = ['wt', 'merge', '{target}', '--no-commit']
        calls = []
        def command(args, **kwargs):
            calls.append((args, kwargs.get('env')))
            if args[0] == 'git':
                self.git(*args[1:])
            else:
                self.git('update-ref', 'refs/heads/main', 'HEAD')
        with patch.object(self.review, 'command', side_effect=command), patch.object(m, 'load_config', return_value=config):
            self.review.execute_queued_merge(request['id'], 'feat(test): series', 'Validated with the queue.')
        batch = next(m.batch_for(self.review.store, request['id']))
        self.assertEqual((batch['status'], [member['id'] for member in batch['members']]), ('passed', [request['id'], follower['id']]))
        self.assertEqual(batch['members'][0]['tree'], self.git('rev-parse', 'main^{tree}'), 'The batch validates the tip the series lands with')
        self.assertEqual(calls[-1], (['wt', 'merge', 'main', '--no-commit'], {'SKIP_TESTS': '1', 'BATCH': batch['id']}))
        self.assertEqual(len(self.review.merge_request()['mergedCommits']), 2)

    def test_rebase_refuses_content_saved_while_merging(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        advanced = self.approved_commit(self.git('rev-parse', 'main'), 'other.txt', 'landed meanwhile\n')
        self.git('update-ref', 'refs/heads/main', advanced)
        self.review.refresh()
        before = self.git('rev-parse', 'HEAD')
        snapshot = self.review.snapshot
        calls = []
        def saving(name):
            calls.append(name)
            if len(calls) == 2:
                self.write('Interactor.swift', 'let value = 7\n')
            return snapshot(name)
        with patch.object(self.review, 'snapshot', side_effect=saving), self.assertRaisesRegex(ValueError, 'changed while moving'):
            self.review.rebase_onto_target(request['id'])
        self.assertEqual((self.git('rev-parse', 'HEAD'), (self.root / 'Interactor.swift').read_text()), (before, 'let value = 7\n'))

    def test_execution_rebases_before_freezing_the_attempt(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        advanced = self.approved_commit(self.git('rev-parse', 'main'), 'other.txt', 'landed meanwhile\n')
        self.git('update-ref', 'refs/heads/main', advanced)
        with patch.object(self.review, 'start_merge') as merge, self.assertRaisesRegex(ValueError, 'Merge attempt failed'):
            self.review.execute_queued_merge(request['id'], 'fix(test): rebased', 'Rebased automatically.')
        merge.assert_called_once()
        self.assertEqual(self.git('rev-parse', 'HEAD^'), advanced)
        self.assertEqual(self.review.target_head, advanced)

    def test_execution_validates_its_prepared_commit_with_the_approvals_waiting_behind_it(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        (follower,) = self.queued_batch(('b.txt', 'b\n'))
        m.write_json(Path(follower['path']), {**follower, 'requestedAt': '9999-01-01T00:00:00+00:00'})
        record = self.root / '.git' / 'validated'
        self.review.merge_request_id = request['id']
        self.review.config = self.batch_config(['sh', '-c', f'git ls-tree --name-only {{commit}} > {record}'])
        self.review.config['merge']['command'] = ['wt', 'merge', '{target}']
        phases = []
        calls = []
        def command(args, **kwargs):
            calls.append((args, kwargs.get('env')))
            if args[0] == 'git':
                self.git(*args[1:])
        real_validate, real_popen = m.validate_batch, subprocess.Popen
        def validate(*args, **kwargs):
            def observe(*command, **options):
                if Path(getattr(options.get('stdout'), 'name', '')).parent.name == 'batches':
                    phases.append(next(e['phase'] for e in m.merge_queue(self.review.store)['pending'] if e['id'] == request['id']))
                return real_popen(*command, **options)
            with patch.object(m.subprocess, 'Popen', side_effect=observe):
                return real_validate(*args, **kwargs)
        with patch.object(self.review, 'command', side_effect=command), patch.object(m, 'validate_batch', side_effect=validate):
            self.review.start_merge(self.review.revision, 'fix(test): batched', 'Validated with the queue.')
            for _ in range(200):
                if self.review.job['status'] != 'running':
                    break
                time.sleep(.05)
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        batch = next(m.batch_for(self.review.store, request['id']))
        self.assertEqual((batch['status'], [member['id'] for member in batch['members']]), ('passed', [request['id'], follower['id']]))
        self.assertEqual(batch['members'][0]['tree'], self.git('rev-parse', 'HEAD^{tree}'), 'The batch validates the prepared commit, not the approved snapshot')
        self.assertIn('b.txt', record.read_text())
        self.assertIn('batching', phases, 'The queue shows the batch while it validates')
        self.assertEqual(calls[-1], (['wt', 'merge', 'main'], {'SKIP_TESTS': '1', 'BATCH': batch['id']}))
        self.assertIn(f'Merge batch {batch["id"]} with feature-0 passed', self.review.job['log'])

    def batched_execution(self, batch_command, during_batch=None):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        (follower,) = self.queued_batch(('b.txt', 'b\n'))
        m.write_json(Path(follower['path']), {**follower, 'requestedAt': '9999-01-01T00:00:00+00:00'})
        self.review.merge_request_id = request['id']
        self.review.config = self.batch_config(batch_command)
        self.review.config['merge']['command'] = ['wt', 'merge', '{target}']
        calls = []
        def command(args, **kwargs):
            calls.append((args, kwargs.get('env')))
            if args[0] == 'git':
                self.git(*args[1:])
        real_validate = m.validate_batch
        def validate(*args, **kwargs):
            batch = real_validate(*args, **kwargs)
            if during_batch:
                during_batch()
            return batch
        with patch.object(self.review, 'command', side_effect=command), patch.object(m, 'validate_batch', side_effect=validate):
            self.review.start_merge(self.review.revision, 'fix(test): batched', 'Validated with the queue.')
            for _ in range(200):
                if self.review.job['status'] != 'running':
                    break
                time.sleep(.05)
        return request, calls

    def test_a_batch_that_cannot_run_leaves_the_execution_to_full_validation(self):
        request, calls = self.batched_execution(['/nonexistent/validate-batch', '{commit}'])
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        self.assertEqual(calls[-1], (['wt', 'merge', 'main'], None), 'Without a passed batch the merge runs its own tests')
        self.assertEqual(next(m.batch_for(self.review.store, request['id']))['status'], 'failed')
        with patch.object(m, 'validate_batch', side_effect=RuntimeError('store unreadable')):
            self.review.job = {'status': 'running', 'log': ''}
            self.review.validate_merge_batch(request['id'])
        self.assertIn('could not run (store unreadable); merging with full validation', self.review.job['log'])

    def test_execution_refuses_a_branch_or_target_that_moved_during_batch_validation(self):
        def advance_target():
            self.git('update-ref', 'refs/heads/main', self.approved_commit(self.git('rev-parse', 'main'), 'other.txt', 'landed meanwhile\n'))
        _, calls = self.batched_execution(['true', '{commit}'], during_batch=advance_target)
        self.assertEqual(self.review.job['status'], 'failed', self.review.job)
        self.assertIn('changed during batch validation', self.review.job['log'])
        self.assertNotIn(['wt', 'merge', 'main'], [args for args, _ in calls])

    def test_execution_refuses_files_changed_during_batch_validation(self):
        _, calls = self.batched_execution(['true', '{commit}'], during_batch=lambda: self.write('Interactor.swift', 'let value = 8\n'))
        self.assertEqual(self.review.job['status'], 'failed', self.review.job)
        self.assertNotIn(['wt', 'merge', 'main'], [args for args, _ in calls])

    def test_execution_without_waiting_approvals_merges_without_a_batch(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.merge_request_id = request['id']
        self.review.config = self.batch_config(['false', '{commit}'])
        self.review.config['merge']['command'] = ['wt', 'merge', '{target}']
        calls = []
        def command(args, **kwargs):
            calls.append((args, kwargs.get('env')))
            if args[0] == 'git':
                self.git(*args[1:])
        with patch.object(self.review, 'command', side_effect=command):
            self.review.start_merge(self.review.revision, 'fix(test): alone', 'Nothing waits behind it.')
            for _ in range(200):
                if self.review.job['status'] != 'running':
                    break
                time.sleep(.05)
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        self.assertEqual(calls[-1], (['wt', 'merge', 'main'], None))
        self.assertEqual(list(m.batch_for(self.review.store, request['id'])), [])

    def executed_batch(self, during_validation=None, during_merge=None):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        (follower,) = self.queued_batch(('b.txt', 'b\n'))
        m.write_json(Path(follower['path']), {**follower, 'requestedAt': '9999-01-01T00:00:00+00:00'})
        self.review.config = self.batch_config(['true', '{commit}'])
        self.review.config['merge']['command'] = ['wt', 'merge', '{target}']
        calls = []
        def command(args, **kwargs):
            calls.append(args)
            if args[0] == 'git':
                self.git(*args[1:])
            elif during_merge:
                during_merge(request)
        real_popen = subprocess.Popen
        def popen(*args, **options):
            if during_validation and Path(getattr(options.get('stdout'), 'name', '')).parent.name == 'batches':
                during_validation(request)
            return real_popen(*args, **options)
        failure = None
        with patch.object(self.review, 'command', side_effect=command), patch.object(m.subprocess, 'Popen', side_effect=popen), \
                patch.object(m, 'load_config', return_value=self.review.config):
            try:
                self.review.execute_queued_merge(request['id'], 'fix(test): batched', 'Validated with the queue.')
            except ValueError as error:
                failure = error
        return request, calls, failure

    def test_leader_can_withdraw_while_its_batch_validates_and_the_merge_stops(self):
        withdrawable = []
        def withdraw(request):
            saved = self.review.state()['mergeRequest']
            withdrawable.append((saved['status'], saved.get('withdrawable')))
            self.review.cancel_merge_request(request['id'])
            with self.assertRaisesRegex(ValueError, 'still stopping'):
                self.review.request_merge(self.review.approval_revision(), '', '')
        request, calls, failure = self.executed_batch(during_validation=withdraw)
        self.assertEqual(withdrawable, [('working', True)], 'The review offers withdrawal while the batch validates')
        self.assertNotIn(['wt', 'merge', 'main'], calls, 'A withdrawn approval never runs the merge command')
        self.assertRegex(str(failure), 'withdrawn')
        self.assertEqual((self.review.merge_request()['status'], self.review.merge_request()['mergePid']), ('cancelled', None))
        self.assertEqual(self.git('rev-parse', 'main'), request['snapshotBase'])
        self.assertNotIn(request['id'], [r['id'] for r in m.merge_queue(self.review.store)['pending']])
        self.assertNotEqual(self.review.request_merge(self.review.approval_revision(), '', '')['id'], request['id'],
                            'Approving again works once the withdrawn attempt ended')

    def test_withdrawn_conversation_approval_is_followed_until_its_execution_exits(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        execution = subprocess.Popen(['sleep', '30'])
        self.addCleanup(execution.kill)
        held = []
        def tick(_):
            current = self.review.merge_request()
            if current['status'] != 'cancelled':
                m.write_json(Path(request['path']), {**current, 'status': 'cancelled', 'pickedUpAt': 'now', 'mergePid': execution.pid})
                return
            held.append(m.process_alive(execution.pid))
            if len(held) == 2:
                execution.kill()
                execution.wait()
        with patch('agent.subprocess.run', return_value=subprocess.CompletedProcess([], 0)), patch('agent.time.sleep', side_effect=tick):
            deliver(request['path'])
        self.assertEqual(held, [True, True], 'The batch of a withdrawn approval still runs in its execution')
        self.assertFalse(m.process_alive(execution.pid))
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_withdrawal_is_refused_once_the_batch_finished_and_the_merge_command_runs(self):
        refusals = []
        def withdraw(request):
            self.assertFalse(self.review.state()['mergeRequest'].get('withdrawable'))
            with self.assertRaisesRegex(ValueError, 'can be withdrawn') as refusal:
                self.review.cancel_merge_request(request['id'])
            refusals.append(refusal.exception)
        request, calls, failure = self.executed_batch(during_merge=withdraw)
        self.assertIsNone(failure)
        self.assertEqual(len(refusals), 1)
        self.assertEqual(self.review.merge_request()['status'], 'merged')

    def test_a_batch_whose_execution_exits_mid_validation_fails_and_frees_the_leader(self):
        first, second = self.queued_batch(('a.txt', 'a\n'), ('b.txt', 'b\n'))
        config = self.batch_config(['sh', '-c', "trap 'sleep 1; exit 143' TERM; kill -9 $PPID; sleep 30 & wait", '{commit}'])
        worker = ('import importlib.util, json, sys\nfrom pathlib import Path\n'
                  'spec = importlib.util.spec_from_file_location("review_server", sys.argv[1])\n'
                  'server = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(server)\n'
                  'server.validate_batch(Path(sys.argv[2]), Path(sys.argv[3]), json.loads(sys.argv[4]), sys.argv[5])\n')
        exited = subprocess.run([sys.executable, '-c', worker, str(TOOL / 'server.py'), str(self.review.store), str(self.root),
                                 json.dumps(config), first['id']], capture_output=True, text=True, timeout=60)
        self.assertEqual(exited.returncode, -9, exited.stderr)
        (orphaned,) = m.batch_for(self.review.store, first['id'])
        self.assertEqual(orphaned['status'], 'validating', 'The validator outlives its attempt, so the batch still holds its worktree')
        self.assertIsNone(m.validate_batch(self.review.store, self.root, self.batch_config(['true', '{commit}']), first['id']))
        for _ in range(100):
            if not m.process_alive(orphaned['validatorPid']):
                break
            time.sleep(.05)
        self.assertFalse(m.process_alive(orphaned['validatorPid']), 'Reading the batch stops the validator its attempt left behind')
        (stale,) = m.batch_for(self.review.store, first['id'])
        self.assertEqual(stale['status'], 'failed', 'An attempt that exited never leaves its batch validating')
        self.assertNotEqual(next(e for e in m.merge_queue(self.review.store)['pending'] if e['id'] == first['id'])['phase'], 'batching')
        self.assertFalse(m.validating_batch(self.review.store, first['id']))
        retried = m.validate_batch(self.review.store, self.root, self.batch_config(['true', '{commit}']), first['id'])
        self.assertIsNotNone(retried, 'The interrupted batch does not block a new one')
        self.assertEqual((retried['status'], [member['id'] for member in retried['members']]), ('passed', [first['id'], second['id']]),
                         'The resumed approval forms a new batch with the same followers')
        self.assertEqual(m.validated_batch_env(self.review.store, config, second['id'], retried['members'][1]['tree'])[0], retried['id'])

    def test_a_batch_that_raises_mid_validation_is_marked_failed(self):
        first, _ = self.queued_batch(('a.txt', 'a\n'), ('b.txt', 'b\n'))
        validators = []
        real_popen = subprocess.Popen
        def popen(*args, **options):
            process = real_popen(*args, **options)
            if Path(getattr(options.get('stdout'), 'name', '')).parent.name == 'batches':
                validators.append(process)
                process.wait = Mock(side_effect=KeyboardInterrupt)
            return process
        with patch.object(m.subprocess, 'Popen', side_effect=popen), self.assertRaises(KeyboardInterrupt):
            m.validate_batch(self.review.store, self.root, self.batch_config(['sh', '-c', 'sleep 30', '{commit}']), first['id'])
        (batch,) = m.batch_for(self.review.store, first['id'])
        self.assertEqual((batch['status'], batch['interrupted']), ('failed', True))
        self.assertFalse(m.validating_batch(self.review.store, first['id']))
        self.assertEqual(real_popen.wait(validators[0], timeout=10), -15, 'The validator stops with its attempt')

    def test_recovery_keeps_a_result_recorded_just_before_the_attempt_exited(self):
        first, _ = self.queued_batch(('a.txt', 'a\n'), ('b.txt', 'b\n'))
        exited = subprocess.Popen(['true'])
        exited.wait()
        path = self.review.store / 'batches' / 'feedfeedfeedfeed.json'
        passed = {'id': 'feed' * 4, 'status': 'passed', 'pid': exited.pid, 'members': [{'id': first['id'], 'tree': 'tree'}]}
        m.write_json(path, passed)
        self.assertEqual(m.settle_batch(path, {**passed, 'status': 'validating'})['status'], 'passed')
        self.assertEqual(m.read_json(path, None), passed)

    def test_claude_turn_that_ends_during_execution_keeps_the_queue_until_it_finishes(self):
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'}), patch.object(m.shutil, 'which', return_value='/fake/claude'):
            self.review.record_agent()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        # A detached execution is not the delivery process's child, so it never lingers as a zombie.
        detached = subprocess.run([sys.executable, '-c', 'import subprocess, sys; print(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)'],
                                  capture_output=True, text=True, check=True)
        execution_pid = int(detached.stdout)
        def resumed(command, **kwargs):
            m.write_json(Path(request['path']), {**self.review.merge_request(), 'mergePid': execution_pid})
            kwargs['stdout'].write(json.dumps({'type': 'result', 'result': 'Executing; polling stopped.'}) + '\n')
            return subprocess.CompletedProcess(command, 0)
        started = time.monotonic()
        with patch('agent.connector_gate.run_to_end', side_effect=as_gated_run(resumed)):
            deliver(request['path'])
        self.assertGreaterEqual(time.monotonic() - started, .8, 'The queue stays reserved while the execution runs')
        self.assertEqual(self.review.merge_request()['status'], 'blocked')

    def comment(self, text, resolved=False):
        file = self.review.files[0]
        comment = {'id': secrets.token_hex(8), 'file': file['id'], 'path': file['path'], 'side': 'new', 'line': 1, 'endLine': 1,
                   'text': text, 'resolved': resolved, 'fingerprint': file['fingerprint'], 'scope': 'full'}
        self.review.session['comments'].append(comment)
        self.review.save_session()
        return comment

    def send_review(self, note=''):
        with patch.object(m.Review, 'launch_review_worker', return_value=os.getpid()) as launch:
            handoff = self.review.send_review(note)
        launch.assert_called_once_with(Path(handoff['path']), handoff['id'])
        return handoff

    def test_send_review_hands_new_comments_to_the_originating_conversation(self):
        with self.assertRaisesRegex(ValueError, 'No new unresolved comments'):
            self.send_review()
        first = self.comment('Rename value to total.\nIt reads better.')
        self.comment('Already handled', resolved=True)
        self.assertEqual(self.review.state()['handoff']['unsent'], 1)
        handoff = self.send_review('Focus on naming.')
        self.assertEqual((handoff['status'], handoff['comments'], handoff['agent']['sessionId']), ('running', [first['id']], 'original-codex-chat'))
        self.assertIn(f"- [{first['id']}] Interactor.swift (new side, line 1)\n  Rename value to total.\n  It reads better.", handoff['prompt'])
        self.assertIn('Reviewer note:\nFocus on naming.', handoff['prompt'])
        self.assertIn(' --base main --begin-iteration', handoff['prompt'], 'The agent records into this review, whatever its target')
        self.assertNotIn('Already handled', handoff['prompt'])
        state = self.review.state()['handoff']
        self.assertEqual((state['unsent'], state['last']['id']), (0, handoff['id']))
        self.assertNotIn('prompt', state['last'])
        self.assertEqual(state['blocker'], 'The agent is still handling the previous review.')
        self.assertTrue(all(c.get('handoff') == handoff['id'] for c in m.read_json(self.review.store / f'{self.review.session_id}.json', {})['comments'] if not c['resolved']))
        with self.assertRaisesRegex(ValueError, 'still handling'):
            self.send_review('Again')
        m.write_json(Path(handoff['path']), {**handoff, 'workerPid': 2 ** 22 + 12345})
        self.assertEqual(self.review.review_handoff()['status'], 'failed', 'A dead worker cannot stay running')

    def test_reviewer_replies_continue_a_thread_with_the_agent(self):
        asked = self.comment('Should this live on Settings?')
        handoff = self.send_review()
        m.write_json(Path(handoff['path']), {**handoff, 'status': 'finished'})
        self.review.reply_comment(asked['id'], 'Yes, it reads the Settings response.', resolve=True)
        finding = {**self.comment('Unused import'), 'author': {'kind': 'agent-review', 'provider': 'claude', 'review': 'r'}}
        self.review.session['comments'][-1] = finding
        self.review.save_session()
        self.review.reply_comment(finding['id'], 'Kept: the extension needs it.')
        self.assertEqual(self.review.state()['handoff']['unsent'], 0, 'Answered threads wait for the reviewer')
        with self.assertRaisesRegex(ValueError, 'Unknown comment'):
            self.review.reply_as_person('missing', 'Text')
        with self.assertRaisesRegex(ValueError, 'at most 10000'):
            self.review.reply_as_person(asked['id'], ' ')
        self.review.reply_as_person(asked['id'], 'Then draft the contract work item.')
        self.review.reply_as_person(finding['id'], 'Which extension?')
        saved = {c['id']: c for c in m.read_json(self.review.store / f'{self.review.session_id}.json', {})['comments']}
        self.assertEqual((saved[asked['id']]['resolved'], saved[asked['id']]['replies'][-1]['author'], saved[asked['id']]['replies'][-1].get('sentAt')), (False, 'person', None))
        self.review.session = {**self.review.session, 'comments': list(saved.values())}
        self.assertEqual(self.review.state()['handoff']['unsent'], 2)
        prompt = self.send_review()['prompt']
        self.assertIn(f"- [{asked['id']}] Interactor.swift (new side, line 1)\n  Should this live on Settings?\n  You replied:\n    Yes, it reads the Settings response.\n"
                      "  Reviewer replied:\n    Then draft the contract work item.", prompt)
        self.assertIn(f"- [{finding['id']}] Interactor.swift (new side, line 1)\n  Agent review finding:\n    Unused import\n  You replied:\n"
                      "    Kept: the extension needs it.\n  Reviewer replied:\n    Which extension?", prompt)
        self.assertIn(' --base main --reply-comment <id>', prompt)
        self.assertEqual(self.review.state()['handoff']['unsent'], 0)
        handoff = m.read_json(self.review.store / f'{self.review.session_id}-review-handoff.json', {})
        m.write_json(Path(handoff['path']), {**handoff, 'status': 'finished'})
        self.review.reply_as_person(asked['id'], 'And link it here.')
        self.review.reply_comment(asked['id'], 'Drafted the work item.', resolve=True)
        self.review.session = m.read_json(self.review.store / f'{self.review.session_id}.json', {})
        self.assertEqual(self.review.state()['handoff']['unsent'], 1, 'An older answer cannot hide a newer reply')
        self.assertIn('And link it here.', self.send_review()['prompt'])
        saved = {c['id']: c for c in m.read_json(self.review.store / f'{self.review.session_id}.json', {})['comments']}
        self.assertFalse(saved[asked['id']]['resolved'], 'Sending a reply reopens the thread')

    def test_send_review_waits_for_the_agent_turn_and_a_known_conversation(self):
        self.comment('Please add a test.')
        self.review.begin_iteration('turn-1', 'Change the value')
        with self.assertRaisesRegex(ValueError, 'still working on its current request'):
            self.send_review()
        self.review.finish_iteration('turn-1', 'Changed', 'feat(test): change value', 'Change the value.')
        self.review.session['agent'] = None
        self.review.session['threadId'] = None
        self.review.save_session('agent', 'threadId')
        with self.assertRaisesRegex(ValueError, 'No originating agent conversation'):
            self.send_review()

    def request_discard(self, branch):
        with patch.object(m.Review, 'launch_review_worker', return_value=os.getpid()) as launch:
            handoff = self.review.request_discard(branch)
        launch.assert_called_once_with(Path(handoff['path']), handoff['id'])
        return handoff

    def discardable_review(self):
        """Only a linked worktree can be discarded, never the main checkout the fixture reviews."""
        worktree = self.root / 'discard-worktree'
        self.git('worktree', 'add', '-q', '-b', 'discard-branch', str(worktree), 'main')
        (worktree / 'Interactor.swift').write_text('let value = 9\n')
        self.review = m.Review(worktree, 'main', auto_rank=False)
        self.review.record_agent()
        return worktree

    def test_discard_asks_the_agent_to_remove_the_branch_only_once_its_name_is_typed(self):
        self.assertEqual(self.review.discard_blocker(), "This is the repository's main checkout. Only a linked worktree can be discarded.")
        self.discardable_review()
        branch = self.review.branch
        self.assertIsNone(self.review.discard_blocker())
        for typed in (None, '', 'main', branch + 'x'):
            with self.assertRaisesRegex(ValueError, f'Type the branch name, {branch}, to confirm'):
                self.request_discard(typed)
        self.assertIsNone(self.review.review_handoff(), 'A refused confirmation sends nothing')
        self.review.config = {**self.review.config, 'discard': {'instructions': 'Run wt remove -D from the main checkout.'}}
        handoff = self.request_discard(f' {branch} ')
        self.assertEqual((handoff['kind'], handoff['status'], handoff['comments'], handoff['agent']['sessionId']),
                         ('discard', 'running', [], 'original-codex-chat'))
        for phrase in ('decided to discard it', f'remove the worktree at {self.review.repo}', f'delete the branch {branch}',
                       'Do not merge', 'Leave main, every other branch and every other worktree untouched',
                       'Repository instructions:\nRun wt remove -D from the main checkout.'):
            self.assertIn(phrase, handoff['prompt'])
        state = self.review.state()
        self.assertEqual((state['handoff']['last']['kind'], state['discardBlocker']), ('discard', 'The agent is still handling the previous review.'))
        self.assertEqual(state['handoff']['blocker'], 'The agent is still handling the previous review.', 'Send to agent waits for the discard too')
        m.register_review(self.review)
        [active] = m.active_reviews(self.review.store)
        self.assertEqual((active['state'], active['handoff']['kind']), ('answering', 'discard'))
        with patch('agent.subprocess.run', side_effect=lambda command, **kwargs: subprocess.CompletedProcess(command, 0)):
            deliver_review(handoff['path'])
        self.assertIn('Discard request queued in the original Codex conversation', self.review.review_handoff()['summary'])
        self.assertEqual(self.review.state()['mergeBlocker'],
                         'You asked the agent to discard this branch. Send it a note with Send to agent to change your mind.')
        self.assertIsNone(self.review.handoff_blocker(), 'Send to agent stays open to take the request back')
        with patch.object(m.Review, 'launch_review_worker', return_value=os.getpid()):
            self.review.send_review('Never mind, keep the branch.')
        self.assertNotIn('discard', self.review.state()['mergeBlocker'], 'A later note replaces the discard request')

    def test_discard_blocker_names_every_reason_discard_is_unavailable(self):
        worktree = self.discardable_review()
        blocker = lambda merge_id=None: self.review.discard_blocker(merge_id)
        self.assertIsNone(blocker())
        self.assertEqual(blocker('a' * 24), 'This page shows a queued merge request. Discard from its live review.')
        self.review.begin_iteration('turn-1', 'Change the value')
        self.assertEqual(blocker(), 'The agent is still working on its current request. Send the review after it finishes its turn.')
        with self.assertRaisesRegex(ValueError, 'still working'):
            self.request_discard(self.review.branch)
        self.review.finish_iteration('turn-1', 'Changed', 'feat(test): change value', 'Change the value.')
        request_path = self.review.store / f'{self.review.session_id}-merge-request.json'
        m.write_json(request_path, {'id': 'a' * 24, 'status': 'pending', 'requestedAt': '2026-12-01T10:00:00Z'})
        self.assertEqual(blocker(), 'A merge is requested. Withdraw it from the merge queue before discarding the branch.')
        m.write_json(request_path, {'id': 'a' * 24, 'status': 'cancelled', 'mergePid': os.getpid(), 'requestedAt': '2026-12-01T10:00:00Z'})
        self.assertEqual(blocker(), "The withdrawn approval's merge attempt is still stopping. Discard once it ends.")
        m.write_json(request_path, {'id': 'a' * 24, 'status': 'merged', 'requestedAt': '2026-12-01T10:00:00Z'})
        self.assertEqual(blocker(), 'This branch is merging or already merged.')
        request_path.unlink()
        for status in ('running', 'merged'):
            self.review.job = {'status': status, 'log': ''}
            self.assertEqual(blocker(), 'This branch is merging or already merged.')
        self.review.job = {'status': 'idle', 'log': ''}
        for target in ('HEAD', 'refs/heads/discard-branch'):
            self.review.target = target
            self.assertRegex(blocker(), '^This review compares discard-branch with its own target')
        self.review.target = 'main'
        stale = self.review.session_id
        self.git('worktree', 'remove', '--force', str(worktree))
        self.git('worktree', 'add', '-q', str(worktree), 'discard-branch')
        os.utime(self.root / '.git' / 'worktrees' / worktree.name / 'commondir', (time.time() + 60, time.time() + 60))
        replacement = m.Review(worktree, 'main', auto_rank=False)
        self.assertNotEqual(replacement.session_id, stale)
        self.assertEqual(blocker(), 'This review belongs to an earlier worktree at this path. Discard from the review of the current one.')
        subprocess.run(['git', 'checkout', '-q', '--detach'], cwd=worktree, check=True)
        self.assertEqual(blocker(), 'Only the live worktree review can be sent to its agent.')

    def test_merge_blocker_names_every_reason_approve_is_unavailable(self):
        blocker = lambda: self.review.state()['mergeBlocker']
        self.assertIsNone(blocker())
        self.assertTrue(self.review.state()['canMerge'], 'Pages loaded before an upgrade still read canMerge')
        self.review.begin_iteration('turn-1', 'Change the value')
        self.assertEqual(blocker(), 'The agent is still working on its current request. Approve after it finishes its turn.')
        self.assertFalse(self.review.state()['canMerge'])
        with self.assertRaisesRegex(ValueError, 'Approve after it finishes its turn'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.finish_iteration('turn-1', 'Changed', 'feat(test): change value', 'Change the value.')
        self.assertIsNone(blocker())
        self.comment('Rename value.')
        handoff = self.send_review()
        self.assertEqual(blocker(), 'The agent is still handling the previous review.')
        m.write_json(Path(handoff['path']), {**handoff, 'status': 'delivered'})
        self.assertIsNone(blocker())
        m.write_json(self.review.store / f'{self.review.session_id}-merge-request.json', {'id': 'a' * 24, 'status': 'pending', 'requestedAt': '2026-12-01T10:00:00Z'})
        self.assertEqual(blocker(), 'A merge is already requested.')
        (self.review.store / f'{self.review.session_id}-merge-request.json').unlink()
        for status, reason in (('running', 'A merge is running.'), ('merged', 'Already merged into main.')):
            self.review.job = {'status': status, 'log': ''}
            self.assertEqual(blocker(), reason)
        self.review.job = {'status': 'idle', 'log': ''}
        self.review.session['agent'] = None
        self.review.session['threadId'] = None
        self.review.save_session('agent', 'threadId')
        self.assertRegex(blocker(), '^No originating agent conversation detected')
        self.review.record_agent()
        self.assertIsNone(blocker())
        self.git('checkout', '--detach')
        self.review.refresh()
        self.assertEqual(blocker(), 'No branch is checked out.')
        self.git('checkout', 'main')
        self.review.refresh()
        self.assertEqual(blocker(), 'The checked-out branch is the merge target, main.')
        self.git('checkout', 'feature')
        self.git('checkout', '--', 'Interactor.swift')
        self.review.refresh()
        self.assertEqual(blocker(), 'No changes against main to merge.')

    def test_review_delivery_queues_into_codex_and_resumes_claude(self):
        self.comment('Rename value.')
        handoff = self.send_review()
        def codex(command, **kwargs):
            self.assertEqual(command, ['/fake/codex', 'queue', '--thread', 'original-codex-chat', '--message', handoff['prompt']])
            self.assertEqual((kwargs['cwd'], kwargs['input']), (str(self.review.repo), None))
            self.assertNotIn('CODEX_THREAD_ID', kwargs['env'])
            self.assertNotIn('LOCAL_REVIEW_HANDOFF', kwargs['env'], 'The original conversation keeps recording interactions')
            return subprocess.CompletedProcess(command, 0)
        with patch('agent.subprocess.run', side_effect=codex):
            deliver_review(handoff['path'])
        result = self.review.review_handoff()
        self.assertEqual(result['status'], 'delivered')
        self.assertIn('Review queued in the original Codex conversation', result['summary'])
        self.assertIsNone(self.review.handoff_blocker())
        self.comment('Another one.')
        self.review.session['agent'] = {'provider': 'claude', 'sessionId': 'claude-session-1', 'cli': '/fake/claude'}
        self.review.save_session('agent')
        handoff = self.send_review()
        def claude(command, **kwargs):
            self.assertEqual(command[:3], ['/fake/claude', '--resume', 'claude-session-1'])
            kwargs['stdout'].write(json.dumps({'type': 'result', 'result': 'Added it.'}) + '\n')
            return subprocess.CompletedProcess(command, 1)
        with patch('agent.connector_gate.run_to_end', side_effect=as_gated_run(claude)):
            deliver_review(handoff['path'])
        self.assertEqual((self.review.review_handoff()['status'], self.review.review_handoff()['summary']), ('failed', 'Added it.'))

    def test_review_delivery_process_runs_the_agent_cli(self):
        self.comment('Rename value.')
        handoff = self.send_review()
        cli = self.root / '.git' / 'fake-codex'
        cli.write_text('#!/usr/bin/env python3\nimport sys\n'
                       'if sys.argv[1:] == ["queue", "--help"]:\n print("Usage: codex queue --thread THREAD --message TEXT"); sys.exit(0)\n'
                       'assert sys.argv[1:4] == ["queue", "--thread", "original-codex-chat"]\n'
                       'assert sys.argv[4] == "--message"\nassert "Rename value." in sys.argv[5]\n')
        cli.chmod(0o755)
        m.write_json(Path(handoff['path']), {**handoff, 'agent': {**handoff['agent'], 'cli': str(cli)}})
        result = subprocess.run([m.sys.executable, str(m.ASSETS / 'agent.py'), '--review', handoff['path']],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.review.review_handoff()['status'], 'delivered')

    def test_failed_review_delivery_restores_comments_for_retry(self):
        comment = self.comment('Keep this feedback until Codex accepts it.')
        handoff = self.send_review()
        def failure(command, **kwargs):
            kwargs['stdout'].write('Could not queue the message.\n')
            return subprocess.CompletedProcess(command, 1)
        with patch('agent.subprocess.run', side_effect=failure):
            deliver_review(handoff['path'])
        state = self.review.handoff_state()
        self.assertEqual((state['last']['status'], state['unsent']), ('failed', 1))
        self.assertIn('Could not queue', state['last']['summary'])
        saved = m.read_json(self.review.store / f'{self.review.session_id}.json', {})['comments'][0]
        self.assertNotIn('sentAt', saved)
        retry = self.send_review()
        self.assertEqual(retry['comments'], [comment['id']])
        with patch('agent.subprocess.run', return_value=subprocess.CompletedProcess([], 0)):
            deliver_review(retry['path'])
        self.assertEqual((self.review.handoff_state()['last']['status'], self.review.handoff_state()['unsent']), ('delivered', 0))

    def test_merge_delivery_queues_original_codex_chat_and_follows_it_without_holding_the_queue(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertEqual(request['deliveryMode'], 'conversation')
        observed = []
        def queued(command, **kwargs):
            self.assertEqual(command, ['/fake/codex', 'queue', '--thread', 'original-codex-chat', '--message', request['prompt']])
            self.assertIsNone(kwargs['input'])
            self.assertNotIn('CODEX_THREAD_ID', kwargs['env'])
            self.assertNotIn('LOCAL_REVIEW_HANDOFF', kwargs['env'])
            self.assertTrue(self.review.merge_request()['preparingAt'])
            return subprocess.CompletedProcess(command, 0)
        def finish(_):
            saved = self.review.merge_request()
            observed.append(saved['delivery'])
            self.assertEqual(saved['status'], 'pending', 'Successful queueing is not merge completion')
            self.assertFalse((self.review.store / 'queue-owner.json').exists(), 'Preparing reserves nothing')
            m.write_json(Path(request['path']), {**saved, 'status': 'merged'})
        with patch('agent.subprocess.run', side_effect=queued), patch('agent.time.sleep', side_effect=finish):
            deliver(request['path'])
        self.assertEqual(observed, ['delivered'])
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_merge_delivery_resumes_original_claude_chat_and_releases_on_blocker(self):
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'}), patch.object(m.shutil, 'which', return_value='/fake/claude'):
            self.review.record_agent()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        def resumed(command, **kwargs):
            self.assertEqual(command[:3], ['/fake/claude', '--resume', 'claude-chat'])
            self.assertNotIn('--session-id', command)
            self.assertNotIn('LOCAL_REVIEW_HANDOFF', kwargs['env'])
            self.assertEqual(kwargs['input'], request['prompt'])
            kwargs['stdout'].write(json.dumps({'type': 'result', 'result': 'A decision is required.'}) + '\n')
            return subprocess.CompletedProcess(command, 0)
        with patch('agent.connector_gate.run_to_end', side_effect=as_gated_run(resumed)):
            deliver(request['path'])
        self.assertEqual(self.review.merge_request()['status'], 'blocked')
        self.assertEqual(self.review.merge_request()['summary'], 'A decision is required.')
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_original_conversation_can_execute_only_its_reserved_request(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        conversation = request['agent']
        with m.queue_slot(self.review.store, request['id'], conversation=conversation):
            with m.queue_slot(self.review.store, request['id']):
                self.assertTrue((self.review.store / 'queue-owner.json').exists())
            with patch.dict(os.environ, {'CODEX_THREAD_ID': 'another-chat'}):
                with self.assertRaisesRegex(ValueError, 'ahead of this request'):
                    with m.queue_slot(self.review.store, request['id']):
                        self.fail('Another conversation must not inherit the reservation')
            self.review.cancel_merge_request(request['id'])
            with patch.object(self.review, 'start_merge') as merge:
                with self.assertRaisesRegex(ValueError, 'pending approval'):
                    self.review.execute_merge_request(request['id'], 'fix(test): change', 'Description')
                merge.assert_not_called()

    def test_an_execution_that_already_waits_uses_the_turn_its_older_delivery_process_takes(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.update(request, mergePid=os.getpid(), readyAt='2026-01-01T00:01:00+00:00')
        entered = threading.Event()
        def execute():
            with m.queue_slot(self.review.store, request['id'], wait=True):
                entered.set()
        with (self.review.store / 'queue.lock').open('a') as lock:
            m.fcntl.flock(lock, m.fcntl.LOCK_EX)
            waiting = threading.Thread(target=execute, daemon=True)
            waiting.start()
            self.assertFalse(entered.wait(.3))
            # Builds up to 0.33 hold the turn in the delivery process until the approval finishes, so waiting for the lock never ends.
            m.write_json(self.review.store / 'queue-owner.json', {'id': request['id'], 'pid': os.getpid(), 'conversation': request['agent']})
            self.assertTrue(entered.wait(5))
            waiting.join(timeout=5)
            self.assertTrue((self.review.store / 'queue-owner.json').exists(), 'The turn still belongs to the delivery process')

    def test_merge_request_waits_for_current_interaction_and_review_handoff(self):
        self.review.begin_iteration('active', 'Still working')
        with self.assertRaisesRegex(ValueError, 'still working'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.finish_iteration('active', 'Done', 'fix(test): finish work', 'Validation complete.')
        self.send_review('Please inspect this.')
        with self.assertRaisesRegex(ValueError, 'previous review'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertIsNone(self.review.merge_request())
        self.notify.assert_not_called()

    def test_cancelled_approval_never_starts_worker_and_failure_is_visible(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.cancel_merge_request(request['id'])
        with patch('agent.subprocess.run') as worker:
            deliver(request['path'])
            worker.assert_not_called()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        with patch.dict(os.environ, {'CODEX_CLI_PATH': '/missing/codex'}), patch('agent.subprocess.run', side_effect=FileNotFoundError('Missing CLI')):
            deliver(request['path'])
        self.assertEqual(self.review.merge_request()['status'], 'blocked')
        self.assertIn('Missing CLI', self.review.merge_request()['summary'])

    def test_detached_delivery_process_reports_worker_attention(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        request.pop('deliveryMode')
        m.write_json(Path(request['path']), request)
        cli = self.root / '.git' / 'fake-codex'
        cli.write_text('#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nassert sys.argv[1] == "exec"\nassert "Handle release readiness" in sys.stdin.read()\nPath(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text("A review comment needs your answer.")\n')
        cli.chmod(0o755)
        request['agent']['cli'] = str(cli)
        m.write_json(Path(request['path']), request)
        result = subprocess.run([m.sys.executable, str(m.ASSETS / 'agent.py'), request['path']],
            env={**os.environ, 'CODEX_CLI_PATH': str(cli)}, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.review.merge_request()['status'], 'blocked')
        self.assertEqual(self.review.merge_request()['summary'], 'A review comment needs your answer.')

    def test_merge_progress_is_bounded_live_and_keeps_the_worker_conversation(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertEqual(self.review.merge_progress()['log'], '')
        worker_id = '01a12013-1f5c-7720-8eb1-d7ded740b39e'
        log = self.review.merge_log_path()
        log.write_text(f'session id: {worker_id}\n' + 'earlier output\n' * 8000 + '\x1b[32mBuild started\x1b[0m\n')
        progress = self.review.merge_progress()
        self.assertEqual(progress['workerThreadId'], worker_id)
        self.assertTrue(progress['truncated'])
        self.assertTrue(progress['running'])
        self.assertTrue(progress['log'].endswith('Build started\n'))
        self.assertLessEqual(len(progress['log'].encode()), 65536)
        with log.open('a') as output:
            output.write('Tests passed\n')
        self.assertTrue(self.review.merge_progress()['log'].endswith('Tests passed\n'))
        m.write_json(Path(request['path']), {**request, 'status': 'merged', 'delivery': 'started'})
        (self.review.store / (request['id'] + '-agent-response.txt')).write_text('Merged')
        self.assertFalse(self.review.merge_progress()['running'], 'Legacy merged workers must stop polling after their final response')
        self.assertIn('earlier output', log.read_text(), 'The complete log remains downloadable')
        other = m.Review(self.root, 'main', auto_rank=False)
        other.session_id = 'different-session'
        self.assertEqual(other.state(merge_id=request['id'])['mergeRequest']['status'], 'merged')
        self.assertIn('queued merge request', other.state(merge_id=request['id'])['mergeBlocker'])
        self.assertEqual(other.merge_progress(request['id'])['workerThreadId'], worker_id)
        for invalid in ('../../private', '0' * 24):
            with self.assertRaises(ValueError):
                other.merge_progress(invalid)
        log.unlink()
        log.symlink_to(self.root / 'Interactor.swift')
        with self.assertRaisesRegex(ValueError, 'Invalid merge log'):
            self.review.merge_progress()

    def test_claude_stream_progress_is_readable_before_worker_exit(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        request['agent']['provider'] = 'claude'
        m.write_json(Path(request['path']), request)
        log = self.review.merge_log_path()
        events = [
            {'type': 'system', 'subtype': 'init', 'session_id': '01a12013-1f5c-7720-8eb1-d7ded740b39e'},
            {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Checking validation'}, {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'mise run review:test'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'Tests passed'}]}},
            {'type': 'result', 'result': 'Merged successfully'},
        ]
        log.write_text('Startup warning\n' + '\n'.join(json.dumps(event) for event in events))
        progress = self.review.merge_progress()
        for text in ('Startup warning', '01a12013-1f5c-7720-8eb1-d7ded740b39e', 'Checking validation', 'mise run review:test', 'Tests passed', 'Merged successfully'):
            self.assertIn(text, progress['log'])
        self.assertIsNone(progress['workerThreadId'], 'Claude workers must not get Codex links')
        self.assertEqual(progress['provider'], 'claude')
        self.assertEqual(progress['workerSessionId'], events[0]['session_id'])
        with log.open('a') as output:
            output.write('\n' + json.dumps(events[1]) + '\n' + 'Older output\n' * 8000)
        self.assertEqual(self.review.merge_progress()['workerSessionId'], events[0]['session_id'], 'Session identity survives rolling-tail truncation')
        with patch.object(m.subprocess, 'run') as launch:
            with self.assertRaisesRegex(ValueError, 'still running'):
                self.review.open_claude_conversation()
            launch.assert_not_called()

    def test_state_links_the_conversation_that_wrote_the_change(self):
        def link(agent, platform='darwin'):
            self.review.session['agent'] = agent
            self.review.session['threadId'] = None
            self.review.save_session('agent', 'threadId')
            with patch.object(m.sys, 'platform', platform):
                return self.review.state()['conversation']
        self.assertIsNone(link(None))
        self.assertEqual(link({'provider': 'codex', 'sessionId': '019a/b c'}), {'provider': 'codex', 'url': 'codex://threads/019a%2Fb%20c'})
        self.assertEqual(link({'provider': 'claude', 'sessionId': '2befae3d-cfca-4511'}), {'provider': 'claude', 'available': True})
        self.assertIsNone(link({'provider': 'claude', 'sessionId': '2befae3d-cfca-4511'}, 'linux'), 'Claude Desktop opens only on macOS')
        self.assertIsNone(link({'provider': 'claude', 'sessionId': '../escape'}))
        self.assertIsNone(link({'provider': 'antigravity', 'sessionId': 'conversation'}))
        self.review.session['agent'] = {'provider': 'claude', 'sessionId': 'worktree-session'}
        self.review.session['iterations'] = [{'id': 'first', 'agent': {'provider': 'codex', 'sessionId': 'first-thread'}}]
        self.review.save_session('agent', 'iterations')
        with patch.object(m.sys, 'platform', 'darwin'):
            self.assertEqual(self.review.conversation_link(self.review.scope_author('first'))['url'], 'codex://threads/first-thread', 'An iteration links the conversation that wrote it')
            self.assertEqual(self.review.state()['conversation']['provider'], 'claude', 'The full review links the worktree conversation')

    def test_open_origin_conversation_resumes_the_claude_session_in_desktop(self):
        cli = self.root / 'claude'
        cli.write_text('fake')
        self.review.session['agent'] = {'provider': 'claude', 'sessionId': 'claude-session-1', 'cli': str(cli)}
        self.review.save_session('agent')
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'server-session', 'CODEX_THREAD_ID': 'thread'}), patch.object(m.sys, 'platform', 'darwin'), \
                patch.object(m.subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 0, '  --desktop   Open in the Claude Desktop app\n', ''),
                                                               subprocess.CompletedProcess([], 0, '', '')]) as launch:
            self.assertEqual(self.review.open_origin_conversation(), {'destination': 'Claude Desktop'})
        self.assertEqual(launch.call_args.args[0], [str(cli), '--desktop', '--resume', 'claude-session-1'])
        self.assertEqual([call.kwargs['cwd'] for call in launch.call_args_list], [self.review.repo] * 2,
                         'The shared server may run from a removed worktree, so the capability check also runs in the review checkout')
        self.assertNotIn('CLAUDE_CODE_SESSION_ID', launch.call_args.kwargs['env'])
        self.assertNotIn('CODEX_THREAD_ID', launch.call_args.kwargs['env'])
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '--resume\n', '')) as launch:
            with self.assertRaisesRegex(ValueError, "cannot open Claude Desktop. Run claude --resume claude-session-1"):
                self.review.open_origin_conversation()
            self.assertEqual(launch.call_count, 1)
        self.review.session['agent'] = {'provider': 'codex', 'sessionId': 'thread'}
        self.review.save_session('agent')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run') as launch:
            with self.assertRaisesRegex(ValueError, 'No Claude conversation'):
                self.review.open_origin_conversation('full')
            launch.assert_not_called()
        self.review.session['iterations'] = [{'id': 'first', 'agent': {'provider': 'claude', 'sessionId': 'claude-session-2', 'cli': str(cli)}}]
        self.review.save_session('iterations')
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[subprocess.CompletedProcess([], 0, '  --desktop\n', ''),
                                                                                                   subprocess.CompletedProcess([], 0, '', '')]) as launch:
            self.review.open_origin_conversation('first')
        self.assertEqual(launch.call_args.args[0], [str(cli), '--desktop', '--resume', 'claude-session-2'])

    def test_open_claude_conversation_uses_saved_identity_and_installed_capabilities(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        cli = self.root / 'Claude CLI'
        cli.write_text('fake')
        request.update(status='merged', delivery='finished', agent={'provider': 'claude', 'cli': str(cli)})
        m.write_json(Path(request['path']), request)
        session_id = '01a12013-1f5c-7720-8eb1-d7ded740b39e'
        self.review.merge_log_path().write_text(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': session_id}))
        for help_text, expected in [('--resume [value]\n', 'Claude in Terminal'), ('  --desktop    Open in desktop\n', 'Claude Desktop')]:
            with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[
                    subprocess.CompletedProcess([], 0, help_text, ''), subprocess.CompletedProcess([], 0, '', '')]) as launch:
                self.assertEqual(self.review.open_claude_conversation(request['id'])['destination'], expected)
                if expected == 'Claude Desktop':
                    self.assertEqual(launch.call_args.args[0], [str(cli), '--desktop', '--resume', session_id])
                    self.assertEqual([call.kwargs['cwd'] for call in launch.call_args_list], [self.root.resolve()] * 2)
                    self.assertNotIn('CODEX_THREAD_ID', launch.call_args.kwargs['env'])
                else:
                    command = self.review.store / (request['id'] + '-resume-claude.command')
                    self.assertEqual(launch.call_args.args[0], ['/usr/bin/open', '-a', 'Terminal', str(command)])
                    script = command.read_text()
                    self.assertIn('--resume ' + session_id, script)
                    self.assertIn("'" + str(cli.resolve()) + "'", script)
                    self.assertIn('unset CLAUDECODE', script)
                    self.assertEqual(command.stat().st_mode & 0o777, 0o700)
        with patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, '  --desktop\n', ''), subprocess.CompletedProcess([], 1, '', 'Desktop unavailable')]):
            with self.assertRaisesRegex(ValueError, 'Desktop unavailable'):
                self.review.open_claude_conversation()
        # A removed worktree must resume its real transcript from the surviving checkout.
        history = self.root / 'claude-config/projects/old-worktree'
        history.mkdir(parents=True)
        transcript = history / (session_id + '.jsonl')
        transcript.write_text('saved conversation')
        m.write_json(Path(request['path']), {**request, 'repo': str(self.root / 'removed-worktree')})
        with patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(history.parent.parent)}), patch.object(m.sys, 'platform', 'darwin'), patch.object(m.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess([], 0, '  --desktop\n', ''), subprocess.CompletedProcess([], 0, '', '')]):
            self.assertEqual(self.review.open_claude_conversation()['destination'], 'Claude in Terminal')
            command = self.review.store / (request['id'] + '-resume-claude.command')
            self.assertIn('--resume ' + str(transcript), command.read_text())
            self.assertEqual(self.review.merge_progress()['resumeCommand'], 'claude --resume ' + str(transcript))
        self.review.merge_log_path().write_text(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'bad; command'}))
        with patch.object(m.subprocess, 'run') as launch:
            with self.assertRaisesRegex(ValueError, 'No Claude worker'):
                self.review.open_claude_conversation()
            launch.assert_not_called()


    def test_build_identity_gives_each_agent_thread_its_own_stable_number(self):
        store = self.review.store
        first = m.build_identity(store, {'provider': 'claude', 'sessionId': 'chat-a', 'cli': '/path/claude'})
        second = m.build_identity(store, {'provider': 'codex', 'sessionId': 'chat-a'})
        self.assertEqual((first['number'], second['number']), (1, 2), 'The provider is part of the thread')
        self.assertEqual(first, {'number': 1, 'provider': 'claude', 'sessionId': 'chat-a', 'label': 'claude:chat-a'})
        self.assertEqual(m.build_identity(store, {'provider': 'claude', 'sessionId': 'chat-a'}), first, 'A thread keeps its number')
        self.assertIsNone(m.build_identity(store, None))
        self.assertIsNone(m.build_identity(store, {'provider': 'claude', 'sessionId': None}))

    def test_build_identity_command_names_the_calling_thread_else_the_review_origin(self):
        def identity(env):
            argv = ['server.py', '--repo', str(self.root), '--build-identity']
            with patch.dict(os.environ, env), patch.object(sys, 'argv', argv), patch('sys.stdout', new=io.StringIO()) as output:
                m.main()
            return json.loads(output.getvalue())
        self.assertEqual(identity({'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'})['label'], 'claude:claude-chat')
        self.assertEqual(identity({'LOCAL_REVIEW_HANDOFF': '1'})['label'], 'codex:original-codex-chat', "A merge worker builds as the review's origin")
        self.assertEqual(self.review.origin_agent()['sessionId'], 'original-codex-chat', 'Building never records a new origin')
        self.assertEqual(identity({'LOCAL_REVIEW_HANDOFF': '1', 'LOCAL_REVIEW_REVIEW_TARGET': 'release'}), None,
                         "Run names its review's target, and no review of this branch targets release")
        self.git('checkout', '-q', '-b', 'unreviewed')
        store = self.review.store
        def state():
            return sorted(path.name for path in store.iterdir()), self.git('for-each-ref', 'refs/local-review')
        before = state()
        self.assertIsNone(identity({'LOCAL_REVIEW_HANDOFF': '1'}))
        self.assertEqual(state(), before,
                         'Looking up a build number records nothing for a worktree without a review')

    def test_origin_detection_and_switching_survive_server_environment(self):
        self.assertEqual(m.detect_agent()['provider'], 'codex')
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'}):
            self.assertEqual(m.detect_agent()['provider'], 'claude', 'Claude tool markers override inherited Codex markers')
            self.review.begin_iteration('claude-turn', 'Claude changes')
        self.assertEqual(self.review.origin_agent()['provider'], 'claude')
        self.assertEqual(self.review.session['pendingIteration']['agent']['sessionId'], 'claude-chat')
        stale_server = m.Review(self.root, 'main', auto_rank=False)
        self.review.record_agent()
        self.assertEqual(stale_server.state()['agent']['provider'], 'codex')
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'LOCAL_REVIEW_HANDOFF': '1'}):
            self.assertIsNone(m.detect_agent())
            stale_server.record_agent()
        self.assertEqual(self.review.origin_agent()['sessionId'], 'original-codex-chat')
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(m.detect_agent())
            stale_server.record_agent()
        self.assertEqual(stale_server.origin_agent()['provider'], 'codex', 'A normal terminal does not replace a saved origin')

    def test_nested_sessions_use_the_nearest_agent_process(self):
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'parent-claude'}):
            for provider in ('codex', 'claude'):
                with patch.object(m, 'parent_agent', return_value=provider):
                    self.assertEqual(m.detect_agent()['provider'], provider)
        # Exercise the actual walk through shell and mise wrappers without launching agents.
        with patch.object(m, 'parent_agent', new=parent_agent_impl):
            for provider in ('codex', 'claude'):
                responses = [subprocess.CompletedProcess([], 0, '15 /bin/zsh\n'),
                             subprocess.CompletedProcess([], 0, f'10 /opt/bin/{provider}\n')]
                with patch.object(m.subprocess, 'run', side_effect=responses):
                    self.assertEqual(m.parent_agent(), provider)
            with patch.object(m.subprocess, 'run', side_effect=FileNotFoundError('ps unavailable')):
                self.assertIsNone(m.parent_agent())
            with patch.object(m.shutil, 'which', return_value='/fake/versions/2.1.169'), patch.object(m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '10 /fake/versions/2.1.169\n')):
                self.assertEqual(m.parent_agent(), 'claude', 'Native Claude binaries use version filenames')

    def test_codex_origin_records_actual_ancestor_binary_before_path_fallback(self):
        os.environ.pop('CODEX_CLI_PATH', None)
        bundled = '/Applications/Desktop App.app/Contents/MacOS/codex'
        with patch.object(m, 'parent_agent', new=parent_agent_impl), patch.object(m.shutil, 'which', return_value='/old/bin/codex'), patch.object(
            m.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, f'1 {bundled}\n')
        ):
            self.assertEqual(m.detect_agent()['cli'], bundled)
            with patch.dict(os.environ, {'CODEX_CLI_PATH': '/explicit/codex'}):
                self.assertEqual(m.detect_agent()['cli'], '/explicit/codex')
        with patch.object(m, 'parent_agent', return_value=None), patch.object(m.shutil, 'which', return_value='/path/codex'):
            self.assertEqual(m.detect_agent()['cli'], '/path/codex')

    def test_claude_delivery_uses_saved_origin_and_cleans_nested_markers(self):
        with patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'}), patch.object(m.shutil, 'which', return_value='/fake/claude'):
            self.review.record_agent()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        request.pop('deliveryMode')
        m.write_json(Path(request['path']), request)
        self.assertIsNone(request['threadId'], 'Claude sessions must never create a Codex chat link')
        self.review.record_agent()
        self.assertEqual(self.review.origin_agent()['provider'], 'codex')
        def worker(command, **kwargs):
            self.assertEqual(command[0], '/fake/claude')
            self.assertIn('--print', command)
            self.assertEqual(command[command.index('--session-id') + 1], self.review.merge_request()['workerSessionId'])
            self.assertIn('dontAsk', command)
            self.assertIn('Bash', command)
            self.assertNotIn('--dangerously-skip-permissions', command)
            self.assertEqual(kwargs['cwd'], str(self.review.repo))
            self.assertEqual(kwargs['input'], request['prompt'])
            self.assertNotIn('CLAUDECODE', kwargs['env'])
            self.assertNotIn('CODEX_THREAD_ID', kwargs['env'])
            self.assertEqual(kwargs['env']['LOCAL_REVIEW_HANDOFF'], '1')
            self.assertIn('stream-json', command)
            self.assertIn('--verbose', command)
            kwargs['stdout'].write('A harmless startup warning\n')
            kwargs['stdout'].write(json.dumps({'type': 'result', 'result': 'Claude needs an answer to a comment.'}) + '\n')
            return subprocess.CompletedProcess(command, 0)
        with patch.dict(os.environ, {'CLAUDECODE': '1'}), patch('agent.connector_gate.run_to_end', side_effect=as_gated_run(worker)):
            deliver(request['path'])
        saved = self.review.merge_request()
        self.assertEqual(saved['status'], 'blocked')
        self.assertEqual(saved['summary'], 'Claude needs an answer to a comment.')
        self.assertEqual((Path(saved['path']).parent / (saved['id'] + '-agent-response.txt')).read_text(), saved['summary'])

    def test_unknown_origin_never_guesses_a_runner_and_legacy_codex_survives(self):
        self.review.session.pop('agent')
        self.review.session['threadId'] = None
        self.review.save_session('agent', 'threadId')
        with self.assertRaisesRegex(ValueError, 'No originating agent'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        self.review.session['threadId'] = 'legacy-codex-chat'
        self.review.save_session('threadId')
        self.assertEqual(self.review.origin_agent()['provider'], 'codex')

    def antigravity_origin(self, hub_pid=None):
        """Record an Antigravity origin whose data directory holds a hub file for the running app."""
        data = self.homes / 'antigravity'
        (data / 'daemon').mkdir(parents=True, exist_ok=True)
        m.write_json(data / 'daemon' / 'hub_4242.json', {'pid': hub_pid or os.getpid(), 'httpPort': 4242, 'csrfToken': 'hub-token'})
        os.environ.pop('CODEX_THREAD_ID', None)
        with patch.dict(os.environ, {'ANTIGRAVITY_AGENT': '1', 'ANTIGRAVITY_CONVERSATION_ID': 'agy-chat', 'ANTIGRAVITY_TRAJECTORY_ID': 'step',
                                     'ANTIGRAVITY_AGENTAPI_EXE': '/fake/language_server', 'ANTIGRAVITY_APP_DATA_DIR': str(data)}):
            self.review.record_agent()
        return data

    def antigravity_cli(self, calls, conversation_found=True):
        def agentapi(command, **kwargs):
            calls.append(command)
            self.assertEqual(command[:2], ['/fake/language_server', 'agentapi'])
            self.assertEqual((kwargs['env']['ANTIGRAVITY_LS_ADDRESS'], kwargs['env']['ANTIGRAVITY_CSRF_TOKEN']), ('127.0.0.1:4242', 'hub-token'))
            self.assertNotIn('ANTIGRAVITY_CONVERSATION_ID', kwargs['env'])
            self.assertNotIn('LOCAL_REVIEW_HANDOFF', kwargs['env'], 'The original conversation keeps recording interactions')
            if command[2] == 'get-conversation-metadata':
                found = json.dumps({'response': {'conversationMetadata': {}}})
                missing = json.dumps({'response': {}, 'error': 'trajectory not found: agy-chat'})
                return subprocess.CompletedProcess(command, 0 if conversation_found else 1, found if conversation_found else missing, '')
            self.assertIsNone(kwargs['input'])
            return subprocess.CompletedProcess(command, 0)
        return agentapi

    def test_antigravity_origin_is_detected_from_its_command_environment(self):
        data = self.antigravity_origin()
        self.assertEqual(self.review.origin_agent(), {'provider': 'antigravity', 'sessionId': 'agy-chat', 'cli': '/fake/language_server', 'dataDir': str(data)})
        self.assertIsNone(self.review.session['threadId'], 'Antigravity conversations must never create a Codex chat link')
        with patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'agy-chat', 'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'claude-chat'}):
            self.assertEqual(m.detect_agent()['provider'], 'claude', 'An agent started from an Antigravity command is the nearer origin')
        with patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'agy-chat'}), patch.object(m.shutil, 'which', return_value='/path/agentapi'):
            self.assertEqual(m.detect_agent()['cli'], '/path/agentapi')
        with patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'agy-chat', 'LOCAL_REVIEW_HANDOFF': '1'}):
            self.assertIsNone(m.detect_agent())
        with patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': 'agy-chat'}):
            self.assertNotIn('ANTIGRAVITY_CONVERSATION_ID', m.clean_env(), 'A reviewer or worker must not adopt the conversation')
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            self.assertEqual(self.review.agent_reviewer('antigravity'), ('claude', '/fake/claude'))

    def test_antigravity_thread_title_comes_from_its_conversation_summaries(self):
        import sqlite3
        data = self.antigravity_origin()
        self.assertIsNone(self.review.state()['threadTitle'])
        with sqlite3.connect(data / 'conversation_summaries.db') as connection:
            connection.execute('CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text NOT NULL DEFAULT "")')
            connection.executemany('INSERT INTO conversation_summaries VALUES (?, ?)', [('agy-chat', 'Daily cap screen'), ('other', 'Unrelated')])
        self.assertEqual(self.review.state()['threadTitle'], 'Daily cap screen')

    def test_review_delivery_messages_the_original_antigravity_conversation(self):
        self.antigravity_origin()
        self.comment('Rename value.')
        handoff = self.send_review()
        calls = []
        with patch('agent.subprocess.run', side_effect=self.antigravity_cli(calls)):
            deliver_review(handoff['path'])
        self.assertEqual(calls, [['/fake/language_server', 'agentapi', 'get-conversation-metadata', 'agy-chat'],
                                 ['/fake/language_server', 'agentapi', 'send-message', 'agy-chat', handoff['prompt']]])
        result = self.review.review_handoff()
        self.assertEqual(result['status'], 'delivered')
        self.assertIn('Review queued in the original Antigravity conversation', result['summary'])

    def test_antigravity_delivery_never_sends_to_a_missing_conversation_or_a_closed_app(self):
        self.antigravity_origin()
        self.comment('Rename value.')
        handoff = self.send_review()
        calls = []
        with patch('agent.subprocess.run', side_effect=self.antigravity_cli(calls, conversation_found=False)):
            deliver_review(handoff['path'])
        self.assertEqual([command[2] for command in calls], ['get-conversation-metadata'], 'send-message accepts unknown recipients silently')
        self.assertEqual(self.review.review_handoff()['status'], 'failed')
        self.assertIn('trajectory not found', self.review.review_handoff()['summary'])
        self.assertEqual(self.review.handoff_state()['unsent'], 1)
        closed = subprocess.Popen([sys.executable, '-c', ''])
        closed.wait()
        self.antigravity_origin(hub_pid=closed.pid)
        retry = self.send_review()
        with patch('agent.subprocess.run', side_effect=AssertionError('No hub, no command')):
            deliver_review(retry['path'])
        self.assertIn('Antigravity is not running', self.review.review_handoff()['summary'])

    def test_merge_delivery_messages_the_original_antigravity_conversation_and_follows_it(self):
        self.antigravity_origin()
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertIsNone(request['threadId'])
        calls, observed = [], []
        def finish(_):
            saved = self.review.merge_request()
            observed.append(saved['delivery'])
            self.assertEqual(saved['status'], 'pending', 'A sent message is not merge completion')
            self.assertFalse((self.review.store / 'queue-owner.json').exists(), 'Preparing reserves nothing')
            m.write_json(Path(request['path']), {**saved, 'status': 'merged'})
        with patch('agent.subprocess.run', side_effect=self.antigravity_cli(calls)), patch('agent.time.sleep', side_effect=finish):
            deliver(request['path'])
        self.assertEqual(calls[-1], ['/fake/language_server', 'agentapi', 'send-message', 'agy-chat', request['prompt']])
        self.assertEqual(observed, ['delivered'])
        self.assertEqual(self.review.merge_request()['status'], 'merged')
        self.assertFalse((self.review.store / 'queue-owner.json').exists())

    def test_merge_message_requires_title_and_final_description(self):
        with self.assertRaisesRegex(ValueError, 'description'):
            self.review.start_merge(self.review.revision, 'feat(test): behavior', '')
        for title in ['missing scope', 'fix(test): bad\ninjection', 'fix(test): bad\rinjection']:
            with self.assertRaisesRegex(ValueError, 'Conventional'):
                self.review.validate_message(title, 'Final behavior and tests.')

    def test_merge_refuses_stale_attempts_but_comment_flags_do_not_block(self):
        revision = self.review.revision
        self.write('Interactor.swift', 'stale\n')
        with self.assertRaisesRegex(ValueError, 'moved'):
            self.review.start_merge(revision, 'fix(test): stale', 'Final change and validation.')
        self.review.refresh()
        self.review.session['comments'].append({'resolved': False})
        with patch.object(m.threading, 'Thread') as worker:
            self.review.start_merge(self.review.revision, 'fix(test): unresolved', 'Final change and validation.')
            worker.return_value.start.assert_called_once()
        self.review.job = {'status': 'idle', 'log': ''}
        self.review.session['comments'].clear()
        with self.assertRaisesRegex(ValueError, 'Conventional'):
            self.review.start_merge(self.review.revision, 'bad title', 'Final change and validation.')
        self.git('branch', '-f', 'main', self.git('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'new target'))
        with self.assertRaisesRegex(ValueError, 'moved'):
            self.review.start_merge(self.review.revision, 'fix(test): target', 'Final change and validation.')

    def test_merge_refuses_branch_switch(self):
        self.git('checkout', '-b', 'other')
        with self.assertRaisesRegex(ValueError, 'branch changed'):
            self.review.start_merge(self.review.revision, 'fix(test): wrong branch', 'Final change and validation.')

    def test_merge_commit_and_worktrunk_command_keep_hooks(self):
        calls = []
        def command(args):
            calls.append(args)
            if args[0] == 'git':
                self.git(*args[1:])
        with patch.object(self.review, 'command', side_effect=command):
            self.review.merge(self.review.revision, 'feat(review): reviewed', 'Reviewed change with tests.')
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        self.assertEqual(calls[-1], ['wt', 'merge', 'main', '--no-commit', '--no-rebase'])
        self.assertNotIn('--yes', calls[-1])
        self.assertEqual(self.git('log', '-1', '--format=%s'), 'feat(review): reviewed')

    @unittest.skipUnless(shutil.which('wt'), 'Worktrunk not installed')
    def test_real_worktrunk_merge_in_disposable_worktree(self):
        self.git('restore', '.')
        self.git('checkout', 'main')
        # TOML quoting is kept simple for the disposable hook.
        self.write('.config/wt.toml', "pre-merge = '''test \"$(cat Interactor.swift)\" = \"let value = 43\" && echo review-hook-ok'''\n")
        self.git('add', '.')
        self.git('commit', '-m', 'chore(test): hook')
        self.git('branch', '-f', 'feature', 'main')
        worktree = self.root / 'feature-worktree'
        self.git('worktree', 'add', str(worktree), 'feature')
        original_target = self.git('rev-parse', 'main')
        for value in (2, 3):
            (worktree / 'Interactor.swift').write_text(f'let value = {value}\n')
            subprocess.run(['git', 'add', '.'], cwd=worktree, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-m', f'fix(test): intermediate {value}'], cwd=worktree, check=True, capture_output=True)
        previous_tip = self.git('rev-parse', 'feature')
        (worktree / 'Interactor.swift').write_text('let value = 42\n')
        config = self.root / 'test-wt.toml'
        config.write_text('')
        review = m.Review(worktree, 'main')
        review.record_agent()
        review.session['comments'].append({'id': 'comment', 'text': 'Check the interactor', 'resolved': False})
        review.save_session()
        request = review.request_merge(review.approval_revision(), '', '')
        review.begin_iteration('turn', 'Approve and finish merging')
        # Target moves after approval; the agent commits its working changes and rebases.
        self.write('target.txt', 'new target content\n')
        self.git('add', 'target.txt')
        self.git('commit', '-m', 'fix(test): advance target')
        original_target = self.git('rev-parse', 'main')
        for args in (['add', '.'], ['commit', '-m', 'fix(test): prepare rebase'], ['rebase', 'main']):
            subprocess.run(['git', *args], cwd=worktree, check=True, capture_output=True)
        review.finish_iteration('turn', 'Prepared merge', 'fix(test): reviewed content', 'Final behavior and tests.')
        real_command = review.command
        def command(args):
            if args[0] == 'wt':
                args = ['wt', '--config', str(config), *args[1:], '--yes']
            real_command(args)
        # Approval applies only to the throwaway test hook, never the real repo.
        with patch.object(review, 'command', side_effect=command):
            with self.assertRaisesRegex(ValueError, 'retry the same request'):
                review.execute_merge_request(request['id'], 'fix(test): reviewed content', 'Final behavior and tests.')
            self.assertEqual(review.merge_request()['status'], 'pending')
            self.assertEqual(review.merge_request()['id'], request['id'])
            self.assertEqual(self.git('rev-parse', 'main'), original_target)
            self.assertEqual(self.git('rev-parse', 'refs/wt-backup/feature'), previous_tip)
            # Agent corrects the failing check without requiring resolved comments or fresh approval.
            (worktree / 'Interactor.swift').write_text('let value = 43\n')
            review.finish_iteration('turn', 'Corrected failed validation', 'fix(test): reviewed content', 'Final behavior and tests.')
            review.execute_merge_request(request['id'], 'fix(test): reviewed content', 'Update the interactor after local review.\n\nValidation: disposable Worktrunk hook.')
        self.assertEqual(review.merge_request()['status'], 'merged')
        self.assertFalse(review.session['comments'][0]['resolved'])
        self.assertEqual(len(review.session['iterations']), 1)
        self.assertEqual(review.job['status'], 'merged', review.job['log'])
        self.assertIn('review-hook-ok', review.job['log'])
        self.assertEqual((self.root / 'Interactor.swift').read_text(), 'let value = 43\n')
        self.assertEqual(self.git('rev-list', '--count', original_target + '..main'), '1')
        self.assertIn('Validation: disposable Worktrunk hook.', self.git('log', '-1', '--format=%B'))
        self.assertEqual(self.git('rev-parse', 'refs/wt-backup/feature'), previous_tip)
        for _ in range(1200):  # Worktrunk removes it in the background, which a loaded machine delays.
            if not worktree.exists():
                break
            time.sleep(.05)
        self.assertFalse(worktree.exists(), review.job['log'])
        historical = review.view('turn')
        self.assertEqual(historical[1][historical[0][0]['id']]['new'], b'let value = 43\n')

    def disposable_feature_worktree(self):
        """A feature worktree outside the main checkout, so Git cannot find a repository above it once it is removed."""
        self.git('restore', '.')
        self.git('checkout', 'main')
        self.git('branch', '-f', 'feature', 'main')
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        worktree = Path(parent.name).resolve() / 'feature'
        self.git('worktree', 'add', str(worktree), 'feature')
        (worktree / 'Interactor.swift').write_text('let value = 42\n')
        review = m.Review(worktree, 'main')
        review.record_agent()
        return worktree, review

    def test_merge_is_recorded_after_the_merge_command_removes_the_worktree(self):
        worktree, review = self.disposable_feature_worktree()
        request = review.request_merge(review.approval_revision(), '', '')
        real_command = review.command
        def command(args):
            if args[0] != 'wt':
                return real_command(args)
            self.git('merge', '--ff-only', 'feature')
            # Worktrunk removes the worktree in the background: the directory outlives its Git link for a while.
            (worktree / '.git').unlink()
        with patch.object(review, 'command', side_effect=command):
            review.execute_merge_request(request['id'], 'fix(test): landed', 'Final behavior and tests.')
        saved = review.merge_request(request['id'])
        self.assertEqual(saved['status'], 'merged', saved['summary'])
        self.assertEqual(saved['mergedCommit'], self.git('rev-parse', 'main'))
        self.assertEqual(self.git('log', '-1', '--format=%s', 'main'), 'fix(test): landed')
        self.assertEqual((saved['title'], saved['description']), ('fix(test): landed', 'Final behavior and tests.'))

    def test_a_landed_merge_whose_worker_exited_is_recorded_as_merged(self):
        worktree, review = self.disposable_feature_worktree()
        request = review.request_merge(review.approval_revision(), '', '')
        before = self.git('rev-parse', 'main')
        prepared = []
        def command(args):
            if args[0] != 'wt':
                return subprocess.run(args, cwd=worktree, check=True, capture_output=True)
            prepared.append(review.merge_request(request['id']))
            raise ValueError('The worker exits before it records the result.')
        with patch.object(review, 'command', side_effect=command):
            review.merge_request_id = request['id']
            review.merge(review.revision, 'fix(test): landed', 'Final behavior.\n\nValidation: tests.')
        self.assertEqual((prepared[0]['preparedCommit'], prepared[0]['preparedTarget']), (self.git('rev-parse', 'feature'), before))
        # The worker's session leader exits while the merge command it started keeps running in its process group.
        leader = subprocess.Popen([sys.executable, '-c', 'import subprocess, sys; print(subprocess.Popen([sys.executable, "-c", '
                                   '"import time; time.sleep(60)"]).pid, flush=True)'], stdout=subprocess.PIPE, text=True, start_new_session=True)
        command_pid = int(leader.stdout.readline())
        leader.wait()
        leader.stdout.close()
        working = {**review.merge_request(request['id']), 'status': 'working', 'mergePid': leader.pid}
        m.write_json(Path(request['path']), working)
        self.assertIsNone(m.record_landed_merge(Path(request['path'])), 'Nothing landed on the target yet')
        elsewhere = self.git('commit-tree', 'feature^{tree}', '-p', 'main', '-m', 'fix(test): the same files from another merge')
        self.git('update-ref', 'refs/heads/main', elsewhere)
        self.assertIsNone(m.record_landed_merge(Path(request['path'])), 'The same tree without this attempt\'s message is not its merge')
        self.git('update-ref', 'refs/heads/main', before)
        self.git('merge', '--ff-only', 'feature')
        landed = self.git('rev-parse', 'main')
        self.git('commit', '--allow-empty', '-m', 'fix(test): a later merge')
        shutil.rmtree(worktree)
        self.assertIsNone(m.record_landed_merge(Path(request['path'])), 'The merge command still runs')
        self.assertEqual(review.merge_request(request['id'])['status'], 'working')
        os.kill(command_pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while m.process_group_alive(leader.pid) and time.monotonic() < deadline:
            time.sleep(.05)
        while unfinished_merge(Path(request['path'])):
            time.sleep(.05)
        saved = review.merge_request(request['id'])
        self.assertEqual((saved['status'], saved['mergedCommit']), ('merged', landed))
        self.assertEqual((saved['title'], saved['description']), ('fix(test): landed', 'Final behavior.\n\nValidation: tests.'))
        self.assertIsNone(saved['mergePid'])
        self.assertTrue(saved['finishedAt'])
        # With its delivery gone too, the queue records it, so a scheduled push publishes this merge and not the later one.
        m.write_json(Path(request['path']), {**working, 'workerPid': leader.pid})
        queued = next(r for r in m.queue_requests(review.store) if r['id'] == request['id'])
        self.assertEqual((queued['status'], queued['mergedCommit']), ('merged', landed))
        self.assertEqual(review.merge_request(request['id'])['status'], 'merged')

    def stopped_approval(self, **fields):
        """An approval of Interactor.swift that needs attention, whose worktree is gone, with unrelated work landed since."""
        worktree, review = self.disposable_feature_worktree()
        with patch.object(m, 'notify_merge_request'):
            request = review.request_merge(review.approval_revision(), 'fix(test): approved', '')
        request = {**review.merge_request(request['id']), 'status': 'blocked', 'workerPid': None, 'summary': 'Agent delivery failed', **fields}
        m.write_json(Path(request['path']), request)
        self.git('worktree', 'remove', '--force', str(worktree))
        self.land('other.txt', 'unrelated\n')
        return request

    def land(self, path, text, message='fix(test): from a chat'):
        commit = self.approved_commit(self.git('rev-parse', 'main'), path, text)
        commit = self.git('commit-tree', commit + '^{tree}', '-p', 'main', '-m', message)
        self.git('update-ref', 'refs/heads/main', commit)
        return commit

    def queue_status(self, request):
        queue = m.merge_queue(self.review.store)
        return next((key for key in ('pending', 'attention', 'recent') if any(entry['id'] == request['id'] for entry in queue[key])), None)

    def test_an_approval_whose_changes_landed_without_it_stops_needing_attention(self):
        request = self.stopped_approval()
        self.assertEqual(self.queue_status(request), 'attention', 'Only unrelated work landed')
        self.land('Interactor.swift', 'let value = 41\n')
        self.assertEqual(self.queue_status(request), 'attention', 'The file landed with other content')
        landed = self.land('Interactor.swift', 'let value = 42\n')
        self.land('Interactor.swift', 'let value = 43\n', 'fix(test): a later change to the same line')
        self.assertEqual(self.queue_status(request), 'recent')
        saved = m.read_json(Path(request['path']), None)
        self.assertEqual((saved['status'], saved['mergedCommit'], saved['title']), ('merged', landed, 'fix(test): approved'))
        self.assertIn(landed[:12], saved['summary'])
        self.assertEqual(datetime.fromisoformat(saved['finishedAt']).timestamp(), int(self.git('log', '-1', '--format=%ct', landed)))

    def test_an_approval_that_landed_in_part_still_needs_attention(self):
        request = self.stopped_approval()
        base = self.git('rev-parse', request['snapshotBase'])
        both = self.approved_commit(request['snapshotCommit'], 'second.txt', 'second\n')
        both = self.git('commit-tree', both + '^{tree}', '-p', base, '-m', 'approved')
        m.write_json(Path(request['path']), {**request, 'snapshotCommit': both, 'changedPaths': ['Interactor.swift', 'second.txt']})
        self.land('Interactor.swift', 'let value = 42\n')
        self.assertEqual(self.queue_status(request), 'attention')
        landed = self.land('second.txt', 'second\n')
        self.assertEqual(self.queue_status(request), 'recent')
        self.assertEqual(m.read_json(Path(request['path']), None)['mergedCommit'], landed, 'The commit that completed it')

    def test_a_blocked_approval_leaves_attention_once_its_review_is_approved_again(self):
        blocked = {**self.review.request_merge(self.review.approval_revision(), '', ''), 'status': 'blocked', 'summary': 'Which copy is right?'}
        m.write_json(Path(blocked['path']), blocked)
        other = {**blocked, 'id': 'b' * 24, 'sessionId': 'other', 'path': str(self.review.store / 'other-merge-request.json')}
        m.write_json(Path(other['path']), other)
        attention = lambda: {entry['id'] for entry in m.merge_queue(self.review.store)['attention']}
        self.assertEqual(attention(), {blocked['id'], other['id']})

        history = self.review.store / 'queue-history' / (blocked['id'] + '.json')
        with patch.object(self.review, 'snapshot', side_effect=ValueError('Files changed')), self.assertRaisesRegex(ValueError, 'Files changed'):
            self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertTrue(history.exists())
        self.assertEqual(attention(), {blocked['id'], other['id']}, 'An approval that failed to save replaces nothing')

        self.write('Interactor.swift', 'let value = 43\n')
        self.review.refresh()
        newer = self.review.request_merge(self.review.approval_revision(), '', '')
        self.assertNotEqual(newer['id'], blocked['id'])
        for requested_at in (newer['requestedAt'], '2000-01-01T00:00:00+00:00'):
            for status, expected in (('pending', set()), ('merged', set()), ('cancelled', set()), ('blocked', {newer['id']})):
                with self.subTest(status=status, requested_at=requested_at):
                    m.write_json(Path(newer['path']), {**newer, 'status': status, 'requestedAt': requested_at, 'finishedAt': None})
                    self.assertEqual(attention(), {other['id'], *expected})
        self.assertEqual(m.read_json(history, None), blocked, 'The record stays as it ended')

    def test_a_replaced_approval_whose_changes_landed_is_still_recorded_as_merged(self):
        request = self.stopped_approval()
        m.write_json(self.review.store / 'queue-history' / (request['id'] + '.json'), request)
        m.write_json(Path(request['path']), {**request, 'id': 'f' * 24, 'status': 'cancelled', 'requestedAt': '9999-01-01T00:00:00+00:00'})
        self.assertIsNone(self.queue_status(request))
        landed = self.land('Interactor.swift', 'let value = 42\n')
        self.assertEqual(self.queue_status(request), 'recent')
        saved = m.read_json(self.review.store / 'queue-history' / (request['id'] + '.json'), None)
        self.assertEqual((saved['status'], saved['mergedCommit']), ('merged', landed))

    def test_a_change_approved_again_after_its_revert_has_not_landed(self):
        request = self.stopped_approval()
        original = self.git('show', request['snapshotBase'] + ':Interactor.swift') + '\n'
        landed = self.land('Interactor.swift', 'let value = 42\n')
        reverted = self.land('Interactor.swift', original, 'revert: fix(test)')
        self.assertIsNone(m.landed_outside(self.review.common, {**request, 'targetHead': reverted}))
        self.assertEqual(self.queue_status(request), 'attention', 'It landed after the approval, but the target no longer has it')
        # Approved from a page that outlived the landing: the target it was approved against already has it.
        self.git('update-ref', 'refs/heads/main', landed)
        self.assertEqual(m.landed_outside(self.review.common, {**request, 'targetHead': landed})['mergedCommit'], landed)

    def test_an_approval_completed_at_a_renamed_path_by_a_commit_without_a_message_has_landed(self):
        request = self.stopped_approval()
        base = request['snapshotBase']
        blob = self.git('rev-parse', base + ':Interactor.swift')
        def commit(parent, *entries, message=''):
            index = self.root / '.git' / 'rename-index'
            env = {**os.environ, 'GIT_INDEX_FILE': str(index)}
            subprocess.run(['git', 'read-tree', parent], cwd=self.root, env=env, check=True)
            for entry in entries:
                subprocess.run(['git', 'update-index', *entry], cwd=self.root, env=env, check=True)
            tree = subprocess.run(['git', 'write-tree'], cwd=self.root, env=env, capture_output=True, text=True, check=True).stdout.strip()
            index.unlink()
            # An empty -m makes commit-tree wait for the message on stdin.
            return subprocess.run(['git', 'commit-tree', tree, '-p', parent], cwd=self.root, input=message,
                                  capture_output=True, text=True, check=True).stdout.strip()
        deletion = commit(base, ['--force-remove', 'Interactor.swift'], message='approved')
        request = {**request, 'snapshotCommit': deletion, 'title': ''}
        renamed = commit('main', ['--force-remove', 'Interactor.swift'], ['--add', '--cacheinfo', f'100644,{blob},Renamed.swift'], message='rename')
        self.git('update-ref', 'refs/heads/main', renamed)
        self.assertIsNone(m.landed_outside(self.review.common, request), 'The renamed file still has what the approval deletes')
        deleted = commit(renamed, ['--force-remove', 'Renamed.swift'])
        self.git('update-ref', 'refs/heads/main', deleted)
        fields = m.landed_outside(self.review.common, request)
        self.assertEqual((fields['mergedCommit'], fields['title']), (deleted, ''))

    def test_an_approval_a_process_still_handles_is_not_recorded_as_landed(self):
        request = self.stopped_approval()
        landed = self.land('Interactor.swift', 'let value = 42\n')
        exited = subprocess.Popen([sys.executable, '-c', 'pass'])
        exited.wait()
        for status, pid, expected in (('pending', os.getpid(), None), ('blocked', os.getpid(), None), ('pending', None, None),
                                      ('cancelled', exited.pid, None), ('pending', exited.pid, landed)):
            fields = m.landed_outside(self.review.common, {**request, 'status': status, 'workerPid': pid})
            self.assertEqual(fields and fields['mergedCommit'], expected, (status, pid))

    def test_an_interrupted_merge_that_did_not_land_returns_to_pending(self):
        request = self.review.request_merge(self.review.approval_revision(), '', '')
        exited = subprocess.Popen([sys.executable, '-c', 'pass'])
        exited.wait()
        m.write_json(Path(request['path']), {**request, 'status': 'working', 'mergePid': exited.pid,
                                              'preparedCommit': self.git('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'fix(test): prepared'),
                                              'preparedTarget': self.git('rev-parse', 'main')})
        with self.review.merge_request_lock():
            recovered = self.review.recover_interrupted_merge(self.review.merge_request())
        self.assertEqual((recovered['status'], recovered['mergePid']), ('pending', None))

    def test_merge_checks_run_only_for_matching_paths(self):
        self.write('.config/local-review.toml', "[[merge.checks]]\npaths = ['^App/']\ncommand = ['make', 'run-app']\n")
        self.review.refresh()
        calls = []
        with patch.object(self.review, 'command', side_effect=lambda args: calls.append(args) or (args[0] == 'git' and self.git(*args[1:]))):
            self.review.merge(self.review.revision, 'feat(review): reviewed', 'Reviewed change with tests.')
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        self.assertNotIn(['make', 'run-app'], calls)

    def test_preparation_formats_before_checks_and_freezes_the_result(self):
        self.write('.config/local-review.toml', "[[merge.prepare]]\npaths = ['\\.swift$']\ncommand = ['format', '{target}']\n"
                   "[[merge.checks]]\ncommand = ['build-app']\n")
        self.review.refresh()
        calls = []
        def command(args):
            calls.append(args)
            if args[0] == 'format':
                self.assertEqual(self.review.job['status'], 'running')
                with self.assertRaisesRegex(ValueError, 'Wait for the merge'):
                    self.review.refresh()
                self.write('Interactor.swift', 'let value = 3\n')
            elif args[0] == 'build-app':
                self.assertEqual((self.root / 'Interactor.swift').read_text(), 'let value = 3\n')
            elif args[0] == 'git':
                self.git(*args[1:])
        with patch.object(self.review, 'command', side_effect=command):
            self.review.start_merge(self.review.revision, 'fix(test): formatted', 'Format before expensive validation.')
            for _ in range(200):
                if self.review.job['status'] != 'running':
                    break
                time.sleep(.05)
        self.assertEqual(self.review.job['status'], 'merged', self.review.job)
        self.assertEqual(calls[:2], [['format', 'main'], ['build-app']])
        self.assertEqual(self.git('show', 'HEAD:Interactor.swift'), 'let value = 3')

    def test_drift_during_checks_still_fails_after_preparation(self):
        self.write('.config/local-review.toml', "[[merge.prepare]]\ncommand = ['format']\n"
                   "[[merge.checks]]\ncommand = ['build-app']\n")
        self.review.refresh()
        head = self.git('rev-parse', 'HEAD')
        def command(args):
            self.write('Interactor.swift', 'formatted\n' if args[0] == 'format' else 'changed during build\n')
        with patch.object(self.review, 'command', side_effect=command):
            self.review.merge(self.review.revision, 'fix(test): drift', 'Keep content drift checks.')
        self.assertEqual(self.review.job['status'], 'failed')
        self.assertIn('Files changed during validation', self.review.job['log'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)

    def test_failed_validation_does_not_stage_or_commit(self):
        self.write('.config/local-review.toml', "[[merge.checks]]\npaths = ['^App/']\ncommand = ['make', 'run-app']\n")
        self.write('App/App.swift', 'app code\n')
        self.review.refresh()
        head = self.git('rev-parse', 'HEAD')
        with patch.object(self.review, 'command', side_effect=ValueError('build failed')) as command:
            self.review.merge(self.review.revision, 'fix(test): app', 'App change after validation.')
        self.assertEqual(command.call_args.args[0], ['make', 'run-app'])
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertEqual(self.review.job['status'], 'failed')

    def test_jev_combines_three_evaluators_and_caches(self):
        os.environ['JEV_API_KEY'] = 'test-key'
        result = {'answers': {name: {'noul': value} for name, value in [('business', .8), ('performance', .3), ('ui', .9)]}}
        with patch.object(m.urllib.request, 'urlopen', return_value=io.BytesIO(json.dumps(result).encode())) as request:
            self.review.rank()
            self.review.rank()
        self.assertEqual(request.call_count, 1)
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(set(payload['questions']), {'business', 'performance', 'ui'})
        self.assertEqual(self.review.files[0]['score'], 90)
        self.assertEqual(self.review.files[0]['scorer'], 'Jev')

    def test_large_jev_diff_is_fully_evaluated_in_parts(self):
        os.environ['JEV_API_KEY'] = 'test-key'
        self.review.files[0]['patch'] = ('+change business logic\n' * 1500)
        requests = []
        def answer(request, timeout, context):
            requests.append(json.loads(request.data))
            return io.BytesIO(json.dumps({'answers': {name: {'noul': .7} for name in ('business', 'performance', 'ui')}}).encode())
        with patch.object(m.urllib.request, 'urlopen', side_effect=answer):
            self.review.rank()
        self.assertGreater(len(requests), 1)
        self.assertEqual(''.join(r['state']['diff'] for r in requests), self.review.files[0]['patch'])
        self.assertTrue(all(len(r['state']['diff'].encode()) <= 18000 for r in requests))
        self.assertEqual(self.review.files[0]['score'], 70)

    def test_jev_failure_and_sensitive_patch_keep_explicit_fallback(self):
        os.environ['JEV_API_KEY'] = 'test-key'
        with patch.object(m.urllib.request, 'urlopen', side_effect=OSError('offline')), redirect_stderr(io.StringIO()):
            self.review.rank()
        self.assertEqual(self.review.files[0]['scorer'], 'Fallback')
        self.assertEqual((self.review.ranking['fallbacks'], self.review.ranking['reasons']), (1, {'connection failed': 1}))
        self.review.files[0]['patch'] = '+let password = "private"'
        with patch.object(m.urllib.request, 'urlopen') as request, redirect_stderr(io.StringIO()):
            self.review.rank()
        request.assert_not_called()
        self.assertEqual(self.review.ranking['reasons'], {'sensitive diff kept local': 1})

    def test_jev_fallback_records_why_without_the_key_or_diff(self):
        os.environ['JEV_API_KEY'] = 'secret-test-key'
        self.review.files[0]['patch'] = '+let marker = "diff-contents-marker"\n'
        untrusted = ssl.SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed')
        untrusted.verify_message = 'unable to get local issuer certificate'
        cases = [
            (urllib.error.URLError(untrusted), 'TLS certificate not trusted'),
            (urllib.error.URLError(ssl.SSLError(1, 'handshake failure')), 'TLS error'),
            (urllib.error.HTTPError('https://api.typesafe.ai/v1/systemone', 429, 'Too Many Requests', {}, None), 'HTTP 429'),
            (TimeoutError('The read operation timed out'), 'timeout'),
            (urllib.error.URLError(TimeoutError('timed out')), 'timeout'),
            (urllib.error.URLError(socket.gaierror(8, 'nodename nor servname provided')), 'connection failed'),
            (io.BytesIO(b'<html>not json</html>'), 'invalid answer'),
            (io.BytesIO(json.dumps({'answers': {'business': {'noul': 2}}}).encode()), 'invalid answer'),
        ]
        for outcome, reason in cases:
            with self.subTest(reason=reason):
                stub = {'side_effect': outcome} if isinstance(outcome, BaseException) else {'return_value': outcome}
                log = io.StringIO()
                with patch.object(m.urllib.request, 'urlopen', **stub) as request, redirect_stderr(log):
                    self.review.rank()
                self.assertIsInstance(request.call_args.kwargs['context'], ssl.SSLContext)
                self.assertEqual(self.review.ranking, {'status': 'done', 'fallbacks': 1, 'reasons': {reason: 1}})
                self.assertEqual(self.review.files[0]['scorer'], 'Fallback')
                self.assertIn(reason, log.getvalue())
                rendered = json.dumps(self.review.state()['ranking']) + log.getvalue()
                self.assertNotIn('secret-test-key', rendered)
                self.assertNotIn('diff-contents-marker', rendered)

    def test_jev_setup_failure_finishes_ranking_with_a_reason(self):
        os.environ['JEV_API_KEY'] = 'test-key'
        log = io.StringIO()
        with patch.object(m, 'tls_context', side_effect=ssl.SSLError(1, 'bad bundle')), patch.object(m.urllib.request, 'urlopen') as request, redirect_stderr(log):
            self.review.rank()
        request.assert_not_called()
        self.assertEqual(self.review.ranking, {'status': 'done', 'fallbacks': 1, 'reasons': {'ranking failed': 1}})
        self.assertIn('Jev ranking failed: SSLError', log.getvalue())

    def test_jev_log_never_carries_the_key_from_an_error_message(self):
        os.environ['JEV_API_KEY'] = 'secret-test-key\n'
        log = io.StringIO()
        seen = []
        def leak(request, timeout, context):
            seen.append(request.get_header('Authorization'))
            raise ValueError(f"Invalid header value b'{request.get_header('Authorization')}'")
        with patch.object(m.urllib.request, 'urlopen', side_effect=leak), redirect_stderr(log):
            self.review.rank()
        self.assertEqual(seen, ['Bearer secret-test-key'])
        self.assertEqual(self.review.ranking['reasons'], {'invalid answer': 1})
        with patch.object(m.urllib.request, 'urlopen', side_effect=urllib.error.URLError('rejected secret-test-key')), redirect_stderr(log):
            self.review.rank()
        with patch.object(m, 'tls_context', side_effect=RuntimeError('secret-test-key')), redirect_stderr(log):
            self.review.rank()
        self.assertIn('ValueError at line', log.getvalue())
        self.assertIn('rejected <JEV_API_KEY>', log.getvalue())
        self.assertIn('Jev ranking failed: RuntimeError at line', log.getvalue())
        self.assertNotIn('secret-test-key', log.getvalue())

    def test_jev_fallback_reasons_count_each_kind_most_frequent_first(self):
        os.environ['JEV_API_KEY'] = 'test-key'
        template = self.review.files[0]
        self.review.files = [{**template, 'path': f'Sources/File{index}.swift', 'fingerprint': str(index)} for index in range(3)]
        self.review.files.append({**template, 'path': 'Sources/Secrets.swift', 'fingerprint': 'secrets', 'patch': '+let apiKey = ""'})
        with patch.object(m.urllib.request, 'urlopen', side_effect=urllib.error.HTTPError('u', 503, 'Unavailable', {}, None)), redirect_stderr(io.StringIO()):
            self.review.rank()
        self.assertEqual(self.review.ranking['fallbacks'], 4)
        self.assertEqual(list(self.review.ranking['reasons'].items()), [('HTTP 503', 3), ('sensitive diff kept local', 1)])

    def test_jev_trusts_the_system_bundle_when_python_has_no_certificates(self):
        bundle = next((path for path in m.SYSTEM_CA_FILES if os.path.isfile(path)), None)
        if not bundle:
            self.skipTest('No system CA bundle on this machine')
        missing, empty, malformed = self.root / 'missing-ca', self.root / 'empty-ca', self.root / 'malformed-ca.pem'
        empty.mkdir()
        malformed.write_text('not a certificate\n')
        for directory in (missing, empty):
            with self.subTest(directory=directory.name), patch.dict(os.environ, {'SSL_CERT_FILE': str(missing) + '.pem', 'SSL_CERT_DIR': str(directory)}):
                self.assertEqual(ssl.create_default_context().get_ca_certs(), [])
                self.assertEqual(m.tls_context(()).get_ca_certs(), [])
                self.assertGreater(len(m.tls_context().get_ca_certs()), 10)
                self.assertGreater(len(m.tls_context((str(missing) + '.pem', str(malformed), bundle)).get_ca_certs()), 10)
        first_root = Path(bundle).read_text().split('-----END CERTIFICATE-----')[0] + '-----END CERTIFICATE-----\n'
        private = self.root / 'private-ca.pem'
        private.write_text(first_root[first_root.index('-----BEGIN CERTIFICATE-----'):])
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(private), 'SSL_CERT_DIR': str(missing)}):
            self.assertEqual(len(ssl.create_default_context().get_ca_certs()), 1)
            self.assertGreater(len(m.tls_context().get_ca_certs()), 10)

    def test_dirty_submodule_cannot_be_approved_as_a_commit_pointer(self):
        sub = self.root / '.git' / 'submodule-fixture'
        sub.mkdir()
        def git_sub(*args):
            return subprocess.run(['git', *args], cwd=sub, check=True, capture_output=True)
        git_sub('init', '-b', 'main')
        git_sub('config', 'user.email', 'test@example.com')
        git_sub('config', 'user.name', 'Test')
        (sub / 'Model.swift').write_text('let model = 1\n')
        git_sub('add', '.')
        git_sub('commit', '-m', 'feat(test): model')
        self.git('-c', 'protocol.file.allow=always', 'submodule', 'add', str(sub), 'proto')
        self.git('add', '.')
        self.git('commit', '-m', 'feat(test): submodule')
        for path in ('Model.swift', 'untracked.swift'):
            with self.subTest(path=path):
                file = self.root / 'proto' / path
                file.write_text('let model = 2\n')
                self.review.refresh()
                self.assertTrue(next(f for f in self.review.files if f['path'] == 'proto')['submoduleDirty'])
                self.assertEqual(self.review.state()['mergeBlocker'], 'Commit the uncommitted changes inside proto, then refresh.')
                with patch.object(self.review, 'snapshot') as snapshot:
                    with self.assertRaisesRegex(ValueError, 'uncommitted submodule'):
                        self.review.request_merge(self.review.approval_revision(), '', '')
                snapshot.assert_not_called()
                self.assertIsNone(self.review.merge_request())
                self.notify.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'submodule'):
                    self.review.start_merge(self.review.revision, 'fix(test): dirty submodule', 'Final change and validation.')
                if path == 'Model.swift':
                    file.write_text('let model = 1\n')
                else:
                    file.unlink()

    def test_symlink_does_not_read_external_file(self):
        external = self.root.parent / ('review-secret-' + self.root.name)
        external.write_text('secret contents')
        self.addCleanup(external.unlink)
        (self.root / 'link').symlink_to(external)
        self.review.refresh()
        link = next(f for f in self.review.files if f['path'] == 'link')
        self.assertNotIn('secret contents', link['patch'])

    def test_review_time_is_cumulative_per_tab_scope_and_survives_restart(self):
        first = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        second = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
        self.review.begin_iteration('timing-turn', 'Measure review')
        self.review.finish_iteration('timing-turn', 'Measured review', 'feat(test): timing', 'Measure focused review time. Validation: tests.')
        self.assertEqual(self.review.record_review_time(first, 'full', 1200)['totalMs'], 1200)
        self.review.record_review_time(first, 'full', 1200)
        self.review.record_review_time(first, 'full', 900)
        self.review.record_review_time(second, 'full', 500)
        self.review.record_review_time(first, 'timing-turn', 300)
        restarted = m.Review(self.root, 'main', auto_rank=False)
        self.assertEqual(restarted.state()['reviewTime'], {'totalMs': 2000, 'byScope': {'full': 1700, 'timing-turn': 300}})
        self.assertEqual(restarted.session['reviewTime']['full'][first], 1200)
        # CLI interaction updates and another server cannot overwrite these counters.
        restarted.begin_iteration('next-turn', 'Next review')
        self.review.record_review_time(first, 'full', 1500)
        saved = m.read_json(self.review.store / f'{self.review.session_id}.json', {})
        self.assertEqual(saved['pendingIteration']['id'], 'next-turn')
        self.assertEqual(saved['reviewTime']['full'][first], 1500)

    def test_review_time_keeps_the_newest_counted_intervals_per_visit(self):
        client = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        self.review.record_review_time(client, 'full', 1000, [[100, 1100]])
        self.review.record_review_time(client, 'full', 3000, [[100, 1100], [5000, 7000]])
        # A delayed older checkpoint cannot replace newer intervals.
        self.review.record_review_time(client, 'full', 1000, [[100, 1100]])
        self.review.record_review_time('b' * 36, 'full', 500)
        saved = m.read_json(self.review.store / f'{self.review.session_id}.json', {})
        self.assertEqual(saved['reviewTimeIntervals'], {'full': {client: [[100, 1100], [5000, 7000]]}})
        self.assertEqual(self.review.review_time()['totalMs'], 3500)
        for intervals in ['bad', [[2, 1]], [[1]], [[1, 2.5]], [[True, 2]], [[-1, 2]], [[1, 2]] * 501]:
            with self.subTest(intervals=intervals), self.assertRaises(ValueError):
                self.review.record_review_time(client, 'full', 9000, intervals)
        self.assertEqual(self.review.review_time()['totalMs'], 3500)

    def test_review_time_rejects_invalid_clients_scopes_and_durations(self):
        client = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        for bad_client, scope, duration in [('bad', 'full', 1), (client, 'missing', 1),
                                            (client, 'full', -1), (client, 'full', True),
                                            (client, 'full', 1.5), (client, 'full', float('nan')),
                                            (client, 'full', 2**53)]:
            with self.subTest(duration=duration, scope=scope), self.assertRaises(ValueError):
                self.review.record_review_time(bad_client, scope, duration)
        self.assertEqual(self.review.review_time()['totalMs'], 0)

    def test_http_auth_origin_comments_and_image_validation(self):
        server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        server.review, server.token, server.assets = self.review, 'test-token', {'index.html': b'hello'}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        def request(path, body=None, **headers):
            return urllib.request.urlopen(urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(), headers={'X-Review-Token': 'test-token', 'Content-Type': 'application/json', **headers}))
        for headers in [{'X-Review-Token': 'bad'}, {'Origin': 'http://evil.example'}, {'Host': 'evil.example'}]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                request('/api/simulator', {}, **headers)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as error:
                request('/api/simulator/dev-menu', {}, **headers)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        for headers in [{'X-Review-Token': 'bad'}, {'Origin': 'http://evil.example'}]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                request('/api/feedback', {'text': 'Rejected feedback'}, **headers)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        with request('/api/feedback', {'text': '<script>literal feedback</script>'}) as response:
            inbox = json.load(response)
        self.assertEqual(inbox['entries'][0]['text'], '<script>literal feedback</script>')
        with request('/api/feedback') as response:
            self.assertEqual(len(json.load(response)['entries']), 1)
        with request('/api/queue') as response:
            self.assertEqual(json.load(response)['pending'], [])
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/queue', **{'X-Review-Token': 'bad'})
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/feedback', {'text': '  '})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        with patch.object(self.review, 'open_simulator', return_value={'id': 'assigned', 'name': 'Worktree'}) as launch:
            with request('/api/simulator', {'id': 'untrusted-client-id'}) as response:
                self.assertEqual(json.load(response)['simulator']['id'], 'assigned')
            launch.assert_called_once_with()
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/simulator')
        self.assertEqual(error.exception.code, 404, 'GET must not launch a native app')
        error.exception.close()
        client = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        with patch.object(self.review, 'trigger_dev_menu', return_value={'id': 'assigned', 'name': 'Worktree'}) as trigger:
            with request('/api/simulator/dev-menu', {'id': 'untrusted-client-id'}) as response:
                self.assertEqual(json.load(response)['simulator']['id'], 'assigned')
            trigger.assert_called_once_with()
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/simulator/dev-menu')
        self.assertEqual(error.exception.code, 404, 'GET must not send a shake event')
        error.exception.close()
        for headers in [{'X-Review-Token': 'bad'}, {'Origin': 'http://evil.example'}]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                request('/api/review-time', {'clientId': client, 'scope': 'full', 'elapsedMs': 400}, **headers)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        with request('/api/review-time', {'clientId': client, 'scope': 'full', 'elapsedMs': 400}) as response:
            self.assertEqual(json.load(response)['totalMs'], 400)
        self.review.begin_iteration('http-turn', 'Adjust calculation')
        self.write('Interactor.swift', 'let value = 5\nlet next = 6\nlet last = 7\n')
        self.review.finish_iteration('http-turn', 'Adjusted calculation', 'fix(test): calculation', 'Adjust calculation. Validation: tests.')
        self.review.refresh()
        with request('/api/state?iteration=http-turn') as response:
            iteration_state = json.load(response)
        self.assertEqual(iteration_state['scope'], 'http-turn')
        self.assertEqual(iteration_state['merge']['revision'], self.review.approval_revision())
        historical_file = iteration_state['files'][0]
        with request('/api/comment?iteration=http-turn', {'file': historical_file['id'], 'fingerprint': historical_file['fingerprint'], 'side': 'new', 'line': 1, 'text': 'Iteration-only comment'}) as response:
            self.assertEqual(len(json.load(response)['session']['comments']), 1)
        self.assertEqual(len(self.review.state()['session']['comments']), 0)
        file = self.review.files[0]
        with request('/api/comment', {'file': file['id'], 'fingerprint': file['fingerprint'], 'side': 'new', 'line': 1, 'text': '<script>bad</script>'}) as response:
            data = json.load(response)
        self.assertEqual(data['session']['comments'][0]['text'], '<script>bad</script>')
        self.assertEqual(data['session']['comments'][0]['endLine'], 1, 'Legacy clients still create single-line comments')
        for suffix, target_file in [('', file), ('?iteration=http-turn', historical_file)]:
            comment = {'file': target_file['id'], 'fingerprint': target_file['fingerprint'], 'side': 'new', 'line': 1, 'endLine': 3, 'text': 'Review this whole block'}
            with request('/api/comment' + suffix, comment) as response:
                saved = json.load(response)['session']['comments'][-1]
            self.assertEqual((saved['line'], saved['endLine']), (1, 3))
            for invalid in [{'endLine': 0}, {'endLine': 999}, {'line': 0}, {'endLine': True}, {'side': 'old'}, {'side': 'file'}]:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    request('/api/comment' + suffix, {**comment, **invalid})
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
        reopened = m.Review(self.root, 'main', auto_rank=False)
        self.assertEqual(reopened.session['comments'][-1]['endLine'], 3)
        with request('/api/export') as response:
            self.assertEqual(json.load(response)['comments'][-1]['endLine'], 3)
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/comment', {'file': file['id'], 'fingerprint': file['fingerprint'], 'side': 'new', 'line': 999, 'text': 'invalid'})
        error.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/viewed', {'file': file['id'], 'fingerprint': 'stale', 'viewed': True})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/image?id=../../outside&side=new')
        error.exception.close()
        with patch.object(self.review, 'start_merge') as merge:
            with request('/api/merge', {'revision': self.review.approval_revision(), 'title': '', 'description': ''}) as response:
                approval = json.load(response)['mergeRequest']
            self.assertEqual(approval['status'], 'pending')
            merge.assert_not_called()
        self.review.merge_log_path().write_text('session id: 01a12013-1f5c-7720-8eb1-d7ded740b39e\n<script>literal log</script>\n')
        for headers in [{'X-Review-Token': 'bad'}, {'Origin': 'http://evil.example'}]:
            with self.assertRaises(urllib.error.HTTPError) as error:
                request('/api/merge-progress', **headers)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
        with patch.object(self.review, 'open_claude_conversation', return_value={'destination': 'Claude in Terminal'}) as launch:
            with request('/api/merge-conversation?merge=' + approval['id'], {'sessionId': 'untrusted', 'cli': '/bad'}) as response:
                self.assertEqual(json.load(response)['destination'], 'Claude in Terminal')
            launch.assert_called_once_with(approval['id'])
            for headers in [{'X-Review-Token': 'bad'}, {'Origin': 'http://evil.example'}]:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    request('/api/merge-conversation', {}, **headers)
                self.assertEqual(error.exception.code, 403)
                error.exception.close()
            self.assertEqual(launch.call_count, 1)
        with request('/api/merge-progress') as response:
            self.assertIn('<script>literal log</script>', json.load(response)['log'])
        with request('/api/merge-log') as response:
            self.assertIn('text/plain', response.headers['Content-Type'])
            self.assertIn(b'<script>literal log</script>', response.read())
        with request('/api/state?merge=' + approval['id']) as response:
            self.assertIn('queued merge request', json.load(response)['mergeBlocker'])
        with request('/api/refresh?merge=' + approval['id'], {}) as response:
            self.assertEqual(json.load(response)['mergeRequest']['id'], approval['id'])
        with self.assertRaises(urllib.error.HTTPError) as error:
            request('/api/merge?merge=' + approval['id'], {'revision': self.review.revision})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        with request('/api/merge/cancel', {'id': approval['id']}) as response:
            self.assertEqual(json.load(response)['mergeRequest']['status'], 'cancelled')
        with request('/api/shutdown', {}) as response:
            self.assertEqual(json.load(response)['status'], 'stopping')


class AgentReviewTests(unittest.TestCase):
    """A fresh reviewer agent reviews an interaction before the person; its findings become comments the author answers."""
    git, write = ReviewTests.git, ReviewTests.write

    def setUp(self):
        ReviewTests.setUp(self)
        self.review.begin_iteration('turn-1', 'Make the value configurable')
        self.write('Interactor.swift', 'let value = 2\nlet limit = 10\nlet name = "x"\n')
        self.review.refresh()
        self.launches = []
        real_popen = subprocess.Popen
        def launch(command, **options):
            if '--agent-review-worker' not in command:
                return real_popen(command, **options)
            self.launches.append(command)
            return Mock(pid=os.getpid())
        popen = patch.object(m.subprocess, 'Popen', side_effect=launch)
        popen.start()
        self.addCleanup(popen.stop)

    def report(self, *findings, summary='Looks mostly fine.'):
        return {'summary': summary, 'findings': [{'path': 'Interactor.swift', 'line': None, 'endLine': None, 'severity': 'nit',
                                                  'category': 'bugs', 'text': 'Finding', **finding} for finding in findings]}

    def run_reviewer(self, record, report, provider='claude'):
        calls, real_run = [], subprocess.run
        def reviewer(command, **options):
            if Path(command[0]).name == 'git':
                return real_run(command, **options)
            calls.append((command, options))
            if provider == 'codex':
                Path(command[command.index('--output-last-message') + 1]).write_text(json.dumps(report))
                return subprocess.CompletedProcess(command, 0, '', '')
            return subprocess.CompletedProcess(command, 0, json.dumps({'type': 'result', 'result': '', 'structured_output': report}), '')
        with patch.object(m.subprocess, 'run', side_effect=reviewer):
            self.review.run_agent_review(record['path'])
        return calls[0], read_json_safely(Path(record['path']))

    def test_the_opposite_provider_reviews_the_interaction_read_only_and_its_findings_become_comments(self):
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        self.assertEqual((record['reviewer'], record['author'], record['status']), ('claude', 'codex', 'running'))
        self.assertIn('--agent-review-worker', self.launches[0])
        self.assertIn('+let limit = 10', Path(record['diff']).read_text())
        (command, options), record = self.run_reviewer(record, self.report(
            {'line': 2, 'severity': 'important', 'text': 'The limit is never read.'},
            {'line': 40, 'text': 'Out-of-range lines attach to the file.'},
            {'path': 'Elsewhere.swift', 'text': 'A caller outside the diff.'}))
        self.assertEqual(command[0], '/fake/claude')
        self.assertEqual(command[command.index('--permission-mode') + 1], 'dontAsk')
        self.assertIn('--restricted', command)
        self.assertEqual(command[command.index('--tools') + 1:command.index('--allowedTools')], ['Read', 'Glob', 'Grep'])
        self.assertEqual(command[command.index('--allowedTools') + 1:], ['Read', 'Glob', 'Grep'])
        self.assertNotIn('CODEX_THREAD_ID', options['env'])
        self.assertEqual(options['env']['LOCAL_REVIEW_HANDOFF'], '1')
        self.assertIn('Make the value configurable', options['input'])
        self.assertEqual((record['status'], record['summary']), ('finished', 'Looks mostly fine.'))
        comments = self.review.session['comments']
        self.assertEqual([(c['path'], c['severity'], c['side'], c['line'], c['scope']) for c in comments],
                         [('Interactor.swift', 'important', 'new', 2, 'full'), ('Interactor.swift', 'nit', 'file', 0, 'full'),
                          ('Elsewhere.swift', 'nit', 'file', 0, 'full')])
        self.assertEqual(comments[2]['fingerprint'], '')
        self.assertEqual(comments[0]['author'], {'kind': 'agent-review', 'provider': 'claude', 'review': record['id']})
        self.assertEqual(comments[0]['fingerprint'], self.review.file(comments[0]['file'], 'full')['fingerprint'])
        self.assertEqual(len(self.review.state('full')['session']['comments']), 3)
        self.assertEqual(self.review.handoff_state()['unsent'], 0)

    def test_finishing_waits_for_the_reviewer_and_an_answer_to_every_finding(self):
        description = 'Configurable value, reviewed by an agent.'
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        with self.assertRaisesRegex(ValueError, 'still running'):
            self.review.finish_iteration('turn-1', 'Done', 'feat(test): configure value', description)
        _, record = self.run_reviewer(record, self.report({'line': 1, 'severity': 'important'}, {'line': 3}))
        important, nit = record['findings']
        with self.assertRaisesRegex(ValueError, f'{important["id"]}, {nit["id"]}'):
            self.review.finish_iteration('turn-1', 'Done', 'feat(test): configure value', description)
        self.assertTrue(self.review.reply_comment(important['id'], 'Read the limit in the interactor.', resolve=True)['resolved'])
        answered = self.review.reply_comment(nit['id'], 'Kept: the name matches the API.')
        self.assertEqual((answered['resolved'], answered['replies'][0]['provider']), (False, 'codex'))
        self.review.finish_iteration('turn-1', 'Done', 'feat(test): configure value', description)
        with self.assertRaisesRegex(ValueError, 'Unknown comment'):
            self.review.reply_comment('missing', 'Text')

    def test_findings_use_the_frozen_after_tree_even_if_the_live_file_changes(self):
        old_fingerprint = self.review.files[0]['fingerprint']
        snapshot = self.review.snapshot
        def change_after_capture(name):
            tree = snapshot(name)
            self.write('Interactor.swift', '// Inserted after the snapshot\nlet value = 3\nlet limit = 11\n')
            self.review.refresh()
            return tree
        with (patch.object(self.review, 'snapshot', side_effect=change_after_capture),
              patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}')):
            record = self.review.start_agent_review()
        self.run_reviewer(record, self.report({'line': 2}))
        comment = self.review.session['comments'][0]
        self.assertEqual((comment['line'], comment['fingerprint']), (2, old_fingerprint))
        self.assertNotEqual(comment['fingerprint'], self.review.files[0]['fingerprint'])

    def test_submodule_findings_open_the_line_from_the_reviewed_commit(self):
        submodule, path = 'Tools/Dependency', 'Tools/Dependency/Source.swift'
        self.git('init', '-b', 'main', submodule)
        self.git('-C', submodule, 'config', 'user.name', 'Test')
        self.git('-C', submodule, 'config', 'user.email', 'test@example.com')
        self.write(path, 'let header = 0\nlet value = 1\n')
        self.git('-C', submodule, 'add', '.')
        self.git('-C', submodule, 'commit', '-m', 'feat(test): first release')
        first = self.git('-C', submodule, 'rev-parse', 'HEAD')
        self.git('update-index', '--add', '--cacheinfo', f'160000,{first},{submodule}')
        self.git('commit', '-m', 'chore(test): pin first release')
        self.git('branch', '-f', 'main', 'HEAD')
        self.write(path, 'let header = 0\nlet value = 2\n')
        self.git('-C', submodule, 'commit', '-am', 'feat(test): second release')
        reviewed = self.git('-C', submodule, 'rev-parse', 'HEAD')
        self.review.refresh()
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        self.write(path, '// Live file changed\nlet header = 0\nlet value = 3\n')
        self.run_reviewer(record, self.report({'path': path, 'line': 2}))
        comment = self.review.session['comments'][0]
        self.assertEqual((comment['path'], comment['line'], comment['sourceCommit']), (path, 2, reviewed))
        self.assertEqual(self.review.file(comment['file'])['path'], submodule)
        self.assertEqual(self.review.comment_source(comment['id'], 'full'), {'lines': ['let header = 0', 'let value = 2'], 'commit': reviewed})
        with self.assertRaisesRegex(ValueError, 'has no pinned source'):
            self.review.comment_source(comment['id'], 'turn-1')

    def test_an_interaction_reuses_its_review_after_edits_and_codex_runs_read_only(self):
        self.review.config['agent-review']['reviewer'] = 'codex'
        first = self.review.start_agent_review()
        self.write('Interactor.swift', 'let value = 3\n')
        self.assertEqual(self.review.start_agent_review('full')['id'], first['id'])
        self.assertEqual(len(self.launches), 1)
        (command, _), record = self.run_reviewer(first, self.report(), provider='codex')
        self.assertEqual(command[:2], ['/fake/codex', 'exec'])
        self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
        self.assertIn('--output-schema', command)
        self.assertEqual((record['status'], record['findings']), ('finished', []))
        self.assertEqual(self.review.start_agent_review()['id'], first['id'])
        self.assertEqual(len(self.launches), 1)

    def test_a_missing_reviewer_cli_is_an_error_never_a_same_provider_review_and_failures_are_reported(self):
        with patch.object(m.shutil, 'which', return_value=None), self.assertRaisesRegex(ValueError, 'claude CLI is unavailable.*--skip-agent-review'):
            self.review.start_agent_review()
        self.review.config['agent-review']['reviewer'] = 'codex'
        record = self.review.start_agent_review()
        self.assertEqual((record['reviewer'], record['cli']), ('codex', '/fake/codex'))
        real_run = subprocess.run
        failing = lambda command, **options: real_run(command, **options) if command[0] == 'git' else subprocess.CompletedProcess(command, 1, '', 'prompt echo\nERROR: quota exceeded')
        with patch.object(m.subprocess, 'run', side_effect=failing):
            self.review.run_agent_review(record['path'])
        record = read_json_safely(Path(record['path']))
        self.assertEqual((record['status'], record['summary']), ('failed', 'The reviewer exited with status 1: ERROR: quota exceeded'))

    def test_the_reviewer_diff_expands_changed_submodules(self):
        library = self.root.parent / (self.root.name + '-library')
        self.addCleanup(shutil.rmtree, library, True)
        library.mkdir()
        for args in (('init', '-q', '-b', 'main'), ('config', 'user.email', 'test@example.com'), ('config', 'user.name', 'Test')):
            subprocess.run(['git', *args], cwd=library, check=True)
        (library / 'Guard.swift').write_text('func guardTransfer() {}\n')
        subprocess.run(['git', 'add', '.'], cwd=library, check=True)
        subprocess.run(['git', 'commit', '-qm', 'feat(test): guard'], cwd=library, check=True)
        self.git('-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(library), 'Library')
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        diff = Path(record['diff']).read_text()
        self.assertIn('Library/Guard.swift', diff)
        self.assertIn('+func guardTransfer() {}', diff)

    def test_the_reviewer_runs_the_cli_this_repositorys_agents_last_used_before_path(self):
        self.review.config['agent-review']['reviewer'] = 'codex'
        os.environ.pop('CODEX_CLI_PATH')
        m.write_json(self.review.store / ('a' * 24 + '.json'), {'agent': {'provider': 'codex', 'sessionId': 'chat', 'cli': sys.executable}})
        with patch.object(m.shutil, 'which', return_value='/path/codex'):
            self.assertEqual(self.review.agent_reviewer('claude')[1], sys.executable)
            (self.review.store / ('a' * 24 + '.json')).unlink()
            self.assertEqual(self.review.agent_reviewer('claude')[1], '/path/codex')

    def test_nits_are_capped_and_the_full_scope_reviews_the_branch(self):
        self.review.config['agent-review']['nits'] = 1
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review('full')
        self.assertEqual(record['scope'], 'full')
        _, record = self.run_reviewer(record, self.report({'text': 'First nit'}, {'text': 'Second nit'}, {'severity': 'important', 'text': 'Bug'}))
        self.assertEqual([f['text'] for f in record['findings']], ['Bug', 'First nit'])

    def test_review_started_after_finish_can_be_retrieved_and_full_scope_stays_separate(self):
        self.review.finish_iteration('turn-1', 'Done', 'feat(test): configure value', 'Configurable value.')
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            iteration = self.review.start_agent_review()
            self.assertEqual(self.review.start_agent_review()['id'], iteration['id'])
            self.assertEqual(len(self.launches), 1)
            full = self.review.start_agent_review('full')
        self.assertEqual(full['scope'], 'full')
        self.assertNotEqual(full['id'], iteration['id'])
        self.assertEqual(self.review.start_agent_review()['id'], iteration['id'])
        self.assertEqual(len(self.launches), 2)

    def test_reports_are_parsed_from_either_cli_and_malformed_findings_are_dropped(self):
        report = {'summary': 'Two findings.', 'findings': [{'path': 'A.swift', 'line': 3, 'endLine': None, 'severity': 'important', 'category': 'security', 'text': 'Leak'},
                                                           {'path': 'A.swift', 'line': 'three', 'endLine': None, 'severity': 'nit', 'category': 'bugs', 'text': 'Bad line'}]}
        wrapped = json.dumps({'type': 'result', 'result': 'Here it is:\n```json\n' + json.dumps(report) + '\n```'})
        for text, provider in ((wrapped, 'claude'), (json.dumps(report), 'codex')):
            self.assertEqual([f['text'] for f in m.parse_agent_review(text, provider)['findings']], ['Leak'])
        for text in ('not json', json.dumps({'summary': 'No findings key'})):
            with self.assertRaises(ValueError):
                m.parse_agent_review(text, 'codex')

    def test_with_review_instructions_a_changed_interaction_needs_a_finished_review_or_a_reason(self):
        finish = lambda: self.review.finish_iteration('turn-1', 'Done', 'feat(test): configure value', 'Configurable value.')
        self.write('REVIEW.md', '# Review\n')
        with self.assertRaisesRegex(ValueError, 'without a finished agent review'):
            finish()
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        self.assertIn('REVIEW.md', self.review.agent_review_prompt(record))
        real_run = subprocess.run
        failing = lambda command, **options: real_run(command, **options) if command[0] == 'git' else subprocess.CompletedProcess(command, 1, '', 'ERROR: quota exceeded')
        with patch.object(m.subprocess, 'run', side_effect=failing):
            self.review.run_agent_review(record['path'])
        with self.assertRaisesRegex(ValueError, 'last review failed: .*quota exceeded'):
            finish()
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        self.run_reviewer(record, self.report())
        finish()

        self.review.begin_iteration('turn-2', 'Revise the value')
        self.write('Interactor.swift', 'let value = 3\nlet limit = 20\n')
        self.review.skip_agent_review('Both reviewer CLIs are over quota.')
        self.review.finish_iteration('turn-2', 'Done', 'feat(test): configure value', 'Configurable value.')
        self.assertEqual(self.review.session['iterations'][1]['agentReviewSkipped'], 'Both reviewer CLIs are over quota.')
        with self.assertRaisesRegex(ValueError, 'Begin the user interaction'):
            self.review.skip_agent_review('No interaction')

    def test_an_interaction_without_changes_or_with_a_finished_review_finishes(self):
        finish = lambda iteration: self.review.finish_iteration(iteration, 'Done', 'feat(test): configure value', 'Configurable value.')
        self.write('REVIEW.md', '# Review\n')
        self.review.skip_agent_review('Set up before the reviewer existed.')
        finish('turn-1')
        self.review.begin_iteration('turn-2', 'Explain the change')
        finish('turn-2')
        self.review.begin_iteration('turn-3', 'Rename the limit')
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            empty = self.review.start_agent_review()
        self.assertEqual((empty['status'], empty['reviewed']), ('finished', []))
        self.write('Interactor.swift', 'let value = 2\nlet maximum = 10\n')
        with self.assertRaisesRegex(ValueError, 'without a finished agent review'):
            finish('turn-3')
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        self.run_reviewer(record, self.report())
        self.write('Interactor.swift', 'let value = 2\nlet maximum = 12\n')
        self.write('Snapshot.png', 'png')
        self.write('Messages.pb.swift', 'let generated = 1\n')
        finish('turn-3')
        self.review.begin_iteration('turn-4', 'Add a limit store')
        self.write('Interactor.swift', 'let value = 2\nlet maximum = 15\n')
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = self.review.start_agent_review()
        self.run_reviewer(record, self.report())
        self.write('LimitStore.swift', 'struct LimitStore {}\n')
        self.assertEqual(self.review.start_agent_review()['id'], record['id'])
        finish('turn-4')
        self.assertEqual(self.review.start_agent_review()['id'], record['id'])
        self.review.begin_iteration('turn-5', 'Regenerate messages')
        self.write('Messages.pb.swift', 'let generated = 2\n')
        finish('turn-5')

    def test_browser_actions_on_a_stale_page_keep_findings_and_replies_written_meanwhile(self):
        server = m.ReviewServer(('127.0.0.1', 0), m.Handler)
        server.review, server.token, server.assets = self.review, 'test-token', {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(path, body):
            with urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{server.server_port}{path}', data=json.dumps(body).encode(),
                                        headers={'X-Review-Token': 'test-token', 'Content-Type': 'application/json'})) as response:
                return json.load(response)
        file = self.review.file(self.review.files[0]['id'])
        person = request('/api/comment', {'file': file['id'], 'fingerprint': file['fingerprint'], 'side': 'new', 'line': 1, 'text': 'Mine'})['session']['comments'][-1]
        worker = m.Review(self.root, 'main', auto_rank=False)
        with patch.object(m.shutil, 'which', side_effect=lambda name: f'/fake/{name}'):
            record = worker.start_agent_review()
        self.review, server_review = worker, self.review
        _, record = self.run_reviewer(record, self.report({'line': 1, 'severity': 'important'}))
        finding = record['findings'][0]['id']
        m.Review(self.root, 'main', auto_rank=False).reply_comment(finding, 'Fixed.')
        request('/api/viewed', {'file': file['id'], 'fingerprint': file['fingerprint'], 'viewed': True})
        request('/api/resolve', {'id': person['id'], 'resolved': True})
        request('/api/comment', {'file': file['id'], 'fingerprint': file['fingerprint'], 'side': 'new', 'line': 2, 'text': 'Another'})
        saved = read_json_safely(server_review.store / f'{server_review.session_id}.json')['comments']
        self.assertEqual([c['text'] for c in saved], ['Mine', 'Finding', 'Another'])
        self.assertEqual((saved[0]['resolved'], saved[1]['replies'][0]['text']), (True, 'Fixed.'))

    def test_agent_review_settings_are_validated(self):
        for setting in ('reviewer = "gemini"', 'nits = -1'):
            self.write('.config/local-review.toml', f'[agent-review]\n{setting}\n')
            with self.assertRaisesRegex(ValueError, 'agent-review'):
                m.load_config(self.root, strict=True)


class CodexQueueCompatibilityTests(unittest.TestCase):
    def test_supported_queue_is_checked_without_sending_a_message(self):
        result = subprocess.CompletedProcess([], 0, 'Usage: codex queue --thread THREAD --message TEXT', '')
        with patch('agent.subprocess.run', return_value=result) as probe:
            require_codex_queue('/desktop/codex')
        self.assertEqual(probe.call_args.args[0], ['/desktop/codex', 'queue', '--help'])
        self.assertNotIn('CODEX_THREAD_ID', probe.call_args.kwargs['env'])

    def test_global_help_with_zero_exit_does_not_count_as_queue_support(self):
        for result in (subprocess.CompletedProcess([], 0, 'Usage: codex [OPTIONS] [PROMPT]', ''),
                       subprocess.CompletedProcess([], 2, '', "unexpected argument '--thread'")):
            with patch('agent.subprocess.run', return_value=result), self.assertRaisesRegex(ValueError, 'same saved approval'):
                require_codex_queue('/older/codex')

    def test_missing_and_hung_executables_report_retryable_errors(self):
        for error in (FileNotFoundError('missing'), subprocess.TimeoutExpired('codex', 10)):
            with patch('agent.subprocess.run', side_effect=error), self.assertRaisesRegex(ValueError, 'saved request can be retried'):
                require_codex_queue('/unavailable/codex')


FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state = Path(os.environ['FAKE_CLAUDE_STATE'])
scenario = json.loads(os.environ['FAKE_CLAUDE_SCENARIO'])
launches = sorted(state.glob('launch-*.json'))
launch = len(launches)
(state / f'launch-{launch}.json').write_text(json.dumps({'argv': sys.argv[1:]}))
statuses = scenario['launches'][min(launch, len(scenario['launches']) - 1)]
asked = 0
reconnected = set()
def answer(request_id, response=None):
    print(json.dumps({'type': 'control_response', 'response': {'subtype': 'success', 'request_id': request_id, 'response': response or {}}}), flush=True)
for line in sys.stdin:
    event = json.loads(line)
    if event['type'] == 'control_request':
        request = event['request']
        if request['subtype'] == 'mcp_status':
            servers = statuses[min(asked, len(statuses) - 1)]
            asked += 1
            servers = [{**server, 'status': 'connected'} if server['name'] in reconnected else server for server in servers]
            answer(event['request_id'], {'mcpServers': servers})
        elif request['subtype'] == 'mcp_reconnect':
            if request['serverName'] in scenario.get('recovers', []):
                reconnected.add(request['serverName'])
            answer(event['request_id'])
        elif request['subtype'] == 'apply_flag_settings':
            if scenario.get('rejectSettings'):
                print(json.dumps({'type': 'control_response', 'response': {'subtype': 'error', 'request_id': event['request_id'], 'error': 'rejected'}}), flush=True)
                continue
            (state / f'settings-{launch}.json').write_text(json.dumps(request['settings']))
            answer(event['request_id'])
    elif event['type'] == 'user':
        (state / 'prompt.txt').write_text(event['message']['content'])
        print(json.dumps({'type': 'result', 'result': 'Done: ' + event['message']['content']}), flush=True)
"""


def connector(name, status):
    return {'name': name, 'status': status, 'scope': 'claudeai'}


class ConnectorGateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.cli = self.root / 'claude'
        self.cli.write_text(FAKE_CLAUDE)
        self.cli.chmod(0o755)
        self.state = self.root / 'state'
        self.state.mkdir()
        self.log = self.root / 'agent.log'
        self.seen = self.root / 'claude-connectors.json'
        self.config = self.root / 'config'
        self.config.mkdir()
        self.env = {**os.environ, 'FAKE_CLAUDE_STATE': str(self.state), 'CLAUDE_CONFIG_DIR': str(self.config)}
        for name, value in (('LIST_WAIT', .5), ('SETTLE_WAIT', 2), ('STARTUP_WAIT', 5), ('POLL', .05), ('RELAUNCH_PAUSES', (0, 0))):
            patcher = patch.object(connector_gate, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_gate(self, launches, recovers=(), wanted=None, **scenario):
        env = {**self.env, 'FAKE_CLAUDE_SCENARIO': json.dumps({'launches': launches, 'recovers': list(recovers), **scenario})}
        returncode = connector_gate.run_to_end([str(self.cli), '--print'], cwd=str(self.root), env=env, prompt='Fix it.',
                                               log_path=self.log, seen_path=self.seen, wanted=wanted)
        if returncode is None:
            return None, None, []
        events = [json.loads(line) for line in self.log.read_text().splitlines() if line.startswith('{')]
        return returncode, next(event for event in events if event.get('subtype') == 'connector_gate'), events

    def launches(self):
        return sorted(self.state.glob('launch-*.json'))

    def test_prompt_waits_for_pending_connectors_and_allows_their_tools(self):
        figma, docs = 'claude.ai Figma', 'claude.ai Claude Docs'
        returncode, report, events = self.run_gate([[
            [{'name': 'design-canvas', 'status': 'failed', 'scope': 'user'}],
            [connector(figma, 'pending'), connector(docs, 'pending')],
            [connector(figma, 'connected'), connector(docs, 'connected'), connector('claude.ai Google Drive', 'needs-auth')],
        ]])
        self.assertEqual(returncode, 0)
        self.assertEqual((self.state / 'prompt.txt').read_text(), 'Fix it.')
        self.assertEqual(report['connected'], [figma, docs])
        self.assertEqual(report['unavailable'], ['claude.ai Google Drive'])
        self.assertEqual(json.loads((self.state / 'settings-0.json').read_text()),
                         {'permissions': {'allow': ['mcp__claude_ai_Figma', 'mcp__claude_ai_Claude_Docs']}})
        self.assertEqual(json.loads(self.launches()[0].read_text())['argv'][-2:], ['--input-format', 'stream-json'])
        self.assertEqual([event['type'] for event in events][-1], 'result', 'The prompt goes in only after the gate wrote its note')
        self.assertTrue(self.seen.exists())

    def test_failed_connectors_are_reconnected_before_the_prompt(self):
        returncode, report, _ = self.run_gate([[[connector('claude.ai Figma', 'failed'), connector('claude.ai Notion', 'failed')]]],
                                              recovers=['claude.ai Figma'])
        self.assertEqual(returncode, 0)
        self.assertEqual((report['connected'], report['unavailable'], report['launches']), (['claude.ai Figma'], ['claude.ai Notion'], 1))

    def test_missing_connector_list_relaunches_until_it_loads(self):
        self.seen.write_text('{}')
        returncode, report, events = self.run_gate([[[]], [[]], [[connector('claude.ai Figma', 'connected')]]])
        self.assertEqual(returncode, 0)
        self.assertEqual(len(self.launches()), 3)
        self.assertEqual((report['launches'], report['connected'], report['listMissing']), (3, ['claude.ai Figma'], False))
        self.assertFalse((self.state / 'settings-0.json').exists(), 'Only the launch that gets the prompt is configured')
        self.assertEqual(sum(event['type'] == 'result' for event in events), 1)

    def test_missing_list_gives_up_after_the_last_launch_and_still_sends_the_prompt(self):
        self.seen.write_text('{}')
        returncode, report, _ = self.run_gate([[[]]])
        self.assertEqual(returncode, 0)
        self.assertEqual(len(self.launches()), 3)
        self.assertEqual((report['launches'], report['connected'], report['listMissing']), (3, [], True))
        self.assertEqual((self.state / 'prompt.txt').read_text(), 'Fix it.')

    def test_connectors_the_cli_saw_connect_count_before_the_gate_ever_saw_them(self):
        (self.config / '.claude.json').write_text(json.dumps({'claudeAiMcpEverConnected': ['claude.ai Figma']}))
        returncode, report, _ = self.run_gate([[[]], [[connector('claude.ai Figma', 'connected')]]])
        self.assertEqual(returncode, 0)
        self.assertEqual((report['launches'], report['connected']), (2, ['claude.ai Figma']))

    def test_account_without_connectors_waits_once_and_never_relaunches(self):
        returncode, report, _ = self.run_gate([[[]]])
        self.assertEqual(returncode, 0)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual((report['launches'], report['listMissing']), (1, False))
        self.assertFalse(self.seen.exists())

    def test_relaunch_declined_by_the_caller_stops_the_waiting_agent(self):
        self.seen.write_text('{}')
        env = {**self.env, 'FAKE_CLAUDE_SCENARIO': json.dumps({'launches': [[[]]]})}
        gate = connector_gate.Gate([str(self.cli), '--print'], cwd=str(self.root), env=env, log_path=self.log, seen_path=self.seen)
        process = gate.spawn()
        self.assertIsNone(gate.run(process, 'Fix it.', lambda old: None))
        self.assertIsNotNone(process.poll())
        self.assertFalse((self.state / 'prompt.txt').exists())

    def test_rejected_allow_rules_are_reported_and_the_prompt_still_goes_in(self):
        returncode, report, _ = self.run_gate([[[connector('claude.ai Figma', 'connected')]]], rejectSettings=True)
        self.assertEqual(returncode, 0)
        self.assertEqual((report['connected'], report['allowed']), (['claude.ai Figma'], False))
        self.assertEqual((self.state / 'prompt.txt').read_text(), 'Fix it.')

    def test_a_run_no_longer_wanted_stops_before_the_prompt(self):
        self.seen.write_text('{}')
        checks = []
        returncode, _, _ = self.run_gate([[[]]], wanted=lambda: checks.append(1) and False)
        self.assertIsNone(returncode)
        self.assertEqual(len(self.launches()), 1, 'A withdrawn run is not relaunched')
        self.assertFalse((self.state / 'prompt.txt').exists())

    def test_withdrawal_while_connectors_settle_stops_before_the_prompt(self):
        returncode, _, _ = self.run_gate([[[connector('claude.ai Figma', 'connected')]]], wanted=lambda: False)
        self.assertIsNone(returncode)
        self.assertFalse((self.state / 'prompt.txt').exists())

    def test_script_mode_appends_to_the_callers_log_and_exits_with_the_agent(self):
        prompt = self.root / 'prompt.txt'
        prompt.write_text('From a file.')
        self.log.write_text('')
        env = {**self.env, 'FAKE_CLAUDE_SCENARIO': json.dumps({'launches': [[[connector('claude.ai Figma', 'connected')]]]})}
        with self.log.open('a') as log:
            result = subprocess.run([sys.executable, str(TOOL / 'connector_gate.py'), '--log', str(self.log), '--prompt-file', str(prompt),
                                     '--seen', str(self.seen), '--', str(self.cli), '--print'], cwd=self.root, env=env,
                                    stdout=log, stderr=subprocess.STDOUT, timeout=60)
        self.assertEqual(result.returncode, 0, self.log.read_text())
        self.assertEqual((self.state / 'prompt.txt').read_text(), 'From a file.')
        self.assertEqual(connector_gate.last_note(self.log)['connected'], ['claude.ai Figma'])
        self.assertIn('"Done: From a file."', self.log.read_text())

    def held_gate(self, launches, answer=None, required=('Figma',), pauses=(.1,)):
        """Runs a held gate; `answer` is given once, the first time it says what it waits for."""
        seen, asked = [], []
        real = connector_gate.write_whole

        def write(path, text):
            real(path, text)
            if str(path).endswith('.waiting'):
                seen.append(json.loads(text))
                if answer and not asked:
                    asked.append(answer)
                    connector_gate.answer_hold(self.log, answer)
        env = {**self.env, 'FAKE_CLAUDE_SCENARIO': json.dumps({'launches': launches})}
        with patch.object(connector_gate, 'HOLD_PAUSES', pauses), patch.object(connector_gate, 'write_whole', side_effect=write):
            returncode = connector_gate.run_to_end([str(self.cli), '--print'], cwd=str(self.root), env=env, prompt='Fix it.',
                                                   log_path=self.log, seen_path=self.seen, required=required, hold=True)
        self.assertEqual(returncode, 0)
        self.assertIsNone(connector_gate.held(self.log), 'A run that got its prompt waits for nothing')
        return connector_gate.last_note(self.log), seen

    def test_a_held_run_keeps_its_prompt_until_the_required_server_connects(self):
        notion, figma = connector('claude.ai Notion', 'connected'), connector('claude.ai Figma', 'connected')
        report, seen = self.held_gate([[[notion]], [[notion]], [[notion, figma]]])
        self.assertEqual(seen[0]['missing'], [{'name': 'Figma', 'reason': 'not set up in Claude Code'}])
        self.assertEqual((report['launches'], report['connected']), (3, ['claude.ai Notion', 'claude.ai Figma']))
        self.assertNotIn('startedWithout', report)
        self.assertEqual((self.state / 'prompt.txt').read_text(), 'Fix it.')

    def test_a_server_the_person_added_meets_the_requirement_without_the_connector_list(self):
        figma = {'name': 'figma', 'status': 'connected', 'scope': 'user'}
        report, seen = self.held_gate([[[{**figma, 'status': 'pending'}], [figma]]])
        self.assertEqual(seen, [])
        self.assertEqual(report['launches'], 1)
        self.assertEqual(json.loads((self.state / 'settings-0.json').read_text()), {'permissions': {'allow': ['mcp__figma']}})

    def test_a_replacement_launch_starts_without_the_servers_of_the_one_before(self):
        env = {**self.env, 'FAKE_CLAUDE_SCENARIO': json.dumps({'launches': [[[]]]})}
        gate = connector_gate.Gate([str(self.cli)], cwd=str(self.root), env=env, log_path=self.log, required=('Figma',), hold=True)
        gate.servers = [{'name': 'figma', 'status': 'connected', 'scope': 'user'}]
        self.assertEqual(gate.missing([]), [])
        process = gate.spawn()
        self.addCleanup(gate.stop, process)
        self.assertEqual([entry['name'] for entry in gate.missing([])], ['Figma'])

    def test_start_anyway_sends_the_prompt_and_records_what_was_missing(self):
        report, seen = self.held_gate([[[connector('claude.ai Figma', 'needs-auth')]]], answer='start', pauses=(30,))
        self.assertEqual(seen[0]['missing'], [{'name': 'Figma', 'reason': 'needs you to sign in'}])
        self.assertEqual((report['launches'], report['startedWithout']), (1, seen[0]['missing']))

    def test_retry_checks_again_without_waiting_for_the_next_check(self):
        figma = connector('claude.ai Figma', 'connected')
        report, seen = self.held_gate([[[connector('claude.ai Notion', 'connected')]], [[figma]]], answer='retry', pauses=(30,))
        self.assertEqual([bool(entry.get('checking')) for entry in seen], [False, True])
        self.assertEqual(report['launches'], 2)

    def test_without_a_required_server_a_held_run_waits_for_the_connector_list(self):
        self.seen.write_text('{}')
        report, seen = self.held_gate([[[]], [[]], [[]], [[connector('claude.ai Notion', 'connected')]]], required=())
        self.assertEqual(seen[0]['missing'][0]['name'], 'claude.ai connectors')
        self.assertEqual((report['launches'], report['listMissing']), (4, False))

    def test_the_connector_list_failure_is_told_in_the_cli_s_words(self):
        gate = connector_gate.Gate(['claude'], cwd=str(self.root), env=self.env, log_path=self.log, hold=True)
        self.assertEqual(gate.command[1:4], ['--debug=claudeai-mcp', '--debug-file', f'{self.log}.connectors'])
        gate.debug_path.write_text('2026 [DEBUG] [claudeai-mcp] Transient fetch error (ECONNREFUSED), retrying in 500ms (attempt 1/3)\n'
                                   '2026 [DEBUG] [claudeai-mcp] Fetch failed (ECONNREFUSED) after 3 attempt(s)\n')
        self.assertEqual(gate.list_failure(), 'the claude.ai connector list did not load: Fetch failed (ECONNREFUSED) after 3 attempt(s)')

    def test_tool_rule_matches_the_cli_tool_prefix(self):
        self.assertEqual(connector_gate.tool_rule('claude.ai Claude Docs'), 'mcp__claude_ai_Claude_Docs')
        self.assertEqual(connector_gate.tool_rule('claude.ai Google Drive (2)'), 'mcp__claude_ai_Google_Drive__2_')


if __name__ == '__main__':
    unittest.main()
