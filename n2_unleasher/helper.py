"""Privileged backend helper for N2-Unleasher (invoked via pkexec or sudo).

Supports ODROID-N2 (2208/2208 MHz), ODROID-N2+ (2496/2304 MHz),
ODROID-N2L (2496/2304 MHz), and ODROID-GO Ultra (2496/2304 MHz),
Mali-G52 GPU overclocking up to 1000 MHz via gp0_pll DT overlay, reversible
BL2 DRAM overclocking up to 1500 MHz (DDR4-3000) & safe timing straps, and
single-authentication persistent --daemon JSON-line IPC mode.
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

# Ensure package import works even when pkexec resets PYTHONPATH
_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
_PKG_ROOT = os.path.dirname(_SCRIPT_DIR)
if _PKG_ROOT not in sys.path:
    sys.path.insert(0, _PKG_ROOT)

from n2_unleasher import hardware as hw  # noqa: E402

STATE_DIR = "/var/lib/n2-unleasher"
LEGACY_STATE_DIR = "/var/lib/odroid-n2-oc"
BASELINE_FILE = os.path.join(STATE_DIR, "baseline.json")
ARMBIAN_ENV_BAK = os.path.join(STATE_DIR, "armbianEnv.txt.orig")
BL2_BACKUP_FILE = os.path.join(STATE_DIR, "bl2.stock.bin")
BL2_UNLOCK_FILE = os.path.join(STATE_DIR, "bl2_backup_confirmed.json")
LEGACY_BL2_BACKUP_FILE = os.path.join(LEGACY_STATE_DIR, "bl2.stock.bin")
APPLY_SCRIPT = "/usr/local/sbin/n2-unleasher-apply.sh"


def require_root():
    if os.geteuid() != 0:
        print(json.dumps({"ok": False, "error": "Root privileges required (use pkexec or sudo)."}))
        sys.exit(1)


def _write_sysfs(path, value):
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"{value}\n")


def _ensure_state_dir():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)


def _capture_runtime_state():
    policies = {}
    for pol in hw.get_cpu_topology():
        policies[pol["policy"]] = {
            "gov": pol["gov"],
            "min_khz": pol["min_khz"],
            "max_khz": pol["max_khz"],
        }
    gpu = hw.get_gpu_info()
    gpu_state = (
        {"gov": gpu["gov"], "max_hz": gpu["max_hz"]} if gpu is not None else None
    )
    return {
        "boost": hw.get_boost_state(),
        "policies": policies,
        "gpu": gpu_state,
    }


def _ensure_baseline_saved():
    _ensure_state_dir()
    if os.path.isfile(BASELINE_FILE) and os.path.getsize(BASELINE_FILE) > 0:
        return
    state = _capture_runtime_state()
    with open(BASELINE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.chmod(BASELINE_FILE, 0o600)


def _apply_policy_min_max(pdir, min_khz, max_khz):
    cur_max_s = hw.read_text(os.path.join(pdir, "scaling_max_freq"))
    cur_max = int(cur_max_s) if cur_max_s.isdigit() else 0
    if min_khz is not None and max_khz is not None:
        if min_khz > max_khz:
            min_khz = max_khz
        if max_khz > cur_max:
            _write_sysfs(os.path.join(pdir, "scaling_max_freq"), max_khz)
            _write_sysfs(os.path.join(pdir, "scaling_min_freq"), min_khz)
        else:
            _write_sysfs(os.path.join(pdir, "scaling_min_freq"), min_khz)
            _write_sysfs(os.path.join(pdir, "scaling_max_freq"), max_khz)
    elif max_khz is not None:
        _write_sysfs(os.path.join(pdir, "scaling_max_freq"), max_khz)
    elif min_khz is not None:
        _write_sysfs(os.path.join(pdir, "scaling_min_freq"), min_khz)


def _boost_safe_gov(gov, max_khz, pol):
    """Return (gov, changed). On kernels where schedutil never selects boost OPPs
    (stuck at the top non-boost step), use ondemand when max is in the boost range."""
    if gov != "schedutil" or max_khz is None:
        return gov, False
    avail = pol.get("available_khz") or []
    hi_nb = avail[-1] if avail else 0
    if max_khz > hi_nb and "ondemand" in (pol.get("available_governors") or []):
        return "ondemand", True
    return gov, False


def _park_policy_safe(pol):
    pdir = os.path.join(hw.CPUFREQ_ROOT, pol["policy"])
    govs = pol["available_governors"]
    avail = pol["available_khz"]
    cur_khz = pol["cur_khz"]
    hi_non_boost = avail[-1] if avail else cur_khz
    safe_khz = cur_khz
    if safe_khz is not None and hi_non_boost is not None and safe_khz > hi_non_boost:
        safe_khz = hi_non_boost

    if "userspace" in govs:
        _write_sysfs(os.path.join(pdir, "scaling_governor"), "userspace")
        if safe_khz is not None:
            try:
                _write_sysfs(os.path.join(pdir, "scaling_setspeed"), safe_khz)
            except OSError:
                pass
    elif "powersave" in govs:
        _write_sysfs(os.path.join(pdir, "scaling_governor"), "powersave")


def apply_cpu_config(payload):
    """Safely apply CPU policy settings & boost (with userspace-parked transition)."""
    require_root()
    board = hw.detect_board_info()
    _ensure_baseline_saved()
    prev = _capture_runtime_state()
    topo = {p["policy"]: p for p in hw.get_cpu_topology()}
    warnings = []

    target_policies = payload.get("policies", {})
    want_boost = payload.get("boost")
    if isinstance(want_boost, str) and want_boost in ("0", "1"):
        want_boost = int(want_boost)

    # Enforce board caps strictly
    sanitized = {}
    for pname, cfg in target_policies.items():
        if pname not in topo:
            continue
        pol = topo[pname]
        cap_khz = (
            board["big_cap_mhz"] * 1000
            if pol["tier"] == "big"
            else board["little_cap_mhz"] * 1000
        )
        max_khz = cfg.get("max_khz")
        min_khz = cfg.get("min_khz")
        gov = cfg.get("gov")
        if max_khz is not None and max_khz > cap_khz:
            warnings.append(f"{pname}: clamped max {max_khz // 1000} -> {cap_khz // 1000} MHz (board cap)")
            max_khz = cap_khz
        if min_khz is not None and max_khz is not None and min_khz > max_khz:
            min_khz = max_khz
        gov, swapped = _boost_safe_gov(gov, max_khz, pol)
        if swapped:
            warnings.append(
                f"{pname}: schedutil cannot reach boost frequencies on this kernel; using ondemand (still downclocks at idle)"
            )
        sanitized[pname] = {"gov": gov, "min_khz": min_khz, "max_khz": max_khz}

    # Determine if boost must be enabled
    if want_boost is None:
        want_boost = 0
        for pname, cfg in sanitized.items():
            avail = topo[pname]["available_khz"]
            hi_nb = avail[-1] if avail else 0
            if cfg["max_khz"] is not None and cfg["max_khz"] > hi_nb:
                want_boost = 1
                break
        if want_boost == 0 and hw.get_boost_state() == "1":
            # Keep boost on if untouched policies are still above non-boost max
            for pname, pol in topo.items():
                if pname in sanitized:
                    continue
                avail = pol["available_khz"]
                hi_nb = avail[-1] if avail else 0
                if pol["max_khz"] is not None and pol["max_khz"] > hi_nb:
                    want_boost = 1
                    break

    cur_boost = hw.get_boost_state()
    has_boost = cur_boost is not None

    if has_boost and want_boost == 1 and cur_boost != "1":
        # Park all policies BEFORE setting boost=1 to prevent spike to top of ladder
        for pol in topo.values():
            _park_policy_safe(pol)
        _write_sysfs(hw.BOOST_FILE, 1)

        # Apply caps for requested policies AND keep untouched policies capped at current max
        for pname, pol in topo.items():
            pdir = os.path.join(hw.CPUFREQ_ROOT, pname)
            if pname in sanitized:
                cfg = sanitized[pname]
                _apply_policy_min_max(pdir, cfg["min_khz"], cfg["max_khz"])
            else:
                _apply_policy_min_max(pdir, pol["min_khz"], pol["max_khz"])

        # Now restore target governors
        for pname, pol in topo.items():
            pdir = os.path.join(hw.CPUFREQ_ROOT, pname)
            gov = sanitized[pname]["gov"] if pname in sanitized else pol["gov"]
            if gov:
                _write_sysfs(os.path.join(pdir, "scaling_governor"), gov)
    else:
        for pname, cfg in sanitized.items():
            pdir = os.path.join(hw.CPUFREQ_ROOT, pname)
            _apply_policy_min_max(pdir, cfg["min_khz"], cfg["max_khz"])
            if cfg["gov"]:
                _write_sysfs(os.path.join(pdir, "scaling_governor"), cfg["gov"])
        if has_boost and want_boost == 0 and cur_boost != "0":
            # Lower any remaining boosted policies before turning boost=0
            for pname, pol in topo.items():
                if pname in sanitized:
                    continue
                avail = pol["available_khz"]
                if avail:
                    hi_nb = avail[-1]
                    if pol["max_khz"] is not None and pol["max_khz"] > hi_nb:
                        pdir = os.path.join(hw.CPUFREQ_ROOT, pname)
                        new_min = min(pol["min_khz"] or hi_nb, hi_nb)
                        _apply_policy_min_max(pdir, new_min, hi_nb)
            _write_sysfs(hw.BOOST_FILE, 0)

    # Read back actuals and note any clamping
    actual = _capture_runtime_state()
    for pname, cfg in sanitized.items():
        act = actual["policies"].get(pname, {})
        if cfg["max_khz"] is not None and act.get("max_khz") != cfg["max_khz"]:
            warnings.append(
                f"{pname}: requested max {cfg['max_khz'] // 1000} MHz, kernel reports {(act.get('max_khz') or 0) // 1000} MHz"
            )
        if cfg["gov"] and act.get("gov") != cfg["gov"]:
            warnings.append(
                f"{pname}: requested gov '{cfg['gov']}', kernel reports '{act.get('gov')}'"
            )

    return {"ok": True, "previous": prev, "current": actual, "warnings": warnings}


def apply_gpu_config(gov=None, max_hz=None):
    require_root()
    gpu = hw.get_gpu_info()
    if gpu is None:
        return {"ok": False, "error": f"GPU devfreq not found at {hw.GPU_DEVFREQ_DIR}"}

    _ensure_baseline_saved()
    prev = {"gov": gpu["gov"], "max_hz": gpu["max_hz"]}
    warnings = []

    if max_hz is not None:
        if max_hz > hw.GPU_CAP_HZ:
            warnings.append(f"GPU clamped {round(max_hz / 1e6)} -> {hw.GPU_CAP_MHZ} MHz (cap)")
            max_hz = hw.GPU_CAP_HZ
        _write_sysfs(os.path.join(hw.GPU_DEVFREQ_DIR, "max_freq"), max_hz)
    if gov:
        _write_sysfs(os.path.join(hw.GPU_DEVFREQ_DIR, "governor"), gov)

    actual = hw.get_gpu_info()
    if max_hz is not None and actual and actual["max_hz"] != max_hz:
        warnings.append(
            f"GPU: requested max {round(max_hz / 1e6)} MHz, kernel reports {actual['max_mhz']} MHz"
        )
    return {"ok": True, "previous": prev, "current": actual, "warnings": warnings}


def _build_cpu_overlay_dts(board):
    compat = board["compatible_str"] or "hardkernel,odroid-n2"
    little_uv = board.get("little_max_uv", board["max_uv"])
    big_uv = board.get("big_max_uv", board["max_uv"])
    frags = []
    fidx = 0

    if board["little_turbo_mhz"]:
        nodes = []
        for mhz in board["little_turbo_mhz"]:
            hz = mhz * 1000000
            nodes.append(
                f"""            opp-{hz} {{
                opp-hz = /bits/ 64 <{hz}>;
                opp-microvolt = <{little_uv}>;
                turbo-mode;
            }};"""
            )
        frags.append(
            f"""    fragment@{fidx} {{
        target-path = "/opp-table-0";
        __overlay__ {{
{chr(10).join(nodes)}
        }};
    }};"""
        )
        fidx += 1

    if board["big_turbo_mhz"]:
        nodes = []
        for mhz in board["big_turbo_mhz"]:
            hz = mhz * 1000000
            nodes.append(
                f"""            opp-{hz} {{
                opp-hz = /bits/ 64 <{hz}>;
                opp-microvolt = <{big_uv}>;
                turbo-mode;
            }};"""
            )
        frags.append(
            f"""    fragment@{fidx} {{
        target-path = "/opp-table-1";
        __overlay__ {{
{chr(10).join(nodes)}
        }};
    }};"""
        )

    return f"""/dts-v1/;
/plugin/;

/ {{
    compatible = "{compat}", "amlogic,s922x", "amlogic,g12b";

{chr(10).join(frags)}
}};
"""


def _build_gpu_overlay_dts(board):
    compat = board["compatible_str"] or "hardkernel,odroid-n2"
    nodes = []
    for mhz in hw.GPU_OC_STEPS_MHZ:
        hz = mhz * 1000000
        nodes.append(
            f"""            opp-{hz} {{
                opp-hz = /bits/ 64 <{hz}>;
                opp-microvolt = <800000>;
            }};"""
        )
    return f"""/dts-v1/;
/plugin/;

/ {{
    compatible = "{compat}", "amlogic,s922x", "amlogic,g12b";

    fragment@0 {{
        target-path = "/opp-table-gpu";
        __overlay__ {{
{chr(10).join(nodes)}
        }};
    }};
}};
"""


def _compile_and_validate_overlay(dts_text, name, base_dtb, tmp_dir):
    dts_path = os.path.join(tmp_dir, f"{name}.dts")
    dtbo_path = os.path.join(tmp_dir, f"{name}.dtbo")
    merged_path = os.path.join(tmp_dir, f"{name}-merged.dtb")
    with open(dts_path, "w", encoding="utf-8") as f:
        f.write(dts_text)

    if not shutil.which("dtc"):
        raise RuntimeError("dtc (device-tree-compiler) not found. Install: sudo apt install device-tree-compiler")
    res = subprocess.run(
        ["dtc", "-@", "-q", "-I", "dts", "-O", "dtb", "-o", dtbo_path, dts_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"dtc compile failed: {res.stderr.strip()}")

    if shutil.which("fdtoverlay") and os.path.isfile(base_dtb):
        res2 = subprocess.run(
            ["fdtoverlay", "-i", base_dtb, "-o", merged_path, dtbo_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if res2.returncode != 0:
            raise RuntimeError(f"fdtoverlay dry-run failed against {base_dtb}: {res2.stderr.strip()}")
    return dtbo_path, merged_path


def _update_armbian_env_overlays(add_names=(), remove_names=()):
    if not os.path.isfile(hw.ARMBIAN_ENV):
        raise RuntimeError(f"Armbian env file not found: {hw.ARMBIAN_ENV}")

    _ensure_state_dir()
    if not os.path.isfile(ARMBIAN_ENV_BAK):
        shutil.copy2(hw.ARMBIAN_ENV, ARMBIAN_ENV_BAK)
        os.chmod(ARMBIAN_ENV_BAK, 0o600)

    remove_set = set(remove_names)
    add_list = [x for x in add_names if x]

    with open(hw.ARMBIAN_ENV, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()

    found = False
    out_lines = []
    for line in lines:
        if line.startswith("user_overlays="):
            found = True
            cur = [t for t in line[len("user_overlays="):].split() if t and t not in remove_set]
            for name in add_list:
                if name not in cur:
                    cur.append(name)
            if cur:
                out_lines.append("user_overlays=" + " ".join(cur))
        else:
            out_lines.append(line)

    if not found and add_list:
        out_lines.append("user_overlays=" + " ".join(add_list))

    content = "\n".join(out_lines) + "\n"
    with open(hw.ARMBIAN_ENV, "w", encoding="utf-8") as f:
        f.write(content)


def install_cpu_overlay():
    require_root()
    board = hw.detect_board_info()
    if board["id"] == "unknown":
        return {"ok": False, "error": f"Unsupported board: {board['model']}"}

    dts = _build_cpu_overlay_dts(board)
    with tempfile.TemporaryDirectory(prefix="n2u-cpu-ov-") as td:
        dtbo_path, _ = _compile_and_validate_overlay(dts, hw.CPU_OVERLAY_NAME, board["dtb"], td)
        os.makedirs(hw.OVERLAY_DIR, exist_ok=True)
        shutil.copyfile(dtbo_path, hw.CPU_OVERLAY_DTBO)
        os.chmod(hw.CPU_OVERLAY_DTBO, 0o644)

    _update_armbian_env_overlays(
        add_names=[hw.CPU_OVERLAY_NAME], remove_names=hw.LEGACY_CPU_OVERLAYS
    )
    for leg in hw.LEGACY_CPU_OVERLAYS:
        p = os.path.join(hw.OVERLAY_DIR, f"{leg}.dtbo")
        if os.path.isfile(p):
            os.remove(p)

    return {
        "ok": True,
        "message": (
            f"Installed {hw.CPU_OVERLAY_DTBO} for {board['label']} "
            f"(caps: big {board['big_cap_mhz']} MHz / LITTLE {board['little_cap_mhz']} MHz @ {board['max_mv']} mV). "
            "Reboot to load turbo OPPs (boots safely at stock clocks)."
        ),
    }


def remove_cpu_overlay():
    require_root()
    # Safely turn off boost if currently active
    if hw.get_boost_state() == "1":
        topo = hw.get_cpu_topology()
        reset_pols = {}
        for pol in topo:
            avail = pol["available_khz"]
            if avail:
                hi_nb = avail[-1]
                new_min = min(pol["min_khz"] or hi_nb, hi_nb)
                reset_pols[pol["policy"]] = {"gov": pol["gov"], "min_khz": new_min, "max_khz": hi_nb}
        apply_cpu_config({"policies": reset_pols, "boost": 0})

    for path in [hw.CPU_OVERLAY_DTBO] + [
        os.path.join(hw.OVERLAY_DIR, f"{x}.dtbo") for x in hw.LEGACY_CPU_OVERLAYS
    ]:
        if os.path.isfile(path):
            os.remove(path)

    if os.path.isfile(hw.ARMBIAN_ENV):
        _update_armbian_env_overlays(
            remove_names=[hw.CPU_OVERLAY_NAME] + list(hw.LEGACY_CPU_OVERLAYS)
        )
    return {"ok": True, "message": "Removed CPU turbo overlay. Reboot to unload OPPs from RAM."}


def install_gpu_overlay():
    require_root()
    board = hw.detect_board_info()
    if board["id"] == "unknown":
        return {"ok": False, "error": f"Unsupported board: {board['model']}"}

    dts = _build_gpu_overlay_dts(board)
    with tempfile.TemporaryDirectory(prefix="n2u-gpu-ov-") as td:
        dtbo_path, _ = _compile_and_validate_overlay(dts, hw.GPU_OVERLAY_NAME, board["dtb"], td)
        os.makedirs(hw.OVERLAY_DIR, exist_ok=True)
        shutil.copyfile(dtbo_path, hw.GPU_OVERLAY_DTBO)
        os.chmod(hw.GPU_OVERLAY_DTBO, 0o644)

    _update_armbian_env_overlays(add_names=[hw.GPU_OVERLAY_NAME])
    return {
        "ok": True,
        "message": (
            f"Installed {hw.GPU_OVERLAY_DTBO} (Mali-G52 steps: 840–1000 MHz @ 800 mV VDDEE). "
            "Reboot to expose new GPU frequencies in devfreq."
        ),
    }


def remove_gpu_overlay():
    require_root()
    gpu = hw.get_gpu_info()
    if gpu and gpu["max_hz"] > hw.GPU_STOCK_MAX_HZ:
        apply_gpu_config(gov=gpu["gov"], max_hz=hw.GPU_STOCK_MAX_HZ)
    if os.path.isfile(hw.GPU_OVERLAY_DTBO):
        os.remove(hw.GPU_OVERLAY_DTBO)
    if os.path.isfile(hw.ARMBIAN_ENV):
        _update_armbian_env_overlays(remove_names=[hw.GPU_OVERLAY_NAME])
    return {"ok": True, "message": "Removed GPU overclock overlay. Reboot to unload >800 MHz OPPs from RAM."}


def detect_boot_mmc_dev():
    try:
        src = subprocess.check_output(["findmnt", "-no", "SOURCE", "/"], text=True).strip()
        pk = subprocess.check_output(["lsblk", "-no", "PKNAME", src], text=True).splitlines()[0].strip()
        dev = f"/dev/{pk}"
        if dev.startswith("/dev/mmcblk") and os.path.exists(dev):
            return dev
    except Exception:
        pass
    return None


def _read_boot_bl2(boot_dev):
    res = subprocess.run(
        ["dd", f"if={boot_dev}", "bs=512", "skip=1", f"count={hw.BL2_SECTORS}", "status=none"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if res.returncode != 0 or len(res.stdout) != hw.BL2_SIZE:
        raise RuntimeError(f"Failed to read BL2 from {boot_dev}: {res.stderr.decode(errors='replace')}")
    return res.stdout


def _write_boot_bl2_verified(boot_dev, buf):
    hw.inspect_bl2_bytes(buf)
    expected_sha = hashlib.sha256(buf).hexdigest()

    with tempfile.NamedTemporaryFile(prefix="n2u-bl2-", delete=False) as tf:
        tf.write(buf)
        tmp_path = tf.name
    try:
        res = subprocess.run(
            [
                "dd",
                f"if={tmp_path}",
                f"of={boot_dev}",
                "bs=512",
                "seek=1",
                f"count={hw.BL2_SECTORS}",
                "conv=fsync,notrunc",
                "status=none",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if res.returncode != 0:
            raise RuntimeError(f"dd write failed on {boot_dev}: {res.stderr.decode(errors='replace')}")
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    rb = _read_boot_bl2(boot_dev)
    actual_sha = hashlib.sha256(rb).hexdigest()
    if expected_sha != actual_sha:
        raise RuntimeError(f"READBACK SHA-256 MISMATCH! expected={expected_sha} actual={actual_sha}")
    return actual_sha


def _find_stock_bl2_backup():
    for path in (BL2_BACKUP_FILE, LEGACY_BL2_BACKUP_FILE):
        if os.path.isfile(path) and os.path.getsize(path) == hw.BL2_SIZE:
            return path
    return None


def _get_dram_oc_unlock_info():
    if not os.path.isfile(BL2_UNLOCK_FILE):
        return None
    try:
        with open(BL2_UNLOCK_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def dram_backup_export(dest_path, owner_uid=None, owner_gid=None):
    """Export the board's stock 64 KB BL2 to a user-chosen path and unlock RAM OC."""
    require_root()
    if not dest_path or not str(dest_path).strip():
        return {"ok": False, "error": "Destination backup file path is required."}
    dest = os.path.abspath(os.path.expanduser(str(dest_path).strip()))

    boot_dev = detect_boot_mmc_dev()
    bak = _find_stock_bl2_backup()
    if bak:
        with open(bak, "rb") as f:
            buf = f.read()
        source_note = bak
    else:
        if not boot_dev:
            return {"ok": False, "error": "Could not detect MMC/SD boot block device."}
        buf = _read_boot_bl2(boot_dev)
        _ensure_state_dir()
        hw.inspect_bl2_bytes(buf)
        with open(BL2_BACKUP_FILE, "wb") as f:
            f.write(buf)
        os.chmod(BL2_BACKUP_FILE, 0o600)
        source_note = f"{boot_dev} sectors 1..128"

    info = hw.inspect_bl2_bytes(buf)
    sha = hashlib.sha256(buf).hexdigest()

    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dest, "wb") as f:
        f.write(buf)
    os.chmod(dest, 0o644)
    if owner_uid is not None and owner_gid is not None and owner_uid >= 0 and owner_gid >= 0:
        try:
            os.chown(dest, int(owner_uid), int(owner_gid))
        except OSError:
            pass

    with open(dest, "rb") as f:
        rb_sha = hashlib.sha256(f.read()).hexdigest()
    if rb_sha != sha:
        return {"ok": False, "error": f"Backup readback SHA-256 mismatch: expected={sha} actual={rb_sha}"}

    board = hw.detect_board_info()
    unlock_data = {
        "exported_path": dest,
        "source": source_note,
        "sha256": sha,
        "dram_mhz": info["dram_mhz"],
        "board": board["label"],
        "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _ensure_state_dir()
    with open(BL2_UNLOCK_FILE, "w", encoding="utf-8") as f:
        json.dump(unlock_data, f, indent=2)
    os.chmod(BL2_UNLOCK_FILE, 0o600)

    return {
        "ok": True,
        "path": dest,
        "sha256": sha,
        "dram_mhz": info["dram_mhz"],
        "source": source_note,
        "unlocked": True,
        "unlock_info": unlock_data,
        "message": (
            f"Saved verified stock BL2 ({info['dram_mhz']} MHz, SHA-256 {sha[:16]}...) to {dest} "
            "and unlocked RAM overclocking. Copy this file OFF the SD card (to a USB drive, PC, or "
            "network share) so you can pass it to recovery\\restore-bl2-sd.ps1 on Windows if a clock "
            "or timing change prevents boot."
        ),
    }


def dram_unlock_confirm(source="external"):
    """Unlock RAM OC after user confirms they already hold an off-device BL2 backup."""
    require_root()
    _ensure_state_dir()
    if not _find_stock_bl2_backup():
        boot_dev = detect_boot_mmc_dev()
        if boot_dev:
            try:
                cur_buf = _read_boot_bl2(boot_dev)
                hw.inspect_bl2_bytes(cur_buf)
                with open(BL2_BACKUP_FILE, "wb") as f:
                    f.write(cur_buf)
                os.chmod(BL2_BACKUP_FILE, 0o600)
            except Exception:
                pass

    board = hw.detect_board_info()
    unlock_data = {
        "exported_path": None,
        "source": source,
        "board": board["label"],
        "confirmed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with open(BL2_UNLOCK_FILE, "w", encoding="utf-8") as f:
        json.dump(unlock_data, f, indent=2)
    os.chmod(BL2_UNLOCK_FILE, 0o600)
    return {
        "ok": True,
        "unlocked": True,
        "unlock_info": unlock_data,
        "message": "RAM overclocking unlocked (user confirmed external BL2 backup).",
    }


def _ensure_ddr4_bl2(cur_info):
    board = hw.detect_board_info()
    if not board.get("ram_oc_supported", True):
        return (
            f"RAM overclocking is disabled on {board['label']} "
            f"({board.get('ram_type', 'LPDDR4')} already runs at a higher stock clock)."
        )
    el = cur_info.get("electrical") or {}
    if el.get("dram_type") != 1:
        return (
            "BL2 DDR4 patching is only enabled for DDR4 boards (ODROID-N2 / N2+). "
            f"Detected non-DDR4 RAM (DramType={el.get('dram_type')})."
        )
    return None


def dram_set_mhz(target_mhz):
    require_root()
    if target_mhz not in hw.DRAM_FREQ_LADDER:
        return {
            "ok": False,
            "error": f"Unsupported DRAM clock {target_mhz} MHz. Allowed: {hw.DRAM_FREQ_LADDER}",
        }
    boot_dev = detect_boot_mmc_dev()
    if not boot_dev:
        return {"ok": False, "error": "Could not detect MMC/SD boot block device."}

    cur_buf = _read_boot_bl2(boot_dev)
    cur_info = hw.inspect_bl2_bytes(cur_buf)
    err = _ensure_ddr4_bl2(cur_info)
    if err:
        return {"ok": False, "error": err}
    if not _get_dram_oc_unlock_info():
        return {
            "ok": False,
            "error": (
                "RAM overclocking is locked until you save a verified stock BL2 backup to a safe, "
                "accessible location (use 'Save Stock BL2 Backup & Unlock RAM OC' in the GUI or "
                "'sudo n2-unleasher-cli dram backup <path>')."
            ),
        }

    _ensure_state_dir()
    if not _find_stock_bl2_backup():
        with open(BL2_BACKUP_FILE, "wb") as f:
            f.write(cur_buf)
        os.chmod(BL2_BACKUP_FILE, 0o600)

    patched_buf, old_info, new_info = hw.patch_bl2_bytes(cur_buf, target_mhz)
    rb_sha = _write_boot_bl2_verified(boot_dev, patched_buf)
    return {
        "ok": True,
        "boot_dev": boot_dev,
        "old_mhz": old_info["dram_mhz"],
        "new_mhz": new_info["dram_mhz"],
        "aml_sha256": new_info["aml_sha256"],
        "readback_sha256": rb_sha,
        "message": (
            f"Flashed BL2 DRAM clock {old_info['dram_mhz']} -> {new_info['dram_mhz']} MHz "
            f"on {boot_dev} sectors 1..128 (MBR untouched, SHA-256 readback verified). Reboot to apply."
        ),
    }


def dram_set_timings(max_core_timing_freq=None, ddr_rfc_type=None):
    require_root()
    if max_core_timing_freq is None and ddr_rfc_type is None:
        return {"ok": False, "error": "Specify at least one timing strap to update."}

    boot_dev = detect_boot_mmc_dev()
    if not boot_dev:
        return {"ok": False, "error": "Could not detect MMC/SD boot block device."}

    cur_buf = _read_boot_bl2(boot_dev)
    cur_info = hw.inspect_bl2_bytes(cur_buf)
    err = _ensure_ddr4_bl2(cur_info)
    if err:
        return {"ok": False, "error": err}
    if not _get_dram_oc_unlock_info():
        return {
            "ok": False,
            "error": (
                "RAM overclocking is locked until you save a verified stock BL2 backup to a safe, "
                "accessible location (use 'Save Stock BL2 Backup & Unlock RAM OC' in the GUI or "
                "'sudo n2-unleasher-cli dram backup <path>')."
            ),
        }

    _ensure_state_dir()
    if not _find_stock_bl2_backup():
        with open(BL2_BACKUP_FILE, "wb") as f:
            f.write(cur_buf)
        os.chmod(BL2_BACKUP_FILE, 0o600)

    patched_buf, old_info, new_info = hw.patch_bl2_bytes(
        cur_buf,
        target_mhz=None,
        is_2t_timing=1,
        ddr_rfc_type=ddr_rfc_type,
        max_core_timing_freq=max_core_timing_freq,
    )
    rb_sha = _write_boot_bl2_verified(boot_dev, patched_buf)
    return {
        "ok": True,
        "boot_dev": boot_dev,
        "old_straps": {
            "max_core_timing_freq": old_info["max_core_timing_freq"],
            "ddr_rfc_type": old_info["ddr_rfc_type"],
        },
        "new_straps": {
            "max_core_timing_freq": new_info["max_core_timing_freq"],
            "ddr_rfc_type": new_info["ddr_rfc_type"],
        },
        "aml_sha256": new_info["aml_sha256"],
        "readback_sha256": rb_sha,
        "message": (
            f"Updated BL2 timing straps on {boot_dev} sectors 1..128 "
            f"(timing_bin={new_info['max_core_timing_freq'] or 'Auto'}, "
            f"rfc_type={new_info['ddr_rfc_type']}, 2T enforced, "
            "SHA-256 readback verified). Reboot to apply."
        ),
    }


def dram_revert_timings():
    """Revert BL2 timing straps from this board's own stock BL2 backup while keeping DRAM clock."""
    require_root()
    boot_dev = detect_boot_mmc_dev()
    if not boot_dev:
        return {"ok": False, "error": "Could not detect MMC/SD boot block device."}

    cur_buf = _read_boot_bl2(boot_dev)
    cur_info = hw.inspect_bl2_bytes(cur_buf)
    err = _ensure_ddr4_bl2(cur_info)
    if err:
        return {"ok": False, "error": err}

    bak = _find_stock_bl2_backup()
    if not bak:
        return {
            "ok": True,
            "unchanged": True,
            "dram_mhz": cur_info["dram_mhz"],
            "message": (
                "No stock BL2 backup found — BL2 has not been patched by N2-Unleasher, "
                "so your timing straps are already at stock."
            ),
        }

    stock_buf = open(bak, "rb").read()
    stock_info = hw.inspect_bl2_bytes(stock_buf)
    stock_bin = stock_info["max_core_timing_freq"]
    stock_rfc = stock_info["ddr_rfc_type"]
    stock_2t = stock_info["is_2t_timing"]

    patched_buf, _old_info, new_info = hw.patch_bl2_bytes(
        cur_buf,
        target_mhz=None,
        is_2t_timing=stock_2t,
        ddr_rfc_type=stock_rfc,
        max_core_timing_freq=stock_bin,
        allow_stock_restore=True,
    )
    rb_sha = _write_boot_bl2_verified(boot_dev, patched_buf)
    return {
        "ok": True,
        "boot_dev": boot_dev,
        "restored_from": bak,
        "dram_mhz": new_info["dram_mhz"],
        "readback_sha256": rb_sha,
        "message": (
            f"Reverted BL2 timing straps to factory values from {bak} on {boot_dev} "
            f"(timing_bin={stock_bin or 'Auto'}, rfc_type={stock_rfc}, cmd_rate={new_info['cmd_rate']}; "
            f"kept DRAM clock at {new_info['dram_mhz']} MHz). Reboot to apply."
        ),
    }


def renice_pid(pid, nice_val):
    require_root()
    nv = max(-10, min(19, int(nice_val)))
    p = int(pid)
    os.setpriority(os.PRIO_PROCESS, p, nv)
    return {"ok": True, "pid": p, "nice": nv, "message": f"Set nice {nv} on PID {p}."}


def dram_restore():
    require_root()
    boot_dev = detect_boot_mmc_dev()
    if not boot_dev:
        return {"ok": False, "error": "Could not detect MMC/SD boot block device."}

    bak = _find_stock_bl2_backup()
    if bak:
        buf = open(bak, "rb").read()
        info = hw.inspect_bl2_bytes(buf)
        rb_sha = _write_boot_bl2_verified(boot_dev, buf)
        return {
            "ok": True,
            "boot_dev": boot_dev,
            "restored_from": bak,
            "new_mhz": info["dram_mhz"],
            "readback_sha256": rb_sha,
            "message": f"Restored stock BL2 ({info['dram_mhz']} MHz) from {bak} onto {boot_dev}. Reboot to apply.",
        }

    cur_buf = _read_boot_bl2(boot_dev)
    patched_buf, old_info, new_info = hw.patch_bl2_bytes(cur_buf, 1320)
    rb_sha = _write_boot_bl2_verified(boot_dev, patched_buf)
    return {
        "ok": True,
        "boot_dev": boot_dev,
        "new_mhz": new_info["dram_mhz"],
        "readback_sha256": rb_sha,
        "message": f"Patched BL2 back from {old_info['dram_mhz']} -> 1320 MHz on {boot_dev}. Reboot to apply.",
    }


def persist_enable():
    require_root()
    _ensure_baseline_saved()
    state = _capture_runtime_state()
    policies = state["policies"]
    cur_boost = state["boost"]
    gpu = state["gpu"]

    topo_by_name = {p["policy"]: p for p in hw.get_cpu_topology()}
    for pname, cfg in policies.items():
        if pname in topo_by_name:
            cfg["gov"], _ = _boost_safe_gov(cfg["gov"], cfg["max_khz"], topo_by_name[pname])

    lines = [
        "#!/usr/bin/env bash",
        "# Auto-generated by N2-Unleasher to apply CPU & GPU settings at boot.",
        "set -uo pipefail",
        "",
        "apply_policy() {",
        '    local policy="$1" gov="$2" min_f="$3" max_f="$4"',
        '    local pdir="/sys/devices/system/cpu/cpufreq/${policy}"',
        '    [[ -d "${pdir}" ]] || return 0',
        '    local cur_max',
        '    cur_max="$(cat "${pdir}/scaling_max_freq" 2>/dev/null || echo 0)"',
        '    if [[ "${min_f}" =~ ^[0-9]+$ && "${max_f}" =~ ^[0-9]+$ ]]; then',
        '        if (( max_f > cur_max )); then',
        '            printf "%s\\n" "${max_f}" > "${pdir}/scaling_max_freq" 2>/dev/null || true',
        '            printf "%s\\n" "${min_f}" > "${pdir}/scaling_min_freq" 2>/dev/null || true',
        "        else",
        '            printf "%s\\n" "${min_f}" > "${pdir}/scaling_min_freq" 2>/dev/null || true',
        '            printf "%s\\n" "${max_f}" > "${pdir}/scaling_max_freq" 2>/dev/null || true',
        "        fi",
        "    fi",
        '    [[ -n "${gov}" ]] && printf "%s\\n" "${gov}" > "${pdir}/scaling_governor" 2>/dev/null || true',
        "}",
        "",
    ]

    if cur_boost == "1":
        lines += [
            "park_policy() {",
            '    local policy="$1"',
            '    local pdir="/sys/devices/system/cpu/cpufreq/${policy}"',
            '    [[ -d "${pdir}" ]] || return 0',
            '    local govs cur_f',
            '    govs="$(cat "${pdir}/scaling_available_governors" 2>/dev/null || echo "")"',
            '    cur_f="$(cat "${pdir}/scaling_cur_freq" 2>/dev/null || echo "")"',
            '    if [[ " ${govs} " == *" userspace "* ]]; then',
            '        printf "userspace\\n" > "${pdir}/scaling_governor" 2>/dev/null || true',
            '        [[ "${cur_f}" =~ ^[0-9]+$ ]] && printf "%s\\n" "${cur_f}" > "${pdir}/scaling_setspeed" 2>/dev/null || true',
            '    elif [[ " ${govs} " == *" powersave "* ]]; then',
            '        printf "powersave\\n" > "${pdir}/scaling_governor" 2>/dev/null || true',
            "    fi",
            "}",
            "",
        ]
        for pname in sorted(policies):
            lines.append(f"park_policy {shlex.quote(pname)}")
        lines.append(f"printf '1\\n' > {shlex.quote(hw.BOOST_FILE)} 2>/dev/null || true")
        lines.append("")
        for pname, cfg in sorted(policies.items()):
            lines.append(
                f"apply_policy {shlex.quote(pname)} '' {shlex.quote(str(cfg['min_khz'] or ''))} {shlex.quote(str(cfg['max_khz'] or ''))}"
            )
        lines.append("")
        for pname, cfg in sorted(policies.items()):
            lines.append(
                f"printf '%s\\n' {shlex.quote(cfg['gov'])} > {shlex.quote(os.path.join(hw.CPUFREQ_ROOT, pname, 'scaling_governor'))} 2>/dev/null || true"
            )
    else:
        for pname, cfg in sorted(policies.items()):
            lines.append(
                f"apply_policy {shlex.quote(pname)} {shlex.quote(cfg['gov'])} {shlex.quote(str(cfg['min_khz'] or ''))} {shlex.quote(str(cfg['max_khz'] or ''))}"
            )
        if cur_boost == "0":
            lines.append(f"printf '0\\n' > {shlex.quote(hw.BOOST_FILE)} 2>/dev/null || true")

    if gpu is not None:
        lines.append("")
        lines.append(f"# GPU devfreq settings ({hw.GPU_DEVFREQ_DIR})")
        if gpu["max_hz"] is not None:
            lines.append(
                f"printf '%s\\n' {shlex.quote(str(gpu['max_hz']))} > {shlex.quote(os.path.join(hw.GPU_DEVFREQ_DIR, 'max_freq'))} 2>/dev/null || true"
            )
        if gpu["gov"]:
            lines.append(
                f"printf '%s\\n' {shlex.quote(gpu['gov'])} > {shlex.quote(os.path.join(hw.GPU_DEVFREQ_DIR, 'governor'))} 2>/dev/null || true"
            )

    os.makedirs(os.path.dirname(APPLY_SCRIPT), exist_ok=True)
    with open(APPLY_SCRIPT, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(APPLY_SCRIPT, 0o755)

    unit_text = f"""[Unit]
Description=Apply N2-Unleasher CPU and GPU overclock settings
After=multi-user.target

[Service]
Type=oneshot
ExecStart={APPLY_SCRIPT}
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""
    with open(hw.SYSTEMD_UNIT, "w", encoding="utf-8") as f:
        f.write(unit_text)

    # Disable legacy odroid-n2-oc.service so both don't fight on boot
    if os.path.isfile(hw.LEGACY_SYSTEMD_UNIT):
        subprocess.run(
            ["systemctl", "disable", "--now", hw.LEGACY_SYSTEMD_SERVICE_NAME],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", hw.SYSTEMD_SERVICE_NAME], check=True)
    return {"ok": True, "message": f"Enabled reboot persistence via {hw.SYSTEMD_SERVICE_NAME}."}


def persist_disable():
    require_root()
    for unit_name, unit_path in (
        (hw.SYSTEMD_SERVICE_NAME, hw.SYSTEMD_UNIT),
        (hw.LEGACY_SYSTEMD_SERVICE_NAME, hw.LEGACY_SYSTEMD_UNIT),
    ):
        subprocess.run(
            ["systemctl", "disable", "--now", unit_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if os.path.isfile(unit_path):
            os.remove(unit_path)
    for script in (APPLY_SCRIPT, "/usr/local/sbin/odroid-n2-oc-apply.sh"):
        if os.path.isfile(script):
            os.remove(script)
    subprocess.run(["systemctl", "daemon-reload"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "message": "Removed reboot persistence service(s)."}


def revert_all():
    require_root()
    notes = []

    if os.path.isfile(BASELINE_FILE):
        with open(BASELINE_FILE, "r", encoding="utf-8") as f:
            base = json.load(f)
        apply_cpu_config({"policies": base.get("policies", {}), "boost": int(base["boost"]) if base.get("boost") in ("0", "1") else 0})
        if base.get("gpu"):
            apply_gpu_config(gov=base["gpu"].get("gov"), max_hz=base["gpu"].get("max_hz"))
        notes.append("Restored runtime CPU & GPU baseline.")
    else:
        # Still safely drop boost & GPU > 800 MHz
        if hw.get_boost_state() == "1":
            topo = hw.get_cpu_topology()
            pols = {
                p["policy"]: {
                    "gov": p["gov"],
                    "min_khz": min(p["min_khz"] or p["available_khz"][-1], p["available_khz"][-1]),
                    "max_khz": p["available_khz"][-1],
                }
                for p in topo
                if p["available_khz"]
            }
            apply_cpu_config({"policies": pols, "boost": 0})
            notes.append("Disabled CPU boost.")
        gpu = hw.get_gpu_info()
        if gpu and gpu["max_hz"] > hw.GPU_STOCK_MAX_HZ:
            apply_gpu_config(gov=gpu["gov"], max_hz=hw.GPU_STOCK_MAX_HZ)
            notes.append("Restored GPU max to 800 MHz.")

    persist_disable()
    notes.append("Removed reboot persistence.")

    remove_cpu_overlay()
    remove_gpu_overlay()
    notes.append("Removed CPU & GPU DT overlays.")

    bak = _find_stock_bl2_backup()
    boot_dev = detect_boot_mmc_dev()
    if bak and boot_dev:
        cur = _read_boot_bl2(boot_dev)
        stock = open(bak, "rb").read()
        if hashlib.sha256(cur).hexdigest() != hashlib.sha256(stock).hexdigest():
            _write_boot_bl2_verified(boot_dev, stock)
            notes.append(f"Restored stock BL2 on {boot_dev}.")

    notes.append("Reboot to finish unloading DT overlays / BL2 changes.")
    return {"ok": True, "message": " ".join(notes)}


def status_root():
    require_root()
    out = {
        "ok": True,
        "dram_pll": None,
        "dram_timings": None,
        "boot_dev": None,
        "bl2": None,
        "bl2_backup": _find_stock_bl2_backup(),
        "bl2_backup_confirmed": _get_dram_oc_unlock_info(),
        "baseline_saved": os.path.isfile(BASELINE_FILE),
        "persistence": hw.get_persistence_status(),
    }
    try:
        out["dram_pll"] = hw.read_dram_pll_info()
    except Exception as exc:
        out["dram_pll"] = {"error": str(exc)}

    try:
        out["dram_timings"] = hw.read_dram_timings_info()
    except Exception as exc:
        out["dram_timings"] = {"readable": False, "error": str(exc)}

    boot_dev = detect_boot_mmc_dev()
    out["boot_dev"] = boot_dev
    if boot_dev:
        try:
            buf = _read_boot_bl2(boot_dev)
            out["bl2"] = hw.inspect_bl2_bytes(buf)
        except Exception as exc:
            out["bl2"] = {"error": str(exc)}
    return out


def run_selftest():
    """Non-destructive self-test (no root required)."""
    print("=== N2-Unleasher Helper Self-Test ===")
    boards = [
        {
            "id": "odroid-n2",
            "label": "ODROID-N2",
            "big_max_uv": 1022000,
            "little_max_uv": 1022000,
            "max_uv": 1022000,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2.dtb",
            "little_turbo_mhz": [2016, 2040, 2064, 2088, 2112, 2136, 2160, 2184, 2208],
            "big_turbo_mhz": [2004, 2016, 2040, 2064, 2088, 2112, 2136, 2160, 2184, 2208],
            "compatible_str": "hardkernel,odroid-n2",
        },
        {
            "id": "odroid-n2-plus",
            "label": "ODROID-N2+",
            "big_max_uv": 1040000,
            "little_max_uv": 1040000,
            "max_uv": 1040000,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2-plus.dtb",
            "little_turbo_mhz": [
                2040, 2064, 2088, 2112, 2136, 2160,
                2184, 2208, 2232, 2256, 2280, 2304,
            ],
            "big_turbo_mhz": [2424, 2448, 2472, 2496],
            "compatible_str": "hardkernel,odroid-n2-plus",
        },
        {
            "id": "odroid-n2l",
            "label": "ODROID-N2L",
            "big_max_uv": 1040000,
            "little_max_uv": 1040000,
            "max_uv": 1040000,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2l.dtb",
            "little_turbo_mhz": [
                2040, 2064, 2088, 2112, 2136, 2160,
                2184, 2208, 2232, 2256, 2280, 2304,
            ],
            "big_turbo_mhz": [2424, 2448, 2472, 2496],
            "compatible_str": "hardkernel,odroid-n2l",
        },
        {
            "id": "odroid-go-ultra",
            "label": "ODROID-GO Ultra",
            "big_max_uv": 1025000,
            "little_max_uv": 1012500,
            "max_uv": 1025000,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-go-ultra.dtb",
            "little_turbo_mhz": [
                2016, 2040, 2064, 2088, 2112, 2136, 2160,
                2184, 2208, 2232, 2256, 2280, 2304,
            ],
            "big_turbo_mhz": [
                2004, 2016, 2040, 2064, 2088, 2112, 2136, 2160, 2184, 2208,
                2232, 2256, 2280, 2304, 2328, 2352, 2376, 2400, 2424, 2448,
                2472, 2496,
            ],
            "compatible_str": "hardkernel,odroid-go-ultra",
        },
    ]

    with tempfile.TemporaryDirectory(prefix="n2u-selftest-") as td:
        for board in boards:
            if not os.path.isfile(board["dtb"]):
                print(f"SKIP: {board['dtb']} not found")
                continue
            cpu_dts = _build_cpu_overlay_dts(board)
            _, merged_cpu = _compile_and_validate_overlay(cpu_dts, f"{board['id']}-cpu", board["dtb"], td)
            dts_out = subprocess.check_output(["dtc", "-q", "-I", "dtb", "-O", "dts", merged_cpu], text=True)
            turbo_cnt = dts_out.count("turbo-mode;")
            expected = len(board["little_turbo_mhz"]) + len(board["big_turbo_mhz"])
            assert turbo_cnt == expected, f"{board['id']} expected {expected} turbo nodes, got {turbo_cnt}"
            print(f"CPU overlay [{board['label']:<15}] : PASS ({turbo_cnt} turbo nodes merged cleanly)")

            gpu_dts = _build_gpu_overlay_dts(board)
            _, merged_gpu = _compile_and_validate_overlay(gpu_dts, f"{board['id']}-gpu", board["dtb"], td)
            gdts_out = subprocess.check_output(["dtc", "-q", "-I", "dtb", "-O", "dts", merged_gpu], text=True)
            for mhz in hw.GPU_OC_STEPS_MHZ:
                assert f"opp-{mhz * 1000000}" in gdts_out, f"Missing GPU opp-{mhz * 1000000}"
            print(f"GPU overlay [{board['label']:<15}] : PASS ({len(hw.GPU_OC_STEPS_MHZ)} GPU nodes 840-1000 MHz merged cleanly)")

    uboot_path = "/usr/lib/linux-u-boot-current-odroidn2/u-boot.bin"
    if os.path.isfile(uboot_path):
        with open(uboot_path, "rb") as f:
            f.seek(512)
            stock = f.read(hw.BL2_SIZE)
        orig_info = hw.inspect_bl2_bytes(stock)
        p1, _, i1 = hw.patch_bl2_bytes(
            stock,
            target_mhz=1368,
            is_2t_timing=1,
            ddr_rfc_type=7,
            max_core_timing_freq=1600,
        )
        # Simulate backup-driven timing strap revert while keeping overclocked DRAM clock (1368 MHz)
        rev_tim, _, i_rev = hw.patch_bl2_bytes(
            p1,
            target_mhz=None,
            is_2t_timing=orig_info["is_2t_timing"],
            ddr_rfc_type=orig_info["ddr_rfc_type"],
            max_core_timing_freq=orig_info["max_core_timing_freq"],
            allow_stock_restore=True,
        )
        assert i_rev["dram_mhz"] == 1368, "Timing revert unexpectedly changed DRAM clock!"
        assert i_rev["max_core_timing_freq"] == orig_info["max_core_timing_freq"]
        assert i_rev["ddr_rfc_type"] == orig_info["ddr_rfc_type"]
        assert i_rev["is_2t_timing"] == orig_info["is_2t_timing"]

        rt_stock, _, i_rt = hw.patch_bl2_bytes(
            rev_tim,
            target_mhz=orig_info["dram_mhz"],
        )
        assert rt_stock == stock, "BL2 freq+timing round-trip did not match original stock bytes!"

        # Verify rejected unsafe straps raise ValueError
        for bad_label, kwargs in (
            ("rfc=5 (160ns)", {"ddr_rfc_type": 5}),
            ("rfc=6 (260ns)", {"ddr_rfc_type": 6}),
            ("bin=1200 (<CL18)", {"max_core_timing_freq": 1200}),
            ("is_2t_timing=0 (1T)", {"is_2t_timing": 0}),
        ):
            raised = False
            try:
                hw.patch_bl2_bytes(stock, **kwargs)
            except ValueError:
                raised = True
            assert raised, f"Expected ValueError for disallowed strap: {bad_label}"

        print(
            f"BL2 dynamic round-trip        : PASS "
            f"(slots={[hex(x) for x in orig_info['slots']]}, "
            f"{orig_info['dram_mhz']}/bin={orig_info['max_core_timing_freq']}/rfc={orig_info['ddr_rfc_type']} -> "
            f"{i1['dram_mhz']}/bin={i1['max_core_timing_freq']}/rfc={i1['ddr_rfc_type']} -> "
            f"{i_rt['dram_mhz']}/bin={i_rt['max_core_timing_freq']}/rfc={i_rt['ddr_rfc_type']} bit-for-bit match + unsafe straps rejected)"
        )
    else:
        print(f"SKIP: {uboot_path} not found")

    # Verify string boost normalization doesn't regress
    for s_val, expected in (("0", 0), ("1", 1)):
        norm = int(s_val) if isinstance(s_val, str) and s_val in ("0", "1") else s_val
        assert norm == expected

    # schedutil -> ondemand only when max is in the boost range
    _pol = {"available_khz": [1000000, 1992000], "available_governors": ["ondemand", "schedutil"]}
    assert _boost_safe_gov("schedutil", 2160000, _pol) == ("ondemand", True)
    assert _boost_safe_gov("schedutil", 1992000, _pol) == ("schedutil", False)
    assert _boost_safe_gov("performance", 2160000, _pol) == ("performance", False)

    # Verify BL2 backup/unlock helper commands parse cleanly
    _p = _build_cmd_parser()
    assert _p.parse_args(["dram-backup", "/tmp/bl2.bin", "--uid", "1000", "--gid", "1000"]).cmd == "dram-backup"
    assert _p.parse_args(["dram-unlock"]).cmd == "dram-unlock"

    print("Self-test                     : ALL CHECKS PASSED")
    return 0


def _build_cmd_parser():
    parser = argparse.ArgumentParser(description="N2-Unleasher privileged backend helper")
    parser.add_argument("--selftest", action="store_true", help="Non-destructive overlay & BL2 check")
    parser.add_argument("--daemon", action="store_true", help="Persistent single-auth JSON-line IPC mode")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("status-root")

    p_cpu = sub.add_parser("apply-cpu")
    p_cpu.add_argument("json_payload")

    p_gpu = sub.add_parser("apply-gpu")
    p_gpu.add_argument("--gov", default=None)
    p_gpu.add_argument("--max-hz", type=int, default=None)

    sub.add_parser("install-cpu-overlay")
    sub.add_parser("remove-cpu-overlay")
    sub.add_parser("install-gpu-overlay")
    sub.add_parser("remove-gpu-overlay")

    p_dram = sub.add_parser("dram-set")
    p_dram.add_argument("mhz", type=int)

    p_dtim = sub.add_parser("dram-timings")
    p_dtim.add_argument("--timing-bin", type=int, default=None)
    p_dtim.add_argument("--rfc", type=int, default=None)

    sub.add_parser("dram-timings-revert")
    sub.add_parser("dram-restore")

    p_dbak = sub.add_parser("dram-backup")
    p_dbak.add_argument("dest_path")
    p_dbak.add_argument("--uid", type=int, default=None)
    p_dbak.add_argument("--gid", type=int, default=None)

    sub.add_parser("dram-unlock")

    p_rn = sub.add_parser("renice")
    p_rn.add_argument("pid", type=int)
    p_rn.add_argument("nice_val", type=int)

    sub.add_parser("persist-enable")
    sub.add_parser("persist-disable")
    sub.add_parser("revert-all")
    return parser


def _dispatch_parsed(args):
    if args.cmd == "status-root":
        return status_root()
    if args.cmd == "apply-cpu":
        return apply_cpu_config(json.loads(args.json_payload))
    if args.cmd == "apply-gpu":
        return apply_gpu_config(gov=args.gov, max_hz=args.max_hz)
    if args.cmd == "install-cpu-overlay":
        return install_cpu_overlay()
    if args.cmd == "remove-cpu-overlay":
        return remove_cpu_overlay()
    if args.cmd == "install-gpu-overlay":
        return install_gpu_overlay()
    if args.cmd == "remove-gpu-overlay":
        return remove_gpu_overlay()
    if args.cmd == "dram-set":
        return dram_set_mhz(args.mhz)
    if args.cmd == "dram-timings":
        return dram_set_timings(
            max_core_timing_freq=args.timing_bin,
            ddr_rfc_type=args.rfc,
        )
    if args.cmd == "dram-timings-revert":
        return dram_revert_timings()
    if args.cmd == "dram-restore":
        return dram_restore()
    if args.cmd == "dram-backup":
        return dram_backup_export(args.dest_path, owner_uid=args.uid, owner_gid=args.gid)
    if args.cmd == "dram-unlock":
        return dram_unlock_confirm()
    if args.cmd == "renice":
        return renice_pid(args.pid, args.nice_val)
    if args.cmd == "persist-enable":
        return persist_enable()
    if args.cmd == "persist-disable":
        return persist_disable()
    if args.cmd == "revert-all":
        return revert_all()
    return {"ok": False, "error": f"Unknown command: {args.cmd}"}


def _dispatch_command(cmd, args_list):
    parser = _build_cmd_parser()
    try:
        args = parser.parse_args([cmd] + list(args_list or []))
        return _dispatch_parsed(args)
    except SystemExit:
        return {"ok": False, "error": f"Invalid arguments for command '{cmd}': {args_list}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def run_daemon():
    """Persistent root helper reading JSON-line requests from stdin and writing JSON lines to stdout."""
    require_root()
    sys.stdout.write(json.dumps({"ok": True, "ready": True, "pid": os.getpid()}) + "\n")
    sys.stdout.flush()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = str(req.get("cmd", ""))
            args_list = req.get("args", [])
            if cmd == "quit":
                sys.stdout.write(json.dumps({"ok": True, "message": "Bye"}) + "\n")
                sys.stdout.flush()
                return 0
            result = _dispatch_command(cmd, args_list)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(result) + "\n")
        sys.stdout.flush()
    return 0


def main():
    parser = _build_cmd_parser()
    args = parser.parse_args()
    if args.selftest:
        sys.exit(run_selftest())
    if args.daemon:
        sys.exit(run_daemon())
    if not args.cmd:
        parser.print_help()
        sys.exit(1)

    try:
        result = _dispatch_parsed(args)
    except Exception as exc:
        result = {"ok": False, "error": str(exc)}

    print(json.dumps(result))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
