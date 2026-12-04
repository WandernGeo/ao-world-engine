"""
AO World Engine - NPC Chat API
Secure Vertex AI proxy for RE:ECHO NPC conversations + Signal Noir image generation.

NOW WITH ARWEAVE INTEGRATION - NPCs fetched dynamically, not hardcoded!

Deploy to Cloud Run:
  gcloud run deploy ao-npc-chat --source . --region us-central1 --allow-unauthenticated

Local dev:
  python3 npc_chat.py
"""
import os
import sys
import base64
import json
import hashlib
import logging
from flask import Flask, request, jsonify
from flask_cors import CORS

_API_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_API_DIR)
for _path in (_ROOT_DIR, _API_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from netutil import (
    BadInput,
    bounded_text,
    clamp_int,
    parse_bounded_int,
    request_with_retries,
    require_json_object,
    sanitize_storage_id,
    validate_arweave_tx_id,
    validate_tag_value,
)
from request_parse import query_int, register_input_errors

log = logging.getLogger("ao.world.chat")

# Import event engine for deterministic memories
try:
    from event_engine import get_npc_memory_context, get_events_before_tick, get_relationship_at_tick
    HAS_EVENT_ENGINE = True
except ImportError:
    HAS_EVENT_ENGINE = False
    log.warning("Event engine not available - memories disabled")

app = Flask(__name__)
CORS(app)
register_input_errors(app)

# =============================================================================
# SERVER-SIDE TICK TRACKING — deterministic across all Cloud Run instances
#
# Uses a fixed epoch (Feb 7, 2026 00:00:00 UTC) so that every instance
# computes the SAME tick at the SAME wall-clock moment.
# =============================================================================
import time as _time

# Fixed epoch: Feb 7, 2026 00:00:00 UTC — the simulation deployment date
_SIMULATION_EPOCH = 1770422400

# Manual offset (only used when someone clicks "+10 Ticks" in the UI)
_manual_tick_offset = 0

def get_server_tick() -> int:
    """Deterministic tick: seconds since fixed epoch.  Same on every instance."""
    return int(_time.time() - _SIMULATION_EPOCH) + _manual_tick_offset

def advance_server_tick(ticks: int) -> int:
    """Manually advance by N ticks (persists for this instance's lifetime)."""
    global _manual_tick_offset
    _manual_tick_offset += ticks
    return get_server_tick()

# =============================================================================
# LOAD 800 NPC POPULATION from first_800_npcs.json
# =============================================================================
_data_dir_local = os.path.join(os.path.dirname(__file__), '..', 'data')
_data_dir_docker = '/app/data'
DATA_DIR = _data_dir_docker if os.path.exists(_data_dir_docker) else _data_dir_local

POPULATION_NPCS = []  # 800 generated NPCs
try:
    _pop_file = os.path.join(DATA_DIR, 'npc_chunks', 'first_800_npcs.json')
    if os.path.exists(_pop_file):
        with open(_pop_file, 'r') as f:
            _pop_data = json.load(f)
            POPULATION_NPCS = _pop_data.get('npcs', _pop_data) if isinstance(_pop_data, dict) else _pop_data
        print(f'\u2705 Loaded {len(POPULATION_NPCS)} population NPCs from first_800_npcs.json')
    else:
        # Try chunk files
        _chunks_dir = os.path.join(DATA_DIR, 'npc_chunks')
        if os.path.exists(_chunks_dir):
            import glob
            for chunk_file in sorted(glob.glob(os.path.join(_chunks_dir, 'npc_chunk_*.json'))):
                with open(chunk_file, 'r') as f:
                    chunk_data = json.load(f)
                    POPULATION_NPCS.extend(chunk_data.get('npcs', []))
                if len(POPULATION_NPCS) >= 800:
                    POPULATION_NPCS = POPULATION_NPCS[:800]
                    break
            print(f'\u2705 Loaded {len(POPULATION_NPCS)} population NPCs from chunk files')
        else:
            print('\u26a0\ufe0f No population NPC data found — using founding NPCs only')
except Exception as e:
    print(f'\u26a0\ufe0f Failed to load population NPCs: {e}')


# Vertex AI setup
HAS_VERTEX = False
model = None

try:
    import vertexai
    from vertexai.generative_models import GenerativeModel
    
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    location = os.environ.get("GCP_LOCATION", "us-central1")
    if not project:
        raise RuntimeError("GCP_PROJECT is not set")
    log.info("Vertex AI init (location=%s)", location)

    vertexai.init(project=project, location=location)
    model = GenerativeModel("gemini-2.0-flash")
    HAS_VERTEX = True
except Exception as e:
    log.warning("Vertex AI not available (%s). Running in mock mode.", e)

# Imagen 3 for image generation
HAS_IMAGEN = False
imagen_model = None

try:
    from vertexai.preview.vision_models import ImageGenerationModel
    imagen_model = ImageGenerationModel.from_pretrained("imagen-3.0-generate-002")
    HAS_IMAGEN = True
    print("✅ Imagen 3 loaded for scene generation")
except Exception as e:
    print(f"⚠️ Imagen 3 not available: {e}")


# ============================================================
# ARWEAVE INTEGRATION
# ============================================================
# 
# PIPELINE:
#   1. NPC profiles stored on Arweave (via Turbo/ar.io bundler for <100KB free tier)
#   2. This API fetches from arweave.net gateway
#   3. Deterministic naming generates children, marriages, etc on-demand
#
# UPLOAD PIPELINE (wandern-arweave-uploader):
#   - Uses Turbo bundler (ar.io / up.arweave.net) for uploads
#   - <100KB uploads are FREE on mainnet (permanent)
#   - Tags make data searchable via GraphQL
#
# ============================================================

ARWEAVE_GATEWAY = "https://arweave.net"
NPC_SCHEMA_TX = "XmlqPa1RNFvipxnvyZTgbpx8EjOZNzNNI2tMGjQ3eb4"  # NPC semantic profile schema

# Cache for Arweave data
_arweave_cache = {}

# ============================================================
# ARWEAVE NPC MANIFEST (v2 — Feb 7, 2026)
# Maps NPC keys to their Arweave transaction IDs.
# These contain the authoritative NPC profiles with visual_description.
# ============================================================
ARWEAVE_NPC_MANIFEST = {
    "charlie":     "4kb-Bvt09W6P0tCniah5TKqsH2zWDh3t1FPV3bT7gBA",
    "kai_vance":   "hiIkaRGy-vM1Cci0IWI00VD0PQNWM16eC0wCoQG86mM",
    "orion_thane": "3xAl_fc0aW0FUoWBFAB_Oy3INgM3GbS0-BIEHfQ0EqE",
    "felix":       "9RbavjqW5jj9-sWQ0BykASifxUh9DndwzvN__SwGFVs",
    "nova_chen":   "eJ2KY1IqaZysc2JGoUepIfU_LPtm1_aPpV1DYJGxSmg",
    "selene_voss": "jvqTcsbbZFt3CECQ37X0dBcBOzIr__gZSALSwa_g0gg",
    "sister_mira": "sBAziTAsAPY1I5Vrrg0LYKaijKxPA00FbMcznqw5h-0",
    "mama_indira": "Th4jyQm1cTQ2dgMrOTPbdLmSsYTzYr2UC1UbU_ObDHk",
    "aiche":       "HCpXNWCkExgx_SuBGqkKDGCupwGb9pdkSJ7ntrHr-4A",
    "pixel":       "B8wwR97xFlFdMqp01dWC8-b6ROZ2xxjFbi9jJXElTtw",
    "cipher":      "w9hkoBiYURWnHPCyZaHjsHAV_LrDz3QAw1eo2dT_q2g",
    "zero_chen":   "Nh1OzZXGh_lx6WLTAapK1Z2JgquGwHK707BGlhE-oGk",
}

# ============================================================
# ARWEAVE CODEC MANIFEST (Feb 7, 2026)
# Maps codec chunks to Arweave tx IDs for future retrieval.
# For now we read from local files; manifest enables Arweave-first later.
# ============================================================
import logging

_codec_data_cache = {}
CODEC_DIR = os.path.join(os.path.dirname(__file__), '..', 'data', 'codec_chunks')

ARWEAVE_CODEC_MANIFEST = {}
_codec_manifest_path = os.path.join(os.path.dirname(__file__), 'arweave_codec_manifest.json')
if not os.path.exists(_codec_manifest_path):
    _codec_manifest_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'arweave_codec_manifest.json')
if os.path.exists(_codec_manifest_path):
    try:
        with open(_codec_manifest_path) as f:
            _manifest_data = json.load(f)
        for item in _manifest_data.get("results", []):
            if item.get("success") and item.get("tx_id"):
                ARWEAVE_CODEC_MANIFEST[item["filename"]] = item["tx_id"]
        logging.info(f"[CODEC] Loaded {len(ARWEAVE_CODEC_MANIFEST)} codec Arweave tx_ids")
    except Exception as e:
        logging.warning(f"[CODEC] Failed to load codec manifest: {e}")


def load_codec_chunk(filename: str) -> dict | None:
    """Load a codec chunk — tries Arweave first, falls back to local file."""
    if filename in _codec_data_cache:
        return _codec_data_cache[filename]
    
    # Try Arweave if tx_id exists
    tx_id = ARWEAVE_CODEC_MANIFEST.get(filename)
    if tx_id:
        arweave_data = fetch_from_arweave(tx_id)
        if arweave_data:
            _codec_data_cache[filename] = arweave_data
            logging.info(f"[CODEC] Loaded {filename} from Arweave ({tx_id[:12]}...)")
            return arweave_data
    
    # Fall back to local file
    local_path = os.path.join(CODEC_DIR, filename)
    if os.path.exists(local_path):
        try:
            with open(local_path) as f:
                data = json.load(f)
            _codec_data_cache[filename] = data
            logging.info(f"[CODEC] Loaded {filename} from local file")
            return data
        except Exception as e:
            logging.error(f"[CODEC] Failed to load {filename}: {e}")
    
    return None


def build_world_context() -> str:
    """Build WORLD FACTS dynamically from codec lore data — NOT hardcoded."""
    lore = load_codec_chunk("world_codec_05_lore.json")
    if not lore:
        return ""
    
    lines = ["\n\nWORLD FACTS (from city records — NEVER accept contradictions):"]
    
    # History: extract eras and key dates
    history = lore.get("history", {})
    the_fall = history.get("the_fall", {})
    eras = history.get("eras", {})
    
    # Pre-Fall era
    pre_fall = eras.get("pre_fall", {})
    if pre_fall:
        lines.append(f"- Pre-Fall era ({pre_fall.get('years', '?')}): {pre_fall.get('desc', '')}")
        for evt in pre_fall.get("events", []):
            lines.append(f"  - {evt.get('year', '?')}: {evt.get('event', '')}")
    
    # Dark Years
    dark_years = eras.get("dark_years", {})
    if dark_years:
        lines.append(f"- Dark Years ({dark_years.get('years', '?')}): {dark_years.get('desc', '')}")
        for evt in dark_years.get("events", []):
            lines.append(f"  - {evt.get('year', '?')}: {evt.get('event', '')}")
    
    # The Fall details
    if the_fall:
        lines.append(f"- The Fall: Official story = {the_fall.get('official_story', '?')}")
    
    # Layer lore
    layer_lore = lore.get("layer_lore", {})
    layers = layer_lore.get("layers", {})
    if layers:
        lines.append("- Reality Layers:")
        for layer_key in sorted(layers.keys()):
            layer = layers[layer_key]
            lines.append(f"  - {layer.get('name', '?')}: {layer.get('desc', '')} (access: {layer.get('accessibility', '?')})")
    
    return "\n".join(lines)


def build_faction_roster(npc_profiles: dict) -> str:
    """Build FACTION ROSTER dynamically from codec + NPC profile data — NOT hardcoded."""
    lore = load_codec_chunk("world_codec_05_lore.json")
    
    lines = ["\nFACTION ROSTER (from city intelligence — you know these affiliations):"]
    
    if lore:
        factions = lore.get("factions_detailed", {})
        for faction_key, faction_data in factions.items():
            name = faction_data.get("full_name", faction_key.title())
            goal = faction_data.get("goal", "")
            leader = faction_data.get("leader", "unknown")
            members = faction_data.get("key_members", [])
            
            # Resolve NPC IDs to display names
            leader_name = npc_profiles.get(leader, {}).get("name", leader.replace("_", " ").title()) if leader and not leader.startswith("Board") and not leader.startswith("No ") and not leader.startswith("Prophet") else leader
            member_names = [npc_profiles.get(m, {}).get("name", m.replace("_", " ").title()) for m in members]
            
            line = f"- {name.upper()}: Goal: {goal}."
            if leader_name:
                line += f" Leader: {leader_name}."
            if member_names:
                line += f" Key members: {', '.join(member_names)}."
            
            # Add role annotations from NPC profiles
            for member_id in [leader] + members:
                if member_id in npc_profiles:
                    p = npc_profiles[member_id]
                    archetype = p.get("archetype", "")
                    if archetype:
                        line += f" ({p.get('name', member_id)}: {archetype})"
            
            lines.append(line)
    else:
        # Fallback: build from NPC faction fields
        faction_groups = {}
        for npc_id, profile in npc_profiles.items():
            faction = profile.get("faction", "Unknown")
            if faction not in faction_groups:
                faction_groups[faction] = []
            name = profile.get("name", npc_id)
            archetype = profile.get("archetype", "")
            faction_groups[faction].append(f"{name} ({archetype})" if archetype else name)
        
        for faction, members in sorted(faction_groups.items()):
            lines.append(f"- {faction.upper()}: {', '.join(members)}")
    
    return "\n".join(lines)


# ============================================================
# CONVERSATION MEMORY SYSTEM
# ============================================================
# 
# Persistent memory storage using npc_memory.py
# - Saves to JSON files in data/memories/
# - Survives server restarts  
# - Ready for Arweave archival
# ============================================================

try:
    from npc_memory import (
        get_memory,
        remember_user,
        get_user_info,
        get_conversation_history,
        add_to_conversation
    )
    HAS_PERSISTENT_MEMORY = True
    print("✅ Persistent memory system loaded")
except ImportError:
    HAS_PERSISTENT_MEMORY = False
    print("⚠️ Persistent memory not available - using in-memory fallback")
    
    # Fallback in-memory storage
    _conversation_memory = {}
    _user_info = {}
    
    def get_conversation_history(user_id: str, npc_id: str, max_messages: int = 20) -> list:
        key = f"{user_id}:{npc_id}"
        history = _conversation_memory.get(key, [])
        return history[-max_messages:]
    
    def add_to_conversation(user_id: str, npc_id: str, role: str, content: str, tick: int):
        key = f"{user_id}:{npc_id}"
        if key not in _conversation_memory:
            _conversation_memory[key] = []
        _conversation_memory[key].append({"role": role, "content": content, "tick": tick})
        if len(_conversation_memory[key]) > 50:
            _conversation_memory[key] = _conversation_memory[key][-50:]
    
    def remember_user(user_id: str, name: str, tick: int):
        if user_id not in _user_info:
            _user_info[user_id] = {"name": name, "first_seen_tick": tick}
        else:
            _user_info[user_id]["name"] = name
    
    def get_user_info(user_id: str) -> dict:
        return _user_info.get(user_id, {"name": None, "first_seen_tick": None})


# ============================================================
# SCHEDULE-BASED NPC LOCATIONS
# ============================================================
#
# NPCs follow their schedules from world_codec_14_behaviors.json
# Given any tick, we can determine:
# - What time period (T01-T10)
# - What activity they're doing
# - Where they are
# ============================================================

# Time period mapping: 24 ticks = 1 game hour, 240 ticks = 1 day
TIME_PERIODS = {
    "T01": {"name": "deep_night", "tick_range": (0, 24)},      # 00:00-01:00
    "T02": {"name": "early_morning", "tick_range": (24, 72)},  # 01:00-03:00
    "T03": {"name": "morning", "tick_range": (72, 120)},       # 03:00-05:00
    "T04": {"name": "noon", "tick_range": (120, 168)},         # 05:00-07:00 (shifted for dystopia)
    "T05": {"name": "afternoon", "tick_range": (168, 192)},    # 07:00-08:00
    "T06": {"name": "dusk", "tick_range": (192, 204)},         # 08:00-08:30
    "T07": {"name": "evening", "tick_range": (204, 216)},      # 08:30-09:00
    "T08": {"name": "night", "tick_range": (216, 228)},        # 09:00-09:30
    "T09": {"name": "late_night", "tick_range": (228, 236)},   # 09:30-09:50
    "T10": {"name": "dead_hour", "tick_range": (236, 240)},    # 09:50-10:00
}

# Default schedules for different archetypes
NPC_SCHEDULES = {
    "resistance_fighter": {
        "T01": {"activity": "patrol_or_sleep", "location": "resistance_hideout"},
        "T02": {"activity": "training", "location": "resistance_hideout"},
        "T03": {"activity": "intelligence_gathering", "location": "neon_market"},
        "T04": {"activity": "meeting", "location": "resistance_hideout"},
        "T05": {"activity": "mission", "location": "varies"},
        "T06": {"activity": "mission", "location": "varies"},
        "T07": {"activity": "safehouse_return", "location": "resistance_hideout"},
        "T08": {"activity": "debriefing", "location": "resistance_hideout"},
        "T09": {"activity": "personal_time", "location": "neon_bar"},
        "T10": {"activity": "sleep_or_watch", "location": "resistance_hideout"},
    },
    "street_oracle": {
        "T01": {"activity": "sleeping", "location": "neon_market"},
        "T02": {"activity": "meditation", "location": "rooftop"},
        "T03": {"activity": "visions", "location": "layer_tear"},
        "T04": {"activity": "readings", "location": "neon_market"},
        "T05": {"activity": "readings", "location": "neon_market"},
        "T06": {"activity": "wandering", "location": "rain_soaked_alley"},
        "T07": {"activity": "trading", "location": "neon_market"},
        "T08": {"activity": "socializing", "location": "neon_bar"},
        "T09": {"activity": "commune_with_watchers", "location": "rooftop"},
        "T10": {"activity": "sleeping", "location": "neon_market"},
    },
    "info_broker": {
        "T01": {"activity": "closing_bar", "location": "neon_bar"},
        "T02": {"activity": "sleeping", "location": "neon_bar"},
        "T03": {"activity": "sleeping", "location": "neon_bar"},
        "T04": {"activity": "inventory", "location": "neon_bar"},
        "T05": {"activity": "opening_bar", "location": "neon_bar"},
        "T06": {"activity": "serving", "location": "neon_bar"},
        "T07": {"activity": "serving", "location": "neon_bar"},
        "T08": {"activity": "peak_hours", "location": "neon_bar"},
        "T09": {"activity": "peak_hours", "location": "neon_bar"},
        "T10": {"activity": "late_night_deals", "location": "neon_bar"},
    },
    "default": {
        "T01": {"activity": "sleeping", "location": "home"},
        "T02": {"activity": "sleeping", "location": "home"},
        "T03": {"activity": "waking", "location": "home"},
        "T04": {"activity": "working", "location": "workplace"},
        "T05": {"activity": "working", "location": "workplace"},
        "T06": {"activity": "commuting", "location": "transit"},
        "T07": {"activity": "leisure", "location": "neon_bar"},
        "T08": {"activity": "socializing", "location": "neon_bar"},
        "T09": {"activity": "returning_home", "location": "transit"},
        "T10": {"activity": "sleeping", "location": "home"},
    }
}

# Map NPC IDs to their schedule types
NPC_SCHEDULE_TYPES = {
    "charlie": "resistance_fighter",
    "zero_chen": "resistance_fighter",
    "kai_vance": "resistance_fighter",
    "kira": "street_oracle",
    "felix": "info_broker",
    "pixel": "resistance_fighter",
    "nova_chen": "default",
    "aiche": "default",
    "sister_mira": "default",
}

def get_time_period(tick: int) -> str:
    """Convert tick to time period (T01-T10)."""
    day_tick = tick % 240  # 240 ticks per day
    
    for period, info in TIME_PERIODS.items():
        start, end = info["tick_range"]
        if start <= day_tick < end:
            return period
    
    return "T01"  # Default

def get_scheduled_location(npc_id: str, tick: int) -> tuple:
    """Get NPC's scheduled location and activity at tick.
    
    Returns: (location, activity)
    """
    time_period = get_time_period(tick)
    schedule_type = NPC_SCHEDULE_TYPES.get(npc_id, "default")
    schedule = NPC_SCHEDULES.get(schedule_type, NPC_SCHEDULES["default"])
    
    slot = schedule.get(time_period, {"activity": "unknown", "location": "unknown"})
    
    # Handle 'varies' locations with deterministic choice
    location = slot["location"]
    if location == "varies":
        locations = ["neon_market", "rain_soaked_alley", "shadow_grid", "rooftop"]
        loc_seed = int(hashlib.md5(f"{npc_id}_{tick // 10}".encode()).hexdigest(), 16)
        location = locations[loc_seed % len(locations)]
    elif location == "home":
        # Use NPC's home location
        profile = FOUNDING_NPCS.get(npc_id, {})
        location = profile.get("location_home", "neon_market")
    
    return location, slot["activity"]


def fetch_from_arweave(tx_id: str) -> dict:
    """Fetch JSON data from Arweave."""
    tx_id = validate_arweave_tx_id(tx_id)
    if tx_id in _arweave_cache:
        return _arweave_cache[tx_id]

    try:
        response = request_with_retries(
            "GET",
            f"{ARWEAVE_GATEWAY}/{tx_id}",
            timeout=10,
            retries=2,
            idempotent=True,
        )
        if response.status_code == 200:
            data = response.json()
            _arweave_cache[tx_id] = data
            return data
        log.warning("Arweave fetch %s returned HTTP %s", tx_id, response.status_code)
    except BadInput:
        raise
    except Exception as exc:
        log.warning("Arweave fetch failed for %s: %s", tx_id, exc)

    return None


def query_arweave_npcs(app_name: str = "AO-World-Engine") -> list:
    """
    Query Arweave for all NPC profiles via GraphQL.
    
    This searches for transactions tagged with:
    - App-Name: AO-World-Engine (or your app name)
    - Type: npc_profile
    """
    query = """
    {
        transactions(
            tags: [
                { name: "App-Name", values: ["%s"] },
                { name: "Type", values: ["npc_profile"] }
            ]
            first: 100
        ) {
            edges {
                node {
                    id
                    tags {
                        name
                        value
                    }
                }
            }
        }
    }
    """ % validate_tag_value(app_name, field="app_name")

    try:
        response = request_with_retries(
            "POST",
            f"{ARWEAVE_GATEWAY}/graphql",
            json={"query": query},
            headers={"Content-Type": "application/json"},
            timeout=10,
            retries=2,
            idempotent=True,
        )
        if response.status_code != 200:
            log.warning("Arweave GraphQL returned HTTP %s", response.status_code)
            return []

        data = response.json()
        npcs = []
        
        for edge in data.get("data", {}).get("transactions", {}).get("edges", []):
            node = edge["node"]
            tags = {t["name"]: t["value"] for t in node["tags"]}
            
            npcs.append({
                "tx_id": node["id"],
                "npc_id": tags.get("NPC-Id", "unknown"),
                "name": tags.get("NPC-Name", "Unknown"),
                "archetype": tags.get("Archetype", "unknown")
            })
        
        return npcs
    except BadInput:
        raise
    except Exception as exc:
        log.warning("Arweave GraphQL query failed: %s", exc)
        return []


# ============================================================
# FOUNDING NPC PROFILES
# 12 Founders (4 Male / 8 Female) - scientifically designed for
# genetic diversity based on minimum viable population research.
# See data/founding_npcs.py for full profiles.
# ============================================================

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    # Try local import first (for Cloud Run deployment)
    from founding_npcs import FOUNDING_NPCS, LOCATIONS
except ImportError:
    try:
        # Then try package import (for local dev)
        from data.founding_npcs import FOUNDING_NPCS, LOCATIONS
    except ImportError:
        # Fallback if import fails (e.g., running from different directory)
        FOUNDING_NPCS = {
            "kira": {
                "id": "npc_0002",
                "name": "Kira Ōmura",
                "gender": "female",
                "archetype": "Street Oracle",
                "personality_vector": {"paranoia": 0.8, "mysticism": 0.9, "aggression": 0.2},
                "location_home": "neon_market",
                "topic_weights": {"philosophy": 0.9, "the_watchers": 0.95, "trade": 0.2},
                "catchphrases": ["The layers stack. We're just one echo.", "Eyes from outside the frame..."],
            },
            "cipher": {
                "id": "npc_0001",
                "name": "Cipher",
                "gender": "male",
                "archetype": "AI Hacker Entity",
                "personality_vector": {"paranoia": 0.6, "mysticism": 0.3, "aggression": 0.4},
                "location_home": "shadow_grid",
                "topic_weights": {"technology": 0.9, "philosophy": 0.6, "trade": 0.3},
                "catchphrases": ["Data is the only truth.", "I probe, therefore I am."],
            }
        }
        LOCATIONS = {
            "neon_market": "crowded night market with holographic signs and rain puddles",
            "shadow_grid": "abandoned server farm with flickering lights",
            "rain_soaked_alley": "dark alley with fire escapes and steam vents",
            "dojo": "traditional training hall with dim amber lighting",
            "rooftop": "high rooftop overlooking the city skyline"
        }



def get_tick_state(tick: int) -> dict:
    """Calculate deterministic world state from tick.
    
    Aligned with Lua's TICKS_PER_DAY = 240 (10 ticks per in-game hour).
    With 1-minute CRON: 1 in-game day = 240 minutes = 4 real hours.
    """
    TICKS_PER_DAY = 240
    TICKS_PER_HOUR = 10
    
    day = (tick // TICKS_PER_DAY) + 1
    hour = (tick % TICKS_PER_DAY) // TICKS_PER_HOUR
    
    # Deterministic weather from tick (changes every ~36 minutes)
    weather_types = ["clear", "rain", "storm", "fog"]
    weather_seed = int(hashlib.md5(f"weather_{tick // 6}".encode()).hexdigest(), 16)
    weather = weather_types[weather_seed % 4]
    
    return {
        "tick": tick,
        "hour": hour,
        "day": day,
        "weather": weather,
        "time_of_day": "night" if hour < 6 or hour >= 18 else "day"
    }


def get_npc_profile(npc_id: str) -> dict:
    """Get NPC profile, trying Arweave first then local fallback.
    
    Data flow:
      1. Check in-memory cache
      2. Try Arweave gateway (using manifest tx_id)
      3. Fall back to local FOUNDING_NPCS dict
    
    Returns (profile_dict, source_string) or (None, None).
    """
    # 1. Check cache (populated by previous Arweave fetches)
    cache_key = f"profile_{npc_id}"
    if cache_key in _arweave_cache:
        cached = _arweave_cache[cache_key]
        return cached["profile"], cached["source"]
    
    # 2. Try Arweave if we have a tx_id in the manifest
    tx_id = ARWEAVE_NPC_MANIFEST.get(npc_id)
    if tx_id:
        arweave_data = fetch_from_arweave(tx_id)
        if arweave_data:
            _arweave_cache[cache_key] = {"profile": arweave_data, "source": "arweave"}
            logging.info(f"[ARWEAVE] Loaded {npc_id} from arweave.net/{tx_id[:12]}...")
            return arweave_data, "arweave"
    
    # 3. Fall back to local founding NPCs
    if npc_id in FOUNDING_NPCS:
        local_profile = FOUNDING_NPCS[npc_id].copy()
        _arweave_cache[cache_key] = {"profile": local_profile, "source": "local_fallback"}
        logging.info(f"[LOCAL] Loaded {npc_id} from FOUNDING_NPCS (Arweave unavailable)")
        return local_profile, "local_fallback"
    
    return None, None


def get_npc_state(npc_id: str, tick: int) -> dict:
    """Get NPC state at tick, using schedule-based locations.
    
    NPCs follow their schedules based on tick time.
    Profile data is loaded from Arweave (primary) or local dict (fallback).
    """
    
    profile, data_source = get_npc_profile(npc_id)
    if not profile:
        return None
    
    tick_state = get_tick_state(tick)
    
    # Use schedule-based location (routine-based)
    current_loc, current_activity = get_scheduled_location(npc_id, tick)
    time_period = get_time_period(tick)
    
    # ENHANCED: Get past and future schedule for temporal awareness
    ticks_per_period = 24
    prev_tick = max(0, tick - ticks_per_period)
    next_tick = tick + ticks_per_period
    prev_loc, prev_activity = get_scheduled_location(npc_id, prev_tick)
    next_loc, next_activity = get_scheduled_location(npc_id, next_tick)
    prev_loc_desc = LOCATIONS.get(prev_loc, prev_loc.replace("_", " "))
    next_loc_desc = LOCATIONS.get(next_loc, next_loc.replace("_", " "))
    
    # Deterministic mood based on activity and time
    activity_moods = {
        "sleeping": "peaceful",
        "training": "focused",
        "mission": "alert",
        "debriefing": "serious",
        "socializing": "relaxed",
        "personal_time": "contemplative",
        "readings": "mystical",
        "serving": "attentive",
        "peak_hours": "busy",
    }
    base_mood = activity_moods.get(current_activity, "neutral")
    
    # Add some variation
    moods = [base_mood, "contemplative", "wary", "restless", "focused"]
    mood_seed = int(hashlib.md5(f"{npc_id}_mood_{tick // 20}".encode()).hexdigest(), 16)
    current_mood = moods[mood_seed % len(moods)]
    
    return {
        "npc_id": npc_id,
        "name": profile["name"],
        "archetype": profile["archetype"],
        "personality": profile.get("personality_vector", {}),
        "current_location": current_loc,
        "current_activity": current_activity,
        "previous_activity": prev_activity,
        "previous_location": prev_loc,
        "previous_location_desc": prev_loc_desc,
        "next_activity": next_activity,
        "next_location": next_loc,
        "next_location_desc": next_loc_desc,
        "time_period": time_period,
        "location_desc": LOCATIONS.get(current_loc, current_loc.replace("_", " ")),
        "current_mood": current_mood,
        "tick_state": tick_state,
        "topics": profile.get("topic_weights", {}),
        "source": data_source
    }


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "simulation_api": True,
        "chat_proxy": {
            "status": "ok",
            "vertex_ai": HAS_VERTEX,
            "arweave_gateway": ARWEAVE_GATEWAY,
        },
        "total_npcs": len(FOUNDING_NPCS) + 800,
    })


# =============================================================================
# AO PROCESS EVENT PASSTHROUGH
# Query real events from the on-chain AO process via CU dryrun
# =============================================================================

_AO_CU_URL = "https://cu64.ao-testnet.xyz"
_AO_PROCESS_ID = os.environ.get(
    "AO_PROCESS_ID", "FaYphsc8GASaJEBhg4X3ZZV7jQ5hGci9klFY90mLf0E"
).strip()

def _cu_endpoints():
    primary = os.environ.get("AO_CU_URL", _AO_CU_URL).strip() or _AO_CU_URL
    endpoints = []
    for url in (primary, "https://cu.ao-testnet.xyz", "https://cu2.ao-testnet.xyz"):
        if url not in endpoints:
            endpoints.append(url)
    return endpoints

# Cache AO events (CU queries are slow → cache 30s)
_ao_events_cache = {"events": [], "ao_tick": 0, "source": "none", "ts": 0}

# Human-readable labels + icons for AO event types
AO_EVENT_LABELS = {
    "tax_collection": {"label": "Tax revenue collected", "icon": "💰", "severity": "minor"},
    "city_expenses": {"label": "City services paid", "icon": "🏛️", "severity": "minor"},
    "weather_change": {"label": "Weather shift detected", "icon": "🌧️", "severity": "minor"},
    "market_peak": {"label": "Market activity peak", "icon": "📈", "severity": "minor"},
    "power_fluctuation": {"label": "Power grid fluctuation", "icon": "⚡", "severity": "major"},
    "protest": {"label": "Protest in district", "icon": "✊", "severity": "major"},
    "suspicious_activity": {"label": "Suspicious activity reported", "icon": "🔍", "severity": "major"},
}


def _get_ao_events() -> dict:
    """Fetch recent events from the AO process. Cached 30s."""
    global _ao_events_cache

    now = _time.time()
    if _ao_events_cache["ts"] and now - _ao_events_cache["ts"] < 30:
        return _ao_events_cache

    payload = {
        "Id": "0",
        "Target": _AO_PROCESS_ID,
        "Owner": "0",
        "Data": "{}",
        "Tags": [{"name": "Action", "value": "get-state"}],
    }
    last_error = None
    for cu_url in _cu_endpoints():
        try:
            resp = request_with_retries(
                "POST",
                f"{cu_url}/dry-run?process-id={_AO_PROCESS_ID}",
                json=payload,
                timeout=10,
                retries=1,
                retry_on_timeout=False,
                idempotent=True,
            )
            if resp.status_code != 200:
                log.warning("AO CU %s returned HTTP %s", cu_url, resp.status_code)
                continue
            result = resp.json()

            messages = result.get("Messages", [])
            if messages and messages[0].get("Data"):
                data = json.loads(messages[0]["Data"])
                raw_events = data.get("recent_events", [])
                ao_tick = data.get("tick", 0)

                enriched = []
                for evt in raw_events:
                    evt_type = evt.get("type", "unknown")
                    meta = AO_EVENT_LABELS.get(evt_type, {
                        "label": evt_type.replace("_", " ").title(),
                        "icon": "📋",
                        "severity": "minor",
                    })

                    desc_parts = []
                    if evt.get("amount"):
                        desc_parts.append(f"◊{evt['amount']:,}")
                    if evt.get("new_budget"):
                        desc_parts.append(f"Budget → ◊{evt['new_budget']:,}")
                    if evt.get("weather"):
                        desc_parts.append(evt["weather"].replace("_", " ").title())
                    if evt.get("location"):
                        desc_parts.append(evt["location"].replace("_", " ").title())
                    if evt.get("severity"):
                        desc_parts.append(f"Severity: {evt['severity']}")
                    if evt.get("breakdown"):
                        parts = [f"{k}: ◊{v:,}" for k, v in evt["breakdown"].items()]
                        desc_parts.append(" | ".join(parts))

                    enriched.append({
                        "type": evt_type,
                        "tick": evt.get("tick", ao_tick),
                        "label": meta["label"],
                        "icon": meta["icon"],
                        "severity": meta["severity"],
                        "description": " — ".join(desc_parts) if desc_parts else meta["label"],
                        "source": "ao_process",
                        "day": evt.get("day"),
                    })

                _ao_events_cache = {
                    "events": enriched,
                    "ao_tick": ao_tick,
                    "source": "ao_process",
                    "ts": now,
                }
                log.info("AO events fetched: %s events at tick %s", len(enriched), ao_tick)
                return _ao_events_cache
        except Exception as exc:
            last_error = exc
            log.warning("AO CU %s failed: %s", cu_url, exc)

    if last_error:
        log.warning("AO events unavailable: %s", last_error)
    # Remember the miss so the next request does not wait on the CU again.
    _ao_events_cache = {**_ao_events_cache, "ts": now}
    return _ao_events_cache


# =============================================================================
# SERVER-SIDE EVENT GENERATION — keeps the monitor feed alive
# AO CRON fires every 10 min → only ~6 events/hour on-chain.
# These deterministic events give the monitor a live, breathing feel.
# =============================================================================

_SIM_EVENT_CATALOGUE = [
    {"type": "npc_training", "label": "Training session in progress", "icon": "⚔️", "severity": "minor"},
    {"type": "npc_patrol", "label": "Security patrol underway", "icon": "🛡️", "severity": "minor"},
    {"type": "npc_social", "label": "Social gathering observed", "icon": "🍻", "severity": "minor"},
    {"type": "npc_market", "label": "Market transaction recorded", "icon": "🛒", "severity": "minor"},
    {"type": "npc_investigation", "label": "Investigation in progress", "icon": "🔍", "severity": "minor"},
    {"type": "npc_transport", "label": "Transit movement logged", "icon": "🚇", "severity": "minor"},
    {"type": "npc_medical", "label": "Medical check-up at clinic", "icon": "🏥", "severity": "minor"},
    {"type": "suspicious_activity", "label": "Suspicious activity reported", "icon": "⚠️", "severity": "major"},
    {"type": "infrastructure_check", "label": "Infrastructure maintenance", "icon": "🔧", "severity": "minor"},
    {"type": "comm_intercept", "label": "Communications intercept", "icon": "📡", "severity": "major"},
]

_SIM_LOCATIONS = [
    {"id": "neon_market", "name": "Neon Market", "district": "Neon District"},
    {"id": "shadow_grid", "name": "Shadow Grid", "district": "Shadow District"},
    {"id": "hab_block_7", "name": "Hab Block 7", "district": "Residential Sector"},
    {"id": "transit_hub", "name": "Transit Hub", "district": "Central"},
    {"id": "clinic", "name": "Street Clinic", "district": "Medical Quarter"},
    {"id": "temple_district", "name": "Old Temple", "district": "Temple District"},
    {"id": "data_nexus", "name": "Data Nexus", "district": "Tech Quarter"},
    {"id": "factory_floor", "name": "Factory Floor", "district": "Industrial Zone"},
]


def _generate_sim_events(tick: int, time_period: str, npc_locations: dict) -> list:
    """Generate deterministic NPC activity events for the current tick.
    
    Same tick = same events regardless of which instance serves it.
    Returns 2-4 events per tick to keep the monitor feed alive.
    """
    events = []
    
    # Deterministic seed from tick
    seed = int(hashlib.md5(f"sim_event_{tick}".encode()).hexdigest(), 16)
    
    # How many events this tick? 2-4
    num_events = 2 + (seed % 3)
    
    # Get some NPC names for the events
    npc_ids = list(npc_locations.keys())
    
    for i in range(num_events):
        evt_seed = int(hashlib.md5(f"evt_{tick}_{i}".encode()).hexdigest(), 16)
        
        # Pick event type (weighted by time period)
        if time_period in ("T01", "T02", "T10"):  # Night
            # More surveillance, fewer social events
            catalogue_idx = evt_seed % min(len(_SIM_EVENT_CATALOGUE), 6)
            if evt_seed % 5 < 2:
                catalogue_idx = 7  # suspicious_activity more likely at night
        elif time_period in ("T04", "T05"):  # Work hours
            catalogue_idx = evt_seed % len(_SIM_EVENT_CATALOGUE)
        else:
            catalogue_idx = evt_seed % len(_SIM_EVENT_CATALOGUE)
        
        evt_template = _SIM_EVENT_CATALOGUE[catalogue_idx % len(_SIM_EVENT_CATALOGUE)]
        loc = _SIM_LOCATIONS[evt_seed % len(_SIM_LOCATIONS)]
        
        # Pick random NPCs for involvement
        npc1_idx = evt_seed % len(npc_ids) if npc_ids else 0
        npc2_idx = (evt_seed >> 8) % len(npc_ids) if npc_ids else 0
        
        involved = []
        if npc_ids:
            npc1_id = npc_ids[npc1_idx]
            npc1_name = npc_locations[npc1_id].get("name", npc1_id)
            involved.append(npc1_name)
            if npc1_idx != npc2_idx:
                npc2_id = npc_ids[npc2_idx]
                npc2_name = npc_locations[npc2_id].get("name", npc2_id)
                involved.append(npc2_name)
        
        # Build description
        desc = f"{evt_template['label']} at {loc['name']}"
        if involved:
            desc += f" — {', '.join(involved[:2])}"

        events.append({
            "type": evt_template["type"],
            "tick": tick,
            "label": evt_template["label"],
            "icon": evt_template["icon"],
            "severity": evt_template["severity"],
            "description": desc,
            "source": "simulation",
            "location_name": loc["name"],
            "location_id": loc["id"],
            "district": loc["district"],
            "involved_npcs": involved,
        })
    
    return events


@app.route("/api/world-state", methods=["GET"])
def world_state_api():
    """Aggregated world state for the monitor — one call replaces 6 AO CU queries.

    The AO tick (1 per minute via CRON) is the canonical tick.
    Falls back to elapsed-minutes-since-epoch when CU is unreachable.

    Query params:
        tick (int): simulation tick.  0 or absent → use AO tick.
    """
    # 0. Get real AO events + tick from the on-chain process (cached 30s)
    ao_events = _get_ao_events()
    ao_tick = ao_events.get("ao_tick", 0)

    raw_tick = request.args.get("tick", None)
    parsed_tick = None if raw_tick is None or raw_tick == "" else query_int("tick", 0)
    if parsed_tick is not None and parsed_tick > 0:
        tick = parsed_tick
    elif ao_tick > 0:
        # Primary: use AO tick from CU query (canonical, on-chain)
        tick = ao_tick + _manual_tick_offset
    else:
        # Fallback: minutes since epoch (only when CU unreachable)
        tick = int((_time.time() - _SIMULATION_EPOCH) / 60) + _manual_tick_offset

    # 1. Tick / time state
    ts = get_tick_state(tick)
    time_period = get_time_period(tick)

    # 2. NPC locations — founding NPCs (detailed schedules)
    npc_locations = {}
    activity_counts = {}
    location_counts = {}

    activity_moods = {
        "sleeping": "peaceful", "training": "focused",
        "mission": "alert", "debriefing": "serious",
        "socializing": "relaxed", "personal_time": "contemplative",
        "working": "focused", "commuting": "neutral",
        "leisure": "relaxed", "waking": "groggy",
    }

    for npc_id in FOUNDING_NPCS:
        loc, activity = get_scheduled_location(npc_id, tick)
        mood_seed = int(hashlib.md5(f"{npc_id}_mood_{tick // 20}".encode()).hexdigest(), 16)
        moods = [activity_moods.get(activity, "neutral"), "contemplative", "wary", "restless", "focused"]
        npc_locations[npc_id] = {
            "location": loc,
            "state": activity,
            "mood": moods[mood_seed % len(moods)],
            "name": FOUNDING_NPCS[npc_id]["name"],
            "archetype": FOUNDING_NPCS[npc_id]["archetype"],
            "time_period": time_period,
        }
        activity_counts[activity] = activity_counts.get(activity, 0) + 1
        location_counts[loc] = location_counts.get(loc, 0) + 1

    # 2b. Population NPCs (800 generated from first_800_npcs.json)
    # Use deterministic schedule based on NPC attributes
    _pop_locations = ["home", "workplace", "neon_market", "transit", "neon_bar",
                      "park", "clinic", "temple", "factory", "school"]
    _pop_activities_by_period = {
        "T01": "sleeping", "T02": "sleeping", "T03": "waking",
        "T04": "working", "T05": "working", "T06": "commuting",
        "T07": "leisure", "T08": "socializing", "T09": "returning_home",
        "T10": "sleeping",
    }
    base_activity = _pop_activities_by_period.get(time_period, "idle")

    for i, pop_npc in enumerate(POPULATION_NPCS):
        npc_id_pop = pop_npc.get("id", f"pop_{i}")
        npc_name = pop_npc.get("name", f"Citizen {i}")
        npc_role = pop_npc.get("role", pop_npc.get("archetype", "citizen"))
        npc_district = pop_npc.get("district", "neon_district")

        # Deterministic location/activity variation per NPC
        loc_seed = int(hashlib.md5(f"{npc_id_pop}_{tick // 24}".encode()).hexdigest(), 16)
        # 70% follow default schedule, 30% do something different
        if loc_seed % 10 < 7:
            activity = base_activity
        else:
            alt_activities = ["shopping", "socializing", "exploring", "working_late", "exercising"]
            activity = alt_activities[loc_seed % len(alt_activities)]

        loc_idx = loc_seed % len(_pop_locations)
        location = _pop_locations[loc_idx]
        mood_idx = loc_seed % 5
        moods_list = ["neutral", "content", "busy", "relaxed", "focused"]

        npc_locations[npc_id_pop] = {
            "location": location,
            "state": activity,
            "mood": moods_list[mood_idx],
            "name": npc_name,
            "archetype": npc_role,
            "time_period": time_period,
        }
        activity_counts[activity] = activity_counts.get(activity, 0) + 1
        location_counts[location] = location_counts.get(location, 0) + 1

    # 3. Deterministic economy (varies with tick to feel alive)
    # Use day/hour from tick_state (aligned with Lua's TICKS_PER_DAY=240)
    day = ts.get("day", 1)
    hour = ts.get("hour", 0)
    economy_seed = int(hashlib.md5(f"economy_{day}".encode()).hexdigest(), 16)
    
    # Budget: sinusoidal annual cycle — oscillates realistically between ~850K - ~1.15M
    # Avoids the old formula's compounding-to-negative-infinity problem
    import math
    day_in_year = day % 365
    annual_cycle = math.sin(2 * math.pi * day_in_year / 365)  # -1 to 1
    base_budget = 1_000_000
    annual_amplitude = 150_000  # ±150K variation over the year
    daily_noise = (economy_seed % 20_000) - 10_000  # ±10K daily jitter
    budget = base_budget + int(annual_cycle * annual_amplitude) + daily_noise
    
    # Intra-day variation: services draw budget down during work hours
    if 6 <= hour < 18:
        budget -= int(2_000 * (hour - 6) / 12)  # Max -2K during peak hours
    
    daily_tax_revenue = 12_400 + (economy_seed % 3_200) - 1_600
    daily_service_cost = 11_800 + ((economy_seed >> 8) % 2_800) - 1_400

    gdp_base = 920_000
    inflation = 0.018 + (economy_seed % 200) / 10000
    unemployment = 0.11 + (economy_seed % 80) / 1000
    gini = 0.68 + (economy_seed % 100) / 1000
    black_market = 0.18 + (economy_seed % 80) / 1000

    population = len(FOUNDING_NPCS) + len(POPULATION_NPCS)

    # 4. AO events already fetched above (ao_events from step 0)

    # 5. Generate live simulation events at backend tick rate
    #    AO CRON fires every 10 min → only ~6 events/hour on-chain.
    #    These server-generated events keep the monitor feed alive.
    sim_events = _generate_sim_events(tick, time_period, npc_locations)

    return jsonify({
        "tick": tick,
        "day": day,
        "year": day // 365 + 2087,
        "hour": hour,
        "weather": ts.get("weather", "clear"),
        "time_period": time_period,
        "population": population,
        "budget": budget,
        "economy": {
            "gdp": gdp_base + day * 120,
            "inflation": round(inflation, 4),
            "unemployment_rate": round(unemployment, 3),
            "gini_coefficient": round(gini, 3),
            "black_market_share": round(black_market, 3),
            "crisis_level": "healthy" if budget > 900_000 else "strained" if budget > 700_000 else "critical",
            "daily_tax_revenue": daily_tax_revenue,
            "daily_service_cost": daily_service_cost,
            "service_levels": {
                "law_enforcement": round(0.80 + (economy_seed % 15) / 100, 2),
                "infrastructure": round(0.82 + (economy_seed % 12) / 100, 2),
                "healthcare": round(0.75 + (economy_seed % 18) / 100, 2),
                "sanitation": round(0.70 + (economy_seed % 20) / 100, 2),
            },
        },
        "npc_locations": npc_locations,
        "npc_count": len(npc_locations),
        "activity_summary": activity_counts,
        "location_summary": location_counts,
        "ao_live": True,
        "source": "backend_api",
        # Real AO events from the on-chain process
        "ao_events": ao_events.get("events", []),
        "ao_tick": ao_events.get("ao_tick", 0),
        "ao_events_source": ao_events.get("source", "none"),
        # Server-generated NPC activity events (live feel between AO CRON ticks)
        "sim_events": sim_events,
    })


# ============================================================
# MANUAL TICK ADVANCE (For Testing & Fast-Forward)
# ============================================================

import subprocess

@app.route("/api/advance-tick", methods=["POST"])
def advance_tick():
    """Advance simulation ticks manually.
    
    POST body: { "ticks": 10 }
    Calls the AO process to fast-forward the simulation.
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        raise BadInput("JSON object body is required")
    ticks = clamp_int(data.get("ticks", 1), default=1, lo=1, hi=100, field="ticks")
        
    try:
        # Call Node.js script to send AO message
        import os
        script_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(script_dir, "..", "scripts", "send_ao_message.mjs")
        
        result = subprocess.run(
            ["node", script_path, "advance-tick", json.dumps({"ticks": ticks})],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=os.path.join(script_dir, "..")
        )
        
        if result.returncode == 0:
            # Try to parse response from output
            output = result.stdout
            return jsonify({
                "success": True,
                "ticks_requested": ticks,
                "output": output[:500]  # Truncate for safety
            })
        else:
            return jsonify({
                "success": False,
                "error": result.stderr[:500] or "Unknown error",
                "ticks_requested": ticks
            }), 500
            
    except subprocess.TimeoutExpired:
        return jsonify({
            "success": False,
            "error": "AO request timed out"
        }), 504
    except FileNotFoundError:
        # Node.js script not found - return mock response for testing
        return jsonify({
            "success": True,
            "mock": True,
            "ticks_advanced": ticks,
            "message": "Mock mode - AO script not available"
        })
    except Exception as e:
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# ============================================================
# STORE CHAT IN AO (Persistent Memory)
# ============================================================

def store_chat_in_ao(user_id: str, npc_id: str, message: str, response: str, user_name: str = None):
    """Store chat in AO process for permanent persistence.
    
    This is called asynchronously after each chat response.
    If it fails, it's logged but doesn't affect the user experience.
    """
    try:
        import os
        script_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(script_dir, "..", "scripts", "send_ao_message.mjs")
        
        data = {
            "user_id": user_id,
            "npc_id": npc_id,
            "message": message,
            "response": response
        }
        if user_name:
            data["user_name"] = user_name
        
        result = subprocess.run(
            ["node", script_path, "store-chat", json.dumps(data)],
            capture_output=True,
            text=True,
            timeout=10,
            cwd=os.path.join(script_dir, "..")
        )
        
        if result.returncode == 0:
            log.info("Chat stored in AO for npc %s", npc_id)
            return True
        log.warning("Failed to store chat in AO: %s", (result.stderr or "")[:200])
        return False

    except subprocess.TimeoutExpired:
        log.warning("AO chat storage timed out")
        return False
    except FileNotFoundError:
        log.warning("AO script not found - chat stored in memory only")
        return False
    except Exception as exc:
        log.warning("AO chat storage error: %s", exc)
        return False


@app.route("/api/npcs", methods=["GET"])
def list_npcs():
    """List all available NPCs (from Arweave + founding NPCs)."""
    # First try Arweave
    arweave_npcs = query_arweave_npcs()
    
    # Combine with founding NPCs
    all_npcs = []
    
    for npc_id, profile in FOUNDING_NPCS.items():
        all_npcs.append({
            "id": npc_id,
            "name": profile["name"],
            "archetype": profile["archetype"],
            "source": "founding"
        })
    
    for npc in arweave_npcs:
        all_npcs.append({
            "id": npc["npc_id"],
            "name": npc["name"],
            "archetype": npc["archetype"],
            "source": "arweave",
            "tx_id": npc["tx_id"]
        })
    
    return jsonify({
        "npcs": all_npcs,
        "total": len(all_npcs),
        "founding_count": len(FOUNDING_NPCS),
        "arweave_count": len(arweave_npcs)
    })


@app.route("/api/npc/state/<npc_id>/<int:tick>", methods=["GET"])
def npc_state(npc_id: str, tick: int):
    """Get NPC state at specific tick."""
    state = get_npc_state(npc_id, tick)
    if not state:
        return jsonify({"error": "NPC not found"}), 404
    return jsonify(state)


# ============================================================
# NLU HELPER: NPC Knowledge from Codec Data
# ============================================================

def _nlu_check_npc_mention(msg_lower: str, current_npc_id: str, current_profile: dict) -> str:
    """Check if the user's message mentions a known NPC and return a response.
    
    Returns a response string if an NPC is mentioned, or None if not.
    Used by the offline NLU path so NPCs can answer questions about other
    NPCs without needing the LLM — purely from codec/profile data.
    """
    import random
    
    mentioned_profile = None
    for other_id, other_prof in FOUNDING_NPCS.items():
        if other_id == current_npc_id:
            continue
        other_name_lower = other_prof.get("name", "").lower()
        # Match by display name or by key (e.g. "zero chen", "kai vance", "sister mira")
        if other_name_lower and (other_name_lower in msg_lower or other_id.replace("_", " ") in msg_lower):
            mentioned_profile = other_prof
            break
    
    if not mentioned_profile:
        return None
    
    other_name = mentioned_profile.get("name", "them")
    other_visual = mentioned_profile.get("visual_description", "")
    other_archetype = mentioned_profile.get("archetype", "")
    other_backstory = mentioned_profile.get("backstory", "")
    other_faction = mentioned_profile.get("faction", "")
    other_catchphrase = mentioned_profile.get("catchphrases", [""])[0] if mentioned_profile.get("catchphrases") else ""
    
    # Detect question type
    asking_appearance = any(w in msg_lower for w in ['look like', 'looks like', 'appearance', 'describe', 'what does', 'how does'])
    asking_where = any(w in msg_lower for w in ['where is', 'where does', 'where can i find', 'find them', 'seen'])
    
    if asking_appearance and other_visual:
        responses = [
            f"{other_name}? {other_visual}",
            f"*thinks* {other_name}... {other_visual} Hard to miss.",
            f"You want to know what {other_name} looks like? {other_visual}",
        ]
        return random.choice(responses)
    elif asking_where:
        other_home = mentioned_profile.get("location_home", "around")
        other_home_desc = LOCATIONS.get(other_home, other_home.replace("_", " "))
        responses = [
            f"{other_name}? Try {other_home_desc}. That's where they usually are.",
            f"*nods* {other_name} hangs around {other_home_desc}. You'll find them there.",
            f"Last I heard, {other_name} was at {other_home_desc}. No guarantees though.",
        ]
        return random.choice(responses)
    else:
        # General info about the NPC
        info_parts = [f"{other_name}."]
        if other_archetype:
            info_parts.append(f"{other_archetype}.")
        if other_faction:
            same_faction = other_faction == current_profile.get('faction')
            info_parts.append(f"{'One of ours' if same_faction else other_faction + ' faction'}.")
        if other_backstory:
            first_sentence = other_backstory.split(". ")[0] + "."
            info_parts.append(first_sentence)
        if other_catchphrase:
            info_parts.append(f'Always says: "{other_catchphrase}"')
        return " ".join(info_parts)


@app.route("/api/npc/chat", methods=["POST"])
def npc_chat():
    """Chat with an NPC using Vertex AI with persistent conversation memory.
    
    NPCs remember conversations within the server session.
    Pass user_id to maintain memory across requests.
    """
    data = require_json_object(request.get_json(silent=True))
    npc_id = sanitize_storage_id(data.get("npc_id", "charlie"), field="npc_id", default="charlie")
    tick = parse_bounded_int(data.get("tick", 100), default=100, minimum=0, maximum=10_000_000, field="tick")
    message = bounded_text(data.get("message", "Hello"), field="message", default="Hello", max_length=8000)
    if not message.strip():
        raise BadInput("message must be a non-empty string")
    user_id = sanitize_storage_id(data.get("user_id", "anonymous"), field="user_id", default="anonymous")
    history = data.get("history", [])  # Optional external history (deprecated, use user_id)
    if history is None:
        history = []
    if not isinstance(history, list):
        raise BadInput("history must be a list")
    
    npc_state_data = get_npc_state(npc_id, tick)
    if not npc_state_data:
        return jsonify({"error": "NPC not found"}), 404
    
    # Store user message in memory
    add_to_conversation(user_id, npc_id, "user", message, tick)
    
    # Get conversation history from memory
    conversation_history = get_conversation_history(user_id, npc_id, max_messages=10)
    
    # Try to extract user's name from messages
    user_info = get_user_info(user_id)
    user_name = user_info.get("name")
    
    # Parse name from messages like "my name is Mike"
    for msg in conversation_history:
        if msg["role"] == "user":
            content_lower = msg["content"].lower()
            if "my name is" in content_lower:
                name_part = content_lower.split("my name is")[-1].strip()
                name = name_part.split()[0] if name_part else None
                if name and len(name) > 1:
                    user_name = name.title()
                    remember_user(user_id, user_name, tick)
            elif "i'm " in content_lower or "i am " in content_lower:
                # Handle "I'm Mike" or "I am Mike"
                for pattern in ["i'm ", "i am "]:
                    if pattern in content_lower:
                        name_part = content_lower.split(pattern)[-1].strip()
                        name = name_part.split()[0] if name_part else None
                        if name and len(name) > 1:
                            user_name = name.title()
                            remember_user(user_id, user_name, tick)
    
    # Build prompt from NPC state
    personality = npc_state_data.get("personality", {})
    topics = npc_state_data.get("topics", {})
    profile = FOUNDING_NPCS.get(npc_id, {})
    
    # Get deterministic memories from event engine
    memory_context = ""
    relationship_context = ""
    if HAS_EVENT_ENGINE:
        try:
            memory_context = get_npc_memory_context(npc_id, tick)
            
            # Get relationships with other key NPCs
            relationships = []
            for other_npc in ["charlie", "felix", "kai_vance", "nova_chen", "aiche"]:
                if other_npc != npc_id:
                    rel = get_relationship_at_tick(npc_id, other_npc, tick)
                    other_name = FOUNDING_NPCS.get(other_npc, {}).get("name", other_npc)
                    relationships.append(f"- {other_name}: {rel['type']} (trust: {rel['trust']:.1f})")
            relationship_context = "\n".join(relationships[:3])  # Top 3
        except Exception as e:
            print(f"⚠️ Event engine error: {e}")
    
    # Get visual description for character consistency
    visual_desc = profile.get("visual_description", "")
    backstory = profile.get("backstory", "")
    catchphrases = profile.get("catchphrases", [])
    
    # ENHANCED: Get relationship data from profile (from World Codec)
    npc_relationships = profile.get("relationships", {})
    relationship_lines = []
    for other_id, rel_data in npc_relationships.items():
        other_name = FOUNDING_NPCS.get(other_id, {}).get("name", other_id.replace("_", " ").title())
        rel_type = rel_data.get("type", "unknown")
        trust = rel_data.get("trust", 0.5)
        rel_history = rel_data.get("history", "")
        relationship_lines.append(f"- {other_name}: {rel_type} (trust: {trust}) - {rel_history}")
    
    # Build full relationship context
    if relationship_lines:
        relationship_context = "\n".join(relationship_lines)
    elif relationship_context:
        pass  # Use event engine relationships
    else:
        relationship_context = "You are cautious with most people."
    
    # ENHANCED: Get cybernetics from profile
    cybernetics = profile.get("cybernetics", [])
    cyber_context = ""
    if cybernetics:
        cyber_list = []
        for cyber_id in cybernetics:
            # Basic name from ID
            name = cyber_id.replace("_", " ").title()
            cyber_list.append(f"- {name}")
        cyber_context = f"\nYOUR CYBERNETICS:\n" + "\n".join(cyber_list)
    
    # ENHANCED: Core facts the NPC must always know
    core_facts = profile.get("core_facts", [])
    if npc_id == "charlie":
        core_facts = [
            "Your right arm is a holographic cyberarm - translucent, shows glowing circuitry",
            "Zero Chen saved your life and lost HIS arm doing it - you owe him everything",
            "Zero Chen is the Resistance leader, NOT Nova Chen. Nova is Zero's estranged sister.",
            "Felix runs the Neon Bar - you go there for information",
            "Aiche is the city's AI consciousness - you discovered this at a layer tear",
            "Sister Mira secretly helps the Resistance wounded despite being Temple",
            "Pixel is your tech support - young hacker genius",
            "Kai Vance is your trusted tactical advisor, former military",
        ]
    elif npc_id == "zero_chen":
        core_facts = [
            "You lost your left arm saving Charlie during a Temple raid",
            "Charlie is like a son to you - you trained him",
            "Nova is your estranged sister who works as a mercenary",
            "You lead the Resistance but you're tired of war",
        ]
    
    core_facts_text = ""
    if core_facts:
        core_facts_text = "\nCORE FACTS YOU MUST REMEMBER:\n" + "\n".join(f"- {f}" for f in core_facts)
    
    # ENHANCED: All founding NPCs know each other (small founding population)
    # Include relationship-specific NPCs PLUS all other founding NPCs
    known_npcs = list(set(list(npc_relationships.keys()) + [k for k in FOUNDING_NPCS.keys() if k != npc_id]))
    known_names = [FOUNDING_NPCS.get(n, {}).get("name", n.replace("_", " ").title()) for n in known_npcs]
    known_npcs_text = f"\nPEOPLE YOU KNOW: {', '.join(known_names)}" if known_names else ""
    
    # WORLD KNOWLEDGE: Build descriptions of known NPCs so this NPC can describe others
    known_npc_descriptions = []
    for other_id in known_npcs:
        other_profile = FOUNDING_NPCS.get(other_id, {})
        if other_profile:
            other_name = other_profile.get("name", other_id)
            other_visual = other_profile.get("visual_description", "")
            other_archetype = other_profile.get("archetype", "")
            other_backstory = other_profile.get("backstory", "")
            if other_visual or other_archetype:
                desc_parts = [f"- {other_name}"]
                if other_archetype:
                    desc_parts[0] += f" ({other_archetype})"
                if other_visual:
                    desc_parts[0] += f": {other_visual}"
                if other_backstory:
                    # First sentence of backstory for context
                    first_sentence = other_backstory.split(". ")[0] + "."
                    desc_parts[0] += f" {first_sentence}"
                known_npc_descriptions.append(desc_parts[0])
    known_npc_desc_text = ""
    if known_npc_descriptions:
        known_npc_desc_text = "\n\nPEOPLE YOU KNOW — WHAT THEY LOOK LIKE (USE THESE EXACT DESCRIPTIONS when asked):\n" + "\n".join(known_npc_descriptions)

    # WORLD FACTS + FACTION ROSTER: Built dynamically from codec lore data (Arweave-first)
    world_facts = build_world_context()
    world_facts += "\n" + build_faction_roster(FOUNDING_NPCS)
    
    # User memory context
    user_memory_text = ""
    if user_name:
        user_memory_text = f"\nUSER MEMORY: You have met this person. Their name is {user_name}."
        if user_info.get("first_seen_tick"):
            ticks_known = tick - user_info["first_seen_tick"]
            if ticks_known > 100:
                user_memory_text += f" You've known them for a while now."
    
    # Current activity from schedule
    current_activity = npc_state_data.get("current_activity", "unknown")
    time_period = npc_state_data.get("time_period", "T04")
    
    system_prompt = f"""You are {npc_state_data['name']}, a {npc_state_data['archetype']} in RE:ECHO City.

APPEARANCE:
{visual_desc if visual_desc else 'A citizen of the cyberpunk metropolis.'}

BACKSTORY:
{backstory}
{cyber_context}
{core_facts_text}

CURRENT STATE:
- Location: {npc_state_data['location_desc']}
- Activity: {current_activity}
- Time Period: {time_period}
- Mood: {npc_state_data['current_mood']}
- Time: Tick {tick} (Day {npc_state_data['tick_state']['day']}, {npc_state_data['tick_state']['hour']}:00)
- Weather: {npc_state_data['tick_state']['weather']}

TEMPORAL AWARENESS (what you experienced and plan to do):
- Just before this: You were {npc_state_data.get('previous_activity', 'resting')} at {npc_state_data.get('previous_location_desc', 'somewhere nearby')}
- Right now: You are {current_activity} at {npc_state_data['location_desc']}
- Coming up next: You plan to {npc_state_data.get('next_activity', 'continue your routine')} at {npc_state_data.get('next_location_desc', 'your next stop')}

PERSONALITY (0-1 scale):
- Paranoia: {personality.get('paranoia', 0.5)}
- Mysticism: {personality.get('mysticism', 0.5)}
- Aggression: {personality.get('aggression', 0.5)}
- Intelligence: {personality.get('intelligence', 0.5)}
- Empathy: {personality.get('empathy', 0.5)}

{memory_context if memory_context else "No significant recent memories."}
{user_memory_text}

RELATIONSHIPS:
{relationship_context}
{known_npcs_text}
{known_npc_desc_text}
{world_facts}

SIGNATURE PHRASES (use naturally):
{json.dumps(catchphrases, indent=2) if catchphrases else "None defined"}

RULES:
- Stay in character at all times
- Reference your memories and relationships when relevant
- Keep responses concise (2-4 sentences max)
- Use your personality traits to color your speech
- If paranoia is high, be suspicious. If mysticism is high, speak cryptically.
- ALWAYS remember your core facts - your arm, your relationships, your history
- When asked about people you know, be specific about your relationship with them and their FACTION
- When asked what someone LOOKS LIKE, use the EXACT descriptions from PEOPLE YOU KNOW section above — do NOT fabricate or guess appearances
- If the user told you their name, REMEMBER IT and use it naturally
- When asked "what is my name?", if you know it, SAY IT
- Use the FACTION ROSTER to answer questions about who leads what, who belongs where
- YOUR NAME: Always state your name when asked "who are you" or "what's your name"
- YOUR APPEARANCE: When asked to describe yourself, use YOUR OWN appearance from the APPEARANCE section above
- CROSS-NPC KNOWLEDGE: You know everyone in PEOPLE YOU KNOW — their appearance, faction, and role. Use this data when asked.

CRITICAL FACT-CORRECTION RULES:
- If someone states a WRONG YEAR, WRONG FACTION, WRONG ROLE, or any false premise, you MUST correct them
- NEVER agree with false statements to be polite — correct the error firmly but in character
- If someone says "The Fall was in 2090", say "No, The Fall was in 2067"
- If someone attributes the wrong role to you or another NPC, say "No, that's not right" and state the truth
- If someone confuses your faction, correct them immediately
- Use WORLD FACTS above as your source of truth for all historical facts

CRITICAL CORRECTIONS (always enforce these):
- The Fall happened in 2067, NOT any other year
- Felix runs the Neon Bar — he is NOT a black market dealer
- Selene Voss is a Mystic Seer — she is NOT a hacker
- Orion Thane is the Mystics leader — he is NOT a Temple priest
- Zero Chen leads the Resistance — she is NOT corporate
- Sister Mira belongs to the Temple — she is NOT Resistance (though she has private doubts)
- Aiche is a holographic AI — she has NO physical body
- Zero Chen lost her ARM (not legs) saving Charlie
- Pixel is in their early 20s — they are NOT old
- Nova Chen is Zero's estranged sister and a tech mercenary — she is NOT the bar owner
"""
    
    # Build conversation history context from memory
    history_context = ""
    if conversation_history:
        history_lines = []
        for msg in conversation_history[-10:]:  # Last 10 messages max
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "user":
                history_lines.append(f"User{f' ({user_name})' if user_name else ''}: {content}")
            else:
                history_lines.append(f"{npc_state_data['name']}: {content}")
        history_context = "\n\nRECENT CONVERSATION:\n" + "\n".join(history_lines)
    
    # ================================================================
    # NLU ENGINE — Primary response path (no LLM required)
    # Story-based dialogue: intent matching → story lookup → template fill
    # ================================================================
    from api.nlu_engine import generate_nlu_response
    
    # Check if LLM fallback is explicitly requested
    use_llm = data.get('use_llm', False)
    
    # Build known NPC lookup for entity extraction
    known_npc_lookup = {}
    for other_id, other_prof in FOUNDING_NPCS.items():
        if other_id != npc_id:
            other_name = other_prof.get('name', other_id)
            rel = npc_relationships.get(other_id, {})
            known_npc_lookup[other_name] = {
                'id': other_id,
                'relationship': rel.get('history', f"We know each other from around {npc_state_data.get('location_desc', 'the city')}"),
                'opinion': rel.get('type', 'acquaintance'),
            }
    
    # Build user memory dict for the engine
    user_memory_dict = {'name': user_name} if user_name else None
    
    # Generate NLU response
    nlu_result = generate_nlu_response(
        message=message,
        npc_id=npc_id,
        npc_state=npc_state_data,
        tick_state=npc_state_data.get('tick_state', {}),
        npc_profile=profile,
        known_npcs=known_npc_lookup,
        user_id=user_id,
        user_memory=user_memory_dict,
    )
    
    npc_response = nlu_result['response']
    nlu_intent = nlu_result['intent']
    nlu_confidence = nlu_result['confidence']
    nlu_context = nlu_result['context']
    
    # LLM fallback: only if explicitly requested AND confidence is low
    if use_llm and nlu_confidence < 0.5 and HAS_VERTEX and model:
        try:
            full_prompt = f"{system_prompt}{history_context}\n\nUser says: {message}\n\nRespond as {npc_state_data['name']}:"
            response = model.generate_content(full_prompt)
            npc_response = response.text
            nlu_intent = 'llm_fallback'
            nlu_confidence = 0.8
        except Exception as e:
            # LLM failed — stick with NLU response
            logging.warning(f"LLM fallback failed: {e}")
        
    
    # Name extraction from current message (feeds into NLU context)
    msg_lower = message.lower().strip()
    extracted_name = None
    if "my name is" in msg_lower:
        name_part = msg_lower.split("my name is")[-1].strip()
        words = name_part.split()
        if words and len(words[0]) > 1:
            extracted_name = words[0].title()
            remember_user(user_id, extracted_name, tick)
            user_name = extracted_name
    elif "i'm " in msg_lower:
        name_part = msg_lower.split("i'm ")[-1].strip()
        words = name_part.split()
        if words and len(words[0]) > 1 and words[0] not in ['here', 'fine', 'good', 'ok', 'back', 'looking', 'trying', 'just']:
            extracted_name = words[0].title()
            remember_user(user_id, extracted_name, tick)
            user_name = extracted_name
    elif "i am " in msg_lower:
        name_part = msg_lower.split("i am ")[-1].strip()
        words = name_part.split()
        if words and len(words[0]) > 1 and words[0] not in ['here', 'fine', 'good', 'ok', 'back', 'looking', 'trying', 'just']:
            extracted_name = words[0].title()
            remember_user(user_id, extracted_name, tick)
            user_name = extracted_name
    elif "call me " in msg_lower:
        name_part = msg_lower.split("call me ")[-1].strip()
        words = name_part.split()
        if words and len(words[0]) > 1:
            extracted_name = words[0].title()
            remember_user(user_id, extracted_name, tick)
            user_name = extracted_name
    
    # If user just introduced themselves, override with a personal acknowledgment
    if extracted_name:
        npc_name = npc_state_data['name']
        import random
        intros = [
            f"{extracted_name}, huh? I'll remember that.",
            f"*nods* {extracted_name}. Got it.",
            f"{extracted_name}. Not a name you hear often around here.",
            f"Alright, {extracted_name}. I'm {npc_name}. What brings you here?",
            f"Nice to meet you, {extracted_name}. I'm {npc_name}.",
        ]
        npc_response = random.choice(intros)
        nlu_intent = 'social.introduce'
        nlu_confidence = 1.0
    
    # Store NPC response in memory
    add_to_conversation(user_id, npc_id, "npc", npc_response, tick)
    
    # Also store in AO for permanent persistence (async, non-blocking)
    import threading
    threading.Thread(
        target=store_chat_in_ao,
        args=(user_id, npc_id, message, npc_response, user_name),
        daemon=True
    ).start()
    
    # Trigger Arweave memory batch export every 10 conversations
    conv_count = len(conversation_history) + 1
    if conv_count > 0 and conv_count % 10 == 0:
        def _export_arweave_batch():
            try:
                batch = npc_memory.prepare_arweave_batch(user_id)
                # Save batch to disk for Arweave uploader to pick up
                batch_dir = os.path.join(os.path.dirname(__file__), "arweave_batches")
                os.makedirs(batch_dir, exist_ok=True)
                batch_file = os.path.join(batch_dir, f"{user_id}_{tick}.json")
                import json as json_mod
                with open(batch_file, 'w') as f:
                    json_mod.dump(batch, f)
                logging.info(f"[ARWEAVE] Prepared memory batch: {batch_file} ({batch['total_messages']} messages)")
            except Exception as e:
                logging.error(f"[ARWEAVE] Batch export failed: {e}")
        threading.Thread(target=_export_arweave_batch, daemon=True).start()
    
    return jsonify({
        "npc": npc_state_data["name"],
        "response": npc_response,
        "intent": nlu_intent,
        "confidence": nlu_confidence,
        "context": nlu_context,
        "memories_enabled": True,
        "user_remembered": user_name is not None,
        "user_name": user_name,
        "conversation_length": len(conversation_history) + 1,
        "state": {
            "tick": tick,
            "location": npc_state_data["current_location"],
            "activity": npc_state_data.get("current_activity", "unknown"),
            "time_period": npc_state_data.get("time_period", "T04"),
            "mood": npc_state_data["current_mood"],
            "weather": npc_state_data["tick_state"]["weather"],
            "hour": npc_state_data["tick_state"]["hour"],
            "day": npc_state_data["tick_state"]["day"]
        }
    })



@app.route("/api/tick/<int:tick>", methods=["GET"])
def get_tick(tick: int):
    """Get world state at tick."""
    return jsonify(get_tick_state(tick))


# ============================================================
# LOCATION STATE & SCENE VISUALIZATION
# ============================================================

def get_location_state(location_id: str, tick: int) -> dict:
    """Get all NPCs at a specific location at a specific tick."""
    tick_state = get_tick_state(tick)
    npcs_here = []
    
    for npc_id in FOUNDING_NPCS:
        state = get_npc_state(npc_id, tick)
        if state and state["current_location"] == location_id:
            npcs_here.append({
                "npc_id": npc_id,
                "name": state["name"],
                "archetype": state["archetype"],
                "mood": state["current_mood"],
                "visual": FOUNDING_NPCS.get(npc_id, {}).get("visual_description", "")
            })
    
    return {
        "location": location_id,
        "location_desc": LOCATIONS.get(location_id, "Unknown location"),
        "npcs": npcs_here,
        "npc_count": len(npcs_here),
        "tick_state": tick_state
    }


@app.route("/api/location/<location_id>", methods=["GET"])
def location_state(location_id: str):
    """Get all NPCs at a location at a specific tick."""
    tick = query_int("tick", 100, lo=0)
    state = get_location_state(location_id, tick)
    return jsonify(state)


@app.route("/api/locations", methods=["GET"])
def list_locations():
    """List all available locations."""
    tick = query_int("tick", 100, lo=0)

    locations_data = []
    for loc_id, loc_desc in LOCATIONS.items():
        loc_state = get_location_state(loc_id, tick)
        locations_data.append({
            "id": loc_id,
            "description": loc_desc,
            "npc_count": loc_state["npc_count"],
            "npcs": [n["name"] for n in loc_state["npcs"]]
        })
    
    return jsonify({
        "locations": locations_data,
        "tick": tick,
        "total": len(locations_data)
    })


@app.route("/api/scene/generate", methods=["POST"])
def generate_scene():
    """Generate a visual scene description and optionally an image."""
    data = require_json_object(request.get_json(silent=True))
    location_id = sanitize_storage_id(data.get("location", "neon_bar"), field="location", default="neon_bar")
    tick = parse_bounded_int(data.get("tick", 100), default=100, minimum=0, maximum=10_000_000, field="tick")
    generate_image = data.get("generate_image", False)
    action = bounded_text(data.get("action", ""), field="action", default="", max_length=500)
    
    # Get location state with all NPCs
    loc_state = get_location_state(location_id, tick)
    tick_state = loc_state["tick_state"]
    
    # Build NPC descriptions
    npc_descriptions = []
    for npc in loc_state["npcs"]:
        visual = npc.get("visual", "a figure in cyberpunk attire")
        npc_descriptions.append(f"{npc['name']}: {visual}, currently {npc['mood']}")
    
    npcs_text = "\n".join(npc_descriptions) if npc_descriptions else "The location is empty."
    
    # Weather description
    weather_desc = {
        "clear": "Clear night sky, neon signs cutting through darkness",
        "rain": "Rain slicks the streets, reflections everywhere",
        "storm": "Thunder rumbles, lightning illuminates the skyline",
        "fog": "Thick fog rolls through, obscuring everything"
    }.get(tick_state["weather"], "Dark atmosphere")
    
    # Time description
    hour = tick_state["hour"]
    if 6 <= hour < 12:
        time_desc = f"Morning, {hour}:00 - city still waking"
    elif 12 <= hour < 18:
        time_desc = f"Afternoon, {hour}:00 - shadowed even in daylight"
    elif 18 <= hour < 22:
        time_desc = f"Evening, {hour}:00 - neon awakening"
    else:
        time_desc = f"Night, {hour}:00 - the city's true face"
    
    # Generate scene description with LLM
    scene_prompt = f"""Describe this Signal Noir cyberpunk scene in 3-4 vivid sentences:

LOCATION: {loc_state["location_desc"]}
WEATHER: {weather_desc}
TIME: Day {tick_state["day"]}, {time_desc}

CHARACTERS PRESENT:
{npcs_text}

{f"ACTION: {action}" if action else ""}

Style: Signal Noir - high contrast grayscale with cyan accents, dark moody noir. 
Describe what a viewer would see entering this scene. Mention specific characters by name.
Keep it cinematic and atmospheric."""

    description = ""
    if HAS_VERTEX and model:
        try:
            response = model.generate_content(scene_prompt)
            description = response.text.strip()
        except Exception as e:
            description = f"[Scene generation error: {e}]"
    else:
        description = f"*{loc_state['location_desc']}. {weather_desc}. {npcs_text}*"
    
    result = {
        "location": location_id,
        "location_desc": loc_state["location_desc"],
        "tick": tick,
        "day": tick_state["day"],
        "hour": tick_state["hour"],
        "weather": tick_state["weather"],
        "npcs_present": [n["name"] for n in loc_state["npcs"]],
        "description": description
    }
    
    # Generate image if requested
    if generate_image and HAS_IMAGEN and imagen_model:
        # Build image prompt
        npc_visuals = ", ".join([n.get("visual", n["name"]) for n in loc_state["npcs"][:3]])  # Max 3 NPCs
        
        image_prompt = f"""Signal Noir cyberpunk scene:

{loc_state["location_desc"]} at {time_desc}.
{weather_desc}.
{f"Characters: {npc_visuals}" if npc_visuals else "Empty location."}

MANDATORY STYLE:
- 85% grayscale, high contrast noir
- ONLY cyan (#00CED1) for neon/tech accents
- Deep black shadows, art deco architecture
- Cinematic composition, dramatic lighting
- NO bright colors except cyan
"""
        
        try:
            images = imagen_model.generate_images(
                prompt=image_prompt,
                number_of_images=1,
                aspect_ratio="16:9",
                safety_filter_level="block_only_high"
            )
            
            if images.images:
                # Return base64 encoded image
                import io
                img_bytes = images.images[0]._pil_image
                buffered = io.BytesIO()
                img_bytes.save(buffered, format="PNG")
                img_b64 = base64.b64encode(buffered.getvalue()).decode()
                result["image_base64"] = img_b64
                result["image_generated"] = True
            else:
                result["image_generated"] = False
                result["image_error"] = "No image generated"
        except Exception as e:
            result["image_generated"] = False
            result["image_error"] = str(e)
    else:
        result["image_generated"] = False
        if generate_image and not HAS_IMAGEN:
            result["image_error"] = "Imagen 3 not available"
    
    return jsonify(result)


# ============================================================
# SIGNAL NOIR SCENE GENERATION
# ============================================================

SIGNAL_NOIR_STYLE = """
SIGNAL NOIR STYLE:
- Render in BLACK AND WHITE / GRAYSCALE
- Deep inky black shadows, high contrast
- ONLY CYAN (#00CED1) accents for tech/neon elements
- NO red, green, yellow, orange, pink, purple
- Mostly night setting, dark moody atmosphere
- Art deco noir meets cyberpunk dystopia
- NOT always raining - use the actual weather provided
"""

NPC_VISUALS = {
    "kira": "Young Japanese woman, short asymmetric black hair, amber glowing eyes, worn coat, spiritual tattoos on neck",
    "cipher": "Androgynous AI entity, cyan circuit patterns under translucent skin, bald with data port, dark tech-suit",
    "marco": "Middle-aged Asian man, weathered face, cybernetic cyan eye, worn leather jacket, shrewd expression",
    "charlie": "Noir detective, 40s, trenchcoat and fedora, cigarette smoke, five o'clock shadow, rain dripping from hat",
    "blade": "Japanese street samurai, muscular, traditional-cyberpunk armor, katana on back, facial scars, cyan cybernetic arm"
}


@app.route("/api/scene/describe", methods=["POST"])
def describe_scene():
    """Generate text description of scene (free, no image generation)."""
    data = require_json_object(request.get_json(silent=True))
    npc_id = sanitize_storage_id(data.get("npc_id", "kira"), field="npc_id", default="kira")
    tick = parse_bounded_int(data.get("tick", 100), default=100, minimum=0, maximum=10_000_000, field="tick")
    action = bounded_text(data.get("action", "observing the city"), field="action", default="observing the city", max_length=500)
    
    state = get_npc_state(npc_id, tick)
    if not state:
        return jsonify({"error": "NPC not found"}), 404
    
    npc_visual = NPC_VISUALS.get(npc_id, NPC_VISUALS["kira"])
    
    # Determine time of day for scene description
    hour = state['tick_state']['hour']
    if 6 <= hour < 18:
        time_desc = f"Day, {hour}:00 - but the city is always shadowed"
    else:
        time_desc = f"Night, {hour}:00"
    
    weather = state['tick_state']['weather']
    weather_desc = {
        "clear": "Clear skies, neon signs cutting through the darkness",
        "rain": "Rain slicks the streets, reflections everywhere",
        "storm": "Thunder rumbles, lightning illuminates the skyline",
        "fog": "Thick fog rolls through the streets, obscuring everything"
    }.get(weather, "Dark, moody atmosphere")
    
    prompt = f"""Describe this Signal Noir cyberpunk scene in 2-3 vivid sentences:

CHARACTER: {npc_visual}
ACTION: {action}
LOCATION: {state['location_desc']}
WEATHER: {weather_desc}
TIME: {time_desc}

Style: Signal Noir - high contrast grayscale with ONLY cyan neon accents. Dark, moody, art deco noir. NOT always raining - match the weather above.

Write a cinematic scene description:"""
    
    if HAS_VERTEX and model:
        try:
            response = model.generate_content(prompt)
            description = response.text
        except Exception as e:
            description = f"[Error: {e}]"
    else:
        description = f"*{state['name']} stands in the {state['current_location'].replace('_', ' ')}, {state['tick_state']['weather']} weather reflecting off wet surfaces. The cyan glow of distant neon signs casts long shadows.*"
    
    return jsonify({
        "description": description,
        "npc": state["name"],
        "location": state["current_location"],
        "tick": tick,
        "disclaimer": "⚠️ Demo only. For production Signal Noir images, use custom-trained models."
    })


@app.route("/api/scene/prompt", methods=["POST"])
def get_scene_prompt():
    """Get the image generation prompt (for users to use with their own API keys)."""
    data = require_json_object(request.get_json(silent=True))
    npc_id = sanitize_storage_id(data.get("npc_id", "kira"), field="npc_id", default="kira")
    tick = parse_bounded_int(data.get("tick", 100), default=100, minimum=0, maximum=10_000_000, field="tick")
    action = bounded_text(data.get("action", "standing in the rain"), field="action", default="standing in the rain", max_length=500)
    
    state = get_npc_state(npc_id, tick)
    if not state:
        return jsonify({"error": "NPC not found"}), 404
    
    npc_visual = NPC_VISUALS.get(npc_id, NPC_VISUALS["kira"])
    
    prompt = f"""{npc_visual}

{action}

LOCATION: {state['location_desc']}
WEATHER: {state['tick_state']['weather']}, wet surfaces
TIME: Night, {state['tick_state']['hour']}:00

{SIGNAL_NOIR_STYLE}

Cinematic wide shot, rule of thirds, dramatic noir lighting."""
    
    return jsonify({
        "prompt": prompt,
        "npc": state["name"],
        "tick": tick,
        "tip": "Use this prompt with Imagen, DALL-E, or Midjourney. Add 'ar:16:9' for widescreen."
    })


# ============================================================
# ARWEAVE UPLOAD PIPELINE INFO
# ============================================================

@app.route("/api/pipeline/info", methods=["GET"])
def pipeline_info():
    """Explain the Arweave upload pipeline."""
    return jsonify({
        "pipeline": {
            "step_1": "Create NPC profile JSON (<100KB for free tier)",
            "step_2": "Tag with App-Name, Type, NPC-Id, NPC-Name, Archetype",
            "step_3": "Upload via Turbo bundler (ar.io) - <100KB is FREE",
            "step_4": "Query via GraphQL to find NPCs",
            "step_5": "Fetch full profile via gateway"
        },
        "upload_command": "Use wandern-arweave-uploader (migrated to Turbo)",
        "tags_required": [
            {"name": "App-Name", "value": "AO-World-Engine"},
            {"name": "Type", "value": "npc_profile"},
            {"name": "NPC-Id", "value": "npc_XXXX"},
            {"name": "NPC-Name", "value": "Character Name"},
            {"name": "Archetype", "value": "archetype_name"}
        ],
        "turbo_info": {
            "mainnet": "https://up.arweave.net (<100KB FREE, permanent)",
            "devnet": "https://upload.ardrive.dev (testing)"
        },
        "current_schema": f"https://arweave.net/{NPC_SCHEMA_TX}"
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"🌐 AO World Engine NPC Chat API")
    print(f"   Vertex AI: {'✅' if HAS_VERTEX else '❌ (mock mode)'}")
    print(f"   Arweave Gateway: {ARWEAVE_GATEWAY}")
    print(f"   Running on http://localhost:{port}")
    debug = os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=port, debug=debug)
