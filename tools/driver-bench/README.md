# Keryx driver bench

Runs the official [keryx-miner](https://github.com/Keryx-Labs/keryx-miner) for a fixed time and writes a short report.
It is made to compare GPU drivers on the same machine, for example the stock NVIDIA driver against
[nvdriver](https://github.com/nvdriver/nvdriver). You can also use it for any "does keryx-miner run well on this box?" check.

It needs Python 3.8 or newer. Nothing else has to be installed. It works on Linux and Windows.

## What it measures

- **Hashrate** for the total and per GPU: average, min/max and stability, from the miner's stats API
- **Shares**: accepted and rejected
- **AI requests**: how many succeeded, failed or were still running at the end, plus the time on the GPU and the total time per request, and how long mining was paused for AI. This uses the same log parser as the Keryx Node Sentinel.
- **GPU sensors** from `nvidia-smi`, if the driver offers it: temperature, power, clocks, VRAM and load. With a driver that has no `nvidia-smi`, this part is simply empty.
- **Driver info**: driver and CUDA version, and the loaded kernel modules (`nvidia*`, `nvdriver`, …)
- **Error lines** in the miner log, crashes and the time to the first hash

Wallet addresses are masked in every file it writes. Prompts and answers are never recorded, because the miner does not log them.

## Run it

Put your normal miner command after `--`. The bench adds `--stats-bind 127.0.0.1 --stats-port 4067` if it is missing.

```bash
# 1) stock driver
python3 keryx-driver-bench.py run --label stock --minutes 30 -- \
    ./keryx-miner -a keryx:YOUR_ADDRESS -s POOL_HOST:PORT

# 2) switch the driver, reboot, then run the same command again
python3 keryx-driver-bench.py run --label nvdriver --minutes 30 -- \
    ./keryx-miner -a keryx:YOUR_ADDRESS -s POOL_HOST:PORT

# 3) side by side
python3 keryx-driver-bench.py compare bench-stock-*/result.json bench-nvdriver-*/result.json
```

The first 3 minutes are a warm-up and are left out of the averages, because the model loads during that time. You can change this with `--warmup`.
Press Ctrl+C at any time and the report is still written with what was measured.

Other options:

- `--restart` starts the miner again if it exits. The restarts are counted in the report.
- `--log FILE` also follows a log file. Use this when the miner writes its own log or runs as a service.
- `--stats-url URL` together with `--log`, but without a miner command, only watches a miner that is already running.

## Output

Each run gets its own folder, `bench-<label>-<time>/`, with these files:

| File | What is in it |
|---|---|
| `report.md` | the summary, ready to paste into Discord or GitHub |
| `result.json` | all numbers (input for `compare`) |
| `samples.csv` | one row per GPU every 10 s |
| `ai_requests.csv` | one row per AI request with its timings |
| `miner.log` | the miner output with seconds since start |

## Fair comparison tips

- Use the same machine, the same cards, the same miner version, the same pool and the same run length.
- Run for at least 30 minutes. AI requests come in at random, so short runs see only a few of them.
- AI requests depend on the network, so compare the **time per request** more than the count.

Part of Keryx Mining OS (GPL-3.0). Fan-made, not by Keryx Labs. © 2026 RaRan88
