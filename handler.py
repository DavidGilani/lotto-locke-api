import json
import os
import random
import re
import time
import hmac
import hashlib
import secrets
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote

from supabase import create_client, ClientOptions

# ============================================================
# SUPABASE CONNECTION
# ============================================================

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
# Lotto-Locke's tables live in their own schema inside a shared Supabase project
SUPABASE_SCHEMA = os.environ.get("SUPABASE_SCHEMA", "lottolocke")

_supabase_client = None

def get_db():
    global _supabase_client
    if _supabase_client is None:
        _supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY, options=ClientOptions(schema=SUPABASE_SCHEMA))
    return _supabase_client

def db():
    return get_db()

# ============================================================
# HELPERS
# ============================================================

def ok(data):
    return json.dumps(data)

def err(message):
    return json.dumps({"error": message})

# ============================================================
# TRAINER FUNCTIONS
# ============================================================

def create_trainer(body):
    try:
        trainer_name = body.get("trainerName", "").strip()
        pin = str(body.get("pin", "")).strip()
        version = body.get("version", "FireRed").strip()
        game_mode = body.get("gameMode", "solo").strip()

        if not trainer_name:
            return err("Please enter a trainer name.")
        if not pin or len(pin) < 4:
            return err("Please enter a PIN of at least 4 digits.")

        name = trainer_name.lower()
        display_name = trainer_name
        game_version = version if version in ALL_VERSIONS else "FireRed"
        mode = "2player" if game_mode == "2player" else "solo"

        # Check if trainer already exists
        existing = db().table("trainers").select("trainer").eq("trainer", name).execute()
        if existing.data:
            return err(f"Trainer '{display_name}' already exists! Choose a different name or resume your adventure.")

        share_code = str(random.randint(100000, 999999))
        db().table("trainers").insert({
            "trainer": name,
            "pin": hash_pin(pin),
            "version": game_version,
            "display_name": display_name,
            "game_mode": mode,
            "share_code": share_code
        }).execute()

        return ok({"success": True, "trainerName": name, "displayName": display_name,
                   "version": game_version, "gameMode": mode, "shareCode": share_code,
                   "token": make_token(name)})
    except Exception as e:
        return err(str(e))

def load_trainer(body):
    try:
        trainer_name = body.get("trainerName", "").strip()
        pin = str(body.get("pin", "")).strip()
        token = body.get("token", "")
        name = trainer_name.lower()

        if not trainer_name:
            return err("Please enter a trainer name.")
        if not pin and not valid_token(name, token):
            return err("Please enter your PIN.")

        result = db().table("trainers").select("*").eq("trainer", name).execute()
        if not result.data:
            return err(f"Trainer '{trainer_name}' not found. Please start a new adventure.")

        row = result.data[0]
        if not valid_token(name, token):
            if not check_pin(row.get("pin"), pin):
                return err("Incorrect PIN. Please try again.")
            if not (row.get("pin") or "").startswith("sha256$"):
                # Upgrade a legacy plain-text PIN to a salted hash
                db().table("trainers").update({"pin": hash_pin(pin)}).eq("trainer", name).execute()

        game_version = row.get("version") or "FireRed"
        display_name = row.get("display_name") or trainer_name
        game_mode = row.get("game_mode") or "solo"
        share_code = row.get("share_code") or ""

        if not share_code:
            share_code = str(random.randint(100000, 999999))
            db().table("trainers").update({"share_code": share_code}).eq("trainer", name).execute()

        # Journey results
        journey_data = db().table("journey_results").select("*").eq("trainer", name).execute()
        trainer_journey = [
            {"section": strip(r["section"]), "spinType": r["spin_type"], "pokemon": r["pokemon"], "version": r.get("version", "")}
            for r in journey_data.data
        ]

        # Catches (ordered by id so "My Team" always reflects catch order,
        # regardless of which row was most recently updated by an evolve/trade/faint)
        catches_data = db().table("trainer_catches").select("*").eq("trainer", name).order("id").execute()
        trainer_catches = [
            {
                "route": strip(r["route_id"]),
                "name": r["pokemon"],
                "version": r.get("version", ""),
                "fainted": r.get("status", "") == "fainted",
                "faintedInSection": r.get("fainted_in_section", ""),
                "originalName": r.get("original_pokemon", ""),
                "traded": r.get("trade_status", "") == "traded"
            }
            for r in catches_data.data
        ]

        # Punishments
        pun_data = db().table("punishment_results").select("*").eq("trainer", name).execute()
        trainer_punishments = [
            {
                "punishment": r["punishment"],
                "fullText": r.get("full_text", ""),
                "duration": r.get("duration", 1),
                "sectionSpun": strip(r.get("section_spun", "")),
                "expiresAfterSection": strip(r.get("expires_after_section", "")),
                "faintedKey": r.get("fainted_key", "")
            }
            for r in pun_data.data
        ]

        # Friends
        pending_requests = []
        friends = []
        new_acceptances = []
        try:
            friends_data = db().table("friends").select("*").or_(
                f"requester.eq.{name},recipient.eq.{name}"
            ).execute()
            for r in friends_data.data:
                requester = r["requester"]
                recipient = r["recipient"]
                status = r["status"]
                if recipient == name and status == "pending":
                    pending_requests.append({"from": requester, "timestamp": r.get("timestamp", "")})
                if status == "accepted" and (requester == name or recipient == name):
                    friend_name = recipient if requester == name else requester
                    if friend_name not in friends:
                        friends.append(friend_name)
                if requester == name and status == "accepted":
                    notified = r.get("notified", False)
                    if not notified and recipient not in new_acceptances:
                        new_acceptances.append(recipient)
                # collect display names for all friends
        except Exception:
            pass

        # Get display names for all friends and pending requesters
        all_names_to_lookup = list(set(friends + [r["from"] for r in pending_requests] + new_acceptances))
        display_names_map = {}
        try:
            if all_names_to_lookup:
                dn_result = db().table("trainers").select("trainer,display_name").execute()
                for dn_row in dn_result.data:
                    if dn_row["trainer"] in all_names_to_lookup:
                        display_names_map[dn_row["trainer"]] = dn_row.get("display_name") or dn_row["trainer"]
        except Exception:
            pass

        # Pick notifications
        pick_notifications = []
        try:
            notif_result = db().table("notifications").select("*").eq("recipient", name).eq("viewed", False).execute()
            for n in notif_result.data:
                sender_dn = display_names_map.get(n["sender"], n["sender"])
                pick_notifications.append({
                    "sender": n["sender"],
                    "senderDisplayName": sender_dn,
                    "section": n["section"]
                })
        except Exception:
            pass

        return ok({
            "success": True,
            "trainerName": name,
            "displayName": display_name,
            "version": game_version,
            "gameMode": game_mode,
            "shareCode": share_code,
            "token": make_token(name),
            "journeyResults": trainer_journey,
            "catches": trainer_catches,
            "punishments": trainer_punishments,
            "pendingRequests": pending_requests,
            "friends": friends,
            "newAcceptances": new_acceptances,
            "pickNotifications": pick_notifications
        })
    except Exception as e:
        return err(str(e))

def mark_acceptances_notified(body):
    try:
        name = body.get("trainerName", "").strip().lower()
        db().table("friends").update({"notified": True}).eq("requester", name).eq("status", "accepted").execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def save_game_mode(body):
    try:
        name = body.get("trainerName", "").strip().lower()
        game_mode = body.get("gameMode", "solo").strip()
        db().table("trainers").update({"game_mode": game_mode}).eq("trainer", name).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

# ============================================================
# SECTION / ENCOUNTER / EVOLUTION DATA
# ============================================================

HGSS_VERSIONS = ("HeartGold", "SoulSilver")
BDSP_VERSIONS = ("BrilliantDiamond", "ShiningPearl")
ALL_VERSIONS = ("FireRed", "LeafGreen") + HGSS_VERSIONS + BDSP_VERSIONS

def version_filter(version):
    """Reference-table version values that apply to this game (shared rows + exclusives)."""
    if version in HGSS_VERSIONS: return ["BothHGSS", version]
    if version in BDSP_VERSIONS: return ["BothBDSP", version]
    return ["Both", version]

def game_prefix(version):
    if version in HGSS_VERSIONS: return "hgss:"
    if version in BDSP_VERSIONS: return "bdsp:"
    return "frlg:"

# ============================================================
# AUTH HELPERS
# ============================================================
# Session tokens let the app re-load a trainer it has already logged in
# without re-sending the PIN. Signed with a server-only secret.
_SESSION_SECRET = (os.environ.get("SESSION_SECRET") or SUPABASE_KEY or "dev").encode()

def make_token(name):
    return hmac.new(_SESSION_SECRET, name.encode(), hashlib.sha256).hexdigest()

def valid_token(name, token):
    return bool(token) and hmac.compare_digest(str(token), make_token(name))

def hash_pin(pin):
    salt = secrets.token_hex(8)
    return f"sha256${salt}${hashlib.sha256((salt + pin).encode()).hexdigest()}"

def check_pin(stored, pin):
    stored = stored or ""
    if stored.startswith("sha256$"):
        _, salt, digest = stored.split("$", 2)
        return hmac.compare_digest(digest, hashlib.sha256((salt + pin).encode()).hexdigest())
    return bool(stored) and hmac.compare_digest(stored, pin)  # legacy plain-text PIN

# ============================================================
# REFERENCE DATA CACHE
# ============================================================
# wheels / sections / pokedex / evolutions / punishments only change when
# edited by hand in Supabase, so keep them in memory for a few minutes.
_REF_TTL = 600
_ref_cache = {}

class _Rows:
    def __init__(self, data):
        self.data = data

def ref_table(table):
    hit = _ref_cache.get(table)
    if hit and time.time() - hit[0] < _REF_TTL:
        return hit[1]
    rows = db().table(table).select("*").execute().data
    rows.sort(key=lambda r: r.get("id") or 0)
    _ref_cache[table] = (time.time(), rows)
    return rows

def cached_rows(table, version=None, section=None):
    rows = ref_table(table)
    if version:
        allowed = version_filter(version)
        rows = [r for r in rows if r.get("version") in allowed]
    if section is not None:
        rows = [r for r in rows if r.get("section") == section]
    return _Rows(rows)

def dex_types():
    return {r["name"]: (r.get("type1") or "normal").lower() for r in ref_table("pokedex")}

def evo_rows(version=None):
    """Evolution rows that exist in this game. Rows tagged games='BDSP' are Gen 4
    evolutions (e.g. Magneton -> Magnezone) that FRLG/HGSS can't do."""
    bdsp = version in BDSP_VERSIONS
    return [r for r in ref_table("evolutions") if not r.get("games") or (r.get("games") == "BDSP" and bdsp)]

def evo_family_map(version=None):
    """Two-way map: every Pokemon -> the Pokemon it evolves from/into."""
    evo_map = {}
    for r in evo_rows(version):
        base, evolved = r["base"], r["evolved"]
        evo_map.setdefault(base, [])
        evo_map.setdefault(evolved, [])
        if evolved not in evo_map[base]:
            evo_map[base].append(evolved)
        if base not in evo_map[evolved]:
            evo_map[evolved].append(base)
    return evo_map

# Badge images per boss section (kept in step with BADGE_MAP in the frontend index.html)
BADGE_MAP = {
    "Brock": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Boulder_Badge.png", "name": "Boulder Badge"},
    "Misty": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Cascade_Badge.png", "name": "Cascade Badge"},
    "Surge": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Thunder_Badge.png", "name": "Thunder Badge"},
    "Erika": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Rainbow_Badge.png", "name": "Rainbow Badge"},
    "Koga": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Soul_Badge.png", "name": "Soul Badge"},
    "Sabrina": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Marsh_Badge.png", "name": "Marsh Badge"},
    "Blaine": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Volcano_Badge.png", "name": "Volcano Badge"},
    "Giovanni": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Earth_Badge.png", "name": "Earth Badge"},
    "Falkner": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Zephyr_Badge.png", "name": "Zephyr Badge"},
    "Bugsy": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Hive_Badge.png", "name": "Hive Badge"},
    "Whitney": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Plain_Badge.png", "name": "Plain Badge"},
    "Morty": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Fog_Badge.png", "name": "Fog Badge"},
    "Chuck": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Storm_Badge.png", "name": "Storm Badge"},
    "Jasmine": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Mineral_Badge.png", "name": "Mineral Badge"},
    "Pryce": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Glacier_Badge.png", "name": "Glacier Badge"},
    "Clair": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Rising_Badge.png", "name": "Rising Badge"},
    "Janine": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Soul_Badge.png", "name": "Soul Badge"},
    "Blue": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Earth_Badge.png", "name": "Earth Badge"},
    "Indigo Plateau": {"emoji": "\U0001f3c6", "name": "Kanto Champion"},
    "Post-game": {"emoji": "\u2b50", "name": "Complete!"},
    "Lance": {"emoji": "\U0001f3c6", "name": "Johto Champion"},
    "E4Rematch": {"emoji": "\u2b50", "name": "Complete!"},
    "Red": {"emoji": "\U0001f525", "name": "Defeated Red!"},
    # BDSP - Sinnoh
    "Roark": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Coal_Badge.png", "name": "Coal Badge"},
    "Gardenia": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Forest_Badge.png", "name": "Forest Badge"},
    "Maylene": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Cobble_Badge.png", "name": "Cobble Badge"},
    "Wake": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Fen_Badge.png", "name": "Fen Badge"},
    "Fantina": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Relic_Badge.png", "name": "Relic Badge"},
    "Byron": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Mine_Badge.png", "name": "Mine Badge"},
    "Candice": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Icicle_Badge.png", "name": "Icicle Badge"},
    "Volkner": {"url": "https://bulbapedia.bulbagarden.net/wiki/Special:FilePath/Beacon_Badge.png", "name": "Beacon Badge"},
    "Cynthia": {"emoji": "\U0001f3c6", "name": "Sinnoh Champion"},
}

def pfx(version, name):
    if not name: return name
    if ":" in name: return name
    return game_prefix(version) + name

def strip(val):
    if not val: return val
    for p in ("frlg:", "hgss:", "bdsp:"):
        if val.startswith(p): return val[len(p):]
    return val

def get_trainer_version(trainer_name):
    try:
        r = db().table("trainers").select("version").eq("trainer", trainer_name).execute()
        if r.data: return r.data[0].get("version") or "FireRed"
    except Exception: pass
    return "FireRed"

def get_section_data(params):
    try:
        version = params.get("version", ["FireRed"])[0]
        result = cached_rows("sections", version)
        return ok([{
            "shortName": r["short_name"],
            "fullName": r.get("full_name", ""),
            "bossImage": r.get("boss_image", ""),
            "levelCap": r.get("level_cap", "")
        } for r in result.data])
    except Exception as e:
        return err(str(e))

def _bonus_wheels(trainer_name, version, only_section=None):
    """Catch-up wheels for sections with no new Pokemon, keyed by section.
    BonusMandate pool = Pokemon on earlier sections' wheels not yet caught or
    excluded. Cull pool = alive, non-mandated team members (only when >= 10).
    Sections that have their own wheel just get {"hasNormalWheel": True}."""
    section_order = [r["short_name"] for r in cached_rows("sections", version).data]
    section_idx = {name: i for i, name in enumerate(section_order)}
    wheel_rows = cached_rows("wheels", version).data
    wheel_sections = {r["section"] for r in wheel_rows}

    targets = [only_section] if only_section else section_order
    out = {s: {"hasNormalWheel": True, "sectionName": s} for s in targets if s in wheel_sections}
    need = [s for s in targets if s not in wheel_sections]
    if not need:
        return out

    catches = db().table("trainer_catches").select("pokemon,status").eq("trainer", trainer_name).order("id").execute().data
    spins = db().table("journey_results").select("pokemon,spin_type").eq("trainer", trainer_name).in_("spin_type", ["Exclude", "BonusCull", "Mandate", "BonusMandate"]).execute().data
    caught = {r["pokemon"] for r in catches}
    excluded = {r["pokemon"] for r in spins if r["spin_type"] in ("Exclude", "BonusCull")}
    culled = {r["pokemon"] for r in spins if r["spin_type"] == "BonusCull"}
    mandated = {r["pokemon"] for r in spins if r["spin_type"] in ("Mandate", "BonusMandate")}
    dex_map = dex_types()

    def item(p):
        return {"name": p, "image": "", "type": dex_map.get(p, "normal"), "weight": 1}

    non_mandatory_alive = [r["pokemon"] for r in catches
                           if r.get("status", "") != "fainted" and r["pokemon"] not in mandated and r["pokemon"] not in culled]
    cull_eligible = len(non_mandatory_alive) >= 10
    cull_items = [item(p) for p in non_mandatory_alive] if cull_eligible else []

    for s in need:
        if s not in section_idx:
            out[s] = {"bonusPool": [], "cullPool": [], "noBonus": True}
            continue
        idx = section_idx[s]
        earlier = {r["pokemon"] for r in wheel_rows if section_idx.get(r["section"], idx) < idx}
        bonus_items = [item(p) for p in sorted(earlier) if p not in caught and p not in excluded]
        out[s] = {
            "bonusPool": bonus_items,
            "cullPool": cull_items,
            "noBonus": len(bonus_items) == 0,
            "cullEligible": cull_eligible,
            "sectionName": s,
        }
    return out

def get_bonus_wheel_data(params):
    try:
        trainer_name = params.get("trainerName", [""])[0].lower()
        section_name = params.get("sectionName", [""])[0]
        version = params.get("version", ["FireRed"])[0]
        return ok(_bonus_wheels(trainer_name, version, section_name)[section_name])
    except Exception as e:
        return err(str(e))

def get_all_bonus_wheel_data(params):
    """Every section's bonus wheel in one request (the app used to ask once per section)."""
    try:
        trainer_name = params.get("trainerName", [""])[0].lower()
        version = params.get("version", ["FireRed"])[0]
        return ok(_bonus_wheels(trainer_name, version))
    except Exception as e:
        return err(str(e))


def get_encounter_data(params):
    try:
        version = params.get("version", ["FireRed"])[0]
        result = db().table("master_encounters").select("*").in_("version", version_filter(version)).order("id").execute()
        section_order = []
        section_map = {}
        for r in result.data:
            section_name = r["section"]
            route_name = r["route"]
            pkmn_name = r["pokemon"]
            if section_name not in section_map:
                section_map[section_name] = {"name": section_name, "routes": [], "route_map": {}}
                section_order.append(section_name)
            sec = section_map[section_name]
            if route_name not in sec["route_map"]:
                route_entry = {"name": route_name, "pokemon": []}
                sec["routes"].append(route_entry)
                sec["route_map"][route_name] = route_entry
            sec["route_map"][route_name]["pokemon"].append(pkmn_name)
        structured = [{"name": s["name"], "routes": s["routes"]} for s in [section_map[n] for n in section_order]]
        return ok(structured)
    except Exception as e:
        return err(str(e))

def get_evolution_data(params):
    try:
        evo_map = evo_family_map(params.get("version", [""])[0])
        return ok(evo_map)
    except Exception as e:
        return err(str(e))

def get_full_evolution_map(params):
    try:
        next_evo_map = {}
        for r in evo_rows(params.get("version", [""])[0]):
            s1 = r["base"]
            s2 = r["evolved"]
            s3 = r.get("stage3", "")
            if s1 and s2:
                next_evo_map.setdefault(s1, [])
                if s2 not in next_evo_map[s1]:
                    next_evo_map[s1].append(s2)
            if s2 and s3:
                next_evo_map.setdefault(s2, [])
                if s3 not in next_evo_map[s2]:
                    next_evo_map[s2].append(s3)
        return ok(next_evo_map)
    except Exception as e:
        return err(str(e))

def get_trade_data(params):
    try:
        version = params.get("version", ["FireRed"])[0]
        result = db().table("trades").select("*").in_("version", version_filter(version)).execute()
        return ok([{"give": r["give"], "receive": r["receive"], "version": r["version"]} for r in result.data])
    except Exception as e:
        return err(str(e))

# ============================================================
# WHEEL DATA
# ============================================================

def get_journey_wheel_data(params):
    try:
        section_name = params.get("sectionName", [""])[0]
        spin_type = params.get("spinType", [""])[0]
        version = params.get("version", ["FireRed"])[0]
        trainer_name = params.get("trainerName", [""])[0].lower()

        wheel_result = cached_rows("wheels", version, section_name)
        section_pokemon = [r["pokemon"] for r in wheel_result.data]

        # Already spun for this section (so we don't offer the same slot twice)
        spun_result = db().table("journey_results").select("pokemon").eq("trainer", trainer_name).eq("section", pfx(version, section_name)).in_("spin_type", ["Mandate", "Exclude"]).execute()
        spun = set(r["pokemon"] for r in spun_result.data)

        # Globally excluded across all sections — must never appear on any future wheel
        excluded_result = db().table("journey_results").select("pokemon").eq("trainer", trainer_name).eq("spin_type", "Exclude").execute()
        excluded = set(r["pokemon"] for r in excluded_result.data)

        blocked = spun | excluded
        available = [p for p in section_pokemon if p not in blocked]
        list_to_use = available if available else [p for p in section_pokemon if p not in excluded]
        random.shuffle(list_to_use)

        dex_map = dex_types()

        wheel_items = [{"name": p, "image": "", "type": dex_map.get(p, "normal"), "weight": 1} for p in list_to_use]
        return ok({"wheelData": wheel_items, "currentGame": version, "targetRow": 0, "sectionName": section_name, "spinType": spin_type})
    except Exception as e:
        return err(str(e))

def get_elite4_wheel_data(params):
    try:
        version = params.get("version", ["FireRed"])[0]
        trainer_name = params.get("trainerName", [""])[0].lower()

        wheel_result = cached_rows("wheels", version, "Indigo Plateau")
        section_pokemon = [r["pokemon"] for r in wheel_result.data]

        excluded_result = db().table("journey_results").select("pokemon").eq("trainer", trainer_name).eq("spin_type", "Exclude").execute()
        excluded = [r["pokemon"] for r in excluded_result.data]

        caught_result = db().table("trainer_catches").select("pokemon").eq("trainer", trainer_name).execute()
        caught = [r["pokemon"] for r in caught_result.data]

        available = [p for p in section_pokemon if p not in excluded and p not in caught]
        if not available:
            return ok({"noNewPokemon": True})

        dex_map = dex_types()

        random.shuffle(available)
        wheel_items = [{"name": p, "image": "", "type": dex_map.get(p, "normal"), "weight": 1} for p in available]
        return ok({"wheelData": wheel_items, "currentGame": version, "targetRow": 0, "sectionName": "Indigo Plateau", "spinType": ""})
    except Exception as e:
        return err(str(e))

def get_2player_picks(params):
    try:
        section_name = params.get("sectionName", [""])[0]
        version = params.get("version", ["FireRed"])[0]
        trainer_name = params.get("trainerName", [""])[0].lower()

        wheel_result = cached_rows("wheels", version, section_name)
        section_pokemon = [r["pokemon"] for r in wheel_result.data]

        if section_name == "Indigo Plateau":
            excluded_result = db().table("journey_results").select("pokemon").eq("trainer", trainer_name).eq("spin_type", "Exclude").execute()
            excluded = [r["pokemon"] for r in excluded_result.data]
            caught_result = db().table("trainer_catches").select("pokemon").eq("trainer", trainer_name).execute()
            caught = [r["pokemon"] for r in caught_result.data]
            section_pokemon = [p for p in section_pokemon if p not in excluded and p not in caught]
            if not section_pokemon:
                return ok({"noNewPokemon": True})

        dex_map = dex_types()

        random.shuffle(section_pokemon)
        picks = section_pokemon[:min(3, len(section_pokemon))]
        return ok({"picks": [{"name": p, "type": dex_map.get(p, "normal")} for p in picks], "sectionName": section_name})
    except Exception as e:
        return err(str(e))

def get_punishment_data(params):
    try:
        trainer_name = params.get("trainerName", [""])[0].lower()
        current_section = params.get("currentSection", [""])[0]
        version = params.get("version", ["FireRed"])[0]

        # Fetch this version's sections in order
        sections_result = cached_rows("sections", version)
        section_order = [r["short_name"] for r in sections_result.data]

        def section_index(name):
            try:
                return section_order.index(name)
            except ValueError:
                return len(section_order) - 1

        current_idx = section_index(current_section) if current_section else 0

        # Only exclude punishments that are still active (expires_after_section is at or after current section)
        active_result = db().table("punishment_results").select("punishment,expires_after_section").eq("trainer", trainer_name).execute()
        active_names = set()
        for r in active_result.data:
            expires = strip(r.get("expires_after_section", ""))
            expires_idx = section_index(expires) if expires else len(section_order) - 1
            if expires_idx >= current_idx:
                active_names.add(r["punishment"])

        pun_result = cached_rows("punishments")
        formatted = []
        for r in pun_result.data:
            name = r["name"]
            if name in active_names:
                continue
            formatted.append({
                "name": name,
                "image": r.get("image", ""),
                "fullText": r.get("full_text", ""),
                "weight": random.randint(1, 3),
                "type": "normal"
            })

        if not formatted:
            return ok([{"name": "No Punishments", "image": "", "fullText": "No punishments available", "weight": 1, "type": "normal"}])

        random.shuffle(formatted)
        return ok(formatted)
    except Exception as e:
        return err(str(e))

# ============================================================
# BOSS DATA
# ============================================================

def get_boss_data(params):
    try:
        section_name = params.get("sectionName", [""])[0]
        version = params.get("version", ["FireRed"])[0]

        def build_boss_entry(r):
            team = []
            for slot in range(1, 7):
                pkmn = r.get(f"slot{slot}_name", "")
                level = r.get(f"slot{slot}_level", "")
                if pkmn:
                    team.append({"name": pkmn, "level": level})
            return {
                "boss": r.get("boss", ""),
                "team": team,
                "notes": r.get("notes", ""),
                "version": r.get("version", "Both")
            }

        is_hgss = version in ("HeartGold", "SoulSilver")
        is_multi = section_name in ["Indigo Plateau", "Post-game", "Lance", "E4Rematch", "Cynthia"]
        if is_multi:
            if section_name == "Cynthia":
                elite_names = ["Aaron", "Bertha", "Flint", "Lucian"]
                champ_key = "Cynthia"
            elif section_name in ("Indigo Plateau", "Lance"):
                elite_names = (["Will", "Koga", "Bruno", "Karen"] if is_hgss else ["Lorelei", "Bruno", "Agatha", "Lance"])
                champ_key = "Lance" if is_hgss else "Indigo Plateau"
            elif section_name == "E4Rematch":
                elite_names = ["Will Rematch", "Koga Rematch", "Bruno Rematch", "Karen Rematch"]
                champ_key = "E4Rematch"
            elif version in BDSP_VERSIONS:
                elite_names = ["Aaron Rematch", "Bertha Rematch", "Flint Rematch", "Lucian Rematch"]
                champ_key = "Post-game"
            else:
                elite_names = ["Lorelei Rematch", "Bruno Rematch", "Agatha Rematch", "Lance Rematch"]
                champ_key = "Post-game"
            entries = []
            for ename in elite_names:
                result = db().table("bosses").select("*").eq("boss", ename).in_("version", version_filter(version)).execute()
                if result.data:
                    match = next((r for r in result.data if r.get("version") == version), result.data[0])
                    entries.append(build_boss_entry(match))
            champ_result = db().table("bosses").select("*").eq("boss", champ_key).in_("version", version_filter(version)).execute()
            for r in champ_result.data:
                entries.append(build_boss_entry(r))
            return ok({"multiRow": True, "entries": entries})

        result = db().table("bosses").select("*").eq("boss", section_name).in_("version", version_filter(version)).execute()
        if not result.data:
            return ok(None)
        # Prefer exact version match
        match = next((r for r in result.data if r.get("version") == version), result.data[0])
        return ok({"multiRow": False, "entries": [build_boss_entry(match)]})
    except Exception as e:
        return err(str(e))

# ============================================================
# JOURNEY RESULTS
# ============================================================

def save_journey_result(body):
    try:
        trainer = body.get("trainerName", "unknown").strip().lower()
        version = body.get("version", "") or get_trainer_version(trainer)
        db().table("journey_results").insert({
            "trainer": trainer,
            "section": pfx(version, body.get("sectionName", "")),
            "spin_type": body.get("spinType", ""),
            "pokemon": body.get("pokemon", ""),
            "version": version
        }).execute()
        return ok("Success")
    except Exception as e:
        return err(str(e))

def delete_journey_result(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        section_name = body.get("sectionName", "").strip()
        spin_type = body.get("spinType", "").strip()
        version = body.get("version", "") or get_trainer_version(trainer)
        db().table("journey_results").delete().eq("trainer", trainer).eq("section", pfx(version, section_name)).eq("spin_type", spin_type).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def delete_2player_picks(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        section_name = body.get("sectionName", "").strip()
        version = body.get("version", "") or get_trainer_version(trainer)
        db().table("journey_results").delete().eq("trainer", trainer).eq("section", pfx(version, section_name)).in_("spin_type", ["Pick1", "Pick2", "Pick3"]).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

# ============================================================
# CATCHES
# ============================================================

def record_catch(body):
    try:
        trainer = body.get("trainerName", "unknown").strip().lower()
        pkmn_name = body.get("pkmnName", "")
        route_id = body.get("routeId", "")
        version = body.get("version", "FireRed")
        stored_rid = pfx(version, route_id)

        if pkmn_name == "__UNCATCH__":
            db().table("trainer_catches").delete().eq("trainer", trainer).eq("route_id", stored_rid).execute()
            return ok(True)

        existing = db().table("trainer_catches").select("id").eq("trainer", trainer).eq("route_id", stored_rid).execute()
        if existing.data:
            db().table("trainer_catches").update({"pokemon": pkmn_name, "version": version}).eq("trainer", trainer).eq("route_id", stored_rid).execute()
        else:
            db().table("trainer_catches").insert({
                "trainer": trainer,
                "route_id": stored_rid,
                "pokemon": pkmn_name,
                "version": version,
                "status": "",
                "original_pokemon": "",
                "trade_status": ""
            }).execute()
        return ok(True)
    except Exception as e:
        return err(str(e))

def save_fainted_pokemon(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        route_id = body.get("routeId", "").strip()
        _ver = body.get("version","") or get_trainer_version(body.get("trainerName","").strip().lower())
        route_id = pfx(_ver, route_id)
        pkmn_name = body.get("pkmnName", "").strip()
        fainted = body.get("fainted", False)
        fainted_in_section = body.get("faintedInSection", "")
        update_data = {"status": "fainted" if fainted else ""}
        if fainted and fainted_in_section:
            update_data["fainted_in_section"] = fainted_in_section
        elif not fainted:
            update_data["fainted_in_section"] = ""
        db().table("trainer_catches").update(update_data).eq("trainer", trainer).eq("route_id", route_id).eq("pokemon", pkmn_name).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def save_pokemon_evolution(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        route_id = pfx(get_trainer_version(trainer), body.get("routeId", "").strip())
        old_name = body.get("oldName", "").strip()
        new_name = body.get("newName", "").strip()
        route_id = pfx(get_trainer_version(trainer), route_id)
        db().table("trainer_catches").update({"pokemon": new_name}).eq("trainer", trainer).eq("route_id", route_id).eq("pokemon", old_name).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def save_pokemon_trade(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        route_id = body.get("routeId", "").strip()
        old_name = body.get("oldName", "").strip()
        new_name = body.get("newName", "").strip()
        db().table("trainer_catches").update({
            "pokemon": new_name,
            "original_pokemon": old_name,
            "trade_status": "traded"
        }).eq("trainer", trainer).eq("route_id", route_id).eq("pokemon", old_name).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def undo_pokemon_trade(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        route_id = pfx(get_trainer_version(trainer), body.get("routeId", "").strip())
        current_name = body.get("currentName", "").strip()
        original_name = body.get("originalName", "").strip()
        db().table("trainer_catches").update({
            "pokemon": original_name,
            "original_pokemon": "",
            "trade_status": ""
        }).eq("trainer", trainer).eq("route_id", route_id).eq("pokemon", current_name).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

# ============================================================
# PUNISHMENTS
# ============================================================

def save_punishment_result(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        db().table("punishment_results").insert({
            "trainer": trainer,
            "punishment": body.get("punishment", ""),
            "full_text": body.get("fullText", ""),
            "duration": body.get("duration", 1),
            "section_spun": pfx(get_trainer_version(trainer), body.get("sectionSpun", "")),
            "expires_after_section": pfx(get_trainer_version(trainer), body.get("expiresAfterSection", "")),
            "fainted_key": body.get("faintedKey", "")
        }).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def delete_punishment_result(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        punishment = body.get("punishment", "").strip()
        section_spun = body.get("sectionSpun", "").strip()
        version = get_trainer_version(trainer)
        db().table("punishment_results").delete().eq("trainer", trainer).eq("punishment", punishment).eq("section_spun", pfx(version, section_spun)).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

# ============================================================
# BOSS BATTLE LOG
# ============================================================

def save_boss_battle_log(body):
    try:
        trainer = body.get("trainerName", "").strip().lower()
        slots = body.get("slots", [])
        version = body.get("version", "") or get_trainer_version(trainer)
        db().table("boss_battle_log").insert({
            "trainer": trainer,
            "section": pfx(version, body.get("sectionName", "")),
            "slot1": slots[0] if len(slots) > 0 else "",
            "slot2": slots[1] if len(slots) > 1 else "",
            "slot3": slots[2] if len(slots) > 2 else "",
            "slot4": slots[3] if len(slots) > 3 else "",
            "slot5": slots[4] if len(slots) > 4 else "",
            "slot6": slots[5] if len(slots) > 5 else "",
            "result": body.get("result", ""),
            "timestamp": datetime.now().isoformat()
        }).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def get_boss_battle_log(params):
    try:
        trainer = params.get("trainerName", [""])[0].lower()
        section_name = params.get("sectionName", [""])[0]
        version = params.get("version", ["FireRed"])[0] or get_trainer_version(trainer)
        result = db().table("boss_battle_log").select("*").eq("trainer", trainer).eq("section", pfx(version, section_name)).execute()
        rows = [
            {"slots": [r[f"slot{i}"] for i in range(1,7) if r.get(f"slot{i}")], "result": r.get("result", "")}
            for r in result.data
        ]
        return ok(rows)
    except Exception as e:
        return err(str(e))

def get_defeated_sections(params):
    try:
        trainer = params.get("trainerName", [""])[0].lower()
        result = db().table("boss_battle_log").select("section").eq("trainer", trainer).eq("result", "Defeated").execute()
        defeated = []
        for r in result.data:
            sn = strip(r["section"])
            if sn not in defeated:
                defeated.append(sn)
        return ok(defeated)
    except Exception as e:
        return err(str(e))

# ============================================================
# FRIENDS
# ============================================================

def search_trainer(params):
    try:
        search_name = params.get("searchName", [""])[0].strip().lower()
        if not search_name or len(search_name) < 2:
            return err("Please enter at least 2 characters.")
        result = db().table("trainers").select("trainer,display_name").execute()
        results = []
        for r in result.data:
            trainer_key = r["trainer"]
            display_name = r.get("display_name") or trainer_key
            if search_name in trainer_key or search_name in display_name.lower():
                results.append({"trainerName": trainer_key, "displayName": display_name})
        return ok({"results": results[:10]})
    except Exception as e:
        return err(str(e))

def send_friend_request(body):
    try:
        req = body.get("requesterName", "").strip().lower()
        rec = body.get("recipientName", "").strip().lower()
        if req == rec:
            return err("You can't send a friend request to yourself.")

        existing = db().table("friends").select("*").or_(
            f"and(requester.eq.{req},recipient.eq.{rec}),and(requester.eq.{rec},recipient.eq.{req})"
        ).execute()

        if existing.data:
            r = existing.data[0]
            status = r["status"]
            if status == "accepted":
                return err("You are already friends!")
            if status == "pending":
                return ok({"success": True})
            if status == "declined":
                db().table("friends").update({"status": "pending", "timestamp": datetime.now().isoformat()}).eq("id", r["id"]).execute()
                return ok({"success": True})

        db().table("friends").insert({
            "requester": req,
            "recipient": rec,
            "status": "pending",
            "timestamp": datetime.now().isoformat()
        }).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def accept_friend_request(body):
    try:
        rec = body.get("recipientName", "").strip().lower()
        req = body.get("requesterName", "").strip().lower()
        db().table("friends").update({"status": "accepted"}).eq("requester", req).eq("recipient", rec).eq("status", "pending").execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def decline_friend_request(body):
    try:
        rec = body.get("recipientName", "").strip().lower()
        req = body.get("requesterName", "").strip().lower()
        db().table("friends").update({"status": "declined"}).eq("requester", req).eq("recipient", rec).eq("status", "pending").execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def remove_friend(body):
    try:
        t = body.get("trainerName", "").strip().lower()
        f = body.get("friendName", "").strip().lower()
        db().table("friends").delete().or_(
            f"and(requester.eq.{t},recipient.eq.{f}),and(requester.eq.{f},recipient.eq.{t})"
        ).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def get_friend_view_data(params):
    try:
        friend_name = params.get("friendTrainerName", [""])[0].strip().lower()

        trainer_result = db().table("trainers").select("*").eq("trainer", friend_name).execute()
        if not trainer_result.data:
            return err("Trainer not found.")
        row = trainer_result.data[0]
        display_name = row.get("display_name") or friend_name
        version = row.get("version") or "FireRed"
        game_mode = row.get("game_mode") or "solo"

        journey_data = db().table("journey_results").select("*").eq("trainer", friend_name).execute()
        catches_data = db().table("trainer_catches").select("*").eq("trainer", friend_name).order("id").execute()
        pun_data = db().table("punishment_results").select("*").eq("trainer", friend_name).execute()

        sections_result = cached_rows("sections", version)
        sections_data = [{
            "shortName": r["short_name"],
            "fullName": r.get("full_name", ""),
            "bossImage": r.get("boss_image", ""),
            "levelCap": r.get("level_cap", "")
        } for r in sections_result.data]

        evo_map = evo_family_map(version)

        enc_result = db().table("master_encounters").select("*").in_("version", version_filter(version)).order("id").execute()
        encounter_data = {}
        encounter_route_map = {}
        for r in enc_result.data:
            sec = r["section"]
            route_name = r["route"]
            pkmn_name = r["pokemon"]
            if sec not in encounter_data:
                encounter_data[sec] = []
                encounter_route_map[sec] = {}
            if route_name not in encounter_route_map[sec]:
                route_entry = {"name": route_name, "pokemon": []}
                encounter_data[sec].append(route_entry)
                encounter_route_map[sec][route_name] = route_entry
            encounter_route_map[sec][route_name]["pokemon"].append(pkmn_name)

        bbl_result = db().table("boss_battle_log").select("section").eq("trainer", friend_name).eq("result", "Defeated").execute()
        defeated_sections = []
        for r in bbl_result.data:
            sn = strip(r["section"])
            if sn not in defeated_sections:
                defeated_sections.append(sn)

        spin_map = {}
        for r in journey_data.data:
            sec = strip(r["section"])
            type_ = r["spin_type"]
            pkmn = r["pokemon"]
            spin_map.setdefault(sec, {"picks": []})
            if type_ == "Mandate":
                spin_map[sec]["mandate"] = pkmn
            elif type_ == "Exclude":
                spin_map[sec]["exclude"] = pkmn
            elif type_ in ["Pick1", "Pick2", "Pick3"]:
                spin_map[sec]["picks"].append({"spinType": type_, "pokemon": pkmn})

        catch_map = {}
        for r in catches_data.data:
            catch_map[strip(r["route_id"])] = {
                "name": r["pokemon"],
                "fainted": r.get("status", "") == "fainted",
                "originalName": r.get("original_pokemon", ""),
                "traded": r.get("trade_status", "") == "traded"
            }

        current_section_index = 0
        for idx, sec in enumerate(sections_data):
            if sec["shortName"] in defeated_sections and idx + 1 > current_section_index:
                current_section_index = idx + 1
        if current_section_index >= len(sections_data) and sections_data:
            current_section_index = len(sections_data) - 1

        def get_family(pkmn_name):
            family = {pkmn_name: True}
            to_check = [pkmn_name]
            while to_check:
                cur = to_check.pop()
                for rel in evo_map.get(cur, []):
                    if rel not in family:
                        family[rel] = True
                        to_check.append(rel)
            return family

        all_mandate_names = [r["pokemon"] for r in journey_data.data if r["spin_type"] == "Mandate"]

        team_mandatory, team_regular, team_graveyard = [], [], []
        for r in catches_data.data:
            catch_name = r["pokemon"]
            fainted = r.get("status", "") == "fainted"
            traded = r.get("trade_status", "") == "traded"
            original_name = r.get("original_pokemon", "")
            route = strip(r["route_id"])
            fam = get_family(catch_name)
            fam_orig = get_family(original_name) if original_name else {}
            is_mand = any(mn in fam or mn in fam_orig for mn in all_mandate_names)
            entry = {"name": catch_name, "route": route, "fainted": fainted, "traded": traded, "originalName": original_name, "isMand": is_mand}
            if fainted:
                team_graveyard.append(entry)
            elif is_mand:
                team_mandatory.append(entry)
            else:
                team_regular.append(entry)

        active_punishments = []
        for p in pun_data.data:
            expires_after = strip(p.get("expires_after_section", ""))
            section_spun = strip(p.get("section_spun", ""))
            exp_idx = len(sections_data) - 1
            for i, sec in enumerate(sections_data):
                if sec["shortName"] == expires_after:
                    exp_idx = i
                    break
            if exp_idx >= current_section_index:
                active_punishments.append([
                    p.get("trainer", ""),
                    p.get("punishment", ""),
                    p.get("full_text", ""),
                    p.get("duration", 1),
                    section_spun,
                    expires_after
                ])

        return ok({
            "displayName": display_name,
            "version": version,
            "gameMode": game_mode,
            "sectionsData": sections_data,
            "spinMap": spin_map,
            "catchMap": catch_map,
            "encounterData": encounter_data,
            "defeatedSections": defeated_sections,
            "currentSectionIndex": current_section_index,
            "teamMandatory": team_mandatory,
            "teamRegular": team_regular,
            "teamGraveyard": team_graveyard,
            "activePunishments": active_punishments,
            "evoMap": evo_map
        })
    except Exception as e:
        return err(str(e))

def get_friend_share_url(params):
    try:
        friend_name = params.get("friendTrainerName", [""])[0].strip().lower()
        result = db().table("trainers").select("share_code,display_name").eq("trainer", friend_name).execute()
        if not result.data:
            return err("Trainer not found.")
        row = result.data[0]
        share_code = row.get("share_code", "")
        if not share_code:
            return err("This trainer hasn't generated a share link yet.")
        display_name = row.get("display_name") or friend_name
        base_url = os.environ.get("VERCEL_URL", "")
        if base_url and not base_url.startswith("http"):
            base_url = "https://" + base_url
        url = f"{base_url}/friend?code={friend_name}-{share_code}"
        return ok({"success": True, "url": url, "displayName": display_name})
    except Exception as e:
        return err(str(e))

def send_pick_notification(body):
    try:
        sender = body.get("senderName", "").strip().lower()
        recipient = body.get("recipientName", "").strip().lower()
        section = body.get("sectionName", "").strip()
        if not sender or not recipient or not section:
            return err("Missing fields.")
        db().table("notifications").insert({
            "sender": sender,
            "recipient": recipient,
            "section": section,
            "viewed": False
        }).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def mark_pick_notifications_viewed(body):
    try:
        recipient = body.get("trainerName", "").strip().lower()
        db().table("notifications").update({"viewed": True}).eq("recipient", recipient).eq("viewed", False).execute()
        return ok({"success": True})
    except Exception as e:
        return err(str(e))

def get_sprite_base64(params):
    try:
        import urllib.request
        name = params.get("name", [""])[0].strip()
        if not name:
            return err("No name provided.")
        img_name = name.lower().replace(" ", "-").replace(".", "").replace("'", "")
        if name == "Nidoran\u2640": img_name = "nidoran-f"
        if name == "Nidoran\u2642": img_name = "nidoran-m"
        url = f"https://img.pokemondb.net/sprites/heartgold-soulsilver/normal/{img_name}.png"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            import base64
            data = base64.b64encode(resp.read()).decode("utf-8")
        return ok({"base64": "data:image/png;base64," + data})
    except Exception as e:
        return ok({"base64": ""})

# Generic image proxy - fetches an arbitrary external image URL server-side and
# returns it as base64, so the frontend can embed it without canvas-tainting it
# during journey image generation (boss images, badge images, etc.)
ALLOWED_IMAGE_HOSTS = ("archives.bulbagarden.net", "img.pokemondb.net", "raw.githubusercontent.com")

def get_image_proxy(params):
    try:
        import urllib.request
        from urllib.parse import urlparse
        url = params.get("url", [""])[0].strip()
        if not url:
            return err("No url provided.")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or parsed.hostname not in ALLOWED_IMAGE_HOSTS:
            return ok({"base64": ""})
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            import base64
            content_type = resp.headers.get("Content-Type", "image/png")
            data = base64.b64encode(resp.read()).decode("utf-8")
        return ok({"base64": f"data:{content_type};base64," + data})
    except Exception as e:
        return ok({"base64": ""})

def log_image_error(body):
    try:
        db().table("errors").insert({
            "timestamp": datetime.now().isoformat(),
            "trainer": body.get("trainerName", "unknown"),
            "image_type": body.get("imageType", ""),
            "game_version": body.get("gameVersion", ""),
            "game_section": body.get("gameSection", ""),
            "image_name": body.get("imageName", "")
        }).execute()
        return ok(True)
    except Exception as e:
        return err(str(e))

def get_web_app_url(params):
    base_url = os.environ.get("VERCEL_URL", "")
    if base_url and not base_url.startswith("http"):
        base_url = "https://" + base_url
    return ok(base_url)

# ============================================================
# PICKS STATE
# ============================================================

def get_journey_image_data(params):
    try:
        trainer = params.get("trainerName", [""])[0].strip().lower()

        trainer_result = db().table("trainers").select("display_name,version,game_mode").eq("trainer", trainer).execute()
        if not trainer_result.data:
            return err("Trainer not found.")
        row = trainer_result.data[0]
        display_name = row.get("display_name") or trainer
        version = row.get("version") or "FireRed"

        sections_result = cached_rows("sections", version)
        sections = [{"shortName": r["short_name"], "fullName": r.get("full_name",""), "levelCap": r.get("level_cap",""), "bossImage": r.get("boss_image","")} for r in sections_result.data]

        journey_data = db().table("journey_results").select("*").eq("trainer", trainer).execute()
        spin_map = {}
        for r in journey_data.data:
            sec = strip(r["section"])
            spin_map.setdefault(sec, {})
            if r["spin_type"] == "Mandate":
                spin_map[sec]["mandate"] = r["pokemon"]
            elif r["spin_type"] == "Exclude":
                spin_map[sec]["exclude"] = r["pokemon"]

        # Evolution family map, so a mandate that later evolved (e.g. Machop -> Machoke)
        # still correctly dedupes against its caught entry instead of appearing twice
        evo_map = evo_family_map(version)

        def get_family(pkmn_name):
            family = {pkmn_name: True}
            to_check = [pkmn_name]
            while to_check:
                cur = to_check.pop()
                for rel in evo_map.get(cur, []):
                    if rel not in family:
                        family[rel] = True
                        to_check.append(rel)
            return family

        catches_data = db().table("trainer_catches").select("*").eq("trainer", trainer).order("id").execute()
        enc_result = db().table("master_encounters").select("section,route,pokemon").in_("version", version_filter(version)).execute()
        route_to_section = {}
        for r in enc_result.data:
            route_id = "route-" + r["route"].replace(" ", "-").replace("'", "")
            route_to_section[route_id] = r["section"]
        route_to_section["route-oaks-lab"] = "Brock"

        catches_by_section = {}
        graveyard_no_section = []
        for r in catches_data.data:
            route_id = strip(r["route_id"])
            catch_sec = route_to_section.get(route_id, "")
            fainted = r.get("status","") == "fainted"
            fainted_in_section = r.get("fainted_in_section","")
            original_name = r.get("original_pokemon","")
            entry = {
                "name": r["pokemon"],
                "route": route_id,
                "fainted": fainted,
                "faintedInSection": fainted_in_section,
                "traded": r.get("trade_status","") == "traded",
                "originalName": original_name,
                "caughtInSection": catch_sec,
                "family": list(get_family(r["pokemon"]).keys()) + (list(get_family(original_name).keys()) if original_name else [])
            }
            # Fainted pokemon appear under the section they fainted in,
            # alive pokemon appear under the section they were caught in
            if fainted:
                display_sec = fainted_in_section if fainted_in_section else catch_sec
            else:
                display_sec = catch_sec
            if display_sec:
                catches_by_section.setdefault(display_sec, [])
                catches_by_section[display_sec].append(entry)
            else:
                graveyard_no_section.append(entry)

        # Every boss attempt (Defeated and Whited Out), ordered oldest-first, not just the first win -
        # the data already exists per-attempt in boss_battle_log, it was just being discarded before
        bbl_data = db().table("boss_battle_log").select("*").eq("trainer", trainer).order("timestamp").execute()
        boss_attempts = {}
        boss_teams = {}
        for r in bbl_data.data:
            sec = strip(r["section"])
            result = r.get("result","")
            slots = [r[f"slot{i}"] for i in range(1,7) if r.get(f"slot{i}")]
            boss_attempts.setdefault(sec, [])
            boss_attempts[sec].append({"slots": slots, "result": result})
            if result == "Defeated" and sec not in boss_teams:
                boss_teams[sec] = slots

        # Build punishments active during each section
        pun_data = db().table("punishment_results").select("*").eq("trainer", trainer).execute()
        section_names = [s["shortName"] for s in sections]
        punishments_by_section = {}
        for p in pun_data.data:
            section_spun_raw = strip(p.get("section_spun", "") or "")
            # strip -fainted- or -extra suffixes to get the base section name
            base_spun = re.split(r'-(fainted|extra)', section_spun_raw)[0]
            expires = strip(p.get("expires_after_section", "") or "")
            pun_name = p.get("punishment", "")
            try:
                spun_idx = section_names.index(base_spun) if base_spun in section_names else -1
                exp_idx = section_names.index(expires) if expires in section_names else len(section_names) - 1
            except ValueError:
                continue
            for i in range(max(spun_idx, 0), exp_idx + 1):
                sec_name = section_names[i]
                punishments_by_section.setdefault(sec_name, [])
                if pun_name not in punishments_by_section[sec_name]:
                    punishments_by_section[sec_name].append(pun_name)

        return ok({
            "displayName": display_name,
            "version": version,
            "sections": sections,
            "spinMap": spin_map,
            "catchesBySection": catches_by_section,
            "bossTeams": boss_teams,
            "bossAttemptsBySection": boss_attempts,
            "graveyardNoSection": graveyard_no_section,
            "punishmentsBySection": punishments_by_section
        })
    except Exception as e:
        return err(str(e))

def get_picks_state(params):
    try:
        trainer = params.get("trainer", [""])[0].strip().lower()
        section_name = params.get("section", [""])[0].strip()

        # Section may be stored with a game prefix — try all known prefixes
        possible_sections = [section_name, f"frlg:{section_name}", f"hgss:{section_name}", f"bdsp:{section_name}"]
        result = db().table("journey_results").select("*").eq("trainer", trainer).in_("section", possible_sections).execute()
        picks = sorted(
            [{"spinType": r["spin_type"], "pokemon": r["pokemon"]} for r in result.data if r["spin_type"] in ["Pick1","Pick2","Pick3"]],
            key=lambda x: x["spinType"]
        )
        mandate = next((r["pokemon"] for r in result.data if r["spin_type"] == "Mandate"), None)
        exclude = next((r["pokemon"] for r in result.data if r["spin_type"] == "Exclude"), None)
        return ok({"success": True, "picks": picks, "mandate": mandate, "exclude": exclude})
    except Exception as e:
        return err(str(e))

# ============================================================
# SERVE PICKS PAGE
# ============================================================

def serve_journey_image_html(params):
    try:
        trainer = params.get("trainer", [""])[0].strip().lower()
        if not trainer:
            return "<html><body style='background:#1a1a1a;color:white;padding:30px;text-align:center;'><h2>No trainer specified</h2></body></html>", "text/html"

        trainer_js = json.dumps(trainer)
        base_url = "https://lotto-locke.com"
        api_base = "https://lotto-locke-api.onrender.com"

        html = f'''<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lotto-Locke Journey</title>
<style>
html,body{{margin:0;padding:0;background:#111;color:#aaa;font-family:'Segoe UI',Tahoma,Geneva,Verdana,sans-serif;}}
.top-bar{{position:sticky;top:0;background:#1a1a1a;border-bottom:1px solid #333;padding:10px 14px;display:flex;align-items:center;gap:10px;z-index:10;flex-wrap:wrap;}}
.back-link{{color:#7ec8e3;text-decoration:none;font-size:13px;font-weight:bold;flex-shrink:0;}}
.back-link:hover{{text-decoration:underline;}}
.top-download-btn{{margin-left:auto;padding:9px 16px;background:#ff4757;color:white;border:none;border-radius:8px;font-size:13px;font-weight:bold;cursor:pointer;flex-shrink:0;}}
.top-download-btn:disabled{{background:#444;cursor:default;}}
#status{{text-align:center;padding:40px 20px;font-size:14px;color:#aaa;}}
#preview-wrap{{width:100%;overflow-x:auto;display:flex;justify-content:center;padding:16px 0;}}
#preview-scale{{transform-origin:top center;}}
.bottom-bar{{text-align:center;padding:20px;}}
.bottom-download-btn{{padding:12px 26px;background:#ff4757;color:white;border:none;border-radius:10px;font-size:14px;font-weight:bold;cursor:pointer;}}
.bottom-download-btn:disabled{{background:#444;cursor:default;}}
</style>
</head><body>
<div class="top-bar">
  <a class="back-link" href="{base_url}?trainer={trainer}">&#8592; Back to your run</a>
  <button class="top-download-btn" id="top-download-btn" disabled onclick="downloadImage()">&#11015; Download Image</button>
</div>
<div id="status">Building your journey image&hellip;</div>
<div id="preview-wrap" style="display:none;"><div id="preview-scale"><div id="journey-image-source"></div></div></div>
<div class="bottom-bar" id="bottom-bar" style="display:none;">
  <button class="bottom-download-btn" id="bottom-download-btn" onclick="downloadImage()">&#11015; Download Image</button>
</div>
<script src="https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js"></script>
<script>
var API_BASE='{api_base}';
var TRAINER={trainer_js};
var finalCanvas=null;
var finalFileName='trainer-lotto-locke.png';

var BADGE_MAP={json.dumps(BADGE_MAP)};

function apiGet(action,params,callback,errCallback){{
  var qs='?action='+encodeURIComponent(action);
  if(params)Object.keys(params).forEach(function(k){{qs+='&'+encodeURIComponent(k)+'='+encodeURIComponent(params[k]);}});
  fetch(API_BASE+qs).then(function(r){{return r.json();}}).then(function(data){{
    if(data&&data.error&&errCallback){{errCallback({{message:data.error}});return;}}
    callback(data);
  }}).catch(function(e){{if(errCallback)errCallback(e);}});
}}

function setStatus(text,isError){{
  var el=document.getElementById('status');
  el.style.color=isError?'#ff4757':'#aaa';
  el.innerHTML=text;
}}

function pkmnChip(name,borderColor,grayscale,base64Map,grayBase64Map,size,showName){{
  size=size||52;showName=showName===undefined?true:showName;
  function pkmnImg(nm,gray){{
    if(gray&&grayBase64Map[nm])return grayBase64Map[nm];
    if(base64Map[nm])return base64Map[nm];
    // No proxied base64 available for this sprite - return empty rather than a raw
    // cross-origin URL, since even one tainting image breaks canvas export for everyone.
    return'';
  }}
  var filter=grayscale?'filter:grayscale(1) opacity(0.55);':'';
  var skullSize=Math.max(8,Math.round(size*0.19));
  var skull=grayscale?'<div style="position:absolute;top:1px;right:2px;font-size:'+skullSize+'px;line-height:1;">&#128128;</div>':'';
  var nameHtml=showName?'<div style="font-size:9px;color:#ccc;margin-top:2px;max-width:'+(size+6)+'px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">'+name+'</div>':'';
  var imgSrc=pkmnImg(name,grayscale);
  var imgTag=imgSrc?'<img src="'+imgSrc+'" style="width:'+size+'px;height:'+size+'px;display:block;margin:0 auto;border-radius:8px;border:2px solid '+borderColor+';background:#2a2a2a;'+filter+'">':'<div style="width:'+size+'px;height:'+size+'px;display:block;margin:0 auto;border-radius:8px;border:2px solid '+borderColor+';background:#2a2a2a;"></div>';
  return'<div style="text-align:center;margin:3px;position:relative;width:'+size+'px;">'
    +skull
    +imgTag
    +nameHtml
    +'</div>';
}}

function buildJourneyImageHtml(data,base64Map,urlBase64Map,grayBase64Map){{
  base64Map=base64Map||{{}};urlBase64Map=urlBase64Map||{{}};grayBase64Map=grayBase64Map||{{}};
  var displayName=data.displayName||'Trainer';
  var version=data.version||'FireRed';
  var sections=data.sections||[];
  var spinMap=data.spinMap||{{}};
  var catchesBySection=data.catchesBySection||{{}};
  var bossTeams=data.bossTeams||{{}};
  var bossAttemptsBySection=data.bossAttemptsBySection||{{}};
  var graveyardNoSection=data.graveyardNoSection||[];
  var punishmentsBySection=data.punishmentsBySection||{{}};

  function pkmnImg(name,grayscale){{
    if(grayscale&&grayBase64Map[name])return grayBase64Map[name];
    if(base64Map[name])return base64Map[name];
    var n=name.toLowerCase().replace(/\\s+/g,'-').replace(/\\./g,'').replace(/'/g,'');
    if(name==='Nidoran\\u2640')n='nidoran-f';
    if(name==='Nidoran\\u2642')n='nidoran-m';
    return'https://img.pokemondb.net/sprites/heartgold-soulsilver/normal/'+n+'.png';
  }}
  function proxiedImg(url){{
    if(!url)return'';
    if(urlBase64Map[url])return urlBase64Map[url];
    if(urlBase64Map[url]==='')return'';
    return url;
  }}
  function chip(name,borderColor,grayscale,size,showName){{return pkmnChip(name,borderColor,grayscale,base64Map,grayBase64Map,size,showName);}}

  var html='<div style="width:900px;background:#1a1a1a;padding:24px;box-sizing:border-box;">';
  html+='<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:20px;padding-bottom:16px;border-bottom:2px solid #333;">';
  html+='<div><div style="font-size:26px;font-weight:bold;color:#ff4757;">Pok\\u00e9mon Lotto-Locke</div>';
  html+='<div style="font-size:15px;color:#aaa;margin-top:4px;">'+displayName+'\\'s journey through '+version+'</div></div>';
  html+='<div style="font-size:11px;color:#555;">lotto-locke.com</div></div>';

  sections.forEach(function(sec){{
    var spins=spinMap[sec.shortName]||{{}};
    var catches=catchesBySection[sec.shortName]||[];
    var bossSlots=bossTeams[sec.shortName]||[];
    var punishments=punishmentsBySection[sec.shortName]||[];
    var hasSomething=spins.mandate||spins.exclude||catches.length>0||bossSlots.length>0;
    if(!hasSomething)return;
    var isDefeated=bossSlots.length>0;
    var borderColor=isDefeated?'#2ed573':'#444';
    html+='<div style="background:#1e1e1e;border:2px solid '+borderColor+';border-radius:12px;margin-bottom:10px;overflow:hidden;">';
    html+='<div style="display:flex;align-items:center;gap:10px;padding:8px 14px;background:#252525;">';
    if(proxiedImg(sec.bossImage))html+='<img src="'+proxiedImg(sec.bossImage)+'" style="width:34px;height:34px;object-fit:contain;background:#2a2a2a;border-radius:50%;padding:2px;flex-shrink:0;">';
    html+='<div style="flex:1;"><div style="font-size:13px;font-weight:bold;color:#fff;">'+sec.shortName+'</div>';
    html+='<div style="font-size:10px;color:#777;">'+sec.fullName+'</div></div>';
    var badgeInfo=BADGE_MAP[sec.shortName];
    if(isDefeated&&badgeInfo){{
      if(badgeInfo.emoji)html+='<span style="font-size:20px;line-height:1;flex-shrink:0;" title="'+badgeInfo.name+'">'+badgeInfo.emoji+'</span>';
      else if(proxiedImg(badgeInfo.url))html+='<img src="'+proxiedImg(badgeInfo.url)+'" style="width:26px;height:26px;object-fit:contain;flex-shrink:0;filter:drop-shadow(0 0 3px rgba(255,215,0,0.5));" title="'+badgeInfo.name+'">';
    }}
    html+='<div style="background:#2a2a2a;padding:2px 8px;border-radius:10px;font-size:11px;color:#ffa500;font-weight:bold;flex-shrink:0;">Lv.'+sec.levelCap+'</div>';
    if(isDefeated)html+='<div style="font-size:11px;color:#2ed573;font-weight:bold;margin-left:8px;flex-shrink:0;">&#10003; Defeated</div>';
    html+='</div>';
    html+='<div style="padding:10px 14px;display:flex;flex-wrap:wrap;gap:14px;">';

    if(spins.exclude){{html+='<div><div style="font-size:9px;color:#ff4757;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:3px;">Excluded</div><div style="display:flex;">'+chip(spins.exclude,'#ff4757',false)+'</div></div>';}}
    if(spins.mandate){{html+='<div><div style="font-size:9px;color:#2ed573;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:3px;">Mandated</div><div style="display:flex;">'+chip(spins.mandate,'#2ed573',false)+'</div></div>';}}

    var allAttempts=bossAttemptsBySection[sec.shortName]||[];
    var lossRosters=[];
    for(var ai2=0;ai2<allAttempts.length;ai2++){{
      if(allAttempts[ai2].result==='Whited Out'){{
        var prevRegistered=null;
        for(var bi=ai2-1;bi>=0;bi--){{if(allAttempts[bi].result==='Registered'||allAttempts[bi].result==='Defeated'){{prevRegistered=allAttempts[bi];break;}}}}
        if(prevRegistered&&prevRegistered.slots&&prevRegistered.slots.length>0)lossRosters.push(prevRegistered.slots);
      }}
    }}
    var allAttemptRosterNames=[];
    allAttempts.forEach(function(a){{(a.slots||[]).forEach(function(n){{if(allAttemptRosterNames.indexOf(n)<0)allAttemptRosterNames.push(n);}});}});
    lossRosters.forEach(function(slots){{slots.forEach(function(n){{if(allAttemptRosterNames.indexOf(n)<0)allAttemptRosterNames.push(n);}});}});
    var faintedNames=catches.filter(function(c){{return c.fainted;}}).map(function(c){{return c.name;}});
    var faintedInBossTeam=allAttemptRosterNames.filter(function(n){{return faintedNames.indexOf(n)>=0;}});

    function matchesMandate(c){{
      if(!spins.mandate)return false;
      if(c.family&&c.family.indexOf(spins.mandate)>=0)return true;
      return c.name===spins.mandate;
    }}
    var alive=catches.filter(function(c){{return!c.fainted&&!matchesMandate(c)&&faintedInBossTeam.indexOf(c.name)<0&&c.caughtInSection===sec.shortName;}});
    if(alive.length>0){{
      html+='<div><div style="font-size:9px;color:#aaa;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:3px;">Caught</div><div style="display:flex;flex-wrap:wrap;">';
      alive.forEach(function(c){{html+=chip(c.name,'#555',false);}});
      html+='</div></div>';
    }}

    if(punishments.length>0){{
      var punTwoCol=punishments.length>3;
      html+='<div style="display:flex;flex-direction:column;justify-content:center;align-items:center;"><div style="font-size:9px;color:#9b59b6;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:4px;">Punishments</div>';
      html+='<div style="display:flex;flex-direction:column;flex-wrap:wrap;gap:4px;'+(punTwoCol?'max-height:54px;':'')+'align-items:center;">';
      punishments.forEach(function(p){{html+='<div style="background:#1a0030;border:1px solid #4b0082;border-radius:6px;padding:3px 7px;font-size:10px;color:#cc88ff;white-space:nowrap;">'+p+'</div>';}});
      html+='</div></div>';
    }}

    if(bossSlots.length>0){{
      html+='<div><div style="font-size:9px;color:#ffa500;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:3px;">Boss Team</div><div style="display:flex;flex-wrap:wrap;">';
      bossSlots.forEach(function(n){{var isFainted=faintedNames.indexOf(n)>=0;html+=chip(n,'#ffa500',isFainted);}});
      html+='</div></div>';
    }}

    lossRosters.forEach(function(slots,ai){{
      var label=lossRosters.length>1?'Previous Attempt '+(ai+1):'Previous Attempt';
      html+='<div><div style="font-size:9px;color:#666;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:3px;">'+label+'</div><div style="display:flex;flex-wrap:wrap;opacity:0.75;">';
      slots.forEach(function(n){{var isFainted=faintedNames.indexOf(n)>=0;html+=chip(n,'#ff4757',isFainted,36,false);}});
      html+='</div></div>';
    }});

    var faintedHereNotBoss=catches.filter(function(c){{return c.fainted&&faintedInBossTeam.indexOf(c.name)<0;}});
    if(faintedHereNotBoss.length>0){{
      html+='<div><div style="font-size:9px;color:#777;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:3px;">&#128128; Fainted</div><div style="display:flex;flex-wrap:wrap;">';
      faintedHereNotBoss.forEach(function(c){{html+=chip(c.name,'#555',true);}});
      html+='</div></div>';
    }}

    html+='</div></div>';
  }});

  if(graveyardNoSection.length>0){{
    html+='<div style="background:#1e1e1e;border:2px solid #333;border-radius:12px;margin-bottom:10px;padding:10px 14px;"><div style="font-size:9px;color:#555;font-weight:bold;text-transform:uppercase;letter-spacing:1px;margin-bottom:6px;">Fainted (section unrecorded)</div><div style="display:flex;flex-wrap:wrap;">';
    graveyardNoSection.forEach(function(c){{html+=chip(c.name,'#333',true);}});
    html+='</div></div>';
  }}
  html+='<div style="text-align:center;margin-top:12px;font-size:10px;color:#333;">Generated at lotto-locke.com</div></div>';
  return html;
}}

function buildGrayscaleVersionsThenRender(base64Map,faintedNeeded,callback,grayBase64Map){{
  var names=Object.keys(faintedNeeded).filter(function(n){{return base64Map[n];}});
  if(names.length===0){{callback();return;}}
  var remaining=names.length;
  names.forEach(function(name){{
    var img=new Image();
    img.onload=function(){{
      try{{
        var c=document.createElement('canvas');
        c.width=img.naturalWidth||52;c.height=img.naturalHeight||52;
        var cctx=c.getContext('2d');
        cctx.drawImage(img,0,0,c.width,c.height);
        var imgData=cctx.getImageData(0,0,c.width,c.height);
        var px=imgData.data;
        for(var i=0;i<px.length;i+=4){{
          var gray=px[i]*0.3+px[i+1]*0.59+px[i+2]*0.11;
          px[i]=gray;px[i+1]=gray;px[i+2]=gray;px[i+3]=px[i+3]*0.55;
        }}
        cctx.putImageData(imgData,0,0);
        grayBase64Map[name]=c.toDataURL('image/png');
      }}catch(e){{grayBase64Map[name]='';}}
      remaining--;if(remaining===0)callback();
    }};
    img.onerror=function(){{grayBase64Map[name]='';remaining--;if(remaining===0)callback();}};
    img.src=base64Map[name];
  }});
}}

function fitPreviewToScreen(){{
  var sourceDiv=document.getElementById('journey-image-source');
  var scaleWrap=document.getElementById('preview-scale');
  var naturalWidth=900;
  var available=Math.min(window.innerWidth-20,900);
  var scale=Math.min(1,available/naturalWidth);
  scaleWrap.style.transform='scale('+scale+')';
  scaleWrap.style.width=naturalWidth+'px';
  scaleWrap.style.marginBottom=(sourceDiv.offsetHeight*(scale-1))+'px';
}}

function downloadImage(){{
  if(!finalCanvas)return;
  try{{
    finalCanvas.toBlob(function(blob){{
      if(!blob){{
        setStatus('Could not export the image. Please refresh and try again.',true);
        return;
      }}
      var blobUrl=URL.createObjectURL(blob);
      var a=document.createElement('a');
      a.href=blobUrl;
      a.download=finalFileName;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function(){{URL.revokeObjectURL(blobUrl);}},10000);
    }},'image/png');
  }}catch(e){{
    console.error('Canvas export failed:',e);
    setStatus('Could not export the image (a sprite failed to load securely). Please refresh and try again.',true);
  }}
}}

function startGeneration(){{
  apiGet('getJourneyImageData',{{trainerName:TRAINER}},function(data){{
    finalFileName=(data.displayName||'trainer').replace(/[^a-zA-Z0-9]/g,'-')+'-lotto-locke.png';
    var sourceDiv=document.getElementById('journey-image-source');
    sourceDiv.innerHTML=buildJourneyImageHtml(data,{{}},{{}},{{}});
    var allNames=[],allImageUrls=[],faintedNeeded={{}};
    var sections=data.sections||[],spinMap=data.spinMap||{{}},catchesBySection=data.catchesBySection||{{}};
    var bossTeams=data.bossTeams||{{}},graveyardNoSection=data.graveyardNoSection||[];
    sections.forEach(function(sec){{
      var spins=spinMap[sec.shortName]||{{}};
      if(spins.mandate)allNames.push(spins.mandate);
      if(spins.exclude)allNames.push(spins.exclude);
      var catchesHere=catchesBySection[sec.shortName]||[];
      var faintedNamesHere=catchesHere.filter(function(c){{return c.fainted;}}).map(function(c){{return c.name;}});
      catchesHere.forEach(function(c){{allNames.push(c.name);if(c.fainted)faintedNeeded[c.name]=true;}});
      (bossTeams[sec.shortName]||[]).forEach(function(n){{allNames.push(n);if(faintedNamesHere.indexOf(n)>=0)faintedNeeded[n]=true;}});
      if(sec.bossImage)allImageUrls.push(sec.bossImage);
      var badgeInfo=BADGE_MAP[sec.shortName];
      if(badgeInfo&&badgeInfo.url)allImageUrls.push(badgeInfo.url);
    }});
    graveyardNoSection.forEach(function(c){{allNames.push(c.name);faintedNeeded[c.name]=true;}});
    var uniqueNames=allNames.filter(function(v,i,a){{return a.indexOf(v)===i;}});
    var uniqueUrls=allImageUrls.filter(function(v,i,a){{return a.indexOf(v)===i;}});
    var base64Map={{}},urlBase64Map={{}},grayBase64Map={{}},loaded=0;
    var total=uniqueNames.length+uniqueUrls.length;
    function finish(){{
      buildGrayscaleVersionsThenRender(base64Map,faintedNeeded,function(){{renderFinal(data,sourceDiv,base64Map,urlBase64Map,grayBase64Map);}},grayBase64Map);
    }}
    if(total===0){{finish();return;}}
    setStatus('Loading images (0/'+total+')...');
    function onOneLoaded(){{
      loaded++;
      setStatus('Loading images ('+loaded+'/'+total+')...');
      if(loaded===total)finish();
    }}
    uniqueNames.forEach(function(name){{apiGet('getSpriteBase64',{{name:name}},function(res){{base64Map[name]=res.base64||'';onOneLoaded();}},function(){{base64Map[name]='';onOneLoaded();}});}});
    uniqueUrls.forEach(function(url){{apiGet('getImageProxy',{{url:url}},function(res){{urlBase64Map[url]=res.base64||'';onOneLoaded();}},function(){{urlBase64Map[url]='';onOneLoaded();}});}});
  }},function(){{setStatus('Failed to load journey data. Please go back and try again.',true);}});
}}

function renderFinal(data,sourceDiv,base64Map,urlBase64Map,grayBase64Map){{
  setStatus('Rendering image, almost done&hellip;');
  sourceDiv.innerHTML=buildJourneyImageHtml(data,base64Map,urlBase64Map,grayBase64Map);
  // The preview container must have real layout AND be genuinely paintable BEFORE html2canvas
  // captures it. display:none gives it no layout (0x0 canvas). visibility:hidden gives it
  // layout but suppresses paint, which html2canvas faithfully reproduces as a blank capture.
  // Moving it off-screen (still display:flex, still visibility:visible) avoids both problems:
  // it has real size AND is genuinely rendered, just not within the visible viewport.
  var previewWrap=document.getElementById('preview-wrap');
  previewWrap.style.display='flex';
  previewWrap.style.position='fixed';
  previewWrap.style.top='0';
  previewWrap.style.left='-99999px';
  setTimeout(function(){{
    html2canvas(sourceDiv,{{backgroundColor:'#1a1a1a',scale:2,useCORS:false,allowTaint:false,logging:true}}).then(function(canvas){{
      finalCanvas=canvas;
      previewWrap.style.position='';
      previewWrap.style.top='';
      previewWrap.style.left='';
      document.getElementById('status').style.display='none';
      document.getElementById('bottom-bar').style.display='block';
      document.getElementById('top-download-btn').disabled=false;
      fitPreviewToScreen();
    }}).catch(function(e){{
      console.error('html2canvas error:',e);
      setStatus('Image generation failed: '+(e&&e.message?e.message:'unknown error'),true);
    }});
  }},500);
}}

window.addEventListener('resize',function(){{if(finalCanvas)fitPreviewToScreen();}});
startGeneration();
</script>
</body></html>'''
        return html, "text/html"
    except Exception as e:
        return f"<html><body style='background:#1a1a1a;color:white;padding:30px;text-align:center;'><h2>Error</h2><p>{str(e)}</p></body></html>", "text/html"

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://lotto-locke.com").rstrip("/")

def friend_view_redirect(params):
    """Old /friend?code=<trainer>-<shareCode> share links now open the
    friend view inside the main app."""
    code = params.get("code", [""])[0]
    parts = code.rsplit("-", 1)
    if len(parts) == 2:
        trainer_name, share_code = parts[0].lower(), parts[1]
        result = db().table("trainers").select("share_code").eq("trainer", trainer_name).execute()
        if result.data and result.data[0].get("share_code") == share_code:
            return f"{FRONTEND_URL}/?friend={quote(trainer_name)}"
    return f"{FRONTEND_URL}/?friend=invalid"

def picks_redirect(params):
    """Old /picks?trainer=..&section=.. links now open the picks screen in the main app."""
    trainer = params.get("trainer", [""])[0]
    section = params.get("section", [""])[0]
    return f"{FRONTEND_URL}/?picks={quote(trainer)}&section={quote(section)}"

# ============================================================
# MAIN REQUEST HANDLER
# ============================================================
# WRITE AUTHORISATION
# ============================================================
# Which body field names the trainer whose data a POST action changes.
_OWNER_FIELD = {
    "acceptFriendRequest": "recipientName",
    "declineFriendRequest": "recipientName",
    "sendFriendRequest": "requesterName",
    "sendPickNotification": "senderName",
}
_OPEN_ACTIONS = {"createTrainer", "loadTrainer", "logImageError"}

def _is_friend_pick(action, body):
    """A friend (logged in or using a shared picks link) may choose the Mandate /
    Exclude for a section where the trainer has generated picks."""
    if action not in ("saveJourneyResult", "deleteJourneyResult"):
        return False
    if body.get("spinType") not in ("Mandate", "Exclude"):
        return False
    trainer = str(body.get("trainerName", "")).strip().lower()
    section = str(body.get("sectionName", "")).strip()
    rows = db().table("journey_results").select("pokemon").eq("trainer", trainer) \
        .eq("section", pfx(get_trainer_version(trainer), section)) \
        .in_("spin_type", ["Pick1", "Pick2", "Pick3"]).execute().data
    if not rows:
        return False
    if action == "saveJourneyResult" and body.get("pokemon") not in {r["pokemon"] for r in rows}:
        return False
    body.pop("version", None)  # always use the trainer's own game version
    return True

def authorise_write(action, body):
    """Returns an error message, or None if the write is allowed."""
    if action in _OPEN_ACTIONS:
        return None
    owner = str(body.get(_OWNER_FIELD.get(action, "trainerName"), "")).strip().lower()
    actor = str(body.get("actor", "")).strip().lower()
    if actor and valid_token(actor, body.get("token")) and actor == owner:
        return None
    if _is_friend_pick(action, body):
        return None
    return "Not allowed - please log in again."

# ============================================================

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type"
}

GET_ACTIONS = {
    "getSectionData": get_section_data,
    "getEncounterData": get_encounter_data,
    "getEvolutionData": get_evolution_data,
    "getFullEvolutionMap": get_full_evolution_map,
    "getTradeData": get_trade_data,
    "getJourneyWheelData": get_journey_wheel_data,
    "getElite4WheelData": get_elite4_wheel_data,
    "getBonusWheelData": get_bonus_wheel_data,
    "getAllBonusWheelData": get_all_bonus_wheel_data,
    "get2PlayerPicks": get_2player_picks,
    "getPunishmentData": get_punishment_data,
    "getBossData": get_boss_data,
    "getBossBattleLog": get_boss_battle_log,
    "getDefeatedSections": get_defeated_sections,
    "getWebAppUrl": get_web_app_url,
    "searchTrainer": search_trainer,
    "getFriendViewData": get_friend_view_data,
    "getFriendShareUrl": get_friend_share_url,
    "getPicksState": get_picks_state,
    "getJourneyImageData": get_journey_image_data,
    "getSpriteBase64": get_sprite_base64,
    "getImageProxy": get_image_proxy,
}

POST_ACTIONS = {
    "createTrainer": create_trainer,
    "loadTrainer": load_trainer,
    "saveGameMode": save_game_mode,
    "saveJourneyResult": save_journey_result,
    "deleteJourneyResult": delete_journey_result,
    "delete2PlayerPicks": delete_2player_picks,
    "recordCatch": record_catch,
    "saveFaintedPokemon": save_fainted_pokemon,
    "savePokemonEvolution": save_pokemon_evolution,
    "savePokemonTrade": save_pokemon_trade,
    "undoPokemonTrade": undo_pokemon_trade,
    "savePunishmentResult": save_punishment_result,
    "deletePunishmentResult": delete_punishment_result,
    "saveBossBattleLog": save_boss_battle_log,
    "logImageError": log_image_error,
    "sendFriendRequest": send_friend_request,
    "acceptFriendRequest": accept_friend_request,
    "declineFriendRequest": decline_friend_request,
    "removeFriend": remove_friend,
    "markAcceptancesNotified": mark_acceptances_notified,
    "sendPickNotification": send_pick_notification,
    "markPickNotificationsViewed": mark_pick_notifications_viewed,
}

class handler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        pass

    def send_json(self, body, status=200):
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(encoded)

    def send_html(self, body, status=200):
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(encoded)

    def redirect(self, url):
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.send_response(200)
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        for k, v in CORS_HEADERS.items():
            self.send_header(k, v)
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        action = params.get("action", [""])[0]

        if parsed.path == "/friend":
            self.redirect(friend_view_redirect(params))
            return
        if parsed.path == "/picks":
            self.redirect(picks_redirect(params))
            return
        if parsed.path == "/journey-image":
            html, _ = serve_journey_image_html(params)
            self.send_html(html)
            return

        if action in GET_ACTIONS:
            result = GET_ACTIONS[action](params)
            self.send_json(result)
        else:
            self.send_json(err(f"Unknown action: {action}"), 400)

    def do_POST(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        action = params.get("action", [""])[0]

        content_length = int(self.headers.get("Content-Length", 0))
        body = {}
        if content_length > 0:
            try:
                body = json.loads(self.rfile.read(content_length))
            except Exception:
                body = {}

        if action in POST_ACTIONS:
            try:
                problem = authorise_write(action, body)
            except Exception as e:
                problem = str(e)
            if problem:
                self.send_json(err(problem), 403)
                return
            result = POST_ACTIONS[action](body)
            self.send_json(result)
        else:
            self.send_json(err(f"Unknown action: {action}"), 400)