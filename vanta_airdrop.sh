#!/usr/bin/env bash
# Automated SN8 ($VANTA) alpha distribution via Bittensor v11 btcli stake transfers.
# One transaction per recipient. Resumable: recipients already logged as OK or ERROR are skipped.
#
# Usage:
#   ./vanta_airdrop.sh recipients.csv                        # dry run (default, sends nothing)
#   LIVE=1 ./vanta_airdrop.sh recipients.csv                 # actually send
#   LIVE=1 MAX_TOTAL=1000 ./vanta_airdrop.sh recipients.csv  # enforce total alpha cap
#
# recipients.csv format (no header), one per line:
#   5Fxxxx...ss58_coldkey,12.5
#
# BEFORE USING: confirm the destination flag name with:
#   btcli tx transfer-stake --help
# (check whether the flag is --dest or --dest-coldkey and edit CMD below if needed).

set -euo pipefail

CSV="${1:?usage: $0 recipients.csv}"
[[ -f "$CSV" ]] || { echo "CSV file not found: $CSV" >&2; exit 1; }

NETUID=8
VALIDATOR_HOTKEY="${VALIDATOR_HOTKEY:?set VALIDATOR_HOTKEY to the hotkey holding your SN8 stake}"
WALLET="${BT_WALLET:?set BT_WALLET to your coldkey wallet name}"
NETWORK="${BT_NETWORK:-finney}"
DELAY="${DELAY:-2}"          # seconds between sends (btcli waits for inclusion; adjust for rate limits)
LOG="${LOG:-${CSV%.*}_log.csv}"
LIVE="${LIVE:-0}"
MAX_TOTAL="${MAX_TOTAL:-}"

ss58_ok() { [[ "$1" =~ ^5[1-9A-HJ-NP-Za-km-z]{46,47}$ ]]; }

if ! ss58_ok "$VALIDATOR_HOTKEY"; then
  echo "Invalid VALIDATOR_HOTKEY SS58 address: $VALIDATOR_HOTKEY" >&2
  exit 1
fi

# Prevent concurrent runs against the same log file (when flock is available).
if command -v flock >/dev/null 2>&1; then
  exec 9>"${LOG}.lock"
  if ! flock -n 9; then
    echo "Another airdrop instance is already running (lock held: ${LOG}.lock)." >&2
    exit 1
  fi
fi

touch "$LOG"

# Pre-validate CSV: row shape, positive numeric amounts, no duplicates, optional MAX_TOTAL cap.
csv_summary="$(awk -F, -v max_total="$MAX_TOTAL" '
  BEGIN {
    if (max_total != "" && (max_total !~ /^[0-9]+(\.[0-9]+)?$/ || (max_total + 0) <= 0)) {
      printf("ERROR: invalid MAX_TOTAL \"%s\"\n", max_total) > "/dev/stderr"
      exit 1
    }
  }
  {
    gsub(/\r/, "")
    addr = $1; gsub(/^[[:space:]]+|[[:space:]]+$/, "", addr)
    if (addr == "" || substr(addr, 1, 1) == "#") next
    if (NF < 2) { printf("ERROR: line %d missing amount\n", NR) > "/dev/stderr"; exit 1 }
    amt = $2; gsub(/^[[:space:]]+|[[:space:]]+$/, "", amt)
    if (amt !~ /^[0-9]+(\.[0-9]+)?$/ || (amt + 0) <= 0) {
      printf("ERROR: line %d invalid amount \"%s\" (remove header row if present)\n", NR, amt) > "/dev/stderr"
      exit 1
    }
    if (addr in seen) {
      printf("ERROR: duplicate address in CSV (merge first): %s\n", addr) > "/dev/stderr"
      exit 1
    }
    seen[addr] = 1
    count++
    total += amt
  }
  END {
    if (max_total != "" && total > (max_total + 0)) {
      printf("ERROR: total %.9f exceeds MAX_TOTAL %s\n", total, max_total) > "/dev/stderr"
      exit 1
    }
    printf("%d %.9f\n", count, total)
  }
' "$CSV")"

echo "CSV validated: $csv_summary (recipients, total alpha), mode=$([[ "$LIVE" == "1" ]] && echo LIVE || echo DRY-RUN)"

already_recorded() {
  awk -F, -v a="$1" '$1 == a && ($3 == "OK" || $3 == "ERROR") { found=1; exit } END { exit !found }' "$LOG"
}

total=0; sent=0; skipped=0; failed=0
while IFS=, read -r addr amount _extra || [[ -n "${addr:-}" ]]; do
  addr="$(printf '%s' "${addr:-}" | tr -d '[:space:]')"
  amount="$(printf '%s' "${amount:-}" | tr -d '[:space:]')"
  [[ -z "$addr" || "$addr" == \#* ]] && continue
  total=$((total+1))

  if ! ss58_ok "$addr"; then
    echo "SKIP invalid ss58: $addr"
    echo "$addr,$amount,INVALID,$(date -u +%FT%TZ)," >> "$LOG"
    skipped=$((skipped+1)); continue
  fi

  if already_recorded "$addr"; then
    echo "SKIP already sent/pending-check: $addr"
    skipped=$((skipped+1)); continue
  fi

  CMD=(btcli tx transfer-stake
       --network "$NETWORK"
       -w "$WALLET"
       --dest "$addr"
       --hotkey "$VALIDATOR_HOTKEY"
       --origin-netuid "$NETUID"
       --dest-netuid "$NETUID"
       --amount-alpha "$amount"
       --yes --json)
  [[ "$LIVE" != "1" ]] && CMD+=(--dry-run)

  echo "-> $addr  $amount alpha  $([[ "$LIVE" == "1" ]] && echo LIVE || echo DRY-RUN)"
  if out="$("${CMD[@]}" 2>&1)"; then
    status=$([[ "$LIVE" == "1" ]] && echo OK || echo DRYRUN)
    sent=$((sent+1))
  else
    # In live mode, a non-zero exit could be a network drop after submission;
    # log ERROR so re-runs do not blindly double-send.
    status=$([[ "$LIVE" == "1" ]] && echo ERROR || echo FAIL)
    failed=$((failed+1))
    echo "   $status: $out"
    [[ "$LIVE" == "1" ]] && echo "   -> CHECK MANUALLY on explorer before deleting ERROR row to retry"
  fi
  # flatten output to one line for the log
  clean_out="$(printf '%s' "$out" | tr '\r\n"' "  '")"
  echo "$addr,$amount,$status,$(date -u +%FT%TZ),\"$clean_out\"" >> "$LOG"

  if [[ "$status" == "ERROR" && "$out" =~ [Ii][Nn][Ss][Uu][Ff][Ff][Ii][Cc][Ii][Ee][Nn][Tt]_[Bb][Aa][Ll][Aa][Nn][Cc][Ee] ]]; then
    echo "Out of balance; stopping."
    break
  fi

  sleep "$DELAY"
done < "$CSV"

echo
echo "Done. total=$total processed=$sent skipped=$skipped failed=$failed"
echo "Log: $LOG  (OK and ERROR rows are skipped on re-run)"
