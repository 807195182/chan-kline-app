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
    'sh_count': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_top': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_institutions': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_events': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_concentration': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_pledge': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_unlocks': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
    'sh_profile': ('阶段四（股东深度分析）', 'shareholders_not_implemented'),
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
        'data_coverage': None, 'warnings': [],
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


def _visible_rows(conn, table, code, as_of, mode, extra='', params=()):
    sql = 'SELECT f.*, r.priority AS _priority FROM "%s" f LEFT JOIN source_registry r ' \
          'ON r.source_id = f.source_id WHERE f.code = ?' % table + extra
    return _query_rows(conn, sql, (code,) + tuple(params))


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
        if sel['status'] != 'ok' or not sel.get('chosen'):
            entry = {'report_period': period, 'status': sel['status'], 'quality': sel['status'],
                     'disclosure_status': sel.get('disclosure_status') or '数据暂不可获取',
                     'meta': _provenance(sel)}
            statements.setdefault(st, []).append(entry)
            continue
        row = sel['chosen']
        meta = _provenance(sel)
        if sel['status'] == 'conflict':
            any_conflict = True
        try:
            items = json.loads(row.get('items_json') or '{}')
        except ValueError:
            items = {}
        statements.setdefault(st, []).append({
            'report_period': period, 'report_type': row.get('report_type'),
            'currency': row.get('currency'), 'update_date': row.get('update_date'),
            'is_restated': bool(row.get('is_restated')), 'items': items,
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
    elif any(s['status'] == 'missing' for s in sels) or any_conflict:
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
        for key, label in (('shareholder_count', '股东人数（阶段四）'),
                           ('institution_ratio', '机构持股比例（阶段四）'),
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
        if mres['summary']['industry_available'] == 0:
            warnings.append('行业分位：' + metrics.INDUSTRY_NOTE)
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
        warnings.append('规则评估未触发风险事项')
    meta = {'quality': 'conflict' if any_conflict else 'ok',
            'disclosure_status': '数据存在差异' if any_conflict else '已披露数据',
            'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, res, meta, ok=True), 200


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
    if name == 'status':
        return _handle_status(conn, code, as_of, mode, one)
    raise _BadRequest('未知端点')


def _db_flow(name, code, as_of, mode, one, query):
    base_key = (name, code, as_of, mode, query or '')
    stamp = _db_stamp()
    cached = _cache_lookup(base_key, stamp)
    if cached is not None:
        return cached, 200
    conn = None
    try:
        conn = _open_ro()
        payload, status = _execute(conn, name, code, as_of, mode, one)
    except _DbMissing:
        return _stale_or_503(base_key, missing=True)
    except _DbBusy:
        return _stale_or_503(base_key, missing=False)
    except sqlite3.Error as e:
        msg = str(e).lower()
        if 'locked' in msg or 'busy' in msg or 'interrupted' in msg:
            return _stale_or_503(base_key, missing=False)
        if 'unable to open' in msg or 'no such file' in msg:
            return _stale_or_503(base_key, missing=True)
        raise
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
    except Exception:
        pass
