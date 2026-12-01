"""The device's network: libslirp (user-mode networking, through ctypes) answers its DHCP request and forwards a host
port to its web server. Offline (the default) nothing the device sends leaves 10.0.2.0/24 - like a LAN whose router
has no uplink: it gets a gateway and a DNS server, but its DNS queries and connections of its own go nowhere."""
import ctypes
import ctypes.util
import itertools
import os
import select
import socket
import threading
import time
import types

GUEST = '10.0.2.15'                     # the address libslirp's DHCP server gives the device
# libslirp's SLIRP_POLL_* flags and the poll() flags they stand for
SLIRP_POLL = {1: select.POLLIN, 2: select.POLLOUT, 4: select.POLLPRI, 8: select.POLLERR, 16: select.POLLHUP}
ARP, IPV4 = b'\x08\x06', b'\x08\x00'      # ethertypes
ICMP, TCP, UDP = 1, 6, 17


class InAddr(ctypes.Structure):
    _fields_ = [('s_addr', ctypes.c_uint32)]


class In6Addr(ctypes.Structure):
    _fields_ = [('a', ctypes.c_uint32 * 4)]


class SlirpConfig(ctypes.Structure):     # libslirp's SlirpConfig, fields of version 1
    _fields_ = [('version', ctypes.c_uint32), ('restricted', ctypes.c_int), ('in_enabled', ctypes.c_bool),
                ('vnetwork', InAddr), ('vnetmask', InAddr), ('vhost', InAddr), ('in6_enabled', ctypes.c_bool),
                ('vprefix_addr6', In6Addr), ('vprefix_len', ctypes.c_uint8), ('vhost6', In6Addr),
                ('vhostname', ctypes.c_char_p), ('tftp_server_name', ctypes.c_char_p),
                ('tftp_path', ctypes.c_char_p), ('bootfile', ctypes.c_char_p), ('vdhcp_start', InAddr),
                ('vnameserver', InAddr), ('vnameserver6', In6Addr), ('vdnssearch', ctypes.c_void_p),
                ('vdomainname', ctypes.c_char_p), ('if_mtu', ctypes.c_size_t), ('if_mru', ctypes.c_size_t),
                ('disable_host_loopback', ctypes.c_bool), ('enable_emu', ctypes.c_bool)]


SEND = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)
ERROR = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_void_p)
CLOCK = ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_void_p)
TIMER_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
TIMER_NEW = ctypes.CFUNCTYPE(ctypes.c_void_p, TIMER_CB, ctypes.c_void_p, ctypes.c_void_p)
TIMER_FREE = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)
TIMER_MOD = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int64, ctypes.c_void_p)
FD = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_void_p)
NOTIFY = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
ADD_POLL = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
GET_REVENTS = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_void_p)


class SlirpCb(ctypes.Structure):
    _fields_ = [('send_packet', SEND), ('guest_error', ERROR), ('clock_get_ns', CLOCK), ('timer_new', TIMER_NEW),
                ('timer_free', TIMER_FREE), ('timer_mod', TIMER_MOD), ('register_poll_fd', FD),
                ('unregister_poll_fd', FD), ('notify', NOTIFY), ('init_completed', ctypes.c_void_p),
                ('timer_new_opaque', ctypes.c_void_p), ('register_poll_socket', ctypes.c_void_p),
                ('unregister_poll_socket', ctypes.c_void_p)]


def _load():
    names = [os.environ.get('SUNRISER_LIBSLIRP'), ctypes.util.find_library('slirp'), 'libslirp.so.0',
             'libslirp.dylib', '/opt/homebrew/lib/libslirp.dylib', '/usr/local/lib/libslirp.dylib']
    for name in filter(None, names):
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    else:
        raise RuntimeError('libslirp not found (Debian/Ubuntu: apt install libslirp0, macOS: brew install libslirp;'
                           ' or set SUNRISER_LIBSLIRP to the library)')
    lib.slirp_new.restype = ctypes.c_void_p
    lib.slirp_new.argtypes = [ctypes.POINTER(SlirpConfig), ctypes.POINTER(SlirpCb), ctypes.c_void_p]
    lib.slirp_input.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.slirp_pollfds_fill.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ADD_POLL, ctypes.c_void_p]
    lib.slirp_pollfds_poll.argtypes = [ctypes.c_void_p, ctypes.c_int, GET_REVENTS, ctypes.c_void_p]
    lib.slirp_add_hostfwd.argtypes = [ctypes.c_void_p, ctypes.c_int, InAddr, ctypes.c_int, InAddr, ctypes.c_int]
    return lib


def _addr(s):
    return InAddr(int.from_bytes(socket.inet_aton(s), 'little'))


def offline_pass(f):
    """What the device may send offline: ARP, DHCP, ICMP and the segments of connections that came in through the
    forwarded port, all within 10.0.2.0/24."""
    ethertype = f[12:14]
    if ethertype == ARP:
        return True
    if ethertype != IPV4 or len(f) < 34 or f[14] >> 4 != 4:
        return False
    ihl = (f[14] & 15) * 4                  # IPv4 header length
    dst = f[30:34]
    if ihl < 20 or not (dst == b'\xff' * 4 or dst[:3] == bytes([10, 0, 2])):
        return False
    proto, payload = f[23], f[14 + ihl:]
    if proto == ICMP:
        return True
    if proto == TCP:                        # anything but a SYN: no connections of its own
        return len(payload) >= 20 and (payload[13] & 0x12) != 0x02
    if proto == UDP:                        # to port 67: DHCP
        return len(payload) >= 8 and int.from_bytes(payload[2:4], 'big') == 67
    return False


def _flags(events, mapping):
    """Translate poll event flags through {from: to}."""
    return sum(to for flag, to in mapping.items() if events & flag)


class Network:
    def __init__(self, port, listen, online, log):
        self.lib = _load()
        self.log = log
        self.online = online
        self.deliver = None                     # set by the machine: frame -> device
        self.timers = {}
        self.timer_keys = itertools.count(1)
        self.pollfds = []                       # [fd, SLIRP_POLL events wanted, events ready]
        cfg = SlirpConfig(version=1, in_enabled=True, vnetwork=_addr('10.0.2.0'), vnetmask=_addr('255.255.255.0'),
                          vhost=_addr('10.0.2.2'), vdhcp_start=_addr(GUEST), vnameserver=_addr('10.0.2.3'),
                          vhostname=b'sunriser-emulator', disable_host_loopback=not online)
        # (the sockets need no registering: poll() asks libslirp for them each time)
        self._cb = SlirpCb(send_packet=SEND(self._send_packet), guest_error=ERROR(self._guest_error),
                           clock_get_ns=CLOCK(lambda _: time.monotonic_ns()), timer_new=TIMER_NEW(self._timer_new),
                           timer_free=TIMER_FREE(self._timer_free), timer_mod=TIMER_MOD(self._timer_mod),
                           register_poll_fd=FD(lambda fd, _: None), unregister_poll_fd=FD(lambda fd, _: None),
                           notify=NOTIFY(lambda _: None))
        self._cfg = cfg                         # the ctypes objects handed to libslirp must outlive it
        self._add_poll = ADD_POLL(self._add_poll_cb)
        self._get_revents = GET_REVENTS(self._get_revents_cb)
        self.slirp = self.lib.slirp_new(ctypes.byref(cfg), ctypes.byref(self._cb), None)
        if not self.slirp:
            raise RuntimeError('slirp_new failed')
        loopback = listen.startswith('127.')
        fwd_port = port if loopback else self._relay(listen, port)
        if self.lib.slirp_add_hostfwd(self.slirp, 0, _addr(listen if loopback else '127.0.0.1'), fwd_port,
                                      _addr(GUEST), 80) != 0:
            raise RuntimeError(f'cannot listen on {listen}:{port} (already in use?)')

    # libslirp callbacks
    def _send_packet(self, buf, n, _):
        if self.deliver:
            self.deliver(ctypes.string_at(buf, n))
        return n

    def _guest_error(self, msg, _):
        self.log(f'network: {msg.decode(errors="replace")}')

    def _timer_new(self, cb, opaque, _):
        key = next(self.timer_keys)
        self.timers[key] = types.SimpleNamespace(cb=cb, opaque=opaque, expire_ms=None)
        return key

    def _timer_free(self, key, _):
        self.timers.pop(key, None)

    def _timer_mod(self, key, expire_ms, _):
        if key in self.timers:
            self.timers[key].expire_ms = expire_ms

    def _add_poll_cb(self, fd, events, _):
        self.pollfds.append([fd, events, 0])
        return len(self.pollfds) - 1

    def _get_revents_cb(self, idx, _):
        return self.pollfds[idx][2]

    def send(self, frame):
        """A frame from the device."""
        if self.online or offline_pass(frame):
            self.lib.slirp_input(self.slirp, frame, len(frame))

    def poll(self):
        """Serve the host side: whatever the sockets of libslirp have ready now, and its timers."""
        timeout = ctypes.c_uint32(0)
        self.pollfds = []
        self.lib.slirp_pollfds_fill(self.slirp, ctypes.byref(timeout), self._add_poll, None)
        p = select.poll()
        for fd, events, _ in self.pollfds:
            p.register(fd, _flags(events, SLIRP_POLL))
        ready = dict(p.poll(0))
        to_slirp = {to: flag for flag, to in SLIRP_POLL.items()}
        for item in self.pollfds:
            item[2] = _flags(ready.get(item[0], 0), to_slirp)
        self.lib.slirp_pollfds_poll(self.slirp, 0, self._get_revents, None)
        now = time.monotonic_ns() // 1_000_000
        for key, timer in list(self.timers.items()):
            if timer.expire_ms is not None and timer.expire_ms <= now and key in self.timers:
                timer.expire_ms = None
                timer.cb(timer.opaque)

    def _relay(self, listen, port):
        """Connections on a non-loopback address are relayed through a loopback forward: libslirp shows the device
        the real peer address otherwise, and offline its answers to that peer would not leave its network."""
        ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            ls.bind((listen, port))
        except OSError as e:
            raise RuntimeError(f'cannot listen on {listen}:{port}: {e}') from e
        ls.listen(16)
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        target = probe.getsockname()[1]
        probe.close()

        def pump(src, dst):
            try:
                while data := src.recv(16384):
                    dst.sendall(data)
            except OSError:
                pass
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        def relay(client):
            try:
                forward = socket.create_connection(('127.0.0.1', target))
            except OSError:
                client.close()
                return
            threading.Thread(target=pump, args=(forward, client), daemon=True).start()
            pump(client, forward)
            client.close()
            forward.close()

        def accept():
            while True:
                client, _ = ls.accept()
                threading.Thread(target=relay, args=(client,), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        return target
