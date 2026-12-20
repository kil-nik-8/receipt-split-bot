(() => {
'use strict';

const tg = window.Telegram?.WebApp;
const launchParam = new URLSearchParams(location.search).get('launch') || tg?.initDataUnsafe?.start_param || '';
const root = document.getElementById('collector-mini');
const stage = root.querySelector('#collector-screen');
const statusEl = root.querySelector('#collector-status');

let sessionToken = null;
let meUser = null;
let botUsername = '';
let rooms = [];
let orphanDrafts = [];
let roomState = null; // { room, myMemberId, members, bills, settlements, balances }
let memberMap = new Map();
let stack = [];
let busy = false;
let devMode = false;
let picker = null;
const DEV_USERS = [
  {id: 1001, name: 'Артём'},
  {id: 1002, name: 'Борис'},
  {id: 1003, name: 'Вика'},
];
const DEV_FRAMES = [
  ['iphone', 'iPhone 390×844'],
  ['tg', 'TG Mac 390×680'],
  ['small', 'Узкий 360×740'],
  ['full', 'Full'],
];
let devFrame = (() => {
  try { return localStorage.getItem('collector_dev_frame') || 'iphone'; } catch { return 'iphone'; }
})();
let polling = null;
let lastRefresh = 0;
let roomStream = null;
let streamRoomId = null;
let streamSyncTimer = null;
let claimSeq = 0;
const pendingClaims = new Map(); // `${billId}:${itemId}:${memberId}` -> {seq, billId, itemId, memberId, weight}

let appearance = (() => {
  try {
    const saved = localStorage.getItem('collector_theme');
    if (saved === 'dark' || saved === 'light') return saved;
  } catch {}
  return tg?.colorScheme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
})();

const route = () => stack.at(-1);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
const money = v => (v / 100).toLocaleString('ru-RU', {
  minimumFractionDigits: v % 100 ? 2 : 0, maximumFractionDigits: 2,
}) + '\u00a0₽';
const fieldAmount = n => n == null ? '' : (n / 100).toFixed(n % 100 ? 2 : 0).replace('.', ',');
const sum = arr => arr.reduce((a, b) => a + b, 0);

function parseRubles(value, {allowZero = false, allowNegative = false} = {}) {
  const s = String(value ?? '').trim().replace(/[\u00a0\u202f]/g, ' ').replace(/₽/g, '').trim();
  if (!s) return null;
  const match = /^(-)?(\d{1,8}|\d{1,3}(?: \d{3}){1,2})(?:[,.](\d{1,2}))?$/.exec(s);
  if (!match) return null;
  if (match[1] && !allowNegative) return null;
  const rub = match[2].replace(/ /g, '');
  if (rub.length > 8) return null;
  const kop = Number(rub) * 100 + Number((match[3] || '').padEnd(2, '0'));
  if (!allowZero && kop === 0) return null;
  return match[1] ? -kop : kop;
}

function splitWeightedLocal(amount, weights) {
  const entries = Object.entries(weights)
    .map(([k, w]) => [Number(k), Math.max(0, Math.floor(Number(w) || 0))])
    .filter(([, w]) => w > 0)
    .sort((a, b) => a[0] - b[0]);
  if (!entries.length || !amount) return {};
  const sign = amount < 0 ? -1 : 1;
  const abs = Math.abs(amount);
  const totalW = entries.reduce((acc, [, w]) => acc + w, 0);
  const out = {};
  const rems = [];
  let assigned = 0;
  for (const [id, w] of entries) {
    const num = abs * w;
    const base = Math.floor(num / totalW);
    out[id] = base;
    assigned += base;
    rems.push({id, rem: num % totalW});
  }
  rems.sort((a, b) => b.rem - a.rem || a.id - b.id);
  for (let i = 0; i < abs - assigned; i++) out[rems[i].id] += 1;
  for (const k of Object.keys(out)) out[k] *= sign;
  return out;
}

function formatDate(ts) {
  const d = new Date(ts * 1000), now = new Date(), y = new Date();
  y.setDate(now.getDate() - 1);
  if (d.toDateString() === now.toDateString()) return 'Сегодня';
  if (d.toDateString() === y.toDateString()) return 'Вчера';
  return d.toLocaleDateString('ru-RU', {day:'numeric', month:'short', year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric'});
}

function member(id) {
  return memberMap.get(Number(id)) || {id: Number(id), name: 'Участник', isGuest: false, sbp: {phone:'', bank:'', note:''}};
}
const memberName = id => member(id).name;
const memberLabel = id => {
  const m = member(id);
  if (roomState && m.id === roomState.myMemberId) return m.name + ' (вы)';
  return m.isGuest ? m.name + ' (гость)' : m.name;
};
const memberShort = id => (roomState && Number(id) === roomState.myMemberId) ? 'Вы' : memberName(id);
const orderedMembers = () => {
  if (!roomState) return [];
  const meId = roomState.myMemberId;
  return [...roomState.members].sort((a, b) => (a.id === meId ? -1 : b.id === meId ? 1 : a.id - b.id));
};
const billById = id => roomState?.bills.find(b => b.id === id) || orphanDrafts.find(b => b.id === id) || null;

// ── UI primitives ────────────────────────────────────────────────────────
const icon = (id, size = 20) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><use href="#ci-${id}"/></svg>`;
function avatar(id, customName) {
  const text = (customName ?? memberName(id)).trim();
  const initials = text.split(/\s+/).slice(0, 2).map(w => [...w][0] || '').join('').toUpperCase() || '?';
  return `<span class="avatar a${Math.abs(Number(id) || 0) % 5}" aria-hidden="true">${esc(initials)}</span>`;
}
const disc = (id, color = '', size = 22) => `<span class="disc ${color}">${icon(id, size)}</span>`;
const chevron = `<span class="arrow">${icon('ChevronRight', 16)}</span>`;
const btn = (cmd, content, cls = '', attrs = '') => `<button type="button" class="${cls}" data-act="${esc(cmd)}" ${attrs}>${content}</button>`;
const circle = (cmd, ic, label) => btn(cmd, icon(ic), 'iconbtn', `aria-label="${esc(label)}"`);
const amountSpan = n => `<span class="money amount">${n == null ? '—' : money(n)}</span>`;
const nameLine = (title, sub = '') => `<span class="vbox grow"><span class="rowname">${esc(title)}</span>${sub ? `<small>${sub}</small>` : ''}</span>`;
function row(leading, title, sub, tail, act = '', attrs = '') {
  const content = leading + `<span class="rowbody">${nameLine(title, sub)}${tail}</span>`;
  return act ? btn(act, content, 'row', attrs) : `<div class="row">${content}</div>`;
}
const heading = (title, link = '', act = '') => `<div class="heading"><h2>${esc(title)}</h2>${link ? btn(act, link) : ''}</div>`;
const section = (content, extra = '') => `<div class="sheet ${extra}">${content}</div>`;
const check = on => `<span class="check ${on ? 'on' : ''}">${on ? icon('Check', 16) : ''}</span>`;
const action = (act, title, ic = '', cls = 'primary') => btn(act, (ic ? icon(ic) : '') + esc(title), 'action ' + cls);
const goBtn = (...args) => `<div class="actions">${action(...args)}</div>`;
const segments = (key, choices, selected) => `<div class="segments">${choices.map((v, i) => btn(key + ':' + i, esc(v), '', `aria-pressed="${selected === i}"`)).join('')}</div>`;
const info = str => `<div class="notice section">${esc(str)}</div>`;
const empty = str => `<div class="empty">${esc(str)}</div>`;
const errorBox = '<div class="err" role="alert"></div>';

const logo = '';

const navItems = [['home','House','Главная'],['balance','Wallet','Баланс'],['history','History','История']];

// ── State & Networking ───────────────────────────────────────────────────
class ApiErr extends Error {
  constructor(code, message) { super(message); this.code = code; }
}

function recomputeLocalBill(b) {
  if (!b || b.splitMode !== 'items') return;
  const paid = b.items.filter(i => i.amount > 0);
  let unclaimed = 0, unclaimedAmt = 0;
  const localShares = {};
  for (const it of paid) {
    if (!it.claims.length) { unclaimed++; unclaimedAmt += it.amount; continue; }
    const parts = splitWeightedLocal(it.amount, Object.fromEntries(it.claims.map(c => [c.memberId, c.weight])));
    for (const [m, v] of Object.entries(parts)) localShares[m] = (localShares[m] || 0) + v;
  }
  b.unclaimedCount = unclaimed;
  b.unclaimedAmount = unclaimedAmt;
  b.shares = localShares;
}

function overlayPendingClaims(b) {
  if (!b || !pendingClaims.size) return;
  let touched = false;
  for (const entry of pendingClaims.values()) {
    if (entry.billId !== b.id) continue;
    const item = b.items.find(i => i.id === entry.itemId);
    if (!item || item.amount <= 0) continue;
    const idx = item.claims.findIndex(c => c.memberId === entry.memberId);
    if (entry.weight <= 0) {
      if (idx >= 0) item.claims.splice(idx, 1);
    } else if (idx >= 0) {
      item.claims[idx].weight = entry.weight;
    } else {
      item.claims.push({memberId: entry.memberId, weight: entry.weight});
    }
    touched = true;
  }
  if (touched) recomputeLocalBill(b);
}

function applyRoomState(data) {
  if (data.rooms) rooms = data.rooms;
  if (data.orphanDrafts) orphanDrafts = data.orphanDrafts;
  if (data.room && data.members) {
    roomState = {
      room: data.room,
      myMemberId: data.myMemberId,
      members: data.members,
      bills: data.bills || [],
      settlements: data.settlements || [],
      balances: data.balances || {net: {}, debts: [], simplified: true, pendingSettlements: []},
    };
    roomState.bills.forEach(overlayPendingClaims);
    memberMap = new Map(roomState.members.map(m => [m.id, m]));
    connectStream(data.room.id);
    // Keep rooms list summary in sync
    const idx = rooms.findIndex(r => r.id === data.room.id);
    const myNet = Number(roomState.balances.net[String(roomState.myMemberId)] || 0);
    const summary = {
      id: data.room.id,
      title: data.room.title,
      inviteCode: data.room.inviteCode,
      simplifyDebts: data.room.simplifyDebts,
      linkedChatId: data.room.linkedChatId,
      memberCount: roomState.members.length,
      draftCount: roomState.bills.filter(b => b.status === 'draft').length,
      myMemberId: roomState.myMemberId,
      myNet,
    };
    if (idx >= 0) rooms[idx] = summary; else rooms.unshift(summary);
  } else if (data.bill && roomState && data.bill.roomId === roomState.room.id) {
    overlayPendingClaims(data.bill);
    const i = roomState.bills.findIndex(b => b.id === data.bill.id);
    if (i >= 0) roomState.bills[i] = data.bill; else roomState.bills.unshift(data.bill);
    if (data.balances) roomState.balances = data.balances;
  } else if (data.bill && data.bill.roomId == null) {
    const i = orphanDrafts.findIndex(b => b.id === data.bill.id);
    if (i >= 0) orphanDrafts[i] = data.bill; else orphanDrafts.unshift(data.bill);
  }
}

async function apiFetch(path, {method = 'GET', body = null, rawBody = null, contentType = null, headers = {}, signal = null, timeout = 30000} = {}) {
  const ctrl = signal ? null : new AbortController();
  const timer = setTimeout(() => ctrl?.abort(), timeout);
  try {
    const reqHeaders = {...headers};
    if (sessionToken) reqHeaders['Authorization'] = 'Bearer ' + sessionToken;
    else if (tg?.initData) reqHeaders['X-Telegram-Init-Data'] = tg.initData;
    if (body !== null) reqHeaders['Content-Type'] = 'application/json';
    else if (contentType) reqHeaders['Content-Type'] = contentType;

    const resp = await fetch(path, {
      method,
      cache: 'no-store',
      credentials: 'same-origin',
      signal: signal || ctrl?.signal,
      headers: reqHeaders,
      body: body !== null ? JSON.stringify(body) : rawBody,
    });

    if (!resp.ok) {
      const errData = await resp.json().catch(() => ({}));
      throw new ApiErr(resp.status, errData.error || 'Не удалось выполнить запрос.');
    }
    if (path.endsWith('/photo')) return await resp.blob();
    return await resp.json();
  } catch (err) {
    if (err instanceof ApiErr) throw err;
    throw new ApiErr(0, 'Нет ответа от сервера. Проверьте соединение.');
  } finally {
    clearTimeout(timer);
  }
}

function notify(text) {
  clearTimeout(notify.t);
  statusEl.textContent = text;
  if (text) notify.t = setTimeout(() => { statusEl.textContent = ''; }, 3600);
}

function warn(text) {
  const box = stage.querySelector('.err');
  if (box) { box.textContent = text; box.scrollIntoView({block:'nearest'}); }
  else notify(text);
}

function copyText(text, okMsg = 'Скопировано') {
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(text).then(() => notify(okMsg)).catch(() => fallbackCopy(text, okMsg));
  } else fallbackCopy(text, okMsg);
}
function fallbackCopy(text, okMsg) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); notify(okMsg); } catch { notify('Не удалось скопировать'); }
  ta.remove();
}

function applyTheme() {
  root.dataset.theme = appearance;
  document.documentElement.dataset.theme = appearance;
  try { localStorage.setItem('collector_theme', appearance); } catch {}
}

function setBusy(next) {
  busy = next;
  stage.setAttribute('aria-busy', String(next));
}

function myBalanceSummary() {
  if (!roomState) return {incoming: 0, outgoing: 0, net: 0};
  const meId = roomState.myMemberId;
  let incoming = 0, outgoing = 0;
  for (const d of roomState.balances.debts) {
    if (d.to === meId) incoming += d.amount;
    if (d.from === meId) outgoing += d.amount;
  }
  return {incoming, outgoing, net: incoming - outgoing};
}

// ── Screens ──────────────────────────────────────────────────────────────
function header(title, inside) {
  const p = route();
  if (p.view === 'rooms' || p.view === 'invite' || !roomState) {
    const sub = p.view === 'invite' ? 'Приглашение' : 'Ваши комнаты';
    return `<header class="bar"><div class="brand">${logo}<div class="vbox grow"><h1>Collector</h1><small>${sub}</small></div></div>
      ${circle('sbp', 'CreditCard', 'Мои реквизиты СБП')}</header>`;
  }
  if (inside) {
    let right = '';
    if (p.view === 'bill') right = circle('refreshBill', 'RotateCcw', 'Обновить');
    else if (p.view === 'edit' && p.hasPhoto) right = circle('photo', 'Image', 'Оригинал чека');
    return `<header class="bar">${circle('back', 'ArrowLeft', 'Назад')}<div class="vbox grow">
      <h1>${esc(title)}</h1><small class="cut">${esc(roomState?.room.title || 'Collector')}</small></div>${right}</header>`;
  }
  const switcher = btn('openRooms', `<span class="cut">${esc(roomState.room.title)}</span>${icon('ChevronRight', 15)}`, 'switcher');
  return `<header class="bar"><div class="brand">${logo}<div class="vbox grow"><h1>${esc(title)}</h1>${switcher}</div></div>
    ${circle('sbp', 'CreditCard', 'Реквизиты СБП')}
    ${btn('members', avatar(roomState.myMemberId), 'iconbtn', 'aria-label="Участники и настройки"')}</header>`;
}

function footer() {
  const cur = route().view;
  return `<nav class="foot">${navItems.map(([page, ic, text]) =>
    btn('tab:' + page, icon(ic, 22) + text, '', cur === page ? 'aria-current="page"' : '')
  ).join('')}</nav>`;
}

function heroCard(clickable = true) {
  const {incoming, outgoing, net} = myBalanceSummary();
  const number = (net > 0 ? '+' : '') + money(net);
  const stat = (lbl, n, arrow) => `<div><span>${icon(arrow, 15)}${lbl}</span><b class="money ${money(n).length > 11 ? 'smallMoney' : ''}">${money(n)}</b></div>`;
  const waves = `<svg class="wave" viewBox="0 0 400 180" preserveAspectRatio="none" fill="none" aria-hidden="true">
    <path d="M130 -20C260 11 171 129 432 120" stroke="#fff" stroke-opacity=".04" stroke-width="90"/></svg>`;
  const inner = waves + `<span class="heroTitle">Мой баланс ${clickable ? icon('ChevronRight', 15) : ''}</span>
    <span class="net money ${number.length > 13 ? 'long' : number.length > 9 ? 'tight' : ''}">${number}</span>
    <span class="art">${root.querySelector('#cash-art').innerHTML}</span>
    <span class="totals">${stat('Мне должны', incoming, 'ArrowDownLeft') + stat('Я должен', outgoing, 'ArrowUpRight')}</span>`;
  return clickable ? btn('tab:balance', inner, 'hero') : `<div class="hero">${inner}</div>`;
}

function roomsView(p) {
  let html = '';
  if (orphanDrafts.length) {
    html += heading('Чеки из лички') + orphanDrafts.map(b =>
      btn('openOrphan:' + b.id, `<span class="line">${disc('Utensils', 'peach')}${nameLine(b.title, 'Выберите комнату, ' + b.items.length + ' поз.')}${amountSpan(b.total)}</span>`, 'sheet ticket')
    ).join('');
  }
  if (rooms.length) {
    html += heading('Комнаты') + section(rooms.map((r, i) => {
      const sub = `${r.memberCount} уч.` + (r.draftCount ? `, чеков: ${r.draftCount}` : '');
      const netHtml = r.myNet === 0 ? '<small>в нуле</small>' : `<b class="money ${r.myNet > 0 ? 'pos' : 'neg'}">${r.myNet > 0 ? '+' : ''}${money(r.myNet)}</b>`;
      return row(avatar(i + 1, r.title), r.title, esc(sub), netHtml + chevron, 'selectRoom:' + r.id);
    }).join(''), 'group-list');
  } else {
    html += section(`<div class="welcome-card">
      ${disc('Wallet', 'leaf', 24)}
      <h3>Общие расходы</h3>
      <p>Создайте комнату для поездки, ужина или компании друзей.</p>
    </div>`, 'section');
  }

  const tabMode = p.formTab || 0;
  html += `<div class="section">${segments('roomsTab', ['Новая комната', 'Войти по коду'], tabMode)}</div>`;
  if (tabMode === 0) {
    html += section(`
      <form id="createRoomForm" autocomplete="off">
        <label>Название комнаты<input name="roomTitle" maxlength="60" placeholder="Например, Пятница или Сочи" value="${esc(p.newTitle || '')}" required></label>
        ${errorBox}
        <div class="actions"><button type="submit" class="action primary">${icon('Plus', 18)}Создать комнату</button></div>
      </form>`, 'inset');
  } else {
    html += section(`
      <form id="joinCodeForm" autocomplete="off">
        <label>Код или ссылка приглашения<input name="inviteCode" maxlength="120" placeholder="Вставьте код из ссылки" value="${esc(p.joinCode || '')}"></label>
        ${errorBox}
        <div class="actions"><button type="submit" class="action primary">${icon('ArrowRight', 18)}Присоединиться</button></div>
      </form>`, 'inset');
  }
  return html;
}

function inviteView(p) {
  const inv = p.invite;
  let guestsHtml = '';
  if (inv.guests.length) {
    guestsHtml = heading('Вы уже среди гостей?') + section(
      inv.guests.map(g => row(avatar(g.id, g.name), g.name, 'Привязать профиль', chevron, 'claimGuest:' + g.id)).join(''),
      'compact'
    );
  }
  return section(`${disc('UserPlus', 'leaf')}<h2 class="wrap">${esc(inv.title)}</h2>
    <p class="sm">Приглашение в комнату</p>`, 'minihero') +
    goBtn('acceptInvite', 'Войти как ' + (meUser?.name || 'новый участник'), 'Check') +
    guestsHtml + errorBox;
}

function billTicket(b) {
  const paid = b.items.filter(i => i.amount > 0);
  const filled = paid.length - b.unclaimedCount;
  const pct = paid.length ? Math.round(100 * filled / paid.length) : 0;
  const sub = `Платил ${esc(memberShort(b.payerMemberId))}`;
  const bar = b.splitMode === 'items' && paid.length
    ? `<div class="track"><svg viewBox="0 0 100 6" preserveAspectRatio="none"><rect width="${pct}" height="6"/></svg></div>`
    : '';
  const foot = b.splitMode === 'items'
    ? (b.unclaimedCount ? `Осталось ${b.unclaimedCount} поз. на ${money(b.unclaimedAmount)}` : 'Распределено')
    : (b.splitMode === 'equal' ? 'Поровну' : b.splitMode === 'shares' ? 'По долям' : 'Точные суммы');
  return btn('openBill:' + b.id, `<span class="line">${b.kind === 'expense' ? disc('Wallet', 'leaf') : disc('Utensils', 'peach')}${nameLine(b.title, sub)}${amountSpan(b.total)}</span>
    ${bar}<span class="between"><span class="sm">${esc(foot)}</span><span class="ticketAct">Открыть${icon('ArrowRight', 16)}</span></span>`, 'sheet ticket');
}

function pendingSettlementsBlock() {
  const pending = roomState.balances.pendingSettlements || [];
  if (!pending.length) return '';
  const meId = roomState.myMemberId;
  const rows = pending.map(s => {
    const isReceiver = s.to === meId || member(s.to).isGuest;
    const title = `${memberShort(s.from)} → ${memberShort(s.to)}`;
    const sub = isReceiver ? 'Отметил перевод — подтвердите получение' : 'Ожидает подтверждения получателя';
    const controls = isReceiver
      ? `<div class="actions" style="margin-top:8px">${action('confirmSettle:' + s.id, 'Подтвердить', 'Check', 'primary')}${action('rejectSettle:' + s.id, 'Отклонить', '', 'danger')}</div>`
      : `<div class="actions" style="margin-top:8px">${action('deleteSettle:' + s.id, 'Отменить запрос', '', 'danger')}</div>`;
    return `<div class="sheet inset pending-card" style="margin-bottom:10px">
      <div class="between">${nameLine(title, esc(sub))}<b class="money pos">${money(s.amount)}</b></div>${controls}</div>`;
  }).join('');
  return heading('Ждут подтверждения') + rows;
}

function historyRow(entry) {
  if (entry._type === 'settlement') {
    const s = entry.data;
    const title = `${memberShort(s.from)} → ${memberShort(s.to)}`;
    const badge = s.status === 'pending' ? ' <span class="badge warn">ждёт</span>' : '';
    return row(disc('ArrowRightLeft', 'leaf'), 'Возврат: ' + title, formatDate(s.createdAt) + badge, amountSpan(s.amount) + chevron, 'openSettlement:' + s.id);
  }
  const b = entry.data;
  const sub = `${esc(memberShort(b.payerMemberId))}, ${formatDate(b.committedAt || b.createdAt)}`;
  return row(b.kind === 'receipt' ? disc('Utensils', 'peach') : disc('Wallet', 'lilac'), b.title, sub, amountSpan(b.total) + chevron, 'openBill:' + b.id);
}

function homeView() {
  const drafts = roomState.bills.filter(b => b.status === 'draft');
  const committed = roomState.bills.filter(b => b.status === 'committed').map(b => ({_type: 'bill', ts: b.committedAt || b.createdAt, data: b}));
  const settles = roomState.settlements.filter(s => s.status === 'confirmed').map(s => ({_type: 'settlement', ts: s.confirmedAt || s.createdAt, data: s}));
  const recent = [...committed, ...settles].sort((a, b) => b.ts - a.ts).slice(0, 5);

  return heroCard() +
    `<div class="actions">${action('newExpense', 'Расход', 'Plus')}${action('newReceipt', 'Чек', 'ScanLine', '')}</div>` +
    pendingSettlementsBlock() +
    (drafts.length ? heading('Открытые чеки') + drafts.map(billTicket).join('') : '') +
    heading('Последние операции', 'Все' + icon('ChevronRight', 16), 'tab:history') +
    section(recent.length ? recent.map(historyRow).join('') : empty('Операций пока нет'));
}

function billsView() {
  return btn('camera', `<span class="vbox">${icon('Camera', 26)}<strong>Сфотографировать чек</strong><span>Камера телефона</span></span>`, 'hero scan-hero') +
    `<div class="actions source-actions">${action('gallery', 'Из галереи', 'Images', '')}${action('manualReceipt', 'Вручную', 'PencilLine', '')}</div>` +
    errorBox;
}

function expenseView(p) {
  const modes = ['equal', 'shares', 'exact'];
  const modeIdx = modes.indexOf(p.splitMode);
  const totalKop = parseRubles(p.value) || 0;
  const payerOpts = orderedMembers().map(m => `<option value="${m.id}" ${m.id === p.payerMemberId ? 'selected' : ''}>${esc(memberLabel(m.id))}</option>`).join('');

  // Compute live preview
  let previewMap = {};
  let summaryNote = '';
  const selectedIds = orderedMembers().filter(m => p.selected.includes(m.id)).map(m => m.id);
  if (p.splitMode === 'equal') {
    previewMap = splitWeightedLocal(totalKop, Object.fromEntries(selectedIds.map(id => [id, 1])));
    summaryNote = totalKop && selectedIds.length ? `По ${money(Math.round(totalKop / selectedIds.length))} на ${selectedIds.length} чел.` : 'Укажите сумму и участников';
  } else if (p.splitMode === 'shares') {
    const w = Object.fromEntries(selectedIds.map(id => [id, p.weights[id] || 1]));
    previewMap = splitWeightedLocal(totalKop, w);
    const totalW = sum(Object.values(w));
    summaryNote = totalKop && totalW ? `Всего долей: ${totalW}` : 'Укажите сумму и доли';
  } else {
    let entered = 0;
    for (const id of selectedIds) {
      const v = parseRubles(p.exacts[id], {allowZero: true}) || 0;
      previewMap[id] = v;
      entered += v;
    }
    const diff = totalKop - entered;
    summaryNote = !totalKop ? 'Укажите общую сумму' : (diff === 0 ? 'Суммы совпадают ✓' : (diff > 0 ? `Осталось распределить: ${money(diff)}` : `Перебор: ${money(-diff)}`));
  }

  const allSelected = selectedIds.length === roomState.members.length;
  const rows = orderedMembers().map(m => {
    const on = p.selected.includes(m.id);
    let tail = '';
    if (p.splitMode === 'equal') {
      tail = `<span class="money amount">${on && previewMap[m.id] != null ? money(previewMap[m.id]) : ''}</span>${check(on)}`;
      return row(avatar(m.id), memberLabel(m.id), '', tail, 'expToggle:' + m.id, `aria-pressed="${on}"`);
    }
    if (p.splitMode === 'shares') {
      const w = p.weights[m.id] || 1;
      const step = on
        ? `<span class="stepper">${btn('expShare:' + m.id + ':-1', icon('Minus', 14), '', 'aria-label="Меньше"')}<span>×${w}</span>${btn('expShare:' + m.id + ':1', icon('Plus', 14), '', 'aria-label="Больше"')}</span>`
        : '';
      return `<div class="split-row">
        ${btn('expToggle:' + m.id, avatar(m.id) + nameLine(memberLabel(m.id), on && previewMap[m.id] != null ? money(previewMap[m.id]) : 'не участвует'), 'row-tap')}
        ${step}${btn('expToggle:' + m.id, check(on), 'iconbtn')}
      </div>`;
    }
    return `<div class="split-row">
      ${avatar(m.id)}${nameLine(memberLabel(m.id), '')}
      <input class="inline-num" inputmode="decimal" placeholder="0" data-exp-exact="${m.id}" value="${esc(p.exacts[m.id] ?? '')}">
    </div>`;
  }).join('');

  const notifyToggle = (!p.editId && roomState.room.linkedChatId)
    ? `<label class="check-label"><input type="checkbox" name="notifyChat" ${p.notifyChat ? 'checked' : ''}>Отправить в чат</label>`
    : '';

  const photoHtml = p.photoUrl
    ? `<div class="between" style="margin-top:12px">
        <span class="line" style="width:auto"><img src="${esc(p.photoUrl)}" alt="Фото" style="width:44px;height:44px;object-fit:cover;border-radius:10px;flex:none"><small>${esc(p.photoFile?.name || 'Фото прикреплено')}</small></span>
        ${btn('expClearPhoto', 'Убрать', 'link danger')}
       </div>`
    : (p.hadPhoto && !p.removePhoto
      ? `<div class="between" style="margin-top:12px">
          ${btn('photo:' + p.editId, icon('Image', 16) + 'Прикреплённое фото', 'link')}
          ${btn('expClearPhoto', 'Убрать', 'link danger')}
         </div>`
      : `<div style="margin-top:10px">${btn('expPickPhoto', icon('Image', 16) + 'Прикрепить фото', 'link')}</div>`);

  return `<form id="expenseForm" autocomplete="off" novalidate>
    ${section(`
      <label>Сумма, ₽<input class="suminput" name="amount" inputmode="decimal" maxlength="16" placeholder="0,00" value="${esc(p.value)}" required></label>
      <label>За что<input name="title" maxlength="80" placeholder="Например, такси или отель" value="${esc(p.title)}" required></label>
      <label>Кто платил<select name="payer">${payerOpts}</select></label>
      ${photoHtml}
      ${notifyToggle}
    `, 'inset')}
    <div class="section">${segments('expMode', ['Поровну', 'Доли ×', 'Точно ₽'], modeIdx)}</div>
    ${heading('Участники', p.splitMode !== 'exact' ? (allSelected ? 'Снять все' : 'Выбрать всех') : '', 'expToggleAll')}
    ${section(rows, 'compact')}
    <p class="sm section" id="expSummary">${esc(summaryNote)}</p>
    ${errorBox}
    <div class="actions"><button type="submit" class="action primary">${icon('Check', 18)}${p.editId ? 'Сохранить изменения' : 'Записать в баланс'}</button></div>
  </form>`;
}

function billView(p) {
  const b = billById(p.id);
  if (!b) return info('Операция не найдена или удалена.') + goBtn('tab:home', 'На главную');

  // Unassigned DM draft -> pick room first!
  if (b.roomId == null) {
    const roomChoices = rooms.map((r, i) => row(avatar(i + 1, r.title), r.title, `${r.memberCount} уч.`, chevron, 'assignRoom:' + b.id + ':' + r.id)).join('');
    return section(`${disc('Utensils', 'peach')}<h2 class="wrap">${esc(b.title)}</h2>
      <strong class="big money">${money(b.total)}</strong>
      <small>${b.items.length} поз.</small>`, 'minihero') +
      heading('В какую комнату добавить чек?') +
      (rooms.length ? section(roomChoices) : info('Сначала создайте комнату на экране комнат.')) +
      goBtn('openRooms', 'Создать новую комнату', 'Plus', '') +
      goBtn('deleteBill:' + b.id, 'Удалить чек', 'Trash2', 'danger');
  }

  // Regular expense detail view (committed)
  if (b.kind === 'expense') {
    const sharesHtml = orderedMembers()
      .filter(m => Number(b.shares[String(m.id)] || 0) > 0 || m.id === b.payerMemberId)
      .map(m => {
        const amt = Number(b.shares[String(m.id)] || 0);
        const sub = m.id === b.payerMemberId ? 'Доля плательщика' : `${memberShort(m.id)} → ${memberShort(b.payerMemberId)}`;
        return row(avatar(m.id), memberLabel(m.id), esc(sub), amountSpan(amt));
      }).join('');
    return section(`${disc('Wallet', 'lilac')}<h2 class="wrap">${esc(b.title)}</h2>
      <strong class="big money">${money(b.total)}</strong>
      <small>Платил ${esc(memberShort(b.payerMemberId))}, ${formatDate(b.committedAt || b.createdAt)}</small>
      ${b.hasPhoto ? btn('photo:' + b.id, icon('Image', 16) + 'Посмотреть фото', 'link') : ''}`, 'minihero') +
      heading('Распределение') + section(sharesHtml, 'compact') +
      `<div class="actions">${action('editExpense:' + b.id, 'Изменить', 'PencilLine', '')}${action('deleteBill:' + b.id, 'Удалить', 'Trash2', 'danger')}</div>`;
  }

  // Receipt view (draft or committed — full items always preserved!)
  const committed = b.status === 'committed';
  const paid = b.items.filter(i => i.amount > 0);
  const filled = paid.length - b.unclaimedCount;
  const pct = paid.length ? Math.round(100 * filled / paid.length) : 0;
  const srcBadge = b.source === 'fns' ? '<span class="badge ok">ФНС</span>' : (b.source === 'ocr' ? '<span class="badge">OCR</span>' : '<span class="badge">Вручную</span>');
  const statusBadge = committed ? '<span class="badge ok">Записан в баланс</span>' : '<span class="badge warn">Черновик</span>';

  const payerOpts = orderedMembers().map(m => `<option value="${m.id}" ${m.id === b.payerMemberId ? 'selected' : ''}>${esc(memberLabel(m.id))}</option>`).join('');

  const topCard = section(`
    <div class="between">${nameLine(b.title, `${srcBadge} ${statusBadge}`)}<b class="money aggregate">${money(b.total)}</b></div>
    ${b.adjustmentAmount ? `<div class="between sm" style="margin-top:6px"><span>Позиции: ${money(b.subtotal)}</span><b class="${b.adjustmentAmount > 0 ? 'blue' : 'pos'}">${esc(b.adjustmentLabel || (b.adjustmentAmount > 0 ? 'Чаевые' : 'Скидка'))}: ${b.adjustmentAmount > 0 ? '+' : ''}${money(b.adjustmentAmount)}</b></div>` : ''}
    ${b.splitMode === 'items' && paid.length ? `<div class="track"><svg viewBox="0 0 100 6" preserveAspectRatio="none"><rect width="${pct}" height="6"/></svg></div>
      <div class="between sm"><span>Выбрано ${filled} из ${paid.length}</span><b class="${b.unclaimedCount ? 'blue' : 'pos'}">${b.unclaimedCount ? 'Осталось ' + money(b.unclaimedAmount) : 'Всё готово ✓'}</b></div>` : ''}
    <div class="sep"></div>
    <label>Плательщик<select data-bill-payer="${b.id}">${payerOpts}</select></label>
    <div class="between" style="margin-top:10px;flex-wrap:wrap">
      ${b.hasPhoto ? btn('photo:' + b.id, icon('Image', 16) + 'Оригинал', 'link') : ''}
      ${btn('editReceipt:' + b.id, icon('PencilLine', 16) + 'Позиции и итог', 'link')}
      ${roomState.room.linkedChatId ? btn('shareChat:' + b.id, icon('Share2', 16) + 'В чат', 'link') : ''}
    </div>
  `, 'inset');

  // Tips / Discount quick chips
  const adjVal = b.adjustmentAmount || 0;
  const sub = b.subtotal || 0;
  const gapDiff = b.printedTotal && sub && b.printedTotal !== sub && adjVal === 0 ? (b.printedTotal - sub) : 0;
  const tipsBar = sub > 0 ? section(`
    <strong>Чаевые и скидка</strong>
    <div class="chips">
      ${btn('tipPct:' + b.id + ':0', 'Нет', 'chip', `aria-pressed="${adjVal === 0}"`)}
      ${btn('tipPct:' + b.id + ':10', '+10%', 'chip', `aria-pressed="${adjVal === Math.round(sub * 0.1)}"`)}
      ${btn('tipPct:' + b.id + ':15', '+15%', 'chip', `aria-pressed="${adjVal === Math.round(sub * 0.15)}"`)}
      ${btn('tipCustom:' + b.id, adjVal ? `${adjVal > 0 ? '+' : ''}${money(adjVal)}` : 'Своя сумма', 'chip')}
      ${gapDiff ? btn('tipGap:' + b.id + ':' + gapDiff, `Разница ${gapDiff > 0 ? '+' : ''}${money(gapDiff)}`, 'chip on') : ''}
    </div>
  `, 'inset section') : '';

  // Split mode switcher
  const modeBar = `<div class="section">${segments('billMode:' + b.id, ['По позициям', 'Поровну'], b.splitMode === 'items' ? 0 : 1)}</div>`;

  const isPayer = b.payerMemberId === roomState.myMemberId;
  let bodyHtml = '';
  if (b.splitMode === 'items') {
    const viewMode = isPayer ? (p.viewMode || 0) : 0; // 0 = by person, 1 = by dish
    const personId = (isPayer && memberMap.has(p.personId)) ? p.personId : roomState.myMemberId;
    const pickBar = isPayer && roomState.members.length > 1
      ? `<div class="pick">${orderedMembers().map(m =>
          btn('billPerson:' + m.id, avatar(m.id) + `<span class="cut">${esc(memberShort(m.id))}</span>`, '', `aria-pressed="${personId === m.id}"`)
        ).join('')}</div>`
      : '';
    const personTotal = Number(b.shares[String(personId)] || 0);

    const itemsRows = b.items.map(it => {
      const claimMap = new Map(it.claims.map(c => [c.memberId, c.weight]));
      const totalPortions = sum(it.claims.map(c => c.weight));
      const votersTxt = it.claims.length
        ? it.claims.map(c => memberShort(c.memberId) + (c.weight > 1 ? ` ×${c.weight}` : '')).join(', ')
        : 'не выбрано';
      const titleHtml = esc(it.name) + (it.note ? `<span class="item-note">(${esc(it.note)})</span>` : '');
      const subTxt = (it.issue ? `<span class="neg">${esc(it.issue)}</span>, ` : '') + esc(votersTxt);
      if (it.amount <= 0) {
        return `<div class="row"><span class="rowbody"><span class="vbox grow"><span class="rowname">${titleHtml}</span></span><small>Бесплатно</small></span></div>`;
      }
      if (viewMode === 1) {
        return row(`<span class="disc">${totalPortions || '0'}</span>`, it.name + (it.note ? ` (${it.note})` : ''), esc(votersTxt), amountSpan(it.amount) + chevron, 'openDish:' + b.id + ':' + it.id);
      }
      const myW = claimMap.get(personId) || 0;
      const stepper = myW > 0
        ? `<span class="stepper">${btn(`stepClaim:${b.id}:${it.id}:${personId}:${myW - 1}`, icon('Minus', 14), '', 'aria-label="Убрать порцию"')}<span>${myW}</span>${btn(`stepClaim:${b.id}:${it.id}:${personId}:${myW + 1}`, icon('Plus', 14), '', 'aria-label="Добавить порцию"')}</span>`
        : '';
      return `<div class="split-row">
        ${btn(`toggleClaim:${b.id}:${it.id}:${personId}`, check(myW > 0) + `<span class="vbox grow"><span class="rowname">${titleHtml}</span><small>${subTxt}</small></span>`, 'row-tap')}
        ${stepper}
        <span class="money amount">${money(it.amount)}</span>
      </div>`;
    }).join('');

    const subToggle = isPayer ? segments('billSubView', ['По людям', 'По блюдам'], viewMode) : '';
    bodyHtml = subToggle +
      (viewMode === 0 ? `<div class="floating">${pickBar}<div class="between share-title">
        <h3>${personId === roomState.myMemberId ? 'Мои позиции' : esc(memberName(personId))}</h3>
        <b class="blue money">${money(personTotal)}</b></div></div>` : '') +
      section(itemsRows || empty('Позиции не найдены'), 'compact');
  } else {
    const selectedIds = b.splits.map(s => s.memberId);
    const allOn = selectedIds.length === roomState.members.length;
    const eqRows = orderedMembers().map(m => {
      const on = selectedIds.includes(m.id);
      const share = Number(b.shares[String(m.id)] || 0);
      return row(avatar(m.id), memberLabel(m.id), '', (on ? amountSpan(share) : '') + check(on), `toggleEq:${b.id}:${m.id}`, `aria-pressed="${on}"`);
    }).join('');
    bodyHtml = heading('Делим поровну', allOn ? 'Снять все' : 'Выбрать всех', 'toggleEqAll:' + b.id) + section(eqRows, 'compact');
  }

  // Dropped OCR lines (restorable in 1 tap!)
  const droppedHtml = b.dropped?.length ? `<details><summary>Отброшенные строки (${b.dropped.length})</summary>${
    section(b.dropped.map(it => `<div class="split-row">
      ${nameLine(it.name, money(it.amount))}
      ${btn(`restoreItem:${b.id}:${it.id}`, 'Вернуть', 'link')}
    </div>`).join(''), 'compact')
  }</details>` : '';

  // Live per-member shares summary
  const shareEntries = orderedMembers()
    .map(m => ({m, amt: Number(b.shares[String(m.id)] || 0)}))
    .filter(x => x.amt > 0);
  const sharesSummary = shareEntries.length ? heading('Итоговые доли') + section(
    shareEntries.map(({m, amt}) => row(avatar(m.id), memberLabel(m.id), m.id === b.payerMemberId ? 'Доля плательщика' : `${memberShort(m.id)} → ${memberShort(b.payerMemberId)}`, amountSpan(amt))).join(''),
    'compact'
  ) : '';

  const waitingOthers = !committed && b.splitMode === 'items' && b.unclaimedCount > 0;
  let footerActions = '';
  if (committed) {
    footerActions = `<div class="actions">${action('reopenBill:' + b.id, 'Вернуть в черновик', 'RotateCcw', '')}${action('deleteBill:' + b.id, 'Удалить', 'Trash2', 'danger')}</div>`;
  } else if (waitingOthers) {
    if (isPayer || b.createdBy === meUser?.id) {
      footerActions = goBtn('notifyBill:' + b.id, 'Позвать друзей отметить', 'Bell') +
        `<div class="actions">${action('copyBillLink:' + b.id, 'Ссылка на чек', 'Copy', '')}${action('tab:home', 'Готово', 'Check', '')}</div>` +
        goBtn('deleteBill:' + b.id, 'Удалить черновик', 'Trash2', 'danger');
    } else {
      footerActions = goBtn('tab:home', 'Готово', 'Check');
    }
  } else {
    footerActions = goBtn('commitBill:' + b.id, 'Записать в баланс', 'Check') +
      goBtn('deleteBill:' + b.id, 'Удалить черновик', 'Trash2', 'danger');
  }

  return topCard + tipsBar + modeBar + bodyHtml + droppedHtml + sharesSummary + errorBox + footerActions;
}

function dishView(p) {
  const b = billById(p.billId);
  const it = b?.items.find(x => x.id === p.itemId);
  if (!b || !it) return info('Позиция не найдена.');
  const claimMap = new Map(it.claims.map(c => [c.memberId, c.weight]));
  const rows = orderedMembers().map(m => {
    const w = claimMap.get(m.id) || 0;
    const step = w > 0
      ? `<span class="stepper">${btn(`stepClaim:${b.id}:${it.id}:${m.id}:${w - 1}`, icon('Minus', 14))}<span>${w}</span>${btn(`stepClaim:${b.id}:${it.id}:${m.id}:${w + 1}`, icon('Plus', 14))}</span>`
      : '';
    return `<div class="split-row">
      ${btn(`toggleClaim:${b.id}:${it.id}:${m.id}`, avatar(m.id) + nameLine(memberLabel(m.id), w > 0 ? `Порций: ${w}` : ''), 'row-tap')}
      ${step}${btn(`toggleClaim:${b.id}:${it.id}:${m.id}`, check(w > 0), 'iconbtn')}
    </div>`;
  }).join('');
  return section(`<div class="between">${nameLine(it.name, it.note ? esc(it.note) : '')}${amountSpan(it.amount)}</div>`, 'inset') +
    heading('Участники') + section(rows, 'compact') + goBtn('back', 'Готово', 'Check');
}

function editReceiptView(p) {
  const rows = p.lines.map((l, i) => `
    <div class="line receipt-input">
      <input maxlength="100" data-edit-line="${i}" data-part="name" placeholder="Название" value="${esc(l.name)}">
      <input inputmode="decimal" maxlength="16" data-edit-line="${i}" data-part="amount" placeholder="₽" value="${esc(l.amount)}">
      ${circle('removeEditLine:' + i, 'Trash2', 'Удалить')}
    </div>`).join('');
  const sub = p.lines.reduce((acc, l) => acc + (parseRubles(l.amount, {allowZero: true}) || 0), 0);
  const adj = parseRubles(p.adjStr, {allowZero: true, allowNegative: true}) || 0;
  return section(`
    <label>Название чека<input name="editTitle" maxlength="80" value="${esc(p.title)}" placeholder="Например, Хинкальная"></label>
    <div class="sep"></div>
    <div class="between"><strong>Позиции</strong><small>Сумма в ₽</small></div>
    ${rows}
    ${btn('addEditLine', icon('Plus', 17) + 'Добавить позицию', 'link')}
    <div class="sep"></div>
    <label>Чаевые или скидка, ₽<input name="editAdj" inputmode="text" maxlength="16" value="${esc(p.adjStr)}" placeholder="+500 или -200"></label>
    <div class="between section"><b>Итого</b><strong class="money" id="editTotalVal">${money(Math.max(0, sub + adj))}</strong></div>
  `, 'inset') +
  errorBox +
  goBtn('saveReceiptEdit', p.billId ? 'Сохранить чек' : 'Создать чек', 'Check');
}

function balanceView(p) {
  const filter = p.filter || 0;
  const meId = roomState.myMemberId;
  const debts = roomState.balances.debts;

  const renderGroup = (list, title, incoming) => {
    if (!list.length) return '';
    const linkTxt = incoming ? icon('Bell', 15) + 'Напомнить' : '';
    return heading(title, linkTxt, incoming ? 'openRemind' : '') + section(list.map(d => {
      const other = incoming ? d.from : d.to;
      const otherObj = member(other);
      const sbpHint = !incoming && otherObj.sbp?.phone ? `СБП: ${otherObj.sbp.bank || 'есть номер'}` : (incoming ? 'Отметить получение' : 'Нажмите для перевода');
      return row(avatar(other), memberName(other), esc(sbpHint),
        `<b class="money ${incoming ? 'pos' : 'neg'}">${money(d.amount)}</b>` + chevron,
        `openPair:${d.from}:${d.to}:${d.amount}`);
    }).join(''));
  };

  let body = '';
  if (filter === 0) {
    body = renderGroup(debts.filter(d => d.to === meId), 'Мне должны', true) +
           renderGroup(debts.filter(d => d.from === meId), 'Я должен', false);
  } else if (debts.length) {
    body = section(debts.map(d =>
      row(avatar(d.from), `${memberShort(d.from)} → ${memberShort(d.to)}`, '', amountSpan(d.amount) + chevron, `openPair:${d.from}:${d.to}:${d.amount}`)
    ).join(''));
  }

  return heroCard(false) +
    pendingSettlementsBlock() +
    `<div class="section">${segments('balFilter', ['Мои долги', 'Вся комната'], filter)}</div>` +
    (body || section(empty(filter ? 'Долгов нет' : 'У вас нет долгов'))) +
    goBtn('newExpense', 'Добавить расход', 'Plus');
}

function pairView(p) {
  const receiver = member(p.to);
  const isReceiver = p.to === roomState.myMemberId || receiver.isGuest;
  const sbp = receiver.sbp || {};
  const sbpBlock = sbp.phone
    ? `<div class="sbp-box"><div><small>СБП, ${esc(sbp.bank || 'по номеру')}</small><strong>${esc(sbp.phone)}</strong>${sbp.note ? `<small>${esc(sbp.note)}</small>` : ''}</div>
       ${btn('copySbp:' + sbp.phone, icon('Copy', 16) + 'Копировать', 'copy-btn')}</div>`
    : '';

  return section(`<div class="line center">${avatar(p.from)} ${icon('ArrowRight', 24)} ${avatar(p.to)}</div>
      <h2 class="wrap">${esc(memberShort(p.from))} → ${esc(memberShort(p.to))}</h2>
      <strong class="big money">${money(p.debtAmount)}</strong>`, 'minihero') +
    sbpBlock +
    section(`
      <label>Сумма, ₽
        <input class="suminput" name="settleAmount" inputmode="decimal" maxlength="16" value="${esc(p.amountStr)}" required>
      </label>
      <label>Комментарий
        <input name="settleNote" maxlength="80" placeholder="Например, Т-Банк" value="${esc(p.note || '')}">
      </label>
      ${errorBox}
      <div class="actions">
        ${action('submitSettle', isReceiver ? 'Деньги получены' : 'Я перевёл', 'Check', 'primary')}
      </div>
      ${isReceiver && !member(p.from).isGuest ? goBtn('openRemind:' + p.from, 'Напомнить в Telegram', 'Bell', '') : ''}
    `, 'inset section');
}

function remindView(p) {
  const meId = roomState.myMemberId;
  const debtors = roomState.balances.debts.filter(d => d.to === meId);
  if (!debtors.length) return section(empty('Вам никто не должен')) + goBtn('back', 'Назад', 'ArrowLeft', '');

  const rows = debtors.map(d => {
    const m = member(d.from);
    const canSend = !m.isGuest;
    const on = canSend && p.selected.includes(d.from);
    const tail = `<span class="money amount">${money(d.amount)}</span>` + (canSend ? check(on) : '<small>гость</small>');
    return row(avatar(d.from), m.name, canSend ? '' : 'Нет Telegram', tail, canSend ? 'remindToggle:' + d.from : '', `aria-pressed="${on}"`);
  }).join('');

  const resultHtml = p.result ? section(`
    ${p.result.sent.length ? `<p class="sm pos">Отправлено: ${esc(p.result.sent.map(x => x.name).join(', '))}</p>` : ''}
    ${p.result.failed.length ? `<p class="sm neg" style="margin-top:6px">Не доставлено: ${esc(p.result.failed.map(x => `${x.name} (${x.reason})`).join(', '))}</p>` : ''}
    ${p.result.previews?.length && devMode ? `<div class="sep"></div><small style="white-space:pre-line;display:block">${esc(p.result.previews[0].text)}</small>` : ''}
  `, 'inset section') : '';

  const selectable = debtors.filter(d => !member(d.from).isGuest);
  const allOn = selectable.length > 0 && selectable.every(d => p.selected.includes(d.from));

  return heading('Кому напомнить', selectable.length > 1 ? (allOn ? 'Снять все' : 'Выбрать всех') : '', 'remindToggleAll') +
    section(rows, 'compact') +
    section(`
      <form id="remindForm" autocomplete="off">
        <label>Сообщение
          <textarea name="remindMsg" maxlength="400" placeholder="Например: скиньте за пятницу, пожалуйста">${esc(p.message || '')}</textarea>
        </label>
        ${errorBox}
        <div class="actions"><button type="submit" class="action primary">${icon('Bell', 18)}Отправить</button></div>
      </form>
    `, 'inset section') +
    resultHtml;
}

function historyView(p) {
  const filter = p.filter || 0;
  const bills = roomState.bills.filter(b => b.status === 'committed').map(b => ({_type: 'bill', ts: b.committedAt || b.createdAt, data: b}));
  const settles = roomState.settlements.filter(s => s.status !== 'rejected' && s.status !== 'deleted').map(s => ({_type: 'settlement', ts: s.confirmedAt || s.createdAt, data: s}));
  const all = [...bills, ...settles].sort((a, b) => b.ts - a.ts);
  const items = all.filter(x => filter === 0 || (filter === 1 ? x._type === 'bill' : x._type === 'settlement'));
  return segments('histFilter', ['Все', 'Расходы', 'Возвраты'], filter) +
    section(items.length ? items.map(historyRow).join('') : empty('История пуста.'));
}

function settlementDetailView(p) {
  const s = roomState.settlements.find(x => x.id === p.id);
  if (!s) return info('Запись не найдена.');
  return section(`<div class="line center">${avatar(s.from)} ${icon('ArrowRight', 24)} ${avatar(s.to)}</div>
    <h2 class="wrap">${esc(memberShort(s.from))} → ${esc(memberShort(s.to))}</h2>
    <strong class="big money">${money(s.amount)}</strong>
    <small>${s.status === 'confirmed' ? 'Подтверждён' : 'Ожидает подтверждения'}, ${formatDate(s.createdAt)}${s.note ? ', ' + esc(s.note) : ''}</small>`, 'minihero') +
    goBtn('deleteSettle:' + s.id, 'Удалить запись о возврате', 'Trash2', 'danger');
}

function membersView(p) {
  const r = roomState.room;
  const inviteLink = botUsername
    ? `https://t.me/${botUsername}?startapp=join_${r.inviteCode}`
    : r.inviteCode;

  const list = orderedMembers().map(m => {
    const sbpTxt = m.sbp?.phone ? `СБП: ${m.sbp.bank || m.sbp.phone}` : (m.isGuest ? 'Гость' : '');
    return row(avatar(m.id), memberLabel(m.id), esc(sbpTxt), '');
  }).join('');

  return heading('Пригласить') + section(`
    <div class="invite-box" style="margin-top:0">${esc(inviteLink)}</div>
    <div class="actions">
      ${action('copyInvite', 'Копировать', 'Copy', 'primary')}
      ${botUsername ? action('shareInvite', 'Поделиться', 'Share2', '') : ''}
    </div>
  `, 'inset') +
  heading(`Участники (${roomState.members.length})`) + section(list, 'compact') +
  section(`
    <form id="addGuestForm" autocomplete="off">
      <label>Добавить гостя
        <input name="guestName" maxlength="40" placeholder="Имя" value="${esc(p.guestName || '')}" required>
      </label>
      <div class="actions"><button type="submit" class="action">${icon('UserPlus', 18)}Добавить</button></div>
    </form>
  `, 'inset section') +
  heading('Настройки') + section(`
    <div class="switch-row">
      <strong>Взаимозачёт долгов</strong>
      ${btn('toggleSimplify', '', 'pill-toggle', `aria-pressed="${r.simplifyDebts}" aria-label="Взаимозачёт долгов"`)}
    </div>
    <div class="sep" style="margin:0 15px"></div>
    <div class="inset">
      <form id="renameRoomForm" autocomplete="off">
        <label>Название<input name="roomTitle" maxlength="60" value="${esc(p.roomTitle ?? r.title)}" required></label>
        <div class="actions"><button type="submit" class="action">Сохранить</button></div>
      </form>
      <div class="sep"></div>
      <p class="sm">${r.linkedChatId
        ? 'Привязан групповой чат'
        : `Привязать чат Telegram: /link ${r.inviteCode}`}</p>
      ${r.linkedChatId ? goBtn('unlinkChat', 'Отвязать чат', '', 'danger') : ''}
    </div>
  `) + errorBox;
}

function sbpView(p) {
  return section(`
    <form id="sbpForm" autocomplete="off">
      <label>Телефон<input name="phone" maxlength="32" placeholder="+7 999 123-45-67" value="${esc(p.phone)}"></label>
      <label>Банк<input name="bank" maxlength="40" placeholder="Т-Банк, Сбер, Альфа" value="${esc(p.bank)}"></label>
      <label>Комментарий<input name="note" maxlength="80" placeholder="Например, на карту" value="${esc(p.note)}"></label>
      ${errorBox}
      <div class="actions"><button type="submit" class="action primary">${icon('Check', 18)}Сохранить</button></div>
    </form>
  `, 'inset');
}

function uploadView(p) {
  if (p.pending) {
    return section(`<div class="scanning"><img alt="Чек" src="${esc(p.url)}"></div>
      <h2 role="status">Читаю чек…</h2>`, 'minihero');
  }
  return section(`<img class="preview" alt="Фото чека" src="${esc(p.url)}">`, 'inset') +
    errorBox +
    goBtn('runScan', 'Распознать чек', 'ScanLine') +
    goBtn('back', 'Отмена', '', '');
}

function photoView(p) {
  return `<div class="fullshot"><img alt="Оригинал чека" src="${esc(p.url)}" class="${p.zoom ? 'zoom' : ''}"></div>
    <div class="actions">${action('zoom', p.zoom ? 'Уменьшить' : 'Увеличить', p.zoom ? 'ZoomOut' : 'ZoomIn', '')}${action('back', 'Готово', 'Check')}</div>`;
}

function inviteBillView(p) {
  const b = billById(p.billId);
  if (!b) return info('Чек не найден') + goBtn('back', 'Назад', 'ArrowLeft', '');
  const others = orderedMembers().filter(m => m.id !== roomState.myMemberId);
  if (!others.length) {
    return section(empty('В комнате пока нет других участников')) +
      goBtn('copyBillLink:' + b.id, 'Скопировать ссылку на чек', 'Copy') +
      goBtn('back', 'Назад', 'ArrowLeft', '');
  }

  const rows = others.map(m => {
    const canSend = !m.isGuest;
    const on = canSend && p.selected.includes(m.id);
    const share = Number(b.shares[String(m.id)] || 0);
    const sub = !canSend ? 'Нет Telegram' : (share > 0 ? `Уже отметил на ${money(share)}` : '');
    const tail = canSend ? check(on) : '<small>гость</small>';
    return row(avatar(m.id), m.name, esc(sub), tail, canSend ? 'invBillToggle:' + m.id : '', `aria-pressed="${on}"`);
  }).join('');

  const selectable = others.filter(m => !m.isGuest);
  const allOn = selectable.length > 0 && selectable.every(m => p.selected.includes(m.id));
  const resultHtml = p.result ? section(`
    ${p.result.sent.length ? `<p class="sm pos">Отправлено: ${esc(p.result.sent.map(x => x.name).join(', '))}</p>` : ''}
    ${p.result.failed.length ? `<p class="sm neg" style="margin-top:6px">Не доставлено: ${esc(p.result.failed.map(x => `${x.name} (${x.reason})`).join(', '))}</p>` : ''}
    ${p.result.previews?.length && devMode ? `<div class="sep"></div><small style="white-space:pre-line;display:block">${esc(p.result.previews[0].text)}</small>` : ''}
  `, 'inset section') : '';

  return section(`<div class="between">${nameLine(b.title, b.unclaimedCount ? `Осталось ${b.unclaimedCount} поз.` : '')}${amountSpan(b.total)}</div>`, 'inset') +
    heading('Кто был в чеке', selectable.length > 1 ? (allOn ? 'Снять все' : 'Выбрать всех') : '', 'invBillToggleAll') +
    section(rows, 'compact') +
    section(`
      <form id="inviteBillForm" autocomplete="off">
        <label>Сообщение
          <textarea name="invBillMsg" maxlength="300" placeholder="Например: отметьте свои блюда">${esc(p.message || '')}</textarea>
        </label>
        ${errorBox}
        <div class="actions"><button type="submit" class="action primary">${icon('Bell', 18)}Позвать</button></div>
      </form>
    `, 'inset section') +
    resultHtml;
}

// ── Router & Render ──────────────────────────────────────────────────────
const VIEWS = {
  rooms: ['Комнаты', roomsView],
  invite: ['Приглашение', inviteView],
  home: ['Collector', homeView],
  bills: ['Новый чек', billsView],
  balance: ['Баланс', balanceView],
  history: ['История', historyView],
  expense: ['Расход', expenseView],
  bill: ['Чек', billView],
  dish: ['Кто делит?', dishView],
  edit: ['Позиции чека', editReceiptView],
  pair: ['Перевод', pairView],
  remind: ['Напомнить', remindView],
  inviteBill: ['Позвать в чек', inviteBillView],
  settlement: ['Возврат', settlementDetailView],
  members: ['Участники', membersView],
  sbp: ['Реквизиты СБП', sbpView],
  upload: ['Фото чека', uploadView],
  photo: ['Оригинал чека', photoView],
};

function syncDevChrome() {
  if (!devMode || !document.body) return;
  document.body.dataset.devFrame = devFrame;
  let bar = document.getElementById('collector-dev-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'collector-dev-bar';
    document.body.prepend(bar);
    bar.addEventListener('click', ev => {
      const b = ev.target.closest('button[data-dev]');
      if (!b || busy) return;
      const [kind, val] = b.dataset.dev.split(':');
      if (kind === 'user') { sessionToken = null; boot(Number(val)); }
      if (kind === 'frame') {
        devFrame = val;
        try { localStorage.setItem('collector_dev_frame', val); } catch {}
        syncDevChrome();
      }
    });
  }
  bar.innerHTML = `<div class="dev-group"><span class="dev-label">Юзер</span>${
    DEV_USERS.map(u => `<button type="button" data-dev="user:${u.id}" class="${meUser?.id === u.id ? 'on' : ''}">${esc(u.name)}</button>`).join('')
  }</div><div class="dev-group"><span class="dev-label">Экран</span>${
    DEV_FRAMES.map(([id, lbl]) => `<button type="button" data-dev="frame:${id}" class="${devFrame === id ? 'on' : ''}">${esc(lbl)}</button>`).join('')
  }</div>`;

  const stageWrap = root.parentElement;
  let chrome = stageWrap?.querySelector('.tg-sim-chrome');
  if (stageWrap && !chrome) {
    chrome = document.createElement('div');
    chrome.className = 'tg-sim-chrome';
    stageWrap.prepend(chrome);
    chrome.addEventListener('click', ev => {
      if (ev.target.closest('button') && !busy && stack.length > 1) back();
    });
  }
  if (chrome) {
    const canBack = stack.length > 1;
    chrome.innerHTML = `<button type="button">${canBack ? '‹ Назад' : 'Закрыть'}</button><span>Collector Mini App</span><span class="tg-sim-dots">•••</span>`;
  }
}

function render(scrollPos = null) {
  const p = route();
  if (!p) return;
  const inside = stack.length > 1;
  const showNav = !inside && ['home', 'balance', 'history'].includes(p.view);
  const priorPickScroll = stage.querySelector('.pick')?.scrollLeft || 0;
  const detailsOpen = stage.querySelector('details')?.open;

  let title = VIEWS[p.view][0];
  if (p.view === 'expense' && p.editId) title = 'Изменить расход';
  if (p.view === 'bill') {
    const b = billById(p.id);
    if (b) title = b.kind === 'expense' ? 'Расход' : 'Чек';
  }
  if (p.view === 'edit' && !p.billId) title = 'Новый чек';

  const bodyHtml = VIEWS[p.view][1](p);
  stage.innerHTML = header(title, inside) + `<main class="${showNav ? '' : 'bottom'}">${bodyHtml}</main>` + (showNav ? footer() : '');
  syncDevChrome();

  if (inside) tg?.BackButton?.show(); else tg?.BackButton?.hide();
  const scrollTarget = (devMode && devFrame !== 'full') ? root : window;
  if (scrollPos != null) scrollTarget.scrollTo(0, scrollPos);
  else {
    const pick = stage.querySelector('.pick');
    if (pick) pick.scrollLeft = priorPickScroll;
    const det = stage.querySelector('details');
    if (det && detailsOpen) det.open = true;
  }
}

function cleanupPage(p) {
  if (p?.url) URL.revokeObjectURL(p.url);
  if (p?.photoUrl) URL.revokeObjectURL(p.photoUrl);
}
function replace(nextStack) {
  stack.forEach(cleanupPage);
  stack = nextStack;
  render(0);
}
function go(view, extra = {}) {
  if (route()) route().scroll = (devMode && devFrame !== 'full') ? root.scrollTop : window.scrollY;
  stack.push({view, ...extra});
  render(0);
}
function tab(view) { replace([{view}]); }
function back() {
  if (stack.length < 2) return;
  cleanupPage(stack.pop());
  render(route().scroll || 0);
}

function launchScreen(text, retryBtn = true) {
  stage.innerHTML = `<main class="first center">${logo}<h1>Collector</h1><p>${esc(text)}</p>
    ${retryBtn ? action('retryAuth', 'Обновить', 'RotateCcw') : ''}</main>`;
}

// ── Boot & Sync ──────────────────────────────────────────────────────────
async function openRoom(roomId, {focusBillId = null} = {}) {
  setBusy(true);
  try {
    const data = await apiFetch('/api/rooms/' + encodeURIComponent(roomId));
    applyRoomState(data);
    try { localStorage.setItem('collector_last_room', roomId); } catch {}
    if (focusBillId && billById(focusBillId)) {
      replace([{view: 'home'}, {view: 'bill', id: focusBillId, personId: roomState.myMemberId, viewMode: 0}]);
    } else {
      tab('home');
    }
  } catch (err) {
    notify(err.message);
    replace([{view: 'rooms'}]);
  } finally { setBusy(false); }
}

async function boot(devUserId = null) {
  const isLocalhost = ['127.0.0.1', 'localhost'].includes(location.hostname);
  if (!tg?.initData && !isLocalhost) {
    launchScreen('Откройте Collector через бота в Telegram (команда /start в личке).', false);
    return;
  }
  setBusy(true);
  launchScreen('Открываю Collector…', false);
  try {
    let data;
    if (tg?.initData) {
      data = await apiFetch('/api/auth', {
        method: 'POST',
        headers: {'X-Telegram-Init-Data': tg.initData, 'X-Launch': launchParam},
      });
    } else {
      let chosenId = devUserId;
      if (!chosenId) {
        try { chosenId = Number(localStorage.getItem('collector_dev_uid')) || 1001; } catch { chosenId = 1001; }
      }
      const u = DEV_USERS.find(x => x.id === chosenId) || DEV_USERS[0];
      try { localStorage.setItem('collector_dev_uid', String(u.id)); } catch {}
      data = await apiFetch('/api/dev-auth', {
        method: 'POST',
        body: {userId: u.id, name: u.name, launch: launchParam},
      });
    }
    devMode = Boolean(data.devMode);
    sessionToken = data.token;
    meUser = data.user;
    botUsername = data.botUsername || '';
    rooms = data.rooms || [];
    orphanDrafts = data.orphanDrafts || [];
    disconnectStream();
    pendingClaims.clear();
    roomState = null;

    if (data.invite) {
      replace([{view: 'invite', invite: data.invite}]);
    } else if (data.focusBill && data.focusBill.roomId == null) {
      replace([{view: 'rooms'}, {view: 'bill', id: data.focusBill.id}]);
    } else if (data.focusRoomId) {
      setBusy(false);
      return openRoom(data.focusRoomId, {focusBillId: data.focusBill?.id || null});
    } else if (rooms.length === 1 && !orphanDrafts.length) {
      setBusy(false);
      return openRoom(rooms[0].id);
    } else {
      let lastId = null;
      try { lastId = localStorage.getItem('collector_last_room'); } catch {}
      if (lastId && rooms.some(r => r.id === lastId) && !orphanDrafts.length) {
        setBusy(false);
        return openRoom(lastId);
      }
      replace([{view: 'rooms'}]);
    }
  } catch (err) {
    launchScreen(tg?.initData ? (err.message || 'Не удалось войти.') : 'Откройте Collector через бота в Telegram (команда /start в личке).', Boolean(tg?.initData));
  } finally { setBusy(false); }
}

function disconnectStream() {
  clearTimeout(streamSyncTimer);
  streamSyncTimer = null;
  if (roomStream) {
    roomStream.close();
    roomStream = null;
  }
  streamRoomId = null;
}

function connectStream(roomId) {
  if (typeof EventSource === 'undefined' || !sessionToken || !roomId || document.hidden) return;
  if (roomStream && streamRoomId === roomId && roomStream.readyState !== 2) return;
  disconnectStream();
  streamRoomId = roomId;
  const url = `/api/rooms/${encodeURIComponent(roomId)}/stream?token=${encodeURIComponent(sessionToken)}`;
  const es = new EventSource(url);
  roomStream = es;
  es.onmessage = () => {
    if (roomStream !== es || pendingClaims.size > 0) return;
    clearTimeout(streamSyncTimer);
    streamSyncTimer = setTimeout(() => syncRoom(true), 120);
  };
  es.onerror = () => {
    if (roomStream !== es) return;
    es.close();
    roomStream = null;
    streamRoomId = null;
  };
}

async function syncRoom(force = false) {
  if (!roomState || busy || polling || document.hidden || pendingClaims.size > 0) return;
  const p = route();
  if (!p || !['home', 'balance', 'history', 'bill', 'dish'].includes(p.view)) return;
  if (!force && Date.now() - lastRefresh < (roomStream ? 20000 : (p.view === 'bill' ? 4000 : 15000))) return;
  const ctrl = new AbortController();
  polling = ctrl;
  lastRefresh = Date.now();
  try {
    const data = await apiFetch('/api/rooms/' + encodeURIComponent(roomState.room.id), {signal: ctrl.signal});
    if (polling !== ctrl) return;
    applyRoomState(data);
    render();
  } catch {}
  finally { if (polling === ctrl) polling = null; }
}

// ── Optimistic Claim Update (instant, conflict-free, rapid-click safe!) ──
function optimisticSetClaim(billId, itemId, memberId, nextWeight) {
  const b = billById(billId);
  if (!b) return;
  const item = b.items.find(i => i.id === itemId);
  if (!item || item.amount <= 0) return;

  const weight = Math.max(0, nextWeight);
  const key = `${billId}:${itemId}:${memberId}`;
  const seq = ++claimSeq;
  pendingClaims.set(key, {seq, billId, itemId, memberId, weight});

  const idx = item.claims.findIndex(c => c.memberId === memberId);
  if (weight <= 0) {
    if (idx >= 0) item.claims.splice(idx, 1);
  } else if (idx >= 0) {
    item.claims[idx].weight = weight;
  } else {
    item.claims.push({memberId, weight});
  }
  recomputeLocalBill(b);
  render();

  apiFetch(`/api/bills/${encodeURIComponent(billId)}/claim`, {
    method: 'POST',
    body: {itemId, memberId, weight},
  }).then(res => {
    if (pendingClaims.get(key)?.seq === seq) pendingClaims.delete(key);
    applyRoomState(res);
    render();
  }).catch(err => {
    if (pendingClaims.get(key)?.seq === seq) pendingClaims.delete(key);
    syncRoom(true);
    notify(err.message);
  });
}

// ── Action Handler ───────────────────────────────────────────────────────
async function handleAction(parts) {
  const [cmd, a, b, c, d] = parts;
  const p = route();

  if (cmd === 'retryAuth') return boot();
  if (cmd === 'devSwitch') { sessionToken = null; return boot(Number(a)); }
  if (cmd === 'back') return back();
  if (cmd === 'tab') return tab(a);
  if (cmd === 'theme') { appearance = appearance === 'dark' ? 'light' : 'dark'; applyTheme(); return render(); }
  if (cmd === 'sbp') {
    const s = meUser?.sbp || {phone: '', bank: '', note: ''};
    return go('sbp', {phone: s.phone, bank: s.bank, note: s.note});
  }
  if (cmd === 'openRooms') {
    disconnectStream();
    setBusy(true);
    try {
      const data = await apiFetch('/api/me');
      meUser = data.user; rooms = data.rooms; orphanDrafts = data.orphanDrafts;
      replace([{view: 'rooms'}]);
    } catch (err) { notify(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'selectRoom') return openRoom(a);
  if (cmd === 'roomsTab') { p.formTab = Number(a); return render(); }
  if (cmd === 'openOrphan') return go('bill', {id: a});

  if (cmd === 'acceptInvite' || cmd === 'claimGuest') {
    setBusy(true);
    try {
      const payload = {inviteCode: p.invite.inviteCode};
      if (cmd === 'claimGuest') payload.claimGuestId = Number(a);
      const data = await apiFetch('/api/rooms/join', {method: 'POST', body: payload});
      applyRoomState(data);
      notify('Вы в комнате «' + data.room.title + '»');
      tab('home');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }

  if (cmd === 'assignRoom') {
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}/assign-room`, {method: 'POST', body: {roomId: b}});
      orphanDrafts = orphanDrafts.filter(x => x.id !== a);
      applyRoomState(data);
      replace([{view: 'home'}, {view: 'bill', id: a, personId: roomState.myMemberId, viewMode: 0}]);
      notify('Чек добавлен в комнату');
    } catch (err) { notify(err.message); }
    finally { setBusy(false); }
    return;
  }

  if (!roomState) return;

  if (cmd === 'members') return go('members', {roomTitle: roomState.room.title, guestName: ''});
  if (cmd === 'copyInvite') {
    const url = botUsername ? `https://t.me/${botUsername}?startapp=join_${roomState.room.inviteCode}` : roomState.room.inviteCode;
    return copyText(url, 'Ссылка-приглашение скопирована');
  }
  if (cmd === 'shareInvite') {
    const url = `https://t.me/${botUsername}?startapp=join_${roomState.room.inviteCode}`;
    const shareUrl = `https://t.me/share/url?url=${encodeURIComponent(url)}&text=${encodeURIComponent('Присоединяйся к комнате «' + roomState.room.title + '» в Collector')}`;
    if (tg?.openTelegramLink) tg.openTelegramLink(shareUrl); else window.open(shareUrl, '_blank');
    return;
  }
  if (cmd === 'toggleSimplify') {
    setBusy(true);
    try {
      const data = await apiFetch('/api/rooms/' + encodeURIComponent(roomState.room.id), {
        method: 'PATCH', body: {simplifyDebts: !roomState.room.simplifyDebts},
      });
      applyRoomState(data);
      render();
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'unlinkChat') {
    setBusy(true);
    try {
      const data = await apiFetch('/api/rooms/' + encodeURIComponent(roomState.room.id), {
        method: 'PATCH', body: {unlinkChat: true},
      });
      applyRoomState(data);
      notify('Групповой чат отвязан');
      render();
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }

  // Expense form actions
  if (cmd === 'newExpense') {
    const allIds = roomState.members.map(m => m.id);
    return go('expense', {
      value: '', title: '', payerMemberId: roomState.myMemberId, splitMode: 'equal',
      selected: [...allIds], weights: Object.fromEntries(allIds.map(id => [id, 1])),
      exacts: {}, notifyChat: false,
    });
  }
  if (cmd === 'editExpense') {
    const bill = billById(a);
    if (!bill) return;
    const sel = bill.splits.map(s => s.memberId);
    const weights = Object.fromEntries(roomState.members.map(m => [m.id, 1]));
    const exacts = {};
    for (const s of bill.splits) {
      weights[s.memberId] = s.weight || 1;
      exacts[s.memberId] = fieldAmount(s.exactAmount ?? s.computedAmount);
    }
    return go('expense', {
      editId: bill.id, value: fieldAmount(bill.total), title: bill.title,
      payerMemberId: bill.payerMemberId, splitMode: bill.splitMode,
      selected: sel, weights, exacts, notifyChat: false,
      hadPhoto: Boolean(bill.hasPhoto), removePhoto: false, photoFile: null, photoUrl: null,
    });
  }
  if (cmd === 'expPickPhoto') {
    const input = root.querySelector('#gallery');
    picker = {input, route: p, mode: 'expense'};
    input.value = '';
    input.click();
    return;
  }
  if (cmd === 'expClearPhoto') {
    if (p.photoUrl) URL.revokeObjectURL(p.photoUrl);
    p.photoFile = null;
    p.photoUrl = null;
    p.removePhoto = true;
    return render();
  }
  if (cmd === 'expMode') {
    p.splitMode = ['equal', 'shares', 'exact'][Number(a)];
    if (p.splitMode === 'exact') p.selected = roomState.members.map(m => m.id);
    return render();
  }
  if (cmd === 'expToggle') {
    const id = Number(a);
    p.selected = p.selected.includes(id) ? p.selected.filter(x => x !== id) : [...p.selected, id];
    return render();
  }
  if (cmd === 'expToggleAll') {
    p.selected = p.selected.length === roomState.members.length ? [] : roomState.members.map(m => m.id);
    return render();
  }
  if (cmd === 'expShare') {
    const id = Number(a), delta = Number(b);
    const cur = p.weights[id] || 1;
    p.weights[id] = Math.max(1, Math.min(99, cur + delta));
    return render();
  }

  // Receipt camera / gallery / manual
  if (cmd === 'newReceipt') return go('bills');
  if (cmd === 'camera' || cmd === 'gallery') {
    const input = root.querySelector('#' + cmd);
    picker = {input, route: p};
    input.value = '';
    input.click();
    return;
  }
  if (cmd === 'runScan') {
    p.pending = true;
    render(0);
    setBusy(true);
    try {
      const data = await apiFetch('/api/scan', {
        method: 'POST', rawBody: p.file, contentType: p.file.type,
        headers: {'X-Room-Id': roomState.room.id}, timeout: 120000,
      });
      applyRoomState(data);
      replace([{view: 'home'}, {view: 'bill', id: data.bill.id, personId: roomState.myMemberId, viewMode: 0}]);
      notify(data.duplicate ? 'Этот чек уже был загружен' : (data.bill.source === 'fns' ? 'Чек загружен из ФНС ✓' : 'Чек распознан'));
    } catch (err) {
      p.pending = false;
      render(0);
      warn(err.message);
    } finally { setBusy(false); }
    return;
  }
  if (cmd === 'manualReceipt') {
    return go('edit', {billId: null, title: 'Чек', lines: [{name: '', amount: ''}, {name: '', amount: ''}], adjStr: '', hasPhoto: false});
  }
  if (cmd === 'openBill') {
    return go('bill', {id: a, personId: roomState.myMemberId, viewMode: 0});
  }
  if (cmd === 'refreshBill') {
    setBusy(true);
    try {
      const data = await apiFetch('/api/rooms/' + encodeURIComponent(roomState.room.id));
      applyRoomState(data);
      render();
      notify('Обновлено');
    } catch (err) { notify(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'billSubView') { p.viewMode = Number(a); return render(); }
  if (cmd === 'billPerson') { p.personId = Number(a); return render(); }
  if (cmd === 'openDish') return go('dish', {billId: a, itemId: Number(b)});

  if (cmd === 'toggleClaim') {
    const bill = billById(a), itId = Number(b), memId = Number(c);
    const it = bill?.items.find(x => x.id === itId);
    const cur = it?.claims.find(x => x.memberId === memId)?.weight || 0;
    return optimisticSetClaim(a, itId, memId, cur > 0 ? 0 : 1);
  }
  if (cmd === 'stepClaim') {
    return optimisticSetClaim(a, Number(b), Number(c), Number(d));
  }

  if (cmd === 'billMode') {
    const billId = a, nextMode = Number(b) === 0 ? 'items' : 'equal';
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(billId)}`, {method: 'PATCH', body: {splitMode: nextMode}});
      applyRoomState(data);
      render();
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'toggleEq' || cmd === 'toggleEqAll') {
    const bill = billById(a);
    if (!bill) return;
    let ids = bill.splits.map(s => s.memberId);
    if (cmd === 'toggleEqAll') ids = ids.length === roomState.members.length ? [roomState.myMemberId] : roomState.members.map(m => m.id);
    else {
      const tid = Number(b);
      ids = ids.includes(tid) ? ids.filter(x => x !== tid) : [...ids, tid];
      if (!ids.length) return warn('Должен остаться хотя бы один участник.');
    }
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}`, {
        method: 'PATCH', body: {splitMode: 'equal', splits: ids.map(id => ({memberId: id}))},
      });
      applyRoomState(data);
      render();
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'tipPct' || cmd === 'tipGap' || cmd === 'tipCustom') {
    const bill = billById(a);
    if (!bill) return;
    let adj = 0, label = '';
    if (cmd === 'tipPct') {
      const pct = Number(b);
      adj = pct ? Math.round(bill.subtotal * pct / 100) : 0;
      label = pct ? `Чаевые ${pct}%` : '';
    } else if (cmd === 'tipGap') {
      adj = Number(b);
      label = adj > 0 ? 'Чаевые / доплата' : 'Скидка';
    } else {
      const raw = prompt('Введите сумму чаевых (например, 500) или скидки со знаком минус (например, -300):', fieldAmount(bill.adjustmentAmount || 0));
      if (raw === null) return;
      const parsed = parseRubles(raw, {allowZero: true, allowNegative: true});
      if (parsed === null) return warn('Некорректная сумма.');
      adj = parsed;
      label = adj > 0 ? 'Чаевые' : (adj < 0 ? 'Скидка' : '');
    }
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}`, {
        method: 'PATCH', body: {adjustmentAmount: adj, adjustmentLabel: label},
      });
      applyRoomState(data);
      render();
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'restoreItem') {
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}`, {
        method: 'PATCH', body: {restoreItemId: Number(b)},
      });
      applyRoomState(data);
      render();
      notify('Позиция возвращена в чек');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }

  // Edit receipt items
  if (cmd === 'editReceipt') {
    const bill = billById(a);
    if (!bill) return;
    return go('edit', {
      billId: bill.id, title: bill.title, hasPhoto: bill.hasPhoto,
      adjStr: bill.adjustmentAmount ? fieldAmount(bill.adjustmentAmount) : '',
      lines: bill.items.length ? bill.items.map(i => ({id: i.id, name: i.name, note: i.note || '', amount: fieldAmount(i.amount)})) : [{name: '', amount: ''}],
    });
  }
  if (cmd === 'addEditLine') { p.lines.push({name: '', amount: ''}); render(); return; }
  if (cmd === 'removeEditLine') {
    p.lines.splice(Number(a), 1);
    if (!p.lines.length) p.lines.push({name: '', amount: ''});
    return render();
  }
  if (cmd === 'saveReceiptEdit') {
    const cleanItems = p.lines
      .filter(l => l.name.trim() || l.amount.trim())
      .map(l => ({id: l.id, name: l.name.trim(), note: l.note || '', amount: parseRubles(l.amount, {allowZero: true})}));
    if (!cleanItems.length || cleanItems.some(i => !i.name || i.amount == null)) {
      return warn('Заполните название и сумму каждой позиции.');
    }
    const adj = p.adjStr.trim() ? parseRubles(p.adjStr, {allowZero: true, allowNegative: true}) : 0;
    if (adj === null) return warn('Проверьте сумму чаевых/скидки.');
    const title = (p.title || '').trim() || 'Чек';
    setBusy(true);
    try {
      if (p.billId) {
        const data = await apiFetch(`/api/bills/${encodeURIComponent(p.billId)}`, {
          method: 'PATCH', body: {title, items: cleanItems, adjustmentAmount: adj},
        });
        applyRoomState(data);
        back();
        notify('Чек обновлён');
      } else {
        const data = await apiFetch(`/api/rooms/${encodeURIComponent(roomState.room.id)}/receipts/manual`, {
          method: 'POST', body: {title, items: cleanItems, adjustmentAmount: adj},
        });
        applyRoomState(data);
        replace([{view: 'home'}, {view: 'bill', id: data.bill.id, personId: roomState.myMemberId, viewMode: 0}]);
        notify('Чек создан');
      }
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }

  if (cmd === 'commitBill') {
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}/commit`, {method: 'POST', body: {}});
      applyRoomState(data);
      tab('balance');
      notify('Записано в баланс ✓');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'reopenBill') {
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}/reopen`, {method: 'POST', body: {}});
      applyRoomState(data);
      render();
      notify('Чек возвращён в черновик');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'deleteBill') {
    if (!confirm('Удалить эту запись? Баланс пересчитается автоматически.')) return;
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(a)}`, {method: 'DELETE'});
      applyRoomState(data);
      notify('Удалено');
      if (roomState) tab('home'); else replace([{view: 'rooms'}]);
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'shareChat') {
    setBusy(true);
    try {
      await apiFetch(`/api/bills/${encodeURIComponent(a)}/share-chat`, {method: 'POST', body: {}});
      notify('Отправлено в чат');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'notifyBill') {
    const bill = billById(a);
    if (!bill) return;
    const claimedMids = new Set(bill.items.flatMap(it => it.claims.map(c => c.memberId)));
    const eligible = orderedMembers().filter(m => m.id !== roomState.myMemberId && !m.isGuest);
    const unclaimed = eligible.filter(m => !claimedMids.has(m.id));
    const selected = (unclaimed.length ? unclaimed : eligible).map(m => m.id);
    return go('inviteBill', {billId: a, selected, message: '', result: null});
  }
  if (cmd === 'invBillToggle') {
    const id = Number(a);
    p.selected = p.selected.includes(id) ? p.selected.filter(x => x !== id) : [...p.selected, id];
    return render();
  }
  if (cmd === 'invBillToggleAll') {
    const ids = orderedMembers().filter(m => m.id !== roomState.myMemberId && !m.isGuest).map(m => m.id);
    p.selected = p.selected.length === ids.length ? [] : ids;
    return render();
  }
  if (cmd === 'copyBillLink') {
    const url = botUsername
      ? `https://t.me/${botUsername}?startapp=bill_${a}`
      : `${location.origin}/?launch=bill_${a}`;
    return copyText(url, 'Ссылка на чек скопирована');
  }
  if (cmd === 'photo') {
    const bid = a || p.billId || p.id;
    setBusy(true);
    try {
      const blob = await apiFetch(`/api/bills/${encodeURIComponent(bid)}/photo`);
      go('photo', {url: URL.createObjectURL(blob), zoom: false});
    } catch (err) { notify(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'zoom') { p.zoom = !p.zoom; return render(); }

  // Balances & settlements
  if (cmd === 'balFilter' || cmd === 'histFilter') { p.filter = Number(a); return render(); }
  if (cmd === 'openPair') {
    const amt = Number(c);
    return go('pair', {from: Number(a), to: Number(b), debtAmount: amt, amountStr: fieldAmount(amt), note: ''});
  }
  if (cmd === 'openRemind') {
    const meId = roomState.myMemberId;
    const debtors = roomState.balances.debts.filter(d => d.to === meId && !member(d.from).isGuest);
    const singleId = a ? Number(a) : null;
    const selected = singleId ? [singleId] : debtors.map(d => d.from);
    return go('remind', {selected, message: '', result: null});
  }
  if (cmd === 'remindToggle') {
    const id = Number(a);
    p.selected = p.selected.includes(id) ? p.selected.filter(x => x !== id) : [...p.selected, id];
    return render();
  }
  if (cmd === 'remindToggleAll') {
    const meId = roomState.myMemberId;
    const ids = roomState.balances.debts.filter(d => d.to === meId && !member(d.from).isGuest).map(d => d.from);
    p.selected = p.selected.length === ids.length ? [] : ids;
    return render();
  }
  if (cmd === 'copySbp') return copyText(a, 'Номер СБП скопирован');
  if (cmd === 'submitSettle') {
    const amt = parseRubles(p.amountStr);
    if (!amt) return warn('Укажите сумму возврата больше нуля.');
    setBusy(true);
    try {
      const data = await apiFetch(`/api/rooms/${encodeURIComponent(roomState.room.id)}/settlements`, {
        method: 'POST', body: {fromMemberId: p.from, toMemberId: p.to, amount: amt, note: p.note || ''},
      });
      applyRoomState(data);
      tab('balance');
      notify(data.settlement.status === 'confirmed' ? 'Возврат учтён ✓' : 'Запрос отправлен получателю');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (cmd === 'openSettlement') return go('settlement', {id: a});
  if (cmd === 'confirmSettle' || cmd === 'rejectSettle' || cmd === 'deleteSettle') {
    const actionName = cmd === 'confirmSettle' ? 'confirm' : (cmd === 'rejectSettle' ? 'reject' : 'delete');
    setBusy(true);
    try {
      const data = await apiFetch(`/api/settlements/${encodeURIComponent(a)}/respond`, {method: 'POST', body: {action: actionName}});
      applyRoomState(data);
      if (route().view === 'settlement') back(); else render();
      notify(actionName === 'confirm' ? 'Перевод подтверждён ✓' : 'Обновлено');
    } catch (err) { notify(err.message); }
    finally { setBusy(false); }
    return;
  }
}

// ── DOM Events ───────────────────────────────────────────────────────────
stage.addEventListener('click', ev => {
  const el = ev.target.closest('button[data-act]');
  if (!el || el.disabled || busy) return;
  handleAction(el.dataset.act.split(':'));
});

stage.addEventListener('change', async ev => {
  const el = ev.target, p = route();
  if (!p) return;
  if (el.dataset.billPayer && roomState) {
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(el.dataset.billPayer)}`, {
        method: 'PATCH', body: {payerMemberId: Number(el.value)},
      });
      applyRoomState(data);
      render();
    } catch (err) { notify(err.message); }
    finally { setBusy(false); }
  }
  if (p.view === 'expense') {
    if (el.name === 'payer') p.payerMemberId = Number(el.value);
    if (el.name === 'notifyChat') p.notifyChat = el.checked;
  }
});

stage.addEventListener('input', ev => {
  const el = ev.target, p = route();
  if (!p) return;
  const errBox = stage.querySelector('.err');
  if (errBox) errBox.textContent = '';

  if (p.view === 'rooms') {
    if (el.name === 'roomTitle') p.newTitle = el.value;
    if (el.name === 'inviteCode') p.joinCode = el.value;
  } else if (p.view === 'expense') {
    if (el.name === 'amount') p.value = el.value;
    if (el.name === 'title') p.title = el.value;
    if (el.dataset.expExact != null) p.exacts[Number(el.dataset.expExact)] = el.value;
    // Update summary text without wiping focused input
    const summaryEl = stage.querySelector('#expSummary');
    if (summaryEl) {
      const total = parseRubles(p.value) || 0;
      if (p.splitMode === 'exact') {
        const entered = roomState.members.reduce((acc, m) => acc + (parseRubles(p.exacts[m.id], {allowZero: true}) || 0), 0);
        const diff = total - entered;
        summaryEl.textContent = !total ? 'Укажите общую сумму' : (diff === 0 ? 'Суммы совпадают ✓' : (diff > 0 ? `Осталось: ${money(diff)}` : `Перебор: ${money(-diff)}`));
      } else if (total && p.selected.length) {
        summaryEl.textContent = `${money(total)} на ${p.selected.length} чел.`;
      }
    }
  } else if (p.view === 'edit') {
    if (el.name === 'editTitle') p.title = el.value;
    if (el.name === 'editAdj') p.adjStr = el.value;
    if (el.dataset.editLine != null) p.lines[Number(el.dataset.editLine)][el.dataset.part] = el.value;
    const totEl = stage.querySelector('#editTotalVal');
    if (totEl) {
      const s = p.lines.reduce((acc, l) => acc + (parseRubles(l.amount, {allowZero: true}) || 0), 0);
      const a = parseRubles(p.adjStr, {allowZero: true, allowNegative: true}) || 0;
      totEl.textContent = money(Math.max(0, s + a));
    }
  } else if (p.view === 'pair') {
    if (el.name === 'settleAmount') p.amountStr = el.value;
    if (el.name === 'settleNote') p.note = el.value;
  } else if (p.view === 'remind') {
    if (el.name === 'remindMsg') p.message = el.value;
  } else if (p.view === 'inviteBill') {
    if (el.name === 'invBillMsg') p.message = el.value;
  } else if (p.view === 'members') {
    if (el.name === 'guestName') p.guestName = el.value;
    if (el.name === 'roomTitle') p.roomTitle = el.value;
  } else if (p.view === 'sbp') {
    if (el.name === 'phone') p.phone = el.value;
    if (el.name === 'bank') p.bank = el.value;
    if (el.name === 'note') p.note = el.value;
  }
});

stage.addEventListener('submit', async ev => {
  ev.preventDefault();
  if (busy) return;
  const form = ev.target, p = route();

  if (form.id === 'createRoomForm') {
    const title = (p.newTitle || '').trim();
    if (!title) return warn('Введите название комнаты.');
    setBusy(true);
    try {
      const data = await apiFetch('/api/rooms', {method: 'POST', body: {title}});
      applyRoomState(data);
      tab('home');
      notify('Комната создана');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'joinCodeForm') {
    const raw = (p.joinCode || '').trim();
    const code = raw.includes('join_') ? raw.split('join_').pop().split(/[&#?\s]/)[0] : raw;
    if (!code) return warn('Вставьте код или ссылку приглашения.');
    setBusy(true);
    try {
      const data = await apiFetch('/api/rooms/join', {method: 'POST', body: {inviteCode: code}});
      applyRoomState(data);
      tab('home');
      notify('Вы присоединились к комнате');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'expenseForm') {
    const total = parseRubles(p.value);
    const title = (p.title || '').trim();
    if (!total) return warn('Введите сумму больше нуля.');
    if (!title) return warn('Укажите название расхода.');
    let splits = [];
    if (p.splitMode === 'equal') {
      if (!p.selected.length) return warn('Выберите участников.');
      splits = p.selected.map(id => ({memberId: id}));
    } else if (p.splitMode === 'shares') {
      if (!p.selected.length) return warn('Выберите участников.');
      splits = p.selected.map(id => ({memberId: id, weight: p.weights[id] || 1}));
    } else {
      splits = roomState.members.map(m => ({memberId: m.id, exactAmount: parseRubles(p.exacts[m.id], {allowZero: true}) || 0}));
      if (sum(splits.map(s => s.exactAmount)) !== total) return warn('Сумма долей должна совпадать с общей суммой.');
    }
    setBusy(true);
    try {
      let data;
      if (p.editId) {
        data = await apiFetch(`/api/bills/${encodeURIComponent(p.editId)}`, {
          method: 'PATCH', body: {title, total, payerMemberId: p.payerMemberId, splitMode: p.splitMode, splits},
        });
      } else {
        data = await apiFetch(`/api/rooms/${encodeURIComponent(roomState.room.id)}/expenses`, {
          method: 'POST', body: {title, total, payerMemberId: p.payerMemberId, splitMode: p.splitMode, splits, commit: true, notifyChat: p.notifyChat},
        });
      }
      const billId = data.bill?.id || p.editId;
      if (billId && p.photoFile) {
        data = await apiFetch(`/api/bills/${encodeURIComponent(billId)}/photo`, {
          method: 'POST', rawBody: p.photoFile, contentType: p.photoFile.type,
        });
      } else if (billId && p.hadPhoto && p.removePhoto) {
        data = await apiFetch(`/api/bills/${encodeURIComponent(billId)}/photo`, {method: 'DELETE'});
      }
      applyRoomState(data);
      tab('home');
      notify(p.editId ? 'Расход обновлён ✓' : 'Расход записан ✓');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'addGuestForm') {
    const name = (p.guestName || '').trim();
    if (!name) return warn('Введите имя гостя.');
    setBusy(true);
    try {
      const data = await apiFetch(`/api/rooms/${encodeURIComponent(roomState.room.id)}/guests`, {method: 'POST', body: {name}});
      applyRoomState(data);
      p.guestName = '';
      render();
      notify('Гость добавлен');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'renameRoomForm') {
    const title = (p.roomTitle || '').trim();
    if (!title) return warn('Введите название.');
    setBusy(true);
    try {
      const data = await apiFetch(`/api/rooms/${encodeURIComponent(roomState.room.id)}`, {method: 'PATCH', body: {title}});
      applyRoomState(data);
      render();
      notify('Название обновлено');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'inviteBillForm') {
    if (!p.selected.length) return warn('Выберите хотя бы одного участника.');
    setBusy(true);
    try {
      const data = await apiFetch(`/api/bills/${encodeURIComponent(p.billId)}/notify-members`, {
        method: 'POST', body: {memberIds: p.selected, message: (p.message || '').trim()},
      });
      p.result = data;
      render();
      if (data.sent.length) notify(`Отправлено: ${data.sent.length}`);
      else if (data.failed.length) warn('Не удалось отправить');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'remindForm') {
    if (!p.selected.length) return warn('Выберите хотя бы одного должника.');
    setBusy(true);
    try {
      const data = await apiFetch(`/api/rooms/${encodeURIComponent(roomState.room.id)}/remind`, {
        method: 'POST', body: {memberIds: p.selected, message: (p.message || '').trim()},
      });
      p.result = data;
      render();
      if (data.sent.length) notify(`Отправлено: ${data.sent.length}`);
      else if (data.failed.length) warn('Не удалось отправить');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
    return;
  }
  if (form.id === 'sbpForm') {
    setBusy(true);
    try {
      const data = await apiFetch('/api/profile/sbp', {method: 'POST', body: {phone: p.phone, bank: p.bank, note: p.note}});
      meUser = data.user;
      if (roomState) {
        const refreshed = await apiFetch('/api/rooms/' + encodeURIComponent(roomState.room.id));
        applyRoomState(refreshed);
      }
      back();
      notify('Реквизиты СБП сохранены');
    } catch (err) { warn(err.message); }
    finally { setBusy(false); }
  }
});

root.querySelectorAll('input[type="file"]').forEach(input => {
  input.addEventListener('change', () => {
    const file = input.files[0];
    input.value = '';
    if (!file || !picker || picker.input !== input) return;
    const ctx = picker;
    picker = null;
    if (!file.size || file.size > 10 * 1024 * 1024) return warn('Выберите фото до 10 МБ.');
    if (!['image/jpeg', 'image/png', 'image/webp'].includes(file.type)) return warn('Поддерживаются JPEG, PNG и WebP.');
    if (ctx.mode === 'expense' && route() === ctx.route) {
      if (ctx.route.photoUrl) URL.revokeObjectURL(ctx.route.photoUrl);
      ctx.route.photoFile = file;
      ctx.route.photoUrl = URL.createObjectURL(file);
      ctx.route.removePhoto = false;
      return render();
    }
    go('upload', {file, url: URL.createObjectURL(file), pending: false});
  });
});

root.addEventListener('keydown', e => { if (e.key === 'Escape' && !busy) back(); });
document.addEventListener('visibilitychange', () => {
  if (document.hidden) disconnectStream();
  else {
    if (roomState) connectStream(roomState.room.id);
    syncRoom(true);
  }
});
tg?.BackButton?.onClick(() => { if (!busy) back(); });

applyTheme();
tg?.ready?.();
tg?.expand?.();
boot();
setInterval(syncRoom, 5000);
})();
