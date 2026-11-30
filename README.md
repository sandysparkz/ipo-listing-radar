# IPO Listing Gain Radar

A zero-cost, automated personal web application that monitors live Indian Mainboard IPO data (Grey Market Premium, QIB/NII/Retail subscriptions, price bands, lot sizes, and deadlines), extracts verified structured metrics using the **Gemini 2.5 Flash API (`google-genai`)**, and renders an interactive dark-mode dashboard tailored strictly for a retail investor bidding **1 lot (₹14,000–₹20,000 budget)** purely for **short-term listing gains**.

---

## Architecture Overview

```text
ipo-listing-radar/
├── scraper.py                     # Scraper (Requests + BS4 + Playwright fallback) + Gemini structured parser
├── requirements.txt               # Dependencies (requests, beautifulsoup4, google-genai, pydantic, playwright)
├── ipo_data.json                  # Atomic data store (pre-seeded with Dec 2026 active Mainboards)
├── index.html                     # Single-file dashboard (Tailwind CDN + Vanilla JS + localStorage tracker)
├── README.md                      # Complete setup & strategy documentation
└── .github/
    └── workflows/
        └── scrape.yml             # GitHub Actions cron running during IST market hours
```

1. **Backend & AI Pipeline (`scraper.py`):**
   - Fetches 10 specific watchlist URLs across IPO Watch, Chittorgarh, and InvestorGain, plus 2 dynamic calendar discovery URLs.
   - Uses desktop browser headers and BeautifulSoup to decompose `<script>`, `<style>`, `<nav>`, `<header>`, and `<footer>` elements, optimizing context token usage.
   - **Playwright Fallback:** Automatically switches to headless Chromium rendering for `investorgain.com` URLs whenever dynamic JavaScript tables are detected.
   - Passes cleaned data to `gemini-2.5-flash` using `response_schema=IPODashboardData` and `response_mime_type="application/json"` for deterministic JSON output.
   - Verifies and reconciles math formulas:
     - `min_retail_investment = upper_price * lot_size`
     - `gmp_percent = (gmp_inr / upper_price) * 100`
     - `est_1_lot_gain = gmp_inr * lot_size`
     - `est_listing_price = upper_price + gmp_inr`
   - Writes atomically to `ipo_data.json` using temp file replacement.

2. **Frontend Financial Dashboard (`index.html`):**
   - Zero build step required: runs purely on Tailwind CSS CDN and vanilla JavaScript.
   - **Top KPI Summary:** Active Mainboard count (<= ₹20k budget), highest estimated 1-lot gain, nearest 5:00 PM IST closing deadline with a **live ticking countdown timer**, and capital rotation status.
   - **Interactive Capital Rotation Tracker:** Persisted in `localStorage`. Lets you classify each IPO as `Watching`, `Applied (UPI Approved)`, `Allotted`, or `Not Allotted (Funds Unblocked)` to dynamically calculate locked vs available funds out of your ₹20,000 budget.
   - **Table & Mobile Card Views:** High-density desktop table and responsive mobile cards with color-coded badges:
     - Green (`>20% GMP` -> `STRONG APPLY`)
     - Amber (`12%-20% GMP` -> `WATCH QIB`)
     - Red (`<12% GMP` -> `RISKY / SKIP`)
     - Pulsing `CLOSES TODAY AT 5 PM` badge on closing days.
   - **Detailed Modal Drawer:** Inspect price bands, break-even prices, retail quota percentages (35% vs 10%), QIB/NII/Retail subscription multiples, and plain-English verdict rationales.

3. **Automation Workflow (`.github/workflows/scrape.yml`):**
   - Automatically executes during Indian market hours (Monday -> Friday):
     - `10:30 AM IST` (`0 5 * * 1-5` UTC)
     - `1:30 PM IST` (`0 8 * * 1-5` UTC)
     - `3:30 PM IST` (`0 10 * * 1-5` UTC)
     - `4:45 PM IST` (`15 11 * * 1-5` UTC, 15 minutes before UPI cut-off)
   - Checks out code, sets up Python 3.12, installs Chromium via Playwright, executes `scraper.py` using `${{ secrets.GEMINI_API_KEY }}`, and commits/pushes updated data back to `main`.

---

## 1-Lot Retail Listing-Gain Playbook

This dashboard is designed specifically around 3 non-negotiable retail execution rules:

1. **Rule 1: The Day 3 QIB Confirmation Rule**
   - Never apply on Day 1 or Day 2 blindly. Wait until Day 3 between `11:00 AM – 2:30 PM IST`.
   - Ensure institutional **QIB subscription exceeds 5.0x**. If qualified institutional buyers do not back the issue, retail listing gains frequently evaporate on debut.

2. **Rule 2: Cut-Off Price & 5 PM UPI Mandate**
   - Always tick **Cut-Off Price** in your broker application (Zerodha, Groww, AngelOne, etc.).
   - Approve your UPI mandate (Google Pay, PhonePe, BHIM) before `5:00 PM IST sharp` on the closing date. Unapproved mandates are disqualified immediately.

3. **Rule 3: Master Capital Rotation (₹20,000 Budget)**
   - You do not need ₹80,000 to participate in 4 concurrent IPOs.
   - Example rotation schedule:
     - **Batch 1:** Matangi Rubber (₹14,964) closes Dec 3. Allotment finalized Dec 4; unblocked funds return to your account on Dec 4 evening.
     - **Batch 2:** Rotate the unblocked ₹14,964 directly into Encube Ethicals (₹14,454, closes Dec 7).
     - **Batch 3:** Rotate further into Integris Medtech (₹14,663, closes Dec 8).

---

## Setup & Deployment Instructions

### 1. Create Repository and Push Code
```bash
git init
git add .
git commit -m "feat: initial commit of ipo listing gain radar"
git branch -M main
git remote add origin https://github.com/<your-username>/<repo-name>.git
git push -u origin main
```

### 2. Configure GitHub Secrets
1. Obtain a free Gemini API key from [Google AI Studio](https://aistudio.google.com/).
2. (Optional) Create a Telegram Bot via `@BotFather` and retrieve your chat ID via `@userinfobot` to receive automated listing-gain alerts on your phone.
3. In your GitHub repository, navigate to **Settings** -> **Secrets and variables** -> **Actions**.
4. Click **New repository secret** and add:
   - `GEMINI_API_KEY`: `<your-gemini-api-key>` (Required for AI data extraction)
   - `TELEGRAM_BOT_TOKEN`: `<your-telegram-bot-token>` (Optional, for instant mobile alerts)
   - `TELEGRAM_CHAT_ID`: `<your-telegram-chat-id>` (Optional, for instant mobile alerts)

### 3. Enable GitHub Pages
1. In your GitHub repository, navigate to **Settings** -> **Pages**.
2. Under **Build and deployment** -> **Source**, select **Deploy from a branch**.
3. Set the branch to `main` and folder to `/ (root)`.
4. Click **Save**. Your live dashboard will be accessible at:
   `https://<your-username>.github.io/<repo-name>/`

### 4. Test Automated Workflow
1. Go to the **Actions** tab in your GitHub repository.
2. Under All workflows, select **Scrape Live IPO Data**.
3. Click **Run workflow** -> **Run workflow**.
4. The workflow will scrape live data, call Gemini 2.5 Flash, verify numbers, commit `ipo_data.json`, and refresh GitHub Pages.

---

## Local Development & Testing

You can run the scraper and test the dashboard locally:

```bash
# 1. Install dependencies
pip install -r requirements.txt
playwright install chromium

# 2. Run the scraper (optional: export GEMINI_API_KEY to fetch live AI updates)
export GEMINI_API_KEY="your-key-here"
python scraper.py

# 3. Serve the dashboard locally
python3 -m http.server 8000
```

Open your browser at `http://localhost:8000` to view the dashboard with live countdown timers and capital rotation tracker.

---

## License

Apache-2.0
