"""基本面数据中心采集 CLI（独立于 HTTP 请求链路，独占写 data/fundamentals.db）。

用法：
  python -m fundamentals.collect --code 601808
  python -m fundamentals.collect --code 601808 --annual 5 --quarters 12 --cross-check
"""
import argparse
import json
import re
import sys
import time

from . import normalize, store, timegate
from .sources import akshare_em, baostock, cninfo, registry

CODE_RE = re.compile(r'^\d{6}$')
STATEMENTS = ('income', 'balance', 'cashflow')
ADOPT_RULE_VERSION = 'adopt-1.0'


def _log(msg):
    sys.stdout.write(msg + '\n')
    sys.stdout.flush()


def pick_periods(income_rows, annual, quarters):
    dated = sorted({normalize.parse_date(r.get('REPORT_DATE')) for r in income_rows} - {None})
    latest = dated[-quarters:] if quarters else []
    fy = [d for d in dated if d[5:10] == '12-31'][-annual:]
    return sorted(set(latest) | set(fy), reverse=True)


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
        meta = {
            'code': code, 'source_id': spec['source_id'], 'source_record_id': source_record_id,
            'provider_key': spec['provider_key'], 'source_endpoint': spec['endpoint'],
            'source_version': None, 'fetch_run_id': run_id,
            'raw_ref': rid, 'raw_version': update, 'data_version': 1, 'fetched_at': rec['fetched_at'],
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
ANN_EXCLUDE_WORDS = ('摘要', 'H股', '英文', '修订稿', '更正', '已取消')


def match_announcement(period, ann_rows):
    rtype = {'03-31': 'Q1', '06-30': 'H1', '09-30': 'Q3', '12-31': 'FY'}.get(period[5:10])
    pats = ANN_TITLE_PATTERNS.get(rtype)
    if not pats:
        return None
    year = period[:4]
    needles = [p % year for p in pats]
    cands = [a for a in ann_rows if a.get('category') == rtype and a.get('announcement_id')
             and a.get('announce_date') and any(n in (a.get('title') or '') for n in needles)
             and not any(x in (a.get('title') or '') for x in ANN_EXCLUDE_WORDS)]
    cands.sort(key=lambda a: a['announce_date'])
    return cands[0] if cands else None


def verify_with_cninfo(conn, code, targets, raw_by_stmt):
    """巨潮公告逐项核对并追加 adopted_records / source_conflicts。返回统计。"""
    spec = registry.spec_of('cninfo:announcement')
    started = store.now_iso()
    run_id = store.new_id('run')
    batch = cninfo.fetch_periodic_announcements(code, min(targets)[:4] + '-01-01', store.today())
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
            ok = (em_date == ann['announce_date'])
            now = store.now_iso()
            aid, created = store.insert_adopted(conn, {
                'adopted_id': store.new_id('adopt'), 'code': code,
                'dataset': 'financial_reports:%s' % statement, 'period_key': period,
                'as_of': store.today(), 'adoption_rule_version': ADOPT_RULE_VERSION,
                'chosen_raw_ref': akshare_raw,
                'chosen_fact_pk': '%s|%s|financial_reports:%s|akshare_em' % (code, period, statement),
                'candidate_raw_refs_json': json.dumps([akshare_raw], ensure_ascii=False),
                'authority_ref': ann['url'], 'adoption_basis': 'authority',
                'confidence': 1.0 if ok else 0.5, 'status': 'adopted' if ok else 'conflict',
                'adopted_by': 'cli:collect', 'adopted_at': now, 'announce_date': ann['announce_date'],
                'valid_from': ann['announce_date'], 'valid_to': None,
            })
            if created and ok:
                adopted += 1
            if not ok:
                conflicts += 1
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
    """BaoStock 年度盈利指标交叉校验：多源并存 + 核心字段不一致时写入冲突台账。"""
    spec = registry.spec_of('baostock:query_profit_data')
    checked, conflicts, inserted = 0, 0, 0
    for period in targets:
        if period[5:10] != '12-31':
            continue
        started = store.now_iso()
        run_id = store.new_id('run')
        batch = baostock.fetch_profit(code, int(period[:4]), 4)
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
                b = conn.execute('SELECT items_json FROM financial_reports WHERE raw_ref=?',
                                 (rid,)).fetchone()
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
        _insert_fetch_run(conn, spec['source_id'], spec, batch, started, run_id, raw_ids, coverage,
                          len(raw_ids))
    return {'checked': checked, 'conflicts': conflicts, 'inserted': inserted}


def run(code, annual=5, quarters=12, verify=True, cross_check=False, db_path=None):
    if not CODE_RE.match(code or ''):
        raise ValueError('code 必须为 6 位数字')
    conn = store.init_db(db_path)
    registry.register_all(conn)
    conn.commit()
    result = {'code': code, 'statements': {}, 'verify': None, 'cross_check': None}
    try:
        batches, rows_by_stmt = {}, {}
        for statement in STATEMENTS:
            batch = akshare_em.fetch_statement(statement, code)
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
        if verify:
            result['verify'] = verify_with_cninfo(conn, code, targets, raw_by_stmt)
            conn.commit()
        if cross_check:
            result['cross_check'] = cross_check_baostock(conn, code, targets, raw_by_stmt)
            conn.commit()
        return result
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description='基本面数据中心采集（三表 + 巨潮核对）')
    ap.add_argument('--code', required=True, help='6 位股票代码，如 601808')
    ap.add_argument('--annual', type=int, default=5, help='年度报告期数（默认 5）')
    ap.add_argument('--quarters', type=int, default=12, help='近 N 个报告期（默认 12）')
    ap.add_argument('--no-verify', action='store_true', help='跳过巨潮公告核对')
    ap.add_argument('--cross-check', action='store_true', help='追加 BaoStock 年度交叉校验')
    ap.add_argument('--db', default=None, help='数据库路径（默认 data/fundamentals.db / FUND_DB_PATH）')
    args = ap.parse_args(argv)
    try:
        res = run(args.code, annual=args.annual, quarters=args.quarters,
                  verify=not args.no_verify, cross_check=args.cross_check, db_path=args.db)
    except Exception as e:
        _log('[collect] 失败：%s' % e)
        return 1
    _log('[collect] code=%s targets=%d 年度+季度：%s' % (res['code'], len(res.get('targets', [])),
                                                    ','.join(res.get('targets', []))))
    for st, info in res['statements'].items():
        _log('[collect] %s: %d 期原始/标准行入库' % (st, info['rows']))
    v = res.get('verify')
    if v:
        _log('[collect] 巨潮核对：应核对 %d 期，匹配公告 %d 期，新增采用 %d 条，冲突 %d，缺失 %s' % (
            v['total'], v['matched'], v['adopted'], v['conflicts'],
            ','.join(v['missing']) if v['missing'] else '无'))
    c = res.get('cross_check')
    if c:
        _log('[collect] BaoStock 交叉校验：核对 %d 期，冲突 %d，新增 %d 行' % (
            c['checked'], c['conflicts'], c['inserted']))
    _log('[collect] 完成：%s' % store.db_path(args.db))
    return 0


if __name__ == '__main__':
    sys.exit(main())
