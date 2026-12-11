import contextlib
import io
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pyjacket as pj  # noqa: E402


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = pj.main(list(argv))
    return code, out.getvalue(), err.getvalue()


SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)


class CliTests(unittest.TestCase):
    def test_version_is_semver(self):
        self.assertRegex(pj.VERSION, SEMVER)

    def test_no_args_is_usage_error(self):
        code, out, err = run()
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_unknown_command(self):
        code, out, err = run("frobnicate")
        self.assertEqual(code, 2)
        self.assertIn("unknown command", err)

    def test_version_and_help(self):
        want = (f"pyjacket {pj.VERSION}\n"
                f"Licensed under Apache-2.0: https://github.com/fiscma/pyjacket/blob/v{pj.VERSION}/LICENSE\n")
        self.assertEqual(run("version"), (0, want, ""))
        for cmd in ("help", "--help", "-h"):
            code, out, err = run(cmd)
            self.assertEqual(code, 0)
            self.assertIn("usage:", out)
            self.assertEqual(out.splitlines()[-1], pj.license_line())

    def test_license_url_for_version(self):
        self.assertEqual(pj.license_url("2.3.4"),
                         "https://github.com/fiscma/pyjacket/blob/v2.3.4/LICENSE")
        self.assertEqual(pj.license_url(), pj.license_url(pj.VERSION))
        self.assertEqual(pj.banner(),
                         f"pyjacket {pj.VERSION} (Apache-2.0, {pj.license_url()})")

    def test_name_commands_need_exactly_one_name(self):
        for cmd in ("start", "stop", "restart", "status", "uninstall"):
            for args in ([], ["a", "b"], [""], ["-x"]):
                with self.subTest(cmd=cmd, args=args):
                    code, out, err = run(cmd, *args)
                    self.assertEqual(code, 2)
                    self.assertIn("expected exactly one service name", err)

    def test_install_usage_errors(self):
        for args in (["--jar", "a.jar"], ["--name", "x", "--bogus"], ["--name"],
                     ["--name", "x", "--jar", "a.jar", "stray"],
                     ["--name", "x", "--jar", "a.jar", "--start", "sometimes"],
                     ["--name", "x", "--jar", "a.jar", "--stop-timeout", "soon"]):
            with self.subTest(args=args):
                self.assertEqual(run("install", *args)[0], 2)

    def test_install_help_exits_zero(self):
        self.assertEqual(run("install", "-h")[0], 0)

    def test_run_usage_error(self):
        self.assertEqual(run("run", "--bogus")[0], 2)

    @unittest.skipIf(sys.platform == "win32", "checks the off-Windows error")
    def test_service_commands_fail_off_windows(self):
        code, out, err = run("status", "x")
        self.assertEqual(code, 1)
        self.assertIn("only runs on Windows", err)


if __name__ == "__main__":
    unittest.main()
