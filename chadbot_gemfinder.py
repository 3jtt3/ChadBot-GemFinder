import os
import time
import csv
import requests
from datetime import datetime, timezone

from dotenv import load_dotenv

# -----------------------------
# ChadBot GemFinder (Phase 2 MVP + Telegram)
# SOL + DexScreener scanner -> alerts + CSV log + Telegram
# -----------------------------
BOT_NAME = "ChadBot GemFinder"

# -----------------------------
# Config (balanced starter)
# -----------------------------
CHAIN_ID = "solana"

# DexScreener token-profiles/latest is ~60 req/min. We'll poll conservatively.
POLL_SECONDS = 25
MAX_NEW_TOKENS_PER_POLL = 60  # safety cap

# Filters (balanced for SOL memes)
MIN_LIQ_USD = 7_500
MIN_FDV = 80_000
MAX_FDV = 8_000_000
MIN_AGE_MINUTES = 7
MAX_AGE_MINUTES = 360

# Scoring threshold for alerting
ALERT_SCORE = 70

# Write to a new CSV so we don't mix formats
OUT_CSV = "signals_v2.csv"

# -----------------------------
# DexScreener endpoints
# -----------------------------
URL_LATEST_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
URL_TOKEN_PAIRS = "https://api.dexscreener.com/token-pairs/v1/{chain}/{token}"

# -----------------------------
# Telegram
# -----------------------------
load_dotenv()  # reads .env in current folder if present

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

def telegram_enabled() -> bool:
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)

def send_telegram(text: str) -> None:
    """
    Sends a message to Telegram. Failures are non-fatal (prints warning).
    """
    if not telegram_enabled():
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=12)
        if not r.ok:
            print(f"[{BOT_NAME}] WARN: Telegram send failed ({r.status_code}): {r.text[:200]}")
    except Exception as e:
        print(f"[{BOT_NAME}] WARN: Telegram send exception: {e}")

# -----------------------------
# Helpers
# -----------------------------
def now_utc_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def safe_get(d, *keys, default=None):
    cur = d
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return cur

def fetch_json(url, timeout=15):
    r = requests.get(url, timeout=timeout, headers={"accept": "application/json"})
    r.raise_for_status()
    return r.json()

def choose_best_pair(pairs):
    """Pick most tradable pair: highest liquidity (USD)."""
    best = None
    best_liq = -1
    for p in pairs:
        liq = safe_get(p, "liquidity", "usd", default=0) or 0
        if liq > best_liq:
            best_liq = liq
            best = p
    return best

def minutes_since(ms_timestamp):
    if not ms_timestamp:
        return None
    age_sec = (time.time() * 1000 - ms_timestamp) / 1000
    return age_sec / 60

def fmt_money(x):
    try:
        return f"${float(x):,.0f}"
    except Exception:
        return "$0"

def gem_score(pair):
    """
    Explainable scoring model (0-100).
    Uses commonly available DexScreener fields:
      - liquidity.usd
      - marketCap and/or fdv for filters
      - volume (m5, h1)
      - txns (m5 buys/sells) if present
      - pairCreatedAt (ms)
    """
    liq = safe_get(pair, "liquidity", "usd", default=0) or 0

    mcap = pair.get("marketCap") or 0
    fdv = pair.get("fdv") or 0
    valuation = mcap if mcap else fdv  # prefer marketCap; fallback to fdv

    created = pair.get("pairCreatedAt")
    age_min = minutes_since(created)

    vol = pair.get("volume") or {}
    v5 = vol.get("m5") or 0
    v1 = vol.get("h1") or 0

    txns = pair.get("txns") or {}
    t5 = txns.get("m5") or {}
    buys5 = t5.get("buys") or 0
    sells5 = t5.get("sells") or 0

    # Hard rejects
    if liq < MIN_LIQ_USD:
        return -1
    if not valuation:
        return -1
    if not (MIN_FDV <= valuation <= MAX_FDV):
        return -1
    if age_min is None:
        return -1
    if not (MIN_AGE_MINUTES <= age_min <= MAX_AGE_MINUTES):
        return -1

    score = 0

    # 1) Liquidity quality (0-25)
    score += min(25, (liq / 50_000) * 25)

    # 2) Early-ness sweet spot (0-20)
    if 15 <= age_min <= 90:
        score += 20
    elif 90 < age_min <= 180:
        score += 12
    else:
        score += 6

    # 3) Volume acceleration (0-35)
    accel = (v5 + 1e-9) / ((v1 / 12) + 1e-9)
    if accel >= 4:
        score += 35
    elif accel >= 2:
        score += 25
    elif accel >= 1.3:
        score += 15
    else:
        score += 5

    # 4) Buy dominance (0-20) if tx counts exist
    total5 = buys5 + sells5
    if total5 >= 10:
        buy_ratio = buys5 / max(1, total5)
        if buy_ratio >= 0.70:
            score += 20
        elif buy_ratio >= 0.60:
            score += 14
        elif buy_ratio >= 0.52:
            score += 8
    else:
        score += 4

    return int(round(min(100, score)))

def ensure_csv_header():
    try:
        with open(OUT_CSV, "x", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "timestamp_utc",
                "bot_name",
                "chain",
                "token_address",
                "pair_address",
                "dex_id",
                "base_symbol",
                "quote_symbol",
                "price_usd",
                "liquidity_usd",
                "market_cap",
                "fdv",
                "valuation_used",
                "pair_age_min",
                "vol_m5",
                "vol_h1",
                "tx_buys_m5",
                "tx_sells_m5",
                "score",
                "pair_url"
            ])
    except FileExistsError:
        pass

def append_signal(row):
    with open(OUT_CSV, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(row)

def build_alert_text(best, score, token_address):
    base = safe_get(best, "baseToken", "symbol", default="") or ""
    quote = safe_get(best, "quoteToken", "symbol", default="") or ""

    price = best.get("priceUsd") or ""
    liq = safe_get(best, "liquidity", "usd", default=0) or 0
    mcap = best.get("marketCap") or 0
    fdv = best.get("fdv") or 0
    age_min = minutes_since(best.get("pairCreatedAt")) or 0

    vol = best.get("volume") or {}
    txns = best.get("txns") or {}
    t5 = txns.get("m5") or {}
    buys5 = t5.get("buys") or 0
    sells5 = t5.get("sells") or 0

    url = best.get("url") or ""
    dex_id = best.get("dexId") or ""

    if mcap:
        valuation_text = f"mcap={fmt_money(mcap)} | fdv={fmt_money(fdv)}"
        valuation_used = "marketCap"
        valuation = mcap
    else:
        valuation_text = f"mcap≈{fmt_money(fdv)} (fdv)"
        valuation_used = "fdv"
        valuation = fdv

    # A compact telegram-friendly message (still includes everything)
    lines = [
        f"🧠 {BOT_NAME} ALERT",
        f"score={score} | {base}/{quote} | dex={dex_id}",
        f"liq={fmt_money(liq)} | {valuation_text} | age={age_min:.1f}m",
        f"v5={fmt_money(vol.get('m5',0))} | buys5={buys5} sells5={sells5}",
        f"priceUsd={price}",
        f"token={token_address}",
    ]
    if url:
        lines.append(url)

    return "\n".join(lines), {
        "base": base,
        "quote": quote,
        "price": price,
        "liq": liq,
        "mcap": mcap,
        "fdv": fdv,
        "valuation_used": valuation_used,
        "valuation": valuation,
        "age_min": age_min,
        "vol_m5": vol.get("m5", 0),
        "vol_h1": vol.get("h1", 0),
        "buys5": buys5,
        "sells5": sells5,
        "dex_id": dex_id,
        "pair_addr": best.get("pairAddress") or "",
        "url": best.get("url") or ""
    }

def main():
    ensure_csv_header()

    seen_tokens = set()
    alerted_tokens = set()

    print(f"{BOT_NAME} running...")
    print(f"Chain: {CHAIN_ID} | Poll: {POLL_SECONDS}s | Alert score >= {ALERT_SCORE}")
    print(f"Logging to: {OUT_CSV}")
    print(f"Telegram: {'ENABLED' if telegram_enabled() else 'DISABLED'}\n")

    if not telegram_enabled():
        print(f"[{BOT_NAME}] Tip: add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env to enable Telegram alerts.\n")

    while True:
        try:
            latest = fetch_json(URL_LATEST_PROFILES)

            candidates = []
            if isinstance(latest, list):
                for item in latest[:MAX_NEW_TOKENS_PER_POLL]:
                    if item.get("chainId") != CHAIN_ID:
                        continue
                    token = item.get("tokenAddress")
                    if not token or token in seen_tokens:
                        continue
                    candidates.append(token)
                    seen_tokens.add(token)

            for token in candidates:
                try:
                    pairs = fetch_json(URL_TOKEN_PAIRS.format(chain=CHAIN_ID, token=token))
                    if not isinstance(pairs, list) or not pairs:
                        continue

                    best = choose_best_pair(pairs)
                    if not best:
                        continue

                    score = gem_score(best)
                    if score < 0:
                        continue

                    if score >= ALERT_SCORE and token not in alerted_tokens:
                        alerted_tokens.add(token)

                        alert_text, meta = build_alert_text(best, score, token)

                        # Terminal output (same info as telegram)
                        print(alert_text)
                        print()

                        # Telegram
                        send_telegram(alert_text)

                        # CSV
                        append_signal([
                            now_utc_iso(),
                            BOT_NAME,
                            CHAIN_ID,
                            token,
                            meta["pair_addr"],
                            meta["dex_id"],
                            meta["base"],
                            meta["quote"],
                            meta["price"],
                            meta["liq"],
                            meta["mcap"],
                            meta["fdv"],
                            meta["valuation_used"],
                            round(meta["age_min"], 2),
                            meta["vol_m5"],
                            meta["vol_h1"],
                            meta["buys5"],
                            meta["sells5"],
                            score,
                            meta["url"]
                        ])

                except requests.RequestException:
                    continue

            time.sleep(POLL_SECONDS)

        except Exception as e:
            print(f"[{BOT_NAME}] WARN: {e}")
            time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
