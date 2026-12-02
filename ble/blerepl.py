# REPL over ble 5.0 using the Nordic UART protocal
#
# Ctrl-C over BLE: read the notes at the top of ble_uart_peripheral.py first.
# The methods MicroPython calls on the dupterm stream (read/readinto/write/
# ioctl) and the flush timer follow its rules 1-3: they never let an exception
# out (that detaches dupterm), every branch is inside the try, every exit is a
# return, and except handlers only call the branch-free uart.lost().
#
# Output also got back-pressure: a print loop used to queue output without
# limit (BLE carries ~3 KB/s) until a MemoryError in write() detached dupterm.

import bluetooth
import io
import os
import micropython
from micropython import const
from machine import Timer, Pin, disable_irq, enable_irq, unique_id
import time


from ble.ble_uart_peripheral import BLEUART

_MP_STREAM_POLL = const(3)
_MP_STREAM_POLL_RD = const(0x0001)

# Output waiting for BLE: above SOFT, print() waits (up to 250 ms per call) for
# BLE to drain it, like a USB cable that the host reads slowly; above HARD, new
# output is dropped instead of running out of memory.
# Measured 2026-11-27: throughput is the same with SOFT = 1, 2 or 4 KB (one
# indication in flight needs only a few chunks queued), and a smaller backlog
# means output arrives closer to when it was printed (1 KB ~ 0.15 s at 15 ms
# intervals) and less is discarded on a stop. HARD is only reached when
# back-pressure can't work (print() inside a timer callback); 8 KB because the
# RP2040 has ~129 KB free with XRPLib loaded and once failed an 11 KB alloc.
_TX_SOFT_LIMIT = const(1024)
_TX_HARD_LIMIT = const(8192)

# XRPWeb reads this (via sys.modules) to know it can stop programs with
# Ctrl-C over Bluetooth instead of the XRPSTOP message (a reboot). Never put
# that message itself in this file: uploading it over BLE reboots the XRP.
# Bump this if the Ctrl-C behaviour changes in a way XRPWeb needs to know.
CTRL_C_STOP = 1

_timer = Timer(-1)

waitingForTimer = False

uart = None
stream = None

#_led = Pin("LED", Pin.OUT) //for debugging

# Batch writes into 50ms intervals.
def schedule_in(handler, delay_ms):
    def _wrap(_arg):
        handler()
    #using PERIODIC vs ONE_SHOT because sometimes ONE_SHOT didn't fire when IMU timer was going
    #We deinit() once the timer goes off. So for all means a ONE_SHOT.
    _timer.init(mode=Timer.PERIODIC, period=delay_ms, callback=_wrap)

# Simple buffering stream to support the dupterm requirements.
class BLEUARTStream(io.IOBase):
    def __init__(self, uart):
        self._uart = uart
        self._tx_buf = bytearray()
        self._uart.irq(self._indicate_handler)
        self._tx_buf_index = 0
        self.dropped = 0            # output bytes dropped (backlog over the hard limit)
        self.indicate_errors = 0
        # tunables (attributes so they can be changed from the REPL while testing)
        # Max bytes per indication, capped at MTU - 3 (BTstack silently truncates
        # longer ones). 244 = MTU 247 - 3, exactly one 251-byte link-layer packet.
        # Measured: throughput is linear in chunk size (16 indications/s at 30 ms,
        # ~31/s at 15 ms); 2-packet chunks (~450 B, MTU 515) were 2x faster at 30 ms
        # but stalled the link for good at 15 ms and once at 30 ms.
        self.chunk = 244
        self.soft = _TX_SOFT_LIMIT
        self.hard = _TX_HARD_LIMIT
        self.wait_steps = 50        # back-pressure: at most wait_steps x 5 ms per write()
        # counters
        self.max_backlog = 0
        self.bp_waits = 0           # write() calls that waited
        self.bp_timeouts = 0        # ... and gave up after wait_steps
        self.fast_writes = 0
        self._tail = b''            # last 4 bytes written, to spot the REPL prompt        # write() calls that took the stop-in-progress fast path
        self._fast_timer_cb = self._fast_cb   # bound once, so _fast_append has no branches

    def _drop_if_interrupted(self):
        # After a Ctrl-C interrupted a program, drop the output still waiting
        # for BLE (a print loop can queue many seconds' worth), so the prompt
        # comes back right away. XRPWeb hides that output after STOP anyway.
        if self._uart.drop_tx:
            self._uart.drop_tx = False
            self._tx_buf = bytearray()
            self._tx_buf_index = 0

    def _expire_stopping(self):
        # A program that catches KeyboardInterrupt and keeps printing would stay
        # on the fast path (no back-pressure) for good; give up after 2 s.
        if self._uart.stopping and time.ticks_diff(time.ticks_ms(), self._uart.stop_t) > 2000:
            self._uart.stopping = False

    def _indicate_handler(self):
        # called from the BLE IRQ (inside its try) and from the kick callback
        self._expire_stopping()
        self._drop_if_interrupted()
        if waitingForTimer:
            return
        if self._tx_buf and self._uart.can_send():
            self._flush()

    def _timer_handler(self):
        try:
            waitingForTimer = False
            _timer.deinit()
            self._expire_stopping()
            self._drop_if_interrupted()
            if self._tx_buf:
                if self._uart.can_send():
                    self._flush()
                else:
                    # INDICATE_DONE will flush; keep checking in case it never comes
                    schedule_in(self._timer_handler, 50)
            return
        except BaseException as e:
            self._uart.lost(isinstance(e, KeyboardInterrupt))
            return

    def read(self, sz=None):
        try:
            return self._uart.read(sz)
        except BaseException as e:
            self._uart.lost(isinstance(e, KeyboardInterrupt))
            return None

    def readinto(self, buf):
        try:
            avail = self._uart.read(len(buf))
            if not avail:
                return None
            n = len(avail)
            buf[0:n] = avail
            return n
        except BaseException as e:
            # Whoever is reading (input(), the REPL) is the code the Ctrl-C was
            # for, so hand it back as a 0x03 byte: dupterm turns it into a
            # KeyboardInterrupt (or a plain ^C if the interrupt char is off).
            # Branch-free: rule 2.
            w = int(isinstance(e, KeyboardInterrupt))
            buf[0] = (buf[0], 3)[w]
            self._uart.lost(False)   # still redo cut-off work, but no re-arm
            return (None, 1)[w]

    def ioctl(self, op, arg):
        try:
            if op == _MP_STREAM_POLL and self._uart.any():
                return _MP_STREAM_POLL_RD
            return 0
        except BaseException as e:
            self._uart.lost(isinstance(e, KeyboardInterrupt))
            return 0

    def _flush(self):
        # Take the next chunk and move the index BEFORE sending (no branch in
        # between), so a nested or interrupted flush can never send a chunk
        # twice or out of order.
        i = self._tx_buf_index
        # BTstack silently truncates an indication to MTU - 3 bytes
        n = min(self.chunk, self._uart.mtu - 3)
        data = self._tx_buf[i:i + n]
        self._tx_buf_index = i + n
        if self._tx_buf_index >= len(self._tx_buf):
            self._tx_buf = bytearray()
            self._tx_buf_index = 0
        try:
            self._uart.write(data)
        except Exception:
            # Lost this chunk; make sure the output keeps flowing (no
            # INDICATE_DONE will come for it).
            self.indicate_errors += 1
            schedule_in(self._timer_handler, 20)

    def write(self, buf):
        try:
            if self._uart.stopping:
                # A Ctrl-C is being delivered. Take a path with no further
                # branches: the KeyboardInterrupt is raised at the branch AFTER
                # the one where our kick ran, so with one branch here it lands in
                # the program, not in write(). (With the ~10 branches of _write a
                # print loop caught it in write() 20-80 times in a row, and on the
                # RP2040 sometimes for more than 8 s.)
                self._fast_append(buf)
                return None
            self._write(buf)
            return None
        except BaseException as e:
            self._uart.lost(isinstance(e, KeyboardInterrupt))
            return None

    def _note_tail(self, buf):
        # Branch-free. The REPL prompt ("\x04>" raw, ">>> " friendly) means the
        # program is over and MicroPython has already cleared any pending
        # interrupt, so a re-armed Ctrl-C must not hit the next command; also
        # leave the fast path. (Not "when the stream is read": input() reads too,
        # and that lost Ctrl-Cs on the RP2040.)
        self._tail = (self._tail + bytes(buf))[-4:]
        ended = self._tail.endswith(b'\x04>') | self._tail.endswith(b'>>> ')
        self._uart._rearm = bool(self._uart._rearm & (not ended))
        self._uart.stopping = bool(self._uart.stopping & (not ended))

    def _fast_append(self, buf):
        # Branch-free on purpose (see write()); keep it that way.
        u = self._uart
        self._note_tail(buf)
        d = u.drop_tx                                  # drop the backlog first, as _write does
        u.drop_tx = False
        self._tx_buf = self._tx_buf[len(self._tx_buf) * d:]
        self._tx_buf_index = self._tx_buf_index * (not d)
        room = max(0, self.hard - (len(self._tx_buf) - self._tx_buf_index))
        self._tx_buf += buf[:room]
        self.dropped += len(buf) - min(room, len(buf))
        self.fast_writes += 1
        # flush once the output goes quiet (restarted by every write)
        _timer.init(mode=Timer.PERIODIC, period=20, callback=self._fast_timer_cb)

    def _fast_cb(self, _t):
        self._timer_handler()

    def _write(self, buf):
        self._note_tail(buf)
        #if no connections, don't buffer data
        if len(uart._connections) == 0:
            return
        self._drop_if_interrupted()
        # Back-pressure (bounded: inside a scheduled callback nothing drains
        # while we wait). Skipped while a Ctrl-C is being delivered.
        n = 0
        while len(self._tx_buf) - self._tx_buf_index > self.soft and n < self.wait_steps and not self._uart.stopping:
            time.sleep_ms(5)
            n += 1
        if n:
            self.bp_waits += 1
            if n >= self.wait_steps:
                self.bp_timeouts += 1
        if len(self._tx_buf) - self._tx_buf_index > self.hard:
            self.dropped += len(buf)
            return
        if self._tx_buf_index >= 2048:
            # compact: forget the part already sent
            self._tx_buf = self._tx_buf[self._tx_buf_index:]
            self._tx_buf_index = 0

        state = disable_irq()
        try:
            empty = not self._tx_buf
            self._tx_buf += buf
        finally:
            enable_irq(state)
        if len(self._tx_buf) - self._tx_buf_index > self.max_backlog:
            self.max_backlog = len(self._tx_buf) - self._tx_buf_index

        if empty:
            waitingForTimer = True
            schedule_in(self._timer_handler, 50)

def link_info(n=20):
    """Describe the BLE link: MTU and connection interval. From the REPL:
        import ble.blerepl as m; print(m.link_info())

    MicroPython only reports the connection interval when the central changes
    it after connecting (_IRQ_CONNECTION_UPDATE), and neither the bridge nor
    (usually) a browser does, so it is also measured: n empty indications are
    sent back to back and timed. Each one is sent at a connection event and
    confirmed at the next, so one round trip is about 2 intervals.
    """
    u, s = uart, stream
    if not u._connections:
        return 'not connected'
    # let the REPL's own output (the echo of this command) go first
    t = time.ticks_ms()
    while (s._tx_buf or u.inflight) and time.ticks_diff(time.ticks_ms(), t) < 2000:
        time.sleep_ms(5)
    rtts = []
    for _ in range(n):
        t0 = time.ticks_us()
        u.write(b'')
        while u.inflight and time.ticks_diff(time.ticks_us(), t0) < 1000000:
            time.sleep_ms(1)
        if u.inflight:
            break               # no confirmation within 1 s: give up measuring
        rtts.append(time.ticks_diff(time.ticks_us(), t0) / 1000)
    if rtts:
        rtts.sort()
        med = rtts[len(rtts) // 2]
        meas = 'about %.1f ms (indication round trip median %.1f ms, min %.1f, max %.1f, n=%d)' % (
            med / 2, med, rtts[0], rtts[-1], len(rtts))
    else:
        meas = 'could not be measured (no indication confirmed)'
    if u.conn_interval_ms is None:
        rep = 'not reported (the central has not changed it since connecting)'
    else:
        rep = '%.2f ms, latency %d, supervision timeout %d ms' % (
            u.conn_interval_ms, u.conn_latency, u.conn_timeout_ms)
    return 'MTU %d\ninterval reported: %s\ninterval measured: %s\nupdates: %r' % (
        u.mtu, rep, meas, u.conn_updates)

def background_task():
    global uart, stream
    ble = bluetooth.BLE()
    x = (''.join(['{:02x}'.format(b) for b in unique_id()]))
    uart = BLEUART(ble, name="XRP-" + x[11:], rxbuf = 250)
    stream = BLEUARTStream(uart)
    os.dupterm(stream,0)

# Start the background task
background_task()
