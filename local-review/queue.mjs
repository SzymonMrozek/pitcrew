const node = (tag, text, className) => {const result = document.createElement(tag); if (text !== undefined) result.textContent = text; if (className) result.className = className; return result;};

export function commitCount(count) {return `${count} commit${count === 1 ? '' : 's'}`;}

export function queueLabel(entry) {
  return ({waiting: 'Waiting to be prepared', preparing: 'Preparing', ready: `Ready · #${entry.position}`, stopped: 'Merge stopped · agent fixing it', batching: 'Validating batch', merging: 'Validating & merging', merged: 'Merged', blocked: 'Needs attention'})[entry.phase] || entry.phase;
}

function actionButton(text, action, title) {
  const result = node('button', text); result.type = 'button'; result.onclick = action;
  if (title) result.title = title;
  return result;
}

function pushSection(state, actions) {
  const push = state.push, section = node('section', undefined, 'queue-section queue-push');
  const where = push && `${push.target} to ${push.remote}/${push.branch}`, at = push?.commit ? ` at ${push.commit.slice(0, 8)}` : '';
  const when = value => value ? ` · ${new Date(value).toLocaleString()}` : '';
  section.append(node('h3', 'Push'));
  const status = !push || push.status === 'cancelled' ? 'No push scheduled. Push the target once the queue is empty, or after a waiting approval.'
    : push.status === 'scheduled' ? push.waitingFor ? `Pushes ${where} as soon as its check passes.` : `Pushes ${where} ${push.after ? `after ${push.afterTitle} leaves the queue` : 'once the queue is empty'}.`
      : push.status === 'pushing' ? `Pushing ${where}${at}…`
        : push.status === 'pushed' ? `Pushed ${where}${at}${when(push.finishedAt)}` : `Push of ${where} failed${when(push.finishedAt)}`;
  section.append(node('p', status, 'muted'));
  if (push?.status === 'failed' && push.log && push.log !== state.targetCheck?.summary) section.append(node('pre', push.log, 'queue-summary'));
  const waits = push?.status === 'scheduled' && push.waitingFor;
  if (waits && waits !== state.targetCheck?.summary) section.append(node('p', waits, 'muted'));
  if (!actions || push?.status === 'pushing') return section;
  const buttons = node('p', undefined, 'queue-actions');
  const destination = state.pushDestinations?.main;
  if (!(push?.status === 'scheduled' && !push.after)) {
    const button = actionButton(`Push main to ${destination || 'origin'} ${state.pending.length ? 'when the queue is empty' : 'now'}`, () => actions.schedule(null, 'main'));
    if (!destination) {button.disabled = true; button.title = 'main has no upstream and the repository has no origin remote.';}
    buttons.append(button);
  }
  if (push?.status === 'scheduled') buttons.append(actionButton('Cancel scheduled push', () => actions.cancel()));
  section.append(buttons);
  return section;
}

function targetCheckSection(check) {
  const section = node('section', undefined, `queue-section queue-check queue-check-${check.status}`);
  section.append(node('h3', `${check.target} at ${check.commit.slice(0, 8)}`));
  const label = {passed: 'Its check passed, so it can be pushed.', running: 'Its check is running.'}[check.status] || 'Its check failed. It is not pushed until a check passes.';
  section.append(node('p', label, check.status === 'failed' ? 'queue-check-label' : 'muted'));
  section.append(check.status === 'failed' ? node('pre', check.summary, 'queue-summary') : node('p', check.summary, 'muted'));
  return section;
}

export function renderQueue(root, state, token, queueActions = null) {
  const fragment = document.createDocumentFragment();
  if (state.targetCheck) fragment.append(targetCheckSection(state.targetCheck));
  fragment.append(pushSection(state, queueActions));
  for (const [title, entries, empty] of [['Current queue', state.pending, 'Queue is empty.'], ['Needs attention', state.attention, 'No blocked merges.'], ['Recently merged', state.recent, 'No recorded merges yet.']]) {
    const section = node('section', undefined, 'queue-section');
    section.append(node('h3', `${title} · ${entries.length}`));
    if (!entries.length) section.append(node('p', empty, 'muted'));
    for (const entry of entries) {
      const card = node('article', undefined, 'queue-card');
      const heading = node('div', undefined, 'queue-card-heading');
      heading.append(node('strong', entry.title || entry.branch), node('span', queueLabel(entry), 'queue-phase'));
      card.append(heading, node('p', `${entry.branch} → ${entry.target}`, 'muted'));
      // An approval that landed without the tool has no record of which commits carried it.
      if (entry.keepCommits && (entry.mergedCommits || entry.status !== 'merged')) {
        const commits = entry.mergedCommits || entry.commits || [], series = node('details');
        series.append(node('summary', `${entry.mergedCommits ? 'Landed' : 'Lands'} as ${commitCount(commits.length)}, not squashed`));
        series.append(node('pre', commits.map(c => `${c.commit.slice(0, 12)} ${c.subject}`).join('\n') || 'The agent commits the series before merging.', 'queue-paths'));
        card.append(series);
      }
      const date = entry.finishedAt || entry.requestedAt;
      const dateLabel = entry.finishedAt ? 'Merged' : entry.status === 'merged' ? 'Approved' : 'Queued';
      const time = node('time', `${dateLabel} ${new Date(date).toLocaleString()}`); time.dateTime = date;
      card.append(time);
      if (entry.phase === 'stopped' && entry.stoppedAt) card.append(node('p', `The last attempt stopped ${new Date(entry.stoppedAt).toLocaleString()}. Other approvals merge meanwhile.`, 'muted'));
      if (entry.status === 'blocked') card.append(node('pre', entry.summary || 'Inspect the saved approval.', 'queue-summary'));
      const actions = node('p', undefined, 'queue-actions');
      const link = node('a', 'Review & agent output'); link.href = '/?merge=' + encodeURIComponent(entry.id) + (entry.sessionId ? '&review=' + encodeURIComponent(entry.sessionId) : '') + '#' + token;
      actions.append(link, node('code', entry.id));
      if (entry.status !== 'merged' && entry.status !== 'blocked' && queueActions && state.push?.status !== 'pushing') {
        actions.append(state.push?.status === 'scheduled' && state.push.after === entry.id ? node('span', 'Push scheduled after this', 'queue-push-marker')
          : actionButton('Push after this', () => queueActions.schedule(entry.id), `Push ${entry.target} to ${state.pushDestinations?.[entry.target] || 'its upstream'} once this approval leaves the queue`));
      }
      if (entry.status === 'blocked' && queueActions) {
        actions.append(entry.restartBlocker ? node('span', entry.restartBlocker, 'muted')
          : actionButton('Restart merge', () => queueActions.restart(entry.id), 'Send this approval to its agent conversation again'));
      }
      card.append(actions);
      if (entry.status !== 'merged') {
        const paths = node('details'); paths.append(node('summary', `Changed paths · ${entry.changedPaths?.length ?? 'unknown'}`));
        paths.append(node('pre', entry.changedPaths?.join('\n') || 'Older approval: inspect its review for affected paths.', 'queue-paths'));
        card.append(paths);
        if (entry.snapshotRef) {
          const snapshot = node('details'); snapshot.append(node('summary', 'Pending Git snapshot'));
          snapshot.append(node('p', 'Saved at approval. Inspect it before applying relevant changes; worker corrections can alter the final result.', 'muted'), node('pre', `git show ${entry.snapshotRef}\ngit diff ${entry.snapshotBase} ${entry.snapshotRef} -- <relevant-path>`, 'queue-paths'));
          card.append(snapshot);
        }
      }
      section.append(card);
    }
    fragment.append(section);
  }
  root.replaceChildren(fragment);
}

export function mountQueue(root, token, onError, isShown = () => root.hasAttribute('data-standalone') || root.closest('dialog')?.open, onRestart = () => {}) {
  let loading = false, rendered;
  const post = async (path, body) => {
    try {
      const response = await fetch(path, {method: 'POST', headers: {'X-Review-Token': token || '', 'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      const state = await response.json();
      if (!response.ok) throw new Error(state.error || 'Request failed');
      renderQueue(root, state, token, queueActions); rendered = JSON.stringify(state);
      onError(null);
      return true;
    } catch (error) {onError(error);}
  };
  const queueActions = {schedule: (after, target) => post('/api/queue/push', {after, ...(target ? {target} : {})}), cancel: () => post('/api/queue/push/cancel', {}), restart: async id => {if (await post('/api/queue/restart', {id})) onRestart();}};
  const refresh = async () => {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch('/api/queue', {headers: {'X-Review-Token': token || ''}});
      const state = await response.json();
      if (!response.ok) throw new Error(state.error || 'Queue unavailable');
      if (state.tool && root.hasAttribute('data-standalone')) {
        document.querySelectorAll('[data-launcher]').forEach(code => {code.textContent = `${state.tool.launcher} ${code.dataset.launcher}`;});
        const brand = document.querySelector('#brand-title'); if (brand) brand.textContent = state.tool.title;
        document.title = `Merge queue · ${state.tool.title} review`;
      }
      const revision = JSON.stringify(state);
      if (revision !== rendered) {renderQueue(root, state, token, queueActions); rendered = revision;}
      onError(null);
    } catch (error) {onError(error);} finally {loading = false;}
  };
  setInterval(() => {if (document.visibilityState === 'visible' && isShown()) void refresh();}, 2000);
  return refresh;
}

const standalone = typeof document === 'undefined' ? null : document.querySelector('[data-standalone]');
if (standalone) {
  const token = location.hash.slice(1) || sessionStorage.getItem('review-token');
  if (token) sessionStorage.setItem('review-token', token);
  const reviewId = new URLSearchParams(location.search).get('review');
  document.querySelector('#queue-review').href = '/' + (reviewId ? '?review=' + encodeURIComponent(reviewId) : '') + '#' + (token || '');
  document.querySelector('#overview-link').href = '/overview.html?tab=queue#' + (token || '');
  const refresh = mountQueue(standalone, token, error => {
    const notice = document.querySelector('#queue-error'); notice.hidden = !error; notice.textContent = error?.message || '';
  });
  document.querySelector('#queue-refresh').onclick = refresh;
  void refresh();
}
