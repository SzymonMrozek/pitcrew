import {pixelDiff, splitRows, globMatch} from './diff.mjs';
import {ReviewTime, formatReviewTime} from './review-time.mjs';
import {languageFor, highlightRows, highlightLines} from './highlight.mjs';
import {configureModules, moduleFor, moduleLabel, moduleColors} from './modules.mjs';
import {CONTEXT_STEP, contextGaps, expandGap, expandAll, fullyExpanded, withContext} from './context.mjs';
import {NAVIGATION, navigationLinks, rankDefinitions} from './definitions.mjs';
import {mountQueue, commitCount} from './queue.mjs';
import {isMarkdown, renderMarkdown} from './markdown.mjs';
import {diffStats, signed} from './stats.mjs';
import {codeSpans, moduleFootprint, hotspots, moduleGraphDrawing, graphMermaid, summaryFiles, topFindings, TEST_KINDS} from './summary.mjs';
import {feedbackWhere, mountElementFeedback} from './element-feedback.mjs';
import {extensionCounts, extensionLabel, fileExtension, isAssetFile} from './files.mjs';
const $ = selector => document.querySelector(selector);
const token = location.hash.slice(1) || sessionStorage.getItem('review-token');
if (token) sessionStorage.setItem('review-token', token);
const refreshQueue = mountQueue(document.querySelector('#queue-content'), token, error => {if (error) notice(error.message);}, undefined,
  () => run(async () => {state = await api('state'); updateChrome();}));
const reviewId = new URLSearchParams(location.search).get('review');
document.querySelector('.brand').href = location.pathname + location.search + '#' + token;
document.querySelector('#queue-page').href = '/queue.html' + (reviewId ? '?review=' + encodeURIComponent(reviewId) : '') + '#' + token;
document.querySelector('#queue').onclick = () => {document.querySelector('#queue-dialog').showModal(); void refreshQueue();};
document.querySelector('#overview-link').href = '/overview.html#' + token;
globalThis.matchMedia?.('(max-width: 700px)').addEventListener('change', () => run(load));
let {scope: reviewScope, comparison, iteration} = readSelection(new URLSearchParams(location.search));
const watchedMerge = new URLSearchParams(location.search).get('merge');
let mergeLogLoading = false, mergeLogRunning = false, mergeLogId;
let definitionsRequested = false, state, active, tab = 'summary', commentTarget, lineSelection, renderVersion = 0, loadVersion = 0, simulatorOpening = false, devMenuTriggering = false, claudeConversationOpening = false;
const images = new Map();
// Expanded context survives lazy remounting; keyed by scope, file and fingerprint so edits reset it.
const expansions = new Map(), fileLines = new Map(), sources = new Map();
let definitionNames = new Map(), definitionMenu, sourceHistory = [], pendingLine, feedbackTab = 'open';
const HIDDEN_TYPES_KEY = 'local-review:hidden-file-types';
const hiddenTypes = readHiddenTypes();
let revealedFile;
let feedObserver, scrollFrame, scrollTarget, moduleColorMap = new Map();
const el = (tag, className, text) => {const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = text; return node;};
const button = (text, action, className) => {const node = el('button', className, text); node.type = 'button'; node.onclick = () => run(action); return node;};
const notice = message => {$('#notice').textContent = message; $('#notice').hidden = !message;};
async function run(action) {try {await action();} catch (error) {notice(error.message);}}
function readSelection(params) {
  let scope = params.get('iteration') || 'full', comparison = params.get('compare');
  if (['branch-start', 'target'].includes(scope)) {comparison ||= scope; scope = 'full';}
  comparison ||= 'full';
  return {scope, comparison, iteration: scope === 'full' ? comparison : scope};
}
function scopedPath(path, scope = iteration) {if (reviewId) path += (path.includes('?') ? '&' : '?') + 'review=' + encodeURIComponent(reviewId); if (watchedMerge) path += (path.includes('?') ? '&' : '?') + 'merge=' + encodeURIComponent(watchedMerge); return path + (scope ? (path.includes('?') ? '&' : '?') + 'iteration=' + encodeURIComponent(scope) : '');}
async function api(path, body) {
  const response = await fetch('/api/' + scopedPath(path), {headers: {'X-Review-Token': token || '', ...(body === undefined ? {} : {'Content-Type': 'application/json'})}, ...(body === undefined ? {} : {method: 'POST', body: JSON.stringify(body)})});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Request failed');
  return result;
}
function filterReason(file) {
  const s = state.settings;
  if (s.hideLocalization && file.kind === 'localization') return 'Localization';
  if (s.hideTests && file.kind === 'test') return 'Unit tests';
  if (s.hideViews && file.kind === 'view') return 'Views and navigation';
  if (s.hideManifests && file.kind === 'manifest') return 'Project manifests';
  if (s.hideGenerated && file.kind === 'generated') return 'Generated code';
  const pattern = s.exclude.find(pattern => globMatch(pattern, file.path));
  return pattern ? `Excluded by ${pattern}` : '';
}
function hidden(file) {return Boolean(filterReason(file));}
function viewed(file) {return state.session.viewed[file.id] === file.fingerprint;}
function visibleComments() {
  const comments = state.session.comments;
  return $('#hide-agent-comments').checked ? comments.filter(comment => comment.author?.kind !== 'agent-review') : comments;
}
function commentAnchor(comment) {
  return comment.author?.kind === 'agent-review' ? comment.line : (comment.endLine ?? comment.line);
}
function isSnapshot(file) {return file.kind === 'snapshot' && file.image;}
function isAsset(file) {return !isSnapshot(file) && isAssetFile(file);}
function tabFor(file) {return isSnapshot(file) ? 'snapshot' : isAsset(file) ? 'assets' : 'all';}
function filesInTab() {
  if (tab === 'all') return state.files.filter(file => tabFor(file) === 'all');
  if (tab === 'assets') return state.files.filter(isAsset);
  if (tab !== 'snapshot') return state.files;
  const appearance = $('#snapshot-appearance').value;
  return state.files.filter(file => isSnapshot(file) &&
    (appearance === 'all' || file.path.split('/').at(-1).toLowerCase().split('.').slice(1, -1).includes(appearance)));
}
function visibleFiles() {
  const search = $('#search').value.toLowerCase();
  return filesInTab().filter(file => ($('#show-hidden').checked || !hidden(file)) && (!$('#only-unviewed').checked || !viewed(file)) && file.path.toLowerCase().includes(search) && typeShown(file));
}
function filtersTypes() {return tab === 'all' || tab === 'assets';}
function typeShown(file) {return !filtersTypes() || file.id === revealedFile || !hiddenTypes[tab].has(fileExtension(file.path));}
function readHiddenTypes() {
  let stored = {};
  try {stored = JSON.parse(globalThis.localStorage?.getItem(HIDDEN_TYPES_KEY) ?? '{}') ?? {};}
  catch {}
  const types = name => new Set(Array.isArray(stored[name]) ? stored[name].filter(value => typeof value === 'string') : []);
  return {all: types('all'), assets: types('assets')};
}
function saveHiddenTypes() {
  try {globalThis.localStorage?.setItem(HIDDEN_TYPES_KEY, JSON.stringify({all: [...hiddenTypes.all], assets: [...hiddenTypes.assets]}));}
  catch {}
}
function revealFile(file) {
  tab = tabFor(file); revealedFile = file.id;
  if (tab === 'snapshot' && !filesInTab().includes(file)) $('#snapshot-appearance').value = 'all';
}
function typeOption(text, checked, onchange, className = 'type-option') {
  const label = el('label', className), box = el('input');
  box.type = 'checkbox'; box.checked = checked; box.onchange = () => run(async () => {onchange(box.checked); revealedFile = null; saveHiddenTypes(); await load();});
  label.append(box, text);
  return {label, box};
}
function renderTypeFilter() {
  const menu = $('#type-filter'), counts = filtersTypes() ? extensionCounts(filesInTab()) : [];
  menu.hidden = !counts.length;
  if (!counts.length) {menu.open = false; return;}
  const hiddenExtensions = hiddenTypes[tab], off = counts.filter(({extension}) => hiddenExtensions.has(extension)).length;
  $('#type-filter-summary').textContent = off ? `File types · ${counts.length - off} of ${counts.length}` : 'File types';
  const current = globalThis.document?.activeElement, focused = current?.closest?.('#type-filter-options') ? current.dataset.extension : undefined;
  const all = typeOption('All file types', !off, checked => {for (const {extension} of counts) checked ? hiddenExtensions.delete(extension) : hiddenExtensions.add(extension);}, 'type-option type-all');
  all.box.indeterminate = off > 0 && off < counts.length; all.box.dataset.extension = '*';
  $('#type-filter-options').replaceChildren(all.label, ...counts.map(({extension, count}) => {
    const option = typeOption(extensionLabel(extension), !hiddenExtensions.has(extension), checked => {checked ? hiddenExtensions.delete(extension) : hiddenExtensions.add(extension);});
    option.box.dataset.extension = extension; option.label.append(el('span', 'type-count', count));
    return option.label;
  }));
  if (focused !== undefined) [...$('#type-filter-options').querySelectorAll('input')].find(box => box.dataset.extension === focused)?.focus();
}
function pageTitle(state) {return `${state.threadTitle || state.branch || 'Detached HEAD'} · ${state.tool?.title || 'Local'} review`;}
function moduleNode(file) {
  const module = moduleFor(file.path);
  if (!module) return null;
  const node = el('span', `module-tag module-color-${moduleColorMap.get(module.name) ?? 0}`, moduleLabel(module));
  node.title = `Module ${module.name}${module.target ? ` (${module.target} target)` : ''}${module.group ? ` · ${module.group}` : ''}`;
  return node;
}
function codeNode(tokens, text, language) {
  const code = el('code');
  if (language) code.dataset.language = language;
  if (!tokens) {code.textContent = text; return code;}
  code.append(...tokens.map(token => token.type ? el('span', 'tok-' + token.type, token.text) : document.createTextNode(token.text)));
  return code;
}
function updateReviewTime() {$('#review-time').textContent = 'Active review ' + formatReviewTime(state?.reviewTime?.totalMs || 0);}
function rankingLabel(files, ranking) {
  const ranked = files.filter(f => f.scorer === 'Jev').length;
  if (ranking?.status === 'running') return `Jev evaluating · ${ranked}/${files.length}`;
  const label = `Jev · ${ranked}/${files.length} scored`;
  if (ranking?.status !== 'done' || !ranking.fallbacks) return label;
  const reasons = Object.entries(ranking.reasons || {});
  const why = reasons.length === 1 ? reasons[0][0] : reasons.map(([reason, count]) => `${count} ${reason}`).join(', ');
  return `${label} · ${ranking.fallbacks} fallback` + (why ? `: ${why}` : '');
}
function updateChrome() {
  updateReviewTime();
  document.title = pageTitle(state);
  $('#brand-title').textContent = state.tool?.title || 'Local';
  configureModules(state.tool?.modules);
  moduleColorMap = moduleColors(state.files.map(file => moduleFor(file.path)?.name).filter(Boolean));
  $('#branch').textContent = `${state.branch || 'Detached HEAD'} → ${state.target}`;
  const current = state.iterations.find(i => i.id === reviewScope), lines = diffStats(state.files);
  const sourceLabel = {'branch-start': 'branch start', target: `latest local ${state.target}`, full: 'merge base'}[comparison];
  const scopeLabel = current ? `iteration ${current.number}` : reviewScope === 'thread' ? 'this thread' : `full review · ${sourceLabel}`;
  $('#revision').textContent = `${state.head.slice(0, 8)} · ${scopeLabel} · ${state.files.length} changed files · ${signed(lines.added)} ${signed(-lines.deleted)}${state.agent ? ` · ${agentName(state.agent)}` : ''}`;
  const selector = $('#iteration');
  const branchStart = el('option', '', 'Branch start'); branchStart.value = 'branch-start'; branchStart.disabled = !state.branchStart;
  branchStart.title = state.branchStart ? `Branch creation commit ${state.branchStart}` : 'The branch creation reflog entry is unavailable';
  const target = el('option', '', `Latest local ${state.target}`); target.value = 'target';
  const full = el('option', '', 'Full review'); full.value = 'full';
  const thread = el('option', '', 'This thread'); thread.value = 'thread'; thread.disabled = !state.threadScopeAvailable;
  selector.replaceChildren(full, thread, ...state.iterations.map(i => {const option = el('option', '', `Iteration ${i.number} · ${i.request}`); option.value = i.id; return option;}));
  selector.value = reviewScope;
  const compare = $('#comparison'), mergeBase = el('option', '', 'Merge base'); mergeBase.value = 'full';
  compare.replaceChildren(mergeBase, branchStart, target);
  compare.value = comparison;
  compare.disabled = reviewScope !== 'full';
  compare.title = compare.disabled ? 'Recorded interactions use their own before/after snapshots. Return to Full review to change the comparison source.' : 'Baseline for the full review';
  const context = $('#iteration-context');
  context.hidden = !current && !['thread', 'branch-start', 'target'].includes(iteration);
  context.replaceChildren();
  if (current) {const summary = el('p', 'muted', current.summary); summary.dataset.content = 'agent-iteration:summary'; context.append(el('strong', '', `Iteration ${current.number}`), el('p', '', current.request), summary);}
  if (iteration === 'thread') context.append(el('strong', '', 'This thread'), el('p', 'muted', 'Changes from recorded interactions in this chat. Imported changes remain visible in Full review. Approval covers the full branch diff against its merge base.'));
  if (iteration === 'branch-start') context.append(el('strong', '', 'Branch start'), el('p', 'muted', `Current contents compared with branch creation commit ${state.base.slice(0, 8)}. This baseline stays fixed after rebases. Approval covers the full branch diff against its merge base.`));
  if (iteration === 'target') context.append(el('strong', '', `Latest local ${state.target}`), el('p', 'muted', `Current contents compared directly with local ${state.target} at ${state.base.slice(0, 8)}. Refresh to pick up local target updates. Approval covers the full branch diff against its merge base.`));
  $('#progress').textContent = `${state.files.filter(viewed).length} / ${state.files.length} reviewed`;
  $('#snapshot-count').textContent = state.files.filter(isSnapshot).length;
  $('#asset-count').textContent = state.files.filter(isAsset).length;
  renderTypeFilter();
  $('#snapshot-appearance').hidden = tab !== 'snapshot';
  $('#demo-count').textContent = state.demos.items.length;
  $('[data-tab="demos"]').classList.toggle('attention', demoMissing(state.demos));
  $('#comment-count').textContent = visibleComments().filter(c => !c.resolved).length;
  $('#ranking').textContent = rankingLabel(state.files, state.ranking);
  $('#rank').disabled = !state.jevAvailable || state.ranking?.status === 'running';
  $('#rank').title = state.jevAvailable ? 'Evaluate uncached changes with Jev' : 'Set JEV_API_KEY in the review server environment to evaluate with Jev';
  const requested = state.mergeRequest && ['pending', 'working'].includes(state.mergeRequest.status);
  $('#approve').textContent = requested ? 'Merge requested' : state.merge?.keepCommits ? `Approve & merge · ${commitCount(state.merge.commits.length)}` : 'Approve & merge';
  $('#approve').disabled = Boolean(state.mergeBlocker);
  $('#approve').title = state.mergeBlocker || `Send the full branch approval to the conversation that wrote this change${state.merge?.keepCommits ? '; the branch lands as its own commits, not squashed' : ''}`;
  // Disabled buttons get no pointer events, so their title never shows; the reason stays visible beside the button.
  $('#approve-blocker').hidden = !state.mergeBlocker;
  $('#approve-blocker').textContent = $('#approve-blocker').title = state.mergeBlocker || '';
  renderMergeRequest();
  renderHandoff();
  renderDiscard();
  renderConversation();
  run(updateMergeProgress);
  $('#simulator').disabled = simulatorOpening || !state.simulator || state.job.status === 'running' || state.job.status === 'merged';
  $('#simulator').title = state.simulator ? `Open ${state.simulator.name}` : 'No dedicated simulator is assigned to this worktree';
  $('#dev-menu').disabled = devMenuTriggering || !state.simulator || state.job.status === 'running' || state.job.status === 'merged';
  $('#dev-menu').title = state.simulator ? `Open ${state.simulator.name} and send a shake to show its app's Dev Menu` : 'No dedicated simulator is assigned to this worktree';
  $('#run').hidden = !state.run;
  $('#run').disabled = !state.run?.available || state.job.status === 'running' || state.job.status === 'merged';
  $('#run').textContent = state.run?.last?.status === 'running' ? 'Running…' : 'Run…';
  $('#run').title = state.run?.available ? "Build and launch this worktree's app on a device or simulator" : 'The worktree for this review is gone or belongs to another branch';
  $('#refresh').disabled = state.job.status === 'running' || state.job.status === 'merged';
  const files = visibleFiles();
  const excluded = filesInTab().filter(hidden);
  $('#file-count').textContent = `${files.length} shown · ${excluded.length} filtered`;
  $('#files').replaceChildren(...files.map(file => {
    const node = button('', () => tab === 'summary' ? openInChanges(file.path) : selectFile(file.id), 'file-button' + (file.id === active ? ' active' : '') + (viewed(file) ? ' reviewed' : ''));
    const name = el('span', 'file-name');
    name.append(el('strong', '', file.path.split('/').pop()), el('small', '', file.path.split('/').slice(0, -1).join('/')));
    const module = moduleNode(file); if (module) name.append(module);
    node.append(el('span', 'file-status', viewed(file) ? '✓' : file.status), name, el('span', 'score' + (file.score >= 75 ? ' high' : ''), file.score));
    node.dataset.file = file.id;
    if (file.id === active) node.setAttribute('aria-current', 'true');
    node.title = `${file.path}\nImportance ${file.score}/100 · ${file.scorer}${file.priority ? ` · ${file.priority}` : ''}`;
    return node;
  }));
  reorderFeed(files);
  $('#filtered-summary').textContent = `Filtered out · ${excluded.length}`;
  $('#filtered-list').replaceChildren(...excluded.map(file => {
    const node = button('', async () => {$('#show-hidden').checked = true; $('#search').value = ''; $('#only-unviewed').checked = false; revealFile(file); active = file.id; await load();}, 'file-button');
    const name = el('span', 'file-name'); name.append(el('strong', '', file.path), el('small', '', filterReason(file))); node.append(name); return node;
  }));
  $('#filtered-files').hidden = !excluded.length;
  $('#mode').hidden = phoneWidth() || ['summary', 'snapshot', 'comments', 'stats', 'demos'].includes(tab);
  for (const card of document.querySelectorAll('.review-file')) {
    const file = state.files.find(f => f.id === card.dataset.file);
    if (file) card.querySelector('.viewed-check').checked = viewed(file);
    const metadata = card.querySelector('.metadata');
    if (metadata && file) metadata.replaceWith(metadataNode(file));
  }
  document.querySelectorAll('[data-tab]').forEach(node => node.classList.toggle('selected', node.dataset.tab === tab));
}
async function load(refresh = false) {
  const version = ++loadVersion; ++renderVersion;
  const nextState = await api(refresh ? 'refresh' : 'state', refresh ? {} : undefined);
  if (version !== loadVersion) return;
  state = nextState;
  $('#mode').value = phoneWidth() ? 'unified' : state.settings.diffMode;
  if (refresh) {fileLines.clear(); sources.clear();}
  if (refresh || !definitionsRequested) {definitionsRequested = true; run(loadDefinitions);}
  if (refresh) {notice(''); for (const promise of images.values()) promise.then(data => {for (const item of [data.old, data.new]) if (item?.url) URL.revokeObjectURL(item.url);}).catch(() => {}); images.clear();}
  updateChrome();
  if (state.job.status === 'running' || state.job.status === 'merged' || state.job.status === 'failed') {renderJob(); return;}
  if (tab === 'comments') {renderComments(); return;}
  if (tab === 'stats') {renderStats(); return;}
  if (tab === 'summary') {await renderSummary(version); return;}
  if (tab === 'demos') {renderDemos(); return;}
  feedObserver?.disconnect();
  if (!visibleFiles().some(f => f.id === active)) active = visibleFiles()[0]?.id;
  if (active) {renderFeed(); await selectFile(active);}
  else {
    let message = state.files.length ? 'No files match these filters. Enable “Show filtered files” to see all changes.' : 'No changes to review.';
    if (filtersTypes() && filesInTab().some(file => !typeShown(file))) message = 'No files match these file types. Turn a type back on in the File types menu.';
    else if (tab === 'all' && state.files.length && !filesInTab().length) message = 'No code changes. Snapshots and assets have their own tabs.';
    else if (tab === 'assets' && !filesInTab().length) message = 'No asset changes to review.';
    if (tab === 'snapshot') {
      message = state.files.some(isSnapshot) ? 'No snapshots match these filters.' : 'No snapshots to review.';
      if (!$('#show-hidden').checked && filesInTab().some(hidden)) message += ' Enable “Show filtered files” to include excluded snapshots.';
    }
    $('#content').replaceChildren(el('div', 'empty', message));
  }
  if (version === loadVersion) prefetchImages();
}
function phoneWidth() {return globalThis.matchMedia?.('(max-width: 700px)').matches ?? false;}

function renderMergeRequest() {
  const box = $('#merge-request-status'), request = state.mergeRequest;
  box.hidden = !request; box.replaceChildren();
  if (!request) return;
  box.append(el('strong', '', request.status === 'merged' ? 'Merged' : (request.status === 'working' || request.status === 'pending' && request.delivery === 'started') ? 'Agent is handling the merge' : request.status === 'blocked' ? 'Merge needs attention' : request.status === 'cancelled' ? 'Approval withdrawn' : 'Merge requested'));
  box.append(el('span', '', request.status === 'merged' ? `${request.branch} merged into ${request.target}${request.keepCommits && request.mergedCommits ? ` as ${commitCount(request.mergedCommits.length)}` : ''}. Follow the result in the agent conversation.` : request.keepCommits ? `Lands as separate commits, not squashed. ${request.summary}` : request.summary));
  if (request.status === 'blocked') box.append(restartButton(request));
  if (!watchedMerge && ['pending', 'blocked'].includes(request.status)) {
    if (request.threadId && (!request.agent || request.agent.provider === 'codex')) {const link = el('a', '', 'Open agent chat'); link.href = 'codex://threads/' + encodeURIComponent(request.threadId); box.append(link);}
    box.append(button('Copy request', async () => {await navigator.clipboard.writeText(request.prompt); notice('Copied request. Paste it in the agent chat.');}));
    if (request.withdrawable) box.append(withdrawButton(request));
    const details = el('details'), prompt = el('textarea'); prompt.readOnly = true; prompt.value = request.prompt; prompt.rows = 4; prompt.setAttribute('aria-label', 'Request for agent'); details.append(el('summary', '', 'Request for agent'), prompt); box.append(details);
  } else if (!watchedMerge && request.status === 'working' && request.withdrawable) box.append(withdrawButton(request));
}
function restartButton(request) {return button('Restart merge', async () => {await api('queue/restart', {id: request.id}); state = await api('state'); updateChrome(); notice('Merge restarted. The request goes to the original agent conversation again when its queue turn begins.');});}
function withdrawButton(request) {return button('Withdraw approval', async () => {state = await api('merge/cancel', {id: request.id}); updateChrome();});}
function renderConversation() {
  const link = $('#conversation'), conversation = state.conversation, name = agentName({provider: conversation?.provider});
  link.hidden = !conversation;
  if (!conversation) return;
  link.textContent = `Open in ${name}`;
  link.title = `Open the ${name} conversation that wrote this change${state.threadTitle ? `: ${state.threadTitle}` : ''}`;
  if (conversation.url) {link.href = conversation.url; link.onclick = null; link.removeAttribute('aria-disabled'); return;}
  link.removeAttribute('href'); link.setAttribute('role', 'button'); link.tabIndex = 0;
  link.toggleAttribute('aria-disabled', !conversation.available);
  if (!conversation.available) link.title = 'The worktree that holds this conversation is gone';
  link.onclick = event => {event.preventDefault(); if (!conversation.available) return; run(async () => {const result = await api('conversation', {}); notice(`Opened the conversation in ${result.destination}.`);});};
  link.onkeydown = event => {if (event.key === 'Enter' || event.key === ' ') link.onclick(event);};
}
function agentName(agent, fallback = 'Codex') {return {claude: 'Claude', codex: 'Codex', antigravity: 'Antigravity'}[agent?.provider] || fallback;}
function queuesMessages(agent) {return ['codex', 'antigravity'].includes(agent?.provider);}
function renderHandoff() {
  const handoff = state.handoff, last = handoff?.last, send = $('#send-review'), box = $('#review-handoff-status');
  send.hidden = !handoff;
  send.disabled = !handoff || Boolean(handoff.blocker) || Boolean(watchedMerge);
  send.textContent = last?.status === 'running' ? (queuesMessages(last.agent) ? 'Sending…' : 'Agent working…') : `Send to agent${handoff?.unsent ? ` · ${handoff.unsent}` : ''}`;
  send.title = handoff?.blocker || `Send ${handoff?.unsent || 'no'} new unresolved comment${handoff?.unsent === 1 ? '' : 's'} to the ${agentName(state.agent)} conversation that wrote this change`;
  let dismissed = null;
  try {dismissed = sessionStorage.getItem('review-handoff-dismissed');} catch {}
  box.hidden = !last || dismissed === last.id;
  box.replaceChildren();
  if (box.hidden) return;
  const name = agentName(last.agent), count = `${last.comments.length} comment${last.comments.length === 1 ? '' : 's'}`;
  if (last.kind === 'discard') {
    box.append(el('strong', '', last.status === 'running' ? (queuesMessages(last.agent) ? `Sending the discard request to ${name}` : `${name} is discarding this branch`) : last.status === 'delivered' ? `Discard request sent to ${name}` : last.status === 'finished' ? `${name} answered your discard request` : 'Discard request not delivered'));
    box.append(el('span', '', last.status === 'running' ? `Asking the conversation that wrote this change to remove its worktree, branch ${last.branch} and the resources created for it. Follow its reply there.` : last.summary));
    if (last.status !== 'running') box.append(button('Dismiss', () => {try {sessionStorage.setItem('review-handoff-dismissed', last.id);} catch {} renderHandoff();}));
    return;
  }
  box.append(el('strong', '', last.status === 'running' ? (queuesMessages(last.agent) ? `Sending review to ${name}` : `${name} is working on your review`) : last.status === 'delivered' ? `Review sent to ${name}` : last.status === 'finished' ? `${name} finished your review` : 'Review not delivered'));
  box.append(el('span', '', last.status === 'running' ? `Sending ${count}${last.note ? ' and a note' : ''} to the conversation that wrote this change. Follow its reply there, then refresh to review the changes.` : last.summary));
  if (last.status !== 'running') {
    if (['delivered', 'finished'].includes(last.status)) box.append(button('Refresh', () => load(true)));
    box.append(button('Dismiss', () => {try {sessionStorage.setItem('review-handoff-dismissed', last.id);} catch {} renderHandoff();}));
  }
}
function renderDiscard() {
  const discard = $('#discard');
  discard.hidden = !state.handoff;
  discard.disabled = !state.handoff || Boolean(state.discardBlocker) || Boolean(watchedMerge);
  discard.title = state.discardBlocker || `Ask the ${agentName(state.agent)} conversation that wrote this change to drop the branch and remove its worktree and resources`;
}
async function updateMergeProgress() {
  const request = state.mergeRequest, panel = $('#merge-progress');
  panel.hidden = !request || request.deliveryMode === 'conversation';
  if (!request || request.deliveryMode === 'conversation') {mergeLogId = null; mergeLogRunning = false; return;}
  if (mergeLogLoading) return;
  mergeLogLoading = true;
  try {
    const progress = await api('merge-progress');
    if (state.mergeRequest?.id !== progress.id) return;
    const output = $('#merge-log');
    const follow = mergeLogId !== progress.id || output.scrollHeight - output.clientHeight - output.scrollTop < 32;
    const scroll = output.scrollTop;
    if (follow || !progress.truncated) output.textContent = progress.log || 'Waiting for agent output…';
    output.scrollTop = follow ? output.scrollHeight : scroll;
    mergeLogId = progress.id; mergeLogRunning = progress.running;
    $('#merge-log-note').textContent = progress.running ? '· live' : '· saved';
    if (progress.truncated) $('#merge-log-note').textContent += ' · latest 64 KiB shown; download for full output';
    const link = $('#merge-worker-chat');
    link.hidden = !progress.workerThreadId;
    if (progress.workerThreadId) link.href = 'codex://threads/' + encodeURIComponent(progress.workerThreadId);
    const claude = progress.provider === 'claude' && progress.workerSessionId;
    $('#merge-claude-chat').hidden = !claude;
    $('#merge-claude-chat').disabled = progress.running || claudeConversationOpening;
    $('#merge-claude-chat').title = progress.running ? 'Follow live output here; open the conversation after the merge finishes' : 'Open the saved conversation in Claude Desktop or Terminal';
    $('#merge-claude-resume').hidden = !claude;
    $('#merge-claude-resume').disabled = progress.running;
    $('#merge-claude-resume').dataset.command = progress.resumeCommand || '';
    $('#merge-claude-resume').title = $('#merge-claude-chat').title;
  } finally {mergeLogLoading = false;}
}
$('#merge-log').onscroll = () => {const output = $('#merge-log'); if (output.scrollHeight - output.clientHeight - output.scrollTop < 32) run(updateMergeProgress);};
$('#merge-claude-chat').onclick = () => run(async () => {
  claudeConversationOpening = true; $('#merge-claude-chat').disabled = true;
  try {const result = await api('merge-conversation', {}); notice(`Opened the merge conversation in ${result.destination}.`);}
  finally {claudeConversationOpening = false; await updateMergeProgress();}
});
$('#merge-claude-resume').onclick = () => run(async () => {
  await navigator.clipboard.writeText($('#merge-claude-resume').dataset.command);
  notice('Copied the command to resume the saved merge conversation.');
});
$('#merge-log-download').onclick = () => run(async () => {
  const requestId = state.mergeRequest.id;
  const response = await fetch('/api/' + scopedPath('merge-log'), {headers: {'X-Review-Token': token || ''}});
  if (!response.ok) throw new Error('Agent log is not available yet');
  const url = URL.createObjectURL(await response.blob()), link = el('a');
  link.href = url; link.download = `merge-${requestId}.log`; link.click();
  URL.revokeObjectURL(url);
});
function metadataNode(file) {
  const metadata = el('div', 'metadata');
  metadata.append(el('span', 'score' + (file.score >= 75 ? ' high' : ''), `${file.score} importance`), el('span', '', file.scorer + (file.scorer === 'Fallback' ? ' · not evaluated' : '')));
  if (file.priority) metadata.append(el('span', '', `${file.priority} · prioritized`));
  if (!file.binary) metadata.append(el('span', 'added', `+${file.added}`), el('span', 'removed', `−${file.deleted}`));
  if (file.signals) metadata.append(el('span', '', `Business ${file.signals.business} · Performance ${file.signals.performance} · UI ${file.signals.ui}`));
  if (file.submoduleDirty) metadata.append(el('span', '', 'Submodule has uncommitted changes; commit inside it before merging.'));
  return metadata;
}
function reorderFeed(files) {
  const cards = [...document.querySelectorAll('.review-file')];
  if (cards.length !== files.length || !cards.length || !cards.some((card, index) => card.dataset.file !== files[index].id)) return;
  const ordered = files.map(file => cards.find(card => card.dataset.file === file.id));
  if (ordered.some(card => !card)) return;
  const main = $('#content'), selected = cards.find(card => card.dataset.file === active);
  const top = selected?.getBoundingClientRect().top;
  main.append(...ordered);
  if (selected) main.scrollTop += selected.getBoundingClientRect().top - top;
}
function updateSelection(id) {
  active = id;
  for (const node of document.querySelectorAll('#files .file-button')) {
    const selected = node.dataset.file === id;
    node.classList.toggle('active', selected);
    if (selected) node.setAttribute('aria-current', 'true'); else node.removeAttribute('aria-current');
  }
}
function syncSelection() {
  if (['summary', 'comments', 'stats', 'demos'].includes(tab)) return;
  const cards = [...document.querySelectorAll('.review-file')];
  const top = $('#content').getBoundingClientRect().top + 64;
  const main = $('#content'), atEnd = main.scrollHeight - main.scrollTop - main.clientHeight < 2;
  const card = atEnd ? cards.at(-1) : cards.find(card => card.getBoundingClientRect().bottom > top);
  if (card && card.dataset.file !== active) {
    updateSelection(card.dataset.file);
    $('#files .active')?.scrollIntoView({block: 'nearest'});
  }
}
for (const event of ['wheel', 'touchstart', 'pointerdown']) $('#content').addEventListener(event, () => {scrollTarget = null;});
$('#content').addEventListener('scroll', () => {
  if (!scrollFrame) scrollFrame = requestAnimationFrame(() => {scrollFrame = null; syncSelection();});
});
function renderFeed() {
  feedObserver?.disconnect(); ++renderVersion; lineSelection = null;
  const version = renderVersion, main = $('#content');
  main.replaceChildren();
  feedObserver = new IntersectionObserver(entries => {
    for (const entry of entries) {
      const body = entry.target, card = body.closest('.review-file');
      if (entry.isIntersecting && !body.mounted) {
        const mount = body.mounted = {};
        body.replaceChildren(el('p', 'muted', 'Loading comparison…'));
        run(() => renderFile(state.files.find(f => f.id === card.dataset.file), body, () => version === renderVersion && body.isConnected && body.mounted === mount));
      } else if (!entry.isIntersecting && body.mounted) {
        // Keep scroll positions stable while releasing offscreen images and diff nodes.
        body.style.height = `${body.getBoundingClientRect().height}px`;
        body.mounted = null; body.ready = false; body.replaceChildren(el('p', 'muted', 'Comparison loads as you scroll.'));
      }
    }
  }, {root: main, rootMargin: '700px 0px'});
  for (const file of visibleFiles()) {
    const card = el('section', 'review-file'); card.dataset.file = file.id; card.dataset.path = file.path;
    const header = el('div', 'file-header'), title = el('div');
    title.append(el('h1', '', file.path.split('/').pop()), el('p', '', file.path));
    const module = moduleNode(file); if (module) title.append(module);
    const actions = el('div', 'file-actions');
    actions.append(button('Comment', () => openComment(file, 'file', 0)));
    if (!file.binary && !file.limited && isMarkdown(file.path)) actions.append(button('Preview Markdown', () => openMarkdown(file)));
    const label = el('label'), check = el('input', 'viewed-check'); check.type = 'checkbox'; check.checked = viewed(file);
    check.onchange = () => run(async () => {
      if (check.checked) {await markAndNext(file.id); return;}
      state = await api('viewed', {file: file.id, fingerprint: file.fingerprint, viewed: false}); updateChrome(); if ($('#only-unviewed').checked) await load();
    });
    label.append(check, document.createTextNode('Viewed')); actions.append(label); header.append(title, actions);
    const body = el('div', 'file-body'); body.style.height = file.image ? '500px' : '300px';
    body.append(el('p', 'muted', 'Comparison loads as you scroll.'));
    card.append(header, body); main.append(card); feedObserver.observe(body);
  }
}
async function selectFile(id) {
  lineSelection = null; scrollTarget = id; updateSelection(id);
  const card = [...document.querySelectorAll('.review-file')].find(card => card.dataset.file === id);
  card?.scrollIntoView({block: 'start'});
  if (card?.querySelector('.file-body').ready) scrollTarget = null;
}
function expansionKey(file) {return `${iteration || 'full'}:${file.id}:${file.fingerprint}`;}
function linesFor(file) {
  const key = expansionKey(file);
  if (!fileLines.has(key)) fileLines.set(key, api('file-lines?id=' + file.id).catch(error => {fileLines.delete(key); throw error;}));
  return fileLines.get(key);
}
let markdownLines;
function updateMarkdown() {
  const side = $('#markdown-side').value;
  $('#markdown-body').innerHTML = renderMarkdown(markdownLines[side].join('\n')) || '<p class="muted">Empty file.</p>';
}
async function openMarkdown(file) {
  const scope = iteration, lines = await linesFor(file);
  if (scope !== iteration) return;
  markdownLines = lines;
  $('#markdown-name').textContent = file.path;
  $('#markdown-side').value = file.status === 'D' ? 'old' : 'new';
  updateMarkdown();
  $('#markdown-dialog').showModal();
  $('#markdown-dialog').scrollTop = 0;
}
$('#markdown-side').onchange = updateMarkdown;
async function expandContext(file, main, gap, direction) {
  const key = expansionKey(file), map = new Map(expansions.get(key) || []);
  if (gap) map.set(gap.key, expandGap(map.get(gap.key), gap, direction));
  // Keep the next change in place when lines are revealed above it.
  const anchorLine = gap && direction === 'after' ? gap.newStart + gap.length : null;
  const anchor = anchorLine && main.querySelector(`.diff-row[data-new="${anchorLine}"]`), top = anchor?.getBoundingClientRect().top;
  expansions.set(key, map);
  await main.rerender();
  const moved = anchorLine && main.querySelector(`.diff-row[data-new="${anchorLine}"]`);
  if (moved && top !== undefined) $('#content').scrollTop += moved.getBoundingClientRect().top - top;
}
async function toggleFullFile(file, main, gaps, full) {
  if (full) expansions.delete(expansionKey(file)); else {await linesFor(file); expansions.set(expansionKey(file), expandAll(gaps));}
  await main.rerender();
}
function gapNode(file, main, part, gap) {
  const row = el('div', 'diff-row gap-row'), cell = el('div', 'code-cell hunk');
  if (gap) {
    const controls = el('span', 'gap-controls'), step = Math.min(CONTEXT_STEP, part.hidden), plural = n => `${n} line${n === 1 ? '' : 's'}`;
    const expand = (label, direction, title) => {const node = button(label, () => expandContext(file, main, gap, direction), 'gap-button'); node.title = title; return node;};
    if (part.hidden > CONTEXT_STEP && !part.first) controls.append(expand(`↓ ${step}`, 'before', `Show ${plural(step)} below the previous change`));
    if (part.hidden > CONTEXT_STEP && !part.last) controls.append(expand(`↑ ${step}`, 'after', `Show ${plural(step)} above the next change`));
    controls.append(expand(`Show ${plural(part.hidden)}`, 'all', 'Show every hidden line in this gap'));
    cell.append(controls, el('span', 'gap-text', part.text));
  } else cell.textContent = part.text;
  row.append(cell);
  return row;
}
async function renderFile(file, main, current) {
  const id = file.id;
  main.rerender = () => renderFile(file, main, current);
  // Text files fetch before clearing so re-rendering after an expansion does not collapse the card.
  const data = file.image ? null : await api('file?id=' + id);
  const lines = data && expansions.has(expansionKey(file)) ? await linesFor(file) : null;
  if (!current()) return;
  main.replaceChildren();
  main.append(metadataNode(file));
  const fileComments = visibleComments().filter(comment => comment.file === id);
  const inline = fileComments.filter(comment => comment.side !== 'file' && !comment.sourceCommit && comment.fingerprint === file.fingerprint);
  const shown = {old: new Set(), new: new Set()};
  if (file.image) {
    const tools = el('div', 'snapshot-tools');
    tools.append(el('span', '', `Old / new / pixel diff · ${state.settings.imageScale}% · click an image to inspect full size`), button('Viewed → next', () => markAndNext(file.id))); main.append(tools);
    const grid = el('div', 'image-grid');
    const panels = ['Old', 'New', 'Diff'].map(name => {const panel = el('section', 'image-panel'), stage = el('div', 'image-stage', 'Loading…'), info = el('div', 'image-info', ''); panel.append(el('h3', '', name.toUpperCase()), stage, info); grid.append(panel); return {stage, info};});
    main.append(grid);
    const snapshot = await imageData(file);
    if (!current()) return;
    const items = [snapshot.old, snapshot.new, snapshot.diff];
    // One factor for all panes, limited by the largest image, so identical pixels draw the same size on both sides.
    const factor = Math.min(...items.filter(item => item && !item.error).map(item => Math.min(state.settings.imageScale / 100 / (window.devicePixelRatio || 1), (panels[0].stage.clientWidth - 16) / item.width, window.innerHeight * 0.65 / item.height)));
    items.forEach((item, index) => {
      const {stage, info} = panels[index]; stage.replaceChildren();
      if (!item || item.error) {stage.textContent = item?.error || (index === 0 ? 'Added image' : index === 1 ? 'Deleted image' : 'No comparison'); return;}
      const node = index === 2 ? item.canvas.cloneNode() : item.image;
      if (index === 2) node.getContext('2d').drawImage(item.canvas, 0, 0); else {node.alt = `${index === 0 ? 'Old' : 'New'} image of ${file.path}`;}
      node.style.width = `${item.width * factor}px`;
      node.onclick = () => {const dialog = el('dialog'); const copy = el('canvas'); copy.width = item.width; copy.height = item.height; copy.getContext('2d').drawImage(index === 2 ? item.canvas : item.image, 0, 0); copy.style.cssText = 'max-width:100%;height:auto'; dialog.style.width = '95vw'; dialog.append(button('Close', () => dialog.close()), copy); document.body.append(dialog); dialog.addEventListener('close', () => dialog.remove()); dialog.showModal();};
      stage.append(node); info.textContent = `${item.width} × ${item.height}` + (index === 2 ? ` · ${snapshot.changed.toLocaleString()} changed pixels (${(100 * snapshot.changed / (item.width * item.height)).toFixed(2)}%)` : '');
    });
  } else {
    if (data.binary || data.limited || !data.rows.length) main.append(el('div', 'empty', data.limited ? 'Large file: text diff omitted. Inspect it in your editor.' : data.binary ? 'Binary change. Inspect the file in your editor.' : 'File metadata or mode change; no text differences.'));
    else {
      const gaps = contextGaps(data.rows, data.oldCount, data.newCount), gapsByKey = new Map(gaps.map(gap => [gap.key, gap]));
      const full = gaps.length > 0 && Boolean(lines) && fullyExpanded(gaps, expansions.get(expansionKey(file)));
      const tools = el('div', 'diff-tools');
      tools.append(el('span', 'muted', 'Drag across line numbers to comment on a range, or click a line and edit the range in the dialog.'));
      if (gaps.length) tools.append(button(full ? 'Collapse context' : 'Show full file', () => toggleFullFile(file, main, gaps, full)));
      main.append(tools);
      const box = el('div', 'diff-box'), displayRows = withContext(data.rows, gaps, lines, expansions.get(expansionKey(file)));
      const firstLine = lines ? (lines.new[0] ?? lines.old[0]) : data.rows.find(row => row.old === 1 || row.new === 1)?.text;
      const language = languageFor(file.path, firstLine);
      const highlighted = highlightRows(displayRows, language), tokens = new Map(displayRows.map((row, index) => [row, highlighted[index]]));
      for (const row of displayRows) {if (row.old != null) shown.old.add(row.old); if (row.new != null) shown.new.add(row.new);}
      const rows = $('#mode').value === 'split' ? splitRows(displayRows) : displayRows.map(row => ({left: row, right: null}));
      rows.forEach(pair => {
        if (pair.left?.type === 'hunk') {box.append(gapNode(file, main, pair.left, gapsByKey.get(pair.left.gap))); return;}
        const unified = $('#mode').value === 'unified', row = el('div', 'diff-row' + (unified ? ' unified' : ''));
        if (pair.left?.old != null) row.dataset.old = pair.left.old;
        const newLine = (pair.right || pair.left)?.new; if (newLine != null && (!unified || pair.left.type !== 'delete')) row.dataset.new = newLine;
        const sides = unified ? [[pair.left, pair.left?.type === 'delete' ? 'old' : 'new']] : [[pair.left, 'old'], [pair.right, 'new']];
        sides.forEach(([part, side]) => {
          const cell = el('div', 'code-cell ' + (part?.type || 'empty-cell') + (part?.expanded ? ' expanded' : ''));
          if (part) {
            const number = part[side], line = button(number ?? '', () => {}, 'line-number');
            line.disabled = !number; line.title = `Comment on ${side} line ${number}; drag to select a range`;
            line.dataset.side = side; line.dataset.line = number ?? '';
            line.onclick = event => {if (event.detail === 0 && number) openComment(file, side, number);};
            line.onpointerdown = event => {if (event.button !== 0 || !number) return; event.preventDefault(); line.focus(); lineSelection = {file, side, start: number, end: number}; highlightCommentRange();};
            line.onpointerenter = event => {if (!lineSelection || lineSelection.file.id !== file.id || !(event.buttons & 1) || lineSelection.side !== side || !number) return; lineSelection.end = number; highlightCommentRange();};
            cell.append(line, codeNode(tokens.get(part)?.[side], part.text, language));
          }
          row.append(cell);
        });
        box.append(row);
        for (const comment of inline) {
          if (Number(row.dataset[comment.side]) === commentAnchor(comment)) box.append(commentNode(comment));
        }
      }); main.append(box);
      markNavigationLinks(box);
    }
  }
  // Comments on collapsed context lines stay visible below the diff until their lines are expanded.
  const comments = fileComments.filter(c => !inline.includes(c) || !shown[c.side]?.has(commentAnchor(c)));
  if (comments.length) {main.append(el('h2', 'comments-title', 'File comments')); comments.forEach(c => main.append(commentNode(c)));}
  main.style.height = ''; main.ready = true;
  if (scrollTarget) {
    const card = [...document.querySelectorAll('.review-file')].find(card => card.dataset.file === scrollTarget);
    card?.scrollIntoView({block: 'start'});
    if (scrollTarget === file.id) scrollTarget = null;
  }
  if (pendingLine?.file === file.id) {
    const row = main.querySelector(`.diff-row[data-${pendingLine.side}="${pendingLine.line}"]`);
    pendingLine = null;
    if (row) {row.scrollIntoView({block: 'center'}); flash(row);}
  }
  requestAnimationFrame(syncSelection);
}
async function fetchImage(id, side, scope) {
  const response = await fetch('/api/' + scopedPath(`image?id=${id}&side=${side}`, scope), {headers: {'X-Review-Token': token}});
  if (response.status === 404) return null;
  if (!response.ok) return {error: (await response.json()).error};
  const url = URL.createObjectURL(await response.blob()), image = new Image(); image.src = url;
  try {await image.decode(); return {image, url, width: image.naturalWidth, height: image.naturalHeight};} catch {URL.revokeObjectURL(url); return {error: 'Image could not be decoded'};}
}
function imageData(file, scope = iteration) {
  const key = (scope || 'full') + ':' + file.id + file.fingerprint;
  if (!images.has(key)) images.set(key, (async () => {
    const [old, next] = await Promise.all([fetchImage(file.id, 'old', scope), fetchImage(file.id, 'new', scope)]);
    let diff = null, changed = 0;
    if (old && next && !old.error && !next.error) {
      const width = Math.max(old.width, next.width), height = Math.max(old.height, next.height);
      const pixels = item => {const c = document.createElement('canvas'); c.width = width; c.height = height; const ctx = c.getContext('2d', {willReadFrequently: true}); ctx.drawImage(item.image, 0, 0); return ctx.getImageData(0, 0, width, height).data;};
      const result = pixelDiff(pixels(old), pixels(next)); changed = result.changed;
      const canvas = document.createElement('canvas'); canvas.width = width; canvas.height = height; canvas.getContext('2d').putImageData(new ImageData(result.pixels, width, height), 0, 0); diff = {canvas, width, height};
    }
    return {old, new: next, diff, changed};
  })());
  while (images.size > 5) {
    const discard = [...images.keys()].find(k => k !== key && !k.startsWith((iteration || 'full') + ':' + (active || '')));
    if (!discard) break;
    images.get(discard).then(data => {for (const item of [data.old, data.new]) if (item?.url) URL.revokeObjectURL(item.url);}).catch(() => {});
    images.delete(discard);
  }
  return images.get(key);
}
async function prefetchImages() {
  const imagesInView = visibleFiles().filter(f => f.image), position = Math.max(0, imagesInView.findIndex(f => f.id === active));
  const files = imagesInView.slice(position, position + 3), scope = iteration; let next = 0;
  await Promise.all(Array.from({length: 3}, async () => {while (next < files.length) {const file = files[next++]; try {await imageData(file, scope);} catch {images.delete((scope || 'full') + ':' + file.id + file.fingerprint);}}}));
}
function highlightCommentRange() {
  const low = Math.min(lineSelection.start, lineSelection.end), high = Math.max(lineSelection.start, lineSelection.end);
  document.querySelectorAll('#content .line-number').forEach(line => line.closest('.code-cell').classList.toggle('selected-lines', line.closest('.review-file').dataset.file === lineSelection.file.id && line.dataset.side === lineSelection.side && Number(line.dataset.line) >= low && Number(line.dataset.line) <= high));
}
function openComment(file, side, line, endLine = line) {
  commentTarget = {file: file.id, fingerprint: file.fingerprint, side, line: Math.min(line, endLine), endLine: Math.max(line, endLine)};
  $('#comment-location').textContent = `${file.path}${side !== 'file' ? ` · ${side} lines` : ''}`;
  const form = $('#comment-form'); form.reset(); form.dataset.mode = 'comment';
  form.elements.text.placeholder = form.elements.text.dataset.commentPlaceholder;
  $('#comment-range').hidden = side === 'file';
  for (const key of ['startLine', 'endLine']) form.elements[key].disabled = side === 'file';
  form.elements.startLine.value = commentTarget.line; form.elements.endLine.value = commentTarget.endLine;
  $('#comment-dialog').showModal(); form.elements.text.focus();
}
function openReply(comment) {
  commentTarget = {reply: comment.id, file: comment.file};
  $('#comment-location').textContent = `${comment.path}${comment.line ? `:${comment.line}` : ''}`;
  const form = $('#comment-form'); form.reset(); form.dataset.mode = 'reply';
  form.elements.text.placeholder = form.elements.text.dataset.replyPlaceholder;
  $('#comment-range').hidden = true;
  for (const key of ['startLine', 'endLine']) form.elements[key].disabled = true;
  $('#comment-dialog').showModal(); form.elements.text.focus();
}
document.addEventListener('pointerup', event => {if (event.button !== 0 || !lineSelection) return; const {file, side, start, end} = lineSelection; lineSelection = null; openComment(file, side, start, end);});
document.addEventListener('pointercancel', () => {lineSelection = null;});
$('#comment-dialog').addEventListener('close', () => {lineSelection = null; document.querySelectorAll('#content .selected-lines').forEach(cell => cell.classList.remove('selected-lines'));});
async function updateFileComments(fileId) {
  updateChrome();
  if (tab === 'comments') {renderComments(); return;}
  if (tab === 'summary') {await renderSummary(loadVersion); return;}
  const card = [...document.querySelectorAll('.review-file')].find(card => card.dataset.file === fileId);
  const body = card?.querySelector('.file-body');
  if (!body?.ready) return;
  const content = $('#content'), top = content.getBoundingClientRect().top + 64;
  const line = [...body.querySelectorAll('.line-number:not(:disabled)')].find(node => node.getBoundingClientRect().bottom > top);
  const selector = line && `.line-number[data-side="${line.dataset.side}"][data-line="${line.dataset.line}"]`;
  const anchor = line || body, before = anchor.getBoundingClientRect().top;
  // Keep the feed and other comparisons mounted, anchoring the line the reviewer is reading.
  scrollTarget = null;
  await body.rerender();
  if (!body.isConnected || !body.ready) return;
  const moved = selector ? body.querySelector(selector) : body;
  if (moved) content.scrollTop += moved.getBoundingClientRect().top - before;
}
function commentNode(comment) {
  const file = state.files.find(f => f.id === comment.file), stale = !file || file.fingerprint !== comment.fingerprint;
  const finding = comment.author?.kind === 'agent-review', speaker = provider => agentName({provider}, 'Agent');
  const node = el('div', 'comment' + (comment.resolved ? ' resolved' : '') + (stale ? ' stale' : '') + (finding ? ` agent-finding ${comment.severity}` : ''));
  if (finding) {
    node.dataset.content = `agent-review:${comment.id}`;
    node.append(el('span', 'agent-review-badge', 'Agent review'));
  }
  node.append(button(comment.resolved ? 'Reopen' : 'Resolve', async () => {state = await api('resolve', {id: comment.id, resolved: !comment.resolved}); await updateFileComments(comment.file);}));
  const location = button(`${comment.path}${comment.line ? `:${comment.line}${comment.endLine && comment.endLine !== comment.line ? `–${comment.endLine}` : ''}` : ''}`, async () => {
    if (comment.sourceCommit) {
      const source = await api('comment-source?id=' + encodeURIComponent(comment.id));
      await openSource(comment.path, comment.line, true, source);
      return;
    }
    await showInDiff(file, stale || comment.side === 'file' ? 0 : comment.line, comment.side);
    if (stale) notice('This comment is outdated; opened the current file. Its original line may have moved.');
  }, 'comment-location');
  location.disabled = !file && !comment.sourceCommit;
  location.title = comment.sourceCommit ? 'Open this line at the reviewed submodule commit' : !file ? 'This file is no longer in the selected review scope' : stale ? 'Open the current file; the comment refers to an outdated revision' : 'Show this comment’s location in the diff';
  node.append(location);
  node.append(el('small', '', `${finding ? `${speaker(comment.author.provider)} · ${comment.severity} · ${comment.category} · ` : ''}${comment.side}${comment.line ? ` line${(comment.endLine ?? comment.line) !== comment.line ? 's' : ''} ${comment.line}${(comment.endLine ?? comment.line) !== comment.line ? `–${comment.endLine}` : ''}` : ''}${!file ? ' · not in this diff' : stale ? ' · outdated revision' : ''}${comment.sentAt ? ' · sent to agent' : ''}`), el('p', '', comment.text));
  for (const reply of comment.replies || []) {const answer = el('div', 'comment-reply' + (reply.author === 'person' ? ' person' : '')); answer.append(el('small', '', reply.author === 'person' ? 'You replied' : `${speaker(reply.provider)} replied`), el('p', '', reply.text)); node.append(answer);}
  if (finding || comment.replies?.length) {
    const reply = button('Reply', () => openReply(comment), 'comment-reply-button');
    reply.title = 'Answer in this thread. Send the review to deliver your reply to the agent.';
    node.append(reply);
  }
  return node;
}
function renderComments() {
  feedObserver?.disconnect(); ++renderVersion;
  const main = $('#content'), comments = visibleComments();
  main.replaceChildren(el('h1', '', 'Review comments'), button('Export comments', async () => {
    const data = await api('export'), url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type: 'application/json'}));
    const link = el('a'); link.href = url; link.download = 'review-comments.json'; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  }));
  if (!comments.length) main.append(el('div', 'empty', state.session.comments.length ? 'Agent review comments are hidden.' : 'Click a line number or drag across line numbers to leave an inline comment.'));
  comments.forEach(comment => main.append(commentNode(comment)));
}
function statsTable(heading, rows, max) {
  const table = el('table', 'stats-table'), head = el('tr');
  head.append(...[heading, 'Files', 'Added', 'Removed', 'Net', ''].map(text => el('th', '', text)));
  table.append(el('thead'), el('tbody')); table.tHead.append(head);
  table.tBodies[0].append(...rows.map(row => {
    const line = el('tr'), bar = el('span', 'stats-bar');
    bar.style.width = `${max ? 100 * (row.added + row.deleted) / max : 0}%`;
    bar.style.setProperty('--added', `${row.added + row.deleted ? 100 * row.added / (row.added + row.deleted) : 0}%`);
    const share = el('td', 'stats-share'); share.append(bar);
    line.append(el('th', '', row.label), el('td', '', row.files.toLocaleString()), el('td', row.added ? 'added' : '', signed(row.added)), el('td', row.deleted ? 'removed' : '', signed(-row.deleted)), el('td', '', signed(row.added - row.deleted)), share);
    return line;
  }));
  return table;
}
function renderStats() {
  feedObserver?.disconnect(); ++renderVersion;
  // Filtered files count only while “Show filtered files” is on, matching the Changes feed.
  const filtered = state.files.filter(hidden).length, included = $('#show-hidden').checked ? state.files : state.files.filter(file => !hidden(file));
  const stats = diffStats(included), main = $('#content'), summary = el('div', 'stats-summary');
  const tile = (label, value, className = '') => {const node = el('div', 'stats-tile'); node.append(el('strong', className, value), el('span', '', label)); return node;};
  summary.append(tile('changed files', stats.files.toLocaleString()), tile('lines added', signed(stats.added), 'added'), tile('lines removed', signed(-stats.deleted), 'removed'), tile('net lines', signed(stats.added - stats.deleted)));
  const notes = [`${stats.created} added · ${stats.modified} modified · ${stats.removed} deleted`];
  if (stats.uncounted) notes.push(`${stats.uncounted} binary or oversized file${stats.uncounted === 1 ? ' has' : 's have'} no line counts`);
  if (filtered) notes.push($('#show-hidden').checked ? `includes ${filtered} filtered file${filtered === 1 ? '' : 's'}` : `${filtered} filtered file${filtered === 1 ? '' : 's'} excluded; turn on Show filtered files to count ${filtered === 1 ? 'it' : 'them'}`);
  const max = Math.max(0, ...stats.byKind.map(row => row.added + row.deleted)), maxType = Math.max(0, ...stats.byType.map(row => row.added + row.deleted));
  main.replaceChildren(el('h1', '', 'Diff stats'), summary, el('p', 'muted', notes.join(' · ')));
  if (!stats.files) {main.append(el('div', 'empty', state.files.length ? 'Every change is filtered out. Turn on Show filtered files to count them.' : 'No changes to review.')); return;}
  main.append(el('h2', 'comments-title', 'By kind'), statsTable('Kind', stats.byKind, max), el('h2', 'comments-title', 'By file type'), statsTable('Type', stats.byType, maxType));
}
function codeText(className, text) {
  const node = el('span', className);
  for (const part of codeSpans(text)) node.append(part.code ? el('code', '', part.text) : document.createTextNode(part.text));
  return node;
}
async function openInChanges(path) {
  const file = state.files.find(f => f.path === path);
  if (!file) {notice(`${path} is not in this review scope.`); return;}
  if (hidden(file)) $('#show-hidden').checked = true;
  $('#search').value = ''; $('#only-unviewed').checked = false; revealFile(file); active = file.id; await load();
}
function fileChip(path) {
  const file = state.files.find(f => f.path === path), known = Boolean(file), chip = button(path.split('/').pop(), () => openInChanges(path), 'summary-file' + (known ? '' : ' missing'));
  chip.title = file ? `${path}\nOpen in ${{snapshot: 'Snapshots', assets: 'Assets', all: 'Changes'}[tabFor(file)]}` : `${path}\nNot changed in this scope`;
  chip.disabled = !known;
  return chip;
}
let mermaidLoading, diagramIds = 0;
// The diagram renderer is 3.6 MB, so the page loads it the first time a Summary has a diagram.
function loadMermaid() {
  mermaidLoading ||= new Promise((resolve, reject) => {
    const script = el('script'); script.src = '/vendor/mermaid.min.js';
    script.onload = () => {
      window.mermaid.initialize({startOnLoad: false, suppressErrorRendering: true, securityLevel: 'strict', theme: 'dark', fontFamily: '-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif',
        themeVariables: {background: '#18181b', primaryColor: '#26262b', primaryTextColor: '#e1e1e5', primaryBorderColor: '#5b5b63', lineColor: '#8a8a94',
          actorBkg: '#26262b', actorBorder: '#5b5b63', actorTextColor: '#e1e1e5', noteBkgColor: '#2b2618', noteTextColor: '#e1e1e5', noteBorderColor: '#a78a3c', edgeLabelBackground: '#18181b'},
        flowchart: {htmlLabels: true, curve: 'basis'}, sequence: {mirrorActors: false}});
      resolve(window.mermaid);
    };
    script.onerror = () => {mermaidLoading = null; reject(new Error('The diagram renderer could not load'));};
    document.head.append(script);
  });
  return mermaidLoading;
}
// Draws Mermaid source into a frame; nodes in `links` open their files. A diagram that fails to parse shows its source.
function diagramNode(source, {label, links} = {}) {
  const frame = el('div', 'summary-diagram');
  frame.setAttribute('role', 'img'); frame.setAttribute('aria-label', label || 'Diagram');
  frame.append(el('div', 'muted', 'Drawing…'));
  run(async () => {
    try {
      const mermaid = await loadMermaid(), {svg} = await mermaid.render(`summary-diagram-${++diagramIds}`, source);
      frame.innerHTML = svg;
      if (links) for (const group of frame.querySelectorAll('g.node')) {
        const node = links.get(group.id.match(/-(n\d+)-\d+$/)?.[1]);
        if (!node?.file) continue;
        group.classList.add('linked'); group.tabIndex = 0; group.setAttribute('role', 'link'); group.setAttribute('aria-label', `Open ${node.file}`);
        const open = () => run(() => state.files.some(f => f.path === node.file) ? openInChanges(node.file) : openSource(node.file, 1));
        group.addEventListener('click', open);
        group.addEventListener('keydown', event => {if (event.key === 'Enter' || event.key === ' ') {event.preventDefault(); open();}});
      }
    } catch (error) {
      document.querySelectorAll(`#summary-diagram-${diagramIds}, #dsummary-diagram-${diagramIds}`).forEach(node => node.remove());
      frame.replaceChildren(el('div', 'demo-note attention', `This diagram could not be drawn: ${error.message}`), el('pre', 'summary-diagram-source', source));
    }
  });
  return frame;
}
function graphLegend(items) {
  const legend = el('div', 'summary-legend');
  for (const [className, text] of items) {const item = el('span', ''); item.append(el('i', className), document.createTextNode(text)); legend.append(item);}
  return legend;
}
function summarySection(title, ...children) {const section = el('section', 'summary-section'); section.append(el('h2', '', title), ...children); return section;}
function kindBar(stats) {
  const total = stats.byKind.reduce((sum, row) => sum + row.added + row.deleted, 0) || 1, bar = el('div', 'kind-bar'), legend = el('div', 'summary-legend');
  for (const row of stats.byKind) {
    const lines = row.added + row.deleted, part = el('span', `kind-${row.key}`);
    part.style.flexGrow = Math.max(lines, 0.4); part.title = `${row.label}: ${row.files} file${row.files === 1 ? '' : 's'}, ${signed(row.added)} ${signed(-row.deleted)}`;
    bar.append(part);
    const item = el('span'); item.append(el('i', `kind-${row.key}`), document.createTextNode(`${row.label} ${Math.round(100 * lines / total)}%`)); legend.append(item);
  }
  const wrap = el('div', 'kind-bar-wrap'); wrap.append(bar, legend);
  return wrap;
}
function footprintNode(files) {
  const rows = moduleFootprint(files, moduleFor), max = Math.max(1, ...rows.map(row => row.added + row.deleted)), list = el('div', 'footprint');
  for (const row of rows.slice(0, 10)) {
    const line = el('div', 'footprint-row'), name = row.name ? el('span', `module-tag module-color-${moduleColorMap.get(row.name) ?? 0}`, row.name) : el('span', 'muted', 'Outside modules');
    const track = el('span', 'footprint-track'), bar = el('span', 'stats-bar');
    bar.style.width = `${100 * (row.added + row.deleted) / max}%`;
    bar.style.setProperty('--added', `${row.added + row.deleted ? 100 * row.added / (row.added + row.deleted) : 0}%`);
    track.append(bar);
    line.title = `${row.name || 'Outside modules'}${row.group ? ` · ${row.group}` : ''}: ${row.files} file${row.files === 1 ? '' : 's'}`;
    line.append(name, track, el('span', 'added', signed(row.added)), el('span', 'removed', signed(-row.deleted)));
    list.append(line);
  }
  if (rows.length > 10) list.append(el('p', 'muted', `${rows.length - 10} more module${rows.length - 10 === 1 ? '' : 's'}`));
  return list;
}
function hotspotNode(files) {
  const list = el('div', 'hotspots');
  for (const file of hotspots(files)) {
    const row = button('', () => openInChanges(file.path), 'hotspot'), name = el('span', 'file-name');
    row.dataset.content = `ranking:${file.path}`;
    name.append(el('strong', '', file.path.split('/').pop()), el('small', '', file.path.split('/').slice(0, -1).join('/')));
    const module = moduleNode(file);
    row.append(el('span', 'score' + (file.score >= 75 ? ' high' : ''), file.score), name, module || el('span'), el('span', 'added', file.binary ? '' : signed(file.added)), el('span', 'removed', file.binary ? '' : signed(-file.deleted)));
    row.title = `${file.path}\nImportance ${file.score}/100 · ${file.scorer}`;
    list.append(row);
  }
  return list;
}
const STATUS_MARKS = {added: '+', removed: '−', moved: '→', changed: '~', unchanged: '·'};
function countTile(label, before, after) {
  const node = el('div', 'stats-tile'), delta = after - before;
  node.append(el('strong', delta > 0 ? 'added' : delta < 0 ? 'removed' : '', `${before.toLocaleString()} → ${after.toLocaleString()}`), el('span', '', `${label} · ${signed(delta)}`));
  return node;
}
function moduleGraphNode(graph) {
  if (graph.error) return summarySection('Module graph', el('div', 'demo-note attention', `The module graph changed in ${graph.manifests.length} manifest${graph.manifests.length === 1 ? '' : 's'}, but it could not be read: ${graph.error}`));
  const tiles = el('div', 'stats-summary');
  tiles.append(countTile('modules', graph.before.modules, graph.after.modules), countTile('targets', graph.before.nodes, graph.after.nodes), countTile('dependencies', graph.before.edges, graph.after.edges));
  const tree = el('div', 'module-tree');
  let group;
  for (const module of graph.modules) {
    if (module.group !== group) {group = module.group; tree.append(el('div', 'module-tree-group', `${group || 'Ungrouped'} · ${graph.groups[group] ?? 0} module${graph.groups[group] === 1 ? '' : 's'}`));}
    const row = el('div', `module-tree-module ${module.status}`);
    row.append(el('span', 'mark', STATUS_MARKS[module.status]), el('strong', '', module.name), el('small', 'muted', module.status === 'moved' ? `moved from ${module.from || 'no group'}` : module.status === 'changed' ? '' : `${module.status} module`));
    tree.append(row);
    for (const target of module.targets) {
      const line = el('div', `module-tree-target ${target.status}`), deps = el('span', 'deps');
      for (const dep of target.added) deps.append(el('span', 'dep added', `+ ${dep}`));
      for (const dep of target.removed) deps.append(el('span', 'dep removed', `− ${dep}`));
      line.append(el('span', 'mark', STATUS_MARKS[target.status]), el('span', 'target-name', target.id));
      if (target.status === 'moved') line.append(el('small', 'muted', `from ${target.from}`));
      line.append(deps);
      tree.append(line);
    }
  }
  const children = [tiles, tree], drawing = moduleGraphDrawing(graph);
  if (drawing) children.push(diagramNode(graphMermaid(drawing.nodes, drawing.edges).source, {label: 'Changed module dependencies'}), graphLegend([['added', 'added'], ['removed', 'removed'], ['unchanged', 'existing']]));
  else if (Object.keys(graph.nodes).length) children.push(el('p', 'muted', `${Object.keys(graph.nodes).length} targets take part in these changes, too many to draw; the tree above lists every change.`));
  children.push(el('p', 'muted', `Built from ${graph.manifests.length} changed manifest${graph.manifests.length === 1 ? '' : 's'}: ${graph.manifests.join(', ')}`));
  return summarySection('Module graph', ...children);
}
const RULE_SOURCES = {request: 'Your request', design: 'Design', existing: 'Existing behavior', agent: 'Agent'};
const SCOPE_COLUMNS = [['asked', '✓ Asked'], ['extra', '+ Not asked'], ['removed', '− Removed or changed'], ['deferred', '⏸ Not done']];
function includeTests() {try {return localStorage.getItem('summary-include-tests') === '1';} catch {return false;}}
function scopeNode(scope) {
  const ledger = el('div', 'scope-ledger');
  for (const [kind, title] of SCOPE_COLUMNS) {
    const column = el('div', `scope-column ${kind}`), items = scope[kind] || [];
    column.append(el('strong', '', title));
    if (!items.length) column.append(el('span', 'muted', kind === 'asked' ? '' : 'Nothing'));
    items.forEach((item, index) => {
      const line = el('div', 'scope-item'); line.dataset.content = `agent-summary:scope.${kind}[${index}]`;
      line.append(codeText('', item.text));
      if (item.files.length) {const files = el('div', 'change-files'); files.append(...item.files.map(fileChip)); line.append(files);}
      column.append(line);
    });
    ledger.append(column);
  }
  return ledger;
}
function rulesNode(rules, withTests) {
  const table = el('table', 'rules-table'), head = el('tr');
  head.append(...['When', 'Then', 'Decided by', ...(withTests ? ['Covered by'] : [])].map(text => el('th', '', text)));
  table.append(el('thead'), el('tbody')); table.tHead.append(head);
  rules.forEach((rule, index) => {
    const row = el('tr', rule.decidedBy === 'agent' ? 'agent-decided' : ''); row.dataset.content = `agent-summary:rules[${index}]`;
    const cell = text => {const td = el('td'); td.append(codeText('', text)); return td;};
    row.append(cell(rule.when), cell(rule.then), el('td', 'rule-source', RULE_SOURCES[rule.decidedBy]));
    if (withTests) {const td = el('td', 'rule-tests'); if (rule.tests.length) td.append(...rule.tests.map(test => el('code', '', test))); else td.append(el('span', 'untested', 'Not tested')); row.append(td);}
    table.tBodies[0].append(row);
  });
  const frame = el('div', 'rules-frame'); frame.append(table);
  return frame;
}
// Lines the tool quoted from the diff when the summary was written, with their real line numbers.
function excerptNode(ref) {
  const box = el('div', 'excerpt'), title = el('div', 'excerpt-head');
  title.append(fileChip(ref.file), el('span', 'muted', `${ref.side === 'old' ? 'old ' : ''}lines ${ref.start}–${ref.end}`));
  if (ref.why) title.append(codeText('excerpt-why', ref.why));
  if (ref.stale) title.append(el('span', 'excerpt-stale', 'This file changed after the summary was written; Changes shows the current code'));
  const language = languageFor(ref.file, ref.rows[0]?.text), highlighted = highlightRows(ref.rows, language), code = el('div', 'excerpt-code');
  ref.rows.forEach((row, index) => {
    const line = el('div', `excerpt-line ${row.type}`), text = codeNode(row.type === 'delete' ? highlighted[index].old : highlighted[index].new, row.text, language);
    text.classList.add('excerpt-text');
    line.append(el('span', 'excerpt-number', String(row.type === 'delete' ? row.old : row.new)), el('span', 'excerpt-mark', row.type === 'add' ? '+' : row.type === 'delete' ? '−' : ''), text);
    code.append(line);
  });
  box.append(title, code);
  return box;
}
function deviceNode(checks, demos) {
  const list = el('div', 'device-list');
  checks.forEach((check, index) => {
    const demo = check.demo && demos.find(item => item.id === check.demo || item.title.toLowerCase() === check.demo.toLowerCase());
    const row = el('div', 'device-check'), line = el('div', 'device-line'); row.dataset.content = `agent-summary:device[${index}]`;
    line.append(codeText('', check.text));
    if (demo?.available && demo.src) {
      // The Summary may describe a recording from another interaction than the selected scope, so it plays here.
      const play = button(`▶ ${demo.title}${check.at !== undefined ? ` · ${formatDuration(check.at)}` : ''}`, () => {
        let video = row.querySelector('video');
        if (video) {video.remove(); return;}
        video = el('video'); video.controls = true; video.playsInline = true; video.preload = 'metadata'; video.src = demo.src;
        if (check.at !== undefined) video.addEventListener('loadedmetadata', () => {video.currentTime = check.at;}, {once: true});
        row.append(video); void video.play().catch(() => {});
      }, 'device-demo');
      line.append(play);
    } else if (check.demo) line.append(el('span', 'muted', demo ? 'Recording file missing' : 'Demo not attached'));
    row.append(line);
    list.append(row);
  });
  return list;
}
function testsNode(tests) {
  const list = el('div', 'tests-list'), snapshots = tests.filter(test => test.kind === 'snapshot');
  for (const test of tests.filter(test => test.kind === 'test')) {
    const row = el('div', 'tests-row'), names = el('div', 'tests-names');
    row.append(fileChip(test.path), el('span', 'added', signed(test.added)), el('span', 'removed', signed(-test.deleted)));
    names.append(...test.names.slice(0, 12).map(name => el('code', '', name)));
    if (test.names.length > 12) names.append(el('span', 'muted', `${test.names.length - 12} more`));
    if (test.names.length) row.append(names);
    list.append(row);
  }
  if (snapshots.length) {
    const row = el('div', 'tests-row'); row.append(el('strong', '', `${snapshots.length} snapshot image${snapshots.length === 1 ? '' : 's'}`), button('Open Snapshots', async () => {tab = 'snapshot'; await load();}));
    list.append(row);
  }
  return list;
}
function changesNode(changes) {
  const list = el('div', 'change-list');
  changes.forEach((change, index) => {
    const row = el('div', `change-row ${change.kind}`); row.dataset.content = `agent-summary:changes[${index}]`;
    row.append(el('span', 'change-kind', change.kind), codeText('change-text', change.text));
    if (change.files.length) {const files = el('div', 'change-files'); files.append(...change.files.map(fileChip)); row.append(files);}
    list.append(row);
  });
  return list;
}
async function renderSummary(version) {
  feedObserver?.disconnect();
  const main = $('#content');
  if (!main.querySelector('.summary')) main.replaceChildren(el('div', 'empty', 'Preparing the summary…'));
  const data = await api('summary');
  if (version !== loadVersion) return;
  const withTests = includeTests(), summary = data.summary;
  // The Summary's own toggle decides about tests, whatever the global filter hides.
  const shown = $('#show-hidden').checked ? state.files : state.files.filter(file => !hidden(file) || (withTests && TEST_KINDS.includes(file.kind)));
  const included = summaryFiles(shown, withTests), stats = diffStats(included);
  const page = el('div', 'summary'), head = el('div', 'summary-head'), top = el('div', 'summary-top');
  const toggle = el('label', 'summary-toggle'), box = el('input'); box.type = 'checkbox'; box.id = 'summary-include-tests'; box.checked = withTests;
  box.onchange = () => {try {localStorage.setItem('summary-include-tests', box.checked ? '1' : '0');} catch {} run(() => renderSummary(loadVersion));};
  toggle.append(box, document.createTextNode('Include test changes'));
  if (summary) {
    const written = state.iterations.find(i => i.id === summary.iteration);
    const headline = codeText('summary-headline', summary.headline); headline.dataset.content = 'agent-summary:headline';
    head.append(headline, el('small', 'muted', `${agentName(state.agent)} summary of the whole branch${written ? ` · written at iteration ${written.number}` : ''}`));
    if (summary.since) {const since = codeText('summary-since', summary.since); since.dataset.content = 'agent-summary:since'; head.append(since);}
  } else head.append(el('div', 'summary-headline muted', state.merge.draft.title || 'No summary yet'), el('small', 'muted', 'The agent has not written a change summary. It adds one with --summary-file when it finishes an interaction.'));
  top.append(head, toggle);
  page.append(top);
  if (summary?.scope) {const section = summarySection('Asked and built', scopeNode(summary.scope)); section.dataset.content = 'agent-summary:scope'; page.append(section);}
  if (summary?.rules?.length) {const section = summarySection('Behavior rules', rulesNode(summary.rules, withTests)); section.dataset.content = 'agent-summary:rules'; page.append(section);}
  if (summary?.focus?.length) {
    const list = el('ul', 'focus-list');
    list.append(...summary.focus.map((item, index) => {const line = el('li', 'focus-item'); line.dataset.content = `agent-summary:focus[${index}]`; line.append(codeText('', item)); return line;}));
    page.append(summarySection('Check before approving', list));
  }
  const findings = topFindings(visibleComments());
  if (findings.length) {
    const unresolved = state.session.comments.filter(comment => comment.author?.kind === 'agent-review' && !comment.resolved && comment.severity === 'important').length;
    const list = el('div', 'summary-findings'); list.append(...findings.map(comment => commentNode(comment)));
    if (unresolved > findings.length) list.append(button(`All ${unresolved} unresolved findings`, async () => {tab = 'comments'; await load();}));
    page.append(summarySection('Unresolved agent review', list));
  }
  for (const [index, flow] of (summary?.flows || []).entries()) {const section = summarySection(flow.title, diagramNode(flow.mermaid, {label: flow.title})); section.dataset.content = `agent-summary:flows[${index}]`; page.append(section);}
  if (summary?.design) {
    const {source, ids} = graphMermaid(summary.design.nodes, summary.design.edges);
    const design = summarySection(summary.design.title || 'Design', diagramNode(source, {label: summary.design.title || 'Program design', links: ids}),
      graphLegend([['added', 'added'], ['changed', 'changed'], ['removed', 'removed'], ['unchanged', 'context']]));
    design.dataset.content = 'agent-summary:design'; page.append(design);
  }
  if (summary?.interface?.length) page.append(summarySection('Interface', ...summary.interface.map(excerptNode)));
  if (summary?.snippets?.length) page.append(summarySection('Key code', ...summary.snippets.map(excerptNode)));
  if (summary?.device?.length) page.append(summarySection('Check in the running app', deviceNode(summary.device, data.demos || [])));
  if (withTests && data.tests?.length) page.append(summarySection('Tests', testsNode(data.tests)));
  const rest = el('details', 'summary-rest'), restBody = el('div', 'summary-rest-body');
  // A summary without the ledger is an older one; its change list is the content, so it starts open.
  rest.open = Boolean(summary && !summary.scope);
  const restCount = (summary?.rest?.length || 0) + (summary?.changes?.length || 0);
  rest.append(el('summary', '', `Everything else${restCount ? ` · ${restCount} item${restCount === 1 ? '' : 's'}` : ''} · stats${data.moduleGraph ? ' · module graph' : ''}`));
  if (summary?.changes?.length) restBody.append(changesNode(summary.changes));
  if (summary?.rest?.length) {
    const list = el('ul', 'rest-list');
    list.append(...summary.rest.map((item, index) => {const line = el('li'); line.dataset.content = `agent-summary:rest[${index}]`; line.append(codeText('', item)); return line;}));
    restBody.append(list);
  }
  const tiles = el('div', 'stats-summary'), modules = new Set(included.map(file => moduleFor(file.path)?.name).filter(Boolean));
  const tile = (label, value, className = '') => {const node = el('div', 'stats-tile'); node.append(el('strong', className, value), el('span', '', label)); return node;};
  tiles.append(tile('files', stats.files.toLocaleString()), tile('added', signed(stats.added), 'added'), tile('removed', signed(-stats.deleted), 'removed'), tile('modules', modules.size.toLocaleString()));
  if (state.demos.total) tiles.append(tile('demos', state.demos.total.toLocaleString()));
  restBody.append(tiles);
  if (stats.files) restBody.append(kindBar(stats));
  // Manifest edits that leave every module and dependency as it was add nothing to read.
  if (data.moduleGraph && (data.moduleGraph.error || data.moduleGraph.modules.length)) restBody.append(moduleGraphNode(data.moduleGraph));
  if (stats.files) {
    const columns = el('div', 'summary-columns');
    columns.append(summarySection('Read first', hotspotNode(included)), summarySection('Lines by module', footprintNode(included)));
    restBody.append(columns);
  } else restBody.append(el('div', 'empty', state.files.length ? 'Every change is filtered out. Turn on Show filtered files or Include test changes to see them.' : 'No changes to review.'));
  rest.append(restBody);
  page.append(rest);
  main.replaceChildren(page);
}
// Changed UI paths with neither a recording nor the agent's reason for skipping one.
function demoMissing(demos) {return Boolean(demos?.uiPaths.length && !demos.total && !demos.skipped);}
function uiChanges(demos) {const count = demos.uiPaths.length; return count === 1 ? '1 changed file affects' : `${count} changed files affect`;}
function formatDuration(seconds) {const total = Math.round(seconds); return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;}
function formatBytes(bytes) {return bytes >= 1e6 ? `${(bytes / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1e3))} kB`;}
function demoInteraction(demo) {
  const item = state.iterations.find(i => i.id === demo.iteration);
  return item ? `Iteration ${item.number}` : demo.iteration && demo.iteration === state.pendingIteration?.id ? 'Current interaction' : 'Outside recorded interactions';
}
async function openDemos(ids) {
  const result = await api('demos/open', {ids});
  notice(`Opened ${result.opened === 1 ? 'the demo' : `${result.opened} demos`} in QuickTime Player.`);
}
// Players survive re-renders, so polling for a running recording never interrupts playback.
const demoPlayers = new Map();
function demoPlayer(demo) {
  if (!demo.available || !demo.src) return el('div', 'demo-missing', demo.available ? 'Reload the page to play this demo here.' : 'The recording file is missing from the review store.');
  let video = demoPlayers.get(demo.src);
  if (!video) {
    video = el('video');
    video.controls = true; video.preload = 'metadata'; video.playsInline = true; video.src = demo.src;
    demoPlayers.set(demo.src, video);
  }
  video.title = demo.title;
  return video;
}
function demoCheckCount(checks) {
  const failed = checks.filter(check => check.result === 'fail').length, count = el('span', 'demo-check-count', `${checks.length} check${checks.length === 1 ? '' : 's'}`);
  if (failed) count.append(' · ', el('strong', 'demo-failed', `${failed} failed`));
  return count;
}
// Each check seeks its demo's player to the second it was made.
function demoChecks(checks, player) {
  const list = el('ol', 'demo-checks');
  list.append(...[...checks].sort((a, b) => a.at - b.at).map(check => {
    const failed = check.result === 'fail', row = el('li', `demo-check ${failed ? 'fail' : 'pass'}`), body = el('div', 'demo-check-body');
    const mark = el('span', 'demo-check-mark', failed ? '✕' : '✓'); mark.title = failed ? 'Failed' : 'Passed';
    const time = button(formatDuration(check.at), () => {
      // Simulator movies end at their last changed frame, which can come before a check made on a still screen: show that frame,
      // since playing from the end would restart the movie.
      const end = Number.isFinite(player.duration) ? player.duration : Infinity;
      player.currentTime = Math.min(check.at, end); player.scrollIntoView?.({block: 'nearest'});
      if (check.at < end) void player.play()?.catch(() => {}); else player.pause?.();
    }, 'demo-check-time');
    time.disabled = player.tagName !== 'VIDEO'; time.title = time.disabled ? 'The recording cannot play here' : `Play from ${formatDuration(check.at)}`;
    body.append(el('span', 'demo-check-text', check.text));
    if (check.detail) body.append(el('small', 'demo-check-detail', check.detail));
    row.append(mark, body, time);
    return row;
  }));
  return list;
}
function renderDemos() {
  feedObserver?.disconnect(); ++renderVersion;
  const demos = state.demos, items = demos.items, main = $('#content');
  main.replaceChildren(el('h1', '', 'Demo recordings'), el('p', 'muted', 'Recordings of the running app that show this change working. Play them here or in QuickTime Player. They are kept outside the diff, after the worktree is removed too.'));
  if (demos.recording) main.append(el('div', 'demo-note', `Recording “${demos.recording.title}” on ${demos.recording.device}…`));
  if (demoMissing(demos)) main.append(el('div', 'demo-note attention', `${uiChanges(demos)} the app UI, but no demo is attached. Ask the agent to record each scenario before you approve.`));
  else if (demos.skipped && !demos.total) main.append(el('div', 'demo-note', `No demo recorded. The agent's reason: ${demos.skipped.reason}`));
  const shown = new Set(items.map(d => d.src));
  for (const src of demoPlayers.keys()) if (!shown.has(src)) demoPlayers.delete(src);
  if (!items.length) {main.append(el('div', 'empty', demos.total ? 'No demos were recorded during this scope. Full diff lists every demo.' : 'No demo recordings yet.')); return;}
  if (items.length > 1) {
    const actions = el('div', 'demo-actions'), all = button(`Open all ${items.length} in QuickTime Player`, () => openDemos(items.filter(d => d.available).map(d => d.id)));
    all.disabled = !demos.canOpen || !items.some(d => d.available);
    actions.append(all); main.append(actions);
  }
  const grid = el('div', 'demo-grid');
  grid.append(...items.map(demo => {
    const card = el('section', 'demo'), info = el('div', 'demo-info');
    const appearance = demo.appearance && demo.appearance[0].toUpperCase() + demo.appearance.slice(1);
    const title = el('strong', '', demo.title); title.dataset.content = `agent-demo:${demo.id}`;
    const statusBar = demo.statusBar === 'fixed' && '9:41 status bar', textSize = demo.textSize && `Text ${demo.textSize}`;
    const meta = el('small', '', [formatDuration(demo.durationSeconds), formatBytes(demo.bytes), demoInteraction(demo), demo.device, appearance, statusBar, textSize, new Date(demo.recordedAt).toLocaleString()].filter(Boolean).join(' · '));
    const checks = demo.checks || [], player = demoPlayer(demo);
    info.append(title, meta);
    if (demo.verified) {const verified = el('small', 'demo-verified', demo.verified); verified.title = 'What [demos] verify checked before recording'; info.append(verified);}
    if (demo.log && demo.logSrc) {
      const log = el('a', 'demo-log', `App log (${demo.log.lines.toLocaleString()} line${demo.log.lines === 1 ? '' : 's'})`);
      log.href = demo.logSrc; log.target = '_blank'; log.rel = 'noopener'; log.title = `${formatBytes(demo.log.bytes)} of the simulator log while recording`;
      info.append(log);
    } else if (demo.logError) info.append(el('small', 'demo-log-error', `No app log: ${demo.logError}`));
    if (checks.length) {meta.append(' · ', demoCheckCount(checks)); info.append(demoChecks(checks, player));}
    const quickTime = button('Open in QuickTime Player', () => openDemos([demo.id]), 'quicktime');
    quickTime.disabled = !demos.canOpen || !demo.available;
    quickTime.title = !demo.available ? 'The recording file is missing from the review store' : demos.canOpen ? `Play ${demo.title} in QuickTime Player` : 'QuickTime Player requires macOS';
    card.append(player, info, quickTime);
    return card;
  }));
  main.append(grid);
}
function renderJob() {feedObserver?.disconnect(); ++renderVersion; const main = $('#content'), atEnd = main.scrollHeight - main.scrollTop - main.clientHeight < 100; const log = el('pre', 'log', state.job.log); main.replaceChildren(el('div', 'merge-status', state.job.status === 'merged' ? `Merged into ${state.target}. Worktrunk cleanup has been requested.` : state.job.status === 'failed' ? 'Merge stopped. Your changes are available; inspect the log.' : 'Validating and merging…'), log); if (state.job.status === 'failed') main.append(button('Return to review', () => load(true))); if (atEnd) main.scrollTop = main.scrollHeight;}
// The next unreviewed file below, wrapping around to the top of the shown list.
function nextUnviewed(files, id) {
  const index = files.findIndex(f => f.id === id);
  return [...files.slice(index + 1), ...files.slice(0, Math.max(index, 0))].find(f => f.id !== id && !viewed(f))?.id;
}
async function markAndNext(id = active) {
  const files = visibleFiles();
  state = await api('viewed', {file: id, fingerprint: state.files.find(f => f.id === id).fingerprint, viewed: true});
  const next = nextUnviewed(files, id);
  updateChrome();
  if (!next) notice('Every shown file is reviewed.');
  if ($('#only-unviewed').checked) {active = next || id; await load();} else if (next) await selectFile(next);
}
$('#iteration').onchange = $('#comparison').onchange = () => run(async () => {
  checkpointReviewTime();
  reviewScope = $('#iteration').value; comparison = $('#comparison').value;
  iteration = reviewScope === 'full' ? comparison : reviewScope;
  sampleReviewTime(); active = null; $('#content').replaceChildren();
  const url = new URL(location.href);
  url.searchParams.set('iteration', reviewScope); url.searchParams.set('compare', comparison);
  history.replaceState(null, '', url); await load();
});
window.addEventListener('popstate', () => run(async () => {
  checkpointReviewTime();
  ({scope: reviewScope, comparison, iteration} = readSelection(new URLSearchParams(location.search)));
  sampleReviewTime(); active = null; await load();
}));
$('#refresh').onclick = () => run(() => load(true));
$('#simulator').onclick = () => run(async () => {
  simulatorOpening = true; updateChrome(); notice('Opening worktree Simulator…');
  try {const result = await api('simulator', {}); notice(`Opened ${result.simulator.name}.`);}
  finally {simulatorOpening = false; updateChrome();}
});
$('#dev-menu').onclick = () => run(async () => {
  devMenuTriggering = true; updateChrome(); notice('Opening worktree Simulator and triggering Dev Menu…');
  try {const result = await api('simulator/dev-menu', {}); notice(`Opened ${result.simulator.name} and sent shake.`);}
  finally {devMenuTriggering = false; updateChrome();}
});
let runDestinations;
function runSummary(last) {
  const name = last.destination.name;
  return {running: `Building and launching on ${name}…`, succeeded: `Launched on ${name}.`, cancelled: `Cancelled the run on ${name}.`,
          failed: `The run on ${name} failed with exit status ${last.exitCode}. The output below shows why.`,
          ended: `The run on ${name} ended while the review server restarted, so its result is unknown.`}[last.status] || last.status;
}
function renderRunDestinations() {
  const list = $('#run-destinations'), running = state.run?.last?.status === 'running';
  if (!runDestinations) return;
  if (!runDestinations.length) {list.replaceChildren(el('p', 'muted', 'No destinations are available. Connect a device or create a simulator, then refresh the list.')); return;}
  list.replaceChildren(...runDestinations.map(destination => {
    const node = button('', () => startRun(destination), 'run-destination'), text = el('span');
    text.append(el('strong', '', destination.name));
    if (destination.detail) text.append(el('small', '', destination.detail));
    node.append(text);
    if (destination.kind) node.append(el('em', '', destination.kind));
    node.disabled = running || !state.run?.available;
    node.title = running ? 'Wait for the current run to finish, or cancel it' : `Build and launch on ${destination.name}`;
    return node;
  }));
}
async function loadRunDestinations() {
  runDestinations = null;
  $('#run-destinations').replaceChildren(el('p', 'muted', 'Looking for devices and simulators…'));
  try {runDestinations = (await api('run/destinations')).destinations; renderRunDestinations();}
  catch (error) {$('#run-destinations').replaceChildren(el('p', 'muted', error.message));}
}
async function updateRunLog() {
  const log = $('#run-log');
  if (!state.run?.last) {log.hidden = true; return;}
  const response = await fetch('/api/' + scopedPath('run/log'), {headers: {'X-Review-Token': token || ''}});
  if (!response.ok) return;
  const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 40, text = await response.text();
  log.hidden = false;
  if (log.textContent !== text) {log.textContent = text; if (atEnd) log.scrollTop = log.scrollHeight;}
}
function renderRun() {
  const last = state.run?.last, status = $('#run-status');
  status.hidden = !last;
  if (last) {status.className = last.status; $('#run-summary').textContent = runSummary(last); $('#run-cancel').hidden = last.status !== 'running';}
  renderRunDestinations();
  if ($('#run-dialog').open) run(updateRunLog);
}
async function startRun(destination) {
  state = await api('run', {destination: destination.id});
  updateChrome(); renderRun();
}
$('#run').onclick = () => {$('#run-dialog').showModal(); renderRun(); run(loadRunDestinations);};
$('#run-reload').onclick = () => run(loadRunDestinations);
$('#run-cancel').onclick = () => run(async () => {state = await api('run/cancel', {}); updateChrome(); renderRun();});
$('#rank').onclick = () => run(async () => {state = await api('rank', {}); updateChrome();});
document.addEventListener('pointerdown', event => {const menu = $('#type-filter'); if (menu.open && !menu.contains(event.target)) menu.open = false;});
for (const id of ['search', 'show-hidden', 'only-unviewed', 'snapshot-appearance', 'hide-agent-comments']) $('#' + id).addEventListener(id === 'search' ? 'input' : 'change', () => run(() => load()));
$('#mode').onchange = () => run(async () => {state = await api('settings', {diffMode: $('#mode').value}); await load();});
document.querySelectorAll('[data-tab]').forEach(node => node.onclick = () => run(async () => {tab = node.dataset.tab; revealedFile = null; await load();}));
document.querySelectorAll('[data-close]').forEach(node => node.onclick = () => node.closest('dialog').close());
$('#settings').onclick = () => {const form = $('#defaults-form'), s = state.settings; for (const key of ['hideLocalization', 'hideTests', 'hideViews', 'hideManifests', 'hideGenerated']) form.elements[key].checked = s[key]; form.elements.exclude.value = s.exclude.join('\n'); form.elements.imageScale.value = s.imageScale; form.elements.rubric.value = s.rubric; $('#scale-label').textContent = s.imageScale + '%'; $('#defaults-dialog').showModal();};
$('#defaults-form').elements.imageScale.oninput = event => $('#scale-label').textContent = event.target.value + '%';
$('#defaults-form').onsubmit = event => {event.preventDefault(); run(async () => {const form = event.target, settings = {}; for (const key of ['hideLocalization', 'hideTests', 'hideViews', 'hideManifests', 'hideGenerated']) settings[key] = form.elements[key].checked; settings.exclude = form.elements.exclude.value.split('\n').map(s => s.trim()).filter(Boolean); settings.imageScale = Number(form.elements.imageScale.value); settings.rubric = form.elements.rubric.value; state = await api('settings', settings); $('#defaults-dialog').close(); await load();});};
$('#comment-form').onkeydown = event => {
  if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && !event.isComposing) {
    event.preventDefault();
    if (!event.currentTarget.querySelector('.primary').disabled) event.currentTarget.requestSubmit();
  }
};
$('#comment-form').onsubmit = event => {
  event.preventDefault();
  const form = event.target, submit = form.querySelector('.primary');
  if (submit.disabled) return;
  submit.disabled = true;
  const target = {...commentTarget};
  run(async () => {
    try {
      state = target.reply ? await api('comment/reply', {id: target.reply, text: form.elements.text.value})
        : await api('comment', {...target, ...(target.side === 'file' ? {} : {line: Number(form.elements.startLine.value), endLine: Number(form.elements.endLine.value)}), text: form.elements.text.value});
      $('#comment-dialog').close();
      await updateFileComments(target.file);
    } finally {submit.disabled = false;}
  });
};
function feedbackDate(value) {const date = new Date(value); return Number.isNaN(date.getTime()) ? value : date.toLocaleString();}
async function loadFeedback() {
  const inbox = await api('feedback'), open = inbox.entries.filter(entry => entry.status !== 'implemented'), implemented = inbox.entries.filter(entry => entry.status === 'implemented');
  $('#feedback').textContent = open.length ? `Tool feedback · ${open.length}` : 'Tool feedback';
  $('#feedback-directory').textContent = `Saved in ${inbox.directory}. Survives worktree removal; shared across this repository.`;
  $('#feedback-open-count').textContent = open.length;
  $('#feedback-implemented-count').textContent = implemented.length;
  document.querySelectorAll('[data-feedback-tab]').forEach(node => {node.classList.toggle('selected', node.dataset.feedbackTab === feedbackTab); node.setAttribute('aria-selected', String(node.dataset.feedbackTab === feedbackTab));});
  const entries = feedbackTab === 'open' ? open : implemented;
  $('#feedback-list').replaceChildren(...entries.map(entry => {
    const node = el('div', 'comment feedback-entry' + (entry.status === 'implemented' ? ' implemented' : ''));
    node.append(button(entry.status === 'implemented' ? 'Reopen' : 'Mark implemented', async () => {await api('feedback/status', {id: entry.id, implemented: entry.status !== 'implemented'}); await loadFeedback();}));
    node.append(el('small', '', `${feedbackDate(entry.createdAt)} · ${entry.branch || 'Detached HEAD'}${entry.path ? ` · ${entry.path}` : ''}`));
    if (entry.context) node.append(el('small', 'feedback-where', feedbackWhere(entry.context)));
    node.append(el('p', '', entry.text));
    if (entry.status === 'implemented') node.append(el('small', 'feedback-implemented', `Implemented ${entry.implementedAt ? feedbackDate(entry.implementedAt) : ''}${entry.implementedBranch ? ` on ${entry.implementedBranch}` : ''}`));
    return node;
  }));
  $('#feedback-empty').textContent = feedbackTab === 'open' ? 'No open tool feedback.' : 'No implemented feedback yet. Mark an entry implemented to move it here.';
  $('#feedback-empty').hidden = Boolean(entries.length);
  return inbox;
}
document.querySelectorAll('[data-feedback-tab]').forEach(node => node.onclick = () => run(async () => {feedbackTab = node.dataset.feedbackTab; await loadFeedback();}));
$('#feedback').onclick = () => run(async () => {
  feedbackTab = 'open'; await loadFeedback(); $('#feedback-form').reset(); $('#feedback-dialog').showModal(); $('#feedback-form').elements.text.focus();
});
$('#feedback-form').onsubmit = event => {event.preventDefault(); run(async () => {
  const submit = event.target.querySelector('.primary'); submit.disabled = true;
  try {await api('feedback', {text: event.target.elements.text.value}); event.target.reset(); feedbackTab = 'open'; await loadFeedback(); notice('Tool feedback saved in the shared repository inbox.');}
  finally {submit.disabled = false;}
});};
$('#feedback-export').onclick = () => run(async () => {
  const inbox = await loadFeedback(), url = URL.createObjectURL(new Blob([JSON.stringify(inbox.entries, null, 2)], {type: 'application/json'})), link = el('a');
  link.href = url; link.download = 'review-tool-feedback.json'; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
});
const elementFeedback = mountElementFeedback({token,
  view: () => ({agent: state?.agent ? agentName(state.agent) : null, tabLabel: document.querySelector('[data-tab].selected')?.firstChild.textContent.trim() ?? tab, tab, scope: reviewScope, comparison, mode: $('#mode').value, activeFile: state?.files.find(file => file.id === active)?.path ?? null,
    filters: {search: $('#search').value, hiddenFileTypes: filtersTypes() ? [...hiddenTypes[tab]] : [], showHidden: $('#show-hidden').checked, onlyUnviewed: $('#only-unviewed').checked, snapshotAppearance: $('#snapshot-appearance').value}, contentScrollTop: Math.round($('#content').scrollTop), viewport: {width: innerWidth, height: innerHeight}}),
  save: async feedback => {await api('feedback', feedback); await loadFeedback();}});
$('#feedback-comment').onclick = () => {$('#feedback-dialog').close(); elementFeedback.start();};
function flash(node) {node.classList.remove('flash'); void node.offsetWidth; node.classList.add('flash');}
async function loadDefinitions() {
  definitionNames = new Map(Object.entries((await api('definitions')).languages).map(([language, names]) => [language, new Set(names)]));
  markNavigationLinks(document);
}
// Names declared somewhere in this repository link to their declarations, and declarations list their call
// sites; the language's provider decides which tokens qualify. Names alone cannot tell overloads or receivers apart.
function markNavigationLinks(root) {
  const languages = Object.keys(NAVIGATION).map(language => `code[data-language="${language}"]`).join(',');
  for (const code of root.querySelectorAll(languages)) {
    const nodes = [...code.childNodes], tokens = nodes.map(node => ({text: node.textContent, type: node.nodeType === Node.TEXT_NODE ? null : node.className.match(/\btok-(\w+)/)?.[1] ?? null}));
    for (const link of navigationLinks(code.dataset.language, tokens, definitionNames.get(code.dataset.language))) {
      const node = nodes[link.index];
      node.dataset.name = link.name;
      if (link.kind === 'caller') {node.classList.add('caller-link'); node.title = 'Click to show callers';}
      else {node.classList.add('definition-link'); node.title = `Click for Jump to Definition · ${navigator.platform.startsWith('Mac') ? '⌘' : 'Ctrl'}-click to jump`;}
    }
  }
}
function closeDefinitionMenu() {definitionMenu?.remove(); definitionMenu = null;}
function placeMenu(menu, link) {
  const rect = link.getBoundingClientRect();
  menu.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - menu.offsetWidth - 8))}px`;
  menu.style.top = `${rect.bottom + menu.offsetHeight + 8 > window.innerHeight ? Math.max(8, rect.top - menu.offsetHeight - 4) : rect.bottom + 4}px`;
}
async function showCallersMenu(link, name, language, fromPath) {
  closeDefinitionMenu();
  const label = NAVIGATION[language].label, menu = definitionMenu = el('div', 'definition-menu'), status = el('small', '', `Searching ${label} files…`);
  menu.setAttribute('role', 'menu');
  menu.append(el('strong', '', `Callers of ${name}`), status);
  (link.closest('dialog') || document.body).append(menu);
  placeMenu(menu, link);
  const result = await api(`callers?${new URLSearchParams({name, language, path: fromPath})}`);
  if (menu !== definitionMenu) return;
  const callers = rankDefinitions(result.results, fromPath);
  status.textContent = callers.length ? `${callers.length}${result.truncated ? '+' : ''} call site${callers.length === 1 ? '' : 's'} by name · closest first` : `No calls to ${name} found in ${label} files`;
  menu.append(...callers.map(caller => {
    const option = button('', async () => {closeDefinitionMenu(); await openSource(caller.path, caller.line);}, 'definition-option');
    option.setAttribute('role', 'menuitem'); option.title = caller.path;
    option.append(el('span', '', `${caller.path.split('/').pop()}:${caller.line}`), el('small', '', caller.text));
    return option;
  }));
  placeMenu(menu, link);
  menu.querySelector('.definition-option')?.focus();
}
async function definitionLocations(name, language, fromPath) {return rankDefinitions((await api(`definition?${new URLSearchParams({name, language})}`)).locations, fromPath);}
async function jumpToDefinition(name, language, fromPath) {
  const locations = await definitionLocations(name, language, fromPath);
  if (!locations.length) throw new Error(`No declaration of ${name} found in this repository`);
  await openSource(locations[0].path, locations[0].line);
  if (locations.length > 1) notice(`${name} is declared ${locations.length} times; opened the one closest to ${fromPath.split('/').pop()}. Click the name for the full list.`);
}
function showDefinitionMenu(link, name, language, fromPath) {
  closeDefinitionMenu();
  const menu = definitionMenu = el('div', 'definition-menu');
  menu.setAttribute('role', 'menu');
  menu.append(el('strong', '', name));
  const jump = button('Jump to definition', async () => {
    const locations = await definitionLocations(name, language, fromPath);
    if (menu !== definitionMenu) return;
    if (locations.length === 1) {closeDefinitionMenu(); await openSource(locations[0].path, locations[0].line); return;}
    jump.remove();
    menu.append(el('small', '', `${locations.length} declarations · closest first`), ...locations.map(location => {
      const option = button('', async () => {closeDefinitionMenu(); await openSource(location.path, location.line);}, 'definition-option');
      option.append(el('span', '', `${location.path.split('/').pop()}:${location.line}`), el('small', '', `${location.kind} · ${location.path}`));
      return option;
    }));
    menu.querySelector('.definition-option')?.focus();
  });
  jump.setAttribute('role', 'menuitem');
  menu.append(jump);
  (link.closest('dialog') || document.body).append(menu);
  placeMenu(menu, link);
  jump.focus();
}
document.addEventListener('click', event => {
  const link = event.target.closest?.('.definition-link, .caller-link');
  if (!link) {if (definitionMenu && !definitionMenu.contains(event.target)) closeDefinitionMenu(); return;}
  event.preventDefault(); event.stopPropagation();
  const fromPath = link.closest('[data-path]')?.dataset.path || '', name = link.dataset.name, language = link.closest('code').dataset.language;
  if (link.classList.contains('caller-link')) {run(() => showCallersMenu(link, name, language, fromPath)); return;}
  if (event.metaKey || event.ctrlKey) {closeDefinitionMenu(); run(() => jumpToDefinition(name, language, fromPath));}
  else showDefinitionMenu(link, name, language, fromPath);
});
function closeDefinitionMenuOnEscape(event) {if (event.key === 'Escape' && definitionMenu) {event.preventDefault(); closeDefinitionMenu();}}
document.addEventListener('keydown', closeDefinitionMenuOnEscape, true);
for (const id of ['content', 'source-body']) $('#' + id).addEventListener('scroll', closeDefinitionMenu);
let searchVersion = 0, searchTimer;
const SEARCH_HINT = 'Plain text, case-insensitive unless Match case is on. Diff and Changed files follow the selected review scope and include filtered files.';
const SEARCH_SCOPES = {diff: 'the diff', files: 'changed files', project: 'the project'};
function markedText(text, query, matchCase) {
  const code = el('code'), haystack = matchCase ? text : text.toLowerCase(), needle = matchCase ? query : query.toLowerCase();
  let start = 0;
  for (let index = haystack.indexOf(needle); index >= 0 && needle; index = haystack.indexOf(needle, start)) {
    code.append(document.createTextNode(text.slice(start, index)), el('mark', '', text.slice(index, index + needle.length)));
    start = index + needle.length;
  }
  code.append(document.createTextNode(text.slice(start)));
  return code;
}
async function runCodeSearch() {
  const form = $('#search-form'), query = form.elements.q.value, scope = form.elements.scope.value, matchCase = form.elements.case.checked, version = ++searchVersion;
  if (!query) {$('#search-summary').textContent = SEARCH_HINT; $('#search-results').replaceChildren(); return;}
  $('#search-summary').textContent = 'Searching…';
  const result = await api(`search?q=${encodeURIComponent(query)}&scope=${scope}&case=${matchCase ? 1 : 0}`);
  if (version !== searchVersion) return;
  const groups = Map.groupBy(result.results, match => match.path);
  $('#search-summary').textContent = result.results.length
    ? `${result.results.length}${result.truncated ? '+' : ''} match${result.results.length === 1 ? '' : 'es'} in ${groups.size} file${groups.size === 1 ? '' : 's'}${result.truncated ? ' · showing the first results; refine the search' : ''}`
    : `No matches in ${SEARCH_SCOPES[scope]}.`;
  $('#search-results').replaceChildren(...[...groups].map(([path, matches]) => {
    const group = el('section', 'search-group'), heading = el('div', 'search-file');
    heading.append(el('strong', '', path.split('/').pop()), el('small', '', path));
    const module = moduleFor(path); if (module) heading.append(el('span', `module-tag module-color-${moduleColorMap.get(module.name) ?? 0}`, moduleLabel(module)));
    group.append(heading, ...matches.map(match => {
      const file = match.file && state.files.find(f => f.id === match.file);
      const option = button('', () => file ? showInDiff(file, match.line, match.side) : openSource(match.path, match.line), 'search-match' + (match.side === 'old' ? ' removed-line' : ''));
      option.title = file ? `Show ${match.side === 'old' ? 'removed' : ''} line ${match.line} in the diff` : `Open ${match.path}:${match.line}`;
      option.append(el('span', 'source-number', match.side === 'old' ? `−${match.line}` : match.line), markedText(match.text, query, matchCase));
      return option;
    }));
    return group;
  }));
}
function openCodeSearch() {
  const form = $('#search-form'), selection = String(getSelection() || '').trim();
  if (selection && !selection.includes('\n') && selection.length <= 200) form.elements.q.value = selection;
  if (!$('#search-dialog').open) $('#search-dialog').showModal();
  form.elements.q.focus(); form.elements.q.select();
  run(runCodeSearch);
}
$('#code-search').onclick = openCodeSearch;
$('#search-form').onsubmit = event => {event.preventDefault(); clearTimeout(searchTimer); run(runCodeSearch);};
$('#search-form').elements.q.oninput = () => {clearTimeout(searchTimer); searchTimer = setTimeout(() => run(runCodeSearch), 250);};
$('#search-form').onchange = event => {if (event.target.name !== 'q') run(runCodeSearch);};
function openCodeSearchOnShortcut(event) {if ((event.metaKey || event.ctrlKey) && event.shiftKey && event.key.toLowerCase() === 'f') {event.preventDefault(); openCodeSearch();}}
document.addEventListener('keydown', openCodeSearchOnShortcut);
async function sourceFor(path) {
  if (!sources.has(path)) sources.set(path, api('source?path=' + encodeURIComponent(path)).catch(error => {sources.delete(path); throw error;}));
  return sources.get(path);
}
async function openSource(path, line, remember = true, pinnedSource = null) {
  const source = pinnedSource || await sourceFor(path), dialog = $('#source-dialog');
  if (remember) sourceHistory.push({path, line, pinnedSource});
  $('#source-name').textContent = path.split('/').pop();
  $('#source-path').textContent = `${path}${line ? ':' + line : ''} · ${pinnedSource ? 'reviewed commit ' + source.commit.slice(0, 8) : 'current worktree'}`;
  const module = moduleFor(path), moduleSlot = $('#source-module');
  moduleSlot.replaceChildren(); if (module) moduleSlot.append(el('span', `module-tag module-color-${moduleColorMap.get(module.name) ?? 0}`, moduleLabel(module)));
  $('#source-back').disabled = sourceHistory.length < 2;
  const reviewed = state.files.find(file => file.path === path && !file.binary);
  $('#source-in-diff').hidden = !reviewed;
  $('#source-in-diff').onclick = () => run(() => showInDiff(reviewed, line));
  const language = languageFor(path, source.lines[0]), highlighted = highlightLines(source.lines, language);
  const body = $('#source-body'); body.dataset.path = path;
  body.replaceChildren(...source.lines.map((text, index) => {
    const row = el('div', 'source-line' + (index + 1 === line ? ' target-line' : ''));
    row.append(el('span', 'source-number', index + 1), codeNode(highlighted[index], text, language));
    return row;
  }));
  if (!pinnedSource) markNavigationLinks(body);
  if (!dialog.open) dialog.showModal();
  body.querySelector('.target-line')?.scrollIntoView({block: 'center'});
}
$('#source-back').onclick = () => run(async () => {sourceHistory.pop(); const previous = sourceHistory.at(-1); if (previous) await openSource(previous.path, previous.line, false, previous.pinnedSource);});
$('#source-dialog').addEventListener('close', () => {sourceHistory = []; closeDefinitionMenu();});
async function showInDiff(file, line, side = 'new') {
  $('#source-dialog').close(); $('#search-dialog').close();
  revealFile(file);
  if (hidden(file)) $('#show-hidden').checked = true;
  $('#search').value = ''; $('#only-unviewed').checked = false;
  if (line) {
    await linesFor(file);
    const data = await api('file?id=' + file.id);
    expansions.set(expansionKey(file), expandAll(contextGaps(data.rows, data.oldCount, data.newCount)));
  }
  pendingLine = line ? {file: file.id, line, side} : null; active = file.id;
  await load();
}
$('#send-review').onclick = () => {
  const unsent = state.handoff.unsent;
  $('#send-heading').textContent = `Send review to ${agentName(state.agent)}`;
  $('#send-summary').textContent = unsent ? `Send ${unsent} new unresolved comment${unsent === 1 ? '' : 's'} from every review scope. Resolved comments and comments sent earlier stay here.` : 'No new comments. Write a note to send one anyway.';
  $('#send-agent-note').textContent = {
    codex: 'Queues feedback in the Codex conversation that wrote this change, including when it is open in the desktop app. Follow its reply there. It never merges.',
    antigravity: 'Sends feedback as a message to the Antigravity conversation that wrote this change, which must be running in the app. Follow its reply there. It never merges.',
  }[state.agent?.provider] || 'Resumes the Claude conversation that wrote this change, in the background. It records its work as a new interaction; it never merges.';
  $('#send-form').reset(); $('#send-dialog').showModal(); $('#send-form').elements.note.focus();
};
$('#send-form').onsubmit = event => {
  event.preventDefault();
  run(async () => {
    const submit = event.target.querySelector('.primary'); submit.disabled = true;
    try {state = await api('review/send', {note: event.target.elements.note.value}); $('#send-dialog').close(); updateChrome(); notice(`Submitted your review to ${agentName(state.agent)}.`);}
    finally {submit.disabled = false;}
  });
};
// Discarding takes two steps: the button opens the dialog, and the dialog sends only once the branch name is typed.
$('#discard').onclick = () => {
  const form = $('#discard-form');
  form.reset();
  form.querySelector('.danger').disabled = true;
  $('#discard-error').hidden = true;
  $('#discard-heading').textContent = `Discard ${state.branch}?`;
  $('#discard-branch').textContent = state.branch;
  $('#discard-summary').textContent = `The ${agentName(state.agent)} conversation that wrote this change stops its work on it, removes the worktree at ${state.repo} with its uncommitted files, deletes the branch ${state.branch} with its unmerged commits and removes the resources created for it, such as its simulator. Nothing is merged into ${state.target}, and the review page cannot undo it. The saved review stays readable.`;
  $('#discard-dialog').showModal(); form.elements.branch.focus();
};
$('#discard-form').oninput = event => {const form = event.currentTarget; form.querySelector('.danger').disabled = form.elements.branch.value.trim() !== state.branch;};
$('#discard-form').onsubmit = event => {
  event.preventDefault();
  const form = event.target, branch = form.elements.branch.value.trim(), submit = form.querySelector('.danger');
  if (branch !== state.branch) return;
  run(async () => {
    submit.disabled = true;
    $('#discard-error').hidden = true;
    try {state = await api('discard', {branch}); $('#discard-dialog').close(); updateChrome(); notice(`Asked ${agentName(state.agent)} to discard ${branch}.`);}
    catch (error) {
      $('#discard-error').textContent = error.message; $('#discard-error').hidden = false;
      try {state = await api('state'); updateChrome();} catch {}
      submit.disabled = Boolean(state.discardBlocker);
    }
  });
};
let mergeRevision;
let mergeKeepCommits, mergeCommits;
$('#approve').onclick = () => {
  mergeRevision = state.merge.revision; mergeKeepCommits = state.merge.keepCommits;
  mergeCommits = mergeKeepCommits ? (state.merge.commits || []).map(c => c.commit) : undefined;
  $('#merge-description').textContent = `Ask the agent to merge the full ${state.branch} branch into ${state.target}?`;
  const keep = state.merge.keepCommits, commits = state.merge.commits || [];
  $('#merge-summary').textContent = `Approve all ${state.merge.fileCount} files in the full diff, including filtered files. The agent will first update from the latest ${state.target}, then handle comments, fix failing checks and resolve conflicts, then merge ${keep ? `the branch's ${commitCount(commits.length)} as they are, without squashing them; uncommitted changes are amended into the last commit` : 'with one final commit'}. These corrections are covered by your approval; you do not need to resolve comment flags or approve again.`;
  $('#merge-commits').hidden = !keep;
  $('#merge-commits').replaceChildren(...(keep ? commits.map(c => el('li', c.merge ? 'merge-commit' : '', `${c.commit.slice(0, 12)} ${c.subject}${c.merge ? ' (merge commit: the agent rebases it away)' : ''}`)) : []));
  $('#title-label-text').textContent = keep ? 'Queue title' : 'Commit title';
  $('#description-label-text').textContent = keep ? 'Queue description (not written into the commits)' : 'Commit description';
  if (demoMissing(state.demos)) $('#merge-summary').textContent += ` No demo recording is attached, although ${uiChanges(state.demos)} the app UI.`;
  $('#merge-agent-note').textContent = state.agent ? `Saves your approval and sends the merge request to the ${agentName(state.agent)} conversation that wrote this change, just like review comments. Follow its progress and reply there. Commit notes are optional; the agent will finalize them.` : 'Start review from your Codex, Claude or Antigravity session so the merge can be handed to the correct agent.';
  const form = $('#merge-form');
  form.elements.title.value = state.merge.draft.title;
  form.elements.description.value = state.merge.draft.description;
  form.elements.instructions.value = '';
  $('#merge-dialog').showModal();
};
$('#merge-form').onsubmit = event => {
  event.preventDefault();
  run(async () => {
    const form = event.target, submit = form.querySelector('.primary'); submit.disabled = true;
    try {
      state = await api('merge', {revision: mergeRevision, keepCommits: Boolean(mergeKeepCommits), commits: mergeCommits, title: form.elements.title.value, description: form.elements.description.value, instructions: form.elements.instructions.value});
      $('#merge-dialog').close(); updateChrome(); notice('Approval saved. The merge request will be sent to the original agent conversation when its queue turn begins.');
    } finally {submit.disabled = false;}
  });
};
document.addEventListener('keydown', event => {if (document.querySelector('dialog[open]') || /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) || event.metaKey || event.ctrlKey || event.altKey) return; if (['summary', 'comments', 'stats', 'demos'].includes(tab) && 'jkv'.includes(event.key.toLowerCase())) return; run(async () => {const files = visibleFiles(), index = files.findIndex(f => f.id === active); if (event.key.toLowerCase() === 'j' && files[index + 1]) await selectFile(files[index + 1].id); if (event.key.toLowerCase() === 'k' && files[index - 1]) await selectFile(files[index - 1].id); if (event.key.toLowerCase() === 'v' && active) await markAndNext(); if (event.key.toLowerCase() === 's') {tab = tab === 'snapshot' ? 'all' : 'snapshot'; await load();}});});
setInterval(() => {if (!state || !(mergeLogRunning || state.job.status === 'running' || state.ranking?.status === 'running' || state.mergeRequest?.status === 'pending' || state.mergeRequest?.status === 'working' || state.handoff?.last?.status === 'running' || state.demos?.recording || state.run?.last?.status === 'running')) return; run(async () => {const version = loadVersion, scope = iteration, nextState = await api('state'); if (version !== loadVersion || scope !== iteration) return; const demos = JSON.stringify(state.demos), runStatus = state.run?.last?.status; state = nextState; updateChrome(); if ($('#run-dialog').open || runStatus !== state.run?.last?.status) renderRun(); if (runStatus === 'running' && state.run?.last?.status !== 'running') notice(runSummary(state.run.last)); if (state.job.status !== 'idle') renderJob(); else if (tab === 'demos' && JSON.stringify(state.demos) !== demos) renderDemos();});}, 1500);
run(loadFeedback);
run(async () => {await load(); if (!state.jevAvailable) notice('Jev is unavailable without JEV_API_KEY in the review server environment. Files use clearly labeled fallback scores.');});

const reviewTimer = new ReviewTime(async body => {
  const response = await fetch('/api/' + scopedPath('review-time', null), {method: 'POST', keepalive: true,
    headers: {'X-Review-Token': token || '', 'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  if (!response.ok) throw new Error('Review timing could not be saved');
  const totals = await response.json();
  if (state) {state.reviewTime = totals; updateReviewTime();}
});
// Merge progress is not review: approval ends the reviewer's part, and agents may watch the page while merging.
function reviewTimePaused() {return Boolean(watchedMerge || ['pending', 'working', 'merged'].includes(state?.mergeRequest?.status) || ['running', 'merged'].includes(state?.job?.status));}
function sampleReviewTime() {reviewTimer.update(document.visibilityState === 'visible', document.hasFocus(), iteration || 'full', reviewTimePaused());}
function reviewInput(event) {if (event.isTrusted) reviewTimer.input();}
// Ignore zero-movement pointer events that browsers synthesize when content scrolls under a still cursor.
window.addEventListener('pointermove', event => {if (event.movementX || event.movementY) reviewInput(event);}, {passive: true});
for (const type of ['pointerdown', 'keydown', 'wheel', 'touchstart']) window.addEventListener(type, reviewInput, {capture: true, passive: true});
function checkpointReviewTime() {sampleReviewTime(); void reviewTimer.flush();}
window.addEventListener('focus', sampleReviewTime);
window.addEventListener('blur', checkpointReviewTime);
document.addEventListener('visibilitychange', checkpointReviewTime);
window.addEventListener('pagehide', () => {reviewTimer.update(false, false, iteration || 'full'); void reviewTimer.flush();});
window.addEventListener('pageshow', sampleReviewTime);
document.addEventListener('freeze', () => {reviewTimer.update(false, false, iteration || 'full'); void reviewTimer.flush();});
document.addEventListener('resume', sampleReviewTime);
setInterval(sampleReviewTime, 1000);
setInterval(checkpointReviewTime, 5000);
sampleReviewTime();
