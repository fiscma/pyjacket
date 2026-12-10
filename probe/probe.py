"""Feasibility probe: can python.exe host a Windows service via ctypes?

    python probe.py install [java.exe]   register the service (manual start)
    python probe.py uninstall            remove it
    python probe.py run <java.exe>       service entry point, called by the SCM

The service runs `java -jar hook.jar` from this directory inside a
kill-on-close job object, stops it with CTRL_C on its own hidden console so
shutdown hooks run, and reports an unexpected JVM exit as a service-specific
error. Everything goes to probe.log next to this file, JVM output to
java.out.log.
"""

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes as w

NAME = "pyjacket-probe"
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "probe.log")
STOP_TIMEOUT = 30

# Service constants
SERVICE_WIN32_OWN_PROCESS = 0x10
SERVICE_DEMAND_START = 3
SERVICE_ERROR_NORMAL = 1
SERVICE_STOPPED, SERVICE_START_PENDING, SERVICE_STOP_PENDING, SERVICE_RUNNING = 1, 2, 3, 4
SERVICE_ACCEPT_STOP, SERVICE_ACCEPT_SHUTDOWN = 0x1, 0x4
SERVICE_CONTROL_STOP, SERVICE_CONTROL_INTERROGATE, SERVICE_CONTROL_SHUTDOWN = 1, 4, 5
SC_MANAGER_CREATE_SERVICE = 0x2
SERVICE_ALL_ACCESS = 0xF01FF
DELETE = 0x10000
ERROR_CALL_NOT_IMPLEMENTED = 120
ERROR_SERVICE_SPECIFIC_ERROR = 1066
ERROR_FAILED_SERVICE_CONTROLLER_CONNECT = 1063

# Process / job constants
CREATE_NEW_CONSOLE = 0x10
STARTF_USESHOWWINDOW = 0x1
SW_HIDE = 0
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JobObjectExtendedLimitInformation = 9
CTRL_C_EVENT = 0


def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))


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


def _bind():
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    sigs = [
        (a.StartServiceCtrlDispatcherW, [ctypes.POINTER(SERVICE_TABLE_ENTRY)], w.BOOL),
        (a.RegisterServiceCtrlHandlerExW, [w.LPCWSTR, HANDLER_EX, w.LPVOID], w.HANDLE),
        (a.SetServiceStatus, [w.HANDLE, ctypes.POINTER(SERVICE_STATUS)], w.BOOL),
        (a.OpenSCManagerW, [w.LPCWSTR, w.LPCWSTR, w.DWORD], w.HANDLE),
        (a.CreateServiceW, [w.HANDLE, w.LPCWSTR, w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD,
                            w.DWORD, w.LPCWSTR, w.LPCWSTR, w.LPDWORD, w.LPCWSTR,
                            w.LPCWSTR, w.LPCWSTR], w.HANDLE),
        (a.OpenServiceW, [w.HANDLE, w.LPCWSTR, w.DWORD], w.HANDLE),
        (a.DeleteService, [w.HANDLE], w.BOOL),
        (a.CloseServiceHandle, [w.HANDLE], w.BOOL),
        (k.CreateJobObjectW, [w.LPVOID, w.LPCWSTR], w.HANDLE),
        (k.SetInformationJobObject, [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
        (k.AssignProcessToJobObject, [w.HANDLE, w.HANDLE], w.BOOL),
        (k.GetCurrentProcess, [], w.HANDLE),
        (k.FreeConsole, [], w.BOOL),
        (k.AttachConsole, [w.DWORD], w.BOOL),
        (k.SetConsoleCtrlHandler, [w.LPVOID, w.BOOL], w.BOOL),
        (k.GenerateConsoleCtrlEvent, [w.DWORD, w.DWORD], w.BOOL),
    ]
    for fn, args, res in sigs:
        fn.argtypes, fn.restype = args, res
    return a, k


advapi, kernel = _bind() if sys.platform == "win32" else (None, None)


def check(ok, what):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error(), what)
    return ok


# ---------------------------------------------------------------- install


def resolve_java(arg):
    if arg:
        java = arg
    else:
        home = os.environ.get("JAVA_HOME")
        java = os.path.join(home, "bin", "java.exe") if home else shutil.which("java")
    if not java or not os.path.isfile(java):
        sys.exit("java.exe not found, pass its path: probe.py install C:\\path\\to\\java.exe")
    return os.path.abspath(java)


def install(java_arg):
    java = resolve_java(java_arg)
    binpath = '"%s" "%s" run "%s"' % (sys.executable, os.path.abspath(__file__), java)
    scm = check(advapi.OpenSCManagerW(None, None, SC_MANAGER_CREATE_SERVICE), "OpenSCManager")
    try:
        h = check(advapi.CreateServiceW(
            scm, NAME, "pyjacket probe", SERVICE_ALL_ACCESS, SERVICE_WIN32_OWN_PROCESS,
            SERVICE_DEMAND_START, SERVICE_ERROR_NORMAL, binpath,
            None, None, None, None, None), "CreateService")
        advapi.CloseServiceHandle(h)
    finally:
        advapi.CloseServiceHandle(scm)
    print("installed %s: %s" % (NAME, binpath))


def uninstall():
    scm = check(advapi.OpenSCManagerW(None, None, SC_MANAGER_CREATE_SERVICE), "OpenSCManager")
    try:
        h = check(advapi.OpenServiceW(scm, NAME, DELETE), "OpenService")
        try:
            check(advapi.DeleteService(h), "DeleteService")
        finally:
            advapi.CloseServiceHandle(h)
    finally:
        advapi.CloseServiceHandle(scm)
    print("uninstalled %s" % NAME)


# ---------------------------------------------------------------- service


class Service:
    def __init__(self, java):
        self.java = java
        self.stop = threading.Event()
        self.handle = None
        self.status = SERVICE_STATUS(dwServiceType=SERVICE_WIN32_OWN_PROCESS)

    def set(self, state, accept=0, win32=0, specific=0, hint=0):
        s = self.status
        s.dwCurrentState, s.dwControlsAccepted = state, accept
        s.dwWin32ExitCode, s.dwServiceSpecificExitCode = win32, specific
        s.dwWaitHint = hint
        s.dwCheckPoint = 0 if state in (SERVICE_RUNNING, SERVICE_STOPPED) else s.dwCheckPoint + 1
        check(advapi.SetServiceStatus(self.handle, ctypes.byref(s)), "SetServiceStatus")

    def handler(self, ctrl, evtype, data, ctx):
        # Runs on the dispatcher thread; must return quickly.
        if ctrl in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
            self.stop.set()
            return 0
        if ctrl == SERVICE_CONTROL_INTERROGATE:
            return 0
        return ERROR_CALL_NOT_IMPLEMENTED

    def main(self, argc, argv):
        try:
            self.run()
        except BaseException:
            log("FAILED\n" + traceback.format_exc())
            if self.handle:
                self.set(SERVICE_STOPPED, win32=ERROR_SERVICE_SPECIFIC_ERROR, specific=99)

    def run(self):
        self._handler_ref = HANDLER_EX(self.handler)  # keep alive
        self.handle = check(advapi.RegisterServiceCtrlHandlerExW(NAME, self._handler_ref, None),
                            "RegisterServiceCtrlHandlerEx")
        self.set(SERVICE_START_PENDING, hint=10000)
        log("service starting: python %s at %s, pid %d, user %s" % (
            sys.version.split()[0], sys.executable, os.getpid(), os.environ.get("USERNAME")))

        job = check(kernel.CreateJobObjectW(None, None), "CreateJobObject")
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        check(kernel.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                             ctypes.byref(info), ctypes.sizeof(info)),
              "SetInformationJobObject")
        check(kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()),
              "AssignProcessToJobObject")
        self._job = job  # never closed: the handle dies with the process, killing the job

        si = subprocess.STARTUPINFO()
        si.dwFlags |= STARTF_USESHOWWINDOW
        si.wShowWindow = SW_HIDE
        with open(os.path.join(HERE, "java.out.log"), "ab") as out:
            proc = subprocess.Popen(
                [self.java, "-jar", os.path.join(HERE, "hook.jar")], cwd=HERE,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                creationflags=CREATE_NEW_CONSOLE, startupinfo=si)
        log("JVM started, pid %d" % proc.pid)
        self.set(SERVICE_RUNNING, accept=SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN)

        while proc.poll() is None and not self.stop.wait(0.5):
            pass

        if proc.poll() is not None and not self.stop.is_set():
            code = proc.returncode
            log("JVM exited unexpectedly, exit code %d" % code)
            self.set(SERVICE_STOPPED, win32=ERROR_SERVICE_SPECIFIC_ERROR, specific=code or 1)
            return

        self.set(SERVICE_STOP_PENDING, hint=(STOP_TIMEOUT + 5) * 1000)
        log("stop requested, sending CTRL_C to JVM")
        self.ctrl_c(proc.pid)
        deadline = time.monotonic() + STOP_TIMEOUT
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.set(SERVICE_STOP_PENDING, hint=(STOP_TIMEOUT + 5) * 1000)
        if proc.poll() is None:
            log("JVM did not exit within %ds, killing it" % STOP_TIMEOUT)
            proc.kill()
            proc.wait()
        log("JVM exited, exit code %d" % proc.returncode)
        self.set(SERVICE_STOPPED)

    @staticmethod
    def ctrl_c(pid):
        kernel.FreeConsole()
        if not kernel.AttachConsole(pid):
            log("AttachConsole failed: %d" % ctypes.get_last_error())
            return
        # Ignore CTRL_C ourselves; never re-enabled, we are exiting anyway.
        kernel.SetConsoleCtrlHandler(None, True)
        if not kernel.GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0):
            log("GenerateConsoleCtrlEvent failed: %d" % ctypes.get_last_error())


def run_service(java):
    svc = Service(java)
    main_ref = SERVICE_MAIN(svc.main)
    table = (SERVICE_TABLE_ENTRY * 2)(SERVICE_TABLE_ENTRY(NAME, main_ref), SERVICE_TABLE_ENTRY())
    if not advapi.StartServiceCtrlDispatcherW(table):
        err = ctypes.get_last_error()
        if err == ERROR_FAILED_SERVICE_CONTROLLER_CONNECT:
            sys.exit("'run' is for the Service Control Manager. Use: sc.exe start %s" % NAME)
        log("StartServiceCtrlDispatcher failed: %d" % err)
        sys.exit(1)


def main(argv):
    if sys.platform != "win32":
        sys.exit("Windows only")
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "install":
        install(argv[2] if len(argv) > 2 else None)
    elif cmd == "uninstall":
        uninstall()
    elif cmd == "run" and len(argv) == 3:
        run_service(argv[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
