"""Measure Wardogs FPS through Windows' built-in DXGI ETW provider.

No injection, no hooks, no game-file changes.  A short ETW trace is started
with logman, converted to CSV with tracerpt, and the successful Present calls
for the game process are counted.  The sampler runs at below-normal priority
and is idle whenever the game is not running.

Lifecycle guarantee: an ETW session can outlive this process (hard kill,
crash, force-closed console) and then keep appending system-wide DXGI events
to its .etl until the machine reboots.  Each such orphan used to leave a
multi-GB file behind, because cleanup only ever touched the *current* PID's
session and files.  The sampler therefore now

* stops every leftover ``WardogsFPS_*`` session before starting its own,
* sweeps stale ``fps_*.etl`` / ``fps_*.csv`` files out of the temp dir,
* aborts a trace that grows past ``MAX_ETL_BYTES``, and
* registers an ``atexit`` hook so a normal exit always drops the session.
"""

from __future__ import annotations

import atexit
import csv
import ctypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

TMP_DIR_NAME = "wardogs_cash_tracker"
SESSION_PREFIX = "WardogsFPS_"
TRACE_FILE_RE = re.compile(r"^fps_(\d+)\.(?:etl|csv)$", re.IGNORECASE)
# A healthy 4-second DXGI trace is ~2.5 MB.  The cap exists only to stop a
# runaway session, so it sits far below the multi-GB files this bug produced.
MAX_ETL_BYTES = 64 * 1024 * 1024
STOP_ATTEMPTS = 3
STOP_RETRY_DELAY = 0.3

# Microsoft-Windows-DXGI "Present" stop event IDs, most specific first.  Older
# builds emit 179; Windows 26100 emits 145 for the main swapchain and 139 for
# the alternate path.  Only the first ID with usable samples is counted, so a
# process that logs several of them is never double counted.
PRESENT_EVENT_IDS = ("179", "145", "139")


def _hidden_startupinfo():
    """Hide console windows even when a child process creates its own."""
    if os.name != "nt":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info
THREAD_PRIORITY_BELOW_NORMAL = -1

SYSTEM_ROOT = os.environ.get("SystemRoot", r"C:\Windows")
SYSTEM32 = os.path.join(SYSTEM_ROOT, "System32")
LOGMAN = shutil.which("logman") or os.path.join(SYSTEM32, "logman.exe")
TRACEPRT = shutil.which("tracerpt") or os.path.join(SYSTEM32, "tracerpt.exe")


def _quote(command: list[str]) -> str:
    return subprocess.list2cmdline(command)


def _run(command: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS,
        startupinfo=_hidden_startupinfo(),
    )


def find_pid(process_name: str):
    """Return the PID of the first process with this exe name, or None."""
    try:
        result = _run(
            [
                "tasklist",
                "/FI",
                f"IMAGENAME eq {process_name}",
                "/FO",
                "CSV",
                "/NH",
            ],
            timeout=10.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for row in csv.reader(result.stdout.splitlines()):
        if len(row) >= 2 and row[0].strip().lower() == process_name.lower():
            try:
                return int(row[1])
            except ValueError:
                return None
    return None


def parse_session_names(text: str) -> list[str]:
    """Return the Wardogs trace session names found in ``logman query -ets``."""
    names: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if parts and parts[0].startswith(SESSION_PREFIX):
            names.append(parts[0])
    return names


def _stop_named_session(name: str, runner=_run) -> bool:
    """Stop one ETW session, retrying; True once logman reports success."""
    for _ in range(STOP_ATTEMPTS):
        try:
            result = runner([LOGMAN, "stop", name, "-ets"], timeout=10.0)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            return True
        time.sleep(STOP_RETRY_DELAY)
    return False


def stop_orphan_sessions(own_session: str, runner=_run) -> list[str]:
    """Stop every leftover ``WardogsFPS_*`` session except ``own_session``.

    Returns the names actually stopped.  Failures are swallowed on purpose: a
    session we cannot reach must never break the FPS readout.
    """
    try:
        result = runner([LOGMAN, "query", "-ets"], timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return []
    names = parse_session_names(getattr(result, "stdout", "") or "")
    stopped: list[str] = []
    for name in names:
        if name == own_session:
            continue
        if _stop_named_session(name, runner=runner):
            stopped.append(name)
    return stopped


def live_trace_pids(runner=_run) -> set[int]:
    """PIDs whose ``WardogsFPS_<pid>`` trace session is currently running."""
    try:
        result = runner([LOGMAN, "query", "-ets"], timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return set()
    pids: set[int] = set()
    for name in parse_session_names(getattr(result, "stdout", "") or ""):
        try:
            pids.add(int(name[len(SESSION_PREFIX):]))
        except ValueError:
            continue
    return pids


def sweep_tmp_dir(tmp, keep=frozenset(), is_alive=None) -> int:
    """Delete stale ``fps_<pid>.etl`` / ``fps_<pid>.csv`` files from *tmp*.

    ``keep`` holds exact filenames to preserve.  When ``is_alive`` is given,
    files whose PID still exists are preserved too.  Returns bytes freed.
    """
    tmp = Path(tmp)
    if not tmp.is_dir():
        return 0
    keep = set(keep)
    freed = 0
    try:
        entries = list(tmp.iterdir())
    except OSError:
        return 0
    for path in entries:
        match = TRACE_FILE_RE.match(path.name)
        if not match or path.name in keep:
            continue
        if is_alive is not None and is_alive(int(match.group(1))):
            continue
        try:
            size = path.stat().st_size
            path.unlink()
            freed += size
        except OSError:
            continue
    return freed


class FpsSampler(threading.Thread):
    """Background sampler that calls ``callback(fps_or_None)``."""

    def __init__(
        self,
        process_name: str,
        interval: float = 4.0,
        callback=None,
        pause: float = 1.0,
    ):
        super().__init__(daemon=True, name="wardogs-fps")
        self.process_name = process_name
        self.interval = max(1.0, float(interval))
        self.pause = max(0.0, float(pause))
        self.callback = callback
        self.fps: float | None = None
        self.error: str | None = None
        self._stop_event = threading.Event()
        self._tmp = Path(tempfile.gettempdir()) / TMP_DIR_NAME
        self._etl = self._tmp / f"fps_{os.getpid()}.etl"
        self._csv = self._tmp / f"fps_{os.getpid()}.csv"
        self._session = f"{SESSION_PREFIX}{os.getpid()}"
        self._own_files = {self._etl.name, self._csv.name}
        self._cap_hit = False
        self._atexit_registered = False

    # ------------------------------------------------------------- public
    def stop(self) -> None:
        if not self.is_alive():
            return
        self._stop_event.set()
        self.join(timeout=4.0)

    # ------------------------------------------------------------ internals
    def _stop_session(self) -> bool:
        """Stop our own trace session, retrying; True once logman accepts it."""
        return _stop_named_session(self._session)

    def _sweep(self) -> int:
        """Drop traces leaked by dead runs.  Never touches our own files.

        A file is only spared when its PID still owns a *running* trace
        session; a reused PID must not keep a 7 GB leak alive.
        """
        live = live_trace_pids()
        return sweep_tmp_dir(
            self._tmp, keep=self._own_files, is_alive=lambda pid: pid in live
        )

    def _wait_tracing(self, timeout: float) -> bool:
        """Wait out the sampling window; True if stop was requested.

        Bails out early once the trace passes ``MAX_ETL_BYTES``: that only
        happens when the session is not being torn down as it should be.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._stop_event.wait(min(0.25, remaining)):
                return True
            try:
                if self._etl.stat().st_size > MAX_ETL_BYTES:
                    self._cap_hit = True
                    return False
            except OSError:
                continue

    def _atexit_cleanup(self) -> None:
        """Last line of defence when the thread never reaches its finally."""
        try:
            _stop_named_session(self._session)
        finally:
            self._cleanup()

    def _start_session(self) -> bool:
        try:
            result = _run(
                [
                    LOGMAN,
                    "start",
                    self._session,
                    "-p",
                    "Microsoft-Windows-DXGI",
                    "-o",
                    str(self._etl),
                    "-ets",
                ],
                timeout=10.0,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def _count_presents(self, pid: int):
        """Frames per second for *pid* from the converted trace.

        Returns None when no ``Present`` stop event for this PID was actually
        displayed, which is what the overlay shows while the game is loading.
        """
        try:
            result = _run(
                [
                    TRACEPRT,
                    str(self._etl),
                    "-o",
                    str(self._csv),
                    "-of",
                    "CSV",
                    "-y",
                ],
                timeout=30.0,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None

        series: dict[str, list[int]] = {}
        try:
            with open(self._csv, "r", encoding="utf-8", errors="replace", newline="") as handle:
                for row in csv.reader(handle):
                    if len(row) < 20:
                        continue
                    if row[0].strip() != "Microsoft-Windows-DXGI":
                        continue
                    event_id = row[2].strip()
                    if event_id not in PRESENT_EVENT_IDS:
                        continue
                    try:
                        if int(row[9], 16) != pid:
                            continue
                        if int(row[19].strip(), 0) != 0:  # m_Ret != 0: not displayed
                            continue
                        series.setdefault(event_id, []).append(int(row[16]))
                    except ValueError:
                        continue
        except OSError:
            return None

        for event_id in PRESENT_EVENT_IDS:
            times = series.get(event_id)
            if not times or len(times) < 2:
                continue
            span = (times[-1] - times[0]) / 10_000_000.0
            if span <= 0:
                continue
            return (len(times) - 1) / span
        return None

    def _set(self, fps, error) -> None:
        self.fps = fps
        self.error = error
        if self.callback is not None:
            try:
                self.callback(fps)
            except Exception:
                pass

    def _cleanup(self) -> None:
        # Windows keeps a trace file locked for a moment after logman stops,
        # so a single unlink can fail and silently leave the file behind.
        for path in (self._etl, self._csv):
            for _ in range(5):
                try:
                    path.unlink(missing_ok=True)
                    break
                except OSError:
                    time.sleep(0.05)

    def run(self) -> None:
        try:
            ctypes.windll.kernel32.SetThreadPriority(
                ctypes.windll.kernel32.GetCurrentThread(),
                THREAD_PRIORITY_BELOW_NORMAL,
            )
        except Exception:
            pass

        try:
            self._tmp.mkdir(parents=True, exist_ok=True)
            atexit.register(self._atexit_cleanup)
            self._atexit_registered = True
            # Take down anything a previous run left behind *before* starting
            # ours: an orphaned session keeps appending system-wide DXGI
            # events to its .etl until Windows reboots.
            stop_orphan_sessions(self._session)
            self._sweep()

            while not self._stop_event.is_set():
                pid = find_pid(self.process_name)
                if not pid:
                    self._set(None, None)
                    self._sweep()
                    self._stop_event.wait(1.5)
                    continue

                self._cleanup()
                self._stop_session()
                if not self._start_session():
                    self._set(None, "logman could not start the DXGI trace")
                    self._stop_event.wait(15.0)
                    continue

                stopped = self._wait_tracing(self.interval)
                self._stop_session()
                if stopped:
                    break

                if self._cap_hit:
                    self._cap_hit = False
                    self._cleanup()
                    self._set(None, "trace exceeded size cap and was discarded")
                    self._stop_event.wait(self.pause)
                    continue

                fps = self._count_presents(pid)
                if fps is None:
                    self._set(None, "no Present events captured")
                else:
                    self._set(fps, None)

                self._sweep()
                self._stop_event.wait(self.pause)
        finally:
            self._stop_session()
            self._cleanup()
            if self._atexit_registered:
                self._atexit_registered = False
                try:
                    atexit.unregister(self._atexit_cleanup)
                except Exception:
                    pass
