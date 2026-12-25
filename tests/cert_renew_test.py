import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tools.make_cert as make_cert


class TailscaleRenewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.temp.name, 'certs')
        self.old_out = make_cert.OUT
        make_cert.OUT = self.out
        make_cert.SRV_CRT = os.path.join(self.out, 'tailscale.crt')
        make_cert.SRV_KEY = os.path.join(self.out, 'tailscale.key')
        self.addCleanup(self._restore_paths)
        self.addCleanup(self.temp.cleanup)

    def _restore_paths(self):
        make_cert.OUT = self.old_out
        make_cert.SRV_CRT = os.path.join(self.old_out, 'server.crt')
        make_cert.SRV_KEY = os.path.join(self.old_out, 'server.key')

    def write_old_pair(self):
        os.makedirs(self.out, exist_ok=True)
        with open(make_cert.SRV_CRT, 'wb') as f:
            f.write(b'old-cert')
        with open(make_cert.SRV_KEY, 'wb') as f:
            f.write(b'old-key')

    def run_renew(self, cert=b'new-cert', key=b'new-key', returncode=0,
                  timeout=False, fail_key_replace=False, expired=False):
        real_isfile = os.path.isfile
        real_replace = os.replace
        context = type('Context', (), {
            'load_cert_chain': lambda _self, certfile, keyfile:
                None if (Path(certfile).read_bytes() == b'new-cert'
                         and Path(keyfile).read_bytes() == b'new-key')
                else (_ for _ in ()).throw(ssl.SSLError('certificate/key mismatch'))
        })()
        dates = {'notBefore': 'Jan  1 00:00:00 2020 GMT',
                 'notAfter': ('Jan  1 00:00:00 2021 GMT' if expired
                              else 'Jan  1 00:00:00 2035 GMT')}

        def fake_isfile(path):
            if path == r'C:\Program Files\Tailscale\tailscale.exe':
                return True
            return real_isfile(path)

        def fake_run(args, **kwargs):
            if timeout:
                raise subprocess.TimeoutExpired(args, 10)
            cert_path = next(x.split('=', 1)[1] for x in args if x.startswith('--cert-file='))
            key_path = next(x.split('=', 1)[1] for x in args if x.startswith('--key-file='))
            Path(cert_path).write_bytes(cert)
            Path(key_path).write_bytes(key)
            return type('ProcessResult', (), {'returncode': returncode})()

        def fake_replace(src, dst):
            if (fail_key_replace and os.path.basename(src) == 'tailscale.key'
                    and os.path.basename(os.path.dirname(src)).startswith('.tailscale-renew-')):
                raise OSError('simulated key replace failure')
            return real_replace(src, dst)

        with ExitStack() as stack:
            stack.enter_context(patch.object(make_cert.os.path, 'isfile', side_effect=fake_isfile))
            stack.enter_context(patch.object(make_cert, 'ts_cert_fresh', return_value=False))
            stack.enter_context(patch.object(make_cert, 'ts_dnsname', return_value='node.example.ts.net'))
            stack.enter_context(patch.object(make_cert.subprocess, 'run', side_effect=fake_run))
            stack.enter_context(patch.object(make_cert.ssl._ssl, '_test_decode_cert', return_value=dates))
            stack.enter_context(patch.object(make_cert.ssl, 'SSLContext', return_value=context))
            if fail_key_replace:
                stack.enter_context(patch.object(make_cert.os, 'replace', side_effect=fake_replace))
            return make_cert.renew_ts_cert()

    def assert_no_renew_dirs(self):
        if not os.path.isdir(self.out):
            return
        self.assertFalse(any(name.startswith('.tailscale-renew-') for name in os.listdir(self.out)))

    def test_success_updates_pair_after_validation(self):
        self.write_old_pair()
        self.assertEqual(self.run_renew(), 0)
        self.assertEqual(Path(make_cert.SRV_CRT).read_bytes(), b'new-cert')
        self.assertEqual(Path(make_cert.SRV_KEY).read_bytes(), b'new-key')
        self.assert_no_renew_dirs()

    def test_missing_output_directory_is_created(self):
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self.run_renew(), 0)
        self.assertTrue(os.path.isdir(self.out))
        self.assertEqual(Path(make_cert.SRV_CRT).read_bytes(), b'new-cert')
        self.assert_no_renew_dirs()

    def test_timeout_or_invalid_pair_keeps_old_pair(self):
        for kwargs in ({'timeout': True}, {'key': b'mismatched-key'}, {'expired': True}, {'returncode': 1}):
            with self.subTest(kwargs=kwargs):
                self.write_old_pair()
                self.assertEqual(self.run_renew(**kwargs), 1)
                self.assertEqual(Path(make_cert.SRV_CRT).read_bytes(), b'old-cert')
                self.assertEqual(Path(make_cert.SRV_KEY).read_bytes(), b'old-key')
                self.assert_no_renew_dirs()

    def test_second_replace_failure_rolls_back_both_files(self):
        self.write_old_pair()
        self.assertEqual(self.run_renew(fail_key_replace=True), 1)
        self.assertEqual(Path(make_cert.SRV_CRT).read_bytes(), b'old-cert')
        self.assertEqual(Path(make_cert.SRV_KEY).read_bytes(), b'old-key')
        self.assert_no_renew_dirs()


if __name__ == '__main__':
    unittest.main()
