"""冲突台账处置 CLI：冲突只追加，处置通过追加新行完成（不改旧行）。

用法：
  python -m fundamentals.conflicts --list [--code 601808]
  python -m fundamentals.conflicts --conflict-id conf_xxx --status manual_confirmed --verified-by reviewer
"""
import argparse
import os
import sys

from . import store


def main(argv=None):
    ap = argparse.ArgumentParser(description='基本面多源冲突台账查询与追加处置')
    ap.add_argument('--list', action='store_true', help='列出各冲突键最新状态')
    ap.add_argument('--code', default=None, help='按代码过滤（--list）')
    ap.add_argument('--conflict-id', default=None, help='要处置的最新 conflict_id')
    ap.add_argument('--status', default=None, choices=('open', 'manual_confirmed', 'resolved_by_authority'))
    ap.add_argument('--authority-ref', default=None, help='权威公告/依据链接')
    ap.add_argument('--adopted-id', default=None, help='关联的采用记录 adopted_id')
    ap.add_argument('--verified-by', default=None, help='核对人')
    ap.add_argument('--db', default=None, help='数据库路径（默认 tools/fundamentals.db / FUND_DB_PATH）')
    args = ap.parse_args(argv)
    db_file = store.db_path(args.db)
    if not os.path.exists(db_file):
        print('[conflicts] 失败：数据库不存在：%s' % db_file)
        return 1
    if args.conflict_id and args.status:
        if args.status == 'resolved_by_authority' and (not args.authority_ref or not args.verified_by):
            print('[conflicts] 失败：resolved_by_authority 必须同时提供 --authority-ref 与 --verified-by')
            return 2
        if args.status == 'manual_confirmed' and not args.verified_by:
            print('[conflicts] 失败：manual_confirmed 必须提供 --verified-by')
            return 2
    conn = store.connect(db_file)
    try:
        if args.list:
            rows = store.latest_conflicts(conn, code=args.code)
            for r in rows:
                print('%s | %s | %s | %s | %s | %s' % (
                    r['conflict_id'], r.get('code'), r['dataset'], r.get('period_key'),
                    r['conflict_type'], r['resolution_status']))
            print('[conflicts] 共 %d 个冲突键' % len(rows))
            return 0
        if not args.conflict_id or not args.status:
            ap.print_help()
            return 2
        cid = store.resolve_conflict(conn, args.conflict_id, args.status, authority_ref=args.authority_ref,
                                     adopted_id=args.adopted_id, verified_by=args.verified_by)
        conn.commit()
        print('[conflicts] 已追加处置记录 %s（status=%s，对应原冲突 %s）' % (cid, args.status, args.conflict_id))
        return 0
    except Exception as e:
        print('[conflicts] 失败：%s' % e)
        return 1
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
