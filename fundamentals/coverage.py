"""覆盖率计算（§3.6 六模块分域；阶段三实现财务模块，其余模块保留分域占位）。"""
import json
from datetime import date

from . import normalize, timegate

COVERAGE_RULE_VERSION = '1.0'
MODULES = (
    ('financial', '财务'),
    ('shareholder_count', '股东人数'),
    ('top_shareholders', '十大股东'),
    ('institutional', '机构持股'),
    ('shareholder_events', '股东事件'),
    ('risk_events', '风险事件'),
)
STATUS_LABELS = ('已披露数据', '历史覆盖不足', '该期未披露', '数据暂不可获取', '数据存在差异', '待核验')
EXCLUDED_LABELS = ('未到期', '无披露义务', '不适用', '无披露事项', '披露义务不可判定', '未核验')
CORE_FIELDS = normalize.KEY_FIELDS
MODULE_PENDING_NOTE = {
    'shareholder_count': '阶段四已接入采集；披露义务目录未接入，覆盖率不可计算（披露义务不可判定）',
    'top_shareholders': '阶段四已接入采集；披露义务目录未接入，覆盖率不可计算（披露义务不可判定）',
    'institutional': '阶段四已接入采集；机构持股仅部分机构有强制披露义务，覆盖率不可计算（披露义务不可判定）',
    'shareholder_events': '阶段四已接入采集；事件驱动披露无固定应披露目录，覆盖率不可计算（披露义务不可判定）',
    'risk_events': '公告事件类风险尚未采集（阶段五扩展）',
}


def disclosure_deadline(period):
    """A 股定期报告法定披露截止日：Q1→04-30，H1→08-31，Q3→10-31，FY→次年 04-30。"""
    y, md = int(period[:4]), period[5:10]
    if md == '03-31':
        return date(y, 4, 30)
    if md == '06-30':
        return date(y, 8, 31)
    if md == '09-30':
        return date(y, 10, 31)
    return date(y + 1, 4, 30)


def _quarter_ends(start, end):
    """start..end 之间所有季末报告期（YYYY-MM-DD）。"""
    out = []
    y, m = int(start[:4]), int(start[5:7])
    q = (m - 1) // 3 + 1
    while True:
        mm = q * 3
        yy = y + (mm - 1) // 12
        mm = (mm - 1) % 12 + 1
        d = date(yy, mm, {3: 31, 6: 30, 9: 30, 12: 31}[mm])
        if d > end:
            break
        p = d.strftime('%Y-%m-%d')
        if p >= start:
            out.append(p)
        q += 1
        if q > 4:
            q, y = 1, y + 1
    return out


def _empty_excluded():
    return {k: 0 for k in EXCLUDED_LABELS}


def _minus_years(d, n):
    try:
        return d.replace(year=d.year - n)
    except ValueError:
        return d.replace(year=d.year - n, day=28)


def _window_start(conn, code, as_date):
    """固定 5 年窗口：max(上市日, as_of 前 5 年)；库内采集起点不参与决定分母。"""
    start = _minus_years(as_date, 5)
    row = conn.execute('SELECT list_date FROM companies WHERE code = ?', (code,)).fetchone()
    ld = (row['list_date'] or '')[:10] if row else ''
    if len(ld) == 10 and ld[4] == '-' and ld[7] == '-':
        try:
            ldate = date(int(ld[:4]), int(ld[5:7]), int(ld[8:10]))
            if ldate > start:
                start = ldate
        except ValueError:
            pass
    return start


def financial_coverage(conn, code, as_of, mode, sels=None):
    """财务模块覆盖率：应披露核心字段数（分母） vs 已核验的可见核心字段数（分子，严格）。

    另返回 disclosed（已披露字段数，含未核验）与 unverified（已披露未核验字段数）；
    分子只计已通过采用记录的已核验字段，未核验字段标「待核验」且进 excluded_counts['未核验']。
    """
    if sels is None:
        sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    sel_map = {(s['period_key'], s['group'].get('statement_type')): s for s in sels}
    rows = conn.execute(
        "SELECT DISTINCT report_period, statement_type, announce_date IS NULL AS ann_null "
        "FROM financial_reports WHERE code = ?", (code,)).fetchall()
    as_date = date(int(as_of[:4]), int(as_of[5:7]), int(as_of[8:10]))
    if not rows:
        return {'numerator': 0, 'denominator': 0, 'overall': None, 'disclosed': 0, 'unverified': 0,
                'disclosed_overall': None, 'status_counts': {}, 'excluded_counts': _empty_excluded(),
                'coverage_rule_version': COVERAGE_RULE_VERSION, 'due_periods': 0, 'window_start': None,
                'note': 'N/A（无应披露项）'}
    periods = _quarter_ends(_window_start(conn, code, as_date).strftime('%Y-%m-%d'), as_date)
    unverified_pairs = {(r['report_period'], r['statement_type']) for r in rows if r['ann_null']}
    status_counts = {k: 0 for k in STATUS_LABELS}
    excluded = _empty_excluded()
    numerator = denominator = disclosed = unverified = due_count = 0
    for p in periods:
        due = disclosure_deadline(p) < as_date
        for stmt, fields in CORE_FIELDS.items():
            n = len(fields)
            if not due:
                excluded['未到期'] += n
                continue
            sel = sel_map.get((p, stmt))
            if sel is None:
                if (p, stmt) in unverified_pairs:
                    excluded['未核验'] += n
                    status_counts['待核验'] += n
                else:
                    denominator += n
                    status_counts['数据暂不可获取'] += n
                continue
            denominator += n
            due_count += 1
            if sel['status'] == 'conflict':
                status_counts['数据存在差异'] += n
                continue
            if sel['status'] != 'ok' or not sel.get('chosen'):
                lab = sel.get('disclosure_status') or '数据暂不可获取'
                status_counts[lab] = status_counts.get(lab, 0) + n
                continue
            try:
                items = json.loads(sel['chosen'].get('items_json') or '{}')
            except ValueError:
                items = {}
            present = sum(1 for k in fields if items.get(k) is not None)
            disclosed += present
            verified = bool(sel.get('adopted')) and (sel.get('adopted') or {}).get('status') == 'adopted'
            if verified:
                numerator += present
                status_counts['已披露数据'] += present
            else:
                unverified += present
                excluded['未核验'] += present
                status_counts['待核验'] += present
            if present < n:
                status_counts['该期未披露'] += (n - present)
    overall = round(numerator / denominator, 4) if denominator else None
    disclosed_overall = round(disclosed / denominator, 4) if denominator else None
    note = 'N/A（无应披露项）' if not denominator else (
        '按 §3.6 财务模块口径：窗口为 max(上市日, as_of 前 5 年)；分母为应披露核心字段数，'
        '分子只计已核验（有采用记录）的可见字段；已披露未核验字段计入 disclosed 并列「待核验」')
    return {'numerator': numerator, 'denominator': denominator, 'overall': overall,
            'disclosed': disclosed, 'unverified': unverified, 'disclosed_overall': disclosed_overall,
            'status_counts': status_counts, 'excluded_counts': excluded,
            'coverage_rule_version': COVERAGE_RULE_VERSION, 'due_periods': due_count,
            'window_start': _window_start(conn, code, as_date).strftime('%Y-%m-%d'), 'note': note}


def build_data_coverage(conn, code, as_of, mode, sels=None):
    """组装 meta.data_coverage：六模块分域结构（阶段三仅财务模块有数据，其余显式标注待实现）。"""
    fin = financial_coverage(conn, code, as_of, mode, sels=sels)
    by_module = {'financial': dict(fin, label='财务')}
    for key, label in MODULES:
        if key == 'financial':
            continue
        by_module[key] = {
            'label': label, 'numerator': 0, 'denominator': 0, 'overall': None,
            'status_counts': {k: 0 for k in STATUS_LABELS}, 'excluded_counts': _empty_excluded(),
            'coverage_rule_version': COVERAGE_RULE_VERSION, 'note': MODULE_PENDING_NOTE.get(key, ''),
        }
    return {
        'overall': fin['overall'], 'by_module': by_module,
        'numerator': fin['numerator'], 'denominator': fin['denominator'],
        'status_counts': dict(fin['status_counts']), 'excluded_counts': dict(fin['excluded_counts']),
        'coverage_rule_version': COVERAGE_RULE_VERSION, 'note': fin['note'],
    }
