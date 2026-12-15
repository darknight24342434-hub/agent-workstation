# -*- coding: utf-8 -*-
"""llmt.guard: the maintainer comes first on the GPU (2026-12-01).

The gateway asks Guard.preload() before it loads or swaps a model and Guard.watch() every few seconds while a model
is loading or resident. Only video-generation claims / ComfyUI queues block by workload; editors, rendering, NVENC,
and microphones share capacity by default. Actual free VRAM and RAM still govern loading and residency. While the gateway has a model on the card it holds a claim file in the shared claim folder and
writes FREE only after the llama-server process is confirmed gone.
A claim file is LOCKED_BY / PURPOSE / START / END; like the other GPU jobs on this machine, a claim counts only while
END is in the future, so ours carries END and is renewed every watch tick.

Settings: [gateway.guard] in llmt.toml; enabled = false (the code default) leaves the gateway exactly as before.
The probe reads Windows performance counters directly (ctypes), so one sample takes about a second.
"""
import datetime
import logging
import os
import re
import subprocess
import threading
import time
import json
import urllib.request
from pathlib import Path

log = logging.getLogger("llmt.gateway")
NOWIN = 0x08000000 if os.name == "nt" else 0

DEFAULTS = {
    "enabled": False,
    "editors": ["VideoEditor", "VideoEditorTray", "AfterFX", "aerender", "Resolve"],
    "engine_pct": 10.0,            # an editor GPU engine at or above this counts (idle-open JianYing measured <= 5)
    "engine_ignore": ["videodecode"],   # playing a preview is not "using the card"
    "running_is_busy": ["aerender"],
    "ae_cores": 1.5,               # After Effects using this many CPU cores = rendering
    "encoder_pct": 5,              # NVENC
    "mic_seconds": 10,             # a microphone held this long = a call
    # 2026-12-10 (maintainer): Only video-generation claims and queues block local models.
    "mic_blocks": False, "editors_block": False,
    "video_keywords": ["video", "影片", "h3", "minimax_h3", "fl2va", "ref2va", "t2v", "i2v", "wan", "ltx", "hunyuanvideo", "animatediff"],
    "image_exclude_keywords": ["h3_image", "minimax_h3_image", "image"], "comfy_ports": [8188, 8191],
    "vram_need_default_mib": 30000,
    "vram_need_mib": {"base-model": 28000, "base-model-128k": 10000, "Hy4": 10000, "GLMhui": 10000, "gpt-oss-120b": 10000,
                       "q4-str-sc117": 27000, "q4-str-sc117-lite": 9000, "q4-sg-heretic": 30000},
    "claim_dir": "gpu_claims",
    "claim_file": "llm_gateway.txt",
    "claim_ignore": [],            # claim files that never block (a test harness that drives the gateway itself)
    "claim_ttl_min": 20,           # our claim's END = now + this; renewed every watch tick while the model is there
    "preload_samples": 3, "preload_interval_s": 5, "preload_hits": 2,   # about 15 s before a load
    "watch_interval_s": 10, "watch_hits": 1, "probe_fail_limit": 3,
    "vram_max_mib": 5500,          # others' VRAM before a load (27B + 11 LoRA needs about 27 GB of 32.6)
    "resident_vram_max_mib": 6144, # others' VRAM while our model is on the card
    "ram_floor_gib": 4.0,          # free RAM below this while our model is on the card
    "ram_need_default_gib": 32.0,
    "ram_need_gib": {"base-model": 32.0, "base-model-128k": 36.0, "DS": 120.0, "Qwen-Strata": 90.0, "Hy4": 100.0, "GLMhui": 125.0,
                     "gpt-oss-120b": 75.0, "qwen4-strata": 70.0, "qwen4-sglang": 70.0},
    "cooldown_s": 180,             # after the maintainer was seen: no new load attempt for this long
    "resource_cooldown_s": 90,     # after "not enough VRAM / RAM"
}
MSG_maintainer = "maintainer正在用這台電腦的顯卡（{why}），本地模型先讓路；約 {m} 分鐘後再試"
MSG_ROOM = "顯卡或記憶體目前放不下這顆模型（{why}）；約 {m} 分鐘後再試"
MSG_PROBE = "查不到maintainer目前有沒有在用顯卡（{why}），為安全起見不載模型；約 {m} 分鐘後再試"
OWNER = "llm_gateway"


def settings(user):
    s = {**DEFAULTS, **dict(user or {})}
    s["ram_need_gib"] = {**DEFAULTS["ram_need_gib"], **dict((user or {}).get("ram_need_gib") or {})}
    s["vram_need_mib"] = {**DEFAULTS["vram_need_mib"], **dict((user or {}).get("vram_need_mib") or {})}
    return s


# ------------------------------------------------------------------------------------------ pure decisions
def claim_live(text, now):
    """Does this claim file block? Not when LOCKED_BY is FREE / RELEASED, or END is readable and already past.
    No END, or an END that cannot be read, counts as live (conservative)."""
    lines = text.splitlines()
    kv = {k.strip(): v.strip() for k, _, v in (x.partition("=") for x in lines) if _}
    who = kv.get("LOCKED_BY", lines[0].strip() if lines else "").upper()
    if not who or "FREE" in who or "RELEASED" in who:
        return False
    end = kv.get("END", "")
    if not end:
        return True
    try:
        t = datetime.datetime.fromisoformat(end)
        return (t if t.tzinfo else t.astimezone()) > now
    except ValueError:
        return True


def _now():
    return datetime.datetime.now().astimezone()


# 2026-12-10 (maintainer): Keep workload classification deterministic and testable offline.
def _video_text(text, c):
    value = str(text).lower()
    kws = [str(x).lower() for x in c.get("video_keywords", DEFAULTS["video_keywords"])]
    excludes = [str(x).lower() for x in c.get("image_exclude_keywords", DEFAULTS["image_exclude_keywords"])]
    explicit_video = "video" in value or "影片" in value
    if not explicit_video and any(x in value for x in excludes): return False
    return any(x in value for x in kws)

def video_claim(name, text, c): return _video_text(name, c) or _video_text(text, c)

def comfy_video_queue(data, c):
    for job in (data or {}).get("queue_running") or []:
        prompt = job[2] if isinstance(job, (list, tuple)) and len(job) > 2 else job
        stack = [prompt]
        while stack:
            item = stack.pop()
            if isinstance(item, dict): stack.extend(item.values())
            elif isinstance(item, (list, tuple)): stack.extend(item)
            elif isinstance(item, str) and _video_text(item, c): return True
    return False

def _comfy_running_video(c):
    for port in c.get("comfy_ports", [8188, 8191]):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/queue", timeout=1) as response:
                if comfy_video_queue(json.loads(response.read().decode("utf-8")), c): return True
        except Exception: continue
    return False

def activity(s, prev, c):
    """-> [(category, instant, text)]: signs that someone else is using the card right now."""
    out = []
    ignore = {x.lower() for x in c["engine_ignore"]} if c.get("editors_block", False) else None
    for key, pct in sorted((s.get("engines") or {}).items()):
        name, _, eng = key.partition(":")
        if ignore is not None and eng.lower() not in ignore and pct >= float(c["engine_pct"]):
            out.append(("editor", False, f"{name} {eng} {pct:.0f}%"))
    running = {x.lower() for x in s.get("running") or []}
    for n in c["running_is_busy"] if c.get("editors_block", False) else []:
        if n.lower() in running:
            out.append(("render", True, f"{n} 在算圖"))
    if c.get("editors_block", False) and prev is not None and s["t"] > prev["t"]:
        cores = max(0.0, s.get("ae_cpu_s", 0) - prev.get("ae_cpu_s", 0)) / (s["t"] - prev["t"])
        if cores >= float(c["ae_cores"]):
            out.append(("ae", False, f"After Effects 算圖中（{cores:.1f} 核）"))
    if c.get("editors_block", False) and s.get("encoder", 0) >= int(c["encoder_pct"]):
        out.append(("encoder", False, f"影片編碼 {s['encoder']}%"))
    # 2026-12-10 (maintainer): a microphone in use (calls, Chrome) no longer blocks local models; mic_blocks = true restores it.
    for app in (s.get("mic") or []) if c.get("mic_blocks", False) else []:
        out.append(("mic", True, f"麥克風使用中：{app}"))
    # 2026-12-10 (maintainer): Only video-generation claims block; images and audio claims remain shareable.
    for name in s.get("claims") or []:
        out.append(("claim", True, f"影片生成佔卡中：{name}"))
    if s.get("comfy_video"):
        out.append(("video", True, "ComfyUI video generation"))
    return out


def others_vram(s):
    """VRAM used by everything except the llama-server(s) on our port, in MiB."""
    ours = {str(p) for p in s.get("llama") or []}
    mem = s.get("mem_by_pid") or {}
    if not ours:
        return s["vram_used"]
    by_proc = sum(v for k, v in mem.items() if str(k) not in ours)
    by_total = max(s["vram_used"] - sum(v for k, v in mem.items() if str(k) in ours), 0)
    return min(by_proc, by_total) if mem else s["vram_used"]


class Guard:
    def __init__(self, user=None, probe=None, clock=time.monotonic, sleep=time.sleep, port=8098):
        self.c = settings(user)
        self.probe = probe or Probe(self.c, port)
        self.clock, self.sleep = clock, sleep
        self.claim = Path(self.c["claim_dir"]) / self.c["claim_file"]
        self.block_until, self.block_msg = 0.0, ""     # the maintainer is using the card: nothing may load or stay
        self.room = {}                                 # profile -> (until, text): that model does not fit now
        self._prev, self._fails, self._hits = None, 0, 0
        self._lock = threading.Lock()
        self.now = _now                                # wall clock for the claim file's START / END

    # --- blocking state ------------------------------------------------------------------------------------
    def retry_s(self, profile=None):
        until = max(self.block_until, self.room.get(profile, (0.0, ""))[0])
        return max(60, int(until - self.clock()) + 1)

    def blocked(self, profile=None):
        """The reason text while a block is active (no probing, no load attempt), else None. Without a profile only
        the machine-wide block (the maintainer) counts."""
        if self.clock() < self.block_until:
            return self.block_msg
        until, text = self.room.get(profile, (0.0, ""))
        return text if self.clock() < until else None

    def block(self, template, why, cooldown, profile=None):
        text = template.format(why=why, m=max(1, round(float(cooldown) / 60)))
        if profile is None:
            self.block_until, self.block_msg = self.clock() + float(cooldown), text
        else:
            self.room[profile] = (self.clock() + float(cooldown), text)
        return text

    # --- before a load -------------------------------------------------------------------------------------
    # 2026-12-09 (maintainer): Accept profile-level sharing and VRAM admission settings.
    def preload(self, profile, activity_only=False, model_profile=None):
        """None = go. Otherwise the plain-words reason (and the block is set). Takes preload_samples samples."""
        model_profile = model_profile or {}
        with self._lock:
            b = self.blocked(None if activity_only else profile)
            if b:
                return b
            n, hits, texts, prev, s = int(self.c["preload_samples"]), {}, {}, None, None
            try:
                for i in range(n):
                    s = self.probe.sample()
                    instant = []
                    for cat, now, text in activity(s, prev, self.c):
                        if now:
                            instant.append((cat, text))
                        else:
                            hits[cat] = hits.get(cat, 0) + 1
                            texts[cat] = text
                    if instant:
                        why = "、".join(text for _, text in instant[:3])
                        # 2026-12-09 (maintainer): Claim-only cooldowns stay profile-scoped and cannot block shared-GPU models.
                        if all(cat == "claim" for cat, _ in instant):
                            return self.block(MSG_maintainer, why, self.c["cooldown_s"], profile)
                        return self.block(MSG_maintainer, why, self.c["cooldown_s"])
                    prev = s
                    if i < n - 1:
                        self.sleep(float(self.c["preload_interval_s"]))
            except Exception as e:  # cannot tell: do not load
                log.warning("guard probe failed before a load: %s: %s", type(e).__name__, e)
                return self.block(MSG_PROBE, type(e).__name__, self.c["resource_cooldown_s"])
            busy = [texts[k] for k, v in hits.items() if v >= min(n, int(self.c["preload_hits"]))]
            if busy:
                return self.block(MSG_maintainer, "、".join(busy[:3]), self.c["cooldown_s"])
            if activity_only:
                return None
            need = float(self.c["ram_need_gib"].get(profile, self.c["ram_need_default_gib"]))
            room = []
            # 2026-12-10 (maintainer): Admit every profile by actual free VRAM, independent of share_gpu.
            free_vram = int(s["vram_total"]) - int(s["vram_used"])
            need_vram = int(model_profile.get("vram_need_mib", self.c["vram_need_mib"].get(profile, self.c["vram_need_default_mib"])))
            if free_vram < need_vram:
                room.append(f"VRAM free {free_vram} MiB; {profile} needs {need_vram} MiB")
            if s["ram_free_gib"] < need:
                room.append(f"可用記憶體 {s['ram_free_gib']:.0f} GiB，{profile} 需要 {need:.0f}")
            if room:
                return self.block(MSG_ROOM, "、".join(room), self.c["resource_cooldown_s"], profile)
            return None

    # --- while a model is loading or resident --------------------------------------------------------------
    def reset_watch(self):
        self._prev, self._fails, self._hits = None, 0, 0

    # 2026-12-10 (maintainer): Video-generation activity blocks every profile, including shared-GPU profiles.
    def watch(self, profile=None, share_gpu=False):
        """One sample while our model is on the card. -> the plain-words reason to unload it now, or None."""
        self.renew()
        try:
            s = self.probe.sample()
        except Exception as e:
            self._fails += 1
            log.warning("guard probe failed while a model is loaded (%d): %s", self._fails, e)
            if self._fails >= int(self.c["probe_fail_limit"]):
                return self.block(MSG_PROBE, type(e).__name__, self.c["resource_cooldown_s"])
            return None
        self._fails = 0
        found = activity(s, self._prev, self.c)
        self._prev = s
        instant = [(cat, t) for cat, now, t in found if now]
        soft = [t for _, now, t in found if not now]
        self._hits = self._hits + 1 if soft else 0
        if instant or self._hits >= int(self.c["watch_hits"]):
            why = [text for _, text in instant] + (soft if self._hits >= int(self.c["watch_hits"]) else [])
            # 2026-12-10 (maintainer): Keep video-claim cooldown scoped to the profile that observed it.
            if instant and all(cat == "claim" for cat, _ in instant) and not soft:
                return self.block(MSG_maintainer, "、".join(why[:3]), self.c["cooldown_s"], profile)
            return self.block(MSG_maintainer, "、".join(why[:3]), self.c["cooldown_s"])
        room = []
        # 2026-12-10 (maintainer): Unload only when actual free VRAM falls below 512 MiB.
        free_vram = int(s["vram_total"]) - int(s["vram_used"])
        if free_vram < 512: room.append(f"VRAM free {free_vram} MiB")
        if s["ram_free_gib"] < float(self.c["ram_floor_gib"]):
            room.append(f"可用記憶體只剩 {s['ram_free_gib']:.0f} GiB")
        if room:
            return self.block(MSG_ROOM, "、".join(room), self.c["resource_cooldown_s"], profile)
        return None

    # --- the claim file ------------------------------------------------------------------------------------
    def owns_claim(self):
        try:
            first = (self.claim.read_text(encoding="utf-8-sig").splitlines() or [""])[0]
        except OSError:
            return False
        return first.strip() == f"LOCKED_BY={OWNER}"

    def _write(self, owner, purpose, start, end):
        self.claim.parent.mkdir(parents=True, exist_ok=True)
        self.claim.write_text(f"LOCKED_BY={owner}\nPURPOSE={purpose}\nSTART={start}\nEND={end}\n", encoding="utf-8",
                              newline="\n")

    def _end(self, now):
        return (now + datetime.timedelta(minutes=float(self.c["claim_ttl_min"]))).isoformat(timespec="seconds")

    # 2026-12-09 (maintainer): Mark shared-GPU gateway claims so operators can distinguish the lite profile.
    def lock(self, profile, share_gpu=False):
        try:
            now = self.now()
            purpose = f"gateway 8098 shared (lite) {profile}" if share_gpu else f"gateway 8098 {profile}"
            self._write(OWNER, purpose, now.isoformat(timespec="seconds"), self._end(now))
        except OSError as e:
            log.warning("guard cannot write the claim file: %s", e)

    def renew(self):
        """Push our claim's END forward (the model is, or may still be, on the card)."""
        if not self.owns_claim():
            return False
        try:
            kv = dict(x.split("=", 1) for x in self.claim.read_text(encoding="utf-8-sig").splitlines() if "=" in x)
            self._write(OWNER, kv.get("PURPOSE", "gateway 8098"), kv.get("START", ""), self._end(self.now()))
            return True
        except OSError as e:
            log.warning("guard cannot renew the claim file: %s", e)
            return False

    def our_processes(self):
        """PIDs of llama-server processes confirmed to be on our port (only these may be killed). Raises when the
        list cannot be read."""
        return self.probe.llama()

    def free_if_gone(self):
        """Write FREE only when our claim is held and no llama-server of ours exists. A failed check keeps it."""
        if not self.owns_claim():
            return False
        try:
            if self.our_processes() or self.probe.unreadable():   # one we cannot identify may be ours
                self.renew()
                return False
            self._write("FREE", "gateway model gone", "", self.now().isoformat(timespec="seconds"))
            return True
        except Exception as e:
            log.warning("guard keeps the claim locked: %s: %s", type(e).__name__, e)
            self.renew()
            return False

    def kill(self, pids):
        for pid in pids:
            r = subprocess.run(["taskkill", "/pid", str(pid), "/t", "/f"], capture_output=True, creationflags=NOWIN,
                               timeout=60)
            log.info("guard taskkill %s rc=%s", pid, r.returncode)


# ------------------------------------------------------------------------------------------ Windows probe
class Probe:
    def __init__(self, c, port=8098):
        self.c, self.port = c, int(port)

    NATIVE_NAMES = ("python.exe", "pythonw.exe", "wsl.exe")
    NATIVE_MARKS = ("20261205_modelmenu/native_runs/",)

    def _servers(self):
        return [(pid, _command_line(pid)) for pid, name in _processes() if name.lower() == "llama-server.exe"]

    def native(self):
        """PIDs of the native-engine supervisors we started (Strata / SGLang under 20261205_ModelMenu): identified by
        the run-folder mark in their command line, never by name alone. Children of the supervisor (the engine) carry
        no mark but die with its job object / Linux watchdog."""
        out = []
        for pid, name in _processes():
            if name.lower() in self.NATIVE_NAMES:
                cmd = _command_line(pid)
                if cmd and any(m in cmd.lower().replace("\\", "/") for m in self.NATIVE_MARKS):
                    out.append(pid)
        return out

    def llama(self):
        mark = re.compile(rf"--port[ =]+\"?{self.port}\b")
        ours = [pid for pid, cmd in self._servers() if cmd is not None and mark.search(cmd)]
        return ours

    def unreadable(self):
        """llama-servers whose command line cannot be read: never killed, but they keep the claim locked."""
        return [pid for pid, cmd in self._servers() if cmd is None]

    def sample(self):
        editors = {x.lower() for x in self.c["editors"]}
        procs = _processes()
        names = {pid: n[:-4] for pid, n in procs if n.lower().endswith(".exe") and n[:-4].lower() in editors}
        util, mem = _gpu_counters()
        engines = {}
        for (pid, eng), v in util.items():
            if pid in names:
                k = f"{names[pid]}:{eng}"
                engines[k] = engines.get(k, 0.0) + v
        # 2026-12-09 (maintainer): Read total memory so shared-GPU admission uses actual free VRAM.
        smi = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.encoder", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, creationflags=NOWIN, timeout=20, stdin=subprocess.DEVNULL,
                             check=True).stdout.strip().split(",")
        return {"t": time.monotonic(), "engines": engines, "running": sorted(set(names.values())),
                "ae_cpu_s": sum(_cpu_seconds(p) for p, n in names.items() if n.lower() == "afterfx"),
                "encoder": int(smi[2]), "vram_used": int(smi[0]), "vram_total": int(smi[1]),
                "mem_by_pid": mem, "llama": self.llama(),
                "native": bool(self.native()),
                "mic": _mic_holders(float(self.c["mic_seconds"])), "claims": self._claims(),
                "comfy_video": _comfy_running_video(self.c),
                "ram_free_gib": _ram_free_gib()}

    def _claims(self):
        skip = {self.c["claim_file"].lower()} | {x.lower() for x in self.c["claim_ignore"]}
        d = Path(self.c["claim_dir"])
        if not d.is_dir():
            return []
        now = _now()
        result = []
        for p in d.iterdir():
            if not p.is_file() or p.suffix.lower() != ".txt" or p.name.lower() in skip: continue
            text = p.read_text(encoding="utf-8-sig", errors="replace")
            if claim_live(text, now) and video_claim(p.name + " " + text, "", self.c): result.append(p.name)
        return result


def _win():
    import ctypes
    from ctypes import wintypes
    return ctypes, wintypes


def _processes():
    ctypes, wt = _win()

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wt.HANDLE]
    snap = k.CreateToolhelp32Snapshot(2, 0)
    if snap in (None, wt.HANDLE(-1).value):
        raise OSError("process snapshot failed")
    try:
        e = Entry()
        e.dwSize = ctypes.sizeof(Entry)
        out, ok = [], k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.append((int(e.th32ProcessID), e.szExeFile))
            ok = k.Process32NextW(snap, ctypes.byref(e))
        if not out:
            raise OSError("process snapshot is empty")
        return out
    finally:
        k.CloseHandle(snap)


def _open(pid):
    ctypes, wt = _win()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wt.HANDLE
    k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k.CloseHandle.argtypes = [wt.HANDLE]
    return k, k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION


def _command_line(pid):
    ctypes, wt = _win()
    k, h = _open(pid)
    if not h:
        return None
    try:
        nt = ctypes.WinDLL("ntdll")
        nt.NtQueryInformationProcess.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.ULONG,
                                                 ctypes.POINTER(wt.ULONG)]
        need = wt.ULONG(0)
        nt.NtQueryInformationProcess(h, 60, None, 0, ctypes.byref(need))
        if not need.value:
            return None
        buf = ctypes.create_string_buffer(need.value)
        if nt.NtQueryInformationProcess(h, 60, buf, need.value, ctypes.byref(need)) != 0:
            return None

        class UString(ctypes.Structure):
            _fields_ = [("Length", wt.USHORT), ("MaximumLength", wt.USHORT), ("Buffer", ctypes.c_void_p)]
        u = UString.from_buffer(buf)
        return ctypes.wstring_at(u.Buffer, u.Length // 2) if u.Buffer else ""
    finally:
        k.CloseHandle(h)


def _cpu_seconds(pid):
    ctypes, wt = _win()
    k, h = _open(pid)
    if not h:
        return 0.0
    try:
        k.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
        t = [wt.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(h, *[ctypes.byref(x) for x in t]):
            return 0.0
        return sum((x.dwHighDateTime << 32 | x.dwLowDateTime) for x in t[2:]) / 1e7
    finally:
        k.CloseHandle(h)


def _ram_free_gib():
    ctypes, _ = _win()

    class Status(ctypes.Structure):
        _fields_ = [("n", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [(x, ctypes.c_uint64) for x in "abcdefg"]
    s = Status()
    s.n = ctypes.sizeof(s)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        raise OSError("memory status failed")
    return s.b / 2 ** 30


def _gpu_counters(interval=1.0):
    """-> ({(pid, engine type): utilisation %}, {pid: dedicated MiB}) from the Windows GPU performance counters."""
    ctypes, wt = _win()
    pdh = ctypes.WinDLL("pdh")

    class Value(ctypes.Structure):
        _fields_ = [("status", wt.DWORD), ("value", ctypes.c_double)]

    class Item(ctypes.Structure):
        _fields_ = [("name", wt.LPWSTR), ("fmt", Value)]
    H = ctypes.c_void_p
    pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(H)]
    pdh.PdhAddEnglishCounterW.argtypes = [H, wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(H)]
    pdh.PdhCollectQueryData.argtypes = [H]
    pdh.PdhCloseQuery.argtypes = [H]
    pdh.PdhGetFormattedCounterArrayW.argtypes = [H, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
                                                 ctypes.c_void_p]

    def check(rc, what):
        if rc & 0xFFFFFFFF:
            raise OSError(f"{what} failed 0x{rc & 0xFFFFFFFF:08X}")

    q, cu, cm = H(), H(), H()
    check(pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)), "PdhOpenQuery")
    try:
        check(pdh.PdhAddEnglishCounterW(q, r"\GPU Engine(*)\Utilization Percentage", 0, ctypes.byref(cu)), "add engine")
        check(pdh.PdhAddEnglishCounterW(q, r"\GPU Process Memory(*)\Dedicated Usage", 0, ctypes.byref(cm)), "add memory")
        check(pdh.PdhCollectQueryData(q), "collect")
        time.sleep(interval)  # utilisation is a rate: two collections
        check(pdh.PdhCollectQueryData(q), "collect")

        def items(counter):
            size, count = wt.DWORD(0), wt.DWORD(0)
            rc = pdh.PdhGetFormattedCounterArrayW(counter, 0x200, ctypes.byref(size), ctypes.byref(count), None)
            if rc & 0xFFFFFFFF != 0x800007D2:  # PDH_MORE_DATA is the expected answer
                check(rc, "size")
                return []
            buf = ctypes.create_string_buffer(size.value)
            check(pdh.PdhGetFormattedCounterArrayW(counter, 0x200, ctypes.byref(size), ctypes.byref(count), buf), "read")
            arr = ctypes.cast(buf, ctypes.POINTER(Item * count.value)).contents
            return [(x.name, x.fmt.value) for x in arr if x.fmt.status in (0, 1)]

        util, mem = {}, {}
        for name, v in items(cu):
            m = re.match(r"^pid_(\d+)_.*engtype_(.+)$", name or "")
            if m:
                key = (int(m.group(1)), m.group(2).lower().replace(" ", ""))
                util[key] = util.get(key, 0.0) + v
        for name, v in items(cm):
            m = re.match(r"^pid_(\d+)_", name or "")
            if m:
                mem[int(m.group(1))] = mem.get(int(m.group(1)), 0.0) + v / 2 ** 20
        if not mem:
            raise OSError("no GPU memory counters")
        return util, mem
    finally:
        pdh.PdhCloseQuery(q)


def _mic_holders(min_seconds):
    import winreg
    root = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    now = (time.time() + 11644473600) * 1e7  # FILETIME
    hit = []

    def walk(path):
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
        except OSError:
            return
        with key:
            try:
                start = winreg.QueryValueEx(key, "LastUsedTimeStart")[0]
                stop = winreg.QueryValueEx(key, "LastUsedTimeStop")[0]
                if start and not stop and (now - start) / 1e7 >= min_seconds:
                    hit.append(path.rsplit("\\", 1)[-1].rsplit("#", 1)[-1])
            except OSError:
                pass
            for i in range(winreg.QueryInfoKey(key)[0]):
                walk(path + "\\" + winreg.EnumKey(key, i))

    walk(root)
    return hit
