"""Tests for keryx-firstboot. The script changes the computer it runs on (partitions, host name, SSH keys), so here it
never gets near the real commands: PATH holds only stand-ins and a few harmless basics, all paths lead into a temp
folder, and it does not run as root.
Run from the repository root:  python3 -m unittest discover -s tests -v"""
import fcntl
import os
import shutil
import subprocess
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASICS = ("cat", "basename", "touch", "rm", "sed", "head", "od", "tr", "grep", "seq", "find")
STUBS = ("findmnt", "lsblk", "sgdisk", "growpart", "resize2fs", "systemd-machine-id-setup", "hostnamectl", "ssh-keygen", "curl",
         "sleep", "apt-get", "systemctl", "ubuntu-drivers", "lspci", "nvidia-smi", "dpkg-query")
CARD = 'echo "01:00.0 VGA compatible controller: NVIDIA Corporation"'
INSTALL = 'touch "$KERYX_ROOT/driver" "$KERYX_ROOT/lib/modules/6.8/nvidia.ko"'


@unittest.skipUnless(shutil.which("flock", path="/usr/bin:/bin"), "needs flock")
class FirstBoot(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="kf-test-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.t)
        for d in ("bin", "run", "etc/ssh", "var/lib/keryx/logs", "lib/modules/6.8"):
            os.makedirs(f"{self.t}/{d}")
        self.write("etc/hosts", "127.0.1.1 old\n")
        shutil.copyfile(REPO + "/bin/keryx-firstboot", self.t + "/script")      # the repository may be closed to other users
        for c in BASICS + ("flock",):
            os.symlink(shutil.which(c, path="/usr/bin:/bin"), f"{self.t}/bin/{c}")
        for c in STUBS:
            self.stub(c)
        self.stub("lspci", CARD)
        self.stub("nvidia-smi", "exit 9")
        self.stub("dpkg-query", '[ -f "$KERYX_ROOT/driver" ] && echo "nvidia-driver-620-open installed" || echo "nvidia-driver-580 not-installed"')

    def write(self, name, text):
        with open(f"{self.t}/{name}", "w") as f:
            f.write(text)

    def stub(self, name, body=""):
        self.write("bin/" + name, f'#!/bin/bash\necho "{name} $*" >> "$KERYX_ROOT/calls"\n{body}\n')
        os.chmod(f"{self.t}/bin/{name}", 0o755)

    def start(self):
        """Starts it. A stand-in that is missing or cannot be run ends the test before anything happens."""
        for c in STUBS:
            self.assertTrue(os.access(f"{self.t}/bin/{c}", os.X_OK) and not os.path.islink(f"{self.t}/bin/{c}"), c)
        user = {}
        if os.geteuid() == 0:
            user = {"user": 65534, "group": 65534, "extra_groups": []}
            for path, _dirs, files in os.walk(self.t):
                for p in [path] + [os.path.join(path, f) for f in files]:
                    os.lchown(p, 65534, 65534)
        if os.path.exists(self.t + "/calls"):
            os.remove(self.t + "/calls")
        return subprocess.Popen(["/bin/bash", self.t + "/script"], env={"PATH": self.t + "/bin", "KERYX_ROOT": self.t},
                                cwd="/", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **user)

    def boot(self):
        """(exit code, text on the rig's screen, driver installs, restarts) of one start of the rig"""
        p = self.start()
        self.out = p.communicate(timeout=30)[0]
        self.assertNotIn("command not found", self.out)
        return p.returncode, self.screen(), self.count("ubuntu-drivers install"), self.count("systemctl reboot")

    def screen(self):
        try:
            with open(self.t + "/var/lib/keryx/firstboot-status") as f:
                return f.read().strip()
        except FileNotFoundError:
            return ""

    def count(self, call):
        try:
            with open(self.t + "/calls") as f:
                return sum(line.startswith(call) for line in f)
        except FileNotFoundError:
            return 0

    def test_driver_is_installed_once(self):
        self.stub("ubuntu-drivers", INSTALL)
        self.assertEqual(self.boot(), (0, "driver installed, restarting", 1, 1))
        self.assertEqual(self.count("hostnamectl set-hostname keryx-rig-"), 1)
        self.stub("nvidia-smi")
        self.assertEqual(self.boot(), (0, "", 0, 0))
        self.assertEqual((self.count("hostnamectl"), self.count("resize2fs")), (0, 0))       # the identity stays

    def test_failed_download_is_tried_again(self):
        self.stub("ubuntu-drivers", "echo 'E: Unable to fetch'")                              # and reports success, like the real one
        rc, screen, tries, reboots = self.boot()
        self.assertEqual((rc, tries, reboots), (1, 3, 0))
        self.assertIn("driver install failed", screen)
        self.stub("ubuntu-drivers", INSTALL)
        self.assertEqual(self.boot(), (0, "driver installed, restarting", 1, 1))

    def test_driver_without_kernel_module_is_not_enough(self):
        self.stub("ubuntu-drivers", 'touch "$KERYX_ROOT/driver"')
        self.assertEqual(self.boot()[2:], (3, 0))

    def test_card_that_is_added_later(self):
        self.stub("lspci")
        self.assertEqual(self.boot(), (0, "", 0, 0))
        self.stub("lspci", CARD)
        self.stub("ubuntu-drivers", INSTALL)
        self.assertEqual(self.boot()[2:], (1, 1))

    def test_card_that_never_answers_does_not_restart_the_rig_forever(self):
        self.stub("ubuntu-drivers", INSTALL)
        self.boot()
        for _ in range(2):
            rc, screen, tries, reboots = self.boot()
            self.assertEqual((rc, tries, reboots), (1, 0, 0))
            self.assertIn("no card answers", screen)

    def test_it_waits_for_a_running_setup(self):
        self.stub("ubuntu-drivers", INSTALL)
        with open(self.t + "/run/keryx-setup.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = self.start()
            end = time.time() + 20
            while "waiting for the setup" not in self.screen() and time.time() < end:
                time.sleep(0.05)
            time.sleep(0.3)
            self.assertIn("waiting for the setup", self.screen())
            self.assertEqual((p.poll(), self.count("ubuntu-drivers"), self.count("systemctl")), (None, 0, 0))
        p.communicate(timeout=30)
        self.assertEqual((self.count("ubuntu-drivers"), self.count("systemctl reboot")), (1, 1))

    def test_no_setup_starts_until_the_rig_is_down(self):
        self.stub("ubuntu-drivers", INSTALL)
        busy = 'flock -n "$KERYX_ROOT/run/keryx-setup.lock" true && echo free || echo held'
        self.stub("systemctl", busy + ' >> "$KERYX_ROOT/locks"')
        self.stub("apt-get", busy + ' >> "$KERYX_ROOT/locks"')
        self.boot()
        with open(self.t + "/locks") as f:
            self.assertEqual(f.read().split(), ["held", "held"])


if __name__ == "__main__":
    unittest.main()
