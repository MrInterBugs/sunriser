"""An SDHC card in SPI mode, backed by an image file: the commands the firmware's FatFs `mmc_spi` driver sends
(CMD0, CMD8, ACMD41, CMD58, CMD9, CMD17/18/12, CMD24/25, ACMD23); others are illegal commands."""
import collections
import os
import struct

BLOCK = 512
R1_IDLE, R1_ILLEGAL, R1_ADDRESS = 0x01, 0x04, 0x20
TOKEN_BLOCK, TOKEN_MULTI, TOKEN_STOP = 0xFE, 0xFC, 0xFD     # data tokens: a block, a block of CMD25, stop
DATA_ACCEPTED, DATA_WRITE_ERROR = 0x05, 0x0D                 # data responses
BUSY = 0x00


class SdCard:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR)
        self.blocks = os.fstat(self.fd).st_size // BLOCK
        self.selected = False
        self.idle = True
        self.app = False                        # the last command was CMD55: this one is an ACMD
        self.out = collections.deque()          # bytes the card sends next
        self.cmd = bytearray()
        self.state = 'cmd'                      # 'cmd', 'read' (CMD18 running), 'write' (waiting for a token), 'data'
        self.multi = False                      # writing with CMD25
        self.block = None
        self.data = bytearray()

    def close(self):
        os.close(self.fd)

    def chip_select(self, level):
        """The chip select line changed (active low)."""
        self.selected = not level
        if not self.selected:
            self.cmd.clear()

    def _data_packet(self, data):
        return [0xFF, TOKEN_BLOCK, *data, 0xFF, 0xFF]   # (the CRC is not checked by the driver)

    def _read_block(self, n):
        return os.pread(self.fd, BLOCK, n * BLOCK).ljust(BLOCK, b'\0')

    def xfer(self, b):
        """One SPI byte each way: the host sends b, the card answers with the byte it returns."""
        if not self.selected:
            return 0xFF
        if self.state == 'read' and not self.out and self.block < self.blocks:
            self.out.extend(self._data_packet(self._read_block(self.block)))
            self.block += 1
        answer = self.out.popleft() if self.out else 0xFF
        if self.state in ('cmd', 'read'):
            if self.cmd or (b & 0xC0) == 0x40:  # a command starts with 01xxxxxx and has 6 bytes
                self.cmd.append(b)
                if len(self.cmd) == 6:
                    self._command(self.cmd[0] & 0x3F, struct.unpack('>I', self.cmd[1:5])[0])
                    self.cmd.clear()
        elif self.state == 'write':
            if b == (TOKEN_MULTI if self.multi else TOKEN_BLOCK):
                self.data = bytearray()
                self.state = 'data'
            elif self.multi and b == TOKEN_STOP:
                self.out.extend([0xFF, BUSY, BUSY])
                self.state = 'cmd'
        elif self.state == 'data':
            self.data.append(b)
            if len(self.data) == BLOCK + 2:     # the block and its CRC
                self._write_block()
        return answer

    def _write_block(self):
        if self.block < self.blocks:
            os.pwrite(self.fd, bytes(self.data[:BLOCK]), self.block * BLOCK)
            self.block += 1
            self.out.extend([DATA_ACCEPTED, BUSY, BUSY])
        else:
            self.out.extend([DATA_WRITE_ERROR, BUSY])
        self.state = 'write' if self.multi else 'cmd'

    def _r1(self, *answer):
        """Answer a command, one byte after it."""
        self.out.clear()
        self.out.extend([0xFF, *answer])

    def _command(self, cmd, arg):
        app, self.app = self.app, False
        idle = R1_IDLE if self.idle else 0
        if self.state == 'read' and cmd != 12:
            return
        if cmd == 0:                            # GO_IDLE_STATE
            self.idle = True
            self._r1(R1_IDLE)
        elif cmd == 8:                          # SEND_IF_COND: the voltage accepted, the check pattern echoed
            self._r1(idle, 0x00, 0x00, 0x01, arg & 0xFF)
        elif cmd == 55:                         # APP_CMD
            self.app = True
            self._r1(idle)
        elif cmd == 41 and app:                 # SD_SEND_OP_COND: initialization done at once
            self.idle = False
            self._r1(0x00)
        elif cmd == 58:                         # READ_OCR: powered up, high capacity (block addresses)
            self._r1(idle, 0xC0, 0xFF, 0x80, 0x00)
        elif cmd == 9:                          # SEND_CSD: version 2, C_SIZE = capacity / 512 KiB - 1
            c_size = self.blocks // 1024 - 1
            csd = bytes([0x40, 0x0E, 0x00, 0x32, 0x5B, 0x59, 0x00, (c_size >> 16) & 0x3F, (c_size >> 8) & 0xFF,
                         c_size & 0xFF, 0x7F, 0x80, 0x0A, 0x40, 0x00, 0x01])
            self._r1(0x00, *self._data_packet(csd))
        elif cmd == 23 and app:                 # SET_WR_BLK_ERASE_COUNT: a hint, nothing to do
            self._r1(0x00)
        elif cmd in (17, 18, 24, 25) and arg >= self.blocks:
            self._r1(R1_ADDRESS)
        elif cmd == 17:                         # READ_SINGLE_BLOCK
            self._r1(0x00, *self._data_packet(self._read_block(arg)))
        elif cmd == 18:                         # READ_MULTIPLE_BLOCK, until CMD12
            self._r1(0x00)
            self.block = arg
            self.state = 'read'
        elif cmd == 12:                         # STOP_TRANSMISSION: a stuff byte, R1, busy
            self.state = 'cmd'
            self._r1(0xFF, 0x00, BUSY)
        elif cmd in (24, 25):                   # WRITE_BLOCK, WRITE_MULTIPLE_BLOCK
            self._r1(0x00)
            self.block = arg
            self.multi = cmd == 25
            self.state = 'write'
        else:
            self._r1(idle | R1_ILLEGAL)
