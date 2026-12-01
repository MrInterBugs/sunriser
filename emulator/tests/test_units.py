"""Unit tests of the emulator's parts: python3 -m unittest discover -s emulator/tests"""
import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS  # noqa: E402
from unicorn.arm_const import UC_CPU_ARM_CORTEX_M3, UC_ARM_REG_PC, UC_ARM_REG_SP, UC_ARM_REG_R4  # noqa: E402

from sunriser_emu import cortexm, extract, fat  # noqa: E402
from sunriser_emu.bee import Bee  # noqa: E402
from sunriser_emu.net import offline_pass  # noqa: E402
from sunriser_emu.sdcard import SdCard  # noqa: E402


def make_bee(path, records):
    """A minimal CDB file holding records (the hash tables are not needed to read it in order)."""
    body = b''.join(struct.pack('<II', len(k), len(v)) + k + v for k, v in records)
    end = 0x800 + len(body)
    with open(path, 'wb') as f:
        f.write(struct.pack('<II', end, 0) * 256 + body)


class BeeTest(unittest.TestCase):
    def test_images_and_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'NEW.BEE')
            make_bee(p, [(b'web#index.html#gzip', b'\xc2'), (b'___firmware_description', b'SunRiser X v9'),
                         (b'___firmware', b'A' * 2000), (b'___bootloader', b'B' * 1500)])
            bee = Bee(p)
            self.assertEqual(bee.description, 'SunRiser X v9')
            self.assertEqual(bee.images(8), (b'B' * 1500, b'A' * 2000))
            with self.assertRaises(ValueError):
                bee.images(10)

    def test_extract_writes_the_files_sunriser_factory_packs(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'NEW.BEE')
            make_bee(p, [(b'___firmware_description', b'SunRiser X v9'), (b'___firmware', b'A' * 2000),
                         (b'___bootloader', b'B' * 1500), (b'___firmware10', b'C' * 3000)])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(extract.main([p, d]), 0)
            self.assertEqual(sorted(n for n in os.listdir(d) if n.endswith('.bin')),
                             ['bootloader.bin', 'main.bin', 'main10.bin'])
            with open(os.path.join(d, 'main10.bin'), 'rb') as f:
                self.assertEqual(f.read(), b'C' * 3000)


class FatTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.card = os.path.join(self.dir.name, 'sd.img')

    def tearDown(self):
        self.dir.cleanup()

    def test_new_card(self):
        data = os.urandom(10000)
        fat.make_card(self.card, 512, {'NEW.BEE': data, 'EMPTY.TXT': b''})
        with open(self.card, 'rb') as f:
            mbr = f.read(512)
            f.seek(fat.PART_START * 512)
            vbr = f.read(512)
        self.assertEqual(struct.unpack_from('<I', mbr, 0x1C6)[0], fat.PART_START)      # first partition
        self.assertEqual(vbr[82:90], b'FAT32   ')
        self.assertEqual(vbr[13], fat.CLUSTER_SECTORS)
        self.assertEqual(sorted(fat.listdir(self.card)), ['EMPTY.TXT', 'NEW.BEE'])
        self.assertEqual(fat.get_file(self.card, 'NEW.BEE'), data)
        self.assertEqual(fat.get_file(self.card, 'EMPTY.TXT'), b'')
        self.assertIsNone(fat.get_file(self.card, 'NOPE.BIN'))

    def test_replace_file(self):
        fat.make_card(self.card, 512, {'NEW.BEE': os.urandom(50000), 'FACTORY.BEE': b'f' * 9000})
        new = os.urandom(20000)
        fat.put_file(self.card, 'NEW.BEE', new)
        fat.put_file(self.card, 'OTHER.BIN', b'x' * 5000)
        self.assertEqual(fat.get_file(self.card, 'NEW.BEE'), new)
        self.assertEqual(fat.get_file(self.card, 'FACTORY.BEE'), b'f' * 9000)
        self.assertEqual(fat.get_file(self.card, 'OTHER.BIN'), b'x' * 5000)
        self.assertEqual(fat.sizes(self.card, ''), {'NEW.BEE': 20000, 'FACTORY.BEE': 9000, 'OTHER.BIN': 5000})

    def test_log_follower_prints_appended_lines(self):
        fat.make_card(self.card, 512, {})
        fat._mtools('mmd', '-i', fat._drive(self.card), '::/LOGS', '::/LOGS/2026', '::/LOGS/2026/11', '::/LOGS/2026/12')
        fat.put_file(self.card, 'LOGS/2026/11/30.LOG', b'yesterday\n')
        fat.put_file(self.card, 'LOGS/2026/12/01.LOG', b'old line\n')
        lines = []
        follower = fat.LogFollower(self.card, lambda line, err: lines.append((line, err)))
        follower.mark()                                   # what was there before is not printed
        follower.poll()
        self.assertEqual(lines, [])
        fat.put_file(self.card, 'LOGS/2026/12/01.LOG', b'old line\nnew line\npart')
        fat.put_file(self.card, 'LOGS/2026/12/01.ERR', b'!!! error\n')
        follower.poll()
        self.assertEqual(lines, [('new line', False), ('!!! error', True)])
        fat.put_file(self.card, 'LOGS/2026/12/01.LOG', b'old line\nnew line\npartial line\n')
        follower.poll()
        self.assertEqual(lines[-1], ('partial line', False))

    def test_log_follower_prints_a_new_days_file_from_its_start(self):
        fat.make_card(self.card, 512, {})
        lines = []
        follower = fat.LogFollower(self.card, lambda line, err: lines.append((line, err)))
        follower.mark()                                   # no logs yet, as on a new card
        fat._mtools('mmd', '-i', fat._drive(self.card), '::/LOGS', '::/LOGS/2026', '::/LOGS/2026/12')
        fat.put_file(self.card, 'LOGS/2026/12/01.LOG', b'first boot\n')
        follower.poll()
        self.assertEqual(lines, [('first boot', False)])


class SdCardTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        path = os.path.join(self.dir.name, 'sd.img')
        with open(path, 'wb') as f:
            f.truncate(4 * 1024 * 1024)
            f.seek(512 * 7)
            f.write(bytes(range(256)) * 2)
        self.sd = SdCard(path)
        self.sd.chip_select(False)

    def tearDown(self):
        self.sd.close()
        self.dir.cleanup()

    def x(self, b=0xFF):
        return self.sd.xfer(b)

    def cmd(self, n, arg=0):
        for b in bytes([0x40 | n]) + struct.pack('>I', arg) + b'\x95':
            self.x(b)
        for _ in range(10):
            r = self.x()
            if not r & 0x80:
                return r
        self.fail(f'no response to CMD{n}')

    def block(self, n):
        while self.x() != 0xFE:
            pass
        data = bytes(self.x() for _ in range(n))
        self.x(), self.x()
        return data

    def test_init_like_fatfs(self):
        self.assertEqual(self.cmd(0), 1)
        self.assertEqual(self.cmd(8, 0x1AA), 1)
        self.assertEqual([self.x() for _ in range(4)], [0, 0, 1, 0xAA])
        self.assertEqual(self.cmd(55), 1)
        self.assertEqual(self.cmd(41, 1 << 30), 0)
        self.assertEqual(self.cmd(58), 0)
        self.assertEqual(self.x() & 0x40, 0x40)        # CCS: block addressing
        self.assertEqual(self.cmd(9), 0)
        csd = self.block(16)
        blocks = (((csd[7] & 63) << 16 | csd[8] << 8 | csd[9]) + 1) << 10
        self.assertEqual(blocks, 8192)

    def test_read_write(self):
        self.cmd(0)
        self.assertEqual(self.cmd(17, 7), 0)
        self.assertEqual(self.block(512), bytes(range(256)) * 2)
        self.assertEqual(self.cmd(24, 3), 0)
        self.x(), self.x(0xFE)
        for b in b'\x5a' * 512 + b'\xff\xff':
            self.x(b)
        self.assertEqual(self.x() & 0x1F, 0x05)
        while self.x() != 0xFF:
            pass
        self.assertEqual(self.cmd(18, 3), 0)          # multiple block read, stopped by CMD12
        self.assertEqual(self.block(512), b'\x5a' * 512)
        self.assertEqual(self.block(512), bytes(512))
        self.assertEqual(self.cmd(12), 0)
        while self.x() != 0xFF:
            pass
        self.assertEqual(self.cmd(25, 10), 0)         # multiple block write
        for value in (1, 2):
            self.x(), self.x(0xFC)
            for b in bytes([value]) * 512 + b'\xff\xff':
                self.x(b)
            self.assertEqual(self.x() & 0x1F, 0x05)
            while self.x() != 0xFF:
                pass
        self.x(0xFD)
        while self.x() != 0xFF:
            pass
        self.cmd(17, 11)
        self.assertEqual(self.block(512), b'\x02' * 512)

    def test_deselected_card_is_silent(self):
        self.sd.chip_select(True)
        self.assertEqual(self.x(0x40), 0xFF)


def frame(proto, dst, sport=1234, dport=80, flags=0x10):
    ip = bytes([0x45, 0, 0, 40, 0, 0, 0, 0, 64, proto, 0, 0, 10, 0, 2, 15]) + bytes(dst)
    l4 = struct.pack('>HH', sport, dport) + bytes(8) + bytes([0x50, flags]) + bytes(6)
    return bytes(12) + b'\x08\x00' + ip + l4


class OfflineTest(unittest.TestCase):
    def test_policy(self):
        self.assertTrue(offline_pass(bytes(12) + b'\x08\x06' + bytes(28)))                    # ARP
        self.assertTrue(offline_pass(frame(17, (255, 255, 255, 255), 68, 67)))                 # DHCP
        self.assertTrue(offline_pass(frame(6, (10, 0, 2, 2), 80, 51000, 0x12)))               # SYN-ACK
        self.assertFalse(offline_pass(frame(6, (10, 0, 2, 2), 51000, 80, 0x02)))              # own SYN
        self.assertFalse(offline_pass(frame(17, (10, 0, 2, 3), 5000, 53)))                     # DNS
        self.assertFalse(offline_pass(frame(6, (93, 184, 216, 34), 80, 51000, 0x10)))         # elsewhere
        self.assertTrue(offline_pass(frame(1, (10, 0, 2, 2))))                                 # ICMP: ping
        self.assertFalse(offline_pass(frame(2, (10, 0, 2, 2))))                                # IGMP
        self.assertFalse(offline_pass(bytes(12) + b'\x86\xdd' + bytes(60)))                    # IPv6


class FakeMachine:
    class board:
        hz = 1_000_000
        flash_base = 0x08000000

    def __init__(self, uc):
        self.uc = uc
        self.t = 0
        self.stopped = False

    def now(self):
        return self.t

    def stop(self):
        self.stopped = True
        self.uc.emu_stop()

    def cpu_fault(self, msg):
        raise AssertionError(msg)


class ExceptionTest(unittest.TestCase):
    # main: timer = 25; while (timer); done = 1; for (;;) r4++     handler: ticks++; if (timer) timer--
    MAIN = bytes.fromhex('054a192111601368002bfcd1034a012111600134fde7000004000020' '08000020')
    HANDLER = bytes.fromhex('4ff00050016801310160416809b1013941607047')

    def test_handler_counts_down_a_loop_interrupted_anywhere(self):
        uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M3)
        uc.mem_map(0x08000000, 0x1000)
        uc.mem_map(0x20000000, 0x1000)
        uc.mem_write(0x08000000, struct.pack('<II', 0x20001000, 0x08000101) + bytes(13 * 4)
                     + struct.pack('<I', 0x08000181))
        uc.mem_write(0x08000100, self.MAIN)
        uc.mem_write(0x08000180, self.HANDLER)
        m = FakeMachine(uc)
        scs = cortexm.SCS(m, fpu=False)
        scs.write_cb(uc, 0x14, 4, 999, None)        # SYST_RVR: a tick every 1000 cycles
        scs.write_cb(uc, 0x10, 4, 7, None)          # SYST_CSR: on, with its interrupt, on the core clock
        uc.reg_write(UC_ARM_REG_SP, 0x20001000)
        uc.reg_write(UC_ARM_REG_PC, 0x08000101)
        for i in range(400):                        # a tick every third slice; slices of 7 to 19 instructions
            m.t += 350
            scs.advance(m.t)
            scs.dispatch()
            uc.emu_start(uc.reg_read(UC_ARM_REG_PC) | 1, 0xFFFFFFFF, count=7 + i % 13)
        ticks, timer, done = struct.unpack('<III', bytes(uc.mem_read(0x20000000, 12)))
        self.assertEqual(timer, 0)
        self.assertEqual(done, 1)
        self.assertEqual(ticks, 140)                # 400 slices of 350 cycles, a tick every 1000
        self.assertEqual(uc.reg_read(UC_ARM_REG_SP), 0x20001000)
        self.assertGreater(uc.reg_read(UC_ARM_REG_R4), 0)
        self.assertEqual(scs.active, [])


if __name__ == '__main__':
    unittest.main()
