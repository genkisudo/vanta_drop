# vanta_drop

Automated airdrop of **$VANTA (Bittensor Subnet 8 alpha)** to a list of addresses.
One `transfer_stake` transaction per recipient, run without anyone at the keyboard, and safe to re-run.

> $VANTA is SN8's alpha, so it exists as **stake** on a validator hotkey. An airdrop here means
> transferring stake ownership to the recipients' coldkeys. Each recipient receives SN8 alpha
> staked to the same validator hotkey.

## Files

| File | What it is |
|---|---|
| `vanta_airdrop.py` | **Recommended.** Uses the Bittensor Python SDK: typed results, stable error codes, and an SN8-only policy guardrail. |
| `vanta_airdrop.sh` | Simpler `btcli` loop. Same idea, but less robust error handling. |

## Requirements

- Python 3.10–3.14 with `bittensor` v11 (`pip install bittensor` — includes both the SDK and `btcli`)
- A coldkey wallet holding **unlocked** SN8 stake on a validator hotkey (with small dust/fee headroom above the CSV total)
- Some free TAO in the coldkey for transaction fees

## recipients.csv

One recipient per line, no header. Blank lines and lines starting with `#` are ignored.

```
5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty,12.5
5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy,3
```

- Addresses must be valid Bittensor SS58 coldkeys (prefix `42`, starting with `5…`, valid Blake2b checksum). Invalid addresses are skipped and logged.
- Duplicate addresses or non-positive/malformed amounts abort the run before any transaction is sent.

## Pre-production checklist

**Always test on testnet or with a single address you control before a real run.**

### Verify against your installed SDK/CLI
- [ ] `python vanta_airdrop.py --schema` prints the `transfer_stake` schema and confirms `dest_coldkey_ss58`, `hotkey_ss58`, `origin_netuid`, `dest_netuid`, `amount_alpha`
- [ ] Bash only: `btcli tx transfer-stake --help` confirms `--dest` vs `--dest-coldkey` in the `CMD` array

### Wallet and funds
- [ ] `VALIDATOR_HOTKEY` is the hotkey your SN8 stake is actually on
- [ ] SN8 stake on that hotkey is strictly greater than CSV total (v431+ `transfer_stake` is strict and does not shrink oversize amounts after alpha-paid fees — leave dust/margin)
- [ ] The stake is **unlocked** (recipients reject locked alpha by default with `AccountRejectsLockedAlpha`)
- [ ] Coldkey has free TAO for fees: roughly per-tx fee (from the dry-run plan) × number of recipients
- [ ] `BT_WALLET_PASSWORD` works unattended, and the run doesn't hang on a password prompt

### Test before the full list
- [ ] Dry run completes for the whole CSV, with no `FAIL` rows and sensible fees in the plans
- [ ] Live run to **one address you control** succeeds, and the stake appears on SN8 under that coldkey on an explorer
- [ ] Re-running the same one-line CSV **skips** it (the resume logic works)
- [ ] Ideally: a full run on testnet (`BT_NETWORK=test`) with a small list

### Your list
- [ ] Every address is valid SS58 (`5…`). No `0x`/EVM addresses
- [ ] No duplicates (the script aborts if there are any)
- [ ] Amounts are in alpha units, not TAO or rao
- [ ] `--max-total` is set to the exact total you intend to send

### During and after the run
- [ ] Keep the machine awake and online (a `.lock` file prevents two concurrent runs on the same log)
- [ ] Review every `FAIL` and `ERROR` row afterwards
- [ ] For `ERROR` rows: check on an explorer whether it landed **before** deleting the row to retry
- [ ] Keep the log CSV (`<recipients>_log.csv`) as your record of payouts

## Setup

```bash
export BT_WALLET=my_coldkey              # coldkey wallet name
export VALIDATOR_HOTKEY=5H...            # hotkey your SN8 stake is on
export BT_WALLET_PASSWORD=...            # if the coldkey is encrypted
export BT_NETWORK=finney                 # optional, default finney
```

## Step 1: verify the schema (optional sanity check)

```bash
python vanta_airdrop.py --schema
```

## Step 2: dry run

```bash
python vanta_airdrop.py recipients.csv --max-total 1000
```

This runs an on-chain preflight check (SN8 stake, lock floor, free TAO) and calls `sub.plan()` for each recipient without submitting anything.

## Step 3: test with one address

Put a single address you control in a CSV, run it with `--live`, and confirm the stake shows up on SN8.

## Step 4: live run

```bash
python vanta_airdrop.py recipients.csv --live --max-total 1000
```

Options:

| Flag | Default | Purpose |
|---|---|---|
| `--live` | off | Actually sign and submit |
| `--max-total N` | none | Abort if the CSV sums to more than N alpha |
| `--max-fee-tao T` | 0.05 | Per-tx `bt.Policy` fee ceiling in TAO |
| `--delay S` | 2.0 | Seconds between transactions |
| `--log PATH` | `<csv>_log.csv` | Path to the resumable payout log |
| `--skip-preflight` | off | Skip on-chain stake/lock/TAO preflight check |
| `--schema` | | Print the `transfer_stake` schema and exit |

## The log and re-runs

Every result is appended to `<csv_stem>_log.csv` (or `--log PATH`) as `address,amount,status,timestamp,detail`.

| Status | Meaning | On re-run |
|---|---|---|
| `OK` | Sent, with extrinsic ID and explorer link | Skipped |
| `FAIL` | Chain or policy rejected it (error code + remediation) | Retried |
| `ERROR` | Exception in live mode. **The transaction may have landed** | Skipped. Check on an explorer, delete the row to retry |
| `INVALID` | Failed SS58 checksum check | Retried (fix the CSV) |
| `DRYRUN` | Planned only | Ignored |

The run stops automatically on `INSUFFICIENT_BALANCE` and backs off on `RATE_LIMITED`.

## Safety notes

- The connection uses `bt.Policy(allowed_netuids=[8], max_fee_tao=...)`, so it cannot touch other subnets or exceed the per-tx fee ceiling.
- `Policy` caps **TAO** spend/fees, not alpha. Use `--max-total` to cap the alpha sent.
- Recipients who enabled `set-reject-staking-hotkey-growth` (or if you send locked alpha without their opt-in via `set-reject-locked-alpha`) may refuse the transfer. Those show up as `FAIL`.
- `0x` / EVM addresses are not supported. They need a different path (`btcli evm`).
- Keep `BT_WALLET_PASSWORD` out of shell history and committed files.

## Atomic alternative

The chain also has `utility.batch` (`bt.Batch` / `btcli tx batch`), which sends many intents in one all-or-nothing transaction. These scripts deliberately send one transaction per recipient instead, so a single bad address doesn't block everyone else.

## Bash version

```bash
VALIDATOR_HOTKEY=5H... BT_WALLET=my_coldkey ./vanta_airdrop.sh recipients.csv                        # dry run
LIVE=1 MAX_TOTAL=1000 VALIDATOR_HOTKEY=5H... BT_WALLET=my_coldkey ./vanta_airdrop.sh recipients.csv  # live
```

Check `btcli tx transfer-stake --help` first to confirm `--dest` vs `--dest-coldkey` in its `CMD` array.

## Disclaimer

Unaudited scripts that move real funds. Dry-run first, test with one address, and use at your own risk.
