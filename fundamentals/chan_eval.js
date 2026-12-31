/* fundamentals/chan_eval.js — 阶段六联动面板的只读缠论计算桥接（复用 ../chan.js）
 * 与 tools/chan_eval.js 同口径，不修改 chan.js / notify_scan.js / app.js 任何源文件；
 * 输入 bars 必须由调用方按 bar_end 严格截断，联动结果仅作研究信息，不覆盖任何缠论信号。
 * stdin:  { code, name, period, pname, tier, bars:[{d,o,h,l,c,v}], dayBars:[...] }
 * stdout: { ok, algoVersion, indicators, chan, log }
 */
'use strict';
const path = require('path');
global.window = global;
require(path.join(__dirname, '..', 'chan.js'));
const CC = global.ChanCore;

const num = v => Number.isFinite(+v) ? +v : null;
const r4 = v => { const x = num(v); return x == null ? null : Math.round(x * 10000) / 10000; };
const d10 = v => String(v || '').slice(0, 10);

function maOf(bars, n) {
  const out = new Array(bars.length).fill(null);
  let s = 0, bad = 0;
  for (let i = 0; i < bars.length; i++) {
    const c = +bars[i].c;
    if (Number.isFinite(c)) s += c; else bad++;
    if (i >= n) { const o = +bars[i - n].c; if (Number.isFinite(o)) s -= o; else bad--; }
    if (i >= n - 1 && !bad) out[i] = s / n;
  }
  return out;
}

// 与 app.js:6912 BOLL(20,2) 同口径：20 根收盘、总体标准差
function bollOf(bars, N = 20, K = 2) {
  const up = new Array(bars.length).fill(null);
  const mb = new Array(bars.length).fill(null);
  const dn = new Array(bars.length).fill(null);
  let s = 0, s2 = 0, bad = 0;
  for (let i = 0; i < bars.length; i++) {
    const c = +bars[i].c;
    if (Number.isFinite(c)) { s += c; s2 += c * c; } else bad++;
    if (i >= N) {
      const o = +bars[i - N].c;
      if (Number.isFinite(o)) { s -= o; s2 -= o * o; } else bad--;
    }
    if (i >= N - 1 && !bad) {
      const mean = s / N;
      const sd = Math.sqrt(Math.max(0, s2 / N - mean * mean));
      mb[i] = mean; up[i] = mean + K * sd; dn[i] = mean - K * sd;
    }
  }
  return { up, mb, dn };
}

// KDJ(9,3,3)：RSV + 3 日 SMA(1/3)
function kdjOf(bars, N = 9) {
  const K = new Array(bars.length).fill(null);
  const D = new Array(bars.length).fill(null);
  const J = new Array(bars.length).fill(null);
  let k = 50, d = 50;
  for (let i = 0; i < bars.length; i++) {
    let hi = -Infinity, lo = Infinity;
    for (let j = Math.max(0, i - N + 1); j <= i; j++) {
      if (+bars[j].h > hi) hi = +bars[j].h;
      if (+bars[j].l < lo) lo = +bars[j].l;
    }
    const rsv = hi > lo ? (+bars[i].c - lo) / (hi - lo) * 100 : 50;
    k = (2 * k + rsv) / 3;
    d = (2 * d + k) / 3;
    K[i] = k; D[i] = d; J[i] = 3 * k - 2 * d;
  }
  return { k: K, d: D, j: J };
}

// Wilder RSI
function rsiOf(bars, N) {
  const out = new Array(bars.length).fill(null);
  let au = 0, ad = 0;
  for (let i = 1; i < bars.length; i++) {
    const ch = +bars[i].c - +bars[i - 1].c;
    const u = Math.max(0, ch), d = Math.max(0, -ch);
    if (i <= N) { au += u; ad += d; }
    else { au = (au * (N - 1) + u) / N; ad = (ad * (N - 1) + d) / N; }
    if (i >= N) out[i] = ad > 0 ? 100 - 100 / (1 + au / ad) : (au > 0 ? 100 : 50);
  }
  return out;
}

function indicatorsOf(bars, macd) {
  const n = bars.length;
  const ma = { 5: maOf(bars, 5), 10: maOf(bars, 10), 20: maOf(bars, 20), 30: maOf(bars, 30),
    60: maOf(bars, 60), 120: maOf(bars, 120), 250: maOf(bars, 250) };
  const boll = bollOf(bars), kdj = kdjOf(bars);
  const rsi = { 6: rsiOf(bars, 6), 12: rsiOf(bars, 12), 24: rsiOf(bars, 24) };
  const volMa = { 5: maOf(bars.map(b => ({ c: b.v })), 5), 20: maOf(bars.map(b => ({ c: b.v })), 20) };
  const last = bars[n - 1] || {}, prev = bars[n - 2] || last;
  const mLast = macd[n - 1] || {}, mPrev = macd[n - 2] || mLast;
  const v5 = volMa[5][n - 2];
  const latest = {
    d: last.d || '', o: num(last.o), h: num(last.h), l: num(last.l), c: num(last.c), v: num(last.v),
    changePct: num(prev.c) ? r4((last.c - prev.c) / prev.c * 100) : null,
    amplitudePct: num(prev.c) ? r4((last.h - last.l) / prev.c * 100) : null,
    ma: Object.fromEntries(Object.entries(ma).map(([k, a]) => [k, r4(a[n - 1])])),
    macd: { dif: r4(mLast.dif), dea: r4(mLast.dea), hist: r4(mLast.hist),
      prevHist: r4(mPrev.hist), shrinking: Math.abs(mLast.hist) < Math.abs(mPrev.hist) },
    boll: { up: r4(boll.up[n - 1]), mb: r4(boll.mb[n - 1]), dn: r4(boll.dn[n - 1]),
      widthPct: r4(boll.mb[n - 1] ? (boll.up[n - 1] - boll.dn[n - 1]) / boll.mb[n - 1] * 100 : null) },
    kdj: { k: r4(kdj.k[n - 1]), d: r4(kdj.d[n - 1]), j: r4(kdj.j[n - 1]) },
    rsi: Object.fromEntries(Object.entries(rsi).map(([k, a]) => [k, r4(a[n - 1])])),
    volume: { last: num(last.v), ma5: r4(volMa[5][n - 1]), ma20: r4(volMa[20][n - 1]),
      ratio5: v5 ? r4(last.v / v5) : null },
  };
  const from = Math.max(0, n - 250);
  const series = [];
  for (let i = from; i < n; i++) {
    const row = { d: bars[i].d, c: num(bars[i].c), v: num(bars[i].v) };
    for (const [k, a] of Object.entries(ma)) row['ma' + k] = r4(a[i]);
    row.dif = r4(macd[i] && macd[i].dif); row.dea = r4(macd[i] && macd[i].dea);
    row.hist = r4(macd[i] && macd[i].hist);
    row.bollUp = r4(boll.up[i]); row.bollMb = r4(boll.mb[i]); row.bollDn = r4(boll.dn[i]);
    row.k = r4(kdj.k[i]); row.d = r4(kdj.d[i]); row.j = r4(kdj.j[i]);
    row.rsi6 = r4(rsi[6][i]); row.rsi12 = r4(rsi[12][i]); row.rsi24 = r4(rsi[24][i]);
    series.push(row);
  }
  return { latest, seriesCount: series.length, series };
}

// app.js:4304 dayZsOf / 4327 dayClsOf 的同口径纯函数（46 课每日走势分类）
const EPS = 1e-9;
function dayZsOf(br) {
  const zs = [];
  let i = 0;
  while (i + 2 < br.length) {
    const lo = Math.max(br[i].l, br[i + 1].l, br[i + 2].l);
    const hi = Math.min(br[i].h, br[i + 1].h, br[i + 2].h);
    if (hi < lo - EPS) { i++; continue; }
    let j = i + 3;
    while (j < br.length && br[j].h >= lo - EPS && br[j].l <= hi + EPS) j++;
    const last = zs[zs.length - 1];
    if (last && Math.max(last.lo, lo) <= Math.min(last.hi, hi) + EPS) last.i1 = j - 1;
    else zs.push({ i0: i, i1: j - 1, lo: lo, hi: hi });
    i = j;
  }
  return zs;
}
function dayClsOf(list) {
  const src = (list || []).filter(b => b && +b.h > 0 && +b.l > 0 && +b.c > 0
    && Number.isFinite(+b.h) && Number.isFinite(+b.l) && Number.isFinite(+b.c));
  const br = src.slice(-8).map(b => ({ d: b.d || '', o: +b.o, h: +b.h, l: +b.l, c: +b.c }));
  const n = br.length;
  const out = { n, kind: '', name: '', zs: [], hold: '', rank: '', dir: '',
    edge: null, edgeIdx: [], cross: false, c8: 0, hi: 0, lo: 0, notes: [], ok: false };
  if (n < 3) { out.notes.push('不足 3 根 30 分钟 K 线，判不了'); return out; }
  out.hi = Math.max.apply(null, br.map(b => b.h));
  out.lo = Math.min.apply(null, br.map(b => b.l));
  out.c8 = br[n - 1].c;
  out.zs = dayZsOf(br);
  if (n !== 8) out.notes.push('只有 ' + n + ' 根 30 分钟 K 线（正常交易日 8 根），按现有的判');
  const span = Math.max(out.hi - out.lo, EPS);
  const nearLo = v => Math.abs(v - out.lo) <= span * 0.08;
  const nearHi = v => Math.abs(v - out.hi) <= span * 0.08;
  if (!out.zs.length) {
    out.ok = true; out.kind = 'none'; out.name = '没有中枢 · 最强单边';
    out.dir = out.c8 >= br[0].o ? '向上' : '向下';
    out.hold = '开盘 ' + br[0].o + ' → 收盘 ' + out.c8; out.rank = '最强';
    out.notes.push('8 根里没有任何相邻 3 根重叠：这类日子很少见，很多是骗线（尤其在大级别中枢里做出来的）');
    out.notes.push('但如果出现在第三类买卖点之后，反而是大级别趋势极强、后面空间很大的信号');
    return out;
  }
  if (out.zs.length === 1) {
    const z = out.zs[0], b0 = br[0], b1 = br[1], b2 = br[2];
    const hiIn = Math.max(b0.h, b1.h, b2.h) >= out.hi - EPS;
    const loIn = Math.min(b0.l, b1.l, b2.l) <= out.lo + EPS;
    out.kind = 'one';
    out.name = (hiIn && loIn) ? '转折平衡市' : (hiIn ? '弱平衡市' : (loIn ? '强平衡市' : '转折平衡市'));
    out.hold = out.c8 > z.hi ? '收盘在中枢之上' : (out.c8 < z.lo ? '收盘在中枢之下' : '收盘在中枢内');
    if (out.name === '弱平衡市') out.rank = nearLo(out.c8) ? '最弱' : (out.c8 < z.lo ? '次弱' : (out.c8 > z.hi ? (nearHi(out.c8) ? '最强' : '较强') : '一般'));
    else if (out.name === '强平衡市') out.rank = nearHi(out.c8) ? '最强' : (out.c8 > z.hi ? '次强' : (out.c8 < z.lo ? (nearLo(out.c8) ? '最弱' : '较弱') : '一般'));
    else out.rank = out.c8 > z.hi ? '偏强' : (out.c8 < z.lo ? '偏弱' : '一般');
    out.notes.push('中枢 ' + z.lo + '–' + z.hi + '（第 ' + (z.i0 + 1) + '–' + (z.i1 + 1) + ' 根的重叠）');
    out.notes.push('46 课：只有一个中枢＝平衡市，力度最弱；强弱看收盘落在中枢的哪一侧（当前' + out.hold + '）');
    out.ok = true;
    return out;
  }
  const a = out.zs[0], b = out.zs[out.zs.length - 1];
  out.kind = out.zs.length === 2 ? 'two' : 'more';
  out.dir = b.lo > a.hi + EPS ? '向上' : (b.hi < a.lo - EPS ? '向下' : '两中枢重叠');
  out.name = (out.zs.length === 2 ? '两个中枢' : out.zs.length + ' 个中枢') + ' · ' + out.dir;
  const ei = [];
  let elo = Infinity, ehi = -Infinity;
  for (let k = a.i1 + 1; k <= b.i0 - 1; k++) {
    const x = br[k];
    if (!x) continue;
    if ((x.l >= a.lo - EPS && x.h <= a.hi + EPS) || (x.l >= b.lo - EPS && x.h <= b.hi + EPS)) continue;
    ei.push(k + 1); elo = Math.min(elo, x.l); ehi = Math.max(ehi, x.h);
  }
  if (ei.length) {
    out.edgeIdx = ei; out.edge = [elo, ehi];
    out.cross = br[n - 1].l <= elo + EPS && br[n - 1].h >= ehi - EPS;
    out.notes.push('单边区间 ' + elo + '–' + ehi + '（第 ' + ei.join(' / ') + ' 根）');
    out.notes.push('46 课：只有 8 根时单边区间只可能落在第 4 或第 5 根，变盘常在午盘前后');
    if (out.cross) out.notes.push('最后一根穿越了单边区间：' + (out.dir === '向上' ? '上涨里最弱的走法' : '下跌里最强的走法'));
  } else out.notes.push('两中枢之间没有非中枢的 K 线（直接相邻），按 46 课属很弱的趋势');
  out.hold = out.c8 > b.hi ? '收盘在第二中枢之上' : (out.c8 < b.lo ? '收盘在第二中枢之下' : '收盘在第二中枢内');
  if (out.dir === '向上') out.rank = out.c8 > b.hi ? '最强' : (out.c8 >= b.lo ? '较强' : (out.c8 > a.hi ? '一般' : (out.c8 >= a.lo ? '偏弱' : '最弱')));
  else if (out.dir === '向下') out.rank = out.c8 < b.lo ? '最强' : (out.c8 <= b.hi ? '较强' : (out.c8 < a.lo ? '一般' : (out.c8 <= a.hi ? '偏弱' : '最弱')));
  else out.rank = '—';
  out.notes.push('46 课：两个不重叠中枢＝趋势，比一个中枢强；强弱看收盘落在第二中枢的上方还是下方');
  out.ok = true;
  return out;
}

// app.js:4056 pen91 + 4230 zhState：91 课四状态
function pen91(s) {
  if (!s) return null;
  const dirNow = s.dirUp ? 1 : -1;
  const code = (d, p) => (d > 0 ? '(+1,' : '(−1,') + p + ')';
  if (s.stage === 'formed' && s.peakIsEnd && !s.turned) return { dir: -dirNow, phase: 1, code: code(-dirNow, 1), flipped: true };
  const phase = s.fracTri ? 0 : 1;
  return { dir: dirNow, phase, code: code(dirNow, phase), flipped: false };
}
function state91(s, isBi) {
  const p = pen91(s);
  if (!p) return null;
  const nm = isBi ? '笔' : '段';
  return { ...p, text: (p.dir > 0 ? '向上' : '向下') + nm + (p.phase === 0 ? ('构建' + (p.dir > 0 ? '顶' : '底') + '分型') : '延续中'),
    next: p.phase === 1 ? (p.dir > 0 ? '(+1,0)' : '(−1,0)')
      : (p.dir > 0 ? '(+1,1)' : '(−1,1)') + ' 或 ' + (p.dir > 0 ? '(−1,1)' : '(+1,1)'),
    peakPx: s && Number.isFinite(+s.peakPx) ? +s.peakPx : null,
    peakDate: (s && s.peakDate) || '', anchorDate: (s && s.anchorDate) || '',
    sinceTurn: (s && s.sinceTurn) || 0 };
}

function bsBrief(arr, bars) {
  return (arr || []).map(p => {
    const b = bars[p.k] || {};
    const cb = Number.isInteger(p.confirmK) ? bars[p.confirmK] : null;
    return { type: p.type, k: p.k, d: d10(b.d), price: num(p.price),
      confirmD: cb ? d10(cb.d) : '', nested: !!(p.der && p.der.nested) };
  });
}

function logOf(r, inp, ind, dayRes) {
  const bars = r.bars || [], tier = inp.tier || 'plain';
  const t = (r.tiers && r.tiers[tier]) || {};
  const biZs = t.biZs || r.biZs || [], segZs = t.segZs || r.segZs || [];
  const biBS = t.biBS || r.biBS || [], segBS = t.segBS || r.segBS || [];
  const biBei = t.biBei || r.biBei || [], segBei = t.segBei || r.segBei || [];
  const segTrends = t.trends || r.segTrends || [];
  const biState = CC.biStateNow(r), segDir = CC.currentSegDir(r);
  const cnt = {
    bar: bars.length, merge: r.merged.length, frac: r.fractals.length,
    bad: r.badFractals.length, pend: (r.pendingBi || []).length,
    bi: r.bis.length, seg: r.segments.length,
    seg1: r.segments.filter(x => x.gap && x.end === x.start).length,
    feat: (r.featSeqs || []).reduce((a, f) => a + f.std.length, 0),
    featm: (r.featSeqs || []).reduce((a, f) => a + f.merged, 0),
    bizs: biZs.length, segzs: segZs.length, trend: segTrends.length,
    bbs: biBS.length, sbs: segBS.length,
  };
  const tail = [];
  if (biState) tail.push('末笔 已确认 ' + r.bis.length + ' 笔，其后这一笔 '
    + (pen91(biState) ? pen91(biState).code : '') + ' 自 ' + (biState.anchorDate || '')
    + ' 起，已走 ' + biState.sinceTurn + ' 根标准K线，当前极值 ' + (biState.peakPx ?? '--')
    + '（' + (biState.peakDate || '') + '）');
  if (r.pendingSeg) tail.push('末段 已确认 ' + r.segments.length + ' 段，第 ' + (r.segments.length + 1)
    + ' 段进行中：自第 ' + (r.pendingSeg.start + 1) + ' 笔起、'
    + (r.pendingSeg.dir === 'up' ? '向上' : '向下'));
  else tail.push('末段 ' + r.segments.length + ' 段全部已确认，末端没有进行中的段');
  const lastZ = segZs[segZs.length - 1] || null;
  const lastBiZ = biZs[biZs.length - 1] || null;
  const L = ind.latest;
  const sixQuestions = [
    { q: '1 当下是什么走势/中枢', a: lastZ ? ('段中枢 ' + lastZ.ZD + '–' + lastZ.ZG + '；走势 ' + segTrends.length + ' 段') : '无段中枢' },
    { q: '2 有没有背驰', a: '笔背驰 ' + r.biBei.length + ' 对（判定 ' + r.biDecBei.length + '），段背驰 ' + segBei.length + ' 对（判定 ' + r.segDecBei.length + '）' },
    { q: '3 买卖点在哪一侧', a: '笔买卖最近：' + (bsBrief(biBS.slice(-3), bars).map(x => x.type + '@' + x.price + ' ' + x.d).join(' / ') || '无')
      + '；段买卖最近：' + (bsBrief(segBS.slice(-3), bars).map(x => x.type + '@' + x.price + ' ' + x.d).join(' / ') || '无') },
    { q: '4 中枢是否被第三类买卖点结束', a: lastZ ? ('看离开段后首次回抽是否回到 ' + lastZ.ZD + '–' + lastZ.ZG) : '无中枢可判' },
    { q: '5 力度/量能是否配合', a: 'MACD 柱 ' + L.macd.hist + '（' + (L.macd.shrinking ? '缩短' : '放大') + '）；量比(5) ' + L.volume.ratio5 },
    { q: '6 当前处于哪一步', a: (state91(biState, true) || {}).text || '—' },
  ];
  return {
    counts: cnt,
    tail91: tail.join('　·　'),
    levels: {
      bi: { state91: state91(biState, true), lastBs: bsBrief(biBS.slice(-5), bars),
        lastBei: biBei.slice(-5).map(p => ({ verdict: p.verdict, nested: !!(p.der && p.der.nested) })),
        lastZs: lastBiZ },
      seg: { dir: segDir, state91: state91(biState, false), lastBs: bsBrief(segBS.slice(-5), bars),
        lastBei: segBei.slice(-5).map(p => ({ verdict: p.verdict, nested: !!(p.der && p.der.nested) })),
        lastZs: lastZ },
    },
    nested: [...biBei, ...segBei].filter(p => p && p.der && p.der.nested)
      .map(p => ({ verdict: p.verdict, nested: true })),
    day: dayRes || null,
    sixQuestions,
    procedure: [
      '三类买卖点：一买由背驰确认、二买为回抽不破前低、三买为离开中枢后回抽不回中枢',
      '买点买、卖点卖；中阴阶段只做确认性短差，不猜方向',
      '区间套：段级背驰末笔同步笔级背驰时共振度更高（见 nested 字段）',
      '背驰之后按 29 课定理分四档：反（越过波动界）/盘（回中枢）/扩（碰 DD/GG）/虚（未兑现）',
    ],
    forecast: {
      basis: '按最后段中枢 + 背驰-转折定理（29 课）与 91 课状态做完全分类，具体确认价位见中枢与末笔极值',
      lastSegZs: lastZ, lastBiZs: lastBiZ, state91: state91(biState, true),
      segDir: segDir, recentBiBS: bsBrief(biBS.slice(-3), bars), recentSegBS: bsBrief(segBS.slice(-3), bars),
    },
    indicatorLogs: {
      ma: Object.fromEntries(Object.entries(L.ma).map(([k, v]) => ['MA' + k, v])),
      macd: L.macd, boll: L.boll, volume: L.volume,
    },
    originalChart: { applicable: false, note: '原文图形仅适用于上证指数 2007-2008 的 1 分钟历史标注，个股不适用' },
    signals: [],
  };
}

let buf = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', d => { buf += d; });
process.stdin.on('end', () => {
  try {
    const inp = JSON.parse(buf || '{}');
    const raw = (inp.bars || []).map(b => ({ d: String(b.d || ''), o: +b.o, h: +b.h, l: +b.l, c: +b.c, v: +b.v || 0 }));
    if (raw.length < 8) throw new Error('K线不足(' + raw.length + ')');
    const r = CC.computeSummary(raw, 1);
    const tier = ['plain', 'up9', 'expand'].includes(inp.tier) ? inp.tier : 'plain';
    if (tier !== 'plain' && r.tiers && r.tiers[tier]) {
      const t = r.tiers[tier];
      r.biZs = t.biZs; r.segZs = t.segZs; r.biBS = t.biBS; r.segBS = t.segBS;
      r.biBei = t.biBei; r.segBei = t.segBei; r.segTrends = t.trends;
    }
    const indicators = indicatorsOf(raw, r.macd || CC.computeMacd(raw, 1));
    const dayRes = inp.dayBars && inp.dayBars.length ? dayClsOf(inp.dayBars) : null;
    const chan = { ...r, incSet: Array.from(r.incSet || []) };
    delete chan.bars; delete chan.macd;
    const log = logOf(r, { ...inp, tier }, indicators, dayRes);
    process.stdout.write(JSON.stringify({ ok: true, algoVersion: String(CC.CHAN_ALGO_VER || ''),
      indicators, chan, log }));
  } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, error: String((e && e.message) || e).slice(0, 300) }));
  }
});
