"""STM32F107 (SunRiser 8) and STM32F407 (SunRiser 10) peripherals, modelled at register level as far as the firmware
uses them. Every other register, and every peripheral machine.py does not list, keeps what is written. The firmware
accesses all of them as 32-bit registers. Times are CPU cycles (Machine.now())."""
import calendar
import time


class Regs:
    """Registers as storage; subclasses intercept single registers in rd() and wr()."""

    def __init__(self, m, name):
        self.m = m
        self.name = name
        self.reset()

    def reset(self):
        self.r = {}

    def read_cb(self, uc, off, size, _):
        return self.rd(off)

    def write_cb(self, uc, off, size, value, _):
        self.wr(off, value)

    def rd(self, a):
        return self.r.get(a, 0)

    def wr(self, a, v):
        self.r[a] = v


class Rcc(Regs):
    """Clocks are ready as soon as they are switched on. The reset flags and the backup domain control register
    belong to the machine (they survive a system reset); writing a peripheral's reset bit resets its model."""

    def __init__(self, m, name, f4):
        self.CFGR, self.BDCR, self.CSR = (0x08, 0x70, 0x74) if f4 else (0x04, 0x20, 0x24)
        self.RESETS = {0x10: 'AHB1', 0x20: 'APB1', 0x24: 'APB2'} if f4 else {0x28: 'AHB', 0x10: 'APB1', 0x0C: 'APB2'}
        super().__init__(m, name)

    def reset(self):
        self.r = {0x00: 0x83}

    def rd(self, a):
        v = self.r.get(a, 0)
        if a == 0x00:                           # CR: HSE, PLL, PLL2/PLLI2S, PLL3 ready once on
            return v | ((v & 0x15010001) << 1)
        if a == self.CFGR:                      # SWS follows SW
            return (v & ~0xC) | ((v & 3) << 2)
        if a == self.BDCR:                      # LSERDY follows LSEON
            return self.m.backup.bdcr | ((self.m.backup.bdcr & 1) << 1)
        if a == self.CSR:                       # reset flags; LSIRDY follows LSION
            return self.m.reset_flags | (v & 1) | ((v & 1) << 1)
        return v

    def wr(self, a, v):
        if a == self.BDCR:
            self.m.backup.bdcr = v & ~2
            return
        if a == self.CSR and v & (1 << 24):     # RMVF
            self.m.reset_flags = 0
        if a in self.RESETS:
            for bit in range(32):
                if v & (1 << bit) and not self.r.get(a, 0) & (1 << bit):
                    p = self.m.reset_lines.get((self.RESETS[a], bit))
                    if p:
                        p.reset()
        self.r[a] = v


class Flash(Regs):
    """The flash interface: unlocking, and page (F1) or sector (F4) erase. Programming is a store into the flash
    array (machine.py); operations finish at once."""
    KEY1, KEY2 = 0x45670123, 0xCDEF89AB

    def __init__(self, m, name, f4):
        self.f4 = f4
        self.LOCK, self.STRT = (1 << 31, 1 << 16) if f4 else (1 << 7, 1 << 6)
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.locked = True
        self.last_key = None

    def rd(self, a):
        if a == 0x10:
            return self.r.get(a, 0) | (self.LOCK if self.locked else 0)
        return self.r.get(a, 0)

    def wr(self, a, v):
        if a == 0x04:                           # KEYR: KEY1 then KEY2 unlocks
            if self.last_key == self.KEY1 and v == self.KEY2:
                self.locked = False
            self.last_key = v
        elif a == 0x10:                         # CR
            if v & self.LOCK:
                self.locked = True
            if not self.locked and v & self.STRT and v & 2:     # PER (F1) / SER (F4)
                self._erase(v)
            self.r[a] = v & ~self.LOCK & ~self.STRT
        else:
            self.r[a] = v

    def _erase(self, cr):
        if not self.f4:                         # the 2 KiB page that FLASH_AR points into
            start, size = (self.r.get(0x14, 0) - self.m.board.flash_base) & ~0x7FF, 0x800
        else:                                   # sector SNB: 16 KiB sectors 0-3, a 64 KiB sector 4, then 128 KiB
            n = (cr >> 3) & 0xF
            if n < 4:
                start, size = n * 0x4000, 0x4000
            elif n == 4:
                start, size = 0x10000, 0x10000
            else:
                start, size = (n - 4) * 0x20000, 0x20000
        self.m.flash_erase(start, size)


class Gpio(Regs):
    """A GPIO port. Inputs read high (the board's pull-ups); outputs are set and cleared through BSRR."""

    def __init__(self, m, name, f4):
        self.f4 = f4
        self.IDR, self.ODR, self.BSRR = (0x10, 0x14, 0x18) if f4 else (0x08, 0x0C, 0x10)
        self.watch = {}                         # pin -> callback(level), on output changes
        super().__init__(m, name)

    def reset(self):
        self.r = {} if self.f4 else {0x00: 0x44444444, 0x04: 0x44444444}
        self.odr = 0

    def outputs(self):
        """The pins configured as outputs."""
        if self.f4:
            moder = self.r.get(0x00, 0)
            return sum(1 << pin for pin in range(16) if (moder >> (2 * pin)) & 3 == 1)
        cfg = self.r.get(0x00, 0x44444444) | (self.r.get(0x04, 0x44444444) << 32)
        return sum(1 << pin for pin in range(16) if (cfg >> (4 * pin)) & 3)

    def rd(self, a):
        if a == self.IDR:
            out = self.outputs()
            return (self.odr & out) | (0xFFFF & ~out)
        if a == self.ODR:
            return self.odr
        return self.r.get(a, 0)

    def wr(self, a, v):
        if a == self.BSRR:
            odr = (self.odr & ~(v >> 16)) | (v & 0xFFFF)
            changed, self.odr = odr ^ self.odr, odr
            for pin, cb in self.watch.items():
                if changed & (1 << pin):
                    cb(bool(odr & (1 << pin)))
        else:
            self.r[a] = v


class Timer(Regs):
    """A timer: the counter follows the device's time (TIM6 times the firmware's microsecond delays); the compare
    registers are the PWM outputs."""

    def __init__(self, m, name, clock, on_ccr=None):
        self.clock = clock
        self.on_ccr = on_ccr
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.base = 0                           # counter value at self.start
        self.start = self.m.now()

    def _ticks(self, now):
        return (now - self.start) * self.clock // self.m.board.hz // (self.r.get(0x28, 0) + 1)

    def _period(self):
        return (self.r.get(0x2C, 0xFFFF) or 0xFFFF) + 1

    def _rebase(self):
        now = self.m.now()
        if self.r.get(0x00, 0) & 1:             # CEN
            self.base = (self.base + self._ticks(now)) % self._period()
        self.start = now

    def rd(self, a):
        if a == 0x24:                           # CNT
            return (self.base + self._ticks(self.m.now())) % self._period()
        return self.r.get(a, 0)

    def wr(self, a, v):
        if a in (0x00, 0x28, 0x2C):             # CR1, PSC, ARR
            self._rebase()
        elif a == 0x14 and v & 1:               # EGR UG: the counter restarts
            self.base, self.start = 0, self.m.now()
        elif 0x34 <= a <= 0x40 and self.on_ccr and self.r.get(a) != v:
            self.on_ccr(self, (a - 0x34) // 4, v)
        self.r[a] = v


class Spi(Regs):
    """SPI master, full duplex, 8 bit: a write to DR exchanges a byte with the device at once."""

    def __init__(self, m, name, device):
        self.device = device
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.rx = 0
        self.rxne = False

    def rd(self, a):
        if a == 0x08:                           # SR: TXE, RXNE
            return 0x02 | self.rxne
        if a == 0x0C:
            self.rxne = False
            return self.rx
        return self.r.get(a, 0)

    def wr(self, a, v):
        if a == 0x0C:
            self.rx = self.device.xfer(v & 0xFF)
            self.rxne = True
        else:
            self.r[a] = v


CR1_PE, CR1_START, CR1_STOP, CR1_ACK, CR1_SWRST = 1, 1 << 8, 1 << 9, 1 << 10, 1 << 15
SR1_SB, SR1_ADDR, SR1_BTF, SR1_RXNE, SR1_TXE, SR1_AF = 1, 1 << 1, 1 << 2, 1 << 6, 1 << 7, 1 << 10
SR2_MSL, SR2_BUSY, SR2_TRA = 1, 1 << 1, 1 << 2


class I2c(Regs):
    """I2C master (the STM32F1/F4 I2C v1) with devices by 7-bit address."""

    def __init__(self, m, name, devices):
        self.devices = devices
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.sr1 = 0
        self.sr2 = 0
        self.dev = None
        self.mode = None          # None, 'tx' or 'rx'
        self.sr1_read = False
        self.data = None          # byte in DR (receiving)
        self.shift = None         # byte behind it

    def rd(self, a):
        if a == 0x14:                           # SR1
            self.sr1_read = True
            return self.sr1
        if a == 0x18:                           # SR2: read after SR1 clears ADDR
            if self.sr1 & SR1_ADDR and self.sr1_read:
                self.sr1 &= ~SR1_ADDR
                if self.mode == 'rx':
                    self._fetch()
                else:
                    self.sr1 |= SR1_TXE
            self.sr1_read = False
            return self.sr2
        if a == 0x10:                           # DR: the next byte moves up while ACK is set and STOP is not
            v = self.data if self.data is not None else 0xFF
            self.data, self.shift = self.shift, None
            cr1 = self.r.get(0x00, 0)
            if self.data is not None and cr1 & CR1_ACK and not cr1 & CR1_STOP:
                self.shift = self.dev.read() if self.dev else 0xFF
            self._flags()
            return v
        return self.r.get(a, 0)

    def _fetch(self):
        self.data = self.dev.read() if self.dev else 0xFF
        self.shift = self.dev.read() if self.dev and self.r.get(0x00, 0) & CR1_ACK else None
        self._flags()

    def _flags(self):
        self.sr1 &= ~(SR1_RXNE | SR1_BTF)
        if self.data is not None:
            self.sr1 |= SR1_RXNE
            if self.shift is not None:
                self.sr1 |= SR1_BTF             # a second byte waits behind the one in DR

    def wr(self, a, v):
        if a == 0x00:                           # CR1: START and STOP clear themselves once done
            if v & CR1_SWRST:
                self.reset()
                self.r[0x00] = v
                return
            if v & CR1_PE and v & CR1_START:
                self.sr1 = (self.sr1 & ~(SR1_ADDR | SR1_BTF | SR1_RXNE)) | SR1_SB
                self.sr2 |= SR2_MSL | SR2_BUSY
                self.data = self.shift = None
                v &= ~CR1_START
            if v & CR1_PE and v & CR1_STOP:
                self.dev = None
                self.mode = None
                self.sr2 &= ~(SR2_MSL | SR2_BUSY | SR2_TRA)
                self.sr1 &= ~(SR1_TXE | SR1_BTF)
                v &= ~CR1_STOP
            if not v & CR1_PE:
                self.sr2 &= ~(SR2_MSL | SR2_BUSY | SR2_TRA)
            self.r[0x00] = v
        elif a == 0x10:                         # DR
            if self.sr1 & SR1_SB:               # the address byte after START
                self.sr1 &= ~SR1_SB
                read = bool(v & 1)
                self.dev = self.devices.get(v >> 1)
                if self.dev:
                    self.dev.start(read)
                    self.mode = 'rx' if read else 'tx'
                    self.sr1 |= SR1_ADDR
                    self.sr2 = (self.sr2 & ~SR2_TRA) | (0 if read else SR2_TRA)
                else:
                    self.sr1 |= SR1_AF          # no device answers
            elif self.mode == 'tx' and self.dev:
                self.dev.write(v & 0xFF)
                self.sr1 |= SR1_TXE | SR1_BTF
        elif a == 0x14:
            self.sr1 &= v | ~0xDF00             # the error flags clear when written 0
        else:
            self.r[a] = v


class Eeprom24:
    """A 24AA02E48 as the firmware reads it: a word address, then the EUI-48 at 0xFA."""

    def __init__(self, mac):
        self.mem = bytearray(b'\xff' * 256)
        self.mem[0xFA:0x100] = mac
        self.ptr = 0
        self.addressing = False

    def start(self, read):
        self.addressing = not read

    def write(self, b):
        if self.addressing:
            self.ptr = b
            self.addressing = False

    def read(self):
        v = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) & 0xFF
        return v


class Usart(Regs):
    """A USART with nothing attached: always ready to transmit, never receiving."""

    def rd(self, a):
        return 0xC0 if a == 0x00 else self.r.get(a, 0)     # SR: TXE, TC


class Exti(Regs):
    def wr(self, a, v):
        self.r[a] = self.r.get(a, 0) & ~v if a == 0x14 else v      # PR: write 1 to clear


class Backup:
    """The battery-backed domain: the RTC, backup registers and RCC_BDCR. The RTC's seconds follow the device's clock,
    starting at the time saved with the state plus the time since (the battery kept it running)."""

    def __init__(self, m, state):
        self.m = m
        self.bdcr = state.get('bdcr', 0)
        self.regs = {int(k): v for k, v in state.get('regs', {}).items()}
        now = int(time.time())
        self.epoch = state.get('rtc', now) + max(0, now - state.get('saved_at', now))
        self.epoch_cycle = 0

    def seconds(self):
        """The RTC's current time in seconds since 1970 (float)."""
        return self.epoch + (self.m.now() - self.epoch_cycle) / self.m.board.hz

    def set_seconds(self, s):
        self.epoch = s
        self.epoch_cycle = self.m.now()

    def state(self):
        return {'bdcr': self.bdcr, 'regs': {str(k): v for k, v in self.regs.items()}, 'rtc': int(self.seconds()),
                'saved_at': int(time.time())}


CRL_SECF, CRL_RSF, CRL_CNF, CRL_RTOFF = 1, 1 << 3, 1 << 4, 1 << 5


class RtcF1(Regs):
    """The STM32F1 RTC: a 32-bit seconds counter with the second interrupt."""

    def __init__(self, m, name, irq):
        self.irq = irq
        self.last = None
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.crh = 0
        self.crl = 0
        self.cnf = None                         # counter halves written in configuration mode

    def next_event(self):
        s = self.m.backup.seconds()
        return self.m.now() + max(1, int((int(s) + 1 - s) * self.m.board.hz))

    def advance(self, now):
        c = int(self.m.backup.seconds())
        if self.last is not None and c != self.last:
            self.crl |= CRL_SECF
        self.last = c
        self._irq()

    def _irq(self):
        self.m.scs.set_irq(self.irq, bool(self.crh & self.crl & CRL_SECF))

    def rd(self, a):
        if a == 0x00:                           # CRH
            return self.crh
        if a == 0x04:                           # CRL: always synchronized, the last write always done
            return self.crl | CRL_RSF | CRL_RTOFF
        if a in (0x18, 0x1C):                   # CNTH, CNTL
            c = int(self.m.backup.seconds())
            return (c >> 16) & 0xFFFF if a == 0x18 else c & 0xFFFF
        return self.r.get(a, 0)

    def wr(self, a, v):
        if a == 0x00:
            self.crh = v & 7
            self._irq()
        elif a == 0x04:
            if self.crl & CRL_CNF and not v & CRL_CNF and self.cnf:     # leaving configuration mode sets the counter
                c = int(self.m.backup.seconds())
                c = (self.cnf.get(0x18, c >> 16) << 16) | self.cnf.get(0x1C, c & 0xFFFF)
                self.m.backup.set_seconds(c)
                self.last = c
            self.cnf = (self.cnf or {}) if v & CRL_CNF else None
            self.crl = (self.crl & v & CRL_SECF) | (v & CRL_CNF)       # SECF clears when written 0
            self._irq()
        elif a in (0x18, 0x1C) and self.crl & CRL_CNF:
            self.cnf[a] = v & 0xFFFF
        else:
            self.r[a] = v


class BkpF1(Regs):
    """STM32F1 backup registers, kept with the backup domain (writable once PWR_CR.DBP is set)."""

    def rd(self, a):
        return self.m.backup.regs.get(a, 0)

    def wr(self, a, v):
        if self.m.pwr.r.get(0, 0) & 0x100:
            self.m.backup.regs[a] = v & 0xFFFF


def _bcd(n):
    return ((n // 10) << 4) | (n % 10)


def _unbcd(b):
    return (b >> 4) * 10 + (b & 0xF)


class RtcF4(Regs):
    """The STM32F4 RTC: a BCD calendar (two-digit year) set in initialization mode, the wakeup timer on the 1 Hz
    clock with its interrupt, and the backup registers."""
    INIT, INITF, WUTF = 1 << 7, 1 << 6, 1 << 10

    def __init__(self, m, name, irq):
        self.irq = irq
        super().__init__(m, name)

    def reset(self):
        self.r = {}
        self.isr = 0
        self.written = {}                       # TR and DR written in initialization mode
        self.wut_next = None

    def _wakeup_enabled(self):
        return self.r.get(0x08, 0) & (1 << 10)  # CR.WUTE

    def next_event(self):
        if not self._wakeup_enabled():
            self.wut_next = None
            return None
        if self.wut_next is None:
            self.wut_next = self.m.now() + (self.r.get(0x14, 0) + 1) * self.m.board.hz
        return self.wut_next

    def advance(self, now):
        t = self.next_event()
        if t is not None and now >= t:
            self.isr |= self.WUTF
            self.wut_next = now + (self.r.get(0x14, 0) + 1) * self.m.board.hz
            self._irq()

    def _irq(self):
        self.m.scs.set_irq(self.irq, bool(self.isr & self.WUTF and self.r.get(0x08, 0) & (1 << 14)))

    def rd(self, a):
        if a in (0x00, 0x04):                   # TR, DR
            t = time.gmtime(int(self.m.backup.seconds()))
            if a == 0x00:
                return (_bcd(t.tm_hour) << 16) | (_bcd(t.tm_min) << 8) | _bcd(t.tm_sec)
            return ((_bcd(t.tm_year % 100) << 16) | ((t.tm_wday + 1) << 13) | (_bcd(t.tm_mon) << 8)
                    | _bcd(t.tm_mday))
        if a == 0x0C:                           # ISR: synchronized (RSF), calendar initialized (INITS)
            return self.isr | 0x30 | (0 if self._wakeup_enabled() else 4)     # WUTWF while the timer is off
        if 0x50 <= a < 0xA0:
            return self.m.backup.regs.get(a, 0)
        return self.r.get(a, 0)

    def wr(self, a, v):
        if 0x50 <= a < 0xA0:
            self.m.backup.regs[a] = v
        elif a == 0x0C:
            if self.isr & self.INIT and not v & self.INIT and self.written:
                self._set_calendar()
            self.isr = (v & self.INIT) | (self.INITF if v & self.INIT else 0) | (self.isr & v & self.WUTF)
            self._irq()
        elif a in (0x00, 0x04) and self.isr & self.INIT:
            self.written[a] = v
        else:
            self.r[a] = v
            if a in (0x08, 0x14):               # CR, WUTR
                self.wut_next = None
                self._irq()

    def _set_calendar(self):
        t = time.gmtime(int(self.m.backup.seconds()))
        tr = self.written.get(0x00)
        dr = self.written.get(0x04)
        hour, minute, sec = ((_unbcd((tr >> 16) & 0x3F), _unbcd((tr >> 8) & 0x7F), _unbcd(tr & 0x7F))
                             if tr is not None else (t.tm_hour, t.tm_min, t.tm_sec))
        year, month, day = ((2000 + _unbcd((dr >> 16) & 0xFF), _unbcd((dr >> 8) & 0x1F), _unbcd(dr & 0x3F))
                            if dr is not None else (t.tm_year, t.tm_mon, t.tm_mday))
        try:
            self.m.backup.set_seconds(calendar.timegm((year, month, day, hour, minute, sec)))
        except (ValueError, OverflowError):
            self.m.log(f'rtc: invalid calendar written: {year}-{month}-{day} {hour}:{minute}:{sec}')
        self.written = {}
