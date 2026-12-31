"""数据标准化层：把供应商原始行映射为统一规范字段并写入标准化事实表。

仅依赖标准库；不 import 任何供应商 SDK（SDK 只在 sources/ 采集层函数内延迟导入）。
"""
import json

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
    return s[:10]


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
    rtype = report_type_of(raw_row.get('REPORT_TYPE'))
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
    rev = _num(raw_row.get('MBRevenue'))
    if rev is not None:
        items['TOTAL_OPERATE_INCOME'] = rev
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
    sql = 'INSERT OR IGNORE INTO financial_reports (%s) VALUES (%s)' % (
        ', '.join('"%s"' % c for c in cols), ', '.join('?' for _ in cols))
    cur = conn.execute(sql, [rec[c] for c in cols])
    return cur.rowcount > 0


def fact_pk(rec):
    return '|'.join(str(rec.get(k, '')) for k in (
        'code', 'report_period', 'report_type', 'statement_type', 'source_id', 'source_record_id',
        'raw_version', 'raw_ref', 'data_version', 'normalize_version'))


def upsert_company(conn, code, name, exchange, market, is_ah=None):
    conn.execute(
        'INSERT INTO companies (code, name, market, exchange, is_ah) VALUES (?,?,?,?,?) '
        'ON CONFLICT(code) DO UPDATE SET name=COALESCE(excluded.name, companies.name), '
        'exchange=COALESCE(excluded.exchange, companies.exchange)',
        (code, name, market, exchange, is_ah))
