/*!
 * strategy.js —— 方案策略引擎（选股 / 日志面板共用同一套判据）
 *
 * 为什么要单独一个文件：
 *   1. 选股（全市场扫描）和日志面板（跟随主图个股）必须用同一份判定函数，否则同一只股票
 *      在两个地方会给出不同结论；
 *   2. app.js 已经 2.6 万行，再往里塞规则只会让「算法 / 渲染 / 交互」越缠越紧；
 *   3. 规则是纯函数：只吃「历史 K 线 → computeSummary 的结构 + 现价」，不碰 DOM、不发请求。
 *
 * 依赖：window.ChanCore（chan.js）。加载顺序 chan.js → strategy.js → app.js。
 * 对外只暴露 window.StrategyCore：
 *   StrategyCore.META                 11 套方案的元信息（含是否适合选股）
 *   StrategyCore.evaluate(i, ctx)     单套判定，ctx = { summary, px, nK }
 *   StrategyCore.checkStock({...})    传入 K 线，内部跑 computeSummary 后判定（选股入口）
 *   StrategyCore.screenable()         适合选股的方案列表
 *   StrategyCore.adapter({...})       给 app.js / 旧调用点用的兼容门面
 */
(function (root) {
  'use strict';

  var VERSION = 'v1-strategy-core';

  // ── 1. 方案元信息 ───────────────────────────────────────────────────────
  //  screen=true  适合全市场扫描（形态/买点类触发，静态可判）
  //  screen=false 只适合跟着持仓走（过程状态、需要上一笔操作或 T+0 节奏）
  var META = [
    { i: 0, key: 'sameDir', name: '同级别分解', screen: false, level: '段',
      why: '本质是「Ai 与 Ai+2 比较后反手」的节奏管理，依赖上一次的持仓方向；单独一只票扫出来只能说明"最近有过背驰"，不能作为买入理由。' },
    { i: 1, key: 'profitMax', name: '利润率最大模式', screen: true, level: '段',
      why: '49 课：中枢内部不操作，只在三买/三卖出现时动手——"中枢内 + 三买刚出现"是可静态判定的形态，天然适合扫描。' },
    { i: 2, key: 'thirdBuy', name: '三买轮动', screen: true, level: '段',
      why: '第三类买点由「次级别离开 + 回抽不跌破 ZG」定义，是纯结构触发，最典型也最可靠的选股信号。' },
    { i: 3, key: 'shortSwing', name: '短差程序', screen: false, level: '笔',
      why: '短差是持仓期间的降成本动作（T+0/T+1 反复），必须先有底仓与当日节奏，扫描无意义。' },
    { i: 4, key: 'rebound', name: '分段反弹', screen: false, level: '笔',
      why: '做的是跌段里的反弹段，卖出点、止损点都跟着"这一段的持有过程"走，属于过程管理。' },
    { i: 5, key: 'strategyMap', name: '策略谱系', screen: true, level: '段',
      why: '按走势类型选策略（趋势→持有、盘整→短差），可作为"先分类再选股"的粗筛。' },
    { i: 6, key: 'centerOsc', name: '中枢震荡监视器', screen: true, level: '段',
      why: '"价格回到中枢内部、尚未选择方向"本身就是一个可扫描的池子（震荡池）。' },
    { i: 7, key: 'threePoints', name: '三类点完备性', screen: true, level: '笔',
      why: '只核对笔级一类/二类/三类买卖点是否完备；不混入线段级信号，用来筛选笔级结构完整的标的。' },
    { i: 8, key: 'innerOuter', name: '表里关系', screen: true, level: '段',
      why: '表（走势级别）与里（中枢/背驰的力度）同向，是可以静态比较的共振条件。' },
    { i: 9, key: 'uncertain', name: '中阴阶段', screen: false, level: '段',
      why: '中阴就是"走势还没被确认"的过渡态，今天扫出来明天可能就不成立，只能跟着看，不能当买入依据。' },
    { i: 10, key: 'downUp', name: '中小资金高效', screen: true, level: '段',
      why: '16 课的小资金高效买法＝「下跌 + 盘整 + 下跌」后的第一类买点，形态固定、可批量筛。' }
  ];

  // ── 2. 小工具（纯函数，无副作用） ───────────────────────────────────────
  var U = {
    num: function (v) { return (v != null && isFinite(+v)) ? +v : null; },
    last: function (a) { return (Array.isArray(a) && a.length) ? a[a.length - 1] : null; },
    lastType: function (a, re) { var p = U.last(a); return !!(p && re.test(String(p.type || ''))); },
    hasType: function (a, re) { return (a || []).some(function (p) { return p && re.test(String(p.type || '')); }); },
    hasRecentType: function (a, re, ctx, lookback) {
      var maxAgo = lookback == null ? 5 : lookback;
      return (a || []).some(function (p) {
        return p && re.test(String(p.type || '')) && Number.isFinite(+p.k)
          && ctx.nK >= +p.k && ctx.nK - +p.k <= maxAgo;
      });
    },
    // 中枢 → 上下沿/扩展区间（DD/GG 缺省时退回 ZD/ZG）
    range: function (z) {
      if (!z) return null;
      var a = Math.min(+z.ZD, +z.ZG), b = Math.max(+z.ZD, +z.ZG);
      if (!isFinite(a) || !isFinite(b)) return null;
      var dd = U.num(z.DD), gg = U.num(z.GG);
      return { zd: a, zg: b, dd: dd == null ? a : Math.min(dd, a), gg: gg == null ? b : Math.max(gg, b) };
    },
    lastZ: function (zs) {
      var arr = (zs || []).filter(function (z) { return z && z.idxEnd != null; });
      return U.range(arr[arr.length - 1]);
    }
  };

  // 按当前中枢状态取档：与主图 applyTierAnalysis、notify_scan.js 同口径。
  function withTier(summary, tier) {
    var t = summary && summary.tiers && tier && summary.tiers[tier];
    if (!t) return summary;
    var o = {}, k;
    for (k in summary) if (Object.prototype.hasOwnProperty.call(summary, k)) o[k] = summary[k];
    // 同时切换中枢区间和由该中枢推导的背驰/买卖点/走势，避免策略混用不同档位。
    if (t.biZs) o.biZs = t.biZs;
    if (t.segZs) o.segZs = t.segZs;
    o.biBS = t.biBS || []; o.segBS = t.segBS || [];
    o.biBei = t.biBei || []; o.segBei = t.segBei || [];
    if (t.trends) o.segTrends = t.trends;
    return o;
  }

  function ctxOf(summary, opts) {
    opts = opts || {};
    summary = withTier(summary, opts.tier);
    var bars = (summary && summary.bars) || opts.bars || [];
    var px = opts.px != null ? +opts.px : (bars.length ? +bars[bars.length - 1].c : 0);
    return { summary: summary || {}, px: px, nK: Math.max(0, bars.length - 1), bars: bars };
  }

  // ── 3. 11 套判据（纯函数：ctx → { hit, why, score }） ───────────────────
  // score 只用于选股结果排序（越大越靠前），不参与"是否命中"。
  var RULES = {
    0: function (ctx) {
      var s = ctx.summary;
      // buildBeiPairs 也会输出「延续」读数；它不是背驰，不能作为方案 0 的触发信号。
      var validBei = (s.segBei || []).filter(function (x) {
        return x && x.verdict && x.verdict.kind !== '延续';
      });
      var b = U.last(validBei);
      var seg = b && Array.isArray(s.segIt) ? s.segIt[b.c] : null;
      if (seg && isFinite(+seg.eK) && ctx.nK - seg.eK >= 0 && ctx.nK - seg.eK <= 5) {
        return { hit: true, why: '段级背驰刚出现（近 5 根内）', score: 5 };
      }
      return { hit: false, why: '近 5 根内没有段级背驰' };
    },
    1: function (ctx) {
      var s = ctx.summary, z = U.lastZ(s.segZs);
      if (!z) return { hit: false, why: '无段中枢' };
      if (ctx.px >= z.zd) return { hit: false, why: '现价不在中枢下方' };
      if (U.lastType(s.segBS, /^S3$/)) return { hit: false, why: '之下的段已出三卖，49 课"中枢中不操作"' };
      var near = (z.zd - ctx.px) / Math.max(1e-9, z.zg - z.zd);
      return { hit: true, why: '中枢下方、未出三卖，等次级别回抽确认', score: 10 - Math.min(9, near * 10) };
    },
    2: function (ctx) {
      var s = ctx.summary;
      if (U.hasRecentType(s.segBS, /^(B3|B23)$/, ctx, 5)) return { hit: true, why: '近 5 根 K 线内出现段级三买（含二三类重合）', score: 20 };
      return { hit: false, why: '近 5 根 K 线内段级三买未出现' };
    },
    3: function (ctx) {
      var s = ctx.summary, t = U.last(s.segTrends);
      var up = !!(t && t.dir === 'up');
      var recentBuy = U.hasRecentType(s.biBS, /^B/, ctx, 5);
      if (recentBuy && up) return { hit: true, why: '近 5 根 K 线内笔级买点 + 段级向上', score: 6 };
      return { hit: false, why: recentBuy ? '有近期笔级买点但段级不向上' : '近 5 根 K 线内笔级买点未出现' };
    },
    4: function (ctx) {
      var s = ctx.summary, z = U.lastZ(s.segZs);
      if (!z || ctx.px >= z.zd) return { hit: false, why: '不在段中枢下方' };
      return U.hasRecentType(s.biBS, /^B/, ctx, 5) ? { hit: true, why: '中枢下方 + 近 5 根 K 线内笔级买点', score: 7 }
        : { hit: false, why: '中枢下方但近 5 根 K 线内没有笔级买点' };
    },
    5: function (ctx) {
      var s = ctx.summary, z = U.lastZ(s.segZs), t = U.last(s.segTrends);
      if (!z) return { hit: false, why: '无段中枢' };
      var up = !!(t && t.dir === 'up');
      if (ctx.px > z.zg && up) return { hit: true, why: '中枢之上 + 段级向上', score: 9 };
      return { hit: false, why: ctx.px > z.zg ? '在上方但段级未向上' : '未站上中枢上沿' };
    },
    6: function (ctx) {
      var s = ctx.summary, z = U.lastZ(s.segZs);
      if (!z) return { hit: false, why: '无段中枢' };
      if (ctx.px >= z.zd && ctx.px <= z.zg) return { hit: true, why: '价格在中枢内部（等穿越 A/B 段）', score: 4 };
      return { hit: false, why: '价格不在中枢内部' };
    },
    7: function (ctx) {
      var s = ctx.summary, all = s.biBS || [];
      // 完备性只统计最近 100 根 K 线内的点，避免历史点永久凑齐条件。
      var has1 = U.hasRecentType(all, /^(B1|BP)$/, ctx, 100);
      var has2 = U.hasRecentType(all, /^B2$/, ctx, 100);
      var has3 = U.hasRecentType(all, /^(B3|B23)$/, ctx, 100);
      var n = (has1 ? 1 : 0) + (has2 ? 1 : 0) + (has3 ? 1 : 0);
      if (n >= 2 && has3) return { hit: true, why: '最近 100 根 K 线内笔级三类点已出 ' + n + ' 种（含三类）', score: n * 5 };
      return { hit: false, why: '最近 100 根 K 线内笔级三类点只出了 ' + n + ' 种' };
    },
    8: function (ctx) {
      var s = ctx.summary, t = U.last(s.segTrends), b = U.last(s.bis);
      if (t && t.dir === 'up' && b && b.dir === 'up') return { hit: true, why: '表（段）与里（笔）同向向上', score: 5 };
      return { hit: false, why: '段笔方向不一致' };
    },
    9: function (ctx) {
      var s = ctx.summary, z = U.lastZ(s.segZs);
      // 中阴阶段必须有真实段中枢，且笔级买卖信号要足够新；历史信号不能永久触发。
      var inside = !!z && ctx.px >= z.zd && ctx.px <= z.zg;
      var recent = (s.biBS || []).some(function (p) {
        return p && Number.isFinite(+p.k) && ctx.nK >= +p.k && ctx.nK - +p.k <= 5;
      });
      if (inside && recent) return { hit: true, why: '段中枢内部 + 近 5 根 K 线内笔级买卖信号', score: 3 };
      return { hit: false, why: !z ? '无段中枢' : (!inside ? '价格不在段中枢内部' : '近 5 根 K 线内没有笔级买卖信号') };
    },
    10: function (ctx) {
      var TR = (ctx.summary.segTrends || []);
      if (TR.length < 3) return { hit: false, why: '走势段不足 3 段' };
      var a = TR[TR.length - 3], b = TR[TR.length - 2], c = TR[TR.length - 1];
      var dn = function (t) { return t && t.dir === 'down'; }, cs = function (t) { return t && t.kind === 'consol'; };
      if (dn(a) && cs(b) && dn(c)) return { hit: true, why: '下跌 + 盘整 + 下跌（16 课第一类买点前夜）', score: 15 };
      return { hit: false, why: '不是「下跌 + 盘整 + 下跌」' };
    }
  };

  function evaluate(planId, ctx) {
    var i = +planId;
    var f = RULES[i];
    if (!f) return { hit: false, why: '未知方案 ' + planId, score: 0 };
    try {
      var r = f(ctx) || {};
      return { hit: !!r.hit, why: r.why || '', score: r.score || 0 };
    } catch (e) {
      return { hit: false, why: '判定异常：' + (e && e.message), score: 0 };
    }
  }

  // ── 4. 高级策略（选股面板 8 钮）：绑定笔/段级别的现有算法 ──────────────
  // same=同级别分解（opDecide）、b1~b3/s1~s3=buildBS 买卖点、nest=区间套（段背驰末笔同步笔背驰）
  var ADV_RECENT = 5;
  var ADV_META = [
    { key: 'same', name: '同级别分解' },
    { key: 'b1', name: '一买' }, { key: 'b2', name: '二买' }, { key: 'b3', name: '三买' },
    { key: 's1', name: '一卖' }, { key: 's2', name: '二卖' }, { key: 's3', name: '三卖' },
    { key: 'nest', name: '区间套选股' }
  ];
  var ADV_BS_RE = { b1: /^(B1|BP)$/, b2: /^(B2|B23)$/, b3: /^(B3|B23)$/,
    s1: /^(S1|SP)$/, s2: /^(S2|S23)$/, s3: /^(S3|S23)$/ };
  var ADV_BS_TXT = { B1: '一买', BP: '盘整背驰一买', B2: '二买', B23: '二/三买重合', B3: '三买',
    S1: '一卖', SP: '盘整背驰一卖', S2: '二卖', S23: '二/三卖重合', S3: '三卖' };

  // 与 app.js / notify_scan.js 同口径的同级别分解（opPair / opDecide）
  function makeOps(r) {
    var CC = core(), bars = r.bars || [], macd = r.macd || [], bis = r.bis || [], merged = r.merged || [];
    function span(it) {
      if (!it) return null;
      var sK = it.sK, eK = it.eK;
      if (!(sK >= 0 && eK >= sK) && it.pw) { sK = it.pw.sK; eK = it.pw.eK; }
      if (!(sK >= 0 && eK >= sK)) {
        sK = eK = null;
        var a = null, b = null;
        if (it.start != null && it.end != null && bis[it.start] && bis[it.end]) {
          a = bis[it.start].s; b = bis[it.end].e;
        } else if (it.s != null && it.e != null) { a = it.s; b = it.e; }
        if (a != null && b != null && merged[a] && merged[b]) { sK = merged[a].s; eK = merged[b].s; }
      }
      return (sK >= 0 && eK >= sK) ? { sK: sK, eK: eK, dir: it.dir } : null;
    }
    function nd(k) { var m = macd[k], c = bars[k]; return (m && c && c.c) ? m.dif / c.c : 0; }
    function pair(A, B) {
      if (!A || !B || !A.pw || !B.pw || A.dir !== B.dir) return null;
      var up = A.dir === 'up';
      var ext = up ? B.pw.hi > A.pw.hi : B.pw.lo < A.pw.lo;
      var sa = span(A), sb = span(B), rArea = null;
      var areaOf = function (it, sp) { if (it.__area == null) it.__area = CC.macdPower(sp, macd); return it.__area; };
      if (sa && sb && macd.length) {
        var areaA = areaOf(A, sa), areaB = areaOf(B, sb);
        if (areaA > 0) rArea = areaB / areaA;
      }
      var bei = !!(ext && rArea != null && isFinite(rArea) && rArea < 1);
      var act, kind, tag;
      if (!ext) { act = up ? '卖' : '买'; kind = 2; tag = up ? '不创新高' : '不创新低'; }
      else if (bei) { act = up ? '卖' : '买'; kind = 1; tag = up ? '盘整顶背驰' : '盘整底背驰'; }
      else { act = '等'; kind = 0; tag = up ? '创新高·延续' : '创新低·延续'; }
      return { act: act, kind: kind, tag: tag, up: up, rArea: rArea, ext: ext, bei: bei };
    }
    function decide(S) {
      var by = Object.create(null), pos = 'flat';
      for (var k = 0; k + 2 < S.length; k++) {
        var A = S[k], B = S[k + 2];
        if (!A || !B || A.dir !== B.dir || !A.pw || !B.pw) continue;
        var p = pair(A, B);
        if (!p) continue;
        var up = A.dir === 'up', pull = S[k + 3] || null, next = S[k + 4] || null;
        if (p.kind === 1) {
          if (up && pos === 'long') { by[k + 2] = { act: '卖', kind: 1, why: p.tag }; pos = 'flat'; }
          else if (!up && pos === 'flat') { by[k + 2] = { act: '买', kind: 1, why: p.tag }; pos = 'long'; }
          continue;
        }
        if (up && pos === 'long') {
          if (pull && !pull.pw) { by[k + 2] = { act: '等', kind: 3, why: '回抽还在走' }; continue; }
          if (pull && pull.pw.lo < A.pw.hi) {
            if (!next) { by[k + 2] = { act: '等', kind: 3, why: '等下一向上段确认' }; continue; }
            var pn = pair(B, next);
            if (!next.pw) { by[k + 2] = { act: '等', kind: 3, why: '下一笔还在走' }; continue; }
            var noHigh = pn ? !pn.ext : (next.pw.hi <= B.pw.hi);
            var beiN = !!(pn && pn.ext && pn.rArea != null && pn.rArea < 1);
            if (noHigh || beiN) { by[k + 4] = { act: '卖', kind: 2, why: '回抽跌破前高后不创新高' + (beiN ? '（顶背驰）' : '') }; pos = 'flat'; }
            else by[k + 2] = { act: '等', kind: 3, why: '又创新高，继续持有' };
          } else if (!p.ext) by[k + 2] = { act: '等', kind: 3, why: '不创新高，回抽未跌破前高' };
          continue;
        }
        if (!up && pos === 'flat') {
          if (pull && !pull.pw) { by[k + 2] = { act: '等', kind: 3, why: '反抽还在走' }; continue; }
          if (pull && pull.pw.hi > A.pw.lo) {
            if (!next) { by[k + 2] = { act: '等', kind: 3, why: '等下一向下段确认' }; continue; }
            var pn2 = pair(B, next);
            if (!next.pw) { by[k + 2] = { act: '等', kind: 3, why: '下一笔还在走' }; continue; }
            var noLow = pn2 ? !pn2.ext : (next.pw.lo >= B.pw.lo);
            var beiN2 = !!(pn2 && pn2.ext && pn2.rArea != null && pn2.rArea < 1);
            if (noLow || beiN2) { by[k + 4] = { act: '买', kind: 2, why: '反抽升破前低后不创新低' + (beiN2 ? '（底背驰）' : '') }; pos = 'long'; }
            else by[k + 2] = { act: '等', kind: 3, why: '又创新低，继续等' };
          } else if (!p.ext) by[k + 2] = { act: '等', kind: 3, why: '不创新低，反抽未升破前低' };
          continue;
        }
      }
      return { by: by, pos: pos };
    }
    return { pair: pair, decide: decide };
  }

  function dateKeyOfBar(ctx, k) {
    var bars = (ctx.summary && ctx.summary.bars) || ctx.bars || [];
    var b = bars[k];
    if (!b || b.d == null) return '';
    var s = String(b.d).trim();
    return s.length >= 16 ? s.slice(0, 16) : s.slice(0, 10);
  }

  function hitInRange(ctx, k, range) {
    if (!range || k == null || !isFinite(+k)) return false;
    var raw = dateKeyOfBar(ctx, +k);
    if (!raw) return false;
    var s = String(range.start || ''), e = String(range.end || '');
    if (s.length <= 10 && raw.length > 10) raw = raw.slice(0, 10);
    return raw >= s && raw <= e;
  }

  function advSame(ctx, level, range) {
    var s = ctx.summary || {}, bars = s.bars || ctx.bars || [], bis = s.bis || [], merged = s.merged || [];
    var isBi = level !== 'seg';
    var S = isBi ? bis : (s.segments || []);
    var tailFirst = Infinity;
    if (isBi) {
      try {
        if (S.length >= 2 && merged.length) {
          var tl = core().withPendingTail(S, merged, bars);
          if (tl && tl !== S) { tailFirst = S.length - 1; S = tl; }
        }
      } catch (e) {}
    }
    if (S.length < 3) return null;
    var by = makeOps(s).decide(S).by || {};
    var best = null;
    Object.keys(by).forEach(function (kk) {
      var e = by[kk]; if (!e || (e.act !== '买' && e.act !== '卖')) return;
      var k = +kk; if (isBi && k >= tailFirst) return;
      var it0 = S[k]; if (!isBi && it0 && it0.end != null && it0.end >= bis.length - 1) return;
      var it = S[k]; if (!it) return;
      var raw = null;
      if (it.pw && it.pw.eK != null) raw = it.pw.eK;
      else if (isBi) {
        if (it.e != null && merged[it.e]) raw = merged[it.e].s;
        else if (it.s != null && merged[it.s]) raw = merged[it.s].s;
      } else if (it.end != null && bis[it.end]) {
        var b = bis[it.end];
        if (b.pw && b.pw.eK != null) raw = b.pw.eK;
        else if (b.e != null && merged[b.e]) raw = merged[b.e].s;
      }
      if (raw == null || raw < 0) return;
      if (range && !hitInRange(ctx, raw, range)) return;
      if (!best || raw > best.raw) best = { act: e.act, kind: e.kind, why: e.why || '', raw: raw };
    });
    if (!best) return null;
    var ago = ctx.nK - best.raw;
    if (!range && (ago < 0 || ago > ADV_RECENT)) return null;
    if (range) {
      return { hit: true, why: (isBi ? '笔' : '段') + '级同级别分解 ' + best.act + (best.why ? '（' + best.why + '）' : ''),
        score: 12 - Math.min(5, Math.max(0, ago)), date: dateKeyOfBar(ctx, best.raw), k: best.raw };
    }
    return { hit: true, why: (isBi ? '笔' : '段') + '级同级别分解 ' + best.act + (best.why ? '（' + best.why + '）' : '') + '，近 ' + ago + ' 根',
      score: 12 - ago + (best.act === '买' ? 2 : 0) };
  }

  function fmtPx(v) {
    var p = +v || 0, a = Math.abs(p);
    return a >= 1000 ? p.toFixed(1) : (a >= 10 ? p.toFixed(2) : p.toFixed(3));
  }

  function advBs(ctx, key, level, range) {
    var s = ctx.summary || {};
    var arr = level === 'seg' ? (s.segBS || []) : (s.biBS || []);
    var re = ADV_BS_RE[key];
    var best = null;
    (arr || []).forEach(function (p) {
      if (!p || !re.test(String(p.type || '')) || typeof p.k !== 'number' || p.k < 0) return;
      if (range && !hitInRange(ctx, p.k, range)) return;
      if (!best || p.k > best.k) best = { k: p.k, p: p };
    });
    if (!best) return null;
    var ago = ctx.nK - best.k;
    if (!range && (ago < 0 || ago > ADV_RECENT)) return null;
    if (range) {
      return { hit: true, why: (level === 'seg' ? '段级 ' : '笔级 ') + (ADV_BS_TXT[best.p.type] || best.p.type) + ' @' + fmtPx(best.p.price),
        score: 12 - Math.min(5, Math.max(0, ago)), date: dateKeyOfBar(ctx, best.k), k: best.k };
    }
    return { hit: true, why: (level === 'seg' ? '段级 ' : '笔级 ') + (ADV_BS_TXT[best.p.type] || best.p.type) + ' @' + fmtPx(best.p.price) + '，近 ' + ago + ' 根',
      score: 12 - ago };
  }

  function advNest(ctx, level, range) {
    var s = ctx.summary || {};
    var arr = level === 'seg' ? (s.segBei || []) : (s.biBei || []);
    var items = level === 'seg' ? (s.segIt || []) : (s.biIt || []);
    var best = null;
    (arr || []).forEach(function (p) {
      if (!p) return;
      if (level === 'seg' && !(p.der && p.der.nested)) return;
      var it = items[p.c];
      var k = it && it.eK != null ? it.eK : -1;
      if (k < 0) return;
      if (range && !hitInRange(ctx, k, range)) return;
      if (!best || k > best.k) best = { k: k, p: p };
    });
    if (!best) return null;
    var ago = ctx.nK - best.k;
    if (!range && (ago < 0 || ago > ADV_RECENT)) return null;
    var kind = best.p.verdict && best.p.verdict.kind ? best.p.verdict.kind : '背驰';
    if (range) {
      var whyR = level === 'seg'
        ? '段级区间套：段背驰末笔同步笔级背驰（' + kind + '）'
        : '笔级' + kind + '（区间套下层确认）';
      return { hit: true, why: whyR, score: 12 - Math.min(5, Math.max(0, ago)) + (level === 'seg' ? 2 : 0), date: dateKeyOfBar(ctx, best.k), k: best.k };
    }
    var why = level === 'seg'
      ? '段级区间套：段背驰末笔同步笔级背驰（' + kind + '），近 ' + ago + ' 根'
      : '笔级' + kind + '（区间套下层确认），近 ' + ago + ' 根';
    return { hit: true, why: why, score: 12 - ago + (level === 'seg' ? 2 : 0) };
  }

  function advEvaluate(key, ctx, level, range) {
    var lv = level === 'seg' ? 'seg' : 'bi';
    try {
      var r = null;
      if (key === 'same') r = advSame(ctx, lv, range);
      else if (key === 'nest') r = advNest(ctx, lv, range);
      else if (ADV_BS_RE[key]) r = advBs(ctx, key, lv, range);
      if (r && r.hit) {
        var res = { hit: true, why: r.why || '', score: r.score || 0, level: lv };
        if (r.date) res.date = r.date;
        if (r.k != null) res.k = r.k;
        return res;
      }
      var miss = { same: '所选级别近 5 根无同级别分解买/卖信号', nest: lv === 'seg' ? '所选周期近 5 根无段级区间套（段背驰+末笔背驰）' : '所选级别近 5 根无笔级背驰（区间套下层）' };
      return { hit: false, why: r && r.why ? r.why : (miss[key] || '近 5 根无对应买卖点'), score: 0, level: lv };
    } catch (e) {
      return { hit: false, why: '判定异常：' + (e && e.message), score: 0, level: lv };
    }
  }

  function advCheck(key, barsArr, opt) {
    if (!barsArr || !barsArr.length) return { hit: false, why: '无数据', score: 0 };
    var s = core().computeSummary(barsArr, opt && opt.macdMult != null ? opt.macdMult : 1);
    var range = opt && opt.rangeStart && opt.rangeEnd ? { start: String(opt.rangeStart), end: String(opt.rangeEnd) } : null;
    return advEvaluate(key, ctxOf(s, { bars: barsArr, tier: opt && opt.tier }), (opt && opt.level) || 'bi', range);
  }

  function core() {
    var c = root.ChanCore;
    if (!c) throw new Error('strategy.js 需要先加载 chan.js（window.ChanCore）');
    return c;
  }

  // 选股入口：给一只票的历史 K 线，返回是否命中 + 原因
  function checkStock(o) {
    var opt = o || {};
    if (!opt.bars || !opt.bars.length) return { ok: false, why: '无数据', code: opt.code, plan: opt.planId };
    var s = core().computeSummary(opt.bars, opt.macdMult != null ? opt.macdMult : 1);
    var px = opt.px != null ? +opt.px : +opt.bars[opt.bars.length - 1].c;
    var r = evaluate(opt.planId, ctxOf(s, { px: px, bars: opt.bars, tier: opt.tier }));
    return {
      ok: r.hit, why: r.why, score: r.score,
      code: String(opt.code || ''), name: opt.name || '',
      plan: +opt.planId, level: opt.level || (META[+opt.planId] || {}).level,
      price: px, summary: s
    };
  }

  function screenable() { return META.filter(function (m) { return m.screen; }); }
  function meta(i) { return META[+i] || null; }

  // app.js 旧调用点的兼容门面：保持 StrategyLib.evaluate(i, s, px) / check(i, bars) 的签名
  function adapter(deps) {
    var d = deps || {};
    return {
      evaluate: function (i, s, px) {
        var r = evaluate(i, ctxOf(s, { px: px }));
        return [r.hit, r.why];
      },
      check: function (i, barsArr) {
        var s = (d.computeSummary || core().computeSummary)(barsArr, d.macdMult);
        var px = barsArr.length ? +barsArr[barsArr.length - 1].c : 0;
        var ev = evaluate(i, ctxOf(s, { px: px }));
        return { r: s, px: px, hit: [ev.hit, ev.why] };
      },
      meta: meta, META: META, RULES: RULES, eval: evaluate, checkStock: checkStock, screenable: screenable,
      ADV_META: ADV_META, advEvaluate: advEvaluate, advCheck: advCheck
    };
  }

  root.StrategyCore = {
    VERSION: VERSION, META: META, RULES: RULES, U: U,
    evaluate: evaluate, checkStock: checkStock, screenable: screenable, meta: meta,
    ADV_META: ADV_META, advEvaluate: advEvaluate, advCheck: advCheck,
    adapter: adapter
  };
})(typeof window !== 'undefined' ? window : this);
