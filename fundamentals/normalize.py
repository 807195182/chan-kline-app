"""数据标准化层：把供应商原始行映射为统一规范字段并写入标准化事实表。

仅依赖标准库；不 import 任何供应商 SDK（SDK 只在 sources/ 采集层函数内延迟导入）。
"""
import hashlib
import json
import re
from datetime import datetime

NORMALIZE_VERSION = 'norm-1.0'
REPORT_TYPES = {'一季报': 'Q1', '中报': 'H1', '半年报': 'H1', '三季报': 'Q3', '年报': 'FY'}
STATEMENTS = ('income', 'balance', 'cashflow')

# 各表用于字段覆盖率与核心比对的关键字段（对应东财报表列名）
KEY_FIELDS = {
    'income': ('TOTAL_OPERATE_INCOME', 'OPERATE_INCOME', 'OPERATE_PROFIT', 'TOTAL_PROFIT',
               'NETPROFIT', 'PARENT_NETPROFIT'),
    'balance': ('TOTAL_ASSETS', 'TOTAL_LIABILITIES', 'TOTAL_EQUITY', 'TOTAL_PARENT_EQUITY',
                'MONETARYFUNDS', 'SHARE_CAPITAL'),
    'cashflow': ('NETCASH_OPERATE', 'NETCASH_INVEST', 'NETCASH_FINANCE', 'END_CCE'),
}

_META_COLS = frozenset({
    'SECUCODE', 'SECURITY_CODE', 'SECURITY_NAME_ABBR', 'ORG_CODE', 'ORG_TYPE', 'REPORT_DATE',
    'REPORT_TYPE', 'REPORT_DATE_NAME', 'SECURITY_TYPE_CODE', 'NOTICE_DATE', 'UPDATE_DATE', 'CURRENCY',
})


def parse_date(v):
    """规范为 YYYY-MM-DD；空值返回 None（不得用其他日期顶替 announce_date）。"""
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in ('nan', 'nat', 'none', 'null'):
        return None
    d = s[:10]
    if len(d) == 10 and d[4] == '-' and d[7] == '-' and (d[:4] + d[5:7] + d[8:10]).isdigit():
        return d
    return None


def report_type_of(v):
    return REPORT_TYPES.get(str(v or '').strip())


def _clean(v):
    if v is None:
        return None
    if isinstance(v, float) and v != v:
        return None
    if isinstance(v, (int, float, bool, str)):
        return v
    return str(v)


def normalize_statement(statement, raw_row, meta):
    """把一行东财报表原始行映射为 financial_reports 记录（含审计血缘列）。"""
    period = parse_date(raw_row.get('REPORT_DATE'))
    rtype = report_type_of(raw_row.get('REPORT_TYPE')) or _quarter_type(period)
    if not rtype:
        raise ValueError('未知报告类型且无法由报告期推导：%r' % raw_row.get('REPORT_TYPE'))
    announce = parse_date(raw_row.get('NOTICE_DATE'))
    update = parse_date(raw_row.get('UPDATE_DATE'))
    items = {k: _clean(v) for k, v in raw_row.items() if k not in _META_COLS}
    present = sum(1 for k in KEY_FIELDS.get(statement, ()) if items.get(k) is not None)
    total = len(KEY_FIELDS.get(statement, ())) or 1
    announce_status = 'known' if announce else 'missing'
    quality = 'ok' if (period and rtype and announce and present == total) else 'partial'
    return {
        'code': meta['code'],
        'report_period': period,
        'report_type': rtype,
        'statement_type': statement,
        'currency': _clean(raw_row.get('CURRENCY')),
        'update_date': update,
        'items_json': json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
        'source_id': meta['source_id'],
        'source_record_id': meta['source_record_id'],
        'provider_key': meta['provider_key'],
        'source_endpoint': meta.get('source_endpoint'),
        'source_version': meta.get('source_version'),
        'fetch_run_id': meta.get('fetch_run_id'),
        'raw_ref': meta['raw_ref'],
        'raw_version': meta.get('raw_version') or '',
        'data_version': int(meta.get('data_version', 1)),
        'normalize_version': NORMALIZE_VERSION,
        'fetched_at': meta.get('fetched_at'),
        'is_restated': 1 if (update and announce and update > announce) else 0,
        'quality_status': quality,
        'disclosure_status': None if announce else '待核验',
        'rule_version': None,
        'formula_version': None,
        'announce_date': announce,
        'announce_date_status': announce_status,
        'verified_by': None,
        'verified_at': None,
        'adopted_id': None,
    }


def field_coverage(statement, raw_row):
    keys = KEY_FIELDS.get(statement, ())
    if not keys:
        return 1.0
    return round(sum(1 for k in keys if _clean(raw_row.get(k)) is not None) / len(keys), 4)


def _num(v):
    if v is None or v == '':
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def normalize_baostock_profit(raw_row, meta):
    """把 baostock query_profit_data 行映射为 income 标准行（仅含交叉校验字段）。"""
    period = parse_date(raw_row.get('statDate'))
    announce = parse_date(raw_row.get('pubDate'))
    items = {}
    # MBRevenue 是主营业务收入，与东财营业总收入口径不同，不映射以免制造假冲突
    npf = _num(raw_row.get('netProfit'))
    if npf is not None:
        items['NETPROFIT'] = npf
    return {
        'code': meta['code'],
        'report_period': period,
        'report_type': 'FY' if period and period[5:] == '12-31' else _quarter_type(period),
        'statement_type': 'income',
        'currency': 'CNY',
        'update_date': announce,
        'items_json': json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
        'source_id': meta['source_id'],
        'source_record_id': meta['source_record_id'],
        'provider_key': meta['provider_key'],
        'source_endpoint': meta.get('source_endpoint'),
        'source_version': meta.get('source_version'),
        'fetch_run_id': meta.get('fetch_run_id'),
        'raw_ref': meta['raw_ref'],
        'raw_version': meta.get('raw_version') or '',
        'data_version': 1,
        'normalize_version': NORMALIZE_VERSION,
        'fetched_at': meta.get('fetched_at'),
        'is_restated': 0,
        'quality_status': 'partial',
        'disclosure_status': None if announce else '待核验',
        'rule_version': None,
        'formula_version': None,
        'announce_date': announce,
        'announce_date_status': 'known' if announce else 'missing',
        'verified_by': None,
        'verified_at': None,
        'adopted_id': None,
    }


def _quarter_type(period):
    if not period:
        return None
    return {'03-31': 'Q1', '06-30': 'H1', '09-30': 'Q3', '12-31': 'FY'}.get(period[5:10])


def insert_financial_report(conn, rec):
    """追加标准化行；主键冲突（同源同版本同内容）时幂等忽略。返回是否新插入。"""
    cols = list(rec.keys())
    sql = 'INSERT INTO financial_reports (%s) VALUES (%s) ON CONFLICT DO NOTHING' % (
        ', '.join('"%s"' % c for c in cols), ', '.join('?' for _ in cols))
    cur = conn.execute(sql, [rec[c] for c in cols])
    return cur.rowcount > 0


def upsert_company(conn, code, name, exchange, market, is_ah=None):
    conn.execute(
        'INSERT INTO companies (code, name, market, exchange, is_ah) VALUES (?,?,?,?,?) '
        'ON CONFLICT(code) DO UPDATE SET name=COALESCE(excluded.name, companies.name), '
        'exchange=COALESCE(excluded.exchange, companies.exchange)',
        (code, name, market, exchange, is_ah))


# ---------- 阶段四：股东深度分析标准化 ----------

def text(v):
    """空白/NaN 归一为 None；用于供应商文本字段。"""
    s = str(v).strip() if v is not None else ''
    if not s or s.lower() in ('nan', 'nat', 'none', 'null'):
        return None
    return s


def holder_key(kind, key):
    """与供应商无关的稳定身份键：kind ∈ {name, inst}；不依赖原始名称大小写与空白。"""
    norm = re.sub(r'\s+', '', str(key or ''))
    return '%s_%s' % (kind, hashlib.sha1(('%s|%s' % (kind, norm)).encode('utf-8')).hexdigest()[:16])


def rank_key(rank):
    """历史席位键（仅用于兼容 8fa412b 旧采用指针；新键不含名次）。"""
    if rank is None or rank == '':
        return ''
    try:
        return str(int(rank))
    except (TypeError, ValueError):
        return str(rank)


def is_manual_authority(rec):
    """是否为人工数值核对 authority（timegate / collect / coverage 共用同一判定）。

    旧版自动采集误标为 authority（adopt-1.0 / cli:collect）不算人工 authority，按 priority_rule 对待。
    """
    if not rec:
        return False
    if rec.get('adoption_basis') != 'authority' or rec.get('status') != 'adopted':
        return False
    by = str(rec.get('adopted_by') or '')
    rule = str(rec.get('adoption_rule_version') or '')
    return by.startswith('manual') or rule.startswith('adopt-manual')


def _fmt_num(v):
    try:
        return '%.4f' % float(v) if v is not None else ''
    except (TypeError, ValueError):
        return str(v or '')


def txn_key(row):
    """逐笔交易稳定键：日期 + 变动人 + 方向 + 股数 + 价格 + 批内稳定序号（不折叠同日多笔）。"""
    seq = row.get('seat_seq')
    if seq is None:
        seq = row.get('_seat_seq')
    return '%s|%s|%s|%s|%s|%s' % (
        row.get('event_date') or '', row.get('person_name') or '', row.get('event_type') or '',
        _fmt_num(row.get('shares')), _fmt_num(row.get('price')), '' if seq in (None, '') else str(seq))


def old_txn_key(row):
    """8fa412b 旧逐笔键（不含价格与序号，仅用于旧采用指针回退匹配）。"""
    return '%s|%s|%s|%s' % (row.get('event_date') or '', row.get('person_name') or '',
                            row.get('event_type') or '', _fmt_num(row.get('shares')))


INSTITUTION_NAME_HINTS = (
    '基金', '证券', '保险', '信托', '银行', '资产', '投资', '合伙', '企业', '公司', '社保', 'qfii',
    '理财', '计划', '账户', '中心', '集团', '有限', '股份', '资管', '大学', 'etf', 'lof', '私募',
)


def is_institution_name(name):
    s = str(name or '').upper()
    return any(k.upper() in s for k in INSTITUTION_NAME_HINTS)


def holder_identity(code, name):
    """十大股东身份键：机构按名称全局归一；非机构（自然人/无法判断）键含公司代码，不跨公司自动合并。"""
    if is_institution_name(name):
        return 'inst', name
    return 'name', '%s|%s' % (code, name)


def transaction_person(row):
    """返回 (实际变动人, 关联高管)。深市股份变动人姓名优先，避免把亲属交易记到高管本人名下。"""
    person = text(row.get('姓名')) or text(row.get('股份变动人姓名')) or text(row.get('董监高姓名'))
    exec_name = text(row.get('董监高姓名'))
    related = exec_name if (exec_name and exec_name != person) else None
    return person, related


def record_identity_candidate(conn, from_holder_id, to_holder_id, basis, evidence, confidence=0.3,
                              status='manual_pending'):
    """追加身份合并候选证据（只追加、待人工确认，不自动归一）。返回 link_id。"""
    if not from_holder_id or not to_holder_id or from_holder_id == to_holder_id:
        return None
    eh = hashlib.sha1(json.dumps(evidence, ensure_ascii=False, sort_keys=True,
                                 separators=(',', ':')).encode('utf-8')).hexdigest()[:16]
    old = conn.execute(
        'SELECT link_id FROM shareholder_identity_links WHERE from_holder_id=? AND to_holder_id=? '
        'AND basis=? AND evidence_hash=?', (from_holder_id, to_holder_id, basis, eh)).fetchone()
    if old:
        return old['link_id']
    # 同一对身份同一依据只保留一条候选（不因每笔交易重复追加）
    same_pair = conn.execute(
        'SELECT link_id FROM shareholder_identity_links WHERE from_holder_id=? AND to_holder_id=? '
        'AND basis=? ORDER BY version LIMIT 1', (from_holder_id, to_holder_id, basis)).fetchone()
    if same_pair:
        return same_pair['link_id']
    ver = conn.execute(
        'SELECT COALESCE(MAX(version), 0) + 1 FROM shareholder_identity_links '
        'WHERE from_holder_id=? AND to_holder_id=? AND basis=?',
        (from_holder_id, to_holder_id, basis)).fetchone()[0]
    link_id = 'link_' + hashlib.sha1(('%s|%s|%s|%s|%d' % (
        from_holder_id, to_holder_id, basis, eh, ver)).encode('utf-8')).hexdigest()[:16]
    conn.execute(
        'INSERT INTO shareholder_identity_links (link_id, from_holder_id, to_holder_id, basis, evidence_hash, '
        'version, confidence, match_features_json, evidence_json, authority_ref, decided_by, decided_at, status) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (link_id, from_holder_id, to_holder_id, basis, eh, ver, confidence, None,
         json.dumps(evidence, ensure_ascii=False, sort_keys=True), None, 'collect:auto_candidate',
         datetime.now().strftime('%Y-%m-%d %H:%M:%S'), status))
    return link_id


def ensure_shareholder(conn, name, holder_type=None, key_kind='name', id_key=None, source_ref=None, seen_date=None):
    """维护可变身份主数据 shareholders（不覆盖历史证据，source_refs 只增）。返回 holder_id。"""
    name = str(name or '').strip()
    hid = holder_key(key_kind, id_key or name)
    old = conn.execute('SELECT source_refs_json, first_seen, last_seen FROM shareholders WHERE holder_id=?',
                       (hid,)).fetchone()
    refs = []
    if old and old['source_refs_json']:
        try:
            refs = json.loads(old['source_refs_json']) or []
        except ValueError:
            refs = []
    if source_ref and source_ref not in refs:
        refs.append(source_ref)
    dates = [d for d in ((old['first_seen'] if old else None), (old['last_seen'] if old else None), seen_date) if d]
    conn.execute(
        'INSERT INTO shareholders (holder_id, current_name, holder_type, id_basis, confidence, manual_review, '
        'source_refs_json, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?) '
        'ON CONFLICT(holder_id) DO UPDATE SET current_name=excluded.current_name, '
        'holder_type=COALESCE(shareholders.holder_type, excluded.holder_type), '
        'source_refs_json=excluded.source_refs_json, first_seen=excluded.first_seen, last_seen=excluded.last_seen',
        (hid, name, holder_type, key_kind, 0.9 if key_kind == 'inst' else 0.7, 0,
         json.dumps(refs, ensure_ascii=False), min(dates) if dates else None, max(dates) if dates else None))
    return hid


def insert_fact(conn, table, rec):
    """阶段四事实表通用追加写：主键/唯一键冲突幂等忽略（含只追加触发器 RAISE(IGNORE)）。"""
    cols = list(rec.keys())
    sql = 'INSERT INTO "%s" (%s) VALUES (%s) ON CONFLICT DO NOTHING' % (
        table, ', '.join('"%s"' % c for c in cols), ', '.join('?' for _ in cols))
    return conn.execute(sql, [rec[c] for c in cols]).rowcount > 0


def _fact_audit(code, meta, announce, quality='ok'):
    return {
        'code': code, 'source_id': meta['source_id'], 'source_record_id': meta.get('source_record_id') or '',
        'provider_key': meta.get('provider_key'), 'source_endpoint': meta.get('source_endpoint'),
        'source_version': meta.get('source_version'), 'fetch_run_id': meta.get('fetch_run_id'),
        'raw_ref': meta['raw_ref'], 'raw_version': meta.get('raw_version') or '',
        'data_version': int(meta.get('data_version', 1)), 'normalize_version': NORMALIZE_VERSION,
        'fetched_at': meta.get('fetched_at'), 'is_restated': 0, 'quality_status': quality,
        'disclosure_status': None if announce else '待核验', 'announce_date': announce,
        'announce_date_status': 'known' if announce else 'missing',
    }


def normalize_shareholder_count(row, meta):
    """东财股东户数：统计截止日与公告日分离，不互相顶替。"""
    stat_date = parse_date(row.get('股东户数统计截止日'))
    announce = parse_date(row.get('股东户数公告日期'))
    holder_count = _num(row.get('股东户数-本次'))
    rec = {
        'code': meta['code'], 'stat_date': stat_date,
        'holder_count': int(holder_count) if holder_count is not None else None,
        'avg_shares': _num(row.get('户均持股数量')), 'avg_mkt_value': _num(row.get('户均持股市值')),
        'mkt_value_date': stat_date, 'mkt_value_basis': '统计截止日收盘（东财）',
        'total_shares': _num(row.get('总股本')), 'share_change_reason': text(row.get('股本变动原因')),
    }
    rec.update(_fact_audit(meta['code'], meta, announce,
                           'ok' if (stat_date and announce and holder_count is not None) else 'partial'))
    return rec


def normalize_shareholder_holding(row, report_period, announce, meta):
    """十大股东：classify 由接口跨期按实际持股数比较（不按排名推断），入库留空。"""
    name = text(row.get('股东名称'))
    shares = _num(row.get('持股数'))
    chg = row.get('增减')
    if isinstance(chg, str) and '不变' in chg:
        holding_change = 0.0
    else:
        holding_change = _num(chg)
    rec = {
        'code': meta['code'], 'holder_id': meta['holder_id'], 'report_period': report_period,
        'shares': shares, 'ratio': _num(row.get('占总股本持股比例')), 'rank': int(_num(row.get('名次')) or 0) or None,
        'holding_change': holding_change, 'classify': None, 'name_as_reported': name,
    }
    rec.update(_fact_audit(meta['code'], meta, announce,
                           'ok' if (name and shares is not None and announce) else 'partial'))
    return rec


def normalize_institution_holding(row, report_period, announce, meta):
    """机构持股：新浪原始持股数单位为万股，统一换算为股；类型不合并。"""
    shares_wan = _num(row.get('持股数'))
    rec = {
        'code': meta['code'], 'holder_id': meta['holder_id'],
        'inst_type': text(row.get('持股机构类型')) or '未分类', 'report_period': report_period,
        'shares': round(shares_wan * 10000.0, 2) if shares_wan is not None else None,
        'ratio': _num(row.get('持股比例')), 'fund_count': None, 'disclosure_scope': '机构持仓明细（季度）',
    }
    rec.update(_fact_audit(meta['code'], meta, announce,
                           'ok' if (announce and shares_wan is not None) else 'partial'))
    return rec


def normalize_holder_transaction(row, meta):
    """董监高/关联人持股变动：填报日期为公告日；变动人优先，关联高管记入 role；变动数正负决定方向。"""
    person, related = transaction_person(row)
    event_date = parse_date(row.get('变动日期'))
    shares = _num(row.get('变动数'))
    if shares is None:
        shares = _num(row.get('变动股份数量'))
    announce = parse_date(row.get('填报日期'))
    if not person or not event_date or shares is None or shares == 0:
        return None
    price = _num(row.get('变动平均价格'))
    if price is None:
        price = _num(row.get('成交均价'))
    role = text(row.get('职务'))
    if related:
        role = ('%s；关联高管：%s' % (role, related)) if role else ('关联高管：%s' % related)
    rec = {
        'code': meta['code'], 'holder_id': meta.get('holder_id'), 'person_name': person,
        'role': role, 'event_date': event_date,
        'event_type': '增持' if shares > 0 else '减持', 'plan_status': 'completed',
        'shares': abs(shares), 'price': price, 'currency': text(row.get('货币种类')) or 'CNY',
    }
    rec.update(_fact_audit(meta['code'], meta, announce, 'ok' if announce else 'partial'))
    return rec


def normalize_pledge(row, meta):
    """质押快照：质押股数原始单位万股，换算为股；分母口径=总股本。

    数据源未提供公告日期，按 §6.4 置 announce_date=NULL（待核验），不得用 stat_date 顶替。
    """
    stat_date = parse_date(row.get('交易日期'))
    wan = _num(row.get('质押股数'))
    rec = {
        'code': meta['code'], 'holder_id': meta.get('holder_id') or 'agg_total', 'stat_date': stat_date,
        'pledge_shares': round(wan * 10000.0, 2) if wan is not None else None,
        'pledge_ratio': _num(row.get('质押比例')), 'denominator_basis': '总股本（东财质押比例快照）',
        'new_pledge': None, 'released_pledge': None,
    }
    rec.update(_fact_audit(meta['code'], meta, None, 'partial'))
    return rec


def normalize_unlock(row, meta, announce=None):
    """解禁批次：预计（解禁数量）与实际（实际解禁数量）分列；数据源无公告日时不填公告日。"""
    unlock_date = parse_date(row.get('解禁时间'))
    shares = _num(row.get('解禁数量'))
    if not unlock_date or shares is None:
        return None
    rec = {
        'code': meta['code'], 'unlock_date': unlock_date,
        'unlock_type': text(row.get('限售股类型')) or '未分类', 'shares': shares,
        'actual_list_date': None, 'actual_unlock_shares': _num(row.get('实际解禁数量')),
        'ratio_total': _num(row.get('占总市值比例')), 'ratio_float': _num(row.get('占流通市值比例')),
        'holder_type': None,
    }
    rec.update(_fact_audit(meta['code'], meta, announce, 'ok' if announce else 'partial'))
    return rec


def quarter_index(stat_date):
    """YYYY-MM-DD → 连续季度序号（年份×4 + 季内序号）；非法返回 None。"""
    try:
        y, m = int(str(stat_date)[:4]), int(str(stat_date)[5:7])
        if 1 <= m <= 12:
            return y * 4 + (m - 1) // 3
    except (ValueError, TypeError):
        pass
    return None


def shareholder_count_trend(series, as_of, min_periods=3, max_age_days=540):
    """股东户数连续季度与 18 个月时效公共判定（api / score 共用）。

    存在冲突期时不得跳过它跨期比较更早一期：冲突季度打断连续段，且整体不做趋势结论。
    """
    ordered = sorted(series or [], key=lambda x: str(x.get('stat_date') or ''))
    conflicts = [x for x in ordered if x.get('status') == 'conflict' or x.get('quality') == 'conflict']
    by_q = {}
    for x in ordered:
        qi = quarter_index(x.get('stat_date'))
        if qi is None:
            continue
        is_conflict = (x.get('status') == 'conflict' or x.get('quality') == 'conflict')
        if is_conflict:
            by_q[qi] = {'conflict': True, 'stat_date': x.get('stat_date')}
        elif (x.get('status') in (None, 'ok') and x.get('quality') in (None, 'ok')
              and x.get('holder_count') is not None and qi not in by_q):
            by_q[qi] = {'conflict': False, 'stat_date': x.get('stat_date'),
                        'holder_count': x.get('holder_count')}
    qs = sorted(by_q)
    seg = []
    if qs and not by_q[qs[-1]]['conflict']:
        seg = [qs[-1]]
        for i in range(len(qs) - 2, -1, -1):
            if qs[i] == seg[0] - 1 and not by_q[qs[i]]['conflict']:
                seg.insert(0, qs[i])
            else:
                break
    latest = by_q[qs[-1]] if qs else None
    recency_days = None
    if latest and not latest['conflict']:
        try:
            from datetime import date
            recency_days = (date.fromisoformat(as_of) - date.fromisoformat(latest['stat_date'])).days
        except ValueError:
            recency_days = None
    ready = (len(seg) >= min_periods and recency_days is not None
             and 0 <= recency_days <= max_age_days and not conflicts)
    return {
        'ready': ready, 'consecutive_periods': len(seg), 'recency_days': recency_days,
        'conflict_periods': len(conflicts),
        'trend_points': [by_q[q] for q in seg],
        'reason': None if ready else (
            '存在冲突期，禁止跳过冲突期跨期比较' if conflicts else
            '连续季度不足 %d 期或最新期距 as_of 超过 %d 天' % (min_periods, max_age_days)),
    }
