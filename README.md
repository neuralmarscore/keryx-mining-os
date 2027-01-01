<div align="center">

<img src="docs/images/banner.png" alt="Keryx Mining OS with the Node Sentinel dashboard on a PC and a phone" width="100%">

# Keryx Mining OS

**A small operating system for Keryx mining rigs with NVIDIA cards.**<br>
Flash a USB stick, scan the QR code, mine.

**[⬇ Download](https://github.com/neuralmarscore/keryx-mining-os/releases/latest)** · **[Install](#download-and-flash)** · **[Farm control](#farm-control)** · **[Commands](#everyday-commands)** · **[Security](#security)** · **[Node Sentinel](https://github.com/neuralmarscore/keryx-node-sentinel)**

<table>
<tr>
<td width="50%" align="center"><a href="docs/rig-screen.png"><img src="docs/images/rig-screen.jpg" alt="Rig screen with address, QR code and setup code" width="100%"></a><br><b>1. The rig shows a QR code</b></td>
<td width="50%" align="center"><a href="docs/setup-wizard.png"><img src="docs/images/setup.jpg" alt="Setup wizard on a phone" width="100%"></a><br><b>2. Set it up on your phone</b></td>
</tr>
<tr>
<td width="50%" align="center"><a href="docs/images/dashboard.jpg"><img src="docs/images/dashboard.jpg" alt="Node Sentinel dashboard with six graphics cards in 3D" width="100%"></a><br><b>3. Watch your rig live</b></td>
<td width="50%" align="center"><a href="docs/images/farm-control.jpg"><img src="docs/images/farm-control.jpg" alt="Farm control with overclock values per card" width="100%"></a><br><b>4. Control all your rigs</b></td>
</tr>
</table>

<sub>Click a picture to enlarge it. All pictures show example data.</sub>

</div>

A small, headless operating system for Keryx mining rigs with NVIDIA cards. Flash it to a USB stick, plug the rig into your router, scan the QR code on its screen with your phone, and the rig is mining. You watch it from your phone or any PC in your home network with **[Keryx Node Sentinel](https://github.com/neuralmarscore/keryx-node-sentinel)**.

*Unofficial community tool, free and open source (GPL-3.0), in beta. Feedback is welcome.*

## Why this OS

- **Made for Keryx:** the official [Keryx Labs miner](https://github.com/Keryx-Labs/keryx-miner) (or, if you prefer, the [Suprnova fork](https://github.com/ocminer/keryx-miner-supr)), Node Sentinel and the right NVIDIA driver, nothing else.
- **No keyboard needed:** the rig's screen shows its address and a QR code. Everything else happens in the browser on your phone.
- **Updates itself, like Sentinel:** miner, Sentinel and the OS tools update on their own, and a miner that does not start is rolled back automatically.
- **Safe by design:** only your public wallet address is ever asked for, never a seed phrase. The miner is checksum-verified, OS and Sentinel updates must carry the maintainer's signature, and Sentinel never runs as root. SSH is off until you turn it on. Details: [Security](#security).

## Download and flash

1. Download `keryx-mining-os-<version>.img.xz` from the [Releases page](../../releases).
2. Flash it to a USB stick (see [Which stick size](#which-stick-size)) with [balenaEtcher](https://etcher.balena.io) or [Rufus](https://rufus.ie). Both take the `.img.xz` directly.
3. Plug the stick and a network cable into the rig and start it from the stick.
4. Scan the QR code on the rig's screen, or open the address shown there on any PC in your home network, and enter the setup code.

### Check the image (optional)

From the first release with a `.img.xz.sha256.sig` file on, you can check that the image comes from the maintainer and was not swapped. Put the image, the `.sha256` and the `.sha256.sig` file into one folder, add [`release-signing.pub`](bin/release-signing.pub), and run (Linux, OpenSSL 3; replace the version):

```bash
F=keryx-mining-os-0.5.1.img.xz
openssl pkeyutl -verify -pubin -inkey release-signing.pub -rawin -in $F.sha256 -sigfile $F.sha256.sig && sha256sum -c $F.sha256
```

It must say `Signature Verified Successfully` and `OK`. The key is the same one that every rig has in `/etc/keryx/release-signing.pub`: comparing with a rig, or with the maintainer on Discord, is safer than trusting the copy on GitHub alone.

### Which stick size

Allow about 8 GB for the system, the NVIDIA driver and the miner (an estimate, not measured on a real rig yet). The rest is for the AI model, and its size depends on your card. A rig with different cards needs one model for each tier in use.

| Card | Model download | Stick, if the model stays on it |
|---|---|---|
| 8 GB | 4.5 GB | 16 GB |
| 12 to 24 GB | 10 to 17 GB | 32 GB |
| 32 GB | 24 GB | 64 GB |
| 48 GB | 60 GB | 128 GB |
| 80 to 96 GB | 71 to 97 GB | 128 GB |
| 141 GB | 249 GB | spare SSD |

With a spare SSD for the models, a 16 GB stick is enough for every card. The setup checks the space before it installs.

**Until about a day after First Contact (26 December 2026)** the miner needs the model from before the upgrade as well, and does not mine without it: about 27 GB for 16 GB cards, 36 GB for 24 GB, 54 GB for 32 GB and 90 GB for 48 GB cards. If both do not fit, `auto` uses a smaller tier for these days and goes back to the big one by itself. If a model does not fit, downloaded ones that the rig does not need are deleted first, and only then.

Notes:
- **Secure Boot:** the stick boots with Secure Boot on. If Ubuntu has no signed driver for your card, the driver is built on the rig and Secure Boot has to be switched off in the BIOS.
- **Maintenance login:** press Ctrl+Alt+F2. User `miner`, password `keryx`. You must pick a new password at the first login.
- **SSH** is off. Turn it on after you changed the password: `sudo systemctl enable --now ssh`.
- The first start of the miner downloads its AI model (several GB). Shares follow after that.
- With the official miner the OS fetches the model from Keryx Labs' own mirror on Hugging Face, goes on where it was after an interruption and checks it (SHA-256). If the mirror fails, the miner downloads the model itself over IPFS.
- Solo: the miner only starts once the node has caught up with the network, which can take hours for a new node. The rig's screen says so meanwhile.

## Features

Click a topic to open it.

<details>
<summary><b>Start and setup</b></summary>

- **Bootable USB image:** Ubuntu 24.04 base, about 600 MB to download. UEFI (also with Secure Boot) and legacy BIOS.
- **First start:** uses the full size of the stick, gives the rig its own name and keys, and installs Ubuntu's recommended NVIDIA driver. The rig restarts once by itself (5–15 minutes).
- **Setup in the browser:** a wizard in the Sentinel look, protected by a 6-digit setup code from the rig screen (wrong codes are limited to 5 a minute, and open connections to 16 per device). If the install breaks off, the setup can be repeated from the phone. Steps: wallet → node (pool, solo with a node in your network, or solo on this rig) → GPUs & storage → install with a live log.
- **Pool list with ping (new in 0.4.0):** the setup lists the known KRX pools (Suprnova, NeuroPool, NushyPool, Nodvexa, and a field for Cryo Pool, KeryxPool, CommunistPool or any other pool) with their fee and the ping from your rig, fastest first. The list ships inside the signed OS tools.
- **AI models on a second disk (optional):** the wizard can format a spare disk for the AI models. It asks first, and never touches the system stick or a disk in use. If that disk is missing later, the miner waits for it and the rig's screen says so, instead of filling the USB stick.

</details>

<details>
<summary><b>Miner and updates</b></summary>

- **Miner from its official release:** the official Keryx Labs `keryx-miner` by default, the Suprnova fork `keryx-miner-supr` as an option in the setup. Downloaded from the miner's own GitHub release and SHA-256 verified before it runs; not bundled or modified. The official miner's escrow key lives in its own folder that only the miner can read.
- **Automatic updates with rollback:** every 6 hours. A new miner is on trial until it has really mined for 10 minutes, also when it first downloads an AI model for hours. If it does not start, crashes 3 times or stays at 0 H/s for 45 minutes without a download, the rig goes back to the previous one and tries that version again a day later (3 times at most). Problems outside the miner (pool, network, NVIDIA driver) do not count.
- **Ready for First Contact (new in 0.5.0):** the network upgrade at DAA 189,350,000 (about 26 December 2026, 14:00 UTC) brings nine AI tiers. The setup offers all of them, from 8 GB to 141 GB cards. With automatic updates on, the rig installs the new miner by itself once its maker releases it. With them off, run `sudo keryx-update install` before the upgrade. Solo miners also need `keryxd` v1.7.0 or newer.
- **Miner profile:** where each miner comes from and how it is started lives in [`bin/miner-profile.json`](bin/miner-profile.json). It is part of the signed OS tools, so it can only change with a signed OS update, never on its own.

</details>

<details>
<summary><b>Dashboard and farm control</b></summary>

- **Node Sentinel preinstalled:** your rig in 3D with live values every second, with your wallet and node filled in. Open it from any device in your home network at `https://<rig-ip>:8443`. The browser warns once, because a home network has no official certificate
- **Farm control from your PC (new in 0.3.0):** pair the rig once with Node Sentinel on your PC and steer it from Sentinel's FARM tab: restart, stop or start the miner, reboot the rig, set power limit, core and memory clock and fans per card, and save overclock profiles for several rigs. End-to-end encrypted and signed, see [Farm control](#farm-control).

</details>

## Farm control

Steer your rigs from Node Sentinel on your PC (0.28.0 or newer). The rig side is the `keryx-control` service (port 4443).

1. On the rig's screen, under **Control**, you see its address and a **pairing code** like `K7M2Q-XP9RT`. It changes every 10 minutes and after every pairing. Over SSH: `sudo keryx-control code`.
2. In Sentinel open the **FARM** tab, set a control password once, then open **Pair a rig**, enter the address and the code and press **Pair**.
3. The rig now shows up in the FARM tab with a control panel: miner restart / stop / start, reboot, and per card power limit, core clock, memory clock and fan.

**How it is protected**

- **End-to-end encrypted:** TLS 1.3 straight from your PC to the rig, no server or broker in between that could read along. The rig makes its own certificate on the first start; Sentinel remembers its fingerprint at pairing and refuses any other certificate afterwards.
- **Pairing proves both sides:** the PC and the rig each show that they know the pairing code and saw the same certificate (HMAC over the fingerprint). Someone in the middle is noticed and nothing is paired. Five wrong codes make a new code.
- **Signed commands, always:** every command (also status requests) is signed with the paired PC's Ed25519 key, over the rig's fingerprint, a counter that must always grow, the command and its values. Changed or replayed commands are refused. There is no unsigned mode.
- **No shell:** only a fixed list of commands exists. The rig itself checks every value against what the card allows (power limit between the card's min and max, clocks up to the card's maximum, fan within the driver's range).
- **Overclocks on trial:** new values run on trial (2 minutes by default). Without **Keep** in Sentinel they are undone, also earlier when a card reaches 87 °C, the GPU driver fails or the miner stops. After a restart the confirmed values only come back once the miner has run for a minute. They belong to the card, not to its slot: a card you move keeps its values, and a new card in its place starts with the defaults.
- **Heat watch after Keep:** if a card with confirmed values stays at 87 °C or more for a minute, its fan goes back to automatic and a raised power limit back to the default, for good. Locked clocks and a lowered power limit stay, they keep the card cooler. The rig does not stop the miner; if that is not enough, the card slows itself down. The command log shows what happened.
- **Crashes:** a miner that crashes is always started again, after 15 seconds and later up to 2 minutes. One you stop by hand stays stopped.
- **Watchdog (on by default):** a miner that hashed and then hangs at 0 H/s (or whose stats stop answering) for 10 minutes is restarted, at most 3 times an hour; after that it is reported instead. When the driver loses a GPU for 5 minutes the rig reboots, at most once an hour and 3 times a day, but never while packages, an update or a setup are being installed. This also covers Ubuntu's automatic security updates of the NVIDIA driver: the cards do not answer after one until the rig restarts. Sentinel shows every watchdog step and can send it to your phone (push) or by e-mail. Settings per rig in the FARM tab.
- **Log:** every command is kept on the rig with time and sender (`/var/lib/keryx/control/log.jsonl`) and shown in Sentinel.
- Remove a paired PC on the rig: `sudo keryx-control list` and `sudo keryx-control unpair <name>` (`all` removes every one). Undo all overclocks: `sudo keryx-control reset-oc`.

Notes: NVIDIA only. Clocks are *locked* (`nvidia-smi -lgc/-lmc`) instead of offsets, because offsets need a desktop (X server) on Linux; memory clock locking needs an RTX 30 card or newer. Fans are set through the driver's NVML (driver 520+). Only inside your home network: never forward port 4443 in your router.

## Install on an existing Ubuntu (without the stick)

Already have Ubuntu 22.04 or 24.04 on the rig? Copy this folder to it and run:

```bash
sudo bash install.sh
```

It checks the NVIDIA driver, asks for wallet, rig name, mode, AI tier and auto-update, installs the miner and Sentinel and shows a QR code at the end. Remove it again with `sudo bash uninstall.sh` (add `--all` to also delete models, history and the two system users `keryx` and `keryx-dash`, and to take a separate disk for the models out of the system; the escrow key for solo rewards is then kept in `/root/keryx-escrow-<date>`).

## Everyday commands

| What | Command |
|---|---|
| Status and versions | `keryx-update status` |
| Look for a new miner | `sudo keryx-update check` |
| Update the miner now | `sudo keryx-update install` |
| Go back to the previous miner | `sudo keryx-update rollback` |
| Update Sentinel / the OS tools | `sudo keryx-update sentinel` · `sudo keryx-update os` |
| Switch miner (official / Suprnova) | `sudo keryx-setup && sudo keryx-update install` |
| Change settings | `sudo keryx-setup && sudo systemctl restart keryx-miner` |
| Miner log | `tail -f /var/lib/keryx/logs/keryx-miner.log` |
| Services | `systemctl status keryx-miner keryx-sentinel keryx-control` |
| Pairing code for farm control | `sudo keryx-control code` |
| Paired PCs / remove one | `sudo keryx-control list` · `sudo keryx-control unpair <name>` |
| Undo all overclocks | `sudo keryx-control reset-oc` |

## Known limitations (beta)

- Tested in virtual PCs (UEFI and legacy BIOS): boot, growing the stick, rig identity, rig screen, setup page and Sentinel work. **Not yet tested on real rigs:** the NVIDIA driver install at first start, formatting a second disk, Secure Boot. If you have a rig, the [hardware test checklist](docs/HARDWARE-TEST.md) walks you through it.
- Solo mode needs a `keryxd` node in your network or on the rig. It must be v1.7.0 or newer, older nodes are disconnected from First Contact on. The OS does not install the node, but with automatic updates it keeps a node on the rig itself up to date: within about 6 hours after a new version is published, it is checked, installed and the node restarted. The node has to run as a systemd service of its own. To leave this out, put `"node_update": false` into `rig.json`. If the miner has connected to an older node, the rig's screen and `keryx-update status` say so.
- A node on another Linux PC can do the same: copy this folder to it and run `sudo bash install.sh --node` there. There is no automatic way back to an older node, since a new version may convert the node's database.
- Solo mode has to be authorised once by your wallet, for both miners. The setup shows the key of the rig: paste it into your wallet (card "Authorise a miner") and enter the 128-character code you get back. It is checked at once and kept across miner updates. For another wallet address or a freshly flashed stick you need a new code. Only normal addresses work, not ECDSA or multisig. Tested with a real wallet and node: blocks were accepted. The payout to the wallet is not tested yet. Solo rewards stay locked for 792,000 blocks (about 22 hours), and only the miner in solo mode claims them: do not wipe the rig or leave it in pool mode for good before that.
- Solo rewards stay locked for a while and can only be claimed with the rig's escrow key. Back up `/var/lib/keryx/miner-state` before you flash the stick again. To restore it on a new rig: copy the files back, run `sudo chown -R keryx:keryx /var/lib/keryx/miner-state` and restart the miner.
- First Contact tiers: `ultra`, `very-ultra` and `max` mean 48, 80 and 96 GB cards in the First Contact miner, but 80, 96 and 141 GB in older ones; `very-max` (141 GB) is new. If you picked one of these by hand, check it after the miner update, or use `auto`.
- AI tier `auto` with the official miner: that miner has no auto mode of its own (without a tier flag it never goes above the 16 GB tier), so the OS picks the flag at every miner start: the biggest tier that the cards, the system memory (28 GB for `ultra`, 124 GB for `very-max`) and the free space allow. The flag is in the `starting official miner` line of the miner log. Tested with simulated cards only.
- Whether the Suprnova fork accepts `very-max` is not known yet.
- NVIDIA only (the Keryx miner is CUDA). AMD cards are not supported.
- The official miner (0.6.3 and newer) refuses NVIDIA drivers older than 595. The setup page, the rig's screen and `keryx-update status` say so, and an older miner that still works is kept. **GTX 10, Titan V, Tesla P and Tesla V100 cards** have no such driver (their last one is the 580): the setup recommends the Suprnova miner for them. One such card is enough, because all cards of a rig share one driver. Not tested on real rigs yet.
- The rig keeps the running miner and the one before it. If there is not enough space for a new one, nothing is downloaded and the rig's screen says how much is missing.
- The official miner 0.6.5 was tested on one card (RTX 2000 Ada, 16 GB, tier `light`), solo and in a pool, in a container without systemd. Other cards and tiers, and rigs with several cards, are not tested yet. In a pool its own counter of accepted blocks stays at 0: the shares are in the miner log.
- Farm control: tested with simulated cards only. Power limit, clock locking and fans on real cards are not tested yet.
- Firewall: never forward ports 80, 4443, 8443 or 8501 in your router.

## Security

What a rig trusts, and why:

| What | Where from | How it is checked | Runs as |
|---|---|---|---|
| OS tools, services, miner profile | this repository's releases | Ed25519 signature with the maintainer's offline key (`/etc/keryx/release-signing.pub`), version must be newer | root |
| AI models (official miner) | Keryx Labs' mirror on Hugging Face, a fixed revision | SHA-256 from the signed miner profile, then the miner's own check | user `keryx` |
| USB image (you, before flashing) | this repository's releases, built by GitHub | Ed25519 signature of its `.sha256` file with the same offline key, see [Check the image](#check-the-image-optional) | – |
| Miner | the miner's own GitHub release (Keryx Labs or Suprnova) | SHA-256 published with that release | user `keryx` |
| Commands from your PC (farm control) | a PC you paired with the code from the rig's screen | TLS 1.3, Ed25519 signature of every command with that PC's key, growing counter, fixed command list, limits per card | root (`keryx-control`) |
| Node Sentinel | Sentinel's GitHub release | Ed25519 signature of its `SHA256SUMS` with the same offline key, version must be newer | user `keryx-dash` (cannot read the escrow key, never root) |

- The miner profile is never fetched on its own. Which miner, from which repository, with which arguments, only changes with a signed OS update.
- The setup page (port 80) runs as root and therefore never loads Sentinel code.
- Rigs that started on 0.1.0 had no signing key yet: they take the key from the first update (0.2.0) once, and from then on only accept signed updates.
- Found a problem? Please report it privately to `raran88` on Discord rather than in a public issue.

## For contributors and maintainers

<details>
<summary><b>Where things live on a rig</b></summary>

| Path | What |
|---|---|
| `/etc/keryx/rig.json` | your settings |
| `/opt/keryx/bin` | the OS tools (this repository's `bin/`) |
| `/opt/keryx/miner/versions/<ver>` | installed miner versions; `current` points to the active one |
| `/opt/keryx/sentinel` | Node Sentinel |
| `/var/lib/keryx/models` | AI models (they survive miner updates) |
| `/var/lib/keryx/miner-state` | the miner's escrow key, authorisation and state for solo mining (only the miner user can read it; back it up) |
| `/var/lib/keryx/miner-home` | what else the miner keeps (its IPFS data) |
| `/etc/keryx/release-signing.pub` | the key OS updates must be signed with (never replaced by an update) |
| `/var/lib/keryx/logs` | logs, rotated daily |
| `/etc/keryx/control` | farm control: the rig's TLS certificate and key, paired PCs, pairing code (root only) |
| `/var/lib/keryx/control` | farm control: confirmed overclocks and the command log (root only) |

</details>

<details>
<summary><b>Project layout</b></summary>

- `bin/keryxos.py` – shared helpers: paths, settings, miner profile, GitHub releases, safe downloads
- `bin/keryx-update` – updates for miner, Sentinel and the OS tools, with rollback
- `bin/keryx-setup` – setup wizard in the terminal (used by `install.sh`)
- `bin/keryx-web` – setup wizard in the browser (port 80)
- `bin/keryx-control` – farm control for Sentinel (TLS, pairing, signed commands, overclock trial)
- `bin/keryx-console` – status screen with QR code on the rig's monitor
- `bin/keryx-firstboot` – first start: grow the stick, identity, NVIDIA driver
- `bin/keryx-data-disk` – formats a spare disk for the AI models
- `bin/keryx-miner-run` – starts the miner with the arguments from the profile
- `bin/miner-profile.json` – where each miner comes from and how it is started
- `bin/release-signing.pub` – public key of the release signing key
- `tools/sign-release.py` – signs a release on the maintainer's own computer
- `systemd/` – the services and the update timer
- `image/build-image.sh` – builds the USB image
- `tests/` – tests (`python3 -m unittest discover -s tests`), run by GitHub for every push and pull request
- `pyproject.toml` – settings of the code checks, also run by GitHub: `pip install ruff==0.17.8 mypy==2.5.0`, then `ruff check .` and `mypy`. They are only for working on the code, a rig does not need them

</details>

<details>
<summary><b>Building the image</b></summary>

`sudo bash image/build-image.sh <version>` on Ubuntu (needs `debootstrap gdisk dosfstools mtools xz-utils zerofree`). Node Sentinel is taken from its latest signed release (the build stops if the signature is missing or wrong). GitHub Actions (`.github/workflows/build-image.yml`) does it whenever a release is published and attaches the image to it. A test build without a release: Actions → Build Mining OS image → Run workflow. Such a build does not update its OS tools by itself; `sudo keryx-update os` replaces them with the last release.

</details>

<details>
<summary><b>Releasing an update</b></summary>

Rigs with auto-update on check this repository's releases every 6 hours, but they only install a release that carries a **signed tools package**. The private signing key stays on the maintainer's computer, never on GitHub.

Once: `pip install cryptography`, then `python tools/sign-release.py keygen` (only Python is needed, git is optional). Keep the `.key` file and its password safe (and backed up), and put the printed `release-signing.pub` into `bin/` of this repository.

For every release:

1. Raise `VERSION` (e.g. `0.2.1`), push to `main`.
2. On GitHub create a **Release** with the tag `v0.2.1`. GitHub builds the USB image and attaches it.
3. On your computer: `python tools/sign-release.py sign v0.2.1` (uses your git checkout if there is one, otherwise downloads the tag from GitHub).
4. Upload the two files from `dist/` (`keryx-mining-os-tools-0.2.1.tar.gz` and `.sig`) to that release.

5. When GitHub has attached the image: `python tools/sign-release.py image v0.2.1`, and upload `dist/keryx-mining-os-0.2.1.img.xz.sha256.sig`. The tool downloads the image and signs the checksum it calculated itself. The signature proves that the image was not changed after you signed it. It cannot prove what GitHub built into it, so check first that the build in the Actions tab ran from your tag, or build the image yourself and sign that file.

Until step 4 is done, rigs simply wait. A package that is not signed with the right key, is changed, or is older than what a rig has, is refused.

Node Sentinel releases are signed with the same key: after GitHub has attached the Sentinel ZIPs to a release (e.g. `v0.27.0`), run `python tools/sign-release.py sentinel v0.27.0` and upload the three files from `dist/sentinel-0.27.0/` to that Sentinel release. Rigs (and the Sentinel program's own "Update now") only install a Sentinel release once it is signed. Sign the Sentinel release before publishing an OS release, because the image build takes the latest signed Sentinel.

</details>

<details>
<summary><b>Forking</b></summary>

Forks are welcome (GPL-3.0, see [License](#license)). Rigs only accept updates signed with the key in `/etc/keryx/release-signing.pub`, so a fork can never push updates to rigs running this OS, and this project's releases never reach rigs running a fork. To run your own fork with working updates:

1. `python tools/sign-release.py keygen` to make your own signing key, and put your `release-signing.pub` into `bin/`.
2. Change the repositories in `bin/miner-profile.json` (`sentinel`, `os`), `OS_REPO` in `bin/keryxos.py`, `GITHUB_REPO`/`SENTINEL_REPO` in `tools/sign-release.py` and `SENTINEL_REPO` in `image/build-image.sh`.
3. If you also fork Node Sentinel: put your public key into `RELEASE_KEY_PEM` in its `sentinel/signing.py`.
4. Sign your releases as described above. Without your own key, a fork builds and runs, but its rigs refuse every OS and Sentinel update.

</details>

## Credits

Idea: **rocknrollfella** · built by **raran88** · miners: [keryx-miner](https://github.com/Keryx-Labs/keryx-miner) by Keryx Labs (default) and [keryx-miner-supr](https://github.com/ocminer/keryx-miner-supr) by ocminer / Suprnova (optional). Each miner has its own license; this OS only downloads and starts their official releases.

Feedback and bugs: [Issues](../../issues) · Discord: `raran88`

## License

GNU GPL v3 – Copyright (c) 2026 raran88. See the `LICENSE` file. You may use, change and share this OS, also commercially, as long as your changed version stays open source under the GPL and keeps this copyright notice.

Node Sentinel, which the image includes, is a separate program with its own license: GPL v3 from version 0.37.0 on, the MIT License up to 0.36.1. Its name and logo have [rules of their own](https://github.com/neuralmarscore/keryx-node-sentinel/blob/main/TRADEMARK.md).
