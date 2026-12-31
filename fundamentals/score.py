"""阶段六综合评分引擎（100 分制，权重防重复计分 + 覆盖率门槛 + 缺失不当 0）。

强制口径（§3.5、§3.6、§5.2.1）：
- 所有输入共用同一个 (as_of, mode) 时点闸门；未核验 announce_date IS NULL 不可见；
- 模块覆盖率取 §3.6 已核验覆盖率（人工 authority 采用分子 / 应披露分母），低于阈值标「数据不足」并禁用该模块；
- 同 family 仅计优先级最高的可用项，其余 excluded_by_dedup，杜邦分解等同源指标不重复计分；
- 缺失/冲突/不适用项一律 excluded（附 Q6 六类状态），绝不填 0；组内与组间动态重算权重；
- 只输出分项、原始指标、规则与覆盖率，不单独输出总分；总有效权重不足或有未决冲突时 total_score=None。

用法：python -m fundamentals.score --code 601808 --as-of 2026-12-31 [--mode ...] [--db PATH] [--write]
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

from . import coverage, industry, metrics, risks, store, timegate, valuation

RULE_VERSION = 'score-v1.0'
FORMULA_VERSION = 'score-calc-1.0'
SOURCE_ID = 'model:score'
DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'score_rules.json')


def config_path(path=None):
    return path or os.environ.get('FUND_SCORE_RULES') or DEFAULT_CONFIG_PATH


def load_config(path=None):
    p = config_path(path)
    with open(p, encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict) or not cfg.get('rule_version') or not isinstance(cfg.get('groups'), list):
        raise ValueError('评分规则配置非法：需包含 rule_version 与 groups 列表')
    total = sum(float(g.get('max') or 0) for g in cfg['groups'])
    if abs(total - float(cfg.get('scale', 100))) > 1e-6:
        raise ValueError('评分规则组满分合计须等于 scale')
    return cfg


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float('inf'), float('-inf')) else None


def _round(v, n=4):
    return round(v, n) if isinstance(v, float) else v


def _band_score(value, band):
    """分段线性归一到 [0,1]；direction 仅作语义标注，实际由 points 单调性决定。"""
    pts = sorted((float(x), float(y)) for x, y in band.get('points') or [])
    if len(pts) < 2 or value is None:
        return None
    if value <= pts[0][0]:
        return max(0.0, min(1.0, pts[0][1]))
    if value >= pts[-1][0]:
        return max(0.0, min(1.0, pts[-1][1]))
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= value <= x1:
            if x1 == x0:
                return max(0.0, min(1.0, y1))
            t = (value - x0) / (x1 - x0)
            return max(0.0, min(1.0, y0 + t * (y1 - y0)))
    return None


def _domain_coverage(cov, domain, cfg):
    """按 §3.6 六模块分域聚合已核验覆盖率；分母全为 0 时返回 None（N/A，非 0%）。"""
    mods = (cfg.get('coverage_modules') or {}).get(domain) or []
    by = (cov or {}).get('by_module') or {}
    num = sum(int((by.get(k) or {}).get('numerator') or 0) for k in mods)
    den = sum(int((by.get(k) or {}).get('denominator') or 0) for k in mods)
    if den == 0:
        return {'numerator': 0, 'denominator': 0, 'overall': None, 'modules': mods,
                'status': 'N/A（无应披露项）'}
    return {'numerator': num, 'denominator': den, 'overall': round(num / den, 4),
            'modules': mods, 'status': '已核验覆盖率'}


def _latest_sel(conn, table, code, as_of, mode, period_col):
    sels = timegate.select_many(conn, table, code, as_of, mode)
    ok = [s for s in sels if s['status'] == 'ok' and s.get('chosen')]
    ok.sort(key=lambda s: (str(s.get('period_key') or ''), str(s['chosen'].get('announce_date') or '')),
            reverse=True)
    return ok, sels


def _sel_ref(sel):
    """从时点闸门选择结果取引用；adopted_id 必须来自 adopted 而非事实行。"""
    ch = (sel or {}).get('chosen') or {}
    ad = (sel or {}).get('adopted') or {}
    return {
        'raw_ref': ch.get('raw_ref'),
        'adopted_id': ad.get('adopted_id') or ch.get('adopted_id'),
        'announce_date': ch.get('announce_date'),
        'period_key': (sel or {}).get('period_key'),
        'source_id': ch.get('source_id'),
    }


def _shareholder_indicators(conn, code, as_of, mode, cfg, warnings):
    """股东维度衍生指标，全部经统一时点闸门；返回 (指标集, 是否存在未决冲突)。"""
    out = {}
    conflict = False
    ins_ok, ins_sels = _latest_sel(conn, 'institutional_holdings', code, as_of, mode, 'report_period')
    conflict = conflict or any(s['status'] == 'conflict' for s in ins_sels)
    if ins_ok:
        lp = ins_ok[0]['period_key']
        sel_rows = [s for s in ins_ok if s['period_key'] == lp and s.get('chosen')]
        rows = [s['chosen'] for s in sel_rows]
        ratio = sum(_num(r.get('ratio')) or 0.0 for r in rows)
        refs = [_sel_ref(s) for s in sel_rows]
        out['institution_ratio'] = {
            'value': round(ratio, 4), 'unit': '%', 'period': lp,
            'quality': 'ok', 'disclosure_status': '已披露数据',
            'note': '披露口径加总，机构类型可能重叠，不等于全部机构持仓',
            'source_ref': refs[0] if refs else None, 'source_refs': refs,
        }
        warnings.append('机构持股比例为披露口径加总，不同类型可能重叠，不等于全部机构持仓')
    else:
        out['institution_ratio'] = {'value': None, 'unit': '%', 'quality': 'missing',
                                    'disclosure_status': '数据暂不可获取'}

    shc_ok, shc_sels = _latest_sel(conn, 'shareholder_counts', code, as_of, mode, 'stat_date')
    conflict = conflict or any(s['status'] == 'conflict' for s in shc_sels)
    min_periods = int(cfg.get('shareholder_trend_min_periods') or 3)
    seq = []
    for s in sorted(shc_ok, key=lambda x: str(x.get('period_key') or ''), reverse=True):
        v = _num((s.get('chosen') or {}).get('holder_count'))
        if v is not None and v > 0 and s['period_key'] not in [p for p, _, _ in seq]:
            seq.append((s['period_key'], v, s))
        if len(seq) >= min_periods:
            break
    if len(seq) >= min_periods and seq[0][0] != seq[1][0]:
        cur, prev = seq[0][1], seq[1][1]
        chg = (cur - prev) / prev * 100.0
        refs = [_sel_ref(x[2]) for x in seq[:min_periods]]
        out['shareholder_count_change'] = {
            'value': round(chg, 4), 'unit': '%', 'period': seq[0][0], 'prev_period': seq[1][0],
            'quality': 'ok', 'disclosure_status': '已披露数据',
            'consecutive_periods': len(seq),
            'note': '仅作统计描述，不构成主力吸筹/出货推断',
            'source_ref': refs[0], 'source_refs': refs,
        }
    else:
        out['shareholder_count_change'] = {
            'value': None, 'unit': '%', 'quality': 'missing',
            'disclosure_status': '历史覆盖不足' if len(seq) < min_periods else '该期未披露',
            'consecutive_periods': len(seq),
            'note': '连续真实披露期数不足或存在冲突，禁止据此推断筹码集中/主力吸筹',
        }
        warnings.append('股东户数连续真实披露不足 %d 期，已禁用户数变化评分与筹码/主力推断' % min_periods)

    plg_ok, plg_sels = _latest_sel(conn, 'equity_pledges', code, as_of, mode, 'stat_date')
    conflict = conflict or any(s['status'] == 'conflict' for s in plg_sels)
    if plg_ok:
        row = plg_ok[0]['chosen']
        ratio = _num(row.get('pledge_ratio'))
        if ratio is not None:
            refs = [_sel_ref(plg_ok[0])]
            out['pledge_ratio'] = {
                'value': round(ratio, 4), 'unit': '%', 'period': plg_ok[0]['period_key'],
                'denominator_basis': row.get('denominator_basis'),
                'quality': 'ok', 'disclosure_status': '已披露数据',
                'source_ref': refs[0], 'source_refs': refs,
            }
        else:
            out['pledge_ratio'] = {'value': None, 'unit': '%', 'quality': 'missing',
                                   'disclosure_status': '该期未披露'}
    else:
        out['pledge_ratio'] = {'value': None, 'unit': '%', 'quality': 'missing',
                               'disclosure_status': '数据暂不可获取'}
    return out, conflict


def _valuation_indicators(val_res, warnings):
    """估值维度仅使用三情景 DCF 区间做安全边际分档，绝不输出单一点目标价。"""
    out = {'dcf_margin': {'value': None, 'unit': '%', 'quality': 'missing',
                          'disclosure_status': '数据暂不可获取'},
           'pe_percentile': {'value': None, 'unit': '分位', 'quality': 'missing',
                             'disclosure_status': '数据暂不可获取'}}
    if not val_res or not val_res.get('model_applicability', {}).get('applicable'):
        out['dcf_margin']['disclosure_status'] = '不适用'
        out['dcf_margin']['note'] = val_res.get('model_applicability', {}).get('reasons') if val_res else None
        return out
    price = _num(val_res.get('market_price'))
    mid = _num((val_res.get('dcf_range') or {}).get('value_mid'))
    if price and price > 0 and mid is not None:
        out['dcf_margin'] = {
            'value': round((mid / price - 1.0) * 100.0, 4), 'unit': '%',
            'quality': 'partial', 'disclosure_status': '模型预测',
            'note': '以三情景基准区间中值计算安全边际分档，非单一点目标价',
        }
    else:
        warnings.append('当前市价或 DCF 基准区间中值未配置，估值安全边际项不评分（不编造市值）')
    return out


def compute_score(conn, code, as_of, mode=timegate.DEFAULT_MODE, config=None,
                  valuation_result=None, valuation_error=None, extra_indicators=None):
    """计算综合评分；返回统一结构（不直接写库）。"""
    cfg = config or load_config()
    warnings = []
    sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    mres, by_key = metrics.metric_values(sels)
    industry.attach_industry(conn, code, mres, as_of, mode)
    cov = coverage.build_data_coverage(conn, code, as_of, mode, sels=sels)
    rres = risks.evaluate(list(by_key.values()), period=mres.get('period'))

    profile_key = ((mres.get('industry') or {}).get('industry_code') or 'default')
    profiles = cfg.get('profiles') or {}
    profile = profiles.get(profile_key) or profiles.get('default') or {}
    bands = profile.get('bands') or {}
    if profile_key != 'oilfield_services':
        warnings.append('行业 %s 未针对评分阈值校准，仅使用 default 通用阈值，权重与结论须谨慎解读' % profile_key)

    if valuation_result is None and valuation_error is None:
        try:
            valuation_result = valuation.compute_valuation(conn, code, as_of, mode)
        except valuation.ValuationError as exc:
            valuation_error = str(exc)
    sh_ind, sh_conflict = _shareholder_indicators(conn, code, as_of, mode, cfg, warnings)
    val_ind = _valuation_indicators(valuation_result, warnings)
    if valuation_error:
        warnings.append('估值模块不可用（%s），估值组不评分' % valuation_error)
    if valuation_result and (valuation_result.get('warnings') or []):
        for w in valuation_result['warnings']:
            if w not in warnings:
                warnings.append(w)

    # 构造候选项观察值（统一 6 类状态）
    candidates = {}
    for key, rec in by_key.items():
        refs = _rec_refs(rec)
        candidates[key] = {
            'value': rec.get('value'), 'unit': rec.get('unit'), 'period': rec.get('period'),
            'quality': rec.get('quality'), 'disclosure_status': rec.get('disclosure_status'),
            'formula': rec.get('formula'), 'source_ref': refs[0] if refs else None,
            'source_refs': refs, 'restated_after_as_of': rec.get('restated_after_as_of'),
        }
    for key, rec in dict(sh_ind, **val_ind).items():
        candidates.setdefault(key, rec)
    for key, rec in (extra_indicators or {}).items():
        candidates[key] = rec

    any_conflict = (any(s['status'] == 'conflict' for s in sels)
                    or any(r.get('quality') == 'conflict' for r in by_key.values())
                    or sh_conflict)
    if any_conflict:
        warnings.insert(0, '数据存在差异：冲突指标已排除出评分且不补零')
    restated_sels = [s for s in sels if s.get('restated_after_as_of') and s.get('chosen')]
    for s in restated_sels:
        upd = (s['chosen'].get('update_date') or s['chosen'].get('raw_version') or '')
        warnings.append('未来重述数据：%s %s 更新日 %s 晚于 as_of=%s，已纳入时点闸门可见集'
                        % (s.get('period_key'), (s.get('group') or {}).get('statement_type') or '',
                           upd, as_of))

    min_cov = float(cfg.get('min_verified_coverage') or 0.6)
    domain_covs = {d: _domain_coverage(cov, d, cfg)
                   for d in set((cfg.get('coverage_modules') or {}).keys())
                   | {g.get('coverage_domain') for g in cfg['groups']}}

    # 1) 按 family 去重（先于权重重算，确保无可用项的组不占用 100 分制权重）
    raw_indicators = {}
    excluded_items = []
    picked_by_group = {}
    metric_names = {m['key']: m['name'] for m in metrics.METRICS}
    metric_names.update({
        'institution_ratio': '机构持股比例（披露口径加总）',
        'shareholder_count_change': '股东户数环比变化（仅统计描述）',
        'pledge_ratio': '质押比例',
        'dcf_margin': 'DCF 区间相对现价安全边际（模型预测）',
        'pe_percentile': 'PE 行业分位',
    })
    for g in cfg['groups']:
        gkey = g['key']
        by_family = {}
        for it in g['items']:
            by_family.setdefault(it['family'], []).append(it)
        picked = {}
        for fam, items in by_family.items():
            for it in sorted(items, key=lambda x: int(x.get('priority') or 99)):
                key = it['key']
                cand = candidates.get(key) or {}
                value = _num(cand.get('value'))
                qual = cand.get('quality') or 'missing'
                status = cand.get('disclosure_status') or '数据暂不可获取'
                band = bands.get(key)
                usable = value is not None and qual not in ('conflict', 'error') and bool(band)
                dedup = bool(usable and fam in picked)
                if usable and not dedup:
                    picked[fam] = (it, cand, value, band)
                    st = 'picked'
                else:
                    reason = ('同族去重（family=%s 已由 %s 计分）' % (fam, picked[fam][0]['key'])
                              if dedup else
                              ('数据存在差异：冲突排除' if qual == 'conflict' else
                               ('不适用或缺少行业阈值' if not band else status)))
                    excluded_items.append({
                        'group': gkey, 'key': key, 'family': fam, 'disclosure_status': status,
                        'quality': qual, 'reason': reason, 'excluded_by_dedup': dedup,
                    })
                    st = 'excluded_by_dedup' if dedup else 'excluded'
                raw_indicators[key] = {
                    'label': metric_names.get(key, key), 'group': gkey, 'family': fam,
                    'value': cand.get('value'), 'unit': cand.get('unit'),
                    'period': cand.get('period'), 'quality': qual,
                    'disclosure_status': status, 'normalized_score': None,
                    'status': st, 'period_basis': 'derived' if key in sh_ind or key in val_ind else 'reported',
                    'restated_after_as_of': bool(cand.get('restated_after_as_of')),
                    'source_ref': cand.get('source_ref'),
                    'source_refs': cand.get('source_refs') or [],
                }
        picked_by_group[gkey] = picked

    # 2) 判定组启用状态（覆盖率门槛 + 模型适用性 + 至少一项可用）
    module_scores = {}
    enabled_groups = []
    for g in cfg['groups']:
        gkey, domain = g['key'], g.get('coverage_domain')
        dcov = domain_covs.get(domain) or {'numerator': 0, 'denominator': 0, 'overall': None, 'status': 'N/A'}
        cov_ok = dcov['overall'] is not None and dcov['overall'] >= min_cov
        app_ok = True
        if gkey == 'valuation':
            app_ok = bool(valuation_result and valuation_result.get('model_applicability', {}).get('applicable'))
        has_item = bool(picked_by_group[gkey])
        enabled = cov_ok and app_ok and has_item
        reason = None
        if not cov_ok:
            reason = ('数据不足：%s 已核验覆盖率 %s < %s（%s）'
                      % (domain, dcov['overall'], min_cov, dcov['status']))
        elif not app_ok:
            reason = '模型不适用：%s' % (valuation_error or 'DCF 模型不适用')
        elif not has_item:
            reason = '数据不足：组内无可用评分项（缺失/冲突/市价与行业分位未配置）'
        module_scores[gkey] = {
            'label': g.get('label'), 'enabled': enabled, 'status': 'scored' if enabled else '数据不足',
            'score': None, 'max': float(g['max']), 'effective_max': None,
            'coverage': dcov, 'reason': reason, 'items': [],
        }
        if enabled:
            enabled_groups.append(g)

    enabled_max_total = sum(float(g['max']) for g in enabled_groups)
    scale = float(cfg.get('scale') or 100.0)
    weight_factor = scale / enabled_max_total if enabled_max_total > 0 else 0.0
    nominal_weights, effective_weights = {}, {}
    group_totals = {g['key']: 0.0 for g in cfg['groups']}
    restated_picked = []

    # 3) 组内动态重算有效权重并打分
    for g in cfg['groups']:
        gkey = g['key']
        ms = module_scores[gkey]
        picked = picked_by_group[gkey]
        if ms['enabled']:
            g_eff_max = float(g['max']) * weight_factor
            ms['effective_max'] = round(g_eff_max, 4)
        else:
            g_eff_max = None
        scored_nominal = sum(float(it['nominal_weight']) for it, _, _, _ in picked.values())
        for fam, (it, cand, value, band) in picked.items():
            key = it['key']
            nominal = float(it['nominal_weight'])
            nominal_weights[key] = nominal
            norm = _band_score(value, band)
            if not ms['enabled']:
                eff, pts, st = None, None, 'excluded_group'
                excluded_items.append({
                    'group': gkey, 'key': key, 'family': fam, 'disclosure_status': '数据不足',
                    'quality': 'missing', 'reason': ms['reason'], 'excluded_by_dedup': False,
                })
            else:
                eff = nominal * (g_eff_max / scored_nominal) if scored_nominal > 0 else 0.0
                pts = _round(eff * norm, 4) if norm is not None else None
                st = 'scored'
                group_totals[gkey] += pts or 0.0
                if cand.get('restated_after_as_of'):
                    restated_picked.append(key)
            effective_weights[key] = eff
            raw_indicators[key].update({
                'normalized_score': _round(norm, 4), 'effective_weight': _round(eff, 4),
                'score': pts, 'status': st, 'band': band,
                'source_ref': cand.get('source_ref'), 'source_refs': cand.get('source_refs') or [],
                'value': value,
            })
            ms['items'].append({
                'key': key, 'family': fam, 'nominal_weight': nominal,
                'effective_weight': _round(eff, 4), 'value': value,
                'normalized_score': _round(norm, 4), 'score': pts, 'status': st,
            })
        if ms['enabled']:
            ms['score'] = round(group_totals[gkey], 4)
    total = sum(group_totals.values())

    # 3) 风险扣分（不占权重、避免与财务评分叠加，skipped_rules 不扣）
    rd_cfg = cfg.get('risk_deduction') or {}
    rd_levels = rd_cfg.get('levels') or {}
    raw_ded = sum(float(rd_levels.get(f.get('level') or '', 0.0)) for f in rres.get('findings') or [])
    risk_cov = domain_covs.get('risk_events') or {'overall': None}
    min_risk = float(cfg.get('min_verified_coverage') or 0.6)
    cap = float(rd_cfg.get('cap') or 15.0)
    if risk_cov['overall'] is None or risk_cov['overall'] < min_risk:
        cap = float(rd_cfg.get('insufficient_coverage_cap') or cap)
        warnings.append('风险事件已核验覆盖率不足，风险扣分上限降至 %.1f 分' % cap)
    applied_ded = min(raw_ded, cap)
    total_score = max(0.0, total - applied_ded)

    # 4) 总分门禁：有效权重 ≥ 阈值、无未决冲突、计分项不含未来重述
    min_weight = float(cfg.get('min_total_effective_weight') or 60.0)
    can_score = (enabled_max_total >= min_weight) and (not any_conflict) and (not restated_picked)
    status_reason = None
    if not can_score:
        total_score = None
        if any_conflict:
            status_reason = '存在未决多源冲突，按 §5.2.1 不输出综合总分'
        elif restated_picked:
            status_reason = ('计分项涉及更新日晚于 as_of 的未来重述数据（%s），不输出综合总分'
                             % '、'.join(sorted(restated_picked)))
        else:
            status_reason = ('启用分组有效满分 %.1f < %.1f，按 §3.6 标记「数据不足」不输出综合总分'
                             % (enabled_max_total, min_weight))
        warnings.append(status_reason)
    status = '数据存在差异' if any_conflict else ('已披露数据' if can_score else '数据不足')
    quality = 'conflict' if any_conflict else ('ok' if can_score and not warnings else 'partial')

    result = {
        'is_model': False,
        'disclosure_status': status,
        'rule_version': cfg['rule_version'],
        'formula_version': FORMULA_VERSION,
        'coverage_rule_version': coverage.COVERAGE_RULE_VERSION,
        'as_of': as_of, 'query_mode': mode,
        'profile': profile_key, 'profile_label': profile.get('label', ''),
        'calibration_note': profile.get('calibration_note', ''),
        'total_score': _round(total_score, 2),
        'total_score_status': 'scored' if can_score else 'insufficient_data',
        'effective_max_total': _round(enabled_max_total, 4) if can_score else None,
        'module_scores': module_scores,
        'weights': {
            'nominal': nominal_weights, 'effective': effective_weights,
            'reweighted': True, 'dedup_policy': cfg.get('dedup_policy') or {},
        },
        'raw_indicators': raw_indicators,
        'risk_deduction': {
            'raw': _round(raw_ded, 4), 'applied': _round(applied_ded, 4), 'cap': cap,
            'findings': [{'rule_id': f.get('rule_id'), 'level': f.get('level'),
                          'name': f.get('name'), 'points': rd_levels.get(f.get('level'), 0.0)}
                         for f in rres.get('findings') or []],
            'skipped_rules': rres.get('skipped_rules') or [],
        },
        'excluded_items': excluded_items,
        'data_coverage': cov,
        'data_quality': {
            'quality': quality, 'disclosure_status': status, 'query_mode': mode,
            'metrics_period': mres.get('period'), 'warnings': warnings,
            'status_reason': status_reason, 'restated_picked': restated_picked,
        },
        'warnings': warnings,
    }
    return result


def _rec_refs(rec):
    """返回指标涉及的全部输入期次与报表引用（不折叠为首条）。"""
    refs = []
    for inp in (rec.get('inputs') or []):
        if inp.get('raw_ref') or inp.get('adopted_id') or inp.get('announce_date'):
            refs.append({
                'raw_ref': inp.get('raw_ref'), 'adopted_id': inp.get('adopted_id'),
                'announce_date': inp.get('announce_date'),
                'period_key': inp.get('period_key'), 'source_id': inp.get('source_id'),
            })
    return refs


def persist(conn, code, as_of, res, input_hash):
    """只追加写入 fundamental_scores（仅 CLI 调用；同 input_hash 幂等）。"""
    ih = input_hash or store.content_hash({'code': code, 'as_of': as_of,
                                           'rule_version': res['rule_version'],
                                           'coverage_rule_version': res['coverage_rule_version']})
    old = conn.execute(
        'SELECT rowid FROM fundamental_scores WHERE code=? AND as_of=? AND rule_version=? '
        'AND coverage_rule_version=? AND input_hash=? LIMIT 1',
        (code, as_of, res['rule_version'], res['coverage_rule_version'], ih)).fetchone()
    if old:
        return {'created': False, 'input_hash': ih}
    created = _now()
    refs = set()
    for rec in (res.get('raw_indicators') or {}).values():
        srs = rec.get('source_refs') or ([rec['source_ref']] if rec.get('source_ref') else [])
        for sr in srs:
            if isinstance(sr, dict) and sr.get('raw_ref'):
                refs.add(sr['raw_ref'])
    conn.execute(
        'INSERT INTO fundamental_scores (code, as_of, rule_version, coverage_rule_version, input_hash, '
        'created_at, module_scores_json, weights_json, raw_indicators_json, data_quality_json, '
        'data_coverage_json, source_ids_json, total_score) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (code, as_of, res['rule_version'], res['coverage_rule_version'], ih, created,
         json.dumps(res['module_scores'], ensure_ascii=False, sort_keys=True),
         json.dumps(res['weights'], ensure_ascii=False, sort_keys=True),
         json.dumps(res['raw_indicators'], ensure_ascii=False, sort_keys=True),
         json.dumps(res['data_quality'], ensure_ascii=False, sort_keys=True),
         json.dumps(res['data_coverage'], ensure_ascii=False, sort_keys=True),
         json.dumps(sorted(refs), ensure_ascii=False), res['total_score']))
    conn.commit()
    return {'created': True, 'input_hash': ih, 'created_at': created}


def main(argv=None):
    ap = argparse.ArgumentParser(description='阶段六综合评分（只追加落库，不开放 HTTP 写）')
    ap.add_argument('--code', required=True)
    ap.add_argument('--as-of', default=datetime.now().strftime('%Y-%m-%d'))
    ap.add_argument('--mode', default=timegate.DEFAULT_MODE, choices=timegate.MODES)
    ap.add_argument('--db', help='自定义数据库路径（默认由 fundamentals.store 决定）')
    ap.add_argument('--write', action='store_true', help='只追加写入 fundamental_scores')
    args = ap.parse_args(argv)
    conn = sqlite3.connect(args.db or store.db_path())
    conn.row_factory = sqlite3.Row
    try:
        from . import api
        res = compute_score(conn, args.code, args.as_of, args.mode)
        ih = api.input_hash_for('score', args.code, args.as_of, args.mode, res,
                                query='code=%s&as_of=%s' % (args.code, args.as_of))
        written = persist(conn, args.code, args.as_of, res, ih) if args.write else None
        print(json.dumps({'ok': True, 'code': args.code, 'as_of': args.as_of, 'mode': args.mode,
                          'total_score': res['total_score'], 'total_score_status': res['total_score_status'],
                          'module_scores': {k: {'enabled': v['enabled'], 'score': v['score'],
                                                'effective_max': v['effective_max']}
                                            for k, v in res['module_scores'].items()},
                          'warnings': res['warnings'], 'written': written},
                         ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
