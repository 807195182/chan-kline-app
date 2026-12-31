"""DataSource 协议与采集返回结构（仅标准库，不 import 第三方 SDK）。"""
from dataclasses import dataclass, field


@dataclass
class RawBatch:
    source_id: str
    dataset: str
    rows: list = field(default_factory=list)
    endpoint: str = ''
    http_status: int = 200
    quality_status: str = 'ok'
    error: str = ''
    params: dict = field(default_factory=dict)
    market_row_count: int = None


class DataSource:
    source_id = ''
    provider_key = ''
    dataset = ''
    endpoint = ''
    source_name = ''
    priority = 4

    def fetch(self, code, **params):
        raise NotImplementedError
