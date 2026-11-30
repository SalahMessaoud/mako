"""On-chain token analysis — reads Solana state directly via RPC (free).

Checks:
- Mint authority (can they mint more tokens?)
- Freeze authority (can they freeze your tokens?)
- Top holder concentration
- LP token lock/burn status
- Bonding curve exact percentage
- Creator wallet history (multiple rugs?)
"""

import struct
import logging
import time
import base64
import httpx
from dataclasses import dataclass

log = logging.getLogger(__name__)

# ── Solana Program IDs ────────────────────────────────────────
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_BONDING_SEED = b"bonding-curve"


class RpcUnavailable(Exception):
    """No RPC gave a usable answer — the on-chain state is UNKNOWN.

    Distinct from "the account does not exist", which is a real answer.
    """


@dataclass
class BondingCurveState:
    """Full bonding curve state for momentum evaluation."""
    virtual_sol: float = 0       # in SOL
    real_sol: float = 0          # in SOL
    virtual_tokens: float = 0    # raw token units
    real_tokens: float = 0       # raw token units
    complete: bool = False
    pct: float = 0               # 0-100


@dataclass
class OnChainResult:
    """Results of on-chain token analysis."""
    mint_authority_revoked: bool = False
    freeze_authority_revoked: bool = False
    supply: float = 0
    decimals: int = 0
    top_holder_pct: float = 0
    top_5_holder_pct: float = 0
    holder_count: int = 0
    lp_burned: bool = False
    lp_locked: bool = False
    creator_token_count: int = 0
    bonding_curve_pct: float = 0
    bonding_curve_sol: float = 0
    is_pump_token: bool = False
    is_token_2022: bool = False
    has_dangerous_extension: bool = False
    warnings: list = None
    score: int = 0  # 0-100
    # Which reads actually succeeded. A False here means the matching fields
    # still hold their defaults and say NOTHING about the token.
    mint_read_ok: bool = False
    holders_read_ok: bool = False
    creator_read_ok: bool = False

    @property
    def verified(self) -> bool:
        """True when the safety-critical reads (mint + holders) succeeded."""
        return self.mint_read_ok and self.holders_read_ok

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


class OnChainAnalyzer:
    """Reads on-chain data via Solana RPC. Fully async — never blocks the event loop."""

    def __init__(self, rpc_url: str, fallback_rpc_url: str = ""):
        self.rpc_url = rpc_url
        self.fallback_rpc_url = fallback_rpc_url
        self.http = httpx.AsyncClient(timeout=10)
        self._cache: dict[str, tuple[float, OnChainResult]] = {}
        self._cache_ttl = 30  # seconds
        self._curve_cache: dict[str, tuple[float, BondingCurveState]] = {}
        self._curve_cache_ttl = 5  # seconds — tight for price monitoring

    async def analyze(self, mint: str, creator: str = "") -> OnChainResult:
        """Full on-chain analysis of a token. Cached for 30 seconds."""
        # Check cache
        if mint in self._cache:
            ts, result = self._cache[mint]
            if time.time() - ts < self._cache_ttl:
                return result

        result = OnChainResult()

        try:
            # 1. Mint account data (authority, supply, decimals)
            await self._check_mint_account(mint, result)

            # 2. Top holders
            await self._check_holders(mint, result)

            # 3. Bonding curve state (pump.fun tokens)
            await self._check_bonding_curve(mint, result)

            # 4. Creator history (if provided)
            if creator:
                await self._check_creator(creator, result)

            # Calculate score
            result.score = self._calculate_score(result)

        except Exception as e:
            log.warning(f"On-chain analysis error for {mint[:8]}: {e}")
            result.warnings.append(f"Analysis error: {str(e)[:50]}")

        # Only cache complete results — a failed read must be retried, not
        # served again for 30 seconds as if it were real data.
        if result.verified:
            self._cache[mint] = (time.time(), result)
        # Evict stale analysis cache entries
        if len(self._cache) > 500:
            cutoff = time.time() - self._cache_ttl * 3
            self._cache = {k: v for k, v in self._cache.items() if v[0] > cutoff}
        return result

    async def get_account_sol_balance(self, pubkey: str) -> float | None:
        """Get SOL balance of a wallet address. Returns SOL or None on error."""
        try:
            resp = await self.http.post(self.rpc_url, json={
                "jsonrpc": "2.0", "id": 1,
                "method": "getBalance",
                "params": [pubkey, {"commitment": "confirmed"}],
            })
            data = resp.json()
            value = data.get("result", {}).get("value")
            if value is not None:
                return value / 1e9  # lamports → SOL
            return None
        except Exception as e:
            log.debug(f"  getBalance error for {pubkey[:12]}...: {e}")
            return None

    async def get_bonding_curve_pct(self, mint: str) -> float:
        """Quick bonding curve check — returns percentage (0-100)."""
        try:
            result = OnChainResult()
            await self._check_bonding_curve(mint, result)
            return result.bonding_curve_pct
        except Exception:
            return 0.0

    async def get_bonding_curve_state(self, mint: str) -> BondingCurveState | None:
        """Read full bonding curve state for momentum evaluation + price monitoring.

        Single RPC call — returns virtual/real reserves, complete flag, and pct.
        Cached for 5 seconds to avoid excessive RPC calls during position monitoring.
        Returns None if not a pump.fun token or on error.
        """
        # Check cache
        if mint in self._curve_cache:
            ts, cached = self._curve_cache[mint]
            if time.time() - ts < self._curve_cache_ttl:
                return cached

        try:
            from solders.pubkey import Pubkey
            mint_pk = Pubkey.from_string(mint)
            pump_pk = Pubkey.from_string(PUMP_PROGRAM)
            pda, _bump = Pubkey.find_program_address(
                [PUMP_BONDING_SEED, bytes(mint_pk)], pump_pk
            )
            info = await self._get_account_info(str(pda))
            if not info:
                return None

            data = info.get("data", [])
            if not data:
                return None

            raw = base64.b64decode(data[0])
            if len(raw) < 49:
                return None

            v_tokens = struct.unpack_from("<Q", raw, 8)[0]
            v_sol = struct.unpack_from("<Q", raw, 16)[0]
            r_tokens = struct.unpack_from("<Q", raw, 24)[0]
            r_sol = struct.unpack_from("<Q", raw, 32)[0]
            complete = bool(raw[48]) if len(raw) > 48 else False

            GRADUATION_SOL = 85.0
            sol_in_curve = r_sol / 1e9
            pct = min((sol_in_curve / GRADUATION_SOL) * 100, 100.0)
            if complete:
                pct = 100.0

            result = BondingCurveState(
                virtual_sol=v_sol / 1e9,
                real_sol=sol_in_curve,
                virtual_tokens=v_tokens,
                real_tokens=r_tokens,
                complete=complete,
                pct=pct,
            )
            self._curve_cache[mint] = (time.time(), result)
            # Evict stale entries periodically
            if len(self._curve_cache) > 200:
                cutoff = time.time() - self._curve_cache_ttl * 3
                self._curve_cache = {
                    k: v for k, v in self._curve_cache.items() if v[0] > cutoff
                }
            return result
        except ImportError:
            return None
        except Exception as e:
            log.debug(f"Bonding curve state error for {mint[:8]}: {e}")
            return None

    async def is_graduated(self, mint: str) -> bool | None:
        """Check if a pump.fun token has graduated (bonding curve complete).

        Returns True/False when the chain answered, None when the RPC failed.
        None must never be treated as "graduated": doing so would suspend the
        stop-loss and route sells to the wrong venue on a mere rate limit.
        """
        try:
            from solders.pubkey import Pubkey
            mint_pk = Pubkey.from_string(mint)
            pump_pk = Pubkey.from_string(PUMP_PROGRAM)

            pda, _bump = Pubkey.find_program_address(
                [PUMP_BONDING_SEED, bytes(mint_pk)], pump_pk
            )

            info = await self._get_account_info_strict(str(pda))
            if not info:
                return True   # RPC answered: no bonding curve account

            owner = info.get("owner")
            if owner and owner != PUMP_PROGRAM:
                return True   # Dusted / non-pump account at PDA — not on bonding curve

            data = info.get("data", [])
            if not data or not data[0]:
                return True

            raw = base64.b64decode(data[0])
            if len(raw) > 48:
                complete = raw[48]
                return bool(complete)
            return True
        except RpcUnavailable:
            log.debug(f"is_graduated: RPC unavailable for {mint[:8]}")
            return None
        except Exception as e:
            log.debug(f"is_graduated check error for {mint[:8]}: {e}")
            return None

    # Signatures fetched per count. The count saturates at this value, so it
    # must be well above the thresholds it is compared with.
    TX_COUNT_LIMIT = 300

    async def get_recent_tx_count(self, mint: str, seconds: int = 300) -> int:
        """Count transactions on a token's bonding curve PDA in the last
        `seconds` (saturates at TX_COUNT_LIMIT)."""
        try:
            from solders.pubkey import Pubkey
            mint_pk = Pubkey.from_string(mint)
            pump_pk = Pubkey.from_string(PUMP_PROGRAM)
            pda, _ = Pubkey.find_program_address(
                [PUMP_BONDING_SEED, bytes(mint_pk)], pump_pk
            )
            result = await self._rpc_call("getSignaturesForAddress", [
                str(pda), {"limit": self.TX_COUNT_LIMIT, "commitment": "confirmed"}
            ])
            if not result:
                return 0
            cutoff = time.time() - seconds
            return sum(1 for s in result if (s.get("blockTime") or 0) > cutoff)
        except Exception as e:
            log.debug(f"get_recent_tx_count error for {mint[:8]}: {e}")
            return 0

    async def get_bonding_curve_states_batch(
        self, mints: list[str], bypass_cache: bool = False
    ) -> dict[str, BondingCurveState]:
        """Batch version — fetch all bonding curve states via getMultipleAccounts (chunked <=100)."""
        try:
            from solders.pubkey import Pubkey
            pump_pk = Pubkey.from_string(PUMP_PROGRAM)

            # Derive PDAs and check cache
            result_map = {}
            uncached_pdas = []
            uncached_mints = []

            for mint in dict.fromkeys(mints):
                if not bypass_cache and mint in self._curve_cache:
                    ts, cached = self._curve_cache[mint]
                    if time.time() - ts < self._curve_cache_ttl:
                        result_map[mint] = cached
                        continue

                try:
                    mint_pk = Pubkey.from_string(mint)
                    pda, _ = Pubkey.find_program_address(
                        [PUMP_BONDING_SEED, bytes(mint_pk)], pump_pk
                    )
                    uncached_pdas.append(str(pda))
                    uncached_mints.append(mint)
                except Exception:
                    continue

            if not uncached_pdas:
                return result_map

            # Solana getMultipleAccounts accepts at most 100 pubkeys per call
            now = time.time()
            for start in range(0, len(uncached_pdas), 100):
                pda_chunk = uncached_pdas[start : start + 100]
                mint_chunk = uncached_mints[start : start + 100]
                rpc_result = await self._rpc_call("getMultipleAccounts", [
                    pda_chunk,
                    {"encoding": "base64", "commitment": "confirmed"},
                ])
                if not rpc_result or "value" not in rpc_result:
                    continue

                for i, account in enumerate(rpc_result["value"]):
                    mint = mint_chunk[i]
                    if not account:
                        continue

                    data = account.get("data", [])
                    if not data or not data[0]:
                        continue

                    try:
                        raw = base64.b64decode(data[0])
                        if len(raw) < 49:
                            continue

                        v_tokens = struct.unpack_from("<Q", raw, 8)[0]
                        v_sol = struct.unpack_from("<Q", raw, 16)[0]
                        r_tokens = struct.unpack_from("<Q", raw, 24)[0]
                        r_sol = struct.unpack_from("<Q", raw, 32)[0]
                        complete = bool(raw[48]) if len(raw) > 48 else False

                        GRADUATION_SOL = 85.0
                        sol_in_curve = r_sol / 1e9
                        pct = min((sol_in_curve / GRADUATION_SOL) * 100, 100.0)
                        if complete:
                            pct = 100.0

                        state = BondingCurveState(
                            virtual_sol=v_sol / 1e9,
                            real_sol=sol_in_curve,
                            virtual_tokens=v_tokens,
                            real_tokens=r_tokens,
                            complete=complete,
                            pct=pct,
                        )
                        result_map[mint] = state
                        self._curve_cache[mint] = (now, state)
                    except Exception:
                        continue

            # Evict stale cache entries
            if len(self._curve_cache) > 200:
                cutoff = now - self._curve_cache_ttl * 3
                self._curve_cache = {
                    k: v for k, v in self._curve_cache.items() if v[0] > cutoff
                }

            return result_map
        except ImportError:
            return {}
        except Exception as e:
            log.debug(f"Batch bonding curve error: {e}")
            return {}

    async def get_token_decimals(self, mint: str) -> int | None:
        """Read token decimals from the mint account. None if unreadable.

        Never guess: a wrong decimals value scales a sell amount by 10^n.
        """
        try:
            result = OnChainResult()
            await self._check_mint_account(mint, result)
            return result.decimals if result.mint_read_ok else None
        except Exception:
            return None

    # ── RPC Helpers ───────────────────────────────────────────

    async def _rpc_call_strict(self, method: str, params: list):
        """RPC call that raises RpcUnavailable instead of returning None.

        A None return therefore always means the chain said "nothing there".
        """
        for url in [self.rpc_url, self.fallback_rpc_url]:
            if not url:
                continue
            try:
                resp = await self.http.post(url, json={
                    "jsonrpc": "2.0", "id": 1,
                    "method": method, "params": params,
                })
                data = resp.json()
                if "error" in data:
                    log.debug(f"RPC error ({method}): {data['error']}")
                    continue  # try the fallback
                if "result" not in data:
                    continue
                return data["result"]
            except Exception as e:
                log.debug(f"RPC call failed ({url[:30]}...): {type(e).__name__}")
                continue
        raise RpcUnavailable(method)

    async def _rpc_call(self, method: str, params: list) -> dict | None:
        """Lenient RPC call: None on failure. Use only where a miss is harmless."""
        try:
            return await self._rpc_call_strict(method, params)
        except RpcUnavailable:
            return None

    async def _get_account_info_strict(self, address: str,
                                       encoding: str = "base64") -> dict | None:
        """Account info, or None if the account does not exist.

        Raises RpcUnavailable when the RPC could not answer.
        """
        result = await self._rpc_call_strict("getAccountInfo", [
            address, {"encoding": encoding, "commitment": "confirmed"}
        ])
        if result and result.get("value"):
            return result["value"]
        return None

    async def _get_account_info(self, address: str, encoding: str = "base64") -> dict | None:
        try:
            return await self._get_account_info_strict(address, encoding)
        except RpcUnavailable:
            return None

    # ── Mint Account Analysis ─────────────────────────────────

    # SPL Token-2022 ExtensionType discriminants (u16 LE in TLV stream at byte 166+)
    _EXT_TRANSFER_FEE_CONFIG = 1
    _EXT_CONFIDENTIAL_TRANSFER_MINT = 2
    _EXT_NON_TRANSFERABLE = 4
    _EXT_DEFAULT_ACCOUNT_STATE = 6
    _EXT_PERMANENT_DELEGATE = 12
    _EXT_TRANSFER_HOOK = 14
    _EXT_PAUSABLE_CONFIG = 26

    def _check_token_2022_extensions(self, raw: bytes, result: OnChainResult):
        """Inspect SPL Token-2022 TLV extensions after the 165-byte base Mint/Account padding."""
        if len(raw) <= 82:
            return
        if len(raw) < 166 or raw[165] != 1:  # AccountType::Mint == 1
            result.has_dangerous_extension = True
            result.warnings.append("Malformed Token-2022 mint extension header")
            return

        offset = 166
        while offset + 4 <= len(raw):
            ext_type, ext_len = struct.unpack_from("<HH", raw, offset)
            offset += 4
            if ext_type == 0:
                break  # Uninitialized padding
            if offset + ext_len > len(raw):
                result.has_dangerous_extension = True
                result.warnings.append("Truncated Token-2022 extension data")
                break
            body = raw[offset : offset + ext_len]
            offset += ext_len

            if ext_type == self._EXT_TRANSFER_FEE_CONFIG:
                older_bps = struct.unpack_from("<H", body, 88)[0] if len(body) >= 90 else 10_000
                newer_bps = struct.unpack_from("<H", body, 106)[0] if len(body) >= 108 else 10_000
                has_fee_auth = any(body[:32]) if len(body) >= 32 else True
                bps = max(older_bps, newer_bps)
                if bps > 0 or has_fee_auth:
                    result.has_dangerous_extension = True
                    result.warnings.append(
                        f"Token-2022 TransferFee ({bps / 100:.2f}%, mutable={has_fee_auth})"
                    )
            elif ext_type == self._EXT_CONFIDENTIAL_TRANSFER_MINT:
                result.has_dangerous_extension = True
                result.warnings.append("Token-2022 ConfidentialTransferMint active")
            elif ext_type == self._EXT_NON_TRANSFERABLE:
                result.has_dangerous_extension = True
                result.warnings.append("Token-2022 NonTransferable — cannot sell")
            elif ext_type == self._EXT_DEFAULT_ACCOUNT_STATE:
                state_val = body[0] if body else 2
                if state_val == 2:  # AccountState::Frozen
                    result.has_dangerous_extension = True
                    result.warnings.append("Token-2022 DefaultAccountState is Frozen")
            elif ext_type == self._EXT_PERMANENT_DELEGATE:
                if len(body) < 32 or any(body[:32]):
                    result.has_dangerous_extension = True
                    result.warnings.append("Token-2022 PermanentDelegate active — can seize tokens")
            elif ext_type == self._EXT_TRANSFER_HOOK:
                # authority[0..32] + program_id[32..64]
                if len(body) < 64 or any(body[:64]):
                    result.has_dangerous_extension = True
                    result.warnings.append("Token-2022 TransferHook active — honeypot risk")
            elif ext_type == self._EXT_PAUSABLE_CONFIG:
                if len(body) < 33 or any(body[:32]) or body[32] != 0:
                    result.has_dangerous_extension = True
                    result.warnings.append("Token-2022 Pausable extension active")

    async def _check_mint_account(self, mint: str, result: OnChainResult):
        """Read mint account to check authorities, supply, and Token-2022 extensions."""
        try:
            info = await self._get_account_info_strict(mint)
        except RpcUnavailable:
            result.warnings.append("Could not read mint account (RPC unavailable)")
            return
        if not info:
            result.warnings.append("Mint account not found")
            return

        owner = info.get("owner", "")
        if owner == TOKEN_2022:
            result.is_token_2022 = True

        data = info.get("data", [])
        if not data or len(data) < 2:
            return

        try:
            raw = base64.b64decode(data[0])
            if len(raw) < 82:
                return

            mint_auth_option = struct.unpack_from("<I", raw, 0)[0]
            supply = struct.unpack_from("<Q", raw, 36)[0]
            decimals = raw[44]
            freeze_auth_option = struct.unpack_from("<I", raw, 46)[0]

            result.decimals = decimals
            result.supply = supply / (10 ** decimals)

            result.mint_authority_revoked = (mint_auth_option == 0)
            if not result.mint_authority_revoked:
                result.warnings.append("Mint authority NOT revoked — can mint more tokens")

            result.freeze_authority_revoked = (freeze_auth_option == 0)
            if not result.freeze_authority_revoked:
                result.warnings.append("Freeze authority active — can freeze your tokens")

            if result.is_token_2022 or len(raw) > 82:
                self._check_token_2022_extensions(raw, result)

            result.mint_read_ok = True

        except Exception as e:
            log.debug(f"Mint parse error: {e}")
            result.warnings.append("Could not parse mint data")

    # ── Holder Analysis ───────────────────────────────────────

    async def _check_holders(self, mint: str, result: OnChainResult):
        """Get top token holders and concentration.

        Excludes the pump.fun bonding curve from holder calculations,
        since it holds unsold supply and isn't a real whale.
        """
        resp = await self._rpc_call("getTokenLargestAccounts", [
            mint, {"commitment": "confirmed"}
        ])
        if not resp or "value" not in resp:
            result.warnings.append("Could not fetch holder data")
            return

        result.holders_read_ok = True
        accounts = resp["value"]
        if not accounts:
            return

        sorted_accts = sorted(
            accounts,
            key=lambda a: float(a.get("uiAmount", 0) or 0),
            reverse=True
        )

        # Exclude bonding curve: derive PDA, check if top holder is owned by it
        curve_pda_str = ""
        try:
            from solders.pubkey import Pubkey
            mint_pk = Pubkey.from_string(mint)
            pump_pk = Pubkey.from_string(PUMP_PROGRAM)
            pda, _ = Pubkey.find_program_address(
                [PUMP_BONDING_SEED, bytes(mint_pk)], pump_pk
            )
            curve_pda_str = str(pda)
        except Exception:
            pass

        curve_account = None
        if curve_pda_str and sorted_accts:
            # Only check the top holder (bonding curve is always #1 during bonding phase)
            top_addr = sorted_accts[0].get("address", "")
            try:
                info = await self._rpc_call("getAccountInfo", [
                    top_addr, {"encoding": "jsonParsed", "commitment": "confirmed"}
                ])
                if info and info.get("value"):
                    data = info["value"].get("data", {})
                    if isinstance(data, dict):
                        owner = data.get("parsed", {}).get("info", {}).get("owner", "")
                        if owner == curve_pda_str:
                            curve_account = top_addr
            except Exception:
                pass

        # Filter out bonding curve and recalculate
        if curve_account:
            filtered = [a for a in sorted_accts if a.get("address") != curve_account]
            circulating = sum(float(a.get("uiAmount", 0) or 0) for a in filtered)
        else:
            filtered = sorted_accts
            circulating = sum(float(a.get("uiAmount", 0) or 0) for a in filtered)

        if circulating <= 0:
            return

        result.holder_count = len([a for a in filtered if float(a.get("uiAmount", 0) or 0) > 0])

        if filtered:
            top1 = float(filtered[0].get("uiAmount", 0) or 0)
            result.top_holder_pct = (top1 / circulating * 100) if circulating > 0 else 0

        top5_sum = sum(
            float(a.get("uiAmount", 0) or 0)
            for a in filtered[:5]
        )
        result.top_5_holder_pct = (top5_sum / circulating * 100) if circulating > 0 else 0

        if result.top_holder_pct > 50:
            result.warnings.append(f"Top holder owns {result.top_holder_pct:.1f}% — high concentration")
        elif result.top_holder_pct > 25:
            result.warnings.append(f"Top holder owns {result.top_holder_pct:.1f}%")

        if result.top_5_holder_pct > 80:
            result.warnings.append(f"Top 5 hold {result.top_5_holder_pct:.1f}% — whale risk")

    # ── Bonding Curve (Pump.fun) ──────────────────────────────

    async def _check_bonding_curve(self, mint: str, result: OnChainResult):
        """Read pump.fun bonding curve state directly."""
        try:
            from solders.pubkey import Pubkey
            mint_pk = Pubkey.from_string(mint)
            pump_pk = Pubkey.from_string(PUMP_PROGRAM)

            pda, _bump = Pubkey.find_program_address(
                [PUMP_BONDING_SEED, bytes(mint_pk)], pump_pk
            )

            info = await self._get_account_info(str(pda))
            if not info:
                return

            data = info.get("data", [])
            if not data:
                return

            raw = base64.b64decode(data[0])
            result.is_pump_token = True

            if len(raw) >= 49:
                v_tokens = struct.unpack_from("<Q", raw, 8)[0]
                v_sol = struct.unpack_from("<Q", raw, 16)[0]
                r_tokens = struct.unpack_from("<Q", raw, 24)[0]
                r_sol = struct.unpack_from("<Q", raw, 32)[0]
                complete = raw[48] if len(raw) > 48 else 0

                sol_in_curve = r_sol / 1e9
                result.bonding_curve_sol = sol_in_curve

                GRADUATION_SOL = 85.0
                result.bonding_curve_pct = min(
                    (sol_in_curve / GRADUATION_SOL) * 100, 100.0
                )

                if complete:
                    result.bonding_curve_pct = 100.0

                log.debug(
                    f"Bonding curve {mint[:8]}: {sol_in_curve:.2f} SOL "
                    f"({result.bonding_curve_pct:.1f}%) "
                    f"complete={bool(complete)}"
                )

        except ImportError:
            log.debug("solders not available for PDA derivation")
        except Exception as e:
            log.debug(f"Bonding curve check error: {e}")

    # ── Creator Analysis ──────────────────────────────────────

    async def _check_creator(self, creator: str, result: OnChainResult):
        """Check how many tokens this creator has launched (rug indicator)."""
        try:
            resp = await self._rpc_call("getSignaturesForAddress", [
                creator, {"limit": 100, "commitment": "confirmed"}
            ])
            if resp is not None:
                result.creator_read_ok = True
                result.creator_token_count = len(resp)
                if len(resp) >= 50:
                    result.warnings.append(
                        f"Creator has {len(resp)}+ recent txs — possible serial deployer"
                    )
                elif len(resp) >= 20:
                    result.warnings.append(
                        f"Creator has {len(resp)} recent txs — active deployer"
                    )
        except Exception as e:
            log.debug(f"Creator check error: {e}")

    # ── Score Calculation ─────────────────────────────────────

    def _calculate_score(self, r: OnChainResult) -> int:
        """Calculate overall safety score from on-chain data."""
        score = 50  # baseline

        if r.mint_authority_revoked:
            score += 20
        else:
            score -= 25

        if r.freeze_authority_revoked:
            score += 10
        else:
            score -= 15

        if r.has_dangerous_extension:
            score -= 40

        if r.top_holder_pct < 10:
            score += 15
        elif r.top_holder_pct < 25:
            score += 5
        elif r.top_holder_pct > 50:
            score -= 20
        elif r.top_holder_pct > 30:
            score -= 10

        if r.is_pump_token:
            if r.bonding_curve_pct >= 95:
                score += 10
            elif r.bonding_curve_pct >= 70:
                score += 5

        if r.creator_token_count >= 50:
            score -= 15
        elif r.creator_token_count >= 20:
            score -= 5

        return max(min(score, 100), 0)

    async def close(self):
        await self.http.aclose()
