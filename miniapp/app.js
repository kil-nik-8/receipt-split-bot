(() => {
'use strict';

const tg = window.Telegram?.WebApp;
const launch = new URLSearchParams(location.search).get('launch') || tg?.initDataUnsafe?.start_param || '';
const root = document.getElementById('collector-mini');
const stage = root.querySelector('#collector-screen');
const status = root.querySelector('#collector-status');
let state = null;
let names = new Map();
let ids = [];
let stack = [];
let polling = null;
let lastRefresh = 0;
let picker = null;
let busy = false;
let appearance = tg?.colorScheme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
const route = () => stack.at(-1);
const bill = id => state.drafts.find(b => b.id === id);
const owner = b => b.owner === state.me;
const name = id => names.get(id) || 'Участник ' + Number(id);
const me = id => id === state.me ? 'Вы' : name(id);
const label = id => name(id) + (id === state.me ? ' · Вы' : '');
const paidBy = id => id === state.me ? 'Платили вы' : 'Плательщик — ' + name(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
})[c]);
const groupCurrency = () => state.groupCurrency || 'RUB';
const precision = code => state.currencies?.[code] ?? 2;
const unit = code => code==='RUB'?'₽':code;
function numeric(n,code,grouped=false) {
  if (n==null) return '';
  const places=precision(code), base=10**places, value=Math.abs(n);
  const fraction=value%base, whole=(value-fraction)/base;
  return (n<0?'-':'')+(grouped?whole.toLocaleString('ru-RU'):String(whole))+
    (fraction?','+String(fraction).padStart(places,'0'):'');
}
const money = (n,code=groupCurrency(),pending=false) => numeric(n,code,true)+(pending?'':' '+unit(code));
const sum = rows => rows.reduce((v,r) => v + r.amount, 0);
const sorted = users => [...new Set(users)].sort((a,b) => a-b);
const toggle = (list,id) => list.includes(id) ? list.filter(i => i !== id) : [...list,id];
const ownFirst = () => [state.me,...ids.filter(i => i !== state.me)];
const convertedShares = b => b.convertedShares ?? b.shares;
const hasDebt = b => Object.entries(convertedShares(b)).some(([id,n]) => Number(id) !== b.owner && n > 0);
function parse(value,code) {
  const match = /^(\d{1,8}|\d{1,3}(?: \d{3}){1,2})(?:[,.](\d{1,3}))?( ?₽)?$/.exec(
    value.trim().replace(/[\u00a0\u202f]/g,' '));
  if (!match||(match[3]&&code!=='RUB')) return null;
  const whole=match[1].replace(/ /g,''), places=precision(code);
  const fraction=(match[2]||'').replace(/0+$/,'');
  if (whole.length>8||fraction.length>places) return null;
  return Number(whole+fraction.padEnd(places,'0'));
}
// Only the input preview needs this split. Saved shares always come from the bot.
function split(n,people) {
  if (!n || !people.length) return {};
  const users = sorted(people);
  const base = Math.floor(n / users.length);
  return Object.fromEntries(users.map((id,i) => [id, base + (i < n % users.length ? 1 : 0)]));
}
function nonce() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return Array.from(bytes,(n,i) => ([4,6,8,10].includes(i)?'-':'') + n.toString(16).padStart(2,'0')).join('');
}
function date(seconds) {
  const d = new Date(seconds * 1000), now = new Date(), y = new Date();
  y.setDate(now.getDate() - 1);
  if (d.toDateString() === now.toDateString()) return 'Сегодня';
  if (d.toDateString() === y.toDateString()) return 'Вчера';
  return d.toLocaleDateString('ru-RU',{day:'numeric',month:'short',year:d.getFullYear()===now.getFullYear()?undefined:'numeric'});
}
function balance(after = null) {
  const pairs = new Map();
  for (const d of state.debts) {
    if (d.to === state.me) pairs.set(d.from, d.amount);
    if (d.from === state.me) pairs.set(d.to, -d.amount);
  }
  if (after) {
    for (const [user,part] of Object.entries(after)) {
      const id = Number(user);
      if (id !== state.me) pairs.set(id,(pairs.get(id)||0)+part);
    }
  }
  let incoming = 0, outgoing = 0;
  for (const n of pairs.values()) {
    if (n > 0) incoming += n;
    else outgoing -= n;
  }
  return {incoming,outgoing,net:incoming-outgoing};
}

const icon = (id,size=20) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor"
  stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><use href="#ci-${id}"/></svg>`;
function avatar(id) {
  const initials=name(id).trim().split(/\s+/).slice(0,2).map(word=>[...word][0]||'').join('').toUpperCase();
  return `<span class="avatar a${Number(id)%5}" aria-hidden="true">${esc(initials)}</span>`;
}
const disc = (id,color='',size=22) => `<span class="disc ${color}">${icon(id,size)}</span>`;
const chevron = `<span class="arrow">${icon('ChevronRight',16)}</span>`;
const button = (cmd,content,cls='',attrs='') => `<button type="button" class="${cls}" data-act="${esc(cmd)}" ${attrs}>${content}</button>`;
const circle = (cmd,id,text) => button(cmd,icon(id),'iconbtn',`aria-label="${esc(text)}"`);
const amount = (n,code,pending) => `<span class="money amount">${n==null?'—':money(n,code,pending)}</span>`;
const nameLine = (title,sub='') => `<span class="vbox grow"><span class="rowname">${esc(title)}</span>${sub?`<small>${esc(sub)}</small>`:''}</span>`;
function row(leading,title,sub,tail,act='',attrs='') {
  const content = leading + `<span class="rowbody">${nameLine(title,sub)}${tail}</span>`;
  return act ? button(act,content,'row',attrs) : `<div class="row">${content}</div>`;
}
const heading = (title,link='',act='') => `<div class="heading"><h2>${esc(title)}</h2>${link?button(act,link):''}</div>`;
const section = (content,extra='') => `<div class="sheet ${extra}">${content}</div>`;
const check = on => `<span class="check ${on?'on':''}">${on?icon('Check',16):''}</span>`;
const pressed = on => `aria-pressed="${!!on}"`;
const action = (act,title,id='',cls='primary') => button(act,(id?icon(id):'')+esc(title),'action '+cls);
const goButton = (...args) => `<div class="actions">${action(...args)}</div>`;
const segments = (key,choices,selected) => `<div class="segments">${choices.map((v,i)=>button(key+':'+i,esc(v),'',pressed(selected===i))).join('')}</div>`;
const info = str => `<div class="notice section">${esc(str)}</div>`;
const note = str => `<p class="sm safe-note">${esc(str)}</p>`;
const privateDraft = () => note('Черновик видите только вы. Итог появится в группе «'+state.groupLabel+'» после подтверждения.');
const empty = str => `<div class="empty">${esc(str)}</div>`;
const errorBox = '<div class="err" role="alert"></div>';
const missingFriends = () => ids.length > 1 ? '' : info('Попросите друзей отправить /join в группе, затем заново откройте форму.');
const nav = [['home','House','Главная'],['bills','ReceiptText','Чеки'],['balance','Wallet','Баланс'],['history','History','История']];
const logo = `<svg width="33" height="33" viewBox="0 0 36 36" aria-hidden="true">
<rect x="1" y="1" width="34" height="34" rx="11" fill="#4856f4"/>
<path d="M25.5 9.6 20.7 15l-6.1 1-3.5 5.3L7 18.5 13 9Z" fill="#b9ff9d"/>
<path d="m7 18.5 5.7-8.6 4.7 7.3 7.8.1-5.8 9.1h-7Z" fill="white"/>
<path d="m17.4 17.2 7.8.1 3.9-5.8h-7.9Z" fill="#a5baff"/></svg>`;
function header(title,inside) {
  if (route().view==='groups') {
    return `<header class="bar">${inside?circle('back','ArrowLeft','Назад'):logo}
      <h1 class="grow">${esc(title)}</h1>${circle('groups','RotateCcw','Обновить список групп')}</header>`;
  }
  if (inside) {
    const right = route().view==='bill' ? circle('refresh','RotateCcw','Обновить чек') :
      (route().view==='edit' && route().photo ? circle('photo','Image','Посмотреть фото') : '');
    return `<header class="bar">${circle('back','ArrowLeft','Назад')}<div class="vbox grow">
      <h1>${esc(title)}</h1><small class="cut">${esc(state.groupLabel)}</small></div>${right}</header>`;
  }
  const dark=appearance==='dark';
  const switcher=button('groups',`<span class="cut">${esc(state.groupLabel)}</span>${icon('ChevronRight',15)}`,
    'switcher',`aria-label="Выбрать группу. Текущая группа — ${esc(state.groupLabel)}"`);
  return `<header class="bar"><div class="brand">${logo}<div class="vbox grow"><h1>${esc(title)}</h1>${switcher}</div></div>
    ${circle('refresh','RotateCcw','Обновить') + circle('theme',dark?'Sun':'Moon',dark?'Светлая тема':'Тёмная тема')}
    ${button('members',avatar(state.me),'iconbtn','aria-label="Участники группы"')}</header>`;
}
function footer() {
  return `<nav class="foot" aria-label="Разделы">${nav.map(([page,id,text])=>button('tab:'+page,icon(id,22)+text,'',route().view===page?'aria-current="page"':'')).join('')}</nav>`;
}
function hero(clickable=true) {
  const {incoming,outgoing,net}=balance();
  const number=(net>0?'+':'')+money(net);
  const stat=(label,n,arrow)=>`<div><span>${icon(arrow,15)}${label}</span><b class="money ${money(n).length>11?'smallMoney':''}">${money(n)}</b></div>`;
  const waves=`<svg class="wave" viewBox="0 0 400 180" preserveAspectRatio="none" fill="none" aria-hidden="true">
  <path d="M130 -20C260 11 171 129 432 120" stroke="#fff" stroke-opacity=".04" stroke-width="90"/>
  ${Array.from({length:13},(_,i)=>`<path d="M${96+i*10} -60 Q${255+i*6} 12 ${240+i*7} 81 T${440+i*4} ${162-i*5}" stroke="#fff" stroke-width=".8" opacity=".10"/>`).join('')}</svg>`;
  const inside = waves+`<span class="heroTitle">Мой баланс ${clickable?icon('ChevronRight',15):''}</span>
    <span class="net money ${number.length>13?'long':number.length>9?'tight':''}">${number}</span>
    <span class="art">${root.querySelector('#cash-art').innerHTML}</span>
    <span class="totals">${stat('Мне должны',incoming,'ArrowDownLeft')+stat('Я должен',outgoing,'ArrowUpRight')}</span>`;
  return clickable?button('tab:balance',inside,'hero'):`<div class="hero">${inside}</div>`;
}


// Open and settled operations use separate identifiers.
function receiptProgress(b) {
  if (b.pendingCurrency) {
    return {bar:'',text:'Выберите валюту'};
  }
  const paid=b.items.filter(i=>i.amount>0);
  const missing=paid.filter(i=>!i.people.length);
  const filled=paid.length-missing.length;
  const percent=paid.length ? 100*filled/paid.length : 0;
  const bar=b.byItem?`<div class="track"><svg viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true"><rect width="${percent}" height="6"/></svg></div>`:'';
  const text=b.byItem?'Распределено '+filled+' из '+paid.length:
    !b.expense&&!b.canAssign?'Сверьте итог и позиции':'Поровну · '+b.people.length+' чел.';
  return {bar,text,missing};
}
function receiptDisc(b) {
  return b.expense ? disc('Wallet','leaf') : disc('Utensils','peach');
}
function ticket(b) {
  const {bar,text}=receiptProgress(b);
  return button('bill:'+b.id,`<span class="line">${receiptDisc(b)}${nameLine(b.title,paidBy(b.owner))}${amount(b.total,b.currency,b.pendingCurrency&&!b.requestedCurrency)}</span>
    ${bar}<span class="between"><span class="sm">${text}</span><span class="ticketAct">Открыть${icon('ArrowRight',16)}</span></span>`,'sheet ticket');
}
function movement(e) {
  const receiver=Number(Object.keys(e.shares)[0]);
  return me(e.payer)+' → '+me(receiver);
}
function eventRow(e) {
  const original=e.currency&&e.currency!==e.groupCurrency?' · '+money(e.originalTotal,e.currency):'';
  return row(e.payment?disc('ArrowRightLeft','leaf'):disc('Wallet','lilac'), e.payment?'Возврат долга':e.title,
    (e.payment?movement(e):paidBy(e.payer))+' · '+date(e.occurredAt||e.date)+original,
    amount(e.amount,e.groupCurrency)+chevron, 'detail:'+e.id);
}
function home() {
  const drafts=state.drafts, events=state.history.slice(0,4);
  return hero()+`<div class="actions">${action('expense','Добавить расход','Plus')+action('tab:bills','Разделить чек','ScanLine','')}</div>`+
    (drafts.length?heading('В работе',drafts.length>1?'Все '+drafts.length:'','tab:bills')+ticket(drafts[0]):'')+
    heading('Последние операции','Все'+icon('ChevronRight',16),'tab:history')+
    section(events.length?events.map(eventRow).join(''):empty('Здесь появятся подтверждённые расходы и возвраты.'))+
    missingFriends();
}
function bills() {
  return button('camera',`<span class="vbox">${icon('Camera',26)}<strong>Сфотографировать чек</strong><span>Проверить и разделить</span></span>
    ${root.querySelector('#scan-art').innerHTML}`,'hero scan-hero')+
    `<div class="actions source-actions">${action('gallery','Из галереи','Images','')+action('manual','Вручную','PencilLine','')}</div>`+
    errorBox+heading('В работе')+
    (state.scanning?info('Распознаю чек из чата. Он появится здесь автоматически.'):state.scanNotice?info(state.scanNotice):'')+
    (state.drafts.length?state.drafts.map(ticket).join(''):state.scanning?'':section(empty('Пока нет открытых чеков и расходов.')))+
    note('Фото с подписью /check и расходы из команды /expense тоже появятся здесь. Черновики видите только вы.')+
    goButton('expense','Расход без чека','Plus','');
}
function members() {
  return groupSetting()+heading(state.groupLabel)+section(ownFirst().map(id=>row(avatar(id),label(id),'','')).join(''))+
    info('Если кого-то не хватает, попросите его отправить /join в этой группе и нажмите «Обновить список».')+
    goButton('refresh','Обновить список','RotateCcw');
}
function groups(p) {
  if (!p.groups.length) {
    return section(empty('Пока нет доступных групп. Откройте /app в чате с ботом.'))+
      goButton('groups','Проверить ещё раз','RotateCcw');
  }
  const list=p.groups.map(({label:title,key},index)=>{
    const active=key===state?.groupKey;
    const initial=[...title.trim()][0]||'#';
    const badge=`<span class="avatar a${index%5}" aria-hidden="true">${esc(initial.toUpperCase())}</span>`;
    return row(badge,title,active?'Текущая группа':'',active?check(true):chevron,
      'switch:'+index,active?'aria-current="true"':'');
  }).join('');
  return section(list,'group-list')+note('У каждой группы свои чеки, баланс и история.');
}
function history(p) {
  const filter=p.filter||0;
  const events=state.history.filter(e=>!filter||e.payment===(filter===2));
  return segments('filter',['Все','Расходы','Возвраты'],filter)+section(events.map(eventRow).join('')||empty('Событий пока нет'))+
    (state.history.length===100?note('Показаны последние 100 операций группы.'):'');
}
function sharesRows(ownerId,shares,code) {
  return section([ownerId,...Object.keys(shares).map(Number).filter(x=>x!==ownerId)].map(id=>
    row(avatar(id),label(id),id===ownerId?'Доля плательщика':me(id)+' → '+me(ownerId),amount(shares[id]||0,code))).join(''),'compact');
}
const ownExpense = e => e && !e.payment && e.payer===state.me;
const canDelete = e => ownExpense(e) && e.canDelete===true && (!e.groupCurrency||e.groupCurrency===groupCurrency());
function detail(p) {
  const event=state.history.find(e=>e.id===p.id);
  if (!event) return info('Запись недоступна.');
  if (event.payment) return paymentHeader({from:event.payer,to:Number(Object.keys(event.shares)[0]),amount:event.amount},event.groupCurrency)+
    note('Возврат подтверждён · '+date(event.date));
  return section(`${disc('Wallet','lilac')}<h2 class="wrap">${esc(event.title)}</h2>
    <strong class="big money">${money(event.amount,event.groupCurrency)}</strong><small>${esc(paidBy(event.payer))} · ${stamp(event.occurredAt||event.date)}</small>`+
    rateInfo(event,event.originalTotal),'minihero')+
    heading('По участникам')+sharesRows(event.payer,event.shares,event.groupCurrency)+
    (canDelete(event)?goButton('deleteExpense','Удалить расход','Trash2','danger'):
      ownExpense(event)&&event.groupCurrency&&event.groupCurrency!==groupCurrency()?
        note('Для удаления этого расхода сначала верните валюту расчётов группы на '+event.groupCurrency+'.'):'');
}
function balances(p) {
  const mine=(incoming,title)=>{
    const rows=state.debts.filter(d=>(incoming?d.to:d.from)===state.me).map(d=>{
      const other=incoming?d.from:d.to;
      return row(avatar(other),name(other),incoming?'Отметить возврат':'Подтвердит получатель',
        `<b class="money ${incoming?'pos':'neg'}">${money(d.amount)}</b>`+chevron,'pair:'+d.from+':'+d.to);
    }).join('');
    return rows ? heading(title)+section(rows) : '';
  };
  let rows=mine(true,'Мне должны') + mine(false,'Я должен');
  if (p.filter===1) {
    rows=state.debts.map(d=>row(avatar(d.from),me(d.from)+' → '+me(d.to),
      d.to===state.me?'Отметить возврат':'',amount(d.amount)+chevron,'pair:'+d.from+':'+d.to)).join('');
    if (rows) rows=section(rows);
  }
  return hero(false)+`<div class="section">${segments('filter',['Мои долги','Вся группа'],p.filter||0)}</div>`+
    (rows||section(empty(p.filter?'В группе нет долгов':'У вас нет долгов')))+goButton('expense','Добавить расход','Plus')+
    groupSetting();
}
function paymentHeader(d,code) {
  return section(`<div class="line center">${avatar(d.from)} ${icon('ArrowRight',24)} ${avatar(d.to)}</div>
    <h2 class="wrap">${esc(me(d.from))} → ${esc(me(d.to))}</h2><strong class="big money">${money(d.amount,code)}</strong>`,'minihero');
}
function pair(p) {
  const {d}=p;
  const items=state.history.filter(e=>(e.payer===d.to&&e.shares[d.from])||(e.payer===d.from&&e.shares[d.to]));
  return paymentHeader(d)+(state.me===d.to?goButton('pay','Отметить возврат','Check'):
    info('Подтвердить получение денег может только '+name(d.to)+'.'))+
    (items.length?heading('Последние операции пары')+section(items.map(eventRow).join('')):'');
}
function pay(p) {
  return paymentHeader(p.d)+info('Подтвердите, только если уже получили всю сумму. Бот отметит возврат в балансе. Деньги через приложение не переводятся.')+
    goButton('settle','Да, деньги получены','Check')+goButton('back','Отмена','','');
}

// Display operation amounts in the selected currency. Debts and confirmed
// shares use the group's currency at the time of the operation.
const stamp = seconds => new Date(seconds*1000).toLocaleString('ru-RU',{
  day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'
});
function localTime(seconds) {
  const d=new Date(seconds*1000);
  return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16);
}
function rateInfo(q,original) {
  if (!q.rate||q.currency===q.groupCurrency) return '';
  const rate=Number(q.rate).toLocaleString('ru-RU',{maximumSignificantDigits:9});
  return `<div class="vbox fx-info">
    ${original!=null?`<b>Сумма покупки · ${money(original,q.currency)}</b>`:''}
    <small>1 ${esc(q.currency)} ≈ ${rate} ${esc(unit(q.groupCurrency))}</small>
    <small>${esc(q.source)} · ${stamp(q.rateAt)}</small>
  </div>`;
}
const canChangeGroupCurrency = () => state.canSetCurrency&&!state.currencyLocked&&!state.debts.length&&!state.drafts.length;
function groupSetting() {
  const editable=canChangeGroupCurrency();
  const sub=!state.canSetCurrency?'Меняет администратор группы':
    !editable?'Сначала закройте долги и черновики':'Для новых расходов и возвратов';
  return section(row(disc('ArrowRightLeft'),'Валюта расчётов',sub,
    `<b>${esc(groupCurrency())}</b>`+(editable?chevron:''),editable?'groupCurrency':''),'section');
}
const currencyNames=Intl.DisplayNames?new Intl.DisplayNames('ru',{type:'currency'}):null;
function currencyRows(p) {
  const q=(p.search||'').trim().toLowerCase().replaceAll('ё','е');
  const codes=state.currencies||{RUB:2};
  const list=new Set([groupCurrency(),'RUB','USD','EUR','GEL','TRY','AED',...Object.keys(codes).sort()]);
  const rows=[];
  for (const code of list) {
    if (!(code in codes)) continue;
    const text=currencyNames?.of(code)||code;
    if (!(code+' '+text).toLowerCase().replaceAll('ё','е').includes(q)) continue;
    rows.push(row(`<b class="fx-code">${esc(code)}</b>`,text,code===groupCurrency()?'Валюта расчётов':'',
      p.currency===code?check(true):'','chooseCurrency:'+code,pressed(p.currency===code)));
  }
  return rows.join('')||empty('Валюта не найдена');
}
function currencies(p) {
  const title=p.group?'Валюта расчётов':'Валюта операции';
  return `<div class="fx-search"><input type="search" name="currencySearch" aria-label="${title}"
    value="${esc(p.search)}" placeholder="Поиск по названию или коду" autocomplete="off"></div>
    <div id="fx-results" class="sheet compact">${currencyRows(p)}</div>`;
}
function currencyFields(p,entry='') {
  const current=p.occurredAt?stamp(p.occurredAt):'Сейчас';
  const dateField=p.editTime?
    `<label>Дата и время по часам устройства<input type="datetime-local" name="paidAt"
      value="${esc(p.local)}" max="${localTime(Date.now()/1000)}"></label>`+
      button('resetTime','Вернуть '+(p.originalTime?'исходное время':'текущее время'),'link'):
    button('customTime',`<span>Дата и время</span><span>${current}</span>${icon('PencilLine',15)}`,'fx-time');
  return `<div class="line fx-entry">${entry||'<span class="grow">Валюта операции</span>'}
    ${button('choose',esc(p.currency)+icon('ChevronRight',16),'fx-button','aria-label="Валюта операции · '+esc(p.currency)+'"')}
    </div>${dateField}<div id="fx-preview" aria-live="polite"></div>`;
}
function exchange(p) {
  const b=bill(p.id);
  if (!b) return info('Черновик закрыт.');
  const source=b.pendingCurrency?'Выберите валюту покупки':'Валюта покупки';
  const field=`<span class="grow"><small>${source}</small><b class="big money">${b.total?money(b.total,b.currency,true):'Нет итога'}</b></span>`;
  return section(`<h2 class="wrap">${esc(b.title)}</h2>${currencyFields(p,field)}`,'inset fx-draft')+
    note('Валюта расчётов группы · '+groupCurrency())+
    (p.pick!=null?info('Вы выбираете участников для «'+b.items[p.pick].title+'». Сначала подтвердите валюту чека.'):'')+errorBox+
    goButton('applyCurrency',b.pendingCurrency?(p.pick!=null?'Продолжить':'Перейти к разделению'):'Сохранить','Check')+
    (b.photo?goButton('photo','Показать оригинал','Image',''):'')+
    goButton('back',b.pendingCurrency?'К черновику':'Отмена','','');
}
function exchangeData(b) {
  const currency=b.pendingCurrency?(b.requestedCurrency||groupCurrency()):b.currency;
  return {id:b.id,revision:b.revision,currency,occurredAt:b.occurredAt,originalTime:b.occurredAt,
    value:numeric(b.total,b.currency)};
}
function fxData(p) {
  return {currency:p.currency,occurredAt:p.occurredAt??p.quote?.occurredAt,groupCurrency:groupCurrency()};
}
function fxError(p) {
  if (p.editTime&&(!p.occurredAt||p.occurredAt>Date.now()/1000)) return 'Укажите дату и время покупки в прошлом.';
  if (p.view==='exchange'&&p.value&&parse(p.value,p.currency)==null) return 'Проверьте сумму. '+fractionHint(p.currency);
  return '';
}
function fractionHint(code) {
  const places=precision(code);
  return places?'Для '+code+' допустимо до '+places+' знаков после запятой.':'Для '+code+' нужна целая сумма.';
}
let quoteTimer,quoteRequest;
function stopQuote() {
  clearTimeout(quoteTimer);
  quoteRequest?.abort();
  quoteRequest=null;
}
function updateQuote(p) {
  stopQuote();
  const node=stage.querySelector('#fx-preview');
  if (!node) return;
  const total=p.view==='edit'?subtotal(p):parse(p.value,p.currency);
  const key=[p.currency,groupCurrency(),p.occurredAt,total].join('/');
  const error=fxError(p);
  if (p.quoteKey!==key||error) {
    p.quoteKey=key;
    p.quote=null;
  }
  if (p.view==='expense') previewShares(p);
  if (error||p.currency===groupCurrency()||(!(total>0)&&p.view!=='exchange')) {
    node.textContent=error;
    return;
  }
  const show=q=>{
    const text=q.convertedTotal!=null?'К разделению · '+money(q.convertedTotal):'Курс покупки';
    node.innerHTML=`<strong>${esc(text)}</strong>`+rateInfo(q);
    if (p.view==='expense') previewShares(p);
  };
  if (p.quote) return show(p.quote);
  node.textContent='Уточняю курс…';
  // Keep the response pinned to this form, currency, group and amount.
  const active=quoteRequest=new AbortController();
  quoteTimer=setTimeout(async()=>{
    if (active.signal.aborted) return;
    try {
      const q=await request('/api',{action:'quote',currency:p.currency,occurredAt:p.occurredAt,
        total:total||undefined,id:p.id},active);
      if (active.signal.aborted||route()!==p) return;
      if (q.currency!==p.currency||q.groupCurrency!==groupCurrency()||!q.rate||
          (total&&!Number.isSafeInteger(q.convertedTotal))) throw new ServiceError(409,'Обновите данные группы.');
      p.quote=q;
      show(q);
    } catch (err) {
      if (active.signal.aborted||route()!==p) return;
      if (unauth(err)) return launchScreen(problemText(err),'groups');
      node.textContent=problemText(err)+(err.code===400&&p.view!=='exchange'?
        ' Если курс недоступен, расход останется черновиком.':'');
    }
  },320);
}

function participantList(p) {
  return heading(p.view==='dish'?'Кто делит':'Делим поровну',p.people.length===ids.length?'Снять все':'Выбрать всех','allPeople')+
    section(ownFirst().map(id=>row(avatar(id),label(id),'',
      `<span class="money amount" data-share="${id}"></span>`+check(p.people.includes(id)),'person:'+id,
      pressed(p.people.includes(id)))).join(''),'compact')+missingFriends();
}
function expense(p) {
  const field=`<label class="grow">Сумма<input class="suminput" name="amount" maxlength="16" inputmode="decimal"
    value="${esc(p.value)}" placeholder="0" required></label>`;
  return `<form id="expense" autocomplete="off" novalidate>${section(`
    ${currencyFields(p,field)}
    <label>Назначение<input name="title" value="${esc(p.title)}" maxlength="80" placeholder="Например, такси до дома" required></label>
    <div class="sep"></div>${row(avatar(state.me),'Плательщик',label(state.me),'')}`,'inset')}
    ${participantList(p)}<div class="sm section" aria-live="polite" id="split"></div>${errorBox}
    ${privateDraft()}
    <div class="actions"><button type="submit" class="action primary">Создать расчёт ${icon('ArrowRight',18)}</button></div>
  </form>`;
}
function previewShares(p) {
  const waiting=p.view==='expense'&&p.currency!==groupCurrency()&&!p.quote;
  const code=p.view==='dish'?p.currency:groupCurrency();
  const n=p.view==='dish'?p.value:waiting?null:p.quote?.convertedTotal??parse(p.value,code);
  const parts=split(n,p.people);
  stage.querySelectorAll('[data-share]').forEach(el=>{
    el.textContent = el.dataset.share in parts?money(parts[el.dataset.share],code):'';
  });
  const result=stage.querySelector('#split');
  if (result) result.textContent=waiting?'Доли в '+code+' появятся после получения курса.':
    !n?'Укажите сумму в '+code:!p.people.some(id=>id!==state.me)?'Выберите хотя бы одного друга.':
    'Ваша доля '+money(parts[state.me]||0,code)+' · Вам вернут '+money(n-(parts[state.me]||0),code);
}
function chooseDish(p) {
  return section(`<div class="between">${nameLine(p.title,'Делим поровну')}${amount(p.value,p.currency)}</div>`,'inset')+
    participantList(p)+note('Снимите все отметки, чтобы оставить позицию свободной. Точные доли после округления будут видны в расчёте.')+
    goButton('saveDish','Сохранить выбор','Check');
}
function discountNote(b) {
  if (!b.discount) return '';
  const pending=b.pendingCurrency&&!b.requestedCurrency;
  const gross=b.items.reduce((v,i)=>v+(i.gross??i.amount),0);
  return note('До скидки '+money(gross,b.currency,pending)+' · Скидка или бонусы −'+
    money(b.discount,b.currency,pending)+'. Скидка распределена пропорционально стоимости позиций.');
}
function confirmation(b,missing) {
  if (b.byItem&&missing.length) {
    const labels=missing.slice(0,2).map(i=>'«'+i.title+'»').join(', ');
    return info('Выберите участников для '+labels+(missing.length>2?' и ещё '+(missing.length-2)+' поз.':'.'));
  }
  if (!b.byItem&&!b.people.length) return info('Выберите участников расчёта.');
  if (b.expense&&!hasDebt(b)) return info('Выберите хотя бы одного друга с ненулевой долей.');
  const shares=convertedShares(b),after=balance(shares),changes=hasDebt(b);
  const preview=changes?heading('Баланс после расчёта')+section(
    `<div class="between"><span>Мне должны</span><b class="money pos">${money(after.incoming)}</b></div>
     <div class="between"><span>Я должен</span><b class="money">${money(after.outgoing)}</b></div>
     <small>С учётом прошлых расходов и возвратов</small>`,'summary')
    :info('Вся сумма у плательщика. Чек закроется без записи в историю, баланс останется прежним.');
  return (b.byItem?heading('По участникам')+sharesRows(b.owner,shares):'')+
    preview+(changes?privateDraft():'')+
    goButton('save',changes?'Подтвердить расчёт':'Закрыть без долгов','Check');
}


function portionRows(b,person,byDish=false) {
  return section(b.items.map((item,k)=>{
    const on=item.people.includes(person);
    const others=item.people.map(me).join(', ');
    const title=item.title||'Без названия';
    if (item.amount<=0) return row('',title,'',item.amount===0?'<small>Бесплатно</small>':amount(item.amount,b.currency));
    const participants=others||(byDish?'Выбрать участников':'Не выбрано');
    const text=item.issue ? participants+' · '+item.issue : participants;
    if (byDish) return row(`<span class="disc">${k+1}</span>`,title,text,amount(item.amount,b.currency)+chevron,'dish:'+k);
    const tail=`<span class="vbox right">${amount(item.amount,b.currency)}
      ${item.people.length>1?`<small>на ${item.people.length} чел.</small>`:''}</span>`;
    return row(check(on),title,text,tail,'claim:'+k,pressed(on));
  }).join(''),'compact');
}
function byItem(b,p) {
  const byDish=p.mode===1;
  const person=names.has(p.person)?p.person:state.me;
  let controls=`<div class="section">${segments('modeView',['По людям','По блюдам'],p.mode||0)}</div>`;
  if (!byDish) {
    const select=`<div class="pick" aria-label="Чьи блюда отмечаете">${ownFirst().map(id=>button('selectPerson:'+id,
      avatar(id)+`<span class="cut">${esc(me(id))}</span>`,'',pressed(person===id)+` aria-label="${esc(label(id))}"`)).join('')}</div>`;
    controls+=`<div class="floating">${select}<div class="between share-title">
      <h3 class="wrap">${person===state.me?'Мои позиции':esc(name(person))}</h3>
      <b class="blue money">${money(convertedShares(b)[person]||0)}</b></div></div>`;
  }
  return controls+portionRows(b,person,byDish)+note('Общее блюдо делится поровну между отмеченными участниками.');
}
function byParticipant(b) {
  const shares=convertedShares(b);
  const rows=ownFirst().map(id=>{
    const checked=b.people.includes(id);
    return row(avatar(id),label(id),'',(id in shares?amount(shares[id]):'')+check(checked),
      'participant:'+id,pressed(checked));
  }).join('');
  return heading('Делим поровну',ids.every(id=>b.people.includes(id))?'Снять все':'Выбрать всех','setAll')+
    section(rows,'compact');
}
// Every priced row remains a way into assignment, even if the group is
// currently splitting equally. A tap never changes the shared bill by itself.
function receiptLines(b) {
  const pending=b.pendingCurrency&&!b.requestedCurrency;
  return section(b.items.map((item,k)=>{
    const active=owner(b)&&!b.expense&&item.amount>0;
    const hint=b.pendingCurrency?'Подтвердить валюту':b.canAssign?'Выбрать участников':'Сверить и распределить';
    const tail=item.amount===0?'<small>Бесплатно</small>':amount(item.amount,b.currency,pending);
    return row('',item.title||'Без названия',item.issue||(active?hint:''),tail+(active?chevron:''),
      active?'assign:'+k:'');
  }).join(''),'compact');
}
function mismatchText(b) {
  if (!b.total) return 'Итог чека не найден. Укажите его для распределения позиций.';
  const gap=b.total-sum(b.items);
  if (b.items.some(i=>i.amount<0)) return 'Перенесите скидку из списка позиций в поле «Скидка или списанные бонусы».';
  return 'Сумма позиций '+money(sum(b.items),b.currency)+'. '+
    (gap>0?'До итога не хватает ':'Сверх итога ')+money(Math.abs(gap),b.currency)+'.';
}
function startAssignment(b,pick) {
  if (!b||b.expense||!owner(b)) return;
  if (pick!=null&&!(b.items[pick]?.amount>0)) return;
  if (b.pendingCurrency) return go('exchange',{...exchangeData(b),pick});
  if (!b.canAssign) return go('edit',{...editData(b),pick});
  if (!b.byItem) return go('confirm',{id:b.id,revision:b.revision,action:'mode',pick,
    title:'Разделить чек по позициям?',
    message:'Выберите участников для каждого блюда. Общие позиции разделятся между ними поровну.',
    cta:'К позициям'});
  if (pick!=null) {
    const item=b.items[pick];
    go('dish',{id:b.id,index:pick,revision:b.revision,title:item.title,value:item.amount,currency:b.currency,people:[...item.people]});
  }
}
function receipt(p) {
  const b=bill(p.id);
  if (!b||!owner(b)) return info('Черновик закрыт или недоступен.')+goButton('tab:bills','К чекам');
  const {bar,text,missing}=receiptProgress(b);
  const mismatch=!b.expense&&!b.canAssign;
  const pending=b.pendingCurrency&&!b.requestedCurrency;
  const total=b.pendingCurrency?null:b.convertedTotal;
  const summary=section(`<div class="between">${nameLine(b.title,paidBy(b.owner))}
      <b class="money aggregate">${total?money(total):b.total?money(b.total,b.currency,pending):'Нет итога'}</b></div>
    ${b.pendingCurrency?'':rateInfo(b,b.total)}
    ${discountNote(b)}
    ${bar}<div class="between sm light"><span>${text}</span>${b.byItem&&!b.pendingCurrency?
      `<b class="${missing.length?'blue':'pos'}">${missing.length?'Осталось '+money(sum(missing),b.currency):'Всё готово'}</b>`:''}</div>
    <div class="between">
      ${b.photo?button('photo',icon('Image',16)+'Оригинал','link'):''}
      ${button('edit',icon('PencilLine',16)+(b.expense?'Изменить сумму':'Изменить чек'),'link')}
    </div>
    ${!b.pendingCurrency?button('exchange',icon('ArrowRightLeft',16)+'Валюта и время оплаты','link'):''}`,'inset');
  const cancel=goButton('cancel',b.expense?'Отменить расход':'Отменить чек','','danger');
  if (b.pendingCurrency) {
    return summary+goButton('exchange','Выбрать валюту','ArrowRightLeft')+
      (b.items.length?heading('Позиции')+receiptLines(b):'')+errorBox+cancel;
  }
  const discrepancy=mismatch?info(mismatchText(b)+' Сверьте чек, чтобы назначить блюда участникам.'):'';
  const assign=!b.expense&&!b.byItem?
    goButton(mismatch?'assign':'mode',mismatch?'Сверить и распределить позиции':'Разделить по позициям','Utensils'):'';
  const items=!b.byItem&&b.items.length?`<details><summary>Позиции чека · ${b.items.length}</summary>${
    receiptLines(b)
  }</details>`:'';
  const unavailable=!b.total&&!b.canAssign;
  const choices=unavailable?'':(b.byItem?byItem(b,p):byParticipant(b));
  return summary+discrepancy+assign+items+choices+missingFriends()+errorBox+
    (unavailable?'':confirmation(b,missing))+
    (b.byItem?goButton('mode','Разделить весь чек поровну','',''):'')+cancel;
}
function editData(b) {
  return {
    id:b?.id,revision:b?.revision,expense:b?.expense,photo:b?.photo,qr:b?.qr,nonce:nonce(),
    assign:b&&!b.expense&&!b.pendingCurrency&&!b.canAssign,
    currency:b?.currency||groupCurrency(),hideUnit:b?.pendingCurrency&&!b.requestedCurrency,
    lines:b?.items.length?b.items.map(i=>[i.title,numeric(i.gross??i.amount,b.currency),i.issue]):[['',''],['','']],
    discount:b?.discount?numeric(b.discount,b.currency):'',
    target:numeric(b?.qr||b?.total,b?.currency),
  };
}
function edit(p) {
  const list=p.lines.map((l,i)=>`<div class="line receipt-input">
    <input maxlength="80" data-line="${i}" data-part="0" aria-label="Позиция ${i+1}" placeholder="Название" value="${esc(l[0])}">
    <input inputmode="decimal" maxlength="16" data-line="${i}" data-part="1" aria-label="Сумма позиции ${i+1}" placeholder="0" value="${esc(l[1])}">
    ${circle('removeLine:'+i,'Trash2','Удалить позицию '+(i+1))}</div>
    ${l[2]?`<small class="lineissue">${icon('AlertTriangle',14)}${esc(l[2])}</small>`:''}`).join('');
  const manual=p.id==null;
  const suffix=p.hideUnit?'':', '+esc(unit(p.currency));
  const rows=p.expense?'':`<div class="between"><strong>Позиции</strong><small>Сумма${suffix}</small></div>
    ${list}${button('addLine',icon('Plus',17)+'Добавить позицию','link')}<div class="sep"></div>
    <label>Скидка или списанные бонусы${suffix}
      <input inputmode="decimal" maxlength="16" name="discount" value="${esc(p.discount)}" placeholder="0"></label>
    <small>Укажите цены до общей скидки и сумму списания без минуса. Если цены уже со скидкой, оставьте поле пустым.</small>
    <div class="sep"></div>
    <div class="between"><b>К оплате</b><strong class="money" id="subtotal"></strong></div>`;
  const target=manual?'':`${!p.expense?'<div class="sep"></div>':''}
    <label>${p.qr?'Итог из QR':p.expense?'Сумма расхода':'Итог чека'}${suffix}
      <input name="checkTotal" inputmode="decimal" maxlength="16" placeholder="0" value="${esc(p.target)}" ${p.qr?'readonly':''}></label>
    ${!p.expense?'<div class="compare"><b id="match" aria-live="polite"></b></div>':''}`;
  const fresh=p.conflict&&bill(p.id);
  const conflict=fresh?info('Черновик изменился. Сравните сохранённую версию с вашими правками и выберите, какую оставить.')+
    section(fresh.items.map(i=>row('',i.title,i.people.map(me).join(', '),amount(i.amount,fresh.currency))).join('')+
      row('','Сохранённый итог',fresh.byItem?'':fresh.people.map(me).join(', '),amount(fresh.total,fresh.currency)),'compact')+
    goButton('reloadEdit','Загрузить сохранённую версию','RotateCcw',''):'';
  const reconcile=p.assign?info('Сверьте позиции с оригиналом. Проверьте, нет ли лишних строк, и укажите общую скидку, если она есть.'):'';
  return (p.photo?button('photo',icon('Image',18)+'Посмотреть оригинал','link invoice'):'')+reconcile+
    section((manual?currencyFields(p)+'<div class="sep"></div>':'')+rows+target,'inset')+conflict+
    (manual?privateDraft():p.expense?'':info('После сохранения позиции нужно будет распределить заново.'))+
    errorBox+goButton('saveLines',manual?'Создать расчёт':p.conflict?'Заменить моими данными':
      p.expense?'Сохранить сумму':p.assign?'Сохранить и перейти к позициям':'Сохранить и сбросить отметки','Check');
}
const filledLines = p => p.lines.filter(l=>l[0].trim()||l[1].trim());
const discountValue = p => p.discount.trim()?parse(p.discount,p.currency):0;
function subtotal(p) {
  const values=filledLines(p).map(l=>parse(l[1],p.currency));
  const discount=discountValue(p);
  return discount==null||values.some(n=>n==null)?null:values.reduce((sum,n)=>sum+n,0)-discount;
}
function updateMatch(p) {
  if (p.expense) return;
  const n=subtotal(p);
  stage.querySelector('#subtotal').textContent=n==null?'—':money(n,p.currency,p.hideUnit);
  const node=stage.querySelector('#match');
  if (!node) return;
  const expected=parse(p.target,p.currency), diff=expected-n;
  node.className=!expected?'dim':diff?'neg':'pos';
  node.textContent=n==null||n<0?'Проверьте суммы позиций и скидку':!expected?'Сверьте итог с оригиналом':diff?
    (diff>0?'Не хватает ':'Лишние ')+money(Math.abs(diff),p.currency,p.hideUnit):'Суммы совпадают';
}
function submitLines(p) {
  if (fxError(p)) return warn(fxError(p));
  const items=p.expense?[]:filledLines(p)
    .map(([text,value])=>({title:text.trim(),amount:parse(value,p.currency)}));
  if (!p.expense&&(!items.length||items.some(i=>!i.title||i.amount==null))) {
    return warn('Введите название и сумму каждой позиции. У бесплатных позиций укажите 0. '+(p.hideUnit?'':fractionHint(p.currency)));
  }
  const discount=p.expense?0:discountValue(p);
  if (discount==null||discount>0&&discount>=sum(items)) return warn('Введите сумму скидки без минуса. Она должна быть меньше суммы позиций.');
  const net=sum(items)-discount;
  const total=p.id==null?net:parse(p.target,p.currency);
  if (!total||total>=10**(8+precision(p.currency))) return warn('Проверьте итог. До запятой допустимо до восьми цифр. '+(p.hideUnit?'':fractionHint(p.currency)));
  if (!p.expense&&net!==total) return warn('Сверьте итог с суммой позиций за вычетом скидки.');
  const data={items,total};
  if (discount||bill(p.id)?.discount) data.discount=discount;
  if (p.id==null) return send({action:'manual',...data,nonce:p.nonce,...fxData(p)});
  return mutate('edit',data,p);
}
function submitExpense(p) {
  if (fxError(p)) return warn(fxError(p));
  const total=parse(p.value,p.currency), title=p.title.trim();
  if (!total) return warn('Введите сумму больше нуля. '+fractionHint(p.currency));
  if (!title) return warn('Укажите назначение расхода.');
  if (!p.people.some(id=>id!==state.me)) return warn('Выберите хотя бы одного друга.');
  const converted=p.currency===groupCurrency()?total:p.quote?.convertedTotal;
  const shares=split(converted,p.people);
  if (converted!=null&&!p.people.some(id=>id!==state.me&&shares[id]>0)) {
    return warn('Выберите друга с ненулевой долей или увеличьте сумму.');
  }
  return send({action:'expense',title,total,people:p.people,nonce:p.nonce,...fxData(p)});
}
function photo(p) {
  return `<div class="fullshot"><img alt="Оригинал чека" src="${esc(p.url)}" class="${p.zoom?'zoom':''}"></div>`+
    `<div class="actions">${action('zoom',p.zoom?'Уменьшить':'Увеличить',p.zoom?'ZoomOut':'ZoomIn','')+action('back','Готово','Check')}</div>`;
}
function upload(p) {
  if (p.pending) return section(`<div class="scanning"><img alt="Чек" src="${esc(p.url)}"></div>
    <h2 role="status">Распознаю позиции…</h2><small>Не закрывайте приложение до завершения.</small>`,'minihero');
  return section(`<img class="preview" alt="Фото для распознавания" src="${esc(p.url)}">`,'inset')+
    info('Фото и черновик видите только вы. В группу «'+state.groupLabel+'» бот отправит только итог после подтверждения.')+
    errorBox+goButton('scan','Распознать и выбрать валюту','ScanLine')+goButton('back','Отмена','','');
}
async function pickFile(file,input) {
  const previous=picker;
  if (!previous||previous.input!==input||previous.route!==route()||busy||!state||!file) return;
  if (!file.size||file.size>10*1024*1024) return warn('Выберите непустое фото до 10 МБ.');
  if (!['image/jpeg','image/webp','image/png'].includes(file.type)) return warn('Поддерживаются JPEG, PNG и WebP. Выберите другой снимок.');
  const url=previous.url=URL.createObjectURL(file);
  const image=new Image();
  image.src=url;
  try {
    await image.decode();
    if (previous!==picker||previous.route!==route()||busy) return;
    if (image.naturalWidth*image.naturalHeight>28000000||Math.min(image.naturalWidth,image.naturalHeight)<30) {
      return warn('Выберите снимок до 28 мегапикселей и не меньше 30 пикселей по короткой стороне.');
    }
    previous.url=null;
    go('upload',{file,url});
  } catch {
    if (previous===picker&&previous.route===route()) warn('Не удалось открыть фото. Попробуйте выбрать другой снимок.');
  } finally {
    if (previous===picker) clearPicker();
  }
}
function confirmPage(p) {
  const deleting=p.action==='deleteExpense';
  return section(`<h2 class="wrap">${esc(p.title)}</h2><p class="sm">${esc(p.message)}</p>`,'minihero')+
    goButton('confirm',p.cta,'',deleting||p.action==='cancel'?'danger':'primary')+
    goButton('back',deleting?'Отмена':p.action==='setCurrency'?'Назад':'Назад к расчёту','','');
}


// Keep forms in memory. A suspended editor retains its original revision.
const pages={
  exchange:['Валюта и время',exchange],currencies:['Валюта операции',currencies],
  groups:['Выберите группу',groups],
  home:['Collector',home],bills:['Чеки',bills],history:['История',history],balance:['Баланс',balances],
  members:['Участники',members],detail:['Подробности',detail],pair:['Перевод',pair],pay:['Подтверждение',pay],
  expense:['Новый расход',expense],edit:['Проверить чек',edit],dish:['Кто делит?',chooseDish],
  bill:['Разделить чек',receipt],photo:['Оригинал чека',photo],upload:['Фото чека',upload],
  confirm:['Подтверждение',confirmPage],
};
function titleFor(p) {
  if (p.view==='currencies'&&p.group) return 'Валюта расчётов';
  if (p.view==='bill'){
    const b=bill(p.id);
    if (b?.expense) return 'Подтверждение расхода';
  }
  if (p.view==='edit') {
    if (p.expense) return 'Изменить сумму';
    if (p.id==null) return 'Новый чек';
  }
  return pages[p.view][0];
}
function render(position=null) {
  const p=route();
  const inside=stack.length>1;
  const focused=stage.querySelector(':focus')?.dataset.act;
  const detailsOpen=stage.querySelector('details')?.open;
  const priorScroll=stage.querySelector('.pick')?.scrollLeft || 0;
  const html=pages[p.view][1](p);
  const showNav=!inside&&p.view!=='groups';
  stage.innerHTML=header(titleFor(p),inside)+`<main class="${showNav?'':'bottom'}">${html}</main>`+(showNav?footer():'');
  if (p.view==='dish') previewShares(p);
  if (p.view==='edit') updateMatch(p);
  if (p.view==='expense'||p.view==='exchange'||(p.view==='edit'&&p.id==null)) updateQuote(p);
  if (inside) tg.BackButton?.show(); else tg.BackButton?.hide();
  if (position!=null) {
    window.scrollTo(0,position);
  } else {
    const details=stage.querySelector('details');
    if (details&&detailsOpen) details.open=true;
    const pick=stage.querySelector('.pick');
    if (pick) pick.scrollLeft=priorScroll;
    if (focused) Array.from(stage.querySelectorAll('[data-act]')).find(el=>el.dataset.act===focused)?.focus({preventScroll:true});
  }
}
function notify(text) {
  clearTimeout(notify.timeout);
  status.textContent=text;
  if (text) notify.timeout=setTimeout(()=>status.textContent='',4500);
}
function warn(text) {
  const box=stage.querySelector('.err');
  if (box) {
    box.textContent=text;
    box.scrollIntoView({block:'nearest'});
  } else notify(text);
}
function clearPage(p) {
  if (p?.url) URL.revokeObjectURL(p.url);
}
function clearPicker() {
  clearPage(picker);
  if (picker) picker.input.value='';
  picker=null;
}
function stopPolling() {
  stopQuote();
  polling?.abort();
  polling=null;
}
function replace(path) {
  stopPolling();
  clearPicker();
  stack.forEach(clearPage);
  stack=path;
  render(0);
}
function go(view,extra={}) {
  stopPolling();
  clearPicker();
  route().scroll=window.scrollY;
  stack.push({view,...extra});
  render(0);
}
function tab(view) {
  replace([{view}]);
}
function back() {
  if (stack.length<2) return;
  stopPolling();
  clearPicker();
  clearPage(stack.pop());
  render(route().scroll||0);
}
function openBill(id,replaceStack=false) {
  if (!bill(id)) {
    tab('bills');
    notify('Откройте актуальный чек из списка.');
    return;
  }
  const opts={id,person:state.me,mode:0};
  if (replaceStack) replace([{view:'bills'},{view:'bill',...opts}]);
  else go('bill',opts);
  const b=bill(id);
  if (b.pendingCurrency&&owner(b)) go('exchange',exchangeData(b));
}
function clearGroup() {
  stopPolling();
  lastRefresh=0;
  clearPicker();
  notify('');
  stack.forEach(clearPage);
  stack=[];
  state=null;
  names.clear();ids=[];
  tg?.BackButton?.hide();
}
function launchScreen(text,recovery='') {
  clearGroup();
  const button=recovery==='groups'?action('groups','Выбрать другую группу'):
    recovery==='retry'?action('retry','Обновить','RotateCcw'):'';
  stage.innerHTML=`<main class="first center">${logo}<h1>Collector</h1><p>${esc(text)}</p>
    ${button}</main>`;
  window.scrollTo(0,0);
}
function applyTheme() {
  root.dataset.theme=appearance;
  document.documentElement.dataset.theme=appearance;
}
function install(data,choice) {
  // Only the payer can access an unconfirmed draft, including through a deep link.
  data.drafts=data.drafts.filter(b=>b.owner===data.me);
  data.groupLabel = choice?.title === data.group ? choice.label :
    state?.groupKey === data.groupKey && state.group === data.group ? state.groupLabel : data.group;
  state=data;
  names=new Map(data.people.map(user=>[user.id,user.name]));
  ids=[...names.keys()];
}
class ServiceError extends Error {
  constructor(code,message) {super(message);this.code=code}
}
// A launch selects the initial group only. Every scoped read or write pins the
// selected key, even when two chats happen to have identical message IDs.
const validKey = key=>typeof key==='string'&&/^[\x21-\x7e]+$/.test(key);
async function request(path,data,controller=new AbortController(),group=state?.groupKey,me=state?.me) {
  const scan=path==='/scan';
  const selecting=path==='/api'&&data.action==='groups';
  const initial=path==='/api'&&data.action==='state'&&group==null;
  if (!validKey(group)&&!(group==null&&(initial||selecting))) throw new ServiceError(403);
  const timer=setTimeout(()=>controller.abort(),scan?180000:30000);
  try {
    const response=await fetch(path,{
      method:'POST',mode:'same-origin',cache:'no-store',credentials:'omit',redirect:'error',
      referrerPolicy:'same-origin',signal:controller.signal,
      headers:{
        'X-Telegram-Init-Data':tg.initData,'X-Launch':launch,
        ...(group==null?{}:{'X-Group':group}),
        'Content-Type':scan?data.type:'application/json'
      },
      body:scan?data:JSON.stringify(data)
    });
    if (!response.ok) {
      const problem=await response.json().catch(()=>({}));
      const hint=response.status===429?'Слишком много запросов. Попробуйте чуть позже.':
        response.status===413?'Выберите фотографию меньшего размера.':'Не удалось выполнить запрос.';
      throw new ServiceError(response.status,typeof problem.error==='string'?problem.error:hint);
    }
    if (path==='/photo') {
      const image=await response.blob();
      if (!['image/jpeg','image/webp','image/png'].includes(image.type)) throw new ServiceError(422,'Фото недоступно.');
      return image;
    }
    const result=await response.json();
    if (!Number.isSafeInteger(result?.me)||(me!=null&&result.me!==me)) throw new ServiceError(403);
    if (selecting||(initial&&Array.isArray(result.groups))) {
      if (!Array.isArray(result.groups)||result.groups.some(g=>!validKey(g?.key)||typeof g.title!=='string')) {
        throw new ServiceError(500,'Не удалось получить список групп.');
      }
      return {me:result.me,groups:result.groups.map(({key,title})=>({key,title}))};
    }
    if (!validKey(result.groupKey)||(group!=null&&result.groupKey!==group)) throw new ServiceError(403);
    if (path==='/api'&&data.action==='quote') return result;
    if (typeof result.group!=='string'||!Array.isArray(result.people)||!Array.isArray(result.drafts)||
        !Array.isArray(result.debts)||!Array.isArray(result.history)) throw new ServiceError(500,'Недоступны данные группы.');
    return result;
  } finally {clearTimeout(timer)}
}
const loadState = controller=>request('/api',{action:'state'},controller);
const unauth = err=>[401,403].includes(err.code);
function problemText(err) {
  if (unauth(err)) return 'Не удалось подтвердить доступ. Выберите другую группу или откройте /app в нужном чате.';
  if (err instanceof ServiceError) return err.message;
  return 'Нет ответа от сервера. Проверьте соединение и обновите данные.';
}
function setBusy(next) {
  busy=next;
  stage.setAttribute('aria-busy',String(next));
  stage.inert=next;
}
function showGroups({me,groups}) {
  // Disambiguate only the caller's visible groups, without exposing Telegram IDs.
  const byTitle = new Map();
  for (const g of groups) {
    const title=g.title.trim().toLowerCase();
    if (!byTitle.has(title)) byTitle.set(title,[]);
    byTitle.get(title).push(g);
  }
  for (const same of byTitle.values()) {
    same.forEach((g,i)=>{g.label=same.length>1 ? g.title+' · №'+(i+1) : g.title});
  }
  const current=groups.find(g=>g.key===state?.groupKey);
  if (state&&!current) clearGroup();
  if (state&&current.title===state.group) state.groupLabel=current.label;
  if (!state) return replace([{view:'groups',me,groups}]);
  if (route().view==='groups') {
    Object.assign(route(),{me,groups});
    return render();
  }
  go('groups',{me,groups});
}
async function listGroups() {
  if (busy||!tg?.initData) return;
  stopPolling();
  clearPicker();
  notify('');
  setBusy(true);
  try {
    showGroups(await request('/api',{action:'groups'},undefined,state?.groupKey,state?.me??route()?.me));
  } catch(err) {
    if (unauth(err)||!state) launchScreen(problemText(err),'groups');
    else notify(problemText(err));
  } finally {setBusy(false)}
}
function selectGroup(index) {
  const p=route();
  if (p?.view!=='groups'||!Number.isInteger(index)||!p.groups[index]) return;
  const key=p.groups[index].key;
  if (state?.groupKey===key) return back();
  return start(key,p.me,p.groups[index]);
}
async function start(key,me,choice) {
  if (busy) return;
  if (!tg?.initData) {
    launchScreen('В группе Telegram отправьте /app и нажмите кнопку бота, чтобы открыть общие расходы.');
    return;
  }
  setBusy(true);
  launchScreen(key?'Открываю группу…':'Открываю расходы группы…');
  try {
    const data=await request('/api',{action:'state',open:true},undefined,key,me);
    if (data.groups) return showGroups(data);
    install(data,choice);
    if (state.focus!=null) openBill(state.focus,true);
    else if (state.entry==='expense') { tab('home');handle('expense'); }
    else if (state.entry==='check') tab('bills');
    else if (state.entry==='balance') tab('balance');
    else if (!key&&launch.startsWith('receipt_')) {
      tab('bills');
      notify('Чек из ссылки уже закрыт или недоступен. Проверьте историю.');
    } else tab('home');
    if (state.notice) notify(state.notice);
  } catch(err) {
    launchScreen(problemText(err),unauth(err)||key?'groups':'retry');
  } finally {setBusy(false)}
}
async function refreshAfterConflict(error) {
  const old=route(),priorCurrency=groupCurrency();
  try {
    install(await loadState());
  } catch(err) {
    if (unauth(err)) launchScreen(problemText(err),'groups');
    else if (old.action==='deleteExpense') launchScreen('История изменилась. Загрузите её заново.','retry');
    else notify(problemText(error)+' Обновите данные.');
    return;
  }
  if (priorCurrency!==groupCurrency()&&(old.view==='expense'||(old.view==='edit'&&old.id==null))) {
    render();
    return notify('Валюта расчётов теперь '+groupCurrency()+'. Проверьте сумму перед отправкой.');
  }
  if (old.action==='deleteExpense') tab('history');
  else if (old.view==='pay'||old.action==='setCurrency') tab('balance');
  else if (['upload','expense'].includes(old.view)||(old.view==='edit'&&old.id==null)) tab('history');
  else if (old.id!=null&&!bill(old.id)) tab('bills');
  else if (old.view==='edit'&&old.id!=null&&
           (bill(old.id).currency||groupCurrency())===old.currency) {
    old.conflict=true;
    delete old.pick;
    old.revision=bill(old.id).revision;
    render();
  } else if (['edit','confirm','dish','exchange'].includes(old.view)&&old.id!=null) back();
  else render();
  notify(problemText(error));
}
async function send(payload,endpoint='/api') {
  if (busy) return;
  stopPolling();
  setBusy(true);
  const old=route();
  const scan=endpoint==='/scan';
  const action=payload.action;
  if (scan) {old.pending=true;render(0)}
  try {
    const result=await request(endpoint,payload);
    if (endpoint==='/photo') {
      go('photo',{url:URL.createObjectURL(result)});
      return;
    }
    install(result);
    let feedback='';
    if (scan||action==='expense'||action==='manual') {
      if (state.focus!=null) openBill(state.focus,true);
      else tab('bills');
      feedback=state.focus==null?'Список чеков обновлён':'Черновик создан';
    } else if (action==='deleteExpense') {
      tab('history');
      feedback='Расход удалён. Баланс пересчитан.';
    } else if (action==='setCurrency') {
      tab('balance');
      feedback='Валюта расчётов · '+groupCurrency();
    } else if (action==='save'||action==='settle') {
      tab('balance');
      feedback=action==='save'?'Расчёт завершён':'Возврат учтён';
    } else if (action==='cancel') {
      tab('bills');feedback='Расчёт отменён';
    } else if (['dish','edit','confirm','exchange'].includes(old.view)) {
      back();
      const current=bill(old.id);
      if (old.pick!=null&&current&&route().view==='bill'&&route().id===old.id) {
        // The editor skips blank rows when sending the updated list.
        const index=old.view==='edit'?filledLines(old).indexOf(old.lines[old.pick]):old.pick;
        if (current.byItem&&current.items[index]?.amount>0) route().mode=1;
        startAssignment(current,index);
      } else if ((old.assign||action==='mode')&&current?.byItem) window.scrollTo(0,0);
    } else {
      render();
      if (action==='state') feedback='Данные обновлены';
    }
    if (state.notice||feedback) notify(state.notice||feedback);
  } catch(err) {
    if (unauth(err)) return launchScreen(problemText(err),'groups');
    if (scan) {old.pending=false;render(0)}
    if (err.code===409) await refreshAfterConflict(err);
    else {
      if (['expense','exchange','edit'].includes(old.view)) updateQuote(old);
      warn(problemText(err));
    }
  } finally {setBusy(false)}
}
function mutate(action,extra={},source=bill(route().id)) {
  if (!source) return notify('Расчёт уже закрыт.');
  return send({action,id:source.id,revision:source.revision,...extra});
}
// A background read never overwrites a form, a newer selection or an acknowledgement.
async function sync(force=false) {
  if (!state||busy||polling||document.hidden) return;
  const p=route();
  if (p.view!=='bill'&&stack.length>1) return;
  if (!force&&Date.now()-lastRefresh<(state.scanning?3500:p.view==='bill'?7000:22000)) return;
  const active=new AbortController();
  polling=active;lastRefresh=Date.now();
  try {
    const updated=await loadState(active);
    if (active!==polling||p!==route()||busy) return;
    const different=['group','people','drafts','version','groupCurrency','canSetCurrency','currencyLocked','scanning','scanNotice'].some(key=>JSON.stringify(state[key])!==JSON.stringify(updated[key]));
    if (!different) return;
    const before=p.view==='bill'&&bill(p.id);
    install(updated);
    const current=p.view==='bill'&&bill(p.id);
    if (before&&!current) {tab('bills');notify('Расчёт закрыт или истёк.');return}
    if (current&&!names.has(p.person)) p.person=state.me;
    render();
  } catch(err) {
    if (active!==polling) return;
    if (unauth(err)) launchScreen(problemText(err),'groups');
    else if (p.view==='bill') notify('Не удалось обновить чек. Нажмите «Обновить».');
  } finally {
    if (active===polling) polling=null;
  }
}


function handle(cmd,a,z) {
  const p=route();
  const b=bill(p.id);
  const k=Number(a);
  switch(cmd) {
    case 'back':return back();
    case 'tab':return tab(a);
    case 'theme':appearance=appearance==='dark'?'light':'dark';applyTheme();return render();
    case 'refresh':return send({action:'state'});
    case 'members':return go('members');
    case 'filter':p.filter=k;return render();
    case 'expense':return go('expense',{value:'',title:'',people:[state.me],currency:groupCurrency(),nonce:nonce()});
    case 'exchange':
      if (b&&owner(b)) go('exchange',exchangeData(b));
      return;
    case 'applyCurrency':
      if (fxError(p)) return warn(fxError(p));
      return mutate('currency',fxData(p),p);
    case 'groupCurrency':
      if (canChangeGroupCurrency()) {
        go('currencies',{currency:groupCurrency(),group:true});
      }
      return;
    case 'choose':return go('currencies',{currency:p.currency});
    case 'chooseCurrency':{
      if (!Object.hasOwn(state.currencies||{RUB:2},a)) return;
      if (p.group) {
        if (p.currency===a) return back();
        return go('confirm',{action:'setCurrency',currency:a,title:'Валюта расчётов · '+a+'?',
          message:'Новые долги и возвраты группы «'+state.groupLabel+'» будут в '+a+'. Валюта прошлых операций сохранится.',
          cta:'Перейти на '+a});
      }
      stack.at(-2).currency=a;
      return back();
    }
    case 'customTime':
      p.editTime=true;
      p.occurredAt??=Math.floor(Date.now()/1000);
      p.local=localTime(p.occurredAt);
      return render();
    case 'resetTime':
      p.editTime=false;
      p.occurredAt=p.originalTime;
      p.quoteKey=null;
      return render();
    case 'person':p.people=toggle(p.people,k);return render();
    case 'allPeople':p.people=p.people.length===ids.length?[]:[...ids];return render();
    case 'detail':return go('detail',{id:k});
    case 'deleteExpense':{
      const event=state.history.find(e=>e.id===p.id);
      if (p.view!=='detail'||!canDelete(event)) return;
      return go('confirm',{action:'deleteExpense',id:event.id,version:state.version,
        title:'Удалить расход «'+event.title+'» на '+money(event.amount,event.groupCurrency)+'?',
        message:'Операция от '+stamp(event.occurredAt||event.date)+' исчезнет из истории группы «'+state.groupLabel+'». Долги пересчитаются. Подтверждённые возвраты сохранятся. Если вам уже вернули деньги, может появиться обратный долг.',
        cta:'Да, удалить расход'});
    }
    case 'pair':{
      const d=state.debts.find(d=>d.from===k&&d.to===Number(z));
      if (d) go('pair',{d,version:state.version});
      return;
    }
    case 'pay':if (p.d.to===state.me) go('pay',{d:p.d,version:p.version});return;
    case 'settle':return send({action:'settle',from:p.d.from,version:p.version});
    case 'camera':
    case 'gallery':{
      clearPicker();
      const input=root.querySelector('#'+cmd);
      picker={input,route:p};
      return input.click();
    }
    case 'scan':return send(p.file,'/scan');
    case 'photo':return send({id:p.id},'/photo');
    case 'zoom':p.zoom=!p.zoom;return render();
    case 'manual':return go('edit',editData());
    case 'addLine':
      if (p.lines.length>=200) return warn('В одном чеке может быть не больше 200 позиций.');
      p.lines.push(['','']);
      render();
      stage.querySelector(`[data-line="${p.lines.length-1}"]`)?.focus();
      return;
    case 'removeLine':
      p.lines.splice(k,1);
      if (p.pick===k) delete p.pick;
      else if (p.pick>k) p.pick--;
      if (!p.lines.length) p.lines.push(['','']);
      return render();
    case 'saveLines':return submitLines(p);
    case 'reloadEdit':
      Object.assign(p,editData(b),{conflict:false});
      return render(0);
    case 'bill':return openBill(k);
    case 'edit':if (b&&owner(b)) go('edit',editData(b));return;
    case 'modeView':p.mode=k;return render();
    case 'selectPerson':p.person=k;return render();
    case 'claim':return mutate('claim',{index:k,people:toggle(b.items[k].people,p.person)});
    case 'participant':return mutate('participants',{people:toggle(b.people,k)});
    case 'setAll':return mutate('participants',{people:ids.every(id=>b.people.includes(id))?[]:ids});
    case 'assign':return startAssignment(b,a==null?undefined:k);
    case 'dish':return startAssignment(b,k);
    case 'saveDish':return mutate('claim',{index:p.index,people:p.people},p);
    case 'cancel':return go('confirm',{id:b.id,revision:b.revision,action:'cancel',
      title:b.expense?'Отменить расход?':'Отменить чек?',message:'Черновик «'+b.title+'» исчезнет. Баланс останется прежним.',
      cta:'Да, отменить'});
    case 'mode':return !b.byItem?startAssignment(b):go('confirm',{id:b.id,revision:b.revision,action:'mode',
      title:'Разделить поровну?',message:'Проверьте состав участников после переключения. Вы сможете добавить или убрать людей.',
      cta:'Разделить поровну'});
    case 'confirm':
      if (p.view!=='confirm') return;
      if (p.action==='setCurrency') return send({action:p.action,currency:p.currency});
      if (p.action==='deleteExpense') return send({action:p.action,id:p.id,version:p.version});
      return mutate(p.action,{},p);
    case 'save':return mutate('save');
  }
}
stage.addEventListener('input',event=>{
  const el=event.target,p=route();
  if (!state||!p||el.isConnected===false) return;
  const box=stage.querySelector('.err');
  if (box) box.textContent='';
  if (p.view==='currencies'&&el.name==='currencySearch') {
    p.search=el.value;
    stage.querySelector('#fx-results').innerHTML=currencyRows(p);
    return;
  }
  if (el.name==='paidAt') {
    p.local=el.value;
    p.occurredAt=Math.floor(new Date(p.local).getTime()/1000);
    updateQuote(p);
    return;
  }
  if (p.view==='expense') {
    if (el.name==='amount') {
      p.value=el.value;
      updateQuote(p);
    }
    if (el.name==='title') p.title=el.value;
  }
  if (p.view==='edit') {
    if (el.name==='checkTotal'&&!p.qr) p.target=el.value;
    else if (el.name==='discount') p.discount=el.value;
    else if (el.dataset.line!=null) p.lines[+el.dataset.line][+el.dataset.part]=el.value;
    updateMatch(p);
    if (p.id==null&&(el.dataset.part==='1'||el.name==='discount')) updateQuote(p);
  }
});
stage.addEventListener('submit',event=>{
  event.preventDefault();
  if (!busy&&route()?.view==='expense') submitExpense(route());
});
stage.addEventListener('click',event=>{
  const el=event.target.closest('button[data-act]');
  if (!el||el.isConnected===false||el.disabled||busy) return;
  if (el.dataset.act==='retry') return start();
  if (el.dataset.act==='groups') return listGroups();
  if (el.dataset.act.startsWith('switch:')) return selectGroup(Number(el.dataset.act.slice(7)));
  if (!state) return;
  handle(...el.dataset.act.split(':'));
});
root.querySelectorAll('input[type="file"]').forEach(el=>{
  el.addEventListener('change',()=>{
    const file=el.files[0];
    el.value='';
    pickFile(file,el);
  });
});
root.addEventListener('keydown',e=>{if(e.key==='Escape'&&!busy) back()});
document.addEventListener('visibilitychange',()=>{if (!document.hidden) sync(true)});
tg?.BackButton?.onClick(()=>{if(!busy) back()});
tg?.onEvent?.('themeChanged',()=>{
  appearance=tg.colorScheme;
  applyTheme();
  if (state&&stack.length===1) render();
});
applyTheme();
tg?.ready?.();
tg?.expand?.();
start();
setInterval(sync,4000);
})();
