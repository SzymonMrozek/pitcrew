import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import {highlightLines} from '../highlight.mjs';
import {NAVIGATION, navigationLinks} from '../definitions.mjs';

test('comment keyboard submission validates through the form and ignores plain Enter and duplicate saves', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const handler = source.slice(source.indexOf("$('#comment-form').onkeydown"), source.indexOf("$('#comment-form').onsubmit"));
  let submitted = 0, prevented = 0;
  const submit = {disabled: false}, form = {querySelector: () => submit, requestSubmit: () => submitted++};
  vm.runInNewContext(handler, {$: () => form});
  const event = {key: 'Enter', currentTarget: form, preventDefault: () => prevented++};
  form.onkeydown(event); assert.equal(submitted, 0);
  form.onkeydown({...event, metaKey: true});
  form.onkeydown({...event, ctrlKey: true}); assert.equal(submitted, 2);
  submit.disabled = true;
  form.onkeydown({...event, metaKey: true}); assert.equal(submitted, 2);
  assert.equal(prevented, 3);
  submit.disabled = false;
  form.onkeydown({...event, metaKey: true, isComposing: true}); assert.equal(submitted, 2);
});

test('updating comments keeps the visible line anchored without rebuilding the feed', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const update = source.slice(source.indexOf('async function updateFileComments('), source.indexOf('function commentNode('));
  const content = {scrollTop: 700, getBoundingClientRect: () => ({top: 100})};
  let rerendered = false, selected;
  const line = {dataset: {side: 'new', line: '55'}, getBoundingClientRect: () => ({top: 200, bottom: 220})};
  const body = {ready: true, isConnected: true, querySelectorAll: () => [line], rerender: async () => {rerendered = true;}, querySelector: selector => {selected = selector; return {getBoundingClientRect: () => ({top: 350})};}};
  const card = {dataset: {file: 'file'}, querySelector: () => body};
  const context = vm.createContext({updateChrome() {}, tab: 'all', document: {querySelectorAll: () => [card]}, $: () => content, scrollTarget: 'file'});
  vm.runInContext(update, context); await context.updateFileComments('file');
  assert.equal(rerendered, true);
  assert.equal(selected, '.line-number[data-side="new"][data-line="55"]');
  assert.equal(content.scrollTop, 850);
  assert.equal(context.scrollTarget, null);
});

test('saving a comment submits once and keeps failures editable', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const handler = source.slice(source.indexOf("$('#comment-form').onsubmit"), source.indexOf('function feedbackDate('));
  const submit = {disabled: false}, form = {querySelector: () => submit, elements: {text: {value: 'Feedback'}}};
  let pending, resolve, reject, closed = false, updated, calls = 0, sent;
  const context = vm.createContext({$: selector => selector === '#comment-form' ? form : {close() {closed = true;}}, commentTarget: {file: 'file', side: 'file'},
    api: (path, body) => {calls++; sent = [path, body]; return new Promise((yes, no) => {resolve = yes; reject = no;});}, run: action => {pending = action();}, updateFileComments: async file => {updated = file;},
  });
  vm.runInContext(handler, context);
  const event = {preventDefault() {}, target: form};
  form.onsubmit(event); form.onsubmit(event);
  assert.equal(calls, 1); assert.equal(submit.disabled, true);
  resolve({}); await pending;
  assert.equal(closed, true); assert.equal(updated, 'file'); assert.equal(submit.disabled, false);
  closed = false; form.onsubmit(event); reject(new Error('Network error'));
  await assert.rejects(pending, /Network error/);
  assert.equal(closed, false); assert.equal(submit.disabled, false);
  context.commentTarget = {reply: 'thread', file: 'other'};
  form.onsubmit(event); resolve({}); await pending;
  assert.deepEqual(JSON.parse(JSON.stringify(sent)), ['comment/reply', {id: 'thread', text: 'Feedback'}]);
  assert.equal(updated, 'other');
});

test('a late response cannot overwrite a more recently selected iteration', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const load = source.slice(source.indexOf('async function load('), source.indexOf('function renderMergeRequest('));
  const pending = [], displayed = [];
  const context = vm.createContext({
    loadVersion: 0, renderVersion: 0, tab: 'comments', definitionsRequested: true,
    $: () => ({}),
    api: () => new Promise(resolve => pending.push(resolve)),
    updateChrome: () => displayed.push(context.state.scope), renderComments: () => {},
  });
  vm.runInContext(load, context);
  const first = context.load(), second = context.load();
  pending[1]({scope: 'iteration-2', settings: {diffMode: 'unified'}, job: {status: 'idle'}});
  await second;
  pending[0]({scope: 'iteration-1', settings: {diffMode: 'split'}, job: {status: 'idle'}});
  await first;
  assert.deepEqual(displayed, ['iteration-2']);
  assert.equal(context.state.scope, 'iteration-2');
});

test('new review pages default to the merge base while explicit comparisons remain usable', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const load = source.slice(source.indexOf('async function load('), source.indexOf('function renderMergeRequest('));
  const readSelection = source.slice(source.indexOf('function readSelection('), source.indexOf('function scopedPath('));
  for (const [query, expected, comparison] of [
    ['', 'full', 'full'], ['iteration=full', 'full', 'full'],
    ['iteration=full&compare=branch-start', 'branch-start', 'branch-start'], ['iteration=full&compare=target', 'target', 'target'],
    ['iteration=one&compare=target', 'one', 'target'], ['iteration=one', 'one', 'full'],
  ]) {
    const scopes = [], displayed = [];
    const context = vm.createContext({
      loadVersion: 0, renderVersion: 0, tab: 'comments', definitionsRequested: true,
      $: () => ({}), params: new URLSearchParams(query),
      api: async () => {scopes.push(context.iteration); return {branchStart: 'abc', scope: context.iteration, settings: {diffMode: 'unified'}, job: {status: 'idle'}};},
      updateChrome: () => displayed.push(context.iteration), renderComments: () => {},
    });
    vm.runInContext(readSelection + '\nvar {scope: reviewScope, comparison, iteration} = readSelection(params);\n' + load, context);
    await context.load();
    assert.deepEqual(displayed, [expected]);
    assert.equal(context.comparison, comparison);
    assert.equal(scopes.length, 1);
  }
});

test('comparison links keep review scope separate and preserve older links', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const readSelection = source.slice(source.indexOf('function readSelection('), source.indexOf('function scopedPath('));
  const context = vm.createContext({});
  vm.runInContext(readSelection, context);
  for (const [query, scope, comparison, effective] of [
    ['iteration=branch-start', 'full', 'branch-start', 'branch-start'],
    ['iteration=target', 'full', 'target', 'target'],
    ['iteration=full&compare=branch-start', 'full', 'branch-start', 'branch-start'],
    ['iteration=one&compare=target', 'one', 'target', 'one'],
    ['iteration=thread&compare=branch-start', 'thread', 'branch-start', 'thread'],
    ['', 'full', 'full', 'full'],
  ]) {
    const selected = context.readSelection(new URLSearchParams(query));
    assert.equal(selected.scope, scope); assert.equal(selected.comparison, comparison); assert.equal(selected.iteration, effective);
  }
});

test('switching between full review and an iteration retains the comparison source in the URL', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const handler = source.slice(source.indexOf("$('#iteration').onchange"), source.indexOf("window.addEventListener('popstate'"));
  const controls = {'#iteration': {value: 'full'}, '#comparison': {value: 'target'}, '#content': {replaceChildren() {}}};
  const loaded = [];
  let pending;
  const location = {href: 'http://localhost/?review=abc#token'};
  const context = vm.createContext({
    $: selector => controls[selector], URL, location, history: {replaceState: (_, __, url) => {location.href = String(url);}},
    checkpointReviewTime() {}, sampleReviewTime() {}, run: action => {pending = action();}, load: async () => loaded.push(context.iteration),
  });
  vm.runInContext(handler, context);
  controls['#iteration'].value = 'one'; controls['#iteration'].onchange(); await pending;
  assert.equal(new URL(location.href).searchParams.get('iteration'), 'one');
  assert.equal(new URL(location.href).searchParams.get('compare'), 'target');
  controls['#iteration'].value = 'full'; controls['#iteration'].onchange(); await pending;
  assert.deepEqual(loaded, ['one', 'target']);
  assert.equal(new URL(location.href).searchParams.get('iteration'), 'full');
  assert.equal(new URL(location.href).searchParams.get('compare'), 'target');
});

test('range comments normalize reverse selection and keep file comments accessible', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const open = source.slice(source.indexOf('function openComment('), source.indexOf("document.addEventListener('pointerup'"));
  const elements = {startLine: {}, endLine: {}, text: {focus() {}, dataset: {commentPlaceholder: 'What needs attention?', replyPlaceholder: 'Your answer.'}}};
  const nodes = {'#comment-form': {elements, dataset: {}, reset() {}}, '#comment-range': {}, '#comment-location': {}, '#comment-dialog': {showModal() {}}};
  const context = vm.createContext({$: selector => nodes[selector]});
  vm.runInContext(open, context);
  context.openComment({id: 'code', path: 'code.swift', fingerprint: 'current'}, 'old', 8, 3);
  assert.equal(context.commentTarget.line, 3);
  assert.equal(context.commentTarget.endLine, 8);
  assert.equal(elements.startLine.value, 3);
  assert.equal(elements.endLine.value, 8);
  assert.equal(nodes['#comment-range'].hidden, false);
  assert.equal(elements.startLine.disabled, false);
  context.openComment({id: 'image', path: 'image.png'}, 'file', 0);
  assert.equal(nodes['#comment-range'].hidden, true);
  assert.equal(elements.startLine.disabled, true);
  assert.equal(elements.endLine.disabled, true);
  assert.equal(nodes['#comment-form'].dataset.mode, 'comment');
  context.openReply({id: 'thread', file: 'code', path: 'code.swift', line: 4});
  assert.deepEqual({...context.commentTarget}, {reply: 'thread', file: 'code'});
  assert.equal(nodes['#comment-form'].dataset.mode, 'reply');
  assert.equal(elements.text.placeholder, 'Your answer.');
  assert.equal(nodes['#comment-location'].textContent, 'code.swift:4');
  assert.equal(nodes['#comment-range'].hidden, true);
  context.openComment({id: 'code', path: 'code.swift', fingerprint: 'current'}, 'new', 2);
  assert.equal(nodes['#comment-form'].dataset.mode, 'comment');
  assert.equal(elements.text.placeholder, 'What needs attention?');
});


test('live merge output follows the tail without pulling readers away from older output', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const update = source.slice(source.indexOf('async function updateMergeProgress('), source.indexOf("$('#merge-log').onscroll"));
  const output = {scrollHeight: 1000, clientHeight: 200, scrollTop: 800};
  const nodes = {'#merge-progress': {}, '#merge-log': output, '#merge-log-note': {}, '#merge-worker-chat': {}, '#merge-claude-chat': {}, '#merge-claude-resume': {dataset: {}}};
  let progress = {id: 'request', log: '<script>literal text</script>', running: true, workerThreadId: 'worker-id'};
  const context = vm.createContext({state: {mergeRequest: {id: 'request'}}, claudeConversationOpening: false, mergeLogLoading: false, mergeLogId: 'request', $: selector => nodes[selector], api: async () => progress});
  vm.runInContext(update, context);
  await context.updateMergeProgress();
  assert.equal(output.textContent, progress.log);
  assert.equal(output.scrollTop, 1000);
  assert.equal(nodes['#merge-worker-chat'].href, 'codex://threads/worker-id');
  output.scrollTop = 100;
  progress = {...progress, log: 'Next command completed', workerThreadId: null};
  await context.updateMergeProgress();
  assert.equal(output.scrollTop, 100);
  assert.equal(nodes['#merge-worker-chat'].hidden, true);
  progress = {...progress, provider: 'claude', workerSessionId: 'claude-session', resumeCommand: 'claude --resume claude-session', running: true};
  await context.updateMergeProgress();
  assert.equal(nodes['#merge-claude-chat'].hidden, false);
  assert.equal(nodes['#merge-claude-chat'].disabled, true);
  assert.equal(nodes['#merge-claude-resume'].disabled, true);
  progress = {...progress, running: false};
  await context.updateMergeProgress();
  assert.equal(nodes['#merge-claude-chat'].disabled, false);
  assert.equal(nodes['#merge-claude-resume'].dataset.command, 'claude --resume claude-session');
  progress = {...progress, truncated: true, log: 'Rolling tail'};
  await context.updateMergeProgress();
  assert.equal(output.textContent, 'Next command completed', 'A rolling tail must not replace text being read');
  progress = {...progress, id: 'stale-request', log: 'Wrong request'};
  await context.updateMergeProgress();
  assert.equal(output.textContent, 'Next command completed');
  context.state.mergeRequest.deliveryMode = 'conversation';
  context.api = () => {throw new Error('Conversation merges must not request worker output');};
  await context.updateMergeProgress();
  assert.equal(nodes['#merge-progress'].hidden, true);
  assert.equal(context.mergeLogRunning, false);
});


test('scroll selection follows the first card still under the sticky header', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const sync = source.slice(source.indexOf('function syncSelection('), source.indexOf("for (const event of ['wheel'"));
  let selected, scrolled = false;
  const cards = [{dataset: {file: 'above'}, getBoundingClientRect: () => ({bottom: 120})}, {dataset: {file: 'current'}, getBoundingClientRect: () => ({bottom: 700})}, {dataset: {file: 'last'}, getBoundingClientRect: () => ({bottom: 900})}];
  const main = {getBoundingClientRect: () => ({top: 150}), scrollHeight: 1000, scrollTop: 0, clientHeight: 500};
  const context = vm.createContext({tab: 'all', active: 'above', document: {querySelectorAll: () => cards},
    $: selector => selector === '#content' ? main : {scrollIntoView: () => {scrolled = true;}},
    updateSelection: id => {selected = id;},
  });
  vm.runInContext(sync, context); context.syncSelection();
  assert.equal(selected, 'current'); assert.equal(scrolled, true);
  main.scrollTop = 500; context.syncSelection(); assert.equal(selected, 'last', 'The bottom of the feed selects its final card');
  selected = null; context.tab = 'comments'; context.syncSelection(); assert.equal(selected, null);
});

test('line range highlighting stays inside the selected file in a continuous feed', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const highlight = source.slice(source.indexOf('function highlightCommentRange('), source.indexOf('function openComment('));
  const highlighted = [];
  const line = (file, side, number) => ({dataset: {side, line: String(number)}, closest: selector => selector === '.review-file' ? {dataset: {file}} : {classList: {toggle: (name, value) => highlighted.push(value)}}});
  const context = vm.createContext({lineSelection: {file: {id: 'chosen'}, side: 'new', start: 4, end: 2}, document: {querySelectorAll: () => [line('chosen', 'new', 3), line('other', 'new', 3), line('chosen', 'old', 3)]}});
  vm.runInContext(highlight, context); context.highlightCommentRange();
  assert.deepEqual(highlighted, [true, false, false]);
});

test('marking a file viewed jumps to the next unreviewed file and wraps to the top', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const mark = source.slice(source.indexOf('// The next unreviewed file below'), source.indexOf("$('#iteration').onchange"));
  const files = ['a', 'b', 'c', 'd'].map(id => ({id, fingerprint: id + '1'}));
  const selected = [], notices = [];
  const context = vm.createContext({
    state: {files, session: {viewed: {c: 'c1'}}}, active: 'b', visibleFiles: () => files, updateChrome() {}, notice: message => notices.push(message),
    viewed: file => context.state.session.viewed[file.id] === file.fingerprint,
    api: async (path, body) => ({...context.state, session: {viewed: {...context.state.session.viewed, [body.file]: body.fingerprint}}}),
    $: () => ({checked: false}), selectFile: async id => selected.push(id), load: async () => {},
  });
  vm.runInContext(mark, context);
  await context.markAndNext('b');
  assert.deepEqual(selected, ['d'], 'Skips the already reviewed file below');
  await context.markAndNext('d');
  assert.deepEqual(selected, ['d', 'a'], 'Wraps to the first unreviewed file');
  await context.markAndNext('a');
  assert.deepEqual(selected, ['d', 'a']);
  assert.deepEqual(notices, ['Every shown file is reviewed.']);
});

test('file shortcuts act only where diffs are shown', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const start = source.indexOf("document.addEventListener('keydown', event =>");
  const handler = source.slice(start, source.indexOf('\n', start));
  const calls = [];
  let listener;
  const context = vm.createContext({
    tab: 'summary', active: 'a', visibleFiles: () => [{id: 'a'}, {id: 'b'}], run: action => action(),
    selectFile: async id => calls.push(`select ${id}`), markAndNext: async () => calls.push('viewed'), load: async () => calls.push(`load ${context.tab}`),
    document: {querySelector: () => null, activeElement: {tagName: 'BODY'}, addEventListener: (type, fn) => {listener = fn;}},
  });
  vm.runInContext(handler, context);
  for (const key of ['j', 'k', 'v']) await listener({key});
  assert.deepEqual(calls, [], 'Summary has no file in view to move to or mark viewed');
  await listener({key: 's'});
  assert.deepEqual(calls, ['load snapshot']);
  context.tab = 'all';
  await listener({key: 'v'}); await listener({key: 'j'});
  assert.deepEqual(calls, ['load snapshot', 'viewed', 'select b']);
});

test('send to agent reflects blockers, unsent comments and the last delivery', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const render = source.slice(source.indexOf('function agentName('), source.indexOf('async function updateMergeProgress('));
  const node = () => ({hidden: false, disabled: false, textContent: '', title: '', children: [], replaceChildren() {this.children = [];}, append(...items) {this.children.push(...items);}});
  const send = node(), box = node(), stored = new Map();
  const context = vm.createContext({
    $: selector => selector === '#send-review' ? send : box, watchedMerge: null,
    el: (tag, className, text) => ({tag, className, textContent: text}), button: text => ({tag: 'button', textContent: text}),
    sessionStorage: {getItem: key => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value)},
    state: {agent: {provider: 'claude'}, handoff: {unsent: 2, blocker: null, last: null}},
  });
  vm.runInContext(render, context);
  context.renderHandoff();
  assert.deepEqual([send.hidden, send.disabled, send.textContent, box.hidden], [false, false, 'Send to agent · 2', true]);
  assert.match(send.title, /2 new unresolved comments to the Claude conversation/);
  context.state.handoff = {unsent: 0, blocker: 'The agent is still handling the previous review.', last: {id: 'h1', status: 'running', comments: ['a', 'b'], note: '', agent: {provider: 'claude'}}};
  context.renderHandoff();
  assert.deepEqual([send.disabled, send.textContent, send.title, box.hidden], [true, 'Agent working…', 'The agent is still handling the previous review.', false]);
  assert.equal(box.children[0].textContent, 'Claude is working on your review');
  context.state.handoff.last.agent.provider = 'codex';
  context.renderHandoff();
  assert.equal(box.children[0].textContent, 'Sending review to Codex');
  assert.equal(send.textContent, 'Sending…');
  context.state.handoff = {unsent: 0, blocker: null, last: {id: 'h1', status: 'finished', comments: ['a'], summary: '[a] Renamed.', agent: {provider: 'codex'}}};
  context.renderHandoff();
  assert.deepEqual(box.children.map(child => child.textContent), ['Codex finished your review', '[a] Renamed.', 'Refresh', 'Dismiss']);
  context.state.handoff.last.status = 'delivered';
  context.state.handoff.last.summary = 'Review queued in the original conversation.';
  context.renderHandoff();
  assert.deepEqual(box.children.map(child => child.textContent), ['Review sent to Codex', 'Review queued in the original conversation.', 'Refresh', 'Dismiss']);
  stored.set('review-handoff-dismissed', 'h1');
  context.renderHandoff();
  assert.equal(box.hidden, true);
  context.state.handoff = null;
  context.renderHandoff();
  assert.deepEqual([send.hidden, send.disabled], [true, true], 'Saved merge views cannot send');
});

test('discard shows the server reason and a discard request reports in the review status', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const render = source.slice(source.indexOf('function agentName('), source.indexOf('async function updateMergeProgress('));
  const node = () => ({hidden: false, disabled: false, textContent: '', title: '', children: [], replaceChildren() {this.children = [];}, append(...items) {this.children.push(...items);}});
  const nodes = {'#send-review': node(), '#discard': node(), '#review-handoff-status': node()};
  const context = vm.createContext({
    $: selector => nodes[selector], watchedMerge: null, sessionStorage: {getItem: () => null, setItem() {}},
    el: (tag, className, text) => ({tag, className, textContent: text}), button: text => ({tag: 'button', textContent: text}),
    state: {agent: {provider: 'claude'}, discardBlocker: null, handoff: {unsent: 0, blocker: null, last: null}},
  });
  vm.runInContext(render, context);
  const discard = nodes['#discard'], box = nodes['#review-handoff-status'];
  context.renderDiscard();
  assert.deepEqual([discard.hidden, discard.disabled], [false, false]);
  assert.match(discard.title, /Ask the Claude conversation that wrote this change to drop the branch/);
  context.state.discardBlocker = 'A merge is requested. Withdraw it from the merge queue before discarding the branch.';
  context.renderDiscard();
  assert.deepEqual([discard.disabled, discard.title], [true, context.state.discardBlocker]);
  context.state.handoff = {unsent: 0, blocker: 'The agent is still handling the previous review.', last: {id: 'd1', kind: 'discard', status: 'running', branch: 'claude/x', comments: [], agent: {provider: 'claude'}}};
  context.renderHandoff();
  assert.deepEqual(box.children.map(child => child.textContent).slice(0, 1), ['Claude is discarding this branch']);
  assert.match(box.children[1].textContent, /remove its worktree, branch claude\/x/);
  context.state.handoff.last = {...context.state.handoff.last, status: 'delivered', summary: 'Discard request queued.', agent: {provider: 'codex'}};
  context.renderHandoff();
  assert.deepEqual(box.children.map(child => child.textContent), ['Discard request sent to Codex', 'Discard request queued.', 'Dismiss']);
  context.state.handoff.last = {...context.state.handoff.last, status: 'failed', summary: 'Codex is unavailable.'};
  context.renderHandoff();
  assert.equal(box.children[0].textContent, 'Discard request not delivered');
  context.state.handoff = null;
  context.renderDiscard();
  assert.deepEqual([discard.hidden, discard.disabled], [true, true], 'Saved merge views cannot discard');
});

test('discard sends only after the dialog opens and the branch name is typed', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const code = source.slice(source.indexOf("$('#discard').onclick"), source.indexOf('let mergeRevision;'));
  const submit = {disabled: false}, input = {value: '', focus() {}};
  const form = {elements: {branch: input}, querySelector: () => submit, reset() {input.value = '';}};
  const dialog = {open: false, showModal() {this.open = true;}, close() {this.open = false;}};
  const nodes = {'#discard': {}, '#discard-form': form, '#discard-dialog': dialog, '#discard-heading': {}, '#discard-branch': {}, '#discard-summary': {}, '#discard-error': {hidden: true}};
  const sent = [], notices = [];
  const context = vm.createContext({
    $: selector => nodes[selector], agentName: () => 'Claude', updateChrome() {}, notice: text => notices.push(text),
    run: action => action(), api: async (route, body) => {sent.push([route, body]); return context.state;},
    state: {branch: 'claude/x', target: 'main', repo: '/repo.worktrees/x', agent: {provider: 'claude'}},
  });
  vm.runInContext(code, context);
  nodes['#discard'].onclick();
  assert.deepEqual([dialog.open, submit.disabled, nodes['#discard-heading'].textContent], [true, true, 'Discard claude/x?']);
  assert.match(nodes['#discard-summary'].textContent, /removes the worktree at \/repo\.worktrees\/x .* deletes the branch claude\/x/);
  const event = {preventDefault() {}, target: form, currentTarget: form};
  for (const typed of ['claude', 'claude/X', 'main']) {
    input.value = typed;
    form.oninput(event);
    assert.equal(submit.disabled, true, typed);
    form.onsubmit(event);
  }
  assert.equal(sent.length, 0, 'A wrong or partial name never sends');
  input.value = ' claude/x ';
  form.oninput(event);
  assert.equal(submit.disabled, false);
  form.onsubmit(event);
  await new Promise(setImmediate);
  assert.equal(JSON.stringify(sent), JSON.stringify([['discard', {branch: 'claude/x'}]]));
  assert.deepEqual([dialog.open, [...notices]], [false, ['Asked Claude to discard claude/x.']]);
  context.api = async route => {
    if (route === 'discard') throw new Error('A merge is requested. Withdraw it from the merge queue before discarding the branch.');
    return {...context.state, discardBlocker: 'A merge is requested. Withdraw it from the merge queue before discarding the branch.'};
  };
  nodes['#discard'].onclick();
  input.value = 'claude/x';
  form.oninput(event);
  form.onsubmit(event);
  await new Promise(setImmediate);
  assert.deepEqual([dialog.open, nodes['#discard-error'].hidden, submit.disabled], [true, false, true], 'A refusal shows in the dialog and keeps it closed to retries');
  assert.match(nodes['#discard-error'].textContent, /Withdraw it from the merge queue/);
});

test('withdraw approval shows while pending and while the leader\'s merge batch validates', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const render = source.slice(source.indexOf('function renderMergeRequest('), source.indexOf('function agentName('));
  const box = {hidden: false, children: [], replaceChildren() {this.children = [];}, append(...items) {this.children.push(...items);}};
  const context = vm.createContext({
    $: () => box, watchedMerge: null, el: (tag, className, text) => ({tag, className, textContent: text, append() {}, setAttribute() {}}),
    button: text => ({tag: 'button', textContent: text}), state: {},
  });
  vm.runInContext(render, context);
  const buttons = request => {context.state.mergeRequest = request; context.renderMergeRequest(); return box.children.filter(child => child.tag === 'button').map(child => child.textContent);};
  assert.deepEqual(buttons({id: 'r', status: 'pending', withdrawable: true, summary: '', prompt: ''}), ['Copy request', 'Withdraw approval']);
  assert.deepEqual(buttons({id: 'r', status: 'working', withdrawable: true, summary: ''}), ['Withdraw approval'], 'The leader can withdraw while its batch validates');
  assert.deepEqual(buttons({id: 'r', status: 'working', withdrawable: false, summary: ''}), [], 'Once the merge command can run, withdrawal is gone');
  assert.deepEqual(buttons({id: 'r', status: 'blocked', withdrawable: false, summary: '', prompt: ''}), ['Restart merge', 'Copy request']);
  context.watchedMerge = 'r';
  assert.deepEqual(buttons({id: 'r', status: 'working', withdrawable: true, summary: ''}), [], 'Saved merge views cannot withdraw');
  assert.deepEqual(buttons({id: 'r', status: 'blocked', summary: ''}), ['Restart merge'], 'The queue links a failed merge to its saved view');
  context.commitCount = count => `${count} commit${count === 1 ? '' : 's'}`;
  const text = request => {context.state.mergeRequest = request; context.renderMergeRequest(); return box.children[1].textContent;};
  assert.equal(text({id: 'r', status: 'pending', keepCommits: true, summary: 'Waiting.'}), 'Lands as separate commits, not squashed. Waiting.');
  assert.equal(text({id: 'r', status: 'merged', keepCommits: true, branch: 'withdraw', target: 'main', mergedCommits: [{}, {}]}),
    'withdraw merged into main as 2 commits. Follow the result in the agent conversation.');
  assert.equal(text({id: 'r', status: 'merged', branch: 'withdraw', target: 'main'}), 'withdraw merged into main. Follow the result in the agent conversation.');
});

test('approve & merge shows the server reason beside the button whenever it is disabled', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const start = source.indexOf('  const requested = state.mergeRequest');
  const chrome = source.slice(start, source.indexOf('  renderMergeRequest();', start));
  const nodes = {'#approve': {}, '#approve-blocker': {}};
  const context = vm.createContext({$: selector => nodes[selector], state: {mergeRequest: null, mergeBlocker: null}});
  const render = () => vm.runInContext(`{${chrome}}`, context);
  render();
  assert.deepEqual([nodes['#approve'].disabled, nodes['#approve-blocker'].hidden, nodes['#approve-blocker'].textContent], [false, true, '']);
  assert.match(nodes['#approve'].title, /Send the full branch approval/);
  context.state.mergeBlocker = 'The agent is still working on its current request. Approve after it finishes its turn.';
  render();
  assert.deepEqual([nodes['#approve'].disabled, nodes['#approve-blocker'].hidden], [true, false]);
  for (const node of [nodes['#approve-blocker'].textContent, nodes['#approve-blocker'].title, nodes['#approve'].title]) assert.equal(node, context.state.mergeBlocker);
  context.state = {mergeRequest: {status: 'pending'}, mergeBlocker: 'A merge is already requested.'};
  render();
  assert.deepEqual([nodes['#approve'].textContent, nodes['#approve'].disabled, nodes['#approve-blocker'].textContent], ['Merge requested', true, 'A merge is already requested.']);
  context.commitCount = count => `${count} commit${count === 1 ? '' : 's'}`;
  context.state = {mergeRequest: null, mergeBlocker: null, merge: {keepCommits: true, commits: [{}, {}, {}]}};
  render();
  assert.equal(nodes['#approve'].textContent, 'Approve & merge · 3 commits');
  assert.match(nodes['#approve'].title, /lands as its own commits, not squashed/);
});

test('filtered files explain matching defaults and custom exclusions', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const filter = source.slice(source.indexOf('function filterReason('), source.indexOf('function viewed('));
  const context = vm.createContext({state: {settings: {hideTests: true, hideLocalization: true, hideGenerated: true, exclude: ['generated']}}, globMatch: (pattern, path) => path.startsWith(pattern)});
  vm.runInContext(filter, context);
  assert.equal(context.filterReason({kind: 'test', path: 'Test.swift'}), 'Unit tests');
  assert.equal(context.filterReason({kind: 'snapshot', path: 'Tests/image.png'}), '');
  assert.equal(context.filterReason({path: 'generated/Code.swift'}), 'Excluded by generated');
  assert.equal(context.filterReason({kind: 'generated', path: 'Sources/user.pb.swift'}), 'Generated code');
});

test('snapshot appearance filters the feed and catalog images move to Assets', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const filter = source.slice(source.indexOf('function isSnapshot('), source.indexOf('function pageTitle('));
  const helpers = await import('../files.mjs');
  const appearance = {value: 'all'};
  const controls = {'#snapshot-appearance': appearance, '#search': {value: ''}, '#show-hidden': {checked: false}, '#only-unviewed': {checked: false}};
  const files = [
    {id: 'light', path: '__Snapshots__/home.light.png', kind: 'snapshot', image: true},
    {id: 'dark', path: '__Snapshots__/home.DARK.1.png', kind: 'snapshot', image: true},
    {id: 'untagged', path: '__Snapshots__/suite.dark/home.png', kind: 'snapshot', image: true},
    {id: 'asset', path: 'Assets.xcassets/hero.dark.png', kind: 'image', image: true},
    {id: 'catalog', path: 'Assets.xcassets/Brand.colorset/Contents.json', kind: 'code'},
    {id: 'text', path: '__Snapshots__/home.dark.txt', kind: 'snapshot', image: false},
    {id: 'code', path: 'Sources/Home.swift', kind: 'code'},
    {id: 'fixture', path: 'Fixtures/home.json', kind: 'code'},
  ];
  const context = vm.createContext({state: {files}, tab: 'snapshot', $: selector => controls[selector], hidden: () => false, viewed: file => file.id === 'dark', hiddenTypes: {all: new Set(), assets: new Set()}, revealedFile: null, ...helpers});
  vm.runInContext(filter, context);
  const ids = () => Array.from(context.visibleFiles(), file => file.id);
  assert.deepEqual(ids(), ['light', 'dark', 'untagged']);
  appearance.value = 'light';
  assert.deepEqual(ids(), ['light']);
  appearance.value = 'dark';
  assert.deepEqual(ids(), ['dark']);
  controls['#only-unviewed'].checked = true;
  assert.deepEqual(ids(), []);
  controls['#only-unviewed'].checked = false;
  context.tab = 'all';
  assert.deepEqual(ids(), ['text', 'code', 'fixture']);
  context.tab = 'assets';
  assert.deepEqual(ids(), ['asset', 'catalog']);
  context.hiddenTypes.assets.add('json');
  assert.deepEqual(ids(), ['asset']);
  context.tab = 'all';
  assert.deepEqual(ids(), ['text', 'code', 'fixture'], 'Changes keeps its own file types');
  context.hiddenTypes.all.add('json');
  assert.deepEqual(ids(), ['text', 'code']);
  context.revealFile(files.find(file => file.id === 'fixture'));
  assert.deepEqual(ids(), ['text', 'code', 'fixture'], 'A jump shows its file without turning its type back on');
  assert.deepEqual([...context.hiddenTypes.all], ['json']);
  context.revealedFile = null;
  appearance.value = 'light';
  context.revealFile(files.find(file => file.id === 'dark'));
  assert.equal(context.tab, 'snapshot');
  assert.equal(appearance.value, 'all', 'A jump to a snapshot of another appearance clears the appearance filter');
  context.tab = 'all';
  context.tab = 'summary';
  assert.equal(ids().length, files.length, 'File types filter only Changes and Assets');
  assert.deepEqual(files.map(file => context.tabFor(file)), ['snapshot', 'snapshot', 'snapshot', 'assets', 'assets', 'all', 'all', 'all']);
});

test('file type menu lists the current tab and toggles one or every type', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const filter = source.slice(source.indexOf('function isSnapshot('), source.indexOf('function pageTitle('));
  const helpers = await import('../files.mjs');
  const node = (tag, className = '', text) => ({tag, className, dataset: {}, textContent: text === undefined ? '' : String(text), children: [], append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}});
  const nodes = {'#type-filter': {hidden: true, open: true}, '#type-filter-summary': {}, '#type-filter-options': node('div'), '#search': {value: ''}, '#show-hidden': {checked: true}, '#only-unviewed': {checked: false}};
  const stored = [], loads = [];
  const files = [{path: 'a.swift'}, {path: 'b.swift'}, {path: 'c.json'}, {path: 'Assets.xcassets/x.png', kind: 'image'}].map(file => ({kind: 'code', ...file}));
  const context = vm.createContext({state: {files}, tab: 'summary', $: selector => nodes[selector], el: node, hidden: () => false, viewed: () => false,
    hiddenTypes: {all: new Set(), assets: new Set(['png'])}, HIDDEN_TYPES_KEY: 'key', revealedFile: null, run: action => action(), load: async () => loads.push(1),
    localStorage: {setItem: (key, value) => stored.push([key, value])}, ...helpers});
  context.globalThis = context;
  vm.runInContext(filter, context);
  context.renderTypeFilter();
  assert.equal(nodes['#type-filter'].hidden, true, 'Summary has no file types');
  assert.equal(nodes['#type-filter'].open, false);
  context.tab = 'all';
  context.renderTypeFilter();
  assert.equal(nodes['#type-filter'].hidden, false);
  assert.equal(nodes['#type-filter-summary'].textContent, 'File types');
  const labels = () => nodes['#type-filter-options'].children.map(label => label.children[1]);
  assert.deepEqual(labels(), ['All file types', '.swift', '.json']);
  const box = index => nodes['#type-filter-options'].children[index].children[0];
  box(2).checked = false; await box(2).onchange();
  assert.deepEqual([...context.hiddenTypes.all], ['json']);
  assert.deepEqual(stored.at(-1), ['key', '{"all":["json"],"assets":["png"]}']);
  context.renderTypeFilter();
  assert.equal(nodes['#type-filter-summary'].textContent, 'File types · 1 of 2');
  assert.equal(box(0).indeterminate, true);
  box(0).checked = true; await box(0).onchange();
  assert.deepEqual([...context.hiddenTypes.all], []);
  box(0).checked = false; await box(0).onchange();
  assert.deepEqual([...context.hiddenTypes.all].sort(), ['json', 'swift']);
  assert.equal(loads.length, 3);
  context.revealedFile = 'jumped';
  box(1).checked = true; await box(1).onchange();
  assert.equal(context.revealedFile, null, 'Choosing types ends a jump reveal');
});

test('offscreen comparisons preserve height and invalidate late responses across remounts', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const feed = source.slice(source.indexOf('function renderFeed('), source.indexOf('async function selectFile('));
  let observe; const checks = [];
  const main = {replaceChildren() {}, classList: {toggle() {}}};
  const body = {style: {}, isConnected: true, replaceChildren() {}, closest: () => ({dataset: {file: 'snapshot'}}), getBoundingClientRect: () => ({height: 620})};
  const context = vm.createContext({feedObserver: undefined, renderVersion: 0, tab: 'snapshot', state: {files: [{id: 'snapshot'}]},
    $: selector => selector === '#content' ? main : {checked: true}, el: () => ({}), visibleFiles: () => [],
    run: action => action(), renderFile: (file, node, current) => {checks.push(current);},
    IntersectionObserver: class {constructor(callback) {observe = callback;} disconnect() {}},
  });
  vm.runInContext(feed, context); context.renderFeed();
  observe([{target: body, isIntersecting: true}]); assert.equal(checks[0](), true);
  observe([{target: body, isIntersecting: false}]); assert.equal(body.style.height, '620px'); assert.equal(checks[0](), false);
  observe([{target: body, isIntersecting: true}]); assert.equal(checks[0](), false); assert.equal(checks[1](), true);
  context.renderVersion++; assert.equal(checks[1](), false);
});


test('background ranking reorders the feed without replacing cards or moving the selected file', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const reorder = source.slice(source.indexOf('function reorderFeed('), source.indexOf('function updateSelection('));
  const main = {cards: [], scrollTop: 0, append(...cards) {this.cards = cards;}};
  const cards = ['a', 'b', 'c'].map(id => {const card = {dataset: {file: id}, getBoundingClientRect: () => ({top: main.cards.indexOf(card) * 300 - main.scrollTop})}; return card;});
  main.cards = cards;
  const context = vm.createContext({active: 'b', $: () => main, document: {querySelectorAll: () => main.cards}});
  vm.runInContext(reorder, context); context.reorderFeed([{id: 'c'}, {id: 'a'}, {id: 'b'}]);
  assert.deepEqual(main.cards, [cards[2], cards[0], cards[1]]);
  assert.equal(cards[1].getBoundingClientRect().top, 300);
});


test('merge confirmation keeps the reviewed diff identity across background state updates', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const merge = source.slice(source.indexOf('let mergeRevision;'), source.indexOf("document.addEventListener('keydown', event =>"));
  const form = {elements: {title: {}, description: {}, instructions: {}}, querySelector: () => ({disabled: false})};
  const nodes = {'#approve': {}, '#merge-description': {}, '#merge-summary': {}, '#merge-agent-note': {}, '#merge-form': form, '#merge-dialog': {showModal() {}, close() {}},
    '#merge-commits': {replaceChildren(...items) {this.items = items;}}, '#title-label-text': {}, '#description-label-text': {}};
  let submitted, pending;
  const state = {branch: 'feature', target: 'main', agent: {provider: 'codex'}, merge: {revision: 'reviewed-diff', fileCount: 3, draft: {title: '', description: ''}}};
  const demoMissing = demos => Boolean(demos?.uiPaths.length && !demos.total && !demos.skipped);
  const uiChanges = demos => `${demos.uiPaths.length} changed files affect`;
  const commitCount = count => `${count} commit${count === 1 ? '' : 's'}`, el = (tag, className, text) => ({tag, className, textContent: text});
  const context = vm.createContext({state, agentName: () => "Codex", $: selector => nodes[selector], updateChrome() {}, notice() {}, demoMissing, uiChanges, commitCount, el,
    run: action => {pending = action();}, api: async (path, body) => {submitted = body; return state;},
  });
  vm.runInContext(merge, context); nodes['#approve'].onclick();
  assert.equal(form.elements.instructions.value, '');
  form.elements.instructions.value = 'Check the release notes.\nKeep the worktree.';
  state.merge.revision = 'unreviewed-diff';
  nodes['#merge-form'].onsubmit({preventDefault() {}, target: form}); await pending;
  assert.equal(submitted.revision, 'reviewed-diff');
  assert.equal(submitted.instructions, 'Check the release notes.\nKeep the worktree.');
  assert.equal(submitted.description, '');
  assert.match(nodes['#merge-summary'].textContent, /first update from the latest main/);
  assert.doesNotMatch(nodes['#merge-summary'].textContent, /demo/);
  assert.match(nodes['#merge-agent-note'].textContent, /conversation that wrote this change, just like review comments/);
  state.demos = {uiPaths: ['App/Screen.swift', 'App/Row.swift'], total: 0, skipped: null};
  nodes['#approve'].onclick();
  assert.equal(form.elements.instructions.value, '', 'A new confirmation clears instructions from an earlier approval');
  assert.match(nodes['#merge-summary'].textContent, /No demo recording is attached, although 2 changed files affect the app UI\.$/);
  assert.equal(submitted.keepCommits, false);
  assert.equal(submitted.commits, undefined);
  assert.deepEqual([nodes['#merge-commits'].hidden, nodes['#title-label-text'].textContent], [true, 'Commit title']);
  assert.match(nodes['#merge-summary'].textContent, /merge with one final commit/);
  state.demos = null;
  state.merge = {revision: 'series', fileCount: 3, draft: {title: '', description: ''}, keepCommits: true,
    commits: [{commit: 'a'.repeat(40), subject: 'feat(withdraw): amount', merge: false}, {commit: 'b'.repeat(40), subject: '<b>merge</b>', merge: true}]};
  nodes['#approve'].onclick();
  assert.match(nodes['#merge-summary'].textContent, /merge the branch's 2 commits as they are, without squashing them; uncommitted changes are amended into the last commit/);
  assert.equal(nodes['#merge-commits'].hidden, false);
  assert.deepEqual(nodes['#merge-commits'].items.map(item => [item.className, item.textContent]),
    [['', 'aaaaaaaaaaaa feat(withdraw): amount'], ['merge-commit', 'bbbbbbbbbbbb <b>merge</b> (merge commit: the agent rebases it away)']]);
  assert.deepEqual([nodes['#title-label-text'].textContent, nodes['#description-label-text'].textContent], ['Queue title', 'Queue description (not written into the commits)']);
  state.merge = {...state.merge, keepCommits: false};
  nodes['#merge-form'].onsubmit({preventDefault() {}, target: form}); await pending;
  assert.equal(submitted.keepCommits, true, 'The approval carries the mode the person saw, even when the agent changes it meanwhile');
  assert.deepEqual(submitted.commits, ['a'.repeat(40), 'b'.repeat(40)], 'and the series the confirmation listed');
});


test('scoped requests retain their review identity for diff and timing APIs', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf('function scopedPath('), source.indexOf('async function api('));
  const context = vm.createContext({reviewId: 'thread-review', watchedMerge: 'saved-merge', iteration: 'thread'});
  vm.runInContext(fn, context);
  assert.equal(context.scopedPath('file?id=abc'), 'file?id=abc&review=thread-review&merge=saved-merge&iteration=thread');
  assert.equal(context.scopedPath('review-time', null), 'review-time?review=thread-review&merge=saved-merge');
});

test('tool feedback saves without requiring a current diff file or loaded state', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf("$('#feedback-form').onsubmit"), source.indexOf("$('#feedback-export').onclick"));
  const submit = {disabled: false};
  const form = {elements: {text: {value: 'Feedback about the review tool'}}, reset() {}, querySelector: () => submit};
  const nodes = {'#feedback-form': form, '#feedback-submit': submit};
  let pending, submitted;
  const context = vm.createContext({$: selector => nodes[selector], feedbackTab: 'open',
    run: action => {pending = action();}, api: async (path, body) => {submitted = {path, body};}, loadFeedback: async () => {}, notice() {}});
  vm.runInContext(fn, context);
  form.onsubmit({preventDefault() {}, target: form}); await pending;
  assert.equal(submitted.path, 'feedback');
  assert.equal(submitted.body.text, form.elements.text.value);
  assert.equal('file' in submitted.body, false);
});

test('review time pauses for requested, running, merged and saved merge views', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf('function reviewTimePaused('), source.indexOf('function sampleReviewTime('));
  const context = vm.createContext({watchedMerge: null, state: undefined});
  vm.runInContext(fn, context);
  assert.equal(context.reviewTimePaused(), false, 'Timing works before state loads');
  for (const [mergeRequest, job, paused] of [[null, 'idle', false], [{status: 'blocked'}, 'idle', false], [{status: 'cancelled'}, 'idle', false],
    [{status: 'pending'}, 'idle', true], [{status: 'working'}, 'idle', true], [{status: 'merged'}, 'idle', true], [null, 'running', true], [null, 'merged', true], [null, 'failed', false]]) {
    context.state = {mergeRequest, job: {status: job}};
    assert.equal(context.reviewTimePaused(), paused, `${mergeRequest?.status} / ${job}`);
  }
  context.state = {mergeRequest: null, job: {status: 'idle'}};
  context.watchedMerge = 'saved-merge';
  assert.equal(context.reviewTimePaused(), true);
});

test('code search results mark every match without interpreting the line as HTML', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const marked = source.slice(source.indexOf('function markedText('), source.indexOf('async function runCodeSearch('));
  const node = (tag, text = '') => ({tag, text, children: [], append(...items) {this.children.push(...items);}});
  const context = vm.createContext({el: (tag, _className, text) => node(tag, text), document: {createTextNode: text => node('#text', text)}});
  vm.runInContext(marked, context);
  const parts = code => code.children.map(child => [child.tag, child.text]).filter(([, text]) => text);
  assert.deepEqual(parts(context.markedText('<b>Load</b> load', 'load', false)), [['#text', '<b>'], ['mark', 'Load'], ['#text', '</b> '], ['mark', 'load']]);
  assert.deepEqual(parts(context.markedText('Load load', 'load', true)), [['#text', 'Load '], ['mark', 'load']]);
});

test('navigation links follow each language provider and carry the name they resolve', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const mark = source.slice(source.indexOf('// Names declared somewhere'), source.indexOf('function closeDefinitionMenu()'));
  const code = (language, line) => ({dataset: {language}, childNodes: highlightLines([line], language)[0].map(({text, type}) => {
    if (!type) return {nodeType: 3, textContent: text};
    const classes = new Set(['tok-' + type]);
    return {nodeType: 1, textContent: text, dataset: {}, get className() {return [...classes].join(' ');}, classList: {contains: name => classes.has(name), add: name => classes.add(name)}};
  })});
  const swift = code('swift', 'func load(store: Store) { let x = make() }'), elixir = code('elixir', '  def create(a), do: Articles.create(a)'), python = code('python', 'def load(): Store()');
  const context = vm.createContext({Node: {TEXT_NODE: 3}, navigator: {platform: 'MacIntel'}, NAVIGATION, navigationLinks,
    definitionNames: new Map([['swift', new Set(['Store'])], ['elixir', new Set(['Articles', 'Articles.create'])], ['python', new Set(['Store'])]])});
  vm.runInContext(mark, context);
  context.markNavigationLinks({querySelectorAll: selector => [swift, elixir, python].filter(node => selector.includes(`"${node.dataset.language}"`))});
  const linked = node => node.childNodes.filter(child => child.nodeType === 1 && /-link/.test(child.className)).map(child => [child.className.split(' ')[1], child.dataset.name]);
  assert.deepEqual(linked(swift), [['caller-link', 'load'], ['definition-link', 'Store']]);
  assert.deepEqual(linked(elixir), [['caller-link', 'create'], ['definition-link', 'Articles'], ['definition-link', 'Articles.create']]);
  assert.deepEqual(linked(python), []);
});

test('demos tab plays recordings inline, keeps QuickTime as an option and flags UI changes without one', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const demos = source.slice(source.indexOf('// Changed UI paths with neither'), source.indexOf('function renderJob('));
  const node = (tag, className = '', text) => ({tag, className, textContent: text, disabled: false, children: [], dataset: {}, append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}});
  const main = node('main'), requests = [], notices = [];
  const context = vm.createContext({
    $: () => main, el: node, button: (text, action, className) => ({...node('button', className, text), action}), feedObserver: null, renderVersion: 0,
    api: async (path, body) => {requests.push([path, body]); return {opened: body.ids.length};}, notice: text => notices.push(text),
    state: {iterations: [{id: 'one', number: 1}], pendingIteration: {id: 'two'}, demos: {uiPaths: ['App/Screen.swift'], total: 0, skipped: null, recording: null, canOpen: true, items: []}},
  });
  vm.runInContext(demos, context);
  const texts = () => main.children.map(child => child.textContent);
  assert.equal(context.demoMissing(context.state.demos), true);
  context.renderDemos();
  assert.match(texts()[2], /^1 changed file affects the app UI, but no demo is attached/);
  assert.equal(texts().at(-1), 'No demo recordings yet.');
  context.state.demos.skipped = {reason: 'Only renames a type.'};
  assert.equal(context.demoMissing(context.state.demos), false);
  context.renderDemos();
  assert.match(texts()[2], /The agent's reason: Only renames a type\./);
  const demo = (id, iteration, available = true) => ({id, iteration, available, src: `/demo?id=${id}`, title: `Demo ${id}`, durationSeconds: 75.4, bytes: 2_400_000, device: 'App feature', appearance: 'dark', recordedAt: '2026-10-20T10:00:00Z'});
  context.state.demos = {...context.state.demos, total: 3, recording: {title: 'Error state', device: 'App feature'}, items: [demo('a', 'one'), demo('b', 'two'), demo('c', null, false)]};
  context.renderDemos();
  assert.equal(texts()[2], 'Recording “Error state” on App feature…');
  const all = main.children[3].children[0], cards = main.children[4].children;
  assert.equal(all.textContent, 'Open all 3 in QuickTime Player');
  const [player, info, quickTime] = [0, 1, 2].map(index => cards.map(card => card.children[index]));
  assert.deepEqual(player.map(item => [item.tag, item.src]), [['video', '/demo?id=a'], ['video', '/demo?id=b'], ['div', undefined]]);
  assert.equal(player[0].controls && player[0].preload, 'metadata');
  assert.match(player[2].textContent, /missing from the review store/);
  assert.deepEqual(info.map(item => item.children[0].textContent), ['Demo a', 'Demo b', 'Demo c']);
  assert.match(info[0].children[1].textContent, /^1:15 · 2\.4 MB · Iteration 1 · App feature · Dark · /);
  assert.match(info[1].children[1].textContent, /Current interaction/);
  assert.match(info[2].children[1].textContent, /Outside recorded interactions/);
  assert.deepEqual(quickTime.map(item => [item.textContent, item.disabled]), [['Open in QuickTime Player', false], ['Open in QuickTime Player', false], ['Open in QuickTime Player', true]]);
  context.renderDemos();
  assert.equal(main.children[4].children[0].children[0], player[0], 'Re-rendering keeps a playing video element');
  await all.action();
  await quickTime[1].action();
  assert.deepEqual(JSON.parse(JSON.stringify(requests)), [['demos/open', {ids: ['a', 'b']}], ['demos/open', {ids: ['b']}]]);
  assert.deepEqual(notices, ['Opened 2 demos in QuickTime Player.', 'Opened the demo in QuickTime Player.']);
  context.state.demos = {...context.state.demos, canOpen: false, items: [demo('a', 'one')]};
  context.renderDemos();
  const only = main.children.at(-1).children[0];
  assert.equal(only.children[0], player[0]);
  assert.equal(only.children[2].disabled, true);
  assert.equal(only.children[2].title, 'QuickTime Player requires macOS');
  context.state.demos = {...context.state.demos, items: [demo('b', 'two')]};
  context.renderDemos();
  context.state.demos = {...context.state.demos, items: [demo('a', 'one')]};
  context.renderDemos();
  assert.notEqual(main.children.at(-1).children[0].children[0], player[0], 'Players of removed demos are released');
});

test('demo checks list in time order and seek their player; the card names capture conditions, verification and the app log', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const demos = source.slice(source.indexOf('// Changed UI paths with neither'), source.indexOf('function renderJob('));
  const node = (tag, className = '', text) => ({tag, tagName: tag.toUpperCase(), className, textContent: text, disabled: false, children: [], dataset: {}, append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}});
  const main = node('main'), played = [];
  const context = vm.createContext({
    $: () => main, el: (tag, className, text) => {const item = node(tag, className, text); if (tag === 'video') item.play = () => {played.push(item.currentTime); return Promise.resolve();}; return item;},
    button: (text, action, className) => ({...node('button', className, text), action}), feedObserver: null, renderVersion: 0,
    state: {iterations: [], pendingIteration: null, demos: {uiPaths: [], total: 2, skipped: null, recording: null, canOpen: true, items: []}},
  });
  vm.runInContext(demos, context);
  const demo = (id, extra) => ({id, iteration: null, available: true, src: `/demo?id=${id}`, title: `Demo ${id}`, durationSeconds: 20, bytes: 2_000_000, device: 'App feature', appearance: 'dark', recordedAt: '2026-10-20T10:00:00Z', ...extra});
  const checks = [{at: 12.6, text: 'Error banner shows', result: 'fail', detail: 'The banner stayed hidden'}, {at: 6.4, text: 'Total shows $12', result: 'pass'}];
  context.state.demos.items = [demo('a', {checks, statusBar: 'fixed', textSize: 'accessibility-large', verified: 'App 1.2 (45) installed', log: {file: 'a.log', bytes: 48_000, lines: 204}, logSrc: '/demo-log?id=a'}),
    demo('b', {statusBar: 'live', textSize: null, logError: 'Reading the simulator log took longer than 60 s'}), demo('c', {available: false, checks: [{at: 1, text: 'Opens', result: 'pass'}]})];
  context.renderDemos();
  const cards = main.children.at(-1).children, [first, plain, missing] = cards.map(card => card.children[1]);
  const meta = first.children[1];
  assert.match(meta.textContent, /^0:20 · 2\.0 MB · Outside recorded interactions · App feature · Dark · 9:41 status bar · Text accessibility-large · /);
  assert.match(plain.children[1].textContent, /App feature · Dark · \d/, 'A live status bar and the device text size are the default and go unmentioned');
  assert.equal(meta.children[0], ' · ');
  assert.equal(meta.children[1].textContent, '2 checks');
  assert.deepEqual(meta.children[1].children.map(item => item.textContent ?? item), [' · ', '1 failed']);
  assert.equal(meta.children[1].children[1].tag, 'strong', 'The failed count stands out');
  assert.equal(missing.children[1].children[1].textContent, '1 check');
  assert.equal(missing.children[1].children[1].children.length, 0);
  assert.equal(plain.children.length, 3, 'A demo without checks shows no list');
  assert.equal(plain.children[1].children.length, 0);
  assert.deepEqual([first.children[2].className, first.children[2].textContent], ['demo-verified', 'App 1.2 (45) installed']);
  assert.equal(missing.children[2].className, 'demo-checks', 'Unverified demos show no verification line');
  const log = first.children[3];
  assert.deepEqual([log.tag, log.textContent, log.href, log.target, log.rel], ['a', 'App log (204 lines)', '/demo-log?id=a', '_blank', 'noopener']);
  assert.equal(plain.children[2].textContent, 'No app log: Reading the simulator log took longer than 60 s');
  const rows = first.children[4].children;
  assert.deepEqual(rows.map(row => [row.className, row.children[0].textContent, row.children[1].children[0].textContent, row.children[1].children[1]?.textContent, row.children[2].textContent]),
    [['demo-check pass', '✓', 'Total shows $12', undefined, '0:06'], ['demo-check fail', '✕', 'Error banner shows', 'The banner stayed hidden', '0:13']]);
  rows[1].children[2].action();
  rows[0].children[2].action();
  const video = cards[0].children[0];
  assert.deepEqual(played, [12.6, 6.4], 'A timestamp seeks to the exact second and plays');
  assert.equal(video.currentTime, 6.4);
  video.duration = 10.1; played.length = 0;
  rows[1].children[2].action();
  assert.deepEqual([video.currentTime, played], [10.1, []], 'A check after the last frame shows that frame instead of restarting the movie');
  const unavailable = missing.children[2].children[0].children[2];
  assert.equal(unavailable.disabled, true, 'A missing recording has nothing to seek');
});

test('run dialog lists destinations, starts one and summarizes the result', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const runCode = source.slice(source.indexOf('let runDestinations;'), source.indexOf("$('#run').onclick"));
  const node = (tag, className = '', text) => ({tag, className, textContent: text, disabled: false, hidden: false, children: [], append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}});
  const nodes = {'#run-destinations': node('div'), '#run-status': node('div'), '#run-summary': node('span'), '#run-cancel': node('button'), '#run-dialog': {open: false}, '#run-log': node('pre')};
  const requests = [];
  const destinations = [{id: 'PHONE', name: 'My iPhone', kind: 'device', detail: 'iOS 27.0'}, {id: 'SIM', name: 'Simulator', kind: '', detail: ''}];
  const context = vm.createContext({
    $: selector => nodes[selector], el: node, button: (text, action, className) => ({...node('button', className, text), action}), run: action => action(), updateChrome() {},
    api: async (path, body) => {requests.push([path, body]); if (path === 'run/destinations') return {destinations}; return {...context.state, run: {available: true, last: {destination: destinations[0], status: 'running'}}};},
    state: {run: {available: true, last: null}},
  });
  vm.runInContext(runCode, context);
  await context.loadRunDestinations();
  const list = () => nodes['#run-destinations'].children;
  assert.deepEqual(list().map(item => [item.children[0].children.map(child => child.textContent), item.children[1]?.textContent, item.disabled]),
                   [[['My iPhone', 'iOS 27.0'], 'device', false], [['Simulator'], undefined, false]]);
  await list()[0].action();
  assert.deepEqual(JSON.parse(JSON.stringify(requests.at(-1))), ['run', {destination: 'PHONE'}]);
  assert.equal(nodes['#run-summary'].textContent, 'Building and launching on My iPhone…');
  assert.equal(nodes['#run-cancel'].hidden, false);
  assert.deepEqual(list().map(item => item.disabled), [true, true], 'One run at a time');
  const last = status => ({destination: destinations[0], status, exitCode: status === 'failed' ? 65 : 0});
  assert.equal(context.runSummary(last('succeeded')), 'Launched on My iPhone.');
  assert.match(context.runSummary(last('failed')), /failed with exit status 65/);
  assert.match(context.runSummary(last('ended')), /result is unknown/);
  context.state.run = {available: true, last: last('succeeded')};
  context.renderRun();
  assert.deepEqual([nodes['#run-status'].className, nodes['#run-cancel'].hidden, list()[0].disabled], ['succeeded', true, false]);
  context.api = async () => ({destinations: []});
  await context.loadRunDestinations();
  assert.match(list()[0].textContent, /No destinations are available/);
  context.api = async () => {throw new Error('Running the app is not configured.');};
  await context.loadRunDestinations();
  assert.equal(list()[0].textContent, 'Running the app is not configured.');
});


test('comment locations jump to their exact side and line and handle file, stale and missing comments', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf('function commentNode('), source.indexOf('function renderComments('));
  const node = (tag, className, text) => ({tag, className, textContent: text, children: [], append(...items) {this.children.push(...items);}});
  const jumps = [], notices = [];
  const context = vm.createContext({state: {files: [{id: 'file', fingerprint: 'current'}]}, el: node,
    button: (text, action, className) => ({...node('button', className, text), action}),
    showInDiff: async (...args) => jumps.push(args), notice: text => notices.push(text)});
  vm.runInContext(fn, context);
  const comment = {file: 'file', path: '<file>.swift', fingerprint: 'current', side: 'old', line: 20, endLine: 23, text: 'Feedback'};
  const location = data => context.commentNode(data).children.find(child => child.className === 'comment-location');
  const link = location(comment);
  assert.equal(link.textContent, '<file>.swift:20–23');
  assert.equal(link.disabled, false);
  await link.action();
  assert.deepEqual(jumps.at(-1).slice(1), [20, 'old']);
  await location({...comment, side: 'new', resolved: true}).action();
  assert.deepEqual(jumps.at(-1).slice(1), [20, 'new']);
  await location({...comment, side: 'file', line: 0, endLine: 0}).action();
  assert.deepEqual(jumps.at(-1).slice(1), [0, 'file']);
  await location({...comment, fingerprint: 'outdated'}).action();
  assert.deepEqual(jumps.at(-1).slice(1), [0, 'old']);
  assert.match(notices[0], /outdated/);
  assert.equal(location({...comment, file: 'missing'}).disabled, true);
});

test('agent review findings show their reviewer, severity and the author replies', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf('function agentName('), source.indexOf('function queuesMessages('))
    + source.slice(source.indexOf('function commentNode('), source.indexOf('function renderComments('));
  const node = (tag, className, text) => ({tag, className, textContent: text, children: [], dataset: {}, append(...items) {this.children.push(...items);}});
  const context = vm.createContext({state: {files: [{id: 'file', fingerprint: 'current'}]}, el: node,
    button: (text, action, className) => ({...node('button', className, text), action})});
  vm.runInContext(fn, context);
  const comment = {id: 'finding', file: 'file', path: '<file>.swift', fingerprint: 'current', side: 'new', line: 4, endLine: 4, text: 'The limit is never read.',
    severity: 'important', category: 'bugs', author: {kind: 'agent-review', provider: 'claude'}, replies: [{provider: 'codex', text: 'Read it in the interactor.'}]};
  const finding = context.commentNode(comment);
  assert.equal(finding.className, 'comment agent-finding important');
  assert.equal(finding.dataset.content, 'agent-review:finding');
  assert.equal(finding.children.find(child => child.className === 'agent-review-badge').textContent, 'Agent review');
  assert.equal(finding.children.find(child => child.tag === 'small').textContent, 'Claude · important · bugs · new line 4');
  const reply = finding.children.find(child => child.className === 'comment-reply');
  assert.deepEqual(reply.children.map(child => child.textContent), ['Codex replied', 'Read it in the interactor.']);
  const antigravity = context.commentNode({...comment, replies: [{provider: 'antigravity', text: 'Done.'}]});
  assert.equal(antigravity.children.find(child => child.className === 'comment-reply').children[0].textContent, 'Antigravity replied');
  const plain = context.commentNode({...comment, author: undefined, replies: undefined});
  assert.equal(plain.className, 'comment');
  assert.equal(plain.children.some(child => child.className === 'agent-review-badge'), false);
  assert.equal(plain.children.find(child => child.tag === 'small').textContent, 'new line 4');
});

test('the agent review filter keeps human comments and findings anchor at the start of their range', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf('function visibleComments('), source.indexOf('function isSnapshot('));
  const human = {side: 'new', line: 2, endLine: 4}, agent = {...human, author: {kind: 'agent-review'}};
  const control = {checked: false};
  const context = vm.createContext({state: {session: {comments: [human, agent]}}, $: () => control});
  vm.runInContext(fn, context);
  assert.deepEqual(context.visibleComments(), [human, agent]);
  control.checked = true;
  assert.deepEqual(Array.from(context.visibleComments()), [human]);
  assert.equal(context.commentAnchor(agent), 2);
  assert.equal(context.commentAnchor(human), 4);
});

test('diff jumps reveal filtered and viewed files, expand context, and skip text APIs for file comments', async () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const fn = source.slice(source.indexOf('async function showInDiff('), source.indexOf("$('#send-review').onclick"));
  const nodes = {'#source-dialog': {close() {}}, '#search-dialog': {close() {}}, '#show-hidden': {checked: false}, '#only-unviewed': {checked: true}, '#search': {value: 'other'}};
  const requests = [], expanded = new Map(); let loaded = 0;
  const context = vm.createContext({$: selector => nodes[selector], tab: 'comments', hidden: () => true,
    linesFor: async file => requests.push('lines:' + file.id), api: async path => {requests.push(path); return {rows: [], oldCount: 50, newCount: 51};},
    expansions: expanded, expansionKey: file => file.id, contextGaps: () => ['gap'], expandAll: gaps => gaps, load: async () => loaded++,
    revealFile: file => {requests.push('reveal:' + file.id); context.tab = file.image ? 'assets' : 'all';}});
  vm.runInContext(fn, context);
  const file = {id: 'code'};
  await context.showInDiff(file, 40, 'old');
  assert.equal(context.tab, 'all'); assert.equal(context.active, 'code');
  assert.equal(nodes['#show-hidden'].checked, true); assert.equal(nodes['#only-unviewed'].checked, false); assert.equal(nodes['#search'].value, '');
  assert.deepEqual(requests, ['reveal:code', 'lines:code', 'file?id=code']); assert.deepEqual(expanded.get('code'), ['gap']);
  assert.equal(JSON.stringify(context.pendingLine), JSON.stringify({file: 'code', line: 40, side: 'old'}));
  requests.length = 0;
  await context.showInDiff({id: 'image', image: true}, 0, 'file');
  assert.deepEqual(requests, ['reveal:image']); assert.equal(context.pendingLine, null); assert.equal(context.active, 'image'); assert.equal(context.tab, 'assets'); assert.equal(loaded, 2);
});

test('pending diff jumps scroll and flash the matching row on either side', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const start = source.indexOf("  if (pendingLine?.file === file.id)");
  const fn = source.slice(start, source.indexOf('  requestAnimationFrame(syncSelection);', start));
  for (const side of ['old', 'new']) {
    let selector, scrolled = false, flashed;
    const row = {scrollIntoView: options => {assert.equal(options.block, 'center'); scrolled = true;}};
    const context = vm.createContext({file: {id: 'code'}, pendingLine: {file: 'code', line: 40, side},
      main: {querySelector: value => {selector = value; return row;}}, flash: node => {flashed = node;}});
    vm.runInContext(fn, context);
    assert.equal(selector, `.diff-row[data-${side}="40"]`); assert.equal(scrolled, true); assert.equal(flashed, row); assert.equal(context.pendingLine, null);
  }
});

test('the ranking label says why files kept fallback scores', () => {
  const source = readFileSync(new URL('../app.mjs', import.meta.url), 'utf8');
  const context = {};
  vm.runInNewContext(source.slice(source.indexOf('function rankingLabel('), source.indexOf('function updateChrome(')) + 'this.rankingLabel = rankingLabel;', context);
  const files = [{scorer: 'Jev'}, {scorer: 'Fallback'}, {scorer: 'Fallback'}, {scorer: 'Fallback'}];
  assert.equal(context.rankingLabel(files, {status: 'running', fallbacks: 0, reasons: {}}), 'Jev evaluating · 1/4');
  assert.equal(context.rankingLabel(files, {status: 'done', fallbacks: 0, reasons: {}}), 'Jev · 1/4 scored');
  assert.equal(context.rankingLabel(files, {status: 'done', fallbacks: 3, reasons: {'TLS certificate not trusted': 3}}), 'Jev · 1/4 scored · 3 fallback: TLS certificate not trusted');
  assert.equal(context.rankingLabel(files, {status: 'done', fallbacks: 3, reasons: {'HTTP 503': 2, 'sensitive diff kept local': 1}}), 'Jev · 1/4 scored · 3 fallback: 2 HTTP 503, 1 sensitive diff kept local');
  assert.equal(context.rankingLabel(files, {status: 'done', fallbacks: 3}), 'Jev · 1/4 scored · 3 fallback');
});
