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
        return {"bid_prices": {}, "ton_events": [], "last_update_id": 0}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "bid_prices": data.get("bid_prices", {}),
            "ton_events": data.get("ton_events", []),
            "last_update_id": data.get("last_update_id", 0),
        }
    except Exception:
        return {"bid_prices": {}, "ton_events": [], "last_update_id": 0}


def save_state(bid_prices: dict[str, float], ton_events: set[str], last_update_id: int) -> None:
    trimmed_ton = list(ton_events)[-5000:]
    if len(bid_prices) > 8000:
        keys = list(bid_prices.keys())[-8000:]
        bid_prices = {k: bid_prices[k] for k in keys}
    STATE_FILE.write_text(
        json.dumps(
            {
                "bid_prices": bid_prices,
                "ton_events": trimmed_ton,
                "last_update_id": last_update_id,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


async def send_start_menu(session: aiohttp.ClientSession, chat_id: int) -> None:
    payload = {
        "chat_id": chat_id,
        "text": (
            "👋 Welcome to Fragment Live Auction Bids! 🔥\n\n"
            f"📢 Please subscribe to {BIDS_CHANNEL} to get instant alerts whenever a new bid is placed."
        ),
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "🔥 Join @awmlove", "url": "https://t.me/awmlove"}],
                [{"text": "✅ Check Subscription", "callback_data": "check_sub"}],
            ]
        },
    }
    async with session.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=15):
        pass


async def is_user_subscribed(session: aiohttp.ClientSession, user_id: int, channel: str) -> bool:
    try:
        async with session.get(
            f"{TELEGRAM_API}/getChatMember",
            params={"chat_id": channel, "user_id": user_id},
            timeout=10,
        ) as resp:
            data = await resp.json()
        if not data.get("ok"):
            return False
        status = (data.get("result") or {}).get("status", "")
        return status in {"creator", "administrator", "member", "restricted"}
    except Exception:
        return False


async def handle_telegram_updates(session: aiohttp.ClientSession, last_update_id: int) -> int:
    url = f"{TELEGRAM_API}/getUpdates"
    params = {"offset": last_update_id + 1, "timeout": 1}
    try:
        async with session.get(url, params=params, timeout=15) as resp:
            data = await resp.json()
    except Exception:
        return last_update_id

    if not data.get("ok"):
        return last_update_id

    for update in data.get("result", []):
        upd_id = update.get("update_id", last_update_id)
        if upd_id > last_update_id:
            last_update_id = upd_id

        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        chat = message.get("chat") or {}
        chat_id = chat.get("id")

        if chat_id and chat.get("type") == "private" and text.startswith("/start"):
            await send_start_menu(session, chat_id)

        callback = update.get("callback_query") or {}
        if callback.get("data") == "check_sub":
            cb_id = callback.get("id")
            from_user = callback.get("from") or {}
            user_id = from_user.get("id")
            cb_chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")

            sub = await is_user_subscribed(session, user_id, BIDS_CHANNEL) if user_id else False

            if cb_id:
                await session.post(
                    f"{TELEGRAM_API}/answerCallbackQuery",
                    json={
                        "callback_query_id": cb_id,
                        "text": "Subscribed to @awmlove!" if sub else "Please subscribe to @awmlove first.",
                        "show_alert": not sub,
                    },
                    timeout=10,
                )

            if cb_chat_id and sub:
                await session.post(
                    f"{TELEGRAM_API}/sendMessage",
                    json={
                        "chat_id": cb_chat_id,
                        "text": "✅ You are subscribed to @awmlove! 🔥\n\nLive auction bids will appear there.",
                        "reply_markup": {
                            "inline_keyboard": [
                                [{"text": "🔥 Open @awmlove", "url": "https://t.me/awmlove"}]
                            ]
                        },
                    },
                    timeout=15,
                )

    return last_update_id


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

    has_bid_tag = bool(
        "top bid" in lower_row
        or re.search(r"\b[1-9]\d*\s+bids?\b", lower_row)
    )

    return {
        "clean_user": uname,
        "username": f"@{uname}",
        "price_ton": price_ton,
        "has_bid_tag": has_bid_tag,
        "details_url": f"https://fragment.com/username/{uname}",
        "store_url": "https://fragment.com/",
    }


async def fetch_html_auctions(session: aiohttp.ClientSession) -> dict[str, dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Cache-Control": "no-cache",
    }
    auctions: dict[str, dict] = {}
    urls = [
        "https://fragment.com/?sort=recent&filter=auction",
        "https://fragment.com/?sort=ending&filter=auction",
        "https://fragment.com/?sort=listed&filter=auction",
        "https://fragment.com/?sort=price_desc&filter=auction",
    ]

    for url in urls:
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
        for row in rows[:50]:
            parsed = parse_auction_row(row)
            if not parsed:
                continue
            uname = parsed["clean_user"]
            existing = auctions.get(uname)
            if not existing or parsed["price_ton"] > existing["price_ton"]:
                auctions[uname] = parsed

    return auctions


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


async def fetch_ton_bids(session: aiohttp.ClientSession, nft_cache: dict[str, str]) -> list[dict]:
    headers = {"Accept": "application/json"}
    if TONAPI_KEY:
        headers["Authorization"] = f"Bearer {TONAPI_KEY}"

    url = f"https://tonapi.io/v2/accounts/{FRAGMENT_COLLECTION}/events?limit=25"
    try:
        async with session.get(url, headers=headers, timeout=12) as resp:
            if resp.status != 200:
                log(f"TonAPI HTTP {resp.status}")
                return []
            data = await resp.json()
    except Exception as e:
        log(f"TonAPI error: {e}")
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
                    or (ton_tr.get("recipient") or {}).get("address")
                    or ""
                )
                if nft_addr and nft_addr != FRAGMENT_COLLECTION:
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
    last_update_id: int = state["last_update_id"]
    first_boot = len(bid_prices) == 0 and len(ton_events) == 0
    nft_cache: dict[str, str] = {}

    log(f"Live Auction Bids Monitor started -> channel: {BIDS_CHANNEL}")
    async with aiohttp.ClientSession() as session:
        await ping_channel(session)

        while True:
            try:
                last_update_id = await handle_telegram_updates(session, last_update_id)
                html_auctions = await fetch_html_auctions(session)
                ton_bids = await fetch_ton_bids(session, nft_cache)

                if first_boot:
                    for uname, item in html_auctions.items():
                        bid_prices[uname] = item["price_ton"]
                    for tb in ton_bids:
                        ton_events.add(tb["event_id"])
                    first_boot = False
                    save_state(bid_prices, ton_events, last_update_id)
                    log(f"Baseline saved ({len(bid_prices)} auctions). Watching for new bids...")
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                for uname, item in html_auctions.items():
                    price = item["price_ton"]
                    prev_price = bid_prices.get(uname)

                    if prev_price is None:
                        bid_prices[uname] = price
                        if item["has_bid_tag"]:
                            target, is_cheap = get_target_chat(price)
                            await send_bid_alert(session, target, item, prev_price=None, is_cheap=is_cheap)
                            log(f"FIRST BID -> {target}: @{uname} ({price:g} TON)")
                            await asyncio.sleep(0.3)
                    elif price > prev_price + 1e-9:
                        bid_prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, item, prev_price=prev_price, is_cheap=is_cheap)
                        log(f"BID RAISED -> {target}: @{uname} ({prev_price:g} -> {price:g} TON)")
                        await asyncio.sleep(0.3)

                for tb in reversed(ton_bids):
                    ev_id = tb["event_id"]
                    if ev_id in ton_events:
                        continue
                    ton_events.add(ev_id)
                    uname = tb["clean_user"]
                    price = tb["price_ton"]
                    prev_p = bid_prices.get(uname)

                    if prev_p is None or price > prev_p + 1e-9:
                        bid_prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, tb, prev_price=prev_p, is_cheap=is_cheap)
                        log(f"TON BID -> {target}: @{uname} ({price:g} TON)")
                        await asyncio.sleep(0.3)

                save_state(bid_prices, ton_events, last_update_id)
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
