/**
 * tc_calc_test.js — 交易计算卡片专项回归（Jest 格式）
 *
 * 运行方式：
 *   node tools/run_jest_lite.js tests/tc_calc_test.js
 *   npx jest tests/tc_calc_test.js
 *
 * 直接从 app.js 截取真实生产函数（tcCalc / tcPosition / tcHoldOf / tcAccRows / tcFees / tcConf），
 * 在 vm 沙箱中注入最小数据源（holdView / localStorage），不复制生产计算逻辑。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const APP_PATH = path.join(__dirname, '..', 'app.js');
const APP_SRC = fs.readFileSync(APP_PATH, 'utf8');

function slice(start, end) {
  const s = APP_SRC.indexOf(start);
  const e = APP_SRC.indexOf(end, s + start.length);
  if (s < 0 || e < 0) throw new Error('app.js 交易计算代码定位失败: ' + start);
  return APP_SRC.slice(s, e);
}

const TC_SRC = [
  slice("  const TCALC_KEY = 'chan.tradeCalc';", '  function tcKv('),
  slice('  function tcAccRows(accId) {', '  // 盘口联动'),
  slice('  function tcHoldOf(code) {', '  // 最新盈亏的估值价'),
  'globalThis.__TC = { tcCalc, tcPosition, tcHoldOf, tcFees, tcConf, tcState, TC_MK, TC_ACC_DEF };',
].join('\n');

const ZERO_FEE = { commRate: 0, minComm: 0, stampRate: 0, stampMode: 'none', transferRate: 0, otherFee: 0 };
const CODE = '600000';

function loadTC(rows, saved) {
  const store = new Map([['chan.tradeCalc', JSON.stringify(Object.assign({ sel: '94907111' }, saved))]]);
  const ctx = {
    console,
    localStorage: { getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)) },
    holdView: () => ({ accounts: [{ id: '94907111', rows: rows || [] }] }),
  };
  vm.createContext(ctx);
  vm.runInContext(TC_SRC, ctx, { filename: 'app.js#tcCalc' });
  return ctx.__TC;
}

function calc(rows, inp, fee) {
  return loadTC(rows).tcCalc(fee || ZERO_FEE, Object.assign({ code: CODE }, inp));
}

function close(actual, expected, eps = 1e-6) {
  expect(typeof actual).toBe('number');
  expect(Number.isFinite(actual)).toBe(true);
  expect(Math.abs(actual - expected) < eps).toBe(true);
}

function noBadNumbers(obj) {
  Object.keys(obj || {}).forEach(k => {
    const v = obj[k];
    if (typeof v === 'number') expect(Number.isFinite(v)).toBe(true);
    else if (v && typeof v === 'object') noBadNumbers(v);
  });
}

describe('交易计算：卖出盈亏以卖出前摊薄成本为基准', () => {
  test('1. 部分卖出：100股@10 卖50股净收600 → 盈亏100、余50股成本8', () => {
    const r = calc([{ code: CODE, qty: 100, cost: 10 }], { sellPx: '12', sellQty: '50' });
    expect(r.msg).toBe('');
    close(r.sell.net, 600);
    close(r.sell.pnl, 100);
    close(r.sell.pct, 0.2);
    close(r.pos.qty, 50);
    close(r.pos.cost, 8);
    noBadNumbers(r);
  });

  test('2. 全部卖出：100股@10 卖100股净收1200 → 盈亏200、余0股成本null', () => {
    const r = calc([{ code: CODE, qty: 100, cost: 10 }], { sellPx: '12', sellQty: '100' });
    expect(r.msg).toBe('');
    close(r.sell.pnl, 200);
    close(r.pos.qty, 0);
    expect(r.pos.cost).toBeNull();
    noBadNumbers(r);
  });

  test('3. 先买后卖：100股@10 + 买100股付1020 + 卖50股净收600 → 摊薄10.1、盈亏95、余150股成本9.4666667', () => {
    const r = calc([{ code: CODE, qty: 100, cost: 10 }],
      { buyPx: '10.2', buyQty: '100', sellPx: '12', sellQty: '50' });
    expect(r.msg).toBe('');
    close(r.buy.pay, 1020);
    close(r.sell.pnl, 95);
    close(r.pos.qty, 150);
    close(r.pos.cost, 1420 / 150);
    close(r.pos.cost, 9.4666667, 1e-6);
    noBadNumbers(r);
  });

  test('4. 原持仓成本未知：卖出盈亏与剩余成本均保持未知（null），不得显示0或虚假盈利', () => {
    const r = calc([{ code: CODE, qty: 100, cost: null }], { sellPx: '12', sellQty: '50' });
    expect(r.msg).toBe('');
    expect(r.sell.pnl).toBeNull();
    expect(r.sell.pct).toBeNull();
    close(r.pos.qty, 50);
    expect(r.pos.cost).toBeNull();
    noBadNumbers(r);
  });

  test('5. 卖出费用：净收入扣费，盈亏按净收入减卖出前成本计算', () => {
    const tc = loadTC([{ code: CODE, qty: 100, cost: 10 }]);
    const f = tc.tcConf('94907111', 'sh');
    const r = tc.tcCalc(f, { code: CODE, sellPx: '12', sellQty: '50' });
    close(r.sell.amt, 600);
    close(r.sell.comm, 0.06);
    close(r.sell.stamp, 0.3);
    close(r.sell.transfer, 0.006);
    close(r.sell.total, 0.366);
    close(r.sell.net, 600 - 0.366);
    close(r.sell.pnl, r.sell.net - 10 * 50);
    close(r.pos.cost, (1000 - r.sell.net) / 50);
    noBadNumbers(r);

    // 5 元保底账户：佣金按最低收 5 元，净收入与盈亏同步扣减
    const tc2 = loadTC([{ code: CODE, qty: 100, cost: 10 }]);
    const f2 = tc2.tcConf('44862220', 'sh');
    const r2 = tc2.tcCalc(f2, { code: CODE, sellPx: '12', sellQty: '50' });
    close(r2.sell.comm, 5);
    close(r2.sell.net, 600 - (5 + 0.3 + 0.006));
    close(r2.sell.pnl, r2.sell.net - 10 * 50);
  });

  test('6. 买入费用：实付含买入费用，买入后摊薄成本与卖出盈亏同步', () => {
    const tc = loadTC([{ code: CODE, qty: 100, cost: 10 }]);
    const f = tc.tcConf('44862220', 'sh');
    const r = tc.tcCalc(f, { code: CODE, buyPx: '10', buyQty: '100', sellPx: '12', sellQty: '50' });
    close(r.buy.amt, 1000);
    close(r.buy.comm, 5);
    close(r.buy.transfer, 0.01);
    close(r.buy.pay, 1005.01);
    close(r.buy.costPx, 10.0501);
    const beforeSell = (1000 + r.buy.pay) / 200;
    close(beforeSell, 10.02505);
    close(r.sell.net, 594.694);
    close(r.sell.pnl, 93.4415);
    close(r.sell.pnl, r.sell.net - beforeSell * 50);
    close(r.pos.cost, (1000 + r.buy.pay - r.sell.net) / 150);
    noBadNumbers(r);
  });

  test('7. 超额卖出保护：卖出数量大于持仓＋本次买入时拒绝计算', () => {
    const r = calc([{ code: CODE, qty: 100, cost: 10 }], { sellPx: '12', sellQty: '101' });
    expect(r.sell).toBeNull();
    expect('pos' in r).toBe(false);
    expect(r.msg).toBe('卖出数量不能大于当前持仓＋本次买入');

    const r2 = calc([{ code: CODE, qty: 100, cost: 10 }],
      { buyPx: '10', buyQty: '100', sellPx: '12', sellQty: '201' });
    expect(r2.sell).toBeNull();
    expect(r2.msg).toBe('卖出数量不能大于当前持仓＋本次买入');
    noBadNumbers(r);
    noBadNumbers(r2);
  });

  test('8. 边界值：0股 / 无效数量 / 空值 / 异常成本 / 无持仓不产生 NaN 或 Infinity', () => {
    const empty = calc([], {});
    expect(empty.buy).toBeNull();
    expect(empty.sell).toBeNull();
    expect(empty.msg).toContain('买入价格与数量');
    noBadNumbers(empty);

    const noHoldSell = calc([], { sellPx: '12', sellQty: '10' });
    expect(noHoldSell.sell).toBeNull();
    expect(noHoldSell.msg).toBe('无持仓，请先填写有效的买入价格与数量');
    noBadNumbers(noHoldSell);

    const zeroBuy = calc([], { buyPx: '0', buyQty: '100' });
    expect(zeroBuy.buy).toBeNull();
    noBadNumbers(zeroBuy);

    const badQty = calc([], { buyPx: '10', buyQty: 'abc' });
    expect(badQty.buy).toBeNull();
    noBadNumbers(badQty);

    const zeroSell = calc([{ code: CODE, qty: 100, cost: 10 }], { sellPx: '12', sellQty: '0' });
    expect(zeroSell.sell).toBeNull();
    expect(zeroSell.msg).toBe('卖出数量无效（需 > 0）');
    noBadNumbers(zeroSell);

    const badSellPx = calc([{ code: CODE, qty: 100, cost: 10 }], { sellPx: '-1', sellQty: '10' });
    expect(badSellPx.sell).toBeNull();
    expect(badSellPx.msg).toBe('卖出价格无效（需 > 0），卖出区不计');
    noBadNumbers(badSellPx);

    for (const bad of [NaN, Infinity, -Infinity, -10, 0, undefined, 'bad']) {
      const r = calc([{ code: CODE, qty: 100, cost: bad }], { sellPx: '12', sellQty: '50' });
      expect(r.sell.pnl).toBeNull();
      expect(r.pos.cost).toBeNull();
      close(r.pos.qty, 50);
      noBadNumbers(r);
    }

    for (const q of [0, -10, NaN, null, undefined]) {
      const tc = loadTC([{ code: CODE, qty: q, cost: 10 }]);
      expect(tc.tcHoldOf(CODE)).toBeNull();
      const r = tc.tcCalc(ZERO_FEE, { code: CODE, sellPx: '12', sellQty: '10' });
      expect(r.sell).toBeNull();
      expect(r.msg).toBe('无持仓，请先填写有效的买入价格与数量');
      noBadNumbers(r);
    }
  });
});
