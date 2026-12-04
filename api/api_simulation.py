"""
AO World Engine - NPC Simulation API

RESTful API for accessing NPC data, behaviors, and simulation.
Works with both local data and Arweave-stored data.

Endpoints:
  /api/npcs              - List NPCs with filtering
  /api/npcs/<id>         - Get single NPC details
  /api/npcs/<id>/state   - Get NPC state at tick
  /api/npcs/location/<loc> - Get NPCs at location
  /api/simulation/tick   - Run simulation tick
  /api/buildings         - List buildings
  /api/transport         - Get transport schedule

Usage:
  python3 api_simulation.py
  # Server runs on http://localhost:8080
"""

from flask import Flask, jsonify, request
from flask_cors import CORS
import json
import hashlib
import os
import sys
import logging
import random
import time as _time

_API_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_API_DIR)
for _path in (_ROOT_DIR, _API_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from city_economy import get_economy_summary, calculate_city_economy
from netutil import request_with_retries, validate_arweave_tx_id
from request_parse import query_int, register_input_errors

log = logging.getLogger("ao.world.api")

app = Flask(__name__)
CORS(app)
register_input_errors(app)

# =============================================================================
# SERVER-SIDE TICK TRACKING
# =============================================================================
# The AO CRON is the AUTHORITATIVE tick source.  The backend queries AO on
# each /api/world-state call and adopts its tick.  When AO is unreachable
# (CU timeout, rate-limit, etc.) we fall back to a wall-clock auto-advance
# so the Monitor page still shows a moving simulation.
#
# • Tick mapping: 1 tick = 6 minutes, 240 ticks = 1 day
# • Override:  when AO CU responds with a real tick, we adopt it.
# =============================================================================

_SERVER_TICK_START = 100          # Initial tick on cold start (fallback only)
_SERVER_TICK_RATE  = 1.0          # ticks per wall-clock second (fallback only)
_server_tick_epoch = _time.time() # wall-clock origin
_server_tick_offset = _SERVER_TICK_START  # base tick at epoch

def get_server_tick() -> int:
    """Return the current auto-advancing server tick (fallback when AO is down)."""
    elapsed = _time.time() - _server_tick_epoch
    return int(_server_tick_offset + elapsed * _SERVER_TICK_RATE)

def advance_server_tick(ticks: int) -> int:
    """Manually jump the server tick forward."""
    global _server_tick_offset, _server_tick_epoch
    current = get_server_tick()
    _server_tick_offset = current + ticks
    _server_tick_epoch = _time.time()
    return get_server_tick()

def override_server_tick(ao_tick: int):
    """Adopt a tick value from the AO process (when CRON is running)."""
    global _server_tick_offset, _server_tick_epoch
    if ao_tick > get_server_tick():
        _server_tick_offset = ao_tick
        _server_tick_epoch = _time.time()

# =============================================================================
# AO COMPUTE UNIT — AUTHORITATIVE TICK SOURCE
# =============================================================================

AO_PROCESS_ID = os.environ.get(
    "AO_PROCESS_ID", "FaYphsc8GASaJEBhg4X3ZZV7jQ5hGci9klFY90mLf0E"
).strip()
_AO_CU_PRIMARY = os.environ.get("AO_CU_URL", "https://cu.ao-testnet.xyz").strip()
AO_CU_ENDPOINTS = []
for _cu_url in (_AO_CU_PRIMARY, "https://cu.ao-testnet.xyz", "https://cu2.ao-testnet.xyz"):
    if _cu_url and _cu_url not in AO_CU_ENDPOINTS:
        AO_CU_ENDPOINTS.append(_cu_url)
_ao_tick_cache = {"tick": 0, "ts": 0.0}  # Simple time-based cache
_AO_TICK_CACHE_TTL = 30  # seconds — don't hammer the CU

def fetch_ao_tick() -> int:
    """Query the AO CU for the authoritative world tick.

    Returns the AO tick if reachable, or 0 if all CUs fail.
    Successes and failures are cached for 30s so a down CU does not stall
    every world-state request.
    """
    now = _time.time()
    if _ao_tick_cache["ts"] and now - _ao_tick_cache["ts"] < _AO_TICK_CACHE_TTL:
        return _ao_tick_cache["tick"]

    for cu_url in AO_CU_ENDPOINTS:
        try:
            resp = request_with_retries(
                "POST",
                f"{cu_url}/dry-run?process-id={AO_PROCESS_ID}",
                json={
                    "Id": "0000000000000000000000000000000000000000001",
                    "Target": AO_PROCESS_ID,
                    "Owner": "0000000000000000000000000000000000000000001",
                    "Data": "{}",
                    "Tags": [
                        {"name": "Action", "value": "get-time"},
                        {"name": "Data-Protocol", "value": "ao"},
                        {"name": "Type", "value": "Message"},
                        {"name": "Variant", "value": "ao.TN.1"},
                    ],
                },
                timeout=6,
                retries=1,
                retry_on_timeout=False,
                idempotent=True,
            )
            if resp.status_code == 200:
                data = resp.json()
                messages = data.get("Messages", [])
                if messages and messages[0].get("Data"):
                    ao_data = json.loads(messages[0]["Data"])
                    ao_tick = int(ao_data.get("tick", 0))
                    if ao_tick > 0:
                        _ao_tick_cache["tick"] = ao_tick
                        _ao_tick_cache["ts"] = now
                        override_server_tick(ao_tick)
                        return ao_tick
            else:
                log.warning("AO CU %s returned HTTP %s", cu_url, resp.status_code)
        except Exception as exc:
            log.warning("AO CU %s failed: %s", cu_url, exc)
            continue

    _ao_tick_cache["tick"] = 0
    _ao_tick_cache["ts"] = now
    return 0



# =============================================================================
# DATA LOADING
# =============================================================================

# Support both local dev (relative to api/) and Docker (/app/data/)
_local_data = os.path.join(os.path.dirname(__file__), "..", "data")
_docker_data = "/app/data"
DATA_DIR = _docker_data if os.path.exists(_docker_data) else _local_data
CODEC_DIR = os.path.join(DATA_DIR, "codec_chunks")

# Cache for loaded data
_cache = {}

def load_json(filename):
    """Load JSON from data directory with caching."""
    if filename in _cache:
        return _cache[filename]
    
    filepath = os.path.join(DATA_DIR, filename)
    if not os.path.exists(filepath):
        filepath = os.path.join(CODEC_DIR, filename)
    
    if os.path.exists(filepath):
        with open(filepath, 'r') as f:
            data = json.load(f)
            _cache[filename] = data
            return data
    return None

def get_npcs():
    """Get all NPCs from generated data."""
    data = load_json("npcs_generated.json")
    return data.get("npcs", []) if data else []

def get_npcs_from_chunks(max_npcs=800):
    """
    Get NPCs from the chunked data files (richer profiles).
    These are the 10k NPCs with full physical descriptions.
    """
    if "chunked_npcs" in _cache:
        return _cache["chunked_npcs"][:max_npcs]
    
    chunks_dir = os.path.join(DATA_DIR, "npc_chunks")
    if not os.path.exists(chunks_dir):
        return get_npcs()  # Fallback to basic NPCs
    
    all_npcs = []
    chunk_num = 1
    while len(all_npcs) < max_npcs:
        chunk_file = os.path.join(chunks_dir, f"npc_chunk_{str(chunk_num).zfill(3)}.json")
        if not os.path.exists(chunk_file):
            break
        with open(chunk_file, 'r') as f:
            chunk_data = json.load(f)
            all_npcs.extend(chunk_data.get("npcs", []))
        chunk_num += 1
    
    _cache["chunked_npcs"] = all_npcs
    return all_npcs[:max_npcs]

def get_buildings():
    """Get all buildings."""
    data = load_json("npcs_generated.json")
    return data.get("buildings", []) if data else []

def get_transport():
    """Get transportation system."""
    data = load_json("world_codec_03_tech.json")
    return data.get("transportation_system", {}) if data else {}

# =============================================================================
# TIME UTILITIES
# =============================================================================

def get_time_period(tick: int) -> str:
    """Convert tick to time period T01-T10."""
    day_tick = tick % 240
    if day_tick < 24:   return "T01"
    if day_tick < 72:   return "T02"
    if day_tick < 120:  return "T03"
    if day_tick < 168:  return "T04"
    if day_tick < 192:  return "T05"
    if day_tick < 204:  return "T06"
    if day_tick < 216:  return "T07"
    if day_tick < 228:  return "T08"
    if day_tick < 236:  return "T09"
    return "T10"

def get_time_info(tick: int) -> dict:
    """Get full time information for a tick."""
    return {
        "tick": tick,
        "day": tick // 240 + 1,
        "hour": (tick % 240) // 10,
        "minute": ((tick % 240) % 10) * 6,
        "period": get_time_period(tick),
        "day_tick": tick % 240
    }

# =============================================================================
# SEEDED RANDOM (Dynamic + Deterministic)
# =============================================================================
# KEY INSIGHT: Use hash-based randomness. Given same inputs, same output.
# But different inputs = different outcomes that LOOK random.

def seeded_random(seed: str) -> float:
    """
    Generate a random-looking float (0.0 to 1.0) from a seed string.
    DETERMINISTIC: Same seed always returns same value.
    DYNAMIC: Different seeds return different values.
    """
    h = int(hashlib.md5(seed.encode()).hexdigest(), 16)
    return (h % 10000) / 10000.0

def seeded_choice(options: list, seed: str):
    """
    Pick from a list deterministically based on seed.
    Example: seeded_choice(['bowling', 'cards', 'gym'], 'NPC001_100_leisure')
    """
    if not options:
        return None
    h = int(hashlib.md5(seed.encode()).hexdigest(), 16)
    return options[h % len(options)]

def weighted_seeded_choice(options: list, weights: list, seed: str):
    """
    Pick from options with weights. Higher weight = more likely.
    Example: weighted_seeded_choice(['bar', 'gym'], [3, 1], 'NPC001_100')
    NPC with high bar weight visits bar 75% of time, gym 25%.
    """
    if not options or not weights:
        return None
    
    # Normalize weights
    total = sum(weights)
    cumulative = []
    running = 0
    for w in weights:
        running += w / total
        cumulative.append(running)
    
    # Get deterministic random value
    r = seeded_random(seed)
    
    # Pick based on cumulative weights
    for i, threshold in enumerate(cumulative):
        if r <= threshold:
            return options[i]
    return options[-1]

def should_do_today(activity: str, frequency: str, npc_id: str, day: int) -> bool:
    """
    Check if NPC should do an activity today based on frequency.
    Frequencies: 'daily', '3_per_week', 'weekly', 'monthly'
    """
    seed = f"{npc_id}_{activity}_{day}"
    r = seeded_random(seed)
    
    if frequency == "daily":
        return True
    elif frequency == "3_per_week":
        return r < 0.43  # ~3/7 days
    elif frequency == "weekly":
        return r < 0.14  # ~1/7 days
    elif frequency == "monthly":
        return r < 0.033  # ~1/30 days
    return r < 0.5

# =============================================================================
# NEEDS SYSTEM (Sims-style)
# =============================================================================
# NPCs have needs that decay over time and get satisfied by activities

NEEDS = {
    "hunger":        {"decay_rate": 0.02,  "critical": 0.2},
    "sleep":         {"decay_rate": 0.015, "critical": 0.15},
    "energy":        {"decay_rate": 0.025, "critical": 0.2},
    "social":        {"decay_rate": 0.01,  "critical": 0.25},
    "hygiene":       {"decay_rate": 0.008, "critical": 0.3},
    "safety":        {"decay_rate": 0.005, "critical": 0.1},
    "income":        {"decay_rate": 0.01,  "critical": 0.2},
    "entertainment": {"decay_rate": 0.012, "critical": 0.25},  # Boredom builds over time
}

# Activities that satisfy needs
ACTIVITY_SATISFIES = {
    "eating": {"hunger": 0.8, "energy": 0.1},
    "sleeping": {"sleep": 0.1, "energy": 0.15, "hygiene": -0.02},  # Sleep restores energy
    "waking": {"sleep": 0.05, "energy": 0.05},
    "socializing": {"social": 0.3, "entertainment": 0.15},
    "dancing": {"social": 0.2, "energy": -0.1, "entertainment": 0.3},
    "drinking": {"social": 0.15, "energy": -0.05, "entertainment": 0.1},
    "working": {"income": 0.1, "social": 0.05, "energy": -0.08},  # Working drains energy
    "patrol": {"income": 0.1, "safety": 0.1, "energy": -0.1},  # Patrol is tiring
    "training": {"energy": -0.12, "safety": 0.05},  # Training is exhausting
    "bathing": {"hygiene": 0.6, "energy": 0.05},
    "leisure": {"social": 0.1, "energy": 0.08, "entertainment": 0.4},  # Primary entertainment
    "meditation": {"energy": 0.1},  # Meditation restores energy
    "resting": {"energy": 0.2, "sleep": 0.05},  # Explicit resting
    "gambling": {"entertainment": 0.3, "income": -0.05},
    "bowling": {"entertainment": 0.35, "social": 0.15, "energy": -0.05},
    "reading": {"entertainment": 0.2, "energy": 0.05},
    "fishing": {"entertainment": 0.25, "energy": 0.05},
}

def calculate_needs(npc: dict, tick: int) -> dict:
    """
    Calculate NPC needs at a given tick.
    Deterministic based on NPC ID, tick, and their schedule.
    """
    # Start from base values or NPC's stored needs
    base_needs = npc.get("needs_state", {
        "hunger": 0.8,
        "sleep": 0.8,
        "energy": 0.85,
        "social": 0.7,
        "hygiene": 0.9,
        "safety": 0.7,
        "income": 0.5,
    })
    
    # Calculate decay based on time elapsed (tick)
    # Each tick represents ~6 minutes, so 240 ticks = 1 day
    day_tick = tick % 240
    
    needs = {}
    for need, config in NEEDS.items():
        base = base_needs.get(need, 0.7)
        
        # Decay based on how far into the day we are
        decay = config["decay_rate"] * day_tick * 0.1  # Scaled decay
        
        # Add variation based on NPC personality
        personality = npc.get("personality", {})
        if need == "social" and personality.get("sociability", 0.5) < 0.4:
            decay *= 0.5  # Introverts need less social
        elif need == "income" and personality.get("greed", 0.5) > 0.7:
            decay *= 1.5  # Greedy NPCs worry more about money
        
        # Clamp to 0-1
        value = max(0.0, min(1.0, base - decay))
        needs[need] = round(value, 2)
    
    return needs

# =============================================================================
# HOBBY GENERATION (Based on Personality)
# =============================================================================
# NPCs don't have hobbies in the JSON, but we can DERIVE hobbies from personality
# This is DETERMINISTIC - same NPC always gets same hobbies

HOBBY_TRAITS = {
    # hobby: (trait, threshold, weight) - hobby if trait > threshold
    "boxing": ("aggression", 0.6, 2),
    "gambling": ("greed", 0.5, 2),
    "reading": ("curiosity", 0.6, 2),
    "researching": ("curiosity", 0.7, 1),
    "socializing": ("sociability", 0.5, 3),
    "dancing": ("sociability", 0.6, 2),
    "drinking": ("sociability", 0.4, 2),
    "playing_cards": ("sociability", 0.5, 1),
    "meditating": ("loyalty", 0.7, 1),
    "exercising": ("aggression", 0.4, 2),
    "fishing": ("curiosity", 0.3, 1),
    "swimming": ("sociability", 0.3, 1),
    "yoga": ("loyalty", 0.5, 1),
    "bowling": ("sociability", 0.45, 1),
}

def generate_hobbies(npc: dict) -> list:
    """
    Generate hobbies for an NPC based on their personality traits.
    DETERMINISTIC: Same NPC always gets same hobbies.
    DYNAMIC: Different personalities = different hobbies.
    """
    personality = npc.get("personality", {})
    hobbies = []
    
    for hobby, (trait, threshold, _) in HOBBY_TRAITS.items():
        trait_value = personality.get(trait, 0.5)
        
        # Add slight per-NPC variation using seeded random
        seed = f"{npc.get('id', 'unknown')}_{hobby}"
        variation = seeded_random(seed) * 0.2 - 0.1  # ±0.1 variation
        
        if trait_value + variation > threshold:
            hobbies.append(hobby)
    
    # Ensure at least 2 hobbies
    if len(hobbies) < 2:
        defaults = ["socializing", "relaxing", "drinking"]
        for d in defaults:
            if d not in hobbies:
                hobbies.append(d)
            if len(hobbies) >= 2:
                break
    
    # Limit to 5 hobbies max
    if len(hobbies) > 5:
        # Keep the most weighted ones
        scored = [(h, HOBBY_TRAITS.get(h, ("", 0, 1))[2]) for h in hobbies]
        scored.sort(key=lambda x: -x[1])
        hobbies = [h[0] for h in scored[:5]]
    
    return hobbies

# =============================================================================
# SCHEDULE SYSTEM - DIVERSE SCHEDULES FOR REALISTIC BEHAVIOR
# =============================================================================

SCHEDULES = {
    # =========================================================================
    # WORKER SCHEDULES (most common - 60% of population)
    # =========================================================================
    "worker": {  # Standard 9-5 worker
        "T01": {"activity": "sleeping", "location_type": "home"},      # 00:00-02:30
        "T02": {"activity": "sleeping", "location_type": "home"},      # 02:30-05:00
        "T03": {"activity": "waking", "location_type": "home"},        # 05:00-07:00
        "T04": {"activity": "working", "location_type": "workplace"},  # 07:00-10:00
        "T05": {"activity": "working", "location_type": "workplace"},  # 10:00-12:00
        "T06": {"activity": "working", "location_type": "workplace"},  # 12:00-14:00
        "T07": {"activity": "commuting", "location_type": "transit"},  # 14:00-17:00
        "T08": {"activity": "leisure", "location_type": "home"},       # 17:00-19:00
        "T09": {"activity": "relaxing", "location_type": "home"},      # 19:00-22:00
        "T10": {"activity": "sleeping", "location_type": "home"},      # 22:00-midnight
    },
    "office_worker": {  # Office hours with lunch break
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "commuting", "location_type": "transit"},
        "T04": {"activity": "working", "location_type": "workplace"},
        "T05": {"activity": "lunch", "location_type": "restaurant"},   # Lunch hour
        "T06": {"activity": "working", "location_type": "workplace"},
        "T07": {"activity": "commuting", "location_type": "transit"},
        "T08": {"activity": "socializing", "location_type": "bar"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "early_bird": {  # Early riser, early finish
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "waking", "location_type": "home"},        # Up at 3am
        "T03": {"activity": "working", "location_type": "workplace"},  # Work 5am
        "T04": {"activity": "working", "location_type": "workplace"},
        "T05": {"activity": "working", "location_type": "workplace"},
        "T06": {"activity": "commuting", "location_type": "transit"},  # Done at 2pm
        "T07": {"activity": "leisure", "location_type": "entertainment"},
        "T08": {"activity": "dinner", "location_type": "home"},
        "T09": {"activity": "sleeping", "location_type": "home"},      # Early bed
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    
    # =========================================================================
    # HOME-BASED SCHEDULES (20% of population)
    # =========================================================================
    "homebody": {  # Works from home / stays home a lot
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "waking", "location_type": "home"},
        "T04": {"activity": "working", "location_type": "home"},       # Remote work
        "T05": {"activity": "working", "location_type": "home"},
        "T06": {"activity": "lunch", "location_type": "home"},
        "T07": {"activity": "working", "location_type": "home"},
        "T08": {"activity": "leisure", "location_type": "home"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "parent": {  # Parent with kids - school runs
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "parenting", "location_type": "home"},     # Morning routine
        "T04": {"activity": "shopping", "location_type": "commercial"},
        "T05": {"activity": "chores", "location_type": "home"},
        "T06": {"activity": "cooking", "location_type": "home"},
        "T07": {"activity": "parenting", "location_type": "home"},     # Kids home
        "T08": {"activity": "dinner", "location_type": "home"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "retiree": {  # Retired, leisurely schedule
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "waking", "location_type": "home"},
        "T04": {"activity": "leisure", "location_type": "home"},
        "T05": {"activity": "walking", "location_type": "public"},     # Morning walk
        "T06": {"activity": "lunch", "location_type": "restaurant"},
        "T07": {"activity": "leisure", "location_type": "home"},
        "T08": {"activity": "socializing", "location_type": "bar"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    
    # =========================================================================
    # SERVICE/RETAIL SCHEDULES (10% of population)
    # =========================================================================
    "shopkeeper": {
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "opening", "location_type": "workplace"},
        "T04": {"activity": "working", "location_type": "workplace"},
        "T05": {"activity": "working", "location_type": "workplace"},
        "T06": {"activity": "working", "location_type": "workplace"},
        "T07": {"activity": "closing", "location_type": "workplace"},
        "T08": {"activity": "dinner", "location_type": "restaurant"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    
    # =========================================================================
    # NIGHT SHIFT SCHEDULES (8% of population)
    # =========================================================================
    "night_shift": {
        "T01": {"activity": "working", "location_type": "workplace"},
        "T02": {"activity": "working", "location_type": "workplace"},
        "T03": {"activity": "commuting", "location_type": "transit"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "sleeping", "location_type": "home"},
        "T07": {"activity": "waking", "location_type": "home"},
        "T08": {"activity": "leisure", "location_type": "entertainment"},
        "T09": {"activity": "commuting", "location_type": "transit"},
        "T10": {"activity": "working", "location_type": "workplace"},
    },
    "late_night": {  # Bar staff, entertainers
        "T01": {"activity": "working", "location_type": "workplace"},  # Closing bar
        "T02": {"activity": "relaxing", "location_type": "home"},
        "T03": {"activity": "sleeping", "location_type": "home"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "waking", "location_type": "home"},
        "T07": {"activity": "leisure", "location_type": "home"},
        "T08": {"activity": "commuting", "location_type": "transit"},
        "T09": {"activity": "working", "location_type": "workplace"},  # Bar opens
        "T10": {"activity": "working", "location_type": "workplace"},
    },
    "security_night": {
        "T01": {"activity": "patrol", "location_type": "public"},
        "T02": {"activity": "patrol", "location_type": "public"},
        "T03": {"activity": "shift_change", "location_type": "workplace"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "sleeping", "location_type": "home"},
        "T07": {"activity": "waking", "location_type": "home"},
        "T08": {"activity": "commuting", "location_type": "transit"},
        "T09": {"activity": "patrol", "location_type": "public"},
        "T10": {"activity": "patrol", "location_type": "public"},
    },
    
    # =========================================================================
    # EMERGENCY SERVICES (24/7 - always someone on duty)
    # =========================================================================
    "police_day": {  # Day shift 6am-6pm
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "waking", "location_type": "home"},
        "T03": {"activity": "patrol", "location_type": "street"},
        "T04": {"activity": "patrol", "location_type": "street"},
        "T05": {"activity": "patrol", "location_type": "street"},
        "T06": {"activity": "paperwork", "location_type": "workplace"},
        "T07": {"activity": "shift_change", "location_type": "workplace"},
        "T08": {"activity": "leisure", "location_type": "home"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "police_night": {  # Night shift 6pm-6am
        "T01": {"activity": "patrol", "location_type": "street"},
        "T02": {"activity": "patrol", "location_type": "street"},
        "T03": {"activity": "shift_change", "location_type": "workplace"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "sleeping", "location_type": "home"},
        "T07": {"activity": "waking", "location_type": "home"},
        "T08": {"activity": "commuting", "location_type": "transit"},
        "T09": {"activity": "patrol", "location_type": "street"},
        "T10": {"activity": "patrol", "location_type": "street"},
    },
    "ambulance_day": {  # EMT/Paramedic day shift
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "waking", "location_type": "home"},
        "T03": {"activity": "responding", "location_type": "street"},
        "T04": {"activity": "responding", "location_type": "street"},
        "T05": {"activity": "standby", "location_type": "workplace"},
        "T06": {"activity": "responding", "location_type": "street"},
        "T07": {"activity": "shift_change", "location_type": "workplace"},
        "T08": {"activity": "leisure", "location_type": "home"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "ambulance_night": {  # EMT/Paramedic night shift
        "T01": {"activity": "responding", "location_type": "street"},
        "T02": {"activity": "standby", "location_type": "workplace"},
        "T03": {"activity": "shift_change", "location_type": "workplace"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "sleeping", "location_type": "home"},
        "T07": {"activity": "waking", "location_type": "home"},
        "T08": {"activity": "commuting", "location_type": "transit"},
        "T09": {"activity": "responding", "location_type": "street"},
        "T10": {"activity": "responding", "location_type": "street"},
    },
    "clinic_doctor": {  # Hospital/Clinic medical staff
        "T01": {"activity": "on_call", "location_type": "workplace"},
        "T02": {"activity": "resting", "location_type": "workplace"},
        "T03": {"activity": "treating", "location_type": "workplace"},
        "T04": {"activity": "treating", "location_type": "workplace"},
        "T05": {"activity": "treating", "location_type": "workplace"},
        "T06": {"activity": "commuting", "location_type": "transit"},
        "T07": {"activity": "leisure", "location_type": "home"},
        "T08": {"activity": "relaxing", "location_type": "home"},
        "T09": {"activity": "sleeping", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    
    # =========================================================================
    # TRANSPORT & INFRASTRUCTURE (24/7 operations)
    # =========================================================================
    "transit_driver_day": {  # Bus/tram driver day shift
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "waking", "location_type": "home"},
        "T03": {"activity": "driving", "location_type": "transit"},
        "T04": {"activity": "driving", "location_type": "transit"},
        "T05": {"activity": "break", "location_type": "workplace"},
        "T06": {"activity": "driving", "location_type": "transit"},
        "T07": {"activity": "shift_end", "location_type": "workplace"},
        "T08": {"activity": "leisure", "location_type": "bar"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "transit_driver_night": {  # Bus/tram driver night shift
        "T01": {"activity": "driving", "location_type": "transit"},
        "T02": {"activity": "driving", "location_type": "transit"},
        "T03": {"activity": "shift_end", "location_type": "workplace"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "sleeping", "location_type": "home"},
        "T07": {"activity": "waking", "location_type": "home"},
        "T08": {"activity": "leisure", "location_type": "home"},
        "T09": {"activity": "commuting", "location_type": "transit"},
        "T10": {"activity": "driving", "location_type": "transit"},
    },
    "sanitation": {  # Garbage collection, street cleaning (early morning)
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "waking", "location_type": "home"},
        "T03": {"activity": "collecting", "location_type": "street"},
        "T04": {"activity": "collecting", "location_type": "street"},
        "T05": {"activity": "collecting", "location_type": "street"},
        "T06": {"activity": "returning", "location_type": "workplace"},
        "T07": {"activity": "leisure", "location_type": "home"},
        "T08": {"activity": "dinner", "location_type": "home"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "infrastructure_night": {  # Road work, repairs (night to avoid traffic)
        "T01": {"activity": "repairing", "location_type": "street"},
        "T02": {"activity": "repairing", "location_type": "street"},
        "T03": {"activity": "shift_end", "location_type": "workplace"},
        "T04": {"activity": "sleeping", "location_type": "home"},
        "T05": {"activity": "sleeping", "location_type": "home"},
        "T06": {"activity": "sleeping", "location_type": "home"},
        "T07": {"activity": "sleeping", "location_type": "home"},
        "T08": {"activity": "waking", "location_type": "home"},
        "T09": {"activity": "commuting", "location_type": "transit"},
        "T10": {"activity": "repairing", "location_type": "street"},
    },
    
    # =========================================================================
    # SPECIAL SCHEDULES (2% of population)
    # =========================================================================
    "resistance_fighter": {
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "training", "location_type": "hideout"},
        "T03": {"activity": "intel", "location_type": "public"},
        "T04": {"activity": "meeting", "location_type": "hideout"},
        "T05": {"activity": "mission", "location_type": "varies"},
        "T06": {"activity": "mission", "location_type": "varies"},
        "T07": {"activity": "returning", "location_type": "transit"},
        "T08": {"activity": "socializing", "location_type": "bar"},
        "T09": {"activity": "personal", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "temple_guard": {
        "T01": {"activity": "patrol", "location_type": "public"},
        "T02": {"activity": "patrol", "location_type": "public"},
        "T03": {"activity": "shift_change", "location_type": "workplace"},
        "T04": {"activity": "patrol", "location_type": "public"},
        "T05": {"activity": "patrol", "location_type": "public"},
        "T06": {"activity": "shift_change", "location_type": "workplace"},
        "T07": {"activity": "patrol", "location_type": "public"},
        "T08": {"activity": "patrol", "location_type": "public"},
        "T09": {"activity": "off_duty", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "fitness": {  # Athletes, trainers
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "exercising", "location_type": "public"},  # Early workout
        "T03": {"activity": "training", "location_type": "recreation"},
        "T04": {"activity": "working", "location_type": "workplace"},
        "T05": {"activity": "lunch", "location_type": "restaurant"},
        "T06": {"activity": "commuting", "location_type": "transit"},
        "T07": {"activity": "exercising", "location_type": "public"},  # Evening gym
        "T08": {"activity": "relaxing", "location_type": "home"},
        "T09": {"activity": "sleeping", "location_type": "home"},      # Early bed
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "student": {  # Students - classes and studying
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "waking", "location_type": "home"},
        "T04": {"activity": "studying", "location_type": "workplace"},  # Class
        "T05": {"activity": "studying", "location_type": "workplace"},
        "T06": {"activity": "lunch", "location_type": "restaurant"},
        "T07": {"activity": "studying", "location_type": "home"},
        "T08": {"activity": "socializing", "location_type": "bar"},    # Party time
        "T09": {"activity": "socializing", "location_type": "bar"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
    "freelancer": {  # Irregular schedule
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "sleeping", "location_type": "home"},      # Late riser
        "T04": {"activity": "waking", "location_type": "home"},
        "T05": {"activity": "working", "location_type": "home"},
        "T06": {"activity": "working", "location_type": "home"},
        "T07": {"activity": "working", "location_type": "home"},
        "T08": {"activity": "leisure", "location_type": "entertainment"},
        "T09": {"activity": "socializing", "location_type": "bar"},
        "T10": {"activity": "working", "location_type": "home"},       # Night owl
    },
    "unemployed": {  # Looking for work, irregular
        "T01": {"activity": "sleeping", "location_type": "home"},
        "T02": {"activity": "sleeping", "location_type": "home"},
        "T03": {"activity": "waking", "location_type": "home"},
        "T04": {"activity": "searching", "location_type": "commercial"},
        "T05": {"activity": "leisure", "location_type": "home"},
        "T06": {"activity": "leisure", "location_type": "public"},
        "T07": {"activity": "socializing", "location_type": "bar"},
        "T08": {"activity": "leisure", "location_type": "home"},
        "T09": {"activity": "relaxing", "location_type": "home"},
        "T10": {"activity": "sleeping", "location_type": "home"},
    },
}

def get_npc_state(npc: dict, tick: int) -> dict:
    """
    Calculate NPC state at a given tick.
    Deterministic based on NPC ID and tick.
    Now DYNAMIC: Uses hobbies and personality for variety!
    """
    # Map archetype to schedule type
    archetype = npc.get("archetype", "").lower()
    
    # Archetype-to-schedule mapping for variety
    ARCHETYPE_TO_SCHEDULE = {
        # Night workers
        "security guard": "security_night",
        "guard": "security_night",
        "security": "security_night",
        "night watchman": "security_night",
        "bouncer": "late_night",
        "bartender": "late_night",
        "club owner": "late_night",
        "entertainer": "late_night",
        "dealer": "late_night",
        "gambler": "late_night",
        # Industrial night shifts
        "factory worker": "night_shift",
        "dock worker": "night_shift",
        "technician": "night_shift",
        "maintenance": "night_shift",
        # Fitness types
        "athlete": "fitness",
        "trainer": "fitness",
        "courier": "fitness",
        # Resistance
        "resistance fighter": "resistance_fighter",
        "resistance leader": "resistance_fighter",
        "operative": "resistance_fighter",
        # Temple
        "temple guard": "temple_guard",
        "inquisitor": "temple_guard",
        # Shopkeepers
        "merchant": "shopkeeper",
        "vendor": "shopkeeper",
        "shopkeeper": "shopkeeper",
        "clerk": "shopkeeper",
        # Emergency services
        "police": "police_day",
        "cop": "police_day",
        "officer": "police_day",
        "detective": "police_day",
        "enforcer": "police_night",
        "medic": "ambulance_day",
        "paramedic": "ambulance_day",
        "emt": "ambulance_night",
        "doctor": "clinic_doctor",
        "nurse": "clinic_doctor",
        "surgeon": "clinic_doctor",
        # Transport workers
        "driver": "transit_driver_day",
        "bus driver": "transit_driver_day",
        "tram operator": "transit_driver_day",
        "taxi": "transit_driver_night",
        "sanitation": "sanitation",
        "garbage collector": "sanitation",
        "street cleaner": "sanitation",
        "road worker": "infrastructure_night",
        "construction": "infrastructure_night",
        "repair tech": "infrastructure_night",
    }
    
    # Get schedule: explicit > archetype mapping > default  
    schedule_type = npc.get("schedule")
    if not schedule_type:
        # Try to match archetype keywords
        for keyword, sched in ARCHETYPE_TO_SCHEDULE.items():
            if keyword in archetype:
                schedule_type = sched
                break
        else:
            # Weighted random schedule assignment based on realistic population distribution
            # This creates variety: some at work, some home, some wandering
            schedule_weights = [
                ("worker", 0.25),           # 25% - Standard workers with workplace
                ("office_worker", 0.12),    # 12% - Office workers with lunch breaks
                ("homebody", 0.12),         # 12% - Work from home / stay home
                ("early_bird", 0.08),       # 8% - Early risers, early to bed
                ("parent", 0.06),           # 6%  - Stay-at-home parents
                ("retiree", 0.05),          # 5%  - Retired, leisurely
                ("student", 0.05),          # 5%  - Students
                ("freelancer", 0.05),       # 5%  - Irregular hours
                ("unemployed", 0.03),       # 3%  - Wandering, searching
                ("fitness", 0.03),          # 3%  - Athletes, trainers
                # 24/7 Services (16% total - ensures city is always alive)
                ("police_day", 0.02),       # 2%  - Police day shift
                ("police_night", 0.02),     # 2%  - Police night shift
                ("ambulance_day", 0.015),   # 1.5% - EMT day shift
                ("ambulance_night", 0.015), # 1.5% - EMT night shift
                ("transit_driver_day", 0.02),   # 2% - Transport day shift
                ("transit_driver_night", 0.02), # 2% - Transport night shift
                ("security_night", 0.03),   # 3%  - Security guards
                ("sanitation", 0.01),       # 1%  - Garbage/cleaning
                ("infrastructure_night", 0.01), # 1% - Road repairs
            ]
            
            # Use seeded random to pick schedule based on NPC ID (deterministic)
            r = seeded_random(f"{npc.get('id', '')}_schedule")
            cumulative = 0
            schedule_type = "worker"  # Default fallback
            for sched, weight in schedule_weights:
                cumulative += weight
                if r < cumulative:
                    schedule_type = sched
                    break
    
    schedule = SCHEDULES.get(schedule_type, SCHEDULES["worker"])
    
    time_period = get_time_period(tick)
    slot = schedule.get(time_period, {"activity": "idle", "location_type": "home"})
    
    activity = slot["activity"]
    location_type = slot["location_type"]
    day = tick // 240
    
    # =========================================================================
    # DYNAMIC LEISURE CHOICES (New!)
    # =========================================================================
    # If schedule says "leisure" or "socializing", pick a SPECIFIC activity
    # based on NPC's hobbies and personality
    
    if activity in ["leisure", "socializing", "personal", "off_duty"]:
        hobbies = npc.get("hobbies") or generate_hobbies(npc)
        
        # Check each hobby to see if NPC does it today (frequency-based)
        todays_activities = []
        for hobby in hobbies:
            freq = "weekly"  # default frequency
            if should_do_today(hobby, freq, npc["id"], day):
                todays_activities.append(hobby)
        
        # If nothing scheduled for today, pick from general leisure
        if not todays_activities:
            todays_activities = ["socializing", "relaxing", "drinking"]
        
        # Pick one activity for this specific time slot
        seed = f"{npc['id']}_{tick}_{activity}"
        activity = seeded_choice(todays_activities, seed)
    
    # =========================================================================
    # HOBBY-AWARE LOCATION SELECTION
    # =========================================================================
    # Load hobby_locations from building codec
    building_codec = load_json("world_codec_16_buildings.json")
    hobby_locations = building_codec.get("hobby_locations", {}) if building_codec else {}
    
    # Determine actual location based on activity
    if location_type == "home":
        location = npc.get("home", "B001")
    elif location_type == "workplace":
        location = npc.get("workplace", "B003")
    elif activity in hobby_locations:
        # Pick a building that supports this hobby!
        hobby_buildings = hobby_locations[activity].get("buildings", [])
        if hobby_buildings:
            seed = f"{npc['id']}_{tick}_location"
            location = seeded_choice(hobby_buildings, seed)
        else:
            location = npc.get("home", "B001")
    elif location_type in ["varies", "public", "entertainment", "bar"]:
        # General public place - pick from entertainment venues
        buildings = get_buildings()
        public_buildings = [b for b in buildings if b.get("type") in ["commercial", "entertainment", "bar", "recreation"]]
        if public_buildings:
            seed = f"{npc['id']}_{tick}_public"
            location = seeded_choice([b["id"] for b in public_buildings], seed)
        else:
            location = "B004"  # Default bar
    else:
        location = npc.get("workplace", npc.get("home", "B001"))
    
    # Mood based on activity (expanded)
    mood_map = {
        "sleeping": "peaceful",
        "working": "focused",
        "socializing": "relaxed",
        "mission": "alert",
        "patrol": "vigilant",
        "training": "determined",
        "leisure": "content",
        "gambling": "excited",
        "drinking": "merry",
        "exercising": "energized",
        "reading": "contemplative",
        "meditating": "serene",
        "bowling": "competitive",
        "dancing": "joyful",
        "fishing": "peaceful",
    }
    mood = mood_map.get(activity, "neutral")
    
    # Calculate needs state (deterministic decay based on tick)
    needs_state = calculate_needs(npc, tick)
    
    # =========================================================================
    # UTILITY AI — SCHEDULE OVERRIDES (Emergent Behavior)
    # =========================================================================
    # Config loaded from world_codec_26_utility_ai.json; scoring logic in Python.
    # All decisions are seeded-random for deterministic Arweave replay.
    _uai_codec = load_json("world_codec_26_utility_ai.json") or {}
    _uai_cfg = (_uai_codec.get("utility_ai") or {}).get("override_config", {})
    _uai_threshold = _uai_cfg.get("threshold_delta", 50)
    _uai_min_score = _uai_cfg.get("minimum_score", 60)
    _uai_top_n = _uai_cfg.get("top_n_candidates", 3)
    _uai_excluded = (_uai_codec.get("utility_ai") or {}).get("excluded_from_override", ["sleeping", "resting"])
    override_reason = None
    hour = (tick % 240) // 10  # 0-23 hour of day (matches get_tick_state)
    
    # Don't override excluded activities (e.g. sleeping)
    if activity not in _uai_excluded:
        energy_val = needs_state.get("energy", 0.8)
        hunger_val = needs_state.get("hunger", 0.8)
        social_val = needs_state.get("social", 0.8)
        safety_val = needs_state.get("safety", 0.8)
        entertainment_val = needs_state.get("entertainment", 0.8)
        
        # Personality: read from personality_vector (generated NPCs) or personality (founding)
        # Falls back to OCEAN derivation if neither has the field
        pv = npc.get("personality_vector", {})
        personality = npc.get("personality", {})
        big_five = personality.get("big_five", {})
        
        aggression = pv.get("aggression", personality.get("aggression",
            1.0 - big_five.get("A", personality.get("agreeableness", 0.5))))  # Low agreeableness = high aggression
        sociability = pv.get("sociability", personality.get("sociability",
            big_five.get("E", personality.get("extraversion", 0.5))))  # Extraversion = sociability
        ambition = personality.get("ambition",
            big_five.get("C", personality.get("conscientiousness", 0.5)))  # Conscientiousness ≈ ambition
        
        # Score all possible actions (utility = how badly NPC wants to do this)
        # Higher score = stronger urge. We use the 0-1 needs (inverted: low need = high urgency)
        utility_scores = {
            "eat":              max(0, (1.0 - hunger_val) * 200),   # 0→0, 0.1→180, 0.5→100
            "sleep":            max(0, (1.0 - energy_val) * 200),
            "socialize":        max(0, (1.0 - social_val) * 150 * sociability),
            "seek_entertainment": max(0, (1.0 - entertainment_val) * 120),
            "flee":             100 if safety_val < 0.2 and aggression < 0.5 else 0,
            "fight":            50 if safety_val < 0.3 and aggression > 0.6 else 0,
            "hide":             80 if safety_val < 0.15 and aggression < 0.4 else 0,
            "trade":            20 if npc.get("archetype", "") in ["trader", "merchant", "vendor", "shopkeeper"] else 5,
            "patrol":           25 if npc.get("archetype", "") in ["guard", "enforcer", "military", "security"] else 0,
            "scheme":           15 * ambition if ambition > 0.7 else 0,
            "seek_medical":     40 if sum(1 for v in needs_state.values() if v < 0.2) >= 3 else 0,
            "work":             30 if 8 <= hour <= 18 else 5,  # Business hours preference
            "wander":           10,  # Baseline—always slightly attractive
            "visit_friend":     max(0, (1.0 - social_val) * 80 * sociability),
        }
        
        # Map schedule activity → utility key (loaded from codec)
        _uai_schedule_map = (_uai_codec.get("utility_ai") or {}).get("schedule_activity_map", {})
        # Remove _desc key if present
        schedule_activity_map = {k: v for k, v in _uai_schedule_map.items() if k != "_desc"} if _uai_schedule_map else {
            "working": "work", "training": "work", "studying": "work",
            "serving": "work", "patrol_or_sleep": "patrol", "readings": "work",
            "intelligence_gathering": "work", "mission": "work", "meditation": "work",
            "socializing": "socialize", "commuting": "wander", "eating": "eat",
            "sleeping": "sleep", "resting": "sleep", "leisure": "seek_entertainment",
            "peak_hours": "work", "returning_home": "wander",
        }
        scheduled_utility_key = schedule_activity_map.get(activity, "work")
        scheduled_score = utility_scores.get(scheduled_utility_key, 20)
        
        # Find top-3 actions by utility (deterministic weighted selection)
        sorted_actions = sorted(utility_scores.items(), key=lambda x: x[1], reverse=True)
        top_n = sorted_actions[:_uai_top_n]
        total_utility = sum(s for _, s in top_n)
        
        best_action = top_n[0][0]
        best_score = top_n[0][1]
        
        # Override only if best action scores SIGNIFICANTLY higher than schedule
        # (threshold + min score loaded from codec)
        if best_score > scheduled_score + _uai_threshold and best_score > _uai_min_score:
            # Weighted random from top N for variety (deterministic)
            if total_utility > 0:
                roll = int(hashlib.md5(f"{npc.get('id', '')}_{tick}_utility".encode()).hexdigest(), 16) % int(total_utility + 1)
                cumulative = 0
                chosen_action = best_action
                for act, score in top_n:
                    cumulative += score
                    if roll <= cumulative:
                        chosen_action = act
                        break
            else:
                chosen_action = best_action
            
            # Map chosen action to activity/location/mood/reason
            buildings = get_buildings()
            
            if chosen_action == "eat":
                activity = "eating"
                food_buildings = [b for b in buildings if b.get("type") in ["restaurant", "food", "commercial"]]
                location = seeded_choice([b["id"] for b in food_buildings], f"{npc['id']}_{tick}_food") if food_buildings else npc.get("home", "B001")
                location_type = "restaurant"
                mood = "hungry"
                override_reason = f"hungry (utility: {int(best_score)}) — went to find food"
            
            elif chosen_action == "sleep":
                activity = "resting"
                location = npc.get("home", "B001")
                location_type = "home"
                mood = "exhausted"
                override_reason = f"exhausted (utility: {int(best_score)}) — went home to rest"
            
            elif chosen_action == "socialize" or chosen_action == "visit_friend":
                activity = "socializing"
                social_buildings = [b for b in buildings if b.get("type") in ["bar", "restaurant", "commercial", "entertainment"]]
                location = seeded_choice([b["id"] for b in social_buildings], f"{npc['id']}_{tick}_social") if social_buildings else npc.get("home", "B001")
                location_type = "social"
                mood = "sociable"
                override_reason = f"lonely (utility: {int(best_score)}) — went to find company"
            
            elif chosen_action == "seek_entertainment":
                activity = "leisure"
                ent_buildings = [b for b in buildings if b.get("type") in ["entertainment", "bar", "park"]]
                location = seeded_choice([b["id"] for b in ent_buildings], f"{npc['id']}_{tick}_ent") if ent_buildings else npc.get("home", "B001")
                location_type = "entertainment"
                mood = "restless"
                override_reason = f"restless (utility: {int(best_score)}) — went to unwind"
            
            elif chosen_action == "flee":
                activity = "fleeing"
                location = npc.get("home", "B001")
                location_type = "home"
                mood = "terrified"
                override_reason = f"danger sensed (utility: {int(best_score)}) — fleeing to safety"
            
            elif chosen_action == "fight":
                activity = "confrontation"
                mood = "aggressive"
                override_reason = f"cornered (utility: {int(best_score)}) — standing ground"
            
            elif chosen_action == "hide":
                activity = "hiding"
                location = npc.get("home", "B001")
                location_type = "home"
                mood = "anxious"
                override_reason = f"feeling unsafe (utility: {int(best_score)}) — staying hidden"
            
            elif chosen_action == "seek_medical":
                activity = "clinic_visit"
                clinics = [b for b in buildings if b.get("type") in ["clinic", "medical", "hospital"]]
                location = seeded_choice([b["id"] for b in clinics], f"{npc['id']}_{tick}_clinic") if clinics else npc.get("home", "B001")
                location_type = "medical"
                mood = "unwell"
                override_reason = f"unwell (utility: {int(best_score)}) — visiting clinic"
            
            elif chosen_action == "scheme":
                activity = "scheming"
                mood = "calculating"
                override_reason = f"ambitious (utility: {int(best_score)}) — plotting next move"
            
            elif chosen_action == "patrol":
                activity = "patrolling"
                mood = "alert"
                override_reason = f"duty calls (utility: {int(best_score)}) — on patrol"
            
            elif chosen_action == "trade":
                activity = "trading"
                shops = [b for b in buildings if b.get("type") in ["commercial", "shop", "market"]]
                location = seeded_choice([b["id"] for b in shops], f"{npc['id']}_{tick}_trade") if shops else npc.get("home", "B001")
                location_type = "commercial"
                mood = "focused"
                override_reason = f"trade opportunity (utility: {int(best_score)}) — doing business"
            
            elif chosen_action == "wander":
                activity = "wandering"
                mood = "contemplative"
                override_reason = f"restless (utility: {int(best_score)}) — wandering the city"
    
    return {
        "npc_id": npc["id"],
        "name": npc["name"],
        "tick": tick,
        "time_period": time_period,
        "activity": activity,
        "location": location,
        "location_type": location_type,
        "mood": mood,
        "faction": npc.get("faction", "civilian"),
        "archetype": npc.get("archetype", "resident"),
        # New enriched data
        "age": npc.get("age"),
        "family": npc.get("family"),
        "appearance": npc.get("appearance"),
        "needs": needs_state,
        "schedule_override": override_reason,  # None if following normal schedule
    }


# =============================================================================
# API ENDPOINTS
# =============================================================================

@app.route("/")
def index():
    """API documentation."""
    return jsonify({
        "name": "AO World Engine - NPC Simulation API",
        "version": "1.0.0",
        "endpoints": {
            "GET /api/npcs": "List all NPCs (supports ?limit, ?offset, ?faction, ?archetype)",
            "GET /api/npcs/<id>": "Get single NPC details",
            "GET /api/npcs/<id>/state?tick=N": "Get NPC state at tick N",
            "GET /api/npcs/at/<location>?tick=N": "Get all NPCs at location at tick",
            "GET /api/buildings": "List all buildings",
            "GET /api/buildings/<id>": "Get building details",
            "GET /api/simulation/tick?tick=N": "Run simulation for tick N",
            "GET /api/simulation/time?tick=N": "Get time info for tick",
            "GET /api/transport": "Get transportation system",
            "GET /api/stats": "Get simulation statistics",
        },
        "data_source": "local (can be switched to Arweave)",
        "total_npcs": len(get_npcs()),
        "total_buildings": len(get_buildings()),
    })


@app.route("/api/npcs")
def list_npcs():
    """List NPCs with optional filtering."""
    npcs = get_npcs()
    
    # Filters
    faction = request.args.get("faction")
    archetype = request.args.get("archetype")
    schedule = request.args.get("schedule")
    block = request.args.get("block")
    
    if faction:
        npcs = [n for n in npcs if n.get("faction") == faction]
    if archetype:
        npcs = [n for n in npcs if n.get("archetype") == archetype]
    if schedule:
        npcs = [n for n in npcs if n.get("schedule") == schedule]
    if block:
        npcs = [n for n in npcs if str(n.get("block")) == block]
    
    # Pagination - allow up to 1000 NPCs for full simulation
    limit = query_int("limit", 50, lo=1, hi=1000)
    offset = query_int("offset", 0, lo=0)
    
    total = len(npcs)
    npcs = npcs[offset:offset + limit]
    
    return jsonify({
        "npcs": npcs,
        "total": total,
        "limit": limit,
        "offset": offset,
    })


@app.route("/api/npcs/all")
def list_all_npcs():
    """
    Get all NPCs with full profiles (from chunked data).
    Returns 800 NPCs with physical descriptions, alignment, etc.
    """
    limit = query_int("limit", 800, lo=1, hi=10000)
    npcs = get_npcs_from_chunks(max_npcs=limit)
    
    return jsonify({
        "npcs": npcs,
        "total": len(npcs),
        "schema": "full_profile",
        "version": "2.0.0"
    })


@app.route("/api/npcs/<npc_id>")
def get_npc(npc_id):
    """Get single NPC by ID."""
    npcs = get_npcs()
    npc = next((n for n in npcs if n["id"] == npc_id), None)
    
    if not npc:
        return jsonify({"error": f"NPC {npc_id} not found"}), 404
    
    return jsonify(npc)


@app.route("/api/npcs/<npc_id>/state")
def get_npc_state_endpoint(npc_id):
    """Get NPC state at a specific tick."""
    npcs = get_npcs()
    npc = next((n for n in npcs if n["id"] == npc_id), None)
    
    if not npc:
        return jsonify({"error": f"NPC {npc_id} not found"}), 404
    
    tick = query_int("tick", 100, lo=0)
    state = get_npc_state(npc, tick)
    state["npc"] = npc  # Include full NPC data
    
    return jsonify(state)


@app.route("/api/npcs/at/<location>")
def get_npcs_at_location(location):
    """Get all NPCs at a specific location at a tick."""
    tick = query_int("tick", 100, lo=0)
    npcs = get_npcs()
    
    at_location = []
    for npc in npcs:
        state = get_npc_state(npc, tick)
        if state["location"] == location:
            at_location.append(state)
    
    return jsonify({
        "location": location,
        "tick": tick,
        "time": get_time_info(tick),
        "count": len(at_location),
        "npcs": at_location,
    })


@app.route("/api/buildings")
def list_buildings():
    """List all buildings."""
    buildings = get_buildings()
    return jsonify({
        "buildings": buildings,
        "total": len(buildings)
    })


@app.route("/api/buildings/<building_id>")
def get_building(building_id):
    """Get single building by ID."""
    buildings = get_buildings()
    building = next((b for b in buildings if b["id"] == building_id), None)
    
    if not building:
        return jsonify({"error": f"Building {building_id} not found"}), 404
    
    # Include NPCs that live/work here
    npcs = get_npcs()
    residents = [n["id"] for n in npcs if n.get("home") == building_id]
    workers = [n["id"] for n in npcs if n.get("workplace") == building_id]
    
    building["residents"] = residents[:20]  # First 20
    building["residents_total"] = len(residents)
    building["workers"] = workers[:20]
    building["workers_total"] = len(workers)
    
    return jsonify(building)


@app.route("/api/simulation/tick")
def simulation_tick():
    """
    Run simulation for a specific tick.
    Returns all NPC states and events.
    Add ?full=true to get all NPC states (slower).
    """
    tick = query_int("tick", 100, lo=0)
    full = request.args.get("full", "false").lower() == "true"
    npcs = get_npcs()
    
    # Calculate all NPC states
    states = []
    location_counts = {}
    activity_counts = {}
    
    for npc in npcs:
        state = get_npc_state(npc, tick)
        states.append(state)
        
        loc = state["location"]
        location_counts[loc] = location_counts.get(loc, 0) + 1
        
        act = state["activity"]
        activity_counts[act] = activity_counts.get(act, 0) + 1
    
    # Generate random events (deterministic)
    events = generate_events(tick, location_counts)
    
    # Return full or truncated states based on param
    if full:
        npc_states = states
        truncated = False
    else:
        npc_states = states[:100] if len(states) > 100 else states
        truncated = len(states) > 100
    
    return jsonify({
        "tick": tick,
        "time": get_time_info(tick),
        "npc_count": len(states),
        "location_summary": location_counts,
        "activity_summary": activity_counts,
        "events": events,
        "npc_states": npc_states,
        "npc_states_truncated": truncated,
    })


# =============================================================================
# NEWS GENERATION
# =============================================================================

# News outlet definitions with biases
NEWS_OUTLETS = {
    "temple_herald": {
        "id": "NO01",
        "name": "Temple Herald",
        "bias": "pro_temple",
        "censored": True,
        "tone": "authoritative"
    },
    "chrome_wire": {
        "id": "NO02",
        "name": "Chrome Wire",
        "bias": "pro_business",
        "censored": False,
        "tone": "professional"
    },
    "neon_underground": {
        "id": "NO03",
        "name": "Neon Underground",
        "bias": "anti_authority",
        "censored": False,
        "tone": "gritty"
    },
    "undercity_voice": {
        "id": "NO04",
        "name": "The Undercity Voice",
        "bias": "pro_cyborg",
        "hidden": True,
        "tone": "revolutionary"
    }
}

# Article templates by type
NEWS_TEMPLATES = {
    "robbery": {
        "headlines": [
            "Break-in at {location}: {value} GEP Stolen",
            "{district} Residents Report Theft Wave",
            "Security Breach at {location} Leaves Merchants Shaken"
        ],
        "bodies": {
            "neutral": "Authorities report a break-in at {location} in the {district} district. Approximately {value} GEP worth of goods were stolen. Temple Guard forces are investigating.",
            "pro_temple": "Swift action by Temple security forces prevented a major theft at {location}. Citizens are reminded that the Temple protects all.",
            "anti_authority": "Another robbery rocks {location}, and once again Temple security arrives too late. 'They only protect the Spire,' said one witness."
        }
    },
    "hacking": {
        "headlines": [
            "Cyberattack Targets {location} Systems",
            "Hacker Breach at {location}: Data Exposed",
            "Digital Intrusion Rocks {district} Infrastructure"
        ],
        "bodies": {
            "neutral": "A cyberattack targeting {location} systems was detected. Technical teams are assessing the damage.",
            "pro_temple": "An attempted cyber-intrusion against {location} was quickly neutralized by Temple cybersecurity protocols.",
            "anti_authority": "Sources confirm that {location} was breached. Data exposure is likely significant. As usual, official statements downplay the severity."
        }
    },
    "police": {
        "headlines": [
            "Temple Guard Conducts Raid in {district}",
            "Inquisitors Apprehend Suspect in {district}",
            "Police Chase Through {district} Streets"
        ],
        "bodies": {
            "neutral": "Temple Guard units conducted an operation in {district} today. Officials cite ongoing investigations.",
            "pro_temple": "In a decisive action against criminal elements, Temple Inquisitors swept through {district}, apprehending suspects linked to illegal activities.",
            "anti_authority": "Witnesses describe a violent crackdown in {district} as Temple forces stormed buildings. The Cyborg Justice Society is demanding an investigation."
        }
    },
    "cyborg_attack": {
        "headlines": [
            "Cyborg Resident Attacked in {district}",
            "Tensions Rise as Synthetic Citizen Assaulted",
            "Cyborg Justice Society Condemns {district} Incident"
        ],
        "bodies": {
            "neutral": "An incident involving a synthetic citizen occurred in {district}. Details remain unclear.",
            "pro_temple": "An altercation in {district} involving a synthetic individual has been resolved. Authorities remind all residents that proper identification protocols apply equally.",
            "anti_authority": "BREAKING: Another brutal attack on a cyborg citizen in {district}. The victim was set upon by humans. Temple Guards arrived but made NO ARRESTS. These attacks are epidemic and the Temple does NOTHING."
        }
    },
    "fire": {
        "headlines": [
            "Blaze Engulfs {location} Building",
            "Fire Crews Battle {district} Inferno",
            "Emergency Response to {district} Fire"
        ],
        "bodies": {
            "neutral": "Fire crews responded to a blaze at {location} in {district} district. The fire has been contained.",
            "pro_temple": "Thanks to rapid response by Temple emergency services, a fire at {location} was quickly contained. No casualties reported.",
            "anti_authority": "Fire ravaged {location} overnight. Residents report waiting ages for emergency response. Infrastructure in {district} continues to deteriorate while Temple resources flow upward."
        }
    },
    "market": {
        "headlines": [
            "{district} Market Sees Price Surge",
            "Trade Disruption Affects {district} Vendors",
            "Economic Tensions in {district} District"
        ],
        "bodies": {
            "neutral": "Market analysts report price fluctuations in {district}. Merchants are adjusting to changes.",
            "pro_temple": "The Temple's economic stability measures continue to benefit {district} residents. Markets remain orderly.",
            "anti_authority": "Another day, another price hike in {district}. While corporations profit, working families struggle. The gap between Spire and Undercity widens."
        }
    }
}


def generate_news_article(event_type: str, tick: int, outlet_key: str, **kwargs) -> dict:
    """Generate a procedural news article."""
    outlet = NEWS_OUTLETS.get(outlet_key, NEWS_OUTLETS["neon_underground"])
    templates = NEWS_TEMPLATES.get(event_type, NEWS_TEMPLATES["market"])
    
    # Pick headline deterministically
    headline_idx = hash(f"{event_type}_{tick}") % len(templates["headlines"])
    headline_template = templates["headlines"][headline_idx]
    
    # Format with provided kwargs
    district = kwargs.get("district", "the district")
    location = kwargs.get("location", "an undisclosed location")
    value = kwargs.get("value", random.randint(100, 5000))
    
    headline = headline_template.format(
        district=district.replace("_", " ").title(),
        location=location,
        value=value
    )
    
    # Get body based on outlet bias
    bias = outlet.get("bias", "neutral")
    if bias == "pro_temple":
        body_key = "pro_temple"
    elif bias in ["anti_authority", "pro_cyborg"]:
        body_key = "anti_authority"
    else:
        body_key = "neutral"
    
    body_template = templates["bodies"].get(body_key, templates["bodies"]["neutral"])
    body = body_template.format(
        district=district.replace("_", " ").title(),
        location=location,
        value=value
    )
    
    # Apply censorship for Temple Herald
    if outlet.get("censored"):
        censorship = {
            "brutal": "",
            "violence": "disturbance",
            "attack": "incident",
            "NO ARRESTS": "investigation ongoing",
            "does NOTHING": "is investigating"
        }
        for term, replacement in censorship.items():
            headline = headline.replace(term, replacement)
            body = body.replace(term, replacement)
    
    time_info = get_time_info(tick)
    
    return {
        "id": f"NEWS_{tick}_{outlet['id']}_{event_type[:3].upper()}",
        "tick": tick,
        "day": time_info["day"],
        "time": f"{time_info['hour']:02d}:{time_info['minute']:02d}",
        "outlet": outlet["name"],
        "outlet_id": outlet["id"],
        "headline": headline,
        "body": body,
        "event_type": event_type,
        "district": district,
        "bias": bias
    }


@app.route("/api/news")
def get_news():
    """
    Get procedural news for a given tick.
    
    Query params:
    - tick: simulation tick (default: 100)
    - outlet: filter by outlet (temple_herald, chrome_wire, neon_underground, undercity_voice)
    - count: number of articles (default: 10, max: 50)
    """
    tick = query_int("tick", 100, lo=0)
    outlet_filter = request.args.get("outlet")
    count = query_int("count", 10, lo=1, hi=50)
    
    articles = []
    
    # Generate news based on tick-seeded events
    event_types = ["robbery", "hacking", "police", "cyborg_attack", "fire", "market"]
    districts = ["undercity", "market_district", "temple_district", "hab_blocks", "industrial_ring"]
    locations = ["Market Hall", "Rusty Anchor", "Jade Tower", "Hab Block 7", "AutoFab Plant", "Drone Depot"]
    
    outlets_to_use = list(NEWS_OUTLETS.keys())
    if outlet_filter and outlet_filter in NEWS_OUTLETS:
        outlets_to_use = [outlet_filter]
    
    for i in range(count):
        # Deterministic selection based on tick
        seed = f"news_{tick}_{i}"
        event_idx = hash(seed) % len(event_types)
        district_idx = hash(f"{seed}_d") % len(districts)
        location_idx = hash(f"{seed}_l") % len(locations)
        outlet_idx = hash(f"{seed}_o") % len(outlets_to_use)
        
        event_type = event_types[event_idx]
        district = districts[district_idx]
        location = locations[location_idx]
        outlet_key = outlets_to_use[outlet_idx]
        
        # Undercity Voice only covers cyborg-related news
        if outlet_key == "undercity_voice" and event_type != "cyborg_attack":
            event_type = "cyborg_attack"
        
        article = generate_news_article(
            event_type,
            tick - i,  # Spread across recent ticks
            outlet_key,
            district=district,
            location=location,
            value=100 + (hash(f"{seed}_v") % 4900)
        )
        articles.append(article)
    
    return jsonify({
        "tick": tick,
        "time": get_time_info(tick),
        "articles": articles,
        "outlets": list(NEWS_OUTLETS.keys()),
        "count": len(articles)
    })


@app.route("/api/news/headlines")
def get_headlines():
    """Get latest headlines only."""
    tick = query_int("tick", 100, lo=0)
    count = query_int("count", 5, lo=1, hi=20)
    
    headlines = []
    for i in range(count):
        seed = f"headline_{tick}_{i}"
        event_types = ["robbery", "hacking", "police", "cyborg_attack", "fire", "market"]
        event_type = event_types[hash(seed) % len(event_types)]
        outlet_key = list(NEWS_OUTLETS.keys())[hash(f"{seed}_o") % 4]
        
        article = generate_news_article(event_type, tick - i, outlet_key, district="undercity")
        headlines.append({
            "headline": article["headline"],
            "outlet": article["outlet"],
            "time": article["time"]
        })
    
    return jsonify({
        "tick": tick,
        "headlines": headlines
    })


def generate_events(tick: int, location_counts: dict) -> list:
    """Generate deterministic events based on tick with proper fields for Monitor UI."""
    events = []
    time_info = get_time_info(tick)
    hour = time_info["hour"]
    day = time_info["day"]
    weather = time_info.get("weather", "clear")

    # NPC action events — these happen frequently
    npc_action_templates = [
        {"type": "patrol", "label": "Temple Guard Patrol", "icon": "🛡️", "severity": "low",
         "description": "Temple guards sweep through {district}, checking identifications",
         "districts": ["Temple Quarter", "Neon District"]},
        {"type": "training", "label": "Combat Training", "icon": "⚔️", "severity": "low",
         "description": "{npc} runs combat drills at {location}",
         "districts": ["Iron District", "Undercity"]},
        {"type": "trade", "label": "Black Market Exchange", "icon": "💰", "severity": "medium",
         "description": "Contraband changes hands in the shadows of {location}",
         "districts": ["Undercity", "Harbor District"]},
        {"type": "social", "label": "Social Gathering", "icon": "🍻", "severity": "low",
         "description": "Citizens gather at {location} to share rumors and drink",
         "districts": ["Neon District", "Old Quarter"]},
        {"type": "hacking", "label": "Data Breach Attempt", "icon": "💻", "severity": "high",
         "description": "Unauthorized access detected on {district} subnet",
         "districts": ["Data Spine", "Neon Heights"]},
        {"type": "prayer", "label": "Temple Ceremony", "icon": "🕯️", "severity": "low",
         "description": "Digital monks perform evening rites at Aether Temple",
         "districts": ["Temple Quarter"]},
        {"type": "smuggling", "label": "Cargo Movement", "icon": "📦", "severity": "medium",
         "description": "Unmarked crates being moved through {district} loading docks",
         "districts": ["Harbor District", "Undercity"]},
        {"type": "street_art", "label": "New Street Art", "icon": "🎨", "severity": "low",
         "description": "Fresh resistance graffiti appears on {district} walls",
         "districts": ["Old Quarter", "Undercity"]},
    ]

    # World events — less frequent
    world_event_templates = [
        {"type": "power_flicker", "label": "Power Fluctuation", "icon": "⚡", "severity": "medium",
         "description": "Grid instability detected in {district} sector"},
        {"type": "weather_shift", "label": f"Weather: {weather.capitalize()}", "icon": "🌧️", "severity": "low",
         "description": f"Atmospheric conditions shift to {weather} across the city"},
        {"type": "market_shift", "label": "Market Price Shift", "icon": "📊", "severity": "medium",
         "description": "Cybernetic implant prices fluctuate in the Iron Market"},
        {"type": "ai_anomaly", "label": "AI Anomaly Detected", "icon": "🤖", "severity": "high",
         "description": "Unusual AI activity in the Data Spine neural network"},
    ]

    # Named NPCs for event involvement
    npc_names = ["Charlie", "Felix", "Zero Chen", "Pixel", "Kai Vance", "Nova Chen",
                 "Orion Thane", "Aiche", "Sister Mira", "Mama Indira", "Cipher", "Selene Voss"]
    locations = ["Cascade Lounge", "Grid Hub", "Market Square", "Charlie's Office",
                 "Free Clinic", "The Depths", "Aether Temple", "Central Station",
                 "Iron Market", "Harbor Docks", "Data Spine Core", "Ghost Sector"]
    districts = ["Neon District", "Temple Quarter", "Undercity", "Iron District",
                 "Harbor District", "Old Quarter", "Data Spine", "Neon Heights"]

    # Generate 3-6 NPC action events per tick (deterministic)
    for i, template in enumerate(npc_action_templates):
        seed = f"{template['type']}_{tick}_{i}"
        h = int(hashlib.md5(seed.encode()).hexdigest(), 16)
        # Higher probability: ~40-60% chance per template
        if (h % 100) < 50:
            district = seeded_choice(template["districts"], seed + "_d")
            location = seeded_choice(locations, seed + "_l")
            npc = seeded_choice(npc_names, seed + "_n")
            npc2 = seeded_choice([n for n in npc_names if n != npc], seed + "_n2")
            events.append({
                "type": template["type"],
                "label": template["label"],
                "icon": template["icon"],
                "severity": template["severity"],
                "description": template["description"].format(
                    district=district, location=location, npc=npc),
                "source": "simulation",
                "tick": tick,
                "day": day,
                "location_name": location,
                "district": district,
                "involved_npcs": [npc, npc2],
            })

    # Generate 1-2 world events (less frequent, ~20-30% chance each)
    for i, template in enumerate(world_event_templates):
        seed = f"world_{template['type']}_{tick}_{i}"
        h = int(hashlib.md5(seed.encode()).hexdigest(), 16)
        if (h % 100) < 25:
            district = seeded_choice(districts, seed + "_d")
            events.append({
                "type": template["type"],
                "label": template["label"],
                "icon": template["icon"],
                "severity": template["severity"],
                "description": template["description"].format(district=district),
                "source": "simulation",
                "tick": tick,
                "day": day,
                "location_name": seeded_choice(locations, seed + "_l"),
                "district": district,
                "involved_npcs": [],
            })

    # Time-based events
    if hour == 6:
        events.append({
            "type": "dawn", "label": "Dawn Breaks", "icon": "🌅", "severity": "low",
            "description": "Pale light filters through the smog — another day begins in RE:ECHO City",
            "source": "simulation", "tick": tick, "day": day,
            "location_name": "Skyline", "district": "City-wide", "involved_npcs": [],
        })
    elif hour == 22:
        events.append({
            "type": "curfew", "label": "Curfew Warning", "icon": "🔔", "severity": "medium",
            "description": "Temple Guard broadcasts curfew reminder across all districts",
            "source": "simulation", "tick": tick, "day": day,
            "location_name": "All Districts", "district": "City-wide", "involved_npcs": [],
        })

    return events


@app.route("/api/simulation/time")
def get_time():
    """Get time info for a tick."""
    tick = query_int("tick", 100, lo=0)
    return jsonify(get_time_info(tick))


@app.route("/api/traffic")
def get_traffic():
    """
    Get traffic and street activity for a tick.
    Returns vehicles, public transport, emergency services active at this time.
    """
    tick = query_int("tick", 100, lo=0)
    time_info = get_time_info(tick)
    time_period = time_info["period"]
    hour = time_info["hour"]
    
    # Traffic density by time period (0.0-1.0)
    TRAFFIC_DENSITY = {
        "T01": 0.05,  # 00:00-02:30 - Dead of night
        "T02": 0.03,  # 02:30-05:00 - Absolute minimum
        "T03": 0.35,  # 05:00-07:00 - Early commute
        "T04": 0.80,  # 07:00-10:00 - Morning rush
        "T05": 0.50,  # 10:00-12:00 - Mid-morning
        "T06": 0.65,  # 12:00-14:00 - Lunch movement
        "T07": 0.85,  # 14:00-17:00 - Evening rush peak
        "T08": 0.55,  # 17:00-19:00 - Post-work
        "T09": 0.25,  # 19:00-22:00 - Evening
        "T10": 0.10,  # 22:00-midnight - Night owls
    }
    
    density = TRAFFIC_DENSITY.get(time_period, 0.3)
    
    # Calculate number of vehicles visible (base of 20 at full density)
    base_vehicles = 20
    num_vehicles = int(base_vehicles * density)
    
    # Vehicle types and their activity at different times
    def generate_vehicles(tick, count):
        vehicles = []
        for i in range(count):
            seed = f"vehicle_{tick}_{i}"
            r = seeded_random(seed)
            
            # Vehicle type distribution changes by time
            is_night = time_period in ["T01", "T02", "T10"]
            
            if is_night:
                # Night: More taxis, less private cars
                if r < 0.40:
                    vtype = "taxi"
                elif r < 0.60:
                    vtype = "personal_car"
                elif r < 0.75:
                    vtype = "delivery_drone"
                elif r < 0.90:
                    vtype = "cargo_truck"
                else:
                    vtype = "motorcycle"
            else:
                # Day: More varied traffic
                if r < 0.50:
                    vtype = "personal_car"
                elif r < 0.65:
                    vtype = "taxi"
                elif r < 0.75:
                    vtype = "bus"
                elif r < 0.85:
                    vtype = "delivery_drone"
                elif r < 0.95:
                    vtype = "cargo_truck"
                else:
                    vtype = "motorcycle"
            
            # Random position on major routes
            routes = ["main_arterial", "market_ring", "hab_access", "temple_road"]
            route = seeded_choice(routes, f"{seed}_route")
            
            vehicles.append({
                "id": f"V_{tick}_{i:03d}",
                "type": vtype,
                "route": route,
                "position": seeded_random(f"{seed}_pos"),
            })
        return vehicles
    
    vehicles = generate_vehicles(tick, num_vehicles)
    
    # Public transport - always running (reduced at night)
    def get_public_transport(tick, time_period):
        transports = []
        is_night = time_period in ["T01", "T02", "T10"]
        
        # Tram Line 1 - Central Loop (24h)
        transports.append({
            "id": "TRAM_L1",
            "name": "Central Loop",
            "type": "tram",
            "current_stop": seeded_choice(
                ["Jade Tower", "Market Hall", "Temple", "Hab Blocks"],
                f"tram1_{tick}"
            ),
            "passengers": int(60 * density * (0.3 if is_night else 1)),
        })
        
        # Tram Line 2 - Undercity (not at night)
        if not is_night:
            transports.append({
                "id": "TRAM_L2",
                "name": "Undercity Express",
                "type": "tram",
                "current_stop": seeded_choice(
                    ["Apartments", "Rusty Anchor", "Drone Depot", "Tunnels"],
                    f"tram2_{tick}"
                ),
                "passengers": int(50 * density),
            })
        
        # Night Bus (night only)
        if is_night:
            transports.append({
                "id": "BUS_NIGHT",
                "name": "Night Owl Service",
                "type": "bus",
                "current_stop": seeded_choice(
                    ["Rusty Anchor", "Hab Blocks", "Jade Tower", "Apartments"],
                    f"nightbus_{tick}"
                ),
                "passengers": int(15 * density * 3),  # Night riders
            })
        else:
            # Day bus routes
            transports.append({
                "id": "BUS_A",
                "name": "Market Shuttle",
                "type": "bus",
                "current_stop": seeded_choice(
                    ["Market Hall", "AutoFab", "Recycling", "Temple Outpost"],
                    f"busa_{tick}"
                ),
                "passengers": int(30 * density),
            })
        
        return transports
    
    public_transport = get_public_transport(tick, time_period)
    
    # Emergency services - always present, more at night
    def get_emergency_vehicles(tick, time_period):
        emergency = []
        is_night = time_period in ["T01", "T02", "T10"]
        
        # Police cruisers - more at night
        num_police = 3 if is_night else 2
        for i in range(num_police):
            districts = ["undercity", "market_district", "temple_district", "hab_blocks"]
            emergency.append({
                "id": f"POLICE_{i+1}",
                "type": "police_cruiser",
                "activity": "patrolling",
                "district": seeded_choice(districts, f"police_{tick}_{i}"),
                "responding": seeded_random(f"police_resp_{tick}_{i}") < 0.1,
            })
        
        # Ambulance - always one on duty
        emergency.append({
            "id": "AMB_01",
            "type": "ambulance",
            "activity": seeded_choice(["standby", "responding", "returning"], f"amb_{tick}"),
            "stationed_at": "Clinic",
            "responding": seeded_random(f"amb_resp_{tick}") < 0.08,
        })
        
        # Night specific: garbage truck, road repair
        if is_night and time_period in ["T02", "T03"]:
            emergency.append({
                "id": "SANITATION_01",
                "type": "garbage_truck",
                "activity": "collecting",
                "district": seeded_choice(["market_district", "hab_blocks"], f"garb_{tick}"),
            })
        
        if is_night and time_period in ["T01", "T02"]:
            emergency.append({
                "id": "REPAIR_01",
                "type": "construction_vehicle",
                "activity": "road_repair",
                "location": seeded_choice(["main_arterial", "market_ring"], f"repair_{tick}"),
            })
        
        return emergency
    
    emergency_vehicles = get_emergency_vehicles(tick, time_period)
    
    # Street NPCs (vendors, guards, etc.)
    def get_street_npcs(tick, time_period, density):
        street_npcs = []
        is_day = time_period in ["T04", "T05", "T06", "T07", "T08"]
        is_night = time_period in ["T01", "T02", "T10"]
        
        # Street vendors (day only)
        if is_day:
            for i in range(3):
                street_npcs.append({
                    "type": "street_vendor",
                    "activity": "selling",
                    "location": seeded_choice(
                        ["Market Hall entrance", "Jade Tower plaza", "Temple steps"],
                        f"vendor_{tick}_{i}"
                    ),
                })
        
        # Patrol guards (night shift)
        if is_night:
            for i in range(2):
                street_npcs.append({
                    "type": "security_patrol",
                    "activity": "patrolling",
                    "location": seeded_choice(
                        ["Undercity streets", "Hab Block perimeter", "Market alleys"],
                        f"guard_{tick}_{i}"
                    ),
                })
        
        # Random pedestrians (based on density)
        num_pedestrians = int(20 * density)
        for i in range(num_pedestrians):
            street_npcs.append({
                "type": "pedestrian",
                "activity": seeded_choice(["walking", "waiting", "talking"], f"ped_{tick}_{i}"),
                "location": seeded_choice(
                    ["sidewalk", "crosswalk", "plaza", "bus_stop"],
                    f"pedloc_{tick}_{i}"
                ),
            })
        
        return street_npcs
    
    street_npcs = get_street_npcs(tick, time_period, density)
    
    return jsonify({
        "tick": tick,
        "time": time_info,
        "traffic_density": density,
        "traffic_level": "dead" if density < 0.1 else "light" if density < 0.3 else "moderate" if density < 0.6 else "heavy",
        "vehicles": {
            "count": len(vehicles),
            "list": vehicles,
        },
        "public_transport": {
            "count": len(public_transport),
            "services": public_transport,
        },
        "emergency_services": {
            "count": len(emergency_vehicles),
            "vehicles": emergency_vehicles,
        },
        "street_activity": {
            "pedestrian_density": density * 0.8,
            "npcs_visible": len(street_npcs),
            "npcs": street_npcs[:20],  # Limit response size
        },
    })


@app.route("/api/transport")
def get_transport_endpoint():
    """Get transportation system data."""
    return jsonify(get_transport())


# =============================================================================
# SOCIAL DYNAMICS API
# =============================================================================

# Import social dynamics module
import sys
SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "..", "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

try:
    from social_dynamics import (
        get_npc_social_summary, 
        get_reputation,
        find_potential_groups,
        track_meeting,
        update_trust_from_interaction,
        get_relationship_type,
        RELATIONSHIP_THRESHOLDS,
        MEETING_THRESHOLDS
    )
    SOCIAL_DYNAMICS_AVAILABLE = True
except ImportError:
    SOCIAL_DYNAMICS_AVAILABLE = False


@app.route("/api/social/npc/<npc_id>")
def get_npc_social(npc_id):
    """
    Get social summary for an NPC.
    Returns friends, colleagues, acquaintances, rivals.
    """
    if not SOCIAL_DYNAMICS_AVAILABLE:
        return jsonify({"error": "Social dynamics module not available"}), 500
    
    npcs = get_npcs()
    npc = next((n for n in npcs if n.get("id") == npc_id), None)
    
    if not npc:
        return jsonify({"error": f"NPC {npc_id} not found"}), 404
    
    # Get or initialize relationships based on family/workplace
    if "relationships" not in npc:
        npc["relationships"] = {}
        
        # Initialize family relationships
        family = npc.get("family", {})
        if family.get("spouse_id"):
            npc["relationships"][family["spouse_id"]] = {
                "trust": 0.9, "meetings": 100, "type": "close_friend", 
                "contexts": ["family"]
            }
        for parent_id in family.get("parent_ids", []):
            npc["relationships"][parent_id] = {
                "trust": 0.85, "meetings": 200, "type": "close_friend",
                "contexts": ["family"]
            }
        for sibling_id in family.get("sibling_ids", []):
            npc["relationships"][sibling_id] = {
                "trust": 0.75, "meetings": 150, "type": "friend",
                "contexts": ["family"]
            }
        
        # Initialize workplace relationships
        workplace = npc.get("workplace")
        if workplace:
            coworkers = [n for n in npcs if n.get("workplace") == workplace 
                        and n["id"] != npc_id]
            for coworker in coworkers[:10]:
                if coworker["id"] not in npc["relationships"]:
                    # Random-ish initial trust based on IDs
                    seed = f"{npc_id}_{coworker['id']}"
                    h = int(hashlib.md5(seed.encode()).hexdigest(), 16) % 100
                    initial_trust = 0.3 + (h / 200)  # 0.3-0.8
                    meetings = 10 + (h % 30)
                    npc["relationships"][coworker["id"]] = {
                        "trust": initial_trust, 
                        "meetings": meetings,
                        "type": get_relationship_type(initial_trust),
                        "contexts": ["workplace"]
                    }
    
    summary = get_npc_social_summary(npc)
    
    return jsonify({
        "npc_id": npc_id,
        "name": npc.get("name"),
        "social": summary,
        "thresholds": {
            "trust_levels": RELATIONSHIP_THRESHOLDS,
            "meeting_requirements": MEETING_THRESHOLDS,
        }
    })


@app.route("/api/social/groups")
def get_social_groups():
    """
    Get all social groups (coworkers, neighbors, faction cells).
    Optional: ?workplace=<id> or ?building=<id> to filter.
    """
    if not SOCIAL_DYNAMICS_AVAILABLE:
        return jsonify({"error": "Social dynamics module not available"}), 500
    
    npcs = get_npcs()
    tick = query_int("tick", 100, lo=0)
    workplace_filter = request.args.get("workplace")
    building_filter = request.args.get("building")
    
    groups = find_potential_groups(npcs, tick)
    
    # Filter if requested
    if workplace_filter:
        groups = [g for g in groups if workplace_filter in g.meeting_location]
    if building_filter:
        groups = [g for g in groups if building_filter in g.meeting_location]
    
    return jsonify({
        "tick": tick,
        "groups_count": len(groups),
        "groups": [g.to_dict() for g in groups[:50]],  # Limit response
        "group_types": {
            "coworkers": len([g for g in groups if g.group_type == "coworkers"]),
            "neighbors": len([g for g in groups if g.group_type == "neighbors"]),
            "faction_cell": len([g for g in groups if g.group_type == "faction_cell"]),
        }
    })


@app.route("/api/social/reputation/<npc_id>")
def get_npc_reputation(npc_id):
    """
    Get an NPC's reputation across the city.
    """
    if not SOCIAL_DYNAMICS_AVAILABLE:
        return jsonify({"error": "Social dynamics module not available"}), 500
    
    npcs = get_npcs()
    npc = next((n for n in npcs if n.get("id") == npc_id), None)
    
    if not npc:
        return jsonify({"error": f"NPC {npc_id} not found"}), 404
    
    reputation = get_reputation(npc, npcs)
    
    return jsonify({
        "npc_id": npc_id,
        "name": npc.get("name"),
        "reputation": reputation,
    })


@app.route("/api/stats")
def get_stats():
    """Get simulation statistics."""
    npcs = get_npcs()
    buildings = get_buildings()
    
    # Archetype distribution
    archetypes = {}
    factions = {}
    schedules = {}
    
    for npc in npcs:
        arch = npc.get("archetype", "unknown")
        archetypes[arch] = archetypes.get(arch, 0) + 1
        
        fac = npc.get("faction", "unknown")
        factions[fac] = factions.get(fac, 0) + 1
        
        sched = npc.get("schedule", "unknown")
        schedules[sched] = schedules.get(sched, 0) + 1
    
    # Building types
    building_types = {}
    for b in buildings:
        bt = b.get("type", "unknown")
        building_types[bt] = building_types.get(bt, 0) + 1
    
    return jsonify({
        "total_npcs": len(npcs),
        "total_buildings": len(buildings),
        "archetypes": archetypes,
        "factions": factions,
        "schedules": schedules,
        "building_types": building_types,
        "data_source": "local",
    })


# =============================================================================
# ARWEAVE INTEGRATION (placeholder for production)
# =============================================================================

ARWEAVE_GATEWAY = "https://arweave.net"

def fetch_from_arweave(tx_id: str) -> dict:
    """Fetch data from Arweave by transaction ID."""
    tx_id = validate_arweave_tx_id(tx_id)
    try:
        response = request_with_retries(
            "GET",
            f"{ARWEAVE_GATEWAY}/{tx_id}",
            timeout=10,
            retries=2,
            idempotent=True,
        )
        if response.status_code == 200:
            return response.json()
        log.warning("Arweave fetch %s returned HTTP %s", tx_id, response.status_code)
    except Exception as exc:
        log.warning("Arweave fetch error for %s: %s", tx_id, exc)
    return None


@app.route("/api/arweave/<tx_id>")
def get_arweave_data(tx_id):
    """Fetch data from Arweave (for production use)."""
    data = fetch_from_arweave(tx_id)
    if data:
        return jsonify(data)
    return jsonify({"error": "Failed to fetch from Arweave"}), 404


# =============================================================================
# STUDIORAM SCENE GENERATION
# =============================================================================

# Lazy import to avoid loading Vertex AI unless needed
_scene_generator = None

def get_scene_generator():
    """Lazy-load the scene generator."""
    global _scene_generator
    if _scene_generator is None:
        try:
            from studioram.scene_generator import SceneGenerator
            _scene_generator = SceneGenerator(world_id="signal-noir")
        except ImportError as e:
            print(f"StudioRam not available: {e}")
            return None
    return _scene_generator


@app.route("/api/generate/portrait/<npc_id>", methods=["POST"])
def generate_portrait(npc_id):
    """
    Generate a portrait for an NPC.
    
    POST /api/generate/portrait/NPC_00001
    
    Returns: { "image_url": "path/to/image.png", "prompt": "..." }
    """
    gen = get_scene_generator()
    if not gen:
        return jsonify({"error": "Scene generator not available"}), 503
    
    # Find NPC
    npcs = get_npcs()
    npc = next((n for n in npcs if n["id"] == npc_id), None)
    if not npc:
        return jsonify({"error": f"NPC {npc_id} not found"}), 404
    
    try:
        result = gen.generate_portrait(npc, save=True)
        return jsonify({
            "npc_id": npc_id,
            "npc_name": npc["name"],
            "image_path": result,
            "status": "generated"
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/generate/scene", methods=["POST"])
def generate_scene():
    """
    Generate a scene with NPCs.
    
    POST /api/generate/scene
    Body: {
        "npc_ids": ["NPC_00001", "NPC_00002"],
        "location": "Neon bar in undercity",
        "action": "tense negotiation",
        "time_of_day": "night",
        "weather": "rain"
    }
    
    Returns: { "image_url": "path/to/scene.png", "prompt": "..." }
    """
    gen = get_scene_generator()
    if not gen:
        return jsonify({"error": "Scene generator not available"}), 503
    
    data = request.get_json() or {}
    npc_ids = data.get("npc_ids", [])
    location = data.get("location", "Street in the undercity")
    action = data.get("action", "meeting")
    time_of_day = data.get("time_of_day", "night")
    weather = data.get("weather", "rain")
    
    # Find NPCs
    all_npcs = get_npcs()
    npcs = [n for n in all_npcs if n["id"] in npc_ids]
    
    if not npcs:
        return jsonify({"error": "No valid NPCs found"}), 400
    
    try:
        result = gen.generate_scene(
            npcs=npcs,
            location=location,
            action=action,
            time_of_day=time_of_day,
            weather=weather,
            save=True
        )
        return jsonify({
            "npc_ids": [n["id"] for n in npcs],
            "npc_names": [n["name"] for n in npcs],
            "location": location,
            "action": action,
            "image_path": result,
            "status": "generated"
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# =============================================================================
# CHAT PROXY — Forward to ao-npc-chat Cloud Run service
# =============================================================================
# The frontend calls THIS service for /api/npc/chat, but the actual chat
# handler lives in npc_chat.py on the ao-npc-chat service. Proxy the requests.

CHAT_SERVICE_URL = os.environ.get("CHAT_SERVICE_URL", "").strip().rstrip("/")

def _chat_proxy_unconfigured():
    return jsonify({
        "error": "Chat proxy is not configured. Set CHAT_SERVICE_URL. See .env.example.",
    }), 503

@app.route("/api/npc/chat", methods=["POST", "OPTIONS"])
def proxy_npc_chat():
    """Proxy chat requests to the ao-npc-chat service."""
    if request.method == "OPTIONS":
        return "", 200
    if not CHAT_SERVICE_URL:
        return _chat_proxy_unconfigured()
    try:
        resp = request_with_retries(
            "POST",
            f"{CHAT_SERVICE_URL}/api/npc/chat",
            json=request.get_json(silent=True),
            headers={"Content-Type": "application/json"},
            timeout=30,
            retries=1,
            retry_on_timeout=False,
            idempotent=False,
        )
        return (resp.text, resp.status_code, {"Content-Type": "application/json"})
    except Exception as exc:
        log.warning("Chat proxy failed: %s", exc)
        return jsonify({"error": "Chat service unavailable"}), 503

@app.route("/api/npc/state/<npc_id>/<int:tick>", methods=["GET"])
def proxy_npc_state_chat(npc_id, tick):
    """Proxy NPC state requests (chat-style URL) to ao-npc-chat."""
    if not CHAT_SERVICE_URL:
        return _chat_proxy_unconfigured()
    from netutil import sanitize_storage_id
    npc_id = sanitize_storage_id(npc_id, field="npc_id")
    try:
        resp = request_with_retries(
            "GET",
            f"{CHAT_SERVICE_URL}/api/npc/state/{npc_id}/{tick}",
            timeout=10,
            retries=1,
            retry_on_timeout=False,
            idempotent=True,
        )
        return (resp.text, resp.status_code, {"Content-Type": "application/json"})
    except Exception as exc:
        log.warning("Chat state proxy failed: %s", exc)
        return jsonify({"error": "Chat service unavailable"}), 503

@app.route("/api/world-state", methods=["GET"])
def world_state_api():
    """Aggregated world state for the monitor — one call replaces 6 AO CU queries.

    Query params:
        tick (int): simulation tick.  0 or absent → use server auto-advancing tick.
    """
    raw_tick = request.args.get("tick", None)
    ao_tick = 0
    ao_live = False
    parsed_tick = None if raw_tick is None or raw_tick == "" else query_int("tick", 0)
    if parsed_tick is None or parsed_tick <= 0:
        # Primary: query AO CRON for authoritative tick
        ao_tick = fetch_ao_tick()
        if ao_tick > 0:
            tick = ao_tick
            ao_live = True
        else:
            # Fallback: server auto-advancing tick
            tick = get_server_tick()
    else:
        tick = parsed_tick

    time_info = get_time_info(tick)
    npcs = get_npcs()
    population = len(npcs)

    # NPC locations and activities — ALL NPCs, not just 50
    npc_locations = {}
    activity_counts = {}
    location_counts = {}
    for npc in npcs:
        state = get_npc_state(npc, tick)
        npc_locations[npc["id"]] = {
            "location": state["location"],
            "state": state["activity"],
            "mood": state.get("mood", "neutral"),
            "name": npc.get("name", npc["id"]),
            "archetype": npc.get("archetype", "citizen"),
            "time_period": time_info["period"],
        }
        act = state["activity"]
        activity_counts[act] = activity_counts.get(act, 0) + 1
        loc = state["location"]
        location_counts[loc] = location_counts.get(loc, 0) + 1

    # Intricate economy engine (12 revenue streams, 8 expenditure categories)
    eco = get_economy_summary(tick, population)
    events = generate_events(tick, location_counts)
    day = time_info["day"]
    hour = time_info["hour"]

    return jsonify({
        "tick": tick,
        "day": day,
        "year": day // 365 + 2087,
        "hour": hour,
        "weather": time_info.get("weather", "clear"),
        "time_period": time_info["period"],
        "population": population,
        "budget": eco["budget"],
        "economy": {
            "gdp": eco["gdp"],
            "inflation": eco["inflation"],
            "unemployment_rate": eco["unemployment_rate"],
            "gini_coefficient": eco["gini_coefficient"],
            "black_market_share": eco["black_market_share"],
            "crisis_level": eco["crisis_level"],
            "daily_tax_revenue": eco["daily_revenue"],
            "daily_service_cost": eco["daily_expense"],
            "net_daily": eco["net_daily"],
            "service_levels": eco["service_levels"],
            "revenue_breakdown": eco["revenue_breakdown"],
        },
        "npc_locations": npc_locations,
        "npc_count": len(npc_locations),
        "activity_summary": activity_counts,
        "location_summary": location_counts,
        "events": events,
        "sim_events": events,
        "ao_events": [],
        "ao_tick": ao_tick,
        "ao_live": ao_live,
        "source": "ao_cron" if ao_live else "backend_fallback",
        "server_tick": get_server_tick(),
    })


@app.route("/api/world-state/advance", methods=["POST"])
def world_state_advance():
    """Manually advance the server tick (used by the Advance Sim button)."""
    data = request.get_json(silent=True) or {}
    ticks = min(int(data.get("ticks", 10)), 10000)
    new_tick = advance_server_tick(ticks)
    return jsonify({"success": True, "new_tick": new_tick, "advanced": ticks})


@app.route("/api/economy", methods=["GET"])
def economy_detail_api():
    """Detailed city economy — full revenue/expenditure breakdown.

    Query params:
        tick (int): simulation tick (optional, defaults to 100)
    """
    tick = query_int("tick", 100, lo=0)
    population = len(get_npcs())
    eco = calculate_city_economy(tick, population)
    return jsonify(eco)


@app.route("/api/health", methods=["GET"])
def proxy_health():
    """Health check — also proxies to chat service health."""
    if not CHAT_SERVICE_URL:
        remote = {"chat_service": "not_configured"}
    else:
        try:
            resp = request_with_retries(
                "GET",
                f"{CHAT_SERVICE_URL}/api/health",
                timeout=5,
                retries=1,
                retry_on_timeout=False,
                idempotent=True,
            )
            remote = resp.json() if resp.ok else {}
        except Exception as exc:
            log.warning("Chat health check failed: %s", exc)
            remote = {"chat_service": "unreachable"}
    return jsonify({
        "status": "ok",
        "simulation_api": True,
        "chat_proxy": remote,
        "total_npcs": len(get_npcs()),
    })


# =============================================================================
# SCENE GENERATION (Lightweight — Gemini text + optional Imagen)
# =============================================================================

_gemini_model = None
_imagen_model = None

def _get_gemini():
    global _gemini_model
    if _gemini_model is False:
        return None
    if _gemini_model is None:
        try:
            import vertexai
            from vertexai.generative_models import GenerativeModel
            project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
            if not project:
                log.info("GCP_PROJECT is not set; scene generation stays in mock mode")
                _gemini_model = False
                return None
            vertexai.init(
                project=project,
                location=os.environ.get("GCP_LOCATION", "us-central1"),
            )
            _gemini_model = GenerativeModel("gemini-2.0-flash")
            log.info("Gemini loaded for scene generation")
        except Exception as exc:
            log.warning("Gemini not available for scene gen: %s", exc)
            _gemini_model = False
            return None
    return _gemini_model

def _get_imagen():
    global _imagen_model
    if _imagen_model is False:
        return None
    if _get_gemini() is None:
        _imagen_model = False
        return None
    if _imagen_model is None:
        try:
            from vertexai.preview.vision_models import ImageGenerationModel
            _imagen_model = ImageGenerationModel.from_pretrained("imagen-3.0-generate-002")
            log.info("Imagen 3 loaded for scene generation")
        except Exception as exc:
            log.warning("Imagen not available: %s", exc)
            _imagen_model = False
    return _imagen_model or None

# Signal Noir scene locations
_SCENE_LOCATIONS = {
    "undercity": "The Undercity — sprawling underground district of smugglers, black markets, and neon-lit back alleys beneath the city surface",
    "temple_ward": "Temple Ward — ancient district where holo-shrines glow cyan and monks maintain the city's spiritual firewalls",
    "iron_market": "Iron Market — massive industrial bazaar where cybernetic parts and contraband change hands",
    "neon_heights": "Neon Heights — upper-city district of gleaming towers, corporate glass, and privileged elite",
    "harbor_district": "Harbor District — fog-shrouded waterfront of smuggler docks, old warehouses, and salt-corroded infrastructure",
    "old_quarter": "Old Quarter — crumbling pre-war architecture, street artists, and resistance safe houses",
    "data_spine": "Data Spine — the city's central data corridor, humming server farms and restricted access zones",
    "ghost_district": "Ghost District — abandoned sector rumored to be haunted by rogue AIs and memory leaks",
}

@app.route("/api/scene/generate", methods=["POST", "OPTIONS"])
def scene_generate():
    """Generate a scene description and optionally an image."""
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    location_id = data.get("location_id", data.get("location", "undercity"))
    tick = data.get("tick", get_server_tick())
    style = data.get("style", "signal_noir")

    # Get time info
    time_info = get_time_info(tick)
    hour = time_info["hour"]
    day = time_info["day"]
    weather = time_info.get("weather", "clear")

    if 6 <= hour < 12:
        time_desc = f"Morning, {hour}:00 — city waking from restless sleep"
    elif 12 <= hour < 18:
        time_desc = f"Afternoon, {hour}:00 — shadows pooling in the alleys"
    elif 18 <= hour < 22:
        time_desc = f"Evening, {hour}:00 — neon awakening, streets filling"
    else:
        time_desc = f"Night, {hour}:00 — the city's true face revealed"

    weather_desc = {
        "clear": "Clear sky, neon signs cutting through darkness",
        "rain": "Rain slicks the streets, reflections shimmering everywhere",
        "storm": "Thunder rumbles, lightning illuminates the skyline",
        "fog": "Thick fog rolls through, obscuring everything beyond arm's reach",
        "smog": "Toxic smog hangs low, filtering light into sickly yellows"
    }.get(weather, "Dark, oppressive atmosphere")

    location_desc = _SCENE_LOCATIONS.get(location_id, f"A district of RE:ECHO City known as {location_id}")

    # Get NPCs at this location
    npcs = get_npcs()
    npcs_here = []
    for npc in npcs[:50]:  # Check first 50
        state = get_npc_state(npc, tick)
        if state.get("location", "").lower().replace(" ", "_") == location_id.lower().replace(" ", "_"):
            npcs_here.append(f"{npc.get('name', npc['id'])}: {npc.get('archetype', 'citizen')}, {state.get('activity', 'idle')}")

    npcs_text = "\n".join(npcs_here[:8]) if npcs_here else "Sparse population, a few shadows moving in the dark."

    # Generate scene description with Gemini
    scene_prompt = f"""Describe this Signal Noir cyberpunk scene in 3-4 vivid, cinematic sentences:

LOCATION: {location_desc}
WEATHER: {weather_desc}
TIME: Day {day}, {time_desc}

CHARACTERS PRESENT:
{npcs_text}

Style: Signal Noir — high contrast grayscale with cyan (#00CED1) accents, dark moody noir aesthetic.
Art deco meets cyberpunk dystopia. Describe what a viewer would see entering this scene.
Keep it atmospheric and cinematic. Mention specific details of the environment."""

    description = ""
    gemini = _get_gemini()
    if gemini:
        try:
            response = gemini.generate_content(scene_prompt)
            description = response.text.strip()
        except Exception as e:
            description = f"[Scene generation error: {e}]"
    else:
        description = f"*{location_desc}. {weather_desc}. {time_desc}.*"

    result = {
        "location": location_id,
        "location_desc": location_desc,
        "tick": tick,
        "day": day,
        "hour": hour,
        "weather": weather,
        "npcs_present": [n.split(":")[0] for n in npcs_here[:8]],
        "description": description,
        "image_generated": False,
    }

    # Generate image if Imagen is available
    imagen = _get_imagen()
    if imagen:
        image_prompt = f"""Signal Noir cyberpunk scene:

{location_desc} at {time_desc}. {weather_desc}.

MANDATORY STYLE:
- 85% grayscale, high contrast noir
- ONLY cyan (#00CED1) for neon and tech accents
- Deep black shadows, art deco architecture
- Cinematic composition, dramatic lighting
- NO bright colors except cyan
- Dark, moody, atmospheric"""

        try:
            images = imagen.generate_images(
                prompt=image_prompt,
                number_of_images=1,
                aspect_ratio="16:9",
                safety_filter_level="block_only_high"
            )
            if images.images:
                import io as _io
                buffered = _io.BytesIO()
                images.images[0]._pil_image.save(buffered, format="PNG")
                import base64 as _b64
                result["image_base64"] = _b64.b64encode(buffered.getvalue()).decode()
                result["image_generated"] = True
        except Exception as e:
            result["image_error"] = str(e)

    return jsonify(result)


@app.route("/api/scene/describe", methods=["POST", "OPTIONS"])
def scene_describe():
    """Generate only a text description of a scene (no image)."""
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    location_id = data.get("location_id", data.get("location", "undercity"))
    tick = data.get("tick", get_server_tick())

    time_info = get_time_info(tick)
    location_desc = _SCENE_LOCATIONS.get(location_id, f"A district known as {location_id}")

    gemini = _get_gemini()
    if gemini:
        try:
            prompt = f"In 2-3 sentences, describe the atmosphere of {location_desc} at hour {time_info['hour']}:00, day {time_info['day']}, weather: {time_info.get('weather', 'clear')}. Style: Signal Noir cyberpunk noir with cyan accents."
            response = gemini.generate_content(prompt)
            description = response.text.strip()
        except Exception as e:
            description = f"[Error: {e}]"
    else:
        description = f"*{location_desc}.*"

    return jsonify({"description": description, "location": location_id, "tick": tick})


# ─── Veo 3 Video Generation ─────────────────────────────────────

_veo_model = None

def _get_veo():
    """Lazy-load Veo 3 for video generation."""
    global _veo_model
    if _veo_model is None:
        try:
            from google import genai
            from google.genai import types
            _veo_model = genai.Client(vertexai=True)
            print("✅ Veo 3 client loaded for video generation")
        except Exception as e:
            print(f"⚠️ Veo not available: {e}")
    return _veo_model


@app.route("/api/scene/video", methods=["POST", "OPTIONS"])
def scene_video():
    """Generate a short Signal Noir video clip for a location."""
    if request.method == "OPTIONS":
        return "", 200

    data = request.get_json(silent=True) or {}
    location_id = data.get("location_id", data.get("location", "undercity"))
    tick = data.get("tick", get_server_tick())
    duration = min(data.get("duration", 4), 8)  # Cap at 8 seconds
    style = data.get("style", "signal_noir")

    # Get time info
    time_info = get_time_info(tick)
    hour = time_info["hour"]
    day = time_info["day"]
    weather = time_info.get("weather", "clear")

    if 6 <= hour < 12:
        time_desc = f"Morning, {hour}:00 — city waking"
    elif 12 <= hour < 18:
        time_desc = f"Afternoon, {hour}:00 — shadows pooling"
    elif 18 <= hour < 22:
        time_desc = f"Evening, {hour}:00 — neon awakening"
    else:
        time_desc = f"Night, {hour}:00 — the city's true face"

    weather_desc = {
        "clear": "Clear sky, neon cutting through darkness",
        "rain": "Rain slicks the streets, shimmering reflections",
        "storm": "Thunder, lightning across the skyline",
        "fog": "Thick fog rolling through, obscuring distance",
        "smog": "Toxic smog filtering light to sickly yellow",
    }.get(weather, "Dark, oppressive atmosphere")

    location_desc = _SCENE_LOCATIONS.get(location_id, f"A district known as {location_id}")

    # Get NPCs at this location
    npcs = get_npcs()
    npcs_here = []
    for npc in npcs[:50]:
        state = get_npc_state(npc, tick)
        if state.get("location", "").lower().replace(" ", "_") == location_id.lower().replace(" ", "_"):
            npcs_here.append(f"{npc.get('name', npc['id'])}: {state.get('activity', 'idle')}")

    npcs_text = ", ".join(npcs_here[:5]) if npcs_here else "sparse population, shadows"

    # Build video prompt
    video_prompt = f"""Signal Noir cyberpunk cinematic video:

{location_desc} at {time_desc}. {weather_desc}.

Characters visible: {npcs_text}

MANDATORY STYLE:
- 85% grayscale, high contrast noir
- ONLY cyan (#00CED1) for neon and tech accents
- Deep black shadows, art deco architecture
- Slow camera movement, cinematic composition
- Atmospheric volumetric lighting
- Rain-slicked streets, neon reflections
- NO bright colors except cyan
- Dark, moody, atmospheric, {duration} seconds"""

    result = {
        "location": location_id,
        "location_desc": location_desc,
        "tick": tick,
        "day": day,
        "hour": hour,
        "weather": weather,
        "npcs_present": [n.split(":")[0] for n in npcs_here[:5]],
        "video_generated": False,
        "duration": duration,
    }

    # Generate description with Gemini
    gemini = _get_gemini()
    if gemini:
        try:
            desc_prompt = f"In 2-3 cinematic sentences, describe this scene: {location_desc} at {time_desc}. {weather_desc}. Style: Signal Noir."
            response = gemini.generate_content(desc_prompt)
            result["description"] = response.text.strip()
        except Exception as e:
            result["description"] = f"[Description error: {e}]"
    else:
        result["description"] = f"*{location_desc}. {weather_desc}.*"

    # Generate video with Veo 3
    veo = _get_veo()
    if veo:
        try:
            from google.genai import types

            operation = veo.models.generate_videos(
                model="veo-3.0-generate-preview",
                prompt=video_prompt,
                generate_video_config=types.GenerateVideoConfig(
                    aspect_ratio="16:9",
                    number_of_videos=1,
                ),
            )

            # Poll for completion (Veo is async)
            import time as _time
            while not operation.done:
                _time.sleep(5)
                operation = veo.operations.get(operation)

            if operation.result and operation.result.generated_videos:
                video = operation.result.generated_videos[0]
                # Download the video
                video_data = veo.files.download(file=video.video)
                video_bytes = b"".join(chunk for chunk in video_data)

                import base64 as _b64
                result["video_base64"] = _b64.b64encode(video_bytes).decode()
                result["video_generated"] = True
            else:
                result["video_error"] = "Veo returned no videos"

        except Exception as e:
            result["video_error"] = str(e)
    else:
        result["video_error"] = "Veo 3 not available"

    return jsonify(result)

# =============================================================================
# MAIN
# =============================================================================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8081))  # Different port from npc_chat
    print(f"\n🌆 AO World Engine - NPC Simulation API")
    print(f"   http://localhost:{port}")
    print(f"\n📊 Data loaded:")
    print(f"   NPCs: {len(get_npcs())}")
    print(f"   Buildings: {len(get_buildings())}")
    print(f"\n📍 Endpoints:")
    print(f"   GET /api/npcs          - List NPCs")
    print(f"   GET /api/npcs/<id>     - Get NPC")
    print(f"   GET /api/npcs/<id>/state?tick=100")
    print(f"   GET /api/simulation/tick?tick=100")
    print(f"   GET /api/buildings")
    print(f"   GET /api/transport")
    print()
    
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
