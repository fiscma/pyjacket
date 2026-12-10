import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pyjacket as pj  # noqa: E402


class RotateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "app.out.log")

    def read(self, path):
        with open(path, "rb") as f:
            return f.read().decode()

    def put(self, path, text):
        with open(path, "wb") as f:
            f.write(text.encode())

    def new(self, max_size, **kw):
        w = pj.RotatingWriter(self.path, max_size, **kw)
        self.addCleanup(w.close)
        return w

    def test_appends_when_under_cap(self):
        self.put(self.path, "old run\n")
        w = self.new(100)
        w.write(b"new run\n")
        self.assertEqual(self.read(self.path), "old run\nnew run\n")
        self.assertFalse(os.path.exists(self.path + ".1"))

    def test_rotate_on_start_when_over_cap(self):
        self.put(self.path + ".1", "ancient")
        self.put(self.path, "0123456789")
        w = self.new(5)
        w.write(b"new")
        self.assertEqual(self.read(self.path + ".1"), "0123456789")
        self.assertEqual(self.read(self.path), "new")

    def test_no_file_no_backup(self):
        self.new(100).close()
        self.assertFalse(os.path.exists(self.path + ".1"))

    def test_rotate_at_size(self):
        w = self.new(10)
        w.write(b"aaaaaa")
        w.write(b"bbbb")  # at the cap
        self.assertFalse(os.path.exists(self.path + ".1"), "rotated too early")
        w.write(b"cc")  # would exceed
        self.assertEqual(self.read(self.path + ".1"), "aaaaaabbbb")
        self.assertEqual(self.read(self.path), "cc")
        # A second rotation overwrites the backup.
        w.write(b"d" * 8)
        w.write(b"e")
        self.assertEqual(self.read(self.path + ".1"), "ccdddddddd")

    def test_oversized_write(self):
        w = self.new(4)
        self.assertEqual(w.write(b"0123456789"), 10)
        self.assertEqual(self.read(self.path), "0123456789")

    def test_concurrent_writes(self):
        w = self.new(1000)

        def work():
            for _ in range(200):
                w.write(b"0123456789\n")

        threads = [threading.Thread(target=work) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        w.close()
        for p in (self.path, self.path + ".1"):
            data = self.read(p)
            self.assertLessEqual(len(data), 1000, p)
            for line in data.rstrip("\n").split("\n"):
                self.assertEqual(line, "0123456789", "torn line in " + p)

    def test_failures_never_fail_write(self):
        clock = [1000.0]
        fail = {"rename": False, "open": False}

        def rename(a, b):
            if fail["rename"]:
                raise OSError("rename denied")
            os.replace(a, b)

        def opener(path, truncate):
            if fail["open"]:
                raise OSError("open denied")
            return pj._open_log(path, truncate)

        w = self.new(10, rename=rename, opener=opener, now=lambda: clock[0])
        w.write(b"aaaaaaaa")

        # Rename fails: the file is truncated, the write succeeds.
        fail["rename"] = True
        self.assertEqual(w.write(b"bbbb"), 4)
        self.assertEqual(self.read(self.path), "bbbb")

        # Open fails during rotation: the chunk is dropped, write still succeeds.
        fail["open"] = True
        self.assertEqual(w.write(b"cccccccc"), 8)
        # Within the retry interval nothing is attempted, even if open works again.
        fail["open"] = fail["rename"] = False
        self.assertEqual(w.write(b"dd"), 2)
        self.assertEqual(self.read(self.path), "bbbb", "log changed while backing off")
        # After the interval the file is reopened and writing resumes.
        clock[0] += pj.RETRY_INTERVAL + 1
        self.assertEqual(w.write(b"ee"), 2)
        self.assertEqual(self.read(self.path), "bbbbee")

    def test_write_after_close(self):
        w = pj.RotatingWriter(self.path, 10)
        w.close()
        with self.assertRaises(ValueError):
            w.write(b"a")

    def test_invalid_max(self):
        with self.assertRaises(ValueError):
            pj.RotatingWriter(self.path, 0)

    def test_open_failure_at_start_raises(self):
        def opener(path, truncate):
            raise OSError("nope")

        with self.assertRaises(OSError):
            pj.RotatingWriter(self.path, 10, opener=opener)


if __name__ == "__main__":
    unittest.main()
