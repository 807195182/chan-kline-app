"""统一历史时点闸门（§6.2.1）：public_information（默认）与 system_known 双模式。

全部 /api/fund/* 端点只通过本模块的 select()/select_many() 取事实行，禁止各接口自行拼过滤条件。
- public_information：announce_date IS NOT NULL AND announce_date <= as_of；若当时已有采用指针
  （adopted_at <= as_of 且 status='adopted'）则按指针选主，否则按来源优先级（source_registry.priority）
  确定性决议；多源同期核心字段不一致且无权威采用时判 conflict，不静默选边。
- system_known：在 announce_date 条件之外，还要求 fetched_at <= as_of 且存在 adopted_at <= as_of 的
  已采用指针指向该行；无当时采用指针即 missing（数据暂不可获取），不回退到优先级决议。
两模式下 announce_date IS NULL 的记录均不可见（§6.4）。

采用指针语义：
- 同一 chosen_raw_ref 以最新一条指针（adopted_at, rowid）的状态为准，撤销（追加非 adopted 状态）生效；
- 仅人工数值核对 authority（normalize.is_manual_authority）拥有最高优先级；旧版自动 authority 视同
  priority_rule，多源差异仍判 conflict；
- 人工 authority 之后出现更新的可见版本时不静默返回旧值：判 conflict 并警告「已有更新版本，需重新核对」。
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

# 旧版机构持股借用了上市公司报告公告日（source 固定、announce_date 非空）；按 §6.4 视为不可见
LEGACY_BORROWED_SOURCE = 'akshare_em:stock_institute_hold_detail'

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
        'group_cols': ('holder_id', 'seat_seq'),
        'adoption_dataset': lambda row: 'shareholder_holdings:%s:%s' % (
            row['holder_id'], row.get('_seat_seq', 0)),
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
        'group_cols': ('person_name', 'event_type', 'shares', 'price', 'seat_seq'),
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

# 席位/逐笔类事实：跨期比较按身份聚合，不使用名次；同一持有人多席按批内稳定序号区分
SEAT_DATASETS = {
    'shareholder_holdings': {
        'bucket': lambda r: (r.get('report_period'), r.get('holder_id'), r.get('source_id')),
        'seat_key': lambda r: (r.get('report_period'), r.get('holder_id')),
        'order': lambda r: (-(r.get('shares') if r.get('shares') is not None else 0.0),
                            r.get('rank') if r.get('rank') is not None else 999,
                            r.get('raw_ref') or ''),
        'group': lambda r, seq: {'holder_id': r.get('holder_id'), 'seat_seq': seq},
        'dataset_key': lambda r, seq: 'shareholder_holdings:%s:%s' % (r.get('holder_id'), seq),
        'legacy_keys': lambda r, seq: (
            'shareholder_holdings:%s' % r.get('holder_id'),
            'shareholder_holdings:%s:%s' % (r.get('holder_id'), normalize.rank_key(r.get('rank'))),
        ),
    },
    'shareholder_transactions': {
        'bucket': lambda r: (r.get('event_date'), r.get('person_name'), r.get('event_type'),
                             r.get('shares'), r.get('price'), r.get('source_id')),
        'seat_key': lambda r: (r.get('event_date'), r.get('person_name'), r.get('event_type'),
                               r.get('shares'), r.get('price')),
        'order': lambda r: (r.get('raw_ref') or '',),
        'group': lambda r, seq: {'person_name': r.get('person_name'), 'event_type': r.get('event_type'),
                                 'shares': r.get('shares'), 'price': r.get('price'), 'seat_seq': seq},
        'dataset_key': lambda r, seq: 'shareholder_transactions:%s' % normalize.txn_key(
            dict(r, seat_seq=seq)),
        'legacy_keys': lambda r, seq: (
            'shareholder_transactions:%s:%s' % (r.get('person_name'), r.get('event_type')),
            'shareholder_transactions:%s' % normalize.old_txn_key(r),
        ),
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


def _version_tag(r):
    """同一批次/版本标识（不含 raw_ref，同批多席共享同一 tag）。"""
    return ((r.get('data_version') or 1), _date10(r.get('update_date')), _date10(r.get('announce_date')),
            _date10(r.get('fetched_at')), r.get('raw_version') or '')


def _version_key(r):
    return _version_tag(r) + (r.get('raw_ref') or '',)


def _pick_latest(rows):
    return max(rows, key=_version_key)


def _pick_by_priority(rows):
    ordered = sorted(rows, key=_version_key, reverse=True)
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
    return tuple(row.get(col) for col in cfg['group_cols'])


def _skip_row(r):
    """两模式共同不可见行：公告日缺失、历史质押顶替公告日、旧版机构借用公司公告日。"""
    if r.get('announce_date') is None:
        return True
    if r.get('announce_date_status') == 'derived_snapshot':
        return True
    if r.get('source_id') == LEGACY_BORROWED_SOURCE and r.get('announce_date') is not None:
        return True
    return False


def _ver_ok(r, as_of):
    """版本时点：有 update_date 要求 <= as_of；缺 update_date 且标记重述视为晚于 as_of 的重述版。"""
    ud = _date10(r.get('update_date'))
    if ud:
        return ud <= as_of
    if r.get('is_restated'):
        return False
    return True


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
    # 同一 raw_ref 以最新一条指针（adopted_at, rowid 顺序）的状态为准，撤销生效
    latest_ptr = {}
    for i, a in enumerate(adopted_list or []):
        ref = a.get('chosen_raw_ref')
        if ref:
            latest_ptr[ref] = (i, a)
    valid = [v for ref, v in latest_ptr.items() if ref in refs]
    manual = [v for v in valid if normalize.is_manual_authority(v[1])]
    chosen_adopted = None
    authority = None
    revoked = False
    if manual:
        _, chosen_adopted = max(manual, key=lambda x: x[0])
        authority = chosen_adopted
    else:
        adopted_ptrs = [v for v in valid if v[1].get('status') == 'adopted']
        if adopted_ptrs:
            _, chosen_adopted = max(adopted_ptrs, key=lambda x: x[0])
        elif valid:
            _, chosen_adopted = max(valid, key=lambda x: x[0])
            revoked = True

    orphan_manual = [a for a in (adopted_list or []) if normalize.is_manual_authority(a)
                     and a.get('chosen_raw_ref') not in refs]
    if orphan_manual and not chosen_adopted:
        chosen = _pick_latest(rows)
        return {'status': 'conflict', 'chosen': chosen, 'candidates': _dedupe(rows), 'adopted': None,
                'authority_adopted': orphan_manual[-1], 'field_diffs': {},
                'reason': 'newer_version_after_authority', 'disclosure_status': '数据存在差异',
                'warnings': ['已有更新版本，需重新核对']}

    if chosen_adopted:
        matched = [r for r in rows if r.get('raw_ref') == chosen_adopted.get('chosen_raw_ref')]
        chosen = _pick_latest(matched)
        candidates = _dedupe(rows)
        fields = cfg['core_fields'](chosen)
        diffs = {}
        for other in [r for r in candidates if r.get('source_id') != chosen.get('source_id')]:
            diffs.update(_field_diffs(chosen, other, fields))
        if chosen_adopted.get('status') != 'adopted' or revoked:
            res = {'status': 'conflict', 'chosen': chosen, 'candidates': candidates, 'adopted': chosen_adopted,
                   'authority_adopted': authority, 'field_diffs': diffs, 'reason': 'adoption_conflict',
                   'disclosure_status': '数据存在差异',
                   'warnings': ['采用指针已撤销或处于冲突状态，需重新核对']}
            return res
        if authority:
            # 人工 authority 之后出现同源更新版本：不静默返回旧值
            newer = [r for r in rows if r.get('raw_ref') != chosen.get('raw_ref')
                     and r.get('source_id') == chosen.get('source_id')
                     and _version_tag(r) > _version_tag(chosen)]
            if newer:
                newer_row = _pick_latest(newer)
                ndiffs = dict(diffs)
                ndiffs.update(_field_diffs(chosen, newer_row, fields))
                return {'status': 'conflict', 'chosen': chosen, 'candidates': candidates,
                        'adopted': chosen_adopted, 'authority_adopted': authority,
                        'field_diffs': ndiffs, 'reason': 'newer_version_after_authority',
                        'disclosure_status': '数据存在差异',
                        'warnings': ['已有更新版本，需重新核对']}
            # 人工 authority 压过低优先级来源差异
            return {'status': 'ok', 'chosen': chosen, 'candidates': candidates, 'adopted': chosen_adopted,
                    'authority_adopted': authority, 'field_diffs': {}, 'reason': 'adopted',
                    'disclosure_status': None}
        # 非人工（priority_rule / 旧自动 authority 视同 priority_rule）：多源差异判 conflict
        if diffs:
            return {'status': 'conflict', 'chosen': chosen, 'candidates': candidates, 'adopted': chosen_adopted,
                    'authority_adopted': None, 'field_diffs': diffs, 'reason': 'multi_source_conflict',
                    'disclosure_status': '数据存在差异'}
        return {'status': 'ok', 'chosen': chosen, 'candidates': candidates, 'adopted': chosen_adopted,
                'authority_adopted': None, 'field_diffs': {}, 'reason': 'adopted', 'disclosure_status': None}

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

    仅含 adopted_at <= as_of 的指针；调用方按「人工 authority 优先、同 ref 最新状态为准」解析。
    """
    cur = conn.execute(
        "SELECT * FROM adopted_records WHERE code=? AND substr(adopted_at,1,10) <= ? "
        "ORDER BY adopted_at, rowid", (code, as_of))
    out = {}
    for row in cur.fetchall():
        d = dict(row)
        out.setdefault((d['dataset'], d['period_key']), []).append(d)
    return out


def _select_seat_dataset(conn, dataset, cfg, seat_cfg, code, as_of, mode, period_key):
    sql = ('SELECT f.*, r.priority AS _priority FROM "%s" f '
           'LEFT JOIN source_registry r ON r.source_id = f.source_id WHERE f.code = ?' % cfg['table'])
    params = [code]
    if period_key is not None:
        sql += ' AND f.%s = ?' % cfg['period_col']
        params.append(period_key)
    all_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    adopted_map = _fetch_adopted(conn, code, as_of)

    buckets = {}
    for r in all_rows:
        if _skip_row(r):
            continue
        buckets.setdefault(seat_cfg['bucket'](r), []).append(r)

    group_rows = {}
    for bkey, brows in buckets.items():
        announce_vis = [r for r in brows if _date10(r.get('announce_date')) <= as_of]
        blocked = bool(brows) and not announce_vis
        if not announce_vis:
            continue
        if mode == 'system_known':
            vis = [r for r in announce_vis if _date10(r.get('fetched_at')) <= as_of]
        else:
            vis = announce_vis
        if not vis:
            continue
        eligible = [r for r in vis if _ver_ok(r, as_of)]
        restated_only = False
        if not eligible:
            eligible = vis
            restated_only = True
        # 同一批次/同一来源只保留最新可见版本（更正后不重复计入席位；同批多席共享版本 tag）
        maxv = max(_version_tag(r) for r in eligible)
        latest_rows = [r for r in eligible if _version_tag(r) == maxv]
        latest_rows.sort(key=seat_cfg['order'])
        for seq, r in enumerate(latest_rows):
            r2 = dict(r)
            r2['_seat_seq'] = seq
            r2['_restated_only'] = restated_only
            r2['_blocked_announce'] = blocked
            group_rows.setdefault((seat_cfg['seat_key'](r2), seq), []).append(r2)

    results = []
    for (skey, seq), rows in group_rows.items():
        grp = rows[0]
        period = grp.get(cfg['period_col'])
        ds_new = seat_cfg['dataset_key'](grp, seq)
        adopted_list = list(adopted_map.get((ds_new, period), []))
        if not adopted_list:
            # 旧键回退（5b94cf0 / 8fa412b 两种格式），_resolve_group 仍用 raw_ref 校验
            seen = set()
            for r in rows:
                for lk in seat_cfg['legacy_keys'](r, seq):
                    if lk == ds_new or lk in seen:
                        continue
                    seen.add(lk)
                    adopted_list.extend(adopted_map.get((lk, period), []))
        blocked = any(r.get('_blocked_announce') for r in rows)
        res = _resolve_group(cfg, rows, adopted_list, mode, as_of, blocked)
        if res.get('chosen') and all(r.get('_restated_only') for r in rows):
            res['restated_after_as_of'] = True
        res.update({'period_key': period,
                    'group': seat_cfg['group'](grp, seq),
                    'adoption_dataset': ds_new})
        results.append(res)
    results.sort(key=lambda x: (x['period_key'] or ''), reverse=True)
    return results


def select_many(conn, dataset, code, as_of, mode, period_key=None):
    """统一时点闸门：按 (period_key, 分组) 返回可见性决议列表（倒序）。"""
    validate_mode(mode)
    cfg = DATASETS[dataset]
    if dataset in SEAT_DATASETS:
        return _select_seat_dataset(conn, dataset, cfg, SEAT_DATASETS[dataset], code, as_of, mode, period_key)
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
        if _skip_row(r):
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
        # 版本时点按来源分别筛选：某来源只有未来重述版时保留其可见版本，
        # 不因低优先级来源存在旧版而把高优先级来源整体剔除；再统一按优先级/采用指针决议。
        by_source = {}
        for r in visible:
            by_source.setdefault(r.get('source_id'), []).append(r)
        eligible = []
        restated_refs = set()
        for _sid, srows in by_source.items():
            e = [r for r in srows if _ver_ok(r, as_of)]
            if e:
                eligible.extend(e)
            else:
                eligible.extend(srows)
                for r in srows:
                    if r.get('raw_ref'):
                        restated_refs.add(r.get('raw_ref'))
        res = _resolve_group(cfg, eligible, adopted_list, mode, as_of, bool(rows) and not announce_visible)
        if res.get('chosen') and res['chosen'].get('raw_ref') in restated_refs:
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


def config_digest(obj):
    """配置规范化内容摘要（与字段顺序、空白无关；内容变则摘要变）。"""
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def input_hash(code, as_of, mode, params=None, raw_ids=(), adopted_ids=(), rule_version='',
               coverage_rule_version='', formula_version='', industry_version='',
               config_digests=None, extra=None):
    """统一输入哈希：包含 query_mode/as_of/code/参数/全部 raw_id+adopted_id/规则版本/
    估值参数与规则配置的规范化内容摘要/额外输入（如截断后 K 线摘要）。"""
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
        'config_digests': dict(sorted((config_digests or {}).items())),
        'extra': dict(sorted((extra or {}).items())),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()
