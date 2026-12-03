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
MAX_PRICE_TON = float(os.environ.get("MAX_PRICE_TON", "0") or "0")
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "5") or "5")
PORT = int(os.environ.get("PORT", "10000") or "10000")

STATE_FILE = Path("bids_state.json")
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"


def log(msg: str) -> None:
    print(msg, flush=True)


def get_target_chat(price_ton: float) -> tuple[str, bool]:
    is_cheap = bool(ADMIN_CHAT_ID and MAX_PRICE_TON > 0 and 0 < price_ton <= MAX_PRICE_TON)
    return (ADMIN_CHAT_ID if is_cheap else BIDS_CHANNEL), is_cheap


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"prices": {}, "sent": []}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "prices": {k: float(v) for k, v in (data.get("prices") or {}).items()},
            "sent": list(data.get("sent") or []),
        }
    except Exception:
        return {"prices": {}, "sent": []}


def save_state(prices: dict[str, float], sent: set[str]) -> None:
    if len(prices) > 8000:
        keys = list(prices.keys())[-8000:]
        prices = {k: prices[k] for k in keys}
    trimmed_sent = list(sent)[-8000:]
    try:
        STATE_FILE.write_text(
            json.dumps({"prices": prices, "sent": trimmed_sent}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        log(f"State save warning: {e}")


def parse_fragment_html(html: str) -> list[dict]:
    if not html:
        return []
    results: list[dict] = []
    seen: set[str] = set()

    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, flags=re.DOTALL)
    for row in rows:
        u_match = re.search(r'href="/username/([a-zA-Z0-9_]+)"', row)
        if not u_match:
            continue
        uname = u_match.group(1).lower()
        if uname == "xxxtez" or uname in seen:
            continue

        # HTML teglarini olib tashlab toza matn olamiz
        clean_text = re.sub(r"<[^>]+>", " ", row)
        clean_text = re.sub(r"\s+", " ", clean_text).strip().lower()

        if "for sale" in clean_text or "sold" in clean_text or "unavailable" in clean_text:
            continue

        # Narxni topish
        p_match = re.search(r'tm-value[^>]*>\s*([\d,\.]+)\s*<', row)
        if not p_match:
            p_match = re.search(r"\b([\d,]+(?:\.\d+)?)\s*(?:ton|top bid|minimum bid)", clean_text)
        if not p_match:
            continue

        try:
            price_ton = float(p_match.group(1).replace(",", "").strip())
        except ValueError:
            continue
        if price_ton <= 0:
            continue

        # Real stavka borligini tekshirish ("top bid" yoki "X bid(s)", "minimum bid" emas)
        has_bid = (
            ("top bid" in clean_text or bool(re.search(r"\b[1-9]\d*\s+bids?\b", clean_text)))
            and "minimum bid" not in clean_text
        )

        seen.add(uname)
        results.append(
            {
                "clean_user": uname,
                "username": f"@{uname}",
                "price_ton": price_ton,
                "has_bid": has_bid,
                "details_url": f"https://fragment.com/username/{uname}",
                "store_url": "https://fragment.com/",
            }
        )
    return results


async def fetch_fragment_items(session: aiohttp.ClientSession) -> list[dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
    }
    merged: dict[str, dict] = {}

    try:
        async with session.get(
            "https://fragment.com/?sort=recent&filter=auction",
            headers=headers,
            timeout=15,
        ) as resp:
            status = resp.status
            html = await resp.text()
            if status != 200:
                log(f"Fragment HTTP {status}")
                return []

            for item in parse_fragment_html(html):
                merged[item["clean_user"]] = item

            hash_match = re.search(r'"apiUrl"\s*:\s*"\\/api\?hash=([a-zA-Z0-9]+)"', html)
            if not hash_match:
                hash_match = re.search(r"/api\?hash=([a-zA-Z0-9]+)", html)

            if hash_match:
                api_hash = hash_match.group(1)
                api_headers = {
                    **headers,
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://fragment.com/?sort=recent&filter=auction",
                }
                for sort_mode in ("recent", "ending"):
                    async with session.post(
                        f"https://fragment.com/api?hash={api_hash}",
                        data={
                            "type": "usernames",
                            "sort": sort_mode,
                            "filter": "auction",
                            "method": "searchAuctions",
                        },
                        headers=api_headers,
                        timeout=15,
                    ) as api_resp:
                        if api_resp.status == 200:
                            jdata = await api_resp.json(content_type=None)
                            body = jdata.get("body") or jdata.get("html") or ""
                            for item in parse_fragment_html(body):
                                old = merged.get(item["clean_user"])
                                if not old or item["price_ton"] > old["price_ton"]:
                                    merged[item["clean_user"]] = item
    except Exception as e:
        log(f"Fragment error: {e}")

    return list(merged.values())


def format_bid_text(bid: dict, prev_price: float | None = None, is_cheap: bool = False) -> str:
    cheap_prefix = "⚡ <b>LOW PRICE ALERT</b>\n" if is_cheap else ""
    prev_line = (
        f"Previous: <s>{prev_price:g} TON</s>\n"
        if prev_price and prev_price < bid["price_ton"]
        else ""
    )
    return (
        f"{cheap_prefix}"
        f"<b>Bid</b> 💰\n"
        f"Username: <code>{bid['username']}</code>\n"
        f"{prev_line}"
        f"Price: <b>{bid['price_ton']:g} TON</b>"
    )


async def send_bid(
    session: aiohttp.ClientSession,
    target_chat: str,
    bid: dict,
    prev_price: float | None = None,
    is_cheap: bool = False,
) -> None:
    payload = {
        "chat_id": target_chat,
        "text": format_bid_text(bid, prev_price=prev_price, is_cheap=is_cheap),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "View details ↗", "url": bid["details_url"]},
                    {"text": "NFT Store ↗", "url": bid["store_url"]},
                ]
            ]
        },
    }
    async with session.post(f"{TELEGRAM_API}/sendMessage", json=payload, timeout=20) as resp:
        data = await resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error ({target_chat}): {data}")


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
            log(f"Ping OK -> {BIDS_CHANNEL}")
        else:
            log(f"Ping FAILED -> {BIDS_CHANNEL}: {data}")
    except Exception as e:
        log(f"Ping exception: {e}")


async def monitor_loop() -> None:
    state = load_state()
    prices: dict[str, float] = state["prices"]
    sent: set[str] = set(state["sent"])
    loops = 0

    log(f"Started -> channel={BIDS_CHANNEL}")
    async with aiohttp.ClientSession() as session:
        await ping_channel(session)

        while True:
            try:
                loops += 1
                items = await fetch_fragment_items(session)
                with_bids = [x for x in items if x["has_bid"]]

                if loops % 6 == 1:
                    log(f"Loop #{loops}: total={len(items)}, with_bids={len(with_bids)}, sent={len(sent)}")

                # Birinchi siklda faqat eng oxirgi 5 ta real bidni ko'rsatadi,
                # qolganlarini bazaga yozadi (kanalni spam qilmaslik uchun)
                if len(sent) == 0 and with_bids:
                    for it in with_bids[5:]:
                        uname = it["clean_user"]
                        price = it["price_ton"]
                        prices[uname] = price
                        sent.add(f"{uname}:{price}")
                    to_process = list(reversed(with_bids[:5]))
                else:
                    to_process = list(reversed(items))

                for it in to_process:
                    uname = it["clean_user"]
                    price = it["price_ton"]
                    prev = prices.get(uname)
                    sig = f"{uname}:{price}"

                    if prev is None:
                        prices[uname] = price
                        if it["has_bid"] and sig not in sent:
                            sent.add(sig)
                            target, is_cheap = get_target_chat(price)
                            await send_bid(session, target, it, prev_price=None, is_cheap=is_cheap)
                            log(f"SENT BID -> {target}: @{uname} ({price:g} TON)")
                            await asyncio.sleep(0.35)
                    elif price > prev + 1e-9:
                        prices[uname] = price
                        if sig not in sent:
                            sent.add(sig)
                            target, is_cheap = get_target_chat(price)
                            await send_bid(session, target, it, prev_price=prev, is_cheap=is_cheap)
                            log(f"SENT RAISED -> {target}: @{uname} ({prev:g} -> {price:g} TON)")
                            await asyncio.sleep(0.35)

                save_state(prices, sent)
            except Exception as e:
                log(f"Monitor error: {e}")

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
    log(f"HTTP server running on {PORT}")
    await monitor_loop()


if __name__ == "__main__":
    asyncio.run(main())
