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

from fundamentals import normalize, store, timegate  # noqa: E402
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

shutil.rmtree(TMP, ignore_errors=True)
print('\n单元测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
