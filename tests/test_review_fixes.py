"""Regression tests for all findings in docs/project-review.md."""

import asyncio
import base64
import os
import struct
import tempfile
import time
import unittest
from unittest import mock

import helpers
from helpers import (
    MINT,
    OWNER,
    FakeHttp,
    FakeResp,
    make_config,
    make_live_bot,
    make_tx,
    open_position,
    rpc_method,
)
from bot import MemeBot
from config import Config
from jupiter import JupiterSwap
from market_data import TokenData
from onchain import TOKEN_2022, OnChainAnalyzer
from pumpportal import PumpPortal
from safety import SafetyChecker
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction
from strategies import GraduationStrategy, Signal
from txutil import TradeResult
from wallet import PaperWallet, Wallet, _RpcClient


def _sample_token(
    mint=MINT,
    price_sol=1e-6,
    liquidity_usd=50_000.0,
    age_sec=300.0,
    has_socials=False,
) -> TokenData:
    created = int((time.time() - age_sec) * 1000) if age_sec is not None else 0
    return TokenData(
        mint=mint,
        symbol="TKN",
        name="Token",
        price_usd=price_sol * 100.0,
        price_sol=price_sol,
        liquidity_usd=liquidity_usd,
        volume_24h=100_000.0,
        volume_5m=5_000.0,
        price_change_5m=0.0,
        price_change_1h=0.0,
        price_change_24h=0.0,
        market_cap=100_000.0,
        fdv=100_000.0,
        pair_address="PAIR",
        pair_created_at=created,
        buys_5m=10,
        sells_5m=10,
        has_socials=has_socials,
    )


def _unsigned_tx(kp: Keypair) -> tuple[bytes, str]:
    ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Keypair().pubkey(), lamports=1000))
    msg = MessageV0.try_compile(kp.pubkey(), [ix], [], Hash.default())
    signed = VersionedTransaction(msg, [kp])
    return bytes(signed), str(signed.signatures[0])


def _t22_mint_bytes(extensions: list[tuple[int, bytes]], decimals: int = 6) -> bytes:
    buf = bytearray(166)
    struct.pack_into("<Q", buf, 36, 10**15)
    buf[44] = decimals
    buf[45] = 1  # is_initialized
    buf[165] = 1  # AccountType::Mint
    for ext_type, body in extensions:
        buf.extend(struct.pack("<HH", ext_type, len(body)))
        buf.extend(body)
    return bytes(buf)


class PaperWalletRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = mock.patch("asyncio.sleep", helpers.fast_sleep)
        p.start()
        self.addCleanup(p.stop)

    async def test_recovered_paper_position_returns_proceeds_and_preserves_roi(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "paper.db")
            cfg = make_config(
                paper_trading=True,
                paper_balance_sol=2.0,
                max_buy_sol=0.5,
                priority_fee_sol=0.0,
                use_jito=False,
                paper_fee_pct=0.0,
                paper_slippage_pct=0.0,
                max_fee_pct_of_trade=0,
            )
            tok = _sample_token(price_sol=1e-6)

            bot1 = MemeBot(cfg, db_path=db_path)
            bot1.market = helpers.FakeMarket()
            bot1.market.token = tok
            bot1.onchain = helpers.FakeOnchain()
            bot1.safety.onchain = bot1.onchain
            bot1.stream = helpers.FakeStream()
            bot1.notify = helpers.FakeNotify()

            await bot1._execute_buy(
                Signal(mint=MINT, symbol="TKN", strategy="sniper", confidence=1.0, reason="t", token_data=tok)
            )
            invested = bot1.risk.positions[MINT].sol_invested
            self.assertGreater(invested, 0)
            bot1.db.set_state("paper_balance", bot1.wallet.sol_balance)
            bot1.db.close()

            # Simulate restart
            bot2 = MemeBot(cfg, db_path=db_path)
            bot2.market = helpers.FakeMarket()
            bot2.market.token = tok
            bot2.onchain = helpers.FakeOnchain()
            bot2.stream = helpers.FakeStream()
            bot2.notify = helpers.FakeNotify()

            self.assertIn(MINT, bot2.wallet.positions)
            self.assertAlmostEqual(bot2.wallet.initial_sol, 2.0)
            summary_before = bot2.wallet.get_summary()
            self.assertAlmostEqual(summary_before["total_value"], 2.0, places=6)
            self.assertAlmostEqual(summary_before["roi_pct"], 0.0, places=6)

            await bot2._execute_sell(MINT, 100, "take_profit_full")
            self.assertAlmostEqual(bot2.wallet.sol_balance, 2.0, places=6)
            self.assertEqual(bot2.wallet.positions, {})
            bot2.db.close()

    def test_zero_saved_paper_balance_does_not_mint_new_sol(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "zero.db")
            cfg = make_config(paper_trading=True, paper_balance_sol=2.0)
            b1 = MemeBot(cfg, db_path=db_path)
            b1.db.set_state("paper_balance", 0.0)
            b1.db.close()

            b2 = MemeBot(cfg, db_path=db_path)
            self.assertEqual(b2.wallet.sol_balance, 0.0)
            self.assertEqual(b2.wallet.initial_sol, 2.0)
            b2.db.close()

    def test_untracked_paper_sell_still_credits_sol(self):
        pw = PaperWallet(initial_sol=1.0)
        pw.sell(MINT, 100.0, 0.25, 0.001)
        self.assertAlmostEqual(pw.sol_balance, 1.25)


class JitoFallbackAndTipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = mock.patch("asyncio.sleep", helpers.fast_sleep)
        p.start()
        self.addCleanup(p.stop)
        self.kp = Keypair()
        self.raw, self.sig = _unsigned_tx(self.kp)

    async def test_dropped_jito_bundle_broadcasts_same_tx_over_rpc_and_confirms(self):
        rpc_sends = []

        def handler(method, url, kw):
            if "trade-local" in url:
                return FakeResp(200, content=self.raw)
            if "jito" in url:
                return FakeResp(200, {"result": "bundle-dropped"})
            if kw.get("content") and "sendTransaction" in kw["content"]:
                rpc_sends.append(kw["content"])
                return FakeResp(200, {"result": self.sig})
            if rpc_method(kw) == "getSignatureStatuses":
                if rpc_sends:
                    sig_queried = kw["json"]["params"][0][0]
                    # trade_tx confirmed via RPC; tip_tx never landed!
                    val = {"confirmationStatus": "confirmed", "err": None} if sig_queried == self.sig else None
                    return FakeResp(200, {"result": {"value": [val]}})
                return FakeResp(200, {"result": {"value": [None]}})
            return FakeResp(200, {"result": None})

        pp = PumpPortal("http://rpc.invalid", keypair=self.kp, use_jito=True)
        pp.http = FakeHttp(handler)
        pp.JITO_CONFIRM_WINDOW = 0.01
        pp.BUY_MAX_WAIT = 0.05

        res = await pp.buy(MINT, 0.03)
        self.assertTrue(res.confirmed)
        self.assertEqual(res.sig, self.sig)
        self.assertFalse(res.via_jito)  # landed via RPC fallback, no Jito tip paid
        self.assertEqual(len(rpc_sends), 1)
        self.assertEqual(len(res.sigs), 1)

    async def test_landed_jito_bundle_makes_zero_rpc_sends_and_flags_via_jito(self):
        rpc_sends = []

        def handler(method, url, kw):
            if "trade-local" in url:
                return FakeResp(200, content=self.raw)
            if "jito" in url:
                return FakeResp(200, {"result": "bundle-landed"})
            if kw.get("content") and "sendTransaction" in kw["content"]:
                rpc_sends.append(kw["content"])
                return FakeResp(200, {"result": self.sig})
            if rpc_method(kw) == "getSignatureStatuses":
                return FakeResp(200, {"result": {"value": [{"confirmationStatus": "confirmed", "err": None}]}})
            return FakeResp(200, {"result": None})

        pp = PumpPortal("http://rpc.invalid", keypair=self.kp, use_jito=True)
        pp.http = FakeHttp(handler)
        pp.JITO_CONFIRM_WINDOW = 0.05

        res = await pp.buy(MINT, 0.03)
        self.assertTrue(res.confirmed)
        self.assertTrue(res.via_jito)
        self.assertTrue(bool(res.tip_sig))
        self.assertEqual(rpc_sends, [])

    async def test_jupiter_dropped_jito_bundle_falls_back_to_rpc(self):
        rpc_sends = []

        async def fake_jito_sender(_tx):
            return "TIP_SIG_1"

        def handler(method, url, kw):
            if method == "GET":
                return FakeResp(200, {"outAmount": "100000", "routePlan": []})
            if "swap" in url and "jup.ag" in url:
                return FakeResp(200, {"swapTransaction": base64.b64encode(self.raw).decode()})
            if kw.get("content") and "sendTransaction" in kw["content"]:
                rpc_sends.append(kw["content"])
                return FakeResp(200, {"result": self.sig})
            if rpc_method(kw) == "getSignatureStatuses":
                if rpc_sends and kw["json"]["params"][0][0] == self.sig:
                    return FakeResp(200, {"result": {"value": [{"confirmationStatus": "confirmed", "err": None}]}})
                return FakeResp(200, {"result": {"value": [None]}})
            return FakeResp(200, {"result": None})

        jup = JupiterSwap("http://rpc.invalid", keypair=self.kp, jito_sender=fake_jito_sender)
        jup.http = FakeHttp(handler)
        jup.JITO_CONFIRM_WINDOW = 0.01

        res = await jup.buy_token(MINT, 0.03, use_jito=True)
        self.assertTrue(res.confirmed)
        self.assertFalse(res.via_jito)
        self.assertEqual(len(rpc_sends), 1)

    async def test_refused_rpc_fallback_never_resends_buy_or_partial_sell(self):
        # Claude review scenario: Jito queues the bundle, after 4s the RPC
        # fallback refuses sendTransaction (e.g. -32429 rate limit). Because
        # the Jito bundle is still in flight, neither a buy nor a 50% partial
        # sell may start a second attempt, and the signature must be reported.
        bundles = []

        def handler(method, url, kw):
            if "trade-local" in url:
                return FakeResp(200, content=self.raw)
            if "jito" in url:
                bundles.append(1)
                return FakeResp(200, {"result": f"bundle-{len(bundles)}"})
            if kw.get("content") and "sendTransaction" in kw["content"]:
                return FakeResp(200, {"error": {"code": -32429, "message": "rate limited"}})
            if rpc_method(kw) == "getSignatureStatuses":
                return FakeResp(200, {"result": {"value": [None]}})
            return FakeResp(200, {"result": None})

        pp = PumpPortal("http://rpc.invalid", keypair=self.kp, use_jito=True)
        pp.http = FakeHttp(handler)
        pp.JITO_CONFIRM_WINDOW = 0.01
        pp.BUY_MAX_WAIT = 0.03
        pp.SELL_CONFIRM_TIMEOUT = 0.03
        pp.RETRY_DELAY = 0

        # 1. Buy 0.03 SOL -> exactly 1 bundle submitted, 1 signature reported
        buy_res = await pp.buy(MINT, 0.03)
        self.assertEqual(len(bundles), 1, "buy was sent more than once after refused RPC fallback")
        self.assertTrue(buy_res.failed)  # watched full blockhash lifetime, never landed
        self.assertEqual(buy_res.sigs, [self.sig])
        self.assertEqual(buy_res.sig, self.sig)

        # 2. Partial sell 50% (resend_on_timeout=False) -> 1 bundle, unknown, 1 sig reported
        bundles.clear()
        sell_res = await pp.sell(MINT, sell_pct=50, resend_on_timeout=False)
        self.assertEqual(len(bundles), 1, "partial sell was re-sent after refused RPC fallback")
        self.assertTrue(sell_res.unknown)
        self.assertEqual(sell_res.sigs, [self.sig])
        self.assertEqual(sell_res.sig, self.sig)

    async def test_refused_rpc_fallback_catches_late_jito_landing(self):
        # Jito bundle lands at 5s right after RPC refused the fallback send.
        rpc_refused = []

        def handler(method, url, kw):
            if "trade-local" in url:
                return FakeResp(200, content=self.raw)
            if "jito" in url:
                return FakeResp(200, {"result": "bundle-late"})
            if kw.get("content") and "sendTransaction" in kw["content"]:
                rpc_refused.append(1)
                return FakeResp(200, {"error": {"code": -32429, "message": "rate limited"}})
            if rpc_method(kw) == "getSignatureStatuses":
                if rpc_refused:
                    return FakeResp(200, {"result": {"value": [{"confirmationStatus": "confirmed", "err": None}]}})
                return FakeResp(200, {"result": {"value": [None]}})
            return FakeResp(200, {"result": None})

        pp = PumpPortal("http://rpc.invalid", keypair=self.kp, use_jito=True)
        pp.http = FakeHttp(handler)
        pp.JITO_CONFIRM_WINDOW = 0.01
        pp.BUY_MAX_WAIT = 0.05

        buy_res = await pp.buy(MINT, 0.03)
        self.assertTrue(buy_res.confirmed)
        self.assertTrue(buy_res.via_jito)
        self.assertEqual(buy_res.sigs, [self.sig])

    async def test_resolve_buy_and_verify_sell_jito_tip_accounting(self):
        with tempfile.TemporaryDirectory() as d:
            bot = make_live_bot(d, use_jito=False, jito_tip_sol=0.001)
            # Case 1: Non-Jito buy — must NOT subtract jito_tip_sol from sol_for_tokens
            no_jito_res = TradeResult("confirmed", "SIG_NO_JITO", True, ["SIG_NO_JITO"], via_jito=False)
            bot.pump.txs["SIG_NO_JITO"] = make_tx(sol_delta=-0.02, token_post=1000, fee_lamports=5000)
            fill = await bot._resolve_buy(
                Signal(mint=MINT, symbol="T", strategy="copy_trade", confidence=0.8, reason="t"),
                0.02, no_jito_res, 0.0,
            )
            tokens, sol_spent, _price_usd, price_sol, _ = fill
            self.assertAlmostEqual(sol_spent, 0.02, places=7)
            self.assertAlmostEqual(price_sol, (0.02 - 0.000005) / 1000, places=10)

            # Case 2: Jito buy + Jito sell — tip_tx cost added to outlay and deducted from proceeds,
            # while token fill price still reflects trade_tx's actual SOL spent on tokens
            jito_buy_res = TradeResult("confirmed", "SIG_JITO_BUY", False, ["SIG_JITO_BUY"], via_jito=True, tip_sig="T1")
            bot.pump.txs["SIG_JITO_BUY"] = make_tx(sol_delta=-0.02, token_post=1000, fee_lamports=5000)
            fill_j = await bot._resolve_buy(
                Signal(mint=MINT, symbol="T", strategy="copy_trade", confidence=0.8, reason="t"),
                0.02, jito_buy_res, 0.0,
            )
            self.assertAlmostEqual(fill_j[1], 0.021, places=7)  # 0.02 + 0.001 Jito tip
            self.assertAlmostEqual(fill_j[3], (0.02 - 0.000005) / 1000, places=10)

            pos = open_position(bot, sol=0.021)
            bot.pump.sell_results = [
                TradeResult("confirmed", "SIG_JITO_SELL", False, ["SIG_JITO_SELL"], via_jito=True, tip_sig="T2")
            ]
            bot.pump.txs["SIG_JITO_SELL"] = make_tx(sol_delta=0.030, token_pre=1000, token_post=0)
            await bot._execute_sell(MINT, 100, "take_profit_full")
            # Net proceeds = 0.030 - 0.001 = 0.029; PnL = 0.029 - 0.021 = +0.008 SOL
            self.assertAlmostEqual(bot.risk.daily_pnl, 0.008, places=7)


class Token2022ExtensionTests(unittest.IsolatedAsyncioTestCase):
    def _analyzer(self, raw_mint: bytes):
        def handler(m, u, kw):
            if rpc_method(kw) == "getAccountInfo":
                return FakeResp(200, {"result": {"value": {
                    "owner": TOKEN_2022,
                    "data": [base64.b64encode(raw_mint).decode(), "base64"],
                }}})
            if rpc_method(kw) == "getTokenLargestAccounts":
                return FakeResp(200, {"result": {"value": [
                    {"address": "A", "uiAmount": 20.0},
                    {"address": "B", "uiAmount": 80.0},
                ]}})
            return FakeResp(200, {"result": []})

        oc = OnChainAnalyzer("http://rpc.invalid")
        oc.http = FakeHttp(handler)
        self.addAsyncCleanup(oc.close)
        return oc

    async def test_benign_metadata_extensions_pass(self):
        # MetadataPointer (18) + TokenMetadata (19) used by legitimate Token-2022 launches
        raw = _t22_mint_bytes([(18, bytes(64)), (19, b"meta-bytes")])
        r = await self._analyzer(raw).analyze(MINT)
        self.assertTrue(r.verified)
        self.assertTrue(r.is_token_2022)
        self.assertFalse(r.has_dangerous_extension)

    async def test_transfer_fee_extension_is_flagged_and_blocked(self):
        fee_body = bytearray(108)
        struct.pack_into("<H", fee_body, 88, 1000)   # 10% older transfer fee
        struct.pack_into("<H", fee_body, 106, 1000)  # 10% newer transfer fee
        raw = _t22_mint_bytes([(1, bytes(fee_body))])
        oc = self._analyzer(raw)
        r = await oc.analyze(MINT)
        self.assertTrue(r.has_dangerous_extension)

        with tempfile.TemporaryDirectory() as d:
            bot = make_live_bot(d)
            bot.onchain = oc
            bot.safety.onchain = oc
            ok = await bot._safety_gate(
                Signal(mint=MINT, symbol="FEE", strategy="momentum", confidence=0.8, reason="t")
            )
            self.assertFalse(ok)
            self.assertTrue(bot.db.is_blacklisted(MINT))

    async def test_permanent_delegate_hook_and_nontransferable_are_flagged(self):
        nonzero_pk = b"\x01" * 32
        for ext_type, body in (
            (12, nonzero_pk),               # PermanentDelegate
            (14, nonzero_pk + nonzero_pk),  # TransferHook
            (4, b""),                       # NonTransferable
            (6, b"\x02"),                   # DefaultAccountState = Frozen
        ):
            raw = _t22_mint_bytes([(ext_type, body)])
            r = await self._analyzer(raw).analyze(MINT)
            self.assertTrue(r.has_dangerous_extension, f"ext_type={ext_type} was not flagged")

    async def test_dusted_system_pda_with_empty_data_is_treated_as_graduated(self):
        # Found against live mainnet BONK PDA: 1-lamport SystemProgram account
        # returns data=["", "base64"] and used to make is_graduated() return False.
        def handler(m, u, kw):
            return FakeResp(200, {"result": {"value": {
                "owner": "11111111111111111111111111111111",
                "data": ["", "base64"],
            }}})

        oc = OnChainAnalyzer("http://rpc.invalid")
        oc.http = FakeHttp(handler)
        self.addAsyncCleanup(oc.close)
        self.assertIs(await oc.is_graduated(str(Pubkey.default())), True)


class ConfigAndBlacklistWiringTests(unittest.IsolatedAsyncioTestCase):
    def test_default_strategy_excludes_sniper(self):
        self.assertNotIn("sniper", Config().strategy)
        self.assertNotIn("multi", Config().strategy)

    def test_max_buy_sol_acts_as_a_ceiling_without_inflating_smaller_strategy_caps(self):
        with tempfile.TemporaryDirectory() as d:
            bot = MemeBot(make_config(), db_path=os.path.join(d, "cap.db"))
            # Default caps: momentum=0.03, graduation=0.04, copy_trade=0.02
            # Setting global ceiling to 0.05 must NOT raise momentum or copy_trade to 0.05
            bot.cfg.set_max_buy_sol(0.05)
            self.assertEqual(bot.cfg.momentum_max_buy_sol, 0.03)
            self.assertEqual(bot.cfg.copy_max_buy_sol, 0.02)
            self.assertLessEqual(bot.risk.calc_size(10.0, 1.0, "momentum"), 0.03)
            self.assertLessEqual(bot.risk.calc_size(10.0, 1.0, "copy_trade"), 0.02)
            self.assertLessEqual(bot.risk.calc_size(10.0, 1.0, "sniper"), 0.05)

            # Lowering global ceiling to 0.01 caps EVERY strategy at 0.01
            bot.cfg.set_max_buy_sol(0.01)
            for strat in ("momentum", "graduation", "copy_trade", "sniper"):
                self.assertAlmostEqual(bot.risk.calc_size(10.0, 1.0, strat), 0.01)
            bot.db.close()

    async def test_graduation_tracks_real_creator_not_random_token_trade_buyer(self):
        with tempfile.TemporaryDirectory() as d:
            bot = MemeBot(make_config(strategy="graduation"), db_path=os.path.join(d, "g.db"))
            pct = {"v": 90.0}

            class StubOc:
                async def get_bonding_curve_pct(self, _m):
                    return pct["v"]

            grad = GraduationStrategy(None, min_curve_pct=85, onchain=StubOc(), db=bot.db)
            bot.db.blacklist_creator("BlacklistedTrader", "not the creator")
            bot.db.blacklist_creator("BadCreator", "real rugger")

            # 1. Token created by GoodCreator, then BlacklistedTrader buys on token_trade:
            #    must NOT be blocked, and graduate candidate must record GoodCreator!
            grad.note_creator(MINT, "GoodCreator")
            await grad.evaluate_trade({
                "mint": MINT, "symbol": "GOOD", "txType": "buy",
                "traderPublicKey": "BlacklistedTrader", "vSolInBondingCurve": 108,
            })
            self.assertIn(MINT, grad.watching)
            pct["v"] = 100.0
            await grad.evaluate_trade({
                "mint": MINT, "symbol": "GOOD", "txType": "buy",
                "traderPublicKey": "RandomLastBuyer", "vSolInBondingCurve": 115,
            })
            self.assertEqual(grad._ready_to_buy[MINT]["creator"], "GoodCreator")
            self.assertEqual(grad._ready_to_buy[MINT]["traderPublicKey"], "GoodCreator")

            # 2. Token created by BadCreator IS blocked
            pct["v"] = 92.0
            await grad.evaluate_trade({
                "mint": MINT + "BAD", "symbol": "BAD", "initialBuy": 1e9,
                "traderPublicKey": "BadCreator", "vSolInBondingCurve": 110,
            })
            self.assertNotIn(MINT + "BAD", grad.watching)
            bot.db.close()

    async def test_db_creator_blacklist_blocks_sniper_graduation_and_safety_gate_but_not_copy_wallet(self):
        with tempfile.TemporaryDirectory() as d:
            bot = make_live_bot(d, strategy="multi", copy_wallets=["CopyWallet11111111111111111111111111"])
            bot.db.blacklist_creator("BadCreator111", "rugged earlier")

            # 1. Sniper blocks BadCreator111 via SQLite
            snipe_sig = bot.sniper.evaluate_new_token({
                "mint": MINT, "symbol": "RUG", "name": "RugCoin",
                "traderPublicKey": "BadCreator111", "initialBuy": 2e9,
                "vSolInBondingCurve": 35, "marketCapSol": 35, "uri": "https://ipfs.io/1",
            })
            self.assertIsNone(snipe_sig)

            # 2. _safety_gate blocks BadCreator111 for non-copy strategies
            gate_ok = await bot._safety_gate(
                Signal(mint=MINT, symbol="RUG", strategy="graduation", confidence=0.8,
                       reason="t", creator="BadCreator111")
            )
            self.assertFalse(gate_ok)

            # 3. _safety_gate does NOT treat copy_trade's copied wallet as a blacklisted creator
            bot.db.blacklist_creator("CopyWallet111", "accidental")
            copy_ok = await bot._safety_gate(
                Signal(mint=MINT, symbol="OK", strategy="copy_trade", confidence=0.8,
                       reason="t", creator="CopyWallet111")
            )
            self.assertTrue(copy_ok)

    async def test_sniper_min_dev_buy_and_safety_filters_are_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            bot = MemeBot(
                make_config(
                    strategy="sniper",
                    sniper_min_dev_buy_sol=1.5,
                    min_liquidity_usd=20_000,
                    min_token_age_sec=60,
                    require_social=True,
                ),
                db_path=os.path.join(d, "cfg.db"),
            )
            # Dev buy 1.0 SOL < 1.5 SOL -> rejected
            self.assertIsNone(bot.sniper.evaluate_new_token({
                "mint": MINT, "symbol": "S", "name": "Snipe",
                "traderPublicKey": "Dev1", "initialBuy": 1e9,
                "vSolInBondingCurve": 35, "marketCapSol": 35, "uri": "https://ipfs.io/1",
            }))
            # Dev buy 2.0 SOL, missing uri with require_social=True -> rejected
            self.assertIsNone(bot.sniper.evaluate_new_token({
                "mint": MINT + "2", "symbol": "S", "name": "Snipe",
                "traderPublicKey": "Dev1", "initialBuy": 2e9,
                "vSolInBondingCurve": 35, "marketCapSol": 35, "uri": "",
            }))

            checker = SafetyChecker(bot.cfg, onchain=helpers.FakeOnchain())
            low_liq = await checker.check(_sample_token(liquidity_usd=10_000, age_sec=120, has_socials=True))
            self.assertFalse(low_liq.passed)
            too_young = await checker.check(_sample_token(liquidity_usd=30_000, age_sec=15, has_socials=True))
            self.assertFalse(too_young.passed)
            no_social = await checker.check(_sample_token(liquidity_usd=30_000, age_sec=120, has_socials=False))
            self.assertFalse(no_social.passed)
            good = await checker.check(_sample_token(liquidity_usd=30_000, age_sec=120, has_socials=True))
            self.assertTrue(good.passed)
            bot.db.close()


class TelegramUIFixesTests(unittest.IsolatedAsyncioTestCase):
    async def test_momentum_can_be_toggled_off_and_back_on_and_settings_sync(self):
        with tempfile.TemporaryDirectory() as d:
            bot = MemeBot(
                make_config(strategy="momentum", telegram_bot_token="T", telegram_chat_id="123"),
                db_path=os.path.join(d, "tg.db"),
            )
            bot.notify = helpers.FakeNotify()
            bot.notify.enabled = True
            bot.notify.send_with_keyboard = lambda *a, **k: 42
            bot.notify.edit_message = lambda *a, **k: None
            bot.notify.answer_callback = lambda *a, **k: None

            _txt, kb = bot.tg_ui._render_strategies()
            self.assertEqual(kb[0][0]["text"], "Disable Momentum")

            bot.tg_ui._toggle_strategy("momentum")
            self.assertNotIn("momentum", bot.strategies_enabled)
            bot.tg_ui._toggle_strategy("momentum")
            self.assertIn("momentum", bot.strategies_enabled)

            # Max Buy setting updates global ceiling without inflating smaller strategy caps
            await bot.tg_ui.handle_event({
                "type": "callback", "chat_id": "123", "callback_id": "c1",
                "message_id": 42, "data": "sv_mb_0.01",
            })
            self.assertEqual(bot.cfg.max_buy_sol, 0.01)
            self.assertEqual(bot.cfg.momentum_max_buy_sol, 0.03)
            self.assertAlmostEqual(bot.risk.calc_size(10.0, 1.0, "momentum"), 0.01)

            # Home screen renders asynchronously without error
            await bot.tg_ui.handle_event({
                "type": "command", "chat_id": "123", "cmd": "/start", "args": "",
            })

            # Manual sell routes through _spawn_sell and clears backoff
            bot.risk.open(MINT, "TKN", 0.001, 0.00001, 1000, 0.03, "momentum")
            bot._sell_backoff[MINT] = (time.time() + 300, False)
            spawned = []
            bot._spawn_sell = lambda m, pct, r: spawned.append((m, pct, r))
            await bot.tg_ui.handle_event({
                "type": "callback", "chat_id": "123", "callback_id": "c2",
                "message_id": 42, "data": f"sell_{MINT[:8]}_100",
            })
            self.assertNotIn(MINT, bot._sell_backoff)
            self.assertEqual(spawned, [(MINT, 100, "manual_telegram")])
            bot.db.close()


class WalletPollerAndRpcClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_parse_wallet_tx_handles_null_ui_amount_and_v0_loaded_addresses(self):
        with tempfile.TemporaryDirectory() as d:
            bot = MemeBot(
                make_config(strategy="copy_trade", copy_wallets=[OWNER]),
                db_path=os.path.join(d, "w.db"),
            )
            bot._on_account_trade = mock.AsyncMock()

            # Wallet is in loadedAddresses.writable (index 1) and uiAmount is None
            tx_v0 = {
                "transaction": {"message": {"accountKeys": ["StaticKey0"]}},
                "meta": {
                    "err": None,
                    "fee": 5000,
                    "loadedAddresses": {"writable": [OWNER], "readonly": []},
                    "preBalances": [1_000_000_000, 5_000_000_000],
                    "postBalances": [1_000_000_000, 4_000_000_000],
                    "preTokenBalances": [],
                    "postTokenBalances": [{
                        "owner": OWNER,
                        "mint": MINT,
                        "uiTokenAmount": {"uiAmount": None, "amount": "250000000", "decimals": 6},
                    }],
                },
            }
            await bot._parse_wallet_tx(OWNER, tx_v0, "sig_v0")
            bot._on_account_trade.assert_called_once()
            ev = bot._on_account_trade.call_args[0][0]
            self.assertEqual(ev["txType"], "buy")
            self.assertAlmostEqual(ev["newTokenBalance"], 250.0)
            bot.db.close()

    def test_lightweight_rpc_client_reads_sol_and_token_balances(self):
        class SyncFakeHttp:
            def post(self, url, json=None):
                method = json["method"]
                if method == "getBalance":
                    return FakeResp(200, {"result": {"value": 2_500_000_000}})
                if method == "getTokenAccountsByOwner":
                    return FakeResp(200, {"result": {"value": [{
                        "account": {"data": {"parsed": {"info": {
                            "tokenAmount": {"amount": "7500000", "decimals": 6, "uiAmount": 7.5}
                        }}}}
                    }]}})
                return FakeResp(200, {"error": "unknown"})

            def close(self):
                pass

        rpc = _RpcClient.__new__(_RpcClient)
        rpc.rpc_url = "http://rpc.invalid"
        rpc.http = SyncFakeHttp()

        w = Wallet.__new__(Wallet)
        w.client = rpc
        w._fallback_client = None
        w.pubkey = str(Keypair().pubkey())
        w._cached_balance = 0.0

        self.assertAlmostEqual(w.get_sol_balance(), 2.5)
        self.assertEqual(w.get_token_amount(str(Pubkey.default())), (7.5, 7_500_000, 6))
        w.close()

    def test_peak_price_sqlite_writes_are_throttled(self):
        with tempfile.TemporaryDirectory() as d:
            bot = MemeBot(make_config(), db_path=os.path.join(d, "p.db"))
            bot.risk.open(MINT, "TKN", 1.0, 0.01, 1000, 0.03, "momentum")
            with mock.patch.object(bot.db, "update_position", wraps=bot.db.update_position) as spy:
                bot.risk.check_exits(MINT, 1.002)  # +0.2% -> in-memory peak updated, DB skipped
                self.assertEqual(spy.call_count, 0)
                bot.risk.check_exits(MINT, 1.02)   # +2.0% -> persisted
                self.assertEqual(spy.call_count, 1)
            bot.db.close()


if __name__ == "__main__":
    unittest.main()
