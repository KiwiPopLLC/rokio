"""Execute the compiled guests directly on Linux x86-64 or with QEMU user mode."""
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    if not __debug__:
        raise SystemExit("Run without -O so test assertions are enabled")
    runner = []
    if platform.machine() != "x86_64":
        qemu = shutil.which("qemu-x86_64-static") or shutil.which("qemu-x86_64")
        if not qemu:
            raise SystemExit("Install x86-64 QEMU user mode")
        runner = [qemu, "-cpu", "max"]

    start = time.monotonic()
    result = subprocess.run([*runner, ROOT / "build/smoke"], check=True,
                            stdout=subprocess.PIPE, timeout=5)
    elapsed = time.monotonic() - start
    assert elapsed >= 0.025, "timer returned early"
    assert result.stdout == b"DFD", f"unexpected completion/drop order: {result.stdout!r}"
    print("PASS partial writes, timer, yield, no repoll, in-place drop, scoped cancellation and stalled task")
    subprocess.run([*runner, ROOT / "build/time"], check=True, timeout=5)
    print("PASS deadlines, nested timeouts, intervals, shared listener and stream reuse")
    subprocess.run([*runner, ROOT / "build/net"], check=True, timeout=5)
    print("PASS bind, local_addr, connect, accept, generic I/O, write bounds and asynchronous refusal")
    subprocess.run([sys.executable, ROOT / "tests/echo.py", *runner, ROOT / "build/echo"],
                   check=True)


if __name__ == "__main__":
    main()
