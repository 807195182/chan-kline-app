"""阶段六基本面 × 技术面联动研究面板（只读引用 K 线/缠论，不覆盖任何缠论信号）。

时点铁律（§2.2.6、§6.2、§6.3）：
- 基本面侧共用 (as_of, mode) 统一时点闸门（由 score.compute_score 保证）；
- 技术面侧按 bar_end 严格截断，bar_end > as_of 的输入拒绝（400）；
- 联动仅为研究信息，不改变 /api/kline 与 chan.js 的任何输出与信号；
- 冲突或覆盖率不足时不生成一致性/背离结论，显式标「数据不足」/「数据存在差异」。
"""
import json
import os
import queue
import sys
import threading
import time

from . import score, timegate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAN_EVAL_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'chan_eval.js')
DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'link_rules.json')
LINK_RULE_VERSION = 'link-v1.0'
FORMULA_VERSION = 'link-calc-1.0'
SOURCE_ID = 'model:link'
TECH_TTL = 60.0
_TECH_CACHE = {}

NODE = os.environ.get('KLINE_NODE', 'node')


def config_path(path=None):
    return path or os.environ.get('FUND_LINK_RULES') or DEFAULT_CONFIG_PATH


def load_config(path=None):
    p = config_path(path)
    with open(p, encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or not cfg.get('rule_version'):
        raise ValueError('联动规则配置非法：需包含 rule_version')
    if not isinstance(cfg.get('technical'), dict) or not isinstance(cfg.get('agreement'), dict):
        raise ValueError('联动规则配置非法：需包含 technical 与 agreement 对象')
    return cfg


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float('inf'), float('-inf')) else None


def _round(v, n=4):
    return round(v, n) if isinstance(v, float) else v


def _ma(vals, n):
    if len(vals) < n:
        return None
    seg = vals[-n:]
    if any(v is None for v in seg):
        return None
    return sum(seg) / n


def _features(bars, cfg):
    """纯 Python 技术面特征（均只基于 bar_end 之前的 K 线）。"""
    closes = [_num(b.get('c')) for b in bars]
    highs = [_num(b.get('h')) for b in bars]
    lows = [_num(b.get('l')) for b in bars]
    vols = [_num(b.get('v')) for b in bars]
    n = len(bars)
    last = bars[-1]
    last_c = closes[-1]
    tc = cfg.get('technical') or {}

    def ret(k):
        if n <= k or last_c is None or closes[-1 - k] in (None, 0):
            return None
        return (last_c / closes[-1 - k] - 1.0) * 100.0

    ma = {k: _ma(closes, k) for k in (5, 20, 60, 120)}
    ma5, ma20, ma60 = ma[5], ma[20], ma[60]
    if ma5 is not None and ma20 is not None and ma60 is not None:
        align = 'bull' if ma5 > ma20 > ma60 else ('bear' if ma5 < ma20 < ma60 else 'mixed')
    else:
        align = None
    vs_ma60 = None if (last_c is None or ma60 is None) else ('above' if last_c > ma60 else 'below')
    win = bars[-250:] if n >= 250 else bars
    win_hi = max((_num(b.get('h')) or -1.0) for b in win)
    win_lo = min((_num(b.get('l')) or float('inf')) for b in win)
    span = win_hi - win_lo
    range_pos = ((last_c - win_lo) / span) if (last_c is not None and span > 0) else None
    v5 = _ma(vols[:-1], 5) if n > 1 else None
    vol_ratio = (vols[-1] / v5) if (vols[-1] is not None and v5 and v5 > 0) else None

    ret60 = ret(60)
    bull = float(tc.get('ret_60_bull') or 5.0)
    bear = float(tc.get('ret_60_bear') or -5.0)
    pos_bull = float(tc.get('range_pos_bull') or 0.6)
    pos_bear = float(tc.get('range_pos_bear') or 0.4)
    if align is None or ret60 is None or range_pos is None:
        trend = 'insufficient'
    elif align == 'bull' and ret60 >= bull:
        trend = 'up'
    elif align == 'bear' and ret60 <= bear:
        trend = 'down'
    elif vs_ma60 == 'above' and ret60 >= bull and range_pos >= pos_bull:
        trend = 'up'
    elif vs_ma60 == 'below' and ret60 <= bear and range_pos <= pos_bear:
        trend = 'down'
    elif align == 'mixed' and abs(ret60) < bull and pos_bear <= range_pos <= pos_bull:
        trend = 'sideways'
    else:
        trend = 'sideways'
    return {
        'last_bar_date': str(last.get('d') or ''), 'last_close': _round(last_c, 4),
        'bar_count': n, 'window_start': str(bars[0].get('d') or ''),
        'ret_20': _round(ret(20), 4), 'ret_60': _round(ret60, 4), 'ret_120': _round(ret(120), 4),
        'ma': {str(k): _round(v, 4) for k, v in ma.items()},
        'ma_alignment': align, 'price_vs_ma60': vs_ma60,
        'range_pos_250': _round(range_pos, 4), 'volume_ratio_5': _round(vol_ratio, 4),
        'trend': trend,
    }


def _chan_reference(bars, code, name, period, pname, fq, node_timeout=3.0):
    """只读调用 chan_eval.js 获取缠论结构摘要；失败降级不影响主响应。"""
    if not os.path.exists(CHAN_EVAL_JS) or len(bars) < 8:
        return {'available': False, 'reason': '缠论桥接脚本不可用或 K 线不足', 'quality': 'missing'}
    payload = {'code': code, 'name': name, 'period': str(period), 'pname': pname,
               'tier': 'plain', 'bars': bars, 'dayBars': []}
    try:
        import subprocess
        r = subprocess.run([NODE, CHAN_EVAL_JS], input=json.dumps(payload, ensure_ascii=False),
                           capture_output=True, text=True, encoding='utf-8',
                           timeout=max(0.1, float(node_timeout)), cwd=ROOT)
        if r.returncode:
            return {'available': False, 'reason': 'node 退出 %s' % r.returncode, 'quality': 'missing'}
        j = json.loads(r.stdout or '{}')
        if not j.get('ok'):
            return {'available': False, 'reason': str(j.get('error') or '缠论计算失败')[:200], 'quality': 'missing'}
        chan, log = j.get('chan') or {}, j.get('log') or {}
        seg_zs = (log.get('levels') or {}).get('seg', {}).get('lastZs')
        bi_zs = (log.get('levels') or {}).get('bi', {}).get('lastZs')
        return {
            'available': True, 'quality': 'ok', 'disclosure_status': '已披露数据',
            'algoVersion': str(j.get('algoVersion') or ''),
            'source': '只读复用 chan.js（fundamentals/chan_eval.js）',
            'bar_end': str(bars[-1].get('d') or ''),
            'seg_zs_last': {'ZD': seg_zs.get('ZD'), 'ZG': seg_zs.get('ZG')} if seg_zs else None,
            'bi_zs_last': {'ZD': bi_zs.get('ZD'), 'ZG': bi_zs.get('ZG')} if bi_zs else None,
            'seg_dir': (log.get('levels') or {}).get('seg', {}).get('dir'),
            'bi_state91': (log.get('levels') or {}).get('bi', {}).get('state91'),
            'recent_bi_bs': (log.get('levels') or {}).get('bi', {}).get('lastBs', [])[-3:],
            'recent_seg_bs': (log.get('levels') or {}).get('seg', {}).get('lastBs', [])[-3:],
            'counts': log.get('counts'),
            'six_questions': log.get('sixQuestions') or [],
            'research_only': True, 'does_not_override_chan_signals': True,
        }
    except Exception as e:
        return {'available': False, 'reason': str(e)[:200], 'quality': 'missing',
                'disclosure_status': '数据暂不可获取'}


def _server_module():
    running = sys.modules.get('server')
    if running is not None:
        return running
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    import server as sk
    return sk


def technical_snapshot(code, period, fq, bar_end, market='1', use_chan=True, force=False):
    """只读复用 server.get_kline，按 bar_end 截断并计算技术特征与缠论只读摘要。

    P1-8：取数与 node 各受总时限约束（link_rules.technical.total_time_limit_s /
    chan_node_timeout_s）；超时返回「技术面数据暂不可获取」，主线程不被无限占用，
    超时结果不写入缓存（不长时间缓存失败态）。
    """
    key = (code, str(market), str(period), str(fq), bar_end, bool(use_chan))
    now = time.time()
    if not force:
        hit = _TECH_CACHE.get(key)
        if hit and now - hit[0] < TECH_TTL:
            return hit[1]
    cfg = load_config()
    tc = cfg.get('technical') or {}
    total_limit = _num(tc.get('total_time_limit_s')) or 8.0
    node_limit = min(_num(tc.get('chan_node_timeout_s')) or 3.0, total_limit)
    deadline = time.monotonic() + float(total_limit)
    timed_out = False
    try:
        sk = _server_module()
        # K 线取数放后台线程并受总时限约束：超时立即返回，不无限占用请求线程
        q = queue.Queue(maxsize=1)

        def _fetch():
            try:
                q.put(sk.get_kline(code, int(market), str(period), 'auto', int(fq)))
            except Exception as e:  # noqa: BLE001 - 取数异常统一降级
                q.put(e)

        t = threading.Thread(target=_fetch, daemon=True)
        t.start()
        try:
            got = q.get(timeout=max(0.1, deadline - time.monotonic()))
        except queue.Empty:
            timed_out = True
            raise ValueError('技术面数据暂不可获取：K 线取数超过总时限 %.1fs' % float(total_limit))
        if isinstance(got, Exception):
            raise got
        bars, name, source = got
        if not bars:
            raise ValueError(source or '取不到 K 线')
        # 严格按 bar_end 截断（含当日）；bar_end 之后的 K 线绝不参与
        bars = [b for b in bars if str(b.get('d') or '')[:10] <= bar_end]
        if len(bars) < 20:
            raise ValueError('截至 bar_end 的 K 线不足 20 根（%d）' % len(bars))
        pname = sk.HIST_PERIOD_NAME.get(str(period), str(period))
        out = {
            'available': True, 'quality': 'ok', 'disclosure_status': '已披露数据',
            'source': source, 'source_api': '/api/kline (server.get_kline 只读复用)',
            'code': code, 'market': str(market), 'period': str(period), 'fq': str(fq),
            'fq_note': ('前复权仅为历史展示口径，不代表当时成交价；当 fq=1 时须以复权数据说明，不得解读为当时价'
                        if str(fq) == '1' else '不复权数据为本段可见的原始日线口径'),
            'pname': pname, 'bar_end': bar_end, 'actual_last_bar': str(bars[-1].get('d') or ''),
            'truncated_to_bar_end': True, 'bars_digest': timegate.config_digest(bars),
            'features': _features(bars, cfg),
            'chan_reference': _chan_reference(bars, code, name, period, pname, fq,
                                              node_timeout=min(float(node_limit),
                                                               max(0.1, deadline - time.monotonic())))
                              if use_chan else {'available': False, 'reason': '调用方未启用缠论只读摘要'},
            'research_only': True, 'does_not_override_chan_signals': True,
        }
    except Exception as e:
        out = {
            'available': False, 'quality': 'missing', 'disclosure_status': '数据暂不可获取',
            'bar_end': bar_end, 'error': str(e)[:200],
            'research_only': True, 'does_not_override_chan_signals': True,
        }
    if not timed_out:
        if len(_TECH_CACHE) > 64:
            _TECH_CACHE.clear()
        _TECH_CACHE[key] = (now, out)
    return out


def _fundamental_stance(sres, cfg):
    """仅用通过评分门禁的原始指标判定基本面方向；未通过则 insufficient。"""
    if not sres or sres.get('total_score_status') != 'scored':
        return {'stance': 'insufficient', 'reason': sres.get('total_score_status') or '基本面不可用',
                'evidence': {}}
    fc = cfg.get('fundamental') or {}
    ind = sres.get('raw_indicators') or {}
    scored = {k: v for k, v in ind.items() if v.get('status') == 'scored'}

    def norm(key):
        r = scored.get(key)
        return r.get('normalized_score') if r else None

    def raw(key):
        r = scored.get(key)
        return r.get('value') if r else None

    roe_n = norm('roe') if 'roe' in scored else norm('roa')
    margin_n = norm('net_margin') if 'net_margin' in scored else norm('gross_margin')
    growth_n = norm('revenue_yoy') if 'revenue_yoy' in scored else None
    profit_g_n = norm('parent_net_profit_yoy') if 'parent_net_profit_yoy' in scored else norm('net_profit_yoy')
    cash_n = norm('ocf_to_net_profit') if 'ocf_to_net_profit' in scored else norm('ocf_to_revenue')
    debt = raw('debt_ratio')
    bull, bear = float(fc.get('profit_bull') or 0.6), float(fc.get('profit_bear') or 0.35)
    gbull, gbear = float(fc.get('growth_bull') or 0.6), float(fc.get('growth_bear') or 0.35)
    cbull, cbear = float(fc.get('cash_bull') or 0.6), float(fc.get('cash_bear') or 0.3)
    lsafe, lrisk = float(fc.get('leverage_safe') or 45.0), float(fc.get('leverage_risk') or 65.0)
    pos = neg = 0
    reasons = []
    if roe_n is not None:
        pos += int(roe_n >= bull); neg += int(roe_n <= bear)
        reasons.append('资本回报归一分 %s' % roe_n)
    if margin_n is not None:
        pos += int(margin_n >= bull); neg += int(margin_n <= bear)
        reasons.append('利润率归一分 %s' % margin_n)
    if growth_n is not None:
        pos += int(growth_n >= gbull); neg += int(growth_n <= gbear)
        reasons.append('营收增长归一分 %s' % growth_n)
    if profit_g_n is not None:
        pos += int(profit_g_n >= gbull); neg += int(profit_g_n <= gbear)
        reasons.append('利润增长归一分 %s' % profit_g_n)
    if cash_n is not None:
        pos += int(cash_n >= cbull); neg += int(cash_n <= cbear)
        reasons.append('现金转换归一分 %s' % cash_n)
    if debt is not None:
        pos += int(debt <= lsafe); neg += int(debt >= lrisk)
        reasons.append('资产负债率 %s' % debt)
    if pos == 0 and neg == 0:
        stance = 'insufficient'
    elif pos >= 2 and pos > neg:
        stance = 'positive'
    elif neg >= 2 and neg > pos:
        stance = 'negative'
    else:
        stance = 'neutral'
    return {'stance': stance, 'reason': '；'.join(reasons) or '可用信号不足',
            'evidence': {'roe_norm': roe_n, 'margin_norm': margin_n, 'revenue_yoy_norm': growth_n,
                         'profit_growth_norm': profit_g_n, 'cash_norm': cash_n, 'debt_ratio': debt,
                         'total_score': sres.get('total_score'),
                         'risk_deduction': sres.get('risk_deduction', {}).get('applied')}}


def build_link(conn, code, as_of, mode, period, fq, bar_end, market='1',
               use_chan=True, config=None, score_result=None):
    """构造联动研究面板；基本面与技术面时点均严格受控。

    P1-8：score_result 已给定时 conn 可为 None（调用方先算完基本面并关闭连接，再取 K 线）。
    """
    if bar_end > as_of:
        raise ValueError('bar_end 不能晚于 as_of')
    cfg = config or load_config()
    sres = score_result or score.compute_score(conn, code, as_of, mode)
    tech = technical_snapshot(code, period, fq, bar_end, market=market, use_chan=use_chan)
    fst = _fundamental_stance(sres, cfg)
    trend = (tech.get('features') or {}).get('trend') if tech.get('available') else None
    conflict = (sres.get('data_quality') or {}).get('quality') == 'conflict'

    if conflict:
        agreement = {'status': 'insufficient', 'label': '数据存在差异，不生成一致性结论',
                     'reason': '基本面存在未决多源冲突（§5.2.1）；冲突字段已排除，不静默选边'}
    elif fst['stance'] == 'insufficient' or trend in (None, 'insufficient'):
        agreement = {'status': 'insufficient', 'label': '数据不足，不生成一致性结论',
                     'reason': ('基本面：%s；技术面：%s'
                                % (fst['reason'], (tech.get('error') or trend or '不可判定')))}
    else:
        rule = (cfg.get('agreement') or {}).get('%s+%s' % (fst['stance'], trend)) or {
            'status': 'mixed', 'label': '未覆盖组合', 'note': '规则未定义该组合，保守标 mixed'}
        agreement = dict(rule)
    agreement.update({
        'fundamental_stance': fst['stance'], 'technical_trend': trend,
        'research_only': True, 'does_not_override_chan_signals': True,
        'note': (agreement.get('note') + '；' if agreement.get('note') else '')
                + '联动结果仅为研究信息，不自动覆盖或改变任何缠论信号',
    })

    quality = 'conflict' if conflict else (
        'partial' if (not tech.get('available') or agreement['status'] == 'insufficient'
                      or sres.get('warnings')) else 'ok')
    if not tech.get('available'):
        disclosure = '数据暂不可获取'
    elif agreement['status'] == 'insufficient':
        disclosure = '数据不足'
    elif conflict:
        disclosure = '数据存在差异'
    else:
        disclosure = '已披露数据'
    warnings = list(sres.get('warnings') or [])
    if not tech.get('available'):
        warnings.append('技术面数据暂不可获取：%s' % tech.get('error'))
    if tech.get('available') and tech.get('actual_last_bar') != bar_end:
        warnings.append('bar_end=%s 当日无 K 线，实际最后参与计算的 K 线为 %s（未越界）'
                        % (bar_end, tech['actual_last_bar']))
    return {
        'is_model': False, 'disclosure_status': disclosure,
        'rule_version': cfg['rule_version'], 'formula_version': FORMULA_VERSION,
        'score_rule_version': sres.get('rule_version'),
        'coverage_rule_version': sres.get('coverage_rule_version'),
        'as_of': as_of, 'bar_end': bar_end, 'query_mode': mode,
        'market': str(market), 'period': str(period), 'fq': str(fq),
        'fundamental': {
            'total_score': sres.get('total_score'), 'total_score_status': sres.get('total_score_status'),
            'stance': fst, 'data_coverage': sres.get('data_coverage'),
            'risk_deduction': sres.get('risk_deduction'),
            'raw_indicators': sres.get('raw_indicators'),
            'module_scores': sres.get('module_scores'),
        },
        'technical': tech,
        'agreement': agreement,
        'data_quality': {'quality': quality, 'disclosure_status': disclosure,
                         'query_mode': mode, 'as_of': as_of, 'bar_end': bar_end, 'warnings': warnings},
        'warnings': warnings,
    }
