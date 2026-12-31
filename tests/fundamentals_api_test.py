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

from fundamentals import api, normalize, store, timegate  # noqa: E402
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
    ok = (len(sent) == 1 and sent[0][0] == 200 and isinstance(sent[0][1], dict)
          and 'ok' in sent[0][1] and sent[0][1].get('query_mode') == 'public_information'
          and isinstance(sent[0][1].get('meta'), dict)
          and {'quality', 'disclosure_status', 'warnings', 'data_coverage', 'stale'} <= set(sent[0][1]['meta']))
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
      and mcov['coverage_rule_version'] == '1.0' and 'overall' in mcov)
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
        if '200' not in st or d.get('query_mode') != 'public_information' or 'meta' not in d:
            ok19 = False
            print('  http endpoint fail:', ep, st, body[:100])
    check('HTTP 19 端点 200 + 统一包络', ok19)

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
    for path in ('/data/fundamentals.db', '/fundamentals/api.py', '/fundamentals/guard.py', '/fundamentals/store.py'):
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

shutil.rmtree(TMP, ignore_errors=True)
print('\nAPI/异常隔离测试：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
