"""Zero-GTK 3D GPU load & deterministic artifact verifier for Mali-G52 (Panfrost).

Uses Python stdlib + ctypes against libgbm.so.1, libEGL.so.1, and libGLESv2.so.2
with a surfaceless EGL context (EGL_KHR_no_config_context, falling back to
eglChooseConfig when needed) and an offscreen GL_RGBA8 framebuffer object.
Works identically in headless CLI sessions and embedded inside the GTK3 GUI.
"""

import ctypes
import glob
import hashlib
import os
import threading
import time

from n2_unleasher import hardware as hw

GPU_STRESS_PRESETS = {
    "light": {
        "width": 512,
        "height": 512,
        "steps": 32,
        "label": "Light (512x512, 32-step 3D raymarch)",
    },
    "heavy": {
        "width": 768,
        "height": 768,
        "steps": 56,
        "label": "Heavy (768x768, 56-step 3D shader + FBM)",
    },
    "extreme": {
        "width": 1024,
        "height": 1024,
        "steps": 80,
        "label": "Extreme (1024x1024, 80-step max GPU load)",
    },
}

PREVIEW_WIDTH = 256
PREVIEW_HEIGHT = 256

# EGL / GLES2 constants
_EGL_OPENGL_ES_API = 0x30A0
_EGL_CONTEXT_CLIENT_VERSION = 0x3098
_EGL_NONE = 0x3038
_EGL_SURFACE_TYPE = 0x3033
_EGL_PBUFFER_BIT = 0x0001
_EGL_RENDERABLE_TYPE = 0x3040
_EGL_OPENGL_ES2_BIT = 0x0004
_EGL_RED_SIZE = 0x3024
_EGL_GREEN_SIZE = 0x3023
_EGL_BLUE_SIZE = 0x3022

_GL_VENDOR = 0x1F00
_GL_RENDERER = 0x1F01
_GL_VERSION = 0x1F02
_GL_VERTEX_SHADER = 0x8B31
_GL_FRAGMENT_SHADER = 0x8B30
_GL_COMPILE_STATUS = 0x8B81
_GL_LINK_STATUS = 0x8B82
_GL_FLOAT = 0x1406
_GL_TRIANGLE_STRIP = 0x0005
_GL_FRAMEBUFFER = 0x8D40
_GL_RENDERBUFFER = 0x8D41
_GL_COLOR_ATTACHMENT0 = 0x8CE0
_GL_RGBA8 = 0x8058
_GL_FRAMEBUFFER_COMPLETE = 0x8CD5
_GL_RGBA = 0x1908
_GL_UNSIGNED_BYTE = 0x1401

_VERTEX_SRC = b"""
attribute vec2 a_pos;
varying vec2 v_uv;
void main() {
    v_uv = a_pos;
    gl_Position = vec4(a_pos, 0.0, 1.0);
}
"""

# Flip Y in preview shader so glReadPixels (bottom-up) matches top-down GdkPixbuf directly
_PREVIEW_VERTEX_SRC = b"""
attribute vec2 a_pos;
varying vec2 v_uv;
void main() {
    v_uv = vec2(a_pos.x, -a_pos.y);
    gl_Position = vec4(a_pos, 0.0, 1.0);
}
"""


def _build_fragment_src(max_steps, use_fbm=False):
    fbm_fn = """
float hash3(vec3 p) {
    p = fract(p * 0.3183099 + 0.1);
    p *= 17.0;
    return fract(p.x * p.y * p.z * (p.x + p.y + p.z));
}
float noise3(vec3 x) {
    vec3 i = floor(x);
    vec3 f = fract(x);
    f = f * f * (3.0 - 2.0 * f);
    return mix(
        mix(mix(hash3(i + vec3(0,0,0)), hash3(i + vec3(1,0,0)), f.x),
            mix(hash3(i + vec3(0,1,0)), hash3(i + vec3(1,1,0)), f.x), f.y),
        mix(mix(hash3(i + vec3(0,0,1)), hash3(i + vec3(1,0,1)), f.x),
            mix(hash3(i + vec3(0,1,1)), hash3(i + vec3(1,1,1)), f.x), f.y),
        f.z);
}
float fbm(vec3 p) {
    float v = 0.0;
    float a = 0.5;
    for (int i = 0; i < 3; i++) {
        v += a * noise3(p);
        p = p * 2.05 + vec3(0.3, -0.2, 0.1);
        a *= 0.5;
    }
    return v;
}
""" if use_fbm else ""

    disp_expr = "0.09 * fbm(p * 3.0)" if use_fbm else "0.08 * sin(8.0 * p.x) * sin(8.0 * p.y) * sin(8.0 * p.z)"

    src = f"""
precision highp float;
varying vec2 v_uv;
uniform float u_time;
{fbm_fn}
float sdTorus(vec3 p, vec2 t) {{
    vec2 q = vec2(length(p.xz) - t.x, p.y);
    return length(q) - t.y;
}}
float mapScene(vec3 p, float a) {{
    float c = cos(a), s = sin(a);
    p.xz = mat2(c, -s, s, c) * p.xz;
    p.xy = mat2(c, -s, s, c) * p.xy;
    float d1 = sdTorus(p, vec2(0.88, 0.27));
    float d2 = length(p) - 0.46 + {disp_expr};
    return min(d1, d2);
}}
void main() {{
    vec3 ro = vec3(0.0, 0.0, 2.75);
    vec3 rd = normalize(vec3(v_uv, -1.65));
    float t = 0.0;
    float hit = 0.0;
    int steps = 0;
    for (int i = 0; i < {int(max_steps)}; i++) {{
        vec3 p = ro + rd * t;
        float d = mapScene(p, u_time);
        steps = i;
        if (d < 0.0025) {{
            hit = 1.0;
            break;
        }}
        t += d;
        if (t > 6.5) break;
    }}
    vec3 bg = mix(vec3(0.05, 0.07, 0.14), vec3(0.10, 0.16, 0.26), 0.5 + 0.5 * v_uv.y);
    vec3 col = bg;
    if (hit > 0.5) {{
        vec3 p = ro + rd * t;
        vec2 e = vec2(0.0025, 0.0);
        vec3 n = normalize(vec3(
            mapScene(p + e.xyy, u_time) - mapScene(p - e.xyy, u_time),
            mapScene(p + e.yxy, u_time) - mapScene(p - e.yxy, u_time),
            mapScene(p + e.yyx, u_time) - mapScene(p - e.yyx, u_time)
        ));
        vec3 l1 = normalize(vec3(0.65 * cos(u_time * 0.4), 0.85, 0.75));
        vec3 l2 = normalize(vec3(-0.7, -0.4, 0.5));
        float diff1 = max(dot(n, l1), 0.0);
        float diff2 = max(dot(n, l2), 0.0);
        float spec = pow(max(dot(reflect(-l1, n), -rd), 0.0), 28.0);
        float ao = 1.0 - float(steps) / float({int(max_steps)});
        vec3 base = mix(vec3(0.12, 0.52, 0.96), vec3(0.62, 0.26, 0.96), 0.5 + 0.5 * n.y);
        col = base * (0.18 + 0.82 * diff1) * (0.55 + 0.45 * ao)
            + vec3(0.15, 0.45, 0.35) * diff2 * 0.35
            + vec3(1.0) * spec * 0.7;
    }}
    gl_FragColor = vec4(clamp(col, 0.0, 1.0), 1.0);
}}
"""
    return src.encode("ascii")


def detect_render_node():
    """Return path to primary DRM render node (e.g. /dev/dri/renderD128) or None."""
    preferred = "/dev/dri/renderD128"
    if os.path.exists(preferred):
        return preferred
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else None


class _EglSession:
    """Thin ctypes wrapper for surfaceless GBM + EGL + GLES2 offscreen rendering."""

    def __init__(self, render_node):
        self.render_node = render_node
        self.fd = None
        self.gbm = None
        self.dpy = None
        self.ctx = None
        self.libgbm = ctypes.CDLL("libgbm.so.1")
        self.libegl = ctypes.CDLL("libEGL.so.1")
        self.libgl = ctypes.CDLL("libGLESv2.so.2")
        self._bind_prototypes()

    def _bind_prototypes(self):
        g = self.libgbm
        g.gbm_create_device.argtypes = [ctypes.c_int]
        g.gbm_create_device.restype = ctypes.c_void_p
        g.gbm_device_destroy.argtypes = [ctypes.c_void_p]

        e = self.libegl
        e.eglGetDisplay.argtypes = [ctypes.c_void_p]
        e.eglGetDisplay.restype = ctypes.c_void_p
        e.eglInitialize.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        e.eglInitialize.restype = ctypes.c_uint
        e.eglBindAPI.argtypes = [ctypes.c_uint]
        e.eglBindAPI.restype = ctypes.c_uint
        e.eglChooseConfig.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        e.eglChooseConfig.restype = ctypes.c_uint
        e.eglCreateContext.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        e.eglCreateContext.restype = ctypes.c_void_p
        e.eglMakeCurrent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        e.eglMakeCurrent.restype = ctypes.c_uint
        e.eglDestroyContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        e.eglTerminate.argtypes = [ctypes.c_void_p]

        gl = self.libgl
        gl.glGetString.argtypes = [ctypes.c_uint]
        gl.glGetString.restype = ctypes.c_char_p
        gl.glCreateShader.argtypes = [ctypes.c_uint]
        gl.glCreateShader.restype = ctypes.c_uint
        gl.glShaderSource.argtypes = [
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_int),
        ]
        gl.glCompileShader.argtypes = [ctypes.c_uint]
        gl.glGetShaderiv.argtypes = [
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_int),
        ]
        gl.glGetShaderInfoLog.argtypes = [
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
        ]
        gl.glCreateProgram.restype = ctypes.c_uint
        gl.glAttachShader.argtypes = [ctypes.c_uint, ctypes.c_uint]
        gl.glLinkProgram.argtypes = [ctypes.c_uint]
        gl.glGetProgramiv.argtypes = [
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_int),
        ]
        gl.glGetProgramInfoLog.argtypes = [
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
        ]
        gl.glDeleteShader.argtypes = [ctypes.c_uint]
        gl.glDeleteProgram.argtypes = [ctypes.c_uint]
        gl.glUseProgram.argtypes = [ctypes.c_uint]
        gl.glGetUniformLocation.argtypes = [ctypes.c_uint, ctypes.c_char_p]
        gl.glGetUniformLocation.restype = ctypes.c_int
        gl.glUniform1f.argtypes = [ctypes.c_int, ctypes.c_float]
        gl.glGetAttribLocation.argtypes = [ctypes.c_uint, ctypes.c_char_p]
        gl.glGetAttribLocation.restype = ctypes.c_int
        gl.glEnableVertexAttribArray.argtypes = [ctypes.c_uint]
        gl.glVertexAttribPointer.argtypes = [
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_ubyte,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        gl.glGenFramebuffers.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        gl.glBindFramebuffer.argtypes = [ctypes.c_uint, ctypes.c_uint]
        gl.glDeleteFramebuffers.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        gl.glGenRenderbuffers.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        gl.glBindRenderbuffer.argtypes = [ctypes.c_uint, ctypes.c_uint]
        gl.glDeleteRenderbuffers.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        gl.glRenderbufferStorage.argtypes = [
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
        ]
        gl.glFramebufferRenderbuffer.argtypes = [
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        ]
        gl.glCheckFramebufferStatus.argtypes = [ctypes.c_uint]
        gl.glCheckFramebufferStatus.restype = ctypes.c_uint
        gl.glViewport.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        gl.glDrawArrays.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_int]
        gl.glFinish.argtypes = []
        gl.glReadPixels.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_void_p,
        ]
        gl.glGetError.restype = ctypes.c_uint

    def open(self):
        self.fd = os.open(self.render_node, os.O_RDWR)
        self.gbm = self.libgbm.gbm_create_device(self.fd)
        if not self.gbm:
            raise RuntimeError(f"gbm_create_device failed on {self.render_node}")
        self.dpy = self.libegl.eglGetDisplay(self.gbm)
        if not self.dpy:
            raise RuntimeError("eglGetDisplay returned NULL")
        maj, minv = ctypes.c_int(), ctypes.c_int()
        if not self.libegl.eglInitialize(self.dpy, ctypes.byref(maj), ctypes.byref(minv)):
            raise RuntimeError("eglInitialize failed")
        if not self.libegl.eglBindAPI(_EGL_OPENGL_ES_API):
            raise RuntimeError("eglBindAPI(GLES) failed")

        ctx_attrs = (ctypes.c_int * 3)(_EGL_CONTEXT_CLIENT_VERSION, 2, _EGL_NONE)
        # Try EGL_KHR_no_config_context first (verified working on Panfrost)
        self.ctx = self.libegl.eglCreateContext(self.dpy, None, None, ctx_attrs)
        if not self.ctx:
            cfg_attrs = (ctypes.c_int * 11)(
                _EGL_SURFACE_TYPE, _EGL_PBUFFER_BIT,
                _EGL_RENDERABLE_TYPE, _EGL_OPENGL_ES2_BIT,
                _EGL_RED_SIZE, 8,
                _EGL_GREEN_SIZE, 8,
                _EGL_BLUE_SIZE, 8,
                _EGL_NONE,
            )
            cfg = ctypes.c_void_p()
            num = ctypes.c_int()
            self.libegl.eglChooseConfig(self.dpy, cfg_attrs, ctypes.byref(cfg), 1, ctypes.byref(num))
            if num.value < 1 or not cfg:
                raise RuntimeError("eglCreateContext(no-config) and eglChooseConfig both failed")
            self.ctx = self.libegl.eglCreateContext(self.dpy, cfg, None, ctx_attrs)
        if not self.ctx:
            raise RuntimeError("eglCreateContext returned NULL")
        if not self.libegl.eglMakeCurrent(self.dpy, None, None, self.ctx):
            raise RuntimeError("eglMakeCurrent(surfaceless) failed")

        vendor = (self.libgl.glGetString(_GL_VENDOR) or b"?").decode(errors="replace")
        renderer = (self.libgl.glGetString(_GL_RENDERER) or b"?").decode(errors="replace")
        version = (self.libgl.glGetString(_GL_VERSION) or b"?").decode(errors="replace")
        return {"vendor": vendor, "renderer": renderer, "version": version}

    def compile_program(self, vs_src, fs_src):
        gl = self.libgl

        def _compile(stype, src):
            sh = gl.glCreateShader(stype)
            cp = ctypes.c_char_p(src)
            gl.glShaderSource(sh, 1, ctypes.byref(cp), None)
            gl.glCompileShader(sh)
            ok = ctypes.c_int()
            gl.glGetShaderiv(sh, _GL_COMPILE_STATUS, ctypes.byref(ok))
            if ok.value != 1:
                log_buf = ctypes.create_string_buffer(1024)
                gl.glGetShaderInfoLog(sh, 1024, None, log_buf)
                gl.glDeleteShader(sh)
                raise RuntimeError(f"Shader compile error: {log_buf.value.decode(errors='replace')}")
            return sh

        vs = _compile(_GL_VERTEX_SHADER, vs_src)
        fs = _compile(_GL_FRAGMENT_SHADER, fs_src)
        prog = gl.glCreateProgram()
        gl.glAttachShader(prog, vs)
        gl.glAttachShader(prog, fs)
        gl.glLinkProgram(prog)
        gl.glDeleteShader(vs)
        gl.glDeleteShader(fs)
        ok = ctypes.c_int()
        gl.glGetProgramiv(prog, _GL_LINK_STATUS, ctypes.byref(ok))
        if ok.value != 1:
            log_buf = ctypes.create_string_buffer(1024)
            gl.glGetProgramInfoLog(prog, 1024, None, log_buf)
            gl.glDeleteProgram(prog)
            raise RuntimeError(f"Program link error: {log_buf.value.decode(errors='replace')}")
        return prog

    def create_fbo(self, width, height):
        gl = self.libgl
        fbo, rbo = ctypes.c_uint(), ctypes.c_uint()
        gl.glGenFramebuffers(1, ctypes.byref(fbo))
        gl.glBindFramebuffer(_GL_FRAMEBUFFER, fbo.value)
        gl.glGenRenderbuffers(1, ctypes.byref(rbo))
        gl.glBindRenderbuffer(_GL_RENDERBUFFER, rbo.value)
        gl.glRenderbufferStorage(_GL_RENDERBUFFER, _GL_RGBA8, width, height)
        gl.glFramebufferRenderbuffer(_GL_FRAMEBUFFER, _GL_COLOR_ATTACHMENT0, _GL_RENDERBUFFER, rbo.value)
        status = gl.glCheckFramebufferStatus(_GL_FRAMEBUFFER)
        if status != _GL_FRAMEBUFFER_COMPLETE:
            raise RuntimeError(f"Incomplete FBO status: 0x{status:x}")
        return fbo, rbo

    def close(self):
        try:
            if self.dpy:
                self.libegl.eglMakeCurrent(self.dpy, None, None, None)
            if self.dpy and self.ctx:
                self.libegl.eglDestroyContext(self.dpy, self.ctx)
            if self.dpy:
                self.libegl.eglTerminate(self.dpy)
        except Exception:
            pass
        try:
            if self.gbm:
                self.libgbm.gbm_device_destroy(self.gbm)
        except Exception:
            pass
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None
        self.gbm = None
        self.dpy = None
        self.ctx = None


class GpuStressRunner:
    """Runs continuous 3D raymarching on Mali-G52 with deterministic SHA-256 checks."""

    def __init__(
        self,
        preset="heavy",
        thermal_cutoff_c=85.0,
        duration_s=0,
        verify_every=20,
        enable_preview=False,
        on_stats=None,
        on_log=None,
        on_preview_frame=None,
        on_done=None,
    ):
        if preset not in GPU_STRESS_PRESETS:
            raise ValueError(f"Unknown GPU stress preset '{preset}'. Choices: {list(GPU_STRESS_PRESETS)}")
        self.preset_name = preset
        self.preset = GPU_STRESS_PRESETS[preset]
        self.thermal_cutoff_c = float(thermal_cutoff_c) if thermal_cutoff_c else None
        self.duration_s = float(duration_s or 0)
        self.verify_every = max(1, int(verify_every))
        self.enable_preview = bool(enable_preview and on_preview_frame is not None)
        self.on_stats = on_stats
        self.on_log = on_log
        self.on_preview_frame = on_preview_frame
        self.on_done = on_done

        self._stop_evt = threading.Event()
        self._thread = None
        self.running = False
        self.stats = {
            "state": "IDLE",
            "preset": preset,
            "renderer": "-",
            "version": "-",
            "fps": 0.0,
            "frames": 0,
            "verified_passes": 0,
            "errors": 0,
            "elapsed_s": 0.0,
            "gpu_mhz": None,
            "cpu_temp_c": None,
            "stop_reason": None,
            "golden_sha256": None,
        }

    def _emit_log(self, msg):
        if self.on_log:
            self.on_log(msg)

    def _emit_stats(self):
        if self.on_stats:
            self.on_stats(dict(self.stats))

    def start(self):
        if self.running:
            return
        self._stop_evt.clear()
        self.running = True
        self.stats.update(
            {
                "state": "STARTING",
                "frames": 0,
                "verified_passes": 0,
                "errors": 0,
                "fps": 0.0,
                "elapsed_s": 0.0,
                "stop_reason": None,
                "golden_sha256": None,
            }
        )
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def stop(self, reason="Stopped by user"):
        if not self.stats.get("stop_reason"):
            self.stats["stop_reason"] = reason
        self._stop_evt.set()

    def wait(self, timeout=None):
        if self._thread:
            self._thread.join(timeout=timeout)

    def _run_loop(self):
        node = detect_render_node()
        if not node:
            self.stats["state"] = "ERROR"
            self.stats["stop_reason"] = "No /dev/dri/renderD* device found."
            self._emit_log("ERROR: No /dev/dri/renderD* device found.")
            self.running = False
            self._emit_stats()
            if self.on_done:
                self.on_done(dict(self.stats))
            return

        w = self.preset["width"]
        h = self.preset["height"]
        steps = self.preset["steps"]
        use_fbm = self.preset_name in ("heavy", "extreme")
        sess = _EglSession(node)
        main_fbo = main_rbo = prev_fbo = prev_rbo = None
        prog_main = prog_prev = 0
        quad = (ctypes.c_float * 8)(-1.0, -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, 1.0)
        reason = "Completed"

        try:
            info = sess.open()
            gl = sess.libgl
            self.stats["renderer"] = info["renderer"]
            self.stats["version"] = info["version"]
            self.stats["state"] = "RUNNING"
            self._emit_log(
                f"GPU initialized on {node}: {info['renderer']} ({info['version']})"
            )
            self._emit_log(
                f"Preset: {self.preset['label']} | artifact check every {self.verify_every} frames"
            )

            fs_src = _build_fragment_src(steps, use_fbm=use_fbm)
            prog_main = sess.compile_program(_VERTEX_SRC, fs_src)
            main_fbo, main_rbo = sess.create_fbo(w, h)
            loc_pos = gl.glGetAttribLocation(prog_main, b"a_pos")
            loc_t = gl.glGetUniformLocation(prog_main, b"u_time")

            if self.enable_preview:
                prog_prev = sess.compile_program(_PREVIEW_VERTEX_SRC, _build_fragment_src(28, use_fbm=False))
                prev_fbo, prev_rbo = sess.create_fbo(PREVIEW_WIDTH, PREVIEW_HEIGHT)
                ploc_pos = gl.glGetAttribLocation(prog_prev, b"a_pos")
                ploc_t = gl.glGetUniformLocation(prog_prev, b"u_time")
                prev_buf = (ctypes.c_ubyte * (PREVIEW_WIDTH * PREVIEW_HEIGHT * 4))()

            px_buf = (ctypes.c_ubyte * (w * h * 4))()

            def _render_check_hash(t_val):
                gl.glBindFramebuffer(_GL_FRAMEBUFFER, main_fbo.value)
                gl.glViewport(0, 0, w, h)
                gl.glUseProgram(prog_main)
                gl.glEnableVertexAttribArray(loc_pos)
                gl.glVertexAttribPointer(loc_pos, 2, _GL_FLOAT, 0, 0, quad)
                gl.glUniform1f(loc_t, t_val)
                gl.glDrawArrays(_GL_TRIANGLE_STRIP, 0, 4)
                gl.glFinish()
                gl.glReadPixels(0, 0, w, h, _GL_RGBA, _GL_UNSIGNED_BYTE, px_buf)
                return hashlib.sha256(bytes(px_buf)).hexdigest()

            golden = _render_check_hash(1.25)
            err0 = gl.glGetError()
            if err0 != 0:
                self.stats["errors"] += 1
                self._emit_log(f"ERROR: Initial glGetError=0x{err0:x}")
            self.stats["golden_sha256"] = golden[:16]
            self._emit_log(f"Baseline golden frame SHA-256: {golden[:16]}...")
            self._emit_stats()

            start_t = time.monotonic()
            last_stat_t = start_t
            last_stat_frames = 0
            last_preview_t = 0.0
            last_therm_t = 0.0
            frames = 0
            u_time = 0.0

            while not self._stop_evt.is_set():
                now = time.monotonic()
                elapsed = now - start_t
                if self.duration_s > 0 and elapsed >= self.duration_s:
                    reason = f"Duration reached ({int(self.duration_s)}s)"
                    break

                # Thermal cutoff check ~1 Hz
                if (now - last_therm_t) >= 1.0:
                    last_therm_t = now
                    temps = hw.get_thermal_zones()
                    cpu_t = temps["cpu"]
                    self.stats["cpu_temp_c"] = cpu_t
                    if self.thermal_cutoff_c and cpu_t is not None and cpu_t >= self.thermal_cutoff_c:
                        reason = f"Thermal cutoff reached ({cpu_t:.1f} C >= {self.thermal_cutoff_c:.0f} C)"
                        self._emit_log(f"THERMAL CUTOFF: {reason}")
                        break

                f_t0 = time.monotonic()
                gl.glBindFramebuffer(_GL_FRAMEBUFFER, main_fbo.value)
                gl.glViewport(0, 0, w, h)
                gl.glUseProgram(prog_main)
                gl.glEnableVertexAttribArray(loc_pos)
                gl.glVertexAttribPointer(loc_pos, 2, _GL_FLOAT, 0, 0, quad)
                gl.glUniform1f(loc_t, u_time)
                gl.glDrawArrays(_GL_TRIANGLE_STRIP, 0, 4)
                gl.glFinish()
                f_dt = time.monotonic() - f_t0
                frames += 1
                u_time += 0.06

                if f_dt > 5.0:
                    self.stats["errors"] += 1
                    self._emit_log(f"ERROR: GPU stall/reset suspected (frame took {f_dt:.2f}s)")

                gl_err = gl.glGetError()
                if gl_err != 0:
                    self.stats["errors"] += 1
                    self._emit_log(f"ERROR: glGetError=0x{gl_err:x} on frame {frames}")

                # Periodic deterministic artifact verification
                if (frames % self.verify_every) == 0:
                    h_now = _render_check_hash(1.25)
                    if h_now == golden:
                        self.stats["verified_passes"] += 1
                    else:
                        self.stats["errors"] += 1
                        self._emit_log(
                            f"ARTIFACT ERROR on frame {frames}! SHA mismatch: "
                            f"got={h_now[:16]} expected={golden[:16]}"
                        )

                # Optional live 256x256 GUI preview (~9 FPS)
                if self.enable_preview and (now - last_preview_t) >= 0.11:
                    last_preview_t = now
                    gl.glBindFramebuffer(_GL_FRAMEBUFFER, prev_fbo.value)
                    gl.glViewport(0, 0, PREVIEW_WIDTH, PREVIEW_HEIGHT)
                    gl.glUseProgram(prog_prev)
                    gl.glEnableVertexAttribArray(ploc_pos)
                    gl.glVertexAttribPointer(ploc_pos, 2, _GL_FLOAT, 0, 0, quad)
                    gl.glUniform1f(ploc_t, u_time)
                    gl.glDrawArrays(_GL_TRIANGLE_STRIP, 0, 4)
                    gl.glFinish()
                    gl.glReadPixels(
                        0, 0, PREVIEW_WIDTH, PREVIEW_HEIGHT, _GL_RGBA, _GL_UNSIGNED_BYTE, prev_buf
                    )
                    self.on_preview_frame(bytes(prev_buf), PREVIEW_WIDTH, PREVIEW_HEIGHT)

                # Emit live stats ~2 Hz
                now2 = time.monotonic()
                if (now2 - last_stat_t) >= 0.5:
                    dt_stat = now2 - last_stat_t
                    fps = (frames - last_stat_frames) / dt_stat if dt_stat > 0 else 0.0
                    last_stat_t = now2
                    last_stat_frames = frames
                    gpu = hw.get_gpu_info()
                    self.stats["fps"] = fps
                    self.stats["frames"] = frames
                    self.stats["elapsed_s"] = now2 - start_t
                    self.stats["gpu_mhz"] = gpu["cur_mhz"] if gpu else None
                    self._emit_stats()

            if self.stats.get("stop_reason"):
                reason = self.stats["stop_reason"]
            self.stats["frames"] = frames
            self.stats["elapsed_s"] = time.monotonic() - start_t
            self.stats["state"] = "ERROR" if self.stats["errors"] > 0 else "STOPPED"
            self.stats["stop_reason"] = reason
            self._emit_log(
                f"GPU test finished ({reason}): frames={frames}, "
                f"verified={self.stats['verified_passes']}, errors={self.stats['errors']}"
            )
        except Exception as exc:
            self.stats["state"] = "ERROR"
            self.stats["errors"] += 1
            self.stats["stop_reason"] = str(exc)
            self._emit_log(f"ERROR: GPU stress failed: {exc}")
        finally:
            try:
                gl = sess.libgl
                if prog_main:
                    gl.glDeleteProgram(prog_main)
                if prog_prev:
                    gl.glDeleteProgram(prog_prev)
                for fb in (main_fbo, prev_fbo):
                    if fb is not None:
                        gl.glDeleteFramebuffers(1, ctypes.byref(fb))
                for rb in (main_rbo, prev_rbo):
                    if rb is not None:
                        gl.glDeleteRenderbuffers(1, ctypes.byref(rb))
            except Exception:
                pass
            sess.close()
            self.running = False
            self._emit_stats()
            if self.on_done:
                self.on_done(dict(self.stats))


def selftest_gpu_stress():
    """Run a quick 5-frame 256x256 headless determinism check on /dev/dri/renderD*."""
    node = detect_render_node()
    if not node:
        return False, "No /dev/dri/renderD* device found"
    sess = _EglSession(node)
    prog = 0
    fbo = rbo = None
    try:
        info = sess.open()
        gl = sess.libgl
        prog = sess.compile_program(_VERTEX_SRC, _build_fragment_src(24, use_fbm=False))
        fbo, rbo = sess.create_fbo(256, 256)
        loc_pos = gl.glGetAttribLocation(prog, b"a_pos")
        loc_t = gl.glGetUniformLocation(prog, b"u_time")
        quad = (ctypes.c_float * 8)(-1.0, -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, 1.0)
        px = (ctypes.c_ubyte * (256 * 256 * 4))()
        gl.glBindFramebuffer(_GL_FRAMEBUFFER, fbo.value)
        gl.glViewport(0, 0, 256, 256)
        gl.glUseProgram(prog)
        gl.glEnableVertexAttribArray(loc_pos)
        gl.glVertexAttribPointer(loc_pos, 2, _GL_FLOAT, 0, 0, quad)

        hashes = []
        t0 = time.monotonic()
        for i in range(5):
            gl.glUniform1f(loc_t, 1.25 if i in (0, 4) else i * 0.3)
            gl.glDrawArrays(_GL_TRIANGLE_STRIP, 0, 4)
            gl.glFinish()
            if i in (0, 4):
                gl.glReadPixels(0, 0, 256, 256, _GL_RGBA, _GL_UNSIGNED_BYTE, px)
                hashes.append(hashlib.sha256(bytes(px)).hexdigest()[:16])
        dt = time.monotonic() - t0
        err = gl.glGetError()
        if err != 0:
            return False, f"glGetError=0x{err:x}"
        if hashes[0] != hashes[1]:
            return False, f"Non-deterministic hash: {hashes[0]} vs {hashes[1]}"
        return True, f"{info['renderer']} | 5f in {dt:.3f}s | sha256={hashes[0]} | glErr=0"
    except Exception as exc:
        return False, str(exc)
    finally:
        try:
            gl = sess.libgl
            if prog:
                gl.glDeleteProgram(prog)
            if fbo is not None:
                gl.glDeleteFramebuffers(1, ctypes.byref(fbo))
            if rbo is not None:
                gl.glDeleteRenderbuffers(1, ctypes.byref(rbo))
        except Exception:
            pass
        sess.close()
