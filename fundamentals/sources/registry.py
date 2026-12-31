"""数据源注册表：免费源优先（cninfo > akshare_em > baostock），预留 Tushare/Wind/Choice。

新增供应商只需在此登记规格并新增适配器模块（fundamentals/sources/<provider_key>.py），
分析计算层与 api 层不 import 任何供应商 SDK。
"""
import importlib

from . import base  # noqa: F401  (保持包可导入；Data Source 协议见 base.DataSource)

FUTURE_PROVIDERS = {
    'tushare': {'source_name': 'Tushare（预留）', 'priority': 3, 'enabled': 0},
    'wind': {'source_name': 'Wind（预留）', 'priority': 4, 'enabled': 0},
    'choice': {'source_name': 'Choice（预留）', 'priority': 4, 'enabled': 0},
}

SPECS = [
    {
        'source_id': 'cninfo:announcement', 'provider_key': 'cninfo', 'source_name': '巨潮资讯公告',
        'dataset': 'announcement', 'endpoint': 'new/hisAnnouncement/query', 'priority': 0, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 500}', 'notes': 'P0 权威核对：定期报告公告日与公告原文链接',
    },
    {
        'source_id': 'akshare_em:stock_profit_sheet_by_report_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 利润表', 'dataset': 'financial_reports:income',
        'endpoint': 'stock_profit_sheet_by_report_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': 'P1 结构化主源（东财 F10，非官方授权 API）',
    },
    {
        'source_id': 'akshare_em:stock_balance_sheet_by_report_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 资产负债表', 'dataset': 'financial_reports:balance',
        'endpoint': 'stock_balance_sheet_by_report_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': 'P1 结构化主源（东财 F10，非官方授权 API）',
    },
    {
        'source_id': 'akshare_em:stock_cash_flow_sheet_by_report_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 现金流量表', 'dataset': 'financial_reports:cashflow',
        'endpoint': 'stock_cash_flow_sheet_by_report_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': 'P1 结构化主源（东财 F10，非官方授权 API）',
    },
    {
        'source_id': 'akshare_em:stock_zh_a_gdhs_detail_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 股东户数明细', 'dataset': 'shareholder_counts',
        'endpoint': 'stock_zh_a_gdhs_detail_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：股东人数（统计截止日与公告日分离）',
    },
    {
        'source_id': 'akshare_em:stock_gdfx_top_10_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 十大股东', 'dataset': 'shareholder_holdings',
        'endpoint': 'stock_gdfx_top_10_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：十大股东（按报告期；公告日取定期报告公告日）',
    },
    {
        'source_id': 'akshare_em:stock_institute_hold_detail', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/新浪 机构持股明细', 'dataset': 'institutional_holdings',
        'endpoint': 'stock_institute_hold_detail', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：机构持仓明细（季度；持股数原始单位万股）',
    },
    {
        'source_id': 'akshare_em:stock_share_hold_change_sse', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/上交所 董监高持股变动', 'dataset': 'shareholder_transactions',
        'endpoint': 'stock_share_hold_change_sse', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：沪市董监高增减持（含填报日期）',
    },
    {
        'source_id': 'akshare_em:stock_share_hold_change_szse', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/深交所 董监高持股变动', 'dataset': 'shareholder_transactions',
        'endpoint': 'stock_share_hold_change_szse', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：深市董监高增减持（无公告日，按 §6.4 待核验）',
    },
    {
        'source_id': 'akshare_em:stock_gpzy_pledge_ratio_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 股权质押比例快照', 'dataset': 'equity_pledges',
        'endpoint': 'stock_gpzy_pledge_ratio_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：质押快照（交易日，质押股数原始单位万股，比例分母=总股本）',
    },
    {
        'source_id': 'akshare_em:stock_restricted_release_queue_em', 'provider_key': 'akshare_em',
        'source_name': 'AkShare/东财 限售解禁批次', 'dataset': 'share_unlocks',
        'endpoint': 'stock_restricted_release_queue_em', 'priority': 1, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 800}', 'notes': '阶段四：解禁批次（数据源无公告日，按 §6.4 仅列待核验）',
    },
    {
        'source_id': 'baostock:query_profit_data', 'provider_key': 'baostock', 'source_name': 'BaoStock 盈利指标',
        'dataset': 'financial_reports:income', 'endpoint': 'query_profit_data', 'priority': 2, 'enabled': 1,
        'rate_limit_json': '{"min_interval_ms": 300}', 'notes': 'P2 交叉校验源（净利/营收）',
    },
    {
        'source_id': 'tushare:income', 'provider_key': 'tushare', 'source_name': 'Tushare（预留）',
        'dataset': 'financial_reports:income', 'endpoint': 'income', 'priority': 3, 'enabled': 0, 'notes': '预留：未启用',
    },
    {
        'source_id': 'wind:income', 'provider_key': 'wind', 'source_name': 'Wind（预留）',
        'dataset': 'financial_reports:income', 'endpoint': 'income', 'priority': 4, 'enabled': 0, 'notes': '预留：未启用',
    },
    {
        'source_id': 'choice:income', 'provider_key': 'choice', 'source_name': 'Choice（预留）',
        'dataset': 'financial_reports:income', 'endpoint': 'income', 'priority': 4, 'enabled': 0, 'notes': '预留：未启用',
    },
]


def specs():
    return [dict(s) for s in SPECS]


def spec_of(source_id):
    for s in SPECS:
        if s['source_id'] == source_id:
            return s
    return None


def register_all(conn):
    """把内置与预留数据源登记进 source_registry（每 source_id 仅一次）。"""
    from .. import store
    for s in SPECS:
        store.register_source(conn, s)


def load_adapter(provider_key):
    """按 provider_key 延迟加载适配器模块；未实现的预留供应商返回 None。"""
    try:
        return importlib.import_module('fundamentals.sources.%s' % provider_key)
    except ImportError:
        return None
