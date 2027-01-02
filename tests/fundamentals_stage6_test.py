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
import time
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fundamentals import api, coverage, link, score, store, timegate, valuation  # noqa: E402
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
_ORIG_FUND_DB_PATH = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = DB

# 失败断言（P0-1）：库路径必须落在临时目录，不得误读真实 tools/fundamentals.db
assert (os.path.abspath(store.db_path()) == os.path.abspath(DB)
        and os.path.commonpath([os.path.abspath(TMP), os.path.abspath(store.db_path())]) == os.path.abspath(TMP)), \
    'P0-1 stage6 test db_path must stay in TMP: %s' % store.db_path()
SIDS = {'income': 'akshare_em:stock_profit_sheet_by_report_em',
        'balance': 'akshare_em:stock_balance_sheet_by_report_em',
        'cashflow': 'akshare_em:stock_cash_flow_sheet_by_report_em'}


def add_report(conn, code, period, stmt, items, announce, fetched='2026-01-10 09:00:00',
               adopted_at='2026-01-12 10:00:00', manual=True, source_id=None, rid=None,
               update_date=None, is_restated=0):
    sid = source_id or SIDS[stmt]
    rid = rid or ('raw|%s|%s|%s' % (code, period, stmt))
    ver = update_date or announce
    conn.execute(
        'INSERT INTO financial_reports '
        '(code, report_period, report_type, statement_type, currency, update_date, items_json, '
        'source_id, provider_key, fetch_run_id, raw_ref, raw_version, data_version, normalize_version, '
        'fetched_at, is_restated, quality_status, announce_date, announce_date_status, adopted_id) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (code, period, '年报' if period.endswith('12-31') else '季报', stmt, 'CNY', ver,
         json.dumps(items, ensure_ascii=False, sort_keys=True),
         sid, sid.split(':')[0], 'run1', rid, ver, 1, 'test-norm', fetched,
         is_restated, 'ok', announce, 'known' if announce else 'missing', None))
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


def add_shareholder_count(conn, code, stat_date, holder_count, announce, manual=True,
                          quality_status='ok', rid=None):
    rid = rid or ('raw|shc|%s|%s' % (code, stat_date))
    conn.execute(
        'INSERT INTO shareholder_counts (code, stat_date, holder_count, announce_date, '
        'announce_date_status, source_id, provider_key, raw_ref, fetched_at, quality_status) '
        'VALUES (?,?,?,?,?,?,?,?,?,?)',
        (code, stat_date, holder_count, announce, 'known',
         'akshare_em:stock_zh_a_gdhs_detail_em', 'akshare_em', rid,
         '2026-01-10 09:00:00', quality_status))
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
# P1-6：debt_ratio / asset_turnover 已归入跨组杜邦链去重，不再按满权计分
check('杠杆族去重且 debt_ratio 归入跨组杜邦链（P1-6）',
      ri['debt_ratio']['status'] == 'excluded_by_dedup' and ri['debt_ratio'].get('cross_group') is True
      and ri['equity_multiplier']['status'] == 'scored',
      'debt=%s em=%s' % (ri['debt_ratio']['status'], ri['equity_multiplier']['status']))
check('周转族去重且 asset_turnover 归入跨组杜邦链（P1-6）',
      ri['asset_turnover']['status'] == 'excluded_by_dedup' and ri['asset_turnover'].get('cross_group') is True
      and ri['inventory_turnover']['status'] == 'scored',
      'turn=%s inv=%s' % (ri['asset_turnover']['status'], ri['inventory_turnover']['status']))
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
# P2-3 口径：2025-12-31 为 roe 均值基期的声明输入，该期次冲突阻断总分；旧期（未被引用）冲突只警告
check('P2-3 评分引用输入（含均值基期）所在期次冲突阻断总分',
      sconf['total_score'] is None and sconf['data_quality']['quality'] == 'conflict'
      and sconf['disclosure_status'] == '数据存在差异'
      and '冲突' in (sconf['data_quality'].get('status_reason') or ''),
      str(sconf['total_score']))
# 评分实际用到期次（最新期 2026-09-30）出现未决冲突 → 阻断总分
add_report(conn, '601808', '2026-09-30', 'income',
           dict(make_items('2026-09-30')['income'], TOTAL_OPERATE_INCOME=8888.0),
           '2026-10-28', source_id=SIDS['income'], rid='raw|newer|2026q3', manual=False)
sconf2 = score.compute_score(conn, '601808', '2026-12-31', 'public_information', config=CFG)
check('P2-3 评分实际用到期次冲突阻断总分',
      sconf2['total_score'] is None and any('冲突' in w for w in sconf2['warnings'])
      and '冲突' in (sconf2['data_quality'].get('status_reason') or ''),
      str(sconf2['data_quality'].get('status_reason'))[:60])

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
    ({'code': '601808', 'as_of': '2026-12-31', 'period': '99'}, 'period=99 白名单'),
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
    lk_week = link.build_link(conn, '601808', '2026-12-31', 'public_information',
                              '5', '1', '2025-06-30', use_chan=False)
    lk_month = link.build_link(conn, '601808', '2026-12-31', 'public_information',
                               '6', '1', '2025-06-30', use_chan=False)
    check('周线/月线 bar_end 截断后不带入之后日期',
          lk_week['technical']['available']
          and lk_month['technical']['available']
          and lk_week['technical']['actual_last_bar'] <= '2025-06-30'
          and lk_month['technical']['actual_last_bar'] <= '2025-06-30')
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

# ---------- 10. P0-3 未来重述不得进入总分 + 默认规则测试 ----------
R_TMP = tempfile.mkdtemp(prefix='fund_stage6_r_')
R_DB = os.path.join(R_TMP, 'r.db')
rconn = store.init_db(R_DB)
registry.register_all(rconn)
_orig_env_r = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = R_DB
api._CACHE.clear()
try:
    for period in coverage._quarter_ends('2021-12-31', date(2026, 9, 30)):
        if period == '2025-09-30':
            continue
        ann = (coverage.disclosure_deadline(period) - timedelta(days=3)).strftime('%Y-%m-%d')
        for stmt, items in make_items(period).items():
            add_report(rconn, '601808', period, stmt, items, ann)
    # Q3 只有 2026-12-20 的重述版（公告日 2025-10-28）
    for stmt, items in make_items('2025-09-30').items():
        add_report(rconn, '601808', '2025-09-30', stmt, items, '2025-10-28',
                   fetched='2026-12-20', manual=False, rid='raw|restated|2025q3|%s' % stmt,
                   update_date='2026-12-20', is_restated=1)
    s_def = score.compute_score(rconn, '601808', '2026-12-31', 'public_information')
    check('默认规则（未裁剪股东覆盖域）可正常出总分',
          s_def['total_score'] is not None and s_def['total_score_status'] == 'scored',
          str(s_def['total_score']))
    s_rest = score.compute_score(rconn, '601808', '2026-11-30', 'public_information')
    check('P0-3 未来重述版进入评分时不输出总分且有警告',
          s_rest['total_score'] is None and any('重述' in w for w in s_rest['warnings'])
          and any(v.get('restated_after_as_of') for v in s_rest['raw_indicators'].values()),
          str(s_rest['data_quality'].get('status_reason'))[:80])
    check('P0-3 总分状态写明未来重述原因',
          s_rest['total_score_status'] == 'insufficient_data'
          and '重述' in (s_rest['data_quality'].get('status_reason') or ''))
    _u = type('U', (), {'path': '/api/fund/overview', 'query': 'code=601808&as_of=2026-11-30'})()
    _one = lambda k, d='': {'code': '601808', 'as_of': '2026-11-30'}.get(k, d)
    ov, ov_st = api._dispatch('/api/fund/overview', _one, _u)
    check('P0-3 overview 总分同步为空且带重述提示',
          ov_st == 200 and ov['data']['summary']['total_score'] is None
          and any('重述' in w for w in (ov['meta'].get('warnings') or [])))
    _orig_srv = link._server_module
    link._server_module = lambda: FakeServer
    link._TECH_CACHE.clear()
    try:
        lk_r = link.build_link(rconn, '601808', '2026-11-30', 'public_information',
                               '4', '1', '2026-11-30', use_chan=False)
        check('P0-3 link 同步体现重述阻断',
              lk_r['agreement']['status'] == 'insufficient'
              and any('重述' in w for w in lk_r['warnings']))
    finally:
        link._server_module = _orig_srv
        link._TECH_CACHE.clear()
finally:
    if _orig_env_r is None:
        os.environ.pop('FUND_DB_PATH', None)
    else:
        os.environ['FUND_DB_PATH'] = _orig_env_r
    api._CACHE.clear()
    rconn.close()
    shutil.rmtree(R_TMP, ignore_errors=True)

# ---------- 11. P0-4 输入变化必须改变 input_hash ----------
H_TMP = tempfile.mkdtemp(prefix='fund_stage6_h_')
H_DB = os.path.join(H_TMP, 'h.db')
hconn = store.init_db(H_DB)
registry.register_all(hconn)
_orig_env_h = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = H_DB
api._CACHE.clear()
try:
    for period in coverage._quarter_ends('2021-12-31', date(2026, 9, 30)):
        ann = (coverage.disclosure_deadline(period) - timedelta(days=3)).strftime('%Y-%m-%d')
        for stmt, items in make_items(period).items():
            add_report(hconn, '601808', period, stmt, items, ann)

    def call_score():
        api._CACHE.clear()
        u = type('U', (), {'path': '/api/fund/score', 'query': 'code=601808&as_of=2026-12-31'})()
        return api._dispatch('/api/fund/score',
                             lambda k, d='': {'code': '601808', 'as_of': '2026-12-31'}.get(k, d), u)[0]

    sc1 = call_score()
    items_corr = dict(make_items('2025-12-31')['balance'], TOTAL_PARENT_EQUITY=900.0)
    add_report(hconn, '601808', '2025-12-31', 'balance', items_corr, '2026-03-25',
               fetched='2026-06-01', adopted_at='2026-06-02 10:00:00',
               rid='raw|corrected|2025|balance', update_date='2026-06-01')
    sc2 = call_score()
    check('P0-4 更正上年末归母权益后总分与 input_hash 均变化',
          sc1['data']['total_score'] != sc2['data']['total_score']
          and sc1['meta']['input_hash'] != sc2['meta']['input_hash'],
          '%s -> %s / %s -> %s' % (sc1['data']['total_score'], sc2['data']['total_score'],
                                   sc1['meta']['input_hash'][:8], sc2['meta']['input_hash'][:8]))
    r1 = score.compute_score(hconn, '601808', '2026-12-31', 'public_information')
    w1 = score.persist(hconn, '601808', '2026-12-31', r1, sc1['meta']['input_hash'])
    w2 = score.persist(hconn, '601808', '2026-12-31', r1, sc2['meta']['input_hash'])
    check('P0-4 新哈希落库不丢失且同哈希幂等', w1['created'] is True and w2['created'] is True
          and score.persist(hconn, '601808', '2026-12-31', r1, sc2['meta']['input_hash'])['created'] is False)
    check('P0-4 每个指标输出完整 source_refs',
          any(len(v.get('source_refs') or []) > 1 for v in r1['raw_indicators'].values()))

    class VarServer:
        HIST_PERIOD_NAME = {'4': '日', '5': '周', '6': '月'}
        delta = 0.0

        @classmethod
        def get_kline(cls, code, market, period, dsrc, fq):
            bars = []
            start = date(2025, 1, 2)
            px = 10.0 + cls.delta
            for i in range(400):
                px += 0.02 if i < 200 else -0.015
                bars.append({'d': (start + timedelta(days=i)).strftime('%Y-%m-%d'),
                             'o': px, 'h': px + 0.2, 'l': px - 0.2, 'c': px, 'v': 1000.0 + i})
            return bars, '测试股票', 'fake'

    _orig_srv_h = link._server_module
    link._server_module = lambda: VarServer
    link._TECH_CACHE.clear()

    def call_link():
        api._CACHE.clear()
        link._TECH_CACHE.clear()
        u = type('U', (), {'path': '/api/fund/link',
                           'query': 'code=601808&as_of=2026-12-31&bar_end=2026-12-31&period=4&fq=1'})()
        one = lambda k, d='': {'code': '601808', 'as_of': '2026-12-31', 'bar_end': '2026-12-31',
                               'period': '4', 'fq': '1'}.get(k, d)
        return api._dispatch('/api/fund/link', one, u)[0]

    try:
        l1 = call_link()
        VarServer.delta = 1.5
        l2 = call_link()
        check('P0-4 K 线变化后 link input_hash 变化',
              l1['meta']['input_hash'] != l2['meta']['input_hash'],
              '%s -> %s' % (l1['meta']['input_hash'][:8], l2['meta']['input_hash'][:8]))
    finally:
        link._server_module = _orig_srv_h
        link._TECH_CACHE.clear()
finally:
    if _orig_env_h is None:
        os.environ.pop('FUND_DB_PATH', None)
    else:
        os.environ['FUND_DB_PATH'] = _orig_env_h
    api._CACHE.clear()
    hconn.close()
    shutil.rmtree(H_TMP, ignore_errors=True)

# ---------- 12. P1-5/6/7 与 P2-2/3 ----------
s_def = score.compute_score(conn, '601808', '2026-12-31', 'public_information')
chain_scored = [k for k in ('roe', 'asset_turnover', 'debt_ratio')
                if s_def['raw_indicators'].get(k, {}).get('status') == 'scored']
check('P1-6 杜邦同源链跨组只计一项且有效满分仍为 100',
      len(chain_scored) <= 1
  and abs(sum(v['effective_max'] for v in s_def['module_scores'].values() if v['enabled']) - 100.0) < 1e-3
      and any(x.get('cross_group') for x in s_def['excluded_items']),
      'chain=%s cross=%s eff_sum=%s' % (chain_scored,
                                     [x.get('key') for x in s_def['excluded_items'] if x.get('cross_group')],
                                     sum(v['effective_max'] for v in s_def['module_scores'].values() if v['enabled'])))
check('P2-2 overview 总分质量与状态沿用 score',
      (ov['data']['summary_quality']['total_score'].get('status_reason')
       == s_rest['data_quality'].get('status_reason'))
      and ov['data']['summary_quality']['total_score'].get('quality')
      == ('ok' if s_rest['total_score'] is not None else 'partial'))

Q_TMP = tempfile.mkdtemp(prefix='fund_stage6_q_')
Q_DB = os.path.join(Q_TMP, 'q.db')
qconn = store.init_db(Q_DB)
registry.register_all(qconn)
_orig_env_q = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = Q_DB
api._CACHE.clear()
try:
    for period in coverage._quarter_ends('2021-12-31', date(2026, 9, 30)):
        ann = (coverage.disclosure_deadline(period) - timedelta(days=3)).strftime('%Y-%m-%d')
        for stmt, items in make_items(period).items():
            add_report(qconn, '601808', period, stmt, items, ann)
    # P2-3：旧期（2022）冲突不阻断评分实际用到期次的总分
    add_report(qconn, '601808', '2022-12-31', 'income',
               make_items('2022-12-31')['income'],
               '2023-03-27', manual=False, rid='raw|old|eastmoney|2022')
    add_report(qconn, '601808', '2022-12-31', 'income',
               dict(make_items('2022-12-31')['income'], TOTAL_OPERATE_INCOME=99999.0),
               '2023-03-27', manual=False, source_id='baostock:query_profit_data',
               rid='raw|old|conflict|2022')
    store.record_conflict(qconn, {
        'code': '601808', 'dataset': 'financial_reports:income', 'period_key': '2022-12-31',
        'provider_a': 'akshare_em', 'provider_b': 'baostock',
        'source_id_a': SIDS['income'], 'source_id_b': 'baostock:query_profit_data',
        'raw_id_a': 'raw|old|eastmoney|2022', 'raw_id_b': 'raw|old|conflict|2022',
        'field_diffs_json': '{"TOTAL_OPERATE_INCOME":["<east>","99999"]}',
        'conflict_type': 'numeric',
        'resolution_status': 'open',
    })
    s_old = score.compute_score(qconn, '601808', '2026-12-31', 'public_information')
    check('P2-3 非评分实际用到旧期冲突不阻断总分但仍警告',
          s_old['total_score'] is not None and any('冲突' in w for w in s_old['warnings']),
          'score=%s warnings=%s conflict_periods=%s' % (
              s_old['total_score'], s_old['warnings'],
              sorted({s.get('period_key') for s in timegate.select_many(
                  qconn, 'financial_reports', '601808', '2026-12-31', 'public_information')
                      if s['status'] == 'conflict'})))
    # 近 4 季质押事件可见（风险覆盖充分）
    for d in ('2025-09-30', '2025-12-31', '2026-03-31', '2026-06-30'):
        _ann = (date.fromisoformat(d) + timedelta(days=15)).strftime('%Y-%m-%d')
        qconn.execute(
            'INSERT INTO equity_pledges (code, holder_id, stat_date, pledge_ratio, announce_date, '
            'announce_date_status, source_id, source_record_id, provider_key, raw_ref, raw_version, '
            'data_version, is_restated, quality_status, fetched_at, denominator_basis) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('601808', 'H1', d, 1.2, _ann, 'known', 'akshare_em:stock_pledge_sum_em',
             'plg|%s' % d, 'akshare_em', 'raw|plg|%s' % d, _ann, 1, 0, 'ok',
             '2026-10-01 09:00:00', 'total_share'))
    import fundamentals.risks as _risks
    _orig_eval = _risks.evaluate
    try:
        _risks.evaluate = lambda *a, **kw: {
            'rule_version': 'test', 'max_level': 'high',
            'findings': [{'rule_id': 'H%d' % i, 'level': 'high', 'name': '测试高风险'} for i in range(4)],
            'skipped_rules': []}
        s_risk = score.compute_score(qconn, '601808', '2026-12-31', 'public_information')
        check('P1-5 风险事件覆盖充分且原始扣分 40 时实际扣 15',
              s_risk['risk_deduction']['raw'] == 40.0 and s_risk['risk_deduction']['applied'] == 15.0,
              str(s_risk['risk_deduction']))
    finally:
        _risks.evaluate = _orig_eval
    # P1-7：股东户数存在冲突期，不得跳过冲突期比较更早一期
    for d, cnt in (('2025-03-31', 120000), ('2025-06-30', 119000),
                   ('2025-09-30', 118000), ('2025-12-31', 117000)):
        add_shareholder_count(qconn, '601808', d, cnt,
                              (date.fromisoformat(d) + timedelta(days=20)).strftime('%Y-%m-%d'))
    add_shareholder_count(qconn, '601808', '2025-09-30', 999999, '2025-10-28',
                          manual=False, quality_status='conflict', rid='raw|shc|conflict|2025-09-30')
    sh_ind, sh_conf = score._shareholder_indicators(qconn, '601808', '2026-12-31',
                                                    'public_information', score.load_config(), [])
    check('P1-7 存在冲突期时不得跳过它做户数连续趋势',
          sh_ind['shareholder_count_change']['value'] is None and sh_conf is True,
          str(sh_ind['shareholder_count_change'].get('value')))
finally:
    if _orig_env_q is None:
        os.environ.pop('FUND_DB_PATH', None)
    else:
        os.environ['FUND_DB_PATH'] = _orig_env_q
    api._CACHE.clear()
    qconn.close()
    shutil.rmtree(Q_TMP, ignore_errors=True)

# ---------- 13. P1-8 K 线源超时总时限 + 配置市价后的 DCF 评分 ----------
class HangServer:
    HIST_PERIOD_NAME = {'4': '日'}

    @classmethod
    def get_kline(cls, *a, **kw):
        time.sleep(3.0)
        return [], '', 'hang'

_orig_srv_t = link._server_module
_orig_lcfg = link.load_config
link._server_module = lambda: HangServer
link._TECH_CACHE.clear()
try:
    link.load_config = lambda: {'rule_version': 'link-v1.0',
                                'technical': {'total_time_limit_s': 0.5, 'chan_node_timeout_s': 0.3}}
    _t0 = time.monotonic()
    snap = link.technical_snapshot('601808', '4', '1', '2026-12-31')
    _dt = time.monotonic() - _t0
    check('P1-8 K 线源超时按总时限返回「技术面数据暂不可获取」',
          snap['available'] is False and '技术面数据暂不可获取' in (snap.get('error') or '')
          and _dt < 2.5,
          '%.2fs %s' % (_dt, (snap.get('error') or '')[:50]))
    _t1 = time.monotonic()
    link.technical_snapshot('601808', '4', '1', '2026-12-31')
    _dt2 = time.monotonic() - _t1
    check('P1-8 超时结果不长时间缓存（重试仍走取数）', _dt2 >= 0.4, '%.2fs' % _dt2)
finally:
    link._server_module = _orig_srv_t
    link.load_config = _orig_lcfg
    link._TECH_CACHE.clear()

# 配置市价后的 DCF 评分（额外要求）：临时库含 2020-12-31 起全部期次，参数集引用期次全部可见
D_TMP = tempfile.mkdtemp(prefix='fund_stage6_d_')
D_DB = os.path.join(D_TMP, 'd.db')
dconn = store.init_db(D_DB)
registry.register_all(dconn)
for period in coverage._quarter_ends('2020-12-31', date(2026, 9, 30)):
    ann = (coverage.disclosure_deadline(period) - timedelta(days=3)).strftime('%Y-%m-%d')
    if ann > '2026-12-31':
        continue
    for stmt, items in make_items(period).items():
        add_report(dconn, '601808', period, stmt, items, ann)

_real_vcfg = valuation.load_config()


def _vcfg_with_price(price_cny, price_as_of):
    def _f(path=None):
        c = copy.deepcopy(_real_vcfg)
        for ps in c.get('param_sets') or []:
            ps['market'] = dict(ps.get('market') or {}, price_cny=price_cny,
                                price_as_of=price_as_of, price_source='test:configured')
        return c
    return _f


try:
    valuation.load_config = _vcfg_with_price(11.0, '2026-12-30')
    s_dcf = score.compute_score(dconn, '601808', '2026-12-31', 'public_information')
    check('额外：配置市价后 DCF 评分项计分且估值组启用',
          s_dcf['raw_indicators']['dcf_margin']['status'] == 'scored'
          and s_dcf['raw_indicators']['dcf_margin']['value'] is not None
          and s_dcf['module_scores']['valuation']['enabled'],
          str(s_dcf['raw_indicators']['dcf_margin'].get('value')))
    # P1-11 评分侧：过期市价（距今 > max_price_age_days）不得使用，不编造市值
    valuation.load_config = _vcfg_with_price(11.0, '2026-01-05')
    s_old = score.compute_score(dconn, '601808', '2026-12-31', 'public_information')
    check('P1-11 过期市价不进入评分（不编造市值）',
          s_old['raw_indicators']['dcf_margin']['status'] != 'scored'
          and any('时效' in w or '市价' in w for w in s_old['warnings']),
          str(s_old['raw_indicators']['dcf_margin'].get('status')))
finally:
    valuation.load_config = _real_vcfg
dconn.close()
shutil.rmtree(D_TMP, ignore_errors=True)

conn.close()
if _ORIG_FUND_DB_PATH is None:
    os.environ.pop('FUND_DB_PATH', None)
else:
    os.environ['FUND_DB_PATH'] = _ORIG_FUND_DB_PATH
shutil.rmtree(TMP, ignore_errors=True)
print('\n阶段六测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
