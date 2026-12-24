"""Tests for a reliable first setup: retry after a failed install, limit on wrong setup codes, space for the AI models.
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import importlib.machinery
import importlib.util
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ.setdefault("KERYX_ROOT", tempfile.mkdtemp(prefix="ks-test-"))   # another test may have set it already
os.environ["KERYX_TEST_NO_SYSTEMD"] = "1"
sys.path.insert(0, BIN)
import keryxos as k  # noqa: E402

os.makedirs(os.path.dirname(k.LOCAL_PROFILE), exist_ok=True)
shutil.copy(os.path.join(BIN, "miner-profile.json"), k.LOCAL_PROFILE)


def load(name):
    ld = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_setup_test", os.path.join(BIN, name))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld))
    ld.exec_module(m)
    return m


web, update, console = load("keryx-web"), load("keryx-update"), load("keryx-console")
WALLET = "keryx:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc65uyeddvzr"      # of the test key 11…11
FORM = {"wallet": WALLET, "worker": "rig1", "mode": "pool", "pool_pick": "other", "server": "stratum+tcp://pool.example:1",
        "tier": "auto", "auto_update": "1"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def clean():
    for p in (k.RIG_FILE, k.STATE_FILE, k.UPDATE_FILE, web.PIN_FILE):
        if os.path.exists(p):
            os.remove(p)


class SetupCase(unittest.TestCase):
    def setUp(self):
        clean()
        self.addCleanup(clean)
        web.JOB.update(state="idle", log=[], warning="")
        self.addCleanup(lambda: web.HELD and web.HELD.pop("lock").close())
        web.LAST_FORM.clear()
        web.GUARD = web.PinGuard()
        for p in (mock.patch.object(web, "spare_disks", lambda: []), mock.patch.object(web, "pool_pings", lambda: {}),
                  mock.patch.object(k, "space_problem", lambda *a, **kw: "")):
            p.start()
            self.addCleanup(p.stop)
        self.srv = web.Server(("127.0.0.1", 0), web.H)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)

    def req(self, path, form=None):
        data = urllib.parse.urlencode(form).encode() if form else None
        try:
            r = self.http.open(f"http://127.0.0.1:{self.srv.server_port}{path}", data=data, timeout=10)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            return r.status, r.headers.get("Location") or "", r.read().decode()

    def install(self, miner_ok, **extra):
        """Press INSTALL with a stand-in for keryx-update, and wait until the job is over."""
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[-1])
            if cmd[-1] == "install" and miner_ok:
                k.save_json(k.STATE_FILE, {"miner_kind": "official", "miner_version": "0.6.5-PoM"})
            rc = 0 if cmd[-1] == "sentinel" or miner_ok else 1
            return types.SimpleNamespace(returncode=rc, stdout="" if rc == 0 else "[keryx-os] no network\n", stderr="")
        with mock.patch.object(web, "subprocess", types.SimpleNamespace(run=run)), \
                mock.patch.object(k, "systemctl", lambda *a: True):
            res = self.req("/", {**FORM, "pin": web.pin(), "go": "install", **extra})
            end = time.time() + 5
            while web.JOB["state"] == "running" and time.time() < end:
                time.sleep(0.01)
        return res, calls


class Retry(SetupCase):
    def test_failed_install_can_be_repeated_from_the_phone(self):
        code = web.pin()
        (status, where, _), _ = self.install(miner_ok=False)
        self.assertEqual((status, where, web.JOB["state"]), (303, "/install", "failed"))
        self.assertEqual(k.rig()["wallet"], WALLET)
        for _ in range(2):                                   # looking at the error does not make it go away
            self.assertIn("no network", self.req("/")[2])
        self.assertIn("SETUP CODE", self.req("/?retry=1")[2])
        self.assertIn(code, console.screen())                # the rig screen still shows the code that is asked for
        status, _, page = self.req("/?pin=" + code)
        self.assertEqual(status, 200)
        self.assertIn(WALLET, page)                          # already filled in
        _, calls = self.install(miner_ok=True)
        self.assertEqual((calls, web.JOB["state"]), (["sentinel", "install"], "done"))
        self.assertEqual(self.req("/")[0], 302)              # finished: on to Sentinel
        self.assertNotIn("setup code", console.screen())

    def test_setup_is_still_open_after_a_power_cut(self):
        k.save_json(k.RIG_FILE, {"wallet": WALLET})          # wallet saved, but the miner never got installed
        self.assertEqual(self.req("/?pin=" + web.pin())[0], 200)
        k.save_json(k.STATE_FILE, {"miner_version": "0.6.5-PoM"})
        self.assertEqual(self.req("/?pin=000000")[0], 302)

    def test_disk_is_not_erased_again_without_asking(self):
        with mock.patch.object(web, "spare_disks", lambda: [{"name": "sdb", "size": 10**12, "model": "", "tran": ""}]):
            _, calls = self.install(miner_ok=False, disk="sdb", erase_ok="1")
        self.assertEqual(calls[0], "sdb")
        self.assertFalse({"disk", "erase_ok", "pin"} & set(web.LAST_FORM))

    def test_only_one_install_at_a_time(self):
        self.assertTrue(web.claim_job(FORM))
        self.assertFalse(web.claim_job(FORM))
        self.assertEqual(self.req("/", {**FORM, "pin": web.pin(), "go": "install"})[:2], (303, "/install"))


class DriverAndSetup(SetupCase):
    """The rig restarts after the driver install: that and the setup keep out of each other's way."""

    def test_no_install_while_the_driver_is_installed(self):
        busy = k.try_lock(k.SETUP_LOCK)
        self.addCleanup(busy.close)
        self.assertIsNone(web.claim_job(FORM))
        self.assertEqual(web.JOB["state"], "idle")
        busy.close()
        self.assertTrue(web.claim_job(FORM))

    def test_lock_is_held_during_the_setup_only(self):
        held = []

        def run(cmd, **kw):
            held.append(k.try_lock(k.SETUP_LOCK) is None)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        for problem in (None, OSError("x")):
            self.assertTrue(web.claim_job(FORM))
            with mock.patch.object(web, "subprocess", types.SimpleNamespace(run=run)), \
                    mock.patch.object(k, "write_rig", side_effect=problem), mock.patch.object(k, "systemctl", lambda *a: True):
                web.run_job({"wallet": WALLET}, "")
            free = k.try_lock(k.SETUP_LOCK)
            self.assertIsNotNone(free)
            free.close()
        self.assertEqual(held, [True, True])

    def test_miner_that_does_not_start_is_not_called_ready(self):
        for rc, gpus, says in ((0, "", "RIG READY"), (2, "", "no NVIDIA card answers"), (2, "RTX 3090,8.6,620", "did not start.")):
            self.assertTrue(web.claim_job(FORM))
            with mock.patch.object(web, "subprocess", types.SimpleNamespace(run=lambda c, **kw: types.SimpleNamespace(
                    returncode=rc if "install" in c else 0, stdout="", stderr=""))), mock.patch.object(k, "write_rig"), \
                    mock.patch.object(k, "systemctl", lambda *a: True), mock.patch.dict(os.environ, KERYX_TEST_GPUS=gpus):
                web.run_job({"wallet": WALLET}, "")
            page = web.install_page()
            self.assertEqual(web.JOB["state"], "done")
            self.assertIn(says, page)
            self.assertEqual("RIG READY" in page, rc == 0)


class SetupCode(SetupCase):
    def test_guessing_is_stopped(self):
        good = web.pin()
        bad = "111111" if good != "111111" else "222222"
        self.assertEqual([self.req("/?pin=" + bad)[0] for _ in range(7)], [403] * 4 + [429] * 3)
        self.assertEqual(self.req("/?pin=" + good)[0], 429)   # otherwise guessing could simply go on
        self.assertEqual(self.req("/", {**FORM, "pin": good, "go": "install"})[0], 429)
        self.assertFalse(k.rig())

    def test_limits_per_address_and_in_total(self):
        good = web.pin()
        bad = "111111" if good != "111111" else "222222"
        g = web.PinGuard()
        for _ in range(5):
            g.check(bad, "10.0.0.1", now=100)
        self.assertEqual(g.check(good, "10.0.0.1", now=110), (False, 50))
        self.assertEqual(g.check(good, "10.0.0.2", now=110), (True, 0))      # the owner's phone still gets in
        self.assertEqual(g.check(good, "10.0.0.1", now=161), (True, 0))      # and a minute later everybody
        for i in range(500):                                                 # many addresses do not help
            g.check(bad, f"10.0.1.{i}", now=200)
        self.assertEqual(len(g.fails), g.TOTAL)
        self.assertFalse(g.check(good, "10.0.0.2", now=201)[0])

    def test_empty_and_odd_codes(self):
        g = web.PinGuard()
        for _ in range(50):
            self.assertEqual(g.check("", "10.0.0.1"), (False, 0))
        self.assertEqual(g.check("é", "10.0.0.1"), (False, 0))


def machine(vram, ram=64, free=10**4):
    """A pretend rig: VRAM of the cards in MiB, system memory in GB, free space for models in GB."""
    p = mock.patch.dict(os.environ, KERYX_TEST_VRAM=vram, KERYX_TEST_RAM_GB=str(ram))
    q = mock.patch.object(k, "models_free_gb", lambda: float(free))
    return p, q


def model_file(case, folder, gb):
    """A (sparse) model file of the given size."""
    path = os.path.join(k.MODELS, folder)
    os.makedirs(path, exist_ok=True)
    case.addCleanup(shutil.rmtree, path, True)
    with open(path + "/model.gguf", "wb") as f:
        f.truncate(int(gb * 1e9))


def upgrade_over(case):
    """Only one model per tier (see tests/test_upgrade.py for the time before that)."""
    p = mock.patch.dict(k._NETWORK, over=True)
    p.start()
    case.addCleanup(p.stop)


class AutoTier(unittest.TestCase):
    def setUp(self):
        upgrade_over(self)

    def tier(self, vram, ram=64, free=10**4, **rig):
        p, q = machine(vram, ram, free)
        with p, q:
            return k.auto_tier(rig)

    def flags(self, vram, **rig):
        p, q = machine(vram)
        with p, q:
            return k.tier_args(rig, k.profile()["miners"]["official"])

    def test_every_card_class_gets_its_tier(self):
        for vram, want in (("8192", "very-light"), ("12288", "light"), ("16376", "default"), ("24564", "high"), ("32607", "very-high"),
                           ("49140", "ultra"), ("81559", "very-ultra"), ("97887", "max"), ("143771", "very-max")):
            self.assertEqual(self.tier(vram, ram=256), want, vram)
        self.assertEqual(self.tier("8192,24564,12288"), "high")              # the biggest card sets the ceiling

    def test_flags_for_the_official_miner(self):
        self.assertEqual(self.flags("24564", tier="auto"), ["--high"])
        self.assertEqual(self.flags("24564"), ["--high"])
        self.assertEqual(self.flags("16376"), [])                            # the 16 GB tier has no flag
        self.assertEqual(self.flags(""), [])                                 # no card known: never ask for a huge model
        self.assertEqual(self.flags("24564", tier="light"), ["--light"])     # picked by hand stays as it is
        for own in ("--very-high", "--force-model light,high", "--force-model=light", "--foo --light"):
            self.assertEqual(self.flags("24564", extra_args=own), [], own)   # the miner refuses two tier flags
        self.assertEqual(self.flags("24564", extra_args="--resident-tree"), ["--high"])

    def test_picked_cards_only(self):
        self.assertEqual(self.tier("8192,24564", devices="0"), "very-light")
        self.assertEqual(self.tier("8192,24564", devices="0,1"), "high")

    def test_not_enough_system_memory(self):
        self.assertEqual(self.tier("49140", ram=16), "very-high")
        self.assertEqual(self.tier("49140", ram=33), "ultra")
        self.assertEqual(self.tier("143771", ram=67), "max")
        self.assertEqual(self.tier("97887", ram=16), "max")                  # this tier needs no extra memory

    def test_not_enough_space(self):
        self.assertEqual(self.tier("24564", free=16), "default")
        self.assertEqual(self.tier("24564", free=15), "light")               # default would leave no space for miner updates
        self.assertEqual(self.tier("24564", free=6), "very-light")           # better than nothing
        self.assertIsNone(self.tier("24564", free=2))
        self.assertEqual(self.tier("8192,24564", free=20), "default")        # both models have to fit: 4.5 + 16.5 do not

    def test_downloaded_models_are_kept(self):
        model_file(self, "Gemma-4-26B-A4B-IQ3_M", 12.4)
        self.assertEqual(self.tier("24564", free=6), "default")              # an older rig with a small stick mines on
        self.assertEqual(self.tier("24564", free=30), "high")
        model_file(self, "Cerno-27B", 10)
        self.assertEqual(self.tier("24564", free=8), "high")                 # goes on with a download that broke off
        model_file(self, "Cerno-27B", 16.4)
        self.assertEqual(self.tier("24564", free=0.1), "high")               # complete: a full stick changes nothing

    def test_start_command_of_the_miner(self):
        run = load("keryx-miner-run")
        clean()
        self.addCleanup(clean)
        cur = os.path.join(k.MINER_DIR, "current")
        os.makedirs(cur, exist_ok=True)
        self.addCleanup(shutil.rmtree, k.MINER_DIR)
        for name in ("keryx-miner", "run.sh"):
            open(os.path.join(cur, name), "w").close()
        self.addCleanup(os.chdir, os.getcwd())
        for kind, vram, want in (("official", "24564", ["--high"]), ("official", "", []), ("suprnova", "24564", None)):
            k.save_json(k.RIG_FILE, {"wallet": WALLET, "miner": kind, "mode": "pool", "tier": "auto"})
            k.save_json(k.STATE_FILE, {"miner_kind": kind, "miner_version": "1"})
            p, q = machine(vram)
            with p, q, mock.patch.object(run.os, "execve") as start, mock.patch.object(run.time, "sleep") as sleep:
                run.main()
            args = start.call_args[0][1]
            if kind == "suprnova":                                           # has its own auto mode
                self.assertEqual(args[args.index("--tier") + 1], "auto")
            else:
                self.assertEqual([a for a in args if a in {"--" + n for n, *_ in k.TIER_MODELS}], want)
                self.assertEqual(sleep.called, not vram)                     # waits for the driver, but not forever


class LaterMiner(unittest.TestCase):
    """A miner that is newer than our table of models may use other ones."""

    def setUp(self):
        upgrade_over(self)
        clean()
        self.addCleanup(clean)
        t = tempfile.mkdtemp(prefix="ks-models-")
        self.addCleanup(shutil.rmtree, t)
        for p in (mock.patch.object(k, "MODELS", t), mock.patch.dict(os.environ, KERYX_TEST_VRAM="24564", KERYX_TEST_RAM_GB="32")):
            p.start()
            self.addCleanup(p.stop)

    def tier(self, version, folder, gb, free=13, kind="official"):
        k.save_json(k.STATE_FILE, {"miner_kind": kind, "miner_version": version})
        path = os.path.join(k.MODELS, folder)
        os.makedirs(path)
        with open(path + "/model.gguf", "wb") as f:
            f.truncate(int(gb * 1e9))                        # takes no real space
        try:
            return k.auto_tier({"tier": "auto"}, free)
        finally:
            shutil.rmtree(path)

    def test_its_models_count(self):
        self.assertEqual(self.tier("0.7.0", "Some-Newer-27B", 17), "high")
        self.assertEqual(self.tier("0.7.0", "Some-Newer-27B", 2), "light")                  # not enough: 14.5 GB are missing
        self.assertEqual(self.tier("0.7.0", "Some-Newer-27B", 17, free=0.5), "high")

    def test_others_do_not(self):
        self.assertEqual(self.tier("0.6.5", "Some-Newer-27B", 17), "light")                 # that miner cannot use it
        self.assertEqual(self.tier("0.7.0", "Qwen3.6-27B", 17, free=0.5), "default")        # left over from before: can be deleted
        self.assertEqual(self.tier("0.7.0", "Some-Newer-27B", 17, free=14, kind="suprnova"), "light")


class Space(unittest.TestCase):
    def setUp(self):
        upgrade_over(self)

    def need(self, vram, tier="auto", ram=64):
        p, q = machine(vram, ram)
        with p, q:
            return round(sum(t[2] for t in k.setup_models({"tier": tier})), 1)

    def test_size_follows_cards_and_tier(self):
        self.assertEqual([t[0] for t in k.TIER_MODELS], [n for n, _ in k.TIERS if n != "auto"])
        self.assertEqual(self.need("8192"), 4.5)
        self.assertEqual(self.need("24564,24564"), 16.5)                     # the same model is stored once
        self.assertEqual(self.need("8192,24564"), 21.0)
        self.assertEqual(self.need("24564", tier="light"), 9.5)
        self.assertEqual(self.need("8192", tier="very-max"), 4.5)            # a small card gets a smaller tier
        self.assertEqual(self.need("49140", ram=16), 23.8)                   # what auto will really pick
        self.assertEqual(self.need(""), 4.5)

    def test_wizard_stops_when_the_models_do_not_fit(self):
        form = {**FORM, "step": "2", "go": "next", "tier": "high", "miner": "official"}
        disk = [{"name": "sdb", "size": 500 * 10**9, "model": "", "tran": ""}]
        p, q = machine("24564", free=6)
        with p, q, mock.patch.object(web, "spare_disks", lambda: disk):
            page = web.wizard(form)
            self.assertIn("about 20 GB needed, 6 GB free", page)
            self.assertIn("make room for the models myself", page)
            self.assertIn("biggest model that fits", web.wizard({**form, "tier": "auto"}))
            self.assertIn("CHECK AND INSTALL", web.wizard({**form, "space_ok": "1"}))
            self.assertIn("CHECK AND INSTALL", web.wizard({**form, "disk": "sdb", "erase_ok": "1"}))
            page = web.wizard({**form, "disk": "sdb"})                        # not confirmed: stay on this page
            self.assertIn("may be erased", page)
            self.assertIn("STORAGE FOR AI MODELS", page)

    def test_only_what_is_missing_needs_space(self):
        p, q = machine("24564", free=6)
        with p, q:
            model_file(self, "Some-Old-Model", 30)
            self.assertIn("20 GB needed", k.space_problem({"tier": "high"}))
            model_file(self, "Cerno-27B", 14)
            self.assertEqual(k.space_problem({"tier": "high"}), "")


class Updates(unittest.TestCase):
    def setUp(self):
        clean()
        self.addCleanup(clean)
        os.makedirs(k.ETC, exist_ok=True)
        rel = {"tag_name": "v0.6.5-PoM"}
        self.done = []
        for name, fn in (("sentinel", lambda: 0), ("os_tools", lambda: 0), ("install", lambda: self.done.append(1) or 0)):
            p = mock.patch.object(update, name, fn)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(k, "latest_release", lambda repo: rel)
        p.start()
        self.addCleanup(p.stop)

    def test_timer_finishes_a_broken_off_install(self):
        for rig, installs in (({}, 0), ({"wallet": WALLET, "auto_update": False}, 0), ({"wallet": WALLET, "auto_update": True}, 1)):
            self.done.clear()
            k.save_json(k.RIG_FILE, rig)
            self.assertEqual(update.auto(), 0)
            self.assertEqual(len(self.done), installs, rig)

    def test_second_update_waits_for_the_first(self):
        lock = update._lock()
        code = ("import importlib.machinery as m, importlib.util as u, sys\n"
                "l = m.SourceFileLoader('up', sys.argv[1]); x = u.module_from_spec(u.spec_from_loader('up', l)); l.exec_module(x)\n"
                "x._lock(); print('GOT IT', flush=True)")
        p = subprocess.Popen([sys.executable, "-c", code, os.path.join(BIN, "keryx-update")], stdout=subprocess.PIPE, text=True)
        try:
            self.assertIn("waiting", p.stdout.readline())
            time.sleep(0.2)
            self.assertIsNone(p.poll())
            lock.close()
            self.assertIn("GOT IT", p.communicate(timeout=10)[0])
        finally:
            lock.close()
            if p.poll() is None:
                p.kill()
                p.communicate()


OTHER = "keryx:qrxpcusyrxjxghfdumcxm2rqw4dhe3n9hyqpvgn2wfyldltf99w2xhnajuhte"
# Made by the real web wallet for WALLET and a rig with the public key 22...22 (from the tests of the official miner).
RIG_KEY = "22" * 32
CODE = ("f3cf9bfc6a29ba5608ebe777ff9e1f87d5bc3f80ab58e3040995631bfc16ab21"
        "8b388c9b2d44140fc9448e639dc81c51ba475a780d1eaecc443c613e6d787c9e")
SOLO = {"wallet": WALLET, "worker": "rig1", "mode": "solo", "miner": "official", "tier": "high",
        "server": "grpc://192.168.1.20:22110", "node_host": "192.168.1.20"}


class Wallet(SetupCase):
    def test_every_single_typo_is_noticed(self):
        self.assertEqual([k.wallet_key(a)[0] for a in (WALLET, OTHER)], [0, 0])
        for i in range(6, len(WALLET)):
            for c in "qpz9b1Q":
                if c != WALLET[i]:
                    self.assertIsNone(k.wallet_key(WALLET[:i] + c + WALLET[i + 1:]))
            self.assertIsNone(k.wallet_key(WALLET[:i] + WALLET[i + 1:]))                 # a letter is missing
            if i + 1 < len(WALLET) and WALLET[i] != WALLET[i + 1]:                       # two are swapped
                self.assertIsNone(k.wallet_key(WALLET[:i] + WALLET[i + 1] + WALLET[i] + WALLET[i + 2:]))
        for bad in ("", None, "keryx:", WALLET[6:], "kaspa:" + WALLET[6:], WALLET + ".rig1", WALLET + "\n", "keryx:" + "q" * 60):
            self.assertIsNone(k.wallet_key(bad), bad)

    def test_the_setup_page_refuses_it(self):
        bad = WALLET[:20] + ("q" if WALLET[20] != "q" else "p") + WALLET[21:]
        (status, _, page), calls = self.install(miner_ok=True, wallet=bad)
        self.assertEqual((status, calls, k.rig()), (200, [], {}))
        self.assertIn("a letter may be wrong", page)
        self.assertIn('name="step" value="0"', page)


class Solo(SetupCase):
    def setUp(self):
        super().setUp()
        for d in (k.ESCROW_DIR, k.MINER_DIR):
            shutil.rmtree(d, ignore_errors=True)
            self.addCleanup(shutil.rmtree, d, True)
        self.key = mock.patch.object(k, "escrow_pubkey", lambda: RIG_KEY)

    def fixed_key(self):
        os.makedirs(k.ESCROW_DIR, exist_ok=True)
        self.key.start()
        self.addCleanup(self.key.stop)

    def test_code_of_the_real_wallet(self):
        self.fixed_key()
        self.assertEqual(k.cert_problem(WALLET, CODE), "")
        self.assertIn("does not belong", k.cert_problem(OTHER, CODE))
        for i in (0, 63, 64, 127):
            self.assertIn("does not belong", k.cert_problem(WALLET, CODE[:i] + ("0" if CODE[i] != "0" else "1") + CODE[i + 1:]))
        for bad in ("0" * 128, "f" * 128, CODE[:-2], CODE + "00"):
            self.assertTrue(k.cert_problem(WALLET, bad))
        with mock.patch.object(k, "escrow_pubkey", lambda: "33" * 32):                    # another rig
            self.assertIn("does not belong", k.cert_problem(WALLET, CODE))
        for text in (CODE, CODE.upper(), f" {CODE[:60]}\n{CODE[60:]} ", "--escrow-cert " + CODE, "--escrow-cert=" + CODE):
            self.assertEqual(k.read_cert(text), CODE)
        for text in ("", CODE[1:], CODE + "0", "hello"):
            self.assertEqual(k.read_cert(text), "")

    def test_key_of_the_rig(self):
        path = k.ESCROW_DIR + "/escrow.key"
        pub = k.escrow_pubkey()
        with open(path) as f:
            made = f.read()
        self.assertRegex(made, r"\A[0-9a-f]{64}\Z")                                       # what the miner expects
        self.assertEqual((os.stat(path).st_mode & 0o777, os.stat(k.ESCROW_DIR).st_mode & 0o777), (0o600, 0o700))
        self.assertEqual((k.escrow_pubkey(), os.listdir(k.ESCROW_DIR)), (pub, ["escrow.key"]))    # stays the same
        with open(path, "w") as f:
            f.write("11" * 32 + "\n")
        self.assertEqual(k.escrow_pubkey(), k.wallet_key(WALLET)[1].hex())                 # known pair of the miner's tests
        self.assertEqual(k.solo_problem(SOLO), "")                                         # own address: signs for itself
        self.assertTrue(k.solo_problem({**SOLO, "wallet": OTHER}))
        with open(path, "w") as f:
            f.write("damaged")
        self.assertIn("damaged", k.cert_problem(WALLET, CODE))
        with open(path) as f:
            self.assertEqual(f.read(), "damaged")                                          # never replaced

    def test_setup_on_the_phone(self):
        self.fixed_key()
        solo = {"mode": "solo-net", "node_host": "192.168.1.20"}
        page = self.req("/", {**FORM, **solo, "pin": web.pin(), "step": "2", "go": "next"})[2]
        self.assertIn(RIG_KEY, page)
        for code, why in (("", "still has to be authorised"), ("abc", "128 characters"), ("0" * 128, "does not belong")):
            (status, _, page), calls = self.install(miner_ok=True, solo_code=code, **solo)
            self.assertEqual((status, calls, k.rig()), (200, [], {}))
            self.assertIn(why, page)
            self.assertIn('name="step" value="3"', page)
            self.assertIn(RIG_KEY, page)
        (status, _, _), calls = self.install(miner_ok=False, solo_code="--escrow-cert " + CODE, **solo)
        self.assertEqual((status, calls), (303, ["sentinel", "install"]))
        self.assertEqual((k.saved_cert(), k.rig()["mode"], k.solo_problem(k.rig())), (CODE, "solo", ""))
        _, calls = self.install(miner_ok=True, **solo)                                     # again: no code needed now
        self.assertEqual((calls, web.JOB["state"]), (["sentinel", "install"], "done"))

    def test_address_that_cannot_mine_solo(self):
        f = {**FORM, "mode": "solo-net", "node_host": "192.168.1.20", "pin": web.pin(), "go": "next"}
        with mock.patch.object(k, "wallet_key", lambda a: (1, b"")):
            page = self.req("/", {**f, "step": "0"})[2]
            self.assertIn('name="step" value="1"', page)               # not stuck on the wallet page
            page = self.req("/", {**f, "step": "1"})[2]
            self.assertIn("Pick a pool", page)
            self.assertIn('name="step" value="1"', page)
            self.assertIn('name="step" value="2"', self.req("/", {**f, "step": "1", "mode": "pool"})[2])

    def test_pool_needs_nothing(self):
        self.assertNotIn("AUTHORISE", self.req("/", {**FORM, "pin": web.pin(), "step": "2", "go": "next"})[2])
        _, calls = self.install(miner_ok=True)
        self.assertEqual(calls, ["sentinel", "install"])
        self.assertFalse(os.path.exists(k.ESCROW_DIR))

    def wizard(self, *answers, **old):
        """keryx-setup in the terminal with these answers."""
        setup, said = load("keryx-setup"), []
        k.save_json(k.RIG_FILE, old)
        left = iter(answers)
        with mock.patch("builtins.input", lambda q: next(left)), mock.patch("builtins.print", lambda *a, **kw: said.append(" ".join(map(str, a)))), \
                mock.patch.object(k, "port_open", lambda *a: False):
            self.assertEqual(setup.main(), 0)
        self.assertEqual(list(left), [])
        return "\n".join(said)

    def test_setup_in_the_terminal(self):
        self.fixed_key()
        said = self.wizard(WALLET[:-1] + "q", WALLET, "rig1", "2", "1", "192.168.1.20", "0" * 128, "", "1", "", "y")
        self.assertIn(RIG_KEY, said)
        self.assertIn("will not start", said)
        self.assertTrue(k.solo_problem(k.rig()))
        self.wizard("", "", "2", "1", "", "0" * 128, CODE, "1", "", "y", **k.rig())
        self.assertEqual(k.solo_problem(k.rig()), "")
        self.assertIn("already authorised", self.wizard("", "", "2", "1", "", "1", "", "y", **k.rig()))

    def test_code_from_the_extra_arguments_is_taken_over(self):
        self.fixed_key()
        self.wizard("", "", "2", "1", "", "1", "", "y", **{**SOLO, "extra_args": f"--foo 1 --escrow-cert {CODE}"})
        self.assertEqual((k.saved_cert(), k.rig()["extra_args"]), (CODE, "--foo 1"))

    def start(self, **rig):
        """(exit code, None) of keryx-miner-run, or (None, arguments) if it starts the miner."""
        run, started = load("keryx-miner-run"), []
        k.save_json(k.RIG_FILE, {**SOLO, **rig})
        cur = k.MINER_DIR + "/current"
        for f in ("keryx-miner", "run.sh"):
            os.makedirs(cur, exist_ok=True)
            open(f"{cur}/{f}", "w").close()
        k.save_json(k.STATE_FILE, {"miner_kind": k.rig()["miner"], "miner_version": "1"})
        self.addCleanup(os.chdir, os.getcwd())
        with mock.patch.object(run.os, "execve", lambda p, a, e: started.append(a[1:])), mock.patch("sys.stderr"):
            rc = run.main()
        return (None, started[0]) if started else (rc, None)

    def test_miner_start(self):
        self.fixed_key()
        self.assertEqual(self.start(), (78, None))                    # systemd does not try that again and again
        self.assertIsNotNone(self.start(extra_args="--escrow-cert " + CODE)[1])
        self.assertEqual(self.start(extra_args="--escrow-cert " + "0" * 128), (78, None))
        k.save_cert(CODE)
        for kind in ("official", "suprnova"):
            args = self.start(miner=kind)[1]
            for opt, f in (("key", "escrow.key"), ("cert", "escrow.cert"), ("state", "escrow_state.json")):
                self.assertEqual(args.count(f"--escrow-{opt}-file"), 1)
                self.assertEqual(args[args.index(f"--escrow-{opt}-file") + 1], f"{k.ESCROW_DIR}/{f}")
        self.assertEqual(self.start(wallet=OTHER), (78, None))        # the code is for the other wallet
        self.assertNotIn("--escrow-cert-file", self.start(mode="pool", wallet=OTHER)[1])
        args = self.start(miner="suprnova", wallet=OTHER, extra_args="--escrow-dir /mine")[1]
        self.assertNotIn("--escrow-key-file", args)                   # looked after by hand


class Connections(SetupCase):
    def silent(self, ip, data=b""):
        s = socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=5, source_address=(ip, 0))
        self.addCleanup(s.close)
        s.sendall(data)
        return s

    def end(self, s, drip=b""):
        """Seconds until the rig closes the connection."""
        t = time.monotonic()
        s.settimeout(0.05)
        while time.monotonic() - t < 5:
            try:
                if drip:
                    s.sendall(drip)
                if not s.recv(1000):
                    break
            except TimeoutError:
                pass
            except OSError:
                break
        return time.monotonic() - t

    def test_one_device_cannot_block_the_setup(self):
        with mock.patch.object(web, "SILENT_S", 1):
            before = threading.active_count()
            socks = [self.silent("127.0.0.2") for _ in range(100)]
            time.sleep(0.2)
            self.assertLessEqual(threading.active_count() - before, web.MAX_CONN_IP)
            self.assertEqual(self.req("/")[0], 200)                    # from 127.0.0.1
            self.assertLess(self.end(socks[0]), 4)
            for _ in range(web.MAX_CONN_IP * 2):
                self.assertEqual(self.req("/")[0], 200)
            end = time.monotonic() + 15
            while (self.srv.slots.open or self.srv.since) and time.monotonic() < end:
                time.sleep(0.05)
        self.assertEqual((self.srv.slots.open, len(self.srv.since)), ({}, 0))      # every place is free again

    def test_drop_by_drop(self):
        with mock.patch.object(web, "REQUEST_S", 1):
            self.assertLess(self.end(self.silent("127.0.0.2", b"GET / HTTP/1.1\r\nX: "), drip=b"x"), 3)
            endless = b"POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n"  # must not be read without end
            self.assertLess(self.end(self.silent("127.0.0.3", endless), drip=b"x" * 1000), 3)


class ModelsDisk(SetupCase):
    LINE = "UUID=1-2 /var/lib/keryx/models ext4 defaults,noatime,nofail 0 2\n"

    def fstab(self, text):
        path = k.ROOT + "/etc/fstab"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("UUID=9 / ext4 defaults 0 1\n\n" + text)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))

    def test_only_a_missing_data_disk_is_a_problem(self):
        self.assertEqual(k.models_disk_problem(), "")                  # no fstab at all
        self.fstab("# " + self.LINE)
        self.assertEqual(k.models_disk_problem(), "")
        self.fstab(self.LINE)
        self.assertIn("not there", k.models_disk_problem())
        with mock.patch.object(k.os.path, "ismount", lambda p: p == k.MODELS):
            self.assertEqual(k.models_disk_problem(), "")

    def test_miner_waits_and_goes_on_by_itself(self):
        self.fstab(self.LINE)
        run, waits = load("keryx-miner-run"), []

        def sleep(s):
            waits.append(s)
            if len(waits) == 3:
                self.fstab("")                                         # as if it was mounted now
        with mock.patch.object(run, "time", types.SimpleNamespace(sleep=sleep)), mock.patch("builtins.print") as said:
            run.wait_for_models_disk()
        self.assertEqual((len(waits), said.call_count), (3, 1))

    def test_stop_while_waiting(self):
        self.fstab(self.LINE)
        run = load("keryx-miner-run")
        with mock.patch.object(run.time, "sleep", mock.Mock(side_effect=KeyboardInterrupt)), mock.patch("builtins.print"):
            self.assertEqual(run.main(), 0)

    def test_the_rig_screen_says_so(self):
        k.save_json(k.RIG_FILE, {"wallet": WALLET})
        k.save_json(k.STATE_FILE, {"miner_version": "1"})
        self.assertNotIn("disk for the AI models", console.screen())
        self.fstab(self.LINE)
        self.assertIn("disk for the AI models is not there", console.screen())

    def test_service_starts_after_the_disk(self):
        with open(os.path.join(os.path.dirname(HERE), "systemd", "keryx-miner.service")) as f:
            after = [line for line in f if line.startswith("After=")]
        self.assertIn("var-lib-keryx-models.mount", after[0])


class KeptSettings(SetupCase):
    def test_settings_made_by_hand_survive_a_new_setup(self):
        setup = load("keryx-setup")
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "worker": "rig1", "mode": "pool", "miner": "official", "devices": "0,2", "line": "modern"})
        with mock.patch("builtins.input", lambda q: ""), mock.patch("builtins.print"), mock.patch.object(k, "ping_pools", lambda: {}), \
                mock.patch.object(k, "port_open", lambda *a: False), mock.patch.dict(os.environ, KERYX_TEST_GPUS=""):
            self.assertEqual(setup.main(), 0)
        self.assertEqual((k.rig()["devices"], k.rig()["line"]), ("0,2", "modern"))


class StartProblem(SetupCase):
    def test_the_message_goes_away_when_it_is_solved(self):
        k.save_json(k.STATE_FILE, {"miner_version": "1"})
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "mode": "solo"})
        self.assertIn("authorised for solo", console.screen())
        k.save_json(k.RIG_FILE, {"wallet": WALLET, "mode": "pool"})
        self.assertNotIn("authorised for solo", console.screen())

    def test_not_set_up_yet_is_no_problem(self):
        self.assertEqual(k.start_problem(), "")


class Uninstall(unittest.TestCase):
    """The real script in a temp folder. systemctl, userdel and id are stand-ins, nothing of this PC is touched."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ks-uninstall-")
        self.addCleanup(shutil.rmtree, self.root)
        self.bin = self.root + "/stubs"
        os.makedirs(self.bin)
        for name, body in (("systemctl", f'echo "$*" >> {self.root}/systemctl'), ("getent", "exit 0"),
                           ("userdel", f'echo "$1" >> {self.root}/userdel'), ("id", "echo 0"), ("mountpoint", "exit 1"), ("umount", "exit 9")):
            self.stub(name, body)
        for f in ("opt/keryx/bin/x", "etc/keryx/rig.json", "var/lib/keryx/models/m.gguf"):
            self.write(f, "x")

    def stub(self, name, body):
        with open(f"{self.bin}/{name}", "w") as f:
            f.write(f"#!/bin/sh\n{body}\n")
        os.chmod(f"{self.bin}/{name}", 0o755)

    def write(self, path, text):
        os.makedirs(os.path.dirname(f"{self.root}/{path}"), exist_ok=True)
        with open(f"{self.root}/{path}", "w") as f:
            f.write(text)

    def run_it(self, *args):
        p = subprocess.run(["bash", os.path.join(os.path.dirname(HERE), "uninstall.sh"), *args], capture_output=True, text=True,
                           env={"PATH": self.bin + ":" + os.environ["PATH"], "KERYX_ROOT": self.root})
        there = {d: os.path.exists(f"{self.root}/{d}") for d in ("opt/keryx", "var/lib/keryx")}
        saved = sorted(os.listdir(self.root + "/root")) if os.path.isdir(self.root + "/root") else []
        return p.returncode, p.stdout, list(there.values()), saved

    def read(self, name):
        with open(f"{self.root}/{name}") as f:
            return f.read().splitlines()

    def test_all_services_go(self):
        units = [u for u in os.listdir(os.path.join(os.path.dirname(HERE), "systemd")) if u.endswith((".service", ".timer"))]
        self.assertGreater(len(units), 9)
        for u in units + ["keryx-node.service"]:                             # the last one was made by the owner
            self.write("etc/systemd/system/" + u, "x")
        self.run_it()
        self.assertEqual(os.listdir(self.root + "/etc/systemd/system"), ["keryx-node.service"])
        self.assertEqual({c for c in self.read("systemctl") if c.startswith("disable")}, {"disable --now " + u for u in units})

    def test_users_only_go_with_all(self):
        self.run_it()
        self.assertFalse(os.path.exists(self.root + "/userdel"))
        self.assertNotIn("could not be removed", self.run_it("--all")[1])
        self.assertEqual(self.read("userdel"), ["keryx-dash", "keryx"])
        self.stub("userdel", "exit 8")
        self.assertIn("sudo userdel keryx-dash", self.run_it("--all")[1])
        self.stub("getent", "exit 2")                                        # they are not there: nothing to say
        self.assertNotIn("userdel", self.run_it("--all")[1])

    def test_all_keeps_the_escrow_key(self):
        self.write("var/lib/keryx/miner-state/escrow.key", "secret")
        self.write("var/lib/keryx/miner-state/escrow_state.json", "{}")
        rc, out, there, saved = self.run_it("--all")
        self.assertEqual((rc, there, len(saved)), (0, [False, False], 1))
        keep = f"{self.root}/root/{saved[0]}"
        self.assertIn(keep, out)
        self.assertEqual((sorted(os.listdir(keep)), os.stat(keep).st_mode & 0o777), (["escrow.key", "escrow_state.json"], 0o700))
        with open(keep + "/escrow.key") as f:
            self.assertEqual(f.read(), "secret")

    def test_nothing_is_removed_if_the_key_cannot_be_saved(self):
        self.write("var/lib/keryx/miner-state/escrow.key", "secret")
        self.stub("cp", "exit 1")
        rc, out, there, _ = self.run_it("--all")
        self.assertEqual((rc, there), (1, [True, True]))
        self.assertIn("nothing was removed", out)
        self.assertEqual(self.read("systemctl"), ["stop keryx-miner.service"])          # the services are still set up

    def test_models_on_their_own_disk(self):
        fstab = "UUID=1 / ext4 defaults 0 1\nUUID=2 /var/lib/keryx/models ext4 defaults,noatime,nofail 0 2\nUUID=3 /mnt/x ext4 defaults 0 2\n"
        self.write("etc/fstab", fstab)
        self.stub("mountpoint", "exit 0")
        self.stub("umount", f'echo "$1" $(ls "$1" | wc -l) >> {self.root}/umounted')
        self.run_it()                                                        # the models are kept, so is their disk
        with open(self.root + "/etc/fstab") as f:
            self.assertEqual(f.read(), fstab)
        self.assertEqual(self.run_it("--all")[2], [False, False])
        with open(self.root + "/umounted") as f:
            self.assertEqual(f.read(), f"{self.root}/var/lib/keryx/models 0\n")     # emptied before it was taken out
        with open(self.root + "/etc/fstab") as f:
            self.assertEqual(f.read(), "".join(fstab.splitlines(True)[::2]))

    def test_without_a_key_and_without_all(self):
        for name in ("keryx-update", "keryx-setup", "keryx-control", "something-else"):
            self.write("usr/local/bin/" + name, "x")
        self.assertEqual(self.run_it()[2:], ([False, True], []))
        self.assertEqual(os.listdir(self.root + "/usr/local/bin"), ["something-else"])
        self.write("opt/keryx/bin/x", "x")
        self.assertEqual(self.run_it("--all")[2:], ([False, False], []))


if __name__ == "__main__":
    unittest.main()
