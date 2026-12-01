import asyncio
import json
import os
import sqlite3
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from web3 import Web3
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==========================================
# 1. DYNAMIC CONFIGURATION & CONSTANTS
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
RPC_URL = os.getenv("RPC_URL", "https://evm-rpc.sei-apis.com")
TAN_ADDRESS = Web3.to_checksum_address("0x27da2bc961d8f0de67dae6d6add724f42e0aeb3d")
SAPHYRE_PAIR = os.getenv("SAPHYRE_PAIR", "").lower()
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()]

w3 = Web3(Web3.HTTPProvider(RPC_URL))
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

ERC20_ABI = json.loads(
    '[{"constant":true,"inputs":[{"name":"_owner","type":"address"}],"name":"balanceOf",'
    '"outputs":[{"name":"balance","type":"uint256"}],"type":"function"},'
    '{"constant":true,"inputs":[],"name":"symbol","outputs":[{"name":"","type":"string"}],"type":"function"},'
    '{"constant":true,"inputs":[],"name":"decimals","outputs":[{"name":"","type":"uint8"}],"type":"function"}]'
)
tan_contract = w3.eth.contract(address=TAN_ADDRESS, abi=ERC20_ABI)
token_meta_cache = {TAN_ADDRESS.lower(): ("TAN", 18)}

def get_token_meta(token_addr: str):
    addr_low = token_addr.lower()
    if addr_low in token_meta_cache:
        return token_meta_cache[addr_low]
    try:
        contract = w3.eth.contract(address=Web3.to_checksum_address(token_addr), abi=ERC20_ABI)
        sym = contract.functions.symbol().call()
        dec = contract.functions.decimals().call()
        token_meta_cache[addr_low] = (sym, dec)
        return sym, dec
    except Exception:
        return "TOKEN", 18

# ==========================================
# 2. PERSISTENT DATABASE LAYER (SQLite)
# ==========================================
def init_db():
    conn = sqlite3.connect("radar.db")
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS tracked_wallets (
        chat_id INTEGER,
        wallet TEXT,
        label TEXT,
        PRIMARY KEY (chat_id, wallet)
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS user_wallets (
        user_id INTEGER PRIMARY KEY,
        wallet TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )""")
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('min_buy', '0')")
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('alerts_enabled', '1')")
    c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('min_tan_hold', '0')")
    if os.getenv("GROUP_CHAT_ID"):
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('group_id', ?)", (os.getenv("GROUP_CHAT_ID"),))
    conn.commit()
    conn.close()

def get_setting(key: str, default: str = "") -> str:
    conn = sqlite3.connect("radar.db")
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default

def set_setting(key: str, value: str):
    conn = sqlite3.connect("radar.db")
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()

def has_required_tan(user_id: int) -> tuple[bool, float, float]:
    req = float(get_setting("min_tan_hold", "0"))
    if req <= 0:
        return True, 0.0, 0.0
    conn = sqlite3.connect("radar.db")
    row = conn.execute("SELECT wallet FROM user_wallets WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    if not row:
        return False, 0.0, req
    bal = tan_contract.functions.balanceOf(Web3.to_checksum_address(row[0])).call() / (10 ** 18)
    return bal >= req, bal, req

# ==========================================
# 3. INTERACTIVE MENUS
# ==========================================
def main_menu_keyboard(is_admin: bool = False):
    buttons = [
        [
            InlineKeyboardButton("➕ Track Any Sei Wallet", callback_data="btn_track"),
            InlineKeyboardButton("📋 My Wallets", callback_data="btn_list"),
        ],
        [
            InlineKeyboardButton("🔐 Verify TAN Holder", callback_data="btn_verify"),
            InlineKeyboardButton("💰 Check TAN Balance", callback_data="btn_balance"),
        ],
    ]
    if is_admin:
        buttons.append([InlineKeyboardButton("⚙️ Admin & Token Gate Settings", callback_data="btn_admin")])
    return InlineKeyboardMarkup(buttons)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    is_admin = (not ADMIN_IDS) or (user_id in ADMIN_IDS)
    req = float(get_setting("min_tan_hold", "0"))
    gate_note = f"\n🔐 *Holder Requirement:* Hold at least *{req:,.0f} TAN* to track wallets." if req > 0 else ""
    await update.message.reply_text(
        f"📡 **Welcome to TAN Radar (Full Sei V2 Tracker)**\n\n"
        f"Track **Native SEI + ALL Sei tokens** on any wallet, powered by **TAN**.{gate_note}\n\n"
        f"Tap a button below to start:",
        reply_markup=main_menu_keyboard(is_admin),
        parse_mode="Markdown",
    )

# ==========================================
# 4. BUTTON & INPUT HANDLERS
# ==========================================
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    user_id = query.from_user.id
    data = query.data

    if data == "btn_verify":
        context.user_data["awaiting"] = "verify_holder"
        await query.message.reply_text("🔐 **Send your personal Sei EVM wallet address** to verify your TAN balance:", parse_mode="Markdown")

    elif data == "btn_track":
        ok, bal, req = has_required_tan(user_id)
        if not ok:
            await query.message.reply_text(
                f"🔒 **TAN Holder Access Required**\n\n"
                f"You need at least **{req:,.0f} TAN** to track Sei wallets (Your verified balance: **{bal:,.2f} TAN**).\n\n"
                f"1. Buy TAN on **Saphyre V1**\n"
                f"2. Tap **🔐 Verify TAN Holder** in /menu to link your wallet.",
                parse_mode="Markdown",
            )
            return
        context.user_data["awaiting"] = "track_wallet"
        await query.message.reply_text(
            "📥 **Send any Sei EVM wallet address** to track all its SEI & token moves.\n"
            "*(Optional: Add a label after a space, e.g., 0x123...abcd SeiWhale)*",
            parse_mode="Markdown",
        )

    elif data == "btn_balance":
        context.user_data["awaiting"] = "check_balance"
        await query.message.reply_text("🔍 **Send any Sei EVM wallet address** to check its TAN balance:", parse_mode="Markdown")

    elif data == "btn_list":
        conn = sqlite3.connect("radar.db")
        rows = conn.execute("SELECT wallet, label FROM tracked_wallets WHERE chat_id = ?", (chat_id,)).fetchall()
        conn.close()
        if not rows:
            await query.message.reply_text("📭 No wallets tracked yet. Tap **➕ Track Any Sei Wallet** to add one.", parse_mode="Markdown")
            return
        kb = []
        text = "📋 **Tracked Sei Wallets** *(Tap to remove)*:\n\n"
        for wallet, label in rows:
            short = f"{wallet[:6]}...{wallet[-4:]}"
            display = f"{label} ({short})" if label else short
            text += f"• {display}\n"
            kb.append([InlineKeyboardButton(f"🗑 Remove {display}", callback_data=f"del_{wallet}")])
        await query.message.reply_text(text, reply_markup=InlineKeyboardMarkup(kb), parse_mode="Markdown")

    elif data.startswith("del_"):
        wallet = data.replace("del_", "")
        conn = sqlite3.connect("radar.db")
        conn.execute("DELETE FROM tracked_wallets WHERE chat_id = ? AND wallet = ?", (chat_id, wallet))
        conn.commit()
        conn.close()
        await query.message.edit_text(f"✅ Stopped tracking **{wallet[:6]}...{wallet[-4:]}**", parse_mode="Markdown")

    elif data == "btn_admin":
        enabled = get_setting("alerts_enabled", "1") == "1"
        min_buy = get_setting("min_buy", "0")
        min_hold = get_setting("min_tan_hold", "0")
        group_id = get_setting("group_id", "Not Set")
        status = "🟢 ON" if enabled else "🔴 OFF"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Toggle TAN Buy Alerts ({status})", callback_data="adm_toggle")],
            [InlineKeyboardButton(f"Set Min Buy Alert ({min_buy} TAN)", callback_data="adm_minbuy")],
            [InlineKeyboardButton(f"Set TAN Holder Gate ({min_hold} TAN)", callback_data="adm_mingate")],
            [InlineKeyboardButton("Bind Current Chat as Alert Group", callback_data="adm_setgroup")],
        ])
        await query.message.reply_text(
            f"⚙️ **TAN Radar Admin Panel**\n"
            f"• **Alert Group ID:** {group_id}\n"
            f"• **Min Buy Threshold:** {min_buy} TAN\n"
            f"• **Holder Gate:** {min_hold} TAN",
            reply_markup=kb,
            parse_mode="Markdown",
        )

    elif data == "adm_toggle":
        new_val = "0" if get_setting("alerts_enabled", "1") == "1" else "1"
        set_setting("alerts_enabled", new_val)
        await query.message.reply_text(f"✅ Group Buy Alerts turned **{'ON' if new_val == '1' else 'OFF'}**.", parse_mode="Markdown")

    elif data == "adm_minbuy":
        context.user_data["awaiting"] = "set_min_buy"
        await query.message.reply_text("🔢 Enter minimum **TAN amount** for group buy alerts (e.g., 50):", parse_mode="Markdown")

    elif data == "adm_mingate":
        context.user_data["awaiting"] = "set_min_gate"
        await query.message.reply_text("🔐 Enter minimum **TAN balance** users must hold to track wallets (0 = free for everyone):", parse_mode="Markdown")

    elif data == "adm_setgroup":
        set_setting("group_id", str(chat_id))
        await query.message.reply_text(f"✅ Chat ({chat_id}) bound for Saphyre V1 TAN buy alerts!", parse_mode="Markdown")

async def text_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get("awaiting")
    if not state:
        return

    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    context.user_data["awaiting"] = None

    if state == "verify_holder":
        if not Web3.is_address(text):
            await update.message.reply_text("❌ Invalid Sei EVM address.")
            return
        checksum = Web3.to_checksum_address(text)
        bal = tan_contract.functions.balanceOf(checksum).call() / (10 ** 18)
        conn = sqlite3.connect("radar.db")
        conn.execute("INSERT OR REPLACE INTO user_wallets (user_id, wallet) VALUES (?, ?)", (user_id, checksum.lower()))
        conn.commit()
        conn.close()
        await update.message.reply_text(f"✅ Wallet verified! Balance: **{bal:,.2f} TAN**.", parse_mode="Markdown")

    elif state == "track_wallet":
        parts = text.split(maxsplit=1)
        addr = parts[0].lower()
        label = parts[1] if len(parts) > 1 else ""
        if not Web3.is_address(addr):
            await update.message.reply_text("❌ Invalid Sei EVM address.")
            return
        conn = sqlite3.connect("radar.db")
        conn.execute("INSERT OR REPLACE INTO tracked_wallets (chat_id, wallet, label) VALUES (?, ?, ?)", (chat_id, addr, label))
        conn.commit()
        conn.close()
        tag = f" as **{label}**" if label else ""
        await update.message.reply_text(f"✅ Now tracking **ALL Sei & token activity** for **{addr[:6]}...{addr[-4:]}**{tag}!", parse_mode="Markdown")

    elif state == "check_balance":
        if not Web3.is_address(text):
            await update.message.reply_text("❌ Invalid Sei EVM address.")
            return
        checksum = Web3.to_checksum_address(text)
        bal = tan_contract.functions.balanceOf(checksum).call() / (10 ** 18)
        await update.message.reply_text(f"💰 **Balance:** **{bal:,.2f} TAN**", parse_mode="Markdown")

    elif state == "set_min_buy":
        try:
            val = float(text)
            set_setting("min_buy", str(val))
            await update.message.reply_text(f"✅ Minimum buy alert set to **{val:,.2f} TAN**.", parse_mode="Markdown")
        except ValueError:
            await update.message.reply_text("❌ Enter a valid number.")

    elif state == "set_min_gate":
        try:
            val = float(text)
            set_setting("min_tan_hold", str(val))
            await update.message.reply_text(f"✅ Holder gate updated to **{val:,.2f} TAN**.", parse_mode="Markdown")
        except ValueError:
            await update.message.reply_text("❌ Enter a valid number.")

# ==========================================
# 5. FULL SEI BLOCK & LOG SCANNER
# ==========================================
async def poll_sei_events(app: Application):
    last_block = w3.eth.block_number
    while True:
        try:
            current_block = w3.eth.block_number
            if current_block > last_block:
                conn = sqlite3.connect("radar.db")
                rows = conn.execute("SELECT chat_id, wallet, label FROM tracked_wallets").fetchall()
                conn.close()

                watch_map = {}
                for cid, w, lbl in rows:
                    watch_map.setdefault(w, []).append((cid, lbl))

                group_id = get_setting("group_id")
                alerts_on = get_setting("alerts_enabled", "1") == "1"
                min_buy = float(get_setting("min_buy", "0"))

                # 1. Scan Native SEI Transfers in new blocks
                if watch_map:
                    for b_num in range(last_block + 1, current_block + 1):
                        block = w3.eth.get_block(b_num, full_transactions=True)
                        for tx in block.transactions:
                            val_wei = tx["value"]
                            if val_wei == 0:
                                continue
                            sender = tx["from"].lower()
                            receiver = (tx["to"] or "").lower()
                            if sender in watch_map or receiver in watch_map:
                                sei_amt = val_wei / (10 ** 18)
                                url = f"https://seitrace.com/tx/{tx['hash'].hex()}?chain=pacific-1"
                                for target_w in {sender, receiver} & set(watch_map.keys()):
                                    direction = "📥 INCOMING" if target_w == receiver else "📤 OUTGOING"
                                    for sub_id, lbl in watch_map[target_w]:
                                        name = f"**{lbl}** ({target_w[:6]}...{target_w[-4:]})" if lbl else f"**{target_w[:6]}...{target_w[-4:]}**"
                                        msg = f"📡 **Sei Radar Alert**\n{direction}: **{sei_amt:,.4f} SEI**\nWallet: {name}\n🔗 [View Tx]({url})"
                                        await app.bot.send_message(chat_id=sub_id, text=msg, parse_mode="Markdown", disable_web_page_preview=True)

                # 2. Scan All ERC-20 Token Transfers (TAN + All Other Sei Tokens)
                logs = w3.eth.get_logs({"fromBlock": last_block + 1, "toBlock": current_block, "topics": [TRANSFER_TOPIC]})
                for log in logs:
                    if len(log["topics"]) < 3:
                        continue
                    token_addr = log["address"].lower()
                    sender = "0x" + log["topics"][1].hex()[-40:].lower()
                    receiver = "0x" + log["topics"][2].hex()[-40:].lower()
                    raw_val = int(log["data"].hex(), 16)
                    url = f"https://seitrace.com/tx/{log['transactionHash'].hex()}?chain=pacific-1"

                    # A. Group TAN Buy Alert (Saphyre V1)
                    if alerts_on and group_id and SAPHYRE_PAIR and token_addr == TAN_ADDRESS.lower() and sender == SAPHYRE_PAIR:
                        tan_amt = raw_val / (10 ** 18)
                        if tan_amt >= min_buy:
                            msg = (
                                f"🟢 **NEW TAN BUY ON SAPHYRE V1!**\n\n"
                                f"💰 **Bought:** {tan_amt:,.2f} TAN\n"
                                f"👤 **Buyer:** {receiver[:6]}...{receiver[-4:]}\n"
                                f"🔗 [Tx Hash]({url}) | [Seitrace](https://seitrace.com/token/{TAN_ADDRESS}?chain=pacific-1)"
                            )
                            await app.bot.send_message(chat_id=group_id, text=msg, parse_mode="Markdown", disable_web_page_preview=True)

                    # B. Wallet Tracker Alert for Any Token
                    matched_wallets = {sender, receiver} & set(watch_map.keys())
                    if matched_wallets:
                        sym, dec = get_token_meta(token_addr)
                        amt = raw_val / (10 ** dec)
                        for target_w in matched_wallets:
                            direction = "📥 INCOMING" if target_w == receiver else "📤 OUTGOING"
                            for sub_id, lbl in watch_map[target_w]:
                                name = f"**{lbl}** ({target_w[:6]}...{target_w[-4:]})" if lbl else f"**{target_w[:6]}...{target_w[-4:]}**"
                                msg = f"📡 **Sei Radar Alert**\n{direction}: **{amt:,.4f} {sym}**\nWallet: {name}\n🔗 [View Tx]({url})"
                                await app.bot.send_message(chat_id=sub_id, text=msg, parse_mode="Markdown", disable_web_page_preview=True)

                last_block = current_block
        except Exception as e:
            print(f"Polling error: {e}")

        await asyncio.sleep(3)

# ==========================================
# 6. RENDER FREE WEB SERVICE KEEP-ALIVE PORT
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"TAN Radar is Alive!")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

def run_dummy_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()

async def post_init(app: Application):
    init_db()
    asyncio.create_task(poll_sei_events(app))

def main():
    threading.Thread(target=run_dummy_server, daemon=True).start()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input_handler))
    app.run_polling()

if __name__ == "__main__":
    main()
