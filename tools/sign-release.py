#!/usr/bin/env python3
"""Signs a Keryx Mining OS or Node Sentinel release, so rigs and dashboards accept it as an update.
Run it on YOUR computer, never on GitHub.

Works with just Python (git is optional). Once (makes your signing key; keep the .key file and its password safe,
and make a backup):
    pip install cryptography
    python sign-release.py keygen
    -> upload the printed release-signing.pub to the repository folder bin/ (or commit it)

For every release (after the tag exists, e.g. v0.2.0, and VERSION in that tag says 0.2.0):
    python sign-release.py sign v0.2.0
    -> dist/keryx-mining-os-tools-0.2.0.tar.gz and .tar.gz.sig: upload both files to the GitHub release.

And for the USB image of that release (after GitHub has built and attached it, about 20 minutes later):
    python sign-release.py image v0.2.0
    -> dist/keryx-mining-os-0.2.0.img.xz.sha256.sig: upload this file to the same release.
       It downloads the image once to check it. If you built the image yourself, name the file instead:
    python sign-release.py image v0.2.0 keryx-mining-os-0.2.0.img.xz

For every Node Sentinel release (after GitHub has attached the Windows and Linux zips to it, e.g. v0.27.0):
    python sign-release.py sentinel v0.27.0
    -> dist/sentinel-0.27.0/: upload all three files (SHA256SUMS, SHA256SUMS.sig, keryx-node-sentinel-0.27.0.tar.gz)
       to that Sentinel release.

Rigs only install OS and Sentinel updates, and the Sentinel program only updates itself, if they are signed with the
private key that belongs to bin/release-signing.pub.
The private key never goes to GitHub, so a hacked GitHub account alone cannot take over the rigs.
"""
import getpass
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUB = os.path.join(REPO, "bin", "release-signing.pub")
KEY = os.environ.get("KERYX_SIGNING_KEY", os.path.join(os.path.expanduser("~"), ".keryx", "keryx-release-signing.key"))
PUB_COPY = os.path.join(os.path.dirname(KEY), "release-signing.pub")
GITHUB_REPO = "neuralmarscore/keryx-mining-os"
SENTINEL_REPO = "neuralmarscore/keryx-node-sentinel"
SENTINEL_ZIPS = ("KeryxNodeSentinel-windows.zip", "KeryxNodeSentinel-linux.zip")

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
except ImportError:
    sys.exit("Please install the helper package first:  pip install cryptography")


def keygen():
    if os.path.exists(KEY):
        sys.exit(f"There already is a key at {KEY}. Delete it first if you really want a new one "
                 "(rigs that trust the old key will then not accept updates any more).")
    pw = getpass.getpass("New password for the signing key: ")
    if len(pw) < 10 or pw != getpass.getpass("Repeat the password: "):
        sys.exit("Passwords differ or are shorter than 10 characters.")
    k = Ed25519PrivateKey.generate()
    os.makedirs(os.path.dirname(KEY), exist_ok=True)
    with open(KEY, "wb") as f:
        f.write(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.BestAvailableEncryption(pw.encode())))
    try:
        os.chmod(KEY, 0o600)
    except OSError:
        pass
    pub = k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    for path in [PUB_COPY] + ([PUB] if os.path.isdir(os.path.dirname(PUB)) else []):
        with open(path, "wb") as f:
            f.write(pub)
    print(f"Private key (keep secret, make a backup, never upload): {KEY}")
    print(f"Public key (upload this one to the repository folder bin/): {PUB_COPY}")


def _text(tar, member):
    f = tar.extractfile(member)
    if f is None:
        sys.exit(f"{member.name} is not a normal file")
    return f.read().decode()


def _package(tag, ver, out):
    """The tagged source as a .tar.gz: from the local git checkout if there is one, else downloaded from GitHub."""
    try:
        inner = subprocess.run(["git", "-C", REPO, "show", f"{tag}:VERSION"], capture_output=True, text=True)
        if inner.returncode == 0:
            subprocess.run(["git", "-C", REPO, "archive", "--format=tar.gz", f"--prefix=keryx-mining-os-{ver}/", "-o", out, tag], check=True)
            return inner.stdout.strip()
    except OSError:
        pass                                       # no git installed
    url = f"https://codeload.github.com/{GITHUB_REPO}/tar.gz/refs/tags/{tag}"
    print(f"Downloading {url}")
    data = urllib.request.urlopen(url, timeout=120).read()
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        names = [m for m in t.getmembers() if m.name.count("/") == 1 and m.name.endswith("/VERSION")]
        version = _text(t, names[0]).strip() if names else ""
    with open(out, "wb") as f:
        f.write(data)
    return version


def sign(tag):
    ver = tag[1:] if tag[:1] in "vV" else tag
    os.makedirs(os.path.join(os.getcwd(), "dist"), exist_ok=True)
    out = os.path.join(os.getcwd(), "dist", f"keryx-mining-os-tools-{ver}.tar.gz")
    inner = _package(tag, ver, out)
    if inner != ver:
        os.remove(out)
        sys.exit(f"VERSION in {tag} says {inner!r}, expected {ver!r}. Fix VERSION, then tag again.")
    _sign_file(out)
    print(f"Signed. Upload both files to the GitHub release {tag}:\n  {out}\n  {out}.sig")


def _sign_file(path):
    """Writes path + ".sig" (raw 64-byte Ed25519 signature of the file)."""
    with open(KEY, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), getpass.getpass("Password of the signing key: ").encode())
    pub = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    for known in (PUB, PUB_COPY):
        if os.path.exists(known) and open(known, "rb").read().strip() != pub.strip():
            sys.exit(f"This key does not match {known}. Rigs would refuse the update.")
    data = open(path, "rb").read()
    sig = key.sign(data)
    key.public_key().verify(sig, data)
    with open(path + ".sig", "wb") as f:
        f.write(sig)


def _download(url, what):
    print(f"Downloading {what} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "keryx-sign-release"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def _sha256(stream):
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def sign_image(tag, local=None):
    """Signs the checksum file of the USB image, so that everybody can check a downloaded image before flashing it.
    The checksum is always made here from the image itself, never just taken over from GitHub."""
    ver = tag[1:] if tag[:1] in "vV" else tag
    name = f"keryx-mining-os-{ver}.img.xz"
    if local:
        with open(local, "rb") as f:
            sha = _sha256(f)
    else:
        rel = json.loads(_download(f"https://api.github.com/repos/{GITHUB_REPO}/releases/tags/{tag}", f"release {tag}"))
        assets = {a["name"]: a for a in rel.get("assets", [])}
        missing = [n for n in (name, name + ".sha256") if n not in assets]
        if missing:
            sys.exit(f"The release {tag} has no {', '.join(missing)} yet. Wait until GitHub has built the image "
                     "(Actions tab, 'Build Mining OS image'), then run this again.")
        listed = _download(assets[name + ".sha256"]["browser_download_url"], name + ".sha256").decode()
        print(f"Downloading {name} to check it ({assets[name].get('size', 0) / 1e6:.0f} MB) ...")
        req = urllib.request.Request(assets[name]["browser_download_url"], headers={"User-Agent": "keryx-sign-release"})
        with urllib.request.urlopen(req, timeout=300) as r:
            sha = _sha256(r)
        if listed.split() != [sha, name]:
            sys.exit(f"{name} does not match its .sha256 file. Do NOT sign it. Try again, and if it stays like this, "
                     "find out who changed the release.")
    out = os.path.join(os.getcwd(), "dist", name + ".sha256")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{sha}  {name}\n")
    _sign_file(out)
    print(f"Signed. Upload to the GitHub release {tag}:\n  {out}.sig")
    if local:
        print(f"  {out}\n  {local}\n(replace the image and the .sha256 file that are there)")


def sign_sentinel(tag):
    """Signs a Node Sentinel release: a checksum list (SHA256SUMS) of its Windows/Linux zips and of its source,
    plus the source itself as a fixed file (the Mining OS installs Sentinel from it)."""
    ver = tag[1:] if tag[:1] in "vV" else tag
    rel = json.loads(_download(f"https://api.github.com/repos/{SENTINEL_REPO}/releases/tags/{tag}", f"release {tag}"))
    assets = {a["name"]: a for a in rel.get("assets", [])}
    missing = [z for z in SENTINEL_ZIPS if z not in assets]
    if missing:
        sys.exit(f"The release {tag} has no {', '.join(missing)} yet. Wait until GitHub has built them "
                 "(Actions tab, 'Build standalone'), then run this again.")
    out_dir = os.path.join(os.getcwd(), "dist", f"sentinel-{ver}")
    os.makedirs(out_dir, exist_ok=True)
    lines = [f"keryx-node-sentinel {ver}"]
    for z in SENTINEL_ZIPS:
        data = _download(assets[z]["browser_download_url"], z)
        sha = hashlib.sha256(data).hexdigest()
        gh = (assets[z].get("digest") or "").split(":", 1)[-1].lower()
        if gh and gh != sha:
            sys.exit(f"{z}: download does not match the checksum GitHub lists. Try again.")
        lines.append(f"{sha}  {z}")
    src = _download(f"https://codeload.github.com/{SENTINEL_REPO}/tar.gz/refs/tags/{tag}", f"source of {tag}")
    with tarfile.open(fileobj=io.BytesIO(src)) as t:
        core = [m for m in t.getmembers() if m.name.count("/") == 2 and m.name.endswith("/sentinel/core.py")]
        text = _text(t, core[0]) if core else ""
    m = re.search(r'^APP_VERSION = "([^"]+)"', text, re.M)
    if not m or m.group(1) != ver:
        sys.exit(f"APP_VERSION in {tag} says {m.group(1) if m else '?'!r}, expected {ver!r}. Fix it, then tag again.")
    src_name = f"keryx-node-sentinel-{ver}.tar.gz"
    with open(os.path.join(out_dir, src_name), "wb") as f:
        f.write(src)
    lines.append(f"{hashlib.sha256(src).hexdigest()}  {src_name}")
    sums = os.path.join(out_dir, "SHA256SUMS")
    with open(sums, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    _sign_file(sums)
    print(f"Signed. Upload these three files to the Sentinel release {tag}:")
    for n in ("SHA256SUMS", "SHA256SUMS.sig", src_name):
        print("  " + os.path.join(out_dir, n))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "keygen":
        keygen()
    elif len(sys.argv) >= 3 and sys.argv[1] == "sign":
        sign(sys.argv[2])
    elif len(sys.argv) >= 3 and sys.argv[1] == "image":
        sign_image(*sys.argv[2:4])
    elif len(sys.argv) >= 3 and sys.argv[1] == "sentinel":
        sign_sentinel(sys.argv[2])
    else:
        print(__doc__)
