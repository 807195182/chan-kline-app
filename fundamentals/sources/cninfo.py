"""巨潮资讯公告核对适配器（P0 权威源）：按定期报告类别检索公告标题、公告日与原文链接。

requests 仅在 fetch 函数内延迟导入；不使用 akshare 的失效封装。
"""
from datetime import datetime, timedelta, timezone

from .base import RawBatch

CATEGORIES = {
    'FY': 'category_ndbg_szsh',
    'H1': 'category_bndbg_szsh',
    'Q1': 'category_yjdbg_szsh',
    'Q3': 'category_sjdbg_szsh',
}
CST = timezone(timedelta(hours=8))
_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
    'Referer': 'http://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice',
    'X-Requested-With': 'XMLHttpRequest',
}


def _column(code):
    return 'sse' if code.startswith('6') else 'szse'


def _org_id(code, session):
    r = session.post('http://www.cninfo.com.cn/new/information/topSearch/query',
                     data={'keyWord': code, 'maxNum': '10'}, headers=_HEADERS, timeout=12)
    r.raise_for_status()
    for item in r.json() or []:
        if str(item.get('code')) == code and item.get('orgId'):
            return item['orgId'], item.get('zwjc') or ''
    return '', ''


def _announce_date(ts_ms):
    return datetime.fromtimestamp(int(ts_ms) / 1000.0, CST).strftime('%Y-%m-%d')


def fetch_periodic_announcements(code, start_date, end_date):
    """检索四类定期报告公告（年报/半年报/一季报/三季报），返回原始公告行。"""
    import requests  # 延迟导入
    session = requests.Session()
    org_id, name = _org_id(code, session)
    if not org_id:
        raise RuntimeError('巨潮未找到股票 %s 的 orgId' % code)
    rows = []
    for rtype, category in CATEGORIES.items():
        page = 1
        while page <= 10:
            data = {
                'pageNum': str(page), 'pageSize': '30', 'column': _column(code), 'tabName': 'fulltext',
                'stock': '%s,%s' % (code, org_id), 'searchkey': '', 'secDate': '', 'tdate': '',
                'type': '', 'category': category, 'trade': '',
                'seDate': '%s~%s' % (start_date, end_date), 'sortName': '', 'sortType': '', 'isHLtitle': 'true',
            }
            r = session.post('http://www.cninfo.com.cn/new/hisAnnouncement/query', data=data,
                             headers=_HEADERS, timeout=15)
            r.raise_for_status()
            j = r.json() or {}
            anns = j.get('announcements') or []
            for a in anns:
                title = str(a.get('announcementTitle') or '').replace('<em>', '').replace('</em>', '')
                adj = str(a.get('adjunctUrl') or '')
                ann_id = adj.rsplit('/', 1)[-1].split('.')[0] if adj else ''
                rows.append({
                    'announcement_id': ann_id,
                    'title': title,
                    'announce_date': _announce_date(a.get('announcementTime')) if a.get('announcementTime') else None,
                    'url': ('http://static.cninfo.com.cn/' + adj) if adj else '',
                    'category': rtype,
                    'column': _column(code),
                })
            if not anns:
                break
            total = int(j.get('totalRecordNum') or 0)
            if page * 30 >= total:
                break
            page += 1
    return RawBatch(source_id='cninfo:announcement', dataset='announcement', rows=rows,
                    endpoint='new/hisAnnouncement/query',
                    params={'code': code, 'org_name': name, 'start': start_date, 'end': end_date})
