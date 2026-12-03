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
FRAGMENT_COLLECTION = os.environ.get("FRAGMENT_COLLECTION", "").strip()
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


def load_state() -> set[str]:
    if not STATE_FILE.exists():
        return set()
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return set(data.get("sent_keys") or [])
    except Exception:
        return set()


def save_state(sent_keys: set[str]) -> None:
    trimmed = list(sent_keys)[-6000:]
    STATE_FILE.write_text(
        json.dumps({"sent_keys": trimmed}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


async def resolve_nft_name(
    session: aiohttp.ClientSession,
    address: str,
    headers: dict,
    cache: dict[str, str],
) -> str:
    if not address:
        return ""
    if address in cache:
        return cache[address]
    try:
        async with session.get(
            f"https://tonapi.io/v2/nfts/{address}",
            headers=headers,
            timeout=10,
        ) as resp:
            if resp.status != 200:
                cache[address] = ""
                return ""
            data = await resp.json()
        meta = data.get("metadata") or {}
        name = (data.get("dns") or meta.get("name") or "").strip().lstrip("@").lower()
        cache[address] = name
        return name
    except Exception:
        cache[address] = ""
        return ""


async def fetch_tonapi_bids(session: aiohttp.ClientSession, nft_cache: dict[str, str]) -> list[dict]:
    if not FRAGMENT_COLLECTION or not re.match(r"^[EUk0-9a-zA-Z_-]{40,66}$", FRAGMENT_COLLECTION):
        return []

    headers = {"Accept": "application/json"}
    if TONAPI_KEY:
        headers["Authorization"] = f"Bearer {TONAPI_KEY}"

    url = f"https://tonapi.io/v2/accounts/{FRAGMENT_COLLECTION}/events?limit=30"
    try:
        async with session.get(url, headers=headers, timeout=12) as resp:
            if resp.status != 200:
                body = await resp.text()
                log(f"TonAPI HTTP {resp.status}: {body[:120]}")
                return []
            data = await resp.json()
    except Exception as e:
        log(f"TonAPI error: {e}")
        return []

    bids: list[dict] = []
    for ev in data.get("events", []):
        event_id = ev.get("event_id", "")
        if not event_id:
            continue

        for idx, action in enumerate(ev.get("actions", [])):
            sc = action.get("SmartContractExec") or {}
            nft_p = action.get("NftPurchase") or {}
            nft_t = action.get("NftItemTransfer") or {}
            ton_tr = action.get("TonTransfer") or {}

            nft_obj = nft_p.get("nft") or nft_t.get("nft") or {}
            meta = nft_obj.get("metadata") or {}
            raw_name = (nft_obj.get("dns") or meta.get("name") or "").strip()

            if not raw_name:
                comment = (ton_tr.get("comment") or sc.get("payload") or "").strip()
                m = re.search(r"@([a-zA-Z0-9_]{3,32})", comment)
                if m:
                    raw_name = m.group(1)

            if not raw_name:
                addr = (
                    nft_obj.get("address")
                    or (sc.get("contract") or {}).get("address")
                    or (ton_tr.get("recipient") or {}).get("address")
                    or ""
                )
                if addr and addr.lower() != FRAGMENT_COLLECTION.lower():
                    raw_name = await resolve_nft_name(session, addr, headers, nft_cache)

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
            price_ton = round(nano / 1_000_000_000, 2)
            if price_ton <= 0:
                continue

            bids.append(
                {
                    "key": f"{event_id}:{idx}:{clean_user}:{price_ton}",
                    "username": f"@{clean_user}",
                    "price_ton": price_ton,
                    "details_url": f"https://fragment.com/username/{clean_user}",
                    "store_url": "https://fragment.com/",
                }
            )
    return bids


def parse_html_bid_row(row_html: str) -> dict | None:
    lower_row = row_html.lower()
    if "for sale" in lower_row:
        return None
    if not ("top bid" in lower_row or re.search(r"\b[1-9]\d*\s+bids?\b", lower_row)):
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

    return {
        "key": f"html:{uname}:{price_ton}",
        "username": f"@{uname}",
        "price_ton": price_ton,
        "details_url": f"https://fragment.com/username/{uname}",
        "store_url": "https://fragment.com/",
    }


async def fetch_html_bids(session: aiohttp.ClientSession) -> list[dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Cache-Control": "no-cache",
    }
    url = "https://fragment.com/?sort=recent&filter=auction"
    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                return []
            html = await resp.text()
    except Exception:
        return []

    results: list[dict] = []
    seen_users: set[str] = set()
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.DOTALL)
    for row in rows[:30]:
        parsed = parse_html_bid_row(row)
        if not parsed:
            continue
        if parsed["username"] in seen_users:
            continue
        seen_users.add(parsed["username"])
        results.append(parsed)
    return results


def format_bid_text(bid: dict, is_cheap: bool = False) -> str:
    cheap_prefix = "⚡ <b>LOW PRICE ALERT</b>\n" if is_cheap else ""
    return (
        f"{cheap_prefix}"
        f"<b>Bid</b> 💰\n"
        f"Username: <code>{bid['username']}</code>\n"
        f"Price: <b>{bid['price_ton']:g} TON</b>"
    )


async def send_bid(session: aiohttp.ClientSession, target_chat: str, bid: dict, is_cheap: bool = False) -> None:
    payload = {
        "chat_id": target_chat,
        "text": format_bid_text(bid, is_cheap=is_cheap),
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
            log(f"Ping sent -> {BIDS_CHANNEL}")
        else:
            log(f"Ping failed -> {BIDS_CHANNEL}: {data}")
    except Exception as e:
        log(f"Ping exception: {e}")


async def monitor_loop() -> None:
    sent_keys = load_state()
    nft_cache: dict[str, str] = {}
    loops = 0

    log(f"Started -> channel={BIDS_CHANNEL}, collection={FRAGMENT_COLLECTION or 'NONE'}")
    async with aiohttp.ClientSession() as session:
        await ping_channel(session)

        while True:
            try:
                loops += 1
                ton_bids = await fetch_tonapi_bids(session, nft_cache)
                html_bids = await fetch_html_bids(session)

                if loops % 6 == 1:
                    log(f"Loop #{loops}: ton_bids={len(ton_bids)}, html_bids={len(html_bids)}, sent={len(sent_keys)}")

                all_bids = list(reversed(ton_bids)) + list(reversed(html_bids))
                for bid in all_bids:
                    key = bid["key"]
                    if key in sent_keys:
                        continue
                    sent_keys.add(key)
                    target, is_cheap = get_target_chat(bid["price_ton"])
                    await send_bid(session, target, bid, is_cheap=is_cheap)
                    log(f"SENT -> {target}: {bid['username']} ({bid['price_ton']:g} TON)")
                    await asyncio.sleep(0.3)

                save_state(sent_keys)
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
