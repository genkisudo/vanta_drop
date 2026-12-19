#!/usr/bin/env python3
"""
Production SN8 ($VANTA) alpha airdrop tool using the Bittensor v11 SDK.

Features:
- 1-by-1 transfer_stake by default, or chunked bt.Batch (--batch-size N) with safe 1-by-1 fallback
- Flexible CSV loader (optional header, extra ignored columns, UTF-8 BOM, Excel/Sheets CRLF)
- Strict upfront validation: Blake2b SS58 checksums, no duplicates, no self/hotkey transfers,
  positive finite amounts (<= 9 decimals), --max-total, --max-per-recipient, --min-per-recipient
- On-chain preflight: verifies SN8 stake (> total for v431+ dust headroom), unlocked alpha,
  and free TAO vs live-estimated total fees
- Distribution summary (min/median/max/top-5) + typed confirmation gate in --live mode
- Resumable fsync'd CSV log with fcntl.flock concurrency lock and strict double-send protection

Usage:
  python vanta_airdrop.py --schema
  python vanta_airdrop.py recipients.csv
  python vanta_airdrop.py recipients.csv --live --max-total 1000 --max-per-recipient 50
  python vanta_airdrop.py recipients.csv --live --max-total 1000 --batch-size 15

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
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import bittensor as bt

NETUID = 8
MAX_ALPHA_DECIMALS = 9  # 1 alpha = 1e9 rao
TAO_FEE_MARGIN = Decimal("0.0005")  # existential deposit + fee fluctuation cushion
# Bit 1 of SubtensorModule.AccountFlags (pallets/subtensor/src/lib.rs)
ACCOUNT_FLAGS_REJECT_STAKING_HOTKEY_GROWTH = 1 << 1
SS58_PREFIX = b"SS58PRE"
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
BASE58_MAP = {ch: i for i, ch in enumerate(BASE58_ALPHABET)}
LOG_HEADER = ["address", "amount", "status", "timestamp", "detail"]

HEADER_ADDRESS_HINTS = {
    "address", "addr", "coldkey", "coldkey_ss58", "dest", "dest_coldkey",
    "dest_coldkey_ss58", "destination", "wallet", "recipient", "ss58", "account",
}
HEADER_AMOUNT_HINTS = {
    "amount", "amount_alpha", "alpha", "vanta", "tokens", "value", "payout", "qty", "quantity",
}

RecipientRow = Tuple[str, str, Decimal]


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


def _looks_like_header(col0: str, col1: str) -> bool:
    c0 = col0.strip().lower()
    c1 = col1.strip().lower()
    if c0 in HEADER_ADDRESS_HINTS or c1 in HEADER_AMOUNT_HINTS:
        return True
    if not is_valid_ss58(col0.strip()):
        try:
            Decimal(col1.strip())
            return False
        except InvalidOperation:
            return True
    return False


def parse_positive_decimal(raw: str, label: str) -> Decimal:
    try:
        val = Decimal(raw)
    except InvalidOperation:
        sys.exit(f"Invalid {label}: {raw!r}")
    if not val.is_finite() or val <= 0:
        sys.exit(f"{label} must be a finite number > 0, got: {raw!r}")
    exp = val.as_tuple().exponent
    if isinstance(exp, int) and -exp > MAX_ALPHA_DECIMALS:
        sys.exit(
            f"{label} {raw!r} has more than {MAX_ALPHA_DECIMALS} decimal places "
            "(1 alpha = 1e9 rao)."
        )
    return val


def load_recipients(
    csv_path: str,
    *,
    skip_invalid: bool = False,
    max_per_recipient: Optional[Decimal] = None,
    min_per_recipient: Optional[Decimal] = None,
    forbidden_addresses: Optional[Set[str]] = None,
) -> Tuple[List[RecipientRow], List[Tuple[int, str, str]]]:
    """
    Parse recipients CSV with support for UTF-8 BOM, CRLF, optional header row,
    and extra ignored columns.

    Returns (valid_rows, invalid_address_rows).
    Aborts immediately on malformed rows, invalid amounts, duplicates, forbidden addresses,
    or invalid SS58 addresses (unless skip_invalid=True).
    """
    rows: List[RecipientRow] = []
    invalid_rows: List[Tuple[int, str, str]] = []
    seen: Set[str] = set()
    dups: Set[str] = set()
    forbidden = forbidden_addresses or set()
    first_data_row = True

    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        for lineno, r in enumerate(csv.reader(f), start=1):
            if not r or not any(cell.strip() for cell in r):
                continue
            first = r[0].strip()
            if first.startswith("#"):
                continue
            if len(r) < 2:
                sys.exit(f"{csv_path}:{lineno}: expected at least 'address,amount', got {r!r}")

            raw_amt = r[1].strip()
            if first_data_row:
                first_data_row = False
                if _looks_like_header(first, raw_amt):
                    print(f"Skipping header row (line {lineno}): {first},{raw_amt}")
                    continue

            amt = parse_positive_decimal(raw_amt, f"{csv_path}:{lineno} amount")

            if max_per_recipient is not None and amt > max_per_recipient:
                sys.exit(
                    f"{csv_path}:{lineno}: amount {amt} for {first} exceeds "
                    f"--max-per-recipient {max_per_recipient}"
                )
            if min_per_recipient is not None and amt < min_per_recipient:
                sys.exit(
                    f"{csv_path}:{lineno}: amount {amt} for {first} is below "
                    f"--min-per-recipient {min_per_recipient}"
                )

            if not is_valid_ss58(first):
                if skip_invalid:
                    invalid_rows.append((lineno, first, raw_amt))
                    continue
                sys.exit(
                    f"{csv_path}:{lineno}: invalid Bittensor SS58 address {first!r} "
                    "(fix the CSV or pass --skip-invalid)"
                )

            if first in forbidden:
                sys.exit(
                    f"{csv_path}:{lineno}: recipient {first} matches sender coldkey or "
                    "validator hotkey; aborting to prevent accidental self-transfer."
                )

            if first in seen:
                dups.add(first)
            seen.add(first)
            rows.append((first, raw_amt, amt))

    if dups:
        sys.exit(f"Duplicate addresses in CSV (merge them first): {sorted(dups)}")
    if not rows and not invalid_rows:
        sys.exit(f"No recipient rows found in {csv_path}.")
    return rows, invalid_rows


def already_sent(log_path: str) -> Set[str]:
    done: Set[str] = set()
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8", newline="") as f:
            for row in csv.reader(f):
                if not row or row[0] == LOG_HEADER[0]:
                    continue
                # OK = sent. ERROR = outcome unknown (may have landed): never auto-retry.
                if len(row) >= 3 and row[2] in ("OK", "ERROR"):
                    done.add(row[0])
    return done


def log_row(log_path: str, addr: str, amount: str, status: str, detail: str = "") -> None:
    write_header = not os.path.exists(log_path) or os.path.getsize(log_path) == 0
    with open(log_path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(LOG_HEADER)
        w.writerow([addr, amount, status, datetime.now(timezone.utc).isoformat(), detail])
        f.flush()
        os.fsync(f.fileno())


def acquire_lock(log_path: str):
    """Prevent concurrent runs against the same log file."""
    lock_path = f"{log_path}.lock"
    lock_file = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        sys.exit(f"Another airdrop instance is already running (lock held: {lock_path}).")
    lock_file.write(f"{os.getpid()}\n")
    lock_file.flush()
    return lock_file


def chunked(items: Sequence[RecipientRow], size: int) -> Iterable[Sequence[RecipientRow]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def format_decimal(d: Decimal) -> str:
    """Format Decimal cleanly without trailing zeros or scientific notation."""
    norm = d.normalize()
    s = format(norm, "f")
    return s if "." not in s else s.rstrip("0").rstrip(".")


def compute_stats(rows: Sequence[RecipientRow]):
    amounts = sorted(amt for _, _, amt in rows)
    total = sum(amounts, Decimal("0"))
    n = len(amounts)
    median = amounts[n // 2] if n % 2 == 1 else (amounts[n // 2 - 1] + amounts[n // 2]) / 2
    top5 = sorted(rows, key=lambda r: r[2], reverse=True)[:5]
    return {
        "count": n,
        "total": total,
        "min": amounts[0],
        "median": median,
        "max": amounts[-1],
        "top5": top5,
    }


def make_intent(addr: str, raw_amt: str, hotkey: str):
    return bt.TransferStake(
        dest_coldkey_ss58=addr,
        hotkey_ss58=hotkey,
        origin_netuid=NETUID,
        dest_netuid=NETUID,
        amount_alpha=raw_amt,
    )


def plan_violations(plan) -> List[str]:
    violations = getattr(plan, "violations", None)
    if violations:
        return [str(v) for v in violations]
    if getattr(plan, "policy_ok", True) is False or getattr(plan, "allowed", True) is False:
        return [str(plan)]
    return []


def result_detail(res) -> str:
    return " ".join(
        str(x)
        for x in (
            getattr(res, "extrinsic_id", None),
            getattr(res, "explorer_url", None),
        )
        if x
    )


def preflight_check(
    sub,
    wallet,
    hotkey: str,
    remaining_rows: Sequence[RecipientRow],
    batch_size: int,
) -> Optional[Decimal]:
    """
    Verify SN8 stake, unlocked alpha, and free TAO against estimated total fees.
    Returns estimated total TAO fee (or None if fee probe failed).
    """
    if not remaining_rows:
        return Decimal("0")

    remaining_total = sum((amt for _, _, amt in remaining_rows), Decimal("0"))

    try:
        stake = sub.staking.get(wallet, hotkey, NETUID)
        stake_alpha = Decimal(str(stake.alpha))
        free_tao = Decimal(str(sub.balances.get(wallet).tao))
    except Exception as e:
        sys.exit(
            f"Preflight chain read failed ({e}). Fix connectivity or pass --skip-preflight."
        )

    locked_alpha = Decimal("0")
    try:
        lock = sub.locks.coldkey_lock(coldkey_ss58=wallet, netuid=NETUID)
        if lock is not None:
            locked_alpha = Decimal(str(getattr(lock, "alpha", lock)))
    except Exception:
        pass

    unlocked_alpha = max(Decimal("0"), stake_alpha - locked_alpha)

    # Probe live fee with a single sub.plan() call (read-only)
    est_total_fee: Optional[Decimal] = None
    try:
        sample_chunk = remaining_rows[:batch_size]
        sample_intents = [make_intent(a, raw, hotkey) for a, raw, _ in sample_chunk]
        probe_intent = sample_intents[0] if len(sample_intents) == 1 else bt.Batch(intents=sample_intents)
        probe_plan = sub.plan(probe_intent, wallet)
        violations = plan_violations(probe_plan)
        if violations:
            sys.exit(f"Preflight plan rejected by Policy: {violations}")
        fee_obj = getattr(probe_plan, "fee", None)
        if fee_obj is not None and hasattr(fee_obj, "tao"):
            fee_per_tx = Decimal(str(fee_obj.tao))
            num_txs = (len(remaining_rows) + batch_size - 1) // batch_size
            est_total_fee = fee_per_tx * num_txs
    except SystemExit:
        raise
    except Exception as e:
        print(f"WARN fee probe skipped ({e}); continuing preflight.")

    fee_str = f"~{format_decimal(est_total_fee)} TAO" if est_total_fee is not None else "unknown"
    print(
        f"Preflight: SN8 stake={stake_alpha} alpha (locked={locked_alpha}, "
        f"unlocked={unlocked_alpha}), free TAO={free_tao}, est fees={fee_str}"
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
    if est_total_fee is not None and free_tao < est_total_fee + TAO_FEE_MARGIN:
        sys.exit(
            f"Insufficient free TAO for fees: have {free_tao} TAO, "
            f"estimated fees {est_total_fee} TAO + {TAO_FEE_MARGIN} TAO safety margin."
        )
    return est_total_fee


def screen_recipients(
    sub,
    rows: Sequence[RecipientRow],
    hotkey: str,
) -> Tuple[List[RecipientRow], List[RecipientRow]]:
    """
    Screen recipients for on-chain `set-reject-staking-hotkey-growth` opt-out
    (bit 1 of SubtensorModule.AccountFlags).

    A recipient rejects incoming transfers on `hotkey` only when bit 1 is set AND
    they neither own `hotkey` nor already have `hotkey` in their StakingHotkeys.
    Returns (eligible_rows, rejected_rows).
    """
    if not rows:
        return [], []
    subtensor_storage = getattr(getattr(bt, "storage", None), "SubtensorModule", None)
    if subtensor_storage is None or not hasattr(sub, "query"):
        return list(rows), []

    hotkey_owner = None
    try:
        hotkey_owner = sub.query(subtensor_storage.Owner, [hotkey])
    except Exception:
        pass

    eligible: List[RecipientRow] = []
    rejected: List[RecipientRow] = []
    warned = False

    for row in rows:
        addr = row[0]
        if hotkey_owner and addr == hotkey_owner:
            eligible.append(row)
            continue
        try:
            flags = sub.query(subtensor_storage.AccountFlags, [addr])
            flags_int = int(flags) if isinstance(flags, (int, str)) else 0
            if flags_int & ACCOUNT_FLAGS_REJECT_STAKING_HOTKEY_GROWTH:
                hotkeys = sub.query(subtensor_storage.StakingHotkeys, [addr]) or []
                if hotkey not in hotkeys:
                    rejected.append(row)
                    continue
        except Exception as e:
            if not warned:
                print(f"WARN recipient screening read failed ({e}); keeping unscreened recipients.")
                warned = True
        eligible.append(row)

    if rejected:
        print(
            f"Preflight screen: {len(rejected)} recipient(s) have "
            "`set-reject-staking-hotkey-growth` enabled and will be skipped:"
        )
        for addr, raw_amt, _ in rejected:
            print(f"  - {addr}  ({raw_amt} alpha)")
    else:
        print(f"Preflight screen: all {len(eligible)} remaining recipient(s) accept transfers on {hotkey}.")
    return eligible, rejected


def print_summary(
    *,
    network: str,
    wallet_name: str,
    sender_ss58: Optional[str],
    hotkey: str,
    total_rows: int,
    already_done: int,
    invalid_count: int,
    rejected_count: int,
    remaining_rows: Sequence[RecipientRow],
    batch_size: int,
    est_fee: Optional[Decimal],
    live: bool,
    log_path: str,
) -> None:
    print("\n" + "=" * 68)
    print(f"  VANTA (SN8) AIRDROP SUMMARY  [{'LIVE' if live else 'DRY-RUN'}]")
    print("=" * 68)
    print(f"  Network:          {network}")
    print(f"  Sender wallet:    {wallet_name}" + (f" ({sender_ss58})" if sender_ss58 else ""))
    print(f"  Validator hotkey: {hotkey}")
    print(f"  Log file:         {log_path}")
    mode_desc = "1-by-1" if batch_size == 1 else f"batch of {batch_size} (with 1-by-1 fallback)"
    print(f"  Submission mode:  {mode_desc}")
    print(
        f"  Recipients:       {len(remaining_rows)} remaining "
        f"(total={total_rows}, already_sent={already_done}, "
        f"invalid={invalid_count}, opt_out={rejected_count})"
    )
    if remaining_rows:
        stats = compute_stats(remaining_rows)
        print(f"  Remaining total:  {format_decimal(stats['total'])} alpha (SN8 $VANTA)")
        print(
            f"  Per-recipient:    min={format_decimal(stats['min'])}  "
            f"median={format_decimal(stats['median'])}  max={format_decimal(stats['max'])}"
        )
        if est_fee is not None:
            print(f"  Est. TAO fees:    ~{format_decimal(est_fee)} TAO")
        print("  Top payouts:")
        for addr, raw_amt, _ in stats["top5"]:
            print(f"    - {addr}  {raw_amt} alpha")
    print("=" * 68 + "\n")


def confirm_live_run(remaining_rows: Sequence[RecipientRow], auto_yes: bool) -> None:
    if not remaining_rows:
        return
    if auto_yes:
        return
    if not sys.stdin.isatty():
        sys.exit(
            "Refusing to run --live non-interactively without --yes. "
            "Run interactively to confirm or pass --yes."
        )
    remaining_total = sum((amt for _, _, amt in remaining_rows), Decimal("0"))
    expected = f"SEND {format_decimal(remaining_total)} VANTA TO {len(remaining_rows)} WALLETS"
    print("Type the exact phrase below to submit live transactions (or Ctrl-C to cancel):")
    print(f"  {expected}")
    try:
        typed = input("> ").strip()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nAborted.")
    if typed != expected:
        sys.exit(f"Confirmation did not match ({typed!r} != {expected!r}). Aborted.")


def print_schema() -> None:
    for t in bt.intents.list_tools():
        s = json.dumps(t, default=str)
        if "transfer_stake" in s or "TransferStake" in s:
            print(json.dumps(t, indent=2, default=str))
            return
    sys.exit("transfer_stake not found in bt.intents.list_tools()")


def send_single(
    sub,
    wallet,
    hotkey: str,
    row: RecipientRow,
    *,
    live: bool,
    log_path: str,
    done: Set[str],
    delay: float,
) -> Tuple[int, int, bool]:
    """Execute or plan a single recipient. Returns (ok_delta, fail_delta, stop_run)."""
    addr, raw_amt, _ = row
    intent = make_intent(addr, raw_amt, hotkey)
    try:
        if not live:
            plan = sub.plan(intent, wallet)
            violations = plan_violations(plan)
            if violations:
                print(f"PLAN REJECTED {addr} {raw_amt}: {violations}")
                log_row(log_path, addr, raw_amt, "FAIL", f"policy: {violations}"[:500])
                return 0, 1, False
            fee = getattr(plan, "fee", "")
            print(f"PLAN {addr} {raw_amt}  fee={fee}")
            log_row(log_path, addr, raw_amt, "DRYRUN", str(plan)[:500])
            return 1, 0, False

        res = sub.execute(intent, wallet)
        if res.success:
            detail = result_detail(res)
            print(f"OK   {addr} {raw_amt}  {detail}")
            log_row(log_path, addr, raw_amt, "OK", detail)
            done.add(addr)
            return 1, 0, False

        err = getattr(res, "error", None)
        code = getattr(err, "code", None)
        remediation = getattr(err, "remediation", str(err))
        print(f"FAIL {addr} {raw_amt}  {code}: {remediation}")
        log_row(log_path, addr, raw_amt, "FAIL", f"{code}: {remediation}")
        if code == bt.ErrorCode.INSUFFICIENT_BALANCE:
            print("Out of balance; stopping.")
            return 0, 1, True
        if code == bt.ErrorCode.RATE_LIMITED:
            time.sleep(delay * 5)
        return 0, 1, False
    except Exception as e:
        # In live mode the tx may have been submitted before the exception
        # (e.g. connection drop). Logged as ERROR and NOT retried on re-run;
        # check the address on an explorer, then delete its ERROR row to retry.
        status = "ERROR" if live else "FAIL"
        note = "  -> CHECK MANUALLY before retrying" if live else ""
        print(f"ERR  {addr} {raw_amt}  {e}{note}")
        log_row(log_path, addr, raw_amt, status, str(e)[:500])
        if live:
            done.add(addr)
        return 0, 1, False


def send_chunk(
    sub,
    wallet,
    hotkey: str,
    chunk: Sequence[RecipientRow],
    *,
    live: bool,
    log_path: str,
    done: Set[str],
    delay: float,
) -> Tuple[int, int, bool]:
    """Execute or plan a batch of recipients; falls back 1-by-1 only on clean atomic revert."""
    if len(chunk) == 1:
        return send_single(
            sub, wallet, hotkey, chunk[0],
            live=live, log_path=log_path, done=done, delay=delay,
        )

    batch_intent = bt.Batch(intents=[make_intent(a, raw, hotkey) for a, raw, _ in chunk])
    try:
        if not live:
            plan = sub.plan(batch_intent, wallet)
            violations = plan_violations(plan)
            if violations:
                print(f"BATCH PLAN REJECTED ({len(chunk)} recipients): {violations}")
                for addr, raw_amt, _ in chunk:
                    log_row(log_path, addr, raw_amt, "FAIL", f"policy: {violations}"[:500])
                return 0, len(chunk), False
            fee = getattr(plan, "fee", "")
            print(f"PLAN BATCH ({len(chunk)} recipients)  fee={fee}")
            for addr, raw_amt, _ in chunk:
                log_row(log_path, addr, raw_amt, "DRYRUN", f"batch({len(chunk)}) fee={fee}")
            return len(chunk), 0, False

        res = sub.execute(batch_intent, wallet)
        if res.success:
            detail = result_detail(res)
            print(f"OK   BATCH ({len(chunk)} recipients)  {detail}")
            for addr, raw_amt, _ in chunk:
                log_row(log_path, addr, raw_amt, "OK", f"batch({len(chunk)}) {detail}".strip())
                done.add(addr)
            return len(chunk), 0, False

        # Utility.batch_all reverted atomically: zero recipients in this chunk received funds.
        err = getattr(res, "error", None)
        code = getattr(err, "code", None)
        remediation = getattr(err, "remediation", str(err))
        print(f"BATCH REVERTED ({len(chunk)} recipients)  {code}: {remediation}")
        if code == bt.ErrorCode.INSUFFICIENT_BALANCE:
            for addr, raw_amt, _ in chunk:
                log_row(log_path, addr, raw_amt, "FAIL", f"batch_revert {code}: {remediation}")
            print("Out of balance; stopping.")
            return 0, len(chunk), True
        if code == bt.ErrorCode.RATE_LIMITED:
            time.sleep(delay * 5)

        print(f"Falling back to 1-by-1 for this chunk of {len(chunk)} recipients...")
        ok_total = fail_total = 0
        for row in chunk:
            ok_d, fail_d, stop = send_single(
                sub, wallet, hotkey, row,
                live=live, log_path=log_path, done=done, delay=delay,
            )
            ok_total += ok_d
            fail_total += fail_d
            if stop:
                return ok_total, fail_total, True
            time.sleep(delay)
        return ok_total, fail_total, False
    except Exception as e:
        # Unknown outcome: batch may have landed on-chain. Do NOT fall back (would double-send).
        status = "ERROR" if live else "FAIL"
        note = "  -> CHECK MANUALLY before retrying" if live else ""
        print(f"ERR  BATCH ({len(chunk)} recipients)  {e}{note}")
        for addr, raw_amt, _ in chunk:
            log_row(log_path, addr, raw_amt, status, f"batch_err: {str(e)[:480]}")
            if live:
                done.add(addr)
        return 0, len(chunk), False


AUDIT_HEADER = [
    "address",
    "expected_alpha",
    "log_status",
    "on_chain_sn8_alpha",
    "verdict",
    "timestamp",
    "detail",
]
# Allow up to 10 rao (1e-8 alpha) rounding tolerance for Bittensor pool-share accounting
SHARE_ROUNDING_TOLERANCE = Decimal("0.00000001")


def load_log_entries(log_path: str) -> Dict[str, Tuple[str, str, str, str]]:
    """
    Read the payout log and return the authoritative status per address:
    {address: (amount, status, timestamp, detail)}.

    Priority: OK > ERROR > FAIL (DRYRUN rows are ignored for live payout status).
    """
    priority = {"OK": 3, "ERROR": 2, "FAIL": 1}
    entries: Dict[str, Tuple[str, str, str, str]] = {}
    if not os.path.exists(log_path):
        return entries
    with open(log_path, encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if not row or row[0] == LOG_HEADER[0] or len(row) < 3:
                continue
            addr = row[0].strip()
            amt = row[1].strip() if len(row) > 1 else ""
            status = row[2].strip()
            ts = row[3].strip() if len(row) > 3 else ""
            detail = row[4].strip() if len(row) > 4 else ""
            if status not in priority:
                continue
            prev = entries.get(addr)
            if prev is None or priority[status] >= priority[prev[1]]:
                entries[addr] = (amt, status, ts, detail)
    return entries


def verify_airdrop(
    csv_path: str,
    log_path: str,
    *,
    hotkey: Optional[str],
    network: str,
    offline: bool = False,
    report_path: Optional[str] = None,
    skip_invalid: bool = False,
) -> int:
    """
    Reconcile recipients CSV against the payout log and (unless offline=True) live on-chain
    SN8 stake balances on VALIDATOR_HOTKEY.

    Returns 0 if all valid recipients are logged OK, or 1 if any are ERROR, FAIL, or PENDING.
    """
    rows, invalid_rows = load_recipients(csv_path, skip_invalid=skip_invalid)
    log_entries = load_log_entries(log_path)

    sub = None
    if not offline:
        if not hotkey or not is_valid_ss58(hotkey):
            sys.exit(
                f"VALIDATOR_HOTKEY must be a valid Bittensor SS58 address for on-chain --verify "
                f"(got {hotkey!r}), or pass --offline."
            )
        sub = bt.Subtensor(network)

    counts = {"OK": 0, "ERROR": 0, "FAIL": 0, "PENDING": 0}
    alpha_totals = {k: Decimal("0") for k in counts}
    verdict_counts: Dict[str, int] = {}
    audit_rows: List[List[str]] = []
    attention_rows: List[Tuple[str, str, str, str, str, str]] = []

    for addr, raw_amt, expected_amt in rows:
        entry = log_entries.get(addr)
        if entry is None:
            log_status, ts, detail = "PENDING", "", ""
        else:
            _, log_status, ts, detail = entry

        counts[log_status] += 1
        alpha_totals[log_status] += expected_amt

        on_chain_str = ""
        on_chain_amt: Optional[Decimal] = None
        if sub is not None:
            try:
                stake = sub.staking.get(addr, hotkey, NETUID)
                on_chain_amt = Decimal(str(stake.alpha))
                on_chain_str = format_decimal(on_chain_amt)
            except Exception as e:
                on_chain_str = f"ERR:{e}"

        threshold = expected_amt - SHARE_ROUNDING_TOLERANCE
        if log_status == "OK":
            if on_chain_amt is None:
                verdict = "LOGGED_OK"
            elif on_chain_amt >= threshold:
                verdict = "VERIFIED_ON_CHAIN"
            else:
                verdict = "OK_MOVED_OR_UNSTAKED"
        elif log_status == "ERROR":
            if on_chain_amt is None:
                verdict = "ERROR_NEEDS_CHECK"
            elif on_chain_amt >= threshold:
                verdict = "ERROR_LIKELY_LANDED"
            else:
                verdict = "ERROR_NOT_FOUND_ON_CHAIN"
        elif log_status == "FAIL":
            verdict = "NEEDS_RETRY"
        else:
            verdict = "NOT_SENT"

        verdict_counts[verdict] = verdict_counts.get(verdict, 0) + 1
        audit_rows.append([addr, raw_amt, log_status, on_chain_str, verdict, ts, detail])
        if log_status != "OK":
            attention_rows.append((addr, raw_amt, log_status, on_chain_str, verdict, detail))

    total_expected = sum((amt for _, _, amt in rows), Decimal("0"))
    print("\n" + "=" * 68)
    print(f"  VANTA (SN8) AIRDROP VERIFICATION  [{'OFFLINE' if offline else network}]")
    print("=" * 68)
    print(f"  Recipients CSV:   {csv_path} ({len(rows)} valid, {len(invalid_rows)} invalid)")
    print(f"  Payout log:       {log_path} ({'found' if os.path.exists(log_path) else 'NOT FOUND'})")
    if not offline:
        print(f"  Validator hotkey: {hotkey}")
    print(f"  Target total:     {format_decimal(total_expected)} alpha")
    print("-" * 68)
    for st in ("OK", "ERROR", "FAIL", "PENDING"):
        print(f"  {st:8s}: {counts[st]:5d} wallets   {format_decimal(alpha_totals[st])} alpha")
    print("-" * 68)
    print("  Verdicts:")
    for verdict, cnt in sorted(verdict_counts.items()):
        print(f"    - {verdict}: {cnt}")
    print("=" * 68)

    if attention_rows:
        print("\nRecipients requiring attention:")
        for addr, raw_amt, log_status, on_chain_str, verdict, detail in attention_rows:
            chain_note = f"  on_chain={on_chain_str}" if on_chain_str else ""
            detail_note = f"  ({detail[:120]})" if detail else ""
            print(f"  [{log_status:7s} -> {verdict}] {addr}  {raw_amt} alpha{chain_note}{detail_note}")
        if counts["ERROR"]:
            print(
                "\nACTION for ERROR rows: verify on an explorer before retrying. "
                "Do NOT retry ERROR_LIKELY_LANDED rows without confirming the tx failed."
            )
        if counts["FAIL"] or counts["PENDING"]:
            print("ACTION for FAIL/PENDING rows: re-run the airdrop command to send/retry them.")
    else:
        print("\nAll recipients in CSV are confirmed OK.")

    if report_path:
        with open(report_path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(AUDIT_HEADER)
            w.writerows(audit_rows)
        print(f"Audit report written to: {report_path}")

    return 0 if (counts["ERROR"] == 0 and counts["FAIL"] == 0 and counts["PENDING"] == 0) else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Production SN8 ($VANTA) alpha airdrop tool (Bittensor v11)."
    )
    ap.add_argument("csv", nargs="?", help="Path to recipients CSV")
    ap.add_argument("--live", action="store_true", help="Actually sign and submit transactions")
    ap.add_argument("--verify", action="store_true",
                    help="Read-only post-run reconciliation of CSV + log against on-chain SN8 stake")
    ap.add_argument("--report", default=None,
                    help="Write verification audit report CSV to this path (used with --verify)")
    ap.add_argument("--offline", action="store_true",
                    help="Skip on-chain RPC stake checks during --verify (reconcile log vs CSV only)")
    ap.add_argument("--yes", action="store_true",
                    help="Skip interactive confirmation prompt in --live mode (for unattended runs)")
    ap.add_argument("--schema", action="store_true", help="Print transfer_stake schema and exit")
    ap.add_argument("--delay", type=float, default=2.0,
                    help="Seconds to sleep between submissions (default: 2.0)")
    ap.add_argument("--batch-size", type=int, default=1,
                    help="Recipients per atomic bt.Batch extrinsic (1 = 1-by-1, max 50; default: 1)")
    ap.add_argument("--max-total", type=str, default=None,
                    help="Abort if CSV total exceeds this alpha amount (REQUIRED with --live)")
    ap.add_argument("--max-per-recipient", type=str, default=None,
                    help="Abort if any single recipient exceeds this alpha amount")
    ap.add_argument("--min-per-recipient", type=str, default=None,
                    help="Abort if any single recipient is below this alpha amount")
    ap.add_argument("--max-fee-tao", type=float, default=0.05,
                    help="Per-extrinsic Policy fee ceiling in TAO (default: 0.05)")
    ap.add_argument("--log", default=None,
                    help="Path to log CSV (default: <csv_stem>_log.csv)")
    ap.add_argument("--skip-invalid", action="store_true",
                    help="Skip & log invalid SS58 rows instead of aborting before start")
    ap.add_argument("--skip-preflight", action="store_true",
                    help="Skip on-chain stake/lock/TAO preflight check and recipient screening")
    ap.add_argument("--no-screen", action="store_true",
                    help="Skip on-chain recipient screening for set-reject-staking-hotkey-growth")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = build_parser()
    a = ap.parse_args(argv)

    if a.schema:
        print_schema()
        return
    if not a.csv:
        ap.error("recipients CSV path required")
    if a.verify and a.live:
        sys.exit("--verify cannot be combined with --live.")
    if a.verify:
        log_path = a.log or f"{Path(a.csv).with_suffix('')}_log.csv"
        rc = verify_airdrop(
            a.csv,
            log_path,
            hotkey=os.environ.get("VALIDATOR_HOTKEY"),
            network=os.environ.get("BT_NETWORK", "finney"),
            offline=a.offline,
            report_path=a.report,
            skip_invalid=a.skip_invalid,
        )
        if rc != 0:
            sys.exit(rc)
        return
    if a.delay < 0:
        sys.exit("--delay must be >= 0")
    if not (1 <= a.batch_size <= 50):
        sys.exit("--batch-size must be between 1 and 50")
    if a.max_fee_tao <= 0:
        sys.exit("--max-fee-tao must be > 0")
    if a.live and a.max_total is None:
        sys.exit("--max-total is required in --live mode to prevent accidental overspend.")

    max_total = parse_positive_decimal(a.max_total, "--max-total") if a.max_total is not None else None
    max_per = parse_positive_decimal(a.max_per_recipient, "--max-per-recipient") if a.max_per_recipient else None
    min_per = parse_positive_decimal(a.min_per_recipient, "--min-per-recipient") if a.min_per_recipient else None
    if min_per is not None and max_per is not None and min_per > max_per:
        sys.exit("--min-per-recipient cannot exceed --max-per-recipient")

    wallet_name = os.environ.get("BT_WALLET")
    hotkey = os.environ.get("VALIDATOR_HOTKEY")
    if not wallet_name:
        sys.exit("BT_WALLET environment variable is required.")
    if not hotkey or not is_valid_ss58(hotkey):
        sys.exit(f"VALIDATOR_HOTKEY must be a valid Bittensor SS58 address, got: {hotkey!r}")

    wallet = bt.Wallet(wallet_name)
    sender_ss58: Optional[str] = None
    try:
        sender_ss58 = wallet.coldkeypub.ss58_address
    except Exception:
        pass

    forbidden = {hotkey}
    if sender_ss58:
        forbidden.add(sender_ss58)

    rows, invalid_rows = load_recipients(
        a.csv,
        skip_invalid=a.skip_invalid,
        max_per_recipient=max_per,
        min_per_recipient=min_per,
        forbidden_addresses=forbidden,
    )

    csv_total = sum((amt for _, _, amt in rows), Decimal("0"))
    if max_total is not None and csv_total > max_total:
        sys.exit(f"CSV total {csv_total} alpha exceeds --max-total {max_total}; aborting.")

    log_path = a.log or f"{Path(a.csv).with_suffix('')}_log.csv"
    lock_file = acquire_lock(log_path)

    try:
        done = already_sent(log_path)
        remaining_rows = [row for row in rows if row[0] not in done]
        already_done_count = len(rows) - len(remaining_rows)

        # Guardrail: this connection can only touch SN8 and caps per-extrinsic TAO fee.
        network = os.environ.get("BT_NETWORK", "finney")
        policy = bt.Policy(allowed_netuids=[NETUID], max_fee_tao=a.max_fee_tao)
        sub = bt.Subtensor(network, policy=policy)

        rejected_rows: List[RecipientRow] = []
        if not a.skip_preflight and not a.no_screen and remaining_rows:
            remaining_rows, rejected_rows = screen_recipients(sub, remaining_rows, hotkey)

        est_fee: Optional[Decimal] = None
        if not a.skip_preflight:
            est_fee = preflight_check(sub, wallet, hotkey, remaining_rows, a.batch_size)

        print_summary(
            network=network,
            wallet_name=wallet_name,
            sender_ss58=sender_ss58,
            hotkey=hotkey,
            total_rows=len(rows) + len(invalid_rows),
            already_done=already_done_count,
            invalid_count=len(invalid_rows),
            rejected_count=len(rejected_rows),
            remaining_rows=remaining_rows,
            batch_size=a.batch_size,
            est_fee=est_fee,
            live=a.live,
            log_path=log_path,
        )

        if a.live:
            confirm_live_run(remaining_rows, auto_yes=a.yes)

        ok = fail = 0
        skip = already_done_count + len(invalid_rows)

        for _, bad_addr, bad_amt in invalid_rows:
            print(f"SKIP invalid ss58: {bad_addr}")
            log_row(log_path, bad_addr, bad_amt, "INVALID")

        for rej_addr, rej_amt, _ in rejected_rows:
            print(f"FAIL preflight opt-out: {rej_addr}  (set-reject-staking-hotkey-growth)")
            log_row(
                log_path,
                rej_addr,
                rej_amt,
                "FAIL",
                "preflight_screen: recipient has set-reject-staking-hotkey-growth enabled",
            )
            fail += 1

        if already_done_count:
            print(f"Skipping {already_done_count} already-logged (OK/ERROR) recipient(s).")

        chunks = list(chunked(remaining_rows, a.batch_size))
        for idx, chunk in enumerate(chunks):
            ok_d, fail_d, stop = send_chunk(
                sub, wallet, hotkey, chunk,
                live=a.live, log_path=log_path, done=done, delay=a.delay,
            )
            ok += ok_d
            fail += fail_d
            if stop:
                break
            if idx + 1 < len(chunks) and a.delay > 0:
                time.sleep(a.delay)

        print(
            f"\nDone. ok={ok} failed={fail} skipped={skip}. "
            f"Log: {log_path} (re-run to retry FAIL rows)"
        )
    except KeyboardInterrupt:
        print("\nInterrupted by user. Safe to re-run; OK and ERROR rows will be skipped.")
    finally:
        lock_file.close()


if __name__ == "__main__":
    main()
