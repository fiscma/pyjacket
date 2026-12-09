# pyjacket

Run a JAR as a Windows service, using only the Python standard library.

The service binary is `python.exe`; `pyjacket.py` talks to the Service Control
Manager through `ctypes`. No third-party packages, no extra executables.

**The wrapper owns the process. The application owns its configuration.**

Status: feasibility probe.
