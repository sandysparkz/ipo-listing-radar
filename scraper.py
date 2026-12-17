import os
import sys
import re
import time
import json
import logging
import urllib.request
from html.parser import HTMLParser
from datetime import datetime, date, timezone, timedelta
from typing import Dict, List, Optional, Tuple
import requests
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ipo_scraper")

IPOMARKET_GMP_URL = "https://www.ipomarket.in/gmp"
IPOPREMIUM_URL = "https://www.ipopremium.in/"
NSE_IPO_PAGE_URL = "https://www.nseindia.com/market-data/all-upcoming-issues-ipo"
NSE_CURRENT_ISSUE_API = "https://www.nseindia.com/api/ipo-current-issue"
NSE_ALL_UPCOMING_API = "https://www.nseindia.com/api/all-upcoming-issues?category=ipo"
NSE_UPCOMING_FALLBACK_API = "https://www.nseindia.com/api/ipo-upcoming"
NSE_DETAIL_API_TEMPLATE = "https://www.nseindia.com/api/ipo-detail?symbol={symbol}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}

NSE_API_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": NSE_IPO_PAGE_URL,
}

IST_TZ = timezone(timedelta(hours=5, minutes=30))
HTTP_TIMEOUT_SECONDS = 18
REQUEST_PACING_SECONDS = 0.35
UPCOMING_HORIZON_DAYS = 14
RECENT_HISTORY_DAYS = 7
MAX_RETAIL_BUDGET_INR = 20000.0
MIN_STRONG_GMP_PCT = 20.0
MIN_MODERATE_GMP_PCT = 12.0
MIN_QIB_CONFIRMATION_X = 5.0
MIN_HEALTHY_RETAIL_QUOTA_PCT = 35.0
LOW_RETAIL_QUOTA_PCT = 15.0
RETAIL_QUOTA_LOW_EX_ANCHOR_RATIO = 0.25
GEMINI_TIMEOUT_MS = 60000
MAX_CORPUS_CHARS_PER_URL = 4500


class IPORecord(BaseModel):
    name: str = Field(description="Official company name of the IPO")
    segment: str = Field(description="Segment: 'Mainboard' or 'SME'")
    status: str = Field(description="Current status: 'Open', 'Upcoming', 'Closed', or 'Listed'")
    open_date: str = Field(description="Opening date in YYYY-MM-DD format")
    close_date: str = Field(description="Closing date in YYYY-MM-DD format (UPI mandate cut-off is 17:00 IST)")
    allotment_date: str = Field(description="Basis of allotment date in YYYY-MM-DD or display format")
    listing_date: str = Field(description="Expected listing date in YYYY-MM-DD or display format")
    price_band: str = Field(description="Price band string, e.g. '₹404 - ₹425'")
    upper_price: float = Field(description="Upper cut-off price in INR")
    lot_size: int = Field(description="Number of shares in 1 retail lot")
    min_retail_investment: float = Field(description="1-lot investment amount in INR (upper_price * lot_size)")
    gmp_inr: float = Field(description="Current Grey Market Premium per share in INR")
    gmp_percent: float = Field(description="GMP percentage relative to upper_price: (gmp_inr / upper_price) * 100")
    est_1_lot_gain: float = Field(description="Estimated listing gain for 1 lot in INR: gmp_inr * lot_size")
    est_listing_price: float = Field(description="Estimated listing price: upper_price + gmp_inr")
    unlisted_price: float = Field(default=0.0, description="Observed or implied grey-market/unlisted share price in INR")
    gmp_source: str = Field(default="", description="GMP source attribution, e.g. 'ipomarket.in' or 'ipopremium.in (derived)'")
    qib_sub: str = Field(description="QIB subscription times, e.g. '14.20x', 'Pending', or 'Not Open'")
    nii_sub: str = Field(description="NII/HNI subscription times, e.g. '4.50x', 'Pending', or 'Not Open'")
    retail_sub: str = Field(description="Retail subscription times, e.g. '2.80x', 'Pending', or 'Not Open'")
    total_sub: str = Field(description="Total subscription times, e.g. '6.10x', 'Pending', or 'Not Open'")
    sub_source: str = Field(default="", description="Subscription source attribution, e.g. 'NSE Official' or 'Pending'")
    retail_quota: str = Field(description="Retail quota percentage, e.g. '35%' or '10%'")
    listing_gain_signal: str = Field(description="Decision signal: 'STRONG APPLY', 'MODERATE / WATCH QIB', 'RISKY / SKIP', or 'UPCOMING'")
    verdict_reason: str = Field(description="Concise 1-sentence decision rationale strictly tailored for a 1-lot listing-gain bidder")


class IPODashboardData(BaseModel):
    last_updated_ist: str = Field(description="Formatted IST timestamp of the data refresh")
    ipos: List[IPORecord] = Field(description="List of Mainboard IPO records within retail budget")


class HTMLTableParser(HTMLParser):
    def __init__(self, capture_links: bool = False):
        super().__init__()
        self.capture_links = capture_links
        self.tables: List[List[List[str]]] = []
        self._cur_table: Optional[List[List[str]]] = None
        self._cur_row: Optional[List[str]] = None
        self._cur_cell: Optional[List[str]] = None
        self._cur_links: List[str] = []
        self._table_depth = 0

    def handle_starttag(self, tag: str, attrs):
        if tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._cur_table = []
        elif tag == "tr" and self._table_depth == 1 and self._cur_table is not None:
            self._cur_row = []
            self._cur_links = []
        elif tag in ("td", "th") and self._table_depth == 1 and self._cur_row is not None:
            self._cur_cell = []
        elif tag == "a" and self.capture_links and self._cur_row is not None:
            for k, v in attrs:
                if k == "href" and v:
                    self._cur_links.append(v)

    def handle_endtag(self, tag: str):
        if tag in ("td", "th") and self._table_depth == 1 and self._cur_cell is not None and self._cur_row is not None:
            cell_text = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
            self._cur_row.append(cell_text)
            self._cur_cell = None
        elif tag == "tr" and self._table_depth == 1 and self._cur_row is not None and self._cur_table is not None:
            if any(self._cur_row):
                if self.capture_links:
                    self._cur_row.append(self._cur_links[0] if self._cur_links else "")
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif tag == "table":
            if self._table_depth == 1 and self._cur_table is not None:
                self.tables.append(self._cur_table)
                self._cur_table = None
            if self._table_depth > 0:
                self._table_depth -= 1

    def handle_data(self, data: str):
        if self._cur_cell is not None:
            self._cur_cell.append(data)


def parse_html_tables(html: str, capture_links: bool = False) -> List[List[List[str]]]:
    parser = HTMLTableParser(capture_links=capture_links)
    parser.feed(html)
    return parser.tables


def get_current_ist_date() -> date:
    return datetime.now(IST_TZ).date()


def get_current_ist_timestamp() -> str:
    return datetime.now(IST_TZ).strftime("%d %b %Y, %I:%M %p IST")


def parse_iso_date(date_str: str) -> Optional[date]:
    try:
        return datetime.strptime((date_str or "").strip(), "%Y-%m-%d").date()
    except Exception:
        return None


def normalize_date_str(raw_val: Optional[str], fallback_year: Optional[int] = None) -> str:
    if not raw_val:
        return "TBA"
    cleaned = re.sub(r"<[^>]+>", " ", str(raw_val)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or cleaned.upper() in ("TBA", "NA", "N/A", "-"):
        return "TBA"

    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})", cleaned)
    if iso_match:
        return iso_match.group(1)

    for fmt in ("%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%b %d, %Y", "%b %d %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except Exception:
            continue

    yr = fallback_year or get_current_ist_date().year
    for fmt in ("%d %b", "%d-%b", "%b %d"):
        try:
            parsed = datetime.strptime(cleaned, fmt)
            return parsed.replace(year=yr).strftime("%Y-%m-%d")
        except Exception:
            continue

    return cleaned


def parse_first_float(val: Optional[str]) -> float:
    if val is None:
        return 0.0
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", str(val).replace(",", ""))
    return float(m.group(1)) if m else 0.0


def parse_first_int(val: Optional[str]) -> int:
    if val is None:
        return 0
    m = re.search(r"(\d+)", str(val).replace(",", ""))
    return int(m.group(1)) if m else 0


def parse_price_band_values(band_str: str) -> Tuple[float, float]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", band_str or "")]
    if not nums:
        return 0.0, 0.0
    if len(nums) == 1:
        return nums[0], nums[0]
    return min(nums[0], nums[-1]), max(nums[0], nums[-1])


def parse_sub_multiple(sub_str: Optional[str]) -> Optional[float]:
    if not sub_str:
        return None
    s = sub_str.strip().lower()
    if s in ("not open", "tba", "pending", "-", ""):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*x?", s)
    return float(m.group(1)) if m else None


def format_sub_multiple(raw_val: Optional[str]) -> str:
    if raw_val is None or str(raw_val).strip() == "":
        return "Pending"
    try:
        num = float(str(raw_val).strip())
        return f"{num:.2f}x"
    except Exception:
        return str(raw_val).strip()


def normalize_ipo_key(name: str) -> str:
    lowered = re.sub(r"\([^)]*\)", " ", (name or "").lower())
    lowered = re.sub(r"\b(ipo|india|limited|ltd|nse|sme|bse|mainboard|eq|trust|invit)\b", " ", lowered)
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered).strip()
    return lowered.rstrip("s") if len(lowered) > 6 else lowered


def is_excluded_issue_name(name: str) -> bool:
    lowered = (name or "").lower()
    return any(tag in lowered for tag in ("sme", "invit", "reit"))


def fetch_html_resilient(url: str, session: requests.Session) -> str:
    html = ""
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            if resp.status == 200:
                html = resp.read().decode("utf-8", errors="replace")
            else:
                logger.warning("HTTP %d from urllib for %s", resp.status, url)
    except Exception as e:
        logger.warning("Urllib error for %s: %s. Retrying via requests...", url, e)

    if not html:
        time.sleep(0.5)
        try:
            resp = session.get(url, headers=HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
            if resp.status_code == 200 and resp.text:
                html = resp.text
            else:
                logger.warning("HTTP %d from requests for %s", resp.status_code, url)
        except Exception as e:
            logger.warning("Requests fallback error for %s: %s", url, e)

    return html


def extract_ipomarket_mainboard(session: requests.Session) -> Dict[str, dict]:
    html = fetch_html_resilient(IPOMARKET_GMP_URL, session)
    if not html:
        logger.warning("Failed to fetch primary GMP source: %s", IPOMARKET_GMP_URL)
        return {}

    tables = parse_html_tables(html, capture_links=True)
    if not tables:
        return {}

    mainboard_rows = None
    for idx, t in enumerate(tables):
        if not t:
            continue
        hdr = " ".join(t[0]).lower()
        if "company" in hdr and "gmp" in hdr and "est. listing" in hdr:
            mainboard_rows = t
            break

    if not mainboard_rows:
        return {}

    results: Dict[str, dict] = {}
    for row in mainboard_rows[1:]:
        if len(row) < 9:
            continue
        name = row[0].strip()
        if not name or is_excluded_issue_name(name):
            continue

        open_raw = row[1].strip()
        price_band_raw = row[2].strip()
        gmp_raw = row[3].strip()
        est_listing_raw = row[5].strip()
        status_raw = row[7].strip().title()
        close_raw = row[8].strip()
        detail_href = row[-1] if len(row) > 10 else ""

        close_date = normalize_date_str(close_raw)
        close_dt = parse_iso_date(close_date)
        close_year = close_dt.year if close_dt else get_current_ist_date().year
        open_date = normalize_date_str(open_raw, fallback_year=close_year)
        open_dt = parse_iso_date(open_date)
        if open_dt and close_dt and open_dt > close_dt:
            open_date = open_dt.replace(year=close_year - 1).strftime("%Y-%m-%d")

        low_p, high_p = parse_price_band_values(price_band_raw)
        gmp_inr = parse_first_float(gmp_raw) if "₹" in gmp_raw or re.search(r"\d", gmp_raw) else 0.0
        est_listing = parse_first_float(est_listing_raw)

        key = normalize_ipo_key(name)
        results[key] = {
            "name": name,
            "open_date": open_date,
            "close_date": close_date,
            "price_band": f"₹{int(low_p) if low_p.is_integer() else low_p} - ₹{int(high_p) if high_p.is_integer() else high_p}" if high_p > 0 else "TBA",
            "upper_price": high_p,
            "gmp_inr": gmp_inr,
            "est_listing_price": est_listing if est_listing > 0 else (high_p + gmp_inr if high_p > 0 else 0.0),
            "status": status_raw if status_raw in ("Open", "Upcoming", "Closed", "Listed") else "Upcoming",
            "detail_url": f"https://www.ipomarket.in{detail_href}" if detail_href.startswith("/") else "",
        }

    logger.info("Extracted %d Mainboard IPOs from ipomarket.in/gmp.", len(results))
    return results


def fetch_ipomarket_lot_size(detail_url: str, session: requests.Session) -> int:
    if not detail_url:
        return 0
    html = fetch_html_resilient(detail_url, session)
    if not html:
        return 0
    m = re.search(r"Lot Size\s*(\d+)", re.sub(r"<[^>]+>", " ", html), re.IGNORECASE)
    return int(m.group(1)) if m else 0


def extract_ipopremium_mainboard(session: requests.Session) -> Dict[str, dict]:
    html = fetch_html_resilient(IPOPREMIUM_URL, session)
    if not html:
        logger.warning("Failed to fetch secondary source: %s", IPOPREMIUM_URL)
        return {}

    results: Dict[str, dict] = {}
    i = html.find("/ipo?expires=")
    if i != -1:
        raw_path = html[i:i + 180].split('"')[0].split("'")[0]
        api_url = "https://www.ipopremium.in" + raw_path.replace(r"\u0026", "&").replace("&amp;", "&")
        try:
            req = urllib.request.Request(
                api_url,
                headers={**HEADERS, "Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            )
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            rows = payload.get("data", []) if isinstance(payload, dict) else []
            for r in rows:
                issue_type = (r.get("type") or "").strip().upper()
                raw_name_html = str(r.get("name") or "")
                link_match = re.search(r">([^<]+)</a>", raw_name_html)
                clean_name = link_match.group(1).strip() if link_match else re.sub(r"<[^>]+>", " ", raw_name_html).strip()
                clean_name = re.sub(r"\s*\(Mainboard\)\s*", "", clean_name, flags=re.IGNORECASE).strip()

                if issue_type != "EQ" or is_excluded_issue_name(raw_name_html) or is_excluded_issue_name(clean_name):
                    continue

                upper_price = float(r.get("max_price") or 0.0)
                min_price = float(r.get("min_price") or upper_price)
                lot_size = parse_first_int(str(r.get("lot_size") or ""))

                close_date = normalize_date_str(r.get("close"))
                close_dt = parse_iso_date(close_date)
                yr = close_dt.year if close_dt else get_current_ist_date().year

                open_raw = re.sub(r"<small>.*?</small>", "", str(r.get("open") or ""), flags=re.DOTALL)
                open_part = re.split(r"[–-]", open_raw)[0].strip() if open_raw else ""
                open_date = normalize_date_str(open_part, fallback_year=yr)
                open_dt = parse_iso_date(open_date)
                if open_dt and close_dt and open_dt > close_dt:
                    open_date = open_dt.replace(year=yr - 1).strftime("%Y-%m-%d")

                allotment_date = normalize_date_str(r.get("allotment_date"), fallback_year=yr)
                listing_date = normalize_date_str(r.get("listing_date"), fallback_year=yr)

                prem_html = str(r.get("premium") or "")
                prem_clean = re.sub(r"<small>.*?</small>", "", prem_html, flags=re.DOTALL)
                prem_text = re.sub(r"<[^>]+>", " ", prem_clean).strip()
                unlisted_price = parse_first_float(prem_text)
                implied_gmp = round(unlisted_price - upper_price, 2) if unlisted_price > 0 and upper_price > 0 else 0.0

                key = normalize_ipo_key(clean_name)
                results[key] = {
                    "name": clean_name,
                    "open_date": open_date,
                    "close_date": close_date,
                    "allotment_date": allotment_date,
                    "listing_date": listing_date,
                    "price_band": f"₹{int(min_price) if min_price.is_integer() else min_price} - ₹{int(upper_price) if upper_price.is_integer() else upper_price}" if upper_price > 0 else "TBA",
                    "upper_price": upper_price,
                    "lot_size": lot_size,
                    "unlisted_price": unlisted_price,
                    "implied_gmp_inr": implied_gmp,
                    "status": str(r.get("current_status") or "upcoming").title(),
                }
        except Exception as e:
            logger.warning("Failed parsing ipopremium signed JSON endpoint: %s", e)

    if not results:
        for table in parse_html_tables(html):
            if not table:
                continue
            hdr = " ".join(table[0]).lower()
            if "company name" in hdr and "unlisted price" in hdr:
                for row in table[1:]:
                    if len(row) < 7 or row[1].strip().upper() != "EQ" or is_excluded_issue_name(row[0]):
                        continue
                    clean_name = re.sub(r"\s*\([^)]*\)", "", row[0]).strip()
                    low_p, high_p = parse_price_band_values(row[5])
                    unlisted_price = parse_first_float(row[2])
                    implied_gmp = round(unlisted_price - high_p, 2) if unlisted_price > 0 and high_p > 0 else 0.0
                    close_date = normalize_date_str(row[4])
                    close_dt = parse_iso_date(close_date)
                    yr = close_dt.year if close_dt else get_current_ist_date().year
                    results[normalize_ipo_key(clean_name)] = {
                        "name": clean_name,
                        "open_date": normalize_date_str(row[3], fallback_year=yr),
                        "close_date": close_date,
                        "allotment_date": "TBA",
                        "listing_date": normalize_date_str(row[6], fallback_year=yr),
                        "price_band": f"₹{int(low_p)} - ₹{int(high_p)}" if high_p > 0 else "TBA",
                        "upper_price": high_p,
                        "lot_size": 0,
                        "unlisted_price": unlisted_price,
                        "implied_gmp_inr": implied_gmp,
                        "status": "Upcoming",
                    }

    logger.info("Extracted %d EQ Mainboard entries from ipopremium.in.", len(results))
    return results


def fetch_nse_via_playwright() -> Tuple[List[dict], List[dict], Dict[str, dict]]:
    current_issues: List[dict] = []
    upcoming_issues: List[dict] = []
    details_by_symbol: Dict[str, dict] = {}
    try:
        from playwright.sync_api import sync_playwright
        logger.info("Using Playwright Chromium fallback for NSE India APIs...")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=HEADERS["User-Agent"])
            page = context.new_page()
            page.goto(NSE_IPO_PAGE_URL, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)

            cur_res = page.evaluate("""async () => {
                const r = await fetch('/api/ipo-current-issue', {headers: {'Accept': 'application/json'}});
                return r.ok ? await r.json() : [];
            }""")
            if isinstance(cur_res, list):
                current_issues = cur_res

            up_res = page.evaluate("""async () => {
                let r = await fetch('/api/all-upcoming-issues?category=ipo', {headers: {'Accept': 'application/json'}});
                if (!r.ok) r = await fetch('/api/ipo-upcoming', {headers: {'Accept': 'application/json'}});
                return r.ok ? await r.json() : [];
            }""")
            if isinstance(up_res, list):
                upcoming_issues = up_res

            for it in current_issues:
                if (it.get("series") or "").upper() != "EQ":
                    continue
                sym = it.get("symbol")
                if not sym:
                    continue
                det = page.evaluate(f"""async () => {{
                    const r = await fetch('/api/ipo-detail?symbol={sym}', {{headers: {{'Accept': 'application/json'}}}});
                    return r.ok ? await r.json() : {{}};
                }}""")
                if isinstance(det, dict):
                    details_by_symbol[sym] = det

            browser.close()
    except ImportError:
        logger.warning("Playwright not installed; cannot run NSE Playwright fallback.")
    except Exception as e:
        logger.warning("Playwright NSE fallback failed cleanly: %s", e)

    return current_issues, upcoming_issues, details_by_symbol


def parse_nse_bid_details(detail_payload: dict, fallback_total: Optional[str] = None) -> dict:
    parsed = {
        "qib_sub": "Pending",
        "nii_sub": "Pending",
        "retail_sub": "Pending",
        "total_sub": format_sub_multiple(fallback_total) if fallback_total else "Pending",
        "retail_quota": None,
    }
    bid_rows = detail_payload.get("bidDetails") if isinstance(detail_payload, dict) else None
    if not isinstance(bid_rows, list) or not bid_rows:
        return parsed

    retail_offered = 0.0
    total_offered = 0.0

    for row in bid_rows:
        sr = str(row.get("srNo") or "").strip()
        cat = str(row.get("category") or "").strip().lower()
        mult = row.get("noOfTime")
        offered_raw = row.get("noOfSharesOffered")
        offered_val = parse_first_float(offered_raw) if offered_raw else 0.0

        if sr == "1" and mult not in (None, ""):
            parsed["qib_sub"] = format_sub_multiple(mult)
        elif sr == "2" and mult not in (None, ""):
            parsed["nii_sub"] = format_sub_multiple(mult)
        elif sr == "3":
            if mult not in (None, ""):
                parsed["retail_sub"] = format_sub_multiple(mult)
            if offered_val > 0:
                retail_offered = offered_val
        elif cat == "total":
            if mult not in (None, ""):
                parsed["total_sub"] = format_sub_multiple(mult)
            if offered_val > 0:
                total_offered = offered_val

    if retail_offered > 0 and total_offered > 0:
        ex_anchor_ratio = retail_offered / total_offered
        parsed["retail_quota"] = "10%" if ex_anchor_ratio <= RETAIL_QUOTA_LOW_EX_ANCHOR_RATIO else "35%"

    return parsed


def extract_nse_subscription_map(session: requests.Session) -> Tuple[Dict[str, dict], bool]:
    current_issues: List[dict] = []
    upcoming_issues: List[dict] = []
    details_by_symbol: Dict[str, dict] = {}
    nse_reached = False

    try:
        warmup = session.get(NSE_IPO_PAGE_URL, headers=HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
        if warmup.status_code == 200:
            r_cur = session.get(NSE_CURRENT_ISSUE_API, headers=NSE_API_HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
            if r_cur.status_code == 200:
                cur_json = r_cur.json()
                if isinstance(cur_json, list):
                    current_issues = cur_json
                    nse_reached = True

            r_up = session.get(NSE_ALL_UPCOMING_API, headers=NSE_API_HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
            if r_up.status_code != 200:
                r_up = session.get(NSE_UPCOMING_FALLBACK_API, headers=NSE_API_HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
            if r_up.status_code == 200:
                up_json = r_up.json()
                if isinstance(up_json, list):
                    upcoming_issues = up_json
                    nse_reached = True

            for item in current_issues:
                if (item.get("series") or "").upper() != "EQ":
                    continue
                sym = item.get("symbol")
                if not sym:
                    continue
                time.sleep(0.2)
                r_det = session.get(NSE_DETAIL_API_TEMPLATE.format(symbol=sym), headers=NSE_API_HEADERS, timeout=HTTP_TIMEOUT_SECONDS)
                if r_det.status_code == 200:
                    det_json = r_det.json()
                    if isinstance(det_json, dict):
                        details_by_symbol[sym] = det_json
        else:
            logger.warning("NSE warmup returned HTTP %d", warmup.status_code)
    except Exception as e:
        logger.warning("NSE direct API fetch error: %s", e)

    if not nse_reached:
        current_issues, upcoming_issues, details_by_symbol = fetch_nse_via_playwright()
        nse_reached = bool(current_issues or upcoming_issues)

    nse_map: Dict[str, dict] = {}
    for item in current_issues:
        series = (item.get("series") or "").upper()
        name = item.get("companyName") or ""
        if series != "EQ" or is_excluded_issue_name(name):
            continue
        sym = item.get("symbol") or ""
        subs = parse_nse_bid_details(details_by_symbol.get(sym, {}), fallback_total=item.get("noOfTime"))
        low_p, high_p = parse_price_band_values(item.get("issuePrice") or "")
        nse_map[normalize_ipo_key(name)] = {
            "name": name,
            "symbol": sym,
            "status": "Open",
            "open_date": normalize_date_str(item.get("issueStartDate")),
            "close_date": normalize_date_str(item.get("issueEndDate")),
            "upper_price": high_p,
            "price_band": f"₹{int(low_p)} - ₹{int(high_p)}" if high_p > 0 else "TBA",
            "qib_sub": subs["qib_sub"],
            "nii_sub": subs["nii_sub"],
            "retail_sub": subs["retail_sub"],
            "total_sub": subs["total_sub"],
            "retail_quota": subs["retail_quota"],
            "sub_source": "NSE Official",
        }

    for item in upcoming_issues:
        series = (item.get("series") or "").lower()
        name = item.get("companyName") or ""
        if series not in ("equity", "eq") or is_excluded_issue_name(name):
            continue
        key = normalize_ipo_key(name)
        if key in nse_map:
            continue
        low_p, high_p = parse_price_band_values(item.get("issuePrice") or "")
        nse_map[key] = {
            "name": name,
            "symbol": item.get("symbol") or "",
            "status": "Upcoming",
            "open_date": normalize_date_str(item.get("issueStartDate")),
            "close_date": normalize_date_str(item.get("issueEndDate")),
            "upper_price": high_p,
            "price_band": f"₹{int(low_p)} - ₹{int(high_p)}" if high_p > 0 else "TBA",
            "qib_sub": "Not Open",
            "nii_sub": "Not Open",
            "retail_sub": "Not Open",
            "total_sub": "Not Open",
            "retail_quota": None,
            "sub_source": "NSE Official",
        }

    logger.info("Extracted %d NSE Mainboard records (reached=%s).", len(nse_map), nse_reached)
    return nse_map, nse_reached


def lookup_by_normalized_name(name: str, mapping: Dict[str, dict]) -> Optional[dict]:
    key = normalize_ipo_key(name)
    if key in mapping:
        return mapping[key]
    for candidate_key, val in mapping.items():
        if key and candidate_key and (key in candidate_key or candidate_key in key):
            return val
    return None


def compute_date_status(open_date: str, close_date: str, listing_date: str, fallback_status: str, today_ist: date) -> str:
    open_dt = parse_iso_date(open_date)
    close_dt = parse_iso_date(close_date)
    listing_dt = parse_iso_date(listing_date)
    if open_dt and close_dt:
        if today_ist < open_dt:
            return "Upcoming"
        if open_dt <= today_ist <= close_dt:
            return "Open"
        if listing_dt and today_ist >= listing_dt:
            return "Listed"
        return "Closed"
    return fallback_status or "Upcoming"


def build_verdict_reason(item: IPORecord) -> str:
    quota_pct = parse_first_float(item.retail_quota)
    qib_val = parse_sub_multiple(item.qib_sub)
    quota_note = f"{item.retail_quota} retail quota" if item.retail_quota and item.retail_quota != "TBA" else "standard retail allocation"

    if item.upper_price <= 0 or item.lot_size <= 0:
        return "Price band and lot size are yet to be announced; keep on watchlist."

    if item.status == "Upcoming" and item.gmp_inr == 0:
        return f"Issue opens on {item.open_date} with flat grey market cues; monitor GMP before opening."

    if item.listing_gain_signal == "STRONG APPLY":
        if qib_val is not None and qib_val >= MIN_QIB_CONFIRMATION_X:
            return f"Strong NSE QIB demand ({item.qib_sub}) and +{item.gmp_percent:.1f}% GMP with {quota_note} support a 1-lot apply."
        return f"Strong +{item.gmp_percent:.1f}% GMP paired with {quota_note} offers solid listing-gain upside."

    if item.listing_gain_signal == "MODERATE / WATCH QIB":
        if item.status == "Open" and qib_val is not None:
            return f"GMP is +{item.gmp_percent:.1f}% with {quota_note}; NSE QIB is at {item.qib_sub} so confirm >5x institutional demand before applying."
        return f"Moderate +{item.gmp_percent:.1f}% GMP with {quota_note}; wait for Day 3 NSE QIB confirmation (>5x) before bidding."

    if quota_pct > 0 and quota_pct < LOW_RETAIL_QUOTA_PCT:
        return f"Low +{item.gmp_percent:.1f}% GMP combined with a small {item.retail_quota} retail quota makes allotment odds and upside unattractive."
    return f"Weak +{item.gmp_percent:.1f}% GMP falls below the 12% listing-gain safety buffer for a 1-lot retail application."


def recalculate_math_and_signals(ipos: List[IPORecord]) -> List[IPORecord]:
    today_ist = get_current_ist_date()
    validated: List[IPORecord] = []
    for item in ipos:
        if is_excluded_issue_name(item.name) or item.segment.lower() != "mainboard":
            continue

        item.status = compute_date_status(
            item.open_date, item.close_date, item.listing_date, item.status, today_ist
        )

        if item.upper_price > 0 and item.lot_size > 0:
            item.min_retail_investment = round(item.upper_price * item.lot_size, 2)
            item.gmp_percent = round((item.gmp_inr / item.upper_price) * 100.0, 2)
            item.est_1_lot_gain = round(item.gmp_inr * item.lot_size, 2)
            item.est_listing_price = round(item.upper_price + item.gmp_inr, 2)
            if item.unlisted_price <= 0:
                item.unlisted_price = item.est_listing_price
            if item.min_retail_investment > MAX_RETAIL_BUDGET_INR:
                continue

        quota_pct = parse_first_float(item.retail_quota)
        qib_val = parse_sub_multiple(item.qib_sub)

        if item.status == "Upcoming" and item.gmp_inr == 0:
            item.listing_gain_signal = "UPCOMING"
        elif quota_pct > 0 and quota_pct < LOW_RETAIL_QUOTA_PCT and item.gmp_percent < MIN_STRONG_GMP_PCT:
            item.listing_gain_signal = "RISKY / SKIP"
        elif item.gmp_percent >= MIN_STRONG_GMP_PCT:
            item.listing_gain_signal = "STRONG APPLY"
        elif MIN_MODERATE_GMP_PCT <= item.gmp_percent < MIN_STRONG_GMP_PCT:
            if qib_val is not None and qib_val >= MIN_QIB_CONFIRMATION_X and (quota_pct == 0 or quota_pct >= MIN_HEALTHY_RETAIL_QUOTA_PCT):
                item.listing_gain_signal = "STRONG APPLY"
            else:
                item.listing_gain_signal = "MODERATE / WATCH QIB"
        else:
            item.listing_gain_signal = "RISKY / SKIP"

        if not item.verdict_reason:
            item.verdict_reason = build_verdict_reason(item)

        validated.append(item)
    return validated


def run_deterministic_extraction(session: requests.Session) -> Optional[IPODashboardData]:
    ipomarket_map = extract_ipomarket_mainboard(session)
    ipopremium_map = extract_ipopremium_mainboard(session)
    nse_map, nse_reached = extract_nse_subscription_map(session)

    if not ipomarket_map and not ipopremium_map:
        logger.warning("Both ipomarket.in and ipopremium.in returned 0 Mainboard entries.")
        return None

    all_keys: List[str] = list(ipomarket_map.keys())
    for k in ipopremium_map:
        if not lookup_by_normalized_name(ipopremium_map[k]["name"], ipomarket_map):
            all_keys.append(k)

    today_ist = get_current_ist_date()
    history_cutoff = today_ist - timedelta(days=RECENT_HISTORY_DAYS)
    horizon_cutoff = today_ist + timedelta(days=UPCOMING_HORIZON_DAYS)
    records: List[IPORecord] = []

    for key in all_keys:
        im_entry = ipomarket_map.get(key)
        base_name = im_entry["name"] if im_entry else ipopremium_map[key]["name"]
        ip_entry = lookup_by_normalized_name(base_name, ipopremium_map)
        nse_entry = lookup_by_normalized_name(base_name, nse_map)

        open_date = (im_entry or {}).get("open_date") or (ip_entry or {}).get("open_date") or (nse_entry or {}).get("open_date") or "TBA"
        close_date = (im_entry or {}).get("close_date") or (ip_entry or {}).get("close_date") or (nse_entry or {}).get("close_date") or "TBA"
        allotment_date = (ip_entry or {}).get("allotment_date") or "TBA"
        listing_date = (ip_entry or {}).get("listing_date") or "TBA"

        fallback_status = (im_entry or ip_entry or nse_entry or {}).get("status", "Upcoming")
        status = compute_date_status(open_date, close_date, listing_date, fallback_status, today_ist)

        close_dt = parse_iso_date(close_date)
        open_dt = parse_iso_date(open_date)
        if close_dt and close_dt < history_cutoff and status in ("Closed", "Listed"):
            continue
        if status == "Upcoming" and open_dt and open_dt > horizon_cutoff:
            continue

        upper_price = (im_entry or {}).get("upper_price") or (ip_entry or {}).get("upper_price") or (nse_entry or {}).get("upper_price") or 0.0
        price_band = (im_entry or {}).get("price_band") or (ip_entry or {}).get("price_band") or (nse_entry or {}).get("price_band") or "TBA"
        lot_size = (ip_entry or {}).get("lot_size") or 0
        if lot_size <= 0 and im_entry and im_entry.get("detail_url"):
            time.sleep(REQUEST_PACING_SECONDS)
            lot_size = fetch_ipomarket_lot_size(im_entry["detail_url"], session)

        if upper_price <= 0 or lot_size <= 0:
            continue

        unlisted_price = (ip_entry or {}).get("unlisted_price") or 0.0
        ip_gmp = (ip_entry or {}).get("implied_gmp_inr") or 0.0
        im_gmp = im_entry["gmp_inr"] if im_entry else None

        if im_gmp is not None and (im_gmp != 0.0 or not ip_entry or ip_gmp == 0.0):
            gmp_inr = im_gmp
            if ip_entry and unlisted_price > 0 and abs(ip_gmp - im_gmp) >= 1.0:
                gmp_source = f"ipomarket.in (ipopremium: ₹{ip_gmp:g})"
            else:
                gmp_source = "ipomarket.in"
        elif ip_entry:
            gmp_inr = ip_gmp
            if im_gmp == 0.0:
                gmp_source = "ipopremium.in (derived; ipomarket: ₹0)"
            else:
                gmp_source = "ipopremium.in (derived)"
        else:
            gmp_inr = 0.0
            gmp_source = "ipomarket.in"

        if im_entry and im_entry.get("est_listing_price", 0) > 0 and unlisted_price <= 0:
            unlisted_price = im_entry["est_listing_price"]

        retail_quota = "35%"
        if status == "Upcoming":
            qib_sub = "Not Open"
            nii_sub = "Not Open"
            retail_sub = "Not Open"
            total_sub = "Not Open"
            sub_source = "NSE Official" if nse_reached else "Pending"
        elif nse_entry:
            qib_sub = nse_entry["qib_sub"]
            nii_sub = nse_entry["nii_sub"]
            retail_sub = nse_entry["retail_sub"]
            total_sub = nse_entry["total_sub"]
            sub_source = "NSE Official"
            if nse_entry.get("retail_quota"):
                retail_quota = nse_entry["retail_quota"]
        else:
            qib_sub = "Pending"
            nii_sub = "Pending"
            retail_sub = "Pending"
            total_sub = "Pending"
            sub_source = "Pending"

        records.append(IPORecord(
            name=base_name,
            segment="Mainboard",
            status=status,
            open_date=open_date,
            close_date=close_date,
            allotment_date=allotment_date,
            listing_date=listing_date,
            price_band=price_band,
            upper_price=upper_price,
            lot_size=lot_size,
            min_retail_investment=0.0,
            gmp_inr=gmp_inr,
            gmp_percent=0.0,
            est_1_lot_gain=0.0,
            est_listing_price=0.0,
            unlisted_price=unlisted_price,
            gmp_source=gmp_source,
            qib_sub=qib_sub,
            nii_sub=nii_sub,
            retail_sub=retail_sub,
            total_sub=total_sub,
            sub_source=sub_source,
            retail_quota=retail_quota,
            listing_gain_signal="UPCOMING",
            verdict_reason="",
        ))

    if not records:
        return None

    status_rank = {"Open": 0, "Upcoming": 1, "Closed": 2, "Listed": 3}
    records = recalculate_math_and_signals(records)
    records.sort(key=lambda r: (status_rank.get(r.status, 4), r.close_date, r.open_date))
    return IPODashboardData(last_updated_ist=get_current_ist_timestamp(), ipos=records)


def clean_html_for_fallback(html: str, max_chars: int = MAX_CORPUS_CHARS_PER_URL) -> str:
    if not html:
        return ""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg", "iframe", "meta"]):
        tag.decompose()
    lines = [s.strip() for s in soup.stripped_strings if len(s.strip()) > 1 and not s.strip().startswith(("http://", "https://"))]
    text = "\n".join(lines)
    return text[:max_chars] if len(text) > max_chars else text


def run_gemini_extraction(corpus: str) -> Optional[IPODashboardData]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY environment variable is not set.")
        return None

    try:
        from google import genai
        from google.genai import types

        today_ist_str = datetime.now(IST_TZ).strftime("%Y-%m-%d (%d %b %Y)")
        client = genai.Client(http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
        prompt = (
            "You are an expert Indian stock market IPO analyst specializing in retail Mainboard IPO listing gains.\n"
            f"Today's Date (IST): {today_ist_str}\n"
            "Analyze the scraped data below from ipomarket.in, ipopremium.in, and NSE India.\n\n"
            "Instructions:\n"
            "1. Extract strictly Mainboard IPOs only (exclude all SME and InvIT issues) where 1-lot cost <= 20000.\n"
            "2. Determine 'status' strictly against Today's Date (IST): 'Open' if open_date <= Today <= close_date.\n"
            "3. Prefer ipomarket.in direct GMP when available, or derive implied_gmp = unlisted_price - upper_price from ipopremium.in.\n"
            "4. Extract official QIB, NII, Retail, and Total subscription multiples from NSE India.\n\n"
            "Scraped Content Data:\n"
            f"{corpus}"
        )

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=IPODashboardData,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level="low"),
        )

        models_to_try = [
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
        ]
        retry_delays = [10, 20, 0]
        max_retries = len(models_to_try)

        for attempt in range(1, max_retries + 1):
            current_model = models_to_try[attempt - 1]
            try:
                logger.info(
                    "Attempt %d/%d: Sending %d chars to %s for fallback extraction...",
                    attempt,
                    max_retries,
                    len(corpus),
                    current_model,
                )
                response = client.models.generate_content(
                    model=current_model,
                    contents=prompt,
                    config=config,
                )

                raw_json = response.text.strip()
                if raw_json.startswith("```"):
                    raw_json = re.sub(r"^```(?:json)?\s*", "", raw_json)
                    raw_json = re.sub(r"\s*```$", "", raw_json)

                data_dict = json.loads(raw_json)
                dashboard_data = IPODashboardData.model_validate(data_dict)
                dashboard_data.last_updated_ist = get_current_ist_timestamp()
                dashboard_data.ipos = recalculate_math_and_signals(dashboard_data.ipos)
                logger.info("Gemini fallback extraction succeeded on attempt %d with %s!", attempt, current_model)
                return dashboard_data
            except Exception as e:
                err_msg = str(e)
                logger.warning("Attempt %d/%d failed on %s: %s", attempt, max_retries, current_model, err_msg)
                if attempt < max_retries:
                    time.sleep(retry_delays[attempt - 1])
                else:
                    logger.error("All %d extraction attempts exhausted. Last error: %s", max_retries, err_msg)
                    return None
    except Exception as e:
        logger.error("Fatal error during Gemini structured extraction: %s", e)
        return None


def send_telegram_notification(data: IPODashboardData):
    try:
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = os.environ.get("TELEGRAM_CHAT_ID")

        if not token or not chat_id:
            logger.info("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured. Skipping Telegram notification.")
            return

        today_ist = get_current_ist_date()
        max_date = today_ist + timedelta(days=UPCOMING_HORIZON_DAYS)

        qualifying = []
        for ipo in data.ipos:
            if ipo.segment.lower() != "mainboard":
                continue
            if (ipo.min_retail_investment or 0) > MAX_RETAIL_BUDGET_INR or (ipo.min_retail_investment or 0) <= 0:
                continue
            if ipo.status.lower() not in ("open", "upcoming"):
                continue

            close_dt = parse_iso_date(ipo.close_date)
            if close_dt:
                if close_dt < today_ist:
                    continue
                if close_dt > max_date and ipo.status.lower() != "open":
                    continue

            qualifying.append(ipo)

        if not qualifying:
            logger.info("No qualifying Mainboard IPOs found within budget for Telegram alert.")
            return

        header_lines = [
            "<b>🚀 IPO Listing Gain Radar Update</b>",
            f"📅 <i>{data.last_updated_ist}</i>",
            '🔗 <a href="https://sandysparkz.github.io/ipo-listing-radar/">View Live Radar Dashboard</a>\n',
        ]
        footer_text = "\n<i>Automated alert via Personal Listing Gain Radar</i>"

        blocks: List[str] = []
        for ipo in qualifying:
            close_dt = parse_iso_date(ipo.close_date)
            closes_today = (close_dt == today_ist) if close_dt else False

            block_lines = [
                "━━━━━━━━━━━━━━━━━━━━",
                f"<b>{ipo.name}</b> [{ipo.segment} • {ipo.status}]",
            ]
            if closes_today:
                block_lines.append("🚨 <b>CLOSES TODAY AT 5:00 PM IST</b>")

            min_inv = round(ipo.min_retail_investment or 0)
            est_gain = round(ipo.est_1_lot_gain or 0)
            unlisted_val = ipo.unlisted_price if (ipo.unlisted_price or 0) > 0 else ipo.est_listing_price
            gmp_src = f" <i>[{ipo.gmp_source}]</i>" if ipo.gmp_source else ""
            sub_src = f" ({ipo.sub_source})" if ipo.sub_source and ipo.sub_source != "Pending" else ""

            block_lines.append(f"💰 1-Lot: ₹{min_inv:,} ({ipo.lot_size} sh @ ₹{ipo.upper_price:g}) | Est: ₹{unlisted_val:g}")
            block_lines.append(f"📈 Live GMP: +₹{ipo.gmp_inr:g} (+{ipo.gmp_percent}%){gmp_src}")
            block_lines.append(f"🎯 Est. 1-Lot Gain: <b>+₹{est_gain:,}</b>")

            sub_str = f"Q: {ipo.qib_sub or '-'} | N: {ipo.nii_sub or '-'} | R: {ipo.retail_sub or '-'}"
            if ipo.total_sub and ipo.total_sub not in ("Not Open", "0x", "-", "Pending"):
                sub_str += f" | Tot: {ipo.total_sub}"
            block_lines.append(f"📊 Sub{sub_src}: {sub_str}")

            signal = (ipo.listing_gain_signal or "").upper()
            if "STRONG" in signal:
                sig_badge = "🟢 <b>STRONG APPLY</b>"
            elif "WATCH" in signal or "MODERATE" in signal:
                sig_badge = "🟡 <b>WATCH QIB</b>"
            elif "RISK" in signal or "SKIP" in signal:
                sig_badge = "🔴 <b>RISKY / SKIP</b>"
            else:
                sig_badge = "⚪ <b>UPCOMING</b>"

            display_close = close_dt.strftime("%d/%m/%Y") if close_dt else ipo.close_date
            block_lines.append(f"🚦 {sig_badge} | 🗓 Closes: {display_close} (5 PM)")
            blocks.append("\n".join(block_lines))

        telegram_max_chars = 3900
        messages: List[str] = []
        current_chunk = "\n".join(header_lines)
        for blk in blocks:
            candidate = f"{current_chunk}\n{blk}"
            if len(candidate) + len(footer_text) > telegram_max_chars and current_chunk != "\n".join(header_lines):
                messages.append(current_chunk)
                current_chunk = blk
            else:
                current_chunk = candidate
        messages.append(f"{current_chunk}{footer_text}")

        telegram_url = f"https://api.telegram.org/bot{token}/sendMessage"
        for idx, msg_text in enumerate(messages, start=1):
            payload = {
                "chat_id": chat_id,
                "text": msg_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            resp = requests.post(telegram_url, json=payload, timeout=15)
            if resp.status_code == 200:
                logger.info("Telegram notification part %d/%d dispatched (%d chars).", idx, len(messages), len(msg_text))
            else:
                logger.warning("Telegram API returned HTTP %d on part %d/%d: %s", resp.status_code, idx, len(messages), resp.text)
    except Exception as e:
        logger.error("Failed to send Telegram notification: %s", e)


def write_atomic_json(data: IPODashboardData, output_path: str):
    tmp_path = f"{output_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data.model_dump(), f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, output_path)
    logger.info("Atomically updated %s with %d IPO records.", output_path, len(data.ipos))


def main() -> int:
    target_json_path = os.environ.get("IPO_DATA_PATH", "ipo_data.json")
    if not os.path.exists(target_json_path) and os.path.exists("ipo-listing-radar/ipo_data.json"):
        target_json_path = os.path.join("ipo-listing-radar", "ipo_data.json")

    logger.info("Starting IPO Listing Gain Radar Scraper (ipomarket.in + ipopremium.in + NSE Official)...")
    session = requests.Session()

    parsed_data = run_deterministic_extraction(session)
    if parsed_data and parsed_data.ipos:
        logger.info("Deterministic 3-layer extraction succeeded with %d Mainboard IPOs.", len(parsed_data.ipos))
    else:
        logger.warning("Deterministic extraction unavailable. Building corpus for Gemini fallback...")
        corpus_parts = []
        for url in (IPOMARKET_GMP_URL, IPOPREMIUM_URL):
            html = fetch_html_resilient(url, session)
            cleaned = clean_html_for_fallback(html)
            if cleaned:
                corpus_parts.append(f"--- SOURCE: {url} ---\n{cleaned}\n")

        nse_map, _ = extract_nse_subscription_map(session)
        if nse_map:
            corpus_parts.append(f"--- SOURCE: NSE India Official ---\n{json.dumps(nse_map)[:MAX_CORPUS_CHARS_PER_URL]}\n")

        combined_corpus = "\n".join(corpus_parts)
        logger.info("Total fallback corpus collected: %d characters across %d sources.", len(combined_corpus), len(corpus_parts))

        if not os.environ.get("GEMINI_API_KEY"):
            logger.error("Both deterministic extraction and GEMINI_API_KEY fallback unavailable.")
            return 1
        parsed_data = run_gemini_extraction(combined_corpus)

    if parsed_data and parsed_data.ipos:
        write_atomic_json(parsed_data, target_json_path)
        if os.path.exists("ipo-listing-radar") and os.path.dirname(os.path.abspath(target_json_path)) != os.path.abspath("ipo-listing-radar"):
            write_atomic_json(parsed_data, os.path.join("ipo-listing-radar", "ipo_data.json"))
        send_telegram_notification(parsed_data)
        logger.info("Scraper cycle finished successfully!")
        return 0

    logger.warning("Extraction returned empty or failed. Preserving baseline JSON.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
