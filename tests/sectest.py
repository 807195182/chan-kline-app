"""服务端安全回归：起临时端口，逐条验证 Host 校验 / CORS 白名单 / 路径穿越 /
账本目录隔离 / 有副作用 GET 的 CSRF 门槛 / POST 上限 / 预检。不碰 8000 上的实例。

用法：python tests/sectest.py
"""
import os, socket, subprocess, sys, time, urllib.parse

PY = sys.executable
FAILS = []


def boot(port, lan=False):
    env = dict(os.environ, KLINE_PORT=str(port), KLINE_TLS_PORT='0', KLINE_HTTP='1', PYTHONIOENCODING='utf-8', KLINE_DRY_OPEN='1')
    env['KLINE_LAN'] = '1' if lan else '0'
    p = subprocess.Popen([PY, 'server.py'], cwd='.', env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2.5)
    return p


def req(path, port, host=None, headers=None, method='GET', body=b'', length=None):
    host = host or ('127.0.0.1:%d' % port)
    s = socket.create_connection(('127.0.0.1', port), timeout=6)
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
    return head.split(b'\r\n')[0].decode(), head.decode('utf-8', 'replace'), body_out


def check(name, expect, got, extra=''):
    ok = expect in got
    if not ok:
        FAILS.append(name)
    print('%-34s %-26s %s %s' % (name, got, 'ok' if ok else 'FAIL(期望 %s)' % expect, extra))


def lan_host(port):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('8.8.8.8', 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        ip = '127.0.0.1'
    return '%s:%d' % (ip, port)


p = boot(8124)
H = '127.0.0.1:8124'
try:
    # 1) 正常静态资源
    st, hd, body = req('/kline.html', 8124)
    check('GET /kline.html', '200', st, 'len %d' % len(body))

    # 2) 源码 / 账本 / 工具目录 / 穿越 全部挡掉
    for name, path in [
        ('GET /server.py', '/server.py'),
        ('GET /holdings/trades.json', '/holdings/trades.json'),
        ('GET /holdings/汇总持仓.xlsx', '/holdings/' + urllib.parse.quote('汇总持仓.xlsx')),
        ('GET /tools/chan.txt', '/tools/chan.txt'),
        ('GET /../server.py', '/../server.py'),
        ('GET /%2e%2e/server.py', '/%2e%2e/server.py'),
        ('GET /nope.js', '/nope.js'),
    ]:
        st, hd, body = req(path, 8124)
        check(name, '404', st)

    # 3) DNS rebinding：Host 不是回环
    st, hd, body = req('/api/version', 8124, host='evil.com:8124')
    check('GET /api/version Host evil', '403', st)

    # 4) 本机正常接口仍可用（本站页面上下文）
    st, hd, body = req('/api/holdings', 8124, headers={'Sec-Fetch-Site': 'same-origin'})
    check('GET /api/holdings', '200', st, 'len %d' % len(body))

    # 5) 有副作用的 GET：CSRF 门槛
    st, hd, body = req('/api/holdings/open', 8124)
    check('open 无头无来源', '403', st)
    st, hd, body = req('/api/holdings/open', 8124, headers={
        'Referer': 'https://evil.com/a.html', 'Sec-Fetch-Site': 'cross-site'})
    check('open 跨站来源', '403', st)
    st, hd, body = req('/api/holdings/open', 8124, headers={'X-Chan-Action': 'open', 'Sec-Fetch-Site': 'same-origin'})
    check('open 带自定义头 (v46 页面)', '200', st)
    st, hd, body = req('/api/holdings/open', 8124, headers={
        'Sec-Fetch-Site': 'same-origin'})
    check('open 同站来源 (v45 旧页面)', '200', st, body[:40].decode('utf-8', 'replace'))

    # 6) CORS：只给回环/私网来源回显
    st, hd, body = req('/api/version', 8124, headers={'Origin': 'https://evil.com'})
    check('CORS 公网来源不回显', 'ACAO: absent', 'ACAO: absent' if 'Access-Control-Allow-Origin' not in hd else 'ACAO: present')
    st, hd, body = req('/api/version', 8124, headers={'Origin': 'http://192.168.1.5:8000'})
    check('CORS 私网来源回显', 'Access-Control-Allow-Origin: http://192.168.1.5:8000', hd)

    # 7) 预检
    st, hd, body = req('/api/holdings/open', 8124, method='OPTIONS', headers={
        'Origin': 'http://127.0.0.1:8124', 'Access-Control-Request-Method': 'GET',
        'Access-Control-Request-Headers': 'X-Chan-Action'})
    check('OPTIONS 白名单来源', '204', st)

    # 8) POST 上限：声明 40 MB 立刻 413
    st, hd, body = req('/api/holdings/import', 8124, method='POST',
                       headers={'Content-Type': 'application/json'},
                       length=40 * 1024 * 1024, body=b'{}')
    check('POST 超 32MB', '413', st)
finally:
    p.kill()
    time.sleep(0.6)

# 9) LAN 模式：局域网可访问接口，但账本/源码仍被挡
p = boot(8125, lan=True)
try:
    lan_h = lan_host(8125)
    st, hd, body = req('/api/version', 8125, host=lan_h)
    check('LAN 模式 Host ' + lan_h, '200', st)
    st, hd, body = req('/holdings/trades.json', 8125, host=lan_h)
    check('LAN 模式 账本仍被挡', '404', st)
    st, hd, body = req('/server.py', 8125, host=lan_h)
    check('LAN 模式 源码仍被挡', '404', st)
finally:
    p.kill()

print()
if FAILS:
    print('失败 %d 项：%s' % (len(FAILS), ', '.join(FAILS)))
    sys.exit(1)
print('全部通过')
