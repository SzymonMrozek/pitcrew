import test from 'node:test';
import assert from 'node:assert/strict';
import {ago, groupReviews, renderReviews, reviewDetail, reviewHref, reviewSummary, updateReviewDetails} from '../overview.mjs';

const now = Date.parse('2026-12-05T12:00:00Z');
const review = (state, extra = {}) => ({sessionId: `${state}-review`, branch: `claude/${state}`, title: `Title ${state}`, state, iterations: 2,
  latest: {id: 'iteration-2', number: 2, finishedAt: '2026-12-05T11:48:00Z', answersReview: false}, openComments: 0, ...extra});

function element(tag) {
  return {tag, children: [], dataset: {}, append(...items) {this.children.push(...items);}, replaceChildren(...items) {this.children = items;}};
}

test('reviews group in the menu bar order and unknown states wait for the person', () => {
  const groups = groupReviews([review('open'), review('merging'), review('answering'), review('ready'), review('attention'), review('later-state'), review('working')]);
  assert.deepEqual(groups.map(item => item.group.title), ['Ready for review', 'Needs attention', 'Agent working', 'In merge queue', 'Waiting for you']);
  assert.deepEqual(groups[2].reviews.map(item => item.state), ['answering', 'working']);
  assert.deepEqual(groups[4].reviews.map(item => item.state), ['open', 'later-state']);
});

test('a ready review opens its new interaction and any other the whole branch', () => {
  assert.equal(reviewHref(review('ready'), 'token'), '/?review=ready-review&iteration=iteration-2#token');
  assert.equal(reviewHref(review('open'), 'token'), '/?review=open-review#token');
  assert.equal(reviewHref(review('ready', {latest: null}), 'token'), '/?review=ready-review#token');
});

test('details say what each review waits for', () => {
  assert.equal(reviewDetail(review('ready'), now), 'Iteration 2 · finished 12m ago · claude/ready');
  assert.equal(reviewDetail(review('ready', {latest: {id: 'x', answersReview: true, finishedAt: '2026-12-05T11:59:55Z'}}), now), 'Answered your review · finished just now · claude/ready');
  assert.equal(reviewDetail(review('working', {pending: {startedAt: '2026-12-05T09:30:00Z'}}), now), 'Agent started 2h 30m ago · claude/working');
  assert.equal(reviewDetail(review('answering'), now), 'Review sent · claude/answering');
  assert.equal(reviewDetail(review('answering', {handoff: {kind: 'discard', sentAt: '2026-12-05T11:00:00Z'}}), now), 'Discard requested 1h ago · claude/answering');
  assert.equal(reviewDetail(review('merging'), now), 'Approved · claude/merging');
  assert.equal(reviewDetail(review('attention', {merge: {status: 'blocked', summary: '\n  Tests failed\nmore'}}), now), 'Tests failed');
  assert.equal(reviewDetail(review('attention', {handoff: {status: 'failed', summary: ''}}), now), 'claude/attention');
  assert.equal(reviewDetail(review('open', {openComments: 1}), now), 'Iteration 2 · 1 open comment · claude/open');
  assert.equal(ago('not a date', now), '');
  assert.equal(ago('2026-12-03T10:00:00Z', now), '2d 2h ago');
});

test('the summary counts what needs the person first', () => {
  assert.equal(reviewSummary([]), 'No active reviews');
  assert.equal(reviewSummary([review('ready'), review('ready'), review('working'), review('open')]), '2 ready · 1 working');
  assert.equal(reviewSummary([review('open'), review('merging')]), '2 open');
});

test('rows keep untrusted titles as text and link with the token', () => {
  globalThis.document = {createElement: element, createDocumentFragment: () => element('fragment')};
  try {
    const root = element('root');
    renderReviews(root, [review('ready', {title: '<img src=x onerror=alert(1)>'})], 'token', now);
    const nodes = [], walk = item => {nodes.push(item); item.children.forEach(walk);}; walk(root);
    assert.ok(nodes.some(item => item.textContent === '<img src=x onerror=alert(1)>'));
    assert.ok(nodes.some(item => item.href === '/?review=ready-review&iteration=iteration-2#token' && item.dataset.group === 'ready'));
    const ready = review('ready');
    const details = renderReviews(root, [ready], 'token', now), rows = root.children;
    updateReviewDetails(details, [ready], now + 60_000);
    assert.equal(details.get('ready-review').textContent, 'Iteration 2 · finished 13m ago · claude/ready');
    assert.equal(root.children, rows, 'Updating times keeps the rows a tap may be landing on');
    renderReviews(root, [], 'token', now);
    assert.match(root.children[0].children[0].textContent, /No active reviews/);
  } finally {delete globalThis.document;}
});
