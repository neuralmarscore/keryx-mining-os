"""Tests for what happens before the miner starts: waiting for the node, AI models from the mirror, stopping early.
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import contextlib
import hashlib
import http.server
import io
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import types
import unittest
import zipfile
from unittest import mock

import test_setup as ts
import test_upgrade as tu

k, update = ts.k, ts.update
GB = 1e-9


def frame(kind, flags, stream, data=b""):
    return struct.pack(">I", len(data))[1:] + struct.pack(">BBI", kind, flags, stream) + data


def varint(n):
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


def answer(synced, height, extra=b""):
    """getServerInfoResponse (field 1093) with version, network, isSynced and virtualDaaScore."""
    info = b"\x08\x01\x1a\x051.7.0\x22\x0dkeryx-mainnet" + (b"\x30\x01" if synced else b"") + b"\x38" + varint(height) + extra
    msg = b"\xa8\x06\x05" + varint(1093 << 3 | 2) + varint(len(info)) + info
    return b"\0" + struct.pack(">I", len(msg)) + msg


class Node:
    """The part of a node's gRPC server that answers one request per connection."""

    def __init__(self, case, *frames):
        self.frames, self.asked = frames, []
        self.srv = socket.create_server(("127.0.0.1", 0))
        case.addCleanup(self.srv.close)
        self.url = f"grpc://127.0.0.1:{self.srv.getsockname()[1]}"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with c:
                c.settimeout(5)
                data = b""
                while b"\xa2\x44\x00" not in data:
                    data += c.recv(4096)
                self.asked.append(data)
                for f in self.frames:
                    c.sendall(f)
                with contextlib.suppress(OSError):
                    while c.recv(4096):            # until the client has what it wants
                        pass


class NodeSync(unittest.TestCase):
    HEAD = (frame(4, 0, 0, b"\0\3\0\0\0\x64"), frame(4, 1, 0), frame(6, 0, 0, b"12345678"), frame(1, 4, 1, b"\x88"))

    def test_answers(self):
        full = answer(True, 187_432_496)
        for frames, want in (((frame(0, 0, 1, full),), (True, 187_432_496)),
                             ((frame(0, 0, 1, answer(False, 0)),), (False, 0)),
                             ((frame(0, 0, 1, full[:9]), frame(0, 8, 1, b"\3" + full[9:] + b"\0\0\0")), (True, 187_432_496)),
                             ((frame(0, 0, 1, answer(True, 5, b"\xc2\x3e\x00")),), None),               # field 1000: an error
                             ((frame(1, 5, 1, b"\x88"),), None), ((frame(7, 0, 0, b"\0" * 8),), None),
                             ((frame(0, 0, 1, b"\0\0\0\0\2\xff\xff"),), None)):
            node = Node(self, *self.HEAD, *frames)
            self.assertEqual(k.node_sync(node.url, 2), want)
            self.assertTrue(node.asked[0].startswith(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"))
            self.assertIn(b"/protowire.RPC/MessageStream", node.asked[0])

    def test_no_answer(self):
        self.assertIsNone(k.node_sync(Node(self).url, 0.3))
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        for url in (f"grpc://127.0.0.1:{port}", "stratum+tcp://127.0.0.1:1", "", "grpc://"):
            self.assertIsNone(k.node_sync(url, 0.3))


class WaitForNode(ts.SetupCase):
    def wait(self, answers, reachable=True):
        """Number of pauses until it goes on, and the number of messages."""
        run, left, pauses, clock = ts.load("keryx-miner-run"), list(answers), [], [0.0]

        def sleep(s):
            pauses.append(s)
            clock[0] += s
        with mock.patch.object(run, "time", types.SimpleNamespace(sleep=sleep, monotonic=lambda: clock[0])), \
                mock.patch.object(k, "node_sync", lambda url: left.pop(0)), mock.patch("builtins.print") as said, \
                mock.patch.object(k, "tcp_ping", lambda url: 1.0 if reachable else None):
            run.wait_for_node("grpc://node:22110")
        self.assertEqual(left, [])
        return len(pauses), said.call_count

    def test_waits_until_the_node_has_caught_up(self):
        self.assertEqual(self.wait([(True, 9)]), (0, 0))
        self.assertEqual(self.wait([(False, 0)] * 3 + [(True, 9)]), (3, 1))
        self.assertEqual(self.wait([(False, 0)] * 100 + [(True, 9)]), (100, 3))            # says so again now and then
        self.assertEqual(self.wait([(False, 0), None, None, None, None, (False, 0), (True, 9)]), (6, 1))        # busy

    def test_never_waits_for_a_node_that_does_not_tell(self):
        self.assertEqual(self.wait([None], reachable=False), (0, 0))
        self.assertEqual(self.wait([None] * 3), (2, 0))
        self.assertEqual(self.wait([(False, 0)] + [None] * 20), (20, 1))

    def test_only_for_solo(self):
        self.assertTrue(k.waits_for_node({"mode": "solo"}))
        self.assertFalse(k.waits_for_node({"mode": "pool"}))
        self.assertFalse(k.waits_for_node({"mode": "solo", "extra_args": "--x --mine-when-not-synced"}))

    def test_the_start_script_waits_before_it_picks_the_models(self):
        run, did = ts.load("keryx-miner-run"), []
        k.save_json(k.RIG_FILE, {"wallet": ts.WALLET, "mode": "solo", "miner": "official", "server": "grpc://node:22110"})
        k.save_json(k.STATE_FILE, {"miner_kind": "official", "miner_version": "0.6.5-PoM"})
        os.makedirs(k.MINER_DIR + "/current", exist_ok=True)
        self.addCleanup(shutil.rmtree, k.MINER_DIR)
        self.addCleanup(os.chdir, os.getcwd())
        open(k.MINER_DIR + "/current/keryx-miner", "w").close()
        with mock.patch.dict(os.environ, KERYX_TEST_VRAM="16376"), \
                mock.patch.object(k, "solo_problem", lambda c: ""), mock.patch.object(run, "wait_for_node", lambda s: did.append(s)), \
                mock.patch.object(k, "make_room", lambda c: did.append("room")), mock.patch("sys.stdout"), mock.patch("sys.stderr"), \
                mock.patch.object(k, "fetch_models", mock.Mock(side_effect=lambda c: did.append("models") or 1 / 0)), \
                mock.patch.object(run.os, "execve", lambda *a: did.append("miner")):
            run.main()
            self.assertEqual(did, ["grpc://node:22110", "room", "models", "miner"])       # also if the mirror fails
            with mock.patch.object(run, "wait_for_node", side_effect=KeyboardInterrupt):
                self.assertEqual(run.main(), 0)                                           # systemctl stop


class Mirror(http.server.BaseHTTPRequestHandler):
    files: dict[str, bytes] = {}
    asked: list[tuple[str, int]] = []
    cut = 0                                        # so many answers break off after 1000 bytes

    def do_GET(self):
        data, start = self.files.get(self.path[1:]), int(self.headers["Range"][6:-1])
        self.asked.append((self.path[1:], start))
        if data is None:
            return self.send_error(404)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
        self.send_header("Content-Length", str(len(data) - start))
        self.end_headers()
        part = data[start:]
        if type(self).cut:
            type(self).cut -= 1
            part = part[:1000]
        with contextlib.suppress(OSError):
            self.wfile.write(part)

    def log_message(self, *a):
        pass


class Models(tu.Case):
    BODY = bytes(range(256)) * 40

    def setUp(self):
        super().setUp()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mirror)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.url = f"http://127.0.0.1:{srv.server_port}/"
        Mirror.files, Mirror.asked, Mirror.cut = {}, [], 0
        for p in (mock.patch.dict(os.environ, KERYX_TEST_MODELS_URL=self.url, KERYX_TEST_ALLOW_LOCAL="1"),
                  mock.patch.object(k._Download, "PAUSE", 0)):
            p.start()
            self.addCleanup(p.stop)

    def zip(self, name, files, how=zipfile.ZIP_STORED):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", how) as z:
            for n, data in files.items():
                with z.open(zipfile.ZipInfo(f"{name}/{n}"), "w", force_zip64=n == "model.gguf") if how == zipfile.ZIP_STORED else \
                        z.open(f"{name}/{n}", "w") as f:
                    f.write(data)
        return self.offer(name + ".zip", b.getvalue())

    def offer(self, path, data):
        Mirror.files[path] = data
        return {"file": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def get(self, f, name="M"):
        folder = f"{k.MODELS}/{name}"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            k._fetch_model_file(self.url, f, folder)
        return out.getvalue()

    def read(self, path):
        with open(f"{k.MODELS}/{path}", "rb") as f:
            return f.read()

    def test_only_the_models_of_the_archive(self):
        f = self.zip("M", {".ok": b"", "model.gguf": self.BODY, "engram.gguf": b"tables", "run.sh": b"evil", "../../x.gguf": b"y"})
        self.assertIn("checksum OK", self.get(f))
        self.assertEqual(sorted(os.listdir(k.MODELS + "/M")), ["engram.gguf", "model.gguf", "x.gguf"])   # no mark, nothing outside
        self.assertEqual((self.read("M/model.gguf"), self.read("M/engram.gguf")), (self.BODY, b"tables"))
        Mirror.asked.clear()
        self.assertEqual(self.get(f), "")                                    # complete: only the headers are read again

    def test_goes_on_after_a_broken_connection(self):
        f = self.zip("M", {"model.gguf": self.BODY})
        Mirror.cut = 5
        self.get(f)
        self.assertEqual(self.read("M/model.gguf"), self.BODY)
        starts = [s for _, s in Mirror.asked]
        self.assertEqual(starts.count(0), 2)                                 # the headers, then the file: never from the start again

    def test_goes_on_with_a_part_of_the_file(self):
        f = self.zip("M", {"model.gguf": self.BODY})
        os.makedirs(k.MODELS + "/M")
        for have in (self.BODY[:7000], self.BODY + b"too long", b""):
            with open(k.MODELS + "/M/model.gguf", "wb") as out:
                out.write(have)
            Mirror.asked.clear()
            self.get(f)
            self.assertEqual(self.read("M/model.gguf"), self.BODY)
            self.assertEqual(any(7000 < s < 8000 for _, s in Mirror.asked), have == self.BODY[:7000])

    def test_wrong_content_is_deleted(self):
        f = self.zip("M", {"model.gguf": self.BODY})
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            self.get({**f, "sha256": "0" * 64})
        self.assertEqual(os.listdir(k.MODELS + "/M"), [])
        with self.assertRaisesRegex(RuntimeError, "not the file"):
            self.get({**f, "size": f["size"] + 1})
        with self.assertRaisesRegex(RuntimeError, "not supported"):
            self.get(self.zip("M", {"model.gguf": self.BODY}, zipfile.ZIP_DEFLATED))
        with self.assertRaisesRegex(RuntimeError, "no model"):
            self.get(self.zip("M", {"readme": b"x"}))
        with self.assertRaises(OSError):
            self.get({**f, "file": "gone.zip"})

    def test_a_file_without_archive(self):
        self.get(self.offer("D/engram.gguf", self.BODY), "D")
        self.assertEqual(self.read("D/engram.gguf"), self.BODY)

    def test_only_from_the_mirror(self):
        with mock.patch.dict(os.environ, KERYX_TEST_ALLOW_LOCAL=""), self.assertRaisesRegex(RuntimeError, "refusing"):
            self.get(self.zip("M", {"model.gguf": self.BODY}))

    def fetched(self, **rig):
        k.save_json(k.RIG_FILE, {**k.rig(), **rig})
        got = []
        with mock.patch.object(k, "_fetch_model_file", lambda url, f, folder: got.append((f["file"], os.path.basename(folder)))):
            k.fetch_models(k.rig())
        return [f for f, _ in got]

    def test_which_models(self):
        self.assertEqual(self.fetched(), ["GLiDE-9B-Q8_0.zip"])              # 32 GB stick, 16 GB card, before First Contact
        self.capacity = 100
        self.assertEqual(self.fetched(), ["Gemma-4-26B-A4B-IQ3_M.zip", "Gemma-4-26B-A4B.zip"])
        self.put("Gemma-4-26B-A4B", 13.9)
        open(k.MODELS + "/Gemma-4-26B-A4B/.ok", "w").close()                 # the miner has checked it
        self.assertEqual(self.fetched(), ["Gemma-4-26B-A4B-IQ3_M.zip"])
        k._NETWORK["over"] = True
        self.assertEqual(self.fetched(tier="very-light"), ["Kev-4B.zip"])

    def test_left_to_the_miner(self):
        self.assertEqual(self.fetched(extra_args="--force-model light"), [])
        self.assertEqual(self.fetched(extra_args="", miner="suprnova"), [])
        self.assertEqual(self.fetched(miner="official", tier="default"), [])                       # does not fit
        k.save_json(k.STATE_FILE, {"miner_kind": "official", "miner_version": "0.6.6-PoM"})        # may use other models
        self.assertEqual(self.fetched(tier="auto"), [])
        k.save_json(k.STATE_FILE, {"miner_kind": "official", "miner_version": "0.6.5-PoM"})
        self.card("4096")
        self.assertEqual(self.fetched(), [])
        self.card("")
        self.assertEqual(self.fetched(), [])

    def test_the_profile_has_every_model(self):
        m = k.profile()["miners"]["official"]
        self.assertRegex(m["models_url"], r"^https://huggingface\.co/datasets/Keryx-Labs/models/resolve/[0-9a-f]{40}/$")
        sizes = {t[3]: t[2] for t in k.TIER_MODELS} | {folder: gb for gb, folder in k.MODELS_BEFORE.values()}
        self.assertEqual(set(sizes), set(m["models"]))
        for name, gb in sizes.items():
            self.assertAlmostEqual(sum(f["size"] for f in m["models"][name]) * GB, gb, delta=0.5, msg=name)
            for f in m["models"][name]:
                self.assertRegex(f["sha256"], "^[0-9a-f]{64}$")


class Preparing(tu.Case):
    def child(self, *argv):
        p = subprocess.Popen([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)", *argv], stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()
        k.save_json(k.VAR + "/test-miner.pid", {"pid": p.pid})
        self.addCleanup(lambda: os.path.exists(k.VAR + "/test-miner.pid") and os.remove(k.VAR + "/test-miner.pid"))
        return p

    def test_is_it_the_start_script(self):
        self.assertFalse(k.preparing())
        self.child("/opt/keryx/bin/keryx-miner-run")
        self.assertTrue(k.preparing())
        self.child("/opt/keryx/miner/current/keryx-miner")
        self.assertFalse(k.preparing())

    def test_the_rig_screen_says_so(self):
        self.child("/opt/keryx/bin/keryx-miner-run")
        self.assertIn("being prepared", k.rig_note())
        k.save_json(k.RIG_FILE, {**k.rig(), "mode": "solo", "server": "grpc://n:22110"})
        for sync, text in (((False, 0), "still catching up"), ((True, 9), "being prepared"), (None, "being prepared")):
            with mock.patch.object(k, "node_sync", lambda *a, s=sync: s):
                self.assertIn(text, k.rig_note())

    def test_does_not_count_against_a_new_miner(self):
        with mock.patch.object(update, "time") as t, mock.patch.object(k, "systemctl", lambda *a: True), \
                mock.patch.object(k.LOCAL_HTTP, "open", side_effect=OSError):
            for preparing in (True, False):
                t.time.side_effect = [0, 1, 2, 1000]
                with mock.patch.object(k, "preparing", lambda p=preparing: p):
                    self.assertEqual(update._healthy(k.profile())[0], preparing)
        trial = {"version": "0.6.5-PoM", "crashes": 0, "restarts": 0, "good": 0, "stall": 40, "size": 0, "hashed_before": True}
        k.save_json(k.STATE_FILE, {**k.state(), "trial": trial})
        with mock.patch.object(update, "_service", lambda: ("active", 0)), mock.patch.object(k, "miner_stats", lambda: None):
            for preparing, stall in ((False, 41), (True, 0)):
                with mock.patch.object(k, "preparing", lambda p=preparing: p):
                    update.verify()
                self.assertEqual(k.state()["trial"]["stall"], stall)


class Stop(tu.Case):
    IDLE = {"devices": [], "accepted_blocks": 0, "total_hashrate_hs": 0}

    def stop(self, stats, dies_after=2, pid=42):
        run, sent = ts.load("keryx-miner-run"), []

        def kill(p, sig):
            if len([s for s in sent if s == signal.SIGINT]) >= dies_after:
                raise ProcessLookupError
            sent.append(sig)
        with mock.patch.object(run.os, "kill", kill), mock.patch.object(run.time, "sleep"), \
                mock.patch.object(k, "miner_stats", lambda: stats):
            self.assertEqual(run.stop(pid), 0)
        return sent.count(signal.SIGINT)

    def test_twice_if_it_does_not_mine_yet(self):
        self.assertEqual(self.stop(self.IDLE), 2)
        self.assertEqual(self.stop(self.IDLE, dies_after=1), 1)
        self.assertEqual(self.stop(self.IDLE, dies_after=9), 2)              # systemd does the rest

    def test_never_a_miner_that_mines(self):
        for stats in ({**self.IDLE, "devices": [{"id": 0}]}, {**self.IDLE, "accepted_blocks": 1}, None, {"hash": [0]}):
            self.assertEqual(self.stop(stats), 0)
        self.assertEqual(self.stop(self.IDLE, pid=0), 0)                     # it has ended by itself
        k.save_json(k.RIG_FILE, {**k.rig(), "miner": "suprnova"})
        self.assertEqual(self.stop(self.IDLE), 0)

    def test_the_service_uses_it(self):
        with open(os.path.join(os.path.dirname(ts.HERE), "systemd", "keryx-miner.service")) as f:
            self.assertIn("ExecStop=/opt/keryx/bin/keryx-miner-run --stop\n", f.readlines())


if __name__ == "__main__":
    unittest.main()
