# Hardware test checklist

Keryx Mining OS has so far only been tested in a virtual PC (QEMU, UEFI). This list is for the first runs on a real
rig. Tick what works, and for anything that does not, open an issue with the step number, the rig's screen (photo) and
the output of `sudo journalctl -b -u keryx-firstboot -u keryx-update -u keryx-miner --no-pager | tail -200`.

**You need:** a rig with at least one NVIDIA card (8 GB VRAM or more, Volta or newer for the official miner), a USB
stick of 16 GB or more (see "Which stick size" in the README), a phone or PC in the same network, and your public `keryx:` wallet address.

## 1. Boot

- [ ] 1.1 Flash the image (`keryx-mining-os-<version>.img.xz`) with balenaEtcher or Rufus (DD mode).
- [ ] 1.2 **UEFI boot:** the rig starts from the stick and shows the KERYX boot screen, then the rig screen with address and QR code.
- [ ] 1.3 **Legacy BIOS boot** (CSM on, UEFI off in the BIOS): same as 1.2. Note the mainboard model if it does not boot.
- [ ] 1.4 The stick grows to its full size (rig screen or `df -h /`).
- [ ] 1.4b The clock is right a minute after the start: `timedatectl` says "System clock synchronized: yes".
- [ ] 1.5 Network: the rig gets an address by cable. Note it if Wi-Fi is the only option.

## 2. NVIDIA driver

- [ ] 2.1 At first start the driver installs by itself and the rig reboots once (can take 5–15 minutes).
- [ ] 2.2 After the reboot `nvidia-smi` lists every card. Also with an RTX 50 card, which needs the driver's firmware: `ls /lib/firmware/nvidia/*/` shows `gsp_*.bin` files.
- [ ] 2.3 The installed driver is **595 or newer** (`nvidia-smi` top line). The official miner needs it.
- [ ] 2.3b Start a fresh stick without network: the screen says that the driver could not be installed. Plug the cable in: it is installed within the next tries or after a restart. Same with a stick that was first started without a card.
- [ ] 2.3c While the driver is being installed, INSTALL on the setup page only answers that the rig restarts first.
- [ ] 2.4 If the driver is older (GTX 10 cards get the 580): the setup recommends the Suprnova miner and does not accept the official one. Note which driver Ubuntu offered.
- [ ] 2.5 After an automatic driver update (`nvidia-smi` says "Driver/library version mismatch") the rig restarts by itself within about 5 minutes.

## 3. Setup on the phone

- [ ] 3.1 Scanning the QR code opens the setup page, the setup code is filled in.
- [ ] 3.2 **Pool list:** the pools show with fee and ping, fastest first. Note the ping of your favourite pool.
- [ ] 3.3 Pick a pool and finish the setup. For NushyPool, the official miner must be selected.
- [ ] 3.4 "Other pool" with a URL from a pool website (e.g. Cryo Pool, `stratum+ssl://…`) is accepted.
- [ ] 3.5 GPUs page: every card is listed with name and driver.

## 4. Data disk (optional, erases the disk!)

- [ ] 4.1 Use an **empty** second SSD only. Pick it under "Storage for AI models" and confirm erasing.
- [ ] 4.2 After the install the disk is mounted (`lsblk`, mount point under `/var/lib/keryx`) and models land there.
- [ ] 4.3 After a reboot the disk is mounted again.
- [ ] 4.4 Switch the rig off, unplug the data disk and start it: the rig's screen says that the disk is not there, the miner waits and downloads nothing. With the disk back it mines again.

## 5. Miner

- [ ] 5.1 The official miner is downloaded and verified, the install log ends with "RIG READY".
- [ ] 5.2 The first start downloads the AI model (several GB). Hashrate then shows on the rig screen and in Sentinel.
- [ ] 5.2d Official miner: the miner log says `downloading the AI model ... from huggingface.co` and `checksum OK`. Unplug the network cable for a minute meanwhile: the download goes on where it was.
- [ ] 5.2e `sudo systemctl stop keryx-miner` ends the miner within about 10 seconds, also while it downloads or loads its AI model.
- [ ] 5.2b AI tier `auto` (official miner): `grep 'starting official' /var/lib/keryx/logs/keryx-miner.log | tail -1` shows the flag of your
  biggest card (24 GB `--high`, 32 GB `--very-high`, 48 GB `--ultra`; 16 GB has none), and the miner names the same tier.
- [ ] 5.2a After the First Contact upgrade (DAA 189,350,000): `keryx-update status` shows a miner newer than 0.6.4 (official) or 0.18.5 (Suprnova), and shares are still accepted.
- [ ] 5.2c Before First Contact, 16 or 24 GB card, 32 GB stick without a data disk: the miner starts with `--light` and mines. From 27 December on it starts again with the tier of the card (at the latest 7 hours later), and `ls /var/lib/keryx/models` no longer shows the old models if the space was needed.
- [ ] 5.3 The stats API answers: `curl -s http://127.0.0.1:4067/v1/miner/stats` shows JSON.
- [ ] 5.4 Shares/blocks arrive at the pool (pool website, your address) within an hour.
- [ ] 5.5 Pull the network cable for a minute: the miner reconnects by itself.
- [ ] 5.6 Reboot the rig: mining starts again without any input.
- [ ] 5.6b Solo only: with a node older than 1.7.0 the rig's screen says so within two minutes after the miner has connected, and no longer once the node is updated and the miner has connected again.
- [ ] 5.6e Solo only, with a new node: the rig's screen says that the node is still catching up with the network. The miner starts by itself when it is done, and only then downloads its AI model.
- [ ] 5.6c Solo only: with an older node running as a systemd service, `sudo keryx-update node` installs the newest one, the node restarts with the same settings and keeps its data, and the miner connects again.
- [ ] 5.6d The same on a separate Linux PC with `sudo bash install.sh --node`.
- [ ] 5.7 Solo only: the last setup page shows the rig's key, the wallet (card "Authorise a miner") returns a code, the setup accepts it, and the miner log shows no escrow error. After `sudo keryx-update install` it still mines without asking again.

## 6. Sentinel and farm control

- [ ] 6.1 `http://<rig address>/` on the phone opens Node Sentinel (HTTPS warning for the self-made certificate is normal).
- [ ] 6.2 EARNINGS & POOLS tab: your hashrate is filled in and the numbers look plausible.
- [ ] 6.3 Pair the rig with Sentinel on your PC (pairing code from the rig screen).
- [ ] 6.4 Power limit, clocks and fans from the FARM tab change the card (`nvidia-smi -q -d POWER,CLOCK`).
- [ ] 6.4b With confirmed values on one card: switch the rig off, swap two cards and start it. The values are on the same card as before (`nvidia-smi -q -d POWER,CLOCK`), not on the same slot.
- [ ] 6.5 Crash: `sudo systemctl kill -s SIGKILL keryx-miner`; the miner is started again after 15 seconds (after several crashes in a row it takes up to 2 minutes), however often you repeat it.
- [ ] 6.5b Stopped by hand (`sudo systemctl stop keryx-miner`) it stays stopped, until `sudo systemctl start keryx-miner` or the next restart of the rig.
- [ ] 6.5c The miner cannot change where its log goes: `ls -ld /var/lib/keryx /var/lib/keryx/logs` shows root as the owner of both, and the miner still mines (its own files are in `/var/lib/keryx/miner-home`).

## 7. Updates

- [ ] 7.1 `sudo keryx-update check` finds no error.
- [ ] 7.2 After the next signed release the rig updates by itself; a broken miner is rolled back.
- [ ] 7.2b `ls /opt/keryx/miner/versions` never shows more than two miners after an update, and no `keryx-dl-` folder stays in `/opt/keryx/miner`.
- [ ] 7.3 After a miner update `keryx-update status` says "new, on trial", and no longer after about 10 minutes of mining.
