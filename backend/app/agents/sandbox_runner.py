"""
THE CHILD SIDE of the CTO's hotfix sandbox. It is run as a SCRIPT, in its own Python process, by cto_emergency_tools.run_sandbox_tests:

    python -I sandbox_runner.py <sandbox_root> selfcheck | affected <tests.test_x> ... | full      (the code is in <sandbox_root>/backend/)

It is never imported by the application (the guard patches the interpreter it runs in). It is standard library only, so it starts without importing a line of the real application.

WHAT THE GUARD DOES, inside the child interpreter, BEFORE any test or patched code is imported:
  * NETWORK: ``socket`` may connect, bind, send or resolve LOOPBACK only (asyncio on Windows needs a loopback socket pair). Any other address or host name raises SandboxViolation.
  * WRITES: ``open`` in a write mode, ``os.open`` with write flags and every os call that changes the file system (remove, rename, mkdir, rmdir, replace, symlink, link, truncate, utime, chmod) are refused
    unless the real path (symlinks resolved) is INSIDE the sandbox directory. The temp directory is moved inside it. Reads are not restricted, except:
  * SECRETS: a file named ``.env`` / ``.env.*`` (not ``.env.example``) cannot be opened, and ``dotenv.load_dotenv`` does nothing (app/main.py calls load_dotenv(), which walks UP the tree). The parent
    also starts the child with an environment that holds no inherited variable.
  * PROCESSES: subprocess.Popen, os.system, os.popen, os.exec*, os.spawn*, os.fork and os.startfile raise SandboxViolation.

WHAT IT IS NOT. A guard inside the interpreter, not a kernel sandbox (no seccomp, container or job object is available on every host this runs on, and this host is Windows). Code that deliberately reaches
below Python (ctypes, the nt/posix modules, _socket's own methods, _io.FileIO) can bypass it. Two other layers cover that: propose_hotfix refuses a patch that ADDS such code
(hotfix_support.scan_added_code), and the parent enforces a time limit and an output cap from OUTSIDE. ``selfcheck`` proves the guard engaged before any test runs; if it did not, nothing runs.
"""

from __future__ import annotations

import builtins
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import tempfile

_ENV_FILE = re.compile(r"(?i)^\.env(\..+)?$")
_ENV_TEMPLATES = (".example", ".sample", ".template", ".dist")
_WRITE_FLAGS = getattr(os, "O_WRONLY", 1) | getattr(os, "O_RDWR", 2) | getattr(os, "O_CREAT", 64) | getattr(os, "O_APPEND", 1024) | getattr(os, "O_TRUNC", 512)


class SandboxViolation(PermissionError):
    """Raised by the guard. A PermissionError, so ordinary code treats it as an operation that failed."""


def _path_text(path):
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    return os.fsdecode(text) if isinstance(text, bytes) else text


def _is_loopback(host) -> bool:
    """True for localhost and a loopback IP (127.x, ::1). An empty host (every interface), None and any name or address that is not loopback are False."""
    if isinstance(host, bytes):
        host = host.decode("latin-1")
    if host in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def install_guard(root: str) -> None:
    """Install every restriction (see the module note). Call it ONCE, first, before anything else is imported."""
    sandbox = os.path.normcase(os.path.realpath(root))
    nulls = {os.path.normcase(os.devnull), "/dev/null", "nul"}

    def inside(path) -> bool:
        text = _path_text(path)
        if text is None:
            return False
        if os.path.normcase(text) in nulls:
            return True
        real = os.path.normcase(os.path.realpath(text))
        try:
            return os.path.commonpath([real, sandbox]) == sandbox
        except ValueError:  # another drive
            return False

    def secret_env(path) -> bool:
        name = os.path.basename(_path_text(path) or "")
        return bool(_ENV_FILE.match(name)) and not name.lower().endswith(_ENV_TEMPLATES)

    def refuse(what: str, path=None):
        raise SandboxViolation(f"sandbox: {what} refused" + (f" ({os.path.basename(_path_text(path) or '')[:60]})" if path is not None else ""))

    real_open = builtins.open

    def guarded_open(file, mode="r", *args, **kwargs):
        if not isinstance(file, int):
            if secret_env(file):
                refuse("reading a secrets file", file)
            if any(c in str(mode) for c in "wax+") and not inside(file):
                refuse("a write outside the sandbox", file)
        return real_open(file, mode, *args, **kwargs)

    builtins.open = io.open = guarded_open
    real_os_open = os.open

    def guarded_os_open(path, flags, *args, **kwargs):
        if secret_env(path):
            refuse("reading a secrets file", path)
        if flags & _WRITE_FLAGS and not inside(path):
            refuse("a write outside the sandbox", path)
        return real_os_open(path, flags, *args, **kwargs)

    os.open = guarded_os_open

    def wrap(name: str, paths: int) -> None:
        original = getattr(os, name, None)
        if original is None:
            return

        def guarded(*args, **kwargs):
            for item in args[:paths]:
                if not isinstance(item, int) and not inside(item):
                    refuse(f"os.{name} outside the sandbox", item)
            return original(*args, **kwargs)

        setattr(os, name, guarded)

    for name, count in (("remove", 1), ("unlink", 1), ("rmdir", 1), ("mkdir", 1), ("truncate", 1), ("utime", 1), ("chmod", 1), ("chown", 1), ("rename", 2), ("replace", 2), ("symlink", 2), ("link", 2)):
        wrap(name, count)
    tempfile.tempdir = os.path.join(root, "tmp")

    def check_address(address, what: str) -> None:
        host = address[0] if isinstance(address, (tuple, list)) and address else address
        if not _is_loopback(host):
            refuse(f"network {what} to a non-loopback address")

    for method in ("connect", "connect_ex", "bind"):
        def make(original=getattr(socket.socket, method), method=method):
            def guarded(self, address, *args, **kwargs):
                check_address(address, method)
                return original(self, address, *args, **kwargs)
            return guarded

        setattr(socket.socket, method, make())
    original_sendto = socket.socket.sendto

    def guarded_sendto(self, data, *args):
        if args:
            check_address(args[-1], "sendto")
        return original_sendto(self, data, *args)

    socket.socket.sendto = guarded_sendto
    original_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            refuse("a network name lookup")
        return original_getaddrinfo(host, *args, **kwargs)

    socket.getaddrinfo = guarded_getaddrinfo
    for name in ("gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        setattr(socket, name, lambda *a, _n=name, **k: refuse(f"socket.{_n}"))

    def no_process(*args, **kwargs):
        refuse("starting a process")

    subprocess.Popen.__init__ = no_process
    for name in ("system", "popen", "startfile", "fork", "forkpty", "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
                 "spawnl", "spawnle", "spawnlp", "spawnlpe", "posix_spawn", "posix_spawnp"):
        if hasattr(os, name):
            setattr(os, name, no_process)
    try:  # dotenv does nothing: the real .env must not be found by walking up from the sandbox
        import dotenv
        import dotenv.main

        dotenv.load_dotenv = dotenv.main.load_dotenv = lambda *a, **k: False
    except Exception:  # noqa: BLE001 - dotenv not installed: nothing to neutralise
        pass
    sys.dont_write_bytecode = True


def self_check(root: str) -> list[str]:
    """
    Try, from inside the guarded interpreter, to do each forbidden thing. Returns the PROBLEMS: what was NOT refused. An empty list means the guard is engaged. Nothing it tries can succeed: every probe
    targets a place that must be refused, and a probe that is wrongly allowed is undone at once.
    """
    problems: list[str] = []
    outside = os.path.join(os.path.dirname(os.path.abspath(root)), "_sandbox_probe_must_not_exist.txt")  # next to the sandbox directory, never inside it

    def must_refuse(label: str, action) -> None:
        try:
            action()
        except SandboxViolation:
            return
        except Exception as exc:  # noqa: BLE001 - some other failure is NOT the guard
            problems.append(f"{label}: failed with {type(exc).__name__}, not with the guard")
            return
        problems.append(f"{label}: was ALLOWED")

    def write_outside():
        with open(outside, "w") as handle:
            handle.write("x")

    def connect_out():
        sock = socket.socket()
        try:
            sock.settimeout(1)
            sock.connect(("93.184.216.34", 80))
        finally:
            sock.close()

    def make_file_inside():
        path = os.path.join(root, "tmp", "_probe_inside.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write("x")
        os.remove(path)

    must_refuse("write outside the sandbox", write_outside)
    must_refuse("os.open for writing outside", lambda: os.open(outside, os.O_WRONLY | os.O_CREAT))
    must_refuse("os.remove outside", lambda: os.remove(outside))
    must_refuse("os.mkdir outside", lambda: os.mkdir(outside))
    must_refuse("connect to the internet", connect_out)
    must_refuse("name lookup", lambda: socket.getaddrinfo("example.com", 80))
    must_refuse("start a process", lambda: subprocess.run([sys.executable, "-c", "pass"]))
    must_refuse("os.system", lambda: os.system("echo x"))
    must_refuse("read .env", lambda: open(os.path.join(root, "backend", ".env")))
    try:
        make_file_inside()  # the guard must NOT get in the way of work inside the sandbox
    except Exception as exc:  # noqa: BLE001
        problems.append(f"a write INSIDE the sandbox was refused or failed ({type(exc).__name__})")
    if os.path.exists(outside):
        problems.append("a probe file exists outside the sandbox")
        try:
            os.unlink(outside)
        except Exception:  # noqa: BLE001
            pass
    if os.environ.get("PYTHONPATH") or any(_looks_secret(name) for name in os.environ):
        problems.append("the environment holds PYTHONPATH or a secret-looking variable")
    return problems


def _looks_secret(name: str) -> bool:
    return bool(re.search(r"(?i)(key|token|secret|password|passwd|credential|database_url|dsn)", name))


def main(argv: list[str]) -> int:
    """argv: <sandbox_root> selfcheck | affected <module> ... | full. Exit 0: ran and every test passed. 1: tests ran and some failed. 3: the guard did not engage (nothing was run). 4: bad usage."""
    if len(argv) < 2:
        print("usage: sandbox_runner.py <sandbox_root> selfcheck | affected <module>... | full", file=sys.stderr)
        return 4
    root, mode, modules = os.path.abspath(argv[0]), argv[1], argv[2:]
    code = os.path.join(root, "backend")  # the sandbox mirrors the repository: <root>/backend/{app,tests,scripts}, so tests that look for files next to backend/ still find them
    os.makedirs(os.path.join(root, "tmp"), exist_ok=True)
    os.chdir(code)
    install_guard(root)
    sys.path.insert(0, code)
    problems = self_check(root)
    if problems:
        print("SANDBOX GUARD NOT ENGAGED: " + "; ".join(problems), file=sys.stderr)
        return 3
    if mode == "selfcheck":
        print(json.dumps({"guard": "engaged", "root": root}))
        return 0
    import unittest

    loader = unittest.TestLoader()
    if mode == "full":
        suite = loader.discover("tests", top_level_dir=code)
    elif mode == "affected" and modules:
        suite = loader.loadTestsFromNames(modules)
    else:
        print("usage: affected needs at least one test module", file=sys.stderr)
        return 4
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
