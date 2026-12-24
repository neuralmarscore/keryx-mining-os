"""Tests for the time around a network upgrade: space for the models of both sides, NVIDIA drivers a miner refuses.
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import contextlib
import gzip
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import test_setup as ts

k, update = ts.k, ts.update
STICK = 21.8        # GB free for models on a new 32 GB stick


def height(daa, network="keryx-mainnet"):
    return mock.patch.dict(os.environ, KERYX_TEST_NETWORK=json.dumps({"network": network, "last_daa_score": daa}))


class Case(unittest.TestCase):
    def setUp(self):
        ts.clean()
        self.addCleanup(ts.clean)
        os.makedirs(os.path.dirname(k.LOCAL_PROFILE), exist_ok=True)         # other tests remove it
        shutil.copy(os.path.join(ts.BIN, "miner-profile.json"), k.LOCAL_PROFILE)
        models = tempfile.mkdtemp(prefix="kg-models-")
        self.addCleanup(shutil.rmtree, models)
        self.capacity = STICK
        for p in (mock.patch.object(k, "MODELS", models), mock.patch.object(k, "NETWORK_FILE", models + "-net.json"),
                  mock.patch.dict(k._NETWORK, over=False), mock.patch.dict(os.environ, KERYX_TEST_RAM_GB="64"),
                  mock.patch.object(k, "models_free_gb", lambda: self.capacity - k.folder_gb(k.MODELS))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: os.path.exists(k.NETWORK_FILE) and os.remove(k.NETWORK_FILE))
        k.save_json(k.RIG_FILE, {"wallet": ts.WALLET, "miner": "official", "mode": "pool", "tier": "auto"})
        k.save_json(k.STATE_FILE, {"miner_kind": "official", "miner_version": "0.6.5-PoM"})
        self.card("16376")

    def card(self, vram, gpus="RTX,8.9,620"):
        p = mock.patch.dict(os.environ, KERYX_TEST_VRAM=vram, KERYX_TEST_GPUS=gpus)
        p.start()
        self.addCleanup(p.stop)

    def put(self, folder, gb):
        os.makedirs(f"{k.MODELS}/{folder}", exist_ok=True)
        with open(f"{k.MODELS}/{folder}/model.gguf", "wb") as f:
            f.truncate(int(gb * 1e9))              # takes no real space

    def have(self):
        return sorted(e for e in os.listdir(k.MODELS) if not e.startswith("."))

    def start(self):
        """What the start of the miner does: pick the tier, make room, download. Returns the tier."""
        with contextlib.redirect_stdout(io.StringIO()):
            tier = k.auto_tier(k.rig())
            k.make_room(k.rig())
        self.assertEqual(k.auto_tier(k.rig()), tier)                        # deleting must not change the choice
        for _, _, gb, folder in k._with_old(k._models_for(k._cards(k.rig()), tier)):
            self.put(folder, gb)
        self.assertGreaterEqual(k.models_free_gb(), 0)
        return tier


class BothModels(Case):
    def test_height_of_the_network(self):
        for daa, network, over in ((187_000_000, "keryx-mainnet", False), (189_350_001, "keryx-mainnet", False),
                                   (190_300_000, "keryx-testnet", False), (190_300_000, "keryx-mainnet", True)):
            with height(daa, network):
                self.assertEqual(k.look_at_network(), over, (daa, network))
        k._NETWORK["over"] = False
        self.assertTrue(k.upgrade_over())                                    # remembered, also after a restart
        with mock.patch.dict(os.environ, KERYX_TEST_NETWORK="broken"):
            self.assertTrue(k.look_at_network())

    def test_no_answer_means_both(self):
        with mock.patch.dict(os.environ, KERYX_TEST_NETWORK="broken"), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(k.look_at_network())

    def test_new_rig_on_the_recommended_stick(self):
        for vram, before, after in (("8188", "very-light", "very-light"), ("12282", "light", "light"), ("16376", "light", "default"),
                                    ("24564", "light", "high")):
            shutil.rmtree(k.MODELS)
            os.makedirs(k.MODELS)
            k._NETWORK["over"] = False
            self.card(vram)
            self.assertEqual(self.start(), before, vram)
            k._NETWORK["over"] = True
            self.assertEqual(self.start(), after, vram)
            self.assertEqual(self.start(), after, vram)

    def test_rig_that_already_mines(self):
        for vram, old, gb, before, after in (("16376", "Gemma-4-26B-A4B", 13.9, "light", "default"), ("24564", "Inkling-2-Mini", 19.1, "light", "high")):
            shutil.rmtree(k.MODELS)
            os.makedirs(k.MODELS)
            k._NETWORK["over"] = False
            self.card(vram)
            self.put(old, gb)
            self.assertEqual(self.start(), before)
            self.assertNotIn(old, self.have())
            k._NETWORK["over"] = True
            self.assertEqual(self.start(), after)

    def test_enough_space_deletes_nothing(self):
        self.capacity = 100
        self.put("Gemma-4-26B-A4B", 13.9)
        self.put("Qwen3.8-27B", 16.8)
        self.assertEqual(self.start(), "default")
        self.assertEqual(self.have(), ["Gemma-4-26B-A4B", "Gemma-4-26B-A4B-IQ3_M", "Qwen3.8-27B"])

    def test_only_as_many_as_necessary_and_only_known_models(self):
        k._NETWORK["over"] = True
        self.capacity = 45
        self.put("My-Own-Files", 10)
        self.put("Gemma-4-26B-A4B", 13.9)
        self.put("Kev-4B", 4.5)
        self.put("GLiDE-9B-Q8_0", 9.5)
        self.assertEqual(self.start(), "default")
        self.assertEqual(self.have(), ["GLiDE-9B-Q8_0", "Gemma-4-26B-A4B-IQ3_M", "Kev-4B", "My-Own-Files"])

    def test_nothing_is_deleted_if_it_does_not_help(self):
        k.save_json(k.RIG_FILE, {**k.rig(), "tier": "high"})
        self.card("24564")
        self.put("Kev-4B", 4.5)
        with contextlib.redirect_stdout(io.StringIO()):
            k.make_room(k.rig())
        self.assertEqual(self.have(), ["Kev-4B"])
        self.assertIn("36 GB are missing, 22 GB are free", k.rig_note())
        self.assertIn("two models", k.space_problem(k.rig()))

    def test_unknown_needs_delete_nothing(self):
        self.put("Inkling-2-Mini", 19.1)
        for change in ({"extra_args": "--high"}, {"extra_args": "--tier t3", "miner": "suprnova"}):
            k.make_room({**k.rig(), **change})
        self.card("")
        k.make_room(k.rig())
        self.assertEqual(self.have(), ["Inkling-2-Mini"])

    def test_a_model_the_miner_fetched_again_stays(self):
        k._NETWORK["over"] = True
        self.put("Qwen3.8-27B", 16.8)
        self.assertEqual(self.start(), "default")
        self.assertNotIn("Qwen3.8-27B", self.have())
        shutil.rmtree(k.MODELS + "/Gemma-4-26B-A4B-IQ3_M")
        self.put("Qwen3.8-27B", 16.8)
        with contextlib.redirect_stdout(io.StringIO()):
            k.make_room(k.rig())
        self.assertEqual(self.have(), ["Qwen3.8-27B"])

    def test_a_link_is_never_followed(self):
        k._NETWORK["over"] = True
        own = tempfile.mkdtemp(prefix="kg-own-")
        self.addCleanup(shutil.rmtree, own)
        os.symlink(own, k.MODELS + "/Qwen3.8-27B")
        self.assertEqual(k._spare_models([]), {})

    def test_suprnova_picks_by_the_card(self):
        k.save_json(k.RIG_FILE, {**k.rig(), "miner": "suprnova"})
        self.assertIn("26 GB are missing", k.rig_note())
        k._NETWORK["over"] = True
        self.assertEqual(k.rig_note(), "")

    def test_the_start_script_makes_room(self):
        self.put("Gemma-4-26B-A4B", 13.9)
        run = ts.load("keryx-miner-run")
        os.makedirs(k.MINER_DIR + "/current")
        self.addCleanup(shutil.rmtree, k.MINER_DIR)
        self.addCleanup(os.chdir, os.getcwd())
        open(k.MINER_DIR + "/current/keryx-miner", "w").close()
        with mock.patch.object(run.os, "execve") as start, contextlib.redirect_stdout(io.StringIO()):
            run.main()
            self.assertEqual(self.have(), [])
            self.assertIn("--light", start.call_args[0][1])
            with mock.patch.object(k, "make_room", side_effect=OSError("disk")), contextlib.redirect_stderr(io.StringIO()):
                run.main()
        self.assertEqual(start.call_count, 2)                                # a problem there never keeps it from starting

    def test_restart_for_the_bigger_tier(self):
        self.start()
        k.save_json(k.UPDATE_FILE, {})
        calls = []
        with mock.patch.object(k, "systemctl", lambda *a: calls.append(a) or True), contextlib.redirect_stdout(io.StringIO()):
            with height(189_400_000):
                update._first_contact()
            self.assertEqual(calls, [])
            with height(190_300_000):
                update._first_contact()
                self.assertIn(("restart", "keryx-miner"), calls)
                calls.clear()
                update._first_contact()
        self.assertEqual(calls, [])                                          # once only


class OldNode(Case):
    START, OLD, NEW = "[keryx-os] starting official miner 0.6.5\n", "[2026 INFO] Keryxd version: 1.6.9-PoM\n", "[2026 INFO] Keryxd version: v1.7.0\n"

    def setUp(self):
        super().setUp()
        shutil.rmtree(k.LOGS, ignore_errors=True)
        os.makedirs(k.LOGS)
        self.addCleanup(shutil.rmtree, k.LOGS)
        self.addCleanup(lambda: os.path.exists(k.NODE_FILE) and os.remove(k.NODE_FILE))
        k.save_json(k.RIG_FILE, {**k.rig(), "mode": "solo"})

    def log(self, text, mode="a"):
        with open(k.MINER_LOG, mode) as f:
            f.write(text)

    def test_shown_until_the_node_is_updated(self):
        w = k.NodeWatch()
        w.look()                                                             # no log yet
        self.log(self.START + self.OLD[:-9])                                 # caught in the middle of a line
        w.look()
        self.assertEqual(k.node_problem(), "")
        self.log(self.OLD[-9:])
        w.look()
        self.assertIn("version 1.6.9, it must be 1.7.0", k.rig_note())
        with mock.patch.object(k, "start_problem", lambda: ""):
            self.assertIn("version 1.6.9", ts.console.screen())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                update.status()
            self.assertIn("version 1.6.9", out.getvalue())
        self.log("", "w")                                                    # logrotate
        w.look()
        k.NodeWatch().look()                                                 # keryx-control was restarted
        self.assertIn("1.6.9", k.node_problem())
        self.log(self.NEW)                                                   # the miner connected again
        w.look()
        self.assertEqual(k.node_problem(), "")

    def test_only_new_lines_are_read(self):
        self.log(self.START + self.OLD)
        w = k.NodeWatch()
        w.look()
        self.assertEqual(w.pos, len(self.START + self.OLD))
        with mock.patch.object(k, "save_json") as save:
            w.look()
        save.assert_not_called()                                             # spares the USB stick

    def test_connected_days_before(self):
        for n, text in ((3, self.NEW), (2, self.START + self.OLD), (1, "nothing\n")):
            with gzip.open(f"{k.MINER_LOG}.{n}.gz", "wt") as f:
                f.write(text)
        self.log("nothing\n")
        k.NodeWatch().look()
        self.assertIn("1.6.9", k.node_problem())

    def test_another_node_or_a_pool(self):
        self.log(self.OLD)
        w = k.NodeWatch()
        w.look()
        k.save_json(k.RIG_FILE, {**k.rig(), "mode": "pool"})
        self.assertEqual(k.node_problem(), "")
        k.save_json(k.RIG_FILE, {**k.rig(), "mode": "solo"})
        self.log(self.START)
        w.look()
        self.assertEqual(k.node_problem(), "")

    def test_not_the_miners_fault_after_the_upgrade(self):
        self.log(self.OLD)
        k.NodeWatch().look()
        with mock.patch.object(k, "tcp_ping", lambda *a, **kw: 1.0), mock.patch.object(update.time, "time") as now:
            now.return_value = k.FIRST_CONTACT_TIME - 60
            self.assertEqual(update._outside_cause(), "")
            now.return_value = k.FIRST_CONTACT_TIME + 60
            self.assertIn("node is too old", update._outside_cause())


class NvidiaSmi(unittest.TestCase):
    def test_asked_once_for_the_same_screen(self):
        answers = {"--query-gpu=name,compute_cap,driver_version": "RTX 3090, 8.6, 620.10\nGTX 1080, 6.1, 620.10\n", "--query-gpu=memory.total": "24576\n8192\n"}
        asked, rc = [], [0]

        def run(cmd, **kw):
            asked.append(cmd[1])
            return mock.Mock(returncode=rc[0], stdout="" if rc[0] else answers[cmd[1]])
        env = {a: b for a, b in os.environ.items() if a not in ("KERYX_TEST_GPUS", "KERYX_TEST_VRAM")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(k.subprocess, "run", run), mock.patch.dict(k._SMI, clear=True), \
                mock.patch.object(k.time, "monotonic") as now:
            now.return_value = 1000
            rc[0] = 9
            self.assertEqual((k.gpus(), k.gpu_vram()), ([], []))
            rc[0] = 0                                                        # a failure is never kept
            for _ in range(3):
                self.assertEqual(k.gpus(), [("RTX 3090", 8.6, 620), ("GTX 1080", 6.1, 620)])
                self.assertEqual(k.gpu_vram(), [24576, 8192])
            self.assertEqual(len(asked), 4)
            now.return_value = 1000 + k.SMI_KEEP
            rc[0] = 9                                                        # the driver is gone: noticed at the next look
            self.assertEqual(k.gpus(), [])


class Driver(Case):
    OLD, NEW = "GTX 1080 Ti,6.1,580", "RTX 3070,8.6,580"

    def test_who_is_told_what(self):
        for gpus, version, text in ((self.OLD, "0.6.5-PoM", "does not exist for GTX 1080 Ti"), (self.NEW, "0.6.5-PoM", "Update it"),
                                    (self.NEW + ";" + self.OLD, "", "does not exist for GTX 1080 Ti"),
                                    (self.NEW, "0.6.2-PoM", ""), ("RTX 3070,8.6,595", "0.6.5", ""), ("", "0.6.5", "")):
            self.card("11264", gpus)
            got = k.driver_problem("official", version)
            self.assertTrue(text in got if text else got == "", (gpus, version, got))
            self.assertEqual(k.driver_problem("suprnova", version), "")

    def test_recommended_miner(self):
        for gpus, want in ((self.OLD, "suprnova"), (self.NEW + ";" + self.OLD, "suprnova"), (self.NEW, "official"), ("", "official")):
            self.card("11264", gpus)
            self.assertEqual(k.best_miner(), want, gpus)
            self.assertRegex(ts.web.wizard({**ts.FORM, "step": "2"}), rf'<option value="{want}" selected>[^<]*\(recommended\)')

    def test_wizard_stops(self):
        form = {**ts.FORM, "step": "2", "go": "next", "space_ok": "1"}
        self.card("11264", self.OLD)
        with mock.patch.object(ts.web, "spare_disks", lambda: []):
            page = ts.web.wizard({**form, "miner": "official"})
            self.assertIn("Choose the Suprnova miner", page)
            self.assertIn("STORAGE FOR AI MODELS", page)
            self.assertIn("CHECK AND INSTALL", ts.web.wizard({**form, "miner": "suprnova"}))
            self.assertEqual(ts.web.error_step(k.driver_problem("official")), "2")

    def test_the_rig_says_why(self):
        self.card("8192", self.NEW)
        self.assertIn("Update it", k.start_problem())
        self.assertIn("Update it", ts.console.screen())
        run = ts.load("keryx-miner-run")
        os.makedirs(k.MINER_DIR + "/current")
        self.addCleanup(shutil.rmtree, k.MINER_DIR)
        open(k.MINER_DIR + "/current/keryx-miner", "w").close()
        with mock.patch.object(run.os, "execve") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(), 78)
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
