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

IPOWATCH_CALENDAR_URL = "https://ipowatch.in/upcoming-ipo-calendar-ipo-list/"
INVESTORGAIN_LIVE_GMP_URL = "https://www.investorgain.com/report/live-ipo-gmp/331/"

WATCHLIST_URLS = [
    "https://ipowatch.in/matangi-rubber-ipo-details/",
    "https://ipowatch.in/monomark-engineering-ipo-details/",
    "https://ipowatch.in/encube-ethicals-ipo-details/",
    "https://ipowatch.in/integris-medtech-ipo-details/",
    "https://www.chittorgarh.com/ipo/encube-ethicals-ipo/3211/",
    "https://www.investorgain.com/gmp/encube-ethicals-ipo-gmp/2365/",
    "https://www.chittorgarh.com/ipo/monomark-engineering-ipo/2972/",
    "https://www.investorgain.com/gmp/monomark-engineering-ipo-gmp/2232/",
    "https://www.chittorgarh.com/ipo/matangi-rubber-ipo/3136/",
    "https://www.investorgain.com/gmp/matangi-rubber-ipo-gmp/2290/",
]

DISCOVERY_URLS = [
    IPOWATCH_CALENDAR_URL,
    INVESTORGAIN_LIVE_GMP_URL,
]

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
GEMINI_TIMEOUT_MS = 60000
MAX_CORPUS_CHARS_PER_URL = 5000
CORPUS_HEAD_CHARS = 3000
CORPUS_SECTION_CHARS = 1400


class IPORecord(BaseModel):
    name: str = Field(description="Official company name of the IPO")
    segment: str = Field(description="Segment: 'Mainboard' or 'SME'")
    status: str = Field(description="Current status: 'Open', 'Upcoming', 'Closed', or 'Listed'")
    open_date: str = Field(description="Opening date in YYYY-MM-DD format")
    close_date: str = Field(description="Closing date in YYYY-MM-DD format (UPI mandate cut-off is 17:00 IST)")
    allotment_date: str = Field(description="Basis of allotment date in YYYY-MM-DD or display format")
    listing_date: str = Field(description="Expected listing date in YYYY-MM-DD or display format")
    price_band: str = Field(description="Price band string, e.g. '₹60 - ₹65'")
    upper_price: float = Field(description="Upper cut-off price in INR")
    lot_size: int = Field(description="Number of shares in 1 retail lot")
    min_retail_investment: float = Field(description="1-lot investment amount in INR (upper_price * lot_size)")
    gmp_inr: float = Field(description="Current Grey Market Premium per share in INR")
    gmp_percent: float = Field(description="GMP percentage relative to upper_price: (gmp_inr / upper_price) * 100")
    est_1_lot_gain: float = Field(description="Estimated listing gain for 1 lot in INR: gmp_inr * lot_size")
    est_listing_price: float = Field(description="Estimated listing price: upper_price + gmp_inr")
    qib_sub: str = Field(description="QIB subscription times, e.g. '14.2x' or 'Not Open'")
    nii_sub: str = Field(description="NII/HNI subscription times, e.g. '4.5x' or 'Not Open'")
    retail_sub: str = Field(description="Retail subscription times, e.g. '2.8x' or 'Not Open'")
    total_sub: str = Field(description="Total subscription times, e.g. '6.1x' or 'Not Open'")
    retail_quota: str = Field(description="Retail quota percentage, e.g. '35%' or '10%'")
    listing_gain_signal: str = Field(description="Decision signal: 'STRONG APPLY', 'MODERATE / WATCH QIB', 'RISKY / SKIP', or 'UPCOMING'")
    verdict_reason: str = Field(description="Concise 1-sentence decision rationale strictly tailored for a 1-lot listing-gain bidder")


class IPODashboardData(BaseModel):
    last_updated_ist: str = Field(description="Formatted IST timestamp of the data refresh")
    ipos: List[IPORecord] = Field(description="List of Mainboard and SME IPO records")


class HTMLTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables: List[List[List[str]]] = []
        self._cur_table: Optional[List[List[str]]] = None
        self._cur_row: Optional[List[str]] = None
        self._cur_cell: Optional[List[str]] = None
        self._table_depth = 0

    def handle_starttag(self, tag: str, attrs):
        if tag == "table":
            self._table_depth += 1
            if self._table_depth == 1:
                self._cur_table = []
        elif tag == "tr" and self._table_depth == 1 and self._cur_table is not None:
            self._cur_row = []
        elif tag in ("td", "th") and self._table_depth == 1 and self._cur_row is not None:
            self._cur_cell = []

    def handle_endtag(self, tag: str):
        if tag in ("td", "th") and self._table_depth == 1 and self._cur_cell is not None and self._cur_row is not None:
            cell_text = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
            self._cur_row.append(cell_text)
            self._cur_cell = None
        elif tag == "tr" and self._table_depth == 1 and self._cur_row is not None and self._cur_table is not None:
            if any(self._cur_row):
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


def parse_html_tables(html: str) -> List[List[List[str]]]:
    parser = HTMLTableParser()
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


def normalize_date_str(raw_val: Optional[str]) -> str:
    if not raw_val:
        return "TBA"
    cleaned = raw_val.strip()
    if not cleaned or cleaned.upper() in ("TBA", "NA", "N/A", "-"):
        return "TBA"

    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})", cleaned)
    if iso_match:
        return iso_match.group(1)

    for fmt in ("%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    return cleaned


def parse_first_float(val: Optional[str]) -> float:
    if not val:
        return 0.0
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", str(val).replace(",", ""))
    return float(m.group(1)) if m else 0.0


def parse_first_int(val: Optional[str]) -> int:
    if not val:
        return 0
    m = re.search(r"(\d+)", str(val).replace(",", ""))
    return int(m.group(1)) if m else 0


def parse_sub_multiple(sub_str: Optional[str]) -> Optional[float]:
    if not sub_str:
        return None
    s = sub_str.strip().lower()
    if s in ("not open", "tba", "pending", "-", ""):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*x?", s)
    return float(m.group(1)) if m else None


def normalize_ipo_key(name: str) -> str:
    lowered = re.sub(r"\([^)]*\)", " ", (name or "").lower())
    lowered = re.sub(r"\b(ipo|india|limited|ltd|nse|sme|bse|mainboard)\b", " ", lowered)
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered).strip()
    return lowered.rstrip("s") if len(lowered) > 6 else lowered


def fetch_with_playwright(url: str) -> Optional[str]:
    try:
        from playwright.sync_api import sync_playwright
        logger.info("Using Playwright fallback for dynamic table: %s", url)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(user_agent=HEADERS["User-Agent"])
            page.goto(url, wait_until="networkidle", timeout=25000)
            page.wait_for_timeout(2000)
            html = page.content()
            browser.close()
            return html
    except ImportError:
        logger.warning("Playwright not installed in environment; skipping Playwright fallback for %s", url)
        return None
    except Exception as e:
        logger.error("Playwright fetch failed for %s: %s", url, e)
        return None


def fetch_html_resilient(url: str, session: requests.Session, use_playwright_for_ig: bool = True) -> str:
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

    is_investorgain = "investorgain.com" in url
    has_gmp_table = "table" in html.lower() and ("gmp" in html.lower() or "profit" in html.lower())
    if is_investorgain and use_playwright_for_ig and not has_gmp_table:
        pw_html = fetch_with_playwright(url)
        if pw_html:
            html = pw_html

    return html


def extract_ipowatch_calendar_items(html: str) -> List[dict]:
    if not html:
        return []
    unescaped = html.replace('\\"', '"')
    arrays = re.findall(r'\[\{"id":\d+,"slug":.*?\]', unescaped)
    by_slug: Dict[str, dict] = {}
    for arr_str in arrays:
        try:
            parsed = json.loads(arr_str)
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and item.get("slug") and item.get("type") == "Mainboard":
                        by_slug[item["slug"]] = item
        except Exception:
            continue
    return list(by_slug.values())


def extract_investorgain_gmp_map(html: str) -> Dict[str, dict]:
    if not html:
        return {}
    gmp_map: Dict[str, dict] = {}
    for rows in parse_html_tables(html):
        if len(rows) < 2:
            continue
        hdr = " ".join(rows[0]).lower()
        if "name" not in hdr or "gmp" not in hdr:
            continue
        for row in rows[1:]:
            if len(row) < 7:
                continue
            raw_name = row[0]
            if "sme" in raw_name.lower():
                continue
            clean_name = re.sub(r"\s+(IPO\s*[UOCL]?|[UOCL])$", "", raw_name.strip(), flags=re.IGNORECASE).strip()
            key = normalize_ipo_key(clean_name)
            gmp_cell = row[1]
            gmp_val = 0.0 if "--" in gmp_cell.split("(")[0] else parse_first_float(gmp_cell)
            total_sub_raw = row[3].strip()
            upper_price = parse_first_float(row[4])
            lot_size = parse_first_int(row[6])
            gmp_map[key] = {
                "gmp_inr": gmp_val,
                "upper_price": upper_price,
                "lot_size": lot_size,
                "total_sub": total_sub_raw if "x" in total_sub_raw.lower() else "",
            }
    return gmp_map


def lookup_investorgain_entry(name: str, ig_map: Dict[str, dict]) -> Optional[dict]:
    key = normalize_ipo_key(name)
    if key in ig_map:
        return ig_map[key]
    for ig_key, val in ig_map.items():
        if key and ig_key and (key in ig_key or ig_key in key):
            return val
    return None


def extract_ipowatch_detail_metrics(html: str) -> dict:
    metrics: dict = {
        "retail_quota": None,
        "gmp_inr": None,
        "qib_sub": None,
        "nii_sub": None,
        "retail_sub": None,
        "total_sub": None,
        "listing_date": None,
    }
    if not html:
        return metrics

    for rows in parse_html_tables(html):
        if not rows:
            continue
        hdr = " ".join(rows[0]).lower()

        for row in rows:
            if len(row) >= 2:
                label = row[0].lower()
                if "retail portion" in label and "%" in row[1]:
                    metrics["retail_quota"] = row[1].strip()
                elif "listing date" in label and not metrics["listing_date"]:
                    norm_ld = normalize_date_str(row[1])
                    if norm_ld != "TBA":
                        metrics["listing_date"] = norm_ld

        if "date" in hdr and "gmp" in hdr and len(rows) > 1:
            gmp_cell = rows[1][1]
            if gmp_cell and "--" not in gmp_cell:
                metrics["gmp_inr"] = parse_first_float(gmp_cell)

        if "category" in hdr and "subscription" in hdr:
            for row in rows[1:]:
                if len(row) < 2:
                    continue
                cat = row[0].strip().lower()
                val = row[1].strip()
                if "x" not in val.lower():
                    continue
                if cat.startswith("qib"):
                    metrics["qib_sub"] = val
                elif cat.startswith("nii"):
                    metrics["nii_sub"] = val
                elif cat.startswith("retail"):
                    metrics["retail_sub"] = val
                elif cat.startswith("total"):
                    metrics["total_sub"] = val

    return metrics


def load_baseline_map(target_json_path: str) -> Dict[str, dict]:
    if not os.path.exists(target_json_path):
        return {}
    try:
        with open(target_json_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return {normalize_ipo_key(item.get("name", "")): item for item in payload.get("ipos", []) if item.get("name")}
    except Exception:
        return {}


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
        return f"Issue opens on {item.open_date} with no active GMP yet; wait for grey market cues."

    if item.listing_gain_signal == "STRONG APPLY":
        if qib_val is not None and qib_val >= MIN_QIB_CONFIRMATION_X:
            return f"Strong QIB demand ({item.qib_sub}) and +{item.gmp_percent:.1f}% GMP with {quota_note} support a 1-lot apply."
        return f"Strong +{item.gmp_percent:.1f}% GMP paired with {quota_note} offers solid listing-gain upside."

    if item.listing_gain_signal == "MODERATE / WATCH QIB":
        if item.status == "Open" and qib_val is not None:
            return f"GMP is +{item.gmp_percent:.1f}% with {quota_note}; QIB is at {item.qib_sub} so confirm >5x institutional demand before applying."
        return f"Moderate +{item.gmp_percent:.1f}% GMP with {quota_note}; wait for Day 3 QIB confirmation (>5x) before bidding."

    if quota_pct > 0 and quota_pct < LOW_RETAIL_QUOTA_PCT:
        return f"Low +{item.gmp_percent:.1f}% GMP combined with a small {item.retail_quota} retail quota makes allotment odds and upside unattractive."
    return f"Weak +{item.gmp_percent:.1f}% GMP falls below the 12% listing-gain safety buffer for a 1-lot retail application."


def recalculate_math_and_signals(ipos: List[IPORecord]) -> List[IPORecord]:
    today_ist = get_current_ist_date()
    validated: List[IPORecord] = []
    for item in ipos:
        item.status = compute_date_status(
            item.open_date, item.close_date, item.listing_date, item.status, today_ist
        )

        if item.upper_price > 0 and item.lot_size > 0:
            item.min_retail_investment = round(item.upper_price * item.lot_size, 2)
            item.gmp_percent = round((item.gmp_inr / item.upper_price) * 100.0, 2)
            item.est_1_lot_gain = round(item.gmp_inr * item.lot_size, 2)
            item.est_listing_price = round(item.upper_price + item.gmp_inr, 2)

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


def run_deterministic_extraction(baseline_path: str, session: requests.Session) -> Optional[IPODashboardData]:
    cal_html = fetch_html_resilient(IPOWATCH_CALENDAR_URL, session, use_playwright_for_ig=False)
    cal_items = extract_ipowatch_calendar_items(cal_html)
    if not cal_items:
        logger.warning("Deterministic calendar extraction returned 0 items from %s.", IPOWATCH_CALENDAR_URL)
        return None

    ig_html = fetch_html_resilient(INVESTORGAIN_LIVE_GMP_URL, session, use_playwright_for_ig=True)
    ig_map = extract_investorgain_gmp_map(ig_html)
    baseline_map = load_baseline_map(baseline_path)
    today_ist = get_current_ist_date()
    history_cutoff = today_ist - timedelta(days=RECENT_HISTORY_DAYS)
    horizon_cutoff = today_ist + timedelta(days=UPCOMING_HORIZON_DAYS)

    records: List[IPORecord] = []
    for raw in cal_items:
        name = (raw.get("name") or "").strip()
        slug = (raw.get("slug") or "").strip()
        if not name or not slug:
            continue

        open_date = normalize_date_str(raw.get("openDate"))
        close_date = normalize_date_str(raw.get("closeDate"))
        allotment_date = normalize_date_str(raw.get("allotmentDate"))
        listing_date = normalize_date_str(raw.get("listingDate"))
        status = compute_date_status(open_date, close_date, listing_date, raw.get("issueStatus", "Upcoming"), today_ist)

        close_dt = parse_iso_date(close_date)
        open_dt = parse_iso_date(open_date)
        if close_dt and close_dt < history_cutoff and status in ("Closed", "Listed"):
            continue
        if status == "Upcoming" and open_dt and open_dt > horizon_cutoff:
            continue
        if open_date == "TBA" and float(raw.get("issuePrice") or 0) <= 0:
            continue

        upper_price = float(raw.get("issuePrice") or 0.0)
        lot_size = parse_first_int(str(raw.get("lotSize") or ""))
        price_band = (raw.get("priceBand") or "").strip() or (f"₹{upper_price:.2f}" if upper_price > 0 else "TBA")
        gmp_inr = float(raw.get("gmp") or 0.0)
        cal_sub = raw.get("subscription")
        total_sub = f"{float(cal_sub):.2f}x".rstrip("0").rstrip(".") + "x" if cal_sub and float(cal_sub) > 0 else ("Not Open" if status == "Upcoming" else "0x")
        if total_sub.endswith("xx"):
            total_sub = total_sub[:-1]

        ig_entry = lookup_investorgain_entry(name, ig_map)
        if ig_entry:
            if upper_price <= 0 and ig_entry["upper_price"] > 0:
                upper_price = ig_entry["upper_price"]
                price_band = f"₹{upper_price:.2f}"
            if lot_size <= 0 and ig_entry["lot_size"] > 0:
                lot_size = ig_entry["lot_size"]
            if gmp_inr == 0 and ig_entry["gmp_inr"] > 0:
                gmp_inr = ig_entry["gmp_inr"]

        if upper_price <= 0 or lot_size <= 0:
            continue

        prev = baseline_map.get(normalize_ipo_key(name), {})
        retail_quota = prev.get("retail_quota") or "35%"
        qib_sub = "Not Open" if status == "Upcoming" else (prev.get("qib_sub") or "0x")
        nii_sub = "Not Open" if status == "Upcoming" else (prev.get("nii_sub") or "0x")
        retail_sub = "Not Open" if status == "Upcoming" else (prev.get("retail_sub") or "0x")

        detail_url = f"https://ipowatch.in/{slug}/"
        time.sleep(REQUEST_PACING_SECONDS)
        detail_html = fetch_html_resilient(detail_url, session, use_playwright_for_ig=False)
        detail_metrics = extract_ipowatch_detail_metrics(detail_html)

        if detail_metrics["retail_quota"]:
            retail_quota = detail_metrics["retail_quota"]
        if detail_metrics["listing_date"]:
            listing_date = detail_metrics["listing_date"]
        if detail_metrics["gmp_inr"] is not None and (detail_metrics["gmp_inr"] > 0 or gmp_inr == 0):
            gmp_inr = detail_metrics["gmp_inr"]
        if detail_metrics["qib_sub"]:
            qib_sub = detail_metrics["qib_sub"]
        if detail_metrics["nii_sub"]:
            nii_sub = detail_metrics["nii_sub"]
        if detail_metrics["retail_sub"]:
            retail_sub = detail_metrics["retail_sub"]
        if detail_metrics["total_sub"]:
            total_sub = detail_metrics["total_sub"]

        if status == "Upcoming":
            qib_sub = "Not Open"
            nii_sub = "Not Open"
            retail_sub = "Not Open"
            total_sub = "Not Open"

        records.append(IPORecord(
            name=name,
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
            qib_sub=qib_sub,
            nii_sub=nii_sub,
            retail_sub=retail_sub,
            total_sub=total_sub,
            retail_quota=retail_quota,
            listing_gain_signal="UPCOMING",
            verdict_reason="",
        ))

    if not records:
        return None

    status_rank = {"Open": 0, "Upcoming": 1, "Closed": 2, "Listed": 3}
    records.sort(key=lambda r: (status_rank.get(r.status, 4), r.close_date, r.open_date))
    records = recalculate_math_and_signals(records)
    return IPODashboardData(last_updated_ist=get_current_ist_timestamp(), ipos=records)


def extract_relevant_text(cleaned_text: str, max_chars: int = MAX_CORPUS_CHARS_PER_URL) -> str:
    if len(cleaned_text) <= max_chars:
        return cleaned_text

    parts = [cleaned_text[:CORPUS_HEAD_CHARS]]
    used_ranges: List[Tuple[int, int]] = [(0, CORPUS_HEAD_CHARS)]
    markers = ("Day-wise GMP Trend", "Subscription Status", "IPO Subscription Details", "Live Subscription")

    for marker in markers:
        pos = cleaned_text.find(marker, CORPUS_HEAD_CHARS - 200)
        if pos == -1:
            continue
        start = max(CORPUS_HEAD_CHARS, pos)
        end = min(len(cleaned_text), start + CORPUS_SECTION_CHARS)
        if any(s <= start < e for s, e in used_ranges):
            continue
        used_ranges.append((start, end))
        parts.append(cleaned_text[start:end])

    combined = "\n...\n".join(parts)
    return combined[:max_chars]


def fetch_and_clean_url(url: str, session: requests.Session) -> str:
    html = fetch_html_resilient(url, session, use_playwright_for_ig=True)
    if not html:
        return ""

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg", "iframe", "meta"]):
        tag.decompose()

    lines = []
    for s in soup.stripped_strings:
        cleaned_line = s.strip()
        if len(cleaned_line) > 1 and not cleaned_line.startswith(("http://", "https://")):
            lines.append(cleaned_line)

    cleaned_text = extract_relevant_text("\n".join(lines), max_chars=MAX_CORPUS_CHARS_PER_URL)
    logger.info("Cleaned %s -> %d chars", url, len(cleaned_text))
    return cleaned_text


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
            "Analyze the scraped web pages below from IPO Watch, Chittorgarh, and InvestorGain.\n\n"
            "Instructions:\n"
            "1. Extract all active, upcoming, and recently closed Mainboard IPOs.\n"
            "2. Flag or segment SME IPOs as 'SME' and Mainboard IPOs as 'Mainboard'. Our focus is Mainboard issues.\n"
            "3. Determine 'status' strictly against Today's Date (IST): 'Open' if open_date <= Today <= close_date.\n"
            "4. Cross-verify conflicting figures across sources; extract live QIB/NII/Retail/Total multiples.\n"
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
            "gemini-3.5-flash-lite",
            "gemini-3.6-flash",
            "gemini-3.8-flash",
        ]
        retry_delays = [10, 15, 20, 0]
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

        lines = [
            "<b>🚀 IPO Listing Gain Radar Update</b>",
            f"📅 <i>{data.last_updated_ist}</i>",
            '🔗 <a href="https://sandysparkz.github.io/ipo-listing-radar/">View Live Radar Dashboard</a>\n',
        ]

        for ipo in qualifying:
            close_dt = parse_iso_date(ipo.close_date)
            closes_today = (close_dt == today_ist) if close_dt else False

            lines.append("━━━━━━━━━━━━━━━━━━━━")
            lines.append(f"<b>{ipo.name}</b> [{ipo.segment} • {ipo.status}]")
            if closes_today:
                lines.append("🚨 <b>CLOSES TODAY AT 5:00 PM IST</b>")

            min_inv = round(ipo.min_retail_investment or 0)
            est_gain = round(ipo.est_1_lot_gain or 0)
            lines.append(f"💰 1-Lot Cost: ₹{min_inv:,} ({ipo.lot_size} sh @ ₹{ipo.upper_price})")
            lines.append(f"📈 Live GMP: +₹{ipo.gmp_inr} (+{ipo.gmp_percent}%)")
            lines.append(f"🎯 Est. 1-Lot Gain: <b>+₹{est_gain:,}</b>")

            sub_str = f"Q: {ipo.qib_sub or '-'} | N: {ipo.nii_sub or '-'} | R: {ipo.retail_sub or '-'}"
            if ipo.total_sub and ipo.total_sub not in ("Not Open", "0x", "-"):
                sub_str += f" (Tot: {ipo.total_sub})"
            lines.append(f"📊 Sub: {sub_str}")

            signal = (ipo.listing_gain_signal or "").upper()
            if "STRONG" in signal:
                sig_badge = "🟢 <b>STRONG APPLY</b>"
            elif "WATCH" in signal or "MODERATE" in signal:
                sig_badge = "🟡 <b>WATCH QIB</b>"
            elif "RISK" in signal or "SKIP" in signal:
                sig_badge = "🔴 <b>RISKY / SKIP</b>"
            else:
                sig_badge = "⚪ <b>UPCOMING</b>"

            lines.append(f"🚦 Signal: {sig_badge}")
            display_close = close_dt.strftime("%d/%m/%Y") if close_dt else ipo.close_date
            lines.append(f"🗓 Closes: {display_close} (5:00 PM Cut-Off)")

        lines.append("\n<i>Automated alert via Personal Listing Gain Radar</i>")
        message_text = "\n".join(lines)

        telegram_url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": message_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        resp = requests.post(telegram_url, json=payload, timeout=15)
        if resp.status_code == 200:
            logger.info("Telegram notification dispatched successfully to chat %s.", chat_id)
        else:
            logger.warning("Telegram API returned HTTP %d: %s", resp.status_code, resp.text)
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
        target_json_path = "ipo_data.json"

    logger.info("Starting IPO Listing Gain Radar Scraper (Deterministic + AI Fallback)...")
    session = requests.Session()

    parsed_data = run_deterministic_extraction(target_json_path, session)
    if parsed_data and parsed_data.ipos:
        logger.info("Deterministic extraction succeeded with %d verified Mainboard IPOs.", len(parsed_data.ipos))
    else:
        logger.warning("Deterministic extraction unavailable. Falling back to Gemini structured extraction...")
        all_urls = WATCHLIST_URLS + DISCOVERY_URLS
        corpus_parts = []
        for url in all_urls:
            content = fetch_and_clean_url(url, session)
            if content:
                corpus_parts.append(f"--- SOURCE: {url} ---\n{content}\n")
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
