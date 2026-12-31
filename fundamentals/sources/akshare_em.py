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
