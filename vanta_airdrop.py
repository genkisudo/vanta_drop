#!/usr/bin/env python3
"""
Automated SN8 ($VANTA) alpha airdrop using the Bittensor v11 SDK.
One transfer-stake transaction per recipient. Resumable via a CSV log.

Usage:
  python vanta_airdrop.py --schema                      # print transfer_stake schema, then exit
  python vanta_airdrop.py recipients.csv                # dry run: sub.plan() only, nothing sent
  python vanta_airdrop.py recipients.csv --live         # sign and submit

recipients.csv: one "ss58_coldkey,amount_alpha" per line, no header.

Env:
  BT_WALLET            coldkey wallet name (required)
  VALIDATOR_HOTKEY     ss58 of the hotkey your SN8 stake sits on (required)
  BT_WALLET_PASSWORD   for encrypted coldkeys (unattended use)
  BT_NETWORK           default finney
"""
import argparse
import csv
import fcntl
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import bittensor as bt

NETUID = 8
SS58_PREFIX = b"SS58PRE"
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
BASE58_MAP = {ch: i for i, ch in enumerate(BASE58_ALPHABET)}


def is_valid_ss58(addr: str, expected_prefix: int = 42) -> bool:
    """Validate a Substrate/Bittensor SS58 address including its 2-byte Blake2b checksum."""
    if not addr or not isinstance(addr, str):
        return False
    num = 0
    for ch in addr:
        val = BASE58_MAP.get(ch)
        if val is None:
            return False
        num = num * 58 + val
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    leading_zeros = len(addr) - len(addr.lstrip("1"))
    data = b"\x00" * leading_zeros + raw
    # Standard 1-byte prefix (0..63, Bittensor = 42) + 32-byte AccountId + 2-byte checksum = 35 bytes
    if len(data) != 35 or data[0] != expected_prefix:
        return False
    checksum = hashlib.blake2b(SS58_PREFIX + data[:-2], digest_size=64).digest()[:2]
    return data[-2:] == checksum


def print_schema():
    for t in bt.intents.list_tools():
        s = json.dumps(t, default=str)
        if "transfer_stake" in s or "TransferStake" in s:
            print(json.dumps(t, indent=2, default=str))
            return
    sys.exit("transfer_stake not found in bt.intents.list_tools()")


def load_recipients(csv_path: str):
    """Parse recipients.csv, validating row shape, positive finite amounts, and uniqueness."""
    rows = []
    with open(csv_path, newline="") as f:
        for lineno, r in enumerate(csv.reader(f), start=1):
            if not r or not any(cell.strip() for cell in r):
                continue
            first = r[0].strip()
            if first.startswith("#"):
                continue
            if len(r) < 2:
                sys.exit(f"{csv_path}:{lineno}: expected 'address,amount', got {r!r}")
            addr, raw_amt = first, r[1].strip()
            try:
                amt = Decimal(raw_amt)
            except InvalidOperation:
                sys.exit(
                    f"{csv_path}:{lineno}: invalid amount {raw_amt!r} "
                    "(remove header row if present)"
                )
            if not amt.is_finite() or amt <= 0:
                sys.exit(f"{csv_path}:{lineno}: amount must be > 0, got {raw_amt!r}")
            rows.append((addr, raw_amt, amt))

    seen, dups = set(), set()
    for addr, _, _ in rows:
        (dups if addr in seen else seen).add(addr)
    if dups:
        sys.exit(f"Duplicate addresses in CSV (merge them first): {sorted(dups)}")
    return rows


def already_sent(log_path: str):
    done = set()
    if os.path.exists(log_path):
        with open(log_path, newline="") as f:
            for row in csv.reader(f):
                # OK = sent. ERROR = outcome unknown (may have landed): never auto-retry.
                if len(row) >= 3 and row[2] in ("OK", "ERROR"):
                    done.add(row[0])
    return done


def log_row(log_path: str, addr: str, amount: str, status: str, detail: str = ""):
    with open(log_path, "a", newline="") as f:
        csv.writer(f).writerow(
            [addr, amount, status, datetime.now(timezone.utc).isoformat(), detail]
        )


def acquire_lock(log_path: str):
    """Prevent concurrent runs against the same log file."""
    lock_path = f"{log_path}.lock"
    lock_file = open(lock_path, "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        sys.exit(f"Another airdrop instance is already running (lock held: {lock_path}).")
    lock_file.write(f"{os.getpid()}\n")
    lock_file.flush()
    return lock_file


def preflight_check(sub, wallet, hotkey: str, remaining_total: Decimal, remaining_count: int):
    """Verify SN8 stake, unlocked alpha, and free TAO before submitting transactions."""
    if remaining_count == 0:
        return
    try:
        stake = sub.staking.get(wallet, hotkey, NETUID)
        stake_alpha = Decimal(str(stake.alpha))
        free_tao = Decimal(str(sub.balances.get(wallet).tao))
    except Exception as e:
        print(f"WARN preflight read skipped ({e}); verify balances manually before --live.")
        return

    locked_alpha = Decimal("0")
    try:
        lock = sub.locks.coldkey_lock(coldkey_ss58=wallet, netuid=NETUID)
        if lock is not None:
            locked_alpha = Decimal(str(getattr(lock, "alpha", lock)))
    except Exception:
        pass

    unlocked_alpha = max(Decimal("0"), stake_alpha - locked_alpha)
    print(
        f"Preflight: SN8 stake={stake_alpha} alpha (locked={locked_alpha}, "
        f"unlocked={unlocked_alpha}), free TAO={free_tao}, "
        f"remaining={remaining_total} alpha across {remaining_count} recipients"
    )
    # v431+: transfer_stake is strict and no longer shrinks oversize amounts after alpha-paid fees;
    # require strictly greater than remaining_total to leave dust/fee headroom.
    if stake_alpha <= remaining_total:
        sys.exit(
            f"Insufficient SN8 stake on {hotkey}: have {stake_alpha} alpha, "
            f"need > {remaining_total} alpha (leave dust/fee margin)."
        )
    if unlocked_alpha < remaining_total:
        sys.exit(
            f"Insufficient unlocked SN8 alpha: unlocked={unlocked_alpha}, "
            f"need {remaining_total} (recipients reject locked alpha by default)."
        )
    if free_tao <= 0:
        sys.exit("Coldkey has 0 free TAO for transaction fees.")


def main():
    ap = argparse.ArgumentParser(description="Automated SN8 ($VANTA) alpha airdrop.")
    ap.add_argument("csv", nargs="?", help="Path to recipients.csv")
    ap.add_argument("--live", action="store_true", help="Actually sign and submit transactions")
    ap.add_argument("--schema", action="store_true", help="Print transfer_stake schema and exit")
    ap.add_argument("--delay", type=float, default=2.0,
                    help="Seconds to sleep between transactions (default: 2.0)")
    ap.add_argument("--max-total", type=str, default=None,
                    help="Abort if the CSV sums to more alpha than this")
    ap.add_argument("--max-fee-tao", type=float, default=0.05,
                    help="Per-tx Policy fee ceiling in TAO (default: 0.05)")
    ap.add_argument("--log", default=None,
                    help="Path to log CSV (default: <csv_stem>_log.csv)")
    ap.add_argument("--skip-preflight", action="store_true",
                    help="Skip on-chain stake/lock/TAO preflight check")
    a = ap.parse_args()

    if a.schema:
        print_schema()
        return
    if not a.csv:
        ap.error("recipients.csv required")

    wallet_name = os.environ.get("BT_WALLET")
    hotkey = os.environ.get("VALIDATOR_HOTKEY")
    if not wallet_name:
        sys.exit("BT_WALLET environment variable is required.")
    if not hotkey or not is_valid_ss58(hotkey):
        sys.exit(f"VALIDATOR_HOTKEY must be a valid Bittensor SS58 address, got: {hotkey!r}")

    rows = load_recipients(a.csv)
    total = sum((amt for _, _, amt in rows), Decimal("0"))
    print(f"{len(rows)} recipients, {total} alpha total, mode={'LIVE' if a.live else 'DRY-RUN'}")

    if a.max_total is not None:
        try:
            max_total = Decimal(a.max_total)
        except InvalidOperation:
            sys.exit(f"Invalid --max-total value: {a.max_total!r}")
        if total > max_total:
            sys.exit(f"Total {total} exceeds --max-total {max_total}; aborting.")

    log_path = a.log or f"{Path(a.csv).with_suffix('')}_log.csv"
    lock_file = acquire_lock(log_path)

    done = already_sent(log_path)
    remaining_rows = [(addr, raw, amt) for addr, raw, amt in rows if addr not in done and is_valid_ss58(addr)]
    remaining_total = sum((amt for _, _, amt in remaining_rows), Decimal("0"))

    # Guardrail: this connection can only touch SN8 and caps per-tx TAO fee.
    network = os.environ.get("BT_NETWORK", "finney")
    policy = bt.Policy(allowed_netuids=[NETUID], max_fee_tao=a.max_fee_tao)
    sub = bt.Subtensor(network, policy=policy)
    wallet = bt.Wallet(wallet_name)

    if not a.skip_preflight:
        preflight_check(sub, wallet, hotkey, remaining_total, len(remaining_rows))

    ok = fail = skip = 0
    try:
        for addr, raw_amt, _ in rows:
            if not is_valid_ss58(addr):
                print(f"SKIP invalid ss58: {addr}")
                log_row(log_path, addr, raw_amt, "INVALID")
                skip += 1
                continue
            if addr in done:
                print(f"SKIP already sent: {addr}")
                skip += 1
                continue

            intent = bt.TransferStake(
                dest_coldkey_ss58=addr,
                hotkey_ss58=hotkey,
                origin_netuid=NETUID,
                dest_netuid=NETUID,
                amount_alpha=raw_amt,
            )

            try:
                if not a.live:
                    plan = sub.plan(intent, wallet)
                    policy_ok = getattr(plan, "policy_ok", getattr(plan, "allowed", True))
                    if policy_ok is False:
                        print(f"PLAN REJECTED {addr} {raw_amt}: {plan}")
                        log_row(log_path, addr, raw_amt, "FAIL", f"policy: {str(plan)[:450]}")
                        fail += 1
                    else:
                        print(f"PLAN {addr} {raw_amt}: {plan}")
                        log_row(log_path, addr, raw_amt, "DRYRUN", str(plan)[:500])
                        ok += 1
                else:
                    res = sub.execute(intent, wallet)
                    if res.success:
                        detail = " ".join(
                            str(x)
                            for x in (
                                getattr(res, "extrinsic_id", None),
                                getattr(res, "explorer_url", None),
                            )
                            if x
                        )
                        print(f"OK   {addr} {raw_amt}  {detail}")
                        log_row(log_path, addr, raw_amt, "OK", detail)
                        done.add(addr)
                        ok += 1
                    else:
                        err = getattr(res, "error", None)
                        code = getattr(err, "code", None)
                        remediation = getattr(err, "remediation", str(err))
                        print(f"FAIL {addr} {raw_amt}  {code}: {remediation}")
                        log_row(log_path, addr, raw_amt, "FAIL", f"{code}: {remediation}")
                        fail += 1
                        if code == bt.ErrorCode.INSUFFICIENT_BALANCE:
                            print("Out of balance; stopping.")
                            break
                        if code == bt.ErrorCode.RATE_LIMITED:
                            time.sleep(a.delay * 5)
            except Exception as e:
                # In live mode the tx may have been submitted before the exception
                # (e.g. connection drop). Logged as ERROR and NOT retried on re-run;
                # check the address on an explorer, then delete its ERROR row to retry.
                status = "ERROR" if a.live else "FAIL"
                note = "  -> CHECK MANUALLY before retrying" if a.live else ""
                print(f"ERR  {addr} {raw_amt}  {e}{note}")
                log_row(log_path, addr, raw_amt, status, str(e)[:500])
                if a.live:
                    done.add(addr)
                fail += 1

            time.sleep(a.delay)
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
    finally:
        lock_file.close()

    print(
        f"\nDone. ok={ok} failed={fail} skipped={skip}. "
        f"Log: {log_path} (re-run to retry FAIL rows)"
    )


if __name__ == "__main__":
    main()
