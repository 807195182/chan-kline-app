"""第二阶段回归门禁：server.py 严格 +1/-0、包结构/哈希、禁改文件、既有基线不回退。

用法：python tests/fundamentals_regression_test.py
"""
import ast
import hashlib
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
BASE_COMMIT = 'c7c6cc5'
GUARD_SHA256 = '22873c77964d8a449e658464bcad356ffa1298fd518e4686cfdd1959b1e1b8a5'
FUND_LINE = ("        if u.path.startswith('/api/fund/'): return "
             "__import__('fundamentals.guard', fromlist=['dispatch']).dispatch(u, one, self._send)")

PASS, FAIL = 0, []


def check(name, cond, extra=''):
    global PASS
    if cond:
        PASS += 1
        print('PASS %-52s %s' % (name, extra))
    else:
        FAIL.append(name)
        print('FAIL %-52s %s' % (name, extra))


def run(args, timeout=240):
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding='utf-8', errors='replace',
                          timeout=timeout)


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


# 1) server.py 严格 +1/-0 且仅新增分派行
r = run(['git', 'diff', '--numstat', BASE_COMMIT, '--', 'server.py'])
check('server.py 相对 c7c6cc5 恰为 +1/-0', r.stdout.strip() == '1\t0\tserver.py', r.stdout.strip())
server_lines = open(os.path.join(ROOT, 'server.py'), encoding='utf-8').read().splitlines()
idx = [i for i, ln in enumerate(server_lines) if ln == FUND_LINE]
check('分派行内容与位置精确', len(idx) == 1 and server_lines[idx[0] + 1] == "        if u.path.startswith('/api/'):",
      str(idx))

# 2) 禁改文件哈希与基线一致
PROTECTED = ['chan.js', 'strategy.js', 'app.js', 'kline.html', 'sw.js', 'boot.js', 'notify_scan.js',
             'source_adapters.py', 'dispatcher.py', 'tests/chan.test.js', 'tests/sectest.py', 'tests/smoke.py',
             'AGENTS.md', 'CODE_RULES.md', '.gitignore', 'docs/README.md']
diff_protected = run(['git', 'diff', '--name-only', BASE_COMMIT, '--'] + PROTECTED).stdout.strip()
check('禁改文件相对基线零改动', diff_protected == '', diff_protected)
hash_ok = True
for p in PROTECTED:
    base = run(['git', 'show', '%s:%s' % (BASE_COMMIT, p)])
    cur = open(os.path.join(ROOT, p), 'rb').read()
    if base.returncode != 0 or sha256_bytes(base.stdout.encode('utf-8').replace(b'\r\n', b'\n')) != \
            sha256_bytes(cur.replace(b'\r\n', b'\n')):
        hash_ok = False
        print('  hash mismatch:', p)
check('禁改文件内容哈希不变', hash_ok)

# 3) 包结构契约：空 __init__、guard 仅 importlib、哈希受检
init_path = os.path.join(ROOT, 'fundamentals', '__init__.py')
guard_path = os.path.join(ROOT, 'fundamentals', 'guard.py')
check('fundamentals/__init__.py 为空文件', os.path.getsize(init_path) == 0)
guard_bytes = open(guard_path, 'rb').read()
check('guard.py 哈希受检', sha256_bytes(guard_bytes) == GUARD_SHA256)
tree = ast.parse(guard_bytes.decode('utf-8'))
imports = []
for node in tree.body:
    if isinstance(node, ast.Import):
        imports.extend(a.name for a in node.names)
    elif isinstance(node, ast.ImportFrom):
        imports.append(node.module)
funcs = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
check('guard.py 仅 import importlib + 单一 dispatch', imports == ['importlib'] and funcs == ['dispatch'],
      '%s %s' % (imports, funcs))

# 4) 分析层/接口层不依赖第三方 SDK、不碰禁碰名称
STDLIB_OK = {'json', 'os', 're', 'sqlite3', 'time', 'datetime', 'hashlib', 'urllib', 'uuid', 'importlib',
             'argparse', 'sys', 'dataclasses', 'copy', 'threading', 'statistics', 'queue', 'subprocess',
             'decimal', 'collections', 'functools', 'typing', 'pathlib', 'tempfile', 'shutil'}
fund_files = []
for base, _dirs, files in os.walk(os.path.join(ROOT, 'fundamentals')):
    for f in files:
        if f.endswith('.py'):
            fund_files.append(os.path.join(base, f))
third_party_top = []
for p in fund_files:
    t = ast.parse(open(p, encoding='utf-8').read())
    for node in t.body:
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name.split('.')[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module.split('.')[0]]
        for m in mods:
            if m not in STDLIB_OK and m != 'fundamentals':
                third_party_top.append('%s:%s' % (os.path.basename(p), m))
check('fundamentals 顶层无第三方依赖（SDK 均延迟导入）', not third_party_top, ','.join(third_party_top))
forbidden = []
for p in fund_files:
    txt = open(p, encoding='utf-8').read()
    for tok in ('freezeBSHistory', 'freezeSegmentHistory', 'localStorage', "'holdings'", '"holdings"', 'holdings/'):
        if tok in txt:
            forbidden.append('%s:%s' % (os.path.basename(p), tok))
check('不触碰冻结/账本/浏览器存储', not forbidden, ','.join(forbidden))

# 5) 语法检查
r = run([PY, '-m', 'py_compile', 'server.py', 'fundamentals/store.py', 'fundamentals/timegate.py',
         'fundamentals/normalize.py', 'fundamentals/api.py', 'fundamentals/collect.py',
         'fundamentals/sources/base.py', 'fundamentals/sources/registry.py', 'fundamentals/sources/akshare_em.py',
         'fundamentals/sources/cninfo.py', 'fundamentals/sources/baostock.py',
         'fundamentals/conflicts.py', 'fundamentals/valuation.py',
         'fundamentals/score.py', 'fundamentals/link.py'])
check('python 语法检查', r.returncode == 0, r.stderr.strip()[:100])
r = run(['node', '--check', 'app.js', 'chan.js', 'tests/chan.test.js', 'strategy.js', 'notify_scan.js',
         'boot.js', 'sw.js', 'fundamentals/chan_eval.js'])
check('node --check 既有脚本', r.returncode == 0, r.stderr.strip()[:100])

# 6) 既有基线命令不回退
BASE_CMDS = [
    ('chan 112/112', ['node', 'tools/run_jest_lite.js', 'tests/chan.test.js'], '通过 112'),
    ('notify_scan 12/12', [PY, 'tests/notify_scan_test.py'], 'OK'),
    ('cert_renew 4/4', [PY, 'tests/cert_renew_test.py'], 'Ran 4 tests'),
    ('sw_startup', ['node', 'tests/sw_startup_test.js'], 'passed'),
    ('smoke', [PY, 'tests/smoke.py'], 'api/kline 000001 日'),
    ('sectest', [PY, 'tests/sectest.py'], '全部通过'),
    ('fundamentals unit 151', [PY, 'tests/fundamentals_unit_test.py'], '单元测试：151 通过，0 失败'),
    ('fundamentals api 125', [PY, 'tests/fundamentals_api_test.py'], 'API/异常隔离测试：125 通过，0 失败'),
    ('fundamentals valuation 68', [PY, 'tests/fundamentals_valuation_test.py'], '阶段五测试：68 通过，0 失败'),
    ('fundamentals stage6 51', [PY, 'tests/fundamentals_stage6_test.py'], '阶段六测试：51 通过，0 失败'),
]
for name, cmd, needle in BASE_CMDS:
    try:
        r = run(cmd)
        ok = r.returncode == 0 and needle in (r.stdout + r.stderr)
        tail = (r.stdout.strip().splitlines() or [''])[-1][:60]
        check('基线 %s' % name, ok, tail)
    except Exception as e:
        check('基线 %s' % name, False, str(e)[:80])

print('\n回归门禁：%d 通过，%d 失败 %s' % (PASS, len(FAIL), FAIL or ''))
sys.exit(1 if FAIL else 0)
