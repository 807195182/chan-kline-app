# -*- coding: utf-8 -*-
"""把券商导出的「交割单.xls」解析成 tzzb_trades.py 能吃的结构化流水。

这些文件看着是 .xls，实际是 GBK 编码的制表符文本（券商网页导出的常见格式），
所以不能用 xlrd 读。三份表头不同，这里按列名取值，不按列号硬编码：

    东吴：成交日期 + 成交时间(HH:MM:SS) + 操作(买入/卖出)
    安信：发生日期 + 成交时间(HH:MM:SS) + 业务名称(证券买入/证券卖出)
    银河：交收日期（结算日，无成交时刻）+ 操作(证券买入/证券卖出)

证券代码是数值型，前导零已丢（2600 = 002600），统一补到 6 位。

用法：
    python tools/delivery_parse.py --out tools/_delivery_raw.json
"""
import argparse
import json
import os
import re

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DESKTOP = os.path.join(os.path.expanduser('~'), 'Desktop')

FILES = [
    ('34479806', '东*证券', '东吴.xls', {'date': '成交日期', 'time': '成交时间',
        'op': '操作', 'buy': '买入', 'sell': '卖出'}),
    ('94907111', '银河', '银河.xls', {'date': '交收日期', 'time': '',
        'op': '操作', 'buy': '证券买入', 'sell': '证券卖出'}),
    ('44862220', '安*证券', '安信.xls', {'date': '发生日期', 'time': '成交时间',
        'op': '业务名称', 'buy': '证券买入', 'sell': '证券卖出'}),
]


def num(v):
    if v is None:
        return 0.0
    s = str(v).strip().replace(',', '')
    if not s:
        return 0.0
    try:
        x = float(s)
        return x if x == x else 0.0
    except ValueError:
        return 0.0


def code6(v):
    s = str(v).strip()
    if not s:
        return ''
    if re.fullmatch(r'\d+\.0', s):
        s = s[:-2]
    if s.isdigit():
        return s.zfill(6)
    return s


def day(v):
    s = str(v).strip()
    if re.fullmatch(r'\d{8}(\.0)?', s):
        s = s[:8]
        return s[:4] + '-' + s[4:6] + '-' + s[6:8]
    if len(s) >= 10 and s[4] == '-':
        return s[:10]
    return s


def hms(v):
    s = str(v).strip()
    if re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', s):
        parts = s.split(':')
        if len(parts) == 2:
            s += ':00'
        return s
    if s in ('', '00:00:00', '0', 'None'):
        return ''
    return ''


def read_rows(path):
    # 券商导出：GBK/GB18030 文本 + 制表符分隔
    # 券商导出的编码不统一，gb18030 覆盖面最大；个别字节不规范时用 replace 兜住，
    # 其余列仍然可读，不能因为一个乱码字节整份文件作废。
    last = open(path, encoding='gb18030', errors='replace').read()
    lines = [ln for ln in last.splitlines() if ln.strip()]
    if not lines:
        return [], []
    head = [h.strip() for h in lines[0].split('\t')]
    rows = []
    for ln in lines[1:]:
        cells = ln.split('\t')
        if len(cells) < len(head):
            cells += [''] * (len(head) - len(cells))
        rows.append(dict(zip(head, cells[:len(head)])))
    return head, rows


def parse(cfg, path):
    head, rows = read_rows(path)
    miss = [k for k in (cfg['date'], cfg['op'], '证券代码', '证券名称', '成交均价', '成交数量')
            if k not in head]
    if miss:
        raise RuntimeError('%s 缺列：%s' % (os.path.basename(path), miss))
    out = []
    stats = {'all': len(rows), 'buy': 0, 'sell': 0, 'timed': 0}
    for r in rows:
        op = str(r.get(cfg['op']) or '').strip()
        if op == cfg['buy']:
            side = '买入'
        elif op == cfg['sell']:
            side = '卖出'
        else:
            continue
        code = code6(r.get('证券代码'))
        if not code:
            continue
        t = hms(r.get(cfg['time'])) if cfg['time'] else ''
        if t:
            stats['timed'] += 1
        stats['buy' if side == '买入' else 'sell'] += 1
        price = num(r.get('成交均价'))
        qty = num(r.get('成交数量'))
        amt = num(r.get('成交金额'))
        if amt <= 0 and price > 0 and qty > 0:
            amt = price * qty
        fee = 0.0
        for k in ('总费用', '净手续费', '手续费', '印花税', '交易规费', '证管费',
                  '经手费', '过户费', '清算费', '其他费', '其他杂费'):
            fee += num(r.get(k))
        out.append({
            'stockCode': code,
            'stockName': str(r.get('证券名称') or '').strip(),
            'entryPrice': '%.4f' % price,
            'entryCount': '%g' % qty,
            'entryMoney': '%.2f' % amt,
            'entryDate': day(r.get(cfg['date'])),
            'entryTime': t,
            'opName': side,
            'feeTotal': '%.2f' % fee,
        })
    return out, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dir', default=DESKTOP)
    ap.add_argument('--out', default=os.path.join(BASE, 'tools', '_delivery_raw.json'))
    a = ap.parse_args()
    accounts = []
    for aid, name, fn, cfg in FILES:
        path = os.path.join(a.dir, fn)
        if not os.path.isfile(path):
            print('跳过（文件不存在）', path)
            continue
        rows, st = parse(cfg, path)
        accounts.append({'id': aid, 'name': name, 'file': fn,
                         'page': {'list': rows, 'count': str(len(rows)), 'maxPage': '1'},
                         'stats': st})
        print('%s %s：%d 行 → 买 %d / 卖 %d，带时刻 %d'
              % (name, fn, st['all'], st['buy'], st['sell'], st['timed']))
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, 'w', encoding='utf-8') as f:
        json.dump({'source': '券商交割单', 'accounts': accounts}, f,
                  ensure_ascii=False, separators=(',', ':'))
    print('写好了', a.out)


if __name__ == '__main__':
    main()
