// Pure view logic: which list an item sits in, what the person can do with it, how numbers read and where refs link.

export const VIEWS = [
  { key: 'inbox', title: 'Needs you', states: ['needs-you', 'split', 'covered', 'plan-ready', 'failed'] },
  { key: 'ready', title: 'Ready', states: ['ready'] },
  { key: 'active', title: 'In progress', states: ['new', 'triaging', 'planning', 'implementing', 'replying'] },
  { key: 'review', title: 'In review', states: ['in-review'] },
  { key: 'closed', title: 'Closed', states: ['done', 'dismissed', 'snoozed', 'elsewhere'] },
];

// The order groups appear in inside a list, most urgent first.
const STATE_ORDER = ['plan-ready', 'needs-you', 'split', 'failed', 'covered', 'ready', 'triaging', 'new', 'planning', 'implementing',
  'replying', 'in-review', 'done', 'snoozed', 'elsewhere', 'dismissed'];

const STATE_LABELS = {
  new: 'Waiting for research', triaging: 'Researching', 'needs-you': 'Has questions', covered: 'Nothing left to do', split: 'Split into subtasks', ready: 'Ready',
  elsewhere: 'Not for this repository', planning: 'Planning', 'plan-ready': 'Plan ready', implementing: 'Building',
  replying: 'Claude is answering',  'in-review': 'In review', done: 'Done', dismissed: 'Dismissed', snoozed: 'Snoozed', failed: 'Failed',
};

const SOURCE_LABELS = { sentry: 'Sentry', superwhisper: 'Meeting', manual: 'Manual', subtask: 'Subtask', gitlab: 'GitLab' };

// A held run may need a sign-in only the person can do, so it waits with the other items that need them.
export function viewOf(item) {
  if (waitingFor(item)) return VIEWS[0].key;
  return (VIEWS.find((entry) => entry.states.includes(item.state)) || VIEWS[0]).key;
}

export function stateLabel(state) {
  return STATE_LABELS[state] || state;
}

export function sourceLabel(source) {
  return SOURCE_LABELS[source] || source;
}

export function identifier(item) {
  const short = String(item.id || '').slice(0, 4).toUpperCase();
  if (item.source === 'sentry' && item.signal && item.signal.shortId) return item.signal.shortId;
  if (item.source === 'gitlab' && item.signal && item.signal.iid) return `GL-${item.signal.iid}`;
  return `${{ superwhisper: 'MTG', subtask: 'SUB' }[item.source] || 'TSK'}-${short}`;
}

export function scoreValue(item) {
  return item.score && typeof item.score.value === 'number' ? item.score.value : null;
}

export function percent(value) {
  return typeof value === 'number' ? `${Math.round(value * 100)}%` : '–';
}

export function scoreBand(value, threshold = 0.8) {
  if (typeof value !== 'number') return 'none';
  return value >= threshold ? 'high' : value >= threshold / 2 ? 'mid' : 'low';
}

// The parts a score is made of, each with its weight, so the page can draw the sum instead of describing it.
export function scoreParts(score) {
  if (!score) return [];
  if (score.formula === 'not for this repository') return [];
  if (typeof score.signal === 'number') {
    return [{ key: 'agent', label: "Agent's judgment", weight: 0.6, value: score.agent },
      { key: 'signal', label: "Sentry's numbers", weight: 0.4, value: score.signal }];
  }
  return [{ key: 'agent', label: "Agent's judgment", weight: 1, value: score.agent }];
}

export function signalParts(score) {
  if (!score || !score.parts) return [];
  return Object.keys(score.parts).map((key) => ({ key, value: score.parts[key], weight: score.weights[key] }));
}

// One list per view, in groups by state; higher scores first, ties to what changed most recently.
export function listed(items, view) {
  const chosen = view === 'all' ? items : items.filter((item) => viewOf(item) === view);
  const groups = new Map();
  for (const state of STATE_ORDER) groups.set(state, []);
  for (const item of chosen) (groups.get(item.state) || groups.set(item.state, []).get(item.state)).push(item);
  return [...groups].filter(([, members]) => members.length).map(([state, members]) => ({
    state, title: stateLabel(state),
    items: members.sort((a, b) => (scoreValue(b) ?? -1) - (scoreValue(a) ?? -1) || String(b.updatedAt).localeCompare(String(a.updatedAt))),
  }));
}

export function counts(items) {
  return Object.fromEntries([...VIEWS.map((entry) => [entry.key, items.filter((item) => viewOf(item) === entry.key).length]), ['all', items.length]]);
}

// The page's own address for a task. The token stays in the fragment, so the link opens without asking for anything.
export function itemLink(origin, id, token, full = false) {
  return `${origin}/${pageQuery(id, full)}#${token}`;
}

// What the address says is open: a task beside the list, or on a page of its own.
export function pageQuery(id, full = false) {
  return id ? `?item=${encodeURIComponent(id)}${full && isTask(id) ? '&full=1' : ''}` : '';
}

export function pageState(search) {
  const query = new URLSearchParams(search);
  const selected = query.get('item');
  return { selected, full: query.get('full') === '1' && isTask(selected) };
}

export function isTask(id) {
  return Boolean(id) && !['new', 'calibration'].includes(id);
}

export function actions(item) {
  const triaged = item.triage && item.triage.status === 'finished';
  const split = ((item.triage && item.triage.subtasks) || []).length > 1;
  const shown = split ? itemActions(item, triaged).filter((action) => action !== 'start') : itemActions(item, triaged);
  // Every start offers both ways: plan first, or skip the plan for work that doesn't need one.
  return shown.flatMap((action) => (action === 'start' ? ['start', 'build'] : [action]));
}

function itemActions(item, triaged) {
  switch (item.state) {
    case 'needs-you': return ['start', 'retriage', 'snooze', 'dismiss'];
    case 'covered': return ['dismiss', 'start', 'retriage'];
    case 'split': return ['retriage', 'snooze', 'dismiss'];
    case 'ready': return ['start', 'retriage', 'snooze', 'dismiss'];
    case 'failed': return [...(triaged ? ['start'] : []), 'retriage', 'dismiss'];
    case 'plan-ready': return ['approve', 'dismiss'];
    case 'planning': case 'implementing': case 'replying': return ['stop'];
    case 'new': case 'triaging': return ['dismiss'];
    case 'elsewhere': return ['restore', 'dismiss'];
    case 'dismissed': case 'snoozed': case 'done': return ['restore'];
    default: return [];
  }
}

// Where the item is on its way from the source to done, as steps the page draws in a row.
const STAGES = ['Source', 'Research', 'Plan', 'Build', 'Review', 'Done'];
const STAGE_OF = { new: 1, triaging: 1, 'needs-you': 1, covered: 1, split: 1, ready: 1, elsewhere: 1, planning: 2, 'plan-ready': 2,
  implementing: 3, 'in-review': 4, done: 5 };

export function stages(item) {
  const kickoff = item.kickoff || {};
  const failedAt = item.state === 'failed' ? (item.kickoff ? (kickoff.plan || kickoff.direct ? 3 : 2) : 1) : null;
  const closed = ['dismissed', 'snoozed'].includes(item.state);
  // An answer to a message stays at the step the item waited on when the person wrote.
  const replyingAt = item.state === 'replying' ? (STAGE_OF[kickoff.waiting] ?? (kickoff.plan ? 3 : 2)) : null;
  const reached = failedAt ?? replyingAt ?? STAGE_OF[item.state] ?? (closed ? (item.kickoff ? 2 : 1) : 1);
  const waiting = ['needs-you', 'covered', 'split', 'ready', 'plan-ready', 'in-review'].includes(item.state);
  const skipped = kickoff.direct && !kickoff.plan ? STAGES.indexOf('Plan') : -1;
  return STAGES.map((title, index) => ({
    title,
    status: index === skipped && (index < reached || item.state === 'done') ? 'skipped'
      : index < reached || item.state === 'done' ? 'done'
      : index === reached ? (failedAt !== null ? 'failed' : closed ? 'stopped' : waiting ? 'waiting' : 'current') : 'todo',
  }));
}

// Only web links become anchors; any other ref (a path, a commit) links only when the repository's web address is known.
export function safeUrl(ref) {
  try {
    const url = new URL(ref);
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : null;
  } catch {
    return null;
  }
}

export function refLink(ref, web, target = 'main') {
  const text = String(ref || '').trim();
  const direct = safeUrl(text);
  if (direct) return direct;
  if (!safeUrl(web || '')) return null;
  const lab = /gitlab/i.test(new URL(web).host) ? '/-' : '';
  if (/^[0-9a-f]{7,40}$/i.test(text)) return `${web}${lab}/commit/${text}`;
  const match = text.match(/^([\w.@+-]+(?:\/[\w.@+-]+)*\.[\w]+|[\w.@+-]+(?:\/[\w.@+-]+)+\/?)(?::(\d+)(?:-(\d+))?)?$/);
  if (!match) return null;
  const path = match[1].replace(/\/$/, '').split('/').map(encodeURIComponent).join('/');
  const line = match[2] ? `#L${match[2]}${match[3] ? `-L${match[3]}` : ''}` : '';
  // GitHub and GitLab redirect a blob link to a folder to its tree, so only a trailing slash says "folder" for sure.
  return `${web}${lab}/${match[1].endsWith('/') ? 'tree' : 'blob'}/${encodeURIComponent(target)}/${path}${line}`;
}

// Long paths read by their last two parts; the full ref stays in the tooltip.
export function shortRef(ref) {
  const text = String(ref || '');
  if (safeUrl(text) || !text.includes('/')) return text;
  const parts = text.replace(/\/$/, '').split('/');
  return parts.length > 2 ? `…/${parts.slice(-2).join('/')}` : text;
}

export function relative(stamp, now = Date.now()) {
  const time = typeof stamp === 'number' ? stamp * 1000 : Date.parse(stamp);
  if (!Number.isFinite(time)) return '';
  const seconds = Math.max(0, Math.round((now - time) / 1000));
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

// Whether "80%" has meant 80%: of the items the person decided on, the share in each score band they took on.
export function calibration(items) {
  const bands = [0, 0.2, 0.4, 0.6, 0.8].map((low) => ({ low, high: low + 0.2, taken: 0, dismissed: 0 }));
  for (const item of items) {
    const value = scoreValue(item);
    if (value === null) continue;
    const band = bands[Math.min(4, Math.floor(value * 5))];
    if (item.kickoff) band.taken += 1;
    else if (item.state === 'dismissed') band.dismissed += 1;
  }
  return bands.map((band) => ({ ...band, decided: band.taken + band.dismissed, share: band.taken + band.dismissed ? band.taken / (band.taken + band.dismissed) : null }));
}

export function gateSummary(gate) {
  if (!gate) return null;
  const failing = gate.filter((check) => !check.ok);
  return failing.length === 0 ? 'Would start on its own' : `Waits on ${failing.length} of ${gate.length} checks`;
}

export function resumeCommand(item) {
  const kickoff = item.kickoff || {};
  const cwd = kickoff.cwd || kickoff.worktree;
  if (!cwd || !kickoff.session) return null;
  const quote = (value) => `'${String(value).replace(/'/g, `'\\''`)}'`;
  return `cd ${quote(cwd)} && claude --resume ${kickoff.session}`;
}

export function comments(item, section) {
  return (item.comments || []).filter((comment) => section === undefined || comment.section === section);
}

// Who reads a section's comments next, so the person knows what a comment will do.
export function commentRecipient(section) {
  return { source: 'the next research run or first plan', research: 'the next research run or first plan',
    score: 'the next research run or first plan', general: 'the next research or plan run', plan: 'the planning agent with your next reply or approval', result: 'nobody: a note for you' }[section];
}

function stripWhitespace(text) {
  const map = [];
  let stripped = '';
  for (let index = 0; index < text.length; index += 1) {
    if (!/\s/.test(text[index])) {
      map.push(index);
      stripped += text[index];
    }
  }
  return { map, stripped };
}

// Which occurrence of the quote a selection starting at offset picked, so a repeated phrase keeps its place.
export function occurrenceAt(text, quote, offset) {
  const { map, stripped } = stripWhitespace(text);
  const needle = String(quote || '').replace(/\s+/g, '');
  let count = 0;
  for (let found = stripped.indexOf(needle); needle && found >= 0; found = stripped.indexOf(needle, found + 1)) {
    if (map[found] >= offset) return count;
    count += 1;
  }
  return 0;
}

// Where each quoted comment sits in a section's text, ignoring whitespace, which selection and rendering disagree on.
// Comments on the same fragment share one range; a comment whose occurrence is gone falls back to the first.
export function highlightRanges(text, quotes) {
  const { map, stripped } = stripWhitespace(text);
  const taken = [];
  for (const quote of quotes) {
    const needle = String(quote.quote || '').replace(/\s+/g, '');
    if (!needle) continue;
    const found = [];
    for (let at = stripped.indexOf(needle); at >= 0; at = stripped.indexOf(needle, at + 1)) found.push(at);
    if (!found.length) continue;
    const at = found[quote.occurrence] ?? found[0];
    const start = map[at], end = map[at + needle.length - 1] + 1;
    const same = taken.find((other) => other.start === start && other.end === end);
    if (same) same.comments.push(quote);
    else if (!taken.some((other) => start < other.end && other.start < end)) taken.push({ start, end, comments: [quote] });
  }
  return taken.sort((a, b) => a.start - b.start);
}

// Flowcharts get the page's own colors for new and changed nodes; the research may only name the classes.
export function diagramSource(diagram, dark) {
  const source = String(diagram || '').trim();
  if (!/^(flowchart|graph)\b/.test(source)) return source;
  const [fresh, changed] = dark
    ? ['fill:#123524,stroke:#3fb27f,color:#d8f5e6', 'fill:#3a2c0c,stroke:#d9a23c,color:#f7e7c4']
    : ['fill:#e3f6ec,stroke:#2f9e6b,color:#0f3d27', 'fill:#fdf1d8,stroke:#c98a12,color:#4a3205'];
  return `${source}\nclassDef new ${fresh}\nclassDef changed ${changed}`;
}

// The subtasks research left, each with the item it became once started; items split off by earlier research follow.
export function subtaskRows(item, items) {
  const subtasks = (item.triage && item.triage.subtasks) || [];
  const byId = new Map(items.map((entry) => [entry.id, entry]));
  const rows = subtasks.map((subtask, index) => ({ ...subtask, index, child: (subtask.item && byId.get(subtask.item)) || null }));
  const linked = new Set(rows.map((row) => row.child && row.child.id));
  const earlier = items.filter((entry) => entry.parent === item.id && !linked.has(entry.id));
  return { rows, earlier };
}

// The person can message an item's session once it has had a run, whenever no run is going.
export function canMessage(item) {
  const kickoff = item.kickoff || {};
  return ['plan-ready', 'in-review', 'failed'].includes(item.state) && Boolean(kickoff.session && kickoff.log);
}

// Who sent a run's prompt, in the person's terms: their own message, their reply or approval, or the inbox's brief.
export function turnLabel(turn) {
  const prompt = String(turn.prompt || '');
  if (turn.phase === 'message') return { who: 'you', label: 'You' };
  if (turn.phase === 'revise' || prompt.startsWith('The person replied to your plan') || prompt.startsWith('Their comments on the plan')) {
    return { who: 'you', label: 'You replied to the plan' };
  }
  if (prompt.startsWith('The person approved your plan')) return { who: 'you', label: 'You approved the plan' };
  if (turn.phase === 'implement') return { who: 'inbox', label: 'The inbox asked Claude to implement it, without a plan' };
  return { who: 'inbox', label: 'The inbox asked Claude to plan it' };
}

export function attachmentSource(entry) {
  if (entry.missing) return 'Deleted since; the copy Claude wrote';
  return entry.source === 'folder' ? "In the task's folder" : 'Written during the conversation';
}

// A background redraw would drop what the person is typing or selecting, so it waits until they're done. A redraw the
// person asked for, by picking a task, a list or an action, goes ahead: waiting would leave their click with no effect.
export function redrawWaits(asked, { typing, composing, selecting }) {
  return !asked && Boolean(typing || composing || selecting);
}

// What an active run is held for, or null when it isn't. The next check is a time of day, so an unchanged page stays true.
export function waitingFor(item) {
  const waiting = item.kickoff?.waitingFor;
  if (!waiting || !['planning', 'implementing', 'replying'].includes(item.state)) return null;
  const next = waiting.nextCheck ? `at ${new Date(waiting.nextCheck * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}` : 'soon';
  return { missing: waiting.missing || [], checking: Boolean(waiting.checking), next };
}
