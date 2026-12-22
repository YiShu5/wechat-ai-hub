import { api, followSessions } from './api.js';
import { icon } from './icons.js';

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const escape = (value) => String(value).replace(/[&<>"']/g, (ch) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[ch]);
const desktop = matchMedia('(min-width: 640px)');
const drafts = new Map();
const outbox = new Map();
const handoffsPending = new Set();
const handoffErrors = new Map();
const state = { tab: 'wechat', selected: null, mobile: 'list', filter: 'all', query: '' };
let sessions = [];
let followingSessions = [];
let detailSession = null;
let missingSession = false;
let sourceMode = '';
let disconnected = false;
let messages = null;
let messageError = false;
let messageRequest = 0;
let reports = null;
let digests = [];
let reportError = false;
let reportRequest = 0;
const listedSession = (id) => sessions.find(chat => chat.username === id) || followingSessions.find(chat => chat.username === id);
const selected = () => listedSession(state.selected) || detailSession;
const viewedTalker = () => state.tab === 'wechat' && (desktop.matches || state.mobile === 'chat') ? state.selected : null;
const activeTalker = () => viewedTalker() && selected()?.username;
const thread = $('#thread');
const input = $('#draft');
const list = $('#conversations');
const pop = $('#tool-popover');
const aiBadge = '<span class="ai-pill"><i></i>AI 跟进中</span>';
const timeFormat = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit' });
const timeLabel = (seconds) => timeFormat.format(new Date(seconds * 1000));
const chatName = (chat) => chat.display_name || chat.username;
const chatRoute = (id) => '#/chat/' + encodeURIComponent(id);
const modeLabel = (mode) => mode === 'send1' ? '发送首句' : '等待对方来信';

function avatar(name, group = false, css = '') {
  const mark = group ? icon('users', 22) : escape(Array.from(name.trim())[0] || '微');
  return `<span class="avatar initials ${css}" aria-hidden="true">${mark}</span>`;
}

$$('[data-icon]').forEach((el) => { el.innerHTML = icon(el.dataset.icon); });
if (!/Mac|iPhone|iPad/.test(navigator.userAgent)) $('#shortcut').textContent = 'Ctrl K';

function renderList() {
  const focusId = list.contains(document.activeElement) ? document.activeElement.dataset.chat : null;
  const collection = state.filter === 'ai' ? followingSessions : sessions;
  const filtered = collection.filter((chat) =>
    (state.filter !== 'unread' || chat.unread_count > 0) &&
    (!state.query || [chatName(chat), chat.username, chat.summary].some((text) => text.toLowerCase().includes(state.query))),
  );
  $('#total').textContent = sourceMode ? sessions.length : '';
  $('#unread-count').textContent = sessions.reduce((n, chat) => n + chat.unread_count, 0) || '';
  $('#managed-count').textContent = sourceMode ? `正在跟进 ${followingSessions.length} 个会话` : '';
  $$('[data-filter]').forEach((btn) => btn.setAttribute('aria-pressed', btn.dataset.filter === state.filter));
  list.innerHTML = filtered.map((chat) => `
    <button type="button" class="conversation" data-chat="${escape(chat.username)}" aria-current="${chat.username === activeTalker()}">
      <span class="avatar-wrap">${avatar(chatName(chat), chat.is_group)}${chat.unread_count ? `<span class="unread-badge" aria-label="${chat.unread_count} 条未读">${chat.unread_count}</span>` : ''}</span>
      <span class="row-content"><span class="row-top"><strong>${escape(chatName(chat))}</strong>${chat.is_group ? icon('users', 14) : ''}<time>${timeLabel(chat.last_timestamp)}</time></span>
        <span class="row-preview">${escape(chat.summary)}</span>
        ${chat.ai_following ? `<span class="row-tags">${aiBadge}</span>` : ''}
      </span>
    </button>`).join('');
  if (!filtered.length) {
    if (!sourceMode) list.innerHTML = `<p class="load-status">${disconnected ? '连接失败，正在重试…' : '正在读取会话…'}</p>`;
    else if (!sessions.length) list.innerHTML = '<div class="empty"><strong>暂无会话</strong></div>';
    else list.innerHTML = `<div class="empty">${icon('inbox', 30)}<strong>${state.query ? '没有找到相关会话' : '暂无符合条件的会话'}</strong><button data-reset>查看全部会话</button></div>`;
  }
  if (focusId) list.querySelector(`[data-chat="${CSS.escape(focusId)}"]`)?.focus({ preventScroll: true });
}

function dateLabel(date) {
  const day = new Date(date);
  const today = day.toDateString() === new Date().toDateString();
  return (today ? '今天 · ' : '') + day.toLocaleDateString('zh-CN', { month: 'long', day: 'numeric' });
}

function bubble(message) {
  if (message.emoji_md5) {
    const w = Math.min(message.emoji_width || 120, 160);
    const h = message.emoji_width && message.emoji_height ? Math.round(w * message.emoji_height / message.emoji_width) : w;
    return `<div class="bubble sticker"><img src="/api/emoji/${escape(message.emoji_md5)}" width="${w}" height="${h}" loading="lazy" alt="${escape(message.content)}" onerror="this.replaceWith(document.createTextNode(this.alt))"></div>`;
  }
  if (message.image_id) {
    // 先按缩略图比例留好位置，图片加载时聊天记录不会跳动。
    const width = message.image_width || 160;
    const height = message.image_height || 160;
    const scale = Math.min(220 / width, 260 / height);
    const src = `/api/image/${escape(message.image_id)}`;
    return `<button type="button" class="bubble photo" data-photo="${src}?full=true" aria-label="查看大图"><img src="${src}" width="${Math.round(width * scale)}" height="${Math.round(height * scale)}" loading="lazy" alt="[图片]" onerror="this.parentElement.disabled = true; this.replaceWith(document.createTextNode(this.alt))"></button>`;
  }
  return `<div class="bubble">${escape(message.content || '[非文本消息]')}</div>`;
}

function receipt(message) {
  if (!message.is_from_me) return '';
  if (message.status === 'proposed') {
    const id = escape(message.ticket_id);
    return `<span class="receipt proposal">AI 草稿，待你确认
      <button type="button" class="approve" data-approve="${id}">同意发送</button>
      <button type="button" data-edit="${id}">改一下</button>
      <button type="button" data-reject="${id}">不发</button></span>`;
  }
  const labels = {
    sending: '提交中', queued: '已排队', taken: '处理中', recorded: '已记录',
    blocked: '已拦截', dry_run: '演练通过', unconfirmed: '发送未确认，请人工核对',
    delivered: '已送达', failed: '提交未确认',
  };
  const retry = message.status === 'failed' ? `<button type="button" data-retry="${escape(message.cid)}">重试</button>` : '';
  return `<span class="receipt">${icon(message.status === 'recorded' ? 'checks' : 'clock', 13)}${labels[message.status]}${retry}</span>`;
}

function renderChat(jump = false) {
  const chat = selected();
  const nearBottom = thread.scrollHeight - thread.clientHeight - thread.scrollTop < 32;
  const oldTop = thread.scrollTop;
  $('#chat-name').textContent = chat ? chatName(chat) : (state.selected ? '会话详情' : (sourceMode ? '暂无会话' : '微信'));
  $('.handoff').hidden = !chat;
  $('#composer').hidden = !chat;
  $('#handoff-feedback').hidden = !chat || !handoffErrors.has(chat.username);
  if (!chat) {
    $('#chat-info').textContent = '';
    thread.innerHTML = '';
    if (messageError) thread.innerHTML = '<p class="load-status">读取会话失败。<button data-reload>重试</button></p>';
    else if (state.selected) thread.innerHTML = `<p class="load-status">${missingSession ? '未找到这个会话。' : '正在读取会话…'}</p>`;
    return;
  }
  const handoffStatus = handoffsPending.has(chat.username) ? '正在更新…' : '';
  const ownership = chat.ai_following ? '<i class="ai-dot"></i> AI 跟进中' : '由我跟进';
  $('#chat-info').innerHTML = `<span>${chat.is_group ? '群聊' : '单聊'}</span><i class="meta-dot"></i><span class="${chat.ai_following ? 'managed-text' : ''}">${handoffStatus || ownership}</span>`;
  $$('[data-mode]').forEach((btn) => {
    btn.setAttribute('aria-pressed', btn.dataset.mode === (chat.handoff_mode || 'manual'));
    btn.disabled = handoffsPending.has(chat.username);
  });
  const local = Array.from(outbox.values()).filter((message) => message.talker === chat.username);
  const timeline = [...(messages || []), ...local];
  let lastDay = '';
  const bubbles = timeline.map((message) => {
    const date = dateLabel(message.timestamp * 1000);
    const separator = date === lastDay ? '' : `<div class="date-line"><span>${escape(date)}</span></div>`;
    lastDay = date;
    const mine = message.is_from_me;
    const proposed = message.status === 'proposed';
    const sender = proposed ? 'AI 草稿' : mine ? '我' : (message.sender_name || message.sender || chatName(chat));
    return `${separator}<article class="message ${mine ? 'outgoing' : 'incoming'}${proposed ? ' proposed' : ''}">
      ${mine ? '<img class="avatar message-avatar" src="./assets/self.jpg" alt="">' : avatar(sender, false, 'message-avatar')}
      <div class="message-body"><div class="message-meta"><span>${escape(sender)}</span><time>${timeLabel(message.timestamp)}</time></div>${bubble(message)}${receipt(message)}</div>
    </article>`;
  }).join('');
  let notice = '';
  if (messageError) notice = '<p class="load-status" role="status">读取消息失败。<button data-reload>重试</button></p>';
  else if (!messages) notice = '<p class="load-status">正在读取消息…</p>';
  else if (!timeline.length) notice = '<div class="empty">暂无消息</div>';
  thread.innerHTML = `<div class="thread-inner">${notice}${bubbles}</div>`;
  thread.scrollTop = jump || nearBottom ? thread.scrollHeight : oldTop;
}

function reportCardHeader(chat, detail) {
  const name = chatName(chat);
  return `<header>${avatar(name, chat.is_group)}<div><b>${escape(name)}</b>${detail}</div><button data-open="${escape(chat.username)}">查看会话 ${icon('right', 13)}</button></header>`;
}

function reportItems(items, emptyLabel, statuses = null) {
  const labels = { recorded: '已回库', cancelled: '已取消', queued: '待确认' };
  const rows = items.map((text, index) => {
    const label = statuses ? `<span class="reply-state">${labels[statuses[index]] || '已提交工单'}</span>` : '';
    return `<li>${label}${escape(text)}</li>`;
  });
  return rows.length ? `<ul>${rows.join('')}</ul>` : emptyLabel;
}

function completedReport(report) {
  const chat = listedSession(report.talker) || { username: report.talker, is_group: report.talker.endsWith('@chatroom') };
  const date = new Date(report.ended_at * 1000).toLocaleString('zh-CN', {
    year: 'numeric', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
  const pending = report.replies.length - report.confirmed_count - report.cancelled_count;
  return `<article class="report-card">
    ${reportCardHeader(chat, `<time>${escape(date)}</time>`)}
    <dl>
      <div class="report-line decision"><dt>等您定的事</dt><dd>${reportItems(report.decisions, '没有待决定事项。')}</dd></div>
      <div class="report-line"><dt>回了什么</dt><dd>${reportItems(report.replies, '没有回复入队。', report.reply_statuses || [])}</dd></div>
      <div class="report-line"><dt>效果</dt><dd>${escape(report.reason)}<br>收到 ${escape(report.incoming_count)} 条来信。AI 提交 ${report.replies.length} 条回复工单，其中已回库确认 ${escape(report.confirmed_count)} 条，已取消 ${escape(report.cancelled_count)} 条，待确认 ${pending} 条。</dd></div>
    </dl>
  </article>`;
}

// 日报只用三种 Markdown：## 小标题、- 列表、普通段落。其余按纯文本显示。
function digestBody(markdown) {
  const html = [];
  let list = [];
  const flush = () => { if (list.length) html.push(`<ul>${list.join('')}</ul>`); list = []; };
  for (const raw of markdown.split('\n')) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith('- ')) { list.push(`<li>${escape(line.slice(2))}</li>`); continue; }
    flush();
    html.push(line.startsWith('#') ? `<h4>${escape(line.replace(/^#+\s*/, ''))}</h4>` : `<p>${escape(line)}</p>`);
  }
  flush();
  return html.join('');
}

function digestCard(digest, index) {
  const chat = listedSession(digest.talker) || { username: digest.talker, is_group: digest.talker.endsWith('@chatroom') };
  return `<article class="report-card digest-card">
    ${reportCardHeader(chat, `<time>${escape(digest.day)}</time>`)}
    <details${index ? '' : ' open'}><summary>展开日报</summary><div class="digest-body">${digestBody(digest.content)}</div></details>
  </article>`;
}

function renderReports() {
  const active = followingSessions.map((chat) => `<article class="report-card">
    ${reportCardHeader(chat, `<span class="account-tag">${modeLabel(chat.handoff_mode)}</span>`)}
    </article>`).join('');
  let notice = '';
  if (reportError) notice = '<p class="load-status" role="status">读取战报失败。<button data-reload-reports>重试</button></p>';
  else if (reports === null) notice = '<p class="load-status">正在读取交班战报…</p>';
  else if (!reports.length) notice = '<p class="empty">还没有交班战报</p>';
  $('#reports .report-feed').innerHTML = `
    ${active ? `<h3>正在跟进</h3>${active}` : ''}
    ${digests.length ? `<h3>群聊日报</h3>${digests.map(digestCard).join('')}` : ''}
    <h3>交班战报</h3>${notice}${(reports || []).map(completedReport).join('')}`;
}

function syncView(jump = false) {
  const workspace = $('#workspace');
  workspace.dataset.tab = state.tab;
  workspace.dataset.mobile = state.mobile;
  document.body.classList.toggle('mobile-chat', state.tab === 'wechat' && state.mobile === 'chat');
  const reporting = state.tab === 'agent';
  $$('nav [data-tab]').forEach((btn) => btn.setAttribute('aria-pressed', btn.dataset.tab === state.tab));
  $('#chat').hidden = reporting;
  $('#reports').hidden = !reporting;
  $('#agent-summary').setAttribute('aria-pressed', reporting);
  $('#connection').textContent = disconnected ? '连接中断，正在重试' : ({ live: '本地微信', mock: '模拟数据' }[sourceMode] || '正在连接');
  renderList();
  if (reporting) renderReports();
  else renderChat(jump);
}

function closeTools() {
  pop.hidden = true;
  $$('[data-pop]').forEach((b) => b.setAttribute('aria-expanded', false));
}

function syncInput() {
  if (state.selected) drafts.set(state.selected, input.value);
  $('#send').disabled = !state.selected || !input.value.trim();
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 98) + 'px';
}

function applyRoute() {
  const [, page, id] = location.hash.split('/');
  let next = state.selected ?? sessions[0]?.username ?? null;
  if (page === 'chat') {
    // 即使目标已滚出最近会话列表，也保留收件人和草稿，等用户明确选择下一项。
    try { next = decodeURIComponent(id || '') || null; } catch { next = null; }
  }
  const changed = next !== state.selected;
  state.tab = page === 'agent' ? 'agent' : 'wechat';
  state.mobile = page === 'chat' ? 'chat' : 'list';
  if (changed) {
    state.selected = next;
    detailSession = null;
    missingSession = false;
    messages = null;
    messageError = false;
    input.value = drafts.get(state.selected) || '';
    closeTools();
    syncInput();
  }
  syncView(changed);
}

async function loadMessages() {
  const talker = viewedTalker();
  if (!talker) return;
  const request = ++messageRequest;
  const isCurrent = () => request === messageRequest && talker === viewedTalker();
  try {
    if (!listedSession(talker)) {
      const detail = await api(`sessions?talker=${encodeURIComponent(talker)}`);
      if (!isCurrent()) return;
      detailSession = detail.sessions.find(chat => chat.username === talker) || null;
      missingSession = !detailSession;
      messageError = false;
      reconcileHandoffErrors();
      renderChat();
      if (missingSession) return;
    }
    const snapshot = await api(`messages?talker=${encodeURIComponent(talker)}`);
    if (!isCurrent()) return;
    messages = snapshot.messages;
    for (const message of messages) {
      if (message.cid) outbox.delete(message.cid);
    }
    // 已受理但已滚出最近消息窗口的工单也应服从本次快照。
    for (const [cid, local] of outbox) {
      if (local.talker === talker && local.acceptedVersion <= snapshot.version) outbox.delete(cid);
    }
    messageError = false;
    renderChat();
  } catch (error) {
    if (!isCurrent()) return;
    messageError = true;
    renderChat();
    throw error;
  }
}

async function loadView() {
  if (state.tab !== 'agent') return loadMessages();
  const request = ++reportRequest;
  try {
    const [snapshot, daily] = await Promise.all([api('agent/reports'), api('digests')]);
    if (request !== reportRequest || state.tab !== 'agent') return;
    reports = snapshot.reports;
    digests = daily.digests;
    reportError = false;
  } catch (error) {
    if (request !== reportRequest || state.tab !== 'agent') return;
    reportError = true;
    throw error;
  } finally {
    if (request === reportRequest && state.tab === 'agent') renderReports();
  }
}

function openRoute() {
  closeTools();
  applyRoute();
  loadView().catch(() => {}); // 当前页提供重试操作。
}

function navigate(route) {
  if (location.hash === route) openRoute();
  else location.hash = route;
}

window.addEventListener('hashchange', openRoute);
desktop.addEventListener('change', openRoute);
$$('nav [data-tab]').forEach((btn) => btn.addEventListener('click', () => navigate(`#/${btn.dataset.tab}`)));
$('.back').addEventListener('click', () => navigate('#/wechat'));
$('#agent-summary').addEventListener('click', () => navigate('#/agent'));
$('#reports').addEventListener('click', (event) => {
  if (event.target.closest('[data-reload-reports]')) loadView().catch(() => {});
  const button = event.target.closest('[data-open]');
  if (button) navigate(chatRoute(button.dataset.open));
});
list.addEventListener('click', (event) => {
  const button = event.target.closest('[data-chat]');
  if (button) navigate(chatRoute(button.dataset.chat));
  if (event.target.closest('[data-reset]')) {
    state.query = '';
    state.filter = 'all';
    $('#search').value = '';
    renderList();
  }
});
$$('[data-filter]').forEach((btn) => btn.addEventListener('click', () => { state.filter = btn.dataset.filter; renderList(); }));
$('#search').addEventListener('input', (event) => { state.query = event.target.value.trim().toLowerCase(); renderList(); });
document.addEventListener('keydown', (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    if (!desktop.matches && (state.mobile === 'chat' || state.tab === 'agent')) {
      navigate('#/wechat');
      requestAnimationFrame(() => $('#search').focus());
    } else $('#search').focus();
  }
  if (event.key === 'Escape') closeTools();
});
$$('[data-mode]').forEach((btn) => btn.addEventListener('click', async () => {
  const talker = activeTalker();
  if (!talker || handoffsPending.has(talker)) return;
  const mode = btn.dataset.mode;
  handoffsPending.add(talker);
  handoffErrors.delete(talker);
  renderChat();
  try {
    await api('handoff', { talker, mode });
    // 跟进状态和列表徽标一起从长轮询触发的会话快照更新。
  } catch {
    handoffErrors.set(talker, mode);
    reconcileHandoffErrors();
  } finally {
    handoffsPending.delete(talker);
    if (talker === activeTalker()) renderChat();
  }
}));

async function submitMessage(message) {
  message.status = 'sending';
  renderChat(true);
  const { talker, content, cid } = message;
  try {
    const { ticket, version } = await api('send', { talker, content, cid });
    Object.assign(message, ticket, { acceptedVersion: version });
  } catch {
    message.status = 'failed';
  }
  if (talker === activeTalker()) renderChat();
}

input.addEventListener('input', syncInput);
input.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    $('#composer').requestSubmit();
  }
});
$('#composer').addEventListener('submit', (event) => {
  event.preventDefault();
  const content = input.value.trim();
  if (!activeTalker() || !content) return;
  const message = {
    talker: state.selected, content, cid: crypto.randomUUID(),
    timestamp: Math.floor(Date.now() / 1000), is_from_me: true,
  };
  outbox.set(message.cid, message);
  submitMessage(message);
  input.value = '';
  syncInput();
  closeTools();
  input.focus({ preventScroll: true });
});
thread.addEventListener('click', (event) => {
  if (event.target.closest('[data-reload]')) loadMessages().catch(() => {});
  const button = event.target.closest('[data-retry]');
  const message = button && outbox.get(button.dataset.retry);
  if (message?.status === 'failed' && message.talker === activeTalker()) submitMessage(message);
  const decision = event.target.closest('[data-approve], [data-reject], [data-edit]');
  if (decision) decideDraft(decision);
  const photo = event.target.closest('[data-photo]');
  if (photo) openPhoto(photo.dataset.photo);
});

// 大图：点任意处或按 Esc 关闭。没有原图时服务端会给缩略图，这里说明原因。
const viewer = $('#photo-viewer');
async function openPhoto(src) {
  const image = viewer.querySelector('img');
  const note = viewer.querySelector('p');
  image.hidden = true;
  note.textContent = '正在打开…';
  viewer.dataset.src = src;
  viewer.showModal();
  let url;
  try {
    const response = await fetch(src);
    if (!response.ok) throw new Error(response.status);
    url = URL.createObjectURL(await response.blob());
    if (!viewer.open || viewer.dataset.src !== src) { URL.revokeObjectURL(url); return; }
    if (image.src) URL.revokeObjectURL(image.src);
    image.src = url;
    image.hidden = false;
    note.textContent = response.headers.get('X-Image-Exact') === '1' ? '' : '本机没有可用的原图，这是缩略图。在微信里点开一次原图后再看。';
  } catch {
    if (viewer.dataset.src === src) note.textContent = '图片打不开，请稍后再试。';
  }
}
viewer.addEventListener('click', () => viewer.close());

// 主人对 AI 草稿的决定。「同意发送」后才生成代发工单；「改一下」丢弃草稿并放进输入框由主人自己发。
async function decideDraft(button) {
  const { approve, reject, edit } = button.dataset;
  const ticketId = Number(approve || reject || edit);
  const draft = (messages || []).find((message) => message.ticket_id === ticketId);
  button.closest('.proposal').querySelectorAll('button').forEach((btn) => { btn.disabled = true; });
  try {
    await api(approve ? 'draft/approve' : 'draft/reject', { ticket_id: ticketId });
    if (edit && draft) {
      input.value = draft.content;
      syncInput();
      input.focus();
    }
  } catch {
    button.textContent = '操作失败，点此重试';
    button.disabled = false;
  }
  loadMessages().catch(() => {});
}

const choices = { emoji: ['😊', '👍', '🌿', '🙌', '❤️', '👌', '🎉', '☕'], quick: ['好的，收到。', '我确认一下，稍后回复你。', '辛苦啦，谢谢！'] };
$$('[data-pop]').forEach((btn) => btn.addEventListener('click', () => {
  const kind = btn.dataset.pop;
  const reopen = pop.hidden || pop.dataset.kind !== kind;
  closeTools();
  if (!reopen) return;
  pop.dataset.kind = kind;
  pop.innerHTML = choices[kind].map((value) => `<button type="button" data-insert="${escape(value)}">${escape(value)}</button>`).join('');
  pop.hidden = false;
  btn.setAttribute('aria-expanded', true);
}));
pop.addEventListener('click', (event) => {
  const option = event.target.closest('[data-insert]');
  if (!option) return;
  input.setRangeText(option.dataset.insert, input.selectionStart, input.selectionEnd, 'end');
  syncInput(); closeTools(); input.focus();
});
document.addEventListener('click', (event) => {
  if (!pop.hidden && !event.target.closest('#tool-popover,[data-pop]')) closeTools();
});

function reconcileHandoffErrors() {
  for (const [id, mode] of handoffErrors) {
    const chat = listedSession(id) || (detailSession?.username === id ? detailSession : null);
    if (chat && mode === (chat.handoff_mode || 'manual')) handoffErrors.delete(id);
  }
}

applyRoute();
followSessions(async (snapshot) => {
  sessions = snapshot.sessions;
  followingSessions = snapshot.following_sessions;
  if (listedSession(state.selected)) detailSession = null;
  reconcileHandoffErrors();
  sourceMode = snapshot.mode;
  disconnected = false;
  applyRoute();
  await loadView();
}, () => {
  disconnected = true;
  syncView();
});
if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('./sw.js').catch((error) => console.warn('离线缓存暂时不可用', error));
}
