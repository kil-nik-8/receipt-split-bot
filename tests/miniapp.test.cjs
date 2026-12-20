// Run with: node --test tests/miniapp.test.cjs
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {readFileSync} = require('node:fs');
const source = readFileSync(__dirname + '/../miniapp/app.js', 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

const json = data => ({ok: true, status: 200, json: async () => structuredClone(data)});

function makeRoomState(overrides = {}) {
  return {
    room: {id: 'r_1', title: 'Пятница', inviteCode: 'INV123', simplifyDebts: true, linkedChatId: null},
    myMemberId: 1,
    members: [
      {id: 1, userId: 101, name: 'Артём', isGuest: false, sbp: {phone: '+7 999 111-22-33', bank: 'Т-Банк', note: ''}},
      {id: 2, userId: 202, name: 'Борис', isGuest: false, sbp: {phone: '+7 999 444-55-66', bank: 'Сбер', note: ''}},
    ],
    bills: [
      {
        id: 'b_1', roomId: 'r_1', kind: 'receipt', status: 'draft', title: 'Frank By Basta',
        payerMemberId: 1, splitMode: 'items', subtotal: 269000, adjustmentAmount: 0, adjustmentLabel: '',
        total: 269000, printedTotal: 269000, source: 'fns', hasPhoto: true, revision: 1, structVersion: 1,
        createdBy: 101, createdAt: 1765000000, updatedAt: 1765000000, committedAt: null,
        items: [
          {id: 10, name: 'Стейк', note: 'medium', amount: 159000, claims: [{memberId: 1, weight: 1}]},
          {id: 11, name: 'Пиво', note: null, amount: 110000, claims: []},
        ],
        dropped: [{id: 12, name: 'Стол 43', note: null, amount: 4300, claims: []}],
        splits: [], shares: {'1': 159000}, unclaimedCount: 1, unclaimedAmount: 110000,
      },
    ],
    settlements: [],
    balances: {net: {'1': 50000, '2': -50000}, debts: [{from: 2, to: 1, amount: 50000}], simplified: true, pendingSettlements: []},
    ...overrides,
  };
}

async function bootApp({signed = true, search = '', responder} = {}) {
  const calls = [];
  const events = {};
  const status = {textContent: ''};
  const error = {textContent: '', scrollIntoView() {}};
  const storage = new Map();
  const stage = {
    innerHTML: '',
    addEventListener(k, fn) { events[k] = fn; },
    setAttribute() {},
    querySelector(sel) {
      if (sel === '.err') return error;
      if (sel === '#expSummary' || sel === '#editTotalVal') return {textContent: ''};
      return null;
    },
    querySelectorAll() { return []; },
  };
  const file = {click() {}, addEventListener(k, fn) { events['file_' + k] = fn; }, value: ''};
  const root = {
    dataset: {},
    addEventListener() {},
    querySelectorAll() { return [file]; },
    querySelector(sel) {
      if (sel === '#collector-screen') return stage;
      if (sel === '#collector-status') return status;
      if (sel === '#gallery' || sel === '#camera') return file;
      return {innerHTML: ''};
    },
  };
  const copied = [];

  vm.runInNewContext(source, {
    window: {
      Telegram: signed ? {WebApp: {initData: 'signed_init', initDataUnsafe: {}, colorScheme: 'light', ready() {}, expand() {}, BackButton: {show() {}, hide() {}, onClick() {}}}} : undefined,
      scrollTo() {}, scrollY: 0, open() {},
    },
    location: {search},
    matchMedia: () => ({matches: false}),
    localStorage: {
      getItem: k => storage.get(k) ?? null,
      setItem: (k, v) => storage.set(k, String(v)),
    },
    navigator: {clipboard: {writeText: async txt => { copied.push(txt); }}},
    document: {getElementById: () => root, documentElement: {dataset: {}}, addEventListener() {}, hidden: false},
    AbortController, URLSearchParams, URL, setInterval() { return 1; }, setTimeout, clearTimeout,
    confirm: () => true,
    prompt: () => '500',
    fetch: async (path, opts = {}) => {
      const body = typeof opts.body === 'string' ? JSON.parse(opts.body) : opts.body;
      calls.push({path, method: opts.method || 'GET', body, headers: opts.headers || {}});
      return responder(path, opts.method || 'GET', body);
    },
  });
  await flush();
  await flush();

  return {
    calls, stage, status, error, copied,
    async click(act) {
      assert.ok(stage.innerHTML.includes(`data-act="${act}"`), `Expected button ${act}`);
      events.click({target: {closest: () => ({dataset: {act}, disabled: false})}});
      await flush();
      await flush();
    },
    input(name, value, dataset = {}) {
      events.input({target: {name, value, dataset}});
    },
    async submit(id) {
      events.submit({preventDefault() {}, target: {id}});
      await flush();
      await flush();
    },
  };
}

test('outside Telegram renders launch hint and makes no API calls', async () => {
  const app = await bootApp({signed: false, responder: () => { throw new Error('no fetch'); }});
  assert.equal(app.calls.length, 0);
  assert.match(app.stage.innerHTML, /Откройте Collector через бота/);
});

test('auth -> auto-opens single room -> 1-step expense with preselected members', async () => {
  const rs = makeRoomState();
  const app = await bootApp({
    responder(path, method, body) {
      if (path === '/api/auth') {
        return json({
          token: 'sess.tok',
          user: {id: 101, name: 'Артём', sbp: {phone: '', bank: '', note: ''}},
          botUsername: 'test_bot',
          rooms: [{id: 'r_1', title: 'Пятница', inviteCode: 'INV123', memberCount: 2, draftCount: 1, myMemberId: 1, myNet: 50000}],
          orphanDrafts: [],
        });
      }
      if (path === '/api/rooms/r_1') return json(rs);
      if (path === '/api/rooms/r_1/expenses' && method === 'POST') {
        assert.equal(body.title, 'Такси');
        assert.equal(body.total, 120000);
        assert.equal(body.commit, true);
        assert.equal(body.splits.length, 2); // all members preselected!
        return json({...rs, bill: {id: 'b_new', kind: 'expense', status: 'committed', title: 'Такси', total: 120000}});
      }
      throw new Error('Unexpected ' + method + ' ' + path);
    },
  });

  assert.match(app.stage.innerHTML, /Пятница/);
  assert.match(app.stage.innerHTML, /Frank By Basta/);

  await app.click('newExpense');
  app.input('amount', '1200');
  app.input('title', 'Такси');
  await app.submit('expenseForm');
  assert.ok(app.calls.some(c => c.path === '/api/rooms/r_1/expenses'));
});

test('optimistic portion claim, tips chip, and restore dropped OCR line', async () => {
  const rs = makeRoomState();
  const app = await bootApp({
    responder(path, method, body) {
      if (path === '/api/auth') {
        return json({
          token: 'sess.tok', user: {id: 101, name: 'Артём', sbp: {}}, botUsername: 'test_bot',
          rooms: [{id: 'r_1', title: 'Пятница', inviteCode: 'INV123', memberCount: 2, draftCount: 1, myMemberId: 1, myNet: 0}],
          orphanDrafts: [],
        });
      }
      if (path === '/api/rooms/r_1') return json(rs);
      if (path === '/api/bills/b_1/claim' && method === 'POST') {
        const updated = structuredClone(rs.bills[0]);
        updated.items[1].claims = [{memberId: body.memberId, weight: body.weight}];
        updated.unclaimedCount = 0;
        return json({bill: updated});
      }
      if (path === '/api/bills/b_1' && method === 'PATCH') {
        const updated = structuredClone(rs);
        if (body.adjustmentAmount != null) updated.bills[0].adjustmentAmount = body.adjustmentAmount;
        if (body.restoreItemId === 12) {
          updated.bills[0].items.push(updated.bills[0].dropped.pop());
        }
        return json({bill: updated.bills[0], ...updated});
      }
      throw new Error('Unexpected ' + method + ' ' + path);
    },
  });

  await app.click('openBill:b_1');
  assert.match(app.stage.innerHTML, /medium/);
  assert.match(app.stage.innerHTML, /Отброшенные строки/);

  await app.click('toggleClaim:b_1:11:1');
  const claimCall = app.calls.find(c => c.path === '/api/bills/b_1/claim');
  assert.deepEqual(claimCall.body, {itemId: 11, memberId: 1, weight: 1});

  await app.click('tipPct:b_1:10');
  const tipCall = app.calls.find(c => c.path === '/api/bills/b_1' && c.body.adjustmentAmount === 26900);
  assert.ok(tipCall);

  await app.click('restoreItem:b_1:12');
  const restoreCall = app.calls.find(c => c.path === '/api/bills/b_1' && c.body.restoreItemId === 12);
  assert.ok(restoreCall);
});

test('invite flow displays guest claiming and SBP copy on pair screen', async () => {
  const rs = makeRoomState({myMemberId: 2});
  const app = await bootApp({
    search: '?launch=join_INV123',
    responder(path, method, body) {
      if (path === '/api/auth') {
        return json({
          token: 'sess.tok', user: {id: 202, name: 'Борис', sbp: {}}, botUsername: 'test_bot',
          rooms: [], orphanDrafts: [],
          invite: {inviteCode: 'INV123', roomId: 'r_1', title: 'Пятница', guests: [{id: 2, name: 'Боря'}]},
        });
      }
      if (path === '/api/rooms/join' && method === 'POST') {
        assert.equal(body.claimGuestId, 2);
        return json(rs);
      }
      if (path === '/api/rooms/r_1/settlements' && method === 'POST') {
        assert.equal(body.amount, 20000); // partial repayment 200 rub out of 500 rub!
        return json({...rs, settlement: {id: 's_1', status: 'pending', amount: 20000}});
      }
      throw new Error('Unexpected ' + method + ' ' + path);
    },
  });

  assert.match(app.stage.innerHTML, /Вы уже среди гостей/);
  await app.click('claimGuest:2');
  await app.click('tab:balance');
  await app.click('openPair:2:1:50000');
  assert.match(app.stage.innerHTML, /\+7 999 111-22-33/);
  await app.click('copySbp:+7 999 111-22-33');
  assert.deepEqual(app.copied, ['+7 999 111-22-33']);

  app.input('settleAmount', '200');
  await app.click('submitSettle');
  assert.ok(app.calls.some(c => c.path === '/api/rooms/r_1/settlements'));
});

test('creditor can open remind screen and send custom notification to debtors', async () => {
  const rs = makeRoomState();
  const app = await bootApp({
    responder(path, method, body) {
      if (path === '/api/auth') {
        return json({
          token: 'sess.tok', user: {id: 101, name: 'Артём', sbp: {}}, botUsername: 'test_bot',
          rooms: [{id: 'r_1', title: 'Пятница', inviteCode: 'INV123', memberCount: 2, draftCount: 0, myMemberId: 1, myNet: 50000}],
          orphanDrafts: [],
        });
      }
      if (path === '/api/rooms/r_1') return json(rs);
      if (path === '/api/rooms/r_1/remind' && method === 'POST') {
        assert.deepEqual(body.memberIds, [2]);
        assert.equal(body.message, 'Закинь за такси');
        return json({sent: [{memberId: 2, name: 'Борис', amount: 50000}], failed: [], previews: []});
      }
      throw new Error('Unexpected ' + method + ' ' + path);
    },
  });

  await app.click('tab:balance');
  await app.click('openRemind');
  app.input('remindMsg', 'Закинь за такси');
  await app.submit('remindForm');
  assert.match(app.stage.innerHTML, /Отправлено: Борис/);
});
