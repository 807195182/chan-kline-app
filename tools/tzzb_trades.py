# -*- coding: utf-8 -*-
"""把「同花顺投资账本」资金流水整理成页面能直接用的买卖点快照 holdings/trades.json。

数据链路：
    WorkBuddy 的 TZZB MCP → queryMoneyHistory（每个账户一次，分页拉全）
      → 原始返回存 tools/_trades_raw.json
      → 本脚本只留「买入/卖出」，按 账户+股票+日期+方向 合并同日多笔成交
      → holdings/trades.json（server.py 的 /api/trades 与单文件离线版都读它）

为什么要合并同日多笔：账本里一天可能成交 3~5 笔，全画到 K 线上会糊成一片；
合并后一个账户一天一个点，价格用成交额÷股数加权，鼠标悬停还能看回每一笔。

用法：
    python tools/tzzb_trades.py --raw tools/_trades_raw.json --out holdings/trades.json
"""
import argparse
import json
import os
import time
from collections import defaultdict

SIDES = {'买入': 'B', '卖出': 'S'}
# 三个账户在图上只留一个字，标签短才不会压住 K 线
SHORT = {'34479806': '东', '94907111': '银', '44862220': '安'}


def num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x else 0.0


def norm(raw):
    accounts, by_code = [], defaultdict(lambda: {'name': '', 'days': []})
    # key = (账户, 代码, 日期, 方向)
    buckets = {}
    skipped = defaultdict(int)

    for acc in raw.get('accounts') or []:
        aid = str(acc.get('id') or '')
        aname = acc.get('name') or aid
        short = SHORT.get(aid) or (aname[:1] if aname else '账')
        page = acc.get('page') or {}
        rows = page.get('list') or []
        if not rows and acc.get('pages'):
            for p in acc['pages']:
                rows += (p.get('list') or [])
        accounts.append({'id': aid, 'name': aname, 'short': short,
                         'n': len(rows), 'maxPage': int(num(page.get('maxPage')) or 1)})

        for x in rows:
            side = SIDES.get(x.get('opName'))
            if not side:
                skipped[x.get('opName') or '(空)'] += 1
                continue
            code = str(x.get('stockCode') or '').strip()
            date = str(x.get('entryDate') or '').strip()
            if not code or len(date) < 10:
                skipped['无效代码/日期'] += 1
                continue
            qty = num(x.get('entryCount'))
            amt = num(x.get('entryMoney'))
            price = num(x.get('entryPrice'))
            fee = num(x.get('feeTotal'))
            if qty <= 0 and amt <= 0:
                skipped['无数量金额'] += 1
                continue
            if price <= 0 and qty > 0:
                price = amt / qty
            key = (aid, code, date, side)
            b = buckets.get(key)
            if b is None:
                b = {'a': aid, 'an': short, 'c': code,
                     'n': x.get('stockName') or '', 'd': date, 's': side,
                     'tm': '', 'tms': [],
                     'q': 0.0, 'm': 0.0, 'f': 0.0, 'k': 0, 'fills': []}
                buckets[key] = b
            b['q'] += qty
            b['m'] += amt
            b['f'] += fee
            b['k'] += 1
            tm = str(x.get('entryTime') or '').strip()
            if tm:
                if not b['tm']:
                    b['tm'] = tm
                b['tms'].append(tm)
            b['fills'].append({'p': round(price, 4), 'q': qty,
                               'm': round(amt, 2), 'f': round(fee, 2), 't': tm})
            if not b['n'] and x.get('stockName'):
                b['n'] = x.get('stockName')

    # 同日同向多笔：加权均价 = 成交额 ÷ 股数（不要用算术平均，笔的大小差很多）
    for b in buckets.values():
        b['q'] = round(b['q'], 4)
        b['m'] = round(b['m'], 2)
        b['f'] = round(b['f'], 2)
        b['p'] = round(b['m'] / b['q'], 4) if b['q'] > 0 else 0.0
        if b['p'] <= 0 and b['fills']:
            b['p'] = b['fills'][0]['p']
        by_code[b['c']]['name'] = b['n']
        by_code[b['c']]['days'].append(b)

    codes = []
    for code, item in by_code.items():
        days = sorted(item['days'], key=lambda x: (x['d'], x['s'], x['an']), reverse=True)
        codes.append({'code': code, 'name': item['name'], 'n': len(days),
                      'buys': sum(1 for d in days if d['s'] == 'B'),
                      'sells': sum(1 for d in days if d['s'] == 'S'),
                      'first': days[-1]['d'] if days else '',
                      'last': days[0]['d'] if days else '',
                      'days': days})
    codes.sort(key=lambda x: (-x['n'], x['code']))

    out = {
        'v': 1,
        'source': '同花顺投资账本 · 资金流水',
        'at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'range': raw.get('range') or [],
        'accounts': accounts,
        'stats': {
            'raw': sum(a['n'] for a in accounts),
            'days': sum(c['n'] for c in codes),
            'codes': len(codes),
            'buy': sum(c['buys'] for c in codes),
            'sell': sum(c['sells'] for c in codes),
            'skipped': dict(skipped),
        },
        'codes': codes,
    }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--raw', default='tools/_trades_raw.json')
    ap.add_argument('--out', default='holdings/trades.json')
    a = ap.parse_args()
    d = norm(json.load(open(a.raw, encoding='utf-8')))
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    tmp = a.out + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, a.out)
    s = d['stats']
    print('写好了 %s：%d 笔流水 → %d 天买卖点（买 %d / 卖 %d），覆盖 %d 只票'
          % (a.out, s['raw'], s['days'], s['buy'], s['sell'], s['codes']))
    for acc in d['accounts']:
        print('  账户 %-6s %s  %d 笔（%d 页）' % (acc['name'], acc['id'], acc['n'], acc['maxPage']))
    for c in d['codes'][:12]:
        print('  %s %-8s %3d 天  买%3d 卖%3d  %s ~ %s'
              % (c['code'], c['name'], c['n'], c['buys'], c['sells'], c['first'], c['last']))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
