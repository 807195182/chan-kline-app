import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / '数据源' / 'stockdb' / 'pybao'))

try:
    import stock_sdk
except Exception:  # 环境无 stockdb.pyd 时跳过
    stock_sdk = None


class _Wrap:
    def __init__(self, rows):
        self._rows = rows

    def do(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _FakeRd:
    def __init__(self, factors, bars, fail=False):
        self.factors = factors
        self.bars = bars
        self.fail = fail

    def keys(self, table, code, query):
        if table == '复权':
            if self.fail:
                raise RuntimeError('boom')
            return ['复权:%s:%s' % (code, d) for d, _ in self.factors]
        return []

    def vals(self, table, code, query):
        if table == '复权':
            if self.fail:
                raise RuntimeError('boom')
            return _Wrap([{'div': 0.0, 'cum': v} for _, v in self.factors])
        return _Wrap(self.bars)

    def get(self, *a, **k):
        raise AssertionError('不应再做 rd.get("复权*") 全量预取')


@unittest.skipIf(stock_sdk is None, 'stockdb SDK 不可用')
class StockSdkFqTests(unittest.TestCase):
    bars = [{'date': 20260105, 'open': 10.0, 'high': 10.0, 'low': 10.0, 'close': 10.0, 'pre_close': 10.0}]
    factors = [('20260101', 2.0), ('20260110', 4.0)]

    def _client(self, factors=None, fail=False):
        return stock_sdk.StockDBClient(_raw_client=_FakeRd(self.factors if factors is None else factors,
                                                           self.bars, fail=fail))

    def test_lazy_factor_load_and_formula(self):
        c = self._client()
        self.assertEqual(c._fq_dates, {})
        qfq = c.get_data('600519', start='20260101', end='20260120', frequency='1d', fq='qfq')
        hfq = c.get_data('600519', start='20260101', end='20260120', frequency='1d', fq='hfq')
        self.assertEqual(qfq[0]['close'], 5.0)   # f_latest/f_cur = 4/2，10/2
        self.assertEqual(hfq[0]['close'], 20.0)  # 10/(1/2)
        raw = c.get_data('600519', start='20260101', end='20260120', frequency='1d', fq=None)
        self.assertEqual(raw[0]['close'], 10.0)

    def test_factor_read_error_raises(self):
        c = self._client(fail=True)
        with self.assertRaises(RuntimeError):
            c.get_data('600519', start='20260101', end='20260120', frequency='1d', fq='qfq')

    def test_missing_factor_raises(self):
        c = self._client(factors=[])
        with self.assertRaises(ValueError):
            c.get_data('600519', start='20260101', end='20260120', frequency='1d', fq='hfq')


if __name__ == '__main__':
    unittest.main()
