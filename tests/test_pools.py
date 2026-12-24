"""Tests for the pool picker of the setup (keryxos.pools / ping_pools and keryx-web build_cfg).
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import importlib.machinery
import importlib.util
import os
import shutil
import socket
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ.setdefault("KERYX_ROOT", tempfile.mkdtemp(prefix="kp-test-"))   # another test may have set it already
os.environ["KERYX_TEST_NO_SYSTEMD"] = "1"
sys.path.insert(0, BIN)
import keryxos as k  # noqa: E402

os.makedirs(os.path.dirname(k.LOCAL_PROFILE), exist_ok=True)
shutil.copy(os.path.join(BIN, "miner-profile.json"), k.LOCAL_PROFILE)

_ld = importlib.machinery.SourceFileLoader("keryx_web", os.path.join(BIN, "keryx-web"))
web = importlib.util.module_from_spec(importlib.util.spec_from_loader("keryx_web", _ld))
_ld.exec_module(web)
WALLET = "keryx:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc65uyeddvzr"      # of the test key 11…11


class Pools(unittest.TestCase):
    def test_profile_lists_seven_pools(self):
        p = k.pools()
        self.assertEqual(len({n.split(" ")[0] for n, *_ in p}), 7)   # NeuroPool has a second entry for its holder reward ports
        for name, _fee, web_url, _, servers in p:
            self.assertTrue(web_url.startswith("https://"), name)
            for _, url in servers:
                self.assertTrue(url.startswith(("stratum+tcp://", "stratum+ssl://")), url)
        # the miners' default pool is one of them
        for m in k.profile()["miners"].values():
            self.assertIn(m["pool_default"], k.pool_urls())

    def test_every_tier_can_be_picked_and_started(self):
        names = [n for n, _ in k.TIERS]
        self.assertEqual(len(names), 10)   # auto + the nine First Contact tiers
        flags = k.profile()["miners"]["official"]["tier_flags"]
        self.assertEqual(set(flags), set(names))
        for n in names:
            self.assertEqual(flags[n], [] if n in ("auto", "default") else ["--" + n])
            cfg, _, err = web.build_cfg({"wallet": WALLET, "worker": "rig1", "mode": "pool", "tier": n})
            self.assertEqual((err, cfg["tier"]), ("", n))
        cfg, _, _ = web.build_cfg({"wallet": WALLET, "worker": "rig1", "mode": "pool", "tier": "nonsense"})
        self.assertEqual(cfg["tier"], "auto")
        for step in "012":
            self.assertIn("form", web.wizard({"wallet": WALLET, "worker": "rig1", "mode": "pool", "step": step}))

    def test_ping(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        url = f"stratum+tcp://127.0.0.1:{srv.getsockname()[1]}"
        try:
            self.assertIsNotNone(k.tcp_ping(url, tries=1, timeout=1))
        finally:
            srv.close()
        self.assertIsNone(k.tcp_ping(url, tries=1, timeout=0.5))
        self.assertIsNone(k.tcp_ping("stratum+tcp://nohost", tries=1))
        res = k.ping_pools(pinger=lambda u: 12.0 if "suprnova" in u else None)
        self.assertEqual(res["stratum+tcp://krx.suprnova.cc:4401"], 12.0)
        self.assertIsNone(res["stratum+ssl://nodvexa.eu:5555"])

    def test_wizard_uses_the_picked_pool(self):
        web.PINGS.update(t=9e18, res={"stratum+ssl://nodvexa.eu:5555": 30.0})
        cfg, _, err = web.build_cfg({"wallet": WALLET, "worker": "rig1", "mode": "pool", "pool_pick": "stratum+ssl://nodvexa.eu:5555"})
        self.assertEqual(err, "")
        self.assertEqual(cfg["server"], "stratum+ssl://nodvexa.eu:5555")
        # an unknown value in the list is refused, "other" takes the typed URL
        self.assertTrue(web.build_cfg({"wallet": WALLET, "mode": "pool", "pool_pick": "stratum+tcp://evil:1"})[2])
        cfg, _, err = web.build_cfg({"wallet": WALLET, "mode": "pool", "pool_pick": "other", "server": "stratum+ssl://cryo.example:7000"})
        self.assertEqual((err, cfg["server"]), ("", "stratum+ssl://cryo.example:7000"))
        # NushyPool needs the official miner
        err = web.build_cfg({"wallet": WALLET, "mode": "pool", "miner": "suprnova", "pool_pick": "stratum+tcp://nushypool.com:40016"})[2]
        self.assertIn("official miner", err)
        # the page lists the pools, fastest first
        html = web.pool_picker({}, {})
        self.assertLess(html.index("Nodvexa"), html.index("Suprnova"))
        self.assertIn("30 ms", html)
        self.assertIn("Other pool", html)


if __name__ == "__main__":
    unittest.main()
