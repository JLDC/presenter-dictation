"""Tests for presenter-dictation, against a simulated presenter (no hardware needed)."""
import importlib.machinery
import importlib.util
import os
import socket
import struct
import threading
import time
import unittest
from pathlib import Path

_path = str(Path(__file__).with_name('presenter-dictation'))
_loader = importlib.machinery.SourceFileLoader('pd', _path)
_spec = importlib.util.spec_from_loader('pd', _loader)
pd = importlib.util.module_from_spec(_spec)
_loader.exec_module(pd)
pd.log = lambda msg: None

FI = 7  # feature index the fake presenter gives 0x1b04


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def make_controller():
    cmds, notes, modes, clock = [], [], [], Clock()
    ctl = pd.Controller(cmds.append, notes.append, clock)
    ctl.on_mode = modes.append
    return ctl, cmds, notes, modes, clock


class ControllerTest(unittest.TestCase):
    def test_slides_mode_ignores_next_and_back_hold_switches(self):
        ctl, cmds, notes, modes, _ = make_controller()
        ctl.holds({pd.NEXT_HOLD})
        ctl.holds(set())
        self.assertEqual(cmds, [])
        ctl.holds({pd.BACK_HOLD})
        ctl.holds(set())
        self.assertTrue(ctl.dictation)
        self.assertEqual((notes, modes), ([True], [True]))
        ctl.holds({pd.BACK_HOLD})
        self.assertFalse(ctl.dictation)
        self.assertEqual(modes, [True, False])

    def test_hold_next_talks_until_release(self):
        ctl, cmds, *_ = make_controller()
        ctl.set_mode(True)
        ctl.holds({pd.NEXT_HOLD})
        self.assertEqual(cmds, ['start'])
        ctl.holds(set())
        self.assertEqual(cmds, ['start', 'stop'])
        self.assertIsNone(ctl.recording)

    def test_triple_tap_starts_hands_free_and_a_later_tap_stops(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        for _ in range(3):
            ctl.tap(pd.KEY_RIGHT)
            clock.t += 0.25
        self.assertEqual(cmds, ['start'])
        ctl.tap(pd.KEY_RIGHT)               # a 4th/5th tap right after is ignored
        ctl.tap(pd.KEY_RIGHT)
        self.assertEqual(cmds, ['start'])
        clock.t += 5
        ctl.tap(pd.KEY_RIGHT)
        self.assertEqual(cmds, ['start', 'stop'])

    def test_slow_taps_each_send_and_never_start(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        for _ in range(3):
            ctl.tap(pd.KEY_RIGHT)
            clock.t += 0.8                  # longer than TAP_GAP
        ctl.tick()
        self.assertEqual(cmds, ['send', 'send', 'send'])

    def test_single_tap_sends_once_the_gap_passes(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        ctl.tap(pd.KEY_RIGHT)
        self.assertEqual(ctl.deadline(), clock.t + pd.TAP_GAP)
        clock.t += 0.3
        ctl.tick()
        self.assertEqual(cmds, [])          # could still become a triple-tap
        clock.t += 0.5
        ctl.tick()
        self.assertEqual(cmds, ['send'])
        self.assertIsNone(ctl.deadline())

    def test_double_tap_does_nothing(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        ctl.tap(pd.KEY_RIGHT)
        clock.t += 0.2
        ctl.tap(pd.KEY_RIGHT)
        clock.t += 1
        ctl.tick()
        self.assertEqual(cmds, [])

    def test_tap_then_hold_talks_without_sending(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        ctl.tap(pd.KEY_RIGHT)
        clock.t += 0.3
        ctl.holds({pd.NEXT_HOLD})
        clock.t += 2
        ctl.tick()
        ctl.holds(set())
        self.assertEqual(cmds, ['start', 'stop'])

    def test_tap_after_hands_free_stop_sends(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        for _ in range(3):
            ctl.tap(pd.KEY_RIGHT)
        clock.t += 5
        ctl.tap(pd.KEY_RIGHT)               # stops hands-free
        clock.t += 2
        ctl.tap(pd.KEY_RIGHT)               # then send
        clock.t += 1
        ctl.tick()
        self.assertEqual(cmds, ['start', 'stop', 'send'])

    def test_switching_mode_drops_a_pending_send(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        ctl.tap(pd.KEY_RIGHT)
        ctl.holds({pd.BACK_HOLD})
        clock.t += 1
        ctl.tick()
        self.assertEqual(cmds, [])

    def test_hold_during_hands_free_stops_it(self):
        ctl, cmds, _, _, clock = make_controller()
        ctl.set_mode(True)
        for _ in range(3):
            ctl.tap(pd.KEY_RIGHT)
        clock.t += 3
        ctl.holds({pd.NEXT_HOLD})
        ctl.holds(set())
        self.assertEqual(cmds, ['start', 'stop'])

    def test_back_tap_cancels_and_back_hold_stops_on_the_way_out(self):
        ctl, cmds, *_ = make_controller()
        ctl.set_mode(True)
        ctl.tap(pd.KEY_LEFT)                # nothing recording: nothing to cancel
        ctl.holds({pd.NEXT_HOLD})
        ctl.tap(pd.KEY_LEFT)
        self.assertEqual(cmds, ['start', 'cancel'])
        ctl.holds(set())                    # release after cancel sends nothing
        self.assertEqual(cmds, ['start', 'cancel'])
        for _ in range(3):
            ctl.tap(pd.KEY_RIGHT)
        ctl.holds({pd.BACK_HOLD})           # switch to slides mid hands-free
        self.assertEqual(cmds, ['start', 'cancel', 'start', 'stop'])
        self.assertFalse(ctl.dictation)


class SendTest(unittest.TestCase):
    def test_hex_busy(self):
        busy = '{"version":4,"status":"ok","recording":{"state":"transcribing"}}'
        nested = '{"status":"ok","data":{"dictations":[{"phase":"Pasting"}]}}'
        idle = '{"version":4,"status":"ok","recording":{"state":"idle"}}'
        error = '{"version":4,"status":"error","code":"not-running"}'
        self.assertTrue(pd.hex_busy(busy))
        self.assertTrue(pd.hex_busy(nested))
        self.assertFalse(pd.hex_busy(idle))
        self.assertFalse(pd.hex_busy(error))
        self.assertFalse(pd.hex_busy(''))
        self.assertFalse(pd.hex_busy('not json'))

    def test_send_waits_for_hex_then_presses_enter_once(self):
        replies = iter(['{"recording":{"state":"recording"}}',
                        '{"recording":{"state":"transcribing"}}',
                        '{"recording":{"state":"idle"}}'])
        presses = []

        class Keyboard:
            def press_enter(self):
                presses.append(1)

        sleeps = []
        pd.send(Keyboard(), status=lambda: next(replies), sleep=sleeps.append)
        self.assertEqual(presses, [1])
        self.assertEqual(sleeps, [0.1, 0.1, 0.15])

    def test_send_without_keyboard_does_nothing(self):
        pd.send(None, status=lambda: self.fail('should not ask Hex'))

    def test_virtual_keyboard_writes_enter_down_and_up(self):
        r, w = os.pipe()
        pd.VirtualKeyboard(w).press_enter()
        events = list(struct.iter_unpack('llHHi', os.read(r, 4096)))
        self.assertEqual([e[2:] for e in events],
                         [(1, 28, 1), (0, 0, 0), (1, 28, 0), (0, 0, 0)])
        os.close(r)
        os.close(w)


class ParseTest(unittest.TestCase):
    def test_diverted_buttons_event(self):
        r = bytes([0x11, 1, FI, 0x00, 0x00, 0xDA, 0, 0, 0, 0, 0, 0]).ljust(20, b'\0')
        self.assertEqual(pd.parse_report(r, FI), ('held', {0xDA}))
        released = bytes([0x11, 1, FI, 0x00]).ljust(20, b'\0')
        self.assertEqual(pd.parse_report(released, FI), ('held', set()))

    def test_raw_xy_and_replies_are_ignored(self):
        xy = bytes([0x11, 1, FI, 0x10, 0, 5, 0, 3]).ljust(20, b'\0')
        reply = bytes([0x11, 1, FI, 0x3A, 0x00, 0xDA, 0x33]).ljust(20, b'\0')
        self.assertEqual(pd.parse_report(xy, FI), (None, None))
        self.assertEqual(pd.parse_report(reply, FI), (None, None))

    def test_link_notification(self):
        up = bytes([0x10, 1, 0x41, 0x04, 0x01, 0x3E, 0xC5])
        down = bytes([0x10, 1, 0x41, 0x04, 0x41, 0x3E, 0xC5])
        self.assertEqual(pd.parse_report(up, None), ('link', True))
        self.assertEqual(pd.parse_report(down, None), ('link', False))


class FakePresenter(threading.Thread):
    """Answers HID++ on one end of a SOCK_SEQPACKET pair, like the receiver's hidraw."""

    def __init__(self, asleep=False):
        super().__init__(daemon=True)
        self.host, self.dev = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.asleep = asleep
        self.diverted = {}
        self.requests = []
        self.start()

    def send(self, report):
        self.dev.send(bytes(report).ljust(20 if report[0] == 0x11 else 7, b'\0'))

    def close(self):
        try:
            self.dev.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.join(2)
        self.dev.close()
        self.host.close()

    def run(self):
        while True:
            try:
                r = self.dev.recv(64)
            except OSError:
                return
            if not r:
                return
            self.requests.append(r)
            if r[1] == 0xFF:                            # receiver register write
                self.send([0x10, 0xFF, 0x80, 0, 0, 0, 0])
                continue
            feature, fn = r[2], r[3] >> 4
            if self.asleep:
                self.send([0x10, 1, 0x8F, feature, r[3], 0x09, 0])
            elif feature == 0 and fn == 0:              # root: getFeature
                fi = FI if r[4:6] == b'\x1b\x04' else 0
                self.send([0x11, 1, 0, r[3], fi, 0, 0])
            elif feature == 0 and fn == 1:              # root: ping
                self.send([0x11, 1, 0, r[3], 4, 2, r[6]])
            elif feature == FI and fn == 0:             # getCount
                self.send([0x11, 1, FI, r[3], 2])
            elif feature == FI and fn == 1:             # getCidInfo
                cid = [0xDA, 0xDC][r[4]]
                self.send([0x11, 1, FI, r[3], 0, cid, 0, 0, 0x30])
            elif feature == FI and fn == 3:             # setCidReporting
                cid = r[4] << 8 | r[5]
                self.diverted[cid] = r[6]
                self.send(r[:7])
            else:                                       # HID++ 2.0 error: invalid function
                self.send([0x11, 1, 0xFF, feature, r[3], 0x07])


class HidppTest(unittest.TestCase):
    def test_claim_diverts_both_holds(self):
        dev = FakePresenter()
        self.addCleanup(dev.close)
        hid = pd.Hidpp(dev.host.fileno())
        self.assertEqual(hid.claim_holds(), FI)
        self.assertEqual(dev.diverted, {0xDA: pd.DIVERT, 0xDC: pd.DIVERT})
        hid.release_holds(FI)
        self.assertEqual(dev.diverted, {0xDA: pd.UNDIVERT, 0xDC: pd.UNDIVERT})

    def test_asleep_raises(self):
        dev = FakePresenter(asleep=True)
        self.addCleanup(dev.close)
        hid = pd.Hidpp(dev.host.fileno())
        with self.assertRaisesRegex(pd.HidppError, '0x09'):
            hid.claim_holds()

    def test_hidpp2_error(self):
        dev = FakePresenter()
        self.addCleanup(dev.close)
        hid = pd.Hidpp(dev.host.fileno())
        with self.assertRaisesRegex(pd.HidppError, '0x07'):
            hid.request(FI, 9)

    def test_events_during_a_request_are_kept(self):
        dev = FakePresenter()
        self.addCleanup(dev.close)
        event = [0x11, 1, FI, 0x00, 0x00, 0xDA]
        dev.send(event)                     # arrives before the reply
        hid = pd.Hidpp(dev.host.fileno())
        hid.request(0, 0, b'\x1b\x04')
        self.assertEqual(hid.events, [bytes(event).ljust(20, b'\0')])

    def test_no_reply_times_out(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with a, b:
            hid = pd.Hidpp(a.fileno())
            with self.assertRaisesRegex(pd.HidppError, 'no reply'):
                hid.request(0, 0, b'\x1b\x04', timeout=0.1)


def key_event(code, value):
    return struct.pack('llHHi', 0, 0, 1, code, value) + struct.pack('llHHi', 0, 0, 0, 0, 0)


class SessionTest(unittest.TestCase):
    """The whole loop: fake receiver + fake keyboard -> Hex commands and grabs."""

    def setUp(self):
        self.dev = FakePresenter()
        self.kbd_r, self.kbd_w = os.pipe()
        self.wake_r, self.wake_w = os.pipe()
        self.cmds, self.grabs, self.toggles = [], [], []
        self.ctl = pd.Controller(self.cmds.append, lambda d: None)
        self.session = pd.Session(self.ctl, self.dev.host.fileno(), self.kbd_r,
                                  self.wake_r, self.toggles,
                                  grab=lambda fd, on: self.grabs.append(on))
        self.errors = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        self.wait_for(lambda: self.session.fi == FI)

    def _serve(self):
        try:
            self.session.serve()
        except OSError as e:
            self.errors.append(e)

    def tearDown(self):
        self.dev.dev.shutdown(socket.SHUT_RDWR)  # unplugging: serve() must end
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual([str(e) for e in self.errors], ['device closed'])
        self.dev.close()
        for fd in (self.kbd_r, self.kbd_w, self.wake_r, self.wake_w):
            os.close(fd)

    def wait_for(self, cond, timeout=2):
        end = time.monotonic() + timeout
        while not cond():
            if time.monotonic() > end:
                self.fail('timed out')
            time.sleep(0.01)

    def hold(self, cid):
        self.dev.send([0x11, 1, FI, 0x00, cid >> 8, cid & 0xFF])

    def release(self):
        self.dev.send([0x11, 1, FI, 0x00])

    def test_full_flow(self):
        self.assertEqual(self.dev.requests[0][:3], bytes([0x10, 0xFF, 0x80]))
        self.hold(pd.NEXT_HOLD)                 # slides mode: nothing
        self.release()
        self.hold(pd.BACK_HOLD)                 # -> dictation, keyboard grabbed
        self.release()
        self.wait_for(lambda: self.grabs == [True])
        self.hold(pd.NEXT_HOLD)
        self.wait_for(lambda: self.cmds == ['start'])
        self.release()
        self.wait_for(lambda: self.cmds == ['start', 'stop'])
        for _ in range(3):                      # triple-tap via the keyboard node
            os.write(self.kbd_w, key_event(pd.KEY_RIGHT, 1) + key_event(pd.KEY_RIGHT, 0))
        self.wait_for(lambda: self.cmds == ['start', 'stop', 'start'])
        os.write(self.kbd_w, key_event(pd.KEY_LEFT, 1))
        self.wait_for(lambda: self.cmds[-1] == 'cancel')
        os.write(self.kbd_w, key_event(pd.KEY_RIGHT, 1))   # a lone tap sends,
        time.sleep(pd.TAP_GAP / 2)                         # but only after the gap
        self.assertEqual(self.cmds[-1], 'cancel')
        self.wait_for(lambda: self.cmds[-1] == 'send')
        self.toggles.append(1)                  # `presenter-dictation toggle` (SIGUSR1)
        os.write(self.wake_w, b'\0')
        self.wait_for(lambda: self.grabs == [True, False])
        self.assertFalse(self.ctl.dictation)

    def test_link_up_reclaims(self):
        n = len(self.dev.requests)
        self.dev.diverted.clear()               # the presenter slept and forgot
        self.dev.send([0x10, 1, 0x41, 0x04, 0x01, 0x3E, 0xC5])
        self.wait_for(lambda: len(self.dev.diverted) == 2)
        self.assertGreater(len(self.dev.requests), n)


class SessionAsleepTest(unittest.TestCase):
    def test_retries_then_claims_on_link_up(self):
        dev = FakePresenter(asleep=True)
        self.addCleanup(dev.close)
        wake_r, _ = os.pipe()
        kbd_r, _ = os.pipe()
        ctl = pd.Controller(lambda c: None, lambda d: None)
        session = pd.Session(ctl, dev.host.fileno(), kbd_r, wake_r, [], grab=lambda fd, on: None)
        session.try_claim()
        self.assertIsNone(session.fi)
        self.assertIsNotNone(session.due)       # a retry is scheduled
        dev.asleep = False
        session.on_report(bytes([0x10, 1, 0x41, 0x04, 0x01, 0x3E, 0xC5]))
        session.try_claim()
        self.assertEqual(session.fi, FI)
        self.assertIsNone(session.due)


if __name__ == '__main__':
    unittest.main()
