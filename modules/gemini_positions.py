"""
gemini_positions.py -- POST /api/gemini-positions-analysis (ib_server.py).

Sends a single prompt covering every currently held position to Google's
Gemini API and returns its free-form commentary (what's moving the names,
anything that stands out in the news/insider/institutional data this
project already has on file). One request for the whole book, not one per
ticker, to stay well inside Gemini's free tier.

Lazily imported by ib_server.py the same way modules/chatbot.py is -- a
machine without GEMINI_API_KEY set still runs as a normal price-streaming
server; only this one endpoint fails, with a plain-language error.

Uses the project's own cached data files (same sources modules/chatbot.py
already reads for its tools), not a fresh network pull per call -- the
whole point is to reuse what's already on disk, same as chatbot.py's
arm's-length convention.
"""
import csv
import json
import os

from dotenv import load_dotenv
from google import genai

load_dotenv()

DATA_DIR = "data"
SORTED_SCREEN_CSV = os.path.join(DATA_DIR, "output", "sorted_screen.csv")
NEWS_FILE = os.path.join(DATA_DIR, "IB", "news.json")  # actual headline text -- see ib_server.py's own news cache
FORM4_FILE = os.path.join(DATA_DIR, "sec", "form4", "insider_transactions.json")
THIRTEENF_FILE = os.path.join(DATA_DIR, "sec", "13f", "institutional_holdings.json")

MODEL = "gemini-3.5-flash-lite"  # gemini-2.5-flash was retired for new API keys -- confirmed live 2026-12-08
HEADLINES_PER_TICKER = 8  # most-recent N -- enough for Gemini to summarize without bloating the prompt


class GeminiError(Exception):
    pass


def _load_json_or_empty(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _screen_rows_by_ticker():
    rows = {}
    try:
        with open(SORTED_SCREEN_CSV) as f:
            for row in csv.DictReader(f):
                rows[row["ticker"]] = row
    except FileNotFoundError:
        pass
    return rows


def _build_prompt(live_state):
    """live_state: {"positions": {ticker: {shares, avgCost, ...}}, "prices":
    {ticker: price}, "account": {...}} -- same shape _handle_chat already
    snapshots under `lock` for modules/chatbot.py."""
    positions = (live_state or {}).get("positions") or {}
    prices = (live_state or {}).get("prices") or {}
    screen = _screen_rows_by_ticker()
    news = _load_json_or_empty(NEWS_FILE)
    insiders = _load_json_or_empty(FORM4_FILE)
    inst = _load_json_or_empty(THIRTEENF_FILE)

    lines = [
        "You are a buy-side analyst assistant. Below is my current stock "
        "portfolio plus whatever data this screener has on file for each "
        "name, including actual recent news headlines. For EACH ticker, "
        "write a short Google-Finance-style news summary: what's actually "
        "been happening lately based on the headlines (not just a count of "
        "them), plus anything else in the data that stands out (rating/"
        "score, insider buying/selling, institutional ownership). Then end "
        "with a brief overall portfolio-level takeaway. Be concise, no "
        "boilerplate disclaimers.",
        "",
    ]
    for ticker, pos in sorted(positions.items()):
        shares = pos.get("shares")
        if not shares:
            continue
        row = screen.get(ticker, {})
        price = prices.get(ticker)
        avg_cost = pos.get("avgCost")
        unrealized_pct = None
        if price and avg_cost:
            try:
                unrealized_pct = (float(price) / float(avg_cost) - 1) * 100
            except (TypeError, ValueError):
                pass
        lines.append(f"## {ticker}")
        lines.append(
            f"Position: {shares} shares, avg cost {avg_cost}, last price {price}"
            + (f", unrealized {unrealized_pct:+.1f}%" if unrealized_pct is not None else "")
        )
        if row:
            lines.append(
                f"Screener rating: {row.get('rating')} (score percentile), "
                f"sector: {row.get('sector')}"
            )
        articles = sorted(news.get(ticker) or [], key=lambda a: a.get("time") or "", reverse=True)
        if articles:
            lines.append("Recent headlines (most recent first):")
            for a in articles[:HEADLINES_PER_TICKER]:
                lines.append(f"  - [{a.get('time', '')[:10]}] {a.get('headline', '')}")
        ins = insiders.get(ticker)
        if ins:
            lines.append(f"Insider Form 4 filings on file: {len(ins)}")
        institutional = inst.get(ticker)
        if institutional:
            lines.append(f"Institutional 13F holder data on file: {len(institutional)} holders")
        lines.append("")
    return "\n".join(lines)


def analyze_positions(live_state):
    """Returns Gemini's text response, or raises GeminiError with a
    plain-language message (missing key, empty portfolio, API failure)."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise GeminiError("GEMINI_API_KEY not set in .env -- get a free key at ai.google.dev")

    positions = (live_state or {}).get("positions") or {}
    if not any(p.get("shares") for p in positions.values()):
        raise GeminiError("No open positions to analyze")

    prompt = _build_prompt(live_state)
    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(model=MODEL, contents=prompt)
    except Exception as e:
        raise GeminiError(f"Gemini request failed: {e}")
    return response.text
