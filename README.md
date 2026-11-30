# Indian Pre-Market Briefing (Cloud-Scheduled → Telegram)

Delivers your morning pre-market briefing straight to your Android phone via **Telegram** at **8:15 AM IST (Mon–Fri)**—even when your PC is turned off.

## What's Included in Every Briefing
- **GIFT Nifty & Nifty 50 Setup:** Live GIFT Nifty quote, previous Nifty 50 close, and implied opening gap.
- **US Market Close & Macro:** S&P 500, Nasdaq, Dow Jones, CBOE VIX, US 10Y Yield, DXY, Brent Crude, and USD/INR.
- **Indian ADRs:** Infosys (`INFY`), Wipro (`WIT`), HDFC Bank (`HDB`), ICICI Bank (`IBN`), Dr. Reddy's (`RDY`), and MakeMyTrip (`MMYT`).
- **Important Events Today (IST):** Medium/high-impact India & US economic calendar events (with forecasts and prior readings).

---

## 3-Minute Setup (No PC Needed Afterward)

### 1. Create Your Telegram Bot
1. Open Telegram on your phone and message **`@BotFather`**.
2. Send `/newbot`, choose a name & username, and copy the **Bot Token**.
3. Open your new bot's chat and tap **Start** (or send `/start`).
4. Message **`@userinfobot`** (or `@get_id_bot`) on Telegram to get your numeric **Chat ID**.

### 2. Push to a Private GitHub Repository
Create a private repository on GitHub and push this folder:

```bash
git init
git add .
git commit -m "Add Indian pre-market briefing automation"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```

### 3. Add GitHub Secrets & Test
1. In your GitHub repo, go to **Settings → Secrets and variables → Actions → New repository secret**.
2. Add two secrets:
   - `TELEGRAM_BOT_TOKEN` → your bot token from `@BotFather`
   - `TELEGRAM_CHAT_ID` → your numeric chat ID
3. Go to the **Actions** tab → **Indian Pre-Market Briefing** → **Run workflow** to test it right away on your phone.

From then on, it runs automatically at **8:15 AM IST, Monday–Friday** in the cloud.

---

## Test Locally Anytime

```bash
python3 pre_market_briefing.py --dry-run
```

---

## Kotak Neo Daily Trade Recap (11:00 PM IST, Mon–Fri → Telegram)

Runs in the cloud via [kotak-daily-recap.yml](.github/workflows/kotak-daily-recap.yml) at **11:00 PM IST (`17:30 UTC`)** so it captures both daytime NSE/BSE F&O trades and evening MCX Commodity trades.

Add these 5 additional secrets in GitHub **Settings → Secrets and variables → Actions** (using the same values from your `/home/vinoth/Documents/journal/.env`):
- `KOTAK_CONSUMER_KEY`
- `KOTAK_MOBILE_NUMBER`
- `KOTAK_UCC`
- `KOTAK_MPIN`
- `KOTAK_TOTP_SECRET`

### Optional: Auto-Log Trades into Your `Journal_auto` Google Sheet
1. Open your **Journal_auto** Google Sheet → **Extensions → Apps Script**.
2. Replace the default code with [apps_script_gsheet.js](apps_script_gsheet.js) and change `"CHANGE_ME_SECRET"` to a secret phrase of your choice.
3. Click **Deploy → New deployment → Web app** (*Execute as: Me*, *Who has access: Anyone*) and copy the Web App URL.
4. Add two secrets in GitHub **Settings → Secrets and variables → Actions**:
   - `GSHEET_WEBHOOK_URL` → the Web App URL
   - `GSHEET_WEBHOOK_SECRET` → the same secret phrase


