"""覆盖率计算（§3.6 六模块分域；财务、股东人数、十大股东、风险事件已实现，其余显式标注）。

口径（coverage_rule_version=1.2）：
- 已核验 = 人工 authority 采用（normalize.is_manual_authority）且 status='adopted'；
- 公告日已知但未核对的记录仍计入分母、不计分子（分母不随核验进度变化）；
- 只有公告日为 NULL（待核验）等情形才从分母排除，列入 excluded_counts['未核验']；
- 分母为 0 时 overall=None（N/A）；
- 例外（P1-5）：风险事件（质押/冻结）为公告事实类数据，披露即可得，
  分子不要求人工 authority，口径差异写入模块 note。
"""
import json
from datetime import date

from . import normalize, timegate

COVERAGE_RULE_VERSION = '1.2'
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
SH_COUNT_FIELDS = ('holder_count', 'stat_date', 'announce_date')
TOP_FIELDS = ('name_as_reported', 'shares', 'ratio', 'rank')
TOP_SEATS_EXPECTED = 10
MODULE_PENDING_NOTE = {
    'institutional': '机构持股按机构类型分别设分母，机构披露义务目录尚未接入（阶段四扩展）',
    'shareholder_events': '事件驱动披露无固定应披露目录，暂不计分母（披露义务不可判定）',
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


def _empty_status():
    return {k: 0 for k in STATUS_LABELS}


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


def _verified(sel):
    """已核验（数值已核对）：人工 authority 采用且 status='adopted'（共用 normalize 判定）。"""
    a = sel.get('authority_adopted') or sel.get('adopted') or {}
    return normalize.is_manual_authority(a)


def _result(numerator, denominator, disclosed, unverified, status_counts, excluded, note, extra=None):
    res = {
        'numerator': numerator, 'denominator': denominator,
        'overall': round(numerator / denominator, 4) if denominator else None,
        'disclosed': disclosed, 'unverified': unverified,
        'disclosed_overall': round(disclosed / denominator, 4) if denominator else None,
        'status_counts': status_counts, 'excluded_counts': excluded,
        'coverage_rule_version': COVERAGE_RULE_VERSION, 'note': note,
    }
    if extra:
        res.update(extra)
    return res


def _tally_field(sel, n, present, verified, st):
    """按字段数记一笔：公告日已知的记录全部进分母（不随核验进度变化）；已核验才进分子。"""
    st['denominator'] += n
    if verified:
        st['numerator'] += present
        st['status']['已披露数据'] += present
    else:
        st['unverified'] += present
        st['status']['待核验'] += present
    if present < n:
        st['status']['该期未披露'] += (n - present)


def financial_coverage(conn, code, as_of, mode, sels=None):
    """财务模块覆盖率（§3.6）：分母为应披露核心字段中可判定项，分子仅计已核验（authority）字段。"""
    if sels is None:
        sels = timegate.select_many(conn, 'financial_reports', code, as_of, mode)
    sel_map = {(s['period_key'], s['group'].get('statement_type')): s for s in sels}
    rows = conn.execute(
        "SELECT DISTINCT report_period, statement_type, announce_date IS NULL AS ann_null "
        "FROM financial_reports WHERE code = ?", (code,)).fetchall()
    as_date = date(int(as_of[:4]), int(as_of[5:7]), int(as_of[8:10]))
    if not rows:
        return _result(0, 0, 0, 0, {}, _empty_excluded(), 'N/A（无应披露项）',
                       {'due_periods': 0, 'window_start': None})
    periods = _quarter_ends(_window_start(conn, code, as_date).strftime('%Y-%m-%d'), as_date)
    unverified_pairs = {(r['report_period'], r['statement_type']) for r in rows if r['ann_null']}
    st = {'numerator': 0, 'denominator': 0, 'disclosed': 0, 'unverified': 0,
          'status': _empty_status(), 'excluded': _empty_excluded()}
    due_count = 0
    for p in periods:
        due = disclosure_deadline(p) < as_date
        for stmt, fields in CORE_FIELDS.items():
            n = len(fields)
            if not due:
                st['excluded']['未到期'] += n
                continue
            sel = sel_map.get((p, stmt))
            if sel is None:
                if (p, stmt) in unverified_pairs:
                    st['excluded']['未核验'] += n
                    st['status']['待核验'] += n
                else:
                    st['denominator'] += n
                    st['status']['数据暂不可获取'] += n
                continue
            due_count += 1
            if sel['status'] == 'conflict':
                st['denominator'] += n
                st['status']['数据存在差异'] += n
                continue
            if sel['status'] != 'ok' or not sel.get('chosen'):
                st['denominator'] += n
                lab = sel.get('disclosure_status') or '数据暂不可获取'
                st['status'][lab] = st['status'].get(lab, 0) + n
                continue
            try:
                items = json.loads(sel['chosen'].get('items_json') or '{}')
            except ValueError:
                items = {}
            present = sum(1 for k in fields if items.get(k) is not None)
            st['disclosed'] += present
            _tally_field(sel, n, present, _verified(sel), st)
    note = 'N/A（无应披露项）' if not st['denominator'] else (
        '按 §3.6 财务模块口径（coverage_rule_version=%s）：窗口为 max(上市日, as_of 前 5 年)；'
        '公告日已知的应披露字段全部计入分母，分子仅计人工数值核对（manual authority）的字段；'
        '仅公告日核对/未核对的字段计入 disclosed/unverified，不计分子；仅公告日 NULL 的待核验记录移出分母' % COVERAGE_RULE_VERSION)
    return _result(st['numerator'], st['denominator'], st['disclosed'], st['unverified'],
                   st['status'], st['excluded'], note,
                   {'due_periods': due_count,
                    'window_start': _window_start(conn, code, as_date).strftime('%Y-%m-%d')})


def shareholder_count_coverage(conn, code, as_of, mode):
    """股东人数模块（§3.6）：分母=截至 as_of 已公告统计期数 ×（户数、统计截止日、公告日）。"""
    sels = timegate.select_many(conn, 'shareholder_counts', code, as_of, mode)
    sel_map = {s['period_key']: s for s in sels}
    rows = conn.execute(
        "SELECT stat_date, announce_date, announce_date IS NULL AS ann_null FROM shareholder_counts WHERE code=?",
        (code,)).fetchall()
    periods = {}
    for r in rows:
        d = periods.setdefault(r['stat_date'], {'ann': [], 'null': False})
        if r['ann_null']:
            d['null'] = True
        elif r['announce_date'] and r['announce_date'] <= as_of:
            d['ann'].append(r['announce_date'])
    st = {'numerator': 0, 'denominator': 0, 'disclosed': 0, 'unverified': 0,
          'status': _empty_status(), 'excluded': _empty_excluded()}
    n = len(SH_COUNT_FIELDS)
    for p in sorted(periods):
        info = periods[p]
        if info['ann']:
            sel = sel_map.get(p)
            if sel is None:
                st['denominator'] += n
                st['status']['数据暂不可获取'] += n
                continue
            if sel['status'] == 'conflict':
                st['denominator'] += n
                st['status']['数据存在差异'] += n
                continue
            if sel['status'] != 'ok' or not sel.get('chosen'):
                st['denominator'] += n
                lab = sel.get('disclosure_status') or '数据暂不可获取'
                st['status'][lab] = st['status'].get(lab, 0) + n
                continue
            row = sel['chosen']
            present = sum(1 for f in SH_COUNT_FIELDS if row.get(f) is not None)
            st['disclosed'] += present
            _tally_field(sel, n, present, _verified(sel), st)
        elif info['null']:
            st['excluded']['未核验'] += n
            st['status']['待核验'] += n
        else:
            st['excluded']['未到期'] += n
    note = ('N/A（无应披露项）' if not st['denominator'] else
            '按 §3.6 股东人数口径（coverage_rule_version=%s）：分母=截至 as_of 有公告日的统计期数 × 3 字段'
            '（户数/统计截止日/公告日），公告日已知未核对仍计入分母、不计分子；仅公告日 NULL 的待核验期移出分母'
            % COVERAGE_RULE_VERSION)
    return _result(st['numerator'], st['denominator'], st['disclosed'], st['unverified'],
                   st['status'], st['excluded'], note, {'periods_announced': sum(1 for v in periods.values() if v['ann'])})


def top_shareholders_coverage(conn, code, as_of, mode):
    """十大股东模块（§3.6）：分母=已公告定期报告期数 × 应列示席位（默认 10，有公告口径证据才减少）× 4 字段。"""
    sels = timegate.select_many(conn, 'shareholder_holdings', code, as_of, mode)
    by_period = {}
    for s in sels:
        by_period.setdefault(s['period_key'], []).append(s)
    periods = [r['report_period'] for r in conn.execute(
        "SELECT DISTINCT report_period FROM financial_reports WHERE code=? AND announce_date IS NOT NULL "
        "AND announce_date <= ? ORDER BY report_period", (code, as_of)).fetchall()]
    st = {'numerator': 0, 'denominator': 0, 'disclosed': 0, 'unverified': 0,
          'status': _empty_status(), 'excluded': _empty_excluded()}
    nfield = len(TOP_FIELDS)
    for p in periods:
        plist = by_period.get(p, [])
        seats = TOP_SEATS_EXPECTED
        for s in plist:
            row = s.get('chosen') or {}
            ev = row.get('seats_expected')
            if isinstance(ev, int) and 0 < ev < seats:
                seats = ev
        if not plist:
            st['denominator'] += seats * nfield
            st['status']['数据暂不可获取'] += seats * nfield
            continue
        ok_sels = sorted([s for s in plist if s['status'] == 'ok' and s.get('chosen')],
                         key=lambda s: (s['group'].get('holder_id'), s['group'].get('seat_seq', 0)))
        conflict_sels = [s for s in plist if s['status'] == 'conflict']
        used = 0
        for s in ok_sels[:seats]:
            row = s['chosen']
            present = sum(1 for f in TOP_FIELDS if row.get(f) is not None)
            st['disclosed'] += present
            _tally_field(s, nfield, present, _verified(s), st)
            used += 1
        remaining = seats - used
        for _s in conflict_sels[:remaining]:
            st['denominator'] += nfield
            st['status']['数据存在差异'] += nfield
            remaining -= 1
        if remaining > 0:
            st['denominator'] += remaining * nfield
            st['status']['该期未披露'] += remaining * nfield
    note = ('N/A（无应披露项）' if not st['denominator'] else
            '按 §3.6 十大股东口径（coverage_rule_version=%s）：分母=已公告定期报告期数 × 应列示席位'
            '（默认 10 席，有公告口径证据才减少）× 4 字段（名称/持股数/比例/名次）；'
            '公告日已知未核对仍计入分母、不计分子' % COVERAGE_RULE_VERSION)
    return _result(st['numerator'], st['denominator'], st['disclosed'], st['unverified'],
                   st['status'], st['excluded'], note, {'periods_announced': len(periods)})


def risk_events_coverage(conn, code, as_of, mode):
    """风险事件模块（P1-5）：质押/冻结公告事实的可得性覆盖率。

    口径（与财务/股东模块的「已核验」口径不同，差异写入 note）：
    - 质押：分母=截至 as_of 可见（公告日已知且 <= as_of）的统计期数 × 1 字段（质押比例）；
      冲突期计入分母标「数据存在差异」；分子=可见且有质押比例的期数（披露即可得，不要求人工 authority）。
    - 冻结：分母=可见事件数 × 1 字段（冻结比例）；分子=可见且有冻结比例的事件数。
    - 两表均无可见记录时 denominator=0 → overall=None（N/A，即「风险事件未采集」）。
    """
    st = {'numerator': 0, 'denominator': 0, 'disclosed': 0, 'unverified': 0,
          'status': _empty_status(), 'excluded': _empty_excluded()}
    # 1) 质押：按统计期聚合
    p_sels = timegate.select_many(conn, 'equity_pledges', code, as_of, mode)
    by_period = {}
    for s in p_sels:
        if s.get('period_key') and str(s['period_key'])[:10] <= as_of:
            by_period.setdefault(s['period_key'], []).append(s)
    for _p, plist in sorted(by_period.items()):
        if any(s['status'] == 'conflict' for s in plist):
            st['denominator'] += 1
            st['status']['数据存在差异'] += 1
            continue
        ok = [s for s in plist if s['status'] == 'ok' and s.get('chosen')]
        st['denominator'] += 1
        row = ok[0]['chosen'] if ok else None
        if row is not None and row.get('pledge_ratio') is not None:
            st['numerator'] += 1
            st['disclosed'] += 1
            st['status']['已披露数据'] += 1
        else:
            st['status']['该期未披露'] += 1
    # 2) 冻结：按事件聚合
    f_sels = timegate.select_many(conn, 'equity_freezes', code, as_of, mode)
    for s in f_sels:
        if s.get('period_key') and str(s['period_key'])[:10] > as_of:
            continue
        if s['status'] == 'conflict':
            st['denominator'] += 1
            st['status']['数据存在差异'] += 1
            continue
        row = s.get('chosen') or {}
        if s['status'] == 'ok' and row.get('freeze_shares') is not None:
            st['denominator'] += 1
            st['disclosed'] += 1
            if row.get('ratio') is not None:
                st['numerator'] += 1
                st['status']['已披露数据'] += 1
            else:
                st['status']['该期未披露'] += 1
    note = ('N/A（无已公告风险事件记录，视同「风险事件未采集」）' if not st['denominator'] else
            '按风险事件口径（coverage_rule_version=%s）：质押=可见统计期数 × 1 字段（质押比例），'
            '冻结=可见事件数 × 1 字段（冻结比例）；风险事件为公告事实类数据，披露即可得，'
            '分子不要求人工 authority（与财务/股东模块「已核验」口径不同）' % COVERAGE_RULE_VERSION)
    return _result(st['numerator'], st['denominator'], st['disclosed'], st['unverified'],
                   st['status'], st['excluded'], note,
                   {'tables': ['equity_pledges', 'equity_freezes']})


def _placeholder(label, key):
    return {'label': label, 'numerator': 0, 'denominator': 0, 'overall': None,
            'disclosed': 0, 'unverified': 0, 'disclosed_overall': None,
            'status_counts': _empty_status(), 'excluded_counts': _empty_excluded(),
            'coverage_rule_version': COVERAGE_RULE_VERSION, 'note': MODULE_PENDING_NOTE.get(key, '')}


def build_data_coverage(conn, code, as_of, mode, sels=None):
    """组装 meta.data_coverage：六模块分域 + 总体聚合（未核验字段已从分母剔除）。"""
    fin = financial_coverage(conn, code, as_of, mode, sels=sels)
    shc = shareholder_count_coverage(conn, code, as_of, mode)
    top = top_shareholders_coverage(conn, code, as_of, mode)
    risk = risk_events_coverage(conn, code, as_of, mode)
    mods = {'financial': dict(fin, label='财务'),
            'shareholder_count': dict(shc, label='股东人数'),
            'top_shareholders': dict(top, label='十大股东'),
            'risk_events': dict(risk, label='风险事件')}
    for key, label in MODULES:
        if key not in mods:
            mods[key] = _placeholder(label, key)
    numerator = sum(m['numerator'] for m in mods.values())
    denominator = sum(m['denominator'] for m in mods.values())
    disclosed = sum(m.get('disclosed', 0) for m in mods.values())
    unverified = sum(m.get('unverified', 0) for m in mods.values())
    status_counts = _empty_status()
    excluded = _empty_excluded()
    for m in mods.values():
        for k, v in (m.get('status_counts') or {}).items():
            status_counts[k] = status_counts.get(k, 0) + v
        for k, v in (m.get('excluded_counts') or {}).items():
            excluded[k] = excluded.get(k, 0) + v
    return {
        'overall': round(numerator / denominator, 4) if denominator else None,
        'disclosed_overall': round(disclosed / denominator, 4) if denominator else None,
        'by_module': mods, 'numerator': numerator, 'denominator': denominator,
        'disclosed': disclosed, 'unverified': unverified,
        'status_counts': status_counts, 'excluded_counts': excluded,
        'coverage_rule_version': COVERAGE_RULE_VERSION,
        'note': '总体=六模块分域聚合（coverage_rule_version=%s）；公告日已知字段全部计入分母，分子仅计人工数值核对（manual authority）字段' % COVERAGE_RULE_VERSION,
    }
