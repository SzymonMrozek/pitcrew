import {
  VIEWS, actions, attachmentSource, calibration, canMessage, commentRecipient, comments, counts, diagramSource, gateSummary, highlightRanges, identifier, isTask, itemLink,
  listed, occurrenceAt, pageQuery, pageState, percent, redrawWaits, refLink, shortRef, relative, resumeCommand, safeUrl, scoreBand, scoreParts, scoreValue, signalParts, sourceLabel, stages,
  stateLabel, subtaskRows, turnLabel, viewOf, waitingFor,
} from './view.mjs';

const token = location.hash.slice(1);
const drafts = new Map();
const sessions = new Map();
const sessionErrors = new Map();
const sending = new Set();
const ui = { view: 'inbox', selected: null, full: false, snooze: false, dismiss: false };
let state = null;
let renderMarkdown = null;
let shown = { sidebar: '', list: '', detail: '' };

import('/markdown.mjs').then((module) => { renderMarkdown = module.renderMarkdown; shown.detail = ''; render(); }).catch(() => {});

// DOM

function h(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? '' : value);
  }
  append(node, children);
  return node;
}

function append(node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === '') continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function svg(tag, attributes = {}, ...children) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  for (const child of children) if (child) node.append(child);
  return node;
}

const ICONS = {
  send: 'M2 8 14 2l-3.5 12-3-5ZM7.5 9 14 2',
  file: 'M4 1.5h5l3.5 3.5v9.5h-8.5ZM9 1.5V5h3.5',
  sentry: 'M8 1.5 1 14h4.2A6.8 6.8 0 0 0 8 8.2a4.6 4.6 0 0 1 2 5.8h4.8L8 1.5Z',
  superwhisper: 'M8 1.5a2.5 2.5 0 0 0-2.5 2.5v4a2.5 2.5 0 0 0 5 0V4A2.5 2.5 0 0 0 8 1.5ZM3.5 7.5a4.5 4.5 0 0 0 9 0M8 12v2.5',
  manual: 'M3 13.5 3.6 10.6 11 3.2l1.8 1.8-7.4 7.4ZM9.8 4.4l1.8 1.8',
  subtask: 'M3 2.5v6.5a2 2 0 0 0 2 2h6M9 8.5l2.5 2.5L9 13.5',
  ai: 'M8 1.5 9.3 6.7 14.5 8 9.3 9.3 8 14.5 6.7 9.3 1.5 8 6.7 6.7Z',
  you: 'M8 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6Zm-5 6.5a5 5 0 0 1 10 0',
  external: 'M9 2.5h4.5V7M13.5 2.5 7.5 8.5M12 9.5v3.5a.5.5 0 0 1-.5.5h-8a.5.5 0 0 1-.5-.5v-8a.5.5 0 0 1 .5-.5H7',
  comment: 'M2.5 3.5h11v7h-6l-3 2.5v-2.5h-2Z',
  copy: 'M5.5 5.5h8v8h-8ZM10.5 5.5v-3h-8v8h3',
  plus: 'M8 3v10M3 8h10',
  bolt: 'M9 1.5 3.5 9H8l-1 5.5L12.5 7H8Z',
  gitlab: 'M8 14 1.8 9.2 3.9 2.5 5.8 7h4.4l1.9-4.5 2.1 6.7Z',
  back: 'M9.5 3.5 5 8l4.5 4.5',
  expand: 'M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10',
  check: 'M3 8.5 6.5 12 13 4.5',
  cross: 'M4 4l8 8M12 4l-8 8',
};

function icon(name, extra = '') {
  return svg('svg', { class: `icon ${extra}`, viewBox: '0 0 16 16', 'aria-hidden': 'true' }, svg('path', { d: ICONS[name] }));
}

// Status icons draw how far an item has come, like an issue tracker's: empty, partly filled, checked or crossed.
function statusIcon(stateName) {
  const fill = { triaging: 0.25, 'needs-you': 0.5, covered: 0.5, split: 0.5, 'plan-ready': 0.6, planning: 0.4, implementing: 0.7, replying: 0.7,
    'in-review': 0.85 }[stateName];
  const node = svg('svg', { class: `status s-${stateName}`, viewBox: '0 0 14 14', 'aria-hidden': 'true' });
  if (stateName === 'done') {
    node.append(svg('circle', { cx: 7, cy: 7, r: 6, class: 'solid' }), svg('path', { d: 'M4.2 7.2 6.2 9.2 9.9 5', class: 'mark' }));
  } else if (['dismissed', 'elsewhere', 'failed'].includes(stateName)) {
    node.append(svg('circle', { cx: 7, cy: 7, r: 6, class: 'solid' }), svg('path', { d: 'M4.8 4.8l4.4 4.4M9.2 4.8 4.8 9.2', class: 'mark' }));
  } else {
    node.append(svg('circle', { cx: 7, cy: 7, r: 5.5, class: `ring${['new', 'snoozed'].includes(stateName) ? ' dashed' : ''}` }));
    if (fill) {
      const angle = fill * 2 * Math.PI, x = 7 + 3.2 * Math.sin(angle), y = 7 - 3.2 * Math.cos(angle);
      node.append(svg('path', { class: 'solid', d: `M7 7V3.8A3.2 3.2 0 ${fill > 0.5 ? 1 : 0} 1 ${x.toFixed(2)} ${y.toFixed(2)}Z` }));
    }
  }
  return node;
}

function link(href, label, attributes = {}) {
  return href ? h('a', { href, target: '_blank', rel: 'noopener noreferrer', ...attributes }, label) : h('span', attributes, label);
}

function refChip(ref) {
  const known = state.items.find((item) => item.id === ref);
  if (known) return h('button', { class: 'ref internal', onclick: () => select(known.id) }, identifier(known), ' ', h('span', { class: 'muted' }, known.title));
  const href = refLink(ref, state.web, state.target);
  return link(href, [h('code', {}, shortRef(ref)), href && icon('external', 'tiny')], { class: 'ref', title: ref });
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast('Copied');
  } catch {
    toast('Nothing was copied: the browser refused access to the clipboard', true);
  }
}

function copyButton(text, label = 'Copy', title = text) {
  return h('button', { class: 'ghost small', title, onclick: () => copyText(text) }, icon('copy'), label);
}

// Server

async function api(path, body) {
  const response = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: { 'X-Inbox-Token': token, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

let toastTimer = null;
function toast(message, error = false) {
  const node = document.getElementById('toast');
  node.textContent = message;
  node.className = `toast${error ? ' error' : ''}`;
  node.hidden = !message;
  clearTimeout(toastTimer);
  if (message) toastTimer = setTimeout(() => { node.hidden = true; }, error ? 8000 : 2500);
}

async function act(id, action, body = {}, done = '') {
  try {
    await api(`/api/items/${id}/${action}`, body);
    if (action !== 'connectors') for (const key of [...drafts.keys()]) if (key.startsWith(`${id}:`)) drafts.delete(key);
    ui.snooze = ui.dismiss = false;
    toast(done);
    await refresh(true, true);
    if (state.items.find((item) => item.id === id)?.kickoff) loadSession(id);
  } catch (error) {
    toast(error.message, true);
  }
}

function draft(key, placeholder, rows = 3, attributes = {}) {
  return h('textarea', { rows, placeholder, oninput: (event) => drafts.set(key, event.target.value), ...attributes }, drafts.get(key) || '');
}

// Sidebar

function sidebar() {
  const total = counts(state.items);
  const host = state.host;
  const meetings = Object.values(state.meetings || {});
  const failedMeetings = meetings.filter((meeting) => meeting.status === 'failed');
  const reading = meetings.filter((meeting) => ['pending', 'extracting'].includes(meeting.status)).length;
  return [
    h('div', { class: 'brand' }, h('span', { class: 'logo' }, icon('bolt')), h('div', {}, h('strong', {}, 'Inbox'), h('div', { class: 'muted small' }, state.repository))),
    h('button', { class: 'new-task', onclick: () => select('new') }, icon('plus'), 'New task'),
    h('nav', { class: 'views' }, [...VIEWS, { key: 'all', title: 'All' }].map((entry) => h('button', {
      class: `view${ui.view === entry.key ? ' active' : ''}`, onclick: () => { ui.view = entry.key; render(true); },
    }, h('span', {}, entry.title), h('span', { class: 'count' }, total[entry.key] || '')))),
    h('div', { class: 'side-section' },
      h('div', { class: 'side-title' }, 'Sources', h('button', { class: 'ghost tiny-button push', title: 'Poll every source now; also retries meetings that failed',
        onclick: () => api('/api/poll', {}).then(() => toast('Polling…')).catch((error) => toast(error.message, true)) }, 'Poll now')),
      state.configuredSources.map((name) => {
        const entry = state.sources[name] || {};
        return h('div', { class: 'source-line', title: entry.error || '' },
          h('span', { class: `dot ${entry.ok === false ? 'bad' : entry.polledAt ? 'good' : ''}` }), icon(name), sourceLabel(name),
          h('span', { class: 'muted small push' }, entry.ok === false ? 'failing' : entry.polledAt ? `${relative(entry.polledAt)} ago` : 'not yet'));
      }),
      reading > 0 && h('div', { class: 'muted small' }, `Reading ${reading} meeting(s)…`),
      failedMeetings.length > 0 && h('div', { class: 'bad small', title: failedMeetings.map((m) => `${m.datetime || 'Meeting'}: ${m.error}`).join('\n') },
        `${failedMeetings.length} meeting(s) couldn't be read; Poll now retries`)),
    h('div', { class: 'side-section' },
      h('div', { class: 'side-title' }, 'Automatic start'),
      h('label', { class: 'switch' }, h('input', { type: 'checkbox', checked: state.settings.auto,
        onchange: (event) => api('/api/settings', { auto: event.target.checked }).then(() => refresh(true, true)).catch((error) => toast(error.message, true)) }),
      h('span', { class: 'track-switch' }), h('span', {}, state.settings.auto ? 'On' : 'Off')),
      h('div', { class: 'muted small' }, `Plans clear tasks scoring ${percent(state.threshold)} or more`),
      host ? hostMeter(host) : h('div', { class: 'bad small' }, 'resource-broker not answering')),
    h('button', { class: `view${ui.selected === 'calibration' ? ' active' : ''}`, onclick: () => select('calibration') }, h('span', {}, 'Calibration')),
  ];
}

function hostMeter(host) {
  const busy = host.capacity ? Math.min(1, 1 - host.idleCores / host.capacity) : 0;
  return h('div', { class: 'host', title: `${host.idleCores} of ${host.capacity} cores idle` },
    h('div', { class: 'meter' }, h('span', { style: `width:${Math.round(busy * 100)}%` })),
    h('div', { class: 'muted small' }, `${host.idleCores} idle cores · memory ${host.pressure} · ${host.thermal}`));
}

// List

function list() {
  const groups = listed(state.items, ui.view);
  const title = ui.view === 'all' ? 'All' : VIEWS.find((entry) => entry.key === ui.view).title;
  return [
    h('header', { class: 'list-head' }, h('h1', {}, title), h('span', { class: 'muted small' }, 'j / k to move · f for full page · esc to close')),
    groups.length === 0 ? h('div', { class: 'empty' }, h('p', {}, 'Nothing here.'), h('p', { class: 'muted small' }, 'New crashes, meeting action items and work items show up on their own.'))
      : groups.map((group) => h('section', { class: 'group' },
        h('div', { class: 'group-head' }, statusIcon(group.state), group.title, h('span', { class: 'muted' }, group.items.length)),
        group.items.map(row))),
  ];
}

function row(item) {
  const value = scoreValue(item);
  const open = comments(item).filter((comment) => !comment.sentAt).length;
  return h('button', { class: `item-row${ui.selected === item.id ? ' selected' : ''}`, 'data-id': item.id, onclick: () => select(item.id) },
    statusIcon(item.state),
    h('span', { class: 'ident' }, identifier(item)),
    h('span', { class: 'row-title' }, item.title),
    open > 0 && h('span', { class: 'row-comments', title: `${open} comment(s) not sent yet` }, icon('comment'), open),
    h('span', { class: `source-tag ${item.source}`, title: sourceLabel(item.source) }, icon(item.source)),
    h('span', { class: `score-pill ${scoreBand(value, state.threshold)}`, title: value === null ? 'Not scored yet' : `Score ${percent(value)}` },
      h('span', { class: 'bar' }, h('span', { style: `width:${Math.round((value ?? 0) * 100)}%` })), percent(value)),
    h('span', { class: 'age muted' }, relative(item.updatedAt || item.createdAt)));
}

// Detail

function select(id) {
  ui.selected = id;
  ui.snooze = ui.dismiss = false;
  if (!isTask(id)) ui.full = false;
  if (isTask(id)) {
    const item = state.items.find((entry) => entry.id === id);
    if (item && ui.view !== 'all' && viewOf(item) !== ui.view) ui.view = 'all';
  }
  history.replaceState(history.state, '', address());
  shown.detail = '';
  // Picking a task is a deliberate move: a selection, a focused field or a comment box left on the last one must not
  // hold it back.
  if (composer.item) closeComposer();
  getSelection()?.removeAllRanges();
  document.getElementById('select-comment').hidden = true;
  render(true);
  document.getElementById('detail').scrollTop = 0;
  if (state?.items.find((entry) => entry.id === id)?.kickoff) loadSession(id);
}

function address() {
  return `${location.pathname}${pageQuery(ui.selected, ui.full)}#${token}`;
}

// Opening the full page is a step the browser's Back undoes; moving between tasks is not.
function openFull() {
  if (ui.full || !isTask(ui.selected)) return;
  ui.full = true;
  history.pushState({ expanded: true }, '', address());
  render(true);
  document.getElementById('detail').scrollTop = 0;
}

// Leaves through the step openFull added, so Back never lands on the same view twice; a page opened by its link has none.
let returning = null;
function leaveFull(id = matchMedia('(max-width: 1100px)').matches ? null : ui.selected) {
  if (history.state?.expanded) {
    returning = { id };
    history.back();
  } else {
    showList(id);
  }
}

function showList(id) {
  ui.full = false;
  select(id);
  document.querySelector(`.item-row[data-id="${id}"]`)?.scrollIntoView({ block: 'nearest' });
}

// A real link, so ⌘-click opens the page in a tab of its own.
function fullPageLink(item) {
  return h('a', { class: 'ghost-link', href: itemLink('', item.id, token, true), title: 'Open as a full page (f); ⌘-click opens a new tab', 'aria-label': 'Open as a full page',
    onclick: (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey) return;
      event.preventDefault();
      openFull();
    } }, icon('expand'));
}

function detail() {
  if (ui.selected === 'new') return newTask();
  if (ui.selected === 'calibration') return calibrationPanel();
  const item = state.items.find((entry) => entry.id === ui.selected);
  if (!item) {
    return h('div', { class: 'empty detail-empty' }, h('p', {}, 'Pick a task to see where it came from, what the research found and how it scored.'), legend());
  }
  const top = h('div', { class: 'detail-top' },
    h('div', { class: 'crumbs' }, ui.full && h('button', { class: 'ghost', title: 'Back to the list (esc)', onclick: () => leaveFull() }, icon('back'), 'List'),
      statusIcon(item.state), h('span', { class: 'ident' }, identifier(item)), h('span', { class: 'muted' }, stateLabel(item.state)),
      h('span', { class: 'push' }, copyButton(itemLink(location.origin, item.id, token, ui.full), 'Copy link', `Copy a link to ${identifier(item)}`)),
      !ui.full && fullPageLink(item),
      h('button', { class: 'ghost close', title: 'Close', onclick: () => (ui.full ? leaveFull(null) : select(null)) }, icon('cross'))),
    h('h2', { class: 'detail-title' }, item.title),
    track(item),
    actionBar(item),
    legend());
  const work = [item.kickoff && kickoffSections(item), item.kickoff && attachmentsSection(item), item.kickoff && conversationSection(item)];
  if (!ui.full) return [top, sourceSection(item), scoreSection(item), researchSection(item), work, activity(item)];
  return [top, h('div', { class: 'full-columns' },
    h('div', { class: 'full-main' }, sourceSection(item), researchSection(item), work),
    h('div', { class: 'full-side' }, scoreSection(item), activity(item)))];
}

function legend() {
  return h('div', { class: 'legend' },
    h('span', { class: 'key k-source' }, 'Original task'), h('span', { class: 'key k-ai' }, icon('ai'), 'Written by an agent'),
    h('span', { class: 'key k-score' }, 'Score'), h('span', { class: 'key k-you' }, icon('you'), 'You'));
}

function track(item) {
  return h('ol', { class: 'track' }, stages(item).map((stage) => h('li', { class: stage.status }, h('span', { class: 'node' }), stage.title)));
}

const ACTION_LABELS = { start: 'Start: plan it', build: 'Start: implement', retriage: 'Research again', snooze: 'Snooze', dismiss: 'Dismiss', restore: 'Restore',
  approve: 'Approve plan and build', stop: 'Stop' };

function actionBar(item) {
  const pending = comments(item).filter((comment) => !comment.sentAt && !['result', 'plan'].includes(comment.section)).length;
  const buttons = actions(item).map((action) => {
    const primary = (action === 'start' && item.state !== 'covered') || action === 'approve';
    const label = action === 'retriage' && pending ? `Research again with ${pending} comment(s)` : ACTION_LABELS[action];
    const handlers = {
      snooze: () => { ui.snooze = !ui.snooze; ui.dismiss = false; shown.detail = ''; render(); },
      dismiss: () => { ui.dismiss = !ui.dismiss; ui.snooze = false; shown.detail = ''; render(); },
      approve: () => act(item.id, 'approve', { note: drafts.get(`${item.id}:reply`) || '' }, 'Building'),
      start: () => act(item.id, 'start', {}, 'Starting a session to plan it'),
      build: () => act(item.id, 'start', { implement: true }, 'Starting a session to implement it'),
    };
    return h('button', { class: primary ? 'primary' : '', onclick: handlers[action] || (() => act(item.id, action)) }, label);
  });
  return h('div', { class: 'actions' }, buttons,
    ui.snooze && h('span', { class: 'inline-choice' }, [1, 3, 7, 30].map((days) => h('button', { class: 'ghost', onclick: () => act(item.id, 'snooze', { days }, `Snoozed for ${days} day(s)`) }, `${days}d`))),
    ui.dismiss && h('span', { class: 'inline-choice grow' },
      h('input', { type: 'text', placeholder: 'Why? It feeds the calibration', value: drafts.get(`${item.id}:dismiss`) || '',
        oninput: (event) => drafts.set(`${item.id}:dismiss`, event.target.value),
        onkeydown: (event) => event.key === 'Enter' && act(item.id, 'dismiss', { reason: event.target.value }, 'Dismissed') }),
      h('button', { onclick: () => act(item.id, 'dismiss', { reason: drafts.get(`${item.id}:dismiss`) || '' }, 'Dismissed') }, 'Dismiss')));
}

// A section the person can comment on: select any text inside it, or use its Comment button.
function section(item, key, { kind, label, meta, body }) {
  const content = h('div', { class: 'section-body', 'data-section': key }, body);
  const node = h('section', { class: `card ${kind}` },
    h('header', { class: 'card-head' }, h('span', { class: 'card-label' }, label), meta && h('span', { class: 'card-meta' }, meta),
      h('button', { class: 'ghost small push', title: 'Comment on this section, or select text in it to comment on a fragment',
        onclick: () => openComposer(item.id, key, '', null) }, icon('comment'), 'Comment')),
    content,
    sectionComments(item, key));
  requestAnimationFrame(() => highlight(content, comments(item, key)));
  return node;
}

function sourceSection(item) {
  const signal = item.signal || {};
  let body;
  if (item.source === 'sentry') {
    body = [
      h('div', { class: 'tiles' },
        tile('Events', signal.events), tile('Users', signal.users), tile('Level', signal.level), tile('Status', signal.substatus || 'ongoing'),
        tile('First seen', `${relative(signal.firstSeen)} ago`, signal.firstRelease), tile('Last seen', `${relative(signal.lastSeen)} ago`)),
      h('p', { class: 'source-title' }, signal.title),
      signal.culprit && h('p', {}, h('span', { class: 'muted small' }, 'Culprit '), h('code', {}, signal.culprit)),
    ];
  } else if (item.source === 'superwhisper') {
    body = [
      h('blockquote', { class: 'quote' }, h('p', {}, `“${signal.quote || item.title}”`),
        h('footer', {}, h('span', { class: 'avatar' }, (signal.speaker || '?').slice(0, 1)), signal.speaker || 'Unknown speaker')),
      signal.detail && h('p', {}, signal.detail),
      h('div', { class: 'facts' }, h('span', {}, `Owner: ${signal.owner || 'not said'}`), signal.mine && h('span', { class: 'chip you-chip' }, 'Yours')),
    ];
  } else if (item.source === 'gitlab') {
    const thread = signal.comments || [];
    body = [
      h('div', { class: 'chips' }, signal.state !== 'opened' && h('span', { class: 'chip warn-chip' }, 'Closed in GitLab'),
        (signal.labels || []).map((label) => h('span', { class: 'chip' }, label)), h('span', { class: 'muted small' }, `Opened by ${signal.author}`)),
      signal.news && h('p', {}, h('strong', {}, signal.news.text), h('span', { class: 'muted small' }, ` ${relative(signal.news.at)} ago`)),
      signal.description ? h('details', { class: 'block work-item', open: ui.full }, h('summary', {}, 'Description'), markdown(signal.description))
        : h('p', { class: 'muted' }, 'No description.'),
      thread.length > 0 && h('div', { class: 'block work-item' }, h('h4', {}, `Comments in GitLab (${thread.length})`),
        thread.map((comment, index) => h('details', { class: 'work-comment', open: ui.full || index === thread.length - 1 },
          h('summary', {}, h('strong', {}, comment.by), comment.mine && h('span', { class: 'chip you-chip' }, 'You'), h('span', { class: 'muted small' }, `${relative(comment.at)} ago`)),
          markdown(comment.text)))),
    ];
  } else if (item.source === 'subtask') {
    const parent = state.items.find((entry) => entry.id === item.parent);
    body = [
      h('p', {}, h('span', { class: 'muted small' }, 'Part of '),
        parent ? h('button', { class: 'linkish', onclick: () => select(parent.id) }, identifier(parent), ' ', parent.title) : signal.parentTitle),
      h('p', { class: 'pre' }, signal.detail || 'No details given.'),
      (signal.others || []).length > 0 && h('div', { class: 'block' }, h('h4', {}, 'Left to the other subtasks'),
        h('ul', {}, signal.others.map((title) => h('li', {}, title)))),
    ];
  } else {
    body = h('p', { class: 'pre' }, signal.detail || 'No details given.');
  }
  const meta = [icon(item.source), item.source === 'superwhisper' ? `Meeting ${signal.datetime || ''}` : `From ${sourceLabel(item.source)}`,
    ` · ${relative(item.createdAt)} ago`,
    ['sentry', 'gitlab'].includes(item.source) && safeUrl(signal.url) && link(signal.url, [` Open in ${sourceLabel(item.source)} `, icon('external', 'tiny')], { class: 'meta-link' })];
  return section(item, 'source', { kind: 'k-source', label: 'Original task', meta, body });
}

function tile(label, value, note) {
  return h('div', { class: 'tile' }, h('div', { class: 'tile-value' }, value ?? '–'), h('div', { class: 'tile-label' }, label), note && h('div', { class: 'tile-note' }, note));
}

function scoreSection(item) {
  const score = item.score;
  if (!score) return null;
  const parts = scoreParts(score);
  const body = h('div', { class: 'score-grid' },
    ring(score.value, state.threshold, scoreBand(score.value, state.threshold)),
    h('div', { class: 'score-parts' },
      parts.length === 0 && h('p', {}, 'Work for another repository scores 0.'),
      parts.map((part) => h('div', { class: 'part' },
        h('div', { class: 'part-head' }, h('span', {}, part.label), h('span', { class: 'muted small' }, part.weight < 1 ? `${part.weight} × ${percent(part.value)}` : percent(part.value))),
        h('div', { class: `meter ${part.key}` }, h('span', { style: `width:${Math.round(part.value * 100)}%` })))),
      signalParts(score).length > 0 && h('details', { class: 'signal' }, h('summary', {}, "How Sentry's numbers add up"),
        signalParts(score).map((part) => h('div', { class: 'mini' }, h('span', {}, part.key), h('div', { class: 'meter thin' }, h('span', { style: `width:${Math.round(part.value * 100)}%` })),
          h('span', { class: 'muted small' }, `${percent(part.value)} × ${part.weight}`))))),
    gateBlock(item));
  return section(item, 'score', { kind: 'k-score', label: 'Score', meta: score.formula, body });
}

function ring(value, threshold, band) {
  const radius = 34, length = 2 * Math.PI * radius, mark = threshold * 2 * Math.PI;
  return h('div', { class: `ring ${band}` }, svg('svg', { viewBox: '0 0 84 84', 'aria-hidden': 'true' },
    svg('circle', { cx: 42, cy: 42, r: radius, class: 'ring-track' }),
    svg('circle', { cx: 42, cy: 42, r: radius, class: 'ring-value', 'stroke-dasharray': `${(value * length).toFixed(1)} ${length.toFixed(1)}`, transform: 'rotate(-90 42 42)' }),
    svg('line', { x1: 42 + 28 * Math.sin(mark), y1: 42 - 28 * Math.cos(mark), x2: 42 + 40 * Math.sin(mark), y2: 42 - 40 * Math.cos(mark), class: 'ring-mark' })),
  h('div', { class: 'ring-label' }, h('strong', {}, percent(value)), h('span', { class: 'muted small' }, `starts at ${percent(threshold)}`)));
}

function gateBlock(item) {
  if (!item.gate) return null;
  return h('details', { class: 'gate' },
    h('summary', {}, 'Automatic start: ', gateSummary(item.gate)),
    h('ul', {}, item.gate.map((check) => h('li', { class: check.ok ? 'ok' : 'no' }, icon(check.ok ? 'check' : 'cross'), h('span', {}, check.check), h('span', { class: 'muted small push' }, check.detail)))));
}

function researchSection(item) {
  const triage = item.triage;
  const meta = [icon('ai'), triage && triage.agent ? triage.agent : 'agent', triage && triage.finishedAt ? ` · ${relative(triage.finishedAt)} ago` : ''];
  if (!triage || item.state === 'triaging' || item.state === 'new') {
    return section(item, 'research', { kind: 'k-ai', label: 'Agent research', meta,
      body: h('div', { class: 'working' }, h('span', { class: 'spinner' }), item.state === 'triaging' ? 'Reading the code and the source…' : 'Waiting for its turn…') });
  }
  if (triage.status === 'failed') {
    return section(item, 'research', { kind: 'k-ai', label: 'Agent research', meta, body: h('p', { class: 'bad pre' }, triage.error) });
  }
  const body = [
    h('div', { class: 'verdict' },
      h('span', { class: `chip ${triage.forThisRepo ? '' : 'bad-chip'}` }, triage.forThisRepo ? 'For this repository' : 'Belongs elsewhere'),
      h('span', { class: 'chip' }, `Worth doing ${percent(triage.worth)}`), h('span', { class: 'chip' }, `Size ${triage.size}`),
      item.state === 'covered' && h('span', { class: 'chip warn-chip' }, 'Nothing left to do'),
      (triage.subtasks || []).length > 1 && h('span', { class: 'chip' }, `${triage.subtasks.length} subtasks`),
      triage.questions.length > 0 && h('span', { class: 'chip warn-chip' }, `${triage.questions.length} question(s)`)),
    h('p', { class: 'lead' }, triage.summary),
    subtasks(item, triage),
    approach(triage),
    triage.questions.length > 0 && item.state === 'needs-you' && questions(item, triage),
    triage.questions.length > 0 && item.state !== 'needs-you' && h('div', { class: 'block' }, h('h4', {}, 'Questions it asked'),
      h('ul', {}, triage.questions.map((question) => h('li', {}, question)))),
    triage.duplicates.length > 0 && h('div', { class: `block ${item.state === 'covered' ? 'warn-block' : ''}` },
      h('h4', {}, item.state === 'covered' ? 'Already covered by' : 'Already done or in flight'),
      h('ul', {}, triage.duplicates.map((duplicate) => h('li', {}, refChip(duplicate.ref), ' ', duplicate.note)))),
    h('div', { class: 'block' }, h('h4', {}, 'Why this score'), h('ul', { class: 'reasons' }, triage.reasons.map((reason) => h('li', {}, reason)))),
    triage.paths.length > 0 && h('div', { class: 'block' }, h('h4', {}, 'Touches'), h('div', { class: 'chips' }, triage.paths.map(refChip))),
    triage.evidence.length > 0 && h('details', { class: 'block evidence' }, h('summary', {}, `Evidence it read (${triage.evidence.length})`),
      h('ul', {}, triage.evidence.map((entry) => h('li', {}, entry.text, ' ', refChip(entry.ref))))),
  ];
  return section(item, 'research', { kind: 'k-ai', label: 'Agent research', meta, body });
}

function subtasks(item, triage) {
  const { rows, earlier } = subtaskRows(item, state.items);
  if (rows.length === 0 && earlier.length === 0) return null;
  const startable = item.state === 'split';
  const childLink = (child) => h('button', { class: 'linkish', onclick: () => select(child.id) }, statusIcon(child.state), identifier(child), ' · ', stateLabel(child.state));
  return h('div', { class: 'block subtasks' },
    h('h4', {}, rows.length > 1 ? `Subtasks · each one plans, builds and is reviewed on its own` : 'What is left to do'),
    h('ol', {}, rows.map((row) => h('li', { class: 'subtask' },
      h('div', { class: 'subtask-head' }, h('strong', {}, row.title), h('span', { class: 'chip' }, `Size ${row.size}`),
        row.child ? h('span', { class: 'push' }, childLink(row.child))
          : startable && h('span', { class: 'row push' },
            h('button', { class: 'primary small', onclick: () => act(item.id, 'start-subtask', { index: row.index, run: item.triageRun }, 'Starting a session to plan it') }, 'Start: plan it'),
            h('button', { class: 'small', onclick: () => act(item.id, 'start-subtask', { index: row.index, run: item.triageRun, implement: true }, 'Starting a session to implement it') }, 'Start: implement'))),
      h('p', {}, row.goal),
      row.separate && h('p', { class: 'muted small' }, 'On its own because ', row.separate),
      row.paths.length > 0 && h('div', { class: 'chips' }, row.paths.map(refChip))))),
    earlier.length > 0 && h('p', { class: 'muted small' }, 'Started from earlier research: ', earlier.map((child) => childLink(child))));
}

function approach(triage) {
  const steps = triage.steps || [];
  if (!triage.diagram && steps.length === 0 && !triage.approach) return null;
  return h('div', { class: 'block approach' }, h('h4', {}, 'Approach'),
    triage.diagram && diagram(triage.diagram),
    steps.length > 0 ? h('ol', { class: 'steps' }, steps.map((step) => h('li', {}, h('span', {}, step.text), step.path && refChip(step.path))))
      : h('p', {}, triage.approach));
}

function questions(item, triage) {
  return h('div', { class: 'block questions' }, h('h4', {}, 'Open questions · each one blocks an automatic start'),
    triage.questions.map((question, index) => h('label', {}, h('span', {}, question),
      draft(`${item.id}:answer:${index}`, 'Your answer', 2, { class: 'you-input' }))),
    h('button', { class: 'primary', onclick: () => act(item.id, 'answer', { answers: triage.questions.map((question, index) => ({ question, answer: drafts.get(`${item.id}:answer:${index}`) || '' })) }, 'Researching again with your answers') },
      'Send answers and research again'));
}

function connectorHold(item) {
  const waiting = waitingFor(item);
  if (!waiting) return null;
  const answer = (value, done) => () => act(item.id, 'connectors', { answer: value, run: item.kickoff.log }, done);
  return h('section', { class: 'card k-you connector-hold' },
    h('header', { class: 'card-head' }, h('span', { class: 'card-label' }, 'Waiting for connectors'),
      h('span', { class: 'card-meta' }, waiting.checking ? 'checking now…' : `next check ${waiting.next}`)),
    h('div', { class: 'section-body' }, h('p', {}, 'Claude has not read this task yet. It starts by itself once these connect.'),
    h('ul', {}, waiting.missing.map((entry) => h('li', {}, h('strong', {}, entry.name), ' ', h('span', { class: 'muted' }, entry.reason)))),
    h('div', { class: 'row' },
      h('button', { class: 'primary', disabled: waiting.checking, onclick: answer('retry', 'Checking the connectors') }, 'Retry now'),
      h('button', { onclick: answer('start', 'Starting without them') }, 'Start anyway'))));
}

function kickoffSections(item) {
  const kickoff = item.kickoff;
  const meta = [icon('ai'), 'claude · ', h('code', {}, kickoff.branch || '')];
  const resume = resumeCommand(item);
  // A start without a plan has no plan section: its error and its summary belong to the result.
  const direct = kickoff.direct && !kickoff.plan;
  const plan = !direct && !(waitingFor(item) && !kickoff.plan) && section(item, 'plan', {
    kind: 'k-ai', label: kickoff.plan ? 'Agent plan' : 'Planning', meta,
    body: [
      kickoff.plan ? markdown(kickoff.plan) : ['planning', 'failed'].includes(item.state) && !kickoff.error && !waitingFor(item) && h('div', { class: 'working' }, h('span', { class: 'spinner' }), kickoff.phase || 'Planning…'),
      kickoff.error && h('p', { class: 'bad pre' }, kickoff.error),
      (kickoff.replies || []).length > 0 && h('div', { class: 'block replies' }, h('h4', {}, 'Your replies'),
        kickoff.replies.map((reply) => h('div', { class: 'comment' }, h('div', { class: 'comment-head' }, icon('you'), h('strong', {}, 'You'),
          h('span', { class: 'muted small' }, `${relative(reply.at)} ago`)), h('div', { class: 'comment-text' }, reply.text)))),
      item.state === 'plan-ready' && h('div', { class: 'reply' },
        draft(`${item.id}:reply`, 'Reply to the planning agent, or select lines of the plan above to comment on them', 3, { class: 'you-input' }),
        h('div', { class: 'row' },
          h('button', { onclick: () => act(item.id, 'reply', { text: drafts.get(`${item.id}:reply`) || '' }, 'Revising the plan') }, 'Send and revise the plan'),
          h('button', { class: 'primary', onclick: () => act(item.id, 'approve', { note: drafts.get(`${item.id}:reply`) || '' }, 'Building') }, 'Approve plan and build'))),
    ],
  });
  const result = (kickoff.summary || item.state === 'implementing' || (direct && kickoff.error)) && section(item, 'result', {
    kind: 'k-ai', label: 'Agent result', meta: [...meta, direct ? ' · started without a plan' : ''],
    body: [
      kickoff.summary ? markdown(kickoff.summary) : item.state === 'implementing' && !waitingFor(item) && h('div', { class: 'working' }, h('span', { class: 'spinner' }), 'Building, then running the repository\'s review…'),
      direct && kickoff.error && h('p', { class: 'bad pre' }, kickoff.error),
    ],
  });
  const where = (kickoff.worktree || resume) && h('div', { class: 'facts where' },
    kickoff.worktree && h('span', {}, 'Worktree ', h('code', {}, kickoff.worktree)),
    resume && copyButton(resume, 'Copy resume command'));
  return [connectorHold(item), plan, result, where];
}

function markdown(text) {
  const node = h('div', { class: 'markdown' });
  if (renderMarkdown) node.innerHTML = renderMarkdown(text);
  else node.append(h('p', { class: 'pre' }, text));
  return node;
}

// Conversation and attachments: read from the session's own runs, polled while the task is open.

async function loadSession(id) {
  const known = sessions.get(id);
  const failed = sessionErrors.get(id);
  try {
    const data = await api(`/api/items/${id}/session${known ? `?version=${known.version}` : ''}`);
    sessionErrors.delete(id);
    if (data.unchanged) {
      if (failed && ui.selected === id) refreshThread(id);
      return;
    }
    sessions.set(id, data);
    if (ui.selected !== id) return;
    // Someone typing keeps their field, but the conversation they're answering still moves on above it.
    if (busy()) {
      refreshThread(id);
      pending = true;
    } else {
      render();
    }
  } catch (error) {
    // The next poll tries again. What was read before stays, with why it may be out of date.
    sessionErrors.set(id, error.message);
    if (failed !== error.message && ui.selected === id) refreshThread(id);
  }
}

function attachmentsSection(item) {
  const data = sessions.get(item.id);
  if (!data) return null;
  return h('section', { class: 'card k-ai attachments' },
    h('header', { class: 'card-head' }, h('span', { class: 'card-label' }, 'Attachments'),
      h('span', { class: 'card-meta' }, icon('ai'), 'made by Claude, as they are now'),
      h('span', { class: 'push' }, copyButton(data.folder, 'Copy folder path'))),
    data.attachments.length === 0
      ? h('p', { class: 'muted small' }, "Nothing yet. Documents Claude writes for you, such as an API contract, show up here, from the task's folder or from wherever it wrote them.")
      : data.attachments.map((entry) => attachment(item, entry, data.attachments.length <= 2)));
}

function attachment(item, entry, open) {
  const body = entry.kind === 'markdown' && entry.text !== null ? markdown(entry.text)
    : entry.kind === 'text' && entry.text !== null ? h('pre', {}, entry.text)
      : entry.kind === 'image' && !entry.missing ? attachmentImage(item.id, entry)
        : !entry.missing ? attachmentLink(item.id, entry, entry.kind === 'pdf' ? 'Open PDF' : 'Download')
          : h('p', { class: 'muted small' }, 'The file is gone and Claude never wrote it whole, so there is no copy.');
  return h('details', { class: 'attachment', open },
    h('summary', {}, icon('file'), h('strong', {}, entry.name),
      h('span', { class: `chip${entry.missing ? ' warn-chip' : ''}` }, attachmentSource(entry)),
      entry.updatedAt && h('span', { class: 'muted small' }, `updated ${relative(entry.updatedAt)} ago`),
      h('span', { class: 'push' }, copyButton(entry.path, 'Copy path'))),
    entry.truncated && h('p', { class: 'muted small' }, 'Only the start of this file is shown.'),
    body);
}

// Attachment bytes need the token header, so the page fetches them and hands the browser a local copy.
const blobs = new Map();
function attachmentBlob(itemId, entry) {
  const key = `${itemId}:${entry.key}:${entry.revision}`;
  if (!blobs.has(key)) {
    blobs.set(key, fetch(`/api/items/${itemId}/attachment/${entry.key}`, { headers: { 'X-Inbox-Token': token } })
      .then((response) => (response.ok ? response.blob() : Promise.reject(new Error(`HTTP ${response.status}`))))
      .then((blob) => URL.createObjectURL(blob))
      .catch((error) => { blobs.delete(key); throw error; }));
  }
  return blobs.get(key);
}

function attachmentImage(itemId, entry) {
  const image = h('img', { class: 'attachment-image', alt: entry.name });
  attachmentBlob(itemId, entry).then((url) => { image.src = url; }).catch((error) => image.replaceWith(h('p', { class: 'bad small' }, error.message)));
  return image;
}

function attachmentLink(itemId, entry, label) {
  const anchor = h('a', { class: 'button-link', target: '_blank', rel: 'noopener', ...(entry.kind === 'pdf' ? {} : { download: entry.name }) }, label);
  attachmentBlob(itemId, entry).then((url) => { anchor.href = url; }).catch((error) => anchor.replaceWith(h('p', { class: 'bad small' }, error.message)));
  return anchor;
}

function conversationSection(item) {
  const data = sessions.get(item.id);
  const open = canMessage(item);
  const working = ['planning', 'implementing', 'replying'].includes(item.state);
  const key = `${item.id}:message`;
  const send = async () => {
    const text = (drafts.get(key) || '').trim();
    if (!text) return toast('Write a message first', true);
    if (sending.has(item.id)) return null;
    // One send at a time, and only the message leaves the drafts: a plan reply or comment being written stays.
    sending.add(item.id);
    document.querySelectorAll(`[data-send="${item.id}"]`).forEach((button) => { button.disabled = true; });
    try {
      await api(`/api/items/${item.id}/message`, { text });
      drafts.delete(key);
      toast('Sent to Claude');
    } catch (error) {
      toast(error.message, true);
    } finally {
      sending.delete(item.id);
      await refresh(true, true);
      loadSession(item.id);
    }
    return null;
  };
  const hint = open ? '⌘↩ sends · Claude reads it in this task\'s session, with its worktree and plan'
    : working ? 'Claude is working. Write now; you can send once this run ends.'
      : 'Messages open once the session has had a run.';
  return h('section', { class: 'card k-plain conversation' },
    h('header', { class: 'card-head' }, h('span', { class: 'card-label' }, 'Conversation with Claude'),
      h('span', { class: 'card-meta' }, data ? `${data.conversation.length} run(s)` : '')),
    h('div', { class: 'thread', 'data-thread': item.id }, threadNodes(item, data)),
    h('div', { class: 'reply' },
      draft(key, 'Message Claude: ask about the plan, the change or what it found', 3, {
        class: 'you-input', onkeydown: (event) => { if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && open) send(); } }),
      h('div', { class: 'row' }, h('span', { class: 'muted small' }, hint),
        h('button', { class: 'primary push', 'data-send': item.id, disabled: !open || sending.has(item.id), onclick: send }, icon('send'), 'Send'))));
}

function threadNodes(item, data) {
  const error = sessionErrors.get(item.id);
  const notice = error && h('p', { class: 'bad small' }, `Can't read the conversation: ${error}. Trying again every few seconds.`);
  if (!data && notice) return notice;
  if (!data) return h('div', { class: 'working' }, h('span', { class: 'spinner' }), 'Reading the conversation…');
  if (data.conversation.length === 0) return [h('p', { class: 'muted small' }, 'No run has started yet.'), notice];
  return [data.conversation.map((turn) => {
    const who = turnLabel(turn);
    const prompt = who.who === 'you' && turn.phase === 'message'
      ? h('div', { class: 'bubble you' }, h('div', { class: 'bubble-head' }, icon('you'), h('strong', {}, who.label), h('span', { class: 'muted small' }, `${relative(turn.at)} ago`)),
        h('div', { class: 'pre' }, turn.prompt))
      : h('details', { class: `bubble ${who.who}` }, h('summary', { class: 'bubble-head' }, icon(who.who === 'you' ? 'you' : 'bolt'), h('strong', {}, who.label),
        h('span', { class: 'muted small' }, `${relative(turn.at)} ago · show what it sent`)), h('div', { class: 'pre small' }, turn.prompt));
    return h('div', { class: 'turn' }, prompt,
      turn.entries.map((entry) => entry.kind === 'tools'
        ? h('details', { class: 'tools' }, h('summary', { class: 'muted small' }, `${entry.calls.length} tool call(s): ${[...new Set(entry.calls.map((call) => call.name))].slice(0, 4).join(', ')}`),
          h('ul', {}, entry.calls.map((call) => h('li', {}, h('code', {}, call.name), ' ', h('span', { class: 'muted' }, call.detail)))))
        : h('div', { class: `bubble ai${entry.kind === 'error' ? ' failed' : ''}` }, h('div', { class: 'bubble-head' }, icon('ai'), h('strong', {}, 'Claude')), markdown(entry.text))),
      turn.running && !notice && !waitingFor(item) && h('div', { class: 'working' }, h('span', { class: 'spinner' }), 'Claude is working…'),
      !turn.running && !turn.ended && h('p', { class: 'muted small' }, 'This run stopped without a final answer.'));
  }), notice];
}

function refreshThread(id) {
  const thread = document.querySelector(`[data-thread="${id}"]`);
  const item = state.items.find((entry) => entry.id === id);
  if (!thread || !item) return;
  const stick = thread.scrollTop + thread.clientHeight >= thread.scrollHeight - 24;
  const top = thread.scrollTop;
  thread.replaceChildren(...[threadNodes(item, sessions.get(id))].flat(Infinity).filter(Boolean));
  thread.scrollTop = stick ? thread.scrollHeight : top;
}

// Diagrams

let mermaidLoading = null, diagramIds = 0;
const drawn = new Map();
const dark = () => matchMedia('(prefers-color-scheme: dark)').matches;

// The renderer is 3.6 MB, so the page loads it the first time an approach has a diagram.
function loadMermaid() {
  mermaidLoading ||= new Promise((resolve, reject) => {
    const script = h('script', { src: '/vendor/mermaid.min.js' });
    script.onload = () => {
      window.mermaid.initialize({ startOnLoad: false, suppressErrorRendering: true, securityLevel: 'strict', theme: dark() ? 'dark' : 'neutral',
        fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif', flowchart: { htmlLabels: true, curve: 'basis' }, sequence: { mirrorActors: false } });
      resolve(window.mermaid);
    };
    script.onerror = () => { mermaidLoading = null; reject(new Error('the diagram renderer could not load')); };
    document.head.append(script);
  });
  return mermaidLoading;
}

// Mermaid scales a diagram down to its frame, which makes a wide one unreadable: draw it at its own size and scroll.
function show(frame, markup) {
  frame.innerHTML = markup;
  const drawing = frame.querySelector('svg');
  if (drawing && drawing.style.maxWidth) {
    drawing.style.width = drawing.style.maxWidth;
    drawing.style.maxWidth = 'none';
  }
}

function diagram(source) {
  const full = diagramSource(source, dark());
  const frame = h('div', { class: 'diagram', role: 'img', 'aria-label': 'Approach diagram' });
  const holder = h('div', { class: 'diagram-holder no-anchor' }, frame,
    h('button', { class: 'ghost small expand', title: 'Enlarge', onclick: () => holder.classList.toggle('expanded') }, icon('expand')),
    /^(flowchart|graph)\b/.test(source.trim()) && h('div', { class: 'diagram-legend' }, h('span', { class: 'key k-new' }, 'new'), h('span', { class: 'key k-changed' }, 'changed')));
  if (drawn.has(full)) {
    show(frame, drawn.get(full));
    return holder;
  }
  frame.append(h('span', { class: 'muted small' }, 'Drawing…'));
  const id = `approach-${++diagramIds}`;
  loadMermaid().then((mermaid) => mermaid.render(id, full)).then(({ svg: markup }) => {
    drawn.set(full, markup);
    show(frame, markup);
  }).catch((error) => {
    document.getElementById(`d${id}`)?.remove();
    frame.replaceChildren(h('p', { class: 'muted small' }, `The diagram could not be drawn (${error.message || error}).`), h('pre', {}, source));
  });
  return holder;
}

// Comments

function sectionComments(item, key) {
  const list = comments(item, key);
  if (!list.length) return null;
  return h('div', { class: 'comments' }, list.map((comment) => h('div', { class: `comment${comment.sentAt ? ' sent' : ''}`, 'data-comment': comment.id },
    h('div', { class: 'comment-head' }, icon('you'), h('strong', {}, 'You'), h('span', { class: 'muted small' }, `${relative(comment.at)} ago`),
      h('span', { class: 'muted small push' }, comment.sentAt ? `Read by the ${comment.sentTo} ${relative(comment.sentAt)} ago` : `Goes to ${commentRecipient(key)}`),
      !comment.sentAt && h('button', { class: 'ghost tiny-button', title: 'Delete', onclick: () => act(item.id, 'uncomment', { comment: comment.id }) }, icon('cross'))),
    comment.quote && h('div', { class: 'comment-quote' }, comment.quote),
    h('div', { class: 'comment-text' }, comment.text))));
}

// A section's commentable text, as text nodes with their offsets: highlights and selections count the same way.
function sectionText(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => (node.parentElement.closest('.no-anchor, textarea, button') ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const nodes = [];
  let text = '';
  while (walker.nextNode()) {
    nodes.push({ node: walker.currentNode, start: text.length });
    text += walker.currentNode.data;
  }
  return { nodes, text };
}

// Marks each quoted comment in the section's text; clicking a mark shows its comments.
function highlight(root, list) {
  const quoted = list.filter((comment) => comment.quote);
  if (!quoted.length || !root.isConnected) return;
  const { nodes, text } = sectionText(root);
  for (const range of highlightRanges(text, quoted).reverse()) {
    const sent = range.comments.every((comment) => comment.sentAt);
    for (const entry of [...nodes].reverse()) {
      const from = Math.max(range.start, entry.start) - entry.start, to = Math.min(range.end, entry.start + entry.node.data.length) - entry.start;
      if (from >= to) continue;
      const middle = entry.node.splitText(from);
      middle.splitText(to - from);
      const mark = h('mark', { class: `anchor${sent ? ' sent' : ''}`, title: range.comments.map((comment) => comment.text).join('\n—\n') });
      mark.addEventListener('click', () => {
        const cards = range.comments.map((comment) => root.parentElement.querySelector(`[data-comment="${comment.id}"]`)).filter(Boolean);
        cards[0]?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
        for (const card of cards) card.classList.add('flash');
        setTimeout(() => cards.forEach((card) => card.classList.remove('flash')), 1200);
      });
      middle.replaceWith(mark);
      mark.append(middle);
    }
  }
}

const composer = { item: null, draft: null, text: null };

function openComposer(itemId, key, quote, rect, occurrence = 0) {
  composer.item = itemId;
  composer.draft = `${itemId}:composer:${key}:${occurrence}:${quote}`;
  const pop = document.getElementById('comment-pop');
  const text = h('textarea', { rows: 3, placeholder: `Goes to ${commentRecipient(key)}`, class: 'you-input' }, drafts.get(composer.draft) || '');
  composer.text = text;
  let saving = false;
  // The composer stays open with its text until the server has the comment, so a failed save loses nothing.
  const draftKey = composer.draft;
  const save = async () => {
    if (saving || !text.value.trim()) return;
    saving = true;
    submit.disabled = true;
    submit.textContent = 'Saving…';
    try {
      await api(`/api/items/${itemId}/comment`, { section: key, quote, occurrence, text: text.value });
      // The person may have moved on and opened another comment box meanwhile: only this box closes, and its draft goes.
      text.value = '';
      drafts.delete(draftKey);
      if (composer.text === text) closeComposer();
      toast('Comment saved');
      await refresh(true, true);
    } catch (error) {
      toast(error.message, true);
      saving = false;
      submit.disabled = false;
      submit.textContent = 'Comment';
    }
  };
  const submit = h('button', { class: 'primary', onclick: save }, 'Comment');
  text.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) save();
    if (event.key === 'Escape') closeComposer();
  });
  pop.replaceChildren(
    h('div', { class: 'pop-head' }, icon('comment'), `Comment on the ${{ source: 'original task', research: 'research', score: 'score', plan: 'plan', result: 'result', general: 'task' }[key]}`),
    quote && h('div', { class: 'comment-quote' }, quote),
    text,
    h('div', { class: 'row' }, h('span', { class: 'muted small' }, '⌘↩ saves'), h('button', { class: 'ghost push', onclick: () => { text.value = ''; closeComposer(); } }, 'Cancel'), submit));
  const box = rect || document.querySelector(`[data-section="${key}"]`)?.getBoundingClientRect();
  pop.hidden = false;
  const top = box ? Math.min(window.innerHeight - pop.offsetHeight - 12, box.bottom + 8) : 80;
  const left = box ? Math.min(window.innerWidth - pop.offsetWidth - 12, Math.max(12, box.left)) : 80;
  pop.style.top = `${Math.max(12, top)}px`;
  pop.style.left = `${left}px`;
  document.getElementById('select-comment').hidden = true;
  getSelection()?.removeAllRanges();
  text.focus();
}

// A comment box closed before it was saved keeps its words for the next time the same box opens.
function closeComposer() {
  if (composer.draft) {
    if (composer.text?.value.trim()) drafts.set(composer.draft, composer.text.value);
    else drafts.delete(composer.draft);
  }
  document.getElementById('comment-pop').hidden = true;
  Object.assign(composer, { item: null, draft: null, text: null });
  if (pending) render();
}

function selectionTarget() {
  const selection = getSelection();
  if (!selection || selection.isCollapsed || !selection.rangeCount) return null;
  const range = selection.getRangeAt(0);
  const start = range.startContainer.parentElement?.closest('[data-section]');
  const end = range.endContainer.parentElement?.closest('[data-section]');
  const quote = selection.toString().trim();
  if (!start || start !== end || !quote || quote.length > 1000) return null;
  const { nodes, text } = sectionText(start);
  const first = nodes.find((entry) => entry.node === range.startContainer);
  const offset = first ? first.start + range.startOffset : 0;
  return { section: start.dataset.section, quote, occurrence: occurrenceAt(text, quote, offset), rect: range.getBoundingClientRect() };
}

document.addEventListener('mouseup', () => setTimeout(() => {
  const button = document.getElementById('select-comment');
  const target = selectionTarget();
  if (!target || composer.item) { button.hidden = true; return; }
  button.hidden = false;
  button.style.top = `${Math.max(8, target.rect.top - button.offsetHeight - 6)}px`;
  button.style.left = `${Math.max(8, target.rect.left + target.rect.width / 2 - button.offsetWidth / 2)}px`;
  button.onclick = () => openComposer(ui.selected, target.section, target.quote, target.rect, target.occurrence);
}, 0));

// Other panels

function activity(item) {
  const events = [
    ...(item.history || []).map((entry) => ({ at: entry.at, node: h('li', {}, h('span', { class: 'event' }, entry.event), entry.detail && h('span', { class: 'muted' }, ` ${entry.detail}`), h('span', { class: 'muted small push' }, relative(entry.at))) })),
    ...(item.answers || []).map((answer) => ({ at: answer.at, node: h('li', { class: 'mine' }, icon('you'), h('span', {}, `${answer.question} → `, h('strong', {}, answer.answer)), h('span', { class: 'muted small push' }, relative(answer.at))) })),
  ].sort((a, b) => String(b.at).localeCompare(String(a.at)));
  return h('section', { class: 'card k-plain' },
    h('header', { class: 'card-head' }, h('span', { class: 'card-label' }, 'Activity'),
      h('button', { class: 'ghost small push', onclick: () => openComposer(item.id, 'general', '', null) }, icon('comment'), 'Comment on the task')),
    sectionComments(item, 'general'),
    h('details', { class: 'history' }, h('summary', {}, `History (${events.length})`), h('ul', {}, events.map((event) => event.node))));
}

function newTask() {
  return h('div', { class: 'new-form' },
    h('h2', { class: 'detail-title' }, 'New task'),
    h('p', { class: 'muted' }, 'It goes through the same research as a crash or a meeting action item.'),
    h('input', { type: 'text', placeholder: 'Title', value: drafts.get('new:title') || '', oninput: (event) => drafts.set('new:title', event.target.value) }),
    draft('new:text', 'What and why: paste notes, links or a dictation', 8),
    h('div', { class: 'row' }, h('button', { class: 'primary', onclick: async () => {
      try {
        const { id } = await api('/api/items', { title: drafts.get('new:title') || '', text: drafts.get('new:text') || '' });
        drafts.delete('new:title');
        drafts.delete('new:text');
        await refresh(true, true);
        select(id);
      } catch (error) {
        toast(error.message, true);
      }
    } }, 'Add and research'), h('button', { class: 'ghost', onclick: () => select(null) }, 'Cancel')));
}

function calibrationPanel() {
  const bands = calibration(state.items);
  return h('div', { class: 'calibration' },
    h('h2', { class: 'detail-title' }, 'Calibration'),
    h('p', { class: 'muted' }, 'Of the items you decided on, the share you took on, per score band. A good score rises left to right.'),
    h('div', { class: 'bars' }, bands.map((band) => h('div', { class: 'band' },
      h('div', { class: 'band-bar' }, h('span', { style: `height:${Math.round((band.share ?? 0) * 100)}%` })),
      h('div', { class: 'small' }, band.share === null ? '–' : percent(band.share)),
      h('div', { class: 'muted small' }, `${Math.round(band.low * 100)}–${Math.round(band.high * 100)}%`),
      h('div', { class: 'muted small' }, `${band.decided} decided`)))));
}

// Rendering

let pending = false;

function attention() {
  const active = document.activeElement;
  const typing = active && (active.tagName === 'TEXTAREA' || (active.tagName === 'INPUT' && active.type !== 'checkbox'));
  return { typing, composing: composer.item, selecting: selectionTarget() };
}

function busy() {
  return redrawWaits(false, attention());
}

function render(asked = false) {
  if (!state) return;
  if (redrawWaits(asked, attention())) {
    pending = true;
    return;
  }
  pending = false;
  document.body.classList.toggle('has-detail', Boolean(ui.selected));
  const selected = state.items.find((entry) => entry.id === ui.selected);
  const alone = ui.full && Boolean(selected);
  document.body.classList.toggle('full-page', alone);
  document.title = alone ? `${identifier(selected)} · ${selected.title}` : `Inbox · ${state.repository}`;
  const keys = {
    sidebar: JSON.stringify([ui.view, ui.selected === 'calibration', counts(state.items), state.sources, state.settings, state.host, state.meetings]),
    list: JSON.stringify([ui.view, ui.selected, state.threshold, state.items.map((item) => [item.id, item.state, item.updatedAt, item.score, (item.comments || []).length])]),
    detail: JSON.stringify([ui.selected, ui.full, ui.snooze, ui.dismiss, selected, state.web, Boolean(renderMarkdown), sessions.get(ui.selected)?.version,
      state.items.filter((entry) => entry.parent === ui.selected).map((entry) => [entry.id, entry.state])]),
  };
  for (const [part, build] of [['sidebar', sidebar], ['list', list], ['detail', detail]]) {
    if (shown[part] === keys[part]) continue;
    const node = document.getElementById(part);
    const scroll = node.scrollTop;
    const thread = node.querySelector('[data-thread]');
    const sameThread = thread && thread.dataset.thread === ui.selected;
    const stick = !sameThread || thread.scrollTop + thread.clientHeight >= thread.scrollHeight - 24;
    const threadTop = thread?.scrollTop;
    node.replaceChildren(...[build()].flat(Infinity).filter(Boolean));
    node.scrollTop = scroll;
    const fresh = node.querySelector('[data-thread]');
    if (fresh) fresh.scrollTop = stick ? fresh.scrollHeight : threadTop;
    shown[part] = keys[part];
  }
}

async function refresh(force = false, now = false) {
  try {
    const data = await api(`/api/state${state && !force ? `?revision=${state.revision}` : ''}`);
    if (data.unchanged) {
      if (pending) render();
      return;
    }
    state = data;
    if (now) shown = { sidebar: '', list: '', detail: '' };
    render(now);
  } catch (error) {
    toast(`Can't reach the inbox server: ${error.message}`, true);
  }
}

document.addEventListener('keydown', (event) => {
  if (!state || event.metaKey || event.ctrlKey || event.altKey) return;
  const target = event.target;
  if (target.tagName === 'TEXTAREA' || target.tagName === 'INPUT') return;
  if (event.key === 'Escape') {
    if (composer.item) closeComposer();
    else if (document.querySelector('.diagram-holder.expanded')) document.querySelector('.diagram-holder.expanded').classList.remove('expanded');
    else if (ui.full) leaveFull();
    else select(null);
    return;
  }
  if (event.key === 'f') {
    if (ui.full) leaveFull();
    else openFull();
    return;
  }
  // The arrows scroll a full page, where no list shows what they would move to.
  if ((ui.full ? ['j', 'k'] : ['j', 'k', 'ArrowDown', 'ArrowUp']).includes(event.key)) {
    const ids = listed(state.items, ui.view).flatMap((group) => group.items.map((item) => item.id));
    if (!ids.length) return;
    const index = ids.indexOf(ui.selected);
    const step = event.key === 'j' || event.key === 'ArrowDown' ? 1 : -1;
    const next = index < 0 ? ids[0] : ids[Math.max(0, Math.min(ids.length - 1, index + step))];
    event.preventDefault();
    select(next);
    document.querySelector(`.item-row[data-id="${next}"]`)?.scrollIntoView({ block: 'nearest' });
  }
});
document.addEventListener('focusout', () => setTimeout(() => pending && render(), 0));
document.addEventListener('selectionchange', () => { if (pending && !busy()) render(); });

// The address changed under the page: Back or Forward, so it shows what the address says.
addEventListener('popstate', () => {
  if (returning) {
    const { id } = returning;
    returning = null;
    if (state) showList(id);
    return;
  }
  const { selected, full } = pageState(location.search);
  ui.full = full;
  if (state) select(selected);
});

Object.assign(ui, pageState(location.search));
if (!token) toast('Open the address the server printed; it carries the access token after #.', true);
refresh(true).then(() => { if (ui.selected) select(ui.selected); });
setInterval(() => {
  refresh();
  if (state?.items.find((entry) => entry.id === ui.selected)?.kickoff) loadSession(ui.selected);
}, 3000);
