"""
VHQCoins economy Discord bot built with discord.py.

Commands (all usable as !command or /command):
- stats / balance, daily, weekly, work, beg, crime, luck, give, leaderboard, shop
- games: cf, duel, roulette, slots, highlow, blackjack
- addmoney (owner-only, prefix only)

Passive earning from chatting is also kept.

Settings (payouts, cooldowns, odds, shop catalog, on/off switch) live in
economy_config.json next to this file. It is created with defaults on first
run and can be edited by hand while the bot is stopped.

Setup:
1. pip install discord.py
2. Fill in config.py with your bot token (or set DISCORD_TOKEN env var)
3. Run: python app.py
"""

import asyncio
import copy
import json
import logging
import os
import random
import secrets
import time
from typing import Optional

# ---------------------------------------------------------------------------
# Gambling fairness engine
# * _rng draws from the operating system's entropy pool. Python's normal `random` is a
#   Mersenne Twister whose future results can be predicted from enough observed outcomes;
#   SystemRandom can't be seeded, replayed or predicted, so there's nothing to "solve".
# * Hot streaks cool down (hidden): after 2 wins in a row, every further win shaves 4% off the
#   win chance of the next gamble (max -20%) — a streak is remembered for 30 minutes and ends on
#   the first loss. Luck, boosts or all-in chains can't compound forever.
# * Win chances also get a small random wobble (±3%) on every flip, so the odds are never the
#   same twice and can't be measured exactly.
# * There is deliberately NO bonus after losses, so no "martingale" system can beat the house.
# ---------------------------------------------------------------------------
_rng = random.SystemRandom()
GAMBLE_STREAK_WINDOW = 1800  # seconds


def _gamble_cooling(econ: dict) -> float:
    if time.time() - econ.get("gamble_streak_at", 0.0) > GAMBLE_STREAK_WINDOW:
        return 0.0
    return min(0.20, max(0, econ.get("gamble_streak", 0) - 2) * 0.04)


def _gamble_record(user_id: int, won: bool) -> None:
    """Remembers a win/loss for the streak cooling above (call once per settled gamble)."""
    econ = get_user_economy(user_id)
    now = time.time()
    streak = econ.get("gamble_streak", 0) if now - econ.get("gamble_streak_at", 0.0) <= GAMBLE_STREAK_WINDOW else 0
    set_user_economy(user_id, gamble_streak=(streak + 1 if won else 0), gamble_streak_at=now)


def _owes_bank(user_id: int) -> bool:
    """True while the player still owes the bank (!loan). Anti alt-farming: coins can't leave
    the account of someone who owes the bank — see BANK_LOCK_TEXT for everything this blocks."""
    return get_user_economy(user_id).get("debt", 0) > 0


def _bank_lock_text(what: str) -> str:
    return (f"🏦 You can't {what} while you owe the bank — repay your loan first with `!repay all`. "
            f"(Loan coins can't be passed on, so nobody can farm loans with alt accounts.)")


def _luck_after_cooling(econ: dict) -> float:
    """Luck bonus, but a hot streak eats into it first (never below 0)."""
    return max(0.0, get_luck_bonus(econ) - _gamble_cooling(econ))

# All persisted JSON data files (economy balances, economy config) are
# anchored here, next to app.py itself, instead of using bare relative
# paths — a bare "economy.json" resolves against whatever the current
# working directory happens to be when the process is launched, which can
# silently differ between a manual run and however the host starts the
# container. If that ever points somewhere new, every persisted file —
# including how long ago someone last claimed !daily — reads back empty.
# Set the DATA_DIR environment variable to a PERSISTENT folder (e.g. the mount path of a
# Render/Railway disk, like /data) so economy.json survives redeploys. Without it the files
# live next to app.py, which many hosts wipe on every new deploy.
DATA_DIR = os.getenv("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(DATA_DIR, exist_ok=True)


def _data_path(filename: str) -> str:
    return os.path.join(DATA_DIR, filename)


# Build marker — bump the string whenever you hand over a new version so it's
# possible to tell from the process's stdout at startup whether a given host
# is actually running the file you think it's running.
APP_BUILD_TAG = "economy-shop-v7-2026-12-02"
print(f"[voidhq] app.py loaded — build tag: {APP_BUILD_TAG} — file: {os.path.abspath(__file__)}")

import discord
from discord import app_commands
from discord.ext import commands

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# The token is read from config.py (not committed anywhere public). If
# config.py is missing, fall back to the DISCORD_TOKEN environment variable.

try:
    from config import DISCORD_TOKEN as TOKEN
except ImportError:
    TOKEN = os.getenv("DISCORD_TOKEN")

COMMAND_PREFIX = "!"

# Owner-only commands (!addmoney, !backup, !restore). Works if you are the bot's owner in the
# Discord Developer Portal, OR if your Discord user ID is listed here. Put your ID in
# OWNER_ID (env var, or OWNER_ID in config.py); several IDs separated by commas are fine.
# Find your ID: Discord > Settings > Advanced > Developer Mode, then right-click yourself > Copy User ID.
try:
    from config import OWNER_ID as _OWNER_ID_RAW
except ImportError:
    _OWNER_ID_RAW = os.getenv("OWNER_ID", "")
OWNER_IDS = {int(x) for x in str(_OWNER_ID_RAW).replace(" ", "").split(",") if x.isdigit()}


def owner_only():
    async def predicate(ctx):
        if ctx.author.id in OWNER_IDS or await ctx.bot.is_owner(ctx.author):
            return True
        raise commands.NotOwner("Owner only")
    return commands.check(predicate)

_economy_autosave_started = False
_web_started = False
_slash_synced = False
_bank_loop_started = False
_event_loop_started = False


class _AlreadySynced(Exception):
    pass
_keepalive_started = False


async def _keepalive_loop():
    """Pings this service's own public URL every 10 minutes so Render's free tier doesn't put it
    to sleep (it sleeps after ~15 min without incoming web traffic, which takes the bot offline).
    RENDER_EXTERNAL_URL is set automatically by Render; without it (e.g. local runs) this does nothing."""
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return
    import aiohttp
    while True:
        await asyncio.sleep(600)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                async with session.get(url) as r:
                    await r.read()
        except Exception as e:
            print(f"Keep-alive ping failed: {e}")

# ---------------------------------------------------------------------------
# VHQCoins economy — global (cross-server) per-user balances + a shop of
# items purchasable with coins. Same load/save-a-JSON-file pattern as guild
# settings above, just keyed by user ID instead of guild ID.
# ---------------------------------------------------------------------------

ECONOMY_FILE = _data_path("economy.json")
ECONOMY_CONFIG_FILE = _data_path("economy_config.json")  # global on/off switch + the editable shop catalog

# ---------------------------------------------------------------------------
# Optional cloud storage (Neon / any Postgres): set the DATABASE_URL environment
# variable and the economy survives every deploy and restart on any host.
# On startup the saved data is pulled into the local files; on every autosave it
# is pushed back. If DATABASE_URL is not set, nothing changes (plain files).
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
_DB_FILES = ("economy.json", "economy_config.json")
_db_ready = False


def _db_connect():
    import psycopg2
    return psycopg2.connect(DATABASE_URL, connect_timeout=15)


def _db_pull() -> None:
    global _db_ready
    if not DATABASE_URL:
        return
    try:
        conn = _db_connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                for fname in _DB_FILES:
                    cur.execute("SELECT value FROM kv WHERE key = %s", (fname,))
                    row = cur.fetchone()
                    if row:
                        with open(_data_path(fname), "w", encoding="utf-8") as f:
                            f.write(row[0])
                        print(f"[db] loaded {fname} from database")
                    else:
                        print(f"[db] no {fname} in database yet (will be saved on first autosave)")
        finally:
            conn.close()
        _db_ready = True
    except Exception as e:
        # Pushing stays disabled so a failed start can never overwrite good data in the database.
        print(f"[db] WARNING: could not reach the database, running WITHOUT cloud saving: {e!r}")


def _db_push(path: str, data: dict) -> None:
    if not (DATABASE_URL and _db_ready):
        return
    fname = os.path.basename(path)
    if fname not in _DB_FILES:
        return
    try:
        conn = _db_connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO kv (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (fname, json.dumps(data)),
                )
        finally:
            conn.close()
    except Exception as e:
        print(f"[db] WARNING: could not save {fname} to the database: {e!r}")


_db_pull()

DEFAULT_ECONOMY_USER = {
    "balance": 0,
    "last_daily": 0.0,     # epoch seconds, 0 = never claimed
    "last_weekly": 0.0,
    "last_work": 0.0,
    "last_beg": 0.0,
    "last_crime": 0.0,
    "last_luck": 0.0,      # epoch seconds of last !luck use — once per day
    "luck": 0,             # luck points from the last !luck use, 1 point = 1% edge
    "luck_until": 0.0,     # epoch seconds — luck above is only active while now < this
    "last_message_earn": 0.0,
    "passive_streak": 0,   # qualifying messages sent since the last passive payout
    "inventory": [],       # list of shop item ids owned
    "boost_until": 0.0,    # epoch seconds — earnings multiplied (boost_mult) while now < this
    "boost_mult": 2,       # multiplier of the active boost (2 = double, 3 = triple)
    "passive_boost_until": 0.0,  # epoch seconds — chat coins doubled while now < this
    "resubmit_passes": [],       # expiry timestamps (epoch seconds), one per unused Resubmit Pass
    "cursed_until": 0.0,         # epoch seconds — earnings are halved while now < this (see !curse)
    "last_steal": 0.0,           # epoch seconds of last !steal
    "protected_until": 0.0,      # epoch seconds — can't be robbed while now < this (after being robbed / insurance)
    "steal_streak": 0,           # successful !steal in a row (3 = wanted)
    "wanted_until": 0.0,         # epoch seconds — "wanted": no protection, easier to rob, while now < this
    "revenge_target": 0,         # user id who robbed you — revenge window (see !steal)
    "revenge_until": 0.0,        # epoch seconds — revenge window end
    "debt": 0,                   # bank loan still owed (see !loan)
    "vault": 0,                  # coins stored safely in the bank vault (see !deposit)
    "vault_next_fee": 0.0,       # epoch seconds — when the next storage fee settlement is due
    "vault_fee_since": 0.0,      # epoch seconds — storage fees are already paid up to this moment
    "tax_dm_off": False,         # True = no Tax Day warnings in DMs (toggle with /taxdm)
    "gamble_streak": 0,          # consecutive gamble wins (hidden anti-streak odds, see _gamble_cooling)
    "gamble_streak_at": 0.0,
    "bank_next_due": 0.0,        # epoch seconds — when the next daily interest is charged
    "missed_payments": 0,        # consecutive daily interest payments that could not be paid in full
    "curse_tokens": 0,           # unused Curse Tokens from the shop — /curse spends one instead of coins
    "bounty_tokens": 0,          # unused Bounty Contracts from the shop — /bounty @Name spends one instead of coins
    "crates": {},                # {tier: count} crates bought in the shop and not opened yet (see /crate)
}

# Seed catalog — only used to populate economy_config.json the first time
# the bot runs. After that, economy_config.json is the source of truth: item
# name/price/description/emoji can all be edited (or items added/removed)
# there, and this constant is never read again. Card-theme items
# auto-equip as active_theme on purchase (only one active at a time); the
# boost item extends a time-limited earnings multiplier instead of going
# into the inventory list.
SHOP_VERSION = 13  # bump this to push a new DEFAULT_SHOP_ITEMS catalog to an existing economy_config.json

TICKET_NOTE = "Please screenshot this and open a ticket to claim your reward."

# ---------------------------------------------------------------------------
# Mystery crates — four tiers. The more a crate costs, the better (and rarer) the prizes.
# Every outcome is (weight in %, kind, argument). "nothing" soaks up the remaining % so the
# table always adds up to 100. Kinds: nothing · coins (min, max) · boost (minutes, 3x earnings)
# · item (shop item id — won for free) · jackpot (coins) · crown (one-of-a-kind).
#
# BALANCE: with every shop item valued at its shop price, each crate pays back about 90% of
# its price on average (the other 10% is the house edge). A crate is only worth opening if it
# can drop something worth MORE than the crate costs, so each tier's best items are worth
# 2-4x its price: the 500,000 🪙 presets come out of the 100,000 🪙 Legendary crate (1.2% each),
# the 50,000 🪙 services out of the 15,000 🪙 Rare crate, and so on. Higher crates can also drop
# lower crates. About 30-45% of every crate's value is shop items, the rest is coins / jackpot.
# If you change shop prices, re-check the odds with `/crate info`.
# The LAST "coins" entry of a tier is the fallback prize when the Crown is already taken.
# ---------------------------------------------------------------------------
CRATE_TIERS = {
    "common": {"name": "Common Crate", "emoji": "📦", "price": 2500, "outcomes": [
        (0, "nothing", None), (28, "coins", (750, 1750)), (6.6, "coins", (3500, 7000)),
        (6, "boost", 30), (1, "item", "luck_refill"), (0.8, "item", "passive_boost"),
        (0.6, "item", "vip_badge"), (0.3, "item", "resubmit_pass"), (0.3, "item", "feedback_priority"),
        (0.3, "item", "shoutout"), (3, "item", "crate_common"),
        (2.5, "jackpot", 20000), (0.5, "crown", None)]},
    "rare": {"name": "Rare Crate", "emoji": "🎁", "price": 15000, "outcomes": [
        (0, "nothing", None), (28, "coins", (5000, 12000)), (9.1, "coins", (18000, 45000)),
        (6, "boost", 120), (2, "item", "vip_badge"), (2, "item", "luck_refill"),
        (1.5, "item", "passive_boost"), (1.2, "item", "resubmit_pass"), (1.2, "item", "feedback_priority"),
        (1.2, "item", "shoutout"), (0.6, "item", "honorable_uploads"), (0.3, "item", "rating_slot"),
        (0.2, "item", "triple_earner"), (0.2, "item", "custom_role"), (0.15, "item", "sfx_pack"),
        (0.2, "item", "bounty_token"), (4, "item", "crate_common"), (1.5, "item", "crate_rare"),
        (1.5, "jackpot", 150000), (0.5, "crown", None)]},
    "epic": {"name": "Epic Crate", "emoji": "💜", "price": 75000, "outcomes": [
        (0, "nothing", None), (26, "coins", (25000, 70000)), (14.8, "coins", (90000, 220000)),
        (5, "boost", 360), (2, "item", "vip_badge"), (2, "item", "luck_refill"),
        (1.5, "item", "passive_boost"), (1.5, "item", "resubmit_pass"), (1.5, "item", "shoutout"),
        (1.5, "item", "feedback_priority"), (1.5, "item", "honorable_uploads"), (1.2, "item", "rating_slot"),
        (0.9, "item", "triple_earner"), (0.9, "item", "custom_role"), (0.8, "item", "sfx_pack"),
        (0.8, "item", "bounty_token"), (0.4, "item", "curse_token"), (0.4, "item", "insurance"),
        (0.25, "item", "transition_pack"), (0.25, "item", "cc_pack"), (0.25, "item", "mentor_session"),
        (3, "item", "crate_rare"), (1, "item", "crate_epic"),
        (1.2, "jackpot", 750000), (0.5, "crown", None)]},
    "legendary": {"name": "Legendary Crate", "emoji": "🌟", "price": 100000, "outcomes": [
        (0, "nothing", None), (30, "coins", (40000, 100000)), (7.6, "coins", (120000, 320000)),
        (4, "boost", 720), (1.2, "item", "ae_presets_noxy_mayto"), (1.2, "item", "am_presets_zexo"),
        (0.4, "item", "project_file"), (0.6, "item", "transition_pack"), (0.6, "item", "cc_pack"),
        (0.6, "item", "mentor_session"), (1, "item", "sfx_pack"), (0.2, "item", "cleanse"),
        (1, "item", "triple_earner"), (1, "item", "custom_role"), (1.2, "item", "rating_slot"),
        (0.4, "item", "curse_token"), (0.6, "item", "bounty_token"), (0.4, "item", "insurance"),
        (1.2, "item", "honorable_uploads"), (1.2, "item", "shoutout"), (1.2, "item", "feedback_priority"),
        (1.2, "item", "vip_badge"), (2, "item", "crate_rare"), (1.2, "item", "crate_epic"),
        (0.6, "item", "crate_legendary"),
        (0.8, "jackpot", 1000000), (0.5, "crown", None)]},
}
for _t in CRATE_TIERS.values():
    _rest = sum(w for w, k, _ in _t["outcomes"] if k != "nothing")
    _t["outcomes"] = [((round(100 - _rest, 2) if k == "nothing" else w), k, a) for w, k, a in _t["outcomes"]]


DEFAULT_SHOP_ITEMS = [
    {"id": "vip_badge", "emoji": "🏅", "name": "VIP Badge", "price": 150000,
     "kind": "badge",
     "description": "Adds a badge next to your name on !stats and !leaderboard, permanently."},
    {"id": "custom_role", "emoji": "🎨", "name": "Custom Role", "price": 20000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get your own role with a custom name and color of your choice for 30 days."},
    {"id": "honorable_uploads", "emoji": "🌟", "name": "Honorable Uploads Spotlight", "price": 1000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get your edit featured in Honorable Uploads."},
    {"id": "feedback_priority", "emoji": "🔍", "name": "Feedback Priority", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Your edit gets reviewed first, with priority feedback from the team."},
    {"id": "resubmit_pass", "emoji": "🔁", "name": "Resubmit Pass", "price": 500000,
     "kind": "resubmit_pass", "days": 7,
     "description": "Lost in Top Edits? This pass lets you resubmit an edit once within 7 days of buying it. The Top Edits bot checks it automatically."},
    {"id": "ae_presets_noxy_mayto", "emoji": "🎞️", "name": "AE Presets: Noxy & Mayto Pack", "price": 5000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Unlock the After Effects preset pack made by Noxy and Mayto."},
    {"id": "am_presets_zexo", "emoji": "🎬", "name": "AM Presets: Zexo", "price": 5000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Unlock the Alight Motion (AM) presets made by Zexo."},
    {"id": "shoutout", "emoji": "📢", "name": "Shoutout", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get a shoutout for you and your content."},
    {"id": "rating_slot", "emoji": "⭐", "name": "Rating Slot", "price": 1500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get your edit into an upcoming editing rating video. You buy the slot, not the score — ratings stay honest."},
    {"id": "mentor_session", "emoji": "🎓", "name": "Mentor Session", "price": 5000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A 30-minute 1-on-1 session with a mentor to level up your edits."},
    {"id": "luck_refill", "emoji": "🍀", "name": "Luck Refill", "price": 200000,
     "kind": "luck_refill",
     "description": "Resets your !luck cooldown so you can roll for luck again right away."},
    {"id": "triple_earner", "emoji": "💎", "name": "12h Triple Earner", "price": 2000000,
     "kind": "boost", "hours": 12, "multiplier": 3,
     "description": "Triples your coin earnings from messages, !work, !daily and more for 12 hours."},
    {"id": "passive_boost", "emoji": "🧲", "name": "24h Passive Boost", "price": 300000,
     "kind": "passive_boost", "hours": 24,
     "description": "Doubles the coins you earn from chatting for 24 hours."},
    {"id": "curse_token", "emoji": "🧿", "name": "Curse Token", "price": 5000000,
     "kind": "curse_token",
     "description": "One ready-made curse. Your next /curse is free and halves your target's earnings for 24 hours."},
    {"id": "cleanse", "emoji": "✨", "name": "Cleanse", "price": 10000000,
     "kind": "cleanse",
     "description": "Instantly breaks a curse on you. Only works while you're cursed."},
    {"id": "insurance", "emoji": "🛡️", "name": "Insurance (24h)", "price": 5000000,
     "kind": "insurance", "hours": 24,
     "description": "Nobody can !steal from you for 24 hours. Wanted players can't buy it."},
    {"id": "bounty_token", "emoji": "🎯", "name": "Bounty Contract", "price": 2500000,
     "kind": "bounty_token",
     "description": "A prepaid bounty. Your next /bounty @Name needs no amount — it puts 2,500,000 🪙 on their head."},
    {"id": "sfx_pack", "emoji": "🔊", "name": "SFX Pack", "price": 2500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A pack of sound effects for your edits."},
    {"id": "transition_pack", "emoji": "🔀", "name": "Transition Pack", "price": 5000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A pack of smooth transitions ready to drop into your edits."},
    {"id": "cc_pack", "emoji": "🌈", "name": "Color Presets (CC)", "price": 5000000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A pack of color correction / color grading presets."},
    {"id": "project_file", "emoji": "📁", "name": "Project File", "price": 7500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A full project file from a top edit, so you can see how it was built."},
]
for _key, _t in CRATE_TIERS.items():
    DEFAULT_SHOP_ITEMS.append({
        "id": f"crate_{_key}", "emoji": _t["emoji"], "name": _t["name"], "price": _t["price"],
        "kind": "crate", "tier": _key,
        "description": f"Stored until you open it with /crate {_key}. Coins, boosts and shop items — odds: /crate info"})

# Which shop section each item sits in (items without one fall back to their kind, see _shop_category)
_SHOP_ITEM_CATEGORY = {
    "ae_presets_noxy_mayto": "🎞️ Presets & Packs", "am_presets_zexo": "🎞️ Presets & Packs",
    "sfx_pack": "🎞️ Presets & Packs", "transition_pack": "🎞️ Presets & Packs",
    "cc_pack": "🎞️ Presets & Packs", "project_file": "🎞️ Presets & Packs",
    "shoutout": "🎓 Edit Services", "feedback_priority": "🎓 Edit Services", "rating_slot": "🎓 Edit Services",
    "mentor_session": "🎓 Edit Services", "honorable_uploads": "🎓 Edit Services", "resubmit_pass": "🎓 Edit Services",
    "custom_role": "🎨 Cosmetics", "vip_badge": "🎨 Cosmetics",
}
for _it in DEFAULT_SHOP_ITEMS:
    if _it["id"] in _SHOP_ITEM_CATEGORY:
        _it["category"] = _SHOP_ITEM_CATEGORY[_it["id"]]


_economy_config_cache: Optional[dict] = None
_economy_config_dirty = False


def load_economy_config() -> dict:
    """Global economy config: {"enabled": bool, "items": {item_id: {...}}}.
    Seeded from DEFAULT_SHOP_ITEMS on first run, then edited directly in
    economy_config.json (with the bot stopped) from that point on.

    Cached in memory after the first call — this used to re-read and
    re-parse the whole file from disk on every single call, which matters
    because nearly every command in the bot (via _economy_gate and the
    universal cooldown check) calls this once per invocation. See
    _economy_autosave_loop for how edits actually reach disk now."""
    global _economy_config_cache
    if _economy_config_cache is not None:
        return _economy_config_cache
    if not os.path.exists(ECONOMY_CONFIG_FILE):
        seeded = {
            "enabled": True,
            "shop_version": SHOP_VERSION,
            "items": {item["id"]: {k: v for k, v in item.items() if k != "id"} for item in DEFAULT_SHOP_ITEMS},
        }
        save_economy_config(seeded)
        return _economy_config_cache
    with open(ECONOMY_CONFIG_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError:
            data = {}
    data.setdefault("enabled", True)
    data.setdefault("items", {})
    # Push the current default catalog into an older config file once.
    if data.get("shop_version") != SHOP_VERSION:
        data["items"] = {item["id"]: {k: v for k, v in item.items() if k != "id"} for item in DEFAULT_SHOP_ITEMS}
        data["shop_version"] = SHOP_VERSION
        global _economy_config_dirty
        _economy_config_dirty = True
    data.setdefault("daily_min", 150)
    data.setdefault("daily_max", 300)
    data.setdefault("daily_cooldown_hours", 20)
    data.setdefault("weekly_min", 800)
    data.setdefault("weekly_max", 1500)
    data.setdefault("weekly_cooldown_days", 7)
    data.setdefault("work_min", 20)
    data.setdefault("work_max", 60)
    data.setdefault("work_cooldown_minutes", 30)
    # !beg — fast, low-friction, and can come up empty (unlike !work,
    # which always pays out on cooldown). Meant to fill the gaps between the
    # longer work/crime cooldowns, not replace them.
    data.setdefault("beg_min", 5)
    data.setdefault("beg_max", 25)
    data.setdefault("beg_cooldown_minutes", 5)
    data.setdefault("beg_success_chance", 0.8)
    # Passive earning from chatting — a reward is paid out once every
    # passive_messages qualifying messages (defaults preserve the original
    # hardcoded behavior: 1-3 coins per message, at most once every 60s).
    data.setdefault("passive_min", 1)
    data.setdefault("passive_max", 3)
    data.setdefault("passive_messages", 1)
    data.setdefault("passive_cooldown_seconds", 60)
    # !duel start / !duel join — a multiplayer sword-duel bet. Everyone who
    # joins throws their bet into the pot; after the join window closes, one
    # participant is picked with an equal chance to win the whole thing.
    data.setdefault("duel_min_bet", 100)
    data.setdefault("duel_join_seconds", 30)
    # Universal per-person command cooldown — applies bot-wide, to every
    # command (not just economy ones). After running any command, a member
    # has to wait this many seconds before running another. 0 = disabled.
    data.setdefault("universal_cooldown_seconds", 0)
    # !crime — higher risk/reward than !work: a coin-flip on a success
    # chance, paying out a coin range on success or costing a % of the
    # player's current balance on failure.
    data.setdefault("crime_min", 50)
    data.setdefault("crime_max", 200)
    data.setdefault("crime_success_chance", 0.55)   # base chance, before luck
    data.setdefault("crime_fail_min_pct", 10)        # % of balance lost on fail
    data.setdefault("crime_fail_max_pct", 30)
    data.setdefault("crime_cooldown_minutes", 45)
    # !luck — a small, temporary edge. Each use grants a random number of
    # luck points (1 point = 1% bonus) that expires after luck_duration_
    # minutes; the command itself can only be used once every
    # luck_cooldown_hours, regardless of whether the last luck has expired.
    data.setdefault("luck_min_points", 1)
    data.setdefault("luck_max_points", 10)
    data.setdefault("luck_duration_minutes", 60)
    data.setdefault("luck_cooldown_hours", 24)
    # !cf — chance the HOUSE wins a coinflip, before luck. 0.5 = a true
    # 50/50 coin. Luck (see LUCK SYSTEM note) subtracts from this the same
    # way it does for crime's fail chance.
    data.setdefault("cf_lose_chance", 0.5)
    # !roulette — a shared 30s entry window (like !duel's join window):
    # anyone can place a Red/Black/Green entry via buttons while the table is
    # open, then one spin resolves every entry at once. Colors use
    # American-wheel-style odds (18/18/2 out of 38 slots).
    data.setdefault("roulette_min_entry", 10)
    data.setdefault("roulette_entry_seconds", 30)
    data.setdefault("roulette_red_black_multiplier", 2.0)
    data.setdefault("roulette_green_multiplier", 14.0)
    # !slots — 3 reels drawn from a weighted symbol table. 3-of-a-kind pays
    # that symbol's own multiplier; 2-of-a-kind pays a small flat
    # consolation multiplier; anything else loses the entry.
    data.setdefault("slots_min_entry", 10)
    data.setdefault("slots_two_match_multiplier", 1.2)
    data.setdefault("slots_symbols", [
        {"emoji": "🍒", "weight": 40, "multiplier": 2.0},
        {"emoji": "🍋", "weight": 30, "multiplier": 3.0},
        {"emoji": "🔔", "weight": 15, "multiplier": 5.0},
        {"emoji": "⭐", "weight": 10, "multiplier": 10.0},
        {"emoji": "💎", "weight": 5, "multiplier": 20.0},
    ])
    # !highlow — bot secretly picks 1-highlow_range; you call Higher or Lower
    # on the next number. The rarer call pays more, the safer call pays
    # less — the multiplier is just 1/probability of that call being right,
    # clamped to the range below so nothing is ever a guaranteed win or a
    # joke payout. highlow_range is a fixed choice: 10 or 20.
    data.setdefault("highlow_min_bet", 10)
    data.setdefault("highlow_min_multiplier", 1.01)
    data.setdefault("highlow_max_multiplier", 10.0)
    # Higher/Lower payout shape is a fixed anchor curve (see the module note
    # above _highlow_side_multiplier) that scales automatically with
    # highlow_min_multiplier/highlow_max_multiplier — no separate curve
    # setting needed. Same always pays highlow_max_multiplier.
    # Fixed to 1-10 (forced, so an older saved config with 20 can't override it).
    data["highlow_range"] = 10
    # !blackjack — standard rules, dealer stands on 17. A natural blackjack
    # (21 on the first two cards) pays this on top of the entry returned
    # (1.5 = the usual 3:2).
    data.setdefault("blackjack_min_entry", 10)
    data.setdefault("blackjack_blackjack_payout", 1.5)
    # Compliance settings — the coin games (cf, duel, roulette, slots,
    # highlow, blackjack) only run in age-restricted (NSFW-flagged) channels
    # when this is true. Everything else (daily, work, shop, ...) works
    # everywhere. Set to false in economy_config.json to allow all channels.
    data.setdefault("games_age_restricted_only", True)
    data.setdefault("max_give_per_transfer", 5000)   # 0 = no limit
    _economy_config_cache = data
    return data


def save_economy_config(data: dict) -> None:
    """Updates the in-memory config cache immediately (so every read stays
    consistent right away) and marks it dirty for _economy_autosave_loop
    to persist to disk — does NOT write to disk directly/synchronously."""
    global _economy_config_cache, _economy_config_dirty
    _economy_config_cache = data
    _economy_config_dirty = True


def economy_enabled() -> bool:
    return load_economy_config().get("enabled", True)


def set_economy_enabled(enabled: bool) -> None:
    cfg = load_economy_config()
    cfg["enabled"] = enabled
    save_economy_config(cfg)


def get_shop_items() -> list:
    """Returns the current shop catalog as a list of dicts (each with its
    "id" folded back in), in the order they're stored."""
    cfg = load_economy_config()
    return [{"id": item_id, **item} for item_id, item in cfg["items"].items()]


def get_shop_item(item_id: str):
    cfg = load_economy_config()
    item = cfg["items"].get(item_id)
    return {"id": item_id, **item} if item else None


def set_shop_item(item_id: str, **fields) -> dict:
    """Adds a new item (if item_id is new) or updates an existing one —
    available for adding or editing shop items from code."""
    cfg = load_economy_config()
    current = cfg["items"].get(item_id, {})
    current.update(fields)
    cfg["items"][item_id] = current
    save_economy_config(cfg)
    return {"id": item_id, **current}


def delete_shop_item(item_id: str) -> None:
    cfg = load_economy_config()
    cfg["items"].pop(item_id, None)
    save_economy_config(cfg)


_economy_cache: Optional[dict] = None
_economy_dirty = False


def load_economy() -> dict:
    """In-memory cache of economy.json (every user's balance/cooldowns),
    populated from disk once and kept there from then on.

    This used to do a full file read on every single call — including
    from get_user_economy, which the passive coin-drip in on_message
    calls on nearly every chat message in every server, not just bot
    commands. That was synchronous, blocking I/O on the bot's one shared
    event loop, on the single hottest path in the whole bot, and it only
    got slower as the file grew (every user who's ever touched the
    economy stays in it forever). See _economy_autosave_loop for how
    writes actually reach disk now — never directly from here."""
    global _economy_cache
    if _economy_cache is None:
        if os.path.exists(ECONOMY_FILE):
            try:
                with open(ECONOMY_FILE, "r", encoding="utf-8") as f:
                    _economy_cache = json.load(f)
            except (json.JSONDecodeError, OSError):
                # Corrupt/unreadable main file: fall back to the last good backup instead
                # of starting empty (an empty cache would overwrite everyone's coins).
                _economy_cache = None
                for candidate in (ECONOMY_FILE + ".bak",):
                    try:
                        with open(candidate, "r", encoding="utf-8") as f:
                            _economy_cache = json.load(f)
                        print(f"[economy] main file unreadable, recovered from {candidate}")
                        break
                    except (OSError, json.JSONDecodeError):
                        continue
                if _economy_cache is None:
                    try:
                        os.replace(ECONOMY_FILE, ECONOMY_FILE + ".corrupt")
                    except OSError:
                        pass
                    print("[economy] WARNING: economy file corrupt and no backup — starting empty")
                    _economy_cache = {}
        else:
            _economy_cache = {}
    return _economy_cache


def save_economy(data: dict) -> None:
    """Marks the in-memory economy cache dirty for _economy_autosave_loop
    to persist — does NOT write to disk directly. `data` is always the
    same dict load_economy() returned (mutated in place by every caller
    in this file), so this just flips the dirty flag."""
    global _economy_cache, _economy_dirty
    _economy_cache = data
    _economy_dirty = True


def get_user_economy(user_id: int) -> dict:
    data = load_economy()
    return {**DEFAULT_ECONOMY_USER, **data.get(str(user_id), {})}


def set_user_economy(user_id: int, **updates) -> dict:
    data = load_economy()
    current = {**DEFAULT_ECONOMY_USER, **data.get(str(user_id), {})}
    current.update(updates)
    data[str(user_id)] = current
    save_economy(data)
    return current


def add_coins(user_id: int, amount: int, allow_negative: bool = False) -> int:
    """Adjusts a user's balance (amount can be negative for spends/gives) and returns the
    new balance. Normal spending never pushes a balance below 0. A balance can only go
    NEGATIVE through allow_negative=True (overdue player debts, owner !removemoney);
    earnings then first fill the hole before the balance turns positive again."""
    current = get_user_economy(user_id)
    new_balance = current["balance"] + amount
    if new_balance < 0 and not allow_negative:
        new_balance = min(0, current["balance"])
    set_user_economy(user_id, balance=new_balance)
    return new_balance


def valid_resubmit_passes(econ: dict) -> list:
    """Unexpired Resubmit Pass expiry times, soonest first."""
    now = time.time()
    return sorted(t for t in econ.get("resubmit_passes", []) if t > now)


def has_active_boost(econ: dict) -> bool:
    return time.time() < econ.get("boost_until", 0)


def _curse_adjust(econ: dict, reward: int) -> int:
    """Halves an earning while the user is cursed (!curse)."""
    if time.time() < econ.get("cursed_until", 0.0):
        return max(1, reward // 2)
    return reward


def _earn_rate_multiplier(econ: dict) -> int:
    base = econ.get("boost_mult", 2) if has_active_boost(econ) else 1
    if time.time() < load_economy_config().get("happy_until", 0):
        base *= 2  # 🎉 Happy Hour event
    return base


def _write_json_file(path: str, data: dict) -> None:
    """Blocking file write — only ever meant to run inside a thread
    executor (see _economy_autosave_loop below), never called directly
    from a coroutine on the event loop."""
    # Atomic: write to a temp file, keep the previous good file as .bak, then swap in.
    # A crash/restart in the middle of a save can no longer leave a half-written file.
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        try:
            os.replace(path, path + ".bak")
        except OSError:
            pass
    os.replace(tmp, path)
    _db_push(path, data)


async def _economy_autosave_loop():
    """Economy reads/writes now happen entirely in memory (see load_economy
    and load_economy_config above) — this is the only place that actually
    touches disk for them. Writes are batched on a short timer rather than
    happening synchronously on every single call, and the disk write
    itself runs in a thread executor, so nothing in the economy system can
    block the bot's one shared event loop anymore, no matter how much
    message traffic (and passive-earning writes) a server has.

    A deep copy is taken before handing data to the executor thread —
    the write runs concurrently with the event loop, which could still be
    mutating the SAME nested per-user dicts in the live cache while the
    background thread is serializing them otherwise.

    5 seconds is a deliberate tradeoff: short enough that a crash between
    autosaves loses at most a few seconds of activity, long enough that
    heavy message traffic doesn't turn this back into a write-every-call
    pattern."""
    global _economy_dirty, _economy_config_dirty
    while True:
        await asyncio.sleep(5)
        loop = asyncio.get_running_loop()
        if _economy_dirty:
            _economy_dirty = False
            try:
                snapshot = copy.deepcopy(_economy_cache) if _economy_cache is not None else {}
                await loop.run_in_executor(None, _write_json_file, ECONOMY_FILE, snapshot)
            except Exception as e:
                _economy_dirty = True  # try again next round instead of losing the change
                print(f"[economy] autosave failed, will retry: {e!r}")
        if _economy_config_dirty:
            _economy_config_dirty = False
            try:
                snapshot = copy.deepcopy(_economy_config_cache) if _economy_config_cache is not None else {}
                await loop.run_in_executor(None, _write_json_file, ECONOMY_CONFIG_FILE, snapshot)
            except Exception as e:
                _economy_config_dirty = True
                print(f"[economy] config autosave failed, will retry: {e!r}")


# ---------------------------------------------------------------------------
# 🍀 LUCK SYSTEM — NOTE FOR FUTURE AI / DEVELOPERS, READ BEFORE ADDING A NEW
# ECONOMY COMMAND
# ---------------------------------------------------------------------------
# Every economy user can hold a temporary "luck" stat (points earned from
# !luck, 1 point = a 1% edge) that EXPIRES after luck_duration_minutes
# (default 60 = 1 hour). !luck itself can only be used once every
# luck_cooldown_hours (default 24), independent of whether the previous
# luck has already expired — so it's a short window of benefit on a much
# longer refresh timer, not a permanently stacking stat. Luck is meant to
# apply across EVERY economy command, not just !crime and !cf.
#
# When adding a new command that involves a random chance of winning or
# losing coins:
#   1. Fetch the player's econ dict — get_user_economy(user_id) — and call
#      get_luck_bonus(econ) to get their CURRENT (non-expired) luck as a
#      decimal (23 luck -> 0.23). It automatically returns 0 once expired —
#      never read econ["luck"] directly, since it isn't cleared to 0 the
#      instant it expires, only ignored by this helper.
#   2. Apply it in the direction that favors the player — add it to a
#      success/win chance, or subtract it from a lose/bust/house-edge chance.
#   3. ALWAYS clamp the resulting probability to a sane range afterward
#      (e.g. min(0.9, chance) or max(0.05, chance)) — luck should nudge the
#      odds, never make an outcome guaranteed. See !crime and !cf below for
#      the pattern to copy.
#   4. If the command's base odds/payouts should be admin-tunable, add them
#      as their own named fields in load_economy_config() (like
#      crime_success_chance) instead of hardcoding, so economy_config.json
#      stays the single source of truth for the whole economy.
# ---------------------------------------------------------------------------

def get_luck_percent(econ: dict) -> int:
    """The user's CURRENTLY ACTIVE luck points (1 point = 1% bonus) — 0 if
    they've never used !luck, or if their last luck has expired
    (luck_until has passed). The underlying econ["luck"] value is left in
    place after expiry for display/debugging purposes, so always read luck
    through this function (or get_luck_bonus below), never econ["luck"]
    directly."""
    if time.time() >= econ.get("luck_until", 0):
        return 0
    return econ.get("luck", 0)


def get_luck_bonus(econ: dict) -> float:
    """Currently active luck expressed as a decimal bonus (e.g. 23 luck ->
    0.23), ready to be added to a win/success chance or subtracted from a
    lose/house-edge chance. Automatically 0 once luck has expired — see the
    LUCK SYSTEM note above for the convention to follow."""
    return get_luck_percent(econ) / 100.0


def get_effective_prefix(guild_id: int = None) -> str:
    return COMMAND_PREFIX


def _resolve_prefix(bot_: commands.Bot, message: discord.Message):
    return commands.when_mentioned_or(COMMAND_PREFIX)(bot_, message)


intents = discord.Intents.default()
intents.message_content = True
# members intent stays ON, same as before — it keeps member lookups
# (e.g. !give @someone, !duel) working regardless of the member cache.
# chunk_guilds_at_startup=False stops discord.py from downloading and caching
# every member of every server at connect time.
intents.members = True

bot = commands.AutoShardedBot(
    command_prefix=_resolve_prefix,
    intents=intents,
    help_command=None,
    chunk_guilds_at_startup=False,
)


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def _flush_economy_now() -> None:
    """Synchronously writes everything still unsaved (used on shutdown/deploy)."""
    global _economy_dirty, _economy_config_dirty
    try:
        if _economy_cache is not None and _economy_dirty:
            _economy_dirty = False
            _write_json_file(ECONOMY_FILE, copy.deepcopy(_economy_cache))
        if _economy_config_cache is not None and _economy_config_dirty:
            _economy_config_dirty = False
            _write_json_file(ECONOMY_CONFIG_FILE, copy.deepcopy(_economy_config_cache))
    except Exception as e:
        print(f"[economy] final save failed: {e!r}")


_original_bot_close = bot.close


async def _close_with_flush():
    # Open Highlow / Blackjack rounds keep their stake only in memory, so a restart
    # mid-round would lose it. Refund them first, then save everything.
    try:
        for view in list(_open_highlow_views):
            if not view.resolved:
                view.resolved = True
                add_coins(view.author_id, view.bet)
        for game in list(active_blackjack_games.values()):
            if not game.done:
                game.done = True
                add_coins(game.user_id, game.entry)
        active_blackjack_games.clear()
    finally:
        _flush_economy_now()
        await _original_bot_close()


bot.close = _close_with_flush


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    print(f"[voidhq] running build tag: {APP_BUILD_TAG}")

    # Discord global application-command updates are cached/propagated and
    # cannot be forced to become instant everywhere. For development and
    # active servers, mirror the command tree into guild command scope on
    # startup. Guild-scoped commands update immediately. Set
    # VOIDHQ_SYNC_GUILD_ID to limit this to one server (recommended when the
    # bot is in many servers).
    global _slash_synced
    try:
        if _slash_synced:
            raise _AlreadySynced()
        _slash_synced = True
        sync_guild_id = int(os.getenv("VOIDHQ_SYNC_GUILD_ID", "0") or 0)
        if sync_guild_id:
            target = bot.get_guild(sync_guild_id)
            if target is None:
                print(f"Instant command sync: guild {sync_guild_id} is not available to the bot.")
            else:
                bot.tree.copy_global_to(guild=target)
                synced = await bot.tree.sync(guild=target)
                print(f"Instantly synced {len(synced)} slash commands to {target.name} ({target.id}).")
        else:
            # No guild was specified, so keep every connected guild current.
            total_synced = 0
            for target in bot.guilds:
                bot.tree.copy_global_to(guild=target)
                synced = await bot.tree.sync(guild=target)
                total_synced += len(synced)
            print(f"Instantly synced {total_synced} guild-scoped slash commands across {len(bot.guilds)} servers.")
    except _AlreadySynced:
        pass
    except Exception as e:
        print(f"Instant guild slash-command sync failed: {e}")

    global _web_started
    if not _web_started:
        _web_started = True
        try:
            from aiohttp import web
            async def _health(_request):
                return web.Response(text="ok")
            def _authorized(request) -> bool:
                key = os.getenv("RESUBMIT_API_KEY", "")
                given = request.headers.get("X-API-Key", "")
                return bool(key) and secrets.compare_digest(given.encode(), key.encode())

            def _uid(request):
                try:
                    return int(request.query.get("user_id", ""))
                except ValueError:
                    return None

            async def _resubmit_check(request):
                if not _authorized(request):
                    return web.json_response({"error": "unauthorized"}, status=401)
                uid = _uid(request)
                if uid is None:
                    return web.json_response({"error": "bad user_id"}, status=400)
                passes = valid_resubmit_passes(get_user_economy(uid))
                return web.json_response({"valid": bool(passes), "count": len(passes),
                                          "expires_at": passes[0] if passes else None})

            async def _resubmit_consume(request):
                if not _authorized(request):
                    return web.json_response({"error": "unauthorized"}, status=401)
                uid = _uid(request)
                if uid is None:
                    return web.json_response({"error": "bad user_id"}, status=400)
                passes = valid_resubmit_passes(get_user_economy(uid))
                if not passes:
                    return web.json_response({"consumed": False, "remaining": 0})
                set_user_economy(uid, resubmit_passes=passes[1:])
                return web.json_response({"consumed": True, "remaining": len(passes) - 1})

            web_app = web.Application()
            web_app.router.add_get("/", _health)
            web_app.router.add_get("/resubmit/check", _resubmit_check)
            web_app.router.add_post("/resubmit/consume", _resubmit_consume)
            runner = web.AppRunner(web_app)
            await runner.setup()
            port = int(os.getenv("PORT", "10000"))
            await web.TCPSite(runner, "0.0.0.0", port).start()
            print(f"[voidhq] health server listening on port {port}")
        except Exception as e:
            print(f"Health server failed to start: {e}")

    global _keepalive_started
    if not _keepalive_started:
        _keepalive_started = True
        asyncio.create_task(_keepalive_loop())

    global _economy_autosave_started
    if not _economy_autosave_started:
        _economy_autosave_started = True
        asyncio.create_task(_economy_autosave_loop())

    global _bank_loop_started
    if not _bank_loop_started:
        _bank_loop_started = True
        asyncio.create_task(_bank_loop())

    global _event_loop_started
    if not _event_loop_started:
        _event_loop_started = True
        asyncio.create_task(_event_loop())


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    if not message.guild:
        await bot.process_commands(message)
        return

    # Passive VHQCoins drip — configurable in economy_config.json: pays out a random
    # reward once every N qualifying messages, gated by a minimum gap
    # between messages so it can't be farmed by spamming. Doesn't fire on
    # messages that turn out to be commands (checked further down) to
    # avoid double-dipping with !work/!daily etc.
    cfg = load_economy_config()
    if cfg.get("enabled", True):
        econ = get_user_economy(message.author.id)
        now = time.time()
        cooldown = cfg.get("passive_cooldown_seconds", 60)
        needed = max(1, cfg.get("passive_messages", 1))
        if now - econ.get("last_message_earn", 0) >= cooldown and not message.content.startswith(get_effective_prefix(message.guild.id)):
            streak = econ.get("passive_streak", 0) + 1
            updates = {"last_message_earn": now}
            if streak >= needed:
                p_min, p_max = cfg.get("passive_min", 1), cfg.get("passive_max", 3)
                if p_min > p_max:
                    p_min, p_max = p_max, p_min
                reward = _curse_adjust(econ, _rng.randint(p_min, p_max) * _earn_rate_multiplier(econ) * (2 if now < econ.get("passive_boost_until", 0) else 1))
                add_coins(message.author.id, reward)
                streak = 0
            updates["passive_streak"] = streak
            set_user_economy(message.author.id, **updates)

    await bot.process_commands(message)


async def _safe_ctx_send(ctx: commands.Context, *, content: str | None = None, embed: discord.Embed | None = None, view: discord.ui.View | None = None, ephemeral: bool = False, delete_after: float | None = None, allowed_mentions: discord.AllowedMentions | None = None):
    """Centralized command response helper. Keeps prefix/slash responses consistent.

    Hybrid commands can expose an interaction-backed response where ephemeral
    is supported; prefix commands simply receive the normal message. The helper
    deliberately avoids passing optional arguments whose value is ``None`` to
    discord.py, because some discord.py builds reject those explicitly.
    """
    interaction = getattr(ctx, "interaction", None)
    try:
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if ephemeral:
            kwargs["ephemeral"] = True
        if view is not None:
            kwargs["view"] = view
        if allowed_mentions is not None:
            kwargs["allowed_mentions"] = allowed_mentions

        if interaction is not None:
            if not interaction.response.is_done():
                await interaction.response.send_message(**kwargs)
                if delete_after is not None:
                    try:
                        message = await interaction.original_response()
                        await message.delete(delay=delete_after)
                    except (discord.HTTPException, discord.NotFound):
                        pass
            else:
                await interaction.followup.send(**kwargs)
        else:
            prefix_kwargs = dict(kwargs)
            if delete_after is not None:
                prefix_kwargs["delete_after"] = delete_after
            await ctx.send(**prefix_kwargs)
    except (discord.HTTPException, discord.NotFound, TypeError):
        # A response failure must never become a second, confusing command
        # failure. Log it, then make one conservative fallback attempt for
        # interaction commands without optional parameters.
        logging.exception("Failed to send command response")
        if interaction is not None:
            try:
                fallback = {}
                if allowed_mentions is not None:
                    fallback["allowed_mentions"] = allowed_mentions
                if content is not None:
                    fallback["content"] = content
                elif embed is not None:
                    fallback["content"] = "⚠️ The command finished, but VOIDHQ could not render the rich response."
                if not interaction.response.is_done():
                    await interaction.response.send_message(**fallback, ephemeral=ephemeral)
                else:
                    await interaction.followup.send(**fallback, ephemeral=ephemeral)
            except Exception:
                logging.exception("Fallback command response also failed")


async def _safe_interaction_error(interaction: discord.Interaction, content: str) -> None:
    """Best-effort error response for slash/context-menu commands.

    This prevents an exception in an application command from leaving Discord
    stuck on the generic loading state with no useful message.
    """
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(content, ephemeral=True)
        else:
            await interaction.followup.send(content, ephemeral=True)
    except Exception:
        logging.exception("Failed to send application-command error response")


def _command_error_id() -> str:
    return f"VH-{secrets.token_hex(3).upper()}"


async def _owner_error_detail(user, error: BaseException) -> str:
    """Bot owners also get the exception type + message in the error reply, so
    the cause is visible in Discord without digging through the console log.
    Everyone else only sees the Error ID."""
    try:
        if await bot.is_owner(user):
            text = f"{type(error).__name__}: {error}".replace("`", "'")
            return f"\n🛠️ Owner debug: `{text[:300]}`"
    except Exception:
        pass
    return ""


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    """Global slash-command error handler.

    Prefix commands have ``on_command_error`` below, but application
    commands use the command tree's error pipeline instead. Without this
    handler, an unexpected slash-command exception can leave the client on
    ``VOIDHQ is thinking`` and only show the traceback in the host console.
    """
    original = getattr(error, "original", error)
    name = getattr(getattr(interaction, "command", None), "qualified_name", None) or "unknown"

    if isinstance(original, app_commands.CommandOnCooldown):
        retry = max(0.0, float(original.retry_after))
        await _safe_interaction_error(interaction, f"⏳ **On cooldown**\nTry again in **{retry:.1f}s**.")
        return
    if isinstance(original, app_commands.MissingPermissions):
        missing = ", ".join(original.missing_permissions) or "the required permission"
        await _safe_interaction_error(interaction, f"🔒 **Permission denied**\nYou need: `{missing}`")
        return
    if isinstance(original, app_commands.BotMissingPermissions):
        missing = ", ".join(original.missing_permissions) or "the required permission"
        await _safe_interaction_error(interaction, f"🔐 **I need more permissions**\nMissing: `{missing}`")
        return
    if isinstance(original, app_commands.CheckFailure):
        await _safe_interaction_error(interaction, "🔒 **You can't use this command here or right now.**")
        return

    error_id = _command_error_id()
    logging.error("Unhandled application command error [%s] in %s", error_id, name, exc_info=(type(original), original, getattr(original, "__traceback__", None)))
    await _safe_interaction_error(
        interaction,
        f"⚠️ **Something went wrong**\nError ID: `{error_id}`\nPlease try again. If it keeps happening, give an admin this ID." + await _owner_error_detail(interaction.user, original),
    )


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    # Ignore errors already handled by local command code. For everything else,
    # give the user a useful, compact message and keep the full traceback in logs.
    original = getattr(error, "original", error)
    if isinstance(original, commands.CommandNotFound):
        await _safe_ctx_send(ctx, content="❓ **Unknown command**")
        return
    if isinstance(original, commands.MissingPermissions):
        await _safe_ctx_send(ctx, content=f"🔒 **Permission denied**\nYou need: `{', '.join(original.missing_permissions)}`")
        return
    if isinstance(original, commands.BotMissingPermissions):
        await _safe_ctx_send(ctx, content=f"🔐 **I need more permissions**\nMissing: `{', '.join(original.missing_permissions)}`")
        return
    if isinstance(original, commands.MemberNotFound):
        await _safe_ctx_send(ctx, content="👤 **Member not found**\nUse Discord's member picker or check the name/mention.")
        return
    if isinstance(original, commands.MissingRequiredArgument):
        await _safe_ctx_send(ctx, content=f"📝 **Missing option**\nPlease provide `{original.param.name}` and try again.")
        return
    if isinstance(original, commands.NotOwner):
        await _safe_ctx_send(ctx, content="👑 **Owner only**\nYou don't have access to this command.")
        return
    if isinstance(original, commands.CommandOnCooldown):
        retry = max(0, original.retry_after)
        await _safe_ctx_send(ctx, content=f"⏳ **On cooldown**\nTry again in **{retry:.1f}s**.")
        return
    if isinstance(original, commands.CheckFailure):
        # A check said no. This is expected, not a crash - it used to fall through
        # to the generic "Something went wrong" + Error ID message. The global
        # command cooldown has already told the user "Slow down", so stay quiet
        # for that one; other checks get a short generic message.
        if "global check" not in str(original).lower():
            await _safe_ctx_send(ctx, content="🔒 **You can't use this command here or right now.**")
        return
    if isinstance(original, (commands.BadArgument, commands.UserInputError)):
        await _safe_ctx_send(ctx, content="📝 **Invalid input**\nCheck the command's options and try again.")
        return


    error_id = _command_error_id()
    logging.error("Unhandled command error [%s] in %s", error_id, getattr(ctx.command, "qualified_name", "unknown"), exc_info=(type(original), original, getattr(original, "__traceback__", None)))
    await _safe_ctx_send(ctx, content=f"⚠️ **Something went wrong**\nError ID: `{error_id}`\nPlease try again. If it persists, give an admin this ID." + await _owner_error_detail(ctx.author, original))


# ---------------------------------------------------------------------------
# Economy commands (VHQCoins) — hybrid = usable as !command or /command
# ---------------------------------------------------------------------------

def _format_econ_name(member: discord.Member | discord.User, econ: dict) -> str:
    badge = "🏅 " if "vip_badge" in econ.get("inventory", []) else ""
    return f"{badge}{member.display_name}"


def _theme_color(econ: dict) -> int:
    theme_id = econ.get("active_theme")
    item = get_shop_item(theme_id) if theme_id else None
    return item["color"] if item and item.get("kind") == "theme" else 0x7CF5FF


_recent_economy_channel = [0, 0.0]  # [channel id, last time an economy command ran there] — in memory only


async def _economy_gate(ctx: commands.Context) -> bool:
    """Checks the global economy on/off switch ("enabled" in economy_config.json)
    before any economy command runs. Sends a heads-up and returns False if
    disabled; returns True (does nothing) if the command should proceed."""
    if not economy_enabled():
        prefix = get_effective_prefix(ctx.guild.id if ctx.guild else None)
        await ctx.send(f"💤 The VHQCoins economy is currently disabled. Ask a bot admin to re-enable it.")
        return False
    if ctx.guild:
        _recent_economy_channel[0], _recent_economy_channel[1] = ctx.channel.id, time.time()
    return True


# In-memory only, on purpose — this is a rate-limit meant to space out rapid
# repeat command spam within the current session; it doesn't need to survive
# a restart, and skipping a persisted file avoids one more disk write per
# command.
_last_command_at: dict[int, float] = {}


@bot.check
async def _universal_command_cooldown(ctx: commands.Context) -> bool:
    """Configurable ("universal_cooldown_seconds" in economy_config.json) global cooldown: after
    running ANY command — prefix or slash, any category — a member has to
    wait this many seconds before running another one. Set to 0 to
    turn it off. Registered as a global check via @bot.check,
    so it runs before every command, including hybrid commands invoked as
    slash commands (those still build a commands.Context and go through the
    same check pipeline as prefix invocations)."""
    seconds = load_economy_config().get("universal_cooldown_seconds", 0)
    if seconds <= 0:
        return True

    now = time.time()
    last = _last_command_at.get(ctx.author.id, 0.0)
    remaining = seconds - (now - last)
    if remaining > 0:
        await _safe_ctx_send(ctx, content=f"⏳ **Slow down**\nYou can run another command in **{remaining:.1f}s**.")
        return False

    _last_command_at[ctx.author.id] = now
    return True


VIRTUAL_DISCLAIMER = "🪙 VHQCoins are a virtual, in-game currency with no real-world value. They can't be bought, sold, or cashed out."


async def _games_gate(ctx: commands.Context) -> bool:
    """Gate for every coin game: economy must be on, and (by default) the
    channel must be age-restricted. Shows the virtual-currency disclaimer
    when it blocks."""
    if not await _economy_gate(ctx):
        return False
    if not await _lock_gate(ctx):
        return False
    # Env var GAMES_AGE_RESTRICTED_ONLY ("true"/"false") overrides the config file, so it can be
    # switched in the host's Environment settings without touching economy_config.json.
    env_override = os.getenv("GAMES_AGE_RESTRICTED_ONLY", "").strip().lower()
    if env_override in ("true", "1", "yes"):
        restricted = True
    elif env_override in ("false", "0", "no"):
        restricted = False
    else:
        restricted = load_economy_config().get("games_age_restricted_only", True)
    if restricted:
        channel = ctx.channel
        is_nsfw = bool(ctx.guild) and hasattr(channel, "is_nsfw") and channel.is_nsfw()
        if not is_nsfw:
            await _safe_ctx_send(
                ctx,
                content="🔞 **Coin games are only available in age-restricted channels.**\n"
                        f"Ask an admin to enable them in a channel marked as age-restricted.\n*{VIRTUAL_DISCLAIMER}*",
                ephemeral=True,
            )
            return False
    return True


def _is_locked(channel_id: int) -> bool:
    return channel_id in load_economy_config().get("locked_channels", [])


async def _lock_gate(ctx: commands.Context) -> bool:
    """False (with a message) if gambling/heists are locked in this channel (see !lock)."""
    if _is_locked(ctx.channel.id):
        await ctx.send("🔒 Gambling and heists are locked in this channel.")
        return False
    return True


def _cooldown_status(elapsed: float, cooldown_seconds: float) -> str:
    """Shared formatter for the !stats cooldown fields — 'Ready now' if the
    cooldown has passed, otherwise a human 'Xh Ym' / 'Xm Ys' countdown."""
    if cooldown_seconds <= 0 or elapsed >= cooldown_seconds:
        return "✅ Ready now"
    remaining = int(cooldown_seconds - elapsed)
    if remaining >= 3600:
        return f"⏳ {remaining // 3600}h {(remaining % 3600) // 60}m"
    return f"⏳ {remaining // 60}m {remaining % 60}s"


@bot.hybrid_command(name="stats", aliases=["balance"], description="Your (or someone else's) full VHQCoins stats — balance, luck, boosts, cooldowns, and items")
@app_commands.describe(member="Whose stats to check (defaults to you)")
async def stats(ctx: commands.Context, member: discord.Member = None):
    if not await _economy_gate(ctx):
        return
    target = member or ctx.author
    econ = get_user_economy(target.id)
    cfg = load_economy_config()
    now = time.time()

    embed = discord.Embed(
        title=f"📊 {_format_econ_name(target, econ)}'s stats",
        description=f"**{econ['balance']:,}** 🪙 VHQCoins",
        color=_theme_color(econ),
    )

    if has_active_boost(econ):
        remaining = int(econ["boost_until"] - now)
        embed.add_field(name="⚡ Active boost", value=f"{_earn_rate_multiplier(econ)}x earnings for {remaining // 60}m {remaining % 60}s", inline=False)
    if get_luck_percent(econ):
        remaining = int(econ["luck_until"] - now)
        embed.add_field(
            name="🍀 Luck",
            value=f"+{get_luck_percent(econ)}% edge on crime, cf, and more — {remaining // 60}m {remaining % 60}s left",
            inline=False,
        )

    embed.add_field(name="☀️ Daily", value=_cooldown_status(now - econ.get("last_daily", 0.0), cfg.get("daily_cooldown_hours", 20) * 3600), inline=True)
    embed.add_field(name="🗓️ Weekly", value=_cooldown_status(now - econ.get("last_weekly", 0.0), cfg.get("weekly_cooldown_days", 7) * 86400), inline=True)
    embed.add_field(name="💼 Work", value=_cooldown_status(now - econ.get("last_work", 0.0), cfg.get("work_cooldown_minutes", 30) * 60), inline=True)
    embed.add_field(name="🙏 Beg", value=_cooldown_status(now - econ.get("last_beg", 0.0), cfg.get("beg_cooldown_minutes", 5) * 60), inline=True)
    embed.add_field(name="🕶️ Crime", value=_cooldown_status(now - econ.get("last_crime", 0.0), cfg.get("crime_cooldown_minutes", 45) * 60), inline=True)
    embed.add_field(name="🥷 Steal", value=_cooldown_status(now - econ.get("last_steal", 0.0), cfg.get("steal_cooldown_minutes", 30) * 60), inline=True)
    embed.add_field(name="🍀 Luck roll", value=_cooldown_status(now - econ.get("last_luck", 0.0), cfg.get("luck_cooldown_hours", 24) * 3600), inline=True)

    passes = valid_resubmit_passes(econ)
    if passes:
        embed.add_field(name="🔁 Resubmit Pass", value=f"{len(passes)} active — next expires <t:{int(passes[0])}:R>", inline=False)

    if econ.get("curse_tokens", 0) > 0:
        embed.add_field(name="🧿 Curse Tokens", value=f"{econ['curse_tokens']} (use with /curse)", inline=True)
    if econ.get("bounty_tokens", 0) > 0:
        embed.add_field(name="🎯 Bounty Contracts", value=f"{econ['bounty_tokens']} (use with /bounty)", inline=True)
    stored = {k: v for k, v in (econ.get("crates") or {}).items() if v > 0 and k in CRATE_TIERS}
    if stored:
        embed.add_field(name="📦 Crates", value=", ".join(f"{CRATE_TIERS[k]['name']} ×{v}" for k, v in stored.items()), inline=False)

    if econ["inventory"]:
        owned_names = [get_shop_item(i)["name"] for i in econ["inventory"] if get_shop_item(i)]
        embed.add_field(name="🎒 Items owned", value=", ".join(owned_names) or "—", inline=False)

    embed.set_thumbnail(url=target.display_avatar.url)
    prefix = get_effective_prefix(ctx.guild.id if ctx.guild else None)
    embed.set_footer(text=f"Try {prefix}shop to spend your coins • Virtual currency, no real-world value")
    await ctx.send(embed=embed)


@bot.hybrid_command(name="daily", description="Claim your daily VHQCoins reward")
async def daily(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    cooldown = cfg.get("daily_cooldown_hours", 20) * 3600
    elapsed = now - econ["last_daily"]
    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        await ctx.send(f"⏳ You already claimed today's reward. Try again in {remaining // 3600}h {(remaining % 3600) // 60}m.")
        return
    reward = _curse_adjust(econ, _rng.randint(cfg.get("daily_min", 150), max(cfg.get("daily_min", 150), cfg.get("daily_max", 300))) * _earn_rate_multiplier(econ))
    if cfg.get("crown_owner") == ctx.author.id:
        reward += cfg.get("crown_daily_bonus", 500)  # 👑 Crown of Chaos holder bonus
    set_user_economy(ctx.author.id, last_daily=now)
    new_balance = add_coins(ctx.author.id, reward)
    await ctx.send(f"🪙 You claimed your daily reward: **+{reward}** VHQCoins! (Balance: **{new_balance:,}**)")


@bot.hybrid_command(name="weekly", description="Claim your weekly VHQCoins reward — a bigger payday than !daily")
async def weekly(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    cooldown = cfg.get("weekly_cooldown_days", 7) * 86400
    elapsed = now - econ.get("last_weekly", 0.0)
    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        await ctx.send(f"⏳ You already claimed this week's reward. Try again in {remaining // 86400}d {(remaining % 86400) // 3600}h.")
        return
    reward = _curse_adjust(econ, _rng.randint(cfg.get("weekly_min", 800), max(cfg.get("weekly_min", 800), cfg.get("weekly_max", 1500))) * _earn_rate_multiplier(econ))
    set_user_economy(ctx.author.id, last_weekly=now)
    new_balance = add_coins(ctx.author.id, reward)
    await ctx.send(f"🗓️ You claimed your weekly reward: **+{reward}** VHQCoins! (Balance: **{new_balance:,}**)")


@bot.hybrid_command(name="work", description="Work a quick shift to earn VHQCoins")
async def work(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    cooldown = cfg.get("work_cooldown_minutes", 30) * 60
    elapsed = now - econ["last_work"]
    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        await ctx.send(f"⏳ You're still on cooldown. Try again in {remaining // 60}m {remaining % 60}s.")
        return
    gigs = [
        "moderated a chaotic server for an hour",
        "helped someone identify a song from a 2-second clip",
        "downloaded a video that was somehow region-locked three times over",
        "answered the same question in #welcome for the fifth time today",
        "kept the bot dashboard from catching fire",
    ]
    reward = _curse_adjust(econ, _rng.randint(cfg.get("work_min", 20), max(cfg.get("work_min", 20), cfg.get("work_max", 60))) * _earn_rate_multiplier(econ))
    set_user_economy(ctx.author.id, last_work=now)
    new_balance = add_coins(ctx.author.id, reward)
    await ctx.send(f"💼 You {_rng.choice(gigs)} and earned **+{reward}** VHQCoins! (Balance: **{new_balance:,}**)")


BEG_FLAVOR_GIVE = [
    "A stranger tossed you some spare change",
    "Someone in #general took pity on you",
    "A passing NPC handed over their pocket change",
    "A kind soul dropped a few coins in your hat",
]
BEG_FLAVOR_NOTHING = [
    "Nobody had anything to spare",
    "You got waved off by everyone who walked by",
    "A stranger just told you to get a job",
    "No luck — everyone else is broke too",
]


@bot.hybrid_command(name="beg", description="Beg for spare VHQCoins — small reward, short cooldown, but can come up empty")
async def beg(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    cooldown = cfg.get("beg_cooldown_minutes", 5) * 60
    elapsed = now - econ.get("last_beg", 0.0)
    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        await ctx.send(f"⏳ Give it a bit. Try again in {remaining // 60}m {remaining % 60}s.")
        return
    set_user_economy(ctx.author.id, last_beg=now)
    if _rng.random() > cfg.get("beg_success_chance", 0.8):
        await ctx.send(f"🙏 {_rng.choice(BEG_FLAVOR_NOTHING)}. Nothing this time — try again soon.")
        return
    reward = _curse_adjust(econ, _rng.randint(cfg.get("beg_min", 5), max(cfg.get("beg_min", 5), cfg.get("beg_max", 25))) * _earn_rate_multiplier(econ))
    new_balance = add_coins(ctx.author.id, reward)
    await ctx.send(f"🙏 {_rng.choice(BEG_FLAVOR_GIVE)} — **+{reward}** VHQCoins! (Balance: **{new_balance:,}**)")


@bot.hybrid_command(name="cf", description="Flip a coin and bet VHQCoins — win doubles it, lose loses it")
@app_commands.describe(amount='How much to bet — a number, "all", or "half"', side='Call it: heads or tails')
@app_commands.choices(side=[
    app_commands.Choice(name="Heads", value="heads"),
    app_commands.Choice(name="Tails", value="tails"),
])
async def cf(ctx: commands.Context, amount: str, side: str = "heads"):
    if not await _games_gate(ctx):
        return
    econ = get_user_economy(ctx.author.id)
    balance = econ["balance"]

    normalized = amount.strip().lower()
    if normalized == "all":
        bet = balance
    elif normalized == "half":
        bet = balance // 2
    else:
        try:
            bet = int(normalized.replace(",", ""))
        except ValueError:
            await ctx.send('Give an amount to bet — a number, `all`, or `half`.')
            return

    if bet <= 0:
        await ctx.send("Bet has to be more than 0 VHQCoins.")
        return
    if bet > balance:
        await ctx.send(f"You only have **{balance:,}** VHQCoins — can't bet **{bet:,}**.")
        return

    call = side.strip().lower()
    if call not in ("heads", "tails"):
        await ctx.send('Call it `heads` or `tails`.')
        return

    # Configurable house edge — defaults to a true 50/50 coin.
    # Luck (see the LUCK SYSTEM note near get_luck_bonus) chips away at
    # whatever edge is configured, clamped so it can never fully disappear.
    cf_lose_chance = load_economy_config().get("cf_lose_chance", 0.5)
    # Hidden fairness engine (see _rng): luck helps, a hot streak cools you down, and every
    # flip gets its own small random wobble — the true odds are never exactly the same twice.
    lose_chance = cf_lose_chance - get_luck_bonus(econ) + _gamble_cooling(econ) + _rng.uniform(-0.03, 0.03)
    lose_chance = min(0.95, max(0.05, lose_chance))
    # Wild coins keep every flip unpredictable but cancel out on average: GOLDEN (a win pays
    # triple) and CURSED (the coin always lands against you) are equally likely. All-ins
    # (90%+ of your wallet) get wilder coins: 10% each instead of 6%.
    all_in = bet * 10 >= balance * 9
    twist_chance = 0.10 if all_in else 0.06
    twist_roll = _rng.random()
    twist = "golden" if twist_roll < twist_chance else ("cursed" if twist_roll < 2 * twist_chance else None)
    won = _rng.random() > lose_chance
    if twist == "cursed":
        won = False
    _gamble_record(ctx.author.id, won)
    result = call if won else ("tails" if call == "heads" else "heads")
    payout = bet * (3 if (won and twist == "golden") else 1)
    if won:
        new_balance = add_coins(ctx.author.id, payout)
    else:
        new_balance = add_coins(ctx.author.id, -bet)
    await _cf_animation(ctx, call, result, won, twist, bet, payout, new_balance)


async def _cf_animation(ctx, call, result, won, twist, bet, payout, new_balance):
    name = ctx.author.display_name
    title = f"🪙 {name} flips for {bet:,} 🪙"
    frames = [
        ("## 🪙\n*The coin flies up…*", 0xF1C40F),
        ("## 🌀 🪙 🌀\n*Spinning…*", 0xE67E22),
        ("## ✨ 🪙 ✨\n*It's coming down…*", 0x9B59B6),
    ]
    msg = await ctx.send(embed=discord.Embed(title=title, description=frames[0][0], color=frames[0][1]))
    for text, color in frames[1:]:
        await asyncio.sleep(0.8)
        try:
            await msg.edit(embed=discord.Embed(title=title, description=text, color=color))
        except discord.HTTPException:
            break
    await asyncio.sleep(0.8)
    face = "🟡 HEADS" if result == "heads" else "⚪ TAILS"
    lines = [f"## {face}", f"You called **{call}**."]
    if twist == "golden" and won:
        lines.append("🌟 **GOLDEN COIN!** Your win pays **triple**!")
    elif twist == "golden":
        lines.append("🌟 It was a golden coin… but it wasn't your day.")
    elif twist == "cursed":
        lines.append("☠️ **CURSED COIN!** It ignored your call and landed against you.")
    if won:
        lines.append(f"### 🏆 +{payout:,} 🪙")
        color = 0xF1C40F if twist == "golden" else 0x2ECC71
    else:
        lines.append(f"### 💀 -{bet:,} 🪙")
        color = 0x8E44AD if twist == "cursed" else 0xE74C3C
    embed = discord.Embed(title=title, description="\n".join(lines), color=color)
    embed.set_footer(text=f"Balance: {new_balance:,} VHQCoins")
    try:
        await msg.edit(embed=embed)
    except discord.HTTPException:
        await ctx.send(embed=embed)


@bot.hybrid_command(name="give", description="Give some of your VHQCoins to another member")
@app_commands.describe(member="Who to give coins to", amount="How many VHQCoins to give")
async def give(ctx: commands.Context, member: discord.Member, amount: int):
    if not await _economy_gate(ctx):
        return
    if member.bot:
        await ctx.send("Bots don't need VHQCoins.")
        return
    if member.id == ctx.author.id:
        await ctx.send("You can't give coins to yourself.")
        return
    if amount <= 0:
        await ctx.send("Give a positive amount.")
        return
    if _owes_bank(ctx.author.id):
        await ctx.send(_bank_lock_text("give coins away"))
        return
    econ = get_user_economy(ctx.author.id)
    if econ["balance"] < amount:
        await ctx.send(f"You only have **{econ['balance']:,}** VHQCoins.")
        return
    add_coins(ctx.author.id, -amount)
    add_coins(member.id, amount)
    await ctx.send(f"🤝 {ctx.author.mention} gave **{amount:,}** VHQCoins to {member.mention}!")


CRIME_FLAVOR = [
    "hacked a vending machine",
    "pickpocketed a rich NPC",
    "ran an elaborate Discord Nitro scam",
    "sold counterfeit VIP badges",
    "raided an abandoned server's vault",
    "swiped someone's unattended !daily claim",
]


@bot.hybrid_command(name="crime", description="Attempt a risky crime — chance to win VHQCoins, chance to lose a % of your balance")
async def crime(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    if not await _lock_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    cooldown = cfg.get("crime_cooldown_minutes", 45) * 60
    elapsed = now - econ.get("last_crime", 0.0)
    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        await ctx.send(f"🚓 You're laying low after your last job. Try another crime in {remaining // 60}m {remaining % 60}s.")
        return

    set_user_economy(ctx.author.id, last_crime=now)

    # Luck nudges the success chance up, clamped so a crime is never a sure
    # thing — see the LUCK SYSTEM note near get_luck_bonus() above.
    base_chance = cfg.get("crime_success_chance", 0.55)
    chance = min(0.9, base_chance + get_luck_bonus(econ))

    if _rng.random() < chance:
        reward = _curse_adjust(econ, _rng.randint(
            cfg.get("crime_min", 50), max(cfg.get("crime_min", 50), cfg.get("crime_max", 200))
        ) * _earn_rate_multiplier(econ))
        new_balance = add_coins(ctx.author.id, reward)
        await ctx.send(
            f"🕶️ You {_rng.choice(CRIME_FLAVOR)} and got away with **+{reward:,}** VHQCoins! (Balance: **{new_balance:,}**)"
        )
    else:
        balance = econ["balance"]
        pct = _rng.uniform(
            cfg.get("crime_fail_min_pct", 10), max(cfg.get("crime_fail_min_pct", 10), cfg.get("crime_fail_max_pct", 30))
        )
        loss = max(0, int(balance * pct / 100))
        new_balance = add_coins(ctx.author.id, -loss)
        await ctx.send(
            f"🚨 Busted! You got caught and paid **{loss:,}** VHQCoins (**{pct:.0f}%** of your balance) in fines. (Balance: **{new_balance:,}**)"
        )


@bot.hybrid_command(name="luck", description="Once a day: gain 1-10 luck points for 1 hour, each worth a 1% edge on crime, cf, and more")
async def luck(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    cooldown = cfg.get("luck_cooldown_hours", 24) * 3600
    elapsed = now - econ.get("last_luck", 0.0)
    if elapsed < cooldown:
        remaining = int(cooldown - elapsed)
        await ctx.send(f"🍀 You've already pushed your luck today. Try again in {remaining // 3600}h {(remaining % 3600) // 60}m.")
        return

    gained = _rng.randint(
        cfg.get("luck_min_points", 1), max(cfg.get("luck_min_points", 1), cfg.get("luck_max_points", 10))
    )
    duration_seconds = cfg.get("luck_duration_minutes", 60) * 60
    luck_until = now + duration_seconds
    set_user_economy(ctx.author.id, luck=gained, luck_until=luck_until, last_luck=now)

    prefix = get_effective_prefix(ctx.guild.id if ctx.guild else None)
    duration_minutes = cfg.get("luck_duration_minutes", 60)
    await ctx.send(
        f"🍀 Luck is on your side — **+{gained}%** edge for the next **{duration_minutes} minutes**! "
        f"That's a small boost on `{prefix}crime`, `{prefix}cf`, and future economy commands too. "
        f"Come back tomorrow for another shot."
    )



# ---------------------------------------------------------------------------
# Curse / Crate / Steal
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 📢 Announcement channels — where the bot posts its own messages. /announce lets admins pick a
# channel per kind; without one the automatic behaviour is used (tax: bank channel, else the channel where the economy was
# used last · events: channel where the economy was used last · bank: last !loan channel).
# ---------------------------------------------------------------------------
ANNOUNCE_KINDS = {
    "tax": "🕴️ Tax Day",
    "events": "⚡ Random events",
    "bank": "🏦 Bank & debt notices",
}


def _custom_announce_channel(kind: str):
    """The channel an admin picked with /announce for this kind (None = not set / not reachable)."""
    channel_id = (load_economy_config().get("announce_channels") or {}).get(kind, 0)
    return bot.get_channel(channel_id) if channel_id else None


def _announce_channel(kind: str):
    """Where announcements of this kind go right now: the chosen channel, else the automatic one."""
    custom = _custom_announce_channel(kind)
    if custom is not None:
        return custom
    cfg = load_economy_config()
    if kind == "tax":
        return bot.get_channel(cfg.get("tax_channel_id") or cfg.get("bank_channel_id") or _recent_economy_channel[0] or 0)
    if kind == "bank":
        return bot.get_channel(cfg.get("bank_channel_id", 0))
    if kind == "events":
        return bot.get_channel(_recent_economy_channel[0] or 0)
    return None


async def _can_configure(ctx: commands.Context) -> bool:
    if ctx.guild is not None and ctx.author.guild_permissions.manage_guild:
        return True
    if await bot.is_owner(ctx.author):
        return True
    await _safe_ctx_send(ctx, content="You need the **Manage Server** permission to change where the bot announces things.", ephemeral=True)
    return False


_ANNOUNCE_CHOICES = [
    app_commands.Choice(name="🕴️ Tax Day", value="tax"),
    app_commands.Choice(name="⚡ Random events", value="events"),
    app_commands.Choice(name="🏦 Bank & debt notices", value="bank"),
    app_commands.Choice(name="📢 Everything", value="all"),
]


@bot.hybrid_group(name="announce", invoke_without_command=True, description="Choose where the bot announces Tax Day, events and bank notices")
@app_commands.default_permissions(manage_guild=True)
async def announce(ctx: commands.Context):
    if not await _can_configure(ctx):
        return
    await _safe_ctx_send(ctx, ephemeral=True, content=(
        "📢 **Announcement channels**\n"
        "`/announce set <what> #channel` — post that kind of announcement in a channel (`Everything` sets all of them)\n"
        "`/announce reset <what>` — go back to the automatic channel\n"
        "`/announce show` — see where everything is announced right now"))


@announce.command(name="set", description="Choose the channel for an announcement type")
@app_commands.describe(kind="Which announcements", channel="Where they should be posted")
@app_commands.choices(kind=_ANNOUNCE_CHOICES)
async def announce_set(ctx: commands.Context, kind: str, channel: discord.TextChannel):
    if not await _can_configure(ctx):
        return
    kind = kind.lower()
    if kind != "all" and kind not in ANNOUNCE_KINDS:
        await _safe_ctx_send(ctx, content="Pick one of: " + ", ".join(f"`{k}`" for k in [*ANNOUNCE_KINDS, "all"]), ephemeral=True)
        return
    me = channel.guild.me
    if me is not None and not (channel.permissions_for(me).send_messages and channel.permissions_for(me).embed_links):
        await _safe_ctx_send(ctx, content=f"I can't send messages / embeds in {channel.mention} — give me those permissions there first.", ephemeral=True)
        return
    cfg = load_economy_config()
    chosen = cfg.setdefault("announce_channels", {})
    for k in (ANNOUNCE_KINDS if kind == "all" else [kind]):
        chosen[k] = channel.id
    save_economy_config(cfg)
    label = "all announcements" if kind == "all" else ANNOUNCE_KINDS[kind]
    await _safe_ctx_send(ctx, content=f"📢 {label} will be posted in {channel.mention}.", ephemeral=True)


@announce.command(name="reset", description="Go back to the automatic channel for an announcement type")
@app_commands.describe(kind="Which announcements")
@app_commands.choices(kind=_ANNOUNCE_CHOICES)
async def announce_reset(ctx: commands.Context, kind: str):
    if not await _can_configure(ctx):
        return
    kind = kind.lower()
    cfg = load_economy_config()
    chosen = cfg.setdefault("announce_channels", {})
    for k in (ANNOUNCE_KINDS if kind == "all" else [kind]):
        chosen.pop(k, None)
    save_economy_config(cfg)
    await _safe_ctx_send(ctx, content="↩️ Back to the automatic channel" + (" for everything." if kind == "all" else f" for {ANNOUNCE_KINDS.get(kind, kind)}."), ephemeral=True)


@announce.command(name="show", description="See where each kind of announcement is posted right now")
async def announce_show(ctx: commands.Context):
    if not await _can_configure(ctx):
        return
    lines = ["📢 **Where the bot announces things**"]
    for kind, label in ANNOUNCE_KINDS.items():
        custom = _custom_announce_channel(kind)
        if custom is not None:
            lines.append(f"{label}: {custom.mention} *(chosen)*")
            continue
        auto = _announce_channel(kind)
        lines.append(f"{label}: " + (f"{auto.mention} *(automatic)*" if auto is not None else "*not known yet — happens automatically once the economy is used*"))
    await _safe_ctx_send(ctx, content="\n".join(lines), ephemeral=True)


# ---------------------------------------------------------------------------
# 🤝 Trading — a two-sided trade window (left = your offer, right = their offer).
# Tradable: coins, Curse Tokens, Bounty Contracts and crates. Both players must press Ready,
# changing an offer un-readies both, and everything is re-checked right before the swap.
# ---------------------------------------------------------------------------
_active_trades: dict = {}  # user id -> TradeSession (one trade at a time per player)
TRADE_KEYS = ["curse_token", "bounty_token"] + [f"crate_{k}" for k in CRATE_TIERS]
TRADE_LOCK_SECONDS = 3  # Ready is blocked this long after an offer changes, so nobody can be tricked


def _trade_label(key: str) -> str:
    if key == "curse_token":
        return "🧿 Curse Token"
    if key == "bounty_token":
        return "🎯 Bounty Contract"
    tier = CRATE_TIERS.get(key[6:])
    return f"{tier['emoji']} {tier['name']}" if tier else key


def _trade_held(econ: dict, key: str) -> int:
    if key == "curse_token":
        return int(econ.get("curse_tokens", 0))
    if key == "bounty_token":
        return int(econ.get("bounty_tokens", 0))
    return int((econ.get("crates") or {}).get(key[6:], 0))


def _trade_add(user_id: int, key: str, delta: int) -> None:
    econ = get_user_economy(user_id)
    if key == "curse_token":
        set_user_economy(user_id, curse_tokens=max(0, econ.get("curse_tokens", 0) + delta))
    elif key == "bounty_token":
        set_user_economy(user_id, bounty_tokens=max(0, econ.get("bounty_tokens", 0) + delta))
    else:
        crates = dict(econ.get("crates") or {})
        tier = key[6:]
        crates[tier] = max(0, crates.get(tier, 0) + delta)
        if crates[tier] == 0:
            crates.pop(tier)
        set_user_economy(user_id, crates=crates)


def _parse_amount(text: str, maximum: int) -> Optional[int]:
    """'250k', '1.5m', '2,000', 'all', 'half' -> int (or None if it isn't a number)."""
    from decimal import Decimal, InvalidOperation
    t = (text or "").strip().lower().replace(",", "").replace("_", "").replace(" ", "")
    if t in ("all", "max"):
        return max(0, maximum)
    if t == "half":
        return max(0, maximum) // 2
    mult = 1
    suffixes = {"k": 10 ** 3, "m": 10 ** 6, "b": 10 ** 9, "t": 10 ** 12}
    if t and t[-1] in suffixes:
        mult, t = suffixes[t[-1]], t[:-1]
    try:
        val = Decimal(t)
    except InvalidOperation:
        return None
    if val < 0:
        return None
    return int(val * mult)


class TradeSession:
    def __init__(self, a: discord.Member, b: discord.Member):
        self.a, self.b = a, b
        self.offers = {a.id: {"coins": 0, "items": {}}, b.id: {"coins": 0, "items": {}}}
        self.ready: set = set()
        self.started = False       # False = invite phase, True = trade window open
        self.finished = False
        self.last_change = 0.0
        self.lock = asyncio.Lock()
        self.message = None

    def other(self, user_id: int):
        return self.b if user_id == self.a.id else self.a

    def end(self) -> None:
        self.finished = True
        for uid in (self.a.id, self.b.id):
            if _active_trades.get(uid) is self:
                _active_trades.pop(uid, None)

    def changed(self) -> None:
        self.ready.clear()
        self.last_change = time.time()

    def check(self) -> Optional[str]:
        """Returns a problem text if somebody offers more than they own right now."""
        for member in (self.a, self.b):
            econ, offer = get_user_economy(member.id), self.offers[member.id]
            if (offer["coins"] or offer["items"]) and econ.get("debt", 0) > 0:
                return f"{member.display_name} owes the bank and can't offer anything until the loan is repaid."
            if offer["coins"] > max(0, econ["balance"]):
                return f"{member.display_name} no longer has {offer['coins']:,} 🪙."
            for key, n in offer["items"].items():
                if n > _trade_held(econ, key):
                    return f"{member.display_name} no longer has {n}× {_trade_label(key)}."
        return None

    def apply(self) -> None:
        for giver, taker in ((self.a, self.b), (self.b, self.a)):
            offer = self.offers[giver.id]
            if offer["coins"]:
                add_coins(giver.id, -offer["coins"])
                add_coins(taker.id, offer["coins"])
            for key, n in offer["items"].items():
                _trade_add(giver.id, key, -n)
                _trade_add(taker.id, key, n)


def _fmt_offer(offer: dict) -> str:
    lines = []
    if offer["coins"]:
        lines.append(f"🪙 **{offer['coins']:,}**")
    for key, n in offer["items"].items():
        lines.append(f"{_trade_label(key)} ×{n}")
    return "\n".join(lines) if lines else "*nothing yet*"


def _trade_embed(sess: TradeSession, note: str = "", final: str = "") -> discord.Embed:
    if final:
        embed = discord.Embed(title="🤝 Trade", description=final, color=0x2ECC71 if "complete" in final.lower() else 0x95A5A6)
    elif not sess.started:
        embed = discord.Embed(title="🤝 Trade request",
                              description=f"{sess.a.mention} wants to trade with {sess.b.mention}.\n{sess.b.display_name}, do you accept?",
                              color=0xF1C40F)
        return embed
    else:
        desc = ("Add **coins** and **items** to your side, then both press **✅ Ready**.\n"
                "Changing an offer un-readies both players.")
        if note:
            desc += f"\n\n{note}"
        embed = discord.Embed(title="🤝 Trade", description=desc, color=0x7CF5FF)
    for member in (sess.a, sess.b):
        mark = "✅" if member.id in sess.ready else "⏳"
        embed.add_field(name=f"{mark} {member.display_name}'s offer", value=_fmt_offer(sess.offers[member.id]), inline=True)
    if not final:
        embed.set_footer(text="Expires after 5 minutes without activity · vault coins can't be traded")
    return embed


class _TradeQtyModal(discord.ui.Modal):
    def __init__(self, sess: TradeSession, view: "TradeView", key: str, user_id: int):
        super().__init__(title=f"Offer: {_trade_label(key)}"[:45])
        self.sess, self.tview, self.key, self.user_id = sess, view, key, user_id
        held = _trade_held(get_user_economy(user_id), key)
        self.qty = discord.ui.TextInput(label=f"How many? (you have {held})", default=str(min(1, held)) or "0",
                                        max_length=12, required=True)
        self.add_item(self.qty)

    async def on_submit(self, interaction: discord.Interaction):
        sess = self.sess
        if sess.finished:
            await interaction.response.send_message("This trade is over.", ephemeral=True)
            return
        if _owes_bank(self.user_id):
            await interaction.response.send_message(_bank_lock_text("offer items in a trade"), ephemeral=True)
            return
        held = _trade_held(get_user_economy(self.user_id), self.key)
        n = _parse_amount(self.qty.value, held)
        if n is None or n > held:
            await interaction.response.send_message(f"Enter a number from 0 to {held}.", ephemeral=True)
            return
        items = sess.offers[self.user_id]["items"]
        if n == 0:
            items.pop(self.key, None)
        else:
            items[self.key] = n
        sess.changed()
        await interaction.response.edit_message(embed=_trade_embed(sess), view=self.tview)


class _TradeCoinsModal(discord.ui.Modal, title="Offer coins"):
    def __init__(self, sess: TradeSession, view: "TradeView", user_id: int):
        super().__init__()
        self.sess, self.tview, self.user_id = sess, view, user_id
        balance = max(0, get_user_economy(user_id)["balance"])
        self.amount = discord.ui.TextInput(label=f"Coins to offer (you have {_short_num(balance)})",
                                           placeholder="e.g. 250k, 1.5m, 2000, all, half — 0 to remove",
                                           max_length=30, required=True)
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        sess = self.sess
        if sess.finished:
            await interaction.response.send_message("This trade is over.", ephemeral=True)
            return
        if _owes_bank(self.user_id):
            await interaction.response.send_message(_bank_lock_text("offer coins in a trade"), ephemeral=True)
            return
        balance = max(0, get_user_economy(self.user_id)["balance"])
        n = _parse_amount(self.amount.value, balance)
        if n is None or n > balance:
            await interaction.response.send_message(f"Enter an amount from 0 to {balance:,} (you can use k / m / b / t, `all`, `half`).", ephemeral=True)
            return
        sess.offers[self.user_id]["coins"] = n
        sess.changed()
        await interaction.response.edit_message(embed=_trade_embed(sess), view=self.tview)


class _TradeItemSelect(discord.ui.Select):
    def __init__(self, sess: TradeSession):
        options = []
        for key in TRADE_KEYS:
            label = _trade_label(key)
            emoji, name = label.split(" ", 1)
            options.append(discord.SelectOption(label=name, value=key, emoji=emoji))
        super().__init__(placeholder="➕ Add an item (tokens, crates)…", min_values=1, max_values=1, options=options)
        self.sess = sess

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_TradeQtyModal(self.sess, self.view, self.values[0], interaction.user.id))


class TradeView(discord.ui.View):
    def __init__(self, sess: TradeSession):
        super().__init__(timeout=300)
        self.sess = sess
        self.message = None
        self.add_item(_TradeItemSelect(sess))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in (self.sess.a.id, self.sess.b.id):
            await interaction.response.send_message("This isn't your trade.", ephemeral=True)
            return False
        return True

    async def _finish(self, interaction: discord.Interaction, text: str):
        self.sess.end()
        for child in self.children:
            child.disabled = True
        self.stop()
        await interaction.response.edit_message(embed=_trade_embed(self.sess, final=text), view=self)

    @discord.ui.button(label="Add coins", emoji="💰", style=discord.ButtonStyle.primary, row=1)
    async def add_coins_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_TradeCoinsModal(self.sess, self, interaction.user.id))

    @discord.ui.button(label="Clear my offer", emoji="🧹", style=discord.ButtonStyle.secondary, row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.sess.offers[interaction.user.id] = {"coins": 0, "items": {}}
        self.sess.changed()
        await interaction.response.edit_message(embed=_trade_embed(self.sess), view=self)

    @discord.ui.button(label="Ready", emoji="✅", style=discord.ButtonStyle.success, row=1)
    async def ready_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        sess = self.sess
        async with sess.lock:
            if sess.finished:
                await intera
