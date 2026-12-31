"""第二阶段单元测试：存储/多源唯一键/只追加、双模式时点闸门、快照哈希、标准化边界。

用法：python tests/fundamentals_unit_test.py
仅使用临时 SQLite（tempfile），不触碰 data/fundamentals.db 与 holdings/。
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fundamentals import coverage, industry, metrics, normalize, risks, store, timegate  # noqa: E402
from fundamentals.sources import registry  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond, extra=''):
    global PASS
    if cond:
        PASS += 1
        print('PASS %-52s %s' % (name, extra))
    else:
        FAIL.append(name)
        print('FAIL %-52s %s' % (name, extra))


TMP = tempfile.mkdtemp(prefix='fund_unit_')
DB = os.path.join(TMP, 't.db')
conn = store.init_db(DB)
registry.register_all(conn)

AK_INC = 'akshare_em:stock_profit_sheet_by_report_em'
BS_INC = 'baostock:query_profit_data'


def add_raw_and_fact(code, period, announce, fetched, value, source_id='akshare_em:stock_profit_sheet_by_report_em',
                     provider='akshare_em', statement='income', run_id=None, rtype='年报', data_version=1):
    raw_row = {
        'REPORT_DATE': period, 'REPORT_TYPE': rtype, 'NOTICE_DATE': announce, 'UPDATE_DATE': announce or '2026-01-02',
        'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': value, 'OPERATE_INCOME': value, 'OPERATE_PROFIT': value / 10,
        'TOTAL_PROFIT': value / 10, 'NETPROFIT': value / 20, 'PARENT_NETPROFIT': value / 25,
        'SECURITY_CODE': code, 'SECURITY_NAME_ABBR': '测试股',
    }
    chash = store.content_hash(raw_row)
    srid = '%s|%s' % (period, announce or '')
    raw_id = store.raw_id_for(source_id, statement, code, period, srid, announce or '', chash)
    store.insert_raw_record(conn, {
        'raw_id': raw_id, 'source_id': source_id, 'provider_key': provider, 'dataset': statement,
        'code': code, 'period_key': period, 'source_record_id': srid, 'raw_version': announce or '',
        'content_hash': chash, 'raw_json': json.dumps(raw_row, ensure_ascii=False, sort_keys=True),
        'fetch_run_id': run_id, 'endpoint': 'x', 'http_status': 200, 'fetched_at': fetched,
        'announce_date': announce, 'announce_date_status': 'known' if announce else 'missing',
        'announce_date_source_attempted': 'NOTICE_DATE', 'quality_status': 'ok' if announce else 'partial',
        'normalize_version': normalize.NORMALIZE_VERSION,
    })
    meta = {'code': code, 'source_id': source_id, 'source_record_id': srid, 'provider_key': provider,
            'source_endpoint': 'x', 'source_version': None, 'fetch_run_id': run_id, 'raw_ref': raw_id,
            'raw_version': announce or '', 'data_version': data_version, 'fetched_at': fetched}
    fact = normalize.normalize_statement(statement, raw_row, meta)
    normalize.insert_financial_report(conn, fact)
    return raw_id, fact


# --- 1. schema 与只追加触发器 ---
tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
check('24 张表齐全', len(tables) == 24, str(len(tables)))
triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")]
check('只追加触发器 >=10', len(triggers) >= 10, str(len(triggers)))

raw1, fact1 = add_raw_and_fact('600001', '2023-12-31', '2024-04-30', '2026-01-10 09:00:00', 1000.0)
try:
    conn.execute('UPDATE raw_records SET raw_json=? WHERE raw_id=?', ('{}', raw1))
    check('raw_records 禁 UPDATE', False)
except sqlite3.DatabaseError as e:
    check('raw_records 禁 UPDATE', 'append-only' in str(e))
try:
    conn.execute('DELETE FROM raw_records WHERE raw_id=?', (raw1,))
    check('raw_records 禁 DELETE', False)
except sqlite3.DatabaseError as e:
    check('raw_records 禁 DELETE', 'append-only' in str(e))
try:
    conn.execute("UPDATE financial_reports SET items_json='{}' WHERE raw_ref=?", (raw1,))
    check('financial_reports 只追加', False)
except sqlite3.DatabaseError as e:
    check('financial_reports 只追加', 'append-only' in str(e))
conn.commit()

# --- 2. 注册唯一 + 抓取运行追加 + 幂等原文 ---
spec = {'source_id': AK_INC, 'provider_key': 'akshare_em', 'dataset': 'financial_reports:income', 'priority': 1}
store.register_source(conn, spec)
store.register_source(conn, spec)
n = conn.execute('SELECT COUNT(*) FROM source_registry WHERE source_id=?', (AK_INC,)).fetchone()[0]
check('source_registry 每源仅登记一次', n == 1, str(n))

run1, run2 = store.new_id('run'), store.new_id('run')
for rid in (run1, run2):
    store.insert_fetch_run(conn, {'run_id': rid, 'source_id': AK_INC, 'provider_key': 'akshare_em',
                                  'dataset': 'financial_reports:income', 'endpoint': 'x', 'fetched_at': store.now_iso(),
                                  'started_at': store.now_iso(), 'finished_at': store.now_iso(), 'row_count': 1})
runs = conn.execute('SELECT COUNT(*) FROM source_fetch_runs WHERE source_id=?', (AK_INC,)).fetchone()[0]
check('同一 source_id 多次抓取追加 run', runs == 2, str(runs))
raw_run_a, _ = add_raw_and_fact('600003', '2023-12-31', '2024-04-30', '2026-01-10 09:00:00', 1000.0, run_id=run1)
raw_run_b, _ = add_raw_and_fact('600003', '2023-12-31', '2024-04-30', '2026-01-11 09:00:00', 1000.0, run_id=run2)
cnt_raw = conn.execute("SELECT COUNT(*) FROM raw_records WHERE code='600003'").fetchone()[0]
cnt_fr = conn.execute("SELECT COUNT(*) FROM financial_reports WHERE code='600003'").fetchone()[0]
check('同内容重复抓取：raw/标准行幂等', raw_run_a == raw_run_b and cnt_raw == 1 and cnt_fr == 1, '%d/%d' % (cnt_raw, cnt_fr))
fr = conn.execute('SELECT fetch_run_id FROM financial_reports WHERE raw_ref=?', (raw_run_a,)).fetchone()
check('raw↔fetch_run 关联（首次产生批次）', fr['fetch_run_id'] == run1, str(fr['fetch_run_id']))

# --- 3. 双模式可见性（2024 公告 / 2026 采集与采用） ---
raw_a = raw1
adopt_id = store.new_id('adopt')
store.insert_adopted(conn, {
    'adopted_id': adopt_id, 'code': '600001', 'dataset': 'financial_reports:income', 'period_key': '2023-12-31',
    'as_of': '2026-01-12', 'adoption_rule_version': 'adopt-1.0', 'chosen_raw_ref': raw_a,
    'authority_ref': 'http://static.cninfo.com.cn/x.pdf', 'adoption_basis': 'authority', 'confidence': 1.0,
    'status': 'adopted', 'adopted_by': 'test', 'adopted_at': '2026-01-12 10:00:00', 'announce_date': '2024-04-30',
})
conn.commit()
pi_2025 = timegate.select(conn, 'financial_reports', '600001', '2025-06-30', 'public_information', '2023-12-31')
sk_2025 = timegate.select(conn, 'financial_reports', '600001', '2025-06-30', 'system_known', '2023-12-31')
pi_2026 = timegate.select(conn, 'financial_reports', '600001', '2026-06-30', 'public_information', '2023-12-31')
sk_2026 = timegate.select(conn, 'financial_reports', '600001', '2026-06-30', 'system_known', '2023-12-31')
pi_before = timegate.select(conn, 'financial_reports', '600001', '2024-04-29', 'public_information', '2023-12-31')
check('PI 2025-06-30 可见（2024 公告）', pi_2025['status'] == 'ok' and pi_2025['chosen']['announce_date'] == '2024-04-30')
check('SK 2025-06-30 不可见（2026 才采集/采用）',
      sk_2025['status'] == 'missing' and sk_2025['disclosure_status'] == '数据暂不可获取')
check('PI 2026-06-30 可见', pi_2026['status'] == 'ok')
check('SK 2026-06-30 可见（已采集且采用）', sk_2026['status'] == 'ok' and sk_2026['reason'] == 'adopted')
check('公告日前不可见', pi_before['status'] == 'missing' and pi_before['disclosure_status'] == '该期未披露')
check('缺省模式常量', timegate.DEFAULT_MODE == 'public_information')
try:
    timegate.validate_mode('foo')
    check('非法 mode 拒绝', False)
except ValueError:
    check('非法 mode 拒绝', True)

# announce_date IS NULL 在任何 as_of/模式均不可见
null_raw, _ = add_raw_and_fact('600001', '2024-06-30', None, '2026-02-01 09:00:00', 500.0, rtype='中报')
for as_of in ('2024-06-30', '2030-01-01'):
    for mode in timegate.MODES:
        sel = timegate.select(conn, 'financial_reports', '600001', as_of, mode, '2024-06-30')
        check('announce_date=NULL 不可见 %s/%s' % (mode, as_of), sel['status'] == 'missing' and sel['chosen'] is None)

# --- 4. 多源并存 + 冲突台账 + 采用决议 ---
raw_t, fact_t = add_raw_and_fact('600001', '2022-12-31', '2023-03-24', '2026-01-15 09:00:00', 2000.0,
                                 source_id=BS_INC, provider='baostock')
# 制造差异（同一 raw 已入库后不覆盖：用新的 period 测试）
raw_ak2, _ = add_raw_and_fact('600001', '2022-09-30', '2022-10-28', '2026-01-10 09:00:00', 3000.0, rtype='三季报')
raw_bs2, _ = add_raw_and_fact('600001', '2022-09-30', '2022-10-28', '2026-01-15 09:00:00', 3333.0,
                              source_id=BS_INC, provider='baostock', rtype='三季报')
conn.commit()
coexist = conn.execute("SELECT COUNT(*) FROM financial_reports WHERE code='600001' AND report_period='2022-09-30'").fetchone()[0]
check('多源同期记录并存（不覆盖）', coexist == 2, str(coexist))
cf = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'public_information', '2022-09-30')
check('多源核心字段不一致判 conflict', cf['status'] == 'conflict' and 'NETPROFIT' in cf['field_diffs']
      and len(cf['candidates']) == 2, json.dumps(cf['field_diffs']))
store.record_conflict(conn, {'code': '600001', 'dataset': 'financial_reports:income', 'period_key': '2022-09-30',
                             'raw_id_a': raw_ak2, 'raw_id_b': raw_bs2, 'provider_a': 'akshare_em',
                             'provider_b': 'baostock', 'field_diffs_json': json.dumps(cf['field_diffs']),
                             'conflict_type': 'value_differ'})
conn.commit()
conflicts = conn.execute("SELECT COUNT(*) FROM source_conflicts WHERE code='600001' AND period_key='2022-09-30'").fetchone()[0]
check('冲突写入 source_conflicts（保留双方）', conflicts == 1, str(conflicts))
sk_before_adopt = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'system_known', '2022-09-30')
check('SK 无采用指针 → missing（不回退优先级）',
      sk_before_adopt['status'] == 'missing' and sk_before_adopt['reason'] == 'no_adoption')
store.insert_adopted(conn, {
    'adopted_id': store.new_id('adopt'), 'code': '600001', 'dataset': 'financial_reports:income',
    'period_key': '2022-09-30', 'as_of': '2026-12-31', 'adoption_rule_version': 'adopt-1.0',
    'chosen_raw_ref': raw_ak2, 'candidate_raw_refs_json': json.dumps([raw_ak2, raw_bs2]),
    'adoption_basis': 'priority_rule', 'confidence': 0.9, 'status': 'adopted', 'adopted_by': 'test',
    'adopted_at': '2026-12-31 10:00:00', 'announce_date': '2022-10-28',
})
conn.commit()
pi_after = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'public_information', '2022-09-30')
sk_after = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'system_known', '2022-09-30')
check('采用指针决议选主（PI/SK 均 ok）', pi_after['status'] == 'ok' and sk_after['status'] == 'ok'
      and pi_after['chosen']['raw_ref'] == raw_ak2)

# --- 5. 快照与 input_hash：含 query_mode、补录不改旧哈希 ---
h_pi = timegate.input_hash('600001', '2025-06-30', 'public_information', {'statement': 'income'},
                           [raw_a], [adopt_id], 'v1', '1.0')
h_sk = timegate.input_hash('600001', '2025-06-30', 'system_known', {'statement': 'income'},
                           [raw_a], [adopt_id], 'v1', '1.0')
h_pi_reorder = timegate.input_hash('600001', '2025-06-30', 'public_information', {'statement': 'income'},
                                   [raw_a], [adopt_id], 'v1', '1.0')
check('input_hash 随 query_mode 不同', h_pi != h_sk)
check('input_hash 对 raw_id 顺序稳定', h_pi == h_pi_reorder)
conn.execute('INSERT INTO analysis_snapshots (snapshot_id, code, as_of, query_mode, input_hash, source_ids_json, '
             'adopted_ids_json, rule_version, coverage_rule_version, result_json, result_hash, created_at) '
             'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
             ('snap1', '600001', '2025-06-30', 'system_known', h_sk, '[]', json.dumps([adopt_id]), 'v1', '1.0',
              '{"conclusion":"missing"}', 'rh1', '2026-01-02 00:00:00'))
conn.commit()
# 补录新数据/新采用后，同一旧输入重算哈希不变
add_raw_and_fact('600001', '2025-03-31', '2025-04-30', '2026-12-31 09:00:00', 1500.0, rtype='一季报')
store.insert_adopted(conn, {
    'adopted_id': store.new_id('adopt'), 'code': '600001', 'dataset': 'financial_reports:income',
    'period_key': '2023-12-31', 'as_of': '2026-12-31', 'adoption_rule_version': 'adopt-1.0',
    'chosen_raw_ref': raw_a, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'test2', 'adopted_at': '2026-12-31 10:00:00', 'announce_date': '2024-04-30',
})
conn.commit()
h_sk_replay = timegate.input_hash('600001', '2025-06-30', 'system_known', {'statement': 'income'},
                                  [raw_a], [adopt_id], 'v1', '1.0')
saved = conn.execute("SELECT input_hash, result_hash FROM analysis_snapshots WHERE snapshot_id='snap1'").fetchone()
check('补录后重放旧快照哈希不变', h_sk_replay == h_sk == saved['input_hash'] and saved['result_hash'] == 'rh1')
sk_2025_again = timegate.select(conn, 'financial_reports', '600001', '2025-06-30', 'system_known', '2023-12-31')
check('补录不回溯改写 SK 历史可见性（仍为该期当时已采用）', sk_2025_again['status'] == 'missing')
try:
    conn.execute("UPDATE analysis_snapshots SET result_hash='x' WHERE snapshot_id='snap1'")
    check('analysis_snapshots 只追加', False)
except sqlite3.DatabaseError as e:
    check('analysis_snapshots 只追加', 'append-only' in str(e))
try:
    conn.execute('DELETE FROM adopted_records WHERE adopted_id=?', (adopt_id,))
    check('adopted_records 禁 DELETE', False)
except sqlite3.DatabaseError as e:
    check('adopted_records 禁 DELETE', 'append-only' in str(e))
conn.commit()

# --- 6. 标准化边界（缺失公告日/报告类型/重述标记/覆盖率） ---
row = {'REPORT_DATE': '2025-06-30 00:00:00', 'REPORT_TYPE': '中报', 'NOTICE_DATE': None, 'UPDATE_DATE': '2025-08-30',
       'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 10.0, 'OPERATE_INCOME': 10.0, 'OPERATE_PROFIT': 1.0,
       'TOTAL_PROFIT': 1.0, 'NETPROFIT': 0.8, 'PARENT_NETPROFIT': 0.7}
f = normalize.normalize_statement('income', row, {'code': '600002', 'source_id': AK_INC, 'source_record_id': 's',
                                                 'provider_key': 'akshare_em', 'raw_ref': 'r', 'data_version': 1})
check('NOTICE_DATE 缺失：不臆造公告日/标待核验',
      f['announce_date'] is None and f['announce_date_status'] == 'missing'
      and f['quality_status'] == 'partial' and f['disclosure_status'] == '待核验'
      and f['report_period'] == '2025-06-30' and f['report_type'] == 'H1')
check('UPDATE>NOTICE 标 is_restated', normalize.normalize_statement(
    'income', dict(row, NOTICE_DATE='2025-08-20'), {'code': '600002', 'source_id': AK_INC, 'source_record_id': 's',
                                                    'provider_key': 'akshare_em', 'raw_ref': 'r', 'data_version': 1})['is_restated'] == 1)
check('字段覆盖率按关键字段', normalize.field_coverage('income', row) == 1.0)


# --- 7. 指标公式表 / 缺失 / 分母零 / 覆盖率 / 行业分位 ---
def mk_sel(period, stmt, items, status='ok', announce='2025-03-27'):
    chosen = None
    if status in ('ok', 'conflict'):
        chosen = {'items_json': json.dumps(items, ensure_ascii=False),
                  'raw_ref': 'raw_%s_%s' % (period, stmt), 'source_id': 'akshare_em:x',
                  'provider_key': 'akshare_em', 'adopted_id': None, 'announce_date': announce}
    return {'period_key': period, 'group': {'statement_type': stmt}, 'status': status,
            'chosen': chosen, 'candidates': [chosen] if chosen else [], 'adopted': None,
            'field_diffs': {}, 'disclosure_status': None if status == 'ok' else '该期未披露',
            'reason': 'no_data' if status != 'ok' else ''}


def near(a, b, tol=1e-3):
    return a is not None and abs(a - b) <= tol


INC_25 = {'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 150.0,
          'NETPROFIT': 90.0, 'PARENT_NETPROFIT': 80.0}
INC_25Q3 = {'TOTAL_OPERATE_INCOME': 700.0, 'OPERATE_COST': 420.0, 'OPERATE_PROFIT': 100.0,
            'NETPROFIT': 60.0, 'PARENT_NETPROFIT': 55.0}
INC_24 = {'TOTAL_OPERATE_INCOME': 900.0, 'OPERATE_COST': 560.0, 'OPERATE_PROFIT': 140.0,
          'NETPROFIT': 75.0, 'PARENT_NETPROFIT': 70.0}
BAL_25 = {'TOTAL_ASSETS': 2000.0, 'TOTAL_CURRENT_ASSETS': 800.0, 'TOTAL_CURRENT_LIAB': 400.0,
          'INVENTORY': 200.0, 'TOTAL_LIABILITIES': 1000.0, 'TOTAL_PARENT_EQUITY': 900.0,
          'TOTAL_EQUITY': 1000.0, 'FIXED_ASSET': 500.0, 'ACCOUNTS_RECE': 250.0}
BAL_25Q3 = {'TOTAL_ASSETS': 1800.0, 'TOTAL_CURRENT_ASSETS': 700.0, 'TOTAL_CURRENT_LIAB': 350.0,
            'INVENTORY': 180.0, 'TOTAL_LIABILITIES': 900.0, 'TOTAL_PARENT_EQUITY': 850.0,
            'TOTAL_EQUITY': 950.0, 'FIXED_ASSET': 480.0, 'ACCOUNTS_RECE': 220.0}
BAL_24 = {'TOTAL_ASSETS': 1900.0, 'TOTAL_CURRENT_ASSETS': 760.0, 'TOTAL_CURRENT_LIAB': 380.0,
          'INVENTORY': 150.0, 'TOTAL_LIABILITIES': 1000.0, 'TOTAL_PARENT_EQUITY': 900.0,
          'TOTAL_EQUITY': 950.0, 'FIXED_ASSET': 470.0, 'ACCOUNTS_RECE': 200.0}
CF_25 = {'NETCASH_OPERATE': 120.0, 'CONSTRUCT_LONG_ASSET': 50.0, 'NETCASH_INVEST': -30.0,
         'NETCASH_FINANCE': -20.0, 'END_CCE': 300.0}
CF_24 = {'NETCASH_OPERATE': 100.0, 'CONSTRUCT_LONG_ASSET': 40.0, 'NETCASH_INVEST': -20.0,
         'NETCASH_FINANCE': -10.0, 'END_CCE': 250.0}
CF_25Q3 = dict(CF_25, NETCASH_OPERATE=70.0)
SELS = [
    mk_sel('2025-12-31', 'income', INC_25), mk_sel('2025-12-31', 'balance', BAL_25),
    mk_sel('2025-12-31', 'cashflow', CF_25),
    mk_sel('2025-09-30', 'income', INC_25Q3), mk_sel('2025-09-30', 'balance', BAL_25Q3),
    mk_sel('2025-09-30', 'cashflow', CF_25Q3),
    mk_sel('2024-12-31', 'income', INC_24), mk_sel('2024-12-31', 'balance', BAL_24),
    mk_sel('2024-12-31', 'cashflow', CF_24),
]
mres = metrics.compute(SELS)
mrecs = {r['metric_key']: r for recs in mres['groups'].values() for r in recs}
check('指标公式表 25 项 / 5 组 / 版本号', len(metrics.METRICS) == 25 and len(metrics.formula_table()) == 25
      and set(metrics.GROUPS) == set(mres['groups']) and mres['formula_version'] == '1.0')
formula_expect = {
    'gross_margin': 40.0, 'operating_margin': 15.0, 'net_margin': 9.0, 'parent_net_margin': 8.0,
    'roe': 9.1429, 'roa': 4.7368, 'debt_ratio': 50.0, 'current_ratio': 2.0, 'quick_ratio': 1.5,
    'equity_multiplier': 2.0, 'asset_turnover': 0.5263, 'inventory_turnover': 3.1579,
    'receivable_turnover': 4.2553, 'fixed_asset_turnover': 2.0408, 'ocf_to_net_profit': 1.3333,
    'ocf_to_revenue': 12.0, 'ocf_to_assets': 6.3158, 'free_cash_flow': 70.0,
    'revenue_yoy': 11.1111, 'parent_net_profit_yoy': 14.2857, 'net_profit_yoy': 20.0,
    'total_assets_yoy': 5.2632, 'ocf_yoy': 20.0, 'receivable_yoy': 25.0, 'inventory_yoy': 33.3333,
}
bad = {k: (mrecs[k]['value'], v) for k, v in formula_expect.items() if not near(mrecs[k]['value'], v)}
check('25 项指标公式数值全部正确', not bad and mres['summary']['ok'] == 25, str(bad))
check('5 年趋势序列与状态（仅 2 个年度期 → 历史覆盖不足）',
      len(mrecs['gross_margin']['trend_5y']['series']) == 2
      and mrecs['gross_margin']['trend_5y']['status'] == 'partial')
check('上期/同比定位正确', mrecs['gross_margin']['prev']['period'] == '2025-09-30'
      and mrecs['gross_margin']['yoy']['period'] == '2024-12-31'
      and near(mrecs['gross_margin']['yoy']['value'], 37.7778))
check('指标记录带脚本血缘输入', any(i['statement'] == 'income' and i['raw_ref'] for i in mrecs['roe']['inputs']))

# 分母为零：null + partial + 不适用，不填 0
SELS0 = [
    mk_sel('2025-12-31', 'income', {'TOTAL_OPERATE_INCOME': 0.0, 'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 0.0,
                                    'NETPROFIT': 0.0, 'PARENT_NETPROFIT': 0.0}),
    mk_sel('2025-12-31', 'balance', dict(BAL_25, TOTAL_CURRENT_LIAB=0.0)),
]
m0 = {r['metric_key']: r for recs in metrics.compute(SELS0)['groups'].values() for r in recs}
for k in ('gross_margin', 'net_margin', 'current_ratio'):
    r = m0[k]
    check('分母为零 %s：null/partial/不适用' % k,
          r['value'] is None and r['quality'] == 'partial' and '分母为零' in (r['missing_reason'] or '')
          and r['disclosure_status'] == '已披露数据' and r['applicable'] is False)

# 缺失科目：不填 0，标该期未披露；多源冲突标数据存在差异
SELS_MISS = [mk_sel('2025-12-31', 'income', {'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_PROFIT': 150.0,
                                             'NETPROFIT': 90.0, 'PARENT_NETPROFIT': 80.0})]
mm = {r['metric_key']: r for recs in metrics.compute(SELS_MISS)['groups'].values() for r in recs}
check('科目缺失 → null/missing/该期未披露',
      mm['gross_margin']['value'] is None and mm['gross_margin']['quality'] == 'missing'
      and mm['gross_margin']['disclosure_status'] == '该期未披露'
      and 'OPERATE_COST' in (mm['gross_margin']['missing_reason'] or ''))
check('同报表其他指标仍可计算', near(mm['net_margin']['value'], 9.0) and mm['net_margin']['quality'] == 'ok')
SELS_CF = [mk_sel('2025-12-31', 'income', INC_25, status='conflict')]
mc = {r['metric_key']: r for recs in metrics.compute(SELS_CF)['groups'].values() for r in recs}
check('输入冲突 → null/conflict/数据存在差异',
      mc['net_margin']['value'] is None and mc['net_margin']['quality'] == 'conflict'
      and mc['net_margin']['disclosure_status'] == '数据存在差异')
SELS_YOY_MISS = [mk_sel('2025-12-31', 'income', INC_25)]
my = {r['metric_key']: r for recs in metrics.compute(SELS_YOY_MISS)['groups'].values() for r in recs}
check('同比基期未采集 → null/partial/历史覆盖不足',
      my['revenue_yoy']['value'] is None and my['revenue_yoy']['quality'] == 'partial'
      and my['revenue_yoy']['disclosure_status'] == '历史覆盖不足'
      and '基期缺失' in (my['revenue_yoy']['missing_reason'] or ''))
mb = {r['metric_key']: r for recs in metrics.compute([mk_sel('2025-12-31', 'income', INC_25),
                                                       mk_sel('2025-12-31', 'balance', BAL_25)])['groups'].values()
      for r in recs}
check('均值基期缺失 → ROE partial/历史覆盖不足', mb['roe']['value'] is None
      and mb['roe']['quality'] == 'partial' and mb['roe']['disclosure_status'] == '历史覆盖不足')

# 行业分位（纯函数）：样本充足/不足/缺失
check('行业分位样本充足（中位秩）', metrics.percentile_rank(50.0, [10, 20, 30, 40, 50]) == (90.0, 5, '已披露数据'))
check('行业分位样本不足 → null/历史覆盖不足',
      metrics.percentile_rank(50.0, [10, 20, 30]) == (None, 3, '历史覆盖不足'))
check('行业分位值缺失 → null/数据暂不可获取',
      metrics.percentile_rank(None, [10, 20, 30, 40, 50])[0] is None)
check('单样本指标行业分位标历史覆盖不足', mrecs['gross_margin']['industry_percentile'] is None
      and mrecs['gross_margin']['industry_status'] == '历史覆盖不足'
      and mrecs['gross_margin']['industry_sample_size'] == 0)

# 覆盖率（§3.6 财务模块）：分母/分子/未核验/未到期/分母为零
db2 = os.path.join(TMP, 'cov.db')
c2 = store.init_db(db2)
registry.register_all(c2)
for period, stmt, ann in (('2024-12-31', 'income', '2025-03-27'), ('2025-03-31', 'income', None)):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报' if period.endswith('12-31') else '一季报',
           'NOTICE_DATE': ann, 'UPDATE_DATE': ann or '2026-01-02', 'CURRENCY': 'CNY',
           'TOTAL_OPERATE_INCOME': 100.0, 'OPERATE_INCOME': 100.0, 'OPERATE_PROFIT': 10.0,
           'TOTAL_PROFIT': 10.0, 'NETPROFIT': 8.0, 'PARENT_NETPROFIT': 7.0}
    chash = store.content_hash(raw)
    rid = store.raw_id_for(AK_INC, 'income', '600009', period, period, ann or '', chash)
    store.insert_raw_record(c2, {
        'raw_id': rid, 'source_id': AK_INC, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': '600009',
        'period_key': period, 'source_record_id': period, 'raw_version': ann or '', 'content_hash': chash,
        'raw_json': json.dumps(raw), 'fetched_at': '2026-01-01 09:00:00', 'announce_date': ann,
        'announce_date_status': 'known' if ann else 'missing', 'quality_status': 'ok' if ann else 'partial',
        'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(c2, normalize.normalize_statement('income', raw, {
        'code': '600009', 'source_id': AK_INC, 'source_record_id': period, 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': ann or '', 'data_version': 1, 'fetched_at': '2026-01-01 09:00:00'}))
c2.commit()
cov = coverage.financial_coverage(c2, '600009', '2025-06-30', 'public_information')
check('覆盖率分母/分子（6/26）', cov['numerator'] == 6 and cov['denominator'] == 26
      and near(cov['overall'], 0.2308), json.dumps({k: cov[k] for k in ('numerator', 'denominator', 'overall')}))
check('未核验既不计分子不计分母', cov['excluded_counts']['未核验'] == 6
      and cov['status_counts']['待核验'] == 6 and cov['excluded_counts']['未到期'] == 16)
check('覆盖率六类状态分布键齐全', set(cov['status_counts']) == set(coverage.STATUS_LABELS))
check('覆盖率排除项键齐全', set(cov['excluded_counts']) == set(coverage.EXCLUDED_LABELS))
cov_sk = coverage.financial_coverage(c2, '600009', '2025-06-30', 'system_known')
check('SK 覆盖率：未采集/未采用 → 0.0', cov_sk['numerator'] == 0 and near(cov_sk['overall'], 0.0))
c2.close()
db3 = os.path.join(TMP, 'empty.db')
c3 = store.init_db(db3)
cov0 = coverage.financial_coverage(c3, '600009', '2025-06-30', 'public_information')
check('无应披露项 → overall=None（不记 0%）', cov0['denominator'] == 0 and cov0['overall'] is None
      and 'N/A' in cov0['note'])
c3.close()
dc = coverage.build_data_coverage(conn, '600002', '2026-12-31', 'public_information', sels=[])
check('data_coverage 六模块分域结构', set(dc['by_module']) == {k for k, _ in coverage.MODULES}
      and dc['coverage_rule_version'] == '1.0' and 'financial' in dc['by_module'])

# --- 8. 风险规则引擎（可配置阈值） ---
cfg_default = risks.load_config()
ev = risks.evaluate(list(mrecs.values()), cfg_default, period='2025-12-31')
check('默认规则：命中应收账款增速快于营收 watch',
      ev['max_level'] == 'watch' and [f['rule_id'] for f in ev['findings']] == ['WC_RECEIVABLE_FASTER_THAN_REVENUE']
      and ev['findings'][0]['rule_version'] == cfg_default['rule_version']
      and ev['findings'][0]['calculation'], str([(f['rule_id'], f['level']) for f in ev['findings']]))
check('规则证据含输入与阈值', ev['findings'][0]['evidence']['value'] == 13.8889
      and ev['findings'][0]['evidence']['threshold'] == 10.0
      and ev['findings'][0]['announce_date'])
import copy
cfg_custom = copy.deepcopy(cfg_default)
cfg_custom['rule_version'] = 'test-2.0'
for rule in cfg_custom['rules']:
    if rule['rule_id'] == 'SOLV_HIGH_DEBT':
        rule['thresholds'] = [{'level': 'high', 'value': 40.0}]
ev2 = risks.evaluate(list(mrecs.values()), cfg_custom, period='2025-12-31')
solv = [f for f in ev2['findings'] if f['rule_id'] == 'SOLV_HIGH_DEBT']
check('可配置阈值生效（负债率 50 ≥ 40 → high）与规则版本回显',
      ev2['rule_version'] == 'test-2.0' and solv and solv[0]['level'] == 'high' and ev2['max_level'] == 'high')

mod = dict(mrecs)
mod['net_margin'] = dict(mod['net_margin'], value=-5.0)
mod['ocf_to_net_profit'] = dict(mod['ocf_to_net_profit'], value=0.3)
ev3 = risks.evaluate(list(mod.values()), cfg_default)
ids3 = [f['rule_id'] for f in ev3['findings']]
check('applies_when：亏损时不误报现金流覆盖不足', 'PROFIT_NEGATIVE' in ids3
      and 'CFO_WEAK_CONVERSION' not in ids3, str(ids3))
mod2 = dict(mrecs)
mod2['ocf_to_net_profit'] = dict(mod2['ocf_to_net_profit'], value=None, quality='partial',
                                 disclosure_status='历史覆盖不足')
ev4 = risks.evaluate(list(mod2.values()), cfg_default)
sk4 = {s['rule_id']: s for s in ev4['skipped_rules']}
check('指标缺失 → 规则进入 skipped 并带六类标签',
      'CFO_WEAK_CONVERSION' in sk4 and sk4['CFO_WEAK_CONVERSION']['disclosure_status'] == '历史覆盖不足')
check('缺失不当正常（不产生该规则命中）', all(f['rule_id'] != 'CFO_WEAK_CONVERSION' for f in ev4['findings']))



# --- 9. 行业分位扩充样本（同业横截面，同一时点闸门） ---
ind_db = os.path.join(TMP, 'ind.db')
ic = store.init_db(ind_db)
registry.register_all(ic)
MEMBERS = ['600100', '600101', '600102', '600103', '600104']
for i, cd in enumerate(MEMBERS):
    raw = {'REPORT_DATE': '2025-12-31', 'REPORT_TYPE': '年报', 'NOTICE_DATE': '2026-03-27',
           'UPDATE_DATE': '2026-03-27', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0,
           'OPERATE_COST': 600.0 + i * 50.0, 'OPERATE_PROFIT': 100.0, 'NETPROFIT': 100.0 - i * 20.0,
           'PARENT_NETPROFIT': (100.0 - i * 20.0) * 0.9, 'SECURITY_NAME_ABBR': '样本%d' % i}
    chash = store.content_hash(raw)
    rid = store.raw_id_for(AK_INC, 'income', cd, '2025-12-31', '2025-12-31', '2026-03-27', chash)
    store.insert_raw_record(ic, {
        'raw_id': rid, 'source_id': AK_INC, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': cd,
        'period_key': '2025-12-31', 'source_record_id': '2025-12-31', 'raw_version': '2026-03-27',
        'content_hash': chash, 'raw_json': json.dumps(raw, ensure_ascii=False), 'fetched_at': '2026-12-01 09:00:00',
        'announce_date': '2026-03-27', 'announce_date_status': 'known', 'quality_status': 'ok',
        'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(ic, normalize.normalize_statement('income', raw, {
        'code': cd, 'source_id': AK_INC, 'source_record_id': '2025-12-31', 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': '2026-03-27', 'data_version': 1, 'fetched_at': '2026-12-01 09:00:00'}))
ic.commit()
ind_cfg = {'groups': [{'industry_code': 'test_ind', 'industry_name': '测试行业', 'codes': MEMBERS, 'source': 'test'}]}
sels_t = timegate.select_many(ic, 'financial_reports', '600100', '2026-12-31', 'public_information')
ind_res = metrics.compute(sels_t)
industry.attach_industry(ic, '600100', ind_res, '2026-12-31', 'public_information', cfg=ind_cfg)
irecs = {r['metric_key']: r for recs in ind_res['groups'].values() for r in recs}
check('行业分位：5 家样本横截面计算（net_margin 90 分位）',
      irecs['net_margin']['industry_percentile'] == 90.0 and irecs['net_margin']['industry_sample_size'] == 5
      and irecs['net_margin']['industry_status'] == '已披露数据'
      and irecs['net_margin']['industry_median'] == 6.0 and irecs['net_margin']['industry_mean'] == 6.0,
      json.dumps({k: irecs['net_margin'][k] for k in ('industry_percentile', 'industry_sample_size', 'industry_median')}))
check('行业分位：gross_margin 同步计算（中位 30 / 均值 30）',
      irecs['gross_margin']['industry_percentile'] == 90.0
      and irecs['gross_margin']['industry_median'] == 30.0 and irecs['gross_margin']['industry_mean'] == 30.0)
check('行业信息与汇总计数回填', ind_res['industry']['industry_code'] == 'test_ind'
      and ind_res['industry']['universe_size'] == 5 and ind_res['industry']['status'] == '已披露数据'
      and ind_res['summary']['industry_available'] >= 2)
small_cfg = {'groups': [{'industry_code': 'test_ind', 'industry_name': '测试行业', 'codes': MEMBERS[:3]}]}
sels_t2 = timegate.select_many(ic, 'financial_reports', '600100', '2026-12-31', 'public_information')
res_small = metrics.compute(sels_t2)
industry.attach_industry(ic, '600100', res_small, '2026-12-31', 'public_information', cfg=small_cfg)
rs = {r['metric_key']: r for recs in res_small['groups'].values() for r in recs}
check('行业样本不足 3<5 → null/历史覆盖不足',
      rs['net_margin']['industry_percentile'] is None and rs['net_margin']['industry_sample_size'] == 3
      and rs['net_margin']['industry_status'] == '历史覆盖不足')
sels_t3 = timegate.select_many(ic, 'financial_reports', '600100', '2026-12-31', 'public_information')
res_unreg = metrics.compute(sels_t3)
industry.attach_industry(ic, '699999', res_unreg, '2026-12-31', 'public_information', cfg=ind_cfg)
ru = {r['metric_key']: r for recs in res_unreg['groups'].values() for r in recs}
check('未登记行业样本池 → 不计算分位并说明',
      res_unreg['industry']['industry_code'] is None and ru['net_margin']['industry_percentile'] is None
      and '未登记' in ru['net_margin']['industry_note'])
# 同业某期未公告（announce_date > as_of）→ 不进入该期横截面样本
sels_t4 = timegate.select_many(ic, 'financial_reports', '600100', '2026-03-26', 'public_information')
res_before = metrics.compute(sels_t4)
check('公告日前目标公司不得计算（横截面不外推）', res_before['period'] is None)
ic.close()

shutil.rmtree(TMP, ignore_errors=True)
print('\n单元测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
