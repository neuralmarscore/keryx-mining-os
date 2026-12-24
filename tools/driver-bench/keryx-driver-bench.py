#!/usr/bin/env python3
"""Keryx driver bench: runs the official keryx-miner for a fixed time and writes a report.

Made to compare GPU drivers on the same machine (for example the stock NVIDIA driver against nvdriver),
but it works for any "does keryx-miner run well on this box?" check.

  python3 keryx-driver-bench.py run --label stock --minutes 30 -- ./keryx-miner -a keryx:... -s POOL:PORT ...
  python3 keryx-driver-bench.py run --label nvdriver --minutes 30 -- ./keryx-miner ...   (after switching driver)
  python3 keryx-driver-bench.py compare bench-stock-*/result.json bench-nvdriver-*/result.json

What it records (every 10 s): hashrate (total + per GPU) and shares from the miner's stats API, GPU temperature,
power, clocks, VRAM and load from nvidia-smi (if the driver offers it), every AI request with its timing from
the miner's log, error lines, crashes. What it never records: your wallet address (masked in the report),
prompts or answers (the miner does not log them).

Only the Python standard library is used. Linux and Windows. Part of Keryx Mining OS (GPL-3.0), © 2026 RaRan88.
The AI-request parser is the same one the Keryx Node Sentinel uses.
"""
import argparse
import calendar
import csv
import json
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.request

# ---------------------------------------------------------------- AI request parser (from Keryx Node Sentinel)
RE_ANY_TS = re.compile(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z)?")
# completed inference, any build: "Inference: inference complete", "Inference [id]: inference complete", "OPoI: inference complete"
RE_COMPLETE = re.compile(r"(?:OPoI|Inference)(?: \[[^\]]*\])?: inference complete")

_S_QUEUED = re.compile(r"Inference: (?:queued AiRequest|resuming request) id=(\S+)")
_S_SPAWN = re.compile(r"Inference: spawning LLM inference \(max_tokens=(\d+)")
_S_DONE = re.compile(r"Inference: inference complete")
_S_NORESULT = re.compile(r"Inference: inference (?:returned|produced) no result")
_S_PUBLISHED = re.compile(r"Inference: (?:response published as CID|uploading response CID=)")
_S_SENT = re.compile(r"Inference: (?:AiResponse accepted by the mempool|AiResponse already known to the node|response \S+ sent again and admitted)")
_S_SEND_FAIL = re.compile(r"Inference: (?:IPFS upload failed|giving up on AiResponse|sealed answer of .* skipped|publish task dropped)")
_S_DROPPED = re.compile(r"Inference: request id=(\S+) (?:still failing after .* dropped|not retried)")
_S_RETRY = re.compile(r"Inference: request id=(\S+) retried in")
_S_GONE = re.compile(r"Inference: request id=(\S+) (?:no longer awaited|already answered)")
_S_CH_START = re.compile(r"Inference: challenge received model=")
_S_CH_SENT = re.compile(r"Inference: sending challenge response")
_S_CH_FAIL = re.compile(r"Inference: challenge inference (?:failed|task dropped)")

_P_SEEN = re.compile(r"Inference task \[([^\]]+)\]: PoW suspended")
_P_START = re.compile(r"Inference \[([^\]]+)\]: starting LLM inference \(max_tokens=(\d+)")
_P_DONE = re.compile(r"Inference \[([^\]]+)\]: inference complete")
_P_FAIL = re.compile(r"Inference \[([^\]]+)\]: (?:inference returned empty text|IPFS upload failed|response CID .* unreadable|model not ready)")

STALE_SEC = 15 * 60       # a request with no further line for this long is closed as "unknown"


def line_time(line: str):
    """The line's own time stamp as epoch seconds, or None."""
    m = RE_ANY_TS.search(line)
    if not m:
        return None
    try:
        t = time.strptime(m.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S")
        # "…Z" is UTC: env_logger writes it that way when the miner's output goes to a file (Mining OS rigs)
        return calendar.timegm(t) if m.group(2) else time.mktime(t)
    except ValueError:
        return None


def _job(mode, kind, rid, ts):
    return {"mode": mode, "kind": kind, "rid": (rid or "")[:16], "t_seen": ts, "t_start": None, "t_done": None,
            "t_sent": None, "max_tokens": None, "retries": 0, "outcome": "pending"}


class InferenceTracker:
    """Feeds miner log lines in order; returns finished requests. Pure state machine, no I/O (tested on its own)."""

    def __init__(self):
        self.queue = []         # solo: requests seen, not yet on the GPU (oldest first)
        self.gpu = None         # solo: the request on the GPU
        self.publishing = []    # solo: computed, waiting for the network to accept the answer
        self.pool = {}          # pool: id -> job

    def _close(self, job, outcome, ts, out):
        job["outcome"] = outcome
        if outcome == "ok" and job["t_sent"] is None:
            job["t_sent"] = ts
        job["t_end"] = ts
        out.append(job)

    def feed(self, line: str, ts: float):
        """Processes one line read at time ts (or carrying its own time). Returns a list of finished jobs."""
        if "nference" not in line and "OPoI" not in line:
            return self.expire(ts)
        ts = line_time(line) or ts
        out = []
        # --- pool (stratum): every line carries the request id ---
        m = _P_SEEN.search(line)
        if m:
            self.pool[m.group(1)] = _job("pool", "request", m.group(1), ts)
            return out
        m = _P_START.search(line)
        if m:
            j = self.pool.setdefault(m.group(1), _job("pool", "request", m.group(1), ts))
            j["t_start"], j["max_tokens"] = ts, int(m.group(2))
            return out
        m = _P_DONE.search(line)
        if m:
            j = self.pool.pop(m.group(1), None) or _job("pool", "request", m.group(1), ts)
            j["t_done"] = ts
            self._close(j, "ok", ts, out)
            return out
        m = _P_FAIL.search(line)
        if m:
            j = self.pool.pop(m.group(1), None)
            if j:
                j["t_done"] = j["t_done"] or ts
                self._close(j, "failed", ts, out)
            return out
        # --- solo (gRPC to the own node) ---
        m = _S_QUEUED.search(line)
        if m:
            rid = m.group(1)
            if not any(j["rid"] == rid[:16] for j in self.queue):
                self.queue.append(_job("solo", "request", rid, ts))
            return out
        m = _S_SPAWN.search(line)
        if m:
            if self.gpu:   # the previous one never reported back
                self._close(self.gpu, "unknown", ts, out)
            self.gpu = self.queue.pop(0) if self.queue else _job("solo", "request", "", ts)
            self.gpu["t_start"], self.gpu["max_tokens"] = ts, int(m.group(1))
            return out
        if _S_CH_START.search(line):
            if self.gpu:
                self._close(self.gpu, "unknown", ts, out)
            self.gpu = _job("solo", "audit", "", ts)
            self.gpu["t_start"] = ts
            return out
        if _S_CH_SENT.search(line):
            j = self.gpu if self.gpu and self.gpu["kind"] == "audit" else _job("solo", "audit", "", ts)
            self.gpu = None if j is self.gpu else self.gpu
            j["t_done"] = ts
            self._close(j, "ok", ts, out)
            return out
        if _S_CH_FAIL.search(line):
            if self.gpu and self.gpu["kind"] == "audit":
                self.gpu["t_done"] = ts
                self._close(self.gpu, "failed", ts, out)
                self.gpu = None
            return out
        if _S_NORESULT.search(line):
            if self.gpu:
                self.gpu["t_done"] = ts
                self._close(self.gpu, "failed", ts, out)
                self.gpu = None
            return out
        if _S_DONE.search(line):
            j, self.gpu = (self.gpu or _job("solo", "request", "", ts)), None
            j["t_done"] = ts
            self.publishing.append(j)
            return out
        if "OPoI: inference complete" in line:     # Suprnova fork: only the end is logged
            j = _job("supr", "request", "", ts)
            j["t_done"] = ts
            self._close(j, "ok", ts, out)
            return out
        if _S_PUBLISHED.search(line):
            return out
        if _S_SENT.search(line):
            if self.publishing:
                j = self.publishing.pop(0)
                j["t_sent"] = ts
                self._close(j, "ok", ts, out)
            return out
        if _S_SEND_FAIL.search(line):
            if self.publishing:
                self._close(self.publishing.pop(0), "failed", ts, out)
            return out
        m = _S_DROPPED.search(line)
        if m:
            for j in list(self.queue):
                if j["rid"] == m.group(1)[:16]:
                    self.queue.remove(j)
                    self._close(j, "failed", ts, out)
            return out
        m = _S_RETRY.search(line)
        if m:
            for j in self.queue + ([self.gpu] if self.gpu else []):
                if j["rid"] == m.group(1)[:16]:
                    j["retries"] += 1
            return out
        m = _S_GONE.search(line)
        if m:   # someone else answered or the request ended: not ours to time
            self.queue = [j for j in self.queue if j["rid"] != m.group(1)[:16]]
            return out
        return out + self.expire(ts)

    def expire(self, now: float):
        """Closes requests that have waited far too long for their next line."""
        out = []
        last = lambda j: max(t for t in (j["t_seen"], j["t_start"], j["t_done"]) if t is not None)  # noqa: E731
        for j in [j for j in self.queue if now - last(j) > 3600]:
            self.queue.remove(j)
        if self.gpu and now - last(self.gpu) > STALE_SEC:
            self._close(self.gpu, "unknown", now, out)
            self.gpu = None
        for j in [j for j in self.publishing if now - last(j) > STALE_SEC]:
            self.publishing.remove(j)
            self._close(j, "unknown", now, out)
        for k in [k for k, j in self.pool.items() if now - last(j) > STALE_SEC]:
            self._close(self.pool.pop(k), "unknown", now, out)
        return out

    def active(self, now=None):
        """The request on the GPU right now (solo or pool), or None. Ignores one that has gone silent."""
        now = now or time.time()
        running = ([self.gpu] if self.gpu else []) + [j for j in self.pool.values() if j["t_start"]]
        running = [j for j in running if now - (j["t_start"] or j["t_seen"]) <= STALE_SEC]
        return running[-1] if running else None


def durations(j):
    """wait (seen -> GPU start), gpu (start -> done), send (done -> accepted), total (seen -> accepted) in seconds."""
    d = lambda a, b: (j[b] - j[a]) if j.get(a) is not None and j.get(b) is not None and j[b] >= j[a] else None  # noqa: E731
    if j.get("kind") == "audit":   # an audit answer goes straight back to the node: one step
        return {"wait": None, "gpu": d("t_start", "t_done"), "send": None, "total": d("t_start", "t_done")}
    return {"wait": d("t_seen", "t_start"), "gpu": d("t_start", "t_done"), "send": d("t_done", "t_sent"),
            "total": d("t_seen", "t_sent") if j.get("t_sent") is not None else d("t_seen", "t_done")}


def summarize(jobs, now=None, window=86400):
    """Numbers for the dashboard from finished jobs (dicts as stored). Requests only; audits are counted apart."""
    now = now or time.time()
    win = [j for j in jobs if (j.get("t_end") or j.get("t_done") or j["t_seen"]) >= now - window]
    req = [j for j in win if j["kind"] == "request"]
    ok = [j for j in req if j["outcome"] == "ok"]
    dur = [durations(j) for j in ok]

    def stats(key):
        v = sorted(x[key] for x in dur if x[key] is not None)
        if not v:
            return None
        mid = len(v) // 2
        return {"avg": sum(v) / len(v), "med": v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2,
                "min": v[0], "max": v[-1], "n": len(v)}
    gpu_busy = sum(durations(j)["gpu"] or 0 for j in win)
    return {"requests": len(req), "ok": len(ok), "failed": sum(1 for j in req if j["outcome"] == "failed"),
            "unknown": sum(1 for j in req if j["outcome"] == "unknown"),
            "audits": sum(1 for j in win if j["kind"] == "audit"),
            "audits_ok": sum(1 for j in win if j["kind"] == "audit" and j["outcome"] == "ok"),
            "wait": stats("wait"), "gpu": stats("gpu"), "send": stats("send"), "total": stats("total"),
            "gpu_busy_s": gpu_busy, "gpu_busy_pct": gpu_busy / window * 100}


# ---------------------------------------------------------------- bench
VERSION = "1.0.0"
SAMPLE_SEC = 10
STATS_PORT = 4067
RE_ADDR = re.compile(r"\bkeryx(?:test|dev|sim)?:[a-z0-9]{20,}\b")
RE_ERROR = re.compile(r"\b(?:ERROR|error|panicked|panic|CUDA_ERROR|cuda error|Xid|out of memory|OOM|segfault|"
                      r"illegal|failed to|could not|unable to)\b")
RE_SHARE = re.compile(r"(?i)\b(?:share|block) (?:accepted|found)\b")
RE_REJECT = re.compile(r"(?i)\b(?:share|block) rejected\b|\brejected (?:share|block)\b")
SMI_FIELDS = ["index", "name", "driver_version", "temperature.gpu", "power.draw", "clocks.sm", "clocks.mem",
              "memory.used", "memory.total", "utilization.gpu", "fan.speed", "pstate"]


def mask(text: str) -> str:
    """Hides wallet addresses: keryx:qr…k9d -> keryx:qr…(masked)."""
    return RE_ADDR.sub(lambda m: m.group(0)[: m.group(0).index(":") + 3] + "…(masked)", text)


def run_cmd(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def num(v):
    try:
        return float(str(v).strip().split()[0])
    except (ValueError, IndexError, TypeError):
        return None


def system_info() -> dict:
    info = {"bench_version": VERSION, "os": platform.platform(), "kernel": platform.release(),
            "python": platform.python_version(), "cpu": platform.processor() or platform.machine()}
    for path in ("/proc/driver/nvidia/version",):
        try:
            info["proc_driver"] = open(path).read().strip().splitlines()[0]
        except OSError:
            pass
    try:   # loaded kernel modules that look like a GPU driver (nvidia, nvidia_uvm, nvdriver, nouveau, …)
        mods = [ln.split()[0] for ln in open("/proc/modules") if re.match(r"(nv|nouveau)", ln)]
        info["kernel_modules"] = sorted(mods)
    except OSError:
        pass
    smi = shutil.which("nvidia-smi")
    info["nvidia_smi"] = bool(smi)
    if smi:
        info["gpus"] = (run_cmd([smi, "-L"]) or "").splitlines()
        info["driver_version"] = (run_cmd([smi, "--query-gpu=driver_version", "--format=csv,noheader"]) or "").split("\n")[0]
        info["cuda_version"] = (re.search(r"CUDA Version: ([\d.]+)", run_cmd([smi]) or "") or [None, None])[1]
    return info


def smi_sample():
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    out = run_cmd([smi, "--query-gpu=" + ",".join(SMI_FIELDS), "--format=csv,noheader,nounits"])
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        rows.append(dict(zip(SMI_FIELDS, [c.strip() for c in line.split(",")])))
    return rows


def stats_sample(url):
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    devs = [x for x in d.get("devices") or [] if isinstance(x, dict)]
    return {"version": str(d.get("version") or d.get("miner_version") or ""),
            "total_mhs": (num(d.get("total_hashrate_hs")) or 0) / 1e6,
            "accepted": num(d.get("accepted_blocks")), "rejected": num(d.get("rejected_blocks")),
            "gpus_mhs": [(num(x.get("hashrate_hs")) or 0) / 1e6 for x in devs],
            "gpus_temp": [num(x.get("temp_c")) for x in devs]}


class Bench:
    def __init__(self, a):
        self.a = a
        self.t0 = time.time()
        self.tracker = InferenceTracker()
        self.jobs, self.errors, self.samples = [], [], []
        self.lines = self.shares_log = self.rejects_log = 0
        self.first_hash_s = None
        self.exit_code = None
        self.restarts = 0
        self.lock = threading.Lock()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.dir = os.path.abspath(a.out or f"bench-{re.sub(r'[^A-Za-z0-9_.-]', '_', a.label)}-{stamp}")
        os.makedirs(self.dir, exist_ok=True)
        self.log = open(os.path.join(self.dir, "miner.log"), "w", encoding="utf-8", errors="replace")

    # -- log lines (miner output or a log file) --
    def line(self, text):
        now = time.time()
        text = text.rstrip("\r\n")
        if not text:
            return
        with self.lock:
            self.lines += 1
            self.log.write(f"{now - self.t0:9.1f}s  {mask(text)}\n")
            self.jobs += self.tracker.feed(text, now)
            if RE_SHARE.search(text):
                self.shares_log += 1
            if RE_REJECT.search(text):
                self.rejects_log += 1
            if RE_ERROR.search(text):
                self.errors.append((round(now - self.t0, 1), mask(text)[:300]))

    def read_stream(self, stream):
        for raw in iter(stream.readline, b""):
            self.line(raw.decode("utf-8", "replace"))

    def follow_file(self, path, stop):
        while not os.path.exists(path) and not stop.is_set():
            time.sleep(1)
        with open(path, "rb") as f:
            f.seek(0, 2)
            while not stop.is_set():
                raw = f.readline()
                if raw:
                    self.line(raw.decode("utf-8", "replace"))
                else:
                    time.sleep(0.3)

    # -- miner process --
    def miner_cmd(self):
        cmd = list(self.a.miner)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        joined = " ".join(cmd)
        if "--stats-port" not in joined:
            cmd += ["--stats-bind", "127.0.0.1", "--stats-port", str(self.a.stats_port)]
        return cmd

    def start_miner(self):
        cmd = self.miner_cmd()
        kw = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        if os.name == "nt":
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        env = dict(os.environ)
        env.setdefault("RUST_LOG", "info")
        p = subprocess.Popen(cmd, env=env, **kw)
        threading.Thread(target=self.read_stream, args=(p.stdout,), daemon=True).start()
        return p

    def stop_miner(self, p):
        if p is None or p.poll() is not None:
            return
        try:
            if os.name == "nt":
                p.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(p.pid, signal.SIGINT)
            p.wait(20)
        except (OSError, subprocess.TimeoutExpired):
            try:
                if os.name == "nt":
                    p.kill()
                else:
                    os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass

    def run(self):
        a = self.a
        info = system_info()
        print(f"Keryx driver bench {VERSION} · label '{a.label}' · {a.minutes} min (first {a.warmup} min = warm-up) · output: {self.dir}")
        print(f"Driver: {info.get('driver_version') or info.get('proc_driver') or 'unknown'} · modules: {', '.join(info.get('kernel_modules', [])) or '-'}")
        stop = threading.Event()
        p = None
        if a.miner:
            p = self.start_miner()
            print("Miner started: " + mask(" ".join(self.miner_cmd())))
        if a.log:
            threading.Thread(target=self.follow_file, args=(a.log, stop), daemon=True).start()
        url = a.stats_url or f"http://127.0.0.1:{a.stats_port}/v1/miner/stats"
        end = self.t0 + a.minutes * 60
        try:
            while time.time() < end:
                time.sleep(max(0.0, SAMPLE_SEC - (time.time() - self.t0) % SAMPLE_SEC))
                t = time.time() - self.t0
                s = {"t": round(t, 1), "miner": stats_sample(url), "gpus": smi_sample()}
                with self.lock:
                    self.samples.append(s)
                    self.jobs += self.tracker.expire(time.time())
                m = s["miner"]
                if m and m["total_mhs"] > 0 and self.first_hash_s is None:
                    self.first_hash_s = round(t, 1)
                if p is not None and p.poll() is not None:
                    self.exit_code = p.returncode
                    print(f"\n! Miner exited with code {p.returncode} after {t:.0f} s", flush=True)
                    if a.restart and time.time() < end - 30:
                        self.restarts += 1
                        p = self.start_miner()
                        continue
                    break
                left = max(0, end - time.time())
                mhs = f"{m['total_mhs']:.2f} MH/s" if m else "stats API not answering yet"
                ok = sum(1 for j in self.jobs if j["kind"] == "request" and j["outcome"] == "ok")
                print(f"\r  {t/60:5.1f} min · {mhs} · AI requests done {ok} · errors {len(self.errors)} · {left/60:4.1f} min left   ",
                      end="", flush=True)
        except KeyboardInterrupt:
            print("\nStopped by you, writing the report with what was measured …")
        finally:
            stop.set()
            self.stop_miner(p)
            time.sleep(0.5)
            self.log.close()
        return self.finish(info)

    # -- results --
    def finish(self, info):
        a = self.a
        warm = a.warmup * 60
        steady = [s for s in self.samples if s["t"] >= warm and s["miner"]]
        tot = [s["miner"]["total_mhs"] for s in steady]
        ngpu = max([len(s["miner"]["gpus_mhs"]) for s in steady] + [0])
        per_gpu = []
        for i in range(ngpu):
            v = [s["miner"]["gpus_mhs"][i] for s in steady if len(s["miner"]["gpus_mhs"]) > i]
            per_gpu.append(describe(v))
        smi = {}
        for key in ("temperature.gpu", "power.draw", "clocks.sm", "clocks.mem", "memory.used", "utilization.gpu"):
            rows = {}
            for s in self.samples:
                if s["t"] < warm:
                    continue
                for g in s["gpus"] or []:
                    val = num(g.get(key))
                    if val is not None:
                        rows.setdefault(g.get("index", "?"), []).append(val)
            smi[key] = {k: describe(v) for k, v in rows.items()}
        acc = [s["miner"]["accepted"] for s in steady if s["miner"]["accepted"] is not None]
        rej = [s["miner"]["rejected"] for s in steady if s["miner"]["rejected"] is not None]
        jobs = self.jobs   # requests still running when the bench stopped are left out, not counted as failed
        ai = summarize(jobs, now=time.time() + 1, window=10 ** 9)
        ai["running_at_end"] = len(self.tracker.queue) + len(self.tracker.pool) + len(self.tracker.publishing) + (1 if self.tracker.gpu else 0)
        ai["gpu_busy_pct"] = ai["gpu_busy_s"] / max(1.0, time.time() - self.t0) * 100
        powers = [sum(num(g.get("power.draw")) or 0 for g in s["gpus"] or []) for s in self.samples if s["t"] >= warm and s["gpus"]]
        eff = (statistics.mean(tot) * 1000 / statistics.mean(powers)) if tot and powers and statistics.mean(powers) > 0 else None
        res = {"label": a.label, "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.t0)),
               "duration_min": round((time.time() - self.t0) / 60, 1), "warmup_min": a.warmup, "system": info,
               "miner_version": next((s["miner"]["version"] for s in self.samples if s["miner"]), None),
               "miner_cmd": mask(" ".join(self.miner_cmd())) if a.miner else None,
               "time_to_first_hash_s": self.first_hash_s, "exit_code": self.exit_code, "restarts": self.restarts,
               "hashrate_total": describe(tot), "hashrate_per_gpu": per_gpu,
               "efficiency_khs_per_w": round(eff, 2) if eff else None,
               "accepted": (acc[-1] - acc[0]) if len(acc) > 1 else None,
               "rejected": (rej[-1] - rej[0]) if len(rej) > 1 else None,
               "log_shares": self.shares_log, "log_rejects": self.rejects_log, "log_lines": self.lines,
               "errors": len(self.errors), "error_samples": self.errors[:15], "ai": ai, "gpu_sensors": smi,
               "stats_api_answered_pct": round(100 * sum(1 for s in self.samples if s["miner"]) / max(1, len(self.samples)), 1)}
        with open(os.path.join(self.dir, "result.json"), "w") as f:
            json.dump(res, f, indent=1)
        with open(os.path.join(self.dir, "samples.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["t_s", "total_mhs", "accepted", "rejected", "gpu", "gpu_mhs", "temp_c", "power_w", "clock_sm", "util_pct", "vram_mb"])
            for s in self.samples:
                m = s["miner"] or {}
                gl = s["gpus"] or [{}]
                for i, g in enumerate(gl):
                    mh = (m.get("gpus_mhs") or [])[i] if i < len(m.get("gpus_mhs") or []) else ""
                    w.writerow([s["t"], m.get("total_mhs", ""), m.get("accepted", ""), m.get("rejected", ""), g.get("index", i), mh,
                                g.get("temperature.gpu", ""), g.get("power.draw", ""), g.get("clocks.sm", ""),
                                g.get("utilization.gpu", ""), g.get("memory.used", "")])
        with open(os.path.join(self.dir, "ai_requests.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["kind", "mode", "outcome", "max_tokens", "wait_s", "gpu_s", "send_s", "total_s"])
            for j in jobs:
                d = durations(j)
                w.writerow([j["kind"], j["mode"], j["outcome"], j.get("max_tokens") or ""] +
                           ["" if d[k] is None else round(d[k], 1) for k in ("wait", "gpu", "send", "total")])
        md = report_md(res)
        with open(os.path.join(self.dir, "report.md"), "w", encoding="utf-8") as f:
            f.write(md)
        print("\n\n" + md)
        print(f"Files: {self.dir}  (wallet addresses are masked in all files, report.md is ready to paste)")
        return res


def describe(v):
    v = [x for x in v if x is not None]
    if not v:
        return None
    m = statistics.mean(v)
    sd = statistics.pstdev(v) if len(v) > 1 else 0.0
    return {"avg": round(m, 3), "min": round(min(v), 3), "max": round(max(v), 3),
            "median": round(statistics.median(v), 3), "stability_pct": round(100 - (sd / m * 100 if m else 0), 2), "n": len(v)}


def f(v, unit="", nd=2):
    return "–" if v is None else f"{v:,.{nd}f}{unit}"


def report_md(r):
    s = r["system"]
    h = r["hashrate_total"] or {}
    ai = r["ai"]
    gpus = "; ".join(re.sub(r" \(UUID.*", "", g) for g in s.get("gpus", [])) or "unknown"
    L = [f"## Keryx driver bench · {r['label']}", "",
         f"- Run: {r['started']}, {r['duration_min']} min (first {r['warmup_min']} min = warm-up, not in the averages)",
         f"- Driver: {s.get('driver_version') or s.get('proc_driver') or 'unknown'} · CUDA {s.get('cuda_version') or '?'} · "
         f"modules: {', '.join(s.get('kernel_modules', [])) or '-'} · nvidia-smi: {'yes' if s.get('nvidia_smi') else 'no'}",
         f"- GPUs: {gpus}",
         f"- OS: {s['os']} · keryx-miner {r['miner_version'] or '?'}", "",
         "| | |", "|---|---|",
         f"| Hashrate avg (min / max) | **{f(h.get('avg'), ' MH/s')}** ({f(h.get('min'))} / {f(h.get('max'))}) |",
         f"| Hashrate stability | {f(h.get('stability_pct'), ' %')} |",
         f"| Efficiency | {f(r['efficiency_khs_per_w'], ' kH/s per W')} |",
         f"| Time to first hash | {f(r['time_to_first_hash_s'], ' s', 0)} |",
         f"| Accepted / rejected (stats API) | {f(r['accepted'], '', 0)} / {f(r['rejected'], '', 0)} |",
         f"| AI requests ok / failed / unclear | **{ai['ok']}** / {ai['failed']} / {ai['unknown']} (audits {ai['audits_ok']}/{ai['audits']}, still running at the end {ai.get('running_at_end', 0)}) |",
         f"| AI time on GPU avg (median) | {f((ai['gpu'] or {}).get('avg'), ' s', 1)} ({f((ai['gpu'] or {}).get('med'), ' s', 1)}) |",
         f"| AI total per request avg | {f((ai['total'] or {}).get('avg'), ' s', 1)} |",
         f"| Mining paused for AI | {f(ai['gpu_busy_pct'], ' %', 1)} of the run |",
         f"| Error lines in the log | {r['errors']} |",
         f"| Miner crashed / restarts | {'yes, code ' + str(r['exit_code']) if r['exit_code'] not in (None, 0) else 'no'} / {r['restarts']} |",
         f"| Stats API answered | {f(r['stats_api_answered_pct'], ' %', 0)} of samples |", ""]
    if r["hashrate_per_gpu"]:
        L += ["| GPU | MH/s avg | stability | temp °C | power W | SM clock MHz | load % |", "|---|---|---|---|---|---|---|"]
        sens = r["gpu_sensors"]
        for i, g in enumerate(r["hashrate_per_gpu"]):
            def sv(key):
                d = sens.get(key, {}).get(str(i))  # noqa: B023  (called at once, below)
                return None if not d else d["avg"]
            L.append(f"| {i} | {f((g or {}).get('avg'))} | {f((g or {}).get('stability_pct'), ' %')} | {f(sv('temperature.gpu'), '', 0)} | "
                     f"{f(sv('power.draw'), '', 0)} | {f(sv('clocks.sm'), '', 0)} | {f(sv('utilization.gpu'), '', 0)} |")
        L.append("")
    if r["error_samples"]:
        L += ["First error lines:", "```"] + [f"{t:>7}s  {e}" for t, e in r["error_samples"][:8]] + ["```", ""]
    return "\n".join(L)


def compare(paths):
    rs = [json.load(open(p)) for p in paths]

    def row(name, get, unit="", nd=2, better="high"):
        vals = [get(r) for r in rs]
        cells = []
        for v in vals:
            c = f(v, unit, nd)
            if v is not None and vals[0] not in (None, 0) and v is not vals[0]:
                pct = (v - vals[0]) / abs(vals[0]) * 100
                c += f" ({pct:+.1f} %)"
            cells.append(c)
        return f"| {name} | " + " | ".join(cells) + " |"
    g = lambda r, k, s="avg": (r["ai"].get(k) or {}).get(s)  # noqa: E731
    L = ["## Keryx driver bench · comparison", "",
         "| | " + " | ".join(r["label"] for r in rs) + " |", "|---|" + "---|" * len(rs),
         "| Driver | " + " | ".join(str(r["system"].get("driver_version") or r["system"].get("proc_driver") or "?")[:40] for r in rs) + " |",
         row("Hashrate avg MH/s", lambda r: (r["hashrate_total"] or {}).get("avg")),
         row("Hashrate stability %", lambda r: (r["hashrate_total"] or {}).get("stability_pct")),
         row("Efficiency kH/s per W", lambda r: r["efficiency_khs_per_w"]),
         row("Time to first hash s", lambda r: r["time_to_first_hash_s"], nd=0),
         row("AI requests ok", lambda r: r["ai"]["ok"], nd=0),
         row("AI requests failed", lambda r: r["ai"]["failed"], nd=0),
         row("AI time on GPU avg s", lambda r: g(r, "gpu"), nd=1),
         row("AI total per request avg s", lambda r: g(r, "total"), nd=1),
         row("Error lines", lambda r: r["errors"], nd=0),
         "| Crashed | " + " | ".join("yes" if r["exit_code"] not in (None, 0) else "no" for r in rs) + " |",
         row("Run length min", lambda r: r["duration_min"], nd=1), "",
         "Percent = difference to the first column. Same machine, same cards and same run length give a fair comparison."]
    print("\n".join(L))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="keryx-driver-bench", description="Runs keryx-miner for a fixed time and writes a report (compare GPU drivers).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a bench; put the miner command after --")
    r.add_argument("--label", required=True, help="name of this run, e.g. stock or nvdriver")
    r.add_argument("--minutes", type=float, default=30, help="total run time (default 30)")
    r.add_argument("--warmup", type=float, default=3, help="minutes at the start left out of averages (model load, default 3)")
    r.add_argument("--stats-port", type=int, default=STATS_PORT, help="port for the miner stats API (default 4067)")
    r.add_argument("--stats-url", help="full stats URL if the miner is already running elsewhere")
    r.add_argument("--log", help="also follow this log file (when the miner writes its own log, or runs as a service)")
    r.add_argument("--restart", action="store_true", help="start the miner again if it exits (counted as restarts)")
    r.add_argument("--out", help="output folder (default bench-<label>-<time>)")
    r.add_argument("miner", nargs=argparse.REMAINDER, help="-- keryx-miner command line (leave out to only watch a running miner)")
    c = sub.add_parser("compare", help="compare result.json files side by side (first = baseline)")
    c.add_argument("results", nargs="+")
    a = ap.parse_args(argv)
    if a.cmd == "compare":
        compare(a.results)
        return 0
    if a.miner and a.miner[0] == "--":
        a.miner = a.miner[1:]
    if not a.miner and not a.log and not a.stats_url:
        ap.error("give the miner command after --, or --log/--stats-url for a miner that already runs")
    Bench(a).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
