"""The Cortex-M3/M4 core peripherals Unicorn leaves out, as far as the firmware uses them: SysTick, the NVIC and the
SCB's vector table offset and reset request, and exception entry and return. Unicorn executes the instructions;
exceptions are taken here between slices of execution and returned from in an interrupt hook (the CPU reports a
branch to an EXC_RETURN value as interrupt 8)."""
import struct
from unicorn import UC_HOOK_INTR
from unicorn.arm_const import (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12,
                               UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_XPSR, UC_ARM_REG_SP, UC_ARM_REG_CONTROL,
                               UC_ARM_REG_PRIMASK, UC_ARM_REG_FPSCR, UC_ARM_REG_S0)

FRAME = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12, UC_ARM_REG_LR, UC_ARM_REG_PC,
         UC_ARM_REG_XPSR)
S_REGS = tuple(UC_ARM_REG_S0 + i for i in range(16))
EXCP_EXCEPTION_EXIT = 8
CPU_EXCEPTIONS = {1: 'undefined instruction', 2: 'SVC (not modelled)', 17: 'no coprocessor', 18: 'invalid state',
                  0x10001: 'WFI/WFE (not modelled)'}
SYSTICK = 15
CONTROL_SPSEL, CONTROL_FPCA = 2, 4


class Fault(Exception):
    pass


class SCS:
    """The system control space (0xE000E000-0xE000EFFF) and the exception state of the core. Registers other than
    those the firmware uses keep what is written."""

    def __init__(self, m, fpu):
        self.m = m
        self.fpu = fpu
        self.uc = m.uc
        self.uc.hook_add(UC_HOOK_INTR, self._intr)
        self.reset()

    def reset(self):
        self.store = {}
        self.enabled = 0                        # NVIC_ISER: bit n enables IRQ n
        self.pending = 0
        self.levels = 0                         # interrupt lines asserted by the peripherals
        self.priority = bytearray(96)           # NVIC_IPR (4 bits implemented); SysTick keeps priority 0
        self.vtor = 0
        self.active = []                        # [(exception, EXC_RETURN)], innermost last
        self.st_csr = self.st_rvr = 0
        self.st_start = self.m.now()            # cycle at which the counter was last reloaded from RVR
        self.st_countflag = False
        self.st_pending = False
        self.st_owed = 0                        # ticks due but not yet taken (a slice ran long)

    # -- SysTick --
    def _st_period(self):
        return (self.st_rvr + 1) * (1 if self.st_csr & 4 else 8)

    def next_event(self):
        if self.st_csr & 1 and self.st_rvr:
            return self.st_start + self._st_period()
        return None

    def advance(self, now):
        if not (self.st_csr & 1 and self.st_rvr):
            return
        period = self._st_period()
        if now >= self.st_start + period:
            n = (now - self.st_start) // period
            self.st_start += n * period
            self.st_countflag = True
            if self.st_csr & 2:
                self.st_owed = min(self.st_owed + n, 50)
                self.st_pending = True

    # -- registers --
    def read_cb(self, uc, off, size, _):
        a = off & ~3
        if a == 0x010:                          # SYST_CSR: COUNTFLAG clears on read
            v = self.st_csr | (0x10000 if self.st_countflag else 0)
            self.st_countflag = False
        elif 0x100 <= a < 0x10C or 0x180 <= a < 0x18C:
            v = (self.enabled >> ((a & 0x7F) * 8)) & 0xFFFFFFFF
        else:
            v = self.store.get(a, 0)
        return (v >> ((off & 3) * 8)) & ((1 << (size * 8)) - 1)

    def write_cb(self, uc, off, size, value, _):
        if 0x400 <= off < 0x460:                # NVIC_IPR, one byte per interrupt
            for i in range(size):
                self.priority[off - 0x400 + i] = (value >> (8 * i)) & 0xF0
            return
        a = off & ~3
        self.store[a] = value
        if a == 0x010:
            if value & 1 and not self.st_csr & 1:
                self.st_start = self.m.now()
            self.st_csr = value & 7
        elif a == 0x014:
            self.st_rvr = value & 0xFFFFFF
        elif 0x100 <= a < 0x10C:
            self.enabled |= value << ((a - 0x100) * 8)
        elif 0x180 <= a < 0x18C:
            self.enabled &= ~(value << ((a - 0x180) * 8))
        elif 0x280 <= a < 0x28C:
            self.pending &= ~(value << ((a - 0x280) * 8))
        elif a == 0xD08:
            self.vtor = value & 0xFFFFFF80
        elif a == 0xD0C and value >> 16 == 0x05FA and value & 4:
            self.m.request_reset('software (SYSRESETREQ)')

    # -- interrupts --
    def set_irq(self, irq, level):
        if level:
            self.levels |= 1 << irq
        else:
            self.levels &= ~(1 << irq)

    def _priority(self, e):
        return 0 if e == SYSTICK else self.priority[e - 16]

    def _pending(self):
        """Exceptions waiting to be taken: SysTick and the enabled interrupts whose line is asserted (a line stays
        pending while its handler runs, and is taken again after it if still asserted)."""
        active_irqs = sum(1 << (e - 16) for e, _ in self.active if e >= 16)
        self.pending |= self.levels & ~active_irqs
        ready = self.pending & self.enabled
        return ([SYSTICK] if self.st_pending else []) + [16 + n for n in range(ready.bit_length()) if ready >> n & 1]

    def _execution_priority(self):
        if self.uc.reg_read(UC_ARM_REG_PRIMASK) & 1:
            return 0
        return min((self._priority(e) for e, _ in self.active), default=256)

    def dispatch(self):
        """Take the most urgent pending exception if it preempts what runs now; repeat for nested preemption."""
        while True:
            pending = self._pending()
            if not pending:
                return
            best = min(pending, key=lambda e: (self._priority(e), e))
            if self._priority(best) >= self._execution_priority():
                return
            if best == SYSTICK:
                self.st_owed = max(0, self.st_owed - 1)
                self.st_pending = False
            else:
                self.pending &= ~(1 << (best - 16))
            self.enter(best)

    # -- exception entry and return --
    def _vector(self, e):
        base = self.vtor or self.m.board.flash_base
        return struct.unpack('<I', bytes(self.uc.mem_read(base + 4 * e, 4)))[0]

    def enter(self, e):
        uc = self.uc
        control = uc.reg_read(UC_ARM_REG_CONTROL)
        thread = not self.active
        if thread and control & CONTROL_SPSEL:
            raise Fault('exception entry from thread mode on the process stack is not modelled')
        fp = self.fpu and bool(control & CONTROL_FPCA)
        size = 0x68 if fp else 0x20
        sp = uc.reg_read(UC_ARM_REG_SP)
        frame = (sp - size) & ~7
        regs = [uc.reg_read(r) for r in FRAME]
        regs[6] &= ~1
        regs[7] = (regs[7] & ~(1 << 9)) | ((1 << 9) if (sp - size) & 4 else 0)
        data = struct.pack('<8I', *regs)
        if fp:
            data += struct.pack('<16I', *(uc.reg_read(r) for r in S_REGS))
            data += struct.pack('<II', uc.reg_read(UC_ARM_REG_FPSCR), 0)
        uc.mem_write(frame, data)
        uc.reg_write(UC_ARM_REG_SP, frame)
        exc_return = 0xFFFFFFE1 | (0 if fp else 0x10) | (8 if thread else 0)
        uc.reg_write(UC_ARM_REG_LR, exc_return)
        uc.reg_write(UC_ARM_REG_XPSR, 0x01000000 | e)
        if fp:
            uc.reg_write(UC_ARM_REG_CONTROL, control & ~CONTROL_FPCA)
        handler = self._vector(e)
        if not handler & 1:
            raise Fault(f'vector of exception {e} is {handler:#010x}')
        uc.reg_write(UC_ARM_REG_PC, handler | 1)
        self.active.append((e, exc_return))

    def _exit(self):
        uc = self.uc
        if not self.active:
            raise Fault(f'exception return with no active exception (PC {uc.reg_read(UC_ARM_REG_PC):#010x})')
        e, exc_return = self.active.pop()
        if e == SYSTICK and self.st_owed:
            self.st_pending = True              # catch up with ticks missed while a slice ran long
        fp = not exc_return & 0x10
        sp = uc.reg_read(UC_ARM_REG_SP)
        regs = list(struct.unpack('<8I', bytes(uc.mem_read(sp, 32))))
        if fp:
            sregs = struct.unpack('<18I', bytes(uc.mem_read(sp + 0x20, 72)))
            for r, v in zip(S_REGS, sregs):
                uc.reg_write(r, v)
            uc.reg_write(UC_ARM_REG_FPSCR, sregs[16])
        xpsr = regs[7]
        for r, v in zip(FRAME[:7], regs[:7]):
            uc.reg_write(r, v)
        uc.reg_write(UC_ARM_REG_XPSR, xpsr & ~(1 << 9))
        uc.reg_write(UC_ARM_REG_PC, regs[6] | 1)
        uc.reg_write(UC_ARM_REG_SP, sp + (0x68 if fp else 0x20) + (4 if xpsr & (1 << 9) else 0))
        if fp and exc_return & 8:
            uc.reg_write(UC_ARM_REG_CONTROL, uc.reg_read(UC_ARM_REG_CONTROL) | CONTROL_FPCA)

    def _intr(self, uc, intno, _):
        # Either way the slice ends: the next one starts where the hook has left the PC.
        try:
            if intno == EXCP_EXCEPTION_EXIT:
                self._exit()
            else:
                self.m.cpu_fault(f'CPU exception: {CPU_EXCEPTIONS.get(intno, intno)}')
        except Fault as f:
            self.m.cpu_fault(str(f))
        self.m.stop()
