"""Checks for tools/driver-bench/keryx-driver-bench.py (no miner or GPU needed)."""
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("bench", os.path.join(HERE, "..", "tools", "driver-bench", "keryx-driver-bench.py"))
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


class DriverBenchTest(unittest.TestCase):
    def test_mask_hides_wallet(self):
        out = bench.mask("start -a keryx:qrr73swmxjjn55ql4ckx7fhhyl9h54t36d6l7sx now")
        self.assertNotIn("swmxjjn55", out)
        self.assertIn("keryx:qr…(masked)", out)

    def test_describe(self):
        d = bench.describe([10, 10, 10, None])
        self.assertEqual(d["avg"], 10)
        self.assertEqual(d["stability_pct"], 100)
        self.assertIsNone(bench.describe([]))

    def test_log_lines_to_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = SimpleNamespace(label="t", out=os.path.join(tmp, "r"), warmup=0, miner=[], log=None, stats_url="x", stats_port=4067)
            b = bench.Bench(a)
            for line in ["Inference task [a1]: PoW suspended", "Inference [a1]: starting LLM inference (max_tokens=64)",
                         "Inference [a1]: inference complete, IPFS CID=x", "ERROR CUDA_ERROR_LAUNCH_FAILED keryx:qrr73swmxjjn55ql4ckx7fh"]:
                b.line(line)
            b.samples = [{"t": 0, "miner": {"version": "0.6.4", "total_mhs": 30.0, "accepted": 1, "rejected": 0,
                                            "gpus_mhs": [30.0], "gpus_temp": [60]}, "gpus": None}]
            b.log.close()
            with redirect_stdout(io.StringIO()):
                res = b.finish({"os": "test", "gpus": []})
            self.assertEqual(res["ai"]["ok"], 1)
            self.assertEqual(res["errors"], 1)
            self.assertEqual(res["hashrate_total"]["avg"], 30.0)
            for name in ("report.md", "result.json", "miner.log"):
                with open(os.path.join(a.out, name), encoding="utf-8") as f:
                    self.assertNotIn("swmxjjn55", f.read(), name)
            buf = io.StringIO()
            with redirect_stdout(buf):
                bench.compare([os.path.join(a.out, "result.json")] * 2)
            self.assertIn("Hashrate avg MH/s", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
