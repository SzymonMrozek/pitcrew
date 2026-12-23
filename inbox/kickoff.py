"""Starting work. A gate decides whether a ready item may start without the person. A start opens an agent session in the
repository's main checkout, as the person would open one; the agent sets up its own worktree the way the repository's
instructions say and writes a plan, and only the person's approval lets it implement. The person may instead start an
item straight into implementing, and may message its session whenever no run is going. Nothing here merges."""
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

import session as session_view
from store import (ACTIVE_KICKOFF, FIRST_PLAN_SECTIONS, PLAN_SECTIONS, claim_comments, comment_notes, log, now, parse_time,
                   release_comments, slug, take_comments)
from triage import CLAUDE_ACCESS, agent_cli, clean_env, source_text

# local-review runs the same agents for reviews and merges and owns the gate. Loading it by path keeps local-review's
# server.py from shadowing this tool's.
CONNECTOR_GATE = Path(__file__).resolve().parent.parent / 'local-review' / 'connector_gate.py'


def load_connector_gate():
    spec = importlib.util.spec_from_file_location('connector_gate', CONNECTOR_GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


connector_gate = load_connector_gate()

BAD_PRESSURE = ('critical',)
BAD_THERMAL = ('serious', 'critical')


def git(repo, *args, timeout=30):
    result = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise ValueError(result.stderr.strip() or f'git {args[0]} failed')
    return result.stdout


def worktrees(repo):
    entries, current = [], {}
    for line in git(repo, 'worktree', 'list', '--porcelain').splitlines() + ['']:
        if not line:
            if current:
                entries.append(current)
            current = {}
        elif line.startswith('worktree '):
            current['path'] = line[len('worktree '):]
        elif line.startswith('branch '):
            current['branch'] = line[len('branch refs/heads/'):]
    return entries


def changed_paths(path, target):
    """What a worktree changes: committed since it left the target, plus anything uncommitted."""
    try:
        base = git(path, 'merge-base', 'HEAD', target).strip()
        committed = git(path, 'diff', '--name-only', base, 'HEAD').split('\n')
        pending = [line[3:].split(' -> ')[-1] for line in git(path, 'status', '--porcelain').splitlines()]
    except (ValueError, OSError, subprocess.SubprocessError):
        return []
    return sorted({path for path in committed + pending if path})


def main_checkout(repo):
    return Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()).parent


def open_work(repo, target):
    """Every linked worktree except the main checkout, with the files it changes."""
    main = str(main_checkout(repo))
    return [{**entry, 'paths': changed_paths(entry['path'], target)}
            for entry in worktrees(repo) if entry['path'] != main and Path(entry['path']).is_dir()]


def overlapping(paths, work):
    """Folders in triage's paths match every file under them, so a module named by its folder still counts."""
    wanted = [path.strip('/').split(':')[0] for path in paths if path.strip('/')]
    hits = []
    for entry in work:
        same = [p for p in entry['paths'] if any(p == w or p.startswith(w + '/') or w.startswith(p + '/') for w in wanted)]
        if same:
            hits.append(f"{entry.get('branch') or entry['path']} ({', '.join(same[:3])})")
    return hits


def broker_status(path, runner=subprocess.run):
    try:
        result = runner([os.path.expanduser(path), 'status', '--json'], capture_output=True, text=True, timeout=5)
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def host_check(status, min_idle):
    if status is None:
        return False, 'resource-broker is not answering'
    idle = float(status.get('idleCores') or 0)
    problems = []
    if status.get('pressure') in BAD_PRESSURE or status.get('swapping'):
        problems.append(f"memory pressure {status.get('pressure')}{', swapping' if status.get('swapping') else ''}")
    if status.get('thermal') in BAD_THERMAL:
        problems.append(f"thermal {status.get('thermal')}")
    if status.get('queue'):
        problems.append(f"{len(status['queue'])} build(s) waiting")
    if idle < min_idle:
        problems.append(f'{idle:.1f} idle cores, needs {min_idle:g}')
    return not problems, '; '.join(problems) or f'{idle:.1f} idle cores, pressure {status.get("pressure")}'


def started_today(items):
    today = datetime.now().astimezone().date()
    return sum(1 for item in items if (item.get('kickoff') or {}).get('auto')
               and (parse_time(item['kickoff'].get('startedAt', '')) or datetime.min).astimezone().date() == today)


def gate(item, items, settings, config, host, work):
    """Each check names what it looked at, so the page can say exactly why an item didn't start on its own.
    work is None when the worktrees couldn't be listed: then nothing is known to be free, so both checks on it fail."""
    triage = item.get('triage') or {}
    score = (item.get('score') or {}).get('value')
    running = sum(1 for other in items if other.get('state') in ACTIVE_KICKOFF)
    listed = {entry.get('branch') for entry in work or []}
    creating = sum(1 for other in items if other.get('state') in ACTIVE_KICKOFF and (other.get('kickoff') or {}).get('branch') not in listed)
    hits = overlapping(triage.get('paths', []), work or [])
    worktrees = None if work is None else len(work) + creating
    checks = [
        ('Automatic start is on', bool(settings.get('auto')), 'on' if settings.get('auto') else 'off'),
        ('Triaged with no open questions', item.get('state') == 'ready' and not triage.get('questions'),
         f"{len(triage.get('questions', []))} open question(s)" if triage.get('questions') else item.get('state')),
        (f"Score at least {config['threshold']:.0%}", score is not None and score >= config['threshold'],
         'no score' if score is None else f'{score:.0%}'),
        work_left(triage),
        ('Inbox tasks running', running < config['max-running'], f"{running} of {config['max-running']}"),
        ('Automatic starts today', started_today(items) < config['max-per-day'], f"{started_today(items)} of {config['max-per-day']}"),
        ('Open worktrees', worktrees is not None and worktrees < config['max-worktrees'],
         "couldn't list worktrees" if worktrees is None else f"{worktrees} of {config['max-worktrees']}"),
        ('Host has room', *host_check(host, config['min-idle-cores'])),
        ('No open work touches the same files', work is not None and not hits,
         "couldn't list worktrees" if work is None else '; '.join(hits[:3]) or 'none'),
    ]
    return [{'check': name, 'ok': bool(ok), 'detail': str(detail)} for name, ok, detail in checks]


def work_left(triage):
    """Research that lists subtasks says what's left; an older answer only had duplicates, which then meant all of it."""
    if 'subtasks' in triage:
        return ('Work left to do', bool(triage['subtasks']), f"{len(triage['subtasks'])} subtask(s)")
    return ('No duplicate found', not triage.get('duplicates'), '; '.join(d['ref'] for d in triage.get('duplicates', [])) or 'none')


def brief(item):
    triage = item.get('triage') or {}
    answers = ''.join(f'\n- {a["question"]} → {a["answer"]}' for a in item.get('answers', []))
    steps = ''.join(f'\n{n}. {s["text"]}' + (f' ({s["path"]})' if s.get('path') else '') for n, s in enumerate(triage.get('steps', []), 1))
    evidence = ''.join(f'\n- {e["text"]} ({e["ref"]})' for e in triage.get('evidence', []))
    return (f"{source_text(item)}\n\nTriage summary: {triage.get('summary', '')}\nWhy it's worth doing: "
            f"{'; '.join(triage.get('reasons', []))}\nSuggested approach: {triage.get('approach', '')}{steps}\n"
            + (f"Scope: {triage['subtasks'][0]['goal']}\n" if len(triage.get('subtasks') or []) == 1 else '')
            + f"Likely files: {', '.join(triage.get('paths', []))}\nEvidence:{evidence or ' none'}"
            + (f'\nThe person answered:{answers}' if answers else ''))


def attachments_note(folder):
    return (f'Documents you make for the person rather than for the build, such as an API contract, a design note or a '
            f'diagram, go in {folder} as Markdown, images or PDFs. Keep each one current there as the work changes: the '
            f'inbox shows that folder on the task.')


def plan_prompt(item, branch, comments=(), folder=''):
    notes = comment_notes(comments)
    notes = f'\n\nThe person also commented; take these into account:{notes}' if notes else ''
    return f"""You're starting work on an inbox task in this repository. Set up a worktree for it the way the repository's
instructions say, on branch {branch}; if a worktree for that branch already exists, use it. If setting it up fails, fix
what's in the way as you would in any session, and say so in your plan. This turn is otherwise for planning only: read
the code and the repository's instructions, then write the plan. Don't change any other file and don't start the
repository's review or validation workflow yet; the person reads your plan first. {attachments_note(folder)}

{brief(item)}{notes}

End your reply with the plan in Markdown, with these sections: Goal, Approach, Steps, Files, Tests, Risks, and Open
questions (only real blockers; write "None" when there are none)."""


def build_prompt(item, branch, comments=(), folder=''):
    """A start without a plan: the person chose to skip reading one, so the agent goes from the brief to the change."""
    notes = comment_notes(comments)
    notes = f'\n\nThe person also commented; take these into account:{notes}' if notes else ''
    return f"""You're starting work on an inbox task in this repository. Set up a worktree for it the way the repository's
instructions say, on branch {branch}; if a worktree for that branch already exists, use it. If setting it up fails, fix
what's in the way as you would in any session. The person chose to skip a separate plan: implement the task now in that
worktree, following the repository's instructions from the start, including its review, validation and demo steps.
Never merge. {attachments_note(folder)}

{brief(item)}{notes}

Finish with a short summary of what you changed and anything still open."""


def implement_prompt(branch, note, comments=()):
    extra = f' Their note: {note}' if note else ''
    notes = comment_notes(comments)
    extra += f' Apply their comments on the plan as you go:{notes}\n' if notes else ''
    return (f'The person approved your plan.{extra} Implement it now in your worktree on {branch}, following the '
            'repository\'s instructions from the start, including its review, validation and demo steps. Never merge. '
            'Finish with a short summary of what you changed and anything still open.')


def revise_prompt(text, comments=()):
    notes = comment_notes(comments)
    reply = (f'The person replied to your plan: {text}\n' if text else '') + (f'Their comments on the plan:{notes}\n' if notes else '')
    return (f'{reply}Revise the plan. You are still only planning: change no file. '
            'End with the full revised plan in the same sections.')


def session_command(cli, session, resume):
    """Planning and implementing run with the same access; the planning prompt is what keeps a plan from changing files.
    The prompt goes in on stdin, so no flag can take it for one of its own values."""
    command = [cli, '--print', '--output-format', 'stream-json', '--verbose', *CLAUDE_ACCESS]
    return command + (['--resume', session] if resume else ['--session-id', session])


def final_result(log_path):
    """The last result event in a stream-json log: the agent's final message, or None when it never finished."""
    result = None
    try:
        with open(log_path) as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'result':
                    result = event
    except OSError:
        return None
    return result


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def reaped(pid):
    """A server that restarted in place is still the parent of its runs, and a finished child looks alive until it's waited for."""
    try:
        return os.waitpid(int(pid), os.WNOHANG)[0] != 0
    except (OSError, TypeError, ValueError):
        return False


MESSAGE_STATES = ('plan-ready', 'in-review', 'failed')


def waited_state(item):
    """Where an item goes back to after answering a message. An answer only talks: a failed item stays failed with its
    error, since a question about it or an answer that failed doesn't make the work ready for review."""
    return (item.get('kickoff') or {}).pop('waiting', None) or 'failed'


def reply_text(prompt):
    return getattr(prompt, 'text', None)


class Cancelled(Exception):
    """The attempt was stopped or replaced while it was being prepared."""


def mark_failed(item, reason):
    item['state'] = 'failed'
    item.setdefault('kickoff', {})['error'] = reason[:2000]
    log(item, 'kickoff failed', reason)


def branch_exists(repo, branch):
    try:
        git(repo, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}')
        return True
    except (ValueError, subprocess.SubprocessError):
        return False


def merged(repo, branch, target):
    try:
        git(repo, 'merge-base', '--is-ancestor', f'refs/heads/{branch}', target)
        return True
    except (ValueError, subprocess.SubprocessError):
        return False


class Kickoff:
    def __init__(self, store, repo, config, target='main'):
        self.store, self.repo, self.config, self.target = store, Path(repo), config, target
        self.processes = {}
        self.inherited = set()

    def fields(self, item, branch=None):
        values = {'slug': slug(item['title'], 32), 'id': item['id'], 'short': item['id'][:6]}
        return {**values, 'branch': branch or self.config['branch'].format(**values)}

    def branch_for(self, item):
        return self.fields(item)['branch']

    def attachments_folder(self, item_id):
        folder = session_view.attachments_folder(self.store, item_id)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def checkouts(self):
        try:
            return [str(main_checkout(self.repo))] + [entry['path'] for entry in worktrees(self.repo)]
        except (ValueError, OSError, subprocess.SubprocessError):
            return [str(self.repo)]

    def session(self, item):
        return session_view.view(self.store, item, self.checkouts())

    def attachment(self, item, key):
        return session_view.attachment_file(self.store, item, key, self.checkouts())

    def worktree_of(self, branch):
        if not branch:
            return None
        try:
            return next((entry['path'] for entry in worktrees(self.repo) if entry.get('branch') == branch), None)
        except (ValueError, OSError, subprocess.SubprocessError):
            return None

    def launch(self, item_id, cwd, prompt, session, resume, implement, phase):
        """Each run gets its own log, so a run that ends without a result can't be read as an earlier run's result.
        Every run of a session starts in the same folder, the main checkout, since that's where its conversation lives."""
        cli = agent_cli(self.config.get('agent', 'claude'), self.config.get('cli'))
        run = f'{item_id}-{phase}-{uuid.uuid4().hex[:8]}'
        log_path, prompt_path = self.store.logs / f'{run}.log', self.store.logs / f'{run}.prompt'
        prompt_path.write_text(prompt)
        # The gate is the agent's parent for the whole run, so the PID recorded here survives its relaunches and a server
        # restart, and stopping the run's process group stops both.
        command = [sys.executable, str(CONNECTOR_GATE), '--log', str(log_path), '--prompt-file', str(prompt_path),
                   '--seen', str(self.store.root / 'claude-connectors.json'), '--hold',
                   *(part for name in self.config.get('require-connectors', []) for part in ('--require', name)), '--', *session_command(cli, session, resume)]
        log_path.write_text('')
        with open(log_path, 'a') as output:
            process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                       env=clean_env(), start_new_session=True)
        self.processes[item_id] = process
        return process.pid, str(log_path)

    def claim(self, item_id, auto=False, implement=False):
        """Marks the item first, so a second click or the next gate pass can't start it twice; prepare does the slow part.
        An automatic start always plans; only the person can start an item straight into implementing."""
        if self.config.get('agent', 'claude') != 'claude':
            raise ValueError('Kickoff supports the claude agent only')

        def claim(item):
            if item.get('state') == 'split' or len((item.get('triage') or {}).get('subtasks') or []) > 1:
                raise ValueError('Research split this item: start one of its subtasks instead')
            if item.get('state') not in ('ready', 'needs-you', 'covered', 'failed', 'elsewhere'):
                raise ValueError(f"Can't start an item that is {item.get('state')}")
            if (item.get('triage') or {}).get('status') != 'finished':
                raise ValueError('Triage has not finished')
            branch = self.branch_for(item)
            owner = next((other for other in self.store.items()
                          if other['id'] != item['id'] and (other.get('kickoff') or {}).get('branch') == branch), None)
            if owner:
                raise ValueError(f"{branch} belongs to another item: {owner['title']}")
            existing = self.worktree_of(branch)
            if existing and (item.get('kickoff') or {}).get('branch') != branch:
                raise ValueError(f'{branch} already has a worktree at {existing} that this item did not start')
            direct = implement and not auto
            item['state'] = 'implementing' if direct else 'planning'
            item['kickoff'] = {'branch': branch, 'auto': auto, 'startedAt': now(), 'phase': 'starting', 'session': str(uuid.uuid4()),
                               'replies': [], **({'direct': True} if direct else {})}
            log(item, 'started automatically' if auto else 'started without a plan' if direct else 'started', branch)

        return self.store.edit(item_id, claim)

    def prepare(self, item_id):
        item = self.store.get(item_id)
        session = item['kickoff']['session']
        direct = bool(item['kickoff'].get('direct'))

        def start(item):
            # Launching under the store lock means a Stop either finds the PID or finds no launch to make.
            if item.get('state') != ('implementing' if direct else 'planning') or item['kickoff'].get('session') != session:
                raise Cancelled
            comments = take_comments(item, FIRST_PLAN_SECTIONS, 'implementing agent' if direct else 'planning agent', 'launching')
            prompt = (build_prompt if direct else plan_prompt)(item, item['kickoff']['branch'], comments, folder)
            pid, log_path = self.launch(item_id, cwd, prompt, session, resume=False, implement=direct,
                                        phase='implement' if direct else 'plan')
            claim_comments(item, 'launching', log_path)
            item['kickoff'].update(cwd=cwd, pid=pid, log=log_path, phase=item['state'])
        try:
            cwd = str(main_checkout(self.repo))
            folder = self.attachments_folder(item_id)
            self.store.edit(item_id, start)
        except Cancelled:
            pass
        except Exception as error:  # noqa: BLE001 - a start that dies silently would leave the item planning forever
            self.fail(item_id, f'{type(error).__name__}: {error}', session=session)

    def resume(self, item_id, prompt, implement, phase=None):
        """prompt builds the message from the plan comments this run takes, which are marked sent only if it launches."""
        def claim(item):
            if item.get('state') != 'plan-ready':
                raise ValueError('There is no plan waiting for an answer')
            kickoff = item['kickoff']
            comments = take_comments(item, PLAN_SECTIONS, 'implementing agent' if implement else 'planning agent', 'launching')
            if not implement and not comments and not reply_text(prompt):
                raise ValueError('Write a reply or comment on the plan first')
            prompt_text = prompt(comments)
            # Sessions started before runs began in the main checkout live in their worktree.
            pid, log_path = self.launch(item_id, kickoff.get('cwd') or kickoff['worktree'], prompt_text, kickoff['session'], resume=True,
                                        implement=implement, phase=phase or ('implement' if implement else 'plan'))
            claim_comments(item, 'launching', log_path)
            item['state'] = 'implementing' if implement else 'planning'
            kickoff.update(phase=item['state'], pid=pid, log=log_path)
        self.store.edit(item_id, claim)

    def approve(self, item_id, note=''):
        branch = self.store.get(item_id)['kickoff']['branch']
        self.resume(item_id, lambda comments: implement_prompt(branch, note, comments), implement=True)
        self.store.edit(item_id, lambda item: log(item, 'plan approved', note))

    def reply(self, item_id, text):
        builder = lambda comments: revise_prompt(text, comments)  # noqa: E731
        builder.text = text
        self.resume(item_id, builder, implement=False, phase='revise')
        self.store.edit(item_id, lambda item: (item['kickoff']['replies'].append({'at': now(), 'text': text[:4000]}) if text else None,
                                               log(item, 'replied to plan', text or 'with comments')))

    def message(self, item_id, text):
        """Resumes the item's session with the person's own words, as typing into it would. Only while no run is going:
        the agent CLI takes one prompt per run. The item goes back to where it waited when the answer ends."""
        if not text:
            raise ValueError('Write a message first')

        def claim(item):
            kickoff = item.get('kickoff') or {}
            if item.get('state') not in MESSAGE_STATES:
                raise ValueError(f"Claude can't take a message while the item is {item.get('state')}")
            if not kickoff.get('session') or not kickoff.get('log'):
                raise ValueError('This item has no conversation to continue yet')
            pid, log_path = self.launch(item_id, kickoff.get('cwd') or kickoff['worktree'], text, kickoff['session'], resume=True,
                                        implement=False, phase='message')
            kickoff.update(waiting=item['state'], phase='replying', pid=pid, log=log_path)
            item['state'] = 'replying'
            log(item, 'messaged Claude', text)
        self.store.edit(item_id, claim)

    def stop(self, item_id):
        def change(item):
            (item.get('kickoff') or {}).pop('waitingFor', None)
            pid = (item.get('kickoff') or {}).get('pid')
            if item.get('state') in ACTIVE_KICKOFF:
                if alive(pid):
                    try:
                        os.killpg(int(pid), signal.SIGTERM)
                    except OSError:
                        pass
                release_comments(item, (item.get('kickoff') or {}).get('log'))
            if item.get('state') == 'replying':
                # Stopping an answer leaves the work where it was: the plan or the change it was about still waits.
                item['kickoff'].pop('pid', None)
                item['state'] = waited_state(item)
                log(item, 'answer stopped')
                return
            mark_failed(item, 'Stopped by the person')
        self.store.edit(item_id, change)

    def fail(self, item_id, reason, session=None):
        """With a session, only that attempt is failed: one already stopped or started again keeps its state."""
        def change(item):
            if session is None or (item.get('state') in ACTIVE_KICKOFF and (item.get('kickoff') or {}).get('session') == session):
                mark_failed(item, reason)
        self.store.edit(item_id, change)

    def running(self, item):
        process = self.processes.get(item['id'])
        if process is not None:
            if process.poll() is None:
                return True
            self.processes.pop(item['id'], None)
            return False
        # A run outlives a restarted server; its PID is all that's left to check.
        return not reaped(item['kickoff'].get('pid')) and alive(item['kickoff'].get('pid'))

    def connectors(self, item_id, answer, run):
        """The person's answer to the run they saw held, named by its log: check now, or go on without the connectors."""
        def change(item):
            kickoff = item.get('kickoff') or {}
            if item.get('state') not in ACTIVE_KICKOFF or kickoff.get('log') != run or not connector_gate.held(run):
                raise ValueError("This run isn't waiting for connectors any more")
            connector_gate.answer_hold(kickoff['log'], answer)
            if answer == 'start':
                kickoff.pop('waitingFor', None)
                log(item, 'started without connectors')
            else:
                kickoff['waitingFor'] = {**(kickoff.get('waitingFor') or {}), 'checking': True}
        self.store.edit(item_id, change)

    def note_hold(self, item):
        """Keeps the item's copy of what its run waits for, which is what the page shows."""
        finished = item['kickoff'].get('log')
        if connector_gate.hold_files(finished)[1].exists():
            return  # The gate hasn't read the person's answer yet, so what it says it waits for is out of date.
        waiting = connector_gate.held(finished)
        if waiting == item['kickoff'].get('waitingFor'):
            return

        def change(item):
            kickoff = item['kickoff']
            if item.get('state') not in ACTIVE_KICKOFF or kickoff.get('log') != finished:
                return
            if waiting and waiting.get('missing') != (kickoff.get('waitingFor') or {}).get('missing'):
                log(item, 'waiting for connectors', '; '.join(f"{entry['name']}: {entry['reason']}" for entry in waiting.get('missing', [])))
            if waiting:
                kickoff['waitingFor'] = waiting
            else:
                kickoff.pop('waitingFor', None)
        self.store.edit(item['id'], change)

    def inherit(self, items):
        """The runs an earlier server left. After a restart in place they are this process's children, to be waited for even
        when the person stops or dismisses their item."""
        self.inherited = {pid for item in items if (pid := (item.get('kickoff') or {}).get('pid'))}

    def reconcile(self, items):
        """Moves finished runs on: a plan waits for the person, an implementation waits in review, landed work is done."""
        self.inherited = {pid for pid in self.inherited if not reaped(pid) and alive(pid)}
        branches = None
        for item in items:
            kickoff = item.get('kickoff') or {}
            if item.get('state') in ACTIVE_KICKOFF and kickoff.get('pid') and not self.running(item):
                self.finish(item)
            elif item.get('state') in ACTIVE_KICKOFF and kickoff.get('pid'):
                self.note_hold(item)
            elif item.get('state') in ACTIVE_KICKOFF and not kickoff.get('pid') and self.stale(kickoff):
                self.fail(item['id'], 'The agent never started; the server may have stopped while starting it')
            elif item.get('state') == 'in-review':
                if branches is None:
                    branches = {entry.get('branch') for entry in worktrees(self.repo)}
                if kickoff.get('branch') not in branches and not Path(kickoff.get('worktree', '')).is_dir():
                    self.close_review(item['id'], kickoff['branch'])

    def close_review(self, item_id, branch):
        """Worktrunk deletes a branch when it merges it and keeps an unmerged one, so a branch that is gone or merged
        landed; a removed worktree whose branch is still unmerged was abandoned and waits for the person."""
        exists = branch_exists(self.repo, branch)
        landed = not exists or merged(self.repo, branch, self.target)

        def change(item):
            if item.get('state') != 'in-review':
                return
            if landed:
                item['state'] = 'done'
                item['decision'] = {'kind': 'done', 'at': now(), 'events': (item.get('signal') or {}).get('events')}
                log(item, 'done', f'merged into {self.target}' if exists else 'worktree and branch removed')
            else:
                mark_failed(item, f'The worktree was removed but {branch} is not merged into {self.target}. '
                                  f'Recreate it with git worktree add, or dismiss the item.')
        self.store.edit(item_id, change)

    def stale(self, kickoff):
        started = parse_time(kickoff.get('startedAt', ''))
        limit = 300
        return started is None or (datetime.now(started.tzinfo) - started).total_seconds() > limit

    def finish(self, item):
        finished = item['kickoff'].get('log', '')
        result = final_result(finished)
        gate = connector_gate.last_note(finished) or {}
        worktree = self.worktree_of(item['kickoff'].get('branch'))

        def change(item):
            kickoff = item['kickoff']
            # A Stop or a new run while the worktree was looked up owns the item now.
            if item.get('state') not in ACTIVE_KICKOFF or kickoff.get('log') != finished:
                return
            kickoff.pop('pid', None)
            kickoff.pop('waitingFor', None)
            if worktree:
                kickoff['worktree'] = worktree
            if gate.get('unavailable') or gate.get('listMissing'):
                log(item, 'claude.ai connectors unavailable', ', '.join(gate.get('unavailable') or []) or 'the connector list did not load')
            if item['state'] == 'replying':
                # An answer only adds to the conversation; the item waits where it did.
                item['state'] = waited_state(item)
                kickoff['phase'] = item['state']
                log(item, 'Claude answered' if result and not result.get('is_error') else 'answer failed',
                    '' if result and not result.get('is_error') else (result or {}).get('result') or 'The agent stopped without a result')
            elif not result or result.get('is_error'):
                release_comments(item, kickoff.get('log'))
                item['state'] = 'failed'
                kickoff['error'] = (result or {}).get('result') or 'The agent stopped without a result; see its log'
                log(item, 'agent failed', kickoff['error'])
            elif not worktree:
                # A plan is approved for a worktree, and review ends when it goes away: a run that left none can't go on.
                kickoff['plan' if item['state'] == 'planning' else 'summary'] = str(result.get('result') or '')[:40_000]
                item['state'] = 'failed'
                kickoff['error'] = f"The agent finished, but no worktree is on {kickoff.get('branch')}; see what it wrote"
                log(item, 'agent failed', kickoff['error'])
            elif item['state'] == 'planning':
                item['state'] = 'plan-ready'
                kickoff['phase'] = 'plan ready'
                kickoff['plan'] = str(result.get('result') or '')[:40_000]
                log(item, 'plan ready')
            else:
                item['state'] = 'in-review'
                kickoff['phase'] = 'in review'
                kickoff['summary'] = str(result.get('result') or '')[:20_000]
                log(item, 'implemented')
        self.store.edit(item['id'], change)
