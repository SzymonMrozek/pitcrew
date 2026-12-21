import {mountQueue} from './queue.mjs';

const node = (tag, text, className) => {const result = document.createElement(tag); if (text !== undefined) result.textContent = text; if (className) result.className = className; return result;};

export const REVIEW_GROUPS = [
  {key: 'ready', title: 'Ready for review', states: ['ready']},
  {key: 'attention', title: 'Needs attention', states: ['attention']},
  {key: 'working', title: 'Agent working', states: ['working', 'answering']},
  {key: 'merging', title: 'In merge queue', states: ['merging']},
  {key: 'open', title: 'Waiting for you', states: ['open']},
];

export function reviewGroup(state) {
  return REVIEW_GROUPS.find(group => group.states.includes(state)) || REVIEW_GROUPS.at(-1);
}

export function groupReviews(reviews) {
  return REVIEW_GROUPS.map(group => ({group, reviews: reviews.filter(review => reviewGroup(review.state) === group)})).filter(item => item.reviews.length);
}

export function duration(seconds) {
  const total = Math.max(Math.round(seconds), 0);
  const days = Math.floor(total / 86400), hours = Math.floor(total % 86400 / 3600), minutes = Math.floor(total % 3600 / 60);
  if (days) return hours ? `${days}d ${hours}h` : `${days}d`;
  if (hours) return minutes ? `${hours}h ${minutes}m` : `${hours}h`;
  return minutes ? `${minutes}m` : `${total}s`;
}

export function ago(stamp, now = Date.now()) {
  const time = Date.parse(stamp);
  if (!stamp || Number.isNaN(time)) return '';
  const seconds = (now - time) / 1000;
  return seconds < 10 ? 'just now' : `${duration(seconds)} ago`;
}

const firstLine = text => (text || '').split('\n').map(line => line.trim()).find(Boolean);

export function reviewDetail(review, now = Date.now()) {
  const iteration = review.latest ? `Iteration ${review.latest.number ?? review.iterations}` : null;
  const comments = review.openComments ? `${review.openComments} open comment${review.openComments === 1 ? '' : 's'}` : null;
  const since = (label, stamp, fallback) => stamp ? `${label} ${ago(stamp, now)}` : fallback;
  const parts = {
    ready: [review.latest?.answersReview ? 'Answered your review' : iteration, review.latest?.finishedAt && `finished ${ago(review.latest.finishedAt, now)}`, review.branch],
    working: [since('Agent started', review.pending?.startedAt, 'Agent working'), review.branch],
    answering: review.handoff?.kind === 'discard' ? [since('Discard requested', review.handoff.sentAt, 'Discard requested'), review.branch] : [since('Review sent', review.handoff?.sentAt, 'Review sent'), review.branch],
    merging: ['Approved', review.branch],
    attention: [firstLine(review.merge?.status === 'blocked' ? review.merge.summary : review.handoff?.summary) || review.branch],
  }[review.state] || [iteration, comments, review.branch];
  return parts.filter(Boolean).join(' · ');
}

export function reviewSummary(reviews) {
  if (!reviews.length) return 'No active reviews';
  const ready = reviews.filter(review => review.state === 'ready').length;
  const working = reviews.filter(review => ['working', 'answering'].includes(review.state)).length;
  const parts = [ready && `${ready} ready`, working && `${working} working`].filter(Boolean);
  return parts.length ? parts.join(' · ') : `${reviews.length} open`;
}

export function reviewHref(review, token) {
  const iteration = review.state === 'ready' && review.latest ? '&iteration=' + encodeURIComponent(review.latest.id) : '';
  return '/?review=' + encodeURIComponent(review.sessionId) + iteration + '#' + token;
}

export function renderReviews(root, reviews, token, now = Date.now()) {
  const fragment = document.createDocumentFragment(), details = new Map();
  if (!reviews.length) fragment.append(node('p', 'No active reviews. Reviews show up here once an agent begins an iteration.', 'muted'));
  for (const {group, reviews: members} of groupReviews(reviews)) {
    const section = node('section', undefined, 'queue-section');
    section.append(node('h3', `${group.title} · ${members.length}`));
    for (const review of members) {
      const row = node('a', undefined, 'overview-row');
      row.href = reviewHref(review, token);
      row.dataset.group = group.key;
      const detail = node('span', reviewDetail(review, now), 'muted');
      details.set(review.sessionId, detail);
      row.append(node('strong', review.title || review.branch), detail);
      section.append(row);
    }
    fragment.append(section);
  }
  root.replaceChildren(fragment);
  return details;
}

export function updateReviewDetails(details, reviews, now = Date.now()) {
  for (const review of reviews) {
    const detail = details.get(review.sessionId), text = reviewDetail(review, now);
    if (detail && detail.textContent !== text) detail.textContent = text;
  }
}

function start() {
  const token = location.hash.slice(1) || localStorage.getItem('review-token');
  if (token) {
    localStorage.setItem('review-token', token);
    sessionStorage.setItem('review-token', token);
  }
  const $ = selector => document.querySelector(selector);
  const tabs = {reviews: $('#overview-tab-reviews'), queue: $('#overview-tab-queue')};
  const panels = {reviews: $('#overview-reviews'), queue: $('#overview-queue')};
  let tab = new URLSearchParams(location.search).get('tab') === 'queue' ? 'queue' : 'reviews';
  const errors = {};
  const showError = (source, error) => {
    if (source) errors[source] = error?.message;
    const message = errors.reviews || (tab === 'queue' ? errors.queue : null);
    $('#overview-error').hidden = !message;
    $('#overview-error').textContent = message || '';
  };
  $('#overview-queue-page').href = '/queue.html#' + (token || '');
  const refreshQueue = mountQueue($('#overview-queue-content'), token, error => showError('queue', error), () => tab === 'queue');
  let loading = false, rendered, details = new Map();
  const refreshReviews = async () => {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch('/api/reviews', {headers: {'X-Review-Token': token || ''}});
      const state = await response.json();
      if (!response.ok) throw new Error(state.error || 'Reviews unavailable');
      if (state.tool) {
        $('#brand-title').textContent = state.tool.title;
        document.title = `Overview · ${state.tool.title} review`;
      }
      $('#overview-summary').textContent = reviewSummary(state.reviews);
      const revision = JSON.stringify(state.reviews);
      if (revision !== rendered) {details = renderReviews(panels.reviews, state.reviews, token || ''); rendered = revision;}
      else updateReviewDetails(details, state.reviews);
      showError('reviews', null);
    } catch (error) {showError('reviews', error);} finally {loading = false;}
  };
  const refresh = () => Promise.all([refreshReviews(), tab === 'queue' ? refreshQueue() : null]);
  const select = name => {
    tab = name;
    for (const key of Object.keys(tabs)) {
      tabs[key].setAttribute('aria-selected', String(key === name));
      panels[key].hidden = key !== name;
    }
    showError(null);
    history.replaceState(null, '', (name === 'queue' ? '?tab=queue' : location.pathname) + location.hash);
    void refresh();
  };
  tabs.reviews.onclick = () => select('reviews');
  tabs.queue.onclick = () => select('queue');
  $('#overview-refresh').onclick = refresh;
  setInterval(() => {if (document.visibilityState === 'visible') void refreshReviews();}, 2000);
  document.addEventListener('visibilitychange', () => {if (document.visibilityState === 'visible') void refresh();});
  select(tab);
}

if (typeof document !== 'undefined' && document.querySelector('#overview-reviews')) start();
