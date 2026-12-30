"""Hold a headless Claude agent's prompt until its claude.ai connectors settle, so it works with the access a desktop session has.

`claude --print` loads claude.ai connectors in the background. Their list comes from one request that gives up after about
12 seconds, and each connector then gets 30 seconds to connect, so an agent that starts at once can run its whole task
without them. The gate starts the CLI with stream-json input, which waits for its first message, and asks it for
`mcp_status` until the connectors settle. It reconnects the ones that failed, relaunches the CLI when the list never
arrived, allows the connected connectors' tools for agents that run with an allow list, and only then sends the prompt.
The agent's stdout goes straight to its log file; control answers are read back from that log.

A caller with a page can ask the gate to hold instead: while a required server, or the whole connector list, is missing,
it keeps the prompt, says what it waits for in a file, and checks again until the server connects or the person starts
the run without it.

Run as a script, it is the agent's parent for its whole run, so a caller that must outlive it, such as the inbox server,
starts this detached and tracks one PID that never changes, even when the gate relaunches the CLI."""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
import uuid

CONNECTOR_SCOPE = 'claudeai'
# The CLI answers mcp_status once it has started; its connector list then takes up to about 12 seconds.
LIST_WAIT = 20
STARTUP_WAIT = 60
SETTLE_WAIT = 75
RECONNECT_WAIT = 45
ANSWER_WAIT = 10
POLL = 1
INTERRUPT_POLL = 2
RELAUNCH_PAUSES = (10, 30)
# A held run checks again after each of these pauses, then keeps to the last one.
HOLD_PAUSES = (60, 120, 300)
CONNECTOR_PREFIX = 'claude.ai '
LIST_FAILURE = re.compile(r'\[claudeai-mcp\] ((?:Fetch failed|Disabled|No access token|Missing).*)')
HOLD_ANSWERS = ('retry', 'start')


def stream_command(command):
    return [*command, '--input-format', 'stream-json']


def tool_rule(name):
    """The permission rule that allows every tool of an MCP server, spelled the way the CLI names those tools."""
    return 'mcp__' + re.sub(r'[^A-Za-z0-9_-]', '_', name)


def user_message(prompt):
    return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': prompt}}) + '\n'


def hold_files(log_path):
    """Where a held run says what it waits for, and where the person's answer to it goes."""
    return Path(f'{log_path}.waiting'), Path(f'{log_path}.answer')


def write_whole(path, text):
    """A reader sees the old file or the new one, never half of one."""
    partial = Path(f'{path}.partial')
    partial.write_text(text)
    partial.replace(path)


def answer_hold(log_path, answer):
    if answer not in HOLD_ANSWERS:
        raise ValueError(f'Unknown answer {answer}')
    write_whole(hold_files(log_path)[1], answer)


def held(log_path):
    """What a held run waits for, or None when it isn't held."""
    try:
        return json.loads(hold_files(log_path)[0].read_text())
    except (OSError, ValueError):
        return None


def cli_config(env):
    directory = env.get('CLAUDE_CONFIG_DIR')
    return Path(directory) / '.claude.json' if directory else Path(env.get('HOME') or Path.home()) / '.claude.json'


class Gate:
    """One agent launch. An account without claude.ai connectors waits once for their list instead of relaunching for
    it. The CLI's global config names the connectors that ever connected; `seen_path` remembers the ones the gate saw,
    for a config that doesn't."""

    def __init__(self, command, *, cwd, env, log_path, seen_path=None, wanted=None, start_new_session=False, clock=time,
                 required=(), hold=False):
        """`wanted()` returning false (a withdrawn approval) stops the agent before a relaunch or the prompt.
        `required` names servers the run needs, each as a claude.ai connector or one the person added to the CLI. With
        `hold` the prompt waits for them, or for the connector list when none is named."""
        self.required, self.hold = tuple(required), hold
        self.debug_path = Path(f'{log_path}.connectors') if hold else None
        debug = ['--debug=claudeai-mcp', '--debug-file', str(self.debug_path)] if self.debug_path else []
        self.command, self.cwd, self.env = stream_command([*command, *debug]), cwd, env
        self.servers = []
        self.log_path, self.seen_path = Path(log_path), Path(seen_path) if seen_path else None
        self.wanted = wanted
        self.start_new_session = start_new_session
        self.clock = clock
        self.offset = 0
        self.pending = ''
        self.answers = {}
        self.report = None

    def spawn(self):
        """Appends to the log, so a relaunch keeps what the earlier attempt wrote and the gate can add its own note."""
        with open(self.log_path, 'a') as log:
            self.offset = log.tell()
            self.pending = ''
            self.servers = []
            if self.debug_path:
                self.debug_path.unlink(missing_ok=True)
            return subprocess.Popen(self.command, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE, stdout=log,
                                    stderr=subprocess.STDOUT, text=True, start_new_session=self.start_new_session)

    def stop(self, process):
        if process.poll() is None:
            try:
                if self.start_new_session:
                    os.killpg(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
                process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                process.kill()
                process.wait()
        try:
            process.stdin.close()
        except OSError:
            pass

    def stop_turn(self, process):
        """End a working agent with every command it started, which a resumed turn would otherwise overlap. Detached work,
        such as a merge execution, has left its process tree and goes on."""
        started = process_tree(process.pid)
        self.stop(process)
        for number, patience in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
            deadline = time.monotonic() + patience
            left = running_still(started)
            for pid in left:
                try:
                    os.kill(pid, number)
                except OSError:
                    pass
            while left and time.monotonic() < deadline:
                time.sleep(.1)
                left = running_still(started)
            if not left:
                return

    def read_answers(self):
        try:
            with open(self.log_path) as log:
                log.seek(self.offset)
                chunk = log.read()
                self.offset = log.tell()
        except OSError:
            return
        lines = (self.pending + chunk).split('\n')
        self.pending = lines.pop()
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get('type') == 'control_response':
                response = event.get('response') or {}
                self.answers[response.get('request_id')] = response

    def send(self, process, body):
        request_id = uuid.uuid4().hex
        try:
            process.stdin.write(json.dumps({'type': 'control_request', 'request_id': request_id, 'request': body}) + '\n')
            process.stdin.flush()
        except OSError:
            pass  # An agent that exited answers nothing; collect notices it has ended.
        return request_id

    def collect(self, process, request_ids, wait):
        deadline = self.clock.monotonic() + wait
        while True:
            self.read_answers()
            if all(request_id in self.answers for request_id in request_ids) or process.poll() is not None:
                break
            if self.clock.monotonic() >= deadline:
                break
            self.clock.sleep(.1)
        return [self.answers.pop(request_id, None) for request_id in request_ids]

    def request(self, process, body, wait=ANSWER_WAIT):
        [answer] = self.collect(process, [self.send(process, body)], wait)
        return answer if answer and answer.get('subtype') == 'success' else None

    def connectors(self, process):
        """The claude.ai connectors and their status, or None while the CLI can't answer."""
        answer = self.request(process, {'subtype': 'mcp_status'})
        if answer is None:
            return None
        servers = (answer.get('response') or {}).get('mcpServers') or []
        self.servers = [server for server in servers if isinstance(server, dict)]
        return [server for server in self.servers if server.get('scope') == CONNECTOR_SCOPE]

    def named(self, name):
        """The server a required name means: one the person added under that name, or the claude.ai connector. A
        connected one wins when both are listed."""
        names = (name.casefold(), (CONNECTOR_PREFIX + name).casefold())
        matches = [server for server in self.servers if str(server.get('name', '')).casefold() in names]
        return next((server for server in matches if server.get('status') == 'connected'), matches[0] if matches else None)

    def required_pending(self):
        return any((self.named(name) or {}).get('status') == 'pending' for name in self.required)

    def missing(self, connectors):
        """What a held run waits for, each with the reason it isn't there."""
        if not self.required:
            return [] if connectors or not self.expects_connectors() else [{'name': 'claude.ai connectors', 'reason': self.list_failure()}]
        found = [(name, self.named(name)) for name in self.required]
        return [{'name': name, 'reason': self.reason(server, connectors)} for name, server in found
                if not server or server.get('status') != 'connected']

    def reason(self, server, connectors):
        if server:
            status = 'needs you to sign in' if server.get('status') == 'needs-auth' else str(server.get('status'))
            return f"{status}: {server['error']}" if server.get('error') else status
        return 'not set up in Claude Code' if connectors else self.list_failure()

    def list_failure(self):
        """Why the CLI has no connector list, in its own words."""
        try:
            failures = LIST_FAILURE.findall(self.debug_path.read_text(errors='replace')) if self.debug_path else []
        except OSError:
            failures = []
        return f'the claude.ai connector list did not load: {failures[-1]}' if failures else 'the claude.ai connector list did not load'

    def settle(self, process):
        """The connectors once none is pending, [] when the list never arrived, or None when the process ended."""
        started = self.clock.monotonic()
        answered = None
        while True:
            if process.poll() is not None:
                return None
            connectors = self.connectors(process)
            now = self.clock.monotonic()
            if connectors is None:
                if now - started > STARTUP_WAIT:
                    return []
            else:
                answered = answered or now
                if connectors and all(server.get('status') != 'pending' for server in connectors) and not self.required_pending():
                    return connectors
                if not connectors and now - answered > LIST_WAIT:
                    return []
                if connectors and now - answered > SETTLE_WAIT:
                    return connectors
            self.clock.sleep(POLL)

    def reconnect(self, process, connectors):
        required = [server for name in self.required if (server := self.named(name)) and server not in connectors]
        failed = [server['name'] for server in [*connectors, *required] if server.get('status') == 'failed']
        if not failed:
            return connectors
        self.collect(process, [self.send(process, {'subtype': 'mcp_reconnect', 'serverName': name}) for name in failed],
                     RECONNECT_WAIT)
        return self.connectors(process) or connectors

    def expects_connectors(self):
        if self.seen_path and self.seen_path.exists():
            return True
        try:
            return bool(json.loads(cli_config(self.env).read_text()).get('claudeAiMcpEverConnected'))
        except (OSError, ValueError, AttributeError):
            return False

    def remember_connectors(self):
        if self.seen_path and not self.seen_path.exists():
            self.seen_path.parent.mkdir(parents=True, exist_ok=True)
            self.seen_path.write_text(json.dumps({'claudeAiConnectors': True}) + '\n')

    def note(self, report):
        self.report = report
        with open(self.log_path, 'a') as log:
            log.write(json.dumps({'type': 'system', 'subtype': 'connector_gate', **report}) + '\n')

    def still_wanted(self, process):
        if self.wanted is None or self.wanted():
            return True
        self.stop(process)
        return False

    def allow(self, process, connected):
        """Agents with an allow list can call the connected connectors' tools only after this; False when the CLI
        never accepted the rules, so the log says why those tools were denied."""
        settings = {'subtype': 'apply_flag_settings', 'settings': {'permissions': {'allow': [tool_rule(name) for name in connected]}}}
        return any(self.request(process, settings) is not None for _ in range(2))

    def wait_for_answer(self, process, missing, since, pause):
        """Says what the run waits for until it's time to check again or the person answers; None when the time is up."""
        waiting, answer = hold_files(self.log_path)
        write_whole(waiting, json.dumps({'missing': missing, 'since': since, 'nextCheck': time.time() + pause}))
        deadline = self.clock.monotonic() + pause
        while self.clock.monotonic() < deadline and process.poll() is None:
            if (choice := self.take_answer(answer)):
                return choice
            self.clock.sleep(POLL)
        return self.take_answer(answer)

    def take_answer(self, path):
        try:
            choice = path.read_text().strip()
        except OSError:
            return None
        path.unlink(missing_ok=True)
        return choice if choice in HOLD_ANSWERS else None

    def hold_until_ready(self, process, connectors, relaunch):
        """Keeps the prompt until nothing is missing or the person starts without it. Returns the process to use, its
        connectors, the launches it took and what was still missing; the process is None when the run must not go on."""
        waiting, answer = hold_files(self.log_path)
        since, launches = time.time(), 0
        try:
            while connectors is not None and (missing := self.missing(connectors)):
                choice = self.wait_for_answer(process, missing, since, HOLD_PAUSES[min(launches, len(HOLD_PAUSES) - 1)])
                if choice == 'start' and process.poll() is None:
                    return process, connectors, launches, missing
                write_whole(waiting, json.dumps({'missing': missing, 'since': since, 'checking': True}))
                if not self.still_wanted(process):
                    return None, [], launches, missing
                replacement = relaunch(process)
                self.stop(process)
                if replacement is None:
                    return None, [], launches, missing
                process, launches = replacement, launches + 1
                connectors = self.settle(process)
                if connectors is not None:
                    connectors = self.reconnect(process, connectors)
                if connectors is not None and 'start' in (choice, self.take_answer(answer)):
                    return process, connectors, launches, self.missing(connectors)
            return process, connectors, launches, []
        finally:
            waiting.unlink(missing_ok=True)
            answer.unlink(missing_ok=True)

    def run(self, process, prompt, relaunch):
        """Sends the prompt once the connectors settle and returns the process that got it, or None when the run is no
        longer wanted or `relaunch` gave none back. `relaunch(old)` starts the replacement with `spawn` and returns it;
        the gate stops the old process afterwards. When the list never arrives after the last launch, the prompt still
        goes in: the agent then works, and reports what it couldn't reach, as a desktop session without them would."""
        launches = 1
        while True:
            connectors = self.settle(process)
            if connectors is None:
                return process
            if connectors or launches > len(RELAUNCH_PAUSES) or not self.expects_connectors():
                break
            self.clock.sleep(RELAUNCH_PAUSES[launches - 1])
            if not self.still_wanted(process):
                return None
            replacement = relaunch(process)
            self.stop(process)
            if replacement is None:
                return None
            process, launches = replacement, launches + 1
        connectors = self.reconnect(process, connectors)
        missing = []
        if self.hold:
            process, connectors, extra, missing = self.hold_until_ready(process, connectors, relaunch)
            launches += extra
            if process is None or connectors is None:
                return process
        connected = [server['name'] for server in connectors if server.get('status') == 'connected']
        if connectors:
            self.remember_connectors()
        added = [server['name'] for name in self.required if (server := self.named(name)) and server.get('status') == 'connected'
                 and server.get('scope') != CONNECTOR_SCOPE]
        allowed = self.allow(process, [*connected, *added]) if connected or added else True
        if not self.still_wanted(process):
            return None
        self.note({'launches': launches, 'connected': connected,
                   'unavailable': [server['name'] for server in connectors if server.get('status') != 'connected'],
                   'listMissing': not connectors and self.expects_connectors(), 'allowed': allowed,
                   **({'startedWithout': missing} if missing else {})})
        try:
            process.stdin.write(user_message(prompt))
            process.stdin.close()
        except OSError:
            pass
        return process


def processes():
    """The parent and start time of every process."""
    listing = subprocess.run(['ps', '-axo', 'pid=,ppid=,lstart='], capture_output=True, text=True).stdout
    rows = (line.split(None, 2) for line in listing.splitlines())
    return {int(pid): (int(parent), started.strip()) for pid, parent, started in rows}


def process_tree(root):
    """The processes below root with their start times, which tell them from later ones that reuse a PID."""
    known, found, level = processes(), {}, {root}
    while level:
        level = {pid for pid, (parent, _) in known.items() if parent in level and pid not in found}
        found.update({pid: known[pid][1] for pid in level})
    return found


def running_still(started):
    if not started:
        return []
    known = processes()
    return [pid for pid, time_started in started.items() if pid in known and known[pid][1] == time_started]


def run_to_end(command, *, cwd, env, prompt, log_path, seen_path=None, wanted=None, fresh_log=True,
               required=(), hold=False, interrupt=None):
    """A gated run the caller waits for: the agent's exit status, or None when it was stopped as no longer wanted.
    `interrupt()` turning true while the agent works ends its turn; the conversation can be resumed."""
    if fresh_log:
        Path(log_path).write_text('')
    gate = Gate(command, cwd=cwd, env=env, log_path=log_path, seen_path=seen_path, wanted=wanted,
                required=required, hold=hold)
    process = gate.run(gate.spawn(), prompt, lambda old: gate.spawn())
    while process and interrupt:
        try:
            return process.wait(timeout=INTERRUPT_POLL)
        except subprocess.TimeoutExpired:
            if interrupt():
                gate.stop_turn(process)
    return None if process is None else process.wait()


def last_note(log_path):
    """The gate's report in an agent log, or None when it wrote none."""
    note = None
    try:
        with open(log_path) as log:
            for line in log:
                if '"connector_gate"' in line:
                    try:
                        note = json.loads(line)
                    except ValueError:
                        pass
    except OSError:
        return None
    return note


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run a headless Claude command once its claude.ai connectors settle.')
    parser.add_argument('--log', required=True, help='The agent log, which the caller created and this appends to')
    parser.add_argument('--prompt-file', required=True)
    parser.add_argument('--seen', help='Marker file remembering that this account has claude.ai connectors')
    parser.add_argument('--hold', action='store_true', help='Keep the prompt while something it needs is missing')
    parser.add_argument('--require', action='append', default=[], metavar='NAME',
                        help='A server the run needs, such as Figma; with none, --hold waits for the connector list')
    parser.add_argument('command', nargs=argparse.REMAINDER, help='The claude command, after --')
    arguments = parser.parse_args(argv)
    command = arguments.command[1:] if arguments.command[:1] == ['--'] else arguments.command
    if not command:
        parser.error('a claude command is required after --')
    returncode = run_to_end(command, cwd=os.getcwd(), env=dict(os.environ), prompt=Path(arguments.prompt_file).read_text(),
                            log_path=arguments.log, seen_path=arguments.seen, fresh_log=False,
                            required=arguments.require, hold=arguments.hold)
    return 1 if returncode is None else returncode


if __name__ == '__main__':
    raise SystemExit(main())
