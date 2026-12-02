import os
import sys
import re
import time
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Optional
import requests
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ipo_scraper")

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
    "https://ipowatch.in/upcoming-ipo-calendar-ipo-list/",
    "https://www.investorgain.com/report/live-ipo-gmp/331/",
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

def extract_relevant_text(cleaned_text: str, max_chars: int = 5000) -> str:
    if len(cleaned_text) <= max_chars:
        return cleaned_text

    head_limit = 3000
    parts = [cleaned_text[:head_limit]]
    used_ranges = [(0, head_limit)]
    markers = ("Day-wise GMP Trend", "Subscription Status", "IPO Subscription Details", "Live Subscription")

    for marker in markers:
        pos = cleaned_text.find(marker, head_limit - 200)
        if pos == -1:
            continue
        start = max(head_limit, pos)
        end = min(len(cleaned_text), start + 1400)
        if any(s <= start < e for s, e in used_ranges):
            continue
        used_ranges.append((start, end))
        parts.append(cleaned_text[start:end])

    combined = "\n...\n".join(parts)
    return combined[:max_chars]

def fetch_and_clean_url(url: str, session: requests.Session) -> str:
    html = ""
    try:
        resp = session.get(url, headers=HEADERS, timeout=12)
        if resp.status_code == 200:
            html = resp.text
        else:
            logger.warning("HTTP %d for URL: %s", resp.status_code, url)
    except Exception as e:
        logger.warning("Requests fetch error for %s: %s", url, e)

    is_investorgain = "investorgain.com" in url
    has_gmp_table = "table" in html.lower() and ("gmp" in html.lower() or "profit" in html.lower())

    if is_investorgain and not has_gmp_table:
        pw_html = fetch_with_playwright(url)
        if pw_html:
            html = pw_html

    if not html:
        return ""

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "svg", "iframe", "meta"]):
        tag.decompose()

    lines = []
    for s in soup.stripped_strings:
        cleaned_line = s.strip()
        if len(cleaned_line) > 1 and not cleaned_line.startswith(("http://", "https://")):
            lines.append(cleaned_line)

    cleaned_text = extract_relevant_text("\n".join(lines), max_chars=5000)

    logger.info("Cleaned %s -> %d chars", url, len(cleaned_text))
    return cleaned_text

def get_current_ist_timestamp() -> str:
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    now = datetime.now(ist_tz)
    return now.strftime("%d %b %Y, %I:%M %p IST")

def parse_iso_date(date_str: str):
    try:
        return datetime.strptime((date_str or "").strip(), "%Y-%m-%d").date()
    except Exception:
        return None

def recalculate_math_and_signals(ipos: List[IPORecord]) -> List[IPORecord]:
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    today_ist = datetime.now(ist_tz).date()
    validated = []
    for item in ipos:
        open_dt = parse_iso_date(item.open_date)
        close_dt = parse_iso_date(item.close_date)
        listing_dt = parse_iso_date(item.listing_date)
        if open_dt and close_dt:
            if today_ist < open_dt:
                item.status = "Upcoming"
            elif open_dt <= today_ist <= close_dt:
                item.status = "Open"
            elif listing_dt and today_ist >= listing_dt:
                item.status = "Listed"
            else:
                item.status = "Closed"

        if item.upper_price > 0 and item.lot_size > 0:
            item.min_retail_investment = round(item.upper_price * item.lot_size, 2)
            item.gmp_percent = round((item.gmp_inr / item.upper_price) * 100.0, 2)
            item.est_1_lot_gain = round(item.gmp_inr * item.lot_size, 2)
            item.est_listing_price = round(item.upper_price + item.gmp_inr, 2)

        if item.status.lower() == "upcoming" and item.gmp_percent < 5.0 and item.gmp_inr == 0:
            item.listing_gain_signal = "UPCOMING"
        elif item.gmp_percent >= 20.0:
            item.listing_gain_signal = "STRONG APPLY"
        elif 12.0 <= item.gmp_percent < 20.0:
            item.listing_gain_signal = "MODERATE / WATCH QIB"
        else:
            item.listing_gain_signal = "RISKY / SKIP"

        validated.append(item)
    return validated

def run_gemini_extraction(corpus: str) -> Optional[IPODashboardData]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY environment variable is not set.")
        return None

    try:
        from google import genai
        from google.genai import types

        ist_tz = timezone(timedelta(hours=5, minutes=30))
        today_ist_str = datetime.now(ist_tz).strftime("%Y-%m-%d (%d %b %Y)")

        client = genai.Client(http_options=types.HttpOptions(timeout=60000))
        prompt = (
            "You are an expert Indian stock market IPO analyst specializing in retail Mainboard IPO listing gains.\n"
            f"Today's Date (IST): {today_ist_str}\n"
            "Analyze the scraped web pages below from IPO Watch, Chittorgarh, and InvestorGain.\n\n"
            "Instructions:\n"
            "1. Extract all active, upcoming, and recently closed Mainboard IPOs (e.g. Matangi Rubber, Monomark Engineering, "
            "Encube Ethicals, Integris Medtech, and any other Mainboard IPOs found in the discovery pages).\n"
            "2. Note: Flag or segment SME IPOs as 'SME' and Mainboard IPOs as 'Mainboard'. Our focus is Mainboard issues.\n"
            "3. Determine 'status' strictly against Today's Date (IST): 'Open' if open_date <= Today <= close_date, "
            "'Upcoming' if Today < open_date, 'Closed' if close_date < Today < listing_date, 'Listed' if Today >= listing_date.\n"
            "4. Cross-verify conflicting figures across sources (IPO Watch vs Chittorgarh vs InvestorGain). Use the latest GMP, "
            "official price band, and live QIB/NII/Retail/Total subscription multiples from the Subscription Status tables.\n"
            "5. Calculate exact figures:\n"
            "   - upper_price: top end of price band\n"
            "   - min_retail_investment: upper_price * lot_size\n"
            "   - gmp_percent: (gmp_inr / upper_price) * 100\n"
            "   - est_1_lot_gain: gmp_inr * lot_size\n"
            "   - est_listing_price: upper_price + gmp_inr\n"
            "6. Assign listing_gain_signal strictly for a retail investor bidding 1 lot (budget ₹14,000-₹20,000):\n"
            "   - 'STRONG APPLY': GMP >= 20% with healthy retail allocation (>=35%) or strong QIB demand (>5x).\n"
            "   - 'MODERATE / WATCH QIB': GMP between 12% and 20%; advise waiting for Day 3 QIB confirmation.\n"
            "   - 'RISKY / SKIP': GMP < 12%, low/negative premium, or high risk / tiny 10% retail quota.\n"
            "   - 'UPCOMING': Issue opens in the future, early GMP or TBA.\n"
            "7. Provide a razor-sharp, 1-sentence verdict_reason explaining the decision for a 1-lot listing-gain bidder.\n\n"
            "Scraped Content Data:\n"
            f"{corpus}"
        )

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=IPODashboardData,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level="low"),
        )

        # 4-Attempt retry loop with backoff and fast model fallback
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
                    "Attempt %d/%d: Sending %d chars to %s for structured extraction...",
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
                logger.info("Extraction succeeded on attempt %d with %s!", attempt, current_model)
                return dashboard_data

            except Exception as e:
                err_msg = str(e)
                logger.warning("Attempt %d/%d failed with error on %s: %s", attempt, max_retries, current_model, err_msg)
                if attempt < max_retries:
                    delay = retry_delays[attempt - 1]
                    logger.info("Waiting %d seconds before retry (handling temporary 503 / 429 spike)...", delay)
                    time.sleep(delay)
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

        ist_tz = timezone(timedelta(hours=5, minutes=30))
        today_ist = datetime.now(ist_tz).date()
        max_date = today_ist + timedelta(days=14)

        qualifying = []
        for ipo in data.ipos:
            if ipo.segment.lower() != "mainboard":
                continue
            if (ipo.min_retail_investment or 0) > 20000 or (ipo.min_retail_investment or 0) <= 0:
                continue
            if ipo.status.lower() not in ["open", "upcoming"]:
                continue

            try:
                close_dt = datetime.strptime(ipo.close_date, "%Y-%m-%d").date()
                if close_dt < today_ist:
                    continue
                if close_dt > max_date and ipo.status.lower() != "open":
                    continue
            except Exception:
                pass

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
            closes_today = False
            try:
                close_dt = datetime.strptime(ipo.close_date, "%Y-%m-%d").date()
                closes_today = (close_dt == today_ist)
            except Exception:
                pass

            lines.append("━━━━━━━━━━━━━━━━━━━━")
            lines.append(f"<b>{ipo.name}</b> [{ipo.segment}]")
            if closes_today:
                lines.append("🚨 <b>CLOSES TODAY AT 5:00 PM IST</b>")

            min_inv = round(ipo.min_retail_investment or 0)
            est_gain = round(ipo.est_1_lot_gain or 0)
            lines.append(f"💰 1-Lot Cost: ₹{min_inv:,} ({ipo.lot_size} sh @ ₹{ipo.upper_price})")
            lines.append(f"📈 Live GMP: +₹{ipo.gmp_inr} (+{ipo.gmp_percent}%)")
            lines.append(f"🎯 Est. 1-Lot Gain: <b>+₹{est_gain:,}</b>")
            lines.append(f"📊 Sub: Q: {ipo.qib_sub or '-'} | N: {ipo.nii_sub or '-'} | R: {ipo.retail_sub or '-'}")

            signal = (ipo.listing_gain_signal or '').upper()
            if "STRONG" in signal:
                sig_badge = "🟢 <b>STRONG APPLY</b>"
            elif "WATCH" in signal or "MODERATE" in signal:
                sig_badge = "🟡 <b>WATCH QIB</b>"
            elif "RISK" in signal or "SKIP" in signal:
                sig_badge = "🔴 <b>RISKY / SKIP</b>"
            else:
                sig_badge = "⚪ <b>UPCOMING</b>"

            lines.append(f"🚦 Signal: {sig_badge}")
            display_close = ipo.close_date
            try:
                dt_obj = datetime.strptime(ipo.close_date, "%Y-%m-%d")
                display_close = dt_obj.strftime("%d/%m/%Y")
            except Exception:
                pass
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

def main():
    target_json_path = os.environ.get("IPO_DATA_PATH", "ipo_data.json")
    if not os.path.exists(target_json_path) and os.path.exists("ipo-listing-radar/ipo_data.json"):
        target_json_path = "ipo_data.json"

    logger.info("Starting IPO Listing Gain Radar Scraper...")
    all_urls = WATCHLIST_URLS + DISCOVERY_URLS
    session = requests.Session()

    corpus_parts = []
    for url in all_urls:
        content = fetch_and_clean_url(url, session)
        if content:
            corpus_parts.append(f"--- SOURCE: {url} ---\n{content}\n")

    combined_corpus = "\n".join(corpus_parts)
    logger.info("Total cleaned corpus collected: %d characters across %d sources.", len(combined_corpus), len(corpus_parts))

    if not os.environ.get("GEMINI_API_KEY"):
        logger.warning(
            "GEMINI_API_KEY is not set. Scraper gathered data successfully, but cannot call Gemini API. "
            "Keeping existing %s intact.", target_json_path
        )
        return 0

    parsed_data = run_gemini_extraction(combined_corpus)
    if parsed_data and parsed_data.ipos:
        write_atomic_json(parsed_data, target_json_path)
        if os.path.exists("ipo-listing-radar"):
            write_atomic_json(parsed_data, os.path.join("ipo-listing-radar", "ipo_data.json"))
        send_telegram_notification(parsed_data)
        logger.info("Scraper cycle finished successfully!")
        return 0
    else:
        logger.warning("Gemini extraction returned empty or failed. Preserving baseline JSON.")
        return 1

if __name__ == "__main__":
    sys.exit(main())
