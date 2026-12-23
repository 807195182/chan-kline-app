# -*- coding: utf-8 -*-
"""把「通达信-1分钟、5分钟-2005-2008」归档分钟数据导入应用本地离线历史库。

源文件是通达信原生分钟二进制（32 字节/条，.lc1=1分钟、.lc5=5分钟）：
    date(u16) minute(u16) open(f32) high(f32) low(f32) close(f32) amount(f32) volume(u32) reserved(u32)
    date 编码：year = date // 2048 + 2004, rest = date % 2048, month = rest // 100, day = rest % 100
    minute 编码：自 0 点起的分钟数（K 线标签为结束时刻，如 09:31 / 09:35）
目标按现有通达信 vipdoc 分钟数据结构写入（应用 server.py 的 _read_tdx_min 可直接读）：
    <target>/{sh,sz}/minline/{sh|sz}{code}.lc1   （1分钟）
    <target>/{sh,sz}/fzline/{sh|sz}{code}.lc5   （5分钟）
同时写 manifest.json 记录逐文件校验结果与汇总。
"""
import argparse
import datetime
import glob
import io
import json
import os
import struct
import sys
import time

import numpy as np

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SRC = os.path.join(BASE_DIR, '数据源', '通达信-1分钟、5分钟-2005-2008', '1分钟、5分钟-2005-2008')
DEFAULT_DST = os.path.join(BASE_DIR, '数据源', '通达信离线历史')

DT = np.dtype([('dt', '<u2'), ('tm', '<u2'), ('o', '<f4'), ('h', '<f4'), ('l', '<f4'),
               ('c', '<f4'), ('amt', '<f4'), ('vol', '<u4'), ('r', '<u4')])
assert DT.itemsize == 32
PERIODS = [
    ('1m', '1分钟', '1分钟-2005-2008（4年）', '.lc1', 'minline'),
    ('5m', '5分钟', '5分钟-2005-2008（4年）', '.lc5', 'fzline'),
]
OHLC_TOL = 0.011          # float32 价格舍入容差（指数千点级实测最大舍入差约 0.002）
AMT_FLAG = 1e11           # 单条成交额 > 1e11 视为可疑/指数特殊口径，保留原值但计入异常


def _days_in_month(y, mo):
    md = np.array([0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31], dtype=np.int32)
    lim = md[mo]
    leap = ((y % 4 == 0) & (y % 100 != 0)) | (y % 400 == 0)
    return np.where((mo == 2) & leap, 29, lim)


def _ts_text(ts):
    dt = ts // 2048
    tm = ts % 2048
    # ts 是自编码后的方向：用 (date<<11)|minute 不便反解，直接由原始字段格式化（见调用处）
    raise NotImplementedError


def _fmt_time(y, mo, dd, tm):
    return '%04d-%02d-%02d %02d:%02d' % (int(y), int(mo), int(dd), int(tm) // 60, int(tm) % 60)


def process_file(src, dst, period_key, market):
    raw = open(src, 'rb').read()
    stats = {
        'period': period_key, 'market': market, 'file': os.path.basename(src),
        'bytes_in': len(raw), 'records_in': 0, 'records_out': 0,
        'dup_removed': 0, 'invalid_dropped': 0, 'order_fixed': 0,
        'ohlc_anomalies': 0, 'amt_anomalies': 0, 'zero_vol': 0,
        'first': '', 'last': '', 'max_violation': 0.0,
    }
    if len(raw) % 32:
        stats['bad_tail_bytes'] = len(raw) % 32
        raw = raw[:len(raw) // 32 * 32]
    n = len(raw) // 32
    stats['records_in'] = n
    if n == 0:
        open(dst, 'wb').close()
        return stats
    a = np.frombuffer(raw, dtype=DT)
    dt = a['dt']; tm = a['tm']
    y = dt // 2048 + 2004; rest = dt % 2048; mo = rest // 100; dd = rest % 100
    # 日期/时间合法性：范围为 2005-2008；1分 09:31–11:30 / 13:01–15:00；5分 09:35–11:30 / 13:05–15:00（5 的倍数）
    ok_date = (y >= 2005) & (y <= 2008) & (mo >= 1) & (mo <= 12) & (dd >= 1) & (dd <= 31)
    y_i = y.astype(np.int32); mo_i = np.clip(mo.astype(np.int32), 1, 12); dd_i = np.maximum(dd.astype(np.int32), 1)
    ok_date &= dd_i <= _days_in_month(y_i, mo_i)
    if period_key == '1m':
        ok_time = ((tm >= 571) & (tm <= 690)) | ((tm >= 781) & (tm <= 900))
    else:
        ok_time = (tm % 5 == 0) & (((tm >= 575) & (tm <= 690)) | ((tm >= 785) & (tm <= 900)))
    o = a['o'].astype(np.float64); h = a['h'].astype(np.float64)
    l = a['l'].astype(np.float64); c = a['c'].astype(np.float64)
    fin = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c)
    pos = fin & (o > 0) & (h > 0) & (l > 0) & (c > 0)
    amt = a['amt'].astype(np.float64)
    good_amt = np.isfinite(amt) & (amt >= 0)
    valid = ok_date & ok_time & pos & good_amt
    # 先把时间键按原顺序算好（用于排序/去重）
    ts = dt.astype(np.int64) * 4096 + tm.astype(np.int64)
    out = a
    if not valid.all():
        stats['invalid_dropped'] = int((~valid).sum())
        out = out[valid]
        ts = ts[valid]
    # 时间顺序：若出现倒退则修正，保证二进制写入按时间升序
    if len(ts) > 1 and (np.diff(ts) < 0).any():
        stats['order_fixed'] = int((np.diff(ts) < 0).sum())
        order = np.argsort(ts, kind='stable')
        out = out[order]; ts = ts[order]
    # 重复时间戳：保留首次出现（若重复且排序后相邻）
    if len(ts) > 1:
        keep = np.ones(len(ts), dtype=bool)
        keep[1:] = ts[1:] != ts[:-1]
        stats['dup_removed'] = int((~keep).sum())
        if not keep.all():
            out = out[keep]; ts = ts[keep]
    # 异常统计（保留原始记录；应用前端 sanitizeBars 会把最高/最低夹回开收包络）
    if len(out):
        o2 = out['o'].astype(np.float64); h2 = out['h'].astype(np.float64)
        l2 = out['l'].astype(np.float64); c2 = out['c'].astype(np.float64)
        viol = np.maximum.reduce([l2 - np.minimum(o2, c2), np.maximum(o2, c2) - h2, l2 - h2])
        bad_envelope = viol > OHLC_TOL
        stats['ohlc_anomalies'] = int(bad_envelope.sum())
        stats['max_violation'] = round(float(viol.max()) if viol.size else 0.0, 4)
        amt2 = out['amt'].astype(np.float64)
        stats['amt_anomalies'] = int(((~np.isfinite(amt2)) | (amt2 < 0) | (amt2 > AMT_FLAG)).sum())
        stats['zero_vol'] = int((out['vol'] == 0).sum())
        stats['records_out'] = int(len(out))
        # 首末时间（用原始字段重新解码）
        dt0 = int(out['dt'][0]); tm0 = int(out['tm'][0]); y0 = dt0 // 2048 + 2004; r0 = dt0 % 2048
        dt1 = int(out['dt'][-1]); tm1 = int(out['tm'][-1]); y1 = dt1 // 2048 + 2004; r1 = dt1 % 2048
        stats['first'] = _fmt_time(y0, r0 // 100, r0 % 100, tm0)
        stats['last'] = _fmt_time(y1, r1 // 100, r1 % 100, tm1)
        blob = out.tobytes()
    else:
        blob = b''
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, 'wb') as f:
        f.write(blob)
    stats['bytes_out'] = len(blob)
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src', default=DEFAULT_SRC)
    ap.add_argument('--dst', default=DEFAULT_DST)
    ap.add_argument('--quiet', action='store_true')
    args = ap.parse_args()
    t0 = time.time()
    manifest = {
        'source': args.src, 'target': args.dst,
        'format': '通达信分钟二进制 .lc1/.lc5：32 字节/条，date(u16, 年=2004+dt//2048, 月日=dt%2048 的 MMDD) minute(u16 自0点分钟) OHLC/amount(f32) volume(u32) reserved(u32)',
        'importedAt': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'periods': {}, 'files': [],
    }
    for pk, label, sub, ext, tsub in PERIODS:
        psum = {'label': label, 'sourceSubdir': sub, 'layout': '{sh,sz}/' + tsub + '/{sh|sz}{code}' + ext,
                'files': 0, 'records': 0, 'bytes': 0, 'dup_removed': 0, 'invalid_dropped': 0,
                'order_fixed': 0, 'ohlc_anomalies': 0, 'amt_anomalies': 0, 'zero_vol': 0,
                'markets': {}, 'first': '9999', 'last': '0000'}
        for mk in ('sh', 'sz'):
            src_dir = os.path.join(args.src, sub, mk)
            files = sorted(glob.glob(os.path.join(src_dir, '*' + ext)))
            msum = {'files': 0, 'records': 0, 'bytes': 0}
            for i, sf in enumerate(files):
                base = os.path.basename(sf)
                code = base[:-len(ext)]
                if len(code) != 8 or not code[:2] in ('sh', 'sz') or not code[2:].isdigit():
                    raise RuntimeError('文件名不符合 sh/sz + 6位代码：' + base)
                df = os.path.join(args.dst, mk, tsub, base)
                st = process_file(sf, df, pk, mk)
                psum['files'] += 1; psum['records'] += st['records_out']; psum['bytes'] += st['bytes_out']
                for k in ('dup_removed', 'invalid_dropped', 'order_fixed', 'ohlc_anomalies', 'amt_anomalies', 'zero_vol'):
                    psum[k] += st[k]
                if st['first'] and st['first'] < psum['first']: psum['first'] = st['first']
                if st['last'] and st['last'] > psum['last']: psum['last'] = st['last']
                msum['files'] += 1; msum['records'] += st['records_out']; msum['bytes'] += st['bytes_out']
                manifest['files'].append({
                    'code': code[2:], 'market': mk, 'period': pk, 'path': mk + '/' + tsub + '/' + base,
                    'records': st['records_out'], 'first': st['first'], 'last': st['last'],
                    'bytes': st['bytes_out'], 'dup_removed': st['dup_removed'],
                    'invalid_dropped': st['invalid_dropped'], 'order_fixed': st['order_fixed'],
                    'ohlc_anomalies': st['ohlc_anomalies'], 'amt_anomalies': st['amt_anomalies'],
                })
            psum['markets'][mk] = msum
            if not args.quiet:
                print('[%s] %s 完成 %d 个文件，累计 %.0f 条 (%.1fs)' % (
                    pk, mk, len(files), psum['records'], time.time() - t0), flush=True)
        manifest['periods'][pk] = psum
        if not args.quiet:
            print('[%s] 汇总: %s' % (pk, json.dumps({k: psum[k] for k in ('files','records','first','last','dup_removed','invalid_dropped','order_fixed','ohlc_anomalies','amt_anomalies')}, ensure_ascii=False)), flush=True)
    # 校验导入结果文件存在且大小与 manifest 一致
    bad = 0
    for rec in manifest['files']:
        p = os.path.join(args.dst, rec['path'])
        if not os.path.isfile(p) or os.path.getsize(p) != rec['bytes']:
            bad += 1
    manifest['verify'] = {'files_checked': len(manifest['files']), 'files_bad': bad, 'ok': bad == 0}
    os.makedirs(args.dst, exist_ok=True)
    with io.open(os.path.join(args.dst, 'manifest.json'), 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(',', ':'))
    print('IMPORT_DONE files=%d bad=%d elapsed=%.1fs target=%s' % (len(manifest['files']), bad, time.time() - t0, args.dst), flush=True)


if __name__ == '__main__':
    main()
