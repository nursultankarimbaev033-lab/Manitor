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
FRAGMENT_COLLECTION = os.environ.get("FRAGMENT_COLLECTION", "").strip()
TONAPI_KEY = os.environ.get("TONAPI_KEY", "").strip()
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "4"))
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
        return {"active_bids": {}, "ton_events": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "active_bids": data.get("active_bids", {}),
            "ton_events": data.get("ton_events", []),
        }
    except Exception:
        return {"active_bids": {}, "ton_events": []}


def save_state(active_bids: dict[str, float], ton_events: set[str]) -> None:
    trimmed_ton = list(ton_events)[-5000:]
    if len(active_bids) > 8000:
        keys = list(active_bids.keys())[-8000:]
        active_bids = {k: active_bids[k] for k in keys}
    STATE_FILE.write_text(
        json.dumps(
            {
                "active_bids": active_bids,
                "ton_events": trimmed_ton,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def parse_bid_row(row_html: str) -> dict | None:
    """Faqat real stavka (bid) tikilgan auktsion qatorlarini ajratib oladi."""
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

    # Kimdir stavka tikkanini bildiruvchi belgi:
    # "Top bid" yoki kamida "1 bid" / "2 bids" bo'lishi shart.
    # Agar "Minimum bid" bo'lsa, demak hali hech kim stavka tikmagan!
    bids_count_match = re.search(r"\b([1-9]\d*)\s+bids?\b", lower_row)
    has_real_bid = ("top bid" in lower_row) or bool(bids_count_match)

    if not has_real_bid:
        return None

    uname = user_match.group(1).lower()
    try:
        price_ton = float(price_match.group(1).replace(",", "").strip())
    except ValueError:
        return None
    if price_ton <= 0:
        return None

    bids_count = int(bids_count_match.group(1)) if bids_count_match else 1

    return {
        "clean_user": uname,
        "username": f"@{uname}",
        "price_ton": price_ton,
        "bids_count": bids_count,
        "details_url": f"https://fragment.com/username/{uname}",
        "store_url": "https://fragment.com/",
    }


async def fetch_real_bids(session: aiohttp.ClientSession) -> list[dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    found: dict[str, dict] = {}

    urls = [
        "https://fragment.com/?sort=recent&filter=auction",
        "https://fragment.com/?sort=ending&filter=auction",
        "https://fragment.com/?sort=listed&filter=auction",
        "https://fragment.com/?sort=price_asc&filter=auction",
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
        for row in rows[:60]:
            parsed = parse_bid_row(row)
            if not parsed:
                continue
            uname = parsed["clean_user"]
            existing = found.get(uname)
            if not existing or parsed["price_ton"] > existing["price_ton"]:
                found[uname] = parsed

    return list(found.values())


def format_bid_message(ev: dict, prev_price: float | None = None, is_cheap: bool = False) -> str:
    price_str = f"{ev['price_ton']:g} TON"
    cheap_line = "⚡ <b>ARZON STAVKA!</b>\n" if is_cheap else ""
    prev_line = (
        f"📉 Oldingi stavka: <s>{prev_price:g} TON</s>\n"
        if prev_price and prev_price < ev["price_ton"]
        else ""
    )
    return (
        f"{cheap_line}"
        f"🔥💎 <b>YANGI STAVKA (BID)!</b> 💎🔥\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 Username: <code>{ev['username']}</code>\n"
        f"{prev_line}"
        f"💰 Tikilgan summa: <b>{price_str}</b> ⚡\n"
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
                    {"text": "🚀 Stavka qo'yish ↗", "url": ev["details_url"]},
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
    active_bids: dict[str, float] = {
        k: float(v) for k, v in (state.get("active_bids") or {}).items()
    }
    ton_events: set[str] = set(state["ton_events"])
    first_boot = len(active_bids) == 0
    loops = 0

    log(f"Monitor started | channel={BIDS_CHANNEL}")
    async with aiohttp.ClientSession() as session:
        await ping_channel(session)

        while True:
            try:
                loops += 1
                real_bids = await fetch_real_bids(session)

                if loops % 8 == 1:
                    log(f"Status: active_bid_lots={len(real_bids)}, tracked={len(active_bids)}")

                if first_boot:
                    # Birinchi ishga tushganda mavjud eski stavkalarni yozib oladi,
                    # shundan keyin har bir yangi 1-stavka yoki oshirilgan stavkani kanalga tashlaydi
                    for item in real_bids:
                        active_bids[item["clean_user"]] = item["price_ton"]
                    first_boot = False
                    save_state(active_bids, ton_events)
                    log(f"Baseline saved ({len(active_bids)} active bids). Watching for new bids...")
                    await asyncio.sleep(CHECK_INTERVAL)
                    continue

                for item in reversed(real_bids):
                    uname = item["clean_user"]
                    price = item["price_ton"]
                    prev_price = active_bids.get(uname)

                    # 1) Bozorda turgan userga kimdir birinchi marta stavka tikdi!
                    if prev_price is None:
                        active_bids[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, item, prev_price=None, is_cheap=is_cheap)
                        log(f"1ST BID -> {target}: @{uname} = {price:g} TON")
                        await asyncio.sleep(0.3)

                    # 2) Mavjud stavka ustiga kimdir kattaroq stavka tikdi!
                    elif price > prev_price + 1e-9:
                        active_bids[uname] = price
                        target, is_cheap = get_target_chat(price)
                        await send_bid_alert(session, target, item, prev_price=prev_price, is_cheap=is_cheap)
                        log(f"RAISED BID -> {target}: @{uname} ({prev_price:g} -> {price:g} TON)")
                        await asyncio.sleep(0.3)

                save_state(active_bids, ton_events)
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
