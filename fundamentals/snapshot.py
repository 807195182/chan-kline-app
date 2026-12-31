"""分析快照 CLI：按统一时点闸门计算指标/风险并追加 analysis_snapshots，供结果重放与审计。

用法：python -m fundamentals.snapshot --code 601808 --as-of 2026-12-31 [--mode public_information] [--db PATH]
输出 run 的 input_hash；同 (code, as_of, mode, input_hash) 幂等（同输入不重复落库）。
"""
import argparse
import json
import os
import sys

from . import coverage, industry, metrics, risks, store, timegate


def generate(code, as_of, mode=timegate.DEFAULT_MODE, db_path=None, params=None):
    p = store.db_path(db_path)
    if not os.path.exists(p):
        raise RuntimeError('数据库不存在：%s' % p)
    conn = store.connect(p)
    try:
        sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
        mres, by_key = metrics.metric_values(sels)
        if not mres.get('period'):
            raise RuntimeError('截至 as_of 无可计算财务数据')
        industry.attach_industry(conn, code, mres, as_of, mode)
        rres = risks.evaluate(list(by_key.values()), period=mres['period'])
        cov = coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)
        result = {'period': mres['period'], 'metrics': mres, 'risks': rres, 'data_coverage': cov}
        raw_ids, adopted_ids = timegate.collect_refs(result)
        source_ids = sorted({s['chosen']['source_id'] for s in sels if s.get('chosen')})
        ih = timegate.input_hash(
            code, as_of, mode, params=params or {'view': 'snapshot'}, raw_ids=raw_ids, adopted_ids=adopted_ids,
            rule_version=rres.get('rule_version') or '', coverage_rule_version=coverage.COVERAGE_RULE_VERSION,
            formula_version=metrics.FORMULA_VERSION, industry_version=str((mres.get('industry') or {}).get('version') or ''))
        old = conn.execute(
            'SELECT snapshot_id FROM analysis_snapshots WHERE code=? AND as_of=? AND query_mode=? AND input_hash=?',
            (code, as_of, mode, ih)).fetchone()
        if old:
            return {'snapshot_id': old['snapshot_id'], 'input_hash': ih, 'created': False, 'period': mres['period']}
        sid = store.new_id('snap')
        conn.execute(
            'INSERT INTO analysis_snapshots (snapshot_id, code, as_of, query_mode, input_hash, source_ids_json, '
            'adopted_ids_json, rule_version, coverage_rule_version, result_json, result_hash, created_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (sid, code, as_of, mode, ih, json.dumps(source_ids, ensure_ascii=False),
             json.dumps(sorted(adopted_ids), ensure_ascii=False), rres.get('rule_version'),
             coverage.COVERAGE_RULE_VERSION, json.dumps(result, ensure_ascii=False, sort_keys=True),
             store.content_hash(result), store.now_iso()))
        conn.commit()
        return {'snapshot_id': sid, 'input_hash': ih, 'created': True, 'period': mres['period']}
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description='生成基本面分析快照（追加 analysis_snapshots）')
    ap.add_argument('--code', required=True, help='6 位股票代码')
    ap.add_argument('--as-of', default=store.today(), help='分析时点 YYYY-MM-DD（默认今天）')
    ap.add_argument('--mode', default=timegate.DEFAULT_MODE, choices=timegate.MODES)
    ap.add_argument('--db', default=None, help='数据库路径（默认 tools/fundamentals.db / FUND_DB_PATH）')
    args = ap.parse_args(argv)
    try:
        res = generate(args.code, args.as_of, args.mode, args.db)
    except Exception as e:
        sys.stdout.write('[snapshot] 失败：%s\n' % e)
        return 1
    sys.stdout.write('[snapshot] %s code=%s as_of=%s mode=%s period=%s input_hash=%s\n' % (
        'created' if res['created'] else 'exists', args.code, args.as_of, args.mode, res['period'], res['input_hash']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
