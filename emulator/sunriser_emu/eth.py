"""The Ethernet MAC of the STM32F107/F407 (Synopsys MAC with descriptor DMA, chained descriptors as libopencm3 sets
them up) and a LAN8720 PHY on its management interface, with the link always up. Frames leave through
Network.send() and arrive by deliver(); the MAC appends the frame check sequence on receipt, as the hardware does."""
import collections
import struct
import zlib

from .stm32 import Regs

OWN = 1 << 31
T_LS, T_FS = 1 << 29, 1 << 28
R_FS, R_LS = 1 << 9, 1 << 8
DMASR_TS, DMASR_TBUS, DMASR_RS, DMASR_RBUS = 1, 4, 1 << 6, 1 << 7
MAX_QUEUED = 256                                # frames waiting for the device before more are dropped


class Lan8720:
    """The PHY's registers: link up, autonegotiated 100 Mbit/s full duplex, no symbol errors."""

    def __init__(self):
        self.regs = {0: 0x3100, 1: 0x782D, 2: 0x0007, 3: 0xC0F1, 31: 0x1058}

    def read(self, reg):
        return self.regs.get(reg, 0)

    def write(self, reg, value):
        if reg == 0:
            value &= ~(0x8000 | 0x0200)          # reset and autonegotiation restart complete at once
        self.regs[reg] = value


class Ethernet(Regs):
    def __init__(self, m, name, network):
        self.network = network
        self.phy = Lan8720()
        self.rxq = collections.deque()
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.dmasr = 0
        self.tx_ptr = self.rx_ptr = None
        self.tx_frame = b''

    def _r32(self, addr):
        return struct.unpack('<I', bytes(self.m.uc.mem_read(addr, 4)))[0]

    def _w32(self, addr, v):
        self.m.uc.mem_write(addr, struct.pack('<I', v & 0xFFFFFFFF))

    def rd(self, a):
        if a == 0x1014:                         # DMASR: frames that arrived meanwhile go in first
            self.service()
            return self.dmasr
        return self.r.get(a, 0)

    def wr(self, a, v):
        if a == 0x0010:                         # MACMIIAR: a management frame, done at once
            if v & 1:
                reg = (v >> 6) & 31
                if v & 2:
                    self.phy.write(reg, self.r.get(0x14, 0) & 0xFFFF)
                else:
                    self.r[0x14] = self.phy.read(reg)
            self.r[a] = v & ~1
        elif a == 0x1004:                       # DMATPDR
            self._tx()
        elif a == 0x1008:                       # DMARPDR
            self.dmasr &= ~DMASR_RBUS
            self.service()
        elif a == 0x1014:                       # DMASR: write 1 to clear
            self.dmasr &= ~v
        elif a == 0x1018:                       # DMAOMR: start transmission (ST) and reception (SR)
            old = self.r.get(a, 0)
            self.r[a] = v & ~(1 << 20)          # FTF clears itself
            if v & (1 << 13) and not old & (1 << 13):
                self.tx_ptr = self.r.get(0x1010, 0)
                self._tx()
            if v & 2 and not old & 2:
                self.rx_ptr = self.r.get(0x100C, 0)
                self.service()
        else:
            self.r[a] = v

    def _tx_enabled(self):
        return self.r.get(0x1018, 0) & (1 << 13) and self.r.get(0x0000, 0) & (1 << 3) and self.tx_ptr is not None

    def _rx_enabled(self):
        return self.r.get(0x1018, 0) & 2 and self.r.get(0x0000, 0) & (1 << 2) and self.rx_ptr is not None

    def _tx(self):
        """Send the frames of the descriptors the device has handed over, up to the first one it still owns."""
        if not self._tx_enabled():
            return
        while True:
            d = self.tx_ptr
            d0 = self._r32(d)
            if not d0 & OWN:
                self.dmasr |= DMASR_TBUS
                return
            self.dmasr &= ~DMASR_TBUS
            n = self._r32(d + 4) & 0x1FFF
            if d0 & T_FS:
                self.tx_frame = b''
            self.tx_frame += bytes(self.m.uc.mem_read(self._r32(d + 8), n))
            if d0 & T_LS:
                self.network.send(self.tx_frame)
                self.dmasr |= DMASR_TS
            self._w32(d, d0 & ~OWN & ~0xFFFF)
            self.tx_ptr = self._r32(d + 12)

    def deliver(self, frame):
        """A frame from the network; it waits while the device has no free receive descriptor."""
        if len(self.rxq) < MAX_QUEUED:
            self.rxq.append(frame)
            self.service()

    def service(self):
        while self.rxq and self._rx_enabled():
            if not self._receive(self.rxq[0]):
                return
            self.rxq.popleft()

    def _receive(self, frame):
        """Write a frame into the descriptors the device owns, or report that there are too few (RBUS)."""
        frame = frame.ljust(60, b'\0')
        frame += struct.pack('<I', zlib.crc32(frame) & 0xFFFFFFFF)
        chain = []
        d, need = self.rx_ptr, len(frame)
        while need > 0 and len(chain) < 8:
            if not self._r32(d) & OWN:
                break
            size = self._r32(d + 4) & 0x1FFF
            chain.append((d, size))
            need -= size
            d = self._r32(d + 12)
        if need > 0:
            self.dmasr |= DMASR_RBUS
            return False
        off = 0
        for i, (desc, size) in enumerate(chain):
            part = frame[off:off + size]
            self.m.uc.mem_write(self._r32(desc + 8), part)
            off += len(part)
            status = (R_FS if i == 0 else 0) | (R_LS | (len(frame) << 16) if i == len(chain) - 1 else 0)
            self._w32(desc, status)
        self.rx_ptr = d                         # the descriptor after the last one used
        self.dmasr |= DMASR_RS
        return True
