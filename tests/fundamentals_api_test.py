"""第二阶段 API / 安全 / 异常隔离测试（新增独立测试，不改既有测试）。

用法：python tests/fundamentals_api_test.py
- 夹具 SQLite 放在临时目录，不触碰 data/fundamentals.db 与 holdings/；
- 真实 HTTP 用临时端口 8127（正常实例）与 8128/8129（损坏导入实例）；
- 覆盖：19 端点统一包络、双模式、参数校验、安全边界、导入期 503、运行期 500、DB 异常降级。
"""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fundamentals import api, normalize, snapshot, store, timegate  # noqa: E402
from fundamentals.sources import registry  # noqa: E402

PY = sys.executable
PASS, FAIL = 0, []


def check(name, cond, extra=''):
    global PASS
    if cond:
        PASS += 1
        print('PASS %-50s %s' % (name, extra))
    else:
        FAIL.append(name)
        print('FAIL %-50s %s' % (name, extra))


TMP = tempfile.mkdtemp(prefix='fund_api_')
FIXTURE = os.path.join(TMP, 'fixture.db')
_ORIG_FUND_DB_PATH = os.environ.get('FUND_DB_PATH')
os.environ['FUND_DB_PATH'] = FIXTURE
assert (os.path.abspath(store.db_path()) == os.path.abspath(FIXTURE)
        and os.path.commonpath([os.path.abspath(TMP), os.path.abspath(store.db_path())]) == os.path.abspath(TMP)), \
    'P0-1 api test db_path must stay in TMP: %s' % store.db_path()

INCOME = 'akshare_em:stock_profit_sheet_by_report_em'


def add_case(conn, code, period, announce, fetched, adopted_at, value=1000.0, rtype='年报', adopted=True):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': rtype, 'NOTICE_DATE': announce,
           'UPDATE_DATE': announce or '2026-01-02', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': value,
           'OPERATE_INCOME': value, 'OPERATE_PROFIT': value / 10, 'TOTAL_PROFIT': value / 10,
           'NETPROFIT': value / 20, 'PARENT_NETPROFIT': value / 25, 'SECURITY_CODE': code,
           'SECURITY_NAME_ABBR': '中海油服'}
    chash = store.content_hash(raw)
    srid = '%s|%s' % (period, announce or '')
    raw_id = store.raw_id_for(INCOME, 'income', code, period, srid, announce or '', chash)
    rid, _ = store.insert_raw_record(conn, {
        'raw_id': raw_id, 'source_id': INCOME, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': announce or '', 'content_hash': chash,
        'raw_json': json.dumps(raw, ensure_ascii=False, sort_keys=True), 'endpoint': 'x', 'http_status': 200,
        'fetched_at': fetched, 'announce_date': announce,
        'announce_date_status': 'known' if announce else 'missing', 'quality_status': 'ok' if announce else 'partial',
        'normalize_version': normalize.NORMALIZE_VERSION,
    })
    meta = {'code': code, 'source_id': INCOME, 'source_record_id': srid, 'provider_key': 'akshare_em',
            'raw_ref': rid, 'raw_version': announce or '', 'data_version': 1, 'fetched_at': fetched}
    normalize.insert_financial_report(conn, normalize.normalize_statement('income', raw, meta))
    if adopted and announce:
        store.insert_adopted(conn, {
            'adopted_id': store.new_id('adopt'), 'code': code, 'dataset': 'financial_reports:income',
            'period_key': period, 'as_of': adopted_at[:10], 'adoption_rule_version': 'adopt-1.0',
            'chosen_raw_ref': rid, 'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
            'adopted_by': 'test', 'adopted_at': adopted_at, 'announce_date': announce,
        })


def build_fixture():
    conn = store.init_db(FIXTURE)
    registry.register_all(conn)
    normalize.upsert_company(conn, '601808', '中海油服', 'SSE', 'A')
    add_case(conn, '601808', '2023-12-31', '2024-03-27', '2026-01-10 09:00:00', '2026-01-12 10:00:00', 1000.0)
    add_case(conn, '601808', '2026-09-30', '2026-10-24', '2026-12-30 09:00:00', '2026-12-30 10:00:00', 2000.0,
             rtype='三季报')
    add_case(conn, '601808', '2024-06-30', None, '2026-02-01 09:00:00', None, 500.0, rtype='中报', adopted=False)
    conn.commit()
    conn.close()


build_fixture()

# ---------- A. 导入零副作用（不建库、不发网络） ----------
nodb = os.path.join(TMP, 'never_created.db')
r = subprocess.run([PY, '-c', 'import fundamentals.guard, fundamentals.api'], cwd=ROOT,
                   env=dict(os.environ, FUND_DB_PATH=nodb), capture_output=True, text=True, encoding='utf-8')
check('import fundamentals.guard,api 零副作用', r.returncode == 0 and not os.path.exists(nodb), r.stderr.strip()[:80])

# ---------- B. 真实模块导入失败注入（隔离临时包副本，五种故障） ----------
FAULT_API = {
    'api_missing': None,
    'syntax_error': 'def broken(:\n',
    'init_runtime_error': "raise RuntimeError('init failed')\n",
    'transitive_import_missing': 'from fundamentals import store_missing_dep\n',
    'handle_missing': 'FLAG = 1\n',
}
for name, code in FAULT_API.items():
    d = tempfile.mkdtemp(prefix='fund_fault_')
    pkg = os.path.join(d, 'fundamentals')
    os.makedirs(pkg)
    open(os.path.join(pkg, '__init__.py'), 'w').close()
    shutil.copy2(os.path.join(ROOT, 'fundamentals', 'guard.py'), os.path.join(pkg, 'guard.py'))
    if code is not None:
        with open(os.path.join(pkg, 'api.py'), 'w', encoding='utf-8') as f:
            f.write(code)
    snippet = (
        "import sys, json\n"
        "sys.path.insert(0, %r)\n"
        "from fundamentals import guard\n"
        "sent = []\n"
        "class U:\n    path = '/api/fund/status'\n    query = ''\n"
        "guard.dispatch(U(), lambda k, d='': '601808', lambda obj, code=200: sent.append((code, obj)))\n"
        "print(json.dumps({'n': len(sent), 'status': sent[0][0] if sent else None,"
        " 'ok': sent[0][1].get('ok') if sent else None,"
        " 'stage': (sent[0][1].get('meta') or {}).get('stage') if sent else None}))\n"
    ) % d
    rr = subprocess.run([PY, '-c', snippet], cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    try:
        out = json.loads(rr.stdout.strip().splitlines()[-1])
    except Exception:
        out = {}
    check('导入故障 %s → 503' % name,
          out.get('n') == 1 and out.get('status') == 503 and out.get('ok') is False
          and out.get('stage') == 'import_or_dispatch', json.dumps(out) + ' ' + rr.stderr.strip()[:60])
    shutil.rmtree(d, ignore_errors=True)

# ---------- C. 进程内真实 api：19 端点 / 参数 / 双模式 / 运行期 500 / DB 降级 ----------
os.environ['FUND_DB_PATH'] = FIXTURE
api._CACHE.clear()


def call_api(path, params=None, raw_query=None):
    params = params or {}

    class U:
        pass
    u = U()
    u.path = path
    u.query = raw_query if raw_query is not None else urllib.parse.urlencode(params)
    sent = []
    api.handle(u, lambda k, d='': params.get(k, d), lambda obj, code=200: sent.append((code, obj)))
    return sent


ENDPOINTS = [
    '/api/fund/overview', '/api/fund/reports', '/api/fund/metrics', '/api/fund/risks',
    '/api/fund/shareholders/count', '/api/fund/shareholders/top', '/api/fund/shareholders/institutions',
    '/api/fund/shareholders/events', '/api/fund/shareholders/concentration', '/api/fund/shareholders/pledge',
    '/api/fund/shareholders/unlocks', '/api/fund/shareholders/profile', '/api/fund/industry',
    '/api/fund/forecast', '/api/fund/valuation', '/api/fund/score', '/api/fund/link', '/api/fund/report',
    '/api/fund/status',
]
env_ok = True
for ep in ENDPOINTS:
    params = {'code': '601808', 'as_of': '2026-12-31'}
    if ep.endswith('/profile'):
        params['holder_id'] = 'h1'
    sent = call_api(ep, params)
    ok = (len(sent) == 1 and isinstance(sent[0][1], dict)
          and 'ok' in sent[0][1] and sent[0][1].get('query_mode') == 'public_information'
          and isinstance(sent[0][1].get('meta'), dict)
          and {'quality', 'disclosure_status', 'warnings', 'data_coverage', 'stale'} <= set(sent[0][1]['meta']))
    if ep.endswith('/profile'):
        ok = ok and sent[0][0] == 404 and sent[0][1]['ok'] is False
    else:
        ok = ok and sent[0][0] == 200
    if not ok:
        env_ok = False
        print('  endpoint fail:', ep, sent[0][0] if sent else None, str(sent[0][1])[:120] if sent else '')
check('19 端点均返回统一包络（默认 PI）', env_ok)
sent = call_api('/api/fund/status')
check('status 可省略 code', len(sent) == 1 and sent[0][0] == 200 and sent[0][1]['ok'] is True)

# 缺省 mode 与显式 PI 一致
a = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2026-06-30'})
b = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2026-06-30', 'mode': 'public_information'})
check('省略 mode 与 mode=public_information 响应一致', a[0][1] == b[0][1] and a[0][1]['query_mode'] == 'public_information')
c = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2026-06-30', 'mode': 'system_known'})
check('mode=system_known 回显', c[0][0] == 200 and c[0][1]['query_mode'] == 'system_known')

# 404 / 400
for path, params, exp in [
    ('/api/fund/nope', {'code': '601808'}, 404),
    ('/api/fund/', {}, 404),
    ('/api/fund/reports', {'code': '..%2F'}, 400),
    ('/api/fund/reports', {'code': "601808' OR 1=1"}, 400),
    ('/api/fund/reports', {'code': '601808', 'as_of': '2026-13-40'}, 400),
    ('/api/fund/reports', {'code': '601808', 'statement': 'bad'}, 400),
    ('/api/fund/metrics', {'code': '601808', 'group': 'bad'}, 400),
    ('/api/fund/link', {'code': '601808', 'as_of': '2026-06-30', 'bar_end': '2026-07-01'}, 400),
    ('/api/fund/status', {'code': '601808', 'mode': 'foo'}, 400),
]:
    sent = call_api(path, params)
    check('参数/路由 %s %s → %d' % (path, params, exp),
          len(sent) == 1 and sent[0][0] == exp and sent[0][1].get('ok') is False)

# 阶段三：指标与风险引擎（真实数据由统一闸门取数计算）
m = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2026-12-31'})[0]
mb = {r['metric_key']: r for recs in (m[1].get('data') or {}).get('groups', {}).values() for r in recs}
check('metrics 返回 5 组 25 项指标', m[0] == 200 and m[1]['ok'] is True
      and m[1]['data']['period'] == '2026-09-30'
      and set(m[1]['data']['groups']) == {'profitability', 'growth', 'solvency', 'operation', 'cashflow'}
      and len(mb) == 25)
check('metrics net_margin 数值正确', abs((mb['net_margin']['value'] or 0) - 5.0) < 0.01
      and mb['net_margin']['quality'] == 'ok')
check('metrics 缺报表指标不填 0', mb['debt_ratio']['value'] is None
      and mb['debt_ratio']['quality'] == 'missing')
check('metrics 同比基期缺失 → partial/历史覆盖不足', mb['revenue_yoy']['value'] is None
      and mb['revenue_yoy']['quality'] == 'partial'
      and mb['revenue_yoy']['disclosure_status'] == '历史覆盖不足')
mcov = m[1]['meta']['data_coverage']
check('metrics meta.data_coverage 六模块分域', set(mcov['by_module']) == {
      'financial', 'shareholder_count', 'top_shareholders', 'institutional', 'shareholder_events', 'risk_events'}
      and mcov['coverage_rule_version'] == '1.1' and 'overall' in mcov)
mg = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2026-12-31', 'group': 'profitability'})[0][1]
check('metrics group 过滤生效', list(mg['data']['groups']) == ['profitability']
      and all(r['group'] == 'profitability' for r in mg['data']['groups']['profitability']))
msk = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2025-06-30', 'mode': 'system_known'})[0]
check('SK 历史时点无当时已采用输入 → metrics missing',
      msk[0] == 200 and msk[1]['ok'] is False and msk[1]['meta']['quality'] == 'missing'
      and msk[1]['meta']['disclosure_status'] == '数据暂不可获取')
mpi = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2025-06-30'})[0]
check('PI 历史时点按公告可见期计算', mpi[0] == 200 and mpi[1]['ok'] is True
      and mpi[1]['data']['period'] == '2023-12-31')
rrisk = call_api('/api/fund/risks', {'code': '601808', 'as_of': '2026-12-31'})[0]
rr = rrisk[1]['data']
check('risks 返回规则版本/评估/跳过清单', rrisk[0] == 200 and rrisk[1]['ok'] is True
      and rr['rule_version'] and isinstance(rr['findings'], list)
      and 'findings_total' in rr and rr['evaluated_rules'] >= 1 and 'skipped_rules' in rr)
rl = call_api('/api/fund/risks', {'code': '601808', 'as_of': '2026-12-31', 'level': 'high'})[0][1]
check('risks level 过滤生效', rl['data'].get('filter_level') == 'high'
      and all(f['level'] == 'high' for f in rl['data']['findings']))
rs = call_api('/api/fund/risks', {'code': '601808', 'as_of': '2025-06-30', 'mode': 'system_known'})[0][1]
check('SK 历史时点 risks missing', rs['ok'] is False and rs['meta']['quality'] == 'missing')
ov = call_api('/api/fund/overview', {'code': '601808', 'as_of': '2026-12-31'})[0][1]
check('overview 已融合指标与风险摘要', 'roe' in ov['data']['summary'] and 'risks' in ov['data']
      and set(ov['data']['summary_quality']) >= {'gross_margin', 'debt_ratio'})

# 双模式可见性：2024 公告 / 2026 采集与核验
pi25 = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2025-06-30'})[0]
sk25 = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2025-06-30', 'mode': 'system_known'})[0]
sk26 = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2026-06-30', 'mode': 'system_known'})[0]
pi_items = pi25[1]['data']['statements']['income']
check('PI 2025-06-30 可见 2023 年报', pi25[0] == 200 and pi25[1]['ok'] is True
      and any(x.get('report_period') == '2023-12-31' for x in pi_items))
check('SK 2025-06-30 不可见 → missing/数据暂不可获取',
      sk25[0] == 200 and sk25[1]['ok'] is False and sk25[1]['meta']['quality'] == 'missing'
      and sk25[1]['meta']['disclosure_status'] == '数据暂不可获取')
check('SK 2026-06-30 可见', sk26[0] == 200 and sk26[1]['ok'] is True
      and any(x.get('report_period') == '2023-12-31' for x in sk26[1]['data']['statements']['income']))

# announce_date=NULL 在任何时点/模式不可见，仅 status 待核验清单可见
for params in ({'code': '601808', 'as_of': '2030-01-01'},
               {'code': '601808', 'as_of': '2030-01-01', 'mode': 'system_known'}):
    p = call_api('/api/fund/reports', params)[0][1]
    periods = [x.get('report_period') for x in p['data']['statements']['income'] if x.get('items')]
    check('NULL 公告期不在 reports 可见数据中 (%s)' % params.get('mode', 'PI'), '2024-06-30' not in periods)
st = call_api('/api/fund/status', {'code': '601808'})[0][1]
pending = st['data']['pending_verification']
check('status 待核验清单含 NULL 公告记录且 blocked',
      any(x['report_period'] == '2024-06-30' and x['visibility'] == 'blocked'
          and x['disclosure_status'] == '待核验' and x['announce_date'] is None for x in pending))

# P0-2：冲突期在 reports 中返回双方候选 + field_diffs + conflict_id，meta 标 conflict
CONF_DB = os.path.join(TMP, 'conflict.db')
cc = store.init_db(CONF_DB)
registry.register_all(cc)
normalize.upsert_company(cc, '601808', '中海油服', 'SSE', 'A')


def add_src(code, period, announce, source_id, provider, value, adopted_at=None):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报', 'NOTICE_DATE': announce, 'UPDATE_DATE': announce,
           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': value, 'OPERATE_INCOME': value, 'OPERATE_PROFIT': value / 10,
           'TOTAL_PROFIT': value / 10, 'NETPROFIT': value / 20, 'PARENT_NETPROFIT': value / 25,
           'SECURITY_CODE': code, 'SECURITY_NAME_ABBR': '中海油服'}
    chash = store.content_hash(raw)
    srid = '%s|%s' % (period, announce)
    rid = store.raw_id_for(source_id, 'income', code, period, srid, announce, chash)
    store.insert_raw_record(cc, {
        'raw_id': rid, 'source_id': source_id, 'provider_key': provider, 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': announce, 'content_hash': chash,
        'raw_json': json.dumps(raw, ensure_ascii=False, sort_keys=True), 'endpoint': 'x', 'http_status': 200,
        'fetched_at': '2026-01-10 09:00:00', 'announce_date': announce, 'announce_date_status': 'known',
        'quality_status': 'ok', 'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(cc, normalize.normalize_statement('income', raw, {
        'code': code, 'source_id': source_id, 'source_record_id': srid, 'provider_key': provider,
        'raw_ref': rid, 'raw_version': announce, 'data_version': 1, 'fetched_at': '2026-01-10 09:00:00'}))
    return rid


rid_a = add_src('601808', '2025-12-31', '2026-03-27', INCOME, 'akshare_em', 1000.0)
rid_b = add_src('601808', '2025-12-31', '2026-03-27', 'baostock:query_profit_data', 'baostock', 1100.0)
store.record_conflict(cc, {'code': '601808', 'dataset': 'financial_reports:income', 'period_key': '2025-12-31',
                           'raw_id_a': rid_a, 'raw_id_b': rid_b, 'provider_a': 'akshare_em', 'provider_b': 'baostock',
                           'source_id_a': INCOME, 'source_id_b': 'baostock:query_profit_data',
                           'field_diffs_json': json.dumps({'TOTAL_OPERATE_INCOME': [1000.0, 1100.0],
                                                           'NETPROFIT': [50.0, 55.0]}),
                           'conflict_type': 'value_differ'})
store.insert_adopted(cc, {
    'adopted_id': store.new_id('adopt'), 'code': '601808', 'dataset': 'financial_reports:income',
    'period_key': '2025-12-31', 'as_of': '2026-04-01', 'adoption_rule_version': 'adopt-1.1',
    'chosen_raw_ref': rid_a, 'candidate_raw_refs_json': json.dumps([rid_a, rid_b]),
    'adoption_basis': 'priority_rule', 'confidence': 0.5, 'status': 'conflict', 'adopted_by': 'test',
    'adopted_at': '2026-04-01 10:00:00', 'announce_date': '2026-03-27'})
cc.commit()
cc.close()
os.environ['FUND_DB_PATH'] = CONF_DB
api._CACHE.clear()
crep = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2026-12-31'})[0][1]
crow = next((x for x in crep['data']['statements']['income'] if x.get('report_period') == '2025-12-31'), {})
check('reports 冲突期返回双方候选/差异/conflict_id 且 meta=conflict',
      crep['meta']['quality'] == 'conflict' and crep['meta']['disclosure_status'] == '数据存在差异'
      and crow.get('status') == 'conflict' and crow.get('quality') == 'conflict'
      and len(crow.get('candidates') or []) == 2
      and {c['source_id'] for c in crow['candidates']} == {INCOME, 'baostock:query_profit_data'}
      and all('items' in c and c.get('raw_ref') and c.get('announce_date') for c in crow['candidates'])
      and {'TOTAL_OPERATE_INCOME', 'NETPROFIT'} <= set(crow.get('field_diffs', {}))
      and crow.get('conflict_id') and crow['conflict_id'] == crow['conflict_ids'][0]
      and crow['meta']['quality'] == 'conflict',
      json.dumps({'quality': crep['meta']['quality'], 'status': crow.get('status'),
                  'cands': len(crow.get('candidates') or []), 'cid': crow.get('conflict_id')}))
cmet = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2026-12-31'})[0][1]
check('metrics 冲突期 meta=conflict 且不静默选边', cmet['meta']['quality'] == 'conflict'
      and all(r['value'] is None or r['metric_key'] not in ('net_margin', 'gross_margin')
              for recs in cmet['data']['groups'].values() for r in recs))
check('响应 meta 带 input_hash（64 位十六进制）', len(m[1]['meta'].get('input_hash') or '') == 64
      and all(ch in '0123456789abcdef' for ch in m[1]['meta']['input_hash']))
os.environ['FUND_DB_PATH'] = FIXTURE
api._CACHE.clear()

# ---------- 阶段四：股东深度分析 8 端点（PI/SK/参数/口径） ----------
SH_DB = os.path.join(TMP, 'sh_fixture.db')
sh = store.init_db(SH_DB)
registry.register_all(sh)
normalize.upsert_company(sh, '601808', '中海油服', 'SSE', 'A')


def put(table, rec, raw_ref, announce, adopt=None, adopted_at='2026-01-02 10:00:00',
        source_id='akshare_em:test', provider='akshare_em', data_version=1):
    rec.update({'provider_key': provider, 'source_id': source_id, 'source_record_id': raw_ref,
                'raw_ref': raw_ref, 'raw_version': '', 'data_version': data_version,
                'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': '2026-01-01 09:00:00',
                'is_restated': 0, 'announce_date': announce,
                'announce_date_status': 'known' if announce else 'missing',
                'disclosure_status': None, 'quality_status': 'ok'})
    assert normalize.insert_fact(sh, table, rec), (table, raw_ref)
    if adopt and announce:
        store.insert_adopted(sh, {
            'adopted_id': store.new_id('adopt'), 'code': rec.get('code', '601808'), 'dataset': adopt[0],
            'period_key': adopt[1], 'as_of': adopted_at[:10], 'adoption_rule_version': 'adopt-1.1',
            'chosen_raw_ref': raw_ref, 'adoption_basis': 'priority_rule', 'confidence': 0.9,
            'status': 'adopted', 'adopted_by': 'test', 'adopted_at': adopted_at, 'announce_date': announce})


for sd, hc, ann, at in (('2025-06-30', 80000, '2025-08-22', '2025-08-23 10:00:00'),
                        ('2025-09-30', 81065, '2025-10-24', '2025-10-25 10:00:00'),
                        ('2025-12-31', 75000, '2026-03-27', '2026-04-01 10:00:00')):
    put('shareholder_counts', {
        'code': '601808', 'stat_date': sd, 'holder_count': hc, 'avg_shares': 59644.0, 'avg_mkt_value': 900.0,
        'mkt_value_date': sd, 'mkt_value_basis': '统计截止日收盘（东财）', 'total_shares': 4771592000.0,
        'share_change_reason': None}, 'r_c_' + sd, ann, ('shareholder_counts', sd), at)

HA = normalize.ensure_shareholder(sh, '中国海洋石油集团有限公司', 'holder')
HB = normalize.ensure_shareholder(sh, '香港中央结算(代理人)有限公司', 'holder')
HC = normalize.ensure_shareholder(sh, '新进股东甲', 'holder')
HE = normalize.ensure_shareholder(sh, '退出股东乙', 'holder')
HOLD_ROWS = {
    '2025-06-30': ('2025-08-22', '2025-08-23 10:00:00', [(HA, '中国海洋石油集团有限公司', 1, 2426857300.0, 50.86),
                                                        (HB, '香港中央结算(代理人)有限公司', 2, 1793304948.0, 37.58),
                                                        (HE, '退出股东乙', 3, 23857960.0, 0.50)]),
    '2025-09-30': ('2025-10-24', '2025-10-25 10:00:00', [(HA, '中国海洋石油集团有限公司', 1, 2426857300.0, 50.86),
                                                        (HB, '香港中央结算(代理人)有限公司', 2, 1793304948.0, 37.58),
                                                        (HC, '新进股东甲', 3, 10000000.0, 0.21)]),
    '2025-12-31': ('2026-03-27', '2026-04-01 10:00:00', [(HA, '中国海洋石油集团有限公司', 1, 2426857300.0, 50.86),
                                                        (HB, '香港中央结算(代理人)有限公司', 2, 1803304948.0, 37.70),
                                                        (HC, '新进股东甲', 3, 14300000.0, 0.30)]),
}
for rp, (ann, at, rows) in HOLD_ROWS.items():
    for hid, name, rank, shares, ratio in rows:
        put('shareholder_holdings', {
            'code': '601808', 'holder_id': hid, 'report_period': rp, 'shares': shares, 'ratio': ratio,
            'rank': rank, 'holding_change': None, 'classify': None, 'name_as_reported': name},
            'r_h_%s_%s' % (rp, name[:2]), ann, ('shareholder_holdings:%s' % hid, rp), at)

HI1 = normalize.ensure_shareholder(sh, '招商优质成长混合(LOF)A', '基金', key_kind='inst', id_key='161706')
HI2 = normalize.ensure_shareholder(sh, '华夏基金', '基金', key_kind='inst', id_key='000002')
HI3 = normalize.ensure_shareholder(sh, '新进基金', '基金', key_kind='inst', id_key='000003')
HQ1 = normalize.ensure_shareholder(sh, '某QFII', 'QFII', key_kind='inst', id_key='Q001')
INST_ROWS = {
    '2025-09-30': ('2025-10-24', '2025-10-25 10:00:00', [('基金', HI1, 13077376.0, 0.27), ('基金', HI2, 5000000.0, 0.10),
                                                        ('QFII', HQ1, 2000000.0, 0.04)]),
    '2025-12-31': ('2026-03-27', '2026-04-01 10:00:00', [('基金', HI1, 13077376.0, 0.27), ('基金', HI2, 5000000.0, 0.10),
                                                        ('基金', HI3, 500000.0, 0.05), ('QFII', HQ1, 2000000.0, 0.04)]),
}
for rp, (ann, at, rows) in INST_ROWS.items():
    for itype, hid, shares, ratio in rows:
        put('institutional_holdings', {
            'code': '601808', 'holder_id': hid, 'inst_type': itype, 'report_period': rp, 'shares': shares,
            'ratio': ratio, 'fund_count': None, 'disclosure_scope': '机构持仓明细（季度）'},
            'r_i_%s_%s' % (rp, hid), ann, ('institutional_holdings:%s:%s' % (itype, hid), rp), at)

HP1 = normalize.ensure_shareholder(sh, '张三', 'person')
HP2 = normalize.ensure_shareholder(sh, '李四', 'person')
HP3 = normalize.ensure_shareholder(sh, '王五', 'person')
def tkey(date, name, etype, shares):
    return 'shareholder_transactions:%s' % normalize.txn_key(
        {'event_date': date, 'person_name': name, 'event_type': etype, 'shares': shares})


for _raw, _sh in (('r_t_1', 10000.0), ('r_t_1b', 5000.0)):
    put('shareholder_transactions', {
        'code': '601808', 'holder_id': HP1, 'person_name': '张三', 'role': '董事', 'event_date': '2025-11-05',
        'event_type': '减持', 'plan_status': 'completed', 'shares': _sh, 'price': 15.2, 'currency': 'CNY'},
        _raw, '2025-11-07', (tkey('2025-11-05', '张三', '减持', _sh), '2025-11-05'), '2025-11-08 10:00:00')
put('shareholder_transactions', {
    'code': '601808', 'holder_id': HP2, 'person_name': '李四', 'role': '监事', 'event_date': '2025-12-01',
    'event_type': '增持', 'plan_status': 'planned', 'shares': 5000.0, 'price': 14.8, 'currency': 'CNY'},
    'r_t_2', '2025-12-02', (tkey('2025-12-01', '李四', '增持', 5000.0), '2025-12-01'), '2025-12-03 10:00:00')
put('shareholder_transactions', {
    'code': '601808', 'holder_id': HP3, 'person_name': '王五', 'role': '高管', 'event_date': '2026-02-01',
    'event_type': '减持', 'plan_status': 'completed', 'shares': 2000.0, 'price': 14.1, 'currency': 'CNY'},
    'r_t_3', None)

for sd, shares, ratio in (('2026-06-30', 30000000.0, 1.10), ('2026-09-30', 33000000.0, 1.23)):
    put('equity_pledges', {
        'code': '601808', 'holder_id': 'agg_total', 'stat_date': sd, 'pledge_shares': shares,
        'pledge_ratio': ratio, 'denominator_basis': '总股本（东财质押比例快照）', 'new_pledge': None,
        'released_pledge': None}, 'r_p_' + sd, None)

UN = [('2014-04-14', '首发原股东限售股份', 50000000.0, 50000000.0, '2014-04-01', '2026-01-03 10:00:00'),
      ('2027-06-30', '定向增发机构配售股份', 1000000.0, None, '2026-01-05', '2026-01-06 10:00:00'),
      ('2022-05-10', '股权激励限售股份', 200000.0, None, None, None)]
for i, (ud, utype, shares, actual, ann, at) in enumerate(UN):
    put('share_unlocks', {
        'code': '601808', 'unlock_date': ud, 'unlock_type': utype, 'shares': shares, 'actual_list_date': None,
        'actual_unlock_shares': actual, 'ratio_total': 0.01, 'ratio_float': 0.02, 'holder_type': None},
        'r_u_%d' % i, ann, ('share_unlocks:%s' % utype, ud) if ann else None, at or '2026-01-02 10:00:00')

# P0-1/P1-10/P1-2 额外夹具：未来公告的交易/质押、从未采集代码、成功 0 行抓取记录
put('shareholder_transactions', {
    'code': '600002', 'holder_id': None, 'person_name': '赵六', 'role': '董事', 'event_date': '2027-05-01',
    'event_type': '减持', 'plan_status': 'completed', 'shares': 100.0, 'price': 10.0, 'currency': 'CNY'},
    'r_fut_tx', '2027-06-01')
put('equity_pledges', {
    'code': '600002', 'holder_id': 'agg_total', 'stat_date': '2027-03-31', 'pledge_shares': 1000.0,
    'pledge_ratio': 0.1, 'denominator_basis': '总股本', 'new_pledge': None, 'released_pledge': None},
    'r_fut_pl', '2027-06-01')
store.insert_fetch_run(sh, {
    'run_id': 'run_empty_unlock', 'source_id': 'akshare_em:stock_restricted_release_queue_em',
    'provider_key': 'akshare_em', 'dataset': 'share_unlocks', 'params_json': json.dumps({'symbol': '600001'}),
    'fetched_at': '2026-12-30 09:00:00', 'started_at': '2026-12-30 09:00:00', 'row_count': 0,
    'quality_status': 'ok', 'raw_ids_json': '[]'})
# P2-1 不连续期次（2013/2018/2023）不得判 trend_ready
for sd, hc in (('2013-06-30', 1000), ('2018-06-30', 2000), ('2023-06-30', 3000)):
    put('shareholder_counts', {
        'code': '600000', 'stat_date': sd, 'holder_count': hc, 'avg_shares': 1.0, 'avg_mkt_value': 1.0,
        'mkt_value_date': sd, 'mkt_value_basis': 'x', 'total_shares': 1000.0, 'share_change_reason': None},
        'r_c_600000_' + sd, sd)
# P2-4 冲突席位：600006 两席正常 + 一席多源冲突
HOK1 = normalize.ensure_shareholder(sh, '正常股东甲', 'holder')
HOK2 = normalize.ensure_shareholder(sh, '正常股东乙', 'holder')
HCF = normalize.ensure_shareholder(sh, '冲突股东丙', 'holder')
for hid, nm, rank, shares, ratio, raw, sid in (
        (HOK1, '正常股东甲', 1, 500000000.0, 50.0, 'r_600006_a', 'akshare_em:test'),
        (HOK2, '正常股东乙', 2, 200000000.0, 20.0, 'r_600006_b', 'akshare_em:test'),
        (HCF, '冲突股东丙', 3, 100000000.0, 10.0, 'r_600006_c1', 'akshare_em:test'),
        (HCF, '冲突股东丙', 3, 120000000.0, 12.0, 'r_600006_c2', 'tushare:test')):
    put('shareholder_holdings', {
        'code': '600006', 'holder_id': hid, 'report_period': '2025-12-31', 'shares': shares, 'ratio': ratio,
        'rank': rank, 'holding_change': None, 'classify': None, 'name_as_reported': nm},
        raw, '2026-03-27', source_id=sid, provider='akshare_em' if sid.startswith('akshare') else 'tushare')
# P2-10 最新期股东户数冲突 → overview 不回退旧期
for raw, sid, hc in (('r_600005_c1', 'akshare_em:test', 90000), ('r_600005_c2', 'tushare:test', 95000)):
    put('shareholder_counts', {
        'code': '600005', 'stat_date': '2025-12-31', 'holder_count': hc, 'avg_shares': 1.0, 'avg_mkt_value': 1.0,
        'mkt_value_date': '2025-12-31', 'mkt_value_basis': 'x', 'total_shares': 1000.0,
        'share_change_reason': None}, raw, '2026-03-27', source_id=sid,
        provider='akshare_em' if sid.startswith('akshare') else 'tushare')
for _c5 in ('600005', '601808'):
    normalize.insert_financial_report(sh, normalize.normalize_statement('income', {
        'REPORT_DATE': '2025-12-31', 'REPORT_TYPE': '年报', 'NOTICE_DATE': '2026-03-27',
        'UPDATE_DATE': '2026-03-27', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0,
        'OPERATE_PROFIT': 100.0, 'TOTAL_PROFIT': 100.0, 'NETPROFIT': 80.0, 'PARENT_NETPROFIT': 70.0}, {
        'code': _c5, 'source_id': 'akshare_em:test', 'source_record_id': 'r_%s_inc' % _c5,
        'provider_key': 'akshare_em', 'raw_ref': 'r_%s_inc' % _c5, 'raw_version': '', 'data_version': 1,
        'fetched_at': '2026-01-01 09:00:00'}))
_inc5 = {'REPORT_DATE': '2025-12-31', 'REPORT_TYPE': '年报', 'NOTICE_DATE': '2026-03-27',
         'UPDATE_DATE': '2026-03-27', 'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0,
         'OPERATE_PROFIT': 100.0, 'TOTAL_PROFIT': 100.0, 'NETPROFIT': 80.0, 'PARENT_NETPROFIT': 70.0}
normalize.insert_financial_report(sh, normalize.normalize_statement('income', _inc5, {
    'code': '600005', 'source_id': 'akshare_em:test', 'source_record_id': 'r_600005_inc',
    'provider_key': 'akshare_em', 'raw_ref': 'r_600005_inc', 'raw_version': '', 'data_version': 1,
    'fetched_at': '2026-01-01 09:00:00'}))
sh.commit()
sh.close()
os.environ['FUND_DB_PATH'] = SH_DB
api._CACHE.clear()
SBASE = {'code': '601808', 'as_of': '2026-12-31'}


def sh_get(path, **extra):
    params = dict(SBASE)
    params.update(extra)
    return call_api(path, params)[0]


c = sh_get('/api/fund/shareholders/count')
ser = c[1]['data']['series']
check('sh_count：3 期序列/环比变化/口径声明/趋势就绪', c[0] == 200 and c[1]['ok'] is True
      and [x['stat_date'] for x in ser] == ['2025-06-30', '2025-09-30', '2025-12-31']
      and ser[0]['holder_change'] is None and ser[1]['holder_change'] == 1065
      and abs(ser[1]['holder_change_pct'] - 1.33125) < 0.01 and ser[2]['holder_change'] == -6065
      and c[1]['data']['trend_ready'] is True
      and any('不等于主力吸筹' in w for w in c[1]['meta']['warnings']))
c_early = sh_get('/api/fund/shareholders/count', as_of='2025-10-01')
check('sh_count：公告日前仅 2025-06-30 可见 → partial/历史覆盖不足', c_early[0] == 200
      and c_early[1]['meta']['quality'] == 'partial'
      and c_early[1]['meta']['disclosure_status'] == '历史覆盖不足'
      and [x['stat_date'] for x in c_early[1]['data']['series'] if x['status'] == 'ok'] == ['2025-06-30'])
c_sk = sh_get('/api/fund/shareholders/count', mode='system_known')
check('sh_count：SK 模式有当时采用 → ok', c_sk[0] == 200 and c_sk[1]['ok'] is True
      and c_sk[1]['meta']['quality'] == 'ok')
c_sk_old = sh_get('/api/fund/shareholders/count', as_of='2025-09-01', mode='system_known')
check('sh_count：SK 历史时点未采集 → missing', c_sk_old[0] == 200 and c_sk_old[1]['ok'] is False
      and c_sk_old[1]['meta']['quality'] == 'missing')

t = sh_get('/api/fund/shareholders/top')
tps = {p['report_period']: p for p in t[1]['data']['periods']}
p0, p1, p2 = tps['2025-06-30'], tps['2025-09-30'], tps['2025-12-31']
check('sh_top：跨期新进/退出/增持/不变按实际持股数比较', t[0] == 200 and t[1]['ok'] is True
      and p0['changes'] == {'new': 0, 'exit': 0, 'increase': 0, 'decrease': 0, 'unchanged': 0}
      and p1['changes'] == {'new': 1, 'exit': 1, 'increase': 0, 'decrease': 0, 'unchanged': 2}
      and [e['name'] for e in p1['exited']] == ['退出股东乙']
      and p2['changes'] == {'new': 0, 'exit': 0, 'increase': 2, 'decrease': 0, 'unchanged': 1}
      and p2['holders'][1]['name'] == '香港中央结算(代理人)有限公司'
      and p2['holders'][1]['classify'] == 'increase' and p2['holders'][1]['shares_change'] == 10000000.0
      and p2['holders'][2]['shares_change'] == 4300000.0,
      json.dumps({k: v['changes'] for k, v in tps.items()}))
t_early = sh_get('/api/fund/shareholders/top', as_of='2025-09-01')
check('sh_top：2025-09-01 仅见 2025-06-30（未公告期无席位）', t_early[0] == 200
      and {p['report_period'] for p in t_early[1]['data']['periods'] if p['holders_count'] > 0} == {'2025-06-30'}
      and t_early[1]['meta']['quality'] == 'partial')

ins = sh_get('/api/fund/shareholders/institutions')
ips = {p['report_period']: p for p in ins[1]['data']['periods']}
g_last = {g['inst_type']: g for g in ips['2025-12-31']['groups']}
check('sh_institutions：按类型分组汇总 + 新进/连续持有 + 变化', ins[0] == 200 and ins[1]['ok'] is True
      and set(g_last) == {'基金', 'QFII'} and g_last['基金']['holders'] == 3
      and abs(g_last['基金']['shares_total'] - 18577376.0) < 1e-6
      and abs(g_last['基金']['ratio_total'] - 0.42) < 1e-9
      and g_last['基金']['new_count'] == 1 and g_last['基金']['exit_count'] == 0
      and g_last['基金']['hold_count'] == 2 and abs(g_last['基金']['change_shares'] - 500000.0) < 1e-6
      and abs(g_last['基金']['change_ratio'] - 0.05) < 1e-9
      and g_last['QFII']['change_shares'] == 0.0)

ev = sh_get('/api/fund/shareholders/events')
evs = ev[1]['data']['events']
check('sh_events：同日同人同向多笔逐笔返回；计划/完成分列；缺公告日入待核验', ev[0] == 200
      and ev[1]['ok'] is True and [e['event_date'] for e in evs] == ['2025-12-01', '2025-11-05', '2025-11-05']
      and [e['person_name'] for e in evs] == ['李四', '张三', '张三']
      and sorted(e['shares'] for e in evs if e['person_name'] == '张三') == [5000.0, 10000.0]
      and evs[0]['plan_status'] == 'planned' and evs[1]['plan_status'] == 'completed'
      and ev[1]['data']['plan_status_summary'] == {'completed': 2, 'planned': 1}
      and ev[1]['data']['pending_verification'] == 1)

cr = sh_get('/api/fund/shareholders/concentration')
cd = cr[1]['data']
check('sh_concentration：CR1/CR5/CR10 + 披露范围 HHI + 席位不足 partial', cr[0] == 200
      and abs(cd['cr1'] - 50.86) < 1e-9 and abs(cd['cr5'] - 88.86) < 1e-9 and abs(cd['cr10'] - 88.86) < 1e-9
      and abs(cd['hhi'] - 4008.12) < 0.02 and cd['seats_complete'] is False
      and cd['top_holder']['name'] == '中国海洋石油集团有限公司'
      and cd['top_holder']['meta']['raw_ref'] and len(cd['holders']) == 3
      and all(h.get('meta', {}).get('raw_ref') for h in cd['holders'])
      and cr[1]['meta']['quality'] == 'partial' and cr[1]['meta']['disclosure_status'] == '该期未披露'
      and any('非全体股东' in w for w in cr[1]['meta']['warnings']))

pg = sh_get('/api/fund/shareholders/pledge')
check('sh_pledge：公告日缺失记录不可见 → 待核验，不按 stat_date 顶替', pg[0] == 200 and pg[1]['ok'] is False
      and pg[1]['data']['series'] == [] and pg[1]['meta']['quality'] == 'missing'
      and pg[1]['meta']['disclosure_status'] == '待核验'
      and any('待核验' in w for w in pg[1]['meta']['warnings']))
pg_fut = sh_get('/api/fund/shareholders/pledge', code='600002')
check('sh_pledge：仅未来公告记录 → 该期未披露（不暴露未来）', pg_fut[0] == 200 and pg_fut[1]['ok'] is False
      and pg_fut[1]['meta']['disclosure_status'] == '该期未披露'
      and not any('待核验' in w for w in pg_fut[1]['meta']['warnings']))

ul = sh_get('/api/fund/shareholders/unlocks')
ub = {b['unlock_date']: b for b in ul[1]['data']['batches']}
check('sh_unlocks：预计/实际分离；缺公告日批次仅计数不返回明细', ul[0] == 200 and ul[1]['ok'] is True
      and set(ub) == {'2014-04-14', '2027-06-30'}
      and ub['2014-04-14']['stage'] == 'actual' and ub['2014-04-14']['actual_unlock_shares'] == 50000000.0
      and ub['2027-06-30']['stage'] == 'planned' and ub['2027-06-30']['actual_unlock_shares'] is None
      and ul[1]['data']['pending_verification_count'] == 1
      and 'pending_verification' not in ul[1]['data']
      and any('待核验' in w for w in ul[1]['meta']['warnings']))
ul_early = sh_get('/api/fund/shareholders/unlocks', as_of='2020-01-01')
check('sh_unlocks：as_of 早于公告日不泄露 2027 批次与 NULL 批次明细', ul_early[0] == 200
      and [b['unlock_date'] for b in ul_early[1]['data']['batches']] == ['2014-04-14']
      and ul_early[1]['data']['pending_verification_count'] == 1
      and '2027-06-30' not in json.dumps(ul_early[1]['data'])
      and '2022-05-10' not in json.dumps(ul_early[1]['data']))

pf = sh_get('/api/fund/shareholders/profile', holder_id=HA)
pd = pf[1]['data']
check('sh_profile：股东档案 + 持股历史 + 持有期跨度', pf[0] == 200 and pf[1]['ok'] is True
      and pd['holder_id'] == HA and pd['holder']['current_name'] == '中国海洋石油集团有限公司'
      and [x['report_period'] for x in pd['shareholdings']] == ['2025-12-31', '2025-09-30', '2025-06-30']
      and pd['holding_span']['times_held'] == 3 and pd['holding_span']['first_period'] == '2025-06-30')
pf_bad = sh_get('/api/fund/shareholders/profile', holder_id='h_nope')
check('sh_profile：holder 不存在 → 404 ok=false quality=missing', pf_bad[0] == 404 and pf_bad[1]['ok'] is False
      and pf_bad[1]['meta']['quality'] == 'missing')
os.environ['FUND_DB_PATH'] = FIXTURE
api._CACHE.clear()
ov_sh = call_api('/api/fund/overview', {'code': '601808', 'as_of': '2026-12-31'})[0][1]
check('overview 保留 shareholder_count 槽位（无采集时为 None）',
      'shareholder_count' in ov_sh['data']['summary'] and ov_sh['data']['summary']['shareholder_count'] is None)

# ---------- 阶段四补充：评审 P0/P1/P2 回归 ----------
os.environ['FUND_DB_PATH'] = SH_DB
api._CACHE.clear()
t1001 = sh_get('/api/fund/shareholders/top', as_of='2025-10-01')
check('P0-1 top 未公告期不参与 changes/exited 与 latest_period', t1001[0] == 200
      and [p['report_period'] for p in t1001[1]['data']['periods']] == ['2025-06-30']
      and t1001[1]['data']['latest_period'] == '2025-06-30'
      and t1001[1]['data']['periods'][0]['changes']['exit'] == 0
      and t1001[1]['data']['periods'][0]['exited'] == [], json.dumps(t1001[1], ensure_ascii=False)[:260])
ins1001 = sh_get('/api/fund/shareholders/institutions', as_of='2025-10-01')
check('P0-1 institutions 不返回不可见期 latest_period', ins1001[0] == 200
      and ins1001[1]['ok'] is False and ins1001[1]['data']['latest_period'] is None
      and ins1001[1]['data']['periods'] == [])
st_sh = sh_get('/api/fund/status', as_of='2026-12-31')[1]['data']['pending_verification']
check('P0-5 status 待核验清单覆盖质押/解禁/交易等股东表且 blocked',
      any(x['table'] == 'equity_pledges' and x['visibility'] == 'blocked' and x['announce_date'] is None for x in st_sh)
      and any(x['table'] == 'share_unlocks' and x['visibility'] == 'blocked' for x in st_sh)
      and any(x['table'] == 'shareholder_transactions' and x['visibility'] == 'blocked' for x in st_sh)
      and all('warning' in x for x in st_sh), json.dumps(st_sh[:3], ensure_ascii=False)[:300])
ev_un = sh_get('/api/fund/shareholders/events', code='600000')
ul_un = sh_get('/api/fund/shareholders/unlocks', code='600000')
ul_empty = sh_get('/api/fund/shareholders/unlocks', code='600001')
check('P1-2 从未采集 → missing 数据暂不可获取', ev_un[1]['ok'] is False
      and ev_un[1]['meta']['quality'] == 'missing'
      and ev_un[1]['meta']['disclosure_status'] == '数据暂不可获取'
      and ul_un[1]['ok'] is False and ul_un[1]['meta']['disclosure_status'] == '数据暂不可获取')
check('P1-2 成功抓取 0 行 → 无披露事项', ul_empty[1]['ok'] is True
      and ul_empty[1]['meta']['disclosure_status'] == '无披露事项', json.dumps(ul_empty[1], ensure_ascii=False)[:260])
ev_fut = sh_get('/api/fund/shareholders/events', code='600002')
check('P1-10 未来公告事件按该时点无可见记录处理', ev_fut[0] == 200 and ev_fut[1]['ok'] is False
      and ev_fut[1]['meta']['disclosure_status'] == '该期未披露'
      and ev_fut[1]['data']['pending_verification'] == 0
      and not any('待核验' in w for w in ev_fut[1]['meta']['warnings']), json.dumps(ev_fut[1], ensure_ascii=False)[:300])
c_gap = sh_get('/api/fund/shareholders/count', code='600000')
check('P2-1 不连续期次（2013/2018/2023）不判 trend_ready', c_gap[0] == 200
      and c_gap[1]['data']['trend_ready'] is False and len(c_gap[1]['data']['series']) == 3, json.dumps(c_gap[1]['data'].get('trend_ready')) + ' ' + str(c_gap[1].get('error')))
check('P2-2 股数按整数比较（+2000 股判 increase）',
      api._classify_change(2410002000.0, 2410000000.0) == 'increase'
      and api._classify_change(2410000000.0, 2410000000.0) == 'unchanged')
check('P2-3 十大股东席位不足 10 → quality partial', t[1]['meta']['quality'] == 'partial'
      and any('不足 10 席' in w for w in t[1]['meta']['warnings']))
cr6 = sh_get('/api/fund/shareholders/concentration', code='600006')
check('P2-4 冲突席位排除出 CR/HHI 并标注', cr6[0] == 200 and cr6[1]['data']['holders_count'] == 2
      and cr6[1]['data']['excluded_conflict_seats'] == 1
      and abs(cr6[1]['data']['cr1'] - 50.0) < 1e-9 and cr6[1]['data']['hhi'] == 2900.0
      and cr6[1]['meta']['quality'] == 'conflict'
      and any('冲突席位' in w for w in cr6[1]['meta']['warnings']))
check('P2-5 compared_to 与退出前十文案', p0['compared_to'] is None and p1['compared_to'] == '2025-06-30'
      and p2['compared_to'] == '2025-09-30' and p1['exited_note'] == '退出前十（不等于清仓）')
pf_old = sh_get('/api/fund/shareholders/profile', holder_id=HA, as_of='2020-01-01')
check('P1-5 profile 当时不可见股东按不存在（404）', pf_old[0] == 404 and pf_old[1]['ok'] is False)
pf_mid = sh_get('/api/fund/shareholders/profile', holder_id=HA, as_of='2025-10-01')
check('P1-5 profile 首末次/持股由闸门后记录现算', pf_mid[0] == 200
      and pf_mid[1]['data']['holder']['first_seen'] == '2025-08-22'
      and pf_mid[1]['data']['holder']['last_seen'] == '2025-08-22'
      and [h['report_period'] for h in pf_mid[1]['data']['shareholdings']] == ['2025-06-30'])
pf_inst = sh_get('/api/fund/shareholders/profile', holder_id=HI1)
check('P2-11 profile 支持机构持股（补查机构表）', pf_inst[0] == 200 and pf_inst[1]['ok'] is True
      and len(pf_inst[1]['data']['institutional_holdings']) == 2
      and pf_inst[1]['data']['holding_span']['times_institutional'] == 2)
ov_sh2 = call_api('/api/fund/overview', {'code': '601808', 'as_of': '2026-12-31'})[0][1]
check('P2-10 overview 机构持股已接入（最新期加总）且不再称尚未实现',
      ov_sh2['data']['summary']['institution_ratio'] == 0.46
      and ov_sh2['data']['summary']['shareholder_count'] == 75000
      and not any('机构持股比例（阶段四）尚未实现' in w for w in ov_sh2['meta']['warnings']))
ov_cf = sh_get('/api/fund/overview', code='600005')[1]
check('P2-10 overview 最新户数冲突不回退旧期', ov_cf['data']['summary']['shareholder_count'] is None
      and ov_cf['data']['summary_quality']['shareholder_count']['quality'] == 'conflict')

# ---------- P0-2 重述版本历史时点（独立库） ----------
rst_db = os.path.join(TMP, 'rst.db')
rconn = store.init_db(rst_db)
registry.register_all(rconn)


def add_rst(code, period, announce, update, npf, dv=1):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报', 'NOTICE_DATE': announce, 'UPDATE_DATE': update,
           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 100.0,
           'TOTAL_PROFIT': 100.0, 'NETPROFIT': npf, 'PARENT_NETPROFIT': npf * 0.9}
    chash = store.content_hash(raw)
    srid = '%s|%s' % (period, update)
    sid = 'akshare_em:stock_profit_sheet_by_report_em'
    rid = store.raw_id_for(sid, 'income', code, period, srid, update, chash)
    store.insert_raw_record(rconn, {
        'raw_id': rid, 'source_id': sid, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': update, 'content_hash': chash,
        'raw_json': json.dumps(raw, ensure_ascii=False), 'fetched_at': '2026-01-10 09:00:00',
        'announce_date': announce, 'announce_date_status': 'known', 'quality_status': 'ok',
        'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(rconn, normalize.normalize_statement('income', raw, {
        'code': code, 'source_id': sid, 'source_record_id': srid, 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': update, 'data_version': dv, 'fetched_at': '2026-01-10 09:00:00'}))


add_rst('601808', '2023-12-31', '2024-03-27', '2024-03-27', 100.0, dv=1)
add_rst('601808', '2023-12-31', '2024-03-27', '2025-09-30', 10.0, dv=2)
add_rst('601809', '2023-12-31', '2024-03-27', '2025-09-30', 10.0, dv=2)
rconn.commit()
rconn.close()
os.environ['FUND_DB_PATH'] = rst_db
api._CACHE.clear()
r1 = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2024-06-30', 'statement': 'income'})[0][1]
items1 = [x for x in r1['data']['statements']['income'] if x.get('report_period') == '2023-12-31'][0]['items']
check('P0-2 有非重述旧版时 as_of 选旧版（不选未来重述值）', r1['ok'] is True and items1['NETPROFIT'] == 100.0
      and r1['meta']['quality'] == 'ok')
r2 = call_api('/api/fund/reports', {'code': '601809', 'as_of': '2024-06-30', 'statement': 'income'})[0][1]
items2 = [x for x in r2['data']['statements']['income'] if x.get('report_period') == '2023-12-31'][0]
check('P0-2 仅有重述版时 reports 标 partial + 重述警告', r2['ok'] is True
      and items2['items']['NETPROFIT'] == 10.0 and r2['meta']['quality'] == 'partial'
      and any('重述' in w for w in r2['meta']['warnings'])
      and any('重述' in w for w in items2['meta']['warnings']))
m2 = call_api('/api/fund/metrics', {'code': '601809', 'as_of': '2024-06-30'})[0][1]
mb2 = {x['metric_key']: x for g in m2['data']['groups'].values() for x in g}
check('P0-2 仅有重述版时 metrics 标 partial + 重述警告', m2['ok'] is True
      and m2['meta']['quality'] == 'partial' and any('重述' in w for w in m2['meta']['warnings'])
      and mb2['net_margin']['quality'] == 'partial' and mb2['net_margin']['restated_after_as_of'] is True)
rk2 = call_api('/api/fund/risks', {'code': '601809', 'as_of': '2024-06-30'})[0][1]
check('P0-2 仅有重述版时 risks 标 partial + 重述警告', rk2['ok'] is True
      and rk2['meta']['quality'] == 'partial' and any('重述' in w for w in rk2['meta']['warnings'])
      and rk2['data']['restated_after_as_of'] is True)
r1_late = call_api('/api/fund/reports', {'code': '601808', 'as_of': '2025-10-01', 'statement': 'income'})[0][1]
items1l = [x for x in r1_late['data']['statements']['income'] if x.get('report_period') == '2023-12-31'][0]['items']
check('P0-2 重述公告日后可见新版', items1l['NETPROFIT'] == 10.0)

# ---------- P1-4 input_hash 纳入同业 raw_ref 与快照（独立库） ----------
hash_db = os.path.join(TMP, 'hash.db')
hconn = store.init_db(hash_db)
registry.register_all(hconn)


def add_hash_fact(code, period, announce, npf):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报', 'NOTICE_DATE': announce, 'UPDATE_DATE': announce,
           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 100.0,
           'TOTAL_PROFIT': 100.0, 'NETPROFIT': npf, 'PARENT_NETPROFIT': npf * 0.9}
    chash = store.content_hash(raw)
    srid = '%s|%s' % (period, announce)
    sid = 'akshare_em:stock_profit_sheet_by_report_em'
    rid = store.raw_id_for(sid, 'income', code, period, srid, announce, chash)
    store.insert_raw_record(hconn, {
        'raw_id': rid, 'source_id': sid, 'provider_key': 'akshare_em', 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': announce, 'content_hash': chash,
        'raw_json': json.dumps(raw, ensure_ascii=False), 'fetched_at': '2026-01-01 09:00:00',
        'announce_date': announce, 'announce_date_status': 'known', 'quality_status': 'ok',
        'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(hconn, normalize.normalize_statement('income', raw, {
        'code': code, 'source_id': sid, 'source_record_id': srid, 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': announce, 'data_version': 1, 'fetched_at': '2026-01-01 09:00:00'}))
    store.insert_adopted(hconn, {
        'adopted_id': store.new_id('adopt'), 'code': code, 'dataset': 'financial_reports:income',
        'period_key': period, 'as_of': '2026-01-02', 'adoption_rule_version': 'adopt-1.1',
        'chosen_raw_ref': rid, 'adoption_basis': 'priority_rule', 'confidence': 0.9, 'status': 'adopted',
        'adopted_by': 'test', 'adopted_at': '2026-01-02 10:00:00', 'announce_date': announce})


add_hash_fact('601808', '2025-12-31', '2026-03-27', 100.0)
add_hash_fact('600583', '2025-12-31', '2026-03-27', 80.0)
hconn.commit()
hconn.close()
peers_path = os.path.join(TMP, 'peers.json')
with open(peers_path, 'w', encoding='utf-8') as f:
    json.dump({'version': 'test', 'groups': [{
        'industry_code': 't', 'industry_name': '测试行业',
        'codes': ['601808', '600583', '600584', '600585', '600586', '600587'], 'valid_from': '2020-01-01'}]},
        f, ensure_ascii=False)
os.environ['FUND_DB_PATH'] = hash_db
os.environ['FUND_INDUSTRY_PEERS'] = peers_path
api._CACHE.clear()
h1 = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2026-12-31'})[0][1]['meta']['input_hash']
hconn = store.connect(hash_db)
add_hash_fact('600583', '2025-12-31', '2026-03-27', 5.0)
hconn.commit()
hconn.close()
api._CACHE.clear()
h2 = call_api('/api/fund/metrics', {'code': '601808', 'as_of': '2026-12-31'})[0][1]['meta']['input_hash']
check('P1-4 同业数据变化 → metrics input_hash 变化', h1 != h2 and len(h2) == 64)
s1 = snapshot.generate('601808', '2026-12-31', db_path=hash_db)
hconn = store.connect(hash_db)
add_hash_fact('600583', '2025-12-31', '2026-03-27', 7.0)
hconn.commit()
hconn.close()
s2 = snapshot.generate('601808', '2026-12-31', db_path=hash_db)
check('P1-4 同业变化后快照生成新 snapshot_id', s1['created'] is True and s2['created'] is True
      and s1['snapshot_id'] != s2['snapshot_id'] and s1['input_hash'] != s2['input_hash'])
os.environ.pop('FUND_INDUSTRY_PEERS', None)
os.environ['FUND_DB_PATH'] = FIXTURE
api._CACHE.clear()

# ---------- 第 3 轮评审回归（P0/P1/P2 API 层） ----------
R3_DB = os.path.join(TMP, 'r3_fixture.db')
r3 = store.init_db(R3_DB)
registry.register_all(r3)


def rput(table, rec, raw_ref, announce, adopt=None, adopted_at='2026-01-02 10:00:00',
         source_id='akshare_em:test', provider='akshare_em', data_version=1, **over):
    rec.update({'provider_key': provider, 'source_id': source_id, 'source_record_id': raw_ref,
                'raw_ref': raw_ref, 'raw_version': '', 'data_version': data_version,
                'normalize_version': normalize.NORMALIZE_VERSION, 'fetched_at': '2026-01-01 09:00:00',
                'is_restated': 0, 'announce_date': announce,
                'announce_date_status': 'known' if announce else 'missing',
                'disclosure_status': None, 'quality_status': 'ok'})
    rec.update(over)
    assert normalize.insert_fact(r3, table, rec), (table, raw_ref)
    if adopt and announce:
        store.insert_adopted(r3, {
            'adopted_id': store.new_id('adopt'), 'code': rec.get('code', '601808'), 'dataset': adopt[0],
            'period_key': adopt[1], 'as_of': adopted_at[:10], 'adoption_rule_version': 'adopt-1.1',
            'chosen_raw_ref': raw_ref, 'adoption_basis': 'priority_rule', 'confidence': 0.9,
            'status': 'adopted', 'adopted_by': 'test', 'adopted_at': adopted_at, 'announce_date': announce})


def r3_fr(code, period, announce, update, npf, sid='akshare_em:test', provider='akshare_em', dv=1,
          fetched='2026-01-01 09:00:00', srid=None, rtype='年报'):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': rtype, 'NOTICE_DATE': announce, 'UPDATE_DATE': update,
           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0, 'OPERATE_PROFIT': 100.0,
           'TOTAL_PROFIT': 100.0, 'NETPROFIT': npf, 'PARENT_NETPROFIT': npf * 0.9, 'TOTAL_ASSETS': 2000.0,
           'TOTAL_LIABILITIES': 1000.0, 'TOTAL_EQUITY': 1000.0, 'TOTAL_PARENT_EQUITY': 900.0,
           'TOTAL_CURRENT_ASSETS': 800.0, 'TOTAL_CURRENT_LIAB': 400.0}
    srid = srid or '%s|%s' % (period, update or '')
    chash = store.content_hash(raw)
    rid = store.raw_id_for(sid, 'income', code, period, srid, update or '', chash)
    store.insert_raw_record(r3, {
        'raw_id': rid, 'source_id': sid, 'provider_key': provider, 'dataset': 'income', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': update or '', 'content_hash': chash,
        'raw_json': json.dumps(raw, ensure_ascii=False), 'fetched_at': fetched,
        'announce_date': announce, 'announce_date_status': 'known' if announce else 'missing',
        'quality_status': 'ok', 'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(r3, normalize.normalize_statement('income', raw, {
        'code': code, 'source_id': sid, 'source_record_id': srid, 'provider_key': provider,
        'raw_ref': rid, 'raw_version': update or '', 'data_version': dv, 'fetched_at': fetched}))
    return rid


# P0-1 只换名次：全部 unchanged
RS1 = normalize.ensure_shareholder(r3, '换名股东甲', 'holder')
RS2 = normalize.ensure_shareholder(r3, '换名股东乙', 'holder')
for rp, ann, rows in (('2025-06-30', '2025-08-22', [(RS1, 1, 100.0), (RS2, 2, 50.0)]),
                      ('2025-09-30', '2025-10-24', [(RS1, 2, 100.0), (RS2, 1, 50.0)])):
    for hid, rank, sh in rows:
        rput('shareholder_holdings', {
            'code': '601900', 'holder_id': hid, 'report_period': rp, 'shares': sh, 'ratio': 1.0, 'rank': rank,
            'holding_change': None, 'classify': None, 'name_as_reported': 'n'}, 'r3_sw_%s_%s' % (rp, hid), ann)
# P2-2 中间期为全冲突期：compared_to 必须跳过它
R9 = normalize.ensure_shareholder(r3, '对比股东', 'holder')
for rp, ann, sh, raw, sid in (('2025-06-30', '2025-08-22', 100.0, 'r3_cmp_0', 'akshare_em:test'),
                              ('2025-09-30', '2025-10-24', 100.0, 'r3_cmp_1a', 'akshare_em:test'),
                              ('2025-09-30', '2025-10-24', 120.0, 'r3_cmp_1b', 'tushare:test'),
                              ('2025-12-31', '2026-03-27', 110.0, 'r3_cmp_2', 'akshare_em:test')):
    rput('shareholder_holdings', {
        'code': '601901', 'holder_id': R9, 'report_period': rp, 'shares': sh, 'ratio': 1.0, 'rank': 1,
        'holding_change': None, 'classify': None, 'name_as_reported': '对比股东'}, raw, ann,
        source_id=sid, provider='akshare_em' if sid.startswith('akshare') else 'tushare')
# P2-3 户数：旧的不连续点 + 最近连续段 + 同季多点取最后
for sd, hc, ann in (('2015-06-30', 100, '2015-08-01'), ('2025-06-30', 500, '2025-08-22'),
                    ('2025-09-15', 550, '2025-09-20'), ('2025-09-30', 600, '2025-10-24'),
                    ('2025-12-31', 650, '2026-03-27')):
    rput('shareholder_counts', {
        'code': '601902', 'stat_date': sd, 'holder_count': hc, 'avg_shares': 1.0, 'avg_mkt_value': 1.0,
        'mkt_value_date': sd, 'mkt_value_basis': 'x', 'total_shares': 1000.0, 'share_change_reason': None},
        'r3_cnt_' + sd, ann)
# P2-4 机构持股公告日 NULL → 待核验 + 数量
RI1 = normalize.ensure_shareholder(r3, '测试基金', '基金', key_kind='inst', id_key='T001')
for i in range(2):
    rput('institutional_holdings', {
        'code': '601903', 'holder_id': RI1, 'inst_type': '基金', 'report_period': '2025-12-31',
        'shares': 100.0 + i, 'ratio': 0.1, 'fund_count': None, 'disclosure_scope': 'x'},
        'r3_inst_%d' % i, None)
# P1-1 旧版机构借用公司公告日 + 旧版质押 derived_snapshot → 均不可见，但进 status 待核验
rput('institutional_holdings', {
    'code': '601904', 'holder_id': RI1, 'inst_type': '基金', 'report_period': '2025-12-31', 'shares': 100.0,
    'ratio': 0.1, 'fund_count': None, 'disclosure_scope': 'x'}, 'r3_leg_inst', '2026-03-27',
    source_id='akshare_em:stock_institute_hold_detail')
rput('equity_pledges', {
    'code': '601904', 'holder_id': 'agg_total', 'stat_date': '2025-12-31', 'pledge_shares': 1000.0,
    'pledge_ratio': 0.1, 'denominator_basis': '总股本', 'new_pledge': None, 'released_pledge': None},
    'r3_leg_pledge', '2025-12-31', announce_date_status='derived_snapshot')
# P1-7 有返回行但解析失败（error 运行）→ 数据暂不可获取
store.insert_fetch_run(r3, {
    'run_id': 'run_parse_err', 'source_id': 'akshare_em:stock_restricted_release_queue_em',
    'provider_key': 'akshare_em', 'dataset': 'share_unlocks', 'params_json': json.dumps({'symbol': '601905'}),
    'fetched_at': '2026-12-30 09:00:00', 'started_at': '2026-12-30 09:00:00', 'row_count': 5,
    'quality_status': 'error', 'error': '字段解析失败', 'raw_ids_json': '[]'})
# P0-3/P2-10 重述传播：601906 最新 Q3 + 上年末仅重述版；601907 本期仅重述版
r3_fr('601906', '2025-09-30', '2025-10-24', '2025-10-24', 60.0, dv=1, fetched='2025-10-25 09:00:00',
      rtype='三季报')
r3_fr('601906', '2024-12-31', '2025-03-27', '2026-01-01', 100.0, dv=2, fetched='2026-01-05 09:00:00')
r3_fr('601907', '2025-12-31', '2026-03-27', '2027-01-01', 80.0, dv=2, fetched='2027-01-05 09:00:00')
r3_fr('601908', '2024-12-31', '2025-03-27', '2025-03-27', 140.0, dv=1, fetched='2025-03-28 09:00:00')
r3_fr('601908', '2024-12-31', '2025-03-27', '2025-09-30', 10.0, dv=2, fetched='2025-09-30 09:00:00')
store.insert_adopted(r3, {
    'adopted_id': store.new_id('adopt'), 'code': '601908', 'dataset': 'financial_reports:income',
    'period_key': '2024-12-31', 'as_of': '2025-05-01', 'adoption_rule_version': 'adopt-manual-1.0',
    'chosen_raw_ref': store.raw_id_for('akshare_em:test', 'income', '601908', '2024-12-31',
                                       '2024-12-31|2025-03-27', '2025-03-27',
                                       store.content_hash({
                                           'REPORT_DATE': '2024-12-31', 'REPORT_TYPE': '年报',
                                           'NOTICE_DATE': '2025-03-27', 'UPDATE_DATE': '2025-03-27',
                                           'CURRENCY': 'CNY', 'TOTAL_OPERATE_INCOME': 1000.0, 'OPERATE_COST': 600.0,
                                           'OPERATE_PROFIT': 100.0, 'TOTAL_PROFIT': 100.0, 'NETPROFIT': 140.0,
                                           'PARENT_NETPROFIT': 126.0, 'TOTAL_ASSETS': 2000.0,
                                           'TOTAL_LIABILITIES': 1000.0, 'TOTAL_EQUITY': 1000.0,
                                           'TOTAL_PARENT_EQUITY': 900.0, 'TOTAL_CURRENT_ASSETS': 800.0,
                                           'TOTAL_CURRENT_LIAB': 400.0})),
    'adoption_basis': 'authority', 'confidence': 1.0, 'status': 'adopted',
    'adopted_by': 'manual:reviewer', 'adopted_at': '2025-05-01 10:00:00', 'announce_date': '2025-03-27'})
def r3_bal(code, period, announce, update, dv=1, fetched='2026-01-01 09:00:00'):
    raw = {'REPORT_DATE': period, 'REPORT_TYPE': '年报' if period.endswith('12-31') else '三季报',
           'NOTICE_DATE': announce, 'UPDATE_DATE': update, 'CURRENCY': 'CNY', 'TOTAL_ASSETS': 2000.0,
           'TOTAL_LIABILITIES': 1000.0, 'TOTAL_EQUITY': 1000.0, 'TOTAL_PARENT_EQUITY': 900.0,
           'TOTAL_CURRENT_ASSETS': 800.0, 'TOTAL_CURRENT_LIAB': 400.0, 'INVENTORY': 100.0,
           'ACCOUNTS_RECE': 200.0, 'FIXED_ASSET': 500.0, 'MONETARYFUNDS': 100.0, 'SHARE_CAPITAL': 100.0}
    sid = 'akshare_em:test'
    srid = '%s|%s' % (period, update or '')
    chash = store.content_hash(raw)
    rid = store.raw_id_for(sid, 'balance', code, period, srid, update or '', chash)
    store.insert_raw_record(r3, {
        'raw_id': rid, 'source_id': sid, 'provider_key': 'akshare_em', 'dataset': 'balance', 'code': code,
        'period_key': period, 'source_record_id': srid, 'raw_version': update or '', 'content_hash': chash,
        'raw_json': json.dumps(raw, ensure_ascii=False), 'fetched_at': fetched,
        'announce_date': announce, 'announce_date_status': 'known', 'quality_status': 'ok',
        'normalize_version': normalize.NORMALIZE_VERSION})
    normalize.insert_financial_report(r3, normalize.normalize_statement('balance', raw, {
        'code': code, 'source_id': sid, 'source_record_id': srid, 'provider_key': 'akshare_em',
        'raw_ref': rid, 'raw_version': update or '', 'data_version': dv, 'fetched_at': fetched}))


r3_bal('601906', '2025-09-30', '2025-10-24', '2025-10-24', dv=1, fetched='2025-10-25 09:00:00')
r3_bal('601906', '2024-12-31', '2025-03-27', '2026-01-01', dv=2, fetched='2026-01-05 09:00:00')
r3.commit()
r3.close()
os.environ['FUND_DB_PATH'] = R3_DB
api._CACHE.clear()

sw = call_api('/api/fund/shareholders/top', {'code': '601900', 'as_of': '2026-12-31'})[0][1]
swp = {x['report_period']: x for x in sw['data']['periods']}
check('P0-1 只互换名次：new=0 exit=0 全部 unchanged',
      swp['2025-09-30']['changes'] == {'new': 0, 'exit': 0, 'increase': 0, 'decrease': 0, 'unchanged': 2}
      and swp['2025-09-30']['exited'] == [], json.dumps(swp['2025-09-30']['changes']))
cmp_ = call_api('/api/fund/shareholders/top', {'code': '601901', 'as_of': '2026-12-31'})[0][1]
cmpp = {x['report_period']: x for x in cmp_['data']['periods']}
check('P2-2 遇全冲突期后 compared_to 与实际对比期一致',
      cmpp['2025-12-31']['compared_to'] == '2025-06-30'
      and cmpp['2025-12-31']['changes']['increase'] == 1, json.dumps(cmpp['2025-12-31']['compared_to']))
cnt3 = call_api('/api/fund/shareholders/count', {'code': '601902', 'as_of': '2026-12-31'})[0][1]
check('P2-3 户数趋势只看最近连续段（旧不连续点不阻塞）+ 同季取最后点',
      cnt3['data']['trend_ready'] is True and cnt3['data']['periods'] == 5
      and cnt3['data']['latest']['stat_date'] == '2025-12-31', str(cnt3['data']['trend_ready']))
inst3 = call_api('/api/fund/shareholders/institutions', {'code': '601903', 'as_of': '2026-12-31'})[0][1]
check('P2-4 机构持股存在公告日 NULL 记录 → 待核验 + 数量',
      inst3['ok'] is False and inst3['meta']['disclosure_status'] == '待核验'
      and inst3['data']['pending_verification_count'] == 2
      and any('待核验' in w for w in inst3['meta']['warnings']))
leg_inst = call_api('/api/fund/shareholders/institutions', {'code': '601904', 'as_of': '2026-12-31'})[0][1]
leg_pl = call_api('/api/fund/shareholders/pledge', {'code': '601904', 'as_of': '2026-12-31'})[0][1]
check('P1-1 旧版机构借用公告日与旧版质押 derived_snapshot 均不进可见视图',
      leg_inst['data']['periods'] == [] and leg_pl['data']['series'] == []
      and leg_inst['data']['pending_verification_count'] == 1
      and leg_pl['meta']['disclosure_status'] == '待核验')
st3 = call_api('/api/fund/status', {'code': '601904', 'as_of': '2026-12-31'})[0][1]['data']
check('P2-5 status 待核验清单含旧版遗留、各表总数与截断标记',
      st3['pending_verification_counts'].get('institutional_holdings') == 1
      and st3['pending_verification_counts'].get('equity_pledges') == 1
      and st3['pending_verification_truncated'] is False
      and any(x['table'] == 'institutional_holdings' and x.get('pending_reason')
              for x in st3['pending_verification'])
      and any(x['table'] == 'equity_pledges' and '顶替' in (x.get('pending_reason') or '')
              for x in st3['pending_verification']))
ul_err = call_api('/api/fund/shareholders/unlocks', {'code': '601905', 'as_of': '2026-12-31'})[0][1]
check('P1-7 有返回行但解析失败（error 运行）→ 数据暂不可获取，不是无披露事项',
      ul_err['ok'] is False and ul_err['meta']['disclosure_status'] == '数据暂不可获取')
m906 = call_api('/api/fund/metrics', {'code': '601906', 'as_of': '2025-11-01'})[0][1]
mb906 = {x['metric_key']: x for g in m906['data']['groups'].values() for x in g}
check('P0-3 Q3 上年末仅重述版：metrics 标 partial + ROE restated',
      m906['ok'] is True and m906['meta']['quality'] == 'partial'
      and any('重述' in w for w in m906['meta']['warnings'])
      and mb906['roe']['restated_after_as_of'] is True and mb906['roe']['quality'] == 'partial'
      and mb906['net_margin']['restated_after_as_of'] is False)
r906 = call_api('/api/fund/risks', {'code': '601906', 'as_of': '2025-11-01'})[0][1]
o906 = call_api('/api/fund/overview', {'code': '601906', 'as_of': '2025-11-01'})[0][1]
check('P0-3 重述标记传播到 risks / overview',
      r906['data']['restated_after_as_of'] is True and r906['meta']['quality'] == 'partial'
      and o906['data']['summary_quality']['roe']['quality'] == 'partial')
o907 = call_api('/api/fund/overview', {'code': '601907', 'as_of': '2026-12-31'})[0][1]
check('P2-10 overview 单项来自仅重述版时单项质量标 partial',
      o907['data']['summary_quality']['revenue']['quality'] == 'partial'
      and any('仅重述版' in w for w in o907['meta']['warnings']))
rep908 = call_api('/api/fund/reports', {'code': '601908', 'as_of': '2026-01-01'})[0][1]
rep908_sk = call_api('/api/fund/reports', {'code': '601908', 'as_of': '2026-01-01',
                                           'mode': 'system_known'})[0][1]
row908 = next(x for x in rep908['data']['statements']['income'] if x.get('report_period') == '2024-12-31')
check('P0-2 人工采用后更新版本：reports PI/SK 均 conflict + 需重新核对警告',
      rep908['meta']['quality'] == 'conflict' and rep908_sk['meta']['quality'] == 'conflict'
      and row908.get('status') == 'conflict'
      and any('需重新核对' in w for w in row908['meta']['warnings']))
rep908_early = call_api('/api/fund/reports', {'code': '601908', 'as_of': '2025-06-30'})[0][1]
row908e = next(x for x in rep908_early['data']['statements']['income']
               if x.get('report_period') == '2024-12-31')
check('P0-2 更正日前 as_of 仍返回 v1=140 且质量 ok',
      row908e.get('items', {}).get('NETPROFIT') == 140.0 and rep908_early['meta']['quality'] == 'ok')
# P2-8 缓存键含数据库路径：切到不存在的库不返回另一库旧缓存
_ = call_api('/api/fund/shareholders/top', {'code': '601900', 'as_of': '2026-12-31'})
os.environ['FUND_DB_PATH'] = os.path.join(TMP, 'no_such_db_r3.db')
_st, _d = call_api('/api/fund/shareholders/top', {'code': '601900', 'as_of': '2026-12-31'})[0]
check('P2-8 缓存键含数据库路径（缺库不返回其他库旧缓存）',
      _st == 503 and _d.get('meta', {}).get('stale') is not True)
os.environ['FUND_DB_PATH'] = FIXTURE
api._CACHE.clear()

# 运行期异常：handle 第二层捕获 500，单次 send
orig_exec = api._execute


def boom(*a, **k):
    raise RuntimeError('injected business failure')


api._execute = boom
api._CACHE.clear()
try:
    sent = call_api('/api/fund/status', {'code': '601808'})
    check('运行期注入 RuntimeError → 500 JSON 包络', len(sent) == 1 and sent[0][0] == 500
          and sent[0][1]['ok'] is False and sent[0][1]['meta']['quality'] == 'error')
finally:
    api._execute = orig_exec

# DB 缺失 → 503（无陈旧缓存）
api._CACHE.clear()
os.environ['FUND_DB_PATH'] = os.path.join(TMP, 'no_such.db')
sent = call_api('/api/fund/status', {'code': '601808', 'as_of': '2030-01-01'})
check('DB 缺失 → 503 quality=missing', len(sent) == 1 and sent[0][0] == 503
      and sent[0][1]['meta']['quality'] == 'missing')
os.environ['FUND_DB_PATH'] = FIXTURE

# DB 繁忙：有陈旧缓存 → 200 stale；无缓存 → 503 且 <200ms
api._CACHE.clear()
warm = call_api('/api/fund/status', {'code': '601808', 'as_of': '2031-01-01'})
key_used = list(api._CACHE.keys())
check('预热缓存成功', warm[0][0] == 200 and len(key_used) == 1)
for k in key_used:
    api._CACHE[k]['stamp'] = ('forced_stale',)
orig_open = api._open_ro


def locked():
    raise sqlite3.OperationalError('database is locked')


api._open_ro = locked
try:
    stale = call_api('/api/fund/status', {'code': '601808', 'as_of': '2031-01-01'})[0]
    check('DB 繁忙且有缓存 → 200 stale=true',
          stale[0] == 200 and stale[1]['meta']['stale'] is True
          and 'db_busy_timeout' in stale[1]['meta']['warnings']
          and 'stale_cache_used' in stale[1]['meta']['warnings'])
    api._CACHE.clear()
    t0 = time.monotonic()
    busy = call_api('/api/fund/status', {'code': '601808', 'as_of': '2031-01-01'})[0]
    dt = (time.monotonic() - t0) * 1000
    check('DB 繁忙且无缓存 → 503（<200ms）', busy[0] == 503 and busy[1]['ok'] is False
          and 'db_busy_timeout' in busy[1]['meta']['warnings'], '%.1fms' % dt)
    check('降级耗时 < 200ms', dt < 200, '%.1fms' % dt)
finally:
    api._open_ro = orig_open
    api._CACHE.clear()


# ---------- D. 真实 HTTP 集成（端口 8127，夹具库） ----------
def boot(port, db, cwd=ROOT):
    env = dict(os.environ, KLINE_PORT=str(port), KLINE_TLS_PORT='0', KLINE_HTTP='1', PYTHONIOENCODING='utf-8',
               KLINE_DRY_OPEN='1', FUND_DB_PATH=db)
    env.pop('KLINE_LAN', None)
    p = subprocess.Popen([PY, 'server.py'], cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            s = socket.create_connection(('127.0.0.1', port), timeout=0.5)
            s.close()
            return p
        except OSError:
            time.sleep(0.2)
    p.kill()
    raise RuntimeError('server boot timeout on %d' % port)


def req(port, path, method='GET', host=None, headers=None, body=b'', length=None):
    host = host or ('127.0.0.1:%d' % port)
    s = socket.create_connection(('127.0.0.1', port), timeout=20)
    lines = ['%s %s HTTP/1.1' % (method, path), 'Host: ' + host, 'Connection: close']
    for k, v in (headers or {}).items():
        lines.append('%s: %s' % (k, v))
    if length is not None:
        lines.append('Content-Length: %d' % length)
    s.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode() + body)
    buf = b''
    while True:
        b = s.recv(65536)
        if not b:
            break
        buf += b
    s.close()
    head, _, body_out = buf.partition(b'\r\n\r\n')
    status = head.split(b'\r\n')[0].decode() if head else ''
    return status, head.decode('utf-8', 'replace'), body_out


p = boot(8127, FIXTURE)
try:
    ok19 = True
    for ep in ENDPOINTS:
        q = 'code=601808&as_of=2026-12-31' + ('&holder_id=h1' if ep.endswith('/profile') else '')
        st, hd, body = req(8127, ep + '?' + q)
        try:
            d = json.loads(body)
        except ValueError:
            d = {}
        exp_st = '404' if ep.endswith('/profile') else '200'
        if exp_st not in st or d.get('query_mode') != 'public_information' or 'meta' not in d:
            ok19 = False
            print('  http endpoint fail:', ep, st, body[:100])
    check('HTTP 19 端点 200(profile 不存在 holder 时 404) + 统一包络', ok19)

    st, hd, body = req(8127, '/api/fund/reports?code=601808&as_of=2025-06-30')
    d_pi = json.loads(body)
    st2, hd2, body2 = req(8127, '/api/fund/reports?code=601808&as_of=2025-06-30&mode=system_known')
    d_sk = json.loads(body2)
    check('HTTP 双模式差异（2024 公告/2026 采集）', d_pi.get('ok') is True and d_sk.get('ok') is False
          and d_sk['meta']['quality'] == 'missing')
    st, hd, body = req(8127, '/api/fund/reports?code=601808&as_of=2026-06-30')
    d_pi2 = json.loads(body)
    st, hd, body = req(8127, '/api/fund/reports?code=601808&as_of=2026-06-30&mode=public_information')
    check('HTTP 缺省 mode 与显式 PI 一致', json.loads(body) == d_pi2)

    for name, path, exp in [('未知端点', '/api/fund/nope', '404'), ('尾斜杠', '/api/fund/', '404'),
                            ('无斜杠', '/api/fund', '404')]:
        st, hd, body = req(8127, path)
        check('HTTP %s → 404' % name, exp in st, st)
    st, hd, body = req(8127, '/api/fund/status?code=601808', host='evil.com:8127')
    check('HTTP Host evil → 403', '403' in st, st)
    st, hd, body = req(8127, '/api/fund/status?code=601808', headers={'Origin': 'http://evil.com'})
    check('HTTP 跨站 Origin 无 ACAO', '200' in st and 'access-control-allow-origin' not in hd.lower())
    st, hd, body = req(8127, '/api/fund/status?code=601808', headers={'Origin': 'http://127.0.0.1:8127'})
    check('HTTP 本机 Origin 回显 ACAO', '200' in st and 'access-control-allow-origin: http://127.0.0.1:8127' in hd.lower())
    st, hd, body = req(8127, '/api/fund/status', method='POST', length=0)
    check('HTTP POST /api/fund/status → 404', '404' in st, st)
    st, hd, body = req(8127, '/api/fund/metrics?code=601808&group=bad')
    check('HTTP group 越界 → 400', '400' in st, st)
    st, hd, body = req(8127, '/api/fund/status?code=601808&mode=foo')
    check('HTTP 非法 mode → 400', '400' in st, st)
    for path in ('/data/fundamentals.db', '/data/fundamentals.db-wal', '/data/fundamentals.db-shm',
                 '/tools/fundamentals.db', '/tools/fundamentals.db-wal', '/tools/fundamentals.db-shm',
                 '/fundamentals/api.py', '/fundamentals/guard.py', '/fundamentals/store.py'):
        st, hd, body = req(8127, path)
        check('HTTP 静态敏感文件 %s → 404' % path, '404' in st, st)

    # 异常后主服务其余路由仍 200
    for path in ('/api/version', '/kline.html'):
        st, hd, body = req(8127, path)
        check('HTTP 后续路由 %s 仍 200' % path, '200' in st, st)
finally:
    p.kill()
    p.wait(timeout=10)

# ---------- E. 真实 HTTP 导入失败隔离（临时副本包 + 临时 server，端口 8128/8129） ----------
for idx, (name, broken_code) in enumerate([('syntax', 'def broken(:\n'), ('missing', None)]):
    port = 8128 + idx
    d = tempfile.mkdtemp(prefix='fund_srv_')
    shutil.copy2(os.path.join(ROOT, 'server.py'), os.path.join(d, 'server.py'))
    pkg = os.path.join(d, 'fundamentals')
    os.makedirs(pkg)
    open(os.path.join(pkg, '__init__.py'), 'w').close()
    shutil.copy2(os.path.join(ROOT, 'fundamentals', 'guard.py'), os.path.join(pkg, 'guard.py'))
    if broken_code is not None:
        with open(os.path.join(pkg, 'api.py'), 'w', encoding='utf-8') as f:
            f.write(broken_code)
    sp = boot(port, FIXTURE, cwd=d)
    try:
        st, hd, body = req(port, '/api/fund/status?code=601808')
        try:
            d2 = json.loads(body)
        except ValueError:
            d2 = {}
        check('HTTP 导入故障(%s) → 503 JSON 未断连' % name,
              '503' in st and d2.get('ok') is False and d2.get('meta', {}).get('stage') == 'import_or_dispatch',
              st + ' ' + body[:80].decode('utf-8', 'replace'))
        st2, _, _ = req(port, '/api/version')
        check('HTTP 导入故障(%s) 后 /api/version 仍 200' % name, '200' in st2, st2)
    finally:
        sp.kill()
        sp.wait(timeout=10)
        shutil.rmtree(d, ignore_errors=True)

if _ORIG_FUND_DB_PATH is None:
    os.environ.pop('FUND_DB_PATH', None)
else:
    os.environ['FUND_DB_PATH'] = _ORIG_FUND_DB_PATH
shutil.rmtree(TMP, ignore_errors=True)
print('\nAPI/异常隔离测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
