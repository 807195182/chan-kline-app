"""统一历史时点闸门（§6.2.1）：public_information（默认）与 system_known 双模式。

全部 /api/fund/* 端点只通过本模块的 select()/select_many() 取事实行，禁止各接口自行拼过滤条件。
- public_information：announce_date IS NOT NULL AND announce_date <= as_of；若当时已有采用指针
  （adopted_at <= as_of 且 status='adopted'）则按指针选主，否则按来源优先级（source_registry.priority）
  确定性决议；多源同期核心字段不一致且无权威采用时判 conflict，不静默选边。
- system_known：在 announce_date 条件之外，还要求 fetched_at <= as_of 且存在 adopted_at <= as_of 的
  已采用指针指向该行；无当时采用指针即 missing（数据暂不可获取），不回退到优先级决议。
两模式下 announce_date IS NULL 的记录均不可见（§6.4）。
"""
import hashlib
import json

from . import normalize

MODES = ('public_information', 'system_known')
DEFAULT_MODE = 'public_information'

CORE_FIELDS = {
    'income': ('TOTAL_OPERATE_INCOME', 'OPERATE_INCOME', 'OPERATE_PROFIT', 'TOTAL_PROFIT',
               'NETPROFIT', 'PARENT_NETPROFIT'),
    'balance': ('TOTAL_ASSETS', 'TOTAL_LIABILITIES', 'TOTAL_EQUITY', 'TOTAL_PARENT_EQUITY',
                'MONETARYFUNDS', 'SHARE_CAPITAL'),
    'cashflow': ('NETCASH_OPERATE', 'NETCASH_INVEST', 'NETCASH_FINANCE', 'END_CCE'),
}

DATASETS = {
    'financial_reports': {
        'table': 'financial_reports',
        'period_col': 'report_period',
        'group_cols': ('statement_type',),
        'adoption_dataset': lambda row: 'financial_reports:%s' % row['statement_type'],
        'core_fields': lambda row: CORE_FIELDS.get(row['statement_type'], ()),
    },
    'company_profiles': {
        'table': 'company_profiles',
        'period_col': 'stat_date',
        'group_cols': (),
        'adoption_dataset': lambda row: 'company_profiles',
        'core_fields': lambda row: ('share_total', 'industry'),
    },
    'shareholder_counts': {
        'table': 'shareholder_counts',
        'period_col': 'stat_date',
        'group_cols': (),
        'adoption_dataset': lambda row: 'shareholder_counts',
        'core_fields': lambda row: ('holder_count',),
    },
    'shareholder_holdings': {
        'table': 'shareholder_holdings',
        'period_col': 'report_period',
        'group_cols': ('holder_id', 'rank'),
        'adoption_dataset': lambda row: 'shareholder_holdings:%s:%s' % (
            row['holder_id'], normalize.rank_key(row.get('rank'))),
        'core_fields': lambda row: ('shares', 'ratio'),
    },
    'institutional_holdings': {
        'table': 'institutional_holdings',
        'period_col': 'report_period',
        'group_cols': ('inst_type', 'holder_id'),
        'adoption_dataset': lambda row: 'institutional_holdings:%s:%s' % (row['inst_type'], row['holder_id']),
        'core_fields': lambda row: ('shares', 'ratio'),
    },
    'shareholder_transactions': {
        'table': 'shareholder_transactions',
        'period_col': 'event_date',
        'group_cols': ('person_name', 'event_type', 'shares'),
        'adoption_dataset': lambda row: 'shareholder_transactions:%s' % normalize.txn_key(row),
        'core_fields': lambda row: ('shares', 'event_type'),
    },
    'equity_pledges': {
        'table': 'equity_pledges',
        'period_col': 'stat_date',
        'group_cols': ('holder_id',),
        'adoption_dataset': lambda row: 'equity_pledges:%s' % row['holder_id'],
        'core_fields': lambda row: ('pledge_shares', 'pledge_ratio'),
    },
    'equity_freezes': {
        'table': 'equity_freezes',
        'period_col': 'start_date',
        'group_cols': ('holder_id',),
        'adoption_dataset': lambda row: 'equity_freezes:%s' % row['holder_id'],
        'core_fields': lambda row: ('freeze_shares',),
    },
    'share_unlocks': {
        'table': 'share_unlocks',
        'period_col': 'unlock_date',
        'group_cols': ('unlock_type',),
        'adoption_dataset': lambda row: 'share_unlocks:%s' % row['unlock_type'],
        'core_fields': lambda row: ('shares',),
    },
    'financial_risks': {
        'table': 'financial_risks',
        'period_col': 'period',
        'group_cols': ('rule_id',),
        'adoption_dataset': lambda row: 'financial_risks:%s' % row['rule_id'],
        'core_fields': lambda row: ('level',),
    },
}


def validate_mode(mode):
    if mode not in MODES:
        raise ValueError('mode 必须为 public_information 或 system_known')
    return mode


def _date10(v):
    return (v or '')[:10]


def _value_differs(a, b):
    if a is None or b is None:
        return a is not b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) > 1e-6 * max(1.0, abs(a), abs(b))
    return a != b


def _field_diffs(chosen, other, fields):
    try:
        a = json.loads(chosen.get('items_json') or '{}') if 'items_json' in chosen else chosen
        b = json.loads(other.get('items_json') or '{}') if 'items_json' in other else other
    except (ValueError, TypeError):
        return {}
    if not isinstance(a, dict) or not isinstance(b, dict):
        return {}
    diffs = {}
    for k in fields:
        if k in a and k in b and _value_differs(a[k], b[k]):
            diffs[k] = [a[k], b[k]]
    return diffs


def _pick_latest(rows):
    return max(rows, key=lambda r: ((r.get('data_version') or 1), _date10(r.get('announce_date')),
                                    r.get('raw_version') or ''))


def _pick_by_priority(rows):
    ordered = sorted(rows, key=lambda r: ((r.get('data_version') or 1), _date10(r.get('announce_date')),
                                          r.get('raw_version') or ''), reverse=True)
    return min(ordered, key=lambda r: r.get('_priority') if r.get('_priority') is not None else 99)


def collect_refs(obj, raw_ids=None, adopted_ids=None):
    """递归收集响应/结果中的 raw_ref 与 adopted_id，供 input_hash 使用。"""
    if raw_ids is None:
        raw_ids, adopted_ids = set(), set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == 'raw_ref' and isinstance(v, str) and v:
                raw_ids.add(v)
            elif k == 'adopted_id' and isinstance(v, str) and v:
                adopted_ids.add(v)
            else:
                collect_refs(v, raw_ids, adopted_ids)
    elif isinstance(obj, (list, tuple)):
        for x in obj:
            collect_refs(x, raw_ids, adopted_ids)
    return raw_ids, adopted_ids


def _group_id(cfg, row):
    key = []
    for col in cfg['group_cols']:
        key.append(row.get(col))
    return tuple(key)


def _resolve_group(cfg, rows, adopted_list, mode, as_of, has_blocked_announce):
    """rows 已按模式与版本预过滤（announce_date 可见、SK 另含 fetched_at 可见、update_date<=as_of 优先）。"""
    if not rows:
        if mode == 'system_known':
            return {'status': 'missing', 'chosen': None, 'candidates': [], 'adopted': None,
                    'authority_adopted': None, 'field_diffs': {}, 'reason': 'no_adoption',
                    'disclosure_status': '数据暂不可获取'}
        if has_blocked_announce:
            return {'status': 'missing', 'chosen': None, 'candidates': [], 'adopted': None,
                    'authority_adopted': None, 'field_diffs': {}, 'reason': 'announce_after_as_of',
                    'disclosure_status': '该期未披露'}
        return {'status': 'missing', 'chosen': None, 'candidates': [], 'adopted': None,
                'authority_adopted': None, 'field_diffs': {}, 'reason': 'no_data',
                'disclosure_status': '数据暂不可获取'}

    refs = {r.get('raw_ref') for r in rows}
    adopted_row = None
    if adopted_list:
        auth = [a for a in adopted_list if a.get('adoption_basis') == 'authority'
                and a.get('status') == 'adopted' and a.get('chosen_raw_ref') in refs]
        if auth:
            adopted_row = auth[-1]
        else:
            for cand in reversed(adopted_list):
                if cand.get('chosen_raw_ref') in refs:
                    adopted_row = cand
                    break
    if adopted_row:
        matched = [r for r in rows if r.get('raw_ref') == adopted_row.get('chosen_raw_ref')]
        chosen = _pick_latest(matched)
        candidates = _dedupe(rows)
        fields = cfg['core_fields'](chosen)
        diffs = {}
        for other in [r for r in candidates if r.get('source_id') != chosen.get('source_id')]:
            diffs.update(_field_diffs(chosen, other, fields))
        authority = None
        for a in adopted_list:
            if a.get('adoption_basis') == 'authority' and a.get('status') == 'adopted' \
                    and a.get('chosen_raw_ref') == chosen.get('raw_ref'):
                authority = a
        if adopted_row.get('status') != 'adopted':
            return {'status': 'conflict', 'chosen': chosen, 'candidates': candidates, 'adopted': adopted_row,
                    'authority_adopted': authority, 'field_diffs': diffs, 'reason': 'adoption_conflict',
                    'disclosure_status': '数据存在差异'}
        if diffs and adopted_row.get('adoption_basis') != 'authority':
            return {'status': 'conflict', 'chosen': chosen, 'candidates': candidates, 'adopted': adopted_row,
                    'authority_adopted': authority, 'field_diffs': diffs, 'reason': 'multi_source_conflict',
                    'disclosure_status': '数据存在差异'}
        return {'status': 'ok', 'chosen': chosen, 'candidates': candidates, 'adopted': adopted_row,
                'authority_adopted': authority, 'field_diffs': {}, 'reason': 'adopted',
                'disclosure_status': None}

    if mode == 'system_known':
        return {'status': 'missing', 'chosen': None, 'candidates': _dedupe(rows), 'adopted': None,
                'authority_adopted': None, 'field_diffs': {}, 'reason': 'no_adoption',
                'disclosure_status': '数据暂不可获取'}

    chosen = _pick_by_priority(rows)
    others = [r for r in _dedupe(rows) if r.get('source_id') != chosen.get('source_id')]
    fields = cfg['core_fields'](chosen)
    for other in others:
        diffs = _field_diffs(chosen, other, fields)
        if diffs:
            return {'status': 'conflict', 'chosen': chosen, 'candidates': _dedupe(rows), 'adopted': None,
                    'authority_adopted': None, 'field_diffs': diffs, 'reason': 'multi_source_conflict',
                    'disclosure_status': '数据存在差异'}
    return {'status': 'ok', 'chosen': chosen, 'candidates': _dedupe(rows), 'adopted': None,
            'authority_adopted': None, 'field_diffs': {}, 'reason': 'priority_rule', 'disclosure_status': None}


def _dedupe(rows):
    seen, out = set(), []
    for r in rows:
        key = r.get('raw_ref')
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _fetch_adopted(conn, code, as_of):
    """返回 {(adoption_dataset, period_key): [adopted_row(dict), ...]}（按 adopted_at, rowid 升序）。

    仅含 adopted_at <= as_of 的指针；调用方按「authority 优先、否则取最新匹配」解析。
    """
    cur = conn.execute(
        "SELECT * FROM adopted_records WHERE code=? AND substr(adopted_at,1,10) <= ? "
        "ORDER BY adopted_at, rowid", (code, as_of))
    out = {}
    for row in cur.fetchall():
        d = dict(row)
        out.setdefault((d['dataset'], d['period_key']), []).append(d)
    return out


def select_many(conn, dataset, code, as_of, mode, period_key=None):
    """统一时点闸门：按 (period_key, group_cols) 分组返回可见性决议列表（倒序）。"""
    validate_mode(mode)
    cfg = DATASETS[dataset]
    sql = ('SELECT f.*, r.priority AS _priority FROM "%s" f '
           'LEFT JOIN source_registry r ON r.source_id = f.source_id WHERE f.code = ?' % cfg['table'])
    params = [code]
    if period_key is not None:
        sql += ' AND f.%s = ?' % cfg['period_col']
        params.append(period_key)
    all_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    adopted_map = _fetch_adopted(conn, code, as_of)

    groups = {}
    for r in all_rows:
        if r.get('announce_date') is None:
            continue
        # 历史遗留：旧版质押用 stat_date 顶替公告日（derived_snapshot），按 §6.4 不得进入可见视图
        if r.get('announce_date_status') == 'derived_snapshot':
            continue
        key = (r.get(cfg['period_col']),) + _group_id(cfg, r)
        groups.setdefault(key, []).append(r)

    results = []
    for key, rows in groups.items():
        period = key[0]
        grp = rows[0]
        adoption_ds = cfg['adoption_dataset'](grp)
        adopted_list = adopted_map.get((adoption_ds, period), [])
        announce_visible = [r for r in rows if _date10(r.get('announce_date')) <= as_of]
        if mode == 'system_known':
            visible = [r for r in announce_visible if _date10(r.get('fetched_at')) <= as_of]
        else:
            visible = announce_visible
        # 版本时点：有 update_date 不晚于 as_of 的版本时只在这些版本中选；只有重述版时选它并标 restated_after_as_of
        eligible = [r for r in visible
                    if not _date10(r.get('update_date')) or _date10(r.get('update_date')) <= as_of]
        restated_only = bool(visible) and not eligible
        if restated_only:
            eligible = visible
        res = _resolve_group(cfg, eligible, adopted_list, mode, as_of, bool(rows) and not announce_visible)
        if res.get('chosen') and restated_only:
            res['restated_after_as_of'] = True
        res.update({'period_key': period,
                    'group': {c: grp.get(c) for c in cfg['group_cols']},
                    'adoption_dataset': adoption_ds})
        results.append(res)
    results.sort(key=lambda x: (x['period_key'] or ''), reverse=True)
    return results


def select(conn, dataset, code, as_of, mode, period_key):
    """单组取数；period_key 必填。"""
    res = select_many(conn, dataset, code, as_of, mode, period_key=period_key)
    if not res:
        return {'status': 'missing', 'chosen': None, 'candidates': [], 'adopted': None, 'field_diffs': {},
                'reason': 'no_data', 'disclosure_status': '数据暂不可获取',
                'period_key': period_key, 'group': {}, 'adoption_dataset': dataset}
    return res[0]


def input_hash(code, as_of, mode, params=None, raw_ids=(), adopted_ids=(), rule_version='',
               coverage_rule_version='', formula_version='', industry_version=''):
    """统一输入哈希：必须包含 query_mode/as_of/code/参数/引用 raw_id+adopted_id/规则版本。"""
    validate_mode(mode)
    payload = {
        'code': code,
        'as_of': as_of,
        'query_mode': mode,
        'params': params or {},
        'raw_ids': sorted(str(x) for x in raw_ids),
        'adopted_ids': sorted(str(x) for x in adopted_ids),
        'rule_version': rule_version or '',
        'coverage_rule_version': coverage_rule_version or '',
        'formula_version': formula_version or '',
        'industry_version': industry_version or '',
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()
