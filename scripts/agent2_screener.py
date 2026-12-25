import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import google.auth
import gspread
import requests
from google import genai

IST = timezone(timedelta(hours=5, minutes=30))

RSS_FEEDS = [
    ("Moneycontrol Results", "https://www.moneycontrol.com/rss/results.xml"),
    ("LiveMint Markets", "https://www.livemint.com/rss/markets"),
    ("ET Stocks", "https://economictimes.indiatimes.com/markets/stocks/rssfeeds/2146842.cms"),
]

TICKER_RE = re.compile(r"^[A-Z0-9&-]{2,15}$")
INVALID_TICKERS = {"", "GENERAL", "N/A", "NA", "NONE", "UNKNOWN"}


def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def fetch_rss_items() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for source, url in RSS_FEEDS:
        parsed = feedparser.parse(url)
        for entry in parsed.entries[:40]:
            link = (entry.get("link") or "").strip()
            title = (entry.get("title") or "").strip()
            summary = re.sub(r"<[^>]+>", " ", entry.get("summary") or "").strip()
            published = (entry.get("published") or entry.get("updated") or "").strip()
            if link and title:
                items.append(
                    {
                        "source": source,
                        "title": title,
                        "summary": summary[:400],
                        "published": published,
                        "link": link,
                    }
                )
    return items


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
- Use exact single-word NSE symbols with NO spaces (e.g., YESBANK, BHEL, RECLTD, JBMA, OLECTRA, WAAREEENER).
- Every `link` MUST be an exact URL copied from the Articles input below (or "" if no exact URL applies).
- Do not pull more than 2 picks from the same article URL so the list stays diverse.
- Keep `why_to_watch` concise (1–2 sentences) and `key_risk` concise (1 sentence).
- Return strictly valid JSON with this exact schema:
{{
  "date": "{date_ist}",
  "picks": [
    {{
      "ticker": "NSE_SYMBOL",
      "bucket": "Portfolio | Watchlist | Discovery",
      "catalyst_type": "Earnings | Capex | Corporate Action | News Catalyst",
      "conviction": "High | Medium | Low",
      "why_to_watch": "Concise 1-2 sentence reason",
      "key_risk": "Concise 1 sentence risk",
      "link": "EXACT_URL_FROM_INPUT"
    }}
  ]
}}

Articles:
{json.dumps(articles, ensure_ascii=False)}
""".strip()

    resp = client.models.generate_content(model=model_name, contents=prompt)
    return extract_json_object(resp.text or "{}")


def validate_picks(
    raw_picks: list[dict[str, Any]],
    valid_links: set[str],
    portfolio: set[str],
    drop_low: bool,
) -> list[dict[str, str]]:
    validated: list[dict[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for p in raw_picks or []:
        ticker = str(p.get("ticker") or "").strip().upper()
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
                "why_to_watch": str(p.get("why_to_watch") or "").strip(),
                "key_risk": str(p.get("key_risk") or "").strip(),
                "link": link,
            }
        )
    return validated


def build_telegram_chunks(
    date_ist: str,
    picks: list[dict[str, str]],
    sheets_warning: str = "",
) -> list[str]:
    if not picks:
        msg = f"📊 Morning Screener ({date_ist}) — No new qualifying picks."
        if sheets_warning:
            msg += f"\n\n{sheets_warning}"
        msg += "\n\nResearch only — not investment advice."
        return [msg]

    groups = [picks[i : i + 4] for i in range(0, len(picks), 4)]
    total = len(groups)
    messages: list[str] = []

    for idx, group in enumerate(groups, start=1):
        lines = [f"📊 Morning Screener ({date_ist}) — Part {idx}/{total}", ""]
        start_num = (idx - 1) * 4 + 1
        for offset, p in enumerate(group):
            num = start_num + offset
            source_line = f"- Source: {p['link']}" if p["link"] else "- Source"
            lines.extend(
                [
                    f"{num}. {p['ticker']} ({p['bucket']} | {p['catalyst_type']} | {p['conviction']})",
                    f"- Why: {p['why_to_watch']}",
                    f"- Risk: {p['key_risk']}",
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


def send_telegram(token: str, chat_id: str, messages: list[str]) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for msg in messages:
        resp = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": msg,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
        resp.raise_for_status()


def main() -> int:
    dry_run = env_bool("DRY_RUN", False)
    enable_sheets = env_bool("ENABLE_SHEETS", True)
    drop_low = env_bool("DROP_LOW_CONVICTION", False)
    seen_tab = os.getenv("SEEN_LINKS_TAB", "Seen_Links").strip() or "Seen_Links"
    model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    sheet_id = os.getenv("GOOGLE_SHEETS_ID", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not gemini_key:
        print("ERROR: GEMINI_API_KEY is required", file=sys.stderr)
        return 1

    date_ist = datetime.now(IST).strftime("%Y-%m-%d")
    raw_items = fetch_rss_items()
    print(f"Fetched {len(raw_items)} RSS items")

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

    messages = build_telegram_chunks(date_ist, picks, sheets_warning=sheets_warning)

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
