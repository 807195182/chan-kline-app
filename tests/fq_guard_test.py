import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


class FqGuardTests(unittest.TestCase):
    def setUp(self):
        server._FQ_CACHE.clear()

    def test_offline_entries_reject_fq(self):
        self.assertEqual(server.kline_tdx('159995', '4', 0, fq=1)[0], None)
        self.assertIn('不支持复权', server.kline_tdx('159995', '4', 0, fq=1)[2])
        self.assertIsNone(server.kline_tdx_hist('159995', '0', 0, fq=2))
        self.assertEqual(server.kline_local('159995', '4', fq=1)[0], None)
        self.assertIn('不支持复权', server.kline_local('159995', '4', fq=1)[2])

    def test_tonline_degrade_suffix(self):
        bars = [{'d': '2026-06-01', 'o': 1, 'h': 1, 'l': 1, 'c': 1, 'v': 0}]
        with patch.object(server, '_src_on', return_value=True), \
             patch.object(server, 'kline_tdxon', return_value=(bars, '通达信在线')), \
             patch.object(server, 'lookup_name', return_value=''):
            b, _, src = server._get_kline_raw('000001', 1, '4', 'tonline', 1)
        self.assertEqual(len(b), 1)
        self.assertTrue(src.endswith(server.FQ_DEGRADE_TXT), src)
        with patch.object(server, '_src_on', return_value=True), \
             patch.object(server, 'kline_tdxon', return_value=(bars, '通达信在线·前复权')), \
             patch.object(server, 'lookup_name', return_value=''):
            _, _, src = server._get_kline_raw('600519', 1, '4', 'tonline', 1)
        self.assertEqual(src, '通达信在线·前复权')

    def test_hist_adj_ok_requires_positive_marker(self):
        bars = [{'d': '2026-06-01', 'o': 1, 'h': 1, 'l': 1, 'c': 1, 'v': 0},
                {'d': '2026-06-02', 'o': 1, 'h': 1, 'l': 1, 'c': 1, 'v': 0}]
        sdt = server._hist_parse_time('2026-06-01', False)[0]
        edt = server._hist_parse_time('2026-06-02', True)[0]
        with patch.object(server, '_src_on', return_value=False), \
             patch.object(server, 'tdxon_avail', return_value=False), \
             patch.object(server, 'kline_online', return_value=(bars, '', '通达信在线')), \
             patch.object(server, 'get_kline', return_value=([], '', '')):
            got, _, err = server._hist_fetch('600519', 1, '4', 'auto', 1, sdt, edt)
        self.assertEqual(got, [])
        self.assertTrue(err)
        with patch.object(server, '_src_on', return_value=False), \
             patch.object(server, 'tdxon_avail', return_value=False), \
             patch.object(server, 'kline_online', return_value=(bars, '', '腾讯前复权')), \
             patch.object(server, 'get_kline', return_value=([], '', '')):
            got, src, _ = server._hist_fetch('600519', 1, '4', 'auto', 1, sdt, edt)
        self.assertEqual(len(got), 2)
        self.assertEqual(src, '腾讯前复权')

    def test_tdxon_ratio_guard(self):
        bars = [{'d': 'd%d' % i, 'o': 10.0 + i, 'h': 10.0 + i, 'l': 10.0 + i, 'c': 10.0 + i, 'v': 0}
                for i in range(4)]
        hb_ok = [{'d': 'd%d' % i, 'o': (10.0 + i) * 2.0, 'h': (10.0 + i) * 2.0,
                  'l': (10.0 + i) * 2.0, 'c': (10.0 + i) * 2.0, 'v': 0} for i in range(4)]
        self.assertTrue(server._fq_ratio_guard(bars, hb_ok))
        hb_bad = [dict(x) for x in hb_ok]
        hb_bad[-1]['c'] = hb_bad[-1]['c'] * 2.0
        self.assertFalse(server._fq_ratio_guard(bars, hb_bad))
        out, src = server._tdxon_fq_by_map(bars, hb_bad, 1, '通达信在线')
        self.assertEqual(out, bars)
        self.assertTrue(src.endswith(server.FQ_DEGRADE_TXT), src)
        out, src = server._tdxon_fq_by_map(bars, hb_ok, 1, '通达信在线')
        self.assertEqual(src, '通达信在线·前复权')
        self.assertAlmostEqual(out[0]['c'], 10.0)

    def test_tx_hfq_drift_degrades(self):
        days = ['2026-07-%02d' % d for d in (1, 2, 3, 6, 7, 8, 9, 10, 13, 14)]
        raw = [{'d': d, 'o': 100, 'h': 100, 'l': 100, 'c': 100 + i, 'v': 0} for i, d in enumerate(days)]
        good = [{'d': b['d'], 'o': b['o'] * 2, 'h': b['h'] * 2, 'l': b['l'] * 2, 'c': b['c'] * 2, 'v': 0} for b in raw]
        drift = [{'d': b['d'], 'o': b['o'] * (2 + i * 0.02), 'h': b['h'] * (2 + i * 0.02),
                  'l': b['l'] * (2 + i * 0.02), 'c': b['c'] * (2 + i * 0.02), 'v': 0}
                 for i, b in enumerate(raw)]
        self.assertTrue(server._tx_hfq_ok(good, raw))
        self.assertFalse(server._tx_hfq_ok(drift, raw))

        def fake_get(url, **kw):
            import json
            if 'newfqkline' in url:
                return json.dumps({'data': {'sh600519': {'hfqday': [[b['d'], b['o'], b['c'], b['h'], b['l'], 1] for b in drift]}}})
            return json.dumps({'data': {'sh600519': {'day': [[b['d'], b['o'], b['c'], b['h'], b['l'], 1] for b in raw]}}})

        with patch.object(server, '_src_on', return_value=True), \
             patch.object(server, 'http_get', side_effect=fake_get):
            bars, _, src = server.kline_tx_fq('600519', 1, '4', 2)
        self.assertIn('降级不复权', src)
        self.assertEqual([b['c'] for b in bars], [b['c'] for b in raw])

    def test_em_fq_source_markers(self):
        self.assertTrue(server._fq_degrade_src('腾讯财经(不复权)').endswith(server.FQ_DEGRADE_TXT))
        self.assertEqual(server._fq_degrade_src('通达信在线·后复权'), '通达信在线·后复权')
        self.assertEqual(server._fq_degrade_src(server._fq_degrade_src('通达信在线')),
                         '通达信在线' + server.FQ_DEGRADE_TXT)


if __name__ == '__main__':
    unittest.main()
