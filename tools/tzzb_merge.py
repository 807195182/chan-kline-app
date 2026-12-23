# -*- coding: utf-8 -*-
"""把「同花顺投资账本」MCP 返回的多个账户持仓合并成 holdings/tzzb.json。

数据链路是：
    WorkBuddy 里的 TZZB MCP（OAuth，凭据加密在本机，只有客户端能解）
      -> Agent 调 queryStockPosition（每个 fundKey 一次）
      -> 原始返回写进一个 json（{"accounts":[{id,name,data:{...}}]}）
      -> 本脚本合并、算成本/仓位/合计，落盘 holdings/tzzb.json
      -> server.py 的 /api/holdings 直接读这份快照，页面每 30 秒轮询

为什么要单独一个脚本：合并、成本重算、合计这些都是算术，
交给模型口算容易差几分钱，交给脚本每次结果都一样。

用法：
    python tools/tzzb_merge.py --raw /tmp/tzzb_raw.json \\
        --out holdings/tzzb.json
"""
import argparse
import json
import os
import sys
import time

PCT_KEYS = ('holdRate', 'positionRatio', 'backReturnRate', 'm1Rate', 'm3Rate', 'm6Rate', 'm12Rate')


def num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x else None


def merge(raw_path, out_path):
    raw = json.load(open(raw_path, encoding='utf-8'))
    accounts, rows, by_code = [], [], {}

    for acc in raw.get('accounts') or []:
        d = acc.get('data') or {}
        if d.get('error_code') not in (None, 0):
            raise SystemExit('账户 %s 取数失败：%s' % (acc.get('name'), d.get('error_msg')))
        acc_id = str(acc.get('id') or '')
        acc_name = acc.get('name') or acc_id
        mv_total = num(d.get('totalMarketValue')) or 0.0
        cash = num(d.get('availableFunds')) or 0.0
        acc_rows = []

        for h in d.get('holdings') or []:
            code = str(h.get('stockCode') or '').strip()
            if not code:
                continue
            qty = num(h.get('holdQuantity')) or 0.0
            mv = num(h.get('marketValue')) or 0.0
            pnl = num(h.get('holdProfit'))
            price = num(h.get('currentPrice'))
            cost = num(h.get('costPrice'))
            # 账户内的一行：数量 / 市值 / 盈亏都只算这个账户自己的份额。
            # 同一只票在三个账户里的成本价往往不一样（分红送转、不同时间买入），
            # 合并成一行会把这种差异抹掉，所以账户视图必须单独留一份。
            a_base = mv - (pnl or 0.0)
            acc_rows.append({
                'code': code,
                'name': h.get('stockName') or '',
                'qty': qty, 'amount': mv, 'holdPnl': pnl or 0.0,
                'price': price,
                'cost': round(a_base / qty, 6) if qty > 0 else cost,
                'holdPct': round((pnl or 0.0) / a_base, 4) if a_base > 0 else None,
                # 账户内仓位：账本自己给的 positionRatio（占该账户总资产），比拿市值反推更准
                'weight': num(h.get('positionRatio')),
                'days': num(h.get('holdDays')),
                'backPct': num(h.get('backReturnRate')),
                'm1': num(h.get('m1Rate')), 'm3': num(h.get('m3Rate')),
                'm6': num(h.get('m6Rate')), 'm12': num(h.get('m12Rate')),
                'dayPnl': None, 'dayPct': None,
            })
            item = by_code.get(code)
            if item is None:
                item = {
                    'code': code,
                    'name': h.get('stockName') or '',
                    'qty': 0.0, 'amount': 0.0, 'holdPnl': 0.0,
                    'price': price, 'cost': cost,
                    'days': num(h.get('holdDays')),
                    'backPct': num(h.get('backReturnRate')),
                    'm1': num(h.get('m1Rate')), 'm3': num(h.get('m3Rate')),
                    'm6': num(h.get('m6Rate')), 'm12': num(h.get('m12Rate')),
                    'accts': [], 'lots': [],
                }
                by_code[code] = item
                rows.append(item)
            item['qty'] += qty
            item['amount'] += mv
            item['holdPnl'] += pnl or 0.0
            item['lots'].append({'acct': acc_name, 'qty': qty, 'amount': mv,
                                 'pnl': pnl, 'cost': cost, 'price': price})
            if acc_name not in item['accts']:
                item['accts'].append(acc_name)
            # 同一只票在多个账户里持仓天数可能不同：取最长的那个（最早建仓）
            d0 = num(h.get('holdDays'))
            if d0 is not None and (item['days'] is None or d0 > item['days']):
                item['days'] = d0

        acc_rows.sort(key=lambda x: x['amount'], reverse=True)
        accounts.append({
            'id': acc_id, 'name': acc_name,
            'asset': num(d.get('totalAsset')),
            'marketValue': mv_total,
            'cash': cash,
            'liability': num(d.get('totalLiability')),
            'positionRatio': num(d.get('positionRatio')),
            'holdPnl': round(sum(r['holdPnl'] for r in acc_rows), 2),
            'syncAt': acc.get('syncAt') or '',
            'n': len(acc_rows),
            # 账户自己的持仓明细：页面按账户分区显示，行内成本/盈亏都是本账户口径
            'rows': acc_rows,
        })

    total_mv = sum(r['amount'] for r in rows)
    total_pnl = sum(r['holdPnl'] for r in rows)
    for r in rows:
        # 成本价统一按「(市值 − 盈亏) ÷ 数量」重算：账本各账户的 costPrice 是四舍五入过的，
        # 合并后直接加权平均会把误差放大；用金额反推才对得上合计。
        base = r['amount'] - r['holdPnl']
        if r['qty'] > 0:
            r['cost'] = round(base / r['qty'], 6)
            r['holdPct'] = round(r['holdPnl'] / base, 4) if base > 0 else None
        else:
            r['holdPct'] = None
        # 仓位＝该股市值 ÷ 持仓总市值（不是某个账户的比例：合并后要按全局算）
        r['weight'] = round(r['amount'] / total_mv, 4) if total_mv > 0 else None
        # 当日盈亏：账本的 closeProfit 是「平仓盈亏」，不是当日盈亏，别拿它冒充；这里留空，
        # 由页面的实时行情自己算（见 app.js 的 holdLive）。
        r['dayPnl'] = None
        r['dayPct'] = None
        r.pop('lots', None)

    rows.sort(key=lambda x: x['amount'], reverse=True)
    now = time.strftime('%Y-%m-%d %H:%M:%S')
    out = {
        'v': 2,
        'source': 'tzzb',
        'sourceName': '同花顺投资账本',
        'at': now,
        'syncAt': max([a['syncAt'] for a in accounts if a['syncAt']] or ['']),
        'accounts': accounts,
        'rows': rows,
        'total': {
            'amount': round(total_mv, 2),
            'holdPnl': round(total_pnl, 2),
            'holdPct': round(total_pnl / (total_mv - total_pnl), 4) if (total_mv - total_pnl) > 0 else None,
            'dayPnl': None, 'dayPct': None,
            'asset': round(sum(a['asset'] or 0 for a in accounts), 2),
            'cash': round(sum(a['cash'] or 0 for a in accounts), 2),
            'liability': round(sum(a['liability'] or 0 for a in accounts), 2),
        },
    }
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, out_path)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--raw', required=True, help='{"accounts":[{id,name,syncAt,data}]}')
    ap.add_argument('--out', default='holdings/tzzb.json')
    a = ap.parse_args()
    d = merge(a.raw, a.out)
    print('写好了 %s：%d 个账户 / %d 只票 / 市值 %.2f / 持仓盈亏 %.2f'
          % (a.out, len(d['accounts']), len(d['rows']),
             d['total']['amount'], d['total']['holdPnl']))
    for a in d['accounts']:
        print('  账户 %-6s 总资产 %10.2f  市值 %10.2f  现金 %9.2f  %d 只'
              % (a['name'], a['asset'] or 0, a['marketValue'], a['cash'] or 0, a['n']))
    for r in d['rows']:
        print('  %s %-6s %8.0f 股  市值 %10.2f  仓位 %5.2f%%  盈亏 %10.2f  %s'
              % (r['code'], r['name'], r['qty'], r['amount'],
                 (r['weight'] or 0) * 100, r['holdPnl'], '/'.join(r['accts'])))
    return 0


if __name__ == '__main__':
    sys.exit(main())
