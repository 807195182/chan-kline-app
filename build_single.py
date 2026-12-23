#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把拆开的骨架 + style.css + boot.js + chan.js + strategy.js + app.js 打回单文件，供「资料库」发布用。

为什么需要它：本机服务能同时送出 .css / .js，托管平台只认一份 HTML；
发布前跑一次，产物是 dist/kline.single.html，内容和拆分前完全等价（脚本与样式顺序保持一致）。

用法：
    python build_single.py            # 输出 dist/kline.single.html
    python build_single.py --check    # 只校验五份源文件是否完整，不写产物
"""

import io
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
SKELETON = 'kline.html'
CSS = 'style.css'
BOOT = 'boot.js'
CHAN = 'chan.js'
STRAT = 'strategy.js'
APP = 'app.js'
OUT_DIR = os.path.join(BASE, 'dist')
OUT = os.path.join(OUT_DIR, 'kline.single.html')
# 投资账本买卖点：本机走 /api/trades，单文件离线版没有服务，构建时把快照内联进去
TRADES = os.path.join(BASE, 'holdings', 'trades.json')

BANNER = '<!-- 由 build_single.py 生成，勿直接改这个文件；改 kline.html / style.css / chan.js / strategy.js / app.js 后重新构建 -->\n'


def read(name):
    path = os.path.join(BASE, name)
    if not os.path.isfile(path):
        sys.exit('缺少源文件：%s' % path)
    return io.open(path, encoding='utf-8', errors='ignore').read()


def inline(html, kind, ref, payload, name):
    """把 `<link href=ref>` / `<script src=ref>` 换成内联的 <style>/<script>。

    骨架上的其它属性（尤其 data-page-node-id / data-pnid-children）原样搬到新标签上：
    资料库的页面编辑器靠这些 id 认节点，丢了就等于平台侧多出一个“新元素”。
    """
    if kind == 'css':
        pat = re.compile(r'<link\b([^>]*?)href="%s"([^>]*?)>' % re.escape(ref), re.I)
    else:
        pat = re.compile(r'<script\b([^>]*?)src="%s"([^>]*?)>\s*</script>' % re.escape(ref), re.I)
    m = pat.search(html)
    if not m:
        sys.exit('骨架里找不到 %s 的引用：%s' % (name, ref))
    attrs = (m.group(1) + m.group(2))
    # 去掉只对内联方式有意义的属性，其余（id / data-* ）保留
    attrs = re.sub(r'\s(rel|href|src|type|defer|async)="[^"]*"', '', attrs, flags=re.I).strip()
    attrs = (' ' + attrs) if attrs else ''
    tag = 'style' if kind == 'css' else 'script'
    mark = '/* ==== %s ==== */' % name
    new = '<%s%s>\n%s\n%s\n</%s>' % (tag, attrs, mark, payload, tag)
    return html[:m.start()] + new + html[m.end():]


def main():
    html = read(SKELETON)
    css = read(CSS)
    boot = read(BOOT)
    chan = read(CHAN)
    strat = read(STRAT)
    app = read(APP)

    # boot 必须在样式之前跑（主题首帧），app 必须在骨架之后跑（要拿 #embed-data）。
    # 内联时留一行来源标记，出问题时能一眼看出是哪份文件的内容。
    html = inline(html, 'js', './boot.js', boot, BOOT)
    html = inline(html, 'css', './style.css', css, CSS)
    # 缠论引擎必须排在 app.js 之前：app.js 顶部的解构 shim 从 window.ChanCore 取实现。
    html = inline(html, 'js', './chan.js', chan, CHAN)
    html = inline(html, 'js', './strategy.js', strat, STRAT)
    html = inline(html, 'js', './app.js', app, APP)
    # 把账本买卖点快照塞进占位 script：本地版留 {}（由 /api/trades 提供），
    # 单文件版必须是实数据，否则离线打开时一个买卖点也看不到。
    trades = '{}'
    if os.path.isfile(TRADES):
        trades = io.open(TRADES, encoding='utf-8', errors='ignore').read().strip()
    pat = re.compile(r'(<script id="embed-trades" type="application/json">).*?(</script>)', re.S)
    if pat.search(html):
        html = pat.sub(lambda m: m.group(1) + trades + m.group(2), html, count=1)
    else:
        print('警告：骨架里没有 #embed-trades 占位，单文件版将拿不到账本买卖点')
    # 平台注入脚本在本机由 server.py 返回空 JS，单文件发布时保留原引用即可（平台自己会注入）
    html = BANNER + html

    if '--check' in sys.argv:
        print('OK 源文件齐全：%s %s %s %s %s %s' % (SKELETON, CSS, BOOT, CHAN, STRAT, APP))
        print('   预计产物体积：%.2f MB' % (len(html.encode('utf-8')) / 1048576.0))
        return

    if not os.path.isdir(OUT_DIR):
        os.makedirs(OUT_DIR)
    io.open(OUT, 'w', encoding='utf-8', newline='').write(html)
    total = len(html.encode('utf-8'))
    css_kb = len(css.encode('utf-8')) / 1024.0
    boot_kb = len(boot.encode('utf-8')) / 1024.0
    chan_kb = len(chan.encode('utf-8')) / 1024.0
    strat_kb = len(strat.encode('utf-8')) / 1024.0
    app_kb = len(app.encode('utf-8')) / 1024.0
    print('已生成 %s' % OUT)
    print('  体积 %.2f MB（app %.0f KB · 引擎 %.0f KB · 样式 %.0f KB · 首帧 %.0f KB · 骨架与离线数据 %.0f KB）'
          % (total / 1048576.0, app_kb, chan_kb + strat_kb, css_kb, boot_kb,
             total / 1024.0 - app_kb - chan_kb - strat_kb - css_kb - boot_kb))


if __name__ == '__main__':
    main()
