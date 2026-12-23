# -*- coding: utf-8 -*-
"""免费行情数据源适配器：baostock / akshare。

设计约束（对应页面「数据源 → 扩展源」展示的内容）：
1. 只用免费接口：
   · baostock：仅 login / logout / query_history_k_data_plus（免费，无 key、无订阅）。
   · akshare：仅白名单里的免费无鉴权历史接口（东财公开接口），不读取任何 token/key，
     配置里即使写了其它函数名也会被过滤，不可能调到付费 / 订阅 / 按量计费接口。
2. baostock 保守限流：最小调用间隔 + 每分钟上限 + 每日上限（默认 1s/20 次/1000 次，
   配置可调严但不可放宽到保守上限之上），避免触碰免费服务限制。
3. akshare 同样限流（默认 1s/30 次/1500 次）；东财免费接口触发限流/断连时立刻进入
   冷却，不连续重试，避免 IP 被更久封禁。
4. 统一具备：内存缓存（按标的+周期+复权+区间）、并发同 key 合并（single-flight）、
   失败分类、有限重试（指数退避）、超时保护、冷却期、最近错误记录与状态统计。
"""

import collections
import datetime
import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.environ.get('KLINE_DATASOURCES_CONF') or os.path.join(BASE_DIR, 'tools', 'datasources.json')

# akshare 明确允许调用的免费、无鉴权历史接口白名单（禁止付费/订阅/需要 token 的接口）
FREE_AK_INTERFACES = (
    'stock_zh_a_hist_em',
    'stock_zh_a_hist_min_em',
    'fund_etf_hist_em',
    'fund_etf_hist_min_em',
)

_DEF = {
    'baostock': {
        'enabled': True, 'minIntervalSec': 1.5, 'maxPerMinute': 15, 'maxPerDay': 600,
        'maxQueueWaitSec': 15.0, 'timeoutSec': 25.0, 'retries': 1, 'retryDelaySec': 1.0,
        'cacheTtlSec': 180.0, 'cooldownSec': 300.0,
    },
    'akshare': {
        'enabled': True, 'minIntervalSec': 1.0, 'maxPerMinute': 30, 'maxPerDay': 1500,
        'maxQueueWaitSec': 15.0, 'timeoutSec': 25.0, 'retries': 1, 'retryDelaySec': 1.5,
        'cacheTtlSec': 300.0, 'cooldownSec': 300.0,
    },
}
# 保守上限（配置不得放宽超过这些值；可以调得更严）
_SAFE_CAPS = {
    'baostock': {'minIntervalMin': 0.5, 'maxPerMinuteMax': 15, 'maxPerDayMax': 600},
    'akshare': {'minIntervalMin': 0.3, 'maxPerMinuteMax': 30, 'maxPerDayMax': 2000},
}
_INFO = {
    'baostock': {
        'name': 'baostock', 'title': 'baostock（证券宝）',
        'coverage': 'A 股 / 指数；日、周、月；5/15/30/60 分（不支持 1 分钟、ETF/可转债/北交所）',
        'interfaces': 'query_history_k_data_plus（免费）',
    },
    'akshare': {
        'name': 'akshare', 'title': 'akshare（东财免费接口）',
        'coverage': '沪深 A 股、ETF/LOF；日（本地聚合周/月/季/年）、1/5/15/30/60 分（指数/可转债/北交所暂不开放）',
        'interfaces': 'stock_zh_a_hist_em / stock_zh_a_hist_min_em / fund_etf_hist_em / fund_etf_hist_min_em（免费无 key）',
    },
}
_SOURCE_DEF = {
    'stockdb': ('本地行情库', True, True),
    'tdx': ('通达信离线', True, True),
    'tonline': ('通达信在线', True, True),
    'tx': ('腾讯行情', True, True),
    'em': ('东方财富', True, True),
    'sina': ('新浪行情', True, True),
    'abroad': ('外盘行情（新浪外盘 / yfinance / FBA）', True, True),
    'ifind': ('iFinD（同花顺）', False, False),
    'j10': ('金十数据', False, False),
}
_AK_UNSUPPORTED = 'akshare 适配器仅开放沪深 A 股与 ETF/LOF 的免费历史接口，指数/可转债/北交所/外围请切换其它数据源'
_BS_UNSUPPORTED = 'baostock 免费接口仅支持沪深 A 股与指数（不支持 ETF/LOF、可转债、北交所）；请切换其它数据源'

_CFG_LOCK = threading.Lock()
_CFG_CACHE = {'mtime': None, 'path': None, 'conf': None, 'error': ''}
_INIT_LOCK = threading.Lock()
_STATES = {}
_AK_MOD = None
_AK_ERR = ''
_BS_MOD = None
_BS_ERR = ''


class SourceError(Exception):
    def __init__(self, msg, kind='error', retry_after=0, source=''):
        Exception.__init__(self, msg)
        self.msg = str(msg or '数据源错误')
        self.kind = kind
        self.retry_after = float(retry_after or 0)
        self.source = source

    def __str__(self):
        return self.msg


def _clamp(v, lo, hi, dflt):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(dflt)
    if f != f or f in (float('inf'), float('-inf')):
        return float(dflt)
    return max(lo, min(hi, f))


def _load_conf():
    """读取 tools/datasources.json；按 mtime 缓存，改配置无需重启服务。"""
    path = CONF_PATH
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    with _CFG_LOCK:
        if _CFG_CACHE['path'] == path and _CFG_CACHE['mtime'] == mtime and _CFG_CACHE['conf'] is not None:
            return _CFG_CACHE['conf'], _CFG_CACHE['error']
        raw, err = {}, ''
        if mtime:
            try:
                with open(path, encoding='utf-8') as f:
                    raw = json.load(f) or {}
                if not isinstance(raw, dict):
                    raw = {}
                    err = '配置文件根节点不是 JSON 对象，已使用默认值'
            except Exception as e:
                raw = {}
                err = '读取配置文件失败（%s），已使用默认值' % str(e)[:80]
        conf = {}
        for src in ('baostock', 'akshare'):
            d = dict(_DEF[src])
            got = raw.get(src) if isinstance(raw.get(src), dict) else {}
            if 'enabled' in got:
                d['enabled'] = bool(got.get('enabled'))
            caps = _SAFE_CAPS[src]
            d['minIntervalSec'] = _clamp(got.get('minIntervalSec', d['minIntervalSec']),
                                         caps['minIntervalMin'], 60.0, d['minIntervalSec'])
            d['maxPerMinute'] = int(_clamp(got.get('maxPerMinute', d['maxPerMinute']),
                                           1, caps['maxPerMinuteMax'], d['maxPerMinute']))
            d['maxPerDay'] = int(_clamp(got.get('maxPerDay', d['maxPerDay']),
                                        1, caps['maxPerDayMax'], d['maxPerDay']))
            d['maxQueueWaitSec'] = _clamp(got.get('maxQueueWaitSec', d['maxQueueWaitSec']), 0.0, 25.0, d['maxQueueWaitSec'])
            d['timeoutSec'] = _clamp(got.get('timeoutSec', d['timeoutSec']), 3.0, 60.0, d['timeoutSec'])
            d['retries'] = int(_clamp(got.get('retries', d['retries']), 0, 3, d['retries']))
            d['retryDelaySec'] = _clamp(got.get('retryDelaySec', d['retryDelaySec']), 0.2, 10.0, d['retryDelaySec'])
            d['cacheTtlSec'] = _clamp(got.get('cacheTtlSec', d['cacheTtlSec']), 0.0, 3600.0, d['cacheTtlSec'])
            d['cooldownSec'] = _clamp(got.get('cooldownSec', d['cooldownSec']), 5.0, 3600.0, d['cooldownSec'])
            conf[src] = d
        sraw = raw.get('sources') if isinstance(raw.get('sources'), dict) else {}
        sources = {}
        for src, (_, dflt, implemented) in _SOURCE_DEF.items():
            got = sraw.get(src) if isinstance(sraw.get(src), dict) else {}
            sources[src] = {'enabled': bool(got.get('enabled', dflt)), 'implemented': implemented}
        for src in ('baostock', 'akshare'):
            sources[src] = {'enabled': bool(conf[src].get('enabled')), 'implemented': True}
        conf['sources'] = sources
        # akshare 接口白名单：只允许 FREE_AK_INTERFACES；配置只能收窄，不能放开其它接口
        araw = raw.get('akshare') if isinstance(raw.get('akshare'), dict) else {}
        want = araw.get('allowedInterfaces')
        blocked = []
        if isinstance(want, list):
            allowed = [str(x) for x in want if str(x) in FREE_AK_INTERFACES]
            blocked = [str(x) for x in want if str(x) not in FREE_AK_INTERFACES]
        else:
            allowed = list(FREE_AK_INTERFACES)
        if not allowed:
            allowed = list(FREE_AK_INTERFACES)
        conf['akshare']['allowedInterfaces'] = allowed
        conf['akshare']['blockedInterfaces'] = blocked
        conf['policy'] = 'free-only'
        conf['configError'] = err
        _CFG_CACHE.update({'mtime': mtime, 'path': path, 'conf': conf, 'error': err})
        return conf, err


def _get_cfg(src):
    conf, err = _load_conf()
    return conf[src], conf


def source_enabled(src):
    """返回源级启用开关；未知源不拦截旧调用，显式停用才跳过。"""
    conf, _ = _load_conf()
    return bool(conf.get('sources', {}).get(src, {}).get('enabled', True))


def update_source(src, changes):
    """只修改 enabled / 适配器既有保守限流值；未知键、未接入源或非法值直接拒绝。"""
    src = str(src or '').strip().lower()
    with _CFG_LOCK:
        raw = {}
        if os.path.exists(CONF_PATH):
            with open(CONF_PATH, encoding='utf-8') as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError('配置文件根节点不是 JSON 对象')
        if src in ('baostock', 'akshare'):
            caps = _SAFE_CAPS[src]
            limits = {
                'minIntervalSec': (caps['minIntervalMin'], 60.0, False),
                'maxPerMinute': (1, caps['maxPerMinuteMax'], True),
                'maxPerDay': (1, caps['maxPerDayMax'], True),
                'maxQueueWaitSec': (0.0, 25.0, False), 'timeoutSec': (3.0, 60.0, False),
                'retries': (0, 3, True), 'retryDelaySec': (0.2, 10.0, False),
                'cacheTtlSec': (0.0, 3600.0, False), 'cooldownSec': (5.0, 3600.0, False),
            }
            target = raw.setdefault(src, {})
            if not isinstance(target, dict):
                raise ValueError('%s 配置不是 JSON 对象' % src)
        elif src in _SOURCE_DEF and _SOURCE_DEF[src][2]:
            limits = {}
            target = raw.setdefault('sources', {}).setdefault(src, {})
            if not isinstance(target, dict):
                raise ValueError('sources.%s 配置不是 JSON 对象' % src)
        elif src in _SOURCE_DEF:
            raise ValueError('%s 当前未接入，不能启用' % src)
        else:
            raise ValueError('未知数据源：%s' % src)
        if not isinstance(changes, dict) or not changes:
            raise ValueError('没有可保存的配置项')
        for key, val in changes.items():
            if key == 'enabled':
                if not isinstance(val, bool):
                    raise ValueError('enabled 必须为布尔值')
                target[key] = val
                continue
            if key not in limits:
                raise ValueError('%s 不支持配置项：%s' % (src, key))
            lo, hi, is_int = limits[key]
            try:
                num = float(val)
            except (TypeError, ValueError):
                raise ValueError('%s 必须为数字' % key)
            if num != num or num in (float('inf'), float('-inf')) or not (lo <= num <= hi):
                raise ValueError('%s 超出允许范围 %s ~ %s' % (key, lo, hi))
            if is_int and num != int(num):
                raise ValueError('%s 必须为整数' % key)
            target[key] = int(num) if is_int else num
        tmp = CONF_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
            f.write('\n')
        os.replace(tmp, CONF_PATH)
        _CFG_CACHE.update({'mtime': None, 'path': None, 'conf': None, 'error': ''})


def _st(src):
    with _INIT_LOCK:
        s = _STATES.get(src)
        if s is None:
            s = {
                'lock': threading.Lock(),
                'gate_lock': threading.Lock(),
                'call_lock': threading.Lock(),
                'gate': {'minute': collections.deque(), 'day_key': '', 'day_count': 0, 'next_allowed': 0.0},
                'cache': collections.OrderedDict(),
                'pending': {},
                'stats': {'requests': 0, 'cacheHits': 0, 'ok': 0, 'failed': 0,
                          'rateLimited': 0, 'retries': 0, 'coalesced': 0, 'timeouts': 0},
                'last_error': '', 'last_error_kind': '', 'last_error_at': 0.0,
                'last_success_at': 0.0, 'last_latency_ms': 0,
                'cooldown_until': 0.0,
                'bs': False,  # baostock 是否已登录
            }
            _STATES[src] = s
        return s


def _installed(src):
    mod = 'baostock' if src == 'baostock' else 'akshare'
    try:
        return importlib.util.find_spec(mod) is not None
    except Exception:
        return False


def _version(src):
    dist = 'baostock' if src == 'baostock' else 'akshare'
    try:
        return importlib.metadata.version(dist)
    except Exception:
        return ''


def _now_text(ts):
    if not ts:
        return ''
    try:
        return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))
    except Exception:
        return ''


def _cache_get(st, key, ttl):
    now = time.time()
    with st['lock']:
        item = st['cache'].get(key)
        if not item:
            return None
        at, bars, src = item
        if ttl <= 0 or now - at > ttl:
            st['cache'].pop(key, None)
            return None
        try:
            st['cache'].move_to_end(key)
        except Exception:
            pass
        st['stats']['cacheHits'] += 1
        return list(bars), src


def _cache_put(st, key, bars, src):
    with st['lock']:
        st['cache'][key] = (time.time(), list(bars), src)
        try:
            st['cache'].move_to_end(key)
        except Exception:
            pass
        while len(st['cache']) > 240:
            st['cache'].popitem(last=False)


def _gate_reserve(src, cfg, st):
    """保守限流：按 间隔 / 每分钟 / 每日 预约一次调用名额；超限或排队过久直接拒绝并给等待时间。"""
    now = time.time()
    with st['gate_lock']:
        g = st['gate']
        dq = g['minute']
        while dq and dq[0] <= now - 60.0:
            dq.popleft()
        if st['cooldown_until'] > now:
            rem = st['cooldown_until'] - now
            raise SourceError('%s 冷却中，约 %d 秒后可重试（上次错误：%s）'
                              % (src, int(rem + 0.999), (st['last_error'] or '无')[:120]),
                              'cooldown', retry_after=rem, source=src)
        day_key = time.strftime('%Y-%m-%d')
        if g['day_key'] != day_key:
            g['day_key'] = day_key
            g['day_count'] = 0
        if g['day_count'] >= cfg['maxPerDay']:
            st['stats']['rateLimited'] += 1
            _msg = '%s 已达保守日调用上限（%d 次/日，免费额度保护），明日自动恢复' % (src, cfg['maxPerDay'])
            st['last_error'] = _msg; st['last_error_kind'] = 'limit'; st['last_error_at'] = now
            raise SourceError(_msg, 'limit', source=src)
        earliest = max(now, g['next_allowed'])
        if len(dq) >= cfg['maxPerMinute']:
            earliest = max(earliest, dq[0] + 60.05)
        wait = max(0.0, earliest - now)
        if wait > cfg['maxQueueWaitSec']:
            st['stats']['rateLimited'] += 1
            _msg = ('%s 保守限流中：约 %d 秒后才有空位（限制：间隔≥%.1fs、≤%d 次/分、≤%d 次/日）'
                    % (src, int(wait + 0.999), cfg['minIntervalSec'], cfg['maxPerMinute'], cfg['maxPerDay']))
            st['last_error'] = _msg; st['last_error_kind'] = 'limit'; st['last_error_at'] = now
            raise SourceError(_msg, 'limit', retry_after=wait, source=src)
        g['next_allowed'] = earliest + cfg['minIntervalSec']
        dq.append(earliest)
        g['day_count'] += 1
        return wait


def _call_with_timeout(st, src, fn, timeout):
    """在守护线程里执行外部调用，避免 socket 卡死拖住请求线程；超时后保持锁等待旧调用自然结束。"""
    if not st['call_lock'].acquire(timeout=max(1.0, timeout)):
        raise SourceError('%s 上一次外部请求尚未结束（排队超时 / 可能超时挂起），请稍后重试' % src, 'busy', source=src)
    box = {}
    ev = threading.Event()

    def runner():
        try:
            box['v'] = fn()
        except BaseException as e:  # noqa: BLE001
            box['e'] = e
        finally:
            ev.set()
            try:
                st['call_lock'].release()
            except RuntimeError:
                pass

    threading.Thread(target=runner, daemon=True, name='src-%s-call' % src).start()
    if not ev.wait(timeout):
        raise SourceError('%s 调用超时（%gs）' % (src, timeout), 'timeout', source=src)
    if 'e' in box:
        raise box['e']
    return box.get('v')


def _classify(src, e):
    if isinstance(e, SourceError):
        if not e.source:
            e.source = src
        return e
    msg = str(e) or type(e).__name__
    cname = type(e).__name__
    low = (cname + ' ' + msg).lower()
    if src == 'akshare':
        if any(k in low for k in ('push2ratelimiterror', '限流', 'rate limit', 'too many requests', '429',
                                  'remote end closed', 'proxyerror', 'connection aborted', 'connection reset')):
            return SourceError('akshare 免费接口触发限流/连接被断开（东财 push2 保护）：%s；已进入冷却，'
                               '请稍后重试或切换其它数据源' % msg[:160], 'rate_limit',
                               retry_after=300, source=src)
        if any(k in low for k in ('timeout', 'timed out', 'read timed out')):
            return SourceError('akshare 接口请求超时：%s' % msg[:140], 'timeout', source=src)
        return SourceError('akshare 调用失败（%s）：%s' % (cname, msg[:180]), 'network', source=src)
    if any(k in low for k in ('timeout', 'timed out')):
        return SourceError('baostock 调用超时：%s' % msg[:140], 'timeout', source=src)
    if any(k in low for k in ('refused', 'reset', 'eof', 'socket', 'network', 'connection', 'proxy', 'ssl')):
        return SourceError('baostock 网络连接异常：%s' % msg[:160], 'network', source=src)
    return SourceError('baostock 调用失败（%s）：%s' % (cname, msg[:160]), 'error', source=src)


def _record_success(src, st, ms, bars, disp_src):
    with st['lock']:
        st['stats']['ok'] += 1
        st['last_latency_ms'] = int(ms)
        st['last_success_at'] = time.time()
        st['last_error'] = ''
        st['last_error_kind'] = ''
        st['cooldown_until'] = 0.0
    try:
        print('[ds:%s] ok %d bars %.0fms -> %s' % (src, len(bars or []), ms, (disp_src or '')[:80]), flush=True)
    except Exception:
        pass


def _record_failure(src, cfg, st, err):
    now = time.time()
    cooldown = 0.0
    try:
        print('[ds:%s] FAIL[%s] %s' % (src, err.kind, str(err)[:220]), flush=True)
    except Exception:
        pass
    with st['lock']:
        st['stats']['failed'] += 1
        if err.kind == 'timeout':
            st['stats']['timeouts'] += 1
        st['last_error'] = str(err)[:300]
        st['last_error_kind'] = err.kind
        st['last_error_at'] = now
    if err.kind in ('rate_limit',):
        cooldown = max(cfg['cooldownSec'], err.retry_after or 0.0, 300.0)
    elif err.kind in ('auth', 'busy'):
        cooldown = max(cfg['cooldownSec'], 60.0)
    elif err.kind in ('timeout', 'network'):
        cooldown = min(60.0, max(10.0, cfg['cooldownSec']))
    elif err.kind == 'login':
        cooldown = max(30.0, min(cfg['cooldownSec'], 300.0))
    elif err.kind == 'limit':
        cooldown = min(max(err.retry_after or 60.0, 15.0), 120.0)
    if cooldown > 0:
        st['cooldown_until'] = now + cooldown


# ---------------- 代码 / 周期标准化 ----------------
def _norm_code(code):
    c = re.sub(r'[^0-9]', '', str(code or '').replace('sh', '').replace('sz', '').replace('bj', ''))
    return c.zfill(6)[-6:] if c else ''


def _is_etf(c):
    return bool(re.match(r'^(5\d{5}|1[5-8]\d{4})$', c))


def _is_stock(c):
    return bool(re.match(r'^(0|3|6)\d{5}$', c))


def _is_supported(src, code, market, period):
    c = _norm_code(code)
    p = str(period)
    try:
        mk = int(market)
    except (TypeError, ValueError):
        mk = 1 if c[:1] in ('5', '6', '9') else 0
    if src == 'baostock':
        if p == '7':
            raise SourceError('baostock 免费接口不提供 1 分钟线（支持 5/15/30/60 分与日/周/月）；请切换周期或其它数据源',
                              'unsupported', source=src)
        if p not in ('0', '1', '2', '3', '4', '5', '6', '10', '11', '12'):
            raise SourceError('baostock 适配器不支持周期 %s' % p, 'unsupported', source=src)
        if not re.match(r'^(0|3|6)\d{5}$', c):
            raise SourceError(_BS_UNSUPPORTED, 'unsupported', source=src)
        return c
    if p not in ('0', '1', '2', '3', '4', '5', '6', '7', '10', '11', '12'):
        raise SourceError('akshare 适配器不支持周期 %s' % p, 'unsupported', source=src)
    is_index = (mk == 1 and c.startswith('000')) or (mk == 0 and c.startswith('399'))
    if is_index or not (_is_stock(c) or _is_etf(c)):
        raise SourceError(_AK_UNSUPPORTED, 'unsupported', source=src)
    return c


def _norm_dt_text(s):
    s = str(s or '').strip().replace('/', '-').replace('T', ' ')
    m = re.search(r'(\d{4})-(\d{1,2})-(\d{1,2})(?:[ ](\d{1,2}):(\d{2}))?', s)
    if not m:
        return ''
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if m.group(4) is not None:
        return '%04d-%02d-%02d %02d:%s' % (y, mo, d, int(m.group(4)), m.group(5))
    return '%04d-%02d-%02d' % (y, mo, d)


def _agg_seconds(bars, n):
    """把已排序的分钟线按连续 n 根合并（同一天内），时间取组内最后一根。"""
    out, cur, cnt, prev_day = [], None, 0, ''
    for b in bars:
        day = str(b.get('d') or '')[:10]
        if day != prev_day and cur is not None:
            out.append(cur)
            cur, cnt = None, 0
        prev_day = day
        if cur is None:
            cur = dict(b)
            cnt = 1
        else:
            cur['h'] = max(cur['h'], b['h'])
            cur['l'] = min(cur['l'], b['l'])
            cur['c'] = b['c']
            cur['v'] = cur.get('v', 0) + b.get('v', 0)
            cur['a'] = cur.get('a', 0) + b.get('a', 0)
            cur['d'] = b['d']
            cnt += 1
        if cnt >= n:
            out.append(cur)
            cur, cnt = None, 0
    if cur is not None:
        out.append(cur)
    return out


def _agg_daily(bars, mode):
    """按自然周/月/季/年把日线聚合（周按 ISO 周，与在线源一致）。"""
    out, cur, curkey = [], None, None
    for b in sorted(bars, key=lambda x: str(x.get('d') or '')):
        d = str(b.get('d') or '')[:10]
        if len(d) < 10:
            continue
        if mode == 'week':
            try:
                y, w, _ = datetime.date(int(d[:4]), int(d[5:7]), int(d[8:10])).isocalendar()
                k = '%04d-%02d' % (y, w)
            except Exception:
                continue
        elif mode == 'month':
            k = d[:7]
        elif mode == 'quarter':
            try:
                k = d[:4] + str((int(d[5:7]) - 1) // 3)
            except Exception:
                continue
        else:
            k = d[:4]
        if cur is not None and k == curkey:
            cur['h'] = max(cur['h'], b['h'])
            cur['l'] = min(cur['l'], b['l'])
            cur['c'] = b['c']
            cur['v'] = cur.get('v', 0) + b.get('v', 0)
            cur['a'] = cur.get('a', 0) + b.get('a', 0)
            cur['d'] = d
        else:
            if cur is not None:
                out.append(cur)
            cur = {'d': d, 'o': b['o'], 'h': b['h'], 'l': b['l'], 'c': b['c'],
                   'v': b.get('v', 0), 'a': b.get('a', 0)}
            curkey = k
    if cur is not None:
        out.append(cur)
    return out


def _agg_months(bars, n):
    out = []
    src = sorted(bars, key=lambda x: str(x.get('d') or ''))
    for i in range(0, len(src), n):
        part = src[i:i + n]
        if not part:
            continue
        out.append({'d': part[-1]['d'], 'o': part[0]['o'], 'h': max(b['h'] for b in part),
                    'l': min(b['l'] for b in part), 'c': part[-1]['c'],
                    'v': sum(b.get('v', 0) for b in part), 'a': sum(b.get('a', 0) for b in part)})
    return out


def _fq_text(fq):
    return '前复权' if int(fq or 0) == 1 else ('后复权' if int(fq or 0) == 2 else '不复权')


def _label(src, period, fq, extra=''):
    parts = [_fq_text(fq)] if str(period) not in ('0', '1', '2', '3', '7', '12') else ['不复权']
    if extra:
        parts.append(extra)
    return '%s(%s)' % (src, '·'.join(parts))


# ---------------- baostock ----------------
def _bs_import():
    global _BS_MOD, _BS_ERR
    if _BS_MOD is not None:
        return _BS_MOD
    try:
        import baostock as _b  # noqa: WPS433
        _BS_MOD = _b
        return _BS_MOD
    except Exception as e:  # noqa: BLE001
        _BS_ERR = str(e)
        raise SourceError('baostock 未安装或导入失败：%s（请执行 pip install baostock）' % str(e)[:120],
                          'missing', source='baostock')


def _bs_ensure_login(st, force=False):
    bs = _bs_import()
    if st.get('bs') and not force:
        return bs
    try:
        lg = bs.login()
        code = str(getattr(lg, 'error_code', ''))
        if code != '0':
            raise SourceError('baostock 登录失败 [%s]：%s' % (code, getattr(lg, 'error_msg', '') or '未知错误'),
                              'login', source='baostock')
    except SourceError:
        raise
    except Exception as e:  # noqa: BLE001
        raise _classify('baostock', e)
    st['bs'] = True
    return bs


def _parse_bs_rows(rs, is_min):
    fields = list(getattr(rs, 'fields', []) or [])
    idx = {name: i for i, name in enumerate(fields)}
    out = []
    while rs.next():
        row = rs.get_row_data()
        try:
            if is_min:
                t = str(row[idx.get('time', idx.get('date', 0))] or '')
                digits = re.sub(r'\D', '', t)
                if len(digits) >= 12:
                    d = '%s-%s-%s %s:%s' % (digits[0:4], digits[4:6], digits[6:8], digits[8:10], digits[10:12])
                else:
                    d = _norm_dt_text(row[idx['date']]) + ' ' + _norm_dt_text(row[idx['time']])[-5:]
            else:
                d = _norm_dt_text(row[idx['date']])
            o = float(row[idx['open']]); h = float(row[idx['high']])
            l = float(row[idx['low']]); c = float(row[idx['close']])
            v = float(row[idx['volume']] or 0) if idx.get('volume') is not None else 0.0
            a = float(row[idx['amount']] or 0) if idx.get('amount') is not None else 0.0
        except Exception:
            continue
        if not d or not (o > 0 and h > 0 and l > 0 and c > 0):
            continue
        out.append({'d': d, 'o': o, 'h': h, 'l': l, 'c': c, 'v': v, 'a': a})
    out.sort(key=lambda x: x['d'])
    # 去重（同时间保留最后一根）
    ded = []
    for b in out:
        if ded and ded[-1]['d'] == b['d']:
            ded[-1] = b
        else:
            ded.append(b)
    return ded


def _bs_raw(code, market, period, fq, start_dt=None, end_dt=None):
    cfg, _ = _get_cfg('baostock')
    st = _st('baostock')
    c = _norm_code(code)
    mk = 'sh' if int(market) == 1 else 'sz'
    sym = '%s.%s' % (mk, c)
    p = str(period)
    is_min = p in ('0', '1', '2', '3', '12')
    freq = {'4': 'd', '5': 'w', '6': 'm', '10': 'm', '11': 'm',
            '0': '5', '1': '15', '2': '30', '3': '60', '12': '60'}.get(p)
    if not freq:
        raise SourceError('baostock 适配器不直接支持周期 %s' % p, 'unsupported', source='baostock')
    today = datetime.date.today()
    if start_dt is None:
        if is_min:
            # 分钟历史默认窗口：够缠论结构又不过度拉长单次请求（免费接口更稳）
            _days = {'0': 45, '1': 90, '2': 180, '3': 365, '12': 365}.get(p, 90)
            sday = today - datetime.timedelta(days=_days)
            eday = today
        else:
            sday, eday = datetime.date(1990, 1, 1), today
    else:
        sday = start_dt.date() if isinstance(start_dt, datetime.datetime) else start_dt
        eday = (end_dt.date() if isinstance(end_dt, datetime.datetime) else end_dt) if end_dt else today
    if is_min:
        fields = 'date,time,code,open,high,low,close,volume,amount,adjustflag'
        adj = '3'      # 分钟线按不复权（与项目其它分钟源一致）
    else:
        fields = 'date,code,open,high,low,close,volume,amount,adjustflag'
        adj = {'0': '3', '1': '2', '2': '1'}.get(str(int(fq or 0)), '3')
    def _do():
        bs = _bs_ensure_login(st)
        rs = bs.query_history_k_data_plus(sym, fields, start_date=sday.strftime('%Y-%m-%d'),
                                          end_date=eday.strftime('%Y-%m-%d'), frequency=freq,
                                          adjustflag=adj)
        ec = str(getattr(rs, 'error_code', ''))
        if ec != '0':
            em = str(getattr(rs, 'error_msg', '') or '')
            # 会话失效时重登一次再查
            if any(k in em for k in ('登录', '未登录', '会话', 'login')):
                try:
                    bs.logout()
                except Exception:
                    pass
                st['bs'] = False
                bs = _bs_ensure_login(st, force=True)
                rs = bs.query_history_k_data_plus(sym, fields, start_date=sday.strftime('%Y-%m-%d'),
                                                  end_date=eday.strftime('%Y-%m-%d'), frequency=freq,
                                                  adjustflag=adj)
                ec = str(getattr(rs, 'error_code', ''))
                em = str(getattr(rs, 'error_msg', '') or '')
            if ec != '0':
                kind = 'auth' if ('登录' in em or ec.startswith('10002')) else (
                    'unsupported' if ec in ('10004012',) else 'error')
                raise SourceError('baostock 返回错误 [%s]：%s' % (ec, em[:160]), kind, source='baostock')
        return _parse_bs_rows(rs, is_min)
    return _do()


# ---------------- akshare ----------------
def _ak_import():
    global _AK_MOD, _AK_ERR
    if _AK_MOD is not None:
        return _AK_MOD
    try:
        import akshare as _ak  # noqa: WPS433
        _AK_MOD = _ak
        return _AK_MOD
    except Exception as e:  # noqa: BLE001
        _AK_ERR = str(e)
        raise SourceError('akshare 未安装或导入失败：%s（请执行 pip install akshare）' % str(e)[:120],
                          'missing', source='akshare')


def _ak_fn(name):
    cfg, _ = _get_cfg('akshare')
    allowed = cfg.get('allowedInterfaces') or FREE_AK_INTERFACES
    if name not in FREE_AK_INTERFACES or name not in allowed:
        raise SourceError('akshare 接口 %s 不在免费白名单内，已拒绝调用' % name, 'unsupported', source='akshare')
    ak = _ak_import()
    fn = getattr(ak, name, None)
    if fn is None:
        raise SourceError('当前 akshare 版本没有免费接口 %s（可能需要升级 akshare，或该接口已改名）' % name,
                          'unsupported', source='akshare')
    return fn


def _num(v):
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(',', '')
    if not s or s in ('-', '--', 'None', 'nan', 'NaN'):
        return 0.0
    try:
        return float(s)
    except Exception:
        return 0.0


def _pick_col(cols, cands):
    for c in cands:
        if c in cols:
            return c
    low = {str(x).lower(): x for x in cols}
    for c in cands:
        if c.lower() in low:
            return low[c.lower()]
    return None


def _ak_df_bars(df, is_min):
    if df is None or getattr(df, 'empty', True):
        return []
    cols_obj = getattr(df, 'columns', None)
    cols = list(cols_obj) if cols_obj is not None else []
    ck_date = _pick_col(cols, ['时间', '日期', 'date', 'time', 'day'])
    ck_o = _pick_col(cols, ['开盘', 'open'])
    ck_h = _pick_col(cols, ['最高', 'high'])
    ck_l = _pick_col(cols, ['最低', 'low'])
    ck_c = _pick_col(cols, ['收盘', 'close'])
    ck_v = _pick_col(cols, ['成交量', 'volume', 'vol'])
    ck_a = _pick_col(cols, ['成交额', 'amount'])
    if not all([ck_date, ck_o, ck_h, ck_l, ck_c]):
        raise SourceError('akshare 返回列不符合预期：%s' % ','.join(str(x) for x in cols[:10])[:160],
                          'parse', source='akshare')
    out = []
    for rec in df.to_dict('records'):
        dv = rec.get(ck_date)
        try:
            if hasattr(dv, 'strftime'):
                d = dv.strftime('%Y-%m-%d %H:%M' if is_min else '%Y-%m-%d')
            else:
                d = _norm_dt_text(dv)
        except Exception:
            d = _norm_dt_text(dv)
        if not d:
            continue
        o = _num(rec.get(ck_o)); h = _num(rec.get(ck_h)); l = _num(rec.get(ck_l)); c = _num(rec.get(ck_c))
        if not (o > 0 and h > 0 and l > 0 and c > 0):
            continue
        out.append({'d': d, 'o': o, 'h': h, 'l': l, 'c': c,
                    'v': _num(rec.get(ck_v)) if ck_v else 0.0,
                    'a': _num(rec.get(ck_a)) if ck_a else 0.0})
    out.sort(key=lambda x: x['d'])
    ded = []
    for b in out:
        if ded and ded[-1]['d'] == b['d']:
            ded[-1] = b
        else:
            ded.append(b)
    return ded


def _ak_raw(code, market, period, fq, start_dt=None, end_dt=None):
    c = _norm_code(code)
    p = str(period)
    today = datetime.date.today()
    etf = _is_etf(c)
    adjust = '' if str(period) in ('0', '1', '2', '3', '7') else (
        'qfq' if int(fq or 0) == 1 else ('hfq' if int(fq or 0) == 2 else ''))
    if p in ('0', '1', '2', '3', '7', '12'):
        pmap = {'7': '1', '0': '5', '1': '15', '2': '30', '3': '60', '12': '60'}
        akp = pmap[p]
        if start_dt is not None:
            sd = start_dt if isinstance(start_dt, datetime.datetime) else datetime.datetime.combine(start_dt, datetime.time(9, 30))
            ed = (end_dt if isinstance(end_dt, datetime.datetime) else datetime.datetime.combine(end_dt or today, datetime.time(15, 0)))
        else:
            days = 5 if akp == '1' else (90 if akp == '5' else 180)
            sd = datetime.datetime.combine(today - datetime.timedelta(days=days), datetime.time(9, 30))
            ed = datetime.datetime.now().replace(hour=15, minute=0, second=0, microsecond=0)
        sds = sd.strftime('%Y-%m-%d %H:%M:%S')
        eds = ed.strftime('%Y-%m-%d %H:%M:%S')
        fn = _ak_fn('fund_etf_hist_min_em' if etf else 'stock_zh_a_hist_min_em')
        def _do():
            df = fn(symbol=c, period=akp, adjust='', start_date=sds, end_date=eds)
            return _ak_df_bars(df, True)
        return _do()
    # 日/周/月/季/年：统一取东财日线（免费），周/月/季/年在本地聚合
    if start_dt is not None:
        sday = start_dt.date() if isinstance(start_dt, datetime.datetime) else start_dt
        eday = (end_dt.date() if isinstance(end_dt, datetime.datetime) else end_dt) if end_dt else today
    else:
        sday, eday = datetime.date(1990, 1, 1), today
    fn = _ak_fn('fund_etf_hist_em' if etf else 'stock_zh_a_hist_em')
    sds, eds = sday.strftime('%Y%m%d'), eday.strftime('%Y%m%d')
    def _do():
        df = fn(symbol=c, period='daily', start_date=sds, end_date=eds, adjust=adjust)
        return _ak_df_bars(df, False)
    return _do()


def _raw_fetch(src, code, market, period, fq, start_dt, end_dt):
    if src == 'baostock':
        return _bs_raw(code, market, period, fq, start_dt, end_dt)
    if src == 'akshare':
        return _ak_raw(code, market, period, fq, start_dt, end_dt)
    raise SourceError('未知数据源：%s' % src, 'unsupported', source=str(src))


def _post_process(src, period, fq, bars, start_dt, end_dt):
    p = str(period)
    extra = ''
    if p in ('5', '6', '10', '11', '12') and src == 'baostock':
        # 周/月由 baostock 接口直接返回；季/年由月线聚合
        if p == '10':
            bars = _agg_months(bars, 3); extra = '季线聚合'
        elif p == '11':
            bars = _agg_months(bars, 12); extra = '年线聚合'
    elif src == 'akshare':
        if p == '5':
            bars = _agg_daily(bars, 'week'); extra = '周线聚合'
        elif p == '6':
            bars = _agg_daily(bars, 'month'); extra = '月线聚合'
        elif p == '10':
            bars = _agg_daily(bars, 'quarter'); extra = '季线聚合'
        elif p == '11':
            bars = _agg_daily(bars, 'year'); extra = '年线聚合'
    if p == '12':
        bars = _agg_seconds(bars, 2); extra = '120分聚合'
    label = _label(src, p, fq, extra)
    return bars, label


def fetch(source, code, market, period, fq=0, start_dt=None, end_dt=None):
    """统一取数入口：返回 (bars, source_label)，失败抛 SourceError（带中文原因）。"""
    src = str(source or '').lower()
    if src not in ('baostock', 'akshare'):
        raise SourceError('未知扩展数据源：%s' % src, 'unsupported')
    conf, _ = _load_conf()
    cfg = conf[src]
    p = str(period)
    # 先做最便宜的检查：停用/未安装/标的不支持，不消耗限流名额（同时记入面板最近错误）
    st_pre = _st(src)
    try:
        if not cfg.get('enabled'):
            raise SourceError('%s 适配器已在 tools/datasources.json 中停用（enabled=false）' % src,
                              'disabled', source=src)
        if not _installed(src):
            hint = 'pip install baostock' if src == 'baostock' else 'pip install akshare'
            raise SourceError('%s 未安装：请在运行服务的 Python 环境执行 %s 后重试' % (src, hint),
                              'missing', source=src)
        c = _is_supported(src, code, market, p)
    except SourceError as e:
        _record_failure(src, cfg, st_pre, e)
        raise
    try:
        fq = int(fq or 0)
    except (TypeError, ValueError):
        fq = 0
    if fq not in (0, 1, 2):
        fq = 0
    # 周/月/季/年统一由日线本地聚合、120 分由 60 分聚合：共享同一份基础周期缓存，
    # 减少免费接口调用次数（baostock 的周/月原生查询也更慢、更容易触发限流）。
    if p in ('5', '6', '10', '11', '12'):
        base_p = '4' if p in ('5', '6', '10', '11') else '3'
        base_bars, base_label = fetch(src, code, market, base_p, fq, start_dt, end_dt)
        if p == '5':
            bars = _agg_daily(base_bars, 'week'); extra = '周线聚合'
        elif p == '6':
            bars = _agg_daily(base_bars, 'month'); extra = '月线聚合'
        elif p == '10':
            bars = _agg_daily(base_bars, 'quarter'); extra = '季线聚合'
        elif p == '11':
            bars = _agg_daily(base_bars, 'year'); extra = '年线聚合'
        else:
            bars = _agg_seconds(base_bars, 2); extra = '120分聚合'
        label = '%s(%s)' % (base_label, extra)
        if not bars:
            raise SourceError('%s %s聚合结果为空' % (src, extra), 'empty', source=src)
        st = _st(src)
        key = (c, int(market), p, fq,
               start_dt.strftime('%Y-%m-%d %H:%M') if isinstance(start_dt, datetime.datetime) else (str(start_dt or '')[:10]),
               end_dt.strftime('%Y-%m-%d %H:%M') if isinstance(end_dt, datetime.datetime) else (str(end_dt or '')[:10]))
        _cache_put(st, key, bars, label)
        return bars, label
    st = _st(src)
    key = (c, int(market), p, fq,
           start_dt.strftime('%Y-%m-%d %H:%M') if isinstance(start_dt, datetime.datetime) else (str(start_dt or '')[:10]),
           end_dt.strftime('%Y-%m-%d %H:%M') if isinstance(end_dt, datetime.datetime) else (str(end_dt or '')[:10]))
    ttl = cfg['cacheTtlSec']
    hit = _cache_get(st, key, ttl)
    if hit:
        return hit
    # single-flight：同一 key 已有人请求时等待结果，避免重复消耗免费配额
    owner = False
    ev = None
    for _round in range(2):
        with st['lock']:
            item = st['cache'].get(key)
            if item and ttl > 0 and time.time() - item[0] <= ttl:
                st['stats']['cacheHits'] += 1
                return list(item[1]), item[2]
            ev_old = st['pending'].get(key)
            if ev_old is None:
                ev = threading.Event()
                st['pending'][key] = ev
                owner = True
                break
        # 已有相同请求：等它完成（有冷却/错误时不会久等）
        st['stats']['coalesced'] += 1
        ev_old.wait(timeout=min(40.0, cfg['timeoutSec'] * 2 + 8))
    if not owner:
        raise SourceError('%s 相同请求仍在处理中，请稍后重试（已合并重复调用）' % src, 'busy', source=src)
    t0 = time.time()
    try:
        attempts = 1 + int(cfg['retries'])
        last_err = None
        bars = []
        label = ''
        for i in range(attempts):
            if i:
                with st['lock']:
                    st['stats']['retries'] += 1
                time.sleep(cfg['retryDelaySec'] * i)
            wait = _gate_reserve(src, cfg, st)
            if wait > 0:
                time.sleep(wait)
            # 等待期间可能已被别的失败调用置入冷却
            if st['cooldown_until'] > time.time():
                raise SourceError('%s 冷却中，约 %d 秒后可重试' %
                                  (src, int(st['cooldown_until'] - time.time() + 0.999)),
                                  'cooldown', source=src)
            with st['lock']:
                st['stats']['requests'] += 1
            try:
                raw = _call_with_timeout(st, src, lambda: _raw_fetch(src, c, market, p, fq, start_dt, end_dt),
                                         cfg['timeoutSec'])
                if not raw:
                    raise SourceError('%s 未返回该标的/区间的 K 线数据（代码不支持、停牌或时间范围无数据）' % src,
                                      'empty', source=src)
                bars, label = _post_process(src, p, fq, raw, start_dt, end_dt)
                if not bars:
                    raise SourceError('%s 返回数据为空' % src, 'empty', source=src)
                last_err = None
                break
            except SourceError as e:
                last_err = _classify(src, e)
                if last_err.kind in ('unsupported', 'missing', 'empty', 'disabled', 'parse', 'rate_limit', 'timeout'):
                    break
                if i + 1 >= attempts:
                    break
            except Exception as e:  # noqa: BLE001
                last_err = _classify(src, e)
                if last_err.kind in ('unsupported', 'missing', 'empty', 'parse', 'rate_limit'):
                    break
                if i + 1 >= attempts:
                    break
        if last_err is not None:
            _record_failure(src, cfg, st, last_err)
            raise last_err
        ms = (time.time() - t0) * 1000.0
        _cache_put(st, key, bars, label)
        _record_success(src, st, ms, bars, label)
        return bars, label
    finally:
        with st['lock']:
            if st['pending'].get(key) is ev:
                st['pending'].pop(key, None)
        try:
            ev.set()
        except Exception:
            pass


def hist_fetch(source, code, market, period, fq, start_dt, end_dt):
    """历史区间拉取：返回 (bars, source_label)；异常抛 SourceError。"""
    bars, label = fetch(source, code, market, period, fq, start_dt, end_dt)
    return bars, label


def _limit_text(src, cfg):
    bits = ['免费接口', '间隔≥%gs' % cfg['minIntervalSec'], '≤%d 次/分' % cfg['maxPerMinute'],
            '≤%d 次/日' % cfg['maxPerDay'], '超时 %gs' % cfg['timeoutSec'],
            '重试 %d 次' % cfg['retries'], '缓存 %gs' % cfg['cacheTtlSec']]
    return ' · '.join(bits)


def status():
    """供 /api/datasources 与数据源面板使用：启用状态、免费标识、限流使用量与错误信息。"""
    conf, cfg_err = _load_conf()
    now = time.time()
    out = {}
    for src in ('baostock', 'akshare'):
        cfg = conf[src]
        st = _st(src)
        with st['gate_lock']:
            g = st['gate']
            dq = g['minute']
            while dq and dq[0] <= now - 60.0:
                dq.popleft()
            day_key = time.strftime('%Y-%m-%d')
            day_used = g['day_count'] if g['day_key'] == day_key else 0
            minute_used = len(dq)
            next_wait = max(0.0, g['next_allowed'] - now)
            day_used = min(day_used, cfg['maxPerDay'])
        with st['lock']:
            stats = dict(st['stats'])
            stats['cacheEntries'] = len(st['cache'])
            last_err = st['last_error']
            last_err_kind = st['last_error_kind']
            last_err_at = st['last_error_at']
            last_ok_at = st['last_success_at']
            latency = st['last_latency_ms']
            cooldown_until = st['cooldown_until']
        installed = _installed(src)
        cooldown_remain = max(0.0, cooldown_until - now)
        if not installed:
            state = 'missing'
            state_text = '未安装'
        elif not cfg.get('enabled'):
            state = 'disabled'
            state_text = '已停用'
        elif cooldown_remain > 0:
            state = 'cooldown'
            state_text = '冷却中（%d 秒）' % int(cooldown_remain + 0.999)
        elif minute_used >= cfg['maxPerMinute'] or day_used >= cfg['maxPerDay']:
            state = 'limited'
            state_text = '限流等待中'
        else:
            state = 'ready'
            state_text = '已启用'
        info = _INFO[src]
        out[src] = {
            'id': src, 'name': info['name'], 'title': info['title'],
            'free': True, 'freeText': '免费 · 无 key',
            'installed': installed, 'version': _version(src), 'enabled': bool(cfg.get('enabled')),
            'state': state, 'stateText': state_text, 'available': bool(installed and cfg.get('enabled')),
            'coverage': info['coverage'],
            'interfaces': info['interfaces'],
            'allowedInterfaces': list(cfg.get('allowedInterfaces') or []) if src == 'akshare' else [],
            'blockedInterfaces': list(cfg.get('blockedInterfaces') or []) if src == 'akshare' else [],
            'limits': {
                'minIntervalSec': cfg['minIntervalSec'], 'maxPerMinute': cfg['maxPerMinute'],
                'maxPerDay': cfg['maxPerDay'], 'timeoutSec': cfg['timeoutSec'],
                'maxQueueWaitSec': cfg['maxQueueWaitSec'],
                'retries': cfg['retries'], 'retryDelaySec': cfg['retryDelaySec'],
                'cacheTtlSec': cfg['cacheTtlSec'], 'cooldownSec': cfg['cooldownSec'],
            },
            'limitsText': _limit_text(src, cfg),
            'usage': {
                'minuteUsed': minute_used, 'minuteMax': cfg['maxPerMinute'],
                'dayUsed': day_used, 'dayMax': cfg['maxPerDay'],
                'nextWaitSec': round(next_wait, 1),
                'cooldownRemainSec': int(cooldown_remain + 0.999),
            },
            'stats': stats,
            'lastError': last_err, 'lastErrorKind': last_err_kind,
            'lastErrorAt': _now_text(last_err_at), 'lastSuccessAt': _now_text(last_ok_at),
            'lastLatencyMs': latency,
        }
    return {'policy': 'free-only', 'freeOnly': True, 'configError': cfg_err,
            'configPath': CONF_PATH, 'serverTime': _now_text(now), 'adapters': out,
            'sources': {k: {'enabled': source_enabled(k), 'implemented': v['implemented']}
                        for k, v in conf['sources'].items()}}
