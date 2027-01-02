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
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fundamentals import collect, coverage, industry, metrics, normalize, risks, snapshot, store, timegate  # noqa: E402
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
_ORIG_FUND_DB_PATH = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = DB
assert (os.path.abspath(store.db_path()) == os.path.abspath(DB)
        and os.path.commonpath([os.path.abspath(TMP), os.path.abspath(store.db_path())]) == os.path.abspath(TMP)), \
    'P0-1 unit test db_path must stay in TMP: %s' % store.db_path()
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
check('priority_rule 采用不掩盖多源数值冲突（PI/SK 均 conflict）',
      pi_after['status'] == 'conflict' and sk_after['status'] == 'conflict'
      and 'NETPROFIT' in pi_after['field_diffs'] and pi_after['chosen']['raw_ref'] == raw_ak2)
store.insert_adopted(conn, {
    'adopted_id': store.new_id('adopt'), 'code': '600001', 'dataset': 'financial_reports:income',
    'period_key': '2022-09-30', 'as_of': '2026-12-31', 'adoption_rule_version': 'adopt-1.1',
    'chosen_raw_ref': raw_ak2, 'candidate_raw_refs_json': json.dumps([raw_ak2, raw_bs2]),
    'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted', 'adopted_by': 'manual:test',
    'adopted_at': '2026-12-31 11:00:00', 'announce_date': '2022-10-28',
})
conn.commit()
pi_auth = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'public_information', '2022-09-30')
check('authority 采用（科目级核对通过）可决议冲突', pi_auth['status'] == 'ok'
      and pi_auth['reason'] == 'adopted' and pi_auth['chosen']['raw_ref'] == raw_ak2)
# 后续追加的 conflict 采用可撤销旧采用；晚于 as_of 不可见
store.insert_adopted(conn, {
    'adopted_id': store.new_id('adopt'), 'code': '600001', 'dataset': 'financial_reports:income',
    'period_key': '2022-12-31', 'as_of': '2026-12-31', 'adoption_rule_version': 'adopt-1.1',
    'chosen_raw_ref': raw_t, 'adoption_basis': 'priority_rule', 'confidence': 0.5, 'status': 'conflict',
    'adopted_by': 'test', 'adopted_at': '2026-12-31 12:00:00', 'announce_date': '2023-03-24',
})
conn.commit()
revoked = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'system_known', '2022-12-31')
check('后续 conflict 采用撤销旧采用', revoked['status'] == 'conflict' and revoked['reason'] == 'adoption_conflict')
# 同源重述版本排序：同优先级取 data_version/更新日最新
raw_r1, _ = add_raw_and_fact('600001', '2021-12-31', '2022-03-25', '2026-01-10 09:00:00', 100.0, rtype='年报')
raw_r2, _ = add_raw_and_fact('600001', '2021-12-31', '2022-03-25', '2026-01-10 09:00:00', 200.0, rtype='年报', data_version=2)
conn.commit()
rest = timegate.select(conn, 'financial_reports', '600001', '2026-12-31', 'public_information', '2021-12-31')
check('同源内容变化取最新 data_version', rest['status'] == 'ok' and rest['chosen']['data_version'] == 2
      and rest['chosen']['raw_ref'] == raw_r2)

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
      and set(metrics.GROUPS) == set(mres['groups']) and mres['formula_version'] == '1.1')
formula_expect = {
    'gross_margin': 40.0, 'operating_margin': 15.0, 'net_margin': 9.0, 'parent_net_margin': 8.0,
    'roe': 8.8889, 'roa': 4.6154, 'debt_ratio': 50.0, 'current_ratio': 2.0, 'quick_ratio': 1.5,
    'equity_multiplier': 2.0, 'asset_turnover': 0.5128, 'inventory_turnover': 3.4286,
    'receivable_turnover': 4.4444, 'fixed_asset_turnover': 2.0619, 'ocf_to_net_profit': 1.3333,
    'ocf_to_revenue': 12.0, 'ocf_to_assets': 6.1538, 'free_cash_flow': 70.0,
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
    if ann:
        store.insert_adopted(c2, {
            'adopted_id': store.new_id('adopt'), 'code': '600009', 'dataset': 'financial_reports:income',
            'period_key': period, 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-manual-1.0',
            'chosen_raw_ref': rid, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
            'adopted_by': 'test', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': ann})
c2.commit()
cov = coverage.financial_coverage(c2, '600009', '2025-06-30', 'public_information')
check('覆盖率固定 5 年窗口/已核验分子（6/314）', cov['numerator'] == 6 and cov['denominator'] == 314
      and cov['due_periods'] == 1 and cov['window_start'] == '2020-06-30'
      and near(cov['overall'], 0.0191), json.dumps({k: cov[k] for k in ('numerator', 'denominator', 'overall', 'due_periods')}))
check('未核验不计入分子并标待核验', cov['unverified'] == 0 and cov['excluded_counts']['未核验'] == 6
      and cov['status_counts']['待核验'] == 6 and cov['excluded_counts']['未到期'] == 16
      and cov['status_counts']['已披露数据'] == 6)
cov_noadopt = coverage.financial_coverage(c2, '600009', '2025-06-30', 'system_known')
check('SK 已披露未采用不计分子', cov_noadopt['numerator'] == 0 and cov_noadopt['overall'] == 0.0
      and cov_noadopt['disclosed'] == 0)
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
      and dc['coverage_rule_version'] == '1.2' and 'financial' in dc['by_module'])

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
MEMBERS = ['600100', '600101', '600102', '600103', '600104', '600105']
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
check('行业分位：不含目标公司 5 家同业（net_margin 100 分位）',
      irecs['net_margin']['industry_percentile'] == 100.0 and irecs['net_margin']['industry_sample_size'] == 5
      and irecs['net_margin']['industry_status'] == '已披露数据'
      and irecs['net_margin']['industry_median'] == 4.0 and irecs['net_margin']['industry_mean'] == 4.0,
      json.dumps({k: irecs['net_margin'][k] for k in ('industry_percentile', 'industry_sample_size', 'industry_median')}))
check('行业分位：gross_margin 同步计算（中位 25 / 均值 25）',
      irecs['gross_margin']['industry_percentile'] == 100.0
      and irecs['gross_margin']['industry_median'] == 25.0 and irecs['gross_margin']['industry_mean'] == 25.0)
check('行业信息与汇总计数回填', ind_res['industry']['industry_code'] == 'test_ind'
      and ind_res['industry']['universe_size'] == 5 and ind_res['industry']['status'] == '已披露数据'
      and ind_res['summary']['industry_available'] >= 2)
check('自由现金流绝对额不计算行业分位', irecs['free_cash_flow']['industry_percentile'] is None
      and irecs['free_cash_flow']['industry_status'] == '不适用')
small_cfg = {'groups': [{'industry_code': 'test_ind', 'industry_name': '测试行业', 'codes': MEMBERS[:3]}]}
sels_t2 = timegate.select_many(ic, 'financial_reports', '600100', '2026-12-31', 'public_information')
res_small = metrics.compute(sels_t2)
industry.attach_industry(ic, '600100', res_small, '2026-12-31', 'public_information', cfg=small_cfg)
rs = {r['metric_key']: r for recs in res_small['groups'].values() for r in recs}
check('行业样本不足 2<5（不含目标公司）→ null/历史覆盖不足',
      rs['net_margin']['industry_percentile'] is None and rs['net_margin']['industry_sample_size'] == 2
      and rs['net_margin']['industry_status'] == '历史覆盖不足')
ind_old = {'groups': [dict(ind_cfg['groups'][0], valid_from='2027-01-01')]}
sels_t5 = timegate.select_many(ic, 'financial_reports', '600100', '2026-12-31', 'public_information')
res_old = metrics.compute(sels_t5)
industry.attach_industry(ic, '600100', res_old, '2026-12-31', 'public_information', cfg=ind_old)
ro = {r['metric_key']: r for recs in res_old['groups'].values() for r in recs}
check('样本池 valid_from 晚于 as_of → partial + 事后选样警告',
      res_old['industry']['status'] == 'partial' and '事后选定' in res_old['industry'].get('warning', '')
      and '事后选定' in ro['net_margin']['industry_note']
      and ro['net_margin']['industry_percentile'] == 100.0)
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

# --- 10. 只追加：INSERT OR REPLACE 不可篡改；全部规则跳过 max_level=None ---
try:
    conn.execute("INSERT OR REPLACE INTO raw_records (raw_id, source_id, provider_key, dataset, code, period_key, "
                 "content_hash, raw_json, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (raw1, AK_INC, 'akshare_em', 'income', '600001', '2023-12-31', 'x', 'TAMPERED', '2026-01-01'))
    tampered = conn.execute('SELECT raw_json FROM raw_records WHERE raw_id=?', (raw1,)).fetchone()['raw_json']
    check('INSERT OR REPLACE 不可篡改 raw_records', 'TAMPERED' not in tampered, tampered[:30])
except sqlite3.DatabaseError as e:
    check('INSERT OR REPLACE 被只追加保护拒绝', True, str(e)[:40])
trg_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
trg_cov = {r[1] for r in conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND name LIKE '%no_update'")}
check('只追加 UPDATE 触发器覆盖全部非可变表', trg_cov == trg_tables - set(store.MUTABLE_TABLES),
      str(sorted(trg_tables - set(store.MUTABLE_TABLES) - trg_cov)))
ev_none = risks.evaluate([], cfg_default)
check('全部规则跳过 → max_level=None（不当 normal）', ev_none['max_level'] is None and ev_none['evaluated_rules'] == 0)
mod3 = dict(mrecs)
mod3['ocf_to_net_profit'] = dict(mod3['ocf_to_net_profit'], value=0.3)
mod3['ocf_to_revenue'] = dict(mod3['ocf_to_revenue'], value=-5.0)
mod3['net_margin'] = dict(mod3['net_margin'], value=5.0)
ev5 = risks.evaluate(list(mod3.values()), cfg_default)
ids5 = [f['rule_id'] for f in ev5['findings']]
check('经营现金流为负且盈利：仅 CFO_NEGATIVE，不重复计分', 'CFO_NEGATIVE' in ids5 and 'CFO_WEAK_CONVERSION' not in ids5,
      str(ids5))
SELS_NEG = [mk_sel('2025-12-31', 'income', dict(INC_25, PARENT_NETPROFIT=-100.0, NETPROFIT=-100.0)),
            mk_sel('2025-12-31', 'balance', dict(BAL_25, TOTAL_PARENT_EQUITY=-200.0)),
            mk_sel('2024-12-31', 'balance', dict(BAL_24, TOTAL_PARENT_EQUITY=-300.0)),
            mk_sel('2025-12-31', 'cashflow', CF_25)]
mneg = {r['metric_key']: r for recs in metrics.compute(SELS_NEG)['groups'].values() for r in recs}
check('负权益 ROE / 净利润≤0 现金流比 → null 不适用',
      mneg['roe']['value'] is None and mneg['roe']['quality'] == 'partial'
      and '≤0' in (mneg['roe']['missing_reason'] or '')
      and mneg['ocf_to_net_profit']['value'] is None
      and '≤0' in (mneg['ocf_to_net_profit']['missing_reason'] or ''))

# --- 11. 采集链路：公告标题匹配 / 公告日核对采用 / 抓取失败留痕 ---
ann_rows = [
    {'category': 'FY', 'announcement_id': 'a1', 'title': '关于2022年年度报告的补充公告', 'announce_date': '2023-05-01'},
    {'category': 'FY', 'announcement_id': 'a2', 'title': '关于2022年年度报告问询函的回复公告', 'announce_date': '2023-06-01'},
    {'category': 'FY', 'announcement_id': 'a3', 'title': '2022年年度报告（修订版）', 'announce_date': '2023-07-01'},
    {'category': 'FY', 'announcement_id': 'a4', 'title': '2022 年年度报告（全文）', 'announce_date': '2023-03-24'},
]
check('公告标题匹配：去空白 + 锚定正文，排除补充/问询/修订',
      collect.match_announcement('2022-12-31', ann_rows)['announcement_id'] == 'a4')

col_db = os.path.join(TMP, 'collect.db')
k = store.init_db(col_db)
registry.register_all(k)


def add_ak(code, period, announce, npf):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报', 'NOTICE_DATE': announce, 'UPDATE_DATE': announce,
           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_INCOME': 1000.0, 'OPERATE_PROFIT': 100.0,
           'TOTAL_PROFIT': 100.0, 'NETPROFIT': npf, 'PARENT_NETPROFIT': npf * 0.8}
    chash = store.content_hash(raw)
    srid = '%s|%s' % (period, announce)
    rid = store.raw_id_for(AK_INC, 'income', code, period, srid, announce, chash)
    store.insert_raw_record(k, {
        'raw_id': rid, 'source_id': AK_INC, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': announce, 'content_hash': chash,
        'raw_json': json.dumps(raw), 'fetched_at': '2026-01-01 09:00:00', 'announce_date': announce,
        'announce_date_status': 'known', 'quality_status': 'ok', 'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(k, normalize.normalize_statement('income', raw, {
        'code': code, 'source_id': AK_INC, 'source_record_id': srid, 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': announce, 'data_version': 1, 'fetched_at': '2026-01-01 09:00:00'}))
    return rid


r_ak = add_ak('601808', '2022-12-31', '2023-03-24', 50.0)
def add_bs(code, period, announce, npf):
    raw = {'statDate': period, 'pubDate': announce, 'netProfit': npf}
    chash = store.content_hash(raw)
    sid = 'baostock:query_profit_data'
    rid = store.raw_id_for(sid, 'income', code, period, '', announce, chash)
    store.insert_raw_record(k, {
        'raw_id': rid, 'source_id': sid, 'provider_key': 'baostock', 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': '', 'source_record_id_basis': 'derived', 'raw_version': announce,
        'content_hash': chash, 'raw_json': json.dumps(raw), 'fetched_at': '2026-01-01 09:00:00',
        'announce_date': announce, 'announce_date_status': 'known', 'quality_status': 'ok',
        'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(k, normalize.normalize_baostock_profit(raw, {
        'code': code, 'source_id': sid, 'source_record_id': '', 'provider_key': 'baostock', 'raw_ref': rid,
        'raw_version': announce, 'data_version': 1, 'fetched_at': '2026-01-01 09:00:00'}))
    return rid


r_bs = add_bs('601808', '2022-12-31', '2023-03-24', 55.0)
store.record_conflict(k, {'code': '601808', 'dataset': 'financial_reports:income', 'period_key': '2022-12-31',
                          'raw_id_a': r_ak, 'raw_id_b': r_bs, 'provider_a': 'akshare_em', 'provider_b': 'baostock',
                          'field_diffs_json': json.dumps({'NETPROFIT': [50.0, 55.0]}), 'conflict_type': 'value_differ'})
k.commit()


class _Batch:
    def __init__(self, rows):
        self.rows = rows
        self.endpoint = 'https://cninfo'
        self.params = {'start': '2022-01-01'}
        self.http_status = 200


orig_fetch_ann = collect.cninfo.fetch_periodic_announcements
collect.cninfo.fetch_periodic_announcements = lambda code, start, end: _Batch([
    {'category': 'FY', 'announcement_id': 'ann2022', 'title': '2022年年度报告',
     'announce_date': '2023-03-24', 'url': 'https://static.cninfo.com.cn/ann2022.pdf'}])
try:
    vres = collect.verify_with_cninfo(k, '601808', ['2022-12-31'], {('income', '2022-12-31'): r_ak})
finally:
    collect.cninfo.fetch_periodic_announcements = orig_fetch_ann
k.commit()
ad = k.execute("SELECT * FROM adopted_records WHERE code='601808' AND dataset='financial_reports:income' "
               "AND period_key='2022-12-31'").fetchone()
cands = json.loads(ad['candidate_raw_refs_json'])
check('P0-1 存在未决数值冲突：采用记 conflict、依据 priority_rule、置信度<1、候选列双方、保留 authority_ref',
      vres['conflicts'] == 1 and vres['adopted'] == 0 and ad['status'] == 'conflict'
      and ad['adoption_basis'] == 'priority_rule' and ad['confidence'] < 1.0
      and ad['authority_ref'] == 'https://static.cninfo.com.cn/ann2022.pdf'
      and set(cands) == {r_ak, r_bs}, str(dict(ad))[:120])
# 无冲突期：仅公告日核对通过 → priority_rule + 置信度 0.9（不是 authority/1.0）
r_ok = add_ak('601809', '2023-12-31', '2024-03-27', 80.0)
k.commit()
collect.cninfo.fetch_periodic_announcements = lambda code, start, end: _Batch([
    {'category': 'FY', 'announcement_id': 'ann2023', 'title': '2023年年度报告',
     'announce_date': '2024-03-27', 'url': 'https://static.cninfo.com.cn/ann2023.pdf'}])
try:
    vres2 = collect.verify_with_cninfo(k, '601809', ['2023-12-31'], {('income', '2023-12-31'): r_ok})
finally:
    collect.cninfo.fetch_periodic_announcements = orig_fetch_ann
k.commit()
ad2 = k.execute("SELECT * FROM adopted_records WHERE code='601809' AND dataset='financial_reports:income' "
                "AND period_key='2023-12-31'").fetchone()
check('P0-1 仅公告日核对通过：priority_rule / confidence 0.9 / status adopted / 保留 authority_ref',
      vres2['adopted'] == 1 and vres2['conflicts'] == 0 and ad2['status'] == 'adopted'
      and ad2['adoption_basis'] == 'priority_rule' and abs(ad2['confidence'] - 0.9) < 1e-9
      and ad2['authority_ref'] == 'https://static.cninfo.com.cn/ann2023.pdf')
k.close()

# 抓取异常写 error run 后抛出
orig_fetch_stmt = collect.akshare_em.fetch_statement


def boom_fetch(statement, code):
    raise RuntimeError('simulated timeout')


collect.akshare_em.fetch_statement = boom_fetch
try:
    raised = False
    try:
        collect.run('601808', db_path=col_db)
    except RuntimeError:
        raised = True
finally:
    collect.akshare_em.fetch_statement = orig_fetch_stmt
k2 = store.connect(col_db, readonly=True)
fr_rows = k2.execute("SELECT quality_status, error FROM source_fetch_runs WHERE quality_status='error'").fetchall()
k2.close()
check('抓取异常：source_fetch_runs 留 error 行后抛出', raised and len(fr_rows) == 1
      and 'simulated timeout' in fr_rows[0]['error'])
try:
    collect.run('920001', db_path=col_db)
    check('北交所代码显式拒绝', False)
except ValueError as e:
    check('北交所代码显式拒绝', '北交所' in str(e))

# --- 12. 阶段四：股东深度分析（标准化 / 采集 / 闸门分组） ---
check('holder_key：空白无关、按 kind 区分、稳定',
      normalize.holder_key('name', ' 张三 ') == normalize.holder_key('name', '张三')
      and normalize.holder_key('name', '张三') != normalize.holder_key('inst', '张三')
      and normalize.holder_key('name', '张三').startswith('name_'))

sh_db = os.path.join(TMP, 'sh.db')
sc = store.init_db(sh_db)
registry.register_all(sc)
normalize.upsert_company(sc, '601808', '中海油服', 'SSE', 'A')
from fundamentals.sources.base import RawBatch  # noqa: E402


def _mb(src, ds, ep, rows, params=None):
    return RawBatch(source_id=src, dataset=ds, endpoint=ep, rows=rows, params=params or {})


_orig_fetchers = {k: getattr(collect.akshare_em, k) for k in (
    'fetch_shareholder_counts', 'fetch_top_holders', 'fetch_institution_holdings',
    'fetch_holder_transactions', 'fetch_pledges', 'fetch_unlocks')}
_orig_announce_of = collect._announce_of
try:
    collect.akshare_em.fetch_shareholder_counts = lambda code: _mb(
        'akshare_em:stock_zh_a_gdhs_detail_em', 'shareholder_counts', 'stock_zh_a_gdhs_detail_em', [
            {'股东户数统计截止日': '2025-09-30', '股东户数-本次': 81065, '户均持股市值': 1000.0,
             '户均持股数量': 58856.0, '总股本': 4771592000, '股本变动原因': None, '股东户数公告日期': '2025-10-24'},
            {'股东户数统计截止日': '2025-06-30', '股东户数-本次': 80000, '户均持股市值': 900.0,
             '户均持股数量': 59644.0, '总股本': 4771592000, '股本变动原因': '定增', '股东户数公告日期': '2025-08-22'},
            {'股东户数统计截止日': '2025-03-31', '股东户数-本次': 79000, '股东户数公告日期': None}],
        {'symbol': '601808'})
    collect.akshare_em.fetch_top_holders = lambda code, period: _mb(
        'akshare_em:stock_gdfx_top_10_em', 'shareholder_holdings', 'stock_gdfx_top_10_em', [
            {'名次': 1, '股东名称': '中国海洋石油集团有限公司', '持股数': 2426857300.0,
             '占总股本持股比例': 50.86, '增减': '不变', '变动比率': None},
            {'名次': 2, '股东名称': '香港中央结算(代理人)有限公司', '持股数': 1793304948.0,
             '占总股本持股比例': 37.58, '增减': 60000, '变动比率': 0.0033}],
        {'symbol': 'SH601808', 'date': period})
    collect.akshare_em.fetch_institution_holdings = lambda code, quarter: _mb(
        'akshare_em:stock_institute_hold_detail', 'institutional_holdings', 'stock_institute_hold_detail', [
            {'持股机构类型': '基金', '持股机构代码': '161706', '持股机构简称': '招商优质成长',
             '持股机构全称': '招商优质成长混合(LOF)A', '持股数': 1307.7376, '持股比例': 0.27}],
        {'symbol': '601808', 'quarter': quarter})
    collect.akshare_em.fetch_holder_transactions = lambda code: _mb(
        'akshare_em:stock_share_hold_change_sse', 'shareholder_transactions', 'stock_share_hold_change_sse', [
            {'姓名': '李飞龙', '职务': '董事', '货币种类': '港币', '变动数': -10000, '变动平均价格': 15.2,
             '变动日期': '2014-11-06', '填报日期': '2014-11-13'}], {'symbol': '601808'})
    collect.akshare_em.fetch_pledges = lambda code, stat_date: _mb(
        'akshare_em:stock_gpzy_pledge_ratio_em', 'equity_pledges', 'stock_gpzy_pledge_ratio_em',
        [{'股票代码': '601808', '交易日期': stat_date, '质押比例': 1.23, '质押股数': 3300.5,
          '限售股质押数': 0, '无限售股质押数': 3300.5}], {'date': stat_date, 'code': code})
    collect.akshare_em.fetch_unlocks = lambda code: _mb(
        'akshare_em:stock_restricted_release_queue_em', 'share_unlocks', 'stock_restricted_release_queue_em', [
            {'解禁时间': '2014-04-14', '解禁数量': 50000000.0, '实际解禁数量': 50000000.0,
             '占总市值比例': 0.010479, '占流通市值比例': 0.016889, '限售股类型': '首发原股东限售股份'}],
        {'symbol': '601808'})
    collect._announce_of = lambda conn, code, period: '2025-10-24' if period == '2025-09-30' else '2025-08-22'
    sh_res = collect.collect_shareholders(sc, '601808', ['2025-09-30', '2025-06-30'])
finally:
    for k, v in _orig_fetchers.items():
        setattr(collect.akshare_em, k, v)
    collect._announce_of = _orig_announce_of
sc.commit()
check('阶段四采集：户数/十大/机构/变动/质押/解禁均入库',
      sh_res['shareholder_counts'] == {'rows': 3, 'raw': 3} and sh_res['top_holders']['rows'] == 4
      and sh_res['institution_holdings']['rows'] == 2 and sh_res['holder_transactions']['rows'] == 1
      and sh_res['pledges']['rows'] == 1 and sh_res['unlocks']['rows'] == 1,
      json.dumps(sh_res, ensure_ascii=False))
c_units = sc.execute("SELECT pledge_shares FROM equity_pledges WHERE code='601808'").fetchone()
i_units = sc.execute("SELECT shares, inst_type FROM institutional_holdings WHERE code='601808' LIMIT 1").fetchone()
check('单位换算：质押/机构持股 万股→股', abs(c_units['pledge_shares'] - 33005000.0) < 1e-6
      and abs(i_units['shares'] - 13077376.0) < 1e-2 and i_units['inst_type'] == '基金')
tx = sc.execute("SELECT event_type, plan_status, shares, announce_date FROM shareholder_transactions "
                "WHERE code='601808'").fetchone()
check('增减持标准化：负变动→减持/已完成/公告日保留', tx['event_type'] == '减持'
      and tx['plan_status'] == 'completed' and tx['shares'] == 10000 and tx['announce_date'] == '2014-11-13')
un = sc.execute("SELECT announce_date, actual_unlock_shares FROM share_unlocks WHERE code='601808'").fetchone()
check('解禁：数据源无公告日→announce_date 为 NULL（不顶替）', un['announce_date'] is None
      and un['actual_unlock_shares'] == 50000000.0)
pl_rows = timegate.select_many(sc, 'shareholder_holdings', '601808', '2026-12-31', 'public_information')
check('闸门分组：十大股东按 (report_period, holder_id) 分组不折叠',
      len(pl_rows) == 4 and all(x['status'] == 'ok' for x in pl_rows)
      and {x['period_key'] for x in pl_rows} == {'2025-09-30', '2025-06-30'}
      and len({x['group']['holder_id'] for x in pl_rows}) == 2)
cnt_sel = {x['period_key']: x for x in timegate.select_many(
    sc, 'shareholder_counts', '601808', '2026-12-31', 'public_information')}
check('闸门：股东户数按公告日可见（缺公告期不可见）', set(cnt_sel) == {'2025-09-30', '2025-06-30'}
      and cnt_sel['2025-09-30']['status'] == 'ok' and cnt_sel['2025-09-30']['chosen']['holder_count'] == 81065)
cnt_early = timegate.select_many(sc, 'shareholder_counts', '601808', '2025-10-01', 'public_information')
check('闸门：股东户数公告前不可见（2025-10-01 仅 2025-06-30 可见，2025-09-30 标该期未披露）',
      [x['period_key'] for x in cnt_early if x['status'] == 'ok'] == ['2025-06-30']
      and any(x['period_key'] == '2025-09-30' and x['status'] == 'missing'
              and x.get('disclosure_status') == '该期未披露' for x in cnt_early))
sk_now = timegate.select_many(sc, 'shareholder_counts', '601808', '2030-01-01', 'system_known')
sk_old = timegate.select_many(sc, 'shareholder_counts', '601808', '2025-10-01', 'system_known')
check('闸门：SK 需当时采用（今日 ok，历史 adopted_at 之后才可见）',
      all(x['status'] == 'ok' for x in sk_now) and len(sk_now) == 2
      and all(x['status'] == 'missing' for x in sk_old))
check('闸门：解禁无公告日不进可见决议', timegate.select_many(
    sc, 'share_unlocks', '601808', '2026-12-31', 'public_information') == [])
inst_row = sc.execute("SELECT announce_date, announce_date_status, quality_status FROM institutional_holdings "
                      "WHERE code='601808' LIMIT 1").fetchone()
check('P1-1 机构持股无机构自身披露日 → announce_date NULL/待核验',
      inst_row['announce_date'] is None and inst_row['announce_date_status'] == 'missing'
      and inst_row['quality_status'] == 'partial')
normalize.insert_fact(sc, 'equity_pledges', {
    'code': '601808', 'holder_id': 'legacy', 'stat_date': '2025-12-31', 'pledge_shares': 1.0, 'pledge_ratio': 0.01,
    'denominator_basis': '总股本', 'new_pledge': None, 'released_pledge': None,
    'source_id': 'akshare_em:old', 'source_record_id': 'legacy', 'provider_key': 'akshare_em',
    'raw_ref': 'r_legacy', 'raw_version': '', 'data_version': 1, 'normalize_version': normalize.NORMALIZE_VERSION,
    'fetched_at': '2025-12-31 09:00:00', 'is_restated': 0, 'quality_status': 'ok', 'disclosure_status': None,
    'announce_date': '2025-12-31', 'announce_date_status': 'derived_snapshot'})
sc.commit()
pl_sel = timegate.select_many(sc, 'equity_pledges', '601808', '2026-12-31', 'public_information')
pl_row = sc.execute("SELECT announce_date, announce_date_status, quality_status FROM equity_pledges WHERE code='601808'").fetchone()
check('质押：数据源无公告日 → announce_date NULL/待核验；历史 derived_snapshot 亦不可见',
      pl_row['announce_date'] is None and pl_row['announce_date_status'] == 'missing'
      and pl_row['quality_status'] == 'partial' and pl_sel == [])
sc.close()


# --- 13. 评审修复回归：分组键/采用追加/冲突处置/身份证据/触发器 ---
g_db = os.path.join(TMP, 'grp.db')
gc = store.init_db(g_db)
registry.register_all(gc)


def ins_fact(table, rec):
    base = {'provider_key': 'akshare_em', 'source_id': 'akshare_em:test', 'source_record_id': rec['raw_ref'],
            'raw_ref': rec['raw_ref'], 'raw_version': '', 'data_version': 1,
            'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': '2026-01-01 09:00:00',
            'is_restated': 0, 'announce_date': '2025-11-07', 'announce_date_status': 'known',
            'disclosure_status': None, 'quality_status': 'ok'}
    rec.update(base)
    normalize.insert_fact(gc, table, rec)


for i, sh in enumerate((1000.0, 5000.0)):
    ins_fact('shareholder_transactions', {
        'code': '600001', 'holder_id': 'p1', 'person_name': '张三', 'role': '董事', 'event_date': '2025-11-05',
        'event_type': '减持', 'plan_status': 'completed', 'shares': sh, 'price': 10.0, 'currency': 'CNY',
        'raw_ref': 'rt%d' % i})
for i, (rank, sh) in enumerate(((1, 100.0), (4, 50.0))):
    ins_fact('shareholder_holdings', {
        'code': '600001', 'holder_id': 'h1', 'report_period': '2025-06-30', 'shares': sh, 'ratio': 1.0,
        'rank': rank, 'holding_change': None, 'classify': None, 'name_as_reported': '同名股东',
        'raw_ref': 'rh%d' % i})
gc.commit()
tx_sels = timegate.select_many(gc, 'shareholder_transactions', '600001', '2026-12-31', 'public_information')
hd_sels = timegate.select_many(gc, 'shareholder_holdings', '600001', '2026-12-31', 'public_information')
check('P0-4 同日同人同向多笔交易不折叠（2 组）', len(tx_sels) == 2
      and {round(s['chosen']['shares']) for s in tx_sels} == {1000, 5000})
check('P0-4 同一持有人不同席位不折叠（2 组）', len(hd_sels) == 2
      and {s['chosen']['rank'] for s in hd_sels} == {1, 4})
for j, ref in enumerate(('raw_v1', 'raw_v2')):
    store.insert_adopted(gc, {
        'adopted_id': store.new_id('adopt'), 'code': '600001', 'dataset': 'shareholder_counts',
        'period_key': '2025-06-30', 'as_of': '2026-01-02', 'adoption_rule_version': 'adopt-1.1',
        'chosen_raw_ref': ref, 'adoption_basis': 'priority_rule', 'confidence': 0.9, 'status': 'adopted',
        'adopted_by': 't', 'adopted_at': '2026-01-02 10:00:0%d' % j})
gc.commit()
rows_ad = gc.execute("SELECT chosen_raw_ref FROM adopted_records WHERE code='600001' AND "
                     "dataset='shareholder_counts' AND period_key='2025-06-30'").fetchall()
check('P1-8 同日同业务键不同 chosen_raw_ref 追加新采用记录', len(rows_ad) == 2)
c1 = store.record_conflict(gc, {
    'code': '600001', 'dataset': 'financial_reports:income', 'period_key': '2022-12-31',
    'raw_id_a': 'ra', 'raw_id_b': 'rb', 'provider_a': 'a', 'provider_b': 'b',
    'conflict_type': 'value_differ', 'field_diffs_json': '{}'})
check('P1-3 冲突最新为 open',
      [x['conflict_id'] for x in store.latest_conflicts(gc, resolution_status='open')] == [c1])
c2 = store.resolve_conflict(gc, c1, 'manual_confirmed', verified_by='reviewer')
gc.commit()
check('P1-3 冲突处置追加新行并关闭 open 状态',
      c2 != c1 and store.latest_conflicts(gc, resolution_status='open') == []
      and store.latest_conflicts(gc)[0]['resolution_status'] == 'manual_confirmed'
      and len(gc.execute("SELECT 1 FROM source_conflicts WHERE code='600001'").fetchall()) == 2)
ext = sqlite3.connect(g_db)
ext.execute('PRAGMA recursive_triggers=OFF')
raw_old = 'raw_pk_old'
store.insert_raw_record(gc, {
    'raw_id': raw_old, 'source_id': 'akshare_em:test', 'provider_key': 'akshare_em', 'dataset': 'income',
    'code': '600009', 'period_key': '2025-12-31', 'source_record_id': 's1', 'raw_version': '',
    'content_hash': 'ch1', 'raw_json': '{}', 'fetched_at': '2026-01-01 09:00:00', 'announce_date': '2026-03-27',
    'announce_date_status': 'known', 'quality_status': 'ok'})
gc.commit()
ext.execute("INSERT OR REPLACE INTO raw_records (raw_id, source_id, provider_key, dataset, code, period_key, "
            "source_record_id, raw_version, content_hash, raw_json, fetched_at, announce_date, "
            "announce_date_status, quality_status) VALUES ('raw_pk_new','akshare_em:test','akshare_em','income',"
            "'600009','2025-12-31','s1','','ch1','{}','2026-01-01 09:00:00','2026-03-27','known','ok')")
ext.commit()
left = gc.execute("SELECT raw_id FROM raw_records WHERE code='600009'").fetchall()
check('P2-7 外部连接 REPLACE 撞唯一键被忽略（旧行保留、新主键未写入）',
      len(left) == 1 and left[0]['raw_id'] == raw_old)
ext.close()
gc.close()

# P1-6 自然人身份键含公司代码 + 跨公司同名写证据表
id_db = os.path.join(TMP, 'id.db')
idc = store.init_db(id_db)
ha = normalize.ensure_shareholder(idc, '李飞龙', 'person', key_kind='person', id_key='601808|李飞龙')
hb = normalize.ensure_shareholder(idc, '李飞龙', 'person', key_kind='person', id_key='601809|李飞龙')
check('P1-6 自然人身份键含公司代码（不同公司同名不合并）', ha != hb)
lk = normalize.record_identity_candidate(idc, ha, hb, 'same_name_cross_company',
                                         {'name': '李飞龙', 'code': '601809'}, 0.3)
lk2 = normalize.record_identity_candidate(idc, ha, hb, 'same_name_cross_company',
                                          {'name': '李飞龙', 'code': '601809'}, 0.3)
rowl = idc.execute('SELECT * FROM shareholder_identity_links WHERE link_id=?', (lk,)).fetchone()
check('P1-6 跨公司同名写身份合并候选证据（manual_pending，幂等）',
      lk == lk2 and rowl['status'] == 'manual_pending' and rowl['evidence_json'] and rowl['confidence'] == 0.3)
idc.close()

def _add_inc(c, code, period, announce, npf):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报', 'NOTICE_DATE': announce, 'UPDATE_DATE': announce,
           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_INCOME': 1000.0, 'OPERATE_PROFIT': 100.0,
           'TOTAL_PROFIT': 100.0, 'NETPROFIT': npf, 'PARENT_NETPROFIT': npf * 0.8}
    chash = store.content_hash(raw)
    srid = '%s|%s' % (period, announce)
    rid = store.raw_id_for(AK_INC, 'income', code, period, srid, announce, chash)
    store.insert_raw_record(c, {
        'raw_id': rid, 'source_id': AK_INC, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': announce, 'content_hash': chash,
        'raw_json': json.dumps(raw), 'fetched_at': '2026-01-01 09:00:00', 'announce_date': announce,
        'announce_date_status': 'known', 'quality_status': 'ok', 'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(c, normalize.normalize_statement('income', raw, {
        'code': code, 'source_id': AK_INC, 'source_record_id': srid, 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': announce, 'data_version': 1, 'fetched_at': '2026-01-01 09:00:00'}))
    return rid


# P1-7 仅公告日核对（priority_rule）不计已核验；未核验字段移出分母
covp_db = os.path.join(TMP, 'covp.db')
cp = store.init_db(covp_db)
registry.register_all(cp)
rawp = {'REPORT_DATE': '2024-12-31', 'REPORT_TYPE': '年报', 'NOTICE_DATE': '2025-03-27',
        'UPDATE_DATE': '2025-03-27', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 100.0, 'OPERATE_INCOME': 100.0,
        'OPERATE_PROFIT': 10.0, 'TOTAL_PROFIT': 10.0, 'NETPROFIT': 8.0, 'PARENT_NETPROFIT': 7.0}
chp = store.content_hash(rawp)
ridp = store.raw_id_for(AK_INC, 'income', '600011', '2024-12-31', '2024-12-31', '2025-03-27', chp)
store.insert_raw_record(cp, {
    'raw_id': ridp, 'source_id': AK_INC, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': '600011',
    'period_key': '2024-12-31', 'source_record_id': '2024-12-31', 'raw_version': '2025-03-27',
    'content_hash': chp, 'raw_json': json.dumps(rawp), 'fetched_at': '2026-01-01 09:00:00',
    'announce_date': '2025-03-27', 'announce_date_status': 'known', 'quality_status': 'ok',
    'normalize_version': normalize.NORMALIZE_VERSION})
normalize.insert_financial_report(cp, normalize.normalize_statement('income', rawp, {
    'code': '600011', 'source_id': AK_INC, 'source_record_id': '2024-12-31', 'provider_key': 'akshare_em',
    'raw_ref': ridp, 'raw_version': '2025-03-27', 'data_version': 1, 'fetched_at': '2026-01-01 09:00:00'}))
store.insert_adopted(cp, {
    'adopted_id': store.new_id('adopt'), 'code': '600011', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-1.1',
    'chosen_raw_ref': ridp, 'adoption_basis': 'priority_rule', 'confidence': 0.9, 'status': 'adopted',
    'adopted_by': 'test', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
cp.commit()
covp = coverage.financial_coverage(cp, '600011', '2025-06-30', 'public_information')
check('P1-7 priority_rule 仅公告日核对：计入分母不计分子（分母不随核验进度变化）',
      covp['numerator'] == 0 and covp['disclosed'] == 6 and covp['unverified'] == 6
      and covp['excluded_counts']['未核验'] == 0 and covp['denominator'] == 320
      and covp['status_counts']['待核验'] == 6 and near(covp['disclosed_overall'], 6 / 320.0),
      json.dumps({k: covp[k] for k in ('numerator', 'denominator', 'unverified', 'overall')}))
rl2 = _add_inc(cp, '600012', '2024-12-31', '2025-03-27', 50.0)
store.insert_adopted(cp, {
    'adopted_id': store.new_id('adopt'), 'code': '600012', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-1.0',
    'chosen_raw_ref': rl2, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'cli:collect', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
cp.commit()
covl = coverage.financial_coverage(cp, '600012', '2025-06-30', 'public_information')
check('P1-7 旧版自动 authority（adopt-1.0/cli:collect）不算数值已核验',
      covl['numerator'] == 0 and covl['unverified'] == 6 and covl['excluded_counts']['未核验'] == 0
      and covl['denominator'] == 320)
cp.close()

# P2-6 / P2-12
pd = collect._pledge_candidate_dates('2024-04-10')
check('P2-6 质押候选日跳过周末（2024-03-31 周日 → 2024-03-29 周五）',
      pd[0] == '2024-03-29' and all(date.fromisoformat(d).weekday() < 5 for d in pd))
pname, rel = normalize.transaction_person({'股份变动人姓名': '李四（配偶）', '董监高姓名': '张三'})
rec_tx = normalize.normalize_holder_transaction(
    {'股份变动人姓名': '李四（配偶）', '董监高姓名': '张三', '职务': '董事', '变动日期': '2026-01-05',
     '变动股份数量': -100, '成交均价': 10.0, '填报日期': '2026-01-06', '货币种类': 'CNY'},
    {'code': '600001', 'source_id': 's', 'source_record_id': 'x', 'provider_key': 'p', 'raw_ref': 'r'})
check('P2-12 变动人优先、关联高管记入 role', pname == '李四（配偶）' and rel == '张三'
      and rec_tx['person_name'] == '李四（配偶）' and '关联高管：张三' in rec_tx['role'])



# P1-3 authority 采用不被后续自动采集/交叉校验降级
lk_db = os.path.join(TMP, 'lock.db')
lk = store.init_db(lk_db)
registry.register_all(lk)


r_lock = _add_inc(lk, '601810', '2023-12-31', '2024-03-27', 50.0)
lk.commit()
collect.cninfo.fetch_periodic_announcements = lambda code, start, end: _Batch([
    {'category': 'FY', 'announcement_id': 'ann_lock', 'title': '2023年年度报告',
     'announce_date': '2024-03-27', 'url': 'https://static.cninfo.com.cn/ann_lock.pdf'}])
try:
    collect.verify_with_cninfo(lk, '601810', ['2023-12-31'], {('income', '2023-12-31'): r_lock})
finally:
    collect.cninfo.fetch_periodic_announcements = orig_fetch_ann
lk.commit()
store.insert_adopted(lk, {
    'adopted_id': store.new_id('adopt'), 'code': '601810', 'dataset': 'financial_reports:income',
    'period_key': '2023-12-31', 'as_of': store.today(), 'adoption_rule_version': 'adopt-manual-1.0',
    'chosen_raw_ref': r_lock, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'manual:reviewer', 'adopted_at': store.now_iso(), 'announce_date': '2024-03-27'})
lk.commit()
n_before = lk.execute("SELECT COUNT(*) FROM adopted_records WHERE code='601810'").fetchone()[0]
collect.cninfo.fetch_periodic_announcements = lambda code, start, end: _Batch([
    {'category': 'FY', 'announcement_id': 'ann_lock', 'title': '2023年年度报告',
     'announce_date': '2024-03-27', 'url': 'https://static.cninfo.com.cn/ann_lock.pdf'}])
try:
    collect.verify_with_cninfo(lk, '601810', ['2023-12-31'], {('income', '2023-12-31'): r_lock})
finally:
    collect.cninfo.fetch_periodic_announcements = orig_fetch_ann
lk.commit()
n_after = lk.execute("SELECT COUNT(*) FROM adopted_records WHERE code='601810'").fetchone()[0]
sel_lock = timegate.select(lk, 'financial_reports', '601810', store.today(), 'public_information', '2023-12-31')
check('P1-3 已有 authority 采用：再次采集不写低级采用、结论保持 ok',
      n_before == n_after == 2 and sel_lock['status'] == 'ok' and sel_lock['reason'] == 'adopted'
      and (sel_lock.get('authority_adopted') or {}).get('adoption_basis') == 'authority',
      '%d/%d %s' % (n_before, n_after, sel_lock['status']))

r_lock2 = _add_inc(lk, '601811', '2023-12-31', '2024-03-27', 50.0)
lk.commit()
store.insert_adopted(lk, {
    'adopted_id': store.new_id('adopt'), 'code': '601811', 'dataset': 'financial_reports:income',
    'period_key': '2023-12-31', 'as_of': store.today(), 'adoption_rule_version': 'adopt-manual-1.0',
    'chosen_raw_ref': r_lock2, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'manual:reviewer', 'adopted_at': store.now_iso(), 'announce_date': '2024-03-27'})
lk.commit()
orig_bs_fetch = collect.baostock.fetch_profit


def _fake_bs(code, year, quarter):
    return _mb('baostock:query_profit_data', 'financial_reports:income', 'query_profit_data',
               [{'statDate': '2023-12-31', 'pubDate': '2024-03-27', 'netProfit': 55.0}],
               {'code': code, 'year': year, 'quarter': quarter})


collect.baostock.fetch_profit = _fake_bs
try:
    cc = collect.cross_check_baostock(lk, '601811', ['2023-12-31'], {('income', '2023-12-31'): r_lock2})
finally:
    collect.baostock.fetch_profit = orig_bs_fetch
lk.commit()
sel_lock2 = timegate.select(lk, 'financial_reports', '601811', store.today(), 'public_information', '2023-12-31')
n_ad2 = lk.execute("SELECT COUNT(*) FROM adopted_records WHERE code='601811'").fetchone()[0]
check('P1-3 authority 存在时交叉校验不写冲突采用、不推翻人工结论',
      cc['conflicts'] == 1 and n_ad2 == 1 and sel_lock2['status'] == 'ok', '%d %s' % (n_ad2, sel_lock2['status']))
lk.close()

# P2-9 snapshot 库不存在：先报错不建空库
nodb_snap = os.path.join(TMP, 'no_such_snap.db')
snap_err = False
try:
    snapshot.generate('601808', '2026-12-31', db_path=nodb_snap)
except RuntimeError:
    snap_err = True
check('P2-9 snapshot 库不存在不创建空库并报错', snap_err and not os.path.exists(nodb_snap))

# P1-7 股东人数/十大股东覆盖率模块
cm = store.init_db(os.path.join(TMP, 'covmod2.db'))
registry.register_all(cm)
_inc = _add_inc(cm, '600020', '2025-06-30', '2025-08-22', 20.0)
H1 = normalize.ensure_shareholder(cm, '甲股东', 'holder')
H2 = normalize.ensure_shareholder(cm, '乙股东', 'holder')
for i, (hid, rank, sh) in enumerate(((H1, 1, 100.0), (H2, 2, 50.0))):
    normalize.insert_fact(cm, 'shareholder_holdings', {
        'code': '600020', 'holder_id': hid, 'report_period': '2025-06-30', 'shares': sh, 'ratio': 1.0,
        'rank': rank, 'holding_change': None, 'classify': None, 'name_as_reported': '股东%d' % i,
        'source_id': 'akshare_em:test', 'source_record_id': 'rcmh%d' % i, 'provider_key': 'akshare_em',
        'raw_ref': 'rcmh%d' % i, 'raw_version': '', 'data_version': 1,
        'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': '2026-01-01 09:00:00',
        'is_restated': 0, 'quality_status': 'ok', 'disclosure_status': None,
        'announce_date': '2025-08-22', 'announce_date_status': 'known'})
    store.insert_adopted(cm, {
        'adopted_id': store.new_id('adopt'), 'code': '600020',
        'dataset': 'shareholder_holdings:%s:%s' % (hid, normalize.rank_key(rank)), 'period_key': '2025-06-30',
        'as_of': '2025-08-23', 'adoption_rule_version': 'adopt-manual-1.0', 'chosen_raw_ref': 'rcmh%d' % i,
        'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted', 'adopted_by': 'manual:r',
        'adopted_at': '2025-08-23 10:00:00', 'announce_date': '2025-08-22'})
for sd, hc, ann, basis, rule, at in (('2025-06-30', 100, '2025-08-22', 'authority', 'adopt-manual-1.0', '2025-08-23'),
                                     ('2025-09-30', 120, '2025-10-24', 'priority_rule', 'adopt-1.1', '2025-10-25')):
    normalize.insert_fact(cm, 'shareholder_counts', {
        'code': '600020', 'stat_date': sd, 'holder_count': hc, 'avg_shares': 1.0, 'avg_mkt_value': 1.0,
        'mkt_value_date': sd, 'mkt_value_basis': 'x', 'total_shares': 1000.0, 'share_change_reason': None,
        'source_id': 'akshare_em:test', 'source_record_id': 'rc_' + sd, 'provider_key': 'akshare_em',
        'raw_ref': 'rc_' + sd, 'raw_version': '', 'data_version': 1,
        'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': '2026-01-01 09:00:00',
        'is_restated': 0, 'quality_status': 'ok', 'disclosure_status': None,
        'announce_date': ann, 'announce_date_status': 'known'})
    store.insert_adopted(cm, {
        'adopted_id': store.new_id('adopt'), 'code': '600020', 'dataset': 'shareholder_counts',
        'period_key': sd, 'as_of': at, 'adoption_rule_version': rule, 'chosen_raw_ref': 'rc_' + sd,
        'adoption_basis': basis, 'confidence': 1.0 if basis == 'authority' else 0.9, 'status': 'adopted',
        'adopted_by': 'test', 'adopted_at': at + ' 10:00:00', 'announce_date': ann})
cm.commit()
shc = coverage.shareholder_count_coverage(cm, '600020', '2026-12-31', 'public_information')
topc = coverage.top_shareholders_coverage(cm, '600020', '2026-12-31', 'public_information')
check('P1-7 股东人数模块：authority 计入分子、priority 计入分母不计分子',
      shc['numerator'] == 3 and shc['denominator'] == 6 and shc['unverified'] == 3
      and shc['excluded_counts']['未核验'] == 0 and shc['disclosed'] == 6
      and near(shc['overall'], 0.5),
      json.dumps({k: shc[k] for k in ('numerator', 'denominator', 'unverified')}))
check('P1-7 十大股东模块：席位默认 10 席×4 字段，不足 10 席不虚高覆盖率',
      topc['numerator'] == 8 and topc['denominator'] == 40 and near(topc['overall'], 0.2)
      and topc['status_counts']['该期未披露'] == 32,
      json.dumps({k: topc[k] for k in ('numerator', 'denominator', 'overall')}))
cm.close()


# P1-8 旧库 adopted_records 唯一键迁移
old_db = os.path.join(TMP, 'old_adopt.db')
oc = sqlite3.connect(old_db)
oc.executescript("""CREATE TABLE adopted_records (adopted_id TEXT PRIMARY KEY, code TEXT NOT NULL,
dataset TEXT NOT NULL, period_key TEXT NOT NULL, as_of TEXT NOT NULL, adoption_rule_version TEXT NOT NULL,
chosen_raw_ref TEXT NOT NULL, chosen_fact_pk TEXT, candidate_raw_refs_json TEXT, authority_ref TEXT,
adoption_basis TEXT NOT NULL, confidence REAL, status TEXT NOT NULL, adopted_by TEXT, adopted_at TEXT NOT NULL,
announce_date TEXT, valid_from TEXT, valid_to TEXT,
UNIQUE (code, dataset, period_key, as_of, adoption_rule_version));""")
oc.execute("INSERT INTO adopted_records (adopted_id, code, dataset, period_key, as_of, adoption_rule_version, "
           "chosen_raw_ref, adoption_basis, status, adopted_at) VALUES "
           "('a1','600001','d','2025-01-01','2026-01-01','r1','raw1','priority_rule','adopted','2026-01-01 10:00:00')")
oc.commit()
oc.close()
mig = store.init_db(old_db)
r_new = store.insert_adopted(mig, {
    'adopted_id': 'a2', 'code': '600001', 'dataset': 'd', 'period_key': '2025-01-01', 'as_of': '2026-01-01',
    'adoption_rule_version': 'r1', 'chosen_raw_ref': 'raw2', 'adoption_basis': 'priority_rule',
    'status': 'adopted', 'adopted_at': '2026-01-01 11:00:00'})
mig.commit()
n_mig = mig.execute('SELECT COUNT(*) FROM adopted_records').fetchone()[0]
check('P1-8 旧库唯一键迁移保留历史并支持同日换值追加', n_mig == 2 and r_new[1] is True)
mig.close()


# P1-9 失败隔离：十大股东单期失败继续后续期；run 交叉校验失败不阻断核对
iso_db = os.path.join(TMP, 'iso.db')
ic2 = store.init_db(iso_db)
registry.register_all(ic2)
_tcalls = {'n': 0}
_orig_top = collect.akshare_em.fetch_top_holders


def _flaky_top(code, period):
    _tcalls['n'] += 1
    if _tcalls['n'] == 1:
        raise RuntimeError('period 1 failed')
    return _mb('akshare_em:stock_gdfx_top_10_em', 'shareholder_holdings', 'stock_gdfx_top_10_em',
               [{'名次': 1, '股东名称': '甲股东', '持股数': 100.0, '占总股本持股比例': 1.0, '增减': '不变'}],
               {'symbol': 'SH601808', 'date': period})


collect.akshare_em.fetch_top_holders = _flaky_top
try:
    out_iso = collect.collect_top_holders(ic2, '601808', ['2025-06-30', '2025-09-30'])
finally:
    collect.akshare_em.fetch_top_holders = _orig_top
check('P1-9 十大股东单期失败隔离，后续期继续采集',
      out_iso['failed_periods'] == ['2025-06-30'] and out_iso['rows'] >= 1
      and len(ic2.execute("SELECT 1 FROM source_fetch_runs WHERE quality_status='error'").fetchall()) >= 1)
ic2.close()

_orig_fetch_stmt2 = collect.akshare_em.fetch_statement
_orig_cc = collect.cross_check_baostock
_orig_vc = collect.verify_with_cninfo


def _fake_stmt(statement, code):
    row = {'REPORT_DATE': '2025-12-31', 'REPORT_TYPE': '年报', 'NOTICE_DATE': '2026-03-27',
           'UPDATE_DATE': '2026-03-27', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0,
           'OPERATE_PROFIT': 100.0, 'TOTAL_PROFIT': 100.0, 'NETPROFIT': 80.0, 'PARENT_NETPROFIT': 70.0,
           'TOTAL_ASSETS': 2000.0, 'TOTAL_LIABILITIES': 1000.0, 'TOTAL_EQUITY': 1000.0,
           'TOTAL_PARENT_EQUITY': 900.0, 'MONETARYFUNDS': 100.0, 'SHARE_CAPITAL': 100.0, 'NETCASH_OPERATE': 90.0,
           'NETCASH_INVEST': -10.0, 'NETCASH_FINANCE': -5.0, 'END_CCE': 50.0, 'SECURITY_NAME_ABBR': '测试'}
    return RawBatch(source_id='akshare_em:%s' % collect.akshare_em.FUNCS[statement],
                    dataset='financial_reports:%s' % statement, rows=[row],
                    endpoint=collect.akshare_em.FUNCS[statement], params={'symbol': 'SH601808'})


def _boom_cc(*a, **k):
    raise RuntimeError('baostock down')


def _fake_vc(*a, **k):
    return {'total': 1, 'matched': 1, 'adopted': 0, 'conflicts': 0, 'missing': [], 'announcements': 1}


collect.akshare_em.fetch_statement = _fake_stmt
collect.cross_check_baostock = _boom_cc
collect.verify_with_cninfo = _fake_vc
try:
    iso_res = collect.run('601808', annual=1, quarters=1, verify=True, cross_check=True,
                          db_path=os.path.join(TMP, 'iso_run.db'))
finally:
    collect.akshare_em.fetch_statement = _orig_fetch_stmt2
    collect.cross_check_baostock = _orig_cc
    collect.verify_with_cninfo = _orig_vc
check('P1-9 run 交叉校验失败隔离，不阻断巨潮核对', 'error' in iso_res['cross_check']
      and iso_res['verify'] and iso_res['verify']['matched'] == 1)


# ================= 第 3 轮评审回归（P0/P1/P2） =================
import io
import subprocess
import tarfile
import urllib.request
from contextlib import redirect_stdout
from fundamentals.sources.base import RawBatch as _RB


def _newdb(name):
    p = os.path.join(TMP, name)
    c = store.init_db(p)
    registry.register_all(c)
    return c


def _ins_raw(c, sid, dataset, code, period, srid, raw_row, announce, fetched='2026-01-01 09:00:00',
             provider='akshare_em'):
    chash = store.content_hash(raw_row)
    rid = store.raw_id_for(sid, dataset, code, period, srid, announce or '', chash)
    store.insert_raw_record(c, {
        'raw_id': rid, 'source_id': sid, 'provider_key': provider, 'dataset': dataset, 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': announce or '', 'content_hash': chash,
        'raw_json': json.dumps(raw_row, ensure_ascii=False, sort_keys=True), 'fetched_at': fetched,
        'announce_date': announce, 'announce_date_status': 'known' if announce else 'missing',
        'quality_status': 'ok', 'normalize_version': normalize.NORMALIZE_VERSION})
    return rid


def _ins_fr(c, code, period, announce, update, npf, sid=AK_INC, fetched='2026-01-01 09:00:00', dv=1,
            is_restated=None, srid=None, provider='akshare_em', rtype=None, raw_ref=None):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': rtype or ('年报' if period.endswith('12-31') else '三季报'),
           'NOTICE_DATE': announce, 'UPDATE_DATE': update, 'CURRENCY': 'CNY',
           'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 100.0,
           'TOTAL_PROFIT': 100.0, 'NETPROFIT': npf, 'PARENT_NETPROFIT': npf * 0.9,
           'TOTAL_ASSETS': 2000.0, 'TOTAL_LIABILITIES': 1000.0, 'TOTAL_EQUITY': 1000.0,
           'TOTAL_PARENT_EQUITY': 900.0, 'TOTAL_CURRENT_ASSETS': 800.0, 'TOTAL_CURRENT_LIAB': 400.0}
    srid = srid or '%s|%s' % (period, update or '')
    rid = raw_ref or _ins_raw(c, sid, 'income', code, period, srid, raw, announce, fetched, provider=provider)
    meta = {'code': code, 'source_id': sid, 'source_record_id': srid, 'provider_key': provider,
            'raw_ref': rid, 'raw_version': update or '', 'data_version': dv, 'fetched_at': fetched}
    rec = normalize.normalize_statement('income', raw, meta)
    if update is None:
        rec['update_date'] = None
    if is_restated is not None:
        rec['is_restated'] = is_restated
    normalize.insert_financial_report(c, rec)
    return rid


def _ins_hold(c, code, hid, period, shares, rank, announce, raw_ref, dv=1, fetched='2026-01-01 09:00:00',
              sid='akshare_em:test', ratio=None, name='股东'):
    rec = {'code': code, 'holder_id': hid, 'report_period': period, 'shares': shares,
           'ratio': ratio if ratio is not None else 1.0, 'rank': rank, 'holding_change': None,
           'classify': None, 'name_as_reported': name, 'source_id': sid, 'source_record_id': raw_ref,
           'provider_key': 'akshare_em', 'raw_ref': raw_ref, 'raw_version': '', 'data_version': dv,
           'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': fetched, 'is_restated': 0,
           'announce_date': announce, 'announce_date_status': 'known', 'disclosure_status': None,
           'quality_status': 'ok'}
    return normalize.insert_fact(c, 'shareholder_holdings', rec)


def _ins_tx(c, code, person, date, etype, shares, price, announce, raw_ref, dv=1,
            fetched='2026-01-01 09:00:00', sid='akshare_em:test'):
    rec = {'code': code, 'holder_id': None, 'person_name': person, 'role': '董事', 'event_date': date,
           'event_type': etype, 'plan_status': 'completed', 'shares': shares, 'price': price,
           'currency': 'CNY', 'source_id': sid, 'source_record_id': raw_ref, 'provider_key': 'akshare_em',
           'raw_ref': raw_ref, 'raw_version': '', 'data_version': dv,
           'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': fetched, 'is_restated': 0,
           'announce_date': announce, 'announce_date_status': 'known', 'disclosure_status': None,
           'quality_status': 'ok'}
    return normalize.insert_fact(c, 'shareholder_transactions', rec)


# --- P0-1 席位键不含名次：换名次不误报、更正后不重复席位 ---
seat_db = _newdb('seat.db')
SH1 = normalize.ensure_shareholder(seat_db, '甲股东', 'holder', key_kind='name', id_key='600201|甲股东')
SH2 = normalize.ensure_shareholder(seat_db, '乙股东', 'holder', key_kind='name', id_key='600201|乙股东')
_ins_hold(seat_db, '600201', SH1, '2025-06-30', 100.0, 1, '2025-08-22', 'sh_a1')
_ins_hold(seat_db, '600201', SH2, '2025-06-30', 50.0, 2, '2025-08-22', 'sh_b1')
_ins_hold(seat_db, '600201', SH1, '2025-09-30', 100.0, 2, '2025-10-24', 'sh_a2')
_ins_hold(seat_db, '600201', SH2, '2025-09-30', 50.0, 1, '2025-10-24', 'sh_b2')
seat_db.commit()
sel_seat = timegate.select_many(seat_db, 'shareholder_holdings', '600201', '2026-12-31', 'public_information')
by_p = {}
for x in sel_seat:
    by_p.setdefault(x['period_key'], {})[x['group']['holder_id']] = x
check('P0-1 席位分组键不含名次（每期 2 组，无按名次拆分）',
      len(sel_seat) == 4 and len(by_p['2025-09-30']) == 2
      and by_p['2025-09-30'][SH1]['chosen']['shares'] == 100.0
      and by_p['2025-09-30'][SH1]['chosen']['rank'] == 2
      and all(x['group'].get('seat_seq') == 0 for x in sel_seat))
# 10 席更正名次后仍 10 席
for i in range(10):
    hid = normalize.ensure_shareholder(seat_db, '股东%02d' % i, 'holder', key_kind='name', id_key='600202|%d' % i)
    _ins_hold(seat_db, '600202', hid, '2025-12-31', 1000.0 - i, i + 1, '2026-03-27', 'corr_v1_%d' % i, dv=1,
              fetched='2026-01-01 09:00:00')
_h5 = normalize.ensure_shareholder(seat_db, '股东04', 'holder', key_kind='name', id_key='600202|4')
_ins_hold(seat_db, '600202', _h5, '2025-12-31', 1000.0 - 4, 9, '2026-03-27', 'corr_v2_4', dv=2,
          fetched='2026-04-02 09:00:00')
seat_db.commit()
corr = timegate.select_many(seat_db, 'shareholder_holdings', '600202', '2026-12-31', 'public_information')
c5 = [x for x in corr if x['group']['holder_id'] == _h5]
check('P0-1 更正名次后只展示最新可见版本（仍 10 席，不重复计入）',
      len(corr) == 10 and len(c5) == 1 and c5[0]['chosen']['raw_ref'] == 'corr_v2_4'
      and c5[0]['chosen']['rank'] == 9)
seat_db.close()

# --- P0-2 人工 authority 语义（公共判定、撤销、更新版本告警、压过低优先级差异） ---
auth_db = _newdb('auth.db')
# 1) 旧自动 authority 不掩盖多源冲突
_r_ak = _ins_fr(auth_db, '600101', '2024-12-31', '2025-03-27', '2025-03-27', 100.0, fetched='2025-03-28 09:00:00')
_r_bs = _ins_fr(auth_db, '600101', '2024-12-31', '2025-03-27', '2025-03-27', 50.0, sid=BS_INC, provider='baostock',
                fetched='2025-03-28 09:00:00', srid='bs|2024-12-31', rtype='年报')
store.insert_adopted(auth_db, {
    'adopted_id': store.new_id('adopt'), 'code': '600101', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-1.0',
    'chosen_raw_ref': _r_ak, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'cli:collect', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
auth_db.commit()
o_pi = timegate.select(auth_db, 'financial_reports', '600101', '2026-12-31', 'public_information', '2024-12-31')
o_sk = timegate.select(auth_db, 'financial_reports', '600101', '2026-12-31', 'system_known', '2024-12-31')
check('P0-2 旧自动 authority（adopt-1.0/cli:collect）按 priority_rule：多源冲突 PI/SK 均 conflict',
      o_pi['status'] == 'conflict' and o_sk['status'] == 'conflict'
      and 'NETPROFIT' in o_pi['field_diffs'] and o_pi.get('authority_adopted') is None,
      '%s/%s' % (o_pi['status'], o_sk['status']))

# 2) 人工确认 v1=140 后公司更正为 v2=10：as_of 早于更正日仍 v1；之后不得静默返回旧值
_r_v1 = _ins_fr(auth_db, '600102', '2024-12-31', '2025-03-27', '2025-03-27', 140.0, dv=1,
                fetched='2025-03-28 09:00:00')
_r_v2 = _ins_fr(auth_db, '600102', '2024-12-31', '2025-03-27', '2025-09-30', 10.0, dv=2,
                fetched='2025-09-30 09:00:00')
store.insert_adopted(auth_db, {
    'adopted_id': store.new_id('adopt'), 'code': '600102', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-manual-1.0',
    'chosen_raw_ref': _r_v1, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'manual:reviewer', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
auth_db.commit()
early_pi = timegate.select(auth_db, 'financial_reports', '600102', '2025-06-30', 'public_information', '2024-12-31')
early_sk = timegate.select(auth_db, 'financial_reports', '600102', '2025-06-30', 'system_known', '2024-12-31')
late_pi = timegate.select(auth_db, 'financial_reports', '600102', '2026-01-01', 'public_information', '2024-12-31')
late_sk = timegate.select(auth_db, 'financial_reports', '600102', '2026-01-01', 'system_known', '2024-12-31')
import json as _json
_early_np = _json.loads(early_pi['chosen']['items_json'])['NETPROFIT']
_late_np = _json.loads(late_pi['chosen']['items_json'])['NETPROFIT']
check('P0-2 更正日前 as_of 仍正常返回 v1=140（PI/SK）',
      early_pi['status'] == 'ok' and early_sk['status'] == 'ok' and _early_np == 140.0)
check('P0-2 人工采用后出现更新版本：PI/SK 均标 conflict + 需重新核对 + 返回候选',
      late_pi['status'] == 'conflict' and late_sk['status'] == 'conflict'
      and late_pi['reason'] == 'newer_version_after_authority'
      and any('需重新核对' in w for w in (late_pi.get('warnings') or []))
      and _late_np == 140.0 and len(late_pi['candidates']) == 2
      and 'NETPROFIT' in late_pi['field_diffs'],
      '%s/%s' % (late_pi['status'], late_sk['status']))

# 3) 撤销人工采用（追加 status=conflict 指针）生效，覆盖率分子随之减少
_r_rev = _ins_fr(auth_db, '600103', '2024-12-31', '2025-03-27', '2025-03-27', 140.0,
                 fetched='2025-03-28 09:00:00')
store.insert_adopted(auth_db, {
    'adopted_id': store.new_id('adopt'), 'code': '600103', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-manual-1.0',
    'chosen_raw_ref': _r_rev, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'manual:reviewer', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
auth_db.commit()
cov_before_rev = coverage.financial_coverage(auth_db, '600103', '2025-06-30', 'public_information')
store.insert_adopted(auth_db, {
    'adopted_id': store.new_id('adopt'), 'code': '600103', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-manual-1.1',
    'chosen_raw_ref': _r_rev, 'adoption_basis': 'authority', 'confidence': 0.0, 'status': 'conflict',
    'adopted_by': 'manual:reviewer', 'adopted_at': '2025-05-02 10:00:00', 'announce_date': '2025-03-27'})
auth_db.commit()
rev_pi = timegate.select(auth_db, 'financial_reports', '600103', '2026-12-31', 'public_information', '2024-12-31')
rev_sk = timegate.select(auth_db, 'financial_reports', '600103', '2026-12-31', 'system_known', '2024-12-31')
cov_after_rev = coverage.financial_coverage(auth_db, '600103', '2025-06-30', 'public_information')
check('P0-2 追加 status=conflict 撤销人工采用：PI/SK 均不再 ok',
      rev_pi['status'] == 'conflict' and rev_sk['status'] == 'conflict'
      and rev_pi['reason'] == 'adoption_conflict'
      and any('撤销' in w for w in (rev_pi.get('warnings') or [])))
check('P0-2 撤销后覆盖率分子减少（5 -> 0）',
      cov_before_rev['numerator'] == 5 and cov_after_rev['numerator'] == 0,
      '%d -> %d' % (cov_before_rev['numerator'], cov_after_rev['numerator']))

# 4) 人工 authority 仍能压过低优先级来源差异，自动采集不降级
_r_m1 = _ins_fr(auth_db, '600104', '2024-12-31', '2025-03-27', '2025-03-27', 100.0, fetched='2025-03-28 09:00:00')
_r_m2 = _ins_fr(auth_db, '600104', '2024-12-31', '2025-03-27', '2025-03-27', 60.0, sid=BS_INC, provider='baostock',
                fetched='2025-03-28 09:00:00', srid='bs|600104', rtype='年报')
store.insert_adopted(auth_db, {
    'adopted_id': store.new_id('adopt'), 'code': '600104', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-manual-1.0',
    'chosen_raw_ref': _r_m1, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'manual:reviewer', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
auth_db.commit()
m_pi = timegate.select(auth_db, 'financial_reports', '600104', '2026-12-31', 'public_information', '2024-12-31')
m_sk = timegate.select(auth_db, 'financial_reports', '600104', '2026-12-31', 'system_known', '2024-12-31')
check('P0-2 人工 authority 压过低优先级来源差异（PI/SK 均 ok 且 chosen=人工采用）',
      m_pi['status'] == 'ok' and m_sk['status'] == 'ok'
      and m_pi['chosen']['raw_ref'] == _r_m1
      and (m_pi.get('authority_adopted') or {}).get('adopted_by') == 'manual:reviewer')
auth_db.close()

# --- P0-3 重述标记查期初（avg_base_period） ---
def mk_sel_r(period, stmt, items, restated=False):
    d = mk_sel(period, stmt, items)
    d['restated_after_as_of'] = restated
    return d


SELS_Q3_BASE_RST = [
    mk_sel_r('2025-09-30', 'income', INC_25Q3), mk_sel_r('2025-09-30', 'balance', BAL_25Q3),
    mk_sel_r('2024-12-31', 'balance', BAL_24, restated=True),
]
q3m = {r['metric_key']: r for recs in metrics.compute(SELS_Q3_BASE_RST)['groups'].values() for r in recs}
check('P0-3 Q3 上年末仅重述版 → ROE/ROA/周转率标 restated',
      q3m['roe']['restated_after_as_of'] is True and q3m['roa']['restated_after_as_of'] is True
      and q3m['asset_turnover']['restated_after_as_of'] is True
      and q3m['roe']['quality'] == 'partial')
check('P0-3 Q3 上年末重述不影响单期指标', q3m['net_margin']['restated_after_as_of'] is False)
SELS_Q3_H1_RST = [
    mk_sel_r('2025-09-30', 'income', INC_25Q3), mk_sel_r('2025-09-30', 'balance', BAL_25Q3),
    mk_sel_r('2024-12-31', 'balance', BAL_24), mk_sel_r('2025-06-30', 'balance', BAL_25Q3, restated=True),
]
q3m2 = {r['metric_key']: r for recs in metrics.compute(SELS_Q3_H1_RST)['groups'].values() for r in recs}
check('P0-3 仅半年报重述不误标 Q3 ROE/ROA（期初是上年末而非上季）',
      q3m2['roe']['restated_after_as_of'] is False and q3m2['roa']['restated_after_as_of'] is False
      and q3m2['roe']['quality'] == 'ok')

# --- P1-3 采用键改名：兼容 5b94cf0 与 8fa412b 旧指针 ---
leg_db = _newdb('legacy.db')
for i, (code, ds, kind) in enumerate((
        ('600104', 'shareholder_holdings:h_leg1', 'hold5'),
        ('600105', 'shareholder_holdings:h_leg2:3', 'hold8'),
        ('600106', 'shareholder_transactions:张三:减持', 'tx5'),
        ('600107', 'shareholder_transactions:%s' % normalize.old_txn_key(
            {'event_date': '2025-11-05', 'person_name': '张三', 'event_type': '减持', 'shares': 1000.0}), 'tx8'))):
    if kind.startswith('hold'):
        hid = 'h_leg1' if code == '600104' else 'h_leg2'
        _ins_hold(leg_db, code, hid, '2025-12-31', 100.0, 3, '2026-03-27', 'r_leg_%d' % i)
    else:
        _ins_tx(leg_db, code, '张三', '2025-11-05', '减持', 1000.0, 10.0, '2025-11-07', 'r_leg_%d' % i)
    store.insert_adopted(leg_db, {
        'adopted_id': store.new_id('adopt'), 'code': code, 'dataset': ds, 'period_key':
            '2025-12-31' if kind.startswith('hold') else '2025-11-05', 'as_of': '2026-04-01',
        'adoption_rule_version': 'adopt-1.1', 'chosen_raw_ref': 'r_leg_%d' % i, 'adoption_basis': 'priority_rule',
        'confidence': 0.9, 'status': 'adopted', 'adopted_by': 'test', 'adopted_at': '2026-04-01 10:00:00',
        'announce_date': '2026-03-27' if kind.startswith('hold') else '2025-11-07'})
leg_db.commit()
leg_res = []
for code, dsname in (('600104', 'shareholder_holdings'), ('600105', 'shareholder_holdings'),
                     ('600106', 'shareholder_transactions'), ('600107', 'shareholder_transactions')):
    sels = timegate.select_many(leg_db, dsname, code, '2026-12-31', 'system_known')
    leg_res.append(len(sels) == 1 and sels[0]['status'] == 'ok' and sels[0]['reason'] == 'adopted')
check('P1-3 旧采用键（5b94cf0/8fa412b）回退命中，SK 历史查询仍可见', all(leg_res), str(leg_res))
leg_db.close()

# --- P1-4 迁移原子性、残留恢复、索引触发器重建 ---
old_db = os.path.join(TMP, 'mig_atomic.db')
oc = sqlite3.connect(old_db)
oc.executescript("""CREATE TABLE adopted_records (adopted_id TEXT PRIMARY KEY, code TEXT NOT NULL,
dataset TEXT NOT NULL, period_key TEXT NOT NULL, as_of TEXT NOT NULL, adoption_rule_version TEXT NOT NULL,
chosen_raw_ref TEXT NOT NULL, chosen_fact_pk TEXT, candidate_raw_refs_json TEXT, authority_ref TEXT,
adoption_basis TEXT NOT NULL, confidence REAL, status TEXT NOT NULL, adopted_by TEXT, adopted_at TEXT NOT NULL,
announce_date TEXT, valid_from TEXT, valid_to TEXT,
UNIQUE (code, dataset, period_key, as_of, adoption_rule_version));""")
oc.execute("INSERT INTO adopted_records (adopted_id, code, dataset, period_key, as_of, adoption_rule_version, "
           "chosen_raw_ref, adoption_basis, status, adopted_at) VALUES "
           "('a1','600001','d','2025-01-01','2026-01-01','r1','raw1','priority_rule','adopted','2026-01-01 10:00:00')")
oc.commit()
oc.close()
mig = store.init_db(old_db)
idx_names = {r[0] for r in mig.execute("SELECT name FROM sqlite_master WHERE type='index'")}
trg_names = {r[0] for r in mig.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
mig_sql = mig.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='adopted_records'").fetchone()[0]
check('P1-4 迁移后重建索引 idx_adopted_biz 与触发器，唯一键含 chosen_raw_ref',
      'idx_adopted_biz' in idx_names and 'trg_adopted_records_no_update' in trg_names
      and 'chosen_raw_ref' in mig_sql.split('UNIQUE')[1]
      and mig.execute('SELECT COUNT(*) FROM adopted_records').fetchone()[0] == 1)
mig.close()
store.init_db(old_db).close()

# 模拟迁移中断：旧数据滞留在 adopted_records_old，adopted_records 为空表
rec_db = os.path.join(TMP, 'mig_recover.db')
rc = store.init_db(rec_db)
store.insert_adopted(rc, {
    'adopted_id': 'a_rec', 'code': '600001', 'dataset': 'd', 'period_key': '2025-01-01', 'as_of': '2026-01-01',
    'adoption_rule_version': 'r1', 'chosen_raw_ref': 'raw1', 'adoption_basis': 'priority_rule',
    'status': 'adopted', 'adopted_at': '2026-01-01 10:00:00'})
rc.commit()
rc.close()
raw_c = sqlite3.connect(rec_db)
for trg in raw_c.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='adopted_records'").fetchall():
    raw_c.execute('DROP TRIGGER IF EXISTS "%s"' % trg[0])
raw_c.execute('ALTER TABLE adopted_records RENAME TO adopted_records_old')
raw_c.execute("""CREATE TABLE adopted_records (adopted_id TEXT PRIMARY KEY, code TEXT NOT NULL,
dataset TEXT NOT NULL, period_key TEXT NOT NULL, as_of TEXT NOT NULL, adoption_rule_version TEXT NOT NULL,
chosen_raw_ref TEXT NOT NULL, chosen_fact_pk TEXT, candidate_raw_refs_json TEXT, authority_ref TEXT,
adoption_basis TEXT NOT NULL, confidence REAL, status TEXT NOT NULL, adopted_by TEXT, adopted_at TEXT NOT NULL,
announce_date TEXT, valid_from TEXT, valid_to TEXT,
UNIQUE (code, dataset, period_key, as_of, adoption_rule_version));""")
raw_c.commit()
raw_c.close()
rec2 = store.init_db(rec_db)
tabs2 = {r[0] for r in rec2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
idx2 = {r[0] for r in rec2.execute("SELECT name FROM sqlite_master WHERE type='index'")}
rec_rows = rec2.execute('SELECT adopted_id FROM adopted_records').fetchall()
check('P1-4 迁移中断残留 adopted_records_old 启动自动恢复并重建索引',
      [r[0] for r in rec_rows] == ['a_rec'] and 'adopted_records_old' not in tabs2
      and 'idx_adopted_biz' in idx2)
rec2.close()
store.init_db(rec_db).close()

# --- P1-5 已处置冲突不被自动采集重开 ---
cf_db = _newdb('conflict_reopen.db')
c_base = {
    'code': '600301', 'dataset': 'financial_reports:income', 'period_key': '2022-12-31',
    'raw_id_a': 'ra', 'raw_id_b': 'rb', 'provider_a': 'a', 'provider_b': 'b',
    'conflict_type': 'value_differ', 'field_diffs_json': json.dumps({'NETPROFIT': [1, 2]})}
cid1 = store.record_conflict(cf_db, c_base)
cid2 = store.resolve_conflict(cf_db, cid1, 'manual_confirmed', verified_by='rev')
cf_db.commit()
cid3 = store.record_conflict(cf_db, c_base)
n1 = cf_db.execute("SELECT COUNT(*) FROM source_conflicts WHERE code='600301'").fetchone()[0]
check('P1-5 自动写入 open 且差异未变：不重开已处置冲突',
      cid3 == cid2 and n1 == 2 and store.latest_conflicts(cf_db, code='600301')[0]['resolution_status'] == 'manual_confirmed')
c_base2 = dict(c_base, field_diffs_json=json.dumps({'NETPROFIT': [1, 3]}))
cid4 = store.record_conflict(cf_db, c_base2)
cf_db.commit()
check('P1-5 差异变化才追加新 open 行',
      cid4 not in (cid1, cid2) and store.latest_conflicts(cf_db, code='600301')[0]['resolution_status'] == 'open')
cid5 = store.resolve_conflict(cf_db, cid2, 'open')
cf_db.commit()
check('P1-5 人工显式改回 open 仍允许追加', cid5 != cid2
      and store.latest_conflicts(cf_db, code='600301')[0]['resolution_status'] == 'open')
cf_db.close()

# --- P1-7 字段改名/解析失败记 error；P2-7 质押全市场无该股即停止 ---
pf_db = _newdb('parse_fail.db')
_o_un = collect.akshare_em.fetch_unlocks
_o_tx = collect.akshare_em.fetch_holder_transactions
_o_pl = collect.akshare_em.fetch_pledges
try:
    collect.akshare_em.fetch_unlocks = lambda code: _RB(
        source_id='akshare_em:stock_restricted_release_queue_em', dataset='share_unlocks',
        rows=[{'foo': 'bar'}], endpoint='x', params={'symbol': code})
    r_un = collect.collect_unlocks(pf_db, '600302')
    collect.akshare_em.fetch_holder_transactions = lambda code: _RB(
        source_id='akshare_em:stock_share_hold_change_sse', dataset='shareholder_transactions',
        rows=[{'变动日期': '2025-01-01'}], endpoint='x', params={'symbol': code})
    r_tx = collect.collect_holder_transactions(pf_db, '600302')
    collect.akshare_em.fetch_pledges = lambda code, d: _RB(
        source_id='akshare_em:stock_gpzy_pledge_ratio_em', dataset='equity_pledges',
        rows=[{'交易日期': '2025-01-01'}], endpoint='x', params={'date': d, 'code': code})
    r_pl = collect.collect_pledges(pf_db, '600302')
    pf_db.commit()
    err_runs = pf_db.execute("SELECT COUNT(*) FROM source_fetch_runs WHERE quality_status='error'").fetchone()[0]
    check('P1-7 全部解析失败记为 error 抓取运行（解禁/增减持/质押）',
          r_un.get('error') and r_tx.get('error') and r_pl.get('error') and err_runs == 3,
          '%s/%s/%s err=%d' % (bool(r_un.get('error')), bool(r_tx.get('error')), bool(r_pl.get('error')), err_runs))
    calls = {'n': 0}

    def _empty_market(code, d):
        calls['n'] += 1
        return _RB(source_id='akshare_em:stock_gpzy_pledge_ratio_em', dataset='equity_pledges',
                   rows=[], endpoint='x', params={'date': d, 'code': code}, market_row_count=5000)
    collect.akshare_em.fetch_pledges = _empty_market
    r_mk = collect.collect_pledges(pf_db, '600303')
    check('P2-7 全市场快照非空但无该股：立即停止回退并记成功 0 行',
          calls['n'] == 1 and r_mk.get('market_rows') == 5000 and r_mk.get('rows') == 0
          and not r_mk.get('error'), str(r_mk))
finally:
    collect.akshare_em.fetch_unlocks = _o_un
    collect.akshare_em.fetch_holder_transactions = _o_tx
    collect.akshare_em.fetch_pledges = _o_pl
pf_db.close()

# --- P1-8 十大股东同名自然人跨公司不合并；机构同名归一 ---
id2_db = _newdb('top_identity.db')
_o_top = collect.akshare_em.fetch_top_holders


def _fake_top(code, period):
    rows = [{'名次': 1, '股东名称': '李四', '持股数': 100.0, '占总股本持股比例': 1.0, '增减': '不变'},
            {'名次': 2, '股东名称': '华夏基金管理有限公司', '持股数': 200.0, '占总股本持股比例': 2.0, '增减': '不变'}]
    return _RB(source_id='akshare_em:stock_gdfx_top_10_em', dataset='shareholder_holdings', rows=rows,
               endpoint='x', params={'symbol': code, 'date': period})


collect.akshare_em.fetch_top_holders = _fake_top
try:
    collect.collect_top_holders(id2_db, '600304', ['2025-12-31'])
    collect.collect_top_holders(id2_db, '600305', ['2025-12-31'])
finally:
    collect.akshare_em.fetch_top_holders = _o_top
id2_db.commit()
lisi = id2_db.execute("SELECT holder_id, id_basis FROM shareholders WHERE current_name='李四'").fetchall()
hx = id2_db.execute("SELECT holder_id FROM shareholders WHERE current_name='华夏基金管理有限公司'").fetchall()
links2 = id2_db.execute("SELECT * FROM shareholder_identity_links WHERE basis='same_name_cross_company'").fetchall()
check('P1-8 同名自然人跨公司键含公司代码（不自动合并）并写 manual_pending 候选',
      len(lisi) == 2 and len({r['holder_id'] for r in lisi}) == 2
      and len(links2) == 1 and links2[0]['status'] == 'manual_pending')
check('P1-8 同名机构按名称归一（同一 holder_id）', len(hx) == 1)
id2_db.close()

# --- P2-1 重述版缺 update_date：有旧版选旧版；仅重述版标 partial ---
rst2_db = _newdb('restated_noupdate.db')
_ins_fr(rst2_db, '600108', '2023-12-31', '2024-03-27', '2024-03-27', 100.0, dv=1, fetched='2024-04-01 09:00:00')
_ins_fr(rst2_db, '600108', '2023-12-31', '2024-03-27', None, 10.0, dv=2, is_restated=1,
        fetched='2026-01-10 09:00:00', srid='2023-12-31|rst')
_ins_fr(rst2_db, '600109', '2023-12-31', '2024-03-27', None, 10.0, dv=2, is_restated=1,
        fetched='2026-01-10 09:00:00', srid='2023-12-31|rst')
rst2_db.commit()
nr1 = timegate.select(rst2_db, 'financial_reports', '600108', '2026-12-31', 'public_information', '2023-12-31')
nr2 = timegate.select(rst2_db, 'financial_reports', '600109', '2026-12-31', 'public_information', '2023-12-31')
check('P2-1 重述版缺 update_date 且有旧版：选旧版且不标重述',
      nr1['status'] == 'ok' and _json.loads(nr1['chosen']['items_json'])['NETPROFIT'] == 100.0
      and not nr1.get('restated_after_as_of'))
check('P2-1 仅有缺 update_date 的重述版：标 restated_after_as_of',
      nr2['status'] == 'ok' and nr2.get('restated_after_as_of') is True
      and _json.loads(nr2['chosen']['items_json'])['NETPROFIT'] == 10.0)
rst2_db.close()

# --- P2-11 身份候选去重（同一对身份不重复写） ---
cand_db = _newdb('cand.db')
c1 = normalize.record_identity_candidate(cand_db, 'h_a', 'h_b', 'same_name_cross_company', {'x': 1})
c2 = normalize.record_identity_candidate(cand_db, 'h_a', 'h_b', 'same_name_cross_company', {'x': 2})
n_cand = cand_db.execute('SELECT COUNT(*) FROM shareholder_identity_links').fetchone()[0]
check('P2-11 同一对身份候选只保留一条', c1 == c2 and n_cand == 1)
cand_db.close()

# --- P2-6 conflicts CLI 校验与缺库报错 ---
from fundamentals import conflicts as _conflicts
cli_db = _newdb('cli_conf.db')
_cid = store.record_conflict(cli_db, {
    'code': '600401', 'dataset': 'd', 'period_key': '2025-01-01', 'raw_id_a': 'a', 'raw_id_b': 'b',
    'conflict_type': 'value_differ', 'field_diffs_json': '{}'})
cli_db.commit()
cli_db.close()
_buf = io.StringIO()
with redirect_stdout(_buf):
    rc1 = _conflicts.main(['--conflict-id', _cid, '--status', 'resolved_by_authority', '--verified-by', 'r',
                           '--db', os.path.join(TMP, 'cli_conf.db')])
    rc2 = _conflicts.main(['--conflict-id', _cid, '--status', 'manual_confirmed',
                           '--db', os.path.join(TMP, 'cli_conf.db')])
    rc3 = _conflicts.main(['--conflict-id', _cid, '--status', 'manual_confirmed', '--verified-by', 'r',
                           '--db', os.path.join(TMP, 'cli_conf.db')])
    missing_cli = os.path.join(TMP, 'no_such_cli.db')
    rc4 = _conflicts.main(['--conflict-id', _cid, '--status', 'manual_confirmed', '--verified-by', 'r',
                           '--db', missing_cli])
check('P2-6 conflicts CLI：依据/核对人必填，缺库报错不建空库',
      rc1 == 2 and rc2 == 2 and rc3 == 0 and rc4 == 1 and not os.path.exists(missing_cli),
      '%s/%s/%s/%s' % (rc1, rc2, rc3, rc4))

# --- P2-9 巨潮核对失败时 CLI 打印错误 ---
_orig_run = collect.run
_buf2 = io.StringIO()
collect.run = lambda *a, **k: {'code': '601808', 'targets': ['2025-12-31'], 'statements': {},
                               'verify': {'error': 'cninfo down', 'total': 1, 'matched': 0, 'adopted': 0,
                                          'conflicts': 0, 'missing': []},
                               'cross_check': {'error': 'baostock down', 'checked': 0, 'conflicts': 0,
                                               'inserted': 0}}
try:
    with redirect_stdout(_buf2):
        collect.main(['--code', '601808'])
finally:
    collect.run = _orig_run
out2 = _buf2.getvalue()
check('P2-9 核对失败时 CLI 打印失败原因而非「缺失 无」',
      '巨潮核对失败：cninfo down' in out2 and '缺失 无' not in out2 and 'BaoStock 交叉校验失败' in out2)

# --- 重复采集幂等：事实/采用/事件数量不异常增加 ---
rep_db = _newdb('repeat_collect.db')
_ins_fr(rep_db, '600501', '2025-12-31', '2026-03-27', '2026-03-27', 90.0, rtype='年报')
rep_db.commit()
_o_top2 = collect.akshare_em.fetch_top_holders
_o_tx2 = collect.akshare_em.fetch_holder_transactions
collect.akshare_em.fetch_top_holders = _fake_top
collect.akshare_em.fetch_holder_transactions = lambda code: _RB(
    source_id='akshare_em:stock_share_hold_change_sse', dataset='shareholder_transactions',
    rows=[{'变动日期': '2025-11-05', '姓名': '张三', '职务': '董事', '变动数': -1000.0,
           '变动平均价格': 10.0, '填报日期': '2025-11-07', '货币种类': 'CNY'},
          {'变动日期': '2025-11-05', '姓名': '张三', '职务': '董事', '变动数': -1000.0,
           '变动平均价格': 11.0, '填报日期': '2025-11-07', '货币种类': 'CNY'}],
    endpoint='x', params={'symbol': code})
try:
    t1 = collect.collect_top_holders(rep_db, '600501', ['2025-12-31'])
    t2 = collect.collect_top_holders(rep_db, '600501', ['2025-12-31'])
    x1 = collect.collect_holder_transactions(rep_db, '600501')
    x2 = collect.collect_holder_transactions(rep_db, '600501')
    rep_db.commit()
finally:
    collect.akshare_em.fetch_top_holders = _o_top2
    collect.akshare_em.fetch_holder_transactions = _o_tx2
nf_h = rep_db.execute("SELECT COUNT(*) FROM shareholder_holdings WHERE code='600501'").fetchone()[0]
nf_t = rep_db.execute("SELECT COUNT(*) FROM shareholder_transactions WHERE code='600501'").fetchone()[0]
na_h = rep_db.execute("SELECT COUNT(*) FROM adopted_records WHERE code='600501' "
                      "AND dataset LIKE 'shareholder_holdings:%'").fetchone()[0]
na_t = rep_db.execute("SELECT COUNT(*) FROM adopted_records WHERE code='600501' "
                      "AND dataset LIKE 'shareholder_transactions:%'").fetchone()[0]
check('P1-2 同日同人同向同股数不同价 → 两笔独立事件；重复采集不新增',
      x1['rows'] == 2 and x2['rows'] == 0 and nf_t == 2 and na_t == 2,
      '%s/%s facts=%d adopt=%d' % (x1['rows'], x2['rows'], nf_t, na_t))
check('P0-1 十大股东重复采集事实/采用数量稳定',
      t1['rows'] == 2 and t2['rows'] == 0 and nf_h == 2 and na_h == 2,
      '%s/%s facts=%d adopt=%d' % (t1['rows'], t2['rows'], nf_h, na_h))
rep_db.close()

# --- 旧库升级：git archive 5b94cf0 / 8fa412b 各建库后用新代码升级 ---
_OLD_SCRIPT = r"""
import sys, json
sys.path.insert(0, sys.argv[1])
from fundamentals import store
db = sys.argv[2]
c = store.init_db(db)
code = '600601'
raw_row = {'REPORT_DATE': '2024-12-31', 'REPORT_TYPE': '年报', 'NOTICE_DATE': '2025-03-27',
           'UPDATE_DATE': '2025-03-27', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0,
           'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 100.0, 'TOTAL_PROFIT': 100.0,
           'NETPROFIT': 90.0, 'PARENT_NETPROFIT': 80.0}
chash = store.content_hash(raw_row)
sid = 'akshare_em:stock_profit_sheet_by_report_em'
rid = store.raw_id_for(sid, 'income', code, '2024-12-31', '2024-12-31|2025-03-27', '2025-03-27', chash)
c.execute("INSERT INTO raw_records (raw_id, source_id, provider_key, dataset, code, period_key, "
          "source_record_id, raw_version, content_hash, raw_json, fetched_at, announce_date, "
          "announce_date_status, quality_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (rid, sid, 'akshare_em', 'income', code, '2024-12-31', '2024-12-31|2025-03-27', '2025-03-27',
           chash, json.dumps(raw_row, ensure_ascii=False), '2025-03-28 09:00:00', '2025-03-27', 'known', 'ok'))
c.execute("INSERT INTO financial_reports (code, report_period, report_type, statement_type, items_json, "
          "source_id, source_record_id, raw_version, raw_ref, data_version, normalize_version, fetched_at, "
          "is_restated, announce_date, announce_date_status, quality_status) VALUES "
          "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (code, '2024-12-31', 'FY', 'income', json.dumps(raw_row, ensure_ascii=False), sid,
           '2024-12-31|2025-03-27', '2025-03-27', rid, 1, 'norm-1.0', '2025-03-28 09:00:00', 0,
           '2025-03-27', 'known', 'ok'))
store.insert_fact = None
c.execute("INSERT INTO shareholder_holdings (code, holder_id, report_period, shares, ratio, rank, "
          "name_as_reported, source_id, source_record_id, provider_key, raw_ref, raw_version, data_version, "
          "normalize_version, fetched_at, is_restated, announce_date, announce_date_status, quality_status) "
          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (code, 'h_leg', '2025-12-31', 100.0, 1.0, 3, '旧股东', 'akshare_em:test', 'r_leg', 'akshare_em',
           'r_leg', '', 1, 'norm-1.0', '2026-01-01 09:00:00', 0, '2026-03-27', 'known', 'ok'))
for ds, pk, ref in ((sys.argv[3], '2025-12-31', 'r_leg'), ('financial_reports:income', '2024-12-31', rid)):
    store.insert_adopted(c, {'adopted_id': 'adopt_%s' % ds[:6], 'code': code, 'dataset': ds,
        'period_key': pk, 'as_of': '2026-04-01', 'adoption_rule_version': 'adopt-1.1',
        'chosen_raw_ref': ref, 'adoption_basis': 'priority_rule', 'confidence': 0.9, 'status': 'adopted',
        'adopted_by': 'cli:collect', 'adopted_at': '2026-04-01 10:00:00',
        'announce_date': '2025-03-27' if pk == '2024-12-31' else '2026-03-27'})
c.commit()
c.close()
print('OLD_DB_OK', db)
"""


def _build_old_db(commit, tag, dataset_key):
    old_dir = os.path.join(TMP, 'old_' + tag)
    os.makedirs(old_dir, exist_ok=True)
    arch = subprocess.run(['git', '-C', ROOT, 'archive', commit], capture_output=True)
    if arch.returncode != 0:
        return None, None
    tar_path = os.path.join(TMP, 'old_%s.tar' % tag)
    with open(tar_path, 'wb') as f:
        f.write(arch.stdout)
    with tarfile.open(tar_path) as tf:
        tf.extractall(old_dir)
    dbp = os.path.join(TMP, 'old_%s.db' % tag)
    sc = os.path.join(TMP, 'old_%s.py' % tag)
    with open(sc, 'w', encoding='utf-8') as f:
        f.write(_OLD_SCRIPT)
    r = subprocess.run([sys.executable, sc, old_dir, dbp, dataset_key], capture_output=True, text=True)
    if r.returncode != 0:
        print('OLD_BUILD_ERR', tag, r.stdout[-300:], r.stderr[-300:])
        return None, None
    return dbp, old_dir


for _commit, _tag, _key in (('5b94cf0', '5b94cf0', 'shareholder_holdings:h_leg'),
                            ('8fa412b', '8fa412b', 'shareholder_holdings:h_leg:3')):
    _dbp, _odir = _build_old_db(_commit, _tag, _key)
    if _dbp is None:
        check('旧库升级(%s) 构建旧库' % _tag, False, 'git archive 或旧代码执行失败')
        continue
    _pre = sqlite3.connect(_dbp)
    _pre_counts = {t: _pre.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0]
                   for t in ('adopted_records', 'financial_reports', 'shareholder_holdings')}
    _pre.close()
    _nc = store.init_db(_dbp)
    _post_counts = {t: _nc.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0] for t in _pre_counts}
    _sql = _nc.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='adopted_records'").fetchone()[0]
    _idx = {r[0] for r in _nc.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    _trg = {r[0] for r in _nc.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    _sk_hold = timegate.select_many(_nc, 'shareholder_holdings', '600601', '2026-12-31', 'system_known')
    _pi_fr = timegate.select(_nc, 'financial_reports', '600601', '2026-12-31', 'public_information', '2024-12-31')
    _sk_fr = timegate.select(_nc, 'financial_reports', '600601', '2026-12-31', 'system_known', '2024-12-31')
    _nc.close()
    _nc2 = store.init_db(_dbp)
    _again = {t: _nc2.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0] for t in _pre_counts}
    _nc2.close()
    check('旧库升级(%s)：行数保留/索引触发器重建/旧指针 PI+SK 可用/重复打开稳定' % _tag,
          _pre_counts == _post_counts == _again and 'chosen_raw_ref' in _sql.split('UNIQUE')[1]
          and 'idx_adopted_biz' in _idx and 'trg_adopted_records_no_update' in _trg
          and len(_sk_hold) == 1 and _sk_hold[0]['status'] == 'ok'
          and _pi_fr['status'] == 'ok' and _sk_fr['status'] == 'ok',
          '%s hold=%s pi=%s sk=%s' % (_post_counts, _sk_hold[0]['status'] if _sk_hold else None,
                                      _pi_fr['status'], _sk_fr['status']))

# 旧库（5b94cf0）迁移中途中断 → 恢复
_db5, _ = _build_old_db('5b94cf0', '5b94cf0_int', 'shareholder_holdings:h_leg')
if _db5:
    _x = sqlite3.connect(_db5)
    for _t in _x.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='adopted_records'").fetchall():
        _x.execute('DROP TRIGGER IF EXISTS "%s"' % _t[0])
    _x.execute('ALTER TABLE adopted_records RENAME TO adopted_records_old')
    _x.execute("""CREATE TABLE adopted_records (adopted_id TEXT PRIMARY KEY, code TEXT NOT NULL,
dataset TEXT NOT NULL, period_key TEXT NOT NULL, as_of TEXT NOT NULL, adoption_rule_version TEXT NOT NULL,
chosen_raw_ref TEXT NOT NULL, chosen_fact_pk TEXT, candidate_raw_refs_json TEXT, authority_ref TEXT,
adoption_basis TEXT NOT NULL, confidence REAL, status TEXT NOT NULL, adopted_by TEXT, adopted_at TEXT NOT NULL,
announce_date TEXT, valid_from TEXT, valid_to TEXT,
UNIQUE (code, dataset, period_key, as_of, adoption_rule_version));""")
    _x.commit()
    _x.close()
    _r = store.init_db(_db5)
    _cnt = _r.execute('SELECT COUNT(*) FROM adopted_records').fetchone()[0]
    _tabs = {r[0] for r in _r.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    _r.close()
    check('旧库迁移中断（改名后中断）：启动恢复残留 adopted_records_old 且历史行不丢',
          _cnt == 2 and 'adopted_records_old' not in _tabs, 'cnt=%d' % _cnt)
else:
    check('旧库迁移中断恢复', False, '构建失败')


# ---------- P1-10 版本筛选按来源分别做，东财重述版不得被低优先级来源顶替 ----------
_p10_dir = tempfile.mkdtemp(prefix='fund_p1_10_')
_p10_db = os.path.join(_p10_dir, 'p10.db')
_p10 = store.init_db(_p10_db)
registry.register_all(_p10)


def _p10_row(sid, rid, items, announce, update, fetched, restated=0):
    _p10.execute(
        'INSERT INTO financial_reports '
        '(code, report_period, report_type, statement_type, currency, update_date, items_json, '
        'source_id, provider_key, fetch_run_id, raw_ref, raw_version, data_version, normalize_version, '
        'fetched_at, is_restated, quality_status, announce_date, announce_date_status, adopted_id) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        ('601808', '2024-12-31', '年报', 'income', 'CNY', update,
         json.dumps(items, ensure_ascii=False, sort_keys=True),
         sid, sid.split(':')[0], 'run1', rid, update, 1, 'test-norm', fetched,
         restated, 'ok', announce, 'known', None))


_core = {'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_INCOME': 1000.0, 'TOTAL_PROFIT': 120.0}
_p10_row(AK_INC, 'raw|em|restated|2024', dict(_core, PARENT_NETPROFIT=90.0),
         '2025-03-26', '2026-12-20', '2026-03-26 09:00:00', 1)
_p10_row(BS_INC, 'raw|bs|2024', _core,
         '2025-03-26', '2025-03-26', '2025-03-26 09:00:00', 0)
_p10.execute(
    'INSERT INTO adopted_records (adopted_id, code, dataset, period_key, as_of, adoption_rule_version, '
    'chosen_raw_ref, adoption_basis, confidence, status, adopted_by, adopted_at, announce_date) '
    'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
    (store.new_id('adopt'), '601808', 'financial_reports:income', '2024-12-31', '2026-03-26',
     'adopt-1.0', 'raw|em|restated|2024', 'priority_rule', 1.0, 'adopted', 'auto',
     '2026-03-26 10:00:00', '2025-03-26'))
_p10.commit()
for _mode in ('public_information', 'system_known'):
    _sel = timegate.select(_p10, 'financial_reports', '601808', '2026-11-30', _mode, '2024-12-31')
    check('P1-10 %s 东财重述版按来源分别筛选后胜出并标 restated_after_as_of' % _mode,
          (_sel.get('chosen') or {}).get('source_id') == AK_INC
          and bool(_sel.get('restated_after_as_of')) and _sel.get('status') == 'ok',
          '%s / %s / restated=%s' % (_sel.get('status'),
                                     (_sel.get('chosen') or {}).get('source_id'),
                                     _sel.get('restated_after_as_of')))
_p10.close()
shutil.rmtree(_p10_dir, ignore_errors=True)

if _ORIG_FUND_DB_PATH is None:
    os.environ.pop('FUND_DB_PATH', None)
else:
    os.environ['FUND_DB_PATH'] = _ORIG_FUND_DB_PATH
shutil.rmtree(TMP, ignore_errors=True)
print('\n单元测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
