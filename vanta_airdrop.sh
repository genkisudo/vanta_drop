#!/usr/bin/env bash
# Automated SN8 ($VANTA) alpha distribution via btcli stake transfers.
# One transaction per recipient. Resumable: recipients already logged as OK are skipped.
#
# Usage:
#   ./vanta_airdrop.sh recipients.csv            # dry run (default, sends nothing)
#   LIVE=1 ./vanta_airdrop.sh recipients.csv     # actually send
#
# recipients.csv format (no header), one per line:
#   5Fxxxx...ss58_coldkey,12.5
#
# BEFORE USING: confirm the command and flag names with
#   btcli tx transfer_stake --help     (or: btcli stake --help)
# and edit the CMD array below to match.

set -euo pipefail

CSV="${1:?usage: $0 recipients.csv}"
NETUID=8
VALIDATOR_HOTKEY="${VALIDATOR_HOTKEY:?set VALIDATOR_HOTKEY to the hotkey holding your SN8 stake}"
WALLET="${BT_WALLET:?set BT_WALLET to your coldkey wallet name}"
NETWORK="${BT_NETWORK:-finney}"
DELAY="${DELAY:-6}"          # seconds between sends (~1 block = 12s; adjust for rate limits)
LOG="airdrop_log.csv"        # address,amount,status,timestamp,output
LIVE="${LIVE:-0}"

touch "$LOG"

ss58_ok() { [[ "$1" =~ ^5[1-9A-HJ-NP-Za-km-z]{47}$ ]]; }

total=0; sent=0; skipped=0; failed=0
while IFS=, read -r addr amount || [[ -n "$addr" ]]; do
  addr="$(echo "$addr" | tr -d '[:space:]')"
  amount="$(echo "$amount" | tr -d '[:space:]')"
  [[ -z "$addr" || "$addr" == \#* ]] && continue
  total=$((total+1))

  if ! ss58_ok "$addr"; then
    echo "SKIP invalid ss58: $addr"
    echo "$addr,$amount,INVALID,$(date -u +%FT%TZ)," >> "$LOG"
    skipped=$((skipped+1)); continue
  fi

  if grep -q "^$addr,$amount,OK," "$LOG"; then
    echo "SKIP already sent: $addr"
    skipped=$((skipped+1)); continue
  fi

  CMD=(btcli tx transfer_stake
       --network "$NETWORK"
       --wallet "$WALLET"
       --dest "$addr"
       --hotkey "$VALIDATOR_HOTKEY"
       --origin-netuid "$NETUID"
       --destination-netuid "$NETUID"
       --amount "$amount"
       --yes --json)
  [[ "$LIVE" != "1" ]] && CMD+=(--dry-run)

  echo "-> $addr  $amount alpha  $([[ "$LIVE" == "1" ]] && echo LIVE || echo DRY-RUN)"
  if out="$("${CMD[@]}" 2>&1)"; then
    status=$([[ "$LIVE" == "1" ]] && echo OK || echo DRYRUN)
    sent=$((sent+1))
  else
    status=FAIL
    failed=$((failed+1))
    echo "   FAILED: $out"
  fi
  # flatten output to one line for the log
  echo "$addr,$amount,$status,$(date -u +%FT%TZ),\"$(echo "$out" | tr '\n"' " '")\"" >> "$LOG"

  sleep "$DELAY"
done < "$CSV"

echo
echo "Done. total=$total processed=$sent skipped=$skipped failed=$failed"
echo "Log: $LOG  (re-run to retry failures; OK rows are skipped)"
