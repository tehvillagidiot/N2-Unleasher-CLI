"""Zero-GTK Mlucas (Prime95 ARM64) torture-test engine for N2-Unleasher.

Ports the verified Lucas-Lehmer FFT stability logic from prime95-arm64-gui.py
so both the GTK3 GUI and the headless CLI share the exact same runner.
32K is intentionally excluded due to a stale reference residue in Ubuntu's
mlucas 20.1.1 build.
"""

import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from n2_unleasher import hardware as hw

MLUCAS_DEFAULT_PATHS = [
    os.path.expanduser("~/.local/bin/mlucas"),
    shutil.which("mlucas") or "",
    "/usr/bin/mlucas",
]

PROFILES = {
    "small": {
        "label": "Small FFTs (max FPU heat, L1/L2 cache)",
        "steps": [(40, 10000), (48, 10000), (56, 10000), (64, 10000)],
    },
    "large": {
        "label": "In-place Large FFTs (high heat + L2/RAM bus)",
        "steps": [
            (128, 1000),
            (192, 1000),
            (256, 1000),
            (384, 1000),
            (512, 100),
            (768, 100),
            (1024, 100),
        ],
    },
    "blend": {
        "label": "Blend (CPU + cache + RAM stress)",
        "steps": [
            (48, 10000),
            (64, 10000),
            (96, 1000),
            (128, 1000),
            (256, 1000),
            (512, 100),
            (1024, 100),
        ],
    },
}

VERIFIED_CUSTOM_FFTS = [40, 48, 56, 64, 80, 96, 112, 128, 192, 256, 384, 512, 768, 1024]
VALID_ITERS = [100, 1000, 10000]

ERROR_PATTERNS = [
    re.compile(r"Res64\s+Error", re.IGNORECASE),
    re.compile(r"MISMATCH", re.IGNORECASE),
    re.compile(r"ROUND[- ]?OFF", re.IGNORECASE),
    re.compile(r"excessive\s+roundoff", re.IGNORECASE),
    re.compile(r"HARDWARE\s+ERROR", re.IGNORECASE),
    re.compile(r"\bFATAL\b", re.IGNORECASE),
    re.compile(r"Assertion\s+failed", re.IGNORECASE),
    re.compile(r"^\s*ERROR:", re.IGNORECASE),
]

RES64_RE = re.compile(
    r"Res64:\s*([0-9A-Fa-f]+)\..*?AvgMaxErr\s*=\s*(\d+(?:\.\d+)?)\..*?MaxErr\s*=\s*(\d+(?:\.\d+)?)"
)
MERS_RE = re.compile(r"(M\d+):\s*using FFT length\s+(\d+K)")
CLOCKS_RE = re.compile(r"Clocks\s*=\s*([0-9:.]+)")


def find_mlucas():
    for path in MLUCAS_DEFAULT_PATHS:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return os.path.realpath(path)
    return None


def is_real_error_line(line):
    for pat in ERROR_PATTERNS:
        if pat.search(line):
            return True
    return False


def format_elapsed(seconds):
    s = int(max(0, seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}"


def select_target_cpus(mode="all", thread_count=None):
    """Return sorted target CPU IDs for mode in ('all', 'big', 'little') or count (big first)."""
    topo = hw.get_cpu_topology()
    all_cpus = sorted({c for cl in topo for c in cl["cpus"]})
    if not all_cpus:
        all_cpus = list(range(os.cpu_count() or 1))
    big_cpus = sorted(c for cl in topo if cl["tier"] == "big" for c in cl["cpus"])
    little_cpus = sorted(c for cl in topo if cl["tier"] != "big" for c in cl["cpus"])

    if thread_count is not None and thread_count > 0:
        ordered = big_cpus + little_cpus
        if not ordered:
            ordered = all_cpus
        return ordered[: min(int(thread_count), len(ordered))]
    if mode == "big":
        return big_cpus
    if mode == "little":
        return little_cpus
    return all_cpus


def cpu_label_map():
    mapping = {}
    for c in hw.get_cpu_topology():
        for cpu in c["cpus"]:
            mapping[cpu] = c["label"]
    return mapping


class MlucasWorkerState:
    def __init__(self, idx, cpu_id, cluster_label, work_dir):
        self.idx = idx
        self.cpu_id = cpu_id
        self.cluster_label = cluster_label
        self.work_dir = work_dir
        self.state = "READY"
        self.current_test = "-"
        self.passes = 0
        self.errors = 0
        self.max_err = "-"
        self.last_res64 = "-"
        self.last_line = "Idle"
        self.stop_event = threading.Event()
        self.proc = None
        self.proc_lock = threading.Lock()
        self.thread = None


class MlucasRunner:
    """Runs pinned multi-core Mlucas workers with thermal cutoff & Res64 checking."""

    def __init__(
        self,
        mlucas_path=None,
        on_worker_update=None,
        on_worker_log=None,
        on_summary_log=None,
        on_error=None,
        on_all_done=None,
    ):
        self.mlucas_path = mlucas_path or find_mlucas()
        self.on_worker_update = on_worker_update
        self.on_worker_log = on_worker_log
        self.on_summary_log = on_summary_log
        self.on_error = on_error
        self.on_all_done = on_all_done

        self.running = False
        self.stop_reason = None
        self.start_time = None
        self.session_dir = None
        self.workers = []
        self.total_passes = 0
        self.total_errors = 0
        self.stop_on_error = False
        self.thermal_cutoff_c = 85.0
        self.duration_s = 0.0
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._monitor_thread = None

    def _log_summary(self, msg):
        if self.on_summary_log:
            self.on_summary_log(msg)

    def _log_worker(self, w, line):
        if self.on_worker_log:
            self.on_worker_log(w, line)

    def _notify_worker(self, w):
        if self.on_worker_update:
            self.on_worker_update(w)

    def _terminate_worker_proc(self, w):
        with w.proc_lock:
            proc = w.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.05)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    def _cleanup_session_dir(self):
        if self.session_dir and os.path.isdir(self.session_dir):
            shutil.rmtree(self.session_dir, ignore_errors=True)
            self.session_dir = None

    def start(
        self,
        steps,
        cpus,
        mode_name="Small FFTs",
        target_nice=0,
        thermal_cutoff_c=85.0,
        stop_on_error=False,
        duration_s=0.0,
        allow_pkexec_renice=False,
        renice_callback=None,
    ):
        if self.running:
            return False, "Mlucas runner is already running."
        if not self.mlucas_path:
            return False, "mlucas binary not found. Install Mlucas to ~/.local/bin/mlucas."
        if not cpus:
            return False, "No CPU cores selected."
        if not steps:
            return False, "No FFT steps provided."

        cur_nice = os.getpriority(os.PRIO_PROCESS, 0)
        worker_nice = int(target_nice)
        if worker_nice < cur_nice:
            if os.geteuid() == 0:
                try:
                    os.setpriority(os.PRIO_PROCESS, 0, worker_nice)
                    cur_nice = os.getpriority(os.PRIO_PROCESS, 0)
                    worker_nice = cur_nice
                except OSError:
                    worker_nice = cur_nice
            elif renice_callback is not None:
                try:
                    res = renice_callback(os.getpid(), worker_nice)
                    if isinstance(res, dict) and res.get("ok"):
                        cur_nice = os.getpriority(os.PRIO_PROCESS, 0)
                        worker_nice = cur_nice
                        self._log_summary(
                            f"Elevated session priority to nice {cur_nice} via authenticated helper (no extra prompt)."
                        )
                    else:
                        worker_nice = cur_nice
                        err = res.get("error", "failed") if isinstance(res, dict) else "failed"
                        self._log_summary(
                            f"WARN: Helper renice failed ({err}); continuing at nice {cur_nice}."
                        )
                except Exception as exc:
                    worker_nice = cur_nice
                    self._log_summary(
                        f"WARN: Helper renice error ({exc}); continuing at nice {cur_nice}."
                    )
            elif allow_pkexec_renice:
                pkexec = shutil.which("pkexec")
                if pkexec:
                    self._log_summary(
                        f"Requesting nice {worker_nice} via pkexec (one-time prompt for this session)..."
                    )
                    try:
                        res = subprocess.run(
                            [pkexec, "renice", "-n", str(worker_nice), "-p", str(os.getpid())],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=60,
                        )
                        if res.returncode == 0:
                            cur_nice = os.getpriority(os.PRIO_PROCESS, 0)
                            worker_nice = cur_nice
                            self._log_summary(
                                f"Elevated session priority to nice {cur_nice} (workers inherit it)."
                            )
                        else:
                            worker_nice = cur_nice
                            self._log_summary(
                                f"WARN: pkexec renice cancelled/failed; continuing at nice {cur_nice}."
                            )
                    except Exception as exc:
                        worker_nice = cur_nice
                        self._log_summary(
                            f"WARN: pkexec renice error ({exc}); continuing at nice {cur_nice}."
                        )
                else:
                    worker_nice = cur_nice
                    self._log_summary(f"WARN: pkexec not found; continuing at nice {cur_nice}.")
            else:
                worker_nice = cur_nice
                self._log_summary(
                    f"WARN: Negative nice requested without root; continuing at nice {cur_nice}."
                )

        self._stop_evt.clear()
        self.workers = []
        self.total_passes = 0
        self.total_errors = 0
        self.stop_reason = None
        self.stop_on_error = bool(stop_on_error)
        self.thermal_cutoff_c = float(thermal_cutoff_c) if thermal_cutoff_c else None
        self.duration_s = float(duration_s or 0.0)
        self.start_time = time.monotonic()
        self.session_dir = tempfile.mkdtemp(prefix=f"n2u-mlucas-{os.getpid()}-")
        self.running = True

        labels = cpu_label_map()
        cpu_str = ",".join(str(c) for c in cpus)
        step_desc = ", ".join(f"{f}K×{it}" for f, it in steps)
        self._log_summary(
            f"Starting Mlucas: mode={mode_name}, workers={len(cpus)} (CPUs {cpu_str}), nice={worker_nice}"
        )
        self._log_summary(f"Verified FFT cycle: {step_desc}")

        for idx, cpu_id in enumerate(cpus, start=1):
            wdir = os.path.join(self.session_dir, f"worker-cpu{cpu_id}")
            os.makedirs(wdir, exist_ok=True)
            w = MlucasWorkerState(idx, cpu_id, labels.get(cpu_id, "ARM"), wdir)
            w.state = "RUNNING"
            w.last_line = "Starting..."
            self.workers.append(w)

        for w in self.workers:
            t = threading.Thread(
                target=self._worker_loop, args=(w, list(steps), worker_nice), daemon=True
            )
            w.thread = t
            t.start()

        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor_thread.start()
        return True, "Started"

    def _monitor_loop(self):
        while not self._stop_evt.is_set() and self.running:
            elapsed = time.monotonic() - (self.start_time or time.monotonic())
            if self.duration_s > 0 and elapsed >= self.duration_s:
                self.stop(f"Duration reached ({int(self.duration_s)}s)")
                break
            if self.thermal_cutoff_c is not None:
                temps = hw.get_thermal_zones()
                cpu_t = temps["cpu"]
                if cpu_t is not None and cpu_t >= self.thermal_cutoff_c:
                    msg = (
                        f"THERMAL CUTOFF: CPU reached {cpu_t:.1f} C "
                        f"(>= {self.thermal_cutoff_c:.0f} C)"
                    )
                    self.stop(msg)
                    break
            time.sleep(0.5)

    def _record_error(self, w, reason):
        with self._lock:
            w.errors += 1
            self.total_errors += 1
            w.state = "HARDWARE ERROR"
            w.last_line = reason
        self._notify_worker(w)
        self._log_worker(w, f"*** HARDWARE ERROR *** {reason}")
        self._log_summary(
            f"HARDWARE ERROR on Worker #{w.idx} (CPU {w.cpu_id}, {w.cluster_label}): {reason}"
        )
        if self.on_error:
            self.on_error(w, reason)
        if self.stop_on_error:
            self.stop(f"Stopped on first error (CPU {w.cpu_id})")

    def _worker_loop(self, w, steps, worker_nice):
        stdbuf = shutil.which("stdbuf")
        env = os.environ.copy()
        # Trailing slash is mandatory for mlucas MLUCAS_PATH
        env["MLUCAS_PATH"] = w.work_dir.rstrip("/") + "/"

        step_idx = 0
        worker_failed = False

        while not w.stop_event.is_set():
            fft_k, iters = steps[step_idx % len(steps)]
            step_idx += 1
            test_desc = f"{fft_k}K × {iters}"

            w.current_test = test_desc
            w.last_line = f"Running {test_desc}..."
            self._notify_worker(w)
            self._log_worker(w, f"=== Starting {test_desc} on CPU {w.cpu_id} ===")

            cmd = [
                self.mlucas_path,
                "-fftlen",
                str(fft_k),
                "-iters",
                str(iters),
                "-radset",
                "0",
                "-cpu",
                str(w.cpu_id),
            ]
            if stdbuf:
                cmd = [stdbuf, "-oL", "-eL"] + cmd

            def _apply_nice(target=worker_nice):
                try:
                    cur = os.getpriority(os.PRIO_PROCESS, 0)
                    if target >= cur:
                        os.setpriority(os.PRIO_PROCESS, 0, target)
                except OSError:
                    pass

            try:
                proc = subprocess.Popen(
                    cmd,
                    env=env,
                    cwd=w.work_dir,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    start_new_session=True,
                    preexec_fn=_apply_nice,
                )
            except Exception as exc:
                self._record_error(w, f"Failed to launch mlucas: {exc}")
                worker_failed = True
                break

            with w.proc_lock:
                w.proc = proc

            saw_res64 = False
            saw_error_line = None
            last_clocks = None
            last_max_err = None
            last_res64 = None

            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if w.stop_event.is_set():
                        break
                    line = raw_line.rstrip("\r\n")
                    if not line:
                        continue
                    if MERS_RE.search(line) or any(
                        k in line
                        for k in (
                            "Res64",
                            "Clocks",
                            "iterations of",
                            "Set affinity",
                            "Using complex",
                            "ERROR",
                            "FATAL",
                            "Assertion",
                            "MISMATCH",
                            "ROUND",
                        )
                    ):
                        self._log_worker(w, line)

                    rm = RES64_RE.search(line)
                    if rm:
                        saw_res64 = True
                        last_res64 = rm.group(1)
                        last_max_err = float(rm.group(3))

                    cm = CLOCKS_RE.search(line)
                    if cm:
                        last_clocks = cm.group(1)

                    if is_real_error_line(line):
                        saw_error_line = line
                        break
            finally:
                if w.stop_event.is_set() or saw_error_line:
                    self._terminate_worker_proc(w)
                rc = proc.wait()
                with w.proc_lock:
                    w.proc = None

            if w.stop_event.is_set():
                break
            if saw_error_line:
                self._record_error(w, f"{test_desc}: {saw_error_line}")
                worker_failed = True
                break
            if rc != 0:
                self._record_error(w, f"{test_desc}: mlucas exited abnormally (code {rc})")
                worker_failed = True
                break
            if not saw_res64:
                self._record_error(w, f"{test_desc}: missing Res64 verification line")
                worker_failed = True
                break

            with self._lock:
                w.passes += 1
                self.total_passes += 1
                w.last_res64 = last_res64 or "-"
                w.max_err = f"{last_max_err:.3f}" if last_max_err is not None else "-"
                clk_txt = f" in {last_clocks}" if last_clocks else ""
                if last_max_err is not None and last_max_err >= 0.45:
                    w.last_line = f"PASS {test_desc}{clk_txt} (HIGH MaxErr={last_max_err:.3f}!)"
                    warn = True
                else:
                    w.last_line = f"PASS {test_desc}{clk_txt} (Res64 {w.last_res64})"
                    warn = False
            if warn:
                self._log_summary(
                    f"WARN Worker #{w.idx} (CPU {w.cpu_id}): high MaxErr={last_max_err:.3f} on {test_desc}"
                )
            self._notify_worker(w)

        if not worker_failed:
            with self._lock:
                if w.errors == 0:
                    w.state = "STOPPED"
                    w.last_line = f"Stopped ({w.passes} pass{'es' if w.passes != 1 else ''} completed)"
            self._notify_worker(w)
        self._check_all_done()

    def _check_all_done(self):
        done_now = False
        with self._lock:
            if not self.running:
                return
            any_alive = any(
                w.state == "RUNNING" and (w.thread is not None and w.thread.is_alive())
                for w in self.workers
            )
            if not any_alive:
                self.running = False
                self._stop_evt.set()
                done_now = True
        if done_now:
            self._cleanup_session_dir()
            elapsed = format_elapsed(time.monotonic() - (self.start_time or time.monotonic()))
            self._log_summary(
                f"Mlucas finished ({self.stop_reason or 'Done'}). "
                f"Elapsed={elapsed}, Passes={self.total_passes}, Errors={self.total_errors}."
            )
            if self.on_all_done:
                self.on_all_done(self.stop_reason or "Done", self.total_passes, self.total_errors)

    def stop(self, reason="Stopped by user"):
        with self._lock:
            if not self.running and not self.workers:
                return
            if self.stop_reason is None:
                self.stop_reason = reason
                log_it = True
            else:
                log_it = False
            workers = list(self.workers)
        if log_it:
            self._log_summary(reason)
        self._stop_evt.set()
        for w in workers:
            w.stop_event.set()
        threading.Thread(target=self._stop_workers_bg, args=(workers,), daemon=True).start()

    def _stop_workers_bg(self, workers):
        for w in workers:
            self._terminate_worker_proc(w)
        for w in workers:
            if w.thread is not None and w.thread.is_alive():
                w.thread.join(timeout=2.0)
        self._check_all_done()

    def stop_sync(self, reason="Shutdown"):
        """Synchronously stop all workers (used on window close / SIGINT)."""
        with self._lock:
            if self.stop_reason is None:
                self.stop_reason = reason
            workers = list(self.workers)
        self._stop_evt.set()
        for w in workers:
            w.stop_event.set()
        for w in workers:
            self._terminate_worker_proc(w)
        for w in workers:
            if w.thread is not None and w.thread.is_alive():
                w.thread.join(timeout=1.5)
        with self._lock:
            self.running = False
        self._cleanup_session_dir()


def selftest_mlucas():
    """Run one quick 64K x 100 iters Res64 pass if mlucas is installed."""
    mlucas = find_mlucas()
    if not mlucas:
        return True, "SKIP (mlucas binary not installed)"
    cpus = select_target_cpus("big") or select_target_cpus("all")
    test_cpu = cpus[0] if cpus else 0
    tmp_dir = tempfile.mkdtemp(prefix="n2u-mlucas-selftest-")
    try:
        env = os.environ.copy()
        env["MLUCAS_PATH"] = tmp_dir.rstrip("/") + "/"
        cmd = [mlucas, "-fftlen", "64", "-iters", "100", "-radset", "0", "-cpu", str(test_cpu)]
        t0 = time.monotonic()
        proc = subprocess.run(
            cmd,
            env=env,
            cwd=tmp_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
        )
        elapsed = time.monotonic() - t0
        out = proc.stdout or ""
        rm = RES64_RE.search(out)
        errs = [ln.strip() for ln in out.splitlines() if is_real_error_line(ln)]
        if proc.returncode != 0:
            return False, f"mlucas exited {proc.returncode}"
        if errs:
            return False, f"mlucas error(s): {errs}"
        if not rm:
            return False, "mlucas did not emit a Res64 verification line"
        return (
            True,
            f"PASS in {elapsed:.2f}s (CPU {test_cpu}, 64K x 100, Res64={rm.group(1)}, MaxErr={rm.group(3)})",
        )
    except Exception as exc:
        return False, str(exc)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
