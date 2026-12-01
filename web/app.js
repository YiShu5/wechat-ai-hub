import { conversations, markRead, sendMessage, setManaged, subscribe } from './mock.js';
import { icon } from './icons.js';

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const escape = (value) => String(value).replace(/[&<>"']/g, (ch) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
})[ch]);
const desktop = matchMedia('(min-width: 640px)');
const drafts = new Map();
const state = { tab: 'wechat', selected: 'lin', mobile: 'list', filter: 'all', account: '', query: '' };
const selected = () => conversations.find((chat) => chat.id === state.selected);
const scopedChats = () => conversations.filter((chat) => !state.account || chat.account === state.account);
const thread = $('#thread');
const input = $('#draft');
const list = $('#conversations');
const pop = $('#tool-popover');
const inlineBadge = (chat) => `<span class="account-tag ${chat.account === '生活号' ? 'personal' : ''}">${escape(chat.account)}</span>`;
const aiBadge = '<span class="ai-pill"><i></i>AI 跟进中</span>';
const avatar = (src, css = '') => `<img class="avatar ${css}" src="${escape(src)}" alt="">`;
const preview = (chat) => {
  const last = chat.messages.at(-1);
  return last?.text || (last?.image ? '[图片]' : '');
};

$$('[data-icon]').forEach((el) => { el.innerHTML = icon(el.dataset.icon); });
const accounts = [...new Set(conversations.map((chat) => chat.account))];
$('#accounts').innerHTML = '<option value="">全部账号</option>' + accounts.map((name) => `<option>${escape(name)}</option>`).join('');
if (!/Mac|iPhone|iPad/.test(navigator.userAgent)) $('#shortcut').textContent = 'Ctrl K';

function renderList() {
  const focusId = list.contains(document.activeElement) ? document.activeElement.dataset.chat : null;
  const scoped = scopedChats();
  const filtered = scoped.filter((chat) =>
    (state.filter !== 'unread' || chat.unread > 0) &&
    (state.filter !== 'ai' || chat.managed) &&
    (!state.query || [chat.name, chat.account, chat.detail, preview(chat)].some((text) => text.toLowerCase().includes(state.query))),
  );
  $('#total').textContent = scoped.length;
  $('#unread-count').textContent = scoped.reduce((n, chat) => n + chat.unread, 0) || '';
  $('#managed-count').textContent = `正在跟进 ${scoped.filter((chat) => chat.managed).length} 个会话`;
  $$('[data-filter]').forEach((btn) => btn.setAttribute('aria-pressed', btn.dataset.filter === state.filter));
  list.innerHTML = filtered.map((chat) => `
    <button type="button" class="conversation" data-chat="${escape(chat.id)}" aria-current="${state.tab === 'wechat' && chat.id === state.selected && (desktop.matches || state.mobile === 'chat')}">
      <span class="avatar-wrap">${avatar(chat.avatar)}${chat.unread ? `<span class="unread-badge" aria-label="${chat.unread} 条未读">${chat.unread}</span>` : ''}</span>
      <span class="row-content"><span class="row-top"><strong>${escape(chat.name)}</strong>${chat.group ? icon('users', 14) : ''}<time>${escape(chat.time)}</time></span>
        <span class="row-preview">${escape(preview(chat))}</span>
        <span class="row-tags">${inlineBadge(chat)}${chat.managed ? aiBadge : ''}</span>
      </span>
    </button>`).join('') || `<div class="empty">${icon('inbox', 30)}<strong>${state.query ? '没有找到相关会话' : '暂无符合条件的会话'}</strong><button data-reset>查看全部会话</button></div>`;
  if (focusId) list.querySelector(`[data-chat="${CSS.escape(focusId)}"]`)?.focus({ preventScroll: true });
}

function dateLabel(date) {
  const day = new Date(date);
  const today = day.toDateString() === new Date().toDateString();
  return (today ? '今天 · ' : '') + day.toLocaleDateString('zh-CN', { month: 'long', day: 'numeric' });
}

function renderChat(jump = false) {
  const chat = selected();
  const nearBottom = thread.scrollHeight - thread.clientHeight - thread.scrollTop < 32;
  const oldTop = thread.scrollTop;
  $('#chat-name').textContent = chat.name;
  $('#chat-account').innerHTML = inlineBadge(chat);
  $('#chat-info').innerHTML = `<span>${escape(chat.detail)}</span><i class="meta-dot"></i><span class="${chat.managed ? 'managed-text' : ''}">${chat.managed ? '<i class="ai-dot"></i> AI 跟进中' : '由我跟进'}</span>`;
  $$('[data-managed]').forEach((btn) => btn.setAttribute('aria-pressed', String(chat.managed) === btn.dataset.managed));
  let lastDay = '';
  const messages = chat.messages.map((message) => {
    const date = dateLabel(message.sentAt || Date.now());
    const separator = date === lastDay ? '' : `<div class="date-line"><span>${escape(date)}</span></div>`;
    lastDay = date;
    const mine = message.side === 'out';
    const isPhoto = Boolean(message.image);
    const verified = message.status === 'verified';
    const receipt = mine ? `<span class="receipt" title="本地模拟回执">${icon(verified ? 'checks' : 'clock', 13)}${verified ? '已核实' : '发送中'}<span class="mobile-receipt"> · 模拟回执</span></span>` : '';
    const bubble = isPhoto ? `
      <button type="button" class="photo-message" data-photo="${escape(message.id)}" aria-label="查看${escape(message.imageAlt)}">
        <img src="${escape(message.image)}" alt="${escape(message.imageAlt)}" width="1100" height="660">
        <span class="photo-caption">${icon('photo', 14)}${escape(message.imageName || '图片')}${icon('expand', 13)}</span>
      </button>` : `<div class="bubble">${escape(message.text)}</div>`;
    return `${separator}<article class="message ${mine ? 'outgoing' : 'incoming'}">
      ${avatar(mine ? './assets/self.jpg' : chat.avatar, 'message-avatar')}
      <div class="message-body"><div class="message-meta"><span>${mine ? '我' : escape(chat.name)}</span><time>${escape(message.time)}</time></div>${bubble}${receipt}</div>
    </article>`;
  }).join('');
  thread.innerHTML = `<div class="thread-inner">${messages}</div>`;
  if (jump || nearBottom) thread.scrollTop = thread.scrollHeight;
  else thread.scrollTop = oldTop;
}

function renderReports() {
  const reports = scopedChats().filter((chat) => chat.report);
  $('#reports').innerHTML = `<header class="report-heading"><span class="agent-icon">${icon('spark', 22)}</span><div><h2>交班汇报</h2><p>${escape(dateLabel(Date.now()))} · ${reports.length} 份汇报</p></div></header>
    <div class="report-feed">${reports.map((chat) => `<article class="report-card">
      <header>${avatar(chat.avatar)}<div><b>${escape(chat.name)}</b>${inlineBadge(chat)}</div><button data-open="${escape(chat.id)}">查看会话 ${icon('right', 13)}</button></header>
      <dl>${[['decision', '等您定的事', 'clipboard'], ['reply', '回了什么', 'reply'], ['effect', '效果', 'chart']].map(([key, title, glyph]) => `<div class="report-line ${key}"><dt>${icon(glyph, 16)}${title}</dt><dd>${escape(chat.report[key])}</dd></div>`).join('')}</dl>
    </article>`).join('') || '<div class="empty"><strong>这个账号暂无交班汇报</strong><button data-accounts-reset>查看全部账号</button></div>'}</div>`;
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
  renderList();
  if (reporting) renderReports();
  else renderChat(jump);
}

function closeTools() {
  pop.hidden = true;
  $$('[data-pop]').forEach((b) => b.setAttribute('aria-expanded', false));
}

function syncInput() {
  drafts.set(state.selected, input.value);
  $('#send').disabled = !input.value.trim();
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 98) + 'px';
}

function applyRoute() {
  const [, page, id] = location.hash.split('/');
  const target = page === 'chat' && conversations.find((chat) => chat.id === id);
  state.tab = page === 'agent' ? 'agent' : 'wechat';
  state.mobile = target ? 'chat' : 'list';
  if (target) {
    state.selected = target.id;
    if (state.account && state.account !== target.account) updateAccount(target.account);
  }
  closeTools();
  input.value = drafts.get(state.selected) || '';
  syncView(true);
  syncInput();
  if (state.tab === 'wechat' && (desktop.matches || target)) markRead(state.selected);
}

function navigate(route) {
  if (location.hash === route) applyRoute();
  else location.hash = route;
}

window.addEventListener('hashchange', applyRoute);
desktop.addEventListener('change', applyRoute);
subscribe(() => syncView());
$$('nav [data-tab]').forEach((btn) => btn.addEventListener('click', () => navigate(`#/${btn.dataset.tab}`)));
$('.back').addEventListener('click', () => navigate('#/wechat'));
$('#agent-summary').addEventListener('click', () => navigate('#/agent'));
$('#reports').addEventListener('click', (event) => {
  if (event.target.closest('[data-accounts-reset]')) {
    updateAccount('');
    syncView();
    return;
  }
  const button = event.target.closest('[data-open]');
  if (button) navigate(`#/chat/${button.dataset.open}`);
});
list.addEventListener('click', (event) => {
  const button = event.target.closest('[data-chat]');
  if (button) navigate(`#/chat/${button.dataset.chat}`);
  if (event.target.closest('[data-reset]')) {
    updateAccount('');
    state.query = '';
    state.filter = 'all';
    $('#search').value = '';
    syncView();
  }
});
$$('[data-filter]').forEach((btn) => btn.addEventListener('click', () => { state.filter = btn.dataset.filter; renderList(); }));
function updateAccount(account) {
  state.account = account;
  $('#accounts').value = account;
  $('#account-label').textContent = account || '全部账号';
}
$('#accounts').addEventListener('change', (event) => {
  updateAccount(event.target.value);
  const candidates = scopedChats();
  if (!candidates.includes(selected())) {
    state.selected = candidates[0].id;
    if (location.hash.startsWith('#/chat/')) history.replaceState(null, '', `#/chat/${state.selected}`);
  }
  applyRoute();
});
$('#search').addEventListener('input', (event) => { state.query = event.target.value.trim().toLowerCase(); renderList(); });
document.addEventListener('keydown', (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k' && !$('#viewer').open) {
    event.preventDefault();
    if (!desktop.matches && (state.mobile === 'chat' || state.tab === 'agent')) {
      navigate('#/wechat');
      requestAnimationFrame(() => $('#search').focus());
    } else $('#search').focus();
  }
  if (event.key === 'Escape') closeTools();
});
$$('[data-managed]').forEach((btn) => btn.addEventListener('click', () => setManaged(state.selected, btn.dataset.managed === 'true')));

input.addEventListener('input', syncInput);
input.addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    $('#composer').requestSubmit();
  }
});
$('#composer').addEventListener('submit', (event) => {
  event.preventDefault();
  if (!input.value.trim()) return;
  sendMessage(state.selected, input.value);
  input.value = '';
  syncInput();
  closeTools();
  thread.scrollTop = thread.scrollHeight;
  input.focus({ preventScroll: true });
});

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

const viewer = $('#viewer');
thread.addEventListener('click', (event) => {
  const button = event.target.closest('[data-photo]');
  if (!button) return;
  const photo = selected().messages.find((message) => message.id === button.dataset.photo);
  $('#full-photo').src = photo.image;
  $('#full-photo').alt = photo.imageAlt;
  $('#photo-caption').textContent = photo.imageAlt;
  viewer.showModal();
});
$('.viewer-close').addEventListener('click', () => viewer.close());
viewer.addEventListener('click', (event) => { if (event.target === viewer) viewer.close(); });
applyRoute();
if ('serviceWorker' in navigator && window.isSecureContext) {
  navigator.serviceWorker.register('./sw.js').catch((error) => console.warn('离线缓存暂时不可用', error));
}
