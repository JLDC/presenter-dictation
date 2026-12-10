#!/usr/bin/python3
"""Use a Logitech Spotlight presenter as a push-to-talk button for Hex dictation.

Slides mode (the default): the presenter works as usual.
Dictation mode: hold Next to talk, tap Next to send (press Enter), triple-tap
Next for hands-free (tap Next again to stop), or tap Back to cancel. Hold Back
to switch modes.

  presenter-dictation run     the service (systemd user unit presenter-dictation)
  presenter-dictation toggle  switch modes from a keyboard shortcut or terminal
  presenter-dictation check   show what the presenter reports, for diagnosis

The presenter reports a short press as an arrow key on its keyboard interface
and a long press as a HID++ control that sends nothing unless software claims
it. The service claims Next-hold and Back-hold (HID++ 2.0 feature 0x1b04) for
real press and release events, and grabs the arrow keys only in dictation mode.
Enter comes from a virtual keyboard (uinput) once Hex has finished pasting.
"""
import fcntl
import glob
import json
import os
import queue
import select
import signal
import struct
import subprocess
import sys
import threading
import time

VENDOR, PRODUCT = 0x046D, 0xC53E    # Logitech Spotlight USB receiver
DEV = 0x01                          # the presenter's slot on the receiver
SW = 0x0A                           # our HID++ software id; 0 marks device events
REPROG = 0x1B04                     # HID++ 2.0 feature: reprogrammable controls v4
NEXT_HOLD, BACK_HOLD = 0x00DA, 0x00DC
DIVERT, UNDIVERT = 0x33, 0x22       # divert + raw XY, each with its "valid" bit
KEY_LEFT, KEY_RIGHT, KEY_ENTER = 105, 106, 28
EV_SYN, EV_KEY = 0, 1
EVIOCGRAB = 0x40044590
UI_SET_EVBIT, UI_SET_KEYBIT = 0x40045564, 0x40045565
UI_DEV_SETUP, UI_DEV_CREATE = 0x405C5503, 0x5501
TAP_GAP = 0.6           # most seconds between taps of one multi-tap
HANDS_FREE_TAPS = 3
TAP_GUARD = 1.0         # Next taps this soon after hands-free starts are ignored
SEND_WAIT = 10          # longest wait (s) for Hex to finish pasting before Enter
HEX_BUSY = {'recording', 'transcribing', 'processing', 'pasting', 'starting', 'stopping',
            'finishing'}
RECLAIM_AFTER = 300     # re-send the claim on activity if older than this (s)
SERVICE = 'presenter-dictation.service'
CONTROL_NAMES = {0xD9: 'Next', 0xDA: 'Next hold', 0xDB: 'Back', 0xDC: 'Back hold'}


def log(msg):
    print(msg, flush=True)


class HidppError(Exception):
    pass


class Hidpp:
    """HID++ requests to the presenter through its receiver's hidraw node."""

    def __init__(self, fd):
        self.fd = fd
        self.events = []    # unsolicited reports read while awaiting a reply

    def request(self, feature, function, params=b'', short=False, timeout=1.0):
        head = bytes([0x10 if short else 0x11, DEV, feature, function << 4 | SW])
        os.write(self.fd, (head + bytes(params)).ljust(7 if short else 20, b'\0'))
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            if not select.select([self.fd], [], [], left)[0]:
                break
            r = read_report(self.fd)
            if len(r) >= 7 and r[1] == DEV:
                if r[2] == feature and r[3] == head[3]:
                    return r[4:]
                # HID++ 1.0 (0x8f) and 2.0 (0xff) errors echo the request's
                # feature and function bytes, then give the error code.
                if r[2] in (0x8F, 0xFF) and r[3] == feature and r[4] == head[3]:
                    raise HidppError(f'error {r[5]:#04x}')
            self.events.append(r)
        raise HidppError('no reply')

    def enable_link_notifications(self):
        """Ask the receiver to report the presenter connecting (HID++ 1.0 register 0x00)."""
        os.write(self.fd, bytes([0x10, 0xFF, 0x80, 0x00, 0x00, 0x01, 0x00]))

    def claim_holds(self):
        """Divert Next-hold and Back-hold to us; returns the feature index."""
        fi = self.request(0x00, 0, struct.pack('>H', REPROG))[0]
        if not fi:
            raise HidppError('presenter has no HID++ feature 0x1b04')
        for cid in (NEXT_HOLD, BACK_HOLD):
            self.request(fi, 3, struct.pack('>HB', cid, DIVERT))
        return fi

    def release_holds(self, fi):
        for cid in (NEXT_HOLD, BACK_HOLD):
            self.request(fi, 3, struct.pack('>HB', cid, UNDIVERT), timeout=0.3)


def read_report(fd):
    r = os.read(fd, 64)
    if not r:
        raise OSError('device closed')
    return r


def parse_report(r, fi):
    """('held', {cids}) for a diverted-buttons event; ('link', up) for a link change."""
    if fi and len(r) >= 12 and r[0] == 0x11 and r[1] == DEV and r[2] == fi and r[3] == 0x00:
        return 'held', {c for c in struct.unpack_from('>4H', r, 4) if c}
    if len(r) >= 7 and r[0] == 0x10 and r[1] == DEV and r[2] == 0x41:
        return 'link', not r[4] & 0x40
    return None, None


class Controller:
    """Turns presenter gestures into Hex commands. I/O is injected, for tests."""

    def __init__(self, hex_cmd, notify, clock=time.monotonic):
        self.hex, self.notify, self.clock = hex_cmd, notify, clock
        self.on_mode = lambda dictation: None
        self.dictation = False
        self.recording = None       # None, 'hold' or 'free' (hands-free)
        self.held = set()
        self.taps, self.last_tap, self.free_since = 0, -1e9, -1e9

    def set_mode(self, dictation):
        if dictation == self.dictation:
            return
        if self.recording:
            self.hex('stop')
            self.recording = None
        self.dictation, self.taps = dictation, 0
        self.on_mode(dictation)
        self.notify(dictation)
        log(f'mode: {"dictation" if dictation else "slides"}')

    def holds(self, held):
        self.tick()
        pressed, released = held - self.held, self.held - held
        self.held = held
        if BACK_HOLD in pressed:
            self.set_mode(not self.dictation)
        if not self.dictation:
            return
        if NEXT_HOLD in pressed:
            if self.recording == 'free':        # a hold also ends hands-free
                self.hex('stop')
                self.recording = None
            elif self.recording is None:
                self.hex('start')
                self.recording = 'hold'
        if NEXT_HOLD in released and self.recording == 'hold':
            self.hex('stop')
            self.recording = None

    def tap(self, code):
        self.tick()
        now = self.clock()
        if code == KEY_LEFT:
            if self.recording:
                self.hex('cancel')
                self.recording = None
            self.taps = 0
        elif code == KEY_RIGHT:
            if self.recording == 'free':
                if now - self.free_since > TAP_GUARD:
                    self.hex('stop')
                    self.recording = None
                return
            self.taps += 1
            self.last_tap = now
            if self.taps >= HANDS_FREE_TAPS and self.recording is None:
                self.hex('start')
                self.recording, self.free_since, self.taps = 'free', now, 0

    def deadline(self):
        """When the pending taps resolve (monotonic time), or None."""
        return self.last_tap + TAP_GAP if self.taps else None

    def tick(self):
        """Resolve taps once no other tap followed: a lone tap sends, two do nothing."""
        if self.taps and self.clock() - self.last_tap > TAP_GAP:
            if self.taps == 1 and self.dictation and self.recording is None:
                self.hex('send')
            self.taps = 0


def find_hidraw():
    """The receiver's hidraw node that carries HID++ long reports (report id 0x11)."""
    for d in sorted(glob.glob('/sys/class/hidraw/hidraw*')):
        try:
            uevent = open(d + '/device/uevent').read()
            desc = open(d + '/device/report_descriptor', 'rb').read()
        except OSError:
            continue
        if f'HID_ID=0003:{VENDOR:08X}:{PRODUCT:08X}' in uevent and b'\x85\x11' in desc:
            return '/dev/' + os.path.basename(d)
    return None


def find_keyboard():
    """The receiver's keyboard event node, where short presses arrive as arrow keys."""
    for d in sorted(glob.glob('/sys/class/input/event*')):
        try:
            name = open(d + '/device/name').read().strip()
            ids = (int(open(d + '/device/id/vendor').read(), 16),
                   int(open(d + '/device/id/product').read(), 16))
        except (OSError, ValueError):
            continue
        if ids == (VENDOR, PRODUCT) and name == 'Logitech USB Receiver':
            return '/dev/input/' + os.path.basename(d)
    return None


def grab(fd, on):
    fcntl.ioctl(fd, EVIOCGRAB, 1 if on else 0)


def notify(dictation):
    if dictation:
        title = 'Presenter: dictation'
        body = ('Hold Next to talk. Tap Next to send. Triple-tap Next for hands-free '
                '(tap again to stop). Tap Back to cancel. Hold Back for slides.')
    else:
        title, body = 'Presenter: slides', 'Next and Back change slides. Hold Back for dictation.'
    try:
        subprocess.Popen(['notify-send', '--app-name=Presenter', '--transient',
                          '--icon=audio-input-microphone', title, body])
    except OSError as e:
        log(f'notify-send: {e}')


class VirtualKeyboard:
    """A uinput keyboard for pressing Enter; GNOME treats it as a real keyboard."""

    def __init__(self, fd):
        self.fd = fd

    @classmethod
    def create(cls, path='/dev/uinput'):
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        for code in range(1, 32):           # Esc..S: enough for udev to call it a keyboard
            fcntl.ioctl(fd, UI_SET_KEYBIT, code)
        name = b'presenter-dictation keyboard'
        fcntl.ioctl(fd, UI_DEV_SETUP, struct.pack('4H80sI', 0x06, 0, 0, 1, name, 0))
        fcntl.ioctl(fd, UI_DEV_CREATE)
        return cls(fd)

    def press_enter(self):
        for value in (1, 0):
            os.write(self.fd, struct.pack('llHHi', 0, 0, EV_KEY, KEY_ENTER, value)
                     + struct.pack('llHHi', 0, 0, EV_SYN, 0, 0))


def hex_busy(status_json):
    """Whether a `hex status --json` reply shows a dictation still in progress."""
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if (key in ('state', 'phase', 'status') and isinstance(value, str)
                        and value.lower() in HEX_BUSY):
                    return True
                if walk(value):
                    return True
        elif isinstance(node, list):
            return any(walk(v) for v in node)
        return False
    try:
        return walk(json.loads(status_json))
    except ValueError:
        return False


def hex_status():
    try:
        return subprocess.run(['hex', 'status', '--json'], capture_output=True,
                              text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ''


def send(keyboard, status=hex_status, sleep=time.sleep):
    """Press Enter once Hex has finished transcribing and pasting."""
    if keyboard is None:
        log('cannot send: no virtual keyboard (see the start-up log)')
        return
    end = time.monotonic() + SEND_WAIT
    reply = status()
    if not send.logged:                     # the reply's shape, for diagnosis
        log(f'hex status --json: {" ".join(reply.split())[:2000]}')
        send.logged = True
    while hex_busy(reply) and time.monotonic() < end:
        sleep(0.1)
        reply = status()
    sleep(0.15)                             # let the paste land
    keyboard.press_enter()
    log('sent: pressed Enter')


send.logged = False


def hex_worker(jobs, keyboard):
    """Run Hex commands one at a time, so a stop never overtakes its start
    and Enter never overtakes the stop before it."""
    while True:
        action = jobs.get()
        try:
            if action == 'send':
                send(keyboard)
                continue
            r = subprocess.run(['hex', 'dictation', action],
                               capture_output=True, text=True, timeout=30)
            out = (r.stdout + r.stderr).strip()
            log(f'hex dictation {action}: exit {r.returncode}' + (f': {out}' if out else ''))
        except (OSError, subprocess.TimeoutExpired) as e:
            log(f'hex dictation {action}: {e}')
        finally:
            jobs.task_done()


def wait_idle(jobs, timeout):
    """Let queued Hex commands finish, e.g. a stop sent while shutting down."""
    end = time.monotonic() + timeout
    while jobs.unfinished_tasks and time.monotonic() < end:
        time.sleep(0.05)


class Session:
    """One connection to the receiver: claims the holds and feeds the controller."""

    def __init__(self, ctl, hid_fd, kbd_fd, wake_fd, toggles, grab=grab):
        self.ctl, self.kbd_fd, self.wake_fd, self.toggles = ctl, kbd_fd, wake_fd, toggles
        self.hid = Hidpp(hid_fd)
        self.fi = None
        self.claimed_at = None      # when the holds were last claimed
        self.due, self.tries = time.monotonic(), 0   # next claim attempt
        ctl.on_mode = lambda dictation: grab(kbd_fd, dictation)
        if ctl.dictation:
            grab(kbd_fd, True)

    def claim_soon(self):
        self.due, self.tries = time.monotonic(), 0

    def try_claim(self):
        try:
            self.fi = self.hid.claim_holds()
            self.claimed_at, self.due = time.monotonic(), None
            log('presenter ready: Next-hold and Back-hold claimed')
        except HidppError as e:
            self.tries += 1
            self.due = time.monotonic() + 2 if self.tries < 5 else None
            if self.due is None:
                log(f'presenter not answering ({e}); waiting for it to wake')

    def on_report(self, r):
        kind, value = parse_report(r, self.fi)
        if kind == 'held':
            self.ctl.holds(value)
        elif kind == 'link':
            log(f'presenter link {"up" if value else "down"}')
            if value:
                self.claim_soon()

    def on_keys(self, data):
        for _, _, typ, code, value in struct.iter_unpack('llHHi', data):
            if typ != 1 or value != 1:      # key presses only
                continue
            if self.claimed_at is None or time.monotonic() - self.claimed_at > RECLAIM_AFTER:
                self.claim_soon()           # it is awake; make sure the claim holds
            if self.ctl.dictation:
                self.ctl.tap(code)

    def serve(self):
        self.hid.enable_link_notifications()
        while True:
            if self.due is not None and time.monotonic() >= self.due:
                self.try_claim()
            self.ctl.tick()
            events, self.hid.events = self.hid.events, []
            for r in events:
                self.on_report(r)
            wakes = [t for t in (self.due, self.ctl.deadline()) if t is not None]
            timeout = max(0.0, min(wakes) - time.monotonic()) + 0.01 if wakes else None
            fds = [self.hid.fd, self.kbd_fd, self.wake_fd]
            ready = select.select(fds, [], [], timeout)[0]
            if self.wake_fd in ready:
                os.read(self.wake_fd, 512)
            while self.toggles:
                self.toggles.pop()
                self.ctl.set_mode(not self.ctl.dictation)
            if self.hid.fd in ready:
                self.on_report(read_report(self.hid.fd))
            if self.kbd_fd in ready:
                data = os.read(self.kbd_fd, 24 * 64)
                if not data:
                    raise OSError('keyboard closed')
                self.on_keys(data)

    def close(self):
        if self.fi:
            try:
                self.hid.release_holds(self.fi)
            except (OSError, HidppError):
                pass


def run():
    try:
        keyboard = VirtualKeyboard.create()
    except OSError as e:
        keyboard = None
        log(f'no virtual keyboard, so tapping Next cannot send: {e}')
    jobs = queue.Queue()
    threading.Thread(target=hex_worker, args=(jobs, keyboard), daemon=True).start()
    ctl = Controller(jobs.put, notify)
    toggles = []
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    signal.set_wakeup_fd(wake_w)
    signal.signal(signal.SIGUSR1, lambda *_: toggles.append(1))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log('started in slides mode; hold Back to switch to dictation')
    try:
        serve_forever(ctl, jobs, wake_r, toggles)
    finally:
        wait_idle(jobs, 10)


def serve_forever(ctl, jobs, wake_r, toggles):
    waiting = False
    while True:
        hid_path, kbd_path = find_hidraw(), find_keyboard()
        if not (hid_path and kbd_path):
            if not waiting:
                log('presenter receiver not found; waiting for it')
                waiting = True
            time.sleep(3)
            continue
        waiting = False
        session = hid_fd = kbd_fd = None
        try:
            hid_fd = os.open(hid_path, os.O_RDWR)
            kbd_fd = os.open(kbd_path, os.O_RDONLY)
            log(f'listening on {hid_path} and {kbd_path}')
            session = Session(ctl, hid_fd, kbd_fd, wake_r, toggles)
            session.serve()
        except OSError as e:
            log(f'receiver unavailable: {e}')
        finally:
            if session:
                session.close()
            for fd in (hid_fd, kbd_fd):
                if fd is not None:
                    os.close(fd)
            if ctl.recording:
                jobs.put('stop')
                ctl.recording = None
        time.sleep(3)


def check():
    hid_path, kbd_path = find_hidraw(), find_keyboard()
    print(f'receiver HID++ node: {hid_path or "not found"}')
    print(f'receiver keyboard:   {kbd_path or "not found"}')
    if not hid_path:
        return 1
    try:
        hid = Hidpp(os.open(hid_path, os.O_RDWR))
    except OSError as e:
        print(f'cannot open receiver: {e}')
        return 1
    try:
        major, minor = hid.request(0x00, 1, b'\0\0\x5a', short=True)[:2]
        print(f'presenter protocol:  HID++ {major}.{minor}')
        fi = hid.request(0x00, 0, struct.pack('>H', REPROG))[0]
        if not fi:
            print('presenter does not support HID++ feature 0x1b04, so holds cannot be claimed')
            return 1
        count = hid.request(fi, 0)[0]
        print(f'controls (feature 0x1b04 at index {fi}):')
        for i in range(count):
            cid, task, flags = struct.unpack_from('>HHB', hid.request(fi, 1, bytes([i])))
            kind = 'divertable' if flags & 0x20 else 'fixed'
            print(f'  {cid:#06x}  task {task:#06x}  {kind:<10}  {CONTROL_NAMES.get(cid, "")}')
    except HidppError as e:
        print(f'presenter did not respond ({e}). Press a button to wake it, then run this again.')
        return 1
    return 0


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'run':
        run()
    elif cmd == 'toggle':
        sys.exit(subprocess.call(['systemctl', '--user', 'kill', '--kill-whom=main',
                                  '--signal=USR1', SERVICE]))
    elif cmd == 'check':
        sys.exit(check())
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main()
