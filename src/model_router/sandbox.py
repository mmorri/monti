"""Linux terminal sandbox via bubblewrap (agy-style Default preset)."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

OUTPUT_LIMIT = 24000


def bwrap_available() -> bool:
    return shutil.which("bwrap") is not None


def _ro_binds() -> list[str]:
    """Host paths mounted read-only so common toolchains keep working."""
    candidates = [
        "/usr", "/lib", "/lib64", "/bin", "/sbin",
        "/etc", "/opt", "/var/cache",
    ]
    args: list[str] = []
    for path in candidates:
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    # Resolve dynamic linker convenience symlinks on some distros.
    for path in ("/lib64", "/lib"):
        p = Path(path)
        if p.is_symlink() and p.exists():
            target = os.path.realpath(path)
            if target not in candidates and Path(target).exists():
                args.extend(["--ro-bind", target, target])
    return args


def build_bwrap_command(
        command: str,
        *,
        cwd: Path,
        read_roots: list[Path],
        write_roots: list[Path],
) -> list[str]:
    """Assemble a bwrap argv that runs `command` under bash -lc."""
    cwd = cwd.resolve()
    args = [
        "bwrap",
        "--unshare-net",
        "--unshare-pid",
        "--die-with-parent",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
    ]
    args.extend(_ro_binds())

    # Always mount workspace + explicit write roots RW.
    mounted: set[str] = set()
    for root in [cwd, *write_roots]:
        root = root.resolve()
        key = root.as_posix()
        if key in mounted or not root.exists():
            # Create missing write roots on host before bind.
            if key not in mounted:
                root.mkdir(parents=True, exist_ok=True)
            else:
                continue
        args.extend(["--bind", key, key])
        mounted.add(key)

    for root in read_roots:
        root = root.resolve()
        key = root.as_posix()
        if key in mounted or not root.exists():
            continue
        args.extend(["--ro-bind", key, key])
        mounted.add(key)

    # Preserve a minimal environment (explicit names — no secret env).
    for name, value in (
        ("PATH", os.environ.get("PATH")),
        ("HOME", os.environ.get("HOME")),
        ("USER", os.environ.get("USER")),
        ("LANG", os.environ.get("LANG")),
        ("LC_ALL", os.environ.get("LC_ALL")),
        ("TERM", os.environ.get("TERM")),
        ("TMPDIR", os.environ.get("TMPDIR")),
        ("PYTHONPATH", os.environ.get("PYTHONPATH")),
        ("VIRTUAL_ENV", os.environ.get("VIRTUAL_ENV")),
    ):
        if value:
            args.extend(["--setenv", name, value])

    args.extend(["--chdir", cwd.as_posix(), "bash", "-lc", command])
    return args


def run_sandboxed(
        command: str,
        *,
        cwd: Path,
        read_roots: list[Path] | None = None,
        write_roots: list[Path] | None = None,
        timeout: float = 120,
        cancel_event: threading.Event | None = None,
) -> tuple[int, str]:
    """Run command inside bwrap. Raises RuntimeError if bwrap is missing."""
    if not bwrap_available():
        raise RuntimeError("bubblewrap (bwrap) is not installed")
    argv = build_bwrap_command(
        command,
        cwd=cwd,
        read_roots=list(read_roots or []),
        write_roots=list(write_roots or []),
    )
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            argv, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + timeout
        try:
            if cancel_event is None:
                code = process.wait(timeout=timeout)
            else:
                while True:
                    if cancel_event.is_set():
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                        raise InterruptedError("Cancelled by user")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    try:
                        code = process.wait(timeout=min(0.1, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise TimeoutError(f"sandboxed command timed out after {timeout}s") from None
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        output.seek(0)
        text = output.read(OUTPUT_LIMIT + 1).decode("utf-8", "replace")
    return code, text
