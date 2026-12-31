"""BaoStock 交叉校验适配器：按年/季拉取盈利指标（营收、净利等）。baostock 仅在函数内延迟导入。"""
from .base import RawBatch

QUARTER_END = {1: '03-31', 2: '06-30', 3: '09-30', 4: '12-31'}


def bs_symbol(code):
    return ('sh.' if code.startswith('6') else 'sz.') + code


def fetch_profit(code, year, quarter):
    import baostock as bs  # 延迟导入
    lg = bs.login()
    if lg.error_code != '0':
        raise RuntimeError('baostock 登录失败：%s' % lg.error_msg)
    try:
        rs = bs.query_profit_data(code=bs_symbol(code), year=year, quarter=quarter)
        if rs.error_code != '0':
            raise RuntimeError('baostock 查询失败：%s' % rs.error_msg)
        fields = list(rs.fields)
        rows = []
        while rs.next():
            rows.append(dict(zip(fields, rs.get_row_data())))
        return RawBatch(source_id='baostock:query_profit_data', dataset='financial_reports:income',
                        rows=rows, endpoint='query_profit_data',
                        params={'code': bs_symbol(code), 'year': year, 'quarter': quarter})
    finally:
        bs.logout()
