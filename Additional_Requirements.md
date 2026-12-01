# Additional Requirements & Operations Runbook (`Option-Bot`)

This document provides step-by-step instructions to **host the bot on Oracle Cloud Infrastructure (OCI) Free Tier**, **configure, start, stop, monitor, and edit it safely**, and perform **one-time + daily Zerodha Kite Connect setup** so the bot operates seamlessly and places live orders in compliance with SEBI's Static IP mandate.

---

## Part 1: Oracle Cloud (OCI) Free Tier Hosting & Setup

### 1.1 Provision an Always Free VM
1. Log in to the **[Oracle Cloud Console](https://cloud.oracle.com/)**.
2. Confirm you are in your **Home Region** *(check top-right region selector; `ap-mumbai-1` gives lowest latency ~5–20 ms to NSE/BSE if Mumbai is your home region, though any OCI home region works)*.
3. Navigate to **Compute → Instances → Create Instance**:
   - **Name:** `option-bot-vm`
   - **Image:** Ubuntu `22.04 LTS` or `24.04 LTS` (Canonical Ubuntu)
   - **Shape (Always Free-eligible):**
     - `VM.Standard.E2.1.Micro` (1 OCPU, 1 GB RAM, AMD) — sufficient for Python + polling/WebSocket, **or**
     - `VM.Standard.A1.Flex` (Ampere ARM, e.g., 1–2 OCPUs, 6–12 GB RAM — Always Free up to 3,000 OCPU hours & 18,000 GB hours/month).
   - **Networking:** Keep default VCN/public subnet.
   - **Add SSH Keys:** Upload your `.pub` SSH key or download the generated private key (`ssh-key-*.key`).
4. Click **Create** and wait until status turns **RUNNING**.

### 1.2 Assign a Free Permanent Static (Reserved) Public IPv4
By default, OCI gives your VM an **Ephemeral** public IP that can change if the VM stops or restarts. Zerodha's SEBI Static IP rule requires a **permanent** IP.

1. In OCI Console, go to **Networking → IP Management → Reserved Public IPs**.
2. Click **Reserve Public IP Address**:
   - **Name:** `option-bot-static-ip`
   - Click **Reserve Public IP Address** and note down the assigned IPv4 (e.g., `140.238.xxx.xxx`).
3. Go to **Compute → Instances → `option-bot-vm` → Attached VNICs → [Primary VNIC] → IPv4 Addresses**.
4. Click the **`⋮` (three dots)** menu on the private IP → **Edit**.
5. If an **Ephemeral public IP** is currently attached:
   - Select **No public IP** and click **Update** *(OCI requires unassigning the ephemeral IP before attaching a reserved IP)*.
   - Click **`⋮` → Edit** again.
6. Select **Reserved public IP**, choose `option-bot-static-ip`, and click **Update**.
7. Connect via SSH and verify your outbound IP matches:
   ```bash
   ssh -i /path/to/private_key.key ubuntu@<YOUR_RESERVED_IP>
   curl ifconfig.me
   ```
   The printed IP **must** match `option-bot-static-ip`.

### 1.3 Server Setup, Timezone & Installing `Option-Bot`
Run these commands inside your OCI VM:

```bash
# 1. Set system timezone to IST (critical for 09:20-15:15 IST scheduling & logs)
sudo timedatectl set-timezone Asia/Kolkata
date   # Verify output shows IST

# 2. Update packages & install Python + Git + SQLite
sudo apt update && sudo apt upgrade -y
sudo apt install -y python3 python3-venv python3-pip git sqlite3

# 3. Create project directory and deploy code
mkdir -p ~/Option-Bot
cd ~/Option-Bot
# (Copy your Option-Bot files via git clone or scp from your local machine)

# 4. Create Python virtual environment & install dependencies
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

# 5. Create .env from template and lock file permissions
cp .env.example .env
chmod 600 .env
```

*(Note: Because the bot makes **outbound** HTTPS/WebSocket calls to `api.kite.trade` and `ws.kite.trade`, you do **not** need to open any extra inbound ports in OCI Security Lists other than SSH port `22`—and you should restrict SSH port `22` in OCI Ingress Rules to your own home/office IP if possible.)*

---

## Part 2: Configuring, Starting, Stopping & Editing the Bot on OCI

### 2.1 Configure `.env`
Edit `~/Option-Bot/.env` with `nano ~/Option-Bot/.env`:

```env
BOT_MODE=paper
USE_SIMULATED_FEED=false
UNDERLYINGS=NIFTY,SENSEX

KITE_API_KEY=your_kite_api_key
KITE_API_SECRET=your_kite_api_secret
KITE_ACCESS_TOKEN=paste_daily_token_here

POLL_INTERVAL_SECONDS=15
MARKET_OPEN_TIME=09:20
NO_NEW_ENTRY_AFTER=14:45
SQUARE_OFF_TIME=15:15
RESPECT_MARKET_HOURS=true

CAPITAL_INR=100000
RISK_PER_TRADE_PCT=2.0
MAX_CAPITAL_PER_TRADE_PCT=25.0
MAX_DAILY_LOSS_INR=5000
MAX_OPEN_POSITIONS=2
MAX_TRADES_PER_DAY=6
COOLDOWN_AFTER_SL_SECONDS=300

VOLUME_SURGE_MULTIPLIER=1.5
VOLUME_SURGE_SOURCE=both
STRIKE_OFFSET_STEPS=0
STOP_LOSS_PCT=20.0
TARGET_PCT=40.0
TRAILING_TRIGGER_PCT=20.0
TRAILING_SL_OFFSET_PCT=10.0

DB_PATH=data/zerodha_bot.sqlite
LOG_LEVEL=INFO
```

### 2.2 Run as a Managed Background Service (`systemd`)
Creating a `systemd` service ensures the bot runs reliably in the background, survives SSH disconnects, and auto-restarts if the VM reboots.

Create `/etc/systemd/system/option-bot.service`:
```bash
sudo tee /etc/systemd/system/option-bot.service > /dev/null <<'EOF'
[Unit]
Description=Zerodha Weekly Option Chain Trading Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/home/ubuntu/Option-Bot
ExecStart=/home/ubuntu/Option-Bot/venv/bin/python /home/ubuntu/Option-Bot/main.py
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable option-bot
```

### 2.3 Daily Service Operations (Start, Stop, Logs, Status)

| Action | Command |
| :--- | :--- |
| **Start bot** | `sudo systemctl start option-bot` |
| **Stop bot** | `sudo systemctl stop option-bot` |
| **Restart bot** (after `.env` or code edit) | `sudo systemctl restart option-bot` |
| **Check service health** | `sudo systemctl status option-bot` |
| **Watch live logs** | `journalctl -u option-bot -f` |
| **View last 100 log lines** | `journalctl -u option-bot -n 100 --no-pager` |
| **Check today's PnL & open positions** | `cd ~/Option-Bot && ./venv/bin/python main.py --status` |
| **Run single manual test cycle** | `cd ~/Option-Bot && ./venv/bin/python main.py --mode paper --simulate --ignore-market-hours --once` |

### 2.4 How to Edit Config or Update Code Safely
1. **Check for open positions first:**
   ```bash
   cd ~/Option-Bot && ./venv/bin/python main.py --status
   ```
   Avoid restarting mid-trade unless necessary. If live positions are open, verify your resting broker SL orders are active in the Kite app before restarting.
2. **Stop the service:**
   ```bash
   sudo systemctl stop option-bot
   ```
3. **Edit `.env` or pull updated code:**
   ```bash
   nano ~/Option-Bot/.env
   # OR if deploying code updates:
   git pull && ./venv/bin/pip install -r requirements.txt
   ```
4. **Run unit tests before starting live:**
   ```bash
   PYTHONPATH=src ./venv/bin/pytest tests -v
   ```
5. **Start the service & tail logs:**
   ```bash
   sudo systemctl start option-bot && journalctl -u option-bot -f
   ```

### 2.5 OCI Free Tier Guardrails
- **Avoid idle reclamation:** Oracle may reclaim Always Free compute instances that sit completely idle for 7+ days. Keeping `option-bot.service` running (or having daily pre-market activity) prevents idle reclamation—and your **Reserved Public IP** stays yours regardless.
- **Stay within Always Free quotas:** Keep only **1** Reserved Public IP (`$0/month`) and do not exceed free boot volume (`200 GB` total) or free instance counts.

---

## Part 3: One-Time Zerodha Kite Connect & Static IP Setup

1. **Create Kite Connect App (`Paid` Tier — ₹500/month):**
   - Sign in to **[developers.kite.trade](https://developers.kite.trade/)**.
   - Click **Create New App** and select **Connect (₹500/month)** *(not the free Personal tier, which blocks live quotes, option chain OI, WebSockets, and `historical_data`)*.
   - Set:
     - **App Name:** `Option-Bot`
     - **Zerodha Client ID:** Your Zerodha ID (e.g. `AB1234`)
     - **Redirect URL:** `http://127.0.0.1:8000`
   - Copy **API Key** and **API Secret** into `~/Option-Bot/.env`.

2. **Whitelist Your OCI Static IP on Zerodha (SEBI Mandatory):**
   - Open **[developers.kite.trade/profile](https://developers.kite.trade/profile)**.
   - Under **IP Whitelist**, paste your OCI **Reserved Public IP** (`option-bot-static-ip`).
   - Complete the self/family exclusive-use declaration and click **Update**.
   - **Important Rules:**
     - You can register up to **2 IPs** (Primary + Secondary).
     - Exchanges permit only **1 IP whitelist modification per calendar week**.
     - Never use a shared VPN or proxy IP.

3. **Validate in Paper Mode on Live Data First (Recommended 3–5 Sessions):**
   - Set `BOT_MODE=paper` and `USE_SIMULATED_FEED=false` in `.env`.
   - Confirm option chains, Nearest Futures volume surge, 1-min Golden Crossovers, and virtual PnL work smoothly for several market sessions before switching `BOT_MODE=live`.

---

## Part 4: Daily Setup & Market Operations Checklist (Every Trading Day)

Zerodha expires every API `access_token` daily around `06:00` IST. Follow this 2-minute routine every trading morning between **08:45 and 09:12 IST**:

### Step 1: Generate Daily `KITE_ACCESS_TOKEN`

#### Option A: Via Telegram on Your Phone (Recommended — No SSH Required)
If `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set in `.env`:
1. If `option-bot.service` is running (or starts in the morning with an expired token), it automatically sends your Zerodha login link to Telegram (or send `/login` anytime).
2. Tap the login link on your phone and log in with your Zerodha ID + Password + TOTP.
3. Ignore the browser's `"This site can't be reached"` error, **copy the FULL URL** from your phone's address bar (`http://127.0.0.1:8000/?request_token=...`), and **paste that entire URL directly into your Telegram bot chat**.
4. The bot automatically extracts `request_token`, exchanges it for today's `KITE_ACCESS_TOKEN`, writes it into `.env`, verifies your margin, and confirms on Telegram!

#### Option B: Via Terminal / SSH
1. SSH into your OCI VM:
   ```bash
   ssh -i /path/to/private_key.key ubuntu@<YOUR_RESERVED_IP>
   cd ~/Option-Bot
   ```
2. Print today's Kite login URL:
   ```bash
   ./venv/bin/python main.py --auth-url
   ```
3. Open that URL in your laptop/phone browser and log in with your **Zerodha ID + Password + TOTP/App Code**.
4. After login, your browser redirects to `http://127.0.0.1:8000/?request_token=XXXXXX&action=login&status=success`.
   Copy the full URL (or `request_token`) and run:
   ```bash
   ./venv/bin/python main.py --exchange-token "PASTE_FULL_URL_OR_TOKEN_HERE"
   ```
   *(This automatically saves `KITE_ACCESS_TOKEN` into `.env`.)*

### Step 2: Pre-Market Verification (`09:10` IST)
1. Restart the bot so it loads the new token and downloads today's `NFO`/`BFO` instrument list:
   ```bash
   sudo systemctl restart option-bot
   journalctl -u option-bot -n 40 --no-pager
   ```
2. Confirm in logs:
   - No `TokenException` or auth errors.
   - Available margin prints accurately.
   - Nearest weekly expiry and nearest futures symbol look right (`NIFTY`, `SENSEX`, etc.).
3. Check the Kite app/web UI to ensure you have sufficient free cash margin for your configured `CAPITAL_INR` / lot size.

### Step 3: Intraday Monitoring & Emergency Kill Procedure
- **Telegram Controls (from your phone anytime):**
  - `/status` — view current state (`ACTIVE`/`PAUSED`), PnL, and open position
  - `/pause` / `/resume` — stop opening new trades for the day while keeping active SL/Trailing SL/`EMA(10)` exits running
  - `/squareoff` — immediately force-close any open position
  - `/login` or paste full redirect URL — refresh Kite session anytime
- **Server Monitoring:** Watch logs occasionally (`journalctl -u option-bot -f`) or run `./venv/bin/python main.py --status`.
- **Emergency Stop (if you ever need to halt immediately):**
  1. Stop the bot service:
     ```bash
     sudo systemctl stop option-bot
     ```
  2. **Immediately check the Zerodha Kite app/web UI** under **Positions** and **Orders**:
     - Square off any open positions manually in Kite if needed.
     - Cancel any pending resting SL orders in Kite if you closed the position manually.

### Step 4: Post-Market Review (`15:41` IST)
1. At `15:41` IST (after market closure and confirming all positions are closed), the bot automatically sends the `EOD SUMMARY` report to Telegram. You can also verify in Terminal:
   ```bash
   cd ~/Option-Bot && ./venv/bin/python main.py --status
   ```
2. Cross-check closed trades against your Zerodha Console / Kite order book.
3. Optional daily backup of your SQLite database:
   ```bash
   mkdir -p ~/backups
   sqlite3 ~/Option-Bot/data/zerodha_bot.sqlite ".backup ~/backups/zerodha_bot_$(date +%F).sqlite"
   ```
