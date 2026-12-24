"""Tests for the USB image: which firmware its package filter lets through, the clock, and the miner service.
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import fnmatch
import os
import re
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(name):
    with open(os.path.join(REPO, name), encoding="utf-8") as f:
        return f.read()


def dpkg_keeps(rules, path):
    """Like dpkg: the last rule that matches counts, and "*" also matches "/"."""
    keep = True
    for rule in rules.splitlines():
        kind, _, pattern = rule.partition("=")
        if kind in ("path-exclude", "path-include") and fnmatch.fnmatchcase(path, pattern):
            keep = kind == "path-include"
    return keep


class CodeChecks(unittest.TestCase):
    def test_every_tool_is_checked(self):
        """Tools without .py at the end are only looked at if they are in both lists."""
        ruff, mypy = read("pyproject.toml").split("[tool.mypy]")
        for name in sorted(os.listdir(os.path.join(REPO, "bin"))):
            if name.endswith((".json", ".pub")) or name == "__pycache__":
                continue
            if name.endswith(".py") or "python" in read("bin/" + name).split("\n", 1)[0]:
                self.assertIn(f'"bin/{name}"', mypy)
                if not name.endswith(".py"):
                    self.assertIn(f'"bin/{name}"', ruff)


class Image(unittest.TestCase):
    def filter(self):
        """The filter exactly as the build script writes it."""
        part = re.search(r'^cat > "\$MNT/etc/dpkg/dpkg\.cfg\.d/keryx-firmware".*?^done$', read("image/build-image.sh"), re.S | re.M)[0]
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(t + "/etc/dpkg/dpkg.cfg.d")
            subprocess.run(["bash", "-euc", part], env={**os.environ, "MNT": t}, check=True)
            with open(t + "/etc/dpkg/dpkg.cfg.d/keryx-firmware", encoding="utf-8") as f:
                return f.read()

    def test_the_firmware_of_the_nvidia_driver_is_kept(self):
        rules = self.filter()
        for top in ("/lib/firmware/", "/usr/lib/firmware/"):
            for path, kept in (("nvidia/595.112.07/gsp_ga10x.bin", True), ("nvidia/620.73.04/gsp_tu10x.bin", True),
                               ("nvidia/ga102/gsp/booter_load-535.113.01.bin", False), ("i915/adlp_guc_70.bin", True),
                               ("qcom/venus.mdt", False)):
                self.assertEqual(dpkg_keeps(rules, top + path), kept, top + path)

    def test_the_clock_is_set(self):
        script = read("image/build-image.sh")
        packages = re.search(r"--no-install-recommends \\\n(.*?)>/dev/null", script, re.S)[1].replace("\\", " ").split()
        self.assertIn("systemd-timesyncd", packages)
        self.assertRegex(script, r"systemctl enable .*systemd-timesyncd")

    def test_the_miner_is_always_started_again(self):
        unit = read("systemd/keryx-miner.service")
        self.assertRegex(unit, r"(?m)^StartLimitIntervalSec=0$")
        self.assertNotIn("StartLimitBurst", unit)
        self.assertRegex(unit, r"(?m)^Restart=on-failure$")          # not "always": a miner stopped by hand stays stopped

    def test_only_the_models_belong_to_the_miner(self):
        for name in ("image/build-image.sh", "install.sh"):
            for line in read(name).splitlines():
                if re.search(r"chown|install -d.* -o keryx", line):
                    self.assertNotRegex(line, r"/var/lib/keryx(/logs\S*)?(\s|;|$)", name)


if __name__ == "__main__":
    unittest.main()
