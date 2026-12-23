# -*- coding: utf-8 -*-
"""把三家券商的成交表（数据源/*.xls，其实是 GBK 制表符文本）整理成 holdings/trades.json。

为什么要这个脚本：
    早先这份快照由「同花顺投资账本」MCP 拉取，东吴账户的 feeTotal 把佣金算了两遍
    （实测每笔 10 元 = 表里 5 元 ×2），导致「历史交易记录」的手续费和盈亏全部偏大。
    现在以 数据源 下的券商原始表为准重建：笔数、金额与旧快照完全一致，手续费按
    结算金额差（成交金额 − 发生/清算金额）还原，不再重复计费。

映射（账户 id 与旧快照保持一致，页面其它逻辑不用改）：
    东吴.xls → 34479806 东*证券
    安信.xls → 44862220 安*证券
    银河.xls → 94907111 银河

字段口径：
    · 只留 买入 / 证券买入（B）与 卖出 / 证券卖出（S）；配号、红利、逆回购等一律跳过
    · 同账户 + 同股票 + 同一天 + 同方向合并成一条，价格 = 成交额 ÷ 股数
    · 手续费 = |结算金额| 与 成交金额 的差（三家都验过：等于佣金+印花税+过户费+规费）

用法：
    python tools/xls_trades.py
    python tools/xls_trades.py --src E:\\chan-kline-app\\数据源 --out holdings/trades.json
"""
import argparse
import datetime
import io
import json
import os
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 账户 → 源文件；顺序决定页面里的展示优先级
ACCOUNTS = [
    ('34479806', '东*证券', '东', '东吴.xls'),
    ('44862220', '安*证券', '安', '安信.xls'),
    ('94907111', '银河', '银', '银河.xls'),
]

# 每家表的列名差异
SPECS = {
    '东吴.xls': dict(date='成交日期', time='成交时间', code='证券代码', name='证券名称',
                    op='操作', qty='成交数量', price='成交均价', amount='成交金额',
                    settle='发生金额',
                    fees=['手续费', '印花税', '其他杂费', '过户费']),
    '安信.xls': dict(date='发生日期', time='成交时间', code='证券代码', name='证券名称',
                    op='业务名称', qty='成交数量', price='成交均价', amount='成交金额',
                    settle='清算金额',
                    fees=['净手续费', '印花税', '交易规费', '证管费', '经手费',
                          '过户费', '清算费', '其他费']),
    '银河.xls': dict(date='成交日期', time='成交时间', code='证券代码', name='证券名称',
                    op='操作', qty='成交数量', price='成交均价', amount='成交金额',
                    settle='发生金额',
                    fees=['手续费', '印花税', '其他杂费', '过户费', '经手费', '证管费']),
}

SIDE = {'买入': 'B', '证券买入': 'B', '卖出': 'S', '证券卖出': 'S'}

# ---- 公司行为（不进表格，只参与成本 / 盈亏推演） ----
# 这些行不是成交，但会改变持仓数量或成本：送股、红股、配售中签、转债转股、转入转出、
# 现金分红、股息税。漏掉它们，卖出时的成本价和盈亏就会偏（实测全账户差约 6000 元）。
ZERO_QTY = {'送股', '红股', '托管转入', '拆股'}      # 成本为 0 的加数量：白给 / 已由缴款行计过成本
QTY_ADD = {'送股', '红股', '配售中签', '转债转股', '托管转入', '新股入帐', '拆股', '股份转入'}
QTY_SUB = {'调帐转出', '转债转出'}
# 缴中签款：只出钱（成本），股份由「托管转入 / 新股入帐」那一行加数量，否则会加两遍数量
COST_ONLY = {'缴中签款'}
CASH_DIV = {'红利', '红股派息', '债券兑息', '红利入账', '基金红利拨入'}
CASH_TAX = {'股息税', '股息红利差异扣税'}          # 负数：冲减分红

BOND_PREFIX = ('110', '111', '113', '115', '118', '120', '123', '127', '128', '132')


def is_bond(code):
    return str(code)[:3] in BOND_PREFIX


def name_key(n):
    """把「微导发债」「N微导转」「海大发债」归一成同一个前两字，用来把申购代码映射到上市代码。"""
    n = str(n or '').strip()
    for ch in ('N', 'n', 'Ｒ', 'R', '*', '＊', 'Ｓ', 'S'):
        if n.startswith(ch):
            n = n[1:]
    for suf in ('发债转', '发债', '转债', '转'):
        if n.endswith(suf) and len(n) > len(suf):
            n = n[:-len(suf)]
            break
    return n[:2]


def num(v):
    try:
        return float(str(v).replace(',', '').strip())
    except (TypeError, ValueError):
        return 0.0


def read_tsv(path):
    raw = io.open(path, encoding='gbk', errors='replace').read()
    lines = [l for l in raw.splitlines() if l.strip()]
    if not lines:
        return []
    head = [h.strip() for h in lines[0].split('\t')]
    rows = []
    for line in lines[1:]:
        parts = [p.strip() for p in line.split('\t')]
        if len(parts) < len(head):
            parts += [''] * (len(head) - len(parts))
        rows.append(dict(zip(head, parts)))
    return rows


def norm_date(d):
    d = str(d).strip()
    if len(d) == 8 and d.isdigit():
        return d[0:4] + '-' + d[4:6] + '-' + d[6:8]
    if len(d) >= 10 and d[4] == '-':
        return d[:10]
    return ''


def trade_fee(row, spec, amount):
    """优先用结算金额差；字段缺失或异常时退回费用列求和。"""
    settle = num(row.get(spec['settle'], ''))
    if settle:
        diff = abs(abs(settle) - amount)
        if diff < max(1.0, amount * 0.2):     # 0.2 上限：防脏行（如成交额与结算额跨币种）
            return round(diff, 2)
    return round(sum(num(row.get(k, '')) for k in spec['fees']), 2)


def build(src_dir):
    accounts, buckets, codes_order = [], {}, []
    adj_raw = []          # 公司行为原始行（含申购代码，稍后再映射到上市代码）
    stats = {'raw': 0, 'days': 0, 'codes': 0, 'buy': 0, 'sell': 0, 'skipped': {}}

    for aid, aname, short, fname in ACCOUNTS:
        path = os.path.join(src_dir, fname)
        if not os.path.isfile(path):
            stats['skipped'][fname] = '文件不存在'
            continue
        spec = SPECS[fname]
        rows = read_tsv(path)
        n_trade = 0
        for row in rows:
            op = (row.get(spec['op']) or '').strip()
            side = SIDE.get(op)
            if not side:
                k = op or '(空)'
                stats['skipped'][k] = stats['skipped'].get(k, 0) + 1
                if op in QTY_ADD or op in QTY_SUB or op in CASH_DIV or op in CASH_TAX or op in COST_ONLY:
                    acode = (row.get(spec['code']) or '').strip()
                    adate = norm_date(row.get(spec['date']))
                    if acode and adate:
                        adj_raw.append(dict(a=aid, d=adate, t=(row.get(spec['time']) or '').strip(),
                                            c=acode, n=(row.get(spec['name']) or '').strip(), op=op,
                                            q=num(row.get(spec['qty'], '')),
                                            m=num(row.get(spec['amount'], '')),
                                            st=num(row.get(spec['settle'], ''))))
                continue
            code = (row.get(spec['code']) or '').strip()
            date = norm_date(row.get(spec['date']))
            qty = num(row.get(spec['qty'], ''))
            amount = num(row.get(spec['amount'], ''))
            if not code or not date or qty <= 0 or amount <= 0:
                stats['skipped']['无效代码/日期/数量'] = stats['skipped'].get('无效代码/日期/数量', 0) + 1
                continue
            n_trade += 1
            tm = (row.get(spec['time']) or '').strip()
            price = num(row.get(spec['price'], '')) or (amount / qty)
            fee = trade_fee(row, spec, amount)
            name = (row.get(spec['name']) or '').strip()
            if code not in codes_order:
                codes_order.append(code)

            key = (aid, code, date, side)
            b = buckets.get(key)
            if b is None:
                b = {'a': aid, 'an': short, 'c': code, 'n': name, 'd': date, 's': side,
                     'tm': '', 'tms': [], 'q': 0.0, 'm': 0.0, 'f': 0.0, 'k': 0, 'fills': []}
                buckets[key] = b
            b['q'] += qty
            b['m'] += amount
            b['f'] += fee
            b['k'] += 1
            if tm:
                if not b['tm']:
                    b['tm'] = tm
                b['tms'].append(tm)
            b['fills'].append({'p': round(price, 4), 'q': qty,
                               'm': round(amount, 2), 'f': fee, 't': tm})
            if not b['n'] and name:
                b['n'] = name
        accounts.append({'id': aid, 'name': aname, 'short': short, 'n': n_trade, 'maxPage': 1})

    # 公司行为：把申购代码（718147 / 072311 这类）映射到上市后的代码（118058 / 128102）
    traded_bonds = {}
    for b in buckets.values():
        if is_bond(b['c']):
            traded_bonds.setdefault(name_key(b['n']), b['c'])
    adj_by_code = {}
    for r in adj_raw:
        code = r['c']
        if code not in set(b['c'] for b in buckets.values()):
            alt = traded_bonds.get(name_key(r['n']))
            if alt:
                code = alt
        op = r['op']
        if op in COST_ONLY:
            ev = dict(a=r['a'], d=r['d'], t=r['t'], k='P', q=0.0,
                      cost=round(-r['st'] if r['st'] < 0 else r['m'], 2), cash=0.0)
        elif op in QTY_ADD:
            cost = 0.0 if op in ZERO_QTY else (-r['st'] if r['st'] < 0 else (100.0 * r['q'] if is_bond(code) else 0.0))
            ev = dict(a=r['a'], d=r['d'], t=r['t'], k='A', q=r['q'], cost=round(cost, 2), cash=0.0)
        elif op in QTY_SUB:
            ev = dict(a=r['a'], d=r['d'], t=r['t'], k='D', q=r['q'], cost=0.0, cash=0.0)
        elif op in CASH_DIV:
            ev = dict(a=r['a'], d=r['d'], t=r['t'], k='C', q=0.0, cost=0.0,
                      cash=round(abs(r['st']) if r['st'] else abs(r['m']), 2))
        else:  # CASH_TAX
            ev = dict(a=r['a'], d=r['d'], t=r['t'], k='C', q=0.0, cost=0.0,
                      cash=round(r['st'] if r['st'] else -abs(r['m']), 2))
        adj_by_code.setdefault(code, []).append(ev)

    # 说明：券商流水里个别权益事件没记（159995 股份转入 500、118031 新股入帐 10 张、
    # 123082 转债转出 10 张），只在「汇总持仓.xlsx」里有，且归属账户不唯一。
    # 这类不猜：宁可在持仓核对里留 3 个已知差异，也不把成本加到错误账户上。

    # 收口：加权价格、按代码归档
    by_code = {}
    for b in buckets.values():
        b['q'] = round(b['q'], 4)
        b['m'] = round(b['m'], 2)
        b['f'] = round(b['f'], 2)
        b['p'] = round(b['m'] / b['q'], 4) if b['q'] > 0 else 0.0
        if not b['p'] and b['fills']:
            b['p'] = b['fills'][0]['p']
        b['tms'] = sorted(set(b['tms']))
        # tm 取当天第一笔的时间：表里是倒序，直接取「先遇到的那条」会变成当天最后一笔
        b['tm'] = b['tms'][0] if b['tms'] else b['tm']
        c = by_code.setdefault(b['c'], {'code': b['c'], 'name': b['n'], 'days': []})
        if not c['name'] and b['n']:
            c['name'] = b['n']
        c['days'].append(b)
        stats['days'] += 1
        stats['buy' if b['s'] == 'B' else 'sell'] += 1

    codes = []
    for code in codes_order:
        c = by_code.get(code)
        if not c:
            continue
        ds = sorted(x['d'] for x in c['days'])
        c['days'].sort(key=lambda x: (x['d'], x['tm'] or ''), reverse=True)
        item = {'code': code, 'name': c['name'], 'n': len(c['days']),
                'buys': sum(1 for x in c['days'] if x['s'] == 'B'),
                'sells': sum(1 for x in c['days'] if x['s'] == 'S'),
                'first': ds[0], 'last': ds[-1], 'days': c['days']}
        adj = adj_by_code.get(code)
        if adj:
            adj.sort(key=lambda x: (x['d'], x['t'] or ''))
            item['adj'] = adj
            stats['adj'] = stats.get('adj', 0) + len(adj)
        codes.append(item)
    stats['codes'] = len(codes)
    stats['raw'] = sum(a['n'] for a in accounts)

    return {
        'v': 1,
        'source': '券商成交表（数据源/东吴·安信·银河.xls）',
        'at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'range': [],
        'accounts': accounts,
        'stats': stats,
        'codes': codes,
        'galaxySource': '银河.xls',
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src', default=os.path.join(BASE_DIR, '数据源'))
    ap.add_argument('--out', default=os.path.join(BASE_DIR, 'holdings', 'trades.json'))
    a = ap.parse_args()
    data = build(a.src)
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with io.open(a.out, 'w', encoding='utf-8', newline='') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    s = data['stats']
    print('已生成 %s' % a.out)
    print('  原始成交 %d 笔 → 合并 %d 行 · %d 只 · 买 %d / 卖 %d'
          % (s['raw'], s['days'], s['codes'], s['buy'], s['sell']))
    for acc in data['accounts']:
        print('  %s %s：%d 笔' % (acc['id'], acc['name'], acc['n']))


if __name__ == '__main__':
    main()
