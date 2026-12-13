"""
sec_edgar.py — SEC EDGAR fetchers (Form 4 insider transactions, 13F
institutional holdings, XBRL company facts).

EDGAR's own JSON/XML endpoints (data.sec.gov, sec.gov/Archives) are
completely free and need no API key or account -- the only requirement is
a descriptive User-Agent header (SEC_USER_AGENT below) identifying the
requester, and staying under the ~10 req/sec fair-access rate limit (see
_rate_limit). Kept as its own file, separate from social_sentiment.py,
since it's a different data source with its own rate limit and its own
CIK-based addressing scheme -- same "separate download, separate file"
precedent as social_sentiment.py vs. the yfinance fetch in IBApp.py.

Form 4, XBRL company facts, and 13F institutional holdings are all
implemented -- see each section's own docstring below for how it differs
(13F in particular works nothing like the other two; see its intro).

Writes data/sec/form4/insider_transactions.json: {ticker: [{accessionNumber,
filingDate, insiderName, officerTitle, isOfficer, isDirector,
isTenPercentOwner, transactions: [{date, code, shares, pricePerShare,
acquiredDisposed, sharesOwnedAfter}, ...]}, ...]}, merged with whatever
was already in the file so tickers outside the current batch keep their
last known filings. Non-derivative transactions only (ordinary common
stock buys/sells) -- derivative transactions (options, RSUs) aren't
parsed yet.

Writes data/sec/xbrl/company_facts.json: {ticker: {metric: [{end, val, fy},
...]}} -- one entry per fiscal year-end, oldest to newest, for whichever of
XBRL_CONCEPTS' six metrics (revenue, netIncome, operatingIncome,
totalAssets, stockholdersEquity, dilutedEPS) this issuer has annual (10-K)
data for -- see fetch_xbrl_facts_for_ticker. Multi-year history straight
from XBRL, not yfinance's single-point-in-time TTM snapshot (raw_data.json).
Merged across runs, same as insider_transactions.json above.

Writes data/sec/13f/institutional_holdings.json: {ticker: {totalValueUsd,
totalShares, putShares, callShares, holderCount, pctShareChangeQoQ}} --
see fetch_13f_holdings. Unlike Form 4/XBRL, 13F is filed BY institutional
managers ABOUT what they hold, not by the issuer itself, so there's no
per-ticker CIK to query -- this instead downloads SEC's own quarterly
bulk dataset (every manager's holdings, one ~90MB file, TWO of them --
current quarter and prior, to compute pctShareChangeQoQ) and matches rows
to tickers by normalized company name, the only available free join key
(the bulk data has no ticker field, only CUSIP, and there's no free
ticker->CUSIP crosswalk). Overwrites the file wholesale each run rather
than merging, since a stale prior quarter's figures for a ticker outside
the current run would otherwise linger. Both quarterly bulk .zip files
are kept on disk under data/sec/ directly (not data/sec/13f/ -- explicit
instruction) rather than discarded after one use, and reused as-is by a
later run that asks for the same quarter again instead of re-downloading.

INFOTABLE.tsv's PUTCALL column marks a row as an options position (blank
for plain common stock, "Put" or "Call" otherwise) -- totalValueUsd/
totalShares/holderCount/pctShareChangeQoQ only ever count blank (common
stock) rows, i.e. actual share ownership; Put/Call rows are aggregated
separately into putShares/callShares and never blended into the common-
stock totals. Note the 13F schema has no long/short indicator -- a bought
put and a written (sold) put both file identically as PUTCALL="Put" with
a positive SSHPRNAMT, so putShares/callShares mean "disclosed option
exposure of this type," not "bullish" or "bearish" on their own.

Also writes data/sec/13f/institutional_holders.json: {ticker: [{name,
valueUsd, shares, putShares, callShares}, ...]}, sorted by valueUsd
descending and capped to MAX_HOLDERS_PER_TICKER -- the actual named
institutions (e.g. "BERKSHIRE HATHAWAY INC") holding each ticker as of
the CURRENT quarter only, resolved from the same bulk zip's
COVERPAGE.tsv (join key ACCESSION_NUMBER -> FILINGMANAGER_NAME) that
institutional_holdings.json's aggregate totals already come from -- no
extra download. valueUsd/shares here are common-stock-only, same as the
aggregate above; a filer with ONLY options exposure (no common stock) in
a ticker still gets a row, with valueUsd/shares at 0 and putShares/
callShares carrying its option position -- and since the table is
capped to MAX_HOLDERS_PER_TICKER by valueUsd (common-stock value)
descending, such an options-only filer can be pushed out of the top N
even with large option exposure.
"""

import csv
import io
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import requests

DATA_DIR = "data"
SEC_DIR = os.path.join(DATA_DIR, "sec")
FORM4_DIR = os.path.join(SEC_DIR, "form4")
THIRTEENF_DIR = os.path.join(SEC_DIR, "13f")
XBRL_DIR = os.path.join(SEC_DIR, "xbrl")
for _dir in (FORM4_DIR, THIRTEENF_DIR, XBRL_DIR):
    os.makedirs(_dir, exist_ok=True)

CIK_MAP_FILE = os.path.join(SEC_DIR, "company_tickers.json")
FORM4_FILE = os.path.join(FORM4_DIR, "insider_transactions.json")
XBRL_FACTS_FILE = os.path.join(XBRL_DIR, "company_facts.json")
THIRTEENF_FILE = os.path.join(THIRTEENF_DIR, "institutional_holdings.json")
# Separate file (not merged into THIRTEENF_FILE's per-ticker aggregate) --
# explicit instruction: named institutional holders, not just the
# aggregate totals THIRTEENF_FILE already carries. See fetch_13f_holdings.
THIRTEENF_HOLDERS_FILE = os.path.join(THIRTEENF_DIR, "institutional_holders.json")
# Per ticker, not a hard SEC limit -- some large-caps have hundreds of
# 13F filers; capped to the top N by position value to keep
# THIRTEENF_HOLDERS_FILE a reasonable size (a name/value/shares row per
# holder, not the full aggregate THIRTEENF_FILE already is).
MAX_HOLDERS_PER_TICKER = 15

# SEC asks every requester to self-identify; this isn't a credential, just
# a contact string SEC can use if a script misbehaves.
SEC_USER_AGENT = "ibkr_pe insider-transaction-research andrea.luzzi0@gmail.com"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
TICKER_CIK_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
XBRL_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
# No versioned/stable API for "give me the latest quarter" -- just this
# page, which lists each quarter's bulk dataset newest-first.
THIRTEENF_DATASETS_PAGE = "https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets"

# Each logical metric maps to a fallback chain of us-gaap XBRL tags -- the
# first tag with USD data wins. Companies migrated tags over time (e.g. the
# ASC 606 revenue-recognition standard moved most issuers off the old
# "Revenues" tag around 2018 onto
# "RevenueFromContractWithCustomerExcludingAssessedTax" -- verified against
# AAPL's own real filings: "Revenues" data stops at fiscal 2018, the new tag
# picks up from there), so a single fixed tag name would silently go empty
# for years on one side of that migration.
XBRL_CONCEPTS = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"],
    "netIncome": ["NetIncomeLoss"],
    "operatingIncome": ["OperatingIncomeLoss"],
    "totalAssets": ["Assets"],
    "stockholdersEquity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "dilutedEPS": ["EarningsPerShareDiluted"],
    # Weighted-average diluted share count -- an independent read on
    # sharesOutstanding, which yfinance's summary field gets wrong for
    # names with a recent split / ticker migration (confirmed live: it
    # had Gold.com at ~29M vs a real ~1.7B). A loss-maker's diluted count
    # collapses to basic (anti-dilutive), so the basic and combined tags
    # are in the fallback chain.
    "dilutedShares": [
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
        "WeightedAverageNumberOfSharesOutstandingBasic",
    ],
    # Free cash flow's two legs (modules.derive.reconcile_price_to_fcf) --
    # both filed as POSITIVE cash-outflow/inflow magnitudes in a 10-K/10-Q's
    # cash flow statement (confirmed live: never negative for a real
    # capex line), unlike Eulerpool's own `capex`, which that endpoint
    # returns already negated (see that function's own docstring).
    "operatingCashFlow": ["NetCashProvidedByUsedInOperatingActivities"],
    "capex": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsForCapitalExpenditures",
    ],
    # quickRatio/currentRatio's SEC leg (modules.derive.reconcile_liquidity)
    # -- all three are balance-sheet instant concepts, same shape as
    # totalAssets/stockholdersEquity above. inventory has no fallback tag
    # (InventoryNet is filed even by issuers with zero inventory, as 0,
    # rather than omitted -- confirmed live) and is allowed to be missing
    # entirely for a service business with no such line at all.
    "assetsCurrent": ["AssetsCurrent"],
    "liabilitiesCurrent": ["LiabilitiesCurrent"],
    "inventory": ["InventoryNet"],
    # priceToTangibleBook's SEC leg (modules.derive.reconcile_price_to_tangible_book)
    # -- Financials-only substitute for priceToFCF (see that factor's own
    # comment in scoring.FACTOR_WEIGHTS): a bank's operating cash flow is
    # dominated by loan/deposit volume, not profitability, so there's no
    # clean FCF-family measure for it; tangible book value strips goodwill/
    # other intangibles (frequently large for an acquisitive bank, and zero
    # loss-absorbing capital) out of stockholdersEquity -- the valuation
    # lens bank equity analysts actually use in place of P/FCF. Both allowed
    # to be missing entirely (default 0, same treatment as inventory above)
    # for a bank with no acquired goodwill/intangibles at all. JPM doesn't
    # file IntangibleAssetsNetExcludingGoodwill at all (confirmed live,
    # 404) -- FiniteLivedIntangibleAssetsNet is its own fallback, filed
    # annual-only.
    "goodwill": ["Goodwill"],
    "intangibleAssets": ["IntangibleAssetsNetExcludingGoodwill", "FiniteLivedIntangibleAssetsNet"],
}
# Non-USD XBRL units, keyed by the XBRL_CONCEPTS metric name. EPS is filed
# under "USD/shares", share counts under "shares"; everything else is
# plain "USD". (fetch_xbrl_facts_for_ticker was previously hardcoded to
# "USD", which silently produced ZERO dilutedEPS rows for every ticker.)
XBRL_CONCEPT_UNITS = {
    "dilutedEPS": "USD/shares",
    "dilutedShares": "shares",
}
# totalAssets/stockholdersEquity are balance-sheet figures reported as of a
# single instant (just `end`, no `start`); every other concept here is an
# income-statement figure reported over a start..end duration -- see
# _annual_facts, which filters each shape differently.
XBRL_INSTANT_CONCEPTS = {
    "totalAssets", "stockholdersEquity", "assetsCurrent", "liabilitiesCurrent",
    "inventory", "goodwill", "intangibleAssets",
}

# How far back to pull Form 4 filings -- bounds both the request volume
# (a high-filing-frequency mega-cap files dozens a month) and the output
# file size, while still covering "recent insider activity."
FORM4_LOOKBACK_DAYS = 90
# This mapping (new tickers/IPOs aside) barely changes; no need to refetch
# more than about once a week.
CIK_MAP_MAX_AGE_DAYS = 7

MAX_WORKERS = 4
RETRY_SLEEP_SECONDS = 5
# SEC's fair-access policy caps requests at ~10/sec per IP, shared across
# every concurrent worker -- not a per-worker budget -- so this lock/
# timestamp pair is a single global throttle every request (from any
# thread) passes through, rather than relying on MAX_WORKERS alone to
# stay under the cap.
_rate_lock = threading.Lock()
_last_request_time = [0.0]
MIN_REQUEST_INTERVAL = 0.11  # ~9/sec, a small margin under the 10/sec cap


def _rate_limit():
    with _rate_lock:
        wait = _last_request_time[0] + MIN_REQUEST_INTERVAL - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_request_time[0] = time.time()


def _sec_get(url, timeout=15):
    """Rate-limited GET with SEC's required User-Agent header and the same
    3-attempt retry convention this project's other fetchers use. Returns
    None (rather than raising) after 3 failed attempts, so one bad ticker
    doesn't take down the whole batch. timeout is overridden by callers
    fetching the ~90MB quarterly 13F bulk dataset -- 15s is fine for every
    other request this module makes, but nowhere near enough for that."""
    for attempt in range(3):
        _rate_limit()
        try:
            resp = requests.get(url, headers={"User-Agent": SEC_USER_AGENT}, timeout=timeout)
            if resp.status_code == 429:
                time.sleep(RETRY_SLEEP_SECONDS)
                continue
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException:
            if attempt == 2:
                return None
            time.sleep(1.5)
    return None


def _load_cik_map(force_refresh=False):
    """Returns {TICKER: zero-padded-10-digit CIK string}, cached to
    CIK_MAP_FILE and refetched only if older than CIK_MAP_MAX_AGE_DAYS."""
    try:
        stale = (time.time() - os.path.getmtime(CIK_MAP_FILE)) > CIK_MAP_MAX_AGE_DAYS * 86400
    except FileNotFoundError:
        stale = True

    if not stale and not force_refresh:
        with open(CIK_MAP_FILE) as f:
            return json.load(f)

    resp = _sec_get(TICKER_CIK_MAP_URL)
    if resp is None:
        # Fall back to whatever's cached, even if stale, rather than
        # failing the whole run over a transient SEC outage.
        if os.path.exists(CIK_MAP_FILE):
            with open(CIK_MAP_FILE) as f:
                return json.load(f)
        return {}

    raw = resp.json()
    cik_map = {entry["ticker"].upper(): str(entry["cik_str"]).zfill(10) for entry in raw.values()}
    with open(CIK_MAP_FILE, "w") as f:
        json.dump(cik_map, f)
    return cik_map


def _xml_text(el, path):
    child = el.find(path)
    return child.text.strip() if child is not None and child.text else None


def _xml_value(el, path):
    """For the schema's common <path><value>X</value></path> shape."""
    return _xml_text(el, f"{path}/value")


def _xml_float(el, path):
    try:
        return float(_xml_value(el, path))
    except (TypeError, ValueError):
        return None


def _parse_form4_xml(xml_bytes):
    """Parses one Form 4 <ownershipDocument> into {insiderName,
    officerTitle, isOfficer, isDirector, isTenPercentOwner, transactions}.
    transactions covers nonDerivativeTransaction entries only (ordinary
    common stock) -- derivativeTransaction (options/RSUs) isn't parsed."""
    root = ET.fromstring(xml_bytes)
    owner = root.find("reportingOwner")
    owner_name = None
    officer_title = is_officer = is_director = is_ten_pct = None
    if owner is not None:
        owner_id = owner.find("reportingOwnerId")
        if owner_id is not None:
            owner_name = _xml_text(owner_id, "rptOwnerName")
        rel = owner.find("reportingOwnerRelationship")
        if rel is not None:
            officer_title = _xml_text(rel, "officerTitle")
            is_officer = _xml_text(rel, "isOfficer")
            is_director = _xml_text(rel, "isDirector")
            is_ten_pct = _xml_text(rel, "isTenPercentOwner")

    transactions = [
        {
            "date": _xml_value(tx, "transactionDate"),
            # Unlike the other transaction fields, transactionCode is a
            # plain enumerated string with no <value>/<footnoteId> wrapper
            # (verified against a real filing) -- direct text, not _xml_value.
            "code": _xml_text(tx, "transactionCoding/transactionCode"),
            "shares": _xml_float(tx, "transactionAmounts/transactionShares"),
            "pricePerShare": _xml_float(tx, "transactionAmounts/transactionPricePerShare"),
            "acquiredDisposed": _xml_value(tx, "transactionAmounts/transactionAcquiredDisposedCode"),
            "sharesOwnedAfter": _xml_float(tx, "postTransactionAmounts/sharesOwnedFollowingTransaction"),
        }
        for tx in root.findall(".//nonDerivativeTransaction")
    ]
    return {
        "insiderName": owner_name,
        "officerTitle": officer_title,
        "isOfficer": is_officer,
        "isDirector": is_director,
        "isTenPercentOwner": is_ten_pct,
        "transactions": transactions,
    }


def _list_form4_filings(cik, since_date):
    """[{accessionNumber, filingDate, primaryDocument}, ...] for form=="4"
    filings on or after since_date (a "YYYY-MM-DD" string), from the
    issuer's own submissions feed. Only searches the "recent" filings
    array SEC returns inline (up to ~1000 filings across every form
    type for that issuer) -- older filings would need the paginated
    files SEC references separately, not fetched here since
    FORM4_LOOKBACK_DAYS is well inside that window for any issuer this
    screener covers."""
    resp = _sec_get(SUBMISSIONS_URL.format(cik=cik))
    if resp is None:
        return []
    recent = resp.json().get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    return [
        {
            "accessionNumber": recent["accessionNumber"][i],
            "filingDate": recent["filingDate"][i],
            "primaryDocument": recent["primaryDocument"][i],
        }
        for i, form in enumerate(forms)
        if form == "4" and recent["filingDate"][i] >= since_date
    ]


def _raw_document_url(cik_no_padding, accession_number, primary_document):
    # primaryDocument from the submissions feed (e.g.
    # "xslF345X06/form4.xml") points at EDGAR's XSL-rendered HTML view of
    # the filing, not the underlying data -- the raw XML with the same
    # basename sits one level up, directly in the accession folder
    # (verified against a real filing: xslF345X06/form4.xml renders as
    # HTML, plain form4.xml at the accession root is the actual XML).
    accession_no_dashes = accession_number.replace("-", "")
    filename = primary_document.rsplit("/", 1)[-1]
    return f"https://www.sec.gov/Archives/edgar/data/{cik_no_padding}/{accession_no_dashes}/{filename}"


def fetch_form4_for_ticker(cik, since_date):
    """Every Form 4 filing (see _list_form4_filings) for one issuer CIK,
    each parsed into _parse_form4_xml's shape plus its own
    accessionNumber/filingDate. Skips (doesn't fail the batch over) a
    filing whose document fails to fetch or doesn't parse as XML."""
    cik_no_padding = str(int(cik))
    filings_out = []
    for filing in _list_form4_filings(cik, since_date):
        url = _raw_document_url(cik_no_padding, filing["accessionNumber"], filing["primaryDocument"])
        resp = _sec_get(url)
        if resp is None:
            continue
        try:
            parsed = _parse_form4_xml(resp.content)
        except ET.ParseError:
            continue
        parsed["accessionNumber"] = filing["accessionNumber"]
        parsed["filingDate"] = filing["filingDate"]
        filings_out.append(parsed)
    return filings_out


def fetch_form4(tickers, max_workers=MAX_WORKERS, lookback_days=FORM4_LOOKBACK_DAYS):
    """Fetches Form 4 insider-transaction filings for tickers and merges
    the result into insider_transactions.json. Tickers with no CIK match
    (delisted, non-EDGAR-registered, etc.) are silently skipped. Returns
    the {ticker: [...]} dict fetched this call (not the full merged
    file)."""
    cik_map = _load_cik_map()
    since_date = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    def fetch_one(ticker):
        cik = cik_map.get(ticker.upper())
        if cik is None:
            return ticker, None
        return ticker, fetch_form4_for_ticker(cik, since_date)

    total = len(tickers)
    # Each ticker is 1 submissions-list request plus 1 per filing found, all
    # sharing the single ~9 req/sec global throttle (see _rate_limit) -- a
    # full run over hundreds of tickers can take a while with nothing to
    # show for it otherwise, so this prints one line per ticker as it
    # finishes (flush=True since this is commonly run with stdout
    # redirected to a log file, e.g. `python main.py form4 > log 2>&1 &`,
    # where the default block-buffering would otherwise hide progress
    # until the buffer fills or the process exits).
    print(
        f"Fetching Form 4 filings for {total} tickers from SEC EDGAR "
        f"(~9 req/sec rate limit, {lookback_days}-day lookback -- this can take a while)...",
        flush=True,
    )

    results = {}
    no_cik = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(fetch_one, t): t for t in tickers}
        for fut in as_completed(futures):
            ticker, filings = fut.result()
            done += 1
            if filings is None:
                no_cik += 1
                print(f"[{done}/{total}] {ticker}: no CIK match, skipped", flush=True)
                continue
            results[ticker] = filings
            tx_count = sum(len(f["transactions"]) for f in filings)
            print(
                f"[{done}/{total}] {ticker}: {len(filings)} filing(s), {tx_count} transaction(s)",
                flush=True,
            )

    try:
        with open(FORM4_FILE) as f:
            existing = json.load(f)
    except FileNotFoundError:
        existing = {}
    existing.update(results)

    with open(FORM4_FILE, "w") as f:
        json.dump(existing, f, indent=2)
    print(f"Wrote {FORM4_FILE} ({len(results)}/{len(tickers)} tickers fetched, {no_cik} had no CIK match)")

    return results


# ---------------------------------------------------------------------- #
#  XBRL company facts                                                     #
# ---------------------------------------------------------------------- #
def _tags_disagree(tag_points_list, tol=0.10):
    """True if two of a metric's fallback tags both carry a 10-K point for
    the SAME fiscal-year end with values differing by more than `tol`
    relative. XBRL_CONCEPTS' fallback chains were designed for a tag
    *migration* (one tag stops, the next picks up where it left off --
    e.g. AAPL's own "Revenues" ends 2018-09-29 at the same value
    "RevenueFromContractWithCustomerExcludingAssessedTax" starts at), so
    pooling every tag's points together is safe there. It is NOT safe for
    an issuer that files multiple tags concurrently, every period, for
    genuinely different scopes -- confirmed live for BG (Bunge): "Revenues"
    (~$53B/yr, includes gross commodity-trading volume) and
    "RevenueFromContractWithCustomerExcludingAssessedTax" (~$16B/yr, the
    narrower ASC606 figure) are both filed every single 10-K, not
    sequentially. Pooling both corrupts annual dedup (picks whichever tag
    filed most recently for a given end, arbitrarily) and, worse, the
    quarterly/TTM machinery, which can end up summing quarters drawn from
    different tags within the same TTM window. Rather than guess which
    tag is the "real" one, a disagreement here drops the metric entirely
    for this ticker (falls back to yfinance-only), the same
    exclude-the-unclean-leg treatment used elsewhere in this module."""
    by_end = {}
    for points in tag_points_list:
        seen = {}
        for p in points:
            if p.get("form") == "10-K" and p.get("val") is not None and p.get("end"):
                seen.setdefault(p["end"], p["val"])
        for end, val in seen.items():
            by_end.setdefault(end, []).append(val)
    for vals in by_end.values():
        if len(vals) < 2:
            continue
        lo, hi = min(vals), max(vals)
        if lo != 0 and abs(hi - lo) / abs(lo) > tol:
            return True
    return False


def _annual_facts(concept_data, instant):
    """[{end, val, fy}, ...] oldest to newest, one entry per fiscal
    year-end, from a single XBRL concept's unit array (USD, or USD/shares
    for EPS and shares for share counts -- see XBRL_CONCEPT_UNITS and
    fetch_xbrl_facts_for_ticker). Restricted to form=="10-K" (the annual
    report's own reported figures, not a 10-Q's quarterly one) -- duration
    concepts (instant=False) are further restricted to entries whose
    start..end span 300-400 days, since even a 10-K's own USD array carries
    shorter comparative-quarter durations (e.g. just Q4) alongside the real
    full-year figure. Deduplicated by end date, keeping whichever entry was
    filed most recently for a given fiscal year-end (a prior year restated
    in a later 10-K) rather than the first one encountered."""
    by_end = {}
    for point in concept_data:
        if point.get("form") != "10-K" or point.get("val") is None:
            continue
        end = point.get("end")
        if end is None:
            continue
        if not instant:
            start = point.get("start")
            if not start:
                continue
            span_days = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days
            if not (300 < span_days < 400):
                continue
        existing = by_end.get(end)
        if existing is None or point.get("filed", "") >= existing.get("filed", ""):
            by_end[end] = point
    return sorted(
        [{"end": end, "val": p["val"], "fy": p.get("fy")} for end, p in by_end.items()],
        key=lambda x: x["end"],
    )


def _quarterly_instant_facts(concept_data, keep_last=8):
    """[{end, val}, ...] oldest->newest for an INSTANT concept (totalAssets/
    stockholdersEquity -- see XBRL_INSTANT_CONCEPTS), from both 10-Q and
    10-K points (unlike _annual_facts, which restricts to 10-K only) --
    a balance sheet is reported every quarter, not just annually, so this
    is what lets roe/roa/priceToBook's SEC leg track a quarter behind
    instead of up to a year behind. Dedup by end date, most-recently-filed
    wins (a prior quarter restated in a later filing)."""
    by_end = {}
    for point in concept_data:
        val, end = point.get("val"), point.get("end")
        if val is None or not end:
            continue
        existing = by_end.get(end)
        if existing is None or point.get("filed", "") >= existing.get("filed", ""):
            by_end[end] = point
    return sorted(
        [{"end": end, "val": p["val"]} for end, p in by_end.items()],
        key=lambda x: x["end"],
    )[-keep_last:]


def _quarterly_average_facts(concept_data, keep_last=20):
    """[{end, val}, ...] oldest->newest of DISCRETE 3-month points for a
    concept that is a WEIGHTED AVERAGE over its period, not a summable
    flow (dilutedShares) -- a share count can't be derived for Q4 the way
    _quarterly_facts derives revenue/income's Q4 (fiscal-year total minus
    the 3 preceding quarters), since quarterly share counts don't sum to
    an annual one. Only genuine discrete-quarter (80-100 day span) points
    are returned; Q4 is left for the caller's annual fallback. Dedup by
    end date, most-recently-filed wins."""
    by_end = {}
    for point in concept_data:
        val, end, start = point.get("val"), point.get("end"), point.get("start")
        if val is None or not end or not start:
            continue
        span_days = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days
        if not (80 < span_days < 100):
            continue
        existing = by_end.get(end)
        if existing is None or point.get("filed", "") >= existing.get("filed", ""):
            by_end[end] = point
    return sorted(
        [{"end": end, "val": p["val"]} for end, p in by_end.items()],
        key=lambda x: x["end"],
    )[-keep_last:]


def _quarterly_facts_cumulative(concept_data, annual, keep_last=20):
    """[{end, val}, ...] oldest->newest of DISCRETE 3-month figures, for a
    concept whose 10-Qs are very often filed YEAR-TO-DATE CUMULATIVE
    (`start` fixed at the fiscal year's own start, `end` moving forward
    each quarter: Q1 ~91 days, Q2 ~182 days, Q3 ~273 days) rather than as
    a genuine discrete quarter the way income-statement lines almost
    always are -- confirmed live on AAPL/JPM/XOM/T/KO's own
    operatingCashFlow/capex (MSFT is the one exception seen so far,
    filing BOTH a genuine discrete point and a YTD one for the same
    quarter). _quarterly_facts' plain 80-100-day span filter finds
    almost nothing for a YTD-only filer, and blindly trusting a stray
    non-quarter-length match there was exactly what corrupted AAPL's own
    operatingCashFlowTTM/JPM's own (confirmed live: AAPL read $179.7B
    against a clean annual range of $110-145B, JPM read -$907B against
    an already-volatile-for-a-bank annual range of -$148B to +$123B).

    Genuine discrete (80-100 day) points are taken directly. YTD points
    (100-320 day span) are grouped by their shared `start` -- i.e. the
    same fiscal year -- sorted by `end`, and each is DIFFERENCED against
    the PRECEDING point in that same group to recover the discrete
    quarter. The chain is SEEDED with the fiscal year's own genuine
    discrete Q1 point when one exists (it always should -- Q1 is
    trivially both cumulative AND discrete, since it runs from the
    fiscal year's own start), NOT by treating the first YTD point itself
    as already a single quarter -- confirmed live this distinction
    matters: AAPL never files a genuine discrete Q2/Q3, only Q1 (91
    days) plus H1 (181) and 9-month (272) cumulative totals, so the
    first YTD point actually on file for a fiscal year is H1 (2
    quarters' worth), not Q1 alone; treating H1 as "the first quarter"
    double-counted Q1's value into Q2's slot (the earlier, WRONG version
    of this function did exactly that). When no discrete Q1 point exists
    for a fiscal year either (XOM: confirmed live, it files NO discrete
    quarter at all for this concept, only H1/9-month), the first YTD
    point is left UNSPLIT (not derived at all, since there's no way to
    know how much of it is Q1 vs Q2) -- but the chain still continues
    from it, so Q3 = 9-month minus H1 remains exact regardless, since a
    difference between two known cumulative totals is always correct no
    matter what happened before the earlier one. A derived point only
    fills an `end` date no genuine discrete point already covers. Q4 is
    still left for the caller's annual fallback (no 10-Q, cumulative or
    discrete, ever covers it) -- same subtraction-from-annual trick
    _quarterly_facts uses, valid here too since operatingCashFlow/capex
    are additive flows. Dedup by end date within each category, most-
    recently-filed wins, before the two are merged."""
    discrete = {}
    cumulative_raw = {}
    for point in concept_data:
        val, end, start = point.get("val"), point.get("end"), point.get("start")
        if val is None or not end or not start:
            continue
        span_days = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days
        # 10-Q only -- same TSCO-style tagging quirk _quarterly_facts guards
        # against: a 10-K point spanning 80-100 days that lands on the
        # fiscal year-end is never a genuine discrete Q4 (10-Ks don't file
        # one), so it must not pre-empt the fy_end slot below.
        if 80 < span_days < 100 and point.get("form") == "10-Q":
            existing = discrete.get(end)
            if existing is None or point.get("filed", "") >= existing.get("filed", ""):
                discrete[end] = point
        elif 100 <= span_days < 320:
            key = (start, end)
            existing = cumulative_raw.get(key)
            if existing is None or point.get("filed", "") >= existing.get("filed", ""):
                cumulative_raw[key] = point

    by_start = {}
    for (start, end), point in cumulative_raw.items():
        by_start.setdefault(start, []).append((end, point["val"]))

    discrete_q1_by_start = {}
    for end, point in discrete.items():
        start = point["start"]
        existing = discrete_q1_by_start.get(start)
        if existing is None or end < existing[0]:
            discrete_q1_by_start[start] = (end, point["val"])

    derived = {}
    for start, points in by_start.items():
        points.sort(key=lambda ev: ev[0])
        seed = discrete_q1_by_start.get(start)
        prev_val = seed[1] if seed else None
        for end, val in points:
            if prev_val is not None:
                derived.setdefault(end, val - prev_val)
            prev_val = val

    quarters = {end: p["val"] for end, p in discrete.items()}
    for end, val in derived.items():
        quarters.setdefault(end, val)

    for a in annual:
        fy_end = a["end"]
        if fy_end in quarters:
            continue
        fe = datetime.fromisoformat(fy_end)
        preceding = sorted(
            e for e in quarters if 0 < (fe - datetime.fromisoformat(e)).days < 320
        )
        if len(preceding) >= 3:
            quarters[fy_end] = a["val"] - sum(quarters[e] for e in preceding[-3:])

    ordered = sorted(({"end": e, "val": v} for e, v in quarters.items()), key=lambda x: x["end"])
    return ordered[-keep_last:]


def _quarterly_facts(concept_data, annual, keep_last=20):
    """[{end, val}, ...] oldest->newest of DISCRETE 3-month revenue, from a
    concept's pooled duration points. 10-Q filings carry the 3-month figure
    for Q1-Q3 directly (start..end span 80-100 days); Q4 is never in a
    10-Q, so it's derived as the fiscal-year total (from `annual`, the
    _annual_facts output) minus the three discrete quarters that end within
    it -- ONLY valid for a summable flow concept (revenue/netIncome/
    operatingIncome); see _quarterly_average_facts for a weighted-average
    concept like dilutedShares, where that subtraction is meaningless, and
    _quarterly_facts_cumulative for operatingCashFlow/capex, whose 10-Qs
    are very often filed year-to-date cumulative instead of as a genuine
    discrete quarter the way revenue/netIncome/operatingIncome are.
    Dedup by end date, most-recently-filed wins. Used to rebuild a
    trailing-quarter revenue-growth blend (see main._blend_quarterly), and
    (for netIncome/operatingIncome/revenue) to build a TTM series via
    _ttm_facts below."""
    by_end = {}
    for point in concept_data:
        val, end, start = point.get("val"), point.get("end"), point.get("start")
        if val is None or not end or not start:
            continue
        # 10-Q only: Q4 is never filed as its own discrete figure (confirmed
        # live on TSCO, whose 10-K XBRL carries a spurious point spanning
        # 80-100 days that ends exactly on the fiscal year-end and whose
        # value is actually the FULL YEAR total, not Q4 alone -- a filer-side
        # tagging quirk, not a real discrete quarter). Without this guard
        # that point passes the span filter, pre-empts the fy_end slot below,
        # and doubles the derived TTM. A 10-Q can't carry the annual total by
        # construction, so restricting to form=="10-Q" closes this off
        # without touching genuine Q1-Q3 discrete points.
        if point.get("form") != "10-Q":
            continue
        span_days = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days
        if not (80 < span_days < 100):
            continue
        existing = by_end.get(end)
        if existing is None or point.get("filed", "") >= existing[1]:
            by_end[end] = (val, point.get("filed", ""))
    quarters = {end: v for end, (v, _) in by_end.items()}
    for a in annual:
        fy_end = a["end"]
        if fy_end in quarters:
            continue
        fe = datetime.fromisoformat(fy_end)
        preceding = sorted(
            e for e in quarters if 0 < (fe - datetime.fromisoformat(e)).days < 320
        )
        if len(preceding) >= 3:
            quarters[fy_end] = a["val"] - sum(quarters[e] for e in preceding[-3:])
    ordered = sorted(({"end": e, "val": v} for e, v in quarters.items()), key=lambda x: x["end"])
    return ordered[-keep_last:]


def _fill_quarterly_gaps(quarterly, quarter_days=91, max_gap_days=120):
    """[{end, val}, ...] oldest->newest, like `quarterly` but with any
    missing quarter -- a gap over `max_gap_days` between two consecutive
    known quarter-ends (a skipped 10-Q, a late or non-standard filer;
    confirmed live on CLX/ED/WLFC/FERG and 234 tickers total) -- filled
    in with one synthetic quarter-end point per missing quarter, evenly
    spaced across the gap, each VALUED AS THE AVERAGE OF THE TWO REAL
    QUARTERS BOUNDING THE GAP (explicit instruction), not a linear
    interpolation toward either side. Exists only so _ttm_facts' rolling
    4-quarter window sums 4 quarters genuinely ~12 months apart instead
    of silently spanning 15-18+ months across a real hole in the data --
    the synthetic point is a flat stand-in, never real reported data."""
    if len(quarterly) < 2:
        return list(quarterly)
    filled = [quarterly[0]]
    for prev, cur in zip(quarterly, quarterly[1:]):
        gap_days = (datetime.fromisoformat(cur["end"]) - datetime.fromisoformat(prev["end"])).days
        missing = round(gap_days / quarter_days) - 1
        if gap_days > max_gap_days and missing >= 1:
            avg = (prev["val"] + cur["val"]) / 2.0
            prev_end = datetime.fromisoformat(prev["end"])
            for i in range(1, missing + 1):
                synth_end = prev_end + timedelta(days=round(gap_days * i / (missing + 1)))
                filled.append({"end": synth_end.date().isoformat(), "val": avg})
        filled.append(cur)
    return filled


def _ttm_facts(quarterly, keep_last=8):
    """[{end, val}, ...] trailing-twelve-month sums from a discrete-quarter
    series (_quarterly_facts output, gap-filled by _fill_quarterly_gaps) --
    one point per quarter-end where the 3 preceding quarters are also
    present. This is what makes netIncome/operatingIncome/revenue's SEC
    leg comparable to yfinance's own TTM returnOnEquity/returnOnAssets/
    profitMargins/operatingMargins/trailingPS (which recompute every
    quarter, not once a year off the last 10-K)."""
    result = [
        {"end": quarterly[i]["end"], "val": sum(q["val"] for q in quarterly[i - 3 : i + 1])}
        for i in range(3, len(quarterly))
    ]
    return result[-keep_last:]


# Duration concepts that are SUMMED over 4 quarters to build a TTM figure
# (dilutedShares is a duration concept too, but a share COUNT isn't
# additive across quarters -- its own latest discrete quarter already IS
# the current count, see fetch_xbrl_facts_for_ticker).
# operatingCashFlow/capex route through _quarterly_facts_cumulative, not
# _quarterly_facts, before their TTM is built -- see that function's own
# docstring for why: a cash-flow statement's own 10-Q figures are very
# often filed YEAR-TO-DATE CUMULATIVE rather than as a discrete quarter,
# and trusting _quarterly_facts' plain 80-100-day span filter there is
# what corrupted AAPL's/JPM's own operatingCashFlowTTM the first time
# (confirmed live: AAPL read $179.7B against a clean annual range of
# $110-145B, JPM read -$907B against an already-volatile-for-a-bank
# annual range of -$148B to +$123B).
XBRL_TTM_CONCEPTS = {"revenue", "netIncome", "operatingIncome", "operatingCashFlow", "capex"}
# Concepts routed through _quarterly_facts_cumulative instead of the
# plain _quarterly_facts.
XBRL_YTD_CUMULATIVE_CONCEPTS = {"operatingCashFlow", "capex"}


def fetch_xbrl_facts_for_ticker(cik):
    """{metric: [{end, val, fy}, ...]} for every XBRL_CONCEPTS metric this
    issuer has annual (10-K) data for. Every fallback tag in a metric's
    chain gets pooled together (not just the first with any data) before
    _annual_facts filters/dedupes -- verified against a real case this
    would otherwise get wrong: AAPL's own "Revenues" tag has real data,
    just only through fiscal 2018 (it stopped being used at the ASC 606
    migration -- see XBRL_CONCEPTS' comment), so stopping at the first
    non-empty tag would silently truncate revenue at 2018 and never look
    at the newer tag carrying 2019 onward. A metric is omitted entirely
    if none of its tags have any data at all (e.g. a REIT with no
    EarningsPerShareDiluted tag).

    Also derives, per metric, whatever lets derive.reconcile_sec_fundamentals
    track closer than once-a-year to yfinance's own TTM-based roe/roa/
    priceToBook/profitMargins/operatingMargins/trailingPS: instant concepts
    (totalAssets/stockholdersEquity) get a "<metric>Quarterly" series off
    10-Q points too (_quarterly_instant_facts), XBRL_TTM_CONCEPTS get a
    "<metric>TTM" rolling-4-quarter-sum series (_ttm_facts), and
    dilutedShares gets "dilutedSharesQuarterly" (its own latest discrete
    quarter, not summed -- a share count isn't additive)."""
    resp = _sec_get(XBRL_FACTS_URL.format(cik=cik))
    if resp is None:
        return {}
    usgaap = resp.json().get("facts", {}).get("us-gaap", {})

    result = {}
    for metric, tags in XBRL_CONCEPTS.items():
        instant = metric in XBRL_INSTANT_CONCEPTS
        unit = XBRL_CONCEPT_UNITS.get(metric, "USD")
        tag_points_list = []
        for tag in tags:
            points = usgaap.get(tag, {}).get("units", {}).get(unit)
            if points:
                tag_points_list.append(points)
        combined = (
            []
            if len(tag_points_list) > 1 and _tags_disagree(tag_points_list)
            else [p for points in tag_points_list for p in points]
        )
        annual = _annual_facts(combined, instant)
        if annual:
            result[metric] = annual
        if instant:
            quarterly_instant = _quarterly_instant_facts(combined)
            if quarterly_instant:
                result[metric + "Quarterly"] = quarterly_instant
            continue
        if metric == "dilutedShares":
            quarterly_avg = _quarterly_average_facts(combined)
            if quarterly_avg:
                result["dilutedSharesQuarterly"] = quarterly_avg
            continue
        quarterly = (
            _quarterly_facts_cumulative(combined, annual)
            if metric in XBRL_YTD_CUMULATIVE_CONCEPTS
            else _quarterly_facts(combined, annual)
        )
        if not quarterly:
            continue
        if metric == "revenue":
            result["revenueQuarterly"] = quarterly
        if metric in XBRL_TTM_CONCEPTS:
            ttm = _ttm_facts(_fill_quarterly_gaps(quarterly))
            if ttm:
                result[metric + "TTM"] = ttm
    return result


def fetch_xbrl_facts(tickers, max_workers=MAX_WORKERS):
    """Fetches annual XBRL fundamentals (see fetch_xbrl_facts_for_ticker)
    for tickers and merges the result into company_facts.json. Tickers
    with no CIK match are silently skipped. Returns the {ticker: {...}}
    dict fetched this call (not the full merged file)."""
    cik_map = _load_cik_map()
    total = len(tickers)
    # Each ticker is exactly 1 request (the whole company facts payload,
    # then curated down to XBRL_CONCEPTS locally) -- unlike Form 4's
    # variable per-filing request count, so this is the more predictable
    # of the two to estimate runtime for. flush=True for the same
    # log-redirected-to-a-file reason fetch_form4's progress printing is.
    print(
        f"Fetching XBRL company facts for {total} tickers from SEC EDGAR "
        f"(~9 req/sec rate limit -- this can take a while)...",
        flush=True,
    )

    def fetch_one(ticker):
        cik = cik_map.get(ticker.upper())
        if cik is None:
            return ticker, None
        return ticker, fetch_xbrl_facts_for_ticker(cik)

    results = {}
    no_cik = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(fetch_one, t): t for t in tickers}
        for fut in as_completed(futures):
            ticker, facts = fut.result()
            done += 1
            if facts is None:
                no_cik += 1
                print(f"[{done}/{total}] {ticker}: no CIK match, skipped", flush=True)
                continue
            results[ticker] = facts
            print(f"[{done}/{total}] {ticker}: {len(facts)} metric(s)", flush=True)

    try:
        with open(XBRL_FACTS_FILE) as f:
            existing = json.load(f)
    except FileNotFoundError:
        existing = {}
    existing.update(results)

    with open(XBRL_FACTS_FILE, "w") as f:
        json.dump(existing, f, indent=2)
    print(f"Wrote {XBRL_FACTS_FILE} ({len(results)}/{len(tickers)} tickers fetched, {no_cik} had no CIK match)")

    return results


# ---------------------------------------------------------------------- #
#  13F institutional holdings                                             #
# ---------------------------------------------------------------------- #
_GENERIC_SUFFIX_RE = re.compile(
    r"\b(INCORPORATED|CORPORATION|COMPANY|LIMITED|HOLDINGS?|GROUP|INC|CORP|CO|LTD|LLC|PLC|SA|NV|AG)\b\.?"
)
_PUNCT_RE = re.compile(r"[.,&'\-]")


def _normalize_issuer_name(name):
    """Upper-cases, strips punctuation and generic corporate suffixes
    (Inc/Corp/Ltd/Holdings/...) so "Apple Inc." and "APPLE INC" (or
    "Apple, Inc.") compare equal -- the only available free join key
    between our own ticker universe and SEC's bulk 13F dataset, which has
    no ticker symbol at all (holdings are reported by CUSIP + issuer
    name, and there's no free ticker->CUSIP crosswalk). Verified against
    10 real large-caps (AAPL/MSFT/NVDA/... ) before relying on it.
    Best-effort, not exact: doesn't disambiguate multiple share classes of
    the same issuer (e.g. GOOGL/GOOG both normalize to "ALPHABET", so
    holdings of either would attribute to whichever ticker this run asked
    for), and a sufficiently generic name could in principle collide with
    an unrelated company."""
    name = _PUNCT_RE.sub("", name.upper())
    name = _GENERIC_SUFFIX_RE.sub("", name)
    return re.sub(r"\s+", " ", name).strip()


def _13f_bulk_urls(n=2):
    """The n most recent quarterly bulk 13F dataset .zip URLs, newest
    first, scraped off THIRTEENF_DATASETS_PAGE (its own listing is
    newest-first -- there's no versioned/stable API for "give me the
    latest N quarters", just this page). Returns fewer than n (possibly
    empty) if the page's shape doesn't match what's expected (e.g. SEC
    redesigns the page) or it simply doesn't have n entries, rather than
    silently substituting some other quarter."""
    resp = _sec_get(THIRTEENF_DATASETS_PAGE)
    if resp is None:
        return []
    matches = re.findall(r'href="(/files/structureddata/data/form-13f-data-sets/[^"]+\.zip)"', resp.text)
    return ["https://www.sec.gov" + m for m in matches[:n]]


def _aggregate_13f_bulk(url, wanted, collect_holders=False):
    """Downloads one quarterly bulk 13F dataset (every institutional
    manager's holdings) and aggregates it down to just the issuers in
    `wanted` ({normalized issuer name: ticker}, see
    _normalize_issuer_name), matched by name since the bulk data has no
    ticker/CIK-of-issuer field. Returns {ticker: {totalValueUsd,
    totalShares, putShares, callShares, holderCount}}, where holderCount
    counts distinct original 13F-HR filings (SUBMISSIONTYPE=="13F-HR",
    excluding "13F-HR/A" amendments so an amended filing doesn't get
    double-counted as a second holder) that reported an actual common-
    stock (non-option) position in that issuer -- an accession whose ONLY
    row for this issuer is a Put/Call doesn't count as a holder. VALUE is
    already whole USD, not thousands, per SEC's 2023 13F reporting-format
    update -- verified against a real Berkshire Hathaway holding: value /
    share count landed right on Ally Financial's actual per-share price,
    not 1000x off.

    Options rows (INFOTABLE.tsv's PUTCALL column is "Put" or "Call" rather
    than blank) are kept OUT of totalValueUsd/totalShares -- summing them
    in would conflate actual ownership with option exposure (a Put's
    SSHPRNAMT is shares the writer/holder has exposure to, not shares
    owned; a Call's is notional shares underlying the contract, not owned
    either) -- and instead aggregated separately into putShares/callShares.
    See this module's own docstring for why there's no way to tell a
    bought option from a written one in this data.

    If collect_holders, ALSO returns a second dict, {ticker: [{name,
    valueUsd, shares, putShares, callShares}, ...]}, sorted by valueUsd
    descending and capped to MAX_HOLDERS_PER_TICKER -- the actual
    institution names, resolved from this same zip's COVERPAGE.tsv
    (ACCESSION_NUMBER -> FILINGMANAGER_NAME; see SEC's
    form_13f_readme.pdf ยง5.2) rather than the CUSIP/accession numbers
    INFOTABLE.tsv alone carries. Only worth reading COVERPAGE.tsv (a
    second full pass' worth of parsing) when the caller actually wants
    names -- fetch_13f_holdings only asks for this on the current quarter,
    not the prior one it only uses for a QoQ delta. A filer with options
    but no common-stock row in this issuer still gets a row here
    (valueUsd/shares 0, putShares/callShares carrying the position),
    since the cap/sort is by valueUsd -- an options-only filer can be
    pushed out of the top N even with large option exposure.

    The downloaded zip is saved to SEC_DIR directly, i.e. data/sec/ (named
    after the URL's own filename, e.g. "01mar2026-31may2026_form13f.zip")
    -- not THIRTEENF_DIR/data/sec/13f/, and not a temp file discarded
    immediately after either -- explicit instruction to keep the raw SEC
    data on disk under data/sec itself. Reused as-is (no re-download) if a
    prior run already fetched that exact quarter's file. SUBMISSION.tsv/
    INFOTABLE.tsv/COVERPAGE.tsv themselves are never extracted to their
    own loose files -- they're read directly out of the saved zip's
    entries via zipfile.ZipFile.open, one row at a time (INFOTABLE alone
    is ~3.5M rows; the zip is the only thing that touches disk).

    A single ~90MB download covering every filer at once, unlike Form 4/
    XBRL's one-request-per-ticker pattern."""
    local_zip_path = os.path.join(SEC_DIR, os.path.basename(url))
    if os.path.exists(local_zip_path):
        print(f"Using already-downloaded {local_zip_path}", flush=True)
    else:
        print(f"Downloading quarterly 13F bulk dataset from {url} (~90MB, this can take a while)...", flush=True)
        resp = _sec_get(url, timeout=180)
        if resp is None:
            print(f"Failed to download {url} after 3 attempts.")
            return ({}, {}) if collect_holders else {}
        with open(local_zip_path, "wb") as f:
            f.write(resp.content)

    results = {}
    holder_accessions = {}
    holder_rows = {}  # ticker -> {accession_number: {valueUsd, shares, putShares, callShares}}, collect_holders only
    with zipfile.ZipFile(local_zip_path) as zf:
        with zf.open("SUBMISSION.tsv") as f:
            reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"), delimiter="\t")
            original_accessions = {row["ACCESSION_NUMBER"] for row in reader if row["SUBMISSIONTYPE"] == "13F-HR"}
        print(f"{len(original_accessions)} original (non-amendment) 13F-HR filings this quarter", flush=True)

        with zf.open("INFOTABLE.tsv") as f:
            reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"), delimiter="\t")
            for row in reader:
                if row["ACCESSION_NUMBER"] not in original_accessions:
                    continue
                ticker = wanted.get(_normalize_issuer_name(row["NAMEOFISSUER"]))
                if ticker is None:
                    continue
                value = int(row["VALUE"] or 0)
                shares = int(row["SSHPRNAMT"] or 0)
                put_call = row["PUTCALL"]  # "" (common stock), "Put", or "Call"
                agg = results.setdefault(
                    ticker, {"totalValueUsd": 0, "totalShares": 0, "putShares": 0, "callShares": 0}
                )
                if put_call == "Put":
                    agg["putShares"] += shares
                elif put_call == "Call":
                    agg["callShares"] += shares
                else:
                    agg["totalValueUsd"] += value
                    agg["totalShares"] += shares
                    holder_accessions.setdefault(ticker, set()).add(row["ACCESSION_NUMBER"])
                if collect_holders:
                    # A single filer can carry more than one INFOTABLE row
                    # for the same issuer (split lots, share classes that
                    # normalize to the same ticker -- see
                    # _normalize_issuer_name, or separate common-stock and
                    # Put/Call rows), so this accumulates rather than
                    # assumes one row per (ticker, accession).
                    entry = holder_rows.setdefault(ticker, {}).setdefault(
                        row["ACCESSION_NUMBER"], {"valueUsd": 0, "shares": 0, "putShares": 0, "callShares": 0}
                    )
                    if put_call == "Put":
                        entry["putShares"] += shares
                    elif put_call == "Call":
                        entry["callShares"] += shares
                    else:
                        entry["valueUsd"] += value
                        entry["shares"] += shares

        filer_name_by_accession = {}
        if collect_holders:
            with zf.open("COVERPAGE.tsv") as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"), delimiter="\t")
                filer_name_by_accession = {
                    row["ACCESSION_NUMBER"]: row["FILINGMANAGER_NAME"]
                    for row in reader
                    if row["ACCESSION_NUMBER"] in original_accessions
                }

    # holder_accessions only ever gets accessions from the common-stock
    # (blank PUTCALL) branch above, so a ticker matched ONLY via Put/Call
    # rows has no entry there -- .get(..., ()) covers that as 0 holders,
    # rather than a KeyError.
    for ticker, agg in results.items():
        agg["holderCount"] = len(holder_accessions.get(ticker, ()))

    if not collect_holders:
        return results

    holders = {}
    for ticker, per_accession in holder_rows.items():
        rows = [
            {
                "name": filer_name_by_accession.get(accession, "Unknown filer"),
                "valueUsd": v["valueUsd"],
                "shares": v["shares"],
                "putShares": v["putShares"],
                "callShares": v["callShares"],
            }
            for accession, v in per_accession.items()
        ]
        rows.sort(key=lambda r: -r["valueUsd"])
        holders[ticker] = rows[:MAX_HOLDERS_PER_TICKER]

    return results, holders


def fetch_13f_holdings(ticker_names):
    """Aggregates SEC's latest TWO quarterly bulk 13F datasets (see
    _aggregate_13f_bulk) down to just the tickers in ticker_names
    ({ticker: company name}). For each ticker matched in the latest
    quarter: {totalValueUsd, totalShares, putShares, callShares,
    holderCount} (that quarter's snapshot, see _aggregate_13f_bulk) plus
    pctShareChangeQoQ -- the
    percent change in totalShares vs. the prior quarter, i.e. whether
    institutions net-bought or net-sold, None if the ticker wasn't
    matched in the prior quarter's dataset (e.g. no institutional holders
    that quarter, or a name-matching miss -- see _normalize_issuer_name)
    or its prior totalShares was 0. Also writes THIRTEENF_HOLDERS_FILE,
    the named top-MAX_HOLDERS_PER_TICKER institutions per ticker for the
    CURRENT quarter only (the prior quarter is only ever used for the QoQ
    delta above, never surfaced by name).

    Two ~90MB downloads (current + prior quarter), each a single bulk
    file covering every filer at once -- unlike Form 4/XBRL's
    one-request-per-ticker pattern. Each is cached to disk under
    THIRTEENF_DIR by _aggregate_13f_bulk, so a rerun for the same quarter
    (e.g. after this ticker universe changes) doesn't re-download either
    file."""
    urls = _13f_bulk_urls(2)
    if not urls:
        print("Could not find any 13F bulk dataset URLs -- SEC may have redesigned the listing page.")
        return {}

    wanted = {_normalize_issuer_name(name): ticker for ticker, name in ticker_names.items()}

    current, holders = _aggregate_13f_bulk(urls[0], wanted, collect_holders=True)
    prior = _aggregate_13f_bulk(urls[1], wanted) if len(urls) > 1 else {}
    if not prior:
        print("No prior-quarter 13F dataset available -- pctShareChangeQoQ will be None for every ticker.")

    for ticker, agg in current.items():
        prior_shares = prior.get(ticker, {}).get("totalShares")
        if prior_shares:
            agg["pctShareChangeQoQ"] = (agg["totalShares"] - prior_shares) / abs(prior_shares)
        else:
            agg["pctShareChangeQoQ"] = None

    with open(THIRTEENF_FILE, "w") as f:
        json.dump(current, f, indent=2)
    print(f"Wrote {THIRTEENF_FILE} ({len(current)}/{len(ticker_names)} tickers matched)")

    with open(THIRTEENF_HOLDERS_FILE, "w") as f:
        json.dump(holders, f, indent=2)
    print(f"Wrote {THIRTEENF_HOLDERS_FILE} ({len(holders)} ticker(s), up to {MAX_HOLDERS_PER_TICKER} named holders each)")

    return current


# --------------------------------------------------------------------------- #
#  Management guidance -- extracted from 8-K earnings-release exhibits        #
# --------------------------------------------------------------------------- #
# Eulerpool has no dedicated guidance endpoint at all (confirmed against
# their own full API reference -- analyst estimates/price-targets only),
# and its earnings-call transcripts are truncated to just the operator's
# opening remarks for most small/mid-cap names (confirmed live: 72% of a
# 188-ticker Strong Buy/Strong Sell sample). SEC 8-Ks are the alternative:
# free, complete (no tier/coverage gap -- every US-listed company files
# them), and a quarterly earnings 8-K's press-release exhibit routinely
# states guidance explicitly and numerically -- confirmed live, CPAY's
# Q2 2026 exhibit: "We are raising our full-year outlook... Total
# revenues between $5.290 billion and $5.330 billion... Net income per
# diluted share between $19.50 and $19.90" -- much more structured than
# a transcript's conversational Q&A. Not universal, though: some issuers
# (AAPL confirmed live) give no formal numeric guidance in the release at
# all, so a ticker with no guidance keyword hit is a real "doesn't guide"
# signal, not a fetch failure.
GUIDANCE_DIR = os.path.join(SEC_DIR, "guidance")
os.makedirs(GUIDANCE_DIR, exist_ok=True)
GUIDANCE_FILE = os.path.join(GUIDANCE_DIR, "earnings_releases.json")
GUIDANCE_LOOKBACK_DAYS = 400  # a bit over a year -- last 4 quarterly releases
# Cheap keyword-window extract, not real NLP -- a snippet around each hit
# is kept for a human (or a later, smarter pass) to read, not a
# structured number pulled out here. "outlook" alone would also catch a
# filing's generic "forward-looking statements" boilerplate paragraph
# (every release has one) -- confirmed live, that boilerplate doesn't
# also contain "guidance", so requiring both is deliberately NOT what's
# done below (they're scored/kept as separate hits): the boilerplate
# noise is filtered downstream by whatever consumes these snippets, not
# here, so a name that DOES formally guide isn't accidentally suppressed
# by a stricter combined filter.
GUIDANCE_KEYWORDS = ("guidance", "outlook")
GUIDANCE_SNIPPET_CONTEXT_CHARS = 400


def _list_8k_earnings_filings(cik, since_date):
    """[{accessionNumber, filingDate}, ...] for 8-K filings carrying a
    2.02 item ("Results of Operations and Financial Condition" -- the
    quarterly-earnings-release 8-K specifically) on or after since_date.
    Every OTHER 8-K reason (board changes, M&A, restatements, etc. --
    dozens of possible item numbers) is deliberately excluded; only 2.02
    filings reliably carry an earnings press release exhibit at all."""
    resp = _sec_get(SUBMISSIONS_URL.format(cik=cik))
    if resp is None:
        return []
    recent = resp.json().get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    items = recent.get("items", [])
    return [
        {"accessionNumber": recent["accessionNumber"][i], "filingDate": recent["filingDate"][i]}
        for i, form in enumerate(forms)
        if form == "8-K" and "2.02" in (items[i] or "") and recent["filingDate"][i] >= since_date
    ]


def _find_earnings_exhibits(cik_no_padding, accession_number):
    """Every EX-99.x document's filename within one 8-K filing (usually
    just Exhibit 99.1, the press release -- but some issuers file a
    SEPARATE EX-99.2, e.g. NVDA's own "CFO commentary" doc, which also
    routinely carries guidance and is worth reading too). [] if the
    filing has no EX-99 exhibit at all.

    Reads the accession's own human -index.html and pulls the filename
    out of any table row SEC itself labeled "EX-99*" -- NOT a filename
    pattern guess. A filename-based heuristic (checking for "ex99"/
    "exhibit99" in the name) was tried first and is NOT reliable enough:
    confirmed live, NVDA's own two exhibits are named q2fy27pr.htm and
    q2fy27cfocommentary.htm -- no "99" anywhere in either name, since
    NVDA (and evidently others) name files descriptively rather than by
    exhibit number. Reading SEC's own assigned EX-99.x label instead of
    guessing from the filename is universal by construction: it's what
    the filer itself declared the document as, not a naming convention
    that happens to hold most of the time. The submissions feed's own
    primaryDocument points at the 8-K BODY itself, not its exhibits, so
    finding these still needs this one extra request per filing."""
    accession_no_dashes = accession_number.replace("-", "")
    url = f"https://www.sec.gov/Archives/edgar/data/{cik_no_padding}/{accession_no_dashes}/{accession_number}-index.html"
    resp = _sec_get(url)
    if resp is None:
        return []
    exhibits = []
    for row in re.findall(r"<tr.*?</tr>", resp.text, re.S):
        if not re.search(r"EX-99", row):
            continue
        href = re.search(r'href="([^"]+)"', row)
        if href:
            exhibits.append(href.group(1).rsplit("/", 1)[-1])
    return exhibits


def _extract_guidance_snippets(html, context_chars=GUIDANCE_SNIPPET_CONTEXT_CHARS):
    """A text window around every GUIDANCE_KEYWORDS hit in one earnings
    release, HTML stripped -- a cheap keyword extract for a human (or a
    later pass) to read, not a structured number parse. Returns [] when
    neither keyword appears anywhere -- itself a real signal (this
    issuer didn't formally guide in this release), not a failure."""
    text = re.sub(r"<[^>]+>", " ", html)
    text = text.replace("&ldquo;", '"').replace("&rdquo;", '"')
    text = text.replace("&lsquo;", "'").replace("&rsquo;", "'")
    text = text.replace("&mdash;", "--").replace("&ndash;", "-")
    text = re.sub(r"&(nbsp|amp|#\d+);", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    lower = text.lower()
    snippets = []
    for kw in GUIDANCE_KEYWORDS:
        start = 0
        while True:
            idx = lower.find(kw, start)
            if idx == -1:
                break
            half = context_chars // 2
            snippets.append(text[max(0, idx - half): idx + half].strip())
            start = idx + len(kw)
    return snippets


def fetch_guidance_for_ticker(cik, since_date):
    """Every 8-K earnings-release filing (see _list_8k_earnings_filings)
    for one issuer CIK, each turned into {accessionNumber, filingDate,
    snippets} -- snippets pooled across EVERY EX-99.x exhibit the filing
    has (see _find_earnings_exhibits), not just the first. A filing with
    no EX-99 exhibit at all, or whose exhibit(s) all fail to fetch, is
    skipped rather than failing the batch."""
    cik_no_padding = str(int(cik))
    filings_out = []
    for filing in _list_8k_earnings_filings(cik, since_date):
        exhibit_names = _find_earnings_exhibits(cik_no_padding, filing["accessionNumber"])
        if not exhibit_names:
            continue
        snippets = []
        for exhibit_name in exhibit_names:
            url = _raw_document_url(cik_no_padding, filing["accessionNumber"], exhibit_name)
            resp = _sec_get(url)
            if resp is None:
                continue
            snippets.extend(_extract_guidance_snippets(resp.text))
        filings_out.append({
            "accessionNumber": filing["accessionNumber"],
            "filingDate": filing["filingDate"],
            "snippets": snippets,
        })
    return filings_out


def fetch_earnings_guidance(tickers, max_workers=MAX_WORKERS, lookback_days=GUIDANCE_LOOKBACK_DAYS, out_file=GUIDANCE_FILE):
    """Fetches 8-K earnings-release guidance snippets for tickers and
    MERGES the result into out_file (same merge-not-overwrite convention
    fetch_form4 uses -- a ticker not in this run keeps whatever's already
    cached). Tickers with no CIK match are silently skipped. Returns the
    {ticker: [...]} dict fetched THIS call, not the full merged file."""
    cik_map = _load_cik_map()
    since_date = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    def fetch_one(ticker):
        cik = cik_map.get(ticker.upper())
        if cik is None:
            return ticker, None
        return ticker, fetch_guidance_for_ticker(cik, since_date)

    total = len(tickers)
    print(
        f"Fetching 8-K earnings-release guidance for {total} tickers from SEC EDGAR "
        f"(~9 req/sec rate limit, {lookback_days}-day lookback -- 2 requests per filing found, "
        f"this can take a while)...",
        flush=True,
    )

    results = {}
    no_cik = 0
    done = 0
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(fetch_one, t): t for t in tickers}
        for fut in as_completed(futures):
            ticker, filings = fut.result()
            done += 1
            if filings is None:
                no_cik += 1
                print(f"[{done}/{total}] {ticker}: no CIK match, skipped", flush=True)
                continue
            results[ticker] = filings
            snippet_count = sum(len(f["snippets"]) for f in filings)
            print(
                f"[{done}/{total}] {ticker}: {len(filings)} filing(s), {snippet_count} guidance snippet(s)",
                flush=True,
            )

    try:
        with open(GUIDANCE_FILE) as f:
            existing = json.load(f)
    except FileNotFoundError:
        existing = {}
    existing.update(results)

    with open(GUIDANCE_FILE, "w") as f:
        json.dump(existing, f, indent=2)
    print(f"Wrote {GUIDANCE_FILE} ({len(results)}/{len(tickers)} tickers fetched, {no_cik} had no CIK match)")

    return results


# --------------------------------------------------------------------------- #
#  Guidance direction -- cheap keyword classifier over the cached snippets    #
# --------------------------------------------------------------------------- #
# Confirmed live against the full Strong Buy/Strong Sell corpus (5,038
# snippets across 164 tickers with real content): every earnings release's
# own "forward-looking statements" legal disclaimer paragraph contains
# "outlook" (one of GUIDANCE_KEYWORDS) and gets pulled in as a snippet
# even though it says nothing about THIS release's actual guidance --
# 13.1% of all snippets are this boilerplate. Filtered out by these
# markers before any directional classification -- confirmed live, the
# boilerplate paragraph reliably contains at least one of these, and a
# real guidance statement essentially never does.
GUIDANCE_BOILERPLATE_MARKERS = (
    "forward-looking statement", "safe harbor", "words of similar meaning",
    "words such as", "within the meaning of",
)
# Deliberately NOT stemmed/lemmatized -- explicit surface forms only, kept
# short and high-precision over exhaustive, since a false directional
# read is worse than a missed one (this feeds a "none" bucket that's
# already a legitimate, common outcome, not an error state).
GUIDANCE_RAISE_KEYWORDS = ("raise", "raising", "raised", "increase", "increasing", "increased")
GUIDANCE_LOWER_KEYWORDS = (
    "lower", "lowering", "lowered", "decrease", "decreasing", "decreased",
    "cut", "reduce", "reducing", "reduced", "withdrew", "withdrawing",
)
# "above"/"below" were tried and DROPPED -- confirmed live, IRT's own
# filing (a name that literally affirmed guidance unchanged) misfired as
# 'lowered' purely from "...per share is included below" -- a table
# cross-reference, not a guidance cut. Both words are too generic/common
# as plain document-navigation language ("the table above," "as shown
# below," near-universal in a financial release with exhibits/tables) to
# reliably signal guidance direction the way "raise"/"cut"/"reduce" do.
GUIDANCE_AFFIRM_KEYWORDS = ("affirm", "reiterate", "maintain", "unchanged", "consistent with")


def _is_boilerplate_snippet(snippet):
    lower = snippet.lower()
    return any(marker in lower for marker in GUIDANCE_BOILERPLATE_MARKERS)


def _keyword_hit(text, keywords):
    """Whole-word match only -- plain substring checks are NOT safe for
    short keywords: confirmed live, "cut" as a bare substring matched
    inside "exeCUTion" (TTWO: "...disciplined execution across all of
    our labels... we are reiterating..." -- a REITERATION, misread as a
    guidance cut purely from "execution" containing "cut"). \\b word
    boundaries avoid this whole class of false positive."""
    return any(re.search(rf"\b{re.escape(k)}\b", text) for k in keywords)


def _classify_snippet(snippet):
    """'raise'/'lower'/'affirm'/'mixed'/'none' for ONE snippet -- 'mixed'
    when a raise keyword and a lower keyword both appear in the same
    (already guidance/outlook-centered) text window, e.g. "raising
    revenue guidance while lowering margin guidance" -- a real, not
    contradictory, dual signal, not something to force a pick on."""
    lower_text = snippet.lower()
    has_raise = _keyword_hit(lower_text, GUIDANCE_RAISE_KEYWORDS)
    has_lower = _keyword_hit(lower_text, GUIDANCE_LOWER_KEYWORDS)
    has_affirm = _keyword_hit(lower_text, GUIDANCE_AFFIRM_KEYWORDS)
    if has_raise and has_lower:
        return "mixed"
    if has_raise:
        return "raise"
    if has_lower:
        return "lower"
    if has_affirm:
        return "affirm"
    return "none"


def classify_filing_guidance(snippets):
    """Overall direction for ONE filing's pooled snippets (see
    fetch_guidance_for_ticker) -- 'raised'/'lowered'/'mixed'/'affirmed'/
    'none'. Boilerplate snippets are dropped first (see
    GUIDANCE_BOILERPLATE_MARKERS), then every remaining snippet is
    classified independently (see _classify_snippet) and the filing's
    verdict is whichever of raise/lower has the most snippet-level hits:
    more raise hits -> 'raised', more lower hits -> 'lowered', a tie
    (including a genuine 0-0 tie alongside real 'mixed'/'affirm' hits)
    -> 'mixed' if either side ever appeared at all, else 'affirmed' if
    only affirm-language showed up, else 'none' (no directional
    language survived filtering at all -- a real, common outcome, not a
    failure: either this release didn't state a direction in words this
    classifier recognizes, or genuinely didn't move guidance)."""
    real_snippets = [s for s in snippets if not _is_boilerplate_snippet(s)]
    if not real_snippets:
        return "none"
    votes = [_classify_snippet(s) for s in real_snippets]
    raise_n = votes.count("raise") + votes.count("mixed")
    lower_n = votes.count("lower") + votes.count("mixed")
    if raise_n > lower_n:
        return "raised"
    if lower_n > raise_n:
        return "lowered"
    if raise_n > 0:  # equal and nonzero -- both directions genuinely present
        return "mixed"
    if votes.count("affirm") > 0:
        return "affirmed"
    return "none"


GUIDANCE_SIGNAL_FILE = os.path.join(GUIDANCE_DIR, "guidance_signal.json")


def summarize_guidance(in_file=GUIDANCE_FILE, out_file=GUIDANCE_SIGNAL_FILE):
    """Reads GUIDANCE_FILE (the raw per-filing snippet cache) and writes
    ONE rolled-up direction per ticker -- {ticker: {direction,
    filingDate, evidenceSnippet}} -- using only that ticker's MOST
    RECENT filing (see classify_filing_guidance for the per-filing
    verdict), not a history across quarters; evidenceSnippet is the
    first non-boilerplate snippet driving the verdict (raise/lower/
    affirm-matching, whichever direction won), for a human to
    spot-check the call without re-reading the whole filing. A ticker
    with no filings on file at all, or whose only filing has no
    snippets, gets direction=None rather than being omitted -- "we have
    no read on this" is itself worth keeping visible, same as every
    other missing-data convention in this project. Zero network calls --
    pure re-derivation from what's already cached, safe to re-run after
    any fetch_earnings_guidance call."""
    try:
        with open(in_file) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}

    def _evidence(snippets, direction):
        real_snippets = [s for s in snippets if not _is_boilerplate_snippet(s)]
        target = {"raised": "raise", "lowered": "lower", "mixed": "raise", "affirmed": "affirm"}.get(direction)
        if target is None:
            return None
        for s in real_snippets:
            if _classify_snippet(s) in (target, "mixed"):
                return s
        return real_snippets[0] if real_snippets else None

    summary = {}
    for ticker, filings in data.items():
        if not filings:
            summary[ticker] = {"direction": None, "filingDate": None, "evidenceSnippet": None}
            continue
        latest = max(filings, key=lambda f: f["filingDate"])
        direction = classify_filing_guidance(latest["snippets"])
        summary[ticker] = {
            "direction": direction if direction != "none" else None,
            "filingDate": latest["filingDate"],
            "evidenceSnippet": _evidence(latest["snippets"], direction),
        }

    os.makedirs(os.path.dirname(out_file), exist_ok=True)
    with open(out_file, "w") as f:
        json.dump(summary, f, indent=2)

    counts = {}
    for v in summary.values():
        counts[v["direction"]] = counts.get(v["direction"], 0) + 1
    print(f"Wrote {out_file} ({len(summary)} tickers) -- " + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda kv: str(kv[0]))))
    return summary
