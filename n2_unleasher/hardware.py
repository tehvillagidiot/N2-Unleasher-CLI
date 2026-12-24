"""Hardware discovery, live telemetry, and dynamic BL2 parsing for ODROID-N2 / N2+.

All telemetry functions in this module work without root privileges except
read_dram_pll_info() and raw block-device BL2 access (performed by helper.py).
"""

import glob
import hashlib
import mmap
import os
import re
import struct

CPUFREQ_ROOT = "/sys/devices/system/cpu/cpufreq"
BOOST_FILE = os.path.join(CPUFREQ_ROOT, "boost")
GPU_DEVFREQ_DIR = "/sys/class/devfreq/ffe40000.gpu"
GPU_STOCK_MAX_HZ = 799999987
GPU_CAP_HZ = 1000000000
GPU_CAP_MHZ = 1000

OVERLAY_DIR = "/boot/overlay-user"
ARMBIAN_ENV = "/boot/armbianEnv.txt"

CPU_OVERLAY_NAME = "n2-unleasher-cpu"
GPU_OVERLAY_NAME = "n2-unleasher-gpu"
LEGACY_CPU_OVERLAYS = ("odroid-n2-oc-turbo", "odroid-n2-oc-2004")

CPU_OVERLAY_DTBO = os.path.join(OVERLAY_DIR, f"{CPU_OVERLAY_NAME}.dtbo")
GPU_OVERLAY_DTBO = os.path.join(OVERLAY_DIR, f"{GPU_OVERLAY_NAME}.dtbo")

SYSTEMD_SERVICE_NAME = "n2-unleasher.service"
SYSTEMD_UNIT = f"/etc/systemd/system/{SYSTEMD_SERVICE_NAME}"
LEGACY_SYSTEMD_SERVICE_NAME = "odroid-n2-oc.service"
LEGACY_SYSTEMD_UNIT = f"/etc/systemd/system/{LEGACY_SYSTEMD_SERVICE_NAME}"

# Allowed DRAM frequency ladder (MHz) — capped at 1500 MHz (DDR4-3000)
DRAM_FREQ_LADDER = [1320, 1344, 1368, 1392, 1416, 1440, 1464, 1488, 1500]
DRAM_FREQ_NOTES = {
    1320: "Stock (DDR4-2640)",
    1344: "+1.8% (DDR4-2688) — conservative first step",
    1368: "+3.6% (DDR4-2736)",
    1392: "+5.5% (DDR4-2784)",
    1416: "+7.3% (DDR4-2832)",
    1440: "+9.1% (DDR4-2880) — aggressive for 1.2V DDR4",
    1464: "+10.9% (DDR4-2928) — very aggressive",
    1488: "+12.7% (DDR4-2976) — extreme",
    1500: "+13.6% (DDR4-3000) — cap",
}

# GPU overclock steps above stock 800 MHz (capped at 1000 MHz)
GPU_OC_STEPS_MHZ = [840, 864, 888, 912, 936, 960, 984, 1000]

# Amlogic G12B DDR_PLL OD lookup table (S922X Datasheet Table 6-11)
DDR_PLL_OD_DIV = {0: 2, 1: 3, 2: 4, 3: 6, 4: 8}

BL2_SIZE = 65536
BL2_SECTORS = 128
DDR_SET_STRIDE = 0x270  # 624 bytes
DDR_IS2T_REL_OFF = 0x0C
DDR_FREQ_REL_OFF = 0x34
DDR_RFC_TYPE_REL_OFF = 0x3E
DDR_MAX_CORE_TIMING_REL_OFF = 0x66

DDR_RFC_TYPE_LABELS = {
    7: "DDR4-8Gb (350 ns)",
    8: "DDR4-16Gb / 2Gbx8 (550 ns, stock)",
}
_ALL_RFC_TYPE_LABELS = {
    5: "DDR4-2Gb (160 ns, legacy)",
    6: "DDR4-4Gb (260 ns, legacy)",
    7: "DDR4-8Gb (350 ns)",
    8: "DDR4-16Gb / 2Gbx8 (550 ns, stock)",
    9: "LPDDR4-2Gb (read-only)",
    10: "LPDDR4-3Gb (read-only)",
    11: "LPDDR4-4Gb (read-only)",
    12: "LPDDR4-8Gb (read-only)",
}

# Only >= CL18 timing bins are offered
DDR_TIMING_BIN_OPTIONS = [0, 1320, 1466, 1600]
DDR_TIMING_BIN_LABELS = {
    0: "Auto (match DRAM clock, stock)",
    1320: "1320 MHz bin — DDR4-2666 (CL19)",
    1466: "1466 MHz bin — DDR4-2933 (CL21)",
    1600: "1600 MHz bin — DDR4-3200 (CL22)",
}
DDR_TIMING_BIN_SPECS = {
    0: {
        "grade": "Auto (dynamic)",
        "cl_range": "CL19–22",
        "primary": "Scales with DRAM clock (~19-19-19-43 @ 1320 MHz, 20-20-20-44 @ 1368 MHz)",
        "trc": "62–74 cycles",
        "tcwl": "14–16 cycles",
        "cl_typ": None,
        "notes": "Recommended default; automatically matches JEDEC speed bin to your active DRAM clock.",
    },
    1320: {
        "grade": "DDR4-2666",
        "cl_range": "CL19",
        "primary": "19-19-19-43",
        "trc": "62 cycles",
        "tcwl": "14 cycles",
        "cl_typ": 19,
        "notes": "Stock DDR4-2640 timings; tighter cycle counts if forced above 1320 MHz.",
    },
    1466: {
        "grade": "DDR4-2933",
        "cl_range": "CL21",
        "primary": "21-21-21-47",
        "trc": "68 cycles",
        "tcwl": "16 cycles",
        "cl_typ": 21,
        "notes": "Looser cycle counts — helpful for stabilizing 1368–1464 MHz.",
    },
    1600: {
        "grade": "DDR4-3200",
        "cl_range": "CL22",
        "primary": "22-22-22-52",
        "trc": "74 cycles",
        "tcwl": "16 cycles",
        "cl_typ": 22,
        "notes": "Loosest JEDEC DDR4 timing bin — helpful for stabilizing 1440–1500 MHz (DDR4-3000).",
    },
}


def format_timing_bin_readout(bin_mhz, active_dram_mhz=1320):
    """Return a concise multi-field readout string for a selected BL2 timing bin."""
    spec = DDR_TIMING_BIN_SPECS.get(int(bin_mhz))
    if not spec:
        return f"Timing bin {bin_mhz} MHz (custom/unlisted)"
    dram = active_dram_mhz if active_dram_mhz and active_dram_mhz > 0 else 1320
    if spec["cl_typ"] is None:
        if dram <= 1344:
            est_cl = 19
        elif dram <= 1416:
            est_cl = 20
        elif dram <= 1464:
            est_cl = 21
        else:
            est_cl = 22
        ns = (est_cl / float(dram)) * 1000.0
        cas_s = f"~CL{est_cl} ({ns:.2f} ns @ {dram} MHz)"
    else:
        cl = spec["cl_typ"]
        ns = (cl / float(dram)) * 1000.0
        cas_s = f"CL{cl} ({ns:.2f} ns @ {dram} MHz)"
    return (
        f"Grade: {spec['grade']} | {spec['cl_range']} | Primary: {spec['primary']}\n"
        f"tRC: {spec['trc']} | tCWL: {spec['tcwl']} | Effective CAS: {cas_s}\n"
        f"Note: {spec['notes']}"
    )

# S922X Datasheet V0.2 DMC unsecure registers (base 0xFF638400 -> page offset 0x400 + reg*4)
_DMC_TIMING_REGS = {
    "tMRD": 0x00,
    "tRFC": 0x01,
    "tRP": 0x02,
    "tRTW": 0x03,
    "tCL": 0x04,
    "tCWL": 0x05,
    "tRAS": 0x06,
    "tRC": 0x07,
    "tRCD": 0x08,
    "tRRD": 0x09,
    "tFAW": 0x0A,
    "tRTP": 0x0B,
    "tWR": 0x0C,
    "tWTR": 0x0D,
    "tCCD": 0x0E,
    "tREFI": 0x2D,
}


def read_text(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().replace("\x00", "").strip()
    except OSError:
        return default


def read_ints(path):
    raw = read_text(path)
    if not raw:
        return []
    return sorted({int(x) for x in raw.split() if x.isdigit()})


def detect_board_info():
    """Detect ODROID S922X / G12B board (N2, N2+, N2L, GO Ultra) and return caps & DTB path."""
    compat = read_text("/proc/device-tree/compatible").lower()
    model = read_text("/proc/device-tree/model") or "Unknown Board"
    ml = model.lower()

    if "odroid-go-ultra" in compat or "go-ultra" in ml or "go ultra" in ml:
        return {
            "id": "odroid-go-ultra",
            "model": model,
            "label": "ODROID-GO Ultra",
            "big_cap_mhz": 2496,
            "little_cap_mhz": 2304,
            "big_max_uv": 1025000,
            "little_max_uv": 1012500,
            "max_uv": 1025000,
            "max_mv": "1025 / 1012.5",
            "ram_type": "LPDDR4",
            "ram_voltage_v": "1.1 V",
            "ram_oc_supported": False,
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
        }
    if "odroid-n2l" in compat or "n2l" in ml:
        return {
            "id": "odroid-n2l",
            "model": model,
            "label": "ODROID-N2L",
            "big_cap_mhz": 2496,
            "little_cap_mhz": 2304,
            "big_max_uv": 1040000,
            "little_max_uv": 1040000,
            "max_uv": 1040000,
            "max_mv": 1040,
            "ram_type": "LPDDR4",
            "ram_voltage_v": "1.1 V",
            "ram_oc_supported": False,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2l.dtb",
            "little_turbo_mhz": [
                2040, 2064, 2088, 2112, 2136, 2160,
                2184, 2208, 2232, 2256, 2280, 2304,
            ],
            "big_turbo_mhz": [2424, 2448, 2472, 2496],
            "compatible_str": "hardkernel,odroid-n2l",
        }
    if "odroid-n2-plus" in compat or "n2-plus" in ml or "n2+" in ml or "n2plus" in ml:
        return {
            "id": "odroid-n2-plus",
            "model": model,
            "label": "ODROID-N2+",
            "big_cap_mhz": 2496,
            "little_cap_mhz": 2304,
            "big_max_uv": 1040000,
            "little_max_uv": 1040000,
            "max_uv": 1040000,
            "max_mv": 1040,
            "ram_type": "DDR4",
            "ram_voltage_v": "1.2 V",
            "ram_oc_supported": True,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2-plus.dtb",
            "little_turbo_mhz": [
                2040, 2064, 2088, 2112, 2136, 2160,
                2184, 2208, 2232, 2256, 2280, 2304,
            ],
            "big_turbo_mhz": [2424, 2448, 2472, 2496],
            "compatible_str": "hardkernel,odroid-n2-plus",
        }
    if "hardkernel,odroid-n2" in compat or "odroid-n2" in ml:
        return {
            "id": "odroid-n2",
            "model": model,
            "label": "ODROID-N2",
            "big_cap_mhz": 2208,
            "little_cap_mhz": 2208,
            "big_max_uv": 1022000,
            "little_max_uv": 1022000,
            "max_uv": 1022000,
            "max_mv": 1022,
            "ram_type": "DDR4",
            "ram_voltage_v": "1.2 V",
            "ram_oc_supported": True,
            "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2.dtb",
            "little_turbo_mhz": [2016, 2040, 2064, 2088, 2112, 2136, 2160, 2184, 2208],
            "big_turbo_mhz": [2004, 2016, 2040, 2064, 2088, 2112, 2136, 2160, 2184, 2208],
            "compatible_str": "hardkernel,odroid-n2",
        }
    return {
        "id": "unknown",
        "model": model,
        "label": model,
        "big_cap_mhz": 2208,
        "little_cap_mhz": 2208,
        "big_max_uv": 1022000,
        "little_max_uv": 1022000,
        "max_uv": 1022000,
        "max_mv": 1022,
        "ram_type": "DDR4",
        "ram_voltage_v": "1.2 V",
        "ram_oc_supported": True,
        "dtb": "/boot/dtb/amlogic/meson-g12b-odroid-n2.dtb",
        "little_turbo_mhz": [],
        "big_turbo_mhz": [],
        "compatible_str": "",
    }


def _cpu_part_map():
    part_map = {}
    cur_cpu = None
    for line in read_text("/proc/cpuinfo").splitlines():
        if line.startswith("processor"):
            parts = line.split(":")
            if len(parts) == 2 and parts[1].strip().isdigit():
                cur_cpu = int(parts[1].strip())
        elif line.startswith("CPU part") and cur_cpu is not None:
            parts = line.split(":")
            if len(parts) == 2:
                part_map[cur_cpu] = parts[1].strip().lower()
    return part_map


_PART_NAMES = {
    "0xd03": ("Cortex-A53", "LITTLE"),
    "0xd04": ("Cortex-A35", "LITTLE"),
    "0xd05": ("Cortex-A55", "LITTLE"),
    "0xd09": ("Cortex-A73", "big"),
    "0xd0a": ("Cortex-A75", "big"),
    "0xd0b": ("Cortex-A76", "big"),
}


def discover_cores():
    """Return sorted list of per-core dicts: id, core_name, tier, label, cpufreq_dir."""
    parts = _cpu_part_map()
    cores = []
    for cdir in sorted(
        glob.glob("/sys/devices/system/cpu/cpu[0-9]*"),
        key=lambda p: int(re.search(r"cpu(\d+)$", p).group(1)),
    ):
        cid = int(re.search(r"cpu(\d+)$", cdir).group(1))
        cname, tier = _PART_NAMES.get(parts.get(cid, ""), ("ARM", "Core"))
        cores.append(
            {
                "id": cid,
                "core_name": cname,
                "tier": tier,
                "label": f"{cname} ({tier})",
                "cpufreq_dir": os.path.join(cdir, "cpufreq"),
            }
        )
    return cores


def get_cpu_topology():
    """Return list of cpufreq policy dicts with frequencies and governors."""
    parts = _cpu_part_map()
    policies = sorted(
        glob.glob(os.path.join(CPUFREQ_ROOT, "policy*")),
        key=lambda p: int(re.search(r"(\d+)$", p).group(1)),
    )
    out = []
    for pdir in policies:
        pname = os.path.basename(pdir)
        cpus_s = read_text(os.path.join(pdir, "related_cpus")) or read_text(
            os.path.join(pdir, "affected_cpus")
        )
        cpus = [int(x) for x in cpus_s.split() if x.isdigit()]
        if not cpus:
            continue
        cname, tier = _PART_NAMES.get(parts.get(cpus[0], ""), ("ARM", "Core"))
        cur_khz = read_text(os.path.join(pdir, "cpuinfo_cur_freq")) or read_text(
            os.path.join(pdir, "scaling_cur_freq")
        )
        min_khz = read_text(os.path.join(pdir, "scaling_min_freq"))
        max_khz = read_text(os.path.join(pdir, "scaling_max_freq"))
        hw_min = read_text(os.path.join(pdir, "cpuinfo_min_freq"))
        hw_max = read_text(os.path.join(pdir, "cpuinfo_max_freq"))
        gov = read_text(os.path.join(pdir, "scaling_governor")) or "?"
        govs = read_text(os.path.join(pdir, "scaling_available_governors")).split()
        avail_khz = read_ints(os.path.join(pdir, "scaling_available_frequencies"))
        boost_khz = read_ints(os.path.join(pdir, "scaling_boost_frequencies"))
        out.append(
            {
                "policy": pname,
                "core_name": cname,
                "tier": tier,
                "label": f"{cname} ({tier})",
                "cpus": cpus,
                "cur_khz": int(cur_khz) if cur_khz.isdigit() else None,
                "min_khz": int(min_khz) if min_khz.isdigit() else None,
                "max_khz": int(max_khz) if max_khz.isdigit() else None,
                "hw_min_khz": int(hw_min) if hw_min.isdigit() else 0,
                "hw_max_khz": int(hw_max) if hw_max.isdigit() else 0,
                "gov": gov,
                "available_governors": govs,
                "available_khz": avail_khz,
                "boost_khz": boost_khz,
            }
        )
    return out


def read_core_freq_info(cpufreq_dir):
    def _mhz(filename):
        val = read_text(os.path.join(cpufreq_dir, filename))
        return round(int(val) / 1000.0) if val.isdigit() else None

    cur = _mhz("cpuinfo_cur_freq")
    if cur is None:
        cur = _mhz("scaling_cur_freq")
    min_f = _mhz("cpuinfo_min_freq")
    max_f = _mhz("cpuinfo_max_freq")
    s_max = _mhz("scaling_max_freq")
    gov = read_text(os.path.join(cpufreq_dir, "scaling_governor")) or "?"
    return {
        "cur_mhz": cur,
        "min_mhz": min_f if min_f is not None else 0,
        "max_mhz": max_f if max_f is not None else (s_max or 0),
        "scale_max_mhz": s_max,
        "gov": gov,
    }


def read_proc_stat_cpus():
    stats = {}
    for line in read_text("/proc/stat").splitlines():
        m = re.match(r"^cpu(\d+)\s+(.+)$", line)
        if not m:
            continue
        cid = int(m.group(1))
        nums = [int(x) for x in m.group(2).split() if x.isdigit()]
        if len(nums) >= 4:
            idle = nums[3] + (nums[4] if len(nums) >= 5 else 0)
            stats[cid] = (idle, sum(nums))
    return stats


def calc_load_pct(prev, curr):
    if prev is None or curr is None:
        return None
    d_idle = curr[0] - prev[0]
    d_total = curr[1] - prev[1]
    if d_total <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * max(0, d_total - d_idle) / d_total))


def get_thermal_zones():
    """Return dict {'cpu': float|None, 'ddr': float|None, 'zones': list}."""
    cpu_t = None
    ddr_t = None
    zones = []
    for tz in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        temp_s = read_text(os.path.join(tz, "temp"))
        if not re.match(r"^-?\d+$", temp_s):
            continue
        raw = int(temp_s)
        temp_c = raw / 1000.0 if abs(raw) > 1000 else float(raw)
        ztype = read_text(os.path.join(tz, "type")).lower()
        zones.append({"name": os.path.basename(tz), "type": ztype, "temp_c": temp_c})
        if cpu_t is None and ("cpu" in ztype or "soc" in ztype):
            cpu_t = temp_c
        elif ddr_t is None and "ddr" in ztype:
            ddr_t = temp_c
    if cpu_t is None and zones:
        cpu_t = zones[0]["temp_c"]
    return {"cpu": cpu_t, "ddr": ddr_t, "zones": zones}


def get_vddcpu_voltages():
    out = {}
    for rdir in sorted(glob.glob("/sys/class/regulator/regulator.*")):
        name = read_text(os.path.join(rdir, "name"))
        if "VDDCPU" in name.upper() or "VDD_CPU" in name.upper():
            uv_s = read_text(os.path.join(rdir, "microvolts"))
            if uv_s.isdigit():
                out[name] = round(int(uv_s) / 1000.0)
    return out


def get_boost_state():
    val = read_text(BOOST_FILE)
    return val if val in ("0", "1") else None


def get_gpu_info():
    """Return live Mali-G52 GPU devfreq info dict, or None if absent."""
    if not os.path.isdir(GPU_DEVFREQ_DIR):
        return None
    cur_s = read_text(os.path.join(GPU_DEVFREQ_DIR, "cur_freq"))
    min_s = read_text(os.path.join(GPU_DEVFREQ_DIR, "min_freq"))
    max_s = read_text(os.path.join(GPU_DEVFREQ_DIR, "max_freq"))
    gov = read_text(os.path.join(GPU_DEVFREQ_DIR, "governor")) or "?"
    govs = read_text(os.path.join(GPU_DEVFREQ_DIR, "available_governors")).split()
    avail = read_ints(os.path.join(GPU_DEVFREQ_DIR, "available_frequencies"))
    cur_hz = int(cur_s) if cur_s.isdigit() else None
    min_hz = int(min_s) if min_s.isdigit() else (avail[0] if avail else 0)
    max_hz = int(max_s) if max_s.isdigit() else (avail[-1] if avail else 0)
    hw_max_hz = avail[-1] if avail else max_hz
    return {
        "cur_hz": cur_hz,
        "cur_mhz": round(cur_hz / 1e6) if cur_hz is not None else None,
        "min_hz": min_hz,
        "min_mhz": round(min_hz / 1e6) if min_hz else 0,
        "max_hz": max_hz,
        "max_mhz": round(max_hz / 1e6) if max_hz else 0,
        "hw_max_hz": hw_max_hz,
        "hw_max_mhz": round(hw_max_hz / 1e6) if hw_max_hz else 0,
        "available_hz": avail,
        "gov": gov,
        "available_governors": govs,
    }


def _env_overlays():
    if not os.path.isfile(ARMBIAN_ENV):
        return []
    for line in read_text(ARMBIAN_ENV).splitlines():
        if line.startswith("user_overlays="):
            return [t for t in line[len("user_overlays="):].split() if t]
    return []


def get_overlay_statuses(board_info=None):
    if board_info is None:
        board_info = detect_board_info()
    env_ovs = _env_overlays()

    cpu_installed = os.path.isfile(CPU_OVERLAY_DTBO) and (CPU_OVERLAY_NAME in env_ovs)
    legacy_cpu = [
        name
        for name in LEGACY_CPU_OVERLAYS
        if name in env_ovs or os.path.isfile(os.path.join(OVERLAY_DIR, f"{name}.dtbo"))
    ]
    little_top_node = f"/proc/device-tree/opp-table-0/opp-{board_info['little_cap_mhz'] * 1000000}"
    big_top_node = f"/proc/device-tree/opp-table-1/opp-{board_info['big_cap_mhz'] * 1000000}"
    cpu_live = os.path.isdir(little_top_node) and os.path.isdir(big_top_node)

    # Check if an older 2400 MHz node is live on an original N2
    if board_info["id"] == "odroid-n2" and os.path.isdir(
        "/proc/device-tree/opp-table-1/opp-2400000000"
    ):
        cpu_live = False

    gpu_installed = os.path.isfile(GPU_OVERLAY_DTBO) and (GPU_OVERLAY_NAME in env_ovs)
    gpu_live = os.path.isdir("/proc/device-tree/opp-table-gpu/opp-1000000000")

    return {
        "cpu_installed": cpu_installed,
        "cpu_live": cpu_live,
        "cpu_legacy": legacy_cpu,
        "gpu_installed": gpu_installed,
        "gpu_live": gpu_live,
        "env_overlays": env_ovs,
    }


def get_persistence_status():
    import subprocess

    def _is_enabled(unit):
        try:
            res = subprocess.run(
                ["systemctl", "is-enabled", unit],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            return res.returncode == 0
        except Exception:
            return False

    new_file = os.path.isfile(SYSTEMD_UNIT)
    new_enabled = new_file and _is_enabled(SYSTEMD_SERVICE_NAME)
    legacy_file = os.path.isfile(LEGACY_SYSTEMD_UNIT)
    legacy_enabled = legacy_file and _is_enabled(LEGACY_SYSTEMD_SERVICE_NAME)
    return {
        "installed": new_file,
        "enabled": new_enabled,
        "legacy_installed": legacy_file,
        "legacy_enabled": legacy_enabled,
    }


def read_dram_pll_info():
    """Read AM_DDR_PLL_CNTL0 at 0xff638c00 (requires root). Returns dict."""
    fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
    try:
        mm = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ, offset=0xFF638000)
        try:
            v0 = struct.unpack_from("<I", mm, 0xC00)[0]
        finally:
            mm.close()
    finally:
        os.close(fd)

    m = v0 & 0x1FF
    n = (v0 >> 10) & 0x1F
    od = (v0 >> 16) & 0x7
    od1 = 2 if ((v0 >> 19) & 0x1) else 1
    od_div = DDR_PLL_OD_DIV.get(od)
    if not n or not od_div:
        return {"raw": f"0x{v0:08x}", "mhz": None, "mts": None, "m": m, "n": n, "od": od, "od1": od1}
    freq = (24.0 * m) / (n * od_div * od1)
    return {
        "raw": f"0x{v0:08x}",
        "mhz": round(freq, 1),
        "mts": round(freq * 2),
        "m": m,
        "n": n,
        "od": od,
        "od_div": od_div,
        "od1": od1,
    }


def read_dram_timings_info():
    """Read live DMC_DRAM_* timing registers at 0xff638400 (requires root).

    Gracefully detects all-zero readback as TrustZone-masked (readable=False).
    """
    fd = os.open("/dev/mem", os.O_RDONLY | os.O_SYNC)
    try:
        mm = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ, offset=0xFF638000)
        try:
            raw_vals = {}
            for name, reg_idx in _DMC_TIMING_REGS.items():
                raw_vals[name] = struct.unpack_from("<I", mm, 0x400 + reg_idx * 4)[0]
        finally:
            mm.close()
    finally:
        os.close(fd)

    if all(v == 0 for v in raw_vals.values()):
        return {
            "readable": False,
            "raw": {k: f"0x{v:08x}" for k, v in raw_vals.items()},
            "cycles": {},
            "summary": "Unavailable (DMC timing registers masked by TrustZone / returned 0x0)",
            "note": "Use BL2 ddr_set_t straps below to inspect or modify DDR4 timing configuration.",
        }

    cycles = {
        "tMRD": raw_vals["tMRD"] & 0xF,
        "tRFC": raw_vals["tRFC"] & 0x3FF,
        "tRP": raw_vals["tRP"] & 0x3F,
        "tRP_1b": (raw_vals["tRP"] >> 16) & 0x3F,
        "tRTW": raw_vals["tRTW"] & 0x3F,
        "tCL": raw_vals["tCL"] & 0x3F,
        "tCWL": raw_vals["tCWL"] & 0x3F,
        "tRAS": raw_vals["tRAS"] & 0xFF,
        "tRC": raw_vals["tRC"] & 0xFF,
        "tRCD": raw_vals["tRCD"] & 0xFF,
        "tRRD_S": raw_vals["tRRD"] & 0x3F,
        "tRRD_L": (raw_vals["tRRD"] >> 16) & 0x3F,
        "tFAW": raw_vals["tFAW"] & 0xFF,
        "tRTP": raw_vals["tRTP"] & 0x3F,
        "tWR": raw_vals["tWR"] & 0x3F,
        "tWTR_S": raw_vals["tWTR"] & 0x3F,
        "tWTR_L": (raw_vals["tWTR"] >> 16) & 0x3F,
        "tCCD_S": raw_vals["tCCD"] & 0xF,
        "tCCD_L": (raw_vals["tCCD"] >> 16) & 0xF,
        "t100ns": raw_vals["tREFI"] & 0xFF,
        "tREFI_100ns": (raw_vals["tREFI"] >> 8) & 0xFF,
    }
    summary = (
        f"CL{cycles['tCL']}-{cycles['tRCD']}-{cycles['tRP']}-{cycles['tRAS']} "
        f"(tRC {cycles['tRC']}, tRFC {cycles['tRFC']}, tCWL {cycles['tCWL']})"
    )
    return {
        "readable": True,
        "raw": {k: f"0x{v:08x}" for k, v in raw_vals.items()},
        "cycles": cycles,
        "summary": summary,
    }


def inspect_bl2_bytes(buf):
    """Validate an Amlogic G12B 64 KB BL2 buffer dynamically (N2 & N2+).

    Returns dict with checksums, slot offsets, DRAM clock, timing straps, and electricals.
    Raises ValueError on any structural or checksum violation.
    """
    if len(buf) != BL2_SIZE:
        raise ValueError(f"Invalid BL2 size: {len(buf)} bytes (expected {BL2_SIZE})")
    if buf[0x10:0x14] != b"@AML":
        raise ValueError(f"Invalid @AML magic at 0x10: {buf[0x10:0x14]!r}")

    stored_sha = bytes(buf[0x50:0x70])
    calc_sha = hashlib.sha256(bytes(buf[0x10:0x50]) + bytes(buf[0x70:BL2_SIZE])).digest()
    if stored_sha != calc_sha:
        raise ValueError(
            f"@AML SHA-256 mismatch: stored={stored_sha.hex()} calc={calc_sha.hex()}"
        )

    acs_off = buf.find(b"acs__", 0x1000)
    if acs_off == -1:
        raise ValueError("ACS header marker 'acs__' not found in BL2")
    if buf[acs_off + 0x10 : acs_off + 0x15] != b"ddrs_":
        raise ValueError(f"Missing 'ddrs_' marker at 0x{acs_off + 0x10:04x}")

    _ddrs_ver, ddrs_len, _ddrs_addr = struct.unpack_from("<HHI", buf, acs_off + 0x14)
    expected_slots = ddrs_len // DDR_SET_STRIDE if ddrs_len >= DDR_SET_STRIDE else 0

    # Dynamically locate ddr_set_t ("cfg.") slots before acs_off
    scan_start = max(0x1000, acs_off - 0x2000)
    slots = []
    pos = scan_start
    while True:
        idx = buf.find(b"cfg.", pos, acs_off)
        if idx == -1:
            break
        if idx + DDR_MAX_CORE_TIMING_REL_OFF + 2 <= acs_off:
            freq = struct.unpack_from("<H", buf, idx + DDR_FREQ_REL_OFF)[0]
            if 600 <= freq <= 1800:
                slots.append((idx, freq))
        pos = idx + 4

    if not slots:
        raise ValueError("No valid ddr_set_t 'cfg.' slots found before 'acs__'")

    if expected_slots and len(slots) > expected_slots:
        aligned = [
            s for s in slots if any(abs(s[0] - o[0]) == DDR_SET_STRIDE for o in slots)
        ]
        if len(aligned) == expected_slots:
            slots = aligned

    freqs = [f for _, f in slots]
    if len(set(freqs)) != 1:
        raise ValueError(f"Inconsistent dram_freq values across slots: {slots}")

    slot_offs = [s[0] for s in slots]
    is2t_vals = [buf[o + DDR_IS2T_REL_OFF] for o in slot_offs]
    rfc_vals = [buf[o + DDR_RFC_TYPE_REL_OFF] for o in slot_offs]
    mctf_vals = [struct.unpack_from("<H", buf, o + DDR_MAX_CORE_TIMING_REL_OFF)[0] for o in slot_offs]

    if len(set(is2t_vals)) != 1:
        raise ValueError(f"Inconsistent Is2Ttiming across slots: {is2t_vals}")
    if len(set(rfc_vals)) != 1:
        raise ValueError(f"Inconsistent ddr_rfc_type across slots: {rfc_vals}")
    if len(set(mctf_vals)) != 1:
        raise ValueError(f"Inconsistent max_core_timmming_frequency across slots: {mctf_vals}")

    s0 = slot_offs[0]
    electrical = {
        "dram_type": buf[s0 + 0x0A],
        "dram_rank_config": buf[s0 + 0x0E],
        "pll_ssc_mode": struct.unpack_from("<I", buf, s0 + 0x40)[0],
        "clk_drv_ohm": struct.unpack_from("<H", buf, s0 + 0x44)[0],
        "soc_data_odt_ohm_p": struct.unpack_from("<H", buf, s0 + 0x4E)[0],
        "dram_data_drv_ohm": struct.unpack_from("<H", buf, s0 + 0x52)[0],
        "dram_data_odt_ohm": struct.unpack_from("<H", buf, s0 + 0x54)[0],
        "vref_output_permil": struct.unpack_from("<H", buf, s0 + 0x60)[0],
        "vref_receiver_permil": struct.unpack_from("<H", buf, s0 + 0x62)[0],
        "vref_dram_permil": struct.unpack_from("<H", buf, s0 + 0x64)[0],
    }

    is2t = is2t_vals[0]
    rfc_type = rfc_vals[0]
    mctf = mctf_vals[0]

    return {
        "aml_sha256": stored_sha.hex(),
        "file_sha256": hashlib.sha256(bytes(buf)).hexdigest(),
        "acs_off": acs_off,
        "ddrs_len": ddrs_len,
        "slots": slot_offs,
        "freqs_mhz": freqs,
        "dram_mhz": freqs[0],
        "is_2t_timing": is2t,
        "cmd_rate": "2T" if is2t else "1T",
        "ddr_rfc_type": rfc_type,
        "ddr_rfc_label": _ALL_RFC_TYPE_LABELS.get(rfc_type, f"Unknown ({rfc_type})"),
        "max_core_timing_freq": mctf,
        "electrical": electrical,
    }


def patch_bl2_bytes(
    buf,
    target_mhz=None,
    is_2t_timing=None,
    ddr_rfc_type=None,
    max_core_timing_freq=None,
    allow_stock_restore=False,
):
    """Patch ddr_set_t frequency and/or safe timing straps across all slots & recompute @AML SHA-256."""
    if target_mhz is not None and not (600 <= target_mhz <= 1800):
        raise ValueError(f"Target DRAM frequency out of sane range: {target_mhz} MHz")
    if allow_stock_restore:
        if is_2t_timing is not None and is_2t_timing not in (0, 1):
            raise ValueError(f"Invalid stock Is2Ttiming value: {is_2t_timing}")
        if ddr_rfc_type is not None and not (0 <= ddr_rfc_type <= 15):
            raise ValueError(f"Invalid stock ddr_rfc_type value: {ddr_rfc_type}")
        if max_core_timing_freq is not None and not (
            max_core_timing_freq == 0 or 600 <= max_core_timing_freq <= 1800
        ):
            raise ValueError(f"Invalid stock max_core_timmming_frequency: {max_core_timing_freq}")
    else:
        if is_2t_timing is not None and is_2t_timing != 1:
            raise ValueError("1T command rate is disallowed (only 2T / stock Is2Ttiming=1 is supported)")
        if ddr_rfc_type is not None and ddr_rfc_type not in (7, 8):
            raise ValueError(
                f"Unsupported DDR4 ddr_rfc_type: {ddr_rfc_type} (only 7=350ns and 8=550ns are supported)"
            )
        if max_core_timing_freq is not None and max_core_timing_freq not in DDR_TIMING_BIN_OPTIONS:
            raise ValueError(
                f"Unsupported max_core_timmming_frequency: {max_core_timing_freq} "
                f"(only {DDR_TIMING_BIN_OPTIONS} >= CL18 are supported)"
            )

    work = bytearray(buf)
    info = inspect_bl2_bytes(work)
    for slot_off in info["slots"]:
        if target_mhz is not None:
            struct.pack_into("<H", work, slot_off + DDR_FREQ_REL_OFF, int(target_mhz))
        if is_2t_timing is not None:
            work[slot_off + DDR_IS2T_REL_OFF] = int(is_2t_timing)
        if ddr_rfc_type is not None:
            work[slot_off + DDR_RFC_TYPE_REL_OFF] = int(ddr_rfc_type)
        if max_core_timing_freq is not None:
            struct.pack_into(
                "<H", work, slot_off + DDR_MAX_CORE_TIMING_REL_OFF, int(max_core_timing_freq)
            )

    new_sha = hashlib.sha256(bytes(work[0x10:0x50]) + bytes(work[0x70:BL2_SIZE])).digest()
    work[0x50:0x70] = new_sha

    verified = inspect_bl2_bytes(work)
    if target_mhz is not None and verified["dram_mhz"] != int(target_mhz):
        raise ValueError("Post-patch dram_freq verification mismatch")
    if is_2t_timing is not None and verified["is_2t_timing"] != int(is_2t_timing):
        raise ValueError("Post-patch Is2Ttiming verification mismatch")
    if ddr_rfc_type is not None and verified["ddr_rfc_type"] != int(ddr_rfc_type):
        raise ValueError("Post-patch ddr_rfc_type verification mismatch")
    if (
        max_core_timing_freq is not None
        and verified["max_core_timing_freq"] != int(max_core_timing_freq)
    ):
        raise ValueError("Post-patch max_core_timmming_frequency verification mismatch")
    return bytes(work), info, verified
