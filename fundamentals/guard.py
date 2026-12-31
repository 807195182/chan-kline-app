"""稳定分派入口：仅依赖标准库 importlib；延迟加载 fundamentals.api 并闭合其导入/运行异常。"""
import importlib


def dispatch(u, one, send):
    try:
        return importlib.import_module('fundamentals.api').handle(u, one, send)
    except Exception:
        return send({'ok': False, 'error': '基本面模块暂不可用',
                     'meta': {'quality': 'error', 'stage': 'import_or_dispatch'}}, 503)
