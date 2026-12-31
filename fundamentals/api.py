"""只读 /api/fund/* 路由处理（19 个端点，仅标准库顶层依赖，导入零副作用）。

由 fundamentals.guard.dispatch 延迟加载调用；handle 单一顶层 try/except/finally 并只调用一次 send。
所有事实取数统一走 fundamentals.timegate（§6.2.1 双历史模式），不在此处另写过滤规则。
"""
import json
import os
import re
import sqlite3
import time
from datetime import datetime

from . import coverage, industry, metrics, risks, store, timegate

CODE_RE = re.compile(r'^\d{6}$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
STATEMENTS = ('income', 'balance', 'cashflow')
CACHE_TTL = 60.0
STALE_TTL = 600.0
REQUEST_BUDGET = 0.45

ROUTES = {
    '/api/fund/overview': 'overview',
    '/api/fund/reports': 'reports',
    '/api/fund/metrics': 'metrics',
    '/api/fund/risks': 'risks',
    '/api/fund/shareholders/count': 'sh_count',
    '/api/fund/shareholders/top': 'sh_top',
    '/api/fund/shareholders/institutions': 'sh_institutions',
    '/api/fund/shareholders/events': 'sh_events',
    '/api/fund/shareholders/concentration': 'sh_concentration',
    '/api/fund/shareholders/pledge': 'sh_pledge',
    '/api/fund/shareholders/unlocks': 'sh_unlocks',
    '/api/fund/shareholders/profile': 'sh_profile',
    '/api/fund/industry': 'industry',
    '/api/fund/forecast': 'forecast',
    '/api/fund/valuation': 'valuation',
    '/api/fund/score': 'score',
    '/api/fund/link': 'link',
    '/api/fund/report': 'report',
    '/api/fund/status': 'status',
}

PENDING_STAGE = {
    'industry': ('阶段四（行业横向比较）', 'industry_not_implemented'),
    'forecast': ('阶段五（盈利预测与估值）', 'forecast_not_implemented'),
    'valuation': ('阶段五（盈利预测与估值）', 'valuation_not_implemented'),
    'score': ('阶段六（综合评分）', 'score_not_implemented'),
    'link': ('阶段六（技术面联动）', 'link_not_implemented'),
    'report': ('阶段七（前端集成与研究报告）', 'report_not_implemented'),
}

_CACHE = {}
_LOCK = None


class _BadRequest(Exception):
    pass


def _lock():
    global _LOCK
    if _LOCK is None:
        import threading
        _LOCK = threading.Lock()
    return _LOCK


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def _valid_date(s):
    if not DATE_RE.match(s or ''):
        return False
    try:
        datetime.strptime(s, '%Y-%m-%d')
        return True
    except ValueError:
        return False


def _param(one, key, default=''):
    return (one(key, default) or '').strip()


def _code(one, required=True):
    v = _param(one, 'code')
    if not v:
        if required:
            raise _BadRequest('缺少参数 code')
        return None
    if not CODE_RE.match(v):
        raise _BadRequest('code 必须为 6 位数字')
    return v


def _as_of(one):
    v = _param(one, 'as_of')
    if not v:
        return _today()
    if not _valid_date(v):
        raise _BadRequest('as_of 必须为合法日期 YYYY-MM-DD')
    return v


def _mode(one):
    v = _param(one, 'mode') or timegate.DEFAULT_MODE
    if v not in timegate.MODES:
        raise _BadRequest('mode 必须为 public_information 或 system_known')
    return v


def _opt_enum(one, key, allowed, default=''):
    v = _param(one, key) or default
    if v and v not in allowed:
        raise _BadRequest('%s 取值非法' % key)
    return v


def _meta_template():
    return {
        'provider_key': None, 'source_id': None, 'fetch_run_id': None, 'source_record_id': None,
        'raw_ref': None, 'raw_version': None, 'adopted_id': None, 'data_version': None,
        'normalize_version': None, 'formula_version': None, 'announce_date': None,
        'announce_date_status': None, 'visibility': None, 'fetched_at': None,
        'quality': 'ok', 'stale': False, 'disclosure_status': '已披露数据',
        'data_coverage': None, 'input_hash': None, 'warnings': [],
    }


def _envelope(code, as_of, mode, data=None, meta=None, ok=True, error=None):
    m = _meta_template()
    if meta:
        m.update(meta)
    out = {
        'ok': bool(ok), 'code': code, 'as_of': as_of, 'query_mode': mode,
        'data': data if data is not None else {},
        'meta': m,
    }
    if error:
        out['error'] = error
    return out


def _err(message, quality='error', warnings=None, code=None, as_of=None, mode=None,
         disclosure='数据暂不可获取', status=500):
    m = {'quality': quality, 'disclosure_status': disclosure, 'warnings': list(warnings or [])}
    return _envelope(code, as_of, mode, {}, m, ok=False, error=message), status


def _provenance(sel):
    row = sel.get('chosen') or {}
    adopted = sel.get('adopted') or {}
    m = _meta_template()
    m.update({
        'provider_key': row.get('provider_key'), 'source_id': row.get('source_id'),
        'fetch_run_id': row.get('fetch_run_id'), 'source_record_id': row.get('source_record_id'),
        'raw_ref': row.get('raw_ref'), 'raw_version': row.get('raw_version'),
        'adopted_id': adopted.get('adopted_id') or row.get('adopted_id'),
        'data_version': row.get('data_version'), 'normalize_version': row.get('normalize_version'),
        'formula_version': row.get('formula_version'), 'announce_date': row.get('announce_date'),
        'announce_date_status': row.get('announce_date_status'),
        'visibility': 'visible' if row else 'blocked', 'fetched_at': row.get('fetched_at'),
    })
    status = sel.get('status')
    if not row:
        m['quality'] = 'missing'
        m['disclosure_status'] = sel.get('disclosure_status') or '数据暂不可获取'
        return m
    if status == 'conflict':
        m['quality'] = 'conflict'
        m['disclosure_status'] = '数据存在差异'
        m['warnings'].append('数据存在差异')
        m['conflict_fields'] = sorted((sel.get('field_diffs') or {}).keys())
    elif sel.get('disclosure_status'):
        m['quality'] = row.get('quality_status') or 'partial'
        m['disclosure_status'] = sel['disclosure_status']
    else:
        m['quality'] = row.get('quality_status') or 'ok'
        m['disclosure_status'] = row.get('disclosure_status') or '已披露数据'
    if sel.get('restated_after_as_of'):
        m['warnings'].append('更新日晚于 as_of（重述数据），数值可能包含后续重述')
        if m['quality'] == 'ok':
            m['quality'] = 'partial'
    return m


def _db_stamp():
    p = store.db_path()
    parts = []
    for q in (p, p + '-wal'):
        try:
            st = os.stat(q)
            parts.append((st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append(None)
    return tuple(parts)


def _cache_lookup(base_key, stamp=None, allow_stale=False):
    with _lock():
        ent = _CACHE.get(base_key)
    if not ent:
        return None
    age = time.monotonic() - ent['ts']
    if allow_stale:
        return ent['payload'] if age <= STALE_TTL else None
    if ent['stamp'] != stamp or age > CACHE_TTL:
        return None
    return ent['payload']


def _cache_put(base_key, stamp, payload):
    with _lock():
        if len(_CACHE) > 256:
            _CACHE.clear()
        _CACHE[base_key] = {'ts': time.monotonic(), 'stamp': stamp, 'payload': payload}


class _DbBusy(Exception):
    pass


class _DbMissing(Exception):
    pass


def _open_ro():
    p = store.db_path()
    if not os.path.exists(p):
        raise _DbMissing('database missing')
    conn = store.connect(p, readonly=True)
    deadline = time.monotonic() + REQUEST_BUDGET
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2000)
    return conn


def _stale_or_503(base_key, missing):
    stale = _cache_lookup(base_key, allow_stale=True)
    if stale is not None:
        import copy
        out = copy.deepcopy(stale)
        out['meta']['stale'] = True
        for w in ('db_busy_timeout', 'stale_cache_used'):
            if w not in out['meta']['warnings']:
                out['meta']['warnings'].append(w)
        return out, 200
    return _err('数据库暂不可用（' + ('库文件缺失' if missing else '繁忙或超时') + '）',
                quality='missing' if missing else 'error', warnings=['db_busy_timeout'],
                disclosure='数据暂不可获取', status=503)


def _query_rows(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _items(row):
    try:
        v = json.loads((row or {}).get('items_json') or '{}')
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _open_conflict_ids(conn, code, statement, period):
    rows = conn.execute(
        "SELECT conflict_id FROM source_conflicts WHERE code=? AND dataset=? AND period_key=? "
        "AND resolution_status='open' ORDER BY created_at, conflict_id",
        (code, 'financial_reports:%s' % statement, period)).fetchall()
    return [r['conflict_id'] for r in rows]


def _handle_reports(conn, code, as_of, mode, one):
    statement = _opt_enum(one, 'statement', STATEMENTS)
    start = _param(one, 'start')
    end = _param(one, 'end')
    for k, v in (('start', start), ('end', end)):
        if v and not _valid_date(v):
            raise _BadRequest('%s 必须为合法日期 YYYY-MM-DD' % k)
    if start and end and start > end:
        raise _BadRequest('start 不能晚于 end')
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    statements = {st: [] for st in STATEMENTS}
    visible_count = 0
    any_conflict = False
    for sel in sels:
        st = sel['group'].get('statement_type')
        period = sel['period_key']
        if statement and st != statement:
            continue
        if start and period and period < start:
            continue
        if end and period and period > end:
            continue
        if sel['status'] == 'conflict' and sel.get('chosen'):
            any_conflict = True
            row = sel['chosen']
            candidates = [{
                'source_id': c.get('source_id'), 'provider_key': c.get('provider_key'),
                'raw_ref': c.get('raw_ref'), 'announce_date': c.get('announce_date'),
                'update_date': c.get('update_date'), 'data_version': c.get('data_version'),
                'items': _items(c),
            } for c in (sel.get('candidates') or [])]
            cids = _open_conflict_ids(conn, code, st, period)
            statements.setdefault(st, []).append({
                'report_period': period, 'report_type': row.get('report_type'),
                'currency': row.get('currency'), 'update_date': row.get('update_date'),
                'is_restated': bool(row.get('is_restated')), 'status': 'conflict', 'quality': 'conflict',
                'items': _items(row), 'candidates': candidates,
                'field_diffs': sel.get('field_diffs') or {},
                'conflict_id': cids[0] if cids else None, 'conflict_ids': cids,
                'meta': _provenance(sel),
            })
            continue
        if sel['status'] != 'ok' or not sel.get('chosen'):
            entry = {'report_period': period, 'status': sel['status'], 'quality': sel['status'],
                     'disclosure_status': sel.get('disclosure_status') or '数据暂不可获取',
                     'meta': _provenance(sel)}
            statements.setdefault(st, []).append(entry)
            continue
        row = sel['chosen']
        meta = _provenance(sel)
        statements.setdefault(st, []).append({
            'report_period': period, 'report_type': row.get('report_type'),
            'currency': row.get('currency'), 'update_date': row.get('update_date'),
            'is_restated': bool(row.get('is_restated')), 'items': _items(row),
            'candidates_count': len(sel.get('candidates') or []), 'meta': meta,
        })
        visible_count += 1
    data = {'statements': statements}
    meta = {'data_coverage': coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)}
    if any_conflict:
        meta.update({'quality': 'conflict', 'disclosure_status': '数据存在差异', 'warnings': ['数据存在差异']})
    elif visible_count == 0:
        missing_reason = next((s.get('disclosure_status') for s in sels if s['status'] == 'missing'), None)
        meta.update({'quality': 'missing', 'disclosure_status': missing_reason or '数据暂不可获取'})
        return _envelope(code, as_of, mode, data, meta, ok=False, error='无可见报表数据'), 200
    elif any(s['status'] == 'missing' for s in sels):
        meta['quality'] = 'partial'
    else:
        meta['quality'] = 'ok'
        meta['disclosure_status'] = '已披露数据'
    return _envelope(code, as_of, mode, data, meta), 200


def _handle_overview(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    company = conn.execute('SELECT * FROM companies WHERE code=?', (code,)).fetchone()
    cov = coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)
    data = {'company': dict(company) if company else None, 'latest_period': None,
            'summary': {}, 'summary_quality': {}, 'risks': {'max_level': None, 'count': 0, 'findings': []}}
    warnings = []
    mres, by_key = metrics.metric_values(sels)
    latest = mres.get('period')
    any_conflict = any(s['status'] == 'conflict' for s in sels)
    if latest:
        data['latest_period'] = latest
        sel_map = {(s['group'].get('statement_type'), s['period_key']): s for s in sels if s['status'] == 'ok'}
        mapping = {'revenue': ('income', 'TOTAL_OPERATE_INCOME'),
                   'net_profit_parent': ('income', 'PARENT_NETPROFIT'),
                   'net_profit': ('income', 'NETPROFIT'),
                   'operating_profit': ('income', 'OPERATE_PROFIT'),
                   'total_assets': ('balance', 'TOTAL_ASSETS'),
                   'total_liabilities': ('balance', 'TOTAL_LIABILITIES'),
                   'total_equity': ('balance', 'TOTAL_EQUITY'),
                   'operating_cashflow': ('cashflow', 'NETCASH_OPERATE')}
        summary, summary_quality = {}, {}
        for field, (st, item_key) in mapping.items():
            sel = sel_map.get((st, latest))
            val = None
            if sel and sel.get('chosen'):
                try:
                    val = json.loads(sel['chosen'].get('items_json') or '{}').get(item_key)
                except ValueError:
                    val = None
            summary[field] = val
            summary_quality[field] = {'quality': 'ok' if val is not None else 'missing',
                                      'disclosure_status': '已披露数据' if val is not None else '该期未披露'}
            if val is None:
                warnings.append('%s：该期未披露或缺失' % field)
        for mk in ('gross_margin', 'net_margin', 'roe', 'roa', 'debt_ratio', 'current_ratio'):
            rec = by_key.get(mk)
            summary[mk] = rec['value'] if rec else None
            summary_quality[mk] = {'quality': rec['quality'] if rec else 'missing',
                                   'disclosure_status': rec['disclosure_status'] if rec else '数据暂不可获取'}
            if rec and rec['value'] is None:
                warnings.append('%s：%s' % (mk, rec['missing_reason'] or rec['disclosure_status']))
        sh_sels = timegate.select_many(conn, 'shareholder_counts', code, as_of, mode)
        sh_ok = [x for x in sh_sels if x['status'] == 'ok' and x.get('chosen')]
        if sh_ok:
            summary['shareholder_count'] = sh_ok[0]['chosen'].get('holder_count')
            summary_quality['shareholder_count'] = {
                'quality': 'ok' if sh_ok[0]['chosen'].get('holder_count') is not None else 'missing',
                'disclosure_status': '已披露数据' if sh_ok[0]['chosen'].get('holder_count') is not None else '该期未披露',
                'stat_date': sh_ok[0]['period_key']}
        else:
            summary['shareholder_count'] = None
            summary_quality['shareholder_count'] = {'quality': 'missing', 'disclosure_status': '数据暂不可获取'}
        for key, label in (('institution_ratio', '机构持股比例（阶段四）'),
                           ('total_score', '综合评分（阶段六）')):
            summary[key] = None
            summary_quality[key] = {'quality': 'missing', 'disclosure_status': '数据暂不可获取'}
            warnings.append(label + '尚未实现')
        data['summary'] = summary
        data['summary_quality'] = summary_quality
        rres = risks.evaluate(list(by_key.values()), period=latest)
        data['risks'] = {'rule_version': rres['rule_version'], 'max_level': rres['max_level'],
                         'count': len(rres['findings']), 'findings': rres['findings']}
        if rres['skipped_rules']:
            warnings.append('部分风险规则因指标缺失未评估：%d 条' % len(rres['skipped_rules']))
        if any_conflict:
            warnings.insert(0, '数据存在差异：冲突字段已排除出指标计算')
        meta = {'quality': 'conflict' if any_conflict else 'partial',
                'disclosure_status': '数据存在差异' if any_conflict else '已披露数据',
                'warnings': warnings, 'data_coverage': cov}
        return _envelope(code, as_of, mode, data, meta, ok=True), 200
    warnings.append('数据暂不可获取：截至 as_of 无可见财务数据')
    meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取',
            'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=False, error='无可见财务数据'), 200


def _handle_metrics(conn, code, as_of, mode, one):
    group = _opt_enum(one, 'group', metrics.GROUPS)
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    res = metrics.compute(sels, group=group)
    if res.get('period'):
        industry.attach_industry(conn, code, res, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)
    any_conflict = any(s['status'] == 'conflict' for s in sels)
    if res['period'] is None:
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取',
                'warnings': ['截至 as_of 无可计算财务数据'], 'data_coverage': cov}
        return _envelope(code, as_of, mode, res, meta, ok=False, error='无可见财务数据'), 200
    summ = res['summary']
    warnings, labels = [], {}
    for recs in res['groups'].values():
        for r in recs:
            if r['quality'] != 'ok':
                labels.setdefault(r['disclosure_status'], []).append(r['metric_key'])
    for lab, keys in labels.items():
        warnings.append('%s：%d 项指标（如 %s）' % (lab, len(keys), keys[0]))
    if summ['industry_available'] == 0:
        warnings.append('行业分位：' + metrics.INDUSTRY_NOTE)
    if any_conflict:
        warnings.insert(0, '数据存在差异：冲突字段已排除出指标计算')
    computable = summ['ok'] + summ['partial']
    if any_conflict:
        quality, disc = 'conflict', '数据存在差异'
    elif summ['ok'] == summ['total']:
        quality, disc = 'ok', '已披露数据'
    elif computable > 0:
        quality, disc = 'partial', '已披露数据'
    else:
        quality, disc = 'missing', (next(iter(labels)) if labels else '数据暂不可获取')
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    ok = computable > 0
    return _envelope(code, as_of, mode, res, meta, ok=ok, error=None if ok else '所有指标均不可计算'), 200


def _handle_risks(conn, code, as_of, mode, one):
    level = _opt_enum(one, 'level', ('normal', 'watch', 'medium', 'high'))
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)
    mres, by_key = metrics.metric_values(sels)
    cfg = risks.load_config()
    if not mres.get('period') or not by_key:
        data = {'period': None, 'rule_version': cfg['rule_version'], 'max_level': None,
                'findings': [], 'findings_total': 0, 'evaluated_rules': 0,
                'skipped_rules': [], 'rules_total': len(cfg['rules'])}
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取',
                'warnings': ['截至 as_of 无可评估财务数据'], 'data_coverage': cov}
        return _envelope(code, as_of, mode, data, meta, ok=False, error='无可见财务数据'), 200
    res = risks.evaluate(list(by_key.values()), cfg, period=mres['period'])
    all_findings = res['findings']
    res['findings_total'] = len(all_findings)
    warnings = []
    any_conflict = any(s['status'] == 'conflict' for s in sels)
    if level:
        res['findings'] = [f for f in all_findings if f['level'] == level]
        res['filter_level'] = level
    if res['skipped_rules']:
        warnings.append('部分规则因指标缺失未评估：%d 条' % len(res['skipped_rules']))
    if any_conflict:
        warnings.append('数据存在差异：存在多源冲突记录，相关字段未参与规则评估')
    if not all_findings:
        warnings.append('规则评估未触发风险事项' if res['evaluated_rules'] else '全部风险规则因指标缺失未评估')
    if any_conflict:
        quality, disc = 'conflict', '数据存在差异'
    elif res['evaluated_rules'] == 0:
        quality, disc = 'missing', '数据暂不可获取'
    elif res['skipped_rules']:
        quality, disc = 'partial', '已披露数据'
    else:
        quality, disc = 'ok', '已披露数据'
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    ok = res['evaluated_rules'] > 0
    return _envelope(code, as_of, mode, res, meta, ok=ok,
                     error=None if ok else '全部风险规则因指标缺失未评估'), 200


def _classify_change(cur_shares, prev_shares):
    if cur_shares is None:
        return None
    if prev_shares is None:
        return 'new'
    if abs(cur_shares - prev_shares) <= 1e-6 * max(1.0, abs(prev_shares)):
        return 'unchanged'
    return 'increase' if cur_shares > prev_shares else 'decrease'


def _sels_by_period(sels):
    out = {}
    for s in sels:
        out.setdefault(s['period_key'], []).append(s)
    return out


def _handle_sh_count(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'shareholder_counts', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    series, conflicts = [], 0
    for s in sorted(sels, key=lambda x: x['period_key'] or ''):
        if s['status'] == 'conflict':
            conflicts += 1
            row = s.get('chosen') or {}
            series.append({'stat_date': s['period_key'], 'status': 'conflict', 'quality': 'conflict',
                           'disclosure_status': '数据存在差异', 'holder_count': row.get('holder_count'),
                           'field_diffs': s.get('field_diffs') or {}, 'meta': _provenance(s)})
            continue
        if s['status'] != 'ok' or not s.get('chosen'):
            series.append({'stat_date': s['period_key'], 'status': s['status'], 'quality': s['status'],
                           'disclosure_status': s.get('disclosure_status') or '数据暂不可获取',
                           'meta': _provenance(s)})
            continue
        row = s['chosen']
        series.append({
            'stat_date': s['period_key'], 'holder_count': row.get('holder_count'),
            'avg_shares': row.get('avg_shares'), 'avg_mkt_value': row.get('avg_mkt_value'),
            'mkt_value_date': row.get('mkt_value_date'), 'mkt_value_basis': row.get('mkt_value_basis'),
            'total_shares': row.get('total_shares'), 'share_change_reason': row.get('share_change_reason'),
            'status': 'ok', 'quality': 'ok', 'meta': _provenance(s),
        })
    prev = None
    for item in series:
        if item.get('holder_count') is not None and prev is not None:
            item['holder_change'] = item['holder_count'] - prev
            item['holder_change_pct'] = round(item['holder_change'] / prev * 100.0, 4) if prev else None
        else:
            item['holder_change'] = None
            item['holder_change_pct'] = None
        if item.get('holder_count') is not None:
            prev = item['holder_count']
    ok_items = [x for x in series if x['status'] == 'ok' and x.get('holder_count') is not None]
    warnings = ['口径声明：股东户数变化仅反映持股分散度，不等于主力吸筹或出货']
    if 0 < len(ok_items) < 3:
        warnings.append('股东户数可见期数不足（%d 期），不做趋势判断' % len(ok_items))
    data = {'series': series, 'periods': len(ok_items), 'latest': ok_items[-1] if ok_items else None,
            'trend_ready': len(ok_items) >= 3, 'trend_note': '可见期数≥3 方可做跨期趋势参考'}
    if conflicts:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif ok_items:
        quality = 'partial' if (len(ok_items) < len(sels) or len(ok_items) < 3) else 'ok'
        disc, ok = ('已披露数据' if quality == 'ok' else '历史覆盖不足'), True
    else:
        quality = 'missing'
        disc = next((x.get('disclosure_status') for x in sels if x.get('disclosure_status')), '数据暂不可获取')
        ok = False
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok,
                     error=None if ok else '无可见股东户数数据'), 200


def _handle_sh_top(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'shareholder_holdings', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    by_period = _sels_by_period(sels)
    out, prev_map = [], None
    any_conflict, ok_periods = False, 0
    for p in sorted(by_period):
        plist = by_period[p]
        holders, conflicts = [], 0
        for s in plist:
            if s['status'] == 'conflict':
                conflicts += 1
                any_conflict = True
            row = s.get('chosen') or {}
            if s['status'] not in ('ok', 'conflict') or not row:
                continue
            holders.append({
                'holder_id': s['group'].get('holder_id'), 'rank': row.get('rank'),
                'name': row.get('name_as_reported'), 'shares': row.get('shares'), 'ratio': row.get('ratio'),
                'holding_change': row.get('holding_change'), 'status': s['status'], 'meta': _provenance(s),
            })
        holders.sort(key=lambda h: (h['rank'] if h['rank'] is not None else 999, -(h['shares'] or 0)))
        cur_map = {h['holder_id']: h for h in holders}
        counts = {'new': 0, 'exit': 0, 'increase': 0, 'decrease': 0, 'unchanged': 0}
        exited = []
        if prev_map is not None:
            for h in holders:
                prev = prev_map.get(h['holder_id'])
                c = _classify_change(h['shares'], prev['shares'] if prev else None)
                h['classify'] = c
                if prev and h['shares'] is not None and prev.get('shares') is not None:
                    h['shares_change'] = h['shares'] - prev['shares']
                    h['shares_change_pct'] = round(h['shares_change'] / prev['shares'] * 100.0, 4) \
                        if prev['shares'] else None
                else:
                    h['shares_change'], h['shares_change_pct'] = None, None
                if c:
                    counts[c] = counts.get(c, 0) + 1
            exited = [{'holder_id': hid, 'name': v['name'], 'shares': v['shares']}
                      for hid, v in prev_map.items() if hid not in cur_map]
            counts['exit'] = len(exited)
        else:
            for h in holders:
                h['classify'], h['shares_change'], h['shares_change_pct'] = None, None, None
        ok_here = any(s['status'] == 'ok' for s in plist)
        if ok_here and not conflicts:
            ok_periods += 1
        if ok_here:
            prev_map = {h['holder_id']: h for h in holders if h['shares'] is not None}
        out.append({
            'report_period': p, 'status': 'conflict' if conflicts else ('ok' if ok_here else plist[0]['status']),
            'announce_date': holders[0]['meta'].get('announce_date') if holders else None,
            'holders': holders, 'holders_count': len(holders), 'seats_expected': 10,
            'seats_note': '公告口径列示席位，不足 10 席按公告口径' if len(holders) < 10 else None,
            'changes': counts, 'exited': exited,
        })
    warnings = ['增减持/新进退出按实际持股数跨期比较，不按排名推断；身份未确认合并的按原始名称口径']
    if out and all(o['holders_count'] == 0 for o in out):
        warnings.append('该期十大股东未公告或不可见')
    data = {'periods': out, 'latest_period': out[-1]['report_period'] if out else None}
    if any_conflict:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif ok_periods:
        quality = 'ok' if ok_periods == len(out) else 'partial'
        disc, ok = '已披露数据', True
    else:
        quality = 'missing'
        disc = '数据暂不可获取'
        ok = False
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None if ok else '无可见十大股东数据'), 200


def _handle_sh_institutions(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'institutional_holdings', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    by_period = _sels_by_period(sels)
    out, prev_totals = [], {}
    any_conflict, ok_periods = False, 0
    for p in sorted(by_period):
        plist = by_period[p]
        groups = {}
        for s in plist:
            if s['status'] == 'conflict':
                any_conflict = True
            row = s.get('chosen') or {}
            if s['status'] not in ('ok', 'conflict') or not row:
                continue
            t = s['group'].get('inst_type') or '未分类'
            g = groups.setdefault(t, {'inst_type': t, 'holders': 0, 'shares_total': 0.0, 'ratio_total': 0.0,
                                      'status': 'ok', 'holders_detail': []})
            g['holders'] += 1
            g['shares_total'] += row.get('shares') or 0.0
            g['ratio_total'] += row.get('ratio') or 0.0
            if s['status'] == 'conflict':
                g['status'] = 'conflict'
            g['holders_detail'].append({'holder_id': s['group'].get('holder_id'), 'shares': row.get('shares'),
                                        'ratio': row.get('ratio'), 'status': s['status']})
        result_groups = []
        for t, g in sorted(groups.items(), key=lambda kv: -kv[1]['shares_total']):
            g['shares_total'] = round(g['shares_total'], 2)
            g['ratio_total'] = round(g['ratio_total'], 4)
            prev = prev_totals.get(t)
            ids = {h['holder_id'] for h in g['holders_detail']}
            prev_ids = prev['ids'] if prev else set()
            g['change_shares'] = round(g['shares_total'] - prev['shares_total'], 2) if prev else None
            g['change_ratio'] = round(g['ratio_total'] - prev['ratio_total'], 4) if prev else None
            g['new_count'] = len(ids - prev_ids) if prev else None
            g['exit_count'] = len(prev_ids - ids) if prev else None
            g['hold_count'] = len(ids & prev_ids) if prev else None
            result_groups.append(g)
        if result_groups:
            ok_periods += 1
        out.append({'report_period': p, 'groups': result_groups,
                    'holders_total': sum(g['holders'] for g in result_groups)})
        prev_totals = {g['inst_type']: {'shares_total': g['shares_total'], 'ratio_total': g['ratio_total'],
                                        'ids': {h['holder_id'] for h in g['holders_detail']}}
                       for g in result_groups}
    warnings = ['机构类型不合并；按类型汇总的持股比例为披露口径加总，可能与其他类型重叠']
    data = {'periods': out, 'latest_period': out[-1]['report_period'] if out else None}
    if any_conflict:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif ok_periods:
        quality = 'ok' if ok_periods == len(out) else 'partial'
        disc, ok = '已披露数据', True
    else:
        quality, disc, ok = 'missing', '数据暂不可获取', False
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None if ok else '无可见机构持股数据'), 200


def _handle_sh_events(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'shareholder_transactions', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    events, any_conflict = [], False
    for s in sels:
        if s['status'] == 'conflict':
            any_conflict = True
        row = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not row:
            continue
        events.append({
            'event_date': s['period_key'], 'event_type': row.get('event_type'),
            'person_name': row.get('person_name'), 'role': row.get('role'), 'shares': row.get('shares'),
            'price': row.get('price'), 'currency': row.get('currency'), 'plan_status': row.get('plan_status'),
            'status': s['status'], 'meta': _provenance(s),
        })
    events.sort(key=lambda e: e['event_date'] or '', reverse=True)
    summary = {}
    for e in events:
        k = e.get('plan_status') or 'unknown'
        summary[k] = summary.get(k, 0) + 1
    total_rows = conn.execute('SELECT COUNT(*) FROM shareholder_transactions WHERE code=?', (code,)).fetchone()[0]
    pending = conn.execute(
        'SELECT COUNT(*) FROM shareholder_transactions WHERE code=? AND announce_date IS NULL', (code,)).fetchone()[0]
    warnings = ['计划状态（planned/in_progress）不代表已完成增减持；本端点仅统计已公告事件']
    if pending:
        warnings.append('存在 %d 条公告日缺失事件（待核验，不参与可见统计）' % pending)
    data = {'events': events, 'plan_status_summary': summary, 'pending_verification': pending}
    if any_conflict:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif events:
        quality = 'ok' if len(events) == len(sels) else 'partial'
        disc, ok = '已披露数据', True
    elif total_rows:
        quality, disc, ok = 'missing', '待核验', False
    else:
        quality, disc, ok = 'ok', '无披露事项', True
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None if ok else '事件公告日缺失，待核验'), 200


def _handle_sh_concentration(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'shareholder_holdings', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    by_period = _sels_by_period(sels)
    latest, holders, conflict = None, [], False
    for p in sorted(by_period, reverse=True):
        plist = by_period[p]
        cur, bad = [], False
        for s in plist:
            if s['status'] == 'conflict':
                bad = True
            row = s.get('chosen') or {}
            if s['status'] not in ('ok', 'conflict') or not row or row.get('ratio') is None:
                continue
            cur.append({'holder_id': s['group'].get('holder_id'), 'name': row.get('name_as_reported'),
                        'shares': row.get('shares'), 'ratio': row.get('ratio'), 'rank': row.get('rank'),
                        'status': s['status']})
        if cur:
            latest, holders, conflict = p, cur, bad
            break
    if latest is None:
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取', 'warnings': [],
                'data_coverage': cov}
        return _envelope(code, as_of, mode, {'report_period': None}, meta, ok=False,
                         error='无可见十大股东数据，无法计算集中度'), 200
    holders.sort(key=lambda h: -(h['shares'] or 0))
    weights = [h['ratio'] / 100.0 for h in holders]

    def _cr(n):
        return round(sum(weights[:n]) * 100.0, 4)

    hhi = round(sum(w * w for w in weights) * 10000.0, 2)
    complete = len(holders) >= 10
    data = {
        'report_period': latest, 'holders_count': len(holders), 'seats_complete': complete,
        'cr1': _cr(1), 'cr5': _cr(5), 'cr10': _cr(10), 'hhi': hhi,
        'hhi_scale': '披露范围内前十大股东（0-10000），非全体股东 HHI',
        'top_holder': holders[0] if holders else None,
        'note': 'CR/HHI 仅基于已披露采用席位计算，非全体股东口径；集中度高不等于好或坏，需结合治理结构判断',
    }
    warnings = [data['note']]
    if not complete:
        warnings.append('披露席位不足 10 席（%d 席），CR/HHI 为部分口径' % len(holders))
    if conflict:
        quality, disc = 'conflict', '数据存在差异'
    elif complete:
        quality, disc = 'ok', '已披露数据'
    else:
        quality, disc = 'partial', '该期未披露'
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta), 200


def _handle_sh_pledge(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'equity_pledges', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    names = {r['holder_id']: r['current_name'] for r in conn.execute('SELECT holder_id, current_name FROM shareholders')}
    series, conflicts = [], 0
    for s in sorted(sels, key=lambda x: x['period_key'] or ''):
        if s['status'] == 'conflict':
            conflicts += 1
        row = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not row:
            continue
        hid = s['group'].get('holder_id')
        series.append({
            'stat_date': s['period_key'], 'holder_id': hid,
            'holder_name': names.get(hid) or '全部股东（合计）',
            'pledge_shares': row.get('pledge_shares'), 'pledge_ratio': row.get('pledge_ratio'),
            'denominator_basis': row.get('denominator_basis'), 'new_pledge': row.get('new_pledge'),
            'released_pledge': row.get('released_pledge'), 'status': s['status'], 'meta': _provenance(s),
        })
    prev = {}
    for item in series:
        if item['status'] != 'ok':
            continue
        k = item['holder_id']
        p = prev.get(k)
        item['change_shares'] = round(item['pledge_shares'] - p['pledge_shares'], 2) \
            if (p and item['pledge_shares'] is not None and p['pledge_shares'] is not None) else None
        item['change_ratio'] = round(item['pledge_ratio'] - p['pledge_ratio'], 4) \
            if (p and item['pledge_ratio'] is not None and p['pledge_ratio'] is not None) else None
        prev[k] = item
    total_rows = conn.execute('SELECT COUNT(*) FROM equity_pledges WHERE code=?', (code,)).fetchone()[0]
    warnings = ['分母口径见 denominator_basis；质押快照的公告日按交易日保守取值（derived_snapshot）']
    data = {'series': series, 'latest': series[-1] if series else None}
    if conflicts:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif series:
        quality, disc, ok = 'ok', '已披露数据', True
    elif total_rows:
        quality, disc, ok = 'missing', '待核验', False
    else:
        warnings.append('未采集到质押记录（公司无质押或数据源未披露）')
        quality, disc, ok = 'missing', '数据暂不可获取', False
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None if ok else '无可见质押数据'), 200


def _handle_sh_unlocks(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'share_unlocks', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    batches, conflicts = [], 0
    for s in sorted(sels, key=lambda x: x['period_key'] or '', reverse=True):
        if s['status'] == 'conflict':
            conflicts += 1
        row = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not row:
            continue
        actual = row.get('actual_unlock_shares')
        batches.append({
            'unlock_date': s['period_key'], 'unlock_type': row.get('unlock_type'),
            'planned_shares': row.get('shares'), 'actual_unlock_shares': actual,
            'actual_list_date': row.get('actual_list_date'),
            'stage': 'actual' if (actual is not None and (s['period_key'] or '') <= as_of) else 'planned',
            'ratio_total': row.get('ratio_total'), 'ratio_float': row.get('ratio_float'),
            'status': s['status'], 'meta': _provenance(s),
        })
    pending = _query_rows(
        conn, 'SELECT unlock_date, unlock_type, shares AS planned_shares, actual_unlock_shares, ratio_total, '
              'ratio_float FROM share_unlocks WHERE code=? AND announce_date IS NULL ORDER BY unlock_date',
        (code,))
    total_rows = conn.execute('SELECT COUNT(*) FROM share_unlocks WHERE code=?', (code,)).fetchone()[0]
    warnings = ['预计解禁（planned_shares）与实际解禁（actual_unlock_shares）分列；实际解禁数量不等于实际减持']
    if pending:
        warnings.append('存在 %d 个批次公告日缺失（待核验，不计入已披露批次）' % len(pending))
    data = {'batches': batches, 'pending_verification': pending}
    if conflicts:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif batches:
        quality, disc, ok = 'ok', '已披露数据', True
    elif total_rows:
        quality, disc, ok = 'missing', '待核验', False
    else:
        quality, disc, ok = 'ok', '无披露事项', True
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None if ok else '解禁批次公告日缺失，待核验'), 200


def _handle_sh_profile(conn, code, as_of, mode, one):
    holder_id = _param(one, 'holder_id')
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    row = conn.execute('SELECT * FROM shareholders WHERE holder_id=?', (holder_id,)).fetchone()
    if not row:
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取',
                'warnings': ['holder_id 不存在'], 'data_coverage': cov}
        return _envelope(code, as_of, mode, {'holder_id': holder_id}, meta, ok=False,
                         error='holder_id 不存在'), 404
    holder = {k: row[k] for k in ('holder_id', 'current_name', 'holder_type', 'id_basis', 'confidence',
                                  'manual_review', 'first_seen', 'last_seen')}
    sels = timegate.select_many(conn, 'shareholder_holdings', code, as_of, mode)
    holdings = []
    for s in sels:
        if s['group'].get('holder_id') != holder_id:
            continue
        r2 = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not r2:
            continue
        holdings.append({'report_period': s['period_key'], 'shares': r2.get('shares'), 'ratio': r2.get('ratio'),
                         'rank': r2.get('rank'), 'status': s['status'], 'meta': _provenance(s)})
    holdings.sort(key=lambda x: x['report_period'] or '', reverse=True)
    events = []
    for s in timegate.select_many(conn, 'shareholder_transactions', code, as_of, mode):
        r2 = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not r2 or r2.get('holder_id') != holder_id:
            continue
        events.append({'event_date': s['period_key'], 'event_type': r2.get('event_type'),
                       'shares': r2.get('shares'), 'price': r2.get('price'),
                       'plan_status': r2.get('plan_status'), 'meta': _provenance(s)})
    links = _query_rows(
        conn, 'SELECT link_id, from_holder_id, to_holder_id, basis, confidence, status, decided_at '
              'FROM shareholder_identity_links WHERE (from_holder_id=? OR to_holder_id=?) '
              'AND substr(decided_at,1,10) <= ? ORDER BY decided_at', (holder_id, holder_id, as_of))
    periods = [h['report_period'] for h in holdings if h['report_period']]
    warnings = []
    if links:
        warnings.append('存在股东身份合并证据（未确认合并不自动归一，见 identity_links）')
    if not holdings:
        warnings.append('该股东在本标的可见期内无十大股东持股记录，历史覆盖不足')
    data = {'holder': holder, 'holder_id': holder_id, 'shareholdings': holdings, 'events': events,
            'identity_links': links,
            'holding_span': {'first_period': min(periods) if periods else None,
                             'last_period': max(periods) if periods else None, 'times_held': len(periods)}}
    quality = 'ok' if holdings else 'partial'
    disc = '已披露数据' if holdings else '历史覆盖不足'
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta), 200


def _handle_status(conn, code, as_of, mode, one):
    params, args = '', []
    if code:
        params, args = ' WHERE code = ?', [code]
    sources = _query_rows(conn, 'SELECT source_id, provider_key, source_name, dataset, endpoint, priority, enabled '
                                'FROM source_registry ORDER BY priority, source_id')
    recent = _query_rows(conn, 'SELECT run_id, source_id, dataset, fetched_at, row_count, field_coverage, '
                               'quality_status, error FROM source_fetch_runs ORDER BY fetched_at DESC, run_id LIMIT 20')
    counts = {}
    for table in ('raw_records', 'financial_reports', 'adopted_records', 'source_conflicts', 'analysis_snapshots'):
        counts[table] = conn.execute('SELECT COUNT(*) FROM "%s"%s' % (table, params), args).fetchone()[0]
    pending = _query_rows(
        conn,
        "SELECT code, report_period, statement_type, source_id, raw_ref, announce_date, announce_date_status, "
        "quality_status FROM financial_reports WHERE announce_date IS NULL" +
        (' AND code = ?' if code else '') + ' ORDER BY report_period DESC LIMIT 50', args)
    for row in pending:
        row.update({'disclosure_status': '待核验', 'visibility': 'blocked'})
    data = {'sources': sources, 'recent_runs': recent, 'counts': counts, 'pending_verification': pending}
    have_data = any(counts.values()) or bool(sources)
    meta = {'quality': 'ok' if have_data else 'missing',
            'disclosure_status': '已披露数据' if have_data else '数据暂不可获取',
            'warnings': [] if have_data else ['尚未采集任何基本面数据']}
    if pending:
        meta['warnings'].append('存在待核验记录（announce_date 缺失），仅审计展示，不参与历史计算')
    return _envelope(code, as_of, mode, data, meta, ok=have_data), 200


def _pending_endpoint(name, code, as_of, mode):
    stage, warn = PENDING_STAGE[name]
    return _envelope(code, as_of, mode, {}, {
        'quality': 'missing', 'disclosure_status': '数据暂不可获取', 'warnings': [warn]},
        ok=False, error='该能力将在%s实现，当前端点已按统一包络返回' % stage), 200


def _dispatch(path, one, u):
    name = ROUTES.get(path)
    if not name:
        return _err('未实现的基本面端点：' + path, quality='missing', status=404)
    if name == 'status':
        code = _code(one, required=False)
        return _handle_status_flow(code, one, u.query)
    code = _code(one)
    as_of = _as_of(one)
    mode = _mode(one)
    if name == 'metrics':
        _opt_enum(one, 'group', ('profitability', 'growth', 'solvency', 'operation', 'cashflow'))
    if name == 'risks':
        _opt_enum(one, 'level', ('normal', 'watch', 'medium', 'high'))
    if name in ('forecast', 'valuation'):
        _opt_enum(one, 'scenario', ('optimistic', 'base', 'conservative'))
    if name == 'valuation':
        _opt_enum(one, 'model', ('pe', 'pb', 'dcf', 'ev_ebitda'))
    if name == 'report':
        _opt_enum(one, 'format', ('html', 'pdf'), default='html')
    if name == 'link':
        period = _param(one, 'period') or '4'
        if not re.match(r'^\d{1,2}$', period):
            raise _BadRequest('period 取值非法')
        bar_end = _param(one, 'bar_end')
        if bar_end:
            if not _valid_date(bar_end):
                raise _BadRequest('bar_end 必须为合法日期 YYYY-MM-DD')
            if bar_end > as_of:
                raise _BadRequest('bar_end 不能晚于 as_of')
        _opt_enum(one, 'fq', ('0', '1', '2'))
    if name == 'sh_profile':
        holder_id = _param(one, 'holder_id')
        if not holder_id:
            raise _BadRequest('缺少参数 holder_id')
    if name in PENDING_STAGE:
        return _pending_endpoint(name, code, as_of, mode)
    return _db_flow(name, code, as_of, mode, one, u.query)


def _handle_status_flow(code, one, query):
    as_of = _as_of(one)
    mode = _mode(one)
    return _db_flow('status', code, as_of, mode, one, query)


def _execute(conn, name, code, as_of, mode, one):
    if name == 'reports':
        return _handle_reports(conn, code, as_of, mode, one)
    if name == 'overview':
        return _handle_overview(conn, code, as_of, mode, one)
    if name == 'metrics':
        return _handle_metrics(conn, code, as_of, mode, one)
    if name == 'risks':
        return _handle_risks(conn, code, as_of, mode, one)
    if name == 'sh_count':
        return _handle_sh_count(conn, code, as_of, mode, one)
    if name == 'sh_top':
        return _handle_sh_top(conn, code, as_of, mode, one)
    if name == 'sh_institutions':
        return _handle_sh_institutions(conn, code, as_of, mode, one)
    if name == 'sh_events':
        return _handle_sh_events(conn, code, as_of, mode, one)
    if name == 'sh_concentration':
        return _handle_sh_concentration(conn, code, as_of, mode, one)
    if name == 'sh_pledge':
        return _handle_sh_pledge(conn, code, as_of, mode, one)
    if name == 'sh_unlocks':
        return _handle_sh_unlocks(conn, code, as_of, mode, one)
    if name == 'sh_profile':
        return _handle_sh_profile(conn, code, as_of, mode, one)
    if name == 'status':
        return _handle_status(conn, code, as_of, mode, one)
    raise _BadRequest('未知端点')


def _config_stamp():
    parts = [metrics.FORMULA_VERSION]
    for p in (risks.DEFAULT_CONFIG_PATH, industry.DEFAULT_PEERS_PATH):
        try:
            parts.append(os.stat(p).st_mtime_ns)
        except OSError:
            parts.append(None)
    return tuple(parts)


def _rule_version():
    try:
        return risks.load_config().get('rule_version') or ''
    except (OSError, ValueError):
        return ''


def _industry_version():
    try:
        v = industry.load_peer_config().get('version')
        return '' if v is None else str(v)
    except (OSError, ValueError):
        return ''


def _db_flow(name, code, as_of, mode, one, query):
    base_key = (name, code, as_of, mode, query or '', _config_stamp())
    stamp = _db_stamp()
    cached = _cache_lookup(base_key, stamp)
    if cached is not None:
        return cached, 200
    conn = None
    try:
        conn = _open_ro()
        payload, status = _execute(conn, name, code, as_of, mode, one)
        if isinstance(payload, dict) and isinstance(payload.get('meta'), dict):
            raw_ids, adopted_ids = timegate.collect_refs(payload.get('data'))
            params = {}
            for kv in (query or '').split('&'):
                k, _, v = kv.partition('=')
                if k and k != 'mode':
                    params[k] = v
            payload['meta']['input_hash'] = timegate.input_hash(
                code, as_of, mode, params=params, raw_ids=raw_ids, adopted_ids=adopted_ids,
                rule_version=_rule_version(), coverage_rule_version=coverage.COVERAGE_RULE_VERSION,
                formula_version=metrics.FORMULA_VERSION, industry_version=_industry_version())
    except _DbMissing:
        return _stale_or_503(base_key, missing=True)
    except _DbBusy:
        return _stale_or_503(base_key, missing=False)
    except sqlite3.Error as e:
        msg = str(e).lower()
        if 'unable to open' in msg or 'no such file' in msg or 'missing' in msg:
            return _stale_or_503(base_key, missing=True)
        return _stale_or_503(base_key, missing=False)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    if status == 200:
        _cache_put(base_key, stamp, payload)
    return payload, status


def handle(u, one, send):
    """唯一入口：构造完整响应后只调用一次 send；异常在此闭合为 JSON 包络。"""
    payload, status = None, 500
    try:
        payload, status = _dispatch(u.path or '', one, u)
    except _BadRequest as e:
        payload, status = _err(str(e), quality='error', status=400)
    except Exception:
        payload, status = _err('基本面模块内部错误', quality='error', status=500)
    if payload is None:
        payload, status = _err('基本面模块内部错误', quality='error', status=500)
    try:
        send(payload, status)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
        pass
