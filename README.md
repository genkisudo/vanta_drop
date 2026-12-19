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

- Python 3 with the `bittensor` SDK (the version with `bt.Subtensor`, intents and `execute_tool`)
- A coldkey wallet holding **unlocked** SN8 stake on a validator hotkey
- Some free TAO in the coldkey for transaction fees

## recipients.csv

One recipient per line, no header. Lines starting with `#` are ignored.

```
5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty,12.5
5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy,3
```

- Addresses must be ss58 Bittensor coldkeys (starting with `5…`). Invalid addresses are skipped and logged.
- Duplicate addresses abort the run. Merge them first.

## Setup

```bash
export BT_WALLET=my_coldkey              # coldkey wallet name
export VALIDATOR_HOTKEY=5H...            # hotkey your SN8 stake is on
export BT_WALLET_PASSWORD=...            # if the coldkey is encrypted
export BT_NETWORK=finney                 # optional, default finney
```

## Step 1: confirm the field names (required)

The intent field names in the script are best guesses. Print the real schema:

```bash
python vanta_airdrop.py --schema
```

Edit the `FIELD` dict at the top of `vanta_airdrop.py` to match. If the SDK class name differs from
`bt.TransferStake`, fix that too (it is only used in dry-run mode).

## Step 2: dry run

```bash
python vanta_airdrop.py recipients.csv --max-total 1000
```

This calls `sub.plan()` for each recipient and sends nothing. It shows fees, effects and warnings.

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
| `--delay S` | 6 | Seconds between transactions |
| `--schema` | | Print the `transfer_stake` schema and exit |

## The log and re-runs

Every result is appended to `airdrop_log.csv` (`address,amount,status,timestamp,detail`).

| Status | Meaning | On re-run |
|---|---|---|
| `OK` | Sent, with an explorer link | Skipped |
| `FAIL` | Chain rejected it (error code + remediation) | Retried |
| `ERROR` | Exception. **The transaction may have landed** | Skipped. Check on an explorer, delete the row to retry |
| `INVALID` | Not an ss58 address | Retried (fix the CSV) |
| `DRYRUN` | Planned only | Ignored |

The run stops automatically on `INSUFFICIENT_BALANCE` and backs off on `RATE_LIMITED`.

## Safety notes

- The connection uses `bt.Policy(allowed_netuids=[8])`, so it cannot touch other subnets.
- `Policy` caps **TAO** spend, not alpha. Use `--max-total` to cap the alpha sent.
- Recipients who enabled `set-reject-staking-hotkey-growth` or `set-reject-locked-alpha` may refuse the
  transfer. Those show up as `FAIL`.
- `0x` / EVM addresses are not supported. They need a different path (`btcli evm`).
- Keep `BT_WALLET_PASSWORD` out of shell history and committed files.

## Atomic alternative

The chain also has `utility.batch` (`btcli tx batch`), which sends many intents in one all-or-nothing
transaction. These scripts deliberately send one transaction per recipient instead, so a single bad
address doesn't block everyone else.

## Bash version

```bash
VALIDATOR_HOTKEY=5H... BT_WALLET=my_coldkey ./vanta_airdrop.sh recipients.csv          # dry run
LIVE=1 VALIDATOR_HOTKEY=5H... BT_WALLET=my_coldkey ./vanta_airdrop.sh recipients.csv   # live
```

Check `btcli tx transfer_stake --help` and fix the flag names in its `CMD` array first.

## Disclaimer

Unaudited scripts that move real funds. Dry-run first, test with one address, and use at your own risk.
