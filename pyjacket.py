#!/usr/bin/env python3
# Copyright 2026 Martin Fischer
# SPDX-License-Identifier: Apache-2.0
"""Run a JAR as a Windows service, using only the Python standard library.

    python pyjacket.py install --name MyApp --jar myapp.jar [options] [-- app args...]
    python pyjacket.py start|stop|restart|status|uninstall MyApp
    python pyjacket.py version

The service binary is python.exe, started as
    "<python.exe>" -I "<pyjacket.py>" run --name ... --jar ...
and pyjacket.py talks to the Service Control Manager through ctypes.

The pure logic (command line escaping, argument parsing, log rotation,
console output filtering) works on any OS. Everything that touches Windows is
loaded lazily, so "import pyjacket" is safe anywhere.

The wrapper owns the process. The application owns its configuration.
"""

import ctypes
import dataclasses
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import traceback
import types
from datetime import datetime, timedelta, timezone

VERSION = "1.1.0"
REPO_URL = "https://github.com/fiscma/pyjacket"


def license_url(version=None):
    """Link to the LICENSE file at the release tag of the given version."""
    return "%s/blob/v%s/LICENSE" % (REPO_URL, VERSION if version is None else version)


def license_line():
    return "Licensed under Apache-2.0: " + license_url()


def banner():
    """The line written once per service start (Event Log and console log)."""
    return "pyjacket %s (Apache-2.0, %s)" % (VERSION, license_url())


DEFAULT_STOP_TIMEOUT = 30.0  # seconds
DEFAULT_STARTUP_WINDOW = 120.0  # seconds
MAX_LOG_SIZE = 10 << 20
RING_SIZE = 64 << 10
LINE_CAP = 64 << 10  # longest partial line kept while looking for started-pattern
RETRY_INTERVAL = 5.0  # rotate: how often a broken log file is reopened
PIPE_WAIT = 5.0  # how long to wait for JVM output after the JVM is gone

START_AUTO = "auto"
START_DELAYED = "delayed"
START_MANUAL = "manual"

RESTART_DELAY = 10.0
FAILURE_RESET = 24 * 3600
PRESHUTDOWN_PAD = 10.0
START_STALL = 30.0
STOP_MARGIN = 15.0

USAGE = """usage:
  pyjacket.py install --name <name> --jar <path> [--display-name s] [--description s]
                      [--java path] [--python path] [--jvm-opt opt]... [--workdir dir]
                      [--stop-timeout 30s] [--startup-window 2m] [--started-pattern regex]
                      [--start auto|delayed|manual] [--log-dir dir]
                      [--env-file path] [--app-yml path] [--config file.toml]
                      [-- app args...]
  pyjacket.py start     <name>
  pyjacket.py stop      <name>
  pyjacket.py restart   <name>
  pyjacket.py status    <name>
  pyjacket.py uninstall <name>
  pyjacket.py version

""" + license_line()


# ---------------------------------------------------------------- errors


class Error(Exception):
    """A failure. Exit code 1."""


class UsageError(Error):
    """A mistake in the command line. Exit code 2."""


class FlagError(UsageError):
    pass


class HelpRequested(Exception):
    pass


class ExitCode(Exception):
    """Carries an exit code for something that has already been reported."""

    def __init__(self, code):
        Exception.__init__(self, "exit status %d" % code)
        self.code = code


class NotOurs(Error):
    pass


# ---------------------------------------------------------------- durations

_UNITS = {
    "ns": 1,
    "us": 1000,
    "\u00b5s": 1000,
    "\u03bcs": 1000,
    "ms": 10 ** 6,
    "s": 10 ** 9,
    "m": 60 * 10 ** 9,
    "h": 3600 * 10 ** 9,
}
_NUM = re.compile(r"([0-9]*)(?:\.([0-9]*))?")
_UNIT = re.compile(r"[^0-9.]*")


def parse_duration(s):
    """Parse a Go style duration ("30s", "2m", "1h30m", "1.5s", "0") into
    seconds."""
    orig = s
    sign = 1
    if s[:1] in ("+", "-"):
        if s[0] == "-":
            sign = -1
        s = s[1:]
    if s == "0":
        return 0.0
    if s == "":
        raise ValueError("invalid duration %r" % orig)
    total = 0
    while s:
        if not (s[0] == "." or "0" <= s[0] <= "9"):
            raise ValueError("invalid duration %r" % orig)
        m = _NUM.match(s)
        pre, post = m.group(1), m.group(2)
        s = s[m.end():]
        if not pre and not post:
            raise ValueError("invalid duration %r" % orig)
        m = _UNIT.match(s)
        unit = m.group(0)
        s = s[m.end():]
        if not unit:
            raise ValueError("missing unit in duration %r" % orig)
        if unit not in _UNITS:
            raise ValueError("unknown unit %r in duration %r" % (unit, orig))
        scale = _UNITS[unit]
        total += int(pre or 0) * scale
        if post:
            total += int(post) * scale // 10 ** len(post)
    return sign * total / 1e9


def _fmt_frac(u, unit):
    whole, rem = divmod(u, unit)
    digits = len(str(unit)) - 1
    frac = ("%0*d" % (digits, rem)).rstrip("0")
    return str(whole) + ("." + frac if frac else "")


def format_duration(seconds):
    """Format seconds the way Go's Duration.String does ("30s", "2m0s")."""
    ns = int(round(seconds * 1e9))
    if ns == 0:
        return "0s"
    u = abs(ns)
    if u < 10 ** 9:
        if u < 1000:
            s = "%dns" % u
        elif u < 10 ** 6:
            s = _fmt_frac(u, 1000) + "\u00b5s"
        else:
            s = _fmt_frac(u, 10 ** 6) + "ms"
    else:
        whole, frac_ns = divmod(u, 10 ** 9)
        mins_total, secs = divmod(whole, 60)
        s = "%d" % secs
        if frac_ns:
            s += "." + ("%09d" % frac_ns).rstrip("0")
        s += "s"
        if mins_total > 0:
            hours, mins = divmod(mins_total, 60)
            s = "%dm" % mins + s
            if hours > 0:
                s = "%dh" % hours + s
    return "-" + s if ns < 0 else s


# ---------------------------------------------------------------- flags


class FlagSet:
    """Command line flags with the semantics of Go's flag package: -x and --x,
    -x v and -x=v, parsing stops at the first non-flag argument or at "--".
    """

    def __init__(self):
        self._defs = {}
        self.values = {}
        self.seen = set()  # flags given on the command line
        self.separator = False  # "--" was given on the command line

    def add(self, name, kind, default, help_text=""):
        """kind is "str", "duration" or "list"."""
        self._defs[name] = (kind, help_text)
        self.values[name] = [] if kind == "list" else default

    def parse(self, args):
        """Parse args and return what is left."""
        i = 0
        while i < len(args):
            s = args[i]
            if len(s) < 2 or s[0] != "-":
                break
            n = 1
            if s[1] == "-":
                n = 2
                if len(s) == 2:
                    i += 1
                    self.separator = True
                    break
            name = s[n:]
            if not name or name[0] in "-=":
                raise FlagError("bad flag syntax: %s" % s)
            i += 1
            value = None
            if "=" in name:
                name, value = name.split("=", 1)
            if name not in self._defs:
                if name in ("help", "h"):
                    raise HelpRequested()
                raise FlagError("flag provided but not defined: -%s" % name)
            if value is None:
                if i >= len(args):
                    raise FlagError("flag needs an argument: -%s" % name)
                value = args[i]
                i += 1
            self._set(name, value)
        return args[i:]

    def set_default(self, name, value):
        """Set a value that came from the config file, unless the flag was
        given on the command line. value is a str, or a list of str for "list"
        flags (which replaces the list as a whole)."""
        if name in self.seen:
            return
        kind = self._defs[name][0]
        if kind == "duration":
            try:
                self.values[name] = parse_duration(value)
            except ValueError as e:
                raise Error("config: invalid value %r for %s: %s" % (value, name, e))
        else:
            self.values[name] = list(value) if kind == "list" else value

    def _set(self, name, value):
        self.seen.add(name)
        kind = self._defs[name][0]
        if kind == "duration":
            try:
                self.values[name] = parse_duration(value)
            except ValueError as e:
                raise FlagError("invalid value %r for flag -%s: %s" % (value, name, e))
        elif kind == "list":
            self.values[name].append(value)
        else:
            self.values[name] = value


# ---------------------------------------------------------------- launch config


# System properties that carry --env-file. Apps differ in which one they read.
ENV_FILE_PROPERTIES = ("-Denv", "-Denv.file")


@dataclasses.dataclass
class Config:
    """Everything needed to start the JVM."""

    name: str = ""
    jar: str = ""
    java: str = ""
    workdir: str = ""
    # Directory of <name>.out.log. Empty means the working directory.
    log_dir: str = ""
    stop_timeout: float = 0.0  # seconds
    # How long console output is logged after start. Zero disables it.
    startup_window: float = 0.0
    # Optional regex. A console line matching it ends the startup window early.
    started_pattern: str = ""
    jvm_opts: list = dataclasses.field(default_factory=list)
    app_args: list = dataclasses.field(default_factory=list)
    # Optional. env_file becomes -Denv=<path> and -Denv.file=<path>,
    # app_yml becomes --spring.config.additional-location=file:<path>.
    env_file: str = ""
    app_yml: str = ""

    def args(self):
        """Arguments for the "run" command, excluding "run" itself."""
        args = [
            "--name", self.name,
            "--jar", self.jar,
            "--java", self.java,
            "--workdir", self.workdir,
            "--stop-timeout", format_duration(self.stop_timeout),
            "--startup-window", format_duration(self.startup_window),
        ]
        if self.log_dir:
            args += ["--log-dir", self.log_dir]
        if self.started_pattern:
            args += ["--started-pattern", self.started_pattern]
        if self.env_file:
            args += ["--env-file", self.env_file]
        if self.app_yml:
            args += ["--app-yml", self.app_yml]
        for o in self.jvm_opts:
            args += ["--jvm-opt", o]
        if self.app_args:
            args.append("--")
            args += self.app_args
        return args

    def command(self):
        """The java arguments: JVM options, -Denv and -Denv.file, -jar, then
        the app's arguments (the Spring config location first)."""
        cmd = list(self.jvm_opts)
        if self.env_file:
            # Both common property names, so the app reads whichever it knows.
            cmd += ["%s=%s" % (p, self.env_file) for p in ENV_FILE_PROPERTIES]
        cmd += ["-jar", self.jar]
        if self.app_yml:
            cmd.append("--spring.config.additional-location=file:"
                       + self.app_yml.replace("\\", "/"))
        return cmd + list(self.app_args)

    def output_log(self):
        """Path of the JVM console log: <log dir or workdir>\\<name>.out.log."""
        return os.path.join(self.log_dir or self.workdir, self.name + ".out.log")

    def resolve(self):
        """Make paths absolute and fill in defaults. Checks that the JAR
        exists and that a java executable can be found."""
        if not self.jar:
            raise Error("--jar is required")
        jar = os.path.abspath(self.jar)
        try:
            os.stat(jar)
        except OSError as e:
            raise Error("jar: %s" % e)
        if os.path.isdir(jar):
            raise Error("jar: %s is a directory" % jar)
        self.jar = jar

        self.env_file = _resolve_file("env-file", self.env_file)
        self.app_yml = _resolve_file("app-yml", self.app_yml)
        if "," in self.app_yml:
            raise Error("app-yml: %s contains a comma; Spring splits the "
                        "location list on commas" % self.app_yml)

        if not self.workdir:
            self.workdir = os.path.dirname(jar)
        else:
            self.workdir = os.path.abspath(self.workdir)
        try:
            os.stat(self.workdir)
        except OSError as e:
            raise Error("workdir: %s" % e)
        if not os.path.isdir(self.workdir):
            raise Error("workdir: %s is not a directory" % self.workdir)

        if self.log_dir:
            self.log_dir = os.path.abspath(self.log_dir)
            try:
                os.stat(self.log_dir)
            except OSError as e:
                raise Error("log-dir: %s" % e)
            if not os.path.isdir(self.log_dir):
                raise Error("log-dir: %s is not a directory" % self.log_dir)

        if self.stop_timeout <= 0:
            raise Error("--stop-timeout must be positive")
        if self.startup_window < 0:
            raise Error("--startup-window must not be negative")
        if self.started_pattern:
            check_started_pattern(self.started_pattern)
            if self.startup_window == 0:
                raise Error("--started-pattern needs a startup window "
                            "(--startup-window 0 disables startup logging)")

        self.java = resolve_java(self.java)


def check_started_pattern(pattern):
    """Raise Error unless pattern is a valid regular expression."""
    try:
        re.compile(pattern)
    except re.error as e:
        raise Error("invalid started-pattern %r: %s" % (pattern, e))


def _resolve_file(label, path):
    """Make an optional file path absolute and check that it is a file."""
    if not path:
        return ""
    p = os.path.abspath(path)
    try:
        os.stat(p)
    except OSError as e:
        raise Error("%s: %s" % (label, e))
    if os.path.isdir(p):
        raise Error("%s: %s is a directory" % (label, p))
    return p


def add_launch_flags(fs):
    fs.add("name", "str", "", "service name")
    fs.add("jar", "str", "", "path to the JAR")
    fs.add("java", "str", "", "path to java.exe (default: JAVA_HOME, then PATH)")
    fs.add("workdir", "str", "", "working directory (default: the JAR's directory)")
    fs.add("log-dir", "str", "", "directory for <name>.out.log (default: the working directory)")
    fs.add("stop-timeout", "duration", DEFAULT_STOP_TIMEOUT,
           "grace period before the JVM is killed")
    fs.add("startup-window", "duration", DEFAULT_STARTUP_WINDOW,
           "how long JVM console output is logged after start (0 = not at all)")
    fs.add("started-pattern", "str", "",
           "regex; a console line matching it ends startup logging early")
    fs.add("jvm-opt", "list", None, "JVM option, repeatable")
    fs.add("env-file", "str", "", "env file, passed to the JVM as -Denv=<path> and -Denv.file=<path>")
    fs.add("app-yml", "str", "",
           "extra Spring config file (--spring.config.additional-location=file:<path>)")


# Keys of a --config file. Flag names without dashes, plus app-args.
CONFIG_PATH_KEYS = ("jar", "java", "python", "workdir", "log-dir", "env-file", "app-yml")
CONFIG_STR_KEYS = CONFIG_PATH_KEYS + (
    "name", "display-name", "description", "start", "stop-timeout", "startup-window",
    "started-pattern")
CONFIG_LIST_KEYS = ("jvm-opt", "app-args")


def _check_config_table(path, table, base, where=""):
    """Validate one table of config keys; returns it with paths made absolute
    against base. where prefixes error messages (e.g. "[service.x]: ")."""
    out = {}
    for key, val in table.items():
        if key in CONFIG_LIST_KEYS:
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise Error("config: %s: %s%s must be an array of strings"
                            % (path, where, key))
        elif key in CONFIG_STR_KEYS:
            if not isinstance(val, str):
                raise Error("config: %s: %s%s must be a string" % (path, where, key))
            if key in CONFIG_PATH_KEYS and val:
                val = os.path.normpath(os.path.join(base, val))
            if key in ("stop-timeout", "startup-window"):
                try:
                    parse_duration(val)
                except ValueError as e:
                    raise Error("config: %s: %sinvalid value %r for %s: %s"
                                % (path, where, val, key, e))
            elif key == "started-pattern":
                try:
                    check_started_pattern(val)
                except Error as e:
                    raise Error("config: %s: %s%s" % (path, where, e))
            elif key == "start" and val not in (START_AUTO, START_DELAYED, START_MANUAL):
                raise Error("config: %s: %sinvalid start type %r (auto, delayed or manual)"
                            % (path, where, val))
        else:
            raise Error("config: %s: %sunknown key %r" % (path, where, key))
        out[key] = val
    return out


def load_config_file(path):
    """Read a TOML file of pyjacket parameters. Returns (defaults, services):
    defaults is a dict keyed like the flags (plus "app-args"), services maps
    each [service.<name>] to such a dict (empty for a single-configuration
    file). Paths are made absolute against the file's directory."""
    path = os.path.abspath(path)
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise Error("config: %s" % e)
    except UnicodeDecodeError:
        raise Error("config: %s: not valid UTF-8 (save the file as UTF-8; "
                    "PowerShell 5.1 and Notepad's \"Unicode\" write UTF-16)" % path)
    except tomllib.TOMLDecodeError as e:
        raise Error("config: %s: %s" % (path, e))
    base = os.path.dirname(path)
    raw = data.pop("service", {})
    if not isinstance(raw, dict) or not all(isinstance(t, dict) for t in raw.values()):
        raise Error("config: %s: service must be a table of tables "
                    "([service.<name>])" % path)
    defaults = _check_config_table(path, data, base)
    services = {}
    for name, table in raw.items():
        where = "[service.%s]: " % name
        if not name or name.startswith("-"):
            raise Error("config: %s: invalid service name %r (empty or starting "
                        "with \"-\")" % (path, name))
        if "name" in table:
            raise Error("config: %s: %sname is not allowed (the table key is the "
                        "service name)" % (path, where))
        services[name] = _check_config_table(path, table, base, where)
    if services and "name" in defaults:
        raise Error("config: %s: name is not allowed next to [service.*] tables "
                    "(the table key is the service name)" % path)
    return defaults, services


def _is_tty(stream):
    try:
        return bool(stream and stream.isatty())
    except Exception:  # closed stream, no isatty, ...
        return False


def choose_service(names, stdin=None, out=None):
    """Ask which of names to use. Only when both stdin and the prompt stream
    are consoles; anywhere else fail at once, never block. Accepts a number or
    an exact name."""
    stdin = sys.stdin if stdin is None else stdin
    out = sys.stderr if out is None else out
    refused = Error("config: several services in the file, select one with "
                    "--name: %s" % ", ".join(names))
    if not (_is_tty(stdin) and _is_tty(out)):
        raise refused
    while True:
        out.write("Services:\n")
        for i, n in enumerate(names, 1):
            out.write("  %d) %s\n" % (i, n))
        out.write("Select a service (number or name): ")
        out.flush()
        line = stdin.readline()  # Ctrl+C propagates; main() exits cleanly
        if not line:
            out.write("\n")
            raise refused
        answer = line.strip()
        if answer in names:
            return answer
        if answer.isdigit() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1]
        out.write("Invalid choice: %r\n" % answer)


def select_service(services, name, choose=choose_service):
    """Pick the section to use: name if given, the only one, else ask."""
    names = sorted(services)
    if name:
        if name not in services:
            raise Error("config: no [service.%s] in the file (available: %s)"
                        % (name, ", ".join(names)))
        return name
    if len(names) == 1:
        return names[0]
    return choose(names)


def parse_launch_flags(fs, args, choose=choose_service):
    """Parse args, merge in the --config file (command line wins) and build a
    Config. With [service.<name>] tables, choose(names) picks one when --name
    is not given."""
    fs.add("config", "str", "", "TOML file with parameters (command line overrides it)")
    try:
        rest = fs.parse(args)
    except HelpRequested:
        print(USAGE)
        raise ExitCode(0)
    file_app_args = None
    if fs.values["config"]:
        merged, services = load_config_file(fs.values["config"])
        if services:
            if "name" in fs.seen and not fs.values["name"]:
                raise UsageError("--name must not be empty")
            name = select_service(services, fs.values["name"], choose)
            merged = dict(merged)
            merged.update(services[name])  # lists replace, not append
            merged["name"] = name
        for key, val in merged.items():
            if key == "app-args":
                file_app_args = val
            elif key in fs.values:  # install-only keys are ignored by "run"
                fs.set_default(key, val)
    c = config_from_flags(fs, rest, args)
    if file_app_args is not None and not fs.separator:
        c.app_args = list(file_app_args)
    return c


def config_from_flags(fs, rest, args):
    """Build a Config from a parsed FlagSet. rest is what fs.parse returned
    for args. Application arguments are only valid after an explicit "--"."""
    v = fs.values
    c = Config(
        name=v["name"], jar=v["jar"], java=v["java"], workdir=v["workdir"],
        log_dir=v["log-dir"],
        stop_timeout=v["stop-timeout"], startup_window=v["startup-window"],
        started_pattern=v["started-pattern"],
        jvm_opts=list(v["jvm-opt"]), env_file=v["env-file"], app_yml=v["app-yml"],
    )
    n = len(rest)
    if n:
        # The parser consumed the "--"; check that it sat right in front of
        # what is left, so a stray positional before it is still an error.
        i = len(args) - n - 1
        if i < 0 or args[i] != "--":
            raise UsageError(
                "unexpected argument %r (application arguments go after --)" % rest[0])
        c.app_args = list(rest)
    return c


def parse_args(args):
    """Inverse of Config.args. Prints nothing; the error says what was wrong."""
    fs = FlagSet()
    add_launch_flags(fs)
    try:
        rest = fs.parse(args)
    except HelpRequested:
        raise FlagError("help requested")
    return config_from_flags(fs, rest, args)


def resolve_java(explicit):
    """An absolute path to java: the explicit one if given, else
    %JAVA_HOME%\\bin\\java.exe, else java on PATH."""
    if explicit:
        p = os.path.abspath(explicit)
        try:
            os.stat(p)
        except OSError as e:
            raise Error("java: %s" % e)
        if os.path.isdir(p):
            raise Error("java: %s is a directory, expected java.exe" % p)
        return p
    home = os.environ.get("JAVA_HOME")
    if home:
        p = os.path.join(home, "bin", "java.exe")
        if os.path.isfile(p):
            return os.path.abspath(p)
    p = shutil.which("java")
    if not p:
        raise Error("java not found: use --java, set JAVA_HOME, or add java to PATH")
    return os.path.abspath(p)


def resolve_python(explicit):
    """An absolute path to python.exe: the explicit one, else the interpreter
    running this script."""
    p = explicit
    if not p:
        p = sys.executable
        # In a venv, sys.executable is a launcher that starts the base
        # interpreter as a child; the SCM can't talk to that child.
        if sys.prefix != sys.base_prefix:
            p = getattr(sys, "_base_executable", "") or ""
            if not p or os.path.normcase(os.path.dirname(os.path.abspath(p))) == \
                    os.path.normcase(os.path.dirname(os.path.abspath(sys.executable))):
                raise Error("python: running in a virtual environment; pass --python "
                            "with the path of the base python.exe")
    if not p:
        raise Error("python: cannot tell which interpreter to use, pass --python")
    p = os.path.abspath(p)
    if not os.path.isfile(p):
        raise Error("python: %s does not exist or is not a file" % p)
    return p


# ---------------------------------------------------------------- command line


def escape_arg(s):
    """Quote s using the rules of CommandLineToArgvW (the same as Go's
    syscall.EscapeArg)."""
    if s == "":
        return '""'
    needs_backslash = '"' in s or "\\" in s
    has_space = " " in s or "\t" in s
    if not needs_backslash and not has_space:
        return s
    if not needs_backslash:
        return '"' + s + '"'

    b = []
    if has_space:
        b.append('"')
    slashes = 0
    for c in s:
        if c == "\\":
            slashes += 1
        elif c == '"':
            b.append("\\" * slashes)
            b.append("\\")
            slashes = 0
        else:
            slashes = 0
        b.append(c)
    if has_space:
        b.append("\\" * slashes)
        b.append('"')
    return "".join(b)


def split_command_line(s):
    """Split a Windows command line into arguments using the
    CommandLineToArgvW rules: backslashes are literal unless they precede a
    double quote, and double quotes group."""
    args = []
    cur = []
    in_arg = False
    in_quote = False
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\":
            n = 0
            while i < len(s) and s[i] == "\\":
                n += 1
                i += 1
            if i < len(s) and s[i] == '"':
                cur.append("\\" * (n // 2))
                if n % 2 == 1:
                    cur.append('"')
                else:
                    in_quote = not in_quote
            else:
                cur.append("\\" * n)
                i -= 1
            in_arg = True
        elif c == '"':
            in_quote = not in_quote
            in_arg = True
        elif c in " \t" and not in_quote:
            if in_arg:
                args.append("".join(cur))
                cur = []
                in_arg = False
        else:
            cur.append(c)
            in_arg = True
        i += 1
    if in_arg:
        args.append("".join(cur))
    return args


def binary_path(python, script, c):
    """The service's binary path: every element escaped, joined with spaces."""
    argv = [python, "-I", script, "run"] + c.args()
    return " ".join(escape_arg(a) for a in argv)


def parse_binary_path(cmdline):
    """Read a service binary path back into (python, script, Config). Raises
    NotOurs unless it looks like `<python> -I <...pyjacket.py> run ...`."""
    argv = split_command_line(cmdline)
    if (len(argv) < 4 or argv[1] != "-I" or argv[3] != "run"
            or not argv[2].lower().endswith("pyjacket.py")):
        raise NotOurs("not a pyjacket service")
    try:
        c = parse_args(argv[4:])
    except UsageError as e:
        raise NotOurs("not a pyjacket service: %s" % e)
    if not c.name or not c.jar:
        raise NotOurs("not a pyjacket service")
    return argv[0], argv[2], c


def under_user_profiles(path, userprofile):
    """True if path is inside the directory that holds the user profiles
    (the parent of userprofile, e.g. C:\\Users). Windows path rules on any OS."""
    import ntpath

    if not path or not userprofile:
        return False
    root = ntpath.dirname(ntpath.normpath(userprofile))
    if ntpath.dirname(root) == root:
        # The profile sits directly in a drive root. Don't call the whole
        # drive a user profile.
        root = ntpath.normpath(userprofile)
    root = ntpath.normcase(root).rstrip("\\") + "\\"
    return ntpath.normcase(ntpath.normpath(path)).startswith(root)


# ---------------------------------------------------------------- rotate


def _open_log(path, truncate):
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
    if truncate:
        flags |= os.O_TRUNC
    fd = os.open(path, flags, 0o644)
    return os.fdopen(fd, "ab", 0)


class RotatingWriter:
    """Appends to a file. When a write would take the file past max_size
    bytes, the file is renamed to <path>.1 (replacing any earlier backup) and a
    fresh file is started. When the writer is created, an existing file is
    rotated only if it is already over the cap; otherwise it is appended to,
    so a crash loop doesn't wipe the evidence.

    write() never fails because of a rotation or open error. The chunk is
    dropped and the file is reopened on a later write (at most every few
    seconds), so the process feeding the writer keeps running. write() only
    fails after close().

    Safe for concurrent use.
    """

    def __init__(self, path, max_size, rename=None, opener=None, now=None):
        if max_size <= 0:
            raise ValueError("rotate: invalid max size %d" % max_size)
        self._path = path
        self._max = max_size
        self._rename = rename or os.replace
        self._open = opener or _open_log  # opener(path, truncate) -> file
        self._now = now or time.monotonic
        self._lock = threading.Lock()
        self._f = None
        self._size = 0
        self._closed = False
        self._last_try = None
        self._reopen()
        if self._size > max_size:
            self._rotate()

    def write(self, p):
        with self._lock:
            if self._closed:
                raise ValueError("write to closed log")
            n = len(p)
            if self._f is None:
                if self._last_try is not None and self._now() - self._last_try < RETRY_INTERVAL:
                    return n
                try:
                    self._reopen()
                except OSError:
                    return n
            if self._size > 0 and self._size + n > self._max:
                try:
                    self._rotate()
                except OSError:
                    return n
            try:
                self._f.write(p)
                self._size += n
            except (OSError, ValueError):
                try:
                    self._f.close()
                except (OSError, ValueError):
                    pass
                self._f = None
                self._last_try = self._now()
            return n

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._f is not None:
                try:
                    self._f.close()
                finally:
                    self._f = None

    def _reopen(self):
        """Open the file for appending and record its size. On failure the
        retry timer starts and the error is raised."""
        try:
            f = self._open(self._path, False)
        except OSError:
            self._f = None
            self._last_try = self._now()
            raise
        try:
            size = os.fstat(f.fileno()).st_size
        except (OSError, ValueError, AttributeError):
            size = 0
        self._f, self._size = f, size

    def _rotate(self):
        """Close the current file, move it to <path>.1 and open a new one. If
        the rename fails the file is truncated instead, so the cap still
        holds. On failure self._f is None and the retry timer is running."""
        if self._f is not None:
            try:
                self._f.close()
            except (OSError, ValueError):
                pass
            self._f = None
        truncate = False
        try:
            self._rename(self._path, self._path + ".1")
        except FileNotFoundError:
            pass
        except OSError:
            truncate = True
        try:
            f = self._open(self._path, truncate)
        except OSError:
            self._last_try = self._now()
            raise
        self._f, self._size = f, 0


# ---------------------------------------------------------------- lifecycle

_IDLE, _STARTUP, _RUNNING, _STOPPING, _DONE = range(5)


def rfc3339(dt):
    if dt.utcoffset() == timedelta(0):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.isoformat(timespec="seconds")


def _now():
    return datetime.now(timezone.utc).astimezone()


def _after(delay, fn):
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()
    return t.cancel


class Ring:
    """Keeps the last RING_SIZE bytes written to it."""

    def __init__(self):
        self.buf = bytearray()
        self.wrapped = False  # the buffer has been full at some point

    def write(self, p):
        self.buf += p
        if len(self.buf) >= RING_SIZE:
            self.wrapped = True
            del self.buf[:len(self.buf) - RING_SIZE]

    def dump(self):
        """The buffered bytes, oldest first, always ending in a newline. If
        the buffer has been full, the start is cut to the first line boundary
        so the text doesn't begin mid-line."""
        out = bytes(self.buf)
        if self.wrapped:
            i = out.find(b"\n")
            if i >= 0:
                out = out[i + 1:]
        if out and out[-1:] != b"\n":
            out += b"\n"
        return out

    def reset(self):
        self.buf = bytearray()
        self.wrapped = False


class LifecycleWriter:
    """Decides which of the JVM's console output reaches the log file.
    Applications log to their own files, so the console matters at two
    moments only: startup (before the application's logging is up) and
    shutdown.

    Phases:
      startup   from starting() until the window elapses, or until a line
                matches the started pattern, if there is one: output is
                written through.
      running   nothing is written; the last 64 KB are kept in memory.
      stopping  after stop_requested(): output is written through until exit.

    If the JVM exits without being asked, the in-memory tail is written out
    before the exit marker.

    Safe for concurrent use: the output pump thread calls write() while the
    service thread switches phases. write() never fails.
    """

    def __init__(self, dst, window, now=None, after_func=None, pattern=None, warn=None):
        self._dst = dst
        self._window = window
        self._pattern = re.compile(pattern) if pattern else None
        self._warn = warn  # called with a message when the pattern was not seen
        self._line_buf = bytearray()  # the unfinished last line, while matching
        self._skip = False  # discarding the rest of an over-long line
        self._t0 = None
        self._now = now or _now
        self._after = after_func or _after
        self._lock = threading.Lock()
        self._at_line = True  # the last byte written to dst was "\n" (or nothing was)
        self._phase = _IDLE
        self._cancel = None
        self._ring = Ring()

    def starting(self, banner=None):
        """Write the start marker and begin the startup phase. The end of the
        window is driven by a timer, so the "output suppressed" marker appears
        even if the JVM is silent at that moment. banner, if given, is
        written as a marker line before the start marker."""
        with self._lock:
            self._t0 = self._now()
            if banner:
                self._marker("%s", banner)
            self._marker("JVM starting %s", rfc3339(self._t0))
            if self._window <= 0:
                self._phase = _RUNNING
                return
            self._phase = _STARTUP
            self._cancel = self._after(self._window, self._end_startup)

    def _end_startup(self):
        with self._lock:
            if self._phase != _STARTUP:
                return
            self._phase = _RUNNING
            self._line_buf = bytearray()
            self._marker("startup window (%s) over, console output suppressed until shutdown",
                         format_duration(self._window))
            warn = self._warn if self._pattern is not None else None
        # Outside the lock: the Event Log call must not hold up write().
        if warn is not None:
            try:
                warn("start pattern not seen within %s" % format_duration(self._window))
            except Exception:
                pass

    def write(self, p):
        with self._lock:
            if self._phase == _STARTUP:
                n = self._scan(p) if self._pattern is not None else -1
                if n < 0:
                    self._raw(p)
                else:
                    # Up to and including the matching line, then the marker;
                    # the rest of the chunk is already running-phase output.
                    self._raw(p[:n])
                    self._cancel_timer()
                    self._phase = _RUNNING
                    self._line_buf = bytearray()
                    elapsed = (self._now() - self._t0).total_seconds()
                    self._marker("application started after %s (matched started-pattern)",
                                 format_duration(round(max(elapsed, 0.0), 1)))
                    self._ring.write(p[n:])
            elif self._phase == _STOPPING:
                self._raw(p)
            elif self._phase == _RUNNING:
                self._ring.write(p)
        return len(p)

    def _test(self, line):
        text = line.decode("utf-8", errors="replace").rstrip("\r")
        return self._pattern.search(text) is not None

    def _scan(self, p):
        """Feed output to the line matcher. Returns the offset in p just past
        the matching line's newline, or len(p) if an over-long unfinished line
        matches, or -1. Only complete lines are matched; an unfinished line is
        kept (at most LINE_CAP bytes). A longer line is matched on its first
        LINE_CAP bytes and the rest of it is discarded up to its newline."""
        buf = self._line_buf
        pos = 0
        while True:
            i = p.find(b"\n", pos)
            if i < 0:
                break
            if self._skip:
                self._skip = False
            else:
                line = bytes(buf) + p[pos:i]
                buf.clear()
                if self._test(line[:LINE_CAP]):
                    return i + 1
            pos = i + 1
        if not self._skip:
            buf += p[pos:]
            if len(buf) > LINE_CAP:
                line = bytes(buf[:LINE_CAP])
                buf.clear()
                self._skip = True
                if self._test(line):
                    return len(p)
        return -1

    def stop_requested(self):
        """Mark the start of a requested shutdown. From here on output is
        written through. The in-memory tail is dropped."""
        with self._lock:
            if self._phase in (_DONE, _STOPPING):
                return
            self._cancel_timer()
            self._phase = _STOPPING
            self._line_buf = bytearray()
            self._ring.reset()
            self._marker("stop requested %s", rfc3339(self._now()))

    def exited(self, desc, unexpected):
        """Record the end of the JVM. desc is the exit description, such as
        "exit code 3". Call it after the process has been waited for, so all
        of its output has been written. For an unexpected exit the tail of the
        console output is written first."""
        with self._lock:
            was = self._phase
            self._cancel_timer()
            self._phase = _DONE
            if unexpected:
                if was == _RUNNING:
                    tail = self._ring.dump()
                    self._marker("JVM exited unexpectedly, last %d bytes of console output:",
                                 len(tail))
                    self._raw(tail)
                elif was == _STARTUP:
                    # Everything the JVM printed is already in the file.
                    self._marker("JVM exited unexpectedly during the startup window, "
                                 "console output above")
            self._marker("JVM exited, %s", desc)
            self._ring.reset()

    def close(self):
        """Cancel the timer without writing anything."""
        with self._lock:
            self._cancel_timer()
            self._phase = _DONE

    def _cancel_timer(self):
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    def _raw(self, p):
        """Write to dst and remember whether the output ends on a line
        boundary."""
        if not p:
            return
        try:
            self._dst.write(p)
        except Exception:
            pass
        self._at_line = p[-1:] == b"\n"

    def _marker(self, fmt, *args):
        """Write a marker line on a line of its own, even if the output so far
        ends in the middle of a line."""
        line = "--- pyjacket: " + (fmt % args) + " ---\n"
        if not self._at_line:
            line = "\n" + line
        self._raw(line.encode("utf-8"))


# ---------------------------------------------------------------- loggers


class NopLogger:
    def infof(self, fmt, *args):
        pass

    def warnf(self, fmt, *args):
        pass

    def errorf(self, fmt, *args):
        pass


class StderrLogger:
    """Timestamped lines on a stream."""

    def __init__(self, stream):
        self._stream = stream

    def _line(self, prefix, fmt, args):
        ts = datetime.now().strftime("%Y/%m/%d %H:%M:%S.%f")
        try:
            self._stream.write("%s %s%s\n" % (ts, prefix, fmt % args if args else fmt))
            self._stream.flush()
        except (OSError, ValueError):
            pass

    def infof(self, fmt, *args):
        self._line("", fmt, args)

    def warnf(self, fmt, *args):
        self._line("warning: ", fmt, args)

    def errorf(self, fmt, *args):
        self._line("error: ", fmt, args)


# Event IDs are fixed; the message text carries the detail.
EVENT_INFO = 1
EVENT_ERROR = 2
EVENT_WARNING = 3
EVENTLOG_ERROR_TYPE = 1
EVENTLOG_WARNING_TYPE = 2
EVENTLOG_INFORMATION_TYPE = 4


class EventLogger:
    def __init__(self, handle):
        self._h = handle

    def _report(self, etype, event_id, msg):
        W = _win()
        try:
            strings = (ctypes.c_wchar_p * 1)(msg[:30000])
            W.advapi.ReportEventW(self._h, etype, 0, event_id, None, 1, 0, strings, None)
        except Exception:
            pass

    def infof(self, fmt, *args):
        self._report(EVENTLOG_INFORMATION_TYPE, EVENT_INFO, fmt % args if args else fmt)

    def warnf(self, fmt, *args):
        self._report(EVENTLOG_WARNING_TYPE, EVENT_WARNING, fmt % args if args else fmt)

    def errorf(self, fmt, *args):
        self._report(EVENTLOG_ERROR_TYPE, EVENT_ERROR, fmt % args if args else fmt)


def open_event_log(source):
    """Open the event log source. If that fails it returns a logger that
    discards everything instead of an error, so logging problems never stop
    the service. (Windows doesn't fail for an unregistered source; events then
    land in the Application log with a generic message.)"""
    if not source:
        return NopLogger(), (lambda: None)
    try:
        W = _win()
        h = W.advapi.RegisterEventSourceW(None, source)
        if not h:
            return NopLogger(), (lambda: None)
    except Exception:
        return NopLogger(), (lambda: None)
    return EventLogger(h), (lambda: W.advapi.DeregisterEventSource(h))


# ---------------------------------------------------------------- Windows bindings

SERVICE_WIN32_OWN_PROCESS = 0x10
SERVICE_AUTO_START = 2
SERVICE_DEMAND_START = 3
SERVICE_DISABLED = 4
SERVICE_ERROR_NORMAL = 1
SC_MANAGER_ALL_ACCESS = 0xF003F
SERVICE_ALL_ACCESS = 0xF01FF

SERVICE_STOPPED = 1
SERVICE_START_PENDING = 2
SERVICE_STOP_PENDING = 3
SERVICE_RUNNING = 4
SERVICE_CONTINUE_PENDING = 5
SERVICE_PAUSE_PENDING = 6
SERVICE_PAUSED = 7

SERVICE_ACCEPT_STOP = 0x1
SERVICE_ACCEPT_SHUTDOWN = 0x4
SERVICE_ACCEPT_PRESHUTDOWN = 0x100
SERVICE_CONTROL_STOP = 1
SERVICE_CONTROL_INTERROGATE = 4
SERVICE_CONTROL_SHUTDOWN = 5
SERVICE_CONTROL_PRESHUTDOWN = 0xF

SERVICE_CONFIG_DESCRIPTION = 1
SERVICE_CONFIG_FAILURE_ACTIONS = 2
SERVICE_CONFIG_DELAYED_AUTO_START_INFO = 3
SERVICE_CONFIG_FAILURE_ACTIONS_FLAG = 4
SERVICE_CONFIG_PRESHUTDOWN_INFO = 7
SC_ACTION_NONE = 0
SC_ACTION_RESTART = 1
SC_STATUS_PROCESS_INFO = 0

ERROR_ACCESS_DENIED = 5
ERROR_CALL_NOT_IMPLEMENTED = 120
ERROR_INSUFFICIENT_BUFFER = 122
ERROR_SERVICE_DOES_NOT_EXIST = 1060
ERROR_SERVICE_NOT_ACTIVE = 1062
ERROR_FAILED_SERVICE_CONTROLLER_CONNECT = 1063
ERROR_SERVICE_SPECIFIC_ERROR = 1066
ERROR_SERVICE_MARKED_FOR_DELETE = 1072
ERROR_SERVICE_EXISTS = 1073

CREATE_NEW_CONSOLE = 0x10
STARTF_USESHOWWINDOW = 0x1
SW_HIDE = 0
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JobObjectExtendedLimitInformation = 9
CTRL_C_EVENT = 0

EVENT_LOG_KEY = r"SYSTEM\CurrentControlSet\Services\EventLog\Application"
EVENT_MESSAGE_FILE = r"%SystemRoot%\System32\EventCreate.exe"

_W = None


class WinErr(Error):
    def __init__(self, code, what):
        self.code = code
        try:
            text = ctypes.FormatError(code).strip()
        except Exception:
            text = "error %d" % code
        Error.__init__(self, "%s: %s" % (what, text))


def _win():
    """Load the Windows API on first use. Raises Error off Windows."""
    global _W
    if _W is not None:
        return _W
    if sys.platform != "win32":
        raise Error("pyjacket only runs on Windows")
    from ctypes import wintypes as w

    ns = types.SimpleNamespace()
    ns.w = w

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", w.DWORD),
            ("dwCurrentState", w.DWORD),
            ("dwControlsAccepted", w.DWORD),
            ("dwWin32ExitCode", w.DWORD),
            ("dwServiceSpecificExitCode", w.DWORD),
            ("dwCheckPoint", w.DWORD),
            ("dwWaitHint", w.DWORD),
        ]

    class SERVICE_STATUS_PROCESS(ctypes.Structure):
        _fields_ = SERVICE_STATUS._fields_ + [
            ("dwProcessId", w.DWORD),
            ("dwServiceFlags", w.DWORD),
        ]

    class QUERY_SERVICE_CONFIGW(ctypes.Structure):
        _fields_ = [
            ("dwServiceType", w.DWORD),
            ("dwStartType", w.DWORD),
            ("dwErrorControl", w.DWORD),
            ("lpBinaryPathName", w.LPWSTR),
            ("lpLoadOrderGroup", w.LPWSTR),
            ("dwTagId", w.DWORD),
            ("lpDependencies", w.LPWSTR),
            ("lpServiceStartName", w.LPWSTR),
            ("lpDisplayName", w.LPWSTR),
        ]

    class SC_ACTION(ctypes.Structure):
        _fields_ = [("Type", w.DWORD), ("Delay", w.DWORD)]

    class SERVICE_FAILURE_ACTIONSW(ctypes.Structure):
        _fields_ = [
            ("dwResetPeriod", w.DWORD),
            ("lpRebootMsg", w.LPWSTR),
            ("lpCommand", w.LPWSTR),
            ("cActions", w.DWORD),
            ("lpsaActions", ctypes.POINTER(SC_ACTION)),
        ]

    class SERVICE_DESCRIPTIONW(ctypes.Structure):
        _fields_ = [("lpDescription", w.LPWSTR)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", w.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", w.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", w.DWORD),
            ("SchedulingClass", w.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    SERVICE_MAIN = ctypes.WINFUNCTYPE(None, w.DWORD, ctypes.POINTER(w.LPWSTR))
    HANDLER_EX = ctypes.WINFUNCTYPE(w.DWORD, w.DWORD, w.DWORD, w.LPVOID, w.LPVOID)

    class SERVICE_TABLE_ENTRY(ctypes.Structure):
        _fields_ = [("lpServiceName", w.LPWSTR), ("lpServiceProc", SERVICE_MAIN)]

    for cls in (SERVICE_STATUS, SERVICE_STATUS_PROCESS, QUERY_SERVICE_CONFIGW, SC_ACTION,
                SERVICE_FAILURE_ACTIONSW, SERVICE_DESCRIPTIONW,
                JOBOBJECT_EXTENDED_LIMIT_INFORMATION, SERVICE_TABLE_ENTRY):
        setattr(ns, cls.__name__, cls)
    # WINFUNCTYPE classes are all named "WinFunctionType"; set them by hand.
    ns.SERVICE_MAIN = SERVICE_MAIN
    ns.HANDLER_EX = HANDLER_EX

    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    P = ctypes.POINTER
    sigs = [
        (a.StartServiceCtrlDispatcherW, [P(SERVICE_TABLE_ENTRY)], w.BOOL),
        (a.RegisterServiceCtrlHandlerExW, [w.LPCWSTR, HANDLER_EX, w.LPVOID], w.HANDLE),
        (a.SetServiceStatus, [w.HANDLE, P(SERVICE_STATUS)], w.BOOL),
        (a.OpenSCManagerW, [w.LPCWSTR, w.LPCWSTR, w.DWORD], w.HANDLE),
        (a.CreateServiceW, [w.HANDLE, w.LPCWSTR, w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD,
                            w.DWORD, w.LPCWSTR, w.LPCWSTR, w.LPDWORD, w.LPCWSTR,
                            w.LPCWSTR, w.LPCWSTR], w.HANDLE),
        (a.OpenServiceW, [w.HANDLE, w.LPCWSTR, w.DWORD], w.HANDLE),
        (a.DeleteService, [w.HANDLE], w.BOOL),
        (a.CloseServiceHandle, [w.HANDLE], w.BOOL),
        (a.StartServiceW, [w.HANDLE, w.DWORD, w.LPVOID], w.BOOL),
        (a.ControlService, [w.HANDLE, w.DWORD, P(SERVICE_STATUS)], w.BOOL),
        (a.QueryServiceStatusEx, [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPDWORD], w.BOOL),
        (a.QueryServiceConfigW, [w.HANDLE, w.LPVOID, w.DWORD, w.LPDWORD], w.BOOL),
        (a.QueryServiceConfig2W, [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPDWORD], w.BOOL),
        (a.ChangeServiceConfig2W, [w.HANDLE, w.DWORD, w.LPVOID], w.BOOL),
        (a.RegisterEventSourceW, [w.LPCWSTR, w.LPCWSTR], w.HANDLE),
        (a.DeregisterEventSource, [w.HANDLE], w.BOOL),
        (a.ReportEventW, [w.HANDLE, w.WORD, w.WORD, w.DWORD, w.LPVOID, w.WORD, w.DWORD,
                          P(w.LPCWSTR), w.LPVOID], w.BOOL),
        (k.CreateJobObjectW, [w.LPVOID, w.LPCWSTR], w.HANDLE),
        (k.SetInformationJobObject, [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
        (k.AssignProcessToJobObject, [w.HANDLE, w.HANDLE], w.BOOL),
        (k.GetCurrentProcess, [], w.HANDLE),
        (k.FreeConsole, [], w.BOOL),
        (k.AttachConsole, [w.DWORD], w.BOOL),
        (k.SetConsoleCtrlHandler, [w.LPVOID, w.BOOL], w.BOOL),
        (k.GenerateConsoleCtrlEvent, [w.DWORD, w.DWORD], w.BOOL),
    ]
    for fn, argtypes, restype in sigs:
        fn.argtypes, fn.restype = argtypes, restype
    ns.advapi, ns.kernel = a, k
    _W = ns
    return ns


def _check(ok, what):
    if not ok:
        raise WinErr(ctypes.get_last_error(), what)
    return ok


# ---------------------------------------------------------------- JVM


def kill_children_on_exit():
    """Put this process into a job object that kills every member when its
    last handle closes, i.e. when the wrapper exits or dies. Child processes
    join the job automatically, so the JVM can't be orphaned.

    The handle is deliberately never closed."""
    W = _win()
    job = _check(W.kernel.CreateJobObjectW(None, None), "CreateJobObject")
    info = W.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    _check(W.kernel.SetInformationJobObject(
        job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)),
        "SetInformationJobObject")
    _check(W.kernel.AssignProcessToJobObject(job, W.kernel.GetCurrentProcess()),
           "AssignProcessToJobObject")


def set_ignore_ctrl_c(ignore):
    """SetConsoleCtrlHandler(NULL, ignore). The setting is per process and
    inherited by child processes created afterwards."""
    W = _win()
    _check(W.kernel.SetConsoleCtrlHandler(None, 1 if ignore else 0),
           "SetConsoleCtrlHandler(NULL, %s)" % bool(ignore))


def send_ctrl_c(pid):
    """Deliver CTRL_C_EVENT to every process attached to pid's console. The
    JVM turns that into an orderly shutdown and runs its shutdown hooks.

    CTRL_BREAK_EVENT would be easier to target, but HotSpot treats it as
    "print a thread dump", not "shut down"."""
    W = _win()
    # A process can be attached to one console at most. Services start
    # without one, but don't rely on it.
    W.kernel.FreeConsole()
    _check(W.kernel.AttachConsole(pid), "AttachConsole(%d)" % pid)
    try:
        # We're on that console now too, so ignore Ctrl+C ourselves. Never
        # undo this: the event arrives asynchronously, and re-enabling it
        # would race with delivery and take the wrapper down.
        set_ignore_ctrl_c(True)
        _check(W.kernel.GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0), "GenerateConsoleCtrlEvent")
    finally:
        W.kernel.FreeConsole()


class Jvm:
    """A running java process.

    out is where console output goes (an object with write(bytes)); None
    means the JVM inherits our stdout and stderr. own_console gives the JVM a
    hidden console of its own: a service has no console, and Ctrl+C can only
    be delivered through one.

    done is set once the process has ended and its output is drained. If
    something else inherited the output pipe, we stop waiting for it a few
    seconds after the JVM is gone.
    """

    def __init__(self, cfg, out, own_console, on_exit=None):
        kwargs = {}
        if own_console:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= STARTF_USESHOWWINDOW
            si.wShowWindow = SW_HIDE
            # Not CREATE_NEW_PROCESS_GROUP: that disables Ctrl+C in the child.
            kwargs["creationflags"] = CREATE_NEW_CONSOLE
            kwargs["startupinfo"] = si
        if out is not None:
            kwargs["stdout"] = subprocess.PIPE
            kwargs["stderr"] = subprocess.STDOUT
        self.proc = subprocess.Popen(
            [cfg.java] + cfg.command(), cwd=cfg.workdir, stdin=subprocess.DEVNULL,
            bufsize=0, **kwargs)
        self.pid = self.proc.pid
        self.done = threading.Event()
        self._on_exit = on_exit
        self._pipe_held = False
        self._pump = None
        if out is not None:
            self._pump = threading.Thread(target=self._copy, args=(out,), daemon=True)
            self._pump.start()
        threading.Thread(target=self._wait, daemon=True).start()

    def _copy(self, out):
        try:
            while True:
                b = self.proc.stdout.read(65536)
                if not b:
                    break
                out.write(b)
        except (OSError, ValueError):
            pass

    def _wait(self):
        self.proc.wait()
        if self._pump is not None:
            self._pump.join(PIPE_WAIT)
            self._pipe_held = self._pump.is_alive()
        self.done.set()
        if self._on_exit is not None:
            self._on_exit()

    def kill(self):
        try:
            self.proc.kill()
        except OSError:
            pass

    def exit(self):
        """How the JVM ended: (code, text). The code comes from the process,
        so a clean exit is not reported as a failure just because the output
        pipe was held open by someone else; that is noted in the text."""
        code = self.proc.returncode
        if code is None:
            code = 1
        text = "exit code %d" % code
        if self._pipe_held:
            text += " (output pipe still held open by another process)"
        return code, text


# ---------------------------------------------------------------- service host


class NullWriter:
    def write(self, p):
        return len(p)

    def close(self):
        pass


class ServiceHost:
    """Hosts the JVM inside a Windows service."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.log = NopLogger()
        self._close_log = lambda: None
        self.handle = None
        self.events = queue.Queue()
        self._lock = threading.Lock()
        self._status = None
        # Keep the ctypes callbacks alive for as long as the host lives.
        self._cb_main = None
        self._cb_handler = None

    def run(self):
        """Hand control to the SCM dispatcher. Returns True when the service
        has stopped, False if we weren't started by the SCM."""
        W = _win()
        self._cb_main = W.SERVICE_MAIN(self._service_main)
        table = (W.SERVICE_TABLE_ENTRY * 2)(
            W.SERVICE_TABLE_ENTRY(self.cfg.name, self._cb_main), W.SERVICE_TABLE_ENTRY())
        if not W.advapi.StartServiceCtrlDispatcherW(table):
            err = ctypes.get_last_error()
            if err == ERROR_FAILED_SERVICE_CONTROLLER_CONNECT:
                return False
            raise WinErr(err, "StartServiceCtrlDispatcher")
        return True

    def report(self, state, accepts=0, win32=0, specific=0, checkpoint=0, hint=0):
        W = _win()
        with self._lock:
            s = W.SERVICE_STATUS(
                dwServiceType=SERVICE_WIN32_OWN_PROCESS, dwCurrentState=state,
                dwControlsAccepted=accepts, dwWin32ExitCode=win32,
                dwServiceSpecificExitCode=specific, dwCheckPoint=checkpoint, dwWaitHint=hint)
            self._status = s
            return bool(W.advapi.SetServiceStatus(self.handle, ctypes.byref(s)))

    def _resend(self):
        W = _win()
        with self._lock:
            if self._status is not None:
                W.advapi.SetServiceStatus(self.handle, ctypes.byref(self._status))

    def _handler(self, ctrl, evtype, data, ctx):
        # Runs on the dispatcher thread; must return quickly.
        try:
            if ctrl == SERVICE_CONTROL_INTERROGATE:
                self._resend()
                return 0
            if ctrl in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN,
                        SERVICE_CONTROL_PRESHUTDOWN):
                self.events.put(("ctrl", ctrl))
                return 0
        except BaseException:
            pass
        return ERROR_CALL_NOT_IMPLEMENTED

    def _service_main(self, argc, argv):
        W = _win()
        specific, code = True, 1
        try:
            self.log, self._close_log = open_event_log(self.cfg.name)
            self._cb_handler = W.HANDLER_EX(self._handler)
            self.handle = W.advapi.RegisterServiceCtrlHandlerExW(
                self.cfg.name, self._cb_handler, None)
            if not self.handle:
                self.log.errorf("RegisterServiceCtrlHandlerEx: error %d", ctypes.get_last_error())
                return
            self.report(SERVICE_START_PENDING, checkpoint=1, hint=10000)
            specific, code = self._execute()
        except BaseException:
            self.log.errorf("%s", traceback.format_exc())
        finally:
            if self.handle:
                if specific:
                    self.report(SERVICE_STOPPED, win32=ERROR_SERVICE_SPECIFIC_ERROR,
                                specific=code & 0xFFFFFFFF)
                else:
                    self.report(SERVICE_STOPPED, win32=code)
            self._close_log()

    def _open_output(self):
        """Open <log dir>\\<name>.out.log. The JVM's console output is
        filtered by the lifecycle writer: startup and shutdown output land
        here, which catches what it prints before the application's own
        logging is set up. The size cap is a backstop."""
        path = self.cfg.output_log()
        try:
            w = RotatingWriter(path, MAX_LOG_SIZE)
        except OSError as e:
            self.log.errorf("open %s: %s; JVM output is discarded", path, e)
            return NullWriter()
        return w

    def _execute(self):
        """Returns (service_specific, exit_code)."""
        cfg, log = self.cfg, self.log
        try:
            kill_children_on_exit()
        except Error as e:
            log.errorf("job object: %s", e)
            return True, 1

        # Resolve here, not in the dispatcher, so a missing JAR or java ends
        # up in the event log and in the service's exit code instead of an
        # SCM timeout.
        try:
            cfg.resolve()
        except Error as e:
            log.errorf("%s", e)
            return True, 1

        # "Ignore Ctrl+C" is inherited by children. Make sure the JVM doesn't
        # start with it set.
        try:
            set_ignore_ctrl_c(False)
        except Error as e:
            log.errorf("reset ctrl-c handling: %s", e)

        out = self._open_output()
        try:
            console = LifecycleWriter(out, cfg.startup_window, pattern=cfg.started_pattern,
                                      warn=lambda msg: log.warnf("%s", msg))
            try:
                return self._supervise(console)
            finally:
                console.close()
        finally:
            out.close()

    def _supervise(self, console):
        cfg, log = self.cfg, self.log
        log.infof("%s", banner())
        console.starting(banner())
        try:
            jvm = Jvm(cfg, console, True, on_exit=lambda: self.events.put(("exited", None)))
        except OSError as e:
            console.exited("start failed: %s" % e, False)
            log.errorf("start JVM: %s", e)
            return True, 1
        log.infof("JVM started, pid %d", jvm.pid)

        self.report(SERVICE_RUNNING, accepts=SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN
                    | SERVICE_ACCEPT_PRESHUTDOWN)

        while True:
            kind, ctrl = self.events.get()
            if kind == "exited":
                # Nobody asked the JVM to stop. Report a failure so SCM
                # recovery actions kick in, even if the JVM exited with 0.
                code, desc = jvm.exit()
                console.exited(desc, True)
                log.errorf("JVM exited unexpectedly, %s", desc)
                return True, code or 1
            log.infof("received %s", _ctrl_name(ctrl))
            console.stop_requested()
            self._stop(jvm, console)
            return False, 0

    def _stop(self, jvm, console):
        cfg, log = self.cfg, self.log
        checkpoint = 1
        hint = int((cfg.stop_timeout + PRESHUTDOWN_PAD) * 1000)
        self.report(SERVICE_STOP_PENDING, checkpoint=checkpoint, hint=hint)

        start = time.monotonic()
        try:
            send_ctrl_c(jvm.pid)
        except Error as e:
            log.errorf("send ctrl-c: %s; killing JVM", e)
            jvm.kill()

        deadline = start + cfg.stop_timeout
        next_tick = start + 2.0
        killed = False
        while True:
            wake = next_tick if killed else min(next_tick, deadline)
            try:
                kind, _ = self.events.get(timeout=max(0.0, wake - time.monotonic()))
            except queue.Empty:
                kind = None
            if kind == "exited":
                _, desc = jvm.exit()
                console.exited(desc, False)
                log.infof("JVM exited after %.3fs, %s", time.monotonic() - start, desc)
                return
            now = time.monotonic()
            if now >= next_tick:
                checkpoint += 1
                self.report(SERVICE_STOP_PENDING, checkpoint=checkpoint, hint=hint)
                next_tick = now + 2.0
            if not killed and now >= deadline:
                log.errorf("JVM still running after %s; killing it",
                           format_duration(cfg.stop_timeout))
                jvm.kill()
                killed = True


def _ctrl_name(c):
    return {
        SERVICE_CONTROL_STOP: "stop",
        SERVICE_CONTROL_SHUTDOWN: "shutdown",
        SERVICE_CONTROL_PRESHUTDOWN: "preshutdown",
    }.get(c, "cmd %d" % c)


def run_interactive(cfg, log):
    """For debugging from a terminal. The JVM shares our console, so a Ctrl+C
    in the terminal reaches it directly; we only wait for it. Its output goes
    straight to the terminal. Returns the JVM's exit code."""
    interrupted = threading.Event()
    old = signal.signal(signal.SIGINT, lambda signum, frame: interrupted.set())
    try:
        log.infof("%s", banner())
        jvm = Jvm(cfg, None, False)
        log.infof("JVM started, pid %d (Ctrl+C to stop)", jvm.pid)

        while not jvm.done.is_set() and not interrupted.is_set():
            jvm.done.wait(0.2)
        if jvm.done.is_set():
            code, desc = jvm.exit()
            log.infof("JVM exited, %s", desc)
            return code

        start = time.monotonic()
        log.infof("Ctrl+C, waiting up to %s for the JVM", format_duration(cfg.stop_timeout))
        if jvm.done.wait(cfg.stop_timeout):
            _, desc = jvm.exit()
            log.infof("JVM exited after %.3fs, %s", time.monotonic() - start, desc)
        else:
            log.errorf("JVM still running after %s; killing it", format_duration(cfg.stop_timeout))
            jvm.kill()
            jvm.done.wait()
        return jvm.exit()[0]
    finally:
        signal.signal(signal.SIGINT, old)


# ---------------------------------------------------------------- manage


@dataclasses.dataclass
class InstallOptions:
    launch: Config
    python: str
    script: str
    display_name: str = ""
    description: str = ""
    start_type: str = START_AUTO


def friendly(code, name, what):
    """Rewrite the errors people actually hit."""
    if code == ERROR_ACCESS_DENIED:
        return Error("access denied: run as administrator")
    if code == ERROR_SERVICE_DOES_NOT_EXIST:
        return Error('service "%s" is not installed' % name)
    if code == ERROR_SERVICE_EXISTS:
        return Error('service "%s" already exists' % name)
    if code == ERROR_SERVICE_MARKED_FOR_DELETE:
        return Error('service "%s" is marked for deletion; close any open Services windows '
                     "or reboot, then retry" % name)
    return WinErr(code, what)


class _Handle:
    def __init__(self, h):
        self.h = h

    def close(self):
        if self.h:
            _win().advapi.CloseServiceHandle(self.h)
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _connect():
    W = _win()
    h = W.advapi.OpenSCManagerW(None, None, SC_MANAGER_ALL_ACCESS)
    if not h:
        raise friendly(ctypes.get_last_error(), "", "OpenSCManager")
    return _Handle(h)


def _open(m, name):
    W = _win()
    h = W.advapi.OpenServiceW(m.h, name, SERVICE_ALL_ACCESS)
    if not h:
        raise friendly(ctypes.get_last_error(), name, "OpenService")
    return _Handle(h)


def _query_buf(call):
    """Call a Query* function that wants a buffer, growing it as needed."""
    size = 4096
    while True:
        buf = ctypes.create_string_buffer(size)
        need = _win().w.DWORD()
        if call(buf, size, ctypes.byref(need)):
            return buf
        err = ctypes.get_last_error()
        if err != ERROR_INSUFFICIENT_BUFFER or need.value <= size:
            raise WinErr(err, "query service")
        size = need.value


def _query_status(s):
    W = _win()
    ssp = W.SERVICE_STATUS_PROCESS()
    need = W.w.DWORD()
    _check(W.advapi.QueryServiceStatusEx(
        s.h, SC_STATUS_PROCESS_INFO, ctypes.byref(ssp), ctypes.sizeof(ssp), ctypes.byref(need)),
        "QueryServiceStatusEx")
    return ssp


def _query_config(s):
    """Returns (start_type, delayed, binary_path)."""
    W = _win()
    buf = _query_buf(lambda b, n, need: W.advapi.QueryServiceConfigW(s.h, b, n, need))
    qsc = ctypes.cast(buf, ctypes.POINTER(W.QUERY_SERVICE_CONFIGW)).contents
    start_type, path = qsc.dwStartType, qsc.lpBinaryPathName or ""
    delayed = False
    try:
        buf = _query_buf(lambda b, n, need: W.advapi.QueryServiceConfig2W(
            s.h, SERVICE_CONFIG_DELAYED_AUTO_START_INFO, b, n, need))
        delayed = bool(W.w.DWORD.from_buffer(buf).value)
    except Error:
        pass
    return start_type, delayed, path


def _open_ours(m, name):
    """Open the service and refuse anything that isn't a pyjacket
    registration."""
    s = _open(m, name)
    try:
        parse_binary_path(_query_config(s)[2])
    except Error:
        s.close()
        raise Error("%s is not a pyjacket service" % name)
    return s


def _config2(s, level, struct, what):
    W = _win()
    _check(W.advapi.ChangeServiceConfig2W(s.h, level, ctypes.byref(struct)), what)


def install(o):
    """Register the service. Nothing is left behind on failure."""
    W = _win()
    c = o.launch
    if o.start_type not in (START_AUTO, START_DELAYED, START_MANUAL, ""):
        raise UsageError("invalid start type %r (auto, delayed or manual)" % o.start_type)

    with _connect() as m:
        h = W.advapi.OpenServiceW(m.h, c.name, SERVICE_ALL_ACCESS)
        if h:
            _Handle(h).close()
            raise friendly(ERROR_SERVICE_EXISTS, c.name, "")
        err = ctypes.get_last_error()
        if err != ERROR_SERVICE_DOES_NOT_EXIST:
            raise friendly(err, c.name, "OpenService")

        start = SERVICE_DEMAND_START if o.start_type == START_MANUAL else SERVICE_AUTO_START
        h = W.advapi.CreateServiceW(
            m.h, c.name, o.display_name or c.name, SERVICE_ALL_ACCESS,
            SERVICE_WIN32_OWN_PROCESS, start, SERVICE_ERROR_NORMAL,
            binary_path(o.python, o.script, c), None, None, None, None, None)
        if not h:
            raise friendly(ctypes.get_last_error(), c.name, "CreateService")

        with _Handle(h) as s:
            created_source = False
            try:
                if o.start_type == START_DELAYED:
                    info = W.w.DWORD(1)
                    _config2(s, SERVICE_CONFIG_DELAYED_AUTO_START_INFO, info,
                             "set delayed auto start")
                if o.description:
                    d = W.SERVICE_DESCRIPTIONW(o.description)
                    _config2(s, SERVICE_CONFIG_DESCRIPTION, d, "set description")

                try:
                    state = _source_state(c.name)
                except OSError as e:
                    raise Error("check event source: %s" % e)
                if state == _SOURCE_ABSENT:
                    try:
                        _install_event_source(c.name)
                    except OSError as e:
                        raise Error("register event source: %s" % e)
                    created_source = True
                elif state == _SOURCE_FOREIGN:
                    sys.stderr.write(
                        'warning: event source "%s" already exists and is not ours; leaving it '
                        "alone, wrapper messages may not display correctly\n" % c.name)

                _configure(s, c)
            except BaseException:
                W.advapi.DeleteService(s.h)
                if created_source:
                    _remove_event_source(c.name)
                raise


_SOURCE_ABSENT, _SOURCE_OURS, _SOURCE_FOREIGN = range(3)


def _source_state(name):
    """Look at the event source's registry key. Ours means the message file is
    EventCreate.exe: registered by us or left over from us."""
    import winreg

    try:
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, EVENT_LOG_KEY + "\\" + name, 0,
                           winreg.KEY_QUERY_VALUE)
    except FileNotFoundError:
        return _SOURCE_ABSENT
    with k:
        try:
            # REG_SZ or REG_EXPAND_SZ; the value comes back unexpanded, which
            # is fine since only the file name is compared.
            file, kind = winreg.QueryValueEx(k, "EventMessageFile")
        except OSError:
            return _SOURCE_FOREIGN
    if not isinstance(file, str) or not file.strip().lower().endswith("\\eventcreate.exe"):
        return _SOURCE_FOREIGN
    return _SOURCE_OURS


def _install_event_source(name):
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, EVENT_LOG_KEY + "\\" + name, 0,
                            winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "CustomSource", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "EventMessageFile", 0, winreg.REG_EXPAND_SZ, EVENT_MESSAGE_FILE)
        winreg.SetValueEx(k, "TypesSupported", 0, winreg.REG_DWORD,
                          EVENTLOG_ERROR_TYPE | EVENTLOG_WARNING_TYPE
                          | EVENTLOG_INFORMATION_TYPE)


def _remove_event_source(name):
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, EVENT_LOG_KEY + "\\" + name)
    except OSError:
        pass


def _configure(s, c):
    W = _win()
    ms = int(RESTART_DELAY * 1000)
    # SCM repeats the last action once the list runs out, so end with an
    # explicit "do nothing": after the third failure the service stays down.
    actions = (W.SC_ACTION * 3)(
        W.SC_ACTION(SC_ACTION_RESTART, ms),
        W.SC_ACTION(SC_ACTION_RESTART, ms),
        W.SC_ACTION(SC_ACTION_NONE, 0),
    )
    fa = W.SERVICE_FAILURE_ACTIONSW()
    fa.dwResetPeriod = FAILURE_RESET
    fa.cActions = 3
    fa.lpsaActions = ctypes.cast(actions, ctypes.POINTER(W.SC_ACTION))
    _config2(s, SERVICE_CONFIG_FAILURE_ACTIONS, fa, "set recovery actions")

    # The wrapper reports a JVM crash as a service-specific exit code, not a
    # process crash. Without this flag recovery wouldn't fire.
    _config2(s, SERVICE_CONFIG_FAILURE_ACTIONS_FLAG, W.w.BOOL(1),
             "set recovery on non-crash failures")

    timeout = W.w.DWORD(int((c.stop_timeout + PRESHUTDOWN_PAD) * 1000))
    _config2(s, SERVICE_CONFIG_PRESHUTDOWN_INFO, timeout, "set preshutdown timeout")


def start_service(name):
    """Start the service and wait until it is running."""
    with _connect() as m, _open_ours(m, name) as s:
        return _start(s, name)


def _start(s, name):
    W = _win()
    st = _query_status(s)
    if st.dwCurrentState == SERVICE_RUNNING:
        return "%s is already running" % name
    if st.dwCurrentState == SERVICE_STOP_PENDING:
        _wait_for(s, SERVICE_STOPPED, _stop_stall(s))
    if not W.advapi.StartServiceW(s.h, 0, None):
        raise friendly(ctypes.get_last_error(), name, "StartService")
    _wait_for(s, SERVICE_RUNNING, START_STALL)
    return "%s started" % name


def stop_service(name):
    """Stop the service and wait until it has stopped."""
    with _connect() as m, _open_ours(m, name) as s:
        return _stop(s, name)


def _stop(s, name):
    W = _win()
    st = _query_status(s)
    if st.dwCurrentState == SERVICE_STOPPED:
        return "%s is already stopped" % name
    if st.dwCurrentState != SERVICE_STOP_PENDING:
        ss = W.SERVICE_STATUS()
        if not W.advapi.ControlService(s.h, SERVICE_CONTROL_STOP, ctypes.byref(ss)):
            err = ctypes.get_last_error()
            if err != ERROR_SERVICE_NOT_ACTIVE:
                raise friendly(err, name, "ControlService")
    _wait_for(s, SERVICE_STOPPED, _stop_stall(s))
    return "%s stopped" % name


def restart_service(name):
    """Stop (if running) and start the service."""
    with _connect() as m, _open_ours(m, name) as s:
        _stop(s, name)
        _start(s, name)
        return "%s restarted" % name


def uninstall_service(name):
    """Stop the service if needed, delete it and remove its event source."""
    W = _win()
    with _connect() as m, _open_ours(m, name) as s:
        _stop(s, name)
        if not W.advapi.DeleteService(s.h):
            raise friendly(ctypes.get_last_error(), name, "DeleteService")
    try:
        state = _source_state(name)
    except OSError:
        state = _SOURCE_FOREIGN
    if state != _SOURCE_OURS:
        return "%s uninstalled" % name
    import winreg

    try:
        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, EVENT_LOG_KEY + "\\" + name)
    except OSError as e:
        return "%s uninstalled (event source not removed: %s)" % (name, e)
    return "%s uninstalled" % name


def service_status(name):
    """A plain-text report."""
    with _connect() as m, _open(m, name) as s:
        st = _query_status(s)
        start_type, delayed, path = _query_config(s)

    out = "name:         %s\nstate:        %s\n" % (name, _state_name(st.dwCurrentState))
    if st.dwProcessId:
        out += "pid:          %d\n" % st.dwProcessId
    out += "start:        %s\n" % _start_name(start_type, delayed)

    try:
        python, script, lc = parse_binary_path(path)
    except Error:
        return out + "binary path:  %s\n" % path
    out += "python:       %s\n" % python
    out += "script:       %s\n" % script
    out += "jar:          %s\n" % lc.jar
    out += "java:         %s\n" % lc.java
    out += "workdir:      %s\n" % lc.workdir
    out += "out log:      %s\n" % lc.output_log()
    out += "stop timeout: %s\n" % format_duration(lc.stop_timeout)
    out += "startup log:  %s\n" % format_duration(lc.startup_window)
    if lc.started_pattern:
        out += "start match:  %s\n" % lc.started_pattern
    if lc.env_file:
        out += "env file:     %s\n" % lc.env_file
    if lc.app_yml:
        out += "app yml:      %s\n" % lc.app_yml
    for o in lc.jvm_opts:
        out += "jvm opt:      %s\n" % o
    for a in lc.app_args:
        out += "app arg:      %s\n" % a
    return out


def _stop_stall(s):
    """How long a stop may go without visible progress. It follows the stop
    timeout stored in the registration, plus a margin."""
    try:
        lc = parse_binary_path(_query_config(s)[2])[2]
    except (Error, OSError):
        return 60.0
    return lc.stop_timeout + STOP_MARGIN


def _wait_for(s, want, stall):
    """Poll until the service reaches want. Give up when the service shows no
    progress (state change or new check point) for the longer of stall and the
    service's own wait hint."""
    last_state, last_cp = None, None
    progress = time.monotonic()
    while True:
        st = _query_status(s)
        if st.dwCurrentState == want:
            return
        if want == SERVICE_RUNNING and st.dwCurrentState == SERVICE_STOPPED:
            raise Error("service stopped right after starting (%s); see the event log and the "
                        ".out.log file" % _exit_description(st))
        if st.dwCurrentState != last_state or st.dwCheckPoint != last_cp:
            last_state, last_cp = st.dwCurrentState, st.dwCheckPoint
            progress = time.monotonic()
        limit = max(stall, st.dwWaitHint / 1000.0)
        if time.monotonic() - progress > limit:
            raise Error("timed out waiting for the service to become %s (currently %s)"
                        % (_state_name(want), _state_name(st.dwCurrentState)))
        time.sleep(0.25)


def _exit_description(st):
    if st.dwWin32ExitCode == ERROR_SERVICE_SPECIFIC_ERROR:
        return "exit code %d" % st.dwServiceSpecificExitCode
    return "win32 error %d" % st.dwWin32ExitCode


def _state_name(s):
    names = {
        SERVICE_STOPPED: "stopped",
        SERVICE_START_PENDING: "start pending",
        SERVICE_STOP_PENDING: "stop pending",
        SERVICE_RUNNING: "running",
        SERVICE_CONTINUE_PENDING: "continue pending",
        SERVICE_PAUSE_PENDING: "pause pending",
        SERVICE_PAUSED: "paused",
    }
    return names.get(s, "unknown (%d)" % s)


def _start_name(start_type, delayed):
    if start_type == SERVICE_AUTO_START:
        return "delayed" if delayed else "auto"
    if start_type == SERVICE_DEMAND_START:
        return "manual"
    if start_type == SERVICE_DISABLED:
        return "disabled"
    return "unknown (%d)" % start_type


# ---------------------------------------------------------------- CLI


def _with_name(cmd, args, fn):
    if len(args) != 1 or args[0] == "" or args[0][0] == "-":
        raise UsageError("expected exactly one service name")
    msg = fn(args[0])
    if cmd == "status":
        sys.stdout.write(msg)
    else:
        print(msg)


def _warn_if_in_profile(label, path):
    if under_user_profiles(path, os.environ.get("USERPROFILE", "")):
        sys.stderr.write(
            "warning: %s is inside a user profile: %s\n"
            "         A service account other than yours can't read it. Move it (for Python:\n"
            "         an all-users install), or give that account read and execute access.\n"
            % (label, path))


def cmd_install(args):
    fs = FlagSet()
    add_launch_flags(fs)
    fs.add("display-name", "str", "", "display name (default: the service name)")
    fs.add("description", "str", "", "service description")
    fs.add("start", "str", START_AUTO, "start type: auto, delayed or manual")
    fs.add("python", "str", "", "path to python.exe (default: the running interpreter)")
    c = parse_launch_flags(fs, args)
    if not c.name:
        raise UsageError("--name is required")
    start = fs.values["start"]
    if start not in (START_AUTO, START_DELAYED, START_MANUAL):
        raise UsageError("invalid start type %r (auto, delayed or manual)" % start)
    c.resolve()
    python = resolve_python(fs.values["python"])
    script = os.path.realpath(os.path.abspath(__file__))
    if not os.path.basename(script).lower().endswith("pyjacket.py"):
        raise Error("the script must be named pyjacket.py (it is %s); start, stop and "
                    "uninstall recognize services by that name" % os.path.basename(script))

    _warn_if_in_profile("python.exe", python)
    _warn_if_in_profile("pyjacket.py", script)

    install(InstallOptions(
        launch=c, python=python, script=script, display_name=fs.values["display-name"],
        description=fs.values["description"], start_type=start))
    print("%s installed (start with: pyjacket.py start %s)" % (c.name, c.name))


def _has_console():
    if sys.platform != "win32":
        return True
    try:
        return bool(ctypes.WinDLL("kernel32").GetConsoleWindow())
    except Exception:
        return True


def _report_early_failure(args, text):
    name = ""
    for i, a in enumerate(args):
        if a == "--name" and i + 1 < len(args):
            name = args[i + 1]
        elif a.startswith("--name="):
            name = a[len("--name="):]
    log, close = open_event_log(name or "pyjacket")
    try:
        log.errorf("run: %s", text)
    finally:
        close()


def cmd_run(args):
    """What the service's binary path invokes. Also works from a terminal for
    debugging."""
    try:
        fs = FlagSet()
        add_launch_flags(fs)
        c = parse_launch_flags(fs, args)
        _win()
        # Under the SCM the dispatcher takes over and returns when the service
        # has stopped. From a terminal it fails at once and we run in the
        # foreground.
        host = ServiceHost(c)
        if host.run():
            if not host.handle:
                raise ExitCode(1)  # never got a status handle; already logged
            return
        if not _has_console():
            # Not the SCM and no terminal either, e.g. a venv launcher shim
            # started by the SCM whose child python.exe lands here. Don't run
            # a JVM nobody supervises.
            raise Error("run: not started by the Service Control Manager and no console; "
                        "if python.exe is a venv launcher, reinstall with --python <base python.exe>")
    except (ExitCode, KeyboardInterrupt):
        raise
    except Exception:
        # Under the SCM nobody sees stderr. The event log is the only place
        # a failure before the dispatcher connects can go. From a terminal,
        # stderr is enough.
        if not _has_console():
            _report_early_failure(args, traceback.format_exc())
        raise
    c.resolve()
    kill_children_on_exit()
    code = run_interactive(c, StderrLogger(sys.stderr))
    if code != 0:
        raise ExitCode(code)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    # A service process has no console: Python sets the std streams to None.
    for stream in ("stdout", "stderr"):
        f = getattr(sys, stream)
        if f is None:
            setattr(sys, stream, open(os.devnull, "w"))
        elif hasattr(f, "reconfigure"):
            try:
                f.reconfigure(errors="replace")  # non-ASCII paths on a cp1252 pipe
            except Exception:
                pass
    if not argv:
        sys.stderr.write(USAGE + "\n")
        return 2
    cmd, args = argv[0], argv[1:]

    try:
        if cmd == "install":
            cmd_install(args)
        elif cmd == "run":
            cmd_run(args)
        elif cmd == "start":
            _with_name(cmd, args, start_service)
        elif cmd == "stop":
            _with_name(cmd, args, stop_service)
        elif cmd == "restart":
            _with_name(cmd, args, restart_service)
        elif cmd == "uninstall":
            _with_name(cmd, args, uninstall_service)
        elif cmd == "status":
            _with_name(cmd, args, service_status)
        elif cmd == "version":
            print("pyjacket", VERSION)
            print(license_line())
        elif cmd in ("-h", "--help", "help"):
            print(USAGE)
        else:
            sys.stderr.write("unknown command %r\n\n%s\n" % (cmd, USAGE))
            return 2
    except ExitCode as e:
        return e.code
    except KeyboardInterrupt:
        sys.stderr.write("\npyjacket %s: interrupted\n" % cmd)
        return 130
    except UsageError as e:
        sys.stderr.write("pyjacket %s: %s\n" % (cmd, e))
        return 2
    except Error as e:
        sys.stderr.write("pyjacket %s: %s\n" % (cmd, e))
        return 1
    except OSError as e:
        sys.stderr.write("pyjacket %s: %s\n" % (cmd, e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
