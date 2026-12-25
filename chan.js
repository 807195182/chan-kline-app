/* ============================================================
   chan.js — 缠论核心引擎（纯计算，不碰 DOM）
   ------------------------------------------------------------
   原来这 2400 行在 app.js 里，与渲染/取数/账本混在同一个 25.7k 行文件中，
   改一个判笔口径要在一整片代码里找，也没法单独做语法检查。
   现在单独成文件：

     · 只依赖入参与 SEG_TAIL_WINDOW 这类纯常量；
       不读 DOM / location / localStorage / fetch，可被 tools/ 下的
       harness 直接加载用真实行情跑不变量；
     · 统一挂在全局 ChanCore 上，app.js 顶部解构回同名变量，
       所以所有调用点一行未改；
     · build_single.py 会把它内联回单文件，发布形态不变，
       kline.html 里必须排在 app.js 之前。

   修改约定：这里的每条口径都对应原文课次（见各函数上方注释）。
   ============================================================ */
(function (root) {
  // 缠论核心算法/数据结构版本：仅当判笔/线段/中枢/买卖点口径或快照、结果结构发生不兼容变化时递增；
  // 与页面 UI 版本（app.js 的 window.__CHAN_VER）解耦，避免无关 UI 更新导致历史快照全部失效。
  const CHAN_ALGO_VER = '1';
  // 缠论K线包含处理（与后端 kline_inclusion 同规则）：
  // 向上取「高高」，向下取「低低」；方向由前两根非包含K线判定，首根默认向上。
  function chanMerge(list) {
    const out = [];
    let trend = 1;
    for (let i = 0; i < list.length; i++) {
      const b = list[i];
      const m = out[out.length - 1];
      if (m) {
        const contains = (b.h <= m.h && b.l >= m.l) || (b.h >= m.h && b.l <= m.l);
        if (contains) {
          if (trend === 1) {
            if (b.h > m.h) { m.h = b.h; m.hiI = i; }
            if (b.l > m.l) { m.l = b.l; m.loI = i; }
          } else {
            if (b.h < m.h) { m.h = b.h; m.hiI = i; }
            if (b.l < m.l) { m.l = b.l; m.loI = i; }
          }
          m.c = b.c; m.e = i; m.n += 1;
          continue;
        }
        if (b.h >= m.h) trend = 1;
        else if (b.l <= m.l) trend = -1;
      }
      // hiI / loI 记录最高点、最低点实际落在哪根「原始」K线上。
      // 缠论判笔要求「顶分型最高K线与底分型最低K线之间至少 3 根原始K线」，
      // 一条合并K线可能由多根原始K线合成，只看合并K线的边界会把根数算错。
      out.push({ s: i, e: i, o: b.o, h: b.h, l: b.l, c: b.c, n: 1, hiI: i, loI: i });
    }
    return out;
  }

  // 顶底分型：在合并后的K线上取相邻三根，中间那根高点最高、低点也最高为顶分型；
  // 低点最低、高点也最低为底分型。合并后相邻K线已无包含关系，高低点不会相等。
  function findFractals(m) {
    const out = [];
    for (let i = 1; i < m.length - 1; i++) {
      const a = m[i - 1], b = m[i], c = m[i + 1];
      if (b.h > a.h && b.h > c.h && b.l > a.l && b.l > c.l) out.push({ i, kind: 'top' });
      else if (b.l < a.l && b.l < c.l && b.h < a.h && b.h < c.h) out.push({ i, kind: 'bottom' });
    }
    return out;
  }

  // 笔与有效分型判定（缠论62/65/69课，成立条件取 2007-09-18 补充标准）：
  // 一、顶和底必须交替（顶接底、底接顶），同类分型只保留更极端者（更高顶/更低底）；
  // 二、顶分型占 [t-1,t,t+1]、底分型占 [b-1,b,b+1]，合并K线序号差 b-t >= 3
  //     才保证两个分型不共用K线；共用窗口的分型即使跳空也不能成笔。
  // 严格从左往右的"当下"划分：已确认（冻结）的笔端点不因普通回撤回改；若尚未形成
  // 有效反向笔，同向出现更极端的同类分型时，把当前笔端点延伸到该分型。
  function biGapOk(a, b) {
    // 共用窗口内即使跳空也不能成笔；已独立成笔后的逆势缺口，仍由 reverseGapOK
    // 与 judgeSegments 按原规则独立成段。
    return b.i - a.i >= 3;
  }

  function buildBi(fractals, m) {
    const bi = [];       // 已冻结笔端点
    let pending = [];    // 未冻结候选（最多2个，始终顶底交替）

    // 数据起点端点：首根合并K线（即原始第一根K线）本身就是一个走势端点，
    // 否则第一笔只能从图表里第一个分型才开始，最左边那段行情会「无笔可用」。
    // 方向按首根之后一根合并K线的移动判定（二者已无包含关系，不会相等）：
    //   其后走高 → 首根是底（第一笔向上）；其后走低 → 首根是顶（第一笔向下）。
    // 与缠论K线包含处理的「首根默认向上」保持一致：走高的市场里第一笔就是向上的。
    // 该端点只是起点标记，不参与分型标记绘制、也不计入「无效分型」统计。
    const walk = fractals.slice();
    if (m.length >= 2) {
      const firstUp = m[1].h > m[0].h;
      walk.unshift({ i: 0, kind: firstUp ? 'bottom' : 'top', origin: true });
    }

    const moreExtreme = (x, y) =>
      x.kind === 'top' ? m[x.i].h > m[y.i].h : m[x.i].l < m[y.i].l;

    // 笔的价格方向校验：向上笔（底→顶）必须「顶高于底」，向下笔必须「底低于顶」。
    //   biGapOk 只检查分型窗口是否独立，不看方向。跳空/暴跌时两个分型虽然合法，
    //   却可能出现「后一个顶分型的高点还不如前一个底分型的低点」（hi < lo 的倒挂笔），
    //   这种笔一旦进入 bis，biItems 的 hi/lo、中枢的 ZG/ZD 都会跟着错。
    //   线段侧有 shapeOK/sValid 做同类自检，笔这边原来漏了，这里补上。
    const dirOk = (a, b, mm) => {
      const ma = mm[a.i], mb = mm[b.i];
      if (!ma || !mb) return true;
      return a.kind === 'bottom' ? mb.h > ma.l : mb.l < ma.h;
    };

    // 把 a 冻结为笔端点；与上一个冻结端点同类时，只有更极端的后续分型才能延伸当前端点，
    // 其余仍作废（不新增反向笔，也不回改更早的历史笔）。
    const freeze = (a) => {
      const last = bi[bi.length - 1];
      if (last && last.kind === a.kind) {
        if (a.i <= last.i || !moreExtreme(a, last)) return false;
        bi[bi.length - 1] = a;
        return true;
      }
      bi.push(a);
      return true;
    };

    // 候选对 (a,b) 之间能不能成笔，就是冻结 a 的条件；a→b 只是确认 a 这个转折确实发生。
    // 有一种形状会让候选链永久卡死：a 与 b 相邻（跳空缺口后第一根就转向），a→b 永远不满足
    // 「中间 3 根K线」，而 a 又是之后所有同向分型里最极端的、b 也是，谁也替换不了谁。
    //   实例：上证 5F 2026-11-05 15:00 顶(3937) 与 11-06 09:35 底(3938) 只差一根合并K线
    //   （11-06 跳空低开 80 点），此后 106 根 5F / 482 根 1F 零笔；15F 同位置零段。
    // 解法：候选对本来就无效、且已经拖了 STUCK_MERGED 根合并K线时，允许用「不更极端、
    // 但离另一端足够远」的同向分型把卡住的那个换掉。阈值不能省：不加阈值日常的
    // 「分型相邻」也会被换，笔会碎（实测日线 554→694 笔）。
    // 注意 biGapOk 要求「先 a 后 b」，候选对可能顺序相反，先按索引归一。
    const gapOk = (p, q) => (p.i <= q.i ? biGapOk(p, q) : biGapOk(q, p));
    // 成笔终判：距离两方面（原文两条）+ 价格方向（顶必高于底）
    const okBi = (p, q) => {
      const x = p.i <= q.i ? p : q, y = p.i <= q.i ? q : p;
      return gapOk(x, y) && dirOk(x, y, m);
    };
    // 「卡死」窗口不再写死 40 根：候选对要卡多久才算卡死，取决于本品种、本周期的正常笔跨度
    //（15F 一笔约 10~20 根合并K线，日线约 5 根，1F 约 10 根）。固定 40 在日线上等于永不触发，
    // 在 1F 上又太快触发（实测笔碎成 694）。这里用「最近 12 笔跨度的中位数 × 3」动态取窗口，
    // 下限 40 根（与旧常量一致，短周期样本上求值不变）、上限 240 根（再长只可能是数据缺口）。
    // 返回 'extreme'（更极端，直接换）/ 'stuck'（卡死后按距离换）/ ''（不换）。
    // 注意：卡死换来的端点「不更极端」，属于工程兜底而非缠论极值，标记 swap=stuck 交给下游辨认。
    const STUCK_MIN = 40, STUCK_MULT = 3, STUCK_CAP = 240;
    const stuckWindow = () => {
      if (bi.length < 4) return 40;                       // 样本不足：沿用保守值
      const spans = [];
      for (let k = Math.max(1, bi.length - 12); k < bi.length; k++) spans.push(Math.abs(bi[k].i - bi[k - 1].i));
      spans.sort((a, b) => a - b);
      const med = spans[spans.length >> 1] || 12;
      return Math.max(STUCK_MIN, Math.min(STUCK_CAP, Math.round(STUCK_MULT * med)));
    };
    const swapReason = (x, other, f) => {
      if (moreExtreme(f, x)) return 'extreme';
      if (!okBi(x, other) && okBi(f, other) && f.i - Math.min(x.i, other.i) >= stuckWindow()) return 'stuck';
      return '';
    };

    for (const f of walk) {
      if (pending.length === 0) {
        // 延伸后会清空 pending（新端点与旧候选同向，不能拿来当反向候选）。
        // 此时像起点一样重新准入：只收与新端点反向且已经成笔的候选，未成笔的
        // 邻接分型不进入状态机，等后面更远/更极端的反向分型再判断。
        const only = bi[bi.length - 1];
        if (!only || (f.kind !== only.kind && okBi(only, { i: f.i, kind: f.kind }))) {
          pending = [{ i: f.i, kind: f.kind }];
        }
      } else if (pending.length === 1) {
        const a = pending[0];
        if (f.kind === a.kind) {
          if (moreExtreme(f, a)) pending = [{ i: f.i, kind: f.kind }];
        } else {
          pending = [a, { i: f.i, kind: f.kind }];
          const b = pending[1];
          if (okBi(a, b)) { freeze(a); pending = [b]; }
        }
      } else {
        const a = pending[0], b = pending[1];
        if (f.kind === b.kind) {
          // 与末尾候选同类：取更极端；卡死时允许换成「更远、不更极端」的那个
          const why = swapReason(b, a, f);
          if (why) {
            pending = [a, { i: f.i, kind: f.kind, swap: why === 'stuck' }];
            if (okBi(pending[0], pending[1])) {
              freeze(pending[0]);
              pending = [pending[1]];
            }
          }
        } else {
          // 与开头候选同类（中间隔一个）：取更极端，中间的 b 保留；卡死时同理
          const why2 = swapReason(a, b, f);
          if (why2) {
            pending = [b, { i: f.i, kind: f.kind, swap: why2 === 'stuck' }];
            if (okBi(pending[0], pending[1])) {
              freeze(pending[0]);
              pending = [pending[1]];
            }
          }
        }
      }
      // 同向延伸：新分型与最后一个冻结端点同向且更极端，说明中间的反向分型没有形成
      // 有效反向笔（否则上面的 okBi 已冻结反向端点，last 的 kind 已切换）。立即把当前
      // 笔端点延伸到新高/新低，并丢掉被这次突破否定的回撤候选；不能等后续底/顶才回改。
      const lastNow = bi[bi.length - 1];
      if (lastNow && lastNow.kind === f.kind && f.i > lastNow.i && moreExtreme(f, lastNow)) {
        bi[bi.length - 1] = { i: f.i, kind: f.kind };
        pending = [];
      }
    }
    // 结束：剩余候选若能与上一个冻结端点成笔则冻结，否则作废。
    // 「当下」原则：候选分型需被反向分型确认才冻结；数据末端的分型若被最新价突破
    // （顶被更高价突破 / 底被更低价突破），说明它不是真正的转折点，作废。
    if (pending.length > 0) {
      // 注意 last 用 let：下面 2621 行可能补冻结一个端点，补完之后 2635/2636 那几支
      // 必须拿「新的」last 去判（否则用的是补冻结之前的端点，判出来的结论只是碰巧对）。
      let last = bi[bi.length - 1];
      const a = pending[0];
      const aM = m[a.i];
      const lastM = m[m.length - 1];   // 最新合并K线（突破判断用）
      // 候选链卡死：pending 里一前一后两个反向分型，但间距不够、永远成不了笔
      //   （原文第一条「不允许共用K线」，年线 2005 底 998.23 与 2007 顶 6124.04 只隔 2006 一根，
      //   所以这一对永远无效）。两个又都是历史极值，后续分型都不如它们极端，候选链就此冻结，
      //   后面再多的行情也一笔都出不来（上证年线原来只画出 1 笔就是这个原因）。
      //   判别只用原文那两条：a 若与上一个已确认端点满足条件，就确认 a、把 b 顶上当新候选；
      //   a 若不满足，整对作废也没有意义，原样保留由下面的分支处理。
      if (pending.length >= 2 && !okBi(a, pending[1])) {
        if (last && a.kind !== last.kind && okBi(last, a)) {
          bi.push(a);
          pending = [pending[1]];
          last = a;                       // 端点刚变，后续分支要用新的 last
        }
      }
      // 末端补确认：候选链头部与最后一个端点同向，说明链被「噪声锚点」带偏了——
      //   例：石油 880310 日线 2026-11-11，顶 3124(1735.55) 之后 3127(1550.81) 底、
      //   3128(1629.01) 顶只隔一根合并K线（按 biGapOk 第一条，这一对永远成不了笔），
      //   3129(1519.28) 更低底到来后链变成 [3128 顶, 3129 底]，两个都卡在 pending[0]/[1] 里，
      //   向下笔 3124→3129 一直确认不了；后面的 3132~3135 既不更极端、距离也够不着
      //   STUCK_MERGED=40 的兜底，最后被 brokenAfter 整条清空，末端就少了一笔。
      //   判据仍只用原文两条：链尾与最后端点能成笔（成笔条件），且链尾自身已被其后的
      //   反向分型成笔确认（转折成立）。只在收尾时补一次，历史端点不回改。
      if (last && pending.length >= 2 && pending[0].kind === last.kind) {
        const tailC = pending[pending.length - 1];
        const okPair = tailC.kind !== last.kind && okBi(last, tailC);
        const confirmed = okPair && fractals.some(g => g.i > tailC.i && g.kind !== tailC.kind && okBi(tailC, g));
        if (confirmed) { bi.push(tailC); pending = []; last = tailC; }
      }
      if (pending.length > 0) {
        const a2 = pending[0];
        const a2M = m[a2.i];
        if (!last) {
          if (pending.length >= 2 && okBi(pending[0], pending[1])) {
            bi.push(pending[0]);
            bi.push(pending[1]);
            pending = [];
          }
        } else if (a2.kind !== last.kind && okBi(last, a2)) {
          if (pending.length === 1) {
            // 单候选尚无反向分型确认：保留为 pending，不进入冻结笔端点。
          } else {
            // 双候选 [a, b]：b 是 a 的反向分型（距离不足4，故循环内未冻结 a）。
            // 只有最新价突破 b（越过 a 之后的反向分型）才确认 a 成立；否则 a 作废。
            const bM = m[pending[1].i];
            const bBroken = a2.kind === 'top' ? lastM.l < bM.l : lastM.h > bM.h;
            // 冻结 a 之后 pending 只留 b：否则同一个分型会既是「笔端点」又是「待确认候选」，
            // 图上重复标记、统计里 端点+作废+待确认 也对不上分型总数。
            if (bBroken) { bi.push(a2); pending = [pending[1]]; }
          }
        }
      }
    }

    // 末端候选的「仍在有效」判定：分型之后必须真的引出反向走势，才算「待确认的转折分型」。
    //   底分型：右邻K线之后不得再跌破右邻低点；顶分型：不得再升破右邻高点。
    //   一旦越过，说明这个分型只是原笔内部的一次折返（右侧被原方向吞掉），
    //   它既没有让笔转向，也不该在日志里说成「底分型待确认」——当下就是原笔在延续。
    //   例：上证 2026-10-23 底分型（3574.27），右邻是 10-27，其后 10-28~10-30 连创新低，
    //   右邻低点 3664.82 已被跌穿，此时向下笔并未结束，不能挂一个「底分型待确认」。
    // 判定基准必须是「分型自己的极值」，不是右邻K线：
    //   右邻低点（底分型）永远高于分型低点，拿它当门槛等于把「任何一次小幅回踩」都算成破坏。
    //   实测中海油服 601808 5F（2026-11-05）：底分型 12.65，右邻低点 12.87，
    //   后面一根 12.84 就把它判死 → 末端候选全清空，最后三天连"待确认分型"都没有。
    const brokenAfter = (f) => {
      const self = m[f.i];
      if (!self) return false;
      for (let k = f.i + 2; k < m.length; k++) {
        if (f.kind === 'bottom' ? m[k].l < self.l : m[k].h > self.h) return true;
      }
      return false;
    };
    // 头部候选被破坏 → 整条候选链失去意义（后面的反弹都属于这段未完成的折返），一并作废；
    // 只有尾部候选被破坏时，保留前面那个仍然成立的候选。
    if (pending.length) {
      if (brokenAfter(pending[0])) pending = [];
      else if (pending.length > 1 && brokenAfter(pending[1])) pending = [pending[0]];
    }

    // 末端「已冻结笔端点」被后续新极值破坏 → 回撤（当下原则的最后一环）。
    // 端点是在数据加载到那一刻冻结的，之后新来的K线可能跌破底 / 升破顶，使它不再是转折点：
    //   例：上证 2026-11-17 的底分型 487（3574.27）被最后一根K线 501（3567.41）跌破，
    //   缠论上这是原向下笔继续延伸，该底分型作废。
    // 若不清掉它：图形仍把它画成「有效分型实心圆」、笔数统计照旧含这一笔，
    //   而日志的 biStateNow 按最新价判定为「向下笔延伸中 / 无分型」——同一个分型，
    //   图形说成立、日志说延续，正是「图上明明有底分型、日志却写笔在延续」的来源。
    // 只回撤最后那一个端点：历史端点一旦冻结不回改（设计如此），只有末端可能「冻结后又被破」。
    // 回撤后落入 bad（默认隐藏红叉），pending 中位于其后、依赖它作前一有效端点的候选一并作废，
    // 这样图形 / 统计 / 日志三处口径自动一致。
    if (bi.length) {
      const tail = bi[bi.length - 1];
      const tm = m[tail.i];
      if (tm && brokenAfter(tail)) {
        bi.pop();
        pending = pending.filter(p => p.i < tail.i);
      }
    }

    const valid = new Set(bi.map(s => s.i));
    // pending：末端还没被确认的候选分型（最多 2 个、顶底交替）。它们「形态成立但未成笔」，
    // 既不是笔端点（不能画成有效分型），也还没被否定（不该打成无效叉），要单独标出来。
    return { strokes: bi, bad: fractals.filter(f => !valid.has(f.i)), pending: pending.slice() };
  }

  // 由笔端点序列构建「笔」列表：相邻两个有效分型构成一笔（顶→底为向下笔，底→顶为向上笔）。
  function buildBiList(strokes, m) {
    const out = [];
    // level：笔恒为 1 级（审查条目 1.8 / M1）。级别由构建时写入，比较端只做断言，
    // 不再靠「数组下标相邻」隐式推断——2.3 延伸/扩展、2.4 趋势背驰、4.6 升级推演都依赖它。
    for (let k = 0; k < strokes.length - 1; k++) {
      const a = strokes[k], b = strokes[k + 1];
      const ia = a.i, ib = b.i;
      if (a.kind === 'bottom') {
        out.push({ dir: 'up', lo: m[ia].l, hi: m[ib].h, s: ia, e: ib, level: 1 });
      } else {
        out.push({ dir: 'down', hi: m[ia].h, lo: m[ib].l, s: ia, e: ib, level: 1 });
      }
    }
    return out;
  }

  // 笔中枢（缠论17/18/20课）：被至少三个连续笔重叠的部分。
  //   定义（第17课）：某级别走势中，被至少三个连续次级别走势类型所重叠的部分。
  //   区间（第18课）：次级别连续三段 A、B、C，高低点为 a1\a2、b1\b2、c1\c2，
  //     中枢区间 = [max(a2,b2,c2), min(a1,b1,c1)]；
  //   化简（第20课）：中枢由「与中枢方向一致」的 A、C 两段确定，即 [max(a2,c2), min(a1,c1)]。
  //     笔与笔端点相接，所以 a2=b2、b1=c1，三段 min/max 与两段写法完全等价，故直接用三段。
  //     （线段中枢不满足这个前提：那里用的是线段实际区间，见 buildSegZs 的说明。）
  //   注意：连续三笔方向天然交替（上-下-上 / 下-上-下），A、C 必然同向，三段有重叠即成中枢。
  //     第一笔是进入段 a，不参与中枢区间：上涨中枢 = a(涨) + 跌涨跌，下降中枢 = a(跌) + 涨跌涨，
  //     所以笔中枢与段中枢一样，一律从第 2 笔/第 2 段起算。
  //   起算点（原文口径，见函数内 fromRetrace）：
  //     中枢结束在脱离段 j 时，若 j+1 是整段仍在中枢上方的回抽段，那根回抽段才是新中枢的
  //     第一段（它同时是那段三买/三卖的确认段，原文「上涨中形成的走势中枢，从向下的线段
  //     开始算起」「回升、或上涨中的中枢从回落的高点算起」）；回抽后三段不重叠，就锁定方向
  //     等下一次回落，绝不退回把离开段当首段。旧口径（离开段留在前中枢、新中枢从回抽段之后
  //     起算）会把上涨走势的中枢算成上-下-上，与原文「向上的走势，里面的中枢一定是下-上-下」
  //     冲突，已删除。
  //   延伸（第20课「走势中枢中心定理一」）：走势中枢的延伸等价于任意区间[dn,gn]与[ZD,ZG]有重叠；
  //     若某笔 dn>ZG 或 gn<ZD（整笔脱离区间），则中枢结束，该笔为连接段，新中枢从其下一笔开始。
  // 中枢扫描核心：items 是笔或线段（按时间排列、带 hi/lo），连续三段有重叠即成一中枢。
  //   merge=false —— 只找不并。三类买卖点必须用这一套：一旦把「回到前一中枢区间」的
  //     两个同级别中枢并掉，前一个中枢就等于「还没结束」，它后面的三买三卖会被整体吞掉。
  //   merge=true  —— 按 60 课做中枢扩展（B2 不低于 A1，即两中枢 [ZD,ZG] 相交）。
  //     合并后必须从合并框的下一段重新起算：否则下一个中枢会从「被并掉那个中枢的脱离段」
  //     之后开始，整整晚一段，头三段全错——伦敦金 60F 近端本应 39/40/41 成中枢，却算成 40/41/42。
  //
  //   中枢扩展（60课）：「同级别走势从 B0 下跌到 A1 反弹到 B1，再跌破到 A2，再反弹到 B2。
  //     一、B2 低于 A1；二、B2 不低于 A1。显然，第二种情况，会构成某更大级别的中枢。」
  //     几何上就是后一个中枢重新回到前一个中枢的区间，两者 [ZD,ZG] 有交集。
  //   合并后的区间**保持前一个中枢的 [ZD,ZG] 不变**，只把级别提上去（GG/DD 仍取并集）：
  //     29 课「中枢扩展」把它叫作 A+B+C=(A+B+C)——本级别视角下那块「围绕震荡区」仍然是
  //     前一个中枢的区间，后一个中枢只说明波动范围扩了出去。三种写法实测对比：
  //       · 取 [ZD,ZG] 交集 → 两个中枢常常只擦掉几个点（上证 Z66 前 ZD 2984.12 /
  //         后 ZG 2986.24），交集只剩 2 个点宽，框变成一条细线；
  //       · 取波动区间 [DD,GG] 重叠 → 区间被放大成两个中枢的外包（Z66 实测 2933–3163，
  //         比任一原中枢都宽，三买三卖会被吞掉）；
  //       · 保持前者 → Z66 = 3090.05/2984.12，正是合并前第一个中枢自身的区间。
  //   GG/DD 取并集只用于画橙色虚线框；三类买卖点一律用未合并的那套中枢（merge=false），
  //   所以这里怎么取区间都不会挪动三买「回抽不跌破 ZG」的判定位置。
  //   注：有一种说法是「中枢延伸不超过 5 段（共 8 段），第 6 段延伸即构成更大级别中枢」
  //     的约定，那是为了消除级别多义性；本页笔中枢/段中枢分开标注，级别固定，不需要靠
  //     截断延伸来定级，故仍按中心定理一让中枢延伸（每段都与 [ZD,ZG] 重叠就继续）。
  // ══════════════════════════════════════════════════════════════════════════
  // 中枢扫描 = 5 个独立步骤（原来全部挤在一个 while 里，边切分走势边标级别）：
  //   步骤 0  zsEnterGate  ：进入段 / 回抽段 / 分解点状态机（只推进游标，不产生中枢）
  //   步骤 1  zsBaseAt     ：找「三段重叠」的起点区间（含 54 课零宽中枢）
  //   步骤 2  zsExtendZs   ：按中心定理一延伸，离开段 + 回抽 → 三买/三卖收尾
  //   步骤 3  zsMergeWithLast：中枢扩展（60 课）与并框后的起算点
  //   步骤 4  zsNextStart  ：中枢结束后从哪一段重新起算（离开段 vs 回抽段）
  //   步骤 5  zsUpgradeAll ：九段升级（29 课结合律；只标级别，不截断）
  // scanZs 只做状态推进：任何一个步骤都可以单独测试、单独替换，模块之间靠显式返回值通信。
  // ══════════════════════════════════════════════════════════════════════════

  // 波动区间 GG/DD 重算：只遍历 Z 段（与首段同向的那一半），中间的通过段不计入。
  function zsWaveOf(items, z) {
    let gg = -Infinity, dd = Infinity;
    for (let k = z.idxStart; k <= z.idxEnd; k += 2) {
      const it = items[k]; if (!it) continue;
      if (it.hi > gg) gg = it.hi;
      if (it.lo < dd) dd = it.lo;
    }
    z.GG = gg === -Infinity ? z.ZG : gg;
    z.DD = dd === Infinity ? z.ZD : dd;
  }

  // 步骤 1：第 i 项起的三项能否构成中枢区间；不能返回 null（调用方负责推进游标）。
  function zsBaseAt(items, i, LV) {
    const ZG = Math.min(items[i].hi, items[i + 1].hi, items[i + 2].hi);
    const ZD = Math.max(items[i].lo, items[i + 1].lo, items[i + 2].lo);
    // 54课：d1=g2 时「该中枢就是[d1,g2]，也就是一个价位」，仍成立，只是退化为零宽
    if (ZG < ZD) return null;
    return {
      ZG, ZD,
      // 初始区间快照：三套算法各自要用不同的 [ZD,ZG]——
      //   不升级     用这里的 ZG0/ZD0（头三段的重叠，此后不动）
      //   九段升级   用结合律重算后的 ZG/ZD
      //   扩张升级   保持前一中枢的 ZG/ZD
      // 有了快照，同一趟扫描就能导出三套中枢，不必跑三遍。
      ZG0: ZG, ZD0: ZD,
      // 波动区间：原文 GG=max(gn)、DD=min(dn)，n 只遍历 Zn（Z 走势段＝与中枢形成方向一致的段，
      // 也就是交替序列里与首段同向的那一半）。中间那些反向的「通过段」不计入——
      // 它们的高低点只是前后 Z 段的连接处，算进来会把波动区间撑宽（实测笔中枢 65 个里 41 个、
      // 段中枢 6 个里 4 个会被撑宽），进而让幅度 GG−DD、均线压制、扩展判定全部失真。
      GG: Math.max(items[i].hi, items[i + 2].hi),
      DD: Math.min(items[i].lo, items[i + 2].lo),
      startBi: items[i].startBi, endBi: items[i + 2].endBi,
      idxStart: i, idxEnd: i + 2,   // 在 items 中的索引；endBi 是笔/分型的口径，不能混用
      level: LV, up: 0, subCount: 1, extLen: 3,
    };
  }

  // 步骤 2：中心定理一延伸。整段离开区间时看下一段回抽：回来即继续延伸，
  //   不回来就是三买(B3)/三卖(S3)，中枢在此收尾。
  function zsExtendZs(items, cur, i, forceEnd, n, CAP9, cutSet) {
    let j = i + 3;
    let nineStop = false;          // 九段不再封顶；保持返回字段兼容
    let cutStop = false;           // cutStrict：延伸撞上走势分解点，收尾（默认关闭＝历史口径不变）
    // 延伸只能在中枢内部推进：如果上一段之后就是走势分解点（cutAfter(j-1)），
    // 说明走势已经结束，本级别中枢不该再把下一走势的段吞进来。
      //   · 默认 cutSet 传 null（与旧实现逐字一致，历史图不重画）；
      //   · 打开 zsCutStrict 后才真正生效——开着它，
      //     601808@4000 / 上证@4000 共有 4 个笔级中枢会缩短到分解点处，段级 1 个。
      // 9 段只触发升级区间，不结束本级别中枢；结束仍由三买/三卖决定。
    while (j < n && forceEnd < 0) {
      // 分解点就在上一项之后：走势已经结束，本级别中枢到此为止（默认 cutSet=null 不触发）
      if (cutSet && cutSet.has(j - 1)) { cutStop = true; break; }
      // 方案 A（用户 2026-11-17 定）：不升级档的中枢只认三买/三卖结束，分解点不再截断。
      //   分解点只用来分隔「走势」，中枢本身按定理一延伸；延伸的终点由三买/三卖决定。
      if (items[j].lo > cur.ZG || items[j].hi < cur.ZD) {
        // 整段离开区间。禅师原文：「所有围绕走势中枢产生的前后两个次级波动都必须
        // 至少有一个触及走势中枢的区间，否则……就离开原来的走势中枢」——
        // 所以再看下一段（回抽）有没有回到区间：回来了就仍是中枢震荡，继续延伸。
        const nx = items[j + 1];
        if (nx && nx.lo <= cur.ZG && nx.hi >= cur.ZD) {
          cur.endBi = nx.endBi;
          cur.idxEnd = j + 1;
          cur.extLen = cur.idxEnd - cur.idxStart + 1;
          if (CAP9 && cur.extLen >= 9) zsUpgradeAll([cur], items);
          j += 2;
          continue;
        }
        // 离开段之后那一段不再回到 [ZD,ZG]：这就是三买（向上离开）/三卖（向下离开）。
        // idxEnd 仍停在最后一个「在区间里」的元素上（三买搜索要从它的下一项开始找），
        // 另存 stopBi 作画框的右边界，让框正好收在三买/三卖的端点。
        if (nx) {
          cur.endBy = items[j].lo > cur.ZG ? 'B3' : 'S3';
          // 画框右边界：停在**中枢内最后一段**（idxEnd），离开段本身是连接段、不属于中枢；
          // 取 nx.endBi（回抽段末端）会把下一中枢的首段也圈进来，两个框重叠（用户 2026-11-20 报）。
          cur.stopBi = (cur.endBi != null) ? cur.endBi : nx.endBi;
          cur.stopIdx = j + 1;
        }
        break;
      }
      cur.endBi = items[j].endBi;
      cur.idxEnd = j;
      cur.extLen = cur.idxEnd - cur.idxStart + 1;
      if (CAP9 && cur.extLen >= 9) zsUpgradeAll([cur], items);
      j += 1;
    }
    zsWaveOf(items, cur);
    if (CAP9 && cur.extLen >= 9) cur.up = Math.max(cur.up || 0, 1);
    // 结束原因：数据末端 / 分解点(cutStrict) / 三买(B3) / 三卖(S3)
    if (cutStop) { cur.cutStop = true; if (!cur.endBy) cur.endBy = 'other'; }
    else if (!cur.endBy) cur.endBy = (j >= n) ? 'tail' : 'other';
    return { j, nineStop, cutStop };
  }

  // 步骤 3：与前一个中枢做扩展（60 课）。返回 merged 与合并后的新起算点。
  function zsMergeWithLast(items, zs, cur, cutSet, merge, cutStrict) {
    const p = zs[zs.length - 1];
    if (!merge || !p) return { merged: false };
    // 分解点两侧的中枢不能合并：中枢扩展是「同一走势内」的事，跨走势合并等于又把边界抹掉
    let cutBetween = false;
    if (cutSet) {
      for (let q = p.idxEnd; q < cur.idxStart; q++) {
        if (cutSet.has(q)) { cutBetween = true; break; }
      }
    }
    if (cutBetween) return { merged: false };
    // cutStrict：前一个中枢正好停在走势分解点上（p.idxEnd 就是边界），不得把它并进下一走势
    if (cutStrict && cutSet) {
      for (let q = p.idxStart; q < cur.idxEnd; q++) if (cutSet.has(q)) return { merged: false };
    }
    // 扩张判据＝20 课中心定理二（不是「区间重叠」）：
    //   本级别 [ZD,ZG] 不重叠（若重叠，按定理一本来就是同一个中枢在延伸，不该拆成两个），
    //   但波动区间 [DD,GG] 重叠 → 后ZD>前ZG 且 后DD<=前GG（向上），向下对称，
    //   等价于形成高一级别中枢。
    //   高一级区间取两中枢波动区间的交集 [max(DD), min(GG)]；本级别 [ZD,ZG] 保留不动，
    const zOv = Math.max(p.ZD, cur.ZD) < Math.min(p.ZG, cur.ZG);
    // 波动区间端点相接也视为重叠（闭区间）；否则 DD === GG 的边界会漏掉扩张。
    const wOv = Math.max(p.DD, cur.DD) <= Math.min(p.GG, cur.GG);
    let mergeKind = '', expandHiZD = NaN, expandHiZG = NaN;
    // 定理一：区间又回到原中枢里 → 这根本不是新中枢，是原中枢的延伸（级别不变）。
    //   不并回去就会出现「两个框互相重叠」的图上错觉（用户 2026-11-17 报的就是这个）。
    if (zOv) mergeKind = 'ext';
    else if (wOv) { mergeKind = 'expand'; expandHiZD = Math.max(p.DD, cur.DD); expandHiZG = Math.min(p.GG, cur.GG); }
    if (!mergeKind) return { merged: false };
    // 扩展后的本级别 [ZD,ZG] 保留前一个中枢；高一级区间取两中枢波动范围的交集。
    //   GG/DD 取并集只用于画完整波动范围；扩张档高一级区间用交集 [expandHiZD, expandHiZG]。
    p.GG = Math.max(p.GG, cur.GG);
    p.DD = Math.min(p.DD, cur.DD);
    // 扩张/合并是更高层级中枢的形成，不应抹掉前一独立中枢在合并前
    // 已确认的三买/三卖。把旧结束事件作为历史记录保留；当前 endBy/stopIdx
    // 则继续代表合并后中枢最新的结束状态，供当前推演使用。
    const historyEnds = Array.isArray(p.historyEnds) ? p.historyEnds.slice() : [];
    if ((p.endBy === 'B3' || p.endBy === 'S3') && Number.isInteger(p.stopIdx)) {
      historyEnds.push({ endBy: p.endBy, stopIdx: p.stopIdx });
    }
    p.historyEnds = historyEnds;
    p.endBi = cur.endBi;
    p.endBy = cur.endBy;
    p.stopIdx = cur.stopIdx;
    p.stopBi = cur.stopBi;
    p.idxEnd = cur.idxEnd;
    p.extLen = p.idxEnd - p.idxStart + 1;
    p.subCount += 1;
    if (mergeKind === 'expand') {
      // 高一级中枢区间取两中枢波动范围的交集，画扩张档的框时用；本级别 ZG/ZD 不动。
      p.up = Math.max(p.up || 0, 2);
      p.hiZD = expandHiZD;
      p.hiZG = expandHiZG;
      p.expand = true;
    } else {
      // 延伸：级别不变，只把段数/波动范围并进来（框仍用前一个中枢的 ZG/ZD）
      p.ext = true;
    }
    p.up9 = !!p.up9 || (p.extLen || 0) >= 9;
    // 合并之后从哪一段重新起算：与下面非合并分支同一口径。
    //   合并块的最后一段 p.idxEnd 与走势同向，它后面那一笔就是「离开段」（连接段），
    //   按 29 课「中枢从离开段之后起算」「向上走势里的中枢一定是下-上-下」，
    //   新中枢必须跳过这一笔从再下一段起算；否则新中枢首段与走势同向，
    //   整个上涨趋势的中枢会变成「上-下-上」。
    //   例外：若后面那段本身就是反向（回抽段），那它就是新中枢的第一段，不能跳。
    const nxSeg = items[p.idxEnd + 1];
    const nextI = (nxSeg && nxSeg.dir === p.dir) ? p.idxEnd + 2 : p.idxEnd + 1;
    return { merged: true, nextI, kind: mergeKind };
  }

  // 步骤 4：中枢结束后从哪一段重新起算。
  //   起算点（原文口径）：区分 j 是「离开段」还是「回抽段」——
  //     · j 与突破方向同向 → j 是离开段（绳子），它不属于中枢，新中枢从 j+1 起；
  //     · j 反向（向上突破时整段仍在 ZG 上方的向下段）→ j 是回抽段，真正的离开段是
  //       j-1。此时把 j-1 从中枢里剔除（中枢退到 j-2 结束），新中枢从 j 起算。
  //   这就是原文「上涨中形成的走势中枢，从向下的线段开始算起」「从回落的高点算起」，
  //   含三买点的回抽段正是新中枢的第一段。
  function zsNextStart(items, cur, j, n, nineStop, forceEnd) {
    if (nineStop) return { i: cur.idxEnd + 1, fromRetrace: false };   // 九段封顶：下一段起算新中枢
    if (forceEnd >= 0) {
      // 跨界中枢的三段已经把新走势的进入段用掉了（边界在 i+1，新走势从 i+2 起），
      // 新走势的中枢要从 j = i+3 起算，这一段才是它进入段之后的第一段。
      return { i: j, fromRetrace: false };
    }
    const upLeave = items[j].lo > cur.ZG;               // true = 整段在中枢上方
    const leaveDir = upLeave ? 'up' : 'down';
    const jIsLeave = items[j].dir === leaveDir;
    if (jIsLeave) return { i: j + 1, fromRetrace: false };          // 顺向离开：j 是连接段
    // 反向段（回抽）：先把真正的离开段 j-1 剔除，中枢至少保留三段
    if (j - 1 >= cur.idxStart + 3) {
      cur.idxEnd = j - 2;
      cur.endBi = items[j - 2].endBi;
      cur.extLen = cur.idxEnd - cur.idxStart + 1;
      zsWaveOf(items, cur);                             // 剔除的那一段不能再算进波动区间
      if (cur.extLen >= 9) cur.up = Math.max(cur.up || 0, 1);
    }
    return { i: j, fromRetrace: true };                 // 新中枢从回抽段起算（含三买点的回抽段）
  }

  // 步骤 5：中枢状态与级别（图例按钮三选一 + 框上标记）：三套算法。
  //   不升级（plain）：中枢初始区间不动（头三段的重叠），不因延伸而改；只等三买/三卖结束，
  //     不按九段封顶。
  //   升级（两条路径，图上分开显示）：
  //     up9    —— 九段延伸升级：延伸达到 9 段（29 课：3 段成枢 + 6 段延伸 = 9 段），
  //               构成更大级别中枢，区间取前三组三段区间交集，之后仍延伸到三买/三卖；
  //     expand —— 中枢扩张升级：与前一中枢并为更大级别中枢（60 课中枢扩展，subCount>1），
  //               高一级区间取两中枢波动区间交集。
  //   stateWhy 保留细分来路（expand / up9 / ext / first / new），只用于悬浮说明。
  //
  // 九段升级的区间按「结合律」重算（原文两处口径）：
  //   ① @738278：「中枢的延伸不能超过5段，也就是一旦出现6段的延伸，加上形成中枢本身
  //      那三段，就构成更大级别的中枢了」——9 段 = 3 个次级别中枢；
  //   ② @1199960（问「前后两个中枢发生扩展形成 5F 中枢，区间如何确定」）答：
  //      「就是用结合律。例如原来九段的，三个三段结合起来看。」
    // 所以九段升级中枢的 [ZD,ZG] **不是**最初三段的区间，而是三个次级别走势类型的交集：
  //   @423130（问「形成更大级别的中枢，其区间是两个区间的总和吗」）答：
  //     「在周线上找次级别也就是日线上三段走势，按中枢的公式去确定」——是「三段走势」，
  //     不是「三个中枢」；走势类型的区间取它自己的最高/最低（含两端连接段）。
  //   @1042218 又答「延伸的只看前三段的区间，后面都是震荡」——9 段以上多出来的只是延伸。
  // 于是每个 3 段组合 = 一个次级别走势类型：
  //   走势_k = [min(lo_{3k..3k+2}), max(hi_{3k..3k+2})]
  //   大中枢 = [max(走势_k 低点), min(走势_k 高点)]；交集为空则无效。
  // 延伸循环内达到 9 段也即时调用；循环结束会再按最终 extLen 校准，
  // 回抽段剔除后从 9 退回 8 时由 !is9 分支还原初始区间。
  function zsUpgradeAll(zs, items) {
    for (let k = 0; k < zs.length; k++) {
      const z = zs[k];
      // 两个升级标志各自独立：expand 来自合并（subCount>1），up9 来自延伸段数（extLen>=9）。
      //   旧写法让 subCount 抢先，既并过又满 9 段的中枢拿不到九段重算（核查报告 F3）。
      const isExp = !!z.expand;                       // 只有定理二那种才是「扩张」
      const is9 = (z.extLen || 3) >= 9;
      z.up9 = is9; z.expand = isExp;
      z.stateWhy = isExp ? 'expand' : (is9 ? 'up9' : ((z.subCount || 1) > 1 || z.extLen > 3 ? 'ext' : (k === 0 ? 'first' : 'new')));
      z.state = isExp ? 'expand' : (is9 ? 'up9' : 'plain');
      z.lvl3 = false;
      if (!is9) {
        // 延伸后回抽段被剔除时可能从 9 段退回 8 段，随即还原初始区间。
        if (!isExp && Number.isFinite(z.ZG0)) { z.ZG = z.ZG0; z.ZD = z.ZD0; z.up = 0; }
        continue;                       // 九段重算只看段数，与是否合并无关
      }
      let zG = Infinity, zD = -Infinity, okTri = true;
      for (let g = 0; g < 3; g++) {
        const b0 = items[z.idxStart + g * 3], b1 = items[z.idxStart + g * 3 + 1], b2 = items[z.idxStart + g * 3 + 2];
        if (!b0 || !b1 || !b2) { okTri = false; break; }
        const gHi = Math.max(b0.hi, b1.hi, b2.hi);    // 该次级别走势的最高（不是组内小中枢的 ZG）
        const gLo = Math.min(b0.lo, b1.lo, b2.lo);    // 该次级别走势的最低（不是组内小中枢的 ZD）
        if (gHi < gLo) { okTri = false; break; }
        if (gHi < zG) zG = gHi;
        if (gLo > zD) zD = gLo;
      }
      if (okTri && zG >= zD) { z.ZG = zG; z.ZD = zD; z.lvl3 = true; z.up = Math.max(z.up || 0, 1); }
    }
    return zs;
  }

  function scanZs(items, merge, cuts, baseLevel, capNine, cutStrict) {
    // capNine：是否在「延伸满 9 段」处收尾。不升级档传 false —— 按用户 2026-11-20 的口径，
    // 中枢只由三买/三卖结束，震荡到多少段都不另起新中枢（100 段也一样）。
    const CAP9 = (capNine === undefined) ? true : !!capNine;
    // level 表示「这是哪个级别的中枢」：笔中枢 1、段中枢 2。级别由调用方给定——
    // 旧实现把 level 当「是否升级」用（1=不升级、2=九段或扩张），于是笔中枢和段中枢
    // 的 level 都是 1，同级别分解、区间套、背驰的 lvOk 全都没法比（《线段级核查报告》D 条）。
    const LV = baseLevel || 1;
    const zs = [];
    const n = items.length;
    // 走势分解点（第一类买卖点，见 buildBS）：中枢是走势内部的构件，不能一半在前一走势、
    // 一半在后一走势。cutSet 存「在第 k 项之后断开」的索引，候选中枢与延伸段都不得跨过它。
    // 解盘原文：「17-38 构成完成的 1 分钟上涨走势，围绕这 1 分钟上涨走势的最后一个中枢，
    // 还可以扩张出新的 1 分钟中枢的雏形」——一卖之后走势已结束，新中枢必须从新走势里重算。
    const cutSet = cuts && cuts.size ? cuts : null;
    const cutAfter = k => cutSet ? cutSet.has(k) : false;
    // cutSet 诊断：分解点被「段中跳过」「零宽/不重叠跳过」吞掉的次数。
    //   这些就是 Codex 说的「死角」候选——分解点没能在中枢边界上生效。
    const cutStats = { used: 0, cutInsideSkip: 0, cutBetweenMerge: 0, cutCrossed: 0 };

    // 进入段不参与中枢区间：中枢是「被围绕」的震荡区，必须由进入段之后的三段构成。
    //   上涨中枢 = a(涨) + 跌涨跌；下降中枢 = a(跌) + 涨跌涨。
    //   三段的第一段与 a 方向相反（连续段/笔方向天然交替），所以中枢一律从第 2 段/第 2 笔
    //   起算；数据起点那一段前面没有走势可确认，只能是 a 段的一部分，不能拿它定 ZG/ZD。
    //   若第 2 段起三段不重叠，说明进入段还没走完（a 段可含多段），继续往后找，
    //   直到出现第一个「跌涨跌 / 涨跌涨」的重叠区。
    let i = 1;
    // 「回抽段起算」的两个状态量：
    //   fromRetrace —— 当前 i 是不是「离开段之后的那一段回抽」。是的话它就是新中枢的法定首段
    //     （原文：「上涨中形成的走势中枢，从向下的线段开始算起」「回升、或上涨中的中枢从回落的高点算起」）。
    //   wantDir —— 回抽段起算失败（后三段不重叠）时锁定的方向：中枢仍然只能从这个方向的段起算，
    //     也就是「等下一次回落」，绝不能退回去把上涨的离开段当成中枢第一段。连续段方向天然交替，
    //     所以锁定方向后每推进一段就要跳过一段，正好落在下一个同向段上。
    let fromRetrace = false;
    let wantDir = null;
    while (i + 2 < n) {
      // 步骤 0a：走势起点（全序列首段、或分解点之后的第一段）是这条走势的进入段 a，
      // **不能**当中枢的第一段：上涨走势 a(涨) → 中枢是 a 之后的「跌涨跌」；
      // 下跌走势 a(跌) → 中枢是 a 之后的「涨跌涨」。
      // 原来只在全序列入口用 i=1 跳过第 0 项，跨走势分解点后没有重新跳过进入段，
      // 新走势的第一段就被并进了中枢区间，ZG/ZD 整体偏移（茅台日线 49 个笔中枢里有 10 个、
      // 中海油服 5F 74 个里有 15 个如此）。这里在每次推进后统一校正。
      // 分解点 k 之后，k+1 就是新走势的进入段 a，一律跳过（试过「改跳分解点那一段」，
      // 实测反而让 k+1 这个 a 段成为中枢首段，茅台/中海油服/伦敦金/沪深300 分别出现
      // 12/9/9/7 个「进入段当中枢首段」，已回退）。唯一的例外见下面 keepAsRetrace。
      if (i === 0 || (cutSet && cutAfter(i - 1))) {
        // 例外：分解点前一站就是中枢的离开段、本段又是「不回中枢」的回抽（三买/三卖的确认段），
        // 那这个分解点判早了——三买之后必然还要走中枢，走势不可能在离开段的高点就结束
        // （上证日线 B3@81 就是这种：分解点在 80，81 回抽不破 ZG，82 又创新高）。
        // 此时本段不按进入段跳过，直接当新中枢第一段。
        const pz = zs[zs.length - 1];
        const keepAsRetrace = pz && items[i] && pz.idxEnd >= i - 2
          && (items[i].lo > pz.ZG || items[i].hi < pz.ZD);
        if (!keepAsRetrace) {
          if (cutSet) cutStats.used += 1;
          i += 1; fromRetrace = false; wantDir = null; continue;
        }
        fromRetrace = true;      // 当回抽段起算：允许它跨过紧跟其后的分解点把三段走完
      }
      // 步骤 0b：回抽段锁定的方向还没轮到：这一段不是回抽，跳过（不破坏交替，只会落在下一个同向段）
      if (wantDir && items[i].dir !== wantDir) { i += 1; continue; }
      // 步骤 0c：分解点门禁——普通中枢不得跨过分解点；只有「首段正是含三买点的回抽段」才放行
      let cross = false;
      if (cutSet) {
        for (let q = i; q < i + 2; q++) if (cutAfter(q)) { cross = true; break; }
        // cutStrict：连「三买回抽段起算」这个例外也不放行——严格档要求「任何中枢内部都不含走势边界」，
        //   与 ④ 的审计口径一致（默认档保留例外，历史图不重画）。
        if (cross && (cutStrict || !fromRetrace)) {
          cutStats.cutInsideSkip += 1;
          i += 1; fromRetrace = false; continue;
        }
        if (cross) cutStats.cutCrossed += 1;
      }
      // 步骤 1：三段重叠才构成中枢
      const cur = zsBaseAt(items, i, LV);
      if (!cur) {
        // 回抽之后三段不重叠（涨得太快，第三段回落没回到首段的高点）：这不是「中枢从回抽起算」，
        // 只能等下一次回落再算——锁定回抽方向，别退回把离开段当首段（茅台 119.01 三买后就是这种）。
        if (fromRetrace) wantDir = items[i].dir;
        i += 1; fromRetrace = false; continue;
      }
      // 步骤 2：延伸（跨分解点才成形的中枢：三段凑齐就收尾，不再延伸——
      //   边界之后已经是新走势，延伸就会把新走势的段吞进旧中枢）
      const forceEnd = cross ? i + 2 : -1;
      const ext = zsExtendZs(items, cur, i, forceEnd, n, CAP9, cutStrict ? cutSet : null);
      // 步骤 3：中枢扩展在构建时就并，并从合并框之后重新起算
      const mg = zsMergeWithLast(items, zs, cur, cutSet, merge, cutStrict);
      if (mg.merged) {
        i = mg.nextI;
        fromRetrace = false; wantDir = null;
        continue;
      }
      zs.push(cur);
      // 步骤 4：结束后从哪一段重新起算
      if (ext.j >= n) break;                              // 中枢一路延伸到序列末尾
      {
        const nx = zsNextStart(items, cur, ext.j, n, ext.nineStop, forceEnd);
        i = nx.i; fromRetrace = nx.fromRetrace; wantDir = null;
      }
    }
    // 步骤 5：九段升级（不升级档不触发）
    if (CAP9) zsUpgradeAll(zs, items);
    // 只读诊断：挂成不可枚举属性，不污染中枢数组的深比较
    Object.defineProperty(zs, 'cutStats', { value: cutStats, enumerable: false });
    return zs;
  }

  // 笔中枢：level=1 不合并（买卖点用），level=2 合并（画框与动力学用）
  function buildBiZs(bis, merge, cuts, capNine, cutStrict) {
    // dir 必须带上：要区分「离开段」与「回抽段」。
    return scanZs(bis.map((b, i) => ({ hi: b.hi, lo: b.lo, dir: b.dir, startBi: i, endBi: i })), !!merge, cuts, 1, capNine, cutStrict);
  }

  // 标准特征序列：把特征序列的每一元素看作一根K线，做非包含处理（67课：
  // 「如同一般K线图中找分型的方法，也存在所谓的包含关系，也可以对此进行非包含处理」）。
  // 包含处理必须「包含方向全程不变」——
  //   向上线段取高高、向下线段取低低，方向由线段（或所考察的那条序列）决定，中途绝不翻转。
  // 这与「K线包含处理随走势自适应方向」不同：特征序列的方向就是它所属线段的方向。
  // loop=true 时反复处理到任意相邻两元素再无包含为止（资料 1.4.12 第三步的要求，
  //   第二特征序列没有假定转折点，必须迭代收敛；第一特征序列只需一遍）。
  // 同时记录极值来自哪一根原笔（hiBi/loBi）与横向范围（sBi/eBi），供分型还原与绘制。
  function featMerge(elems, dir, loop) {
    let arr = elems.map(e => ({ hi: e.hi, lo: e.lo, hiBi: e.bi, loBi: e.bi, sBi: e.bi, eBi: e.bi, n: 1 }));
    const maxPasses = loop ? arr.length : 1;
    for (let pass = 0; pass < maxPasses; pass++) {
      let merged = false;
      let outLen = 0;
      for (let r = 0; r < arr.length; r++) {
        const e = arr[r];
        if (outLen) {
          const last = arr[outLen - 1];
          const contains = (e.hi <= last.hi && e.lo >= last.lo) || (e.hi >= last.hi && e.lo <= last.lo);
          if (contains) {
            merged = true;
            if (dir === 1) {
              if (e.hi > last.hi) { last.hi = e.hi; last.hiBi = e.hiBi; }
              if (e.lo > last.lo) { last.lo = e.lo; last.loBi = e.loBi; }
            } else {
              if (e.hi < last.hi) { last.hi = e.hi; last.hiBi = e.hiBi; }
              if (e.lo < last.lo) { last.lo = e.lo; last.loBi = e.loBi; }
            }
            last.eBi = e.eBi;
            last.n += e.n;
            continue;
          }
        }
        arr[outLen++] = e;
      }
      arr.length = outLen;
      if (!merged) break;
    }
    return arr;
  }

  function appendFeatMerged(arr, e, dir) {
    let cur = { hi: e.hi, lo: e.lo, hiBi: e.bi, loBi: e.bi, sBi: e.bi, eBi: e.bi, n: 1 };
    while (arr.length) {
      const last = arr[arr.length - 1];
      const contains = (cur.hi <= last.hi && cur.lo >= last.lo) || (cur.hi >= last.hi && cur.lo <= last.lo);
      if (!contains) break;
      if (dir === 1) {
        if (cur.hi > last.hi) { last.hi = cur.hi; last.hiBi = cur.hiBi; }
        if (cur.lo > last.lo) { last.lo = cur.lo; last.loBi = cur.loBi; }
      } else {
        if (cur.hi < last.hi) { last.hi = cur.hi; last.hiBi = cur.hiBi; }
        if (cur.lo < last.lo) { last.lo = cur.lo; last.loBi = cur.loBi; }
      }
      last.eBi = cur.eBi;
      last.n += cur.n;
      cur = arr.pop();
    }
    arr.push(cur);
  }

  // 一笔 → 特征序列元素
  const featOf = (bis, j) => ({ hi: bis[j].hi, lo: bis[j].lo, bi: j });

  // 线段的特征序列（67课）：以线段起点后的第一笔（必为反向笔）为首元素，隔一笔取一个。
  // 向上线段的特征序列 = 其中的向下笔；向下线段 = 其中的向上笔。
  function segFeatRaw(bis, start, end) {
    const raw = [];
    const stop = Math.min(end, bis.length - 1);
    for (let k = start + 1; k <= stop; k += 2) raw.push({ hi: bis[k].hi, lo: bis[k].lo, bi: k });
    return raw;
  }

  // 逐段生成「标准特征序列」：把一条线段里的特征序列按线段方向做包含处理，得到标准序列。
  // 方向全程固定（资料 1.4.9）：向上线段取高高、向下线段取低低，中途不翻转。
  // 每段附带 raw（处理前）与 std（处理后），供页面把包含处理前后的笔区间画出来对照。
  // pending 段（尚未确认结束）同样生成，画成虚线，便于观察当下的分型构造。
  function buildStdFeats(bis, segs, pending) {
    const out = [];
    const add = (start, end, isPend) => {
      if (start == null || end == null || end <= start) return;
      const up = bis[start].dir === 'up';
      // 只取段内元素：线段结束于同向笔，而特征序列元素全是反向笔（段内最后一根是 end-1）。
      // 段外那一笔（end+1，下一段的起笔）不并入本段，否则区间框会越过线段终点。
      const raw = segFeatRaw(bis, start, end);
      if (!raw.length) return;
      const std = featMerge(raw, up ? 1 : -1, false);
      out.push({
        start, end, dir: up ? 'up' : 'down', pending: !!isPend,
        raw, std,
        merged: std.filter(e => e.n > 1).length,
      });
    };
    for (const s of segs) add(s.start, s.end, false);
    if (pending) add(pending.start, bis.length - 1, true);
    return out;
  }

  // 求从 start 笔开始的线段终点（返回结束笔在 bis 中的索引）
  //   -1：暂时无法确认（线段延伸到当前可见极值）
  //   -2：起点本身不成立（前三笔无重叠），由调用方后移一笔重找起点
  //
  // 算法依据用户确认的特征序列分型法口径：
  //   ① 线段至少三笔；第一特征序列从起点后的第一根反向笔开始，隔笔取元素；
  //   ② 第一特征序列先按原线段方向做包含处理，再检查标准特征序列的分型。
  //      当前实现将整条第一特征序列统一处理，包含关系可以跨越假想转折点；
  //   ③ 向上笔开始的线段只检查顶分型，向下笔开始的线段只检查底分型；
  //   ④ 第一、第二特征序列元素之间无缺口时，按第一种情况检查；
  //      有缺口时，构造第二特征序列，必须出现相应的反向分型，才满足第二种情况；
  //   ⑤ 第二特征序列同样先按原线段方向做包含处理。当前实现从候选终点之后扫描到
  //      当前可用笔序列末端；不把「缺口是否回补」当作第二序列分型成立的必要条件；
  //   ⑥ shapeOK 与 reverseOK 是现有实现中的端点形态和反向结构校验；
  //      fallback 仅表示暂定候选，不等于已经满足特征序列分型的理论确认条件。
  //   ⑦ 段的两端仍须满足一顶一底及段内极值约束。
  function findSegEnd(bis, start, depth, info) {
    depth = depth || 0;
    const up = bis[start].dir === 'up';
    const dir = up ? 1 : -1;

    if (start + 2 >= bis.length) return -1;
    {
      const p0 = bis[start], p1 = bis[start + 1], p2 = bis[start + 2];
      const lo = Math.max(p0.lo, p1.lo, p2.lo), hi = Math.min(p0.hi, p1.hi, p2.hi);
      if (hi < lo) return -2;   // 前三笔无重叠，此起点不成线段
    }

    // ⑦ 段的两端必须一顶一底（78课「顶肯定要高于底」）
    const shapeOK = (k) => {
      if (up ? !(bis[k].hi > bis[start].lo) : !(bis[k].lo < bis[start].hi)) return false;
      for (let j = start + 1; j <= k; j += 2) {
        if (up ? bis[j].lo < bis[start].lo : bis[j].hi > bis[start].hi) return false;
      }
      for (let j = start; j <= k; j++) {
        if (up ? bis[j].hi > bis[k].hi : bis[j].lo < bis[k].lo) return false;
      }
      return true;
    };

    // ⑥ 反向线段验证：只做一层，避免递归爆炸；末端反向走势尚未走完时按成立处理。
    const reverseOK = (k) => {
      if (depth > 0) return true;
      if (k + 3 >= bis.length) return false;
      return findSegEnd(bis, k + 1, depth + 1) > k;
    };

    let fallback = -1;   // 反向验证链在末端断掉时的兜底终点
    // 候选终点之后若又被同向笔创出更极端的点，说明那里不是线段的端点（线段还在延伸）。
    // 这种候选只能当作「数据末端尚未走完」的兜底，不能当成走势中途的段结束。
    const extendable = (k) => {
      for (let j = k + 2; j < bis.length; j += 2) {
        if (up ? bis[j].hi > bis[k].hi : bis[j].lo < bis[k].lo) return true;
      }
      return false;
    };
    // Incrementally standardize the first feature sequence. A gap fractal freezes
    // Y1-Y3 and switches to the reverse feature sequence; later elements must not
    // merge back through Y3. No-gap candidates retain the existing scan behavior.
    const std = [];
    let switchedToSecond = false;
    for (let j = start + 1; j < bis.length && !switchedToSecond; j += 2) {
      appendFeatMerged(std, featOf(bis, j), dir);
      for (let t = 1; t + 1 < std.length; t++) {
        const Y1 = std[t - 1], Y2 = std[t], Y3 = std[t + 1];
        // 67 课：向上段的特征序列（向下笔）成顶分型、向下段（向上笔）成底分型。
        const fx = up ? (Y2.hi > Y1.hi && Y2.hi > Y3.hi) : (Y2.lo < Y1.lo && Y2.lo < Y3.lo);
        if (!fx) continue;
        const k = up ? Y2.hiBi - 1 : Y2.loBi - 1;
        if (k < start + 2 || k + 1 >= bis.length) continue;
        if (up ? bis[k].dir !== 'up' : bis[k].dir !== 'down') continue;
        if (!shapeOK(k)) continue;
        const gap = up ? (Y1.hi < Y2.lo) : (Y2.hi < Y1.lo);

        if (!gap) {
          // ④ 第一种情况：特征序列无缺口，分型成立即可确认
          if (reverseOK(k)) { if (info) info.case = 'nogap'; return k; }
          if (!extendable(k)) { if (info) info.case = 'nogap1'; return k; }
          fallback = k;
          continue;
        }

        // ⑤ 第二种情况：冻结 Y1-Y3，只在假定转折后的反向特征序列找确认分型。
        const second = [];
        for (let j = k + 2; j < bis.length; j += 2) second.push(featOf(bis, j));
        switchedToSecond = true;
        if (second.length >= 3) {
          const filled = up ? second.some(e => e.lo <= Y1.hi) : second.some(e => e.hi >= Y1.lo);
          const std2 = [];
          let ok2 = false;
          for (const e of second) {
            appendFeatMerged(std2, e, dir);
            for (let j = 1; j + 1 < std2.length; j++) {
              const a = std2[j - 1], b = std2[j], c = std2[j + 1];
              if (up ? (b.lo < a.lo && b.lo < c.lo && b.hi < a.hi && b.hi < c.hi)
                     : (b.hi > a.hi && b.hi > c.hi && b.lo > a.lo && b.lo > c.lo)) {
                ok2 = true;
                break;
              }
            }
            if (ok2) break;
          }
          if (ok2 && reverseOK(k)) { if (info) info.case = filled ? 'gap2' : 'gap'; return k; }
        }
        if (!extendable(k)) fallback = k;
        break;
      }
    }
    if (fallback >= 0) { if (info) { info.fb = true; info.case = 'fb'; } return fallback; }

    // B（核查报告 B）：数据末端还在创同向新极值 → 这一段是「进行中」，端点取当前的段内极值笔。
    //   旧实现这里直接 return -1，调用方后移一笔重找起点，结果整段被当成「不存在」：
    //   42 根合成数据（6 笔）一条线段都划不出来，实盘末端也会时有时无。
    //   原文 55768 要求的是「并成一段 / 继续延伸」，不是「没有段」。
    {
      let extK = start;
      for (let j = start + 2; j < bis.length; j += 2) {
        if (up ? bis[j].hi > bis[extK].hi : bis[j].lo < bis[extK].lo) extK = j;
      }
      // 只有 extK 之后已经没有同向笔时才兜底（即数据末端）：中途若还有同向笔可延伸，
      // 说明这里的转折没被确认，交给调用方后移起点，不要造出一条「中途虚线」的段。
      if (extK > start && extK + 2 >= bis.length && shapeOK(extK)) {
        if (info) { info.fb = true; info.case = 'fb'; }
        return extK;
      }
    }

    // 资料「一笔成段」：突然逆着走势而来的大力度一笔（跳空缺口是典型），
    // 缺口前后高低点的范围超过前一线段，虽然只有一笔，也当成一个线段——
    // 「缺口可以看成三个缺口的迭加（0=0+0+0），这样就有三笔以上了」。
    // 这里只判该笔自身：它的极值此后不再被同向笔超越，说明线段就结束在它这里，
    // 而这根笔独占整段（后面再没有能与之并列的笔）。
    {
      const b = bis[start];
      let alone = start + 1 < bis.length;
      for (let j = start + 2; j < bis.length && alone; j += 2) {
        if (up ? bis[j].hi > b.hi : bis[j].lo < b.lo) alone = false;
      }
      if (alone) { if (info) info.case = 'alone'; return start; }
    }
    return -1;
  }

  // 线段序列的合并校正（78课）：
  //   「同一线段中，两端的一顶一底，顶肯定要高于底，如果你划出一个不符合这基本要求的
  //     线段，那肯定是划错了」；「任何一段都是破坏前一段的，如果违反这个原则，划分一定有问题」。
  // 注意判据归属（线段核查报告 C）：这里只检查「这一段自己的终点有没有越过自己的起点」，
  // 即 78 课「顶必须高于底」这一条；「后段是否破坏前段」由 buildSegments 的逆时间前移负责
  // （反向段内部若含越过前段极值的同向笔，那条反向段会被整段撤掉）。
  // 逐条向后走：若某条线段的终点没能越过自己的起点（向上线段顶低于底、向下线段底高于顶），
  // 或与上一条同向（中间那笔折返根本没成段），说明这段折返属于前一线段的内部次级波动，
  // 按「A、B、C 加起来只能算一个线段」并入前一段，方向沿用前一段、终点取更极端的那个。
  function normalizeSegments(bis, segs) {
    let cur = segs.map(s => ({ ...s }));
    // 合并可能引出一连串新的同向/无效段，反复收敛
    for (let round = 0; round < 8; round++) {
      const out = [];
      let merged = false;
      for (const s of cur) {
        const p = out[out.length - 1];
        if (!p) { out.push(s); continue; }
        const sEndExt = s.dir === 'up' ? bis[s.end].hi : bis[s.end].lo;
        const sStartExt = s.dir === 'up' ? bis[s.start].lo : bis[s.start].hi;
        const sValid = s.dir === 'up' ? sEndExt > sStartExt : sEndExt < sStartExt;
        if (s.dir === p.dir || !sValid) { 
          // 并入前一段：终点吸附到最后一段的终点，并校正终点笔的类型——
          // 78课：向上线段一定结束于向上笔、向下线段一定结束于向下笔。
          let end = s.end;
          if (bis[end].dir !== p.dir) end -= 1;
          // 终点只能向「更极端」的方向吸附。后一段的终点如果还没前一段极端，
          // 说明它其实是前一段内部的次级波动：并进来可以，但不能把段终点从
          // 段内最高/最低处拖下来（601808 30 分 44 段：11.99→13.93 之后又冒出一个
          // 12.58 的同向段，旧写法把终点改到 12.58，看着就成了「线段 44 划错」）。
          const pExt = p.dir === 'up' ? bis[p.end].hi : bis[p.end].lo;
          const nExt = p.dir === 'up' ? bis[end].hi : bis[end].lo;
          const moreExt = p.dir === 'up' ? nExt >= pExt : nExt <= pExt;
          let extended = false;
          if (end > p.end && moreExt) { p.end = end; extended = true; }
          // prov 只在并入的段真正延长了 p 的终点时传递：若 p 已是确认段、s 只是后续
          // 未确认的同向走势（极值还没 p 极端），不能把 p 洗回 prov——否则 30 分 601808：
          // 395→405 已 nogap1 确认，会被后面的同向 fb 段 415→419 污染成进行中段，
          // 导致 13.93→11.74 的下跌段被吞掉（pendingSegment 也从 395 起算成 up）。
          if (s.prov && extended) p.prov = true;
          merged = true;
          continue;
        }
        out.push(s);
      }
      cur = out;
      if (!merged) break;
    }
    return cur;
  }

  // 资料「一笔成段」的力度校验：只有「逆着前一线段、且缺口前后高低点的范围超过
  // 前一线段」的一笔，才配单独算作一个线段（原文举 530 的缺口为例）；
  // 若这一笔的幅度还没前一段大，那它只是前一段内部的次级波动，不能成段。
  function oneStrokeSegOK(bis, i, prev) {
    if (!prev) return false;
    const b = bis[i];
    const p0 = bis[prev.start], p1 = bis[prev.end];
    const hi = prev.dir === 'up' ? p1.hi : p0.hi;
    const lo = prev.dir === 'up' ? p0.lo : p1.lo;
    const amp = b.hi - b.lo, pamp = hi - lo;
    if (pamp <= 0 || amp <= pamp) return false;
    return b.dir === 'down' ? b.lo < lo : b.hi > hi;
  }

  // 逆向缺口：这一笔内部存在与笔方向一致的跳空缺口（相对前一段是逆势缺口）。
  function reverseGapOK(bis, i, m) {
    if (!m) return false;
    const b = bis[i];
    if (b.s == null || b.e == null) return false;
    const lo = Math.max(0, Math.min(b.s, b.e)), hi = Math.min(m.length - 1, Math.max(b.s, b.e));
    for (let j = lo + 1; j <= hi; j++) {
      const p = m[j - 1], q = m[j];
      if (p && q && (b.dir === 'up' ? q.l > p.h : q.h < p.l)) return true;
    }
    return false;
  }

  // 末端「暂时划不出段」的容忍窗口（单位：笔）。起点紧接上一段、且剩余笔数不足这个数时，
  // 认为后面的走势还没走完（未完成段交给 pendingSegment 画虚线），不再后移起点去凑兜底段。
  // 原文没规定根数，12 是 30F/日线实测能盖住 2~3 个次级别折返的经验值：
  // 调大 → 末段更容易被当成「未完成」；调小 → 末端更容易冒出 prov 兜底段。
  const SEG_TAIL_WINDOW = 12;

  // 普通兜底「一笔成段」默认关闭；但紧接前段的「逆向缺口」是独立特例，不受此开关限制。
  // 依据资料 67 课「缺口可看作三个缺口迭加」：judgeSegments 前面的 reverseGapOK 分支
  // 保留该特例；本开关只控制 findSegEnd 返回 end===i 时的普通兜底分支。
  const ALLOW_ONE_STROKE_SEG = false;

  // ══════════════════════════════════════════════════════════════════════════
  // 线段判定（judge）：纯粹的缠论判定。输入笔序列，输出原始段划分。
  //   本函数只做「这一段结束了吗」，不补缝、不并段、不回填起点——任何为了让图面连续
  //   或好看而做的修改，都属于下一层的后处理，不得混进判定里（否则无法判断某个段的
  //   结束到底是缠论结论还是工程补丁）。
  // ══════════════════════════════════════════════════════════════════════════
  function judgeSegments(bis, m) {
    const segs = [];
    let i = 0;
    while (i < bis.length) {
      const prev = segs[segs.length - 1];
      // 逆向缺口独立成段：紧接前段的逆势大力度缺口笔，按一笔成段处理。
      if (prev && i === prev.end + 1 && reverseGapOK(bis, i, m) && oneStrokeSegOK(bis, i, prev)) {
        segs.push({ start: i, end: i, dir: bis[i].dir, gap: true, case: 'alone', level: 2 });
        i += 1;
        continue;
      }
      if (i + 2 >= bis.length) break;
      const _info = {};
      const end = findSegEnd(bis, i, 0, _info);
      // -2：此起点前三笔无重叠、本来就不成线段 → 起点后移一笔重试，
      // 让线段从真正能成立的那个端点起步（通常就是第一个顶/底分型）。
      if (end === -2) { i += 1; continue; }
      // 一笔成段：该笔独占整段（资料：逆势大力度缺口，缺口可看作三个缺口迭加）。
      if (end === i) {
        // 一笔成段只能紧接上一段（中间不能有未覆盖的笔）：
        // 否则末尾随便一根大阳/大阴线都会被判成独立线段，把前面十几笔走势整段吞掉。
        const prevEnd = segs.length ? segs[segs.length - 1].end : -1;
        if (ALLOW_ONE_STROKE_SEG && i === prevEnd + 1 && oneStrokeSegOK(bis, i, segs[segs.length - 1])) {
          segs.push({ start: i, end: i, dir: bis[i].dir, gap: true, case: 'alone', level: 2 });
        }
        i += 1;
        continue;
      }
      // -1：这个起点暂时划不出线段（末端走势还没走完，或它本身不是段内极值）。
      // 以往在这里直接收尾，会让「一次判不出」把后面整段行情全丢掉（上证 2013 年
      // 之后整片消失就是这个原因）。改为后移一笔继续找起点，宁可留一点空隙，
      // 也不能让后面的走势没有线段。
      if (end < 0 || end <= i) {
        // 这个起点正是上一段的紧接下一笔（线段的正常续接位置）：说明后面的走势还没走完，
        // 或反向那一段尚未被确认。此时应当收尾，把余下部分交给 pendingSegment 画虚线。
        // 继续后移起点只会在中途造出兜底段（prov）或单笔段，再被 normalizeSegments 并回前段，
        // 结果就是末段终点被拖到数据末端（601808 30 分：35→45 的顶被并成 35→53）。
        if (segs.length && i === segs[segs.length - 1].end + 1
            && i + SEG_TAIL_WINDOW >= bis.length) break;
        i += 1; continue;
      }
      // prov：终点只是「反向特征序列还没成笔，先按末端极值兜底」——这一段还不能算确认，
      // 主图上要用虚线画，提示「后面一根反向笔走完前，段还可能延长」。
      segs.push({ start: i, end, dir: bis[i].dir, prov: !!_info.fb, case: _info.case || 'fb', level: 2 });
      i = end + 1;
    }
    return segs;
  }

  // ══════════════════════════════════════════════════════════════════════════
  // 线段后处理（repair）：工程修复，只允许「向前合并 / 延长端点 / 回填起点」，
  //   禁止凭空生成新段，也禁止让段与段之间出现空隙或重叠。
  //   顺序固定：fillSegGaps（补缝）→ A 校验（逆时间传递）→
  //             normalizeSegments（同向伪段并回）→ pullBackStarts（起点回填）
  //   收尾用 assertSegInvariants 严格校验：后处理改了端点，必须仍然满足结构不变量。
  // ══════════════════════════════════════════════════════════════════════════
  function postProcessSegments(bis, raw) {
    const segs = raw.slice();
    const segsOrig = segs; // 原始判定结果（补缝前）
    const filled = fillSegGaps(bis, segs);

    // A（核查报告 A / 原文 55725「线段的破坏是可以逆时间传递的」）：
    //   段端点必须是「到下一段起点之前」的段内极值。若后面还有同向笔越过它，说明这段
    //   其实没结束——把端点前移过去；把中间那条反向段的笔吞掉时，那条反向段就整段撤掉
    //   （等价于原文 55768「A、B、C 加起来只能算一个线段」）。
    //   旧实现不查这一条：端点停在半山腰，后面的同向新高被反向段吃掉，
    //   结果是「新 K 线一到，前面画好的段整段消失」（实测 121 档里 9 档）。
    for (let round = 0; round < 8 && filled.length; round++) {
      let changed = false;
      for (let si = 0; si < filled.length; si++) {
        const a = filled[si];
        const stop = si + 2 < filled.length ? filled[si + 2].start : bis.length;
        let extK = a.end;
        for (let j = a.end + 2; j < stop; j += 2) {
          if (a.dir === 'up' ? bis[j].hi > bis[extK].hi : bis[j].lo < bis[extK].lo) extK = j;
        }
        if (extK <= a.end) continue;
        const b = filled[si + 1];
        // 端点只能前移到「下一段起点之前」这段空隙里。一旦越过下一段起点，
        // 说明那里确实走出了反向线段（它的特征是成立的），本段就此结束——
        // 不能吞并（上证指数日线 76 段被连锁并成 3 段/5 段就是这么来的）。
        if (b && extK >= b.start) {
          // 临时反向段若随后又被跌破其起点，它只是未确认的反射走势，不能挡住前段延长：
          // 后一段恰接在 extK 之后时，撤销这条临时反向段，把原段端点延到新极值。
          const c = filled[si + 2];
          const breaksB = a.dir === 'down' ? bis[extK].lo < bis[b.start].lo : bis[extK].hi > bis[b.start].hi;
          if (b.prov && breaksB && (!c || c.start === extK + 1)) {
            filled.splice(si + 1, 1);
            a.end = extK;
            changed = true;
            break;
          }
          continue;
        }
        a.end = extK;
        changed = true;
        break;
      }
      if (!changed) break;
    }

    // prov 表示该段终点来自末端兜底、尚未满足理论确认条件。
    // 后面出现新段本身不能证明这个暂定终点正确，因此这里不自动清除 prov；
    // 只有后续独立结构校验明确撤销/改写该段时，才由对应逻辑处理其状态。
    // 78课形态自检：顶必须高于底、每一段必须被后一段破坏，不满足的按「A、B、C
    // 只能算一个线段」并入前一段（否则会出现"向上线段最高点低于起点"这类明显错误）。

    const norm = normalizeSegments(bis, filled);
    const out = pullBackStarts(bis, norm);
    // 诊断信息用不可枚举属性挂载：不污染 segments 的深比较/JSON 输出
    Object.defineProperty(out, 'inv', { value: assertSegInvariants(bis, out), enumerable: false });
    return out;
  }

  // 结构不变量。
  //   hard（必须成立，否则线段不可用）：
  //     ① 端点索引合法（0 ≤ start ≤ end < 笔数）
  //     ② 段方向 = 首笔方向（向上段必从向上笔起步）
  //     ③ 相邻段首尾相接：segs[k].start === segs[k-1].end + 1（不重叠、不漏笔）
  //     ④ 方向交替
  //     ⑤ 段内笔数为奇数（上下笔天然交替，偶数说明端点落在同一侧）
  //   soft（缠论要求，但现行实现存在已知偏差：只记录、不抛错）：
  //     ⑥ 向上段终点是段内最高、起点是段内最低（反向对称）
  //     ⑦ case 取值合法
  //   返回 { hard: string[], soft: string[], ok }
  const SEG_CASES = new Set(['nogap', 'nogap1', 'gap', 'gap2', 'fb', 'alone']);
  function assertSegInvariants(bis, segs) {
    const hard = [], soft = [];
    if (!Array.isArray(bis)) return { hard: ['bis 不是数组'], soft, ok: false };
    for (let k = 0; k < segs.length; k++) {
      const s = segs[k], at = 'segs[' + k + ']';
      if (!(s.start >= 0 && s.start <= s.end && s.end < bis.length)) { hard.push(at + ' 端点越界'); continue; }
      if (!bis[s.start] || s.dir !== bis[s.start].dir) hard.push(at + ' 方向与首笔不符');
      if ((s.end - s.start) & 1) hard.push(at + ' 段内笔数为偶数');
      if (k > 0) {
        const q = segs[k - 1];
        if (s.start !== q.end + 1) hard.push(at + ' 与前段不连续(' + q.end + '→' + s.start + ')');
        if (s.dir === q.dir) hard.push(at + ' 与前段同向');
      }
      let hi = -Infinity, lo = Infinity, hiAt = -1, loAt = -1;
      for (let j = s.start; j <= s.end; j++) {
        if (bis[j].hi > hi) { hi = bis[j].hi; hiAt = j; }
        if (bis[j].lo < lo) { lo = bis[j].lo; loAt = j; }
      }
      if (s.dir === 'up') {
        if (hiAt !== s.end) soft.push(at + ' 向上段终点不是段内最高(最高在笔 ' + hiAt + ')');
        if (loAt !== s.start) soft.push(at + ' 向上段起点不是段内最低(最低在笔 ' + loAt + ')');
      } else {
        if (loAt !== s.end) soft.push(at + ' 向下段终点不是段内最低(最低在笔 ' + loAt + ')');
        if (hiAt !== s.start) soft.push(at + ' 向下段起点不是段内最高(最高在笔 ' + hiAt + ')');
      }
      if (!SEG_CASES.has(s.case)) soft.push(at + ' case 非法: ' + s.case);
    }
    return { hard, soft, ok: hard.length === 0 && soft.length === 0 };
  }

  // 线段划分入口：判定 → 后处理 → 不变量校验。
  function buildSegments(bis, m) {
    const raw = judgeSegments(bis, m);
    const out = postProcessSegments(bis, raw);
    // 结构不变量被破坏说明后处理写出了非法段：不静默吞掉，交给日志与测试。
    if (out.inv.hard.length) console.warn('[chan] 线段结构不变量被破坏: ' + out.inv.hard.join('; '));
    Object.defineProperty(out, 'rawCount', { value: raw.length, enumerable: false });
    return out;
  }

  // 段起点回填：normalize 把「同向的伪段」并进前一段后，中间会留下一截没人认领的笔，
  // 后一段的起点就落在半山腰（601808 30 分：44 段 11.99→13.93，之后 13.93→12.20 的
  // 下跌没成段，45 段的起点就从 12.58 起步，图上看着像「44 划错」）。
  // 这里把后一段的起点退回「前面那截里最极端的同向笔」，前提是退回去以后更极端。
  function pullBackStarts(bis, segs) {
    for (let k = 1; k < segs.length; k++) {
      const p = segs[k - 1], s = segs[k];
      if (s.start <= p.end + 1) continue;
      let best = -1;
      for (let j = p.end + 1; j <= s.start - 1; j++) {
        if (bis[j].dir !== s.dir) continue;
        if (best < 0) { best = j; continue; }
        if (s.dir === 'up' ? bis[j].lo < bis[best].lo : bis[j].hi > bis[best].hi) best = j;
      }
      if (best < 0) continue;
      const moreExt = s.dir === 'up' ? bis[best].lo < bis[s.start].lo : bis[best].hi > bis[s.start].hi;
      if (moreExt) s.start = best;
    }
    return segs;
  }

  // 补缝：起点后移时，中间那几笔既没能延伸前一段、又构不成新的线段（例如窄幅震荡里
  // 前三笔毫无重叠）。它们本就是前一段内部的次级波动，并回前一段即可；
  // 否则图上会看到线段与线段之间断开一截，像是走势「丢了」。
  function fillSegGaps(bis, segs) {
    for (let k = 1; k < segs.length; k++) {
      const p = segs[k - 1], s = segs[k];
      if (s.start <= p.end + 1) continue;
      let end = s.start - 1;
      if (bis[end].dir !== p.dir) end -= 1;   // 段必须结束在与自身方向一致的笔上
      if (end <= p.end) continue;
      // 延长后仍须保持「向上段终点高于起点、向下段终点低于起点」，
      // 且终点仍要是段内最极端的那一点（向上段最高、向下段最低），否则不动。
      let ok = p.dir === 'up' ? bis[end].hi > bis[p.start].lo : bis[end].lo < bis[p.start].hi;
      for (let j = p.start; j <= end && ok; j++) {
        if (p.dir === 'up' ? bis[j].hi > bis[end].hi : bis[j].lo < bis[end].lo) ok = false;
      }
      if (ok) p.end = end;
    }
    return segs;
  }

  // 笔序列末端补一根「进行中的笔」。
  // 最后一笔的终点往往还没被反向分型确认（数据末尾天然如此），而线段划分要看这段
  // 未确认的走势：少了它，线段末端会整体慢一拍，甚至把最后一大段行情判成"未成段"。
  // 规则：最后一笔之后若还在同向创新极值，就延长该笔；否则补一笔反向的进行中笔。
  function withPendingTail(bis, m, bars) {
    if (!bis.length || !m.length || !bars.length) return bis;
    const last = bis[bis.length - 1];
    const lastM = m[last.e];
    const lastRaw = lastM ? lastM.e : bars.length - 1;
    if (lastRaw >= bars.length - 1) return bis;
    let hi = -Infinity, lo = Infinity, hiAt = -1, loAt = -1;
    for (let k = lastRaw + 1; k < bars.length; k++) {
      if (bars[k].h > hi) { hi = bars[k].h; hiAt = k; }
      if (bars[k].l < lo) { lo = bars[k].l; loAt = k; }
    }
    const out = bis.slice();
    const eM = m.length - 1;
    if (last.dir === 'up') {
      if (hi > last.hi) {
        out[out.length - 1] = { dir: 'up', lo: last.lo, hi, s: last.s, e: eM };
        // 新高之后若还有回落，补一笔反向的进行中笔：否则新高的那根 K 线整体被并进
        // 「最后一笔」里，段终点永远停在旧高点、也不会随突破更新。
        let rl = Infinity;
        for (let k = hiAt + 1; k < bars.length; k++) if (bars[k].l < rl) rl = bars[k].l;
        if (rl < Infinity) out.push({ dir: 'down', hi, lo: rl, s: last.e, e: eM });
      } else out.push({ dir: 'down', hi: last.hi, lo, s: last.e, e: eM });
    } else {
      if (lo < last.lo) {
        out[out.length - 1] = { dir: 'down', lo, hi: last.hi, s: last.s, e: eM };
        let rh = -Infinity;
        for (let k = loAt + 1; k < bars.length; k++) if (bars[k].h > rh) rh = bars[k].h;
        if (rh > -Infinity) out.push({ dir: 'up', lo, hi: rh, s: last.e, e: eM });
      } else out.push({ dir: 'up', lo: last.lo, hi, s: last.e, e: eM });
    }
    return out;
  }

  // 进行中线段（尚未被特征序列分型确认）：从最后一条线段之后的第一笔起，
  // 方向即该笔方向；终点取「当前段内的极值笔」，而不是最新价——
  // 上升段尚未确认结束，其终点只会是段内最高点（可能继续抬高），不会随回落而移动。
  // 笔数下限：原文 65 课「线段至少由三笔构成」，所以不足三笔时根本还谈不上「线段」，
  // 不能画成进行中的段线（2026-11-26：此前只要两笔就画，段一结束就立刻甩出一条预测线，
  // 看着像连到了最新K线）。
  function pendingSegment(bis, segs) {
    const start = segs.length ? segs[segs.length - 1].end + 1 : 0;
    if (start + 2 >= bis.length) return null;    // 不足三笔，还不构成线段
    const dir = bis[start].dir;
    let ext = start;
    for (let k = start + 2; k < bis.length; k += 2) {
      if (dir === 'up' ? bis[k].hi > bis[ext].hi : bis[k].lo < bis[ext].lo) ext = k;
    }
    // level：进行中的段同样是 2 级（审查条目 1.8 / M1），级别不因「未完成」而缺失
    return { start, ext, dir, level: 2 };
  }

  // 线段中枢：由连续至少三线段重叠构成。规则与笔中枢完全一致（把线段当作次级别走势）。
  //   区间 = [max(三线段低点), min(三线段高点)]；某段整段脱离区间即结束，该段为连接段。
  //
  // 线段的高低点取「端点 ∪ 段内所有笔的极值」，即资料 1.4.20 的第一种标准化：
  //   把线段当成没有内部结构的基本部件，只关心它的实际区间，标准化为「最高点/最低点就是端点」。
  //   1.4.20 明确给了两种选法（标准化到实际高低点 / 保持起点到终点原状），二者无优劣，
  //   但「一旦选定一种方式，就应一直使用」——这里统一选第一种，正是为了让「古怪的线段」
  //   （端点不是极值，如茅台段48 端点 1228 而段内最低 1151）不被低估。
  //   代价是三段 a2≠b2、b1≠c1，故区间必须用三段 min/max，不能简化成 [max(a2,c2), min(a1,c1)]。
  function buildSegZs(segments, bis, merge, cuts, capNine, cutStrict) {
    const items = segments.map(seg => {
      const b0 = bis[seg.start], b1 = bis[seg.end];
      let hi = Math.max(b0.hi, b1.hi), lo = Math.min(b0.lo, b1.lo);
      for (let k = seg.start; k <= seg.end; k++) {
        if (bis[k].hi > hi) hi = bis[k].hi;
        if (bis[k].lo < lo) lo = bis[k].lo;
      }
      return { hi, lo, startBi: seg.start, endBi: seg.end, dir: seg.dir };
    });
    // 首段是进入段，不参与中枢区间（与笔中枢同一口径）：601808 的首个段中枢
    // 因此是段 2/3/4（13.98–10.80），不再是段 1/2/3（16.09–10.80）。
    return scanZs(items, !!merge, cuts, 2, capNine, cutStrict);
  }

  // 走势（17 课走势类型）只建立在当前档的线段中枢（段中枢 Z）上，不使用笔中枢：
  //   · 只有一个独立段中枢：盘整；
  //   · 连续两个及以上同向、且中枢区间 [ZD,ZG] 互不重叠的段中枢：合并成一条上涨/下跌趋势；
  //   · 相邻中枢区间重叠：归入扩展/升级，不画本级走势，也不拆成多条盘整；
  //   · 只有最后一个中枢未离开时才生成一条未确认走势；游标推进到整组之后，不按中枢逐个重置。
  // 端点口径：起点取进入段/首段极值，终点取末中枢后的离开极值或当前未完成段极值；
  //   盘整取进入段起点到离开段终点，坐标 K 一律用段内极值所在的合并 K 索引（parts 的 loK/hiK），
  //   不用全局最高/最低价、不用原始 K 索引，也不取中枢中心或固定 y。
  function trendEnds(parts, s, e, dir) {
    const a = parts[s] || {}, b = parts[e] || {};
    let p0 = a.sp == null ? 0 : a.sp, p1 = b.ep == null ? p0 : b.ep;
    if (dir === 'up') {
      if (a.lo != null) p0 = a.lo;
      if (b.hi != null) p1 = b.hi;
    } else if (dir === 'down') {
      if (a.hi != null) p0 = a.hi;
      if (b.lo != null) p1 = b.lo;
    }
    return { p0, p1,
      p0K: a.dir === 'up' ? a.loK : a.hiK,
      p1K: b.dir === 'up' ? b.hiK : b.loK,
      hi: Math.max(p0, p1), lo: Math.min(p0, p1) };
  }

  function buildTrends(zs, parts, minBars, opts) {
    if (!parts || !parts.length) return [];
    const Z = (zs || []).filter(z => z && z.idxStart != null && z.idxEnd != null)
      .slice().sort((a, b) => a.idxStart - b.idxStart);
    if (!Z.length) return [];
    const o = (opts && typeof opts === 'object') ? opts : {};
    const beis = o.beis || (Array.isArray(opts) ? opts : null);
    const bs = o.bs || [];
    const items = o.items || parts;
    const eps = 1e-9;
    const relOf = (a, b) => {
      // 走势向中枢的非重叠按波动区间 [DD,GG] 判（定理二口径）
      const aDD = a.DD != null && Number.isFinite(+a.DD) ? +a.DD : a.ZD, aGG = a.GG != null && Number.isFinite(+a.GG) ? +a.GG : a.ZG;
      const bDD = b.DD != null && Number.isFinite(+b.DD) ? +b.DD : b.ZD, bGG = b.GG != null && Number.isFinite(+b.GG) ? +b.GG : b.ZG;
      if (bDD > aGG + eps) return 'up';
      if (bGG < aDD - eps) return 'down';
      return 'over';
    };
    const leftOf = z => z.endBy === 'B3' || z.endBy === 'S3';
    const outP0 = p => p ? (p.dir === 'up' ? p.loK : p.hiK) : null;
    const outP1 = p => p ? (p.dir === 'up' ? p.hiK : p.loK) : null;
    const rels = [];
    for (let i = 0; i + 1 < Z.length; i++) rels.push(relOf(Z[i], Z[i + 1]));
    const skip = Z.map(() => false);
    for (let i = 0; i < rels.length; i++) {
      if (rels[i] === 'over') { skip[i] = true; skip[i + 1] = true; }
    }
    const out = [];
    for (let i = 0; i < Z.length; ) {
      if (skip[i]) { i++; continue; }
      const rel = (i + 1 < Z.length && !skip[i + 1]) ? rels[i] : '';
      const g = [Z[i]];
      let dir = rel;
      let next = i + 1;
      if (rel === 'up' || rel === 'down') {
        g.push(Z[next]);
        next++;
        while (next < Z.length && !skip[next] && rels[next - 1] === rel) {
          g.push(Z[next]);
          next++;
        }
      }
      i = next;
      const first = g[0], last = g[g.length - 1];
      const s = Math.max(0, first.idxStart - 1), maxE = parts.length - 1;
      const left = leftOf(last);
      const confirmed = left || (next < Z.length && !skip[next]);
      let e = left ? Math.min(maxE, last.idxEnd + 1) : Math.min(maxE, last.idxEnd);
      if (e < s) e = Math.min(maxE, Math.max(s, last.idxEnd));
      const kind = g.length >= 2 ? 'trend' : 'consol';
      const sp = parts[s] ? parts[s].sp : 0, ep = parts[e] ? parts[e].ep : sp;
      if (kind !== 'trend') {
        dir = ep > sp ? 'up' : ep < sp ? 'down' : 'flat';
      }
      let p0 = sp, p1 = ep, p0K = null, p1K = null;
      if (kind === 'trend') {
        const a = parts[s] || {}, b = parts[e] || {};
        p0 = dir === 'down' ? (a.hi != null ? a.hi : sp) : (a.lo != null ? a.lo : sp);
        p0K = dir === 'down' ? a.hiK : a.loK;
        if (confirmed) {
          let ext = null;
          for (let q = last.idxStart; q <= last.idxEnd && q < parts.length; q++) {
            const pp = parts[q];
            if (!pp) continue;
            const v = dir === 'down' ? pp.lo : pp.hi;
            if (ext == null || (dir === 'down' ? v < ext.px : v > ext.px)) {
              ext = { px: v, k: dir === 'down' ? pp.loK : pp.hiK };
            }
          }
          if (ext) { p1 = ext.px; p1K = ext.k; }
          else { p1 = ep; p1K = outP1(b); }
        } else {
          p1 = dir === 'down' ? (b.lo != null ? b.lo : ep) : (b.hi != null ? b.hi : ep);
          p1K = outP1(b);
        }
      } else {
        const en = trendEnds(parts, s, e, '');
        p0 = en.p0; p1 = en.p1; p0K = en.p0K; p1K = en.p1K;
      }
      const net = p1 - p0;
      let ended = false;
      if (kind === 'consol') ended = left;
      else if (left) {
        const exitIdx = last.stopIdx != null ? Math.min(maxE, last.stopIdx - 1)
          : Math.min(maxE, last.idxEnd + 1);
        let hasDiv = false;
        if (beis && beis.length) {
          hasDiv = beis.some(p => p && p.c === exitIdx && p.dir === dir
            && p.verdict && /背驰/.test(p.verdict.kind || ''));
        }
        if (!hasDiv && items && items[exitIdx] && items[exitIdx].pw) {
          let prevSame = null;
          for (let k = exitIdx - 1; k >= s; k--) {
            if (items[k] && items[k].dir === dir && items[k].pw) { prevSame = items[k]; break; }
          }
          if (prevSame && Number(prevSame.pw.area) > 0) {
            hasDiv = Number(items[exitIdx].pw.area) < Number(prevSame.pw.area);
          }
        }
        const ret = items[exitIdx + 1];
        const enter = !!(ret && ret.lo <= last.ZG + eps && ret.hi >= last.ZD - eps);
        const opposite = dir === 'up' ? ['S3', 'S23'] : ['B3', 'B23'];
        const boundaryItem = items && items[last.idxEnd];
        const rev3 = (bs || []).some(p => {
          if (!p || opposite.indexOf(p.type) < 0) return false;
          if (Number.isInteger(p.bi)) return p.bi > last.idxEnd;
          // 冻结信号的所属段身份可能因滚动窗口暂时无法恢复。
          // 不猜测 bi，只在事件原始K线明确晚于走势边界段的 eRaw 时确认其位于边界之后。
          return Number.isInteger(p.k) && boundaryItem
            && Number.isInteger(boundaryItem.eRaw) && p.k > boundaryItem.eRaw;
        });
        ended = hasDiv && (enter || rev3);
      }
      const status = !confirmed ? '未离开' : (kind === 'consol' || ended ? '已结束' : '延续');
      out.push({ s, e, nz: g.length, dir, kind, net,
        p0, p1, p0K, p1K, hi: Math.max(p0, p1), lo: Math.min(p0, p1),
        zs: g, zsIds: g.map(z => z.idxStart), confirmed, ended, status, overlap: false });
    }
    return out;
  }

  // ---------- 买卖点（缠论三类买卖点，笔级别与线段级别共用同一判据） ----------
  // 把「笔」转为统一端点序列：{dir, hi, lo, hiK, loK, sK, eK}。
  //   hiK/loK：高点/低点所在的原始K线索引（取 MACD 与定位用）
  //   sK/eK  ：这一笔起止的原始K线索引（取「力度」用，见 buildBS 的 power()）
  function biItems(bis, m) {
    m = m || merged;
    // 端点极值实际落在哪根「原始」K线上：chanMerge 记了 hiI/loI。合并K线由多根原始K线组成时，
    // 只取合并组的首根（.s）会把标注放到一根「参与包含」的原始K线上，而它自身的高/低并不等于
    // 端点价（实测 000001 30分：S3 点价 3937.10 却落在高点只有 3933.06 的那根上）。
    // 端点价与合并K线极值对不上时（withPendingTail 补的尾笔）不给这个字段，下游回落旧口径。
    const rawOf = (mm, low, px) => {
      if (!mm) return undefined;
      const i = low ? mm.loI : mm.hiI;
      if (i == null || (low ? mm.l : mm.h) !== px) return undefined;
      return i;
    };
    return bis.map(b => {
      const sM = m[b.s], eM = m[b.e];
      const sK = sM.s, eK = eM.s;
      // pw：结构极值 + 合并K线区间 + MACD 柱面积（原文 24 课的力度口径）
      const pw = b.pw || null;
      if (b.dir === 'up') {
        return { dir: 'up', hi: b.hi, lo: b.lo, hiK: eK, loK: sK, sK, eK, sRaw: sM.s, eRaw: eM.e, pw, level: b.level || 1,
                 hiRaw: rawOf(eM, false, b.hi), loRaw: rawOf(sM, true, b.lo) };
      }
      return { dir: 'down', hi: b.hi, lo: b.lo, hiK: sK, loK: eK, sK, eK, sRaw: sM.s, eRaw: eM.e, pw, level: b.level || 1,
               hiRaw: rawOf(sM, false, b.hi), loRaw: rawOf(eM, true, b.lo) };
    });
  }

  // 把「线段」转为统一端点序列。注意这里有**两套**极值，含义不同、不能混用：
  //   lo/hi、loK/hiK        —— 端点（分型）口径：买卖点必须落在分型上，标注位置/标注价用这套；
  //   loX/hiX、loXK/hiXK    —— 段内实际极值口径：中枢区间（buildSegZs）用的就是这套，
  //     所以「回抽有没有跌破 ZG」这类几何判定也必须用它。否则同一根线段会同时存在两个区间：
  //     端点 1228 / 段内最低 1151 的「古怪线段」，中枢按 1151 画，买卖点却按 1228 判，
  //     于是判出图上明明已经跌回中枢的假三买。
  function segItems(segments, bis, m) {
    m = m || merged;
    return segments.map(seg => {
      const b0 = bis[seg.start], b1 = bis[seg.end];
      const sK = m[b0.s].s, eK = m[b1.e].s;
      const pw = seg.pw || null;
      // 段内极值：与 buildSegZs 同一口径（端点 ∪ 段内所有笔的极值）
      let hiX = Math.max(b0.hi, b1.hi), loX = Math.min(b0.lo, b1.lo);
      let hiXB = b0.hi >= b1.hi ? seg.start : seg.end;
      let loXB = b0.lo <= b1.lo ? seg.start : seg.end;
      for (let k = seg.start; k <= seg.end; k++) {
        const bk = bis[k];
        if (bk.hi > hiX) { hiX = bk.hi; hiXB = k; }
        if (bk.lo < loX) { loX = bk.lo; loXB = k; }
      }
      // 笔的极值落在哪根合并K线上：向上笔的低点在起点、向下笔的低点在终点（与 biItems 同口径）
      const keyOf = (bi, low) => {
        const b = bis[bi];
        const raw = low ? (b.dir === 'up' ? b.s : b.e) : (b.dir === 'up' ? b.e : b.s);
        return m[raw] ? m[raw].s : raw;
      };
      // 同一端点，极值实际落在哪根「原始」K线上（chanMerge 的 hiI/loI）；对不上端点价时不给，
      // 下游回落 keyOf 的旧口径。理由同 biItems 的 rawOf。
      const rawKeyOf = (bi, low, px) => {
        const b = bis[bi];
        const raw = low ? (b.dir === 'up' ? b.s : b.e) : (b.dir === 'up' ? b.e : b.s);
        const mm = m[raw];
        if (!mm) return undefined;
        const i = low ? mm.loI : mm.hiI;
        if (i == null || (low ? mm.l : mm.h) !== px) return undefined;
        return i;
      };
      const X = { loX, hiX, loXK: keyOf(loXB, true), hiXK: keyOf(hiXB, false),
                  loXRaw: rawKeyOf(loXB, true, loX), hiXRaw: rawKeyOf(hiXB, false, hiX) };
      // level：段恒为 2 级（审查条目 1.8 / M1）；segItems 的 level 必须由段对象带下来，
      // 否则 2.3/2.4 的「同级别」比较只能用数组下标相邻来假装。
      const lv = seg.level || 2;
      if (seg.dir === 'up') {
        // 向上线段：起点=底分型（低点），终点=顶分型（高点）
        return { dir: 'up', lo: b0.lo, hi: b1.hi, loK: sK, hiK: eK, sK, eK,
                 sRaw: m[b0.s].s, eRaw: m[b1.e].e, pw, level: lv, ...X };
      }
      // 向下线段：起点=顶分型（高点），终点=底分型（低点）
      return { dir: 'down', hi: b0.hi, lo: b1.lo, hiK: sK, loK: eK, sK, eK,
               sRaw: m[b0.s].s, eRaw: m[b1.e].e, pw, level: lv, ...X };
    });
  }

  // 几何比较一律取「段内实际极值」；笔级别没有 X 字段时自动退回自身极值
  const extLo = it => (it && it.loX != null ? it.loX : it.lo);

  const extHi = it => (it && it.hiX != null ? it.hiX : it.hi);

  const extLoK = it => (it && it.loXK != null ? it.loXK : it.loK);

  const extHiK = it => (it && it.hiXK != null ? it.hiXK : it.hiK);

  // 标注落点口径：极值实际所在的「原始」K线（chanMerge 的 hiI/loI）。缺字段时返回 null，
  // 由 buildBS 回落到 extLoK/extHiK（合并K线首根）。hiK/loK 仍保留给 MACD/走势端点等旧口径，
  // 改它们会连带改动背驰与趋势判定，所以只给买卖点标注另开一个字段。
  const extLoRaw = it => (it && it.loXRaw != null ? it.loXRaw : (it && it.loRaw != null ? it.loRaw : null));

  const extHiRaw = it => (it && it.hiXRaw != null ? it.hiXRaw : (it && it.hiRaw != null ? it.hiRaw : null));

  // 三类买卖点（笔级别 / 线段级别共用同一判据，级别的差别只在「次级别走势」换成「笔」或「线段」）
  // 原文依据（《缠中说禅全集》：《第一类买卖点和第二类买卖点》《走势中枢中心定理和第三类买卖点》
  //   《买卖点分析的完备性》《三类买卖点的再分辨》）：
  //   一类：某级别下跌（上涨）走势类型完成的关节点，即该级别的**背驰点**。
  //         原文「无论是趋势还是盘整在图形上最终都要完成」——盘整背驰同样构成一类点，
  //         所以不要求「必须跌破上一个中枢」，只要求力度衰竭。
  //         力度 = 同向走势的 MACD 柱面积（上涨取红柱、下跌取绿柱）+ 归一化 DIF（DIF/收盘价）高度。
  //         笔级别两者必须同时衰竭（笔的样本密，单看面积会把震荡里的缩量笔全判成背驰）；
  //         段级别任一项衰竭即可（一段跨几十笔，柱面积受段内笔数影响大，不如 DIF 高度稳定）。
  //         归一化 DIF 是为了消掉指数从百点到千点的量级差。
  //   二类：一类点之后「第一次回调制造的低点」——笔严格交替，一类点所在笔 i 之后必是 i+1 反向笔，
  //         i+2 才是第一次回调，回抽不越过一类点极值即成立（也覆盖「小转大」无背驰时的转折确认）。
  //         （早期实现脱离一类点独立扫描「创新低后不创新低」，会把没有一类点的平台震荡全标成二类，
  //           上证日线一度出现 77 个二类 vs 30 个一类，明显违背定义。）
  //   三类：第三类买卖点定理——向上离开中枢后，第一次回抽的低点不跌破 ZG 即三买；向下离开、
  //         回抽高点不升破 ZD 即三卖。「离开」= 该笔高点越过 ZG（不必整笔跳空在中枢上方）；
  //         「回抽」= 离开笔之后的第一根反向笔，且只认中枢结束后的第一次（原文「必须是第一次」）。
  // 原文口径的「力度」：一段区间内与走势同向的 MACD 柱面积（向上累加红柱、向下累加绿柱）。
  // 《缠论》：「C 段的走势类型完成时对应的 MACD 柱子面积比 A 段对应的面积要小，构成标准的背驰」。
  // 买卖点的一类点和图上的背驰标注都调这一个函数，保证两处算的是同一个数。
  function macdPower(it, M) {
    let s = 0;
    if (!it) return 0;
    for (let k = it.sK; k <= it.eK; k++) {
      const h = M[k];
      if (h) s += it.dir === 'up' ? Math.max(0, h.hist) : Math.max(0, -h.hist);
    }
    return s;
  }

  // 5 / M5 面积归一化：macdPower 是「总能量」（原文口径，用于展示与同长度比较），
  // 但拿它去比两个长度不同的笔/段，长的一段天然占优——这就是旧实现「面积口径与标度口径
  // 两头不靠」的根源：面积比用总量、标度比用单根平均，两个结论会互相打架。
  // 跨长度比较一律用「每周期平均面积」，长度相同则与总量等价。
  function macdPowerAvg(it, M) {
    if (!it) return 0;
    const n = it.eK - it.sK + 1;
    return n > 0 ? macdPower(it, M) / n : 0;
  }

  function buildBS(items, zs, macdArr, barsArr, beis) {
    const out = [];
    const n = items.length;
    // 与 main 原有级别过滤口径保持一致：按当前 items 首项级别筛选中枢。
    const itemLv = items[0] && items[0].level;
    // macdArr / barsArr 必传（六个调用点都传了）；早期版本会回退到 app.js 闭包里的
    // macd / bars，抽成独立文件后那两个变量已不存在，回退即 ReferenceError。
    const M = macdArr || [], B = barsArr || [];
    const ndif = k => { const m = M[k], c = B[k]; return (m && c && c.c) ? m.dif / c.c : 0; };
    // 标注落点：优先取极值实际所在的原始K线（extLoRaw/extHiRaw），拿不到（合成尾笔等）时
    // 回落旧口径（合并K线首根）。这样标签不会落在「参与包含」却并不持有该极值的原始K线上。
    const ptK = (it, low) => {
      const raw = low ? extLoRaw(it) : extHiRaw(it);
      return Number.isFinite(raw) ? raw : (low ? extLoK(it) : extHiK(it));
    };

    // 一类买卖点：价格创新极值，而力度衰竭 → 背驰。判据按原文 27 课 20965：
    //   「回抽 0 轴的黄白线再次下跌不创新低」与「柱子的面积明显小于第 1 段」，
    //   「只要其中一个符合就可以是一个背弛的信号，两个都满足就更标准」——是「或」不是「与」。
    // 力度只比 MACD 同向柱面积（24 课 16864）；旧的每周期平均面积是自造量，不再参与判定。
    // MACD 定律（原文）：「第一类买点都是在 0 轴之下背驰形成的，第二类买点都是第一次上 0 轴后
    // 回抽确认形成的，卖点反过来」。0 轴这一条只对一类点成立——一类点（背驰点）必然发生在
    // DIF 与 0 轴同侧的位置，见顶/见底时 DIF 却还在 0 轴另一侧的，多是中枢内部的次级震荡，不是一类点。
    const zeroOk = it => it.dir === 'down' ? ndif(extLoK(it)) < 0 : ndif(extHiK(it)) > 0;
    // M5：原文对这一条用的是「一般」——「第一类买点一般都在 0 轴之下背驰形成」。
    // 早先把它当硬闸（zeroOk(it) &&）会整片漏掉两类真一类点：① 0 轴附近的快速转折，
    // DIF 只在 0 轴上方一晃就下来；② 大幅跳空/低噪音品种，DIF 的绝对位置本就不贴 0 轴。
    // 现在降级为标记：进点的 zeroWarn 字段，图上标签带「0轴」，判定仍由结构 + 力度给出。
    const zeroWarn = it => !zeroOk(it);
    // 一类点的位置约束（《三类买卖点的再分辨》）：一买只能在中枢之下、一卖只能在中枢之上。
    //   一买是下跌走势类型完成的关节点，这个「完成」是相对前一个同级别中枢的离开而言的；
    //   若价格还在前中枢区间里或在其上方，那只是中枢震荡/上涨途中回档，力度再衰竭也不是一买。
    //   不加这一条，上涨趋势里第一次回调的缩量笔会被整片标成一买（实测 300ETF 4.32 元、
    //   上证 2635 点都落在前中枢 ZG 之上，却一直被标成段级别一类买点）。
    const prevZsOf = idx => {
      let z = null;
      for (const q of zs) { if (q.idxEnd < idx) z = q; else break; }
      return z;
    };
    // 一类点落在某个中枢的时间范围内、且价格还在 [ZD,ZG] 里，说明它只是中枢内部的
    // 次级别震荡，不是趋势末端。价格已经在中枢之外（B1 跌破 ZD / S1 升破 ZG）的，
    // 是「离开中枢后的背驰」，仍算一类点——不能只看索引范围。
    const inZsRange = (type, it, idx) => {
      const p = type === 'B1' ? extLo(it) : extHi(it);
      for (const q of zs) {
        if (idx >= q.idxStart && idx <= q.idxEnd) {
          if (p >= q.ZD && p <= q.ZG) return true;
        }
        if (q.idxStart > idx) break;
      }
      return false;
    };
    const posOk1 = (type, it, idx) => {
      if (inZsRange(type, it, idx)) return false;
      const z = prevZsOf(idx);
      if (!z) return true;               // 历史开头没有可用中枢，不拿位置卡它
      return type === 'B1' ? extLo(it) < z.ZD : extHi(it) > z.ZG;
    };
    for (let i = 0; i < n; i++) {
      const it = items[i];
      if (it.dir === 'down') {
        // 一类买点 = a+A+b+B+c 的 a/c 力度比较（两个中枢由 buildBeiPairs 判定）。
        // a、c 不必同向；这里不再另加“相邻同向笔创新低且力度缩小”的事后门槛。
        if (!it.pending && posOk1('B1', it, i) && beis && beis.trend.has(i)
            && !(beis.tentative && beis.tentative.has(i))) {
          const confirm = items[i + 1];
          out.push({ type: 'B1', price: extLo(it), k: ptK(it, true), bi: i, zeroWarn: zeroWarn(it),
            // 趋势背驰一类点在第一根已完成的反向构件确认后成立。
            confirmK: confirm && Number.isInteger(confirm.eRaw) ? confirm.eRaw : null,
            confirmDate: confirm && Number.isInteger(confirm.eRaw) && B[confirm.eRaw] && B[confirm.eRaw].d != null ? String(B[confirm.eRaw].d) : '' });
        } else if (!it.pending && posOk1('B1', it, i) && beis && beis.pan.has(i)) {
          out.push({ type: 'BP', tag: '盘买1', price: extLo(it), k: ptK(it, true), bi: i, zeroWarn: zeroWarn(it),
            // 盘整背驰点本身的构件完成时即为信号确认时点。
            confirmK: Number.isInteger(it.eRaw) ? it.eRaw : null,
            confirmDate: Number.isInteger(it.eRaw) && B[it.eRaw] && B[it.eRaw].d != null ? String(B[it.eRaw].d) : '' });
        }
      } else {
        if (!it.pending && posOk1('S1', it, i) && beis && beis.trend.has(i)
            && !(beis.tentative && beis.tentative.has(i))) {
          const confirm = items[i + 1];
          out.push({ type: 'S1', price: extHi(it), k: ptK(it, false), bi: i, zeroWarn: zeroWarn(it),
            confirmK: confirm && Number.isInteger(confirm.eRaw) ? confirm.eRaw : null,
            confirmDate: confirm && Number.isInteger(confirm.eRaw) && B[confirm.eRaw] && B[confirm.eRaw].d != null ? String(B[confirm.eRaw].d) : '' });
        } else if (!it.pending && posOk1('S1', it, i) && beis && beis.pan.has(i)) {
          out.push({ type: 'SP', tag: '盘卖1', price: extHi(it), k: ptK(it, false), bi: i, zeroWarn: zeroWarn(it),
            confirmK: Number.isInteger(it.eRaw) ? it.eRaw : null,
            confirmDate: Number.isInteger(it.eRaw) && B[it.eRaw] && B[it.eRaw].d != null ? String(B[it.eRaw].d) : '' });
        }
      }
    }

    // 二类买卖点：一类点后的第一次回调。原文只要求「次级别回抽不破前低」
    //（《笔级核查报告》B 条：旧实现的「平均面积 < 前段 × 0.8 且 DIF 更高」是自造门槛，
    // 原文没有 0.8 这一档，且量纲与背驰判定用的总面积不一致）。
    const p1Broken = p1 => {
      const buy = p1.type === 'B1' || p1.type === 'BP';
      // 只看回抽确认那根（c）；之后的新低不能回头删掉已经成立的历史二类点
      const jEnd = Math.min(n - 1, p1.bi + 2);
      for (let j = p1.bi + 1; j <= jEnd; j++) {
        if (buy ? extLo(items[j]) < p1.price : extHi(items[j]) > p1.price) return true;
      }
      return false;
    };
    for (const p1 of out.slice()) {
      if (p1.type !== 'B1' && p1.type !== 'BP' && p1.type !== 'S1' && p1.type !== 'SP') continue;
      if (p1Broken(p1)) continue;
      const i = p1.bi;
      if (i + 2 >= n) continue;
      const c = items[i + 2];
      // 二类点同样要排除「补尾笔撑出来的未完成段」：那次回调还没走完，回抽价随时会变，
      // 一类点已有 !it.pending，二类点原来漏了（审查条目 M3-1）。
      if (c.pending) continue;
      if ((p1.type === 'B1' || p1.type === 'BP') && c.dir === 'down' && extLo(c) > p1.price) {
        out.push({ type: 'B2', price: extLo(c), k: ptK(c, true), bi: i + 2,
          // 二类点在第一次回调构件完成时确认；后续行情不得改变这个确认时点。
          confirmK: Number.isInteger(c.eRaw) ? c.eRaw : null,
          confirmDate: Number.isInteger(c.eRaw) && B[c.eRaw] && B[c.eRaw].d != null ? String(B[c.eRaw].d) : '' });
      } else if ((p1.type === 'S1' || p1.type === 'SP') && c.dir === 'up' && extHi(c) < p1.price) {
        out.push({ type: 'S2', price: extHi(c), k: ptK(c, false), bi: i + 2,
          confirmK: Number.isInteger(c.eRaw) ? c.eRaw : null,
          confirmDate: Number.isInteger(c.eRaw) && B[c.eRaw] && B[c.eRaw].d != null ? String(B[c.eRaw].d) : '' });
      }
    }

    // 三类买卖点：只使用 scanZs 在该中枢结束时记录的确认信息。
    //   scanZs 在确认「离开段 + 第一根未回到中枢的反向回抽段」时，
    //   已写入 endBy(B3/S3) 与 stopIdx（回抽段在 items 中的索引）。
    //   这里不再用未来的下一个中枢 idxStart 反推旧中枢的搜索上限，也不向后扫描候选；
    //   否则未来中枢一旦以更早的 idxStart 被识别，就可能缩短旧中枢的搜索窗口，
    //   回头改变此前已经完成的三类点判断。
    //   plain/up9/expand 各自传入本档 scanZs 的中枢对象，因此仍按当前档的 ZG/ZD 与结束口径判断。
    for (const z of zs) {
      if (itemLv != null && z.level != null && z.level !== itemLv) continue;
      // 普通中枢只有当前结束事件；扩张档合并中枢还携带合并前已确认的历史结束事件。
      // 历史事件保留用于历史买卖点标注，当前推演仍只读取 z.endBy/z.stopIdx。
      const events = (Array.isArray(z.historyEnds) ? z.historyEnds : [])
        .concat([{ endBy: z.endBy, stopIdx: z.stopIdx }]);
      for (const ev of events) {
        const kind = ev.endBy === 'B3' ? 'B3' : (ev.endBy === 'S3' ? 'S3' : null);
        if (!kind || !Number.isInteger(ev.stopIdx)) continue;
        const cand = ev.stopIdx;
        if (cand < 0 || cand >= n) continue;
        const c = items[cand];
        // scanZs 的结束标记可能先由尾部候选结构产生；回抽构件未完成时不生成信号。
        // 后续只有该构件完成后，才在同一确认位置生成三买/三卖。
        if (!c || c.pending) continue;
        // 标注点落在回抽段内实际极值所在的原始 K 线上。
        out.push({ type: kind, price: kind === 'B3' ? extLo(c) : extHi(c),
          k: kind === 'B3' ? ptK(c, true) : ptK(c, false), bi: cand,
          // 信号发生点 k 与确认点 confirmK 分开：确认点是第一根未回到中枢的反向构件结束处。
          confirmK: Number.isInteger(c.eRaw) ? c.eRaw : null,
          confirmDate: Number.isInteger(c.eRaw) && B[c.eRaw] && B[c.eRaw].d != null ? String(B[c.eRaw].d) : '' });
      }
    }

    // 历史信号按确认时点固定：后续出现的 S3 不得回头删除此前已经确认的 B2。
    // 即使 B2 与后续 S3 落在相邻构件、且都位于旧中枢下方，也只能把这种组合
    // 作为后续结构信息呈现，不能用后来的信号撤销先前已经成立的历史信号。
    // 若要表达「同段两端互斥」，必须在 B2 首次确认的当时就能由已知结构判定，
    // 不能等未来 S3 出现后再回写过去。
    const kept = out;

    // 同一根 K 线的同向二、三类点，只有确认时点相同才合并。
    // 不同确认时点必须各自保留，不能让后来确认的三类点覆盖早先二类点。
    const dedup = new Map();
    for (const p of kept) {
      const pairType = ['B2', 'B3', 'S2', 'S3'].includes(p.type);
      const key = p.k + '@' + p.type[0] + (pairType ? '@' + p.type : '');
      if (!dedup.has(key)) dedup.set(key, p);
      // 其他同向同 K 的信号仍按原规则保留先到者。
    }
    const unique = [...dedup.values()];
    const merged = new Map();
    for (const p of unique) {
      const isPair = ['B2', 'B3', 'S2', 'S3'].includes(p.type);
      if (!isPair) {
        const key = p.k + '@' + p.type[0];
        if (!merged.has(key)) merged.set(key, p);
        continue;
      }
      // 一类点与二/三类点若落在同一方向同一 K 线上，维持原有优先级：一类点先保留。
      if (merged.has(p.k + '@' + p.type[0])) continue;
      const confirmKey = p.confirmDate ? 'D' + String(p.confirmDate)
        : (Number.isInteger(p.confirmK) ? 'K' + p.confirmK : '');
      const baseKey = p.k + '@' + p.type[0] + '@' + (confirmKey || p.type);
      const key = baseKey + '@' + p.type;
      const mateType = p.type === 'B2' ? 'B3' : p.type === 'B3' ? 'B2'
        : p.type === 'S2' ? 'S3' : 'S2';
      const mateKey = baseKey + '@' + mateType;
      const mate = merged.get(mateKey);
      if (mate && confirmKey && ((p.type === 'B2' && mate.type === 'B3')
          || (p.type === 'B3' && mate.type === 'B2')
          || (p.type === 'S2' && mate.type === 'S3')
          || (p.type === 'S3' && mate.type === 'S2'))) {
        const buy = p.type[0] === 'B';
        const two = p.type.endsWith('2') ? p : mate;
        const three = p.type.endsWith('3') ? p : mate;
        merged.delete(mateKey);
        merged.set(baseKey + '@' + (buy ? 'B23' : 'S23'), Object.assign({}, three, {
          type: buy ? 'B23' : 'S23',
          parts: [two, three]
        }));
      } else if (!merged.has(key)) {
        merged.set(key, p);
      }
    }
    // 3.6 / M7 信号唯一键：同一根 K 线可能同时有笔级别与段级别的点（两者共用 bars 索引），
    // 也可能被多次重算——键里必须带级别，否则「笔买1」与「段买1」会在同一个 Map / 表里互吞。
    // 键 = 级别:类型@barIndex，既做幂等去重，也让上游（渲染命中框、侧栏、日志）能按同一键定位。
    const outArr = [...merged.values()].sort((a, b) => a.k - b.k);
    const sigLv = (items[0] && items[0].level) || 1;
    const seenSig = new Set();
    const finalArr = [];
    for (const p of outArr) {
      const sig = 'L' + sigLv + ':' + p.type + '@' + p.k;
      p.sig = sig;
      if (seenSig.has(sig)) continue;           // 同一级别同一类型同一根K线只留一个（幂等）
      seenSig.add(sig);
      finalArr.push(p);
    }
    return finalArr;
  }

  // ---------- 日志栏：多周期多级别状态汇总 ----------
  // 运行完整缠论算法链，返回该周期全部结构（纯计算，不触碰全局状态，供主视图与后台多周期复用）
  function computeSummary(rawBars, macdMult, opts) {
    // opts.zsCutStrict=false（默认）保持历史口径：中枢延伸可跨走势分解点，图不重画。
    // 置 true 则延伸遇分解点即收尾。
    const zsCutStrict = !!(opts && opts.zsCutStrict);
    const macdArr = computeMacd(rawBars, macdMult);
    const mergedArr = chanMerge(rawBars);
    // 「参与包含」的原始K线：被并进同一根标准K线的（n>1）都算——包含处理就是把这些K线
    // 之一的区间吃掉。按合并结果现算，不依赖数据源里有没有 inc 字段。
    const incSet = new Set();
    for (const mm of mergedArr) {
      if ((mm.n || 1) > 1) for (let k = mm.s; k <= mm.e; k++) incSet.add(k);
    }
    const frac = findFractals(mergedArr);
    const bi = buildBi(frac, mergedArr);
    const bisArr = buildBiList(bi.strokes, mergedArr);
    // 原始中枢（同级别、未合并）与合并后的中枢要分开留两套：
    //   合并（60课中枢扩展）会把「走势又回到前一中枢区间」的两个同级别中枢并成一个更高级别的中枢，
    //   画框、动力学都用合并后的那套；但**三类买卖点必须用未合并的那套**——
    //   三买三卖是「本级别中枢结束后，离开段之后的第一次回抽有没有回到区间」，
    //   一旦先合并，前一个中枢就等于「还没结束」，它后面那些本该成立的三买三卖会被整体吞掉
    //   （实测伦敦金 60F：段1-5 与段8-20 一合并，段6 那个 4859.18 的三买就消失了）。
    // 第一轮：先按纯几何（连续三段重叠）扫出中枢，只为拿到「第一类买卖点」的位置。
    // 走势分解点就是这些一类点：一买是一段下跌走势的完成、一卖是一段上涨走势的完成。
    const biZsRaw0 = buildBiZs(bisArr, false, null);
    // 线段划分要看到末端未确认的那一笔，否则最后一段行情会被判成"未成段"
    const segBis = withPendingTail(bisArr, mergedArr, rawBars);
    // E（线段核查报告 E）：末端兜底确认的 prov 段是「进行中」的段——它的终点只是当前可见极值，
  //   后面一根反向笔走完就可能延长。旧实现把它当已确认段，直接进段中枢划框、进段背驰比面积、
  //   进段买卖判一买，等于拿未定型的段当结论。
  //   这里把它从已确认段序列里摘掉，交给 pendingSegment 画虚线（未完成走势不构成操作依据）。
  const freshSegRaw0 = buildSegments(segBis, mergedArr);
  // 历史冻结按「已形成的反向段」确认，而不是只看当前段自己的 prov。
  // 当前段即使 prov=false，若它后面的反向段仍是 prov=true，后续新极值仍可能撤销该反向段、
  // 并延长当前段（见 601808 15F ④b 用例）。因此只冻结「本段与下一段均非 prov」的连续前缀。
  const restoredSegments = restoreSegmentHistory(segBis, mergedArr, rawBars,
    freshSegRaw0, opts && opts.segmentHistory);
  const segRaw0 = restoredSegments.segments;
  const segHistoryReady = restoredSegments.ready;
  const segHistory = segHistoryReady
    ? segmentHistoryRecords(segRaw0, segBis, mergedArr, rawBars) : [];
  // 进行中的末段（prov）：终点已经由 A 校验延到最新的同向极值笔，直接拿它画虚线，
  //   不能再交给 pendingSegment 从「段后第一笔」重新起一段——那会丢掉段起点，
  //   窗口很短时还会因为不足三笔连虚线都没有（601808 5F 段4 卡在 12.69 就是这么来的）。
  const lastSeg0 = segRaw0[segRaw0.length - 1];
  const lastProv = !!(lastSeg0 && lastSeg0.prov);
  const segArr = lastProv ? segRaw0.slice(0, -1) : segRaw0;
    const pendSeg = lastProv
      ? { start: lastSeg0.start, ext: lastSeg0.end, dir: lastSeg0.dir, level: 2 }
      : pendingSegment(segBis, segArr);
    const segZsRaw0 = buildSegZs(segArr, segBis, false, null);
    // 走势类型只用线段中枢划分（禅师：中枢由次级别走势类型构成，日线上的次级别走势就是线段）。
    // 笔只是线段的构件，笔中枢严格说是「类中枢」，不参与走势划分。
    // 线段对象本身不带价格，这里补出每段的实际区间供净位移计算：
    //   sp/ep —— 段起点/终点价（方向判据用）；
    //   hi/lo —— 段内所有笔的最高/最低价（端点 ∪ 段内极值，与线段区间同口径），
    //            走势端点取区间极值时就靠它，hiK/loK 是极值所在 K 线（merged 索引）。
    const segParts = segArr.map(sg => {
      const b0 = segBis[sg.start], b1 = segBis[sg.end];
      const sp = sg.dir === 'up' ? b0.lo : b0.hi;
      const ep = sg.dir === 'up' ? b1.hi : b1.lo;
      let hi = -Infinity, lo = Infinity, hiK = null, loK = null;
      for (let k = sg.start; k <= sg.end; k++) {
        const bb = segBis[k];
        if (!bb) continue;
        if (bb.hi > hi) { hi = bb.hi; hiK = bb.dir === 'up' ? bb.e : bb.s; }
        if (bb.lo < lo) { lo = bb.lo; loK = bb.dir === 'up' ? bb.s : bb.e; }
      }
      if (hiK == null) hiK = sg.dir === 'up' ? b1.e : b0.s;
      if (loK == null) loK = sg.dir === 'up' ? b0.s : b1.e;
      if (hi === -Infinity) { hi = Math.max(sp, ep); lo = Math.min(sp, ep); }
      return { dir: sg.dir, sp, ep, hi, lo, hiK, loK };
    });
    // 动力学：先算笔力度（段要用笔的质量做反向序列），再算段。
    // 买卖点的一类点要拿「与前一同向段的力度比」做背驰复核，所以力度必须先于 buildBS。
    attachBiPower(bisArr, mergedArr, rawBars, macdArr);
    attachSegPower(segArr, segBis, mergedArr, rawBars, macdArr);
    // 动力口径（原文 24 课）：一段走势的力度 = 这段同向 MACD 柱的面积总量。
    // 图上的「动力」标注、中枢的拉力/推力、日志里的面积读数全部取这里，只算一次。
    attachAreaPower(bisArr, segArr, mergedArr, macdArr);

    // 背驰点固定用「纯几何中枢」判定，不随后面的中枢切分再变：
    //   背驰是走势分解的依据，必须稳定。若让中枢切分反过来改背驰点，会出现退化解——
    //   为了「中枢不跨背驰」，干脆把背驰点算没（实测上证 S1@40 会消失，中枢却与改前一样）。
    //   分层口径：一类点用未切分的同级别中枢判位置（前中枢 ZD/ZG），切分只用于画框与走势。
    const isP1 = b => b.type === 'B1' || b.type === 'S1';
    const biIt = biItems(bisArr, mergedArr), segIt = segItems(segArr, segBis, mergedArr);
    // 末段若是「补尾笔」撑出来的（withPendingTail 加了一根进行中的笔），它就是未完成段。
    //   段级一类点（B1/S1）要求「下跌走势已完成」——末段还没走完就打上「一买」，
    //   等于把正在下跌的当下说成抄底信号，过几根就自己跳走（实测段级 B1 打在最新一根上）。
    //   二类点/三类点不在此列：它们比的是「前一段」与中枢，不受末段未完影响。
    const segTailTouched = segBis !== bisArr;
    if (segTailTouched && segArr.length) {
      const lastSeg = segArr[segArr.length - 1];
      if (lastSeg && lastSeg.end >= bisArr.length - 1 && segIt.length) {
        segIt[segIt.length - 1].pending = true;
      }
    }
    // 背驰对不依赖中枢，提前算出来：一类点要以它为依据（趋势背驰 → 一类点，
    // 盘整背驰 → 类一买），不能再拿「相邻同向段力度衰竭」冒充背驰。
    const biBeiArr = buildBeiPairs(biIt, macdArr, biZsRaw0);
    const segBeiArr = buildBeiPairs(segIt, macdArr, segZsRaw0);
    // ---- 背驰-转折定理（29 课）的三分类 ----
    // 原文：某级别趋势的背驰，其后只有三种结果——①该趋势最后一个中枢的级别扩展
    // ②该级别更大级别的盘整 ③该级别以上级别的反趋势。判法：取背驰后第一段（回抽段）
    // 的极值，与前一个中枢的区间 [ZD,ZG] 和波动界 DD/GG 比：
    //   越过波动界 DD/GG → 反趋势（回抽直接翻过中枢的全部波动范围）
    //   进入中枢区间 [ZD,ZG] → 更大级别盘整（原文「当反弹至少要重新触及最后一个中枢…将发生转折」）
    //   只碰到 DD/GG 而没进区间 → 级别扩展（原文「只触及最后一个中枢的 DD=min(dn) 的反弹」，最弱的一种转折）
    //   连 DD/GG 都不到 → 不能仅凭第一段反向回抽就认定未兑现；还要等后续已完成的原方向构件
    //                    重新创出背驰构件的极值，才标记 dead（例如伦敦金 60F 的 38）。
    // dead 是后续确认状态：保留历史一类点与走势分解点，只从当前推演和区间套确认中排除。
    const reversalOf = (pairs, items, zsList) => {
      const lastZs = k => {
        let best = null;
        for (const z of zsList) if (z.idxEnd != null && z.idxEnd < k && (!best || z.idxEnd > best.idxEnd)) best = z;
        return best;
      };
      for (const p of pairs) {
        if (p.verdict.kind !== '趋势背驰') continue;
        const nx = items[p.c + 1], z = lastZs(p.c);
        // 第一段反向构件尚未完成时，不作 29 课分类，也不判断未兑现。
        if (!nx || nx.pending || !z) { p.der.rev = ''; continue; }
        const down = p.dir === 'down';
        const ext = down ? nx.hi : nx.lo;                 // 第一段反向回抽的极值
        const dd = z.DD != null ? z.DD : z.ZD, gg = z.GG != null ? z.GG : z.ZG;
        // 分档只看第一段反向回抽是否触及最后一个中枢的区间与波动界：
        //   ① 进入中枢区间 [ZD, ZG] → 更大级别盘整；
        //   ② 只触及 DD/GG 而未进入区间 → 级别扩展；
        //   ③ 越过整个波动区间 DD~GG → 反趋势。
        // 第一段反向回抽连 DD/GG 都未触及，不能立即认定未兑现：
        // 还必须等后续已完成的原方向构件重新创出背驰构件的极值，才确认 dead。
        if (down) {
          if (ext > gg) p.der.rev = '反趋势';
          else if (ext >= z.ZD) p.der.rev = '更大级别盘整';
          else if (ext >= dd) p.der.rev = '级别扩展';
        } else {
          if (ext < dd) p.der.rev = '反趋势';
          else if (ext <= z.ZG) p.der.rev = '更大级别盘整';
          else if (ext <= gg) p.der.rev = '级别扩展';
        }
        if (p.der.rev) continue;

        // 反向回抽未触及波动界：继续等待原方向的已完成构件。
        // 只有它重新突破背驰构件自身的极值，才把背驰确认标记为「未兑现」。
        const origin = items[p.c];
        for (let j = p.c + 2; j < items.length; j++) {
          const next = items[j];
          // pending 构件尚未完成；后续数据不能越过它提前作确认。
          if (!next || next.pending) break;
          if (next.dir !== p.dir) continue;
          const madeNewExtreme = down ? next.lo < origin.lo : next.hi > origin.hi;
          if (madeNewExtreme) {
            p.der.rev = '未兑现';
            p.der.dead = true;
            break;
          }
        }
      }
    };
    reversalOf(biBeiArr, biIt, biZsRaw0);
    reversalOf(segBeiArr, segIt, segZsRaw0);
    // ---- 区间套（14 课「精确大转折点寻找程序定理」）----
    // 大级别的转折点，其内部一定先有次级别的转折。这里只做一层共振：段级背驰点 c，
    // 若该段的最后一笔正好是笔级背驰的同一个点，就标 nested——两个级别同时确认的位置最硬。
    const biConfirm = new Set(biBeiArr
      .filter(p => !p.der.dead && (p.verdict.kind === '趋势背驰' || p.verdict.kind === '盘整背驰'))
      .map(p => p.c));
    for (const p of segBeiArr) {
      const sg = segArr[p.c];
      // 段级背驰若已确认未兑现，不参与区间套共振。
      p.der.nested = !!(!p.der.dead && sg && biConfirm.has(sg.end));
    }
    if (typeof window !== 'undefined' && window.__CHK && window.__CHK.dbg) {
      window.__CHK.rev = { bi: biBeiArr.filter(p => p.der.rev).map(p => p.c + 1 + ':' + p.der.rev), seg: segBeiArr.filter(p => p.der.rev).map(p => p.c + 1 + ':' + p.der.rev) };
      window.__CHK.nested = segBeiArr.filter(p => p.der.nested).map(p => p.c + 1);
    }
    const beiSets = arr => ({
      // 一类买卖点看 a/c 比较与两个中枢，不再因后续「未兑现」确认而删掉历史一类点。
      trend: new Set(arr.filter(p => p.verdict.kind === '趋势背驰').map(p => p.c)),
      // 反向构件尚未完成、回抽未触及波动界仍在等待，或后来确认「未兑现」时，
      // 都不生成一类点。尤其 dead 只能影响确认时点之后的当前推演，不能因未来数据
      // 反向补生成过去曾被暂缓的一类点；历史信号只保留当时已经成立的结果。
      tentative: new Set(arr.filter(p => p.verdict.kind === '趋势背驰' && (!p.der.rev || p.der.dead)).map(p => p.c)),
      // 盘整背驰 → BP/SP。类盘整背驰（没有中枢）不上买卖点：力度对比缺少中枢依托，只作展示与读数。
      pan: new Set(arr.filter(p => p.verdict.kind === '盘整背驰').map(p => p.c)),
    });
    let biBSArr = buildBS(biIt, biZsRaw0, macdArr, rawBars, beiSets(biBeiArr));
    let segBSArr = buildBS(segIt, segZsRaw0, macdArr, rawBars, beiSets(segBeiArr));

    // 走势分解的依据：一类买卖点 + 趋势背驰。盘整背驰不结束走势。
    //   27 课 20954：第一个中枢之后出现的「背驰」不会是真正意义上的背驰，只能算盘整背驰，
    //   它的技术含义就是「一个企图脱离中枢的运动，由于力度有限，被阻止而出现回到中枢里」；
    //   既然回到中枢里，走势就没有结束，不能拿它当走势边界。29 课的背驰-转折定理
    //   （最后一个中枢级别扩展 / 更大级别盘整 / 该级别以上反趋势）讲的是趋势背驰。
    // 旧实现把盘整背驰也收进分解点，结果走势永远切在盘整背驰上、每个走势只剩一个中枢，
    // 走势类型恒为「盘整」（实测 syn1200/2400/4000 与 601808 全是 consol）——
    // 连带 opGate 的大级别闸门（要求 kind === 'trend'）永不成立。
    const BEI_KINDS = { '趋势背驰': 1, '盘整背驰': 1, '类盘整背驰': 1, '类趋势背驰': 1 };   // 展示用：图上会画出来的背驰类
    const CUT_KINDS = { '趋势背驰': 1 };                  // 分解点用：只有趋势背驰结束走势
    const decSet = (bsArr, beiArr) => {
      const s = new Set();
      for (const b of bsArr) if (isP1(b) && b.bi > 0) s.add(b.bi);
      // dead 只记录后续未兑现，不回溯删除历史走势分解点。
      for (const p of beiArr) if (CUT_KINDS[p.verdict.kind] && p.c > 0) s.add(p.c);
      return s;
    };
    // 走势边界做一次「级别过滤」：笔级别的背驰点很密，全按它切会切出单段/双段走势，
    // 违背分解定理二「任何走势至少由三段构成」。间隔不足三段的背驰属于次级别，
    // 它只让次级别走势转折，不结束当前走势——正因如此，中枢也**不**被它打断：
    // 日线上涨里的 30 分钟盘整背驰，日线中枢当然跨过去，那只说明走势内部在换挡。
    // 所以中枢与走势共用同一套边界（走势边界 ⊆ 背驰点），中枢只在走势区间内重新扫描。
    // 这里的 minSpan 只是**去抖**，不是级别判定：真正的级别递归（38 课同级别分解要求
    // 按级别唯一分解）本实现没有做。能做的两条硬约束在别处——①「走势至少三段」由 minSpan
    // 兜住；②「走势必完美（必然含一个中枢）」由下面规整循环里的 nz===0 并段兜住。
    // 试过在切点处再加「左段必须已含一个中枢」的结构条件，结果把一段 5 中枢的走势并成
    // 一个大盘整（中枢 69→73、扩张 2→1），比原来的问题更糟，故不采用（审查条目 M1-3 记录为「已知近似」）。
    const sparseCuts = (set, minSpan, total) => {
      const picked = [];
      let s = 0;
      for (const k of [...set].sort((a, b) => a - b)) {
        if (k > s && k - s + 1 >= minSpan) { picked.push(k); s = k + 1; }
      }
      // 尾巴不足三段：撤掉最后一个分解点，并回前一段（分解定理二：走势至少三段）。
      // 切断在 k 之后 → 最后一段是 [k+1, total-1]，段数 = total-1-k。
      while (picked.length && total - 1 - picked[picked.length - 1] < minSpan) picked.pop();
      return new Set(picked);
    };
    // 分解点（走势边界）只算一次，之后不再回写——这是刻意的单向设计。
    // 原因：buildBeiPairs 判趋势背驰时要看「两个类中枢是否不重叠」，分解点一变，
    // 背驰对跟着变，再切分中枢又会改分解点。实测把它做成「迭代到不动点」会连锁塌缩：
    // 伦敦金 60F 的 segCuts 从 5 变成 0、上证周线 biCuts 从 3 变成 0、沪深300 直接归零，
    // 也就是代码上方警过的退化解——为了「中枢不跨背驰」，干脆把背驰点算没了。
    const biDec = decSet(biBSArr, biBeiArr);
    const segDec = decSet(segBSArr, segBeiArr);
    const biCuts = sparseCuts(biDec, 3, biIt.length);
    const segCuts = sparseCuts(segDec, 3, segIt.length);

    // 第二轮：在每个走势区间内重新扫描中枢——中枢不得跨越走势边界，被边界截断后
    // 从断点重新起算（这是「中枢重新划分」的实际含义：改前是一条全序列扫到底，
    // 一个中枢能从上涨走势一路延伸到下跌走势去）。
    const biZsRaw = buildBiZs(bisArr, false, biCuts, undefined, zsCutStrict);   // 未合并：三类买卖点判定用
    // 不升级档专用：同一次扫描但**不按 9 段封顶**（用户 2026-11-20 口径：中枢只由三买/三卖结束，
    // 延伸震荡上百段也不另起中枢）。单独一份，免得改掉九段升级/扩张两档与买卖点的既有口径。
    // 分解点只分隔走势，不能截断不升级中枢，否则回抽回到原区间时会提前收尾并另起重叠中枢。
    const biZsRawNC = buildBiZs(bisArr, false, null, false, zsCutStrict);
    const segZsRawNC = buildSegZs(segArr, segBis, false, null, false, zsCutStrict);
    const biZsArr = buildBiZs(bisArr, true, biCuts, undefined, zsCutStrict);    // 已合并（60课中枢扩展）：画框、动力学、走势用
    const segZsRaw = buildSegZs(segArr, segBis, false, segCuts, undefined, zsCutStrict);
    const segZsArr = buildSegZs(segArr, segBis, true, segCuts, undefined, zsCutStrict);
    // 三套中枢算法（图例「中枢状态」三选一，各画各的全套，不是在同一套上筛标签）：
    //   不升级     —— 初始三段的重叠区间，此后一律不动（ZG0/ZD0），只在三买/三卖确认时结束；
    //   九段升级   —— 段数 ≥ 9 的中枢取初始/中间/最后三组三段区间的交集；
    //   扩张升级   —— 与前一中枢合并后的结果（高一级区间取两中枢波动区间交集）。
    // 三者共用「未合并」那趟扫描：plain 把区间还原成快照，up9 用重算后的区间，
    // expand 用合并后的数组（不是同一批对象，避免画框时互相改字段）。
    const plainOf = (zs, tag) => zs.map(z => ({
      ...z, state: 'plain', stateWhy: 'plain', lvl3: false, up9: false, up: 0,
      ZG: Number.isFinite(z.ZG0) ? z.ZG0 : z.ZG,
      ZD: Number.isFinite(z.ZD0) ? z.ZD0 : z.ZD,
      alg: tag
    }));
    const up9Of = (zs) => zs.map(z => ({ ...z, alg: 'up9' }));
    // 扩张算法：只有「并进来的」才升级，区间一律回到各自中枢的初始三段重叠
    // （＝前一中枢的 [ZD,ZG]，正是 Z66 验收时的 3090.05 / 2984.12）；
    // 没并的中枢在这套算法里仍是「不升级」，区间也不受九段算法影响。
    // 扩张档：框内区间＝高一级中枢区间 [max(DD), min(GG)]（两中枢波动区间交集）；
    //   没并进任何中枢的仍显示初始三段区间。coreZG/coreZD 保留本级别区间备查；
    //   mkTier 把这套副本交给 buildBS，所以本档的三类点读的就是当前档的 ZG/ZD。
    const expandOf = (zs) => zs.map(z => {
      const merged = !!z.expand;                      // 只认扩张（定理二），延伸并入的块不算
      const hiOk = merged && Number.isFinite(z.hiZG) && Number.isFinite(z.hiZD) && z.hiZG >= z.hiZD;
      const coreZG = Number.isFinite(z.ZG0) ? z.ZG0 : z.ZG;
      const coreZD = Number.isFinite(z.ZD0) ? z.ZD0 : z.ZD;
      return merged
        ? { ...z, state: 'expand', stateWhy: 'expand', lvl3: false, alg: 'expand',
            ZG: hiOk ? z.hiZG : coreZG, ZD: hiOk ? z.hiZD : coreZD, coreZG, coreZD, lv2: hiOk }
        : { ...z, state: 'plain', stateWhy: 'plain', lvl3: false, alg: 'expand',
            up9: false, up: 0, ZG: coreZG, ZD: coreZD, coreZG, coreZD, lv2: false };
    });
    const biZsPlain = plainOf(biZsRawNC, 'plain');
    const biZsUp9 = up9Of(biZsRaw);
    const biZsExpand = expandOf(biZsArr);
    const segZsPlain = plainOf(segZsRawNC, 'plain');
    const segZsUp9 = up9Of(segZsRaw);
    const segZsExpand = expandOf(segZsArr);
    // 中枢质量 / 烈度（§59）：按各档最终区间与自身时段内合并K线成交量累加
    try {
      const biSpan = z => {
        const a = bisArr[z.idxStart], b = bisArr[z.idxEnd];
        if (!a || !b) return null;
        const m0 = mergedArr[a.s], m1 = mergedArr[b.e];
        return (m0 && m1) ? [m0.s, m1.e] : null;
      };
      const segSpan = z => {
        const sa = segArr[z.idxStart], sb = segArr[z.idxEnd];
        if (!sa || !sb) return null;
        const b0 = segBis[sa.start], b1 = segBis[sb.end];
        if (!b0 || !b1) return null;
        const m0 = mergedArr[b0.s], m1 = mergedArr[b1.e];
        return (m0 && m1) ? [m0.s, m1.e] : null;
      };
      attachZsMass(biZsRaw, biSpan, mergedArr, rawBars);
      attachZsMass(biZsRawNC, biSpan, mergedArr, rawBars);
      attachZsMass(biZsArr, biSpan, mergedArr, rawBars);
      attachZsMass(biZsPlain, biSpan, mergedArr, rawBars);
      attachZsMass(biZsUp9, biSpan, mergedArr, rawBars);
      attachZsMass(biZsExpand, biSpan, mergedArr, rawBars);
      attachZsMass(segZsRaw, segSpan, mergedArr, rawBars);
      attachZsMass(segZsRawNC, segSpan, mergedArr, rawBars);
      attachZsMass(segZsArr, segSpan, mergedArr, rawBars);
      attachZsMass(segZsPlain, segSpan, mergedArr, rawBars);
      attachZsMass(segZsUp9, segSpan, mergedArr, rawBars);
      attachZsMass(segZsExpand, segSpan, mergedArr, rawBars);
    } catch (e) { /* 质量只是读数，算不出来不影响主流程 */ }

    // 顶层展示字段直接取「当前档」的结果（下面 tierSets），这里不再另算一套。
    // 原先这里按切分后的中枢又重算了一次 biBS/segBS，得到 143/15，跟三档的 186/173/94
    // 都不相等，成了没人选的第四套——只在 applyTierAnalysis 抛异常时才会露出来，
    // 表现为「图上框是一套、日志数值是另一套」。删掉，统一由 tierSets 供给。

    // 三套中枢各配一套「背驰比较对 → 买卖点 → 走势」：图例切「中枢状态」时整条分析
    // 跟着换。原来买卖点/背驰只按九段封顶那套判，切到不升级档（长框）后框的右端与买卖点
    // 标记就错位（用户 2026-11-20 反馈）。每档各算一份、切档只换指针不重算，切换是瞬间的。
    // 每档的背驰对必须**在本档中枢上重算并重跑三分类**（reversalOf）：中枢区间不同，
    // 「前两个中枢是否重叠」「回抽有没有回到中枢」就不同，趋势背驰的对数、以及哪些背驰
    // 未兑现（dead）都会变。早先只对顶层那套跑过 reversalOf，三档的背驰对没标 dead，
    // 于是切到 plain 档时一买/一卖会凭空多出一截（无背驰兑现确认）。
    function mkTier(bzArr, szArr) {
      const beiBi = buildBeiPairs(biIt, macdArr, bzArr);
      const beiSeg = buildBeiPairs(segIt, macdArr, szArr);
      reversalOf(beiBi, biIt, bzArr);
      reversalOf(beiSeg, segIt, szArr);
      // 区间套同样按本档重算：段级背驰点的末笔若也是本档的笔级背驰点，标 nested。
      // 与默认档保持一致：已确认未兑现的段级背驰不参与区间套共振。
      const confirmed = new Set(beiBi.filter(p => !p.der.dead && (p.verdict.kind === '趋势背驰' || p.verdict.kind === '盘整背驰')).map(p => p.c));
      for (const p of beiSeg) {
        const sg = segArr[p.c];
        p.der.nested = !!(!p.der.dead && sg && confirmed.has(sg.end));
      }
      const biBS = buildBS(biIt, bzArr, macdArr, rawBars, beiSets(beiBi));
      const segBS = buildBS(segIt, szArr, macdArr, rawBars, beiSets(beiSeg));
      // 走势分解点随本档中枢/背驰/买卖点重算，不能沿用默认档的全局 segCuts。
      const trendCuts = sparseCuts(decSet(segBS, beiSeg), 3, segIt.length);
      return {
        // 中枢数组与本档的背驰、买卖点、走势绑定；策略层必须读取同一档的 ZG/ZD。
        biZs: bzArr,
        segZs: szArr,
        biBei: beiBi,
        segBei: beiSeg,
        biBS: biBS,
        segBS: segBS,
        trends: buildTrends(szArr, segParts, 3, { beis: beiSeg, bs: segBS, items: segIt })
      };
    };
    // 背驰比较对（笔/段各一套）：每档按自身中枢起止重算 pw，避免沿用别档区间/离开段
    attachZsPower(biZsArr, bisArr, mergedArr, rawBars, true, macdArr);
    attachZsPower(biZsPlain, bisArr, mergedArr, rawBars, true, macdArr);
    attachZsPower(biZsUp9, bisArr, mergedArr, rawBars, true, macdArr);
    attachZsPower(biZsExpand, bisArr, mergedArr, rawBars, true, macdArr);
    attachZsPower(segZsArr, segArr, mergedArr, rawBars, false, macdArr);
    attachZsPower(segZsPlain, segArr, mergedArr, rawBars, false, macdArr);
    attachZsPower(segZsUp9, segArr, mergedArr, rawBars, false, macdArr);
    attachZsPower(segZsExpand, segArr, mergedArr, rawBars, false, macdArr);
    const tierSets = {
      plain: mkTier(biZsPlain, segZsPlain),
      up9: mkTier(biZsUp9, segZsUp9),
      expand: mkTier(biZsExpand, segZsExpand)
    };
    // 顶层展示字段 = 默认档（界面默认「不升级」）。applyTierAnalysis 载入后会按用户选的
    // 档位换成 tierSets[档]，所以这三个顶层值只在切档失败时兜底——它们和档位同源，
    // 不会出现「日志 143、图上 186」那种对不上的数。
    const tier0 = tierSets.plain;
    const segTrendArr = tier0.trends;
    // 线段划分的第一步：对每段的特征序列做包含处理，得到标准特征序列（画在图上供核对）
    const featSeqs = buildStdFeats(segBis, segArr, pendSeg);
    // 「无效」只统计确定作废的分型：末端待确认的候选分型（pendingBi）单独计数，
    // 否则同一个分型会既算无效、又算待确认。
    const pendSet = new Set((bi.pending || []).map(p => p.i));
    return {
      bars: rawBars, macd: macdArr, merged: mergedArr, incSet: incSet,
      fractals: frac, strokes: bi.strokes,
      badFractals: bi.bad.filter(f => !pendSet.has(f.i)), pendingBi: bi.pending || [],
      bis: bisArr, segBis: segBis, biZs: biZsArr, biZsRaw: biZsRaw, segments: segArr, segZs: segZsArr,
      segZsRaw: segZsRaw,
      segTrends: segTrendArr,
      pendingSeg: pendSeg, featSeqs: featSeqs,
      biBS: tier0.biBS, segBS: tier0.segBS,
      biBei: tier0.biBei, segBei: tier0.segBei,
      biDecBei: tier0.biBei.filter(p => BEI_KINDS[p.verdict.kind]),
      segDecBei: tier0.segBei.filter(p => BEI_KINDS[p.verdict.kind]),
      biDec: biDec, segDec: segDec,
      biCuts: biCuts, segCuts: segCuts,
      tiers: tierSets,
      biZsRaw0: biZsRaw0, segZsRaw0: segZsRaw0,
      biIt: biIt, segIt: segIt, segParts: segParts,
      // 三套中枢算法的产物（画框用；分析仍用上面的 biZs/segZs）
      biZsPlain: biZsPlain, biZsUp9: biZsUp9, biZsExpand: biZsExpand,
      segZsPlain: segZsPlain, segZsUp9: segZsUp9, segZsExpand: segZsExpand,
      // 段级历史快照仅包含已由后续非暂定反向段确认的连续前缀。
      segmentHistory: segHistory,
      segmentHistoryReady: segHistoryReady,
    };
  }

  // 统一日期身份：与 app.js 的 barTimeKey 一致，忽略秒并补齐月/日/时前导零。
  function segmentDateKey(value) {
    const t = String(value == null ? '' : value).trim().replace('T', ' ');
    const m = /^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?/.exec(t);
    if (!m) return t.slice(0, 16);
    const p2 = x => String(x).length < 2 ? '0' + x : String(x);
    let key = m[1] + '-' + p2(m[2]) + '-' + p2(m[3]);
    if (m[4] != null) key += ' ' + p2(m[4]) + ':' + p2(m[5]);
    return key;
  }

  // 通过线段端点实际落在哪根原始K线，建立跨全量重算稳定的端点身份。
  // 日期之外同时保存端点价与高/低侧，避免同一时间戳出现多个端点时仅凭日期误配。
  function segmentStrokeEndpointIdentity(bi, merged, bars, isStart) {
    if (!bi) return null;
    const mi = isStart ? bi.s : bi.e;
    const mm = merged && merged[mi];
    if (!mm) return null;
    const side = isStart
      ? (bi.dir === 'up' ? 'low' : 'high')
      : (bi.dir === 'up' ? 'high' : 'low');
    const rawK = side === 'low' ? mm.loI : mm.hiI;
    const b = bars && bars[rawK];
    const d = b && (b.d != null ? b.d : (b.date != null ? b.date : b.datetime));
    const price = b && Number(side === 'low' ? b.l : b.h);
    if (d == null || !Number.isFinite(price)) return null;
    return { date: segmentDateKey(d), price, side };
  }

  function segmentEndpointIdentityKey(endpoint) {
    if (!endpoint || !endpoint.date || !Number.isFinite(Number(endpoint.price))
        || (endpoint.side !== 'low' && endpoint.side !== 'high')) return '';
    return endpoint.date + '|' + endpoint.side + '|' + String(Number(endpoint.price));
  }

  // 兼容旧调用点；持久化和恢复逻辑使用完整端点身份。
  function segmentStrokeEndpointDate(bi, merged, bars, isStart) {
    const endpoint = segmentStrokeEndpointIdentity(bi, merged, bars, isStart);
    return endpoint ? endpoint.date : '';
  }

  // 只有当前段和下一段都不是末端兜底段，当前段才算有独立的反向结构作确认。
  // 必须取连续前缀：遇到第一条未确认边界就停止，不能越过它冻结后面的段。
  function confirmedSegmentPrefix(segs) {
    const out = [];
    if (!Array.isArray(segs)) return out;
    for (let i = 0; i + 1 < segs.length; i++) {
      const current = segs[i], next = segs[i + 1];
      if (!current || !next || current.prov || next.prov) break;
      out.push(current);
    }
    return out;
  }

  function segmentHistoryRecords(segs, bis, merged, bars) {
    const stable = confirmedSegmentPrefix(segs);
    if (!stable.length || stable[0].start !== 0) return [];
    const records = [];
    for (const s of stable) {
      const start = segmentStrokeEndpointIdentity(bis[s.start], merged, bars, true);
      const end = segmentStrokeEndpointIdentity(bis[s.end], merged, bars, false);
      if (!start || !end || !s.dir || !SEG_CASES.has(s.case)) return [];
      records.push({
        startDate: start.date, endDate: end.date,
        startPrice: start.price, endPrice: end.price,
        startSide: start.side, endSide: end.side,
        dir: s.dir, case: s.case, level: s.level || 2,
      });
    }
    return records;
  }

  // 只在快照可以从当前数据起点完整、连续地映射回笔序列时恢复。
  // 若行情窗口缺少旧端点、日期重复或新旧结构无法拼接，就退回本次全量计算，不强行拼接。
  function restoreSegmentHistory(bis, merged, bars, fresh, history) {
    const source = Array.isArray(fresh) ? fresh : [];
    if (!Array.isArray(history) || !history.length) return { segments: source, ready: true };
    // 数据源可能只保留最近 N 根 K 线：快照最前面的线段会整体落到当前窗口左侧。
    // 这类过期前缀不再参与恢复；当前窗口内的后续记录仍按端点严格映射。
    // 若某条记录日期仍在可见窗口内却映射失败，不能跳过，必须安全回退。
    const firstBar = bars && bars[0];
    const firstRawDate = firstBar && (firstBar.d != null ? firstBar.d
      : (firstBar.date != null ? firstBar.date : firstBar.datetime));
    const firstVisibleDate = firstRawDate == null ? '' : segmentDateKey(firstRawDate);
    let historyOffset = 0;
    if (firstVisibleDate) {
      while (historyOffset < history.length) {
        const h = history[historyOffset];
        if (!h || !h.startDate || !h.endDate || !SEG_CASES.has(h.case)
            || (h.dir !== 'up' && h.dir !== 'down')) {
          return { segments: source, ready: false };
        }
        const startDate = segmentDateKey(h.startDate);
        const endDate = segmentDateKey(h.endDate);
        if (startDate >= firstVisibleDate) break;
        // 只有整段都已离开当前窗口，才允许跳过。
        // 若旧段终点仍在窗口内，说明窗口从该冻结段中间截断；
        // 不能把后续段前面的局部行情重新拼成一个看似完整的新前缀。
        if (endDate >= firstVisibleDate) return { segments: source, ready: false };
        historyOffset++;
      }
    }
    const activeHistory = history.slice(historyOffset);
    if (!activeHistory.length) return { segments: source, ready: true };

    // 冻结前先核对当前全量计算得出的已确认前缀。
    // 同一起点端点身份只能对应同一条冻结事实；终点、方向、划分类型或级别变化都必须阻断，
    // 不能让旧快照静默掩盖新旧结构冲突，也不能用新结果覆盖旧历史。
    const freshRecords = segmentHistoryRecords(source, bis, merged, bars);
    const startKey = h => {
      if (!h || !h.startDate) return '';
      if (h.startPrice != null && h.startSide) {
        return segmentEndpointIdentityKey({
          date: h.startDate, price: Number(h.startPrice), side: h.startSide
        });
      }
      return 'date:' + segmentDateKey(h.startDate);
    };
    const factKey = h => [
      segmentDateKey(h.endDate), h.endSide || '', h.endPrice == null ? '' : String(Number(h.endPrice)),
      h.dir, h.case, h.level || 2
    ].join('@');
    const freshByStart = new Map();
    for (const h of freshRecords) {
      const key = startKey(h);
      if (!key || freshByStart.has(key)) return { segments: source, ready: false };
      freshByStart.set(key, h);
    }
    for (const h of activeHistory) {
      const current = freshByStart.get(startKey(h));
      if (current && factKey(current) !== factKey(h)) {
        return { segments: source, ready: false };
      }
    }
    const starts = new Map(), ends = new Map();
    const startsByIdentity = new Map(), endsByIdentity = new Map();
    const putUnique = (map, key, index) => {
      if (!key) return;
      map.set(key, map.has(key) ? -1 : index);
    };
    for (let i = 0; i < (bis || []).length; i++) {
      const startPoint = segmentStrokeEndpointIdentity(bis[i], merged, bars, true);
      const endPoint = segmentStrokeEndpointIdentity(bis[i], merged, bars, false);
      if (startPoint) {
        putUnique(starts, startPoint.date, i);
        putUnique(startsByIdentity, segmentEndpointIdentityKey(startPoint), i);
      }
      if (endPoint) {
        putUnique(ends, endPoint.date, i);
        putUnique(endsByIdentity, segmentEndpointIdentityKey(endPoint), i);
      }
    }
    const frozen = [];
    let firstStart = -1;
    for (let i = 0; i < activeHistory.length; i++) {
      const h = activeHistory[i];
      if (!h || !h.startDate || !h.endDate || !SEG_CASES.has(h.case)
          || (h.dir !== 'up' && h.dir !== 'down')) return { segments: source, ready: false };
      const hasStartIdentity = h.startPrice != null || h.startSide != null;
      const hasEndIdentity = h.endPrice != null || h.endSide != null;
      const startIdentity = hasStartIdentity
        ? segmentEndpointIdentityKey({ date: h.startDate, price: Number(h.startPrice), side: h.startSide }) : '';
      const endIdentity = hasEndIdentity
        ? segmentEndpointIdentityKey({ date: h.endDate, price: Number(h.endPrice), side: h.endSide }) : '';
      const expectedStartSide = h.dir === 'up' ? 'low' : 'high';
      const expectedEndSide = h.dir === 'up' ? 'high' : 'low';
      if ((hasStartIdentity && (!startIdentity || h.startSide !== expectedStartSide))
          || (hasEndIdentity && (!endIdentity || h.endSide !== expectedEndSide))
          || (hasStartIdentity !== hasEndIdentity)) return { segments: source, ready: false };
      // 新快照用日期+端点价+高低侧精确映射；旧格式仅日期可用时保留兼容路径，
      // 但日期重复会被标记为歧义并安全阻断，不猜测具体端点。
      const start = hasStartIdentity ? startsByIdentity.get(startIdentity) : starts.get(segmentDateKey(h.startDate));
      const end = hasEndIdentity ? endsByIdentity.get(endIdentity) : ends.get(segmentDateKey(h.endDate));
      if (!Number.isInteger(start) || start < 0 || start >= bis.length
          || !Number.isInteger(end) || end < 0 || end >= bis.length
          || end < start || ((end - start) & 1)
          || bis[start].dir !== h.dir || bis[end].dir !== h.dir
          || (i > 0 && start !== frozen[i - 1].end + 1)) {
        return { segments: source, ready: false };
      }
      if (i === 0) firstStart = start;
      frozen.push({ start, end, dir: h.dir, case: h.case, prov: false, level: h.level || 2 });
    }
    // 起点身份可能因全量重算的边界移动而不再命中同一个 startKey。
    // 因此还要按笔区间检查：新算出的任何线段只要与冻结区间相交，就必须完整重合；
    // 部分覆盖或跨越冻结边界意味着新旧分段结构冲突，不能拼接。
    for (const frozenSeg of frozen) {
      for (const freshSeg of source) {
        if (!freshSeg || !Number.isInteger(freshSeg.start) || !Number.isInteger(freshSeg.end)) {
          return { segments: source, ready: false };
        }
        const overlaps = freshSeg.start <= frozenSeg.end && freshSeg.end >= frozenSeg.start;
        if (overlaps && (freshSeg.start !== frozenSeg.start || freshSeg.end !== frozenSeg.end)) {
          return { segments: source, ready: false };
        }
        if (overlaps && (freshSeg.dir !== frozenSeg.dir || freshSeg.case !== frozenSeg.case
            || (freshSeg.level || 2) !== (frozenSeg.level || 2))) {
          return { segments: source, ready: false };
        }
      }
    }
    // 用户向前加载更早K线后，旧快照的首段不再从笔0开始。
    // 此时仅接受「新算出的前缀能完整接到旧快照首段之前」的情况；前缀不完整、
    // 末段仍 prov 或方向不交替都会被后面的不变量检查挡下，安全退回全量计算。
    let prefix = [];
    if (firstStart > 0) {
      const prefixBis = bis.slice(0, firstStart);
      if (prefixBis.length < 3) return { segments: source, ready: false };
      prefix = buildSegments(prefixBis, merged);
      const lastPrefix = prefix[prefix.length - 1];
      if (!prefix.length || prefix[0].start !== 0
          || !lastPrefix || lastPrefix.end !== firstStart - 1 || lastPrefix.prov
          || (prefix.inv && prefix.inv.hard && prefix.inv.hard.length)) {
        return { segments: source, ready: false };
      }
    }
    const offset = frozen[frozen.length - 1].end + 1;
    // source 已由完整 bis 序列执行过 buildSegments。不能把 tail 单独切出来重新判定：
    // judgeSegments 的首段没有 prev，上下文相关的「紧接前段逆向缺口」一笔成段分支
    // 会因此失效，导致冻结边界之后的首笔段可能被漏判或改判。
    // 直接沿用全量判定中冻结边界之后的部分，再与不可变 frozen 拼接。
    const suffix = source
      .filter(s => s && Number.isInteger(s.start) && s.start >= offset)
      .map(s => Object.assign({}, s));
    const combined = prefix.concat(frozen, suffix);
    const inv = assertSegInvariants(bis, combined);
    if (inv.hard.length) return { segments: source, ready: false };
    Object.defineProperty(combined, 'inv', { value: inv, enumerable: false });
    Object.defineProperty(combined, 'rawCount', {
      value: frozen.length + (suffix.rawCount || suffix.length), enumerable: false
    });
    return { segments: combined, ready: true };
  }

  // 当前笔「进行中」状态（缠中说禅笔定理·第91课：方向变量 × 位置变量 → 四状态）
  //   方向变量 = 当前笔方向：最后一个已确认笔端点是底 → 向上笔；是顶 → 向下笔。
  //   位置变量 = 这一笔的转折分型走到了哪一步：
  //     'building' 分型构建中：极值K线已经出现，但右侧那根标准K线还没给出确认
  //                （极值恰好是最新一根标准K线时，右侧K线还没出来，自然属于构建中）；
  //     'formed'   分型成立：极值的左右各有一根标准K线，右邻的高/低点已经确认转折
  //                （页面上一律显示「构建中」——三根K线凑出分型不等于它已经作数，
  //                  还要看这一笔有没有被反向笔确认，所以文案不区分「成立/构筑」）。
  //
  // 关键：判分型必须用「包含处理后的标准K线」。62课原文——顶/底分型是「经过包含关系处理后的
  // 三根 K 线」的组合。用原始K线看，一根大阳线后面跟几根小阴小阳，会被误当成"顶正在构筑"；
  // 而按标准K线，这些包含关系早就并成一根了，分型的第三根可能已经到位。
  // 旧实现只认「已确认的分型」（findFractals 的三根组合），于是：
  //   · 极值那根是最后一根K线（真正在构建）时——分型还不存在 → 报「无」；
  //   · 右侧K线一到、分型成立、笔翻转之后——它也报「无」。
  // 「构建中」这一状态永远不会出现，这正是"图上明明在构筑顶、面板却说分型无"的来源。
  function biStateNow(r) {
    const m = r.merged, st = r.strokes, bars = r.bars || [];
    if (!m || m.length < 2) return null;
    // ── 当前笔方向：最后那个笔端点到底算不算数 ───────────────────────────────
    // buildBi 只要「端点分型 + 成笔间距」达标就会把端点冻结，那只是说这一笔
    // **画得出来**，不等于它**已经结束**——缠论里一笔的终结要靠反向笔成立来确认。
    // 顶分型刚出来 1 根、反向连一根像样的K线都没有时，原笔仍在延续，
    // 报「向下笔」会把「顶分型构建中」错读成「已经跌了一段」。
    // 判据：端点之后是否已出现反向分型、且与端点的间距够成一笔、且端点未被最新价破掉。
    let dirUp, anchor, turnConfirmed = true;
    if (st && st.length) {
      const last = st[st.length - 1];
      if (st.length >= 2) {
        const prev = st[st.length - 2];
        const revKind = last.kind === 'top' ? 'bottom' : 'top';
        // ① 端点之后是否已出现反向分型（哪怕间距还不够成一笔）——分型一露头，
        //    说明走势真的反向展开了，原笔到这里就可以收尾；
        // ② 端点极值K线之后是否已走出 4 根以上的原始K线——够放下一笔的骨架，
        //    单边下跌不产生分型时也要认账，否则跌了一大段还报「原方向构建分型」。
        const revF = (r.fractals || []).find(f => f.i > last.i && f.kind === revKind);
        const endRaw = last.kind === 'top' ? m[last.i].hiI : m[last.i].loI;
        const rawAfter = endRaw != null ? bars.length - 1 - endRaw : m.length - 1 - last.i;
        const lastM = m[last.i], curM = m[m.length - 1];
        const broken = last.kind === 'top' ? curM.h > lastM.h : curM.l < lastM.l;   // 端点被最新价突破 → 本就不是转折
        if ((revF || rawAfter >= 4) && !broken) {
          // 原笔确实结束了，当前笔从该端点起、方向与它相反
          anchor = last.i; dirUp = last.kind === 'bottom';
        } else {
          // 反向还没露头：这一笔尚未被确认结束，方向仍归它，极值处只是分型（构顶构底中）
          anchor = prev.i; dirUp = last.kind === 'top'; turnConfirmed = false;
        }
      } else {
        anchor = last.i;
        dirUp = last.kind === 'bottom';
      }
    } else {
      anchor = 0;
      dirUp = m[1].h > m[0].h;
    }
    const target = dirUp ? 'top' : 'bottom';   // 这一笔要找的转折分型
    const dt = k => (bars[m[k].e] ? bars[m[k].e].d : '');
    const sinceTurn = m.length - 1 - anchor;   // 转折（笔端点）之后已走出的标准K线数
    // 当前笔的极值（向上笔找最高、向下笔找最低）
    let peak = anchor;
    for (let k = anchor; k < m.length; k++) {
      if (dirUp ? m[k].h > m[peak].h : m[k].l < m[peak].l) peak = k;
    }
    const fxAt = k => (r.fractals || []).find(f => f.i === k);
    // 分型的「可用性」：形态成立（fractals 里有）≠ 这一笔的转折分型。
    // 只有落在笔端点（strokes）或末端待确认候选（pendingBi）里的分型才算这一笔在做的分型；
    // 其余分型是被笔结构否掉的（例如与相邻分型间距不足、根本不构成一笔），
    // 若把它当转折分型，就会出现「图上打红叉、日志却说底分型构建中」的自相矛盾。
    const biSet = new Set((st || []).map(s => s.i));
    const pendSet = new Set((r.pendingBi || []).map(s => s.i));
    let stage, pk = peak, kind = target;
    if (turnConfirmed && sinceTurn <= 2 && !(fxAt(peak) && fxAt(peak).kind === target)) {
      // 刚转折：报告笔端点那个刚刚成立的分型（向上笔→顶分型，向下笔→底分型）
      stage = 'formed'; pk = anchor; kind = dirUp ? 'bottom' : 'top';
    } else {
      const fx = fxAt(peak);
      if (fx && fx.kind === target && (biSet.has(fx.i) || pendSet.has(fx.i))) stage = 'formed';
      // 极值处的分型形态成立、但被笔结构否定（间距不足/被同类更极端者取代）→ 不作数
      else if (fx && fx.kind === target) stage = 'invalid';
      // 价格已经离开极值、但右邻还没给出确认 → 分型正在构筑
      else if (peak < m.length - 1) stage = 'building';
      // 极值就是最后一根标准K线 → 这一笔还在延伸，分型尚未开始构筑
      else stage = 'none';
    }
    const pkPx = kind === 'top' ? m[pk].h : m[pk].l;
    return {
      dirUp, dir: dirUp ? 'up' : 'down', kind, stage, turnConfirmed,
      peakI: pk, peakPx: pkPx,
      // 日期取极值实际落在的那根原始K线（标准K线可能由多根并成，用末根日期会错位）
      peakDate: (() => {
        const raw = kind === 'top' ? m[pk].hiI : m[pk].loI;
        return bars[raw] ? bars[raw].d : dt(pk);
      })(),
      tail: m.length - 1 - pk,                // 极值之后已出现几根标准K线
      sinceTurn,
      turned: pk === anchor,                  // 该分型是否已确认为笔端点（否则只是分型成立、还不成笔）
      peakIsEnd: biSet.has(pk),               // 极值处那个分型本身已经是笔端点（与「是不是本笔起点」是两件事）
      anchorI: anchor, anchorDate: dt(anchor),
      anchorPx: dirUp ? m[anchor].l : m[anchor].h,
      mergeCnt: m[pk].n || 1,                 // 极值那根标准K线由几根原始K线并成
    };
  }

  // 当前线段「进行中」方向（线段由奇数笔构成、严格交替）：
  // 最后一条已确认线段结束后，最新K线所处的新线段方向与其相反；尚无线段时取第一笔方向。
  function currentSegDir(r) {
    const segs = r.segments, bis = r.bis;
    if (!bis.length) return null;
    if (!segs.length) return bis[0].dir;
    const lastSeg = segs[segs.length - 1];
    if (lastSeg.end + 1 < bis.length) return bis[lastSeg.end + 1].dir;
    return lastSeg.dir;   // 最后一段刚结束且无新笔，方向延续
  }

  // MACD：EMA12 - EMA26 得 DIF，DIF 的 9 日 EMA 得 DEA，柱 = 2*(DIF-DEA)
  function computeMacd(bars, mult) {
    const k = (mult === 2 || mult === 3) ? mult : 1;
    const pS = 12 * k, pL = 26 * k, pM = 9 * k;
    const aS = 2 / (pS + 1), aL = 2 / (pL + 1), aM = 2 / (pM + 1);
    const n = bars.length;
    const out = new Array(n);
    let eS = 0, eL = 0, dea = 0;
    for (let i = 0; i < n; i++) {
      const c = bars[i].c;
      if (i === 0) { eS = c; eL = c; }
      else { eS = eS * (1 - aS) + c * aS; eL = eL * (1 - aL) + c * aL; }
      const dif = eS - eL;
      if (i === 0) dea = dif; else dea = dea * (1 - aM) + dif * aM;
      out[i] = { dif, dea, hist: 2 * (dif - dea), eS, eL };
    }
    return out;
  }

  // ---------- 动力学：只留原文 24 课的 MACD 柱面积 ----------
  // 早先这一节堆过一串自造量：标度（区间振幅）、笔/段均力度、峰力度、反抗序列质量、
  // 中枢质量、冲量 S、均速 V、拉伸率、扩幅/缩幅、拉力/推力。它们都只进日志与悬停读数，
  // 从不参与任何判定，却让「力度」在代码里有四五种互不等价的算法——2026-11-18 按要求整条删除。
  // 现在笔/段上只存结构量（端点极值 hi/lo、合并K线区间 sK/eK、根数 n），
  // 力度一律是 attachAreaPower 写入的 MACD 同向柱面积 area（末段还在走按 24 课 16878 ×2 外推）。
  // 笔的结构量：端点极值 + 合并K线区间 + 根数。MACD 柱面积由 attachAreaPower 统一写入。
  // 标度、均力度、冲量、反抗质量、拉伸率这些自造量已整条删除（原文 24 课只比柱子面积）。
  function attachBiPower(bis, m, bars, M) {
    for (const b of bis) {
      const sK = m[b.s].s, eK = m[b.e].s;
      b.pw = { hi: b.hi, lo: b.lo, sK, eK, n: Math.max(1, eK - sK + 1) };
    }
    return bis;
  }

  // 线段的结构量：段内笔的极值 + 合并K线区间 + 根数。面积同样由 attachAreaPower 写入。
  function attachSegPower(segs, bis, m, bars, M) {
    for (const sg of segs) {
      let hi = -Infinity, lo = Infinity;
      for (let k = sg.start; k <= sg.end; k++) {
        const x = bis[k];
        if (!x) continue;
        if (x.hi > hi) hi = x.hi;
        if (x.lo < lo) lo = x.lo;
      }
      const sK = m[bis[sg.start].s].s, eK = m[bis[sg.end].e].s;
      sg.hi = hi; sg.lo = lo;
      sg.pw = { hi, lo, sK, eK, n: Math.max(1, eK - sK + 1) };
    }
    return segs;
  }

  // 背驰与否一律看 buildBeiPairs 里的 MACD 柱面积比。
  // 离开段 / 进入段的 MACD 柱面积比：≥1 是推力（力度不减，离开有效），<1 是拉力（力度衰竭）。
  // 原文只有面积这一种力度，所以这里直接吃面积比。
  // 背驰比较对：同向的两段之间夹着一段反向的，且后段创了新极值，这样才有「比力度」的资格。
  // 判定按原文（24 课《MACD对背驰的辅助判断》、27 课），不再拿自造的「平均力度」当主体：
  //   趋势背驰（24 课 16864）：九笔/九段 a+A+b+B+c，A、B 是两个同向递进且不重叠的标准中枢；
  //     比较 c 与 a 的同向 MACD 柱面积，c < a 且创新极值 → 标准趋势背驰。
  //   盘整背驰（24 课 16884/16889）：五笔/五段 a+A+b，只有一个标准中枢；
  //     比较 b 与 a 的同向 MACD 柱面积，b < a（不要求价格创新极值）。
  //   类盘整背驰：三笔/三段 a+b+c，b 是反向类中枢，a、c 同向，比较 c 与 a 的面积。
  //   类趋势背驰：五笔/五段 a+b+c+d+e，b、d 是两个反向类中枢且同向递进、不重叠；
  //     比较同向离开段 c 与 e 的面积，不要求标准中枢序列。
  // 27 课 20965 的放宽：面积、以及「回抽 0 轴后 DIF 不创新低」，二者取一即可算背弛信号。
  // 均力度/标度/拉伸率/反抗质量这些自造量已删除，判定与读数都只用 MACD 柱面积。
  function buildBeiPairs(items, M, zs) {
    const out = [];
    // 判定式用 MACD 柱面积（离开段 < 进入段）；M 行另给「每周期平均面积」，只作读数。
    const mRatio = (x, y) => {
      const mx = macdPowerAvg(x, M), my = macdPowerAvg(y, M);
      return my > 0 ? mx / my : null;
    };
    const mAreaRaw = (x, y) => {
      const mx = macdPower(x, M), my = macdPower(y, M);
      return my > 0 ? mx / my : null;
    };
    // 24 课 16877-16878：「MACD 柱子的面积不需要全出来……把已经出现的面积乘 2，就可以当成
    // 是该段的面积」。只对未完成（pending）段做外推；已完成段不能因最后一根 K 线落点而混用口径。
    const areaOf = (it) => {
      if (!it) return 0;
      const raw = macdPower(it, M);
      return it.pending ? raw * 2 : raw;
    };
    const difAt = (k) => { const h = M[k]; return h ? h.dif : 0; };
    // 24 课 16889 的「C 段破不破中枢」：中枢取 C 段之前最近的那个已完成中枢（与本级别
    // 中枢同一套算法，由调用方传进来）。取不到（历史开头）时返回 null，按「未破」保守处理。
    const zsBefore = (k) => {
      if (!zs || !zs.length) return null;
      let best = null;
      for (const z of zs) if (z.idxEnd != null && z.idxEnd < k && (!best || z.idxEnd > best.idxEnd)) best = z;
      return best;
    };
    // 同级别断言：背驰只在同级别、同向、均已完成的两段之间才有意义。
    const lvOk = (x, y) => !(x && y && x.level != null && y.level != null) || x.level === y.level;
    const lvAll = (arr) => {
      let lv = null;
      for (const x of arr) {
        if (!x || !x.pw || x.pending) return false;
        if (x.level != null) {
          if (lv == null) lv = x.level;
          else if (lv !== x.level) return false;
        }
      }
      return true;
    };
    const zsList = Array.isArray(zs) ? zs.filter(x => x && x.idxEnd != null && x.ZG != null && x.ZD != null) : [];
    // 两个区间不重叠（端点相接按不重叠处理，与标准趋势中枢递进判定一致）。
    const noOverlap = (x, y) => Math.max(x.ZD, y.ZD) >= Math.min(x.ZG, y.ZG);

    // 中枢的「三笔一组」判法（与 scanZs 同一口径）：连续三笔的 ZG=min(高点)、ZD=max(低点)，
    // ZG < ZD 就不构成中枢。k 是中枢第一笔的下标，返回 ZG/ZD 与两端下标，否则 null。
    const zgzdAt = (k) => {
      const x = items[k], y = items[k + 1], z = items[k + 2];
      if (!x || !y || !z || !x.pw || !y.pw || !z.pw) return null;
      const ZG = Math.min(x.hi, y.hi, z.hi), ZD = Math.max(x.lo, y.lo, z.lo);
      return ZG >= ZD ? { ZG, ZD, a: k, b: k + 2 } : null;
    };
    // 盘整背驰必须只有一个中枢；若当前中枢之前紧邻一个同向递进、不重叠的标准中枢，
    // 说明处在多中枢趋势中，不能把离开第一个中枢的回抽降级成盘整背驰。
    const priorTrendCenter = (z, up) => {
      let q = null;
      if (zsList.length) {
        for (const x of zsList) if (x.idxEnd < z.a && (!q || x.idxEnd > q.idxEnd)) q = x;
      } else {
        for (let k = z.a - 3; k >= 0; k--) {
          const x = zgzdAt(k);
          if (x && noOverlap(x, z)) { q = x; break; }
        }
      }
      if (!q || !noOverlap(q, z)) return false;
      return up ? (z.ZG > q.ZG && z.ZD > q.ZD) : (z.ZD < q.ZD && z.ZG < q.ZG);
    };
    // 24 课第④条：中枢把 MACD 黄白线回拉到 0 轴附近。用中枢段内最小 |DIF| ÷ 比较区间极值 |DIF|。
    const zeroBackOf = (sK, eK, refLoK, refHiK) => {
      let mid = Infinity, mx = 0;
      for (let k = sK; k <= eK; k++) { const v = Math.abs((M[k] && M[k].dif) || 0); if (v < mid) mid = v; }
      for (let k = refLoK; k <= refHiK; k++) { const v = Math.abs((M[k] && M[k].dif) || 0); if (v > mx) mx = v; }
      return (Number.isFinite(+mid) && mx > 0) ? mid / mx : null;
    };

    // 四级窗口：
    //   ① 趋势背驰  a+A+b+B+c：a 进入段，A/B 各是「三笔一组」的中枢，b 是连接段，c 离开段
    //      → 9 笔窗口，比 a 与 c（例如 395 与 403）。
    //   ② 盘整背驰  a+A+b  ：a 进入段，A 是「三笔一组」的中枢，b 离开段
    //      → 5 笔窗口，比 a 与 b（例如 395 与 399）。
    //   ③ 类盘整背驰 a+b+c  ：没有标准中枢，中间只有一笔反向走势（「类中枢」）
    //      → 3 笔窗口，比 a 与 c（例如 395 与 397）。
    //   ④ 类趋势背驰 a+b+c+d+e：b、d 是两个反向类中枢且同向递进、不重叠
    //      → 5 笔窗口，比同向离开段 c 与 e。
    // 同一位置只出一种结论：越大结构越优先（9 → 5 盘整/类趋势 → 3），避免一笔上叠多层标签。
    for (let i = 2; i < items.length; i++) {
      const e = items[i];
      if (!e.pw) continue;
      // 24 课 16864：C 段走势完成时才比面积，未完成的笔/段不进比较。
      if (e.pending) continue;
      const up = e.dir === 'up';
      const ext = (x) => (up ? e.hi > x.hi : e.lo < x.lo);   // 离开段是否创新极值
      let hit = null;

      // ① 趋势背驰 a+A+b+B+c：A、B 取本档中枢；B 的终点紧邻 c，A 为 B 之前最近的中枢。
      if (zsList.length) {
        let z2 = null, z1 = null;
        for (const x of zsList) if (x.idxEnd === i - 1 && x.idxStart != null) { z2 = x; break; }
        if (z2) for (const x of zsList) if (x.idxEnd < z2.idxStart && x.idxStart != null && (!z1 || x.idxEnd > z1.idxEnd)) z1 = x;
        const ai = z1 ? z1.idxStart - 1 : -1;
        const a0 = ai >= 0 ? items[ai] : null;
        if (z1 && z2 && a0 && a0.pw && a0.dir === e.dir && lvAll(items.slice(ai, i + 1)) && ext(a0)) {
          const gg = z => z.GG != null && Number.isFinite(+z.GG) ? z.GG : z.ZG, dd = z => z.DD != null && Number.isFinite(+z.DD) ? z.DD : z.ZD;
          const prog = up ? (z2.ZG > z1.ZG && z2.ZD > z1.ZD) : (z2.ZD < z1.ZD && z2.ZG < z1.ZG);
          const sep = up ? dd(z2) > gg(z1) : gg(z2) < dd(z1);
          const leave = up ? (e.hi > z2.ZG) : (e.lo < z2.ZD);
          const rArea = areaOf(a0) > 0 ? areaOf(e) / areaOf(a0) : null;
          if (prog && sep && leave && rArea != null && rArea < 1) {
            const bS = items[z1.idxEnd + 1], bE = items[z2.idxStart - 1] || bS;
            hit = {
              kind: '趋势背驰', rule: 'area', a: ai, five: true,
              basis: {
                newExtreme: true, twoZs: true, zsOverlap: false,
                z1: { a: z1.idxStart, b: z1.idxEnd, ZG: z1.ZG, ZD: z1.ZD },
                z2: { a: z2.idxStart, b: z2.idxEnd, ZG: z2.ZG, ZD: z2.ZD },
              },
              read: {
                rArea, rMacd: mRatio(e, a0), rMacdRaw: mAreaRaw(e, a0),
                zeroBack: (bS && bS.pw && bE && bE.pw) ? zeroBackOf(bS.pw.sK, bE.pw.eK, a0.pw.sK, e.pw.eK) : null,
                areaOk: true, zeroAlt: false,
              },
            };
          }
        }
      }

      // ② 盘整背驰：5 笔
      if (!hit && i >= 4) {
        const a0 = items[i - 4], z = zgzdAt(i - 3);
        if (a0.pw && z && lvAll(items.slice(i - 4, i + 1)) && !priorTrendCenter(z, up)) {
          const leave = up ? (e.hi > z.ZG) : (e.lo < z.ZD);
          const rArea = areaOf(a0) > 0 ? areaOf(e) / areaOf(a0) : null;
          if (leave && rArea != null) {
            const zeroBack = zeroBackOf(items[i - 3].pw.sK, items[i - 1].pw.eK, a0.pw.sK, e.pw.eK);
            const difOk = up ? difAt(e.hiK) < difAt(a0.hiK) : difAt(e.loK) > difAt(a0.loK);
            const areaOk = rArea < 1;
            // 27 课 20965：「回抽 0 轴后 DIF 不创新低」与「面积明显缩小」取一即可。
            const zeroAlt = !areaOk && zeroBack != null && zeroBack <= 0.35 && difOk;
            if (areaOk || zeroAlt) {
              hit = {
                kind: '盘整背驰', rule: areaOk ? 'area' : 'zero', a: i - 4, five: false,
                basis: { newExtreme: false, zA: z.a, zB: z.b, ZG: z.ZG, ZD: z.ZD },
                read: {
                  rArea, rMacd: mRatio(e, a0), rMacdRaw: mAreaRaw(e, a0),
                  zeroBack, areaOk, zeroAlt,
                  brokeZs: up ? (e.hi > z.ZG) : (e.lo < z.ZD),
                  zsSrc: 'z', zsZD: z.ZD, zsZG: z.ZG,
                },
              };
            }
          }
        }
      }

      // ③ 类趋势背驰：5 笔 a+b+c+d+e，b、d 为两个反向类中枢且同向递进、不重叠。
      // 放在类盘整前：其最后三段天然满足 a+b+c，不能被 3 笔窗口抢先判成类盘整。
      if (!hit && i >= 4) {
        const a1 = items[i - 4], b1 = items[i - 3], c1 = items[i - 2], d1 = items[i - 1];
        if (a1 && b1 && c1 && d1 && lvAll(items.slice(i - 4, i + 1))
            && a1.dir === e.dir && c1.dir === e.dir
            && b1.dir !== e.dir && d1.dir !== e.dir
            && Math.max(b1.lo, d1.lo) >= Math.min(b1.hi, d1.hi)
            && (up ? (d1.hi > b1.hi && d1.lo > b1.lo)
                   : (d1.hi < b1.hi && d1.lo < b1.lo))) {
          const rArea = areaOf(c1) > 0 ? areaOf(e) / areaOf(c1) : null;
          if (rArea != null && rArea < 1) {
            hit = {
              kind: '类趋势背驰', rule: 'area', a: i - 2, five: false,
              basis: {
                newExtreme: false, twoZs: false, zsOverlap: false,
                b: i - 3, d: i - 1,
              },
              read: {
                rArea, rMacd: mRatio(e, c1), rMacdRaw: mAreaRaw(e, c1),
                zeroBack: null, areaOk: true, zeroAlt: false,
                brokeZs: false, zsSrc: 'class', zsZD: null, zsZG: null,
              },
            };
          }
        }
      }

      // ④ 类盘整背驰：3 笔（中间那一笔就是「类中枢」）
      if (!hit) {
        const a2 = items[i - 2], b2 = items[i - 1];
        if (a2 && b2 && lvAll(items.slice(i - 2, i + 1))
            && a2.dir === e.dir && b2.dir !== e.dir) {
          const rArea = areaOf(a2) > 0 ? areaOf(e) / areaOf(a2) : null;
          if (rArea != null) {
            const areaOk = rArea < 1;
            const zeroBack = zeroBackOf(items[i - 1].pw.sK, items[i - 1].pw.eK, a2.pw.sK, e.pw.eK);
            hit = {
              kind: areaOk ? '类盘整背驰' : '延续',
              rule: areaOk ? 'area' : 'none', a: i - 2, five: false,
              basis: { newExtreme: false, zA: i - 1, zB: i - 1 },
              read: {
                rArea, rMacd: mRatio(e, a2), rMacdRaw: mAreaRaw(e, a2),
                zeroBack, areaOk, zeroAlt: false,
                brokeZs: false, zsSrc: 'none', zsZD: null, zsZG: null,
              },
            };
          }
        }
      }

      if (!hit) continue;
      out.push({
        a: hit.a, c: i, five: !!hit.five, dir: e.dir,
        // ---- 判据层：结论（kind）+ 判据（area/zero/none）+ 级别 + 依据 ----
        verdict: {
          kind: hit.kind, rule: hit.rule,
          level: e.level != null ? e.level : 1,
          basis: hit.basis,
        },
        // ---- 读数层：只给面板/悬停看，不参与判定 ----
        read: {
          rArea: hit.read.rArea, rMacd: hit.read.rMacd, rMacdRaw: hit.read.rMacdRaw,
          zeroBack: hit.read.zeroBack,
          zeroNear: hit.read.zeroBack != null && hit.read.zeroBack <= 0.35,
          areaOk: hit.read.areaOk, zeroAlt: !!hit.read.zeroAlt,
          brokeZs: hit.read.brokeZs,
          zsSrc: hit.read.zsSrc, zsZD: hit.read.zsZD, zsZG: hit.read.zsZG,
        },
        // ---- 派生层：reversalOf 写 rev/dead，computeSummary 写 nested ----
        der: { rev: '', dead: false, nested: false },
      });
    }
    return out;
  }

  // 中枢动力：质量、幅度、进入段/离开段的拉力/推力、相对前一中枢的扩幅/缩幅
  // 把每笔、每段的 MACD 同向柱面积预算好挂在 pw.area 上（原文 24 课的总量口径，
  // 不做任何自造归一化——原文比面积就是比总量）。
  // 中枢质量 M 与平均震荡烈度 I（用户 2026-11-18 口径）：
  //   H = ZG − ZD（中枢区间高度，不是波动 GG−DD）
  //   T = 中枢时段内「合并后 K 线」根数
  //   V̄ = 该时段的平均成交量（股/根）
  //   M = H · T · V̄  （等价于 H × 区间总成交量；量能是可选加权项，没量能时 H·T 只是几何面积）
  //   I = H / T       （平均每根 K 线的震荡高度，避免「宽幅短时」与「窄幅长时」被同一面积混同）
  // 未来函数红线：ZG/ZD 在成形那一刻（头三项重叠）就固定，本实现此后不再重算，所以按 z.ZG/z.ZD
  // 累加**中枢自身时段内**的量能是「形成期用当时已知边界」，不是用最终边界回算历史。
  // 若将来引入九段重算改 ZG/ZD，必须改成逐项累加（每加一项就用当时的边界），不能在这里一次性乘。
  function attachZsMass(zsArr, spanOf, mergedArr, barsArr) {
    const volAt = k => {
      const b = barsArr && barsArr[k];
      const v = b ? (Number.isFinite(+b.v) ? +b.v : 0) : 0;
      return v > 0 ? v : 0;
    };
    for (const z of zsArr) {
      if (z.idxStart == null || z.idxEnd == null) continue;
      const rg = spanOf(z);
      if (!rg) continue;
      const [sK, eK] = rg;
      if (!(eK >= sK) || sK < 0) continue;
      const T = eK - sK + 1;
      let volSum = 0;
      for (let k = sK; k <= eK; k++) volSum += volAt(k);
      const H = (Number.isFinite(+z.ZG) && Number.isFinite(+z.ZD)) ? Math.max(0, z.ZG - z.ZD) : 0;
      const V = T > 0 ? volSum / T : 0;
      z.mass = {
        H, T, sK, eK,
        vol: volSum,
        V,
        I: T > 0 ? H / T : 0,
        M: H * T * V,
        frozen: !!(z.endBy && z.endBy !== 'tail'),
        endBy: z.endBy || '',
      };
    }
    return zsArr;
  }

  function attachAreaPower(bis, segs, m, M) {
    if (!M || !M.length) return;
    // 区间必须与 biItems()/segItems() 完全相同：笔 = m[起笔.sb].s .. m[终笔.eb].s，
    // 段 = m[首笔.sb].s .. m[末笔.eb].s。否则「图上标的面积」与「背驰判定的面积比」
    // 会差一根合并K线，同一根笔出现两个数（第二轮实测：rArea 0.3157 vs 0.2963）。
    const span = (a, b) => (m[a] && m[b]) ? { sK: m[a].s, eK: m[b].s } : null;
    for (const b of bis) {
      const sp = span(b.s, b.e);
      if (!sp) continue;
      b.pw = b.pw || {};
      b.pw.area = macdPower({ sK: sp.sK, eK: sp.eK, dir: b.dir }, M);
      b.pw.areaN = sp.eK - sp.sK + 1;
    }
    for (const g of segs) {
      const b0 = bis[g.start], b1 = bis[g.end];
      if (!b0 || !b1) continue;
      const sp = span(b0.s, b1.e);
      if (!sp) continue;
      g.pw = g.pw || {};
      g.pw.area = macdPower({ sK: sp.sK, eK: sp.eK, dir: g.dir }, M);
      g.pw.areaN = sp.eK - sp.sK + 1;
    }
  }

  // 中枢动力：只留「离开段 ÷ 进入段」的 MACD 柱面积比（原文 24 课口径）。
  // 早先的 range（GG−DD）、rangeR（扩幅/缩幅）、拉力/推力都是自造口径，已整条删除。
  function attachZsPower(zs, items, m, bars, withK, M) {
    for (const z of zs) {
      const i0 = z.idxStart, i1 = z.idxEnd;
      const a = items[i0], b = items[i1];
      if (!a || !b || !a.pw || !b.pw) { z.pw = z.pw || null; continue; }
      z.pw = { n: Math.max(1, i1 - i0 + 1), sK: a.pw.sK, eK: b.pw.eK };
      const dep = items[i1 + 1];
      if (!dep || !dep.pw) { z.pw.out = null; continue; }
      let inn = null;
      for (let k = i0 - 1; k >= 0; k--) {
        if (items[k] && items[k].dir === dep.dir) { inn = items[k]; break; }
      }
      const a0 = inn && inn.pw && inn.pw.area != null ? inn.pw.area : 0;
      const a1 = dep.pw.area != null ? dep.pw.area : 0;
      z.pw.out = { area: a1, rArea: a0 > 0 ? a1 / a0 : null, dir: dep.dir };
    }
    return zs;
  }

  // 当前（进行中）笔/段的力度：从本笔（段）起点算到最新K线，并与上一同向走势比标度
  // 当前（进行中）笔/段的动力：只报 MACD 同向柱面积（已出现部分，带 ≈）。
  function livePower(r, s, isBi) {
    if (!s || !r.bars.length) return null;
    const m = r.merged;
    let startK = null, dir = s.dir;
    if (isBi) {
      startK = (s.anchorI != null && m[s.anchorI]) ? m[s.anchorI].s : null;
    } else {
      const b0 = r.segBis && r.segBis[s.startBi];
      startK = (b0 && m[b0.s]) ? m[b0.s].s : null;
    }
    if (startK == null || dir == null) return null;
    const eK = r.bars.length - 1;
    return {
      sK: startK, eK, dir,
      n: Math.max(1, eK - startK + 1),
      area: macdPower({ sK: startK, eK, dir }, r.macd || []),
    };
  }

  // 最新中枢还没走完「离开段」时（中枢一直延伸到末端），用当前进行中的笔/段充当离开段，
  // 与中枢之前的同向进入段比力度，给出实时的拉力/推力。
  // 中枢还没走完「离开段」时：用进行中的那一段充当离开段，与中枢之前的同向进入段比面积。
  function zsDepartNow(r, z, s, isBi) {
    if (!z || !z.pw || !s) return null;
    const items = isBi ? r.bis : r.segments;
    const m = r.merged;
    let startK = null;
    if (isBi) {
      if (s.anchorI != null && m[s.anchorI]) startK = m[s.anchorI].s;
    } else {
      const b0 = r.segBis && r.segBis[s.startBi];
      if (b0 && m[b0.s]) startK = m[b0.s].s;
    }
    if (startK == null || startK < z.pw.eK) return null;
    const px = r.bars[r.bars.length - 1].c;
    if (s.dir === 'up' ? px <= z.ZG : px >= z.ZD) return null;
    let inn = null;
    for (let j = items.length - 1; j >= 0; j--) {
      const x = items[j];
      if (x.dir !== s.dir || !x.pw) continue;
      if (x.pw.sK < z.pw.sK) { inn = x; break; }
    }
    if (!inn) return null;
    const lp = livePower(r, s, isBi);
    if (!lp) return null;
    const a0 = inn.pw.area != null ? inn.pw.area : 0;
    return { area: lp.area, rArea: a0 > 0 ? lp.area / a0 : null, dir: s.dir, live: true };
  }

  root.ChanCore = {
    CHAN_ALGO_VER,
    chanMerge,
    findFractals,
    biGapOk,
    buildBi,
    buildBiList,
    scanZs,
    zsWaveOf,
    zsBaseAt,
    zsExtendZs,
    zsMergeWithLast,
    zsNextStart,
    zsUpgradeAll,
    buildBiZs,
    featMerge,
    featOf,
    segFeatRaw,
    buildStdFeats,
    findSegEnd,
    normalizeSegments,
    oneStrokeSegOK,
    SEG_TAIL_WINDOW,
    buildSegments,
    confirmedSegmentPrefix,
    restoreSegmentHistory,
    judgeSegments,
    postProcessSegments,
    assertSegInvariants,
    fillSegGaps,
    withPendingTail,
    pendingSegment,
    buildSegZs,
    trendEnds,
    buildTrends,
    biItems,
    segItems,
    extLo,
    extHi,
    extLoK,
    extHiK,
    macdPower,
    macdPowerAvg,
    buildBS,
    computeSummary,
    biStateNow,
    currentSegDir,
    computeMacd,
    attachBiPower,
    attachSegPower,
    buildBeiPairs,
    attachZsMass,
    attachAreaPower,
    attachZsPower,
    livePower,
    zsDepartNow,
  };
})(typeof window !== 'undefined' ? window : this);
