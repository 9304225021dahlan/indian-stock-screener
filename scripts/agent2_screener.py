import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import google.auth
import gspread
import requests
import yfinance as yf
from google import genai

IST = timezone(timedelta(hours=5, minutes=30))

RSS_FEEDS = [
    ("Moneycontrol Results", "https://www.moneycontrol.com/rss/results.xml"),
    ("LiveMint Markets", "https://www.livemint.com/rss/markets"),
    ("ET Stocks", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
]

# Official NSE Capital Market / Equity trading holidays (2026 & 2027)
NSE_HOLIDAYS = {
    # 2026
    "2026-01-15": "Maharashtra Municipal Election",
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali-Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas",
    # 2027
    "2027-01-26": "Republic Day",
    "2027-03-10": "Id-Ul-Fitr (Ramadan Eid)",
    "2027-03-22": "Holi",
    "2027-03-26": "Good Friday",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2027-04-15": "Shri Ram Navami",
    "2027-04-19": "Shri Mahavir Jayanti",
    "2027-05-17": "Bakri Id",
    "2027-06-16": "Muharram",
    "2027-10-29": "Diwali Laxmi Pujan (regular session closed)",
}

TICKER_RE = re.compile(r"^[A-Z0-9&-]{2,15}$")
INVALID_TICKERS = {"", "GENERAL", "N/A", "NA", "NONE", "UNKNOWN"}
STALE_YEAR_RE = re.compile(r"\b(2021|2022|2023|2024|2025)\b")


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def is_stale_article(item: dict[str, str], current_year: int) -> bool:
    """Drop archived RSS entries referencing past years (e.g., march-2024-net-sales)."""
    text = f"{item.get('link', '')} {item.get('title', '')}"
    for m in STALE_YEAR_RE.finditer(text):
        yr = int(m.group(1))
        if yr < current_year:
            return True
    return False


def fetch_rss_items() -> list[dict[str, str]]:
    current_year = datetime.now(IST).year
    items: list[dict[str, str]] = []
    for source, url in RSS_FEEDS:
        parsed = feedparser.parse(url)
        for entry in parsed.entries[:40]:
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            summary = re.sub(r"<[^>]+>", " ", entry.get("summary") or "").strip()
            published = (entry.get("published") or entry.get("updated") or "").strip()
            if link and title:
                item = {
                    "source": source,
                    "title": title,
                    "summary": summary[:400],
                    "published": published,
                    "link": link,
                }
                if is_stale_article(item, current_year):
                    continue
                items.append(item)
    return items


def fetch_market_pulse() -> dict[str, Any]:
    """Fetch GIFT Nifty (best-effort scrape) + Nifty 50, India VIX, and S&P 500 Futures via yfinance."""
    pulse: dict[str, Any] = {
        "nifty_close": None,
        "vix": None,
        "gift_nifty": None,
        "gift_change_pts": None,
        "gap_signal": "Unavailable",
        "sp500_fut_pct": None,
    }

    try:
        nifty_hist = yf.Ticker("^NSEI").history(period="5d")
        if not nifty_hist.empty:
            pulse["nifty_close"] = round(float(nifty_hist["Close"].iloc[-1]), 1)
    except Exception as exc:
        print(f"WARNING: Nifty 50 fetch failed: {exc}", file=sys.stderr)

    try:
        vix_hist = yf.Ticker("^INDIAVIX").history(period="5d")
        if not vix_hist.empty:
            pulse["vix"] = round(float(vix_hist["Close"].iloc[-1]), 2)
    except Exception as exc:
        print(f"WARNING: India VIX fetch failed: {exc}", file=sys.stderr)

    try:
        es_hist = yf.Ticker("ES=F").history(period="5d")
        if len(es_hist) >= 2:
            prev, curr = float(es_hist["Close"].iloc[-2]), float(es_hist["Close"].iloc[-1])
            pulse["sp500_fut_pct"] = round(((curr - prev) / prev) * 100, 2)
    except Exception as exc:
        print(f"WARNING: S&P 500 Futures fetch failed: {exc}", file=sys.stderr)

    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        resp = requests.get("https://www.niftytrader.in/gift-nifty-live", headers=headers, timeout=10)
        if resp.status_code == 200:
            m = re.search(r"GIFT Nifty[^0-9]{0,60}(\d{2},\d{3}(?:\.\d+)?)", resp.text, re.IGNORECASE)
            if m:
                pulse["gift_nifty"] = float(m.group(1).replace(",", ""))
    except Exception as exc:
        print(f"WARNING: GIFT Nifty scrape failed: {exc}", file=sys.stderr)

    if pulse["gift_nifty"] is not None and pulse["nifty_close"] is not None:
        gap = round(pulse["gift_nifty"] - pulse["nifty_close"], 1)
        pulse["gift_change_pts"] = gap
        if gap > 50:
            pulse["gap_signal"] = f"Gap-Up (+{gap} pts)"
        elif gap < -50:
            pulse["gap_signal"] = f"Gap-Down ({gap} pts)"
        else:
            pulse["gap_signal"] = f"Flat ({gap:+.1f} pts)"

    return pulse


def compute_rsi(series, period: int = 14) -> float | None:
    if len(series) < period + 1:
        return None
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(window=period).mean()
    loss = (-delta.clip(upper=0)).rolling(window=period).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = 100 - (100 / (1 + rs))
    val = rsi.iloc[-1]
    return round(float(val), 1) if val == val else None


def enrich_ticker_technicals(symbol: str) -> dict[str, Any]:
    """Fetch live price, 1D/1W/1M return, 52W high distance, RSI(14), and relative volume."""
    data: dict[str, Any] = {}
    try:
        hist = yf.Ticker(f"{symbol}.NS").history(period="1y")
        if hist.empty or len(hist) < 5:
            return data

        close = hist["Close"]
        ltp = float(close.iloc[-1])
        data["ltp"] = round(ltp, 2)

        if len(close) >= 2:
            data["ret_1d"] = round(((ltp / float(close.iloc[-2])) - 1) * 100, 1)
        if len(close) >= 6:
            data["ret_1w"] = round(((ltp / float(close.iloc[-6])) - 1) * 100, 1)
        if len(close) >= 22:
            data["ret_1m"] = round(((ltp / float(close.iloc[-22])) - 1) * 100, 1)

        high_52w = float(hist["High"].max())
        data["pct_from_52w_high"] = round(((ltp / high_52w) - 1) * 100, 1)

        rsi = compute_rsi(close, 14)
        if rsi is not None:
            data["rsi_14"] = rsi

        if len(hist) >= 21:
            avg_vol_20 = float(hist["Volume"].iloc[-21:-1].mean())
            last_vol = float(hist["Volume"].iloc[-1])
            if avg_vol_20 > 0:
                data["rel_vol"] = round(last_vol / avg_vol_20, 2)
    except Exception as exc:
        print(f"WARNING: Technicals fetch failed for {symbol}: {exc}", file=sys.stderr)
    return data


def apply_extended_move_guard(picks: list[dict[str, Any]]) -> None:
    """Deterministic Python guard: flag stocks already up >=10% in 1W or RSI >= 65."""
    for p in picks:
        tech = p.get("tech") or {}
        ret_1w = tech.get("ret_1w")
        rsi_14 = tech.get("rsi_14")

        reasons: list[str] = []
        if ret_1w is not None and ret_1w >= 10.0:
            reasons.append(f"up {ret_1w:+.1f}% in 1 week")
        if rsi_14 is not None and rsi_14 >= 65.0:
            reasons.append(f"RSI {rsi_14} (stretched)")

        if reasons:
            p["extended_move"] = True
            p["extended_reason"] = " & ".join(reasons)
            p["conviction"] = "Low"
            p["action_verdict"] = "Watchlist / Wait for Pullback"
            if not p["why_to_watch"].startswith("[Extended move]"):
                p["why_to_watch"] = f"[Extended move] {p['why_to_watch']}"
        else:
            p["extended_move"] = False
            p["extended_reason"] = ""


def build_plain_english_summary(date_ist: str, picks: list[dict[str, Any]], pulse: dict[str, Any]) -> str:
    """Plain-English summary using real article facts (zero extra API calls)."""
    lines = [f"🧭 Plain-English Summary ({date_ist})"]

    # 1. Market Mood
    gap = pulse.get("gift_change_pts")
    vix = pulse.get("vix")
    if gap is None:
        open_text = "Market opening cue is unavailable right now"
    elif gap > 50:
        open_text = f"Global cues point to a higher start (about +{gap:.0f} pts)"
    elif gap < -50:
        open_text = f"Global cues point to a lower start (about {gap:.0f} pts)"
    else:
        open_text = "Global cues point to a flat, calm start"

    if vix is None:
        mood_text = f"{open_text}."
    elif vix < 14:
        mood_text = f"{open_text}, and market fear (VIX {vix}) is low."
    elif vix <= 18:
        mood_text = f"{open_text}, with normal ups and downs expected (VIX {vix})."
    else:
        mood_text = f"{open_text}, but market fear is elevated (VIX {vix}) — be extra cautious."
    lines.append(f"• Market Mood: {mood_text}")

    # 2. Split picks into calm setups vs extended/caution setups
    calm_picks = [
        p for p in picks
        if not p.get("extended_move") and p.get("action_verdict", "").lower().startswith(("buy", "accumulate"))
    ]
    extended_picks = [p for p in picks if p.get("extended_move")]
    watch_picks = [p for p in picks if p not in calm_picks and p not in extended_picks]

    def get_fact_line(p: dict[str, Any]) -> str:
        ps = (p.get("plain_summary") or "").strip()
        if ps:
            return ps
        return (p.get("why_to_watch") or "").replace("[Extended move] ", "").strip()

    if calm_picks:
        lines.append("")
        lines.append("• Worth Studying First:")
        for p in calm_picks:
            tech = p.get("tech") or {}
            price_str = f" (₹{tech['ltp']:,.0f})" if "ltp" in tech else ""
            lines.append(f"  - {p['ticker']}{price_str}: {get_fact_line(p)}")

    if extended_picks:
        lines.append("")
        lines.append("• Already Jumped / Be Patient:")
        for p in extended_picks:
            tech = p.get("tech") or {}
            price_str = f" (₹{tech['ltp']:,.0f})" if "ltp" in tech else ""
            lines.append(
                f"  - {p['ticker']}{price_str}: Already {p['extended_reason']}. {get_fact_line(p)}"
            )

    if watch_picks:
        lines.append("")
        lines.append("• Keep on Watchlist Only:")
        for p in watch_picks:
            tech = p.get("tech") or {}
            price_str = f" (₹{tech['ltp']:,.0f})" if "ltp" in tech else ""
            lines.append(f"  - {p['ticker']}{price_str}: {get_fact_line(p)}")

    # 3. Bottom Line
    lines.append("")
    if extended_picks and not calm_picks:
        bottom = "Most stocks on today's list have already moved sharply. Stay patient and wait for calmer prices."
    elif gap is not None and gap > 50:
        bottom = "Since a higher opening is likely, avoid rushing in during the first 15 minutes. Focus on steady setups."
    elif gap is not None and gap < -50:
        bottom = "If prices dip early, compare them calmly against your plan before buying anything."
    else:
        bottom = "No need to rush. Stick to steady companies and skip any stock that already jumped sharply."
    lines.append(f"• Bottom Line: {bottom}")

    return "\n".join(lines)


def open_sheet_client():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds, _ = google.auth.default(scopes=scopes)
    return gspread.authorize(creds)


def load_sheet_context(gc, sheet_id: str, seen_tab: str) -> tuple[list[str], set[str], Any, Any]:
    sh = gc.open_by_key(sheet_id)
    daily_ws = sh.worksheet("Daily_Picks")
    seen_ws = sh.worksheet(seen_tab)

    portfolio_tickers: list[str] = []
    try:
        portfolio_ws = sh.worksheet("Portfolio")
        for row in portfolio_ws.get_all_values()[1:]:
            if row and row[0].strip():
                portfolio_tickers.append(row[0].strip().upper())
    except gspread.WorksheetNotFound:
        pass

    seen_links: set[str] = set()
    for row in seen_ws.get_all_values()[1:]:
        for cell in row:
            c = cell.strip()
            if c.startswith("http"):
                seen_links.add(c)

    for row in daily_ws.get_all_values()[1:]:
        if len(row) >= 8 and row[7].strip().startswith("http"):
            seen_links.add(row[7].strip())

    return portfolio_tickers, seen_links, daily_ws, seen_ws


def extract_json_object(text: str) -> dict[str, Any]:
    cleaned = re.sub(r"```(?:json)?|```", "", text, flags=re.IGNORECASE).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1:
        return {"picks": []}
    return json.loads(cleaned[start : end + 1])


def call_gemini(
    api_key: str,
    model_name: str,
    date_ist: str,
    portfolio: list[str],
    articles: list[dict[str, str]],
) -> dict[str, Any]:
    client = genai.Client(api_key=api_key)
    prompt = f"""
You are Agent #2 (Daily Stock Discovery) for Indian equities.
Date (IST): {date_ist}
Portfolio tickers: {", ".join(portfolio) if portfolio else "None provided"}

Return up to 6 high-signal stock picks ONLY from the articles below, combining:
- Portfolio alerts (only if there is material news for an existing holding)
- New Discovery picks (stocks NOT in the portfolio tickers list — aim for at least 3–4 new picks whenever the articles support them)

Prioritize EARLY / FORWARD-LOOKING catalysts:
1. Prefer fresh order wins, tenders, capex approvals, buybacks/corporate actions, upcoming policy announcements, and new broker target upgrades.
2. When an article reports a major government/sector policy move, also consider direct listed beneficiaries mentioned in the article (not only the stock that already spiked).
3. Deprioritize "after-the-fact" stories whose headline says a stock has ALREADY surged >10% in the last 1–2 sessions (e.g., "rockets 19%", "jumps 29% in 2 days"). Only include such a stock if no better early catalysts exist — and if included, set conviction="Low" and start `why_to_watch` with "[Extended move] ".

Rules:
- Use exact single-word NSE symbols with NO spaces or leading $ (e.g., YESBANK, BHEL, RECLTD, JBMA, OLECTRA, WAAREEENER, STLTECH).
- Every `link` MUST be an exact URL copied from the Articles input below (or "" if no exact URL applies).
- Do not pull more than 2 picks from the same article URL so the list stays diverse.
- For `plain_summary`, write 2 very clear, simple sentences in everyday English for someone who does NOT know finance jargon (no RSI, DMA, YoY, or FII abbreviations). Explain what actually happened to the company in the article and the main thing to be careful about.
- Keep `why_to_watch` concise (1–2 sentences), `key_risk` concise (1 sentence), and `entry_zone` concise (1 short trigger).
- Return strictly valid JSON with this exact schema:
{{
  "date": "{date_ist}",
  "picks": [
    {{
      "ticker": "NSE_SYMBOL",
      "bucket": "Portfolio | Watchlist | Discovery",
      "catalyst_type": "Earnings | Capex | Corporate Action | News Catalyst",
      "conviction": "High | Medium | Low",
      "action_verdict": "Buy on Dip | Accumulate | Watchlist Only | Avoid (Priced In)",
      "time_horizon": "Swing (1-4w) | Positional (1-6m) | Long-term (1y+)",
      "materiality": "e.g., 8/10 - large vs revenue base",
      "entry_zone": "Short price/volume trigger",
      "plain_summary": "2 simple everyday-English sentences explaining the real news and what to watch out for",
      "why_to_watch": "Concise 1-2 sentence reason",
      "key_risk": "Concise 1 sentence risk",
      "link": "EXACT_URL_FROM_INPUT"
    }}
  ]
}}

Articles:
{json.dumps(articles, ensure_ascii=False)}
""".strip()

    models_to_try = [model_name]
    for fallback in ("gemini-2.5-flash", "gemini-2.0-flash"):
        if fallback != model_name:
            models_to_try.append(fallback)

    last_exc = None
    for m in models_to_try:
        for attempt in range(1, 3):
            try:
                resp = client.models.generate_content(model=m, contents=prompt)
                if m != model_name:
                    print(f"Used fallback Gemini model: {m}")
                return extract_json_object(resp.text or "{}")
            except Exception as exc:
                last_exc = exc
                print(
                    f"WARNING: Gemini call failed (model={m}, attempt={attempt}): {exc}",
                    file=sys.stderr,
                )
                time.sleep(5 * attempt)

    raise RuntimeError(f"All Gemini models failed: {last_exc}")


def validate_picks(
    raw_picks: list[dict[str, Any]],
    valid_links: set[str],
    portfolio: set[str],
    drop_low: bool,
) -> list[dict[str, Any]]:
    validated: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for p in raw_picks or []:
        ticker = str(p.get("ticker") or "").strip().upper().lstrip("$")
        if ticker in INVALID_TICKERS or not TICKER_RE.match(ticker):
            print(f"Skipped (invalid ticker format): {ticker!r}")
            continue

        conviction = str(p.get("conviction") or "Medium").strip().title()
        if conviction not in {"High", "Medium", "Low"}:
            conviction = "Medium"
        if drop_low and conviction == "Low":
            print(f"Skipped (low conviction): {ticker}")
            continue

        link = str(p.get("link") or "").strip()
        if link not in valid_links or not link.startswith(("http://", "https://")):
            link = ""

        pair = (ticker, link)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        bucket = str(p.get("bucket") or "").strip()
        if bucket not in {"Portfolio", "Watchlist", "Discovery"}:
            bucket = "Portfolio" if ticker in portfolio else "Discovery"

        validated.append(
            {
                "ticker": ticker,
                "bucket": bucket,
                "catalyst_type": str(p.get("catalyst_type") or "News Catalyst").strip(),
                "conviction": conviction,
                "action_verdict": str(p.get("action_verdict") or "Watchlist Only").strip(),
                "time_horizon": str(p.get("time_horizon") or "Positional (1-6m)").strip(),
                "materiality": str(p.get("materiality") or "N/A").strip(),
                "entry_zone": str(p.get("entry_zone") or "Wait for opening price action").strip(),
                "plain_summary": str(p.get("plain_summary") or "").strip(),
                "why_to_watch": str(p.get("why_to_watch") or "").strip(),
                "key_risk": str(p.get("key_risk") or "").strip(),
                "link": link,
                "tech": {},
            }
        )
    return validated


def format_tech_line(tech: dict[str, Any]) -> str:
    if not tech:
        return ""
    parts: list[str] = []
    if "ret_1w" in tech:
        parts.append(f"1W {tech['ret_1w']:+.1f}%")
    if "ret_1m" in tech:
        parts.append(f"1M {tech['ret_1m']:+.1f}%")
    if "pct_from_52w_high" in tech:
        parts.append(f"52W High: {tech['pct_from_52w_high']:+.1f}%")
    if "rsi_14" in tech:
        parts.append(f"RSI: {tech['rsi_14']}")
    if "rel_vol" in tech:
        parts.append(f"Vol: {tech['rel_vol']}x")
    return " | ".join(parts)


def format_pulse_header(date_ist: str, pulse: dict[str, Any]) -> str:
    lines = [f"🌍 Pre-Market Pulse ({date_ist} | 7:30 AM IST)"]
    gift = f"{pulse['gift_nifty']:,.1f}" if pulse.get("gift_nifty") is not None else "N/A"
    nifty = f"{pulse['nifty_close']:,.1f}" if pulse.get("nifty_close") is not None else "N/A"
    lines.append(f"• GIFT Nifty: {gift} | Nifty Prev: {nifty} → {pulse.get('gap_signal', 'Unavailable')}")

    extras: list[str] = []
    if pulse.get("vix") is not None:
        extras.append(f"India VIX: {pulse['vix']}")
    if pulse.get("sp500_fut_pct") is not None:
        extras.append(f"S&P 500 Fut: {pulse['sp500_fut_pct']:+.2f}%")
    if extras:
        lines.append("• " + " | ".join(extras))
    return "\n".join(lines)


def build_telegram_chunks(
    date_ist: str,
    picks: list[dict[str, Any]],
    pulse: dict[str, Any],
    sheets_warning: str = "",
) -> list[str]:
    pulse_banner = format_pulse_header(date_ist, pulse)

    if not picks:
        msg = f"{pulse_banner}\n\n📊 Morning Screener ({date_ist}) — No new qualifying picks."
        if sheets_warning:
            msg += f"\n\n{sheets_warning}"
        msg += "\n\nResearch only — not investment advice."
        return [msg]

    summary_block = build_plain_english_summary(date_ist, picks, pulse)
    groups = [picks[i : i + 3] for i in range(0, len(picks), 3)]
    total = len(groups)
    messages: list[str] = []

    for idx, group in enumerate(groups, start=1):
        lines: list[str] = []
        if idx == 1:
            lines.extend([pulse_banner, "", summary_block, ""])
        lines.extend([f"📊 Morning Screener ({date_ist}) — Part {idx}/{total}", ""])

        start_num = (idx - 1) * 3 + 1
        for offset, p in enumerate(group):
            num = start_num + offset
            tech = p.get("tech") or {}
            ltp_str = f" — ₹{tech['ltp']:,.2f}" if "ltp" in tech else ""
            tech_line = format_tech_line(tech)
            source_line = f"• Source: {p['link']}" if p["link"] else "• Source: N/A"

            lines.append(f"{num}. {p['ticker']} ({p['bucket']} | {p['catalyst_type']} | {p['conviction']}){ltp_str}")
            lines.append(f"• Signal: {p['action_verdict']} | Horizon: {p['time_horizon']} | Materiality: {p['materiality']}")
            if tech_line:
                lines.append(f"• Tech: {tech_line}")
            else:
                lines.append("• Tech: Unavailable (verify NSE ticker symbol)")
            lines.extend(
                [
                    f"• Why: {p['why_to_watch']}",
                    f"• Entry: {p['entry_zone']}",
                    f"• Risk: {p['key_risk']}",
                    source_line,
                    "",
                ]
            )
        if sheets_warning and idx == total:
            lines.extend([sheets_warning, ""])
        lines.append("Research only — not investment advice.")
        msg = "\n".join(lines).strip()
        if msg not in messages:
            messages.append(msg)

    return messages


def split_for_telegram(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if current_len + len(line) > max_len and current:
            chunks.append("".join(current).strip())
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += len(line)
    if current:
        chunks.append("".join(current).strip())
    return [c for c in chunks if c]


def send_telegram(token: str, chat_id: str, messages: list[str]) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    expanded: list[str] = []
    for msg in messages:
        expanded.extend(split_for_telegram(msg))
    for msg in expanded:
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": msg,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
        if not resp.ok:
            print(f"ERROR: Telegram API {resp.status_code}: {resp.text}", file=sys.stderr)
        resp.raise_for_status()


def main() -> int:
    dry_run = env_bool("DRY_RUN", False)
    enable_sheets = env_bool("ENABLE_SHEETS", True)
    drop_low = env_bool("DROP_LOW_CONVICTION", False)
    skip_nse_holidays = env_bool("SKIP_NSE_HOLIDAYS", False)
    seen_tab = os.getenv("SEEN_LINKS_TAB", "Seen_Links").strip() or "Seen_Links"
    model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

    now_ist = datetime.now(IST)
    date_ist = now_ist.strftime("%Y-%m-%d")

    if skip_nse_holidays:
        if now_ist.weekday() >= 5:
            print(f"Skipping run: {date_ist} is a weekend (NSE closed).")
            return 0
        if date_ist in NSE_HOLIDAYS:
            print(f"Skipping run: {date_ist} is an NSE holiday ({NSE_HOLIDAYS[date_ist]}).")
            return 0

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    sheet_id = os.getenv("GOOGLE_SHEETS_ID", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not gemini_key:
        print("ERROR: GEMINI_API_KEY is required", file=sys.stderr)
        return 1

    pulse = fetch_market_pulse()
    print(f"Market pulse: {pulse}")

    raw_items = fetch_rss_items()
    print(f"Fetched {len(raw_items)} fresh RSS items")

    portfolio: list[str] = []
    seen_links: set[str] = set()
    daily_ws = None
    seen_ws = None

    if enable_sheets and sheet_id:
        try:
            gc = open_sheet_client()
            portfolio, seen_links, daily_ws, seen_ws = load_sheet_context(gc, sheet_id, seen_tab)
            print(f"Loaded {len(portfolio)} portfolio tickers and {len(seen_links)} seen links")
        except Exception as exc:
            print(f"WARNING: Sheets read failed ({exc}); continuing without sheet context", file=sys.stderr)

    fresh_items = [it for it in raw_items if it["link"] not in seen_links][:60]
    valid_links = {it["link"] for it in fresh_items}
    print(f"Fresh items for LLM: {len(fresh_items)}")

    payload = call_gemini(gemini_key, model_name, date_ist, portfolio, fresh_items)
    picks = validate_picks(payload.get("picks", []), valid_links, set(portfolio), drop_low)
    print(f"Validated picks: {len(picks)}")

    # Enrich validated picks with live price & technicals via yfinance
    for p in picks:
        p["tech"] = enrich_ticker_technicals(p["ticker"])

    # Enforce deterministic Python guard on extended moves
    apply_extended_move_guard(picks)

    sheets_warning = ""
    daily_write_ok = False

    if not dry_run and enable_sheets and daily_ws is not None and picks:
        rows = [
            [
                date_ist,
                p["ticker"],
                p["bucket"],
                p["catalyst_type"],
                p["why_to_watch"],
                p["key_risk"],
                p["conviction"],
                p["link"],
            ]
            for p in picks
        ]
        try:
            daily_ws.append_rows(rows, value_input_option="USER_ENTERED")
            daily_write_ok = True
            print(f"Appended {len(rows)} rows to Daily_Picks")
        except Exception as exc:
            print(f"WARNING: Failed to append to Daily_Picks ({exc}); continuing to Telegram", file=sys.stderr)
            sheets_warning = "⚠️ Note: Google Sheets write failed (check Editor access on Daily_Picks)."

        if daily_write_ok and seen_ws is not None:
            new_links = [p["link"] for p in picks if p["link"] and p["link"] not in seen_links]
            if new_links:
                try:
                    now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
                    seen_ws.append_rows([[lnk, now_str] for lnk in new_links], value_input_option="USER_ENTERED")
                    print(f"Logged {len(new_links)} links to {seen_tab}")
                except Exception as exc:
                    print(f"WARNING: Failed to append to {seen_tab} ({exc})", file=sys.stderr)

    messages = build_telegram_chunks(date_ist, picks, pulse=pulse, sheets_warning=sheets_warning)

    if dry_run:
        print("DRY_RUN=true — skipping Sheets append and Telegram send")
        for m in messages:
            print("--- TELEGRAM PREVIEW ---")
            print(m)
        return 0

    if tg_token and tg_chat_id:
        send_telegram(tg_token, tg_chat_id, messages)
        print(f"Sent {len(messages)} Telegram message(s)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
