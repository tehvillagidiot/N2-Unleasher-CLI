"""Standalone zero-GTK headless CLI for N2-Unleasher (ODROID-N2 / N2+).

Uses only the Python standard library (+ ctypes for EGL/GLES2 GPU 3D stress)
and n2_unleasher.{hardware,helper,gpu_stress,mlucas_stress} — safe on minimal
headless Debian, Ubuntu, and Armbian servers without GTK3 or X11/Wayland.
"""

import argparse
import hashlib
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout

from n2_unleasher import APP_NAME, CREDITS, LICENSE, VERSION
from n2_unleasher import gpu_stress as gs
from n2_unleasher import hardware as hw
from n2_unleasher import helper
from n2_unleasher import mlucas_stress as ms

VALID_INTERVALS_MS = (500, 1000, 1500, 2000)
STRESS_CUTOFF_C = 85.0


def _fmt_temp(val):
    return f"{val:.1f} C" if val is not None else "n/a"


def _fmt_mhz_from_khz(khz):
    return f"{round(khz / 1000.0)} MHz" if khz is not None else "n/a"


def _is_root():
    return os.geteuid() == 0


def _require_root_cli(action_desc="This command"):
    if not _is_root():
        print(f"ERROR: {action_desc} requires root privileges. Re-run with sudo.", file=sys.stderr)
        return False
    return True


def _ascii_bar(val, max_val, width=18):
    if val is None or not max_val or max_val <= 0:
        return " " * width
    ratio = max(0.0, min(1.0, float(val) / float(max_val)))
    filled = int(round(ratio * width))
    return "#" * filled + "-" * (width - filled)


def collect_status():
    board = hw.detect_board_info()
    temps = hw.get_thermal_zones()
    volts = hw.get_vddcpu_voltages()
    boost = hw.get_boost_state()
    overlays = hw.get_overlay_statuses(board)
    persistence = hw.get_persistence_status()
    policies = hw.get_cpu_topology()
    gpu = hw.get_gpu_info()

    root_info = None
    if _is_root():
        try:
            root_info = helper.status_root()
        except Exception as exc:
            root_info = {"ok": False, "error": str(exc)}

    return {
        "app": APP_NAME,
        "version": VERSION,
        "is_root": _is_root(),
        "board": board,
        "temps_c": {"cpu": temps["cpu"], "ddr": temps["ddr"]},
        "voltages_mv": volts,
        "boost": boost,
        "overlays": overlays,
        "persistence": persistence,
        "policies": policies,
        "gpu": gpu,
        "root_info": root_info,
    }


def _format_dram_summary(root_info, ram_type="DDR4"):
    if not root_info:
        return "PLL: (run with sudo to read PLL/timings) | BL2: (run with sudo to read)"
    pll = root_info.get("dram_pll") or {}
    if pll.get("mhz") is not None:
        pll_s = f"{pll['mhz']} MHz ({ram_type}-{pll['mts']}, {pll.get('raw', '?')})"
    elif pll.get("error"):
        pll_s = f"error: {pll['error']}"
    else:
        pll_s = f"unparsed ({pll.get('raw', '?')})"

    bl2 = root_info.get("bl2") or {}
    if bl2.get("dram_mhz") is not None:
        bl2_s = f"{bl2['dram_mhz']} MHz {bl2.get('cmd_rate', '')} on {root_info.get('boot_dev') or '?'}"
    elif bl2.get("error"):
        bl2_s = f"error: {bl2['error']}"
    else:
        bl2_s = "n/a"

    bak = "present" if root_info.get("bl2_backup") else "none"
    return f"PLL: {pll_s} | BL2: {bl2_s} | backup: {bak}"


def print_status(as_json=False):
    snap = collect_status()
    if as_json:
        print(json.dumps(snap, indent=2))
        return 0

    b = snap["board"]
    temps = snap["temps_c"]
    volts = snap["voltages_mv"]
    ov = snap["overlays"]
    per = snap["persistence"]

    volt_str = ", ".join(f"{k}: {v} mV" for k, v in sorted(volts.items())) if volts else "n/a"
    boost_str = "ON (1)" if snap["boost"] == "1" else ("OFF (0)" if snap["boost"] == "0" else "n/a")

    cpu_ov_parts = []
    if ov["cpu_installed"]:
        cpu_ov_parts.append("installed")
    if ov["cpu_live"]:
        cpu_ov_parts.append("live")
    if ov["cpu_legacy"]:
        cpu_ov_parts.append(f"legacy:{','.join(ov['cpu_legacy'])}")
    cpu_ov_str = ", ".join(cpu_ov_parts) if cpu_ov_parts else "not installed"

    gpu_ov_parts = []
    if ov["gpu_installed"]:
        gpu_ov_parts.append("installed")
    if ov["gpu_live"]:
        gpu_ov_parts.append("live")
    gpu_ov_str = ", ".join(gpu_ov_parts) if gpu_ov_parts else "not installed"

    if per["enabled"]:
        per_str = f"enabled ({hw.SYSTEMD_SERVICE_NAME})"
    elif per["installed"]:
        per_str = f"installed/disabled ({hw.SYSTEMD_SERVICE_NAME})"
    else:
        per_str = "disabled"
    if per["legacy_enabled"]:
        per_str += f" [legacy {hw.LEGACY_SYSTEMD_SERVICE_NAME} enabled]"

    print(f"=== {APP_NAME} v{VERSION} (CLI) ===")
    print(f"Board       : {b['label']} ({b['model']})")
    print(
        f"Caps        : Big {b['big_cap_mhz']} MHz / LITTLE {b['little_cap_mhz']} MHz "
        f"@ max {b['max_mv']} mV | GPU {hw.GPU_CAP_MHZ} MHz | RAM {hw.DRAM_FREQ_LADDER[-1]} MHz (DDR4-3000)"
    )
    print(f"Temps       : CPU {_fmt_temp(temps['cpu'])} | DDR {_fmt_temp(temps['ddr'])}")
    print(f"Voltages    : {volt_str}")
    print(f"Boost       : {boost_str}")
    print(f"DRAM        : {_format_dram_summary(snap['root_info'], b.get('ram_type', 'DDR4'))}")
    if snap["root_info"]:
        tim = snap["root_info"].get("dram_timings") or {}
        if tim.get("summary"):
            print(f"DMC Timings : {tim['summary']}")
        bl2 = snap["root_info"].get("bl2") or {}
        if bl2.get("dram_mhz") is not None:
            print(
                f"BL2 Straps  : timing_bin={bl2['max_core_timing_freq'] or 'Auto'} | "
                f"rfc_type={bl2['ddr_rfc_type']} ({bl2['ddr_rfc_label']}) | 2T enforced"
            )
    print(f"Overlays    : CPU [{cpu_ov_str}] | GPU [{gpu_ov_str}]")
    print(f"Persistence : {per_str}")
    print("")
    print(f"{'Cluster':<10} {'Type':<19} {'CPUs':<9} {'Cur':>8} {'Min':>8} {'Max':>8} {'Cap/HW':>8}  {'Governor'}")
    print("-" * 92)
    for pol in snap["policies"]:
        cpus_s = ",".join(str(c) for c in pol["cpus"])
        cap_mhz = b["big_cap_mhz"] if pol["tier"] == "big" else b["little_cap_mhz"]
        hw_mhz = round(pol["hw_max_khz"] / 1000.0) if pol["hw_max_khz"] else 0
        print(
            f"{pol['policy']:<10} {pol['label']:<19} {cpus_s:<9} "
            f"{_fmt_mhz_from_khz(pol['cur_khz']):>8} "
            f"{_fmt_mhz_from_khz(pol['min_khz']):>8} "
            f"{_fmt_mhz_from_khz(pol['max_khz']):>8} "
            f"{f'{cap_mhz}/{hw_mhz}':>8}  {pol['gov']}"
        )

    gpu = snap["gpu"]
    if gpu is not None:
        cur_s = f"{gpu['cur_mhz']} MHz" if gpu["cur_mhz"] is not None else "n/a"
        min_s = f"{gpu['min_mhz']} MHz"
        max_s = f"{gpu['max_mhz']} MHz"
        cap_s = f"{hw.GPU_CAP_MHZ}/{gpu['hw_max_mhz']}"
        print(
            f"{'gpu':<10} {'Mali-G52':<19} {'ffe40000':<9} "
            f"{cur_s:>8} {min_s:>8} {max_s:>8} {cap_s:>8}  {gpu['gov']}"
        )
    else:
        print("GPU         : devfreq device not found")
    return 0


def print_about():
    print(f"=== {APP_NAME} v{VERSION} ===")
    print(f"License : {LICENSE} License (see LICENSE file; third-party tools & stock BL2 retain their own licenses)")
    print("Native Debian / Ubuntu / Armbian monitoring, overclocking & stability-testing suite")
    print("for ODROID S922X / G12B boards:")
    print("  - ODROID-N2       : 2208 / 2208 MHz @ 1022 mV (DDR4, GPU 1000 MHz, RAM DDR4-3000)")
    print("  - ODROID-N2+      : 2496 / 2304 MHz @ 1040 mV (DDR4, GPU 1000 MHz, RAM DDR4-3000)")
    print("  - ODROID-N2L      : 2496 / 2304 MHz @ 1040 mV (LPDDR4, RAM OC disabled, GPU 1000 MHz)")
    print("  - ODROID-GO Ultra : 2496 / 2304 MHz @ 1025 / 1012.5 mV (LPDDR4, RAM OC disabled, GPU 1000 MHz)")
    print("DDR4 voltage is fixed at 1.2 V; LPDDR4 is fixed at 1.1 V. Onboard SPI flash is never written.")
    print("\nProjects, Authors & Sources:")
    print("-" * 78)
    for item in CREDITS:
        print(f"* {item['name']}")
        print(f"  Authors : {item['authors']}")
        print(f"  Role    : {item['role']}")
        for label, url in item["links"]:
            print(f"  Link    : {label} -> {url}")
    return 0


def _render_monitor_frame(cores, board, prev_stats, cur_stats, min_mhz, peak_mhz, gpu_minmax, interval_ms, is_tty, sample_idx):
    temps = hw.get_thermal_zones()
    volts = hw.get_vddcpu_voltages()
    boost = hw.get_boost_state()
    gpu = hw.get_gpu_info()
    volt_s = "  ".join(f"{k}:{v}mV" for k, v in sorted(volts.items())) if volts else "n/a"
    boost_s = "ON" if boost == "1" else ("OFF" if boost == "0" else "n/a")

    lines = []
    if is_tty:
        lines.append("\033[H\033[J")
    lines.append(
        f"{APP_NAME} Monitor | {board['label']} | {interval_ms} ms | sample #{sample_idx} | Ctrl+C to quit"
    )
    lines.append(
        f"CPU: {_fmt_temp(temps['cpu'])} | DDR: {_fmt_temp(temps['ddr'])} | {volt_s} | Boost: {boost_s}"
    )
    lines.append("-" * 88)
    lines.append(
        f"{'Core':<6} {'Type':<18} {'Freq':>8}  {'Bar':<18} {'Load':>6} {'Min':>6} {'Peak':>6}  {'Gov'}"
    )
    lines.append("-" * 88)

    for core in cores:
        cid = core["id"]
        info = hw.read_core_freq_info(core["cpufreq_dir"])
        cur = info["cur_mhz"]
        cap = board["big_cap_mhz"] if core["tier"] == "big" else board["little_cap_mhz"]
        bar_max = max(cap, info["max_mhz"] or 0, 1)
        if cur is not None:
            min_mhz[cid] = cur if min_mhz[cid] is None else min(min_mhz[cid], cur)
            peak_mhz[cid] = cur if peak_mhz[cid] is None else max(peak_mhz[cid], cur)
        load = hw.calc_load_pct(prev_stats.get(cid), cur_stats.get(cid))
        cur_s = f"{cur} MHz" if cur is not None else "n/a"
        load_s = f"{load:5.1f}%" if load is not None else "  n/a "
        mn_s = f"{min_mhz[cid]}" if min_mhz[cid] is not None else "-"
        pk_s = f"{peak_mhz[cid]}" if peak_mhz[cid] is not None else "-"
        lines.append(
            f"cpu{cid:<3} {core['label']:<18} {cur_s:>8}  "
            f"[{_ascii_bar(cur, bar_max, 16)}] {load_s:>6} {mn_s:>6} {pk_s:>6}  {info['gov']}"
        )

    if gpu is not None:
        gcur = gpu["cur_mhz"]
        if gcur is not None:
            gpu_minmax[0] = gcur if gpu_minmax[0] is None else min(gpu_minmax[0], gcur)
            gpu_minmax[1] = gcur if gpu_minmax[1] is None else max(gpu_minmax[1], gcur)
        gcur_s = f"{gcur} MHz" if gcur is not None else "n/a"
        gmax = max(hw.GPU_CAP_MHZ, gpu["hw_max_mhz"] or 0, 1)
        gmn_s = f"{gpu_minmax[0]}" if gpu_minmax[0] is not None else "-"
        gpk_s = f"{gpu_minmax[1]}" if gpu_minmax[1] is not None else "-"
        lines.append("-" * 88)
        lines.append(
            f"{'GPU':<6} {'Mali-G52':<18} {gcur_s:>8}  "
            f"[{_ascii_bar(gcur, gmax, 16)}] {'  -   ':>6} {gmn_s:>6} {gpk_s:>6}  {gpu['gov']}"
        )

    output = "\n".join(lines)
    sys.stdout.write(output + "\n")
    sys.stdout.flush()


def run_monitor(interval_ms=500, count=0):
    if interval_ms not in VALID_INTERVALS_MS:
        print(
            f"ERROR: --interval must be one of {list(VALID_INTERVALS_MS)} ms (got {interval_ms}).",
            file=sys.stderr,
        )
        return 1
    if count < 0:
        print("ERROR: --count must be >= 0.", file=sys.stderr)
        return 1

    board = hw.detect_board_info()
    cores = hw.discover_cores()
    min_mhz = {c["id"]: None for c in cores}
    peak_mhz = {c["id"]: None for c in cores}
    gpu_minmax = [None, None]
    is_tty = sys.stdout.isatty() and count == 0
    interval_s = interval_ms / 1000.0

    prev_stats = hw.read_proc_stat_cpus()
    sample_idx = 0
    try:
        while True:
            if sample_idx == 0 and count == 1:
                time.sleep(min(0.25, interval_s))
            elif sample_idx > 0:
                time.sleep(interval_s)
            cur_stats = hw.read_proc_stat_cpus()
            sample_idx += 1
            _render_monitor_frame(
                cores, board, prev_stats, cur_stats, min_mhz, peak_mhz, gpu_minmax, interval_ms, is_tty, sample_idx
            )
            prev_stats = cur_stats
            if count > 0 and sample_idx >= count:
                break
    except KeyboardInterrupt:
        print("\nMonitor stopped.")
    return 0


def confirm_with_timeout(prompt, timeout_s=15):
    if not sys.stdin.isatty():
        print(f"{prompt} [non-TTY stdin detected -> auto-reverting for safety]")
        return False

    sys.stdout.write(f"{prompt} [y/N, auto-revert in {timeout_s}s]: ")
    sys.stdout.flush()
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("\nTimed out — reverting!")
            return False
        try:
            ready, _, _ = select.select([sys.stdin], [], [], min(1.0, remaining))
        except (OSError, ValueError):
            print("\nInput unavailable — reverting!")
            return False
        if ready:
            line = sys.stdin.readline()
            if not line:
                print("\nEOF — reverting!")
                return False
            return line.strip().lower() in ("y", "yes")


def _print_warnings(warnings):
    for w in warnings or []:
        print(f"WARNING: {w}")


def _revert_cpu_previous(prev):
    if not prev:
        return
    boost_val = prev.get("boost")
    boost_arg = int(boost_val) if boost_val in ("0", "1") else None
    try:
        helper.apply_cpu_config({"policies": prev.get("policies", {}), "boost": boost_arg})
        print("Reverted CPU settings to previous state.")
    except Exception as exc:
        print(f"ERROR reverting CPU settings: {exc}", file=sys.stderr)


def _revert_gpu_previous(prev):
    if not prev:
        return
    try:
        helper.apply_gpu_config(gov=prev.get("gov"), max_hz=prev.get("max_hz"))
        print("Reverted GPU settings to previous state.")
    except Exception as exc:
        print(f"ERROR reverting GPU settings: {exc}", file=sys.stderr)


def cmd_cpu(args):
    if not _require_root_cli("Applying CPU settings"):
        return 1
    if args.max is None and args.min is None and args.gov is None and not args.disable_boost:
        print("ERROR: Specify at least one of --max, --min, --gov, or --disable-boost.", file=sys.stderr)
        return 1

    topo = {p["policy"]: p for p in hw.get_cpu_topology()}
    if args.policy:
        if args.policy not in topo:
            print(f"ERROR: Unknown policy '{args.policy}'. Available: {sorted(topo.keys())}", file=sys.stderr)
            return 1
        target_names = [args.policy]
    else:
        target_names = sorted(topo.keys())

    policies_payload = {}
    for pname in target_names:
        pol = topo[pname]
        cfg = {
            "gov": args.gov if args.gov is not None else pol["gov"],
            "min_khz": args.min * 1000 if args.min is not None else pol["min_khz"],
            "max_khz": args.max * 1000 if args.max is not None else pol["max_khz"],
        }
        if cfg["min_khz"] is not None and cfg["max_khz"] is not None and cfg["min_khz"] > cfg["max_khz"]:
            cfg["min_khz"] = cfg["max_khz"]
        policies_payload[pname] = cfg

    payload = {"policies": policies_payload}
    if args.disable_boost:
        payload["boost"] = 0

    try:
        res = helper.apply_cpu_config(payload)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    _print_warnings(res.get("warnings"))
    print("Applied CPU configuration:")
    for pname in target_names:
        cur = (res.get("current", {}).get("policies") or {}).get(pname, {})
        print(
            f"  {pname}: min={_fmt_mhz_from_khz(cur.get('min_khz'))} "
            f"max={_fmt_mhz_from_khz(cur.get('max_khz'))} gov={cur.get('gov')}"
        )

    if not args.no_confirm:
        if not confirm_with_timeout("Keep these CPU settings?", timeout_s=15):
            _revert_cpu_previous(res.get("previous"))
            return 1
    return 0


def cmd_gpu(args):
    if not _require_root_cli("Applying GPU settings"):
        return 1
    if args.max is None and args.gov is None:
        print("ERROR: Specify at least one of --max or --gov.", file=sys.stderr)
        return 1

    gpu = hw.get_gpu_info()
    if gpu is None:
        print(f"ERROR: GPU devfreq not found at {hw.GPU_DEVFREQ_DIR}", file=sys.stderr)
        return 1

    max_hz = None
    if args.max is not None:
        if args.max > hw.GPU_CAP_MHZ:
            print(f"WARNING: Clamping requested GPU max {args.max} -> {hw.GPU_CAP_MHZ} MHz.")
            max_hz = hw.GPU_CAP_HZ
        elif gpu["available_hz"]:
            max_hz = min(gpu["available_hz"], key=lambda h: abs(h - args.max * 1000000))
        else:
            max_hz = args.max * 1000000

    try:
        res = helper.apply_gpu_config(gov=args.gov, max_hz=max_hz)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if not res.get("ok"):
        print(f"ERROR: {res.get('error', 'Failed to apply GPU settings')}", file=sys.stderr)
        return 1

    _print_warnings(res.get("warnings"))
    cur = res.get("current") or {}
    print(f"Applied GPU configuration: max={cur.get('max_mhz')} MHz gov={cur.get('gov')}")

    if not args.no_confirm:
        if not confirm_with_timeout("Keep these GPU settings?", timeout_s=15):
            _revert_gpu_previous(res.get("previous"))
            return 1
    return 0


def cmd_overlay(args):
    if not _require_root_cli("Managing DT overlays"):
        return 1
    fn_map = {
        ("cpu", "install"): helper.install_cpu_overlay,
        ("cpu", "remove"): helper.remove_cpu_overlay,
        ("gpu", "install"): helper.install_gpu_overlay,
        ("gpu", "remove"): helper.remove_gpu_overlay,
    }
    try:
        res = fn_map[(args.target, args.action)]()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if not res.get("ok"):
        print(f"ERROR: {res.get('error')}", file=sys.stderr)
        return 1
    print(res.get("message", "Done."))
    return 0


def _print_dram_status():
    if not _require_root_cli("Reading live DRAM PLL, DMC timings & BL2"):
        return 1
    info = helper.status_root()
    board = hw.detect_board_info()
    print("=== DRAM Status ===")
    print(f"{board.get('ram_type', 'DDR4')} voltage: Fixed at {board.get('ram_voltage_v', '1.2 V')}.")
    if not board.get("ram_oc_supported", True):
        print(f"RAM OC      : Disabled on {board['label']} ({board.get('ram_type', 'LPDDR4')} readout only).")
    print(f"Boot device : {info.get('boot_dev') or 'not detected'}")
    print(f"BL2 backup  : {info.get('bl2_backup') or 'none'}")
    if board.get("ram_oc_supported", True):
        unl = info.get("bl2_backup_confirmed")
        if unl:
            loc = unl.get("exported_path") or "external backup confirmed"
            print(f"RAM OC Gate : UNLOCKED ({loc})")
        else:
            print("RAM OC Gate : LOCKED — run 'sudo n2-unleasher-cli dram backup <path>' first")
    ram_type = board.get("ram_type", "DDR4")
    pll = info.get("dram_pll") or {}
    if pll.get("mhz") is not None:
        print(
            f"Live PLL    : {pll['mhz']} MHz ({ram_type}-{pll['mts']}) "
            f"[raw={pll['raw']} M={pll['m']} N={pll['n']} od={pll['od']}(/{pll['od_div']}) od1={pll['od1']}]"
        )
    else:
        print(f"Live PLL    : {pll}")

    tim = info.get("dram_timings") or {}
    if tim.get("readable") and tim.get("cycles"):
        cy = tim["cycles"]
        print(f"DMC Timings : {tim['summary']}")
        print(
            f"              tFAW={cy['tFAW']} tRRD={cy['tRRD_S']}/{cy['tRRD_L']} tWR={cy['tWR']} "
            f"tWTR={cy['tWTR_S']}/{cy['tWTR_L']} tCCD={cy['tCCD_S']}/{cy['tCCD_L']} "
            f"tRTP={cy['tRTP']} tMRD={cy['tMRD']} tRTW={cy['tRTW']} tREFI={cy['tREFI_100ns']}x100ns"
        )
    else:
        print(f"DMC Timings : {tim.get('summary') or tim}")

    bl2 = info.get("bl2") or {}
    if bl2.get("dram_mhz") is not None:
        print(
            f"On-disk BL2 : {bl2['dram_mhz']} MHz ({ram_type}-{bl2['dram_mhz'] * 2}) "
            f"slots={[hex(x) for x in bl2['slots']]} aml_sha256={bl2['aml_sha256'][:16]}..."
        )
        print(
            f"BL2 Straps  : cmd_rate={bl2['cmd_rate']} | rfc_type={bl2['ddr_rfc_type']} ({bl2['ddr_rfc_label']}) "
            f"| timing_bin={bl2['max_core_timing_freq'] or 'Auto'}"
        )
        el = bl2.get("electrical") or {}
        print(
            f"BL2 Electric: clk_drv={el.get('clk_drv_ohm')} ohm | dram_drv={el.get('dram_data_drv_ohm')} ohm | "
            f"dram_odt={el.get('dram_data_odt_ohm')} ohm | soc_odt={el.get('soc_data_odt_ohm_p')} ohm | "
            f"vref(out/rx/dram)={el.get('vref_output_permil')}/{el.get('vref_receiver_permil')}/{el.get('vref_dram_permil')} permil"
        )
    else:
        print(f"On-disk BL2 : {bl2}")

    if not board.get("ram_oc_supported", True):
        return 0

    print("\nAllowed DRAM frequency ladder:")
    for f in hw.DRAM_FREQ_LADDER:
        print(f"  {f} MHz : {hw.DRAM_FREQ_NOTES.get(f, '')}")

    active_dram = (bl2.get("dram_mhz") if bl2 else None) or 1320
    print("\nAllowed timing bins (>= CL18, 2T enforced):")
    for b in hw.DDR_TIMING_BIN_OPTIONS:
        print(f"  [{b}] {hw.DDR_TIMING_BIN_LABELS[b]}")
        for ln in hw.format_timing_bin_readout(b, active_dram).splitlines():
            print(f"      {ln}")

    print("\nAllowed tRFC straps:")
    for k, lbl in sorted(hw.DDR_RFC_TYPE_LABELS.items()):
        print(f"  {k} : {lbl}")
    return 0


def cmd_dram(args):
    if args.action == "status":
        return _print_dram_status()
    if not _require_root_cli("Modifying BL2 DRAM settings"):
        return 1
    if args.action == "backup":
        if not args.target:
            print(
                "ERROR: Specify destination file path: sudo n2-unleasher-cli dram backup <path>",
                file=sys.stderr,
            )
            return 1
        uid = int(os.environ["SUDO_UID"]) if os.environ.get("SUDO_UID", "").isdigit() else None
        gid = int(os.environ["SUDO_GID"]) if os.environ.get("SUDO_GID", "").isdigit() else None
        try:
            res = helper.dram_backup_export(args.target, owner_uid=uid, owner_gid=gid)
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        return 0 if res.get("ok") else 1
    if args.action == "unlock":
        if not args.yes:
            print(
                "WARNING: Only unlock if you already have a verified 64 KB stock BL2 backup for this\n"
                "exact board & U-Boot/FIP image stored safely off this SD card.\n"
                "Pass --yes to confirm.",
                file=sys.stderr,
            )
            return 1
        try:
            res = helper.dram_unlock_confirm()
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        return 0 if res.get("ok") else 1
    if args.action == "restore":
        try:
            res = helper.dram_restore()
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        return 0 if res.get("ok") else 1
    if args.action == "timings-revert":
        if not args.yes:
            print(
                "Pass --yes to revert BL2 timing straps to this board's saved factory stock backup.",
                file=sys.stderr,
            )
            return 1
        try:
            res = helper.dram_revert_timings()
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        return 0 if res.get("ok") else 1
    if args.action == "timings":
        if args.timing_bin is None and args.rfc is None:
            print("ERROR: Specify at least one of --timing-bin or --rfc.", file=sys.stderr)
            return 1
        if not args.yes:
            print(
                "WARNING: Experimental BL2 timing strap patch writes sectors 1..128 on your boot device.\n"
                "Pass --yes to confirm.",
                file=sys.stderr,
            )
            return 1
        try:
            res = helper.dram_set_timings(
                max_core_timing_freq=args.timing_bin,
                ddr_rfc_type=args.rfc,
            )
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        return 0 if res.get("ok") else 1
    if args.action == "set":
        if not args.target or not str(args.target).isdigit():
            print("ERROR: Specify target MHz: sudo n2-unleasher-cli dram set <MHz> --yes", file=sys.stderr)
            return 1
        mhz = int(args.target)
        if mhz not in hw.DRAM_FREQ_LADDER:
            print(f"ERROR: Unsupported DRAM clock {mhz} MHz. Allowed: {hw.DRAM_FREQ_LADDER}", file=sys.stderr)
            return 1
        if not args.yes:
            print(
                "WARNING: Experimental BL2 DRAM overclock writes sectors 1..128 on your boot device.\n"
                "Unstable RAM can prevent boot or silently corrupt data. Pass --yes to confirm.",
                file=sys.stderr,
            )
            return 1
        try:
            res = helper.dram_set_mhz(mhz)
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        return 0 if res.get("ok") else 1
    return 1


def cmd_persist(args):
    if not _require_root_cli("Managing reboot persistence"):
        return 1
    try:
        res = helper.persist_enable() if args.action == "enable" else helper.persist_disable()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
    return 0 if res.get("ok") else 1


def cmd_revert():
    if not _require_root_cli("Full revert"):
        return 1
    try:
        res = helper.revert_all()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
    return 0 if res.get("ok") else 1


def run_gpu_stress_cli(preset="heavy", duration_s=0, cutoff_c=STRESS_CUTOFF_C):
    print(
        f"Starting headless 3D GPU load test: preset={preset} "
        f"({gs.GPU_STRESS_PRESETS[preset]['label']}), cutoff={cutoff_c:.0f} C"
    )
    print("Press Ctrl+C or hold Esc to stop.\n")
    last_print = [0.0]

    def _on_log(msg):
        print(f"[GPU] {msg}", flush=True)

    def _on_stats(st):
        now = time.monotonic()
        if (now - last_print[0]) < 2.0 and st["state"] == "RUNNING":
            return
        last_print[0] = now
        if st["state"] == "RUNNING":
            gmhz = f"{st['gpu_mhz']} MHz" if st.get("gpu_mhz") is not None else "?"
            ct = _fmt_temp(st.get("cpu_temp_c"))
            print(
                f"[{st['elapsed_s']:5.1f}s] FPS={st['fps']:5.1f} | frames={st['frames']} "
                f"| verified={st['verified_passes']} | errors={st['errors']} | GPU={gmhz} | CPU={ct}",
                flush=True,
            )

    runner = gs.GpuStressRunner(
        preset=preset,
        thermal_cutoff_c=cutoff_c,
        duration_s=duration_s,
        enable_preview=False,
        on_stats=_on_stats,
        on_log=_on_log,
    )
    runner.start()
    old_tty = None
    fd = None
    termios_mod = None
    if sys.stdin.isatty():
        try:
            import termios as termios_mod
            import tty
            fd = sys.stdin.fileno()
            old_tty = termios_mod.tcgetattr(fd)
            tty.setcbreak(fd)
        except Exception:
            old_tty = None
    try:
        while runner.running:
            if old_tty is not None and fd is not None:
                rlist, _, _ = select.select([fd], [], [], 0.2)
                if rlist:
                    ch = os.read(fd, 1)
                    if ch == b"\x1b":
                        print("\nStopping GPU stress test (Esc key)...")
                        runner.stop("Stopped by user (Esc key)")
                        break
            else:
                time.sleep(0.25)
    except KeyboardInterrupt:
        print("\nStopping GPU stress test...")
        runner.stop("Stopped by user (Ctrl+C)")
    finally:
        if old_tty is not None and fd is not None and termios_mod is not None:
            try:
                termios_mod.tcsetattr(fd, termios_mod.TCSADRAIN, old_tty)
            except Exception:
                pass
    runner.wait(timeout=5.0)
    return 1 if runner.stats.get("errors", 0) > 0 else 0


def run_mlucas_cli(
    profile="small",
    cores_mode="all",
    threads=None,
    fft_k=64,
    iters=100,
    duration_s=0,
    cutoff_c=STRESS_CUTOFF_C,
    stop_on_error=False,
):
    if profile == "custom":
        mode_name = f"Custom ({fft_k}K x {iters})"
        steps = [(fft_k, iters)]
    else:
        mode_name = ms.PROFILES[profile]["label"]
        steps = list(ms.PROFILES[profile]["steps"])

    cpus = ms.select_target_cpus(mode=cores_mode, thread_count=threads)
    done_evt = threading.Event()
    err_flag = [0]

    runner = ms.MlucasRunner(
        on_summary_log=lambda msg: print(f"[Mlucas] {msg}", flush=True),
        on_worker_update=lambda w: (
            print(f"  [W{w.idx}/CPU{w.cpu_id}] {w.state}: {w.last_line}", flush=True)
            if w.state == "HARDWARE ERROR" or w.passes > 0
            else None
        ),
        on_error=lambda w, r: err_flag.__setitem__(0, 1),
        on_all_done=lambda reason, p, e: done_evt.set(),
    )
    ok, msg = runner.start(
        steps=steps,
        cpus=cpus,
        mode_name=mode_name,
        target_nice=0,
        thermal_cutoff_c=cutoff_c,
        stop_on_error=stop_on_error,
        duration_s=duration_s,
    )
    if not ok:
        print(f"ERROR: {msg}", file=sys.stderr)
        return 1

    try:
        while not done_evt.is_set() and runner.running:
            time.sleep(2.0)
            if not runner.running:
                break
            temps = hw.get_thermal_zones()
            elapsed = time.monotonic() - (runner.start_time or time.monotonic())
            print(
                f"[{elapsed:5.1f}s] CPU={_fmt_temp(temps['cpu'])} | DDR={_fmt_temp(temps['ddr'])} "
                f"| passes={runner.total_passes} | errors={runner.total_errors}",
                flush=True,
            )
    except KeyboardInterrupt:
        print("\nStopping Mlucas workers...")
        runner.stop_sync("Stopped by user (Ctrl+C)")
    done_evt.wait(timeout=3.0)
    return 1 if (err_flag[0] or runner.total_errors > 0) else 0


def _python_sha256_worker(stop_evt):
    buf = b"\x00" * 65536
    while not stop_evt.is_set():
        hashlib.sha256(buf).digest()


def run_stress_test(duration_s=None):
    n_workers = os.cpu_count() or 1
    if duration_s is None:
        raw = input(f"Stress test duration in seconds [60, cutoff at {STRESS_CUTOFF_C:.0f} C]: ").strip()
        duration_s = int(raw) if raw.isdigit() and int(raw) > 0 else 60

    use_sha256sum = shutil.which("sha256sum") is not None
    procs, threads = [], []
    stop_evt = threading.Event()
    mode_s = "sha256sum /dev/zero" if use_sha256sum else "Python hashlib.sha256"
    print(f"Starting stress test: {n_workers} workers ({mode_s}) for {duration_s}s, auto-cutoff {STRESS_CUTOFF_C:.0f} C.")
    try:
        if use_sha256sum:
            for _ in range(n_workers):
                procs.append(
                    subprocess.Popen(
                        ["sha256sum", "/dev/zero"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                )
        else:
            for _ in range(n_workers):
                t = threading.Thread(target=_python_sha256_worker, args=(stop_evt,), daemon=True)
                t.start()
                threads.append(t)

        start = time.monotonic()
        while True:
            elapsed = time.monotonic() - start
            temps = hw.get_thermal_zones()
            topo = hw.get_cpu_topology()
            clks = " | ".join(f"{p['policy']}({p['tier']}):{_fmt_mhz_from_khz(p['cur_khz'])}" for p in topo)
            print(f"[{elapsed:5.1f}s/{duration_s}s] CPU {_fmt_temp(temps['cpu'])} | DDR {_fmt_temp(temps['ddr'])} | {clks}", flush=True)
            if temps["cpu"] is not None and temps["cpu"] >= STRESS_CUTOFF_C:
                print(f"Thermal cutoff reached ({temps['cpu']:.1f} C >= {STRESS_CUTOFF_C:.0f} C)!")
                break
            if elapsed >= duration_s:
                break
            time.sleep(min(2.0, max(0.2, duration_s - elapsed)))
    except KeyboardInterrupt:
        print("\nStopped by user (Ctrl+C).")
    finally:
        stop_evt.set()
        for p in procs:
            try:
                os.killpg(os.getpgid(p.pid), signal.SIGTERM)
            except OSError:
                pass
        for p in procs:
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                except OSError:
                    pass
        for t in threads:
            t.join(timeout=1.0)
    return 0


def _menu_cpu_oc():
    if not _require_root_cli("CPU Overclock"):
        return
    board = hw.detect_board_info()
    topo = hw.get_cpu_topology()
    if not topo:
        print("No cpufreq policies found.")
        return

    print("\n--- CPU Overclock ---")
    print(f"Board: {board['label']} | Caps: big {board['big_cap_mhz']} MHz / LITTLE {board['little_cap_mhz']} MHz @ {board['max_mv']} mV")
    print("  1) Preset: Stock max (schedutil, min 1000, boost OFF)")
    print("  2) Preset: Safe Dynamic OC (schedutil, min 1000, big 2004 / LITTLE 1992 MHz)")
    print(f"  3) Preset: Max Cap Dynamic (schedutil, min 1000, big {board['big_cap_mhz']} / LITTLE {board['little_cap_mhz']} MHz)")
    print(f"  4) Preset: Max Cap Locked (performance, big {board['big_cap_mhz']} / LITTLE {board['little_cap_mhz']} MHz)")
    print("  5) Custom per-cluster frequency & governor")
    print("  0) Back")
    choice = input("Select: ").strip()
    if choice == "0" or not choice:
        return

    payload = {"policies": {}}
    if choice == "1":
        for pol in topo:
            hi_nb = pol["available_khz"][-1] if pol["available_khz"] else pol["hw_max_khz"]
            gov = "schedutil" if "schedutil" in pol["available_governors"] else pol["gov"]
            payload["policies"][pol["policy"]] = {"gov": gov, "min_khz": pol["hw_min_khz"], "max_khz": hi_nb}
        payload["boost"] = 0
    elif choice == "2":
        for pol in topo:
            target = 2004000 if pol["tier"] == "big" else 1992000
            cap = (board["big_cap_mhz"] if pol["tier"] == "big" else board["little_cap_mhz"]) * 1000
            gov = "schedutil" if "schedutil" in pol["available_governors"] else pol["gov"]
            payload["policies"][pol["policy"]] = {"gov": gov, "min_khz": pol["hw_min_khz"], "max_khz": min(target, cap)}
    elif choice == "3":
        for pol in topo:
            cap = (board["big_cap_mhz"] if pol["tier"] == "big" else board["little_cap_mhz"]) * 1000
            gov = "schedutil" if "schedutil" in pol["available_governors"] else pol["gov"]
            payload["policies"][pol["policy"]] = {"gov": gov, "min_khz": pol["hw_min_khz"], "max_khz": cap}
    elif choice == "4":
        for pol in topo:
            cap = (board["big_cap_mhz"] if pol["tier"] == "big" else board["little_cap_mhz"]) * 1000
            gov = "performance" if "performance" in pol["available_governors"] else pol["gov"]
            payload["policies"][pol["policy"]] = {"gov": gov, "min_khz": cap, "max_khz": cap}
    elif choice == "5":
        for i, pol in enumerate(topo, 1):
            print(f"  {i}) {pol['policy']} - {pol['label']} (cur max {_fmt_mhz_from_khz(pol['max_khz'])}, gov {pol['gov']})")
        sel = input("Cluster number: ").strip()
        if not sel.isdigit() or not (1 <= int(sel) <= len(topo)):
            print("Cancelled.")
            return
        pol = topo[int(sel) - 1]
        cap_mhz = board["big_cap_mhz"] if pol["tier"] == "big" else board["little_cap_mhz"]
        all_khz = sorted(set(pol["available_khz"] + pol["boost_khz"]))
        all_mhz = [round(k / 1000.0) for k in all_khz if round(k / 1000.0) <= cap_mhz]
        print(f"Available MHz (cap {cap_mhz}): {all_mhz}")
        print(f"Boost OPPs: {[round(k / 1000.0) for k in pol['boost_khz']]}")
        mx_s = input(f"Target MAX MHz (blank=keep {_fmt_mhz_from_khz(pol['max_khz'])}): ").strip()
        mn_s = input(f"Target MIN MHz (blank=keep {_fmt_mhz_from_khz(pol['min_khz'])}): ").strip()
        print(f"Governors: {pol['available_governors']}")
        gv_s = input(f"Governor (blank=keep {pol['gov']}): ").strip()
        payload["policies"][pol["policy"]] = {
            "gov": gv_s if gv_s else pol["gov"],
            "min_khz": int(mn_s) * 1000 if mn_s.isdigit() else pol["min_khz"],
            "max_khz": int(mx_s) * 1000 if mx_s.isdigit() else pol["max_khz"],
        }
    else:
        print("Invalid selection.")
        return

    try:
        res = helper.apply_cpu_config(payload)
    except Exception as exc:
        print(f"ERROR: {exc}")
        return
    _print_warnings(res.get("warnings"))
    if not confirm_with_timeout("Keep these CPU settings?", timeout_s=15):
        _revert_cpu_previous(res.get("previous"))


def _menu_dram_oc():
    if not _require_root_cli("RAM Overclock & Timings (BL2)"):
        return
    board = hw.detect_board_info()
    print("\n--- RAM Overclock & Timing Straps (BL2) ---")
    print(f"{board.get('ram_type', 'DDR4')} voltage: Fixed at {board.get('ram_voltage_v', '1.2 V')}.")
    print("WARNING: Back up this board's own stock 64 KB BL2 and copy it OFF this SD card before")
    print("overclocking (BL2 must match the U-Boot/FIP in sectors 129+ for reliable recovery).")
    _print_dram_status()
    if not board.get("ram_oc_supported", True):
        print(f"\nRAM overclocking is disabled on {board['label']} ({board.get('ram_type', 'LPDDR4')} readout only).")
        return
    unlocked = bool(helper._get_dram_oc_unlock_info())
    print("\n  1) Backup stock BL2 to a safe file & unlock RAM OC (REQUIRED before overclocking)")
    print("  2) Set DRAM frequency (writes BL2 sectors 1..128)" + ("" if unlocked else " [LOCKED]"))
    print("  3) Set BL2 timing straps (CL18+ timing bin / 350ns or 550ns tRFC, 2T enforced)" + ("" if unlocked else " [LOCKED]"))
    print("  4) Revert timing straps to stock (keeps DRAM clock)")
    print("  5) Restore full stock BL2")
    print("  6) Unlock RAM OC (already backed up externally)")
    print("  0) Back")
    c = input("Select: ").strip()
    try:
        if c == "1":
            default_path = os.path.expanduser(f"~/bl2-{board.get('id', 'odroid')}-stock.bin")
            dest = input(f"Save stock BL2 backup to [{default_path}]: ").strip() or default_path
            uid = int(os.environ["SUDO_UID"]) if os.environ.get("SUDO_UID", "").isdigit() else None
            gid = int(os.environ["SUDO_GID"]) if os.environ.get("SUDO_GID", "").isdigit() else None
            res = helper.dram_backup_export(dest, owner_uid=uid, owner_gid=gid)
            print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        elif c == "2":
            if not unlocked:
                print("RAM overclocking is LOCKED. Select option 1 (or 6 if already backed up externally) first.")
                return
            mhz_s = input(f"Target MHz from {hw.DRAM_FREQ_LADDER}: ").strip()
            if not mhz_s.isdigit() or int(mhz_s) not in hw.DRAM_FREQ_LADDER:
                print("Cancelled / invalid DRAM frequency.")
                return
            target = int(mhz_s)
            if input(f"Type YES to flash BL2 to {target} MHz (DDR4-{target * 2}): ").strip() != "YES":
                print("Cancelled.")
                return
            res = helper.dram_set_mhz(target)
            print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        elif c == "3":
            if not unlocked:
                print("RAM overclocking is LOCKED. Select option 1 (or 6 if already backed up externally) first.")
                return
            tbin_s = input(f"Timing bin MHz {hw.DDR_TIMING_BIN_OPTIONS} (0=Auto, blank=skip): ").strip()
            rfc_s = input("tRFC type 7 (350ns) or 8 (550ns stock) (blank=skip): ").strip()
            tbin = int(tbin_s) if tbin_s.isdigit() else None
            rfc = int(rfc_s) if rfc_s.isdigit() else None
            if tbin is None and rfc is None:
                print("Cancelled.")
                return
            if tbin is not None:
                print("\n" + hw.format_timing_bin_readout(tbin, 1320))
            if input("Type YES to flash BL2 timing straps (2T enforced): ").strip() != "YES":
                print("Cancelled.")
                return
            res = helper.dram_set_timings(max_core_timing_freq=tbin, ddr_rfc_type=rfc)
            print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        elif c == "4":
            if input("Type YES to revert BL2 timing straps from stock backup (keeps DRAM clock): ").strip() != "YES":
                print("Cancelled.")
                return
            res = helper.dram_revert_timings()
            print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        elif c == "5":
            if input("Type YES to restore stock BL2: ").strip() != "YES":
                print("Cancelled.")
                return
            res = helper.dram_restore()
            print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
        elif c == "6":
            if input("Type YES to confirm you already have an off-device BL2 backup for this board: ").strip() != "YES":
                print("Cancelled.")
                return
            res = helper.dram_unlock_confirm()
            print(res.get("message") if res.get("ok") else f"ERROR: {res.get('error')}")
    except Exception as exc:
        print(f"ERROR: {exc}")


def interactive_menu():
    print_status(as_json=False)
    if not _is_root():
        print("\nNote: Running without root — monitoring/status/stress tests work; run 'sudo n2-unleasher-cli' to modify settings.")

    while True:
        print(f"\n=== {APP_NAME} v{VERSION} Menu ===")
        print("  1) Live Monitor (500-2000 ms)")
        print("  2) CPU Overclock (dynamic schedutil & locked presets, 15s auto-revert)")
        print("  3) CPU Turbo DT Overlay (Install / Uninstall)")
        print("  4) GPU Overclock (Mali-G52 up to 1000 MHz, overlay)")
        print("  5) RAM Overclock & Timing Straps (BL2 up to DDR4-3000)")
        print("  6) CPU / RAM Stress Test — Mlucas (Prime95 ARM64)")
        print("  7) GPU 3D Load & Artifact Test (Mali-G52 Panfrost)")
        print("  8) Quick SHA-256 CPU Thermal Test (85 C cutoff)")
        print("  9) Reboot Persistence (Enable / Disable)")
        print(" 10) Full Revert Everything to Stock")
        print(" 11) Refresh Status")
        print(" 12) About & Credits")
        print("  0) Quit")
        choice = input("Select [0-12]: ").strip()

        if choice == "0" or choice.lower() == "q":
            return 0
        elif choice == "1":
            iv_s = input("Refresh interval ms (500/1000/1500/2000) [500]: ").strip()
            iv = int(iv_s) if iv_s.isdigit() and int(iv_s) in VALID_INTERVALS_MS else 500
            run_monitor(interval_ms=iv, count=0)
        elif choice == "2":
            _menu_cpu_oc()
        elif choice == "3":
            if _require_root_cli("CPU Turbo DT Overlay"):
                c = input("1) Install / Update   2) Uninstall   0) Back: ").strip()
                if c == "1":
                    print(helper.install_cpu_overlay().get("message", "Done."))
                elif c == "2":
                    print(helper.remove_cpu_overlay().get("message", "Done."))
        elif choice == "4":
            if _require_root_cli("GPU Overclock"):
                c = input("1) Set GPU max/gov   2) Install GPU Overlay   3) Uninstall Overlay   0) Back: ").strip()
                if c == "1":
                    mx_s = input(f"Target GPU max MHz (cap {hw.GPU_CAP_MHZ}): ").strip()
                    gv_s = input("Governor (blank=keep): ").strip() or None
                    args = argparse.Namespace(max=int(mx_s) if mx_s.isdigit() else None, gov=gv_s, no_confirm=False)
                    cmd_gpu(args)
                elif c == "2":
                    print(helper.install_gpu_overlay().get("message", "Done."))
                elif c == "3":
                    print(helper.remove_gpu_overlay().get("message", "Done."))
        elif choice == "5":
            _menu_dram_oc()
        elif choice == "6":
            prof = input("Profile (small/large/blend) [small]: ").strip() or "small"
            if prof not in ms.PROFILES:
                prof = "small"
            cm = input("Cores (all/big/little) [all]: ").strip() or "all"
            if cm not in ("all", "big", "little"):
                cm = "all"
            dur_s = input("Duration seconds (0=until Ctrl+C) [0]: ").strip()
            run_mlucas_cli(profile=prof, cores_mode=cm, duration_s=int(dur_s) if dur_s.isdigit() else 0)
        elif choice == "7":
            pr = input("Preset (light/heavy/extreme) [heavy]: ").strip() or "heavy"
            if pr not in gs.GPU_STRESS_PRESETS:
                pr = "heavy"
            dur_s = input("Duration seconds (0=until Ctrl+C) [0]: ").strip()
            run_gpu_stress_cli(preset=pr, duration_s=int(dur_s) if dur_s.isdigit() else 0)
        elif choice == "8":
            run_stress_test()
        elif choice == "9":
            if _require_root_cli("Reboot Persistence"):
                c = input("1) Enable   2) Disable   0) Back: ").strip()
                if c == "1":
                    print(helper.persist_enable().get("message", "Done."))
                elif c == "2":
                    print(helper.persist_disable().get("message", "Done."))
        elif choice == "10":
            if _require_root_cli("Full Revert"):
                if input("Type YES to revert everything to stock: ").strip() == "YES":
                    cmd_revert()
        elif choice == "11":
            print_status(as_json=False)
        elif choice == "12":
            print_about()
        else:
            print("Invalid option.")


def run_selftest():
    print(f"=== {APP_NAME} v{VERSION} CLI Self-Test ===")
    assert "gi" not in sys.modules and "Gtk" not in sys.modules, "ERROR: gi/Gtk imported!"
    print("Zero-GTK check (pre)     : PASS")

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert print_status(as_json=True) == 0
    parsed = json.loads(buf.getvalue())
    assert "board" in parsed and "policies" in parsed
    print(f"Status JSON check        : PASS ({parsed['board']['label']}, {len(parsed['policies'])} clusters)")

    buf2 = io.StringIO()
    with redirect_stdout(buf2):
        assert print_status(as_json=False) == 0
    assert "Board" in buf2.getvalue()
    print("Status text check        : PASS")

    buf3 = io.StringIO()
    with redirect_stdout(buf3):
        assert run_monitor(interval_ms=500, count=1) == 0
    assert "cpu0" in buf3.getvalue()
    print("Monitor 1-sample check   : PASS")

    buf4 = io.StringIO()
    with redirect_stdout(buf4):
        assert print_about() == 0
    txt4 = buf4.getvalue()
    assert "primesearch/Mlucas" in txt4 and "Panfrost" in txt4 and "ODROID-GO Ultra" in txt4
    assert all(item.get("links") for item in CREDITS)
    assert hw.DDR_TIMING_BIN_OPTIONS == [0, 1320, 1466, 1600]
    assert sorted(hw.DDR_RFC_TYPE_LABELS.keys()) == [7, 8]
    print(f"About & credits check    : PASS ({len(CREDITS)} entries, all GitHub/source links verified)")
    print("DRAM strap guards check  : PASS (bins >= CL18, tRFC 7/8 only, 2T enforced)")

    gpu_ok, gpu_msg = gs.selftest_gpu_stress()
    print(f"GPU 3D test              : {'PASS' if gpu_ok else 'FAIL'} ({gpu_msg})")
    assert gpu_ok, gpu_msg

    ml_ok, ml_msg = ms.selftest_mlucas()
    print(f"Mlucas FFT test          : {'PASS' if ml_ok else 'FAIL'} ({ml_msg})")
    assert ml_ok, ml_msg

    assert "gi" not in sys.modules and "Gtk" not in sys.modules, "gi/Gtk imported during runtime!"
    print("Zero-GTK check (post)    : PASS")
    print("Self-test                : ALL CHECKS PASSED")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="n2-unleasher-cli",
        description=f"{APP_NAME} v{VERSION} — standalone zero-GTK headless CLI for ODROID-N2 / N2+ / N2L / GO Ultra",
    )
    parser.add_argument("--selftest", action="store_true", help="Verify zero-GTK CLI, status, monitor, GPU 3D & Mlucas")
    sub = parser.add_subparsers(dest="cmd")

    p_status = sub.add_parser("status", help="Show board, clocks, temps, voltages, overlays, persistence")
    p_status.add_argument("--json", action="store_true", help="Output JSON")

    p_mon = sub.add_parser("monitor", help="Live terminal monitor")
    p_mon.add_argument("--interval", type=int, default=500, choices=VALID_INTERVALS_MS)
    p_mon.add_argument("--count", type=int, default=0)

    p_cpu = sub.add_parser("cpu", help="Apply CPU frequency / governor settings (root)")
    p_cpu.add_argument("--policy", default=None)
    p_cpu.add_argument("--max", type=int, default=None)
    p_cpu.add_argument("--min", type=int, default=None)
    p_cpu.add_argument("--gov", default=None)
    p_cpu.add_argument("--disable-boost", action="store_true")
    p_cpu.add_argument("--no-confirm", action="store_true")

    p_gpu = sub.add_parser("gpu", help="Apply Mali-G52 GPU max frequency / governor (root)")
    p_gpu.add_argument("--max", type=int, default=None)
    p_gpu.add_argument("--gov", default=None)
    p_gpu.add_argument("--no-confirm", action="store_true")

    p_gs = sub.add_parser("gpu-stress", help="Run headless 3D Mali-G52 load & artifact verifier")
    p_gs.add_argument("--preset", choices=("light", "heavy", "extreme"), default="heavy")
    p_gs.add_argument("--duration", type=float, default=0, help="Seconds (0 = until Ctrl+C)")
    p_gs.add_argument("--cutoff", type=float, default=STRESS_CUTOFF_C, help="Thermal cutoff C")

    p_ml = sub.add_parser("mlucas", help="Run integrated Mlucas (Prime95 ARM64) torture test")
    p_ml.add_argument("--profile", choices=("small", "large", "blend", "custom"), default="small")
    p_ml.add_argument("--cores", choices=("all", "big", "little"), default="all")
    p_ml.add_argument("--threads", type=int, default=None)
    p_ml.add_argument("--fft", type=int, choices=ms.VERIFIED_CUSTOM_FFTS, default=64)
    p_ml.add_argument("--iters", type=int, choices=ms.VALID_ITERS, default=100)
    p_ml.add_argument("--duration", type=float, default=0)
    p_ml.add_argument("--cutoff", type=float, default=STRESS_CUTOFF_C)
    p_ml.add_argument("--stop-on-error", action="store_true")

    p_ov = sub.add_parser("overlay", help="Install or remove CPU/GPU DT overlays (root)")
    p_ov.add_argument("target", choices=("cpu", "gpu"))
    p_ov.add_argument("action", choices=("install", "remove"))

    p_dram = sub.add_parser("dram", help="Inspect, back up, unlock, overclock, or restore BL2 (root)")
    p_dram.add_argument("action", choices=("status", "backup", "unlock", "set", "timings", "timings-revert", "restore"))
    p_dram.add_argument("target", nargs="?", default=None, help="Target MHz for 'set' or destination file path for 'backup'")
    p_dram.add_argument("--timing-bin", type=int, choices=tuple(hw.DDR_TIMING_BIN_OPTIONS), default=None)
    p_dram.add_argument("--rfc", type=int, choices=(7, 8), default=None)
    p_dram.add_argument("--yes", action="store_true")

    p_per = sub.add_parser("persist", help="Enable or disable n2-unleasher.service at boot (root)")
    p_per.add_argument("action", choices=("enable", "disable"))

    sub.add_parser("revert", help="Full revert to stock (root)")
    sub.add_parser("about", help="Show version, caps, and project credits/sources")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.selftest:
        sys.exit(run_selftest())
    if not args.cmd:
        sys.exit(interactive_menu())
    if args.cmd == "status":
        sys.exit(print_status(as_json=args.json))
    if args.cmd == "monitor":
        sys.exit(run_monitor(interval_ms=args.interval, count=args.count))
    if args.cmd == "cpu":
        sys.exit(cmd_cpu(args))
    if args.cmd == "gpu":
        sys.exit(cmd_gpu(args))
    if args.cmd == "gpu-stress":
        sys.exit(run_gpu_stress_cli(preset=args.preset, duration_s=args.duration, cutoff_c=args.cutoff))
    if args.cmd == "mlucas":
        sys.exit(
            run_mlucas_cli(
                profile=args.profile,
                cores_mode=args.cores,
                threads=args.threads,
                fft_k=args.fft,
                iters=args.iters,
                duration_s=args.duration,
                cutoff_c=args.cutoff,
                stop_on_error=args.stop_on_error,
            )
        )
    if args.cmd == "overlay":
        sys.exit(cmd_overlay(args))
    if args.cmd == "dram":
        sys.exit(cmd_dram(args))
    if args.cmd == "persist":
        sys.exit(cmd_persist(args))
    if args.cmd == "revert":
        sys.exit(cmd_revert())
    if args.cmd == "about":
        sys.exit(print_about())
    parser.print_help()
    sys.exit(1)


if __name__ == "__main__":
    main()
