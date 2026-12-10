"""Windows-only: the ctypes bindings load and the structs have their x64 sizes."""

import ctypes
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pyjacket as pj  # noqa: E402


@unittest.skipUnless(sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8,
                     "Windows x64 only")
class BindingsTest(unittest.TestCase):
    def test_bindings(self):
        W = pj._win()
        for name in ("SERVICE_MAIN", "HANDLER_EX", "SERVICE_TABLE_ENTRY", "SERVICE_STATUS"):
            self.assertTrue(hasattr(W, name), name)

    def test_struct_sizes(self):
        W = pj._win()
        sizes = {
            "SERVICE_STATUS": 28,
            "SERVICE_STATUS_PROCESS": 36,
            "SC_ACTION": 8,
            "SERVICE_FAILURE_ACTIONSW": 40,
            "QUERY_SERVICE_CONFIGW": 64,
            "JOBOBJECT_EXTENDED_LIMIT_INFORMATION": 144,
        }
        for name, size in sizes.items():
            self.assertEqual(ctypes.sizeof(getattr(W, name)), size, name)


if __name__ == "__main__":
    unittest.main()
