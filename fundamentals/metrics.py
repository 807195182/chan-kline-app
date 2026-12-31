"""财务指标引擎（阶段三）：指标公式表 + 按统一时点闸门逐期计算。

设计要点：
- 所有输入来自 fundamentals.timegate 已按 (as_of, mode) 过滤的 financial_reports 行；比值类指标
  的当期与基期输入各自过同一闸门，不使用未通过闸门的行。
- 缺失字段存 NULL（指标 value=None）并在 missing_reason/disclosure_status 给出六类标签；
  分母为零返回 null + quality='partial' + '分母为零（不适用）'，不填 0、不给 inf。
- 报表口径：利润表/现金流量表为报告期累计（YTD），资产负债表为期末时点；周转率/ROE/ROA 的
  平均余额取（期末+上年末)/2（期初=上年 12-31，与年初至今累计区间匹配）；未做年化，口径随响应返回。
"""
import json

FORMULA_VERSION = '1.1'
GROUPS = ('profitability', 'growth', 'solvency', 'operation', 'cashflow')
GROUP_LABELS = {
    'profitability': '盈利能力', 'growth': '成长能力', 'solvency': '偿债能力',
    'operation': '营运能力', 'cashflow': '现金流',
}
INDUSTRY_MIN_SAMPLES = 5
INDUSTRY_NOTE = '未计算出行业分位（同业样本不足或未登记行业样本池）'


def prev_period(p):
    y, md = int(p[:4]), p[5:10]
    if md == '12-31':
        return '%d-09-30' % y
    if md == '09-30':
        return '%d-06-30' % y
    if md == '06-30':
        return '%d-03-31' % y
    return '%d-12-31' % (y - 1)


def yoy_period(p):
    return '%d-%s' % (int(p[:4]) - 1, p[5:10])


def avg_base_period(p):
    return '%d-12-31' % (int(p[:4]) - 1)


def _num(items, key):
    if not isinstance(items, dict):
        return None
    v = items.get(key)
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def _err(reason, disc='已披露数据', quality='partial'):
    return {'reason': reason, 'disclosure_status': disc, 'quality': quality}


def _ratio(a, b, scale=1.0):
    if b == 0:
        return None, _err('分母为零（不适用）', '已披露数据', 'partial')
    return a / b * scale, None


class Context:
    """一次 (code, as_of, mode) 查询下的可见报表集合。"""

    def __init__(self, sels):
        self.sels = {}
        for s in sels:
            self.sels[(s['period_key'], s['group'].get('statement_type'))] = s
        self.periods = sorted({s['period_key'] for s in sels if s.get('period_key')}, reverse=True)
        self._items = {}
        self._values = {}

    def sel(self, period, stmt):
        return self.sels.get((period, stmt))

    def items(self, period, stmt):
        key = (period, stmt)
        if key not in self._items:
            s = self.sel(period, stmt)
            v = None
            if s and s['status'] == 'ok' and s.get('chosen'):
                try:
                    v = json.loads(s['chosen'].get('items_json') or '{}')
                except (ValueError, TypeError):
                    v = None
            self._items[key] = v if isinstance(v, dict) else None
        return self._items[key]

    def latest_period(self):
        for p in self.periods:
            if (self.sel(p, 'income') or {}).get('status') in ('ok', 'conflict'):
                return p
        return None


def _pick(ctx, period, stmt, aux=False):
    sel = ctx.sel(period, stmt)
    if sel is None:
        if aux:
            return None, _err('基期缺失：%s %s' % (period, stmt), '历史覆盖不足', 'partial')
        return None, _err('数据暂不可获取：%s %s' % (period, stmt), '数据暂不可获取', 'missing')
    if sel['status'] == 'conflict':
        return None, _err('数据存在差异：%s %s' % (period, stmt), '数据存在差异', 'conflict')
    if sel['status'] != 'ok' or not sel.get('chosen'):
        return None, _err(sel.get('reason') or 'missing', sel.get('disclosure_status') or '数据暂不可获取', 'missing')
    it = ctx.items(period, stmt)
    if it is None:
        return None, _err('标准化数据不可解析：%s %s' % (period, stmt), '数据暂不可获取', 'missing')
    return it, None


def _req(items, key, stmt, period, aux=False):
    v = _num(items, key)
    if v is None:
        if aux:
            return None, _err('基期科目缺失：%s.%s（%s）' % (stmt, key, period), '历史覆盖不足', 'partial')
        return None, _err('科目缺失或为 NULL：%s.%s（%s）' % (stmt, key, period), '该期未披露', 'missing')
    return v, None


def _avg_balance(ctx, period, key, cur_items):
    """返回 (平均余额, err)；期初=上年末（与年初至今累计口径匹配）。"""
    cur_v, e = _req(cur_items, key, 'balance', period)
    if e:
        return None, e
    pp = avg_base_period(period)
    prev_items, e = _pick(ctx, pp, 'balance', aux=True)
    if e:
        return None, e
    base_v, e = _req(prev_items, key, 'balance', pp, aux=True)
    if e:
        return None, e
    return (cur_v + base_v) / 2.0, None


# ------------------------------ 指标计算函数 ------------------------------

def _m_gross_margin(ctx, p):
    it, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    rev, e = _req(it, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    cost, e = _req(it, 'OPERATE_COST', 'income', p)
    if e:
        return None, e
    return _ratio(rev - cost, rev, 100.0)


def _m_operating_margin(ctx, p):
    it, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    op, e = _req(it, 'OPERATE_PROFIT', 'income', p)
    if e:
        return None, e
    rev, e = _req(it, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    return _ratio(op, rev, 100.0)


def _m_net_margin(ctx, p):
    it, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    np_, e = _req(it, 'NETPROFIT', 'income', p)
    if e:
        return None, e
    rev, e = _req(it, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    return _ratio(np_, rev, 100.0)


def _m_parent_net_margin(ctx, p):
    it, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    np_, e = _req(it, 'PARENT_NETPROFIT', 'income', p)
    if e:
        return None, e
    rev, e = _req(it, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    return _ratio(np_, rev, 100.0)


def _m_roe(ctx, p):
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    np_, e = _req(inc, 'PARENT_NETPROFIT', 'income', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'TOTAL_PARENT_EQUITY', bal)
    if e:
        return None, e
    if avg <= 0:
        return None, _err('平均归母权益≤0（不适用）', '已披露数据', 'partial')
    return _ratio(np_, avg, 100.0)


def _m_roa(ctx, p):
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    np_, e = _req(inc, 'NETPROFIT', 'income', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'TOTAL_ASSETS', bal)
    if e:
        return None, e
    return _ratio(np_, avg, 100.0)


def _make_yoy(stmt, key):
    def fn(ctx, p):
        it, e = _pick(ctx, p, stmt)
        if e:
            return None, e
        cur, e = _req(it, key, stmt, p)
        if e:
            return None, e
        yp = yoy_period(p)
        it2, e = _pick(ctx, yp, stmt, aux=True)
        if e:
            return None, e
        base, e = _req(it2, key, stmt, yp, aux=True)
        if e:
            return None, e
        if base == 0:
            return None, _err('分母为零（不适用）', '已披露数据', 'partial')
        return (cur - base) / abs(base) * 100.0, None

    return fn


def _m_debt_ratio(ctx, p):
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    liab, e = _req(bal, 'TOTAL_LIABILITIES', 'balance', p)
    if e:
        return None, e
    ta, e = _req(bal, 'TOTAL_ASSETS', 'balance', p)
    if e:
        return None, e
    return _ratio(liab, ta, 100.0)


def _m_current_ratio(ctx, p):
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    ca, e = _req(bal, 'TOTAL_CURRENT_ASSETS', 'balance', p)
    if e:
        return None, e
    cl, e = _req(bal, 'TOTAL_CURRENT_LIAB', 'balance', p)
    if e:
        return None, e
    return _ratio(ca, cl)


def _m_quick_ratio(ctx, p):
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    ca, e = _req(bal, 'TOTAL_CURRENT_ASSETS', 'balance', p)
    if e:
        return None, e
    inv, e = _req(bal, 'INVENTORY', 'balance', p)
    if e:
        return None, e
    cl, e = _req(bal, 'TOTAL_CURRENT_LIAB', 'balance', p)
    if e:
        return None, e
    return _ratio(ca - inv, cl)


def _m_equity_multiplier(ctx, p):
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    ta, e = _req(bal, 'TOTAL_ASSETS', 'balance', p)
    if e:
        return None, e
    te, e = _req(bal, 'TOTAL_EQUITY', 'balance', p)
    if e:
        return None, e
    return _ratio(ta, te)


def _m_asset_turnover(ctx, p):
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    rev, e = _req(inc, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'TOTAL_ASSETS', bal)
    if e:
        return None, e
    return _ratio(rev, avg)


def _m_inventory_turnover(ctx, p):
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    cost, e = _req(inc, 'OPERATE_COST', 'income', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'INVENTORY', bal)
    if e:
        return None, e
    return _ratio(cost, avg)


def _m_receivable_turnover(ctx, p):
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    rev, e = _req(inc, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'ACCOUNTS_RECE', bal)
    if e:
        return None, e
    return _ratio(rev, avg)


def _m_fixed_asset_turnover(ctx, p):
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    rev, e = _req(inc, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'FIXED_ASSET', bal)
    if e:
        return None, e
    return _ratio(rev, avg)


def _m_ocf_to_net_profit(ctx, p):
    cf, e = _pick(ctx, p, 'cashflow')
    if e:
        return None, e
    ocf, e = _req(cf, 'NETCASH_OPERATE', 'cashflow', p)
    if e:
        return None, e
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    np_, e = _req(inc, 'NETPROFIT', 'income', p)
    if e:
        return None, e
    if np_ <= 0:
        return None, _err('净利润≤0（不适用）', '已披露数据', 'partial')
    return _ratio(ocf, np_)


def _m_ocf_to_revenue(ctx, p):
    cf, e = _pick(ctx, p, 'cashflow')
    if e:
        return None, e
    ocf, e = _req(cf, 'NETCASH_OPERATE', 'cashflow', p)
    if e:
        return None, e
    inc, e = _pick(ctx, p, 'income')
    if e:
        return None, e
    rev, e = _req(inc, 'TOTAL_OPERATE_INCOME', 'income', p)
    if e:
        return None, e
    return _ratio(ocf, rev, 100.0)


def _m_ocf_to_assets(ctx, p):
    cf, e = _pick(ctx, p, 'cashflow')
    if e:
        return None, e
    ocf, e = _req(cf, 'NETCASH_OPERATE', 'cashflow', p)
    if e:
        return None, e
    bal, e = _pick(ctx, p, 'balance')
    if e:
        return None, e
    avg, e = _avg_balance(ctx, p, 'TOTAL_ASSETS', bal)
    if e:
        return None, e
    return _ratio(ocf, avg, 100.0)


def _m_free_cash_flow(ctx, p):
    cf, e = _pick(ctx, p, 'cashflow')
    if e:
        return None, e
    ocf, e = _req(cf, 'NETCASH_OPERATE', 'cashflow', p)
    if e:
        return None, e
    capex, e = _req(cf, 'CONSTRUCT_LONG_ASSET', 'cashflow', p)
    if e:
        return None, e
    return ocf - capex, None


def _m(key, name, group, unit, formula, stmts, items, fn, avg=False, yoy=False):
    return {'key': key, 'name': name, 'group': group, 'unit': unit, 'formula': formula,
            'stmts': tuple(stmts), 'items': items, 'fn': fn, 'avg': avg, 'yoy': yoy}


METRICS = (
    _m('gross_margin', '销售毛利率', 'profitability', '%',
       '(TOTAL_OPERATE_INCOME - OPERATE_COST) / TOTAL_OPERATE_INCOME * 100',
       ('income',), {'income': ('TOTAL_OPERATE_INCOME', 'OPERATE_COST')}, _m_gross_margin),
    _m('operating_margin', '营业利润率', 'profitability', '%',
       'OPERATE_PROFIT / TOTAL_OPERATE_INCOME * 100',
       ('income',), {'income': ('OPERATE_PROFIT', 'TOTAL_OPERATE_INCOME')}, _m_operating_margin),
    _m('net_margin', '销售净利率', 'profitability', '%',
       'NETPROFIT / TOTAL_OPERATE_INCOME * 100',
       ('income',), {'income': ('NETPROFIT', 'TOTAL_OPERATE_INCOME')}, _m_net_margin),
    _m('parent_net_margin', '归母净利率', 'profitability', '%',
       'PARENT_NETPROFIT / TOTAL_OPERATE_INCOME * 100',
       ('income',), {'income': ('PARENT_NETPROFIT', 'TOTAL_OPERATE_INCOME')}, _m_parent_net_margin),
    _m('roe', '平均净资产收益率（年初至今，未年化）', 'profitability', '%',
       'PARENT_NETPROFIT / ((TOTAL_PARENT_EQUITY_t + TOTAL_PARENT_EQUITY_上年末) / 2) * 100',
       ('income', 'balance'), {'income': ('PARENT_NETPROFIT',), 'balance': ('TOTAL_PARENT_EQUITY',)},
       _m_roe, avg=True),
    _m('roa', '总资产收益率 ROA（平均总资产，累计未年化）', 'profitability', '%',
       'NETPROFIT / ((TOTAL_ASSETS_t + TOTAL_ASSETS_上年末) / 2) * 100',
       ('income', 'balance'), {'income': ('NETPROFIT',), 'balance': ('TOTAL_ASSETS',)}, _m_roa, avg=True),
    _m('revenue_yoy', '营业收入同比', 'growth', '%',
       '(TOTAL_OPERATE_INCOME_t - TOTAL_OPERATE_INCOME_{t-1y}) / abs(TOTAL_OPERATE_INCOME_{t-1y}) * 100',
       ('income',), {'income': ('TOTAL_OPERATE_INCOME',)}, _make_yoy('income', 'TOTAL_OPERATE_INCOME'), yoy=True),
    _m('parent_net_profit_yoy', '归母净利润同比', 'growth', '%',
       '(PARENT_NETPROFIT_t - PARENT_NETPROFIT_{t-1y}) / abs(PARENT_NETPROFIT_{t-1y}) * 100',
       ('income',), {'income': ('PARENT_NETPROFIT',)}, _make_yoy('income', 'PARENT_NETPROFIT'), yoy=True),
    _m('net_profit_yoy', '净利润同比', 'growth', '%',
       '(NETPROFIT_t - NETPROFIT_{t-1y}) / abs(NETPROFIT_{t-1y}) * 100',
       ('income',), {'income': ('NETPROFIT',)}, _make_yoy('income', 'NETPROFIT'), yoy=True),
    _m('total_assets_yoy', '总资产同比', 'growth', '%',
       '(TOTAL_ASSETS_t - TOTAL_ASSETS_{t-1y}) / abs(TOTAL_ASSETS_{t-1y}) * 100',
       ('balance',), {'balance': ('TOTAL_ASSETS',)}, _make_yoy('balance', 'TOTAL_ASSETS'), yoy=True),
    _m('ocf_yoy', '经营活动现金流净额同比', 'growth', '%',
       '(NETCASH_OPERATE_t - NETCASH_OPERATE_{t-1y}) / abs(NETCASH_OPERATE_{t-1y}) * 100',
       ('cashflow',), {'cashflow': ('NETCASH_OPERATE',)}, _make_yoy('cashflow', 'NETCASH_OPERATE'), yoy=True),
    _m('receivable_yoy', '应收账款同比', 'growth', '%',
       '(ACCOUNTS_RECE_t - ACCOUNTS_RECE_{t-1y}) / abs(ACCOUNTS_RECE_{t-1y}) * 100',
       ('balance',), {'balance': ('ACCOUNTS_RECE',)}, _make_yoy('balance', 'ACCOUNTS_RECE'), yoy=True),
    _m('inventory_yoy', '存货同比', 'growth', '%',
       '(INVENTORY_t - INVENTORY_{t-1y}) / abs(INVENTORY_{t-1y}) * 100',
       ('balance',), {'balance': ('INVENTORY',)}, _make_yoy('balance', 'INVENTORY'), yoy=True),
    _m('debt_ratio', '资产负债率', 'solvency', '%',
       'TOTAL_LIABILITIES / TOTAL_ASSETS * 100',
       ('balance',), {'balance': ('TOTAL_LIABILITIES', 'TOTAL_ASSETS')}, _m_debt_ratio),
    _m('current_ratio', '流动比率', 'solvency', 'x',
       'TOTAL_CURRENT_ASSETS / TOTAL_CURRENT_LIAB',
       ('balance',), {'balance': ('TOTAL_CURRENT_ASSETS', 'TOTAL_CURRENT_LIAB')}, _m_current_ratio),
    _m('quick_ratio', '速动比率', 'solvency', 'x',
       '(TOTAL_CURRENT_ASSETS - INVENTORY) / TOTAL_CURRENT_LIAB',
       ('balance',), {'balance': ('TOTAL_CURRENT_ASSETS', 'INVENTORY', 'TOTAL_CURRENT_LIAB')}, _m_quick_ratio),
    _m('equity_multiplier', '权益乘数', 'solvency', 'x',
       'TOTAL_ASSETS / TOTAL_EQUITY',
       ('balance',), {'balance': ('TOTAL_ASSETS', 'TOTAL_EQUITY')}, _m_equity_multiplier),
    _m('asset_turnover', '总资产周转率（累计未年化）', 'operation', 'x',
       'TOTAL_OPERATE_INCOME / avg(TOTAL_ASSETS, 期初=上年末)',
       ('income', 'balance'), {'income': ('TOTAL_OPERATE_INCOME',), 'balance': ('TOTAL_ASSETS',)},
       _m_asset_turnover, avg=True),
    _m('inventory_turnover', '存货周转率（累计未年化）', 'operation', 'x',
       'OPERATE_COST / avg(INVENTORY, 期初=上年末)',
       ('income', 'balance'), {'income': ('OPERATE_COST',), 'balance': ('INVENTORY',)},
       _m_inventory_turnover, avg=True),
    _m('receivable_turnover', '应收账款周转率（累计未年化）', 'operation', 'x',
       'TOTAL_OPERATE_INCOME / avg(ACCOUNTS_RECE, 期初=上年末)',
       ('income', 'balance'), {'income': ('TOTAL_OPERATE_INCOME',), 'balance': ('ACCOUNTS_RECE',)},
       _m_receivable_turnover, avg=True),
    _m('fixed_asset_turnover', '固定资产周转率（累计未年化）', 'operation', 'x',
       'TOTAL_OPERATE_INCOME / avg(FIXED_ASSET, 期初=上年末)',
       ('income', 'balance'), {'income': ('TOTAL_OPERATE_INCOME',), 'balance': ('FIXED_ASSET',)},
       _m_fixed_asset_turnover, avg=True),
    _m('ocf_to_net_profit', '经营现金流/净利润', 'cashflow', 'x',
       'NETCASH_OPERATE / NETPROFIT',
       ('cashflow', 'income'), {'cashflow': ('NETCASH_OPERATE',), 'income': ('NETPROFIT',)}, _m_ocf_to_net_profit),
    _m('ocf_to_revenue', '经营现金流/营业收入', 'cashflow', '%',
       'NETCASH_OPERATE / TOTAL_OPERATE_INCOME * 100',
       ('cashflow', 'income'), {'cashflow': ('NETCASH_OPERATE',), 'income': ('TOTAL_OPERATE_INCOME',)},
       _m_ocf_to_revenue),
    _m('ocf_to_assets', '经营现金流/平均总资产', 'cashflow', '%',
       'NETCASH_OPERATE / avg(TOTAL_ASSETS, 期初=上年末) * 100',
       ('cashflow', 'balance'), {'cashflow': ('NETCASH_OPERATE',), 'balance': ('TOTAL_ASSETS',)},
       _m_ocf_to_assets, avg=True),
    _m('free_cash_flow', '自由现金流（经营现金流-购建长期资产）', 'cashflow', 'CNY',
       'NETCASH_OPERATE - CONSTRUCT_LONG_ASSET',
       ('cashflow',), {'cashflow': ('NETCASH_OPERATE', 'CONSTRUCT_LONG_ASSET')}, _m_free_cash_flow),
)

METRIC_MAP = {m['key']: m for m in METRICS}


def formula_table():
    return [{'metric_key': m['key'], 'name': m['name'], 'group': m['group'], 'unit': m['unit'],
             'formula': m['formula'], 'statements': list(m['stmts']),
             'items': {k: list(v) for k, v in m['items'].items()},
             'uses_avg_balance': m['avg'], 'uses_yoy_base': m['yoy'], 'formula_version': FORMULA_VERSION,
             'period_basis': 'YTD' if any(s in ('income', 'cashflow') for s in m['stmts']) else 'point_in_time'}
            for m in METRICS]


def percentile_rank(value, peers, min_samples=INDUSTRY_MIN_SAMPLES):
    """中位秩百分位：低于 value 的样本计 1、等于计 0.5；样本不足或值缺失返回 None。"""
    vals = [float(x) for x in (peers or []) if isinstance(x, (int, float)) and not isinstance(x, bool)]
    n = len(vals)
    if value is None:
        return None, n, '数据暂不可获取'
    if n < min_samples:
        return None, n, '历史覆盖不足'
    below = sum(1 for x in vals if x < value)
    equal = sum(1 for x in vals if x == value)
    return round((below + 0.5 * equal) / n * 100.0, 2), n, '已披露数据'


def _inputs(ctx, mdef, period):
    periods = [period]
    if mdef['avg']:
        periods.append(avg_base_period(period))
    if mdef['yoy']:
        periods.append(yoy_period(period))
    out = []
    for st in mdef['stmts']:
        for p in periods:
            sel = ctx.sel(p, st)
            row = (sel or {}).get('chosen') or {}
            out.append({
                'statement': st, 'period': p, 'items': list(mdef['items'].get(st, ())),
                'status': (sel or {}).get('status', 'missing'),
                'source_id': row.get('source_id'), 'raw_ref': row.get('raw_ref'),
                'adopted_id': ((sel or {}).get('adopted') or {}).get('adopted_id') or row.get('adopted_id'),
                'announce_date': row.get('announce_date'),
            })
    return out


def _value(ctx, mdef, period):
    key = (mdef['key'], period)
    if key not in ctx._values:
        try:
            v, err = mdef['fn'](ctx, period)
        except Exception:
            v, err = None, _err('指标计算异常', '数据暂不可获取', 'missing')
        if err:
            ctx._values[key] = {'value': None, 'quality': err['quality'],
                                'disclosure_status': err['disclosure_status'], 'missing_reason': err['reason']}
        else:
            ctx._values[key] = {'value': round(v, 4) if isinstance(v, float) else v, 'quality': 'ok',
                                'disclosure_status': '已披露数据', 'missing_reason': None}
    return dict(ctx._values[key])


def _aux_value(ctx, mdef, period):
    if period not in ctx.periods:
        return {'period': period, 'value': None, 'quality': 'partial',
                'disclosure_status': '历史覆盖不足', 'missing_reason': '基期未采集：%s' % period}
    rec = _value(ctx, mdef, period)
    rec['period'] = period
    return rec


def _restated_involved(ctx, mdef, period):
    periods = [period]
    if mdef['avg']:
        periods.append(avg_base_period(period))
    if mdef['yoy']:
        periods.append(yoy_period(period))
    for st in mdef['stmts']:
        for p in periods:
            sel = ctx.sel(p, st)
            if sel and sel.get('restated_after_as_of'):
                return True
    return False


def compute(sels, group=None, period=None):
    """计算指标集；返回 {period, formula_version, groups, summary}。"""
    ctx = Context(sels)
    period = period or ctx.latest_period()
    groups = {group: []} if group else {g: [] for g in GROUPS}
    if period is None:
        return {'period': None, 'formula_version': FORMULA_VERSION, 'groups': groups,
                'restated_after_as_of': False,
                'summary': {'total': 0, 'ok': 0, 'partial': 0, 'missing': 0, 'conflict': 0,
                            'restated': 0, 'industry_available': 0}}
    fy_periods = sorted([p for p in ctx.periods if p[5:10] == '12-31'], reverse=True)[:5]
    counts = {'ok': 0, 'partial': 0, 'missing': 0, 'conflict': 0}
    records = []
    for mdef in METRICS:
        if group and mdef['group'] != group:
            continue
        cur = _value(ctx, mdef, period)
        prev_rec = _aux_value(ctx, mdef, prev_period(period))
        yoy_rec = _aux_value(ctx, mdef, yoy_period(period))
        series = []
        for fp in reversed(fy_periods):
            r = _value(ctx, mdef, fp)
            series.append({'period': fp, 'value': r['value'], 'quality': r['quality'],
                           'disclosure_status': r['disclosure_status']})
        trend_ok = len(series) >= 5 and all(x['value'] is not None for x in series)
        pct, n_samples, ind_status = percentile_rank(cur['value'], [], INDUSTRY_MIN_SAMPLES)
        rec = {
            'metric_key': mdef['key'], 'name': mdef['name'], 'group': mdef['group'],
            'unit': mdef['unit'], 'formula': mdef['formula'], 'formula_version': FORMULA_VERSION,
            'period': period, 'period_basis': 'YTD' if any(s in ('income', 'cashflow') for s in mdef['stmts'])
            else 'point_in_time', 'value': cur['value'],
            'quality': cur['quality'], 'disclosure_status': cur['disclosure_status'],
            'missing_reason': cur['missing_reason'],
            'applicable': cur['value'] is not None,
            'prev': {'period': prev_rec['period'], 'value': prev_rec['value'], 'quality': prev_rec['quality'],
                     'disclosure_status': prev_rec['disclosure_status']},
            'yoy': {'period': yoy_rec['period'], 'value': yoy_rec['value'], 'quality': yoy_rec['quality'],
                    'disclosure_status': yoy_rec['disclosure_status']},
            'trend_5y': {'status': 'ok' if trend_ok else 'partial',
                         'disclosure_status': '已披露数据' if trend_ok else '历史覆盖不足',
                         'series': series},
            'industry_percentile': pct, 'industry_sample_size': n_samples, 'industry_status': ind_status,
            'industry_note': INDUSTRY_NOTE,
            'inputs': _inputs(ctx, mdef, period),
        }
        rec['restated_after_as_of'] = _restated_involved(ctx, mdef, period)
        rec['warnings'] = []
        if rec['restated_after_as_of']:
            if rec['quality'] == 'ok':
                rec['quality'] = 'partial'
            rec['warnings'].append('更新日晚于 as_of（重述数据），数值可能包含后续重述')
        counts[rec['quality']] = counts.get(rec['quality'], 0) + 1
        groups[mdef['group']].append(rec)
        records.append(rec)
    return {
        'period': period, 'formula_version': FORMULA_VERSION, 'groups': groups,
        'restated_after_as_of': any(r['restated_after_as_of'] for r in records),
        'summary': {'total': len(records), 'ok': counts['ok'], 'partial': counts['partial'],
                    'missing': counts['missing'], 'conflict': counts['conflict'],
                    'restated': sum(1 for r in records if r['restated_after_as_of']),
                    'industry_available': sum(1 for r in records if r['industry_percentile'] is not None)},
    }


def metric_values(sels, period=None):
    """返回 {metric_key: 指标记录}，供风险规则引擎/overview 复用同一份闸门结果。"""
    res = compute(sels, period=period)
    out = {}
    for recs in res['groups'].values():
        for r in recs:
            out[r['metric_key']] = r
    return res, out
