/**
 * chan.test.js — 缠论核心 chan.js 重构安全网（Jest 格式）
 *
 * 覆盖 Codex 静态审查点名的 5 个场景：
 *   ① 普通一笔尾部：尾部未闭合的笔不得被误判成线段
 *   ② 一笔成段（ALLOW_ONE_STROKE_SEG 开关）
 *   ③ 无缺口破坏（第一种情况）
 *   ④ 有缺口破坏（第二种情况）：端点不得被后处理强行改写
 *   ⑤ 末端未确认状态：pendingSeg 边界 / 数组越界 / prov 口径
 *
 * 运行方式（任选其一）：
 *   npx jest tests/chan.test.js                  # 有 Jest 时
 *   node tools/run_jest_lite.js tests/chan.test.js   # 无依赖，仓库自带的最小 runner
 *
 * 说明：chan.js 是浏览器脚本（挂到 window.ChanCore），这里用 vm 加载，
 *       同时支持把 ALLOW_ONE_STROKE_SEG 改成 true 再加载一份，用于场景②。
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const CHAN_PATH = path.join(__dirname, '..', 'chan.js');
const CHAN_SRC = fs.readFileSync(CHAN_PATH, 'utf8');

function loadChan(allowOneStrokeSeg) {
  const FLAG_RE = /const ALLOW_ONE_STROKE_SEG = (?:true|false);/;
  if (!FLAG_RE.test(CHAN_SRC)) {
    // 开关行被改动/删除时必须让测试显式失败，而不是静默沿用默认值
    throw new Error('chan.js 找不到 ALLOW_ONE_STROKE_SEG 开关行，场景②失效');
  }
  const patched = CHAN_SRC.replace(
    FLAG_RE,
    'const ALLOW_ONE_STROKE_SEG = ' + (allowOneStrokeSeg ? 'true' : 'false') + ';'
  );
  const ctx = { window: {}, console };
  vm.createContext(ctx);
  vm.runInContext(patched, ctx, { filename: CHAN_PATH });
  if (!ctx.window.ChanCore) throw new Error('chan.js 未导出 window.ChanCore');
  return ctx.window.ChanCore;
}

const CC = loadChan(false);    // 默认口径
const CC_ON = loadChan(true);  // 一笔成段口径

/* ------------------------------------------------------------------ *
 * 夹具工具：把「拐点价格序列」按每腿 m 根 K 线展开（对称影线）
 * 这样每一笔正好对应一个拐点，笔/段结构完全可控。
 * ------------------------------------------------------------------ */
function zigzag(pivots, m = 4, wick = 0.15) {
  const bars = [];
  let n = 0;
  const stamp = i => {
    const mins = i * 15;
    const day = 5 + Math.floor(mins / (24 * 60));
    const hh = String(Math.floor((mins % (24 * 60)) / 60)).padStart(2, '0');
    const mm = String(mins % 60).padStart(2, '0');
    return '2026-01-' + String(day).padStart(2, '0') + ' ' + hh + ':' + mm;
  };
  for (let k = 0; k + 1 < pivots.length; k++) {
    const a = pivots[k], b = pivots[k + 1];
    const step = (b - a) / m;
    const w = Math.abs(step) * wick;
    for (let j = 1; j <= m; j++) {
      const v = a + step * j, prev = a + step * (j - 1);
      bars.push({
        d: stamp(n++),
        o: prev, c: v,
        h: Math.max(prev, v) + w, l: Math.min(prev, v) - w,
        v: 1000 + j,
      });
    }
  }
  return bars;
}

// 笔序列夹具（来自真实数据的「有缺口」片段）：
// [方向, 低点, 高点]，按顺序首尾相接
function bisOf(rows) {
  return rows.map(([dir, lo, hi], i) => ({ dir, lo, hi, s: i * 4, e: (i + 1) * 4 }));
}

// 复刻 buildSegments 的原始扫描（不经后处理），用于对比「补缝/规范化」是否改写了已有段
function rawScan(cc, bis) {
  const raw = [];
  let i = 0;
  while (i + 2 < bis.length) {
    const info = {};
    const end = cc.findSegEnd(bis, i, 0, info);
    if (end === -2 || end === i) { i += 1; continue; }
    if (end < 0 || end <= i) { i += 1; continue; }
    raw.push({ start: i, end, dir: bis[i].dir, prov: !!info.fb, case: info.case || 'fb', level: 2 });
    i = end + 1;
  }
  return raw;
}

/* ============================ 夹具数据 ============================ */

// 普通向上三笔 + 反向三笔：已确认段 1 条（bi1-5），尾部 3 笔未确认
const PIVOT_TAIL = [10, 10.8, 10.3, 11.2, 10.6, 11.6, 10.9, 11.1, 10.2, 10.5];

// 先走出三笔线段，再一根吞掉整段的大阴笔（一笔成段候选）
const PIVOT_ONE_STROKE = [10, 11.0, 10.6, 11.2, 9.0, 9.6, 9.3, 9.8, 9.4];

// 有缺口破坏（第一种情况缺口的「未回补」样本，上证 000001 15F seg#13 笔序列切片）
const GAP_BIS = bisOf([
  ['down', 4103.16, 4141.65], ['up', 4103.16, 4134.08], ['down', 4048.09, 4134.08],
  ['up', 4048.09, 4108.4], ['down', 4023.03, 4108.4], ['up', 4023.03, 4065.37],
  ['down', 3794.68, 4065.37], ['up', 3794.68, 3932.55], ['down', 3852.09, 3932.55],
  ['up', 3852.09, 3924.11], ['down', 3872.78, 3924.11], ['up', 3872.78, 3948.81],
  ['down', 3904.37, 3948.81], ['up', 3904.37, 3927.71], ['down', 3891.86, 3927.71],
  ['up', 3891.86, 3952.37], ['down', 3871.3, 3952.37], ['up', 3871.3, 3902.61],
  ['down', 3876.98, 3902.61],
]);

// 有缺口破坏（缺口已被回补，601808 15F seg#5 笔序列切片）
const GAP2_BIS = bisOf([
  ['up', 13.68, 14.13], ['down', 13.93, 14.13], ['up', 13.93, 15.9],
  ['down', 15.07, 15.9], ['up', 15.07, 15.42], ['down', 14.8, 15.42],
  ['up', 14.8, 15.06], ['down', 14.03, 15.06], ['up', 14.03, 14.45],
  ['down', 14.2, 14.45], ['up', 14.2, 14.26], ['down', 12.41, 14.26],
  ['up', 12.41, 13.25], ['down', 12.85, 13.25], ['up', 12.85, 13.49],
]);

const KNOWN_CASES = ['nogap', 'nogap1', 'gap', 'gap2', 'fb', 'alone'];

/* ============================== ① 普通一笔尾部 ============================== */
describe('① 普通一笔尾部：未闭合的尾笔不得变成线段', () => {
  const bars = zigzag(PIVOT_TAIL);
  const r = CC.computeSummary(bars, 1);
  const bis = r.segBis || r.bis;

  test('夹具自检：笔与拐点一一对应（9 个拐点 → 8 笔）', () => {
    expect(bis.length).toBe(8);
  });

  test('已确认线段只有一条，且覆盖 bi1-5（case=nogap）', () => {
    expect(r.segments.length).toBe(1);
    expect(r.segments[0].start).toBe(0);
    expect(r.segments[0].end).toBe(4);
    expect(r.segments[0].dir).toBe('up');
    expect(r.segments[0].case).toBe('nogap');
    expect(r.segments[0].prov).toBe(false);
  });

  test('尾部的 3 笔只出现在 pendingSeg，不进入 segments', () => {
    expect(r.pendingSeg).toEqual({ start: 5, ext: 7, dir: 'down', level: 2 });
    expect(r.segments[0].end).toBeLessThan(bis.length - 1);
  });

  test('任意截断长度下都不出现「单笔段」', () => {
    for (let n = 12; n <= bars.length; n++) {
      const rr = CC.computeSummary(bars.slice(0, n), 1);
      rr.segments.forEach(s => {
        expect(s.end - s.start + 1).toBeGreaterThanOrEqual(3);
      });
    }
  });
});

describe('走势（线段中枢层级）', () => {
  const P = (sp, ep) => ({ dir: ep >= sp ? 'up' : 'down', sp, ep,
    hi: Math.max(sp, ep), lo: Math.min(sp, ep), hiK: 0, loK: 0 });
  const Z = (idxStart, idxEnd, ZD, ZG, DD, GG) => ({ idxStart, idxEnd, ZD, ZG, DD, GG });
  const parts = (n, step = 0.2) => {
    const out = [];
    let p = 10;
    for (let i = 0; i < n; i++) {
      const q = p + (i % 2 ? -step : step);
      out.push(P(p, q));
      p = q;
    }
    return out;
  };

  test('单段中枢识别为盘整，未离开时 confirmed=false', () => {
    const r = CC.buildTrends([Z(1, 3, 9.9, 10.1, 9.8, 10.2)], parts(5));
    expect(r.length).toBe(1);
    expect(r[0].kind).toBe('consol');
    expect(r[0].confirmed).toBe(false);
    expect(r[0].status).toBe('未离开');
  });

  test('两个同向且波动区间不重叠段中枢为上涨/下跌趋势', () => {
    const p = parts(9);
    const up = CC.buildTrends([Z(1, 3, 9.9, 10.1, 9.8, 10.2), Z(4, 6, 11, 11.2, 10.9, 11.3)], p);
    expect(up.length).toBe(1);
    expect(up[0].kind).toBe('trend');
    expect(up[0].dir).toBe('up');
    const down = CC.buildTrends([Z(1, 3, 11, 11.2, 10.9, 11.3), Z(4, 6, 9.9, 10.1, 9.8, 10.2)], p);
    expect(down.length).toBe(1);
    expect(down[0].kind).toBe('trend');
    expect(down[0].dir).toBe('down');
  });

  test('相邻段中枢区间重叠归入扩展/升级，不输出本级趋势或盘整', () => {
    const p = parts(9);
    const r = CC.buildTrends([Z(1, 3, 9.9, 10.1, 9.8, 10.4), Z(4, 6, 10, 10.2, 9.8, 10.6)], p);
    expect(r.length).toBe(0);
  });

  test('DD/GG 缺省或为空时，退回中枢核心区间判断方向', () => {
    const p = parts(9);
    const z1 = Z(1, 3, 9.9, 10.1, null, null), z2 = Z(4, 6, 11, 11.2, null, null);
    delete z1.DD; delete z1.GG;
    const r = CC.buildTrends([z1, z2], p);
    expect(r.length).toBe(1);
    expect(r[0].kind).toBe('trend');
    expect(r[0].dir).toBe('up');

    // 未合并档（plain/up9）按核心区间 [ZD,ZG] 判递进，不被延伸外波动界 DD/GG 重叠全部 skip；
    // 核心区间本身仍重叠则跳过，expand 档与未标档仍按波动区间 DD/GG（定理二）判。
    const zA = { ...Z(1, 3, 9.9, 10.1, 9.8, 12.5), endBy: 'B3' };
    const zB = { ...Z(4, 6, 11, 11.2, 10.9, 12.8), endBy: 'tail' };
    for (const alg of ['plain', 'up9']) {
      const t1 = { ...zA, alg }, t2 = { ...zB, alg };
      const rt = CC.buildTrends([t1, t2], p);
      expect(rt.length).toBe(1);
      expect(rt[0].kind).toBe('trend');
      expect(rt[0].dir).toBe('up');
      expect(rt[0].confirmed).toBe(false);
      expect(rt[0].status).toBe('未离开');
      expect(CC.buildTrends([t1, { ...t2, endBy: 'B3' }], p)[0].confirmed).toBe(true);
      expect(CC.buildTrends([{ ...t1, ZG: 11.1 }, t2], p).length).toBe(0);
    }
    expect(CC.buildTrends([{ ...zA, alg: 'expand' }, { ...zB, alg: 'expand' }], p).length).toBe(0);
    expect(CC.buildTrends([zA, zB], p).length).toBe(0);
  });

  test('已离开中枢的走势端点取离开段末端', () => {
    const p = parts(9);
    const z = Z(1, 3, 9.9, 10.1, 9.8, 10.2);
    z.endBy = 'S3'; z.stopIdx = 5;
    const r = CC.buildTrends([z], p);
    expect(r[0].e).toBe(4);
    expect(r[0].p1).toBe(p[4].ep);
  });

  test('最后中枢离开后经背驰与回抽进入中枢确认走势结束', () => {
    const p = parts(9);
    const z2 = Z(4, 6, 10, 10.4, 9.8, 10.6);
    z2.endBy = 'B3';
    z2.stopIdx = 7;
    const beis = [{ c: 6, dir: 'up', verdict: { kind: '趋势背驰' } }];
    const r = CC.buildTrends([Z(1, 3, 8.8, 9.2, 8.6, 9.4), z2], p, 3,
      { beis, bs: [], items: p });
    expect(r[0].kind).toBe('trend');
    expect(r[0].confirmed).toBe(true);
    expect(r[0].ended).toBe(true);
  });

  test('历史反向三类点 bi 无法恢复时，仅凭事件K线明确晚于走势边界仍可确认结束', () => {
    const p = parts(9);
    const items = p.map((item, i) => Object.assign({}, item, { eRaw: (i + 1) * 10 }));
    // 回抽段明确未进入中枢，确保本测试只验证 rev3 的时间边界判定。
    items[7] = Object.assign({}, items[7], { lo: 12, hi: 13 });
    const z2 = Z(4, 6, 10, 10.4, 9.8, 10.6);
    z2.endBy = 'B3';
    z2.stopIdx = 7;
    const beis = [{ c: 6, dir: 'up', verdict: { kind: '趋势背驰' } }];
    const bs = [{ type: 'S3', bi: null, k: 80 }];
    const r = CC.buildTrends([Z(1, 3, 8.8, 9.2, 8.6, 9.4), z2], p, 3,
      { beis, bs, items });
    expect(r[0].ended).toBe(true);

    // 事件K线没有越过边界时，不得仅因 bi 缺失就把它算作边界后的反向三类点。
    const beforeBoundary = CC.buildTrends([Z(1, 3, 8.8, 9.2, 8.6, 9.4), z2], p, 3,
      { beis, bs: [{ type: 'S3', bi: null, k: 60 }], items });
    expect(beforeBoundary[0].ended).toBe(false);
  });

  test('最后一个段中枢未离开：只输出一条未确认趋势走势', () => {
    const p = parts(9);
    const z2 = Z(4, 6, 11, 11.2, 10.9, 11.3);
    z2.endBy = 'tail';
    const r = CC.buildTrends([Z(1, 3, 9.9, 10.1, 9.8, 10.2), z2], p);
    expect(r.length).toBe(1);
    expect(r[0].kind).toBe('trend');
    expect(r[0].dir).toBe('up');
    expect(r[0].nz).toBe(2);
    expect(r[0].zsIds).toEqual([1, 4]);
    expect(r[0].confirmed).toBe(false);
    expect(r[0].status).toBe('未离开');
  });

  test('走势端点K使用段内极值的合并K索引，而非最近段末或原始K索引', () => {
    const p = parts(6);
    p[0] = Object.assign({}, p[0], { lo: 10, loK: 100, hiK: 101 });
    p[3] = Object.assign({}, p[3], { hi: 11.2, hiK: 310 });
    p[4] = Object.assign({}, p[4], { hi: 11.5, hiK: 420 });
    p[5] = Object.assign({}, p[5], { hi: 12, hiK: 550 });
    const z2 = Z(3, 4, 10.5, 11, 10.5, 11.5);
    z2.endBy = 'B3'; z2.stopIdx = 6;
    const r = CC.buildTrends([Z(1, 2, 9.9, 10.1, 9.8, 10.4), z2], p);
    expect(r.length).toBe(1);
    expect(r[0].kind).toBe('trend');
    expect(r[0].p0).toBe(10);
    expect(r[0].p0K).toBe(100);
    expect(r[0].p1).toBe(11.5);
    expect(r[0].p1K).toBe(420);
  });
});

/* ============================== ② 一笔成段开关 ============================== */
describe('② 一笔成段：默认关闭，开关开启时按预期成段', () => {
  const bars = zigzag(PIVOT_ONE_STROKE);
  const rOff = CC.computeSummary(bars, 1);
  const rOn = CC_ON.computeSummary(bars, 1);

  test('关闭时不存在 case=alone 的段', () => {
    expect(rOff.segments.filter(s => s.case === 'alone').length).toBe(0);
    rOff.segments.forEach(s => expect(s.end - s.start + 1).toBeGreaterThanOrEqual(3));
  });

  // 2026-12-13 特征序列改为整条合并（转折点两端的包含也合并）后，
  // 单根巨笔会先与相邻反向笔合并成特征序列元素，分型总能按常规路径确认，
  // findSegEnd 的 alone 分支（end === start）不再可达；开关保留但已是空操作。
  test('开启后与关闭输出一致，且不再产生单笔段', () => {
    expect(rOn.segments.length).toBe(rOff.segments.length);
    expect(JSON.stringify(rOn.segments)).toBe(JSON.stringify(rOff.segments));
    expect(rOn.segments.filter(s => s.case === 'alone').length).toBe(0);
  });

  test('开启后其余段仍保持 ≥3 笔，段序仍然连续', () => {
    rOn.segments.forEach((s, i) => {
      if (s.case === 'alone') return;
      expect(s.end - s.start + 1).toBeGreaterThanOrEqual(3);
      if (i > 0) expect(s.start).toBe(rOn.segments[i - 1].end + 1);
    });
  });
});

/* ============================== ③ 无缺口破坏 ============================== */
describe('③ 无缺口破坏（第一种情况）', () => {
  const bars = zigzag(PIVOT_TAIL);
  const r = CC.computeSummary(bars, 1);
  const seg = r.segments[0];
  const bis = r.segBis || r.bis;

  test('特征序列无缺口时按 nogap 结束', () => {
    expect(seg.case).toBe('nogap');
  });

  test('段终点是该段内同向极值（笔 5 的高点）', () => {
    const ext = bis.slice(seg.start, seg.end + 1).reduce((m, b) => Math.max(m, b.hi), -Infinity);
    expect(seg.hi).toBe(ext);
    expect(seg.end).toBe(4);
  });

  test('段起止一顶一底：向上段起点低点 < 终点高点', () => {
    expect(bis[seg.start].lo).toBeLessThan(bis[seg.end].hi);
  });
});

/* ============================== ④ 有缺口破坏 ============================== */
describe('④ 有缺口破坏（第二种情况）：端点不得被后处理改写', () => {
  test('有缺口分型成立后，后续包含不能吞并其第三元素', () => {
    const bis = bisOf([
      ['up', 7, 10], ['down', 8, 9], ['up', 8, 12], ['down', 10, 11],
      ['up', 10, 13], ['down', 8.5, 10.5], ['up', 7, 12], ['down', 9, 10.4],
      ['up', 8, 14], ['down', 7.5, 9.5], ['up', 9, 11],
    ]);
    const info = {};
    expect(CC.findSegEnd(bis, 0, 1, info)).toBe(2);
    expect(info.case).toBe('gap2');
  });

  test('特征序列包含合并按线段方向取值', () => {
    const up = CC.featMerge([
      { hi: 10, lo: 5, bi: 0 }, { hi: 9, lo: 6, bi: 1 },
    ], 1, true);
    const down = CC.featMerge([
      { hi: 10, lo: 5, bi: 0 }, { hi: 9, lo: 6, bi: 1 },
    ], -1, true);
    expect([up[0].hi, up[0].lo]).toEqual([10, 6]);
    expect([down[0].hi, down[0].lo]).toEqual([9, 5]);
  });

  test('缺口未回补样本：识别为 gap，端点 = 笔 7（索引 6）', () => {
    const info = {};
    const end = CC.findSegEnd(GAP_BIS, 0, 0, info);
    expect(end).toBe(6);
    expect(info.case).toBe('gap');
    expect(info.fb).not.toBe(true);
  });

  test('缺口已回补样本：识别为 gap2，端点 = 笔 3（索引 2）', () => {
    const info = {};
    const end = CC.findSegEnd(GAP2_BIS, 0, 0, info);
    expect(end).toBe(2);
    expect(info.case).toBe('gap2');
  });

  test('buildSegments 产出的端点与 findSegEnd 完全一致（无后处理移位）', () => {
    for (const [name, bis] of [['gap', GAP_BIS], ['gap2', GAP2_BIS]]) {
      const info = {};
      const end = CC.findSegEnd(bis, 0, 0, info);
      const segs = CC.buildSegments(bis);
      expect(segs[0].start).toBe(0);
      expect(segs[0].end).toBe(end);
      expect(segs[0].case).toBe(info.case);
    }
  });

  test('第二种情况未确认时不伪造 fb 暂定段', () => {
    const segs = CC.buildSegments(GAP2_BIS);
    const fb = segs.filter(s => s.case === 'fb');
    expect(fb.length).toBe(0);
  });

  test('补缝逻辑 fillSegGaps 只补缝，不改写既有段的端点与 case', () => {
    for (const bis of [GAP_BIS, GAP2_BIS]) {
      const raw = rawScan(CC, bis);
      const filled = CC.fillSegGaps(bis, raw.map(s => ({ ...s })));
      expect(filled.map(s => [s.start, s.end, s.case]))
        .toEqual(raw.map(s => [s.start, s.end, s.case]));
    }
  });

  test('段端点索引全部落在笔数组范围内，且 case 取值合法', () => {
    for (const bis of [GAP_BIS, GAP2_BIS]) {
      CC.buildSegments(bis).forEach(s => {
        expect(s.start).toBeGreaterThanOrEqual(0);
        expect(s.end).toBeLessThan(bis.length);
        expect(KNOWN_CASES).toContain(s.case);
      });
    }
  });
});

/* ============================== ④b 临时反向段失效 ============================== */
describe('④b 临时反向段被后续跌破起点时，应撤销并延长前段', () => {
  // 601808 15F 2026-12-15 段14→段15 的笔结构：
  // 向下一笔 0-4（13.93→12.20），随后临时向上段 5-15（12.20→12.58），
  // 再向下跌破 12.20 至 11.74（笔18），后接 19-31 的向上笔。
  const REV_BIS = bisOf([
    ['down', 12.90, 13.93], ['up', 12.90, 13.40], ['down', 12.50, 13.40], ['up', 12.50, 12.95],
    ['down', 12.20, 12.95], ['up', 12.20, 12.43], ['down', 12.29, 12.43], ['up', 12.29, 12.49],
    ['down', 12.22, 12.49], ['up', 12.22, 12.48], ['down', 12.22, 12.48], ['up', 12.22, 12.52],
    ['down', 12.23, 12.52], ['up', 12.23, 12.45], ['down', 12.35, 12.45], ['up', 12.35, 12.58],
    ['down', 12.25, 12.58], ['up', 12.25, 12.36], ['down', 11.74, 12.36], ['up', 11.74, 12.01],
    ['down', 11.76, 12.01], ['up', 11.76, 12.21], ['down', 11.95, 12.21], ['up', 11.95, 12.32],
    ['down', 11.97, 12.32], ['up', 11.97, 12.44], ['down', 11.93, 12.44], ['up', 11.93, 12.33],
    ['down', 12.22, 12.33], ['up', 12.22, 12.52], ['down', 12.36, 12.52], ['up', 12.36, 12.69],
  ]);
  const raw = [
    { start: 0, end: 4, dir: 'down', prov: false, case: 'gap2', level: 2 },
    { start: 5, end: 15, dir: 'up', prov: true, case: 'fb', level: 2 },
    { start: 19, end: 31, dir: 'up', prov: true, case: 'fb', level: 2 },
  ];

  test('临时反向段不得挡住前段延伸到新低 11.74', () => {
    const segs = CC.postProcessSegments(REV_BIS, raw);
    expect(segs.length).toBe(2);
    expect(segs[0].start).toBe(0);
    expect(segs[0].end).toBe(18);
    expect(segs[0].dir).toBe('down');
    expect(segs[1].start).toBe(19);
    expect(segs[1].end).toBe(31);
    expect(segs[1].dir).toBe('up');
    expect(segs[1].prov).toBe(true);
  });

  test('暂定反向段未被确认期间，前一段不进入历史快照候选', () => {
    const early = CC.postProcessSegments(REV_BIS.slice(0, 16), raw.slice(0, 2));
    expect(CC.confirmedSegmentPrefix(early)).toEqual([]);
    const extended = CC.postProcessSegments(REV_BIS, raw);
    expect(extended[0].end).toBe(18);
    expect(CC.confirmedSegmentPrefix(extended)).toEqual([]);
  });
});

/* ============================== ④c 历史线段冻结边界 ============================== */
describe('④c 历史线段冻结边界：必须由后续非暂定反向段确认', () => {
  const seg = (start, end, dir, prov) => ({
    start, end, dir, prov, case: prov ? 'fb' : 'gap2', level: 2,
  });

  test('当前段自身 prov=false 但下一段 prov=true 时，仍不得冻结当前段', () => {
    const rows = [seg(0, 4, 'down', false), seg(5, 15, 'up', true)];
    expect(CC.confirmedSegmentPrefix(rows)).toEqual([]);
  });

  test('只有后续反向段也非暂定时，才冻结前一段的连续前缀', () => {
    const rows = [
      seg(0, 4, 'down', false),
      seg(5, 9, 'up', false),
      seg(10, 14, 'down', false),
      seg(15, 19, 'up', true),
    ];
    expect(CC.confirmedSegmentPrefix(rows)).toEqual(rows.slice(0, 2));
  });

  test('遇到第一处暂定边界后停止，不越过它冻结后面的段', () => {
    const rows = [
      seg(0, 4, 'down', false),
      seg(5, 9, 'up', true),
      seg(10, 14, 'down', false),
      seg(15, 19, 'up', false),
    ];
    expect(CC.confirmedSegmentPrefix(rows)).toEqual([]);
  });

});

/* ============================== ④d 历史线段快照映射 ============================== */
describe('④d 历史线段快照映射：按实际端点日期恢复', () => {
  const bars = [
    { d: '2026-01-01', h: 11, l: 10 }, { d: '2026-01-02', h: 12, l: 9 },
    { d: '2026-01-03', h: 12, l: 8 }, { d: '2026-01-04', h: 12, l: 7 },
  ];
  const merged = [0, 1, 2, 3].map(i => ({ hiI: i, loI: i }));
  const bis = [
    { dir: 'down', lo: 9, hi: 11, s: 0, e: 1 },
    { dir: 'up', lo: 9, hi: 12, s: 1, e: 2 },
    { dir: 'down', lo: 8, hi: 12, s: 2, e: 3 },
  ];
  const history = [{
    startDate: '2026-01-01', endDate: '2026-01-04',
    startPrice: 11, endPrice: 7, startSide: 'high', endSide: 'low',
    dir: 'down', case: 'gap2', level: 2,
  }];

  test('端点日期完整匹配时恢复已确认段', () => {
    const fresh = [];
    const r = CC.restoreSegmentHistory(bis, merged, bars, fresh, history);
    expect(r.ready).toBe(true);
    expect(r.segments.map(s => [s.start, s.end, s.dir, s.case, s.prov]))
      .toEqual([[0, 2, 'down', 'gap2', false]]);
    expect(r.segments.inv.hard).toEqual([]);
  });

  test('K线日期格式不同但同一时刻时，端点仍可规范化匹配', () => {
    const variedBars = [
      { d: '2026-1-1 9:05:00', h: 11, l: 10 },
      { d: '2026-01-02 09:05:00', h: 12, l: 9 },
      { d: '2026-1-3T9:05:00', h: 12, l: 8 },
      { d: '2026-1-4 9:05:00', h: 12, l: 7 },
    ];
    const variedMerged = Array.from({ length: 4 }, (_, i) => ({ hiI: i, loI: i }));
    const variedBis = [
      { dir: 'down', lo: 9, hi: 11, s: 0, e: 1 },
      { dir: 'up', lo: 9, hi: 12, s: 1, e: 2 },
      { dir: 'down', lo: 8, hi: 12, s: 2, e: 3 },
    ];
    const saved = [{
      startDate: '2026-01-01 09:05', endDate: '2026-01-04 09:05',
      startPrice: 11, endPrice: 7, startSide: 'high', endSide: 'low',
      dir: 'down', case: 'gap2', level: 2,
    }];
    const r = CC.restoreSegmentHistory(variedBis, variedMerged, variedBars, [], saved);
    expect(r.ready).toBe(true);
    expect(r.segments.map(s => [s.start, s.end])).toEqual([[0, 2]]);
  });

  test('全量重算线段跨越冻结段边界时阻断恢复', () => {
    const fresh = [{ start: 0, end: 4, dir: 'down', case: 'gap2', prov: false }];
    const r = CC.restoreSegmentHistory(bis, merged, bars, fresh, history);
    expect(r.ready).toBe(false);
    expect(r.segments).toBe(fresh);
  });

  test('历史端点缺失时放弃恢复，保留全量重算结果', () => {
    const fresh = [{ start: 0, end: 2, dir: 'down', case: 'gap2', prov: false }];
    const missing = [{ ...history[0], endDate: '2025-12-31' }];
    const r = CC.restoreSegmentHistory(bis, merged, bars, fresh, missing);
    expect(r.ready).toBe(false);
    expect(r.segments).toBe(fresh);
  });

  test('数据源滚动窗口移除最早历史后，跳过窗口左侧过期快照并恢复可见记录', () => {
    const stale = {
      startDate: '2025-12-28', endDate: '2025-12-30',
      dir: 'up', case: 'gap2', level: 2,
    };
    const r = CC.restoreSegmentHistory(bis, merged, bars, [], [stale, history[0]]);
    expect(r.ready).toBe(true);
    expect(r.segments.map(s => [s.start, s.end, s.dir, s.case, s.prov]))
      .toEqual([[0, 2, 'down', 'gap2', false]]);
  });

  test('滚动窗口从冻结线段中间截断时阻断恢复，不伪造新前缀', () => {
    const crossing = {
      startDate: '2025-12-31', endDate: '2026-01-02',
      dir: 'up', case: 'gap2', level: 2,
    };
    const r = CC.restoreSegmentHistory(bis, merged, bars, [], [crossing, history[0]]);
    expect(r.ready).toBe(false);
    expect(r.segments).toEqual([]);
  });

  test('端点日期重复导致映射歧义时安全回退，不抛异常', () => {
    const duplicateBars = bars.concat([{ ...bars[0] }]);
    const duplicateMerged = merged.concat([{ hiI: 4, loI: 4 }]);
    const duplicateBis = bis.concat([{ dir: 'down', lo: 8, hi: 11, s: 4, e: 3 }]);
    const r = CC.restoreSegmentHistory(duplicateBis, duplicateMerged, duplicateBars, [], history);
    expect(r.ready).toBe(false);
    expect(r.segments).toEqual([]);
  });

  test('前面追加更早行情后，能用已确认的新前缀接回原冻结线段', () => {
    const rows = [
      ['down', 4103.16, 4141.65], ['up', 4103.16, 4134.08], ['down', 4048.09, 4134.08],
      ['up', 4048.09, 4108.4], ['down', 4023.03, 4108.4], ['up', 4023.03, 4065.37],
      ['down', 3794.68, 4065.37], ['up', 3794.68, 3932.55], ['down', 3852.09, 3932.55],
      ['up', 3852.09, 3924.11], ['down', 3872.78, 3924.11], ['up', 3872.78, 3948.81],
      ['down', 3904.37, 3948.81], ['up', 3904.37, 3927.71], ['down', 3891.86, 3927.71],
      ['up', 3891.86, 3952.37], ['down', 3871.3, 3952.37], ['up', 3871.3, 3902.61],
      ['down', 3876.98, 3902.61],
    ];
    const extendedBis = rows.map(([dir, lo, hi], i) => ({ dir, lo, hi, s: i * 4, e: (i + 1) * 4 }));
    const extendedBars = Array.from({ length: 77 }, (_, i) => ({
      d: 'd' + i, h: 4150 - i, l: 3700 + i,
    }));
    const extendedMerged = Array.from({ length: 77 }, (_, i) => ({
      h: 4150 - (i % 5), l: 3700 + (i % 7), hiI: i, loI: i,
    }));
    const saved = [{
      startDate: 'd64', endDate: 'd76',
      startPrice: extendedBars[64].h, endPrice: extendedBars[76].l,
      startSide: 'high', endSide: 'low',
      dir: 'down', case: 'gap2', level: 2,
    }];
    // 模拟向前补充数据后的全量新计算结果：前缀新增两段，原冻结段仍完整保留。
    // 不能传空 fresh，否则不会触发区间重叠保护，测试不到真实拼接场景。
    const fresh = CC.buildSegments(extendedBis, extendedMerged);
    expect(fresh.map(s => [s.start, s.end, s.dir]))
      .toEqual([[0, 6, 'down'], [7, 15, 'up']]);
    const r = CC.restoreSegmentHistory(extendedBis, extendedMerged, extendedBars, fresh, saved);
    expect(r.ready).toBe(true);
    expect(r.segments.map(s => [s.start, s.end, s.dir]))
      .toEqual([[0, 6, 'down'], [7, 15, 'up'], [16, 18, 'down']]);
    expect(r.segments.inv.hard).toEqual([]);
  });
});

/* ============================== ⑥ 黄金样本 ============================== */
// 真实 15F 走势的「笔序列 → 线段」基准。
// 重构后若输出偏离，首先看这些断言：偏离要么是有意的改进（更新基准），要么是回归。
describe('⑥ 真实走势黄金样本：重构前后行为保持一致', () => {
  const CASES = [
    ['上证 000001 15F（334 笔 / 25 段）', 'sh000001-15f-golden.json'],
    ['601808 15F（348 笔 / 25 段）', '601808-15f-golden.json'],
  ];

  CASES.forEach(([name, file]) => {
    const g = require(path.join(__dirname, 'fixtures', file));
    const bis = g.bis.map((b, i) => ({ ...b, s: i * 4, e: (i + 1) * 4 }));

    test(name + '：buildSegments 输出与基准一致', () => {
      const segs = CC.buildSegments(bis).map(s => ({
        start: s.start, end: s.end, dir: s.dir, case: s.case, prov: !!s.prov,
      }));
      expect(segs).toEqual(g.segments);
    });

    test(name + '：pendingSeg 与基准一致', () => {
      const segs = CC.buildSegments(bis);
      const p = CC.pendingSegment(bis, segs);
      const actual = p ? { start: p.start, ext: p.ext, dir: p.dir } : null;
      expect(actual).toEqual(g.pendingSeg);
    });
  });

  test('601808：缺口候选失败后继续扫描，保留相邻段端点与 pending', () => {
    const g = require(path.join(__dirname, 'fixtures', '601808-15f-golden.json'));
    const bis = g.bis.map((b, i) => ({ ...b, s: i * 4, e: (i + 1) * 4 }));
    const expected = [
      [14, 16, 'gap2'], [17, 25, 'gap2'], [26, 46, 'gap2'],
      [59, 97, 'nogap'], [110, 118, 'gap2'],
    ];
    for (const [start, end, kind] of expected) {
      const info = {};
      expect(CC.findSegEnd(bis, start, 0, info)).toBe(end);
      expect(info.case).toBe(kind);
    }
    const segs = CC.buildSegments(bis);
    expect(segs.length).toBe(25);
    expect(segs.some(s => s.start === 14 && s.end === 46)).toBe(false);
    expect(segs.some(s => s.start === 107 && s.end === 121)).toBe(false);
    const confirmed = segs.find(s => s.start === 59 && s.end === 97);
    expect(confirmed.case).toBe('nogap');
    expect(confirmed.prov).not.toBe(true);
    const pending = CC.pendingSegment(bis, segs);
    expect({ start: pending.start, ext: pending.ext, dir: pending.dir })
      .toEqual({ start: 336, ext: 338, dir: 'down' });
  });
});

/* ============================== ⑥b 特征序列跨拐点包含 ============================== */
// 2026-12-13：旧实现把特征序列在拐点两侧各并各的，笔137 被笔139 包含也合并不掉，
// 上证 60F 段12（笔118-138，3995.18→3455.04）因此永远停在 fallback(fb) 画虚线。
// 本用例锁定：转折点两端的包含必须合并，段12 必须以 nogap 结束在 3455.04。
describe('⑥b 特征序列跨拐点包含：60F 段12 必须在 3455.04 结束', () => {
  const file = path.join(__dirname, 'fixtures', '_sh000001_60m.json');
  const bars = fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')).bars : null;

  test('段12 = 笔118-138 向下 nogap，区间 3995.18/3455.04', () => {
    if (!bars) return; // 夹具缺失时跳过（不阻断其它用例）
    const r = CC.computeSummary(bars, 1);
    const last = r.segments[r.segments.length - 1];
    expect(r.segments.length).toBe(10);
    expect(last.start).toBe(117);
    expect(last.end).toBe(137);
    expect(last.dir).toBe('down');
    expect(last.case).toBe('nogap');
    expect(Math.abs(last.hi - 3995.18)).toBeLessThan(0.001);
    expect(Math.abs(last.lo - 3455.04)).toBeLessThan(0.001);
  });
});

/* ============================== ⑤ 末端未确认状态 ============================== */
describe('⑤ 末端未确认状态：pendingSeg 边界与数组越界', () => {
  const bases = [
    ['PIVOT_TAIL', PIVOT_TAIL],
    ['PIVOT_ONE_STROKE', PIVOT_ONE_STROKE],
  ];

  test('pendingSeg 永远指向合法笔：0 ≤ start ≤ ext < 笔数，且至少 3 笔', () => {
    for (const [, piv] of bases) {
      const bars = zigzag(piv);
      for (let n = 12; n <= bars.length; n++) {
        const r = CC.computeSummary(bars.slice(0, n), 1);
        const bis = r.segBis || r.bis;
        const p = r.pendingSeg;
        if (!p) continue;
        expect(p.start).toBeGreaterThanOrEqual(0);
        expect(p.ext).toBeLessThan(bis.length);
        expect(p.ext).toBeGreaterThanOrEqual(p.start);
        expect(bis.length - p.start).toBeGreaterThanOrEqual(3);
        expect(bis[p.ext]).toBeDefined();
        expect(bis[p.start].dir).toBe(p.dir);
      }
    }
  });

  test('pendingSeg 紧接最后一条已确认段（不重叠、不留空）', () => {
    for (const [, piv] of bases) {
      const bars = zigzag(piv);
      for (let n = 12; n <= bars.length; n++) {
        const r = CC.computeSummary(bars.slice(0, n), 1);
        const p = r.pendingSeg;
        if (!p) continue;
        const last = r.segments[r.segments.length - 1];
        if (last) expect(p.start).toBe(last.end + 1);
      }
    }
  });

  test('已确认段（prov=false）的端点不得越界，端点必须是段内同向极值', () => {
    for (const [, piv] of bases) {
      const bars = zigzag(piv);
      const r = CC.computeSummary(bars, 1);
      const bis = r.segBis || r.bis;
      r.segments.forEach(s => {
        expect(s.end).toBeLessThan(bis.length);
        expect(s.end).toBeGreaterThanOrEqual(s.start);
        if (s.dir === 'up') {
          let hi = -Infinity;
          for (let j = s.start; j <= s.end; j++) hi = Math.max(hi, bis[j].hi);
          expect(Math.abs(s.hi - hi)).toBeLessThan(1e-9);
        } else {
          let lo = Infinity;
          for (let j = s.start; j <= s.end; j++) lo = Math.min(lo, bis[j].lo);
          expect(Math.abs(s.lo - lo)).toBeLessThan(1e-9);
        }
      });
    }
  });

  test('极小输入（0~12 根 K 线）不抛异常、不产生段', () => {
    const bars = zigzag(PIVOT_TAIL);
    for (let n = 0; n <= 12; n++) {
      let r;
      expect(() => { r = CC.computeSummary(bars.slice(0, n), 1); }).not.toThrow();
      expect(r.segments).toEqual([]);
      expect(r.pendingSeg).toBeNull();
    }
  });

  test('段对象的 prov 字段恒为布尔值（替代不存在的 isConfirmed）', () => {
    for (const [, piv] of bases) {
      const r = CC.computeSummary(zigzag(piv), 1);
      r.segments.forEach(s => expect(typeof s.prov).toBe('boolean'));
    }
  });

  // 未确认尾巴：凑够三笔就画虚线，ext 可以等于 start（极值落在第一笔）
  const flatBis = [
    { dir: 'up', lo: 10.0, hi: 11.0, s: 0, e: 4 },
    { dir: 'down', lo: 10.5, hi: 11.0, s: 4, e: 8 },
    { dir: 'up', lo: 10.5, hi: 10.9, s: 8, e: 12 },
    { dir: 'down', lo: 10.7, hi: 10.9, s: 12, e: 16 },
    { dir: 'up', lo: 10.7, hi: 10.85, s: 16, e: 20 },   // 同向未创新高
    { dir: 'down', lo: 10.6, hi: 10.85, s: 20, e: 24 },
  ];

  test('末尾同向笔未创新极值时仍给出未完成段（ext=start，图上画虚线）', () => {
    const p = CC.pendingSegment(flatBis, [{ start: 0, end: 1 }]);
    expect(p).toEqual({ start: 2, ext: 2, dir: 'up', level: 2 });
  });

  test('末尾同向笔创出新极值时 pendingSegment 正常给出 3 笔区间', () => {
    const bis = flatBis.map((b, i) => (i === 4 ? { ...b, hi: 11.2 } : b));
    const p = CC.pendingSegment(bis, [{ start: 0, end: 1 }]);
    expect(p).not.toBeNull();
    expect(p.start).toBe(2);
    expect(p.ext).toBe(4);
    expect(p.ext - p.start + 1).toBe(3);
  });

  test('笔数不足以构成线段时 pendingSegment 返回 null', () => {
    expect(CC.pendingSegment(flatBis.slice(0, 4), [{ start: 0, end: 1 }])).toBeNull();
  });
});

/* ============================== ⑦ 中枢扫描五步（解耦后单测） ============================== */
// 重构后 scanZs 拆成 5 个纯函数，可以单独喂数据验证：找底 / 延伸 / 扩展 / 重起算 / 九段升级。
// 这些断言锁定的是「步骤契约」，与真实数据的口径解耦，改动任一环节都会在这里报红。
describe('⑦ 中枢扫描五步：zsBaseAt / zsExtendZs / zsNextStart / zsUpgradeAll / cutStrict', () => {
  const it_ = (hi, lo, dir, i) => ({ hi, lo, dir, startBi: i, endBi: i });

  test('zsBaseAt：三段重叠 → ZG=min(高)、ZD=max(低)，并保留 ZG0/ZD0 快照', () => {
    const z = CC.zsBaseAt([it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2)], 0, 1);
    expect(z.ZG).toBe(12);
    expect(z.ZD).toBe(11);
    expect(z.ZG0).toBe(12);
    expect(z.ZD0).toBe(11);
    expect(z.idxStart).toBe(0);
    expect(z.idxEnd).toBe(2);
    expect(z.extLen).toBe(3);
    expect(z.level).toBe(1);
    // 波动区间只看 Z 段（第 0、2 项），中间的通过段不计入
    expect(z.GG).toBe(12.5);
    expect(z.DD).toBe(9.5);
  });

  test('zsBaseAt：三段不重叠返回 null（ZG<ZD）', () => {
    expect(CC.zsBaseAt([it_(12, 10, 'down', 0), it_(13, 12.2, 'up', 1), it_(12.1, 9, 'down', 2)], 0, 1)).toBeNull();
  });

  test('zsBaseAt：54 课零宽中枢（ZG==ZD）必须成立，不能被 !(ZG>ZD) 拒掉', () => {
    const z = CC.zsBaseAt([it_(12, 12, 'down', 0), it_(12, 12, 'up', 1), it_(12, 12, 'down', 2)], 0, 1);
    expect(z).not.toBeNull();
    expect(z.ZG).toBe(z.ZD);
  });

  test('zsExtendZs：整段离开后回抽不回区间 → 三买收尾，idxEnd 停在区间内最后一段', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(16, 13, 'up', 3),        // 整段在中枢上方离开
      it_(15.5, 13.2, 'down', 4),  // 回抽不回 ZG=12
    ];
    const cur = CC.zsBaseAt(items, 0, 1);
    const ext = CC.zsExtendZs(items, cur, 0, -1, items.length, true, null);
    expect(ext.j).toBe(3);
    expect(cur.endBy).toBe('B3');
    expect(cur.idxEnd).toBe(2);
    expect(cur.stopBi).toBe(2);
    expect(cur.extLen).toBe(3);
  });

  test('zsExtendZs：离开后回抽回到区间 → 继续延伸，不判三买', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(16, 13, 'up', 3),
      it_(12.6, 10.6, 'down', 4),  // 回到 [11,12] 区间
    ];
    const cur = CC.zsBaseAt(items, 0, 1);
    const ext = CC.zsExtendZs(items, cur, 0, -1, items.length, true, null);
    expect(ext.j).toBe(5);
    expect(cur.idxEnd).toBe(4);
    expect(cur.endBy).toBe('tail');
    expect(cur.endBy).not.toBe('B3');
  });

  test('zsNextStart：顺向离开段 → 从 j+1 起算（离开段是连接段，不属于新中枢）', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(15, 13, 'up', 3), it_(14.8, 13, 'down', 4), it_(15.2, 13.1, 'up', 5),
      it_(16, 13.5, 'up', 6),
    ];
    const cur = Object.assign(CC.zsBaseAt(items, 0, 1), { idxEnd: 5, extLen: 6, endBi: 5 });
    const nx = CC.zsNextStart(items, cur, 6, items.length, false, -1);
    expect(nx.i).toBe(7);
    expect(nx.fromRetrace).toBe(false);
  });

  test('zsNextStart：反向回抽段 → 从 j 起算，并把离开段 j-1 从原中枢剔除', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(15, 13, 'up', 3), it_(14.8, 13, 'down', 4), it_(15.2, 13.1, 'up', 5),
      it_(16, 13.5, 'down', 6),   // 反向（在 ZG 上方，但方向是 down）
    ];
    const cur = Object.assign(CC.zsBaseAt(items, 0, 1), { idxEnd: 5, extLen: 6, endBi: 5 });
    const nx = CC.zsNextStart(items, cur, 6, items.length, false, -1);
    expect(nx.i).toBe(6);
    expect(nx.fromRetrace).toBe(true);
    expect(cur.idxEnd).toBe(4);   // 剔除离开段 j-1=5
  });

  test('zsUpgradeAll：九段取三组走势极值的交集重算区间', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(12.5, 10.5, 'up', 1), it_(12, 10, 'down', 2),
      it_(12.2, 10.8, 'up', 3), it_(12.4, 10.9, 'down', 4), it_(12.3, 10.7, 'up', 5),
      it_(11.9, 10.6, 'down', 6), it_(12, 10.4, 'up', 7), it_(11.8, 10.5, 'down', 8),
    ];
    const z = { ZG: 99, ZD: 98, ZG0: 99, ZD0: 98, idxStart: 0, idxEnd: 8, extLen: 9, up: 0, subCount: 1 };
    CC.zsUpgradeAll([z], items);
    expect(z.up9).toBe(true);
    expect(z.state).toBe('up9');
    expect(z.lvl3).toBe(true);
    expect(z.ZG).toBe(12);      // min(12.5, 12.4, 12)
    expect(z.ZD).toBe(10.7);    // max(10.0, 10.7, 10.4)
  });

  test('zsExtendZs：九段后继续延伸，不封顶，离开后由三买结束', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(12, 10.5, 'up', 3), it_(12.4, 10.8, 'down', 4), it_(12.2, 10.6, 'up', 5),
      it_(12.1, 10.7, 'down', 6), it_(12.3, 10.9, 'up', 7), it_(12, 10.4, 'down', 8),
      it_(12.2, 10.8, 'up', 9), it_(12.1, 10.6, 'down', 10), it_(12.4, 10.9, 'up', 11),
      it_(12.2, 10.7, 'down', 12), it_(13, 12.5, 'up', 13), it_(12.8, 12.4, 'down', 14),
      it_(14.5, 13.2, 'up', 15), it_(14, 13.1, 'down', 16),
    ];
    const cur = CC.zsBaseAt(items, 0, 1);
    const ext = CC.zsExtendZs(items, cur, 0, -1, items.length, true, null);
    expect(ext.j).toBe(13);
    expect(ext.nineStop).toBe(false);
    expect(cur.endBy).toBe('B3');
    expect(cur.idxEnd).toBe(12);
    expect(cur.extLen).toBe(13);
    expect(cur.ZG).toBe(12.3);
    expect(cur.ZD).toBe(10.5);
  });

  test('zsExtendZs：不升级档九段后仍保持初始区间，由三买结束', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(12, 10.5, 'up', 3), it_(12.4, 10.8, 'down', 4), it_(12.2, 10.6, 'up', 5),
      it_(12.1, 10.7, 'down', 6), it_(12.3, 10.9, 'up', 7), it_(12, 10.4, 'down', 8),
      it_(12.2, 10.8, 'up', 9), it_(12.1, 10.6, 'down', 10), it_(12.4, 10.9, 'up', 11),
      it_(12.2, 10.7, 'down', 12), it_(13, 12.5, 'up', 13), it_(12.8, 12.4, 'down', 14),
      it_(14.5, 13.2, 'up', 15), it_(14, 13.1, 'down', 16),
    ];
    const cur = CC.zsBaseAt(items, 0, 1);
    const ext = CC.zsExtendZs(items, cur, 0, -1, items.length, false, null);
    expect(ext.j).toBe(13);
    expect(cur.endBy).toBe('B3');
    expect(cur.idxEnd).toBe(12);
    expect(cur.extLen).toBe(13);
    expect(cur.ZG).toBe(12);
    expect(cur.ZD).toBe(11);
  });

  test('buildBiZs：不升级档九段后仍保留初始区间（scanZs 末尾不误升级）', () => {
    const items = [
      it_(15, 14, 'up', 0),
      it_(12, 10, 'down', 1), it_(12.5, 10.5, 'up', 2), it_(12, 10, 'down', 3),
      it_(12.2, 10.8, 'up', 4), it_(12.4, 10.9, 'down', 5), it_(12.3, 10.7, 'up', 6),
      it_(11.9, 10.6, 'down', 7), it_(12, 10.4, 'up', 8), it_(13, 9.5, 'down', 9),
    ];
    const bis = items.map((x, i) => ({ ...x, s: i * 4, e: (i + 1) * 4 }));
    const plain = CC.buildBiZs(bis, false, null, false);
    expect(plain.length).toBe(1);
    expect(plain[0].extLen).toBe(9);
    expect(plain[0].up).toBe(0);
    expect(plain[0].ZG).toBe(12);
    expect(plain[0].ZD).toBe(10.5);
    const up9 = CC.buildBiZs(bis, false, null, true);
    expect(up9[0].ZG).toBe(12.4);
    expect(up9[0].ZD).toBe(10.7);
  });

  test('zsMergeWithLast：扩展升级取两中枢波动区间交集', () => {
    const items = [
      it_(12, 10, 'down', 0), it_(13, 11, 'up', 1), it_(12.5, 9.5, 'down', 2),
      it_(13, 11.5, 'up', 3), it_(13.2, 11.2, 'down', 4), it_(13.1, 11.3, 'up', 5),
      it_(14, 12, 'down', 6), it_(13, 12.5, 'up', 7), it_(14.5, 12.8, 'down', 8),
      it_(14, 12.7, 'up', 9),
    ];
    const p = CC.zsBaseAt(items, 0, 1);
    const cur = CC.zsBaseAt(items, 6, 1);
    const r = CC.zsMergeWithLast(items, [p], cur, null, true, false);
    expect(r.merged).toBe(true);
    expect(r.kind).toBe('expand');
    expect(p.expand).toBe(true);
    expect(p.hiZG).toBe(12.5);
    expect(p.hiZD).toBe(12);
    expect(p.GG).toBe(14.5);
    expect(p.DD).toBe(9.5);
  });

  test('cutStrict：默认口径允许中枢延伸跨过走势分解点（死角确实存在）', () => {
    const g = require(path.join(__dirname, 'fixtures', '601808-15f-golden.json'));
    const bis = g.bis.map((b, i) => ({ ...b, s: i * 4, e: (i + 1) * 4 }));
    const cuts = new Set([6]);
    const z0 = CC.buildBiZs(bis, true, cuts, true, false);
    expect(z0.some(z => 6 >= z.idxStart && 6 < z.idxEnd)).toBe(true);
  });

  test('cutStrict：严格口径下中枢不得跨分解点（cross=0）', () => {
    const g = require(path.join(__dirname, 'fixtures', '601808-15f-golden.json'));
    const bis = g.bis.map((b, i) => ({ ...b, s: i * 4, e: (i + 1) * 4 }));
    const cuts = new Set([6]);
    const z1 = CC.buildBiZs(bis, true, cuts, true, true);
    expect(z1.length).toBeGreaterThan(0);
    expect(z1.some(z => 6 >= z.idxStart && 6 < z.idxEnd)).toBe(false);
  });
});

/* ============================== ⑧ 一类买卖点口径 ============================== */
describe('⑧ 一类买卖点：a/c比较、两个中枢、历史不消失', () => {
  const bsItem = (dir, hi, lo, k, area) => ({
    dir, hi, lo, hiK: k, loK: k, sK: k, eK: k,
    pw: { area }, level: 1, pending: false,
  });

  test('趋势背驰集合即可生成一类买点，不要求相邻同向笔再创新低/衰竭', () => {
    const items = [bsItem('down', 11, 10, 0, 50)];
    const bs = CC.buildBS(items, [], [], [], {
      trend: new Set([0]), tentative: new Set(), pan: new Set(),
    });
    expect(bs.some(p => p.type === 'B1' && p.bi === 0)).toBe(true);
  });

  test('一类买点出现后，后续同向创新低不会把它或二类点删掉', () => {
    const items = [
      bsItem('down', 11, 10, 0, 10),
      bsItem('up', 12, 11, 1, 10),
      bsItem('down', 10, 9, 2, 5),
      bsItem('up', 12, 10, 3, 10),
      bsItem('down', 10, 8, 4, 10),
      bsItem('up', 12, 8, 5, 10),
      bsItem('down', 9, 7, 6, 10),
    ];
    const bs = CC.buildBS(items, [], items.map(() => ({ dif: 0, hist: 0 })), [], {
      trend: new Set([2]), tentative: new Set(), pan: new Set(),
    });
    expect(bs.some(p => p.type === 'B1' && p.bi === 2)).toBe(true);
  });

  test('a 与 c 必须同向；两个中枢按波动区间不重叠才成立', () => {
    const mk = (dir, hi, lo, sK, eK, area) => ({
      dir, hi, lo, sK, eK, pw: { area }, level: 1, pending: false,
    });
    const M = Array.from({ length: 100 }, () => ({ dif: 0, hist: 0 }));
    for (let k = 0; k <= 5; k++) M[k].hist = 1;       // a：向上，面积 6
    for (let k = 80; k <= 83; k++) M[k].hist = 1;      // c：向上，面积 4
    const items = [
      mk('up', 12, 10, 0, 5, 6),
      mk('up', 12, 10, 10, 12, 1),
      mk('down', 12, 10, 13, 15, 1),
      mk('up', 12, 10, 16, 18, 1),
      mk('down', 14, 11, 40, 45, 1),
      mk('up', 15, 13, 50, 52, 1),
      mk('down', 15, 13, 53, 55, 1),
      mk('up', 15, 13, 56, 58, 1),
      mk('up', 20, 14, 80, 83, 4),
    ];
    const z1 = { idxStart: 1, idxEnd: 3, ZG: 11, ZD: 10, DD: 9.8, GG: 11.2, level: 1 };
    const z2 = { idxStart: 4, idxEnd: 7, ZG: 14, ZD: 12, DD: 11.5, GG: 15.2, level: 1 };
    const pairs = CC.buildBeiPairs(items, M, [z1, z2]);
    expect(pairs.some(p => p.c === 8 && p.verdict.kind === '趋势背驰' && p.a === 0)).toBe(true);
    const overlap = CC.buildBeiPairs(items, M, [z1, Object.assign({}, z2, { DD: 11 })]);
    expect(overlap.some(p => p.c === 8 && p.verdict.kind === '趋势背驰')).toBe(false);
    const zNull = [z1, z2].map(z => Object.assign({}, z, { DD: null, GG: null }));
    expect(CC.buildBeiPairs(items, M, zNull).some(p => p.c === 8 && p.verdict.kind === '趋势背驰')).toBe(true);
    const reverse = items.map((x, k) => Object.assign({}, x));
    reverse[0].dir = 'down';
    for (let k = 0; k <= 5; k++) M[k].hist = -1;
    expect(CC.buildBeiPairs(reverse, M, [z1, z2]).some(p => p.c === 8 && p.verdict.kind === '趋势背驰')).toBe(false);
  });

  test('未确认的趋势背驰不标一类点；盘整背驰直接产生盘买/盘卖', () => {
    const items = [
      bsItem('down', 11, 10, 0, 50),
      bsItem('up', 12, 10.5, 1, 50),
      bsItem('down', 11, 10.2, 2, 50),
    ];
    const tentative = CC.buildBS(items, [], [], [], {
      trend: new Set([0]), tentative: new Set([0]), pan: new Set(),
    });
    expect(tentative.some(p => p.type === 'B1')).toBe(false);
    const pan = CC.buildBS(items, [], [], [], {
      trend: new Set(), tentative: new Set(), pan: new Set([2]),
    });
    expect(pan.some(p => p.type === 'BP' && p.bi === 2)).toBe(true);
  });

  test('二类点必须在有效一类点之后且回抽已完成；确认后的新低不回头删除', () => {
    const items = [
      bsItem('down', 11, 10, 0, 50),
      bsItem('up', 12, 11, 1, 50),
      bsItem('down', 12, 10.5, 2, 50),
      bsItem('up', 12, 10.8, 3, 50),
      bsItem('down', 11, 9.5, 4, 50),
    ];
    const beis = { trend: new Set([0]), tentative: new Set(), pan: new Set() };
    const ok = CC.buildBS(items.slice(0, 3), [], [], [], beis);
    expect(ok.some(p => p.type === 'B2' && p.bi === 2)).toBe(true);
    items[2].pending = true;
    expect(CC.buildBS(items, [], [], [], beis).some(p => p.type === 'B2' && p.bi === 2)).toBe(false);
    items[2].pending = false;
    expect(CC.buildBS(items.slice(0, 4), [], [], [], beis).some(p => p.type === 'B2' && p.bi === 2)).toBe(true);
    expect(CC.buildBS(items, [], [], [], beis).some(p => p.type === 'B2' && p.bi === 2)).toBe(true);
    const broken = items.slice(0, 3).map(x => Object.assign({}, x));
    broken[2].lo = 9.8;
    expect(CC.buildBS(broken, [], [], [], beis).some(p => p.type === 'B2' && p.bi === 2)).toBe(false);
  });

  test('三类点使用中枢 ZG/ZD 而非 GG/DD，并按笔/段级别隔离', () => {
    const items = [
      bsItem('down', 12, 10, 0, 1),
      bsItem('up', 12, 10, 1, 1),
      bsItem('down', 12, 10, 2, 1),
      bsItem('up', 13, 10, 3, 1),
      bsItem('down', 12.5, 10.5, 4, 1),
    ];
    const beis = { trend: new Set(), tentative: new Set(), pan: new Set() };
    const z = { idxStart: 0, idxEnd: 2, ZG: 10, ZD: 8, GG: 12, DD: 5, level: 1, endBy: 'B3', stopIdx: 4 };
    expect(CC.buildBS(items, [z], [], [], beis).some(p => p.type === 'B3' && p.bi === 4)).toBe(true);
    expect(CC.buildBS(items, [{ ...z, level: 2 }], [], [], beis).some(p => p.type === 'B3')).toBe(false);
    // endBy/stopIdx 是 scanZs 已确认并冻结的历史事件；buildBS 不再用后续数据重算或撤销它。
  });
});

describe('⑨a 笔端点同向延伸：更极端顶/底更新，不吞有效反向笔', () => {
  const flat = (n, base) => Array.from({ length: n }, (_, i) => ({
    h: base + (i % 2) * 0.01, l: base - 0.05 + (i % 2) * 0.01,
  }));
  const shown = r => r.strokes.map(p => p.kind + '@' + p.i);

  test('上涨笔未形成有效反向笔前，后续更高顶把端点延伸到更高顶', () => {
    const m = flat(17, 13);
    m[0] = { h: 10, l: 9 }; m[1] = { h: 11, l: 10 };
    m[4] = { h: 15, l: 14 }; m[8] = { h: 13, l: 12 };
    m[9] = { h: 16, l: 13 }; m[12] = { h: 13, l: 10 }; m[16] = { h: 17, l: 14.5 };
    const r = CC.buildBi([
      { i: 4, kind: 'top' }, { i: 8, kind: 'bottom' }, { i: 9, kind: 'top' },
      { i: 12, kind: 'bottom' }, { i: 16, kind: 'top' },
    ], m);
    expect(shown(r)).toEqual(['bottom@0', 'top@9', 'bottom@12']);
  });

  test('更高顶一出现就延伸当前上涨笔端点，无需等后续底确认', () => {
    const m = flat(10, 13);
    m[0] = { h: 10, l: 9 }; m[1] = { h: 11, l: 10 };
    m[4] = { h: 15, l: 14 }; m[8] = { h: 13, l: 12 }; m[9] = { h: 16, l: 13 };
    const r = CC.buildBi([
      { i: 4, kind: 'top' }, { i: 8, kind: 'bottom' }, { i: 9, kind: 'top' },
    ], m);
    expect(shown(r)).toEqual(['bottom@0', 'top@9']);
  });

  test('下跌笔未形成有效反向笔前，后续更低底把端点延伸到更低底', () => {
    const m = flat(17, 10);
    m[0] = { h: 12, l: 11 }; m[1] = { h: 11, l: 10 };
    m[4] = { h: 11, l: 10 }; m[8] = { h: 13, l: 11.5 };
    m[9] = { h: 11.8, l: 9 }; m[12] = { h: 14, l: 12.5 }; m[16] = { h: 10.5, l: 8 };
    const r = CC.buildBi([
      { i: 4, kind: 'bottom' }, { i: 8, kind: 'top' }, { i: 9, kind: 'bottom' },
      { i: 12, kind: 'top' }, { i: 16, kind: 'bottom' },
    ], m);
    expect(shown(r)).toEqual(['top@0', 'bottom@9', 'top@12']);
  });

  test('更低底一出现就延伸当前下跌笔端点，无需等后续顶确认', () => {
    const m = flat(10, 10);
    m[0] = { h: 12, l: 11 }; m[1] = { h: 11, l: 10 };
    m[4] = { h: 11, l: 10 }; m[8] = { h: 13, l: 11.5 }; m[9] = { h: 11.8, l: 9 };
    const r = CC.buildBi([
      { i: 4, kind: 'bottom' }, { i: 8, kind: 'top' }, { i: 9, kind: 'bottom' },
    ], m);
    expect(shown(r)).toEqual(['top@0', 'bottom@9']);
  });

  test('有效反向笔成立后仍正常换向，后面的更高顶是新一笔而不是覆盖前顶', () => {
    const m = flat(25, 9);
    m[0] = { h: 10, l: 9 }; m[1] = { h: 12, l: 11 };
    m[4] = { h: 15, l: 13 }; m[8] = { h: 13, l: 11 };
    m[12] = { h: 19, l: 15 }; m[16] = { h: 16, l: 14 }; m[20] = { h: 21, l: 19 };
    const r = CC.buildBi([
      { i: 4, kind: 'top' }, { i: 8, kind: 'bottom' }, { i: 12, kind: 'top' },
      { i: 16, kind: 'bottom' }, { i: 20, kind: 'top' },
    ], m);
    expect(shown(r)).toEqual(['bottom@0', 'top@4', 'bottom@8', 'top@12']);
  });
});

describe('⑨b 顶底分型共用窗口：不成笔并等待独立分型', () => {
  const flat = (n, base) => Array.from({ length: n }, (_, i) => ({
    h: base + (i % 2) * 0.01, l: base - 0.05 + (i % 2) * 0.01,
  }));
  const shown = r => r.strokes.map(p => p.kind + '@' + p.i);

  test('顶后相邻底不成下跌笔，更高顶延伸后由独立底确认', () => {
    const m = flat(22, 13);
    m[0] = { h: 10, l: 9 }; m[1] = { h: 11, l: 10 };
    m[4] = { h: 15, l: 14 }; m[5] = { h: 13, l: 11 };
    m[9] = { h: 16, l: 15 }; m[13] = { h: 14, l: 12 };
    const r = CC.buildBi([
      { i: 4, kind: 'top' }, { i: 5, kind: 'bottom' },
      { i: 9, kind: 'top' }, { i: 13, kind: 'bottom' },
    ], m);
    expect(shown(r)).toEqual(['bottom@0', 'top@9']);
  });

  test('底后相邻顶不成上涨笔，更低底延伸后由独立顶确认', () => {
    const m = flat(22, 10);
    m[0] = { h: 20, l: 18 }; m[1] = { h: 19, l: 17 };
    m[4] = { h: 11, l: 10 }; m[5] = { h: 13, l: 11.5 };
    m[9] = { h: 12, l: 9 }; m[13] = { h: 15, l: 12 };
    const r = CC.buildBi([
      { i: 4, kind: 'bottom' }, { i: 5, kind: 'top' },
      { i: 9, kind: 'bottom' }, { i: 13, kind: 'top' },
    ], m);
    expect(shown(r)).toEqual(['top@0', 'bottom@9']);
  });
});

describe('⑨c 当前笔状态：正式端点、待确认分型与末端补笔分离', () => {
  test('顶端点确认后当前方向为下跌，待确认底分型不会继续显示成顶分型', () => {
    const m = Array.from({ length: 22 }, (_, i) => ({
      s: i, e: i, hiI: i, loI: i, h: 13, l: 12, n: 1,
    }));
    Object.assign(m[0], { h: 10, l: 9 }); Object.assign(m[1], { h: 11, l: 10 });
    Object.assign(m[4], { h: 15, l: 14 }); Object.assign(m[8], { h: 11, l: 10 });
    Object.assign(m[12], { h: 16, l: 15 }); Object.assign(m[16], { h: 11, l: 9 });
    Object.assign(m[20], { h: 12, l: 9.5 }); Object.assign(m[21], { h: 11.5, l: 10 });
    const fractals = CC.findFractals(m);
    const bars = m.map((x, i) => ({ d: '2026-01-' + String(i + 1).padStart(2, '0'), h: x.h, l: x.l }));
    const built = CC.buildBi(fractals, m);
    const bis = CC.buildBiList(built.strokes, m);
    const withTail = CC.withPendingTail(bis, m, bars);
    const state = CC.biStateNow({ merged: m, strokes: built.strokes, bars, fractals, pendingBi: built.pending });
    expect(built.strokes[built.strokes.length - 1]).toEqual({ i: 12, kind: 'top' });
    expect(built.pending).toEqual([{ i: 16, kind: 'bottom' }]);
    expect(bis[bis.length - 1].dir).toBe('up');
    expect(withTail[withTail.length - 1].dir).toBe('down');
    expect(state.dir).toBe('down');
    expect(state.kind).toBe('bottom');
    expect(state.stage).toBe('formed');
    expect(state.peakIsEnd).toBe(false);
  });
});

describe('⑨d 真实 159995 日K：顶分型演化成向下笔后状态/文案同步', () => {
  const fx = require(path.join(__dirname, 'fixtures', '159995-daily-20261225.json'));
  const APP_SRC = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
  const uiStart = APP_SRC.indexOf('  function fracTri(s) {');
  const uiEnd = APP_SRC.indexOf('  function state91Html(', uiStart);
  const uiCtx = { console };
  vm.createContext(uiCtx);
  if (uiStart < 0 || uiEnd < 0) throw new Error('app.js 分型/91课状态函数定位失败');
  vm.runInContext(APP_SRC.slice(uiStart, uiEnd) + '\nthis.__ui = { fracTri, fracState, pen91 };', uiCtx);

  test('2026-12-25 收盘：12-10 顶(0.97)进入正式笔，末笔状态为向下笔而非顶分型确认', () => {
    const bars = fx.bars;
    expect(fx.meta.code).toBe('159995');
    expect(bars[bars.length - 1].d).toBe('2026-12-25');
    const r = CC.computeSummary(bars, 1);
    const st = CC.biStateNow(r);
    const tail = r.strokes.slice(-2).map(s => {
      const m = r.merged[s.i];
      return {
        i: s.i, kind: s.kind, px: s.kind === 'top' ? m.h : m.l,
        date: bars[s.kind === 'top' ? m.hiI : m.loI].d,
      };
    });
    expect(tail).toEqual([
      { i: 294, kind: 'bottom', px: 0.751, date: '2026-11-26' },
      { i: 302, kind: 'top', px: 0.97, date: '2026-12-10' },
    ]);
    expect(r.pendingBi).toEqual([]);
    expect(r.bis.length).toBe(r.strokes.length - 1);
    expect(r.bis[r.bis.length - 1].dir).toBe('up');
    expect(r.bis[r.bis.length - 1].hi).toBe(0.97);
    // 末端进行中笔只在 segBis 里补出，不写成正式笔
    expect(r.segBis.length).toBe(r.bis.length + 1);
    expect(r.segBis[r.segBis.length - 1].dir).toBe('down');
    expect(r.segBis[r.segBis.length - 1].lo).toBe(0.781);
    expect(st.dir).toBe('down');
    expect(st.kind).toBe('bottom');
    expect(st.stage).toBe('none');
    expect(st.turnConfirmed).toBe(true);
    expect(st.anchorI).toBe(302);
    expect(st.anchorDate).toBe('2026-12-10');
    expect(st.anchorPx).toBe(0.97);
    expect(st.peakPx).toBe(0.781);
    expect(st.peakDate).toBe('2026-12-25');
    expect(st.peakIsEnd).toBe(false);
    expect(st.turned).toBe(false);
    // 分型/状态文案同源：无顶分型构建/确认，91课为 (−1,1)＝向下笔延续中
    const ui = uiCtx.__ui;
    expect(ui.fracState(st)).toBeNull();
    const p = ui.pen91(st);
    expect(p.dir).toBe(-1);
    expect(p.phase).toBe(1);
    expect(p.code).toBe('(−1,1)');
  });
});

describe('⑨ 逆向缺口：共用合并K线不成笔，独立笔内的缺口仍可单独成段', () => {
  test('分型窗口共用合并K线时，即使笔方向跳空也不成笔；互不重叠才可成笔', () => {
    expect(CC.biGapOk({ i: 0, kind: 'top' }, { i: 1, kind: 'bottom' })).toBe(false);
    expect(CC.biGapOk({ i: 0, kind: 'top' }, { i: 2, kind: 'bottom' })).toBe(false);
    expect(CC.biGapOk({ i: 0, kind: 'bottom' }, { i: 1, kind: 'top' })).toBe(false);
    expect(CC.biGapOk({ i: 0, kind: 'bottom' }, { i: 1, kind: 'top' })).toBe(false);
    expect(CC.biGapOk({ i: 0, kind: 'bottom' }, { i: 2, kind: 'top' })).toBe(false);
    expect(CC.biGapOk({ i: 0, kind: 'bottom' }, { i: 3, kind: 'top' })).toBe(true);
  });

  test('相邻顶底跳空时不强连，独立顶底成笔后缺口仍可位于该笔内', () => {
    const bars = zigzag([10, 11, 10.5, 13], 4);
    const extra = [
      { o: 8.5, c: 8.7, h: 8.8, l: 8.4 },
      { o: 8.7, c: 9.5, h: 9.6, l: 8.6 },
      { o: 9.5, c: 10.2, h: 10.3, l: 9.4 },
      { o: 10.2, c: 10.0, h: 10.5, l: 9.9 },
      { o: 10.0, c: 9.8, h: 10.1, l: 9.7 },
      { o: 9.8, c: 9.6, h: 9.9, l: 9.5 },
      { o: 9.6, c: 9.4, h: 9.7, l: 9.3 },
    ];
    extra.forEach((e, i) => bars.push({
      d: '2026-01-10 ' + String(9 + Math.floor(i / 4)).padStart(2, '0') + ':' + String((i % 4) * 15).padStart(2, '0'),
      ...e, v: 1000 + i,
    }));
    const r = CC.computeSummary(bars, 1);
    expect(r.strokes.some(p => p.i === 9)).toBe(false);
    expect(r.strokes.every((p, k) => !k || p.i - r.strokes[k - 1].i >= 3)).toBe(true);
    const down = r.bis.find(b => b.dir === 'down' && b.lo < 8.5);
    expect(!!down).toBe(true);
    const m = r.merged.slice(down.s, down.e + 1);
    expect(m.slice(1).some((q, k) => q.h < m[k].l)).toBe(true);
    expect(Array.isArray(r.biZs)).toBe(true);
    expect(Array.isArray(r.biBS)).toBe(true);
    expect(Array.isArray(r.segBS)).toBe(true);
  });

  test('逆向缺口笔紧接前段且突破前段时独立成段', () => {
    const rows = [
      ['up', 10, 11], ['down', 10.5, 11], ['up', 10.5, 13], ['down', 8, 13],
    ];
    const bis = rows.map(([dir, lo, hi], i) => ({ dir, lo, hi, s: i * 4, e: (i + 1) * 4 }));
    const m = Array.from({ length: 30 }, () => ({ h: 12, l: 10 }));
    m[12] = { h: 13, l: 10 };
    m[13] = { h: 8, l: 6 };
    const segs = CC.buildSegments(bis, m);
    expect(segs.length).toBe(2);
    expect(segs[0].start).toBe(0);
    expect(segs[0].end).toBe(2);
    expect(segs[0].dir).toBe('up');
    expect(segs[1].start).toBe(3);
    expect(segs[1].end).toBe(3);
    expect(segs[1].dir).toBe('down');
    expect(segs[1].gap).toBe(true);
    expect(segs[1].case).toBe('alone');
    expect(segs[1].level).toBe(2);
    expect(segs.inv.hard.length).toBe(0);
  });

  test('未突破前段极值的逆向缺口笔不得独立成段', () => {
    const rows = [
      ['up', 10, 11], ['down', 10.5, 11], ['up', 10.5, 13], ['down', 10.5, 13],
    ];
    const bis = rows.map(([dir, lo, hi], i) => ({ dir, lo, hi, s: i * 4, e: (i + 1) * 4 }));
    const m = Array.from({ length: 30 }, () => ({ h: 12, l: 10 }));
    m[12] = { h: 13, l: 10 };
    m[13] = { h: 9, l: 8 };
    const segs = CC.buildSegments(bis, m);
    expect(segs.filter(s => s.case === 'alone').length).toBe(0);
  });
});

describe('⑩ 背驰口径：盘整、类趋势、类盘整', () => {
  const mk = (dir, hi, lo, sK, eK, area) => ({
    dir, hi, lo, sK, eK, pw: { area }, level: 1, pending: false,
  });
  const makeM = (len, ranges) => {
    const M = Array.from({ length: len }, () => ({ dif: 0, hist: 0 }));
    for (const [it, sign] of ranges) {
      for (let k = it.sK; k <= it.eK; k++) M[k].hist = sign;
    }
    return M;
  };

  test('盘整背驰：单中枢比较 b 与 a，不要求离开段创新极值', () => {
    const items = [
      mk('up', 14, 10, 0, 5, 6),
      mk('down', 11, 10, 10, 11, 1),
      mk('up', 11.5, 10.2, 12, 13, 1),
      mk('down', 11.2, 10.4, 14, 15, 1),
      mk('up', 13.5, 10.5, 20, 23, 4),
    ];
    const M = makeM(100, [[items[0], 1], [items[4], 1]]);
    const pairs = CC.buildBeiPairs(items, M, []);
    expect(pairs.some(p => p.c === 4 && p.a === 0 && p.verdict.kind === '盘整背驰')).toBe(true);
    expect(pairs.find(p => p.c === 4 && p.verdict.kind === '盘整背驰').verdict.basis.newExtreme).toBe(false);
  });

  test('多中枢趋势中的离开段不降级为盘整背驰', () => {
    const items = [
      mk('down', 12, 10, 0, 0, 1),
      mk('up', 12, 10, 10, 11, 1),
      mk('down', 12, 10, 12, 13, 1),
      mk('up', 12, 10, 14, 15, 1),
      mk('down', 14, 11, 40, 45, 6),
      mk('up', 15, 13, 50, 51, 1),
      mk('down', 15, 13, 52, 53, 1),
      mk('up', 15, 13, 54, 55, 1),
      mk('up', 20, 14, 80, 83, 4),
    ];
    const M = makeM(100, [[items[0], -1], [items[4], -1], [items[8], 1]]);
    const pairs = CC.buildBeiPairs(items, M, []);
    expect(pairs.some(p => p.c === 8 && p.verdict.kind === '趋势背驰')).toBe(false);
    expect(pairs.some(p => p.c === 8 && p.verdict.kind === '盘整背驰')).toBe(false);
  });

  test('盘整背驰只对未完成段使用面积外推，完成段不乘 2', () => {
    const items = [
      mk('up', 14, 10, 0, 5, 6),
      mk('down', 11, 10, 10, 11, 1),
      mk('up', 11.5, 10.2, 12, 13, 1),
      mk('down', 11.2, 10.4, 14, 15, 1),
      mk('up', 13.5, 10.5, 26, 29, 4),
    ];
    const M = makeM(30, [[items[0], 1], [items[4], 1]]);
    const pairs = CC.buildBeiPairs(items, M, []);
    expect(pairs.some(p => p.c === 4 && p.verdict.kind === '盘整背驰')).toBe(true);
  });

  test('类盘整背驰：三段比较 c 与 a，中间段必须反向，不要求创新极值', () => {
    const items = [
      mk('up', 14, 10, 0, 5, 6),
      mk('down', 11, 10.5, 10, 11, 1),
      mk('up', 13, 10.5, 20, 23, 4),
    ];
    const M = makeM(40, [[items[0], 1], [items[2], 1]]);
    expect(CC.buildBeiPairs(items, M, []).some(p => p.c === 2 && p.verdict.kind === '类盘整背驰')).toBe(true);
    items[1].dir = 'up';
    expect(CC.buildBeiPairs(items, M, []).some(p => p.c === 2 && p.verdict.kind === '类盘整背驰')).toBe(false);
  });

  test('类趋势背驰：五段两个反向类中枢，比较同向离开段 c 与 e', () => {
    const items = [
      mk('up', 14, 9, 0, 5, 6),
      mk('down', 11, 10, 10, 11, 1),
      mk('up', 14, 10, 20, 25, 6),
      mk('down', 13, 12, 30, 31, 1),
      mk('up', 13.5, 11.5, 40, 43, 4),
    ];
    const M = makeM(50, [[items[0], 1], [items[2], 1], [items[4], 1]]);
    const pairs = CC.buildBeiPairs(items, M, []);
    const p = pairs.find(x => x.c === 4 && x.verdict.kind === '类趋势背驰');
    expect(!!p).toBe(true);
    expect(p.a).toBe(2);
    expect(p.five).toBe(false);
    expect(Math.abs(p.read.rArea - 4 / 6) < 1e-9).toBe(true);
    expect(pairs.some(x => x.c === 4 && x.verdict.kind === '盘整背驰')).toBe(false);
  });
});

/* ============================== ⑪ app 历史快照与走势重建回归 ============================== */
describe('⑪ app 历史快照与走势重建回归', () => {
  const APP_SRC = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
  const VER = (/window\.__CHAN_VER\s*=\s*'([^']+)'/.exec(APP_SRC) || [])[1] || '';
  const HISTORY_SRC = (() => {
    const s = APP_SRC.indexOf('  const BS_HISTORY_PREFIX =');
    const e = APP_SRC.indexOf('  function applyComputed(', s);
    const b = APP_SRC.indexOf('  function barTimeKey(d) {', s);
    const be = APP_SRC.indexOf('  // 两段 K 线按时间键去重合并', b);
    if (s < 0 || e < 0 || b < 0 || be < 0) throw new Error('app.js 历史快照代码定位失败');
    return APP_SRC.slice(s, e) + '\n' + APP_SRC.slice(b, be);
  })();
  function makeStore() {
    const map = new Map();
    return {
      map,
      getItem(k) { return map.has(k) ? map.get(k) : null; },
      setItem(k, v) { map.set(k, String(v)); },
      removeItem(k) { map.delete(k); },
    };
  }
  function loadHistoryApp(store, opts) {
    opts = opts || {};
    const ver = opts.ver || VER;
    const chan = opts.algo != null ? Object.assign({}, CC, { CHAN_ALGO_VER: opts.algo }) : CC;
    const ctx = {
      console, localStorage: store,
      fqMode: 0, dsrcMode: 'auto', lastDataMeta: null,
    };
    if (!opts.noChanCore) ctx.ChanCore = chan;
    if (!opts.noWindow) ctx.window = { __CHAN_VER: ver };
    vm.createContext(ctx);
    vm.runInContext(HISTORY_SRC, ctx, { filename: 'app.js#history' });
    return ctx;
  }
  const DATA = { code: '000001', market: 1, cat: 'index', period: '4', source: '东财' };
  const PIVOTS = (() => {
    const base = [10, 12, 11, 13.5, 12, 14, 11.5, 15, 13, 16, 12, 14.5, 11, 13.5, 10, 12.5];
    const out = [];
    for (let i = 0; i < 4; i++) for (const x of base) out.push(x + (i % 2 ? 0.2 * i : 0));
    return out;
  })();
  const BARS = zigzag(PIVOTS, 4);

  test('computeSummary(..., {segmentHistory}) 全链路恢复并返回可用 segParts', () => {
    const r = CC.computeSummary(BARS, 1);
    expect(r.segmentHistory.length > 0).toBe(true);
    expect(r.segParts.length).toBe(r.segments.length);
    const r2 = CC.computeSummary(BARS, 1, { segmentHistory: r.segmentHistory });
    expect(r2.segmentHistoryReady).toBe(true);
    expect(r2.segments.length).toBe(r.segments.length);
    // 同一行情仅启用历史恢复，不应改变已完成线段及末端进行中段的边界。
    expect(r2.segments.map(s => [s.start, s.end, s.dir, s.case, s.level || 2, !!s.prov]))
      .toEqual(r.segments.map(s => [s.start, s.end, s.dir, s.case, s.level || 2, !!s.prov]));
    // 冻结边界之后的首段也必须与完整笔序列的判定一致，不能因后缀局部重算丢失前段上下文。
    const frozenEnd = r.segments[r.segmentHistory.length - 1].end;
    expect(r2.segments.filter(s => s.start > frozenEnd)
      .map(s => [s.start, s.end, s.dir, s.case, s.level || 2, !!s.prov]))
      .toEqual(r.segments.filter(s => s.start > frozenEnd)
        .map(s => [s.start, s.end, s.dir, s.case, s.level || 2, !!s.prov]));
    expect(r2.pendingSeg).toEqual(r.pendingSeg);
    expect(r2.segParts.length).toBe(r2.segments.length);
    const p = r2.segParts[0];
    expect(Number.isFinite(p.sp) && Number.isFinite(p.ep) && Number.isFinite(p.hi) && Number.isFinite(p.lo)).toBe(true);
    expect(p.hiK != null && p.loK != null).toBe(true);
    expect(r2.tiers.plain.trends.length).toBe(r.tiers.plain.trends.length);
  });

  test('分批追加未来K线后，已冻结的历史线段记录保持不变', () => {
    const first = CC.computeSummary(BARS, 1);
    expect(first.segmentHistory.length).toBeGreaterThan(0);
    const last = BARS[BARS.length - 1];
    const extra = zigzag([last.c, last.c + 2.4, last.c - 1.8, last.c + 3.1], 4);
    const baseTime = Date.parse(String(last.d).replace(' ', 'T'));
    extra.forEach((b, i) => {
      const d = new Date(baseTime + (i + 1) * 15 * 60000);
      const pad = n => String(n).padStart(2, '0');
      b.d = d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-'
        + pad(d.getUTCDate()) + ' ' + pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes());
    });
    const extended = BARS.concat(extra);
    const second = CC.computeSummary(extended, 1, { segmentHistory: first.segmentHistory });
    expect(second.segmentHistoryReady).toBe(true);
    expect(second.segments.length).toBeGreaterThan(0);
    expect(second.segmentHistory.slice(0, first.segmentHistory.length))
      .toEqual(first.segmentHistory);
    first.segmentHistory.forEach((h, i) => {
      const before = first.segments[i];
      const after = second.segments[i];
      // 追加未来行情不能改变任何已冻结线段的笔区间、方向、划分类型或级别。
      expect([after.start, after.end, after.dir, after.case, after.level || 2, !!after.prov])
        .toEqual([before.start, before.end, before.dir, before.case, before.level || 2, !!before.prov]);
      // 冻结记录中的端点事实也必须逐项保持，不只比较段数或方向。
      expect(second.segmentHistory[i]).toEqual(h);
    });
  });

  test('同一起点身份的冻结线段级别事实冲突时阻断恢复', () => {
    const first = CC.computeSummary(BARS, 1);
    expect(first.segmentHistory.length).toBeGreaterThan(0);
    const conflicting = first.segmentHistory.map((h, i) => i === 0
      ? Object.assign({}, h, { level: (h.level || 2) + 1 }) : Object.assign({}, h));
    const second = CC.computeSummary(BARS, 1, { segmentHistory: conflicting });
    expect(second.segmentHistoryReady).toBe(false);
    expect(second.segmentHistory).toEqual([]);
  });

  test('冻结历史端点无法唯一映射时阻止本轮结果生效', () => {
    const first = CC.computeSummary(BARS, 1);
    expect(first.segmentHistory.length).toBeGreaterThan(0);
    const bad = first.segmentHistory.map((h, i) => i === 0
      ? Object.assign({}, h, { endDate: '2099-01-01 00:00' }) : Object.assign({}, h));
    const second = CC.computeSummary(BARS, 1, { segmentHistory: bad });
    expect(second.segmentHistoryReady).toBe(false);
    expect(second.segmentHistory).toEqual([]);
  });

  test('冻结线段端点按日期、价格和高低侧精确映射', () => {
    const first = CC.computeSummary(BARS, 1);
    expect(first.segmentHistory.length).toBeGreaterThan(0);
    first.segmentHistory.forEach(h => {
      expect(Number.isFinite(h.startPrice)).toBe(true);
      expect(Number.isFinite(h.endPrice)).toBe(true);
      expect(h.startSide === 'low' || h.startSide === 'high').toBe(true);
      expect(h.endSide === 'low' || h.endSide === 'high').toBe(true);
    });
    const changedPrice = first.segmentHistory.map((h, i) => i === 0
      ? Object.assign({}, h, { startPrice: h.startPrice + 0.01 }) : Object.assign({}, h));
    const restored = CC.computeSummary(BARS, 1, { segmentHistory: changedPrice });
    expect(restored.segmentHistoryReady).toBe(false);
  });

  test('freezeBSHistory 用 segParts 重建走势，t.trends 保持 dir/kind/p0/p1/p0K/p1K', () => {
    const r = CC.computeSummary(BARS, 1);
    const before = {};
    for (const k of ['plain', 'up9', 'expand']) before[k] = JSON.parse(JSON.stringify(r.tiers[k].trends || []));
    const app = loadHistoryApp(makeStore(), { ver: VER });
    app.freezeBSHistory(r, DATA, {});
    let checked = 0;
    for (const k of ['plain', 'up9', 'expand']) {
      const tr = r.tiers[k].trends || [];
      if (before[k].length) checked++;
      expect(tr.length).toBe(before[k].length);
      tr.forEach((t, i) => {
        expect(t.dir).toBe(before[k][i].dir);
        expect(t.kind).toBe(before[k][i].kind);
        expect(t.p0).toBe(before[k][i].p0);
        expect(t.p1).toBe(before[k][i].p1);
        expect(t.p0K).toBe(before[k][i].p0K);
        expect(t.p1K).toBe(before[k][i].p1K);
      });
    }
    expect(checked).toBeGreaterThan(0);
    const t = r.tiers.plain.trends[0];
    expect(t.dir === 'up' || t.dir === 'down').toBe(true);
    expect(t.p0 > 0 && t.p1 > 0).toBe(true);
    expect(Number.isInteger(t.p0K) && Number.isInteger(t.p1K)).toBe(true);
  });

  test('三套中枢档位买卖点历史独立保存并共享同一冻结线段身份', () => {
    const r = CC.computeSummary(BARS, 1);
    expect(r.segmentHistory.length).toBeGreaterThan(0);
    expect(r.segIt.length).toBe(r.segParts.length);
    const store = makeStore();
    const app = loadHistoryApp(store, { ver: VER });
    app.freezeSegmentHistory(r, DATA, {});
    const persisted = app.readSegmentHistory(DATA, {});
    const lastEnd = app.barTimeKey(persisted[persisted.length - 1].endDate);
    const boundaryK = BARS.findIndex(b => app.barTimeKey(b.d) === lastEnd);
    expect(boundaryK).toBeGreaterThan(0);

    // 三档的中枢和买卖点计算不同，但线段数组是同一套恢复结果。
    const tiers = { plain: 11.1, up9: 22.2, expand: 33.3 };
    const item = r.segIt[0];
    const eventK = item && item.sRaw;
    expect(Number.isInteger(eventK) && eventK <= boundaryK).toBe(true);
    for (const [tier, price] of Object.entries(tiers)) {
      expect(r.tiers[tier].segZs.every(z =>
        Number.isInteger(z.idxStart) && Number.isInteger(z.idxEnd)
          && z.idxStart >= 0 && z.idxEnd < r.segIt.length)).toBe(true);
      r.tiers[tier].segBS = [{
        type: 'B3', price, k: eventK, bi: 0,
        confirmK: boundaryK, confirmDate: BARS[boundaryK].d,
      }];
    }
    app.freezeBSHistory(r, DATA, {});

    const scopes = Object.keys(tiers).map(tier => app.bsHistoryScope(DATA, {}, tier, 2));
    expect(new Set(scopes).size).toBe(3);
    for (const [tier, price] of Object.entries(tiers)) {
      const key = 'chan.bs.history.v1:' + app.bsHistoryScope(DATA, {}, tier, 2);
      const payload = JSON.parse(store.getItem(key));
      expect(payload.records.length).toBe(1);
      expect(payload.records[0].price).toBe(price);
      expect(payload.records[0].segmentRef).toEqual({
        dir: item.dir,
        startDate: app.barTimeKey(BARS[item.sRaw].d),
        endDate: app.barTimeKey(BARS[item.eRaw].d),
      });
      // 同一套线段身份在不同档位中映射到同一个段索引，但历史信号本身不能串档。
      r.tiers[tier].segBS = [];
    }

    app.freezeBSHistory(r, DATA, {});
    for (const [tier, price] of Object.entries(tiers)) {
      const restored = r.tiers[tier].segBS.find(p => p.type === 'B3');
      expect(restored).toBeTruthy();
      expect(restored.price).toBe(price);
      expect(restored.bi).toBe(0);
    }
  });

  test('bsHistoryScope 对带/不带「· 历史K线」来源生成同一 scope', () => {
    const app = loadHistoryApp(makeStore(), { ver: VER });
    const a = app.bsHistoryScope(DATA, {}, 'plain', 2);
    const b = app.bsHistoryScope(Object.assign({}, DATA, { source: DATA.source + ' · 历史K线' }), {}, 'plain', 2);
    const c = app.bsHistoryScope(Object.assign({}, DATA, { source: DATA.source + '|历史K线 2026' }), {}, 'plain', 2);
    expect(b).toBe(a);
    expect(c).toBe(a);
    expect(app.segmentHistoryScope(DATA, {})).toBe(app.segmentHistoryScope(
      Object.assign({}, DATA, { source: DATA.source + ' · 历史K线' }), {}));
  });

  test('线段与买卖点历史在 data.cat 缺失时使用相同的行情类别回退', () => {
    const app = loadHistoryApp(makeStore(), { ver: VER });
    app.lastDataMeta = { cat: 'index' };
    const withoutCat = { code: '000001', market: 1, period: '4', source: '东财' };
    const withCat = Object.assign({}, withoutCat, { cat: 'index' });
    expect(app.segmentHistoryScope(withoutCat, {})).toBe(app.segmentHistoryScope(withCat, {}));
    expect(app.bsHistoryScope(withoutCat, {}, 'plain', 2))
      .toBe(app.bsHistoryScope(withCat, {}, 'plain', 2));
    expect(app.bsHistoryScope(withCat, {}, 'plain', 2))
      .not.toBe(app.bsHistoryScope(Object.assign({}, withCat, { cat: 'stock' }), {}, 'plain', 2));
  });

  test('线段快照按算法版本隔离：UI 版本不影响读取，新算法不覆盖旧快照', () => {
    const r = CC.computeSummary(BARS, 1);
    expect(CC.CHAN_ALGO_VER).toBe('3');
    expect(typeof CC.CHAN_ALGO_VER).toBe('string');
    const store = makeStore();
    const app = loadHistoryApp(store, { ver: VER });
    expect(app.chanAlgoVer()).toBe(CC.CHAN_ALGO_VER);
    const legacyRaw = JSON.stringify({ v: 1, ver: CC.CHAN_ALGO_VER, records: [{ startDate: '2025-01-01 09:30', endDate: '2025-01-01 10:00', dir: 'up', case: 'nogap', level: 2 }] });
    const legacyKeyV1 = 'chan.segment.history.v1:' + app.segmentHistoryScope(DATA, {});
    const legacyKeyV2 = 'chan.segment.history.v2:' + app.segmentHistoryScope(DATA, {})
      + '|algo=' + encodeURIComponent(CC.CHAN_ALGO_VER);
    const oldAlgoKey = app.segmentHistoryStorageKey(DATA, {}, '1');
    const oldAlgoRaw = JSON.stringify({ v: 2, ver: '1', records: [{ startDate: '2024-01-01', endDate: '2024-01-02', dir: 'up', case: 'gap', level: 2 }] });
    const prevAlgoKey = app.segmentHistoryStorageKey(DATA, {}, '2');
    const prevAlgoRaw = JSON.stringify({ v: 2, ver: '2', records: [{ startDate: '2024-06-01', endDate: '2024-06-02', dir: 'down', case: 'nogap', level: 2 }] });
    store.setItem(legacyKeyV1, legacyRaw);
    store.setItem(legacyKeyV2, legacyRaw);
    store.setItem(oldAlgoKey, oldAlgoRaw);
    store.setItem(prevAlgoKey, prevAlgoRaw);
    app.freezeSegmentHistory(r, DATA, {});
    expect(store.map.get(legacyKeyV1)).toBe(legacyRaw);
    expect(store.map.get(legacyKeyV2)).toBe(legacyRaw);
    expect(store.map.get(oldAlgoKey)).toBe(oldAlgoRaw);
    expect(store.map.get(prevAlgoKey)).toBe(prevAlgoRaw);
    const key = app.segmentHistoryStorageKey(DATA, {}, CC.CHAN_ALGO_VER);
    const p1 = JSON.parse(store.map.get(key));
    expect(key.indexOf('chan.segment.history.v3:')).toBe(0);
    expect(p1.v).toBe(2);
    expect(p1.ver).toBe(CC.CHAN_ALGO_VER);
    expect(p1.records.length).toBe(r.segmentHistory.length);
    expect(app.readSegmentHistory(DATA, {}).length).toBe(p1.records.length);
    const firstRec = Object.assign({}, p1.records[0], { case: 'gap' });
    p1.records[0] = firstRec;
    store.setItem(key, JSON.stringify(p1));
    app.freezeSegmentHistory(r, DATA, {});
    const kept = JSON.parse(store.map.get(key)).records
      .find(h => h.startDate === firstRec.startDate && h.dir === firstRec.dir);
    expect(kept.case).toBe('gap');
    // 无关 UI 版本递增：同一算法快照仍可读，且旧记录不被覆盖
    const appUI = loadHistoryApp(store, { ver: 'v-test-next' });
    expect(appUI.readSegmentHistory(DATA, {}).length).toBe(p1.records.length);
    appUI.freezeSegmentHistory(r, DATA, {});
    expect(JSON.parse(store.map.get(key)).records
      .find(h => h.startDate === firstRec.startDate && h.dir === firstRec.dir).case).toBe('gap');
    // 算法版本变化：写入新键，旧算法快照原样保留
    const appAlgo = loadHistoryApp(store, { ver: VER, algo: 'test-algo-next' });
    expect(appAlgo.readSegmentHistory(DATA, {}).length).toBe(0);
    appAlgo.freezeSegmentHistory(r, DATA, {});
    const nextKey = appAlgo.segmentHistoryStorageKey(DATA, {}, 'test-algo-next');
    const p2 = JSON.parse(store.map.get(nextKey));
    expect(p2.ver).toBe('test-algo-next');
    expect(p2.records.length).toBe(r.segmentHistory.length);
    expect(JSON.parse(store.map.get(key)).records[0].case).toBe('gap');
  });

  test('BS 快照同样绑定算法版本，UI 版本变化保留、算法版本变化重建', () => {
    const r = CC.computeSummary(BARS, 1);
    const store = makeStore();
    const app = loadHistoryApp(store, { ver: VER });
    app.freezeBSHistory(r, DATA, {});
    const keys = [...store.map.keys()].filter(k => k.indexOf('chan.bs.history.v1:') === 0);
    expect(keys.length > 0).toBe(true);
    for (const k of keys) expect(JSON.parse(store.map.get(k)).ver).toBe(CC.CHAN_ALGO_VER);
    const key = keys.find(k => /\|plain\|1$/.test(k)) || keys[0];
    const payload = JSON.parse(store.map.get(key));
    payload.records = [{
      type: 'B3', price: 1.23,
      eventDate: app.barTimeKey(BARS[0].d), confirmDate: app.barTimeKey(BARS[1].d),
    }];
    store.setItem(key, JSON.stringify(payload));
    const appUI = loadHistoryApp(store, { ver: 'v-test-next' });
    appUI.freezeBSHistory(r, DATA, {});
    expect(JSON.parse(store.map.get(key)).records.some(p => p.price === 1.23)).toBe(true);
    const appAlgo = loadHistoryApp(store, { ver: VER, algo: 'test-algo-next' });
    appAlgo.freezeBSHistory(CC.computeSummary(BARS, 1), DATA, {});
    const after = JSON.parse(store.map.get(key));
    expect(after.ver).toBe('test-algo-next');
    expect(after.records.some(p => p.price === 1.23)).toBe(false);
  });

  test('公共端点存在多段候选时，冻结信号用所属线段身份恢复 bi', () => {
    const store = makeStore();
    const app = loadHistoryApp(store, { ver: VER });
    const bars = [];
    for (let i = 0; i < 10; i++) {
      const d = new Date(Date.UTC(2026, 0, 1, 0, i));
      const pad = n => String(n).padStart(2, '0');
      bars.push({ d: d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-'
        + pad(d.getUTCDate()) + ' ' + pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()) });
    }
    // 两段共享同一高点及原始K线，单凭信号极值无法判断历史信号属于哪一段。
    const segments = [
      { dir: 'up', sRaw: 0, eRaw: 5, hiXRaw: 5, hiX: 20, loXRaw: 0, loX: 10 },
      { dir: 'down', sRaw: 5, eRaw: 9, hiXRaw: 5, hiX: 20, loXRaw: 9, loX: 12 },
    ];
    const scope = 'test-ambiguous-shared-endpoint';
    const signal = { type: 'S3', price: 20, k: 5, bi: 1, confirmK: 8 };
    const first = app.freezeBSHistoryArray([signal], bars, scope, 2, 9, segments);
    expect(first.find(p => p.type === 'S3').bi).toBe(1);
    const key = 'chan.bs.history.v1:' + scope;
    const payload = JSON.parse(store.getItem(key));
    expect(payload.records[0].segmentRef).toEqual({
      dir: 'down',
      startDate: app.barTimeKey(bars[5].d),
      endDate: app.barTimeKey(bars[9].d),
    });

    // 向前加载两根K线后，原始索引整体平移；实时 source 不再生成该信号时，
    // 仍应通过线段起止日期身份恢复原 bi，而不是依赖旧数组下标或公共端点猜测。
    const prefix = [
      { d: '2025-12-31 23:58' },
      { d: '2025-12-31 23:59' },
    ];
    const shiftedBars = prefix.concat(bars);
    const shiftedSegments = segments.map(item => Object.assign({}, item, {
      sRaw: item.sRaw + 2, eRaw: item.eRaw + 2,
      hiXRaw: item.hiXRaw + 2, loXRaw: item.loXRaw + 2,
    }));
    const liveReclassified = [{ type: 'S3', price: 20, k: 7, bi: 0, confirmK: 10 }];
    const restored = app.freezeBSHistoryArray(liveReclassified, shiftedBars, scope, 2, 11, shiftedSegments);
    expect(restored.find(p => p.type === 'S3').bi).toBe(1);

    // 若冻结所属线段已不在当前窗口中，即使实时重算给出其他 bi，也不能借用该 bi 猜测归属。
    const missingOwner = app.freezeBSHistoryArray(liveReclassified, shiftedBars, scope, 2, 11, [
      Object.assign({}, shiftedSegments[0], { sRaw: 0, eRaw: 1 }),
    ]);
    const unmappedSignal = missingOwner.find(p => p.type === 'S3');
    expect(unmappedSignal.bi).toBe(null);

    // 把真实恢复出的 bi=null 信号送入走势重建，验证 k 与 segIt.eRaw 同为原始K线索引：
    // 事件发生在边界之后时参与 rev3；落在边界上时不猜测为边界之后。
    const trendItems = [];
    let price = 10;
    for (let i = 0; i < 9; i++) {
      const next = price + (i % 2 ? -0.2 : 0.2);
      trendItems.push({
        dir: next >= price ? 'up' : 'down',
        sp: price, ep: next, hi: Math.max(price, next), lo: Math.min(price, next),
        eRaw: i,
      });
      price = next;
    }
    trendItems[7] = Object.assign({}, trendItems[7], { lo: 12, hi: 13 });
    const z1 = { idxStart: 1, idxEnd: 3, ZD: 8.8, ZG: 9.2, DD: 8.6, GG: 9.4 };
    const z2 = { idxStart: 4, idxEnd: 6, ZD: 10, ZG: 10.4, DD: 9.8, GG: 10.6,
      endBy: 'B3', stopIdx: 7 };
    const beis = [{ c: 6, dir: 'up', verdict: { kind: '趋势背驰' } }];
    const afterBoundary = CC.buildTrends([z1, z2], trendItems, 3,
      { beis, bs: [unmappedSignal], items: trendItems });
    expect(afterBoundary[0].ended).toBe(true);
    const atBoundary = CC.buildTrends([z1, z2], trendItems, 3,
      { beis, bs: [Object.assign({}, unmappedSignal, { k: 6 })], items: trendItems });
    expect(atBoundary[0].ended).toBe(false);
  });

  test('BS 快照在 2999/3000/3001 条边界保留最近记录并按日期恢复', () => {
    const pad = n => String(n).padStart(2, '0');
    const dateAt = i => {
      const d = new Date(Date.UTC(2026, 0, 1, 0, i));
      return d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-'
        + pad(d.getUTCDate()) + ' ' + pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes());
    };
    for (const count of [2999, 3000, 3001]) {
      const store = makeStore();
      const app = loadHistoryApp(store, { ver: VER });
      const bars = Array.from({ length: count }, (_, i) => ({ d: dateAt(i) }));
      const signals = bars.map((_, i) => ({ type: 'B3', price: 10 + i / 1000, k: i, confirmK: i }));
      const scope = 'test-bs-cap-' + count;
      const result = app.freezeBSHistoryArray(signals, bars, scope, 1, -1, []);
      const payload = JSON.parse(store.getItem('chan.bs.history.v1:' + scope));
      const firstKept = Math.max(0, count - 3000);
      expect(payload.records.length).toBe(Math.min(count, 3000));
      expect(payload.records[0].eventDate).toBe(app.barTimeKey(bars[firstKept].d));
      expect(payload.records[payload.records.length - 1].eventDate).toBe(app.barTimeKey(bars[count - 1].d));
      expect(result.length).toBe(Math.min(count, 3000));
      expect(result[0].k).toBe(firstKept);
      expect(result[result.length - 1].k).toBe(count - 1);

      if (count === 3001) {
        const frozen = payload.records[0];
        const reloaded = app.freezeBSHistoryArray([
          Object.assign({}, signals[1], { price: 999 }), signals[0],
        ], bars, scope, 1, -1, []);
        const after = JSON.parse(store.getItem('chan.bs.history.v1:' + scope)).records;
        expect(after.length).toBe(3000);
        expect(after[0]).toEqual(frozen);
        expect(reloaded.find(p => p.k === 1).price).toBe(signals[1].price);
      }
    }
  });

  test('滚动窗口下旧冻结记录保留，恢复失败时不写入新快照', () => {
    const r = CC.computeSummary(BARS, 1);
    const store = makeStore();
    const app = loadHistoryApp(store, { ver: VER });
    const key = app.segmentHistoryStorageKey(DATA, {}, CC.CHAN_ALGO_VER);
    const old = {
      startDate: '1900-01-01 09:30', endDate: '1900-01-01 10:00',
      startPrice: 10, endPrice: 12, startSide: 'low', endSide: 'high',
      dir: 'up', case: 'nogap', level: 2,
    };
    store.setItem(key, JSON.stringify({ v: 2, ver: CC.CHAN_ALGO_VER, records: [old] }));
    app.freezeSegmentHistory(r, DATA, {});
    const afterWindowUpdate = store.getItem(key);
    const records = JSON.parse(afterWindowUpdate).records;
    expect(records.some(record => JSON.stringify(record) === JSON.stringify(old))).toBe(true);

    const blocked = Object.assign({}, r, { segmentHistoryReady: false, segmentHistory: [] });
    app.freezeSegmentHistory(blocked, DATA, {});
    expect(store.getItem(key)).toBe(afterWindowUpdate);
  });

  test('线段快照在 2999/3000/3001 条边界裁剪最近记录且不改写冻结值', () => {
    const dateAt = i => new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString().slice(0, 16).replace('T', ' ');
    for (const count of [2999, 3000, 3001]) {
      const store = makeStore();
      const app = loadHistoryApp(store, { ver: VER });
      const key = app.segmentHistoryStorageKey(DATA, {}, CC.CHAN_ALGO_VER);
      const records = Array.from({ length: count }, (_, i) => ({
        startDate: dateAt(i), endDate: dateAt(i), startPrice: 10, endPrice: 11 + i / 1000,
        startSide: 'low', endSide: 'high', dir: 'up', case: 'nogap', level: 2,
      }));
      app.freezeSegmentHistory({ segmentHistoryReady: true, segmentHistory: records }, DATA, {});
      const saved = JSON.parse(store.getItem(key)).records;
      const firstKept = Math.max(0, count - 3000);
      expect(saved.length).toBe(Math.min(count, 3000));
      expect(saved[0].startDate).toBe(records[firstKept].startDate);
      expect(saved[saved.length - 1].startDate).toBe(records[count - 1].startDate);
      expect(app.readSegmentHistory(DATA, {}).length).toBe(Math.min(count, 3000));

      if (count === 3001) {
        const frozen = saved[0];
        app.freezeSegmentHistory({ segmentHistoryReady: true, segmentHistory: [
          Object.assign({}, records[1], { case: 'gap', endPrice: 999 }), records[0],
        ] }, DATA, {});
        const after = JSON.parse(store.getItem(key)).records;
        expect(after.length).toBe(3000);
        expect(after[0]).toEqual(frozen);
      }
    }
  });

  test('分批追加未来K线不改写首次冻结的 BS 记录', () => {
    const dateAt = i => new Date(Date.UTC(2026, 1, 1, 0, i)).toISOString().slice(0, 16).replace('T', ' ');
    const bars = Array.from({ length: 4 }, (_, i) => ({ d: dateAt(i) }));
    const extended = Array.from({ length: 6 }, (_, i) => ({ d: dateAt(i) }));
    const original = { type: 'B3', price: 12.34, k: 1, confirmK: 2 };
    const future = { type: 'S3', price: 13.5, k: 5, confirmK: 5 };
    const batchStore = makeStore(), oneShotStore = makeStore();
    const batchApp = loadHistoryApp(batchStore, { ver: VER });
    const oneShotApp = loadHistoryApp(oneShotStore, { ver: VER });
    const scope = 'test-bs-future-append';
    batchApp.freezeBSHistoryArray([original], bars, scope, 1, -1, []);
    const appended = batchApp.freezeBSHistoryArray([
      Object.assign({}, original, { price: 99 }), future,
    ], extended, scope, 1, -1, []);
    const oneShot = oneShotApp.freezeBSHistoryArray([original, future], extended, scope, 1, -1, []);
    const batchFrozen = appended.find(p => p.type === 'B3' && p.k === 1);
    const fullFrozen = oneShot.find(p => p.type === 'B3' && p.k === 1);
    expect([batchFrozen.type, batchFrozen.price, batchFrozen.k, batchFrozen.confirmK, batchFrozen.confirmDate])
      .toEqual([fullFrozen.type, fullFrozen.price, fullFrozen.k, fullFrozen.confirmK, fullFrozen.confirmDate]);
    expect(batchFrozen.price).toBe(original.price);
    expect(appended.find(p => p.type === 'S3').k).toBe(5);
  });

  test('分批追加未来K线不改写首次冻结的线段记录', () => {
    const dateAt = i => new Date(Date.UTC(2026, 1, 1, 0, i)).toISOString().slice(0, 16).replace('T', ' ');
    const first = { startDate: dateAt(1), endDate: dateAt(2), startPrice: 12, endPrice: 10,
      startSide: 'high', endSide: 'low', dir: 'down', case: 'gap2', prov: false, level: 2 };
    const future = { startDate: dateAt(4), endDate: dateAt(5), startPrice: 11, endPrice: 13,
      startSide: 'low', endSide: 'high', dir: 'up', case: 'nogap', prov: false, level: 3 };
    const batchStore = makeStore(), oneShotStore = makeStore();
    const batchApp = loadHistoryApp(batchStore, { ver: VER });
    const oneShotApp = loadHistoryApp(oneShotStore, { ver: VER });
    batchApp.freezeSegmentHistory({ segmentHistoryReady: true, segmentHistory: [first] }, DATA, {});
    batchApp.freezeSegmentHistory({ segmentHistoryReady: true, segmentHistory: [
      Object.assign({}, first, { endPrice: 99, case: 'nogap' }), future,
    ] }, DATA, {});
    oneShotApp.freezeSegmentHistory({ segmentHistoryReady: true, segmentHistory: [first, future] }, DATA, {});
    const batch = batchApp.readSegmentHistory(DATA, {});
    const oneShot = oneShotApp.readSegmentHistory(DATA, {});
    const batchFrozen = batch.find(h => h.startDate === first.startDate);
    const fullFrozen = oneShot.find(h => h.startDate === first.startDate);
    expect([batchFrozen.startDate, batchFrozen.endDate, batchFrozen.dir, batchFrozen.startPrice,
      batchFrozen.endPrice, batchFrozen.case, batchFrozen.prov, batchFrozen.level])
      .toEqual([fullFrozen.startDate, fullFrozen.endDate, fullFrozen.dir, fullFrozen.startPrice,
        fullFrozen.endPrice, fullFrozen.case, fullFrozen.prov, fullFrozen.level]);
    expect(batchFrozen.endPrice).toBe(first.endPrice);
    expect(batch.some(h => h.startDate === future.startDate)).toBe(true);
  });

  test('快照配额写入失败保留已有线段和 BS 快照', () => {
    const store = makeStore();
    const app = loadHistoryApp(store, { ver: VER });
    const segKey = app.segmentHistoryStorageKey(DATA, {}, CC.CHAN_ALGO_VER);
    const oldSeg = { startDate: '2025-01-01 09:30', endDate: '2025-01-01 10:00',
      startPrice: 10, endPrice: 12, startSide: 'low', endSide: 'high', dir: 'up', case: 'nogap', level: 2 };
    const segRaw = JSON.stringify({ v: 2, ver: CC.CHAN_ALGO_VER, records: [oldSeg] });
    const bars = [{ d: '2026-02-01 09:30' }, { d: '2026-02-01 09:31' }];
    const bsKey = 'chan.bs.history.v1:test-quota';
    const oldBS = { type: 'B3', price: 10, eventDate: app.barTimeKey(bars[0].d), confirmDate: app.barTimeKey(bars[0].d) };
    const bsRaw = JSON.stringify({ v: 1, ver: CC.CHAN_ALGO_VER, records: [oldBS] });
    store.setItem(segKey, segRaw);
    store.setItem(bsKey, bsRaw);
    const set = store.setItem.bind(store);
    store.setItem = (key, value) => {
      if (key === segKey || key === bsKey) throw new Error('quota');
      set(key, value);
    };
    app.freezeSegmentHistory({ segmentHistoryReady: true, segmentHistory: [
      { startDate: '2026-02-01 09:30', endDate: '2026-02-01 09:31', dir: 'down', case: 'gap2', level: 2 },
    ] }, DATA, {});
    app.freezeBSHistoryArray([{ type: 'S3', price: 11, k: 1, confirmK: 1 }], bars, 'test-quota', 1, -1, []);
    expect(store.getItem(segKey)).toBe(segRaw);
    expect(store.getItem(bsKey)).toBe(bsRaw);
  });

  test('无 window / 旧核心环境下算法版本安全回退', () => {
    const r = CC.computeSummary(BARS, 1);
    const store = makeStore();
    const app = loadHistoryApp(store, { noWindow: true });
    expect(app.chanAlgoVer()).toBe(CC.CHAN_ALGO_VER);
    let threw = false;
    try { app.freezeSegmentHistory(r, DATA, {}); } catch (e) { threw = true; }
    expect(threw).toBe(false);
    expect(app.readSegmentHistory(DATA, {}).length).toBe(r.segmentHistory.length);
    const bare = loadHistoryApp(makeStore(), { noWindow: true, noChanCore: true });
    expect(bare.chanAlgoVer()).toBe(CC.CHAN_ALGO_VER);
  });

  test('线段快照存储异常时静默降级不影响主流程', () => {
    const r = CC.computeSummary(BARS, 1);
    const bad = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); } };
    const app = loadHistoryApp(bad, { ver: VER });
    expect(app.readSegmentHistory(DATA, {})).toEqual([]);
    let threw = false;
    try { app.freezeSegmentHistory(r, DATA, {}); } catch (e) { threw = true; }
    expect(threw).toBe(false);
  });
});
