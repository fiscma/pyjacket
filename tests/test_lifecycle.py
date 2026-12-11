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
    def __init__(self, window, pattern=None):
        self.out = Sink()
        self.warnings = []
        self.clock = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.fire = None
        self.stops = 0
        self.delay = None

        def after(d, fn):
            self.delay, self.fire = d, fn

            def cancel():
                self.stops += 1

            return cancel

        self.w = pj.LifecycleWriter(self.out, window, now=lambda: self.clock, after_func=after,
                                  pattern=pattern, warn=self.warnings.append)


def w(f, text):
    f.w.write(text.encode())


PAT = r"Started \S+ in [0-9.]+ seconds"
STARTED = "application started after %s (matched started-pattern)"


class StartedPatternTests(unittest.TestCase):
    def started(self, f, dur="8.1s"):
        return STARTED % dur in f.out.text()

    def test_match_in_one_chunk(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        w(f, "boot\n")
        f.clock += timedelta(seconds=8.123)
        w(f, "Started App in 8.123 seconds (process running for 9.1)\nnext\n")
        w(f, "hidden\n")
        got = f.out.text()
        self.assertTrue(self.started(f), got)
        # Up to the matching line, then the marker; the rest is suppressed.
        self.assertLess(got.index("Started App"), got.index("application started"))
        self.assertNotIn("next", got)
        self.assertNotIn("hidden", got)
        self.assertEqual(f.stops, 1)
        self.assertEqual(f.warnings, [])
        f.fire()  # a late timer is a no-op
        self.assertNotIn("startup window", f.out.text())
        self.assertEqual(f.warnings, [])

    def test_marker_directly_after_matching_line(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        w(f, "a\nStarted App in 1.0 seconds\nmore 1\nmore 2\n")
        got = f.out.text()
        i = got.index("Started App in 1.0 seconds\n") + len("Started App in 1.0 seconds\n")
        self.assertTrue(got[i:].startswith("--- pyjacket: application started"), got)
        self.assertNotIn("more", got)
        # The remainder went to the tail and is dumped on an unexpected exit.
        f.w.exited("exit code 1", True)
        self.assertIn("more 1\nmore 2\n", f.out.text())

    def test_multibyte_char_split_across_chunks(self):
        f = Fake(120.0, "gr\u00fc\u00dfe$")
        f.w.starting()
        data = "gr\u00fc\u00dfe\n".encode("utf-8")
        f.w.write(data[:3])  # splits the u-umlaut
        self.assertNotIn(b"application started", f.out.data)
        f.w.write(data[3:])
        self.assertIn(b"application started", f.out.data)

    def test_overlong_line_continuation_is_not_a_line_start(self):
        f = Fake(120.0, "^Started")
        f.w.starting()
        w(f, "x" * (100 << 10))
        w(f, "Started x")
        self.assertNotIn("application started", f.out.text())
        w(f, "\nStarted y\n")  # a real line start again
        self.assertIn("application started", f.out.text())

    def test_match_across_chunks(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        for part in ["Star", "ted App in 8.", "123 sec", "onds (x)", "\n", "hidden\n"]:
            w(f, part)
        got = f.out.text()
        self.assertIn("application started", got)
        self.assertNotIn("hidden", got)

    def test_crlf(self):
        f = Fake(120.0, r"^Started \S+ in [0-9.]+ seconds$")
        f.w.starting()
        w(f, "Started App in 1.5 seconds\r\n")
        self.assertIn("application started", f.out.text())

    def test_no_newline_yet_no_match(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        w(f, "Started App in 1.5 seconds")
        self.assertNotIn("application started", f.out.text())
        w(f, "\n")
        self.assertIn("application started", f.out.text())

    def test_invalid_utf8_is_tolerated(self):
        f = Fake(120.0, "ready")
        f.w.starting()
        f.w.write(b"\xff\xfe junk\nready\n")
        self.assertIn(b"application started", f.out.data)

    def test_no_match_before_window_end(self):
        f = Fake(30.0, PAT)
        f.w.starting()
        w(f, "something else\n")
        f.fire()
        w(f, "Started App in 1.0 seconds\n")
        got = f.out.text()
        self.assertIn("startup window (30s) over", got)
        self.assertNotIn("application started", got)
        self.assertNotIn("Started App", got)
        self.assertEqual(f.warnings, ["start pattern not seen within 30s"])

    def test_no_warning_without_pattern(self):
        f = Fake(30.0)
        f.w.starting()
        f.fire()
        self.assertEqual(f.warnings, [])

    def test_match_after_stop_requested_ignored(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        f.w.stop_requested()
        w(f, "Started App in 1.0 seconds\n")
        got = f.out.text()
        self.assertIn("Started App", got)  # shutdown output is written through
        self.assertNotIn("application started", got)

    def test_match_after_suppression_ignored(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        w(f, "Started App in 1.0 seconds\n")
        n = f.out.text().count("application started")
        w(f, "Started App in 2.0 seconds\n")
        self.assertEqual(f.out.text().count("application started"), n)

    def test_unexpected_exit_during_startup(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        w(f, "boom\n")
        f.w.exited("exit code 1", True)
        got = f.out.text()
        self.assertIn("exited unexpectedly during the startup window", got)
        self.assertEqual(f.warnings, [])

    def test_unexpected_exit_after_match_dumps_tail(self):
        f = Fake(120.0, PAT)
        f.w.starting()
        w(f, "Started App in 1.0 seconds\n")
        w(f, "after start\n")
        f.w.exited("exit code 1", True)
        got = f.out.text()
        self.assertIn("JVM exited unexpectedly, last", got)
        self.assertIn("after start\n", got)

    def test_long_line_is_capped(self):
        f = Fake(120.0, "needle")
        f.w.starting()
        for _ in range(10):
            w(f, "x" * pj.LINE_CAP)
        self.assertLessEqual(len(f.w._line_buf), pj.LINE_CAP)
        w(f, "\n")
        w(f, "\nneedle\n")
        self.assertIn("application started", f.out.text())

    def test_without_pattern_unchanged(self):
        f = Fake(120.0)
        f.w.starting()
        w(f, "Started App in 1.0 seconds\n")
        self.assertNotIn("application started", f.out.text())
        self.assertEqual(f.w._line_buf, bytearray())


class BannerTests(unittest.TestCase):
    def test_banner_marker_before_jvm_starting(self):
        f = Fake(120.0)
        f.w.starting(pj.banner())
        lines = f.out.text().splitlines()
        self.assertEqual(lines[0], "--- pyjacket: %s ---" % pj.banner())
        self.assertTrue(lines[1].startswith("--- pyjacket: JVM starting "))
        self.assertEqual(len(lines), 2)

    def test_no_banner_by_default(self):
        f = Fake(120.0)
        f.w.starting()
        self.assertNotIn("Apache-2.0", f.out.text())

    def test_supervise_logs_banner_once_and_writes_marker(self):
        class Log:
            def __init__(self):
                self.lines = []

            def infof(self, fmt, *a):
                self.lines.append(fmt % a)

            errorf = warnf = infof

        log, f = Log(), Fake(120.0)
        host = pj.ServiceHost(pj.Config())
        host.log = log
        orig = pj.Jvm

        def boom(*a, **k):
            raise OSError("no java")

        pj.Jvm = boom
        try:
            host._supervise(f.w)
        finally:
            pj.Jvm = orig
        self.assertEqual(log.lines.count(pj.banner()), 1)
        self.assertEqual(log.lines[0], pj.banner())
        out = f.out.text()
        self.assertLess(out.index(pj.banner()), out.index("JVM starting"))

    def test_run_interactive_logs_banner(self):
        class Log:
            def __init__(self):
                self.lines = []

            def infof(self, fmt, *a):
                self.lines.append(fmt % a)

        log = Log()
        orig = pj.Jvm

        def boom(*a, **k):
            raise OSError("no java")

        pj.Jvm = boom
        try:
            with self.assertRaises(OSError):
                pj.run_interactive(pj.Config(), log)
        finally:
            pj.Jvm = orig
        self.assertEqual(log.lines, [pj.banner()])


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
