"""N2-Unleasher: Native GTK3 & CLI overclocking/monitoring suite for ODROID S922X boards."""

APP_NAME = "N2-Unleasher"
VERSION = "1.0.0"
LICENSE = "MIT"
LICENSE_URL = "https://opensource.org/licenses/MIT"

CREDITS = (
    {
        "name": "Mlucas (GIMPS ARM64 FFT Engine)",
        "authors": "Ernst W. Mayer & Great Internet Mersenne Prime Search (GIMPS)",
        "role": "Residue-verified Lucas-Lehmer FFT CPU & RAM torture-test engine.",
        "links": (
            ("GitHub: primesearch/Mlucas", "https://github.com/primesearch/Mlucas"),
            ("Mlucas README", "https://www.mersenneforum.org/mayer/README.html"),
            ("GIMPS", "https://www.mersenne.org/"),
        ),
    },
    {
        "name": "Armbian",
        "authors": "Armbian Project & contributors",
        "role": "Linux OS, kernel packaging, DT overlay loader (armbianEnv.txt), and U-Boot packaging.",
        "links": (
            ("GitHub: armbian/build", "https://github.com/armbian/build"),
            ("armbian.com", "https://www.armbian.com/"),
        ),
    },
    {
        "name": "Hardkernel ODROID (N2 / N2+ / N2L / GO Ultra) & U-Boot",
        "authors": "Hardkernel Co., Ltd.",
        "role": "Hardware platforms, wikis, and odroidg12-v2015.01 DDR/BL2 timing.h & timing.c reference.",
        "links": (
            ("GitHub: hardkernel/u-boot", "https://github.com/hardkernel/u-boot"),
            ("ODROID-N2 Wiki", "https://wiki.odroid.com/odroid-n2/odroid-n2"),
            ("ODROID-N2L Wiki", "https://wiki.odroid.com/odroid-n2l/odroid-n2l"),
            ("ODROID-GO Ultra Wiki", "https://wiki.odroid.com/odroid_go_ultra/odroid_go_ultra"),
        ),
    },
    {
        "name": "Amlogic S922X / G12B SoC & Mainline Linux (meson-g12b)",
        "authors": "Amlogic Inc., BayLibre (Neil Armstrong, Kevin Hilman), Martin Blumenstingl & linux-amlogic contributors",
        "role": "S922X datasheet, DMC/DDR_PLL register documentation, cpufreq, and meson-g12b device trees.",
        "links": (
            ("GitHub: torvalds/linux", "https://github.com/torvalds/linux"),
            ("kernel.org", "https://www.kernel.org/"),
        ),
    },
    {
        "name": "Mesa / Panfrost (Mali-G52 OpenGL ES, EGL & GBM)",
        "authors": "Mesa 3D Graphics Library & Panfrost developers (Alyssa Rosenzweig, Boris Brezillon, Collabora, et al.)",
        "role": "Open-source Mali-G52 GPU driver powering the headless/embedded 3D raymarch load & artifact test.",
        "links": (
            ("GitLab: mesa/mesa", "https://gitlab.freedesktop.org/mesa/mesa"),
            ("Panfrost Docs", "https://docs.mesa3d.org/drivers/panfrost.html"),
        ),
    },
    {
        "name": "GTK 3 & PyGObject",
        "authors": "The GNOME Project",
        "role": "Native Linux desktop GUI toolkit and Python GObject introspection bindings.",
        "links": (
            ("GitLab: GNOME/gtk", "https://gitlab.gnome.org/GNOME/gtk"),
            ("GitLab: GNOME/pygobject", "https://gitlab.gnome.org/GNOME/pygobject"),
            ("gtk.org", "https://www.gtk.org/"),
        ),
    },
    {
        "name": "Device Tree Compiler (dtc / fdtoverlay)",
        "authors": "David Gibson, Jon Loeliger & contributors",
        "role": "Compiles and dry-run validates CPU and GPU overclock Device Tree overlays.",
        "links": (
            ("GitHub: dgibson/dtc", "https://github.com/dgibson/dtc"),
            ("kernel.org git", "https://git.kernel.org/pub/scm/utils/dtc/dtc.git/"),
        ),
    },
    {
        "name": "glmark2",
        "authors": "Linaro / Alexandros Frantzis & Jesse Barker",
        "role": "Optional external OpenGL ES 2.0 benchmark reference.",
        "links": (
            ("GitHub: glmark2/glmark2", "https://github.com/glmark2/glmark2"),
        ),
    },
    {
        "name": "Debian & Ubuntu ARM64",
        "authors": "Debian Project & Canonical Ubuntu",
        "role": "Upstream ARM64 binary packages (mlucas, mesa, python3-gi, device-tree-compiler, policykit-1).",
        "links": (
            ("debian.org", "https://www.debian.org/"),
            ("ubuntu.com", "https://ubuntu.com/"),
        ),
    },
)
