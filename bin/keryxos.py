"""Shared helpers for Keryx Mining OS: paths, config, miner profile, GitHub releases, safe downloads, signatures."""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

ROOT = os.environ.get("KERYX_ROOT", "")            # only set by the tests, to run everything inside a temp folder
OPT = ROOT + "/opt/keryx"
ETC = ROOT + "/etc/keryx"
VAR = ROOT + "/var/lib/keryx"
RIG_FILE = ETC + "/rig.json"
STATE_FILE = VAR + "/os-state.json"
UPDATE_FILE = VAR + "/update.json"                 # read by humans and (later) by Sentinel for the update notice
LOCAL_PROFILE = OPT + "/bin/miner-profile.json"     # ships (signed) with the OS tools
OLD_PROFILE = OPT + "/miner-profile.json"         # stage 1 location
MODELS = VAR + "/models"
LOGS = VAR + "/logs"
MINER_LOG = LOGS + "/keryx-miner.log"
MINER_DIR = OPT + "/miner"
SENTINEL_DIR = OPT + "/sentinel"
SENTINEL_USER = "keryx-dash"                       # Sentinel runs as its own user: it cannot read the miner's escrow key

ESCROW_DIR = VAR + "/miner-state"                 # the official miner's escrow key and state: survives miner updates
SIGNING_KEY = ETC + "/release-signing.pub"         # Ed25519 public key that OS updates must be signed with
SHIPPED_KEY = OPT + "/bin/release-signing.pub"    # copy that came with the tools; only used if SIGNING_KEY is missing
OS_REPO = os.environ.get("KERYX_OS_REPO", "neuralmarscore/keryx-mining-os")
API = os.environ.get("KERYX_GITHUB_API", "https://api.github.com")
ALLOWED_HOSTS = {"github.com", "api.github.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com", "codeload.github.com"}
UA = {"User-Agent": "KeryxMiningOS", "Accept": "application/vnd.github+json"}


def log(msg):
    print(f"[keryx-os] {msg}", flush=True)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def save_json(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _check_host(url):
    u = urllib.parse.urlparse(url)
    if os.environ.get("KERYX_TEST_ALLOW_LOCAL") == "1" and u.hostname in ("127.0.0.1", "localhost"):
        return
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise RuntimeError(f"refusing to download from {u.hostname or url} (only GitHub is allowed)")


def fetch(url, timeout=30):
    _check_host(url)
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        _check_host(r.geturl())                     # redirects must stay on GitHub too
        return r.read()


def profile():
    """The miner profile that came with the installed OS tools. It is never fetched on its own from the internet:
    a change to it only arrives inside a signed OS update, so nobody can switch the miner or its arguments remotely."""
    p = load_json(LOCAL_PROFILE) or load_json(OLD_PROFILE)
    if isinstance(p.get("miner"), dict) and not isinstance(p.get("miners"), dict):     # stage 1 profile (one miner)
        p = {**p, "default_miner": "suprnova", "miners": {"suprnova": {"name": "keryx-miner-supr (Suprnova)", **p["miner"]}}}
    return p


def miner_kind(prof=None, rigcfg=None, st=None):
    """Which miner this rig runs: its own choice, else the one it already has, else the profile's default."""
    prof = prof if prof is not None else profile()
    miners = prof.get("miners", {})
    for cand in ((rigcfg if rigcfg is not None else rig()).get("miner"),
                 (st if st is not None else state()).get("miner_kind"),
                 "suprnova" if (st if st is not None else state()).get("miner_version") else None,
                 prof.get("default_miner")):
        if cand in miners:
            return cand
    return next(iter(miners), None)


def miner_profile(prof=None, rigcfg=None):
    prof = prof if prof is not None else profile()
    kind = miner_kind(prof, rigcfg)
    return kind, (prof.get("miners", {}).get(kind) or {})


def rig():
    return load_json(RIG_FILE)


# AI tiers of the setup: (name, text). VRAM classes of the First Contact upgrade (keryx-node v1.7.0, DAA 189,350,000,
# about 2026-12-26 14:00 UTC). In miners made before it ultra, very-ultra and max stand for 80, 96 and 141 GB cards
# and very-max does not exist.
TIERS = [
    ("auto", "auto: biggest model each GPU can hold (recommended)"),
    ("very-light", "very-light (8 GB VRAM)"), ("light", "light (12 GB)"), ("default", "default (16 GB)"),
    ("high", "high (24 GB)"), ("very-high", "very-high (32 GB)"),
    ("ultra", "ultra (48 GB, First Contact miner)"), ("very-ultra", "very-ultra (80 GB, First Contact miner)"),
    ("max", "max (96 GB, First Contact miner)"), ("very-max", "very-max (141 GB, First Contact miner)"),
]
MIN_NODE = "1.7.0"   # older nodes are disconnected once First Contact is active


def state():
    return load_json(STATE_FILE)


def latest_release(repo):
    d = json.loads(fetch(f"{API}/repos/{repo}/releases/latest").decode())
    if not d.get("tag_name"):
        raise RuntimeError(f"{repo}: no release found")
    return d


def version_of(tag):
    return tag[1:] if tag[:1] in "vV" else tag


def vtuple(v):
    out = []
    for part in v.replace("-", ".").split("."):
        if not part.isdigit():
            break
        out.append(int(part))
    return tuple(out)


def gpus():
    """[(name, compute_cap float, driver major int)] from nvidia-smi; [] if there is none."""
    fake = os.environ.get("KERYX_TEST_GPUS")      # tests: "RTX 3070,8.6,595;GTX 1080,6.1,595"
    if fake is not None:
        return [(n, float(c), int(d)) for n, c, d in (g.split(",") for g in fake.split(";") if g)]
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,compute_cap,driver_version", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    res = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3:
            try:
                res.append((parts[0], float(parts[1]), int(parts[2].split(".")[0])))
            except ValueError:
                pass
    return res


def miner_line(prof, rigcfg):
    """'modern' for sm_75+ (RTX 20 and newer), 'legacy' if any card is older. The rig config can force one."""
    if rigcfg.get("line") in ("modern", "legacy"):
        return rigcfg["line"]
    m = miner_profile(prof, rigcfg)[1]
    if "legacy_below_compute" not in m:
        return "modern"                             # one build for every card (official miner)
    limit = float(m["legacy_below_compute"])
    caps = [c for _, c, _ in gpus()]
    return "legacy" if caps and min(caps) < limit else "modern"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_sha(release, asset, checksums_name):
    """GitHub's own asset digest first, else the release's SHA256SUMS file. None = no checksum available."""
    dg = (asset.get("digest") or "").lower()
    if dg.startswith("sha256:") and len(dg) == 71:
        return dg[7:]
    for a in release.get("assets", []):
        if a.get("name") == checksums_name:
            for line in fetch(a["browser_download_url"]).decode(errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[-1].lstrip("*") == asset["name"]:
                    return parts[0].lower()
    return None


def download_verified(release, asset_name, checksums_name, dest_dir):
    asset = next((a for a in release.get("assets", []) if a.get("name") == asset_name), None)
    if not asset:
        raise RuntimeError(f"release {release.get('tag_name')} has no file {asset_name}")
    want = expected_sha(release, asset, checksums_name)
    if not want:
        raise RuntimeError(f"no checksum published for {asset_name}, refusing to install it")
    path = os.path.join(dest_dir, asset_name)
    _check_host(asset["browser_download_url"])
    log(f"downloading {asset_name} ({asset.get('size', 0) / 1e6:.0f} MB)")
    with urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": UA["User-Agent"]}),
                                timeout=60) as r, open(path, "wb") as f:
        _check_host(r.geturl())
        shutil.copyfileobj(r, f, 1 << 20)
    got = sha256_file(path)
    if got != want:
        os.remove(path)
        raise RuntimeError(f"checksum mismatch for {asset_name}: expected {want[:12]}…, got {got[:12]}…")
    log("checksum OK")
    return path


def safe_extract(tar_path, dest):
    """Extract without letting any entry escape dest (no absolute paths, no '..', no links pointing outside)."""
    dest = os.path.realpath(dest)
    if zipfile.is_zipfile(tar_path):
        with zipfile.ZipFile(tar_path) as z:
            for info in z.infolist():
                target = os.path.realpath(os.path.join(dest, info.filename))
                if not (target == dest or target.startswith(dest + os.sep)):
                    raise RuntimeError(f"unsafe path in archive: {info.filename}")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise RuntimeError(f"unsupported link in archive: {info.filename}")
            for info in z.infolist():
                path = z.extract(info, dest)
                mode = (info.external_attr >> 16) & 0o777
                if mode and not info.is_dir():
                    os.chmod(path, mode & 0o755)
        return
    with tarfile.open(tar_path) as t:
        for m in t.getmembers():
            target = os.path.realpath(os.path.join(dest, m.name))
            if not (target == dest or target.startswith(dest + os.sep)):
                raise RuntimeError(f"unsafe path in archive: {m.name}")
            if m.issym() or m.islnk():
                link = os.path.realpath(os.path.join(os.path.dirname(target), m.linkname))
                if not link.startswith(dest + os.sep):
                    raise RuntimeError(f"unsafe link in archive: {m.name}")
            elif not (m.isfile() or m.isdir()):
                raise RuntimeError(f"unsupported entry in archive: {m.name}")
        t.extractall(dest)


def verify_signature(path, sig_path, key=None):
    """True if sig_path is a valid Ed25519 signature of the file at path, made with the release signing key.
    Uses the openssl command line, which every Ubuntu has, so no extra Python package is needed."""
    key = key or SIGNING_KEY
    if not os.path.isfile(key):
        raise RuntimeError(f"no release signing key at {key}, OS updates are switched off")
    p = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key, "-rawin", "-in", path, "-sigfile", sig_path],
                       capture_output=True, text=True)
    return p.returncode == 0 and "Signature Verified Successfully" in p.stdout


def sentinel_url(host=None):
    """Where phones and PCs open Sentinel: HTTPS on :8443 when this Sentinel has its gateway (0.28.0+), else :8501."""
    host = host or lan_ip()
    if os.path.isfile(SENTINEL_DIR + "/app/sentinel/lan_https.py"):
        return f"https://{host}:8443"
    return f"http://{host}:8501"


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def write_rig(cfg):
    """Save the rig settings and pre-fill Sentinel (wallet, mode, node). Used by keryx-setup and the web setup."""
    save_json(RIG_FILE, cfg, mode=0o640)
    path = os.path.join(VAR, "sentinel", "sentinel_state.json")
    st = load_json(path)
    kind = miner_kind(rigcfg=cfg)
    st.update(address=cfg["wallet"], mode="Pool" if cfg["mode"] == "pool" else "Solo", no_node=cfg["mode"] == "pool",
              miner_build="fork" if kind == "suprnova" else "official")
    if kind == "suprnova":
        st["miner_api"] = "http://127.0.0.1:4067/mmpos"
    else:
        st.pop("miner_api", None)
    if cfg.get("node_ws"):
        st["node_ws"] = cfg["node_ws"]
    save_json(path, st)
    if not ROOT:
        subprocess.run(["chgrp", "keryx", RIG_FILE], check=False)
        subprocess.run(["chown", "-R", f"{SENTINEL_USER}:keryx", os.path.dirname(path)], check=False)


def systemctl(*args):
    if os.environ.get("KERYX_TEST_NO_SYSTEMD") == "1":
        return _fake_systemctl(*args)
    return subprocess.run(["systemctl", *args], capture_output=True, text=True).returncode == 0


def _fake_systemctl(action, unit="keryx-miner", *_):
    """Tests only: run the miner as a plain child process instead of a systemd service."""
    pidf = VAR + "/test-miner.pid"
    if action in ("restart", "stop"):
        old = load_json(pidf).get("pid")
        if old:
            try:
                os.kill(old, 2)
                time.sleep(0.5)
            except OSError:
                pass
        if action == "restart":
            os.makedirs(LOGS, exist_ok=True)
            p = subprocess.Popen([OPT + "/bin/keryx-miner-run"], stdout=open(MINER_LOG, "ab"), stderr=subprocess.STDOUT)
            save_json(pidf, {"pid": p.pid})
        return True
    if action == "is-active":
        pid = load_json(pidf).get("pid")
        if not pid:
            return False
        try:
            r = os.waitpid(pid, os.WNOHANG)
            return r == (0, 0)
        except ChildProcessError:
            try:
                os.kill(pid, 0)
                return True
            except OSError:
                return False
    return True


# --- known KRX pools (from the signed miner profile) and a ping to pick the fastest one ---
def pools(prof=None):
    """[(name, fee or None, web, official_only, [(label, url), ...])] from the miner profile."""
    out = []
    for p in (prof or profile()).get("pools", []):
        if isinstance(p, dict) and p.get("name"):
            out.append((p["name"], p.get("fee"), p.get("web", ""), bool(p.get("official_only")),
                        [(s[0], s[1]) for s in p.get("servers", []) if isinstance(s, list) and len(s) == 2]))
    return out


def pool_urls(prof=None):
    return {url for *_, servers in pools(prof) for _, url in servers}


def tcp_ping(url, tries=2, timeout=2.0):
    """Fastest TCP connect time in ms to a stratum URL (stratum+tcp://host:port), or None."""
    u = urllib.parse.urlparse(url)
    try:
        host, port = u.hostname, u.port
    except ValueError:
        return None
    if not host or not port:
        return None
    best = None
    for _ in range(tries):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, port), timeout=timeout):
                ms = (time.perf_counter() - t0) * 1000
        except OSError:
            continue
        best = ms if best is None else min(best, ms)
    return best


def ping_pools(prof=None, pinger=None):
    """{url: ms | None} for every listed pool server, measured in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    urls = sorted(pool_urls(prof))
    with ThreadPoolExecutor(max_workers=12) as ex:
        return dict(zip(urls, ex.map(pinger or tcp_ping, urls)))
