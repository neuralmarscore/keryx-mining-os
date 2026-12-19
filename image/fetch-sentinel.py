#!/usr/bin/env python3
"""Downloads a signed Node Sentinel release for the image build and unpacks it into DEST.
Same checks as keryx-update on a rig: SHA256SUMS must carry a valid signature of the release signing key
(bin/release-signing.pub), name this version, and match the source package. Anything else stops the build.

usage: fetch-sentinel.py <repo> <tag or "latest"> <public key> <dest>"""
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import urllib.request


def get(url):
    headers = {"User-Agent": "keryx-image-build"}
    if url.startswith("https://api.github.com/") and os.environ.get("GITHUB_TOKEN"):
        # GitHub's runners share IP addresses, so unauthenticated API calls often hit the rate limit
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def main(repo, tag, key, dest):
    path = "latest" if tag == "latest" else f"tags/{tag}"
    rel = json.loads(get(f"https://api.github.com/repos/{repo}/releases/{path}"))
    tag = rel["tag_name"]
    ver = tag[1:] if tag[:1] in "vV" else tag
    name = f"keryx-node-sentinel-{ver}.tar.gz"
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
    missing = [n for n in (name, "SHA256SUMS", "SHA256SUMS.sig") if n not in assets]
    if missing:
        sys.exit(f"Node Sentinel {tag} is not signed yet (missing {', '.join(missing)}). "
                 "Sign it first: python tools/sign-release.py sentinel " + tag)
    with tempfile.TemporaryDirectory() as work:
        files = {}
        for n in (name, "SHA256SUMS", "SHA256SUMS.sig"):
            files[n] = os.path.join(work, n)
            with open(files[n], "wb") as f:
                f.write(get(assets[n]))
        p = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", key, "-rawin",
                            "-in", files["SHA256SUMS"], "-sigfile", files["SHA256SUMS.sig"]], capture_output=True, text=True)
        if p.returncode != 0 or "Signature Verified Successfully" not in p.stdout:
            sys.exit(f"Node Sentinel {tag}: signature is NOT valid")
        lines = open(files["SHA256SUMS"], encoding="utf-8").read().splitlines()
        if not lines or lines[0].split() != ["keryx-node-sentinel", ver]:
            sys.exit(f"Node Sentinel {tag}: SHA256SUMS is for another version")
        sums = {q[1].lstrip("*"): q[0].lower() for q in (ln.split() for ln in lines[1:]) if len(q) == 2}
        if sums.get(name) != hashlib.sha256(open(files[name], "rb").read()).hexdigest():
            sys.exit(f"Node Sentinel {tag}: {name} does not match the signed checksum")
        os.makedirs(dest, exist_ok=True)
        root = os.path.realpath(dest)
        with tarfile.open(files[name]) as t:
            members = []
            for m in t.getmembers():
                parts = m.name.split("/", 1)
                if len(parts) < 2 or not parts[1] or m.issym() or m.islnk() or not (m.isfile() or m.isdir()):
                    continue
                m.name = parts[1]
                target = os.path.realpath(os.path.join(dest, m.name))
                if not target.startswith(root + os.sep):
                    sys.exit(f"unsafe path in {name}: {m.name}")
                members.append(m)
            t.extractall(dest, members=members)
    print(f"   Node Sentinel {tag} (signature OK)")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    main(*sys.argv[1:])
