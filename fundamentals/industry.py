"""行业分位（阶段三扩充样本）：基于行业样本池对目标公司指标做横截面百分位与基准统计。

- 样本池登记在 fundamentals/industry_peers.json（行业代码/名称/成员代码列表），可配置替换；
- 每个同业样本与目标公司共用同一 (as_of, mode) 时点闸门与同一指标公式引擎，
  同业某指标在当期不可见或不可计算时不计入该指标样本（不使用未通过闸门的行）；
- 百分位用中位秩法（见 metrics.percentile_rank），样本数低于 min_samples 时返回 null 并标「历史覆盖不足」。
"""
import argparse
import json
import os
import statistics

from . import metrics, store, timegate

DEFAULT_PEERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'industry_peers.json')
MIN_SAMPLES = metrics.INDUSTRY_MIN_SAMPLES


def load_peer_config(path=None):
    p = path or os.environ.get('FUND_INDUSTRY_PEERS') or DEFAULT_PEERS_PATH
    with open(p, encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or not isinstance(cfg.get('groups'), list):
        raise ValueError('行业样本池配置非法：需要 groups 列表')
    for g in cfg['groups']:
        if not g.get('industry_code') or not g.get('industry_name') or not isinstance(g.get('codes'), list):
            raise ValueError('行业样本池分组缺少 industry_code/industry_name/codes')
    return cfg


def group_of(code, cfg=None):
    cfg = cfg or load_peer_config()
    for g in cfg.get('groups', []):
        if code in g.get('codes', []):
            return g
    return None


def _cohort_values(conn, code, period, as_of, mode, codes):
    """返回 {metric_key: {code: value}}：各成员在 period 期通过同一闸门后的指标值（仅非空值）。"""
    out = {}
    for c in codes:
        sels = timegate.select_many(conn, 'financial_reports', c, as_of, mode)
        _, by_key = metrics.metric_values(sels, period=period)
        for k, rec in by_key.items():
            if rec.get('value') is not None:
                out.setdefault(k, {})[c] = rec['value']
    return out


def attach_industry(conn, code, res, as_of, mode, cfg=None, min_samples=MIN_SAMPLES):
    """为 metrics.compute() 结果附加行业分位/中位数/均值；原地更新并返回 res。"""
    period = res.get('period')
    info = {'industry_code': None, 'industry_name': None, 'universe_codes': [], 'universe_size': 0,
            'min_samples': min_samples, 'source': None, 'status': '历史覆盖不足'}
    if not period:
        res['industry'] = info
        return res
    try:
        group = group_of(code, cfg or load_peer_config())
    except (OSError, ValueError):
        group = None
    if not group:
        for recs in res['groups'].values():
            for r in recs:
                r.update({'industry_percentile': None, 'industry_sample_size': 0,
                          'industry_status': '历史覆盖不足', 'industry_median': None, 'industry_mean': None,
                          'industry_note': '未登记行业样本池（industry_peers.json）'})
        res['industry'] = info
        return res
    codes = [str(c) for c in group['codes']]
    info.update({'industry_code': group['industry_code'], 'industry_name': group['industry_name'],
                 'universe_codes': codes, 'universe_size': len(codes), 'source': group.get('source')})
    cohort = _cohort_values(conn, code, period, as_of, mode, codes)
    any_pct = False
    for recs in res['groups'].values():
        for r in recs:
            key = r['metric_key']
            vals = dict(cohort.get(key) or {})
            if r.get('value') is not None:
                vals[code] = r['value']
            series = list(vals.values())
            pct, n, status = metrics.percentile_rank(r.get('value'), series, min_samples)
            median = round(statistics.median(series), 4) if series else None
            mean = round(sum(series) / len(series), 4) if series else None
            if pct is not None:
                any_pct = True
                note = '行业样本 n=%d（%s，含目标公司）；中位秩百分位' % (n, group['industry_name'])
            elif status == '历史覆盖不足':
                note = '同业样本不足：n=%d < %d（%s）' % (n, min_samples, group['industry_name'])
            else:
                note = '指标值缺失，无法计算行业分位'
            r.update({'industry_percentile': pct, 'industry_sample_size': n, 'industry_status': status,
                      'industry_median': median, 'industry_mean': mean, 'industry_note': note})
    info['status'] = '已披露数据' if any_pct else '历史覆盖不足'
    res['industry'] = info
    if isinstance(res.get('summary'), dict):
        res['summary']['industry_available'] = sum(
            1 for recs in res['groups'].values() for r in recs if r.get('industry_percentile') is not None)
    return res


def _fmt(v, digits=2):
    return '-' if v is None else ('%.' + str(digits) + 'f') % v


def main(argv=None):
    ap = argparse.ArgumentParser(description='行业分位横截面计算（按行业样本池）')
    ap.add_argument('--code', required=True, help='6 位股票代码')
    ap.add_argument('--as-of', default=store.today(), help='分析时点 YYYY-MM-DD（默认今天）')
    ap.add_argument('--mode', default=timegate.DEFAULT_MODE, choices=timegate.MODES)
    ap.add_argument('--db', default=None, help='数据库路径（默认 data/fundamentals.db）')
    args = ap.parse_args(argv)
    if len(args.code) != 6 or not args.code.isdigit():
        print('[industry] code 必须为 6 位数字')
        return 2
    conn = store.connect(args.db, readonly=True)
    try:
        sels = timegate.select_many(conn, 'financial_reports', args.code, args.as_of, args.mode)
        res = metrics.compute(sels)
        if not res.get('period'):
            print('[industry] %s as_of=%s mode=%s 无可见财务数据' % (args.code, args.as_of, args.mode))
            return 1
        attach_industry(conn, args.code, res, args.as_of, args.mode)
        ind = res['industry']
        print('[industry] code=%s period=%s as_of=%s mode=%s 行业=%s 样本池=%d min_samples=%d 状态=%s' % (
            args.code, res['period'], args.as_of, args.mode, ind.get('industry_name'), ind.get('universe_size'),
            ind.get('min_samples'), ind.get('status')))
        rows = sorted((r for recs in res['groups'].values() for r in recs),
                      key=lambda r: (metrics.GROUPS.index(r['group']), r['metric_key']))
        print('%-24s %-11s %10s %9s %8s %8s %10s %8s' % (
            '指标', '单位', '公司值', '行业分位%', '样本数', '行业中位', '行业均值', '状态'))
        for r in rows:
            print('%-24s %-11s %10s %9s %8d %8s %10s %8s' % (
                r['metric_key'], r['unit'], _fmt(r['value'], 4), _fmt(r['industry_percentile'], 2),
                r['industry_sample_size'], _fmt(r['industry_median'], 2), _fmt(r['industry_mean'], 2),
                r['industry_status']))
        print('[industry] 可计算分位指标 %d / %d' % (res['summary']['industry_available'], res['summary']['total']))
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    import sys
    sys.exit(main())
