#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""为局域网访问生成一张本地 CA + 服务器证书（放在 tools/certs/）。

为什么要这一步：手机浏览器只把「安全上下文」（HTTPS / localhost）当应用，
http://192.168.x.x 打开的页面连「安装网页应用」都是灰的，只能建快捷方式。
本机自签一张 CA，手机装一次这张 CA，之后 https://<内网IP>:8443 就是可信地址，
Chrome 可以把页面真正装成图标应用（全屏、无地址栏）。

用法：
    python tools/make_cert.py             # 已有证书则跳过
    python tools/make_cert.py --force     # 连 CA 一起重签（换机器时用；手机要重装 CA）
    python tools/make_cert.py --srv-only  # 只重签服务器证书，CA 不动（换网段 / 加 IPv6 用这个）

换网段（比如从 192.168.5.x 换到 10.x）之后内网 IP 会变，重签一次即可；用 --srv-only
时手机不用重装证书。脚本会把本机所有 IPv4 与全局 IPv6 都写进 SAN，
尽量让一次签发覆盖多个网段、也覆盖 IPv6 直连。
"""

import hashlib
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, 'certs')

CA_CRT = os.path.join(OUT, 'ca.crt')
CA_KEY = os.path.join(OUT, 'ca.key')
SRV_CRT = os.path.join(OUT, 'server.crt')
SRV_KEY = os.path.join(OUT, 'server.key')

CA_CN = 'Chan KLine Local CA'
CA_DAYS = 3650
SRV_DAYS = 825          # 苹果体系的上限，安卓/桌面更宽松，这里统一取小值


def local_ips():
    """本机所有 IPv4（跳过回环之外还要跳过 169.254 链路本地）。"""
    ips = {'127.0.0.1'}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    # 再补一遍网卡地址（getaddrinfo 有时只回一个）
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-Command',
                              "(Get-NetIPAddress -AddressFamily IPv4).IPAddress"],
                             capture_output=True, text=True, timeout=15).stdout
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ipaddress.IPv4Address(line)
            except ValueError:
                continue
            ips.add(line)
    except Exception:
        pass
    good = []
    for ip in ips:
        if ip.startswith('169.254.'):
            continue
        good.append(ip)
    return sorted(good, key=lambda s: (s != '127.0.0.1', s))


def local_ips6():
    """本机所有全局 IPv6（跳过回环、fe80 链路本地、以及 fc00::/7 这类内网唯一本地地址）。

    手机直连 IPv6 时，浏览器拿证书里的 IP 去比对，SAN 里没有那个 v6 就会报
    COMMON_NAME_INVALID —— 所以 v6 也得写进 SAN，不能只写 v4。
    """
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            ips.add(info[4][0].split('%')[0])
    except OSError:
        pass
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-Command',
                              "(Get-NetIPAddress -AddressFamily IPv6).IPAddress"],
                             capture_output=True, text=True, timeout=15).stdout
        for line in out.splitlines():
            line = line.strip()
            if line:
                ips.add(line.split('%')[0])
    except Exception:
        pass
    good = []
    for ip in ips:
        try:
            a = ipaddress.IPv6Address(ip)
        except ValueError:
            continue
        if a.is_loopback or a.is_link_local or a.is_multicast:
            continue
        if a in ipaddress.IPv6Network('fc00::/7'):   # ULA：局域网内能用，但换路由器就变
            continue
        good.append(ip)
    return sorted(good)


def ts_dnsname():
    """Tailscale 的 MagicDNS 名（形如 chan-kline.<tailnet>.ts.net）。

    为什么要写进 SAN：手机走 Tailscale 时用域名比记 100.x 的 IP 稳得多——
    IP 虽然不变，但域名在换网络、换设备后都不用重新抄地址。证书里没有这个
    域名的话，浏览器会报 NET::ERR_CERT_COMMON_NAME_INVALID。
    tailscale 没装或没登录时返回空串，不影响本地签名流程。
    """
    exe = r'C:\Program Files\Tailscale\tailscale.exe'
    if not os.path.isfile(exe):
        return ''
    try:
        # 输出写临时文件：子进程/孙进程不会握住管道导致 timeout 后读不结束。
        import tempfile
        with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as f:
            subprocess.run([exe, 'status', '--json'], stdout=f,
                           stderr=subprocess.DEVNULL, timeout=5)
            f.seek(0)
            d = json.loads(f.read() or '{}')
        name = (((d.get('Self') or {}).get('DNSName')) or '').rstrip('.')
        return name if name.endswith('.ts.net') else ''
    except Exception:
        return ''


def ts_cert_fresh(days=30):
    try:
        exp = ssl.cert_time_to_seconds(ssl._ssl._test_decode_cert(
            os.path.join(OUT, 'tailscale.crt'))['notAfter'])
        return exp - time.time() > days * 86400
    except Exception:
        return False


def _validate_ts_cert_pair(cert_path, key_path):
    cert = ssl._ssl._test_decode_cert(cert_path)
    now = time.time()
    if (ssl.cert_time_to_seconds(cert['notBefore']) > now
            or ssl.cert_time_to_seconds(cert['notAfter']) <= now):
        raise ValueError('certificate is outside its validity period')
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)


def renew_ts_cert():
    exe = r'C:\Program Files\Tailscale\tailscale.exe'
    try:
        os.makedirs(OUT, exist_ok=True)
    except OSError:
        print('[renew] certificate directory unavailable; keep current cert.')
        return 1
    if not os.path.isfile(exe):
        print('[renew] tailscale.exe not found, keep current cert.')
        return 1
    if ts_cert_fresh():
        print('[renew] cert still valid (>30d), skip.')
        return 0
    name = ts_dnsname()
    if not name:
        print("[renew] cannot detect this node's MagicDNS name, keep current cert.")
        return 1
    temp_dir = None
    cleanup_paths = []
    replaced = []
    retain_backup = False
    try:
        temp_dir = tempfile.mkdtemp(prefix='.tailscale-renew-', dir=OUT)
        temp_cert = os.path.join(temp_dir, 'tailscale.crt')
        temp_key = os.path.join(temp_dir, 'tailscale.key')
        cleanup_paths.extend((temp_cert, temp_key))
        rc = subprocess.run([exe, 'cert',
                             '--cert-file=' + temp_cert,
                             '--key-file=' + temp_key, name],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10).returncode
        if rc:
            raise RuntimeError('tailscale cert returned an error')
        _validate_ts_cert_pair(temp_cert, temp_key)
        pairs = ((temp_cert, os.path.join(OUT, 'tailscale.crt'), os.path.join(temp_dir, 'old-tailscale.crt')),
                 (temp_key, os.path.join(OUT, 'tailscale.key'), os.path.join(temp_dir, 'old-tailscale.key')))
        for _src, dst, backup in pairs:
            if os.path.isfile(dst):
                shutil.copy2(dst, backup)
        for src, dst, backup in pairs:
            replaced.append((dst, backup if os.path.isfile(backup) else None))
            os.replace(src, dst)
    except Exception:
        rollback_failed = False
        for dst, backup in reversed(replaced):
            try:
                if backup:
                    restore = os.path.join(temp_dir, os.path.basename(dst) + '.restore')
                    cleanup_paths.append(restore)
                    shutil.copy2(backup, restore)
                    os.replace(restore, dst)
                elif os.path.isfile(dst):
                    os.remove(dst)
            except OSError:
                rollback_failed = True
        if rollback_failed:
            retain_backup = True
            print('[renew] certificate rollback failed; recovery backup retained.')
        else:
            print('[renew] tailscale cert renewal failed; current cert retained.')
        return 1
    finally:
        if temp_dir:
            for path in cleanup_paths:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
            if not retain_backup:
                shutil.rmtree(temp_dir, ignore_errors=True)
    print('[renew] tailscale cert refreshed: ' + name)
    return 0


def sh(args):
    p = subprocess.run(args, cwd=OUT, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError('%s\n%s\n%s' % (' '.join(args), p.stdout, p.stderr))
    return p.stdout


def _cert_thumbprint():
    with open(CA_CRT, 'rb') as f:
        der = ssl.PEM_cert_to_DER_cert(f.read().decode('ascii'))
    return hashlib.sha1(der).hexdigest().upper()


def ca_trusted():
    """当前 Windows 用户「受信任的根证书颁发机构」里是否已有这张本地 CA。"""
    if sys.platform != 'win32' or not os.path.isfile(CA_CRT):
        return False
    try:
        p = subprocess.run(['certutil', '-user', '-store', 'Root', _cert_thumbprint()],
                           capture_output=True, timeout=15)
        return p.returncode == 0
    except Exception:
        return False


def ensure_ca_trusted():
    """把本地 CA 装进当前用户受信任根存储（无需管理员）；失败返回明确手动命令，不静默跳过。"""
    if not os.path.isfile(CA_CRT):
        return ''
    cmd = 'certutil -user -addstore Root "%s"' % CA_CRT
    if sys.platform != 'win32':
        return '[cert] 非 Windows：请在客户端手动信任 %s' % CA_CRT
    if ca_trusted():
        return ''
    err = ''
    try:
        p = subprocess.run(['certutil', '-user', '-addstore', 'Root', CA_CRT],
                           capture_output=True, timeout=30)
        rc = p.returncode
    except Exception as e:
        rc = None
        err = str(e)
    if rc == 0 and ca_trusted():
        return '[cert] 已将本地 CA 安装到当前 Windows 用户受信任根存储（无需管理员）'
    if rc is None:
        return '[cert] 本地 CA 未信任，自动安装失败：%s；请手动运行：%s' % (err, cmd)
    return '[cert] 本地 CA 未信任，自动安装失败（exit %s）；请手动运行：%s，或以管理员把 ca.crt 导入「受信任的根证书颁发机构」' % (rc, cmd)


def main():
    if '--ts-name' in sys.argv:
        print(ts_dnsname())
        return 0
    if '--renew-ts' in sys.argv:
        return renew_ts_cert()
    force = '--force' in sys.argv
    # 只重签服务器证书，CA 保持不动：手机上装过 CA 就不用再装一次。
    # 换网段、加 IPv6、改 SAN 都属于这一类。
    srv_only = '--srv-only' in sys.argv
    force = force or srv_only
    os.makedirs(OUT, exist_ok=True)
    if not force and all(os.path.isfile(p) for p in (CA_CRT, CA_KEY, SRV_CRT, SRV_KEY)):
        print('[cert] 已存在，跳过（重签加 --force 或 --srv-only）：')
        for p in (CA_CRT, SRV_CRT):
            print('  ' + p)
        note = ensure_ca_trusted()
        if note:
            print(note)
        return 0

    ips = local_ips()
    ips6 = local_ips6()
    if '::1' not in ips6:
        ips6 = ['::1'] + ips6
    host = (socket.gethostname() or '').strip()
    san = ['IP:' + ip for ip in ips] + ['IP:' + ip for ip in ips6] + ['DNS:localhost']
    if host:
        san.append('DNS:' + host)
    tsname = ts_dnsname()
    if tsname:
        san.append('DNS:' + tsname)
    san = list(dict.fromkeys(san))

    conf = os.path.join(OUT, 'san.cnf')
    with open(conf, 'w', encoding='utf-8', newline='\n') as f:
        f.write('[req]\n')
        f.write('distinguished_name = dn\n')
        f.write('prompt = no\n')
        f.write('req_extensions = v3_req\n')
        f.write('[dn]\n')
        f.write('CN = %s\n' % (host or 'chan-kline'))
        f.write('[v3_req]\n')
        f.write('basicConstraints = critical,CA:FALSE\n')
        f.write('keyUsage = critical,digitalSignature,keyEncipherment\n')
        f.write('extendedKeyUsage = serverAuth\n')
        f.write('subjectAltName = @alt\n')
        f.write('[alt]\n')
        for i, s in enumerate(san, 1):
            f.write('%s = %s\n' % (('IP.%d' % i) if s.startswith('IP:') else ('DNS.%d' % i),
                                   s.split(':', 1)[1]))

    print('[cert] SAN:', ', '.join(san))
    # 1) 本地 CA
    #    注意：CA 必须带 keyUsage=keyCertSign。只给 basicConstraints CA:TRUE 不够，
    #    OpenSSL 3 严格校验会报 "CA cert does not include key usage extension"
    #    （安卓 / Python / 新版 curl 都会拒），所以这里显式写一份 CA 配置。
    if (force and not srv_only) or not os.path.isfile(CA_CRT):
        ca_conf = os.path.join(OUT, 'ca.cnf')
        with open(ca_conf, 'w', encoding='utf-8', newline='\n') as f:
            f.write('[req]\n')
            f.write('distinguished_name = dn\n')
            f.write('prompt = no\n')
            f.write('x509_extensions = v3_ca\n')
            f.write('[dn]\n')
            f.write('CN = %s\n' % CA_CN)
            f.write('O = ChanKLineLocal\n')
            f.write('[v3_ca]\n')
            f.write('basicConstraints = critical,CA:TRUE\n')
            f.write('keyUsage = critical,keyCertSign,cRLSign\n')
            f.write('subjectKeyIdentifier = hash\n')
        sh(['openssl', 'genrsa', '-out', CA_KEY, '2048'])
        sh(['openssl', 'req', '-x509', '-new', '-nodes', '-key', CA_KEY, '-sha256',
            '-days', str(CA_DAYS), '-config', ca_conf, '-extensions', 'v3_ca',
            '-out', CA_CRT])
    # 2) 服务器私钥 + CSR + 签发
    sh(['openssl', 'genrsa', '-out', SRV_KEY, '2048'])
    sh(['openssl', 'req', '-new', '-key', SRV_KEY, '-out', os.path.join(OUT, 'server.csr'),
        '-config', conf])
    sh(['openssl', 'x509', '-req', '-in', os.path.join(OUT, 'server.csr'),
        '-CA', CA_CRT, '-CAkey', CA_KEY, '-CAcreateserial',
        '-out', SRV_CRT, '-days', str(SRV_DAYS), '-sha256',
        '-extfile', conf, '-extensions', 'v3_req'])

    # 3) 顺手合一个 .pem（手机端的「安装 CA 证书」对 .crt/.pem 都认）
    with open(CA_CRT, 'rb') as f:
        ca_bytes = f.read()
    with open(os.path.join(OUT, 'chan-kline-ca.pem'), 'wb') as f:
        f.write(ca_bytes)

    print('[cert] 生成完成：')
    for p in (CA_CRT, SRV_CRT, SRV_KEY):
        print('  ' + p)
    note = ensure_ca_trusted()
    if note:
        print(note)
    print('[cert] 手机装 ca.crt（或 chan-kline-ca.pem）后，用 https://<内网IP>:8443/kline.html')
    return 0


if __name__ == '__main__':
    sys.exit(main())
