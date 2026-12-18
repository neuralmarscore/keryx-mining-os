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
    cards = [dict(CARD, index=0, name="RTX 3070"), dict(CARD, index=1, name="RTX 3060")]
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

    def test_disabled_and_settings(self):
        kc.wd_save(cfg=kc.validate_watchdog({"enabled": False}))
        kc.watchdog_once(lambda: {"total_hashrate_hs": 2e6})
        kc.WD["zero_since"] = time.time() - 999
        self.assertIsNone(kc.watchdog_once(lambda: {"total_hashrate_hs": 0}))
        for bad in ({"stall_minutes": 1}, {"stall_minutes": "5"}, {"x": 1}, {"max_restarts_per_hour": 50}):
            with self.assertRaises(ValueError):
                kc.validate_watchdog(bad)


if __name__ == "__main__":
    unittest.main()
