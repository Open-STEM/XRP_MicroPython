# This implements the Nordic UART Service (NUS).
#
# Ctrl-C over BLE (full story: docs/ctrl-c-over-ble.md in XRP-BLE-Device)
# -----------------------------------------------------------------------
# MicroPython turns a received 0x03 into a KeyboardInterrupt only when it reads
# the byte through mp_os_dupterm_rx_chr(). While a program runs nothing reads
# the BLE stream, so a Ctrl-C used to wait in _rx_buffer until the program ended.
# Now a write that contains a Ctrl-C starts _kick_timer; its callback (_kick_cb)
# calls os.dupterm_notify(), which reads the bytes up to and including the
# Ctrl-C through dupterm:
#   - program running (interrupt char enabled): the 0x03 raises KeyboardInterrupt
#     in the program, exactly as a Ctrl-C over USB does;
#   - at the REPL (interrupt char disabled): the bytes go, in order, to the stdin
#     buffer and the REPL reads them as usual.
# Why a soft timer: each scheduler pass runs the C callbacks (the BLE stack,
# which calls _irq) and then ONE queued Python callback. A kick done inside _irq
# was usually caught by a queued IMU/motor/user timer callback instead of the
# program. A soft timer callback is that one Python callback, so the program is
# the next code to see the KeyboardInterrupt. (PERIODIC, stopped on first run,
# because a timer tick is dropped when the 4-entry scheduler queue is full.)
#
# RULES that keep the BLE REPL alive (breaking them killed it in testing):
# 1. An exception escaping _irq() disables the BLE IRQ handler; one escaping the
#    dupterm stream's read/readinto/write/ioctl detaches dupterm. Either one
#    kills the BLE REPL until reset. So they catch BaseException.
# 2. A pending KeyboardInterrupt is raised at the next *branch* (if/for/while/
#    and/or/conditional, the end of a try block, an except clause test) in ANY
#    Python code, and in the main program's context a scheduled callback (our
#    kick) can run at any branch. So in those functions every branch is inside
#    the try, every exit is a `return` (returns don't check), and except handlers
#    contain no branches. lost() and _kick() are branch-free for that reason.
# 3. A KeyboardInterrupt caught that way was meant for the program: lost()
#    re-arms it, and the kick callback also redoes the work that was cut short
#    (reads pending writes, pokes the output).

import bluetooth
import os
import struct
import time
from micropython import const
from machine import Timer

#Advertise info
# org.bluetooth.characteristic.gap.appearance.xml
_ADV_APPEARANCE_GENERIC_COMPUTER = const(128)
_ADV_TYPE_FLAGS = const(0x01)
_ADV_TYPE_APPEARANCE = const(0x19)
_ADV_TYPE_NAME = const(0x09)

_IRQ_CENTRAL_CONNECT = const(1)
_IRQ_CENTRAL_DISCONNECT = const(2)
_IRQ_GATTS_WRITE = const(3)
_IRQ_GATTS_INDICATE_DONE = const(20)
_IRQ_MTU_EXCHANGED = const(21)
_IRQ_CONNECTION_UPDATE = const(27)

_FLAG_READ = const(0x0002)
_FLAG_WRITE = const(0x0008)
_FLAG_NOTIFY = const(0x0010)

# A Ctrl-C further into the received data than this is treated as data (for
# example a binary file upload with kbd_intr(-1)), not as an interrupt request.
# The bytes before the Ctrl-C go to MicroPython's 512-byte stdin buffer, so this
# must stay well below 512. Measured: XRPWeb's Ctrl-C is never more than 1 byte
# in (it sends "\r\x03"); 64 leaves a wide margin on both sides.
_KICK_MAX_PREFIX = const(64)

_UART_UUID = bluetooth.UUID("6E400001-B5A3-F393-E0A9-E50E24DCCA9E")
_UART_TX = (
    bluetooth.UUID("6E400003-B5A3-F393-E0A9-E50E24DCCA9E"),
    _FLAG_NOTIFY,
)
_UART_RX = (
    bluetooth.UUID("6E400002-B5A3-F393-E0A9-E50E24DCCA9E"),
    _FLAG_WRITE,
)

# Define a new UUID for the binary data characteristic.
_UART_DATA_RX = (
    bluetooth.UUID("92ae6088-f24d-4360-b1b1-a432a8ed36ff"),
    _FLAG_WRITE,
)
# Define a new UUID for the binary data characteristic.
_UART_DATA_TX = (
    bluetooth.UUID("92ae6088-f24d-4360-b1b1-a432a8ed36fe"),
    _FLAG_NOTIFY,
)

_UART_SERVICE = (
    _UART_UUID,
    (_UART_TX, _UART_RX, _UART_DATA_RX, _UART_DATA_TX,),
)

_timer = Timer(-1)
_kick_timer = Timer(-1)

def delayedRestart(_arg):
        import machine
        machine.reset()

class BLEUART:
    def __init__(self, ble, name="mpy-uart", rxbuf=100):
        self._ble = ble
        self._ble.active(True)
        self._ble.irq(self._irq)
        ((self._tx_handle, self._rx_handle, self._data_rx_handle, self._data_tx_handle),) = self._ble.gatts_register_services((_UART_SERVICE,))
        # Increase the size of the rx buffer and enable append mode.
        self._ble.gatts_set_buffer(self._rx_handle, rxbuf, True)
        # Without this a write to the data characteristic is cut to 20 bytes.
        # 512 is the most a characteristic can hold (an XPP packet is up to 261
        # bytes, XRPWeb's file writes up to 494). Not append mode: each write is
        # read in its own IRQ.
        self._ble.gatts_set_buffer(self._data_rx_handle, 512)
        self._connections = set()
        self._rx_buffer = bytearray()
        self._handler = None
        self._payload = self._advertising_payload(name, _ADV_APPEARANCE_GENERIC_COMPUTER)
        self._data_callback = None
        # Ctrl-C delivery state (see the notes at the top of this file)
        self._kick_bytes = 0      # real bytes dupterm_notify() may take from _rx_buffer
        self._rearm = False       # hand dupterm_notify() one synthetic Ctrl-C
        self._lost = False        # a callback was cut short by a KeyboardInterrupt
        self._notifying = False   # inside os.dupterm_notify()
        self._last = -1           # last byte handed to dupterm_notify()
        self._again = False       # dupterm asked for more after a Ctrl-C (= interrupt char disabled)
        self._retries = 0
        self.kick_active = None   # last Ctrl-C raised KeyboardInterrupt (True) or went to the REPL (False)
        self.drop_tx = False      # blerepl: drop queued output (set when a Ctrl-C interrupts a program)
        self.stopping = False     # blerepl: a program is being interrupted, don't hold up print()
        self.stop_t = 0           # when stopping was last set
        self.inflight = False     # an indication is waiting for INDICATE_DONE
        self.inflight_t = 0
        self.mtu = 23             # negotiated ATT MTU (BLE minimum until _IRQ_MTU_EXCHANGED)
        # Connection parameters, from _IRQ_CONNECTION_UPDATE. MicroPython does not
        # report the ones the connection started with, only later updates, so
        # these stay None if the central never changes them. See blerepl.link_info().
        self.conn_interval_ms = None
        self.conn_latency = None
        self.conn_timeout_ms = None
        self.conn_updates = []    # last few (interval ms, latency, timeout ms, status)
        # Give up re-arming after this many retries in a row (2 ms apart). Measured
        # 2026-11-27, 276 trials on both boards: longest run 9 (RP2350), 4 (RP2040);
        # 200 is 20x that. It only exists to end a loop of non-interrupt errors.
        self.retry_cap = 200
        self.kicks = 0            # counters, for testing and tuning
        self.rearms = 0
        self.max_retry_run = 0    # longest run of retries in a row
        self.cap_hits = 0         # times retry_cap was reached (a Ctrl-C was given up)
        self.max_prefix = -1      # furthest into the buffer a Ctrl-C has been seen
        self.far_ctrlc = 0        # Ctrl-Cs seen beyond _KICK_MAX_PREFIX (treated as data)
        self._advertise()

    def irq(self, handler):
        self._handler = handler

    def _irq(self, event, data):
        try:
            self._dispatch(event, data)
            return
        except BaseException as e:
            self.lost(isinstance(e, KeyboardInterrupt))
            return

    def lost(self, was_interrupt):
        # Branch-free (rule 2): called from except handlers.
        self._rearm = bool(self._rearm | was_interrupt)
        self.rearms += 1
        self._lost = True
        self.stopping = bool(self.stopping | was_interrupt)
        self.stop_t = time.ticks_ms()
        _kick_timer.init(mode=Timer.PERIODIC, period=2, callback=self._kick_cb)

    def request_kick(self):
        _kick_timer.init(mode=Timer.PERIODIC, period=1, callback=self._kick_cb)

    def _kick_cb(self, _t):
        try:
            _kick_timer.deinit()
            if self._lost:
                # Something was cut short by a KeyboardInterrupt: pick up writes
                # whose IRQ was lost and restart the output.
                self._lost = False
                self._retries += 1
                if self._retries > self.max_retry_run:
                    self.max_retry_run = self._retries
                if self._retries > self.retry_cap:
                    self._retries = 0
                    self._rearm = False
                    self.cap_hits += 1
                    return
                self._on_rx()
                if self._handler:
                    self._handler()
            else:
                self._retries = 0
            i = self._rx_buffer.find(b'\x03')
            if 0 <= i < _KICK_MAX_PREFIX:
                self._kick_bytes = i + 1
            else:
                self._kick_bytes = 0
            if self._kick_bytes or self._rearm:
                return self._kick()
            return
        except BaseException as e:
            self.lost(isinstance(e, KeyboardInterrupt))
            return

    def _kick(self):
        # Branch-free; after dupterm_notify() returns a KeyboardInterrupt is
        # (probably) pending, so callers must return right after this.
        self.kicks += 1
        self._again = False
        self._notifying = True
        os.dupterm_notify(None)
        self._notifying = False
        self._kick_bytes = 0
        self._rearm = False
        self.kick_active = not self._again
        self.drop_tx = self.kick_active
        self.stopping = self.kick_active
        self.stop_t = time.ticks_ms()

    def _on_rx(self):
        self._rx_buffer += self._ble.gatts_read(self._rx_handle)
        if(self._rx_buffer.find(b'##XRPSTOP#' + b'#') != -1): #WARNING: This is broken up so it won't restart during an update or this file.
            self._rx_buffer = bytearray()
            # set the bit in isrunning to tell main not to re-run the program so the IDE can connect
            FILE_PATH = '/lib/ble/isrunning'
            with open(FILE_PATH, 'r+b') as file:
                file.write(b'\x01')
            # slight delay to avoid errors on the browser side.
            _timer.init(mode=Timer.PERIODIC, period=50, callback=delayedRestart)
            return
        i = self._rx_buffer.find(b'\x03')
        if i > self.max_prefix:
            self.max_prefix = i
        if i >= _KICK_MAX_PREFIX:
            self.far_ctrlc += 1
        if 0 <= i < _KICK_MAX_PREFIX:
            self.request_kick()

    def _dispatch(self, event, data):
        # Track connections so we can send notifications.
        if event == _IRQ_CENTRAL_CONNECT:
            conn_handle, _, _ = data
            self._connections.add(conn_handle)
            self.inflight = False
            self.mtu = 23
            self.conn_interval_ms = None
            self.conn_latency = None
            self.conn_timeout_ms = None
            self.conn_updates = []
        elif event == _IRQ_CENTRAL_DISCONNECT:
            conn_handle, _, _ = data
            if conn_handle in self._connections:
                self._connections.remove(conn_handle)
            # Start advertising again to allow a new connection.
            self._advertise()
        elif event == _IRQ_GATTS_WRITE:
            conn_handle, value_handle = data
            if conn_handle in self._connections and value_handle == self._rx_handle:
                self._on_rx()
            elif conn_handle in self._connections and value_handle == self._data_rx_handle:
                new_data = self._ble.gatts_read(self._data_rx_handle)
                if self._data_callback:
                    self._data_callback(new_data)
                    #schedule(self._data_callback, new_data)
        elif event == _IRQ_MTU_EXCHANGED:
            self.mtu = data[1]
        elif event == _IRQ_CONNECTION_UPDATE:
            # interval in 1.25 ms units, supervision timeout in 10 ms units
            _, interval, latency, timeout, status = data
            u = (interval * 1.25, latency, timeout * 10, status)
            self.conn_updates = (self.conn_updates + [u])[-4:]
            if status == 0:
                self.conn_interval_ms, self.conn_latency, self.conn_timeout_ms = u[0], latency, u[2]
        elif event == _IRQ_GATTS_INDICATE_DONE:
            self.inflight = False
            if self._handler:
                self._handler()
        #else:
            #print("IRQ Event Code: " + str(event))

    def any(self):
        return len(self._rx_buffer)

    def read(self, sz=None):
        if self._notifying:
            # dupterm_notify() reads one byte per call
            if self._kick_bytes > 0:
                self._kick_bytes -= 1
                result = self._rx_buffer[0:1]
                self._rx_buffer = self._rx_buffer[1:]
                self._last = result[0]
                return result
            if self._rearm:
                self._rearm = False
                self._last = 3
                return b'\x03'
            if self._last == 3:
                self._again = True
            return None
        if not sz:
            sz = len(self._rx_buffer)
        result = self._rx_buffer[0:sz]
        self._rx_buffer = self._rx_buffer[sz:]
        return result

    def write(self, data):
        #print("write:" + data)
        # One indication at a time (blerepl checks can_send()): if one is still in
        # flight, btstack queues the next, but a later one can be sent straight
        # away, ahead of the queued one - output arrives out of order.
        self.inflight = True
        self.inflight_t = time.ticks_ms()
        for conn_handle in self._connections:
            self._ble.gatts_indicate(conn_handle, self._tx_handle, data)

    def can_send(self):
        # (1 s: give up waiting for an INDICATE_DONE that never came)
        return not self.inflight or time.ticks_diff(time.ticks_ms(), self.inflight_t) > 1000

    def write_data(self, data):
        #print("write_data:" + data)
        for conn_handle in self._connections:
            self._ble.gatts_notify(conn_handle, self._data_tx_handle, data)

    def set_data_callback(self, callback):
        self._data_callback = callback

    def clear_data_callback(self):
        self._data_callback = None

    def close(self):
        for conn_handle in self._connections:
            self._ble.gap_disconnect(conn_handle)
        self._connections.clear()

    def _advertise(self, interval_us=500000):
        self._ble.gap_advertise(interval_us, adv_data=self._payload)

    # Generate a payload to be passed to gap_advertise(adv_data=...).
    def _advertising_payload(self, name, appearance):
        payload = bytearray()

        def _append(adv_type, value):
            nonlocal payload
            payload += struct.pack("BB", len(value) + 1, adv_type) + value

        _append(
            _ADV_TYPE_FLAGS,
            struct.pack("B", 0x02 + 0x04),
        )
        _append(_ADV_TYPE_NAME, name)
        _append(_ADV_TYPE_APPEARANCE, struct.pack("<h", appearance))

        return payload
