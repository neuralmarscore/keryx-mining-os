"""Tests for keryx-update: signed OS and Sentinel updates, miner install, trial of a new miner and rollback; and for the
signature of the USB image. GitHub is a small local server, signatures are real (openssl, throwaway keys).
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
BIN = os.path.join(REPO, "bin")
os.environ.setdefault("KERYX_ROOT", tempfile.mkdtemp(prefix="ku-test-"))   # another test may have set it already
os.environ["KERYX_TEST_NO_SYSTEMD"] = "1"
sys.path.insert(0, BIN)
import keryxos as k  # noqa: E402


def load(path, name):
    ld = importlib.machinery.SourceFileLoader(name, path)
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ld))
    ld.exec_module(m)
    return m


up = load(os.path.join(BIN, "keryx-update"), "keryx_update_test")
try:
    import cryptography  # noqa: F401
    signer = load(os.path.join(REPO, "tools", "sign-release.py"), "sign_release_test")
except ImportError:
    signer = None
WALLET = "keryx:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc65uyeddvzr"      # of the test key 11…11
PROFILE = os.path.join(BIN, "miner-profile.json")
KEYS = tempfile.mkdtemp(prefix="ku-keys-")


def make_key(name):
    key = os.path.join(KEYS, name)
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", key], check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", key + ".pub"], check=True, capture_output=True)
    return key


def sign(data, key):
    f, s = os.path.join(KEYS, "data"), os.path.join(KEYS, "sig")
    with open(f, "wb") as h:
        h.write(data)
    subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", key, "-rawin", "-in", f, "-out", s], check=True, capture_output=True)
    with open(s, "rb") as h:
        return h.read()


GOOD, EVIL = make_key("good"), make_key("evil")


def setUpModule():
    unittest.addModuleCleanup(shutil.rmtree, KEYS)


def tgz(files):
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as t:
        for name, text in files.items():
            i = tarfile.TarInfo(name)
            i.size = len(text)
            t.addfile(i, io.BytesIO(text.encode()))
    return b.getvalue()


class GitHub:
    """Just enough of GitHub: the latest release of a repository and its files."""

    def __init__(self):
        self.releases, self.files, gh = {}, {}, self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                p = self.path
                if p.startswith("/repos/"):
                    repo = "/".join(p.split("/")[2:4])
                    body = json.dumps(gh.releases[repo]).encode() if repo in gh.releases else None
                else:
                    body = gh.files.get(p)
                self.send_response(200 if body is not None else 404)
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def release(self, repo, tag, files, digest=True):
        assets = []
        for name, data in files.items():
            path = f"/{repo}/{tag}/{name}"
            self.files[path] = data
            a = {"name": name, "browser_download_url": self.url + path, "size": len(data)}
            if digest:
                a["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
            assets.append(a)
        self.releases[repo] = {"tag_name": tag, "assets": assets}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class UpdateCase(unittest.TestCase):
    def setUp(self):
        for d in (k.OPT, k.ETC, k.VAR):
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(k.OPT + "/bin")
        shutil.copy(PROFILE, k.LOCAL_PROFILE)
        self.addCleanup(self.restore_profile)
        shutil.copy(GOOD + ".pub", k.SIGNING_KEY)
        self.gh = GitHub()
        self.addCleanup(self.gh.close)
        self.calls = []
        self.patch(k, "API", self.gh.url)
        self.patch(k, "systemctl", lambda *a: self.calls.append(a) or True)
        p = mock.patch.dict(os.environ, KERYX_TEST_ALLOW_LOCAL="1", KERYX_TEST_GPUS="RTX 3090,8.6,620")
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def restore_profile():                         # the other test files expect it
        os.makedirs(k.OPT + "/bin", exist_ok=True)
        shutil.copy(PROFILE, k.LOCAL_PROFILE)

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def error(self):
        return k.load_json(k.UPDATE_FILE).get("last_error", "")


class OsUpdate(UpdateCase):
    REPO = "neuralmarscore/keryx-mining-os"

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, k.ROOT + "/etc/systemd", True)

    def publish(self, ver="9.1.0", inside=None, key=GOOD, tamper=b"", extra=None, with_sig=True):
        top = f"keryx-mining-os-{ver}"
        data = tgz({top + "/VERSION": (inside or ver) + "\n", top + "/bin/keryxos.py": "NEW = 1\n",
                    top + "/bin/release-signing.pub": "a key inside an update must never be trusted",
                    top + "/systemd/keryx-x.service": "[Unit]\n", **(extra or {})})
        name = f"keryx-mining-os-tools-{ver}.tar.gz"
        files = {name: data + tamper}
        if with_sig:
            files[name + ".sig"] = sign(data, key)
        self.gh.release(self.REPO, "v" + ver, files)

    def update(self):
        rc = up.os_tools()
        return rc, os.path.isfile(k.OPT + "/bin/keryxos.py"), k.state().get("os_version")

    def test_signed_update_is_installed(self):
        k.save_json(k.STATE_FILE, {"os_version": "9.0.0"})
        self.publish()
        self.assertEqual(self.update(), (0, True, "9.1.0"))
        self.assertTrue(os.path.isfile(k.ROOT + "/etc/systemd/system/keryx-x.service"))
        self.assertIn(("daemon-reload",), self.calls)
        with open(GOOD + ".pub") as a, open(k.SIGNING_KEY) as b:
            self.assertEqual(a.read(), b.read())             # the trusted key stays the same

    def test_log_rotation_is_updated(self):
        conf = k.ROOT + "/etc/logrotate.d/keryx"
        os.makedirs(os.path.dirname(conf), exist_ok=True)
        self.addCleanup(shutil.rmtree, os.path.dirname(conf))
        with open(conf, "w") as f:
            f.write("old")
        self.publish(extra={"keryx-mining-os-9.1.0/systemd/keryx-logrotate": "new"})
        self.assertEqual(self.update()[0], 0)
        with open(conf) as f:
            self.assertEqual(f.read(), "new")

    def test_test_build_does_not_replace_itself(self):
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "auto_update": True})
        k.save_json(k.STATE_FILE, {"os_version": "test-12"})
        self.publish()
        up.auto()
        self.assertEqual(k.state()["os_version"], "test-12")
        self.assertEqual(self.update(), (0, True, "9.1.0"))                                     # by hand

    def test_other_updates_that_fail_do_not_block_it(self):
        def broken():
            raise OSError("no answer")
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "auto_update": True})
        for sentinel in (up.sentinel, broken):               # neither the miner nor Sentinel has a release here
            k.save_json(k.STATE_FILE, {"os_version": "9.0.0"})
            self.publish()
            with mock.patch.object(up, "sentinel", sentinel):
                self.assertEqual((up.auto(), k.state()["os_version"]), (1, "9.1.0"))
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "auto_update": False})
        k.save_json(k.STATE_FILE, {"os_version": "9.0.0"})
        self.assertEqual((up.auto(), k.state()["os_version"]), (1, "9.0.0"))

    def refused(self, why, **how):
        k.save_json(k.STATE_FILE, {"os_version": "9.0.0"})
        self.publish(**how)
        self.assertEqual(self.update(), (1, False, "9.0.0"))
        self.assertIn(why, self.error())

    def test_wrong_key(self):
        self.refused("signature is NOT valid", key=EVIL)

    def test_changed_package(self):
        self.refused("signature is NOT valid", tamper=b"x")

    def test_no_signature(self):
        self.refused("", with_sig=False)

    def test_old_package_under_a_new_version(self):
        self.refused("package says version 8.0.0", inside="8.0.0")

    def test_files_outside_the_package(self):
        self.refused("unsafe path", extra={"../../evil": "x"})

    def test_no_key_on_the_rig(self):
        os.remove(k.SIGNING_KEY)
        self.refused("no release signing key")

    def test_no_downgrade(self):
        k.save_json(k.STATE_FILE, {"os_version": "9.2.0"})
        self.publish()
        self.assertEqual(self.update(), (0, False, "9.2.0"))


class Services(UpdateCase):
    def restarted(self):
        """What migrate() restarts, so that an update works without a reboot. No real command is run."""
        cmds = []
        with mock.patch.object(up, "subprocess", types.SimpleNamespace(
                run=lambda c, **kw: cmds.append(c) or types.SimpleNamespace(returncode=0))):
            up.migrate()
        return next(set(c[2:]) for c in cmds if c[:2] == ["systemctl", "try-restart"])

    def test_services_run_the_new_tools_after_an_update(self):
        self.assertEqual(self.restarted(), {"keryx-console", "keryx-control"})                 # setup page still in use
        k.save_json(k.RIG_FILE, {"wallet": WALLET})
        k.save_json(k.STATE_FILE, {"miner_version": "1.0.0"})
        self.assertEqual(self.restarted(), {"keryx-console", "keryx-control", "keryx-web"})
        k.save_json(k.VAR + "/control/oc.json", {"trial": {"until": 1}})
        self.assertEqual(self.restarted(), {"keryx-console", "keryx-web"})                     # it still has to undo that


    def test_escrow_files_leave_the_folder_of_the_miner(self):
        cur = k.MINER_DIR + "/current"
        os.makedirs(cur)
        for f in ("escrow.key", "escrow.cert", "escrow_state.json"):
            with open(f"{cur}/{f}", "w") as h:
                h.write("old " + f)
        self.restarted()
        self.assertEqual(sorted(os.listdir(k.ESCROW_DIR)), ["escrow.cert", "escrow.key", "escrow_state.json"])
        with open(cur + "/escrow.key", "w") as h:
            h.write("another key")
        self.restarted()
        with open(k.ESCROW_DIR + "/escrow.key") as h:
            self.assertEqual(h.read(), "old escrow.key")     # a key that is there is never replaced


class Folders(UpdateCase):
    """The miner user must not be able to make root write somewhere else."""

    def setUp(self):
        super().setUp()
        self.secret = os.path.join(k.ETC, "secret")
        with open(self.secret, "w") as f:
            f.write("before")

    def check_secret(self):
        with open(self.secret) as f:
            self.assertEqual(f.read(), "before")

    def test_a_link_in_place_of_a_new_file_is_not_followed(self):
        for name in ("state.json", "state.json.tmp"):
            os.symlink(self.secret, os.path.join(k.VAR, name))
        k.save_json(k.VAR + "/state.json", {"a": 1}, mode=0o600)
        self.check_secret()
        self.assertFalse(os.path.islink(k.VAR + "/state.json"))
        self.assertEqual((k.load_json(k.VAR + "/state.json"), os.stat(k.VAR + "/state.json").st_mode & 0o777), ({"a": 1}, 0o600))
        self.assertEqual(sorted(os.listdir(k.VAR)), ["state.json", "state.json.tmp"])          # nothing left behind

    @unittest.skipUnless(os.geteuid() == 0, "needs root")
    def test_an_old_rig_is_secured(self):
        nobody = 65534
        os.makedirs(k.LOGS)
        os.makedirs(k.VAR + "/.ipfs")
        os.makedirs(k.VAR + "/big-disk")
        os.symlink(self.secret, k.MINER_LOG)
        os.symlink(k.ETC, k.VAR + "/control")
        os.symlink(k.VAR + "/big-disk", k.MODELS)
        os.symlink(k.ETC, k.VAR + "/by-the-owner")
        for p in (k.VAR, k.LOGS, k.MINER_LOG, k.VAR + "/control", k.MODELS):
            os.lchown(p, nobody, nobody)
        for _ in range(2):                                   # any number of times
            up._secure_folders(lambda *a: self.calls.append(a) or True)
        for p in (k.VAR, k.LOGS):
            self.assertEqual((os.stat(p).st_uid, os.stat(p).st_mode & 0o777), (0, 0o755))
        self.assertEqual([os.path.lexists(p) for p in (k.MINER_LOG, k.VAR + "/control", k.MODELS, k.VAR + "/by-the-owner")],
                         [False, False, True, True])
        self.assertEqual(os.path.realpath(k.MINER_HOME + "/.ipfs"), os.path.realpath(k.VAR + "/.ipfs"))
        self.assertEqual(self.calls, [("chown", "keryx:keryx", k.MINER_HOME)])
        self.check_secret()

    @unittest.skipUnless(os.geteuid() == 0, "needs root")
    def test_link_of_the_owner_for_sentinel(self):
        link, disk = k.VAR + "/sentinel", k.VAR + "/disk"
        os.makedirs(disk)
        for target, uid, mode, kept in ((disk, 65534, 0o755, True), (disk, 0, 0o777, True), (disk, 0, 0o755, False),
                                        (k.ETC, 0, 0o755, False), (self.secret, 0, 0o666, False), ("/nowhere", 0, 0, False)):
            if os.path.exists(target):
                os.chown(target, uid, uid)
                os.chmod(target, mode)
            os.symlink(target, link)
            os.lchown(link, 65534, 65534)
            with mock.patch.object(up.pwd, "getpwnam", lambda n: types.SimpleNamespace(pw_uid=65534)):
                up._drop_links(k.VAR)
            self.assertEqual(os.path.lexists(link), kept, (target, uid, oct(mode)))
            if kept:
                os.remove(link)

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("setpriv"), "needs root")
    def test_a_hacked_miner_cannot_replace_its_log(self):
        up._secure_folders(lambda *a: True)
        top = os.path.dirname(k.VAR)                         # the temp folder itself is closed to others: open it for this
        while top != os.path.dirname(k.ROOT):
            old = os.stat(top).st_mode & 0o777
            os.chmod(top, 0o755)
            self.addCleanup(os.chmod, top, old)
            top = os.path.dirname(top)
        me = ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"]
        self.assertEqual(subprocess.run([*me, "ls", k.LOGS], capture_output=True).returncode, 0)      # it gets that far
        for cmd in (["ln", "-s", self.secret, k.MINER_LOG], ["mv", k.LOGS, k.VAR + "/x"], ["ln", "-s", self.secret, k.STATE_FILE]):
            self.assertNotEqual(subprocess.run([*me, *cmd], capture_output=True).returncode, 0, cmd)


class Status(UpdateCase):
    def shown(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            up.status()
        return next(ln for ln in out.getvalue().splitlines() if ln.startswith("Auto-update"))

    def test_auto_update_is_only_told_if_it_is_known(self):
        self.assertIn("off", self.shown())
        k.save_json(k.RIG_FILE, {"auto_update": True})
        self.assertIn("on", self.shown())
        with mock.patch.object(up.os, "access", lambda *a: False):
            self.assertIn("sudo", self.shown())


class RepairImage(UpdateCase):
    """A stick that was made with 0.5.0 or older gets what its image lacked."""

    def setUp(self):
        super().setUp()
        self.conf = k.ROOT + "/etc/dpkg/dpkg.cfg.d/keryx-firmware"
        self.addCleanup(shutil.rmtree, k.ROOT + "/etc/dpkg", True)
        self.addCleanup(shutil.rmtree, k.ROOT + "/lib/firmware", True)
        self.packages = "nvidia-firmware-595-595.112.07 installed\nnvidia-firmware-595-595.99.02 config-files\n"
        self.apt_ok = True

    def repair(self):
        """The packages that are installed. No real command is run."""
        cmds = []
        with mock.patch.object(up, "subprocess", types.SimpleNamespace(
                run=lambda c, **kw: types.SimpleNamespace(stdout=self.packages))):
            up._repair_image(lambda *c: cmds.append(c) or self.apt_ok)
        return [c[c.index("--reinstall") + 1:] for c in cmds if "install" in c]

    def test_firmware_and_clock(self):
        os.makedirs(os.path.dirname(self.conf))
        with open(self.conf, "w") as f:
            f.write("path-exclude=/lib/firmware/*\npath-include=/lib/firmware/i915*\n")
        both = [("nvidia-firmware-595-595.112.07", "systemd-timesyncd")]
        self.apt_ok = False
        self.assertEqual([self.repair(), self.repair()], [both, both])                         # tried again next time
        with open(self.conf) as f:
            rules = f.read()
        self.assertEqual(rules.splitlines()[-2:], ["path-include=/lib/firmware/nvidia/[0-9]*", "path-include=/usr/lib/firmware/nvidia/[0-9]*"])
        self.assertEqual(rules.count("nvidia"), 2)
        os.makedirs(k.ROOT + "/lib/firmware/nvidia/595.112.07")
        self.packages += "systemd-timesyncd installed\n"
        self.assertEqual(self.repair(), [])

    def test_a_normal_ubuntu_is_left_alone(self):
        self.assertEqual(self.repair(), [])
        self.assertFalse(os.path.exists(self.conf))


class SentinelUpdate(UpdateCase):
    REPO = "neuralmarscore/keryx-node-sentinel"

    def publish(self, ver="9.1.0", listed=None, key=GOOD, tamper=b"", with_sig=True):
        name = f"keryx-node-sentinel-{ver}.tar.gz"
        data = tgz({f"s-{ver}/app.py": "NEW", f"s-{ver}/requirements.txt": ""})
        sums = f"keryx-node-sentinel {listed or ver}\n{hashlib.sha256(data).hexdigest()}  {name}\n".encode()
        files = {name: data + tamper, "SHA256SUMS": sums}
        if with_sig:
            files["SHA256SUMS.sig"] = sign(sums, key)
        self.gh.release(self.REPO, "v" + ver, files)

    def update(self):
        """Runs the update with an installed 9.0.0; only the Python environment (venv, pip) is a stand-in."""
        app = k.SENTINEL_DIR + "/app"
        os.makedirs(app)
        with open(app + "/app.py", "w") as f:
            f.write("OLD")
        k.save_json(k.STATE_FILE, {"sentinel_version": "9.0.0"})
        self.setup = []

        def run(cmd, **kw):
            self.setup.append(cmd)
            return types.SimpleNamespace(returncode=0)
        with mock.patch.object(up, "subprocess", types.SimpleNamespace(run=run)):
            rc = up.sentinel()
        with open(app + "/app.py") as f:
            return rc, f.read(), k.state()["sentinel_version"]

    def test_signed_release_is_installed(self):
        self.publish()
        self.assertEqual(self.update(), (0, "NEW", "9.1.0"))
        self.assertIn(("restart", "keryx-sentinel"), self.calls)

    def test_bad_releases_are_refused(self):
        for how in ({"key": EVIL}, {"tamper": b"x"}, {"with_sig": False}, {"listed": "9.0.5"}):
            with self.subTest(how):
                shutil.rmtree(k.SENTINEL_DIR, ignore_errors=True)
                self.publish(**how)
                self.assertEqual(self.update(), (1, "OLD", "9.0.0"))
                self.assertEqual(self.setup, [])             # nothing of it was run

    def test_old_one_comes_back_if_the_new_one_cannot_be_moved_in(self):
        def half(src, dst):
            os.makedirs(dst)
            raise OSError("no space left")
        self.publish()
        with mock.patch.object(up.shutil, "move", half):
            self.assertEqual(self.update(), (1, "OLD", "9.0.0"))
        self.assertFalse(os.path.exists(k.SENTINEL_DIR + "/app.old"))

    def test_no_downgrade(self):
        self.publish(ver="8.9.0")
        self.assertEqual(self.update(), (0, "OLD", "9.0.0"))


class MinerCase(UpdateCase):
    """The miner itself is simulated: what systemd and its stats say is set by the test."""

    def setUp(self):
        super().setUp()
        self.svc, self.stats, self.reach, self.start_ok = ["active", 0], {"total_hashrate_hs": 5_000_000}, 10.0, True
        self.patch(up, "_service", lambda: tuple(self.svc))
        self.patch(up, "_healthy", lambda prof: (self.start_ok, "" if self.start_ok else "miner stopped right after the update"))
        self.patch(k, "miner_stats", lambda: self.stats)
        self.patch(k, "tcp_ping", lambda url, **kw: self.reach)
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "miner": "official", "mode": "pool", "server": "stratum+tcp://p.example:1",
                                 "auto_update": True})
        self.patch(up, "sentinel", lambda: 0)
        self.patch(up, "os_tools", lambda: 0)

    def publish(self, ver, kind="official", **kw):
        if kind == "official":
            b = io.BytesIO()
            with zipfile.ZipFile(b, "w") as z:
                z.writestr("keryx-miner", ver)
            self.gh.release("Keryx-Labs/keryx-miner", f"v{ver}", {f"keryx-miner-v{ver}-linux-amd64.zip": b.getvalue()}, **kw)
        else:
            self.gh.release("ocminer/keryx-miner-supr", f"v{ver}", {f"keryx-miner-supr-modern-{ver}-linux-x86_64.tar.gz":
                            tgz({"keryx-miner-supr-modern/run.sh": ver})}, **kw)

    def current(self):
        with open(os.path.join(k.MINER_DIR, "current", "keryx-miner")) as f:
            on_disk = f.read()
        self.assertEqual(on_disk, k.state()["miner_version"])
        return on_disk

    def good_miner(self, ver="1.0.0"):
        self.publish(ver)
        self.assertEqual(up.install(), 0)
        self.minutes(up.TRIAL_GOOD)
        self.assertFalse(k.state()["trial"])

    def minutes(self, n):
        return [up.verify() for _ in range(n)]


class MinerInstall(MinerCase):
    def test_download_must_match_its_checksum(self):
        self.good_miner()
        self.publish("1.1.0")
        path = next(p for p in self.gh.files if "1.1.0" in p)
        self.gh.files[path] += b"x"
        self.assertEqual((up.install(), self.current()), (1, "1.0.0"))
        self.assertIn("checksum mismatch", self.error())
        self.publish("1.2.0", digest=False)
        self.assertEqual((up.install(), self.current()), (1, "1.0.0"))
        self.assertIn("no checksum published", self.error())

    def test_solo_without_authorisation_is_not_the_miners_fault(self):
        self.good_miner()
        k.save_json(k.RIG_FILE, {**k.rig(), "mode": "solo"})
        self.publish("1.1.0")
        self.start_ok = False                                # no miner could start now, also not the old one
        self.assertEqual((up.install(), self.current()), (0, "1.1.0"))
        self.assertIn("authorised", k.start_problem())
        self.assertEqual(self.error(), "")                   # shown while it lasts, not saved
        self.svc = ["failed", 0]
        self.minutes(5)
        self.assertEqual((self.current(), k.state().get("skipped_version")), ("1.1.0", None))

    def test_only_from_github(self):
        with mock.patch.dict(os.environ, KERYX_TEST_ALLOW_LOCAL="0"):
            for url in (self.gh.url, "https://evil.example/x", "http://github.com/x", "https://github.com.evil.example/x"):
                self.assertRaisesRegex(RuntimeError, "refusing", k.fetch, url)

    def test_miner_that_does_not_start_is_rolled_back(self):
        self.good_miner()
        self.publish("1.1.0")
        self.start_ok = False
        self.assertEqual((up.install(), self.current()), (2, "1.0.0"))
        self.assertIn("rolled back to 1.0.0", self.error())
        last = [c for c in self.calls if c[-1] == "keryx-miner"][-2:]
        self.assertEqual([c[0] for c in last], ["reset-failed", "restart"])

    def test_missing_models_disk_is_not_the_miners_fault(self):
        self.good_miner()
        self.publish("1.1.0")
        self.start_ok = False
        with mock.patch.object(k, "models_disk_problem", lambda: "no disk"):
            self.assertEqual((up.install(), self.current(), self.error()), (0, "1.1.0", ""))
            self.assertEqual(k.start_problem(), "no disk")
            self.stats = None
            self.minutes(up.TRIAL_STALL * 2)
            self.svc = ["active", 9]
            self.minutes(1)
        self.assertEqual(self.current(), "1.1.0")

    def test_same_version_again_has_nothing_to_go_back_to(self):
        self.good_miner()
        self.gh.releases["Keryx-Labs/keryx-miner"]["tag_name"] = "v1.0.0"
        self.assertEqual(up.install("1.0.0"), 0)
        self.assertIsNone(k.state()["previous_path"])


class MinerSpace(MinerCase):
    """The stick is pretended: "room" GB in all for miners, and each miner takes "unpacked" GB."""

    def setUp(self):
        super().setUp()
        self.room, self.unpacked = 6.0, 1.42
        self.patch(k, "folder_gb", lambda p: self.unpacked)
        self.patch(up.shutil, "disk_usage", lambda p: mock.Mock(free=int((self.room - self.unpacked * len(self.versions())) * 1e9)))

    def versions(self):
        d = k.MINER_DIR + "/versions"
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    def big(self, ver, gb=1.03):
        self.publish(ver)
        self.gh.releases["Keryx-Labs/keryx-miner"]["assets"][0]["size"] = int(gb * 1e9)

    def test_many_updates_on_a_small_stick(self):
        for room in (6.0, 4.5):
            self.room = room
            for n in range(6):
                ver = f"{int(room * 10)}.{n}.0"
                self.big(ver)
                self.assertEqual((up.install(), self.current(), self.error()), (0, ver, ""))
                self.minutes(up.TRIAL_GOOD)
                self.assertLessEqual(len(self.versions()), 2)

    def test_too_full_downloads_nothing(self):
        self.big("1.0.0")
        up.install()
        self.minutes(up.TRIAL_GOOD)
        self.room = 3.5
        self.big("1.1.0")
        with mock.patch.object(k, "download_verified") as get:
            self.assertEqual((up.install(), self.current()), (1, "1.0.0"))
        get.assert_not_called()
        self.assertIn("not enough space", self.error())

    def test_the_last_good_miner_stays_during_a_trial(self):
        self.big("1.0.0")
        up.install()
        self.minutes(up.TRIAL_GOOD)
        self.big("1.1.0")
        up.install()                                         # on trial now
        self.room = 4.5
        self.big("1.2.0")
        self.assertEqual((up.install(), self.current()), (1, "1.1.0"))
        self.assertEqual(self.versions(), ["official-1.0.0", "official-1.1.0"])

    def test_leftovers_of_a_power_cut(self):
        for d in (k.MINER_DIR + "/keryx-dl-x/y", k.SENTINEL_DIR + "/sentinel-x", k.OPT + "/keryx-os-x", k.SENTINEL_DIR + "/app"):
            os.makedirs(d)
        up.auto()
        self.assertEqual([os.path.exists(p) for p in (k.MINER_DIR + "/keryx-dl-x", k.SENTINEL_DIR + "/sentinel-x", k.OPT + "/keryx-os-x",
                                                      k.SENTINEL_DIR + "/app")], [False, False, False, True])

    def test_lost_state_does_not_delete_the_running_miner(self):
        self.big("1.0.0")
        up.install()
        os.remove(k.STATE_FILE)
        up._cleanup(None, None)
        self.assertEqual(self.versions(), ["official-1.0.0"])


class OldDriver(MinerCase):
    def test_a_miner_that_works_is_kept(self):
        self.good_miner("0.6.2-PoM")
        self.publish("0.6.5-PoM")
        with mock.patch.dict(os.environ, KERYX_TEST_GPUS="RTX 3070,8.6,580"):
            self.assertEqual((up.install(), self.current(), k.start_problem()), (1, "0.6.2-PoM", ""))
            self.assertIn("driver 595", self.error())
        self.assertEqual((up.install(), self.current(), self.error()), (0, "0.6.5-PoM", ""))


class MinerTrial(MinerCase):
    def setUp(self):
        super().setUp()
        self.good_miner()
        self.publish("1.1.0")
        self.assertEqual(up.install(), 0)
        self.assertEqual(self.current(), "1.1.0")

    def test_accepted_only_after_mining(self):
        self.stats = {"total_hashrate_hs": 0}
        self.minutes(up.TRIAL_GOOD * 2)
        self.assertTrue(k.state()["trial"])
        self.stats = {"total_hashrate_hs": 5}
        self.minutes(up.TRIAL_GOOD - 1)
        self.assertTrue(k.state()["trial"])
        self.minutes(1)
        self.assertFalse(k.state()["trial"])
        self.svc = ["active", 50]                            # later crashes are not the update's fault any more
        self.minutes(3)
        self.assertEqual(self.current(), "1.1.0")

    def test_long_download_then_crashes(self):
        """The case the 90 second check could not see: it runs for hours, then crashes each time it starts to mine."""
        self.stats = {"total_hashrate_hs": 0}
        size = iter(range(1, 10**6))
        with mock.patch.object(up, "_models_size", lambda: next(size)):
            self.assertEqual(set(self.minutes(300)), {0})
        self.svc = ["activating", 1]
        self.minutes(5)
        self.assertEqual(self.current(), "1.1.0")            # once can happen
        self.svc = ["activating", 3]
        self.assertEqual(self.minutes(1), [2])
        self.assertEqual(self.current(), "1.0.0")
        self.assertIn("crashed 3 times", self.error())

    def test_systemd_gave_up(self):
        self.svc = ["failed", 9]
        self.assertEqual((self.minutes(1), self.current()), ([2], "1.0.0"))

    def test_restart_counter_starting_again(self):
        self.svc = ["active", 2]
        self.minutes(1)
        self.svc = ["active", 0]                             # somebody restarted the service
        self.minutes(1)
        self.assertEqual(k.state()["trial"]["crashes"], 2)
        self.svc = ["active", 1]
        self.assertEqual((self.minutes(1), self.current()), ([2], "1.0.0"))

    def test_no_hashrate(self):
        self.stats = {"total_hashrate_hs": 0}
        self.assertEqual(self.minutes(up.TRIAL_STALL)[-1], 2)
        self.assertEqual(self.current(), "1.0.0")

    def test_problems_outside_the_miner_do_not_count(self):
        self.reach = None                                    # pool or network down
        self.svc = ["active", 9]
        self.minutes(1)
        self.svc = ["failed", 9]
        self.minutes(5)
        self.stats = None
        self.assertEqual(self.current(), "1.1.0")
        self.calls.clear()
        self.reach = 10.0                                    # back again: the miner gets another start, not a rollback
        self.assertEqual(self.minutes(1), [0])
        self.assertIn(("restart", "keryx-miner"), self.calls)
        self.svc, self.reach = ["active", 0], None
        self.minutes(up.TRIAL_STALL * 2)
        self.assertEqual(self.current(), "1.1.0")
        with mock.patch.dict(os.environ, KERYX_TEST_GPUS=""):
            self.reach, self.svc = 10.0, ["active", 5]
            self.minutes(1)
        self.assertEqual(self.current(), "1.1.0")

    def test_stopped_by_hand(self):
        self.calls.clear()
        for state in ("inactive", "failed"):                 # failed: the miner ended with an error code when stopped
            self.svc, self.stats = [state, 0], None
            self.minutes(up.TRIAL_STALL * 2)
            self.assertEqual((self.current(), self.calls), ("1.1.0", []))       # neither rolled back nor started again

    def test_failed_version_is_tried_again_later(self):
        t0 = time.time()
        for n in range(1, up.RETRY_MAX + 1):
            self.svc = ["failed", 9]
            self.minutes(1)
            self.svc = ["active", 0]
            self.assertEqual((self.current(), k.state()["skipped_fails"]), ("1.0.0", n))
            with mock.patch.object(up.time, "time", lambda: t0 + up.RETRY_AFTER / 2):
                up.auto()
            self.assertEqual(self.current(), "1.0.0")
            with mock.patch.object(up.time, "time", lambda: t0 + up.RETRY_AFTER + 60):
                up.auto()
            self.assertEqual(self.current(), "1.1.0" if n < up.RETRY_MAX else "1.0.0")
        self.publish("1.2.0")
        up.auto()
        self.assertEqual(self.current(), "1.2.0")

    def test_manual_rollback_is_final(self):
        self.assertEqual(up.rollback(), 0)
        later = time.time() + 10 * up.RETRY_AFTER
        with mock.patch.object(up.time, "time", lambda: later):
            up.auto()
        self.assertEqual((self.current(), k.state()["skipped_until"]), ("1.0.0", 0))

    def test_back_to_the_last_miner_that_worked(self):
        self.publish("1.2.0")                                # comes out while 1.1.0 is still on trial
        self.assertEqual(up.install(), 0)
        self.svc = ["failed", 9]
        self.minutes(1)
        self.assertEqual(self.current(), "1.0.0")

    def test_back_to_the_other_miner(self):
        self.minutes(up.TRIAL_GOOD)
        k.save_json(k.RIG_FILE, {**k.rig(), "miner": "suprnova"})
        self.publish("0.19.0", kind="suprnova")
        self.assertEqual(up.install(), 0)
        self.assertEqual(k.state()["miner_kind"], "suprnova")
        self.svc = ["failed", 9]
        self.minutes(1)
        self.assertEqual((self.current(), k.state()["miner_kind"], k.rig()["miner"]), ("1.1.0", "official", "official"))

    def test_nothing_to_do_while_another_update_runs(self):
        lock = up._lock()
        try:
            self.assertIsNone(up._lock(wait=False))
        finally:
            lock.close()
        lock = up._lock(wait=False)
        self.assertIsNotNone(lock)
        lock.close()


@unittest.skipUnless(signer, "needs the Python package cryptography")
class ImageSignature(unittest.TestCase):
    NAME = "keryx-mining-os-9.1.0.img.xz"
    IMAGE = b"image" * 1000

    def setUp(self):
        from cryptography.hazmat.primitives import serialization as s
        self.dir = tempfile.mkdtemp(prefix="ku-img-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        key = os.path.join(self.dir, "release.key")
        with open(GOOD, "rb") as f, open(key, "wb") as out:      # like keygen: the key file has a password
            out.write(s.load_pem_private_key(f.read(), None).private_bytes(
                s.Encoding.PEM, s.PrivateFormat.PKCS8, s.BestAvailableEncryption(b"test password")))
        self.gh = GitHub()
        self.addCleanup(self.gh.close)
        real = signer.urllib.request.urlopen

        def urlopen(req, timeout=None):
            url = req.full_url.replace("https://api.github.com", self.gh.url)
            return real(url, timeout=timeout)
        for p in (mock.patch.object(signer, "KEY", key), mock.patch.object(signer, "PUB", GOOD + ".pub"),
                  mock.patch.object(signer, "PUB_COPY", GOOD + ".pub"), mock.patch.object(signer.urllib.request, "urlopen", urlopen),
                  mock.patch.object(signer.getpass, "getpass", lambda *a: "test password"), mock.patch("builtins.print")):
            p.start()
            self.addCleanup(p.stop)

    def publish(self, image, listed=None):
        sha = hashlib.sha256(listed or image).hexdigest()
        self.gh.release(signer.GITHUB_REPO, "v9.1.0", {self.NAME: image, self.NAME + ".sha256": f"{sha}  {self.NAME}\n".encode()})

    def check(self, image, pub=GOOD + ".pub"):
        """The commands from the README."""
        with open(os.path.join("dist", self.NAME), "wb") as f:
            f.write(image)
        return subprocess.run(["sh", "-c", 'cd dist && F=$1 && openssl pkeyutl -verify -pubin -inkey "$2" -rawin -in $F.sha256 '
                               "-sigfile $F.sha256.sig && sha256sum -c $F.sha256", "sh", self.NAME, pub], capture_output=True).returncode == 0

    def test_image_from_the_release(self):
        self.publish(self.IMAGE)
        signer.sign_image("v9.1.0")
        self.assertTrue(self.check(self.IMAGE))
        self.assertFalse(self.check(self.IMAGE + b"x"))          # another image
        self.assertFalse(self.check(self.IMAGE, EVIL + ".pub"))  # another key

    def test_own_build(self):
        with open("my.img.xz", "wb") as f:
            f.write(self.IMAGE)
        signer.sign_image("v9.1.0", "my.img.xz")
        self.assertTrue(self.check(self.IMAGE))

    def test_changed_or_missing_image_is_not_signed(self):
        self.publish(self.IMAGE + b"x", listed=self.IMAGE)
        self.assertRaisesRegex(SystemExit, "Do NOT sign", signer.sign_image, "v9.1.0")
        self.gh.release(signer.GITHUB_REPO, "v9.1.0", {})
        self.assertRaisesRegex(SystemExit, "no keryx-mining-os", signer.sign_image, "v9.1.0")
        self.assertFalse(os.path.exists("dist"))


def zipped(files):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return b.getvalue()


def keryxd(version, code=1):                           # the real one ends with 1 too
    return f"#!/bin/sh\necho keryxd {version}\nexit {code}\n"


class Node(UpdateCase):
    REPO = "Keryx-Labs/keryx-node"

    def setUp(self):
        super().setUp()
        self.dir, self.proc = k.ROOT + "/srv/node", k.ROOT + "/proc"
        for d in (self.dir, self.proc):
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            self.addCleanup(shutil.rmtree, d, True)
        self.path = self.dir + "/keryxd"
        self.write(keryxd("1.6.9"))
        self.main = {"keryxd.service": 41}
        self.patch(up, "_main_pid", lambda unit: self.main.get(unit, 0))
        self.stays = True
        self.real_keeps_running = up._node_keeps_running
        self.patch(up, "_node_keeps_running", lambda unit: self.stays)
        self.run_node(41)
        self.publish("1.7.0")
        k.save_json(k.RIG_FILE, {"mode": "solo", "node_host": "127.0.0.1", "auto_update": True})

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)
        os.chmod(self.path, 0o750)

    def read(self):
        with open(self.path) as f:
            return f.read()

    def run_node(self, pid, cgroup="0::/system.slice/keryxd.service\n", exe=None):
        os.makedirs(f"{self.proc}/{pid}")
        os.symlink(exe or self.path, f"{self.proc}/{pid}/exe")
        with open(f"{self.proc}/{pid}/cgroup", "w") as f:
            f.write(cgroup)

    def publish(self, version, program=None, digest=True):
        tag = f"v{version}-PoM"
        self.gh.release(self.REPO, tag, {f"keryx-node-{tag}-linux-amd64.zip": zipped({"keryx-node/keryxd": program or keryxd(version)})}, digest)

    def unchanged(self):
        self.assertEqual(self.read(), keryxd("1.6.9"))
        self.assertEqual(os.listdir(self.dir), ["keryxd"])
        self.assertEqual([d for d in os.listdir(k.OPT) if d.startswith("keryx-node-dl-")], [])
        self.assertEqual(self.calls, [])

    def test_a_published_release_updates_the_node(self):
        with mock.patch.object(up, "_auto_miner", lambda: self.assertEqual(self.read(), keryxd("1.7.0")) or 0), \
                mock.patch.object(up, "sentinel", lambda: 0), mock.patch.object(up, "_auto_os", lambda: 0):
            self.assertEqual(up.auto(), 0)                               # the node before the miner
        self.assertEqual(self.read(), keryxd("1.7.0"))
        self.assertEqual(os.stat(self.path).st_mode & 0o7777, 0o750)
        self.assertEqual(self.calls, [("restart", "keryxd.service")])
        self.assertEqual(os.listdir(self.dir), ["keryxd"])
        up._auto_node()
        self.assertEqual(len(self.calls), 1)                                 # only once

    def test_not_wanted(self):
        for change in ({"auto_update": False}, {"node_update": False}, {"mode": "pool"}, {"node_host": "192.168.1.20"}):
            k.save_json(k.RIG_FILE, {"mode": "solo", "node_host": "127.0.0.1", "auto_update": True, **change})
            up._auto_node()
            self.unchanged()

    def test_bad_downloads(self):
        for args in (("1.7.0", keryxd("1.6.5")), ("1.7.0", keryxd("1.7.0", 127)), ("1.7.0", "#!/bin/sh\necho error 1.7.0 >&2\n"), ("1.7.0", None, False)):
            self.publish(*args)
            self.assertEqual(up.node(), 1)
            self.unchanged()
            self.assertIn("is not installed", k.load_json(k.UPDATE_FILE)["last_error"])
        self.publish("1.7.0")
        self.assertEqual(up.node(), 0)
        self.assertEqual(k.load_json(k.UPDATE_FILE)["last_error"], "")

    def test_never_an_older_one(self):
        self.publish("1.6.8")
        self.assertEqual(up.node(), 0)
        self.unchanged()

    def test_no_way_back_when_the_new_one_stops(self):
        self.stays = False
        self.assertEqual(up.node(), 2)
        self.assertEqual(self.read(), keryxd("1.7.0"))
        self.assertIn("Do not go back", k.load_json(k.UPDATE_FILE)["last_error"])

    def test_only_a_service_of_its_own(self):
        for cgroup in ("0::/user.slice/user-1000.slice/session-3.scope\n", "0::/system.slice/docker-ab12.scope\n", "0::/system.slice/other.service\n"):
            shutil.rmtree(self.proc)
            self.run_node(41, cgroup)
            self.assertEqual(up.node(), 1)
            self.unchanged()
        up._auto_node()
        k.save_json(k.NODE_FILE, {"version": "1.6.9"})
        self.assertIn("cannot update it: it does not run as a systemd service", k.node_note())

    def test_two_nodes_or_none(self):
        self.main["second.service"] = 42
        self.run_node(42, "0::/system.slice/second.service\n")
        self.assertEqual(up.node(), 1)
        self.unchanged()
        shutil.rmtree(self.proc)
        self.assertEqual(up.node(), 0)
        self.unchanged()

    def test_replaced_since_the_start(self):
        shutil.rmtree(self.proc)
        self.run_node(41, exe=self.path + " (deleted)")
        self.assertIn("was replaced", up._find_node()[1])
        self.assertEqual(up.node(), 1)
        self.unchanged()

    def test_a_link_is_not_followed(self):
        other = self.dir + "/other"
        os.rename(self.path, other)
        os.symlink(other, self.path)
        self.assertRaises(RuntimeError, up._put_program, other, self.path)
        self.assertEqual(sorted(os.listdir(self.dir)), ["keryxd", "other"])

    def test_watched_after_the_restart(self):
        for pids, good in (([7] * 9, True), ([7, 7, 8, 8, 8, 8, 8, 8, 8], False), ([7, 0, 0, 0, 0, 0, 0, 0, 0], False)):
            clock, it = [0.0], iter(pids)
            with mock.patch.object(up, "time") as t, mock.patch.object(up, "_main_pid", lambda u: next(it)), \
                    mock.patch.object(up, "NODE_CHECK", 30):
                t.monotonic = lambda: clock[0]
                t.sleep = lambda s: clock.__setitem__(0, clock[0] + s)
                self.assertEqual(self.real_keeps_running("keryxd.service"), good)

    def test_notice(self):
        k.save_json(k.NODE_FILE, {"version": "1.7.0"})
        k.save_json(k.STATE_FILE, {"node_latest": "1.7.0-PoM"})
        self.assertEqual(k.node_note(), "")
        k.save_json(k.STATE_FILE, {"node_latest": "1.7.1-PoM"})
        self.assertIn("sudo keryx-update node", k.node_note())
        k.save_json(k.RIG_FILE, {"mode": "solo", "node_host": "192.168.1.20"})
        self.assertIn("install.sh --node", k.node_note())
        k.save_json(k.RIG_FILE, {"mode": "pool"})
        self.assertEqual(k.node_note(), "")


if __name__ == "__main__":
    unittest.main()
