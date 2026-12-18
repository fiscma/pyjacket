# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.2.0] - 2026-12-18

### Added

- `--log-dir` (config key `log-dir`): directory for `<name>.out.log` and its
  `.1` backup. Default is still the working directory, so existing services
  are unaffected. `status` now shows the full log path (`out log:`).

### Changed

- `--env-file` now passes the path as both `-Denv=<path>` and
  `-Denv.file=<path>`, so applications that read either property get the
  file. Existing services pick this up after `pyjacket.py` is replaced and the
  service restarted; no reinstall needed.

## [1.1.0] - 2026-12-11

First release (1.0.0 was never tagged). Port of
[gojacket](https://github.com/fiscma/gojacket) to a single Python file
(standard library only). Licensed under Apache-2.0.

### Added

- Run a JAR as a Windows service with `python.exe` as the service binary.
  Commands: `install`, `start`, `stop`, `restart`, `status`, `uninstall`,
  `run` (foreground, for debugging) and `version`.
- Launch parameters stored in the service's binary path; `status` reads them
  back. Services whose binary path is not `<python> -I <pyjacket.py> run ...`
  are refused.
- JVM supervision: graceful stop via CTRL_C on a hidden console, kill after
  `--stop-timeout` (default 30s), kill-on-close Job Object, unexpected JVM exit
  reported as a service failure.
- SCM recovery (restart after 10s, first three failures) and a preshutdown
  timeout derived from the stop timeout.
- Wrapper messages in the Windows Event Log; JVM console output in
  `<workdir>\<name>.out.log` for `--startup-window` after start (default 2m),
  around stop and on unexpected exit; capped at 10 MB with one backup.
- Install options: `--display-name`, `--description`, `--java`, `--python`,
  `--jvm-opt`, `--workdir`, `--stop-timeout`, `--startup-window`, `--start`
  (`auto`, `delayed`, `manual`) and application arguments after `--`.
- Warning when Python or `pyjacket.py` sits in a user profile.
- `--env-file`, passed to the JVM as `-Denv=<path>` (#1).
- `--app-yml`, passed to Spring Boot as
  `--spring.config.additional-location=file:<path>` (#2).
- `--config` TOML file for `install` and `run`; command-line flags override
  it (#3).
- Several services in one `--config` file via `[service.<name>]` tables with
  shared top-level defaults (#5).
- `--started-pattern REGEX` (config key `started-pattern`): a regular
  expression matched per line against the JVM's console output. The first
  match ends startup logging in `<name>.out.log` early (the matching line is
  still written, followed by an `application started after ...` marker).
  `--startup-window` stays the upper bound; if the pattern was not seen by
  then, a warning `start pattern not seen within <window>` goes to the
  Windows Event Log. The pattern is stored in the service binary path and
  shown by `status`. Invalid regular expressions, and a pattern combined
  with `--startup-window 0`, are rejected at `install` and `run`. (#11)
- Version and license are visible: `pyjacket.py version` prints a second line
  `Licensed under Apache-2.0: <link to LICENSE at the release tag>`, the usage
  text ends with the same line, and every service start (`run`) writes
  `pyjacket X.Y.Z (Apache-2.0, <link>)` once to the Event Log and as a marker
  line in `<name>.out.log` before `JVM starting`. Other commands print no
  banner. (#12)
- Requires Python 3.11 or newer (`tomllib`).

[Unreleased]: https://github.com/fiscma/pyjacket/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/fiscma/pyjacket/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/fiscma/pyjacket/releases/tag/v1.1.0
