#!/usr/bin/env python3
"""Deliver a saved approval or review to its originating agent; never run Git commands here."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import threading

import connector_gate
from server import (AGENT_LABELS, ANTIGRAVITY_DATA_DIR, ORIGIN_PROVIDERS, RESTART_PAUSE_PROMPT, clean_env, delivery_prompt, env_prefix,
                    command_left_running, epoch_ms, process_alive, queue_slot, read_json, restart_resume_prompt, settle_interrupted_merge,
                    start_preparing, stopped_prompt, update_restart_entry, write_json)

CLAUDE_TOOLS = ('Read', 'Glob', 'Grep', 'Edit', 'Write', 'Bash')
# These conversations take the message and reply on their own; delivery confirms receipt, not the reply.
QUEUED_PROVIDERS = ('codex', 'antigravity')
# How often a conversation is told that its merge stopped, once per attempt, before the approval needs attention.
STOP_NOTICES = 5
# An agent that did something since the stop may be fixing it without having asked for the request; it gets this much longer.
BUSY_PATIENCE = 6


def agent_cli(origin):
    provider = origin.get('provider')
    if provider not in ORIGIN_PROVIDERS:
        raise ValueError('No recognized originating agent. Start review from Codex, Claude or Antigravity.')
    label = AGENT_LABELS[provider]
    if provider == 'antigravity':
        shim = Path(origin.get('dataDir') or ANTIGRAVITY_DATA_DIR) / 'bin' / 'agentapi'
        cli = origin.get('cli') or shutil.which('agentapi') or (str(shim) if os.access(shim, os.X_OK) else None)
    else:
        cli = origin.get('cli') or (os.environ.get('CODEX_CLI_PATH') if provider == 'codex' else None) or shutil.which(provider)
    if not cli:
        raise ValueError(f'{label} CLI is unavailable. Copy the saved request into your agent chat.')
    return provider, label, cli


def run_agent(provider, command, *, cwd, env, log_path, prompt, wanted=None, interrupt=None, fresh_log=True):
    """`prompt` is what the agent reads on stdin. Claude gets it as its first message once its claude.ai connectors
    settle, unless `wanted()` turned false meanwhile, and works until it finishes or `interrupt()` turns true; see
    connector_gate."""
    if provider == 'claude':
        return connector_gate.run_to_end(command, cwd=cwd, env=env, prompt=prompt, log_path=log_path,
                                         seen_path=Path(log_path).parent / 'claude-connectors.json', wanted=wanted,
                                         interrupt=interrupt, fresh_log=fresh_log)
    with Path(log_path).open('w' if fresh_log else 'a') as log:
        return subprocess.run(command, cwd=cwd, input=prompt, stdout=log, stderr=subprocess.STDOUT, text=True, env=env).returncode


def agentapi(cli, *args):
    """Antigravity hands commands its server executable, which runs agentapi as a subcommand, or the agentapi shim."""
    return [cli, *args] if Path(cli).name == 'agentapi' else [cli, 'agentapi', *args]


def conversation_env(origin):
    """The environment that reaches the originating conversation: Antigravity's agentapi needs the running app's hub."""
    env = clean_env()
    if origin.get('provider') != 'antigravity':
        return env
    # The hub's port and token change with every launch, so a saved or inherited value can be stale.
    daemon = Path(origin.get('dataDir') or ANTIGRAVITY_DATA_DIR) / 'daemon'
    try:
        hubs = sorted(daemon.glob('hub_*.json'), key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        hubs = []
    for path in hubs:
        try:
            hub = read_json(path, None)
        except (OSError, ValueError):
            continue
        if isinstance(hub, dict) and process_alive(hub.get('pid')) and hub.get('httpPort') and hub.get('csrfToken'):
            return {**env, 'ANTIGRAVITY_LS_ADDRESS': f'127.0.0.1:{hub["httpPort"]}', 'ANTIGRAVITY_CSRF_TOKEN': hub['csrfToken']}
    raise ValueError('Antigravity is not running. Open it, then try again; the saved request is kept.')


def final_response(provider, log_path, output):
    """The agent's last message, or the end of its log when it gave none."""
    if provider == 'claude':
        response = ''
        with log_path.open() as log:
            for line in log:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'result':
                    response = event.get('result', '')
        response = response or log_path.read_text()[-4000:]
        output.write_text(response)
        return response
    return output.read_text() if output.exists() else log_path.read_text()[-4000:]


def deliver(path):
    """Give the approval to its conversation as soon as fewer than its limit prepare, then follow it until it merges or needs attention."""
    path = Path(path)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        request = read_json(path, None)
        if not request or request['status'] != 'pending' or process_alive(request.get('workerPid')):
            return
        request.update(workerPid=os.getpid(), delivery='queued', summary='Waiting until fewer approvals are being prepared; nothing has started.')
        write_json(path, request)
    try:
        while not start_preparing(path.parent, request['id'], request.get('parallel') or 1):
            time.sleep(1)
    except ValueError:
        return  # A withdrawn approval leaves the queue without launching an agent.
    threading.Thread(target=hold_turn_for_older_execution, args=(path, request), daemon=True).start()
    deliver_reserved(path)


def hold_turn_for_older_execution(path, request, poll=2.0):
    """An execution started by a build from before approvals merged in ready order records no ready time and waits for its
    delivery process to hold the merge turn, so hold it on its behalf."""
    pause = threading.Event().wait
    while (current := read_json(path, None)) and current['id'] == request['id'] and current['status'] in ('pending', 'working'):
        if process_alive(current.get('mergePid')) and not current.get('readyAt'):
            try:
                with queue_slot(path.parent, request['id'], wait=True, conversation=request.get('agent')):
                    while process_alive((read_json(path, None) or {}).get('mergePid')):
                        pause(.5)
            except ValueError:
                return
        pause(poll)


def still_pending(path, request_id):
    """A merge request nobody withdrew or finished: a Claude agent still waiting for its connectors gets the prompt only then."""
    current = read_json(path, None)
    return bool(current) and current.get('id') == request_id and current.get('status') == 'pending'


def unfinished_merge(path):
    """The approval while it is pending, working or its merge process still runs; an execution that exited is recorded first."""
    current = settle_interrupted_merge(path)
    return current if current and (current['status'] in ('pending', 'working') or process_alive(current.get('mergePid'))) else None


def unseen_stop(request):
    return bool(request and request['status'] == 'pending' and request.get('stoppedAt') and not request.get('stopSeenAt')
                and not process_alive(request.get('mergePid')))


class StalledMerge:
    """Notices a merge attempt that stopped while its Claude turn went on waiting. Its conversation has not asked for the
    request since, and its log shows whether it did anything else: tool progress and background tasks don't count."""

    def __init__(self, path, log_path):
        self.path, self.log_path = Path(path), Path(log_path)
        self.offset, self.acted, self.noticed = 0, 0, False

    def last_action(self):
        try:
            with self.log_path.open('rb') as log:
                log.seek(self.offset)
                chunk = log.read()
        except OSError:
            return self.acted
        whole = chunk[:chunk.rfind(b'\n') + 1]
        self.offset += len(whole)
        for line in whole.splitlines():
            if b'"assistant"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get('type') == 'assistant':
                self.acted = max(self.acted, epoch_ms(event.get('timestamp')))
        return self.acted

    def unnoticed(self):
        request = unfinished_merge(self.path)
        after = (request or {}).get('stalledAfter') or 0
        if not after or not unseen_stop(request):
            return False
        stopped, acted = epoch_ms(request['stoppedAt']), self.last_action()
        wait = after * BUSY_PATIENCE if acted > stopped else after
        self.noticed = time.time() * 1000 - max(stopped, acted) >= wait * 1000
        return self.noticed

    def missed(self, request):
        """Whether the turn ended without learning of the stop. One that did something after it chose to end there, such as
        with a question for the person, and must not be sent back to merging."""
        return unseen_stop(request) and (self.noticed or self.last_action() <= epoch_ms(request['stoppedAt']))


def notice_stop(path, request_id):
    """The request with its stop marked as told, or None when there is no stop the conversation missed."""
    with Path(path).with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = read_json(path, None)
        if not current or current['id'] != request_id or not unseen_stop(current):
            return None
        current.update(stopSeenAt=datetime.now(timezone.utc).isoformat(), stopNotices=current.get('stopNotices', 0) + 1)
        write_json(path, current)
        return current


def deliver_reserved(path):
    path = Path(path)
    request = read_json(path, None)
    if not request:
        return
    request_id = request['id']
    lock_path = path.with_suffix('.lock')

    def update(condition=None, **fields):
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = read_json(path, None)
            if not current or current['id'] != request_id or current['status'] != 'pending' or (condition and not condition(current)):
                return False
            current.update(fields)
            write_json(path, current)
            return True

    output = path.with_name(request_id + '-agent-response.txt')
    log_path = path.with_name(request_id + '-agent.log')
    try:
        origin = request.get('agent') or ({'provider': 'codex'} if request.get('threadId') else {})
        provider, label, cli = agent_cli(origin)
        # Antigravity has no headless worker, so its approvals always go to the original conversation.
        if request.get('deliveryMode') == 'conversation' or provider == 'antigravity':
            deliver_merge_conversation(path, {**request, 'prompt': delivery_prompt(request)}, provider, label, cli, update)
            return
        session_id = str(uuid.uuid4()) if provider == 'claude' else None
        if not update(workerSessionId=session_id, delivery='started', summary=f'Sent to a local {label} agent. It is checking readiness and will handle the merge.'):
            return
        env = clean_env()
        # The state directory is named after the configured review name.
        prefix = env_prefix(path.parent.name)
        env[prefix + '_HANDOFF'] = '1'
        env[prefix + '_QUEUE_PID'] = str(os.getpid())
        # Completing a local merge needs Git metadata, tool caches, simulators and loopback access.
        if provider == 'claude':
            command = [cli, '--session-id', session_id, '--print', '--output-format', 'stream-json', '--verbose', '--permission-mode', 'dontAsk',
                '--add-dir', request['mergeRoot'], '--allowedTools', *CLAUDE_TOOLS]
        else:
            command = [cli, 'exec', '--cd', request['repo'], '--sandbox', 'danger-full-access', '-c', 'approval_policy="never"',
                       '--output-last-message', str(output), '-']
        returncode = run_agent(provider, command, cwd=request['repo'], env=env, log_path=log_path, prompt=delivery_prompt(request),
                               wanted=lambda: still_pending(path, request_id))
        if returncode is None:
            return
        response = final_response(provider, log_path, output)
        update(status='blocked', delivery='finished' if returncode == 0 else 'failed',
               summary=response.strip() or 'The agent stopped without merging. Copy the request into your agent chat to continue.')
    except Exception as error:
        update(status='blocked', delivery='failed', summary=f'Agent delivery failed: {error}')


def require_codex_queue(cli):
    try:
        result = subprocess.run([cli, 'queue', '--help'], capture_output=True, text=True, timeout=10, env=clean_env())
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f'Cannot check Codex queue support in {cli}: {error}. The saved request can be retried.') from error
    # Older CLIs accept "queue" as a prompt and print global help with exit status zero.
    if result.returncode or not all(flag in result.stdout for flag in ('--thread', '--message')):
        raise ValueError(f'The saved Codex executable {cli} does not support codex queue --thread --message. '
                         'Run the review launcher from the original Codex chat using a queue-capable CLI '
                         '(or set CODEX_CLI_PATH explicitly), then resume the same saved approval. '
                         'Review feedback remains available to retry; no new approval is needed.')


def require_antigravity_conversation(cli, session, env):
    try:
        result = subprocess.run(agentapi(cli, 'get-conversation-metadata', session), capture_output=True, text=True, timeout=15, env=env)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f'Cannot reach Antigravity through {cli}: {error}. The saved request can be retried.') from error
    # send-message accepts any recipient, so a message to a missing conversation would vanish.
    if result.returncode:
        try:
            reason = json.loads(result.stdout).get('error')
        except (ValueError, AttributeError):
            reason = None
        raise ValueError(f'Antigravity cannot open conversation {session}: {reason or result.stderr.strip() or result.stdout.strip()[-500:]}. '
                         'The saved request can be retried once the conversation is available.')


def conversation_command(provider, cli, session, prompt, env):
    if not session:
        raise ValueError('No originating agent conversation. Start review from its chat first.')
    if provider == 'claude':
        return [cli, '--resume', session, '--print', '--output-format', 'stream-json', '--verbose',
                '--permission-mode', 'dontAsk', '--allowedTools', *CLAUDE_TOOLS]
    if provider == 'antigravity':
        require_antigravity_conversation(cli, session, env)
        return agentapi(cli, 'send-message', session, prompt)
    require_codex_queue(cli)
    return [cli, 'queue', '--thread', session, '--message', prompt]


def deliver_merge_conversation(path, request, provider, label, cli, update):
    """Hand the approval to the conversation that wrote the change and follow it. A merge that stops without that
    conversation noticing is brought back to it, so it never sits there unattended."""
    env = conversation_env(request['agent'])
    session, prompt = request['agent'].get('sessionId'), request['prompt']
    command = conversation_command(provider, cli, session, prompt, env)
    if not update(delivery='started', summary=f'Sending the merge request to the original {label} conversation. Follow its reply there.'):
        return
    log_path = path.with_name(request['id'] + '-agent.log')
    output = path.with_name(request['id'] + '-agent-response.txt')

    def run(command, prompt, **options):
        return run_agent(provider, command, cwd=request['repo'], env=env, log_path=log_path,
                         prompt=prompt if provider == 'claude' else None, wanted=lambda: still_pending(path, request['id']), **options)

    if provider == 'claude':
        for notices in range(STOP_NOTICES + 1):
            stalled = StalledMerge(path, log_path)
            returncode = run(command, prompt, interrupt=stalled.unnoticed, fresh_log=not notices)
            if returncode is None:
                return
            response = final_response(provider, log_path, output).strip()
            # A turn can end, or fail, while its detached execution still waits for its turn or validates.
            while (current := unfinished_merge(path)) and (process_alive(current.get('mergePid')) or command_left_running(current)):
                time.sleep(.5)
            if notices == STOP_NOTICES or not stalled.missed(current) or not (stopped := notice_stop(path, request['id'])):
                break
            prompt = stopped_prompt(stopped, interrupted=stalled.noticed)
        failed = returncode and not stalled.noticed
        update(status='blocked', delivery='failed' if failed else 'finished',
               summary=response or (f'Could not send the merge request to {label}. Resume the saved request.' if failed else
                                    'The agent stopped before merging. Resume the saved request in its conversation.'))
        return
    returncode = run(command, prompt)
    if returncode:
        response = final_response(provider, log_path, output).strip()
        update(status='blocked', delivery='failed', summary=response or f'Could not send the merge request to {label}. Resume the saved request.')
        return
    update(delivery='delivered', summary=f'Merge request queued in the original {label} conversation. Follow its progress and reply there.')
    delivered, notices, again, failure = time.monotonic(), 0, 0, ''
    timeout = request.get('pickupTimeout') or 0
    # Queueing confirms delivery, not completion. The original chat executes the saved request.
    # A withdrawal can land while the detached execution still validates its batch, so follow it until that exits.
    while current := unfinished_merge(path):
        if timeout and time.monotonic() - delivered > timeout and not current.get('pickedUpAt') and not current.get('mergePid'):
            minutes = round(timeout / 60)
            if update(lambda latest: not latest.get('pickedUpAt') and not latest.get('mergePid'), status='blocked',
                      summary=f'The {label} conversation did not inspect this approval within {minutes} min, so it no longer counts as being prepared. '
                      'Resume the same request from that conversation with --resume-merge-request.'):
                return
        after = current.get('stalledAfter') or 0
        if after and unseen_stop(current) and time.time() * 1000 - epoch_ms(current['stoppedAt']) >= after * 1000 and time.monotonic() >= again:
            if notices == STOP_NOTICES:
                reason = f'the last message could not be sent ({failure})' if failure else f'the {label} conversation was told {notices} times'
                if update(unseen_stop, status='blocked', delivery='failed' if failure else 'finished',
                          summary=f'The merge stopped and {reason}. Resume the saved request in its conversation.\n\n{current.get("summary") or ""}'):
                    return
                continue
            notices += 1
            # A working conversation reads a queued message once its turn allows, so nothing has to be interrupted.
            message = stopped_prompt(current, interrupted=False)
            try:
                failed = run(conversation_command(provider, cli, session, message, conversation_env(request['agent'])), message, fresh_log=False)
                failure = failed and (final_response(provider, log_path, output).strip()[-500:] or f'exit status {failed}')
            except (OSError, ValueError) as error:
                failure = str(error)
            if failure:
                again = time.monotonic() + after
            else:
                notice_stop(path, request['id'])
        time.sleep(.5)


def deliver_review(path):
    """Send feedback, or the request to discard the branch, to the conversation that wrote the change."""
    path = Path(path)
    lock_path = path.with_suffix('.lock')
    handoff = read_json(path, None)
    if not handoff or handoff['status'] != 'running':
        return

    def update(**fields):
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = read_json(path, None)
            if current and current['id'] == handoff['id']:
                write_json(path, {**current, **fields})

    discarding = handoff.get('kind') == 'discard'
    output = path.with_name(handoff['id'] + '-review-response.txt')
    log_path = path.with_name(handoff['id'] + '-review.log')
    try:
        provider, label, cli = agent_cli(handoff['agent'])
        env = conversation_env(handoff['agent'])
        command = conversation_command(provider, cli, handoff['agent'].get('sessionId'), handoff['prompt'], env)
        returncode = run_agent(provider, command, cwd=handoff['repo'], env=env, log_path=log_path,
                               prompt=handoff['prompt'] if provider == 'claude' else None)
        if provider in QUEUED_PROVIDERS and returncode == 0:
            update(status='delivered', finishedAt=datetime.now(timezone.utc).isoformat(),
                   summary=f'Discard request queued in the original {label} conversation. Follow its reply there.' if discarding else
                   f'Review queued in the original {label} conversation. Follow its reply there, then refresh to review the changes.')
            return
        response = final_response(provider, log_path, output).strip()
        update(status='finished' if returncode == 0 else 'failed', finishedAt=datetime.now(timezone.utc).isoformat(),
               summary=response or f'{label} stopped without replying. Open the conversation to continue.')
    except Exception as error:
        update(status='failed', finishedAt=datetime.now(timezone.utc).isoformat(),
               summary=f'Sending the {"discard request" if discarding else "review"} failed: {error}')


def deliver_restart(path, review, phase):
    """Send a paused agent the restart notice (`pause`) or the message to continue (`resume`), as a review is sent."""
    path = Path(path)
    store = path.parent
    entry = next((entry for entry in (read_json(path, None) or {}).get('sessions', []) if entry['review'] == review), None)
    if not entry or (entry.get(phase) or {}).get('status') != 'sending':
        return
    prompt = RESTART_PAUSE_PROMPT if phase == 'pause' else restart_resume_prompt(entry)
    output = path.with_name(f'restart-{review}-{phase}-response.txt')
    log_path = path.with_name(f'restart-{review}-{phase}.log')
    try:
        provider, label, cli = agent_cli(entry['agent'])
        env = conversation_env(entry['agent'])
        command = conversation_command(provider, cli, entry['agent'].get('sessionId'), prompt, env)
        returncode = run_agent(provider, command, cwd=entry['repo'], env=env, log_path=log_path,
                               prompt=prompt if provider == 'claude' else None)
        if provider in QUEUED_PROVIDERS and returncode == 0:
            update_restart_entry(store, review, phase, status='delivered', summary=f'Queued in the {label} conversation.')
            return
        response = final_response(provider, log_path, output).strip()
        update_restart_entry(store, review, phase, status='finished' if returncode == 0 else 'failed',
                             summary=response[-500:] or f'{label} stopped without replying.')
    except Exception as error:
        update_restart_entry(store, review, phase, status='failed', summary=f'Sending failed: {error}')


if __name__ == '__main__':
    if sys.argv[1] == '--review':
        deliver_review(sys.argv[2])
    elif sys.argv[1] == '--restart':
        deliver_restart(*sys.argv[2:5])
    else:
        deliver(sys.argv[1])
