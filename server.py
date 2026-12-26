#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
本地行情页服务（kline.html 的后端）。

为什么有这个文件：2026-11-11 工程目录被整体搬迁到 kline_work\ 时，原来的 server.py 没有
一起搬过来（旧目录被删），页面就只剩内嵌快照可用。这个文件重写了页面真正需要的两个接口：

    GET /api/version                     探活，页面用它判断「本机服务在不在」
    GET /api/kline?code&period&market&dsrc
                                          K 线主体（日/周/月/季/年 + 5/15/30/60 分 + 1 分）

数据来源：
    · dsrc=auto    历史（两天前）优先通达信离线 → stockdb；最近 2 个交易日一律走在线，
                   按「通达信在线 → 东财 → 新浪 → 腾讯」退让，两截按重叠日收盘价对齐后拼接。
                   在线整段取不到时退回旧逻辑（本地数据 + 落后才补尾巴），宁可旧不要空。
    · dsrc=online  「在线源」这一路的顺序：通达信在线（TCP 7709）→ 东财 → 新浪 → 腾讯。
                   通达信在线历史最深、自带前/后复权，只有在它取不到时才退 HTTP 源。
    · 日/周/月     东方财富 push2his（能拿到全历史，上证日线 8760 根）
    · 季/年        由东财月线聚合（3 根一季、12 根一年）
    · 5/15/30/60 分 新浪 money.finance（datalen 可到 5011，够缠论结构用）
    · 1 分         腾讯 ifzq（1 分钟只有它给，约 800 根）
    · 外盘期货     /api/hf?code=hf_CL&period=4，源顺序由环境变量 KLINE_HF_SOURCES 决定，
                   默认 sina → yfinance → fba-finance。三者都失败才返回错误。
                   yfinance / FBA 是 PyPI 包，没装或限速会自动退让，不影响新浪那一路。
    · dsrc=local   本机行情库 E:\\chan-kline-app\\数据源（日/周/月；分钟线本机库里没有，按页面既有文案报错）

其余 /api/quote、/api/trends、/api/ticks 故意不实现：页面自己有腾讯直连兜底（txQuote/
txTrends/txTicks），返回 404 就会自动走那条路，不会白屏。
"""

import asyncio
import base64
import bisect
import contextlib
import datetime
import errno
import glob
import gzip
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get('KLINE_PORT', '8000'))
# 手机要「装成应用」就必须是安全上下文（HTTPS），http 的局域网地址只能建快捷方式。
# 这里额外开一个 HTTPS 监听：证书由 tools/make_cert.py 生成（本地 CA 自签），
# 手机装一次 ca.crt 之后就是可信地址。KLINE_TLS_PORT=0 可关掉这层。
TLS_PORT = int(os.environ.get('KLINE_TLS_PORT', '8443') or 0)
CERT_DIR = os.path.join(BASE_DIR, 'tools', 'certs')

_APP_VER = {'mtime': 0.0, 'ver': ''}


def _app_ver():
    """读 app.js 的 __CHAN_VER（唯一版本源，按 mtime 缓存）；/api/version 用它让页面发现旧壳。"""
    p = os.path.join(BASE_DIR, 'app.js')
    try:
        mt = os.path.getmtime(p)
        if _APP_VER['mtime'] != mt:
            with open(p, 'r', encoding='utf-8', errors='ignore') as f:
                src = f.read()
            m = re.search(r"__CHAN_VER\s*=\s*'([^']+)'", src)
            _APP_VER['mtime'] = mt
            _APP_VER['ver'] = m.group(1) if m else ''
        return _APP_VER['ver']
    except Exception:
        return ''

# 默认按局域网模式监听 0.0.0.0:8443（手机同 WiFi 直接访问；原来默认只绑 127.0.0.1，
# 手动 `python server.py` 时手机根本连不上）。要收回仅本机回环设 KLINE_LAN=0。
# 局域网模式下仍未改安全校验：静态资源白名单 / 同站校验 / Host 校验等都保留。
LOCAL_ONLY = os.environ.get('KLINE_LAN', '1').strip().lower() in ('0', 'false', 'no', 'off')
# 持仓导入走 POST，解析要整块读进内存：给一个上限，避免一个畸形的 Content-Length 打爆进程。
MAX_POST_BYTES = 32 * 1024 * 1024
# 静态资源里不该外发的东西：账本目录、脚本、日志、配置。页面本身只用 html/js/css/png/webmanifest。
_DENY_DIRS = {'holdings', 'tools', '.workbuddy', '.git', '.idea'}
_DENY_EXT = {'.py', '.pyc', '.bat', '.cmd', '.ps1', '.xlsx', '.xls', '.csv', '.log', '.env', '.db', '.sqlite'}
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

# 页面里的周期代号（PERIODS）：fs 分时 / 7 1分 / 0 5分 / 1 15分 / 2 30分 / 3 60分
#                              / 4 日 / 5 周 / 6 月 / 10 季 / 11 年
PERIOD_MIN = {'7': 1, '0': 5, '1': 15, '2': 30, '3': 60, '12': 120}
FQ_TXT = {0: '不复权', 1: '前复权', 2: '后复权'}      # /api/kline?fq= 的三档
FQ_DEGRADE_TXT = '(复权不可用，降级不复权)'          # 要求复权但只能给原始价时的统一后缀


def _fq_degrade_src(src):
    """给只能返回不复权价的来源补统一降级标识；已标过或本身就是复权来源则不追加。"""
    s = str(src or '')
    if '前复权' in s or '后复权' in s or '降级不复权' in s:
        return s
    if s.endswith('(不复权)'):
        s = s[:-len('(不复权)')]
    return s + FQ_DEGRADE_TXT


def _fq_ratio_guard(bars, hb):
    """前复权单点缩放的异常保护：末根与倒数第二根 raw/HFQ 比例差 >10% 视为末根异常。"""
    try:
        if len(bars) < 2 or len(hb) < 2:
            return True
        a = float(bars[-2]['c']) / float(hb[-2]['c'])
        b = float(bars[-1]['c']) / float(hb[-1]['c'])
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return False
    if not (0.01 < b < 1000):
        return False
    return abs(b / a - 1) <= 0.1
PERIOD_EM = {'4': 101, '5': 102, '6': 103}
PERIOD_DAYS = {'4': 1, '5': 7, '6': 30, '10': 91, '11': 365}
# 企业微信推送配置（群机器人 webhook 优先；兼容自建应用字段）
WECOM_CONF = os.path.join(BASE_DIR, 'tools', 'wecom.json')
WEWORK_API_BASE = os.environ.get('WEWORK_API_BASE', 'https://qyapi.weixin.qq.com/cgi-bin')
_WECOM = {'token': '', 'expire': 0.0, 'lock': threading.Lock(), 'seen': {}, 'sent': []}

# 自选通知后台扫描：页面只同步设置，推送/去重/基线都在服务端完成
NOTIFY_STATE = os.path.join(BASE_DIR, 'data', 'notify.json')
FAV_STATE = os.path.join(BASE_DIR, 'data', 'fav.json')   # 自选持久化（默认用户 local，无登录）
NOTIFY_SCAN_JS = os.path.join(BASE_DIR, 'notify_scan.js')
NOTIFY_KEYS = ('b1', 'b2', 'b3', 's1', 's2', 's3', 'op')
NOTIFY_LABELS = {'b1': '1买通知', 'b2': '2买通知', 'b3': '3买通知', 's1': '1卖通知', 's2': '2卖通知',
                 's3': '3卖通知', 'op': '同级别分解通知'}
NOTIFY_PERIODS = (('0', '5分'), ('1', '15分'), ('2', '30分'), ('3', '60分'), ('12', '120分'),
                  ('4', '日'), ('5', '周'), ('6', '月'), ('10', '季'), ('11', '年'))
NOTIFY_PERIOD_MAP = dict(NOTIFY_PERIODS)
NOTIFY_PERIOD_DEF = ['4']
NOTIFY_FQ_PERIODS = ('4', '5', '6', '10', '11')
NOTIFY_DSRC = ('auto', 'local', 'tdx', 'tonline', 'online', 'baostock', 'akshare')


def _notify_norm_level(v):
    return v if v in ('bi', 'seg') else 'bi'


def _notify_norm_on(raw):
    raw = raw if isinstance(raw, dict) else {}
    on = {}
    for k in NOTIFY_KEYS:
        if k == 'op':
            on[k] = bool(raw.get('op')) if 'op' in raw else (bool(raw.get('opbi')) or bool(raw.get('opseg')))
        else:
            on[k] = bool(raw.get(k))
    return on
_NOTIFY = {'lock': threading.Lock(), 'scanLock': threading.Lock(), 'last': '', 'close': '', 'node': None, 'err': '',
           'started': 0.0, 'beat': 0.0, 'busy': False, 'lastTry': '', 'lastOk': '',
           'lastError': '', 'failCount': 0, 'retryAt': 0.0, 'lastSummary': {}}

# 最近成功推送（调度器「最新一条推送」上下文）
PUSH_RECENT = os.path.join(BASE_DIR, 'data', 'push_recent.json')
_PUSH_LOCK = threading.Lock()

# 导入的 2005-2008 通达信分钟历史库
TDX_HIST_HOME = os.environ.get('TDX_HIST_HOME', os.path.join(BASE_DIR, '数据源', '通达信离线历史'))
TDX_IMPORT_MINS = os.path.join(BASE_DIR, '数据源', '通达信-1分钟、5分钟-2005-2008', '1分钟、5分钟-2005-2008')



def http_get(url, timeout=25, referer='https://quote.eastmoney.com/'):
    req = urllib.request.Request(url, headers={**UA, 'Referer': referer})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    for enc in ('utf-8', 'gbk'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', 'ignore')


def secid(code, market):
    """东财 secid：沪市 1.xxxxxx，深市 0.xxxxxx。market 由页面 marketFor(code) 给出。"""
    return ('1.' if str(market) in ('1', 'sh') else '0.') + code


_FIN_CACHE = {}


def _wecom_conf():
    try:
        with open(WECOM_CONF, encoding='utf-8') as f:
            d = json.load(f) or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _wecom_mark(tag):
    if not tag:
        return
    now = time.time()
    with _WECOM['lock']:
        if len(_WECOM['seen']) > 400:
            for k in [k for k, v in _WECOM['seen'].items() if now - v > 600]:
                _WECOM['seen'].pop(k, None)
        _WECOM['seen'][tag] = now


def _push_recent_add(title, body, at=None):
    try:
        with _PUSH_LOCK:
            arr = []
            try:
                with open(PUSH_RECENT, encoding='utf-8') as f:
                    arr = json.load(f) or []
            except Exception:
                arr = []
            if not isinstance(arr, list):
                arr = []
            arr.append({'at': at or time.strftime('%Y-%m-%d %H:%M:%S'), 'title': str(title or ''), 'body': str(body or '')})
            os.makedirs(os.path.dirname(PUSH_RECENT), exist_ok=True)
            tmp = PUSH_RECENT + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(arr[-10:], f, ensure_ascii=False, separators=(',', ':'))
            os.replace(tmp, PUSH_RECENT)
    except Exception as e:
        print('[wecom] 记录推送历史失败：%s' % e, flush=True)


def _wecom_token(conf):
    now = time.time()
    if _WECOM['token'] and _WECOM['expire'] > now + 60:
        return _WECOM['token'], ''
    cid = str(conf.get('corp_id') or '')
    secret = str(conf.get('secret') or '')
    if not cid or not secret:
        return '', '缺少 corp_id / secret'
    url = WEWORK_API_BASE + '/gettoken?corpid=' + urllib.parse.quote(cid) + '&corpsecret=' + urllib.parse.quote(secret)
    try:
        j = json.loads(http_get(url, timeout=12))
    except Exception as e:
        return '', '获取 token 失败：%s' % e
    if j.get('errcode'):
        return '', '企业微信 token 错误 %s：%s' % (j.get('errcode'), j.get('errmsg'))
    tok = j.get('access_token') or ''
    _WECOM['token'] = tok
    _WECOM['expire'] = now + max(600, int(j.get('expires_in') or 7200) - 120)
    return tok, ''


def wecom_send(title, body, tag='', trigger_at=''):
    """企业微信推送：webhook（免费群机器人）优先，兼容自建应用；失败返回带 error 的 dict。"""
    conf = _wecom_conf()
    title = title or '缠论K线通知'
    sent_at = time.strftime('%Y-%m-%d %H:%M:%S') if trigger_at else ''
    suffix = ('\n触发时间：%s\n推送时间：%s' % (trigger_at, sent_at)) if trigger_at else ''
    body = str(body or '')
    room = max(0, 1800 - len((title + '\n').encode('utf-8', 'ignore')) - len(suffix.encode('utf-8', 'ignore')))
    if len(body.encode('utf-8', 'ignore')) > room:
        body = body.encode('utf-8', 'ignore')[:room].decode('utf-8', 'ignore')
    body += suffix
    content = (title + '\n' + body).strip()
    hook = str(conf.get('webhook') or '').strip()
    if hook:
        if not re.match(r'^https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9_-]+', hook):
            return {'ok': False, 'notSent': True,
                    'error': 'webhook 地址无效（应为 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…）'}
        now = time.time()
        with _WECOM['lock']:
            sent = [t for t in _WECOM['sent'] if now - t < 60]
            if len(sent) >= 20:
                _WECOM['sent'] = sent
                return {'ok': False, 'error': '企业微信机器人限流：每分钟最多 20 条，请稍后重试',
                        'retryAfter': max(1, int(60 - (now - sent[0])) + 1), 'notSent': True}
            sent.append(now)
            _WECOM['sent'] = sent
        req = urllib.request.Request(hook, data=json.dumps({'msgtype': 'text', 'text': {'content': content}},
                                                           ensure_ascii=False).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                j = json.loads(r.read().decode('utf-8', 'ignore'))
            code = int(j.get('errcode') or 0)
            if code:
                hint = '；请检查群机器人是否仍在群内或是否被限流' if code in (45009, 45104) else ''
                if code == 60020:
                    hint = '；自建应用需配置企业可信 IP（webhook 模式一般没有此限制）'
                ans = {'ok': False, 'notSent': True,
                       'error': '企业微信返回 %s：%s%s' % (code, j.get('errmsg') or '', hint)}
                if code in (45009, 45104):
                    ans['retryAfter'] = 60
                return ans
            _wecom_mark(tag)
            _push_recent_add(title, body, sent_at or None)
            return {'ok': True}
        except Exception as e:
            return {'ok': False, 'error': '企业微信 webhook 请求失败：%s' % e}
    missing = [k for k in ('corp_id', 'agent_id', 'secret', 'touser') if not conf.get(k)]
    if missing:
        return {'ok': False, 'notSent': True, 'error': '企业微信未配置：缺少 ' + ', '.join(missing)}
    tok, err = _wecom_token(conf)
    if err:
        return {'ok': False, 'notSent': True, 'error': err}
    url = WEWORK_API_BASE + '/message/send?access_token=' + urllib.parse.quote(tok)
    payload = {'touser': str(conf.get('touser')), 'msgtype': 'text',
               'agentid': int(conf.get('agent_id') or 0),
               'text': {'content': content}, 'safe': '0'}
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            j = json.loads(r.read().decode('utf-8', 'ignore'))
        code = int(j.get('errcode') or 0)
        if code in (40014, 42001):
            _WECOM['token'] = ''
            tok, err = _wecom_token(conf)
            if not err:
                req = urllib.request.Request(WEWORK_API_BASE + '/message/send?access_token=' + urllib.parse.quote(tok),
                                             data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                                             headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=15) as r:
                    j = json.loads(r.read().decode('utf-8', 'ignore'))
                code = int(j.get('errcode') or 0)
        if code:
            msg = j.get('errmsg') or ''
            hint = '；请在应用详情页配置「企业可信 IP」为当前公网出口 IP' if code == 60020 else ''
            return {'ok': False, 'notSent': True, 'error': '企业微信返回 %s：%s%s' % (code, msg, hint)}
        _wecom_mark(tag)
        _push_recent_add(title, body, sent_at or None)
        return {'ok': True, 'msgid': j.get('msgid', '')}
    except Exception as e:
        return {'ok': False, 'error': '企业微信请求失败：%s' % e}


# ---------------- 自选通知设置与后台扫描 ----------------
def _notify_load():
    try:
        with open(NOTIFY_STATE, encoding='utf-8') as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:
        return {'_notifyLoadError': True}
    return d if isinstance(d, dict) else {'_notifyLoadError': True}


def _notify_save(d):
    try:
        os.makedirs(os.path.dirname(NOTIFY_STATE), exist_ok=True)
        tmp = NOTIFY_STATE + '.tmp'
        # 先把临时文件内容刷到操作系统，再原子替换正式文件；降低断电/系统崩溃
        # 时出现“推送已成功但刚保存的去重水位线丢失”的概率。
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, separators=(',', ':'))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, NOTIFY_STATE)
        # POSIX 上再同步目录项，尽量确保 rename 本身也持久化；Windows 不支持目录 fsync。
        if os.name != 'nt':
            try:
                dir_fd = os.open(os.path.dirname(NOTIFY_STATE), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except Exception as e:
        print('[notify] 保存设置失败：%s' % e, flush=True)
        return False
    return True


def _notify_norm_code(v):
    s = re.sub(r'[^0-9A-Za-z_.:\\-]', '', str(v or '').strip())
    up = s.upper()
    m = re.match(r'^(SH|SZ|BJ)[.:]?(\d{6})$', up) or re.match(r'^(\d{6})[.:]?(SH|SZ|BJ)$', up)
    if m:
        return m.group(2) if not m.group(1).isdigit() else m.group(1)
    return s


def _notify_cat(v):
    return re.sub(r'[^a-z0-9]', '', str(v or '').lower())[:12] or 'stock'


def _notify_stock_key(code, market, cat='stock'):
    return '%s|%s|%s' % (_notify_norm_code(code), market, _notify_cat(cat))


def _notify_seen_migrate(seen, stocks):
    """旧 code|market 水位线按旧自选的身份迁移到当前带类别键。"""
    if not isinstance(seen, dict):
        return seen
    out = dict(seen)
    for s in stocks or []:
        if not isinstance(s, dict):
            continue
        code = _notify_norm_code(s.get('code'))
        try:
            market = int(s.get('market'))
        except (TypeError, ValueError):
            continue
        old = '%s|%s' % (code, market)
        new = _notify_stock_key(code, market, s.get('cat'))
        if old in seen and new not in out:
            out[new] = seen[old]
    return out


def _notify_norm_periods(v, fallback=None):
    if not isinstance(v, (list, tuple)):
        return list(fallback if fallback is not None else NOTIFY_PERIOD_DEF)
    got = set(str(x) for x in v)
    return [k for k, _ in NOTIFY_PERIODS if k in got]


def _notify_norm_seen(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if not isinstance(v, dict):
            continue
        d = {}
        for pc, bucket in v.items():
            pc = str(pc)
            if pc not in NOTIFY_PERIOD_MAP or not isinstance(bucket, dict) or bucket.get('v') != 3:
                continue
            algo = str(bucket.get('a') or '')
            if not algo:
                continue
            marks = {}
            for sig, mark in (bucket.get('m') if isinstance(bucket.get('m'), dict) else {}).items():
                if not isinstance(mark, dict):
                    continue
                at, seq = str(mark.get('at') or ''), mark.get('seq')
                if not re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$', at) or not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                    continue
                clean = {'at': at, 'seq': seq}
                state = mark.get('s')
                if state in ('baseline', 'stale', 'reserved', 'sent', 'retry', 'uncertain', 'cancelled'):
                    clean['s'] = state
                if isinstance(mark.get('r'), (int, float)) and not isinstance(mark.get('r'), bool):
                    clean['r'] = float(mark['r'])
                marks[str(sig)] = clean
            d[pc] = {'v': 3, 'a': algo, 'm': marks}
        if d:
            out[k] = d
    return out


def notify_update_settings(p):
    if not isinstance(p, dict):
        return {'ok': False, 'error': '设置不是有效 JSON 对象'}
    with _NOTIFY['lock']:
        old = _notify_load()
        if old.get('_notifyLoadError'):
            return {'ok': False, 'error': '通知状态文件不可读取，已停止覆盖以保护去重水位线'}
        old_seen = _notify_norm_seen(_notify_seen_migrate(old.get('seen'), old.get('stocks')))
        old_on = _notify_norm_on(old.get('on'))
        old_active = set(_notify_stock_key(s.get('code'), s.get('market'), s.get('cat'))
                         for s in (old.get('stocks') or []) if isinstance(s, dict) and s.get('notify'))
        old_periods = _notify_norm_periods(old.get('periods'), NOTIFY_PERIOD_DEF)
        old_tier = old.get('tier') if old.get('tier') in ('plain', 'up9', 'expand') else 'plain'
        old_fq = old.get('fq') if old.get('fq') in (0, 1, 2) else 0
        old_dsrc = old.get('dsrc') if old.get('dsrc') in NOTIFY_DSRC else 'auto'
        old_level = _notify_norm_level(old.get('level'))
        old_macd_mult = old.get('macdMult') if old.get('macdMult') in (1, 2, 3) else 1
        periods = _notify_norm_periods(p.get('periods'), old_periods) if 'periods' in p else old_periods
        if 'on' in p:
            if not isinstance(p.get('on'), dict):
                return {'ok': False, 'error': '通知类型开关格式无效'}
            on_in = p['on']
            on = _notify_norm_on(on_in)
        else:
            on = dict(old_on)
        if 'stocks' in p:
            if not isinstance(p['stocks'], (list, tuple)):
                return {'ok': False, 'error': '自选股通知设置格式无效'}
            stocks_in = p['stocks'][:200]
        else:
            stocks_in = old.get('stocks') if isinstance(old.get('stocks'), (list, tuple)) else []
        by_key = {}
        for s in stocks_in[:200]:
            if not isinstance(s, dict):
                continue
            code = _notify_norm_code(s.get('code'))[:24]
            if not code:
                continue
            try:
                market = int(s.get('market'))
            except (TypeError, ValueError):
                cat = str(s.get('cat') or '')
                code6 = code[-6:]
                if cat == 'index' and code6.startswith('399'):
                    market = 0
                elif cat == 'index' and code6.startswith('899'):
                    market = 116
                elif cat == 'index' and code6.startswith('000'):
                    market = 1
                else:
                    market = 1 if code[:1] in ('5', '6', '9') else 0
            cat = _notify_cat(s.get('cat'))
            key = _notify_stock_key(code, market, cat)
            notify = bool(s.get('notify')) or bool(by_key.get(key, {}).get('notify'))
            by_key[key] = {'code': code, 'name': str(s.get('name') or code)[:40],
                          'cat': cat,
                           'market': market, 'notify': notify}
        stocks = list(by_key.values())
        active = set(k for k, s in by_key.items() if s['notify'])
        tier = p.get('tier') if p.get('tier') in ('plain', 'up9', 'expand') else old_tier
        fq = old_fq
        if 'fq' in p:
            try:
                fq = int(p.get('fq'))
            except (TypeError, ValueError):
                fq = old_fq
            if fq not in (0, 1, 2):
                fq = old_fq
        dsrc = p.get('dsrc') if p.get('dsrc') in NOTIFY_DSRC else old_dsrc
        level = _notify_norm_level(p.get('level')) if 'level' in p else old_level
        try:
            macd_mult = int(p.get('macdMult')) if 'macdMult' in p else old_macd_mult
        except (TypeError, ValueError):
            macd_mult = old_macd_mult
        if macd_mult not in (1, 2, 3):
            macd_mult = old_macd_mult
        # 切方案不重置水位线：历史信号继续按已记录的 at/seq 判定，避免一次性补推
        seen = {}
        for k in active:
            src = old_seen.get(k) if k in old_active else None
            if not src:
                continue
            keep = {pc: src[pc] for pc in periods if isinstance(src.get(pc), dict)}
            if keep:
                seen[k] = keep
        if not _notify_save({'on': on, 'periods': periods, 'stocks': stocks, 'tier': tier, 'fq': fq,
                             'dsrc': dsrc, 'level': level, 'macdMult': macd_mult, 'seen': seen, 'updated': int(time.time())}):
            return {'ok': False, 'error': '保存通知设置失败，请检查 data 目录写入权限或磁盘'}
    return {'ok': True, 'stocks': len(stocks), 'enabled': len(active), 'periods': periods,
            'on': [k for k in NOTIFY_KEYS if on[k]], 'tier': tier, 'fq': fq, 'dsrc': dsrc, 'level': level,
            'macdMult': macd_mult}


def notify_status():
    """公开的通知设置和后台状态；不返回 Webhook、密钥或去重明细。"""
    st = _notify_load()
    on_in = st.get('on') if isinstance(st.get('on'), dict) else {}
    with _NOTIFY['lock']:
        worker = {'started': bool(_NOTIFY.get('started')), 'busy': bool(_NOTIFY.get('busy')),
                  'heartbeatAgeSec': round(max(0.0, time.time() - _NOTIFY['beat']), 1) if _NOTIFY.get('beat') else None,
                  'lastTry': _NOTIFY.get('lastTry', ''), 'lastOk': _NOTIFY.get('lastOk', ''),
                  'lastError': _NOTIFY.get('lastError', ''), 'failCount': _NOTIFY.get('failCount', 0),
                  'retryAt': _NOTIFY.get('retryAt', 0.0), 'lastSummary': dict(_NOTIFY.get('lastSummary') or {})}
    worker['alive'] = worker['started'] and (worker['busy'] or (worker['heartbeatAgeSec'] is not None and worker['heartbeatAgeSec'] < 30))
    conf = _wecom_conf()
    hook = str(conf.get('webhook') or '').strip()
    mode = 'webhook' if hook else ('app' if all(conf.get(k) for k in ('corp_id', 'agent_id', 'secret', 'touser')) else 'none')
    with _WECOM['lock']:
        sent_last = len([t for t in _WECOM.get('sent', []) if time.time() - t < 60])
    return {'ok': True, 'on': _notify_norm_on(on_in), 'level': _notify_norm_level(st.get('level')),
            'periods': _notify_norm_periods(st.get('periods'), NOTIFY_PERIOD_DEF),
            'stocks': [s for s in (st.get('stocks') or []) if isinstance(s, dict)],
            'tier': st.get('tier') if st.get('tier') in ('plain', 'up9', 'expand') else 'plain',
            'fq': st.get('fq') if st.get('fq') in (0, 1, 2) else 0,
            'dsrc': st.get('dsrc') if st.get('dsrc') in NOTIFY_DSRC else 'auto',
            'macdMult': st.get('macdMult') if st.get('macdMult') in (1, 2, 3) else 1,
            'updated': st.get('updated', 0), 'worker': worker,
            'wecom': {'mode': mode, 'configured': mode != 'none', 'sentLastMinute': sent_last, 'limitPerMinute': 20}}


# ---------------- 自选（默认本机用户，落盘 JSON，与 notification 解耦） ----------------
_FAV_LOCK = threading.Lock()
FAV_USER_DEFAULT = 'local'


def _fav_norm_items(raw):
    if not isinstance(raw, (list, tuple)):
        return None
    out, seen = [], set()
    for s in raw[:200]:
        if not isinstance(s, dict):
            continue
        code = _notify_norm_code(s.get('code'))[:24]
        if not code:
            continue
        cat = re.sub(r'[^a-z0-9]', '', str(s.get('cat') or '').lower())[:12]
        try:
            market = int(s.get('market'))
        except (TypeError, ValueError):
            c6 = code[-6:]
            if cat == 'index':
                market = 0 if c6.startswith('399') else (116 if c6.startswith('899') else 1)
            elif cat == 'sector' or re.match(r'^88\d{4}$', c6):
                market = 1
            else:
                market = 1 if code[:1] in ('5', '6', '9') else 0
        key = '%s|%s|%s' % (cat, market, code.upper())
        if key in seen:
            continue
        seen.add(key)
        out.append({'code': code, 'name': str(s.get('name') or code)[:40],
                    'cat': cat,
                    'src': str(s.get('src') or '')[:24], 'market': market,
                    'notify': bool(s.get('notify'))})
    return out[:100]


def fav_get():
    with _FAV_LOCK:
        try:
            with open(FAV_STATE, encoding='utf-8') as f:
                d = json.load(f) or {}
        except Exception:
            d = {}
        if not isinstance(d, dict):
            d = {}
        items = d.get('items') if isinstance(d.get('items'), list) else []
        try:
            updated = int(d.get('updated') or 0)
        except (TypeError, ValueError):
            updated = 0
        user = re.sub(r'[^A-Za-z0-9_-]', '', str(d.get('user') or FAV_USER_DEFAULT))[:32] or FAV_USER_DEFAULT
    return {'ok': True, 'user': user, 'updated': updated, 'items': _fav_norm_items(items) or []}


def fav_update(p):
    if not isinstance(p, dict):
        return {'ok': False, 'error': '自选数据格式无效'}
    items = _fav_norm_items(p.get('items'))
    if items is None:
        return {'ok': False, 'error': '自选数据格式无效'}
    user = re.sub(r'[^A-Za-z0-9_-]', '', str(p.get('user') or FAV_USER_DEFAULT))[:32] or FAV_USER_DEFAULT
    d = {'user': user, 'updated': int(time.time()), 'items': items}
    with _FAV_LOCK:
        try:
            os.makedirs(os.path.dirname(FAV_STATE), exist_ok=True)
            tmp = FAV_STATE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(d, f, ensure_ascii=False, separators=(',', ':'))
            os.replace(tmp, FAV_STATE)
        except Exception as e:
            print('[fav] 保存自选失败：%s' % e, flush=True)
            return {'ok': False, 'error': '保存自选失败，请检查 data 目录写入权限或磁盘'}
    return dict(d, ok=True)


def _notify_node():
    if _NOTIFY['node']:
        return _NOTIFY['node']
    cands = [os.environ.get('KLINE_NODE', ''), shutil.which('node') or '',
             r'C:\Program Files\nodejs\node.exe', r'C:\Program Files (x86)\nodejs\node.exe',
             os.path.join(os.environ.get('LOCALAPPDATA') or '', 'Programs', 'nodejs', 'node.exe')]
    cands += sorted(glob.glob(os.path.expanduser('~/.workbuddy/binaries/node/versions/*/node.exe')), reverse=True)
    found = next((c for c in cands if c and os.path.isfile(c)), '')
    if found:
        _NOTIFY['node'] = found
    return _NOTIFY['node']


def _notify_fetch(s, period, tier, fq, dsrc='auto'):
    code, market = str(s.get('code')), s.get('market')
    key = _notify_stock_key(code, market, s.get('cat'))
    if dsrc == 'local' and (s.get('cat') == 'index' or not re.fullmatch(r'\d{6}', code) or code[:1] in ('4', '8')):
        dsrc = 'auto'
    bars, nm, src = get_kline(code, market, period, dsrc, fq if period in NOTIFY_FQ_PERIODS else 0)
    if not bars:
        return None, src or '无数据'
    slim = [{'d': b.get('d'), 'o': b.get('o'), 'h': b.get('h'), 'l': b.get('l'),
             'c': b.get('c'), 'v': b.get('v', 0)} for b in bars]
    return {'key': key + '|' + period, 'stock': key, 'period': period,
            'pname': NOTIFY_PERIOD_MAP.get(period, period), 'code': code,
            'name': s.get('name') or nm or code, 'tier': tier, 'bars': slim}, ''


def _notify_fresh(period, bars, now):
    """交易时段只接受已更新到当前时段的K线，离线旧切片不得生成新信号。"""
    if not bars:
        return False, '无K线'
    d = str(bars[-1].get('d') or '')
    if period in ('0', '1', '2', '3', '12'):
        try:
            last = datetime.datetime.strptime(d[:16], '%Y-%m-%d %H:%M')
        except ValueError:
            return False, 'K线时间无效'
        ref = now.replace(second=0, microsecond=0)
        close = ref.replace(hour=15, minute=0)
        if ref.date() == close.date() and ref > close:
            ref = close
        span = {'0': 5, '1': 15, '2': 30, '3': 60, '12': 120}[period]
        if last.date() != ref.date() or (ref - last).total_seconds() > (span + 5) * 60:
            return False, 'K线过期(' + d + ')'
    elif d[:10] != now.strftime('%Y-%m-%d'):
        return False, 'K线过期(' + d + ')'
    return True, ''


def _notify_parse_dt(s):
    m = re.match(r'^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?', str(s or ''))
    if not m:
        return None
    try:
        return datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                 int(m.group(4) or 0), int(m.group(5) or 0))
    except ValueError:
        return None


def _notify_signal_fresh(at, period, last_bar_d, now):
    """信号触发时间必须落在当前扫描窗口内：跨日/跨周末/超一个周期延迟一律不推。"""
    t, last = _notify_parse_dt(at), _notify_parse_dt(last_bar_d)
    if not t or not last:
        return False, '触发或K线时间无效'
    if t > now.replace(second=0, microsecond=0) + datetime.timedelta(minutes=5):
        return False, '触发时间超前(%s)' % at
    if t.date() != last.date():
        return False, '触发时间跨日(%s)' % at
    if period in ('0', '1', '2', '3', '12'):
        span = {'0': 5, '1': 15, '2': 30, '3': 60, '12': 120}[period]
        if (last - t).total_seconds() > (span + 5) * 60:
            return False, '触发时间超窗口(%s)' % at
    return True, ''


class _HistTooMany(Exception):
    pass


def _notify_scan_ctx():
    """扫描落库前重新读一遍当前设置：开关 / 去重水位线 / 启用的自选 / 周期。
    推送成功后再落水位线时用的是同一份口径，抽出来避免两处各写一遍。"""
    cur = _notify_load()
    return (cur,
            _notify_norm_on(cur.get('on')),
            _notify_norm_seen(_notify_seen_migrate(cur.get('seen'), cur.get('stocks'))),
            set(_notify_stock_key(s.get('code'), s.get('market'), s.get('cat'))
                for s in (cur.get('stocks') or []) if isinstance(s, dict) and s.get('notify')),
            set(_notify_norm_periods(cur.get('periods'), NOTIFY_PERIOD_DEF)))


def _notify_algo_version():
    try:
        with open(os.path.join(BASE_DIR, 'chan.js'), encoding='utf-8') as f:
            src = f.read(200000)
        m = re.search(r"\bconst\s+CHAN_ALGO_VER\s*=\s*(['\"])([^'\"]+)\1", src)
        return m.group(2) if m else ''
    except Exception:
        return ''


NOTIFY_RESERVATION_TTL = 120


def _notify_scan_config_key(st, algo_version=None):
    """只包含会影响本轮扫描输入或信号筛选的设置，用于识别扫描期间的配置变更。"""
    stocks = tuple(sorted(
        (_notify_stock_key(s.get('code'), s.get('market'), s.get('cat')), str(s.get('name') or ''))
        for s in (st.get('stocks') or [])
        if isinstance(s, dict) and s.get('notify') and s.get('code')
    ))
    tier = st.get('tier') if st.get('tier') in ('plain', 'up9', 'expand') else 'plain'
    fq = st.get('fq') if st.get('fq') in (0, 1, 2) else 0
    dsrc = st.get('dsrc') if st.get('dsrc') in NOTIFY_DSRC else 'auto'
    macd_mult = st.get('macdMult') if st.get('macdMult') in (1, 2, 3) else 1
    return (str(algo_version if algo_version is not None else st.get('_notifyAlgoVersion') or ''), stocks,
            tuple(_notify_norm_periods(st.get('periods'), NOTIFY_PERIOD_DEF)),
            tuple(sorted(_notify_norm_on(st.get('on')).items())),
            _notify_norm_level(st.get('level')), tier, fq, dsrc, macd_mult)


def _notify_scan_once_unlocked(now=None, tag=''):
    now = now or datetime.datetime.now()
    with _NOTIFY['lock']:
        st = _notify_load()
    if st.get('_notifyLoadError'):
        return {'ok': False, 'skipped': 'state_unreadable', 'error': '通知状态文件不可读取，已停止扫描以保护去重水位线'}
    algo_version = _notify_algo_version()
    if not algo_version:
        return {'ok': False, 'skipped': 'algorithm_unknown', 'error': '无法确认缠论算法版本，已停止通知扫描'}
    stocks = [s for s in (st.get('stocks') or []) if isinstance(s, dict) and s.get('notify') and s.get('code')]
    on = _notify_norm_on(st.get('on'))
    level = _notify_norm_level(st.get('level'))
    periods = _notify_norm_periods(st.get('periods'), NOTIFY_PERIOD_DEF)
    tier = st.get('tier') if st.get('tier') in ('plain', 'up9', 'expand') else 'plain'
    fq = st.get('fq') if st.get('fq') in (0, 1, 2) else 0
    dsrc = st.get('dsrc') if st.get('dsrc') in NOTIFY_DSRC else 'auto'
    macd_mult = st.get('macdMult') if st.get('macdMult') in (1, 2, 3) else 1
    summary = {'ok': True, 'at': now.strftime('%Y-%m-%d %H:%M:%S'), 'tag': tag, 'stocks': len(stocks),
               'periods': periods, 'pairs': 0, 'events': 0, 'pushed': 0, 'baseline': 0, 'failed': 0,
               'stale': 0, 'saveFailed': False}
    if not stocks or not periods:
        return summary
    node = _notify_node()
    if not node:
        summary.update(ok=False, error='未找到 node.exe（可用环境变量 KLINE_NODE 指定）')
        print('[notify] ' + summary['error'], flush=True)
        return summary
    jobs = [(s, pc) for s in stocks for pc in periods]
    items, errs = [], []
    scan_failed = 0
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(12, len(jobs))) as ex:
            futs = [(s, pc, ex.submit(_notify_fetch, s, pc, tier, fq, dsrc)) for s, pc in jobs]
            for s, pc, fu in futs:
                try:
                    it, why = fu.result()
                except Exception as e:
                    it, why = None, str(e)
                if it:
                    items.append(it)
                else:
                    scan_failed += 1
                    errs.append('%s/%s:%s' % (s.get('code'), NOTIFY_PERIOD_MAP.get(pc, pc), why))
    except Exception as e:
        scan_failed += 1
        errs.append(str(e))
    fresh = []
    for it in items:
        ok_fresh, why = _notify_fresh(it['period'], it['bars'], now)
        if ok_fresh:
            fresh.append(it)
        else:
            errs.append('%s/%s:%s' % (it['code'], it['pname'], why))
    items = fresh
    summary['dataLagSkip'] = len(errs)
    summary['failed'] = scan_failed
    summary['pairs'] = len(items)
    if not items:
        summary.update(ok=False, error='取不到K线：' + '; '.join(errs[:3]))
        print('[notify] ' + summary['error'], flush=True)
        return summary
    for it in items:
        it['macdMult'] = macd_mult
    payload = json.dumps({'stocks': items}, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    try:
        pr = subprocess.run([node, NOTIFY_SCAN_JS], input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=180, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        out = json.loads(pr.stdout.decode('utf-8', 'ignore') or '{}')
    except Exception as e:
        out = {'ok': False, 'error': '扫描进程失败：%s' % e}
    if not out.get('ok'):
        summary.update(ok=False, error=str(out.get('error') or '扫描失败'))
        print('[notify] ' + summary['error'], flush=True)
        return summary
    if str(out.get('algoVersion') or '') != algo_version:
        summary.update(ok=False, error='通知扫描算法版本不匹配，已丢弃本轮结果')
        return summary
    last_bar = {}
    for it in items:
        if it.get('bars'):
            last_bar[it['stock'] + '|' + it['period']] = str(it['bars'][-1].get('d') or '')
    pushes = []
    saved = True
    expected = {str(it.get('key') or '') for it in items if isinstance(it, dict) and it.get('key')}
    returned = set()
    results = out.get('results')
    if not isinstance(results, list):
        summary.update(ok=False, failed=scan_failed + 1, error='扫描结果格式无效：results 不是数组')
        return summary
    with _NOTIFY['lock']:
        cur, cur_on, cur_seen, cur_enabled, cur_periods = _notify_scan_ctx()
        cur_algo_version = _notify_algo_version()
        # K线获取和 Node 计算期间可能有人修改通知设置；旧配置产生的结果不能
        # 按新配置落水位线或推送，直接丢弃并交由下一轮重新扫描。
        if _notify_scan_config_key(st, algo_version) != _notify_scan_config_key(cur, cur_algo_version):
            summary.update(ok=False, skipped='settings_changed',
                           error='扫描期间通知设置已变化，本轮旧结果已丢弃，等待重新扫描')
            return summary
        dirty = False
        for res in results:
            if not isinstance(res, dict):
                scan_failed += 1
                errs.append('扫描结果包含无效项目')
                continue
            result_key = str(res.get('key') or '')
            if not result_key or result_key not in expected or result_key in returned:
                scan_failed += 1
                errs.append('扫描结果标识缺失、未知或重复：%s' % (result_key or '空'))
                continue
            returned.add(result_key)
            stock = str(res.get('stock') or '')
            period = str(res.get('period') or '')
            pn = NOTIFY_PERIOD_MAP.get(period, period)
            if res.get('error'):
                scan_failed += 1
                summary['failed'] = scan_failed
                errs.append('%s/%s:%s' % (stock, pn, res.get('error')))
                continue
            if stock not in cur_enabled or period not in cur_periods:
                continue
            evs = res.get('events')
            if not isinstance(evs, list):
                scan_failed += 1
                errs.append('%s/%s:事件列表格式无效' % (stock, pn))
                continue
            summary['events'] += len(evs)
            bucket = cur_seen.setdefault(stock, {})
            prev = bucket.get(period)
            latest = {}
            for ev in evs:
                if not isinstance(ev, dict):
                    scan_failed += 1
                    errs.append('%s/%s:包含无效事件' % (stock, pn))
                    continue
                if ev.get('pending'):
                    continue
                sig, direction, at = (str(ev.get(k) or '') for k in ('sig', 'dir', 'at'))
                seq = ev.get('seq')
                if not sig or direction not in ('买', '卖') or not re.match(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$', at):
                    continue
                # 两个级别的信号都进 latest：级别只决定推不推，不决定建不建水位线
                if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                    continue
                group, pos = sig + '|' + direction, (at, seq)
                if group not in latest or pos > latest[group][0]:
                    latest[group] = (pos, at, seq, ev)
            if not isinstance(prev, dict) or prev.get('v') != 3 or prev.get('a') != algo_version:
                summary['baseline'] += 1
                marks = {group: {'at': at, 'seq': seq, 's': 'baseline'}
                         for group, (_, at, seq, _ev) in latest.items()}
                bucket[period] = {'v': 3, 'a': algo_version, 'm': marks}
                dirty = True
                continue
            marks = prev['m']
            for group, (pos, at, seq, ev) in latest.items():
                old = marks.get(group)
                if old:
                    old_pos = (old['at'], old['seq'])
                    if pos < old_pos:
                        continue
                    if pos == old_pos and old.get('s') != 'retry':
                        if old.get('s') == 'reserved' and now.timestamp() - old.get('r', now.timestamp()) >= NOTIFY_RESERVATION_TTL:
                            old['s'] = 'uncertain'
                            old.pop('r', None)
                            dirty = True
                        continue
                else:
                    # 新信号组可能是算法重算后才出现的历史类别，先建立组内基线。
                    marks[group] = {'at': at, 'seq': seq, 's': 'baseline'}
                    summary['baseline'] += 1
                    dirty = True
                    continue
                # 时效过滤：信号触发时间必须落在当前扫描窗口（最新K线的交易时段）内；
                # 历史/补推信号只记水位线不推送，避免跨日/跨周末延迟数天后才通知。
                event_time = str(ev.get('confirm_at') or ev.get('event_at') or at)
                ok_time, why_time = _notify_signal_fresh(event_time, period,
                    last_bar.get(stock + '|' + period, ''), now)
                if not ok_time:
                    marks[group] = {'at': at, 'seq': seq, 's': 'stale'}
                    dirty = True
                    summary['stale'] += 1
                    continue
                # 只推所选级别（笔/段）；另一级别的信号仍要记水位线，否则切换级别时
                # 它那批历史信号会一次性被当成新触发全部推出去。
                parts = group.split('|')
                if len(parts) > 1 and parts[1] in ('bi', 'seg') and parts[1] != level:
                    marks[group] = {'at': at, 'seq': seq, 's': 'baseline'}
                    dirty = True
                    continue
                cats = [c for c in (ev.get('cats') or []) if c in NOTIFY_LABELS]
                hot = [c for c in cats if cur_on.get(c)]
                if hot:
                    marks[group] = {'at': at, 'seq': seq, 's': 'reserved', 'r': now.timestamp()}
                    pushes.append({'stock': stock, 'period': period, 'group': group, 'at': at, 'seq': seq,
                                   'confirm_at': event_time,
                                   'last_bar_d': last_bar.get(stock + '|' + period, ''),
                                   'hot': hot, 'title': ' + '.join(NOTIFY_LABELS[c] for c in hot),
                                   'body': str(ev.get('body') or '')})
                    dirty = True
                else:
                    marks[group] = {'at': at, 'seq': seq, 's': 'baseline'}
                    dirty = True
            bucket[period] = {'v': 3, 'a': algo_version, 'm': marks}
        missing = expected - returned
        if missing:
            scan_failed += len(missing)
            errs.extend('扫描结果缺失：%s' % k for k in sorted(missing)[:5])
        summary['failed'] = scan_failed
        if dirty:
            cur['seen'] = cur_seen
            saved = _notify_save(cur) and saved
    if not saved:
        summary.update(ok=False, saveFailed=True,
                       error='通知去重水位线保存失败，已停止推送；请检查 data 目录写入权限或磁盘')
        print('[notify] ' + summary['error'], flush=True)
        return summary
    for push_index, pz in enumerate(pushes):
        # 与设置更新共用进程锁：校验后到请求发出期间，不允许本进程设置被并发改写。
        # 网络请求最多等待 wecom_send 自身的超时；设置更新会在此期间短暂等待。
        with _NOTIFY['lock']:
            cur, cur_on, _cur_seen, cur_enabled, cur_periods = _notify_scan_ctx()
            cur_algo_version = _notify_algo_version()
            if _notify_scan_config_key(st, algo_version) != _notify_scan_config_key(cur, cur_algo_version):
                summary['settingsChangedBeforePush'] = True
                summary['failed'] += len(pushes) - push_index
                summary['ok'] = False
                summary['error'] = '推送期间通知设置已变化，剩余旧结果已取消'
                break
            if (pz['stock'] not in cur_enabled or pz['period'] not in cur_periods
                    or not any(cur_on.get(cat) for cat in pz['hot'])):
                continue
            push_now = datetime.datetime.now()
            fresh_bar, _why_bar = _notify_fresh(pz['period'], [{'d': pz['last_bar_d']}], push_now)
            fresh_signal, why_signal = _notify_signal_fresh(
                pz['confirm_at'], pz['period'], pz['last_bar_d'], push_now)
            if not fresh_bar or not fresh_signal:
                marks = _cur_seen.get(pz['stock'], {}).get(pz['period'], {}).get('m')
                if isinstance(marks, dict):
                    mark = marks.get(pz['group'])
                    if mark and (mark.get('at'), mark.get('seq')) == (pz['at'], pz['seq']):
                        mark['s'] = 'stale'
                        if not _notify_save(dict(cur, seen=_cur_seen)):
                            summary.update(ok=False, saveFailed=True,
                                           error='过期拦截水位线保存失败，已停止后续推送')
                            break
                summary['stale'] += 1
                continue
            r = wecom_send(pz['title'], pz['body'], '', pz['at'])
            marks = _cur_seen.get(pz['stock'], {}).get(pz['period'], {}).get('m')
            if isinstance(marks, dict):
                mark = marks.get(pz['group'])
                if mark and (mark.get('at'), mark.get('seq')) == (pz['at'], pz['seq']):
                    mark['s'] = 'sent' if r.get('ok') else ('retry' if r.get('notSent') else 'uncertain')
                    mark.pop('r', None)
                    if not _notify_save(dict(cur, seen=_cur_seen)):
                        summary['saveFailed'] = True
                        summary['ok'] = False
                        summary['error'] = '通知发送状态保存失败；事件占位仍保留，避免重复推送'
            if r.get('ok'):
                summary['pushed'] += 1
            else:
                summary['failed'] += 1
                if r.get('retryAfter'):
                    summary['retryAfter'] = max(summary.get('retryAfter', 0), int(r.get('retryAfter') or 0))
                msg = r.get('error') or '发送失败'
                if msg != _NOTIFY['err']:
                    _NOTIFY['err'] = msg
                    print('[notify] 推送失败：%s' % msg, flush=True)
    if errs:
        summary['errors'] = errs[:5]
    if summary['pushed'] or summary['baseline'] or summary['stale'] or errs:
        print('[notify] %s 股票%d 周期%d 对%d 事件%d 新推%d 基线%d 超时效跳过%d 数据滞后跳过%d 失败%d%s' % (
            tag or 'scan', summary['stocks'], len(periods), summary['pairs'], summary['events'],
            summary['pushed'], summary['baseline'], summary['stale'], summary.get('dataLagSkip', 0),
            summary['failed'], (' 错误:' + '; '.join(errs[:2])) if errs else ''), flush=True)
    return summary



@contextlib.contextmanager
def _notify_scan_file_lock():
    """跨进程扫描锁；锁文件保留在 data 目录，不随扫描结束删除。"""
    lock_path = NOTIFY_STATE + '.scan.lock'
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    f = open(lock_path, 'a+b')
    locked = False
    try:
        if os.name == 'nt':
            import msvcrt
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b'0')
                f.flush()
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as e:
                if e.errno in (errno.EACCES, errno.EAGAIN) or getattr(e, 'winerror', None) in (33, 36):
                    yield False
                    return
                raise
            locked = True
        else:
            import fcntl
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno in (errno.EACCES, errno.EAGAIN):
                    yield False
                    return
                raise
            locked = True
        yield True
    finally:
        if locked:
            try:
                f.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            finally:
                f.close()
        else:
            f.close()


def notify_scan_once(now=None, tag=''):
    """同一进程用线程锁、不同进程用文件锁，避免并发扫描重复推送。"""
    lock = _NOTIFY.get('scanLock')
    if lock is None:
        lock = threading.Lock()
        _NOTIFY['scanLock'] = lock
    if not lock.acquire(False):
        return {'ok': False, 'skipped': 'busy', 'error': '已有通知扫描正在执行'}
    try:
        try:
            with _notify_scan_file_lock() as acquired:
                if not acquired:
                    return {'ok': False, 'skipped': 'busy', 'error': '其他进程正在执行通知扫描'}
                return _notify_scan_once_unlocked(now, tag)
        except Exception as e:
            return {'ok': False, 'error': '通知扫描锁异常：%s' % e}
    finally:
        lock.release()

def _notify_in_session(now):
    wd = now.weekday()
    if wd >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 30 <= hm <= 11 * 60 + 30) or (13 * 60 <= hm <= 15 * 60)


def _notify_tick(now=None):
    """交易日盘中每分钟一次；16:00 起当天补扫一次；失败退避重试，成功后立即恢复。"""
    now = now or datetime.datetime.now()
    tag = now.strftime('%Y-%m-%d %H:%M')
    if now.weekday() >= 5:
        return False
    if _notify_in_session(now):
        if tag == _NOTIFY['last']:
            return False
        is_close = False
    else:
        if now.hour < 16 or _NOTIFY['close'] == tag[:10]:
            return False
        is_close = True
    if time.time() < float(_NOTIFY.get('retryAt') or 0):
        return False
    _NOTIFY['lastTry'] = tag
    _NOTIFY['busy'] = True
    res = {}
    try:
        res = notify_scan_once(now, tag)
        res = res if isinstance(res, dict) else {}
        ok = bool(res.get('ok')) and not res.get('failed')
        err = str(res.get('error') or '')
        if not ok and not err:
            err = '企业微信推送失败 %s 条' % res.get('failed')
    except Exception as e:
        print('[notify] 扫描异常：%s' % e, flush=True)
        ok = False
        err = '扫描异常：%s' % e
    finally:
        _NOTIFY['busy'] = False
        _NOTIFY['beat'] = time.time()
    _NOTIFY['lastSummary'] = res
    if ok:
        _NOTIFY['failCount'] = 0
        _NOTIFY['retryAt'] = 0.0
        _NOTIFY['lastOk'] = tag
        _NOTIFY['lastError'] = ''
        _NOTIFY['err'] = ''
        if is_close:
            _NOTIFY['close'] = tag[:10]
        else:
            _NOTIFY['close'] = ''
        _NOTIFY['last'] = tag
    else:
        n = int(_NOTIFY.get('failCount') or 0) + 1
        delay = min(300, 10 * (2 ** min(n - 1, 5)))
        try:
            delay = min(300, max(delay, int(res.get('retryAfter') or 0)))
        except (TypeError, ValueError):
            pass
        _NOTIFY['failCount'] = n
        _NOTIFY['lastError'] = err or '扫描失败'
        _NOTIFY['retryAt'] = time.time() + delay
    return True


def _notify_loop():
    _NOTIFY['started'] = time.time()
    _NOTIFY['beat'] = time.time()
    print('[notify] 后台扫描线程已启动', flush=True)
    while True:
        try:
            _notify_tick()
        except Exception as e:
            print('[notify] tick 异常：%s' % e, flush=True)
            _NOTIFY['lastError'] = '后台线程异常：%s' % e
        finally:
            _NOTIFY['busy'] = False
            _NOTIFY['beat'] = time.time()
        time.sleep(5)

def em_finance(code, market=''):
    """东财 F10 主要财务指标（最新一期）。指数没有财务报表，返回 None。

    页面走 /api/finance?code=601808，浏览器端拿不到（该接口无 CORS 头），
    所以由本机服务代取一次，精简成页面要的字段。
    """
    cd = str(code or '').strip().upper()
    if not cd:
        return None
    mkt = 'SH' if cd[:1] == '6' else ('BJ' if cd[:1] in ('4', '8') else 'SZ')
    mk = str(market or '').strip().upper()
    if mk in ('SH', 'SZ', 'BJ'):
        mkt = mk
    key = mkt + cd
    now = time.time()
    hit = _FIN_CACHE.get(key)
    if hit and now - hit[0] < 3600:
        return hit[1]
    url = ('https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew'
           '?type=0&code=' + mkt + cd)
    req = urllib.request.Request(url, headers={**UA, 'Referer': 'https://emweb.securities.eastmoney.com/'})
    with urllib.request.urlopen(req, timeout=20) as _r:
        _raw = _r.read()
    if _raw[:2] == b'\x1f\x8b':
        _raw = gzip.decompress(_raw)
    txt = _raw.decode('utf-8', 'ignore')
    j = json.loads(txt)
    rows = j.get('data') or []
    if not rows:
        return None
    d = rows[0]

    def num(k):
        v = d.get(k)
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out = {
        'ok': True, 'code': cd, 'report': d.get('REPORT_DATE_NAME') or '',
        'eps': num('EPSJB'), 'bps': num('BPS'),
        'rev': num('TOTALOPERATEREVE'), 'revYoy': num('TOTALOPERATEREVETZ'),
        'np': num('PARENTNETPROFIT'), 'npYoy': num('PARENTNETPROFITTZ'),
        'roe': num('ROEJQ'), 'gpm': num('XSMLL'), 'npm': num('XSJLL'),
        'debt': num('ZCFZL'), 'ocf': num('MGJYXJJE'),
        'src': '东方财富 F10',
    }
    _FIN_CACHE[key] = (now, out)
    return out


def norm_day(d):
    d = str(d).strip()
    return d[:16] if len(d) >= 16 else d[:10]


# ---------------- 数据源 ----------------
_EM_FAIL = {'until': 0.0}   # 东财断连后冷却 60s：别每次都重试三轮拖慢新浪/腾讯兜底


def kline_em(code, market, period, fqt=0):
    """东财：日/周/月全历史。返回 (bars, name, source)。
    fqt：0 不复权 / 1 前复权 / 2 后复权（东财接口原生支持，见 push2his 的 fqt 参数）。"""
    if not _src_on('em'):
        raise RuntimeError('东方财富数据源已停用')
    if time.time() < _EM_FAIL.get('until', 0.0):
        raise RuntimeError('东方财富暂不可用（冷却中）')
    klt = PERIOD_EM[period]
    url = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + secid(code, market)
           + '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56&klt=' + str(klt)
           + '&fqt=' + str(fqt) + '&beg=0&end=20500101&lmt=1000000')
    j = None
    last_err = None
    for _try in range(3):                       # 东财偶发直接断连，重试两次能救回大半
        try:
            j = json.loads(http_get(url))
            break
        except Exception as e:
            last_err = e
            time.sleep(0.25 * (_try + 1))
    if j is None:
        _EM_FAIL['until'] = time.time() + 60
        raise last_err or RuntimeError('东财无响应')
    data = j.get('data') or {}
    out = []
    for line in data.get('klines') or []:
        p = line.split(',')
        if len(p) < 6:
            continue
        out.append({'d': norm_day(p[0]), 'o': float(p[1]), 'c': float(p[2]),
                    'h': float(p[3]), 'l': float(p[4]), 'v': float(p[5])})
    return out, data.get('name') or '', '东方财富' + ('后复权' if str(fqt) == '2' else ('前复权' if str(fqt) == '1' else ''))


def _sina_kline(code, market, scale, datalen):
    """新浪 CN_MarketData.getKLineData：分钟与日/周/月线共用，差异只有 scale 与 datalen。"""
    if not _src_on('sina'):
        raise RuntimeError('新浪行情数据源已停用')
    sym = ('sh' if str(market) in ('1', 'sh') else 'sz') + code
    url = ('http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData'
           '?symbol=' + sym + '&scale=' + str(scale) + '&ma=no&datalen=' + str(datalen))
    rows = json.loads(http_get(url, referer='https://finance.sina.com.cn'))
    out = []
    for r in rows or []:
        try:
            out.append({'d': norm_day(r['day']), 'o': float(r['open']), 'h': float(r['high']),
                        'l': float(r['low']), 'c': float(r['close']), 'v': float(r.get('volume') or 0)})
        except (KeyError, TypeError, ValueError):
            continue
    return out, '', '新浪财经'


def kline_sina(code, market, minutes):
    """新浪：5/15/30/60 分钟，datalen=5011 能取到约 5000 根。"""
    return _sina_kline(code, market, minutes, 5011)


def kline_sina_daily(code, market, scale=240):
    """新浪日/周/月线（scale 240/1200/7200）。东财偶尔整段拒连时的替补。"""
    return _sina_kline(code, market, scale, 6000)


# 外盘品种 → 新浪 GlobalFuturesService 的 symbol
_HF_SINA = {
    'hf_XAU': 'XAU', 'hf_XAG': 'XAG',
    'hf_GC': 'GC', 'hf_SI': 'SI', 'hf_HG': 'HG',
    'hf_CL': 'CL', 'hf_OIL': 'OIL', 'hf_NG': 'NG',
}
# 显示名：页面名录里叫「伦敦金 / WTI原油」，服务端返回时保持一致
_HF_NAME = {
    'hf_XAU': '伦敦金', 'hf_XAG': '伦敦银',
    'hf_GC': '纽约黄金', 'hf_SI': '纽约白银', 'hf_HG': 'COMEX铜',
    'hf_CL': 'WTI原油', 'hf_OIL': '布伦特原油', 'hf_NG': '天然气',
}


def _agg_hf_days(bars, period):
    """外盘日线 → 周/月/季/年：按日历分组，开取首、收取尾、高低取极值、量求和。
    新浪 / yfinance / FBA 三路共用，避免同一个周期在不同源下口径不一致。"""
    p = str(period)
    if p not in ('5', '6', '10', '11'):
        return bars

    def key_of(d):
        y, mo, da = int(d[:4]), int(d[5:7]), int(d[8:10])
        if p == '5':
            return datetime.date(y, mo, da).isocalendar()[:2]
        if p == '6':
            return (y, mo)
        if p == '10':
            return (y, (mo - 1) // 3)
        return (y,)

    out, cur, ck = [], None, None
    for b in bars:
        k = key_of(b['d'])
        if cur is not None and k == ck:
            cur['h'] = max(cur['h'], b['h']); cur['l'] = min(cur['l'], b['l'])
            cur['c'] = b['c']; cur['v'] += b['v']; cur['d'] = b['d']
        else:
            if cur is not None:
                out.append(cur)
            cur = dict(b); ck = k
    if cur is not None:
        out.append(cur)
    return out


def kline_sina_global(code, period='4'):
    if not _src_on('abroad'):
        raise RuntimeError('外盘数据源已停用')
    """外盘商品日线（新浪 GlobalFuturesService），周/月/季/年按日线聚合。

    为什么要这一路：外盘品种页面原本靠浏览器直连东财 push2his，可这条链路在本机
    和手机 5G 上都经常被直接断连（前端只看到 Failed to fetch），而新浪这个接口
    稳、历史深（CL 回到 1996、XAU 回到 2006），且本机服务能取到。
    """
    sym = _HF_SINA.get(code)
    if not sym:
        return None, '该外盘品种没有对应代码'
    url = ('https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20t=/'
           'GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=' + sym
           + '&_=' + str(int(time.time())))
    txt = http_get(url, timeout=15, referer='https://finance.sina.com.cn')
    m = re.search(r'\[\s*\{.*\}\s*\]', txt, re.S)
    if not m:
        return None, '新浪外盘返回格式异常'
    rows = json.loads(m.group(0))
    bars = []
    for r in rows or []:
        try:
            c = float(r['close'])
            if not c > 0:
                continue
            bars.append({'d': norm_day(r['date']), 'o': float(r['open']), 'h': float(r['high']),
                         'l': float(r['low']), 'c': c, 'v': float(r.get('volume') or 0)})
        except (KeyError, TypeError, ValueError):
            continue
    if not bars:
        return None, '新浪外盘无数据'
    bars.sort(key=lambda b: b['d'])
    return _agg_hf_days(bars, period), '新浪外盘'


# ---------------- 外盘期货：yfinance / fba-finance ----------------
# 配置（启动行情服务前设环境变量即可，不需要改代码）：
#   KLINE_HF_SOURCES   源顺序，逗号分隔，默认 sina,yfinance,fba；写 sina 就关掉 Yahoo 两路
#   KLINE_HF_CACHE_TTL 成功结果缓存秒数，默认 300（Yahoo 有速率限制，别每次点都打）
_HF_YF = {
    'hf_XAU': 'XAUUSD=X', 'hf_XAG': 'XAGUSD=X',
    'hf_GC': 'GC=F', 'hf_SI': 'SI=F', 'hf_HG': 'HG=F',
    'hf_CL': 'CL=F', 'hf_OIL': 'BZ=F', 'hf_NG': 'NG=F',
}
# Yahoo 的日/周/月直接给；季/年用日线再聚合（与新浪同一套日历口径）。
_HF_YF_PERIOD = {'4': ('1d', 'max'), '5': ('1wk', 'max'), '6': ('1mo', 'max'),
                 '10': ('1d', 'max'), '11': ('1d', 'max')}
_HF_CACHE = {}
_HF_TTL = max(30, int(os.environ.get('KLINE_HF_CACHE_TTL', '300') or 300))


def hf_sources():
    raw = os.environ.get('KLINE_HF_SOURCES', 'sina,yfinance,fba')
    return [s.strip().lower() for s in raw.split(',') if s.strip()]


def hf_pkg(name):
    """只探测包在不在，不 import：服务启动不该被 yfinance 拖慢。"""
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _hf_err_text(e):
    s = str(e) or type(e).__name__
    if ('RateLimit' in s or 'Too Many Requests' in s or ' 429' in s):
        return 'Yahoo 限速'
    if ('timed out' in s.lower() or 'Timeout' in s):
        return '超时'
    return s[:100]


def _hf_cache_get(key):
    hit = _HF_CACHE.get(key)
    if hit and (time.time() - hit[0]) < _HF_TTL:
        return hit[1]
    return None


def _hf_cache_put(key, bars):
    _HF_CACHE[key] = (time.time(), bars)
    if len(_HF_CACHE) > 48:
        for k in sorted(_HF_CACHE, key=lambda x: _HF_CACHE[x][0])[:12]:
            _HF_CACHE.pop(k, None)


def _hf_df_to_bars(df, period):
    """pandas DataFrame → 项目统一 bars：yfinance / FBA 共用这一处字段映射。

    yfinance 新版给 MultiIndex 列（('Close','CL=F')），FBA 兼容层给单层列，
    先统一展平；索引是带时区的 DatetimeIndex，日期只取到日。
    auto_adjust=False → 原始成交价，与新浪外盘同口径，不引入假复权跳空。
    """
    if df is None or len(df) == 0:
        return []
    try:
        if getattr(df.columns, 'nlevels', 1) > 1:
            df = df.copy()
            df.columns = [c[0] if isinstance(c, tuple) else c for c in df.columns]
        if not {'Open', 'High', 'Low', 'Close'}.issubset(set(df.columns)):
            return []
        out = []
        for ts, row in df.iterrows():
            try:
                c = float(row['Close'])
                if not (c > 0) or c != c:
                    continue
                v = row.get('Volume')
                try:
                    v = float(v) if v == v else 0.0
                except (TypeError, ValueError):
                    v = 0.0
                out.append({'d': ts.strftime('%Y-%m-%d'), 'o': float(row['Open']),
                            'h': float(row['High']), 'l': float(row['Low']),
                            'c': c, 'v': v})
            except (TypeError, ValueError, AttributeError):
                continue
        if not out:
            return []
        out.sort(key=lambda b: b['d'])
        return _agg_hf_days(out, period)
    except Exception:
        return []


def kline_yfinance(code, period='4'):
    if not _src_on('abroad'):
        return None, '外盘数据源已停用'
    sym = _HF_YF.get(code)
    if not sym:
        return None, '没有 yfinance 代码映射'
    pair = _HF_YF_PERIOD.get(str(period))
    if not pair:
        return None, 'yfinance 不支持该周期'
    key = ('yf', sym, str(period))
    hit = _hf_cache_get(key)
    if hit:
        return hit, 'Yahoo Finance(yfinance·缓存)'
    interval, rng = pair
    try:
        import yfinance as yf
        try:                       # 清掉上一次调用留下的错误，避免误报旧限速
            from yfinance import shared as _yf_shared
            getattr(_yf_shared, '_ERRORS', {}).clear()
        except Exception:
            pass
        df = yf.download(sym, period=rng, interval=interval, auto_adjust=False,
                         progress=False, threads=False, timeout=8)
        # yfinance 1.8 限速时不一定抛异常：它打印一行再返回空 DataFrame，
        # 真实原因藏在 shared._ERRORS 里，取出来才能分清「限速」和「没这代码」。
        try:
            from yfinance import shared as _yf_shared
            _e = getattr(_yf_shared, '_ERRORS', {}) or {}
            if _e:
                return None, 'yfinance ' + _hf_err_text(' '.join(str(v) for v in _e.values()))
        except Exception:
            pass
    except Exception as e:
        return None, 'yfinance ' + _hf_err_text(e)
    bars = _hf_df_to_bars(df, period)
    if not bars:
        return None, 'yfinance 无数据（可能限速或该代码无历史）'
    _hf_cache_put(key, bars)
    return bars, 'Yahoo Finance(yfinance)'


def kline_fba(code, period='4'):
    """FBA Finance 多 provider 聚合；这里只用它的 yfinance 兼容层，不需要 API key。"""
    if not _src_on('abroad'):
        return None, '外盘数据源已停用'
    sym = _HF_YF.get(code)
    if not sym:
        return None, '没有 FBA 代码映射'
    pair = _HF_YF_PERIOD.get(str(period))
    if not pair:
        return None, 'FBA 不支持该周期'
    key = ('fba', sym, str(period))
    hit = _hf_cache_get(key)
    if hit:
        return hit, 'FBA Finance(缓存)'
    interval, rng = pair
    try:
        from fba_finance import download as fba_download
        # fba 会往 stdout 打印 provider 探测过程，别让它污染 server.log
        with contextlib.redirect_stdout(io.StringIO()):
            df = fba_download(sym, period=rng, interval=interval,
                              auto_adjust=False, threads=False)
    except Exception as e:
        return None, 'FBA ' + _hf_err_text(e)
    bars = _hf_df_to_bars(df, period)
    if not bars:
        return None, 'FBA 无数据（provider 全失败或限速）'
    _hf_cache_put(key, bars)
    return bars, 'FBA Finance'


# ---------------- 本地 CSV K 线（用户导入的行情文件） ----------------
# 白名单：浏览器只能指定下面这张表，不能传任意路径。
CSV_KLINE_DIR = os.environ.get('KLINE_CSV_DIR', os.path.join(BASE_DIR, 'data'))
CSV_KLINES = {'xauusd5m': ('xauusd-5m-100000.csv', 'XAUUSD 5分', '0')}
_CSV_CACHE = {}
# 10 万根 5 分线一次性塞进页面会把前端缠论计算卡死；默认只给最近一段，
# 需要全量时在 URL 加 &all=1（数据量 6MB，前端会明显变慢）。
_CSV_LIMIT = max(1000, int(os.environ.get('KLINE_CSV_LIMIT', '12000') or 12000))
_CSV_META = {}          # key -> {'total': 聚合后总根数, 'limited': 是否被截断}


def csv_kline_path(key):
    rec = CSV_KLINES.get(key)
    return os.path.join(CSV_KLINE_DIR, rec[0]) if rec else None


def kline_csv(code, period='0', all_data=False, limit=None, before=None):
    """读导入的 CSV（datetime_utc,open,high,low,close,vol）并按周期返回。
    时间保持文件里的 UTC 原样，不转北京时间，免得和外汇软件对不上。"""
    key = str(code)
    rec = CSV_KLINES.get(key)
    if not rec:
        return None, None, '没有这个本地 CSV 品种'
    path = csv_kline_path(key)
    if not os.path.isfile(path):
        return None, None, '本地 CSV 不存在：%s' % path
    try:
        mt = os.path.getmtime(path)
    except Exception:
        mt = 0
    hit = _CSV_CACHE.get(key)
    if hit and hit[0] == mt:
        bars = hit[1]
    else:
        bars = []
        with open(path, 'r', encoding='utf-8-sig') as f:
            for line in f:
                p = line.strip().split(',')
                if len(p) < 6 or p[0] == 'datetime_utc':
                    continue
                try:
                    c = float(p[4])
                    if not (c > 0):
                        continue
                    bars.append({'d': p[0].strip().replace('T', ' ')[:16],
                                 'o': float(p[1]), 'h': float(p[2]), 'l': float(p[3]),
                                 'c': c, 'v': float(p[5] or 0)})
                except (TypeError, ValueError):
                    continue
        if not bars:
            return None, None, '本地 CSV 没有可解析的 K 线'
        bars.sort(key=lambda b: b['d'])
        _CSV_CACHE[key] = (mt, bars)
    p = str(period)
    if p in PERIOD_MIN:
        mins = PERIOD_MIN[p]
        out = bars if mins == 5 else agg_minute(bars, mins)
    elif p in ('4', '5', '6', '10', '11'):
        out, cur, day = [], None, None
        for b in bars:
            dd = b['d'][:10]
            if day == dd and cur:
                cur['h'] = max(cur['h'], b['h']); cur['l'] = min(cur['l'], b['l'])
                cur['c'] = b['c']; cur['v'] += b['v']; cur['d'] = dd
            else:
                if cur:
                    out.append(cur)
                cur = dict(b); cur['d'] = dd; day = dd
        if cur:
            out.append(cur)
        if p != '4':
            out = _agg_hf_days(out, p)
    else:
        return None, None, '本地 CSV 不支持周期 %s' % p
    # 懒加载：before 给的是「已加载最早一根」的时间，只返回它之前的那一段。
    if before:
        cut = len(out)
        for i, b in enumerate(out):
            if b['d'] >= before:
                cut = i
                break
        out = out[:cut]
    total = len(out)
    lim = total if all_data else int(limit or _CSV_LIMIT)
    more = total > lim
    if more:
        out = out[-lim:]
    _CSV_META[key] = {'period': p, 'total': total, 'limited': more, 'more': more,
                      'from': out[0]['d'] if out else '', 'to': out[-1]['d'] if out else ''}
    return out, rec[1], '本地CSV(UTC)'



def kline_hf(code, period='4', all_data=False, limit=None, before=None):
    """按 KLINE_HF_SOURCES 顺序取外盘期货；某一路异常或空数据就静默退到下一路。"""
    # 导入的 XAUUSD 5 分 CSV 就是伦敦金现货本身：分钟周期直接用它，
    # 日线及以上仍走新浪外盘（历史回到 2006，比 CSV 的 442 根深得多）。
    if code == 'hf_XAU' and str(period) in ('0', '1', '2', '3', '12'):
        bars, _nm, src = kline_csv('xauusd5m', period, all_data, limit, before)
        if bars:
            return bars, '伦敦金 · ' + src
    if not _src_on('abroad'):
        return None, '外盘数据源已停用'
    errs = []
    for s in hf_sources():
        try:
            if s == 'sina':
                bars, src = kline_sina_global(code, period)
            elif s == 'yfinance':
                bars, src = kline_yfinance(code, period)
            elif s == 'fba':
                bars, src = kline_fba(code, period)
            else:
                errs.append('%s:未知源' % s)
                continue
        except Exception as e:
            errs.append('%s:%s' % (s, _hf_err_text(e)))
            continue
        if bars:
            return bars, src
        if src:
            errs.append('%s:%s' % (s, _hf_err_text(src)))
    return None, '外盘均失败（%s）' % '; '.join(errs)


def kline_tx(code, market, minutes):
    """腾讯：1 分钟只有它给（约 800 根），5 分钟以上也能用。"""
    if not _src_on('tx'):
        raise RuntimeError('腾讯行情数据源已停用')
    sym = ('sh' if str(market) in ('1', 'sh') else 'sz') + code
    url = ('http://ifzq.gtimg.cn/appstock/app/kline/mkline?param=' + sym + ',m' + str(minutes) + ',,800')
    j = json.loads(http_get(url, referer='https://gu.qq.com/'))
    node = (j.get('data') or {}).get(sym) or {}
    rows = node.get('m' + str(minutes)) or node.get('qfqm' + str(minutes)) or []
    out = []
    for r in rows:
        if len(r) < 6:
            continue
        d = str(r[0])
        if len(d) >= 12:                      # 202611101015 -> 2026-11-10 10:15
            d = d[0:4] + '-' + d[4:6] + '-' + d[6:8] + ' ' + d[8:10] + ':' + d[10:12]
        out.append({'d': d, 'o': float(r[1]), 'c': float(r[2]), 'h': float(r[3]),
                    'l': float(r[4]), 'v': float(r[5])})
    return out, '', '腾讯财经'


_SD_DOWN_UNTIL = 0.0


def _sd_rows(table, code):
    """本机库（E:\\chan-kline-app\\数据源）读一组记录。sdk 用法是 rd.vals(表, '600000*')，返回 dict 列表；
    rd.vals(表, code, '2026*') 这种三参形式会返回「Missing required parameters」，别用。"""
    global _SD_DOWN_UNTIL
    if time.time() < _SD_DOWN_UNTIL:
        raise RuntimeError('本机行情库 stockdb 未启动（127.0.0.1:7899 无监听）')
    try:
        with socket.create_connection(('127.0.0.1', 7899), timeout=0.25):
            pass
    except OSError:
        _SD_DOWN_UNTIL = time.time() + 5.0
        raise RuntimeError('本机行情库 stockdb 未启动（127.0.0.1:7899 无监听）')
    from stockdb import rd
    return list(rd.vals(table, str(code) + '*'))


def _sd_date(d):
    d = str(int(d))
    if len(d) >= 14:                     # 20261109150000 -> 2026-11-09 15:00
        return d[0:4] + '-' + d[4:6] + '-' + d[6:8] + ' ' + d[8:10] + ':' + d[10:12]
    if len(d) >= 8:                      # 20261109 -> 2026-11-09
        return d[0:4] + '-' + d[4:6] + '-' + d[6:8]
    return d


# ---------------- 通达信离线数据（D:\通达信软件\通达信自用版\vipdoc） ----------------
# 两种二进制文件，都是 32 字节一条：
#   lday\sh600000.day   日期(int YYYYMMDD) 开 高 低 收(int，×100) 金额(float) 量(int) 保留
#   minline\*.lc1 / fzline\*.lc5   日期(ushort) 分钟(ushort) 开 高 低 收(float) 金额(float) 量(int) 保留
TDX_HOME = os.environ.get('TDX_HOME', r'D:\通达信软件\通达信自用版\vipdoc')

# ---------------- 本机行情库 stockdb（E:\chan-kline-app\数据源） ----------------
# 2026-12-06 起数据目录从 E:\stockdb 搬到项目的「数据源」下：
#   数据源\stockdb\         stockdb.exe / stockdb.conf / data / mydb / pybao
#   数据源\                 stockdb 目录 + 导出表格（xls/xlsx/csv）
# 页面上的「目录」显示 STOCKDB_HOME（用户认的那层），实际数据与 SDK 都在 STOCKDB_DIR。
# rd 客户端只认 127.0.0.1:7899（stockdb.exe 起在本机），所以这里主要决定：
#   ① 状态接口报的路径 ② 从哪个 pybao 目录 import stockdb。
STOCKDB_HOME = os.environ.get('STOCKDB_HOME', r'E:\chan-kline-app\数据源')


def _resolve_stockdb_dir(home):
    """home 可能直接指 stockdb 程序目录，也可能指它的上一层「数据源」。"""
    for cand in (home, os.path.join(home, 'stockdb')):
        if os.path.isdir(os.path.join(cand, 'data')) or os.path.isdir(os.path.join(cand, 'pybao')):
            return cand
    return home


STOCKDB_DIR = _resolve_stockdb_dir(STOCKDB_HOME)
# stockdb 的 Python SDK 是 pybao 下的 stockdb.pyd，需要把这个目录放进 sys.path 才能 import。
for _sd_p in (os.path.join(STOCKDB_DIR, 'pybao'), os.path.join(STOCKDB_HOME, 'pybao'), STOCKDB_DIR):
    if os.path.isdir(_sd_p) and _sd_p not in sys.path:
        sys.path.insert(0, _sd_p)


def _tdx_path(code, kind, order=None):
    """kind: 'day' | 'lc1' | 'lc5'。按 sh/sz/bj 依次找同名文件；
    order 可指定优先顺序（000xxx 在沪市是指数、在深市是个股，必须按市场来）。"""
    c = str(code).strip().zfill(6)
    sub = {'day': 'lday', 'lc1': 'minline', 'lc5': 'fzline'}[kind]
    ext = '.day' if kind == 'day' else '.' + kind
    for mk in (order or ('sh', 'sz', 'bj')):
        p = os.path.join(TDX_HOME, mk, sub, mk + c + ext)
        if os.path.exists(p):
            return p
    return None


def _tdx_day_div(code):
    """通达信日线的价格是「按分存的整数」，但不同品种的倍数不一样：

    - 股票、指数：×100
    - 基金 / ETF / LOF：×1000
    - 可转债 / 公司债：×10000

    2026-11-28 之前一律按 100 除，ETF 就被放大了 10 倍（159995 真实 0.836 读成 8.36），
    再把在线最近两日接上去，图上就是「历史 7~34、最近 0.8」的断层。
    """
    c = str(code or '').strip()
    if len(c) != 6 or not c.isdigit():
        return 100.0
    if c[:3] in ('110', '111', '113', '118', '120', '123', '127', '128'):
        return 10000.0
    if c[0] == '5' or c[:2] in ('15', '16', '18'):
        return 1000.0
    return 100.0


def _read_tdx_day(path, div=100.0):
    raw = open(path, 'rb').read()
    out = []
    div = float(div) or 100.0
    for i in range(len(raw) // 32):
        try:
            d, o, h, l, c, amt, vol, _r = struct.unpack('<IIIIIfII', raw[i * 32:(i + 1) * 32])
        except struct.error:
            break
        if not (19000101 <= d <= 21001231):
            continue
        s = str(d)
        out.append({'d': s[0:4] + '-' + s[4:6] + '-' + s[6:8], 'o': o / div, 'h': h / div,
                    'l': l / div, 'c': c / div, 'v': float(vol), 'a': float(amt)})
    return out


def _read_tdx_min(path):
    raw = open(path, 'rb').read()
    out = []
    for i in range(len(raw) // 32):
        try:
            dt, tm, o, h, l, c, _amt, vol, _r = struct.unpack('<HHfffffII', raw[i * 32:(i + 1) * 32])
        except struct.error:
            break
        y, rest = dt // 2048 + 2004, dt % 2048
        mo, dd = rest // 100, rest % 100
        if not (1 <= mo <= 12 and 1 <= dd <= 31):
            continue
        out.append({'d': '%04d-%02d-%02d %02d:%02d' % (y, mo, dd, tm // 60, tm % 60),
                    'o': float(o), 'h': float(h), 'l': float(l), 'c': float(c),
                    'v': float(vol), 'a': float(_amt)})
    return out


def _tdx_last_day(code):
    """通达信日线文件的最后一天（YYYY-MM-DD），用作「今天该到哪」的本地参照。

    通达信客户端收盘后会把日线补到当天，比分钟文件（.lc1/.lc5，常停在盘后下载那一次）
    勤快得多，所以拿它当参照：分钟数据一旦落后于它，就说明本地分钟线没跟上。
    """
    try:
        p = _tdx_path(code, 'day')
        if not p:
            return ''
        raw = open(p, 'rb').read()
        if len(raw) < 32:
            return ''
        d = struct.unpack('<I', raw[-32:-28])[0]
        if not (19000101 <= d <= 21001231):
            return ''
        return '%04d-%02d-%02d' % (d // 10000, d // 100 % 100, d % 100)
    except Exception:
        return ''


def _with_online_tail(bars, source, code, market, period, fq):
    """本机库/通达信离线的最后一根可能比在线慢一拍（2026-11-24：30 分线只到 11-20）。

    落后于本地日线参照日时，补一次在线尾巴（本机历史 + 在线最新，merge_bars 拼接）。
    在线也取不到就原样返回——宁可旧，不要空。
    """
    if not bars:
        return bars, source
    ref = _tdx_last_day(code)
    if not ref:
        return bars, source
    last = str(bars[-1].get('d') or '')[:10]
    if not last or last >= ref:
        return bars, source
    try:
        ob, _nm, _osrc = kline_online_pref(code, market, period, fq, count=_tail_count(period))
    except Exception:
        return bars, source
    if not ob:
        return bars, source
    if str(ob[-1].get('d') or '')[:10] <= last:
        return bars, source
    try:
        merged, how = merge_bars(bars, ob)
    except Exception:
        return bars, source
    if not merged or str(merged[-1].get('d') or '')[:10] <= last:
        return bars, source
    return merged, '%s + 在线补尾（本机到 %s）' % (source, last)


def _recent_day_set(bars, n=2):
    """取序列最后 n 个不同日期（YYYY-MM-DD），作为「最近两天」的分界。"""
    got = []
    for b in reversed(bars or []):
        d = str(b.get('d') or '')[:10]
        if d and d not in got:
            got.append(d)
            if len(got) >= n:
                break
    return set(got)


def _online_tail_days(period):
    """auto 在线补尾窗口：日线 2 个交易日、周/月/季/年 1 个周期、分钟 5 个交易日。"""
    p = str(period)
    if p == '4':
        return 2
    if p in ('5', '6', '10', '11'):
        return 1
    return 5


def _online_tail_label(period):
    p = str(period)
    if p == '4':
        return '在线近2日'
    if p in ('5', '6', '10', '11'):
        return '在线近1周期'
    return '在线近5日'


def _splice_recent_online(local, online, n=2):
    """历史段用本地/通达信离线，最近窗口整段换成在线源；n 可为整数天数或页面周期代号。

    在线可能是前复权、离线是不复权，接缝按「重叠日收盘价比」缩放历史段；
    找不到重叠日（停牌、口径完全不同）就不缩放，宁可留个小跳空也不硬拼。
    分钟线的 d 带时刻，这里一律按前 10 位（交易日）切，不会把同一天切两半。
    """
    if not online:
        return local, 'local-only'
    if not local:
        return online, 'online-only'
    if isinstance(n, str):
        p = str(n)
        if p in ('5', '6', '10', '11'):
            def pkey(d):
                try:
                    if p == '5':
                        y, w, _ = datetime.date(int(d[:4]), int(d[5:7]), int(d[8:10])).isocalendar()
                        return '%04d-W%02d' % (y, w)
                    if p == '6':
                        return d[:7]
                    if p == '10':
                        return d[:4] + str((int(d[5:7]) - 1) // 3)
                    return d[:4]
                except Exception:
                    return d[:10]
            last_key = pkey(str(online[-1].get('d') or '')) if online else ''
            days = sorted(set(str(b.get('d') or '')[:10] for b in online
                              if pkey(str(b.get('d') or '')[:10]) == last_key))
        else:
            days = _recent_day_set(online, _online_tail_days(p))
    else:
        days = _recent_day_set(online, int(n))
    if not days:
        return local, 'local-only'
    cut = min(days)
    if isinstance(n, str) and str(n) in ('5', '6', '10', '11'):
        # 聚合周期的日期是末个交易日：离线当前周可能标周四、在线同一周标周五，
        # 只按日期切会留下整根本地周线，再叠一根在线周线。按周期键整段替换。
        head = [b for b in local if pkey(str(b.get('d') or '')[:10]) < last_key]
        tail = [b for b in online if pkey(str(b.get('d') or '')[:10]) == last_key]
    else:
        head = [b for b in local if str(b.get('d') or '')[:10] < cut]
        tail = [b for b in online if str(b.get('d') or '')[:10] in days]
    if not head:
        return tail, 'online-only'
    if not tail:
        return local, 'local-only'
    o_by_day, l_by_day = {}, {}
    for b in online:
        o_by_day.setdefault(str(b.get('d') or '')[:10], []).append(b)
    for b in head:
        l_by_day.setdefault(str(b.get('d') or '')[:10], []).append(b)
    k = None
    for d in sorted(o_by_day, reverse=True):
        if d >= cut or d not in l_by_day:
            continue
        oc = o_by_day[d][-1].get('c')
        lc = l_by_day[d][-1].get('c')
        if oc and lc:
            k = float(oc) / float(lc)
            break
    ok = k is not None and 0.2 < k < 5
    if ok and abs(k - 1) > 1e-9:
        head = [{'d': b['d'], 'o': float(b['o']) * k, 'h': float(b['h']) * k,
                 'l': float(b['l']) * k, 'c': float(b['c']) * k, 'v': b.get('v') or 0}
                for b in head]
    if not ok:
        # 两段价格不成比例（十倍/复权因子对不上）时不再硬拼：硬拼出来的历史+尾巴
        # 会在接缝处出现一个假的暴跌（2026-11-28 的 159995 就是这样），宁可少两天新鲜度。
        return local, 'spliced@%s(%s，保留本地)' % (cut, '无重叠日' if k is None else '比例异常')
    seam = ('×%.4f' % k) if abs(k - 1) > 1e-9 else '×1'
    return head + tail, 'spliced@%s(%s)' % (cut, seam)


def _tdx_hist_path(code, kind, market):
    """项目离线历史分钟库的 .lc1/.lc5 路径；kind: 'lc1'|'lc5'。按市场优先，不跨市场误读同码。"""
    c = str(code).strip()
    c = re.sub(r'^(sh|sz|bj)', '', c, flags=re.I).split('.')[0]
    if not c.isdigit() or len(c) > 6 or kind not in ('lc1', 'lc5'):
        return None
    c = c.zfill(6)
    sub = 'minline' if kind == 'lc1' else 'fzline'
    try:
        mk = int(market)
    except (TypeError, ValueError):
        mk = 1 if c[:1] in ('5', '6', '9') else 0
    order = ('sz',) if mk == 0 else ('sh',)
    names = [m + c + '.' + kind for m in order]
    if mk == 1 and c == '000001':
        names.append('sh999999.' + kind)
    pdir = '1分钟-2005-2008（4年）' if kind == 'lc1' else '5分钟-2005-2008（4年）'
    for nm in names:
        m = nm[:2]
        for p in (os.path.join(TDX_HIST_HOME, m, sub, nm),
                  os.path.join(TDX_IMPORT_MINS, pdir, m, nm)):
            if os.path.exists(p):
                return p
    return None


def kline_tdx_hist(code, period, market, fq=0):
    """从项目离线历史分钟库读取整段历史（不截最近窗口）；7=1分、0=5分，其余分钟周期由 .lc5 聚合。
    返回 (bars, source)；没有该标的/周期返回 None。离线文件只有原始价，fq != 0 直接拒绝。"""
    if fq not in (0, '0', None):
        return None
    if not _src_on('tdx'):
        return None
    p = str(period)
    if p == '7':
        path = _tdx_hist_path(code, 'lc1', market)
        if not path:
            return None
        bars = _read_tdx_min(path)
        return (bars, '通达信离线历史(1分)') if bars else None
    if p in PERIOD_MIN:
        path = _tdx_hist_path(code, 'lc5', market)
        if not path:
            return None
        one = _read_tdx_min(path)
        if not one:
            return None
        if p == '0':
            return one, '通达信离线历史(5分)'
        mins = PERIOD_MIN[p]
        bars = agg_minute(one, mins)
        return (bars, '通达信离线历史(%d分聚合)' % mins) if bars else None
    return None


def _ds_adapters():
    """懒加载免费扩展数据源适配器（baostock / akshare），缺失不影响其它数据源。"""
    import source_adapters
    return source_adapters


def _src_on(src):
    """数据源启用开关；读不到配置时保持原有路由，不因配置异常中断行情。"""
    try:
        return bool(_ds_adapters().source_enabled(src))
    except Exception:
        return True


def kline_tdx(code, period, market=None, fq=0):
    """通达信离线数据：日线给全历史（沪指可回到 1990），分钟线由 .lc1/.lc5 聚合。
    market 传 0/1 时按该市场优先找文件，避免深市 000xxx 被沪市同名指数顶掉。
    离线文件本身只有不复权原始价，没有 gbbq 因子换算；fq != 0 一律拒绝。"""
    if fq not in (0, '0', None):
        return None, None, '通达信离线只有不复权数据（不支持复权）'
    # 明确指定市场时不能再跨市场同名兜底：000008 在深市是神州高铁、沪市是「综合指数」，
    # sz 文件不存在却退到 sh000008.day，就会用 3500 点的指数 K 配 2 元的个股现价。
    # 找不到就让上层退回 stockdb / 在线源，而不是拿同名指数的历史。
    if not _src_on('tdx'):
        return None, None, '通达信离线数据源已停用'
    order = ('sz', 'bj') if market == 0 else (('sh',) if market == 1 else ('sh', 'sz', 'bj'))
    try:
        if period in ('4', '5', '6', '10', '11'):
            p = _tdx_path(code, 'day', order)
            if not p:
                return None, None, '通达信离线没有 %s 的日线（%s\\lday）' % (code, TDX_HOME)
            bars = _read_tdx_day(p, _tdx_day_div(code))
            if not bars:
                return None, None, '通达信离线日线文件为空：%s' % os.path.basename(p)
            if period == '4':
                return bars, '', '通达信日线'
            return agg(bars, PERIOD_DAYS[period]), '', '通达信(聚合)'
        if period in ('7', '0', '1', '2', '3', '12'):
            p = _tdx_path(code, 'lc1' if period == '7' else 'lc5', order)
            if not p:
                return None, None, '通达信离线没有 %s 的分钟数据（%s\\minline / fzline）' % (code, TDX_HOME)
            one = _read_tdx_min(p)
            if not one:
                return None, None, '通达信离线分钟文件为空：%s' % os.path.basename(p)
            if period == '7':
                return one, '', '通达信1分'
            return agg_minute(_read_tdx_min(p) if period == '0' else one, PERIOD_MIN[period]), '', '通达信(聚合)'
        return None, None, '通达信离线不支持该周期'
    except Exception as e:
        return None, None, '通达信离线取数失败：%s' % e


def _min_step(bars):
    """推断分钟源的步长（1 分还是 5 分）：取同一交易日内相邻K时间差的中位数。

    分钟K 的标签写的是「这根K的结束时刻」（1 分线 09:31、5 分线 09:35），
    所以算它在交易时段里的位置必须减去步长，否则 5 分线会被错切成
    [09:31–09:55][09:56–10:25]…… 这种整体偏移一格的桶。
    """
    gaps, prev = [], None
    for b in bars:
        try:
            t = int(b['d'][11:13]) * 60 + int(b['d'][14:16])
        except (ValueError, IndexError):
            continue
        day = b['d'][:10]
        if prev and prev[0] == day:
            g = t - prev[1]
            if 0 < g <= 60:
                gaps.append(g)
        prev = (day, t)
    if not gaps:
        return 1
    gaps.sort()
    return max(1, min(15, int(gaps[len(gaps) // 2])))


def agg_minute(bars, mins):
    """把 1/5 分钟聚合成 5/15/30/60 分钟（上午 9:30–11:30、下午 13:00–15:00）。

    两个口径都按交易所/通达信的标法来：
    · 分桶 —— 分钟K 的标签是「结束时刻」，起点 = 标签 − step；上午按 9:30 起算（夹到 0..119），
      下午按 13:00 起算（夹到 120..239）。这样 11:30 和 13:00 不会撞到同一个桶
      （旧代码两者 seq 都是 120，会把 11:30 和 13:00 并成一根），15:00 那根也不会
      单独多出一根退化柱。
    · 标签 —— 写成「桶的结束时刻」（30 分线是 10:00 / 10:30 / 11:00 / 11:30 /
      13:30 / 14:00 / 14:30 / 15:00），与通达信在线、东财一致；旧代码取桶内最后一根
      分钟K 的时刻，会写成 09:55 / 10:25 / …，与在线源按时间对不齐，merge_bars 拼不上。
    """
    step = _min_step(bars)
    out, cur, curkey = [], None, None
    for b in bars:
        try:
            hh, mm = int(b['d'][11:13]), int(b['d'][14:16])
        except (ValueError, IndexError):
            continue
        day, t = b['d'][:10], hh * 60 + mm
        if t <= 11 * 60 + 30:
            seq = max(0, min(119, t - step - (9 * 60 + 30)))
        else:
            seq = max(0, min(119, t - step - 13 * 60)) + 120
        key = (day, seq // mins)
        if cur is not None and key == curkey:
            cur['h'] = max(cur['h'], b['h'])
            cur['l'] = min(cur['l'], b['l'])
            cur['c'] = b['c']
            cur['v'] += b['v']
            cur['a'] = cur.get('a', 0.0) + (b.get('a') or 0.0)
        else:
            if cur is not None:
                out.append(cur)
            cur = {'d': b['d'], 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'],
                   'v': b['v'], 'a': b.get('a') or 0.0, '_k': key}
            curkey = key
    if cur is not None:
        out.append(cur)
    per = 120 // mins                      # 上午/下午各几个桶
    for it in out:
        day, bk = it.pop('_k')
        end = (570 + (bk + 1) * mins) if bk < per else (780 + (bk - per + 1) * mins)
        it['d'] = '%s %02d:%02d' % (day, end // 60, end % 60)
    return out


_FQ_CACHE = {}          # (sym, period, fq) -> (ts, bars, source)；腾讯对同一 URL 高频请求会回 501
_FQ_TTL = 45.0


def kline_tx_fq(code, market, period, fq):
    """腾讯复权序列：fq=1 前复权（qfq）/ fq=2 后复权（hfq）。

    东财 push2his 在本机网络经常被直接断连，而腾讯 fqkline 稳定给 qfqday/hfqday，
    所以复权以腾讯为主、东财只当日/周/月的备用。kind 由 period 决定。
    """
    if not _src_on('tx'):
        raise RuntimeError('腾讯行情数据源已停用')
    sym = ('sh' if str(market) in ('1', 'sh') else 'sz') + code
    kind = {'4': 'day', '5': 'week', '6': 'month', '10': 'day', '11': 'day'}[period]
    fqn = 'qfq' if int(fq) == 1 else 'hfq'
    # 腾讯对日线只给到约 800 根（传更大值反而被截到 641），周/月各 640/303 根；
    # 想要更长历史的复权序列得靠东财 fqt，它在本机网络常被断连，所以这里按上限取。
    ckey = (sym, period, int(fq))
    hit = _FQ_CACHE.get(ckey)
    if hit and (time.time() - hit[0]) < _FQ_TTL:
        return hit[1], '', hit[2]
    rows = []
    last_err = None
    # 腾讯短时间内重复请求同一地址会回 501（不是数据不存在），所以先按上限取，
    # 失败再退到 320 根重试一次；两次都失败才让上层去退别的源。
    for cnt in ((800 if kind == 'day' else 640), 320):
        # 老的 fqkline/get 现在会被腾讯判 501（同一 IP 高频请求直接拒），
        # newfqkline/get 仍可用，返回结构一致（qfqday/qfqweek/hfqday/hfqweek）。
        url = ('https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param='
               + sym + ',' + kind + ',,,' + str(cnt) + ',' + fqn)
        try:
            j = json.loads(http_get(url, referer='https://gu.qq.com/'))
            node = (j.get('data') or {}).get(sym) or {}
            rows = node.get(fqn + kind) or []
            if rows:
                break
        except Exception as e:
            last_err = e
            time.sleep(0.5)
    if not rows and last_err is not None:
        raise last_err
    out = []
    for r in rows:
        if len(r) < 6:
            continue
        out.append({'d': norm_day(r[0]), 'o': float(r[1]), 'c': float(r[2]),
                    'h': float(r[3]), 'l': float(r[4]), 'v': float(r[5])})
    out = repair_fq_tail(out, code, market, kind, fq)
    if int(fq) == 2 and out:
        try:
            raw = tx_raw_bars(code, market, kind, max(60, min(len(out), 800)))
        except Exception:
            raw = None
        if raw and not _tx_hfq_ok(out, raw):
            # 腾讯 hfq 在无除权区间本应是原始价的固定倍数；比值持续漂移说明序列异常，
            # 不把它当正常后复权返回，退回原始价并明确标降级。
            return raw, '', '腾讯财经' + FQ_DEGRADE_TXT
    return out, '', ('腾讯' + ('前复权' if fqn == 'qfq' else '后复权'))


def _tx_hfq_ok(bars, raw):
    """抽检腾讯后复权序列：等比后复权只在除权日跳变，普通交易日 hfq/raw 比值应稳定。"""
    rmap = {}
    for b in raw or []:
        if b.get('d'):
            rmap[b['d']] = b
    ratios = []
    for b in bars or []:
        r = rmap.get(b.get('d'))
        if r and (r.get('c') or 0) > 0 and (b.get('c') or 0) > 0:
            ratios.append(float(b['c']) / float(r['c']))
    if len(ratios) < 6:
        return True
    ratios = ratios[-60:]
    if not all(0.1 < x < 100 for x in ratios):
        return False
    changes = sum(1 for a, b in zip(ratios, ratios[1:]) if a and abs(b / a - 1) > 0.001)
    return changes <= max(3, int(len(ratios) * 0.25))


def tx_raw_bars(code, market, kind, cnt):
    """腾讯不复权序列（day/week/month），用于给复权序列的末根换算系数。"""
    if not _src_on('tx'):
        raise RuntimeError('腾讯行情数据源已停用')
    sym = ('sh' if str(market) in ('1', 'sh') else 'sz') + code
    # 不复权序列走另一个端点：fqkline 的 fq 留空会直接 501
    url = ('https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param='
           + sym + ',' + kind + ',,,' + str(cnt))
    j = json.loads(http_get(url, referer='https://gu.qq.com/'))
    node = (j.get('data') or {}).get(sym) or {}
    rows = node.get(kind) or []
    out = []
    for r in rows:
        if len(r) < 6:
            continue
        out.append({'d': norm_day(r[0]), 'o': float(r[1]), 'c': float(r[2]),
                    'h': float(r[3]), 'l': float(r[4]), 'v': float(r[5])})
    return out


def repair_fq_tail(bars, code, market, kind, fq):
    """修腾讯复权序列的末根。

    腾讯 fqkline 在 count>=640 时，最后一根（当周/当日那根）会混进原始价：
    例如 300750 周线后复权末根 open/high 是复权价(461.15/477.76)，
    但 low/close 是原始价(237.28/241.01) —— 画出来就是「最后一根突然砸到一半」。
    这里用「前一根的复权/原始比」当系数，把末根整体换重复权口径。
    """
    if len(bars) < 3:
        return bars
    last, prev = bars[-1], bars[-2]
    if not (prev['c'] > 0):
        return bars
    jump = last['c'] / prev['c']
    if 0.72 <= jump <= 1.38:
        return bars          # 正常波动，不动
    try:
        raw = tx_raw_bars(code, market, kind, 40)
    except Exception:
        return bars
    raw_last = None
    for b in reversed(raw):
        if b['d'] == last['d']:
            raw_last = b
            break
    if not raw_last or not (raw_last['c'] > 0):
        return bars
    # 前一根的原始收盘：用日期对齐，避免停牌错位
    raw_prev = None
    for b in reversed(raw):
        if b['d'] == prev['d']:
            raw_prev = b
            break
    if not raw_prev or not (raw_prev['c'] > 0):
        return bars
    k = prev['c'] / raw_prev['c']
    if not (0.1 < k < 100):
        return bars
    fixed = {'d': raw_last['d'], 'o': raw_last['o'] * k, 'h': raw_last['h'] * k,
             'l': raw_last['l'] * k, 'c': raw_last['c'] * k, 'v': raw_last['v']}
    out = bars[:-1] + [fixed]
    return out


def kline_local(code, period, fq=0):
    """本机行情库（E:\\chan-kline-app\\数据源）：日/周/月/季/年走「日k」，5/15/30/60 分由「分钟k」聚合。
    只读原始价；复权请求一律拒绝，由上层改走带复权序列的在线源。"""
    if fq not in (0, '0', None):
        return None, None, '本地行情库只有不复权数据（不支持复权）'
    if not _src_on('stockdb'):
        return None, None, '本地行情库数据源已停用'
    try:
        if period in ('4', '5', '6', '10', '11'):
            rows = _sd_rows('日k', code)
            if not rows:
                return None, None, '本地行情库取不到 %s 的日线（可能还没同步）' % code
            day, name = [], ''
            for r in rows:
                try:
                    day.append({'d': _sd_date(r['date'])[:10], 'o': float(r['open']), 'h': float(r['high']),
                                'l': float(r['low']), 'c': float(r['close']), 'v': float(r.get('volume') or 0)})
                    name = name or str(r.get('name') or '')
                except (KeyError, TypeError, ValueError):
                    continue
            if not day:
                return None, None, '本地行情库取不到 %s 的日线' % code
            day.sort(key=lambda b: b['d'])
            if period == '4':
                return day, name, '本地行情库'
            return agg(day, PERIOD_DAYS[period]), name, '本地行情库(聚合)'

        if period in PERIOD_MIN:
            mins = PERIOD_MIN[period]
            if mins == 1:
                return None, None, '本地行情库没有 1 分钟K，把数据源切到「自动」或「线上」'
            rows = _sd_rows('分钟k', code)
            if not rows:
                return None, None, '本地行情库取不到 %s 的分钟K（可能还没同步）' % code
            one, name = [], ''
            for r in rows:
                try:
                    one.append({'d': _sd_date(r['date']), 'o': float(r['open']), 'h': float(r['high']),
                                'l': float(r['low']), 'c': float(r['close']), 'v': float(r.get('volume') or 0)})
                    name = name or str(r.get('name') or '')
                except (KeyError, TypeError, ValueError):
                    continue
            one.sort(key=lambda b: b['d'])
            bars = agg_minute(one, mins)
            if bars:
                return bars, name, '本地行情库(分钟聚合)'
            return None, None, '本地行情库取不到 %s 的分钟K' % code
        return None, None, '本地行情库不支持该周期'
    except Exception as e:
        return None, None, '本地行情库取不到 %s 的数据（%s）' % (code, e)

def agg_months(bars, n):
    """把月线按 n 个月一组聚合（季=3、年=12）：开取首、收取末、高低取极值、量累加。

    复权的季/年线从月线聚比从日线聚可靠：日线只有 800 根，聚出来只剩 41 根季线、4 根年线。
    """
    if not bars:
        return []
    out = []
    for i in range(0, len(bars), n):
        part = bars[i:i + n]
        if not part:
            continue
        out.append({'d': part[0]['d'], 'o': part[0]['o'], 'c': part[-1]['c'],
                    'h': max(b['h'] for b in part), 'l': min(b['l'] for b in part),
                    'v': sum(b['v'] for b in part)})
    return out


def agg(bars, days):
    """把日线按自然周期聚合：7 天为 ISO 自然周，>=300 自然年，>=80 自然季，>=26 自然月，否则按固定天数分箱。

    季线原来漏了这一档：91 天满足 >=26 就走了「月」分支，4644 根日线聚出 231 根
    「季线」（其实是月线），用户截图里的 231 根就是这么来的。季必须单独判。
    """
    if not bars:
        return []
    if days == 7:                         # 周：ISO 周一到周日，跨年按 ISO 周所属年份
        key = lambda b: datetime.date.fromisoformat(b['d'][:10]).isocalendar()[:2]
    elif days >= 300:
        key = lambda b: b['d'][:4]
    elif days >= 80:                      # 季：1-3 / 4-6 / 7-9 / 10-12
        key = lambda b: b['d'][:4] + str((int(b['d'][5:7]) - 1) // 3)
    elif days >= 26:
        key = lambda b: b['d'][:7]
    else:
        key = None
    out = []
    if key is None:
        for i in range(0, len(bars), days):
            part = bars[i:i + days]
            out.append({'d': part[-1]['d'], 'o': part[0]['o'], 'h': max(x['h'] for x in part),
                        'l': min(x['l'] for x in part), 'c': part[-1]['c'],
                        'v': sum(x['v'] for x in part)})
        return out
    cur = None
    for b in bars:
        k = key(b)
        if cur and k == cur['k']:
            cur['h'] = max(cur['h'], b['h'])
            cur['l'] = min(cur['l'], b['l'])
            cur['c'] = b['c']
            cur['v'] += b['v']
            cur['d'] = b['d']
        else:
            if cur:
                out.append({kk: cur[kk] for kk in ('d', 'o', 'h', 'l', 'c', 'v')})
            cur = {'k': k, 'd': b['d'], 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'], 'v': b['v']}
    if cur:
        out.append({kk: cur[kk] for kk in ('d', 'o', 'h', 'l', 'c', 'v')})
    return out


_NAME_CACHE = {}
_TXNAME = {'fail': 0, 'ts': 0}   # 腾讯名字接口连续失败次数；超过 2 次暂停，60 秒后自动重试（板块指数 88xxxx 本来就没名字，别让它永久拖垮个股标题）

# 东财快照挂掉时最常见的其实是指数（个股还能从本机库/通达信拿到名字），
# 这里兜一张常用指数表，至少别让标题显示成「000001」。
INDEX_NAMES = {
    '000001': '上证指数', '000002': '上证A指', '000003': '上证B指', '000300': '沪深300',
    '000016': '上证50', '000905': '中证500', '000852': '中证1000', '000688': '科创50',
    '399001': '深证成指', '399002': '深证成指(旧)', '399006': '创业板指', '399005': '中小100',
    '399300': '沪深300(深)', '399905': '中证500(深)', '899050': '北证50',
}


def _tx_name(code, market):
    """腾讯快照只用来取名字：v_sh600519="1~贵州茅台~600519~…"（GBK）。
    东财 push2 在本机网络经常被断连，而名字不能让标题退成光秃秃的代码。"""
    if _TXNAME['fail'] >= 2:
        if time.time() - _TXNAME['ts'] < 60:
            return ''
        _TXNAME['fail'] = 0        # 冷却结束，再试一次；之前查板块指数连败拖垮所有个股名字的坑
    mk = str(market)
    pfx = 'sh' if mk in ('1', 'sh') else ('bj' if mk in ('116', 'bj') else 'sz')
    try:
        txt = http_get('https://qt.gtimg.cn/q=' + pfx + str(code), timeout=4,
                       referer='https://gu.qq.com/')
        seg = txt.split('~')
        name = seg[1].strip() if len(seg) > 2 else ''
        name = name.replace(' ', '')          # 腾讯把「五 粮 液」写成三个字带空格，标题里别留缝
        if name:
            _TXNAME['fail'] = 0
            return name
        _TXNAME['fail'] += 1; _TXNAME['ts'] = time.time()
    except Exception:
        _TXNAME['fail'] += 1; _TXNAME['ts'] = time.time()
    return ''


def lookup_name(code, market):
    """新浪/腾讯只给代码，名字单独问一次东财快照（带缓存）；东财不通再问腾讯。"""
    key = (code, str(market))
    if key in _NAME_CACHE:
        return _NAME_CACHE[key]
    name = ''
    try:
        j = json.loads(http_get('https://push2.eastmoney.com/api/qt/stock/get?secid=' + secid(code, market)
                                + '&fields=f57,f58'))
        name = str(((j.get('data') or {}).get('f58')) or '')
    except Exception:
        name = ''
    if not name and (str(market) == '1' and str(code).startswith('000')
                     or str(code).startswith(('399', '899', '880', '881'))):
        name = INDEX_NAMES.get(str(code)[-6:], '')
    if not name:
        name = _tx_name(code, market)      # 东财断了还有腾讯兜底
    if name:                       # 空的不要缓存：开机后第一次请求常因网络未就绪失败，
        _NAME_CACHE[key] = name    # 缓存了空值会让这个名字永远缺
    return name

def kline_online(code, market, period, fq=0):
    """所有「线上」取数集中在这里：日后加源只要改这一处。
    fq 只对日/周/月/季/年有意义，分钟线没有复权序列，一律按不复权返回。
    复权优先腾讯（东财在本机网络常被断连），拿不到再退不复权并在来源里标出来。"""
    if period in PERIOD_MIN:
        minutes = PERIOD_MIN[period]
        if minutes == 1:
            try:
                return kline_tx(code, market, 1)
            except Exception as e:
                return [], '', '腾讯1分钟取不到：%s' % e
        try:                              # 新浪 → 腾讯，顺序同上
            return kline_sina(code, market, minutes)
        except Exception:
            pass
        try:
            return kline_tx(code, market, minutes)
        except Exception as e:
            return [], '', '新浪/腾讯分钟线都取不到：%s' % e
    if period in ('4', '5', '6'):
        # 顺序按用户口径：东财 → 新浪 → 腾讯（复权时腾讯能给出真复权序列，
        # 新浪没有复权接口，所以它排在腾讯之前、取到后标明「不复权」）。
        if fq:
            try:
                bars, name, source = kline_em(code, market, period, fq)
            except Exception:
                bars, name, source = [], '', ''
            if not bars:
                try:
                    bars, name, source = kline_tx_fq(code, market, period, fq)
                except Exception:
                    bars, name, source = [], '', ''
            if bars:
                return bars, name, source
        try:
            bars, name, source = kline_em(code, market, period, fq)
        except Exception:
            bars, name, source = [], '', ''
        if not bars and fq:                # 复权取不到时退成不复权，并在来源里写明，别冒充
            try:
                bars, name, source = kline_em(code, market, period, 0)
                if bars:
                    source = (source or '') + '(不复权)'
            except Exception:
                bars, name, source = [], '', ''
        if not bars:                      # 东财整段拒连时退新浪（scale 240/1200/7200）
            sc = {'4': 240, '5': 1200, '6': 7200}[period]
            try:
                bars, name, source = kline_sina_daily(code, market, sc)
            except Exception:
                bars, name, source = [], '', ''
            if bars and fq:
                source = (source or '') + '(不复权)'
        if not bars:                      # 新浪也不通，腾讯不复权日/周/月兜底
            try:
                kind = {'4': 'day', '5': 'week', '6': 'month'}[period]
                bars = tx_raw_bars(code, market, kind, 800)
                if bars:
                    name, source = '', '腾讯财经'
                    if fq:
                        source += '(不复权)'
            except Exception:
                bars, name, source = [], '', ''
        return bars, name, source
    if period in ('10', '11'):
        if fq:
            m1, src1 = [], ''
            try:
                m1, _, src1 = kline_em(code, market, '6', fq)
            except Exception:
                pass
            if not m1:
                try:
                    m1, _, src1 = kline_tx_fq(code, market, '6', fq)
                except Exception:
                    pass
            if m1:
                return agg_months(m1, 3 if period == '10' else 12), '', src1 + '(月线聚合)'
        try:
            bars, name, source = kline_em(code, market, '6', fq)
        except Exception:
            bars, name, source = [], '', ''
        if not bars:                     # 东财月度取不到时用新浪日线自己聚合
            try:
                bars, name, source = kline_sina_daily(code, market, 240)
            except Exception:
                bars, name, source = [], '', ''
            if not bars:                 # 新浪也不通，腾讯月线兜底（不复权）
                try:
                    mb = tx_raw_bars(code, market, 'month', 300)
                    if mb:
                        bars, name, source = mb, '', '腾讯财经(不复权)'
                except Exception:
                    pass
            return agg(bars or [], 91 if period == '10' else 365), name, (source or '新浪财经') + '(日线聚合)'
        return agg(bars or [], 91 if period == '10' else 365), name, source + '(月线聚合)'
    return None, None, '不支持的周期：%s' % period


def _bar_key(b):
    d = str(b.get('d') or '')
    return d[:16] if len(d) > 10 else d[:10]


def merge_bars(local, online):
    """本机历史 + 线上近期拼成一条序列。

    两边的复权口径不同（本机不复权、线上前复权），直接拼会在接缝处留一个假跳空，
    所以先用重叠那一天的收盘价比出一个系数 k，把更早的本机 bar 整体按 k 缩放。
    找不到重叠（或比例离谱＝其实不是同一个标的）就退回线上，不硬拼。
    """
    if not online:
        return local, 'local-only'
    if not local:
        return online, 'online-only'
    okey = {}
    for b in online:
        okey[_bar_key(b)] = b
    k, seam = None, None
    for b in reversed(local):
        o = okey.get(_bar_key(b))
        if o and o.get('c') and b.get('c'):
            k, seam = float(o['c']) / float(b['c']), _bar_key(b)
            break
    if k is None or not (0.2 < k < 5):
        return online, 'no-overlap'
    first = _bar_key(online[0])
    out = []
    for b in local:
        if _bar_key(b) >= first:
            break
        if abs(k - 1) < 1e-9:
            out.append(b)
        else:
            out.append({'d': b['d'], 'o': b['o'] * k, 'h': b['h'] * k,
                        'l': b['l'] * k, 'c': b['c'] * k, 'v': b.get('v') or 0})
    out.extend(online)
    return out, 'merged@%s×%.4f' % (seam, k)


# ---------------- 通达信在线（pytdxdata） ----------------
# 直连通达信行情服务器（TCP 7709），不吃 HTTP 限流、没有 key、历史最深。
# 云端部署连不到这些服务器，所以只在本机服务里开。
try:
    import pytdxdata as _ptd
except Exception as _e:      # 没装就退回「仅本地/在线」
    _ptd = None
    _PTD_ERR = str(_e)

_TDXON = {'loop': None, 'client': None, 'thread': None, 'lock': threading.Lock(),
          'name': {}, 'err': '', 'stockBad': 0.0}   # 个股通道报错后冷却 60s，避免每次白等十几秒

_TDXON_PERIOD = {'7': ('MIN_1', 1), '0': ('MIN_5', 1), '1': ('MIN_15', 1),
                 '2': ('MIN_30', 1), '3': ('MIN_60', 1),
                 '4': ('DAY', 0), '5': ('WEEK', 0), '6': ('MONTH', 0)}


def tdxon_avail():
    return _ptd is not None


def _tdxon_ensure():
    """惰性建连：后台事件循环 + 一个 TdxData 实例，跨请求复用。"""
    if _ptd is None:
        raise RuntimeError('未安装 pytdxdata，跑 pip install pytdxdata 后才可用')
    with _TDXON['lock']:
        if _TDXON['client'] is not None:
            return _TDXON['client']
        loop = asyncio.new_event_loop()
        th = threading.Thread(target=loop.run_forever, daemon=True, name='tdxon-loop')
        th.start()
        cli = _ptd.TdxData(timeout=6.0)
        try:
            fut = asyncio.run_coroutine_threadsafe(cli.start(), loop)
            fut.result(timeout=40)
        except Exception:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
            raise
        _TDXON.update(loop=loop, client=cli, thread=th, err='')
        return cli


def _tdxon_call(fn, timeout=30):
    cli = _tdxon_ensure()
    fut = asyncio.run_coroutine_threadsafe(fn(cli), _TDXON['loop'])
    return fut.result(timeout=timeout)


def tdxon_symbol(code, market):
    c = str(code or '').strip()
    # 带冒号的扩展市场代码（期货主连 shf:RBL8、国际指数 intl_index:A_IXIC）原样小写透传
    if ':' in c:
        return c.lower()
    if re.match(r'^(sh|sz|bj)', c, re.I):
        return c.lower()
    # 通达信板块指数 880xxx / 881xxx 挂在沪市，页面按 market=0（深市）传过来会取不到
    if re.match(r'^88\d{4}$', c):
        return 'sh' + c
    # 北交所：页面把 4/8 开头的代码当深市（market=0）传过来，直接拼 sz 会取不到。
    # 通达信只认 bj 前缀，且 2024 代码改革后只有 920xxx 还有数据（43/83/87 旧码已迁移，返回空）。
    if re.match(r'^(43|83|87|92)\d{4}$', c):
        return 'bj' + c
    return ('sh' if str(market) == '1' else 'sz') + c


# ---------------- 名录目录（板块 / 期货 / 外围指数） ----------------
# 页面「行情列表」的分类不再写死：启动后向本机要一次这份目录，谁有数据就以它为准。
# 全部来自通达信在线（TCP 7709），缓存 6 小时——板块概念有四百多个，每次打开都重拉太慢。
_CAT = {'t': 0.0, 'data': None}
_CAT_TTL = 6 * 3600
_CAT_NAMES = {}     # 代码 → 中文名（板块 / 期货主连 / 国际指数），K线返回时用它补名称
# 交易所 → (符号前缀, 中文名)；主连代码 = 品种码 + L8（通达信的约定：L7 次连 / L8 主连 / L9 加权）
_FUT_EXCH = [(30, 'shf', '上期所'), (29, 'dl', '大商所'), (28, 'zz', '郑商所'),
             (47, 'cffex', '中金所'), (66, 'gz', '广期所')]


def _cat_boards():
    """板块指数：行业 / 概念 / 地区。通达信 880xxx、881xxx 都在沪市。"""
    out, seen = [], set()
    for bt, gname in ((0, '行业板块'), (3, '概念板块'), (5, '地区板块')):
        try:
            rows = _tdxon_call(lambda c, _bt=bt: c.get_board_list(_bt), timeout=40) or []
        except Exception:
            continue
        for b in rows:
            code = str(getattr(b, 'code', '') or '')
            name = str(getattr(b, 'name', '') or '')
            if not re.match(r'^88\d{4}$', code) or code in seen:
                continue
            seen.add(code)
            out.append({'code': code, 'name': name, 'g': gname, 'src': 'tonline'})
    return out


def _cat_futures():
    """国内期货主连：从各交易所的合约名录里挑出 L8（主连）这一档。"""
    out, seen = [], set()
    for mk, pfx, gname in _FUT_EXCH:
        rows = []
        # 一次拉三千条名录偶发返回空，重试一次即可；广期所尤其容易掉
        for _try in range(2):
            try:
                rows = _tdxon_call(lambda c, _m=mk: c.get_goods_list(_m, 0, 3000), timeout=45) or []
            except Exception:
                rows = []
            if rows:
                break
        for g in rows:
            code = str(getattr(g, 'code', '') or '')
            name = str(getattr(g, 'name', '') or '')
            if not code.endswith('L8') or code in seen:
                continue
            seen.add(code)
            nm = re.sub(r'主连$', '', name) or code
            out.append({'code': '%s:%s' % (pfx, code), 'name': nm, 'g': gname, 'src': 'tonline'})
    return out


def _cat_global():
    """外围指数：通达信国际指数，只保留真能取到 K 线的（批量探一次，空的就是没数据）。"""
    rows = []
    # 这条要放在板块/期货之前跑：跟在几次大名录请求之后，通达信服务器偶尔会返回空列表，
    # 重试一次基本就回来了。
    for _try in range(2):
        try:
            rows = _tdxon_call(lambda c: c.get_security_list(12, count=200), timeout=50) or []
        except Exception:
            rows = []
        if rows:
            break
    cand = []
    for s in rows:
        code = str(getattr(s, 'code', '') or '')
        name = str(getattr(s, 'name', '') or '')
        if not code or not name:
            continue
        cand.append({'code': 'intl_index:' + code, 'name': name, 'g': '全球指数', 'src': 'tonline'})
    if not cand:
        return []
    ok = set()
    syms = [x['code'] for x in cand]
    # 分块探：一次问六十多个国际指数，通达信会把一部分直接丢掉，分成小批 + 重试才稳定
    for i in range(0, len(syms), 16):
        chunk = syms[i:i + 16]
        got = []
        for _try in range(2):
            try:
                got = _tdxon_call(lambda c, _s=chunk: c.get_bars(_s, _ptd.KlinePeriod.DAY, count=2,
                                                                concurrency=6), timeout=60) or []
            except Exception:
                got = []
            if got:
                break
        for b in got:
            sym = str(getattr(b, 'symbol', '') or '')
            if sym:
                ok.add(sym.split(':')[-1])
    if not ok:                       # 全部探测失败：别把清单清空，交给取数时报错
        return cand
    return [x for x in cand if x['code'].split(':', 1)[1] in ok]


def _catalog():
    now = time.time()
    if _CAT['data'] and now - _CAT['t'] < _CAT_TTL:
        return _CAT['data']
    if not tdxon_avail():
        return {'ok': False, 'why': '未安装 pytdxdata，板块 / 期货 / 外围名录需要它', 'boards': [], 'futures': [], 'global': []}
    boards = _cat_boards()
    futures = _cat_futures()
    glob = []
    # 外围指数放在最后但独立兜底：它要顺带探一遍 K 线，最容易被前面的大请求拖累
    try:
        glob = _cat_global()
    except Exception:
        glob = []
    data = {'ok': True, 'ts': int(now), 'boards': boards, 'futures': futures, 'global': glob}
    for lst in (boards, futures, glob):
        for it in lst:
            c = str(it.get('code') or '')
            if c and it.get('name'):
                _CAT_NAMES[c] = it['name']
                _CAT_NAMES[c.upper()] = it['name']
    # 一条都没拉到就别缓存，下次再试（服务器临时连不上属于常态）
    if boards or futures or glob:
        _CAT.update(t=now, data=data)
    return data


def _tdxon_bar(b, minute):
    if minute:
        d = '%04d-%02d-%02d %02d:%02d' % (b.year, b.month, b.day, b.hour, b.minute)
    else:
        d = '%04d-%02d-%02d' % (b.year, b.month, b.day)
    return {'d': d, 'o': round(float(b.open), 3), 'h': round(float(b.high), 3),
            'l': round(float(b.low), 3), 'c': round(float(b.close), 3),
            'v': float(b.vol or 0), 'a': float(b.amount or 0)}


def kline_tdxon(code, market, period, fq=0, count=None):
    """通达信在线 K 线。复权口径：
    - 后复权直接用它的 HFQ（按上市首日缩放）；
    - 前复权用「HFQ × 最新原始价 / 最新 HFQ 价」自己算比例，避免它自带的 QFQ 出负数
      （600519 的 QFQ 在 2001 年会给 -313，那是「减分红」法，不能用）。
    """
    if not _src_on('tonline'):
        raise RuntimeError('通达信在线数据源已停用')
    if _ptd is None:
        raise RuntimeError('未安装 pytdxdata')
    sym = tdxon_symbol(code, market)
    # 指数无除权除息，HFQ 值就是原始价。pytdxdata 把「不复权」路由到 standard 通道，
    # 该通道会整体故障（空响应/拒绝连接）；指数改走 mac 通道（adjust=HFQ）才取得到。
    is_index = bool(re.match(r'^(sh(000|880|881|999)|sz399)\d{3}$', sym, re.I))
    if not is_index and time.time() < _TDXON.get('stockBad', 0.0):
        return [], '通达信在线暂不可用（冷却中）'
    # 默认给足历史：日线 4000 根（≈16 年）、周 2000、月 1000；页面不传 count 时用这套。
    # 通达信按 200 根/页翻页，4000 根约 2~3 秒，只在手动选「通达信在线」时发生。
    _def_n = {'4': 4000, '5': 2000, '6': 1000}.get(str(period), 1600)
    n = max(60, min(int(count or _def_n), 8000))
    if str(period) in ('10', '11'):     # 季 / 年：先取月线再自己聚合，通达信的季年线口径不稳
        # 月线最多 1200 根（≈100 年），再按 3 / 12 个月聚成季 / 年
        raw = _tdxon_call(lambda c: c.get_bars(sym, _ptd.KlinePeriod.MONTH, count=1200,
                                              adjust=(_ptd.Adjust.HFQ if is_index else None)))
        bars = [_tdxon_bar(b, False) for b in raw]
        bars = agg_months(bars, 3 if str(period) == '10' else 12)
        if not bars:
            return [], '通达信在线没有 %s 的月线，聚不出%s' % (code, '季线' if str(period) == '10' else '年线')
        if fq:
            # 季/年线只取月线原始价聚合，没有做复权，明确标降级
            return bars, '通达信在线' + FQ_DEGRADE_TXT
        return bars, '通达信在线(不复权)'
    what = _TDXON_PERIOD.get(str(period))
    if not what:
        raise RuntimeError('通达信在线不支持该周期')
    pname, is_min = what
    kp = getattr(_ptd.KlinePeriod, pname)
    if is_index:
        # 指数走 mac 通道取 HFQ（=原始价），不需要第二份复权序列
        raw = _tdxon_call(lambda c: c.get_bars(sym, kp, count=n, adjust=_ptd.Adjust.HFQ))
        adj = None
    elif fq:
        raw = _tdxon_call(lambda c: c.get_bars(sym, kp, count=n))
        adj = _tdxon_call(lambda c: c.get_bars(sym, kp, count=n,
                                              adjust=(_ptd.Adjust.HFQ if fq == 2 else _ptd.Adjust.HFQ)))
    else:
        raw = _tdxon_call(lambda c: c.get_bars(sym, kp, count=n))
        adj = None
    bars = [_tdxon_bar(b, is_min) for b in raw]
    if not bars:
        return [], '通达信在线没有 %s 的 %s 线' % (code, period)
    if fq and not is_index:
        hb = [_tdxon_bar(b, is_min) for b in (adj or [])]
        if len(hb) != len(bars):
            # 复权序列长度对不上就不硬拼，如实退不复权
            return bars, '通达信在线' + FQ_DEGRADE_TXT
        # 指数没有除权除息，通达信给的复权序列与原始价一模一样；这种情况如实标「不复权」，
        # 别让标题写着「前复权」而价格其实一分没动
        if all(abs(hb[i]['c'] - bars[i]['c']) < 1e-6
               for i in (0, len(bars) // 2, len(bars) - 1)):
            return bars, '通达信在线' + FQ_DEGRADE_TXT
        if fq == 2:
            for i, b in enumerate(hb):
                b['d'] = bars[i]['d']; b['v'] = bars[i]['v']; b['a'] = bars[i]['a']
            return hb, '通达信在线·后复权'
        k = (bars[-1]['c'] / hb[-1]['c']) if hb[-1]['c'] else 0
        if not k or not (0.01 < k < 1000) or not _fq_ratio_guard(bars, hb):
            # 前复权靠末根 raw/HFQ 定点缩放；末根异常或比例跳变超阈值时宁可不复权
            return bars, '通达信在线' + FQ_DEGRADE_TXT
        out = []
        for i, b in enumerate(hb):
            out.append({'d': bars[i]['d'],
                        'o': round(b['o'] * k, 3), 'h': round(b['h'] * k, 3),
                        'l': round(b['l'] * k, 3), 'c': round(b['c'] * k, 3),
                        'v': bars[i]['v'], 'a': bars[i]['a']})
        return out, '通达信在线·前复权'
    if fq and is_index:
        return bars, '通达信在线' + FQ_DEGRADE_TXT
    return bars, '通达信在线'


def tdxon_quote(code, market):
    sym = tdxon_symbol(code, market)
    rows = _tdxon_call(lambda c: c.get_quotes([sym]))
    if not rows:
        return None
    q = rows[0]
    # 页面读的是 bids / asks（复数）且每档 {p, v}，v 用「股」；这里两套键都给，省得再对一遍口径
    bid = [{'p': round(float(p), 3), 'v': int(round(float(v or 0) * 100))} for p, v in (q.bid or [])]
    ask = [{'p': round(float(p), 3), 'v': int(round(float(v or 0) * 100))} for p, v in (q.ask or [])]
    return {'code': str(code), 'name': getattr(q, 'name', '') or '',
            'last': round(float(q.price or 0), 3), 'preClose': round(float(q.pre_close or 0), 3),
            'open': round(float(q.open or 0), 3), 'high': round(float(q.high or 0), 3),
            'low': round(float(q.low or 0), 3),
            'vol': float(q.vol or 0), 'amount': float(q.amount or 0),
            'bid': bid, 'ask': ask, 'bids': bid, 'asks': ask,
            'time': getattr(q, 'server_time', ''), 'source': '通达信在线'}


def _tail_count(period):
    """auto 拼尾巴只用到最近 2 个交易日：日/周/月 200 根（通达信 1 页），分钟 600 根。
    不传这个，日线会按默认 4000 根翻 20 页，冷启动第一次要 2~3 秒。"""
    p = str(period)
    if p == '4':
        return 10
    if p in ('5', '6', '10', '11'):
        return 12
    return 1400


def _latest_done_trade_day():
    """最近一个应当已有收盘K线的交易日（按工作日估算；15:05 前算上一工作日）。"""
    now = datetime.datetime.now()
    d = now.date()
    if now.hour < 15 or (now.hour == 15 and now.minute < 5):
        d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d.isoformat()


def kline_online_pref(code, market, period, fq=0, count=None):
    """「在线源」这一路：指数优先通达信在线，个股走东财/新浪/腾讯；取不到再互相兜底。
    通达信在线放最前是因为它走 TCP 7709、不吃 HTTP 限流且自带复权；个股标准通道已知
    整体故障会白等十几秒，所以个股直接走 HTTP 在线源，需要强制通达信在线时用 dsrc=tonline。
    """
    if _src_on('tonline') and tdxon_avail() and re.match(r'^\d{6}$', str(code or '')):
        # 个股不走通达信标准通道（该通道已知整体故障，一次失败白等十几秒），
        # 指数通道正常仍优先走它；需要强制走通达信在线时用 dsrc=tonline。
        sym0 = tdxon_symbol(code, market)
        is_idx0 = bool(re.match(r'^(sh(000|880|881|999)|sz399)\d{3}$', sym0, re.I))
        if not is_idx0:
            return kline_online(code, market, period, fq)
        try:
            # 分钟线多要一点：通达信本身给得动（4000 根 ≈ 0.3 秒），
            # 比它默认的 1600 根更接近原来新浪的 5011 根，缠论结构才够用
            # count 由调用方决定：auto 只需要「最近 2 天」来拼尾巴，给 4000 根日线
            # 会让通达信翻 20 页（首次冷启动 2~3 秒）；给 200 根只翻 1 页。
            cnt = count if count else (4000 if str(period) in PERIOD_MIN else None)
            bars, src = kline_tdxon(code, market, period, fq, count=cnt)
            if bars:
                return bars, '', src
        except Exception as e:
            _TDXON['err'] = str(e)
            if not is_idx0:
                _TDXON['stockBad'] = time.time() + 60
    return kline_online(code, market, period, fq)


# ---------------- K 线结果短缓存 ----------------
# 一次切标的会同时打：当前周期 + 后台 10 个周期 + 每 20 秒的实时刷新。
# 同一条 (code,period,dsrc,fq,src) 在几秒内经常被请求 2~5 次，每次都重新走
# 通达信/新浪往返。缓存 8 秒对盯盘没有影响（实时价另有 /api/quote），
# 但能把重复往返全省掉；文件型数据源本来就有自己的 mtime 缓存，这里只兜上层。
_KCACHE = {}
_KCACHE_TTL = float(os.environ.get('KLINE_CACHE_TTL', '15') or 15)
_KCACHE_MAX = 240
_KCACHE_LOCK = threading.RLock()
_KCACHE_FLIGHT = {}


def _kcache_key(code, market, period, dsrc, fq, src):
    return (str(code), str(market), str(period), str(dsrc), int(fq or 0), str(src or ''))


def _kcache_get(k):
    with _KCACHE_LOCK:
        hit = _KCACHE.get(k)
        if hit and (time.time() - hit[0]) < _KCACHE_TTL:
            return hit[1]
        if hit:
            _KCACHE.pop(k, None)
    return None


def _kcache_put(k, v):
    with _KCACHE_LOCK:
        if len(_KCACHE) >= _KCACHE_MAX:
            for kk in sorted(_KCACHE, key=lambda x: _KCACHE[x][0])[:60]:
                _KCACHE.pop(kk, None)
        _KCACHE[k] = (time.time(), v)


def _get_kline_raw(code, market, period, dsrc, fq=0):
    if period == 'fs':
        return None, None, '分时请走 /api/trends'
    # 120 分：没有现成的数据源（通达信在线/东财/腾讯都只到 60 分），
    # 统一先取 60 分再两两合并，A 股一天正好两根（11:30 / 15:00）。
    if period == '12':
        bars, name, source = get_kline(code, market, '3', dsrc, fq)
        if bars:
            return agg_minute(bars, 120), name, (source or '') + '(120分聚合)'
        return bars, name, source
    # 导入的本地 CSV 品种只有这一份数据：任何入口（实时刷新 / 周期预加载 / 用户切数据源）
    # 都直接走它，否则缺失 src=csv 时会被当成 A 股走一遍本地+在线，慢且失败。
    if str(code) in CSV_KLINES:
        bars, name, source = kline_csv(code, period)
        return bars, name, source
    # 免费扩展数据源适配器（baostock / akshare）：显式选择时只走对应适配器，不静默换源
    if str(dsrc).lower() in ('baostock', 'akshare'):
        try:
            bars, source = _ds_adapters().fetch(str(dsrc).lower(), code, market, period, fq)
        except Exception as e:
            return None, None, str(e)[:300]
        if not bars:
            return None, None, (source or '')[:300] or '取不到数据'
        name = lookup_name(code, market) or str(code)
        return bars, name, source
    # 通达信独有的标的直接走在线：板块指数 880xxx / 881xxx、期货主连 shf:RBL8、
    # 国际指数 intl_index:A_IXIC。这些代码本机库和免费在线源都没有，走 auto 链只会白跑一遍。
    if _src_on('tonline') and tdxon_avail() and (':' in str(code) or re.match(r'^88\d{4}$', str(code))):
        try:
            bars, src = kline_tdxon(code, market, period, fq)
        except Exception as e:
            return None, None, '通达信在线取数失败：%s' % e
        nm = _CAT_NAMES.get(str(code)) or _CAT_NAMES.get(str(code).upper()) or ''
        return bars, (nm or str(code)), src
    # 000xxx 在沪市是指数、在深市是个股（000001 平安银行 vs 上证指数）。stockdb 的键只有代码、
    # 没有市场，所以沪市 000xxx 一律不查 stockdb，否则上证指数会被当成平安银行。
    skip_stockdb = str(market) == '1' and str(code).startswith('000')
    local_err = None
    dsrc_req = dsrc
    if fq and dsrc != 'tonline':
        # 复权序列只有线上东财 / 腾讯 / 通达信在线给（本机库、通达信离线都是原始成交价），
        # 所以请求复权时跳过本机优先链（含 auto）；拿不到再退不复权并标注。
        dsrc = 'online'
    if dsrc == 'tonline':
        if not _src_on('tonline'):
            return None, None, '通达信在线数据源已停用'
        bars, src = kline_tdxon(code, market, period, fq)
        nm = lookup_name(code, market) or ('%s' % code)
        if fq and bars and not ('前复权' in (src or '') or '后复权' in (src or '')):
            src = _fq_degrade_src(src)
        return bars, nm, src
    if dsrc == 'merge':
        # 本机库给历史纵深（日线可回到上市日），线上给最新一段（含当日、前复权）。
        lb, lname, _lsrc = (kline_tdx(code, period, market) if skip_stockdb else kline_local(code, period))
        ob, oname, osrc = kline_online(code, market, period, fq)
        bars, how = merge_bars(lb or [], ob or [])
        if not bars:
            return None, None, '本机库与线上都取不到 %s 的 %s 线' % (code, period)
        name = oname or lname or ''
        if not name or name == code:
            name = lookup_name(code, market) or name or code
        tag = {'merged@': '本机历史+在线', 'local-only': '本机行情库',
               'online-only': '在线', 'no-overlap': '在线（与本机库无重叠，未拼接）'}
        label = tag.get(how.split('@')[0], '本机历史+在线')
        extra = ('（本机 %d＋在线 %d，对齐 %s）' % (len(lb or []), len(ob or []), how.split('@')[1])
                 if how.startswith('merged@') else '')
        return bars, name, label + extra
    if dsrc == 'tdx':
        if not _src_on('tdx'):
            return None, None, '通达信离线数据源已停用'
        bars, name, source = kline_tdx(code, period, market)
        if bars:
            if not name or name == code:
                name = lookup_name(code, market) or code
            return bars, name, source
        local_err = source
    if dsrc == 'local':
        if not _src_on('stockdb'):
            return None, None, '本地行情库数据源已停用'
        if skip_stockdb:
            return None, None, '本机库不存沪市 000xxx（指数），这一张请用「通达信离线」或「自动」'
        bars, name, source = kline_local(code, period)
        if bars:
            if not name or name == code:
                name = lookup_name(code, market) or code
            return bars, name, source
        local_err = source
    elif dsrc == 'auto':
        # 2026-11-25 口径：历史（两天前）优先通达信离线 → stockdb；
        # 最近 2 个交易日一律换在线源，顺序「通达信在线 → 东财 → 新浪 → 腾讯」。
        # 在线整段取不到时退回旧逻辑（本地 + 落后才补尾），宁可旧不要空。
        for fn in ((kline_tdx,) if skip_stockdb else (kline_tdx, kline_local)):
            bars, name, source = fn(code, period, market)
            if bars:
                if not name or name == code:
                    name = lookup_name(code, market) or code
                if period in ('10', '11'):
                    # 季/年线不切片：通达信在线的标签是季末/财年末（09-30），
                    # 本地按自然季/年聚合成 12-31，同一根价格也不同（实测差 0.3 元），
                    # 按日期切会把整段历史乘上一个假比例（实测 ×0.8252）。
                    # 本地最后一根本来就随日线推进到最新，不需要在线替换。
                    return bars, name, source
                _lastd = str((bars[-1] or {}).get('d') or '')[:10]
                if period in ('4', '5', '6') and _lastd and _lastd >= _latest_done_trade_day():
                    return bars, name, source
                ob, oname, osrc = [], '', ''
                try:
                    ob, oname, osrc = kline_online_pref(code, market, period, fq, count=_tail_count(period))
                except Exception as e:
                    local_err = local_err or ('在线取数失败：%s' % e)
                if ob:
                    merged, how = _splice_recent_online(bars, ob, period)
                    if merged and (str(how).startswith('spliced@') or how == 'online-only'):
                        return merged, name, '%s + %s(%s, %s)' % (source, _online_tail_label(period), osrc, how)
                # 在线全挂：保留旧兜底，至少别把本地数据弄丢
                bars, source = _with_online_tail(bars, source, code, market, period, fq)
                return bars, name, source
            local_err = local_err or source
    if period == 'fs':
        return None, None, '分时请走 /api/trends'
    # 线上取数统一走 kline_online_pref：先试通达信在线（TCP 7709，历史深、自带复权），
    # 取不到再走 kline_online（内含腾讯 → 东财 → 新浪的退让逻辑）
    if period not in PERIOD_MIN and period not in ('4', '5', '6', '10', '11'):
        return None, None, '不支持的周期：%s' % period
    try:
        bars, name, source = kline_online_pref(code, market, period, fq)
    except Exception as e:
        return None, None, '在线源取数失败：%s' % e
    if not bars:
        return None, None, local_err or ('取不到 %s 的 %s 线' % (code, period))
    if not name or name == code:
        name = lookup_name(code, market) or code
    if fq and not ('前复权' in (source or '') or '后复权' in (source or '')):
        # 指数没有复权序列（腾讯/东财都不给），线上取到的仍是原始价；
        # 这时按原模式重走一遍，换来更长的历史与本机库口径，别为了「复权」缩成 800 根，
        # 并在来源里明确标出降级，不冒充复权成功。
        bars, name, source = get_kline(code, market, period, dsrc_req, 0)
        return bars, name, (source or '') + '(复权不可用，降级不复权)'
    return bars, name, source


def get_kline(code, market, period, dsrc, fq=0):
    """同参数的并发请求只取一次；成功结果复用 _KCACHE，失败不缓存。"""
    if period == 'fs':
        return _get_kline_raw(code, market, period, dsrc, fq)
    key = _kcache_key(code, market, period, dsrc, fq, '')
    hit = _kcache_get(key)
    if hit is not None:
        return hit
    with _KCACHE_LOCK:
        flight = _KCACHE_FLIGHT.get(key)
        owner = flight is None
        if owner:
            flight = [threading.Event(), None]
            _KCACHE_FLIGHT[key] = flight
    if not owner:
        flight[0].wait()
        if flight[1] is not None:
            return flight[1]
    try:
        result = _get_kline_raw(code, market, period, dsrc, fq)
        if owner:
            flight[1] = result
            if result and result[0]:
                _kcache_put(key, result)
        return result
    finally:
        if owner:
            with _KCACHE_LOCK:
                _KCACHE_FLIGHT.pop(key, None)
            flight[0].set()


# ---------------- 历史 K 线按区间拉取 ----------------
_HIST_CACHE = {}
_HIST_CACHE_TTL = 60.0
_HIST_LOCK = threading.Lock()
_HIST_MAX_BARS = 80000
_HIST_TDX_TIMEOUT = float(os.environ.get('KLINE_HIST_TDX_TIMEOUT', '45') or 45)
HIST_PERIOD_NAME = {'7': '1分', '0': '5分', '1': '15分', '2': '30分', '3': '60分',
                    '12': '120分', '4': '日', '5': '周', '6': '月', '10': '季', '11': '年'}


def _hist_parse_time(s, is_end=False):
    raw = str(s or '').strip().replace('/', '-').replace('T', ' ')
    if not raw:
        return None, '缺少时间'
    m = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$', raw)
    if not m:
        return None, '时间格式应为 YYYY-MM-DD HH:mm'
    try:
        Y, Mo, D = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4)) if m.group(4) is not None else (23 if is_end else 0)
        mi = int(m.group(5)) if m.group(5) is not None else (59 if is_end else 0)
        dt = datetime.datetime(Y, Mo, D, hh, mi, 0)
    except Exception:
        return None, '日期或时间不存在'
    return dt, ''


def _hist_bar_dt(s):
    raw = str(s or '').strip().replace('T', ' ')
    if len(raw) >= 16:
        try:
            return datetime.datetime.strptime(raw[:16], '%Y-%m-%d %H:%M'), False
        except Exception:
            return None, False
    if len(raw) >= 10:
        try:
            return datetime.datetime.strptime(raw[:10], '%Y-%m-%d'), True
        except Exception:
            return None, True
    return None, True


def _hist_in_range(d, sdt, edt):
    t, day_only = _hist_bar_dt(d)
    if t is None:
        return False
    if day_only:
        return sdt.date() <= t.date() <= edt.date()
    return sdt <= t <= edt


def _pick_bar_le(d, edt):
    t, day_only = _hist_bar_dt(d)
    if t is None:
        return False
    return t.date() <= edt.date() if day_only else t <= edt


def _pick_bar_ge(d, sdt):
    t, day_only = _hist_bar_dt(d)
    if t is None:
        return False
    return t.date() >= sdt.date() if day_only else t >= sdt


def _hist_filter(bars, sdt, edt):
    out, seen = [], set()
    for b in bars or []:
        if not isinstance(b, dict):
            continue
        d = str(b.get('d') or '')
        if not d or d in seen or not _hist_in_range(d, sdt, edt):
            continue
        try:
            o, h, l, c = float(b['o']), float(b['h']), float(b['l']), float(b['c'])
        except (KeyError, TypeError, ValueError):
            continue
        if not (o > 0 and h > 0 and l > 0 and c > 0):
            continue
        seen.add(d)
        try:
            v = float(b.get('v') or 0)
        except (TypeError, ValueError):
            v = 0.0
        try:
            a = float(b.get('a') or 0)
        except (TypeError, ValueError):
            a = 0.0
        out.append({'d': d, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'a': a})
    out.sort(key=lambda x: x['d'])
    return out


def _hist_cov_text(bars):
    if not bars:
        return '无数据'
    try:
        return '%s ~ %s（共 %d 根）' % (bars[0].get('d'), bars[-1].get('d'), len(bars))
    except Exception:
        return '无数据'


def _hist_shape_ok(period, bars):
    if str(period) not in PERIOD_MIN or not bars or len(bars) < 3:
        return True
    days = {}
    for b in bars:
        d = str((b or {}).get('d') or '')
        if len(d) >= 16:
            days[d[:10]] = days.get(d[:10], 0) + 1
    if len(days) <= 1:
        return True
    return max(days.values()) >= 2


def _hist_est_hint(period, sdt, edt):
    mins = PERIOD_MIN.get(str(period))
    if not mins:
        return ''
    days = max(1, (edt.date() - sdt.date()).days + 1)
    est = int(days * (240.0 * 5 / 7) / mins) + 1
    if est > _HIST_MAX_BARS * 3 // 2:
        return ('所选区间过大（%s周期约 %d 根，单次上限 %d 根），请缩短时间范围或改用更大周期后重试'
                % (HIST_PERIOD_NAME.get(str(period), str(period)), est, _HIST_MAX_BARS))
    return ''


def _tdxrow_dt(r):
    try:
        return datetime.datetime(int(r.year), int(r.month), int(r.day),
                                 int(getattr(r, 'hour', 0) or 0), int(getattr(r, 'minute', 0) or 0))
    except Exception:
        return None


def _tdxon_scan(sym, kp, sdt, max_bars, adjust=None, edt=None, bpd=0.0):
    """从最新往更早按单页 800 根翻，直到越过 sdt / 翻完 / 达到条数或时间上限。"""
    deadline = time.time() + _HIST_TDX_TIMEOUT
    rows = []
    last_err = None
    complete = False
    first_off = 0
    if edt is not None and bpd > 0:
        days = max(0.0, (datetime.datetime.now() - edt).total_seconds() / 86400.0)
        est = days * 0.58 * float(bpd)
        if est > 1600:
            first_off = max(0, int(est // 800) * 800 - 800)
    off = first_off
    first_page = True
    fell_back = False
    while len(rows) < max_bars:
        if time.time() >= deadline:
            break
        kw = {'start': off, 'count': 800}
        if adjust is not None:
            kw['adjust'] = adjust
        got = None
        for _try in range(2):
            try:
                got = _tdxon_call(lambda cli: cli.get_bars(sym, kp, **kw),
                                  timeout=max(3.0, min(12.0, deadline - time.time() + 1.5)))
                break
            except Exception as e:
                last_err = e
                got = None
                if time.time() >= deadline:
                    break
                time.sleep(0.12)
        if got is None:
            break
        if first_page and first_off > 0:
            first_page = False
            ndt = _tdxrow_dt(got[-1]) if got else None
            if not got or (ndt is not None and edt is not None and ndt < edt - datetime.timedelta(days=2)):
                if not fell_back:
                    fell_back = True
                    rows = []
                    off = 0
                    first_off = 0
                    first_page = True
                    continue
                if not got:
                    complete = True
                    break
        if not got:
            complete = True
            break
        rows.extend(got)
        odt = _tdxrow_dt(got[0])
        if odt is not None and odt <= sdt:
            break
        if len(got) < 800:
            complete = True
            break
        off += len(got)
    return rows, complete, last_err


def _hist_dedupe(bars):
    seen, out = set(), []
    for b in bars or []:
        d = str(b.get('d') or '')
        if not d or d in seen:
            continue
        seen.add(d)
        out.append(b)
    out.sort(key=lambda x: str(x.get('d') or ''))
    return out


def _tdxon_fq_by_map(bars, hb, fq, base):
    if not fq or not bars:
        return bars, base
    hmap = {}
    for b in hb or []:
        k = str(b.get('d') or '')[:10]
        if k:
            hmap[k] = b
    pairs = []
    for b in bars:
        h = hmap.get(str(b.get('d') or '')[:10])
        if not h:
            return bars, base + FQ_DEGRADE_TXT
        pairs.append((b, h))
    if fq == 2:
        out = [{'d': b['d'], 'o': h['o'], 'h': h['h'], 'l': h['l'], 'c': h['c'],
                'v': b.get('v', 0), 'a': b.get('a', 0)} for b, h in pairs]
        return out, base + '·后复权'
    lc, lh = (bars[-1].get('c') or 0), (pairs[-1][1].get('c') or 0)
    k = (lc / lh) if lh else 0
    if not k or not (0.01 < k < 1000) or not _fq_ratio_guard(bars, [h for _, h in pairs]):
        return bars, base + FQ_DEGRADE_TXT
    out = [{'d': b['d'], 'o': h['o'] * k, 'h': h['h'] * k, 'l': h['l'] * k, 'c': h['c'] * k,
            'v': b.get('v', 0), 'a': b.get('a', 0)} for b, h in pairs]
    return out, base + '·前复权'


_TDXH_MAX = {'7': 30000, '0': 40000, '1': 20000, '2': 8000, '3': 8000,
             '4': 8000, '5': 2000, '6': 600}


def _tdxon_hist(code, market, period, fq, sdt, edt):
    """通达信在线按单页顺序翻历史；返回 (bars, source)。"""
    if not _src_on('tonline'):
        return [], '通达信在线数据源已停用'
    if not tdxon_avail():
        return [], '未安装 pytdxdata'
    p = str(period)
    try:
        fq = int(fq or 0)
    except (TypeError, ValueError):
        fq = 0
    if fq not in (0, 1, 2):
        fq = 0
    sym = tdxon_symbol(code, market)
    if p in ('10', '11'):
        raw, complete, err = _tdxon_scan(sym, _ptd.KlinePeriod.MONTH, sdt, _TDXH_MAX['6'], None)
        mbars = [_tdxon_bar(b, False) for b in (raw or [])]
        if not mbars:
            return [], ('通达信在线：%s' % str(err)[:60]) if err else '通达信在线没有月线'
        src = '通达信在线'
        if fq:
            hraw, _, _ = _tdxon_scan(sym, _ptd.KlinePeriod.MONTH, sdt, _TDXH_MAX['6'], _ptd.Adjust.HFQ)
            mbars, src = _tdxon_fq_by_map(mbars, [_tdxon_bar(b, False) for b in (hraw or [])], fq, src)
        out = agg(mbars, 91 if p == '10' else 365)
    elif p == '12':
        bars, src = _tdxon_hist(code, market, '3', 0, sdt, edt)
        out = agg_minute(bars, 120) if bars else []
        if bars:
            src += '(120分聚合)'
    else:
        what = _TDXON_PERIOD.get(p)
        if not what:
            return [], '通达信在线不支持该周期'
        pname, is_min = what
        kp = getattr(_ptd.KlinePeriod, pname)
        bpd = {'7': 240, '0': 48, '1': 16, '2': 8, '3': 4}.get(p, 0)
        raw, complete, err = _tdxon_scan(sym, kp, sdt, _TDXH_MAX.get(p, 8000), None,
                                         edt=(edt if bpd else None), bpd=bpd)
        bars = _hist_dedupe([_tdxon_bar(b, bool(is_min)) for b in (raw or [])])
        if not bars:
            return [], ('通达信在线：%s' % str(err)[:60]) if err else '通达信在线没有该周期数据'
        src = '通达信在线'
        if fq and not is_min:
            hraw, _, _ = _tdxon_scan(sym, kp, sdt, _TDXH_MAX.get(p, 8000), _ptd.Adjust.HFQ,
                                      edt=edt, bpd=bpd)
            bars, src = _tdxon_fq_by_map(bars, [_tdxon_bar(b, False) for b in (hraw or [])], fq, src)
        elif fq and is_min:
            src += '(不复权)'
        out = bars
    return list(out or []), src


def _hist_fail_msg(pn, sdt, edt, cov=''):
    msg = ('未拉取到 %s ~ %s 的历史K线（%s周期）'
           % (sdt.strftime('%Y-%m-%d %H:%M'), edt.strftime('%Y-%m-%d %H:%M'), pn))
    if cov:
        msg += '；当前数据源可用范围：' + cov
    return msg + '。可缩短时间范围、切换周期或数据源后重试'


def _hist_fetch(code, market, period, dsrc, fq, sdt, edt, src_tag=''):
    """按当前数据源设置拉取覆盖 [sdt, edt] 的历史 K 线；返回 (bars, source, error)。"""
    p = str(period)
    if p == 'fs':
        return [], '', '分时周期不支持历史K线拉取'
    if p not in PERIOD_MIN and p not in ('4', '5', '6', '10', '11'):
        return [], '', '不支持的周期：%s' % p
    pn = HIST_PERIOD_NAME.get(p, p)
    src_tag = str(src_tag or '').strip()
    if src_tag == 'csv' or str(code) in CSV_KLINES:
        try:
            bars, nm, src = kline_csv(code, p, all_data=True)
        except Exception as e:
            return [], '', '本地 CSV 取数失败：%s' % str(e)[:80]
        got = _hist_filter(bars, sdt, edt)
        if len(got) > _HIST_MAX_BARS:
            return [], '', '所选区间命中的历史K线过多（%d 根，单次上限 %d 根），请缩短时间范围后重试' % (len(got), _HIST_MAX_BARS)
        if got:
            return got, src or '本地CSV', ''
        return [], '', _hist_fail_msg(pn, sdt, edt, _hist_cov_text(bars))
    if src_tag == 'sw':
        try:
            bars, nm = kline_sector(code, p)
        except Exception as e:
            return [], '', '行业板块历史取数失败：%s' % str(e)[:80]
        got = _hist_filter(bars, sdt, edt)
        if got:
            return got, '东财行业板块', ''
        return [], '', _hist_fail_msg(pn, sdt, edt, _hist_cov_text(bars))
    dsrc = str(dsrc or 'auto').strip().lower()
    if dsrc not in ('auto', 'local', 'tdx', 'online', 'tonline', 'baostock', 'akshare'):
        dsrc = 'auto'
    try:
        fq = int(fq or 0)
    except (TypeError, ValueError):
        fq = 0
    if fq not in (0, 1, 2):
        fq = 0
    if p in PERIOD_MIN:
        fq = 0
    if dsrc in ('baostock', 'akshare'):
        try:
            hb, hsrc = _ds_adapters().fetch(dsrc, code, market, p, fq, sdt, edt)
        except Exception as e:
            return [], '', str(e)[:300]
        got = _hist_filter(hb, sdt, edt)
        if not got:
            return [], '', _hist_fail_msg(pn, sdt, edt, _hist_cov_text(hb))
        if not _hist_shape_ok(p, got):
            return [], '', '返回的K线周期形态与%s不符，已丢弃（请切换数据源重试）' % pn
        if len(got) > _HIST_MAX_BARS:
            raise _HistTooMany('所选区间命中的历史K线过多（%d 根，单次上限 %d 根），请缩短时间范围后重试'
                               % (len(got), _HIST_MAX_BARS))
        return got, hsrc or dsrc, ''
    errs = []
    best = {'bars': [], 'src': ''}

    def _adj_ok(src):
        if not fq:
            return True
        s0 = str(src or '')
        if '不复权' in s0:
            return False
        return ('前复权' in s0) if fq == 1 else ('后复权' in s0)

    def consider(bars, src):
        got = _hist_filter(bars, sdt, edt)
        if not _hist_shape_ok(p, got):
            errs.append('返回的K线周期形态与%s不符，已丢弃' % pn)
            return 0
        if len(got) > _HIST_MAX_BARS:
            raise _HistTooMany('所选区间命中的历史K线过多（%d 根，单次上限 %d 根），请缩短时间范围后重试'
                               % (len(got), _HIST_MAX_BARS))
        if got and _adj_ok(src) and len(got) > len(best['bars']):
            best['bars'], best['src'] = got, (src or '历史数据')
        return len(got) if _adj_ok(src) else 0

    def near_full(got):
        if not got:
            return False
        a, _ = _hist_bar_dt(got[0]['d'])
        b, _ = _hist_bar_dt(got[-1]['d'])
        if a is None or b is None:
            return False
        pad = datetime.timedelta(days=14)
        return (a.date() - sdt.date()) <= pad and (edt.date() - b.date()) <= pad

    if dsrc in ('auto', 'local', 'tdx'):
        if dsrc == 'local' and not _src_on('stockdb'):
            return [], '', '本地行情库数据源已停用'
        if dsrc == 'tdx' and not _src_on('tdx'):
            return [], '', '通达信离线数据源已停用'
        if fq == 0:
            if dsrc in ('auto', 'tdx'):
                if p in PERIOD_MIN:
                    try:
                        hb = kline_tdx_hist(code, p, market)
                        if hb and consider(hb[0], hb[1]) and near_full(best['bars']):
                            return best['bars'], best['src'], ''
                    except _HistTooMany:
                        raise
                    except Exception as e:
                        errs.append('通达信离线历史：%s' % str(e)[:60])
                try:
                    b, _, s = kline_tdx(code, p, market)
                    if consider(b, s or '通达信日线') and near_full(best['bars']):
                        return best['bars'], best['src'], ''
                except _HistTooMany:
                    raise
                except Exception as e:
                    errs.append('通达信离线：%s' % str(e)[:60])
            if dsrc in ('auto', 'local'):
                try:
                    b, _, s = kline_local(code, p)
                    if consider(b, s) and near_full(best['bars']):
                        return best['bars'], best['src'], ''
                except _HistTooMany:
                    raise
                except Exception as e:
                    errs.append('本地行情库：%s' % str(e)[:60])
        else:
            errs.append('本地离线无复权序列')
        if dsrc in ('local', 'tdx'):
            if best['bars']:
                hint = ('当前数据源（%s）在所选区间只覆盖 %s，未覆盖 %s ~ %s'
                        % ('本机行情库' if dsrc == 'local' else '通达信离线',
                           _hist_cov_text(best['bars']),
                           sdt.strftime('%Y-%m-%d %H:%M'), edt.strftime('%Y-%m-%d %H:%M')))
            else:
                hint = ('当前数据源（%s）在所选区间没有可用的历史K线'
                        % ('本机行情库' if dsrc == 'local' else '通达信离线'))
            if fq:
                hint += '；本地离线只有不复权数据，请切到「自动」或「在线」后重试'
            else:
                hint += '；可切到「自动」或「在线」后重试'
            print('[history] %s %s %s %s~%s 失败：%s' % (code, p, dsrc, sdt, edt, hint), flush=True)
            return [], '', hint
    big = _hist_est_hint(p, sdt, edt)
    if big:
        return [], '', big
    if dsrc in ('auto', 'online'):
        try:
            if p == '12':
                b, _, s = kline_online(code, market, '3', 0)
                if b:
                    b = agg_minute(b, 120)
                    s = (s or '') + '(120分聚合)'
            else:
                b, _, s = kline_online(code, market, p, fq if p in ('4', '5', '6', '10', '11') else 0)
            if consider(b, s) and near_full(best['bars']):
                return best['bars'], best['src'], ''
        except _HistTooMany:
            raise
        except Exception as e:
            errs.append('线上源：%s' % str(e)[:70])
    if p in ('4', '5', '6', '10', '11') and dsrc in ('auto', 'online', 'tonline') and _src_on('tonline') and tdxon_avail():
        try:
            b, s = _tdxon_hist(code, market, p, fq, sdt, edt)
            if consider(b, s) and near_full(best['bars']):
                return best['bars'], best['src'], ''
        except _HistTooMany:
            raise
        except Exception as e:
            errs.append('通达信在线区间：%s' % str(e)[:70])
    if dsrc in ('auto', 'online', 'tonline') and _src_on('tonline') and tdxon_avail() and p in PERIOD_MIN:
        try:
            b, s = _tdxon_hist(code, market, p, 0, sdt, edt)
            if consider(b, s) and near_full(best['bars']):
                return best['bars'], best['src'], ''
        except _HistTooMany:
            raise
        except Exception as e:
            errs.append('通达信在线区间：%s' % str(e)[:70])
    cov = ''
    if dsrc in ('auto', 'online', 'tonline'):
        try:
            b, _, s = get_kline(code, market, p, dsrc, fq)
            if fq == 0 and consider(b, s) and near_full(best['bars']):
                return best['bars'], best['src'], ''
            if not cov:
                cov = _hist_cov_text(b)
        except _HistTooMany:
            raise
        except Exception as e:
            errs.append('当前源：%s' % str(e)[:60])
    if best['bars']:
        cov = _hist_cov_text(best['bars'])
    if errs:
        print('[history] %s %s %s %s~%s 失败：%s' % (code, p, dsrc, sdt, edt, '; '.join(errs[:4])), flush=True)
    return [], '', _hist_fail_msg(pn, sdt, edt, cov)


_EARLIEST_CACHE = {}
_EARLIEST_TTL = 1800.0
_EARLIEST_LOCK = threading.Lock()


def earliest_kline_time(code, market, period, dsrc='auto', fq=0, src_tag=''):
    """当前标的/周期/数据源下可获取的最早一根K线时间（YYYY-MM-DD[ HH:mm]）。取不到返回空串。"""
    p = str(period)
    key = (str(code), str(market), p, str(dsrc or 'auto'), int(fq or 0), str(src_tag or ''))
    now = time.time()
    with _EARLIEST_LOCK:
        hit = _EARLIEST_CACHE.get(key)
        if hit and now - hit[0] < _EARLIEST_TTL:
            return hit[1], hit[2]
    bars, source = [], ''
    try:
        if src_tag == 'csv' or str(code) in CSV_KLINES:
            bars, _nm, source = kline_csv(code, p, all_data=True)
        elif str(dsrc).lower() in ('baostock', 'akshare'):
            bars, _nm, source = get_kline(code, market, p, str(dsrc).lower(), fq)
        else:
            if p in PERIOD_MIN and str(dsrc).lower() in ('auto', 'tdx'):
                got = kline_tdx_hist(code, p, market)
                if got and got[0]:
                    bars, source = got[0], got[1]
            if not bars and str(dsrc).lower() in ('auto', 'tdx', 'local'):
                got = get_kline(code, market, p, 'tdx' if str(dsrc).lower() in ('auto', 'tdx') else 'local', 0)
                if got and got[0]:
                    bars, source = got[0], got[2] if len(got) > 2 else ''
            if not bars:
                got = get_kline(code, market, p, 'auto', fq)
                if got and got[0]:
                    bars, source = got[0], got[2] if len(got) > 2 else ''
    except Exception as e:
        print('[earliest] %s %s %s 失败：%s' % (code, p, dsrc, str(e)[:100]), flush=True)
    first = ''
    for b in bars or []:
        d = str((b or {}).get('d') or '').strip()
        if d:
            first = d.replace('T', ' ')
            if not re.search(r'\d{1,2}:\d{2}', first):
                first += ' 00:00'
            break
    with _EARLIEST_LOCK:
        if len(_EARLIEST_CACHE) >= 200:
            for k in list(_EARLIEST_CACHE.keys())[:40]:
                _EARLIEST_CACHE.pop(k, None)
        _EARLIEST_CACHE[key] = (now, first, source)
    return first, source


# ---------------- 盘立方（易家）行情网关：TCP + 文本帧 + protobuf ----------------
PQ_HOST, PQ_PORT = os.environ.get('PQ_HOST', '39.106.195.135'), int(os.environ.get('PQ_PORT', '20702'))
PQ_END = b'@%&)'
PQ_SALTS = ["MA", "cQ", "cw", "Yw", "Zg", "dA", "aA", "bQ", "aw", "bw", "Ow"]
_pq_lock = threading.Lock()
_pq_cache = {'contracts': None, 'at': 0.0}


def _pq_enc(s):
    """quoteLoginEncryptV0：逐字节取反 -> Base64 -> 盐表前后缀（源码里就这套混淆）。"""
    import base64 as _b64, random as _rd
    n = _rd.randint(1, 10)
    rs = ''.join(_rd.choice('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ') for _ in range(n))
    inv = bytes((~b) & 0xFF for b in s.encode('utf-8'))
    b64 = _b64.b64encode(inv).decode('ascii')
    pad = len(b64) - len(b64.rstrip('='))
    return PQ_SALTS[n] + rs + PQ_SALTS[:3][pad] + b64.rstrip('=')


class _PQ:
    """一次会话：连上 -> INIT -> LGIN -> 可发多条请求。"""

    def __init__(self, timeout=8):
        self.s = socket.create_connection((PQ_HOST, PQ_PORT), timeout=timeout)
        self.buf = b''
        self.timeout = timeout
        self._login()

    def send(self, cmd, form='TXT ', body=b''):
        self.s.sendall(cmd.encode().ljust(8)[:8] + form.encode()[:4] + body + PQ_END)

    def frame(self, t=None):
        self.s.settimeout(t or self.timeout)
        while True:
            k = self.buf.find(PQ_END)
            if k >= 0:
                f, self.buf = self.buf[:k], self.buf[k + len(PQ_END):]
                return f[:8].decode('utf-8', 'replace').strip(), f[8:12].decode('utf-8', 'replace'), f[12:]
            d = self.s.recv(1 << 20)
            if not d:
                raise RuntimeError('网关断开')
            self.buf += d

    @staticmethod
    def decode(form, body):
        if form == 'GZIP':
            return gzip.decompress(body)
        if form == 'ZIP2':
            out = b''
            for seg in body.split(b'@#$%'):
                if seg:
                    try:
                        out += gzip.decompress(seg)
                    except Exception:
                        pass
            return out
        return body

    def _login(self):
        self.send('INIT', 'TXT ', b'2\n')
        _, _, body = self.frame()
        challenge = body.decode('utf-8', 'replace').strip()
        req = {'appType': 2, 'verNo': 161, 'verStr': '2.7.4', 'subType': 'Common',
               'coreNo': 2, 'random': base64.b64encode(_pq_enc(challenge).encode()).decode()}
        self.send('LGIN', 'TXT ', (json.dumps(req, separators=(',', ':')) + '\n').encode())
        cmd, _, body = self.frame()
        if body.strip() not in (b'ok', b'SUCCESS'):
            raise RuntimeError('登录被拒：%s' % body[:40])

    def ask(self, cmd, form='TXT ', body=b'', t=None):
        self.send(cmd, form, body)
        c, f, b = self.frame(t)
        return c, f, self.decode(f, b)

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass


def _vi(v):
    out = bytearray()
    v &= 0xFFFFFFFF
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pbi(f, v):
    return _vi((f << 3) | 0) + _vi(v)


def _pbs(f, s):
    b = s.encode('utf-8')
    return _vi((f << 3) | 2) + _vi(len(b)) + b


def _pb_read(buf):
    """极简 protobuf：yield (field, wire, value)。"""
    i, n = 0, len(buf)
    while i < n:
        v, i = _pb_varint(buf, i)
        f, wt = v >> 3, v & 7
        if wt == 0:
            val, i = _pb_varint(buf, i)
        elif wt == 1:
            val, i = buf[i:i + 8], i + 8
        elif wt == 2:
            ln, i = _pb_varint(buf, i)
            val, i = buf[i:i + ln], i + ln
        elif wt == 5:
            val, i = buf[i:i + 4], i + 4
        else:
            break
        yield f, wt, val


def _pb_varint(buf, i):
    shift = res = 0
    while True:
        b = buf[i]
        i += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, i
        shift += 7


def pq_contracts():
    """外盘品种表：WPHYLB（交易所->品种->合约）+ WPHYXX（中文名）。"""
    if _pq_cache['contracts'] and time.time() - _pq_cache['at'] < 600:
        return _pq_cache['contracts']
    with _pq_lock:
        if _pq_cache['contracts'] and time.time() - _pq_cache['at'] < 600:
            return _pq_cache['contracts']
        c = _PQ()
        try:
            _, _, b1 = c.ask('WPHYLB')
            try:
                lb = json.loads(b1.decode('utf-8', 'replace'))
            except Exception:
                raise RuntimeError('品种表不是 JSON')
            names = {}
            try:
                _, _, b2 = c.ask('WPHYXX')
                for it in json.loads(b2.decode('utf-8', 'replace')):
                    names[(it.get('ecode'), it.get('code'))] = it.get('name') or ''
            except Exception:
                pass
        finally:
            c.close()
    exs, exname = [], {'COMEX': '纽约商品', 'NYMEX': '纽约能源', 'CBOT': '芝加哥期货',
                       'CME': '芝加哥商业', 'ICE': '洲际交易所', 'HKFE': '香港期货',
                       'SGX': '新加坡', 'BMD': '马来西亚', 'LME': '伦敦金属',
                       'EUREX': '欧洲期货', 'TOCOM': '东京工业品', 'OSE': '大阪'}
    for ex in lb.get('exchange') or []:
        cmdt = []
        for cm in ex.get('cmdt') or []:
            cmdt.append({'code': cm.get('code') or '', 'name': names.get((ex.get('code'), cm.get('code')), ''),
                         'contracts': cm.get('contract') or []})
        exs.append({'code': ex.get('code') or '', 'name': exname.get(ex.get('code'), ex.get('code') or ''),
                    'cmdt': cmdt})
    out = {'exchanges': exs, 'source': '盘立方 WPHYLB', 'count': sum(len(c['contracts']) for e in exs for c in e['cmdt'])}
    _pq_cache['contracts'], _pq_cache['at'] = out, time.time()
    return out


def pq_kline(ex, cm, co, period='4', count=2000):
    """外盘期货 K 线：WPCCACHE（按根数取，protobuf）。日/1分/5分三档。
    说明：网关已能握手、订到实时 tick，但 K 线缓存接口目前只回 requestId、不带 K 线
    （quoteId/type 的字段语义未在反编译资料里核实），这里如实返回原因。"""
    cycle = {'4': 2, '7': 0, '0': 1}.get(str(period))
    if cycle is None:
        return None, '盘立方外盘只支持 日 / 1分 / 5分 K 线'
    body = _pbi(1, int(time.time()) & 0xFFFF) + _pbi(2, max(10, min(count, 4000))) + _pbi(3, 0)
    q = _pbs(1, ex) + _pbs(2, cm) + _pbs(3, co)
    body += _vi((4 << 3) | 2) + _vi(len(q)) + q + _pbi(5, cycle)
    with _pq_lock:
        c = _PQ()
        try:
            cmd, form, buf = c.ask('WPCCACHE', 'PBUF', body, t=8)
        finally:
            c.close()
    bars = []
    for f, wt, val in _pb_read(buf or b''):
        if f == 2 and wt == 2 and isinstance(val, bytes):
            rec = {}
            for ff, ww, vv in _pb_read(val):
                if ff == 1:
                    rec['d'] = str(vv)
                elif ff == 2:
                    rec['t'] = vv
                elif ff in (3, 4, 5, 6):
                    rec['ohlc' + 'OHLC'[ff - 3]] = struct.unpack('<d', vv)[0] if ww == 1 else vv
                elif ff == 7:
                    rec['v'] = vv
            if rec.get('c'):
                bars.append(rec)
    if not bars:
        return None, '盘立方网关已登录、实时行情可取，但 K 线缓存接口返回空包（协议字段未对齐，需要抓包确认 quoteId/type）'
    bars.sort(key=lambda b: (b.get('d', ''), b.get('t', 0)))
    return [{'d': b.get('d', ''), 'o': b.get('o'), 'h': b.get('h'), 'l': b.get('l'),
             'c': b.get('c'), 'v': b.get('v', 0)} for b in bars], ''


_SECTOR = {'map': None, 'at': 0.0}


def em_sector_map():
    """东财行业板块名录：{板块名: BK代码}，缓存 12h。"""
    if _SECTOR['map'] and time.time() - _SECTOR['at'] < 43200:
        return _SECTOR['map']
    url = ('https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=300&po=1&np=1&fltt=1&invt=2'
           '&fid=f3&fs=m:90+t:2&fields=f12,f14')
    j = json.loads(http_get(url))
    m = {}
    for it in ((j.get('data') or {}).get('diff') or []):
        cd, nm = str(it.get('f12') or ''), it.get('f14') or ''
        if cd and nm:
            m[nm] = cd
    if m:
        _SECTOR['map'], _SECTOR['at'] = m, time.time()
    return m


def em_industry(code, market='0'):
    """个股所属行业：f127 -> 行业名；再按板块名录找对应的 BK 代码。"""
    url = ('https://push2.eastmoney.com/api/qt/stock/get?secid=' + secid(code, market) +
           '&fields=f57,f58,f127')
    j = None
    err = None
    for _try in range(3):
        try:
            j = json.loads(http_get(url))
            break
        except Exception as e:
            err = e
            time.sleep(0.5 * (_try + 1))
    if j is None:
        raise err or RuntimeError('东财无响应')
    d = j.get('data') or {}
    name = (d.get('f127') or '').strip()
    if not name:
        return None
    smap = {}
    try:
        smap = em_sector_map()
    except Exception:
        pass
    bk = smap.get(name) or smap.get(name.replace(' ', '')) or ''
    if not bk:
        for k, v in smap.items():
            if k and (k in name or name in k):
                bk = v
                break
    return {'name': name, 'sub': '', 'sw': bk or ''}


def kline_sector(code, period='4'):
    """行业板块指数 K 线：东财 90.BKxxxx（secid 固定 90 前缀）。"""
    klt = PERIOD_EM.get(period, 101)
    url = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=90.' + str(code)
           + '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56&klt=' + str(klt)
           + '&fqt=0&beg=0&end=20500101&lmt=1000000')
    j = None
    last_err = None
    for _try in range(3):
        try:
            j = json.loads(http_get(url))
            break
        except Exception as e:
            last_err = e
            time.sleep(0.6 * (_try + 1))
    if j is None:
        raise last_err or RuntimeError('东财无响应')
    d = j.get('data') or {}
    nm = d.get('name') or ''
    bars = []
    for row in (d.get('klines') or []):
        p = row.split(',')
        if len(p) < 6:
            continue
        bars.append({'d': p[0], 'o': float(p[1]), 'c': float(p[2]),
                     'h': float(p[3]), 'l': float(p[4]), 'v': float(p[5])})
    return bars, nm


def em_stock_list():
    url = ('https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=8000&po=0&np=1&fltt=1&invt=2'
           '&fid=f12&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048&fields=f12,f13,f14')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Referer': 'https://quote.eastmoney.com/'})
    with urllib.request.urlopen(req, timeout=12) as r:
        j = json.loads(r.read().decode('utf-8', 'replace'))
    diff = ((j.get('data') or {}).get('diff') or [])
    items = []
    for it in diff:
        code, name, mk = str(it.get('f12') or ''), it.get('f14') or '', it.get('f13')
        if code:
            items.append([code, name, '0' if str(mk) == '0' else '1'])
    if not items:
        raise RuntimeError('东财名录为空')
    return items, '东方财富'


def em_global_quote(code):
    """外盘/指数快照：按代码在几个已知市场里试一遍（HSI/HSCEI 走港交所，其余按美股/指数）。"""
    secid = {'HSI': '100.HSI', 'HSCEI': '100.HSCEI', 'DJI': '100.DJIA',
             'IXIC': '100.NDX', 'SPX': '100.SPX'}.get(code.upper(), '100.' + code.upper())
    url = ('https://push2.eastmoney.com/api/qt/stock/get?secid=' + urllib.parse.quote(secid) +
           '&fields=f43,f44,f45,f46,f60,f47,f48,f58,f169,f170,f57')
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Referer': 'https://quote.eastmoney.com/'})
    with urllib.request.urlopen(req, timeout=8) as r:
        j = json.loads(r.read().decode('utf-8', 'replace'))
    d = j.get('data') or {}
    if not d or not d.get('f43'):
        raise RuntimeError('无该代码的快照')
    sc = lambda v: (v / 100.0) if isinstance(v, (int, float)) else None
    return {'code': code, 'name': d.get('f58') or code, 'last': sc(d.get('f43')),
            'open': sc(d.get('f46')), 'high': sc(d.get('f44')), 'low': sc(d.get('f45')),
            'prevClose': sc(d.get('f60')), 'vol': d.get('f47'), 'amount': d.get('f48'),
            'change': sc(d.get('f170')), 'source': '东方财富'}




# ---------------- 持仓文件（xlsx / csv）解析：不依赖 openpyxl，自己解 zip+XML ----------------
HOLD_DIR = os.environ.get('CHAN_HOLD_DIR', os.path.join(BASE_DIR, 'holdings'))
# 持仓列名「同义词表」：本机整理的「汇总持仓.xlsx」与同花顺「投资账本」导出的「持仓数据」
# 用的是同一张表的不同写法（市值/持有金额、成本价/单位成本、现价/最新价…）。
# 取列时先精确匹配、再退回前缀匹配，两边都能直接吃，不必让用户改表头。
HOLD_ALIASES = [
    ('code',     ['证券代码', '股票代码', '基金代码', '代码']),
    ('name',     ['证券名称', '股票名称', '基金名称', '名称']),
    ('amount',   ['持有金额', '持仓市值', '最新市值', '参考市值', '市值']),
    ('dayPnl',   ['当日盈亏', '今日盈亏']),
    ('dayPct',   ['当日盈亏率', '今日盈亏率', '当日涨跌幅', '日涨跌幅']),
    ('holdPnl',  ['持有盈亏', '持仓盈亏', '浮动盈亏']),
    ('holdPct',  ['持有盈亏率', '持仓盈亏率', '浮动盈亏率']),
    ('cumPnl',   ['累计盈亏', '累计收益']),
    ('cumPct',   ['累计盈亏率', '累计收益率']),
    ('weight',   ['仓位占比', '持仓占比', '仓位']),
    ('qty',      ['持有数量', '持仓数量', '持有股数', '股数', '数量']),
    ('days',     ['持仓天数', '持有天数']),
    ('price',    ['最新价', '现价', '最新价格']),
    ('cost',     ['单位成本', '持仓成本', '成本价', '摊薄成本', '成本']),
    ('breakPct', ['回本涨幅']),
]
# 这几列在页面里要乘 100 显示（pct2），所以统一按「小数」存：0.0123 = 1.23%
PCT_KEYS = ('dayPct', 'holdPct', 'cumPct', 'breakPct', 'weight')
TOTAL_WORDS = ('合计', '总计', '汇总', '小计', '总合计')


def _norm_cell(v):
    """表头/单元格规范化：去空白（含全角空格）、去换行。"""
    if v is None:
        return ''
    s = str(v).replace('\u3000', ' ')
    return re.sub(r'\s+', '', s)


def _match_cols(head):
    """按同义词表把表头映射成 {key: 列号}：先精确，再前缀/包含匹配，一列只用一次。"""
    used, pos = set(), {}
    for key, al in HOLD_ALIASES:
        for a in al:
            for i, h in enumerate(head):
                if i in used or not h:
                    continue
                if h == a:
                    pos[key] = i
                    used.add(i)
                    break
            if key in pos:
                break
    for key, al in HOLD_ALIASES:
        if key in pos:
            continue
        for a in sorted(al, key=len, reverse=True):
            for i, h in enumerate(head):
                if i in used or not h:
                    continue
                if h.startswith(a) or a in h:
                    pos[key] = i
                    used.add(i)
                    break
            if key in pos:
                break
    return pos


def _to_code(v):
    """代码列统一成纯数字：600900 / '600900.SH' / 'SZ000001' / 1.0 → '600900'/'000001'。"""
    if v is None:
        return ''
    if isinstance(v, (int, float)):
        return str(int(v)).zfill(6)
    s = re.sub(r'[^0-9]', '', str(v))
    return s


def _num(v):
    """数值列：'1,234.5' / '¥5.60' / '+3.2' / '--' 都能读，读不到给 None。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(',', '').replace('%', '')
    for ch in ('¥', '￥', '元', '+', ' '):
        s = s.replace(ch, '')
    if s in ('', '-', '--', '—', 'None', 'nan'):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _num_pct(v):
    """百分比列：文本里带 % 的（'-1.23%'）要 ÷100，Excel 里存的本来就是小数（-0.0123）。"""
    if isinstance(v, str) and '%' in v:
        x = _num(v)
        return None if x is None else x / 100.0
    return _num(v)


def _xlsx_all_sheets(raw):
    """把 xlsx 读成 [(表名, [[cell, ...], ...]), ...]；只用标准库（zipfile + ElementTree）。"""
    import zipfile
    import xml.etree.ElementTree as ET

    z = zipfile.ZipFile(io.BytesIO(raw))
    ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    rel_ns = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'

    shared = []
    if 'xl/sharedStrings.xml' in z.namelist():
        root = ET.fromstring(z.read('xl/sharedStrings.xml'))
        for si in root.findall(ns + 'si'):
            shared.append(''.join(t.text or '' for t in si.iter(ns + 't')))

    wb = ET.fromstring(z.read('xl/workbook.xml'))
    sheets = [(e.get('name'), e.get(rel_ns + 'id')) for e in wb.iter(ns + 'sheet')]
    rels = {}
    if 'xl/_rels/workbook.xml.rels' in z.namelist():
        rr = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        for e in rr:
            rels[e.get('Id')] = e.get('Target')

    def col_of(ref):
        m = re.match(r'([A-Z]+)', ref or '')
        if not m:
            return 0
        n = 0
        for ch in m.group(1):
            n = n * 26 + (ord(ch) - 64)
        return n - 1

    out = []
    for nm, rid in sheets:
        target = rels.get(rid)
        if not target:
            continue
        path = target if target.startswith('xl/') else 'xl/' + target.lstrip('/')
        try:
            sheet = ET.fromstring(z.read(path))
        except (KeyError, ET.ParseError):
            continue
        rows = []
        for row in sheet.iter(ns + 'row'):
            cells = {}
            for c in row.findall(ns + 'c'):
                idx = col_of(c.get('r'))
                t = c.get('t')
                v = c.find(ns + 'v')
                if t == 'inlineStr':
                    is_ = c.find(ns + 'is')
                    val = ''.join(x.text or '' for x in is_.iter(ns + 't')) if is_ is not None else ''
                elif v is None:
                    val = None
                elif t == 's':
                    try:
                        val = shared[int(v.text)]
                    except (ValueError, IndexError):
                        val = None
                elif t == 'str':
                    val = v.text
                else:
                    try:
                        val = float(v.text)
                    except (TypeError, ValueError):
                        val = v.text
                cells[idx] = val
            if cells:
                width = max(cells) + 1
                rows.append([cells.get(i) for i in range(width)])
            else:
                rows.append([])
        out.append((nm or '', rows))
    if not out:
        raise ValueError('工作簿里没有可读的工作表')
    return out


def _csv_rows(raw):
    """csv 兜底：投资账本也支持导出 csv，编码可能是 utf-8(BOM) 或 gbk。"""
    import csv
    text = None
    for enc in ('utf-8-sig', 'gbk', 'utf-16', 'utf-8'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError('csv 编码认不出来（试过 utf-8 / gbk / utf-16）')
    return [row for row in csv.reader(io.StringIO(text))]


def _rows_to_holdings(rows, sheet_name=''):
    """在若干行里找表头，按同义词取列，返回 (rows, total, sheet_name)。"""
    hdr_i, pos = None, None
    for i, r in enumerate(rows[:30]):
        head = [_norm_cell(x) for x in r]
        got = _match_cols(head)
        if 'code' in got and 'name' in got:
            hdr_i, pos = i, got
            break
    if hdr_i is None:
        raise ValueError('没找到表头行（需要有「代码」「名称」两列；投资账本导出的「持仓数据」表即可）')

    def cell(r, key):
        i = pos.get(key)
        return r[i] if (i is not None and i < len(r)) else None

    out, total, merged = [], None, {}
    for r in rows[hdr_i + 1:]:
        if not r:
            continue
        raw_code = cell(r, 'code')
        txt_code = _norm_cell(raw_code)
        txt_name = _norm_cell(cell(r, 'name'))
        if not txt_code:
            continue
        # 合计行：有的表写在「代码」列，有的写在「账户」列，整行前三格扫一遍
        if txt_code in TOTAL_WORDS or txt_name in TOTAL_WORDS \
                or any(_norm_cell(x) in TOTAL_WORDS for x in r[:3]):
            total = {k: _num(cell(r, k)) for k in
                     ('amount', 'dayPnl', 'dayPct', 'holdPnl', 'holdPct', 'cumPnl', 'cumPct')}
            total['dayPct'] = _num_pct(cell(r, 'dayPct'))
            total['holdPct'] = _num_pct(cell(r, 'holdPct'))
            total['cumPct'] = _num_pct(cell(r, 'cumPct'))
            continue
        code = _to_code(raw_code)
        if not re.match(r'^\d{5,6}$', code):
            continue
        item = {'code': code, 'name': txt_name}
        for key, _al in HOLD_ALIASES:
            if key in ('code', 'name'):
                continue
            item[key] = _num_pct(cell(r, key)) if key in PCT_KEYS else _num(cell(r, key))
        # 多账户导出（投资账本「汇总」里同一只票出现在多个账户）：按代码合并
        old = merged.get(code)
        if old:
            for k in ('qty', 'amount', 'dayPnl', 'holdPnl', 'cumPnl', 'weight'):
                if _numberish(item.get(k)) and _numberish(old.get(k)):
                    old[k] = old[k] + item[k]
            if _numberish(old.get('amount')) and _numberish(old.get('qty')) and old['qty'] > 0:
                old['cost'] = old['amount'] / old['qty']
            if _numberish(old.get('holdPnl')) and _numberish(old.get('amount')) and old['amount'] != 0:
                old['holdPct'] = old['holdPnl'] / (old['amount'] - old['holdPnl'])
        else:
            merged[code] = item
            out.append(item)
    return out, total, sheet_name


def _numberish(v):
    try:
        return v is not None and float(v) == float(v)
    except (TypeError, ValueError):
        return False


def parse_holdings_any(raw, name=''):
    """按文件名分派：.csv 走 csv，.xlsx 走 xlsx（自动挑含「代码」「名称」的工作表）。"""
    low = (name or '').lower()
    if low.endswith('.csv'):
        return _rows_to_holdings(_csv_rows(raw), 'csv')
    if low.endswith('.xls'):
        raise ValueError('老式 .xls 读不了，请另存为 .xlsx 或 .csv 再试')
    sheets = _xlsx_all_sheets(raw)
    sheets.sort(key=lambda t: 0 if t[0].strip() == '持仓数据' else 1)   # 「持仓数据」表优先
    last = None
    for nm, rows in sheets:
        try:
            got = _rows_to_holdings(rows, nm)
            if got[0]:
                return got
            last = ValueError('「%s」表里没有持仓行' % (nm or 'Sheet1'))
        except ValueError as e:
            last = e
    raise last or ValueError('工作簿里没有持仓数据')


def parse_holdings_xlsx(raw):
    """兼容旧调用（POST /api/holdings/import）。"""
    return parse_holdings_any(raw, 'x.xlsx')


HOLD_EXT = ('.xlsx', '.xls', '.csv')
# 浏览器下载目录里只认带这些字样的文件，避免把工资表、对账单之类的 xlsx 误当持仓
HOLD_WORDS = ('投资账本', '持仓', 'tzzb', '汇总持仓')


def _scan_dir(d, keyword_only):
    out = []
    if not os.path.isdir(d):
        return out
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in names:
        if n.startswith('~$') or n.startswith('.'):
            continue
        low = n.lower()
        if not low.endswith(HOLD_EXT):
            continue
        if keyword_only and not any(k in n or k in low for k in HOLD_WORDS):
            continue
        p = os.path.join(d, n)
        if os.path.isfile(p):
            out.append(p)
    return out


def _hold_files():
    """候选持仓文件，按修改时间从新到旧。

    两个来源：
    · HOLD_DIR（默认 E:////chan-kline-app////holdings）：放什么都认，用来手动指定；
    · 浏览器默认下载目录：只认文件名带「投资账本 / 持仓」的 xlsx / csv
      —— 在投资账本网页端点「导出数据文件」，文件直接落到下载目录，就不用再搬一次。
    """
    out = _scan_dir(HOLD_DIR, keyword_only=False)
    home = os.path.expanduser('~')
    for d in (os.path.join(home, 'Downloads'), os.path.join(home, '下载')):
        out += [p for p in _scan_dir(d, keyword_only=True) if p not in out]
    try:
        out.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    except OSError:
        pass
    return out


_hold_cache = {'key': None, 'data': None}


TZZB_SNAP = os.path.join(HOLD_DIR, 'tzzb.json')
TRADES_SNAP = os.path.join(HOLD_DIR, 'trades.json')


def trades_tzzb():
    """读投资账本资金流水整理出来的买卖点快照（holdings/trades.json）。

    三个账户的流水由 WorkBuddy 的 TZZB MCP 拉取，tools/tzzb_trades.py 合并同日多笔后落盘；
    服务端只负责把这份快照送给页面，不碰接口本身（OAuth 凭据只有客户端能解）。
    """
    try:
        with open(TRADES_SNAP, 'r', encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {'ok': False, 'error': '还没有账本买卖点快照'}
    if not isinstance(d, dict) or not d.get('codes'):
        return {'ok': False, 'error': '账本买卖点快照是空的'}
    d = dict(d)
    d['ok'] = True
    return d


def holdings_tzzb():
    """读「投资账本」MCP 的持仓快照（holdings/tzzb.json）。

    这条线是怎么来的：WorkBuddy 里的 TZZB MCP 走 OAuth，凭据在本机是加密存的
    （aes-256-gcm，密钥不落盘），只有客户端能解 —— 所以 python 这边不可能自己去调
    同花顺接口。改成「客户端拉一次 -> tools/tzzb_merge.py 合并 -> 落成快照文件」，
    本服务只负责把快照喂给页面。快照不存在就返回 None，回落到目录里的 xlsx / csv。
    """
    try:
        with open(TZZB_SNAP, 'r', encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not d.get('rows'):
        return None
    st = None
    try:
        st = os.stat(TZZB_SNAP)
    except OSError:
        pass
    d = dict(d)
    d.setdefault('ok', True)
    d['source'] = 'tzzb'
    d['sourceName'] = d.get('sourceName') or '同花顺投资账本'
    d['dir'] = HOLD_DIR
    d['file'] = os.path.basename(TZZB_SNAP)
    d['path'] = TZZB_SNAP
    d['at'] = d.get('at') or (time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)) if st else '')
    d['n'] = len(d['rows'])
    d['mtime'] = st.st_mtime if st else 0
    return d


TZZB_ADAPTER = os.path.join(BASE_DIR, 'tools', 'tzzb_mcp.js')
_TZZB_CACHE = {}
_TZZB_TTL = 60


def _tzzb_run(op, payload=None, timeout=45):
    """调用 tools/tzzb_mcp.js（复用 WorkBuddy 连接器 TZZB 的 OAuth 凭据，只做只读查询）。"""
    node = _notify_node()
    if not node:
        return {'ok': False, 'error': '未找到 node.exe，无法调用同花顺投资账本 MCP'}
    if not os.path.isfile(TZZB_ADAPTER):
        return {'ok': False, 'error': '缺少同花顺 MCP 适配脚本 tools/tzzb_mcp.js'}
    try:
        inp = json.dumps(payload or {}, ensure_ascii=False).encode('utf-8')
        pr = subprocess.run([node, TZZB_ADAPTER, op], input=inp, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        out = json.loads(pr.stdout.decode('utf-8', 'ignore') or '{}')
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': '同花顺投资账本 MCP 响应超时（>%d 秒）' % timeout}
    except Exception as e:
        return {'ok': False, 'error': '同花顺投资账本 MCP 调用失败：%s' % str(e)[:120]}
    if not isinstance(out, dict):
        return {'ok': False, 'error': '同花顺投资账本 MCP 返回格式异常'}
    return out


def _tzzb_num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float('inf') else None


def _tzzb_accounts(force=False):
    c = _TZZB_CACHE.get('accounts')
    if not force and c and time.time() - c['at'] < _TZZB_TTL:
        return c['v']
    r = _tzzb_run('accounts', timeout=25)
    if r.get('ok'):
        _TZZB_CACHE['accounts'] = {'at': time.time(), 'v': r}
    return r


def _tzzb_money(accounts, frm, to):
    return _tzzb_run('money', {'accounts': accounts, 'from': frm, 'to': to}, timeout=100)


def _tzzb_fee_of(rows):
    """把同花顺资金流水映射成可核对的费率：只认实际返回的 commission / entryMoney / opName 等字段。

    同花顺 MCP 没有股票佣金率接口（queryFundFeeRate 仅基金申赎），流水的 commissionRate 恒为 0；
    因此按逐笔 commission ÷ entryMoney 的众数（≥3 笔一致）推佣金率，最低佣金取反复出现（≥3 笔）的
    佣金金额；印花税/过户费没有独立字段（transferFee 是合并税费项），不猜测，沿用本地配置。
    """
    by = [r for r in (rows or []) if isinstance(r, dict)
          and str(r.get('opName') or '') in ('买入', '卖出')]
    ratios = []
    for r in by:
        c = _tzzb_num(r.get('commission'))
        a = _tzzb_num(r.get('entryMoney'))
        if c is not None and c > 0 and a is not None and a > 0:
            ratios.append((round(c / a * 1000.0, 2), round(c, 2)))
    rate = None
    rate_n = 0
    if ratios:
        cnt = {}
        for rt, _c in ratios:
            cnt[rt] = cnt.get(rt, 0) + 1
        best = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        if best[1] >= 3:
            rate, rate_n = best[0], best[1]
    min_comm = None
    min_n = 0
    pool = [c for rt, c in ratios if (rate is None or rt > rate * 1.5)]
    if pool:
        cc = {}
        for c in pool:
            cc[c] = cc.get(c, 0) + 1
        bm = sorted(cc.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        if bm[1] >= 3 and bm[0] > 0:
            min_comm, min_n = bm[0], bm[1]
    elif rate is not None:
        min_comm = 0
    out = {'ok': bool(rate is not None or min_comm is not None), 'fees': {}, 'samples': len(by),
           'notes': []}
    if rate is not None:
        out['fees']['commRate'] = rate
        out['notes'].append('佣金率 %s‰（%d 笔 commission/成交额众数）' % (rate, rate_n))
    if min_comm is not None:
        out['fees']['minComm'] = min_comm
        out['notes'].append('最低佣金 %s 元（%s）' % (min_comm, ('%d 笔重复' % min_n) if min_n else '未见兜底'))
    out['note'] = '；'.join(out['notes'] + ['印花税/过户费：流水无独立字段（transferFee 为合并税费项），沿用本地值'])
    if not out['ok']:
        out['error'] = '同花顺流水未返回可用佣金率/最低佣金（commissionRate 为 0，且金额无稳定众数），已保留本地费率'
    return out


def _tzzb_local_days():
    d = trades_tzzb()
    out = []
    if not d.get('ok'):
        return out, d.get('error') or ''
    for c in d.get('codes') or []:
        for x in c.get('days') or []:
            if not isinstance(x, dict):
                continue
            q = _tzzb_num(x.get('q'))
            m = _tzzb_num(x.get('m'))
            p = _tzzb_num(x.get('p'))
            if p is None and m is not None and q:
                p = m / q
            out.append({'acc': str(x.get('a') or ''), 'an': x.get('an') or '', 'code': str(x.get('c') or ''),
                        'name': x.get('n') or '', 'date': str(x.get('d') or '')[:10], 'side': x.get('s'),
                        'qty': q, 'amount': m, 'price': p, 'fee': _tzzb_num(x.get('f'))})
    return out, ''


def _tzzb_reconcile(frm, to, account=''):
    """只读对账：同花顺 queryMoneyHistory 聚合日成交 vs 本地 holdings/trades.json 的日成交。"""
    rx = re.compile(r'^\d{4}-\d{2}-\d{2}$')
    if not rx.match(frm or '') or not rx.match(to or ''):
        return {'ok': False, 'error': '日期格式应为 yyyy-MM-dd'}
    try:
        d0 = datetime.date.fromisoformat(frm)
        d1 = datetime.date.fromisoformat(to)
    except ValueError:
        return {'ok': False, 'error': '日期无效'}
    if d0 > d1 or (d1 - d0).days > 30:
        return {'ok': False, 'error': '对账区间需满足 起始≤结束 且跨度不超过 31 天（同花顺流水按 7 天分批）'}
    acc_r = _tzzb_accounts()
    if not acc_r.get('ok'):
        return {'ok': False, 'error': acc_r.get('error') or '同花顺账户读取失败'}
    stock = [a for a in acc_r.get('accounts') or []
             if a.get('param') in ('fundKey', 'rzrqFundKey', 'manualId')]
    fund_skipped = [a for a in acc_r.get('accounts') or []
                    if a.get('param') not in ('fundKey', 'rzrqFundKey', 'manualId')]
    if account:
        stock = [a for a in stock if str(a.get('id')) == str(account)]
        if not stock:
            return {'ok': False, 'error': '同花顺账户中未找到 %s（或该账户不属于股票账户分组）' % account}
    if not stock:
        return {'ok': False, 'error': '同花顺未返回可用股票账户'}
    mr = _tzzb_money([{'id': a['id'], 'name': a.get('name') or a['id'], 'param': a['param'],
                       'group': a.get('group') or ''} for a in stock], frm, to)
    if not mr.get('ok'):
        return {'ok': False, 'error': mr.get('error') or '同花顺流水读取失败', 'stats': mr.get('stats') or []}
    ths = {}
    for x in mr.get('rows') or []:
        if not isinstance(x, dict):
            continue
        op = str(x.get('opName') or '')
        if op not in ('买入', '卖出'):
            continue
        code = str(x.get('stockCode') or '').strip()
        date = str(x.get('entryDate') or '')[:10]
        if not code or not date:
            continue
        side = 'B' if op == '买入' else 'S'
        key = (str(x.get('_acc') or ''), code, date, side)
        b = ths.setdefault(key, {'acc': key[0], 'an': x.get('_accName') or '', 'code': code,
                                 'name': x.get('stockName') or '', 'date': date, 'side': side,
                                 'qty': 0.0, 'amount': 0.0, 'fee': 0.0})
        b['qty'] += _tzzb_num(x.get('entryCount')) or 0.0
        b['amount'] += _tzzb_num(x.get('entryMoney')) or 0.0
        b['fee'] += _tzzb_num(x.get('feeTotal')) or 0.0
    local, lerr = _tzzb_local_days()
    if lerr:
        return {'ok': False, 'error': '本地历史交易记录不可用：%s' % lerr}
    loc = {}
    for x in local:
        if not x['code'] or not x['date'] or x['side'] not in ('B', 'S'):
            continue
        if x['date'] < frm or x['date'] > to:
            continue
        if account and x['acc'] != str(account):
            continue
        key = (x['acc'], x['code'], x['date'], x['side'])
        b = loc.setdefault(key, {'acc': x['acc'], 'an': x['an'], 'code': x['code'], 'name': x['name'],
                                 'date': x['date'], 'side': x['side'], 'qty': 0.0, 'amount': 0.0, 'fee': 0.0})
        b['qty'] += x['qty'] or 0.0
        b['amount'] += x['amount'] or 0.0
        b['fee'] += x['fee'] or 0.0
    def snap(b):
        q = b['qty']
        return dict(b, price=round(b['amount'] / q, 4) if q else None,
                    qty=round(b['qty'], 3), amount=round(b['amount'], 2), fee=round(b['fee'], 2))
    matched, diff, missing, extra = [], [], [], []
    for key in sorted(set(loc) | set(ths)):
        l, t = loc.get(key), ths.get(key)
        if l and t:
            ls, ts = snap(l), snap(t)
            okq = abs(ls['qty'] - ts['qty']) <= 1e-6
            oka = abs(ls['amount'] - ts['amount']) <= max(0.02, abs(ts['amount']) * 0.001)
            okp = ls['price'] is not None and ts['price'] is not None and abs(ls['price'] - ts['price']) <= 0.011
            rec = {'acc': key[0], 'code': key[1], 'name': ts['name'] or ls['name'], 'date': key[2], 'side': key[3],
                   'local': ls, 'ths': ts, 'why': [w for w, ok in (('数量', okq), ('金额', oka), ('价格', okp)) if not ok]}
            (matched if not rec['why'] else diff).append(rec)
        elif l:
            missing.append(snap(l))
        else:
            extra.append(snap(t))
    local_accs = [x for x in ((trades_tzzb().get('accounts') or [])) if isinstance(x, dict)]
    warnings = []
    conf = 'high'
    la = {str(x.get('id') or ''): str(x.get('name') or '') for x in local_accs}
    for a in stock:
        an = la.get(str(a['id']))
        if an is None:
            conf = 'low'
            warnings.append('同花顺账户 %s（%s%）不在本地流水快照的账户列表中，可能账户类型/归属错位' % (a['id'], a.get('name') or ''))
        elif an and a.get('name') and an != a.get('name'):
            conf = 'mid' if conf == 'high' else conf
            warnings.append('账户 %s 名称与本地不一致（同花顺「%s」/ 本地「%s」），按账户 ID 对齐' % (a['id'], a.get('name'), an))
    for fid in fund_skipped:
        warnings.append('基金账户 %s（%s）不在股票流水对账范围' % (fid.get('id'), fid.get('name') or ''))
    return {'ok': True, 'from': frm, 'to': to, 'generatedAt': time.strftime('%Y-%m-%d %H:%M:%S'),
            'accounts': [{'id': a['id'], 'name': a.get('name') or a['id'], 'group': a.get('group') or ''} for a in stock],
            'summary': {'local': len(loc), 'ths': len(ths), 'matched': len(matched), 'diff': len(diff),
                        'missing': len(missing), 'extra': len(extra)},
            'confidence': conf, 'warnings': warnings[:8],
            'items': {'diff': [snap_item(x) for x in diff[:40]], 'missing': missing[:40], 'extra': extra[:40],
                      'matched': [{'acc': x['acc'], 'code': x['code'], 'name': x['name'], 'date': x['date'],
                                   'side': x['side']} for x in matched[:20]]},
            'truncated': any(len(x) > 40 for x in (diff, missing, extra)),
            'readonly': True, 'chunks': mr.get('chunks'), 'chunkDays': mr.get('chunkDays')}


def snap_item(x):
    return {'acc': x['acc'], 'code': x['code'], 'name': x['name'], 'date': x['date'], 'side': x['side'],
            'why': x['why'], 'local': x['local'], 'ths': x['ths']}


def tzzb_api(p):
    """POST /api/tzzb：{op: accounts|fees|reconcile}；全程只读同花顺，不改本地账本。"""
    if not isinstance(p, dict):
        return {'ok': False, 'error': '请求不是有效 JSON 对象'}
    op = str(p.get('op') or '').strip()
    if op == 'accounts':
        r = _tzzb_accounts(force=True)
        if not r.get('ok'):
            return {'ok': False, 'error': r.get('error') or '同花顺账户读取失败'}
        return {'ok': True, 'accounts': r.get('accounts') or [], 'groups': r.get('groups') or {}}
    if op == 'fees':
        acc = str(p.get('account') or '').strip()
        if not acc:
            return {'ok': False, 'error': '缺少账户'}
        acc_r = _tzzb_accounts()
        if not acc_r.get('ok'):
            return {'ok': False, 'error': '同花顺费率未同步：' + (acc_r.get('error') or '账户读取失败')}
        acct = next((a for a in acc_r.get('accounts') or []
                     if str(a.get('id')) == acc and a.get('param') in ('fundKey', 'rzrqFundKey', 'manualId')), None)
        if not acct:
            return {'ok': False, 'error': '同花顺费率未同步：该账户不在同花顺股票账户列表'}
        today = datetime.date.today()
        frm = (today - datetime.timedelta(days=180)).isoformat()
        mr = _tzzb_money([{'id': acct['id'], 'name': acct.get('name') or acct['id'],
                           'param': acct['param'], 'group': acct.get('group') or ''}], frm, today.isoformat())
        if not mr.get('ok'):
            return {'ok': False, 'error': '同花顺费率未同步：' + (mr.get('error') or '流水读取失败')}
        f = _tzzb_fee_of(mr.get('rows') or [])
        if not f.get('ok'):
            return {'ok': False, 'error': '同花顺费率未同步：' + (f.get('error') or '无可用字段'),
                    'note': f.get('note') or '', 'samples': f.get('samples') or 0}
        return {'ok': True, 'account': acc, 'name': acct.get('name') or acc, 'fees': f['fees'],
                'note': f.get('note') or '', 'samples': f.get('samples') or 0,
                'range': [frm, today.isoformat()]}
    if op == 'reconcile':
        frm = str(p.get('from') or '').strip()
        to = str(p.get('to') or '').strip()
        if not frm or not to:
            local, _err = _tzzb_local_days()
            if local:
                to = max(x['date'] for x in local if x['date'])
                d1 = datetime.date.fromisoformat(to)
                frm = (d1 - datetime.timedelta(days=29)).isoformat()
            else:
                to = datetime.date.today().isoformat()
                frm = (datetime.date.today() - datetime.timedelta(days=6)).isoformat()
        return _tzzb_reconcile(frm, to, str(p.get('account') or '').strip())
    return {'ok': False, 'error': '未知操作：%s' % (op or '(空)')}


def holdings_scan(force=False):
    """扫描持仓目录，解析最新那个文件；结果按 (路径, mtime, 大小) 缓存。

    这样「投资账本网页端导出数据文件 → 丢进 holdings 文件夹」就等于连上了：
    页面每 30 秒轮询一次，导出一次，持仓自动更新，不需要再点导入。"""
    try:
        os.makedirs(HOLD_DIR, exist_ok=True)
    except OSError:
        pass
    # 「投资账本」MCP 的快照优先：那是真实的账户持仓（多账户已合并），
    # 目录里的 xlsx / csv 只是导出文件的兜底。
    snap = holdings_tzzb()
    if snap:
        return snap
    files = _hold_files()
    if not files:
        return {'ok': True, 'rows': [], 'total': None, 'dir': HOLD_DIR, 'file': '',
                'at': '', 'n': 0, 'others': [],
                'hint': '把「投资账本」导出的 xlsx / csv 放进这个文件夹，页面会自动同步'}
    p = files[0]
    try:
        st = os.stat(p)
    except OSError:
        st = None
    key = (p, st.st_mtime if st else 0, st.st_size if st else 0)
    if not force and _hold_cache.get('key') == key and _hold_cache.get('data'):
        return _hold_cache['data']
    at = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)) if st else ''
    try:
        with open(p, 'rb') as f:
            raw = f.read()
        rows, total, sheet = parse_holdings_any(raw, p)
        data = {'ok': True, 'rows': rows, 'total': total, 'sheet': sheet,
                'dir': HOLD_DIR, 'srcDir': os.path.dirname(p), 'path': p,
                'file': os.path.basename(p), 'at': at, 'n': len(rows),
                'others': [os.path.basename(x) for x in files[1:6]]}
    except Exception as e:
        data = {'ok': False, 'error': str(e), 'dir': HOLD_DIR, 'srcDir': os.path.dirname(p),
                'path': p, 'file': os.path.basename(p),
                'at': at, 'rows': [], 'n': 0, 'others': [os.path.basename(x) for x in files[1:6]]}
    _hold_cache['key'], _hold_cache['data'] = key, data
    return data


def _origin_ok(origin):
    """CORS 白名单：只放行本机 / 内网来源，公网网页（含 sandbox iframe 的 Origin: null）一律不给头。

    以前对所有响应都回 Access-Control-Allow-Origin: *，任何网页都能用一行 fetch 把持仓和
    成交明细读走。现在同源页面（http://127.0.0.1:PORT）本来就不需要 CORS，跨源只留
    「局域网内自己人」这一档，够「手机页面切回本地版」用，公网站点读不到响应。
    """
    try:
        u = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    if u.scheme not in ('http', 'https') or not u.hostname:
        return False
    host = u.hostname.split('%')[0].lower()
    if host in ('localhost', '127.0.0.1', '::1'):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _host_ok(host):
    """防 DNS rebinding：Host 只允许本机地址或本机 Tailscale 证书中的域名。

    LAN 模式必须允许手机通过本机局域网 IP 访问；但不能接受任意 Host，
    否则恶意域名解析到本机 IP 时，浏览器可能把它当作同源页面读取本地 API。
    """
    h = (host or '').strip().lower()
    if not h:
        return False
    if h.startswith('['):                       # [IPv6]:8443
        h = h[1:].split(']', 1)[0]
    elif h.count(':') == 1:                     # IPv4:8443 或 hostname:8443
        h = h.rsplit(':', 1)[0]
    h = h.rstrip('.')
    if h in ('localhost', '127.0.0.1', '::1'):
        return True
    try:
        ip = ipaddress.ip_address(h.split('%')[0])
        if ip.is_loopback:
            return True
        local_ips = set(_LOCAL_IPS)
        try:
            local_ips.update(_cur_lan_ips())
        except Exception:
            pass
        return str(ip) in local_ips
    except ValueError:
        try:
            return h in _ts_san_names(os.path.join(CERT_DIR, 'tailscale.crt'))
        except Exception:
            return False


def _safe_rel(base, rel):
    """把 URL 路径解析成 base 内的真实文件路径；越界 / 不存在 / 不该外发返回 None。

    不能用 str.startswith 判越界：E:\\chan-kline-app2\\x 同样以 E:\\chan-kline-app 开头，
    兄弟目录会被当成站内文件读出去。commonpath 才是按路径层级比。
    另外，站内只需要页面资源；账本（holdings/*.xlsx）、脚本、日志一律不往外发——
    默认只听回环时无所谓，KLINE_LAN=1 时这几条才是真正把账本挡住的那一道。
    """
    parts = [p for p in rel.replace('\\', '/').split('/') if p not in ('', '.')]
    if not parts or any(p == '..' or p.endswith(':') for p in parts):
        return None
    if parts[0].lower() in _DENY_DIRS:
        return None
    if os.path.splitext(parts[-1])[1].lower() in _DENY_EXT:
        return None
    full = os.path.abspath(os.path.join(base, *parts))
    try:
        if os.path.commonpath([base, full]) != base:
            return None
    except ValueError:                          # 不同盘符
        return None
    return full if os.path.isfile(full) else None


_TLS_LAST = {'ts': 0.0, 'ip': '', 'path': ''}
_TLS_FAIL_LOG = {'t': 0.0}


def _local_ip_set():
    """本机的所有 IPv4 / IPv6（含回环）。用来把「自己访问自己」从 https 记录里剔掉——
    否则我在电脑上测一次，页面就会以为手机已经装好证书了。

    注意 v6 也要收：这台机子有公网 IPv6，本机浏览器会优先走 v6，
    只按 v4 过滤的话，自测那一次就会被当成「手机访问过」，把用户骗了。"""
    ips = {'127.0.0.1', '::1'}
    for fam in (socket.AF_INET, socket.AF_INET6):
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, fam):
                ips.add((info[4][0] or '').split('%')[0])
        except Exception:
            pass
    try:
        # 不发包，只为让内核选出默认出站的网卡地址（多网卡时 getaddrinfo 未必给全）
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('8.8.8.8', 80))
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        try:
            s.connect(('2001:4860:4860::8888', 80))
            ips.add(s.getsockname()[0].split('%')[0])
        finally:
            s.close()
    except Exception:
        pass
    ips.discard('')
    return ips


_LOCAL_IPS = _local_ip_set()


def _note_tls(handler):
    """记一笔「谁成功用 https 打开了服务」。

    /setup 页面上那个「证书是否生效」的判据有两个：浏览器里试探性地 fetch 一次 https
    （受同源策略/本地网络限制影响，可能测不出来），以及**真的有人用 https 把服务访问通了**。
    后者由这里记：只统计 TLS 连接、且排除本机自己的 IP——本机自测永远成功，手机才是要看的那一头。
    """
    try:
        if not isinstance(handler.connection, ssl.SSLSocket):
            return
        ip = (handler.client_address or [''])[0]
        if not ip or ip in _LOCAL_IPS:
            return
        _TLS_LAST['ts'] = time.time()
        _TLS_LAST['ip'] = ip
        _TLS_LAST['path'] = handler.path[:60]
    except Exception:
        pass


def _fp_sha256(der):
    h = hashlib.sha256(der).hexdigest().upper()
    return ':'.join(h[i:i + 2] for i in range(0, len(h), 2))


def _cert_info(path):
    """读一张 PEM 证书的 subject / SAN / notAfter（读不到就返回 {}）。"""
    try:
        d = ssl._ssl._test_decode_cert(path)
    except Exception:
        return {}
    sub = dict(x[0] for x in d.get('subject', ()))
    return {
        'subject': sub.get('commonName', ''),
        'san': [v for _k, v in d.get('subjectAltName', ()) if _k == 'DNS'],
        'until': d.get('notAfter', ''),
        '_epoch': d.get('notAfter_epoch'),
    }


def _cert_days_left(path):
    """证书还剩几天。Python 3.13 才给 notAfter_epoch，老版本回落到 ssl.cert_time_to_seconds。"""
    d = ssl._ssl._test_decode_cert(path)
    ts = d.get('notAfter_epoch')
    if ts is None:
        ts = ssl.cert_time_to_seconds(d.get('notAfter', ''))
    return int((ts - time.time()) // 86400)


def _ts_san_names(path):
    """Tailscale 真证书里签过的域名集合（SNI 只对这些名字换证）。"""
    return set(n.lower().rstrip('.') for n in _cert_info(path).get('san', []) if n)


def cert_report():
    """给 /setup 用的证书体检数据：CA 指纹（手机上装的对不对，拿这个比）、
    服务器证书里的 IP 列表（换过网段就会对不上）、Tailscale 真证书的到期天数、
    以及最近一次 https 成功访问的时间。"""
    out = {'ca_fp': '', 'ca_subject': '', 'ca_until': '',
           'srv_san': [], 'srv_until': '', 'srv_subject': '',
           'ts_on': False, 'ts_san': [], 'ts_subject': '', 'ts_until': '',
           'ts_days': None, 'ts_warn': False,
           'tls_last': None, 'tls_age': None, 'tls_ip': '', 'tls_path': ''}
    ts_crt = os.path.join(CERT_DIR, 'tailscale.crt')
    if os.path.isfile(ts_crt):
        ti = _cert_info(ts_crt)
        if ti:
            out['ts_on'] = True
            out['ts_subject'] = ti.get('subject', '')
            out['ts_san'] = ti.get('san', [])
            out['ts_until'] = ti.get('until', '')
            try:
                out['ts_days'] = _cert_days_left(ts_crt)
                out['ts_warn'] = out['ts_days'] < 14
            except Exception as e:
                out['ts_error'] = str(e)
    try:
        with open(os.path.join(CERT_DIR, 'ca.crt'), 'rb') as f:
            der = ssl.PEM_cert_to_DER_cert(f.read().decode('ascii'))
        out['ca_fp'] = _fp_sha256(der)
    except Exception as e:
        out['ca_error'] = str(e)
    try:
        d = ssl._ssl._test_decode_cert(os.path.join(CERT_DIR, 'server.crt'))
        out['srv_subject'] = dict(x[0] for x in d.get('subject', ())).get('commonName', '')
        out['srv_san'] = [v for _k, v in d.get('subjectAltName', ())]
        out['srv_until'] = d.get('notAfter', '')
        ca = ssl._ssl._test_decode_cert(os.path.join(CERT_DIR, 'ca.crt'))
        out['ca_subject'] = dict(x[0] for x in ca.get('subject', ())).get('commonName', '')
        out['ca_until'] = ca.get('notAfter', '')
    except Exception as e:
        out['srv_error'] = str(e)
    if _TLS_LAST['ts']:
        out['tls_last'] = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(_TLS_LAST['ts']))
        out['tls_age'] = int(time.time() - _TLS_LAST['ts'])
        out['tls_ip'] = _TLS_LAST['ip']
        out['tls_path'] = _TLS_LAST['path']
    return out


def _boot_log(msg):
    """启动自检/重签提示：有控制台就打印（服务 bat 会重定向进 server.log），pythonw 无 stdout 时直接落盘。"""
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
            return
    except Exception:
        pass
    try:
        with open(os.path.join(BASE_DIR, 'tools', 'server.log'), 'a', encoding='utf-8') as f:
            f.write(time.strftime('[%Y-%m-%d %H:%M:%S] ') + msg + '\n')
    except Exception:
        pass


def _fatal(msg):
    """致命启动错误：明确报错 + 落盘日志 + 非零退出，不再静默空转。"""
    line = '[kline][FATAL] ' + msg
    try:
        if sys.stdout is None:
            with open(os.path.join(BASE_DIR, 'tools', 'server.log'), 'a', encoding='utf-8') as f:
                f.write(time.strftime('[%Y-%m-%d %H:%M:%S] ') + line + '\n')
        else:
            print(line, flush=True)
    except Exception:
        pass
    sys.exit(1)


def _tls_fail_log(client_address, err):
    """TLS 握手/连接异常不再静默丢弃：限频打一行（手机 ERR_FAILED 常见于握手被断开）。"""
    now = time.time()
    if now - _TLS_FAIL_LOG.get('t', 0.0) < 3:
        return
    _TLS_FAIL_LOG['t'] = now
    ip = (client_address or ('?', 0))[0]
    _boot_log('[kline][tls] 握手/连接失败 %s: %s' % (ip, str(err).splitlines()[0][:160]))


def _cert_san_ips(crt):
    """服务器证书 SAN 里的 IP 集合（读不到返回空集）。"""
    try:
        d = ssl._ssl._test_decode_cert(crt)
        return {v for k, v in d.get('subjectAltName', ()) if k in ('IP Address', 'IP')}
    except Exception:
        return set()


def _cur_lan_ips():
    """当前本机局域网 IPv4（主出站地址排最前；跳过回环/169.254 链路本地）。"""
    ips = []
    try:
        mc = _cert_mod()
        ips = [ip for ip in mc.local_ips() if not ip.startswith(('127.', '169.254.'))]
    except Exception:
        pass
    primary = ''
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('8.8.8.8', 80))
            primary = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        pass
    if primary and not primary.startswith(('127.', '169.254.')):
        ips = [primary] + [ip for ip in ips if ip != primary]
    return list(dict.fromkeys(ips))


def _cert_mod():
    """复用 tools/make_cert.py 的本机 IP 收集口径（保证 SAN 检查与重签结果一致）。"""
    p = os.path.join(BASE_DIR, 'tools', 'make_cert.py')
    spec = importlib.util.spec_from_file_location('_kline_make_cert', p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _ensure_server_cert():
    """启动前检查 server.crt：缺文件 / 14 天内到期 / SAN 不含当前局域网 IP → 自动 --srv-only 重签。

    只重签服务器证书，CA 不动（手机装过的 ca.crt 继续有效）。返回说明串（无需处理为空串）。"""
    crt = os.path.join(CERT_DIR, 'server.crt')
    key = os.path.join(CERT_DIR, 'server.key')
    ca_crt = os.path.join(CERT_DIR, 'ca.crt')
    ca_key = os.path.join(CERT_DIR, 'ca.key')
    has_srv = os.path.isfile(crt) and os.path.isfile(key)
    has_ca = os.path.isfile(ca_crt) and os.path.isfile(ca_key)
    need, why = False, ''
    try:
        cur = _cur_lan_ips() if not LOCAL_ONLY else []
    except Exception:
        cur = []
    if not (has_srv and has_ca):
        need, why = True, '缺证书文件（生成本地 CA + 服务器证书）'
    elif has_srv:
        san = _cert_san_ips(crt)
        missing = sorted(ip for ip in cur if ip not in san)
        try:
            days = _cert_days_left(crt)
        except Exception:
            days = None
        if days is not None and days < 14:
            need, why = True, '服务器证书仅剩 %d 天' % days
        elif missing:
            need, why = True, '服务器证书 SAN 缺当前 IP：' + ', '.join(missing)
    if not need:
        try:
            return _cert_mod().ensure_ca_trusted()
        except Exception as e:
            return '[证书] 检查本地 CA 是否受信任失败：%s' % str(e).splitlines()[0][:160]
    script = os.path.join(BASE_DIR, 'tools', 'make_cert.py')
    args = [sys.executable, script] + (['--srv-only'] if (has_srv and has_ca) else [])
    try:
        p = subprocess.run(args, cwd=BASE_DIR, capture_output=True, text=True, timeout=90)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or ('exit %d' % p.returncode)).strip()[:200])
    except Exception as e:
        return ('[证书] %s；自动重签失败：%s —— 请手动运行 python tools\\make_cert.py %s'
                % (why, str(e).splitlines()[0][:160], '--srv-only' if (has_srv and has_ca) else ''))
    still = [ip for ip in cur if ip not in _cert_san_ips(crt)]
    note = '[证书] %s → 已自动重签服务器证书（CA 不变，手机不用重装 CA）' % why
    if still:
        note += '；SAN 仍缺：' + ', '.join(still)
    note += '；手机主屏幕图标若指向旧 IP，请用新地址重新「添加到主屏幕」'
    try:
        tnote = _cert_mod().ensure_ca_trusted()
        if tnote:
            note += '\n' + tnote
    except Exception as e:
        note += '\n[证书] 检查本地 CA 是否受信任失败：%s' % str(e).splitlines()[0][:160]
    return note


def _https_health(host, port, timeout=1.5):
    """用本地 CA 校验证书链 + SAN 真连一次 /api/version。返回 (ok, 说明文本)。"""
    import http.client
    ca = os.path.join(CERT_DIR, 'ca.crt')
    try:
        ctx = ssl.create_default_context(cafile=ca)
        c = http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout)
        try:
            hd = ('[' + host + ']') if ':' in host else host
            c.request('GET', '/api/version', headers={'Host': '%s:%d' % (hd, port), 'Connection': 'close'})
            r = c.getresponse()
            body = r.read()
            ok = r.status == 200 and b'build' in body
            return ok, '%d %s（TLS/证书 SAN 校验通过）' % (r.status, 'OK' if ok else '响应异常')
        finally:
            try: c.close()
            except Exception: pass
    except Exception as e:
        return False, '失败：%s' % str(e).splitlines()[0][:120]


def _fw_rule_for(port):
    """查 Windows 防火墙是否有放行 TCP <port> 的启用入站允许规则。返回 (state, detail)。"""
    if os.name != 'nt':
        return 'na', ''
    ps = ("$r = Get-NetFirewallPortFilter -Protocol TCP -ErrorAction Stop | Where-Object {$_.LocalPort -eq '%d'} "
          "| Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object {$_.Enabled -eq 'True' -and "
          "$_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow'} | Select-Object -First 1 -ExpandProperty DisplayName; "
          "if ($r) { $r } else { '__NONE__' }") % port
    try:
        out = subprocess.run(['powershell', '-NoProfile', '-Command', ps],
                             capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return 'unknown', (out.stderr or '').strip()[:120]
        lines = [l.strip() for l in (out.stdout or '').splitlines() if l.strip()]
        name = lines[-1] if lines else ''
        if not name or name == '__NONE__':
            return 'none', ''
        return 'allow', name
    except Exception as e:
        return 'unknown', str(e)[:120]


def _print_urls():
    """--lan-urls：只打印当前访问地址（按此刻网卡地址现算，不沿用旧 IP）。"""
    # 全 ASCII：启动脚本（GBK 控制台）会直接打印这段，中文会乱码
    print('local     https://127.0.0.1:%d/kline.html' % TLS_PORT)
    if LOCAL_ONLY:
        print('remote    disabled (KLINE_LAN=0, local only)')
        return
    for ip in _cur_lan_ips():
        print('lan       https://%s:%d/kline.html' % (ip, TLS_PORT))
    has_remote = False
    try:
        ts_crt = os.path.join(CERT_DIR, 'tailscale.crt')
        if os.path.isfile(ts_crt):
            for n in sorted(n for n in _ts_san_names(ts_crt) if n.endswith('.ts.net')):
                print('remote    https://%s:%d/kline.html' % (n, TLS_PORT))
                has_remote = True
    except Exception:
        pass
    if not has_remote:
        print('remote    not configured (missing tools/certs/tailscale.crt; run tools\\renew-cert.bat after Tailscale login)')


def _startup_report(port, http_lan_port=0):
    """启动自检：打印当前所有可用 URL + 本机/局域网 HTTPS 实测（校验证书与 SAN）+ 防火墙/同网段提示。"""
    _boot_log('[kline] 监听：%s:%d（%s）'
          % ('127.0.0.1' if LOCAL_ONLY else '0.0.0.0', port,
             '仅本机回环 KLINE_LAN=0' if LOCAL_ONLY else '局域网可达；KLINE_LAN=0 可收回仅本机'))
    urls = [('本机测试', '127.0.0.1', 'https://127.0.0.1:%d/kline.html' % port)]
    lan_ips = _cur_lan_ips() if not LOCAL_ONLY else []
    for i, ip in enumerate(lan_ips):
        urls.append(('局域网' + ('(推荐)' if i == 0 else ''), ip, 'https://%s:%d/kline.html' % (ip, port)))
    try:
        ts_crt = os.path.join(CERT_DIR, 'tailscale.crt')
        if os.path.isfile(ts_crt):
            for n in sorted(n for n in _ts_san_names(ts_crt) if n.endswith('.ts.net')):
                urls.append(('Tailscale', '', 'https://%s:%d/kline.html' % (n, port)))
    except Exception:
        pass
    if LOCAL_ONLY:
        _boot_log('[kline] 远程     已关闭（KLINE_LAN=0 仅本机回环）')
    elif not any(label == 'Tailscale' for label, _, _ in urls):
        _boot_log('[kline] 远程     未配置（缺 tools/certs/tailscale.crt；Tailscale 登录后跑 tools\\renew-cert.bat）')
    bad = 0
    primary = lan_ips[0] if lan_ips else ''
    for label, host, url in urls:
        if host:
            ok, msg = _https_health(host, port)
            # VPN / 虚拟网卡上的地址连自己都不通，属于正常现象；只有推荐地址和回环失败才算故障
            if not ok:
                if host in ('127.0.0.1', primary):
                    bad += 1
                else:
                    msg = '该网卡不可达（VPN/虚拟网卡，忽略）'
            _boot_log('[kline] %-12s %s  [健康检查 %s]' % (label, url, msg))
        else:
            _boot_log('[kline] %-12s %s  （需手机登录同一 Tailscale）' % (label, url))
    if not LOCAL_ONLY:
        miss = [ip for ip in lan_ips if ip not in _cert_san_ips(os.path.join(CERT_DIR, 'server.crt'))]
        if miss:
            _boot_log('[kline] 警告：服务器证书 SAN 未覆盖当前 IP：%s（安卓会报证书错误）；'
                  '跑 python tools\\make_cert.py --srv-only' % ', '.join(miss))
    if http_lan_port:
        first = (lan_ips or ['127.0.0.1'])[0]
        _boot_log('[kline] 明文 HTTP 回退已开（KLINE_HTTP_LAN=1，仅排障）：http://%s:%d/kline.html（PWA/装应用仍需 HTTPS）'
              % (first, http_lan_port))
    else:
        _boot_log('[kline] 排障备选：KLINE_HTTP_LAN=1 启动可临时开明文 http://<IP>:%d/kline.html（默认关闭，HTTPS 不变）'
              % PORT)
    st, detail = _fw_rule_for(port)
    if st == 'allow':
        _boot_log('[kline] 防火墙：已有入站放行规则「%s」' % detail)
    else:
        _boot_log('[kline] 防火墙：未检测到放行 TCP %d 的入站允许规则%s；手机连不上时用管理员 PowerShell 放行（不要关防火墙）：'
              % (port, ('（检测失败：%s）' % detail) if (st != 'none' and detail) else ''))
        _boot_log('        New-NetFirewallRule -DisplayName "kline-lan %d" -Direction Inbound -Protocol TCP '
              '-LocalPort %d -Action Allow -Profile Private,Domain' % (port, port))
        _boot_log('        或 netsh advfirewall firewall add rule name="kline-lan %d" dir=in action=allow '
              'protocol=TCP localport=%d profile=private,domain' % (port, port))
    _boot_log('[kline] 手机打不开时依次确认：① 手机与电脑同一 Wi-Fi/网段（别用 5G 流量访问 192.168.x）'
          ' ② Windows 该网络为「专用网络」 ③ 防火墙放行 %d ④ 不要用旧 IP 的主屏幕图标（用上面当前地址）'
          ' ⑤ 若仍报错可在电脑上先测本机测试 URL' % port)
    if bad:
        _boot_log('[kline] 注意：%d 个关键地址自检失败，请查 netstat -ano | findstr :%d 与防火墙' % (bad, port))


_SETUP_TPL = r'''<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0e14">
<title>手机装应用 · 缠论K线</title>
<style>
:root{--bg:#0b0e14;--card:#141821;--line:#232a36;--txt:#e7eaf0;--dim:#8b95a7;
  --blue:#4c8dff;--ok:#3ddc97;--bad:#ff6b6b;--warn:#f0b429}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;padding:0 0 28px;background:var(--bg);color:var(--txt);
  font:15px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
header{padding:20px 16px 14px;border-bottom:1px solid var(--line);background:#0e121a}
h1{margin:0 0 6px;font-size:19px;letter-spacing:.2px}
header p{margin:0;font-size:13px;color:var(--dim)}
main{padding:12px 12px 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin:10px 0}
h2{display:flex;align-items:center;gap:9px;margin:0 0 10px;font-size:16px}
h2 em{flex:none;width:22px;height:22px;border-radius:50%;background:var(--blue);color:#fff;
  font-size:12.5px;font-style:normal;display:flex;align-items:center;justify-content:center}
p{margin:8px 0}
.tip{font-size:12.5px;color:var(--dim)}
.strong{color:var(--txt);font-weight:600;margin-top:12px}
ol,ul{margin:6px 0 0;padding-left:20px}
li{margin:5px 0;font-size:13.5px}
code{background:#1d2330;border:1px solid var(--line);border-radius:4px;padding:1px 5px;
  font-size:12px;word-break:break-all}
.btn{display:block;text-align:center;text-decoration:none;padding:12px 14px;margin:10px 0 4px;
  border-radius:10px;background:#1b2130;border:1px solid #2b3444;color:var(--txt);font-size:15px}
.btn.primary{background:var(--blue);border-color:var(--blue);color:#fff;font-weight:600}
.btn.ghost{background:transparent;border-color:#2b3444;color:var(--dim);font-size:13.5px}
.row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:5px 0;font-size:13.5px}
.row>span:first-child{flex:1 1 auto;min-width:0}
.row>.badge{flex:0 0 auto;max-width:58%;text-align:right}
.badge{flex:none;font-size:12px;padding:2px 9px;border-radius:20px;border:1px solid var(--line);color:var(--dim)}
.badge.ok{color:var(--ok);border-color:rgba(61,220,151,.45);background:rgba(61,220,151,.1)}
.badge.bad{color:var(--bad);border-color:rgba(255,107,107,.45);background:rgba(255,107,107,.1)}
.badge.wait{color:var(--warn)}
/* 自带浏览器提示条：黄色描边，压在最上面，别让人一路翻到第 3 步才发现白装 */
.card.uabanner{border-color:rgba(240,180,41,.55);background:linear-gradient(180deg,rgba(240,180,41,.10),rgba(240,180,41,.02))}
.card.uabanner h2{color:#f7c948}
.card.uabanner h2 em{background:#f0b429;color:#1a1300}
.card.uabanner p{margin:7px 0}
details{margin-top:10px;border-top:1px dashed var(--line);padding-top:8px}
summary{cursor:pointer;font-size:13px;color:var(--dim);outline:none}
details p{font-size:13px;color:var(--dim)}
.url{display:block;font-family:ui-monospace,Consolas,monospace;font-size:12.5px;
  background:#1d2330;border:1px solid var(--line);border-radius:8px;padding:9px 10px;
  word-break:break-all;color:var(--txt)}
.fp{display:block;font-family:ui-monospace,Consolas,monospace;font-size:11px;
  color:#9aa6b8;word-break:break-all;margin:3px 0}
table.triage{width:100%;border-collapse:collapse;margin:8px 0 2px;font-size:12px}
table.triage th{text-align:left;color:var(--dim);font-weight:500;padding:5px 6px;border-bottom:1px solid var(--line)}
table.triage td{padding:6px;border-bottom:1px solid #1b212c;vertical-align:top;line-height:1.5}
table.triage td:first-child{font-family:ui-monospace,Consolas,monospace;font-size:10.5px;color:#ffb0b0;width:40%}
table.triage td:last-child{color:#b9c3d3;width:28%}
/* 手机上三列会把「说明」挤成竖排单字，直接改成堆叠：错误码一行、说明一行、怎么办一行 */
@media (max-width:520px){
  table.triage{display:block}
  table.triage tbody{display:block}
  table.triage tr{display:block;border-top:1px solid #1b212c;padding:9px 0 3px}
  table.triage tr:first-child{display:none}
  table.triage td{display:block;width:auto!important;border:0;padding:2px 0}
  table.triage td:first-child{margin-bottom:2px}
  table.triage td:nth-child(2)::before{content:"说明：";color:#6b7688}
  table.triage td:nth-child(3)::before{content:"怎么办：";color:#6b7688}
  table.triage td:nth-child(3){margin-top:2px}
}
.foot{text-align:center;font-size:11.5px;color:#5c6678;margin-top:16px}
</style>
</head>
<body>
<header>
  <h1>把「缠论K线」装到手机桌面</h1>
  <p>@@HEADNOTE@@</p>
</header>
<main>
@@UABANNER@@

<section class="card">
  <div class="row"><span>服务器（本页所在端口 @@SP@@）</span><b class="badge wait" id="s1">检查中…</b></div>
  <div class="row"><span>证书（https @@SP@@）</span><b class="badge wait" id="s2">检查中…</b></div>
  <div class="row"><span>手机上次用 https 访问</span><b class="badge wait" id="s3">—</b></div>
  <p class="tip" id="hint"></p>
  <details>
    <summary>本机证书指纹（核对手机上装的是不是这张）</summary>
    <p id="certmeta" class="tip">读取中…</p>
  </details>
</section>

<section class="card">
  <h2><em>1</em>下载证书</h2>
  <a class="btn primary" href="/ca.crt">下载 CA 证书（chan-kline-ca.crt）</a>
  <p class="tip">点完会存到手机的「文件 / 下载」里。Chrome 里可在右上角「下载内容」找到它。</p>
</section>

<section class="card">
  <h2><em>2</em>安装证书</h2>
  <p class="strong">小米 / Redmi（HyperOS、MIUI 都适用）</p>
  <ol>
    <li>打开「设置」，直接在最上面的<b>搜索框输入「证书」</b>，点结果里的「安装证书」或「从存储设备安装」。<br>
      <span class="tip">不用搜索的话，路径是：设置 → 隐私与安全 → 系统安全 → 加密与凭据 → 安装证书。</span></li>
    <li>类型选 <b>CA 证书</b>（不是「VPN 和应用用户证书」），弹警告点 <b>仍然安装</b>。</li>
    <li>在「最近 / 下载」里选刚存下的 <code>chan-kline-ca.crt</code>，确认安装。</li>
  </ol>
  <p class="strong">其他安卓（原生、三星、OPPO、vivo、荣耀）</p>
  <ol>
    <li>设置 → 安全（或「密码与安全」）→ 更多安全设置 → <b>加密与凭据</b> → 安装证书 → <b>CA 证书</b>。</li>
    <li>同样选 <code>chan-kline-ca.crt</code>，警告页点「仍然安装」。</li>
  </ol>
  <p class="tip">前提：手机得先设过锁屏密码或图案，否则系统会先让你设一个（这是安卓的硬规定）。
    装完想确认有没有成功：设置里搜「受信任的凭据」→ 切到<b>「用户」</b>标签，能看到 <code>chan-kline-local-ca</code> 就成了。</p>
  <details>
    <summary>找不到「安装证书」这一项？</summary>
    <p>1）HyperOS 3 把它挪到了「隐私与安全 → 系统安全」下，设置首页看不到；用顶部搜索最快。<br>
       2）个别机型要在「文件管理」里直接点那个 .crt 文件，系统会自动弹出「安装证书」界面。<br>
       3）如果是「工作资料 / 分身空间」里的浏览器，证书要装在同一个空间里才生效。<br>
       4）<b>装完必须彻底关掉 Chrome 再打开</b>（从最近任务里划掉），已经开着的 Chrome 不会立刻重载信任库。</p>
  </details>
</section>

<section class="card">
  <h2><em>3</em>验证并打开</h2>
  <a class="btn primary" id="gohttps" href="@@HTTPS@@">打开 https 版（能看见 K 线=证书没问题）</a>
  <p class="tip">还弹「您的连接不是私密连接」，就按下面这张表对一下浏览器报的错（Chrome 错误页最后一行就是错误码）：</p>
  <table class="triage">
    <tr><th>浏览器提示</th><th>说明</th><th>怎么办</th></tr>
    <tr><td>NET::ERR_CERT_AUTHORITY_INVALID</td><td>手机没信任这张 CA，或装成了「VPN 和应用用户证书」</td><td>重装成 <b>CA 证书</b>；装完<b>彻底关掉 Chrome 再打开</b>（运行中的 Chrome 不会立刻重载信任库）</td></tr>
    <tr><td>NET::ERR_CERT_COMMON_NAME_INVALID</td><td>证书里没有当前这个 IP（换过网段/换过路由器）</td><td>电脑上跑 <code>python tools/make_cert.py --force</code>，手机重装新证书</td></tr>
    <tr><td>无法访问此网站 / ERR_CONNECTION_REFUSED / ERR_CONNECTION_TIMED_OUT</td><td>根本没连到电脑，跟证书无关</td><td>同一个 Wi-Fi？电脑没睡眠？服务在跑？防火墙放行 8443？</td></tr>
    <tr><td>页面能打开，只是上面显示「没测到」</td><td>只是这一行探测被浏览器的本地网络限制拦了</td><td>忽略，直接去第 4 步装图标</td></tr>
  </table>
</section>

<section class="card">
  <h2><em>4</em>修好桌面那个图标</h2>
  <ol>
    <li><b>长按桌面那个打不开的图标 → 卸载 / 移除。</b>它记录的是旧的 https 地址，证书没装好之前它永远打不开。</li>
    <li>用 Chrome 打开上面那个 https 版，右上角「⋮」→ <b>安装应用 / 添加到主屏幕</b>。</li>
    <li>这次装出来的图标全屏、无地址栏，证书也已被信任，点开就能直接用。</li>
  </ol>
</section>

<section class="card">
  <h2><em>·</em>打不开时：第一次怎么跳过警告</h2>
  <p class="tip">现在对外只开 https 一个口（明文 http 已收回，只在电脑本机用）。所以在这台手机信任证书之前，
    打开 https 一定会先看到「您的连接不是私密连接 / 该网站的安全证书有问题」——这是正常的，按下面走一次就好。</p>
  <ol>
    <li>看到警告页 → 点 <b>「高级」</b>（小米浏览器是「继续访问」）→ <b>「继续前往 @@H@@（不安全）」</b>。</li>
    <li>如果点了没反应或找不到「高级」，就在警告页上直接敲这 11 个字母：<code>thisisunsafe</code>
      （页面上没有输入框，直接敲，敲完会自动放行）。</li>
    <li>进来之后按上面第 1、2 步装 CA，再回来刷新这一页——警告就不会再出现了。</li>
  </ol>
  <p class="tip">注意：自带浏览器（小米/OPPO/vivo/华为）即使装了 CA 也会一直警告，那是它不读用户证书，
    不是没装好；那种情况只能换 Chrome。</p>
  @@V6ROW@@
</section>

<p class="foot">地址里的 @@H@@ 是这台电脑在局域网里的 IP。换了网络（比如连了别的路由器）要重新生成证书：<br>
在电脑上跑 python tools/make_cert.py --srv-only（CA 不变，手机不用重装）<br>
IP 也变了的话再跑 python tools/make_cert.py --force，手机重装一次 CA。</p>

</main>
<script>
(function(){
  var hint = document.getElementById('hint');
  var meta = document.getElementById('certmeta');
  var CERT = null;
  var OEM = @@OEMFLAG@@;

  function badge(id, cls, txt){
    var el = document.getElementById(id);
    if(!el) return;
    el.className = 'badge ' + cls;
    el.textContent = txt;
  }

  fetch(location.origin + '/api/version', {cache:'no-store'})
    .then(function(r){ return r.json(); })
    .then(function(){ badge('s1','ok','可达'); })
    .catch(function(){ badge('s1','bad','不可达'); });

  // 本机证书信息：CA 指纹给用户去手机上比对；tls_age 是「上次真的有人用 https 访问成功」，
  // 它比浏览器里的探测可靠——探测会被本地网络访问限制、混合内容这些策略挡掉，误报「没测到」。
  fetch(location.origin + '/api/cert', {cache:'no-store'})
    .then(function(r){ return r.json(); })
    .then(function(c){
      CERT = c;
      var rows = [];
      if(c.ca_subject || c.ca_fp){
        rows.push('CA：' + (c.ca_subject || '?') + '（有效期至 ' + (c.ca_until || '?') + '）');
        rows.push('CA 指纹 SHA-256：' + (c.ca_fp || '?'));
      }
      if(c.srv_san && c.srv_san.length) rows.push('服务器证书包含的地址：' + c.srv_san.join('、'));
      if(c.srv_until) rows.push('服务器证书有效期至：' + c.srv_until);
      // Tailscale 真证书（只有域名访问才用）：90 天一张，不自动续，所以要显式报剩几天
      if(c.ts_on){
        rows.push('Tailscale 真证书：' + ((c.ts_san && c.ts_san.length) ? c.ts_san.join('、') : '?')
          + '，剩 ' + ((c.ts_days === null || c.ts_days === undefined) ? '?' : c.ts_days) + ' 天'
          + (c.ts_warn ? '（快到期了，电脑上跑 tools\\renew-cert.bat）' : ''));
      }
      meta.innerHTML = rows.length
        ? rows.map(function(t){ return '<span class="fp">' + t + '</span>'; }).join('')
        : '读不到证书文件（tools/certs 里没有 ca.crt / server.crt？）';
      if(c.tls_age === null || c.tls_age === undefined){
        badge('s3','wait','还没有过');
      } else if(c.tls_age < 600){
        badge('s3','ok','刚刚');
      } else {
        badge('s3','wait', c.tls_last);
      }
      // 已经有别的设备成功用 https 访问过 → 证书这件事其实已经解决了
      if(c.tls_age !== null && c.tls_age !== undefined && c.tls_age < 600){
        badge('s2','ok','已生效');
        badge('s3','ok','刚刚');
        hint.textContent = '证书已经生效：刚才有一台设备（' + (c.tls_ip || '?') + '）用 https 打开了页面。'
          + '直接去第 3 步装应用。';
      }
    })
    .catch(function(){ meta.textContent = '读不到本机证书信息'; });

  fetch('@@HTTPS_ORIGIN@@/api/version', {mode:'no-cors', cache:'no-store'})
    .then(function(){
      badge('s2','ok','已生效');
      hint.textContent = '证书已经生效，可以直接去第 3 步打开并装应用了。';
    })
    .catch(function(){
      badge('s2','bad','没测到');
      setTimeout(function(){
        if(CERT && CERT.tls_age !== null && CERT.tls_age !== undefined && CERT.tls_age < 600) return;
        if(OEM){
          hint.textContent = '「没测到」不代表证书没装：你用的是手机自带浏览器，它不读「用户」证书库，'
            + '所以怎么测都过不去。用最上面那个按钮换 Chrome 打开，就没有这一层了。';
          return;
        }
        hint.textContent = '这里探测没通。点第 3 步直接打开一次：能看见 K 线就说明证书没问题，'
          + '只是这一行被浏览器的本地网络限制挡住了，不用管它。';
      }, 900);
    });
})();
</script>
</body></html>
'''


def _ua_kind(ua):
    """把 User-Agent 归成几类，只为了在引导页上说对话。

    关键事实：手机厂商自带浏览器（小米 com.android.browser、OPPO、vivo、华为等）
    走的是系统证书库，**不读用户自己装的 CA**。所以证书明明装好了，它照样弹
    「该网站的安全证书有问题」。Chrome（以及 Firefox）会读用户 CA，装完就能过。
    """
    u = (ua or '').lower()
    if not u:
        return 'unknown'
    for k in ('miuibrowser', 'xiaomi/', 'miui', 'heytapbrowser', 'oppobrowser',
              'vivobrowser', 'vivo浏览器', 'huaweibrowser', 'honorbrowser',
              'samsungbrowser', 'quark', 'ucbrowser', 'baidubrowser',
              'qihoobrowser', 'liebaobrowser', 'mqqbrowser'):
        if k in u:
            return 'oem'
    if 'firefox' in u or 'fxios' in u:
        return 'ok'
    if 'chrome/' in u or 'crios' in u or 'edg/' in u:
        return 'ok'
    return 'other'


def _ua_banner(ua, host, https_port):
    """自带浏览器专用提示条：告诉用户「不是证书没装，是这个浏览器不认」，并一键转 Chrome。"""
    if _ua_kind(ua) != 'oem':
        return ''
    target = 'https://%s:%d/kline.html' % (host, https_port)
    # intent:// 能直接把链接丢给 Chrome；没装 Chrome 时按 fallback 回落普通链接
    intent = ('intent://%s:%d/kline.html#Intent;scheme=https;package=com.android.chrome;'
              'S.browser_fallback_url=%s;end' % (host, https_port,
                                                 urllib.parse.quote(target, safe='')))
    return '''
<section class="card uabanner">
  <h2><em>!</em>你现在用的是手机自带浏览器</h2>
  <p>证书已经装好了（设置里能看到 <code>Chan KLine Local CA</code>），但<b>这个浏览器不读它</b>——
    小米 / OPPO / vivo / 华为这类自带浏览器只用系统证书库，用户自己装的 CA 它们一律不认，
    所以不管装多少次都会弹「该网站的安全证书有问题」。</p>
  <p class="strong">解决办法：用 Chrome 打开同一个地址。</p>
  <a class="btn primary" href="%s">用 Chrome 打开 https 版</a>
  <p class="tip">点了没反应 = 手机没装 Chrome。去应用商店装一个 Chrome 再回来点，
    或者照下面第 3 步自己复制地址粘到 Chrome 里。</p>
  <p class="tip">只想先看一眼行情的话，在这个浏览器里点警告框的「继续」也能进，只是每次都会拦一次，
    而且装不成独立应用（图标会是带地址栏的快捷方式）。</p>
</section>
''' % intent


def _v6_hint(http_port, https_port):
    """这台机子有公网 IPv6 时，额外给一条 v6 地址。

    IPv6 的好处是**没有 NAT**：只要路由器的 IPv6 防火墙放行，手机在外面用 4G/5G
    也能直接连回来，不用隧道、不用中转。但它解决不了证书信任问题——
    https 那条照样要装 CA，证书里也已经写进了这个 v6 地址。
    """
    ip = _lan_ipv6()
    if not ip:
        return ''
    return ('<p class="tip" style="margin-top:12px">这台电脑有公网 IPv6，同一个网络下也可以直接用 v6 地址：</p>'
            '<span class="url">https://[%s]:%d/kline.html</span>'
            '<p class="tip">在外面（4G/5G）连不上，多半是路由器把 IPv6 入站挡了；'
            '能连上时同样要装上面那张 CA。</p>'
            % (ip, https_port))


def setup_html(host, http_port, https_port, ua=''):
    """手机端「装证书 / 装应用」引导页：把菜单路径、下载入口、状态自检放一页里。"""
    oem = _ua_kind(ua) == 'oem'
    if oem:
        head = ('桌面图标打不开，是因为那个图标指向 https://%s:%d 。证书你其实已经装好了，'
                '卡住的是<b>当前这个浏览器不读它</b>——下面第一条会说清怎么绕过去。'
                % (host, https_port))
    else:
        head = ('桌面图标打不开，是因为那个图标指向 https://%s:%d ，而手机还不认识这台电脑的自签证书。'
                '装一次证书就正常，装完不用再弄。（对外只开了 https 这一个口，'
                '所以第一次进来之前必然会先弹一次安全警告，按最后一节跳过即可。）' % (host, https_port))
    return (_SETUP_TPL
            .replace('@@HEADNOTE@@', head)
            .replace('@@OEMFLAG@@', 'true' if oem else 'false')
            .replace('@@UABANNER@@', _ua_banner(ua, host, https_port))
            .replace('@@HTTPS_ORIGIN@@', 'https://%s:%d' % (host, https_port))
            .replace('@@HTTPS@@', 'https://%s:%d/kline.html' % (host, https_port))
            .replace('@@HTTP@@', 'http://%s:%d/kline.html' % (host, http_port))
            .replace('@@V6ROW@@', _v6_hint(http_port, https_port))
            .replace('@@H@@', host)
            .replace('@@HP@@', str(http_port))
            .replace('@@SP@@', str(https_port)))


# gzip 结果缓存：key = (文件绝对路径, ETag)，改文件内容 ETag 就变，自动失效。
_GZIP_CACHE = {}


# ---------------- 选股（指数 / 板块 / 个股 + 三个预置策略） ----------------
# 全部用本机通达信离线日线算，不联网、不依赖 stockdb；
# 只读最近 ~120 根，候选池按范围控制（指数 8 个、板块四五百个、个股由页面传自选+持仓）。
_SCREEN_TTL = 120
_SCREEN_CACHE = {}

# 指数：代码在 TDX 里分属沪/深/北，kline_tdx 会按 sh/sz/bj 依次找同名文件
_SCREEN_INDEX = [
    ('000001', '上证指数', 1), ('000016', '上证50', 1), ('000010', '上证180', 1),
    ('000009', '上证380', 1), ('000300', '沪深300', 1), ('000510', '中证A500', 1),
    ('000905', '中证500', 1), ('000852', '中证1000', 1), ('000985', '中证全指', 1),
    ('000922', '中证红利', 1), ('000015', '红利指数', 1),
    ('399001', '深证成指', 0), ('399106', '深证综指', 0), ('399330', '深证100', 0),
    ('399005', '中小100', 0), ('399303', '国证2000', 0),
    ('000688', '科创50', 1), ('000698', '科创100', 1), ('000680', '科创综指', 1),
    ('000685', '科创芯片', 1), ('000683', '科创生物', 1), ('000687', '科创高装', 1),
    ('000692', '科创新能', 1), ('000693', '科创机械', 1),
    ('399006', '创业板指', 0), ('399673', '创业板50', 0), ('399102', '创业板综', 0),
    ('399012', '创业300', 0), ('399019', '创业200', 0), ('899050', '北证50', 116),
]


def _ema_series(vals, n):
    k = 2.0 / (n + 1)
    out = [float(vals[0])]
    for x in vals[1:]:
        out.append(float(x) * k + out[-1] * (1 - k))
    return out


def _macd_series(closes):
    e12, e26 = _ema_series(closes, 12), _ema_series(closes, 26)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = _ema_series(dif, 9)
    hist = [(d - s) * 2 for d, s in zip(dif, dea)]
    return dif, dea, hist


def _ma(vals, n):
    return sum(vals[-n:]) / float(n)


def _screen_ma(bars):
    """策略一：均线回踩——20 日线在 60 日线上方且向上，现价贴近 20 日线（-1%~+3.5%）。"""
    c = [b['c'] for b in bars]
    if len(c) < 65:
        return None
    ma20, ma60, ma20p = _ma(c, 20), _ma(c, 60), _ma(c[:-5], 20)
    if not (ma20 > ma60 and ma20 > ma20p and c[-1] > ma60):
        return None
    dist = (c[-1] - ma20) / ma20
    if not (-0.012 <= dist <= 0.035):
        return None
    chg = (c[-1] / c[-2] - 1) * 100 if c[-2] else 0.0
    if chg < -3.0:
        return None
    return {'score': round((0.035 - dist) * 100, 2),
            'why': '20日线 %.2f，偏离 %+.1f%%' % (ma20, dist * 100)}


def _screen_macd(bars):
    """策略二：底背驰——近 30 日创新低，但 DIF 比上一低点高、绿柱面积更小。"""
    c = [b['c'] for b in bars]
    if len(c) < 80:
        return None
    dif, dea, hist = _macd_series(c)
    tail = c[-30:]
    i2 = len(c) - 30 + tail.index(min(tail))
    seg = c[-75:-20]
    if not seg:
        return None
    i1 = len(c) - 75 + seg.index(min(seg))
    if i2 - i1 < 8:
        return None
    if not (c[i2] < c[i1] * 0.995 and dif[i2] > dif[i1] + 1e-6):
        return None
    area1 = abs(sum(x for x in hist[i1:min(i1 + 10, len(hist))] if x < 0))
    area2 = abs(sum(x for x in hist[i2:min(i2 + 10, len(hist))] if x < 0))
    if area2 >= area1 and dif[i2] <= dif[i1]:
        return None
    # 当天已经拉出大阳线的不算「底」：那是追涨，不是背驰买点
    chg = (c[-1] / c[-2] - 1) * 100 if c[-2] else 0.0
    if chg > 6:
        return None
    gain = (dif[i2] - dif[i1]) / max(1e-9, abs(dif[i1])) * 100
    return {'score': round(gain, 2),
            'why': '低点 %.2f < %.2f，DIF %.3f > %.3f' % (c[i2], c[i1], dif[i2], dif[i1])}


def _screen_break(bars):
    """策略三：放量突破——收盘破 20 日高点，成交量 ≥ 20 日均量 1.5 倍，当日涨幅 0~9.5%。"""
    if len(bars) < 25:
        return None
    c = [b['c'] for b in bars]
    v = [b.get('v') or 0 for b in bars]
    hi20 = max(b['h'] for b in bars[-21:-1])
    vol20 = sum(v[-21:-1]) / 20.0
    if hi20 <= 0 or vol20 <= 0 or c[-1] <= hi20 or v[-1] < vol20 * 1.5:
        return None
    chg = (c[-1] / c[-2] - 1) * 100 if c[-2] else 0.0
    if not (0 <= chg <= 9.6):
        return None
    return {'score': round(v[-1] / vol20, 2),
            'why': '破 20 日高 %.2f，量比 %.2f' % (hi20, v[-1] / vol20)}


_SCREEN_FN = {'ma': _screen_ma, 'macd': _screen_macd, 'break': _screen_break}
_SCREEN_NAME = {'ma': '均线回踩', 'macd': '底背驰', 'break': '放量突破'}


def _screen_ma_range(bars, idxs):
    c = [b['c'] for b in bars]
    n = len(c)
    if n < 65:
        return None
    ps = [0.0] * (n + 1)
    for j, x in enumerate(c):
        ps[j + 1] = ps[j] + x
    best = None
    for i in idxs:
        if i < 64:
            continue
        ma20 = (ps[i + 1] - ps[i - 19]) / 20.0
        ma60 = (ps[i + 1] - ps[i - 59]) / 60.0
        ma20p = (ps[i - 4] - ps[i - 24]) / 20.0
        if not (ma20 > ma60 and ma20 > ma20p and c[i] > ma60):
            continue
        dist = (c[i] - ma20) / ma20
        if not (-0.012 <= dist <= 0.035):
            continue
        chg = (c[i] / c[i - 1] - 1) * 100 if c[i - 1] else 0.0
        if chg < -3.0:
            continue
        best = {'score': round((0.035 - dist) * 100, 2),
                'why': '20日线 %.2f，偏离 %+.1f%%' % (ma20, dist * 100), 'i': i}
    return best


def _screen_macd_range(bars, idxs):
    c = [b['c'] for b in bars]
    n = len(c)
    if n < 80:
        return None
    dif, dea, hist = _macd_series(c)
    nap = [0.0] * (len(hist) + 1)
    for j, x in enumerate(hist):
        nap[j + 1] = nap[j] + (-x if x < 0 else 0.0)
    best = None
    for i in idxs:
        if i < 79:
            continue
        tail = c[i - 29:i + 1]
        i2 = i - 29 + tail.index(min(tail))
        seg = c[i - 74:i - 19]
        if not seg:
            continue
        i1 = i - 74 + seg.index(min(seg))
        if i2 - i1 < 8:
            continue
        if not (c[i2] < c[i1] * 0.995 and dif[i2] > dif[i1] + 1e-6):
            continue
        area1 = nap[min(i1 + 10, i + 1)] - nap[i1]
        area2 = nap[min(i2 + 10, i + 1)] - nap[i2]
        if area2 >= area1 and dif[i2] <= dif[i1]:
            continue
        chg = (c[i] / c[i - 1] - 1) * 100 if c[i - 1] else 0.0
        if chg > 6:
            continue
        gain = (dif[i2] - dif[i1]) / max(1e-9, abs(dif[i1])) * 100
        best = {'score': round(gain, 2),
                'why': '低点 %.2f < %.2f，DIF %.3f > %.3f' % (c[i2], c[i1], dif[i2], dif[i1]), 'i': i}
    return best


def _screen_break_range(bars, idxs):
    n = len(bars)
    if n < 25:
        return None
    c = [b['c'] for b in bars]
    h = [b['h'] for b in bars]
    v = [b.get('v') or 0 for b in bars]
    pv = [0.0] * (n + 1)
    for j, x in enumerate(v):
        pv[j + 1] = pv[j] + x
    best = None
    for i in idxs:
        if i < 24:
            continue
        hi20 = max(h[i - 20:i])
        vol20 = (pv[i] - pv[i - 20]) / 20.0
        if hi20 <= 0 or vol20 <= 0 or c[i] <= hi20 or v[i] < vol20 * 1.5:
            continue
        chg = (c[i] / c[i - 1] - 1) * 100 if c[i - 1] else 0.0
        if not (0 <= chg <= 9.6):
            continue
        best = {'score': round(v[i] / vol20, 2),
                'why': '破 20 日高 %.2f，量比 %.2f' % (hi20, v[i] / vol20), 'i': i}
    return best


_SCREEN_RANGE_FN = {'ma': _screen_ma_range, 'macd': _screen_macd_range, 'break': _screen_break_range}


def screen_stocks(scope, strategy, codes, limit=30, period='4', sdt=None, edt=None):
    """返回 {ok, items, n, took, scope, strategy}。候选池与计算都在本机完成。"""
    t0 = time.time()
    if strategy not in _SCREEN_FN:
        return {'ok': False, 'why': '未知策略：%s' % strategy}
    if scope == 'index' and not codes:
        universe = [{'code': c, 'name': n, 'market': m, 'cat': 'index'} for c, n, m in _SCREEN_INDEX]
    elif scope == 'board':
        try:
            universe = [{'code': b['code'], 'name': b['name'], 'market': 1, 'cat': 'sector'} for b in (_catalog().get('boards') or [])]
        except Exception as e:
            return {'ok': False, 'why': '板块名录取不到：%s' % e}
        if not universe:
            return {'ok': False, 'why': '板块名录为空（通达信在线未就绪）'}
    else:
        universe = []
        for raw in codes or []:
            txt = str(raw).strip()
            if not txt:
                continue
            parts = [p.strip() for p in txt.split('|')]
            code, nm = parts[0], (parts[1] if len(parts) > 1 else '')
            mkraw = parts[2] if len(parts) > 2 else ''
            cat = parts[3] if len(parts) > 3 else ''
            code = code.strip()
            if not code:
                continue
            try:
                mk = int(mkraw)
            except (TypeError, ValueError):
                # 北交所代码不能按首位粗略归入沪/深；未显式给 market 时拒绝猜测。
                if code.startswith(('4', '8')) or code.startswith('920'):
                    return {'ok': False, 'why': '代码 %s 属于北交所范围，请在候选项中明确提供 market' % code}
                mk = 1 if code[:1] in ('5', '6', '9') else 0
            cat = _notify_cat(cat or ('index' if scope == 'index' else 'stock'))
            universe.append({'code': code, 'name': nm.strip(), 'market': mk, 'cat': cat})
    if not universe:
        return {'ok': False, 'why': '候选池为空'}

    fn = _SCREEN_FN[strategy]
    single_day = bool(sdt and edt and ((sdt == edt) or (
        sdt.date() == edt.date() and sdt.strftime('%H:%M') == '00:00' and edt.strftime('%H:%M') == '23:59')))

    def _eval(u):
        try:
            bars, name, _note = kline_tdx(u['code'], period, u['market'])
        except Exception:
            return {'_status': 'failed'}
        if edt is not None and bars:
            bars = [b for b in bars if _pick_bar_le(b.get('d'), edt)]
        if not bars or len(bars) < 25:
            return {'_status': 'insufficient'}
        idx = len(bars) - 1
        try:
            if sdt is not None and not single_day:
                idxs = [i for i, b in enumerate(bars) if _pick_bar_ge(b.get('d'), sdt)]
                if not idxs:
                    return {'_status': 'miss'}
                hit = _SCREEN_RANGE_FN[strategy](bars, idxs)
            else:
                hit = fn(bars)
        except Exception:
            return {'_status': 'failed'}
        if not hit:
            return {'_status': 'miss'}
        c = [b['c'] for b in bars]
        if hit.get('i') is not None:
            idx = hit['i']
        prev = c[idx - 1] if idx > 0 else c[idx]
        nm = name or u['name'] or ''
        if not nm:
            try:
                nm = lookup_name(u['code'], u['market']) or ''
            except Exception:
                nm = ''
        return {'code': u['code'], 'name': nm or u['code'], 'market': u['market'], 'cat': u['cat'],
                'price': round(c[idx], 3),
                'chg': round((c[idx] / prev - 1) * 100, 2) if prev else 0.0,
                'score': hit['score'], 'why': hit['why'], 'day': bars[idx]['d']}

    # 每只票都是独立读本地日线文件，线程池并发把板块（三百多个）从 5 秒压到 1 秒左右
    items, failed, insufficient = [], 0, 0
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=12) as ex:
            results = ex.map(_eval, universe)
            for r in results:
                if r and r.get('_status') == 'failed':
                    failed += 1
                elif r and r.get('_status') == 'insufficient':
                    insufficient += 1
                elif r and r.get('_status') == 'miss':
                    pass
                elif r:
                    items.append(r)
    except Exception:
        for u in universe:
            r = _eval(u)
            if r and r.get('_status') == 'failed':
                failed += 1
            elif r and r.get('_status') == 'insufficient':
                insufficient += 1
            elif r and r.get('_status') == 'miss':
                pass
            elif r:
                items.append(r)
    items.sort(key=lambda x: -(x['score'] or 0))
    return {'ok': True, 'scope': scope, 'strategy': strategy, 'strategyName': _SCREEN_NAME[strategy],
            'period': period, 'found': len(items), 'total': len(universe), 'failed': failed, 'insufficient': insufficient,
            'items': items[:max(1, min(10000, int(limit or 30)))],
            'took': round(time.time() - t0, 2), 'source': '通达信离线日线'}


class Handler(BaseHTTPRequestHandler):
    server_version = 'kline-local/2.11'
    # HTTP/1.1 长连接：手机走 Tailscale 中继时 RTT 可达 100ms+，
    # HTTP/1.0 每个资源都要重新握手（TCP + TLS = 3~4 个 RTT），
    # 光握手就能多花 1 秒。1.1 复用连接，这三个资源只握一次。
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):           # 只记请求行，不刷屏
        sys.stderr.write('[kline] %s\n' % (fmt % args))

    def _send_static(self, body, ctype, cache_key=''):
        """静态文件响应：gzip + ETag 协商缓存。

        手机在 5G + Tailscale 中继下，app.js 的 1.3MB 是最大的一笔流量。
        gzip 后 447KB（省 65%），配合 ETag 的 304（改过文件才重新传），
        第二次打开几乎只剩几个请求头。ETag 用内容哈希，改文件立刻失效，
        不会出现「改了没生效」——这正是 sw.js 坚持网络优先的原因。
        """
        etag = '"' + hashlib.sha1(body).hexdigest()[:16] + '"'
        if (self.headers.get('If-None-Match') or '').strip() == etag:
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            return
        extra = [('ETag', etag)]
        enc = (self.headers.get('Accept-Encoding') or '').lower()
        if 'gzip' in enc and ctype.startswith(('text/', 'application/javascript',
                                               'application/json', 'application/manifest')):
            key = (cache_key, etag)
            gz = _GZIP_CACHE.get(key)
            if gz is None:
                gz = gzip.compress(body, 6)
                if len(_GZIP_CACHE) > 48:
                    _GZIP_CACHE.clear()
                _GZIP_CACHE[key] = gz
            if len(gz) < len(body):
                body = gz
                extra += [('Content-Encoding', 'gzip'), ('Vary', 'Accept-Encoding')]
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        # no-cache 不是「不缓存」：每次都回源校验，没改就回 304。
        # 既保证在线永远拿最新，又不用每次重传 1.3MB。
        self.send_header('Cache-Control', 'no-cache')
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _dynamic_manifest(self):
        """按访问地址给 PWA 不同的名字，家里和外面两个图标一眼能分清。

        两个入口是不同 origin（192.168.x / 100.64.x），Chrome 本来就当两个
        应用、能同时装；之前分不清只因为静态 manifest 里名字写死成同一个。
        这里只按 Host 改 name/short_name，id 保持 './' 不动。
        """
        host = (self.headers.get('Host') or '').strip()
        hn = host.rsplit(':', 1)[0].strip('[]').lower() if host else ''
        name, short = '缠论K线 · 结构标注', '缠论K线'
        if hn.endswith('.ts.net'):
            name, short = '缠论K线 · 外网5G', 'K线·外网'
        else:
            try:
                ip = ipaddress.ip_address(hn)
                # Tailscale 的 100.64.0.0/10 在 ipaddress 里也算 private，
                # 必须先单独挑出来，否则会被下面的 is_private 判成「家中」。
                ts_net = ipaddress.ip_network('100.64.0.0/10')
                if (ip.version == 4 and ip in ts_net) or ip.is_global or hn.startswith('fd7a:'):
                    name, short = '缠论K线 · 外网5G', 'K线·外网'
                elif ip.is_private and not ip.is_loopback:
                    name, short = '缠论K线 · 家中WiFi', 'K线·家'
            except ValueError:
                pass
        # id 用相对路径 './' 保持原样：两个入口本来就是不同 origin，
        # Chrome 解析后天然是两个应用，乱改 id 反而可能让已装的图标失联。
        appid = './'
        mf = {
            'id': appid,
            'name': name, 'short_name': short,
            'description': 'K 线 + 分型/笔/段/中枢/买卖点/背驰的本地标注工具',
            'start_url': './kline.html', 'scope': './',
            'display': 'standalone', 'orientation': 'portrait',
            'background_color': '#0b0e14', 'theme_color': '#0b0e14',
            'lang': 'zh-CN', 'dir': 'ltr', 'categories': ['finance'],
            'prefer_related_applications': False,
            'icons': [
                {'src': './icon-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
                {'src': './icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
                {'src': './icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
            ],
        }
        body = json.dumps(mf, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/manifest+json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Vary', 'Host')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _cors(self):
        """只有内网来源才回 CORS 头；公网网页拿不到响应体。"""
        origin = (self.headers.get('Origin') or '').strip()
        if origin and _origin_ok(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')

    def _guard(self):
        """统一前置校验：无论本机还是 LAN 模式，都拒绝未知 Host，防止 DNS rebinding。"""
        if not _host_ok(self.headers.get('Host')):
            self._send({'error': 'forbidden host: ' + str(self.headers.get('Host'))}, 403)
            return False
        return True

    def _same_site(self):
        """请求是不是本站页面发起的。

        老页面（v45 缓存）打开文件夹时还没带 X-Chan-Action，这里用 Sec-Fetch-Site /
        Referer 兜一下，避免「服务已升级、页面没刷新」时按钮报错；跨站请求的
        Sec-Fetch-Site 是 cross-site、Referer 也不是本站，照样被挡。
        """
        if (self.headers.get('Sec-Fetch-Site') or '').strip().lower() == 'same-origin':
            return True
        ref = (self.headers.get('Referer') or '').strip()
        if not ref:
            return False
        try:
            ru = urllib.parse.urlsplit(ref)
        except ValueError:
            return False
        host = (self.headers.get('Host') or '').strip().lower()
        return bool(ru.netloc) and ru.netloc.lower() == host

    def _send(self, obj, code=200, ctype='application/json; charset=utf-8'):
        body = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode('utf-8')
        gz = len(body) >= 1024 and 'gzip' in (self.headers.get('Accept-Encoding') or '').lower()
        if gz:
            body = gzip.compress(body, 5)
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if gz:
            self.send_header('Content-Encoding', 'gzip')
            self.send_header('Vary', 'Accept-Encoding')
        self._cors()
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def do_OPTIONS(self):
        # 自定义头（X-Chan-Action）会触发预检；只对白名单来源放行，其余一律 204 无头。
        if not _host_ok(self.headers.get('Host')):
            self.send_response(403)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        origin = (self.headers.get('Origin') or '').strip()
        ok = bool(origin) and _origin_ok(origin)
        self.send_response(204)
        self.send_header('Content-Length', '0')
        if ok:
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'X-Chan-Action, Content-Type')
            self.send_header('Access-Control-Max-Age', '600')
        self.end_headers()

    def do_POST(self):
        if not self._guard():
            return
        u = urllib.parse.urlparse(self.path)
        if u.path not in ('/api/holdings/import', '/api/notify/wechat', '/api/notify/settings',
                          '/api/fav', '/api/datasources/settings', '/api/dispatch/simulate',
                          '/api/tzzb'):
            self.send_response(404)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        raw_length = self.headers.get('Content-Length')
        try:
            n = int(raw_length) if raw_length is not None else 0
        except (ValueError, OverflowError):
            self.close_connection = True
            return self._send({'ok': False, 'error': 'Content-Length 无效'}, 400)
        if n < 0:
            self.close_connection = True
            return self._send({'ok': False, 'error': 'Content-Length 无效'}, 400)
        try:
            if n > MAX_POST_BYTES:
                self.close_connection = True
                return self._send({'ok': False, 'error': '文件太大（上限 %d MB）' % (MAX_POST_BYTES // 1024 // 1024)}, 413)
            raw = self.rfile.read(n) if n > 0 else b''
            if u.path == '/api/dispatch/simulate':
                try:
                    import dispatcher as _disp
                except Exception as e:
                    return self._send({'ok': False, 'error': '调度器模块不可用：%s' % e}, 500)
                if not _disp.admin_ok(self.headers.get('X-Dispatch-Token')):
                    return self._send({'ok': False, 'error': '管理令牌无效或未配置 dispatcher.json 的 adminToken'}, 403)
                try:
                    p = json.loads(raw.decode('utf-8')) if raw else {}
                except Exception:
                    return self._send({'ok': False, 'error': '请求不是有效 JSON'}, 400)
                return self._send(dict(_disp.simulate(p), ok=True))
            if u.path == '/api/datasources/settings':
                if not self._same_site():
                    return self._send({'ok': False, 'error': '仅允许本站页面提交数据源配置'}, 403)
                try:
                    p = json.loads(raw.decode('utf-8')) if raw else {}
                except Exception:
                    return self._send({'ok': False, 'error': '请求不是有效 JSON'}, 400)
                try:
                    _ds_adapters().update_source(p.get('source'), p.get('changes'))
                    for _c in (_KCACHE, _HIST_CACHE, _EARLIEST_CACHE, _HF_CACHE):
                        _c.clear()
                    return self._send(dict(_ds_adapters().status(), ok=True))
                except Exception as e:
                    return self._send({'ok': False, 'error': '保存数据源配置失败：%s' % str(e)[:160]}, 400)
            if u.path in ('/api/notify/settings', '/api/notify/wechat'):
                if not self._same_site():
                    return self._send({'ok': False, 'error': '仅允许本站页面提交通知设置'}, 403)
                try:
                    p = json.loads(raw.decode('utf-8')) if raw else {}
                except Exception:
                    return self._send({'ok': False, 'error': '请求不是有效 JSON'}, 400)
                if u.path == '/api/notify/settings':
                    r = notify_update_settings(p)
                    return self._send(r, 200 if r.get('ok') else 400)
                title = str(p.get('title') or '')[:80]
                body = str(p.get('body') or '')[:1500]
                tag = str(p.get('tag') or '')[:120]
                if not title or not body:
                    return self._send({'ok': False, 'error': '缺少 title / body'}, 400)
                r = wecom_send(title, body, tag)
                return self._send(dict(r, ok=bool(r.get('ok'))), 200 if r.get('ok') else 502)
            if u.path == '/api/tzzb':
                if not self._same_site():
                    return self._send({'ok': False, 'error': '仅允许本站页面查询同花顺投资账本'}, 403)
                try:
                    p = json.loads(raw.decode('utf-8')) if raw else {}
                except Exception:
                    return self._send({'ok': False, 'error': '请求不是有效 JSON'}, 400)
                return self._send(tzzb_api(p))
            if u.path == '/api/fav':
                if not self._same_site():
                    return self._send({'ok': False, 'error': '仅允许本站页面提交自选'}, 403)
                try:
                    p = json.loads(raw.decode('utf-8')) if raw else {}
                except Exception:
                    return self._send({'ok': False, 'error': '请求不是有效 JSON'}, 400)
                r = fav_update(p)
                return self._send(r, 200 if r.get('ok') else 400)
            if not raw:
                return self._send({'ok': False, 'error': '没有收到文件内容'})
            rows, total, sheet = parse_holdings_xlsx(raw)
            return self._send({'ok': True, 'sheet': sheet, 'rows': rows,
                               'total': total, 'at': time.strftime('%Y-%m-%d %H:%M:%S')})
        except Exception as e:
            return self._send({'ok': False, 'error': '解析失败：%s' % e})

    def do_GET(self):
        _note_tls(self)
        if not self._guard():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        one = lambda k, d='': (q.get(k) or [d])[0]

        if u.path in ('/api/notify/settings', '/api/fav', '/api/holdings', '/api/trades', '/api/holdings/open'):
            # 私人账本与通知/自选接口只允许本站页面读取或触发；Host 校验另行防 DNS rebinding。
            if not self._same_site():
                return self._send({'ok': False, 'error': '仅允许本站页面访问此接口'}, 403)

        if u.path == '/api/notify/settings':
            return self._send(notify_status())

        if u.path == '/api/fav':
            return self._send(fav_get())

        if u.path == '/manifest.webmanifest':
            return self._dynamic_manifest()

        if u.path == '/api/holdings':
            # 持仓目录扫描：页面每 30 秒来问一次，等于「投资账本导出即同步」
            return self._send(holdings_scan(force=one('force') == '1'))

        if u.path == '/api/trades':
            # 同花顺投资账本三个账户的成交记录 → K 线买卖点
            return self._send(trades_tzzb())

        if u.path == '/api/holdings/open':
            # 在资源管理器里打开 holdings 文件夹，省得用户自己找路径。
            # 这是唯一有副作用的 GET，必须带自定义头：跨站页面发不出自定义头（预检会给挡），
            # 于是 <img src>、表单、a 标签这类 CSRF 都打不进来。
            # 老页面（还没刷到 v46）靠 _same_site() 兜底，本站发起也放行。
            if ((self.headers.get('X-Chan-Action') or '').strip() != 'open'
                    and not self._same_site()):
                return self._send({'ok': False, 'error': 'missing X-Chan-Action: open'}, 403)
            if os.environ.get('KLINE_DRY_OPEN') == '1':
                # 自动化测试用：只回放权限判定结果，不去真的弹资源管理器
                return self._send({'ok': True, 'dir': HOLD_DIR, 'dry': True})
            try:
                os.makedirs(HOLD_DIR, exist_ok=True)
                if sys.platform.startswith('win'):
                    os.startfile(HOLD_DIR)          # noqa: 只在 Windows 上有
                elif sys.platform == 'darwin':
                    subprocess.Popen(['open', HOLD_DIR])
                else:
                    subprocess.Popen(['xdg-open', HOLD_DIR])
                return self._send({'ok': True, 'dir': HOLD_DIR})
            except Exception as e:
                return self._send({'ok': False, 'dir': HOLD_DIR, 'error': str(e)})

        if u.path in ('/setup', '/setup.html', '/help'):
            # 手机端引导页：iOS/Android 都打得开，走 http 也行（装证书前 https 本来就打不开）。
            # 主机名取手机实际访问的那个 Host，这样页面里的 https/http 地址和用户敲的一致，
            # 不会出现「页面写的是 A 网段、手机实际用 B 网段」这种错位。
            host = (self.headers.get('Host') or '').rsplit(':', 1)[0].strip('[]') or '127.0.0.1'
            body = setup_html(host, PORT, TLS_PORT or 8443,
                              self.headers.get('User-Agent') or '').encode('utf-8')
            return self._send(body, 200, 'text/html; charset=utf-8')

        if u.path in ('/ca.crt', '/chan-kline-ca.pem', '/chan-kline-ca.crt'):
            # 本地 CA 的下载入口：手机上「安装 CA 证书」要的就是这个文件。
            # 走 GET 方便浏览器直接下；除公钥证书外不暴露任何东西（私钥在 tools/certs 里，
            # 已被 _safe_rel 的 _DENY_EXT/_DENY_DIRS 挡住，不会从静态路径漏出去）。
            cap = os.path.join(CERT_DIR, 'ca.crt')
            try:
                with open(cap, 'rb') as f:
                    body = f.read()
            except OSError:
                return self._send({'error': 'ca.crt 不存在，先在本机跑 python tools/make_cert.py'}, 404)
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-x509-ca-cert')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Disposition', 'attachment; filename="chan-kline-ca.crt"')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass
            return

        if u.path == '/api/cert':
            # /setup 的证书体检：CA 指纹（手机装的对不对，拿这个比）、证书里的 IP、
            # 以及最近一次「非本机」的 https 成功访问——这是判断手机端是否真的信任了 CA 的硬证据。
            return self._send(cert_report())

        if u.path == '/api/version':
            # 页面 probeServer() 读的是 v.stockdb：把两个本机源的状态一起塞进去
            home = STOCKDB_HOME
            home_ok = os.path.isdir(home)
            db_ok = os.path.isdir(os.path.join(STOCKDB_DIR, 'data'))
            tdx_ok = os.path.isdir(TDX_HOME)
            return self._send({
                'build': 'kline-local/2.11', 'app': _app_ver(), 'time': os.path.getmtime(__file__),
                'stockdb': {'on': home_ok, 'ready': db_ok, 'home': home, 'dir': STOCKDB_DIR,
                            'why': '' if db_ok else ('本机没找到目录 ' + home if not home_ok
                                                     else '目录在，但里面没有 stockdb/data，确认 stockdb.exe 已启动并同步过')},
                'tdx': {'on': tdx_ok, 'home': TDX_HOME},
                'tdxon': {'on': tdxon_avail(), 'why': '' if tdxon_avail() else '未安装 pytdxdata'},
                'hf': {'sources': hf_sources(), 'yfinance': hf_pkg('yfinance'),
                       'fba': hf_pkg('fba_finance'), 'cacheTTL': _HF_TTL},
                'csv': {k: os.path.isfile(csv_kline_path(k)) for k in CSV_KLINES},
            })

        if u.path == '/api/datasources':
            try:
                return self._send(dict(_ds_adapters().status(), ok=True))
            except Exception as e:
                return self._send({'ok': False, 'error': '读取扩展数据源状态失败：%s' % str(e)[:160]}, 500)

        if u.path == '/api/dispatch/status':
            try:
                import dispatcher as _disp
            except Exception as e:
                return self._send({'ok': False, 'error': '调度器模块不可用：%s' % e}, 500)
            if not _disp.admin_ok(self.headers.get('X-Dispatch-Token')):
                return self._send({'ok': False, 'error': '管理令牌无效或未配置 dispatcher.json 的 adminToken'}, 403)
            return self._send(dict(_disp.status(), ok=True))

        if u.path == '/api/sdstate':
            # 两个本机源的可用性：页面「数据源」浮层按这个显示，别让没探到就直接说「未启用」
            home = STOCKDB_HOME
            tdx = TDX_HOME
            return self._send({
                'ok': True, 'home': home, 'dir': STOCKDB_DIR,
                'enabled': os.path.isdir(os.path.join(STOCKDB_DIR, 'data')),
                'tdx': tdx, 'tdxOk': os.path.isdir(tdx),
            })



        if u.path == '/api/screen':
            scope = (one('scope', 'index') or 'index').strip()
            strategy = (one('strategy', 'ma') or 'ma').strip()
            if one('list', '') == '1' and scope == 'board':
                try:
                    boards = [{'code': b['code'], 'name': b['name'], 'market': 1, 'cat': 'sector'} for b in (_catalog().get('boards') or [])]
                except Exception as e:
                    boards = []
                    return self._send({'ok': False, 'why': '板块名录取不到：%s' % e})
                return self._send({'ok': True, 'items': boards, 'total': len(boards)})
            period = (one('period', '4') or '4').strip()
            if period not in HIST_PERIOD_NAME or period == 'fs':
                return self._send({'ok': False, 'why': '不支持的选股周期：%s' % period})
            start_raw = (one('start', '') or '').strip()
            end_raw = (one('end', '') or '').strip()
            sdt = edt = None
            if start_raw or end_raw:
                if not (start_raw and end_raw):
                    return self._send({'ok': False, 'why': '开始日期和结束日期需同时填写'})
                sdt, es = _hist_parse_time(start_raw, False)
                if sdt is None:
                    return self._send({'ok': False, 'why': '开始日期无效：' + es})
                edt, ee = _hist_parse_time(end_raw, True)
                if edt is None:
                    return self._send({'ok': False, 'why': '结束日期无效：' + ee})
                if sdt > edt:
                    return self._send({'ok': False, 'why': '开始日期不能晚于结束日期'})
            raw = (one('codes', '') or '').strip()
            codes = [x for x in raw.split(',') if x.strip()][:10000]
            key = (scope, strategy, period, hash(tuple(codes)), sdt, edt)
            hit = _SCREEN_CACHE.get(key)
            if hit and time.time() - hit[0] < _SCREEN_TTL:
                return self._send(hit[1])
            res = screen_stocks(scope, strategy, codes, one('limit', 30), period=period, sdt=sdt, edt=edt)
            if res.get('ok'):
                _SCREEN_CACHE[key] = (time.time(), res)
            return self._send(res)

        if u.path == '/api/kline':
            code = one('code').strip()
            period = one('period', '4')
            cat = (one('cat', '') or '').strip().lower()
            market = one('market', '1')
            # 查询串取出来是字符串；kline_tdx 里用 market == 0/1 判文件优先顺序，
            # 不转 int 会永远走默认的 sh 优先，深市 000008 被沪市同名指数顶掉。
            try: market = int(market)
            except (TypeError, ValueError): market = 1
            dsrc = one('dsrc', 'auto')
            src = one('src', '')
            try:
                fq = int(one('fq', '0') or 0)
            except ValueError:
                fq = 0
            if fq not in (0, 1, 2):
                fq = 0
            if not code:
                return self._send({'error': '缺少 code'})
            if src == 'csv':     # 用户导入的本地 CSV（白名单品种），浏览器不接触文件路径
                try:
                    bars, nm, source = kline_csv(code, period, one('all', '') == '1', one('limit', ''), one('before', ''))
                except Exception as e:
                    return self._send({'error': '本地 CSV 取数失败：%s' % e})
                if not bars:
                    return self._send({'error': nm or '本地 CSV 没有数据'})
                last = bars[-1]['c']
                prev = bars[-2]['c'] if len(bars) > 1 else last
                meta = _CSV_META.get(str(code), {})
                return self._send({
                    'code': code, 'name': nm or code, 'period': period, 'market': market,
                    'cat': cat or 'stock',
                    'adjust': '不复权', 'source': source, 'bars': bars, 'last': last,
                    'change': (last - prev) / prev * 100 if prev else 0,
                    'end': bars[-1]['d'], 'prevClose': prev,
                    'limited': bool(meta.get('limited')), 'hasMore': bool(meta.get('more')),
                'total': meta.get('total', len(bars)),
                })
            if src == 'sw':      # 申万/东财行业板块指数：东财板块走 90.BKxxxx
                try:
                    bars, nm = kline_sector(code, period)
                except Exception as e:
                    return self._send({'error': '行业指数取数失败：%s' % e})
                if not bars:
                    return self._send({'error': '行业指数 %s 取不到' % code})
                last = bars[-1]['c']
                prev = bars[-2]['c'] if len(bars) > 1 else last
                return self._send({
                    'code': code, 'name': nm or code, 'period': period, 'market': '90',
                    'cat': cat or 'sector',
                    'adjust': '不复权', 'source': '东财行业板块', 'bars': bars, 'last': last,
                    'change': (last - prev) / prev * 100 if prev else 0,
                    'end': bars[-1]['d'], 'prevClose': prev,
                })
            try:
                bars, name, source = get_kline(code, market, period, dsrc, fq)
            except Exception as e:
                return self._send({'error': '取数失败：%s' % e})
            if not bars:
                return self._send({'error': source or '取不到数据'})
            full_bars = bars
            pick_end_raw = (one('end', '') or '').strip()
            if pick_end_raw:
                pick_edt, pick_err = _hist_parse_time(pick_end_raw, True)
                if pick_edt is None:
                    return self._send({'error': '结束日期无效：' + pick_err})
                full_bars = [b for b in full_bars if _pick_bar_le(b.get('d'), pick_edt)]
                if not full_bars:
                    return self._send({'error': '所选结束日期及之前没有K线数据'})
            bars = full_bars
            total = len(full_bars)
            page_meta = {}
            if period in PERIOD_MIN:
                before = one('before', '').strip().replace('T', ' ')
                if before:
                    keys = [str(b.get('d') or '') for b in full_bars]
                    end = bisect.bisect_left(keys, before)
                    try:
                        lim = int(one('limit', '').strip() or 5000)
                    except ValueError:
                        lim = 5000
                    lim = max(1, min(lim, 50000))
                    start = max(0, end - lim)
                    bars = full_bars[start:end]
                    if not bars:
                        return self._send({'code': code, 'name': name or code, 'period': period,
                                           'market': market, 'cat': cat or 'stock', 'bars': [], 'hasMore': False,
                                           'total': total})
                    page_meta = {'hasMore': start > 0, 'total': total}
                else:
                    cap = 9000 if period == '7' else 6000
                    if total > cap:
                        bars = full_bars[-cap:]
                        page_meta = {'hasMore': True, 'total': total}
            last = full_bars[-1]['c']
            prev = full_bars[-2]['c'] if len(full_bars) > 1 else last
            change = (last - prev) / prev * 100 if prev else 0
            # 复权口径以「数据实际是什么」为准：来源串里带「前复权/后复权」才算，
            # 其余（本机库、通达信、新浪、腾讯原始）一律如实报「不复权」。
            srd = source or ''
            adj = ('后复权' if '后复权' in srd else
                   ('前复权' if '前复权' in srd else '不复权'))
            return self._send({
                'code': code, 'name': name or code, 'period': period, 'market': market,
                'cat': cat or 'stock',
                'adjust': adj,
                'source': source, 'bars': bars, 'last': last, 'change': change,
                'end': full_bars[-1]['d'], 'prevClose': prev, **page_meta,
            })

        if u.path == '/api/kline/history':
            code = one('code').strip()
            period = (one('period', '4') or '4').strip()
            cat = (one('cat', '') or '').strip().lower()
            market = one('market', '1')
            try:
                market = int(market)
            except (TypeError, ValueError):
                market = 1
            if not code or len(code) > 32 or not re.match(r'^[0-9A-Za-z_.:-]+$', code):
                return self._send({'ok': False, 'error': '缺少或无效的 code'})
            dsrc = (one('dsrc', 'auto') or 'auto').strip().lower()
            try:
                fq = int(one('fq', '0') or 0)
            except (TypeError, ValueError):
                fq = 0
            if fq not in (0, 1, 2):
                fq = 0
            src_tag = (one('src', '') or '').strip()
            raw_s, raw_e = one('start', ''), one('end', '')
            sdt, e1 = _hist_parse_time(raw_s, False)
            if sdt is None:
                return self._send({'ok': False, 'error': ('开始时间无效：' + e1) if raw_s else '缺少开始时间 start'})
            edt, e2 = _hist_parse_time(raw_e, True)
            if edt is None:
                return self._send({'ok': False, 'error': ('结束时间无效：' + e2) if raw_e else '缺少结束时间 end'})
            if sdt > edt:
                return self._send({'ok': False, 'error': '开始时间不能晚于结束时间'})
            if period == 'fs':
                return self._send({'ok': False, 'error': '分时周期不支持历史K线拉取'})
            if (edt - sdt).days > 365 * 40:
                return self._send({'ok': False, 'error': '所选时间跨度过大（超过 40 年），请缩小时间范围后重试'})
            key = (code, market, cat, period, dsrc, fq, src_tag,
                   sdt.strftime('%Y-%m-%d %H:%M'), edt.strftime('%Y-%m-%d %H:%M'))
            with _HIST_LOCK:
                hit = _HIST_CACHE.get(key)
                if hit and time.time() - hit[0] < _HIST_CACHE_TTL:
                    return self._send(dict(hit[1]))
            try:
                bars, source, err = _hist_fetch(code, market, period, dsrc, fq, sdt, edt, src_tag)
            except _HistTooMany as e:
                return self._send({'ok': False, 'error': str(e)})
            except Exception as e:
                return self._send({'ok': False, 'error': '历史K线拉取失败：%s' % str(e)[:120]})
            if not bars:
                return self._send({'ok': False, 'error': err or ('未拉取到所选区间的历史K线（%s周期）'
                                                                 % HIST_PERIOD_NAME.get(period, period))})
            nm = ''
            try:
                nm = lookup_name(code, market) or ''
            except Exception:
                pass
            res = {'ok': True, 'code': code, 'name': nm or code, 'period': period,
                   'market': market, 'cat': cat or 'stock', 'fq': fq,
                   'adjust': (FQ_TXT.get(fq, '不复权') if period not in PERIOD_MIN else '不复权'),
                   'source': source, 'count': len(bars), 'bars': bars,
                   'requested': {'start': sdt.strftime('%Y-%m-%d %H:%M'),
                                 'end': edt.strftime('%Y-%m-%d %H:%M')},
                   'first': bars[0]['d'], 'last': bars[-1]['d']}
            with _HIST_LOCK:
                if len(_HIST_CACHE) >= 48:
                    for kk in list(_HIST_CACHE.keys())[:12]:
                        _HIST_CACHE.pop(kk, None)
                _HIST_CACHE[key] = (time.time(), res)
            return self._send(res)

        if u.path == '/api/kline/earliest':
            code = one('code').strip()
            period = (one('period', '4') or '4').strip()
            cat = (one('cat', '') or '').strip().lower()
            try:
                market = int(one('market', '1'))
            except (TypeError, ValueError):
                market = 1
            dsrc = (one('dsrc', 'auto') or 'auto').strip().lower()
            try:
                fq = int(one('fq', '0') or 0)
            except (TypeError, ValueError):
                fq = 0
            if fq not in (0, 1, 2):
                fq = 0
            if not code or period == 'fs':
                return self._send({'ok': False, 'error': '缺少 code 或不支持分时周期'})
            if len(code) > 32 or not re.match(r'^[0-9A-Za-z_.:-]+$', code):
                return self._send({'ok': False, 'error': '缺少或无效的 code'})
            first, source = earliest_kline_time(code, market, period, dsrc, fq, one('src', ''))
            return self._send({'ok': True, 'code': code, 'period': period, 'market': market,
                               'cat': cat or 'stock', 'earliest': first, 'source': source})

        if u.path == '/api/hf':
            # 外盘期货（hf_ 开头）：按 KLINE_HF_SOURCES 顺序取数，手机不必直连东财。
            code = one('code').strip()
            period = one('period', '4').strip() or '4'
            # 可选 src= 只走指定源（验证 / 临时切换用）；不给就按 KLINE_HF_SOURCES 退让。
            only = one('src', '').strip().lower()
            if code not in _HF_YF:
                return self._send({'error': '不支持的外盘代码：%s' % code})
            if period not in ('4', '5', '6', '10', '11', '0', '1', '2', '3', '12'):
                return self._send({'error': '外盘暂无该周期 K 线（分钟/日/周/月/季/年可用）'})
            if only and only not in ('sina', 'yfinance', 'fba'):
                return self._send({'error': '未知外盘数据源：%s' % only})
            if not _src_on('abroad'):
                return self._send({'error': '外盘数据源已停用'})
            try:
                if not only:
                    bars, src = kline_hf(code, period, one('all', '') == '1', one('limit', ''), one('before', ''))
                else:
                    fn = {'sina': kline_sina_global, 'yfinance': kline_yfinance, 'fba': kline_fba}[only]
                    bars, src = fn(code, period)
            except Exception as e:
                return self._send({'error': '外盘取数失败：%s' % e})
            if not bars:
                return self._send({'error': src or '外盘取不到数据'})
            last = bars[-1]['c']
            prev = bars[-2]['c'] if len(bars) > 1 else last
            # 只有真的走了本地 CSV 才带分页信息；日线走新浪时别把上一次 5 分的 meta 漏出去
            meta = _CSV_META.get('xauusd5m', {}) if '本地CSV' in (src or '') else {}
            return self._send({
                'code': code, 'name': _HF_NAME.get(code, code), 'period': period,
                'adjust': '不复权', 'source': src, 'bars': bars, 'last': last,
                'change': (last - prev) / prev * 100 if prev else 0,
                'end': bars[-1]['d'], 'prevClose': prev,
                'limited': bool(meta.get('limited')), 'hasMore': bool(meta.get('more')),
                    'total': meta.get('total', len(bars)),
            })

        if u.path == '/api/em':
            # 东财 K 线转发（期货主连 / 外盘商品）。页面原先是浏览器直连 push2his，
            # 东财虽然 CORS 放行，但手机走 5G 时这条链路经常被直接掐断，前端拿到的是
            # TypeError: Failed to fetch（图上就是「Failed to fetch / 轻触重试」）。
            # 走本机服务转发后，手机只需要连到家里这台机器，外网那一跳由本机替它走。
            sec = one('secid').strip()
            klt = one('klt', '101').strip()
            fqt = one('fqt', '0').strip()
            lmt = one('lmt', '800').strip()
            if (not re.match(r'^\d{1,3}\.[A-Za-z0-9]{1,12}$', sec)
                    or klt not in ('1', '5', '15', '30', '60', '101', '102', '103')
                    or fqt not in ('0', '1', '2')
                    or not lmt.isdigit() or not (1 <= int(lmt) <= 3000)):
                return self._send({'rc': -1, 'error': 'bad params'}, 400)
            url = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + sec
                   + '&fields1=f1,f2,f3,f4,f5,f6,f7,f8&fields2=f51,f52,f53,f54,f55,f56'
                   + '&klt=' + klt + '&fqt=' + fqt + '&beg=0&end=20500000&lmt=' + lmt
                   + '&ut=7eea3edcaed734bea9cbfc24409ed989&iscca=1&forcect=1')
            try:
                body = http_get(url, timeout=10)
            except Exception as e:
                return self._send({'rc': -1, 'error': '东财转发失败：%s' % e}, 502)
            return self._send(body.encode('utf-8'), 200, 'application/json; charset=utf-8')

        if u.path == '/api/catalog':
            # 行情列表的分类名录：板块指数 / 国内期货主连 / 外围指数，全来自通达信在线，缓存 6 小时
            try:
                cat = _catalog()
            except Exception as e:
                return self._send({'ok': False, 'error': '名录拉取失败：%s' % e,
                                   'boards': [], 'futures': [], 'global': []})
            if one('fresh') == '1':
                _CAT.update(t=0.0, data=None)
                try:
                    cat = _catalog()
                except Exception as e:
                    return self._send({'ok': False, 'error': '名录拉取失败：%s' % e,
                                       'boards': [], 'futures': [], 'global': []})
            return self._send(cat)

        if u.path == '/api/quote':
            code = one('code').strip()
            cat = (one('cat', '') or '').strip().lower()
            market = one('market', '1')
            if not code:
                return self._send({'ok': False, 'error': '缺少 code'})
            if one('dsrc', '') != 'tonline':
                # 默认还是走页面自己的腾讯直连；只有把数据源切成「通达信在线」才用这条 TCP 通道
                return self._send({'ok': False, 'error': '未启用通达信在线盘口'})
            if not _src_on('tonline'):
                return self._send({'ok': False, 'error': '通达信在线数据源已停用'})
            try:
                q = tdxon_quote(code, market)
            except Exception as e:
                return self._send({'ok': False, 'error': '通达信在线盘口失败：%s' % e})
            if not q:
                return self._send({'ok': False, 'error': '通达信在线没有 %s 的盘口' % code})
            return self._send(dict(q, ok=True, cat=cat or 'stock'))

        if u.path == '/api/finance':
            cd = one('code').strip()
            if not cd:
                return self._send({'ok': False, 'error': '缺少 code'})
            try:
                fin = em_finance(cd, one('market', ''))
                if not fin:
                    return self._send({'ok': False, 'error': '没有财务报表（指数或新股）'})
                return self._send(fin)
            except Exception as e:
                return self._send({'ok': False, 'error': '财务接口失败：%s' % e})

        if u.path == '/api/industry':
            cd = one('code').strip()
            if not cd:
                return self._send({'ok': False, 'error': '缺少 code'})
            try:
                info = em_industry(cd, one('market', '0'))
                if not info:
                    return self._send({'ok': False, 'error': '该标的没有行业归属'})
                return self._send(dict(info, ok=True))
            except Exception as e:
                return self._send({'ok': False, 'error': '行业接口失败：%s' % e})

        if u.path == '/api/panqube/contracts':
            try:
                data = pq_contracts()
                return self._send(data)
            except Exception as e:
                return self._send({'error': '盘立方合同表失败：%s' % e})

        if u.path == '/api/panqube/kline':
            ex, cm, co = one('ex'), one('cm'), one('co')
            if not (ex and cm and co):
                return self._send({'error': '缺少 ex/cm/co'})
            try:
                bars, err = pq_kline(ex, cm, co, one('period', '4'), int(one('count', '2000') or 2000))
            except Exception as e:
                return self._send({'error': '盘立方取数失败：%s' % e})
            if not bars:
                return self._send({'error': err or '盘立方未返回 K 线'})
            last, prev = bars[-1]['c'], (bars[-2]['c'] if len(bars) > 1 else bars[-1]['c'])
            return self._send({
                'code': 'PAN:%s|%s|%s' % (ex, cm, co), 'name': '%s %s' % (cm, co),
                'period': one('period', '4'), 'market': 'P', 'adjust': '不复权',
                'source': '盘立方', 'bars': bars, 'last': last,
                'change': (last - prev) / prev * 100 if prev else 0,
                'end': bars[-1]['d'], 'prevClose': prev,
            })

        if u.path == '/api/stocks':
            try:
                items, src = em_stock_list()
                return self._send({'items': items, 'total': len(items), 'source': src})
            except Exception as e:
                return self._send({'error': '名录取数失败：%s' % e, 'items': []})

        if u.path == '/api/global/quote':
            try:
                return self._send(em_global_quote(one('code')))
            except Exception as e:
                return self._send({'error': '外盘报价失败：%s' % e})

        if u.path.startswith('/api/'):
            return self._send({'error': 'not implemented: ' + u.path}, 404)

        return self._static(u.path)

    def _static(self, path):
        rel = urllib.parse.unquote(path).lstrip('/') or 'kline.html'
        # 平台注入脚本：本机版用不到，但 HTML 里有 <script src> 引用。
        # 返回空 JS 让浏览器静默加载成功，避免 404 的 JSON 被当 JS 解析报 Script error。
        if rel == 'page/page_comm/inject.js':
            body = b'/* local: no-op */'
            self._send_static(body, 'application/javascript; charset=utf-8', rel)
            return
        full = _safe_rel(BASE_DIR, rel)
        if not full:
            return self._send({'error': 'file not found'}, 404)
        ctype = {'.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
                 '.css': 'text/css; charset=utf-8', '.json': 'application/json; charset=utf-8',
                 # webmanifest 必须是 application/manifest+json，否则浏览器当二进制丢掉，
                 # 清单读不到就永远不会出现「安装网页应用」。
                 '.webmanifest': 'application/manifest+json; charset=utf-8',
                 '.png': 'image/png', '.svg': 'image/svg+xml', '.ico': 'image/x-icon'}.get(
                     os.path.splitext(full)[1].lower(), 'application/octet-stream')
        with open(full, 'rb') as f:
            body = f.read()
        if rel == 'kline.html':
            ver = _app_ver()
            if ver:
                body = re.sub(
                    rb'((?:src|href)="\./(?:boot\.js|chan\.js|strategy\.js|app\.js|style\.css|manifest\.webmanifest))"',
                    lambda m: m.group(1) + b'?v=' + ver.encode('ascii') + b'"', body)
        self._send_static(body, ctype, full)


# Windows 上 SO_REUSEADDR 的语义是「允许第二个进程再绑同一端口」：旧实例没退干净时重启，
# 新实例也能 bind 成功 → 两个进程同时监听 8443，连接被旧实例抢走/半路断开（手机 ERR_FAILED）。
# 非 Windows 保留端口复用（TIME_WAIT 后快速重启），Windows 关掉 → 重复启动直接 WinError 10048 明确报错。
ThreadingHTTPServer.allow_reuse_address = (os.name != 'nt')


class _V6Server(ThreadingHTTPServer):
    """只吃 IPv6 的孪生服务：和 IPv4 那个绑同一个端口，手机用 [2408:...]:8000 就能连。

    Windows 的 AF_INET6 socket 默认 IPV6_V6ONLY=1，这里仍显式设一遍：
    若默认值变了（Linux 上默认是 0），双栈会把 v4 的包也抢过来，
    与已绑在 0.0.0.0:8000（或本机模式的 127.0.0.1:8000）的服务撞端口。
    """
    address_family = socket.AF_INET6

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        except OSError:
            pass
        super().server_bind()


class _TLSServer(ThreadingHTTPServer):
    """TLS 在每条连接自己的线程里握手：监听 socket 保持明文，避免空连接卡死 accept。"""
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, ctx, bind_and_activate=True):
        self.tls_ctx = ctx
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def process_request(self, request, client_address):
        def _wrap():
            sock = None
            try:
                request.settimeout(15)
                sock = self.tls_ctx.wrap_socket(request, server_side=True)
                sock.settimeout(None)
                self.finish_request(sock, client_address)
            except Exception as e:
                _tls_fail_log(client_address, e)
            finally:
                try:
                    self.shutdown_request(sock or request)
                except Exception:
                    pass
        threading.Thread(target=_wrap, daemon=True).start()


class _V6TLSServer(_V6Server):
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, ctx, bind_and_activate=True):
        self.tls_ctx = ctx
        super().__init__(server_address, RequestHandlerClass, bind_and_activate)

    def process_request(self, request, client_address):
        def _wrap():
            sock = None
            try:
                request.settimeout(15)
                sock = self.tls_ctx.wrap_socket(request, server_side=True)
                sock.settimeout(None)
                self.finish_request(sock, client_address)
            except Exception as e:
                _tls_fail_log(client_address, e)
            finally:
                try:
                    self.shutdown_request(sock or request)
                except Exception:
                    pass
        threading.Thread(target=_wrap, daemon=True).start()


_LAN_IP6 = {'v': None, 'done': False}


def _lan_ipv6():
    """挑一个给手机用的全局 IPv6。

    Windows 的隐私扩展会同时挂两条：一条 /64 的**稳定**地址（重启也还是它），
    一条 /128 的**临时**地址（每天换）。两条都在证书 SAN 里，连都能连，
    但写进文档/引导页的必须是 /64 那条——否则第二天就失效了。
    所以先问 PowerShell 要前缀长度，优先挑 64 位的；拿不到再退回 getaddrinfo。
    结果缓存，/setup 每次请求不重复开进程。
    """
    if _LAN_IP6['done']:
        return _LAN_IP6['v']
    cand = []
    try:
        out = subprocess.run(
            ['powershell', '-NoProfile', '-Command',
             'Get-NetIPAddress -AddressFamily IPv6 | ForEach-Object '
             '{ "$($_.IPAddress)|$($_.PrefixLength)" }'],
            capture_output=True, text=True, timeout=12).stdout
        for line in out.splitlines():
            line = line.strip()
            if '|' not in line:
                continue
            ip, pl = line.rsplit('|', 1)
            ip = ip.split('%')[0].strip()
            try:
                pl = int(pl.strip())
            except ValueError:
                continue
            if not ip or ip.startswith('::1') or ip.lower().startswith('fe80'):
                continue
            if not ip.startswith(('24', '2a')):      # 只要公网段
                continue
            cand.append((pl, ip))
    except Exception:
        pass
    cand.sort(key=lambda t: (t[0] != 64, t[0]))
    v = cand[0][1] if cand else None
    if not v:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
                ip = info[4][0].split('%')[0]
                if ip.startswith('::1') or ip.lower().startswith('fe80'):
                    continue
                if ip.startswith(('24', '2a')):
                    v = ip
                    break
                v = v or ip
        except OSError:
            pass
    _LAN_IP6['v'] = v
    _LAN_IP6['done'] = True
    return v


if __name__ == '__main__':
    os.chdir(BASE_DIR)
    # pythonw 无控制台时 sys.stderr 是 None；Handler.log_message 每次请求都要写它，
    # 一写就 AttributeError → 连接直接断开（手机看到的就是 ERR_FAILED）。
    # 把 stderr 接到日志文件，任何启动方式（计划任务 / start / 双击）都不再空转。
    if sys.stderr is None:
        sys.stderr = open(os.path.join(BASE_DIR, 'tools', 'server.log'), 'a', encoding='utf-8', buffering=1)
    if '--wecom-test' in sys.argv:
        _r = wecom_send('缠论K线通知', '测试消息：企业微信推送成功', '')
        print(json.dumps(_r, ensure_ascii=False))
        sys.exit(0 if _r.get('ok') else 1)
    if '--notify-scan' in sys.argv:
        print(json.dumps(notify_scan_once(tag='cli'), ensure_ascii=False))
        sys.exit(0)
    if '--lan-urls' in sys.argv:
        _print_urls()
        sys.exit(0)
    # 未捕获异常也要落盘：pythonw 无控制台时不再「静默退出」
    def _boot_excepthook(t, v, tb):
        import traceback
        _fatal('未捕获异常：' + ''.join(traceback.format_exception(t, v, tb)).strip())
    sys.excepthook = _boot_excepthook
    # 端口（v68 起只有一个）：
    #   8443 = HTTPS，唯一入口。手机装应用必须走它（安全上下文），换网段后重新下
    #          证书也从它走（第一次要跳过警告，见 /setup）。本机浏览器同样用它：
    #          https://chan-kline.<tailnet>.ts.net:8443（真证书，无警告）或
    #          https://127.0.0.1:8443（本地 CA 自签，装过 ca.crt 后也无警告）。
    #   HTTP 不再默认开：同一个口既服务页面又服务 /api，多开一条明文只有坏处。
    #          KLINE_HTTP=1 才会额外绑一条 127.0.0.1:<KLINE_PORT>，留给回归脚本和
    #          临时调试；KLINE_HTTP_LAN=1 才绑 0.0.0.0 供局域网排障（默认关，HTTPS 不变）。
    # 之前是 0.0.0.0:8000 对外整站开着，等于明文也能看持仓，没必要。
    no_http = os.environ.get('KLINE_NO_HTTP', '').strip().lower() in ('1', 'true', 'yes', 'on')
    want_http = os.environ.get('KLINE_HTTP', '').strip().lower() in ('1', 'true', 'yes', 'on')
    http_lan = os.environ.get('KLINE_HTTP_LAN', '').strip().lower() in ('1', 'true', 'yes', 'on')
    # HTTPS 的对外/对内绑定：默认 0.0.0.0 / ::（局域网手机可达），KLINE_LAN=0 收回回环
    bind4 = '127.0.0.1' if LOCAL_ONLY else '0.0.0.0'
    bind6 = '::1' if LOCAL_ONLY else '::'

    srv = srv6 = None
    if want_http and not no_http:
        # 明文默认只给本机回环（回环不出网卡）；KLINE_HTTP_LAN=1 才绑 0.0.0.0 做局域网排障
        hb = '0.0.0.0' if http_lan else '127.0.0.1'
        try:
            srv = ThreadingHTTPServer((hb, PORT), Handler)
        except OSError as e:
            _fatal('明文 HTTP %s:%d 绑定失败（端口被占用或无权限）：%s；先 netstat -ano | findstr :%d 查占用进程'
                   % (hb, PORT, e, PORT))
        print('[kline] HTTP 已开 http://%s:%d/（%s）'
              % (hb, PORT, 'KLINE_HTTP_LAN=1 局域网排障，仅临时用' if http_lan else 'KLINE_HTTP=1 仅本机调试'),
              flush=True)
        # IPv6 孪生监听：不做端口双栈，而是单开一个 v6 socket。
        # 起不来（系统关了 IPv6 / 端口被占）不算致命，IPv4 那条照常服务。
        try:
            srv6 = _V6Server(('::1', PORT), Handler)
        except OSError as e:
            print('[kline] IPv6 loopback bind failed (IPv4 only): %s' % e, flush=True)
        if srv6:
            threading.Thread(target=srv6.serve_forever, daemon=True, name='http-v6').start()
    # HTTPS 监听：手机要把页面「装成应用」就得走这个口（安全上下文）。
    # 证书自动体检/重签 → 加载失败或 8443 绑不上都明确报错退出，不再静默空转。
    if TLS_PORT:
        note = _ensure_server_cert()
        if note:
            _boot_log(note)
        crt = os.path.join(CERT_DIR, 'server.crt')
        key = os.path.join(CERT_DIR, 'server.key')
        if not (os.path.isfile(crt) and os.path.isfile(key)):
            _fatal('HTTPS 证书缺失且自动生成失败（%s）；先运行 python tools/make_cert.py --srv-only' % CERT_DIR)
        ctx = None
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(crt, key)   # 默认：本地 CA 自签（覆盖所有 IP/主机名）
            # SNI 分流：手机用 Tailscale MagicDNS 域名访问时，改出示 Let's Encrypt
            # 真证书——小米自带浏览器只读系统证书库、不认用户装的 CA，自签证书
            # 会一直弹「安全证书有问题」。真证书是公信 CA 签的，任何浏览器都认，
            # 不用装 CA、不用点「继续」。IP 访问没有 SNI，继续走自签证书。
            ts_crt = os.path.join(CERT_DIR, 'tailscale.crt')
            ts_key = os.path.join(CERT_DIR, 'tailscale.key')
            if os.path.isfile(ts_crt) and os.path.isfile(ts_key):
                ts_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ts_ctx.load_cert_chain(ts_crt, ts_key)
                ts_names = _ts_san_names(ts_crt)

                def _sni(sock, server_name, base):
                    # server_name 就是客户端 TLS 握手里带的域名（IP 访问时为 None）。
                    # 只对**证书里真实签过**的名字换证：这张真证书通常只有一个 SAN，
                    # 拿给别的 xxx.ts.net 用会报「名称不匹配」，比自签更难解释；
                    # 也正因如此不能写 endswith('.ts.net')（同一个 tailnet 里别的设备
                    # 也叫 xxx.ts.net，之前那样匹配等于把它们的名字也认成自己的）。
                    nm = (server_name or '').lower().rstrip('.')
                    if nm and nm in base._ts_names:
                        try:
                            sock.context = base._ts_ctx
                        except Exception:
                            pass
                ctx._ts_ctx = ts_ctx
                ctx._ts_names = ts_names
                ctx.set_servername_callback(_sni)
                left = _cert_days_left(ts_crt)
                if left is not None and left < 14:
                    print('[kline] 警告：Tailscale 真证书只剩 %d 天，先跑 tools/renew-cert.bat 续期'
                          % left, flush=True)
                else:
                    print('[kline] Tailscale 真证书已加载（%s，剩 %s 天）'
                          % ('/'.join(sorted(ts_names)) or '?', left if left is not None else '?'), flush=True)
        except Exception as e:
            _fatal('HTTPS 证书加载失败（%s）：%s' % (crt, e))
        # v4、v6 各起一个监听。手机走 IPv6（https://[2408:...]:8443）时也得有 https，
        # 否则只有 8000 那条能连——「直连 IPv6」就只能停在 http，装不成应用。
        # 证书里必须写进那个 IPv6，否则会报 COMMON_NAME_INVALID（make_cert.py 已收集）。
        tls_ok = []
        for srv_cls, bind, tag in ((_TLSServer, bind4, 'http-tls'),
                                   (_V6TLSServer, bind6, 'http-tls6')):
            try:
                t = srv_cls((bind, TLS_PORT), Handler, ctx)
                threading.Thread(target=t.serve_forever, daemon=True, name=tag).start()
                tls_ok.append(tag)
            except OSError as e:
                _boot_log('[kline][ERROR] HTTPS %s 绑定 %s:%d 失败：%s' % (tag, bind, TLS_PORT, e))
        if not tls_ok:
            _fatal('%d 端口被占用或无权限绑定（%s:%d / %s:%d 均失败）：先查占用进程 '
                   'netstat -ano | findstr :%d 并结束它，或运行 tools\\restart.bat'
                   % (TLS_PORT, bind4, TLS_PORT, bind6, TLS_PORT, TLS_PORT))
        _startup_report(TLS_PORT, PORT if (http_lan and want_http and not no_http) else 0)

    # 后台先把名录（板块 / 期货 / 外围）拉一遍：既预热缓存，也把「代码 → 名称」填上，
    # 这样第一次点板块或期货时标题不会只显示一串代码。
    def _warm():
        try:
            _catalog()
        except Exception as e:
            print('[kline] catalog warm-up failed: %s' % e, flush=True)
    threading.Thread(target=_warm, daemon=True, name='catalog-warm').start()
    threading.Thread(target=_notify_loop, daemon=True, name='notify-scan').start()
    try:
        import dispatcher as _disp
        threading.Thread(target=_disp.start, daemon=True, name='wecom-dispatch').start()
    except Exception as _de:
        print('[dispatch] 启动失败：%s' % _de, flush=True)
    if srv:
        srv.serve_forever()
    else:
        # 默认只有 https 监听在跑（8443），主线程阻塞保活；地址与自检结果已在启动时打印
        while True:
            time.sleep(3600)
