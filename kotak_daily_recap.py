#!/usr/bin/env python3
"""Cloud-ready Kotak Neo Daily Trade & P&L Recap -> Telegram.

Fetches today's executed NSE/BSE/MCX trades from Kotak Neo API using TOTP+MPIN,
pairs entries and exits via FIFO, estimates brokerage and STT/CTT charges,
and sends a concise end-of-day P&L recap to Telegram.
"""

from __future__ import annotations

import argparse
import base64
from collections import defaultdict, deque
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import html
import io
import os
import re
import struct
import sys
import time
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import requests

from pre_market_briefing import html_to_plain_preview, send_telegram_message

IST = ZoneInfo("Asia/Kolkata")
P2 = Decimal("0.01")
P4 = Decimal("0.0001")


@dataclass(frozen=True)
class FeeConfig:
    """Configurable brokerage and statutory charge rates (NSE/BSE & MCX)."""

    brokerage_per_order: Decimal = Decimal("20.00")
    gst_rate: Decimal = Decimal("0.18")
    sebi_rate: Decimal = Decimal("0.000001")

    stt_nse_opt_sell: Decimal = Decimal("0.001")
    stt_nse_fut_sell: Decimal = Decimal("0.0002")
    ctt_mcx_opt_sell: Decimal = Decimal("0.0005")
    ctt_mcx_fut_sell: Decimal = Decimal("0.0001")
    stt_eq_intraday_sell: Decimal = Decimal("0.00025")

    exch_nse_opt: Decimal = Decimal("0.0003503")
    exch_nse_fut: Decimal = Decimal("0.0000173")
    exch_mcx_opt: Decimal = Decimal("0.000418")
    exch_mcx_fut: Decimal = Decimal("0.000021")
    exch_eq: Decimal = Decimal("0.0000297")

    stamp_opt_buy: Decimal = Decimal("0.00003")
    stamp_fut_buy: Decimal = Decimal("0.00002")
    stamp_eq_buy: Decimal = Decimal("0.00003")


@dataclass(frozen=True)
class Execution:
    """Normalized filled execution record from Kotak Neo."""

    order_id: str
    trade_id: str
    trade_date: date
    fill_time: dt_time
    ex_seg: str
    symbol: str
    market: str
    instrument_type: str
    option_type: str
    strike: str
    side: str
    qty: Decimal
    price: Decimal
    multiplier: Decimal = Decimal("1")
    sl_price: Decimal | None = None


@dataclass(frozen=True)
class MatchedTrade:
    """Paired round-trip trade summary."""

    trade_date: date
    market: str
    instrument_type: str
    option_type: str
    strike: str
    symbol: str
    direction: str
    qty: Decimal
    entry_price: Decimal
    exit_price: Decimal
    entry_time: dt_time
    exit_time: dt_time
    net_points: Decimal
    gross_pnl: Decimal
    total_charges: Decimal
    stt_ctt: Decimal
    net_pnl: Decimal
    r_multiple: Decimal | None
    sl_price: Decimal | None = None
    note: str = ""


@dataclass(frozen=True)
class OpenPosition:
    """Remaining open quantity at end of day."""

    symbol: str
    market: str
    direction: str
    qty: Decimal
    avg_price: Decimal


def generate_totp(secret: str, interval: int = 30, digits: int = 6) -> str:
    """Generate RFC 6238 6-digit TOTP from a base32 secret."""
    cleaned = re.sub(r"\s+", "", secret).upper()
    missing_padding = (-len(cleaned)) % 8
    if missing_padding:
        cleaned += "=" * missing_padding
    key = base64.b32decode(cleaned, casefold=True)
    counter = int(time.time() // interval)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (
        10**digits
    )
    return str(code_int).zfill(digits)


def _parse_decimal(value: Any, default: Decimal | None = None) -> Decimal | None:
    if value is None or value == "":
        return default
    try:
        return Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        return default


def _first_present(rec: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in rec and rec[key] is not None and str(rec[key]).strip() != "":
            return rec[key]
    return None


def _parse_date(raw: Any) -> date:
    text = str(raw or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    date_part = text.split()[0] if text else ""
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized trade date format: {raw!r}")


def _parse_time(raw: Any) -> dt_time:
    text = str(raw or "").strip()
    for fmt in ("%H:%M:%S", "%H:%M:%S.%f", "%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time().replace(microsecond=0)
        except ValueError:
            continue
    raise ValueError(f"Unrecognized fill time format: {raw!r}")


def infer_market(ex_seg: str, symbol: str) -> str:
    """Map exchange segment & trading symbol to a clean label."""
    seg = ex_seg.lower().strip()
    sym = symbol.upper().strip()

    if seg == "mcx_fo":
        mcx_map = (
            ("CRUDEOILM", "MCX Crude Oil Mini"),
            ("CRUDEOIL", "MCX Crude Oil"),
            ("NATURALGAS", "MCX Natural Gas"),
            ("NATGASMINI", "MCX NatGas Mini"),
            ("GOLDM", "MCX Gold Mini"),
            ("GOLD", "MCX Gold"),
            ("SILVERM", "MCX Silver Mini"),
            ("SILVER", "MCX Silver"),
            ("COPPER", "MCX Copper"),
            ("ZINC", "MCX Zinc"),
        )
        for prefix, label in mcx_map:
            if sym.startswith(prefix):
                return label
        m = re.match(r"[A-Z]+", sym)
        return f"MCX {m.group(0)}" if m else f"MCX {sym}"

    if seg in ("nse_fo", "bse_fo"):
        for prefix in (
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "NIFTYNXT50",
            "NIFTY",
            "SENSEX",
            "BANKEX",
        ):
            if sym.startswith(prefix):
                return prefix
        m = re.match(r"[A-Z]+", sym)
        return m.group(0) if m else sym

    if seg in ("nse_cm", "bse_cm"):
        return sym.split("-")[0]

    return sym


def _extract_strike(raw_strike: Any, opt_tp: str, symbol: str) -> str:
    """Return formatted strike such as '25700PE' from stkPrc or symbol fallback."""
    if opt_tp not in ("CE", "PE"):
        return ""
    dec = _parse_decimal(raw_strike)
    if dec is not None and dec > 0:
        norm = dec.normalize()
        if norm == norm.to_integral_value():
            return f"{int(norm)}{opt_tp}"
        return f"{norm:f}{opt_tp}"
    sym = symbol.upper()
    weekly = re.search(r"[A-Z]+\d{2}(?:[A-Z]{3}|[1-9OND]\d{2})(\d+(?:\.\d+)?)(CE|PE)$", sym)
    if weekly:
        return f"{weekly.group(1)}{weekly.group(2)}"
    m = re.search(r"(\d+(?:\.\d+)?)(CE|PE)$", sym)
    return f"{m.group(1)}{m.group(2)}" if m else opt_tp


def normalize_executions(
    raw_records: Iterable[dict[str, Any]],
    orders_by_id: dict[str, dict[str, Any]] | None = None,
) -> list[Execution]:
    """Filter executed fills (fldQty > 0 and avgPrc > 0) and deduplicate."""
    orders_by_id = orders_by_id or {}
    executions: list[Execution] = []
    seen_keys: set[tuple[str, str]] = set()

    for rec in raw_records:
        order_id = str(_first_present(rec, ("nOrdNo", "ordId", "exchOrdId")) or "").strip()
        trade_id = str(_first_present(rec, ("flId", "trdId", "fillId")) or "").strip()
        raw_side = str(_first_present(rec, ("trnsTp", "side", "buySell")) or "").strip().upper()
        side = "B" if raw_side in ("B", "BUY") else ("S" if raw_side in ("S", "SELL") else None)

        qty = _parse_decimal(_first_present(rec, ("fldQty", "trdQty")), Decimal("0"))
        price = _parse_decimal(_first_present(rec, ("avgPrc", "flPrc")), Decimal("0"))
        multiplier = _parse_decimal(_first_present(rec, ("multiplier",)), Decimal("1")) or Decimal("1")

        if side is None or qty is None or qty <= 0 or price is None or price <= 0 or multiplier <= 0:
            continue

        if trade_id:
            dedup_key = (trade_id, order_id)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

        ex_seg = str(_first_present(rec, ("exSeg", "exchangeSegment")) or "").strip().lower()
        symbol = str(_first_present(rec, ("trdSym", "tradingSymbol")) or "").strip()
        if not symbol:
            continue

        opt_tp = str(rec.get("optTp") or "").strip().upper()
        if opt_tp in ("CE", "PE"):
            inst_type = "Option"
        elif ex_seg.endswith("_fo") or "FUT" in symbol.upper():
            inst_type = "Future"
            opt_tp = ""
        else:
            inst_type = "Equity"
            opt_tp = ""

        linked_order = orders_by_id.get(order_id, {})
        sl_price = _parse_decimal(rec.get("trgPrc") or linked_order.get("trgPrc"))
        if sl_price is not None and sl_price <= 0:
            sl_price = None

        try:
            trade_date = _parse_date(rec.get("flDt") or rec.get("trdDt") or rec.get("ordDtTm"))
            fill_time = _parse_time(rec.get("flTm") or rec.get("exchTm") or rec.get("ordDtTm"))
        except ValueError:
            continue

        executions.append(
            Execution(
                order_id=order_id,
                trade_id=trade_id,
                trade_date=trade_date,
                fill_time=fill_time,
                ex_seg=ex_seg,
                symbol=symbol,
                market=infer_market(ex_seg, symbol),
                instrument_type=inst_type,
                option_type=opt_tp,
                strike=_extract_strike(rec.get("stkPrc"), opt_tp, symbol),
                side=side,
                qty=qty,
                price=price,
                multiplier=multiplier,
                sl_price=sl_price,
            )
        )

    return executions


def estimate_charges(
    ex_seg: str,
    instrument_type: str,
    buy_turnover: Decimal,
    sell_turnover: Decimal,
    order_count: int,
    fees: FeeConfig,
) -> tuple[Decimal, Decimal]:
    """Return (total_charges, stt_ctt) rounded to 2 decimal places."""
    total_turnover = buy_turnover + sell_turnover
    brokerage = (fees.brokerage_per_order * Decimal(max(order_count, 1))).quantize(
        P2, rounding=ROUND_HALF_UP
    )

    seg = ex_seg.lower()
    if seg == "mcx_fo":
        if instrument_type == "Option":
            stt_ctt = sell_turnover * fees.ctt_mcx_opt_sell
            exch = total_turnover * fees.exch_mcx_opt
            stamp = buy_turnover * fees.stamp_opt_buy
        else:
            stt_ctt = sell_turnover * fees.ctt_mcx_fut_sell
            exch = total_turnover * fees.exch_mcx_fut
            stamp = buy_turnover * fees.stamp_fut_buy
    elif seg in ("nse_fo", "bse_fo"):
        if instrument_type == "Option":
            stt_ctt = sell_turnover * fees.stt_nse_opt_sell
            exch = total_turnover * fees.exch_nse_opt
            stamp = buy_turnover * fees.stamp_opt_buy
        else:
            stt_ctt = sell_turnover * fees.stt_nse_fut_sell
            exch = total_turnover * fees.exch_nse_fut
            stamp = buy_turnover * fees.stamp_fut_buy
    else:
        stt_ctt = sell_turnover * fees.stt_eq_intraday_sell
        exch = total_turnover * fees.exch_eq
        stamp = buy_turnover * fees.stamp_eq_buy

    sebi = total_turnover * fees.sebi_rate
    gst = (brokerage + exch + sebi) * fees.gst_rate

    stt_r = stt_ctt.quantize(P2, rounding=ROUND_HALF_UP)
    other_r = (exch + sebi + stamp + gst).quantize(P2, rounding=ROUND_HALF_UP)
    total_r = (brokerage + stt_r + other_r).quantize(P2, rounding=ROUND_HALF_UP)
    return total_r, stt_r


def _finalize_cycle(
    entries: list[tuple[Decimal, Execution]],
    exits: list[tuple[Decimal, Execution]],
    direction: str,
    fees: FeeConfig,
    default_risk: Decimal | None,
    note: str = "",
) -> MatchedTrade:
    total_qty = sum((q for q, _ in entries), Decimal("0"))
    entry_value = sum((q * ex.price for q, ex in entries), Decimal("0"))
    exit_value = sum((q * ex.price for q, ex in exits), Decimal("0"))

    entry_vwap = (entry_value / total_qty).quantize(P4, rounding=ROUND_HALF_UP)
    exit_vwap = (exit_value / total_qty).quantize(P4, rounding=ROUND_HALF_UP)

    first_entry = entries[0][1]
    last_exit = exits[-1][1]
    mult = first_entry.multiplier

    if direction == "LONG":
        net_points = (exit_value - entry_value) / total_qty
        buy_turnover = entry_value * mult
        sell_turnover = exit_value * mult
        raw_gross = (exit_value - entry_value) * mult
    else:
        net_points = (entry_value - exit_value) / total_qty
        buy_turnover = exit_value * mult
        sell_turnover = entry_value * mult
        raw_gross = (entry_value - exit_value) * mult

    gross_pnl = raw_gross.quantize(P2, rounding=ROUND_HALF_UP)
    unique_orders = {ex.order_id for _, ex in (entries + exits) if ex.order_id}

    total_charges, stt_ctt = estimate_charges(
        ex_seg=first_entry.ex_seg,
        instrument_type=first_entry.instrument_type,
        buy_turnover=buy_turnover,
        sell_turnover=sell_turnover,
        order_count=max(len(unique_orders), 2),
        fees=fees,
    )
    net_pnl = (gross_pnl - total_charges).quantize(P2, rounding=ROUND_HALF_UP)

    r_multiple: Decimal | None = None
    sl_candidates = [ex.sl_price for _, ex in entries if ex.sl_price is not None]
    sl_price = sl_candidates[0] if sl_candidates else None
    if sl_price is not None:
        risk_amt = abs(entry_vwap - sl_price) * total_qty * mult
        if risk_amt > 0:
            r_multiple = (net_pnl / risk_amt).quantize(P2, rounding=ROUND_HALF_UP)
    elif default_risk is not None and default_risk > 0:
        r_multiple = (net_pnl / default_risk).quantize(P2, rounding=ROUND_HALF_UP)

    return MatchedTrade(
        trade_date=last_exit.trade_date,
        market=first_entry.market,
        instrument_type=first_entry.instrument_type,
        option_type=first_entry.option_type,
        strike=first_entry.strike,
        symbol=first_entry.symbol,
        direction=direction,
        qty=total_qty,
        entry_price=entry_vwap,
        exit_price=exit_vwap,
        entry_time=first_entry.fill_time,
        exit_time=last_exit.fill_time,
        net_points=net_points.quantize(P2, rounding=ROUND_HALF_UP),
        gross_pnl=gross_pnl,
        total_charges=total_charges,
        stt_ctt=stt_ctt,
        net_pnl=net_pnl,
        r_multiple=r_multiple,
        sl_price=sl_price,
        note=note,
    )


def pair_executions(
    executions: list[Execution],
    fees: FeeConfig,
    default_risk: Decimal | None = None,
) -> tuple[list[MatchedTrade], list[OpenPosition]]:
    """Pair entries and exits via FIFO; also return any leftover open positions."""
    grouped: dict[tuple[str, str], list[Execution]] = defaultdict(list)
    for ex in executions:
        grouped[(ex.ex_seg, ex.symbol)].append(ex)

    matched: list[MatchedTrade] = []
    open_positions: list[OpenPosition] = []

    for (_, symbol), rows in grouped.items():
        rows.sort(key=lambda e: (e.trade_date, e.fill_time, e.order_id, e.trade_id))
        open_queue: deque[list[Any]] = deque()
        cycle_entries: list[tuple[Decimal, Execution]] = []
        cycle_exits: list[tuple[Decimal, Execution]] = []
        open_side: str | None = None

        for ex in rows:
            rem_qty = ex.qty
            while rem_qty > 0:
                if open_side is None or ex.side == open_side:
                    open_side = ex.side
                    open_queue.append([rem_qty, ex])
                    cycle_entries.append((rem_qty, ex))
                    rem_qty = Decimal("0")
                else:
                    front = open_queue[0]
                    take = min(rem_qty, front[0])
                    cycle_exits.append((take, ex))
                    front[0] -= take
                    rem_qty -= take
                    if front[0] == 0:
                        open_queue.popleft()
                    if not open_queue:
                        direction = "LONG" if open_side == "B" else "SHORT"
                        matched.append(
                            _finalize_cycle(
                                cycle_entries, cycle_exits, direction, fees, default_risk
                            )
                        )
                        cycle_entries = []
                        cycle_exits = []
                        open_side = None

        if open_queue and open_side is not None:
            rem_open = sum((item[0] for item in open_queue), Decimal("0"))
            direction = "LONG" if open_side == "B" else "SHORT"
            if cycle_exits:
                closed_qty = sum((q for q, _ in cycle_exits), Decimal("0"))
                closed_entries: list[tuple[Decimal, Execution]] = []
                need = closed_qty
                for q, entry_ex in cycle_entries:
                    if need <= 0:
                        break
                    take = min(q, need)
                    closed_entries.append((take, entry_ex))
                    need -= take
                matched.append(
                    _finalize_cycle(
                        closed_entries,
                        cycle_exits,
                        direction,
                        fees,
                        default_risk,
                        note=f"Partial exit ({rem_open} still open)",
                    )
                )

            open_val = sum((q * ex.price for q, ex in open_queue), Decimal("0"))
            open_positions.append(
                OpenPosition(
                    symbol=symbol,
                    market=open_queue[0][1].market,
                    direction=direction,
                    qty=rem_open,
                    avg_price=(open_val / rem_open).quantize(P2, rounding=ROUND_HALF_UP),
                )
            )

    matched.sort(key=lambda t: (t.trade_date, t.entry_time, t.symbol))
    return matched, open_positions


def fetch_kotak_records() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Authenticate to Kotak Neo using env secrets and fetch today's trades/orders."""
    try:
        from neo_api_client import NeoAPI  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Missing `kotakneoapi` (`neo_api_client`). Install with `pip install kotakneoapi`."
        ) from exc

    required = (
        "KOTAK_CONSUMER_KEY",
        "KOTAK_MOBILE_NUMBER",
        "KOTAK_UCC",
        "KOTAK_MPIN",
        "KOTAK_TOTP_SECRET",
    )
    missing = [k for k in required if not os.getenv(k, "").strip()]
    if missing:
        raise RuntimeError(f"Missing Kotak environment variables: {', '.join(missing)}")

    consumer_key = os.environ["KOTAK_CONSUMER_KEY"].strip()
    mobile = os.environ["KOTAK_MOBILE_NUMBER"].strip()
    ucc = os.environ["KOTAK_UCC"].strip()
    mpin = os.environ["KOTAK_MPIN"].strip()
    totp_secret = os.environ["KOTAK_TOTP_SECRET"].strip()
    environment = os.getenv("KOTAK_ENVIRONMENT", "").strip() or "prod"

    otp = generate_totp(totp_secret)
    buf_out, buf_err = io.StringIO(), io.StringIO()
    with redirect_stdout(buf_out), redirect_stderr(buf_err):
        client = NeoAPI(consumer_key=consumer_key, environment=environment)
        totp_resp = client.totp_login(mobile_number=mobile, ucc=ucc, totp=otp)
        if not isinstance(totp_resp, dict) or (
            str(totp_resp.get("stat", "")).lower() != "ok"
            and str((totp_resp.get("data") or {}).get("status", "")).lower() != "success"
        ):
            raise RuntimeError(f"Kotak TOTP login rejected: {totp_resp}")

        mpin_resp = client.totp_validate(mpin=mpin)
        if not isinstance(mpin_resp, dict) or (
            str(mpin_resp.get("stat", "")).lower() != "ok"
            and str((mpin_resp.get("data") or {}).get("status", "")).lower() != "success"
        ):
            raise RuntimeError(f"Kotak MPIN validation failed: {mpin_resp}")

        trade_resp = client.trade_report()
        order_resp = None
        try:
            order_resp = client.order_report()
        except Exception:
            pass

    if not isinstance(trade_resp, dict) or not isinstance(trade_resp.get("data"), list):
        msg = str(trade_resp)
        if "no data" in msg.lower() or "no record" in msg.lower():
            return [], {}
        raise RuntimeError(f"Unexpected Kotak trade_report response: {msg}")

    orders_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(order_resp, dict) and isinstance(order_resp.get("data"), list):
        for row in order_resp["data"]:
            oid = str(row.get("nOrdNo") or row.get("ordId") or "").strip()
            if oid:
                orders_by_id[oid] = row

    return trade_resp["data"], orders_by_id


def format_inr(val: Decimal) -> str:
    """Format Decimal as signed INR string."""
    sign = "+" if val > 0 else ("-" if val < 0 else "")
    return f"{sign}₹{abs(val):,.2f}"


def build_recap_message(
    now_ist: datetime,
    matched: list[MatchedTrade],
    open_positions: list[OpenPosition],
    sheet_status: str | None = None,
) -> str:
    """Format matched trades, open positions, and daily totals for Telegram HTML."""
    header = (
        f"📒 <b>KOTAK NEO DAILY TRADE RECAP</b>\n"
        f"<i>{now_ist.strftime('%A, %d %b %Y • %I:%M %p IST')}</i>"
    )

    if not matched and not open_positions:
        return f"{header}\n\n📭 No executed trades today."

    sections = [header]

    if matched:
        total_gross = sum((t.gross_pnl for t in matched), Decimal("0"))
        total_charges = sum((t.total_charges for t in matched), Decimal("0"))
        total_net = sum((t.net_pnl for t in matched), Decimal("0"))
        wins = sum(1 for t in matched if t.net_pnl > 0)
        losses = sum(1 for t in matched if t.net_pnl < 0)

        net_emoji = "🟢" if total_net > 0 else ("🔴" if total_net < 0 else "⚪")
        summary_lines = [
            f"{net_emoji} <b>DAY SUMMARY</b>",
            f"• <b>Closed Trades:</b> {len(matched)} (W: {wins} | L: {losses})",
            f"• <b>Gross P&amp;L:</b> {format_inr(total_gross)}",
            f"• <b>Est. Charges:</b> ₹{total_charges:,.2f}",
            f"• <b>Net P&amp;L:</b> <b>{format_inr(total_net)}</b>",
        ]
        if sheet_status:
            summary_lines.append(f"• <b>Google Sheet:</b> {html.escape(sheet_status)}")
        sections.append("\n".join(summary_lines))

        trade_lines = ["📊 <b>CLOSED TRADES</b>"]
        for idx, t in enumerate(matched, start=1):
            icon = "🟢" if t.net_pnl > 0 else ("🔴" if t.net_pnl < 0 else "⚪")
            r_str = f" | {t.r_multiple:+}R" if t.r_multiple is not None else ""
            note_str = f"\n   <i>Note: {html.escape(t.note)}</i>" if t.note else ""
            trade_lines.append(
                f"{icon} <b>{idx}. {html.escape(t.symbol)}</b> ({t.direction}, Qty {t.qty})\n"
                f"   {t.entry_time.strftime('%H:%M')}→{t.exit_time.strftime('%H:%M')} | "
                f"{t.entry_price:.2f}→{t.exit_price:.2f} ({t.net_points:+} pts)\n"
                f"   Net: <b>{format_inr(t.net_pnl)}</b> "
                f"(Gross {format_inr(t.gross_pnl)}, Fee ₹{t.total_charges:.2f}{r_str}){note_str}"
            )
        sections.append("\n\n".join(trade_lines))

    if open_positions:
        open_lines = ["⏳ <b>STILL OPEN / CARRIED OVER</b>"]
        for op in open_positions:
            open_lines.append(
                f"• <b>{html.escape(op.symbol)}</b> ({op.direction}, Qty {op.qty} @ {op.avg_price:.2f})"
            )
        sections.append("\n".join(open_lines))

    return "\n\n".join(sections)


def infer_session(entry_time: dt_time) -> str:
    """Map IST entry time to Journal_auto's Session options."""
    if entry_time < dt_time(13, 30):
        return "Morning (IST)"
    if entry_time < dt_time(17, 30):
        return "London"
    return "NY"


def trade_to_sheet_dict(t: MatchedTrade) -> dict[str, Any]:
    """Serialize a MatchedTrade for Journal_auto's '⚡ TRADES' tab."""
    if t.direction == "SHORT":
        sheet_dir = "Short"
    elif t.option_type in ("CE", "PE"):
        sheet_dir = t.option_type
    else:
        sheet_dir = "Long"

    strike_contract = t.strike or t.symbol
    trade_key = (
        f"{t.trade_date.isoformat()}|{t.symbol}|{t.direction}|"
        f"{t.entry_time.strftime('%H:%M:%S')}|{t.exit_time.strftime('%H:%M:%S')}|{t.qty}"
    )
    return {
        "trade_key": trade_key,
        "date": t.trade_date.isoformat(),
        "market": t.market,
        "instrument": t.instrument_type,
        "sheet_direction": sheet_dir,
        "session": infer_session(t.entry_time),
        "strike_contract": strike_contract,
        "symbol": t.symbol,
        "direction": t.direction,
        "qty": float(t.qty),
        "entry_time": t.entry_time.strftime("%H:%M:%S"),
        "exit_time": t.exit_time.strftime("%H:%M:%S"),
        "entry_price": float(t.entry_price),
        "sl_price": float(t.sl_price) if t.sl_price is not None else "",
        "exit_price": float(t.exit_price),
        "net_points": float(t.net_points),
        "gross_pnl": float(t.gross_pnl),
        "total_charges": float(t.total_charges),
        "stt_ctt": float(t.stt_ctt),
        "net_pnl": float(t.net_pnl),
        "r_multiple": float(t.r_multiple) if t.r_multiple is not None else "",
        "note": t.note,
    }


def push_trades_to_gsheet(
    webhook_url: str,
    webhook_secret: str,
    matched: list[MatchedTrade],
) -> tuple[int, int]:
    """Send closed trades to the Google Apps Script webhook; returns (written, skipped)."""
    payload = {
        "secret": webhook_secret,
        "trades": [trade_to_sheet_dict(t) for t in matched],
    }
    resp = requests.post(webhook_url, json=payload, timeout=20)
    resp.raise_for_status()
    body = resp.json()
    if not body.get("ok"):
        raise RuntimeError(f"Google Sheet webhook error: {body.get('error', body)}")
    return int(body.get("written", 0)), int(body.get("skipped", 0))


def sample_records() -> list[dict[str, Any]]:
    """Sample NSE + MCX fills for offline --sample verification."""
    today_str = datetime.now(IST).strftime("%d-%b-%Y")
    return [
        {
            "nOrdNo": "1001",
            "flId": "F1001",
            "flDt": today_str,
            "flTm": "09:42:10",
            "exSeg": "nse_fo",
            "trdSym": "NIFTY26D0125700PE",
            "optTp": "PE",
            "trnsTp": "B",
            "fldQty": "65",
            "avgPrc": "81.80",
        },
        {
            "nOrdNo": "1002",
            "flId": "F1002",
            "flDt": today_str,
            "flTm": "10:15:04",
            "exSeg": "nse_fo",
            "trdSym": "NIFTY26D0125700PE",
            "optTp": "PE",
            "trnsTp": "S",
            "fldQty": "65",
            "avgPrc": "75.85",
        },
        {
            "nOrdNo": "2001",
            "flId": "F2001",
            "flDt": today_str,
            "flTm": "19:10:00",
            "exSeg": "mcx_fo",
            "trdSym": "CRUDEOILM26DECFUT",
            "trnsTp": "B",
            "fldQty": "10",
            "avgPrc": "6120.00",
        },
        {
            "nOrdNo": "2002",
            "flId": "F2002",
            "flDt": today_str,
            "flTm": "21:35:22",
            "exSeg": "mcx_fo",
            "trdSym": "CRUDEOILM26DECFUT",
            "trnsTp": "S",
            "fldQty": "10",
            "avgPrc": "6155.00",
        },
    ]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send Kotak Neo end-of-day trade & P&L recap to Telegram."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print recap without sending to Telegram.",
    )
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Use sample NSE + MCX executions (no Kotak credentials needed).",
    )
    parser.add_argument(
        "--skip-empty",
        action="store_true",
        help="Do not send a Telegram message if there were no trades today.",
    )
    args = parser.parse_args()

    now_ist = datetime.now(IST)
    fees = FeeConfig()
    default_risk = _parse_decimal(os.getenv("DEFAULT_RISK_PER_TRADE"))

    if args.sample:
        raw_trades, orders_by_id = sample_records(), {}
    else:
        raw_trades, orders_by_id = fetch_kotak_records()

    executions = normalize_executions(raw_trades, orders_by_id=orders_by_id)
    matched, open_positions = pair_executions(executions, fees=fees, default_risk=default_risk)

    sheet_status: str | None = None
    gsheet_url = os.environ.get("GSHEET_WEBHOOK_URL", "").strip()
    gsheet_secret = os.environ.get("GSHEET_WEBHOOK_SECRET", "").strip()
    if gsheet_url and matched and not args.dry_run:
        try:
            written, skipped = push_trades_to_gsheet(gsheet_url, gsheet_secret, matched)
            sheet_status = f"{written} added, {skipped} skipped"
        except Exception as exc:
            sheet_status = f"Sync error ({exc})"
            print(f"[WARN] Google Sheet sync failed: {exc}", file=sys.stderr)

    message = build_recap_message(
        now_ist, matched, open_positions, sheet_status=sheet_status
    )
    print(html_to_plain_preview(message))

    if args.dry_run:
        return 0

    if args.skip_empty and not matched and not open_positions:
        print("\n[INFO] No trades today and --skip-empty set; skipping Telegram send.")
        return 0

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        print(
            "\n[INFO] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set; skipping Telegram send.",
            file=sys.stderr,
        )
        return 0

    send_telegram_message(bot_token, chat_id, message)
    print("\n[OK] Kotak Neo recap sent to Telegram.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
