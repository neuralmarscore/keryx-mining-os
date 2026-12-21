# Hardware test checklist

Keryx Mining OS has so far only been tested in a virtual PC (QEMU, UEFI). This list is for the first runs on a real
rig. Tick what works, and for anything that does not, open an issue with the step number, the rig's screen (photo) and
the output of `sudo journalctl -b -u keryx-firstboot -u keryx-update -u keryx-miner --no-pager | tail -200`.

**You need:** a rig with at least one NVIDIA card (8 GB VRAM or more, Volta or newer for the official miner), a USB
stick of 16 GB or more, a phone or PC in the same network, and your public `keryx:` wallet address.

## 1. Boot

- [ ] 1.1 Flash the image (`keryx-mining-os-<version>.img.xz`) with balenaEtcher or Rufus (DD mode).
- [ ] 1.2 **UEFI boot:** the rig starts from the stick and shows the KERYX boot screen, then the rig screen with address and QR code.
- [ ] 1.3 **Legacy BIOS boot** (CSM on, UEFI off in the BIOS): same as 1.2. Note the mainboard model if it does not boot.
- [ ] 1.4 The stick grows to its full size (rig screen or `df -h /`).
- [ ] 1.5 Network: the rig gets an address by cable. Note it if Wi-Fi is the only option.

## 2. NVIDIA driver

- [ ] 2.1 At first start the driver installs by itself and the rig reboots once (can take 5–15 minutes).
- [ ] 2.2 After the reboot `nvidia-smi` lists every card.
- [ ] 2.3 The installed driver is **595 or newer** (`nvidia-smi` top line). The official miner needs it.
- [ ] 2.4 If the driver is older: the log of `keryx-update` shows the warning. Note which driver Ubuntu offered.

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

## 5. Miner

- [ ] 5.1 The official miner is downloaded and verified, the install log ends with "RIG READY".
- [ ] 5.2 The first start downloads the AI model (several GB). Hashrate then shows on the rig screen and in Sentinel.
- [ ] 5.2a After the First Contact upgrade (DAA 189,350,000): `keryx-update status` shows a miner newer than 0.6.4 (official) or 0.18.5 (Suprnova), and shares are still accepted.
- [ ] 5.3 The stats API answers: `curl -s http://127.0.0.1:4067/v1/miner/stats` shows JSON.
- [ ] 5.4 Shares/blocks arrive at the pool (pool website, your address) within an hour.
- [ ] 5.5 Pull the network cable for a minute: the miner reconnects by itself.
- [ ] 5.6 Reboot the rig: mining starts again without any input.

## 6. Sentinel and farm control

- [ ] 6.1 `http://<rig address>/` on the phone opens Node Sentinel (HTTPS warning for the self-made certificate is normal).
- [ ] 6.2 EARNINGS & POOLS tab: your hashrate is filled in and the numbers look plausible.
- [ ] 6.3 Pair the rig with Sentinel on your PC (pairing code from the rig screen).
- [ ] 6.4 Power limit, clocks and fans from the FARM tab change the card (`nvidia-smi -q -d POWER,CLOCK`).
- [ ] 6.5 Watchdog: stop the miner by hand (`sudo systemctl stop keryx-miner`); it is started again.

## 7. Updates

- [ ] 7.1 `sudo keryx-update --check` finds no error.
- [ ] 7.2 After the next signed release the rig updates by itself; a broken miner is rolled back.
