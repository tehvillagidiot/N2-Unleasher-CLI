# N2-Unleasher-CLI (v1.0.6)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Standalone **zero-GTK headless CLI** for monitoring, stress-testing, and reversibly overclocking **ODROID S922X / G12B** single-board computers (**N2**, **N2+**, **N2L**, and **GO Ultra**) on Debian, Ubuntu, and Armbian.

> Looking for the desktop GTK3 GUI app? See **[N2-Unleasher](https://github.com/tehvillagidiot/N2-Unleasher)**.

## Features

- **Zero-GTK / Zero-X11:** Uses only the Python standard library (plus `ctypes` against Mesa GBM/EGL/GLES2 for the headless 3D GPU stress test). Safe for minimal SSH/server images.
- **Interactive Menu & Scriptable Subcommands:** Full parity with the desktop suite (`status`, `monitor`, `cpu`, `gpu`, `gpu-stress`, `mlucas`, `overlay`, `dram`, `persist`, `revert`, `about`).
- **Live Terminal Monitor** (**500 / 1000 / 1500 / 2000 ms** refresh): Per-core clock, ASCII bar, load %, Min/Peak MHz, governor, Mali-G52 GPU clock, CPU/DDR temperatures, `VDDCPU_A`/`VDDCPU_B` voltages, and Boost state.
- **CPU Overclock** (DT `turbo-mode` overlay + safe `userspace`-parked boost transition): Supports **dynamic downclocking** with **`ondemand`** (`1000 MHz .. cap`; mainline Linux `schedutil` caps at the non-boost boot frequency), locked `performance` presets, and a 15-second auto-revert prompt (`--no-confirm` for automation).
- **GPU Overclock** (Mali-G52 up to **1000 MHz** via `gp0_pll` DT overlay): `840–1000 MHz` steps with 15-second auto-revert confirmation.
- **Integrated Headless Stress Tests:**
  - **CPU / RAM — Mlucas (Prime95 ARM64):** Residue-verified FFT torture test (`small`, `large`, `blend`, or `custom` `40K–1024K`, excluding `32K`), pinned `-cpu` affinity, `85 °C` thermal cutoff, and live `Res64`/`MaxErr` reporting.
  - **GPU — 3D Load & Artifact Test (Mali-G52 Panfrost):** Offscreen GBM + EGL + OpenGL ES 2.0 3D raymarcher (`light` `512×512`, `heavy` `768×768 + FBM`, `extreme` `1024×1024`) with periodic deterministic SHA-256 frame verification, `glGetError()` checks, stall detection, and `85 °C` cutoff.
- **RAM Overclock & Timing Straps** (DDR4 boards: N2 / N2+; read-only PLL/DMC readout on LPDDR4 boards: N2L / GO Ultra):
  - Live `AM_DDR_PLL_CNTL0` (`0xff638c00`) and `DMC_DRAM_*` hardware timing register readout (`0xff638400`, with automatic TrustZone-mask detection).
  - **Required Stock BL2 Backup & Unlock Gate:** Before DDR4 frequency or timing strap flashing unlocks, you must export a verified 64 KB backup of your own board's stock BL2 (`sudo n2-unleasher-cli dram backup <path>`, then copy it off the SD card — BL2 must match the U-Boot/FIP in sectors `129+`), or confirm an existing off-device backup (`dram unlock --yes`).
  - Frequency ladder up to **1500 MHz (DDR4-3000)** on sectors `1..128` (MBR sector 0 & onboard SPI flash untouched, exact SHA-256 readback verification).
  - Safe timing straps only: **>= CL18 timing bins** (`Auto`, `1320`, `1466`, `1600 MHz`) with JEDEC/CL/ns readout (`19-19-19-43`, `21-21-21-47`, `22-22-22-52`), **`tRFC` `350 ns` (7) or `550 ns` (8 stock)** only (`160 ns`/`260 ns` removed), **2T command rate enforced** (`1T` removed), and `dram timings-revert --yes` (restores each board's own saved `bl2.stock.bin` factory timing straps while keeping the active DRAM clock).
- **Reboot Persistence & Safety:** Opt-in `n2-unleasher.service` (auto-disables legacy `odroid-n2-oc.service`) and one-command `sudo n2-unleasher-cli revert`.

## Supported Boards & Hardware Caps

| Board | Big (Cortex-A73) Cap | LITTLE (Cortex-A53) Cap | Max CPU Voltage | RAM Type | GPU Cap | RAM OC (BL2) |
|---|---|---|---|---|---|---|
| **ODROID-N2** | **2208 MHz** | **2208 MHz** | `1022 mV` (PWM ceiling) | DDR4 *(1.2 V fixed)* | **1000 MHz** | Up to **DDR4-3000** (`1500 MHz`) |
| **ODROID-N2+** | **2496 MHz** | **2304 MHz** | `1040 mV` (PWM ceiling) | DDR4 *(1.2 V fixed)* | **1000 MHz** | Up to **DDR4-3000** (`1500 MHz`) |
| **ODROID-N2L** | **2496 MHz** | **2304 MHz** | `1040 mV` (PWM ceiling) | LPDDR4 *(1608 MHz, 1.1 V fixed)* | **1000 MHz** | Disabled *(readout only)* |
| **ODROID-GO Ultra** | **2496 MHz** | **2304 MHz** | `1025 / 1012.5 mV` (RK818/817) | LPDDR4 *(1608 MHz, 1.1 V fixed)* | **1000 MHz** | Disabled *(readout only)* |

> **Hardware Notes:**
> - **DRAM voltage:** DDR4 (N2 / N2+) is fixed at **1.2 V**; LPDDR4 (N2L / GO Ultra) is fixed at **1.1 V**.
> - **SPI Flash Safety:** N2-Unleasher-CLI never opens or writes `/dev/mtd*` or onboard SPI flash. BL2 operations strictly target the MMC/SD boot device holding `/`.

## Dependencies

| Dependency | Package(s) (Debian / Ubuntu / Armbian) | Required For |
|---|---|---|
| **Python 3** | `python3` (3.9+) | Headless CLI, helper, GPU & Mlucas runners |
| **Device Tree Compiler** | `device-tree-compiler` (`dtc`, `fdtoverlay`) | Compiling & validating CPU/GPU DT overlays |
| **Mesa GBM / EGL / GLES2** | `libgbm1`, `libegl1`, `libgles2` | Headless 3D Mali-G52 stress test (`Panfrost`) |
| **Mlucas** *(optional)* | `mlucas` (or `~/.local/bin/mlucas`) | Integrated Prime95 ARM64 FFT torture test |
| **System Utilities** | `systemd`, `util-linux` (`lsblk`, `findmnt`), `coreutils` (`dd`, `sha256sum`) | Persistence service, boot device detection & BL2 verification |
| **Windows PowerShell** *(external recovery)* | PowerShell 5.1+ (Run as Administrator) | `recovery\restore-bl2-sd.ps1` |

## Quick Install (.deb package, recommended)

Download the package from the [latest release](https://github.com/tehvillagidiot/N2-Unleasher-CLI/releases/latest) and install it with `apt`, which pulls in all required dependencies automatically:

```bash
wget https://github.com/tehvillagidiot/N2-Unleasher-CLI/releases/download/v1.0.6/n2-unleasher-cli_1.0.6_all.deb
sudo apt install ./n2-unleasher-cli_1.0.6_all.deb
```

- Installs `n2-unleasher-cli` and `n2-unleasher-helper` to `/usr/bin` and the Windows recovery kit to `/usr/share/n2-unleasher-cli/recovery/`. No GTK or X11 packages are pulled in.
- `mlucas` is a *recommended* package and is installed automatically when available in your distribution's repositories.
- **Upgrade:** install a newer `.deb` the same way. **Uninstall:** run `sudo n2-unleasher-cli revert` first (to return clocks to stock), then `sudo apt remove n2-unleasher-cli`. Saved state and your stock BL2 backup in `/var/lib/n2-unleasher/` are intentionally kept.
- `n2-unleasher-cli` and the desktop [`n2-unleasher`](https://github.com/tehvillagidiot/N2-Unleasher) package conflict with each other (they ship the same commands); install only one.

> **Upgrading from an `install.sh` user install?** `~/.local/bin` takes precedence over `/usr/bin`, so remove the old copy first:
> ```bash
> rm -f ~/.local/bin/n2-unleasher-cli ~/.local/bin/n2-unleasher-helper
> rm -rf ~/.local/share/n2-unleasher-cli
> ```

### Build the .deb from Source
Only `dpkg-deb` (part of `dpkg`) is needed; no root required:
```bash
git clone https://github.com/tehvillagidiot/N2-Unleasher-CLI.git
cd N2-Unleasher-CLI
./packaging/build-deb.sh          # -> dist/n2-unleasher-cli_<version>_all.deb
sudo apt install ./dist/n2-unleasher-cli_*_all.deb
```

## Manual Install & Build Instructions

### 1. Clone the Repository
```bash
git clone https://github.com/tehvillagidiot/N2-Unleasher-CLI.git
cd N2-Unleasher-CLI
```

### 2. Install System Dependencies (Debian / Ubuntu / Armbian)
```bash
sudo apt update
sudo apt install python3 device-tree-compiler libgbm1 libegl1 libgles2
```

### 3. Install or Build Optional Mlucas (Prime95 ARM64)
Option A — from distribution packages (when available):
```bash
sudo apt install mlucas
```
Option B — build from source on ARM64:
```bash
git clone https://github.com/primesearch/Mlucas.git
cd Mlucas
# Follow upstream ARM64 build instructions and place/symlink the binary at ~/.local/bin/mlucas
```

### 4. Install N2-Unleasher-CLI
User-space install (recommended, no `sudo` required):
```bash
chmod +x install.sh
./install.sh
```
Installs `~/.local/bin/n2-unleasher-cli` and `~/.local/bin/n2-unleasher-helper`.

System-wide install (`/usr/local/bin`):
```bash
sudo ./install.sh --system
```

### 5. Verify Installation
```bash
n2-unleasher-cli --selftest
n2-unleasher-helper --selftest
```

## Usage & Subcommand Reference

```bash
# Interactive menu
sudo n2-unleasher-cli

# Telemetry, live monitor & credits (no root required)
n2-unleasher-cli status
n2-unleasher-cli status --json
n2-unleasher-cli monitor --interval 500          # 500 | 1000 | 1500 | 2000 ms
n2-unleasher-cli monitor --interval 500 --count 5
n2-unleasher-cli about

# Integrated headless stress tests (no root required)
n2-unleasher-cli gpu-stress --preset heavy --duration 60
n2-unleasher-cli mlucas --profile large --cores all --duration 120
n2-unleasher-cli mlucas --profile custom --fft 64 --iters 1000 --cores big

# Scriptable overclocking & management (root required)
sudo n2-unleasher-cli cpu --policy policy2 --min 1000 --max 2160 --gov ondemand
sudo n2-unleasher-cli gpu --max 912 --gov simple_ondemand
sudo n2-unleasher-cli overlay cpu install
sudo n2-unleasher-cli overlay gpu install
sudo n2-unleasher-cli dram status
sudo n2-unleasher-cli dram backup ~/bl2-stock.bin   # required once before RAM OC (copy off SD card!)
# or, if you already hold an off-device backup:
sudo n2-unleasher-cli dram unlock --yes
sudo n2-unleasher-cli dram set 1344 --yes
sudo n2-unleasher-cli dram timings --timing-bin 1466 --rfc 8 --yes
sudo n2-unleasher-cli dram timings-revert --yes
sudo n2-unleasher-cli dram restore
sudo n2-unleasher-cli persist enable
sudo n2-unleasher-cli revert
```

Pass `--no-confirm` with `cpu` or `gpu` in automated scripts to skip the 15-second dead-man's-switch auto-revert prompt.

## External Recovery on Windows (`recovery/restore-bl2-sd.ps1`)

If a DRAM clock or timing change fails training (black screen on boot):

1. Insert the microSD card into your Windows PC.
2. Open **PowerShell as Administrator** and run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File "recovery\restore-bl2-sd.ps1"
   ```
   *(No proprietary vendor BL2 image is bundled. Type `B` at the prompt to open a Windows file picker, drag-and-drop your saved backup `.bin` file from any folder/USB drive, or pass `-Bl2Path "C:\path\to\bl2-stock.bin"`. Any 64 KB `*.bin` backup placed beside the script is also detected automatically.)*
3. Pick the microSD card's Disk Number. The script inspects the SD card's existing BL2 first and **refuses to flash across mismatched DRAM types** (for example, refusing to write a DDR4 N2 backup onto an LPDDR4 N2L / GO Ultra card unless `-Force` is explicitly passed).
4. Review the side-by-side current vs. backup summary and type `RESTORE`.

Writes **ONLY bytes `512..66047` (sectors `1..128`)** with exact SHA-256 readback verification, rolling back **both** BL2 DRAM frequency and all BL2 timing straps bit-for-bit while leaving MBR sector 0 and all partitions untouched. Use `-BackupOnly` (recommended before DRAM OC on any board/U-Boot build so BL2 matches sectors `129+` FIP) or `-VerifyOnly` for dry-run checks. *(DT overlays and `n2-unleasher.service` live inside the `ext4` root filesystem; remove those via `sudo n2-unleasher-cli revert` or from Linux/WSL2 if ever needed.)*

## About & Credits

| Project | Authors | Role | Links |
|---|---|---|---|
| **Mlucas (GIMPS ARM64 FFT Engine)** | Ernst W. Mayer & Great Internet Mersenne Prime Search (GIMPS) | Residue-verified Lucas-Lehmer FFT CPU & RAM torture-test engine | [GitHub: primesearch/Mlucas](https://github.com/primesearch/Mlucas) · [Mlucas README](https://www.mersenneforum.org/mayer/README.html) · [GIMPS](https://www.mersenne.org/) |
| **Armbian** | Armbian Project & contributors | Linux OS, kernel packaging, DT overlay loader (`armbianEnv.txt`), and U-Boot packaging | [GitHub: armbian/build](https://github.com/armbian/build) · [armbian.com](https://www.armbian.com/) |
| **Hardkernel ODROID (N2 / N2+ / N2L / GO Ultra) & U-Boot** | Hardkernel Co., Ltd. | Hardware platforms, wikis, and `odroidg12-v2015.01` DDR/BL2 `timing.h` & `timing.c` reference | [GitHub: hardkernel/u-boot](https://github.com/hardkernel/u-boot) · [N2 Wiki](https://wiki.odroid.com/odroid-n2/odroid-n2) · [N2L Wiki](https://wiki.odroid.com/odroid-n2l/odroid-n2l) · [GO Ultra Wiki](https://wiki.odroid.com/odroid_go_ultra/odroid_go_ultra) |
| **Amlogic S922X / G12B SoC & Mainline Linux (`meson-g12b`)** | Amlogic Inc., BayLibre (Neil Armstrong, Kevin Hilman), Martin Blumenstingl & `linux-amlogic` contributors | S922X datasheet, DMC/DDR_PLL register docs, cpufreq, and `meson-g12b` device trees | [GitHub: torvalds/linux](https://github.com/torvalds/linux) · [kernel.org](https://www.kernel.org/) |
| **Mesa / Panfrost (Mali-G52 OpenGL ES, EGL & GBM)** | Mesa 3D Graphics Library & Panfrost developers (Alyssa Rosenzweig, Boris Brezillon, Collabora, et al.) | Open-source Mali-G52 GPU driver powering the headless 3D raymarch load & artifact test | [GitLab: mesa/mesa](https://gitlab.freedesktop.org/mesa/mesa) · [Panfrost Docs](https://docs.mesa3d.org/drivers/panfrost.html) |
| **GTK 3 & PyGObject** *(GUI companion repo)* | The GNOME Project | Desktop GUI toolkit used by [N2-Unleasher](https://github.com/tehvillagidiot/N2-Unleasher) | [GitLab: GNOME/gtk](https://gitlab.gnome.org/GNOME/gtk) · [GitLab: GNOME/pygobject](https://gitlab.gnome.org/GNOME/pygobject) · [gtk.org](https://www.gtk.org/) |
| **Device Tree Compiler (`dtc` / `fdtoverlay`)** | David Gibson, Jon Loeliger & contributors | Compiles and dry-run validates CPU and GPU overclock Device Tree overlays | [GitHub: dgibson/dtc](https://github.com/dgibson/dtc) · [kernel.org git](https://git.kernel.org/pub/scm/utils/dtc/dtc.git/) |
| **glmark2** | Linaro / Alexandros Frantzis & Jesse Barker | Optional external OpenGL ES 2.0 benchmark reference | [GitHub: glmark2/glmark2](https://github.com/glmark2/glmark2) |
| **Debian & Ubuntu ARM64** | Debian Project & Canonical Ubuntu | Upstream ARM64 binary packages (`mlucas`, `mesa`, `device-tree-compiler`) | [debian.org](https://www.debian.org/) · [ubuntu.com](https://ubuntu.com/) |

## License

All original source code, scripts, and documentation in this repository are licensed under the **[MIT License](LICENSE)** (`Copyright (c) 2026 tehvillagidiot`).

- **No Warranty / Overclocking Risk:** This software is provided **"AS IS"**, without warranty of any kind. Overclocking CPU, GPU, or DRAM frequencies and modifying BL2 bootloader straps carry inherent risks of instability or data loss and are performed at your own risk.
- **Third-Party Components:** External tools and libraries invoked or linked by this software (including Mlucas, Mesa / Panfrost, `dtc`, Armbian, and Debian/Ubuntu packages) are not bundled and remain governed by their respective upstream licenses. No proprietary vendor BL2 firmware is redistributed; each user backs up their own board's stock BL2 prior to RAM overclocking.
