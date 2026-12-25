/* notify_scan.js — 后台通知扫描的计算核（服务器每分钟调用一次 Node）
 *
 * 输入(stdin JSON): { stocks: [ { key, stock, period, pname, code, name, tier, bars:[{d,o,h,l,c,v}] } ] }
 * 输出(stdout JSON): { algoVersion, results: [ { key, stock, period, events: [ { key, cats, body, sig, dir, at, event_at, confirm_at, fresh_at, seq, pending } ] } ] }
 * （一只股票 × 一个周期算一条；key = 信号|方向|触发K线时间|K线序号，server.py 再按股票、周期分组）
 *
 * 口径必须与主图一致：缠论结构用 chan.js 的 computeSummary；同级别分解（opPair/opDecide）
 * 从 app.js 原样搬来（那段依赖 bis/merged/bars/macd 四个全局，这里改为闭包入参）。
 * 只做计算，不发通知、不读配置；要不要推送由 server.py 按「自选通知设置 + 8 个开关」决定。
 */
'use strict';
const path = require('path');
// chan.js 是浏览器脚本（末尾检测 window），Node 下补一个全局 window 再加载，ChanCore 挂到 global。
global.window = global;
require(path.join(__dirname, 'chan.js'));
const CC = global.ChanCore;

const BS_NOTIFY = { B1: ['b1'], BP: ['b1'], B2: ['b2'], B23: ['b2', 'b3'], B3: ['b3'],
  S1: ['s1'], SP: ['s1'], S2: ['s2'], S23: ['s2', 's3'], S3: ['s3'] };
const BS_TXT = { B1: '一买', BP: '盘整背驰一买', B2: '二买', B23: '二买/三买重合',
  B3: '三买', S1: '一卖', SP: '盘整背驰一卖', S2: '二卖', S23: '二卖/三卖重合', S3: '三卖' };

function barTime(v) {
  const m = String(v || '').trim().match(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?/);
  if (!m) return '';
  const z = n => String(n).padStart(2, '0');
  return m[1] + '-' + z(m[2]) + '-' + z(m[3]) + ' ' + z(m[4] || 0) + ':' + z(m[5] || 0);
}

// 与页面同口径：沪市基金 5xxxxx、深市基金 15/16/18xxxx、沪深债券/可转债/回购 11xxxx–18xxxx、
// 沪市 B 股 900xxx 固定三位；其余标的保持原按价位分档的格式不变。
function priceDp(code) {
  const c = String(code == null ? '' : code).trim()
    .replace(/^(sh|sz|bj)/i, '').replace(/\..*$/, '').replace(/[^0-9]/g, '');
  return (/^5\d{5}$/.test(c) || /^1[1-8]\d{4}$/.test(c) || /^900\d{3}$/.test(c)) ? 3 : 2;
}
function fmtPrice(p, code) {
  p = +p;
  if (!Number.isFinite(p)) return '--';
  if (priceDp(code) === 3) return p.toFixed(3);
  if (Math.abs(p) >= 1000) return p.toFixed(1);
  if (Math.abs(p) >= 10) return p.toFixed(2);
  return p.toFixed(3);
}

// ---- 同级别分解（与 app.js 的 macdSpan / macdPair / opPair / opDecide 同口径） ----
function makeOps(bars, macd, bis, code, merged) {
  const fp = v => fmtPrice(v, code);
  function macdSpan(it) {
    if (!it) return null;
    let sK = it.sK, eK = it.eK;
    if (!(sK >= 0 && eK >= sK) && it.pw) { sK = it.pw.sK; eK = it.pw.eK; }
    if (!(sK >= 0 && eK >= sK)) {
      sK = eK = null;
      let a = null, b = null;
      if (it.start != null && it.end != null && bis[it.start] && bis[it.end]) {
        a = bis[it.start].s; b = bis[it.end].e;
      } else if (it.s != null && it.e != null) { a = it.s; b = it.e; }
      if (a != null && b != null && merged && merged[a] && merged[b]) {
        sK = merged[a].s; eK = merged[b].s;
      }
    }
    return (sK >= 0 && eK >= sK) ? { sK, eK, dir: it.dir } : null;
  }
  function macdPair(A, B) {
    if (!A || !B || !macd.length || !bars.length) return null;
    const sa = macdSpan(A), sb = macdSpan(B);
    if (!sa || !sb) return null;
    const areaOf = (it, sp) => {
      if (it.__area == null) it.__area = CC.macdPower(sp, macd);
      return it.__area;
    };
    const areaA = areaOf(A, sa), areaB = areaOf(B, sb);
    if (!(areaA > 0)) return null;
    const rArea = areaB / areaA;
    const nd = k => { const m = macd[k], c = bars[k]; return (m && c && c.c) ? m.dif / c.c : 0; };
    const peak = (it, sp) => {
      if (it.__z != null) return it.__z;
      let z = 0;
      for (let k = sp.sK; k <= sp.eK && k < macd.length; k++) z = Math.max(z, Math.abs(nd(k)));
      it.__z = z; return z;
    };
    const zA = peak(A, sa), zB = peak(B, sb);
    let zMin = Infinity;
    const to = Math.min(Math.max(sa.eK, sb.sK), macd.length - 1);
    for (let k = sa.eK; k <= to; k++) zMin = Math.min(zMin, Math.abs(nd(k)));
    const ref = Math.max(zA, zB);
    const backRatio = (ref > 0 && Number.isFinite(+zMin)) ? zMin / ref : null;
    const zeroBack = backRatio != null && backRatio <= 0.35;
    const rDif = zA > 0 ? zB / zA : null;
    return { areaA, areaB, rArea, backRatio, zeroBack, rDif };
  }
  function opPair(A, B) {
    if (!A || !B || !A.pw || !B.pw || A.dir !== B.dir) return null;
    const up = A.dir === 'up';
    const ext = up ? B.pw.hi > A.pw.hi : B.pw.lo < A.pw.lo;
    const mp = macdPair(A, B);
    const rArea = (mp && Number.isFinite(+mp.rArea)) ? mp.rArea : null;
    const bei = !!(ext && rArea != null && rArea < 1);
    let act, kind, tag, tone;
    if (!ext) {
      act = up ? '卖' : '买'; kind = 2;
      tag = up ? '不创新高' : '不创新低';
      tone = up ? '#f04438' : '#12b76a';
    } else if (bei) {
      act = up ? '卖' : '买'; kind = 1;
      tag = up ? '盘整顶背驰' : '盘整底背驰';
      tone = up ? '#f04438' : '#12b76a';
    } else {
      act = '等'; kind = 0;
      tag = up ? '创新高·延续' : '创新低·延续';
      tone = 'rgba(150,168,192,.9)';
    }
    return { act, kind, tag, tone, up, rArea, ext, bei, mp,
             keyPx: up ? A.pw.hi : A.pw.lo, extPx: up ? B.pw.hi : B.pw.lo };
  }
  function opDecide(S) {
    const by = Object.create(null);
    let pos = 'flat';
    for (let k = 0; k + 2 < S.length; k++) {
      const A = S[k], B = S[k + 2];
      if (!A || !B || A.dir !== B.dir || !A.pw || !B.pw) continue;
      const p = opPair(A, B);
      if (!p) continue;
      const up = A.dir === 'up';
      const pull = S[k + 3] || null;
      const next = S[k + 4] || null;
      if (p.kind === 1) {
        if (up && pos === 'long') { by[k + 2] = { act: '卖', kind: 1, why: p.tag, p: p }; pos = 'flat'; }
        else if (!up && pos === 'flat') { by[k + 2] = { act: '买', kind: 1, why: p.tag, p: p }; pos = 'long'; }
        continue;
      }
      if (up && pos === 'long') {
        const thr = A.pw.hi;
        if (pull && !pull.pw) {
          by[k + 2] = { act: '等', kind: 3, why: '回抽还在走，等收口后再判是否跌破 A' + (k + 1) + ' 高点 ' + fp(thr), p: p };
          continue;
        }
        if (pull && pull.pw.lo < thr) {
          if (!next) by[k + 2] = { act: '等', kind: 3, why: '回抽已跌破 A' + (k + 1) + ' 高点 ' + fp(thr) + '，等下一向上段确认', p: p };
          else {
            const pn = opPair(B, next);
            const beiN = !!(pn && pn.rArea != null && pn.rArea < 1 && pn.ext);
            if (!next.pw) { by[k + 2] = { act: '等', kind: 3, why: '回抽跌破 A' + (k + 1) + ' 高点 ' + fp(thr) + ' 后，下一笔还在走，等它收口再判', p: p }; continue; }
            const noHigh = pn ? !pn.ext : (next.pw.hi <= B.pw.hi);
            if (noHigh || beiN) {
              by[k + 4] = { act: '卖', kind: 2, why: '回抽跌破 A' + (k + 1) + ' 高点 ' + fp(thr) + ' 后，A' + (k + 5) + ' 不创新高' + (beiN ? '（且相对 A' + (k + 3) + ' 顶背驰）' : ''), p: pn || p };
              pos = 'flat';
            } else by[k + 2] = { act: '等', kind: 3, why: '回抽跌破 A' + (k + 1) + ' 高点，但 A' + (k + 5) + ' 又创新高 → 继续持有', p: p };
          }
        } else if (!p.ext) by[k + 2] = { act: '等', kind: 3, why: 'A' + (k + 3) + ' 不创新高，且回抽未跌破 A' + (k + 1) + ' 高点 ' + fp(thr) + ' → 继续持有', p: p };
        continue;
      }
      if (!up && pos === 'flat') {
        const thr = A.pw.lo;
        if (pull && !pull.pw) {
          by[k + 2] = { act: '等', kind: 3, why: '反抽还在走，等收口后再判是否升破 A' + (k + 1) + ' 低点 ' + fp(thr), p: p };
          continue;
        }
        if (pull && pull.pw.hi > thr) {
          if (!next) by[k + 2] = { act: '等', kind: 3, why: '反抽已升破 A' + (k + 1) + ' 低点 ' + fp(thr) + '，等下一向下段确认', p: p };
          else {
            const pn = opPair(B, next);
            const beiN = !!(pn && pn.rArea != null && pn.rArea < 1 && pn.ext);
            if (!next.pw) { by[k + 2] = { act: '等', kind: 3, why: '反抽升破 A' + (k + 1) + ' 低点 ' + fp(thr) + ' 后，下一笔还在走，等它收口再判', p: p }; continue; }
            const noLow = pn ? !pn.ext : (next.pw.lo >= B.pw.lo);
            if (noLow || beiN) {
              by[k + 4] = { act: '买', kind: 2, why: '反抽升破 A' + (k + 1) + ' 低点 ' + fp(thr) + ' 后，A' + (k + 5) + ' 不创新低' + (beiN ? '（且相对 A' + (k + 3) + ' 底背驰）' : ''), p: pn || p };
              pos = 'long';
            } else by[k + 2] = { act: '等', kind: 3, why: '反抽升破 A' + (k + 1) + ' 低点，但 A' + (k + 5) + ' 又创新低 → 继续等', p: p };
          }
        } else if (!p.ext) by[k + 2] = { act: '等', kind: 3, why: 'A' + (k + 3) + ' 不创新低，且反抽未升破 A' + (k + 1) + ' 低点 ' + fp(thr) + ' → 继续等', p: p };
        continue;
      }
    }
    return { by: by, pos: pos };
  }
  return { opPair, opDecide };
}

function scanStock(st) {
  const name = String(st.name || st.code || '');
  const code = String(st.code || '');
  const pname = String(st.pname || '日');
  const raw = (st.bars || []).map(b => ({ d: String(b.d || ''), o: +b.o, h: +b.h, l: +b.l, c: +b.c, v: +b.v || 0 }));
  if (raw.length < 8) return { key: st.key, stock: st.stock, period: st.period, error: 'K线不足(' + raw.length + ')', events: [] };
  const macdMult = (st.macdMult === 2 || st.macdMult === 3) ? st.macdMult : 1;
  const r = CC.computeSummary(raw, macdMult);
  const bars = r.bars || raw;
  const macd = r.macd || CC.computeMacd(bars, macdMult);
  const bis = r.bis || [];
  const merged = r.merged || [];
  const tier = (st.tier === 'up9' || st.tier === 'expand') ? st.tier : 'plain';
  const t = r.tiers && r.tiers[tier];
  const biBS = (t && t.biBS) || r.biBS || [];
  const segBS = (t && t.segBS) || r.segBS || [];
  const events = [];
  // 行情新鲜度时间：最新合并K线覆盖到的末根原始K线；不能替代单条事件的确认时间。
  const lastM = merged.length ? merged[merged.length - 1] : null;
  const freshBar = (lastM && bars[lastM.e]) || bars[bars.length - 1] || null;
  const freshAt = freshBar ? barTime(freshBar.d) : '';
  const addEvent = (sig, dir, at, seq, pending, cats, body, confirmAt) => {
    if (!at || !Number.isInteger(seq) || seq < 0) return;
    const key = [sig, dir, at, seq].join('|');
    events.push({ key: key, cats: cats, body: body, sig: sig, dir: dir, at: at, event_at: at,
      confirm_at: confirmAt || at, seq: seq, fresh_at: freshAt || at, pending: !!pending });
  };

  const addBs = (arr, isSeg) => {
    for (const p of arr || []) {
      if (!p || !p.type || !BS_NOTIFY[p.type]) continue;
      const bar = bars[p.k] || {};
      const dt = String(bar.d || '').slice(0, 10);
      const sig = 'bs|' + (isSeg ? 'seg' : 'bi') + '|' + p.type;
      const body = [name, code, pname + 'K', (isSeg ? '线段 ' : '笔 ') + (BS_TXT[p.type] || p.type) + '（' + p.type + '）',
        '@' + fmtPrice(p.price, code), dt].filter(Boolean).join(' · ');
      const confirmBar = Number.isInteger(p.confirmK) ? bars[p.confirmK] : null;
      addEvent(sig, p.type[0] === 'B' ? '买' : '卖', barTime(bar.d), p.k, false,
        BS_NOTIFY[p.type].slice(), body, confirmBar ? barTime(confirmBar.d) : '');
    }
  };
  addBs(biBS, false);
  addBs(segBS, true);

  const ops = makeOps(bars, macd, bis, code, merged);
  const opItem = (item, isBi) => {
    if (!item) return { d: '', at: '', p: NaN, idx: -1 };
    let rawIdx = null;
    if (item.pw && item.pw.eK != null) rawIdx = item.pw.eK;
    else if (isBi) {
      if (item.e != null && merged[item.e]) rawIdx = merged[item.e].s;
      else if (item.s != null && merged[item.s]) rawIdx = merged[item.s].s;
    } else if (item.end != null && bis[item.end]) {
      const b = bis[item.end];
      if (b.pw && b.pw.eK != null) rawIdx = b.pw.eK;
      else if (b.e != null && merged[b.e]) rawIdx = merged[b.e].s;
    }
    const d = rawIdx != null && bars[rawIdx] ? String(bars[rawIdx].d).slice(0, 10) : '';
    let p = item.dir === 'up' ? item.hi : item.lo;
    if (!Number.isFinite(+p) && item.pw) p = item.dir === 'up' ? item.pw.hi : item.pw.lo;
    const bar = rawIdx != null ? bars[rawIdx] : null;
    return { d: d, at: bar ? barTime(bar.d) : '', p: Number.isFinite(+p) ? +p : NaN,
      idx: rawIdx != null && Number.isInteger(+rawIdx) ? +rawIdx : -1 };
  };
  const addOp = isBi => {
    const tkey = 'op';   // 合并后的「同级别分解通知」类型；笔/段级别由 server 按 level 过滤 sig
    let S = isBi ? bis : (r.segments || []);
    let tailFirst = Infinity;
    if (isBi) {
      try {
        if (S.length >= 2 && merged.length) {
          const tl = CC.withPendingTail(S, merged, bars);
          if (tl && tl !== S) {
            tailFirst = S.length - 1;
            S = tl;
          }
        }
      } catch (e) {}
    }
    const by = ops.opDecide(S).by || {};
    for (const kk of Object.keys(by)) {
      const e = by[kk];
      if (!e || (e.act !== '买' && e.act !== '卖')) continue;
      const k = +kk, item = S[k];
      const info = opItem(item, isBi);
      const sig = 'op|' + (isBi ? 'bi' : 'seg') + '|' + e.act + '|' + e.kind;
      const kindTxt = e.kind === 1 ? '盘整背驰' : (e.kind === 2 ? '回抽确认' : '分解信号');
      const body = [name, code, pname + 'K', '同级别分解' + (isBi ? '笔' : '段') + ' ' + e.act + '（' + kindTxt + '）',
        Number.isFinite(info.p) ? '@' + fmtPrice(info.p, code) : '', info.d, e.why || ''].filter(Boolean).join(' · ');
      const pend = isBi ? k >= tailFirst : !!(item && item.end != null && item.end >= bis.length - 1);
      const confirmBar = Number.isInteger(info.idx) ? bars[info.idx] : null;
      addEvent(sig, e.act, info.at, info.idx, pend, [tkey], body,
        confirmBar ? barTime(confirmBar.d) : '');
    }
  };
  addOp(true);
  addOp(false);
  return { key: st.key, stock: st.stock, period: st.period, events: events };
}

let buf = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', d => { buf += d; });
process.stdin.on('end', () => {
  let out;
  try {
    const inp = JSON.parse(buf || '{}');
    const results = (inp.stocks || []).map(st => {
      try { return scanStock(st); }
      catch (e) { return { key: st.key, stock: st.stock, period: st.period, error: String((e && e.message) || e).slice(0, 300), events: [] }; }
    });
    out = { ok: true, algoVersion: String(CC.CHAN_ALGO_VER || ''), results: results };
  } catch (e) {
    out = { ok: false, error: String((e && e.message) || e), results: [] };
  }
  process.stdout.write(JSON.stringify(out));
});
