"""Hold a headless Claude agent's prompt until its claude.ai connectors settle, so it works with the access a desktop session has.

`claude --print` loads claude.ai connectors in the background. Their list comes from one request that gives up after about
12 seconds, and each connector then gets 30 seconds to connect, so an agent that starts at once can run its whole task
without them. The gate starts the CLI with stream-json input, which waits for its first message, and asks it for
`mcp_status` until the connectors settle. It reconnects the ones that failed, relaunches the CLI when the list never
arrived, allows the connected connectors' tools for agents that run with an allow list, and only then sends the prompt.
The agent's stdout goes straight to its log file; control answers are read back from that log.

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
RELAUNCH_PAUSES = (10, 30)


def stream_command(command):
    return [*command, '--input-format', 'stream-json']


def tool_rule(name):
    """The permission rule that allows every tool of an MCP server, spelled the way the CLI names those tools."""
    return 'mcp__' + re.sub(r'[^A-Za-z0-9_-]', '_', name)


def user_message(prompt):
    return json.dumps({'type': 'user', 'message': {'role': 'user', 'content': prompt}}) + '\n'


def cli_config(env):
    directory = env.get('CLAUDE_CONFIG_DIR')
    return Path(directory) / '.claude.json' if directory else Path(env.get('HOME') or Path.home()) / '.claude.json'


class Gate:
    """One agent launch. An account without claude.ai connectors waits once for their list instead of relaunching for
    it. The CLI's global config names the connectors that ever connected; `seen_path` remembers the ones the gate saw,
    for a config that doesn't."""

    def __init__(self, command, *, cwd, env, log_path, seen_path=None, wanted=None, start_new_session=False, clock=time):
        """`wanted()` returning false (a withdrawn approval) stops the agent before a relaunch or the prompt."""
        self.command, self.cwd, self.env = stream_command(command), cwd, env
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
        return [server for server in servers if isinstance(server, dict) and server.get('scope') == CONNECTOR_SCOPE]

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
                if connectors and all(server.get('status') != 'pending' for server in connectors):
                    return connectors
                if not connectors and now - answered > LIST_WAIT:
                    return []
                if connectors and now - answered > SETTLE_WAIT:
                    return connectors
            self.clock.sleep(POLL)

    def reconnect(self, process, connectors):
        failed = [server['name'] for server in connectors if server.get('status') == 'failed']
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
        connected = [server['name'] for server in connectors if server.get('status') == 'connected']
        if connectors:
            self.remember_connectors()
        allowed = self.allow(process, connected) if connected else True
        if not self.still_wanted(process):
            return None
        self.note({'launches': launches, 'connected': connected,
                   'unavailable': [server['name'] for server in connectors if server.get('status') != 'connected'],
                   'listMissing': not connectors and self.expects_connectors(), 'allowed': allowed})
        try:
            process.stdin.write(user_message(prompt))
            process.stdin.close()
        except OSError:
            pass
        return process


def run_to_end(command, *, cwd, env, prompt, log_path, seen_path=None, wanted=None, fresh_log=True):
    """A gated run the caller waits for: the agent's exit status, or None when it was stopped as no longer wanted."""
    if fresh_log:
        Path(log_path).write_text('')
    gate = Gate(command, cwd=cwd, env=env, log_path=log_path, seen_path=seen_path, wanted=wanted)
    process = gate.run(gate.spawn(), prompt, lambda old: gate.spawn())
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
    parser.add_argument('command', nargs=argparse.REMAINDER, help='The claude command, after --')
    arguments = parser.parse_args(argv)
    command = arguments.command[1:] if arguments.command[:1] == ['--'] else arguments.command
    if not command:
        parser.error('a claude command is required after --')
    returncode = run_to_end(command, cwd=os.getcwd(), env=dict(os.environ), prompt=Path(arguments.prompt_file).read_text(),
                            log_path=arguments.log, seen_path=arguments.seen, fresh_log=False)
    return 1 if returncode is None else returncode


if __name__ == '__main__':
    raise SystemExit(main())
