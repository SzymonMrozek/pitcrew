import test from 'node:test';
import assert from 'node:assert/strict';
import {queueLabel, renderQueue, mountQueue} from '../queue.mjs';

function element(tag) {
  return {tag, children: [], append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}};
}

test('queue cards display all states and keep untrusted titles and paths as text', () => {
  globalThis.document = {createElement: element, createDocumentFragment: () => element('fragment')};
  try {
    const root = element('root');
    const entry = {id: 'abc', sessionId: 'other-review', title: '<script>title</script>', branch: 'feature', target: 'main', phase: 'waiting', status: 'pending', position: 2,
      requestedAt: '2026-10-13T10:00:00Z', changedPaths: ['<img src=x>'], snapshotRef: 'refs/local-review/queue/abc', snapshotBase: 'base'};
    renderQueue(root, {pending: [entry], attention: [], recent: []}, 'token');
    const nodes = [], walk = node => {nodes.push(node); node.children.forEach(walk);}; walk(root);
    assert.ok(nodes.some(node => node.textContent === entry.title));
    assert.ok(nodes.some(node => node.textContent === '<img src=x>'));
    assert.ok(nodes.some(node => node.href === '/?merge=abc&review=other-review#token'));
    assert.equal(queueLabel(entry), 'Waiting to be prepared');
    assert.equal(queueLabel({...entry, phase: 'ready'}), 'Ready · #2');
    for (const phase of ['preparing', 'stopped', 'batching', 'merging', 'merged', 'blocked']) assert.ok(queueLabel({...entry, phase}));
    assert.ok(nodes.some(node => node.textContent === 'No recorded merges yet.'));
    assert.ok(!nodes.some(node => /last attempt stopped/.test(node.textContent ?? '')));
    renderQueue(root, {pending: [{...entry, phase: 'stopped', stoppedAt: '2026-10-13T10:30:00Z'}], attention: [], recent: []}, 'token');
    nodes.length = 0; walk(root);
    assert.ok(nodes.some(node => /^The last attempt stopped .*Other approvals merge meanwhile\.$/.test(node.textContent ?? '')));
  } finally {delete globalThis.document;}
});

test('keep-commits approvals list the commits they land instead of one squashed commit', () => {
  globalThis.document = {createElement: element, createDocumentFragment: () => element('fragment')};
  try {
    const root = element('root');
    const waiting = {id: 'abc', branch: 'withdraw', target: 'main', phase: 'waiting', status: 'pending', position: 1, requestedAt: '2026-10-13T10:00:00Z', keepCommits: true,
      commits: [{commit: 'a'.repeat(40), subject: 'feat(withdraw): amount'}, {commit: 'b'.repeat(40), subject: 'feat(withdraw): <review>'}]};
    const merged = {...waiting, id: 'def', phase: 'merged', status: 'merged', finishedAt: '2026-10-13T11:00:00Z', mergedCommits: [{commit: 'c'.repeat(40), subject: 'feat(withdraw): amount'}]};
    const squashed = {...waiting, id: 'ghi', keepCommits: false};
    renderQueue(root, {pending: [waiting, squashed], attention: [], recent: [merged]}, 'token');
    const nodes = [], walk = node => {nodes.push(node); node.children.forEach(walk);}; walk(root);
    const texts = nodes.map(node => node.textContent);
    assert.ok(texts.includes('Lands as 2 commits, not squashed'));
    assert.ok(texts.includes('aaaaaaaaaaaa feat(withdraw): amount\nbbbbbbbbbbbb feat(withdraw): <review>'));
    assert.ok(texts.includes('Landed as 1 commit, not squashed'));
    assert.equal(texts.filter(text => /commits?, not squashed/.test(text ?? '')).length, 2, 'A squashing approval shows no series');
  } finally {delete globalThis.document;}
});

test('queue offers a push once empty or after a waiting approval and shows its result', () => {
  globalThis.document = {createElement: element, createDocumentFragment: () => element('fragment')};
  try {
    const nodes = root => {const all = [], walk = node => {all.push(node); node.children.forEach(walk);}; walk(root); return all;};
    const scheduled = [], cancelled = [], restarted = [], actions = {schedule: after => scheduled.push(after), cancel: () => cancelled.push(true), restart: id => restarted.push(id)};
    const entry = {id: 'abc', title: 'Feature', branch: 'feature', target: 'main', phase: 'waiting', status: 'pending', position: 1, requestedAt: '2026-12-01T10:00:00Z'};
    const blocked = {...entry, id: 'blocked', status: 'blocked', phase: 'blocked'};
    const root = element('root');
    const pushDestinations = {main: 'origin/main'};
    renderQueue(root, {pending: [entry], attention: [blocked], recent: [], push: null, pushDestinations}, 'token', actions);
    let all = nodes(root), buttons = all.filter(node => node.tag === 'button');
    assert.deepEqual(buttons.map(node => node.textContent), ['Push main to origin/main when the queue is empty', 'Push after this', 'Restart merge']);
    assert.equal(buttons[1].title, 'Push main to origin/main once this approval leaves the queue');
    buttons.forEach(button => button.onclick());
    assert.deepEqual(scheduled, [null, 'abc']);
    assert.deepEqual(restarted, ['blocked']);
    renderQueue(root, {pending: [], attention: [{...blocked, restartBlocker: 'Its worktree is gone.'}], recent: [], push: null, pushDestinations}, 'token', actions);
    assert.ok(!nodes(root).some(node => node.textContent === 'Restart merge'));
    assert.ok(nodes(root).some(node => node.textContent === 'Its worktree is gone.'), 'The reason replaces the button');
    renderQueue(root, {pending: [], attention: [], recent: [], push: null, pushDestinations: {main: null}}, 'token', actions);
    assert.equal(nodes(root).find(node => node.tag === 'button').disabled, true, 'No destination, no push');
    const push = {status: 'scheduled', after: 'abc', afterTitle: 'Feature', target: 'main', remote: 'origin', branch: 'main'};
    renderQueue(root, {pending: [entry], attention: [], recent: [], push}, 'token', actions);
    all = nodes(root);
    assert.ok(all.some(node => node.textContent === 'Pushes main to origin/main after Feature leaves the queue.'));
    assert.ok(all.some(node => node.textContent === 'Push scheduled after this'));
    all.find(node => node.textContent === 'Cancel scheduled push').onclick();
    assert.equal(cancelled.length, 1);
    renderQueue(root, {pending: [], attention: [], recent: [], push: {...push, after: null, status: 'scheduled'}}, 'token', actions);
    assert.deepEqual(nodes(root).filter(node => node.tag === 'button').map(node => node.textContent), ['Cancel scheduled push']);
    renderQueue(root, {pending: [entry], attention: [], recent: [], push: {...push, status: 'pushing', commit: '0123456789'}}, 'token', actions);
    all = nodes(root);
    assert.ok(all.some(node => node.textContent === 'Pushing main to origin/main at 01234567…'));
    assert.equal(all.filter(node => node.tag === 'button').length, 0, 'No new schedule while a push runs');
    renderQueue(root, {pending: [], attention: [], recent: [], push: {...push, status: 'failed', log: '<rejected>', finishedAt: '2026-12-01T11:00:00Z'}}, 'token', actions);
    all = nodes(root);
    assert.ok(all.some(node => node.textContent === '<rejected>'));
    assert.ok(all.some(node => node.textContent === 'Push main to origin now'));
  } finally {delete globalThis.document;}
});

test('the queue shows whether main may be pushed and what a due push waits for', () => {
  globalThis.document = {createElement: element, createDocumentFragment: () => element('fragment')};
  try {
    const nodes = root => {const all = [], walk = node => {all.push(node); node.children.forEach(walk);}; walk(root); return all;};
    const texts = state => {const root = element('root'); renderQueue(root, {pending: [], attention: [], recent: [], push: null, ...state}, 'token'); return nodes(root).map(node => node.textContent);};
    const check = {target: 'main', commit: '0123456789abcdef', status: 'running', summary: 'E2E is running: 14 flows'};
    assert.ok(!texts({}).some(text => /check/.test(text ?? '')), 'A repository without a check shows none');
    const push = {status: 'scheduled', after: null, target: 'main', remote: 'origin', branch: 'main', waitingFor: check.summary};
    let shown = texts({targetCheck: check, push});
    for (const text of ['main at 01234567', 'Its check is running.', 'Pushes main to origin/main as soon as its check passes.']) assert.ok(shown.includes(text), text);
    assert.equal(shown.filter(text => text === check.summary).length, 1, 'The same reason is not repeated');
    assert.ok(texts({targetCheck: check, push: {...push, waitingFor: 'Waiting for an older commit'}}).includes('Waiting for an older commit'));
    shown = texts({targetCheck: {...check, status: 'failed', summary: '<b>LoginFlowTests</b>'}});
    assert.ok(shown.includes('<b>LoginFlowTests</b>') && shown.includes('Its check failed. It is not pushed until a check passes.'));
    const failure = {target: 'main', commit: check.commit, status: 'failed', summary: 'LoginFlowTests failed'};
    shown = texts({targetCheck: failure, push: {...push, waitingFor: undefined, status: 'failed', log: failure.summary}});
    assert.equal(shown.filter(text => text === failure.summary).length, 1, 'A push its check stopped does not repeat why');
    assert.ok(texts({targetCheck: failure, push: {...push, status: 'failed', log: 'remote: rejected'}}).includes('remote: rejected'));
    assert.ok(texts({targetCheck: {...check, status: 'passed'}}).includes('Its check passed, so it can be pushed.'));
  } finally {delete globalThis.document;}
});

test('a restart tells the page around the queue only once the server accepted it', async () => {
  const originalFetch = globalThis.fetch, originalInterval = globalThis.setInterval;
  const root = element('root'), blocked = {id: 'abc', branch: 'feature', target: 'main', phase: 'blocked', status: 'blocked', requestedAt: '2026-12-08T10:00:00Z'};
  root.hasAttribute = () => false;
  globalThis.document = {createElement: element, createDocumentFragment: () => element('fragment')};
  globalThis.setInterval = () => {};
  let ok = false, restarts = 0, error;
  globalThis.fetch = async (url, options) => {
    if (options.method === 'POST') assert.deepEqual([url, options.body], ['/api/queue/restart', '{"id":"abc"}']);
    return {ok: ok || options.method !== 'POST', json: async () => ok ? {pending: [], attention: [], recent: []} : {error: 'Still stopping', pending: [], attention: [blocked], recent: []}};
  };
  try {
    await mountQueue(root, 'secret', value => {error = value;}, () => true, () => restarts++)();
    const all = [], walk = node => {all.push(node); node.children.forEach(walk);}; walk(root);
    const button = all.find(node => node.textContent === 'Restart merge');
    await button.onclick(); assert.equal(error.message, 'Still stopping'); assert.equal(restarts, 0);
    ok = true;
    await button.onclick(); assert.equal(error, null); assert.equal(restarts, 1);
  } finally {
    globalThis.fetch = originalFetch; globalThis.setInterval = originalInterval; delete globalThis.document;
  }
});

test('queue polling reads only queue status, preserves unchanged cards and pauses when hidden', async () => {
  const originalFetch = globalThis.fetch, originalInterval = globalThis.setInterval;
  let poll, calls = 0, renders = 0, error;
  const root = element('root'); root.hasAttribute = () => false; root.closest = () => ({open: true});
  root.replaceChildren = () => renders++;
  globalThis.document = {visibilityState: 'visible', createElement: element, createDocumentFragment: () => element('fragment')};
  globalThis.setInterval = fn => {poll = fn;};
  globalThis.fetch = async (url, options) => {
    calls++; assert.equal(url, '/api/queue'); assert.equal(options.headers['X-Review-Token'], 'secret');
    return {ok: true, json: async () => ({pending: [], attention: [], recent: []})};
  };
  try {
    const refresh = mountQueue(root, 'secret', value => {error = value;});
    await refresh(); await refresh();
    assert.equal(calls, 2); assert.equal(renders, 1); assert.equal(error, null);
    globalThis.document.visibilityState = 'hidden'; poll(); assert.equal(calls, 2);
    globalThis.fetch = async () => ({ok: false, json: async () => ({error: 'Token rejected'})});
    await refresh(); assert.equal(error.message, 'Token rejected'); assert.equal(renders, 1);
  } finally {
    globalThis.fetch = originalFetch; globalThis.setInterval = originalInterval; delete globalThis.document;
  }
});
