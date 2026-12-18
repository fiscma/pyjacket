import io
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
    "started pattern with special characters": pj.Config(
        name="x", jar=r"D:\a.jar", java=r"D:\j\java.exe", workdir="D:\\",
        stop_timeout=30.0, startup_window=60.0,
        started_pattern=r'Started \S+ in [0-9.]+ seconds|"quoted" (a|b)\\ $'),
    "started pattern starting with a dash": pj.Config(
        name="x", jar="a.jar", java="java.exe", workdir=".", stop_timeout=30.0,
        started_pattern="-- ready  "),
    "env file and app yml": pj.Config(
        name="x", jar=r"D:\a.jar", java=r"D:\j\java.exe", workdir="D:\\",
        stop_timeout=30.0, env_file=r"D:\My Env\dev.env", app_yml=r"D:\cfg dir\app.yml",
        jvm_opts=["-Xmx1g"], app_args=["--port=1"]),
    "log dir": pj.Config(
        name="x", jar=r"D:\a.jar", java=r"D:\j\java.exe", workdir="D:\\",
        stop_timeout=30.0, log_dir=r"E:\My Logs"),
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

    def test_command_env_file_and_app_yml(self):
        c = pj.Config(jar="a.jar", jvm_opts=["-Xmx1g"], app_args=["x"],
                      env_file=r"C:\My Dir\dev.env", app_yml=r"C:\cfg\app.yml")
        self.assertEqual(c.command(), [
            "-Xmx1g", r"-Denv=C:\My Dir\dev.env", r"-Denv.file=C:\My Dir\dev.env",
            "-jar", "a.jar",
            "--spring.config.additional-location=file:C:/cfg/app.yml", "x"])

    def test_app_yml_unc_and_spaces(self):
        for path, want in [
            (r"\\srv\share\app.yml", "file://srv/share/app.yml"),
            (r"D:\cfg dir\app.yml", "file:D:/cfg dir/app.yml"),
        ]:
            with self.subTest(path):
                c = pj.Config(jar="a.jar", app_yml=path)
                self.assertEqual(c.command()[-1],
                                 "--spring.config.additional-location=" + want)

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

    def test_started_pattern_flag(self):
        self.assertEqual(pj.parse_args(["--jar", "a.jar"]).started_pattern, "")
        c = pj.parse_args(["--jar", "a.jar", "--started-pattern", "Started .* in"])
        self.assertEqual(c.started_pattern, "Started .* in")
        self.assertNotIn("--started-pattern", pj.Config(name="x", jar="a").args())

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
        c = pj.Config(jar=jar, java=java, stop_timeout=1.0, startup_window=60.0,
                      started_pattern="Started")
        c.resolve()
        bad = pj.Config(jar=jar, java=java, stop_timeout=1.0, startup_window=60.0,
                        started_pattern="(unclosed")
        with self.assertRaisesRegex(pj.Error, "started-pattern"):
            bad.resolve()
        bad = pj.Config(jar=jar, java=java, stop_timeout=1.0, startup_window=0.0,
                        started_pattern="Started")
        with self.assertRaisesRegex(pj.Error, "startup-window"):
            bad.resolve()

    def test_resolve_log_dir(self):
        jar = self.touch("app.jar")
        java = self.touch("java.exe")
        c = pj.Config(name="svc", jar=jar, java=java, stop_timeout=1.0)
        c.resolve()
        self.assertEqual(c.log_dir, "")
        self.assertEqual(c.output_log(), os.path.join(self.dir, "svc.out.log"))

        logs = os.path.join(self.dir, "logs")
        os.mkdir(logs)
        c = pj.Config(name="svc", jar=jar, java=java, stop_timeout=1.0, log_dir=logs)
        c.resolve()
        self.assertEqual(c.output_log(), os.path.join(logs, "svc.out.log"))
        self.assertIn("--log-dir", c.args())

        for bad_path in (os.path.join(self.dir, "missing"), jar):
            with self.subTest(path=bad_path):
                bad = pj.Config(jar=jar, java=java, stop_timeout=1.0, log_dir=bad_path)
                with self.assertRaisesRegex(pj.Error, "log-dir"):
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

    def test_resolve_env_file_and_app_yml(self):
        jar = self.touch("app.jar")
        java = self.touch("java.exe")
        env = self.touch("dev.env")
        yml = self.touch("dev.yml")
        c = pj.Config(jar=jar, java=java, stop_timeout=1.0, env_file=env, app_yml=yml)
        c.resolve()
        self.assertEqual((c.env_file, c.app_yml), (env, yml))
        for field in ("env_file", "app_yml"):
            for bad_path in (os.path.join(self.dir, "missing"), self.dir):
                with self.subTest(field=field, path=bad_path):
                    bad = pj.Config(jar=jar, java=java, stop_timeout=1.0)
                    setattr(bad, field, bad_path)
                    with self.assertRaises(pj.Error):
                        bad.resolve()

    def test_app_yml_comma_rejected(self):
        jar = self.touch("app.jar")
        java = self.touch("java.exe")
        yml = self.touch("a,b.yml")
        c = pj.Config(jar=jar, java=java, stop_timeout=1.0, app_yml=yml)
        with self.assertRaises(pj.Error) as cm:
            c.resolve()
        self.assertIn("comma", str(cm.exception))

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


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.realpath(self._tmp.name)

    def write(self, text, *parts):
        p = os.path.join(self.dir, *(parts or ("dev.toml",)))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def parse(self, args, install=False, choose=None):
        fs = pj.FlagSet()
        pj.add_launch_flags(fs)
        if install:
            fs.add("display-name", "str", "")
            fs.add("start", "str", pj.START_AUTO)
            fs.add("python", "str", "")
        kw = {} if choose is None else {"choose": choose}
        return pj.parse_launch_flags(fs, args, **kw), fs

    def test_values_and_relative_paths(self):
        cfg = self.write(
            'name = "dev"\njar = "build/app.jar"\nenv-file = "dev.env"\n'
            'app-yml = "conf/dev.yml"\nworkdir = "w"\njava = "bin/java.exe"\n'
            'log-dir = "logs"\n'
            'jvm-opt = ["-Xmx1g", "-Dx=1"]\nstop-timeout = "45s"\n'
            'startup-window = "0"\napp-args = ["--port=1", "b c"]\n'
            'display-name = "Dev"\nstart = "manual"\n')
        c, fs = self.parse(["--config", cfg], install=True)
        j = lambda *p: os.path.join(self.dir, *p)  # noqa: E731
        self.assertEqual(c.name, "dev")
        self.assertEqual(c.jar, j("build", "app.jar"))
        self.assertEqual(c.env_file, j("dev.env"))
        self.assertEqual(c.app_yml, j("conf", "dev.yml"))
        self.assertEqual(c.workdir, j("w"))
        self.assertEqual(c.log_dir, j("logs"))
        self.assertEqual(c.java, j("bin", "java.exe"))
        self.assertEqual(c.jvm_opts, ["-Xmx1g", "-Dx=1"])
        self.assertEqual((c.stop_timeout, c.startup_window), (45.0, 0.0))
        self.assertEqual(c.app_args, ["--port=1", "b c"])
        self.assertEqual(fs.values["display-name"], "Dev")
        self.assertEqual(fs.values["start"], "manual")

    def test_started_pattern_key(self):
        cfg = self.write("name = 'dev'\njar = 'a.jar'\n"
                         "started-pattern = 'Started \\S+ in [0-9.]+ seconds'\n")
        c, _ = self.parse(["--config", cfg], install=True)
        self.assertEqual(c.started_pattern, r"Started \S+ in [0-9.]+ seconds")
        c, _ = self.parse(["--config", cfg, "--started-pattern", "x"], install=True)
        self.assertEqual(c.started_pattern, "x")

    def test_started_pattern_invalid_in_config(self):
        cfg = self.write("name = 'dev'\njar = 'a.jar'\nstarted-pattern = '(oops'\n")
        with self.assertRaises(pj.Error) as cm:
            self.parse(["--config", cfg], install=True)
        self.assertIn(cfg, str(cm.exception))
        self.assertIn("started-pattern", str(cm.exception))
        cfg = self.write("[service.a]\njar = 'a.jar'\n[service.b]\nstarted-pattern = '['\n")
        with self.assertRaisesRegex(pj.Error, r"\[service\.b\]: .*started-pattern"):
            self.parse(["--config", cfg, "--name", "a"], choose=lambda names: self.fail("prompted"))

    def test_command_line_overrides(self):
        cfg = self.write(
            'name = "dev"\njar = "a.jar"\nstop-timeout = "45s"\n'
            'jvm-opt = ["-Xmx1g", "-Dx=1"]\napp-args = ["--a", "--b"]\n')
        c, _ = self.parse(["--config", cfg, "--name", "cli", "--stop-timeout", "5s",
                           "--jvm-opt", "-Xms8m", "--", "--c"])
        self.assertEqual(c.name, "cli")
        self.assertEqual(c.stop_timeout, 5.0)
        self.assertEqual(c.jvm_opts, ["-Xms8m"])
        self.assertEqual(c.app_args, ["--c"])
        self.assertEqual(c.jar, os.path.join(self.dir, "a.jar"))
        # flags before or after --config make no difference
        c, _ = self.parse(["--name", "cli", "--config", cfg])
        self.assertEqual(c.name, "cli")

    def test_config_is_not_stored(self):
        cfg = self.write('name = "dev"\njar = "a.jar"\nenv-file = "e"\napp-args = ["x"]\n')
        c, _ = self.parse(["--config", cfg])
        self.assertNotIn("--config", c.args())
        self.assertEqual(c.args()[-2:], ["--", "x"])
        self.assertIn("--env-file", c.args())

    def test_run_ignores_install_only_keys(self):
        cfg = self.write(
            'name = "dev"\njar = "a.jar"\nstart = "manual"\npython = "p"\n'
            'display-name = "D"\ndescription = "desc"\n')
        c, fs = self.parse(["--config", cfg])
        self.assertEqual(c.name, "dev")
        for key in ("start", "python", "display-name", "description"):
            self.assertNotIn(key, fs.values)
        self.assertFalse(hasattr(c, "start") or hasattr(c, "python"))

    def test_explicit_default_value_beats_file(self):
        cfg = self.write('jar = "a.jar"\nstop-timeout = "45s"\nenv-file = "e.env"\n')
        c, _ = self.parse(["--config", cfg, "--stop-timeout", "30s"])
        self.assertEqual(c.stop_timeout, 30.0)
        c, _ = self.parse(["--config", cfg, "--env-file", ""])
        self.assertEqual(c.env_file, "")

    def test_empty_separator_clears_file_app_args(self):
        cfg = self.write('jar = "a.jar"\napp-args = ["x", "y"]\n')
        c, _ = self.parse(["--config", cfg, "--"])
        self.assertEqual(c.app_args, [])
        c, _ = self.parse(["--config", cfg])
        self.assertEqual(c.app_args, ["x", "y"])
        c, _ = self.parse(["--config", cfg, "--", "z"])
        self.assertEqual(c.app_args, ["z"])

    def test_utf16_config_file(self):
        p = os.path.join(self.dir, "u16.toml")
        with open(p, "w", encoding="utf-16") as f:
            f.write('name = "dev"\n')
        with self.assertRaises(pj.Error) as cm:
            self.parse(["--config", p])
        self.assertIn("UTF-8", str(cm.exception))

    def test_errors(self):
        cases = {
            "unknown key": 'name = "x"\nbogus = "y"\n',
            "action key": 'action = "install"\n',
            "config key": 'config = "other.toml"\n',
            "string expected": 'name = 5\n',
            "array expected": 'jvm-opt = "-Xmx1g"\n',
            "array of strings": 'app-args = ["a", 1]\n',
            "duration must be string": 'stop-timeout = 30\n',
            "bad duration": 'stop-timeout = "soon"\n',
            "bad toml": 'name = \n',
        }
        for label, text in cases.items():
            with self.subTest(label):
                cfg = self.write(text)
                with self.assertRaises(pj.Error):
                    self.parse(["--config", cfg])

    def test_missing_config_file(self):
        with self.assertRaises(pj.Error):
            self.parse(["--config", os.path.join(self.dir, "nope.toml")])

    def test_required_checks_after_merge(self):
        cfg = self.write('name = "dev"\n')
        c, _ = self.parse(["--config", cfg])
        self.assertEqual(c.jar, "")
        with self.assertRaises(pj.Error):
            c.resolve()
        c, _ = self.parse(["--config", cfg, "--jar", "a.jar"])
        self.assertEqual(c.jar, "a.jar")

    def test_install_through_main(self):
        # Only checks that main() reads --config and reports failures; the
        # jar is missing, so it stops in resolve() before any env-file handling.
        cfg = self.write('name = "dev"\njar = "missing.jar"\nenv-file = "e.env"\n')
        import contextlib
        import io
        err = FakeOut()
        with contextlib.redirect_stderr(err):
            self.assertEqual(pj.main(["install", "--config", cfg]), 1)
        self.assertIn("jar:", err.getvalue())
        err = FakeOut()
        with contextlib.redirect_stderr(err):
            self.assertEqual(pj.main(["install", "--config", cfg + ".nope"]), 1)
        self.assertIn("config:", err.getvalue())

    def test_env_file_checked_after_config_merge(self):
        open(os.path.join(self.dir, "a.jar"), "w").close()
        java = os.path.join(self.dir, "java.exe")
        open(java, "w").close()
        cfg = self.write('jar = "a.jar"\njava = "java.exe"\nenv-file = "missing.env"\n')
        c, _ = self.parse(["--config", cfg])
        c.stop_timeout = 1.0
        with self.assertRaises(pj.Error) as cm:
            c.resolve()
        self.assertIn("env-file", str(cm.exception))

    def test_binary_path_rejects_config_flag(self):
        with self.assertRaises(pj.NotOurs):
            pj.parse_binary_path(
                r"C:\py\python.exe -I C:\x\pyjacket.py run --name a --jar b.jar --config c.toml")


MULTI = (
    'jar = "shared.jar"\njvm-opt = ["-Xmx512m"]\napp-args = ["a", "b"]\n'
    'stop-timeout = "40s"\n'
    '[service.dev]\nenv-file = "dev.env"\n'
    '[service.prod]\njvm-opt = ["-Xmx2g"]\njar = "prod.jar"\napp-args = ["p"]\n'
    '[service.test]\nstop-timeout = "10s"\n')


class FakeStdin:
    def __init__(self, text, tty=True):
        self._lines = text.splitlines(True)
        self._tty = tty

    def isatty(self):
        return self._tty

    def readline(self):
        return self._lines.pop(0) if self._lines else ""


class FakeOut(io.StringIO):
    def __init__(self, tty=True):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class BrokenStdin:
    def isatty(self):
        raise ValueError("I/O operation on closed file")

    def readline(self):
        raise AssertionError("must not read")


class MultiServiceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = os.path.realpath(self._tmp.name)

    write = ConfigFileTests.write
    parse = ConfigFileTests.parse

    def never(self, names):
        self.fail("must not ask")

    def asking(self, text, tty=True):
        def choose(names):
            return pj.choose_service(names, FakeStdin(text, tty), FakeOut())
        return choose

    def test_select_by_name_and_merge(self):
        cfg = self.write(MULTI)
        c, _ = self.parse(["--config", cfg, "--name", "dev"], choose=self.never)
        self.assertEqual(c.name, "dev")
        self.assertEqual(c.jar, os.path.join(self.dir, "shared.jar"))
        self.assertEqual(c.env_file, os.path.join(self.dir, "dev.env"))
        self.assertEqual(c.jvm_opts, ["-Xmx512m"])
        self.assertEqual(c.app_args, ["a", "b"])
        self.assertEqual(c.stop_timeout, 40.0)
        self.assertNotIn("--config", c.args())

    def test_section_overrides_top_and_replaces_lists(self):
        cfg = self.write(MULTI)
        c, _ = self.parse(["--config", cfg, "--name", "prod"], choose=self.never)
        self.assertEqual(c.name, "prod")
        self.assertEqual(c.jar, os.path.join(self.dir, "prod.jar"))
        self.assertEqual(c.jvm_opts, ["-Xmx2g"])
        self.assertEqual(c.app_args, ["p"])
        self.assertEqual(c.env_file, "")  # dev's value does not leak
        c, _ = self.parse(["--config", cfg, "--name", "test"], choose=self.never)
        self.assertEqual(c.stop_timeout, 10.0)

    def test_command_line_beats_section(self):
        cfg = self.write(MULTI)
        c, _ = self.parse(["--config", cfg, "--name", "prod", "--jar", "cli.jar",
                           "--jvm-opt", "-Xmx9g", "--", "x"], choose=self.never)
        self.assertEqual(c.jar, "cli.jar")
        self.assertEqual(c.jvm_opts, ["-Xmx9g"])
        self.assertEqual(c.app_args, ["x"])

    def test_unknown_name_lists_sorted(self):
        cfg = self.write(MULTI)
        with self.assertRaises(pj.Error) as cm:
            self.parse(["--config", cfg, "--name", "nope"], choose=self.never)
        self.assertIn("dev, prod, test", str(cm.exception))

    def test_single_section_auto_pick(self):
        cfg = self.write('jar = "a.jar"\n[service.only]\nstart = "manual"\n')
        c, _ = self.parse(["--config", cfg], choose=self.never)
        self.assertEqual(c.name, "only")

    def test_non_interactive_refuses(self):
        cfg = self.write(MULTI)
        for stdin in (FakeStdin("1\n", tty=False), FakeStdin("", tty=False)):
            with self.subTest(stdin=stdin):
                with self.assertRaises(pj.Error) as cm:
                    pj.choose_service(["dev", "prod"], stdin, FakeOut())
                self.assertIn("dev, prod", str(cm.exception))
        old = sys.stdin
        sys.stdin = FakeStdin("1\n", tty=False)
        try:
            with self.assertRaises(pj.Error) as cm:
                self.parse(["--config", cfg])
        finally:
            sys.stdin = old
        self.assertIn("dev, prod, test", str(cm.exception))

    def test_interactive_by_number_and_name(self):
        cfg = self.write(MULTI)
        c, _ = self.parse(["--config", cfg], choose=self.asking("2\n"))
        self.assertEqual(c.name, "prod")
        c, _ = self.parse(["--config", cfg], choose=self.asking("test\n"))
        self.assertEqual(c.name, "test")

    def test_interactive_invalid_then_valid(self):
        out = FakeOut()
        got = pj.choose_service(["dev", "prod"], FakeStdin("0\n3\nx\n\n1\n"), out)
        self.assertEqual(got, "dev")
        self.assertEqual(out.getvalue().count("Invalid choice"), 4)

    def test_interactive_eof(self):
        for text in ("", "x\n"):
            with self.assertRaisesRegex(pj.Error, "select one with --name: dev, prod"):
                pj.choose_service(["dev", "prod"], FakeStdin(text), FakeOut())

    def test_ctrl_c_propagates_and_main_exits_130(self):
        class Interrupting(FakeStdin):
            def readline(self):
                raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            pj.choose_service(["a", "b"], Interrupting(""), FakeOut())
        cfg = self.write(MULTI)
        old_in, old_err = sys.stdin, sys.stderr
        sys.stdin, sys.stderr = Interrupting(""), FakeOut()
        try:
            code = pj.main(["run", "--config", cfg])
            msg = sys.stderr.getvalue()
        finally:
            sys.stdin, sys.stderr = old_in, old_err
        self.assertEqual(code, 130)
        self.assertNotIn("Traceback", msg)

    def test_not_interactive_variants(self):
        with self.assertRaisesRegex(pj.Error, "dev, prod"):
            pj.choose_service(["dev", "prod"], BrokenStdin(), FakeOut())
        old = sys.stdin
        sys.stdin = None
        try:
            with self.assertRaisesRegex(pj.Error, "dev, prod"):
                pj.choose_service(["dev", "prod"], None, FakeOut())
        finally:
            sys.stdin = old
        # stdin is a console but stderr is redirected: no prompt into a file
        out = FakeOut(tty=False)
        with self.assertRaisesRegex(pj.Error, "dev, prod"):
            pj.choose_service(["dev", "prod"], FakeStdin("1\n"), out)
        self.assertEqual(out.getvalue(), "")

    def test_flat_file_unchanged(self):
        cfg = self.write('name = "flat"\njar = "a.jar"\n')
        c, _ = self.parse(["--config", cfg], choose=self.never)
        self.assertEqual(c.name, "flat")
        defaults, services = pj.load_config_file(cfg)
        self.assertEqual(services, {})
        self.assertEqual(defaults["name"], "flat")

    def test_name_key_rejected(self):
        cases = {
            "in section": '[service.a]\nname = "a"\n',
            "top-level with sections": 'name = "x"\n[service.a]\njar = "a.jar"\n',
        }
        for label, text in cases.items():
            with self.subTest(label):
                cfg = self.write(text)
                with self.assertRaisesRegex(pj.Error, "table key is the"):
                    self.parse(["--config", cfg], choose=self.never)

    def test_bad_service_shapes(self):
        cases = {
            "string": 'service = "x"\n',
            "array": 'service = ["a"]\n',
            "table of non-tables": '[service]\na = "b"\n',
            "unknown key in section": '[service.a]\nbogus = "x"\n',
            "bad type in section": '[service.a]\njvm-opt = "x"\n',
            "bad duration in section":
                'jar = "a.jar"\n[service.a]\nstop-timeout = "soon"\n',
        }
        for label, text in cases.items():
            with self.subTest(label):
                cfg = self.write(text)
                with self.assertRaises(pj.Error):
                    self.parse(["--config", cfg, "--name", "a"], choose=self.never)

    def test_sample_file(self):
        sample = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "..", "examples", "pyjacket.toml")
        defaults, services = pj.load_config_file(sample)
        self.assertEqual(sorted(services), ["Leistungsverrechnung-dev",
                                            "Leistungsverrechnung-prod",
                                            "Stammdaten-Sync-prod"])
        self.assertNotIn("name", defaults)
        base = os.path.dirname(os.path.abspath(sample))
        # On POSIX C:\... is relative, so load_config_file joins it onto the
        # file's directory; compare against that.
        p = lambda v: os.path.normpath(os.path.join(base, v))  # noqa: E731
        spring = r"Started \S+ in [0-9.]+ seconds"
        common = ["-Dfile.encoding=UTF-8", "-Duser.timezone=Europe/Berlin"]
        dev = r"C:\Services\dev\Leistungsverrechnung"
        prod = r"C:\Services\prod\Leistungsverrechnung"
        sync = r"C:\Services\prod\StammdatenSync"
        expected = {
            "Leistungsverrechnung-dev": dict(
                jar=p(dev + r"\leistungsverrechnung.jar"), workdir="",  # JAR dir at resolve()
                env_file=p(dev + r"\dev.env"), app_yml=p(dev + r"\application.yml"),
                jvm_opts=["-Xms256m", "-Xmx512m"] + common,
                app_args=["leistungsverrechnung", "-username=hans",
                          r"-filePath=C:\Services\dev\inputs\input.txt",
                          r"-logById=C:\Services\dev\logs\log.txt"],
                startup_window=180.0, started_pattern=spring,
                start="manual", display="Leistungsverrechnung (dev)"),
            "Leistungsverrechnung-prod": dict(
                jar=p(prod + r"\leistungsverrechnung.jar"), workdir="",
                env_file=p(prod + r"\prod.env"), app_yml=p(prod + r"\application.yml"),
                jvm_opts=["-Xms1g", "-Xmx2g"] + common + [
                    "-XX:+HeapDumpOnOutOfMemoryError",
                    r"-XX:HeapDumpPath=C:\Services\prod\Leistungsverrechnung\dumps"],
                app_args=["leistungsverrechnung", "-username=svc-lv",
                          r"-filePath=\\fileserver\lv\inputs\input.txt",
                          r"-logById=C:\Services\prod\logs\log.txt"],
                startup_window=300.0, started_pattern=spring,
                start="delayed", display="Leistungsverrechnung (prod)"),
            "Stammdaten-Sync-prod": dict(
                jar=p(sync + r"\stammdaten-sync.jar"), workdir=p(sync + r"\work"),
                env_file="", app_yml="",
                jvm_opts=["-Xmx768m"] + common + ["-Dsync.schedule=0 30 2 * * *"],
                app_args=[], startup_window=120.0, started_pattern="",
                start="delayed", display="Stammdaten Sync (prod)"),
        }
        java = p(r"C:\Program Files\Java\jdk-21\bin\java.exe")
        logs = p(r"C:\Services\logs")
        for name, want in expected.items():
            with self.subTest(name):
                c, fs = self.parse(["--config", sample, "--name", name],
                                   install=True, choose=self.never)
                self.assertEqual(c.name, name)
                self.assertEqual(c.java, java)
                self.assertEqual(c.log_dir, logs)  # shared default
                for attr in ("jar", "workdir", "env_file", "app_yml", "jvm_opts",
                             "app_args", "startup_window", "started_pattern"):
                    self.assertEqual(getattr(c, attr), want[attr], attr)
                self.assertEqual(c.stop_timeout, 45.0)
                self.assertEqual(fs.values["start"], want["start"])
                self.assertEqual(fs.values["display-name"], want["display"])
                self.assertEqual(fs.values["python"],
                                 p(r"C:\Program Files\Python314\python.exe"))
                # The sample must survive the round trip through the binary path.
                self.assertEqual(pj.parse_args(c.args()).args(), c.args())

    def test_bare_separator_clears_app_args(self):
        cfg = self.write(MULTI)
        c, _ = self.parse(["--config", cfg, "--name", "prod", "--"], choose=self.never)
        self.assertEqual(c.app_args, [])

    def test_empty_service_table_is_flat(self):
        cfg = self.write('name = "flat"\njar = "a.jar"\n[service]\n')
        c, _ = self.parse(["--config", cfg], choose=self.never)
        self.assertEqual(c.name, "flat")

    def test_bad_values_reported_for_non_selected_section(self):
        cases = {
            "duration": '[service.a]\njar = "a.jar"\n[service.b]\nstop-timeout = "soon"\n',
            "start": '[service.a]\njar = "a.jar"\n[service.b]\nstart = "never"\n',
            "top-level start": 'start = "never"\n[service.a]\njar = "a.jar"\n',
        }
        for label, text in cases.items():
            with self.subTest(label):
                cfg = self.write(text)
                with self.assertRaises(pj.Error) as cm:
                    self.parse(["--config", cfg, "--name", "a"], choose=self.never)
                self.assertIn(cfg, str(cm.exception))
        cfg = self.write(cases["duration"])
        with self.assertRaisesRegex(pj.Error, r"\[service\.b\]: invalid value"):
            self.parse(["--config", cfg, "--name", "a"], choose=self.never)

    def test_bad_section_names_rejected(self):
        for key in ('"-x"', '""'):
            with self.subTest(key):
                cfg = self.write('[service.%s]\njar = "a.jar"\n' % key)
                with self.assertRaisesRegex(pj.Error, "invalid service name"):
                    self.parse(["--config", cfg], choose=self.never)

    def test_empty_name_flag_is_error(self):
        cfg = self.write(MULTI)
        with self.assertRaises(pj.Error):
            self.parse(["--config", cfg, "--name", ""], choose=self.never)
