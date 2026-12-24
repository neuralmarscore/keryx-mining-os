"""Shared helpers for Keryx Mining OS: paths, config, miner profile, GitHub releases, safe downloads, signatures."""
import fcntl
import gzip
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from typing import Any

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
NODE_FILE = VAR + "/node.json"                     # version of the node that the miner is connected to (solo)
MINER_HOME = VAR + "/miner-home"                  # HOME of the miner: VAR itself belongs to root
MINER_DIR = OPT + "/miner"
SENTINEL_DIR = OPT + "/sentinel"
SENTINEL_USER = "keryx-dash"                       # Sentinel runs as its own user: it cannot read the miner's escrow key

ESCROW_DIR = VAR + "/miner-state"                 # the miner's escrow key and state (solo): survives miner updates
SIGNING_KEY = ETC + "/release-signing.pub"         # Ed25519 public key that OS updates must be signed with
SHIPPED_KEY = OPT + "/bin/release-signing.pub"    # copy that came with the tools; only used if SIGNING_KEY is missing
SETUP_LOCK = ROOT + "/run/keryx-setup.lock"       # held while the setup page installs, or keryx-firstboot the driver
UPDATE_LOCK = ROOT + "/run/keryx-update.lock"     # held while keryx-update installs. /run belongs to root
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


def try_lock(path):
    """The open file that holds the lock (until it is closed), or None if another process has it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def write_file(path, data, mode=0o644, owner=None):
    """Replace a file (text or bytes) in one step. Root also writes in folders of other users: the new file therefore has a name nobody
    can guess, and mode and owner ((user, group) names) are set through the open file, so no link can lead elsewhere."""
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())
            if owner and not ROOT and os.geteuid() == 0:
                shutil.chown(f.fileno(), *owner)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        os.remove(tmp)
        raise


def save_json(path, data, mode=0o644, owner=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_file(path, json.dumps(data, indent=2), mode, owner)


def update_json(path, **changes):
    """Change these values in a JSON file, the others stay."""
    save_json(path, {**load_json(path), **changes})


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
FIRST_CONTACT_TIME = 1798290000      # 2026-12-26 13:00 UTC, an hour before the expected time

# Smallest to biggest tier: (name, VRAM in MiB from which the official miner gives a card this tier, download in GB,
# folder in the models directory). VRAM from pom_tier_ladder() and folders from models.rs in keryx-miner v0.6.5,
# sizes from huggingface.co/datasets/Keryx-Labs/models (Dec 2026).
TIER_MODELS = [
    ("very-light", 7_000, 4.5, "Kev-4B"), ("light", 11_000, 9.5, "GLiDE-9B-Q8_0"),
    ("default", 15_000, 12.4, "Gemma-4-26B-A4B-IQ3_M"), ("high", 22_000, 16.5, "Cerno-27B"),
    ("very-high", 28_000, 23.8, "Inkling-2-Mini-Q6_K"), ("ultra", 44_000, 60.0, "Qwen4-35B-A3B"),
    ("very-ultra", 76_000, 70.8, "Ling-3.2-air"), ("max", 93_000, 96.9, "GLM-5.3-Flash"),
    ("very-max", 135_000, 249.0, "DeepSeek-V4.1-Flash-1214"),
]
TIER_RAM_GB = {"ultra": 24, "very-max": 120}     # these two also read tables from system RAM (keryx-miner README)
SYSTEM_RAM_GB = 4                                # what the system itself needs next to them
SPACE_MARGIN_GB = 3   # logs and the next miner update next to the models, unless the profile says otherwise ("update_gb")
TIER_MODELS_OF = "0.6.5"   # the miner release the table above was made from; a later one may use other models
OTHER_MODELS = {      # models that release also knows but does not use for a tier above (older or not chosen)
    "Qwen3.5-9B-abliterated", "GLM-4-9B-0414", "Qwen3.6-27B", "Qwen3.8-27B", "Kimi-Linear-48B", "Gemma-4-12B-abliterated",
    "Gemma-4-26B-A4B", "Inkling-2-Mini", "Qwen3.8-27B-TURBO-Q8_0", "DeepSeek-V4.1-Flash",
}
# Tiers that use another model until First Contact (H18_LINEUP in models.rs, "ultra" mines the model of the 32 GB tier until then).
# A miner that is ready for the upgrade wants both on the disk and does not mine without them.
MODELS_BEFORE = {
    "default": (13.9, "Gemma-4-26B-A4B"), "high": (19.1, "Inkling-2-Mini"), "very-high": (29.8, "Qwen3.8-27B-TURBO-Q8_0"),
    "ultra": (29.8, "Qwen3.8-27B-TURBO-Q8_0"), "very-max": (249.0, "DeepSeek-V4.1-Flash"),
}
FIRST_CONTACT_DAA = 189_350_000
DAA_MARGIN = 864_000  # in pool mode the official miner wants the old models for about a day longer (PUBLIC_API_DAA_MARGIN)
NETWORK_API = "https://keryx-labs.com/api/v1/info"     # the official miner asks the same address
NETWORK_FILE = VAR + "/network.json"
_NETWORK = {"over": False}


def upgrade_over():
    """True once the network is so far past First Contact that no miner wants the models from before it any more."""
    return _NETWORK["over"] or bool(load_json(NETWORK_FILE).get("first_contact_over"))


def look_at_network():
    """Ask how far the network is, and remember when the upgrade is over. Without an answer nothing changes: the
    miner does not know it either then, and wants both models."""
    if upgrade_over():
        return True
    try:
        fake = os.environ.get("KERYX_TEST_NETWORK")
        if fake is None and ROOT:                  # tests never ask the real network
            return False
        if fake is None:
            with urllib.request.urlopen(urllib.request.Request(NETWORK_API, headers={"User-Agent": UA["User-Agent"]}), timeout=8) as r:
                fake = r.read(100_000).decode()
        d = json.loads(fake)
        if d.get("network") != "keryx-mainnet" or int(d["last_daa_score"]) < FIRST_CONTACT_DAA + DAA_MARGIN:
            return False
    except Exception as e:
        log(f"the height of the network is not known: {e}")
        return False
    _NETWORK["over"] = True
    try:
        save_json(NETWORK_FILE, {"first_contact_over": True})
    except OSError:                                # the miner user may not write there, root does it later
        pass
    return True


def state():
    return load_json(STATE_FILE)


def setup_done():
    """The setup is only finished once a wallet is set AND a miner is installed. If the install broke off (no network,
    power cut), the rig stays in setup, so the owner can simply try again from the phone."""
    return bool(rig().get("wallet")) and bool(state().get("miner_version"))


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


SMI_KEEP = 2           # seconds: the status screen needs the same answer several times in a row
_SMI: dict = {}        # {query: (time, answer)}


def _smi(query):
    """What nvidia-smi answers to a query, one line per card, "" if it does not work."""
    t, out = _SMI.get(query, (0, ""))
    if out and time.monotonic() - t < SMI_KEEP:
        return out
    try:
        p = subprocess.run(["nvidia-smi", "--query-gpu=" + query, "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return ""
    if p.returncode == 0:
        _SMI[query] = (time.monotonic(), p.stdout)
    return p.stdout


def gpus():
    """[(name, compute_cap float, driver major int)] from nvidia-smi; [] if there is none."""
    fake = os.environ.get("KERYX_TEST_GPUS")      # tests: "RTX 3070,8.6,595;GTX 1080,6.1,595"
    if fake is not None:
        return [(n, float(c), int(d)) for n, c, d in (g.split(",") for g in fake.split(";") if g)]
    res = []
    for line in _smi("name,compute_cap,driver_version").strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 3:
            try:
                res.append((parts[0], float(parts[1]), int(parts[2].split(".")[0])))
            except ValueError:
                pass
    return res


def gpu_vram():
    """Memory of every NVIDIA card in MiB; [] if there is none."""
    fake = os.environ.get("KERYX_TEST_VRAM")      # tests: "8192,24564"
    if fake is not None:
        return [int(v) for v in fake.split(",") if v]
    return [int(v) for v in _smi("memory.total").split() if v.isdigit()]


def ram_gb():
    """All system memory in GB."""
    fake = os.environ.get("KERYX_TEST_RAM_GB")
    if fake is not None:
        return float(fake)
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9


def _cards(rigcfg):
    """VRAM of the cards the miner uses (all, or the ones picked with "devices" in the rig settings)."""
    cards = gpu_vram()
    picked = {int(d) for d in str(rigcfg.get("devices") or "").split(",") if d.strip().isdigit()}
    return [mib for i, mib in enumerate(cards) if not picked or i in picked]


def _models_for(cards, top):
    """The entries of TIER_MODELS these cards mine with tier `top`. Like in the miner it is a ceiling: every card gets
    the biggest tier up to it that it can hold, and cards with the same tier share one model."""
    allowed = TIER_MODELS[:[t[0] for t in TIER_MODELS].index(top) + 1]
    used = {}
    for mib in cards:
        fits = [t for t in allowed if mib >= t[1]]
        if fits:
            used[fits[-1][0]] = fits[-1]
    return list(used.values())


def folder_gb(folder):
    size = 0
    for path, _, files in os.walk(folder):
        for f in files:
            try:
                size += os.path.getsize(os.path.join(path, f))
            except OSError:
                pass
    return size / 1e9


def _new_models_gb():
    """GB of downloaded models that are not in our lists, if the installed miner is newer than these. Only that miner
    can have fetched them, so they stand in for models of the table: else a rig whose disk is filled by the new
    models would seem to have no space for "its" model and drop to a smaller tier."""
    st = state()
    if st.get("miner_kind", "official") != "official" or vtuple(st.get("miner_version") or "") <= vtuple(TIER_MODELS_OF):
        return 0.0
    known = OTHER_MODELS | {t[3] for t in TIER_MODELS}
    try:
        return sum(folder_gb(e.path) for e in os.scandir(MODELS) if e.is_dir() and e.name not in known)
    except OSError:
        return 0.0


def _with_old(models):
    """These models and, until First Contact is over, the ones their tiers use before it."""
    out = list(models)
    for name, vram, _, _ in models if not upgrade_over() else []:
        gb, folder = MODELS_BEFORE.get(name, (0, ""))
        if folder and folder not in [t[3] for t in out]:
            out.append((name, vram, gb, folder))
    return out


def _removed_models():
    names = load_json(MODELS + "/.keryx-removed.json").get("removed")
    return names if isinstance(names, list) else []


def _spare_models(needed):
    """{path: GB} of downloaded models that this rig does not need. Only folders of the miner's own model lists, never
    something else that lies there. One that came back after make_room() removed it is wanted by the miner after all
    (a later release may use it again), so it stays: else it would be downloaded and deleted over and over."""
    keep = {t[3] for t in needed} | set(_removed_models())
    try:
        return {e.path: folder_gb(e.path) for e in os.scandir(MODELS)
                if e.is_dir(follow_symlinks=False) and e.name not in keep and e.name in OTHER_MODELS | {t[3] for t in TIER_MODELS}}
    except OSError:
        return {}


def make_room(rigcfg):
    """Just before the miner starts: delete models it does not need, but only if the ones it needs would not fit
    otherwise, and only as many as necessary."""
    if not gpu_vram() or _tier_in_extra_args(rigcfg):       # what it needs is not known
        return
    needed = _with_old(setup_models(rigcfg, models_free_gb()))
    todo, free, spare = _missing_gb(needed), models_free_gb(), _spare_models(needed)
    if not todo or todo + 1 <= free or todo + 1 > free + sum(spare.values()):
        return
    before = {folder for _, folder in MODELS_BEFORE.values()}
    for path in sorted(spare, key=lambda p: (os.path.basename(p) not in before, -spare[p])):
        name = os.path.basename(path)
        log(f"deleting the AI model {name} ({spare[path]:.1f} GB): this rig does not need it, and the space is needed for another one")
        save_json(MODELS + "/.keryx-removed.json", {"removed": sorted({*_removed_models(), name})})
        shutil.rmtree(path)
        free += spare[path]
        if todo + 1 <= free:
            return


def _missing_gb(models):
    """GB still to download for these models."""
    todo = 0.0
    for _, _, gb, folder in models:
        left = gb - folder_gb(os.path.join(MODELS, folder))
        todo += left if left > gb * 0.03 else 0     # the sizes above are rounded: a complete model needs nothing more
    left = todo - _new_models_gb() if todo else 0.0
    return left if left > todo * 0.03 else 0.0


class _Download:
    """A big file on the model mirror, read from front to back. Goes on where it was if the connection breaks."""
    RETRIES, PAUSE = 6, 10

    def __init__(self, url, size):
        self.url, self.size, self.pos, self.fails = url, size, 0, 0
        self.r: Any = None

    def _open(self):
        req = urllib.request.Request(self.url, headers={"User-Agent": UA["User-Agent"], "Range": f"bytes={self.pos}-"})
        self.r = urllib.request.urlopen(req, timeout=60)
        u = urllib.parse.urlparse(self.r.geturl())
        if (u.scheme, u.hostname) != ("https", "huggingface.co") and not (u.scheme == "https" and (u.hostname or "").endswith(".hf.co")):
            _check_host(self.r.geturl())
        total = str(self.r.headers.get("Content-Range")).rpartition("/")[2]
        if self.r.status != 206 or total != str(self.size):
            raise RuntimeError(f"{self.url} is not the file that was expected")

    def read(self, n):
        """1 to n bytes, b"" at the end."""
        while self.pos < self.size:
            try:
                if not self.r:
                    self._open()
                data = self.r.read(min(n, self.size - self.pos))
                if not data:
                    raise OSError("the connection was closed")
                self.pos, self.fails = self.pos + len(data), 0
                return data
            except (OSError, http.client.HTTPException) as e:
                self.close()
                self.fails += 1
                if self.fails >= self.RETRIES:
                    raise
                log(f"download interrupted ({e}), going on in {self.PAUSE} seconds")
                time.sleep(self.PAUSE)
        return b""

    def exactly(self, n):
        out = b""
        while len(out) < n:
            data = self.read(n - len(out))
            if not data:
                raise RuntimeError(f"{self.url} ends too early")
            out += data
        return out

    def seek(self, pos):
        if pos != self.pos:
            self.close()
            self.pos = pos

    def close(self):
        if self.r:
            self.r.close()
        self.r = None


def _files_in_zip(d):
    """[(start, size, name)] of the files in a zip on the mirror. They are stored there without compression, so a file
    can be read, and a broken download continued, without the whole archive."""
    out: list[tuple[int, int, str]] = []
    while True:
        head = d.exactly(4)
        if head != b"PK\3\4":                       # the list of contents follows
            return out
        flags, method, _, _, _, packed, size, n_name, n_extra = struct.unpack("<2x2H2H3I2H", d.exactly(26))
        name, extra = d.exactly(n_name).decode("utf-8", "replace"), d.exactly(n_extra)
        while len(extra) >= 4:
            kind, n = struct.unpack("<2H", extra[:4])
            if kind == 1 and size == 0xFFFFFFFF and n >= 8:                   # zip64
                size = packed = struct.unpack("<Q", extra[4:12])[0]
            extra = extra[4 + n:]
        if flags & 9 or method or packed != size:
            raise RuntimeError(f"{d.url} is packed in a way that is not supported")
        out.append((d.pos, size, os.path.basename(name)))
        d.seek(d.pos + size)


def _fetch_model_file(url, f, folder):
    """One file of the mirror (a zip or the model itself) into the folder of the model."""
    d = _Download(url + f["file"], f["size"])
    try:
        parts = _files_in_zip(d) if f["file"].endswith(".zip") else [(0, f["size"], os.path.basename(f["file"]))]
        parts = [(start, size, os.path.join(folder, name)) for start, size, name in parts if re.fullmatch(r"[\w-][\w.-]*\.gguf", name)]
        if not parts:
            raise RuntimeError(f"{d.url} has no model in it")
        if all(os.path.isfile(path) and os.path.getsize(path) == size for _, size, path in parts):
            return                                 # complete: the miner checks it itself before it uses it
        os.makedirs(folder, exist_ok=True)
        sha, told, name = hashlib.sha256(), time.monotonic(), os.path.basename(folder)
        log(f"downloading the AI model {name} ({f['size'] / 1e9:.1f} GB) from {urllib.parse.urlparse(url).hostname}")
        d.seek(0)
        for start, size, path in parts:
            while d.pos < start:
                sha.update(d.read(min(start - d.pos, 1 << 20)))
            with open(path, "ab+") as out:         # goes on with what is there, also if the miner has downloaded that
                if out.tell() > size:
                    out.truncate(0)
                out.seek(0)
                for data in iter(lambda: out.read(1 << 20), b""):
                    sha.update(data)
                d.seek(start + out.tell())
                while d.pos < start + size:
                    data = d.read(min(start + size - d.pos, 1 << 20))
                    out.write(data)
                    sha.update(data)
                    if time.monotonic() - told > 60:
                        told = time.monotonic()
                        log(f"AI model {name}: {100 * d.pos // d.size} %")
        for data in iter(lambda: d.read(1 << 20), b""):
            sha.update(data)
        if sha.hexdigest() != f["sha256"]:
            for _, _, path in parts:
                os.remove(path)
            raise RuntimeError(f"checksum mismatch for the AI model {name}")
        log(f"AI model {name}: checksum OK")
    finally:
        d.close()


def fetch_models(rigcfg):
    """Just before the miner starts: download the models it needs from the mirror of the miner's makers. The miner would
    get them itself, but only from one server, which does not always answer. What is missing after this is left to it."""
    m, st = miner_profile(rigcfg=rigcfg)[1], state()
    url, known = m.get("models_url"), m.get("models") or {}
    if ROOT:                                       # tests never download from the real mirror
        url = os.environ.get("KERYX_TEST_MODELS_URL")
    # a later miner may use other models. Which ones it wants is also not known with a tier in the extra arguments
    if not url or vtuple(st.get("miner_version") or "") != vtuple(TIER_MODELS_OF) or _tier_in_extra_args(rigcfg) or not _cards(rigcfg) \
            or ((rigcfg.get("tier") or "auto") == "auto" and not auto_tier(rigcfg)):
        return
    needed = _with_old(setup_models(rigcfg, models_free_gb()))
    if _missing_gb(needed) + 1 > models_free_gb():
        return                                     # see rig_note()
    for _, _, _, name in needed:
        folder = os.path.join(MODELS, name)
        if not os.path.exists(folder + "/.ok"):    # the miner's mark: complete and checked
            for f in known.get(name, []):
                _fetch_model_file(url, f, folder)


def auto_tier(rigcfg, free_gb=None):
    """The tier for "auto": the biggest one that the cards, the system memory and the free space allow. None if no card
    is known or nothing fits. The official miner has no auto mode (without a tier flag it stops at the 16 GB tier), it
    does not check memory or space, and it does not mine at all if a model cannot be loaded or stored."""
    cards = _cards(rigcfg)
    free = models_free_gb() if free_gb is None else free_gb
    # a tier that also leaves space for miner updates is better: a rig that cannot update stops at the next upgrade
    for margin in (update_gb(rigcfg), 1):
        for name, vram, _, _ in reversed(TIER_MODELS):
            if not any(mib >= vram for mib in cards):
                continue
            models = _models_for(cards, name)
            if any(t[0] in TIER_RAM_GB and ram_gb() < TIER_RAM_GB[t[0]] + SYSTEM_RAM_GB for t in models):
                continue
            needed = _with_old(models)
            todo = _missing_gb(needed)
            if todo and todo + margin > free + sum(_spare_models(needed).values()):       # see make_room()
                continue
            return name
    return None


def _tier_in_extra_args(rigcfg):
    """Picked by hand there: the miner refuses two tier flags, and only it knows which models it will want."""
    own = {"--" + t[0] for t in TIER_MODELS} | {"--force-model", "--tier"}
    return any(a.split("=")[0] in own for a in str(rigcfg.get("extra_args") or "").split())


def tier_args(rigcfg, miner):
    """The miner's flags for the tier of this rig."""
    flags = miner.get("tier_flags") or {}
    tier = rigcfg.get("tier") or "auto"
    if tier == "auto":
        if _tier_in_extra_args(rigcfg):
            return []
        tier = auto_tier(rigcfg) or "auto"
    return list(flags.get(tier, []))


def setup_models(rigcfg, free_gb=float("inf")):
    """The models this rig should get if space is no problem, or with that much free space. Without a known card: the
    smallest one, so nobody is warned for nothing."""
    tier = rigcfg.get("tier") or "auto"
    if tier == "auto":
        # Suprnova's miner has an auto mode of its own, which only looks at the cards
        tier = auto_tier(rigcfg, free_gb if "tier_flags" in miner_profile(rigcfg=rigcfg)[1] else float("inf"))
    return (_models_for(_cards(rigcfg), tier) if tier else []) or TIER_MODELS[:1]


def models_free_gb():
    """Free GB where the AI models are stored now."""
    path = MODELS
    while not os.path.isdir(path):
        path = os.path.dirname(path)
    return shutil.disk_usage(path).free / 1e9


def models_disk_problem():
    """"" unless the AI models have their own disk (a line in /etc/fstab, see keryx-data-disk) that is not mounted. The
    miner would then download all models again, onto the USB stick."""
    try:
        with open(ROOT + "/etc/fstab", encoding="utf-8") as f:
            mounts = [line.split()[1] for line in f if not line.lstrip().startswith("#") and len(line.split()) > 1]
    except OSError:
        return ""
    folder = MODELS[len(ROOT):]
    if folder not in mounts or os.path.ismount(MODELS):
        return ""
    return (f"The disk for the AI models is not there. Check its cable and restart the rig. To go on without it, delete the line "
            f"with {folder} in /etc/fstab.")


def space_problem(rigcfg, disk_bytes=None):
    """"" if the AI models fit, else a sentence for the user. disk_bytes: size of a spare disk that will be erased."""
    models = setup_models(rigcfg)
    needed, margin = _with_old(models), SPACE_MARGIN_GB if disk_bytes else update_gb(rigcfg)
    if disk_bytes:
        need, free = sum(t[2] for t in needed), disk_bytes * 0.93 / 1e9     # ext4 keeps about 7 % for itself
    else:
        need, free = _missing_gb(needed), models_free_gb() + sum(_spare_models(needed).values())
    if not need or free >= need + margin:
        return ""
    return (f"Not enough space for the AI models: about {need + margin:.0f} GB needed, {free:.0f} GB free."
            + (" Until about a day after the First Contact upgrade (26 December 2026) the miner needs two models for this tier."
               if len(needed) > len(models) else ""))


def update_gb(rigcfg):
    """GB to keep free next to the models, so that the next miner release can be downloaded and unpacked."""
    if os.path.ismount(MODELS):                    # their own disk: the miner is not on it
        return 1
    prof = profile()
    m = miner_profile(prof, rigcfg)[1]
    return m.get("update_gb_" + miner_line(prof, rigcfg)) or m.get("update_gb") or SPACE_MARGIN_GB


OLD_CARD = 7.5        # compute capability: GTX 10, Titan V, Tesla P and V are below. Their last NVIDIA driver is the 580.


def driver_problem(kind, version="", prof=None):
    """"" unless this miner release refuses the NVIDIA driver of the rig, else a sentence for the user. The miner itself
    only tells it in its log, after it has downloaded its models."""
    m = ((prof if prof is not None else profile()).get("miners") or {}).get(kind) or {}
    need = int(m.get("refuses_driver_below", 0))
    if version and vtuple(version) < vtuple(m.get("refuses_driver_since", "")):
        return ""
    bad = [(n, c, d) for n, c, d in gpus() if d < need]
    if not bad:
        return ""
    old = sorted({n for n, c, _ in bad if c < OLD_CARD})
    if old:
        return (f"The official miner needs NVIDIA driver {need} or newer, which does not exist for {', '.join(old)}. Choose the Suprnova "
                "miner (sudo keryx-setup && sudo keryx-update install), or remove the older cards.")
    return (f"The official miner needs NVIDIA driver {need} or newer, this rig has {bad[0][2]}. Update it: "
            "sudo apt update && sudo ubuntu-drivers install && sudo reboot")


def best_miner(prof=None):
    """The miner to recommend: the default one, unless there is no driver for these cards that it accepts."""
    prof = prof if prof is not None else profile()
    default = prof.get("default_miner")
    if driver_problem(default, prof=prof) and any(c < OLD_CARD for _, c, _ in gpus()):
        return next((v for v in prof.get("miners", {}) if not driver_problem(v, prof=prof)), default)
    return default


def driver_restart_needed():
    """True if the NVIDIA driver was updated while the old one is still loaded. Nothing can use the cards then until a restart."""
    if ROOT or os.environ.get("KERYX_TEST_GPUS") is not None:
        return os.environ.get("KERYX_TEST_MISMATCH") == "1"
    try:
        p = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return p.returncode != 0 and "version mismatch" in (p.stdout + p.stderr).lower()


LOCAL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the miner API is local: never via a proxy


def miner_stats():
    """What the running miner reports about itself, None if it does not answer."""
    try:
        api = miner_profile()[1].get("api") or "http://127.0.0.1:4067/stats"
        with LOCAL_HTTP.open(api, timeout=3) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def hashrate_of(stats):
    """Total hashrate in H/s from the miner's stats (official or Suprnova/mmpOS format), None if unknown."""
    if not isinstance(stats, dict):
        return None
    if isinstance(stats.get("total_hashrate_hs"), (int, float)):
        return float(stats["total_hashrate_hs"])
    if isinstance(stats.get("hash"), list):
        try:
            return sum(float(h or 0) for h in stats["hash"])
        except (TypeError, ValueError):
            return None
    for key in ("hashrate", "total_hashrate", "hs"):
        if isinstance(stats.get(key), (int, float)):
            return float(stats[key])
    return None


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


class Slots:
    """Counts the open connections of a server, so that many silent ones cannot use up the rig."""

    def __init__(self, total, per_ip):
        self.total, self.per_ip = total, per_ip
        self.open, self.lock = {}, threading.Lock()

    def take(self, ip):
        with self.lock:
            if self.open.get(ip, 0) >= self.per_ip or sum(self.open.values()) >= self.total:
                return False
            self.open[ip] = self.open.get(ip, 0) + 1
            return True

    def give_back(self, ip):
        with self.lock:
            self.open[ip] -= 1
            if not self.open[ip]:
                del self.open[ip]


def port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# --- wallet address and solo authorisation ---
_CHARS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_P = 2 ** 256 - 2 ** 32 - 977                       # the curve secp256k1
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
      0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def wallet_key(addr):
    """(version, key) of a Keryx address, None if it is not one. The address ends with a checksum, so a wrong, missing
    or swapped letter is noticed. Version 0: normal wallet, 1: ECDSA wallet, 8: script (e.g. multisig)."""
    m = re.fullmatch(rf"keryx:([{_CHARS}]{{20,90}})", str(addr))
    if not m:
        return None
    data = [_CHARS.index(c) for c in m[1]]
    c = 1
    for d in [ord(ch) & 31 for ch in "keryx"] + [0] + data:
        top = c >> 35
        c = ((c & 0x07FFFFFFFF) << 5) ^ d
        for i, g in enumerate((0x98F2BC8E61, 0x79B76D99E2, 0xF33E5FB3C4, 0xAE2EABE2A8, 0x1E4F43E470)):
            if top >> i & 1:
                c ^= g
    if c != 1:
        return None
    bits = 5 * (len(data) - 8)
    num = 0
    for d in data[:-8]:
        num = num << 5 | d
    if num & ((1 << bits % 8) - 1):                 # the bits that fill up the last letter are zero
        return None
    raw = (num >> bits % 8).to_bytes(bits // 8, "big")
    return (raw[0], raw[1:]) if raw and {0: 33, 1: 34, 8: 33}.get(raw[0]) == len(raw) else None


def _add(a, b):
    if a is None or b is None:
        return a or b
    if a[0] == b[0]:
        if (a[1] + b[1]) % _P == 0:
            return None
        s = 3 * a[0] * a[0] * pow(2 * a[1], -1, _P)
    else:
        s = (b[1] - a[1]) * pow(b[0] - a[0], -1, _P)
    x = (s * s - a[0] - b[0]) % _P
    return x, (s * (a[0] - x) - a[1]) % _P


def _mul(point, n):
    out = None
    while n:
        if n & 1:
            out = _add(out, point)
        point, n = _add(point, point), n >> 1
    return out


def _schnorr_ok(pub, msg, sig):
    """BIP340 signature check, the one the miner and the node use. Only public values: it needs no secrecy."""
    x, r, s = int.from_bytes(pub, "big"), int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
    y = pow(x ** 3 + 7, (_P + 1) // 4, _P)
    if x >= _P or r >= _P or s >= _N or (y * y - x ** 3 - 7) % _P:
        return False
    y = y if y % 2 == 0 else _P - y
    tag = hashlib.sha256(b"BIP0340/challenge").digest()
    e = int.from_bytes(hashlib.sha256(tag + tag + sig[:32] + pub + msg).digest(), "big") % _N
    p = _add(_mul(_G, s), _mul((x, y), _N - e))
    return p is not None and p[1] % 2 == 0 and p[0] == r


def _to_miner_user(path):
    """path: a folder in VAR, or an open file. Never the name of a file in a folder of the miner: it could be swapped."""
    if not ROOT and os.geteuid() == 0:
        shutil.chown(path, "keryx", "keryx")


def escrow_pubkey():
    """The public half of this rig's escrow key (hex), which the owner's wallet has to authorise for solo mining. The
    miner would make the key at its first start, but does not start without the authorisation: so it is made here, in
    the miner's format. A key that is there is never replaced, rewards may be locked to it."""
    path = os.path.join(ESCROW_DIR, "escrow.key")
    if not os.path.lexists(path):
        if not os.path.isdir(ESCROW_DIR):
            os.makedirs(ESCROW_DIR, mode=0o700)
            _to_miner_user(ESCROW_DIR)
        fd, tmp = tempfile.mkstemp(prefix=".escrow-", dir=ESCROW_DIR)      # mode 600
        try:
            with os.fdopen(fd, "w") as f:
                f.write(f"{secrets.randbelow(_N - 1) + 1:064x}")
                f.flush()
                _to_miner_user(f.fileno())
                os.fsync(f.fileno())
            os.link(tmp, path, follow_symlinks=False)       # fails if somebody else made one meanwhile
        except FileExistsError:
            pass
        finally:
            os.remove(tmp)
    with open(path, encoding="utf-8") as f:
        key = f.read().strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", key) or not 0 < int(key, 16) < _N:
        raise ValueError(f"the escrow key {path} is damaged. Restore it from a backup, do not delete it.")
    return f"{_mul(_G, int(key, 16))[0]:064x}"


def read_cert(text):
    """The code from what was pasted: the wallet may put the option name in front, and lines may be broken. "" if none."""
    m = re.search(r"(?:^|[^0-9a-f])([0-9a-f]{128})$", "".join(str(text).lower().split()))
    return m[1] if m else ""


def cert_problem(wallet, cert):
    """"" if `cert` is the wallet's authorisation for this rig (the same check as in the miner and the node)."""
    if not cert:
        return "This rig still has to be authorised for solo mining."
    try:
        pub = bytes.fromhex(escrow_pubkey())
    except (OSError, ValueError) as e:
        return f"Not authorised: {e}"
    version, key = wallet_key(wallet) or (None, b"")
    msg = hashlib.blake2b(b"KeryxEscrowDelegationV1" + pub, digest_size=32).digest()
    if version == 0 and re.fullmatch(r"[0-9a-f]{128}", cert) and _schnorr_ok(key, msg, bytes.fromhex(cert)):
        return ""
    return "Not authorised: this code does not belong to this wallet address and this rig."


def saved_cert():
    try:
        with open(os.path.join(ESCROW_DIR, "escrow.cert"), encoding="utf-8") as f:
            return read_cert(f.read())
    except (OSError, ValueError):
        return ""


def save_cert(cert):
    write_file(os.path.join(ESCROW_DIR, "escrow.cert"), cert, 0o600, ("keryx", "keryx"))


def escrow_args(rigcfg):
    """(code given by hand in the extra arguments or None, True if the escrow files are set by hand there)."""
    a = str(rigcfg.get("extra_args") or "").split()
    code = next((x.split("=", 1)[1] if "=" in x else "".join(a[i + 1:i + 2])
                 for i, x in enumerate(a) if x.split("=")[0] == "--escrow-cert"), None)
    return code, any(x.startswith("--escrow-") and x.split("=")[0] != "--escrow-cert" for x in a)


def solo_args(rigcfg, miner):
    """Solo only: where the miner keeps its escrow files, so that a miner update does not lose them."""
    return [] if rigcfg.get("mode") == "pool" or escrow_args(rigcfg)[1] else list(miner.get("solo_args") or [])


def solo_problem(rigcfg):
    """Why this rig cannot mine solo yet, else "". Both miners stop at once without a valid authorisation."""
    code, by_hand = escrow_args(rigcfg)
    if rigcfg.get("mode") == "pool" or by_hand:
        return ""
    wallet = rigcfg.get("wallet")
    try:
        if wallet_key(wallet) == (0, bytes.fromhex(escrow_pubkey())):
            return ""                               # mines to its own escrow key: the miner signs for itself
    except (OSError, ValueError):
        pass
    return cert_problem(wallet, saved_cert() if code is None else code.lower())


def start_problem():
    """Why the miner of this rig cannot start although it is installed, else "". Looked up when it is shown, never
    saved: it is gone as soon as the owner has fixed it."""
    cfg = rig()
    if not cfg.get("wallet"):                       # not set up yet (or not root: the settings cannot be read)
        return ""
    disk = models_disk_problem()
    if disk:
        return disk
    problem = solo_problem(cfg)
    if problem:
        return problem + " Run: sudo keryx-setup && sudo systemctl restart keryx-miner"
    st = state()
    return driver_problem(miner_kind(rigcfg=cfg, st=st), st["miner_version"]) if st.get("miner_version") else ""


def node_is_here(rigcfg):
    """True if the node of this rig runs on the rig itself."""
    return rigcfg.get("node_host") in ("127.0.0.1", "localhost", "::1")


def _varint(data, i):
    n = shift = 0
    while True:
        n, shift, i = n | (data[i] & 0x7F) << shift, shift + 7, i + 1
        if not data[i - 1] & 0x80:
            return n, i


def _fields(data):
    """{number: value} of a protobuf message."""
    out, i = {}, 0
    while i < len(data):
        key, i = _varint(data, i)
        if key & 7 == 0:
            out[key >> 3], i = _varint(data, i)
        else:
            n, i = {1: (8, i), 5: (4, i)}.get(key & 7) or _varint(data, i)
            out[key >> 3], i = data[i:i + n], i + n
    return out


def node_sync(server, timeout=5):
    """(True if the node has caught up with the network, height it has reached), or None if it does not tell. Asks the
    node on the address the miner uses, over gRPC (HTTP/2): one fixed request, for which Python has no library here."""
    u = urllib.parse.urlparse(server)
    if u.scheme != "grpc" or not u.hostname:
        return None

    def frame(kind, flags, stream, data=b""):
        return struct.pack(">I", len(data))[1:] + struct.pack(">BBI", kind, flags, stream) + data

    end = time.monotonic() + timeout
    try:
        with socket.create_connection((u.hostname, u.port or 22110), timeout=timeout) as s, s.makefile("rb") as f:
            head = b"".join(b"\0" + bytes([len(a)]) + a.encode() + bytes([len(b)]) + b.encode() for a, b in (
                (":method", "POST"), (":scheme", "http"), (":path", "/protowire.RPC/MessageStream"), (":authority", "node"),
                ("content-type", "application/grpc"), ("te", "trailers")))
            ask = b"\xa2\x44\0"                    # field 1092, empty: getServerInfoRequest
            s.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + frame(4, 0, 0) + frame(1, 4, 1, head)
                      + frame(0, 0, 1, b"\0" + struct.pack(">I", len(ask)) + ask))
            got = b""
            while time.monotonic() < end:
                s.settimeout(max(0.1, end - time.monotonic()))
                size, kind, flags, stream = struct.unpack(">I", b"\0" + f.read(3))[0], *struct.unpack(">BBI", f.read(6))
                data = f.read(size)
                if kind == 4 and not flags & 1:    # settings
                    s.sendall(frame(4, 1, 0))
                elif kind == 6 and not flags & 1:  # ping
                    s.sendall(frame(6, 1, 0, data))
                elif kind in (3, 7) or (kind == 1 and flags & 1):                 # refused
                    return None
                elif kind == 0 and stream == 1:
                    got += data[1:len(data) - data[0]] if flags & 8 else data
                    if len(got) >= 5 and len(got) >= 5 + struct.unpack(">I", got[1:5])[0]:
                        info = _fields(_fields(got[5:5 + struct.unpack(">I", got[1:5])[0]])[1093])
                        return None if 1000 in info else (bool(info.get(6)), int(info.get(7, 0)))
    except (OSError, ValueError, LookupError, TypeError, struct.error):
        pass
    return None


def waits_for_node(rigcfg):
    """Solo mining: whether the miner should not start before the node has caught up with the network. It takes the
    height of the node for that of the network: from one that has just begun it would download models for years ago."""
    return rigcfg.get("mode") == "solo" and "--mine-when-not-synced" not in str(rigcfg.get("extra_args") or "").split()


def preparing():
    """True while the start script still waits for something or downloads the AI models: the service runs, the miner not yet."""
    if os.environ.get("KERYX_TEST_NO_SYSTEMD") == "1":
        pid = load_json(VAR + "/test-miner.pid").get("pid")
    else:
        pid = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", "keryx-miner"], capture_output=True, text=True).stdout.strip()
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            return any(os.path.basename(a) == b"keryx-miner-run" for a in f.read().split(b"\0"))
    except (OSError, TypeError, ValueError):
        return False


def preparing_note():
    """What the start script is waiting for, else ""."""
    if not preparing():
        return ""
    cfg = rig()
    sync = node_sync(cfg.get("server") or "", 3) if waits_for_node(cfg) else None
    if sync and not sync[0]:
        return "The Keryx node is still catching up with the network. The miner starts by itself when it is done, this can take hours."
    return "The miner is being prepared. If its AI model is not there yet, it is downloaded first, which can take hours."


class NodeWatch:
    """Solo mining: the version of the node, which both miners write to their log when they connect. The log is packed
    away every day while a miner runs for weeks, so keryx-control looks at the new lines once a minute and the last
    version is kept in NODE_FILE."""

    def __init__(self):
        self.pos, self.version = 0, load_json(NODE_FILE).get("version")

    def _read(self, f):
        """Up to the last complete line. Returns the number of bytes read."""
        n = 0
        while True:
            line = f.readline(65536)
            if not line or (not line.endswith(b"\n") and len(line) < 65536):
                return n
            n += len(line)
            if line.startswith(b"[keryx-os] starting "):       # maybe with another node now
                self.version = ""
            m = re.search(rb"Keryxd version: v?(\d{1,5}(?:\.\d{1,5}){1,3})", line)
            if m:
                self.version = m[1].decode()

    def look(self):
        before = self.version
        if self.version is None:                   # the first time ever: the miner may have connected days ago
            for i in range(9, 0, -1):
                for path, opener in ((f"{MINER_LOG}.{i}.gz", gzip.open), (f"{MINER_LOG}.{i}", open)):
                    try:
                        with opener(path, "rb") as f:
                            self._read(f)
                    except (OSError, EOFError):
                        pass
        try:
            with open(MINER_LOG, "rb") as f:
                if os.fstat(f.fileno()).st_size < self.pos:                  # emptied by logrotate
                    self.pos = 0
                f.seek(self.pos)
                self.pos += self._read(f)
        except FileNotFoundError:
            self.pos = 0
        self.version = self.version or ""
        if self.version != before:
            save_json(NODE_FILE, {"version": self.version})


def node_problem():
    """Solo mining with a node that is too old for the network, else ""."""
    version = str(load_json(NODE_FILE).get("version") or "")
    if rig().get("mode") != "solo" or not version or vtuple(version) >= vtuple(MIN_NODE):
        return ""
    return (f"Your Keryx node has version {version}, it must be {MIN_NODE} or newer. Older ones are disconnected from the network at First "
            "Contact (26 December 2026, about 14:00 UTC), and mining with them earns nothing then. Update the node (keryxd).")


def node_note():
    """Solo mining: a newer node is out than the one the miner is connected to, and this rig did not update it."""
    st, cfg = state(), rig()
    have, latest = str(load_json(NODE_FILE).get("version") or ""), str(st.get("node_latest") or "")
    if cfg.get("mode") != "solo" or not have or vtuple(latest) <= vtuple(have):
        return ""
    text = f"Version {latest} of the Keryx node is out, yours is {have}. "
    if not node_is_here(cfg):
        return text + "Update it on its PC. A Linux PC can do that by itself: sudo bash install.sh --node"
    if st.get("node_manual"):
        return text + f"This rig cannot update it: {st['node_manual']}."
    return text + "Update it: sudo keryx-update node"


def rig_note():
    """Something else the owner should know, although the miner may start: shown on the rig's screen and in the status."""
    cfg = rig()
    if not cfg.get("wallet") or not state().get("miner_version"):
        return ""
    if driver_restart_needed():
        return "The NVIDIA driver was updated. Restart the rig, the cards cannot be used before that."
    too_old, newer = node_problem(), node_note()
    if too_old:
        return f"{too_old} {newer}".rstrip()
    waiting = preparing_note()
    if waiting:
        return f"{waiting} {newer}".rstrip()
    if not gpu_vram() or _tier_in_extra_args(cfg):
        return newer
    needed = _with_old(setup_models(cfg, models_free_gb()))
    todo, free = _missing_gb(needed), models_free_gb() + sum(_spare_models(needed).values())
    if todo <= free:
        return newer
    return (f"Not enough space for the AI models: {todo:.0f} GB are missing, {free:.0f} GB are free. The miner does not mine without them. "
            "Use a bigger stick, a separate disk or a smaller tier (sudo keryx-setup).")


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
    if ROOT and "reboot" in args:                  # never from a test
        return False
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
