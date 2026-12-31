"""阶段六综合评分与联动研究面板测试（独立临时库，不触碰生产库与 K 线网络）。

用法：python tests/fundamentals_stage6_test.py
覆盖：权重防重复计分、缺失不当 0、动态权重重算、覆盖率门槛、冲突排除、
双模式历史隔离、只追加落库、bar_end 截断与 400、research_only、缠论只读桥接。
"""
import copy
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fundamentals import api, coverage, link, score, store, timegate  # noqa: E402
from fundamentals.sources import registry  # noqa: E402

PY = sys.executable
PASS, FAIL = 0, []


def check(name, cond, extra=''):
    global PASS
    if cond:
        PASS += 1
        print('PASS %-54s %s' % (name, extra))
    else:
        FAIL.append(name)
        print('FAIL %-54s %s' % (name, extra))


TMP = tempfile.mkdtemp(prefix='fund_stage6_')
DB = os.path.join(TMP, 'fundamentals.db')
SIDS = {'income': 'akshare_em:stock_profit_sheet_by_report_em',
        'balance': 'akshare_em:stock_balance_sheet_by_report_em',
        'cashflow': 'akshare_em:stock_cash_flow_sheet_by_report_em'}


def add_report(conn, code, period, stmt, items, announce, fetched='2026-01-10 09:00:00',
               adopted_at='2026-01-12 10:00:00', manual=True, source_id=None, rid=None):
    sid = source_id or SIDS[stmt]
    rid = rid or ('raw|%s|%s|%s' % (code, period, stmt))
    conn.execute(
        'INSERT INTO financial_reports '
        '(code, report_period, report_type, statement_type, currency, update_date, items_json, '
        'source_id, provider_key, fetch_run_id, raw_ref, raw_version, data_version, normalize_version, '
        'fetched_at, is_restated, quality_status, announce_date, announce_date_status, adopted_id) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (code, period, '年报' if period.endswith('12-31') else '季报', stmt, 'CNY', announce,
         json.dumps(items, ensure_ascii=False, sort_keys=True),
         sid, sid.split(':')[0], 'run1', rid, announce, 1, 'test-norm', fetched,
         0, 'ok', announce, 'known' if announce else 'missing', None))
    if manual and announce:
        conn.execute(
            'INSERT INTO adopted_records (adopted_id, code, dataset, period_key, as_of, '
            'adoption_rule_version, chosen_raw_ref, adoption_basis, confidence, status, '
            'adopted_by, adopted_at, announce_date) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (store.new_id('adopt'), code, 'financial_reports:' + stmt, period, adopted_at[:10],
             'adopt-manual-1.0' if manual else 'adopt-1.0', rid, 'authority', 1.0, 'adopted',
             'manual:test' if manual else 'auto', adopted_at, announce))
    conn.commit()
    return rid


def add_shareholder_count(conn, code, stat_date, holder_count, announce, manual=True):
    rid = 'raw|shc|%s|%s' % (code, stat_date)
    conn.execute(
        'INSERT INTO shareholder_counts (code, stat_date, holder_count, announce_date, '
        'announce_date_status, source_id, provider_key, raw_ref, fetched_at, quality_status) '
        'VALUES (?,?,?,?,?,?,?,?,?,?)',
        (code, stat_date, holder_count, announce, 'known',
         'akshare_em:stock_zh_a_gdhs_detail_em', 'akshare_em', rid,
         '2026-01-10 09:00:00', 'ok'))
    if manual:
        conn.execute(
            'INSERT INTO adopted_records (adopted_id, code, dataset, period_key, as_of, '
            'adoption_rule_version, chosen_raw_ref, adoption_basis, confidence, status, '
            'adopted_by, adopted_at, announce_date) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (store.new_id('adopt'), code, 'shareholder_counts', stat_date, '2026-01-12',
             'adopt-manual-1.0', rid, 'authority', 1.0, 'adopted',
             'manual:test', '2026-01-12 10:00:00', announce))
    conn.commit()


def make_items(period):
    y = int(period[:4])
    q = int(period[5:7])
    inc = {'TOTAL_OPERATE_INCOME': 1000.0 + y * 10 + q, 'OPERATE_INCOME': 1000.0 + y * 10 + q,
           'OPERATE_COST': 780.0, 'OPERATE_PROFIT': 150.0, 'TOTAL_PROFIT': 140.0, 'NETPROFIT': 110.0,
           'PARENT_NETPROFIT': 100.0, 'INCOME_TAX': 30.0, 'INTEREST_EXPENSE': 10.0}
    bal = {'TOTAL_ASSETS': 2000.0, 'TOTAL_LIABILITIES': 800.0, 'TOTAL_EQUITY': 1200.0,
           'TOTAL_PARENT_EQUITY': 1150.0, 'MONETARYFUNDS': 300.0, 'SHARE_CAPITAL': 100.0,
           'TOTAL_CURRENT_ASSETS': 700.0, 'TOTAL_CURRENT_LIAB': 450.0,
           'INVENTORY': 100.0, 'ACCOUNTS_RECE': 120.0,
           'SHORT_LOAN': 100.0, 'LONG_LOAN': 200.0, 'MINORITY_EQUITY': 50.0}
    cf = {'NETCASH_OPERATE': 130.0, 'NETCASH_INVEST': -90.0, 'NETCASH_FINANCE': -20.0,
          'END_CCE': 310.0, 'CONSTRUCT_LONG_ASSET': 80.0, 'FA_IR_DEPR': 50.0}
    return {'income': inc, 'balance': bal, 'cashflow': cf}


conn = store.init_db(DB)
registry.register_all(conn)
for period in coverage._quarter_ends('2021-12-31', date(2026, 9, 30)):
    ann = (coverage.disclosure_deadline(period) - timedelta(days=3)).strftime('%Y-%m-%d')
    if ann > '2026-12-31':
        continue
    for stmt, items in make_items(period).items():
        add_report(conn, '601808', period, stmt, items, ann)
for i, d in enumerate(('2025-03-31', '2025-06-30', '2025-09-30', '2025-12-31',
                       '2026-03-31', '2026-06-30', '2026-09-30')):
    ann = (date.fromisoformat(d) + timedelta(days=20)).strftime('%Y-%m-%d')
    add_shareholder_count(conn, '601808', d, 120000 - i * 500, ann)

CFG = copy.deepcopy(score.load_config())
# 评分测试裁剪股东覆盖域至实际采集模块（覆盖率分母规则本身由 unit_test 覆盖）
CFG['coverage_modules']['shareholder'] = ['shareholder_count', 'institutional']

# ---------- 1. 规则与覆盖率门禁 ----------
check('评分规则合计 100 分且含去重策略',
      abs(sum(float(g['max']) for g in CFG['groups']) - 100.0) < 1e-6
      and bool(CFG['dedup_policy']['rule']) and float(CFG['min_verified_coverage']) == 0.6)
sres = score.compute_score(conn, '601808', '2026-12-31', 'public_information', config=CFG)
dcov = score._domain_coverage(sres['data_coverage'], 'financial', CFG)
check('已核验财务覆盖率达 1.0', dcov['overall'] == 1.0, str(dcov['overall']))
check('通过门禁时输出综合总分与分项', sres['total_score'] is not None
      and sres['total_score_status'] == 'scored'
      and len(sres['module_scores']) == 6
      and all(x in sres for x in ('weights', 'raw_indicators', 'data_coverage')),
      'total=%s' % sres['total_score'])

# ---------- 2. 权重防重复计分（杜邦/利润率/杠杆/周转同族互斥） ----------
ri = sres['raw_indicators']
dedup = {x['key']: x for x in sres['excluded_items'] if x.get('excluded_by_dedup')}
check('同族仅计最高优先级项（roe / roa）',
      ri['roe']['status'] == 'scored' and ri['roa']['status'] == 'excluded_by_dedup'
      and 'roa' in dedup, 'roe=%s roa=%s' % (ri['roe']['status'], ri['roa']['status']))
check('利润率同族去重（gross_margin / net_margin）',
      ri['gross_margin']['status'] == 'scored' and ri['net_margin']['status'] == 'excluded_by_dedup')
check('杠杆同族去重（debt_ratio / equity_multiplier）',
      ri['debt_ratio']['status'] == 'scored' and ri['equity_multiplier']['status'] == 'excluded_by_dedup')
check('周转同族去重（asset_turnover / inventory_turnover）',
      ri['asset_turnover']['status'] == 'scored' and ri['inventory_turnover']['status'] == 'excluded_by_dedup')
eff_sum = sum(v for v in sres['weights']['effective'].values() if v is not None)
check('启用组有效权重重算合计为 100', abs(eff_sum - 100.0) < 0.01, str(round(eff_sum, 4)))
enabled_eff_max = sum(v['effective_max'] for v in sres['module_scores'].values() if v['enabled'])
check('启用组有效满分合计为 100（无可用项的估值组禁用不占权重）',
      abs(enabled_eff_max - 100.0) < 0.001 and abs(sres['effective_max_total'] - 90.0) < 1e-6,
      '%s / %s' % (enabled_eff_max, sres['effective_max_total']))

# ---------- 3. 缺失不当 0 + 动态权重重算 ----------
missing_cfg = copy.deepcopy(CFG)
# 移除 revenue_yoy 的行业阈值，模拟该项不适用/无阈值（不得当 0 分）
missing_cfg['profiles']['oilfield_services']['bands'].pop('revenue_yoy', None)
s2 = score.compute_score(conn, '601808', '2026-12-31', 'public_information', config=missing_cfg)
check('缺项被 excluded 不当 0、不当缺失',
      any(x['key'] == 'revenue_yoy' for x in s2['excluded_items'])
      and all(v['status'] != 'scored' or v['value'] is not None
              for v in s2['raw_indicators'].values()))
check('组内缺项后动态重算权重（合计仍 100）',
      abs(sum(v for v in s2['weights']['effective'].values() if v is not None) - 100.0) < 0.01
      and s2['weights']['effective']['parent_net_profit_yoy'] > sres['weights']['effective']['parent_net_profit_yoy'],
      '%s -> %s' % (sres['weights']['effective']['parent_net_profit_yoy'],
                    s2['weights']['effective']['parent_net_profit_yoy']))

# ---------- 4. 未核验与冲突门禁 ----------
DB3 = os.path.join(TMP, 'unverified.db')
c3 = store.init_db(DB3)
registry.register_all(c3)
for stmt, items in make_items('2025-12-31').items():
    add_report(c3, '601808', '2025-12-31', stmt, items, '2026-03-24', manual=False)
unver = score.compute_score(c3, '601808', '2026-12-31', 'public_information', config=CFG)
check('默认口径下未人工核对财务字段不进覆盖率分子',
      unver['data_coverage']['by_module']['financial']['overall'] == 0.0
      and unver['total_score'] is None and unver['total_score_status'] == 'insufficient_data')
check('数据不足时禁用模块并说明原因',
      all(not v['enabled'] and v['status'] == '数据不足' for v in unver['module_scores'].values())
      and all('覆盖率' in (v['reason'] or '') for v in unver['module_scores'].values()))
c3.close()
# 构造人工 authority 之后出现的同源更新版本（新公告更正，未核对 → 未决冲突）
add_report(conn, '601808', '2025-12-31', 'income',
           dict(make_items('2025-12-31')['income'], TOTAL_OPERATE_INCOME=9999.0),
           '2026-04-29', source_id=SIDS['income'], rid='raw|newer|2025', manual=False)
sconf = score.compute_score(conn, '601808', '2026-12-31', 'public_information', config=CFG)
check('未决冲突不输出总分且标数据存在差异',
      sconf['total_score'] is None and sconf['data_quality']['quality'] == 'conflict'
      and sconf['disclosure_status'] == '数据存在差异')

# ---------- 5. 双模式历史隔离（2024 公告 / 2026 采集） ----------
DB2 = os.path.join(TMP, 'timegate.db')
c2 = store.init_db(DB2)
registry.register_all(c2)
add_report(c2, '601808', '2024-12-31', 'income', make_items('2024-12-31')['income'],
           '2025-03-27', fetched='2026-01-10 09:00:00', adopted_at='2026-01-12 10:00:00')
pi = score.compute_score(c2, '601808', '2025-06-30', 'public_information')
sk = score.compute_score(c2, '601808', '2025-06-30', 'system_known')
check('2024 公告 2026 采集：PI 可见 / SK 不可见',
      pi['data_quality']['metrics_period'] == '2024-12-31'
      and sk['data_quality']['metrics_period'] is None)
c2.close()

# ---------- 6. 只追加落库 ----------
ih = timegate.input_hash('601808', '2026-12-31', 'public_information',
                         params={'view': 'score'},
                         rule_version=sres['rule_version'],
                         coverage_rule_version=sres['coverage_rule_version'],
                         formula_version=score.FORMULA_VERSION)
p1 = score.persist(conn, '601808', '2026-12-31', sres, ih)
p2 = score.persist(conn, '601808', '2026-12-31', sres, ih)
cnt = conn.execute('SELECT count(*) FROM fundamental_scores').fetchone()[0]
check('评分落库幂等且只追加', p1['created'] is True and p2['created'] is False and cnt == 1)
blocked = False
try:
    conn.execute('UPDATE fundamental_scores SET total_score=0')
except sqlite3.Error:
    blocked = True
check('fundamental_scores UPDATE 被只追加触发器阻断', blocked)

# ---------- 7. API 统一包络与参数校验 ----------
def call_api(path, params=None):
    q = urlparse(path)
    p = dict(parse_qs(q.query))
    p.update({k: [str(v)] for k, v in (params or {}).items()})
    class U:
        pass
    u = U(); u.path = q.path; u.query = '&'.join('%s=%s' % (k, v[0]) for k, v in p.items())
    sent = []
    api.handle(u, lambda k, d='': (p.get(k) or [d])[0], lambda obj, code=200: sent.append((code, obj)))
    return sent

sc_api = call_api('/api/fund/score', {'code': '601808', 'as_of': '2026-12-31'})
check('/api/fund/score 统一包络含分项/权重/覆盖率/版本',
      len(sc_api) == 1 and sc_api[0][0] == 200
      and all(k in sc_api[0][1]['data'] for k in ('module_scores', 'weights', 'raw_indicators', 'data_coverage'))
      and sc_api[0][1]['meta']['rule_version'] == score.RULE_VERSION
      and sc_api[0][1]['meta']['input_hash'])
for params, label in [
    ({'code': '601808', 'as_of': '2026-06-30', 'bar_end': '2026-07-01'}, 'bar_end>as_of'),
    ({'code': '601808', 'as_of': '2026-12-31', 'market': '9'}, '非法 market'),
    ({'code': '601808', 'as_of': '2026-12-31', 'chan': 'yes'}, '非法 chan'),
    ({'code': '601808', 'as_of': '2026-12-31', 'period': 'abc'}, '非法 period'),
]:
    r = call_api('/api/fund/link', params)
    check('/api/fund/link %s → 400' % label, r[0][0] == 400 and r[0][1]['ok'] is False)

# ---------- 8. 联动面板：bar_end 截断、研究信息声明、一致性/背离规则 ----------
class FakeServer:
    HIST_PERIOD_NAME = {'4': '日'}

    @staticmethod
    def get_kline(code, market, period, dsrc, fq):
        bars = []
        start = date(2025, 1, 2)
        px = 10.0
        for i in range(400):
            px += 0.02 if i < 200 else -0.015
            bars.append({'d': (start + timedelta(days=i)).strftime('%Y-%m-%d'),
                         'o': px, 'h': px + 0.2, 'l': px - 0.2, 'c': px, 'v': 1000.0 + i})
        return bars, '测试股票', 'fake'

orig_server = link._server_module
link._server_module = lambda: FakeServer
link._TECH_CACHE.clear()
try:
    lk1 = link.build_link(conn, '601808', '2026-12-31', 'public_information',
                          '4', '1', '2026-12-31', use_chan=False)
    lk2 = link.build_link(conn, '601808', '2026-12-31', 'public_information',
                          '4', '1', '2025-06-30', use_chan=False)
    t1, t2 = lk1['technical'], lk2['technical']
    check('bar_end 严格截断 K 线（不越界、无未来数据）',
          t1['available'] and t2['available']
          and t2['actual_last_bar'] <= '2025-06-30'
          and t2['features']['bar_count'] < t1['features']['bar_count']
          and t1['bar_end'] == '2026-12-31' and lk1['as_of'] == lk1['bar_end'],
          '%s vs %s' % (t1['features']['bar_count'], t2['features']['bar_count']))
    check('联动结果声明研究信息且不覆盖缠论信号',
          lk1['agreement']['research_only'] is True
          and lk1['agreement']['does_not_override_chan_signals'] is True
          and lk1['technical']['does_not_override_chan_signals'] is True)
    lcfg = link.load_config()
    base_sres = {'total_score_status': 'scored', 'total_score': 66.0,
                 'raw_indicators': {'roe': {'status': 'scored', 'value': 15.0, 'normalized_score': 0.85},
                                    'revenue_yoy': {'status': 'scored', 'value': 15.0, 'normalized_score': 0.8},
                                    'parent_net_profit_yoy': {'status': 'scored', 'value': 15.0, 'normalized_score': 0.8},
                                    'ocf_to_net_profit': {'status': 'scored', 'value': 1.0, 'normalized_score': 0.75},
                                    'debt_ratio': {'status': 'scored', 'value': 40.0}}}
    st = link._fundamental_stance(base_sres, lcfg)['stance']
    check('基本面方向判定（强）', st == 'positive', st)
    pair = lambda a, b: (lcfg.get('agreement') or {}).get('%s+%s' % (a, b), {}).get('status')
    check('一致性/背离规则覆盖关键组合',
          pair('positive', 'up') == 'consistent' and pair('negative', 'down') == 'consistent'
          and pair('positive', 'down') == 'divergent' and pair('negative', 'up') == 'divergent')
    lk_conflict = link.build_link(conn, '601808', '2026-12-31', 'public_information',
                                  '4', '1', '2026-12-31', use_chan=False)
    check('冲突时不生成一致性结论',
          lk_conflict['agreement']['status'] == 'insufficient'
          and '冲突' in lk_conflict['agreement']['reason'])
finally:
    link._server_module = orig_server
    link._TECH_CACHE.clear()

# ---------- 9. 只读缠论桥接脚本可用（不依赖外部 8446 文件） ----------
bars = [{'d': (date(2025, 1, 2) + timedelta(days=i)).strftime('%Y-%m-%d'),
         'o': 10 + (i % 7) * 0.1, 'h': 10.5 + (i % 7) * 0.1,
         'l': 9.5 + (i % 7) * 0.1, 'c': 10 + (i % 7) * 0.1, 'v': 1000.0}
        for i in range(120)]
ch = link._chan_reference(bars, '601808', '测试', '4', '日', 1)
check('只读缠论桥接可用且标 research_only',
      ch.get('available') is True and ch.get('research_only') is True
      and ch.get('does_not_override_chan_signals') is True and ch.get('algoVersion'),
      str(ch.get('algoVersion') or ch.get('reason')))

check('PENDING_STAGE 不含 score/link',
      'score' not in api.PENDING_STAGE and 'link' not in api.PENDING_STAGE)
check('阶段六规则配置可加载', bool(score.load_config()['rule_version'])
      and bool(link.load_config()['rule_version']))

conn.close()
shutil.rmtree(TMP, ignore_errors=True)
print('\n阶段六测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
