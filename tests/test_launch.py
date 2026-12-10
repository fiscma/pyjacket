import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import pyjacket as pj  # noqa: E402

TEST_PYTHON = r"C:\Program Files\Python314\python.exe"
TEST_SCRIPT = r"C:\Program Files\pyjacket\pyjacket.py"

ROUND_TRIP_CASES = {
    "minimal": pj.Config(
        name="MyApp", jar=r"C:\Services\MyApp\myapp.jar", java=r"C:\Java\bin\java.exe",
        workdir=r"C:\Services\MyApp", stop_timeout=30.0),
    "spaces and trailing backslash": pj.Config(
        name="My App", jar=r"C:\My Services\my app.jar",
        java=r"C:\Program Files\Java\bin\java.exe", workdir="C:\\My Services\\",
        stop_timeout=90.0, startup_window=45.0),
    "jvm opts and app args": pj.Config(
        name="x", jar=r"D:\a.jar", java=r"D:\j\java.exe", workdir="D:\\",
        stop_timeout=1.5, startup_window=120.0,
        jvm_opts=["-Xmx512m", '-Dgreeting="hello world"', "-Dpath=C:\\a b\\", "-Dempty="],
        app_args=["--port=8080", "with space", "", 'quote"inside', "C:\\dir\\", "--name", "-x"]),
    "app arg looks like separator": pj.Config(
        name="x", jar="a.jar", java="java.exe", workdir=".", stop_timeout=60.0,
        app_args=["--", "--jar", "other.jar"]),
}


class BinaryPathTests(unittest.TestCase):
    def test_round_trip(self):
        for name, want in ROUND_TRIP_CASES.items():
            with self.subTest(name):
                cmdline = pj.binary_path(TEST_PYTHON, TEST_SCRIPT, want)
                py, script, got = pj.parse_binary_path(cmdline)
                self.assertEqual(py, TEST_PYTHON)
                self.assertEqual(script, TEST_SCRIPT)
                self.assertEqual(got, want)

    def test_shape(self):
        c = ROUND_TRIP_CASES["minimal"]
        cmdline = pj.binary_path(TEST_PYTHON, TEST_SCRIPT, c)
        self.assertTrue(cmdline.startswith(
            '"C:\\Program Files\\Python314\\python.exe" -I '
            '"C:\\Program Files\\pyjacket\\pyjacket.py" run --name MyApp '), cmdline)

    def test_rejects_foreign(self):
        for s in [
            "",
            r"C:\Windows\System32\svchost.exe -k netsvcs",
            r'"C:\x.exe"',
            # right shape, wrong script
            r"C:\py\python.exe -I C:\x\other.py run --name a --jar b.jar",
            # no -I
            r"C:\py\python.exe C:\x\pyjacket.py run --name a --jar b.jar",
            # not "run"
            r"C:\py\python.exe -I C:\x\pyjacket.py start --name a --jar b.jar",
            # gojacket registration
            r"C:\gojacket\gojacket.exe run --name a --jar b.jar",
            # missing name or jar
            r"C:\py\python.exe -I C:\x\pyjacket.py run --jar b.jar",
            r"C:\py\python.exe -I C:\x\pyjacket.py run --name a",
            # unparsable flags
            r"C:\py\python.exe -I C:\x\pyjacket.py run --bogus 1",
        ]:
            with self.subTest(s):
                with self.assertRaises(pj.NotOurs):
                    pj.parse_binary_path(s)

    def test_accepts_script_name_case_insensitively(self):
        py, script, c = pj.parse_binary_path(
            r"C:\py\python.exe -I C:\X\PyJacket.PY run --name a --jar b.jar")
        self.assertEqual((py, c.name), (r"C:\py\python.exe", "a"))


class CommandLineTests(unittest.TestCase):
    def test_split(self):
        cases = {
            "a b  c": ["a", "b", "c"],
            '"a b" c': ["a b", "c"],
            'a\\b "c\\\\" d': ["a\\b", "c\\", "d"],
            '"a \\"b\\" c"': ['a "b" c'],
            '""': [""],
            'x "" y': ["x", "", "y"],
        }
        for s, want in cases.items():
            self.assertEqual(pj.split_command_line(s), want, s)

    def test_escape_known_values(self):
        cases = {
            "": '""',
            "plain": "plain",
            "a b": '"a b"',
            '"': '\\"',
            "\\": "\\",
            "C:\\dir\\": "C:\\dir\\",
            "C:\\My Dir\\": '"C:\\My Dir\\\\"',
            'x\\"y': 'x\\\\\\"y',
            'a"b': 'a\\"b',
            "tab\there": '"tab\there"',
            '-Dfoo="a b"': '"-Dfoo=\\"a b\\""',
        }
        for s, want in cases.items():
            self.assertEqual(pj.escape_arg(s), want, repr(s))

    def test_escape_split_round_trip(self):
        samples = ["", " ", '"', "\\", "a b", 'a"b', "C:\\dir\\", "C:\\My Dir\\", 'x\\"y',
                   "tab\there", '-Dfoo="a b"', '\\\\"', 'a \\\\" b', "\\\\", "\\\\ x\\\\"]
        for c in ROUND_TRIP_CASES.values():
            samples += [c.name, c.jar, c.java, c.workdir] + c.jvm_opts + c.app_args
        for s in samples:
            with self.subTest(s):
                self.assertEqual(pj.split_command_line(pj.escape_arg(s)), [s])
        joined = " ".join(pj.escape_arg(s) for s in samples)
        self.assertEqual(pj.split_command_line(joined), samples)


class ArgsTests(unittest.TestCase):
    def test_command(self):
        c = pj.Config(jar="a.jar", jvm_opts=["-Xmx1g"], app_args=["x", "y"])
        self.assertEqual(c.command(), ["-Xmx1g", "-jar", "a.jar", "x", "y"])

    def test_separator_required_for_app_args(self):
        for args in [
            ["--jar", "a.jar", "stray"],
            ["--jar", "a.jar", "stray", "--", "x"],
            ["--jar", "a.jar", "stray", "--"],
        ]:
            with self.subTest(args):
                with self.assertRaises(pj.UsageError):
                    pj.parse_args(args)
        c = pj.parse_args(["--jar", "a.jar", "--", "x", "--", "y"])
        self.assertEqual(c.app_args, ["x", "--", "y"])

    def test_single_dash_and_equals(self):
        c = pj.parse_args(["-name=a", "--jar", "b.jar", "-jvm-opt", "-Xmx1g", "--jvm-opt=-Dx=1"])
        self.assertEqual((c.name, c.jar, c.jvm_opts), ("a", "b.jar", ["-Xmx1g", "-Dx=1"]))

    def test_flag_errors(self):
        for args in [["--bogus"], ["--name"], ["---x"], ["--stop-timeout", "soon"],
                     ["--stop-timeout", "5"]]:
            with self.subTest(args):
                with self.assertRaises(pj.FlagError):
                    pj.parse_args(args)

    def test_startup_window(self):
        c = pj.parse_args(["--jar", "a.jar"])
        self.assertEqual(c.startup_window, pj.DEFAULT_STARTUP_WINDOW)
        self.assertEqual(c.stop_timeout, pj.DEFAULT_STOP_TIMEOUT)
        c = pj.parse_args(["--jar", "a.jar", "--startup-window", "0"])
        self.assertEqual(c.startup_window, 0)

    def test_args_inverse(self):
        for name, c in ROUND_TRIP_CASES.items():
            with self.subTest(name):
                self.assertEqual(pj.parse_args(c.args()), c)


class DurationTests(unittest.TestCase):
    def test_parse(self):
        cases = {
            "0": 0, "0s": 0, "30s": 30, "2m": 120, "1h30m": 5400, "1.5s": 1.5,
            "500ms": 0.5, "1m30s": 90, "+5s": 5, "100us": 0.0001, ".5s": 0.5, "1h": 3600,
        }
        for s, want in cases.items():
            self.assertAlmostEqual(pj.parse_duration(s), want, msg=s)

    def test_parse_errors(self):
        for s in ["", "5", "s", "1x", ".", "abc", "1.5", "-", "1s2"]:
            with self.subTest(s):
                with self.assertRaises(ValueError):
                    pj.parse_duration(s)

    def test_format_matches_go(self):
        cases = {
            0: "0s", 30: "30s", 20: "20s", 120: "2m0s", 90: "1m30s", 3600: "1h0m0s",
            5400: "1h30m0s", 1.5: "1.5s", 0.5: "500ms", 0.0015: "1.5ms", 1e-6: "1\u00b5s",
            1e-9: "1ns", 3661.25: "1h1m1.25s",
        }
        for sec, want in cases.items():
            self.assertEqual(pj.format_duration(sec), want, sec)

    def test_round_trip(self):
        for sec in [0, 1, 1.5, 30, 45, 90, 120, 3600, 3725.5, 0.25]:
            self.assertEqual(pj.parse_duration(pj.format_duration(sec)), sec)


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.realpath(self.tmp.name)

    def touch(self, *parts):
        p = os.path.join(self.dir, *parts)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        return p

    def test_java_rejects_directory(self):
        with self.assertRaises(pj.Error):
            pj.resolve_java(self.dir)

    def test_resolve(self):
        jar = self.touch("app.jar")
        java = self.touch("java.exe")
        c = pj.Config(jar=jar, java=java, stop_timeout=1.0)
        c.resolve()
        self.assertEqual(c.workdir, self.dir)
        self.assertEqual(c.jar, jar)

        bad = pj.Config(jar=jar, java=java, stop_timeout=1.0, startup_window=-1.0)
        with self.assertRaises(pj.Error):
            bad.resolve()
        bad = pj.Config(jar=jar, java=java, stop_timeout=0.0)
        with self.assertRaises(pj.Error):
            bad.resolve()
        bad = pj.Config(jar=os.path.join(self.dir, "missing.jar"), java=java, stop_timeout=1.0)
        with self.assertRaises(pj.Error):
            bad.resolve()
        bad = pj.Config(jar=self.dir, java=java, stop_timeout=1.0)
        with self.assertRaises(pj.Error):
            bad.resolve()
        bad = pj.Config(jar=jar, java=java, stop_timeout=1.0, workdir=jar)
        with self.assertRaises(pj.Error):
            bad.resolve()

    def test_java_home(self):
        home_java = self.touch("home", "bin", "java.exe")
        old = os.environ.get("JAVA_HOME")
        os.environ["JAVA_HOME"] = os.path.join(self.dir, "home")
        try:
            self.assertEqual(pj.resolve_java(""), home_java)
        finally:
            if old is None:
                del os.environ["JAVA_HOME"]
            else:
                os.environ["JAVA_HOME"] = old

    def test_python(self):
        py = self.touch("python.exe")
        self.assertEqual(pj.resolve_python(py), py)
        with self.assertRaises(pj.Error):
            pj.resolve_python(os.path.join(self.dir, "nope.exe"))
        with self.assertRaises(pj.Error):
            pj.resolve_python(self.dir)
        self.assertEqual(pj.resolve_python(""), os.path.abspath(sys.executable))


class UserProfileTests(unittest.TestCase):
    def test_under_user_profiles(self):
        up = r"C:\Users\martin"
        yes = [r"C:\Users\martin\AppData\Local\Programs\Python\python.exe",
               r"c:\users\MARTIN\pyjacket.py",
               r"C:\Users\other\x.py",
               r"C:\Users\Public\x.py"]
        no = [r"C:\Program Files\Python314\python.exe", r"C:\pyjacket\pyjacket.py",
              r"C:\Users", r"C:\UsersX\a.py", r"D:\Users\a.py", ""]
        for p in yes:
            self.assertTrue(pj.under_user_profiles(p, up), p)
        for p in no:
            self.assertFalse(pj.under_user_profiles(p, up), p)

    def test_unset_profile(self):
        self.assertFalse(pj.under_user_profiles(r"C:\Users\a\b.py", ""))

    def test_profile_in_drive_root(self):
        self.assertTrue(pj.under_user_profiles(r"C:\martin\a.py", r"C:\martin"))
        self.assertFalse(pj.under_user_profiles(r"C:\other\a.py", r"C:\martin"))


if __name__ == "__main__":
    unittest.main()
