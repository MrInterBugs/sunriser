"""The SD card image: an MBR with one FAT32 partition, as a card formatted on a PC. Formatting, copying files and
reading them back is left to mtools (mformat, mcopy, mdir); the image is sparse."""
import os
import re
import shutil
import struct
import subprocess
import threading

SECTOR = 512
PART_START = 8192           # 4 MiB, where SD card formatters put the first partition
CLUSTER_SECTORS = 8         # 4 KiB clusters


class MtoolsError(Exception):
    pass


def _mtools(command, *args, data=None):
    exe = shutil.which(command)
    if not exe:
        raise RuntimeError('mtools not found (Debian/Ubuntu: apt install mtools, macOS: brew install mtools)')
    env = dict(os.environ, MTOOLS_SKIP_CHECK='1')
    r = subprocess.run([exe, *args], input=data, capture_output=True, env=env)
    if r.returncode:
        raise MtoolsError(f'{command}: {r.stderr.decode(errors="replace").strip()}')
    return r.stdout


def _drive(path):
    """mtools' name for the file system on the card: the image at the offset of its FAT volume (the first partition,
    or the start of the card if it was formatted without a partition table)."""
    with open(path, 'rb') as f:
        s = f.read(SECTOR)
    vbr = s[510:512] == b'\x55\xaa' and s[0] in (0xEB, 0xE9) and struct.unpack_from('<H', s, 11)[0] == SECTOR
    start = 0 if vbr else struct.unpack_from('<I', s, 0x1C6)[0]
    return f'{path}@@{start * SECTOR}'


def make_card(path, size_mib, files):
    """Write a card image of size_mib MiB with files ({8.3 name: bytes}) in the root directory."""
    total = size_mib * 1024 * 1024 // SECTOR
    part = total - PART_START
    # the MBR's first partition entry: not bootable, no CHS addresses, type 0x0C (FAT32 with LBA), start, length
    chs = bytes([0xFE, 0xFF, 0xFF])
    entry = bytes([0x00]) + chs + bytes([0x0C]) + chs + struct.pack('<II', PART_START, part)
    mbr = bytes(446) + entry + bytes(48) + b'\x55\xaa'
    with open(path, 'wb') as f:
        f.truncate(total * SECTOR)
        f.write(mbr)
    drive = _drive(path)
    _mtools('mformat', '-i', drive, '-F', '-c', str(CLUSTER_SECTORS), '-T', str(part), '-h', '255', '-s', '63',
            '-H', str(PART_START), '-v', 'SUNRISER', '::')
    for name, data in files.items():
        put_file(path, name, data)


def put_file(path, name, data):
    """Write a file (replacing one of the same name); name is a path on the card like NEW.BEE."""
    _mtools('mcopy', '-i', _drive(path), '-o', '-', '::/' + name, data=data)


def get_file(path, name):
    """A file's content, or None if the card has no such file."""
    try:
        return _mtools('mcopy', '-n', '-i', _drive(path), '::/' + name, '-')
    except MtoolsError:
        return None


def listdir(path, directory=''):
    """Names in a directory of the card; subdirectories end with /."""
    out = _mtools('mdir', '-b', '-i', _drive(path), '::/' + directory)
    return [line[len('::/' + directory):].lstrip('/') for line in out.decode('latin-1').splitlines() if line]


def sizes(path, directory):
    """{file name: size} of the files in a directory of the card."""
    out = _mtools('mdir', '-i', _drive(path), '::/' + directory)
    found = {}
    for line in out.decode('latin-1').splitlines():
        m = re.match(r'^(\S+)\s+(\S*)\s+(\d+) \d{4}-\d\d-\d\d', line)
        if m:
            found[m[1] + ('.' + m[2] if m[2] else '')] = int(m[3])
    return found


class LogFollower:
    """Prints the lines the firmware appends to its newest day log files (v1.007: LOGS/YYYY/MM/DD.LOG and .ERR),
    from a thread of its own (mtools reads the card next to the running device)."""
    INTERVAL = 0.5              # seconds between polls
    RESCAN = 10                 # polls between looks for a newer day directory

    def __init__(self, card, out):
        self.card = card
        self.out = out
        self.day = None         # LOGS/YYYY/MM
        self.pos = {}
        self.partial = {}
        self.polls = 0
        self.lock = threading.Lock()
        self.stopping = threading.Event()

    def start(self):
        self.mark()
        threading.Thread(target=self._run, daemon=True, name='log-follower').start()

    def mark(self):
        """Note how far the log files go (before the device runs: older lines are not printed)."""
        with self.lock:
            try:
                self.day = self._newest_day()
                if self.day:
                    self.pos = {self.day + '/' + n: size for n, size in sizes(self.card, self.day).items()}
            except (MtoolsError, OSError):
                pass

    def stop(self):
        self.stopping.set()

    def _run(self):
        while not self.stopping.wait(self.INTERVAL):
            self.poll()

    def _newest_day(self):
        path = 'LOGS'
        for _ in range(2):
            dirs = sorted(n for n in listdir(self.card, path) if n.endswith('/'))
            if not dirs:
                return None
            path += '/' + dirs[-1].rstrip('/')
        return path

    def poll(self):
        with self.lock:
            try:
                self._poll()
            except (MtoolsError, OSError):
                pass    # no logs yet, or the card changes under us: try again next time

    def _poll(self):
        if self.day is None or self.polls % self.RESCAN == 0:
            self.day = self._newest_day() or self.day
        self.polls += 1
        if self.day is None:
            return
        files = sizes(self.card, self.day)
        for ext in ('LOG', 'ERR'):
            names = sorted(n for n in files if n.endswith('.' + ext))
            if not names:
                continue
            path = self.day + '/' + names[-1]
            size = files[names[-1]]
            pos = self.pos.get(path, 0)
            if size > pos:
                data = get_file(self.card, path) or b''
                text = self.partial.get(path, b'') + data[pos:size]
                *lines, rest = text.split(b'\n')
                self.partial[path] = rest
                for line in lines:
                    self.out(line.decode('latin-1').rstrip('\r'), ext == 'ERR')
            self.pos[path] = max(pos, size)
