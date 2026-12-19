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

## Pre-production checklist

**These scripts have not been run against a live chain.** Parts of them are guesses based on the SDK docs. Tick every item before a real run.

### Unverified in the code (must check)
- [ ] `python vanta_airdrop.py --schema` prints the `transfer_stake` schema (i.e. `bt.intents.list_tools()` returns something the search can read)
- [ ] The `FIELD` names in `vanta_airdrop.py` match that schema exactly (`destination_coldkey_ss58`, `hotkey_ss58`, `origin_netuid`, `destination_netuid`, `amount_alpha` are guesses)
- [ ] `bt.TransferStake` is the real SDK class name (used for dry-run `sub.plan()`)
- [ ] `amount_alpha` as a string (e.g. `"12.5"`) is accepted and interpreted as alpha, not rao
- [ ] `bt.Subtensor(network, policy=...)` accepts the network as the first positional argument
- [ ] Bash only: `btcli tx transfer_stake --help` flag names match the `CMD` array (`--origin-netuid`, `--destination-netuid`, `--amount` are guesses)

### Wallet and funds
- [ ] `VALIDATOR_HOTKEY` is the hotkey your SN8 stake is actually on (`btcli query` your stake)
- [ ] SN8 stake on that hotkey ≥ CSV total (plus margin)
- [ ] The stake is **unlocked** (recipients can reject locked alpha)
- [ ] Coldkey has free TAO for fees: roughly per-tx fee (from the dry-run plan) × number of recipients
- [ ] `BT_WALLET_PASSWORD` works unattended, and the run doesn't hang on a password prompt

### Test before the full list
- [ ] Dry run completes for the whole CSV, with no `ERROR` rows and sensible fees in the plans
- [ ] Live run to **one address you control** succeeds, and the stake appears on SN8 under that coldkey on an explorer
- [ ] Re-running the same one-line CSV **skips** it (the resume logic works)
- [ ] Ideally: a full run on testnet (`BT_NETWORK=test`) with a small list

### Your list
- [ ] Every address is ss58 (`5…`). No `0x`/EVM addresses
- [ ] No duplicates (the script aborts if there are any)
- [ ] Amounts are in alpha units, not TAO or rao
- [ ] `--max-total` is set to the exact total you intend to send

### During and after the run
- [ ] Keep the machine awake and online, and don't run two copies at once (no locking between runs)
- [ ] Review every `FAIL` and `ERROR` row afterwards
- [ ] For `ERROR` rows: check on an explorer whether it landed **before** deleting the row to retry
- [ ] Keep `airdrop_log.csv` as your record of payouts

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
