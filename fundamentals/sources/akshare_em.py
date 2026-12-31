"""AkShare/东财免费源适配器：三表按报告期拉取。akshare 仅在 fetch 函数内延迟导入。"""
from .base import RawBatch

FUNCS = {
    'income': 'stock_profit_sheet_by_report_em',
    'balance': 'stock_balance_sheet_by_report_em',
    'cashflow': 'stock_cash_flow_sheet_by_report_em',
}


def em_symbol(code):
    if code.startswith('6'):
        return 'SH' + code
    if code.startswith(('4', '8')):
        return 'BJ' + code
    return 'SZ' + code


def _plain(v):
    if v is None:
        return None
    try:
        if v != v:  # NaN / NaT
            return None
    except Exception:
        pass
    if hasattr(v, 'strftime'):
        try:
            return v.strftime('%Y-%m-%d')
        except Exception:
            return str(v)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, str)):
        return v
    if hasattr(v, 'item'):
        try:
            return _plain(v.item())
        except Exception:
            pass
    return str(v)


def dataframe_to_rows(df):
    return [{str(k): _plain(v) for k, v in rec.items()} for rec in df.to_dict(orient='records')]


def fetch_statement(statement, code):
    """返回该报表全部报告期的原始行；dataset 记为 financial_reports:<statement>。"""
    import akshare as ak  # 延迟导入：仅 CLI 采集路径加载第三方 SDK
    fn = getattr(ak, FUNCS[statement])
    df = fn(symbol=em_symbol(code))
    return RawBatch(source_id='akshare_em:%s' % FUNCS[statement],
                    dataset='financial_reports:%s' % statement,
                    rows=dataframe_to_rows(df), endpoint=FUNCS[statement],
                    params={'symbol': em_symbol(code)})


def fetch_shareholder_counts(code):
    """东财股东户数明细（统计截止日与公告日分离）。"""
    import akshare as ak
    df = ak.stock_zh_a_gdhs_detail_em(symbol=code)
    return RawBatch(source_id='akshare_em:stock_zh_a_gdhs_detail_em', dataset='shareholder_counts',
                    rows=dataframe_to_rows(df), endpoint='stock_zh_a_gdhs_detail_em', params={'symbol': code})


def fetch_top_holders(code, report_period):
    """东财十大股东（按报告期）。"""
    import akshare as ak
    sym = em_symbol(code)
    df = ak.stock_gdfx_top_10_em(symbol=sym, date=report_period.replace('-', ''))
    return RawBatch(source_id='akshare_em:stock_gdfx_top_10_em', dataset='shareholder_holdings',
                    rows=dataframe_to_rows(df), endpoint='stock_gdfx_top_10_em',
                    params={'symbol': sym, 'date': report_period})


def fetch_institution_holdings(code, quarter):
    """新浪机构持股明细（quarter = 年份 + 1/2/3/4 季报序号；持股数单位万股）。"""
    import akshare as ak
    df = ak.stock_institute_hold_detail(symbol=code, quarter=quarter)
    return RawBatch(source_id='akshare_em:stock_institute_hold_detail', dataset='institutional_holdings',
                    rows=dataframe_to_rows(df), endpoint='stock_institute_hold_detail',
                    params={'symbol': code, 'quarter': quarter})


def fetch_holder_transactions(code):
    """交易所董监高持股变动（沪市/深市分别对应 SSE/SZSE 接口）。"""
    import akshare as ak
    if code.startswith('6'):
        df = ak.stock_share_hold_change_sse(symbol=code)
        ep = 'stock_share_hold_change_sse'
    else:
        df = ak.stock_share_hold_change_szse(symbol=code)
        ep = 'stock_share_hold_change_szse'
    return RawBatch(source_id='akshare_em:%s' % ep, dataset='shareholder_transactions',
                    rows=dataframe_to_rows(df), endpoint=ep, params={'symbol': code})


def fetch_pledges(code, stat_date):
    """东财股权质押比例快照（按交易日全市场，过滤出目标公司）；market_row_count 记录全市场行数。"""
    import akshare as ak
    df = ak.stock_gpzy_pledge_ratio_em(date=stat_date.replace('-', ''))
    all_rows = dataframe_to_rows(df)
    rows = [r for r in all_rows if str(r.get('股票代码') or '').zfill(6) == code]
    return RawBatch(source_id='akshare_em:stock_gpzy_pledge_ratio_em', dataset='equity_pledges',
                    rows=rows, endpoint='stock_gpzy_pledge_ratio_em', params={'date': stat_date, 'code': code},
                    market_row_count=len(all_rows))


def fetch_unlocks(code):
    """东财限售解禁批次（数据源不含公告日）。"""
    import akshare as ak
    df = ak.stock_restricted_release_queue_em(symbol=code)
    return RawBatch(source_id='akshare_em:stock_restricted_release_queue_em', dataset='share_unlocks',
                    rows=dataframe_to_rows(df), endpoint='stock_restricted_release_queue_em', params={'symbol': code})
