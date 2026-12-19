"""Comprehensive unit and integration tests for vanta_airdrop.py and vanta_airdrop.sh."""
import csv
import os
import subprocess
import sys
import tempfile
import types
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))


def _install_mock_bittensor():
    """Install a lightweight mock bittensor module when not already imported."""
    bt = types.ModuleType("bittensor")

    class ErrorCode:
        INSUFFICIENT_BALANCE = "insufficient_balance"
        RATE_LIMITED = "rate_limited"

    class TransferStake:
        def __init__(self, *, dest_coldkey_ss58, hotkey_ss58, origin_netuid, dest_netuid, amount_alpha):
            self.dest_coldkey_ss58 = dest_coldkey_ss58
            self.hotkey_ss58 = hotkey_ss58
            self.origin_netuid = origin_netuid
            self.dest_netuid = dest_netuid
            self.amount_alpha = amount_alpha

    class Batch:
        def __init__(self, *, intents):
            self.intents = intents

    class Policy:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class Wallet:
        def __init__(self, name):
            self.name = name
            self.coldkeypub = types.SimpleNamespace(ss58_address=SENDER_ADDR)

    bt.ErrorCode = ErrorCode
    bt.TransferStake = TransferStake
    bt.Batch = Batch
    bt.Policy = Policy
    bt.Wallet = Wallet
    bt.Subtensor = MagicMock()
    bt.intents = types.SimpleNamespace(list_tools=lambda: [{"name": "transfer_stake"}])
    bt.storage = types.SimpleNamespace(
        SubtensorModule=types.SimpleNamespace(
            Owner="SubtensorModule.Owner",
            AccountFlags="SubtensorModule.AccountFlags",
            StakingHotkeys="SubtensorModule.StakingHotkeys",
        )
    )
    sys.modules["bittensor"] = bt
    return bt


# Valid Substrate/Bittensor SS58 (prefix 42) test addresses
HOTKEY_ADDR = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"  # Alice
SENDER_ADDR = "5Gy4FpT86mcoG4sFRMuYX4TuQsMkMvYEoW7KkMYBSYLesgeo"  # test sender
RCPT1_ADDR = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"   # Bob
RCPT2_ADDR = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"   # Dave
RCPT3_ADDR = "5FLSigC9HGRKVhB9FiEo4Y3koPsNmBmLJbpXg2mp1hXcS59Y"   # Charlie
BAD_CHECKSUM = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694tz" # last char mutated

if "bittensor" not in sys.modules:
    _install_mock_bittensor()

import vanta_airdrop as va  # noqa: E402


class TestSS58Validation(unittest.TestCase):
    def test_valid_addresses(self):
        for addr in (HOTKEY_ADDR, SENDER_ADDR, RCPT1_ADDR, RCPT2_ADDR, RCPT3_ADDR):
            self.assertTrue(va.is_valid_ss58(addr), f"Expected valid SS58: {addr}")

    def test_invalid_addresses(self):
        bad_cases = [
            "",
            "not-an-address",
            BAD_CHECKSUM,  # valid Base58 & length, wrong Blake2b checksum
            "0x1234567890abcdef1234567890abcdef12345678",  # EVM address
            RCPT1_ADDR[:-1],  # truncated
            RCPT1_ADDR + "1",  # too long
            "5" + "0" * 47,  # invalid Base58 char '0'
        ]
        for addr in bad_cases:
            self.assertFalse(va.is_valid_ss58(addr), f"Expected invalid SS58: {addr!r}")


class TestCSVLoaderAndFatFingerGuardrails(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def write_csv(self, name: str, content: str, encoding: str = "utf-8") -> str:
        p = Path(self.td.name) / name
        p.write_text(content, encoding=encoding)
        return str(p)

    def test_flexible_csv_bom_crlf_header_extra_columns_comments(self):
        content = (
            "address,amount_alpha,note,user_id\r\n"
            "# comment line\r\n"
            "\r\n"
            f"{RCPT1_ADDR}, 12.5, early supporter, 101\r\n"
            f"{RCPT2_ADDR},3.000000001,wave2,102\r\n"
        )
        path = self.write_csv("sheets_export.csv", content, encoding="utf-8-sig")
        rows, invalid = va.load_recipients(path)
        self.assertEqual(len(rows), 2)
        self.assertEqual(invalid, [])
        self.assertEqual(rows[0], (RCPT1_ADDR, "12.5", Decimal("12.5")))
        self.assertEqual(rows[1], (RCPT2_ADDR, "3.000000001", Decimal("3.000000001")))

    def test_headerless_csv(self):
        path = self.write_csv("plain.csv", f"{RCPT1_ADDR},5\n{RCPT2_ADDR},10\n")
        rows, _ = va.load_recipients(path)
        self.assertEqual(len(rows), 2)

    def test_rejects_duplicates(self):
        path = self.write_csv("dup.csv", f"{RCPT1_ADDR},5\n{RCPT1_ADDR},10\n")
        with self.assertRaises(SystemExit):
            va.load_recipients(path)

    def test_rejects_bad_amounts(self):
        for bad in ("0", "-1.5", "NaN", "Infinity", "abc", "1.1234567891", "all"):
            path = self.write_csv(f"bad_{bad}.csv", f"{RCPT1_ADDR},{bad}\n")
            with self.assertRaises(SystemExit, msg=f"Should reject amount {bad!r}"):
                va.load_recipients(path)

    def test_rejects_missing_column(self):
        path = self.write_csv("col.csv", f"{RCPT1_ADDR}\n")
        with self.assertRaises(SystemExit):
            va.load_recipients(path)

    def test_invalid_ss58_aborts_by_default_or_skips_when_opted_in(self):
        path = self.write_csv("bad_addr.csv", f"{RCPT1_ADDR},5\n{BAD_CHECKSUM},1\n")
        with self.assertRaises(SystemExit):
            va.load_recipients(path, skip_invalid=False)
        rows, invalid = va.load_recipients(path, skip_invalid=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(invalid), 1)
        self.assertEqual(invalid[0][1], BAD_CHECKSUM)

    def test_rejects_self_and_hotkey_transfers(self):
        for forbidden_addr in (SENDER_ADDR, HOTKEY_ADDR):
            path = self.write_csv("self.csv", f"{forbidden_addr},5\n")
            with self.assertRaises(SystemExit):
                va.load_recipients(path, forbidden_addresses={SENDER_ADDR, HOTKEY_ADDR})

    def test_per_recipient_min_and_max_caps(self):
        path = self.write_csv("caps.csv", f"{RCPT1_ADDR},5\n{RCPT2_ADDR},50\n")
        with self.assertRaises(SystemExit):
            va.load_recipients(path, max_per_recipient=Decimal("25"))
        with self.assertRaises(SystemExit):
            va.load_recipients(path, min_per_recipient=Decimal("10"))
        rows, _ = va.load_recipients(
            path, min_per_recipient=Decimal("5"), max_per_recipient=Decimal("50")
        )
        self.assertEqual(len(rows), 2)


class TestExecutionFlows(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.sub = MagicMock()
        self.sub.staking.get.return_value = types.SimpleNamespace(alpha=Decimal("100"))
        self.sub.locks.coldkey_lock.return_value = types.SimpleNamespace(alpha=Decimal("0"))
        self.sub.balances.get.return_value = types.SimpleNamespace(tao=Decimal("1.0"))
        self.sub.plan.return_value = types.SimpleNamespace(
            fee=types.SimpleNamespace(tao=Decimal("0.0004")),
            violations=[],
        )
        self.env_patch = patch.dict(
            os.environ,
            {
                "BT_WALLET": "test_sender",
                "VALIDATOR_HOTKEY": HOTKEY_ADDR,
                "BT_NETWORK": "finney",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.sub_patch = patch.object(va.bt, "Subtensor", return_value=self.sub)
        self.sub_patch.start()
        self.addCleanup(self.sub_patch.stop)

        self.wallet_mock = types.SimpleNamespace(
            name="test_sender",
            coldkeypub=types.SimpleNamespace(ss58_address=SENDER_ADDR),
        )
        self.wallet_patch = patch.object(va.bt, "Wallet", return_value=self.wallet_mock)
        self.wallet_patch.start()
        self.addCleanup(self.wallet_patch.stop)

    def write_csv(self, name: str, content: str) -> str:
        p = Path(self.td.name) / name
        p.write_text(content, encoding="utf-8")
        return str(p)

    def read_log(self, log_path: str):
        with open(log_path, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        return rows[1:]  # strip header

    def test_live_requires_max_total(self):
        csv_path = self.write_csv("a.csv", f"{RCPT1_ADDR},1\n")
        with self.assertRaises(SystemExit):
            va.main([csv_path, "--live", "--yes"])

    def test_live_confirmation_gate(self):
        rows = [(RCPT1_ADDR, "10", Decimal("10")), (RCPT2_ADDR, "5.5", Decimal("5.5"))]
        # Non-TTY without --yes must abort
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaises(SystemExit):
                va.confirm_live_run(rows, auto_yes=False)
        # Wrong confirmation phrase must abort
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="YES"):
            with self.assertRaises(SystemExit):
                va.confirm_live_run(rows, auto_yes=False)
        # Exact confirmation phrase passes
        with patch("sys.stdin.isatty", return_value=True), patch(
            "builtins.input", return_value="SEND 15.5 VANTA TO 2 WALLETS"
        ):
            va.confirm_live_run(rows, auto_yes=False)

    def test_preflight_blocks_insufficient_stake_lock_and_tao(self):
        csv_path = self.write_csv("pf.csv", f"{RCPT1_ADDR},10\n")

        # Exact stake (no dust margin for v431+) must abort
        self.sub.staking.get.return_value = types.SimpleNamespace(alpha=Decimal("10"))
        with self.assertRaises(SystemExit):
            va.main([csv_path, "--delay", "0"])

        # Locked alpha leaving insufficient unlocked must abort
        self.sub.staking.get.return_value = types.SimpleNamespace(alpha=Decimal("20"))
        self.sub.locks.coldkey_lock.return_value = types.SimpleNamespace(alpha=Decimal("15"))
        with self.assertRaises(SystemExit):
            va.main([csv_path, "--delay", "0"])

        # Insufficient free TAO for estimated fee + margin must abort
        self.sub.locks.coldkey_lock.return_value = types.SimpleNamespace(alpha=Decimal("0"))
        self.sub.balances.get.return_value = types.SimpleNamespace(tao=Decimal("0.0005"))
        with self.assertRaises(SystemExit):
            va.main([csv_path, "--delay", "0"])

    def test_one_by_one_live_and_resume(self):
        csv_path = self.write_csv("drop.csv", f"{RCPT1_ADDR},10\n{RCPT2_ADDR},5\n")
        log_path = str(Path(self.td.name) / "drop_log.csv")

        ok_res = types.SimpleNamespace(
            success=True, extrinsic_id="100-1", explorer_url="https://taomarketcap.com/extrinsics/100-1"
        )
        fail_res = types.SimpleNamespace(
            success=False,
            error=types.SimpleNamespace(code="rejected", remediation="recipient rejects hotkey growth"),
        )
        self.sub.execute.side_effect = [ok_res, fail_res]

        va.main([csv_path, "--live", "--yes", "--max-total", "20", "--delay", "0"])
        self.assertEqual(self.sub.execute.call_count, 2)
        entries = self.read_log(log_path)
        self.assertEqual([e[2] for e in entries], ["OK", "FAIL"])

        # Re-run: RCPT1 skipped, RCPT2 retried and succeeds
        self.sub.execute.reset_mock()
        self.sub.execute.side_effect = [ok_res]
        va.main([csv_path, "--live", "--yes", "--max-total", "20", "--delay", "0"])
        self.assertEqual(self.sub.execute.call_count, 1)
        self.assertEqual(self.sub.execute.call_args[0][0].dest_coldkey_ss58, RCPT2_ADDR)

    def test_batch_mode_success_revert_fallback_and_exception_no_double_send(self):
        csv_path = self.write_csv(
            "batch.csv",
            f"{RCPT1_ADDR},1\n{RCPT2_ADDR},2\n{RCPT3_ADDR},3\n",
        )
        log_path = str(Path(self.td.name) / "batch_log.csv")

        ok_res = types.SimpleNamespace(
            success=True, extrinsic_id="200-1", explorer_url="https://taomarketcap.com/extrinsics/200-1"
        )
        revert_res = types.SimpleNamespace(
            success=False,
            error=types.SimpleNamespace(code="rejected", remediation="one recipient rejected"),
        )
        # Chunk 1 (RCPT1, RCPT2): batch reverts cleanly -> falls back 1-by-1: RCPT1 OK, RCPT2 FAIL
        # Chunk 2 (RCPT3): single tx raises network exception -> logged ERROR (never retried)
        self.sub.execute.side_effect = [revert_res, ok_res, revert_res, ConnectionError("ws dropped")]

        va.main([csv_path, "--live", "--yes", "--max-total", "10", "--batch-size", "2", "--delay", "0"])
        entries = self.read_log(log_path)
        status_by_addr = {e[0]: e[2] for e in entries}
        self.assertEqual(status_by_addr[RCPT1_ADDR], "OK")
        self.assertEqual(status_by_addr[RCPT2_ADDR], "FAIL")
        self.assertEqual(status_by_addr[RCPT3_ADDR], "ERROR")

        # Re-run: ONLY RCPT2 (FAIL) should be retried; RCPT1 (OK) and RCPT3 (ERROR) are skipped
        self.sub.execute.reset_mock()
        self.sub.execute.side_effect = [ok_res]
        va.main([csv_path, "--live", "--yes", "--max-total", "10", "--batch-size", "2", "--delay", "0"])
        self.assertEqual(self.sub.execute.call_count, 1)
        self.assertEqual(self.sub.execute.call_args[0][0].dest_coldkey_ss58, RCPT2_ADDR)

    def test_batch_exception_never_falls_back(self):
        csv_path = self.write_csv("batch_err.csv", f"{RCPT1_ADDR},1\n{RCPT2_ADDR},2\n")
        log_path = str(Path(self.td.name) / "batch_err_log.csv")
        self.sub.execute.side_effect = RuntimeError("timeout after submit")

        va.main([csv_path, "--live", "--yes", "--max-total", "10", "--batch-size", "2", "--delay", "0"])
        # Must NOT fall back to 1-by-1 on unknown exception
        self.assertEqual(self.sub.execute.call_count, 1)
        entries = self.read_log(log_path)
        self.assertEqual([e[2] for e in entries], ["ERROR", "ERROR"])

    def test_lockfile_blocks_concurrent_runs(self):
        log_path = str(Path(self.td.name) / "lock_test.csv")
        lf = va.acquire_lock(log_path)
        try:
            with self.assertRaises(SystemExit):
                va.acquire_lock(log_path)
        finally:
            lf.close()


class TestVerifyMode(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def write_file(self, name: str, content: str) -> str:
        p = Path(self.td.name) / name
        p.write_text(content, encoding="utf-8")
        return str(p)

    def test_verify_all_ok_on_chain_with_report(self):
        csv_path = self.write_file("drop.csv", f"{RCPT1_ADDR},10\n{RCPT2_ADDR},5\n")
        log_path = self.write_file(
            "drop_log.csv",
            "address,amount,status,timestamp,detail\n"
            f"{RCPT1_ADDR},10,OK,2026-12-19T00:00:00+00:00,100-1 https://example/1\n"
            f"{RCPT2_ADDR},5,OK,2026-12-19T00:00:01+00:00,100-2 https://example/2\n",
        )
        report_path = str(Path(self.td.name) / "audit.csv")

        sub = MagicMock()
        # RCPT1 has 1-rao pool-share rounding (9.999999999); RCPT2 moved funds away (0)
        sub.staking.get.side_effect = [
            types.SimpleNamespace(alpha=Decimal("9.999999999")),
            types.SimpleNamespace(alpha=Decimal("0")),
        ]
        with patch.object(va.bt, "Subtensor", return_value=sub):
            rc = va.verify_airdrop(
                csv_path, log_path, hotkey=HOTKEY_ADDR, network="finney", report_path=report_path
            )
        self.assertEqual(rc, 0)
        with open(report_path, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], va.AUDIT_HEADER)
        self.assertEqual(rows[1][4], "VERIFIED_ON_CHAIN")
        self.assertEqual(rows[2][4], "OK_MOVED_OR_UNSTAKED")

    def test_verify_classifies_error_fail_and_pending(self):
        csv_path = self.write_file(
            "mix.csv",
            f"{RCPT1_ADDR},10\n{RCPT2_ADDR},5\n{RCPT3_ADDR},3\n",
        )
        log_path = self.write_file(
            "mix_log.csv",
            "address,amount,status,timestamp,detail\n"
            f"{RCPT1_ADDR},10,ERROR,2026-12-19T00:00:00+00:00,timeout\n"
            f"{RCPT2_ADDR},5,ERROR,2026-12-19T00:00:01+00:00,ws dropped\n",
        )
        report_path = str(Path(self.td.name) / "mix_audit.csv")
        sub = MagicMock()
        # RCPT1 landed on-chain (10), RCPT2 did not (0), RCPT3 never attempted (0)
        sub.staking.get.side_effect = [
            types.SimpleNamespace(alpha=Decimal("10")),
            types.SimpleNamespace(alpha=Decimal("0")),
            types.SimpleNamespace(alpha=Decimal("0")),
        ]
        with patch.object(va.bt, "Subtensor", return_value=sub):
            rc = va.verify_airdrop(
                csv_path, log_path, hotkey=HOTKEY_ADDR, network="finney", report_path=report_path
            )
        self.assertEqual(rc, 1)
        with open(report_path, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        verdicts = {r[0]: r[4] for r in rows[1:]}
        self.assertEqual(verdicts[RCPT1_ADDR], "ERROR_LIKELY_LANDED")
        self.assertEqual(verdicts[RCPT2_ADDR], "ERROR_NOT_FOUND_ON_CHAIN")
        self.assertEqual(verdicts[RCPT3_ADDR], "NOT_SENT")

    def test_verify_offline_requires_no_wallet_or_hotkey_and_rejects_live(self):
        csv_path = self.write_file("off.csv", f"{RCPT1_ADDR},1\n")
        self.write_file(
            "off_log.csv",
            f"address,amount,status,timestamp,detail\n{RCPT1_ADDR},1,OK,2026-12-19T00:00:00+00:00,1-1\n",
        )
        with patch.dict(os.environ, {}, clear=True):
            va.main([csv_path, "--verify", "--offline"])
        with self.assertRaises(SystemExit):
            va.main([csv_path, "--verify", "--live"])


class TestRecipientScreening(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def test_screen_recipients_flag_and_hotkey_rules(self):
        mod = va.bt.storage.SubtensorModule
        rows = [
            (RCPT1_ADDR, "1", Decimal("1")),  # bit 1 set, hotkey NOT in StakingHotkeys -> REJECTED
            (RCPT2_ADDR, "2", Decimal("2")),  # bit 1 set, hotkey ALREADY in StakingHotkeys -> ELIGIBLE
            (RCPT3_ADDR, "3", Decimal("3")),  # bit 1 unset (0) -> ELIGIBLE
        ]

        def fake_query(item, params):
            if item == mod.Owner:
                return None
            if item == mod.AccountFlags:
                return va.ACCOUNT_FLAGS_REJECT_STAKING_HOTKEY_GROWTH if params[0] in (RCPT1_ADDR, RCPT2_ADDR) else 0
            if item == mod.StakingHotkeys:
                return [HOTKEY_ADDR] if params[0] == RCPT2_ADDR else []
            return None

        sub = MagicMock()
        sub.query.side_effect = fake_query

        eligible, rejected = va.screen_recipients(sub, rows, HOTKEY_ADDR)
        self.assertEqual([r[0] for r in rejected], [RCPT1_ADDR])
        self.assertEqual([r[0] for r in eligible], [RCPT2_ADDR, RCPT3_ADDR])

    def test_screen_allows_hotkey_owner_even_with_flag_set(self):
        mod = va.bt.storage.SubtensorModule
        rows = [(RCPT1_ADDR, "1", Decimal("1"))]

        def fake_query(item, params):
            if item == mod.Owner:
                return RCPT1_ADDR
            if item == mod.AccountFlags:
                return va.ACCOUNT_FLAGS_REJECT_STAKING_HOTKEY_GROWTH
            return []

        sub = MagicMock()
        sub.query.side_effect = fake_query
        eligible, rejected = va.screen_recipients(sub, rows, HOTKEY_ADDR)
        self.assertEqual(len(eligible), 1)
        self.assertEqual(rejected, [])

    def test_main_excludes_opt_out_recipient_from_live_batch(self):
        csv_path = str(Path(self.td.name) / "screen.csv")
        Path(csv_path).write_text(f"{RCPT1_ADDR},1\n{RCPT2_ADDR},2\n", encoding="utf-8")
        log_path = str(Path(self.td.name) / "screen_log.csv")

        mod = va.bt.storage.SubtensorModule
        sub = MagicMock()
        sub.staking.get.return_value = types.SimpleNamespace(alpha=Decimal("50"))
        sub.locks.coldkey_lock.return_value = types.SimpleNamespace(alpha=Decimal("0"))
        sub.balances.get.return_value = types.SimpleNamespace(tao=Decimal("1.0"))
        sub.plan.return_value = types.SimpleNamespace(
            fee=types.SimpleNamespace(tao=Decimal("0.0004")), violations=[]
        )
        sub.execute.return_value = types.SimpleNamespace(
            success=True, extrinsic_id="300-1", explorer_url="https://taomarketcap.com/extrinsics/300-1"
        )

        def fake_query(item, params):
            if item == mod.Owner:
                return None
            if item == mod.AccountFlags:
                return va.ACCOUNT_FLAGS_REJECT_STAKING_HOTKEY_GROWTH if params[0] == RCPT1_ADDR else 0
            if item == mod.StakingHotkeys:
                return []
            return None

        sub.query.side_effect = fake_query
        wallet_mock = types.SimpleNamespace(
            name="test_sender", coldkeypub=types.SimpleNamespace(ss58_address=SENDER_ADDR)
        )
        with patch.dict(
            os.environ,
            {"BT_WALLET": "test_sender", "VALIDATOR_HOTKEY": HOTKEY_ADDR, "BT_NETWORK": "finney"},
        ), patch.object(va.bt, "Subtensor", return_value=sub), patch.object(
            va.bt, "Wallet", return_value=wallet_mock
        ):
            va.main([csv_path, "--live", "--yes", "--max-total", "10", "--batch-size", "2", "--delay", "0"])

        # Only RCPT2 should be executed; RCPT1 should be logged as FAIL via preflight_screen
        self.assertEqual(sub.execute.call_count, 1)
        self.assertEqual(sub.execute.call_args[0][0].dest_coldkey_ss58, RCPT2_ADDR)
        with open(log_path, encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))[1:]
        by_addr = {r[0]: (r[2], r[4]) for r in rows}
        self.assertEqual(by_addr[RCPT1_ADDR][0], "FAIL")
        self.assertIn("preflight_screen", by_addr[RCPT1_ADDR][1])
        self.assertEqual(by_addr[RCPT2_ADDR][0], "OK")


class TestBashScript(unittest.TestCase):
    def test_bash_syntax_and_mock_run(self):
        script = str(REPO_ROOT / "vanta_airdrop.sh")
        subprocess.run(["bash", "-n", script], check=True)

        with tempfile.TemporaryDirectory() as td:
            mock_btcli = Path(td) / "btcli"
            mock_btcli.write_text("#!/usr/bin/env bash\necho \"MOCK: $*\"\n", encoding="utf-8")
            mock_btcli.chmod(0o755)

            csv_file = Path(td) / "r.csv"
            csv_file.write_text(f"{RCPT1_ADDR},1.5\n{RCPT2_ADDR},2.5\n", encoding="utf-8")

            env = {
                **os.environ,
                "PATH": f"{td}:{os.environ['PATH']}",
                "VALIDATOR_HOTKEY": HOTKEY_ADDR,
                "BT_WALLET": "test_sender",
                "DELAY": "0",
                "MAX_TOTAL": "5",
                "LIVE": "1",
            }
            res = subprocess.run([script, str(csv_file)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("processed=2 skipped=0 failed=0", res.stdout)

            # Re-run skips both
            res2 = subprocess.run([script, str(csv_file)], env=env, capture_output=True, text=True, check=True)
            self.assertIn("processed=0 skipped=2 failed=0", res2.stdout)


if __name__ == "__main__":
    unittest.main()
