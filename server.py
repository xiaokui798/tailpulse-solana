"""TailPulse — Solana Long-Tail Pool Momentum, On-Chain Risk Audit & Blinks Backend.

Pure Python 3.12 stdlib HTTP server (zero external dependencies, ~18MB RAM).
Dual-mode market data: CoinGecko Analyst Pro API when COINGECKO_API_KEY is set,
seamless fallback to GeckoTerminal public Solana API.
Direct Solana Mainnet RPC for Mint/Freeze Authority, Token-2022 extensions,
Top-10 holder concentration, Wallet SPL portfolio scanning, and real Memo Blinks.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import statistics
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
STATIC_DIR = ROOT_DIR / "static"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


load_dotenv(ROOT_DIR / ".env")

HOST = os.getenv("TAILPULSE_HOST", "0.0.0.0")
PORT = int(os.getenv("TAILPULSE_PORT", "8080"))
COINGECKO_API_KEY = os.getenv("COINGECKO_API_KEY", "").strip()
COINGECKO_API_TIER = os.getenv("COINGECKO_API_TIER", "pro").strip().lower()
SOLANA_RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com").strip()
SOLANA_RPC_FALLBACKS = [
    u for u in (
        SOLANA_RPC_URL,
        os.getenv("SOLANA_RPC_FALLBACK", "https://solana-rpc.publicnode.com").strip(),
    ) if u
]
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")

SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
MEMO_PROGRAM_ID = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
SOLANA_MAINNET_CAIP2 = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_MAP = {c: i for i, c in enumerate(B58_ALPHABET)}

SAMPLE_WALLETS = [
    {"label": "Sample Active Wallet #1 (Toly)", "address": "toly.sol" if False else "86xCnPeV69n6t3DnyGvkKobf9FdN2H9oiVDdaMpo2MMY"},
    {"label": "Sample Active Wallet #2 (Treasury)", "address": "vines1vzrYbzLMRdu58ou5XTby4qAqVRLmqo36zEGkz"},
]

ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">'
    '<rect width="256" height="256" rx="28" fill="#111827"/>'
    '<path d="M36 168 L84 168 L108 92 L140 184 L168 116 L192 140 L220 140" '
    'fill="none" stroke="#10B981" stroke-width="16" stroke-linecap="round" stroke-linejoin="round"/>'
    '<text x="36" y="64" fill="#F9FAFB" font-family="system-ui,sans-serif" font-size="30" font-weight="700">TailPulse</text>'
    '<text x="36" y="226" fill="#9CA3AF" font-family="system-ui,sans-serif" font-size="18">Solana Long-Tail Risk Terminal</text>'
    "</svg>"
).encode("utf-8")

# Simple thread-safe TTL cache + RPC pacing
_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()
_RPC_LOCK = threading.Lock()
_LAST_RPC_AT = 0.0


def cache_get(key: str) -> Any | None:
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        exp, val = hit
        if time.time() > exp:
            _CACHE.pop(key, None)
            return None
        return val


def cache_set(key: str, val: Any, ttl: float) -> Any:
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, val)
    return val


def is_valid_pubkey(addr: str) -> bool:
    return bool(addr and BASE58_RE.match(addr))


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + B58_MAP[ch]
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = 0
    for ch in s:
        if ch == "1":
            pad += 1
        else:
            break
    return b"\x00" * pad + raw


def compact_u16(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def build_memo_tx_base64(payer_b58: str, blockhash_b58: str, memo_text: str) -> str:
    """Build an unsigned Solana Legacy Transaction containing a single Memo v2 instruction."""
    payer = b58decode(payer_b58)
    memo_prog = b58decode(MEMO_PROGRAM_ID)
    blockhash = b58decode(blockhash_b58)
    if len(payer) != 32 or len(memo_prog) != 32 or len(blockhash) != 32:
        raise ValueError("invalid 32-byte key or blockhash")
    memo_bytes = memo_text.encode("utf-8")[:280]
    # Message header: 1 required sig, 0 readonly signed, 1 readonly unsigned (Memo program)
    msg = bytearray([1, 0, 1])
    msg += compact_u16(2) + payer + memo_prog
    msg += blockhash
    # 1 instruction: program_id_index=1, accounts=[0] (payer as signer), data=memo_bytes
    msg += compact_u16(1)
    msg += bytes([1]) + compact_u16(1) + bytes([0]) + compact_u16(len(memo_bytes)) + memo_bytes
    # Transaction: 1 empty 64-byte signature slot + message
    tx = compact_u16(1) + (b"\x00" * 64) + bytes(msg)
    return base64.b64encode(tx).decode("ascii")


def http_json(url: str, data: dict | None = None, headers: dict[str, str] | None = None, timeout: float = 15.0) -> Any:
    hdrs = {"accept": "application/json", "user-agent": "TailPulse/1.0"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["content-type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def onchain_get(path: str) -> tuple[str, Any]:
    """Dual-mode CoinGecko Pro Onchain API -> GeckoTerminal public API fallback."""
    if COINGECKO_API_KEY and COINGECKO_API_TIER == "pro":
        url = f"https://pro-api.coingecko.com/api/v3/onchain{path}"
        try:
            return "coingecko_pro", http_json(url, headers={"x-cg-pro-api-key": COINGECKO_API_KEY})
        except Exception:
            pass
    if COINGECKO_API_KEY and COINGECKO_API_TIER == "demo":
        url = f"https://api.coingecko.com/api/v3/onchain{path}"
        try:
            return "coingecko_demo", http_json(url, headers={"x-cg-demo-api-key": COINGECKO_API_KEY})
        except Exception:
            pass
    url = f"https://api.geckoterminal.com/api/v2{path}"
    return "geckoterminal_public", http_json(url)


def get_sol_price_usd() -> tuple[str, float]:
    """Fetch live SOL/USD price directly from CoinGecko v3 simple/price API."""
    ck = "cg:sol_usd"
    hit = cache_get(ck)
    if hit is not None:
        return hit
    try:
        if COINGECKO_API_KEY and COINGECKO_API_TIER == "pro":
            raw = http_json(
                "https://pro-api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
                headers={"x-cg-pro-api-key": COINGECKO_API_KEY},
                timeout=10.0,
            )
            src = "coingecko_pro"
        else:
            hdrs = {"x-cg-demo-api-key": COINGECKO_API_KEY} if COINGECKO_API_KEY else None
            raw = http_json(
                "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd",
                headers=hdrs,
                timeout=10.0,
            )
            src = "coingecko_v3"
        price = to_float((raw.get("solana") or {}).get("usd"))
        if price > 0:
            return cache_set(ck, (src, price), 120.0)
    except Exception:
        pass
    return "unavailable", 0.0


_LARGEST_COOLDOWN_UNTIL = 0.0


def solana_rpc(method: str, params: list[Any]) -> Any:
    """Rate-paced Solana JSON-RPC call with automatic failover across public RPC nodes."""
    global _LAST_RPC_AT, _LARGEST_COOLDOWN_UNTIL
    is_largest = method == "getTokenLargestAccounts"
    if is_largest and time.time() < _LARGEST_COOLDOWN_UNTIL:
        raise RuntimeError("largest-accounts public RPC cooldown")
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    last_err: Exception | None = None
    urls = list(SOLANA_RPC_FALLBACKS)
    # Prefer secondary public node first for heavy holder queries to avoid mainnet-beta 429s
    if is_largest and len(urls) > 1:
        urls = [urls[1], urls[0]]
    max_attempts = 1 if is_largest else 2
    rpc_timeout = 3.0 if is_largest else 14.0
    for url in urls:
        for attempt in range(max_attempts):
            with _RPC_LOCK:
                gap = time.time() - _LAST_RPC_AT
                if gap < 0.25:
                    time.sleep(0.25 - gap)
                _LAST_RPC_AT = time.time()
            try:
                res = http_json(url, data=payload, timeout=rpc_timeout)
                if "error" in res:
                    raise RuntimeError(res["error"].get("message", "rpc error"))
                return res.get("result")
            except urllib.error.HTTPError as e:
                last_err = e
                if e.code == 429 and attempt == 0 and max_attempts > 1:
                    time.sleep(0.8)
                    continue
                break
            except Exception as e:
                last_err = e
                break
    if is_largest:
        _LARGEST_COOLDOWN_UNTIL = time.time() + 60.0
    raise last_err or RuntimeError("rpc failed")


def to_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def parse_pool_item(item: dict, inc_tokens: dict[str, dict]) -> dict:
    attrs = item.get("attributes") or {}
    rels = item.get("relationships") or {}
    base_id = ((rels.get("base_token") or {}).get("data") or {}).get("id", "")
    base_mint = base_id.split("_", 1)[1] if "_" in base_id else base_id
    dex_id = ((rels.get("dex") or {}).get("data") or {}).get("id", "")
    tok_meta = inc_tokens.get(base_id) or {}
    base_symbol = tok_meta.get("symbol") or (attrs.get("name") or "").split("/")[0].strip() or "TOKEN"

    price_usd = to_float(attrs.get("base_token_price_usd"))
    change_24h = to_float((attrs.get("price_change_percentage") or {}).get("h24"))
    vol_24h = to_float((attrs.get("volume_usd") or {}).get("h24"))
    reserve = to_float(attrs.get("reserve_in_usd"))
    vol_to_liq = round(vol_24h / reserve, 2) if reserve > 0 else 0.0
    wash_risk = bool(vol_to_liq > 15.0 and vol_24h > 10000.0)

    tx_h24 = (attrs.get("transactions") or {}).get("h24") or {}
    buys = int(tx_h24.get("buys") or 0)
    sells = int(tx_h24.get("sells") or 0)
    buy_ratio = buys / max(buys + sells, 1)

    # Transparent 0-100 momentum score
    vol_pts = min(40.0, math.log10(max(vol_24h, 1.0)) * 6.0)
    liq_pts = min(25.0, math.log10(max(reserve, 1.0)) * 4.2)
    chg_pts = max(0.0, min(20.0, (change_24h + 20.0) * 0.25))
    flow_pts = buy_ratio * 15.0
    penalty = (18.0 if wash_risk else 0.0) + (12.0 if reserve < 15000 else 0.0)
    score = max(0, min(100, int(round(vol_pts + liq_pts + chg_pts + flow_pts - penalty))))

    if wash_risk:
        verdict = f"Wash-risk alert: 24h volume is {vol_to_liq}x pool liquidity."
    elif reserve < 15000:
        verdict = "Thin exit liquidity (<$15K); high slippage risk."
    elif score >= 75 and change_24h > 0:
        verdict = "Strong momentum with healthy pool liquidity."
    elif change_24h < -20:
        verdict = "Sharp 24h drawdown; inspect holders before entry."
    else:
        verdict = "Active long-tail pool; click to run on-chain RPC audit."

    return {
        "poolAddress": attrs.get("address") or (item.get("id", "").split("_", 1)[-1]),
        "name": attrs.get("name") or f"{base_symbol} / SOL",
        "dex": dex_id or "solana-dex",
        "baseMint": base_mint,
        "baseSymbol": base_symbol,
        "priceUsd": price_usd,
        "priceChange24h": round(change_24h, 2),
        "volume24hUsd": round(vol_24h, 2),
        "reserveUsd": round(reserve, 2),
        "volToLiq": vol_to_liq,
        "washRisk": wash_risk,
        "txns24h": {"buys": buys, "sells": sells},
        "poolCreatedAt": attrs.get("pool_created_at") or "",
        "momentumScore": score,
        "verdict": verdict,
    }


def get_pools(tab: str) -> dict:
    tab = "new" if tab == "new" else "trending"
    ck = f"pools:{tab}"
    cached = cache_get(ck)
    if cached:
        return cached
    endpoint = "new_pools" if tab == "new" else "trending_pools"
    source, raw = onchain_get(f"/networks/solana/{endpoint}?include=base_token,dex&page=1")
    inc_tokens = {
        x.get("id", ""): (x.get("attributes") or {})
        for x in (raw.get("included") or [])
        if x.get("type") == "token"
    }
    pools = [parse_pool_item(it, inc_tokens) for it in (raw.get("data") or [])]
    reserves = [p["reserveUsd"] for p in pools if p["reserveUsd"] > 0]
    med_liq = round(statistics.median(reserves), 2) if reserves else 0.0
    out = {
        "source": source,
        "tab": tab,
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": {
            "poolCount": len(pools),
            "medianLiquidityUsd": med_liq,
            "washRiskCount": sum(1 for p in pools if p["washRisk"]),
            "highMomentumCount": sum(1 for p in pools if p["momentumScore"] >= 70),
        },
        "pools": pools,
    }
    # Index pools by baseMint for quick lookup during token audit
    for p in pools:
        if p["baseMint"]:
            cache_set(f"pool_by_mint:{p['baseMint']}", p, 180.0)
    return cache_set(ck, out, 60.0)


def extract_mint_info(acc_val: dict | None) -> dict:
    if not acc_val:
        return {"exists": False}
    data = acc_val.get("data") or {}
    program = data.get("program") or "unknown"
    parsed = data.get("parsed") or {}
    info = parsed.get("info") or {}
    exts_raw = info.get("extensions") or []
    exts = [e.get("extension") for e in exts_raw if isinstance(e, dict) and e.get("extension")]
    decimals = int(info.get("decimals") or 0)
    supply_raw = int(info.get("supply") or 0)
    supply_ui = supply_raw / (10 ** decimals) if decimals >= 0 else float(supply_raw)
    return {
        "exists": True,
        "program": program,
        "token2022Extensions": exts,
        "mintAuthority": info.get("mintAuthority"),
        "freezeAuthority": info.get("freezeAuthority"),
        "decimals": decimals,
        "supplyRaw": supply_raw,
        "supplyUi": round(supply_ui, 4),
    }


def score_risk(
    mint_info: dict,
    top10_pct: float | None,
    reserve_usd: float,
    vol_to_liq: float,
    wash_risk: bool,
) -> dict:
    breakdown = []
    total = 0

    ma = mint_info.get("mintAuthority")
    fa = mint_info.get("freezeAuthority")
    auth_pen = (30 if ma else 0) + (25 if fa else 0)
    total += auth_pen
    if ma and fa:
        auth_detail = "Both Mint & Freeze authorities are ACTIVE (severe rug/honeypot risk)."
    elif ma:
        auth_detail = "Mint authority is ACTIVE (supply can be inflated)."
    elif fa:
        auth_detail = "Freeze authority is ACTIVE (wallets can be frozen)."
    else:
        auth_detail = "Both Mint & Freeze authorities revoked."
    breakdown.append({"factor": "Mint / Freeze Authority", "penalty": auth_pen, "detail": auth_detail})

    exts = mint_info.get("token2022Extensions") or []
    ext_pen = 0
    if "permanentDelegate" in exts:
        ext_pen += 25
    if "transferFeeConfig" in exts:
        ext_pen += 10
    if "nonTransferable" in exts:
        ext_pen += 20
    total += ext_pen
    if mint_info.get("program") == "spl-token-2022":
        ext_detail = f"Token-2022 extensions: {', '.join(exts) if exts else 'none'}."
    else:
        ext_detail = "Standard SPL Token (no Token-2022 extensions)."
    breakdown.append({"factor": "Token-2022 Extensions", "penalty": ext_pen, "detail": ext_detail})

    if top10_pct is None:
        conc_pen = 15
        conc_detail = "Unverified (RPC unavailable; conservative +15 uncertainty penalty applied)."
    else:
        conc_pen = 30 if top10_pct >= 80 else (20 if top10_pct >= 50 else (10 if top10_pct >= 30 else 0))
        conc_detail = f"Top-10 accounts hold {top10_pct:.1f}% of supply (upper-bound incl. pools)."
    total += conc_pen
    breakdown.append({"factor": "Top-10 Holder Concentration", "penalty": conc_pen, "detail": conc_detail})

    liq_pen = (20 if reserve_usd < 10000 else (10 if reserve_usd < 50000 else 0)) + (15 if wash_risk else 0)
    total += liq_pen
    liq_detail = (
        f"Pool liquidity ${reserve_usd:,.0f} · 24h Vol/Liq {vol_to_liq:.1f}x"
        + (" (WASH RISK >15x)" if wash_risk else "")
    )
    breakdown.append({"factor": "Exit Liquidity & Wash Risk", "penalty": liq_pen, "detail": liq_detail})

    score = max(0, min(100, total))
    if score <= 15 and top10_pct is not None:
        grade, level = "A", "low"
    elif score <= 30:
        grade, level = "B+", "low" if top10_pct is not None else "medium"
    elif score <= 45:
        grade, level = "B", "medium"
    elif score <= 60:
        grade, level = "C", "medium"
    elif score <= 75:
        grade, level = "D", "high"
    else:
        grade, level = "F", "critical"

    flags = []
    if ma:
        flags.append("active Mint authority")
    if fa:
        flags.append("active Freeze authority")
    if "permanentDelegate" in exts:
        flags.append("Token-2022 permanentDelegate")
    if wash_risk:
        flags.append(f"wash-risk Vol/Liq {vol_to_liq:.1f}x")
    if reserve_usd < 15000:
        flags.append(f"thin liquidity (${reserve_usd:,.0f})")
    if top10_pct is None:
        flags.append("Top-10 concentration unverified")
    elif top10_pct >= 50:
        flags.append(f"Top-10 holds {top10_pct:.1f}%")

    if not flags:
        verdict = "Authorities revoked, healthy liquidity, and no major on-chain red flags detected."
    else:
        verdict = f"Caution ({grade}): " + ", ".join(flags) + "."

    return {
        "score": score,
        "grade": grade,
        "level": level,
        "breakdown": breakdown,
        "verdict": verdict,
    }


def fetch_token_market(mint: str) -> dict:
    cached_pool = cache_get(f"pool_by_mint:{mint}")
    if cached_pool:
        return {
            "symbol": cached_pool["baseSymbol"],
            "name": cached_pool["name"].split("/")[0].strip(),
            "priceUsd": cached_pool["priceUsd"],
            "reserveUsd": cached_pool["reserveUsd"],
            "volume24hUsd": cached_pool["volume24hUsd"],
            "volToLiq": cached_pool["volToLiq"],
            "washRisk": cached_pool["washRisk"],
            "poolAddress": cached_pool["poolAddress"],
        }
    try:
        _, raw = onchain_get(f"/networks/solana/tokens/{mint}")
        attrs = (raw.get("data") or {}).get("attributes") or {}
        price = to_float(attrs.get("price_usd"))
        vol = to_float((attrs.get("volume_usd") or {}).get("h24"))
        reserve = to_float(attrs.get("total_reserve_in_usd"))
        vtl = round(vol / reserve, 2) if reserve > 0 else 0.0
        top_pool_addr = ""
        try:
            top_pools_rel = ((raw.get("data") or {}).get("relationships") or {}).get("top_pools", {}).get("data") or []
            if top_pools_rel:
                pid = str(top_pools_rel[0].get("id") or "")
                top_pool_addr = pid.split("_", 1)[1] if "_" in pid else pid
        except Exception:
            top_pool_addr = ""
        return {
            "symbol": attrs.get("symbol") or mint[:6],
            "name": attrs.get("name") or attrs.get("symbol") or mint[:8],
            "priceUsd": price,
            "reserveUsd": round(reserve, 2),
            "volume24hUsd": round(vol, 2),
            "volToLiq": vtl,
            "washRisk": bool(vtl > 15.0 and vol > 10000.0),
            "poolAddress": top_pool_addr,
        }
    except Exception:
        return {
            "symbol": mint[:6],
            "name": mint[:8],
            "priceUsd": 0.0,
            "reserveUsd": 0.0,
            "volume24hUsd": 0.0,
            "volToLiq": 0.0,
            "washRisk": False,
            "poolAddress": "",
        }


def inspect_token(mint: str, base_url: str) -> dict:
    if not is_valid_pubkey(mint):
        raise ValueError("Invalid Solana mint address (expected base58 pubkey).")
    ck = f"token:{mint}"
    cached = cache_get(ck)
    if cached:
        return cached

    def _fetch_largest():
        try:
            return solana_rpc("getTokenLargestAccounts", [mint])
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_acc = ex.submit(solana_rpc, "getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        f_mkt = ex.submit(fetch_token_market, mint)
        f_la = ex.submit(_fetch_largest)
        acc = f_acc.result()
        mkt = f_mkt.result()
        la = f_la.result()

    mint_info = extract_mint_info((acc or {}).get("value"))
    if not mint_info.get("exists"):
        raise ValueError("Mint account not found on Solana Mainnet.")

    top_holders = []
    top10_pct: float | None = None
    try:
        vals = (la or {}).get("value") or []
        supply_raw = mint_info["supplyRaw"]
        if supply_raw > 0 and vals:
            sum_top10 = 0
            for entry in vals[:10]:
                amt = int(entry.get("amount") or 0)
                pct = round((amt / supply_raw) * 100.0, 2)
                sum_top10 += amt
                top_holders.append({"address": entry.get("address", ""), "pct": pct})
            top10_pct = round((sum_top10 / supply_raw) * 100.0, 2)
    except Exception:
        top10_pct = None

    risk = score_risk(mint_info, top10_pct, mkt["reserveUsd"], mkt["volToLiq"], mkt["washRisk"])
    action_abs = f"{base_url}/api/actions/token/{mint}"
    dial_to = f"https://dial.to/?action=solana-action:{urllib.parse.quote(action_abs, safe='')}"

    out = {
        "mint": mint,
        "symbol": mkt["symbol"],
        "name": mkt["name"],
        "program": mint_info["program"],
        "token2022Extensions": mint_info["token2022Extensions"],
        "mintAuthority": mint_info["mintAuthority"],
        "freezeAuthority": mint_info["freezeAuthority"],
        "decimals": mint_info["decimals"],
        "supplyUi": mint_info["supplyUi"],
        "top10Pct": top10_pct,
        "topHolders": top_holders,
        "market": {
            "priceUsd": mkt["priceUsd"],
            "reserveUsd": mkt["reserveUsd"],
            "volume24hUsd": mkt["volume24hUsd"],
            "volToLiq": mkt["volToLiq"],
            "washRisk": mkt["washRisk"],
            "poolAddress": mkt["poolAddress"],
        },
        "risk": risk,
        "blinkUrl": f"/api/actions/token/{mint}",
        "dialToUrl": dial_to,
        "dataHonesty": (
            "Top-10 concentration is computed directly from Solana Mainnet RPC "
            "getTokenLargestAccounts (token-account level, includes DEX pool vaults — upper-bound estimate)."
        ),
    }
    return cache_set(ck, out, 120.0)


def scan_wallet(address: str) -> dict:
    if not is_valid_pubkey(address):
        raise ValueError("Invalid Solana wallet address (expected base58 pubkey).")
    ck = f"wallet:{address}"
    cached = cache_get(ck)
    if cached:
        return cached

    bal_res = solana_rpc("getBalance", [address])
    sol_balance = round(int((bal_res or {}).get("value") or 0) / 1e9, 4)

    # Fetch SPL Token + Token-2022 holdings
    raw_holdings: list[dict] = []
    for prog_id in (SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        try:
            res = solana_rpc(
                "getTokenAccountsByOwner",
                [address, {"programId": prog_id}, {"encoding": "jsonParsed"}],
            )
            for acc in (res or {}).get("value") or []:
                info = ((acc.get("account") or {}).get("data") or {}).get("parsed", {}).get("info") or {}
                ta = info.get("tokenAmount") or {}
                ui_amt = to_float(ta.get("uiAmount"))
                decimals = int(ta.get("decimals") or 0)
                mint = info.get("mint") or ""
                # Skip zero balances and 0-decimal NFTs
                if ui_amt > 0 and decimals > 0 and is_valid_pubkey(mint):
                    raw_holdings.append({"mint": mint, "balanceUi": ui_amt})
        except Exception:
            continue

    # Deduplicate by mint and price up to 60 holdings first, then deep-scan Top 10 by USD value
    by_mint: dict[str, float] = {}
    for h in raw_holdings:
        by_mint[h["mint"]] = by_mint.get(h["mint"], 0.0) + h["balanceUi"]
    candidate_mints = list(by_mint.keys())[:60]

    # Batch market lookup via CoinGecko/GeckoTerminal multi-token endpoint (chunks of 30)
    mkt_map: dict[str, dict] = {}
    for i in range(0, len(candidate_mints), 30):
        chunk = candidate_mints[i:i + 30]
        if not chunk:
            continue
        try:
            _, mraw = onchain_get(f"/networks/solana/tokens/multi/{','.join(chunk)}")
            for item in mraw.get("data") or []:
                a = item.get("attributes") or {}
                addr = a.get("address") or ""
                if addr:
                    mkt_map[addr] = a
        except Exception:
            pass

    def _est_val(m: str) -> tuple[float, float]:
        ma = mkt_map.get(m) or {}
        p = to_float(ma.get("price_usd"))
        liq = to_float(ma.get("total_reserve_in_usd"))
        return (by_mint[m] * p, liq)

    # Rank by estimated USD value desc, then pool liquidity desc, take Top 10 for deep on-chain audit
    candidate_mints.sort(key=_est_val, reverse=True)
    mints = candidate_mints[:10]

    # Single batch Solana RPC getMultipleAccounts for Top 10 mints
    mint_infos: dict[str, dict] = {}
    if mints:
        try:
            multi_acc = solana_rpc("getMultipleAccounts", [mints, {"encoding": "jsonParsed"}])
            vals = (multi_acc or {}).get("value") or []
            for m, v in zip(mints, vals):
                mint_infos[m] = extract_mint_info(v)
        except Exception:
            pass

    sol_price_src, sol_price_usd = get_sol_price_usd()
    sol_value_usd = round(sol_balance * sol_price_usd, 2) if sol_price_usd > 0 else 0.0

    holdings = []
    for m in mints:
        bal = by_mint[m]
        ma = mkt_map.get(m) or {}
        price = to_float(ma.get("price_usd"))
        reserve = to_float(ma.get("total_reserve_in_usd"))
        vol = to_float((ma.get("volume_usd") or {}).get("h24"))
        vtl = round(vol / reserve, 2) if reserve > 0 else 0.0
        wash = bool(vtl > 15.0 and vol > 10000.0)
        val_usd = round(bal * price, 2)
        mi = mint_infos.get(m) or {"exists": True, "program": "spl-token", "token2022Extensions": []}
        # Wallet-level audit uses batch getMultipleAccounts (authorities + Token-2022 + liquidity/wash)
        rk = score_risk(mi, 0.0, reserve, vtl, wash)
        holdings.append({
            "mint": m,
            "symbol": ma.get("symbol") or m[:6],
            "balanceUi": round(bal, 4),
            "valueUsd": val_usd,
            "reserveUsd": round(reserve, 2),
            "volToLiq": vtl,
            "washRisk": wash,
            "mintAuthorityActive": bool(mi.get("mintAuthority")),
            "freezeAuthorityActive": bool(mi.get("freezeAuthority")),
            "program": mi.get("program", "spl-token"),
            "riskScore": rk["score"],
            "level": rk["level"],
            "verdict": rk["verdict"],
        })

    holdings.sort(key=lambda x: (-x["valueUsd"], -x["riskScore"]))
    spl_usd = round(sum(h["valueUsd"] for h in holdings), 2)
    total_usd = round(spl_usd + sol_value_usd, 2)
    if holdings:
        if spl_usd > 0:
            weighted = sum(h["riskScore"] * max(h["valueUsd"], 1.0) for h in holdings) / sum(
                max(h["valueUsd"], 1.0) for h in holdings
            )
            port_score = int(round(weighted))
        else:
            port_score = int(round(sum(h["riskScore"] for h in holdings) / len(holdings)))
    else:
        port_score = 0

    high_cnt = sum(1 for h in holdings if h["level"] in ("high", "critical"))
    auth_cnt = sum(1 for h in holdings if h["mintAuthorityActive"] or h["freezeAuthorityActive"])
    wash_cnt = sum(1 for h in holdings if h["washRisk"])

    if not holdings:
        p_grade, p_verdict = "A", f"No fungible SPL token holdings found ({sol_balance:.3f} SOL ≈ ${sol_value_usd:,.2f})."
    else:
        p_grade = "A" if port_score <= 20 else ("B" if port_score <= 40 else ("C" if port_score <= 60 else ("D" if port_score <= 75 else "F")))
        p_verdict = (
            f"Audited top {len(holdings)} of {len(by_mint)} SPL tokens by USD value "
            f"(SPL ${spl_usd:,.2f} + {sol_balance:.2f} SOL ${sol_value_usd:,.2f} = ${total_usd:,.2f} tracked): "
            f"{high_cnt} high/critical risk, {auth_cnt} active Mint/Freeze authority, {wash_cnt} wash-risk."
        )

    out = {
        "wallet": address,
        "solBalance": sol_balance,
        "solPriceUsd": sol_price_usd,
        "solPriceSource": sol_price_src,
        "solValueUsd": sol_value_usd,
        "totalSplAccounts": len(by_mint),
        "scannedCount": len(holdings),
        "totalTrackedUsd": total_usd,
        "portfolioRiskScore": port_score,
        "portfolioGrade": p_grade,
        "verdict": p_verdict,
        "holdings": holdings,
        "sampleWallets": SAMPLE_WALLETS,
    }
    return cache_set(ck, out, 90.0)


class TailPulseHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _base_url(self) -> str:
        if PUBLIC_BASE_URL:
            return PUBLIC_BASE_URL
        host = self.headers.get("Host") or f"127.0.0.1:{PORT}"
        proto = self.headers.get("X-Forwarded-Proto") or "http"
        return f"{proto}://{host}"

    def _add_action_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, Content-Encoding, Accept-Encoding, X-Accept-Action-Version, X-Accept-Blockchain-Ids",
        )
        self.send_header("Access-Control-Expose-Headers", "X-Action-Version, X-Blockchain-Ids")
        self.send_header("X-Action-Version", "2.4")
        self.send_header("X-Blockchain-Ids", SOLANA_MAINNET_CAIP2)

    def _send_json(self, payload: Any, status: int = 200, action: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if action:
            self._add_action_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._add_action_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            html_file = STATIC_DIR / "index.html"
            if not html_file.exists():
                self._send_json({"error": "index.html missing"}, status=404)
                return
            body = html_file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/health":
            self._send_json({
                "ok": True,
                "mode": f"coingecko_{COINGECKO_API_TIER}" if COINGECKO_API_KEY else "geckoterminal_public",
                "sampleWallets": SAMPLE_WALLETS,
            })
            return

        if path == "/api/icon.svg":
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(ICON_SVG)))
            self.end_headers()
            self.wfile.write(ICON_SVG)
            return

        if path == "/actions.json":
            self._send_json(
                {"rules": [{"pathPattern": "/api/actions/**", "apiPath": "/api/actions/**"}]},
                action=True,
            )
            return

        if path == "/api/pools":
            tab = (qs.get("tab") or ["trending"])[0]
            try:
                self._send_json(get_pools(tab))
            except Exception as e:
                self._send_json({"error": f"Failed to fetch pools: {e}"}, status=502)
            return

        if path.startswith("/api/token/"):
            mint = path[len("/api/token/"):].strip("/")
            try:
                self._send_json(inspect_token(mint, self._base_url()))
            except ValueError as e:
                self._send_json({"error": str(e)}, status=400)
            except Exception as e:
                self._send_json({"error": f"Token inspection failed: {e}"}, status=502)
            return

        if path.startswith("/api/wallet/"):
            addr = path[len("/api/wallet/"):].strip("/")
            try:
                self._send_json(scan_wallet(addr))
            except ValueError as e:
                self._send_json({"error": str(e)}, status=400)
            except Exception as e:
                self._send_json({"error": f"Wallet scan failed: {e}"}, status=502)
            return

        if path.startswith("/api/actions/token/"):
            mint = path[len("/api/actions/token/"):].strip("/")
            try:
                info = inspect_token(mint, self._base_url())
                rk = info["risk"]
                base = self._base_url()
                self._send_json(
                    {
                        "type": "action",
                        "icon": f"{base}/api/icon.svg",
                        "title": f"TailPulse Audit: {info['symbol']} — Risk {rk['score']}/100 ({rk['grade']})",
                        "description": (
                            f"{rk['verdict']} "
                            f"Liq: ${info['market']['reserveUsd']:,.0f} | "
                            f"24h Vol/Liq: {info['market']['volToLiq']}x | "
                            f"Program: {info['program']}."
                        ),
                        "label": "Record Audit Memo On-Chain",
                        "links": {
                            "actions": [
                                {
                                    "type": "transaction",
                                    "label": f"Attest {info['symbol']} Risk ({rk['grade']}) via Memo",
                                    "href": f"/api/actions/token/{mint}",
                                }
                            ]
                        },
                    },
                    action=True,
                )
            except ValueError as e:
                self._send_json({"message": str(e)}, status=400, action=True)
            except Exception as e:
                self._send_json({"message": f"Audit unavailable: {e}"}, status=502, action=True)
            return

        self._send_json({"error": "not_found"}, status=404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/actions/token/"):
            self._send_json({"error": "method_not_allowed"}, status=405)
            return

        mint = path[len("/api/actions/token/"):].strip("/")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(max(0, min(length, 8192))).decode("utf-8"))
            account = str(body.get("account") or "").strip()
            if not is_valid_pubkey(account):
                self._send_json({"message": "Invalid payer account public key."}, status=400, action=True)
                return
            info = inspect_token(mint, self._base_url())
            rk = info["risk"]
            bh_res = solana_rpc("getLatestBlockhash", [{"commitment": "finalized"}])
            blockhash = ((bh_res or {}).get("value") or {}).get("blockhash", "")
            memo = f"TailPulse Audit | {info['symbol']} ({mint[:8]}) | Risk {rk['score']}/100 ({rk['grade']}) | {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ')}"
            tx_b64 = build_memo_tx_base64(account, blockhash, memo)
            self._send_json(
                {
                    "type": "transaction",
                    "transaction": tx_b64,
                    "message": f"Sign 0-SOL Memo to attest TailPulse audit for {info['symbol']} ({rk['grade']}).",
                },
                action=True,
            )
        except Exception as e:
            self._send_json({"message": f"Failed to build Blink transaction: {e}"}, status=400, action=True)


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), TailPulseHandler)
    print(f"[TailPulse] Listening on http://{HOST}:{PORT} (mode={'coingecko_' + COINGECKO_API_TIER if COINGECKO_API_KEY else 'geckoterminal_public'})")
    server.serve_forever()


if __name__ == "__main__":
    main()
