"""Dead-man switch for the Interception input loop.

While the recorder runs, every keyboard/mouse event goes through our Python
loop. If that loop stops iterating (deadlock, a thread holding the GIL, a long
sleep), the whole machine loses keyboard and mouse, and F4 cannot help because
F4 is read by the same loop.

The guard is a separate process, so it keeps running whatever happens to the
recorder's threads or GIL. The input loop writes a heartbeat (perf_counter_ns)
into shared memory on every iteration (~1000/s even when idle, because
await_input times out after 1 ms). If the heartbeat is older than the timeout
while the filter is active, the guard terminates the recorder process. The OS
then closes the Interception handles and normal input comes back.

Parent side:   hb = Heartbeat.create(); guard = start_guard(hb, timeout_ms=1500, pid=<input process>)
Input loop:    hb.beat() in the loop, hb.set_state(STATE_STOPPED) after destroy()
Guard side:    python -m utils.input_guard --pid <pid> --shm <name> --timeout-ms 1500
"""
import argparse
import os
import struct
import subprocess
import sys
import time
from datetime import datetime
from multiprocessing import shared_memory
from pathlib import Path
from typing import Optional

STATE_IDLE = 0  # filter not installed yet
STATE_ACTIVE = 1  # filter installed, loop must keep beating
STATE_STOPPED = 2  # filter removed cleanly, guard can exit

_FMT = "<qq"  # heartbeat t_ns, state
_SIZE = struct.calcsize(_FMT)


class Heartbeat:
    def __init__(self, shm: shared_memory.SharedMemory, owner: bool):
        self.shm = shm
        self.owner = owner
        self._buf = shm.buf
        # Two aligned int64 slots, each written and read with one 8-byte access. struct.pack_into
        # zeroes the whole record before filling it in, so a reader in another process could see
        # t_ns == 0 (an "age" of the whole uptime) and kill a healthy input loop.
        self._q = shm.buf[:_SIZE].cast("q")
        self._state = STATE_IDLE

    @classmethod
    def create(cls) -> "Heartbeat":
        hb = cls(shared_memory.SharedMemory(create=True, size=_SIZE), owner=True)
        hb._write(time.perf_counter_ns(), STATE_IDLE)
        return hb

    @classmethod
    def attach(cls, name: str) -> "Heartbeat":
        try:
            # Do not let this process's resource tracker unlink the parent's block.
            shm = shared_memory.SharedMemory(name=name, track=False)
        except TypeError:  # Python < 3.13
            shm = shared_memory.SharedMemory(name=name)
        return cls(shm, owner=False)

    @property
    def name(self) -> str:
        return self.shm.name

    def _write(self, t_ns: int, state: int):
        self._q[0] = t_ns
        self._q[1] = state

    def beat(self):
        self._q[0] = time.perf_counter_ns()

    def set_state(self, state: int):
        self._state = state
        self._write(time.perf_counter_ns(), state)

    def read(self):
        return self._q[0], self._q[1]

    def close(self):
        try:
            if self._q is not None:
                self._q.release()  # exported views would make shm.close() fail
                self._q = None
            self._buf = None
            self.shm.close()
            if self.owner:
                self.shm.unlink()
        except Exception:
            pass


def _pid_alive(pid: int) -> bool:
    if sys.platform.startswith("win"):
        import ctypes

        SYNCHRONIZE = 0x00100000
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT = still running
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate(pid: int):
    if sys.platform.startswith("win"):
        import ctypes

        PROCESS_TERMINATE = 0x0001
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if h:
            ctypes.windll.kernel32.TerminateProcess(h, 99)
            ctypes.windll.kernel32.CloseHandle(h)
            return
    import signal

    os.kill(pid, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)


def _raise_priority():
    if sys.platform.startswith("win"):
        try:
            import ctypes

            HIGH_PRIORITY_CLASS = 0x80
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), HIGH_PRIORITY_CLASS)
        except Exception:
            pass


def start_guard(hb: Heartbeat, timeout_ms: float = 1500, log_path: Optional[str] = None,
                pid: Optional[int] = None) -> subprocess.Popen:
    """pid: the process that owns the Interception handles (default: this one)."""
    cmd = [sys.executable, "-m", "utils.input_guard", "--pid", str(pid or os.getpid()), "--shm", hb.name,
           "--timeout-ms", str(timeout_ms)]
    if log_path:
        cmd += ["--log", str(log_path)]
    root = Path(__file__).resolve().parents[1]
    # No console window of its own when the recorder has none (started from the desktop app).
    return subprocess.Popen(cmd, cwd=str(root), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def guard_main(pid: int, shm_name: str, timeout_ms: float, log_path: Optional[str], poll_ms: float = 20):
    def log(msg):
        line = f"[input_guard {datetime.now().isoformat(timespec='milliseconds')}] {msg}"
        print(line, flush=True)
        if log_path:
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    _raise_priority()
    hb = Heartbeat.attach(shm_name)
    timeout_ns = int(timeout_ms * 1e6)
    max_age = 0
    try:
        while True:
            time.sleep(poll_ms / 1000.0)
            if not _pid_alive(pid):
                return 0
            t_ns, state = hb.read()
            if state == STATE_STOPPED:
                return 0
            if state != STATE_ACTIVE:
                continue
            age = time.perf_counter_ns() - t_ns
            max_age = max(max_age, age)
            if age > timeout_ns:
                # Confirm on a fresh read so a single odd sample can never kill a live loop.
                time.sleep(poll_ms / 1000.0)
                t_ns, state = hb.read()
                age = time.perf_counter_ns() - t_ns
                if state != STATE_ACTIVE or age <= timeout_ns:
                    continue
                log(f"input loop silent for {age / 1e6:.0f} ms (> {timeout_ms:.0f} ms); terminating pid {pid} "
                    f"so Windows releases the keyboard and mouse")
                _terminate(pid)
                return 2
    finally:
        hb.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, required=True)
    ap.add_argument("--shm", required=True)
    ap.add_argument("--timeout-ms", type=float, default=1500)
    ap.add_argument("--log", default=None)
    a = ap.parse_args()
    sys.exit(guard_main(a.pid, a.shm, a.timeout_ms, a.log))


if __name__ == "__main__":
    main()
