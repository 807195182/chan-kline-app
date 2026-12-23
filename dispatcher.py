#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""企业微信「四角色审议」调度器（智能机器人长连接）。

链路：
  企业微信智能机器人（长连接 wss://openws.work.weixin.qq.com，BotID + Secret 鉴权订阅）
    → 收到 @机器人 的文本消息（aibot_msg_callback）
    → 触发词匹配 + 发送者/会话白名单 + msgid 去重
    → 按配置顺序逐个调用 HTTP 分析机器人（每次都有超时、失败重试、降级/跳过）
    → 汇总为 Markdown，通过 aibot_respond_msg 回复到原会话

配置：tools/dispatcher.json（环境变量 KLINE_DISPATCH_CONF 可指向别的文件；改完重启服务生效）
日志：tools/dispatcher.log（环境变量 KLINE_DISPATCH_LOG 可改）
独立用法：python dispatcher.py            # 只跑调度器（不经 kline HTTP 服务）
自测：  python dispatcher.py --check      # 校验配置并打印脱敏摘要
"""
import asyncio
import collections
import hashlib
import hmac
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_WS = 'wss://openws.work.weixin.qq.com'
DEFAULTS = {
    'enabled': True, 'botId': '', 'secret': '', 'wsUrl': DEFAULT_WS,
    'triggers': [], 'triggerMode': 'any', 'header': '四角色审议汇总',
    'allowedUsers': [], 'allowedChats': [],
    'dedupeTtlSec': 600, 'historyLimit': 3, 'totalTimeoutSec': 200,
    'maxConcurrent': 3, 'maxReplyBytes': 18000, 'heartbeatSec': 30, 'adminToken': '',
    'bots': [],
}
BOT_DEFAULTS = {
    'id': '', 'name': '', 'role': '', 'url': '', 'enabled': True, 'order': None,
    'method': 'POST', 'headers': None, 'timeoutSec': 45, 'retries': 1, 'retryDelayMs': 800,
    'required': False, 'onFailure': 'skip', 'fallbackText': '', 'prompt': '',
    'body': None, 'responsePath': '', 'maxChars': 1600,
}
# 自动探测「分析文本」的常见 JSON 路径（按顺序命中即用）
RESP_PATHS = (
    'output', 'result', 'content', 'text', 'answer', 'reply', 'message', 'output_text', 'response',
    'data.output', 'data.result', 'data.content', 'data.text', 'data.answer', 'data.reply',
    'data.message', 'data.response', 'data.output_text',
    'choices.0.message.content', 'choices.0.text', 'choices.0.delta.content',
    'message.content', 'data.choices.0.message.content', 'data.choices.0.text',
)
_PH_RE = re.compile(r'\{\{\s*([A-Za-z0-9_.]+)\s*\}\}')

STATE = {
    'enabled': False, 'started': False, 'connected': False, 'authenticated': False,
    'botConfigured': False, 'wsUrl': DEFAULT_WS, 'botIdMasked': '', 'triggers': [],
    'bots': [], 'connectedAt': '', 'lastMessageAt': '', 'lastReplyAt': '',
    'jobs': 0, 'replies': 0, 'lastError': '', 'authFailures': 0,
}
_STATE_LOCK = threading.Lock()
_DEDUPE = {}
_DEDUPE_LOCK = threading.Lock()
_HIST = {}
_HIST_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()


# ---------------------------------------------------------------- 配置 / 日志 / 状态
def conf_path():
    return os.environ.get('KLINE_DISPATCH_CONF') or os.path.join(BASE_DIR, 'tools', 'dispatcher.json')


def log_path():
    return os.environ.get('KLINE_DISPATCH_LOG') or os.path.join(BASE_DIR, 'tools', 'dispatcher.log')


def _push_recent_path():
    return os.environ.get('KLINE_PUSH_RECENT') or os.path.join(BASE_DIR, 'data', 'push_recent.json')


def _clip(s, n, suffix='…'):
    s = str(s if s is not None else '')
    return s if len(s) <= n else s[:max(0, n - len(suffix))] + suffix


def log(msg):
    line = '[dispatch %s] %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg)
    with _LOG_LOCK:
        try:
            p = log_path()
            d = os.path.dirname(p)
            if d:
                os.makedirs(d, exist_ok=True)
            try:
                if os.path.getsize(p) > 2 * 1024 * 1024:
                    if os.path.exists(p + '.1'):
                        os.remove(p + '.1')
                    os.replace(p, p + '.1')
            except OSError:
                pass
            with open(p, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        except Exception:
            pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def _as_list(v):
    if isinstance(v, (list, tuple)):
        return list(v)
    if v is None or v == '':
        return []
    return [v]


def _norm_bot(raw, idx):
    b = dict(BOT_DEFAULTS)
    if isinstance(raw, dict):
        b.update(raw)
    b['id'] = str(b.get('id') or ('bot%d' % (idx + 1)))
    b['name'] = str(b.get('name') or b['id'])
    b['role'] = str(b.get('role') or '')
    b['url'] = str(b.get('url') or '').strip()
    b['enabled'] = b.get('enabled', True) is not False
    b['order'] = b.get('order') if isinstance(b.get('order'), (int, float)) and not isinstance(b.get('order'), bool) else None
    b['method'] = str(b.get('method') or 'POST').upper()
    b['headers'] = b.get('headers') if isinstance(b.get('headers'), dict) else {}
    for k, dv, lo, hi in (('timeoutSec', 45, 0.2, 600), ('retries', 1, 0, 5), ('retryDelayMs', 800, 0, 30000),
                          ('maxChars', 1600, 50, 20000)):
        try:
            b[k] = max(lo, min(hi, float(b.get(k) if b.get(k) is not None else dv)))
        except (TypeError, ValueError):
            b[k] = dv
    b['retries'] = int(b['retries'])
    b['maxChars'] = int(b['maxChars'])
    b['required'] = bool(b.get('required'))
    b['onFailure'] = 'fallback' if str(b.get('onFailure') or 'skip').lower() == 'fallback' else 'skip'
    b['fallbackText'] = str(b.get('fallbackText') or '')
    b['prompt'] = str(b.get('prompt') or '')
    b['body'] = b.get('body') if isinstance(b.get('body'), (dict, list)) else None
    b['responsePath'] = str(b.get('responsePath') or '').strip()
    b['_idx'] = idx
    return b


def load_conf():
    """读取并规范化配置；文件不存在返回 None；格式错误时记日志并返回 None。"""
    path = conf_path()
    try:
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        log('配置读取失败（%s）：%s' % (path, e))
        return None
    if not isinstance(raw, dict):
        log('配置不是 JSON 对象：%s' % path)
        return None
    c = dict(DEFAULTS)
    c.update(raw)
    c['enabled'] = c.get('enabled', True) is not False
    c['botId'] = str(c.get('botId') or '').strip()
    c['secret'] = str(c.get('secret') or '').strip()
    c['wsUrl'] = str(c.get('wsUrl') or DEFAULT_WS).strip()
    c['triggers'] = [str(x).strip() for x in _as_list(c.get('triggers')) if str(x).strip()]
    c['triggerMode'] = 'all' if str(c.get('triggerMode') or '').lower() == 'all' else 'any'
    c['header'] = str(c.get('header') or DEFAULTS['header'])
    c['allowedUsers'] = [str(x).strip() for x in _as_list(c.get('allowedUsers')) if str(x).strip()]
    c['allowedChats'] = [str(x).strip() for x in _as_list(c.get('allowedChats')) if str(x).strip()]
    for k, dv, lo, hi in (('dedupeTtlSec', 600, 0, 86400), ('historyLimit', 3, 0, 20),
                          ('totalTimeoutSec', 200, 1, 3600), ('maxConcurrent', 3, 1, 20),
                          ('maxReplyBytes', 18000, 500, 20000), ('heartbeatSec', 30, 1, 300)):
        try:
            c[k] = max(lo, min(hi, float(c.get(k) if c.get(k) is not None else dv)))
        except (TypeError, ValueError):
            c[k] = dv
    c['dedupeTtlSec'] = int(c['dedupeTtlSec'])
    c['historyLimit'] = int(c['historyLimit'])
    c['maxConcurrent'] = int(c['maxConcurrent'])
    c['maxReplyBytes'] = int(c['maxReplyBytes'])
    c['adminToken'] = str(c.get('adminToken') or '').strip()
    bots = [_norm_bot(b, i) for i, b in enumerate(c.get('bots') if isinstance(c.get('bots'), list) else [])]
    bots = [b for b in bots if b['enabled']]
    bots.sort(key=lambda b: (b['order'] if b['order'] is not None else 1e9, b['_idx']))
    for i, b in enumerate(bots):
        b['order'] = i + 1
    c['bots'] = bots
    return c


def admin_ok(token):
    """本地管理接口（simulate/status）令牌校验；adminToken 为空时一律拒绝。"""
    c = load_conf()
    expect = str((c or {}).get('adminToken') or '')
    return bool(expect) and hmac.compare_digest(str(token or ''), expect)


def status():
    with _STATE_LOCK:
        return dict(STATE)


def _set_state(**kw):
    with _STATE_LOCK:
        STATE.update(kw)


def _latest_push():
    """最近一条通过本机 wecom_send 成功发出的通知（由 server.py 写入 data/push_recent.json）。"""
    try:
        with open(_push_recent_path(), encoding='utf-8') as f:
            arr = json.load(f) or []
        if isinstance(arr, list) and arr and isinstance(arr[-1], dict):
            last = arr[-1]
            return {'at': str(last.get('at') or ''), 'title': str(last.get('title') or ''),
                    'body': str(last.get('body') or '')}
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 触发 / 去重 / 历史 / 模板
def match_trigger(raw, triggers, mode='any'):
    text = (raw or '').lower()
    words = [w for w in triggers if w]
    if not words:
        return None
    hits = [w for w in words if w.lower() in text]
    if mode == 'all':
        return words[0] if len(hits) == len(words) else None
    return hits[0] if hits else None


def strip_mention(raw):
    """去掉文本最前面 @机器人 的称呼（正文里保留触发词）。"""
    s = str(raw or '')
    m = re.match(r'^\s*@[^\s@\u2005\u2006\u3000]+[\s\u2005\u2006\u3000]*', s)
    return (s[m.end():] if m else s).strip()


def claim_msgid(msgid, ttl):
    """原子占位：第一次见到返回 True；ttl 内重复返回 False。"""
    if ttl <= 0:
        return True
    now = time.time()
    with _DEDUPE_LOCK:
        if len(_DEDUPE) > 800:
            for k in [k for k, v in _DEDUPE.items() if now - v > ttl]:
                _DEDUPE.pop(k, None)
        if msgid in _DEDUPE and now - _DEDUPE[msgid] <= ttl:
            return False
        _DEDUPE[msgid] = now
        return True


def _hist_key(body):
    chatid = str(body.get('chatid') or '')
    if chatid:
        return 'chat:' + chatid
    return 'user:' + str(((body.get('from') or {}).get('userid')) or '')


def _hist_snapshot(body, limit):
    if limit <= 0:
        return []
    with _HIST_LOCK:
        return list(_HIST.get(_hist_key(body), ()))[-limit:]


def _hist_append(body, item, limit):
    if limit <= 0:
        return
    with _HIST_LOCK:
        dq = _HIST.get(_hist_key(body))
        if dq is None or dq.maxlen != limit:
            old = list(dq) if dq is not None else []
            dq = collections.deque(old[-limit:], maxlen=limit)
            _HIST[_hist_key(body)] = dq
        dq.append(item)


def _lookup_path(obj, path):
    cur = obj
    for part in [p for p in re.split(r'[.\[\]]+', str(path or '')) if p != '']:
        if isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        elif isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _render_tpl(v, vars_):
    """模板渲染：`{{name}}` / `{{context.chatId}}`；整串只有一个占位符时保留原始类型。"""
    if isinstance(v, str):
        m = _PH_RE.fullmatch(v.strip())
        if m:
            ok, val = _lookup_path(vars_, m.group(1))
            return val if ok else ''
        def sub(mm):
            ok, val = _lookup_path(vars_, mm.group(1))
            if not ok or val is None:
                return ''
            return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        return _PH_RE.sub(sub, v)
    if isinstance(v, list):
        return [_render_tpl(x, vars_) for x in v]
    if isinstance(v, dict):
        return {k: _render_tpl(x, vars_) for k, x in v.items()}
    return v


def _default_payload(bot, vars_):
    return {
        'bot': {'id': bot['id'], 'name': bot['name'], 'role': bot['role']},
        'trigger': vars_.get('trigger', ''),
        'prompt': bot['prompt'],
        'message': vars_.get('message', ''),
        'rawMessage': vars_.get('rawMessage', ''),
        'context': vars_.get('context') or {},
    }


# ---------------------------------------------------------------- 调用单个机器人
class _BotFail(Exception):
    def __init__(self, msg, retryable=True):
        Exception.__init__(self, msg)
        self.msg = msg
        self.retryable = retryable


def _http_call(url, method, headers, payload, timeout):
    data = None
    if payload is not None:
        if isinstance(payload, (dict, list)):
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        else:
            data = str(payload).encode('utf-8')
    h = {'Content-Type': 'application/json; charset=utf-8', 'User-Agent': 'chan-dispatcher/1.0'}
    if isinstance(headers, dict):
        h.update({str(k): str(v) for k, v in headers.items()})
    req = urllib.request.Request(url, data=data, method=(method or 'POST'), headers=h)
    try:
        with urllib.request.urlopen(req, timeout=max(0.2, timeout)) as r:
            return int(getattr(r, 'status', 200) or 200), r.headers.get('Content-Type', ''), r.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        raw = b''
        try:
            raw = e.read(4096)
        except Exception:
            pass
        txt = raw.decode('utf-8', 'replace').strip()
        raise _BotFail('HTTP %d%s' % (e.code, ('：' + _clip(txt, 160)) if txt else ''),
                       retryable=(e.code >= 500 or e.code in (408, 429)))
    except (socket.timeout, TimeoutError):
        raise _BotFail('调用超时（%.1fs）' % timeout, True)
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise _BotFail('调用超时（%.1fs）' % timeout, True)
        raise _BotFail('网络错误：%s' % e.reason, True)
    except Exception as e:
        raise _BotFail('请求失败：%s' % e, True)


def _value_text(v):
    if v is None:
        return ''
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float, bool)):
        return str(v)
    if isinstance(v, dict):
        for k in ('content', 'text', 'output', 'result', 'answer', 'reply'):
            s = _value_text(v.get(k))
            if s:
                return s
    return ''


def _extract_text(raw, ctype, path):
    txt = raw.decode('utf-8', 'replace').strip()
    if not txt:
        raise _BotFail('机器人返回为空', True)
    try:
        obj = json.loads(txt)
    except Exception:
        obj = None
    if obj is None:
        return txt                      # 纯文本响应直接当分析结果
    if isinstance(obj, str):
        if obj.strip():
            return obj.strip()
        raise _BotFail('机器人返回空字符串', True)
    if path:
        ok, v = _lookup_path(obj, path)
        s = _value_text(v) if ok else ''
        if not s:
            raise _BotFail('返回 JSON 缺少字段 %s（可改配置 responsePath）' % path, False)
        return s
    for p in RESP_PATHS:
        ok, v = _lookup_path(obj, p)
        if ok:
            s = _value_text(v)
            if s:
                return s
    raise _BotFail('无法从返回 JSON 提取文本（请在配置填 responsePath，如 output / choices.0.message.content）', False)


def _mk_result(bot, status, attempts, ms, text, error):
    return {'id': bot['id'], 'name': bot['name'], 'role': bot['role'], 'order': bot['order'],
            'required': bot['required'], 'status': status, 'attempts': attempts,
            'ms': int(round(ms)), 'text': text or '', 'error': error or ''}


def _run_bot(bot, vars_, deadline):
    """调用一个机器人：超时 + 重试 + 降级；任何异常都收成结果，不向外抛。"""
    t0 = time.monotonic()
    url = bot['url']
    if not url:
        return _mk_result(bot, 'failed', 0, 0, '', '接口地址未配置（bots[].url 为空）')
    if not re.match(r'^https?://', url, re.I):
        return _mk_result(bot, 'failed', 0, 0, '', '接口地址需以 http:// 或 https:// 开头')
    try:
        payload = _render_tpl(bot['body'], vars_) if bot['body'] is not None else _default_payload(bot, vars_)
    except Exception as e:
        return _mk_result(bot, 'failed', 0, 0, '', '请求体模板渲染失败：%s' % e)
    max_attempts = 1 + bot['retries']
    errs = []
    for i in range(max_attempts):
        left = deadline - time.monotonic()
        if left <= 0.2:
            errs.append('总时限耗尽')
            break
        tmo = max(0.2, min(bot['timeoutSec'], left))
        try:
            st, ct, raw = _http_call(url, bot['method'], bot['headers'], payload, tmo)
            text = _extract_text(raw, ct, bot['responsePath'])
            text = _clip(text.strip(), bot['maxChars'], '…（已截断）')
            return _mk_result(bot, 'ok', i + 1, (time.monotonic() - t0) * 1000.0, text, '')
        except _BotFail as e:
            errs.append('第%d次：%s' % (i + 1, e.msg))
            retryable = e.retryable
        except Exception as e:
            errs.append('第%d次：内部错误 %s' % (i + 1, e))
            retryable = True
        if not retryable or i + 1 >= max_attempts:
            break
        delay = min(5.0, bot['retryDelayMs'] / 1000.0)
        if delay > 0 and deadline - time.monotonic() > delay + 0.3:
            time.sleep(delay)
    err = errs[-1] if errs else '调用失败'
    if len(errs) > 1:
        err += '（共尝试 %d 次）' % len(errs)
    ms = (time.monotonic() - t0) * 1000.0
    if bot['onFailure'] == 'fallback' and bot['fallbackText'].strip():
        return _mk_result(bot, 'fallback', len(errs), ms, bot['fallbackText'].strip(), err)
    return _mk_result(bot, 'failed', len(errs), ms, '', err)


# ---------------------------------------------------------------- 汇总格式
def _fmt_ms(ms):
    return ('%.1fs' % (ms / 1000.0)) if ms >= 100 else ('%dms' % int(ms))


def _fit_bytes(text, max_bytes, suffix='\n…（汇总过长已截断）'):
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    tail = suffix.encode('utf-8')
    cut = raw[:max(0, max_bytes - len(tail))].decode('utf-8', 'ignore')
    return cut + suffix


def _overall(results):
    n = len(results)
    c = {'ok': 0, 'fallback': 0, 'failed': 0, 'skipped': 0}
    for r in results:
        c[r['status']] = c.get(r['status'], 0) + 1
    req_bad = [r for r in results if r['required'] and r['status'] in ('failed', 'skipped')]
    if n == 0:
        code, label = 'empty', '未配置机器人'
        hint = '调度器还没有配置分析机器人，请填写 tools/dispatcher.json 的 bots。'
    elif c['ok'] == n:
        code, label = 'full', '全部成功'
        hint = ''
    elif c['ok'] + c['fallback'] == 0:
        code, label = 'all_failed', '全部失败'
        hint = '所有分析机器人调用失败，请检查接口地址、网络或机器人服务状态；详情见各条失败原因。'
    elif req_bad:
        code, label = 'incomplete', '部分失败 · 关键机器人失败'
        hint = '关键机器人（%s）结果缺失，本次汇总不完整；请优先恢复后再决策。' % '、'.join(r['name'] for r in req_bad)
    elif c['failed'] + c['skipped'] == 0:
        code, label = 'degraded', '部分降级（%d/%d 成功，%d 降级）' % (c['ok'], n, c['fallback'])
        hint = '部分机器人使用了降级文案，相关结论请谨慎参考。'
    else:
        code, label = 'partial', '部分成功（%d/%d 成功）' % (c['ok'], n)
        hint = '部分机器人结果缺失，汇总为已返回的部分；缺失原因见各条说明。'
    return {'code': code, 'label': label, 'hint': hint,
            'ok': c['ok'], 'fallback': c['fallback'], 'failed': c['failed'], 'skipped': c['skipped'],
            'total': n, 'requiredFailed': [r['id'] for r in req_bad]}


def format_reply(conf, raw, trigger, results, total_ms):
    over = _overall(results)
    lines = ['### ' + conf['header'], '']
    lines.append('> 触发词：`%s` ｜ 结果：**%s** ｜ 机器人 %d 个 ｜ 用时 %s'
                 % (trigger, over['label'], over['total'], _fmt_ms(total_ms)))
    lines.append('> 原始消息：%s' % _clip(re.sub(r'\s+', ' ', str(raw or '')).strip(), 180))
    lines.append('')
    if over['code'] == 'empty':
        lines.append('注意：' + over['hint'])
        return _fit_bytes('\n'.join(lines), conf['maxReplyBytes'])
    for i, r in enumerate(results, 1):
        nm = r['name'] + (('（' + r['role'] + '）') if r.get('role') else '')
        if r['status'] == 'ok':
            lines.append('**%d. %s**（成功 · %s）' % (i, nm, _fmt_ms(r['ms'])))
            lines.append(r['text'])
        elif r['status'] == 'fallback':
            lines.append('**%d. %s**（降级 · %s）' % (i, nm, _fmt_ms(r['ms'])))
            lines.append(r['text'])
            lines.append('> 降级原因：%s' % r['error'])
        elif r['status'] == 'failed':
            lines.append('**%d. %s**（失败 · %s）' % (i, nm, _fmt_ms(r['ms'])))
            lines.append('> 注意：调用失败 —— %s。该机器人结果缺失，已跳过并继续后续机器人，不影响其余结果。' % r['error'])
        else:
            lines.append('**%d. %s**（跳过 · 未调用）' % (i, nm))
            lines.append('> 注意：%s，未调用该机器人，本次汇总缺少这一角色。' % (r['error'] or '总时限已到'))
        lines.append('')
    if over['hint']:
        lines.append('> **提示**：' + over['hint'])
        lines.append('')
    lines.append('---')
    lines.append('成功 %d · 降级 %d · 失败 %d · 跳过 %d ｜ 总用时 %s'
                 % (over['ok'], over['fallback'], over['failed'], over['skipped'], _fmt_ms(total_ms)))
    return _fit_bytes('\n'.join(lines), conf['maxReplyBytes'])


# ---------------------------------------------------------------- 核心：处理一条入站消息
def handle_inbound(body):
    """鉴权 → 去重 → 触发词 → 顺序调机器人 → 汇总。返回 {matched, reply, reason, ...}；reply=None 表示不回。"""
    t0 = time.monotonic()
    conf = load_conf()
    if conf is None:
        return {'matched': False, 'reply': None, 'reason': 'no_config'}
    body = body if isinstance(body, dict) else {}
    msgtype = str(body.get('msgtype') or '')
    if msgtype != 'text':
        log('忽略非文本消息 msgtype=%s msgid=%s' % (msgtype or '?', _clip(body.get('msgid'), 24, '')))
        return {'matched': False, 'reply': None, 'reason': 'unsupported_msgtype'}
    from_obj = body.get('from') if isinstance(body.get('from'), dict) else {}
    userid = str(from_obj.get('userid') or '').strip()
    chattype = str(body.get('chattype') or 'single')
    chatid = str(body.get('chatid') or '')
    msgid = str(body.get('msgid') or '').strip()
    raw = str((body.get('text') or {}).get('content') or '') if isinstance(body.get('text'), dict) else ''
    # 消息鉴权：发送者 / 会话白名单（空数组 = 不限）
    if conf['allowedUsers'] and userid not in conf['allowedUsers']:
        log('鉴权拒绝：userid=%s 不在 allowedUsers，msgid=%s' % (userid or '?', _clip(msgid, 24, '')))
        return {'matched': False, 'reply': None, 'reason': 'user_not_allowed'}
    if conf['allowedChats'] and chatid not in conf['allowedChats']:
        log('鉴权拒绝：chatid=%s 不在 allowedChats，msgid=%s' % (chatid or '?', _clip(msgid, 24, '')))
        return {'matched': False, 'reply': None, 'reason': 'chat_not_allowed'}
    dkey = msgid or ('hash:' + hashlib.sha1((chattype + '|' + chatid + '|' + userid + '|' + raw).encode('utf-8')).hexdigest()[:20])
    if not claim_msgid(dkey, conf['dedupeTtlSec']):
        log('消息去重：忽略重复 msgid=%s' % _clip(dkey, 28, ''))
        return {'matched': False, 'reply': None, 'reason': 'duplicate', 'msgid': msgid}
    trigger = match_trigger(raw, conf['triggers'], conf['triggerMode'])
    if not trigger:
        log('未命中触发词，忽略 msgid=%s 发送者=%s 内容=%s' % (_clip(dkey, 24, ''), userid, _clip(raw, 80)))
        return {'matched': False, 'reply': None, 'reason': 'no_trigger', 'msgid': msgid}
    _set_state(lastMessageAt=time.strftime('%Y-%m-%d %H:%M:%S'), jobs=STATE['jobs'] + 1)
    clean = strip_mention(raw)
    now_str = time.strftime('%Y-%m-%d %H:%M:%S')
    push = _latest_push()
    ctx = {
        'msgId': msgid, 'chatType': chattype, 'chatId': chatid, 'userId': userid,
        'receivedAt': now_str, 'trigger': trigger, 'history': _hist_snapshot(body, conf['historyLimit']),
        'latestPush': push, 'latest_push': push,
    }
    vars_base = {
        'message': clean, 'rawMessage': raw, 'trigger': trigger, 'now': now_str,
        'chatId': chatid, 'userId': userid, 'chatType': chattype, 'msgId': msgid,
        'context': ctx, 'history': ctx['history'], 'latestPush': push, 'latest_push': push,
    }
    log('命中触发词「%s」msgid=%s 发送者=%s 会话=%s/%s 消息=%s'
        % (trigger, _clip(dkey, 24, ''), userid, chattype, _clip(chatid, 18, ''), _clip(clean, 120)))
    deadline = time.monotonic() + conf['totalTimeoutSec']
    results = []
    for bot in conf['bots']:
        vars_ = dict(vars_base)
        vars_['bot'] = {'id': bot['id'], 'name': bot['name'], 'role': bot['role']}
        vars_['prompt'] = bot['prompt']
        vars_['rolePrompt'] = bot['prompt']
        t1 = time.monotonic()
        left = deadline - t1
        if left <= 0.2:
            res = _mk_result(bot, 'skipped', 0, 0, '', '总时限已到（%ss）' % conf['totalTimeoutSec'])
        else:
            res = _run_bot(bot, vars_, deadline)
        results.append(res)
        log('机器人 #%d %s(%s) 状态=%s 尝试=%d 用时=%s%s'
            % (bot['order'], bot['name'], bot['id'], res['status'], res['attempts'],
               _fmt_ms(res['ms']), (' 错误=' + _clip(res['error'], 160)) if res['error'] else ''))
    total_ms = (time.monotonic() - t0) * 1000.0
    reply = format_reply(conf, raw, trigger, results, total_ms)
    over = _overall(results)
    _hist_append(body, {'from': userid, 'text': _clip(clean, 300), 'at': now_str,
                        'trigger': trigger, 'result': over['label']}, conf['historyLimit'])
    log('汇总完成 msgid=%s 结果=%s 成功=%d 降级=%d 失败=%d 跳过=%d 用时=%s 回复%d字'
        % (_clip(dkey, 24, ''), over['label'], over['ok'], over['fallback'], over['failed'], over['skipped'],
           _fmt_ms(total_ms), len(reply)))
    return {'matched': True, 'reply': reply, 'msgid': msgid, 'trigger': trigger,
            'summary': over, 'results': results, 'elapsedMs': int(round(total_ms)), 'replyBytes': len(reply.encode('utf-8'))}


def simulate(payload):
    """本地管理接口用：用参数造一条文本消息走完整核心链路（不真正连接企业微信，也不发回复）。"""
    p = payload if isinstance(payload, dict) else {}
    if isinstance(p.get('body'), dict):
        body = p['body']
    else:
        body = {
            'msgid': str(p.get('msgid') or ('sim-' + uuid.uuid4().hex[:12])),
            'msgtype': 'text',
            'chattype': str(p.get('chattype') or 'single'),
            'chatid': str(p.get('chatid') or ''),
            'from': {'userid': str(p.get('userid') or 'sim-user')},
            'text': {'content': str(p.get('text') or '')},
        }
    return handle_inbound(body)


# ---------------------------------------------------------------- 智能机器人长连接
class _AuthError(Exception):
    pass


class _BotSocket(object):
    def __init__(self, conf):
        self.conf = conf
        self.ws = None
        self.seq = 0
        self.sub_rid = ''
        self.auth_ev = asyncio.Event()
        self.authed = False
        self.auth_err = ''
        self.ever_authed = False
        self.pending = {}
        self.tasks = set()
        self.sem = asyncio.Semaphore(max(1, int(conf['maxConcurrent'])))
        self.missed = 0
        self.hb_task = None
        self.reader_task = None

    def _rid(self, prefix):
        self.seq += 1
        return '%s-%d-%d-%s' % (prefix, int(time.time() * 1000), self.seq, uuid.uuid4().hex[:5])

    async def _send(self, frame):
        await self.ws.send(json.dumps(frame, ensure_ascii=False))

    async def _reply(self, req_id, content):
        fut = asyncio.get_running_loop().create_future()
        self.pending[req_id] = fut
        try:
            await self._send({'cmd': 'aibot_respond_msg', 'headers': {'req_id': req_id},
                              'body': {'msgtype': 'markdown', 'markdown': {'content': content}}})
            try:
                ack = await asyncio.wait_for(fut, 8.0)
            except asyncio.TimeoutError:
                log('回复回执超时（8s）req_id=%s（消息可能已送达）' % req_id)
                return False
            code = int(ack.get('errcode') or 0)
            if code:
                log('回复回执错误 req_id=%s errcode=%s errmsg=%s' % (req_id, code, ack.get('errmsg')))
                return False
            return True
        except Exception as e:
            log('发送回复失败 req_id=%s：%s' % (req_id, e))
            return False
        finally:
            self.pending.pop(req_id, None)

    async def _handle_frame(self, raw):
        try:
            frame = json.loads(raw)
        except Exception:
            log('收到非 JSON 帧，已忽略')
            return
        if not isinstance(frame, dict):
            return
        cmd = str(frame.get('cmd') or '')
        body = frame.get('body') if isinstance(frame.get('body'), dict) else {}
        if cmd == 'aibot_msg_callback':
            t = asyncio.create_task(self._process(frame, body))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
            return
        if cmd == 'aibot_event_callback':
            ev = body.get('event') if isinstance(body.get('event'), dict) else {}
            log('收到事件回调 eventtype=%s（忽略）' % (ev.get('eventtype') or '?'))
            return
        headers = frame.get('headers') if isinstance(frame.get('headers'), dict) else {}
        rid = str(headers.get('req_id') or '')
        if rid == self.sub_rid or rid.startswith('subscribe-'):
            if not self.authed:
                if int(frame.get('errcode') or 0) == 0:
                    self.authed = True
                    self.ever_authed = True
                    self.auth_ev.set()
                else:
                    self.auth_err = '订阅鉴权失败：errcode=%s errmsg=%s' % (frame.get('errcode'), frame.get('errmsg'))
                    self.auth_ev.set()
            return
        if rid.startswith('ping-'):
            if int(frame.get('errcode') or 0) == 0:
                self.missed = 0
            else:
                log('心跳回执异常 errcode=%s errmsg=%s' % (frame.get('errcode'), frame.get('errmsg')))
            return
        fut = self.pending.get(rid)
        if fut is not None and not fut.done():
            fut.set_result(frame)
            return

    async def _reader(self):
        async for raw in self.ws:
            await self._handle_frame(raw)

    async def _heartbeat(self):
        interval = max(0.2, float(self.conf['heartbeatSec']))
        while True:
            await asyncio.sleep(interval)
            if self.missed >= 2:
                log('心跳连续 2 次无回执，主动断开准备重连')
                try:
                    await self.ws.close()
                except Exception:
                    pass
                return
            self.missed += 1
            try:
                await self._send({'cmd': 'ping', 'headers': {'req_id': self._rid('ping')}})
            except Exception as e:
                log('心跳发送失败：%s' % e)
                return

    async def _process(self, frame, body):
        req_id = str(((frame.get('headers') or {}).get('req_id')) or '')
        try:
            async with self.sem:
                loop = asyncio.get_running_loop()
                res = await loop.run_in_executor(None, handle_inbound, body)
            reply = (res or {}).get('reply')
            if reply:
                ok = await self._reply(req_id, reply)
                _set_state(replies=STATE['replies'] + 1, lastReplyAt=time.strftime('%Y-%m-%d %H:%M:%S'))
                log('回复%s req_id=%s msgid=%s 长度=%d 字节=%d'
                    % ('成功' if ok else '未确认', req_id, _clip(body.get('msgid'), 24, ''), len(reply), len(reply.encode('utf-8'))))
        except Exception as e:
            log('处理消息异常 req_id=%s：%r' % (req_id, e))
            try:
                await self._reply(req_id, '### 调度器异常\n\n> 处理消息时发生内部错误：%s\n> 请稍后重试；若持续出现请查看 tools/dispatcher.log。'
                                  % _clip(str(e), 160))
            except Exception:
                pass

    async def run_once(self):
        try:
            from websockets.asyncio.client import connect as ws_connect
        except Exception:
            from websockets import connect as ws_connect
        async with ws_connect(self.conf['wsUrl'], ping_interval=None, ping_timeout=None,
                              close_timeout=5, max_size=4 * 1024 * 1024) as ws:
            self.ws = ws
            _set_state(connected=True, connectedAt=time.strftime('%Y-%m-%d %H:%M:%S'), authenticated=False)
            log('长连接已建立：%s' % self.conf['wsUrl'])
            self.sub_rid = self._rid('subscribe')
            await self._send({'cmd': 'aibot_subscribe', 'headers': {'req_id': self.sub_rid},
                              'body': {'bot_id': self.conf['botId'], 'secret': self.conf['secret']}})
            self.reader_task = asyncio.create_task(self._reader())
            self.hb_task = asyncio.create_task(self._heartbeat())
            try:
                try:
                    await asyncio.wait_for(self.auth_ev.wait(), 12.0)
                except asyncio.TimeoutError:
                    raise _AuthError('订阅鉴权超时（12s 未收到回执）')
                if self.auth_err:
                    raise _AuthError(self.auth_err)
                _set_state(authenticated=True)
                log('智能机器人鉴权成功（botId=%s…）' % _clip(self.conf['botId'], 6, ''))
                await self.reader_task
            except asyncio.CancelledError:
                pass
            finally:
                for t in (self.reader_task, self.hb_task):
                    if t is not None:
                        t.cancel()
                for fut in list(self.pending.values()):
                    if not fut.done():
                        fut.cancel()
                self.pending.clear()


def _run_loop(conf):
    auth_fails = 0
    backoff = 2
    while True:
        sock = _BotSocket(conf)
        err = ''
        try:
            asyncio.run(sock.run_once())
        except _AuthError as e:
            err = str(e)
        except Exception as e:
            err = '%s: %s' % (type(e).__name__, e)
        finally:
            _set_state(connected=False, authenticated=False)
        if sock.ever_authed:
            auth_fails = 0
            backoff = 2
            if err:
                log('连接中断：%s；2s 后自动重连' % _clip(err, 160))
        elif err.startswith('订阅鉴权'):
            auth_fails += 1
            _set_state(lastError=err, authFailures=auth_fails)
            log('%s（第 %d/3 次）' % (err, auth_fails))
            if auth_fails >= 3:
                log('鉴权连续失败 3 次，停止连接；请检查 tools/dispatcher.json 的 botId/secret 是否为企业微信「智能机器人 → API 模式 → 长连接」的 BotID/Secret，改完重启服务')
                _set_state(enabled=False)
                return
        else:
            _set_state(lastError=err)
            log('长连接异常：%s；%ds 后重连' % (_clip(err, 160), backoff))
            backoff = min(30, max(2, backoff + 2))
        _set_state(authFailures=auth_fails)
        time.sleep(backoff)


def start():
    """服务启动线程入口：校验配置后进入长连接循环；配置不全时打印原因并返回。"""
    conf = load_conf()
    with _STATE_LOCK:
        STATE.update({'started': True, 'enabled': False, 'connected': False, 'authenticated': False,
                      'wsUrl': (conf or {}).get('wsUrl') or DEFAULT_WS})
    if conf is None:
        _set_state(lastError='缺少配置文件 tools/dispatcher.json')
        log('未找到配置 tools/dispatcher.json，调度器未启动')
        return
    _set_state(enabled=conf['enabled'], triggers=conf['triggers'], wsUrl=conf['wsUrl'],
               botIdMasked=(conf['botId'][:6] + '…') if conf['botId'] else '',
               bots=[{'order': b['order'], 'id': b['id'], 'name': b['name'], 'role': b['role'],
                      'urlSet': bool(b['url']), 'required': b['required'], 'onFailure': b['onFailure']}
                     for b in conf['bots']])
    if not conf['enabled']:
        log('配置 enabled=false，调度器未启动')
        return
    missing = [k for k in ('botId', 'secret') if not conf[k]]
    if missing:
        _set_state(lastError='未配置 ' + '、'.join(missing))
        log('未配置 %s，调度器未连接企业微信；请在 tools/dispatcher.json 填写「智能机器人 → API 模式 → 长连接」的 BotID/Secret 后重启服务'
            % '、'.join(missing))
        return
    if not conf['bots']:
        _set_state(lastError='未配置任何分析机器人')
        log('bots 为空：收到触发消息也只会回复“未配置机器人”')
    if not conf['triggers']:
        log('警告：triggers 为空，不会命中任何消息')
    _set_state(botConfigured=True)
    log('调度器启动：触发词=%s 模式=%s 机器人顺序=%s 总时限=%ss'
        % (conf['triggers'], conf['triggerMode'],
           ['%d.%s' % (b['order'], b['name']) for b in conf['bots']], conf['totalTimeoutSec']))
    _run_loop(conf)


def _check():
    conf = load_conf()
    if conf is None:
        print('配置不存在或无效：%s' % conf_path())
        return 1
    print(json.dumps({
        'config': conf_path(), 'enabled': conf['enabled'],
        'botId': (conf['botId'][:6] + '…') if conf['botId'] else '(未填)', 'secretSet': bool(conf['secret']),
        'wsUrl': conf['wsUrl'], 'triggers': conf['triggers'], 'triggerMode': conf['triggerMode'],
        'allowedUsers': conf['allowedUsers'], 'allowedChats': conf['allowedChats'],
        'totalTimeoutSec': conf['totalTimeoutSec'], 'dedupeTtlSec': conf['dedupeTtlSec'],
        'adminApiEnabled': bool(conf['adminToken']),
        'bots': [{'order': b['order'], 'id': b['id'], 'name': b['name'], 'role': b['role'],
                  'url': b['url'] or '(未填)', 'timeoutSec': b['timeoutSec'], 'retries': b['retries'],
                  'required': b['required'], 'onFailure': b['onFailure'],
                  'bodyMode': '自定义模板' if b['body'] is not None else '默认载荷',
                  'responsePath': b['responsePath'] or '(自动探测)'} for b in conf['bots']],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    if '--check' in sys.argv:
        sys.exit(_check())
    try:
        start()
    except KeyboardInterrupt:
        pass
