import test from 'node:test';
import assert from 'node:assert/strict';
import {
  counts,
  VIEWS,
  actions, attachmentSource, calibration, canMessage, diagramSource, gateSummary, highlightRanges, identifier, itemLink, listed, pageQuery, pageState, occurrenceAt, refLink, relative, resumeCommand, safeUrl,
  redrawWaits, scoreParts, shortRef, stages, subtaskRows, turnLabel, viewOf, waitingFor,
} from '../view.mjs';

const triaged = (questions = []) => ({ status: 'finished', questions });

test('items land in the view for their state', () => {
  assert.equal(viewOf({ state: 'plan-ready' }), 'inbox');
  assert.equal(viewOf({ state: 'triaging' }), 'active');
  assert.equal(viewOf({ state: 'elsewhere' }), 'closed');
});

test('a view lists urgent groups first and higher scores first inside a group', () => {
  const groups = listed([
    { id: 'a', state: 'needs-you', score: { value: 0.4 }, updatedAt: '2' },
    { id: 'b', state: 'needs-you', score: { value: 0.9 }, updatedAt: '1' },
    { id: 'c', state: 'plan-ready', updatedAt: '3' },
    { id: 'd', state: 'ready', score: { value: 1 }, updatedAt: '3' },
  ], 'inbox');
  assert.deepEqual(groups.map((group) => group.state), ['plan-ready', 'needs-you']);
  assert.deepEqual(groups[1].items.map((item) => item.id), ['b', 'a']);
});

test('plan replies and answers live in the page, so the action bar offers the decisions', () => {
  assert.deepEqual(actions({ state: 'needs-you', triage: triaged(['Which?']) }), ['start', 'build', 'retriage', 'snooze', 'dismiss']);
  assert.deepEqual(actions({ state: 'plan-ready' }), ['approve', 'dismiss']);
  assert.deepEqual(actions({ state: 'covered' }), ['dismiss', 'start', 'build', 'retriage']);
  assert.deepEqual(actions({ state: 'replying' }), ['stop']);
  assert.deepEqual(actions({ state: 'failed', triage: { status: 'failed' } }), ['retriage', 'dismiss']);
});

test('a copied link opens the page on its task with the token in the fragment', () => {
  const link = new URL(itemLink('http://127.0.0.1:8741', 'abcdef123456', 'to-ken_1'));
  assert.equal(link.searchParams.get('item'), 'abcdef123456');
  assert.equal(link.hash, '#to-ken_1');
  assert.equal(link.search.includes('to-ken_1'), false);
});

test('identifiers come from the source', () => {
  assert.equal(identifier({ id: 'abcdef123456', source: 'sentry', signal: { shortId: 'APP-13' } }), 'APP-13');
  assert.equal(identifier({ id: 'abcdef123456', source: 'superwhisper' }), 'MTG-ABCD');
  assert.equal(identifier({ id: 'abcdef123456', source: 'manual' }), 'TSK-ABCD');
});

test('the track shows where an item stopped', () => {
  const status = (item) => stages(item).map((stage) => stage.status).join(' ');
  assert.equal(status({ state: 'ready' }), 'done waiting todo todo todo todo');
  assert.equal(status({ state: 'implementing' }), 'done done done current todo todo');
  assert.equal(status({ state: 'failed', kickoff: {} }), 'done done failed todo todo todo');
  assert.equal(status({ state: 'done' }), 'done done done done done done');
});

test('only web links become links', () => {
  assert.equal(safeUrl('https://sentry.example/issues/1/'), 'https://sentry.example/issues/1/');
  assert.equal(safeUrl('javascript:alert(1)'), null);
  assert.equal(safeUrl('Sources/Foo.swift:10'), null);
});

test('refs link into the repository', () => {
  const web = 'https://github.com/org/app';
  assert.equal(refLink('Sources/Foo Bar.swift:10-12', web), null);
  assert.equal(refLink('Sources/Foo.swift:10-12', web), 'https://github.com/org/app/blob/main/Sources/Foo.swift#L10-L12');
  assert.equal(refLink('Modules/Home/', web, 'dev'), 'https://github.com/org/app/tree/dev/Modules/Home');
  assert.equal(refLink('proto/Makefile', web), 'https://github.com/org/app/blob/main/proto/Makefile');
  assert.equal(refLink('8e4d98be3', web), 'https://github.com/org/app/commit/8e4d98be3');
  assert.equal(refLink('Sources/Foo.swift', 'https://gitlab.com/org/app'), 'https://gitlab.com/org/app/-/blob/main/Sources/Foo.swift');
  assert.equal(refLink('Sources/Foo.swift', ''), null);
  assert.equal(refLink('https://example.com/x', ''), 'https://example.com/x');
  assert.equal(refLink('javascript:alert(1)', web), null);
});

test('long paths show their last two parts', () => {
  assert.equal(shortRef('Modules/UIComponents/Search/Sources/Layout.swift:12'), '…/Sources/Layout.swift:12');
  assert.equal(shortRef('Sources/Foo.swift'), 'Sources/Foo.swift');
  assert.equal(shortRef('https://example.com/a/b/c'), 'https://example.com/a/b/c');
});

test('score parts carry their weights', () => {
  assert.deepEqual(scoreParts({ value: 0.7, agent: 0.8, signal: 0.55 }).map((part) => [part.key, part.weight]), [['agent', 0.6], ['signal', 0.4]]);
  assert.deepEqual(scoreParts({ value: 0.8, agent: 0.8, formula: 'agent' }).map((part) => part.weight), [1]);
  assert.deepEqual(scoreParts({ value: 0, agent: 0.9, formula: 'not for this repository' }), []);
});

test('quoted comments are found across whitespace and never overlap', () => {
  const text = 'Goal\nFix the   crash in Home. Fix the crash later.';
  const ranges = highlightRanges(text, [{ id: 'a', quote: 'Goal Fix the crash' }, { id: 'b', quote: 'Fix the crash', occurrence: 1 },
    { id: 'c', quote: 'missing' }, { id: 'd', quote: 'Fix the crash' }]);
  assert.deepEqual(ranges.map((range) => [range.comments.map((c) => c.id), text.slice(range.start, range.end), range.start]),
    [[['a'], 'Goal\nFix the   crash', 0], [['b'], 'Fix the crash', 30]]);
});

test('a comment keeps the occurrence it was made on, and comments on one fragment share it', () => {
  const text = 'fix the crash. Then fix the crash.';
  assert.equal(occurrenceAt(text, 'fix the crash', 20), 1);
  assert.equal(occurrenceAt(text, 'fix the crash', 0), 0);
  const ranges = highlightRanges(text, [{ id: 'a', quote: 'fix the crash', occurrence: 1 }, { id: 'b', quote: 'fix the crash', occurrence: 1 }]);
  assert.deepEqual(ranges.map((range) => [range.comments.map((c) => c.id), range.start]), [[['a', 'b'], 20]]);
});

test('flowcharts get the page colors for new and changed nodes', () => {
  assert.match(diagramSource('flowchart LR\n  A:::new --> B', false), /classDef new .*\nclassDef changed/);
  assert.equal(diagramSource('sequenceDiagram\n  A->>B: x', true), 'sequenceDiagram\n  A->>B: x');
});

test('calibration counts taken and dismissed items per band', () => {
  const bands = calibration([
    { state: 'done', score: { value: 0.85 }, kickoff: {} },
    { state: 'dismissed', score: { value: 0.9 } },
    { state: 'ready', score: { value: 0.95 } },
    { state: 'dismissed', score: { value: 0.1 } },
  ]);
  assert.deepEqual(bands[4], { low: 0.8, high: 1, taken: 1, dismissed: 1, decided: 2, share: 0.5 });
  assert.equal(bands[0].dismissed, 1);
});

test('gate summary counts what blocks a start', () => {
  assert.equal(gateSummary([{ check: 'Host has room', ok: false }, { check: 'No duplicate found', ok: true }]), 'Waits on 1 of 2 checks');
  assert.equal(gateSummary([{ check: 'x', ok: true }]), 'Would start on its own');
});

test('relative times are short', () => {
  const now = Date.parse('2026-12-17T12:00:00Z');
  assert.equal(relative('2026-12-17T11:58:00Z', now), '2m');
  assert.equal(relative((now - 3 * 86400 * 1000) / 1000, now), '3d');
});

test('resume command quotes the worktree path', () => {
  assert.equal(resumeCommand({ kickoff: { worktree: "/w/it's", session: 's1' } }), "cd '/w/it'\\''s' && claude --resume s1");
  assert.equal(resumeCommand({ kickoff: { cwd: '/repo', worktree: '/w/x', session: 's2' } }), "cd '/repo' && claude --resume s2");
  assert.equal(resumeCommand({ kickoff: {} }), null);
});

test('a split item waits for the person to start its subtasks, each linked to the item it became', () => {
  assert.equal(viewOf({ state: 'split' }), 'inbox');
  assert.deepEqual(actions({ state: 'split' }), ['retriage', 'snooze', 'dismiss']);
  const twoParts = { status: 'finished', questions: ['Which?'], subtasks: [{ title: 'One' }, { title: 'Two' }] };
  assert.deepEqual(actions({ state: 'needs-you', triage: twoParts }), ['retriage', 'snooze', 'dismiss']);
  assert.deepEqual(actions({ state: 'ready', triage: { ...twoParts, subtasks: [{ title: 'One' }] } }), ['start', 'build', 'retriage', 'snooze', 'dismiss']);
  assert.equal(identifier({ id: 'abcd1234ef56', source: 'subtask' }), 'SUB-ABCD');
  const parent = { id: 'p', triage: { subtasks: [{ title: 'Backup codes', item: 'c1' }, { title: 'Agents' }] } };
  const items = [parent, { id: 'c1', parent: 'p', state: 'planning' }, { id: 'old', parent: 'p', state: 'done' }, { id: 'x', state: 'ready' }];
  const { rows, earlier } = subtaskRows(parent, items);
  assert.deepEqual(rows.map((row) => [row.index, row.child && row.child.id]), [[0, 'c1'], [1, null]]);
  assert.deepEqual(earlier.map((item) => item.id), ['old']);
});

test('every start offers planning first or implementing straight away', () => {
  for (const state of ['ready', 'needs-you', 'covered']) {
    const shown = actions({ state, triage: triaged() });
    assert.equal(shown.indexOf('build'), shown.indexOf('start') + 1, state);
  }
  assert.deepEqual(actions({ state: 'failed', triage: triaged() }).slice(0, 2), ['start', 'build']);
});

test('the session takes a message only between runs, once it has had one', () => {
  const kickoff = { session: 'sid', log: '/logs/a.log' };
  for (const state of ['plan-ready', 'in-review', 'failed']) assert.equal(canMessage({ state, kickoff }), true, state);
  for (const state of ['planning', 'implementing', 'replying', 'ready', 'done']) assert.equal(canMessage({ state, kickoff }), false, state);
  assert.equal(canMessage({ state: 'failed', kickoff: { session: 'sid' } }), false);
  assert.equal(canMessage({ state: 'failed' }), false);
});

test('an answer stays on the step the item waited on', () => {
  const current = (item) => stages(item).find((stage) => stage.status === 'current')?.title;
  assert.equal(current({ state: 'replying', kickoff: { waiting: 'plan-ready', plan: 'x' } }), 'Plan');
  assert.equal(current({ state: 'replying', kickoff: { waiting: 'in-review', plan: 'x' } }), 'Review');
  assert.equal(current({ state: 'replying', kickoff: { waiting: 'failed', plan: 'x' } }), 'Build');
  assert.equal(stages({ state: 'failed', kickoff: { direct: true } }).find((stage) => stage.status === 'failed').title, 'Build');
  assert.deepEqual(stages({ state: 'in-review', kickoff: { direct: true } }).map((stage) => stage.status), ['done', 'done', 'skipped', 'done', 'waiting', 'todo']);
});

test('the address says which task is open and whether it has the page to itself', () => {
  assert.equal(itemLink('http://127.0.0.1:8740', 'a1', 'tok', true), 'http://127.0.0.1:8740/?item=a1&full=1#tok');
  assert.deepEqual(pageState(pageQuery('a1', true)), { selected: 'a1', full: true });
  assert.deepEqual(pageState(pageQuery('a1')), { selected: 'a1', full: false });
  assert.deepEqual(pageState(pageQuery(null, true)), { selected: null, full: false });
  for (const panel of ['new', 'calibration']) assert.equal(pageState(`?item=${panel}&full=1`).full, false, panel);
});

test('a work item goes by its GitLab number', () => {
  assert.equal(identifier({ id: 'abcdef', source: 'gitlab', signal: { iid: 58 } }), 'GL-58');
});

test('each run in the conversation says who sent it', () => {
  assert.deepEqual(turnLabel({ phase: 'message', prompt: 'Why the cache?' }), { who: 'you', label: 'You' });
  assert.equal(turnLabel({ phase: 'revise', prompt: 'Revise the plan.' }).label, 'You replied to the plan');
  assert.equal(turnLabel({ phase: 'plan', prompt: 'The person replied to your plan: no' }).label, 'You replied to the plan');
  assert.equal(turnLabel({ phase: 'implement', prompt: 'The person approved your plan. Implement it' }).label, 'You approved the plan');
  assert.equal(turnLabel({ phase: 'implement', prompt: "You're starting work" }).who, 'inbox');
  assert.equal(turnLabel({ phase: 'plan', prompt: "You're starting work" }).label, 'The inbox asked Claude to plan it');
});

test('an attachment says where it came from', () => {
  assert.equal(attachmentSource({ source: 'folder' }), "In the task's folder");
  assert.equal(attachmentSource({ source: 'conversation' }), 'Written during the conversation');
  assert.match(attachmentSource({ source: 'conversation', missing: true }), /Deleted/);
});

test('a redraw the person asked for never waits, a background one waits while they type, select or comment', () => {
  const idle = { typing: false, composing: null, selecting: null };
  for (const held of [{ typing: true }, { composing: 'a1' }, { selecting: { quote: 'x' } }]) {
    assert.equal(redrawWaits(true, { ...idle, ...held }), false);
    assert.equal(redrawWaits(false, { ...idle, ...held }), true);
  }
  assert.equal(redrawWaits(false, idle), false);
});

test('a held run says what it waits for only while it is active', () => {
  const waiting = { missing: [{ name: 'Figma', reason: 'needs you to sign in' }], nextCheck: 1798020000 };
  const shown = waitingFor({ state: 'planning', kickoff: { waitingFor: waiting } });
  assert.deepEqual(shown.missing, waiting.missing);
  assert.equal(shown.checking, false);
  assert.match(shown.next, /^at /);
  assert.equal(waitingFor({ state: 'failed', kickoff: { waitingFor: waiting } }), null);
  assert.equal(waitingFor({ state: 'planning', kickoff: {} }), null);
  const needsYou = VIEWS.find((view) => view.title === 'Needs you').key;
  const item = { id: 'a', state: 'planning', kickoff: { waitingFor: waiting } };
  assert.deepEqual([listed([item], needsYou).length, listed([item], 'active').length, counts([item])[needsYou]], [1, 0, 1]);
  item.kickoff = {};
  assert.deepEqual([listed([item], needsYou).length, listed([item], 'active').length], [0, 1]);
});
