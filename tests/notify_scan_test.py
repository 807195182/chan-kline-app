import datetime
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


class NotifyScanGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.temp.name, 'notify.json')
        self.addCleanup(self.temp.cleanup)
        self.state_patch = patch.object(server, 'NOTIFY_STATE', self.state_path)
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.stock_key = server._notify_stock_key('000001', 1, 'stock')
        self.now = datetime.datetime.now().replace(second=0, microsecond=0)
        self.period = '4'

    def write_state(self, seen=None):
        state = {'on': {'b2': True}, 'periods': [self.period],
                 'stocks': [{'code': '000001', 'name': 'sample', 'market': 1,
                             'cat': 'stock', 'notify': True}],
                 'tier': 'plain', 'fq': 0, 'dsrc': 'auto', 'level': 'seg',
                 'macdMult': 1, 'seen': seen or {}}
        with open(self.state_path, 'w', encoding='utf-8') as f:
            json.dump(state, f)

    def run_scan(self, events, send_result=None, fresh_side_effect=None):
        item = {'key': self.stock_key + '|' + self.period, 'stock': self.stock_key,
                'period': self.period, 'bars': [{'d': self.now.strftime('%Y-%m-%d 00:00')}]}
        output = {'ok': True, 'algoVersion': '2', 'results': [
            {'key': item['key'], 'stock': self.stock_key, 'period': self.period, 'events': events}
        ]}
        calls = []

        def fake_send(*args):
            with open(self.state_path, encoding='utf-8') as f:
                marks = json.load(f)['seen'][self.stock_key][self.period]['m']
            calls.append((args, dict(marks)))
            return send_result or {'ok': True}

        patches = [patch.object(server, '_notify_algo_version', return_value='2'),
                   patch.object(server, '_notify_node', return_value='node'),
                   patch.object(server, '_notify_fetch', return_value=(item, '')),
                   patch.object(server.subprocess, 'run', return_value=type('P', (), {
                       'stdout': json.dumps(output).encode('utf-8')})()),
                   patch.object(server, 'wecom_send', side_effect=fake_send)]
        if fresh_side_effect is not None:
            patches.append(patch.object(server, '_notify_signal_fresh', side_effect=fresh_side_effect))
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            if fresh_side_effect is None:
                result = server._notify_scan_once_unlocked(self.now, 'test')
            else:
                with patches[5]:
                    result = server._notify_scan_once_unlocked(self.now, 'test')
        return result, calls

    def event(self, at=None, seq=10, sig='bs|seg|B2'):
        at = at or self.now.strftime('%Y-%m-%d %H:%M')
        return {'sig': sig, 'dir': '买', 'at': at, 'event_at': at,
                'confirm_at': at, 'fresh_at': self.now.strftime('%Y-%m-%d %H:%M'),
                'seq': seq, 'pending': False, 'cats': ['b2'], 'body': 'test'}

    def seen(self, marks, algo='2'):
        return {self.stock_key: {self.period: {'v': 3, 'a': algo, 'm': marks}}}

    def test_historical_event_cannot_use_latest_fresh_at(self):
        historical = '2025-04-11 00:00'
        self.write_state(self.seen({'bs|seg|B2|买': {'at': historical, 'seq': 1, 's': 'sent'}}))
        result, calls = self.run_scan([self.event(historical, 2)])
        self.assertEqual(calls, [])
        self.assertEqual(result['stale'], 1)

    def test_new_signal_group_is_baselined_without_push(self):
        old = self.now.strftime('%Y-%m-%d 00:00')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}))
        op = self.event(sig='op|seg|买|2')
        result, calls = self.run_scan([op])
        self.assertEqual(calls, [])
        self.assertEqual(result['baseline'], 1)

    def test_algorithm_version_change_rebuilds_baseline(self):
        old = self.now.strftime('%Y-%m-%d 00:00')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}, algo='1'))
        result, calls = self.run_scan([self.event(old, 2)])
        self.assertEqual(calls, [])
        self.assertEqual(result['baseline'], 1)

    def test_fresh_event_is_reserved_before_send_and_marked_sent(self):
        old = (self.now - datetime.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}))
        result, calls = self.run_scan([self.event(seq=2)])
        self.assertEqual(result['pushed'], 1)
        self.assertEqual(calls[0][1]['bs|seg|B2|买']['s'], 'reserved')
        with open(self.state_path, encoding='utf-8') as f:
            mark = json.load(f)['seen'][self.stock_key][self.period]['m']['bs|seg|B2|买']
        self.assertEqual(mark['s'], 'sent')
        repeated, repeat_calls = self.run_scan([self.event(seq=2)])
        self.assertEqual(repeat_calls, [])
        self.assertEqual(repeated['pushed'], 0)

    def test_delayed_event_is_checked_again_immediately_before_send(self):
        old = (self.now - datetime.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}))
        result, calls = self.run_scan([self.event(seq=2)], fresh_side_effect=[(True, ''), (False, 'expired')])
        self.assertEqual(calls, [])
        self.assertEqual(result['stale'], 1)

    def test_known_rate_limit_failure_retries_only_after_freshness_check(self):
        old = (self.now - datetime.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}))
        result, _ = self.run_scan([self.event(seq=2)],
                                  {'ok': False, 'notSent': True, 'retryAfter': 1, 'error': 'limited'})
        self.assertEqual(result['failed'], 1)
        with open(self.state_path, encoding='utf-8') as f:
            self.assertEqual(json.load(f)['seen'][self.stock_key][self.period]['m']['bs|seg|B2|买']['s'], 'retry')
        result, calls = self.run_scan([self.event(seq=2)])
        self.assertEqual(result['pushed'], 1)
        self.assertEqual(len(calls), 1)

    def test_ambiguous_network_failure_is_not_resent(self):
        old = (self.now - datetime.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}))
        result, _ = self.run_scan([self.event(seq=2)], {'ok': False, 'error': 'request timed out'})
        self.assertEqual(result['failed'], 1)
        with open(self.state_path, encoding='utf-8') as f:
            self.assertEqual(json.load(f)['seen'][self.stock_key][self.period]['m']['bs|seg|B2|买']['s'], 'uncertain')
        repeated, calls = self.run_scan([self.event(seq=2)])
        self.assertEqual(calls, [])
        self.assertEqual(repeated['pushed'], 0)

    def test_unreadable_waterline_fails_closed(self):
        with open(self.state_path, 'w', encoding='utf-8') as f:
            f.write('{broken')
        result, calls = self.run_scan([self.event()])
        self.assertEqual(result.get('skipped'), 'state_unreadable')
        self.assertEqual(calls, [])
        with open(self.state_path, encoding='utf-8') as f:
            self.assertEqual(f.read(), '{broken')

    def test_expired_reservation_becomes_uncertain_without_duplicate_send(self):
        at = self.now.strftime('%Y-%m-%d %H:%M')
        reserved = {'at': at, 'seq': 10, 's': 'reserved',
                    'r': self.now.timestamp() - server.NOTIFY_RESERVATION_TTL - 1}
        self.write_state(self.seen({'bs|seg|B2|买': reserved}))
        result, calls = self.run_scan([self.event(at, 10)])
        self.assertEqual(calls, [])
        self.assertEqual(result['pushed'], 0)
        with open(self.state_path, encoding='utf-8') as f:
            mark = json.load(f)['seen'][self.stock_key][self.period]['m']['bs|seg|B2|买']
        self.assertEqual(mark['s'], 'uncertain')

    def test_settings_update_does_not_overwrite_unreadable_waterline(self):
        with open(self.state_path, 'w', encoding='utf-8') as f:
            f.write('{broken')
        result = server.notify_update_settings({})
        self.assertFalse(result['ok'])
        with open(self.state_path, encoding='utf-8') as f:
            self.assertEqual(f.read(), '{broken')

    def test_reservation_save_failure_blocks_send(self):
        old = (self.now - datetime.timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M')
        self.write_state(self.seen({'bs|seg|B2|买': {'at': old, 'seq': 1, 's': 'sent'}}))
        with patch.object(server, '_notify_save', return_value=False):
            result, calls = self.run_scan([self.event(seq=2)])
        self.assertEqual(calls, [])
        self.assertTrue(result['saveFailed'])

    def test_op_confirmation_time_uses_event_index_not_latest_bar(self):
        start = datetime.datetime(2025, 1, 1, 9, 30)
        bars = []
        for i in range(80):
            close = 20 + 0.03 * i + 2 * math.sin(i * math.pi / 8)
            bars.append({'d': (start + datetime.timedelta(minutes=i)).strftime('%Y-%m-%d %H:%M'),
                         'o': close, 'h': close + 0.3, 'l': close - 0.3, 'c': close, 'v': 1000})
        stock = {'key': 'op-confirm-test', 'stock': '000001|1|stock', 'period': '4',
                 'pname': '日', 'code': '000001', 'name': 'sample', 'tier': 'plain', 'bars': bars}
        out = subprocess.run(['node', str(Path(__file__).resolve().parents[1] / 'notify_scan.js')],
                             input=json.dumps({'stocks': [stock]}).encode('utf-8'),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                             cwd=Path(__file__).resolve().parents[1])
        events = json.loads(out.stdout)['results'][0]['events']
        ops = [event for event in events if event['sig'].startswith('op|')]
        self.assertTrue(ops)
        self.assertTrue(any(event['confirm_at'] != event['fresh_at'] for event in ops))
        for event in ops:
            self.assertEqual(event['confirm_at'], bars[event['seq']]['d'])


if __name__ == '__main__':
    unittest.main()
