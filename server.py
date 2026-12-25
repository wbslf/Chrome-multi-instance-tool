# -*- coding: utf-8 -*-
"""
Chrome 多开隔离控制台 —— 本地服务端

原理：每个窗口一个独立的 --user-data-dir（再叠加 --incognito），
Cookie / localStorage / IndexedDB / 缓存 / 登录态在窗口之间完全隔离。

两种会话模式：
- 全新无痕：调用 @lvntd/alterego 的 `ego swarm`，每批启动分配独立临时根目录（每批互不干扰，可随时再点追加）。
- 保留登录态：本服务直接启动浏览器，固定目录 %LOCALAPPDATA%\\ChromeIsolator\\persist\\session-N，
  仍有可见窗口的槽位会跳过（所以窗口开着时也能继续追加新窗口），
  窗口已关（含后台进程残留）的槽位则复用（回到原账号，不丢登录态）。

只监听 127.0.0.1，只用 Python 标准库，无需安装任何依赖。
"""
from __future__ import annotations

import ctypes
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

APP_DIR = Path(__file__).resolve().parent
PANEL_FILE = APP_DIR / "panel.html"
LOG_FILE = APP_DIR / "server.log"

HOST = "127.0.0.1"
BASE_PORT = 8790
PORT_TRIES = 20
IDLE_TIMEOUT = 3600  # 秒，无人访问自动退出

BROWSER_NAMES = ["chrome", "edge", "brave", "vivaldi"]
BROWSER_LABELS = {"chrome": "Google Chrome", "edge": "Microsoft Edge", "brave": "Brave", "vivaldi": "Vivaldi"}

# 全新无痕模式下，每批启动使用独立的临时根目录（把它作为子进程的 TEMP/TMP），
# 这样 alterego 生成的 session-N 落在各自的批次目录里，连续启动多批也不会互相串会话。
BATCH_ROOT = Path(tempfile.gettempdir()) / "chrome-isolator" / "batches"
# 控制文件（子进程输出落盘目录），避免使用管道
CTL_DIR = Path(tempfile.gettempdir()) / "chrome-isolator" / "ctl"
# 保留登录态模式的固定会话目录（放在 LOCALAPPDATA，不会被磁盘清理当临时文件删掉）
PERSIST_ROOT = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "ChromeIsolator" / "persist"

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
DETACHED_PROCESS = 0x00000008 if os.name == "nt" else 0
CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0

_last_activity = time.time()
_log_lock = threading.Lock()
_launch_guard = threading.Lock()
_launch_started_at = 0.0
LAUNCH_STALE = 90  # 秒：超过这么久还没结束的“启动中”状态视为失效，允许重新启动


def _begin_launch():
    """开始一次启动/清理操作；若已有操作在进行返回 False。"""
    global _launch_started_at
    with _launch_guard:
        now = time.time()
        if _launch_started_at and now - _launch_started_at < LAUNCH_STALE:
            return False
        _launch_started_at = now
        return True


def _end_launch():
    global _launch_started_at
    with _launch_guard:
        _launch_started_at = 0.0


# --------------------------------------------------------------------------- 日志
def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        with _log_lock:
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        pass


def touch() -> None:
    global _last_activity
    _last_activity = time.time()


# --------------------------------------------------------------------------- 运行外部命令
# 这些环境变量会干扰 node 子进程（例如宿主/沙箱注入的 preload 脚本），统一剔除
_ENV_STRIP = ("NODE_OPTIONS", "NODE_PATH")


def clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k not in _ENV_STRIP}
    if extra:
        env.update(extra)
    return env


def _run(cmd, timeout=30, env=None):
    """运行外部命令并等待其退出。

    不用 PIPE 捕获输出：浏览器子进程会继承 stdout/stderr 的管道句柄，
    父进程永远等不到 EOF，导致调用永久卡死（锁无法释放）。
    这里改用临时文件接收输出 + 进程句柄等待，彻底规避。
    """
    out_path = err_path = None
    try:
        CTL_DIR.mkdir(parents=True, exist_ok=True)
        tok = uuid.uuid4().hex[:8]
        out_path = CTL_DIR / f"out-{tok}.txt"
        err_path = CTL_DIR / f"err-{tok}.txt"
        with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
            p = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=fo,
                stderr=fe,
                env=env if env is not None else clean_env(),
                creationflags=CREATE_NO_WINDOW,
            )
        timed_out = False
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            rc = -9
        out = out_path.read_text(encoding="utf-8", errors="replace")
        err = err_path.read_text(encoding="utf-8", errors="replace")
        if timed_out:
            err = (err + f"\n[超时] 进程超过 {timeout}s 未退出，已结束").strip()
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
    except Exception as exc:  # noqa: BLE001
        log(f"_run failed: {cmd} -> {exc!r}")
        return SimpleNamespace(returncode=-1, stdout="", stderr=str(exc))
    finally:
        for f in (out_path, err_path):
            if f:
                try:
                    os.unlink(f)
                except OSError:
                    pass  # 仍被浏览器子进程占着，留待清理


# --------------------------------------------------------------------------- 定位 node / alterego
_node_cache = None
_cli_cache = None
# 探测 node 时已经跑过一遍 `node -v`，把版本号缓存下来，供 /api/info 直接使用；
# 否则会出现「ego 已就绪但显示未找到 Node」这种自相矛盾的状态。
_node_ver_cache = None


def _node_candidates():
    seen, out = set(), []

    def add(p):
        if p:
            key = os.path.normcase(os.path.abspath(p))
            if key not in seen and os.path.isfile(p):
                seen.add(key)
                out.append(p)

    add(shutil.which("node"))
    home = os.path.expanduser("~")
    # PATH 里的 node 可能是旧版（alterego 需要 Node >= 20），这里再找找常见安装位置
    for p in sorted(
        glob.glob(os.path.join(home, ".workbuddy", "binaries", "node", "versions", "*", "node.exe")),
        reverse=True,
    ):
        add(p)
    for p in (
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
        r"C:\Program Files\Volta\node.exe",
        os.path.join(home, "scoop", "apps", "nodejs", "current", "node.exe"),
        os.path.join(home, "scoop", "apps", "nodejs-lts", "current", "node.exe"),
        os.path.join(os.environ.get("NVM_SYMLINK", ""), "node.exe"),
    ):
        add(p)
    # nvm-windows / nvm 常见目录
    for pat in (
        r"C:\nvm\*\node.exe",
        os.path.join(home, "AppData", "Roaming", "nvm", "*", "node.exe"),
        os.path.join(home, ".nvm", "versions", "node", "*", "bin", "node.exe"),
    ):
        for p in sorted(glob.glob(pat), reverse=True):
            add(p)
    return out


def find_node():
    """返回 Node >= 20 的可执行文件路径；找不到则退回第一个可用 node。"""
    global _node_cache, _node_ver_cache
    if _node_cache:
        return _node_cache
    fallback = None
    for cand in _node_candidates():
        r = _run([cand, "-v"], timeout=10)
        ver = (r.stdout or "").strip()
        if r.returncode == 0:
            if fallback is None:
                fallback = cand
                _node_ver_cache = ver
            m = re.match(r"v?(\d+)", ver)
            if m and int(m.group(1)) >= 20:
                _node_cache = cand
                _node_ver_cache = ver
                return cand
    _node_cache = fallback or shutil.which("node") or ""
    return _node_cache


def node_version():
    global _node_ver_cache
    node = find_node()
    if not node:
        return ""
    if _node_ver_cache:
        return _node_ver_cache
    r = _run([node, "-v"], timeout=10)
    _node_ver_cache = (r.stdout or "").strip()
    return _node_ver_cache


def find_alterego_cli():
    global _cli_cache
    if _cli_cache is not None:
        return _cli_cache
    cands = []
    env = os.environ.get("ALTEREGO_CLI")
    if env:
        cands.append(env)
    tail = os.path.join("node_modules", "@lvntd", "alterego", "dist", "cli.js")
    cands += [
        # npm 默认全局前缀（Windows）
        os.path.join(os.environ.get("APPDATA", ""), "npm", tail),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "npm", tail),
        # 系统级前缀
        os.path.join(r"C:\Program Files\nodejs", tail),
    ]
    # 自定义 npm prefix（.npmrc 里 prefix=... 指定的目录，如 D:\nodejs\node_global）
    for drv in "CDEFGHIJ":
        for pat in (f"{drv}:\\*\\node_global", f"{drv}:\\node_global", f"{drv}:\\*\\npm-global", f"{drv}:\\npm-global"):
            for root in glob.glob(pat):
                cands.append(os.path.join(root, tail))
    node = find_node()
    if node:
        cands.append(os.path.join(os.path.dirname(node), tail))
        # node 自带目录的上一级全局 node_modules
        cands.append(os.path.join(os.path.dirname(os.path.dirname(node)), tail))
    # 若 ego / alterego 命令本身在 PATH 上，从其 shim 的所在目录找
    for name in ("ego", "alterego"):
        hit = shutil.which(name)
        if hit:
            cands.append(os.path.join(os.path.dirname(hit), tail))
            cands.append(os.path.join(os.path.dirname(hit), "node_modules", "@lvntd", "alterego", "dist", "cli.js"))
    for c in cands:
        if c and os.path.isfile(c):
            _cli_cache = c
            return c
    _cli_cache = ""
    return _cli_cache


def ego_prefix():
    """返回执行 ego 所需的前缀命令（[node, cli.js]），找不到则返回 None。"""
    node = find_node()
    cli = find_alterego_cli()
    if not node or not cli:
        return None
    return [node, cli]


# --------------------------------------------------------------------------- 环境信息
def installed_browsers():
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    lad = os.environ.get("LOCALAPPDATA", os.path.join(os.path.expanduser("~"), "AppData", "Local"))

    def exe(*parts):
        dirs = [pf, pf86, lad]
        return [os.path.join(d, *parts) for d in dirs]

    paths = {
        "chrome": exe("Google", "Chrome", "Application", "chrome.exe"),
        "edge": exe("Microsoft", "Edge", "Application", "msedge.exe"),
        "brave": exe("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        "vivaldi": exe("Vivaldi", "Application", "vivaldi.exe"),
    }
    found = {}
    for name, cands in paths.items():
        hit = next((c for c in cands if os.path.isfile(c)), "")
        found[name] = {"installed": bool(hit), "path": hit, "label": BROWSER_LABELS[name]}
    return found


def session_root():
    """alterego 的默认会话根目录（旧版保留登录态模式用它，清理时一并清掉）。"""
    return Path(tempfile.gettempdir()) / "alterego"


def persist_session_dir(index):
    return PERSIST_ROOT / f"session-{index}"


def _dir_size(path):
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def session_stats():
    """统计各会话目录（全新无痕批次 + 保留登录态）的数量与体积。"""
    sessions, persist_n, total = 0, 0, 0
    roots = []
    if session_root().is_dir():
        roots.append(session_root())
    if BATCH_ROOT.is_dir():
        try:
            for batch in BATCH_ROOT.iterdir():
                inner = batch / "alterego"
                if inner.is_dir():
                    roots.append(inner)
        except OSError:
            pass
    if PERSIST_ROOT.is_dir():
        roots.append(PERSIST_ROOT)
    for root in roots:
        try:
            for entry in root.iterdir():
                if entry.is_dir() and entry.name.startswith("session-"):
                    sessions += 1
                    if root == PERSIST_ROOT:
                        persist_n += 1
                    total += _dir_size(entry)
        except OSError:
            pass
    return {
        "root": str(PERSIST_ROOT),
        "exists": sessions > 0,
        "sessions": sessions,
        "persistSessions": persist_n,
        "sizeMB": round(total / 1048576, 2),
    }


def new_batch_dir():
    """为一批全新无痕窗口分配独立的临时根目录。"""
    BATCH_ROOT.mkdir(parents=True, exist_ok=True)
    name = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    d = BATCH_ROOT / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _norm_dir(p):
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")


def _ps_exe():
    """PowerShell 可执行文件路径：优先 PATH，其次系统绝对路径（防止被裁剪过的 PATH 找不到）。"""
    exe = shutil.which("powershell")
    if exe:
        return exe
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    p = os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(p):
        return p
    return "powershell"


# ---- 进程信息读取：直接用 Win32 API（ctypes），不依赖外部命令 ----
# 之前靠 PowerShell 查询进程命令行，一旦子进程创建被系统拒绝（错误码 5），
# 检测就会失败并退化成“从 session-0 开始分配”，导致新窗口挤进已有会话。
# 这里改为纯 API 读取：EnumProcesses + NtQueryInformationProcess(ProcessCommandLineInformation)
class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", ctypes.c_void_p),
    ]


def _win32_pids():
    """枚举所有进程 PID；失败返回 None。"""
    try:
        arr = (ctypes.c_uint32 * 4096)()
        needed = ctypes.c_uint32(0)
        if not ctypes.windll.psapi.EnumProcesses(
            arr, ctypes.sizeof(arr), ctypes.byref(needed)
        ):
            return None
        n = needed.value // ctypes.sizeof(ctypes.c_uint32)
        return list(arr[:n])
    except Exception:  # noqa: BLE001
        return None


def _win32_cmdline(pid):
    """读取指定进程的命令行；读不到返回 ""。"""
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_string_buffer(8192)
            ret = ctypes.c_ulong(0)
            ntdll = ctypes.windll.ntdll
            ntdll.NtQueryInformationProcess.restype = ctypes.c_long
            # 60 = ProcessCommandLineInformation（Win 8.1+）
            status = ntdll.NtQueryInformationProcess(
                ctypes.c_void_p(h), ctypes.c_ulong(60), buf,
                ctypes.c_ulong(ctypes.sizeof(buf)), ctypes.byref(ret),
            )
            if status != 0:
                return ""
            us = _UNICODE_STRING.from_buffer(buf)
            if not us.Buffer or not us.Length:
                return ""
            return ctypes.wstring_at(us.Buffer, us.Length // 2)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return ""


def _visible_window_pids():
    """当前有可见顶层窗口的进程 PID 集合；失败返回 None。"""
    try:
        user32 = ctypes.windll.user32
        pids = set()
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _lparam):
            if user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                pid = ctypes.c_uint32(0)
                user32.GetWindowThreadProcessId(
                    ctypes.c_void_p(hwnd), ctypes.byref(pid)
                )
                if pid.value:
                    pids.add(int(pid.value))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return pids
    except Exception:  # noqa: BLE001
        return None


def _slot_of_dir(d):
    """把 `...\\persist\\session-N` 归一化路径解析成序号 N；不是 persist 槽位返回 None。"""
    nd = _norm_dir(d)
    root = _norm_dir(PERSIST_ROOT)
    if nd.startswith(root + os.sep):
        name = nd[len(root) + 1:]
        m = re.fullmatch(r"session-(\d+)", name)
        if m:
            return int(m.group(1))
    return None


def _dir_from_cmdline(cl):
    m = re.search(r"--user-data-dir=\"?([^\"\s]+)", cl or "", re.I)
    return m.group(1) if m else ""


def used_user_data_dirs():
    """返回当前仍被占用的 --user-data-dir 集合（归一化路径）。"""
    if os.name != "nt":
        return set()
    pids = _win32_pids()
    if pids:
        dirs = set()
        for pid in pids:
            d = _dir_from_cmdline(_win32_cmdline(pid))
            if d:
                dirs.add(_norm_dir(d))
        return dirs
    # 退回 PowerShell（旧路径，可能被系统限制）
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*--user-data-dir*' } "
        "| ForEach-Object { $_.CommandLine }"
    )
    r = _run([_ps_exe(), "-NoProfile", "-Command", ps], timeout=25)
    used = set()
    if r.returncode == 0:
        for line in (r.stdout or "").splitlines():
            d = _dir_from_cmdline(line)
            if d:
                used.add(_norm_dir(d))
    return used


def persist_open_slots():
    """返回当前仍有「可见窗口」的保留登录态会话序号集合；检测失败返回 None。

    - 有可见窗口的槽位：真正在用 → 新启动要跳过，不能再塞进去（否则新窗口会并进同一个会话）。
    - 只剩后台进程（窗口已关）的槽位：视为空闲，可复用（登录态不丢）。
    """
    if os.name != "nt":
        return None
    pids = _visible_window_pids()
    if pids:
        slots = set()
        readable = 0
        for pid in pids:
            cl = _win32_cmdline(pid)
            if not cl:
                continue
            readable += 1
            d = _dir_from_cmdline(cl)
            if d:
                s = _slot_of_dir(d)
                if s is not None:
                    slots.add(s)
        if readable > 0:
            return slots
        log("persist_open_slots: 无法读取窗口进程命令行，尝试退回 PowerShell")
    else:
        log("persist_open_slots: 无法枚举可见窗口，尝试退回 PowerShell")
    # 退回 PowerShell 查询
    ps = (
        "$w = Get-Process chrome -ErrorAction SilentlyContinue "
        "| Where-Object { $_.MainWindowHandle -ne 0 } | ForEach-Object { $_.Id }; "
        "if ($w) { Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
        "| Where-Object { $w -contains $_.ProcessId } "
        "| ForEach-Object { $_.CommandLine } }"
    )
    r = _run([_ps_exe(), "-NoProfile", "-Command", ps], timeout=25)
    if r.returncode != 0:
        log(f"persist_open_slots failed: rc={r.returncode} err={(r.stderr or '')[:200]!r}")
        return None
    slots = set()
    for line in (r.stdout or "").splitlines():
        d = _dir_from_cmdline(line)
        if d:
            s = _slot_of_dir(d)
            if s is not None:
                slots.add(s)
    return slots


def compute_grid(n, screen_w=1920, screen_h=1080):
    """与 alterego 相同的网格平铺算法：cols=ceil(sqrt(n)), rows=ceil(n/cols)。"""
    cols = math.ceil(math.sqrt(n))
    rows = math.ceil(n / cols)
    cw = screen_w // cols
    ch = screen_h // rows
    rects = []
    for i in range(n):
        col = i % cols
        row = i // cols
        rects.append((col * cw, row * ch, cw, ch))
    return rects


def detect_screen():
    """通过系统 API 取主显示器分辨率（服务端检测，不受浏览器窗口/DPI 缩放影响）。"""
    if os.name != "nt":
        return ""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        w = int(user32.GetSystemMetrics(0))   # SM_CXSCREEN
        h = int(user32.GetSystemMetrics(1))   # SM_CYSCREEN
        if w >= 800 and h >= 600:
            return f"{w}x{h}"
    except Exception:  # noqa: BLE001
        pass
    return ""


def env_info():
    cli = find_alterego_cli()
    node = find_node()
    return {
        "version": "1.0.0",
        # 没有 node 时 alterego 也跑不起来，两项状态保持一致
        "egoOk": bool(cli) and bool(node),
        "egoCli": cli or "",
        "nodePath": node,
        "nodeVersion": node_version(),
        "browsers": installed_browsers(),
        "browserNames": BROWSER_NAMES,
        "session": session_stats(),
        "screen": detect_screen(),
    }


# --------------------------------------------------------------------------- 执行 ego
def run_ego(args, timeout=120, env_extra=None):
    prefix = ego_prefix()
    display = "ego " + subprocess.list2cmdline(args)
    if not prefix:
        return {
            "ok": False,
            "command": display,
            "output": "未找到 alterego。请先在命令行执行：\n  npm install -g @lvntd/alterego --registry=https://registry.npmjs.org/",
            "exitCode": -1,
            "launched": 0,
            "total": 0,
        }
    env = clean_env()
    env["NO_COLOR"] = "1"
    env.pop("CI", None)
    if env_extra:
        env.update(env_extra)
    r = _run(prefix + args, timeout=timeout, env=env)
    log(f"ego rc={r.returncode} stdout={len(r.stdout or '')} stderr={len(r.stderr or '')} err={((r.stderr or '')[:300])!r}")
    # 偶发子进程创建被拒（无输出 + 非 0 退出）：稍等重试一次
    if r.returncode != 0 and not (r.stdout or "").strip() and not (r.stderr or "").strip():
        time.sleep(1.0)
        r = _run(prefix + args, timeout=timeout, env=env)
        log(f"ego retry rc={r.returncode} stdout={len(r.stdout or '')} stderr={len(r.stderr or '')}")
    out = (r.stdout or "")
    if (r.stderr or "").strip():
        out = (out + "\n" + r.stderr).strip()
    out = out.strip()
    exit_code = r.returncode
    launched = total = 0
    m = re.search(r"(\d+)\s*/\s*(\d+)\s+windows launched", out)
    if m:
        launched, total = int(m.group(1)), int(m.group(2))
    ok = exit_code == 0 and (total == 0 or launched == total) and "Error" not in out[:20]
    return {
        "ok": ok,
        "command": display,
        "output": out,
        "exitCode": exit_code,
        "launched": launched,
        "total": total,
    }


def launch_persist(count, url, browser, tile, screen_w, screen_h):
    """保留登录态模式：自己启动浏览器（不走 ego），按空闲槽位分配 session-N。

    仍有可见窗口的槽位视为“在用”并跳过（避免多个窗口挤进同一会话）；
    窗口已关（即使还有后台进程驻留）的槽位视为空闲并复用（登录态保留）。
    """
    found = installed_browsers()
    exe = (found.get(browser) or {}).get("path") or next(
        (b["path"] for b in found.values() if b["installed"]), ""
    )
    if not exe:
        return {"ok": False, "command": "", "output": "没有找到已安装的浏览器（chrome / edge / brave / vivaldi）",
                "exitCode": -1, "launched": 0, "total": 0}

    used = used_user_data_dirs()
    # 槽位分配规则（兼顾“不串会话”和“不丢登录态”）：
    #   - 仍有可见窗口的槽位 = 正在使用 → 跳过，新窗口拿到下一个空闲槽位（session-0、1、2…）。
    #   - 只剩后台进程（窗口已关）或无进程的槽位 = 空闲 → 复用（登录态原样保留）。
    # 这样：关窗重开会回到原账号；窗口开着再点启动会追加到新槽位，不会全挤进 session-0。
    open_slots = persist_open_slots()
    if open_slots is None:
        # 兜底：拿不到“谁开着窗口”时，把「有进程占用」和「已存在的槽位」都当作在用，
        # 宁可新开一个全新槽位，也不能把新窗口塞进别人的会话（session-0）。
        log("persist_open_slots unavailable -> fallback: skip occupied + existing slots")
        open_slots = set()
        for i in range(500):
            if _norm_dir(persist_session_dir(i)) in used or persist_session_dir(i).is_dir():
                open_slots.add(i)
    indices = []
    i = 0
    while len(indices) < count and i < 1000:
        if i not in open_slots:
            indices.append(i)
        i += 1
    log(f"slots: used={len(used)} open={sorted(open_slots)} -> allocate={indices}")
    if len(indices) < count:
        return {"ok": False, "command": "", "output": "可用会话序号不足", "exitCode": -1, "launched": 0, "total": 0}

    rects = compute_grid(count, screen_w, screen_h) if tile else None
    lines, launched = [], 0
    for k, idx in enumerate(indices):
        d = persist_session_dir(idx)
        try:
            d.mkdir(parents=True, exist_ok=True)
            occupied = _norm_dir(d) in used
            args = [exe, f"--user-data-dir={d}", "--no-first-run", "--no-default-browser-check"]
            if rects:
                x, y, w, h = rects[k]
                args += [f"--window-position={x},{y}", f"--window-size={w},{h}"]
            args.append(url)
            p = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=clean_env(),
                close_fds=True,
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            )
            launched += 1
            note = "（该会话窗口已关闭、后台进程驻留，已复用：新窗口沿用原账号）" if occupied else ""
            lines.append(f"[{k}] launched (pid {p.pid}) — {d}{note}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"[{k}] failed — {exc}")
    lines.append("")
    lines.append(f"{launched}/{count} windows launched")
    out = "\n".join(lines)
    # 回显的命令用真实分配到的槽位，别再显示占位符
    shown = indices[0] if indices else 0
    cmd = (f'{os.path.basename(exe)} --user-data-dir="{persist_session_dir(shown)}" '
           f'--no-first-run --no-default-browser-check "{url}"')
    if len(indices) > 1:
        cmd += "   … 共 " + str(len(indices)) + " 个：" + " / ".join(f"session-{i}" for i in indices)
    return {
        "ok": launched == count,
        "command": cmd,
        "output": out,
        "exitCode": 0 if launched == count else 1,
        "launched": launched,
        "total": count,
    }


def do_launch(body):
    try:
        count = int(body.get("count", 0))
    except (TypeError, ValueError):
        count = 0
    if not (1 <= count <= 12):
        return {"ok": False, "command": "", "output": "窗口数量需在 1 ~ 12 之间", "exitCode": -1, "launched": 0, "total": 0}

    url = str(body.get("url", "")).strip()
    if not url:
        return {"ok": False, "command": "", "output": "请填写目标网址", "exitCode": -1, "launched": 0, "total": 0}
    if len(url) > 2048 or any(c in url for c in "\r\n\t"):
        return {"ok": False, "command": "", "output": "网址格式不正确", "exitCode": -1, "launched": 0, "total": 0}

    browser = str(body.get("browser", "chrome")).lower()
    if browser not in BROWSER_NAMES:
        browser = "chrome"

    persist = bool(body.get("persist"))
    tile = bool(body.get("tile", True))
    screen = str(body.get("screen", "")).strip()
    screen_w, screen_h = 1920, 1080
    if screen:
        m = re.fullmatch(r"(\d{2,5})\s*[xX×]\s*(\d{2,5})", screen)
        if not m:
            return {"ok": False, "command": "", "output": "平铺分辨率格式应为 宽x高，例如 2560x1440", "exitCode": -1, "launched": 0, "total": 0}
        screen_w, screen_h = int(m.group(1)), int(m.group(2))
        if screen_w < 400 or screen_h < 300:
            return {"ok": False, "command": "", "output": "平铺分辨率过小（宽 ≥ 400，高 ≥ 300）", "exitCode": -1, "launched": 0, "total": 0}

    if not _begin_launch():
        return {"ok": False, "command": "", "output": "上一次启动还没结束，请稍候…", "exitCode": -1, "launched": 0, "total": 0}
    try:
        if persist:
            log(f"launch persist: count={count} browser={browser} url={url}")
            res = launch_persist(count, url, browser, tile, screen_w, screen_h)
            log(f"persist result: ok={res.get('ok')} launched={res.get('launched')}/{res.get('total')}")
            return res

        # 全新无痕：每批独立临时根目录 → 连续启动多批也互不干扰，可随时追加
        args = ["swarm", str(count), url, "--browser", browser, "--no-interactive"]
        if not tile:
            args.append("--no-tile")
        elif screen:
            args += ["--screen", f"{screen_w}x{screen_h}"]

        batch_dir = new_batch_dir()
        env_extra = {"TEMP": str(batch_dir), "TMP": str(batch_dir)}
        log(f"launch: ego {' '.join(args)} | temp={batch_dir}")
        res = run_ego(args, env_extra=env_extra)
        # 启动失败且没开出任何窗口时，回收空批次目录
        if res.get("launched", 0) == 0:
            shutil.rmtree(batch_dir, ignore_errors=True)
        if not res.get("ok") and not (res.get("output") or "").strip():
            if res.get("exitCode") == 5:
                res["output"] = "浏览器子进程创建被系统拒绝（错误码 5）。\n通常是因为系统资源/进程数接近上限，或启动浏览器被安全软件拦截。\n请关闭一些已打开的窗口后重试；若仍失败，请退出工具后重新双击 start.bat。"
            else:
                res["output"] = f"ego 没有返回任何输出（退出码 {res.get('exitCode')}），请稍后重试或查看 server.log。"
        return res
    finally:
        _end_launch()


def _remove_tree_best_effort(path):
    """尝试删除目录；返回是否删干净。"""
    if not path.exists():
        return True
    shutil.rmtree(path, ignore_errors=True)
    return not path.exists()


def do_clean():
    if not _begin_launch():
        return {"ok": False, "command": "clean", "output": "有启动/清理任务正在进行，请稍候再试", "exitCode": -1, "launched": 0, "total": 0}
    try:
        lines = []
        removed = 0

        # 1) 全新无痕的各批次目录
        if BATCH_ROOT.is_dir():
            for d in list(BATCH_ROOT.iterdir()):
                if d.is_dir() and _remove_tree_best_effort(d):
                    removed += 1
        # 2) 旧版 alterego 的临时目录（%TEMP%\alterego）
        if session_root().is_dir():
            for d in list(session_root().iterdir()):
                if d.is_dir() and _remove_tree_best_effort(d):
                    removed += 1
            try:
                if session_root().is_dir() and not any(session_root().iterdir()):
                    session_root().rmdir()
            except OSError:
                pass
        # 3) 保留登录态的固定目录
        if PERSIST_ROOT.is_dir():
            for d in list(PERSIST_ROOT.iterdir()):
                if d.is_dir() and _remove_tree_best_effort(d):
                    removed += 1
        # 4) 控制文件残留
        if CTL_DIR.is_dir():
            for f in list(CTL_DIR.iterdir()):
                try:
                    os.unlink(f)
                except OSError:
                    pass
            try:
                if not any(CTL_DIR.iterdir()):
                    CTL_DIR.rmdir()
            except OSError:
                pass

        left = session_stats()
        lines.append(f"已清理 {removed} 个会话目录")
        if left["sessions"] > 0:
            lines.append(f"仍有 {left['sessions']} 个会话目录（约 {left['sizeMB']} MB）被占用未能删除——请先关闭由本工具打开的所有窗口（含后台残留进程）后再清理一次。")
            ok = False
        else:
            ok = True

        return {
            "ok": ok,
            "command": "clean（清理临时会话目录）",
            "output": "\n".join(lines),
            "exitCode": 0 if ok else 1,
            "launched": 0,
            "total": 0,
        }
    finally:
        _end_launch()


# --------------------------------------------------------------------------- HTTP 服务
class Handler(BaseHTTPRequestHandler):
    server_version = "ChromeMultiSession/1.0"

    def log_message(self, fmt, *args):  # 静默默认请求日志
        pass

    # ---- helpers
    def _send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self):
        try:
            data = PANEL_FILE.read_bytes()
        except OSError:
            self._send_json({"ok": False, "error": "panel.html missing"}, 500)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---- routes
    def do_GET(self):
        touch()
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._send_html()
        elif path == "/api/info":
            self._send_json(env_info())
        elif path == "/api/ping":
            self._send_json({"ok": True, "ts": time.time()})
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        touch()
        path = urlsplit(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(body, dict):
                body = {}
        except (ValueError, UnicodeDecodeError):
            body = {}

        if path == "/api/launch":
            self._send_json(do_launch(body))
        elif path == "/api/clean":
            self._send_json(do_clean())
        elif path == "/api/shutdown":
            log("shutdown requested by client")
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        else:
            self._send_json({"ok": False, "error": "not found"}, 404)


def watchdog(httpd):
    while True:
        time.sleep(30)
        idle = time.time() - _last_activity
        if idle > IDLE_TIMEOUT:
            log(f"idle for {int(idle)}s, shutting down")
            threading.Thread(target=httpd.shutdown, daemon=True).start()
            return


class _Server(ThreadingHTTPServer):
    # Windows 下 SO_REUSEADDR 会让两个实例同时绑同一端口（请求随机落到旧实例），必须关掉
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def bind_server():
    for port in range(BASE_PORT, BASE_PORT + PORT_TRIES):
        try:
            return _Server((HOST, port), Handler)
        except OSError:
            continue
    return _Server((HOST, 0), Handler)


def main():
    log("=== server starting ===")
    log(f"node={find_node()} | cli={find_alterego_cli()}")
    httpd = bind_server()
    httpd.daemon_threads = True
    port = httpd.server_address[1]
    url = f"http://{HOST}:{port}/"
    log(f"listening {url}")

    touch()
    threading.Thread(target=watchdog, args=(httpd,), daemon=True).start()
    if not os.environ.get("CHROME_ISOLATOR_NO_BROWSER"):
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
        log("=== server stopped ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        log(f"FATAL: {exc!r}")
        raise
