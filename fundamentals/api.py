"""只读 /api/fund/* 路由处理（19 个端点，仅标准库顶层依赖，导入零副作用）。

由 fundamentals.guard.dispatch 延迟加载调用；handle 单一顶层 try/except/finally 并只调用一次 send。
所有事实取数统一走 fundamentals.timegate（§6.2.1 双历史模式），不在此处另写过滤规则。
"""
import json
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta

from . import coverage, industry, link, metrics, normalize, risks, score, store, timegate, valuation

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
    'industry': ('阶段四（行业横向比较只读接口）', 'industry_pending_readonly_interface'),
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
        for w in (sel.get('warnings') or []):
            if w not in m['warnings']:
                m['warnings'].append(w)
        if sel.get('reason'):
            m['conflict_reason'] = sel.get('reason')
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
    rows = store.latest_conflicts(conn, code=code, dataset='financial_reports:%s' % statement,
                                  period_key=period, resolution_status='open')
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
    any_restated = any(s.get('restated_after_as_of') for s in sels if s.get('chosen'))
    warnings = []
    if any_restated:
        warnings.append('存在仅重述版可见的记录（更新日晚于 as_of），数值可能包含后续重述')
    meta = {'data_coverage': coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)}
    if any_conflict:
        meta.update({'quality': 'conflict', 'disclosure_status': '数据存在差异',
                     'warnings': ['数据存在差异'] + warnings})
    elif visible_count == 0:
        missing_reason = next((s.get('disclosure_status') for s in sels if s['status'] == 'missing'), None)
        meta.update({'quality': 'missing', 'disclosure_status': missing_reason or '数据暂不可获取',
                     'warnings': warnings})
        return _envelope(code, as_of, mode, data, meta, ok=False, error='无可见报表数据'), 200
    elif any(s['status'] == 'missing' for s in sels) or any_restated:
        meta['quality'] = 'partial'
        meta['disclosure_status'] = '已披露数据'
        meta['warnings'] = warnings
    else:
        meta['quality'] = 'ok'
        meta['disclosure_status'] = '已披露数据'
        meta['warnings'] = warnings
    return _envelope(code, as_of, mode, data, meta), 200


def _handle_overview(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    company = conn.execute('SELECT * FROM companies WHERE code=?', (code,)).fetchone()
    cov = coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)
    data = {'company': dict(company) if company else None, 'latest_period': None,
            'summary': {}, 'summary_quality': {}, 'risks': {'max_level': None, 'count': 0, 'findings': []}}
    warnings = []
    mres, by_key = metrics.metric_values(sels)
    for mk in ('gross_margin', 'net_margin', 'roe', 'roa', 'debt_ratio', 'current_ratio'):
        rec = by_key.get(mk)
        data['summary'][mk] = rec['value'] if rec else None
        data['summary_quality'][mk] = {
            'quality': rec['quality'] if rec else 'missing',
            'disclosure_status': rec['disclosure_status'] if rec else '数据暂不可获取',
            'restated_after_as_of': bool(rec and rec.get('restated_after_as_of')),
        }
    latest = mres.get('period')
    any_conflict = any(s['status'] == 'conflict' for s in sels)
    any_restated = any(s.get('restated_after_as_of') for s in sels if s.get('chosen'))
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
            if val is None:
                summary_quality[field] = {'quality': 'missing', 'disclosure_status': '该期未披露'}
                warnings.append('%s：该期未披露或缺失' % field)
            elif sel and sel.get('restated_after_as_of'):
                summary_quality[field] = {'quality': 'partial', 'disclosure_status': '已披露数据',
                                          'warning': '更新日晚于 as_of（重述数据）'}
                warnings.append('%s：仅重述版可见（更新日晚于 as_of），单项质量标 partial' % field)
            else:
                summary_quality[field] = {'quality': 'ok', 'disclosure_status': '已披露数据'}
        for mk in ('gross_margin', 'net_margin', 'roe', 'roa', 'debt_ratio', 'current_ratio'):
            rec = by_key.get(mk)
            summary[mk] = rec['value'] if rec else None
            summary_quality[mk] = {'quality': rec['quality'] if rec else 'missing',
                                   'disclosure_status': rec['disclosure_status'] if rec else '数据暂不可获取'}
            if rec and rec['value'] is None:
                warnings.append('%s：%s' % (mk, rec['missing_reason'] or rec['disclosure_status']))
        sh_sels = timegate.select_many(conn, 'shareholder_counts', code, as_of, mode)
        sh_vis = sorted([x for x in sh_sels if x['status'] in ('ok', 'conflict') and x.get('chosen')],
                        key=lambda x: x['period_key'] or '', reverse=True)
        if sh_vis and sh_vis[0]['status'] == 'conflict':
            summary['shareholder_count'] = None
            summary_quality['shareholder_count'] = {'quality': 'conflict', 'disclosure_status': '数据存在差异',
                                                    'stat_date': sh_vis[0]['period_key']}
            warnings.append('股东户数最新期存在多源差异，未采用（不回退旧期）')
        elif sh_vis:
            row = sh_vis[0]['chosen']
            summary['shareholder_count'] = row.get('holder_count')
            summary_quality['shareholder_count'] = {
                'quality': 'ok' if row.get('holder_count') is not None else 'missing',
                'disclosure_status': '已披露数据' if row.get('holder_count') is not None else '该期未披露',
                'stat_date': sh_vis[0]['period_key']}
        else:
            summary['shareholder_count'] = None
            summary_quality['shareholder_count'] = {'quality': 'missing', 'disclosure_status': '数据暂不可获取'}
        ins_sels = timegate.select_many(conn, 'institutional_holdings', code, as_of, mode)
        ins_ok = [x for x in ins_sels if x['status'] == 'ok' and x.get('chosen')]
        if ins_ok:
            lp = max(x['period_key'] for x in ins_ok)
            total_ratio = round(sum((x['chosen'].get('ratio') or 0.0)
                                    for x in ins_ok if x['period_key'] == lp), 4)
            summary['institution_ratio'] = total_ratio
            summary_quality['institution_ratio'] = {
                'quality': 'ok', 'disclosure_status': '已披露数据', 'report_period': lp,
                'note': '披露口径加总（机构类型可能重叠）'}
            warnings.append('机构持股比例为披露口径加总，不同类型可能重叠')
        else:
            summary['institution_ratio'] = None
            summary_quality['institution_ratio'] = {'quality': 'missing', 'disclosure_status': '数据暂不可获取'}
            warnings.append('机构持股：截至 as_of 无可见已核验数据')
        try:
            sres = score.compute_score(conn, code, as_of, mode)
        except (OSError, ValueError, TypeError) as exc:
            sres = {
                'total_score': None, 'total_score_status': 'insufficient_data',
                'disclosure_status': '配置降级',
                'rule_version': None, 'coverage_rule_version': coverage.COVERAGE_RULE_VERSION,
                'warnings': ['评分或估值配置损坏，已降级，不返回服务端异常：%s' % str(exc)[:160],
                             '综合评分不可用，请修复配置后重试'],
                'data_quality': {'quality': 'partial', 'status_reason': '配置损坏导致评分降级'},
            }
        summary['total_score'] = sres.get('total_score')
        summary['total_score_status'] = sres.get('total_score_status')
        summary_quality['total_score'] = {
            'quality': 'ok' if sres.get('total_score') is not None else 'partial',
            'disclosure_status': sres.get('disclosure_status') or '数据不足',
            'rule_version': sres.get('rule_version'),
            'coverage_rule_version': sres.get('coverage_rule_version'),
            'status_reason': (sres.get('data_quality') or {}).get('status_reason'),
            'note': '分项、权重、原始指标与覆盖率见 /api/fund/score；不独输出总分',
        }
        if sres.get('total_score') is None:
            warnings.append('综合评分：数据不足或存在未决冲突，按 §3.6 不输出总分')
        data['summary'] = summary
        data['summary_quality'] = summary_quality
        rres = risks.evaluate(list(by_key.values()), period=latest)
        data['risks'] = {'rule_version': rres['rule_version'], 'max_level': rres['max_level'],
                         'count': len(rres['findings']), 'findings': rres['findings']}
        if rres['skipped_rules']:
            warnings.append('部分风险规则因指标缺失未评估：%d 条' % len(rres['skipped_rules']))
        if any_conflict:
            warnings.insert(0, '数据存在差异：冲突字段已排除出指标计算')
        if any_restated:
            warnings.append('更新日晚于 as_of（重述数据），指标可能包含后续重述')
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
    if res.get('restated_after_as_of'):
        warnings.append('存在仅重述版可见的输入（更新日晚于 as_of），相关指标标 partial')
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
    if res.get('restated_after_as_of'):
        warnings.append('存在仅重述版可见的输入（更新日晚于 as_of），相关结论标 partial')
    if any_conflict:
        quality, disc = 'conflict', '数据存在差异'
    elif res['evaluated_rules'] == 0:
        quality, disc = 'missing', '数据暂不可获取'
    elif res['skipped_rules'] or res.get('restated_after_as_of'):
        quality, disc = 'partial', '已披露数据'
    else:
        quality, disc = 'ok', '已披露数据'
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    ok = res['evaluated_rules'] > 0
    return _envelope(code, as_of, mode, res, meta, ok=ok,
                     error=None if ok else '全部风险规则因指标缺失未评估'), 200


def _params_match_code(params_json, code):
    try:
        p = json.loads(params_json or '{}')
    except (ValueError, TypeError):
        return False
    for k in ('symbol', 'code', 'secu_code'):
        v = str(p.get(k) or '')
        if v == code or v.upper().endswith(code):
            return True
    return False


def _fetch_evidence(conn, code, dataset):
    """判断该代码是否有成功抓取记录（区分「成功抓取 0 行」与「从未采集」）。"""
    rows = _query_rows(conn, 'SELECT params_json, row_count, error, quality_status FROM source_fetch_runs '
                             'WHERE dataset=? ORDER BY fetched_at DESC', (dataset,))
    matched = [r for r in rows if _params_match_code(r['params_json'], code)]
    ok = [r for r in matched if not r.get('error') and r.get('quality_status') != 'error']
    return {'fetched': bool(matched), 'empty_ok': any((r.get('row_count') or 0) == 0 for r in ok)}


def _pending_where(table):
    """待核验行的判定条件（公告日缺失 / 旧版质押顶替 / 旧版机构借用公司公告日）。"""
    if table == 'institutional_holdings':
        return ("(announce_date IS NULL OR (source_id='%s' AND announce_date IS NOT NULL))"
                % timegate.LEGACY_BORROWED_SOURCE)
    if table == 'equity_pledges':
        return "(announce_date IS NULL OR announce_date_status='derived_snapshot')"
    return 'announce_date IS NULL'


def _row_counts(conn, table, code, as_of):
    where = _pending_where(table)
    row = conn.execute(
        'SELECT COUNT(*) AS total, '
        'SUM(CASE WHEN %s THEN 1 ELSE 0 END) AS null_cnt, '
        'SUM(CASE WHEN announce_date IS NOT NULL AND announce_date > ? THEN 1 ELSE 0 END) AS future_cnt '
        'FROM "%s" WHERE code=?' % (where, table), (as_of, code)).fetchone()
    return {'total': row['total'] or 0, 'null': row['null_cnt'] or 0, 'future': row['future_cnt'] or 0}


def _empty_visible_response(conn, code, dataset, table, as_of, cov, error_prefix):
    """无可见记录时的统一判定：待核验(null) > 该期未披露(future) > 数据暂不可获取(未采/未采用) > 无披露事项(成功0行)。"""
    cnt = _row_counts(conn, table, code, as_of)
    if cnt['null']:
        meta = {'quality': 'missing', 'disclosure_status': '待核验', 'data_coverage': cov,
                'warnings': ['存在 %d 条公告日缺失记录（待核验，不参与可见统计）' % cnt['null']]}
        return meta, False, error_prefix + '公告日缺失，待核验'
    if cnt['future']:
        meta = {'quality': 'missing', 'disclosure_status': '该期未披露', 'data_coverage': cov,
                'warnings': ['截至 as_of 无已公告记录']}
        return meta, False, '截至 as_of 无已公告记录'
    if cnt['total']:
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取', 'data_coverage': cov,
                'warnings': ['截至 as_of 无可用的已采用记录']}
        return meta, False, '截至 as_of 无可用的已采用记录'
    ev = _fetch_evidence(conn, code, dataset)
    if ev['empty_ok']:
        meta = {'quality': 'ok', 'disclosure_status': '无披露事项', 'data_coverage': cov,
                'warnings': ['数据源成功返回 0 行，无披露事项']}
        return meta, True, None
    meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取', 'data_coverage': cov,
            'warnings': ['尚未采集到该标的数据']}
    return meta, False, '尚未采集到该标的数据'


def _classify_change(cur_shares, prev_shares):
    if cur_shares is None:
        return None
    if prev_shares is None:
        return 'new'
    if round(float(cur_shares)) == round(float(prev_shares)):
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
        if s['period_key'] and s['period_key'] > as_of:
            continue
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
    # P1-7：连续季度与 18 个月时效判定使用公共函数（与 score 共用）；存在冲突期时不跨期比较
    trend_series = [{'stat_date': x['stat_date'], 'holder_count': x.get('holder_count'),
                     'status': x['status'], 'quality': x['quality']}
                    for x in series if x.get('stat_date')]
    trend = normalize.shareholder_count_trend(trend_series, as_of)
    trend_ready = trend['ready']
    if trend['conflict_periods']:
        warnings.append('存在冲突期，禁止跳过冲突期跨期比较（%d 期）' % trend['conflict_periods'])
    if 0 < len(ok_items) < 3:
        warnings.append('股东户数可见期数不足（%d 期），不做趋势判断' % len(ok_items))
    elif len(ok_items) >= 3 and not trend_ready:
        warnings.append('股东户数期次不连续或最新期距 as_of 超过 18 个月，不做趋势判断')
    data = {'series': series, 'periods': len(ok_items), 'latest': ok_items[-1] if ok_items else None,
            'trend_ready': trend_ready,
            'trend_detail': {'consecutive_periods': trend['consecutive_periods'],
                             'recency_days': trend['recency_days'],
                             'conflict_periods': trend['conflict_periods'],
                             'reason': trend['reason']},
            'trend_note': '可见期数≥3、相邻季度连续且最新期距 as_of ≤18 个月方可做跨期趋势参考'}
    if conflicts:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif ok_items:
        quality = 'partial' if (len(ok_items) < len(sels) or not trend_ready) else 'ok'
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
    out, prev_map, prev_period_key = [], None, None
    any_conflict, ok_periods, incomplete_seats = False, 0, False
    for p in sorted(by_period):
        if p and p > as_of:
            continue
        plist = by_period[p]
        vis = [s for s in plist if s['status'] in ('ok', 'conflict') and s.get('chosen')]
        if not vis:
            continue
        holders, conflicts = [], 0
        for s in vis:
            if s['status'] == 'conflict':
                conflicts += 1
                any_conflict = True
            row = s.get('chosen') or {}
            seq = s['group'].get('seat_seq', 0)
            holders.append({
                'holder_id': s['group'].get('holder_id'), 'rank': row.get('rank'),
                'seat_key': '%s#%s' % (s['group'].get('holder_id'), seq),
                'seat_seq': seq,
                'name': row.get('name_as_reported'), 'shares': row.get('shares'), 'ratio': row.get('ratio'),
                'holding_change': row.get('holding_change'), 'status': s['status'], 'meta': _provenance(s),
            })
        holders.sort(key=lambda h: (h['rank'] if h['rank'] is not None else 999, -(h['shares'] or 0)))
        # 跨期比较按 holder_id 汇总股数，不使用名次（只换名次时全部 unchanged）
        cur_agg = {}
        for h in holders:
            agg = cur_agg.setdefault(h['holder_id'], {'holder_id': h['holder_id'], 'name': h['name'],
                                                      'shares': 0.0, 'seats': 0})
            agg['shares'] += h['shares'] or 0.0
            agg['seats'] += 1
        counts = {'new': 0, 'exit': 0, 'increase': 0, 'decrease': 0, 'unchanged': 0}
        exited = []
        compared_to = prev_period_key
        if prev_map is not None:
            holder_cls = {}
            for hid, agg in cur_agg.items():
                prev = prev_map.get(hid)
                c = _classify_change(agg['shares'], prev['shares'] if prev else None)
                holder_cls[hid] = c
                if prev and prev.get('shares') is not None:
                    agg['shares_change'] = agg['shares'] - prev['shares']
                    agg['shares_change_pct'] = round(agg['shares_change'] / prev['shares'] * 100.0, 4) \
                        if prev['shares'] else None
                else:
                    agg['shares_change'], agg['shares_change_pct'] = None, None
                if c:
                    counts[c] = counts.get(c, 0) + 1
            for h in holders:
                agg = cur_agg[h['holder_id']]
                h['classify'] = holder_cls.get(h['holder_id'])
                h['shares_change'] = agg.get('shares_change')
                h['shares_change_pct'] = agg.get('shares_change_pct')
            exited = [{'holder_id': v['holder_id'], 'name': v['name'], 'shares': v['shares']}
                      for k, v in prev_map.items() if k not in cur_agg]
            counts['exit'] = len(exited)
        else:
            for h in holders:
                h['classify'], h['shares_change'], h['shares_change_pct'] = None, None, None
        ok_here = any(s['status'] == 'ok' for s in vis)
        if ok_here and not conflicts:
            ok_periods += 1
        if ok_here:
            prev_map = {hid: agg for hid, agg in cur_agg.items() if agg['shares'] is not None}
            prev_period_key = p
        if len(holders) < 10:
            incomplete_seats = True
        out.append({
            'report_period': p, 'status': 'conflict' if conflicts else ('ok' if ok_here else 'conflict'),
            'announce_date': holders[0]['meta'].get('announce_date') if holders else None,
            'holders': holders, 'holders_count': len(holders), 'seats_expected': 10,
            'seats_note': '公告口径列示席位，不足 10 席按公告口径' if len(holders) < 10 else None,
            'compared_to': compared_to,
            'changes': counts, 'exited': exited,
            'exited_note': '退出前十（不等于清仓）',
        })
    warnings = ['增减持/新进退出按持有人汇总实际持股数跨期比较，不按名次推断；身份未确认合并的按原始名称口径',
                '退出前十仅表示不再列示于前十大股东，不等于清仓']
    if out and all(o['holders_count'] == 0 for o in out):
        warnings.append('该期十大股东未公告或不可见')
    if incomplete_seats:
        warnings.append('存在不足 10 席的期次（按公告口径），质量标 partial')
    data = {'periods': out, 'latest_period': out[-1]['report_period'] if out else None}
    if any_conflict:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif ok_periods:
        quality = 'partial' if (ok_periods != len(out) or incomplete_seats) else 'ok'
        disc, ok = '已披露数据', True
    else:
        quality, disc, ok = 'missing', '数据暂不可获取', False
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None if ok else '无可见十大股东数据'), 200


def _handle_sh_institutions(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'institutional_holdings', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    by_period = _sels_by_period(sels)
    out, prev_totals = [], {}
    any_conflict, ok_periods = False, 0
    for p in sorted(by_period):
        if p and p > as_of:
            continue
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
        if not result_groups:
            continue
        ok_periods += 1
        out.append({'report_period': p, 'groups': result_groups,
                    'holders_total': sum(g['holders'] for g in result_groups)})
        prev_totals = {g['inst_type']: {'shares_total': g['shares_total'], 'ratio_total': g['ratio_total'],
                                        'ids': {h['holder_id'] for h in g['holders_detail']}}
                       for g in result_groups}
    cnt = _row_counts(conn, 'institutional_holdings', code, as_of)
    warnings = ['机构类型不合并；按类型汇总的持股比例为披露口径加总，可能与其他类型重叠']
    if cnt['null']:
        warnings.append('存在 %d 条公告日缺失的机构持股记录（待核验，不参与可见统计）' % cnt['null'])
    data = {'periods': out, 'latest_period': out[-1]['report_period'] if out else None,
            'pending_verification_count': cnt['null']}
    if any_conflict:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif ok_periods:
        quality = 'ok' if ok_periods == len(out) else 'partial'
        disc, ok = '已披露数据', True
    elif cnt['null']:
        quality, disc, ok = 'missing', '待核验', False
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
    events.sort(key=lambda e: (e['event_date'] or '', e.get('person_name') or '', -(e.get('shares') or 0)),
                reverse=True)
    summary = {}
    for e in events:
        k = e.get('plan_status') or 'unknown'
        summary[k] = summary.get(k, 0) + 1
    cnt = _row_counts(conn, 'shareholder_transactions', code, as_of)
    warnings = ['计划状态（planned/in_progress）不代表已完成增减持；本端点仅统计已公告事件']
    if cnt['null']:
        warnings.append('存在 %d 条公告日缺失事件（待核验，不参与可见统计）' % cnt['null'])
    data = {'events': events, 'plan_status_summary': summary, 'pending_verification': cnt['null']}
    if any_conflict:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif events:
        expected = [s for s in sels if s['status'] in ('ok', 'conflict')]
        quality = 'ok' if len(events) == len(expected) else 'partial'
        disc, ok = '已披露数据', True
    else:
        meta, ok, err = _empty_visible_response(conn, code, 'shareholder_transactions',
                                                'shareholder_transactions', as_of, cov, '事件')
        meta['warnings'] = warnings + meta.get('warnings', [])
        return _envelope(code, as_of, mode, data, meta, ok=ok, error=err), 200
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None), 200


def _handle_sh_concentration(conn, code, as_of, mode, one):
    sels = timegate.select_many(conn, 'shareholder_holdings', code, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    by_period = _sels_by_period(sels)
    latest, holders, conflict, conflict_seats = None, [], False, 0
    for p in sorted(by_period, reverse=True):
        if p and p > as_of:
            continue
        plist = by_period[p]
        cur, bad, bad_seats = [], False, 0
        for s in plist:
            row = s.get('chosen') or {}
            if s['status'] == 'conflict':
                bad = True
                bad_seats += 1
                continue
            if s['status'] != 'ok' or not row or row.get('ratio') is None:
                continue
            cur.append({'holder_id': s['group'].get('holder_id'), 'name': row.get('name_as_reported'),
                        'shares': row.get('shares'), 'ratio': row.get('ratio'), 'rank': row.get('rank'),
                        'status': s['status'], 'meta': _provenance(s)})
        if cur or bad:
            latest, holders, conflict, conflict_seats = p, cur, bad, bad_seats
            break
    if latest is None:
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取', 'warnings': [],
                'data_coverage': cov}
        return _envelope(code, as_of, mode, {'report_period': None}, meta, ok=False,
                         error='无可见十大股东数据，无法计算集中度'), 200
    if not holders:
        meta = {'quality': 'conflict' if conflict else 'missing',
                'disclosure_status': '数据存在差异' if conflict else '数据暂不可获取',
                'warnings': ['该期席位均为多源冲突记录，已全部排除' if conflict else '无可用席位'],
                'data_coverage': cov}
        return _envelope(code, as_of, mode, {'report_period': latest, 'excluded_conflict_seats': conflict_seats},
                         meta, ok=False, error='无可用席位计算集中度'), 200
    holders.sort(key=lambda h: -(h['shares'] or 0))
    weights = [h['ratio'] / 100.0 for h in holders]

    def _cr(n):
        return round(sum(weights[:n]) * 100.0, 4)

    hhi = round(sum(w * w for w in weights) * 10000.0, 2)
    complete = len(holders) >= 10
    data = {
        'report_period': latest, 'holders_count': len(holders), 'seats_complete': complete,
        'excluded_conflict_seats': conflict_seats,
        'holders': holders,
        'cr1': _cr(1), 'cr5': _cr(5), 'cr10': _cr(10), 'hhi': hhi,
        'hhi_scale': '披露范围内前十大股东（0-10000），非全体股东 HHI',
        'top_holder': holders[0] if holders else None,
        'note': 'CR/HHI 仅基于已披露采用席位计算，非全体股东口径；集中度高不等于好或坏，需结合治理结构判断',
    }
    warnings = [data['note']]
    if not complete:
        warnings.append('披露席位不足 10 席（%d 席），CR/HHI 为部分口径' % len(holders))
    if conflict:
        warnings.append('存在 %d 个冲突席位已排除出 CR/HHI 计算' % conflict_seats)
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
    cnt = _row_counts(conn, 'equity_pledges', code, as_of)
    warnings = ['分母口径见 denominator_basis；质押快照数据源未提供公告日期，无公告日的记录不进入历史时点计算']
    if cnt['null']:
        warnings.append('存在 %d 条公告日缺失质押记录（待核验，不参与可见统计）' % cnt['null'])
    data = {'series': series, 'latest': series[-1] if series else None}
    if conflicts:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif series:
        quality, disc, ok = 'ok', '已披露数据', True
    else:
        meta, ok, err = _empty_visible_response(conn, code, 'equity_pledges', 'equity_pledges', as_of, cov, '质押')
        meta['warnings'] = warnings + meta.get('warnings', [])
        return _envelope(code, as_of, mode, data, meta, ok=ok, error=err), 200
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None), 200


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
    cnt = _row_counts(conn, 'share_unlocks', code, as_of)
    warnings = ['预计解禁（planned_shares）与实际解禁（actual_unlock_shares）分列；实际解禁数量不等于实际减持']
    if cnt['null']:
        warnings.append('存在 %d 个批次公告日缺失（待核验，未纳入可见批次）' % cnt['null'])
    data = {'batches': batches, 'pending_verification_count': cnt['null']}
    if conflicts:
        quality, disc, ok = 'conflict', '数据存在差异', True
    elif batches:
        quality, disc, ok = 'ok', '已披露数据', True
    else:
        meta, ok, err = _empty_visible_response(conn, code, 'share_unlocks', 'share_unlocks', as_of, cov, '解禁批次')
        meta['warnings'] = warnings + meta.get('warnings', [])
        return _envelope(code, as_of, mode, data, meta, ok=ok, error=err), 200
    meta = {'quality': quality, 'disclosure_status': disc, 'warnings': warnings, 'data_coverage': cov}
    return _envelope(code, as_of, mode, data, meta, ok=ok, error=None), 200


def _handle_sh_profile(conn, code, as_of, mode, one):
    holder_id = _param(one, 'holder_id')
    cov = coverage.build_data_coverage(conn, code, as_of, mode)
    row = conn.execute('SELECT * FROM shareholders WHERE holder_id=?', (holder_id,)).fetchone()
    holdings, inst_holdings, events = [], [], []
    for s in timegate.select_many(conn, 'shareholder_holdings', code, as_of, mode):
        if s['group'].get('holder_id') != holder_id:
            continue
        r2 = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not r2:
            continue
        holdings.append({'report_period': s['period_key'], 'shares': r2.get('shares'), 'ratio': r2.get('ratio'),
                         'rank': r2.get('rank'), 'name': r2.get('name_as_reported'), 'status': s['status'],
                         'meta': _provenance(s)})
    holdings.sort(key=lambda x: x['report_period'] or '', reverse=True)
    for s in timegate.select_many(conn, 'institutional_holdings', code, as_of, mode):
        if s['group'].get('holder_id') != holder_id:
            continue
        r2 = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not r2:
            continue
        inst_holdings.append({'report_period': s['period_key'], 'inst_type': s['group'].get('inst_type'),
                              'shares': r2.get('shares'), 'ratio': r2.get('ratio'), 'status': s['status'],
                              'meta': _provenance(s)})
    inst_holdings.sort(key=lambda x: x['report_period'] or '', reverse=True)
    for s in timegate.select_many(conn, 'shareholder_transactions', code, as_of, mode):
        r2 = s.get('chosen') or {}
        if s['status'] not in ('ok', 'conflict') or not r2 or r2.get('holder_id') != holder_id:
            continue
        events.append({'event_date': s['period_key'], 'event_type': r2.get('event_type'),
                       'person_name': r2.get('person_name'), 'shares': r2.get('shares'), 'price': r2.get('price'),
                       'plan_status': r2.get('plan_status'), 'meta': _provenance(s)})
    links = _query_rows(
        conn, 'SELECT link_id, from_holder_id, to_holder_id, basis, confidence, status, decided_at '
              'FROM shareholder_identity_links WHERE (from_holder_id=? OR to_holder_id=?) '
              'AND substr(decided_at,1,10) <= ? ORDER BY decided_at', (holder_id, holder_id, as_of))
    if not row or not (holdings or inst_holdings or events):
        meta = {'quality': 'missing', 'disclosure_status': '数据暂不可获取',
                'warnings': ['该股东在 as_of 时点无可见记录（按不存在处理）' if row else 'holder_id 不存在'],
                'data_coverage': cov}
        return _envelope(code, as_of, mode, {'holder_id': holder_id}, meta, ok=False,
                         error='holder_id 不存在或截至 as_of 不可见'), 404
    name = None
    if holdings:
        name = holdings[0].get('name')
    elif events:
        name = events[0].get('person_name')
    else:
        name = row['current_name']
    dates = []
    for h in holdings + inst_holdings:
        d = (h.get('meta') or {}).get('announce_date') or h.get('report_period')
        if d:
            dates.append(str(d)[:10])
    for e in events:
        d = (e.get('meta') or {}).get('announce_date') or e.get('event_date')
        if d:
            dates.append(str(d)[:10])
    holder = {'holder_id': row['holder_id'], 'current_name': name, 'holder_type': row['holder_type'],
              'id_basis': row['id_basis'], 'confidence': row['confidence'],
              'manual_review': row['manual_review'],
              'first_seen': min(dates) if dates else None, 'last_seen': max(dates) if dates else None,
              'name_source': 'as_reported_visible' if (holdings or events) else 'identity_master'}
    periods = [h['report_period'] for h in holdings if h.get('report_period')] + \
              [h['report_period'] for h in inst_holdings if h.get('report_period')]
    warnings = []
    if links:
        warnings.append('存在股东身份合并证据（未确认合并不自动归一，见 identity_links）')
    if not holdings and not inst_holdings:
        warnings.append('该股东在本标的可见期内无持股记录，历史覆盖不足')
    data = {'holder': holder, 'holder_id': holder_id, 'shareholdings': holdings,
            'institutional_holdings': inst_holdings, 'events': events, 'identity_links': links,
            'holding_span': {'first_period': min(periods) if periods else None,
                             'last_period': max(periods) if periods else None,
                             'times_held': len(holdings), 'times_institutional': len(inst_holdings)}}
    has_hold = bool(holdings or inst_holdings)
    quality = 'ok' if has_hold else 'partial'
    disc = '已披露数据' if has_hold else '历史覆盖不足'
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
    pending = []
    pending_counts = {}
    pending_truncated = False
    pending_specs = (
        ('financial_reports', 'report_period', 'statement_type'),
        ('shareholder_counts', 'stat_date', None),
        ('shareholder_holdings', 'report_period', 'holder_id'),
        ('institutional_holdings', 'report_period', 'holder_id'),
        ('shareholder_transactions', 'event_date', 'person_name'),
        ('equity_pledges', 'stat_date', 'holder_id'),
        ('equity_freezes', 'start_date', 'holder_id'),
        ('share_unlocks', 'unlock_date', 'unlock_type'),
    )
    for table, pcol, ecol in pending_specs:
        where = _pending_where(table)
        cnt_sql = 'SELECT COUNT(*) FROM "%s" WHERE %s' % (table, where)
        cnt_args = []
        if code:
            cnt_sql += ' AND code = ?'
            cnt_args.append(code)
        total_here = conn.execute(cnt_sql, cnt_args).fetchone()[0]
        pending_counts[table] = total_here
        if total_here > 100:
            pending_truncated = True
        sql = ('SELECT code, "%s" AS period_key, source_id, raw_ref, announce_date, announce_date_status, '
               'quality_status%s FROM "%s" WHERE %s' % (
                   pcol, (', "%s" AS extra' % ecol) if ecol else '', table, where))
        pargs = []
        if code:
            sql += ' AND code = ?'
            pargs.append(code)
        sql += ' ORDER BY "%s" DESC LIMIT 100' % pcol
        for row in _query_rows(conn, sql, pargs):
            if row.get('announce_date') is None:
                reason = '公告日期缺失'
            elif row.get('announce_date_status') == 'derived_snapshot':
                reason = '旧版质押以 stat_date 顶替公告日'
            else:
                reason = '旧版机构持股借用公司报告公告日'
            row.update({'table': table, 'disclosure_status': '待核验', 'visibility': 'blocked',
                        'pending_reason': reason,
                        'warning': '公告日期未核实，未纳入历史时点计算，不作为已披露结论'})
            if table == 'financial_reports':
                row['report_period'] = row['period_key']
                row['statement_type'] = row.get('extra')
            pending.append(row)
    pending.sort(key=lambda r: (r.get('period_key') or ''), reverse=True)
    if len(pending) > 200:
        pending_truncated = True
        pending = pending[:200]
    data = {'sources': sources, 'recent_runs': recent, 'counts': counts, 'pending_verification': pending,
            'pending_verification_counts': pending_counts,
            'pending_verification_truncated': pending_truncated}
    have_data = any(counts.values()) or bool(sources)
    meta = {'quality': 'ok' if have_data else 'missing',
            'disclosure_status': '已披露数据' if have_data else '数据暂不可获取',
            'warnings': [] if have_data else ['尚未采集任何基本面数据']}
    if pending:
        meta['warnings'].append('存在待核验记录（announce_date 缺失），仅审计展示，不参与历史计算')
    return _envelope(code, as_of, mode, data, meta, ok=have_data), 200


def _model_meta(res):
    """阶段五模型产出的统一 meta：绑定基期引用、公式版本与「模型预测」口径声明。"""
    refs = res.get('base_refs') or []
    first = refs[0] if refs else {}
    warnings = list(res.get('warnings') or [])
    return {
        'source_id': valuation.SOURCE_ID,
        'raw_ref': first.get('raw_ref'),
        'adopted_id': first.get('adopted_id'),
        'announce_date': first.get('announce_date'),
        'fetched_at': first.get('fetched_at'),
        'visibility': 'visible' if refs else 'blocked',
        'formula_version': res.get('formula_version') or valuation.FORMULA_VERSION,
        'quality': 'partial' if warnings else 'ok',
        'disclosure_status': res.get('disclosure_status') or '模型预测',
        'warnings': warnings,
        'input_refs_count': len(refs),
    }


def _model_error(code, as_of, mode, exc):
    status = getattr(exc, 'status', 'missing')
    quality = 'conflict' if status == 'conflict' else 'missing'
    meta = {'quality': quality,
            'disclosure_status': '数据存在差异' if quality == 'conflict' else '数据暂不可获取',
            'warnings': [str(exc)]}
    if getattr(exc, 'applicability', None):
        meta['model_applicability'] = exc.applicability
    return _envelope(code, as_of, mode, {'error': str(exc), 'status': status}, meta, ok=False), 200


def _handle_forecast(conn, code, as_of, mode, one):
    scenario = _opt_enum(one, 'scenario', valuation.SCENARIOS) or None
    try:
        res = valuation.compute_forecast(conn, code, as_of, mode, scenario=scenario)
    except valuation.ValuationError as exc:
        return _model_error(code, as_of, mode, exc)
    return _envelope(code, as_of, mode, res, _model_meta(res), ok=True), 200


def _handle_valuation(conn, code, as_of, mode, one):
    model = _opt_enum(one, 'model', valuation.MODELS, default='dcf')
    scenario = _opt_enum(one, 'scenario', valuation.SCENARIOS) or None
    try:
        res = valuation.compute_valuation(conn, code, as_of, mode, model=model, scenario=scenario)
    except valuation.ValuationError as exc:
        return _model_error(code, as_of, mode, exc)
    meta = _model_meta(res)
    cross_conflict = any((sc.get('fcfe_cross_check') or {}).get('conflict')
                         for sc in (res.get('scenarios') or {}).values())
    if cross_conflict:
        meta['quality'] = 'conflict'
        meta['disclosure_status'] = '数据存在差异'
    ok = bool(res['model_applicability']['applicable']) and res['dcf_range']['value_mid'] is not None
    return _envelope(code, as_of, mode, res, meta, ok=ok), 200


def _handle_score(conn, code, as_of, mode, one):
    """阶段六综合评分：必须同时返回分项、权重、原始指标与覆盖率，不独输出总分。"""
    res = score.compute_score(conn, code, as_of, mode)
    dq = res.get('data_quality') or {}
    meta = {
        'source_id': score.SOURCE_ID,
        'formula_version': res.get('formula_version') or score.FORMULA_VERSION,
        'rule_version': res.get('rule_version'),
        'coverage_rule_version': res.get('coverage_rule_version'),
        'quality': dq.get('quality') or 'partial',
        'disclosure_status': res.get('disclosure_status') or '数据不足',
        'data_coverage': res.get('data_coverage'),
        'warnings': res.get('warnings') or [],
        'reference_only': res.get('total_score') is None,
    }
    return _envelope(code, as_of, mode, res, meta, ok=res.get('total_score') is not None), 200


def _handle_link(conn, code, as_of, mode, one):
    """阶段六联动研究面板：基本面 as_of/mode、技术面 bar_end 双时点隔离；仅研究信息。

    P1-8：先算完基本面并关闭数据库连接，再取 K 线，取数受总时限约束，不长时间占用线程。
    """
    period = _param(one, 'period') or '4'
    fq = _param(one, 'fq') or '1'
    bar_end = _param(one, 'bar_end') or as_of
    market = _param(one, 'market')
    if not market:
        market = '1' if str(code).startswith(('600', '601', '603', '605', '688', '689')) else '0'
    use_chan = (_param(one, 'chan') or '1') != '0'
    sres = score.compute_score(conn, code, as_of, mode)
    try:
        conn.close()  # 基本面计算完成后立即释放连接，K 线取数不占用数据库线程
    except sqlite3.Error:
        pass
    res = link.build_link(None, code, as_of, mode, period, fq, bar_end,
                          market=market, use_chan=use_chan, score_result=sres)
    dq = res.get('data_quality') or {}
    tech = res.get('technical') or {}
    meta = {
        'source_id': link.SOURCE_ID,
        'formula_version': res.get('formula_version') or link.FORMULA_VERSION,
        'rule_version': res.get('rule_version'),
        'score_rule_version': res.get('score_rule_version'),
        'coverage_rule_version': res.get('coverage_rule_version'),
        'quality': dq.get('quality') or 'partial',
        'disclosure_status': dq.get('disclosure_status') or '数据不足',
        'data_coverage': (res.get('fundamental') or {}).get('data_coverage'),
        'warnings': res.get('warnings') or [],
        'bar_end': bar_end, 'period': period, 'fq': fq, 'market': market,
        'research_only': True, 'does_not_override_chan_signals': True,
        'technical_available': bool(tech.get('available')),
    }
    ok = (res.get('agreement') or {}).get('status') != 'insufficient' and bool(tech.get('available'))
    return _envelope(code, as_of, mode, res, meta, ok=ok), 200


def _pending_endpoint(name, code, as_of, mode):
    stage, warn = PENDING_STAGE[name]
    if name == 'industry':
        warn = ('现有同业分位能力尚未封装为只读接口；本端点按统一包络返回占位，'
                '未声称行业接口已完成')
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
        if period not in ('0', '1', '2', '3', '4', '5', '6', '7', '10', '11', '12', 'fs'):
            raise _BadRequest('period 取值非法')
        bar_end = _param(one, 'bar_end') or as_of
        if not _valid_date(bar_end):
            raise _BadRequest('bar_end 必须为合法日期 YYYY-MM-DD')
        if bar_end > as_of:
            raise _BadRequest('bar_end 不能晚于 as_of')
        _opt_enum(one, 'market', ('0', '1'), default='1')
        _opt_enum(one, 'fq', ('0', '1', '2'))
        _opt_enum(one, 'chan', ('0', '1'), default='1')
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
    if name == 'forecast':
        return _handle_forecast(conn, code, as_of, mode, one)
    if name == 'valuation':
        return _handle_valuation(conn, code, as_of, mode, one)
    if name == 'score':
        return _handle_score(conn, code, as_of, mode, one)
    if name == 'link':
        return _handle_link(conn, code, as_of, mode, one)
    raise _BadRequest('未知端点')


def _config_digests():
    """估值参数集及评分/联动/风险/行业规则的规范化内容摘要（内容变即改变哈希与缓存键）。"""
    out = {}
    for name, loader in (
        ('valuation_params', valuation.load_config),
        ('score_rules', score.load_config),
        ('link_rules', link.load_config),
        ('risk_rules', risks.load_config),
        ('industry_peers', industry.load_peer_config),
    ):
        try:
            out[name] = timegate.config_digest(loader())
        except (OSError, ValueError, TypeError):
            out[name] = 'unavailable'
    return out


def _config_stamp():
    parts = [metrics.FORMULA_VERSION, valuation.FORMULA_VERSION,
             score.FORMULA_VERSION, link.FORMULA_VERSION]
    for p in (risks.config_path(), industry.config_path(), valuation.config_path(),
              score.config_path(), link.config_path()):
        try:
            parts.append(os.stat(p).st_mtime_ns)
        except OSError:
            parts.append(None)
    parts.append(tuple(sorted(_config_digests().items())))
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


def input_hash_for(name, code, as_of, mode, data, query=''):
    """API 与 CLI 共用的唯一 input_hash 计算入口（含全部引用、配置内容摘要与 K 线摘要）。"""
    raw_ids, adopted_ids = timegate.collect_refs(data)
    params = {}
    for kv in (query or '').split('&'):
        k, _, v = kv.partition('=')
        if k and k != 'mode':
            params[k] = v
    extra = {}
    if name == 'link':
        bd = ((data or {}).get('technical') or {}).get('bars_digest')
        if bd:
            extra['bars_digest'] = bd
    return timegate.input_hash(
        code, as_of, mode, params=params, raw_ids=raw_ids, adopted_ids=adopted_ids,
        rule_version=_rule_version(), coverage_rule_version=coverage.COVERAGE_RULE_VERSION,
        formula_version=metrics.FORMULA_VERSION + (
            '+' + valuation.FORMULA_VERSION if name in ('forecast', 'valuation') else '') + (
            '+' + score.FORMULA_VERSION if name in ('score', 'overview') else '') + (
            '+' + link.FORMULA_VERSION if name == 'link' else ''),
        industry_version=_industry_version(),
        config_digests=_config_digests(), extra=extra)


def _db_flow(name, code, as_of, mode, one, query):
    base_key = (name, code, as_of, mode, query or '', os.path.abspath(store.db_path()), _config_stamp())
    stamp = _db_stamp()
    cached = _cache_lookup(base_key, stamp)
    if cached is not None:
        return cached, 200
    conn = None
    try:
        conn = _open_ro()
        payload, status = _execute(conn, name, code, as_of, mode, one)
        if isinstance(payload, dict) and isinstance(payload.get('meta'), dict):
            payload['meta']['input_hash'] = input_hash_for(
                name, code, as_of, mode, payload.get('data'), query=query)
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
