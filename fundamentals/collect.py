"""基本面数据中心采集 CLI（独立于 HTTP 请求链路，独占写 tools/fundamentals.db）。

用法：
  python -m fundamentals.collect --code 601808
  python -m fundamentals.collect --code 601808 --annual 5 --quarters 12 --cross-check
"""
import argparse
import json
import re
import sys
import time
from datetime import date, timedelta

from . import normalize, store, timegate
from .sources import akshare_em, baostock, cninfo, registry

CODE_RE = re.compile(r'^\d{6}$')
STATEMENTS = ('income', 'balance', 'cashflow')
ADOPT_RULE_VERSION = 'adopt-1.1'


def _log(msg):
    sys.stdout.write(msg + '\n')
    sys.stdout.flush()


def pick_periods(income_rows, annual, quarters):
    dated = sorted({normalize.parse_date(r.get('REPORT_DATE')) for r in income_rows} - {None})
    latest = dated[-quarters:] if quarters else []
    fy = [d for d in dated if d[5:10] == '12-31'][-annual:]
    return sorted(set(latest) | set(fy), reverse=True)


def _insert_failed_run(conn, spec, started, error):
    now = store.now_iso()
    store.insert_fetch_run(conn, {
        'run_id': store.new_id('run'), 'source_id': spec['source_id'], 'provider_key': spec['provider_key'],
        'dataset': spec['dataset'], 'endpoint': spec.get('endpoint'), 'started_at': started,
        'fetched_at': now, 'finished_at': now, 'http_status': None, 'row_count': 0,
        'raw_ids_json': '[]', 'error': str(error)[:500], 'quality_status': 'error', 'disclosure_status': '待核验',
    })


def _insert_fetch_run(conn, source_id, spec, batch, started, run_id, raw_ids, coverage, row_count,
                      quality='ok', error=None):
    now = store.now_iso()
    store.insert_fetch_run(conn, {
        'run_id': run_id, 'source_id': source_id, 'provider_key': spec['provider_key'],
        'dataset': spec['dataset'], 'endpoint': batch.endpoint or spec['endpoint'],
        'params_json': json.dumps(batch.params, ensure_ascii=False, sort_keys=True),
        'started_at': started, 'fetched_at': now, 'finished_at': store.now_iso(), 'http_status': batch.http_status,
        'row_count': row_count, 'field_coverage': round(sum(coverage) / len(coverage), 4) if coverage else None,
        'raw_ids_json': json.dumps(raw_ids, ensure_ascii=False), 'error': error,
        'quality_status': quality, 'disclosure_status': '待核验' if error else None,
    })


def collect_statement(conn, spec, code, statement, rows, target_periods):
    """落库 raw_records + source_fetch_runs + financial_reports（只追加）。返回 raw_id 映射。"""
    started = store.now_iso()
    run_id = store.new_id('run')
    raw_ids = []
    coverage = []
    raw_by_period = {}
    for row in rows:
        period = normalize.parse_date(row.get('REPORT_DATE'))
        if period not in target_periods:
            continue
        update = normalize.parse_date(row.get('UPDATE_DATE')) or ''
        announce = normalize.parse_date(row.get('NOTICE_DATE'))
        source_record_id = '%s|%s' % (period, update) if (period and update) else ''
        basis = 'vendor' if source_record_id else 'derived'
        raw_json = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        chash = store.content_hash(row)
        if basis == 'derived':
            source_record_id = 'derived:%s' % chash[:16]
        raw_id = store.raw_id_for(spec['source_id'], spec['dataset'], code, period, source_record_id, update, chash)
        rec = {
            'raw_id': raw_id, 'source_id': spec['source_id'], 'provider_key': spec['provider_key'],
            'dataset': statement, 'code': code, 'period_key': period, 'source_record_id': source_record_id,
            'source_record_id_basis': basis, 'raw_version': update, 'content_hash': chash, 'raw_json': raw_json,
            'fetch_run_id': run_id, 'endpoint': spec['endpoint'],
            'params_json': json.dumps({'symbol': akshare_em.em_symbol(code)}, ensure_ascii=False),
            'http_status': 200, 'fetched_at': store.now_iso(), 'announce_date': announce,
            'announce_date_status': 'known' if announce else 'missing',
            'announce_date_missing_reason': None if announce else 'NOTICE_DATE 缺失',
            'announce_date_source_attempted': 'NOTICE_DATE', 'parse_status': 'parsed',
            'normalize_version': normalize.NORMALIZE_VERSION,
            'quality_status': 'ok' if announce else 'partial',
        }
        rid, _created = store.insert_raw_record(conn, rec)
        raw_ids.append(rid)
        raw_by_period[period] = rid
        coverage.append(normalize.field_coverage(statement, row))
        same = conn.execute('SELECT 1 FROM financial_reports WHERE raw_ref=?', (rid,)).fetchone()
        if same:
            continue
        prev = conn.execute(
            'SELECT MAX(data_version) AS v FROM financial_reports WHERE code=? AND report_period=? '
            'AND statement_type=? AND source_id=?', (code, period, statement, spec['source_id'])).fetchone()
        meta = {
            'code': code, 'source_id': spec['source_id'], 'source_record_id': source_record_id,
            'provider_key': spec['provider_key'], 'source_endpoint': spec['endpoint'],
            'source_version': None, 'fetch_run_id': run_id,
            'raw_ref': rid, 'raw_version': update, 'data_version': int(prev['v'] or 0) + 1,
            'fetched_at': rec['fetched_at'],
        }
        normalize.insert_financial_report(conn, normalize.normalize_statement(statement, row, meta))
    _insert_fetch_run(conn, spec['source_id'], spec, akshare_em.RawBatch(
        source_id=spec['source_id'], dataset=spec['dataset'], endpoint=spec['endpoint'],
        params={'symbol': akshare_em.em_symbol(code)}), started, run_id, raw_ids, coverage, len(raw_ids))
    return raw_ids, raw_by_period


ANN_TITLE_PATTERNS = {
    'FY': ('%s年年度报告', '%s年度报告'),
    'H1': ('%s年半年度报告',),
    'Q1': ('%s年第一季度报告', '%s年一季度报告'),
    'Q3': ('%s年第三季度报告', '%s年三季度报告'),
}
ANN_EXCLUDE_WORDS = ('摘要', 'H股', '英文', '修订', '更正', '已取消', '取消', '补充', '回复', '问询', '更新')


def _title_norm(s):
    return re.sub(r'\s+', '', s or '')


def match_announcement(period, ann_rows):
    rtype = {'03-31': 'Q1', '06-30': 'H1', '09-30': 'Q3', '12-31': 'FY'}.get(period[5:10])
    pats = ANN_TITLE_PATTERNS.get(rtype)
    if not pats:
        return None
    year = period[:4]
    patterns = [re.compile(re.escape(p % year) + r'(?:全文|正文|A股|（全文）|\(全文\))?$') for p in pats]
    cands = []
    for a in ann_rows:
        if a.get('category') != rtype or not a.get('announcement_id') or not a.get('announce_date'):
            continue
        title = _title_norm(a.get('title'))
        if any(x in title for x in ANN_EXCLUDE_WORDS):
            continue
        if any(p.search(title) for p in patterns):
            cands.append(a)
    cands.sort(key=lambda a: a['announce_date'])
    return cands[0] if cands else None


def _open_value_conflicts(conn, code, statement, period):
    rows = store.latest_conflicts(conn, code=code, dataset='financial_reports:%s' % statement,
                                  period_key=period, resolution_status='open')
    return [r for r in rows if r['conflict_type'] == 'value_differ']


def _authority_adopted(conn, code, dataset, period, chosen_ref=None):
    """已有【人工】authority 且 status=adopted 的采用记录（可选限定 chosen_raw_ref）。返回最新一条。

    旧版自动采集误标为 authority（adopt-1.0 / cli:collect）不算，按 priority_rule 对待。
    """
    sql = ("SELECT * FROM adopted_records WHERE code=? AND dataset=? AND period_key=? "
           "AND adoption_basis='authority' AND status='adopted'")
    args = [code, dataset, period]
    if chosen_ref is not None:
        sql += ' AND chosen_raw_ref=?'
        args.append(chosen_ref)
    sql += ' ORDER BY adopted_at DESC, rowid DESC'
    for row in conn.execute(sql, args).fetchall():
        if normalize.is_manual_authority(dict(row)):
            return row
    return None


def verify_with_cninfo(conn, code, targets, raw_by_stmt):
    """巨潮公告日核对，并按优先级规则追加 adopted_records / source_conflicts。返回统计。

    公告日核对通过只代表公告层一致，采用依据记为 priority_rule、置信度 <1；存在未决数值冲突的
    期次写 status='conflict' 并在候选中列出冲突双方。科目级核对通过后才使用 authority。
    """
    spec = registry.spec_of('cninfo:announcement')
    started = store.now_iso()
    run_id = store.new_id('run')
    try:
        batch = cninfo.fetch_periodic_announcements(code, min(targets)[:4] + '-01-01', store.today())
    except Exception as e:
        _insert_failed_run(conn, spec, started, e)
        conn.commit()
        raise
    raw_ids, adopted, conflicts, missing, matched = [], 0, 0, [], 0
    for period in targets:
        ann = match_announcement(period, batch.rows)
        if not ann:
            missing.append(period)
            continue
        matched += 1
        chash = store.content_hash(ann)
        ann_raw_id = store.raw_id_for(spec['source_id'], 'announcement', code, period,
                                      ann['announcement_id'], '', chash)
        rid, _c = store.insert_raw_record(conn, {
            'raw_id': ann_raw_id, 'source_id': spec['source_id'], 'provider_key': 'cninfo',
            'dataset': 'announcement', 'code': code, 'period_key': period,
            'source_record_id': ann['announcement_id'], 'source_record_id_basis': 'vendor', 'raw_version': '',
            'content_hash': chash, 'raw_json': json.dumps(ann, ensure_ascii=False, sort_keys=True),
            'fetch_run_id': run_id, 'endpoint': spec['endpoint'],
            'params_json': json.dumps({'code': code, 'seDate': batch.params.get('start')}, ensure_ascii=False),
            'http_status': 200, 'fetched_at': store.now_iso(), 'announce_date': ann['announce_date'],
            'announce_date_status': 'known', 'announce_date_source_attempted': 'cninfo announcementTime',
            'parse_status': 'parsed', 'normalize_version': normalize.NORMALIZE_VERSION, 'quality_status': 'ok',
        })
        raw_ids.append(rid)
        for statement in STATEMENTS:
            akshare_raw = raw_by_stmt.get((statement, period))
            if not akshare_raw:
                continue
            ad = conn.execute('SELECT announce_date FROM raw_records WHERE raw_id=?', (akshare_raw,)).fetchone()
            em_date = ad['announce_date'] if ad else None
            date_ok = (em_date == ann['announce_date'])
            value_conflicts = _open_value_conflicts(conn, code, statement, period)
            candidates = [akshare_raw]
            for c in value_conflicts:
                for x in (c['raw_id_a'], c['raw_id_b']):
                    if x and x not in candidates:
                        candidates.append(x)
            adopted_ok = date_ok and not value_conflicts
            now = store.now_iso()
            locked = _authority_adopted(conn, code, 'financial_reports:%s' % statement, period)
            if locked:
                aid = locked['adopted_id']
                created = False
            else:
                aid, created = store.insert_adopted(conn, {
                    'adopted_id': store.new_id('adopt'), 'code': code,
                    'dataset': 'financial_reports:%s' % statement, 'period_key': period,
                    'as_of': store.today(), 'adoption_rule_version': ADOPT_RULE_VERSION,
                    'chosen_raw_ref': akshare_raw,
                    'chosen_fact_pk': '%s|%s|financial_reports:%s|akshare_em' % (code, period, statement),
                    'candidate_raw_refs_json': json.dumps(candidates, ensure_ascii=False),
                    'authority_ref': ann['url'], 'adoption_basis': 'priority_rule',
                    'confidence': 0.9 if adopted_ok else 0.5,
                    'status': 'adopted' if adopted_ok else 'conflict',
                    'adopted_by': 'cli:collect', 'adopted_at': now, 'announce_date': ann['announce_date'],
                    'valid_from': ann['announce_date'], 'valid_to': None,
                })
            if created and adopted_ok:
                adopted += 1
            if not adopted_ok and not locked:
                conflicts += 1
            if not date_ok:
                store.record_conflict(conn, {
                    'code': code, 'dataset': 'financial_reports:%s' % statement, 'period_key': period,
                    'raw_id_a': akshare_raw, 'raw_id_b': rid, 'provider_a': 'akshare_em', 'provider_b': 'cninfo',
                    'source_id_a': 'akshare_em:%s' % akshare_em.FUNCS[statement],
                    'source_id_b': spec['source_id'], 'field_diffs_json': json.dumps(
                        {'announce_date': [em_date, ann['announce_date']]}, ensure_ascii=False),
                    'conflict_type': 'announce_mismatch', 'authority_ref': ann['url'], 'adopted_id': aid,
                })
    _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                      [1.0] * len(raw_ids), len(raw_ids), quality='ok' if not missing else 'partial')
    return {'total': len(targets), 'matched': matched, 'adopted': adopted,
            'conflicts': conflicts, 'missing': missing, 'announcements': len(batch.rows)}


def cross_check_baostock(conn, code, targets, raw_by_stmt):
    """BaoStock 年度盈利指标交叉校验：逐期隔离失败，多源不一致写冲突台账（已有 authority 采用不降级）。"""
    spec = registry.spec_of('baostock:query_profit_data')
    out = {'checked': 0, 'conflicts': 0, 'inserted': 0, 'failed': []}
    for period in targets:
        if period[5:10] != '12-31':
            continue
        started, run_id = store.now_iso(), store.new_id('run')
        try:
            batch = baostock.fetch_profit(code, int(period[:4]), 4)
        except Exception as e:
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            out['failed'].append(period)
            continue
        try:
            r = _cross_check_period(conn, spec, code, period, batch, raw_by_stmt, started, run_id)
            for k in ('checked', 'conflicts', 'inserted'):
                out[k] += r[k]
            conn.commit()
        except Exception as e:
            conn.rollback()
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            out['failed'].append(period)
        time.sleep(0.1)
    return out


def _cross_check_period(conn, spec, code, period, batch, raw_by_stmt, started, run_id):
    checked = conflicts = inserted = 0
    rows = [r for r in batch.rows if normalize.parse_date(r.get('statDate')) == period]
    raw_ids, coverage = [], []
    for row in rows:
        announce = normalize.parse_date(row.get('pubDate'))
        chash = store.content_hash(row)
        raw_id = store.raw_id_for(spec['source_id'], spec['dataset'], code, period, '', announce or '', chash)
        rid, _c = store.insert_raw_record(conn, {
            'raw_id': raw_id, 'source_id': spec['source_id'], 'provider_key': 'baostock',
            'dataset': 'income', 'code': code, 'period_key': period, 'source_record_id': '',
            'source_record_id_basis': 'derived', 'raw_version': announce or '',
            'content_hash': chash, 'raw_json': json.dumps(row, ensure_ascii=False, sort_keys=True),
            'fetch_run_id': run_id, 'endpoint': spec['endpoint'],
            'params_json': json.dumps(batch.params, ensure_ascii=False), 'http_status': 200,
            'fetched_at': store.now_iso(), 'announce_date': announce,
            'announce_date_status': 'known' if announce else 'missing',
            'announce_date_source_attempted': 'pubDate', 'parse_status': 'parsed',
            'normalize_version': normalize.NORMALIZE_VERSION, 'quality_status': 'ok' if announce else 'partial',
        })
        raw_ids.append(rid)
        meta = {'code': code, 'source_id': spec['source_id'], 'source_record_id': '',
                'provider_key': 'baostock', 'source_endpoint': spec['endpoint'], 'source_version': None,
                'fetch_run_id': run_id, 'raw_ref': rid, 'raw_version': announce or '',
                'data_version': 1, 'fetched_at': store.now_iso()}
        normalize.insert_financial_report(conn, normalize.normalize_baostock_profit(row, meta))
        coverage.append(1.0)
        inserted += 1
        akshare_raw = raw_by_stmt.get(('income', period))
        if akshare_raw:
            checked += 1
            a = conn.execute('SELECT items_json FROM financial_reports WHERE raw_ref=? AND statement_type=?',
                             (akshare_raw, 'income')).fetchone()
            b = conn.execute('SELECT items_json FROM financial_reports WHERE raw_ref=?', (rid,)).fetchone()
            diffs = timegate._field_diffs(
                json.loads(a['items_json']) if a else {}, json.loads(b['items_json']) if b else {},
                ('TOTAL_OPERATE_INCOME', 'NETPROFIT'))
            if diffs:
                conflicts += 1
                store.record_conflict(conn, {
                    'code': code, 'dataset': 'financial_reports:income', 'period_key': period,
                    'raw_id_a': akshare_raw, 'raw_id_b': rid, 'provider_a': 'akshare_em',
                    'provider_b': 'baostock', 'source_id_a': 'akshare_em:stock_profit_sheet_by_report_em',
                    'source_id_b': spec['source_id'],
                    'field_diffs_json': json.dumps(diffs, ensure_ascii=False), 'conflict_type': 'value_differ',
                })
                if not _authority_adopted(conn, code, 'financial_reports:income', period):
                    store.insert_adopted(conn, {
                        'adopted_id': store.new_id('adopt'), 'code': code,
                        'dataset': 'financial_reports:income', 'period_key': period,
                        'as_of': store.today(), 'adoption_rule_version': ADOPT_RULE_VERSION,
                        'chosen_raw_ref': akshare_raw,
                        'chosen_fact_pk': '%s|%s|financial_reports:income|akshare_em' % (code, period),
                        'candidate_raw_refs_json': json.dumps([akshare_raw, rid], ensure_ascii=False),
                        'adoption_basis': 'priority_rule', 'confidence': 0.5, 'status': 'conflict',
                        'adopted_by': 'cli:collect', 'adopted_at': store.now_iso(),
                    })
    _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, coverage,
                      len(raw_ids))
    return {'checked': checked, 'conflicts': conflicts, 'inserted': inserted}


SH_QUARTER = {'03-31': '1', '06-30': '2', '09-30': '3', '12-31': '4'}


def _announce_of(conn, code, period):
    """定期报告公告日：取该期财报最早公告日，其次巨潮公告核对记录；均无则 None（§6.4 不顶替）。"""
    row = conn.execute(
        "SELECT MIN(announce_date) AS d FROM financial_reports WHERE code=? AND report_period=? "
        "AND announce_date IS NOT NULL", (code, period)).fetchone()
    if row and row['d']:
        return row['d']
    row = conn.execute(
        "SELECT MIN(announce_date) AS d FROM raw_records WHERE code=? AND dataset='announcement' "
        "AND period_key=? AND announce_date IS NOT NULL", (code, period)).fetchone()
    return row['d'] if row and row['d'] else None


def _raw_common_store(conn, spec, code, dataset, period_key, source_record_id, raw_version, row, announce, run_id,
                      params):
    """落 raw_records（只追加幂等），返回 (raw_id, fetched_at)。"""
    chash = store.content_hash(row)
    raw_id = store.raw_id_for(spec['source_id'], dataset, code, period_key, source_record_id, raw_version or '', chash)
    fetched = store.now_iso()
    rid, _c = store.insert_raw_record(conn, {
        'raw_id': raw_id, 'source_id': spec['source_id'], 'provider_key': spec['provider_key'],
        'dataset': dataset, 'code': code, 'period_key': period_key, 'source_record_id': source_record_id,
        'source_record_id_basis': 'vendor' if source_record_id else 'derived', 'raw_version': raw_version or '',
        'content_hash': chash, 'raw_json': json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
        'fetch_run_id': run_id, 'endpoint': spec['endpoint'], 'params_json': json.dumps(params, ensure_ascii=False),
        'http_status': 200, 'fetched_at': fetched, 'announce_date': announce,
        'announce_date_status': 'known' if announce else 'missing',
        'announce_date_missing_reason': None if announce else '数据源未提供公告日期',
        'announce_date_source_attempted': spec['dataset'], 'parse_status': 'parsed',
        'normalize_version': normalize.NORMALIZE_VERSION, 'quality_status': 'ok' if announce else 'partial',
    })
    return rid, fetched


def _fact_meta(code, spec, source_record_id, rid, raw_version, run_id, fetched_at, **extra):
    meta = {'code': code, 'source_id': spec['source_id'], 'source_record_id': source_record_id,
            'provider_key': spec['provider_key'], 'source_endpoint': spec['endpoint'], 'source_version': None,
            'fetch_run_id': run_id, 'raw_ref': rid, 'raw_version': raw_version or '', 'data_version': 1,
            'fetched_at': fetched_at}
    meta.update(extra)
    return meta


def _adopt(conn, code, dataset, period_key, raw_ref, announce):
    """单源采用：有公告日才写采用指针（无公告日按 §6.4 保持不可见）；已有 authority 采用不降级覆盖。"""
    if not announce:
        return
    if _authority_adopted(conn, code, dataset, period_key, chosen_ref=raw_ref):
        return
    store.insert_adopted(conn, {
        'adopted_id': store.new_id('adopt'), 'code': code, 'dataset': dataset, 'period_key': period_key,
        'as_of': store.today(), 'adoption_rule_version': ADOPT_RULE_VERSION, 'chosen_raw_ref': raw_ref,
        'candidate_raw_refs_json': json.dumps([raw_ref], ensure_ascii=False), 'adoption_basis': 'priority_rule',
        'confidence': 0.9, 'status': 'adopted', 'adopted_by': 'cli:collect', 'adopted_at': store.now_iso(),
        'announce_date': announce, 'valid_from': announce, 'valid_to': None,
    })


def collect_shareholder_counts(conn, code):
    spec = registry.spec_of('akshare_em:stock_zh_a_gdhs_detail_em')
    started, run_id = store.now_iso(), store.new_id('run')
    try:
        batch = akshare_em.fetch_shareholder_counts(code)
    except Exception as e:
        _insert_failed_run(conn, spec, started, e)
        conn.commit()
        raise
    raw_ids, n, parsed = [], 0, 0
    for row in batch.rows:
        stat_date = normalize.parse_date(row.get('股东户数统计截止日'))
        if not stat_date:
            continue
        announce = normalize.parse_date(row.get('股东户数公告日期'))
        holder_count = normalize._num(row.get('股东户数-本次'))
        srid = '%s|%s' % (stat_date, announce or '')
        rid, fetched = _raw_common_store(conn, spec, code, 'shareholder_counts', stat_date, srid, announce or '', row,
                                         announce, run_id, batch.params)
        raw_ids.append(rid)
        if holder_count is None:
            continue
        parsed += 1
        meta = _fact_meta(code, spec, srid, rid, announce or '', run_id, fetched)
        if normalize.insert_fact(conn, 'shareholder_counts', normalize.normalize_shareholder_count(row, meta)):
            n += 1
        _adopt(conn, code, 'shareholder_counts', stat_date, rid, announce)
    if batch.rows and parsed == 0:
        _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, [1.0] * len(raw_ids),
                          len(batch.rows), quality='error', error='字段解析失败：全部行无法解析（可能字段改名）')
        conn.commit()
        return {'rows': 0, 'raw': len(raw_ids), 'error': '字段解析失败'}
    _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, [1.0] * len(raw_ids),
                      len(raw_ids))
    return {'rows': n, 'raw': len(raw_ids)}


def collect_top_holders(conn, code, periods):
    spec = registry.spec_of('akshare_em:stock_gdfx_top_10_em')
    out = {'periods': 0, 'rows': 0, 'missing_announce': 0, 'failed_periods': []}
    for period in sorted(periods):
        started, run_id = store.now_iso(), store.new_id('run')
        try:
            batch = akshare_em.fetch_top_holders(code, period)
        except Exception as e:
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            out['failed_periods'].append(period)
            continue
        try:
            announce = _announce_of(conn, code, period)
            raw_ids, pending, parsed = [], [], 0
            for row in batch.rows:
                name = normalize.text(row.get('股东名称'))
                if not name:
                    continue
                srid = '%s|%s' % (period, name)
                rid, fetched = _raw_common_store(conn, spec, code, 'shareholder_holdings', period, srid,
                                                 announce or '', row, announce, run_id, batch.params)
                raw_ids.append(rid)
                shares = normalize._num(row.get('持股数'))
                if shares is None:
                    continue
                parsed += 1
                kind, id_key = normalize.holder_identity(code, name)
                hid = normalize.ensure_shareholder(
                    conn, name, 'holder' if kind == 'inst' else 'person', key_kind=kind, id_key=id_key,
                    source_ref=rid, seen_date=announce)
                if kind != 'inst':
                    for other in conn.execute(
                            "SELECT holder_id FROM shareholders WHERE current_name=? AND holder_id<>? "
                            "AND id_basis IN ('name','person') ORDER BY holder_id", (name, hid)).fetchall():
                        normalize.record_identity_candidate(
                            conn, other['holder_id'], hid, 'same_name_cross_company',
                            {'name': name, 'code': code, 'holder_id': hid, 'other': other['holder_id']},
                            confidence=0.3)
                ex = conn.execute(
                    'SELECT data_version FROM shareholder_holdings WHERE raw_ref=? AND holder_id=? '
                    'AND report_period=? AND source_id=?', (rid, hid, period, spec['source_id'])).fetchone()
                if ex:
                    dv = ex['data_version']
                else:
                    prev = conn.execute(
                        'SELECT MAX(data_version) AS v FROM shareholder_holdings WHERE code=? AND report_period=? '
                        'AND holder_id=? AND source_id=?', (code, period, hid, spec['source_id'])).fetchone()
                    dv = int(prev['v'] or 0) + 1
                meta = _fact_meta(code, spec, srid, rid, announce or '', run_id, fetched, holder_id=hid,
                                  data_version=dv)
                rec = normalize.normalize_shareholder_holding(row, period, announce, meta)
                if normalize.insert_fact(conn, 'shareholder_holdings', rec):
                    out['rows'] += 1
                pending.append((rec, rid, announce))
                if not announce:
                    out['missing_announce'] += 1
            if batch.rows and parsed == 0:
                _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                                  [1.0] * len(raw_ids), len(batch.rows), quality='error',
                                  error='字段解析失败：全部行无法解析（可能字段改名）')
                conn.commit()
                out['failed_periods'].append(period)
                continue
            if batch.rows:
                out['periods'] += 1
            # 采用键不含名次：按持有人聚合，席内稳定序号与闸门排序一致（-shares, rank, raw_ref）
            by_holder = {}
            for rec, rid, ann in pending:
                by_holder.setdefault(rec['holder_id'], []).append((rec, rid, ann))
            for hid, lst in by_holder.items():
                lst.sort(key=lambda t: (-(t[0].get('shares') or 0.0),
                                        t[0].get('rank') if t[0].get('rank') is not None else 999, t[1]))
                for seq, (rec, rid, ann) in enumerate(lst):
                    _adopt(conn, code, 'shareholder_holdings:%s:%s' % (hid, seq), period, rid, ann)
            _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                              [1.0] * len(raw_ids), len(raw_ids))
            conn.commit()
        except Exception as e:
            conn.rollback()
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            out['failed_periods'].append(period)
            continue
        time.sleep(0.3)
    return out


def collect_institution_holdings(conn, code, periods):
    """机构持股：数据源无机构自身披露日，按 §6.4 公告日置空（待核验），不借用上市公司报告公告日。"""
    spec = registry.spec_of('akshare_em:stock_institute_hold_detail')
    out = {'periods': 0, 'rows': 0, 'missing_announce': 0, 'failed_periods': []}
    for period in sorted(periods)[-4:]:
        q = SH_QUARTER.get(period[5:10])
        if not q:
            continue
        quarter = '%s%s' % (period[:4], q)
        started, run_id = store.now_iso(), store.new_id('run')
        try:
            batch = akshare_em.fetch_institution_holdings(code, quarter)
        except Exception as e:
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            out['failed_periods'].append(period)
            continue
        try:
            raw_ids, parsed = [], 0
            for row in batch.rows:
                name = normalize.text(row.get('持股机构全称')) or normalize.text(row.get('持股机构简称'))
                if not name:
                    continue
                inst_code = normalize.text(row.get('持股机构代码'))
                srid = '%s|%s' % (quarter, inst_code or name)
                rid, fetched = _raw_common_store(conn, spec, code, 'institutional_holdings', period, srid,
                                                 '', row, None, run_id, batch.params)
                raw_ids.append(rid)
                if normalize._num(row.get('持股数')) is None:
                    continue
                parsed += 1
                hid = normalize.ensure_shareholder(conn, name, normalize.text(row.get('持股机构类型')),
                                                   key_kind='inst', id_key=inst_code or name, source_ref=rid,
                                                   seen_date=None)
                meta = _fact_meta(code, spec, srid, rid, '', run_id, fetched, holder_id=hid)
                rec = normalize.normalize_institution_holding(row, period, None, meta)
                if normalize.insert_fact(conn, 'institutional_holdings', rec):
                    out['rows'] += 1
                out['missing_announce'] += 1
            if batch.rows and parsed == 0:
                _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                                  [1.0] * len(raw_ids), len(batch.rows), quality='error',
                                  error='字段解析失败：全部行无法解析（可能字段改名）')
                conn.commit()
                out['failed_periods'].append(period)
                continue
            if batch.rows:
                out['periods'] += 1
            _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                              [1.0] * len(raw_ids), len(raw_ids))
            conn.commit()
        except Exception as e:
            conn.rollback()
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            out['failed_periods'].append(period)
            continue
        time.sleep(0.3)
    return out


def collect_holder_transactions(conn, code):
    spec_id = 'akshare_em:stock_share_hold_change_sse' if code.startswith('6') else \
        'akshare_em:stock_share_hold_change_szse'
    spec = registry.spec_of(spec_id)
    started, run_id = store.now_iso(), store.new_id('run')
    try:
        batch = akshare_em.fetch_holder_transactions(code)
    except Exception as e:
        _insert_failed_run(conn, spec, started, e)
        conn.commit()
        raise
    raw_ids, n, parsed, pending = [], 0, 0, []
    for row in batch.rows:
        event_date = normalize.parse_date(row.get('变动日期'))
        person, _related = normalize.transaction_person(row)
        shares_raw = normalize._num(row.get('变动数'))
        if shares_raw is None:
            shares_raw = normalize._num(row.get('变动股份数量'))
        if not event_date or not person or shares_raw is None or shares_raw == 0:
            continue
        parsed += 1
        announce = normalize.parse_date(row.get('填报日期'))
        price = normalize._num(row.get('变动平均价格'))
        if price is None:
            price = normalize._num(row.get('成交均价'))
        srid = '%s|%s|%s|%s' % (event_date, person, '%.4f' % abs(shares_raw),
                                ('%.4f' % price) if price is not None else '')
        rid, fetched = _raw_common_store(conn, spec, code, 'shareholder_transactions', event_date, srid,
                                         announce or '', row, announce, run_id, batch.params)
        raw_ids.append(rid)
        hid = normalize.ensure_shareholder(conn, person, 'person', key_kind='person',
                                           id_key='%s|%s' % (code, person), source_ref=rid, seen_date=event_date)
        for other in conn.execute(
                "SELECT holder_id FROM shareholders WHERE current_name=? AND holder_id<>? "
                "AND id_basis IN ('person','name') ORDER BY holder_id", (person, hid)).fetchall():
            normalize.record_identity_candidate(
                conn, other['holder_id'], hid, 'same_name_cross_company',
                {'name': person, 'code': code, 'holder_id': hid, 'other': other['holder_id']}, confidence=0.3)
        ex = conn.execute(
            'SELECT data_version FROM shareholder_transactions WHERE raw_ref=? AND source_id=?',
            (rid, spec['source_id'])).fetchone()
        if ex:
            dv = ex['data_version']
        else:
            prev = conn.execute(
                'SELECT MAX(data_version) AS v FROM shareholder_transactions WHERE code=? AND event_date=? '
                'AND person_name=? AND source_id=?', (code, event_date, person, spec['source_id'])).fetchone()
            dv = int(prev['v'] or 0) + 1
        rec = normalize.normalize_holder_transaction(
            row, _fact_meta(code, spec, srid, rid, announce or '', run_id, fetched, holder_id=hid,
                            data_version=dv))
        if not rec:
            continue
        if normalize.insert_fact(conn, 'shareholder_transactions', rec):
            n += 1
        pending.append((rec, rid, announce))
    if batch.rows and parsed == 0:
        _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, [1.0] * len(raw_ids),
                          len(batch.rows), quality='error', error='字段解析失败：全部行无法解析（可能字段改名）')
        return {'rows': 0, 'raw': len(raw_ids), 'error': '字段解析失败'}
    by_bucket = {}
    for rec, rid, ann in pending:
        key = (rec['event_date'], rec['person_name'], rec['event_type'], rec['shares'], rec['price'])
        by_bucket.setdefault(key, []).append((rec, rid, ann))
    for key, lst in by_bucket.items():
        lst.sort(key=lambda t: t[1])
        for seq, (rec, rid, ann) in enumerate(lst):
            _adopt(conn, code, 'shareholder_transactions:%s' % normalize.txn_key(dict(rec, seat_seq=seq)),
                   rec['event_date'], rid, ann)
    _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, [1.0] * len(raw_ids),
                      len(raw_ids))
    return {'rows': n, 'raw': len(raw_ids)}


def _pledge_candidate_dates(today_str, max_back=9):
    """质押快照候选日：最近两个季末前最后一个工作日（逐日回退，跳过周末）。"""
    y, q = int(today_str[:4]), (int(today_str[5:7]) - 1) // 3 + 1
    ends = []
    while len(ends) < 2:
        q -= 1
        if q == 0:
            y, q = y - 1, 4
        em = q * 3
        d = date(y, em, {3: 31, 6: 30, 9: 30, 12: 31}[em])
        if d.strftime('%Y-%m-%d') <= today_str:
            ends.append(d)
    out = []
    for d in ends:
        for back in range(0, max_back + 1):
            dd = d - timedelta(days=back)
            if dd.weekday() < 5:
                ds = dd.strftime('%Y-%m-%d')
                if ds not in out:
                    out.append(ds)
    return out


def collect_pledges(conn, code):
    """质押快照：数据源无公告日，按 §6.4 announce_date=NULL（待核验），不写采用指针。

    全市场快照非空但不含该股时立即停止回退，记为成功 0 行（无披露事项），不再请求更早日期。
    """
    spec = registry.spec_of('akshare_em:stock_gpzy_pledge_ratio_em')
    batch = None
    for stat_date in _pledge_candidate_dates(store.today())[:14]:
        started = store.now_iso()
        try:
            b = akshare_em.fetch_pledges(code, stat_date)
        except Exception as e:
            _insert_failed_run(conn, spec, started, e)
            conn.commit()
            continue
        if getattr(b, 'market_row_count', None) and not b.rows:
            run_id = store.new_id('run')
            _insert_fetch_run(conn, spec['source_id'], spec, b, started, run_id, [], [], 0)
            conn.commit()
            return {'rows': 0, 'raw': 0, 'market_rows': b.market_row_count}
        batch = b
        if b.rows:
            break
    if batch is None:
        return {'rows': 0, 'raw': 0, 'error': True}
    started, run_id = store.now_iso(), store.new_id('run')
    raw_ids, n, parsed = [], 0, 0
    for row in batch.rows:
        stat_date = normalize.parse_date(row.get('交易日期'))
        if not stat_date:
            continue
        srid = 'pledge|%s' % stat_date
        rid, fetched = _raw_common_store(conn, spec, code, 'equity_pledges', stat_date, srid, '', row, None,
                                         run_id, batch.params)
        raw_ids.append(rid)
        if normalize._num(row.get('质押股数')) is None and normalize._num(row.get('质押比例')) is None:
            continue
        parsed += 1
        rec = normalize.normalize_pledge(row, _fact_meta(code, spec, srid, rid, '', run_id, fetched,
                                                         holder_id='agg_total'))
        if normalize.insert_fact(conn, 'equity_pledges', rec):
            n += 1
    if batch.rows and parsed == 0:
        _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                          [1.0] * len(raw_ids), len(batch.rows), quality='error',
                          error='字段解析失败：全部行无法解析（可能字段改名）')
        return {'rows': 0, 'raw': len(raw_ids), 'error': '字段解析失败'}
    _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids,
                      [1.0] * len(raw_ids), len(raw_ids))
    return {'rows': n, 'raw': len(raw_ids)}


def collect_unlocks(conn, code):
    spec = registry.spec_of('akshare_em:stock_restricted_release_queue_em')
    started, run_id = store.now_iso(), store.new_id('run')
    try:
        batch = akshare_em.fetch_unlocks(code)
    except Exception as e:
        _insert_failed_run(conn, spec, started, e)
        conn.commit()
        raise
    raw_ids, n, parsed = [], 0, 0
    for row in batch.rows:
        unlock_date = normalize.parse_date(row.get('解禁时间'))
        if not unlock_date:
            continue
        srid = '%s|%s' % (unlock_date, normalize.text(row.get('限售股类型')) or '')
        rid, fetched = _raw_common_store(conn, spec, code, 'share_unlocks', unlock_date, srid, '', row, None,
                                         run_id, batch.params)
        raw_ids.append(rid)
        if normalize._num(row.get('解禁数量')) is None:
            continue
        parsed += 1
        rec = normalize.normalize_unlock(row, _fact_meta(code, spec, srid, rid, '', run_id, fetched))
        if rec and normalize.insert_fact(conn, 'share_unlocks', rec):
            n += 1
    if batch.rows and parsed == 0:
        _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, [1.0] * len(raw_ids),
                          len(batch.rows), quality='error', error='字段解析失败：全部行无法解析（可能字段改名）')
        return {'rows': 0, 'raw': len(raw_ids), 'error': '字段解析失败'}
    _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, [1.0] * len(raw_ids),
                      len(raw_ids))
    return {'rows': n, 'raw': len(raw_ids)}


def collect_shareholders(conn, code, targets):
    """阶段四股东数据采集：单步失败留痕不影响其它步骤。"""
    out = {}
    steps = (
        ('shareholder_counts', lambda: collect_shareholder_counts(conn, code)),
        ('top_holders', lambda: collect_top_holders(conn, code, targets)),
        ('institution_holdings', lambda: collect_institution_holdings(conn, code, targets)),
        ('holder_transactions', lambda: collect_holder_transactions(conn, code)),
        ('pledges', lambda: collect_pledges(conn, code)),
        ('unlocks', lambda: collect_unlocks(conn, code)),
    )
    for name, fn in steps:
        try:
            out[name] = fn()
            conn.commit()
        except Exception as e:
            conn.rollback()
            out[name] = {'error': str(e)[:200]}
        time.sleep(0.3)
    return out


def run(code, annual=6, quarters=12, verify=True, cross_check=False, db_path=None, shareholders=False):
    if not CODE_RE.match(code or ''):
        raise ValueError('code 必须为 6 位数字')
    if code.startswith(('4', '8', '92')):
        raise ValueError('暂不支持北交所代码：%s' % code)
    conn = store.init_db(db_path)
    registry.register_all(conn)
    conn.commit()
    result = {'code': code, 'statements': {}, 'verify': None, 'cross_check': None}
    try:
        batches, rows_by_stmt = {}, {}
        for statement in STATEMENTS:
            spec = registry.spec_of('akshare_em:%s' % akshare_em.FUNCS[statement])
            started = store.now_iso()
            try:
                batch = akshare_em.fetch_statement(statement, code)
            except Exception as e:
                _insert_failed_run(conn, spec, started, e)
                conn.commit()
                raise
            batches[statement] = batch
            rows_by_stmt[statement] = batch.rows
            if statement == 'income':
                targets = pick_periods(batch.rows, annual, quarters)
                name_row = next((r for r in batch.rows if r.get('SECURITY_NAME_ABBR')), {})
                normalize.upsert_company(conn, code, name_row.get('SECURITY_NAME_ABBR'),
                                         'SSE' if code.startswith('6') else 'SZSE', 'A')
        if not targets:
            raise RuntimeError('利润表未返回任何报告期，无法确定目标期')
        raw_by_stmt = {}
        for statement in STATEMENTS:
            spec = registry.spec_of('akshare_em:%s' % akshare_em.FUNCS[statement])
            try:
                raw_ids, raw_map = collect_statement(conn, spec, code, statement, rows_by_stmt[statement], targets)
            except Exception as e:
                conn.rollback()
                raise RuntimeError('%s 入库失败：%s' % (statement, e))
            for period, rid in raw_map.items():
                raw_by_stmt[(statement, period)] = rid
            result['statements'][statement] = {'rows': len(raw_ids)}
            conn.commit()
            time.sleep(0.3)
        result['targets'] = targets
        if cross_check:
            try:
                result['cross_check'] = cross_check_baostock(conn, code, targets, raw_by_stmt)
            except Exception as e:
                conn.rollback()
                result['cross_check'] = {'error': str(e)[:200], 'checked': 0, 'conflicts': 0, 'inserted': 0}
            conn.commit()
        if verify:
            try:
                result['verify'] = verify_with_cninfo(conn, code, targets, raw_by_stmt)
            except Exception as e:
                conn.rollback()
                result['verify'] = {'error': str(e)[:200], 'total': len(targets), 'matched': 0,
                                    'adopted': 0, 'conflicts': 0, 'missing': []}
            conn.commit()
        if shareholders:
            result['shareholders'] = collect_shareholders(conn, code, targets)
            conn.commit()
        return result
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description='基本面数据中心采集（三表 + 巨潮核对）')
    ap.add_argument('--code', required=True, help='6 位股票代码，如 601808')
    ap.add_argument('--annual', type=int, default=6, help='年度报告期数（默认 6）')
    ap.add_argument('--quarters', type=int, default=12, help='近 N 个报告期（默认 12）')
    ap.add_argument('--no-verify', action='store_true', help='跳过巨潮公告核对')
    ap.add_argument('--cross-check', action='store_true', help='追加 BaoStock 年度交叉校验')
    ap.add_argument('--shareholders', action='store_true',
                    help='追加阶段四股东数据采集（户数/十大股东/机构/增减持/质押/解禁）')
    ap.add_argument('--db', default=None, help='数据库路径（默认 tools/fundamentals.db / FUND_DB_PATH）')
    args = ap.parse_args(argv)
    try:
        res = run(args.code, annual=args.annual, quarters=args.quarters,
                  verify=not args.no_verify, cross_check=args.cross_check, db_path=args.db,
                  shareholders=args.shareholders)
    except Exception as e:
        _log('[collect] 失败：%s' % e)
        return 1
    _log('[collect] code=%s targets=%d 年度+季度：%s' % (res['code'], len(res.get('targets', [])),
                                                    ','.join(res.get('targets', []))))
    for st, info in res['statements'].items():
        _log('[collect] %s: %d 期原始/标准行入库' % (st, info['rows']))
    v = res.get('verify')
    if v:
        if v.get('error'):
            _log('[collect] 巨潮核对失败：%s' % v['error'])
        else:
            _log('[collect] 巨潮核对：应核对 %d 期，匹配公告 %d 期，新增采用 %d 条，冲突 %d，缺失 %s' % (
                v['total'], v['matched'], v['adopted'], v['conflicts'],
                ','.join(v['missing']) if v['missing'] else '无'))
    c = res.get('cross_check')
    if c:
        if c.get('error'):
            _log('[collect] BaoStock 交叉校验失败：%s' % c['error'])
        else:
            _log('[collect] BaoStock 交叉校验：核对 %d 期，冲突 %d，新增 %d 行' % (
                c['checked'], c['conflicts'], c['inserted']))
    for name, info in (res.get('shareholders') or {}).items():
        if 'error' in info:
            _log('[collect] 股东数据 %s 失败：%s' % (name, info['error']))
        else:
            _log('[collect] 股东数据 %s：%s' % (name, ' '.join('%s=%s' % kv for kv in info.items())))
    _log('[collect] 完成：%s' % store.db_path(args.db))
    return 0


if __name__ == '__main__':
    sys.exit(main())
