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
APP_BUILD_TAG = "economy-shop-v5-2026-11-15"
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
_pot_loop_started = False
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
SHOP_VERSION = 10  # bump this to push a new DEFAULT_SHOP_ITEMS catalog to an existing economy_config.json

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
    {"id": "vip_badge", "emoji": "🏅", "name": "VIP Badge", "price": 15000,
     "kind": "badge",
     "description": "Adds a badge next to your name on !stats and !leaderboard, permanently."},
    {"id": "custom_role", "emoji": "🎨", "name": "Custom Role", "price": 200000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get your own role with a custom name and color of your choice for 30 days."},
    {"id": "honorable_uploads", "emoji": "🌟", "name": "Honorable Uploads Spotlight", "price": 100000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get your edit featured in Honorable Uploads."},
    {"id": "feedback_priority", "emoji": "🔍", "name": "Feedback Priority", "price": 50000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Your edit gets reviewed first, with priority feedback from the team."},
    {"id": "resubmit_pass", "emoji": "🔁", "name": "Resubmit Pass", "price": 50000,
     "kind": "resubmit_pass", "days": 7,
     "description": "Lost in Top Edits? This pass lets you resubmit an edit once within 7 days of buying it. The Top Edits bot checks it automatically."},
    {"id": "ae_presets_noxy_mayto", "emoji": "🎞️", "name": "AE Presets: Noxy & Mayto Pack", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Unlock the After Effects preset pack made by Noxy and Mayto."},
    {"id": "am_presets_zexo", "emoji": "🎬", "name": "AM Presets: Zexo", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Unlock the Alight Motion (AM) presets made by Zexo."},
    {"id": "shoutout", "emoji": "📢", "name": "Shoutout", "price": 50000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get a shoutout for you and your content."},
    {"id": "rating_slot", "emoji": "⭐", "name": "Rating Slot", "price": 150000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "Get your edit into an upcoming editing rating video. You buy the slot, not the score — ratings stay honest."},
    {"id": "mentor_session", "emoji": "🎓", "name": "Mentor Session", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A 30-minute 1-on-1 session with a mentor to level up your edits."},
    {"id": "luck_refill", "emoji": "🍀", "name": "Luck Refill", "price": 20000,
     "kind": "luck_refill",
     "description": "Resets your !luck cooldown so you can roll for luck again right away."},
    {"id": "triple_earner", "emoji": "💎", "name": "12h Triple Earner", "price": 200000,
     "kind": "boost", "hours": 12, "multiplier": 3,
     "description": "Triples your coin earnings from messages, !work, !daily and more for 12 hours."},
    {"id": "passive_boost", "emoji": "🧲", "name": "24h Passive Boost", "price": 30000,
     "kind": "passive_boost", "hours": 24,
     "description": "Doubles the coins you earn from chatting for 24 hours."},
    {"id": "curse_token", "emoji": "🧿", "name": "Curse Token", "price": 500000,
     "kind": "curse_token",
     "description": "One ready-made curse. Your next /curse is free and halves your target's earnings for 24 hours."},
    {"id": "cleanse", "emoji": "✨", "name": "Cleanse", "price": 1000000,
     "kind": "cleanse",
     "description": "Instantly breaks a curse on you. Only works while you're cursed."},
    {"id": "insurance", "emoji": "🛡️", "name": "Insurance (24h)", "price": 500000,
     "kind": "insurance", "hours": 24,
     "description": "Nobody can !steal from you for 24 hours. Wanted players can't buy it."},
    {"id": "bounty_token", "emoji": "🎯", "name": "Bounty Contract", "price": 250000,
     "kind": "bounty_token",
     "description": "A prepaid bounty. Your next /bounty @Name needs no amount — it puts 250,000 🪙 on their head."},
    {"id": "sfx_pack", "emoji": "🔊", "name": "SFX Pack", "price": 250000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A pack of sound effects for your edits."},
    {"id": "transition_pack", "emoji": "🔀", "name": "Transition Pack", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A pack of smooth transitions ready to drop into your edits."},
    {"id": "cc_pack", "emoji": "🌈", "name": "Color Presets (CC)", "price": 500000,
     "kind": "perk", "redeem_note": TICKET_NOTE,
     "description": "A pack of color correction / color grading presets."},
    {"id": "project_file", "emoji": "📁", "name": "Project File", "price": 750000,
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


def _pot_feed(user_id: int, amount: int, channel=None, rate: float = None) -> None:
    """Adds a share of a lost stake (or a fee) to the shared server pot. The user becomes
    eligible for the next pot draw. `channel` is remembered as the announcement channel."""
    cfg = load_economy_config()
    if rate is None:
        rate = cfg.get("pot_share", 0.25)
    share = int(amount * rate)
    if share <= 0:
        return
    cfg["pot"] = cfg.get("pot", 0) + share
    players = cfg.setdefault("pot_players", [])
    if user_id not in players:
        players.append(user_id)
    contrib = cfg.setdefault("pot_contrib", {})  # how much each player fed this round = their weight in the draw
    contrib[str(user_id)] = contrib.get(str(user_id), 0) + share
    if channel is not None and getattr(channel, "id", None):
        cfg["pot_channel_id"] = channel.id
    save_economy_config(cfg)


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

    global _pot_loop_started
    if not _pot_loop_started:
        _pot_loop_started = True
        asyncio.create_task(_pot_draw_loop())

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
        _pot_feed(ctx.author.id, bet, ctx.channel)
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
# Curse / Crate / Steal / Server Pot
# ---------------------------------------------------------------------------
async def _pot_draw_loop():
    """Once per pot_draw_hours (default 24h) one random player who fed the pot wins all of it."""
    await bot.wait_until_ready()
    while True:
        await asyncio.sleep(60)
        try:
            cfg = load_economy_config()
            now = time.time()
            last = cfg.get("pot_last_draw")
            if last is None:
                cfg["pot_last_draw"] = now
                save_economy_config(cfg)
                continue
            if now - last < cfg.get("pot_draw_hours", 24) * 3600:
                continue
            cfg["pot_last_draw"] = now
            pot, players = cfg.get("pot", 0), cfg.get("pot_players", [])
            if pot > 0 and players:
                weights = _pot_weights(cfg)
                winners = _pot_pick(weights, cfg.get("pot_winners", 10))
                winners.sort(key=lambda p: -weights[p])  # biggest feeder first: gets the odd leftover coins
                share = pot // len(winners)
                for i, uid in enumerate(winners):
                    add_coins(uid, share + (pot - share * len(winners) if i == 0 else 0))
                cfg["pot"], cfg["pot_players"], cfg["pot_contrib"] = 0, [], {}
                save_economy_config(cfg)
                channel = _announce_channel("pot")
                if channel is not None:
                    names = " ".join(f"<@{u}>" for u in winners)
                    await channel.send(
                        f"🏺 **Server Pot draw!** **{pot:,}** 🪙 shared between **{len(winners)}** "
                        f"{'player' if len(winners) == 1 else 'players'} — **{share:,}** 🪙 each:\n{names}\n"
                        f"*The more you feed the pot, the likelier you're picked.*",
                        allowed_mentions=discord.AllowedMentions(users=True),
                    )
            else:
                save_economy_config(cfg)
        except Exception as e:
            print(f"[pot] draw failed: {e!r}")


# ---------------------------------------------------------------------------
# 📢 Announcement channels — where the bot posts its own messages. /announce lets admins pick a
# channel per kind; without one the old automatic behaviour is used (pot: last channel where the
# pot was fed · tax: pot channel · events: channel where the economy was used last · bank: last !loan channel).
# ---------------------------------------------------------------------------
ANNOUNCE_KINDS = {
    "pot": "🏺 Server Pot draw",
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
    if kind == "pot":
        return bot.get_channel(cfg.get("pot_channel_id", 0))
    if kind == "tax":
        return bot.get_channel(cfg.get("tax_channel_id") or cfg.get("pot_channel_id") or cfg.get("bank_channel_id") or 0)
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
    app_commands.Choice(name="🏺 Server Pot draw", value="pot"),
    app_commands.Choice(name="🕴️ Tax Day", value="tax"),
    app_commands.Choice(name="⚡ Random events", value="events"),
    app_commands.Choice(name="🏦 Bank & debt notices", value="bank"),
    app_commands.Choice(name="📢 Everything", value="all"),
]


@bot.hybrid_group(name="announce", invoke_without_command=True, description="Choose where the bot announces the pot draw, Tax Day, events and bank notices")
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


def _pot_weights(cfg: dict) -> dict:
    """{player: weight} — how much each player fed the pot this round (players from before the weighting count as the smallest feeder)."""
    contrib = cfg.get("pot_contrib", {})
    known = [v for v in contrib.values() if v > 0]
    fallback = min(known) if known else 1
    return {p: max(contrib.get(str(p), 0), fallback) for p in cfg.get("pot_players", [])}


def _pot_pick(weights: dict, n: int) -> list:
    """Draws up to `n` different players, weighted by how much they fed the pot (a bigger feeder is
    likelier to be picked, nobody can win twice). Efraimidis-Spirakis: exact weighted sampling
    without replacement, in log space so astronomically large weights still work."""
    import math
    if not weights:
        return []
    top = max(weights.values())
    keyed = sorted(((math.log(_rng.random() or 1e-12) / (w / top), p) for p, w in weights.items()), reverse=True)
    return [p for _, p in keyed[:max(1, n)]]


def _pot_odds(weights: dict, n: int, trials: int = 800) -> dict:
    """Each player's chance to be among the winners (simulated with the same draw as the real one)."""
    if len(weights) <= n:
        return {p: 1.0 for p in weights}
    hits = {p: 0 for p in weights}
    for _ in range(trials):
        for p in _pot_pick(weights, n):
            hits[p] += 1
    return {p: h / trials for p, h in hits.items()}


@bot.hybrid_command(name="pot", description="See the Server Pot — 10 players share it every day, the more you feed it the likelier you're picked")
async def pot_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    now = time.time()
    last = cfg.get("pot_last_draw") or now
    left = max(0, int(cfg.get("pot_draw_hours", 24) * 3600 - (now - last)))
    crown = cfg.get("crown_owner")
    weights = _pot_weights(cfg)
    n_win = cfg.get("pot_winners", 10)
    odds = _pot_odds(weights, n_win)
    top = sorted(weights, key=lambda p: -weights[p])[:3]
    lines = [f"🏺 **Server Pot: {cfg.get('pot', 0):,}** 🪙 — {len(weights)} players in the draw.",
             f"Next draw in **{left // 3600}h {(left % 3600) // 60}m**. **{n_win} players share it equally** — "
             f"the more you feed the pot, the likelier you're picked (every game loss and fee counts)."]
    if top:
        lines.append("📊 Biggest chances: " + " · ".join(f"<@{p}> **{odds[p] * 100:.0f}%**" for p in top))
    mine = odds.get(ctx.author.id)
    lines.append(f"🎟️ Your chance to be picked: **{mine * 100:.0f}%**" if mine is not None else "🎟️ You're not in this draw yet — lose a bet or pay a fee to join.")
    lines.append(f"👑 Crown of Chaos: {('<@%d>' % crown) if crown else 'nobody yet (find it in `!crate`)'}")
    await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())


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
                await interaction.response.send_message("This trade is over.", ephemeral=True)
                return
            wait = TRADE_LOCK_SECONDS - (time.time() - sess.last_change)
            if wait > 0:
                await interaction.response.send_message(f"⏱️ An offer just changed — check it and press Ready again in {int(wait) + 1}s.", ephemeral=True)
                return
            if interaction.user.id in sess.ready:
                sess.ready.discard(interaction.user.id)  # pressing again un-readies
                await interaction.response.edit_message(embed=_trade_embed(sess), view=self)
                return
            sess.ready.add(interaction.user.id)
            if len(sess.ready) < 2:
                await interaction.response.edit_message(embed=_trade_embed(sess), view=self)
                return
            problem = sess.check()
            if problem:
                sess.changed()
                await interaction.response.edit_message(embed=_trade_embed(sess, note=f"⚠️ {problem} Fix the offer."), view=self)
                return
            sess.apply()
            await self._finish(interaction, "✅ **Trade complete!**\nBoth sides got what was offered.\n\n"
                               + "\n".join(f"**{m.display_name}** gave:\n{_fmt_offer(sess.offers[m.id])}\n" for m in (sess.a, sess.b)))

    @discord.ui.button(label="Cancel", emoji="❌", style=discord.ButtonStyle.danger, row=1)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._finish(interaction, f"❌ Trade cancelled by {interaction.user.display_name}.")

    async def on_timeout(self):
        if self.sess.finished:
            return
        self.sess.end()
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(embed=_trade_embed(self.sess, final="⌛ Trade expired — nothing was exchanged."), view=self)
            except discord.HTTPException:
                pass


class TradeInviteView(discord.ui.View):
    def __init__(self, sess: TradeSession):
        super().__init__(timeout=120)
        self.sess = sess
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id not in (self.sess.a.id, self.sess.b.id):
            await interaction.response.send_message("This isn't your trade.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept", emoji="🤝", style=discord.ButtonStyle.success)
    async def accept_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        sess = self.sess
        if interaction.user.id != sess.b.id:
            await interaction.response.send_message("Only the invited player can accept.", ephemeral=True)
            return
        if sess.finished:
            await interaction.response.send_message("This request is over.", ephemeral=True)
            return
        sess.started = True
        sess.last_change = time.time()
        self.stop()
        view = TradeView(sess)
        view.message = self.message
        await interaction.response.edit_message(embed=_trade_embed(sess), view=view)

    @discord.ui.button(label="Decline", emoji="✖️", style=discord.ButtonStyle.danger)
    async def decline_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.sess.end()
        for child in self.children:
            child.disabled = True
        self.stop()
        who = "declined" if interaction.user.id == self.sess.b.id else "cancelled"
        await interaction.response.edit_message(embed=_trade_embed(self.sess, final=f"✖️ Trade {who} by {interaction.user.display_name}."), view=self)

    async def on_timeout(self):
        if self.sess.finished or self.sess.started:
            return
        self.sess.end()
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(embed=_trade_embed(self.sess, final="⌛ Trade request expired."), view=self)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="trade", description="Trade coins, crates and tokens with another player in a safe two-sided window")
@app_commands.describe(member="Who to trade with")
async def trade_cmd(ctx: commands.Context, member: discord.Member):
    if not await _economy_gate(ctx):
        return
    if member.bot or member.id == ctx.author.id:
        await ctx.send("Pick another player to trade with.")
        return
    for who in (ctx.author, member):
        if who.id in _active_trades:
            await ctx.send(f"{'You are' if who.id == ctx.author.id else who.display_name + ' is'} already in a trade — finish or cancel it first.")
            return
    sess = TradeSession(ctx.author, member)
    _active_trades[ctx.author.id] = sess
    _active_trades[member.id] = sess
    view = TradeInviteView(sess)
    view.message = await ctx.send(content=member.mention, embed=_trade_embed(sess), view=view,
                                  allowed_mentions=discord.AllowedMentions(users=True))


@bot.hybrid_command(name="curse", description="Curse a member: their earnings are halved for 24 hours")
@app_commands.describe(member="Who to curse")
async def curse_cmd(ctx: commands.Context, member: discord.Member):
    if not await _economy_gate(ctx):
        return
    if not await _lock_gate(ctx):
        return
    if member.bot or member.id == ctx.author.id:
        await ctx.send("You can't curse yourself or a bot.")
        return
    cfg = load_economy_config()
    cost, minutes = cfg.get("curse_cost", 500000), cfg.get("curse_minutes", 1440)
    now = time.time()
    if now < get_user_economy(member.id).get("cursed_until", 0.0):
        await ctx.send(f"{member.display_name} is already cursed.")
        return
    me = get_user_economy(ctx.author.id)
    balance = me["balance"]
    if me.get("curse_tokens", 0) > 0:
        set_user_economy(ctx.author.id, curse_tokens=me["curse_tokens"] - 1)  # Curse Token from the shop: free cast
    else:
        if balance < cost:
            await ctx.send(f"A curse costs **{cost:,}** 🪙 (or buy a 🧿 Curse Token in `!shop`) — you have **{balance:,}**.")
            return
        add_coins(ctx.author.id, -cost)
        _pot_feed(ctx.author.id, cost, ctx.channel, rate=1.0)
    set_user_economy(member.id, cursed_until=now + minutes * 60)
    await ctx.send(
        f"🧿 {ctx.author.mention} cursed {member.mention}! Their earnings are **halved for {(str(minutes // 60) + " hours") if minutes % 60 == 0 and minutes >= 60 else (str(minutes) + " minutes")}**. "
        f"(Cursed players can use `!cleanse` to break it.)",
        allowed_mentions=discord.AllowedMentions(users=True),
    )


@bot.hybrid_command(name="cleanse", description="Break a curse on yourself")
async def cleanse_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    if time.time() >= get_user_economy(ctx.author.id).get("cursed_until", 0.0):
        await ctx.send("You're not cursed.")
        return
    cost = cfg.get("cleanse_cost", 1000000)
    balance = get_user_economy(ctx.author.id)["balance"]
    if balance < cost:
        await ctx.send(f"Breaking the curse costs **{cost:,}** 🪙 — you have **{balance:,}**.")
        return
    add_coins(ctx.author.id, -cost)
    _pot_feed(ctx.author.id, cost, ctx.channel, rate=1.0)
    set_user_economy(ctx.author.id, cursed_until=0.0)
    await ctx.send(f"✨ Curse broken for **{cost:,}** 🪙.")


def _crate_price(tier_key: str) -> int:
    cfg = load_economy_config()
    if tier_key == "common":
        return cfg.get("crate_cost", CRATE_TIERS["common"]["price"])
    return cfg.get(f"crate_{tier_key}_cost", CRATE_TIERS[tier_key]["price"])


def _crate_odds_embed() -> discord.Embed:
    embed = discord.Embed(title="📦 Crate odds", color=0xF1C40F,
                          description="Higher tiers cost more and pay more. Items are won **for free**. "
                                      "Buy crates in `!shop` or open one directly: `!crate <tier>`.")
    for key, t in CRATE_TIERS.items():
        money, items = [], []
        for pct, kind, arg in sorted(t["outcomes"], key=lambda o: -o[0]):
            if kind == "nothing":
                money.append(f"**{pct:g}%** nothing")
            elif kind == "coins":
                money.append(f"**{pct:g}%** {_short_num(arg[0])}–{_short_num(arg[1])} 🪙")
            elif kind == "boost":
                money.append(f"**{pct:g}%** 3x boost ({arg // 60}h)" if arg >= 60 else f"**{pct:g}%** 3x boost ({arg}m)")
            elif kind == "jackpot":
                money.append(f"**{pct:g}%** 💎 {_short_num(arg)} 🪙")
            elif kind == "crown":
                money.append(f"**{pct:g}%** 👑 Crown")
            else:
                item = get_shop_item(arg)
                items.append(f"**{pct:g}%** {item['emoji']} {item['name']}" if item else f"**{pct:g}%** {arg}")
        embed.add_field(name=f"{t['emoji']} {t['name']} — {_crate_price(key):,} 🪙", value=" · ".join(money)[:1024], inline=False)
        chunk = ""
        for entry in items:
            if chunk and len(chunk) + len(entry) + 3 > 1000:
                embed.add_field(name="\u200b", value=chunk, inline=False)
                chunk = ""
            chunk = f"{chunk} · {entry}" if chunk else f"🎁 {entry}"
        if chunk:
            embed.add_field(name="\u200b", value=chunk, inline=False)
    embed.set_footer(text="Average payout ≈ 90% of the price · prizes you already own turn into 50% of their price in coins.")
    return embed


async def _crate_prize(user, channel, tier_key: str, prefix: str):
    """Rolls one crate. Returns (text, embed-or-None)."""
    cfg = load_economy_config()
    t = CRATE_TIERS[tier_key]
    price = _crate_price(tier_key)
    outcomes = t["outcomes"]
    _, kind, arg = _rng.choices(outcomes, weights=[o[0] for o in outcomes])[0]
    if kind == "crown" and cfg.get("crown_owner"):
        # the Crown is one-of-a-kind: if someone holds it, you get the biggest coin prize instead
        _, kind, arg = [o for o in outcomes if o[1] == "coins"][-1]
    emoji = t["emoji"]
    if kind == "nothing":
        _pot_feed(user.id, price, channel)
        return f"{emoji} Just dust and cobwebs… nothing inside.", None
    if kind == "coins":
        win = _rng.randint(*arg)
        return f"{emoji} **+{win:,}** 🪙 (Balance: **{add_coins(user.id, win):,}**)", None
    if kind == "jackpot":
        return f"💎 **JACKPOT!** **+{arg:,}** 🪙 (Balance: **{add_coins(user.id, arg):,}**)", None
    if kind == "boost":
        econ = get_user_economy(user.id)
        now = time.time()
        keep_mult = econ.get("boost_mult", 2) if has_active_boost(econ) else 0
        set_user_economy(user.id, boost_until=max(econ["boost_until"], now) + arg * 60, boost_mult=max(3, keep_mult))
        label = f"{arg // 60} hours" if arg >= 60 else f"{arg} minutes"
        return f"⚡ A glowing crystal! **3x earnings for {label}** (added to any boost you have).", None
    if kind == "crown":
        cfg["crown_owner"] = user.id
        save_economy_config(cfg)
        return (f"👑 **THE CROWN OF CHAOS!** {user.mention} found the one-of-a-kind crown! "
                f"Holder gets **+{cfg.get('crown_daily_bonus', 500):,}** 🪙 on every `!daily` — "
                f"but anyone who successfully robs you with `!steal` takes it!"), None
    # kind == "item": a shop item, won for free
    item = get_shop_item(arg)
    if item is None:
        return f"{emoji} **+{price:,}** 🪙 (Balance: **{add_coins(user.id, price):,}**)", None
    ok, kwargs = await _shop_purchase(user, item, prefix, free=True)
    if not ok:
        back = max(1, int(item["price"] * 0.5))
        return (f"🎁 You won **{item['emoji']} {item['name']}** — but you can't use it right now, "
                f"so it turned into **+{back:,}** 🪙 (Balance: **{add_coins(user.id, back):,}**)"), None
    text = f"🎁 **You won {item['emoji']} {item['name']}!**"
    if "content" in kwargs:
        text += f"\n{kwargs['content']}"
    return text, kwargs.get("embed")


@bot.hybrid_command(name="crate", description="Open a mystery crate (Common → Legendary): coins, boosts, shop items… or the Crown")
@app_commands.describe(tier="Which crate to open — one you bought in !shop is used first")
@app_commands.choices(tier=[
    app_commands.Choice(name="📦 Common — 2,500 🪙", value="common"),
    app_commands.Choice(name="🎁 Rare — 15,000 🪙", value="rare"),
    app_commands.Choice(name="💜 Epic — 75,000 🪙", value="epic"),
    app_commands.Choice(name="🌟 Legendary — 100,000 🪙", value="legendary"),
    app_commands.Choice(name="📊 Show all odds", value="info"),
])
async def crate_cmd(ctx: commands.Context, tier: str = "common"):
    tier = (tier or "common").strip().lower()
    if tier in ("info", "odds", "list", "%"):
        if not await _economy_gate(ctx):
            return
        await ctx.send(embed=_crate_odds_embed())
        return
    if tier not in CRATE_TIERS:
        await ctx.send("Pick a tier: `common`, `rare`, `epic`, `legendary` — or `info` to see the odds.")
        return
    if not await _games_gate(ctx):
        return
    t = CRATE_TIERS[tier]
    price = _crate_price(tier)
    econ = get_user_economy(ctx.author.id)
    crates = dict(econ.get("crates") or {})
    if crates.get(tier, 0) > 0:
        crates[tier] -= 1
        if crates[tier] <= 0:
            crates.pop(tier)
        set_user_economy(ctx.author.id, crates=crates)  # a crate from the shop is used first
        header = f"{t['emoji']} Opening your **{t['name']}**…\n"
    else:
        if econ["balance"] < price:
            await ctx.send(f"A {t['name']} costs **{price:,}** 🪙 — you have **{econ['balance']:,}**. (`!crate info` shows the odds.)")
            return
        add_coins(ctx.author.id, -price)
        header = f"{t['emoji']} Opening a **{t['name']}** (**{price:,}** 🪙)…\n"
    prefix = get_effective_prefix(ctx.guild.id if ctx.guild else None)
    text, embed = await _crate_prize(ctx.author, ctx.channel, tier, prefix)
    kwargs = {"allowed_mentions": discord.AllowedMentions(users=True)}
    if embed is not None:
        kwargs["embed"] = embed
    await ctx.send(header + text, **kwargs)


@bot.hybrid_command(name="steal", description="Try to steal VHQCoins from a member — risky!")
@app_commands.describe(member="Who to rob", percent="How much of their coins to go for, in % (max 20). Bigger % = lower chance")
async def steal_cmd(ctx: commands.Context, member: discord.Member, percent: float = None):
    if not await _economy_gate(ctx):
        return
    if not await _lock_gate(ctx):
        return
    if member.bot or member.id == ctx.author.id:
        await ctx.send("Pick someone else to rob.")
        return
    cfg = load_economy_config()
    max_pct = float(cfg.get("steal_max_percent", 20))
    pct = float(percent) if percent is not None else float(cfg.get("steal_default_percent", 10))
    if not (1 <= pct <= max_pct):
        await ctx.send(f"Pick a steal percentage between **1** and **{max_pct:g}** — e.g. `!steal @Name 15`. (The bigger the %, the lower your chance.)")
        return
    now = time.time()
    thief = get_user_economy(ctx.author.id)
    victim = get_user_economy(member.id)
    revenge = now < thief.get("revenge_until", 0.0) and thief.get("revenge_target") == member.id
    cooldown = cfg.get("steal_cooldown_minutes", 30) * 60
    if now - thief.get("last_steal", 0.0) < cooldown and not revenge:
        remaining = int(cooldown - (now - thief.get("last_steal", 0.0)))
        await ctx.send(f"🕵️ Lay low for **{remaining // 60}m {remaining % 60}s** before the next heist.")
        return
    if thief["balance"] < cfg.get("steal_min_thief", 20000):
        await ctx.send(f"You need at least **{cfg.get('steal_min_thief', 20000):,}** 🪙 to risk a heist.")
        return
    # Coins the victim still owes the bank can't be stolen (otherwise alt accounts could funnel loan
    # coins to a main by "getting robbed"): only the part of the wallet above the debt counts.
    victim_net = max(0, victim["balance"] - victim.get("debt", 0))
    if victim_net < cfg.get("steal_min_victim", 20000):
        await ctx.send(f"{member.display_name} needs at least **{cfg.get('steal_min_victim', 20000):,}** 🪙 to be worth robbing.")
        return
    victim_wanted = now < victim.get("wanted_until", 0.0)
    if now < victim.get("protected_until", 0.0) and not victim_wanted:
        await ctx.send(f"🛡️ {member.display_name} is protected (just robbed or insured) — try someone else.")
        return
    set_user_economy(ctx.author.id, last_steal=now)
    if revenge:
        set_user_economy(ctx.author.id, revenge_target=0, revenge_until=0.0)  # revenge is used up
    # The more the victim owns, the harder they are to rob: every power of ten above 1,000 coins
    # costs `steal_wealth_penalty` (default 3%) of chance, never dropping below `steal_min_chance`.
    victim_wealth = max(1, int(victim_net))
    wealth_penalty = max(0, len(str(victim_wealth)) - 4) * cfg.get("steal_wealth_penalty", 0.03)
    base_chance = max(cfg.get("steal_min_chance", 0.03), cfg.get("steal_chance", 0.4) - wealth_penalty)
    # Going for a bigger share is riskier: at the max % your base chance drops to 40% of normal.
    base_chance = max(0.01, base_chance * (1 - 0.6 * (pct / max_pct)))
    chance = min(0.7, base_chance + get_luck_bonus(thief) + (0.25 if victim_wanted else 0.0) + (0.20 if revenge else 0.0))
    bounties = cfg.setdefault("bounties", {})
    if _rng.random() < chance:
        amount = max(1, int(victim_net) * int(round(pct * 100)) // 10000)  # exact integer math, balances can be huge
        add_coins(member.id, -amount)
        new_balance = add_coins(ctx.author.id, amount)
        set_user_economy(member.id, protected_until=now + cfg.get("steal_protect_minutes", 30) * 60,
                         revenge_target=ctx.author.id, revenge_until=now + 600)
        extra = f"\n🩸 {member.display_name} can take **revenge** for 10 minutes: `!steal @{ctx.author.display_name}` (+20% chance, no cooldown)."
        if revenge:
            extra = "\n🩸 Revenge served!"
        if cfg.get("crown_owner") == member.id:
            cfg["crown_owner"] = ctx.author.id
            save_economy_config(cfg)
            extra += "\n👑 …and you snatched the **Crown of Chaos** too!"
        bounty = bounties.pop(str(member.id), 0)
        if bounty:
            add_coins(ctx.author.id, bounty)
            save_economy_config(cfg)
            extra += f"\n💰 …and you collected the **{bounty:,}** 🪙 bounty on their head!"
        streak = thief.get("steal_streak", 0) + 1
        if streak >= 3:
            set_user_economy(ctx.author.id, steal_streak=0, wanted_until=now + 3600)
            extra += f"\n🚨 **{ctx.author.display_name} is now WANTED for 1 hour!** No protection, and everyone has an easier time robbing them."
        else:
            set_user_economy(ctx.author.id, steal_streak=streak)
        await ctx.send(f"🥷 {ctx.author.mention} stole **{amount:,}** 🪙 (**{pct:g}%**) from {member.mention}! (Balance: **{new_balance:,}**){extra}",
                       allowed_mentions=discord.AllowedMentions(users=True))
    else:
        fine = min(thief["balance"], max(50, int(thief["balance"] * 0.15)))
        add_coins(ctx.author.id, -fine)
        fine_to_pot = thief.get("debt", 0) > 0  # loan coins must not flow to another account
        if fine_to_pot:
            _pot_feed(ctx.author.id, fine, ctx.channel, rate=1.0)
        else:
            add_coins(member.id, fine)
        set_user_economy(ctx.author.id, steal_streak=0)
        extra = ""
        bounty = bounties.pop(str(ctx.author.id), 0)
        if bounty:
            add_coins(member.id, bounty)
            save_economy_config(cfg)
            extra = f"\n💰 {member.mention} collects the **{bounty:,}** 🪙 bounty for catching them!"
        await ctx.send(f"🚨 {ctx.author.mention} got caught going for **{pct:g}%** and paid **{fine:,}** 🪙 to "
                       + ("the Server Pot (they owe the bank)" if fine_to_pot else member.mention) + f"!{extra}",
                       allowed_mentions=discord.AllowedMentions(users=True))


@bot.hybrid_command(name="insurance", description="Buy 24 hours of protection against !steal")
async def insurance_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    now = time.time()
    if now < econ.get("wanted_until", 0.0):
        await ctx.send("🚨 Wanted players can't buy insurance.")
        return
    cost, hours = cfg.get("insurance_cost", 500000), cfg.get("insurance_hours", 24)
    if econ["balance"] < cost:
        await ctx.send(f"Insurance costs **{cost:,}** 🪙 — you have **{econ['balance']:,}**.")
        return
    add_coins(ctx.author.id, -cost)
    _pot_feed(ctx.author.id, cost, ctx.channel, rate=1.0)
    until = max(econ.get("protected_until", 0.0), now) + hours * 3600
    set_user_economy(ctx.author.id, protected_until=until)
    await ctx.send(f"🛡️ Insured! Nobody can rob you until <t:{int(until)}:R>. (Fee went into the Server Pot.)")


@bot.hybrid_command(name="bounty", description="Put a bounty on someone's head — or list the bounties")
@app_commands.describe(member="Who gets the bounty", amount="How many VHQCoins to put on them")
async def bounty_cmd(ctx: commands.Context, member: discord.Member = None, amount: int = 0):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    bounties = cfg.setdefault("bounties", {})
    if member is None:
        if not bounties:
            await ctx.send("No bounties right now. Use `!bounty @Name <amount>` to put one on someone.")
            return
        top = sorted(bounties.items(), key=lambda kv: kv[1], reverse=True)[:10]
        lines = [f"<@{uid}> — **{amt:,}** 🪙" for uid, amt in top]
        await ctx.send("💰 **Bounties**\n" + "\n".join(lines) +
                       "\nRob them successfully with `!steal` to collect — or catch them when they fail a heist.",
                       allowed_mentions=discord.AllowedMentions.none())
        return
    minimum = cfg.get("bounty_min", 250000)
    if member.bot or member.id == ctx.author.id:
        await ctx.send("Pick someone else.")
        return
    if _owes_bank(ctx.author.id):
        await ctx.send(_bank_lock_text("put a bounty on someone"))
        return
    me = get_user_economy(ctx.author.id)
    if amount <= 0 and me.get("bounty_tokens", 0) > 0:
        # Bounty Contract from the shop: already paid for, puts the minimum bounty on them
        set_user_economy(ctx.author.id, bounty_tokens=me["bounty_tokens"] - 1)
        amount = minimum
    else:
        if amount < minimum:
            await ctx.send(f"Minimum bounty is **{minimum:,}** 🪙 (or buy a 🎯 Bounty Contract in `!shop`).")
            return
        if me["balance"] < amount:
            await ctx.send(f"You only have **{me['balance']:,}** 🪙.")
            return
        add_coins(ctx.author.id, -amount)
    bounties[str(member.id)] = bounties.get(str(member.id), 0) + amount
    save_economy_config(cfg)
    await ctx.send(
        f"🎯 {ctx.author.mention} put **{amount:,}** 🪙 on {member.mention}'s head! Total bounty: **{bounties[str(member.id)]:,}** 🪙.\n"
        f"Whoever robs them successfully with `!steal` collects it — and if they fail a heist, their victim collects it.",
        allowed_mentions=discord.AllowedMentions(users=True))


@bot.hybrid_command(name="wanted", description="Who is wanted right now (3 successful heists in a row)")
async def wanted(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    now = time.time()
    data = load_economy()
    rows = sorted(((uid, e["wanted_until"]) for uid, e in data.items() if e.get("wanted_until", 0.0) > now),
                  key=lambda r: r[1], reverse=True)[:10]
    if not rows:
        await ctx.send("🚔 Nobody is wanted right now. Three successful `!steal` in a row changes that.")
        return
    await ctx.send("🚨 **Wanted**\n" + "\n".join(f"<@{uid}> — until <t:{int(t)}:R>" for uid, t in rows) +
                   "\nNo protection, and +25% chance to rob them.", allowed_mentions=discord.AllowedMentions.none())


# ---------------------------------------------------------------------------
# Bank: loans with daily interest. Unpaid interest is punished.
# ---------------------------------------------------------------------------
async def _settle_player_debts() -> None:
    """Overdue !lend debts: the borrower loses DOUBLE (can go below 0). The lender receives
    what the borrower can actually pay of it (never more than the borrower had)."""
    cfg = load_economy_config()
    debts = cfg.get("p2p_debts", [])
    now = time.time()
    overdue = [d for d in debts if d["due"] <= now]
    if not overdue:
        return
    for d in overdue:
        penalty = d["amount"] * 2
        b = get_user_economy(d["borrower"])
        from_wallet = min(penalty, max(0, b["balance"]))
        from_vault = min(penalty - from_wallet, max(0, b.get("vault", 0)))
        received = from_wallet + from_vault
        if from_vault:
            set_user_economy(d["borrower"], vault=b["vault"] - from_vault,
                             vault_next_fee=(b.get("vault_next_fee", 0.0) if b["vault"] - from_vault > 0 else 0.0))
        add_coins(d["borrower"], -(penalty - from_vault), allow_negative=True)
        if received:
            add_coins(d["lender"], received)
        debts.remove(d)
        channel = _custom_announce_channel("bank") or bot.get_channel(d.get("channel", 0))
        if channel is not None:
            try:
                await channel.send(
                    f"⏰ <@{d['borrower']}> didn't pay back **{d['amount']:,}** 🪙 to <@{d['lender']}> in time and **loses {penalty:,}** 🪙! "
                    f"<@{d['lender']}> receives **{received:,}** 🪙.",
                    allowed_mentions=discord.AllowedMentions(users=True))
            except discord.HTTPException:
                pass
    save_economy_config(cfg)


async def _bank_loop():
    """Every day each debtor is charged interest. If they can't pay it in full: they pay what
    they have, the unpaid part gets a 50% penalty added to the debt, they are cursed (earnings
    halved) for 1h per missed day, and after 3 missed days in a row the bank sends bounty
    hunters: WANTED for 6 hours (no protection, easier to rob)."""
    await bot.wait_until_ready()
    while True:
        await asyncio.sleep(60)
        try:
            now = time.time()
            cfg = load_economy_config()
            rate = cfg.get("bank_interest", 0.10)
            notes = []
            for uid, e in list(load_economy().items()):
                debt = e.get("debt", 0)
                if debt <= 0 or e.get("bank_next_due", 0.0) > now:
                    continue
                uid_i = int(uid)
                interest = max(1, int(debt * rate))
                balance = max(0, e.get("balance", 0))
                vault = max(0, e.get("vault", 0))
                if balance + vault >= interest:
                    # wallet first, then the vault — hiding coins there doesn't dodge the bank
                    from_wallet = min(balance, interest)
                    from_vault = interest - from_wallet
                    if from_wallet:
                        add_coins(uid_i, -from_wallet)
                    if from_vault:
                        set_user_economy(uid_i, vault=vault - from_vault, vault_next_fee=(e.get("vault_next_fee", 0.0) if vault - from_vault > 0 else 0.0))
                    set_user_economy(uid_i, bank_next_due=now + 86400, missed_payments=0)
                    continue
                add_coins(uid_i, -balance)
                if vault:
                    set_user_economy(uid_i, vault=0, vault_next_fee=0.0)
                unpaid = interest - balance - vault
                missed = e.get("missed_payments", 0) + 1
                updates = dict(
                    debt=debt + int(unpaid * 1.5),
                    bank_next_due=now + 86400,
                    missed_payments=missed,
                    cursed_until=max(e.get("cursed_until", 0.0), now) + min(missed, 24) * 3600,
                )
                text = f"🏦 <@{uid_i}> couldn't pay the daily interest — **{unpaid:,}** 🪙 unpaid (+50% penalty). Earnings halved (cursed)."
                if missed >= 3:
                    updates["wanted_until"] = now + 6 * 3600
                    updates["protected_until"] = 0.0
                    text += f" **{missed} missed days — the bank sent bounty hunters: WANTED for 6 hours!**"
                set_user_economy(uid_i, **updates)
                notes.append(text)
            _charge_vault_fees()
            await _settle_player_debts()
            if notes:
                channel = _announce_channel("bank")
                if channel is not None:
                    await channel.send("\n".join(notes)[:1900], allowed_mentions=discord.AllowedMentions(users=True))
        except Exception as e:
            print(f"[bank] interest run failed: {e!r}")


@bot.hybrid_command(name="bank", description="See your bank loan, daily interest and the loan rules")
async def bank(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    rate = cfg.get("bank_interest", 0.10)
    limit = cfg.get("bank_loan_max", 20000)
    debt = econ.get("debt", 0)
    if debt <= 0:
        await ctx.send(f"🏦 You owe nothing. Borrow up to **{limit:,}** 🪙 with `!loan <amount>` — "
                       f"**{rate * 100:.0f}%** interest is charged **every day**. Miss it and the bank punishes you.")
        return
    due = econ.get("bank_next_due", 0.0)
    await ctx.send(
        f"🏦 **Debt: {debt:,}** 🪙 — daily interest **{max(1, int(debt * rate)):,}** 🪙 (next charge <t:{int(due)}:R>).\n"
        f"Missed payments in a row: **{econ.get('missed_payments', 0)}**. Pay it off with `!repay <amount|all>`."
    )


@bot.hybrid_command(name="loan", description="Borrow VHQCoins from the bank — daily interest, punishment if unpaid")
@app_commands.describe(amount="How many VHQCoins to borrow")
async def loan_cmd(ctx: commands.Context, amount: int):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    econ = get_user_economy(ctx.author.id)
    low, limit, rate = cfg.get("bank_loan_min", 500), cfg.get("bank_loan_max", 20000), cfg.get("bank_interest", 0.10)
    debt = econ.get("debt", 0)
    if econ.get("missed_payments", 0) > 0:
        await ctx.send("🏦 The bank won't lend to you while you have missed payments. Pay your debt first.")
        return
    if amount < low:
        await ctx.send(f"Minimum loan is **{low:,}** 🪙.")
        return
    if debt + amount > limit:
        await ctx.send(f"Your total debt can't exceed **{limit:,}** 🪙 — you can still borrow **{max(0, limit - debt):,}**.")
        return
    updates = dict(debt=debt + amount)
    if debt <= 0:
        updates["bank_next_due"] = time.time() + 86400
    set_user_economy(ctx.author.id, **updates)
    cfg["bank_channel_id"] = ctx.channel.id
    save_economy_config(cfg)
    new_balance = add_coins(ctx.author.id, amount)
    await ctx.send(
        f"🏦 Loan approved: **+{amount:,}** 🪙 (Balance: **{new_balance:,}**). Total debt **{debt + amount:,}** 🪙.\n"
        f"⚠️ The bank charges **{rate * 100:.0f}%** of your debt **every 24h**. If you can't pay, the unpaid part gets a 50% penalty, "
        f"your earnings are halved, and after 3 missed days you're WANTED. Repay with `!repay`."
    )


@bot.hybrid_command(name="repay", description="Pay back your bank loan")
@app_commands.describe(amount='How much to repay — a number or "all"')
async def repay_cmd(ctx: commands.Context, amount: str = "all"):
    if not await _economy_gate(ctx):
        return
    econ = get_user_economy(ctx.author.id)
    debt = econ.get("debt", 0)
    if debt <= 0:
        await ctx.send("🏦 You don't owe the bank anything.")
        return
    if amount.strip().lower() == "all":
        pay = min(debt, econ["balance"])
    else:
        try:
            pay = int(amount.replace(",", ""))
        except ValueError:
            await ctx.send('Give a number or `all`.')
            return
    if pay <= 0:
        await ctx.send("Nothing to pay — you have no coins or gave an invalid amount.")
        return
    if pay > econ["balance"]:
        await ctx.send(f"You only have **{econ['balance']:,}** 🪙.")
        return
    pay = min(pay, debt)
    add_coins(ctx.author.id, -pay)
    left = debt - pay
    updates = dict(debt=left)
    if left <= 0:
        updates.update(bank_next_due=0.0, missed_payments=0)
    set_user_economy(ctx.author.id, **updates)
    await ctx.send(f"🏦 Paid **{pay:,}** 🪙. " + ("Debt cleared! ✅" if left <= 0 else f"Still owed: **{left:,}** 🪙."))


@bot.hybrid_command(name="lock", description="(Admins) Lock or unlock gambling and heists in this channel")
async def lock_cmd(ctx: commands.Context):
    allowed = ctx.author.id in OWNER_IDS or await ctx.bot.is_owner(ctx.author) \
        or bool(ctx.guild and ctx.author.guild_permissions.manage_channels)
    if not allowed:
        await ctx.send("👑 You need the **Manage Channels** permission for this.")
        return
    cfg = load_economy_config()
    locked = cfg.setdefault("locked_channels", [])
    if ctx.channel.id in locked:
        locked.remove(ctx.channel.id)
        text = "🔓 Gambling and heists are **unlocked** in this channel."
    else:
        locked.append(ctx.channel.id)
        text = ("🔒 Gambling and heists are **locked** in this channel: no coin games, `!crate`, `!steal`, "
                "`!curse`, `!crime` or `!lend`. Run `!lock` again to unlock.")
    save_economy_config(cfg)
    await ctx.send(text)


# ---------------------------------------------------------------------------
# Player-to-player debt: lend coins, they must be returned in time or the borrower loses double.
# ---------------------------------------------------------------------------
class LendView(discord.ui.View):
    def __init__(self, lender_id: int, borrower_id: int, amount: int, hours: int, channel_id: int):
        super().__init__(timeout=60)
        self.lender_id, self.borrower_id, self.amount, self.hours, self.channel_id = lender_id, borrower_id, amount, hours, channel_id
        self.done = False
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.borrower_id:
            await interaction.response.send_message("This offer isn't for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept loan", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            return
        self.done = True
        self.stop()
        if get_user_economy(self.lender_id)["balance"] < self.amount:
            await interaction.response.edit_message(content="❌ The lender no longer has enough coins.", view=None)
            return
        if _owes_bank(self.lender_id):
            await interaction.response.edit_message(content="❌ The lender owes the bank right now and can't lend coins.", view=None)
            return
        cfg = load_economy_config()
        debts = cfg.setdefault("p2p_debts", [])
        if sum(1 for d in debts if d["borrower"] == self.borrower_id) >= cfg.get("p2p_max_open", 3):
            await interaction.response.edit_message(content="❌ You already have too many open debts.", view=None)
            return
        add_coins(self.lender_id, -self.amount)
        add_coins(self.borrower_id, self.amount)
        debt_id = cfg.get("p2p_next_id", 1)
        cfg["p2p_next_id"] = debt_id + 1
        due = time.time() + self.hours * 3600
        debts.append({"id": debt_id, "lender": self.lender_id, "borrower": self.borrower_id,
                      "amount": self.amount, "due": due, "channel": self.channel_id})
        save_economy_config(cfg)
        await interaction.response.edit_message(
            content=(f"🤝 <@{self.borrower_id}> borrowed **{self.amount:,}** 🪙 from <@{self.lender_id}> (debt **#{debt_id}**).\n"
                     f"Pay it back with `!payback @lender` before <t:{int(due)}:R> — or you lose **{self.amount * 2:,}** 🪙 (double!)."),
            view=None, allowed_mentions=discord.AllowedMentions(users=True))

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            return
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="❌ Loan declined.", view=None)

    async def on_timeout(self):
        if not self.done and self.message:
            try:
                await self.message.edit(content="⌛ Loan offer expired.", view=None)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="lend", description="Lend coins to someone — they must return them in time or lose double")
@app_commands.describe(member="Who to lend to", amount="How many VHQCoins", hours="Hours they get to pay back (1-72)")
async def lend(ctx: commands.Context, member: discord.Member, amount: int, hours: int = 24):
    if not await _economy_gate(ctx):
        return
    if not await _lock_gate(ctx):
        return
    cfg = load_economy_config()
    low = cfg.get("p2p_min", 100)
    if member.bot or member.id == ctx.author.id:
        await ctx.send("Pick someone else.")
        return
    if amount < low:
        await ctx.send(f"Minimum loan is **{low:,}** 🪙.")
        return
    if _owes_bank(ctx.author.id):
        await ctx.send(_bank_lock_text("lend coins to others"))
        return
    if not 1 <= hours <= 72:
        await ctx.send("The time limit has to be between **1 and 72 hours**.")
        return
    balance = get_user_economy(ctx.author.id)["balance"]
    if balance < amount:
        await ctx.send(f"You only have **{balance:,}** 🪙.")
        return
    view = LendView(ctx.author.id, member.id, amount, hours, ctx.channel.id)
    view.message = await ctx.send(
        f"💸 {member.mention}, {ctx.author.mention} offers you **{amount:,}** 🪙 — you must pay it back within **{hours}h**.\n"
        f"⚠️ If you don't, you **lose {amount * 2:,}** 🪙 (double) — it can even push you below 0.",
        view=view, allowed_mentions=discord.AllowedMentions(users=True))


@bot.hybrid_command(name="payback", description="Pay back coins you borrowed from a member")
@app_commands.describe(lender="Who you borrowed from")
async def payback(ctx: commands.Context, lender: discord.Member):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    debts = cfg.setdefault("p2p_debts", [])
    mine = sorted((d for d in debts if d["borrower"] == ctx.author.id and d["lender"] == lender.id), key=lambda d: d["due"])
    if not mine:
        await ctx.send(f"You don't owe {lender.display_name} anything.")
        return
    debt = mine[0]
    balance = get_user_economy(ctx.author.id)["balance"]
    if balance < debt["amount"]:
        await ctx.send(f"You owe **{debt['amount']:,}** 🪙 but only have **{balance:,}**.")
        return
    add_coins(ctx.author.id, -debt["amount"])
    add_coins(lender.id, debt["amount"])
    debts.remove(debt)
    save_economy_config(cfg)
    await ctx.send(f"✅ {ctx.author.mention} paid back **{debt['amount']:,}** 🪙 to {lender.mention}. Debt #{debt['id']} cleared.",
                   allowed_mentions=discord.AllowedMentions(users=True))


@bot.hybrid_command(name="debts", description="Your open player debts — what you owe and what others owe you")
async def debts_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    debts = load_economy_config().get("p2p_debts", [])
    owe = [d for d in debts if d["borrower"] == ctx.author.id]
    owed = [d for d in debts if d["lender"] == ctx.author.id]
    if not owe and not owed:
        await ctx.send("You have no open player debts. Lend with `!lend @Name <amount> <hours>`.")
        return
    lines = []
    for d in owe:
        lines.append(f"🔻 You owe <@{d['lender']}> **{d['amount']:,}** 🪙 — due <t:{int(d['due'])}:R> (miss it = lose **{d['amount'] * 2:,}**)")
    for d in owed:
        lines.append(f"🔺 <@{d['borrower']}> owes you **{d['amount']:,}** 🪙 — due <t:{int(d['due'])}:R>")
    await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())


@bot.hybrid_command(name="removemoney", description="Owner only: remove VHQCoins from a member")
@app_commands.describe(member="Who to take coins from", amount='How many coins (a number, or "all")')
@app_commands.default_permissions(administrator=True)
@owner_only()
async def removemoney(ctx: commands.Context, member: discord.Member, amount: str):
    """Owner-only (slash or !removemoney). Takes coins from anyone, can push them below 0.
    Usage: /removemoney @Name 5000   or   !removemoney @Name all"""
    raw = amount.strip().lower().replace(",", "").replace("_", "").replace(".", "")
    if raw == "all":
        amt = max(0, get_user_economy(member.id)["balance"])
    elif raw.isdigit():
        amt = int(raw)
    else:
        await _safe_ctx_send(ctx, content="Give a number above 0 (or `all`).", ephemeral=True)
        return
    if amt <= 0:
        await _safe_ctx_send(ctx, content="Give an amount above 0.", ephemeral=True)
        return
    new_balance = add_coins(member.id, -amt, allow_negative=True)
    await _safe_ctx_send(ctx, content=f"🪙 Removed **{amt:,}** VHQCoins from {member.mention}. (Balance: **{new_balance:,}**)",
                         ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# key, emoji, menu label, menu description, embed title, page
# page = {"intro": short text, "fields": [(section title, [(command, what it does), ...]), ...], "notes": [..]}
HELP_PAGES = [
    ("home", "📖", "Overview", "Start here", "📖 VHQCoins help", {
        "intro": "Earn coins, gamble them, rob people, borrow and survive random events.\n"
                 "**Pick a topic in the menu below** — or jump straight to it with `!help <topic>`.",
        "fields": [
            ("💰 Earn", [("!daily !weekly !work !beg !crime !luck", "free & risky coins")]),
            ("🎰 Games", [("!cf !slots !roulette !highlow !blackjack !duel", "gamble your coins")]),
            ("🥷 PvP", [("!steal !bounty !wanted", "rob people, hunt bounties")]),
            ("🧿 Curses & Protection", [("!curse !cleanse !insurance", "also sold in !shop")]),
            ("🤝 Trading", [("!trade @Name", "swap coins, crates & tokens safely")]),
            ("🏦 Bank", [("!loan !repay !lend !payback !deposit !withdraw !vault", "loans & safe storage")]),
            ("📦 Extras", [("!crate <tier> · !crate info · !pot · !event", "4 crate tiers, Server Pot, random events")]),
            ("🛒 Shop & Stats", [("!shop !stats !leaderboard !give", "presets, services, crates, boosts")]),
            ("🛠️ Admin", [("!lock + owner commands", "see the Admin topic")]),
        ],
        "notes": ["Topics: `earn` · `games` · `steal` · `curses` · `trade` · `crate` · `events` · `bank` · `shop` · `admin`"],
    }),
    ("earn", "💰", "Earning", "daily, work, crime, luck…", "💰 Earning coins", {
        "intro": "Everything that pays you, from safest to riskiest.",
        "fields": [
            ("Free coins", [
                ("!daily · !weekly", "free reward, long cooldown"),
                ("!work", "quick shift, always pays"),
                ("!beg", "small reward, short cooldown, can come up empty"),
                ("Chatting", "drips small amounts of coins now and then"),
            ]),
            ("Risky", [
                ("!crime", "big reward — if you're busted you pay **10–30%** of your balance"),
                ("!luck", "once a day: 1–10 luck points for 1h, each = +1% edge on crime, cf and more"),
            ]),
            ("Info & sharing", [
                ("!stats (!balance)", "balance, luck, boosts, cooldowns"),
                ("!leaderboard (!lb)", "richest players, pages + **📍 My rank**"),
                ("!give @Name <amount>", "send coins to someone"),
            ]),
        ],
        "notes": ["**Multipliers:** shop boosts, the crate's 3x boost and Happy Hour make you earn more. A **curse** halves your earnings."],
    }),
    ("games", "🎰", "Games", "cf, slots, roulette, highlow…", "🎰 Games", {
        "intro": "Every **lost bet** puts a share into the Server Pot. Admins can lock channels with `!lock`.\n"
                 "🎲 Results come from unpredictable randomness — odds are never exactly the same twice, and the house cools down hot streaks.",
        "fields": [
            ("Solo", [
                ("!cf <amount|all|half> heads/tails", "win doubles your bet · 🌟 golden coin = triple · ☠️ cursed coin always loses"),
                ("!slots <amount>", "match symbols · 🌪️ Chaos can ×1.5 or halve your win"),
                ("!highlow <amount>", "guess Higher / Lower / Same on a number 1–10 — fair odds"),
                ("!blackjack (!bj)", "a hand against the dealer"),
            ]),
            ("Multiplayer", [
                ("!roulette", "30-second table — everyone picks Red, Black or Green"),
                ("!duel start|join <amount>", "equal chance for everyone, winner takes the pot"),
            ]),
        ],
        "notes": [],
    }),
    ("steal", "🥷", "Heists & PvP", "steal, wanted, bounty", "🥷 Heists & PvP", {
        "intro": "Rob other players — carefully. Coins in your **vault** can't be stolen.",
        "fields": [
            ("!steal @Name", [
                ("Choose your %", "`!steal @Name 15` — go for **1–20%** of their coins (default 10%). **The bigger the %, the lower your chance**"),
                ("Chance", "**40%** base, +luck. **The richer the target, the lower the chance** (−3% per power of ten above 1,000 🪙, min 3%)"),
                ("Win / lose", "win the % you picked, no cap · fail = you pay them **15%** of yours"),
                ("Rules", "30 min cooldown · you **and** your target need **20,000** 🪙 · victim is protected 30 min after being robbed"),
            ]),
            ("Revenge & Wanted", [
                ("🩸 Revenge", "after being robbed: **10 min**, **+20%** chance, **no cooldown**, once"),
                ("🚨 Wanted", "**3 wins in a row** = wanted for 1h: no protection, everyone gets **+25%** on you. `!wanted` lists them"),
            ]),
            ("🎯 !bounty @Name <amount>", [
                ("Bounty", "min **250,000** 🪙 · whoever robs them collects it · `!bounty` alone lists all"),
                ("🎯 Bounty Contract (shop)", "prepaid — `!bounty @Name` with no amount puts 250,000 🪙 on them"),
            ]),
        ],
        "notes": ["Want protection? See **Curses & Protection** (`!help curses`)."],
    }),
    ("curses", "🧿", "Curses & Protection", "curse, cleanse, insurance", "🧿 Curses & Protection", {
        "intro": "Mess with other players — or shield yourself. All three are also sold in the `!shop`.",
        "fields": [
            ("🧿 Curse", [
                ("!curse @Name", "**500,000** 🪙 — their earnings are **halved for 24h**"),
                ("Curse Token (shop)", "buy it once, then your next `!curse` is **free**"),
            ]),
            ("✨ Cleanse", [
                ("!cleanse", "**1,000,000** 🪙 — breaks a curse on yourself (also in the shop)"),
            ]),
            ("🛡️ Insurance", [
                ("!insurance", "**500,000** 🪙 — **24h** protection from `!steal` (also in the shop). Wanted players can't buy it"),
            ]),
        ],
        "notes": ["All fees go into the Server Pot."],
    }),
    ("trade", "🤝", "Trading", "swap coins, crates & tokens", "🤝 Trading", {
        "intro": "`!trade @Name` opens a **two-sided trade window**: your offer on the left, theirs on the right.",
        "fields": [
            ("How it works", [
                ("1. Invite", "they press **Accept**"),
                ("2. Offer", "**💰 Add coins** (`250k`, `1.5m`, `all`…) and the **➕ menu** for Curse Tokens, Bounty Contracts and crates"),
                ("3. Ready", "both press **✅ Ready** — the swap happens instantly. Changing an offer un-readies both, and Ready is locked for 3s after a change"),
            ]),
            ("Safety", [
                ("Re-checked", "right before the swap everything is verified again — nobody can offer what they don't own"),
                ("Not tradable", "vault coins, shop perks/presets (claimed via ticket), boosts and badges"),
            ]),
        ],
        "notes": ["Trades expire after 5 minutes of inactivity. One trade at a time per player."],
    }),
    ("crate", "📦", "Crate, Pot & Crown", "crates, odds, server pot, crown", "📦 Crates, Pot & Crown", {
        "intro": "Open with `!crate <tier>` (in a games channel) or buy crates in `!shop` and open them later. `!crate info` shows **all odds in %**.\n"
                 "A crate can drop items worth **more than it costs** — the pricier the crate, the bigger the prizes.",
        "fields": [
            ("📦 Crate tiers", [
                ("📦 Common — 2,500 🪙", "coins up to 7K · 3x boost 30m · 7 cheap prizes (even a free bonus crate) · 💎 20K jackpot"),
                ("🎁 Rare — 15,000 🪙", "coins up to 45K · 3x boost 2h · 14 prizes: badge, passes, services… + Common/Rare crates · 💎 150K jackpot"),
                ("💜 Epic — 75,000 🪙", "coins up to 220K · 3x boost 6h · 19 prizes: services, packs, boosts, curse/insurance… + Rare/Epic crates · 💎 750K jackpot"),
                ("🌟 Legendary — 100,000 🪙", "coins up to 320K · 3x boost 12h · 21 prizes incl. **presets (1.2% each)**, packs, Mentor Session, Project File + higher crates · 💎 1M jackpot"),
            ]),
            ("👑 Crown of Chaos", [
                ("Only one — 0.5% in every crate", "holder gets **+500** 🪙 on every `!daily` · robbed successfully with `!steal` = crown is taken"),
            ]),
            ("🏺 Server Pot — !pot", [
                ("Fills with", "**25% of lost bets**, empty crates + fees (curse, cleanse, insurance, taxes, fines)"),
                ("Payout", "once a day **10 players** share the pot equally — **the more you fed it, the likelier you're picked** (`!pot` shows your chance)"),
            ]),
        ],
        "notes": ["Balanced: every crate pays back ~**90%** of its price on average. Items from crates are **free**; ones you already own turn into **50%** of their price in coins."],
    }),
    ("events", "⚡", "Random events", "Sudden events that pop up", "⚡ Random events", {
        "intro": "Random events pop up about every **3 hours** while people use the economy, in the channel where it was last used (never in locked channels). Be quick! **Tax Day** is the exception: it's scheduled and announced.",
        "fields": [
            ("🕴️ Tax Day (weekly, not random)", [("Everyone above 100K in the wallet", "progressive **2–8%** into the Pot. You get a **DM warning** 24h and 1h ahead (`/taxdm` turns it off). **Vault coins are exempt** — `!tax` shows what you'd owe")]),
            ("🌧️ Coin Rain", [("First 5 to press 💰", "**200–800** 🪙 each")]),
            ("🎉 Happy Hour", [("Everyone", "**double earnings** for 15 minutes")]),
            ("🚔 Police Raid", [("Only if someone is wanted", "wanted players pay **15%** into the Pot")]),
            ("🎁 Mysterious Donor", [("Free", "**500–2,000** 🪙 dropped into the Pot")]),
        ],
        "notes": [],
    }),
    ("bank", "🏦", "Bank & debts", "loan, vault, lend, payback", "🏦 Bank, vault & debts", {
        "intro": "Borrow, lend and hide coins safely.",
        "fields": [
            ("🏦 Bank loan", [
                ("!loan <amount>", "borrow **500–20,000** 🪙 in total, instantly"),
                ("!bank · !repay <amount|all>", "check your debt · pay it back"),
                ("Interest", "**10%** every 24h. Can't pay? **+50%** penalty, earnings halved, **WANTED** after 3 missed days"),
                ("🔒 Loan lock", "while you owe the bank you **can't give, trade, lend, duel or put bounties**, a failed `!steal` pays the Pot, and coins up to your debt **can't be stolen**. Repay with `!repay all` (stops alt-account loan farming)"),
            ]),
            ("🤝 Player debts", [
                ("!lend @Name <amount> <hours>", "offer a loan (min 100 🪙, 1–72h) — they press **Accept**"),
                ("!payback @you · !debts", "pay on time or **lose double** · list open debts"),
            ]),
            ("🔒 Vault", [
                ("!deposit · !withdraw <amount|all|half>", "coins in the vault are **safe from !steal**, Tax Day and Raids"),
                ("!vault", "private view (only you see it)"),
                ("Fees", "**2% per day**, charged for the time your coins sat there (withdrawing right before the daily charge doesn't dodge it) + **0.25%** withdraw fee · max **50%** of your wealth"),
            ]),
        ],
        "notes": ["While you're in the minus you can't bet or buy — new earnings fill the hole first."],
    }),
    ("shop", "🛒", "Shop", "presets, edit services, crates, boosts", "🛒 Shop", {
        "intro": "`!shop` — one section per category, cheapest first. Pick an item in a **menu**, then press **Buy**. Or: `!shop <item name>`.",
        "fields": [
            ("🎞️ Presets & Packs", [("Edit resources", "AE Presets · AM Presets (Zexo) · SFX Pack · Transition Pack · Color Presets (CC) · Project File")]),
            ("🎓 Edit Services", [("Help for your edits", "Shoutout · Feedback Priority · Rating Slot · Honorable Uploads · Mentor Session · Resubmit Pass")]),
            ("📦 Crates", [("4 tiers", "Common · Rare · Epic · Legendary — stored until you open them with `!crate <tier>`")]),
            ("⚡ Boosts & PvP", [("Items", "Luck Refill · Passive Boost · Triple Earner · Curse Token · Cleanse · Insurance · Bounty Contract")]),
            ("🎨 Cosmetics", [("Items", "VIP Badge · Custom Role")]),
        ],
        "notes": ["Presets, packs and services are **real rewards** — **screenshot the receipt** and open a ticket to claim them.", "*VHQCoins are virtual and have no real-world value.*"],
    }),
    ("admin", "🛠️", "Admin", "lock, owner commands", "🛠️ Admin", {
        "intro": "",
        "fields": [
            ("Admins", [
                ("!lock", "needs **Manage Channels** — toggles gambling & heists in this channel (coin games, crate, steal, curse, crime, lend)"),
                ("/announce set|reset|show", "needs **Manage Server** — pick the channel for the Server Pot draw, Tax Day, random events and bank notices (or `Everything`)"),
            ]),
            ("Owner only", [
                ("/removemoney @Name <amount|all>", "take coins from anyone"),
                ("/serverreset", "wipe everyone's coins (backup is posted first)"),
                ("!addmoney · !event · !backup · !restore", "mint coins · trigger events · save / restore data"),
            ]),
        ],
        "notes": [],
    }),
]
_HELP_BY_KEY = {p[0]: p for p in HELP_PAGES}
_HELP_ALIASES = {
    "events": "events", "event": "events", "random": "events", "random events": "events", "special": "events",
    "earn": "earn", "earning": "earn", "money": "earn", "games": "games", "game": "games", "gambling": "games", "casino": "games",
    "steal": "steal", "pvp": "steal", "heist": "steal", "heists": "steal", "wanted": "steal", "bounty": "steal",
    "curse": "curses", "curses": "curses", "cleanse": "curses", "insurance": "curses", "protection": "curses",
    "crate": "crate", "pot": "crate", "crown": "crate",
    "bank": "bank", "debt": "bank", "debts": "bank", "loan": "bank", "lend": "bank", "vault": "bank",
    "trade": "trade", "trading": "trade", "swap": "trade",
    "shop": "shop", "admin": "admin", "owner": "admin", "lock": "admin", "home": "home",
}


def _help_embed(key: str) -> discord.Embed:
    _, emoji, label, _, title, page = _HELP_BY_KEY[key]
    embed = discord.Embed(title=title, description=page.get("intro") or None, color=0x5865F2)
    for name, rows in page["fields"]:
        value = "\n".join(f"`{cmd}` — {desc}" if key == "home" or cmd.startswith(("!", "/")) else f"**{cmd}** — {desc}" for cmd, desc in rows)
        embed.add_field(name=name, value=value[:1024], inline=False)
    if page.get("notes"):
        embed.add_field(name="\u200b", value="\n".join(page["notes"])[:1024], inline=False)
    embed.set_footer(text="Use the menu below to switch topic.")
    return embed


class _HelpSelect(discord.ui.Select):
    def __init__(self, current: str):
        options = [
            discord.SelectOption(label=label, value=key, description=desc, emoji=emoji, default=(key == current))
            for key, emoji, label, desc, _, _ in HELP_PAGES
        ]
        super().__init__(placeholder="📖 Choose a topic…", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        for opt in self.options:
            opt.default = (opt.value == key)
        await interaction.response.edit_message(embed=_help_embed(key), view=self.view)


class HelpView(discord.ui.View):
    def __init__(self, author_id: int, current: str = "home"):
        super().__init__(timeout=300)
        self.author_id = author_id
        self.message = None
        self.add_item(_HelpSelect(current))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `!help` yourself to get your own menu.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="help", description="Everything the VHQCoins economy can do — pick a topic from the menu")
@app_commands.describe(topic="Optional: earn, games, steal, curses, trade, crate, events, bank, shop or admin")
async def help_cmd(ctx: commands.Context, *, topic: str = None):
    key = _HELP_ALIASES.get((topic or "home").strip().lower(), "home")
    view = HelpView(ctx.author.id, key)
    view.message = await ctx.send(embed=_help_embed(key), view=view)


# ---------------------------------------------------------------------------
# Sudden events — pop up at random in the channel where the economy was used last.
# ---------------------------------------------------------------------------
class _RainView(discord.ui.View):
    def __init__(self, slots: int):
        super().__init__(timeout=45)
        self.slots, self.winners = slots, {}

    @discord.ui.button(label="💰 Grab!", style=discord.ButtonStyle.success)
    async def grab(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        if uid in self.winners:
            await interaction.response.send_message("You already grabbed some.", ephemeral=True)
            return
        if len(self.winners) >= self.slots:
            await interaction.response.send_message("Too late — it's all gone!", ephemeral=True)
            return
        amount = _rng.randint(200, 800)
        add_coins(uid, amount)
        self.winners[uid] = amount
        await interaction.response.send_message(f"You grabbed **{amount:,}** 🪙!", ephemeral=True)
        if len(self.winners) >= self.slots:
            self.stop()


# "tax" has weight 0: Tax Day is no longer a random surprise — it runs on a weekly, announced schedule
# (see _tax_day_tick). !event tax still lets the owner trigger a collection by hand.
EVENT_WEIGHTS = {"tax": 0, "rain": 3, "happy": 2, "raid": 1.5, "donation": 2}


# ---------------------------------------------------------------------------
# 🕴️ Tax Day — a weekly, announced, progressive wealth tax (replaces the random Tax Collector).
# * Fixed schedule (default every 168h), announced 24h and 1h ahead — no surprises.
# * Applies to everyone whose WALLET is above the first bracket, not just a lucky few.
# * Marginal brackets like a real income tax: only the part inside each bracket is taxed.
# * Vault coins are exempt, so you can see it coming and prepare. Everything goes into the Server Pot.
# ---------------------------------------------------------------------------
TAX_DEFAULT_BRACKETS = [[100_000, 20_000], [1_000_000, 40_000], [10_000_000, 60_000], [100_000_000, 80_000]]  # [from, parts per million]


def _tax_brackets(cfg: dict) -> list:
    return sorted(([int(a), int(b)] for a, b in cfg.get("tax_brackets", TAX_DEFAULT_BRACKETS)), key=lambda r: r[0])


def _tax_due(balance: int, brackets: list) -> int:
    """Marginal tax on a wallet (exact integer math — balances can be astronomically large)."""
    if balance <= brackets[0][0]:
        return 0
    tax = 0
    for i, (low, ppm) in enumerate(brackets):
        if balance <= low:
            break
        top = balance if i + 1 == len(brackets) else min(balance, brackets[i + 1][0])
        tax += (top - low) * ppm // 1_000_000
    return tax


def _tax_brackets_text(brackets: list) -> str:
    lines = []
    for i, (low, ppm) in enumerate(brackets):
        upper = f"–{_short_num(brackets[i + 1][0])}" if i + 1 < len(brackets) else "+"
        lines.append(f"• **{_short_num(low)}{upper}** 🪙 → **{ppm / 10_000:g}%**")
    return "\n".join(lines)


async def _collect_tax(channel, scheduled: bool = True) -> bool:
    cfg = load_economy_config()
    brackets = _tax_brackets(cfg)
    now = time.time()
    payers = [(int(u), _tax_due(e.get("balance", 0), brackets)) for u, e in load_economy().items()]
    payers = sorted(((u, t) for u, t in payers if t > 0), key=lambda r: -r[1])
    if scheduled:
        cfg["tax_next"] = now + cfg.get("tax_interval_hours", 168) * 3600
        cfg["tax_warn_24"] = cfg["tax_warn_1"] = False
        save_economy_config(cfg)
    if not payers:
        await channel.send("🕴️ **TAX DAY!** Nobody has more than "
                           f"**{brackets[0][0]:,}** 🪙 in their wallet — the taxman leaves empty-handed.")
        return True
    total = 0
    for uid, tax in payers:
        add_coins(uid, -tax)
        _pot_feed(uid, tax, None, rate=1.0)
        total += tax
    top = "\n".join(f"{i}. <@{u}> — **{t:,}** 🪙" for i, (u, t) in enumerate(payers[:5], 1))
    await channel.send(
        f"🕴️ **TAX DAY!** The taxman collected **{total:,}** 🪙 from **{len(payers)}** players "
        f"(vault coins are exempt) — all of it went into the Server Pot (`!pot`).\n**Biggest payers:**\n{top}",
        allowed_mentions=discord.AllowedMentions.none())
    return True


async def _tax_dm_warnings(when: float, kind: str) -> None:
    """DMs every player who would owe tax: the exact amount, and what they'd save by using the vault.
    Runs in the background (one DM per second, so Discord's rate limits are respected)."""
    cfg = load_economy_config()
    brackets = _tax_brackets(cfg)
    max_ppm = int(round(cfg.get("vault_max_pct", 0.5) * 1_000_000))
    sent = 0
    for uid_s, e in list(load_economy().items()):
        wallet, vault = e.get("balance", 0), e.get("vault", 0)
        owed = _tax_due(wallet, brackets)
        if e.get("tax_dm_off") or owed <= 0:
            continue
        room = max(0, (max(0, wallet) + vault) * max_ppm // 1_000_000 - vault)
        saved_owed = _tax_due(wallet - min(wallet, room), brackets)
        when_txt = "**in 1 hour**" if kind == "1h" else "**tomorrow**"
        embed = discord.Embed(
            title="🕴️ Tax Day warning",
            description=(f"Tax Day is {when_txt} (<t:{int(when)}:F>, <t:{int(when)}:R>).\n"
                         f"With the coins in your wallet right now you would pay **{owed:,}** 🪙."),
            color=0xE67E22)
        if room > 0 and saved_owed < owed:
            embed.add_field(name="🏦 Vault tip",
                            value=(f"Coins in your vault are exempt. `!deposit` up to **{room:,}** 🪙 and you'd only pay "
                                   f"**{saved_owed:,}** 🪙 — you'd save **{owed - saved_owed:,}** 🪙."), inline=False)
        embed.set_footer(text="Turn these DMs off with /taxdm · VHQCoins are virtual and have no real-world value.")
        try:
            user = bot.get_user(int(uid_s)) or await bot.fetch_user(int(uid_s))
            await user.send(embed=embed)
            sent += 1
        except discord.HTTPException:  # DMs closed, user not found… — skip silently
            pass
        await asyncio.sleep(1.0)
    print(f"[tax] {kind} warning DMs sent: {sent}")


@bot.hybrid_command(name="taxdm", description="Turn the Tax Day warning DMs on or off")
async def taxdm_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    off = not get_user_economy(ctx.author.id).get("tax_dm_off", False)
    set_user_economy(ctx.author.id, tax_dm_off=off)
    await _safe_ctx_send(ctx, content=("🔕 Tax Day warning DMs are **off**. Use this command again to turn them back on." if off
                                      else "🔔 Tax Day warning DMs are **on** — you'll get a DM 24h and 1h before Tax Day if you'd owe tax."),
                         ephemeral=True)


async def _tax_day_tick(cfg: dict) -> None:
    """Called every minute: schedules Tax Day, sends the 24h / 1h warnings and collects on time."""
    now = time.time()
    nxt = cfg.get("tax_next")
    if not nxt:
        cfg["tax_next"] = now + cfg.get("tax_interval_hours", 168) * 3600
        save_economy_config(cfg)
        return
    channel = _announce_channel("tax")
    if channel is None or _is_locked(channel.id):
        return
    brackets_text = _tax_brackets_text(_tax_brackets(cfg))
    if now >= nxt and not cfg.get("tax_warn_1"):
        # the bot was offline during the warning period: never tax without a warning — give 1h notice
        cfg["tax_next"] = nxt = now + 3600
        cfg["tax_warn_1"] = cfg["tax_warn_24"] = True
        save_economy_config(cfg)
        await channel.send(f"🕴️ **TAX DAY is coming <t:{int(nxt)}:R>!** Wallets above **{_tax_brackets(cfg)[0][0]:,}** 🪙 get taxed:\n"
                           f"{brackets_text}\n🏦 **Coins in your vault are exempt** — `!deposit` now if you don't want to pay!\n📩 Everyone who'd owe tax gets a DM.")
        asyncio.create_task(_tax_dm_warnings(nxt, "1h"))
        return
    if now >= nxt:
        await _collect_tax(channel)
        return
    if now >= nxt - 3600 and not cfg.get("tax_warn_1"):
        cfg["tax_warn_1"] = cfg["tax_warn_24"] = True
        save_economy_config(cfg)
        await channel.send(f"⏰ **TAX DAY in 1 hour** (<t:{int(nxt)}:R>)! Wallets above **{_tax_brackets(cfg)[0][0]:,}** 🪙 pay:\n"
                           f"{brackets_text}\n🏦 `!deposit` coins into your vault to keep them safe — check what you'd owe with `!tax`.\n📩 Everyone who'd owe tax gets a DM.")
        asyncio.create_task(_tax_dm_warnings(nxt, "1h"))
    elif now >= nxt - 86400 and not cfg.get("tax_warn_24"):
        cfg["tax_warn_24"] = True
        save_economy_config(cfg)
        await channel.send(f"📅 **TAX DAY is tomorrow** (<t:{int(nxt)}:F>, <t:{int(nxt)}:R>)! Wallets above **{_tax_brackets(cfg)[0][0]:,}** 🪙 pay:\n"
                           f"{brackets_text}\n🏦 Coins in your **vault** are exempt. Check what you'd owe with `!tax`.\n📩 Everyone who'd owe tax gets a DM.")
        asyncio.create_task(_tax_dm_warnings(nxt, "24h"))


@bot.hybrid_command(name="tax", description="Tax Day: when it is, the brackets, and what you would pay right now")
async def tax_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    brackets = _tax_brackets(cfg)
    econ = get_user_economy(ctx.author.id)
    nxt = cfg.get("tax_next")
    owed = _tax_due(econ["balance"], brackets)
    embed = discord.Embed(title="🕴️ Tax Day", color=0x95A5A6,
                          description=(f"A weekly, announced wealth tax — it all goes into the Server Pot.\n"
                                       f"Next Tax Day: " + (f"<t:{int(nxt)}:F> (<t:{int(nxt)}:R>)" if nxt else "scheduled after the next restart")))
    embed.add_field(name="Brackets (wallet only)", value=_tax_brackets_text(brackets), inline=False)
    embed.add_field(name="🏦 Vault is exempt", value="Coins in your vault are never taxed — `!deposit` before Tax Day.", inline=False)
    embed.add_field(name="Your tax right now", value=(f"**{owed:,}** 🪙" if owed else "Nothing — your wallet is under the first bracket. 😌"), inline=False)
    await _safe_ctx_send(ctx, embed=embed, ephemeral=True)


async def _run_event(channel, name: str) -> bool:
    """Runs one event in `channel`. Returns False if it couldn't happen (nothing to do)."""
    cfg = load_economy_config()
    mentions = discord.AllowedMentions(users=True)
    now = time.time()
    if name == "tax":
        return await _collect_tax(channel, scheduled=False)  # owner test run: doesn't move the weekly schedule
    if name == "rain":
        view = _RainView(slots=5)
        msg = await channel.send("🌧️💰 **COIN RAIN!** The first **5** people to hit the button grab **200–800** 🪙 each!", view=view)
        await view.wait()
        winners = "\n".join(f"<@{u}> — **{a:,}** 🪙" for u, a in view.winners.items()) or "Nobody grabbed any. 😢"
        try:
            await msg.edit(content="🌧️💰 **Coin rain is over!**\n" + winners, view=None, allowed_mentions=mentions)
        except discord.HTTPException:
            pass
        return True
    if name == "happy":
        if now < cfg.get("happy_until", 0):
            return False
        cfg["happy_until"] = now + 900
        save_economy_config(cfg)
        await channel.send(f"🎉 **HAPPY HOUR!** Everyone earns **double** from daily, work, crime, chat coins and more until <t:{int(now + 900)}:R>!")
        return True
    if name == "raid":
        wanted_now = [(int(u), e) for u, e in load_economy().items() if e.get("wanted_until", 0.0) > now and e.get("balance", 0) > 0]
        if not wanted_now:
            return False
        lines = []
        for uid, e in wanted_now[:10]:
            fine = int(e["balance"] * 0.15)
            if fine > 0:
                add_coins(uid, -fine)
                _pot_feed(uid, fine, channel, rate=1.0)
                lines.append(f"<@{uid}> was fined **{fine:,}** 🪙")
        await channel.send("🚔 **POLICE RAID!** The cops hit everyone who's WANTED:\n" + "\n".join(lines) + "\nThe fines went into the Server Pot.",
                           allowed_mentions=mentions)
        return True
    if name == "donation":
        amount = _rng.randint(500, 2000)
        cfg["pot"] = cfg.get("pot", 0) + amount
        save_economy_config(cfg)
        await channel.send(f"🎁 **A mysterious donor** dropped **{amount:,}** 🪙 into the Server Pot! It's now **{cfg['pot']:,}** 🪙 (`!pot`).")
        return True
    return False


async def _event_loop():
    """Roughly every event_avg_minutes (default 180) a random event fires — but only while
    people are actually using the economy (last 30 min), never in locked channels, and at
    least event_cooldown_minutes (default 20) apart."""
    await bot.wait_until_ready()
    last_event = 0.0
    while True:
        await asyncio.sleep(60)
        try:
            cfg = load_economy_config()
            if not economy_enabled():
                continue
            await _tax_day_tick(cfg)
            now = time.time()
            channel_id, last_seen = _recent_economy_channel
            if not channel_id or now - last_seen > 1800 or now - last_event < cfg.get("event_cooldown_minutes", 20) * 60:
                continue
            if _rng.random() > 1 / max(1, cfg.get("event_avg_minutes", 180)):
                continue
            channel = _custom_announce_channel("events") or bot.get_channel(channel_id)
            if channel is None or _is_locked(channel.id):
                continue
            names = list(EVENT_WEIGHTS)
            for _ in range(2):  # if the pick can't happen (nobody to tax…), try one more
                name = _rng.choices(names, weights=[EVENT_WEIGHTS[n] for n in names])[0]
                if await _run_event(channel, name):
                    last_event = time.time()
                    break
                names.remove(name)
        except Exception as e:
            print(f"[event] failed: {e!r}")


@bot.command(name="event")
@owner_only()
async def event_cmd(ctx: commands.Context, name: str = None):
    """Owner-only, prefix only: starts a sudden event right now. Usage: !event tax|rain|happy|raid|donation (tax = collect Tax Day right now, once)"""
    if name is None or name.lower() not in EVENT_WEIGHTS:
        await ctx.send("Pick one: " + ", ".join(f"`{n}`" for n in EVENT_WEIGHTS))
        return
    if not await _run_event(ctx.channel, name.lower()):
        await ctx.send("That event can't run right now (nobody to tax / nobody wanted / already running).")


class _ResetConfirmView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=30)
        self.owner_id = owner_id
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the one who ran the command can press this.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="☢️ YES — reset everyone", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            return
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="⏳ Saving a backup first…", view=None)
        # 1) backup — if it can't be posted, nothing is wiped
        try:
            await asyncio.get_running_loop().run_in_executor(None, _write_json_file, ECONOMY_FILE, copy.deepcopy(load_economy()))
            await interaction.channel.send("💾 **Backup before the reset** (restore with `!restore` + this file if you change your mind):",
                                           file=discord.File(ECONOMY_FILE, filename="economy_before_reset.json"))
        except Exception as e:
            await interaction.edit_original_response(content=f"❌ Couldn't post the backup, so I did NOT reset anything. ({e!r})")
            return
        # 2) wipe coins and everything that is made of coins
        count = 0
        for uid in list(load_economy().keys()):
            set_user_economy(int(uid), balance=0, vault=0, vault_next_fee=0.0, vault_fee_since=0.0, debt=0, bank_next_due=0.0, missed_payments=0)
            count += 1
        cfg = load_economy_config()
        cfg["pot"], cfg["pot_players"], cfg["bounties"], cfg["p2p_debts"], cfg["crown_owner"] = 0, [], {}, [], None
        cfg["pot_contrib"] = {}
        save_economy_config(cfg)
        await interaction.edit_original_response(content=f"☢️ Done — **{count:,}** players reset.")
        await interaction.channel.send(
            "# ☢️ SERVER RESET\nEveryone's VHQCoins have been **wiped to 0** — plus all bank loans, player debts, bounties, the Server Pot and the Crown. "
            "A fresh start for everybody. Good luck! 🍀")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="Cancelled — nothing was changed.", view=None)


@bot.hybrid_command(name="serverreset", description="Owner only: wipe EVERYONE's VHQCoins (a backup file is posted first)")
@app_commands.default_permissions(administrator=True)
@owner_only()
async def serverreset(ctx: commands.Context):
    """Owner-only (/serverreset or !serverreset). Wipes EVERY player's coins (after posting a backup file)."""
    count = len(load_economy())
    await ctx.send(
        f"⚠️ **Server reset** — this sets **all {count:,} players** to **0 VHQCoins** and clears bank loans, player debts, bounties, the Server Pot and the Crown.\n"
        f"Kept: shop purchases (badges, themes, perks) and active boosts.\n"
        f"A backup file is posted first. Press the button within 30 seconds to confirm.",
        view=_ResetConfirmView(ctx.author.id))


# ---------------------------------------------------------------------------
# Vault: safe storage for a small daily fee (fair rules, never any debt)
# ---------------------------------------------------------------------------
def _vault_accrued_fee(econ: dict, now: float, rate: float) -> int:
    """Storage fee earned so far: `rate` per day, pro rata to the second (rounded up).
    Because it accrues continuously, nobody can dodge the daily charge by taking coins out
    shortly before it — whoever held coins for 23h59m pays almost the full daily fee."""
    vault = econ.get("vault", 0)
    if vault <= 0:
        return 0
    next_fee = econ.get("vault_next_fee", 0.0)
    since = econ.get("vault_fee_since", 0.0) or ((next_fee - 86400) if next_fee else now)
    elapsed = int(now - since)
    if elapsed <= 0:
        return 0
    rate_ppm = int(round(rate * 1_000_000))
    fee = -(-vault * rate_ppm * elapsed // (1_000_000 * 86400))  # ceil, exact integer math
    return min(vault, max(1, fee))


def _vault_settle(user_id: int, now: float = None) -> int:
    """Charges the storage fee earned so far (taken from the vault itself, into the Server
    Pot) and restarts the clock. Called on every deposit, withdrawal and daily charge."""
    now = now or time.time()
    econ = get_user_economy(user_id)
    if econ.get("vault", 0) <= 0:
        return 0
    fee = _vault_accrued_fee(econ, now, load_economy_config().get("vault_fee_rate", 0.02))
    left = econ["vault"] - fee
    set_user_economy(user_id, vault=left, vault_fee_since=(now if left > 0 else 0.0),
                     vault_next_fee=(now + 86400) if left > 0 else 0.0)
    if fee > 0:
        _pot_feed(user_id, fee, None, rate=1.0)
    return fee


def _charge_vault_fees() -> None:
    """Every vault is settled at least once a day (default 2%/day). The fee comes out of the
    vault itself — nobody can ever owe anything for storing — and goes into the Server Pot."""
    now = time.time()
    for uid, e in list(load_economy().items()):
        if e.get("vault", 0) <= 0 or e.get("vault_next_fee", 0.0) > now:
            continue
        _vault_settle(int(uid), now)


@bot.hybrid_command(name="deposit", aliases=["dep"], description="Store coins safely in the bank vault — safe from !steal, for a small daily fee")
@app_commands.describe(amount='A number, "all" (as much as the vault allows) or "half"')
async def deposit_cmd(ctx: commands.Context, amount: str = "all"):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    max_pct, fee_rate, min_dep = cfg.get("vault_max_pct", 0.5), cfg.get("vault_fee_rate", 0.02), cfg.get("vault_min_deposit", 100)
    _vault_settle(ctx.author.id)  # pay the fee for the coins already stored before adding more
    econ = get_user_economy(ctx.author.id)
    wallet, vault = econ["balance"], econ.get("vault", 0)
    if wallet <= 0:
        await ctx.send("You have no coins in your wallet to deposit.")
        return
    room = max(0, int((wallet + vault) * max_pct) - vault)
    raw = amount.strip().lower()
    if raw == "all":
        amt = min(wallet, room)
    elif raw == "half":
        amt = min(wallet // 2, room)
    else:
        try:
            amt = int(raw.replace(",", ""))
        except ValueError:
            await ctx.send('Give a number, `all` or `half`.')
            return
    if amt > wallet:
        await ctx.send(f"You only have **{wallet:,}** 🪙 in your wallet.")
        return
    if amt > room:
        await ctx.send(f"🏦 The vault holds at most **{max_pct * 100:.0f}%** of your total wealth — you can still deposit **{room:,}** 🪙 right now.")
        return
    if amt < min_dep:
        await ctx.send(f"Minimum deposit is **{min_dep:,}** 🪙" + (f" (and the vault is full: {room:,} 🪙 of room left)." if room < min_dep else "."))
        return
    add_coins(ctx.author.id, -amt)
    new_vault = vault + amt
    set_user_economy(ctx.author.id, vault=new_vault, vault_fee_since=time.time(), vault_next_fee=time.time() + 86400)
    fee = max(1, int(new_vault * fee_rate))
    await ctx.send(
        f"🏦 Deposited **{amt:,}** 🪙 — your vault now holds **{new_vault:,}** 🪙, safe from `!steal`, Tax Day and Police Raids.\n"
        f"Storage fee: **{fee:,}** 🪙 per day ({fee_rate * 100:.0f}%), taken from the vault itself. Take coins out any time with `!withdraw` (small withdraw fee; the storage fee runs by the minute).")


@bot.hybrid_command(name="withdraw", aliases=["wd"], description="Take coins out of your bank vault — pays the storage fee so far + a small withdraw fee")
@app_commands.describe(amount='A number, "all" or "half"')
async def withdraw_cmd(ctx: commands.Context, amount: str = "all"):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    now = time.time()
    if get_user_economy(ctx.author.id).get("vault", 0) <= 0:
        await ctx.send("Your vault is empty.")
        return
    # Storage fee for the time the coins sat there — taking them out just before the 24h mark
    # doesn't dodge it (it accrues by the second), and there's a small handling fee on top.
    storage_fee = _vault_settle(ctx.author.id, now)
    vault = get_user_economy(ctx.author.id).get("vault", 0)
    if vault <= 0:
        await ctx.send(f"💸 The storage fee ({storage_fee:,} 🪙) used up what was left in your vault.")
        return
    amt = _parse_amount(amount, vault)
    if amt is None:
        await ctx.send('Give a number, `all` or `half` (you can use k / m / b / t too).')
        return
    if amt <= 0:
        await ctx.send("Amount has to be more than 0.")
        return
    if amt > vault:
        await ctx.send(f"After the storage fee ({storage_fee:,} 🪙) your vault holds **{vault:,}** 🪙.")
        return
    handling_ppm = int(round(cfg.get("vault_withdraw_fee", 0.0025) * 1_000_000))
    handling = max(1, -(-amt * handling_ppm // 1_000_000))
    if handling >= amt:
        await ctx.send(f"That's too little to withdraw — the withdraw fee would eat all of it ({handling:,} 🪙).")
        return
    left = vault - amt
    set_user_economy(ctx.author.id, vault=left, vault_fee_since=(now if left > 0 else 0.0),
                     vault_next_fee=(now + 86400) if left > 0 else 0.0)
    got = amt - handling
    new_balance = add_coins(ctx.author.id, got)
    _pot_feed(ctx.author.id, handling, None, rate=1.0)
    fees = f"storage fee **{storage_fee:,}** + withdraw fee **{handling:,}**" if storage_fee else f"withdraw fee **{handling:,}**"
    await ctx.send(f"🏦 Withdrew **{got:,}** 🪙 ({fees} 🪙 went into the Server Pot). Wallet: **{new_balance:,}** 🪙 · Vault: **{left:,}** 🪙.")


@bot.hybrid_command(name="vault", description="See your bank vault: what's stored, the fees and the limit")
async def vault_cmd(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    cfg = load_economy_config()
    max_pct, fee_rate = cfg.get("vault_max_pct", 0.5), cfg.get("vault_fee_rate", 0.02)
    econ = get_user_economy(ctx.author.id)
    wallet, vault = econ["balance"], econ.get("vault", 0)
    room = max(0, int((max(0, wallet) + vault) * max_pct) - vault)
    lines = [f"👛 Wallet: **{wallet:,}** 🪙", f"🏦 Vault: **{vault:,}** 🪙"]
    if vault > 0:
        owed = _vault_accrued_fee(econ, time.time(), fee_rate)
        lines.append(f"💸 Storage fee: **{fee_rate * 100:g}%** per day, charged by the minute — **{owed:,}** 🪙 owed so far (paid when you withdraw or deposit, or at the latest <t:{int(econ.get('vault_next_fee', 0.0))}:R>)")
        lines.append(f"🏧 Withdraw fee: **{cfg.get('vault_withdraw_fee', 0.0025) * 100:g}%** of what you take out")
    lines.append(f"📏 Room left: **{room:,}** 🪙 (the vault holds up to {max_pct * 100:.0f}% of your total wealth)")
    lines.append("`!deposit <amount|all|half>` · `!withdraw <amount|all|half>`")
    # Slash command: truly private (ephemeral). Prefix command can't be hidden by Discord,
    # so the reply and the command message are deleted after a few seconds.
    await _safe_ctx_send(ctx, content="\n".join(lines), ephemeral=True, delete_after=20)
    if getattr(ctx, "interaction", None) is None:
        try:
            await ctx.message.delete(delay=20)
        except (discord.HTTPException, discord.NotFound, discord.Forbidden):
            pass


@bot.command(name="addmoney")
@owner_only()
async def addmoney(ctx: commands.Context, amount: int):
    """Owner-only. Mints VHQCoins straight into your own balance — no
    economy on/off check, no balance check, no upper limit. Deliberately
    NOT a hybrid command (no slash-command form): this bypasses the normal
    economy rules entirely, so it stays out of the public /command list and
    off the !help panel, reachable only via the prefix by whoever
    bot.is_owner() recognizes — the account listed as the bot application's
    owner (or a team member) in the Discord Developer Portal, same check
    used by !cookiestatus, !potupdate, etc. elsewhere in this file."""
    if amount == 0:
        await ctx.send("Give a non-zero amount.")
        return
    new_balance = add_coins(ctx.author.id, amount)
    verb = "Minted" if amount > 0 else "Removed"
    await ctx.send(f"🪙 {verb} **{abs(amount):,}** VHQCoins. (Balance: **{new_balance:,}**)")


@bot.command(name="backup")
@owner_only()
async def backup_cmd(ctx: commands.Context):
    """Owner-only: posts economy.json (everyone's coins) as a file. Run this BEFORE every deploy."""
    if not os.path.exists(ECONOMY_FILE):
        await ctx.send("No economy.json yet.")
        return
    # write the live cache first so the backup is current
    await asyncio.get_running_loop().run_in_executor(None, _write_json_file, ECONOMY_FILE, copy.deepcopy(load_economy()))
    await ctx.send("💾 Backup — keep this file safe:", file=discord.File(ECONOMY_FILE, filename="economy.json"))


@bot.command(name="restore")
@owner_only()
async def restore_cmd(ctx: commands.Context):
    """Owner-only: attach a backed-up economy.json to this command to load it back in."""
    if not ctx.message.attachments:
        await ctx.send("Attach your `economy.json` backup to the `!restore` message.")
        return
    try:
        data = json.loads((await ctx.message.attachments[0].read()).decode("utf-8"))
    except Exception:
        await ctx.send("That file isn't valid JSON.")
        return
    if not isinstance(data, dict):
        await ctx.send("That doesn't look like an economy backup.")
        return
    cache = load_economy()
    cache.clear()
    cache.update(data)
    save_economy(cache)
    await ctx.send(f"✅ Restored **{len(data):,}** users' economy data.")


class DuelFight:
    """One in-progress Duel Fight lobby for a single server. Deliberately
    kept in memory only (see active_duel_fights below) — nothing about a
    lobby is written to disk, so a bot restart or code reload just clears
    whatever was pending instead of leaving a duel stuck that can never
    start, which is what happened with the old reaction-based version."""

    def __init__(self, guild_id: int, channel: discord.abc.Messageable, starter: discord.Member, amount: int):
        self.guild_id = guild_id
        self.channel = channel
        self.min_bet = amount  # floor every joiner's bet must match or beat
        self.participants: dict[int, int] = {starter.id: amount}  # user_id -> bet
        self.members: dict[int, discord.Member] = {starter.id: starter}
        self.message: discord.Message | None = None
        self.task: asyncio.Task | None = None


# One active Duel Fight per server at a time, keyed by guild ID.
active_duel_fights: dict[int, DuelFight] = {}


def _duel_fight_lobby_text(fight: DuelFight, seconds_left: int = None) -> str:
    prefix = get_effective_prefix(fight.guild_id)
    roster = "\n".join(
        f"⚔️ {fight.members[uid].mention} — **{bet:,}** 🪙"
        for uid, bet in fight.participants.items()
    )
    text = f"🗡️ **Duel Fight!**\n{roster}\n\n`{prefix}duel join <amount>` to enter — bet **{fight.min_bet:,}** 🪙 or more."
    if seconds_left is not None:
        text += f"\nStarting in **{seconds_left}s**..."
    return text


async def _duel_fight_countdown(fight: DuelFight, join_seconds: int):
    try:
        if join_seconds > 4:
            await asyncio.sleep(join_seconds / 2)
            if active_duel_fights.get(fight.guild_id) is fight and fight.message:
                try:
                    await fight.message.edit(content=_duel_fight_lobby_text(fight, seconds_left=round(join_seconds / 2)))
                except discord.HTTPException:
                    pass
            await asyncio.sleep(join_seconds / 2)
        else:
            await asyncio.sleep(join_seconds)
    except asyncio.CancelledError:
        return

    if active_duel_fights.get(fight.guild_id) is fight:
        await _resolve_duel_fight(fight)


async def _resolve_duel_fight(fight: DuelFight):
    # Pull the lobby the instant the timer ends, whatever happens next —
    # this is what guarantees a Duel Fight can never get stuck open.
    if active_duel_fights.get(fight.guild_id) is fight:
        del active_duel_fights[fight.guild_id]

    # Re-check every balance right before coins move — plenty of time
    # passed since anyone joined for a bet to no longer be covered.
    dropped = [uid for uid, bet in fight.participants.items() if get_user_economy(uid)["balance"] < bet]
    for uid in dropped:
        del fight.participants[uid]

    if len(fight.participants) < 2:
        try:
            await fight.channel.send(
                "🚫 Someone in the Duel Fight no longer has the coins to cover their bet — it's cancelled. No coins moved."
                if dropped else
                "🚫 Nobody else joined in time — the Duel Fight is cancelled."
            )
        except discord.HTTPException:
            pass
        return

    for uid, bet in fight.participants.items():
        add_coins(uid, -bet)

    try:
        try:
            msg = await fight.channel.send(f"⚔️ {len(fight.participants)} duelists draw their swords...")
            for line in ("🗡️ Steel meets steel...", "⚔️ *clash!*...", "⚔️ *clash!*..."):
                await asyncio.sleep(1.3)
                try:
                    await msg.edit(content=line)
                except discord.HTTPException:
                    pass
            await asyncio.sleep(1.3)
        except discord.HTTPException:
            pass

    except BaseException:
        for uid, bet in fight.participants.items():
            add_coins(uid, bet)
        raise

    # Equal chance for every participant, regardless of bet size.
    winner_id = _rng.choice(list(fight.participants.keys()))
    pot = sum(fight.participants.values())
    new_balance = add_coins(winner_id, pot)

    winner = fight.members.get(winner_id)
    winner_mention = winner.mention if winner else f"<@{winner_id}>"
    loser_mentions = ", ".join(
        (fight.members[uid].mention if uid in fight.members else f"<@{uid}>")
        for uid in fight.participants if uid != winner_id
    )

    try:
        await fight.channel.send(
            f"🏆 **{winner_mention}** wins the Duel Fight and takes the pot — **+{pot:,}** VHQCoins! "
            f"(Balance: **{new_balance:,}**)\n💀 {loser_mentions} fought bravely and lost their bet."
        )
    except discord.HTTPException:
        pass


@bot.hybrid_group(name="duel", invoke_without_command=True, description="Start or join a Duel Fight — a multiplayer sword-duel bet")
async def duel(ctx: commands.Context):
    prefix = get_effective_prefix(ctx.guild.id if ctx.guild else None)
    await ctx.send(f"⚔️ Start a Duel Fight with `{prefix}duel start <amount>`, or join one already running with `{prefix}duel join <amount>`.")


@duel.command(name="start", description="Start a Duel Fight that others can join before the timer runs out")
@app_commands.describe(amount="How many VHQCoins to bet")
async def duel_start(ctx: commands.Context, amount: int):
    if not await _games_gate(ctx):
        return
    if not ctx.guild:
        await ctx.send("Duel Fights only work in a server.")
        return
    if ctx.guild.id in active_duel_fights:
        prefix = get_effective_prefix(ctx.guild.id)
        await ctx.send(f"⚔️ There's already a Duel Fight running in this server — join it with `{prefix}duel join <amount>` instead.")
        return

    min_bet = load_economy_config().get("duel_min_bet", 100)
    if amount <= 0 or amount < min_bet:
        await ctx.send(f"Minimum duel bet is **{min_bet:,}** VHQCoins.")
        return
    if _owes_bank(ctx.author.id):
        await ctx.send(_bank_lock_text("start a duel"))
        return

    econ = get_user_economy(ctx.author.id)
    if econ["balance"] < amount:
        await ctx.send(f"You only have **{econ['balance']:,}** VHQCoins.")
        return

    join_seconds = load_economy_config().get("duel_join_seconds", 30)
    fight = DuelFight(ctx.guild.id, ctx.channel, ctx.author, amount)
    active_duel_fights[ctx.guild.id] = fight
    fight.message = await ctx.send(_duel_fight_lobby_text(fight, seconds_left=join_seconds))
    fight.task = asyncio.create_task(_duel_fight_countdown(fight, join_seconds))


@duel.command(name="join", description="Join the Duel Fight currently running in this server")
@app_commands.describe(amount="How many VHQCoins to bet — must match or beat the starting bet")
async def duel_join(ctx: commands.Context, amount: int):
    if not await _games_gate(ctx):
        return
    if not ctx.guild:
        await ctx.send("Duel Fights only work in a server.")
        return

    fight = active_duel_fights.get(ctx.guild.id)
    if not fight:
        prefix = get_effective_prefix(ctx.guild.id)
        await ctx.send(f"There's no Duel Fight running in this server right now — start one with `{prefix}duel start <amount>`.")
        return
    if ctx.author.id in fight.participants:
        await ctx.send("You're already in this Duel Fight.")
        return
    if amount <= 0 or amount < fight.min_bet:
        await ctx.send(f"This Duel Fight needs a bet of at least **{fight.min_bet:,}** VHQCoins.")
        return
    if _owes_bank(ctx.author.id):
        await ctx.send(_bank_lock_text("join a duel"))
        return

    econ = get_user_economy(ctx.author.id)
    if econ["balance"] < amount:
        await ctx.send(f"You only have **{econ['balance']:,}** VHQCoins.")
        return

    fight.participants[ctx.author.id] = amount
    fight.members[ctx.author.id] = ctx.author
    await ctx.send(f"⚔️ {ctx.author.mention} joins the Duel Fight with **{amount:,}** VHQCoins!")
    if fight.message:
        try:
            await fight.message.edit(content=_duel_fight_lobby_text(fight))
        except discord.HTTPException:
            pass


# ---------------------------------------------------------------------------
# !roulette — a shared 30s entry window, buttons instead of typed
# commands (same "table stays open, others can join before it resolves"
# shape as Duel Fight above, but a Modal collects the entry amount since a
# button click alone can't carry a number).
# ---------------------------------------------------------------------------

ROULETTE_COLOR_META = {
    "red": {"emoji": "🔴", "label": "Red"},
    "black": {"emoji": "⚫", "label": "Black"},
    "green": {"emoji": "🟢", "label": "Green"},
}


class RouletteTable:
    """One open table for a single server. In-memory only, same tradeoff
    as DuelFight — a restart just clears whatever was open."""

    def __init__(self, guild_id: int, channel: discord.abc.Messageable):
        self.guild_id = guild_id
        self.channel = channel
        self.entries: dict[int, tuple] = {}  # user_id -> (color, amount, member)
        self.message: discord.Message | None = None
        self.task: asyncio.Task | None = None


active_roulette_tables: dict[int, RouletteTable] = {}


def _roulette_table_text(table: RouletteTable, seconds_left: int = None) -> str:
    if table.entries:
        roster = "\n".join(
            f"{ROULETTE_COLOR_META[color]['emoji']} {member.mention} — **{amount:,}** 🪙 on {ROULETTE_COLOR_META[color]['label']}"
            for color, amount, member in table.entries.values()
        )
    else:
        roster = "*No entries placed yet.*"
    text = f"🎡 **Wheel Game is open!**\n{roster}\n\nTap a button below to place an entry."
    if seconds_left is not None:
        text += f"\nSpinning in **{seconds_left}s**..."
    return text


class RouletteEntryModal(discord.ui.Modal):
    def __init__(self, table: RouletteTable, color: str):
        super().__init__(title=f"Entry: {ROULETTE_COLOR_META[color]['label']}")
        self.table = table
        self.color = color
        self.amount_input = discord.ui.TextInput(
            label="Entry amount (VHQCoins)",
            placeholder='A number, "all", or "half"',
            required=True,
            max_length=12,
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        if active_roulette_tables.get(self.table.guild_id) is not self.table:
            await interaction.response.send_message("This Wheel Game table already closed.", ephemeral=True)
            return
        if not economy_enabled():
            await interaction.response.send_message("💤 The VHQCoins economy is currently disabled.", ephemeral=True)
            return

        econ = get_user_economy(interaction.user.id)
        balance = econ["balance"]
        normalized = self.amount_input.value.strip().lower()
        if normalized == "all":
            entry = balance
        elif normalized == "half":
            entry = balance // 2
        else:
            try:
                entry = int(normalized.replace(",", ""))
            except ValueError:
                await interaction.response.send_message('Give an amount to enter with — a number, "all", or "half".', ephemeral=True)
                return

        min_entry = load_economy_config().get("roulette_min_entry", 10)
        if entry <= 0:
            await interaction.response.send_message("Entry has to be more than 0 VHQCoins.", ephemeral=True)
            return
        if entry < min_entry:
            await interaction.response.send_message(f"Minimum wheel game entry is **{min_entry:,}** VHQCoins.", ephemeral=True)
            return
        if entry > balance:
            await interaction.response.send_message(f"You only have **{balance:,}** VHQCoins — can't enter with **{entry:,}**.", ephemeral=True)
            return

        self.table.entries[interaction.user.id] = (self.color, entry, interaction.user)
        await interaction.response.send_message(
            f"{ROULETTE_COLOR_META[self.color]['emoji']} Entry placed: **{entry:,}** 🪙 on {ROULETTE_COLOR_META[self.color]['label']}.",
            ephemeral=True,
        )
        if self.table.message:
            try:
                await self.table.message.edit(content=_roulette_table_text(self.table))
            except discord.HTTPException:
                pass


class RouletteColorButton(discord.ui.Button):
    def __init__(self, color: str):
        meta = ROULETTE_COLOR_META[color]
        style = {"red": discord.ButtonStyle.danger, "black": discord.ButtonStyle.secondary, "green": discord.ButtonStyle.success}[color]
        super().__init__(label=meta["label"], emoji=meta["emoji"], style=style)
        self.color = color

    async def callback(self, interaction: discord.Interaction):
        table = self.view.table
        if active_roulette_tables.get(table.guild_id) is not table:
            await interaction.response.send_message("This Wheel Game table already closed.", ephemeral=True)
            return
        await interaction.response.send_modal(RouletteEntryModal(table, self.color))


class RouletteView(discord.ui.View):
    def __init__(self, table: RouletteTable, seconds: int):
        super().__init__(timeout=seconds + 5)
        self.table = table
        for color in ("red", "black", "green"):
            self.add_item(RouletteColorButton(color))

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.table.message:
            try:
                await self.table.message.edit(view=self)
            except discord.HTTPException:
                pass


async def _roulette_countdown(table: RouletteTable, entry_seconds: int):
    try:
        if entry_seconds > 4:
            await asyncio.sleep(entry_seconds / 2)
            if active_roulette_tables.get(table.guild_id) is table and table.message:
                try:
                    await table.message.edit(content=_roulette_table_text(table, seconds_left=round(entry_seconds / 2)))
                except discord.HTTPException:
                    pass
            await asyncio.sleep(entry_seconds / 2)
        else:
            await asyncio.sleep(entry_seconds)
    except asyncio.CancelledError:
        return

    if active_roulette_tables.get(table.guild_id) is table:
        await _resolve_roulette(table)


async def _resolve_roulette(table: RouletteTable):
    if active_roulette_tables.get(table.guild_id) is table:
        del active_roulette_tables[table.guild_id]

    if not table.entries:
        try:
            await table.channel.send("🎡 Nobody placed an entry — the table closes with no spin.")
        except discord.HTTPException:
            pass
        return

    # Re-check every balance right before coins move — plenty of time
    # passed since anyone placed an entry for it to no longer be covered.
    dropped = [uid for uid, (color, amount, member) in table.entries.items() if get_user_economy(uid)["balance"] < amount]
    for uid in dropped:
        del table.entries[uid]

    if not table.entries:
        try:
            await table.channel.send("🚫 Nobody at the table could still cover their entry — the round is cancelled.")
        except discord.HTTPException:
            pass
        return

    for uid, (color, amount, member) in table.entries.items():
        add_coins(uid, -amount)

    # American-wheel-style odds: 18 red, 18 black, 2 green out of 38 —
    # one shared spin for the whole table, same as a real wheel.
    try:
        winning_color = _rng.choices(["red", "black", "green"], weights=[18, 18, 2], k=1)[0]

        try:
            msg = await table.channel.send("🎡 The wheel is spinning...")
            for line in ("🎡 Spinning...", "🎡 Slowing down...",
                         f"🎡 It lands on... {ROULETTE_COLOR_META[winning_color]['emoji']} **{ROULETTE_COLOR_META[winning_color]['label']}**!"):
                await asyncio.sleep(1.3)
                try:
                    await msg.edit(content=line)
                except discord.HTTPException:
                    pass
        except discord.HTTPException:
            pass

    except BaseException:
        # Interrupted before anyone was paid (error, restart/cancel): give every entry back.
        for uid, (color, amount, member) in table.entries.items():
            add_coins(uid, amount)
        raise

    cfg = load_economy_config()
    red_black_mult = cfg.get("roulette_red_black_multiplier", 2.0)
    green_mult = cfg.get("roulette_green_multiplier", 14.0)

    lines = []
    for uid, (color, amount, member) in table.entries.items():
        econ = get_user_economy(uid)
        if color == winning_color:
            mult = green_mult if color == "green" else red_black_mult
            payout = int(amount * mult)
            new_balance = add_coins(uid, payout)
            _gamble_record(uid, True)
            lines.append(f"🏆 {member.mention} won **+{payout:,}** 🪙 on {ROULETTE_COLOR_META[color]['label']} (x{mult})! (Balance: **{new_balance:,}**)")
        else:
            # Luck (LUCK SYSTEM note): a single shared spin can't nudge
            # each player's own odds of winning individually, so luck is
            # applied here as a personal "insurance" chance instead — a
            # losing entry has a luck-scaled chance to be refunded rather
            # than lost outright.
            _gamble_record(uid, False)
            if _rng.random() < _luck_after_cooling(econ):
                new_balance = add_coins(uid, amount)
                lines.append(f"🍀 {member.mention}'s entry on {ROULETTE_COLOR_META[color]['label']} lost, but luck refunded **{amount:,}** 🪙. (Balance: **{new_balance:,}**)")
            else:
                _pot_feed(uid, amount, table.channel)
                lines.append(f"💀 {member.mention} lost **{amount:,}** 🪙 on {ROULETTE_COLOR_META[color]['label']}.")

    try:
        await table.channel.send("\n".join(lines))
    except discord.HTTPException:
        pass


@bot.hybrid_command(name="roulette", description="Open a 30-second Wheel Game table — choose Red, Black, or Green with buttons")
async def roulette(ctx: commands.Context):
    if not await _games_gate(ctx):
        return
    if not ctx.guild:
        await ctx.send("Wheel Game only works in a server.")
        return
    if ctx.guild.id in active_roulette_tables:
        await ctx.send("🎡 There's already a Wheel Game table open in this server — place your entry on it with the buttons above.")
        return

    entry_seconds = load_economy_config().get("roulette_entry_seconds", 30)
    table = RouletteTable(ctx.guild.id, ctx.channel)
    active_roulette_tables[ctx.guild.id] = table
    view = RouletteView(table, entry_seconds)
    table.message = await ctx.send(_roulette_table_text(table, seconds_left=entry_seconds), view=view)
    table.task = asyncio.create_task(_roulette_countdown(table, entry_seconds))


# ---------------------------------------------------------------------------
# !slots — 3 reels drawn from a weighted, configurable symbol table.
# 3-of-a-kind pays that symbol's own multiplier (a real slot machine pays
# different amounts per symbol); 2-of-a-kind pays a small flat consolation.
# ---------------------------------------------------------------------------

def _pick_slot_symbol(symbols: list) -> dict:
    weights = [max(0, s.get("weight", 1)) for s in symbols]
    if not any(weights):
        weights = [1] * len(symbols)
    return _rng.choices(symbols, weights=weights, k=1)[0]


def _parse_entry_amount(raw: str, balance: int):
    """Shared parser for the "<number>|all|half" amount syntax used by
    !cf, !slots, and !highlow. Returns an int, or None if unparseable."""
    normalized = raw.strip().lower()
    if normalized == "all":
        return balance
    if normalized == "half":
        return balance // 2
    try:
        return int(normalized.replace(",", ""))
    except ValueError:
        return None


@bot.hybrid_command(name="slots", description="Spin the reels and enter with VHQCoins — match symbols for a payout")
@app_commands.describe(amount='How much to enter with — a number, "all", or "half"')
async def slots(ctx: commands.Context, amount: str):
    if not await _games_gate(ctx):
        return
    econ = get_user_economy(ctx.author.id)
    balance = econ["balance"]

    entry = _parse_entry_amount(amount, balance)
    if entry is None:
        await ctx.send('Give an amount to enter with — a number, `all`, or `half`.')
        return

    cfg = load_economy_config()
    min_entry = cfg.get("slots_min_entry", 10)
    if entry < min_entry:
        await ctx.send(f"Minimum reels entry is **{min_entry:,}** VHQCoins.")
        return
    if entry <= 0 or entry > balance:
        await ctx.send(f"You only have **{balance:,}** VHQCoins — can't enter with **{entry:,}**.")
        return

    symbols = cfg.get("slots_symbols") or [{"emoji": "🍒", "weight": 1, "multiplier": 2.0}]
    add_coins(ctx.author.id, -entry)

    # Luck (LUCK SYSTEM note): each reel after the first gets a luck-scaled
    # chance to copy the first reel instead of spinning independently —
    # widens the odds of a match without ever guaranteeing one, since each
    # reel is still its own independent roll.
    luck_bonus = _luck_after_cooling(econ)
    reel1 = _pick_slot_symbol(symbols)
    reels = [reel1]
    for _ in range(2):
        reels.append(reel1 if _rng.random() < luck_bonus else _pick_slot_symbol(symbols))

    emojis = [r["emoji"] for r in reels]
    all_emojis = [sym["emoji"] for sym in symbols] or ["🎰"]
    title = f"🎰 {ctx.author.display_name} — {entry:,} 🪙"

    # --- decide the outcome (coins move immediately, the animation is just the reveal) ---
    payout, mult, chaos, kind = 0, 0, None, "none"
    if emojis[0] == emojis[1] == emojis[2]:
        kind, mult = "triple", reel1.get("multiplier", 2.0)
    elif emojis[0] == emojis[1] or emojis[1] == emojis[2] or emojis[0] == emojis[2]:
        kind, mult = "pair", cfg.get("slots_two_match_multiplier", 1.2)
    if kind != "none":
        payout = int(entry * mult)
        chaos_roll = _rng.random()  # 🌪️ chaos: 5% x1.5, 5% x0.5 — averages out to nothing
        if chaos_roll < 0.05:
            chaos, payout = "boost", int(payout * 1.5)
        elif chaos_roll < 0.10:
            chaos, payout = "bust", int(payout * 0.5)
        new_balance = add_coins(ctx.author.id, payout)
    else:
        new_balance = get_user_economy(ctx.author.id)["balance"]
        _pot_feed(ctx.author.id, entry, ctx.channel)

    _gamble_record(ctx.author.id, payout > entry)

    def reel_embed(a, b, c, status, color):
        return discord.Embed(title=title, description=f"## 🎰 {a} ┃ {b} ┃ {c} 🎰\n{status}", color=color)

    rnd = lambda: _rng.choice(all_emojis)
    msg = await ctx.send(embed=reel_embed(rnd(), rnd(), rnd(), "*Spinning…*", 0xF1C40F))
    for a_, b_, c_, status in (
        (emojis[0], rnd(), rnd(), "*Reel 1 locked…*"),
        (emojis[0], emojis[1], rnd(), "*Reel 2 locked…*"),
    ):
        await asyncio.sleep(0.7)
        try:
            await msg.edit(embed=reel_embed(a_, b_, c_, status, 0xE67E22))
        except discord.HTTPException:
            break
    await asyncio.sleep(0.8)

    if kind == "triple":
        status = f"### 💎 PERFECT MATCH! {mult}x\n**+{payout:,}** 🪙"
        color = 0xF1C40F
    elif kind == "pair":
        status = f"### ✨ Two of a kind — {mult}x\n**+{payout:,}** 🪙"
        color = 0x2ECC71
    else:
        status = f"### 💀 No match\nLost **{entry:,}** 🪙"
        color = 0xE74C3C
    if chaos == "boost":
        status += "\n🌪️ **CHAOS BOOST!** Your payout was multiplied by **1.5**!"
    elif chaos == "bust":
        status += "\n🌪️ **CHAOS BUST!** Your payout was cut to **half**…"
    embed = reel_embed(emojis[0], emojis[1], emojis[2], status, color)
    embed.set_footer(text=f"Balance: {new_balance:,} VHQCoins")
    try:
        await msg.edit(embed=embed)
    except discord.HTTPException:
        await ctx.send(embed=embed)


# ---------------------------------------------------------------------------
# !highlow — bot shows a number (1-highlow_range, configurable in
# economy_config.json as 1-10 or 1-20) and secretly picks another one; you call
# Higher, Lower, or Same on how the secret pick compares to the shown
# number.
#
# Payout curve: a naive 1/probability payout doesn't feel right at either
# end — it's too generous on "safe" calls (e.g. calling Lower on a shown 8
# out of 1-10 is right 70% of the time, but 1/0.7 still pays 1.43x) and,
# once compressed enough to fix that, it ends up crushing the payout on
# genuinely risky calls too. The curve is defined by fixed anchor points in
# probability space, expressed as *fractions* of the configured
# [highlow_min_multiplier, side_hi] range, so the whole shape scales
# automatically if the admin changes the min/max multiplier in
# economy_config.json instead of needing to be re-tuned by hand.
#
# Anchors are (r, fraction) where r = 1 - probability (i.e. how unlikely
# the call is) and fraction is where that call's payout sits between the
# floor (0.0) and the ceiling (1.0). At the default 1.01x-5.0x range these
# land on: p=0.9 -> ~1.06x, p=0.8 -> ~1.2x, p=0.5 (coin flip) -> exactly
# 2.0x, p=0.4 -> 2.29x, p=0.3 -> 2.65x, p=0.2 -> 3.34x, comfortably under
# Same's fixed max. The curve is deliberately steeper between p=0.3 and
# p=0.2 than between p=0.5 and p=0.3 — risky calls pick up payout faster
# the closer they get to the rarest single-value territory Same occupies.
#
# Same is always a fixed 1-in-highlow_range shot, so it always pays exactly
# the configured max multiplier — and _highlow_side_multiplier's result is
# capped a bit below that max (side_hi) so Same can never be tied or beaten.
# ---------------------------------------------------------------------------

_HIGHLOW_CURVE_ANCHORS = [
    (0.0, 0.0),
    (0.1, 0.01433),
    (0.2, 0.05444),
    (0.5, 0.28367),
    (0.6, 0.36676),
    (0.7, 0.46991),
    (0.8, 0.66762),
    (0.9, 0.82521),
    (1.0, 1.0),
]


def _highlow_curve_fraction(r: float) -> float:
    """Piecewise-linear interpolation through the anchor points above.
    r is clamped to [0, 1] first since probability is always in (0, 1]."""
    r = max(0.0, min(1.0, r))
    for (r0, f0), (r1, f1) in zip(_HIGHLOW_CURVE_ANCHORS, _HIGHLOW_CURVE_ANCHORS[1:]):
        if r0 <= r <= r1:
            if r1 == r0:
                return f0
            t = (r - r0) / (r1 - r0)
            return f0 + t * (f1 - f0)
    return 1.0  # unreachable given the anchors above, but a safe fallback


def _highlow_fair_multiplier(probability: float, cfg: dict) -> float:
    """Payout multiplier = RTP / real chance. RTP defaults to 0.90, so every call has a ~10%
    house edge — no call, no shown number and no skipped round can ever be profitable."""
    if probability <= 0:
        return 0.0
    rtp = cfg.get("highlow_rtp", 0.90)
    return round(max(cfg.get("highlow_min_multiplier", 1.01), rtp / probability), 2)


def _highlow_side_multiplier(probability: float, cfg: dict) -> float:
    """Multiplier for a Higher or Lower call. Uses the fixed anchor curve
    (see module note above), scaled to the configured min/max, and capped
    below the configured max so Same always pays strictly more."""
    lo = cfg.get("highlow_min_multiplier", 1.01)
    hi = cfg.get("highlow_max_multiplier", 10.0)
    side_hi = max(lo, hi - max(0.5, hi * 0.1))  # headroom reserved for Same
    if probability <= 0:
        return side_hi
    if probability >= 1:
        return round(lo, 2)
    r = 1 - probability
    frac = _highlow_curve_fraction(r)
    mult = lo + (side_hi - lo) * frac
    return round(max(lo, min(side_hi, mult)), 2)


def _highlow_same_multiplier(cfg: dict) -> float:
    """Same is always the rarest single-value call, so it always pays the
    full configured max multiplier."""
    return round(cfg.get("highlow_max_multiplier", 10.0), 2)


def _highlow_pick_secret(shown: int, relation: str, highlow_range: int) -> int:
    """Pick a secret 1-highlow_range whose relationship to `shown` matches
    `relation` ("higher", "lower", or "same"), so the revealed number always
    agrees with the actual result — never a coincidence, never a
    contradiction."""
    if relation == "higher":
        candidates = list(range(shown + 1, highlow_range + 1))
    elif relation == "lower":
        candidates = list(range(1, shown))
    else:
        candidates = [shown]
    return _rng.choice(candidates)


import weakref
_open_highlow_views: "weakref.WeakSet" = weakref.WeakSet()


class HighLowView(discord.ui.View):
    def __init__(self, author_id: int, shown: int, bet: int, cfg: dict):
        super().__init__(timeout=30)
        _open_highlow_views.add(self)
        self.author_id = author_id
        self.shown = shown
        self.bet = bet
        self.highlow_range = cfg.get("highlow_range", 20)
        self.message: discord.Message | None = None
        self.resolved = False

        # Probabilities assume the secret is an independent uniform
        # 1-highlow_range pick.
        n = self.highlow_range
        self.probs = {
            "higher": (n - shown) / n,
            "lower": (shown - 1) / n,
            "same": 1 / n,
        }
        # FIXED payouts: every call pays (return-to-player / its real chance). The old curve was
        # tuned for 1-20 and made almost every call pay MORE than its odds on 1-10 (infinite money).
        self.mults = {k: _highlow_fair_multiplier(p, cfg) for k, p in self.probs.items()}

        higher_btn = discord.ui.Button(label=f"Higher (x{self.mults['higher']})", emoji="⬆️", style=discord.ButtonStyle.success, disabled=self.probs["higher"] <= 0)
        higher_btn.callback = self._make_callback("higher")
        same_btn = discord.ui.Button(label=f"Same (x{self.mults['same']})", emoji="🎯", style=discord.ButtonStyle.primary)
        same_btn.callback = self._make_callback("same")
        lower_btn = discord.ui.Button(label=f"Lower (x{self.mults['lower']})", emoji="⬇️", style=discord.ButtonStyle.danger, disabled=self.probs["lower"] <= 0)
        lower_btn.callback = self._make_callback("lower")
        self.add_item(higher_btn)
        self.add_item(same_btn)
        self.add_item(lower_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This isn't your Highlow round.", ephemeral=True)
            return False
        return True

    def _make_callback(self, choice: str):
        async def callback(interaction: discord.Interaction):
            if self.resolved:
                await interaction.response.defer()
                return
            self.resolved = True
            for child in self.children:
                child.disabled = True

            econ = get_user_economy(self.author_id)
            probability = self.probs[choice]
            multiplier = self.mults[choice]
            # Luck (LUCK SYSTEM note): added straight to the win chance,
            # clamped so it's never a sure thing. The displayed multiplier
            # is exactly what was promised before the click either way.
            win_chance = probability * (1 + get_luck_bonus(econ) - _gamble_cooling(econ) + _rng.uniform(-0.03, 0.03))
            win_chance = min(0.95, max(0.01, win_chance))
            won = _rng.random() < win_chance
            _gamble_record(self.author_id, won)

            # Pick the actual secret number so it's always consistent with
            # this result — no more narrating an outcome that doesn't match
            # the number shown.
            if won:
                relation = choice
            else:  # a lost round shows a secret that matches the REAL odds of the other outcomes
                others = [r for r in ("higher", "lower", "same") if r != choice and self.probs[r] > 0]
                relation = _rng.choices(others, weights=[self.probs[r] for r in others])[0]
            secret = _highlow_pick_secret(self.shown, relation, self.highlow_range)

            if won:
                payout = int(self.bet * multiplier)
                new_balance = add_coins(self.author_id, payout)
                text = (f"🔢 Shown: **{self.shown}** — secret was **{secret}** — you called **{choice}** and won! "
                        f"**+{payout:,}** 🪙 (x{multiplier}). (Balance: **{new_balance:,}**)")
            else:
                new_balance = get_user_economy(self.author_id)["balance"]
                _pot_feed(self.author_id, self.bet, interaction.channel)
                text = (f"🔢 Shown: **{self.shown}** — secret was **{secret}** — you called **{choice}** and lost your "
                        f"**{self.bet:,}** 🪙 bet. (Balance: **{new_balance:,}**)")

            self.stop()
            banner = "🟢 **YOU WIN!** 🎉" if won else "🔴 **YOU LOST** 💀"
            await interaction.response.edit_message(content="🎲 **Rolling the secret number…**\n## `[ ? ]`", view=self)
            try:
                for _ in range(3):
                    await asyncio.sleep(0.7)
                    await interaction.edit_original_response(
                        content=f"🎲 **Rolling…**\n## `[ {_rng.randint(1, self.highlow_range)} ]`")
                await asyncio.sleep(0.7)
                await interaction.edit_original_response(content=f"{banner}\n{text}", view=self)
            except discord.HTTPException:
                pass

        return callback

    async def on_timeout(self):
        if self.resolved:
            return
        self.resolved = True
        add_coins(self.author_id, self.bet)  # no click = refund, nobody wins or loses
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(content=f"🔢 Highlow timed out — no choice made. **{self.bet:,}** 🪙 refunded.", view=self)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="highlow", description="Bot secretly picks a number — call Higher, Lower, or Same on its pick for a payout")
@app_commands.describe(amount='How much to bet — a number, "all", or "half"')
async def highlow(ctx: commands.Context, amount: str):
    if not await _games_gate(ctx):
        return
    econ = get_user_economy(ctx.author.id)
    balance = econ["balance"]

    bet = _parse_entry_amount(amount, balance)
    if bet is None:
        await ctx.send('Give an amount to bet — a number, `all`, or `half`.')
        return

    cfg = load_economy_config()
    min_bet = cfg.get("highlow_min_bet", 10)
    if bet < min_bet:
        await ctx.send(f"Minimum highlow bet is **{min_bet:,}** VHQCoins.")
        return
    if bet <= 0 or bet > balance:
        await ctx.send(f"You only have **{balance:,}** VHQCoins — can't bet **{bet:,}**.")
        return

    add_coins(ctx.author.id, -bet)

    highlow_range = cfg.get("highlow_range", 20)
    shown = _rng.randint(1, highlow_range)
    view = HighLowView(ctx.author.id, shown, bet, cfg)
    try:
        view.message = await ctx.send(
            f"🔢 The bot secretly picked a number 1-{highlow_range}. Will it be Higher, Lower, or Same as **{shown}**?",
            view=view,
        )
    except Exception:
        # Couldn't post the round (missing permissions, Discord error): give the stake back.
        if not view.resolved:
            view.resolved = True
            add_coins(ctx.author.id, bet)
        raise


# ---------------------------------------------------------------------------
# !blackjack — standard rules (dealer stands on 17), Hit/Stand/Double Down
# via buttons.
# ---------------------------------------------------------------------------

BLACKJACK_RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
BLACKJACK_SUITS = ["♠", "♥", "♦", "♣"]


def _bj_draw_card() -> tuple:
    return (_rng.choice(BLACKJACK_RANKS), _rng.choice(BLACKJACK_SUITS))


def _bj_card_str(card: tuple) -> str:
    return f"{card[0]}{card[1]}"


def _bj_hand_value(cards: list) -> int:
    total, aces = 0, 0
    for rank, _ in cards:
        if rank == "A":
            total += 11
            aces += 1
        elif rank in ("J", "Q", "K"):
            total += 10
        else:
            total += int(rank)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


def _bj_is_blackjack(cards: list) -> bool:
    return len(cards) == 2 and _bj_hand_value(cards) == 21


def _bj_hand_str(cards: list) -> str:
    return " ".join(_bj_card_str(c) for c in cards)


class BlackjackGame:
    def __init__(self, user_id: int, entry: int):
        self.user_id = user_id
        self.entry = entry
        self.player = [_bj_draw_card(), _bj_draw_card()]
        self.dealer = [_bj_draw_card(), _bj_draw_card()]
        self.done = False


active_blackjack_games: dict[int, BlackjackGame] = {}


def _bj_table_text(game: BlackjackGame) -> str:
    return (f"🃏 **Cards** — entry **{game.entry:,}** 🪙\n"
            f"🧑 Your hand: {_bj_hand_str(game.player)} (**{_bj_hand_value(game.player)}**)\n"
            f"🤖 Dealer shows: {_bj_card_str(game.dealer[0])} 🂠")


class BlackjackView(discord.ui.View):
    def __init__(self, game: BlackjackGame):
        super().__init__(timeout=60)
        self.game = game
        self.message: discord.Message | None = None
        if get_user_economy(game.user_id)["balance"] < game.entry:
            self.double.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.game.user_id:
            await interaction.response.send_message("This isn't your Cards hand.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Hit", emoji="🃏", style=discord.ButtonStyle.success)
    async def hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.game.player.append(_bj_draw_card())
        self.double.disabled = True  # doubling is only offered on the first decision
        if _bj_hand_value(self.game.player) > 21:
            text = self._resolve(busted=True)
            await interaction.response.edit_message(content=text, view=self)
            return
        await interaction.response.edit_message(content=_bj_table_text(self.game), view=self)

    @discord.ui.button(label="Stand", emoji="✋", style=discord.ButtonStyle.secondary)
    async def stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        text = self._resolve(busted=False)
        await interaction.response.edit_message(content=text, view=self)

    @discord.ui.button(label="Double Down", emoji="⏫", style=discord.ButtonStyle.primary)
    async def double(self, interaction: discord.Interaction, button: discord.ui.Button):
        if get_user_economy(self.game.user_id)["balance"] < self.game.entry:
            await interaction.response.send_message("You don't have enough VHQCoins left to double down.", ephemeral=True)
            return
        add_coins(self.game.user_id, -self.game.entry)
        self.game.entry *= 2
        self.game.player.append(_bj_draw_card())
        busted = _bj_hand_value(self.game.player) > 21
        text = self._resolve(busted=busted)
        await interaction.response.edit_message(content=text, view=self)

    def _resolve(self, busted: bool) -> str:
        """Settles the hand (dealer draws if needed, coins move) and
        returns the final message text. Disables all buttons — safe to
        call more than once (e.g. from on_timeout), only settles once."""
        game = self.game
        if game.done:
            return "This hand is already settled."
        game.done = True
        active_blackjack_games.pop(game.user_id, None)
        for child in self.children:
            child.disabled = True

        cfg = load_economy_config()
        econ = get_user_economy(game.user_id)
        # Luck (LUCK SYSTEM note): applied while the dealer is still
        # drawing, since there's no lever left to pull once a hand is
        # fully settled — a dealer who stands on a marginal 17-21 gets one
        # small luck-scaled chance at an extra card, tipping close hands
        # toward the player over time without ever guaranteeing a bust.
        luck_bonus = _luck_after_cooling(econ)
        if not busted:
            while _bj_hand_value(game.dealer) < 17:
                game.dealer.append(_bj_draw_card())
            if _bj_hand_value(game.dealer) <= 21 and _rng.random() < luck_bonus:
                game.dealer.append(_bj_draw_card())

        player_total = _bj_hand_value(game.player)
        dealer_total = _bj_hand_value(game.dealer)
        player_bj = _bj_is_blackjack(game.player)
        dealer_bj = _bj_is_blackjack(game.dealer) and len(game.dealer) == 2

        lines = [
            f"🧑 Your hand: {_bj_hand_str(game.player)} (**{player_total}**)",
            f"🤖 Dealer's hand: {_bj_hand_str(game.dealer)} (**{dealer_total}**)",
            "",
        ]

        if busted:
            new_balance = get_user_economy(game.user_id)["balance"]
            _pot_feed(game.user_id, game.entry)
            _gamble_record(game.user_id, False)
            lines.append(f"💥 Bust! You lost **{game.entry:,}** 🪙. (Balance: **{new_balance:,}**)")
        elif player_bj and not dealer_bj:
            payout_mult = cfg.get("blackjack_blackjack_payout", 1.5)
            payout = int(game.entry * (1 + payout_mult))
            new_balance = add_coins(game.user_id, payout)
            _gamble_record(game.user_id, True)
            lines.append(f"🃏 21! Paid **{payout_mult}x** — **+{payout:,}** 🪙! (Balance: **{new_balance:,}**)")
        elif dealer_bj and not player_bj:
            new_balance = get_user_economy(game.user_id)["balance"]
            _pot_feed(game.user_id, game.entry)
            lines.append(f"🤖 Dealer has 21. You lost **{game.entry:,}** 🪙. (Balance: **{new_balance:,}**)")
        elif dealer_total > 21 or player_total > dealer_total:
            payout = game.entry * 2
            new_balance = add_coins(game.user_id, payout)
            _gamble_record(game.user_id, True)
            reason = "Dealer busts!" if dealer_total > 21 else "You win!"
            lines.append(f"🏆 {reason} **+{payout:,}** 🪙. (Balance: **{new_balance:,}**)")
        elif player_total == dealer_total:
            new_balance = add_coins(game.user_id, game.entry)
            lines.append(f"🤝 Push — entry returned. (Balance: **{new_balance:,}**)")
        else:
            new_balance = get_user_economy(game.user_id)["balance"]
            _pot_feed(game.user_id, game.entry)
            _gamble_record(game.user_id, False)
            lines.append(f"💀 Dealer wins. You lost **{game.entry:,}** 🪙. (Balance: **{new_balance:,}**)")

        self.stop()
        return "\n".join(lines)

    async def on_timeout(self):
        if self.game.done:
            return
        text = self._resolve(busted=False)
        if self.message:
            try:
                await self.message.edit(content=f"⏳ Timed out — auto-stood.\n{text}", view=self)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="blackjack", aliases=["bj"], description="Play a hand of Cards against the dealer")
@app_commands.describe(amount='How much to enter with — a number, "all", or "half"')
async def blackjack(ctx: commands.Context, amount: str):
    if not await _games_gate(ctx):
        return
    if ctx.author.id in active_blackjack_games:
        await ctx.send("🃏 You already have a Cards hand in progress.")
        return

    econ = get_user_economy(ctx.author.id)
    balance = econ["balance"]
    entry = _parse_entry_amount(amount, balance)
    if entry is None:
        await ctx.send('Give an amount to enter with — a number, `all`, or `half`.')
        return

    cfg = load_economy_config()
    min_entry = cfg.get("blackjack_min_entry", 10)
    if entry < min_entry:
        await ctx.send(f"Minimum cards entry is **{min_entry:,}** VHQCoins.")
        return
    if entry <= 0 or entry > balance:
        await ctx.send(f"You only have **{balance:,}** VHQCoins — can't enter with **{entry:,}**.")
        return

    add_coins(ctx.author.id, -entry)
    game = BlackjackGame(ctx.author.id, entry)
    active_blackjack_games[ctx.author.id] = game

    view = BlackjackView(game)
    if _bj_is_blackjack(game.player):
        for child in view.children:
            child.disabled = True
        text = view._resolve(busted=False)
        await ctx.send(text)
        return

    try:
        view.message = await ctx.send(_bj_table_text(game), view=view)
    except Exception:
        if not game.done:
            game.done = True
            active_blackjack_games.pop(game.user_id, None)
            add_coins(game.user_id, game.entry)
        raise


_LB_PAGE_SIZE = 5

_NUM_SUFFIXES = ["", "K", "M", "B", "T", "Qa", "Qi", "Sx", "Sp", "Oc", "No", "Dc"]


def _short_num(n: int) -> str:
    """1,234,567 -> 1.23M. Keeps huge balances on one line."""
    sign = "-" if n < 0 else ""
    n = abs(int(n))
    if n < 1000:
        return f"{sign}{n}"
    idx = min((len(str(n)) - 1) // 3, len(_NUM_SUFFIXES) - 1)
    value = n / (1000 ** idx)
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{sign}{text}{_NUM_SUFFIXES[idx]}"


async def _lb_name(uid: int, econ: dict, cache: dict) -> str:
    if uid in cache:
        return cache[uid]
    user = bot.get_user(uid)
    if user is None:
        try:
            user = await bot.fetch_user(uid)
        except discord.HTTPException:
            user = None
    name = _format_econ_name(user, econ) if user else f"Unknown ({uid})"
    cache[uid] = name
    return name


def _lb_bar(balance: int, top: int) -> str:
    if top <= 0 or balance <= 0:
        return "▱" * 10
    filled = max(1, round(10 * balance / top))
    return "▰" * filled + "▱" * (10 - filled)


async def _lb_embed(ranked: list, page: int, viewer_id: int, cache: dict) -> discord.Embed:
    cfg = load_economy_config()
    crown = cfg.get("crown_owner")
    now = time.time()
    total = sum(max(0, e.get("balance", 0) + e.get("vault", 0)) for _, e in ranked)
    top_balance = (ranked[0][1].get("balance", 0) + ranked[0][1].get("vault", 0)) if ranked else 0
    pages = max(1, (len(ranked) + _LB_PAGE_SIZE - 1) // _LB_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = ranked[page * _LB_PAGE_SIZE:(page + 1) * _LB_PAGE_SIZE]
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    blocks = []
    for offset, (uid, econ) in enumerate(chunk):
        rank = page * _LB_PAGE_SIZE + offset + 1
        uid_i = int(uid)
        tags = ""
        if crown == uid_i:
            tags += " 👑"
        if now < econ.get("wanted_until", 0.0):
            tags += " 🚨"
        if now < econ.get("cursed_until", 0.0):
            tags += " 🧿"
        if econ.get("debt", 0) > 0 or econ.get("balance", 0) < 0:
            tags += " 🏦"
        name = await _lb_name(uid_i, econ, cache)
        balance = econ.get("balance", 0) + econ.get("vault", 0)  # net worth: wallet + vault
        head = f"{medals.get(rank, f'`#{rank:>2}`')} **{name}**{tags}"
        blocks.append(f"{head} — **{_short_num(balance)}** 🪙")
    embed = discord.Embed(
        title="👑 VHQCoins Leaderboard",
        description=(f"💰 **{_short_num(total)}** 🪙 total · 👥 **{len(ranked):,}** players\n" + "\n".join(blocks)),
        color=0xF1C40F if page == 0 else 0x7CF5FF,
    )
    my_rank = next((i for i, (u, _) in enumerate(ranked, 1) if int(u) == viewer_id), None)
    if my_rank:
        mine = ranked[my_rank - 1][1].get("balance", 0) + ranked[my_rank - 1][1].get("vault", 0)
        embed.set_footer(text=f"📍 You: #{my_rank} · {_short_num(mine)} 🪙 | Page {page + 1}/{pages}")
    else:
        embed.set_footer(text=f"Page {page + 1}/{pages}")
    return embed


class LeaderboardView(discord.ui.View):
    def __init__(self, author_id: int, ranked: list, page: int = 0):
        super().__init__(timeout=120)
        self.author_id, self.ranked, self.page = author_id, ranked, page
        self.cache: dict = {}
        self.message = None
        self.pages = max(1, (len(ranked) + _LB_PAGE_SIZE - 1) // _LB_PAGE_SIZE)
        self._sync_buttons()

    def _sync_buttons(self):
        self.prev_btn.disabled = self.page <= 0
        self.next_btn.disabled = self.page >= self.pages - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Run `!leaderboard` yourself to flip through the pages.", ephemeral=True)
            return False
        return True

    async def _show(self, interaction: discord.Interaction):
        self._sync_buttons()
        embed = await _lb_embed(self.ranked, self.page, self.author_id, self.cache)
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        await self._show(interaction)

    @discord.ui.button(label="📍 My rank", style=discord.ButtonStyle.primary)
    async def me_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        idx = next((i for i, (u, _) in enumerate(self.ranked) if int(u) == self.author_id), None)
        if idx is None:
            await interaction.response.send_message("You're not on the board yet — earn some coins first!", ephemeral=True)
            return
        self.page = idx // _LB_PAGE_SIZE
        await self._show(interaction)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        await self._show(interaction)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="leaderboard", aliases=["lb", "top"], description="See the richest VHQCoins holders")
async def leaderboard(ctx: commands.Context):
    if not await _economy_gate(ctx):
        return
    data = load_economy()
    ranked = sorted(data.items(), key=lambda kv: kv[1].get("balance", 0) + kv[1].get("vault", 0), reverse=True)
    if not ranked:
        await ctx.send("Nobody has any VHQCoins yet — be the first with `!daily` or `!work`.")
        return
    view = LeaderboardView(ctx.author.id, ranked)
    view.message = await ctx.send(embed=await _lb_embed(ranked, 0, ctx.author.id, view.cache), view=view)


async def _shop_item_autocomplete(interaction: discord.Interaction, current: str):
    query = (current or "").lower().strip()
    results = []
    for item in get_shop_items():
        name = str(item.get("name", ""))
        item_id = str(item.get("id", ""))
        if query and query not in name.lower() and query not in item_id.lower():
            continue
        price = int(item.get("price", 0))
        results.append(app_commands.Choice(name=f"{name} — {price:,} 🪙"[:100], value=name[:100]))
    return results[:25]


# --- Shop: sorted by category + price, with a select menu to buy --------------------------
_SHOP_CATEGORIES = [
    ("🎞️ Presets & Packs", ()),
    ("🎓 Edit Services", ("resubmit_pass", "perk")),
    ("📦 Crates", ("crate",)),
    ("⚡ Boosts & PvP", ("boost", "passive_boost", "luck_refill", "curse_token", "cleanse", "insurance", "bounty_token")),
    ("🎨 Cosmetics", ("badge", "theme")),
]


def _shop_category(kind: str, item: dict = None) -> str:
    if item and item.get("category"):
        return str(item["category"])
    for name, kinds in _SHOP_CATEGORIES:
        if kind in kinds:
            return name
    return "📦 Other"


def _shop_item_category(it: dict) -> str:
    return _shop_category(it.get("kind", "perk"), it)


def _shop_sorted(catalog: list) -> list:
    """Category order (see _SHOP_CATEGORIES), then cheapest first."""
    order = {name: i for i, (name, _) in enumerate(_SHOP_CATEGORIES)}
    return sorted(
        catalog,
        key=lambda it: (order.get(_shop_item_category(it), len(order)), int(it.get("price", 0)), str(it.get("name", ""))),
    )


def _shop_owned(item: dict, econ: dict) -> bool:
    if item.get("kind") == "theme":
        return item["id"] == econ.get("active_theme")
    if item.get("kind") == "badge":
        return item["id"] in econ["inventory"]
    return False  # boosts and perks can be bought again


def _shop_embed(econ: dict, prefix: str, items: list) -> discord.Embed:
    """Same look as !help: one section per category, one short entry per item."""
    embed = discord.Embed(
        title="🛒 VHQCoins Shop",
        description=(f"Your balance: **{econ['balance']:,}** 🪙\n"
                     f"**Pick an item in the menus below** — or use `{prefix}shop <item name>`.\n"
                     f"Crate odds in %: `{prefix}crate info`"),
        color=0x7CF5FF,
    )
    embed.set_footer(text="VHQCoins are virtual and have no real-world value.")
    if not items:
        embed.description += "\n\n*The shop is currently empty.*"
        return embed
    groups: dict = {}
    for it in items:
        groups.setdefault(_shop_item_category(it), []).append(it)
    for category in [name for name, _ in _SHOP_CATEGORIES] + ["📦 Other"]:
        if category not in groups:
            continue
        chunks, current = [], ""
        for it in groups[category]:
            status = "✅ Owned" if _shop_owned(it, econ) else f"**{int(it['price']):,}** 🪙"
            desc = str(it.get("description", ""))
            if len(desc) > 70:
                desc = desc[:67] + "…"
            line = f"{it.get('emoji', '')} **{it['name']}** — {status}\n↳ *{desc}*"
            if current and len(current) + len(line) + 1 > 1000:
                chunks.append(current)
                current = ""
            current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)
        for n, chunk in enumerate(chunks):
            embed.add_field(name=category if n == 0 else "\u200b", value=chunk, inline=False)
    return embed


async def _shop_purchase(user, match: dict, prefix: str, free: bool = False):
    """Buys `match` for `user` (free=True: it's a crate prize, no coins are taken). Returns (ok, kwargs-for-send)."""
    econ = get_user_economy(user.id)
    kind = match.get("kind", "perk")
    if kind == "theme" and econ.get("active_theme") == match["id"]:
        return False, {"content": f"You already own **{match['name']}** and it's already your active card theme."}
    if kind == "badge" and match["id"] in econ["inventory"]:
        return False, {"content": f"You already own **{match['name']}**."}
    if kind == "luck_refill":
        luck_cd = load_economy_config().get("luck_cooldown_hours", 24) * 3600
        if time.time() - econ.get("last_luck", 0.0) >= luck_cd:
            return False, {"content": f"🍀 Your `{prefix}luck` is already ready — no refill needed."}
    if kind == "cleanse" and time.time() >= econ.get("cursed_until", 0.0):
        return False, {"content": "✨ You're not cursed — no need to buy a Cleanse."}
    if kind == "insurance" and time.time() < econ.get("wanted_until", 0.0):
        return False, {"content": "🚨 Wanted players can't buy insurance."}
    if not free and econ["balance"] < match["price"]:
        return False, {"content": f"You need **{match['price']:,}** 🪙 for **{match['name']}** — you have **{econ['balance']:,}**."}

    if not free:
        add_coins(user.id, -match["price"])
    if not free and kind in ("curse_token", "cleanse", "insurance"):
        _pot_feed(user.id, match["price"], None, rate=1.0)  # like the commands, the fee feeds the Server Pot
    if kind == "crate":
        tier = match.get("tier", "common")
        crates = dict(econ.get("crates") or {})
        crates[tier] = crates.get(tier, 0) + 1
        set_user_economy(user.id, crates=crates)
        return True, {"content": f"{match['emoji']} {'Got' if free else 'Bought'} **{match['name']}** — you hold **{crates[tier]}**. Open it with `{prefix}crate {tier}` in a games channel."}
    if kind == "bounty_token":
        tokens = econ.get("bounty_tokens", 0) + 1
        set_user_economy(user.id, bounty_tokens=tokens)
        return True, {"content": f"{match['emoji']} {'Got' if free else 'Bought'} **{match['name']}** — you hold **{tokens}**. Use `{prefix}bounty @Name` to put it on someone."}
    if kind == "curse_token":
        tokens = econ.get("curse_tokens", 0) + 1
        set_user_economy(user.id, curse_tokens=tokens)
        return True, {"content": f"{match['emoji']} {'Got' if free else 'Bought'} **{match['name']}** — you now hold **{tokens}**. Use `{prefix}curse @Name` to spend one (free)."}
    if kind == "cleanse":
        set_user_economy(user.id, cursed_until=0.0)
        return True, {"content": f"{match['emoji']} Curse broken! Your earnings are back to normal."}
    if kind == "insurance":
        until = max(econ.get("protected_until", 0.0), time.time()) + match.get("hours", 24) * 3600
        set_user_economy(user.id, protected_until=until)
        return True, {"content": f"{match['emoji']} Insured! Nobody can rob you until <t:{int(until)}:R>."}
    if kind == "theme":
        set_user_economy(user.id, active_theme=match["id"])
        if match["id"] not in econ["inventory"]:
            set_user_economy(user.id, inventory=econ["inventory"] + [match["id"]])
        return True, {"content": f"{match['emoji']} Bought and equipped **{match['name']}**! Check `{prefix}stats` to see it."}
    if kind == "boost":
        current = get_user_economy(user.id)
        mult = match.get("multiplier", 2)
        base = max(current["boost_until"], time.time())
        keep_mult = current.get("boost_mult", 2) if has_active_boost(current) else 0
        set_user_economy(user.id, boost_until=base + match["hours"] * 3600, boost_mult=max(mult, keep_mult))
        return True, {"content": f"{match['emoji']} Bought **{match['name']}** — {mult}x earnings active for the next {match['hours']}h."}
    if kind == "passive_boost":
        current = get_user_economy(user.id)
        base = max(current.get("passive_boost_until", 0.0), time.time())
        set_user_economy(user.id, passive_boost_until=base + match["hours"] * 3600)
        return True, {"content": f"{match['emoji']} Bought **{match['name']}** — chat earnings doubled for the next {match['hours']}h."}
    if kind == "resubmit_pass":
        days = match.get("days", 7)
        expires = time.time() + days * 86400
        current = get_user_economy(user.id)
        set_user_economy(user.id, resubmit_passes=valid_resubmit_passes(current) + [expires])
        return True, {"content": f"{match['emoji']} Bought **{match['name']}** — valid for {days} days (expires <t:{int(expires)}:R>). "
                                 f"The Top Edits bot will let you resubmit once."}
    if kind == "luck_refill":
        set_user_economy(user.id, last_luck=0.0)
        return True, {"content": f"{match['emoji']} Luck refilled! You can use `{prefix}luck` again right now."}
    # Badges are stored permanently; perks (manual rewards) can be bought repeatedly.
    if kind != "perk":
        set_user_economy(user.id, inventory=econ["inventory"] + [match["id"]])
    embed = discord.Embed(
        title=f"{'Won' if free else 'Successfully Bought'} {match['name']}",
        description=match.get("redeem_note") or "Purchase complete — enjoy! (Virtual item, no real-world value.)",
        color=0x7CF5FF,
    )
    embed.add_field(name="Item", value=f"{match['emoji']} {match['name']}", inline=False)
    embed.add_field(name="Buyer", value=f"{user.mention} ({user})", inline=False)
    embed.set_thumbnail(url=user.display_avatar.url)
    return True, {"embed": embed}


class _ShopConfirmView(discord.ui.View):
    def __init__(self, user_id: int, item: dict, prefix: str):
        super().__init__(timeout=60)
        self.user_id, self.item, self.prefix = user_id, item, prefix
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="✅ Buy", style=discord.ButtonStyle.success)
    async def buy(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.done:
            return
        self.done = True
        self.stop()
        ok, kwargs = await _shop_purchase(interaction.user, self.item, self.prefix)
        if not ok:
            await interaction.response.edit_message(content=f"❌ {kwargs['content']}", view=None)
            return
        await interaction.response.edit_message(content=f"✅ Bought **{self.item['name']}**! The receipt is in the channel.", view=None)
        try:
            if "content" in kwargs:
                await interaction.channel.send(content=f"🛒 {interaction.user.mention}: {kwargs['content']}",
                                               allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.channel.send(embed=kwargs["embed"])
        except discord.HTTPException:
            await interaction.followup.send(**kwargs, ephemeral=True)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="Cancelled.", view=None)


class _ShopSelect(discord.ui.Select):
    def __init__(self, items: list, econ: dict, prefix: str, placeholder: str = "🛒 Pick an item to buy…"):
        options = []
        for it in items[:25]:
            desc = f"{int(it['price']):,} 🪙" + (" · ✅ Owned" if _shop_owned(it, econ) else "")
            try:
                options.append(discord.SelectOption(label=str(it["name"])[:100], value=it["id"], description=desc[:100],
                                                    emoji=it.get("emoji") or None))
            except Exception:
                options.append(discord.SelectOption(label=str(it["name"])[:100], value=it["id"], description=desc[:100]))
        super().__init__(placeholder=placeholder[:150], min_values=1, max_values=1, options=options)
        self.items = {it["id"]: it for it in items}
        self.prefix = prefix

    async def callback(self, interaction: discord.Interaction):
        item = self.items.get(self.values[0])
        if item is None:
            await interaction.response.send_message("That item doesn't exist anymore.", ephemeral=True)
            return
        econ = get_user_economy(interaction.user.id)
        await interaction.response.send_message(
            f"{item.get('emoji', '')} **{item['name']}** — **{int(item['price']):,}** 🪙\n{item.get('description', '')}\n\n"
            f"Your balance: **{econ['balance']:,}** 🪙. Buy it?",
            view=_ShopConfirmView(interaction.user.id, item, self.prefix), ephemeral=True)


class ShopView(discord.ui.View):
    def __init__(self, author_id: int, items: list, econ: dict, prefix: str):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.message = None
        # One menu per category (Discord allows 5 menus per message; extra categories join the last one)
        groups: dict = {}
        for it in items:
            groups.setdefault(_shop_item_category(it), []).append(it)
        ordered = [(name, groups[name]) for name in [n for n, _ in _SHOP_CATEGORIES] + ["📦 Other"] if name in groups]
        for name in [n for n in groups if n not in dict(ordered)]:
            ordered.append((name, groups[name]))
        if len(ordered) > 5:
            tail = [it for _, its in ordered[4:] for it in its]
            ordered = ordered[:4] + [("🛒 More items", tail)]
        for name, its in ordered:
            self.add_item(_ShopSelect(its, econ, prefix, placeholder=f"{name} — pick to buy…"))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This is someone else's shop menu — run `!shop` yourself.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@bot.hybrid_command(name="shop", description="Browse the VHQCoins shop, or buy an item: !shop <item>")
@app_commands.autocomplete(item=_shop_item_autocomplete)
@app_commands.describe(item="Item name to buy (leave blank to browse the shop)")
async def shop(ctx: commands.Context, *, item: str = None):
    if not await _economy_gate(ctx):
        return
    prefix = get_effective_prefix(ctx.guild.id if ctx.guild else None)
    catalog = _shop_sorted(get_shop_items())

    if not item:
        econ = get_user_economy(ctx.author.id)
        view = ShopView(ctx.author.id, catalog, econ, prefix)
        view.message = await ctx.send(embed=_shop_embed(econ, prefix, catalog), view=view)
        return

    # Purchase path — match by id or by name, case-insensitively.
    needle = item.strip().lower()
    match = next(
        (i for i in catalog if i["id"] == needle or i["name"].lower() == needle or needle in i["name"].lower()),
        None,
    )
    if not match:
        await ctx.send(f"Couldn't find an item called `{item}`. Run `{prefix}shop` with no arguments to browse.")
        return
    ok, kwargs = await _shop_purchase(ctx.author, match, prefix)
    await ctx.send(**kwargs)



# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit(
            "DISCORD_TOKEN environment variable is not set. "
            "Set it before running the bot (see .env.example)."
        )

    # Single-instance guard — catches the "two processes both connected
    # with the same token, both answering every command" scenario that
    # happens when a host restarts a new process without fully killing a
    # stale/hung one first. A PID lock file survives that kind of botched
    # restart even though nothing in memory does.
    _LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".voidhq.lock")

    def _pid_is_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        except Exception:
            return True
        # The PID exists — but after a container restart it is often reused by an
        # unrelated process. Only count it as another bot if it is really a Python process.
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return b"python" in f.read().lower()
        except OSError:
            return True

    if os.path.exists(_LOCK_FILE):
        try:
            with open(_LOCK_FILE, "r") as f:
                old_pid = int(f.read().strip())
        except (ValueError, OSError):
            old_pid = None
        if old_pid and old_pid != os.getpid() and _pid_is_alive(old_pid):
            raise SystemExit(
                f"Another VoidHQ process (PID {old_pid}) appears to still be running. "
                "Refusing to start a second one against the same bot token — this is "
                "exactly what causes every command to fire twice. Fully STOP the "
                "existing process first (not just Restart), then start again. If you're "
                "certain no other instance is actually running (e.g. the host crashed "
                f"hard and left this file behind), delete {_LOCK_FILE} and retry."
            )

    with open(_LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))

    try:
        bot.run(TOKEN)
    finally:
        try:
            with open(_LOCK_FILE, "r") as f:
                if f.read().strip() == str(os.getpid()):
                    os.remove(_LOCK_FILE)
        except OSError:
            pass
