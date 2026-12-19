const test = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {runInThisContext} = require('node:vm');
// Test the exact calculator shipped in the offline HTML, without running any UI code.
const html = readFileSync(join(__dirname, 'index.html'), 'utf8');
const calculator = html.match(/const Finance = \(\(\) => \{[\s\S]*?^\}\)\(\);/m);
assert.ok(calculator, 'Expected Finance module in prototype/index.html');
const F = runInThisContext('(() => {' + calculator[0] + ' return Finance; })()');

test('parse accepts grouped rubles and returns integer kopecks', () => {
  const examples = [
    [' 1 200,50 ', 120050], ['1200.5', 120050], ['0,01', 1], ['0.29', 29],
    ['1\u202f250\u00a0000.5 ₽', 125000050], ['123₽', 12300], ['99 999 999,99', 9999999999],
    ['99999999', 9999999900], ['2.01', 201], ['0.1', 10],
  ];
  for (const [str, amount] of examples) assert.equal(F.parse(str), amount, str);
});

test('demo dinner offsets a previous taxi debt, then a confirmed return closes that pair', () => {
  const items = [[960,[0]], [960,[1]], [420,[0,1]], [340,[2]], [260,[3]], [650,[0,1,2,3,4]]]
    .map(([rubles, people]) => ({amount: rubles * 100, people}));
  const shares = F.allocate(items);
  assert.deepEqual(shares, {0:130000, 1:130000, 2:47000, 3:39000, 4:13000});
  const events = [
    {type:'expense', payer:1, shares:F.split(144000, [0,1])},
    {type:'expense', payer:0, shares},
  ];
  assert.equal(F.balance(events, 1).net, -58000);
  events.push({type:'payment', from:1, to:0, amount:58000});
  assert.equal(F.balance(events, 1).net, 0);
  assert.equal(F.balance(events, 0).net, 99000);
});

test('parse rejects ambiguous, non-positive, and oversized inputs', () => {
  for (const str of [null, 100, '', '0', '0,00', '-1', '+1', '.25', '1.', '1.000', '1,2.3',
    '2e3', '1 23', '01 000 00', '1  000', '12 3456', '1 000, 40', '1200 Такси',
    '12₽₽', '123456789', '100 000 000', '100000000.50']) assert.equal(F.parse(str), null, String(str));
});

test('split is exact, deterministic by numeric ID, and skips duplicate IDs', () => {
  const ids = Object.freeze([4, 1, 3, 0, 2, 1]);
  assert.deepEqual(F.split(2, ids), {0: 1, 1: 1, 2: 0, 3: 0, 4: 0});
  assert.deepEqual(F.split(5, [3, 2]), {2: 3, 3: 2});
  assert.deepEqual(F.split(5, []), {});
  assert.deepEqual(F.split(0, [0]), {});
  for (const value of [1, 2, 3, 4, 5, 6, 12501, 9999999999]) {
    const shares = Object.values(F.split(value, ids));
    assert.equal(shares.reduce((sum, n) => sum + n, 0), value);
    assert.ok(Math.max(...shares) - Math.min(...shares) <= 1);
  }
});

test('allocate rounds once per set and ignores unclaimed or free items', () => {
  const items = [
    {amount: 101, people: [1, 2]}, {amount: 101, people: [2, 1, 2]},
    {amount: 299, people: [0, 2]}, {amount: 1000, people: []}, {amount: 0, people: [3]},
  ];
  assert.deepEqual(F.allocate(items), {0: 150, 1: 101, 2: 250});
  assert.deepEqual(F.allocate([]), {});
});

test('partial payment, opposite expense, no cross-pair cancellation, and settlement', () => {
  const events = [
    {type: 'expense', payer: 0, shares: {0: 200, 2: 400}},
    {type: 'payment', from: 2, to: 0, amount: 300},
    {type: 'expense', payer: 2, shares: {0: 25, 2: 20}},
    {type: 'expense', payer: 1, shares: {0: 30, 2: 50}},
    {type: 'expense', payer: 2, shares: {1: 100}},
  ];
  assert.deepEqual(F.debts(events), [
    {from: 0, to: 1, amount: 30}, {from: 2, to: 0, amount: 75}, {from: 1, to: 2, amount: 50},
  ]);
  assert.deepEqual(F.balance(events), {incoming: 75, outgoing: 30, net: 45});
  assert.deepEqual(F.balance(events, 2), {incoming: 50, outgoing: 75, net: -25});
  assert.equal([0, 1, 2, 3, 4].reduce((sum, id) => sum + F.balance(events, id).net, 0), 0);
  for (const payment of F.debts(events)) events.push({type: 'payment', ...payment});
  assert.deepEqual(F.debts(events), []);
  assert.deepEqual(F.balance(events), {incoming: 0, outgoing: 0, net: 0});
});
