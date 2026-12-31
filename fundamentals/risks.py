"""可配置风险规则引擎（阶段三）：阈值存 fundamentals/risk_rules.json，按统一闸门指标求值。

规则输出只含规则命中项（watch/medium/high）；指标缺失/不可用时进入 skipped_rules 并标明六类标签，
不把缺失当正常、不补零。规则版本随每次结果返回。
"""
import json
import os

SEVERITY = {'normal': 0, 'watch': 1, 'medium': 2, 'high': 3}
DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'risk_rules.json')


def config_path(path=None):
    return path or os.environ.get('FUND_RISK_RULES') or DEFAULT_CONFIG_PATH


def load_config(path=None):
    p = config_path(path)
    with open(p, encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or not isinstance(cfg.get('rules'), list) or not cfg.get('rule_version'):
        raise ValueError('风险规则配置非法：需包含 rule_version 与 rules 列表')
    return cfg


def _hit(value, threshold, op):
    if op == 'above':
        return value >= threshold
    if op == 'above_strict':
        return value > threshold
    if op == 'below':
        return value <= threshold
    if op == 'below_strict':
        return value < threshold
    raise ValueError('未知比较方向：%s' % op)


def _announce_date(rec):
    dates = [i.get('announce_date') for i in (rec.get('inputs') or []) if i.get('announce_date')]
    return max(dates) if dates else None


def _condition_ok(cond, metrics):
    """applies_when 支持单条件 dict 或条件列表（AND）。"""
    if not cond:
        return True, None
    conds = cond if isinstance(cond, list) else [cond]
    recs = []
    for c in conds:
        rec = metrics.get(c.get('metric'))
        if rec is None or rec.get('value') is None:
            return None, '前提指标不可用：%s' % c.get('metric')
        recs.append((rec, c))
    for rec, c in recs:
        if not _hit(rec['value'], c.get('value'), c.get('op')):
            return False, None
    return True, None


def evaluate(metric_records, config=None, period=None):
    """metric_records: metrics.compute() 产出的指标记录列表；返回评估结果。"""
    cfg = config or load_config()
    metrics = {r['metric_key']: r for r in metric_records}
    period = period or (metric_records[0]['period'] if metric_records else None)
    findings, skipped = [], []
    evaluated = 0
    for rule in cfg['rules']:
        rid = rule.get('rule_id')
        basis_recs = []
        if 'spread' in rule:
            keys = rule['spread']
            missing = [k for k in keys if k not in metrics or metrics[k].get('value') is None]
            if missing:
                labels = sorted({(metrics.get(k) or {}).get('disclosure_status') or '数据暂不可获取' for k in missing})
                skipped.append({'rule_id': rid, 'rule_name': rule.get('name'),
                                'reason': '指标缺失：%s' % ','.join(missing), 'disclosure_status': labels[0]})
                continue
            basis_recs = [metrics[k] for k in keys]
            value = basis_recs[0]['value'] - basis_recs[1]['value']
            metric_ref = '%s - %s' % (keys[0], keys[1])
        else:
            mkey = rule.get('metric')
            rec = metrics.get(mkey)
            if rec is None or rec.get('value') is None:
                skipped.append({'rule_id': rid, 'rule_name': rule.get('name'),
                                'reason': '指标缺失：%s' % mkey,
                                'disclosure_status': (rec or {}).get('disclosure_status') or '数据暂不可获取'})
                continue
            basis_recs = [rec]
            value = rec['value']
            metric_ref = mkey
        cond_ok, cond_err = _condition_ok(rule.get('applies_when'), metrics)
        if cond_ok is None:
            skipped.append({'rule_id': rid, 'rule_name': rule.get('name'), 'reason': cond_err,
                            'disclosure_status': '数据暂不可获取'})
            continue
        if cond_ok is False:
            continue
        evaluated += 1
        hits = [t for t in rule.get('thresholds', []) if _hit(value, t['value'], rule.get('op'))]
        if not hits:
            continue
        best = max(hits, key=lambda t: SEVERITY.get(t.get('level', 'normal'), 0))
        primary = basis_recs[0]
        restated = any(b.get('restated_after_as_of') for b in basis_recs)
        evidence = {
            'metric': metric_ref, 'value': round(value, 4), 'threshold': best['value'],
            'op': rule.get('op'), 'thresholds': rule.get('thresholds'),
            'inputs': [i for b in basis_recs for i in (b.get('inputs') or [])],
        }
        findings.append({
            'rule_id': rid, 'rule_name': rule.get('name'), 'rule_version': cfg['rule_version'],
            'level': best['level'], 'period': period,
            'trigger_reason': '%s：当前值 %s，阈值 %s（%s）' % (
                rule.get('trigger') or rule.get('name'), round(value, 4), best['value'],
                {'above': '≥', 'below': '≤', 'below_strict': '<'}.get(rule.get('op'), '')),
            'calculation': rule.get('calculation'), 'evidence': evidence,
            'event_date': period,
            'announce_date': max((d for d in (_announce_date(b) for b in basis_recs) if d), default=None),
            'disclosure_status': '已披露数据',
            'restated_after_as_of': restated,
            'quality': 'partial' if restated else 'ok',
            'warnings': (['更新日晚于 as_of（重述数据），结论可能包含后续重述'] if restated else []),
        })
    order = {'high': 0, 'medium': 1, 'watch': 2}
    findings.sort(key=lambda f: (order.get(f['level'], 9), f['rule_id']))
    max_level = findings[0]['level'] if findings else ('normal' if evaluated else None)
    return {'period': period, 'rule_version': cfg['rule_version'], 'max_level': max_level,
            'findings': findings, 'evaluated_rules': evaluated, 'skipped_rules': skipped,
            'rules_total': len(cfg['rules']),
            'restated_after_as_of': any(r.get('restated_after_as_of') for r in metric_records)}
