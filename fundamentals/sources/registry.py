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
