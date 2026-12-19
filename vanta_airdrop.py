#!/usr/bin/env python3
"""
Automated SN8 ($VANTA) alpha airdrop using the Bittensor SDK.
One transfer-stake transaction per recipient. Resumable via a CSV log.

Usage:
  python vanta_airdrop.py --schema                      # print transfer_stake field names, then exit
  python vanta_airdrop.py recipients.csv                # dry run: sub.plan() only, nothing sent
  python vanta_airdrop.py recipients.csv --live         # sign and submit

recipients.csv: one "ss58_coldkey,amount_alpha" per line, no header.

Env:
  BT_WALLET            coldkey wallet name (required)
  VALIDATOR_HOTKEY     ss58 of the hotkey your SN8 stake sits on (required)
  BT_WALLET_PASSWORD   for encrypted coldkeys (unattended use)
  BT_NETWORK           default finney

BEFORE --live: run --schema and make sure FIELD names below match.
"""
import argparse, csv, json, os, re, sys, time
from datetime import datetime, timezone

import bittensor as bt

NETUID = 8
TOOL = "transfer_stake"
LOG = "airdrop_log.csv"

# Guessed intent field names -- CHECK with --schema and edit if different.
FIELD = {
    "dest":        "destination_coldkey_ss58",
    "hotkey":      "hotkey_ss58",
    "origin":      "origin_netuid",
    "destination": "destination_netuid",
    "amount":      "amount_alpha",
}

SS58 = re.compile(r"^5[1-9A-HJ-NP-Za-km-z]{47}$")


def print_schema():
    for t in bt.intents.list_tools():
        s = json.dumps(t, default=str)
        if "transfer_stake" in s or "TransferStake" in s:
            print(json.dumps(t, indent=2, default=str))
            return
    sys.exit("transfer_stake not found in bt.intents.list_tools()")


def already_sent():
    done = set()
    if os.path.exists(LOG):
        with open(LOG) as f:
            for row in csv.reader(f):
                # OK = sent. ERROR = outcome unknown (may have landed): never auto-retry.
                if len(row) >= 3 and row[2] in ("OK", "ERROR"):
                    done.add(row[0])
    return done


def log(addr, amount, status, detail=""):
    with open(LOG, "a", newline="") as f:
        csv.writer(f).writerow(
            [addr, amount, status, datetime.now(timezone.utc).isoformat(), detail])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv", nargs="?")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--schema", action="store_true")
    ap.add_argument("--delay", type=float, default=6.0)
    ap.add_argument("--max-total", type=float, default=None,
                    help="abort if the list sums to more alpha than this")
    a = ap.parse_args()

    if a.schema:
        print_schema(); return
    if not a.csv:
        ap.error("recipients.csv required")

    wallet_name = os.environ["BT_WALLET"]
    hotkey = os.environ["VALIDATOR_HOTKEY"]

    rows = []
    with open(a.csv) as f:
        for r in csv.reader(f):
            if not r or r[0].strip().startswith("#"):
                continue
            rows.append((r[0].strip(), r[1].strip()))

    from decimal import Decimal
    total = sum(Decimal(x) for _, x in rows)
    seen, dups = set(), set()
    for addr, _ in rows:
        (dups if addr in seen else seen).add(addr)
    if dups:
        sys.exit(f"Duplicate addresses in CSV (merge them first): {sorted(dups)}")
    print(f"{len(rows)} recipients, {total} alpha total, mode={'LIVE' if a.live else 'DRY-RUN'}")
    if a.max_total is not None and total > Decimal(str(a.max_total)):
        sys.exit(f"Total {total} exceeds --max-total {a.max_total}; aborting.")

    # Guardrail: this connection can only touch SN8.
    sub = bt.Subtensor(os.environ.get("BT_NETWORK", "finney"),
                       policy=bt.Policy(allowed_netuids=[NETUID]))

    done = already_sent()
    ok = fail = skip = 0
    for addr, amount in rows:
        if not SS58.match(addr):
            print(f"SKIP invalid ss58: {addr}"); log(addr, amount, "INVALID"); skip += 1; continue
        if addr in done:
            print(f"SKIP already sent: {addr}"); skip += 1; continue

        params = {
            FIELD["dest"]: addr,
            FIELD["hotkey"]: hotkey,
            FIELD["origin"]: NETUID,
            FIELD["destination"]: NETUID,
            FIELD["amount"]: amount,
        }

        try:
            if not a.live:
                # Documented: sub.plan(intent, wallet). Class name bt.TransferStake is a guess
                # (docs pattern: add-stake -> bt.AddStake). Confirm with --schema.
                plan = sub.plan(bt.TransferStake(**params), wallet_name)
                print(f"PLAN {addr} {amount}: {plan}")
                log(addr, amount, "DRYRUN", str(plan)[:500]); ok += 1
            else:
                res = sub.execute_tool(TOOL, params, wallet_name)
                if res.success:
                    print(f"OK   {addr} {amount}  {res.explorer_url}")
                    log(addr, amount, "OK", res.explorer_url); ok += 1
                else:
                    code = res.error.code
                    print(f"FAIL {addr} {amount}  {code}: {res.error.remediation}")
                    log(addr, amount, "FAIL", f"{code}: {res.error.remediation}"); fail += 1
                    if code == bt.ErrorCode.INSUFFICIENT_BALANCE:
                        print("Out of balance; stopping."); break
                    if code == bt.ErrorCode.RATE_LIMITED:
                        time.sleep(a.delay * 5)
        except Exception as e:
            # In live mode the tx may have been submitted before the exception
            # (e.g. connection drop). Logged as ERROR and NOT retried on re-run;
            # check the address on an explorer, then delete its ERROR row to retry.
            print(f"ERR  {addr} {amount}  {e}  -> CHECK MANUALLY before retrying")
            log(addr, amount, "ERROR", str(e)[:500]); fail += 1

        time.sleep(a.delay)

    print(f"\nDone. ok={ok} failed={fail} skipped={skip}. Log: {LOG} (re-run to retry failures)")


if __name__ == "__main__":
    main()
