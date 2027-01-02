"""阶段五：三情景盈利预测与估值引擎（严格遵循设计 §5.3 详细计算定义）。

约束：
- 所有基期事实通过 fundamentals.timegate 双模式取数，禁止自行拼 Date 过滤；
- 全部参数按 code 独立配置（valuation_params.json），未配置 code 不借用其他标的参数；
- OperatingTax_t 以 EBIT 计，FCFF 不扣利息，利息税盾仅在 FCFE 路径体现；
- 亏损年度 OperatingTax_t = 0、InterestTaxShield_t = 0；NOL 受结转年限与年度抵扣上限约束；
- 硬约束 g < WACC；输出三情景区间（非单一点目标价）、WACC×g 敏感性、FCFE 交叉校验、
  模型适用性/局限性与完整参数来源留痕；全部结果标「模型预测」。
- 本模块导入零副作用；DB 写入仅经 CLI 调用 persist()，HTTP 端点只读。
"""
import argparse
import json
import os
import sqlite3
from datetime import date, datetime

from . import store, timegate

FORMULA_VERSION = '1.0'
SCENARIOS = ('optimistic', 'base', 'conservative')
MODELS = ('dcf', 'pe', 'pb', 'ev_ebitda')
SOURCE_ID = 'model:valuation-1.0'


class ValuationError(Exception):
    """可预期的模型输入/适用性拒绝，带结构化原因。"""

    def __init__(self, message, status='missing', applicability=None):
        super(ValuationError, self).__init__(message)
        self.status = status
        self.applicability = applicability


def config_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'valuation_params.json')


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float('inf'), float('-inf')) else None


def _first_num(items, keys):
    for k in keys or ():
        v = _num((items or {}).get(k))
        if v is not None:
            return v
    return None


def _sum_num(items, keys):
    values = [_num((items or {}).get(k)) for k in keys or ()]
    nums = [v for v in values if v is not None]
    return sum(nums) if nums else None


def load_config(path=None):
    with open(path or config_path(), 'r', encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or not isinstance(cfg.get('param_sets'), list):
        raise ValueError('估值参数配置非法：需包含 param_sets 列表')
    for p in cfg['param_sets']:
        if not isinstance(p, dict):
            raise ValueError('估值参数配置非法：param_set 必须为对象')
        required = ('code', 'param_set_version', 'model_version', 'effective_from',
                    'updated_at', 'based_on_periods', 'base_items', 'tax',
                    'terminal', 'scenarios')
        missing = [k for k in required if k not in p]
        if missing:
            raise ValueError('估值参数配置非法：缺少 %s' % ', '.join(missing))
    return cfg


def _date10(v):
    s = str(v or '')[:10]
    try:
        date.fromisoformat(s)
        return s
    except ValueError:
        return ''


def _market_price(conn, as_of, params):
    """校验市价时效：不得晚于 as_of，不得超过配置时效天数；失效返回 (None, None, reason)。"""
    m = params.get('market') or {}
    price = _num(m.get('price_cny'))
    pdate = _date10(m.get('price_as_of'))
    max_age = _num(m.get('max_price_age_days'))
    max_age = int(max_age) if max_age is not None else 30
    if price is None or price <= 0 or not pdate:
        return None, None, '未配置 as_of 收盘价'
    if pdate > as_of:
        return None, None, '市价日期 %s 晚于 as_of %s，不得使用' % (pdate, as_of)
    try:
        age = (date.fromisoformat(as_of) - date.fromisoformat(pdate)).days
    except ValueError:
        return None, None, 'as_of 日期非法'
    if age > max_age:
        return None, None, '市价距今 %d 天超过时效上限 %d 天' % (age, max_age)
    return price, pdate, None


def _periods_visible(conn, code, as_of, mode, periods):
    """按同一 (as_of, mode) 时点闸门检查参数集引用的全部报告期是否可见且无未决冲突。"""
    if conn is None or not periods:
        return True
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    by_period = {}
    for sel in sels:
        p = sel.get('period_key')
        if p:
            by_period.setdefault(p, []).append(sel)
    for p in periods:
        groups = by_period.get(p) or []
        if not groups or any(s.get('status') == 'conflict' or not s.get('chosen') for s in groups):
            return False
    return True


def load_params(code, as_of, param_set_version=None, path=None, conn=None, mode='public_information'):
    """取该 as_of 时点已形成的按 code 独立参数集；无配置/未形成/引用财报不可见返回 None（绝不借用他股）。"""
    cfg = load_config(path)
    candidates = []
    for p in cfg.get('param_sets') or ():
        if p.get('code') != code:
            continue
        if param_set_version and p.get('param_set_version') != param_set_version:
            continue
        eff = p.get('effective_from') or ''
        upd = p.get('updated_at') or ''
        if eff > as_of or upd > as_of:
            continue
        if not _periods_visible(conn, code, as_of, mode, p.get('based_on_periods') or ()):
            continue
        candidates.append(p)
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.get('effective_from') or '', p.get('updated_at') or '',
                                   p.get('param_set_version') or ''), reverse=True)
    return candidates[0]


def _items(sel):
    raw = (sel.get('chosen') or {}).get('items_json')
    if not raw:
        return {}
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


def _ref_of(sel, dataset):
    row = sel.get('chosen') or {}
    adopted = sel.get('adopted') or {}
    return {
        'dataset': dataset,
        'period_key': sel.get('period_key'),
        'source_id': row.get('source_id'),
        'raw_ref': row.get('raw_ref'),
        'adopted_id': adopted.get('adopted_id') or row.get('adopted_id'),
        'announce_date': row.get('announce_date'),
        'update_date': row.get('update_date'),
        'fetched_at': row.get('fetched_at'),
        'status': sel.get('status'),
        'restated_after_as_of': bool(sel.get('restated_after_as_of')),
    }


def load_base(conn, code, as_of, mode, params):
    """经统一时点闸门取基期三表与总股本；冲突/重述/缺失均显式拒绝，不静默选边。"""
    bi = params['base_items']
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    profs = timegate.select_many(conn, 'company_profiles', code, as_of, mode)

    by_period = {}
    for sel in sels:
        p = sel.get('period_key')
        st = (sel.get('group') or {}).get('statement_type')
        if p and st and sel.get('chosen'):
            by_period.setdefault(p, {})[st] = sel

    annual = sorted((p for p, d in by_period.items()
                     if p.endswith('-12-31') and all(s in d for s in ('income', 'balance', 'cashflow'))),
                    reverse=True)
    if not annual:
        raise ValuationError('截至 as_of 无完整的年度三表基期，无法进行盈利预测与估值')
    period = annual[0]
    trio = by_period[period]
    for st in ('income', 'balance', 'cashflow'):
        s = trio[st]
        if s.get('status') == 'conflict' or not s.get('chosen'):
            raise ValuationError('基期 %s %s 存在未决冲突或不可见，拒绝输出预测/估值' % (period, st),
                                 status='conflict')
    warnings = []
    for st in ('income', 'balance', 'cashflow'):
        if trio[st].get('restated_after_as_of'):
            warnings.append('基期 %s %s 含更新日晚于 as_of 的重述版本，结果可能包含后续重述' % (period, st))

    inc, bal, cf = (_items(trio[s]) for s in ('income', 'balance', 'cashflow'))
    # 桥接科目取 as_of 时最新可见资产负债表（预测基期仍为最新年报）
    bs_sels = sorted([s for s in sels if (s.get('group') or {}).get('statement_type') == 'balance'
                      and s.get('chosen') and s.get('status') != 'conflict'],
                     key=lambda s: str(s.get('period_key') or ''), reverse=True)
    bs_latest = bs_sels[0] if bs_sels else trio['balance']
    bal_bridge = _items(bs_latest)
    bs_period = bs_latest.get('period_key')
    bs_announce = (bs_latest.get('chosen') or {}).get('announce_date')
    if bs_latest.get('restated_after_as_of'):
        warnings.append('桥接资产负债表 %s 含更新日晚于 as_of 的重述版本' % bs_period)
    revenue = _first_num(inc, bi['revenue'])
    pbt = _first_num(inc, bi['profit_before_tax'])
    interest = _first_num(inc, bi['interest'])
    if interest is None:
        interest = _first_num(cf, bi['interest'])
    net_profit = _first_num(inc, bi['net_profit'])
    parent_net_profit = _first_num(inc, bi['parent_net_profit'])
    ocf = _first_num(cf, bi['ocf'])
    capex = _first_num(cf, bi['capex'])
    da = _sum_num(cf, bi['da'])
    cash = _first_num(bal_bridge, bi['cash'])
    liquid = _sum_num(bal_bridge, bi.get('liquid_trading_assets') or ()) or 0.0
    debt = _sum_num(bal_bridge, bi['interest_bearing_debt'])
    minority = _first_num(bal_bridge, bi['minority_equity'])
    preferred = _sum_num(bal_bridge, bi.get('preferred_stock') or ())
    non_op = _sum_num(bal_bridge, bi.get('non_operating_assets') or ())
    tca = _first_num(bal, bi['total_current_assets'])
    tcl = _first_num(bal, bi['total_current_liab'])
    nwc_assets_excl = _sum_num(bal, bi.get('nwc_exclude_assets') or ()) or 0.0
    nwc_liab_excl = _sum_num(bal, bi.get('nwc_exclude_liab') or ()) or 0.0
    nwc = None
    if tca is not None and tcl is not None:
        nwc = (tca - nwc_assets_excl) - (tcl - nwc_liab_excl)
    equity_book = _first_num(bal_bridge, ['TOTAL_PARENT_EQUITY'])
    if equity_book is None:
        te = _first_num(bal_bridge, ['TOTAL_EQUITY'])
        equity_book = (te - (minority or 0.0)) if te is not None else None

    required = {'revenue': revenue, 'pbt': pbt, 'interest': interest, 'da': da,
                'capex': capex, 'cash': cash, 'debt': debt, 'equity_book': equity_book}
    missing = sorted(k for k, v in required.items() if v is None)
    if missing:
        raise ValuationError('基期 %s 缺少必要科目：%s' % (period, ', '.join(missing)))

    ebit_source = 'TOTAL_PROFIT + INTEREST_EXPENSE' if 'INTEREST_EXPENSE' in inc else 'TOTAL_PROFIT + FINANCE_EXPENSE'
    ebit = pbt + interest
    ebitda = ebit + (da or 0.0)
    net_debt = debt - cash - liquid

    # 总股本时点：优先 company_profiles.share_total，其次资产负债表 SHARE_CAPITAL / 面值（A+H 合计）
    share_total = None
    share_source = None
    share_announce = None
    share_ref = None
    for prof in profs:
        if prof.get('status') == 'conflict':
            raise ValuationError('总股本口径存在未决冲突，拒绝给出每股估值区间', status='conflict')
        row = prof.get('chosen') or {}
        v = _num(row.get('share_total'))
        if v and v > 0:
            share_total = v
            share_source = 'company_profiles.share_total'
            share_announce = row.get('announce_date')
            share_ref = _ref_of(prof, 'company_profiles')
            break
    if share_total is None:
        sc = _first_num(bal_bridge, bi['share_capital'])
        par = _num(bi.get('share_par_value')) or 1.0
        if sc and par > 0:
            share_total = sc / par
            share_source = 'balance:%s / par_value(%s)，A+H 合计总股本' % (
                ','.join(bi['share_capital']), par)
            share_announce = bs_announce
            share_ref = _ref_of(bs_latest, 'financial_reports:balance')
    if not share_total or share_total <= 0:
        raise ValuationError('as_of 时点无可用总股本口径，无法计算每股价值')

    parent_ratio = None
    if net_profit and parent_net_profit is not None and net_profit > 0:
        parent_ratio = min(1.0, max(0.0, parent_net_profit / net_profit))
    if parent_ratio is None:
        warnings.append('基期归母净利润占比不可得，预测 EPS 按合并口径近似，未拆分少数股东损益')

    try:
        stub_years = max(0.0, (date.fromisoformat(as_of) - date.fromisoformat(period)).days / 365.25)
    except ValueError:
        stub_years = 0.0
    refs = [_ref_of(trio[s], 'financial_reports:%s' % s) for s in ('income', 'balance', 'cashflow')]
    bs_ref = _ref_of(bs_latest, 'financial_reports:balance')
    if bs_ref not in refs:
        refs.append(bs_ref)
    if share_ref and share_ref not in refs:
        refs.append(share_ref)
    raw_ids = [r['raw_ref'] for r in refs if r.get('raw_ref')]
    adopted_ids = [r['adopted_id'] for r in refs if r.get('adopted_id')]
    return {
        'period': period, 'balance_period': bs_period, 'balance_announce_date': bs_announce,
        'stub_years': stub_years,
        'revenue': revenue, 'ebit': ebit, 'ebit_source': ebit_source, 'ebitda': ebitda,
        'interest': interest, 'net_profit': net_profit, 'parent_net_profit': parent_net_profit,
        'parent_ratio': parent_ratio, 'income_tax_actual': _first_num(inc, bi['income_tax']),
        'ocf': ocf, 'capex': capex, 'da': da, 'cash': cash, 'liquid_trading_assets': liquid or 0.0,
        'debt': debt, 'net_debt': net_debt, 'minority_equity': minority or 0.0,
        'preferred_stock': preferred or 0.0, 'non_operating_assets': non_op or 0.0,
        'nwc': nwc, 'nwc_ratio_base': (nwc / revenue) if (nwc is not None and revenue) else None,
        'equity_book': equity_book, 'share_total': share_total,
        'share_source': share_source, 'share_announce_date': share_announce,
        'items': {'income': inc, 'balance': bal, 'cashflow': cf},
        'refs': refs, 'raw_ids': raw_ids, 'adopted_ids': adopted_ids, 'warnings': warnings,
    }


def discount_rates(base, params, as_of=None):
    """WACC（FCFF）与 Ke（FCFE）；优先市值权重，过期/晚于 as_of 或缺市值时显式标注账面权重偏差。"""
    w = params['wacc']
    t = params['tax']['tax_rate']
    ke = w['rf'] + w['beta'] * w['erp'] + w['specific_risk_premium']
    kd_after = w['kd'] * (1.0 - t)
    if as_of:
        price, price_as_of, _reason = _market_price(None, as_of, params)
    else:
        price = _num((params.get('market') or {}).get('price_cny'))
        price_as_of = _date10((params.get('market') or {}).get('price_as_of')) if price else ''
    e_mkt = price * base['share_total'] if price and price_as_of else None
    if e_mkt is not None and e_mkt > 0:
        E, D = e_mkt, base['debt']
        weight_basis = 'market'
        deviation_note = None
    else:
        E, D = base['equity_book'], base['debt']
        weight_basis = 'book'
        deviation_note = w.get('weight_source') or '市值对照缺失，按账面权重估算，与市值权重存在偏差'
    total = E + D
    if total <= 0:
        raise ValuationError('权益与有息负债合计 <= 0，无法计算 WACC')
    we, wd = E / total, D / total
    wacc = we * ke + wd * kd_after
    return {
        'ke': ke, 'kd': w['kd'], 'kd_after_tax': kd_after, 'wacc': wacc,
        'weight_e': we, 'weight_d': wd, 'weight_basis': weight_basis,
        'weight_deviation_note': deviation_note,
        'equity_value_weight': E, 'debt_value_weight': D,
        'market_cap_reference': e_mkt,
        'tax_rate': t,
        'rf': w['rf'], 'erp': w['erp'], 'beta': w['beta'],
        'specific_risk_premium': w['specific_risk_premium'],
        'param_source': 'valuation_params.json:%s' % params['param_set_version'],
    }


def _scenario_array(sc, key, n):
    arr = sc.get(key) or []
    if len(arr) < n:
        raise ValuationError('情景参数 %s 不足 %d 年（实际 %d 年）' % (key, n, len(arr)), status='error')
    return arr[:n]


def forecast_scenario(base, params, scenario, years=None):
    """按 §5.3 第 2/3 条逐年预测；返回 {yearly, assumption, nol_policy}。"""
    if scenario not in SCENARIOS:
        raise ValuationError('未知情景：%s' % scenario, status='error')
    sc = params['scenarios'][scenario]
    n = int(years or params.get('forecast_years') or 5)
    if n not in (3, 5, 10):
        raise ValuationError('预测期 N 仅支持 3/5/10 年', status='error')
    t = params['tax']
    tax_rate = _num(t['tax_rate'])
    cap_ratio = _num(t['nol_utilization_cap_ratio'])
    if tax_rate is None or cap_ratio is None:
        raise ValuationError('税率/NOL 抵扣上限参数缺失', status='error')
    g_arr = _scenario_array(sc, 'g_rev', n)
    m_arr = _scenario_array(sc, 'ebit_margin', n)
    da_arr = _scenario_array(sc, 'da_ratio', n)
    cx_arr = _scenario_array(sc, 'capex_ratio', n)
    nwc_arr = _scenario_array(sc, 'nwc_ratio', n)
    int_arr = _scenario_array(sc, 'interest', n)
    nd_arr = _scenario_array(sc, 'net_new_debt', n)
    pd_arr = _scenario_array(sc, 'preferred_dividend', n)
    carry_years = int(t['nol_carryforward_years'])
    base_year = int(base['period'][:4])
    prev_rev = base['revenue']
    prev_nwc = base['nwc'] if base['nwc'] is not None else (nwc_arr[0] * base['revenue'])
    nol_lots = []  # [{'year': y, 'amount': a}]；超过法定结转年限即失效
    rows = []
    for i in range(1, n + 1):
        year = base_year + i
        nol_lots = [lot for lot in nol_lots if year - lot['year'] <= carry_years]
        nol_open = sum(lot['amount'] for lot in nol_lots)
        rev = prev_rev * (1.0 + _num(g_arr[i - 1]))
        ebit = rev * _num(m_arr[i - 1])
        nol_used = min(nol_open, max(0.0, ebit) * cap_ratio)
        taxable = ebit - nol_used
        op_tax = max(0.0, taxable) * tax_rate if taxable > 0 else 0.0
        if nol_used > 0:
            remain = nol_used
            new_lots = []
            for lot in nol_lots:
                take = min(remain, lot['amount'])
                new_lots.append({'year': lot['year'], 'amount': lot['amount'] - take})
                remain -= take
            nol_lots = [x for x in new_lots if x['amount'] > 1e-9]
        if taxable <= 0:
            nol_lots.append({'year': year, 'amount': -taxable})
        nol_close = sum(lot['amount'] for lot in nol_lots)
        nopat = ebit - op_tax
        da = rev * _num(da_arr[i - 1])
        capex = rev * _num(cx_arr[i - 1])
        nwc = rev * _num(nwc_arr[i - 1])
        d_nwc = nwc - prev_nwc
        fcff = nopat + da - capex - d_nwc
        interest = max(0.0, _num(int_arr[i - 1]) or 0.0)
        shield = min(interest * tax_rate, op_tax) if taxable > 0 else 0.0
        net_new_debt = _num(nd_arr[i - 1])
        pref_div = _num(pd_arr[i - 1])
        fcfe = fcff - interest + shield + net_new_debt - pref_div
        net_profit = ebit - interest - op_tax + shield
        eps = (net_profit * (base['parent_ratio'] if base['parent_ratio'] is not None else 1.0)
               / base['share_total'])
        rows.append({
            'forecast_year': year, 't': i,
            'revenue': rev, 'g_rev': _num(g_arr[i - 1]), 'ebit': ebit, 'ebit_margin': _num(m_arr[i - 1]),
            'nol_open': nol_open, 'nol_used': nol_used, 'nol_close': nol_close,
            'operating_tax': op_tax, 'nopat': nopat,
            'da': da, 'capex': capex, 'nwc': nwc, 'delta_nwc': d_nwc,
            'fcff': fcff, 'interest': interest, 'interest_tax_shield': shield,
            'net_new_debt': net_new_debt, 'preferred_dividend': pref_div, 'fcfe': fcfe,
            'ebitda': ebit + da, 'net_profit': net_profit, 'eps': eps,
            'ocf_model': nopat + da - d_nwc, 'fcf_model': fcff,
        })
        prev_rev, prev_nwc = rev, nwc
    return {
        'scenario': scenario, 'scenario_label': sc.get('label') or scenario,
        'calc_basis': sc.get('basis'), 'years': n,
        'yearly': rows,
        'is_model': True, 'disclosure_status': '模型预测',
    }


def dcf_scenario(base, params, rates, scenario, years=None, wacc=None, g=None):
    """按 §5.3 第 3-7 条计算单情景 DCF；g < WACC 为硬约束。"""
    fc = forecast_scenario(base, params, scenario, years=years)
    term = params['terminal']
    w = _num(wacc) if wacc is not None else rates['wacc']
    gg = _num(g) if g is not None else _num(term['g'])
    if w is None or gg is None or w <= 0:
        raise ValuationError('折现率或永续增长率非法', status='error')
    if gg >= w:
        return {'valid': False, 'reason': 'g >= WACC，拒绝计算并标模型不适用',
                'wacc': w, 'g': gg, 'scenario': scenario, 'forecast': fc}
    n = len(fc['yearly'])
    timing = params.get('discount_timing') or 'end_of_period'
    if timing not in ('end_of_period', 'mid_period'):
        raise ValuationError('折现时点约定非法：%s' % timing, status='error')
    stub = float(base.get('stub_years') or 0.0)
    exponent = lambda i: ((i - 0.5) if timing == 'mid_period' else float(i)) + stub
    pv_fcff = sum(r['fcff'] / ((1.0 + w) ** exponent(r['t'])) for r in fc['yearly'])
    # 终值年正常化：CapEx >= D&A，ΔNWC 与 g 一致
    last = fc['yearly'][-1]
    da_norm = last['da']
    capex_norm = max(last['capex'], da_norm)
    dnwc_norm = last['nwc'] * gg
    before_fcff = last['fcff'] * (1.0 + gg)
    after_fcff = last['nopat'] * (1.0 + gg) + da_norm - capex_norm - dnwc_norm
    normalize = bool(term.get('normalize_terminal_fcff', True))
    fcff_n1 = after_fcff if normalize else before_fcff
    term_norm = {
        'enabled': normalize, 'before_fcff': before_fcff, 'after_fcff': after_fcff,
        'diff': after_fcff - before_fcff, 'g': gg,
        'da_normalized': da_norm, 'capex_before': last['capex'], 'capex_normalized': capex_norm,
        'delta_nwc_before': last['delta_nwc'], 'delta_nwc_normalized': dnwc_norm,
        'nwc_last': last['nwc'],
        'note': '终值年正常化：CapEx 不低于 D&A，ΔNWC 与永续增长率 g 一致，列示正常化前后差异',
    }
    tv = fcff_n1 / (w - gg)
    pv_tv = tv / ((1.0 + w) ** exponent(n))
    ev = pv_fcff + pv_tv
    equity = ev - base['net_debt'] - base['minority_equity'] - base['preferred_stock'] + base['non_operating_assets']
    per_share = equity / base['share_total']

    # 退出倍数法交叉校验
    exit_mult = _num(term.get('exit_multiple_ev_ebitda'))
    exit_tv = (fc['yearly'][-1]['ebitda'] * exit_mult) if exit_mult else None
    ev_exit = (pv_fcff + exit_tv / ((1.0 + w) ** exponent(n))) if exit_tv is not None else None

    # FCFE 路径交叉校验：利息税盾仅在此路径体现；税盾不超过当年经营税
    ke = rates['ke']
    pv_fcfe = sum(r['fcfe'] / ((1.0 + ke) ** exponent(r['t'])) for r in fc['yearly'])
    tv_e = None
    equity_e = None
    diff_ratio = None
    if ke > gg:
        shield_norm = min(max(0.0, last['interest']) * rates['tax_rate'], max(0.0, last['operating_tax']))
        fcfe_n1 = (after_fcff if normalize else before_fcff) - max(0.0, last['interest']) \
            + shield_norm + last['net_new_debt'] - last['preferred_dividend']
        tv_e = fcfe_n1 / (ke - gg)
        equity_e = pv_fcfe + tv_e / ((1.0 + ke) ** exponent(n))
        denom = max(abs(equity), 1.0)
        diff_ratio = abs(equity_e - equity) / denom
    threshold = _num(term.get('fcfe_cross_check_threshold')) or 0.15
    cross_conflict = diff_ratio is not None and diff_ratio > threshold
    return {
        'valid': True, 'scenario': scenario, 'scenario_label': fc['scenario_label'],
        'wacc': w, 'g': gg, 'discount_timing': timing,
        'discount_anchor': 'as_of', 'stub_years': stub,
        'terminal_normalization': term_norm,
        'pv_fcff': pv_fcff, 'terminal_value': tv, 'pv_terminal_value': pv_tv,
        'terminal_value_share': (pv_tv / ev) if ev else None,
        'enterprise_value': ev,
        'bridge': {
            'ev': ev, 'minus_net_debt': -base['net_debt'],
            'minus_minority_equity': -base['minority_equity'],
            'minus_preferred_stock': -base['preferred_stock'],
            'plus_non_operating_assets': base['non_operating_assets'],
            'equity_value': equity, 'share_total_as_of': base['share_total'],
            'share_source': base['share_source'], 'share_announce_date': base['share_announce_date'],
            'per_share_value': per_share,
        },
        'exit_multiple_check': {
            'multiple': exit_mult, 'terminal_value': exit_tv, 'enterprise_value': ev_exit,
            'source': term.get('exit_multiple_source'),
        },
        'fcfe_cross_check': {
            'ke': ke, 'pv_fcfe': pv_fcfe, 'terminal_value': tv_e, 'equity_value': equity_e,
            'diff_ratio': diff_ratio, 'threshold': threshold, 'conflict': cross_conflict,
            'bridge_basis_consistency': 'FCFF/FCFE 两条路径共享同一净债务、少数股东权益、优先股与非经营资产口径',
            'assumption_alignment': {
                'interest': last['interest'], 'kd': rates['kd'], 'tax_rate': rates['tax_rate'],
                'net_new_debt': last['net_new_debt'], 'preferred_dividend': last['preferred_dividend'],
                'interest_tax_shield': last['interest_tax_shield'],
            },
            'note': 'FCFE 路径含利息税盾与净新增有息负债假设；超阈值标 conflict 并提示排查利息/Kd/负债假设一致性，不调高阈值',
        },
        'forecast': fc,
    }


def sensitivity_grid(base, params, rates, scenario, years=None):
    """WACC × 永续增长率 g 二维敏感性（至少 5×5），含三情景基准点；g >= WACC 格为 null。"""
    s = params.get('sensitivity') or {}
    n = int(s.get('points') or 5)
    ws, gs = _num(s.get('wacc_step')) or 0.01, _num(s.get('g_step')) or 0.005
    w0, g0 = rates['wacc'], _num(params['terminal']['g'])
    waccs = [w0 + (j - (n // 2)) * ws for j in range(n)]
    gs_arr = [g0 + (i - (n // 2)) * gs for i in range(n)]
    grid = []
    for g in gs_arr:
        row = []
        for w in waccs:
            if g >= w or w <= 0:
                row.append({'wacc': w, 'g': g, 'per_share_value': None, 'valid': False,
                            'reason': 'g >= WACC'})
            else:
                r = dcf_scenario(base, params, rates, scenario, years=years, wacc=w, g=g)
                row.append({'wacc': w, 'g': g, 'per_share_value': r['bridge']['per_share_value'],
                            'valid': True})
        grid.append(row)
    return {'wacc_axis': waccs, 'g_axis': gs_arr, 'grid': grid,
            'base_point': {'wacc': w0, 'g': g0}, 'points': n}


def _applicability(base, params, rates, g, dcf_results):
    reasons = list(params.get('applicability_reasons') or ())
    limitations = list(params.get('limitations') or ())
    applicable = bool(params.get('dcf_applicable')) and not bool(params.get('financial_sector'))
    if not applicable:
        limitations.insert(0, '金融企业或参数集显式标注不适用 FCFF/WACC 口径 DCF，应改用 PB/DDM 等适配方法')
    if g >= rates['wacc']:
        applicable = False
        limitations.insert(0, 'WACC <= g，永续增长模型不成立')
    yearly = (dcf_results.get('base', {}).get('forecast') or {}).get('yearly', [])
    if yearly and all(r['fcff'] < 0 for r in yearly):
        applicable = False
        limitations.insert(0, '基准情景预测期 FCFF 持续为负，不适用 DCF')
    high_uncertainty = bool(params.get('financial_sector')) or any(
        '强周期' in x or '波动' in x or '敏感' in x for x in limitations)
    return {'applicable': applicable, 'high_uncertainty': high_uncertainty,
            'reasons': reasons, 'limitations': limitations}


def _relative_value(base, params, model):
    rv = params.get('relative_valuation') or {}
    cfg = rv.get(model) or {}
    mult = _num(cfg.get('multiple'))
    if not mult or mult <= 0:
        raise ValuationError('相对估值模型 %s 未配置可用倍数' % model)
    if model == 'pe':
        earnings = base['parent_net_profit'] if base['parent_net_profit'] is not None else base['net_profit']
        mid = (earnings * mult / base['share_total']) if earnings is not None else None
    elif model == 'pb':
        mid = base['equity_book'] * mult / base['share_total']
    else:  # ev_ebitda
        ev = base['ebitda'] * mult
        eq = ev - base['net_debt'] - base['minority_equity'] - base['preferred_stock'] + base['non_operating_assets']
        mid = eq / base['share_total']
    if mid is None:
        raise ValuationError('相对估值所需基期盈利缺失')
    return {'multiple': mult, 'basis': cfg.get('basis'),
            'value_low': mid * 0.85, 'value_mid': mid, 'value_high': mid * 1.15,
            'band_note': '以基准倍数 ±15% 作为模型敏感性区间，非单一点目标价'}


def compute_forecast(conn, code, as_of, mode, scenario=None, param_set_version=None, path=None):
    params = load_params(code, as_of, param_set_version=param_set_version, path=path, conn=conn, mode=mode)
    if params is None:
        raise ValuationError('该 as_of 时点尚无已形成的 %s 盈利预测参数集（未配置、参数尚未形成或所引用财报尚未可见），拒绝借用其他标的参数' % code)
    base = load_base(conn, code, as_of, mode, params)
    scens = (scenario,) if scenario else SCENARIOS
    out = {}
    for sc in scens:
        out[sc] = forecast_scenario(base, params, sc)
    return {
        'is_model': True, 'disclosure_status': '模型预测', 'code': code, 'as_of': as_of,
        'query_mode': mode, 'base_period': base['period'],
        'model_version': params['model_version'], 'param_set_version': params['param_set_version'],
        'formula_version': FORMULA_VERSION,
        'param_source': params['param_source'], 'calc_basis': params['calc_basis'],
        'updated_at': params['updated_at'], 'effective_from': params['effective_from'],
        'scenarios': out,
        'base_refs': base['refs'], 'raw_ids': base['raw_ids'], 'adopted_ids': base['adopted_ids'],
        'assumptions': {
            'tax': params['tax'], 'forecast_years': params['forecast_years'],
            'discount_timing': params['discount_timing'], 'currency': params['currency'],
            'valuation_currency': params['valuation_currency'], 'fx': params['fx'],
            'interest_tax_shield_path': params['tax']['interest_tax_shield_path'],
            'param_set_version': params['param_set_version'],
            'param_source': params['param_source'], 'updated_at': params['updated_at'],
            'calc_basis': params['calc_basis'],
        },
        'warnings': ['全部结果为「模型预测」，非公司披露预测，不构成投资建议或目标价'] + base['warnings'],
    }


def compute_valuation(conn, code, as_of, mode, model='dcf', scenario=None,
                      param_set_version=None, path=None):
    """计算三情景估值区间与敏感性；model 指定时仍计算三情景区间，但主结果聚焦该模型。"""
    if model not in MODELS:
        raise ValuationError('未知估值模型：%s' % model, status='error')
    params = load_params(code, as_of, param_set_version=param_set_version, path=path, conn=conn, mode=mode)
    if params is None:
        raise ValuationError('该 as_of 时点尚无已形成的 %s 估值参数集（未配置、参数尚未形成或所引用财报尚未可见），拒绝借用其他标的参数' % code)
    base = load_base(conn, code, as_of, mode, params)
    rates = discount_rates(base, params, as_of=as_of)
    g = _num(params['terminal']['g'])
    dcf_results = {sc: dcf_scenario(base, params, rates, sc) for sc in SCENARIOS}
    applicability = _applicability(base, params, rates, g, dcf_results)
    warnings = ['全部结果为「模型预测」估值区间，禁止作为单一点目标价'] + base['warnings']
    if rates['weight_deviation_note']:
        warnings.append(rates['weight_deviation_note'])
    if any(not dcf_results[sc]['valid'] for sc in SCENARIOS):
        warnings.append('存在 g >= WACC 情景，已拒绝给出该情景 DCF 区间')
    if any(dcf_results[sc].get('fcfe_cross_check', {}).get('conflict') for sc in SCENARIOS if dcf_results[sc].get('valid')):
        warnings.append('FCFE 交叉校验与 FCFF 路径差异超过阈值，已标 conflict，请排查净新增负债/利息税盾假设')

    if not applicability['applicable']:
        reason = '；'.join(applicability.get('limitations') or []) or 'DCF 模型不适用'
        for sc in SCENARIOS:
            dcf_results[sc] = {
                'valid': False, 'reason': reason, 'scenario': sc,
                'forecast': dcf_results[sc].get('forecast'),
                'valuation_empty': True,
            }
        warnings.append('DCF 模型不适用：%s，已清空区间/桥接/敏感性/情景估值' % reason)

    # 三情景区间（按数值排序得到 low/mid/high；禁止单一点目标价）
    valid_dcf = [(sc, dcf_results[sc]['bridge']['per_share_value']) for sc in SCENARIOS
                 if dcf_results[sc].get('valid')]
    ordered = sorted(valid_dcf, key=lambda x: x[1])
    dcf_range = {
        'value_low': ordered[0][1] if ordered else None,
        'value_mid': ordered[1][1] if len(ordered) > 1 else None,
        'value_high': ordered[-1][1] if ordered else None,
        'scenario_order': [x[0] for x in ordered],
        'note': ('乐观/基准/谨慎三情景区间（模型预测），非单一点目标价' if ordered
                 else 'DCF 模型不适用，不输出估值区间'),
    }
    sens = {sc: sensitivity_grid(base, params, rates, sc) for sc in SCENARIOS} if applicability['applicable'] else None

    # 相对估值：即便 DCF 不适用，已配置的 PB/PE/EV-EBITDA 仍可单独使用（P2-11）
    rel = None
    if model != 'dcf':
        try:
            rel = _relative_value(base, params, model)
            rel['model'] = model
        except ValuationError as exc:
            warnings.append('相对估值 %s 不可用：%s' % (model, exc))

    price, price_as_of, price_reason = _market_price(conn, as_of, params)
    mkt_cap = price * base['share_total'] if price else None
    if mkt_cap is None:
        warnings.append('当前市值对照缺失（%s），current_market_cap 返回 null，不编造市价' % price_reason)

    tv_share = dcf_results['base'].get('terminal_value_share')
    tv_high = _num(params['terminal'].get('terminal_value_share_high')) or 0.75
    if tv_share is not None and tv_share > tv_high:
        note = '终值敏感、不确定性高：终值占 EV %.1f%% > %.1f%%' % (tv_share * 100.0, tv_high * 100.0)
        warnings.append(note)
        applicability.setdefault('limitations', []).append(note)

    scens_out = (scenario,) if scenario else SCENARIOS
    return {
        'is_model': True, 'disclosure_status': '模型预测',
        'model': model, 'scenario': scenario,
        'model_version': params['model_version'], 'param_set_version': params['param_set_version'],
        'formula_version': FORMULA_VERSION,
        'as_of': as_of, 'query_mode': mode,
        'base_period': base['period'], 'discount_rates': rates,
        'terminal': params['terminal'], 'dcf_range': dcf_range,
        'relative_valuation': rel,
        'scenarios': {sc: dcf_results[sc] for sc in scens_out},
        'sensitivity': {sc: sens[sc] for sc in scens_out} if sens else None,
        'model_applicability': applicability,
        'current_market_cap': mkt_cap,
        'market_price': {'price_cny': price, 'as_of': price_as_of, 'reason': price_reason,
                         'source': (params.get('market') or {}).get('price_source')},
        'bridge': dcf_results['base'].get('bridge') if dcf_results['base'].get('valid') else None,
        'terminal_value_share': tv_share,
        'base_summary': {
            'period': base['period'], 'balance_period': base.get('balance_period'),
            'balance_announce_date': base.get('balance_announce_date'),
            'stub_years': base.get('stub_years'),
            'revenue': base['revenue'], 'ebit': base['ebit'],
            'ebit_source': base['ebit_source'], 'da': base['da'], 'capex': base['capex'],
            'net_debt': base['net_debt'], 'minority_equity': base['minority_equity'],
            'preferred_stock': base['preferred_stock'],
            'non_operating_assets': base['non_operating_assets'],
            'equity_book': base['equity_book'], 'share_total': base['share_total'],
            'share_source': base['share_source'], 'share_announce_date': base['share_announce_date'],
            'currency': params['currency'], 'fx': params['fx'],
        },
        'assumptions': {
            'as_of': as_of, 'mode': mode,
            'discount_anchor': 'as_of', 'stub_years': base.get('stub_years'),
            'stub_basis': (params.get('discount_anchor_basis')
                           or '预测基期取最新年报，桥接科目取 as_of 最新可见资产负债表；'
                              '折现指数加 stub_years 滚动至 as_of，基期年末至 as_of 已过期间不重复注入预测现金流'),
            'balance_period': base.get('balance_period'), 'balance_announce_date': base.get('balance_announce_date'),
            'equity_method_treatment': (params.get('base_items') or {}).get('equity_method_treatment'),
            'equity_method_policy': (params.get('base_items') or {}).get('equity_method_policy'),
            'market_price_validity_reason': price_reason,
            'tax': params['tax'], 'forecast_years': params['forecast_years'],
            'discount_timing': params['discount_timing'], 'discount_timing_basis': params['discount_timing_basis'],
            'terminal': params['terminal'], 'wacc': params['wacc'],
            'market': params['market'], 'currency': params['currency'],
            'valuation_currency': params['valuation_currency'], 'fx': params['fx'],
            'param_set_version': params['param_set_version'],
            'param_source': params['param_source'], 'updated_at': params['updated_at'],
            'calc_basis': params['calc_basis'], 'formula_version': FORMULA_VERSION,
            'input_hash': None,
        },
        'base_refs': base['refs'], 'raw_ids': base['raw_ids'], 'adopted_ids': base['adopted_ids'],
        'warnings': warnings,
    }


def persist(conn, code, as_of, mode, forecast=None, valuation=None, source_id=SOURCE_ID,
            input_hash=None, scenario=None):
    """只追加写入 earnings_forecasts / valuation_results；相同 input_hash 幂等，返回实际写入行数。"""
    created = _now()
    ih = input_hash or ''
    if ih:
        checks = [('valuation_results',
                   'SELECT assumptions_json FROM valuation_results WHERE code=? AND as_of=? AND source_id=? '
                   'ORDER BY rowid DESC LIMIT 50', (code, as_of, source_id)),
                  ('earnings_forecasts',
                   'SELECT assumptions_json FROM earnings_forecasts WHERE code=? AND source_id=? '
                   'ORDER BY rowid DESC LIMIT 50', (code, source_id))]
        for _tbl, sql, pars in checks:
            for (aj,) in conn.execute(sql, pars).fetchall():
                try:
                    if (json.loads(aj or '{}') or {}).get('input_hash') == ih:
                        return {'earnings_forecasts': 0, 'valuation_results': 0,
                                'created_at': created, 'idempotent': True}
                except ValueError:
                    continue

    def _assumptions(obj):
        a = dict((obj or {}).get('assumptions') or {})
        a.update({'as_of': as_of, 'mode': mode, 'input_hash': ih})
        return json.dumps(a, ensure_ascii=False, sort_keys=True)

    fc_rows = 0
    if forecast:
        assumptions_json = _assumptions(forecast)
        refs_json = json.dumps(forecast.get('base_refs') or [], ensure_ascii=False, sort_keys=True)
        scens = (scenario,) if scenario else tuple((forecast.get('scenarios') or {}).keys())
        for sc in scens:
            obj = (forecast.get('scenarios') or {}).get(sc) or {}
            for r in obj.get('yearly') or []:
                cur = conn.execute(
                    'INSERT OR IGNORE INTO earnings_forecasts '
                    '(code, forecast_year, scenario, model_version, param_set_version, source_id, created_at, '
                    'revenue, gross_margin, net_profit, eps, ocf, fcf, assumptions_json, input_refs_json, is_model) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)',
                    (code, r['forecast_year'], sc, forecast['model_version'], forecast['param_set_version'],
                     source_id, created, r['revenue'], None, r['net_profit'], r['eps'],
                     r['ocf_model'], r['fcf_model'], assumptions_json, refs_json))
                fc_rows += max(0, cur.rowcount)
    val_rows = 0
    if valuation:
        model = valuation['model']
        rng = (valuation.get('dcf_range') if model == 'dcf' else valuation.get('relative_valuation')) or {}
        assumptions_json = _assumptions(valuation)
        refs_json = json.dumps(valuation.get('base_refs') or [], ensure_ascii=False, sort_keys=True)
        sens_json = json.dumps(valuation.get('sensitivity') if model == 'dcf' else None,
                               ensure_ascii=False, sort_keys=True)
        app_json = json.dumps(valuation['model_applicability'], ensure_ascii=False, sort_keys=True)
        scens = (scenario,) if scenario else SCENARIOS
        for sc in scens:
            obj = (valuation.get('scenarios') or {}).get(sc) or {}
            ps = ((obj.get('bridge') or {}).get('per_share_value') if model == 'dcf'
                  else rng.get('value_mid'))
            cur = conn.execute(
                'INSERT OR IGNORE INTO valuation_results '
                '(code, model, scenario, as_of, model_version, param_set_version, source_id, created_at, '
                'value_low, value_mid, value_high, current_market_cap, sensitivity_json, '
                'assumptions_json, input_refs_json, model_applicability) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (code, model, sc, as_of, valuation['model_version'],
                 valuation['param_set_version'], source_id, created,
                 rng.get('value_low'), ps, rng.get('value_high'), valuation.get('current_market_cap'),
                 sens_json, assumptions_json, refs_json, app_json))
            val_rows += max(0, cur.rowcount)
    conn.commit()
    return {'earnings_forecasts': fc_rows, 'valuation_results': val_rows, 'created_at': created}


def main(argv=None):
    ap = argparse.ArgumentParser(description='阶段五盈利预测与估值（只追加落库，不开放 HTTP 写）')
    ap.add_argument('--code', required=True)
    ap.add_argument('--as-of', default=datetime.now().strftime('%Y-%m-%d'))
    ap.add_argument('--mode', default=timegate.DEFAULT_MODE, choices=timegate.MODES)
    ap.add_argument('--model', default='dcf', choices=MODELS)
    ap.add_argument('--scenario', choices=SCENARIOS)
    ap.add_argument('--param-set-version')
    ap.add_argument('--config', help='自定义参数集 JSON 路径（测试用）')
    ap.add_argument('--db', help='自定义数据库路径（默认由 fundamentals.store 决定）')
    ap.add_argument('--write', action='store_true', help='只追加写入 earnings_forecasts/valuation_results')
    args = ap.parse_args(argv)
    db_path = args.db or store.db_path()
    if not os.path.isfile(db_path):
        print(json.dumps({'ok': False, 'error': '数据库不存在：%s（不新建空库）' % db_path},
                         ensure_ascii=False, indent=2))
        return 2
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        fc = compute_forecast(conn, args.code, args.as_of, args.mode, scenario=args.scenario,
                              param_set_version=args.param_set_version, path=args.config)
        val = compute_valuation(conn, args.code, args.as_of, args.mode, model=args.model,
                                scenario=args.scenario, param_set_version=args.param_set_version,
                                path=args.config)
        from . import api
        query = 'code=%s&as_of=%s&model=%s' % (args.code, args.as_of, args.model)
        if args.scenario:
            query += '&scenario=%s' % args.scenario
        ih = api.input_hash_for('valuation', args.code, args.as_of, args.mode, val, query=query)
        val['assumptions']['input_hash'] = ih
        fc['assumptions']['input_hash'] = ih
        written = (persist(conn, args.code, args.as_of, args.mode, fc, val,
                           input_hash=ih, scenario=args.scenario) if args.write else None)
        print(json.dumps({'ok': True, 'code': args.code, 'as_of': args.as_of, 'mode': args.mode,
                          'base_period': fc['base_period'],
                          'dcf_range': val['dcf_range'],
                          'model_applicability': val['model_applicability'],
                          'written': written}, ensure_ascii=False, indent=2))
        return 0
    except ValuationError as e:
        print(json.dumps({'ok': False, 'error': str(e), 'status': e.status,
                          'model_applicability': e.applicability}, ensure_ascii=False, indent=2))
        return 1
    finally:
        conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
