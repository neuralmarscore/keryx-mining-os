"""Tests for keryx-control (farm control). Run from the repository root:  python3 -m unittest discover -s tests -v
Everything runs inside a temp folder (KERYX_ROOT) with fake GPUs; signing uses the openssl command line."""
import base64
import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
ROOT = tempfile.mkdtemp(prefix="kc-test-")
GPU_FILE = os.path.join(ROOT, "gpus.json")
os.environ.update(KERYX_ROOT=ROOT, KERYX_TEST_NO_SYSTEMD="1", KERYX_TEST_GPU_FILE=GPU_FILE)
sys.path.insert(0, BIN)
_ld = importlib.machinery.SourceFileLoader("keryx_control", os.path.join(BIN, "keryx-control"))
kc = importlib.util.module_from_spec(importlib.util.spec_from_loader("keryx_control", _ld))
_ld.exec_module(kc)

CARD = {"uuid": "x", "temp": 60.0, "power": 150.0, "power_limit": 220.0, "pl_min": 100.0, "pl_max": 240.0, "pl_default": 220.0,
        "fan": 50.0, "core": 1800.0, "mem": 7000.0, "core_max": 2100.0, "mem_max": 7001.0, "fan_min": 30, "fan_max": 100, "fans": 2}


def fake_cards(**over):
    cards = [dict(CARD, index=0, name="RTX 3070", uuid="GPU-a"), dict(CARD, index=1, name="RTX 3060", uuid="GPU-b")]
    d = {"cards": cards}
    d.update(over)
    with open(GPU_FILE, "w") as f:
        json.dump(d, f)


def read_gpus():
    with open(GPU_FILE) as f:
        return json.load(f)


def write_gpus(d):
    with open(GPU_FILE, "w") as f:
        json.dump(d, f)


def cards():
    with open(GPU_FILE) as f:
        return {c["index"]: c for c in json.load(f)["cards"]}


class PC:
    """A paired PC, signing with openssl like Sentinel signs in Python."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="pc-")
        self.key = os.path.join(self.dir, "k.pem")
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", self.key], check=True, capture_output=True)
        der = subprocess.run(["openssl", "pkey", "-in", self.key, "-pubout", "-outform", "DER"], check=True, capture_output=True).stdout
        self.pub = base64.b64encode(der[-32:]).decode()
        self.n = int(time.time() * 1000)

    def sign(self, msg):
        m = os.path.join(self.dir, "m")
        with open(m, "wb") as f:
            f.write(msg)
        return subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", self.key, "-rawin", "-in", m],
                              check=True, capture_output=True).stdout

    def req(self, fp, op, args=None, n=None):
        args = args or {}
        self.n = n if n is not None else self.n + 1
        sig = self.sign(kc.canonical(fp, self.n, op, args))
        return {"v": 1, "op": op, "args": args, "key": self.pub, "n": self.n, "sig": base64.b64encode(sig).decode()}


def exchange(port, req):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE                 # the test checks the fingerprint itself, like Sentinel does
    with socket.create_connection(("127.0.0.1", port), timeout=10) as raw, ctx.wrap_socket(raw) as s:
        fp = hashlib.sha256(s.getpeercert(binary_form=True)).hexdigest()
        version = s.version()
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode()), fp, version


class ControlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fake_cards()
        ready = []
        threading.Thread(target=kc.serve, kwargs={"host": "127.0.0.1", "port": 0, "ready": ready}, daemon=True).start()
        for _ in range(200):
            if ready:
                break
            time.sleep(0.05)
        cls.port = ready[0]
        cls.fp = kc.fingerprint()
        cls.pc = PC()
        code = kc.pair_code()
        ans, _, _ = exchange(cls.port, {"v": 1, "op": "pair", "pub": cls.pc.pub, "name": "test-pc",
                                        "mac": kc.pair_mac(code, "pc", cls.fp, cls.pc.pub)})
        assert ans["ok"], ans
        assert hmac.compare_digest(ans["mac"], kc.pair_mac(code, "rig", cls.fp, cls.pc.pub))

    def setUp(self):
        fake_cards()
        kc.save_oc({"confirmed": {}, "trial": None})

    def call(self, op, args=None, pc=None, **kw):
        return exchange(self.port, (pc or self.pc).req(self.fp, op, args, **kw))[0]

    # --- connection and pairing ---
    def test_tls13_and_fingerprint(self):
        ans, fp, version = exchange(self.port, {"v": 1, "op": "hello"})
        self.assertEqual(version, "TLSv1.3")
        self.assertEqual(fp, self.fp)
        self.assertEqual(ans["fp"], self.fp)

    def test_wrong_code_and_code_is_one_time(self):
        other = PC()
        ans, _, _ = exchange(self.port, {"v": 1, "op": "pair", "pub": other.pub, "name": "x",
                                         "mac": kc.pair_mac("ABCDEFGHJK", "pc", self.fp, other.pub)})
        self.assertFalse(ans["ok"])
        code = kc.pair_code()
        ok, _, _ = exchange(self.port, {"v": 1, "op": "pair", "pub": other.pub, "name": "x",
                                        "mac": kc.pair_mac(code, "pc", self.fp, other.pub)})
        self.assertTrue(ok["ok"])
        self.assertNotEqual(kc.pair_code(), code)  # used up
        third = PC()
        again, _, _ = exchange(self.port, {"v": 1, "op": "pair", "pub": third.pub, "name": "y",
                                           "mac": kc.pair_mac(code, "pc", self.fp, third.pub)})
        self.assertFalse(again["ok"])
        self.call("unpair_me", pc=other)

    def test_mac_bound_to_certificate(self):
        """A man in the middle shows his own certificate: the PC's MAC then does not match the rig's."""
        other = PC()
        code = kc.pair_code()
        ans, _, _ = exchange(self.port, {"v": 1, "op": "pair", "pub": other.pub, "name": "x",
                                         "mac": kc.pair_mac(code, "pc", "ab" * 32, other.pub)})
        self.assertFalse(ans["ok"])

    def test_code_expires(self):
        code = kc.pair_code()
        old = time.time() - kc.CODE_LIFETIME - 5
        os.utime(kc.PAIR_CODE, (old, old))
        self.assertNotEqual(kc.pair_code(), code)

    # --- signatures ---
    def test_unpaired_unsigned_tampered_replayed(self):
        self.assertTrue(self.call("status", pc=PC()).get("unpaired"))
        self.assertFalse(exchange(self.port, {"v": 1, "op": "status"})[0]["ok"])
        r = self.pc.req(self.fp, "oc_apply", {"gpus": {"0": {"pl": 200}}})
        r["args"] = {"gpus": {"0": {"pl": 240}}}
        self.assertEqual(exchange(self.port, r)[0]["error"], "bad signature")
        r = self.pc.req(self.fp, "miner_stop")
        self.assertTrue(exchange(self.port, r)[0]["ok"])
        self.assertIn("replay", exchange(self.port, r)[0]["error"])
        wrong_rig = self.pc.req("cd" * 32, "miner_stop")
        self.assertEqual(exchange(self.port, wrong_rig)[0]["error"], "bad signature")

    def test_unknown_command_no_shell(self):
        self.assertEqual(self.call("shell", {"cmd": "id"})["error"], "unknown command")

    # --- overclock ---
    def test_limits(self):
        for bad in ({"0": {"pl": 500}}, {"0": {"core": 5000}}, {"0": {"fan": 10}}, {"7": {"pl": 200}},
                    {"0": {"volt": 1}}, {"0": {"pl": "200"}}, {"0": {"pl": True}}):
            self.assertFalse(self.call("oc_apply", {"gpus": bad})["ok"], bad)
        self.assertEqual(cards()[0]["power_limit"], 220.0)

    def test_trial_confirm_and_reset(self):
        r = self.call("oc_apply", {"gpus": {"0": {"pl": 200, "core": 1500, "fan": 70}}, "trial_seconds": 60})
        self.assertTrue(r["ok"], r)
        c = cards()[0]
        self.assertEqual((c["power_limit"], c["core_lock"], c["fan_set"]), (200.0, 1500, 70))
        self.assertTrue(self.call("oc_confirm")["ok"])
        self.assertEqual(kc.oc_state()["confirmed"], {"0": {"pl": 200, "core": 1500, "fan": 70}})
        self.assertTrue(self.call("oc_reset")["ok"])
        c = cards()[0]
        self.assertEqual((c["power_limit"], c["core_lock"], c["fan_set"]), (220.0, None, None))

    def test_trial_reverts_when_hot_timeout_or_driver_error(self):
        kc.save_oc({"confirmed": {"0": {"pl": 210}}, "trial": None})
        for case in ("hot", "timeout", "driver"):
            fake_cards()
            self.assertTrue(self.call("oc_apply", {"gpus": {"1": {"mem": 5000}, "0": {"pl": 180}}})["ok"])
            self.assertEqual(cards()[1]["mem_lock"], 5000)
            if case == "hot":
                d = read_gpus()
                d["cards"][1]["temp"] = 95.0
                write_gpus(d)
            elif case == "timeout":
                d = kc.oc_state()
                d["trial"]["until"] = time.time() - 1
                kc.save_oc(d)
            else:
                d = read_gpus()
                d["broken"] = True
                write_gpus(d)
            self.assertEqual(kc.watch_trial_once(), case)
            self.assertIsNone(kc.oc_state()["trial"])
            self.assertEqual(kc.oc_state()["confirmed"], {"0": {"pl": 210}})
            if case != "driver":
                c = cards()
                self.assertEqual((c[0]["power_limit"], c[1]["mem_lock"]), (210.0, None))

    def test_restart_drops_trial(self):
        kc.save_oc({"confirmed": {}, "trial": {"settings": {"0": {"pl": 150}}, "previous": {}, "until": time.time() + 99}})
        kc.restore_after_boot(wait_s=0, poll=0)
        self.assertIsNone(kc.oc_state()["trial"])

    def test_log(self):
        self.call("miner_stop")
        entries = self.call("log")["result"]
        self.assertEqual(entries[-1]["op"], "miner_stop")
        self.assertEqual(entries[-1]["who"], "test-pc")

    def test_status(self):
        st = self.call("status")["result"]
        self.assertEqual([g["name"] for g in st["gpus"]], ["RTX 3070", "RTX 3060"])
        self.assertIn("confirmed", st["oc"])


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        fake_cards()
        self.calls = []
        self._orig = kc.k.systemctl
        kc.k.systemctl = lambda *a: self.calls.append(a) or True
        if os.path.exists(kc.WATCHDOG_FILE):
            os.remove(kc.WATCHDOG_FILE)
        kc.WD.update(hashed=False, zero_since=None, started=None, gpus_seen=None, gpu_lost_since=None, test_started="boot1")
        kc.wd_save(cfg={**kc.WD_DEFAULT, "stall_minutes": 3})

    def tearDown(self):
        kc.k.systemctl = self._orig

    def restarts(self):
        return [c for c in self.calls if c[:1] == ("restart",)]

    def test_no_restart_while_loading(self):
        for _ in range(3):
            kc.WD["zero_since"] = time.time() - 999 if kc.WD["zero_since"] else None
            self.assertIsNone(kc.watchdog_once(lambda: {"total_hashrate_hs": 0}))
        self.assertEqual(self.restarts(), [])

    def test_hang_restart_and_give_up(self):
        hashing, hung = (lambda: {"hash": [1.5e6, 1.6e6]}), (lambda: {"hash": [0, 0]})
        for i in range(4):
            kc.WD["test_started"] = f"start{i}"
            self.assertIsNone(kc.watchdog_once(hashing))
            self.assertIsNone(kc.watchdog_once(hung))            # zero starts now
            kc.WD["zero_since"] = time.time() - 181
            self.assertEqual(kc.watchdog_once(hung), "restart" if i < 3 else "gave_up")
        self.assertEqual(len(self.restarts()), 3)
        kinds = [e["kind"] for e in kc.wd_config()[1]["events"]]
        self.assertEqual(kinds, ["restart", "restart", "restart", "gave_up"])

    def test_dead_stats_count_as_hang(self):
        kc.watchdog_once(lambda: {"total_hashrate_hs": 2e6})
        kc.watchdog_once(lambda: None)
        kc.WD["zero_since"] = time.time() - 181
        self.assertEqual(kc.watchdog_once(lambda: None), "restart")

    def test_lost_gpu_reboots_once(self):
        kc.watchdog_once(lambda: {"total_hashrate_hs": 2e6})
        d = read_gpus()
        d["cards"] = d["cards"][:1]
        write_gpus(d)
        kc.watchdog_once(lambda: {"total_hashrate_hs": 1e6})
        kc.WD["gpu_lost_since"] = time.time() - 301
        orig_timer = kc.threading.Timer
        kc.threading.Timer = lambda *a, **kw: type("T", (), {"start": lambda self: None})()
        try:
            self.assertEqual(kc.watchdog_once(lambda: {"total_hashrate_hs": 1e6}), "reboot")
            kc.WD["gpu_lost_since"] = time.time() - 301
            self.assertNotEqual(kc.watchdog_once(lambda: {"total_hashrate_hs": 1e6}), "reboot")   # not twice in an hour
        finally:
            kc.threading.Timer = orig_timer

    def test_no_reboot_while_something_is_installed(self):
        kc.watchdog_once(lambda: {"total_hashrate_hs": 2e6})
        write_gpus({"cards": []})
        kc.watchdog_once(lambda: {"total_hashrate_hs": 1e6})
        dpkg = kc.k.ROOT + "/var/lib/dpkg/lock-frontend"
        os.makedirs(os.path.dirname(dpkg), exist_ok=True)
        self.addCleanup(lambda: os.path.exists(dpkg) and os.remove(dpkg))

        def look():
            kc.WD["gpu_lost_since"] = time.time() - 301
            return kc.watchdog_once(lambda: {"total_hashrate_hs": 1e6})
        # apt's lock, held by another program like in real life
        apt = subprocess.Popen([sys.executable, "-c", "import fcntl, sys; f = open(sys.argv[1], 'w'); fcntl.lockf(f, fcntl.LOCK_EX); "
                                "print(1, flush=True); sys.stdin.read()", dpkg], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        with mock.patch.object(kc.threading, "Timer"), mock.patch.dict(os.environ, KERYX_TEST_MISMATCH="1"):
            apt.stdout.readline()
            self.assertIsNone(look())
            apt.communicate()
            for path in (kc.k.SETUP_LOCK, kc.k.UPDATE_LOCK):
                lock = kc.k.try_lock(path)
                self.assertIsNone(look(), path)
                lock.close()
            self.assertEqual(look(), "reboot")
        self.assertIn("driver was updated", kc.wd_config()[1]["events"][-1]["detail"])

    def test_disabled_and_settings(self):
        kc.wd_save(cfg=kc.validate_watchdog({"enabled": False}))
        kc.watchdog_once(lambda: {"total_hashrate_hs": 2e6})
        kc.WD["zero_since"] = time.time() - 999
        self.assertIsNone(kc.watchdog_once(lambda: {"total_hashrate_hs": 0}))
        for bad in ({"stall_minutes": 1}, {"stall_minutes": "5"}, {"x": 1}, {"max_restarts_per_hour": 50}):
            with self.assertRaises(ValueError):
                kc.validate_watchdog(bad)



def plug(*uuids, **over):
    """These cards are in the rig now, in this order, with the driver's defaults."""
    write_gpus({"cards": [dict(CARD, index=i, name=u, uuid=u, **over) for i, u in enumerate(uuids)]})


class CardCase(unittest.TestCase):
    def setUp(self):
        plug("A", "B")
        kc._hot.clear()
        self.addCleanup(kc._hot.clear)
        self.addCleanup(kc.save_oc, {"confirmed": {}, "trial": None})
        kc.save_oc({"confirmed": {}, "trial": None})
        self.time, real = 0, time.time
        for name, new in (("now", lambda: real() + self.time),):
            old = getattr(kc, name)
            setattr(kc, name, new)
            self.addCleanup(setattr, kc, name, old)
        orig = kc.k.systemctl
        kc.k.systemctl = lambda *a: True
        self.addCleanup(setattr, kc.k, "systemctl", orig)

    def confirm(self, **settings):
        """Overclock given and kept as in Sentinel: _0={...} for card 0."""
        kc.start_trial({i[1:]: s for i, s in settings.items()}, 60, "pc")
        kc.confirm_trial()

    def boot(self, *uuids):
        plug(*uuids)
        kc.restore_after_boot(wait_s=0, poll=0)
        return {c["uuid"]: c["power_limit"] for c in read_gpus()["cards"]}


class SettingsFollowTheCard(CardCase):
    def test_cards_moved_and_replaced(self):
        self.confirm(_0={"pl": 150}, _1={"pl": 180})
        self.assertEqual(self.boot("B", "A"), {"B": 180.0, "A": 150.0})
        self.assertEqual(kc.status()["oc"]["confirmed"], {"0": {"pl": 180}, "1": {"pl": 150}})     # what Sentinel shows
        self.assertEqual(self.boot("C", "B"), {"C": 220.0, "B": 180.0})                            # C is new, A is away
        self.confirm(_0={"pl": 200})
        self.assertEqual(self.boot("A", "B", "C"), {"A": 150.0, "B": 180.0, "C": 200.0})           # A is back
        self.assertEqual(self.boot("D"), {"D": 220.0})
        self.assertEqual(self.boot("C"), {"C": 200.0})

    def test_new_trial_after_a_move(self):
        self.confirm(_0={"pl": 150})
        plug("B", "A")                                       # Sentinel is quicker than restore_after_boot
        kc.start_trial({"0": {"pl": 190}}, 60, "pc")
        self.assertEqual(kc.oc_state()["trial"]["settings"], {"1": {"pl": 150}, "0": {"pl": 190}})
        kc.revert_trial("test")
        self.assertEqual({c["uuid"]: c["power_limit"] for c in read_gpus()["cards"]}, {"A": 150.0, "B": 220.0})

    def test_reset_forgets_cards_that_are_away_too(self):
        self.confirm(_0={"pl": 150}, _1={"pl": 180})
        self.boot("B")
        kc.reset_oc()
        self.assertEqual(self.boot("A", "B"), {"A": 220.0, "B": 220.0})

    def test_driver_that_answers_late(self):
        self.confirm(_0={"pl": 150})
        write_gpus({"cards": [], "broken": True})
        self.assertEqual(kc.status()["oc"]["confirmed"], {"0": {"pl": 150}})
        write_gpus({"cards": []})
        kc.status()
        self.assertEqual(self.boot("B", "A"), {"B": 220.0, "A": 150.0})

    def test_settings_of_an_older_version(self):
        kc.save_oc({"confirmed": {"1": {"pl": 150}}, "trial": None})     # no cards remembered
        kc.status()
        self.assertEqual(self.boot("B", "A"), {"B": 150.0, "A": 220.0})


class Heat(CardCase):
    def look(self, seconds, *temps):
        self.time += seconds
        d = read_gpus()
        for c, t in zip(d["cards"], temps):
            c["temp"] = t
        write_gpus(d)
        return kc.watch_heat_once()

    def test_what_heats_is_taken_back(self):
        self.confirm(_0={"pl": 240, "fan": 40, "core": 1500}, _1={"pl": 150, "fan": 40})
        self.assertIsNone(self.look(0, 90.0, 60.0))
        self.assertIsNone(self.look(30, 90.0, 60.0))         # a short peak is fine
        self.assertIsNone(self.look(5, 80.0, 60.0))
        self.assertIsNone(self.look(5, 90.0, 60.0))
        self.assertIsNone(self.look(55, 90.0, 60.0))
        self.assertEqual(self.look(10, 90.0, 60.0), "eased")
        c = cards()
        self.assertEqual((c[0]["power_limit"], c[0]["fan_set"], c[0]["core_lock"]), (220.0, None, 1500))
        self.assertEqual((c[1]["power_limit"], c[1]["fan_set"]), (150.0, 40))                # the other card is fine
        self.assertEqual(kc.oc_state()["confirmed"], {"0": {"core": 1500}, "1": {"pl": 150, "fan": 40}})
        self.assertIn("90 °C: fan back to automatic and power limit back to default", kc.status()["last_revert"]["detail"])

    def test_what_cools_stays_and_the_owner_is_told(self):
        self.confirm(_0={"pl": 150, "core": 1200})
        self.look(0, 90.0)
        self.assertEqual(self.look(61, 90.0), "told")
        self.assertIsNone(self.look(600, 90.0))              # once an hour is enough
        self.assertEqual(self.look(3600, 90.0), "told")
        self.assertEqual(cards()[0]["power_limit"], 150.0)
        self.assertEqual(kc.read_log(1)[0]["op"], "gpu_hot")

    def test_only_confirmed_settings(self):
        self.look(0, 95.0)
        self.assertIsNone(self.look(99, 95.0))               # nothing set: the card looks after itself
        kc.start_trial({"0": {"fan": 40}}, 60, "pc")
        self.look(0, 95.0)
        self.assertIsNone(self.look(99, 95.0))               # the watch of the trial does that
        self.assertTrue(kc.oc_state()["trial"])


class Connections(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old = {n: getattr(kc, n) for n in ("HANDSHAKE_S", "REQUEST_S")}
        kc.HANDSHAKE_S = kc.REQUEST_S = 1
        ready = []
        threading.Thread(target=kc.serve, kwargs={"host": "127.0.0.1", "port": 0, "ready": ready}, daemon=True).start()
        while not ready:
            time.sleep(0.02)
        cls.port = ready[0]

    @classmethod
    def tearDownClass(cls):
        for n, v in cls.old.items():
            setattr(kc, n, v)

    def silent(self, ip):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5, source_address=(ip, 0))
        self.addCleanup(s.close)
        return s

    def closed_after(self, s):
        t = time.monotonic()
        try:
            while s.recv(1000):
                pass
        except ConnectionError:
            pass
        return time.monotonic() - t

    def test_one_device_cannot_block_the_others(self):
        before = threading.active_count()
        socks = [self.silent("127.0.0.2") for _ in range(100)]
        time.sleep(0.2)
        self.assertLessEqual(threading.active_count() - before, kc.MAX_CONN_IP)
        self.assertTrue(exchange(self.port, {"v": 1, "op": "hello"})[0]["ok"])          # from 127.0.0.1
        self.assertLess(self.closed_after(socks[0]), 3)                                  # and the silent ones are cut off
        time.sleep(0.3)
        for _ in range(kc.MAX_CONN_IP * 2):                                              # every place is free again
            self.assertTrue(exchange(self.port, {"v": 1, "op": "hello"})[0]["ok"])

    def test_total(self):
        slots = kc.k.Slots(kc.MAX_CONN, kc.MAX_CONN_IP)
        self.assertEqual(sum(slots.take(f"10.0.0.{i}") for i in range(99)), kc.MAX_CONN)
        slots.give_back("10.0.0.0")
        self.assertTrue(slots.take("10.0.0.0"))
        self.assertFalse(slots.take("10.0.0.0"))

    def test_drop_by_drop(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        with ctx.wrap_socket(self.silent("127.0.0.3")) as s:
            t = time.monotonic()
            with self.assertRaises(OSError):
                while time.monotonic() - t < 5:
                    s.sendall(b" ")
                    time.sleep(0.1)
            self.assertLess(time.monotonic() - t, 3)

    def test_wrong_codes_do_not_hold_up_commands(self):
        pub = base64.b64encode(b"x" * 32).decode()
        t = threading.Thread(target=kc.handle_pair, args=({"pub": pub, "mac": "wrong"}, "fp"))
        t.start()
        time.sleep(0.2)
        got = kc.LOCK.acquire(timeout=0.2)
        self.assertTrue(got and t.is_alive())
        kc.LOCK.release()
        t.join()


class NewMiner(unittest.TestCase):
    def test_the_loop_looks_at_the_node(self):
        looked, sleeps = [], []

        def sleep(s):
            sleeps.append(s)
            if len(sleeps) == 4:
                raise KeyboardInterrupt
        with mock.patch.object(kc.time, "sleep", sleep), mock.patch.object(kc.k.NodeWatch, "look", lambda self: looked.append(1)), \
                mock.patch.object(kc, "watchdog_once"), mock.patch.object(kc, "check_new_miner"):
            self.assertRaises(KeyboardInterrupt, kc.watchdog_loop)
        self.assertEqual(len(looked), 2)                                     # every other round of 30 seconds

    def test_no_test_can_restart_this_pc(self):
        self.assertFalse(kc.k.systemctl("reboot"))

    def test_only_a_miner_on_trial_is_checked(self):
        calls, run = [], kc.subprocess.run
        kc.subprocess.run = lambda cmd, **kw: calls.append(cmd[1:])
        try:
            for trial in (None, {"version": "1"}):
                kc.k.save_json(kc.k.STATE_FILE, {"trial": trial})
                kc.check_new_miner()
        finally:
            kc.subprocess.run = run
            os.remove(kc.k.STATE_FILE)
        self.assertEqual(calls, [[kc.k.OPT + "/bin/keryx-update", "verify"]])


if __name__ == "__main__":
    unittest.main()
