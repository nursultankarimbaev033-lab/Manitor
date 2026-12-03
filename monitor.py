import asyncio
import json
import os
import re
from pathlib import Path
import aiohttp
from aiohttp import web

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
BIDS_CHANNEL = os.environ.get("AUCTION_BIDS_CHANNEL", "@awmlove").strip()
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
MAX_PRICE_TON = float(os.environ.get("MAX_PRICE_TON", "0"))
FRAGMENT_COLLECTION = os.environ.get(
    "FRAGMENT_COLLECTION",
    "EQCA14o1-de8aiPi4QWNz9gmxGeVn7oAChqsHM_-D6wKzOek",
).strip()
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
        return {"prices": {}, "seen_events": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "prices": data.get("prices", {}),
            "seen_events": data.get("seen_events", []),
        }
    except Exception:
        return {"prices": {}, "seen_events": []}


def save_state(prices: dict[str, float], seen_events: set[str]) -> None:
    trimmed_events = list(seen_events)[-5000:]
    if len(prices) > 8000:
        keys = list(prices.keys())[-8000:]
        prices = {k: prices[k] for k in keys}
    STATE_FILE.write_text(
        json.dumps(
            {
                "prices": prices,
                "seen_events": trimmed_events,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def parse_html_row(row_html: str) -> dict | None:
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
    if uname == "xxxtez":
        return None

    try:
        price_ton = float(price_match.group(1).replace(",", "").strip())
    except ValueError:
        return None
    if price_ton <= 0:
        return None

    has_bid = ("top bid" in lower_row) or bool(re.search(r"\b[1-9]\d*\s+bids?\b", lower_row))

    return {
        "clean_user": uname,
        "username": f"@{uname}",
        "price_ton": price_ton,
        "has_bid": has_bid,
        "url": f"https://fragment.com/username/{uname}",
    }


async def fetch_html_items(session: aiohttp.ClientSession) -> dict[str, dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Cache-Control": "no-cache",
    }
    items: dict[str, dict] = {}
    urls = [
        "https://fragment.com/?sort=recent&filter=auction",
        "https://fragment.com/?sort=ending&filter=auction",
        "https://fragment.com/?sort=price_desc&filter=auction",
    ]
    for url in urls:
        try:
            async with session.get(url, headers=headers, timeout=15) as resp:
                if resp.status != 200:
                    log(f"HTML status {resp.status} -> {url}")
                    continue
                html = await resp.text()
        except Exception as e:
            log(f"HTML fetch error: {e}")
            continue

        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.DOTALL)
        for row in rows[:50]:
            parsed = parse_html_row(row)
            if not parsed:
                continue
            uname = parsed["clean_user"]
            existing = items.get(uname)
            if not existing or parsed["price_ton"] > existing["price_ton"]:
                items[uname] = parsed
    return items


async def fetch_tonapi_items(session: aiohttp.ClientSession) -> list[dict]:
    if not FRAGMENT_COLLECTION:
        return []
    headers = {"Accept": "application/json"}
    if TONAPI_KEY:
        headers["Authorization"] = f"Bearer {TONAPI_KEY}"

    url = f"https://tonapi.io/v2/accounts/{FRAGMENT_COLLECTION}/events?limit=30"
    try:
        async with session.get(url, headers=headers, timeout=12) as resp:
            if resp.status != 200:
                log(f"TonAPI status {resp.status}")
                return []
            data = await resp.json()
    except Exception as e:
        log(f"TonAPI error: {e}")
        return []

    found: list[dict] = []
    for ev in data.get("events", []):
        event_id = ev.get("event_id", "")
        if not event_id:
            continue

        for action in ev.get("actions", []):
            action_type = (action.get("type") or "").lower()
            sc = action.get("SmartContractExec") or {}
            nft_p = action.get("NftPurchase") or {}
            nft_t = action.get("NftItemTransfer") or {}
            ton_tr = action.get("TonTransfer") or {}

            nft_obj = nft_p.get("nft") or nft_t.get("nft") or {}
            meta = nft_obj.get("metadata") or {}
            raw_name = (nft_obj.get("dns") or meta.get("name") or "").strip()

            if not raw_name:
                comment = (ton_tr.get("comment") or sc.get("payload") or "").strip()
                m = re.search(r"@?([a-zA-Z0-9_]{4,32})", comment)
                if m and (comment.startswith("@") or "bid" in comment.lower()):
                    raw_name = m.group(1)

            if not raw_name:
                continue

            clean_user = raw_name.lstrip("@").lower()
            if clean_user == "xxxtez":
                continue

            amount_obj = nft_p.get("amount") or {}
            nano = float(
                amount_obj.get("value")
                or sc.get("ton_attached")
                or ton_tr.get("amount")
                or 0
            )
            price_ton = nano / 1_000_000_000
            if price_ton <= 0:
                continue

            found.append(
                {
                    "event_id": event_id,
                    "action_type": action_type,
                    "clean_user": clean_user,
                    "username": f"@{clean_user}",
                    "price_ton": round(price_ton, 2),
                    "url": f"https://fragment.com/username/{clean_user}",
                }
            )
    return found


def format_message(item: dict, prev_price: float | None = None, is_cheap: bool = False) -> str:
    price_str = f"{item['price_ton']:g} TON"
    cheap_line = "⚡ <b>LOW PRICE ALERT</b>\n" if is_cheap else ""
    prev_line = (
        f"📉 Oldingi narx: <s>{prev_price:g} TON</s>\n"
        if prev_price and prev_price < item["price_ton"]
        else ""
    )
    return (
        f"{cheap_line}"
        f"🔥💎 <b>YANGI STAVKA!</b> 💎🔥\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 Username: <code>{item['username']}</code>\n"
        f"{prev_line}"
        f"💰 Stavka: <b>{price_str}</b> ⚡\n"
        f"━━━━━━━━━━━━━━━━━━"
    )


async def send_alert(
    session: aiohttp.ClientSession,
    chat_id: str,
    item: dict,
    prev_price: float | None = None,
    is_cheap: bool = False,
) -> None:
    payload = {
        "chat_id": chat_id,
        "text": format_message(item, prev_price=prev_price, is_cheap=is_cheap),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": "🚀 Fragmentda ko'rish ↗", "url": item["url"]}]
            ]
        },
    }
    async with session.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=20) as resp:
        data = await resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram send error ({chat_id}): {data}")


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
            log(f"CHANNEL PING FAILED ({BIDS_CHANNEL}): {data}")
    except Exception as e:
        log(f"Channel ping exception: {e}")


async def monitor_loop() -> None:
    state = load_state()
    prices: dict[str, float] = {k: float(v) for k, v in (state.get("prices") or {}).items()}
    seen_events: set[str] = set(state.get("seen_events") or [])
    first_boot = len(prices) == 0 and len(seen_events) == 0
    loops = 0

    log(f"Started -> channel={BIDS_CHANNEL}")
    async with aiohttp.ClientSession() as session:
        await ping_channel(session)

        while True:
            try:
                loops += 1
                html_items = await fetch_html_items(session)
                ton_items = await fetch_tonapi_items(session)

                if loops % 6 == 1:
                    log(
                        f"Check #{loops}: html={len(html_items)}, tonapi={len(ton_items)}, tracked={len(prices)}"
                    )

                if first_boot:
                    for uname, item in html_items.items():
                        prices[uname] = item["price_ton"]
                    for ti in ton_items:
                        seen_events.add(ti["event_id"])
                    first_boot = False
                    save_state(prices, seen_events)
                    log(f"Baseline ready ({len(prices)} items). Waiting for new bids...")
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                for uname, item in html_items.items():
                    price = item["price_ton"]
                    prev = prices.get(uname)
                    if prev is None:
                        prices[uname] = price
                        if item["has_bid"]:
                            target, is_cheap = get_target_chat(price)
                            await send_alert(session, target, item, prev_price=None, is_cheap=is_cheap)
                            log(f"SENT HTML NEW BID -> {target}: @{uname} ({price:g} TON)")
                            await asyncio.sleep(0.3)
                    elif price > prev + 1e-9:
                        prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_alert(session, target, item, prev_price=prev, is_cheap=is_cheap)
                        log(f"SENT HTML BID UP -> {target}: @{uname} ({prev:g} -> {price:g} TON)")
                        await asyncio.sleep(0.3)

                for ti in reversed(ton_items):
                    ev_id = ti["event_id"]
                    if ev_id in seen_events:
                        continue
                    seen_events.add(ev_id)
                    uname = ti["clean_user"]
                    price = ti["price_ton"]
                    prev = prices.get(uname)
                    if prev is None or price > prev + 1e-9:
                        prices[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_alert(session, target, ti, prev_price=prev, is_cheap=is_cheap)
                        log(f"SENT TONAPI BID -> {target}: @{uname} ({price:g} TON)")
                        await asyncio.sleep(0.3)

                save_state(prices, seen_events)
            except Exception as e:
                log(f"Loop error: {e}")

            await asyncio.sleep(CHECK_INTERVAL)


async def health_check(_request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def main() -> None:
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log(f"Web server listening on {PORT}")
    await monitor_loop()


if __name__ == "__main__":
    asyncio.run(main())
