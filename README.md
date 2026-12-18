# pyjacket

Run a JAR as a Windows service, using only the Python standard library.
One Python file, one JAR, nothing else.

pyjacket is a port of [gojacket](https://github.com/fiscma/gojacket) for
machines where an unsigned executable is blocked but `python.exe` is not. The
service binary is `python.exe`; `pyjacket.py` talks to the Service Control
Manager through `ctypes`. No third-party packages, no extra executables.

```
C:\Program Files\pyjacket\
└── pyjacket.py

C:\Services\MyApp\
└── myapp.jar
```

## Invariant

**The wrapper owns the process. The application owns its configuration.**

pyjacket manages the lifecycle of a JVM process through the Windows Service
Control Manager (SCM). It does not interpret the application's configuration:
no logging frameworks, no profiles, no property files, no app-specific
environment variables. It reads nothing at runtime; everything it needs is
stored in the service registration at install time. `--env-file` and
`--app-yml` are opt-in conveniences that only pass a path through to the JVM
or the application (`--app-yml` is Spring Boot specific).

## Requirements

- Windows, Python 3.11 or newer (developed against 3.14), 64-bit.
- A Java runtime.
- Python must live outside user profiles: an all-users install
  (`C:\Program Files\Python314`) or the python.org embeddable zip unpacked
  somewhere like `C:\Tools\python`. Microsoft Store Python and per-user
  installs under `C:\Users\...` are not suitable.

## Usage

```
python pyjacket.py install   --name MyApp --jar myapp.jar [options] [-- app args...]
python pyjacket.py start     MyApp
python pyjacket.py stop      MyApp
python pyjacket.py restart   MyApp
python pyjacket.py status    MyApp
python pyjacket.py uninstall MyApp
python pyjacket.py version
```

Run these from an elevated prompt.

`version` prints two lines: `pyjacket X.Y.Z` and
`Licensed under Apache-2.0: https://github.com/fiscma/pyjacket/blob/vX.Y.Z/LICENSE`
(the link points at the release tag). The usage text ends with the license
line too. No other command prints it.

`install` options:

| Flag                 | Meaning                                                              |
| -------------------- | -------------------------------------------------------------------- |
| `--name`             | Service name (required).                                             |
| `--jar`              | JAR to run (required). Made absolute, must exist.                    |
| `--display-name`     | Name shown in the Services console. Default: the service name.       |
| `--description`      | Description shown in the Services console.                           |
| `--java`             | Path to `java.exe`. Default: `%JAVA_HOME%\bin\java.exe`, then `PATH`. |
| `--python`           | Path to `python.exe` the service runs under. Default: the interpreter running `install`. Made absolute, must exist. |
| `--jvm-opt`          | JVM option, e.g. `--jvm-opt -Xmx512m`. Repeatable.                   |
| `--workdir`          | Working directory. Default: the JAR's directory.                     |
| `--log-dir`          | Directory for `<name>.out.log`, see [Where things go](#where-things-go). Default: the working directory. Made absolute, must exist. |
| `--stop-timeout`     | How long the JVM gets to shut down before it is killed. Default `30s`. |
| `--startup-window`   | How long JVM console output is logged after start. Default `2m`, `0` = not at all. |
| `--started-pattern`  | Regex matched per line against JVM console output. The first match ends startup logging early, see below. Default: none (log for the whole `--startup-window`). Needs a startup window above `0`. |
| `--env-file`         | Env file, passed to the JVM as `-Denv=<path>` and `-Denv.file=<path>`, see below. Made absolute, must exist. |
| `--app-yml`          | Extra Spring config file (Spring Boot only), passed to the application as `--spring.config.additional-location=file:<path>`. Made absolute, must exist. The path must not contain commas, Spring splits the location list on them. |
| `--config`           | TOML file with any of these parameters, see below. Not stored.       |
| `--start`            | `auto` (default), `delayed` or `manual`.                             |
| `-- app args...`     | Everything after `--` is passed to the application unchanged.        |

Durations use Go syntax: `30s`, `2m`, `1h30m`, `1.5s`, `0`.

The JVM is started as
`java [jvm opts] [-Denv=<env file> -Denv.file=<env file>] -jar <jar> [--spring.config.additional-location=file:<app yml>] [app args]`,
where the bracketed env and yml parts only appear with `--env-file` and
`--app-yml`. The Java path
is resolved once, at install time, and stored as an absolute path.

Launch parameters are stored in the service registration itself, in the
service's binary path:

```
"C:\Program Files\Python314\python.exe" -I "C:\Program Files\pyjacket\pyjacket.py" run --name MyApp --jar ...
```

`-I` runs Python in isolated mode, so `PYTHONPATH`, user site-packages and
the current directory can't inject code into the service. The
service reads no configuration file at runtime (a `--config` file is only read by `install` and `run`, see below). `status` reads the parameters back, including the startup
window (`startup log:`). `pyjacket.py run` with the same flags starts the JVM
in the foreground, which is handy for debugging; Ctrl+C stops it.

pyjacket only manages services whose binary path looks like
`<python> -I <...pyjacket.py> run ...`. Anything else is refused.

### Env file properties

pyjacket does not know which system property your application reads the env
file path from. `--env-file` therefore sets the two names in common use, both
pointing to the same file:

```
-Denv=<env file> -Denv.file=<env file>
```

The application reads whichever it knows; the JVM and Spring Boot ignore the
other. This also works as a safety net: an application that reads either name
gets the file instead of falling back to its packaged defaults.

Check which property your application reads before relying on this. If it is
neither `env` nor `env.file`, `--env-file` has no effect on it and nothing
warns you: the application starts without it. Pass
the path yourself instead, e.g. `--jvm-opt -Dconfig.env=<path>`. Paths in
`--jvm-opt` are stored as given: not made absolute, not checked.

Both properties are built when the service starts, from the stored
`--env-file` path. Services installed with an older pyjacket get
`-Denv.file` after replacing `pyjacket.py` and restarting the service; no
reinstall is needed.

## Config file

`--config dev.toml` (on `install` and `run`) reads parameters from a TOML
file. Keys are the long flag names without dashes: `name`, `jar`,
`display-name`, `description`, `java`, `python`, `jvm-opt` (array), `workdir`, `log-dir`,
`stop-timeout` (string, e.g. `"45s"`), `startup-window`, `started-pattern`, `start`, `env-file`,
`app-yml`, `app-args` (array). The action is never in the file.

Sample `dev.toml` with every key (all but `name` and `jar` are optional):

```toml
# Service
name         = "Leistungsverrechnung-dev"
display-name = "Leistungsverrechnung (dev)"
description  = "Leistungsverrechnung batch service, dev environment"
start        = "delayed"            # auto (default), delayed, manual

# What to run
jar     = 'C:\Services\Leistungsverrechnung\leistungsverrechnung.jar'
workdir = 'C:\Services\Leistungsverrechnung'          # default: the JAR's directory
log-dir = 'C:\Services\logs'                          # <name>.out.log, default: workdir
java    = 'C:\Program Files\Java\jdk-21\bin\java.exe' # default: JAVA_HOME, then PATH
python  = 'C:\Program Files\Python314\python.exe'     # default: the interpreter running install

# JVM
jvm-opt  = ["-Xmx512m", "-Dfile.encoding=UTF-8"]
env-file = 'C:\Services\Leistungsverrechnung\dev.env'   # adds -Denv=<path> -Denv.file=<path>

# Spring Boot: adds --spring.config.additional-location=file:<path>
app-yml = 'C:\Services\Leistungsverrechnung\application-dev.yml'

# Arguments passed to main(String[] args)
app-args = [
  "leistungsverrechnung",
  '-username=hans',
  '-filePath=C:\inputs\input.txt',
  '-logById=C:\logs\log.txt',
]

# Timing
stop-timeout   = "45s"   # default 30s
startup-window = "5m"    # default 2m, "0" = no startup logging
started-pattern = 'Started \S+ in [0-9.]+ seconds'   # optional, ends startup logging early
```

```
python pyjacket.py install --config dev.toml
```

starts the service as

```
java.exe -Xmx512m -Dfile.encoding=UTF-8 -Denv=C:\Services\Leistungsverrechnung\dev.env
    -Denv.file=C:\Services\Leistungsverrechnung\dev.env
    -jar C:\Services\Leistungsverrechnung\leistungsverrechnung.jar
    --spring.config.additional-location=file:C:/Services/Leistungsverrechnung/application-dev.yml
    leistungsverrechnung -username=hans -filePath=C:\inputs\input.txt -logById=C:\logs\log.txt
```

(one line in reality). Any flag on the command line overrides the file, e.g.
`install --config dev.toml --name Leistungsverrechnung-test`.

- Command-line flags override the file, including when the command-line value
  equals the default. For `jvm-opt` and `app-args` a command-line value
  replaces the file's list entirely; an empty `--` on the command line clears
  the file's `app-args`, and `--env-file ""` clears the file's `env-file`.
- The file must be UTF-8. PowerShell 5.1 `>` / `Out-File` and Notepad's
  "Unicode" write UTF-16, which is rejected; save as UTF-8.
- On Windows, write paths as single-quoted literal strings or with forward
  slashes. Backslashes in `"..."` strings are escapes.

  ```toml
  jar = 'C:\Services\MyApp\myapp.jar'
  env-file = "C:/Services/MyApp/dev.env"
  ```
- Relative paths in the file are relative to the file's directory.
- Unknown keys and wrong types are errors.
- The file is read once, at `install` or `run`. Its values are stored in the
  binary path as ordinary flags; `--config` itself is not. Editing the file
  later changes nothing until you reinstall.

### Several services in one file

Top-level keys are shared defaults; each `[service.<name>]` table is one
service. The table key is the service name, so `name` is not allowed in the
file then.

```toml
jar     = 'C:\Services\Leistungsverrechnung\leistungsverrechnung.jar'
jvm-opt = ["-Xmx512m"]

[service.Leistungsverrechnung-dev]
env-file = 'C:\Services\Leistungsverrechnung\dev.env'

[service.Leistungsverrechnung-prod]
env-file = 'C:\Services\Leistungsverrechnung\prod.env'
jvm-opt  = ["-Xmx2g"]
```

```
python pyjacket.py install --config pyjacket.toml --name Leistungsverrechnung-prod
```

- Precedence: command line, then `[service.<name>]`, then top-level. A list
  (`jvm-opt`, `app-args`) in a section replaces the top-level list.
- `--name X` uses `[service.X]`; an unknown name fails and lists the available
  ones.
- Without `--name`: one section is used as is. With several, a console
  session gets a numbered list and picks by number or name. Without a
  console (pipeline, redirected stdin or stderr) it fails at once and lists the names;
  it never waits for input.
- Same on `run`, so a section can be tried in the foreground first.
- `name` and `jar` must be set after merging. As before, the merged values are
  baked into the service's command line; the file is not read at runtime.

A commented sample is in [examples/pyjacket.toml](examples/pyjacket.toml).

## Service account

The usual workflow: an administrator installs from an elevated shell in their
own account, then changes the service's logon account to a technical user in
`services.msc`. pyjacket does not set the account itself (it runs as
LocalSystem until you change it).

The technical account needs:

- read and execute on the Python installation and on `pyjacket.py`,
- read on the JAR and on `java.exe`'s installation,
- write on the working directory (the application's own files go there) and
  on the log directory (`<name>.out.log`; the working directory unless
  `--log-dir` is set).

If `python.exe` or `pyjacket.py` sits inside a user profile (anywhere under
the parent of `%USERPROFILE%`, for example `C:\Users\...`), `install` prints a
warning: another account usually can't read it. The install still goes
through.

## Where things go

- **Windows Event Log**, Application log, source = the service name:
  wrapper messages only (JVM started, exit code, stop requested, kill after
  timeout, startup failures). The source is registered by `install` and removed
  by `uninstall`. An existing source with the same name that belongs to
  something else is left alone (`install` warns).
- **`<log dir>\<name>.out.log`**: the JVM's console output, but only around
  the edges. The log directory is `--log-dir`, default the working directory;
  `status` shows the full path as `out log:`. Service names are unique, so
  several services can share one log directory. Applications log to their own files, so while the app runs
  normally nothing is written here.
  - Startup: output is written for `--startup-window` after each start
    (default 2 minutes, `0` = none), then a marker says it stopped.
    This is where bootstrap errors show up before the application's own
    logging is configured.
  - With `--started-pattern`, startup logging ends at the first console line
    that matches the regex (Python `re.search`, per line): that line is
    written, then `--- pyjacket: application started after 8.1s (matched started-pattern) ---`,
    then output is suppressed as usual. For Spring Boot use
    `--started-pattern "Started \S+ in [0-9.]+ seconds"`. `--startup-window` stays the
    upper bound; if the pattern was not seen by then, the usual window marker
    is written and a warning `start pattern not seen within <window>` goes to
    the Event Log. The regex runs on every line logged during startup, so keep
    it simple (no patterns prone to catastrophic backtracking). Only complete lines are matched, lines longer than 64 KB
    are cut. An invalid regex, or a pattern with `--startup-window 0`, is an
    error at `install`.
  - Running: the last 64 KB are kept in memory only.
  - Stop requested: a marker, then all output until the JVM exits.
  - Unexpected exit: the in-memory tail is written out first.
  - Every exit, requested or not, ends with `--- pyjacket: JVM exited, exit code N ---`.
    A JVM that fails to start gets the same line with the error instead.

  Each start first writes `--- pyjacket: pyjacket X.Y.Z (Apache-2.0, <license link>) ---`
  (also logged once to the Event Log as an information event), then appends a
  `--- pyjacket: JVM starting <time> ---` line, so a crash
  loop keeps its history. The file is capped: when it passes 10 MB it is rolled
  to `<name>.out.log.1` in the same directory, replacing the previous backup.

## Failure handling

`install` sets SCM recovery to restart the service 10 seconds after each of the
first three failures, with the failure count reset after one day. Recovery also
applies to non-crash failures, because the wrapper reports an unexpected JVM
exit (even with exit code 0) as a service-specific error. After the third
failure the service stays down until it is started again. Change this with
`sc.exe failure` if you want different behavior.

The preshutdown timeout is set to the stop timeout plus 10 seconds, so a
machine shutdown waits for the JVM's shutdown hooks.

## Updating a JAR

No reinstall needed. The registration points at the path, not the contents:

```
python pyjacket.py stop MyApp
copy /y new-myapp.jar C:\Services\MyApp\myapp.jar
python pyjacket.py start MyApp
```

Reinstall (`uninstall`, then `install`) only to change launch parameters or to
point the service at a different Python or a different copy of `pyjacket.py`.

## Installation

1. Install Python for all users, or unpack the python.org embeddable zip, in a
   directory outside any user profile.
2. Download `pyjacket.py` from the
   [latest release](https://github.com/fiscma/pyjacket/releases/latest) and
   copy it to an admin-only directory such as
   `C:\Program Files\pyjacket\`. Administrators write, the service account
   reads and executes. Anyone who can write that file or the Python directory
   can run code as the service.
3. From an elevated prompt, run `install` with that Python and that copy of the
   script.

`install` stores the absolute path of the `pyjacket.py` it was run from (symlinks
resolved) and of the Python given by `--python` (default: the interpreter that
runs `install`). To upgrade pyjacket, stop the services, replace the file and
start them again. Registrations from an older version keep working as long as
their flags are still understood.

## Versioning

[Semantic Versioning 2.0.0](https://semver.org). `VERSION` in `pyjacket.py` is
the single source of truth; `pyjacket.py version` prints it with the license
link. Changes are listed in [CHANGELOG.md](CHANGELOG.md).

Breaking (major):

- CLI: removed or renamed commands or flags, changed defaults, changed exit
  codes.
- Config file: removed or renamed keys, changed semantics or precedence.
- Service registration: the format of the binary path
  (`<python> -I <pyjacket.py> run ...`). An installed service must keep working
  after `pyjacket.py` is replaced with a newer minor or patch version.
- Minimum Python version.

Minor: new flags, keys, commands, backwards-compatible behavior. Patch: bug
fixes only.

Release steps:

1. Set `VERSION` and move the `Unreleased` entries in `CHANGELOG.md` under the
   new version heading with its date (and fix the link references).
2. Merge to `main` and wait for CI on `main` to pass (the release workflow
   does not run the Windows integration test).
3. `git tag vX.Y.Z && git push origin vX.Y.Z`

The release workflow checks that the tag matches `VERSION`, runs the unit
tests and creates the GitHub Release with `pyjacket.py` attached and the
changelog section as notes. A version with a suffix (`1.1.0-rc.1`) is marked
as a prerelease.

## Design

| Module                        | Responsibility                    |
| ----------------------------- | --------------------------------- |
| `subprocess`, `threading`     | JVM process execution             |
| `ctypes` (advapi32, kernel32) | Service lifecycle and registration, job object, console Ctrl+C |
| `winreg`                      | Event log source registration     |
| `ReportEventW`                | Wrapper diagnostics               |

Things that matter:

- **Graceful shutdown.** Don't kill the JVM. Shutdown hooks must run. The JVM
  gets a hidden console of its own and receives CTRL_C on it.
- **Process ownership.** The wrapper runs inside a kill-on-close Job Object, so
  the JVM can't be orphaned.
- **Crash propagation.** Unexpected JVM exit is reported as a service failure;
  Windows recovery actions handle restarts.
- **Working directory.** Set explicitly to the JAR's directory, never System32.
- **Bootstrap diagnostics.** Errors before the application's logging is up are
  captured in a size-capped `<name>.out.log` without interfering with
  application logging.
- **No import-time side effects on other platforms.** The Windows bindings load
  on first use, so the pure logic imports and is tested on any OS.

## Non-goals

- No embedded watchdog. Use SCM recovery.
- No logging framework. Wrapper diagnostics go to the Windows Event Log.
- No runtime configuration file. A TOML file can be given at install time
  (`--config`), but nothing is read once the service runs.
- No interpretation of application configuration. `--app-yml` is the one
  Spring Boot specific convenience; everything else is framework neutral.
- No installer, no packaging. It is one file.

## Testing

Unit tests run anywhere:

```
python3 -m unittest discover -s tests
```

The service behavior needs a real Windows machine:

```
scripts/bundle.sh        # writes dist/pyjacket-test-bundle.zip
```

Unzip it on Windows (Python 3 and a Java 11+ runtime) and run `test.ps1` in an
elevated PowerShell. It installs a test service through the CLI and checks
graceful stop, restart, crash recovery, orphan prevention, `status`, refusal
of foreign services and `uninstall`. Pass `-Python C:\path\to\python.exe` and
`-Java C:\path\to\java.exe` if they are not on `PATH`.

CI runs the unit tests on Linux and Windows and the same integration script on
GitHub's hosted Windows runners (Windows PowerShell 5.1, Python 3.14,
Temurin 17).

`scripts/bundle-probe.sh` builds the original ctypes feasibility probe
(`probe/`), kept for reference.

## License

Copyright 2026 Martin Fischer. Licensed under the
[Apache License 2.0](LICENSE); see [NOTICE](NOTICE). Contributions are
accepted under the same license, see [CONTRIBUTING.md](CONTRIBUTING.md).
