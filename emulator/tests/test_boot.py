"""End to end: a new device boots the firmware of an update file, installs it from its card and serves its web
interface. Needs the file: SUNRISER_BEE=/path/to/NEW.BEE python3 -m unittest discover -s emulator/tests"""
import gzip
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

try:
    import msgpack                              # requirements-dev.txt
except ImportError:
    msgpack = None

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from sunriser_emu import fat  # noqa: E402
from sunriser_emu.bee import Bee  # noqa: E402
from sunriser_emu.machine import Machine, create_state  # noqa: E402
from sunriser_emu.net import Network  # noqa: E402

BEE = os.environ.get('SUNRISER_BEE')


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def fetch(url, data=None, method='GET', timeout=10):
    req = urllib.request.Request(url, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return r.status, gzip.decompress(body) if r.headers.get('Content-Encoding') == 'gzip' else body


@unittest.skipUnless(BEE and msgpack, 'set SUNRISER_BEE to an update file (and install requirements-dev.txt)')
class BootTest(unittest.TestCase):
    def boot(self, board):
        bee = Bee(BEE)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        create_state(d.name, board, bee)
        port = free_port()
        m = Machine(board, d.name, Network(port, '127.0.0.1', False, lambda msg: None), quiet=True)
        t = threading.Thread(target=m.run, daemon=True)
        t.start()

        def stop():
            m.stop_reason = 'stopped'
            m.stop()
            t.join(10)
        self.addCleanup(stop)
        base = f'http://127.0.0.1:{port}'
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            self.assertIsNone(m.stop_reason)
            try:
                if fetch(base + '/state', timeout=2)[0] == 200:
                    return m, d.name, base
            except OSError:
                time.sleep(0.5)
        self.fail('the web server did not come up')

    def check(self, board):
        m, state_dir, base = self.boot(board)
        status, body = fetch(base + '/')
        self.assertEqual(status, 200)
        self.assertIn(b'<html', body.lower())
        state = msgpack.unpackb(fetch(base + '/state')[1])
        self.assertEqual(state['sunriser'], str(board))
        self.assertEqual(len(state['pwms']), board)            # one LED channel per output: 8 or 10
        self.assertEqual(state['lan_ip'], '10.0.2.15')
        # a configuration value written and read back
        self.assertEqual(fetch(base + '/', msgpack.packb({'testvalue': 1}), 'PUT')[0], 200)
        status, body = fetch(base + '/', msgpack.packb(['testvalue']), 'POST')
        self.assertEqual(status, 200)
        self.assertEqual(msgpack.unpackb(body)['testvalue'], 1)
        card = os.path.join(state_dir, 'sdcard.img')
        names = fat.listdir(card)
        self.assertIn('FIRMWARE.BEE', names)                     # installed from NEW.BEE by the firmware
        self.assertIn('LOGS/', names)

    def test_sunriser8(self):
        self.check(8)

    def test_sunriser10(self):
        self.check(10)


if __name__ == '__main__':
    unittest.main()
