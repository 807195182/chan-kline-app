import os, socket, subprocess, sys, time
PY = sys.executable
env = dict(os.environ, KLINE_PORT='8126', KLINE_TLS_PORT='0', KLINE_HTTP='1', PYTHONIOENCODING='utf-8'); env.pop('KLINE_LAN', None)
p = subprocess.Popen([PY, 'server.py'], cwd='.', env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(2.5)
def req(path, method='GET', headers=None):
    s = socket.create_connection(('127.0.0.1', 8126), timeout=20)
    lines = ['%s %s HTTP/1.1' % (method, path), 'Host: 127.0.0.1:8126', 'Connection: close']
    for k, v in (headers or {}).items(): lines.append('%s: %s' % (k, v))
    s.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
    buf = b''
    while True:
        b = s.recv(65536)
        if not b: break
        buf += b
    s.close()
    head, _, body = buf.partition(b'\r\n\r\n')
    return head.split(b'\r\n')[0].decode(), body
for name, path in [('index.html', '/'), ('style.css', '/style.css'), ('app.js', '/app.js'), ('chan.js', '/chan.js'),
                   ('boot.js', '/boot.js'), ('sw.js', '/sw.js'), ('manifest', '/manifest.webmanifest'),
                   ('api/kline 000001 日', '/api/kline?code=000001&period=4&market=0'),
                   ('api/trades', '/api/trades'), ('api/sdstate', '/api/sdstate')]:
    st, body = req(path)
    print('%-26s %-26s len %d  %s' % (name, st, len(body), body[:60].decode('utf-8', 'replace').replace('\n',' ')))
p.kill()
