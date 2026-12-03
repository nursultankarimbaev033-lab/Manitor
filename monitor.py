import asyncio
import json
import os
import re
from pathlib import Path
import aiohttp
from aiohttp import web

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
BIDS_CHANNEL = os.environ.get("AUCTION_BIDS_CHANNEL", os.environ.get("CHANNEL_ID", "@awmlove")).strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
MAX_PRICE_TON = float(os.environ.get("MAX_PRICE_TON", "0"))
FRAGMENT_COLLECTION = os.environ["FRAGMENT_COLLECTION"].strip()
TONAPI_KEY = os.environ.get("TONAPI_KEY", "").strip()
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "5"))
PORT = int(os.environ.get("PORT", "10000"))

STATE_FILE = Path("bids_state.json")
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"


def log(msg: str) -> None:
    print(msg, flush=True)


def get_target_chat(price_ton: float) -> tuple[str, bool]:
    is_cheap = bool(ADMIN_CHAT_ID and MAX_PRICE_TON > 0 and 0 < price_ton <= MAX_PRICE_TON)
    return (ADMIN_CHAT_ID if is_cheap else BIDS_CHANNEL), is_cheap


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"bid_prices": {}, "ton_events": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "bid_prices": data.get("bid_prices", {}),
            "ton_events": data.get("ton_events", []),
        }
    except Exception:
        return {"bid_prices": {}, "ton_events": []}


def save_state(bid_prices: dict[str, float], ton_events: set[str]) -> None:
    trimmed_ton = list(ton_events)[-5000:]
    if len(bid_prices) > 8000:
        keys = list(bid_prices.keys())[-8000:]
        bid_prices = {k: bid_prices[k] for k in keys}
    STATE_FILE.write_text(
        json.dumps(
            {
                "bid_prices": bid_prices,
                "ton_events": trimmed_ton,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def parse_auction_row(row_html: str) -> dict | None:
    lower_row = row_html.lower()
    if "for sale" in lower_row:
        return None

    user_match = re.search(r'href="/username/([a-zA-Z0-9_]+)"', row_html)
    if not user_match:
        return None

    price_match = re.search(r'class="[^"]*tm-value[^"]*"[^>]*>\s*([\d,\.]+)\s*<', row_html)
    if not price_match:
        price_match = re.search(r'tm-value[^>]*>([\d,\.]+)<', row_html)
    if not price_match:
        return None

    uname = user_match.group(1).lower()
    try:
        price_ton = float(price_match.group(1).replace(",", "").strip())
    except ValueError:
        return None
    if price_ton <= 0:
        return None

    return {
        "clean_user": uname,
        "username": f"@{uname}",
        "price_ton": price_ton,
        "details_url": f"https://fragment.com/username/{uname}",
        "store_url": "https://fragment.com/",
    }


async def fetch_html_auctions(session: aiohttp.ClientSession) -> tuple[dict[str, dict], list[dict]]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
    }
    auctions: dict[str, dict] = {}
    recent_top: list[dict] = []

    urls = [
        ("recent", "https://fragment.com/?sort=recent&filter=auction"),
        ("ending", "https://fragment.com/?sort=ending&filter=auction"),
        ("price_desc", "https://fragment.com/?sort=price_desc&filter=auction"),
    ]

    for tag, url in urls:
        try:
            async with session.get(url, headers=headers, timeout=15) as resp:
                if resp.status != 200:
                    log(f"Fragment HTTP {resp.status}: {url}")
                    continue
                html = await resp.text()
        except Exception as e:
            log(f"Fetch error ({url}): {e}")
            continue

        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.DOTALL)
        for idx, row in enumerate(rows[:50]):
            parsed = parse_auction_row(row)
            if not parsed:
                continue
            uname = parsed["clean_user"]
            if tag == "recent" and idx < 15:
                recent_top.append(parsed)
            existing = auctions.get(uname)
            if not existing or parsed["price_ton"] > existing["price_ton"]:
                auctions[uname] = parsed

    return auctions, recent_top


async def resolve_nft_username(
    session: aiohttp.ClientSession,
    nft_address: str,
    headers: dict,
    cache: dict[str, str],
) -> str:
    if not nft_address:
        return ""
    if nft_address in cache:
        return cache[nft_address]
    try:
        async with session.get(
            f"https://tonapi.io/v2/nfts/{nft_address}",
            headers=headers,
            timeout=10,
        ) as resp:
            if resp.status != 200:
                cache[nft_address] = ""
                return ""
            data = await resp.json()
        meta = data.get("metadata") or {}
        name = (data.get("dns") or meta.get("name") or "").strip().lstrip("@").lower()
        cache[nft_address] = name
        return name
    except Exception:
        cache[nft_address] = ""
        return ""


async def fetch_collection_bids(session: aiohttp.ClientSession, nft_cache: dict[str, str]) -> list[dict]:
    headers = {"Accept": "application/json"}
    if TONAPI_KEY:
        headers["Authorization"] = f"Bearer {TONAPI_KEY}"

    url = f"https://tonapi.io/v2/accounts/{FRAGMENT_COLLECTION}/events?limit=25"
    try:
        async with session.get(url, headers=headers, timeout=12) as resp:
            if resp.status != 200:
                log(f"TonAPI HTTP {resp.status} for collection {FRAGMENT_COLLECTION}")
                return []
            data = await resp.json()
    except Exception as e:
        log(f"TonAPI collection error: {e}")
        return []

    results: list[dict] = []
    for ev in data.get("events", []):
        event_id = ev.get("event_id", "")
        if not event_id:
            continue

        for action in ev.get("actions", []):
            sc = action.get("SmartContractExec") or {}
            nft_p = action.get("NftPurchase") or {}
            nft_t = action.get("NftItemTransfer") or {}
            ton_tr = action.get("TonTransfer") or {}

            nft_obj = nft_p.get("nft") or nft_t.get("nft") or {}
            coll_obj = nft_obj.get("collection") or {}
            coll_addr = (coll_obj.get("address") or "").strip()

            # Kolleksiya ko'rsatilgan bo'lsa va boshqa kolleksiya bo'lsa, o'tkazib yuborish
            if coll_addr and coll_addr.lower() != FRAGMENT_COLLECTION.lower():
                continue

            meta = nft_obj.get("metadata") or {}
            raw_name = (nft_obj.get("dns") or meta.get("name") or "").strip()

            if not raw_name:
                comment = (ton_tr.get("comment") or "").strip()
                m = re.search(r"@([a-zA-Z0-9_]{4,32})", comment)
                if m:
                    raw_name = m.group(1)

            if not raw_name:
                nft_addr = (
                    nft_obj.get("address")
                    or (sc.get("contract") or {}).get("address")
                    or ""
                )
                if nft_addr and nft_addr.lower() != FRAGMENT_COLLECTION.lower():
                    raw_name = await resolve_nft_username(session, nft_addr, headers, nft_cache)

            if not raw_name:
                continue

            clean_user = raw_name.lstrip("@").lower()
            amount_obj = nft_p.get("amount") or {}
            nano = float(
                amount_obj.get("value")
                or sc.get("ton_attached")
                or ton_tr.get("amount")
                or 0
            )
            price_ton = nano / 1_000_000_000
            if price_ton < 1:
                continue

            results.append(
                {
                    "event_id": event_id,
                    "clean_user": clean_user,
                    "username": f"@{clean_user}",
                    "price_ton": round(price_ton, 2),
                    "details_url": f"https://fragment.com/username/{clean_user}",
                    "store_url": "https://fragment.com/",
                }
            )
    return results


def format_bid_message(ev: dict, prev_price: float | None = None, is_cheap: bool = False) -> str:
    price_str = f"{ev['price_ton']:g} TON"
    cheap_line = "⚡ <b>LOW PRICE ALERT</b>\n" if is_cheap else ""
    prev_line = (
        f"📉 Previous Bid: <s>{prev_price:g} TON</s>\n"
        if prev_price and prev_price < ev["price_ton"]
        else ""
    )
    return (
        f"{cheap_line}"
        f"🔥💎 <b>NEW AUCTION BID!</b> 💎🔥\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 Username: <code>{ev['username']}</code>\n"
        f"{prev_line}"
        f"💰 New Bid: <b>{price_str}</b> ⚡\n"
        f"━━━━━━━━━━━━━━━━━━"
    )


async def send_bid_alert(
    session: aiohttp.ClientSession,
    target_chat_id: str,
    ev: dict,
    prev_price: float | None = None,
    is_cheap: bool = False,
) -> None:
    payload = {
        "chat_id": target_chat_id,
        "text": format_bid_message(ev, prev_price=prev_price, is_cheap=is_cheap),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "🚀 Place Bid ↗", "url": ev["details_url"]},
                    {"text": "🌐 Fragment ↗", "url": ev["store_url"]},
                ]
            ]
        },
    }
    async with session.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=20) as resp:
        data = await resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error ({target_chat_id}): {data}")


async def ping_channel(session: aiohttp.ClientSession) -> None:
    try:
        async with session.post(
            f"{TELEGRAM_API}/sendMessage",
            json={
                "chat_id": BIDS_CHANNEL,
                "text": "✅ <b>Live Auction Bids Monitor active!</b> 🔥",
                "parse_mode": "HTML",
            },
            timeout=15,
        ) as resp:
            data = await resp.json()
        if data.get("ok"):
            log(f"Channel ping OK -> {BIDS_CHANNEL}")
        else:
            log(f"CHANNEL SEND FAILED ({BIDS_CHANNEL}): {data}")
    except Exception as e:
        log(f"Channel ping exception: {e}")


async def monitor_loop() -> None:
    state = load_state()
    bid_prices: dict[str, float] = {
        k: float(v) for k, v in (state.get("bid_prices") or {}).items()
    }
    ton_events: set[str] = set(state["ton_events"])
    first_boot = len(bid_prices) == 0 and len(ton_events) == 0
    nft_cache: dict[str, str] = {}

    log(f"Monitor started | channel={BIDS_CHANNEL} | collection={FRAGMENT_COLLECTION}")
    async with aiohttp.ClientSession() as session:
        await ping_channel(session)

        while True:
            try:
                html_auctions, recent_top = await fetch_html_auctions(session)
                collection_bids = await fetch_collection_bids(session, nft_cache)

                if first_boot:
                    for uname, item in html_auctions.items():
                        bid_prices[uname] = item["price_ton"]
                    for cb in collection_bids:
                        ton_events.add(cb["event_id"])
                    first_boot = False
                    save_state(bid_prices, ton_events)
                    log(f"Baseline saved ({len(bid_prices)} auctions). Watching for new bids...")
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                for item in reversed(recent_top):
                    uname = item["clean_user"]
                    price = item["price_ton"]
                    prev_price = bid_prices.get(uname)
                    if prev_price is None:
                        bid_prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, item, prev_price=None, is_cheap=is_cheap)
                        log(f"NEW BID -> {target}: @{uname} ({price:g} TON)")
                        await asyncio.sleep(0.3)

                for uname, item in html_auctions.items():
                    price = item["price_ton"]
                    prev_price = bid_prices.get(uname)
                    if prev_price is None:
                        bid_prices[uname] = price
                    elif price > prev_price + 1e-9:
                        bid_prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, item, prev_price=prev_price, is_cheap=is_cheap)
                        log(f"BID RAISED -> {target}: @{uname} ({prev_price:g} -> {price:g} TON)")
                        await asyncio.sleep(0.3)

                for cb in reversed(collection_bids):
                    ev_id = cb["event_id"]
                    if ev_id in ton_events:
                        continue
                    ton_events.add(ev_id)
                    uname = cb["clean_user"]
                    price = cb["price_ton"]
                    prev_p = bid_prices.get(uname)

                    if prev_p is None or price > prev_p + 1e-9:
                        bid_prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, cb, prev_price=prev_p, is_cheap=is_cheap)
                        log(f"COLLECTION BID -> {target}: @{uname} ({price:g} TON)")
                        await asyncio.sleep(0.3)

                save_state(bid_prices, ton_events)
            except Exception as e:
                log(f"Monitor error: {e}")

            await asyncio.sleep(CHECK_INTERVAL)


async def health_check(_request: web.Request) -> web.Response:
    return web.Response(text="OK - Auction Bids Monitor (@awmlove)")


async def main() -> None:
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log(f"HTTP server running on port {PORT}")

    await monitor_loop()


if __name__ == "__main__":
    asyncio.run(main())
