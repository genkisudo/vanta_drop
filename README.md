# vanta_drop

Production-grade airdrop tool for distributing **$VANTA (Bittensor Subnet 8 alpha)** from a CSV list to hundreds of Bittensor wallets, built on the **Bittensor v11 SDK**.

> **How $VANTA transfers work on Bittensor:**
> $VANTA is Subnet 8's alpha token, so it exists on-chain as **stake** delegated to a validator hotkey.
> Airdropping $VANTA uses `SubtensorModule.transfer_stake` (`bt.TransferStake`), which transfers stake
> **ownership** from your coldkey to each recipient's coldkey while keeping it staked on the same validator
> hotkey. Recipients do not need to hold TAO to receive stake.

---

## Repository Contents

| File | Description |
|---|---|
| `vanta_airdrop.py` | **Primary production script.** Uses Bittensor v11 (`bt.Subtensor`, `bt.TransferStake`, `bt.Batch`, `bt.Policy`) with full upfront validation, on-chain preflight checks, typed live confirmation, chunked batching with 1-by-1 fallback, and an `fsync`'d resumable CSV log. |
| `vanta_airdrop.sh` | Lightweight `btcli tx transfer-stake` Bash alternative for simple 1-by-1 runs. |
| `tests/test_vanta_airdrop.py` | Unit and integration test suite covering SS58 checksums, CSV parsing, fat-finger guardrails, preflight checks, batch fallback, double-send protection, lockfiles, and the Bash script. |

---

## Requirements

- **Python 3.10–3.14**
- **`bittensor` v11** (single unified package that includes both the Python SDK and `btcli`):
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  pip install bittensor
  ```
- A funded Bittensor coldkey holding:
  1. **Unlocked SN8 ($VANTA) stake** on a validator hotkey, strictly greater than your CSV total (Bittensor runtime v431+ `transfer_stake` is strict and no longer shrinks oversize amounts after alpha-paid fees — leave a small dust margin).
  2. **Free TAO** in the coldkey for transaction fees (~`0.000403 τ` per 1-by-1 transfer on `finney`, plus existential deposit margin).

---

## Recipient CSV Format

`vanta_airdrop.py` accepts flexible exports from Excel, Google Sheets, or hand-edited files:

- **Columns:** Column 1 = recipient SS58 coldkey, Column 2 = amount in **alpha** (not TAO or rao). Extra columns (e.g. `note`, `user_id`) are ignored.
- **Header row:** Optional — automatically detected and skipped.
- **Formatting:** UTF-8 (with or without BOM), CRLF or LF line endings, blank lines, and `#` comment lines are handled cleanly.

Example `recipients.csv`:
```csv
address,amount_alpha,note
5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty,12.5,early contributor
5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy,3,community reward
```

- Every address must be a valid Bittensor SS58 coldkey (network prefix `42`, starting with `5…`, valid Blake2b checksum). `0x`/EVM addresses are not supported.
- Amounts must be strictly positive, finite decimals with at most **9 decimal places** (`1 α = 1e9 rao`).

---

## Safety & Anti-Fat-Finger Guardrails

Every safeguard runs **before** a single transaction is signed:

1. **Blake2b SS58 checksum verification:** Catches single-character address typos (not just length/prefix) and aborts upfront unless `--skip-invalid` is explicitly passed.
2. **Duplicate, self, and hotkey protection:** Aborts if any recipient address appears more than once, matches your sender coldkey, or matches `VALIDATOR_HOTKEY`.
3. **Mandatory `--max-total` in `--live` mode:** You must explicitly pass the total alpha cap on the command line so you can never accidentally run the wrong CSV.
4. **Per-recipient bounds (`--max-per-recipient` / `--min-per-recipient`):** Catches extra-zero or missing-zero fat-fingers (e.g. `10000` instead of `100`).
5. **On-chain preflight check & recipient screening:** Queries `finney` (or `BT_NETWORK`) before starting to confirm:
   - SN8 stake on `VALIDATOR_HOTKEY` is strictly greater than remaining total alpha.
   - Unlocked SN8 alpha covers the remaining total (recipients reject locked alpha by default with `AccountRejectsLockedAlpha`).
   - Free TAO covers the live-probed total transaction fees + safety margin.
   - **Opt-out screening (`set-reject-staking-hotkey-growth`):** Checks `SubtensorModule.AccountFlags` (bit 1) and `StakingHotkeys` for every remaining recipient, automatically excluding opt-out wallets before submission so they don't burn TAO fees or cause `bt.Batch` reverts (disable with `--no-screen`).
6. **SDK `bt.Policy` hard-bound:** Connection is pinned to `bt.Policy(allowed_netuids=[8], max_fee_tao=...)` so it cannot touch any other subnet or exceed the per-extrinsic TAO fee cap.
7. **Distribution summary & typed confirmation gate:** Before `--live` submits anything, the script prints the network, sender, hotkey, recipient counts, total/min/median/max alpha, **Top 5 largest payouts**, and estimated TAO fees, and requires typing:
   ```text
   SEND <total> VANTA TO <count> WALLETS
   ```
   (Pass `--yes` only for automated/unattended runs.)
8. **Double-send & concurrency protection:**
   - Every payout is logged with `flush()` + `os.fsync()`.
   - An `fcntl.flock` `.lock` file prevents two instances from running against the same log simultaneously.
   - `OK` and `ERROR` rows are **never** auto-retried on re-run.
   - In `--batch-size N` mode, a clean on-chain `Utility.batch_all` revert safely falls back 1-by-1 (since zero recipients were paid), whereas an unexpected network/RPC exception logs `ERROR` for the whole chunk **without** falling back so nothing can ever be double-sent.

---

## Production Runbook

### 1. Configure Environment

```bash
export BT_WALLET=my_coldkey              # coldkey wallet name in ~/.bittensor/wallets/
export VALIDATOR_HOTKEY=5FeN...          # validator hotkey holding your SN8 stake
export BT_NETWORK=finney                 # finney (mainnet) or test (testnet)
# If your coldkey is encrypted and you want unattended signing:
# read -s -p "Wallet password: " BT_WALLET_PASSWORD && export BT_WALLET_PASSWORD && echo
```

*(Tip: use `read -s` instead of `export BT_WALLET_PASSWORD=...` so your password stays out of shell history.)*

### 2. Optional Schema Sanity Check

```bash
python vanta_airdrop.py --schema
```

### 3. Dry Run (No Funds Moved)

Always run a dry run on the full CSV first. This validates every row, runs the on-chain preflight check, prints the summary & top-5 payouts, and previews every transaction via `sub.plan()`:

```bash
python vanta_airdrop.py recipients.csv \
  --max-total 1000 \
  --max-per-recipient 50
```

Verify:
- `failed=0` and sensible fees in the plans.
- The **Top payouts** list looks right (no accidental extra zeros).

### 4. Single-Address Canary Test

Put one address you control into `canary.csv` with a small amount (e.g. `0.01`) and run `--live`:

```bash
python vanta_airdrop.py canary.csv --live --max-total 0.02 --max-per-recipient 0.02
```

Confirm the stake arrives on SN8 on an explorer (link is printed and logged), then re-run the same command to confirm it prints `skipped=1`.

### 5. Full Live Run (Hundreds of Wallets)

**Option A — 1-by-1 (default, simplest):**
```bash
python vanta_airdrop.py recipients.csv \
  --live \
  --max-total 1000 \
  --max-per-recipient 50
```

**Option B — Chunked Batching (recommended for 100+ wallets):**
```bash
python vanta_airdrop.py recipients.csv \
  --live \
  --max-total 1000 \
  --max-per-recipient 50 \
  --batch-size 15
```

| Recipients | 1-by-1 (`--batch-size 1`, ~14s/tx) | Batched (`--batch-size 15`, ~14s/batch) |
|---|---|---|
| 100 | ~23 min | ~1.5 min |
| 300 | ~70 min | ~5 min |
| 1,000 | ~4 hrs | ~16 min |

> If a batch reverts atomically on-chain (for example, because 1 of the 15 recipients enabled `set-reject-staking-hotkey-growth`), the script automatically falls back to sending that chunk 1-by-1 so the other 14 still succeed.

### 6. Handling Re-Runs, `FAIL`, and `ERROR` Rows

Every run writes to `<csv_stem>_log.csv` (or `--log PATH`) with columns:
`address,amount,status,timestamp,detail`

| Status | Meaning | On Re-Run |
|---|---|---|
| `OK` | Confirmed on-chain (includes extrinsic ID + explorer URL) | **Skipped** |
| `FAIL` | Rejected on-chain or by `Policy` (no funds moved) | **Retried** |
| `ERROR` | Exception during live submission — **tx may have landed** | **Skipped** — check on an explorer first; only delete the `ERROR` row if confirmed NOT landed |
| `INVALID` | Bad SS58 checksum (only logged with `--skip-invalid`) | Fix in CSV |
| `DRYRUN` | Planned only (`sub.plan()`) | Ignored by live runs |

To retry any `FAIL` rows (e.g. after a transient RPC error or rate limit), simply re-run the exact same command. Keep `<csv_stem>_log.csv` as your permanent payout audit record.

### 7. Post-Run Verification & Audit Report (`--verify`)

After a run finishes (or to inspect `ERROR` rows without needing your private key or password), run read-only reconciliation against on-chain SN8 stake balances:

```bash
# Reconcile recipients.csv + recipients_log.csv against live chain state and export an audit CSV
VALIDATOR_HOTKEY=5FeN... python vanta_airdrop.py recipients.csv --verify --report audit_report.csv

# Offline reconciliation (log vs CSV only, no RPC calls or VALIDATOR_HOTKEY needed)
python vanta_airdrop.py recipients.csv --verify --offline
```

`--verify` exits `0` when 100% of recipients are confirmed `OK`, or `1` if any `ERROR`, `FAIL`, or `PENDING` rows remain. For `ERROR` rows, it flags `ERROR_LIKELY_LANDED` (on-chain SN8 stake covers the payout — **do not retry**) vs `ERROR_NOT_FOUND_ON_CHAIN` (check explorer, likely safe to delete the `ERROR` row and retry).

---

## CLI Options Reference

| Flag | Default | Description |
|---|---|---|
| `csv` | *(required)* | Path to recipients CSV |
| `--live` | off | Sign and submit real transactions (default is dry-run) |
| `--verify` | off | Read-only post-run reconciliation of CSV + log against on-chain SN8 stake |
| `--report PATH` | none | Export `--verify` audit report CSV (`address,expected_alpha,log_status,on_chain_sn8_alpha,verdict,timestamp,detail`) |
| `--offline` | off | Skip on-chain RPC stake queries during `--verify` |
| `--yes` | off | Skip interactive typed confirmation in `--live` mode |
| `--max-total N` | none | Abort if CSV total exceeds `N` alpha (**required with `--live`**) |
| `--max-per-recipient M` | none | Abort if any single recipient exceeds `M` alpha |
| `--min-per-recipient M` | none | Abort if any single recipient is below `M` alpha |
| `--batch-size N` | `1` | Recipients per atomic `bt.Batch` extrinsic (`1`–`50`) |
| `--delay S` | `2.0` | Seconds to sleep between submissions |
| `--max-fee-tao T` | `0.05` | Per-extrinsic `bt.Policy` fee cap in TAO |
| `--log PATH` | `<csv>_log.csv` | Custom path for the resumable log CSV |
| `--skip-invalid` | off | Log & skip invalid SS58 rows instead of aborting upfront |
| `--skip-preflight` | off | Skip on-chain stake/lock/TAO preflight check and recipient screening |
| `--no-screen` | off | Skip on-chain recipient screening for `set-reject-staking-hotkey-growth` |
| `--schema` | off | Print the live `transfer_stake` intent schema and exit |

---

## Running Tests

The test suite uses Python's standard `unittest` (no extra dependencies required):

```bash
python3 -m unittest discover -s tests -v
```

---

## Bash Alternative (`vanta_airdrop.sh`)

For simple 1-by-1 sends using `btcli tx transfer-stake`:

```bash
# Dry run
VALIDATOR_HOTKEY=5FeN... BT_WALLET=my_coldkey ./vanta_airdrop.sh recipients.csv

# Live run with total cap
LIVE=1 MAX_TOTAL=1000 VALIDATOR_HOTKEY=5FeN... BT_WALLET=my_coldkey ./vanta_airdrop.sh recipients.csv
```

For production airdrops of hundreds of wallets, **`vanta_airdrop.py` is strongly recommended** over the Bash script because it provides Blake2b SS58 checksums, on-chain preflight checks, typed confirmation, `bt.Policy` guardrails, and chunked batching.

---

## Disclaimer

This tool moves real funds on Bittensor. Always dry-run first, test with a single canary wallet you control, verify the Top-5 payouts summary, and use at your own risk.
