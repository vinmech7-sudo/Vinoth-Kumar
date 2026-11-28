#!/usr/bin/env python3
"""Indian Pre-Market Briefing generator with Telegram delivery.

Fetches US market closes, macro indicators, Indian ADRs, live GIFT Nifty,
and US/India economic calendar events, then formats and sends a concise
mobile-friendly briefing via Telegram.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import html
import os
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

IST = ZoneInfo("Asia/Kolkata")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/html,*/*",
}

CNBC_QUOTE_URL = (
    "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
)

US_INDEX_SYMBOLS = [
    (".SPX", "S&P 500"),
    (".IXIC", "Nasdaq"),
    (".DJI", "Dow Jones"),
    (".VIX", "CBOE VIX"),
]

MACRO_SYMBOLS = [
    ("US10Y", "US 10Y Yield"),
    (".DXY", "DXY"),
    ("@LCO.1", "Brent Crude"),
    ("INR=", "USD/INR"),
]

INDIAN_ADR_SYMBOLS = [
    ("INFY", "Infosys"),
    ("WIT", "Wipro"),
    ("HDB", "HDFC Bank"),
    ("IBN", "ICICI Bank"),
    ("RDY", "Dr. Reddy's"),
    ("MMYT", "MakeMyTrip"),
]

NIFTY_SYMBOL = ".NSEI"


@dataclass
class QuoteItem:
    """Normalized market quote."""

    symbol: str
    label: str
    last: str
    change: str
    change_pct: str
    numeric_last: float | None = None


@dataclass
class GiftNiftyQuote:
    """Parsed GIFT Nifty snapshot."""

    price: float
    change: str
    change_pct: str
    status: str
    updated: str
    prev_close: float | None = None
    day_high: str | None = None
    day_low: str | None = None
    source: str = "giftnifty.org"


def parse_float(value: str | None) -> float | None:
    """Parse a formatted price string such as '25,804.50' or '4.936%' into float."""
    if not value:
        return None
    cleaned = (
        value.replace(",", "")
        .replace("%", "")
        .replace("\u2212", "-")
        .strip()
    )
    try:
        return float(cleaned)
    except ValueError:
        return None


def trend_emoji(change_text: str) -> str:
    """Return a compact directional indicator for a change string."""
    normalized = change_text.replace("\u2212", "-").strip()
    if normalized.startswith("+"):
        return "🟢"
    if normalized.startswith("-"):
        return "🔴"
    return "⚪"


def fetch_cnbc_quotes(symbols: list[tuple[str, str]]) -> dict[str, QuoteItem]:
    """Fetch a batch of quotes in a single CNBC REST call."""
    all_codes = [code for code, _ in symbols] + [NIFTY_SYMBOL]
    params = {
        "symbols": "|".join(all_codes),
        "requestMethod": "itv",
        "noform": "1",
        "partnerId": "2",
        "fund": "1",
        "exthrs": "1",
        "output": "json",
    }
    resp = requests.get(
        CNBC_QUOTE_URL, params=params, headers=HTTP_HEADERS, timeout=15
    )
    resp.raise_for_status()
    payload = resp.json()
    raw_quotes = (
        payload.get("FormattedQuoteResult", {}).get("FormattedQuote") or []
    )
    if isinstance(raw_quotes, dict):
        raw_quotes = [raw_quotes]

    label_map = dict(symbols)
    label_map[NIFTY_SYMBOL] = "Nifty 50"

    parsed: dict[str, QuoteItem] = {}
    for item in raw_quotes:
        sym = item.get("symbol", "")
        last = str(item.get("last", "N/A"))
        chg = str(item.get("change", "0")).replace("UNCH", "0.00")
        pct = str(item.get("change_pct", "0%")).replace("UNCH", "0.00%")
        parsed[sym] = QuoteItem(
            symbol=sym,
            label=label_map.get(sym, item.get("name", sym)),
            last=last,
            change=chg,
            change_pct=pct,
            numeric_last=parse_float(last),
        )
    return parsed


def fetch_gift_nifty_primary() -> GiftNiftyQuote | None:
    """Fetch live GIFT Nifty data from giftnifty.org."""
    resp = requests.get("https://giftnifty.org/", headers=HTTP_HEADERS, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    text = soup.get_text(" | ", strip=True).replace("\u2212", "-")

    # Expected block:
    # Advertisement | Gift Nifty | 25,804.50 | ▲ +134.50 (+0.52%) | Open | Updated | 27 Nov 2026, 20:29 IST | ...
    pattern = re.compile(
        r"Gift Nifty\s*\|\s*([\d,]+\.\d+)\s*\|\s*[▲▼]?\s*([+\-]?\s*[\d,]+\.\d+)\s*\(([+\-]?[\d.]+%)\)"
        r"(?:\s*\|\s*(Open|Closed))?(?:\s*\|\s*Updated\s*\|\s*([^|]+))?",
        re.IGNORECASE,
    )
    match = pattern.search(text)
    if not match:
        return None

    price = parse_float(match.group(1))
    if price is None:
        return None

    change = re.sub(r"\s+", "", match.group(2))
    change_pct = match.group(3).strip()
    status = (match.group(4) or "").strip() or "Live"
    updated = (match.group(5) or "").strip()

    def extract_field(label: str) -> str | None:
        m = re.search(rf"{re.escape(label)}\s*\|\s*([\d,]+\.\d+)", text, re.I)
        return m.group(1) if m else None

    return GiftNiftyQuote(
        price=price,
        change=change,
        change_pct=change_pct,
        status=status,
        updated=updated,
        prev_close=parse_float(extract_field("Prev. close")),
        day_high=extract_field("Day high"),
        day_low=extract_field("Day low"),
        source="giftnifty.org",
    )


def fetch_gift_nifty_fallback() -> GiftNiftyQuote | None:
    """Fallback GIFT Nifty parser using Moneycontrol's Indian indices table."""
    resp = requests.get(
        "https://www.moneycontrol.com/indian-indices/gift-nifty-23.html",
        headers=HTTP_HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    for row in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in row.find_all(["td", "th"])]
        if cells and "GIFT NIFTY" in cells[0].upper() and len(cells) >= 2:
            price = parse_float(cells[1])
            if price is not None:
                chg = cells[2] if len(cells) > 2 else ""
                pct = cells[3] if len(cells) > 3 else ""
                return GiftNiftyQuote(
                    price=price,
                    change=chg,
                    change_pct=pct,
                    status="",
                    updated=cells[0],
                    source="moneycontrol.com",
                )
    return None


def fetch_gift_nifty() -> GiftNiftyQuote | None:
    """Fetch GIFT Nifty from primary source, falling back if needed."""
    for fetcher in (fetch_gift_nifty_primary, fetch_gift_nifty_fallback):
        try:
            quote = fetcher()
            if quote is not None:
                return quote
        except Exception:
            continue
    return None


def fetch_economic_events(now_ist: datetime) -> tuple[list[dict[str, Any]], bool]:
    """Fetch US & India economic events from biquote.io for today (or next 48h).

    Returns (events, is_upcoming_fallback).
    """
    resp = requests.get(
        "https://biquote.io/api/calendar",
        params={"countries": "US,IN"},
        headers=HTTP_HEADERS,
        timeout=15,
    )
    resp.raise_for_status()
    raw_events = resp.json()
    if not isinstance(raw_events, list):
        return [], False

    parsed_events: list[dict[str, Any]] = []
    for ev in raw_events:
        importance = str(ev.get("importance", "")).lower()
        if importance not in {"high", "medium"}:
            continue
        raw_time = ev.get("time")
        if not raw_time:
            continue
        try:
            dt_utc = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        except ValueError:
            continue
        dt_ist = dt_utc.astimezone(IST)
        parsed_events.append({**ev, "dt_ist": dt_ist})

    parsed_events.sort(key=lambda item: item["dt_ist"])

    today_events = [
        ev for ev in parsed_events if ev["dt_ist"].date() == now_ist.date()
    ]
    if today_events:
        return today_events, False

    # On quiet days or weekends, show high-impact events over the next 72 hours.
    horizon = now_ist + timedelta(hours=72)
    upcoming = [
        ev
        for ev in parsed_events
        if now_ist <= ev["dt_ist"] <= horizon
        and str(ev.get("importance", "")).lower() == "high"
    ]
    return upcoming[:8], True


def format_quote_lines(
    items: list[tuple[str, str]], quotes: dict[str, QuoteItem]
) -> list[str]:
    """Format a group of market quotes into concise Telegram HTML lines."""
    lines: list[str] = []
    for sym, label in items:
        q = quotes.get(sym)
        if not q:
            lines.append(f"• <b>{html.escape(label)}:</b> N/A")
            continue
        icon = trend_emoji(q.change_pct or q.change)
        lines.append(
            f"{icon} <b>{html.escape(label)}:</b> {html.escape(q.last)} "
            f"({html.escape(q.change)} / {html.escape(q.change_pct)})"
        )
    return lines


def format_event_line(ev: dict[str, Any], include_date: bool) -> str:
    """Format a single economic calendar event."""
    dt_ist: datetime = ev["dt_ist"]
    time_fmt = "%d %b %I:%M %p" if include_date else "%I:%M %p"
    when = dt_ist.strftime(time_fmt)
    country = "🇮🇳" if ev.get("countryCode") == "IN" else "🇺🇸"
    imp = str(ev.get("importance", "")).upper()
    imp_badge = "🔴" if imp == "HIGH" else "🟠"
    name = html.escape(str(ev.get("name", "Event")))

    extras: list[str] = []
    if ev.get("forecast") is not None:
        extras.append(f"Est: {ev['forecast']}")
    if ev.get("previous") is not None:
        extras.append(f"Prev: {ev['previous']}")
    extra_str = f" <i>({', '.join(extras)})</i>" if extras else ""

    return f"{imp_badge} {country} <b>{when} IST</b> — {name}{extra_str}"


def build_briefing(now_ist: datetime) -> str:
    """Collect all sections and render the final Telegram HTML briefing."""
    all_symbols = US_INDEX_SYMBOLS + MACRO_SYMBOLS + INDIAN_ADR_SYMBOLS
    quotes: dict[str, QuoteItem] = {}
    quote_error: str | None = None
    try:
        quotes = fetch_cnbc_quotes(all_symbols)
    except Exception as exc:
        quote_error = str(exc)

    gift_nifty = fetch_gift_nifty()

    events: list[dict[str, Any]] = []
    is_upcoming_fallback = False
    events_error: str | None = None
    try:
        events, is_upcoming_fallback = fetch_economic_events(now_ist)
    except Exception as exc:
        events_error = str(exc)

    sections: list[str] = [
        f"☀️ <b>INDIAN PRE-MARKET BRIEFING</b>\n"
        f"<i>{now_ist.strftime('%A, %d %b %Y • %I:%M %p IST')}</i>"
    ]

    # 1. GIFT Nifty & Nifty 50 Reference
    gift_lines: list[str] = ["🇮🇳 <b>GIFT NIFTY &amp; NIFTY SETUP</b>"]
    nifty_q = quotes.get(NIFTY_SYMBOL)
    if gift_nifty:
        icon = trend_emoji(gift_nifty.change_pct or gift_nifty.change)
        gift_lines.append(
            f"{icon} <b>GIFT Nifty:</b> {gift_nifty.price:,.2f} "
            f"({html.escape(gift_nifty.change)} / {html.escape(gift_nifty.change_pct)})"
        )
        if nifty_q and nifty_q.numeric_last is not None:
            gap_pts = gift_nifty.price - nifty_q.numeric_last
            gap_pct = (gap_pts / nifty_q.numeric_last) * 100
            sign = "+" if gap_pts >= 0 else ""
            gift_lines.append(
                f"• <b>Nifty Prev Close:</b> {nifty_q.last} "
                f"→ Implied Gap: <b>{sign}{gap_pts:.1f} pts ({sign}{gap_pct:.2f}%)</b>"
            )
        range_parts = []
        if gift_nifty.day_low and gift_nifty.day_high:
            range_parts.append(f"Range: {gift_nifty.day_low}–{gift_nifty.day_high}")
        if gift_nifty.updated:
            range_parts.append(f"Updated: {html.escape(gift_nifty.updated)}")
        if range_parts:
            gift_lines.append(f"• <i>{' | '.join(range_parts)}</i>")
    else:
        gift_lines.append("• GIFT Nifty quote temporarily unavailable.")
        if nifty_q:
            gift_lines.append(
                f"• <b>Nifty Prev Close:</b> {nifty_q.last} "
                f"({html.escape(nifty_q.change)} / {html.escape(nifty_q.change_pct)})"
            )
    sections.append("\n".join(gift_lines))

    # 2. US Market Close & Macro
    us_lines = ["🇺🇸 <b>US MARKET CLOSE &amp; MACRO</b>"]
    if quote_error:
        us_lines.append(f"• Quote fetch failed: {html.escape(quote_error)}")
    else:
        us_lines.extend(format_quote_lines(US_INDEX_SYMBOLS, quotes))
        us_lines.append("")
        us_lines.extend(format_quote_lines(MACRO_SYMBOLS, quotes))
    sections.append("\n".join(us_lines))

    # 3. Indian ADRs
    adr_lines = ["🏢 <b>INDIAN ADRs (US CLOSE)</b>"]
    if quote_error:
        adr_lines.append("• Unavailable due to quote fetch error.")
    else:
        adr_lines.extend(format_quote_lines(INDIAN_ADR_SYMBOLS, quotes))
    sections.append("\n".join(adr_lines))

    # 4. Today's Key Economic Events
    if is_upcoming_fallback:
        ev_header = "📅 <b>NO MAJOR US/IN EVENTS TODAY — NEXT 72H HIGH-IMPACT</b>"
    else:
        ev_header = "📅 <b>IMPORTANT EVENTS TODAY (IST)</b>"

    ev_lines = [ev_header]
    if events_error:
        ev_lines.append(f"• Calendar fetch failed: {html.escape(events_error)}")
    elif not events:
        ev_lines.append("• No medium/high-impact US or India macro events scheduled.")
    else:
        for ev in events[:10]:
            ev_lines.append(format_event_line(ev, include_date=is_upcoming_fallback))
    sections.append("\n".join(ev_lines))

    return "\n\n".join(sections)


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    """Send HTML-formatted message to Telegram, splitting safely if over 4096 chars."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    max_len = 4000
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at == -1:
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        chunks.append(remaining)

    for chunk in chunks:
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API error: {body}")


def html_to_plain_preview(html_text: str) -> str:
    """Convert Telegram HTML message into readable terminal output."""
    text = re.sub(r"</?(?:b|i)>", "", html_text)
    return html.unescape(text)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate and optionally send Indian pre-market briefing."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the briefing to stdout without sending via Telegram.",
    )
    args = parser.parse_args()

    now_ist = datetime.now(IST)
    message = build_briefing(now_ist)

    print(html_to_plain_preview(message))

    if args.dry_run:
        return 0

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not bot_token or not chat_id:
        print(
            "\n[INFO] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set; "
            "skipping Telegram send.",
            file=sys.stderr,
        )
        return 0

    send_telegram_message(bot_token, chat_id, message)
    print("\n[OK] Briefing sent to Telegram.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
