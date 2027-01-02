"""阶段五盈利预测与估值单元测试 + API 测试（新增独立测试，不改既有测试）。

用法：python tests/fundamentals_valuation_test.py
仅使用临时 SQLite 与临时参数集 JSON，不触碰真实 tools/fundamentals.db 与 holdings/。
"""
import copy
import json
import os
import shutil
import sys
import tempfile
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fundamentals import api, store, timegate, valuation  # noqa: E402
from fundamentals.sources import registry  # noqa: E402

PASS, FAIL = 0, []
TMP = tempfile.mkdtemp(prefix='fund_val_')
DB = os.path.join(TMP, 'val.db')
CFG = os.path.join(TMP, 'params.json')
_ORIG_FUND_DB_PATH = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = DB

# 失败断言（P0-1）：库路径必须落在临时目录，不得误读真实 tools/fundamentals.db
assert (os.path.abspath(store.db_path()) == os.path.abspath(DB)
        and os.path.commonpath([os.path.abspath(TMP), os.path.abspath(store.db_path())]) == os.path.abspath(TMP)), \
    'P0-1 valuation test db_path must stay in TMP: %s' % store.db_path()

conn = store.init_db(DB)
registry.register_all(conn)
SRC_INC = 'akshare_em:stock_profit_sheet_by_report_em'
SRC_BAL = 'akshare_em:stock_balance_sheet_by_report_em'
SRC_CF = 'akshare_em:stock_cash_flow_sheet_by_report_em'


def check(name, cond, extra=''):
    global PASS
    if cond:
        PASS += 1
        print('PASS %-56s %s' % (name, extra))
    else:
        FAIL.append(name)
        print('FAIL %-56s %s' % (name, extra))


def base_config():
    cfg = json.load(open(valuation.config_path(), encoding='utf-8'))
    p = copy.deepcopy(cfg['param_sets'][0])
    p['param_set_version'] = 'test-dcf-v1.0'
    p['effective_from'] = '2020-01-01'
    p['updated_at'] = '2020-01-01'
    p['based_on_periods'] = ['2024-12-31', '2025-12-31']
    p['scenarios']['optimistic']['g_rev'] = [0.04] * 5
    p['scenarios']['base']['g_rev'] = [0.03] * 5
    p['scenarios']['conservative']['g_rev'] = [0.01] * 5
    p['scenarios']['base']['ebit_margin'] = [0.12] * 5
    p['scenarios']['base']['interest'] = [100.0] * 5
    p['scenarios']['base']['net_new_debt'] = [0.0] * 5
    p['scenarios']['base']['preferred_dividend'] = [0.0] * 5
    p['terminal']['g'] = 0.02
    p['wacc']['rf'] = 0.02
    p['wacc']['erp'] = 0.05
    p['wacc']['beta'] = 1.0
    p['wacc']['specific_risk_premium'] = 0.01
    p['wacc']['kd'] = 0.04
    p['market']['price_cny'] = None
    p['market']['price_as_of'] = None
    return {'config_version': 'test', 'param_sets': [p]}


CFG_DATA = base_config()
open(CFG, 'w', encoding='utf-8').write(json.dumps(CFG_DATA, ensure_ascii=False, indent=2))


def params(code='601808', as_of='2026-12-31'):
    return valuation.load_params(code, as_of, path=CFG)


def add_report(code, period, statement, items, announce='2026-03-25', fetched='2026-03-25',
               raw_ref=None, source_id=None, update_date=None, adopted=False, adopted_at='2026-03-25 00:00:00'):
    sid = source_id or {'income': SRC_INC, 'balance': SRC_BAL, 'cashflow': SRC_CF}[statement]
    rid = raw_ref or ('raw|%s|%s|%s' % (code, period, statement))
    conn.execute(
        'INSERT INTO financial_reports '
        '(code, report_period, report_type, statement_type, currency, update_date, items_json, '
        'source_id, provider_key, fetch_run_id, raw_ref, raw_version, data_version, normalize_version, fetched_at, '
        'is_restated, quality_status, announce_date, announce_date_status, adopted_id) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (code, period, '年报', statement, 'CNY', update_date or announce,
         json.dumps(items, ensure_ascii=False, sort_keys=True),
         sid, sid.split(':')[0], 'run1', rid, announce or '', 1, 'test-norm', fetched,
         0, 'ok', announce, 'known' if announce else 'missing', None))
    if adopted and announce:
        store.insert_adopted(conn, {
            'adopted_id': store.new_id('adopt'), 'code': code,
            'dataset': 'financial_reports:%s' % statement, 'period_key': period,
            'as_of': adopted_at[:10], 'adoption_rule_version': 'adopt-1.0',
            'chosen_raw_ref': rid, 'adoption_basis': 'authority', 'confidence': 1.0,
            'status': 'adopted', 'adopted_by': 'manual:test', 'adopted_at': adopted_at,
            'announce_date': announce,
        })
    conn.commit()
    return rid


INC = {
    'TOTAL_OPERATE_INCOME': 1000.0, 'TOTAL_PROFIT': 120.0, 'INTEREST_EXPENSE': 20.0,
    'INCOME_TAX': 25.0, 'NETPROFIT': 95.0, 'PARENT_NETPROFIT': 90.0,
}
BAL = {
    'SHARE_CAPITAL': 100.0, 'MONETARYFUNDS': 150.0, 'SHORT_LOAN': 60.0,
    'NONCURRENT_LIAB_1YEAR': 10.0, 'LONG_LOAN': 90.0, 'LEASE_LIAB': 5.0,
    'MINORITY_EQUITY': 20.0, 'PREFERRED_SHARES': None,
    'TOTAL_PARENT_EQUITY': 400.0, 'TOTAL_EQUITY': 420.0,
    'TOTAL_CURRENT_ASSETS': 300.0, 'TOTAL_CURRENT_LIAB': 200.0,
    'LONG_EQUITY_INVEST': 30.0, 'TRADE_FINASSET': 10.0,
}
CF = {
    'NETCASH_OPERATE': 160.0, 'CONSTRUCT_LONG_ASSET': 100.0,
    'FA_IR_DEPR': 50.0, 'IA_AMORTIZE': 5.0, 'LPE_AMORTIZE': 3.0,
    'USERIGHT_ASSET_AMORTIZE': 2.0, 'OILGAS_BIOLOGY_DEPR': 50.0,
}
# 两期年报：2024 与 2025；2025 更新财务数据以验证基期选择
add_report('601808', '2024-12-31', 'income', dict(INC, TOTAL_OPERATE_INCOME=900.0, TOTAL_PROFIT=100.0),
           announce='2025-03-25', fetched='2025-03-25')
add_report('601808', '2024-12-31', 'balance', BAL, announce='2025-03-25', fetched='2025-03-25')
add_report('601808', '2024-12-31', 'cashflow', CF, announce='2025-03-25', fetched='2025-03-25')
add_report('601808', '2025-12-31', 'income', INC, announce='2026-03-25', fetched='2026-03-25')
add_report('601808', '2025-12-31', 'balance', BAL, announce='2026-03-25', fetched='2026-03-25')
add_report('601808', '2025-12-31', 'cashflow', CF, announce='2026-03-25', fetched='2026-03-25')
# 2026 中报（非年报，不得作为基期）
add_report('601808', '2026-06-30', 'income', INC, announce='2026-08-20', fetched='2026-08-20')

# ---------- 1. 参数按 code 隔离与形成时点 ----------
p = params()
check('按 code 加载参数集', p is not None and p['code'] == '601808')
check('未知 code 不借用 601808 参数', params('600000') is None)
check('参数形成日晚于 as_of 时拒绝', valuation.load_params('601808', '2019-01-01', path=CFG) is None)
check('参数集独立版本与来源留痕', bool(p['param_source']) and bool(p['calc_basis']) and bool(p['updated_at']))

# ---------- 2. 基期取数与引用 ----------
b = valuation.load_base(conn, '601808', '2026-12-31', 'public_information', p)
check('取最新年度三表为基期', b['period'] == '2025-12-31', b['period'])
check('EBIT = 利润总额 + 利息费用', b['ebit'] == 140.0, str(b['ebit']))
check('D&A 不重复计入 OILGAS_BIOLOGY_DEPR', b['da'] == 60.0, str(b['da']))
check('有息负债仅计指定科目', b['debt'] == 165.0, str(b['debt']))
check('净负债 = 有息负债 − 货币资金 − 交易性金融资产', b['net_debt'] == 5.0, str(b['net_debt']))
check('NWC 剔除现金/交易性金融资产与短期借款', b['nwc'] == 10.0, str(b['nwc']))
check('总股本取资产负债表 SHARE_CAPITAL/面值', b['share_total'] == 100.0 and 'SHARE_CAPITAL' in b['share_source'])
check('基期引用可追溯 raw_ref/adopted_id', len(b['refs']) >= 3 and all(r.get('raw_ref') for r in b['refs']))
check('历史 as_of 选历史年报不引用未来', valuation.load_base(conn, '601808', '2025-06-30', 'public_information', p)['period'] == '2024-12-31')

# ---------- 3. 经营税/NOL/DTA 与 FCFF/FCFE 统一税务 ----------
fc_base = valuation.forecast_scenario(b, p, 'base')
r1 = fc_base['yearly'][0]
check('经营税以 EBIT 计不扣利息', abs(r1['operating_tax'] - (1000 * 1.03) * 0.12 * 0.25) < 1e-9, str(r1['operating_tax']))
check('FCFF = NOPAT + D&A − CapEx − ΔNWC',
      abs(r1['fcff'] - (r1['nopat'] + r1['da'] - r1['capex'] - r1['delta_nwc'])) < 1e-9)
check('FCFE = FCFF − 利息 + 利息税盾 + 净新增负债 − 优先股股利',
      abs(r1['fcfe'] - (r1['fcff'] - r1['interest'] + r1['interest_tax_shield'])) < 1e-9)
check('利息税盾仅走 FCFE，不改变 FCFF', r1['interest_tax_shield'] == 25.0)
p_loss = copy.deepcopy(p)
p_loss['scenarios']['base']['ebit_margin'] = [-0.10, 0.05, 0.10, 0.10, 0.10]
p_loss['tax']['nol_utilization_cap_ratio'] = 0.5
fc_loss = valuation.forecast_scenario(b, p_loss, 'base')
y1, y2 = fc_loss['yearly'][0], fc_loss['yearly'][1]
check('亏损年度 OperatingTax=0 且利息税盾=0', y1['operating_tax'] == 0.0 and y1['interest_tax_shield'] == 0.0)
check('亏损结转至下年 NOL 期初>0', abs(y2['nol_open'] - (-y1['ebit'])) < 1e-9, str(y2['nol_open']))
check('NOL 抵扣受年度上限 50% 约束',
      abs(y2['nol_used'] - min(y2['nol_open'], max(0.0, y2['ebit']) * 0.5)) < 1e-9)
check('DTA 默认不确认（assumptions 明示）', p_loss['tax']['dta_recognition_policy'].find('不确认') >= 0)
p_exp = copy.deepcopy(p_loss)
p_exp['tax']['nol_carryforward_years'] = 1
fc_exp = valuation.forecast_scenario(b, p_exp, 'base')
check('NOL 超过法定结转年限失效', fc_exp['yearly'][4]['nol_open'] == 0.0, str(fc_exp['yearly'][4]['nol_open']))

# ---------- 4. WACC / Ke / 终值 / 敏感性 / 桥 ----------
rates = valuation.discount_rates(b, p)
check('Ke = Rf + β×ERP + 特定风险溢价', abs(rates['ke'] - 0.08) < 1e-12, str(rates['ke']))
check('账面权重显式标注偏差', rates['weight_basis'] == 'book' and rates['weight_deviation_note'])
check('WACC 含 Kd×(1−t) 且仅一次税盾',
      abs(rates['wacc'] - (400 / 565 * 0.08 + 165 / 565 * 0.04 * 0.75)) < 1e-12)
p_mkt = copy.deepcopy(p)
p_mkt['market']['price_cny'] = 5.0
p_mkt['market']['price_as_of'] = '2026-12-31'
check('配置 as_of 市价时采用市值权重', valuation.discount_rates(b, p_mkt)['weight_basis'] == 'market')

v = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', path=CFG)
check('三情景区间 low<mid<high 且标模型预测',
      v['dcf_range']['value_low'] < v['dcf_range']['value_mid'] < v['dcf_range']['value_high']
      and v['is_model'] and v['disclosure_status'] == '模型预测')
check('敏感性矩阵 5×5 且含基准点', all(len(s['grid']) == 5 and len(s['grid'][0]) == 5
                                 for s in v['sensitivity'].values()) and 'wacc' in v['sensitivity']['base']['base_point'])
check('终值占比披露', 0 < v['scenarios']['base']['terminal_value_share'] < 1)
check('EV→股权桥不重复加回现金',
      abs(v['bridge']['equity_value'] - (v['bridge']['ev'] - b['net_debt'] - b['minority_equity']
                                         - b['preferred_stock'] + b['non_operating_assets'])) < 1e-8)
check('每股价值 = 股权价值 / 总股本(as_of)',
      abs(v['bridge']['per_share_value'] - v['bridge']['equity_value'] / b['share_total']) < 1e-9)
check('模型适用性含 reasons/limitations',
      isinstance(v['model_applicability']['applicable'], bool) and bool(v['model_applicability']['limitations']))

p_badg = copy.deepcopy(p)
p_badg['terminal']['g'] = 0.20
v_badg = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', path=CFG)  # 基准对照
cfg_badg = os.path.join(TMP, 'badg.json')
open(cfg_badg, 'w', encoding='utf-8').write(json.dumps({'config_version': 'test', 'param_sets': [p_badg]}, ensure_ascii=False))
v_badg = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', path=cfg_badg)
check('g >= WACC 拒绝计算并标不适用',
      not v_badg['scenarios']['base']['valid'] and not v_badg['model_applicability']['applicable']
      and v_badg['dcf_range']['value_mid'] is None)

p_fin = copy.deepcopy(p)
p_fin['financial_sector'] = True
cfg_fin = os.path.join(TMP, 'fin.json')
open(cfg_fin, 'w', encoding='utf-8').write(json.dumps({'config_version': 'test', 'param_sets': [p_fin]}, ensure_ascii=False))
v_fin = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', path=cfg_fin)
check('金融企业显式不适用 DCF', not v_fin['model_applicability']['applicable'] and v_fin['sensitivity'] is None)

for m in ('pe', 'pb', 'ev_ebitda'):
    vm = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', model=m, path=CFG)
    rel = vm['relative_valuation']
    check('相对估值 %s 输出区间而非单点' % m,
          rel is not None and rel['value_low'] < rel['value_mid'] < rel['value_high'])
check('FCFE/FCFF 交叉校验差异超阈值标 conflict',
      v['scenarios']['base']['fcfe_cross_check']['conflict'] is True)

# ---------- 5. 历史时点参数版本与双模式 ----------
cfg_hist = copy.deepcopy(CFG_DATA)
p_old = copy.deepcopy(cfg_hist['param_sets'][0])
p_old['param_set_version'] = 'test-dcf-v0.5'
p_old['effective_from'] = '2020-01-01'
p_old['updated_at'] = '2020-01-01'
cfg_hist['param_sets'][0]['effective_from'] = '2026-01-01'
cfg_hist['param_sets'][0]['updated_at'] = '2026-01-01'
cfg_hist['param_sets'].insert(0, p_old)
HIST = os.path.join(TMP, 'hist.json')
open(HIST, 'w', encoding='utf-8').write(json.dumps(cfg_hist, ensure_ascii=False))
check('历史 as_of 选历史参数集', valuation.load_params('601808', '2025-06-30', path=HIST)['param_set_version'] == 'test-dcf-v0.5')
check('当前 as_of 选最新参数集', valuation.load_params('601808', '2026-12-31', path=HIST)['param_set_version'] == 'test-dcf-v1.0')
try:
    valuation.load_base(conn, '601808', '2026-12-31', 'system_known', p)
    sk_missing = False
except valuation.ValuationError as exc:
    sk_missing = '无完整' in str(exc)
check('system_known 无采用指针时缺失', sk_missing)

# 补采用指针后 system_known 可见 2025 年报
for st in ('income', 'balance', 'cashflow'):
    add_report('601808', '2025-12-31', st, {'income': INC, 'balance': BAL, 'cashflow': CF}[st],
               announce='2026-03-25', fetched='2026-03-25', raw_ref='adopt|2025|%s' % st,
               adopted=True, adopted_at='2026-03-26 00:00:00')
check('system_known 有采用指针后可见当期基期',
      valuation.load_base(conn, '601808', '2026-12-31', 'system_known', p)['period'] == '2025-12-31')

# ---------- 5b. P0-2 参数形成时点与引用财报时点可见性 ----------
check('P0-2 真实参数不得倒填：2025-01-15 与 2026-01-15 均未形成',
      valuation.load_params('601808', '2025-01-15') is None
      and valuation.load_params('601808', '2026-01-15') is None)
_check_based = copy.deepcopy(cfg_hist)
_p_based = _check_based['param_sets'][0]
_p_based['effective_from'] = '2020-01-01'
_p_based['updated_at'] = '2020-01-01'
_p_based['based_on_periods'] = ['2025-12-31']
_check_based['param_sets'] = [_p_based]
CB = os.path.join(TMP, 'based_on.json')
open(CB, 'w', encoding='utf-8').write(json.dumps(_check_based, ensure_ascii=False))
try:
    p_early = valuation.load_params('601808', '2026-01-15', conn=conn, path=CB)
except TypeError:
    p_early = 'signature-unsupported'
check('P0-2 引用财报在 as_of 不可见时返回参数尚未形成', p_early is None, str(p_early)[:80])
try:
    p_visible = valuation.load_params('601808', '2026-12-31', conn=conn, path=CB)
except TypeError:
    p_visible = None
check('P0-2 引用财报可见后同一参数集可用',
      isinstance(p_visible, dict) and p_visible['param_set_version'] == _p_based['param_set_version'])

# ---------- 6. 只追加持久化 ----------
fc_all = valuation.compute_forecast(conn, '601808', '2026-12-31', 'public_information', path=CFG)
w1 = valuation.persist(conn, '601808', '2026-12-31', 'public_information', fc_all, v)
n1 = conn.execute('SELECT COUNT(*) FROM earnings_forecasts').fetchone()[0]
n2 = conn.execute('SELECT COUNT(*) FROM valuation_results').fetchone()[0]
check('持久化写入预测与估值表', w1['earnings_forecasts'] == 15 and w1['valuation_results'] == 3 and n1 == 15 and n2 == 3)
try:
    conn.execute('UPDATE valuation_results SET value_mid = 0')
    blocked = False
except Exception as e:
    blocked = 'append-only' in str(e).lower()
check('模型产出表只追加不可覆盖', blocked
      and conn.execute('SELECT value_mid FROM valuation_results LIMIT 1').fetchone()[0] > 0)

# ---------- 6b. P1-9 落库内容、input_hash 幂等、scenario 生效 ----------
v_pb = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', model='pb', path=CFG)
w_pb = valuation.persist(conn, '601808', '2026-12-31', 'public_information', None, v_pb, input_hash='hash-pb-test')
pb_row = conn.execute("SELECT value_low, value_mid, value_high, assumptions_json "
                      "FROM valuation_results WHERE model='pb' ORDER BY rowid DESC LIMIT 1").fetchone()
pb_ass = json.loads(pb_row[3] or '{}')
check('P1-9 --model pb 写对应模型数值且 assumptions 含 as_of/mode/input_hash',
      w_pb['valuation_results'] == 3
      and pb_row[1] == v_pb['relative_valuation']['value_mid']
      and pb_ass.get('as_of') == '2026-12-31' and pb_ass.get('mode') == 'public_information'
      and pb_ass.get('input_hash') == 'hash-pb-test', str(pb_ass.get('input_hash')))
before_cnt = conn.execute('SELECT COUNT(*) FROM valuation_results').fetchone()[0]
w_again = valuation.persist(conn, '601808', '2026-12-31', 'public_information', None, v_pb,
                            input_hash='hash-pb-test')
check('P1-9 相同 input_hash 重跑不新增且返回实际写入行数',
      w_again['valuation_results'] == 0
      and conn.execute('SELECT COUNT(*) FROM valuation_results').fetchone()[0] == before_cnt)
fc_one = valuation.compute_forecast(conn, '601808', '2026-12-31', 'public_information',
                                    scenario='base', path=CFG)
w_one = valuation.persist(conn, '601808', '2026-12-31', 'public_information', fc_one, None,
                          input_hash='hash-fc-base', scenario='base')
check('P1-9 --scenario 仅写指定情景', w_one['earnings_forecasts'] == 5,
      str(w_one['earnings_forecasts']))

# ---------- 7. API 端点（临时夹具 + monkeypatch 配置路径） ----------
orig_path = valuation.config_path
valuation.config_path = lambda: CFG
api._CACHE.clear()


def call_api(path):
    q = urlparse(path)
    u = type('U', (), {'path': q.path, 'query': q.query})()
    params_map = parse_qs(q.query)
    one = lambda k, d='': (params_map.get(k) or [d])[0]
    return api._db_flow('forecast' if u.path.endswith('/forecast') else 'valuation',
                        one('code'), one('as_of') or '2026-12-31', one('mode') or 'public_information', one, q.query)


try:
    payload, status = call_api('/api/fund/forecast?code=601808&as_of=2026-12-31')
    check('forecast 端点 200 + 完整包络',
          status == 200 and payload['ok'] and payload['data']['is_model']
          and len(payload['meta']['input_hash']) == 64)
    payload, status = call_api('/api/fund/valuation?code=601808&as_of=2026-12-31')
    check('valuation 端点 200 + 三情景区间 + 敏感性',
          status == 200 and payload['ok'] and payload['data']['dcf_range']['value_low'] < payload['data']['dcf_range']['value_high']
          and payload['data']['sensitivity']['base']['points'] == 5)
    check('默认模式 public_information', payload['query_mode'] == 'public_information')
    check('模型结果必标模型预测（冲突时按 P1-12 优先标 conflict）',
          ('模型预测' in payload['meta']['disclosure_status'] or payload['meta']['quality'] == 'conflict')
          and payload['meta']['formula_version'].endswith(valuation.FORMULA_VERSION))
    payload, status = call_api('/api/fund/valuation?code=600000&as_of=2026-12-31')
    check('未配置 code 返回 ok:false 不借用参数',
          status == 200 and not payload['ok'] and payload['meta']['quality'] == 'missing')
    check('PENDING_STAGE 不含 forecast/valuation',
          'forecast' not in api.PENDING_STAGE and 'valuation' not in api.PENDING_STAGE)
    va1, _ = call_api('/api/fund/valuation?code=601808&as_of=2026-12-31')
    cfg_mod = copy.deepcopy(CFG_DATA)
    cfg_mod['param_sets'][0]['wacc']['erp'] = 0.08
    open(CFG, 'w', encoding='utf-8').write(json.dumps(cfg_mod, ensure_ascii=False, indent=2))
    api._CACHE.clear()
    va2, _ = call_api('/api/fund/valuation?code=601808&as_of=2026-12-31')
    check('P0-4 修改估值参数内容后估值与 input_hash 均变化',
          va1['data']['dcf_range']['value_mid'] != va2['data']['dcf_range']['value_mid']
          and va1['meta']['input_hash'] != va2['meta']['input_hash'],
          '%s -> %s / %s -> %s' % (va1['data']['dcf_range']['value_mid'],
                                   va2['data']['dcf_range']['value_mid'],
                                   va1['meta']['input_hash'][:8], va2['meta']['input_hash'][:8]))
    open(CFG, 'w', encoding='utf-8').write(json.dumps(CFG_DATA, ensure_ascii=False, indent=2))
    api._CACHE.clear()

    # ---------- 8. P1 / P2 估值门禁失败测试 ----------
    check('P1-1 不适用时 dcf_range/bridge/敏感性/情景估值均为空',
          all(v_fin['dcf_range'][k] is None for k in ('value_low', 'value_mid', 'value_high'))
          and v_fin['bridge'] is None and v_fin['sensitivity'] is None
          and all('bridge' not in s and 'terminal_value' not in s for s in v_fin['scenarios'].values()))
    vm_fin = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information',
                                         model='pb', path=cfg_fin)
    check('P2-11 金融企业不适用 DCF 时可单独使用已配置 PB',
          vm_fin['relative_valuation'] is not None
          and vm_fin['relative_valuation']['model'] == 'pb'
          and vm_fin['dcf_range']['value_mid'] is None)
    check('P1-4 联营投资不重复计入（EBIT 已含投资收益则桥不加回）',
          'LONG_EQUITY_INVEST' not in (p['base_items']['non_operating_assets'] or [])
          and b['non_operating_assets'] == 0.0)
    add_report('601808', '2026-09-30', 'balance',
               dict(BAL, MONETARYFUNDS=250.0, SHORT_LOAN=120.0, SHARE_CAPITAL=120.0),
               announce='2026-10-28', fetched='2026-10-28', raw_ref='raw|2026q3|balance')
    b_q3 = valuation.load_base(conn, '601808', '2026-12-31', 'public_information', p)
    check('P1-2 净债务/股本等改用 as_of 最新可见资产负债表',
          b_q3.get('balance_period') == '2026-09-30' and b_q3['period'] == '2025-12-31'
          and b_q3['cash'] == 250.0 and b_q3['share_total'] == 120.0
          and b_q3.get('balance_announce_date') == '2026-10-28')
    v_q3 = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', path=CFG)
    check('P1-2 折现对齐 as_of 且写明避免重复计算已过去现金流',
          v_q3['assumptions'].get('discount_anchor') == 'as_of'
          and (v_q3['assumptions'].get('stub_years') or 0) > 0
          and '不重复' in str(v_q3['assumptions'].get('stub_basis', '')))
    p_term = copy.deepcopy(p)
    p_term['scenarios']['base']['capex_ratio'] = [0.20] * 5
    cfg_t = os.path.join(TMP, 'term.json')
    open(cfg_t, 'w', encoding='utf-8').write(json.dumps({'config_version': 'test', 'param_sets': [p_term]}, ensure_ascii=False))
    v_t = valuation.compute_valuation(conn, '601808', '2026-12-31', 'public_information', path=cfg_t)
    tn = v_t['scenarios']['base'].get('terminal_normalization')
    check('P1-3 终值年正常化 CapEx>=D&A 且 ΔNWC 与 g 一致',
          tn is not None and tn['capex_normalized'] >= tn['da_normalized'] - 1e-9
          and abs(tn['delta_nwc_normalized'] - tn['nwc_last'] * v_t['terminal']['g']) < 1e-6
          and abs(tn['after_fcff'] - tn['before_fcff']) > 1e-6)
    p_stale = copy.deepcopy(p)
    p_stale['market']['price_cny'] = 5.0
    p_stale['market']['price_as_of'] = '2026-01-01'
    p_future = copy.deepcopy(p)
    p_future['market']['price_cny'] = 5.0
    p_future['market']['price_as_of'] = '2027-01-01'
    try:
        fut_price = valuation._market_price(None, '2026-12-31', p_future)[0]
    except AttributeError:
        fut_price = 'unsupported'
    check('P1-11 过期或晚于 as_of 的市价不得使用',
          valuation.discount_rates(b_q3, p_stale, as_of='2026-12-31')['weight_basis'] == 'book'
          and valuation.discount_rates(b_q3, p_future, as_of='2026-12-31')['weight_basis'] == 'book'
          and fut_price is None)
    p_sh = copy.deepcopy(p)
    p_sh['scenarios']['base']['interest'] = [10000.0] * 5
    fc_sh = valuation.forecast_scenario(b_q3, p_sh, 'base')
    check('P2-1 利息税盾不超过当年经营税',
          fc_sh['yearly'][0]['interest_tax_shield'] <= fc_sh['yearly'][0]['operating_tax'] + 1e-9)
    va_conf, _ = call_api('/api/fund/valuation?code=601808&as_of=2026-12-31')
    check('P1-12 FCFE 交叉校验冲突时 meta.quality=conflict 优先',
          va_conf['meta']['quality'] == 'conflict', va_conf['meta']['quality'])
    check('P2-7 终值占比过高时标终值敏感/不确定性高',
          any('终值敏感' in w or '不确定性高' in w for w in v_q3['warnings'])
          or '终值敏感' in str(v_q3['model_applicability'].get('limitations')))

    try:
        api._dispatch('/api/fund/valuation', lambda k, d='': {'code': '601808', 'model': 'invalid'}.get(k, d),
                      type('U', (), {'path': '/api/fund/valuation', 'query': 'code=601808&model=invalid'})())
        bad_ok = False
    except api._BadRequest:
        bad_ok = True
    check('非法 model 参数返回 400', bad_ok)
finally:
    valuation.config_path = orig_path
    if _ORIG_FUND_DB_PATH is None:
        os.environ.pop('FUND_DB_PATH', None)
    else:
        os.environ['FUND_DB_PATH'] = _ORIG_FUND_DB_PATH

print('阶段五测试：%d 通过，%d 失败' % (PASS, len(FAIL)))
if FAIL:
    print('失败项：' + ', '.join(FAIL))
    raise SystemExit(1)
