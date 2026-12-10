import os
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pyjacket as pj  # noqa: E402


class Sink:
    def __init__(self):
        self.data = b""

    def write(self, p):
        self.data += p

    def text(self):
        return self.data.decode()


class Fake:
    def __init__(self, window):
        self.out = Sink()
        self.fire = None
        self.stops = 0
        self.delay = None
        clock = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        def after(d, fn):
            self.delay, self.fire = d, fn

            def cancel():
                self.stops += 1

            return cancel

        self.w = pj.LifecycleWriter(self.out, window, now=lambda: clock, after_func=after)


def w(f, text):
    f.w.write(text.encode())


class LifecycleTests(unittest.TestCase):
    def test_startup_pass_through_then_suppressed(self):
        f = Fake(120.0)
        f.w.starting()
        w(f, "boot line\n")
        self.assertEqual(f.delay, 120.0)
        f.fire()  # JVM is silent when the window ends; the marker still appears
        w(f, "hidden\n")
        got = f.out.text()
        for want in [
            "--- pyjacket: JVM starting 2026-01-02T03:04:05Z ---\n",
            "boot line\n",
            "--- pyjacket: startup window (2m0s) over, console output suppressed until shutdown ---\n",
        ]:
            self.assertIn(want, got)
        self.assertNotIn("hidden", got)

    def test_zero_window_captures_nothing(self):
        f = Fake(0)
        f.w.starting()
        w(f, "boot\n")
        self.assertIsNone(f.fire, "timer started")
        self.assertNotIn("boot", f.out.text())
        self.assertNotIn("window", f.out.text())

    def test_requested_stop(self):
        f = Fake(60.0)
        f.w.starting()
        f.fire()
        w(f, "running noise\n")
        f.w.stop_requested()
        w(f, "hook finished\n")
        f.w.exited("exit code 0", False)
        got = f.out.text()
        self.assertNotIn("running noise", got)
        i = got.find("stop requested 2026-01-02T03:04:05Z")
        j = got.find("hook finished")
        k = got.find("JVM exited, exit code 0")
        self.assertTrue(0 <= i < j < k, got)
        self.assertNotIn("unexpectedly", got)

    def test_stop_during_startup_cancels_timer(self):
        f = Fake(60.0)
        f.w.starting()
        f.w.stop_requested()
        f.fire()  # late timer must do nothing
        self.assertNotIn("window", f.out.text())
        self.assertTrue(f.stops > 0, "timer not cancelled")

    def test_unexpected_exit_dumps_tail(self):
        f = Fake(60.0)
        f.w.starting()
        f.fire()
        w(f, "tick 1\ntick 2\n")
        w(f, "tick 3")
        f.w.exited("exit code 3", True)
        want = ("--- pyjacket: JVM exited unexpectedly, last 21 bytes of console output: ---\n"
                "tick 1\ntick 2\ntick 3\n"
                "--- pyjacket: JVM exited, exit code 3 ---\n")
        self.assertTrue(f.out.text().endswith(want), f.out.text())

    def test_unexpected_exit_during_startup(self):
        f = Fake(60.0)
        f.w.starting()
        w(f, "boom\n")
        f.w.exited("exit code 1", True)
        got = f.out.text()
        self.assertEqual(got.count("boom"), 1)
        self.assertIn("during the startup window", got)
        self.assertIn("JVM exited, exit code 1", got)

    def test_ring_keeps_last_bytes_from_line_boundary(self):
        f = Fake(60.0)
        f.w.starting()
        f.fire()
        line = "x" * 99 + "\n"  # 100 bytes
        for _ in range(pj.RING_SIZE // len(line) + 50):
            w(f, line)
        w(f, "last\n")
        f.w.exited("exit code 2", True)
        got = f.out.text()
        head = "console output: ---\n"
        start = got.index(head) + len(head)
        end = got.index("--- pyjacket: JVM exited, exit")
        tail = got[start:end]
        self.assertTrue(pj.RING_SIZE - len(line) <= len(tail) <= pj.RING_SIZE, len(tail))
        self.assertTrue(tail.startswith("x" * 99 + "\n"))
        self.assertTrue(tail.endswith("x\nlast\n"))

    def test_marker_starts_on_new_line(self):
        f = Fake(60.0)
        f.w.starting()
        w(f, "boom")
        f.fire()  # window marker lands after an unterminated line
        self.assertIn("boom\n--- pyjacket: startup window", f.out.text())

        g = Fake(60.0)
        g.w.starting()
        w(g, "partial")
        g.w.stop_requested()
        w(g, "tail")
        g.w.exited("exit code 0", False)
        got = g.out.text()
        self.assertIn("partial\n--- pyjacket: stop requested", got)
        self.assertIn("tail\n--- pyjacket: JVM exited", got)

        # A line that is already terminated gets no extra blank line.
        h = Fake(60.0)
        h.w.starting()
        w(h, "ok\n")
        h.w.stop_requested()
        self.assertNotIn("\n\n", h.out.text())

    def test_ring_oversized_write(self):
        r = pj.Ring()
        r.write(b"a" * (pj.RING_SIZE + 10) + b"\nz\n")
        # The kept 64 KB start mid-line, so everything up to the first newline goes.
        self.assertEqual(r.dump(), b"z\n")

    def test_ring_small(self):
        r = pj.Ring()
        r.write(b"abc")
        self.assertEqual(r.dump(), b"abc\n")
        r.reset()
        self.assertEqual(r.dump(), b"")

    def test_dst_errors_are_swallowed(self):
        class Broken:
            def write(self, p):
                raise OSError("disk full")

        lw = pj.LifecycleWriter(Broken(), 60.0, after_func=lambda d, fn: (lambda: None))
        lw.starting()
        self.assertEqual(lw.write(b"x"), 1)
        lw.exited("exit code 0", False)

    def test_local_time_format(self):
        tz = timezone(timedelta(hours=1))
        self.assertEqual(pj.rfc3339(datetime(2026, 1, 2, 3, 4, 5, tzinfo=tz)),
                         "2026-01-02T03:04:05+01:00")
        self.assertEqual(pj.rfc3339(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)),
                         "2026-01-02T03:04:05Z")

    def test_concurrent_writes_and_phase_changes(self):
        f = Fake(60.0)
        f.w.starting()
        errors = []

        def work():
            for _ in range(500):
                if f.w.write(b"line\n") != 5:
                    errors.append(1)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        f.fire()
        f.w.stop_requested()
        for t in threads:
            t.join()
        f.w.exited("exit code 0", False)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
