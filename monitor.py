import asyncio
import json
import os
import re
from pathlib import Path
import aiohttp
from aiohttp import web

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
# Stavkalar (bids) -> @awmlove
AUCTION_BIDS_CHANNEL = os.environ.get("AUCTION_BIDS_CHANNEL", "@awmlove").strip()
FRAGMENT_COLLECTION = os.environ.get(
    "FRAGMENT_COLLECTION",
    "EQCA14o1-de8aiPi4QWNz9gmxGeVn7oAChqsHM_-D6wKzOek",
).strip()
TONAPI_KEY = os.environ.get("TONAPI_KEY", "").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
MAX_PRICE_TON = float(os.environ.get("MAX_PRICE_TON", "0"))
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "5"))
PORT = int(os.environ.get("PORT", "10000"))

STATE_FILE = Path("auction_state.json")
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"


def log(msg: str) -> None:
    print(msg, flush=True)


def get_target_chat(price_ton: float) -> tuple[str, bool]:
    is_cheap = bool(ADMIN_CHAT_ID and MAX_PRICE_TON > 0 and 0 < price_ton <= MAX_PRICE_TON)
    return (ADMIN_CHAT_ID if is_cheap else AUCTION_BIDS_CHANNEL), is_cheap


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"listed_seen": [], "bid_prices": {}, "ton_events": [], "last_update_id": 0}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "listed_seen": data.get("listed_seen", []),
            "bid_prices": data.get("bid_prices", {}),
            "ton_events": data.get("ton_events", []),
            "last_update_id": data.get("last_update_id", 0),
        }
    except Exception:
        return {"listed_seen": [], "bid_prices": {}, "ton_events": [], "last_update_id": 0}


def save_state(
    listed_seen: set[str],
    bid_prices: dict[str, float],
    ton_events: set[str],
    last_update_id: int,
) -> None:
    trimmed_listed = list(listed_seen)[-6000:]
    trimmed_ton = list(ton_events)[-4000:]
    if len(bid_prices) > 6000:
        keys = list(bid_prices.keys())[-6000:]
        bid_prices = {k: bid_prices[k] for k in keys}
    STATE_FILE.write_text(
        json.dumps(
            {
                "listed_seen": trimmed_listed,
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
            "Welcome to Fragment Live Auction Monitor! 👋\n\n"
            f"Subscribe to {AUCTION_BIDS_CHANNEL} to receive instant real-time bid alerts:\n"
            f"• Live Bids: {AUCTION_BIDS_CHANNEL}"
        ),
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "🔥 Live Bids (@awmlove)", "url": "https://t.me/awmlove"}],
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

            sub_bids = await is_user_subscribed(session, user_id, AUCTION_BIDS_CHANNEL) if user_id else False

            if cb_id:
                await session.post(
                    f"{TELEGRAM_API}/answerCallbackQuery",
                    json={
                        "callback_query_id": cb_id,
                        "text": (
                            "Subscribed to @awmlove!"
                            if sub_bids
                            else "Please subscribe to @awmlove first."
                        ),
                        "show_alert": not sub_bids,
                    },
                    timeout=10,
                )

            if cb_chat_id and sub_bids:
                await session.post(
                    f"{TELEGRAM_API}/sendMessage",
                    json={
                        "chat_id": cb_chat_id,
                        "text": (
                            "You are subscribed to @awmlove! ✅\n\n"
                            "Live auction bids will appear there:"
                        ),
                        "reply_markup": {
                            "inline_keyboard": [
                                [{"text": "🔥 Live Bids (@awmlove)", "url": "https://t.me/awmlove"}]
                            ]
                        },
                    },
                    timeout=15,
                )

    return last_update_id


def parse_row(row_html: str) -> dict | None:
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


async def fetch_page_rows(session: aiohttp.ClientSession, url: str, limit: int = 30) -> list[dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Cache-Control": "no-cache",
    }
    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                log(f"Fragment HTTP {resp.status}: {url}")
                return []
            html = await resp.text()
    except Exception as e:
        log(f"Fetch error ({url}): {e}")
        return []

    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.DOTALL)
    items: list[dict] = []
    for row in rows:
        parsed = parse_row(row)
        if parsed:
            items.append(parsed)
            if len(items) >= limit:
                break
    return items


async def fetch_ton_live_bids(session: aiohttp.ClientSession) -> list[dict]:
    headers = {"Accept": "application/json"}
    if TONAPI_KEY:
        headers["Authorization"] = f"Bearer {TONAPI_KEY}"

    url = f"https://tonapi.io/v2/accounts/{FRAGMENT_COLLECTION}/events?limit=20"
    try:
        async with session.get(url, headers=headers, timeout=12) as resp:
            if resp.status != 200:
                return []
            data = await resp.json()
    except Exception:
        return []

    bids: list[dict] = []
    for ev in data.get("events", []):
        event_id = ev.get("event_id", "")
        if not event_id:
            continue
        for action in ev.get("actions", []):
            sc = action.get("SmartContractExec") or {}
            nft_p = action.get("NftPurchase") or {}
            nft_t = action.get("NftItemTransfer") or {}
            nft_obj = nft_p.get("nft") or nft_t.get("nft") or {}
            meta = nft_obj.get("metadata") or {}
            raw_name = (nft_obj.get("dns") or meta.get("name") or "").strip()
            if not raw_name:
                continue

            clean_user = raw_name.lstrip("@").lower()
            amount_obj = nft_p.get("amount") or {}
            nano = float(amount_obj.get("value") or sc.get("ton_attached") or 0)
            price_ton = nano / 1_000_000_000
            if price_ton < 1:
                continue

            bids.append(
                {
                    "event_id": event_id,
                    "clean_user": clean_user,
                    "username": f"@{clean_user}",
                    "price_ton": round(price_ton, 2),
                    "details_url": f"https://fragment.com/username/{clean_user}",
                    "store_url": "https://fragment.com/",
                }
            )
    return bids


def format_post(ev: dict, prev_price: float | None = None, is_cheap: bool = False) -> str:
    price_str = f"{ev['price_ton']:g} TON"
    cheap_line = "⚡ <b>LOW PRICE ALERT</b>\n" if is_cheap else ""
    prev_line = (
        f"Previous: <s>{prev_price:g} TON</s>\n"
        if prev_price and prev_price < ev["price_ton"]
        else ""
    )
    return (
        f"{cheap_line}"
        f"🔥 <b>New Bid Placed!</b>\n"
        f"Username: <code>{ev['username']}</code>\n"
        f"{prev_line}"
        f"Current Bid: <b>{price_str}</b>"
    )


async def send_post(
    session: aiohttp.ClientSession,
    target_chat_id: str,
    ev: dict,
    prev_price: float | None = None,
    is_cheap: bool = False,
) -> None:
    payload = {
        "chat_id": target_chat_id,
        "text": format_post(ev, prev_price=prev_price, is_cheap=is_cheap),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "View Auction ↗", "url": ev["details_url"]},
                    {"text": "Fragment ↗", "url": ev["store_url"]},
                ]
            ]
        },
    }
    async with session.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=20) as resp:
        data = await resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error ({target_chat_id}): {data}")


async def verify_and_ping_channel(session: aiohttp.ClientSession) -> None:
    try:
        async with session.post(
            f"{TELEGRAM_API}/sendMessage",
            json={
                "chat_id": AUCTION_BIDS_CHANNEL,
                "text": "✅ <b>Monitor connected and active!</b>",
                "parse_mode": "HTML",
            },
            timeout=15,
        ) as resp:
            data = await resp.json()
        if data.get("ok"):
            log(f"Startup ping OK -> {AUCTION_BIDS_CHANNEL}")
        else:
            log(f"CHANNEL SEND FAILED ({AUCTION_BIDS_CHANNEL}): {data}")
    except Exception as e:
        log(f"Channel ping exception ({AUCTION_BIDS_CHANNEL}): {e}")


async def monitor_loop() -> None:
    state = load_state()
    listed_seen: set[str] = set(state["listed_seen"])
    bid_prices: dict[str, float] = {
        k: float(v) for k, v in (state.get("bid_prices") or {}).items()
    }
    ton_events: set[str] = set(state["ton_events"])
    last_update_id: int = state["last_update_id"]
    first_boot = len(listed_seen) == 0 and len(bid_prices) == 0

    log(f"Fragment Live Bids Monitor started -> {AUCTION_BIDS_CHANNEL}")
    async with aiohttp.ClientSession() as session:
        await verify_and_ping_channel(session)

        while True:
            try:
                last_update_id = await handle_telegram_updates(session, last_update_id)

                listed_items = await fetch_page_rows(
                    session,
                    "https://fragment.com/?sort=listed&filter=auction",
                    limit=15,
                )
                ending_items = await fetch_page_rows(
                    session,
                    "https://fragment.com/?sort=ending&filter=auction",
                    limit=35,
                )
                price_desc_items = await fetch_page_rows(
                    session,
                    "https://fragment.com/?sort=price_desc&filter=auction",
                    limit=25,
                )
                ton_bids = await fetch_ton_live_bids(session)

                all_bid_candidates: dict[str, dict] = {}
                for it in listed_items + ending_items + price_desc_items:
                    u = it["clean_user"]
                    ex = all_bid_candidates.get(u)
                    if not ex or it["price_ton"] > ex["price_ton"]:
                        all_bid_candidates[u] = it

                if first_boot:
                    for it in listed_items:
                        listed_seen.add(it["clean_user"])
                    for u, it in all_bid_candidates.items():
                        bid_prices[u] = it["price_ton"]
                    for tb in ton_bids:
                        ton_events.add(tb["event_id"])
                    first_boot = False
                    save_state(listed_seen, bid_prices, ton_events, last_update_id)
                    log(
                        f"Baseline saved: {len(listed_seen)} listed, {len(bid_prices)} tracked auctions."
                    )
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                for it in reversed(listed_items):
                    uname = it["clean_user"]
                    if uname not in listed_seen:
                        listed_seen.add(uname)
                    if uname not in bid_prices:
                        bid_prices[uname] = it["price_ton"]

                # 1) STAVKA KO'TARILISHI (HTML) -> @awmlove
                for uname, it in all_bid_candidates.items():
                    price = it["price_ton"]
                    prev_price = bid_prices.get(uname)

                    if prev_price is None:
                        bid_prices[uname] = price
                        if it["has_bid_tag"] and uname in listed_seen:
                            target, is_cheap = get_target_chat(price)
                            await send_post(session, target, it, prev_price=None, is_cheap=is_cheap)
                            log(f"FIRST BID -> {target}: @{uname} ({price:g} TON)")
                            await asyncio.sleep(0.3)
                        continue

                    if price > prev_price + 1e-9:
                        bid_prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_post(
                            session,
                            target,
                            it,
                            prev_price=prev_price,
                            is_cheap=is_cheap,
                        )
                        log(f"BID UP -> {target}: @{uname} ({prev_price:g} -> {price:g} TON)")
                        await asyncio.sleep(0.3)

                # 2) TON BLOKCHEYN JONLI STAVKALAR -> @awmlove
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
                        await send_post(
                            session,
                            target,
                            tb,
                            prev_price=prev_p,
                            is_cheap=is_cheap,
                        )
                        log(f"TON LIVE BID -> {target}: @{uname} ({price:g} TON)")
                        await asyncio.sleep(0.3)

                save_state(listed_seen, bid_prices, ton_events, last_update_id)
            except Exception as e:
                log(f"Monitor error: {e}")

            await asyncio.sleep(CHECK_INTERVAL)


async def health_check(_request: web.Request) -> web.Response:
    return web.Response(text="OK - Live Auction Monitor (@awmlove)")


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
