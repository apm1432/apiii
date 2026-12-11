import os, json, time, threading, datetime

from collections import deque
import collections
from flask import Flask, request, jsonify, Response, render_template_string, g
from functools import wraps
import requests
from urllib.parse import quote
import base64, copy, hashlib, re, uuid
import concurrent.futures, itertools, gc
import deploy_badge
import image_fix   # repairs broken image parts + recognises 'this model can't take this input' 400s

app = Flask(__name__)

# ─── Config from Environment ──────────────────────────────────────────────────
RAW_KEYS   = os.environ.get("GEMINI_API_KEYS", "").split(",")
RAW_MODELS = os.environ.get("GEMINI_MODELS", "gemini-3.1-flash-lite:15:500,gemini-3.5-flash-lite:15:500,gemini-3.5-flash:5:20,gemini-3.6-flash:5:20,gemini-3.7-flash:5:20,gemini-3.8-flash:5:20").split(",")

API_KEYS = list(dict.fromkeys([k.strip() for k in RAW_KEYS if k.strip()]))

# TPM = tokens per minute, per key, per model (Google free tier: 250,000 input tokens / minute / model / project).
# Every model has its own TPM limit (dashboard -> model -> Limits, or GEMINI_MODELS "name:rpm:rpd:tpm"); this is the default.
TPM_DEFAULT = int(os.environ.get("TPM_DEFAULT", "250000"))

MODELS = []
for m in RAW_MODELS:
    if not m.strip(): continue
    parts = m.split(":")
    name = parts[0].strip()
    rpm  = int(parts[1].strip()) if len(parts) > 1 and parts[1].strip() else 15
    # RPD is optional (your format is just "name:rpm") -> safe default when absent
    rpd  = int(parts[2].strip()) if len(parts) > 2 and parts[2].strip() else (1500 if "flash" in name else 50)
    try:
        tpm = int(parts[3].strip()) if len(parts) > 3 and parts[3].strip() else TPM_DEFAULT
    except ValueError:
        tpm = TPM_DEFAULT
    MODELS.append({"name": name, "rpm": rpm, "rpd": rpd, "tpm": max(1, tpm)})

if not MODELS:
    MODELS = [{"name": "gemini-3.1-flash-lite", "rpm": 15, "rpd": 500, "tpm": TPM_DEFAULT}]

# Concurrency safety margin: reserve this many RPM slots as a buffer so that
# several requests admitted in the same instant (before their timestamps are
# recorded) can never push the key+model pair over its real RPM limit.
# Default 0 = the RPM you give with the model (GEMINI_MODELS "name:rpm:rpd" or /add) is followed EXACTLY.
# Slots are reserved atomically under state_lock, so parallel requests can no longer overshoot it.
RPM_SAFETY_MARGIN = int(os.environ.get("RPM_SAFETY_MARGIN", "0"))

# +1 second on EVERY wait: a cooldown of 20s ends at 21s, the 60s RPM window is 61s.
EXTRA_WAIT = float(os.environ.get("EXTRA_WAIT", "1"))
GEMINI_CONNECT_TIMEOUT = float(os.environ.get("GEMINI_CONNECT_TIMEOUT", "10"))
# Seconds Google may stay completely silent before we give up on that key and try the next one. It is NOT the total
# answer time (a streamed answer may run for minutes). BUT for a non-streaming request Google sends nothing until the
# whole answer is ready, so this is then the maximum generation time. 60 s was too short for long / thinking answers
# (the request timed out, was repeated on the next key and could time out again). 120 s = the user gets the complete
# answer; a truly hung key is still dropped after 2 minutes. The anti-504 heartbeat keeps the client connection alive.
GEMINI_READ_TIMEOUT = float(os.environ.get("GEMINI_READ_TIMEOUT", "120"))
# A request to a NAMED model (user picked it on purpose) keeps the long timeout above - they are willing to wait for THAT model.
# An AUTO/pool request should NOT wait the same 120s on a hung/overloaded key: if nothing comes back in this many seconds,
# the connection is almost certainly stuck (Google went silent, not "still thinking") -> cut it and let round-robin move on
# to the next key/model immediately, instead of burning 120s doing nothing for every dead attempt.
GEMINI_POOL_READ_TIMEOUT = float(os.environ.get("GEMINI_POOL_READ_TIMEOUT", "90"))
# TIMEOUTS ARE NOW CHANGEABLE ON THE DASHBOARD (Models tab): one DEFAULT timeout for every model (replaces the 120 s above,
# saved + survives restarts) and an optional OWN timeout per model (✏️ Limits -> "Timeout"). A model with its own timeout
# always uses it (named AND auto/pool requests); every other model uses the default. The env value is only the start value.
TIMEOUT_MIN, TIMEOUT_MAX = 5, 1800
RPM_WINDOW_SECS = 60.0 + EXTRA_WAIT

def _effective_rpm(rpm_limit: int) -> int:
    return max(1, int(rpm_limit) - RPM_SAFETY_MARGIN)

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
# Google's free-tier DAILY quota resets at midnight Pacific Time (13:30 IST in winter, 12:30 IST in summer) - NOT at midnight IST.
try:
    from zoneinfo import ZoneInfo
    GOOGLE_TZ = ZoneInfo("America/Los_Angeles")
except Exception:                       # no tzdata in the image -> fixed PST (off by one hour in summer, still far better than IST midnight)
    GOOGLE_TZ = datetime.timezone(datetime.timedelta(hours=-8))

# ─── State ────────────────────────────────────────────────────────────────────
state_lock = threading.RLock()

# RPM window: (key, model_name) -> deque of monotonic timestamps
rpm_window: dict = {}

# RPD counts: (key, model_name) -> int
rpd_count: dict = {}

# RPM cooldown (429 penalty): (key, model_name) -> monotonic timestamp until blocked
rpm_cooldown: dict = {}

# RPD daily penalty: (key, model_name) -> UTC timestamp when it unlocks
# (midnight IST). Scoped per model, NOT per key -- a key that hits its daily
# quota on ONE model still works fine for every other model on that key.
# Google's free-tier RPD quota is actually per (project/key, model) anyway,
# so penalizing the whole key was both wrong and wasteful.
key_daily_penalty: dict = {}
PENALTY_ERR: dict = {}      # (key, model) -> {"ts", "status", "text"}: the last full Google 429/403 answer (shown on the dashboard)

# (key, model_name) pairs that returned a hard compatibility error (e.g.
# "This model only supports Interactions API", missing thought_signature)
# rather than a rate-limit error. These are not transient -- retrying won't
# help until the proxy code itself is changed to speak that model's newer
# API shape -- so they're excluded from routing entirely instead of being
# retried forever. Cleared on process restart.
PERMANENTLY_BROKEN_MODELS: set = set()
_404_KEYS: dict = {}          # model -> keys that answered 404 "not found" (needs 2 different keys before all keys are paused)

# ─── Manual model blocks (dashboard button / POST /model_block) ───────────────
# A model can be switched OFF for every key for a custom time (1h, 1d, 43d, 2h30m ... or forever).
# It is skipped by auto/pool routing, by sticky pins and by the web-search path. Blocks are saved in
# MongoDB (collection wapi_model_blocks, auto-deleted by a TTL index when they expire) with a JSON file as
# a fallback, so they survive restarts / redeploys. They are NOT touched by "Release daily locks".
# A block only affects AUTO / round-robin routing (model "auto", "default", "round-robin" ... or empty).
# A client that asks for a model BY NAME is always served by exactly that model, even while it is blocked.
# (BLOCK_NAMED_TOO=1 brings the old behaviour back: a named request for a blocked model is then served by the
#  other models (auto), or - with BLOCKED_MODEL_FALLBACK_AUTO=0 - gets a 429 "model_blocked" with Retry-After.)
MODEL_BLOCKS: dict = {}     # model key (lower-case) -> {"model": name, "until": epoch, "since": epoch, "reason": str}
MAX_BLOCK_SECS = 3650 * 86400
BLOCKED_MODEL_FALLBACK_AUTO = os.environ.get("BLOCKED_MODEL_FALLBACK_AUTO", "1") != "0"
BLOCKS_COLLECTION = os.environ.get("MODEL_BLOCKS_COLLECTION", "wapi_model_blocks")
BLOCKS_FILE = os.environ.get("MODEL_BLOCKS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_blocks.json"))
_GENERIC_MODEL_ALIASES = {"gemini-pro", "auto", "default", "round-robin", "gemini-working-model", "openrouter/auto", ""}
BLOCK_NAMED_TOO = os.environ.get("BLOCK_NAMED_TOO", "0") == "1"

# ─── Custom models ("lists") ─────────────────────────────────────────────────────────────────────────────────
# A custom model is a model NAME of your own (e.g. "autolite") that holds a list of real models. A request that asks for
# that name is served exactly like "auto" (round-robin over key x model, every parallel request gets its own slot, RPM / RPD /
# TPM / cooldowns / manual blocks all respected) but ONLY over the models in its list. "auto" itself is untouched.
# Each custom model has its OWN round-robin counter, so busy "auto" traffic does not disturb it (and vice versa).
CUSTOM_POOLS: dict = {}     # key (lower-case name) -> {"name": display name, "models": [real model names]}
POOL_RR: dict = {}          # key -> round-robin counter of that custom model
POOL_STATE = {"updated": 0.0}


def _pool_key(requested_model):
    """Key of the custom model this request asks for, or None (auto / a real model name)."""
    k = str(requested_model or "").strip().lower()
    return k if k in CUSTOM_POOLS else None


def _is_pool_request(requested_model) -> bool:
    """True for auto / round-robin style requests AND for requests that name one of your custom models."""
    k = str(requested_model or "").strip().lower()
    return k in _GENERIC_MODEL_ALIASES or k in CUSTOM_POOLS


def _pool_members(pk):
    """Lower-case model keys that belong to custom model `pk`."""
    p = CUSTOM_POOLS.get(pk)
    return {_bk(n) for n in p["models"]} if p else set()


def _block_applies(requested_model) -> bool:
    """True when manual model blocks must be honoured for this request: ONLY for the main auto / round-robin
    requests. A custom model (list) IGNORES manual blocks: a model you added to a custom list is served there even
    while it is blocked for auto. A request that names a real model only honours blocks when BLOCK_NAMED_TOO=1."""
    k = str(requested_model or "").strip().lower()
    if k in CUSTOM_POOLS:
        return False
    return BLOCK_NAMED_TOO or k in _GENERIC_MODEL_ALIASES
_DUR_UNITS = {"s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
              "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
              "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
              "d": 86400, "day": 86400, "days": 86400,
              "w": 7 * 86400, "wk": 7 * 86400, "week": 7 * 86400, "weeks": 7 * 86400,
              "mo": 30 * 86400, "month": 30 * 86400, "months": 30 * 86400,
              "y": 365 * 86400, "yr": 365 * 86400, "year": 365 * 86400, "years": 365 * 86400}
_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([a-z]+)")


def parse_duration(text):
    """'1h' '1d' '43d' '90m' '2h30m' '1.5d' '1 week' '3 months' -> seconds (capped at 10 years).
    A bare number means minutes. 'forever' / 'permanent' -> the cap. Returns None when it cannot be read."""
    s = str(text or "").strip().lower().replace(",", " ")
    if not s:
        return None
    if s in ("forever", "permanent", "permanently", "always", "inf", "infinite"):
        return MAX_BLOCK_SECS
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        total = float(s) * 60
    else:
        if _DUR_RE.sub("", s).strip():
            return None
        total = 0.0
        for num, unit in _DUR_RE.findall(s):
            mult = _DUR_UNITS.get(unit)
            if mult is None:
                return None
            total += float(num) * mult
    if total <= 0:
        return None
    return int(min(total, MAX_BLOCK_SECS))


def _bk(model_name) -> str:
    """Block-table key of a model name: 'models/Gemini-3.5-Flash' and 'gemini-3.5-flash' are the same model."""
    return str(model_name or "").strip().split("/")[-1].lower()


def _model_block_left(model_name) -> float:
    """Seconds left of a manual block on this model (0 = not blocked). Cheap, lock-free read (hot path)."""
    b = MODEL_BLOCKS.get(_bk(model_name))
    if not b:
        return 0.0
    left = b["until"] - time.time()
    if left <= 0:
        MODEL_BLOCKS.pop(_bk(model_name), None)      # expired -> unblocked (the Mongo TTL index removes the stored copy)
        return 0.0
    return left


def _is_model_blocked(model_name) -> bool:
    return _model_block_left(model_name) > 0


def _model_blocks_view():
    """List for the dashboard / API, soonest-ending first."""
    now = time.time()
    out = []
    for b in list(MODEL_BLOCKS.values()):
        left = b["until"] - now
        if left > 0:
            out.append({"model": b["model"], "seconds_left": int(left), "until": b["until"], "since": b.get("since"),
                        "until_ist": datetime.datetime.fromtimestamp(b["until"], IST).strftime("%Y-%m-%d %H:%M IST")
                                     if b["until"] < 4_000_000_000 else "forever",
                        "reason": b.get("reason", ""), "forever": left > MAX_BLOCK_SECS - 86400})
    out.sort(key=lambda x: x["seconds_left"])
    return out


_blk_coll_cache = None
_blk_coll_lock = threading.Lock()
_blk_io_lock = threading.Lock()


def _blocks_coll():
    """MongoDB collection for blocks (same database as Node, MONGO_URI). None when MONGO_URI is not set."""
    global _blk_coll_cache
    with _blk_coll_lock:
        if _blk_coll_cache is None:
            uri = os.environ.get("MONGO_URI", "")
            if not uri:
                return None
            from pymongo import MongoClient
            client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
            coll = client.get_database(client.get_default_database(default="test").name)[BLOCKS_COLLECTION]
            try:
                coll.create_index("expireAt", expireAfterSeconds=0)     # Mongo deletes a block by itself when it ends
            except Exception as e:
                print(f"[MODEL BLOCK] TTL index failed: {e}")
            _blk_coll_cache = coll
        return _blk_coll_cache


def _blocks_save_file():
    try:
        with state_lock:
            snap = {k: dict(v) for k, v in MODEL_BLOCKS.items() if v["until"] > time.time()}
        tmp = BLOCKS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f)
        os.replace(tmp, BLOCKS_FILE)
    except Exception as e:
        print(f"[MODEL BLOCK] file save failed: {e}")


def _blocks_persist(op, bk=None):
    """Background write of one change ('set' bk / 'del' bk / 'clear'). Never blocks or breaks a request."""
    def _run():
        with _blk_io_lock:
            _blocks_save_file()
            try:
                coll = _blocks_coll()
                if coll is None:
                    return
                if op == "set":
                    b = MODEL_BLOCKS.get(bk)
                    if b:
                        coll.replace_one({"_id": bk}, {"_id": bk, "model": b["model"], "until": b["until"], "since": b["since"],
                                                       "reason": b.get("reason", ""),
                                                       "expireAt": datetime.datetime.fromtimestamp(min(b["until"], 4_000_000_000), datetime.timezone.utc)},
                                         upsert=True)
                elif op == "del":
                    coll.delete_one({"_id": bk})
                elif op == "clear":
                    coll.delete_many({})
            except Exception as e:
                print(f"[MODEL BLOCK] MongoDB save failed (still kept in memory + file): {e}")
    threading.Thread(target=_run, daemon=True).start()


def _blocks_merge(rows):
    now = time.time()
    n = 0
    with state_lock:
        for r in rows:
            try:
                bk = _bk(r.get("model") or r.get("_id"))
                until = float(r["until"])
                if not bk or until <= now:
                    continue
                cur = MODEL_BLOCKS.get(bk)
                if cur is None or float(r.get("since") or 0) >= float(cur.get("since") or 0):
                    MODEL_BLOCKS[bk] = {"model": str(r.get("model") or bk), "until": until,
                                        "since": float(r.get("since") or now), "reason": str(r.get("reason") or "")}
                    n += 1
            except Exception:
                continue
    return n


def _blocks_load():
    """Startup: file first (fast, local), then MongoDB in the background (retries until it answers)."""
    try:
        with open(BLOCKS_FILE, encoding="utf-8") as f:
            _blocks_merge(list(json.load(f).values()))
    except (OSError, ValueError):
        pass
    if not os.environ.get("MONGO_URI"):
        return
    def _bg():
        for _ in range(20):
            try:
                coll = _blocks_coll()
                n = _blocks_merge(list(coll.find({"until": {"$gt": time.time()}})))
                print(f"[MODEL BLOCK] loaded {n} block(s) from MongoDB")
                return
            except Exception as e:
                print(f"[MODEL BLOCK] MongoDB load failed, retrying in 30s: {e}")
                time.sleep(30)
    threading.Thread(target=_bg, daemon=True).start()

# ─── Persistent model list (dashboard "➕ Add model", POST /model_config, POST /add) ──────────────────────
# Models added / edited on the dashboard are saved in MongoDB (collection wapi_custom_models) with a JSON file as
# a fallback, and are re-applied on every start, so they survive restarts / redeploys together with their RPM and RPD.
# A saved entry for a model that is also in GEMINI_MODELS overrides that model's limits; deleting the saved entry
# restores the GEMINI_MODELS values. Models that exist only in the saved list are removed from routing on delete.
ENV_MODELS = [dict(m) for m in MODELS]          # snapshot of GEMINI_MODELS (env), taken before any saved change
CUSTOM_MODELS_COLLECTION = os.environ.get("CUSTOM_MODELS_COLLECTION", "wapi_custom_models")
CUSTOM_MODELS_FILE = os.environ.get("CUSTOM_MODELS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "custom_models.json"))
CUSTOM_CFG: dict = {}       # model key (lower-case) -> {"name", "rpm", "rpd", "added", "updated"}
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,99}$")
_cfg_io_lock = threading.Lock()
_KEEP = object()            # "argument not given -> keep the current value" (None = "use the default")


def _cfg_clean_name(raw):
    """'models/gemini-x' -> 'gemini-x'. None when the name is not usable (spaces, ':', ',' ...)."""
    n = str(raw or "").strip()
    if n.lower().startswith("models/"):
        n = n[7:]
    if not _MODEL_NAME_RE.match(n) or _bk(n) in _GENERIC_MODEL_ALIASES:
        return None
    return n


def _cfg_int(v, lo, hi):
    try:
        f = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    if f != int(f) or not (lo <= int(f) <= hi):
        return None
    return int(f)


def _cfg_apply(name, rpm, rpd, tpm=None, timeout=_KEEP, reasoning=_KEEP):
    """Put the model in the routing list (or update its limits). Returns True when a new entry was created.
    tpm=None keeps the model's current TPM limit (new model: TPM_DEFAULT).
    timeout: seconds this model may stay silent before the request is cut (its OWN timeout). None = use the dashboard
    default timeout; _KEEP = leave as it is."""
    bk = _bk(name)
    with state_lock:
        ex = next((m for m in MODELS if _bk(m["name"]) == bk), None)
        if ex is not None:
            ex["rpm"], ex["rpd"] = int(rpm), int(rpd)
            if tpm is not None:
                ex["tpm"] = int(tpm)
            if timeout is not _KEEP:
                if timeout:
                    ex["timeout"] = int(timeout)
                else:
                    ex.pop("timeout", None)
            if reasoning is not _KEEP:          # this model's own thinking level (None = dashboard default)
                if reasoning:
                    ex["reasoning"] = reasoning
                else:
                    ex.pop("reasoning", None)
            return False
        nm = {"name": name, "rpm": int(rpm), "rpd": int(rpd), "tpm": int(tpm) if tpm is not None else TPM_DEFAULT}
        if timeout is not _KEEP and timeout:
            nm["timeout"] = int(timeout)
        if reasoning is not _KEEP and reasoning:
            nm["reasoning"] = reasoning
        MODELS.append(nm)
        return True


def _m_tpm(m) -> int:
    """TPM limit (tokens per minute, per key) of a model dict."""
    try:
        return max(1, int((m or {}).get("tpm") or TPM_DEFAULT))
    except (TypeError, ValueError):
        return TPM_DEFAULT


def _cfg_remove(name):
    """Undo a saved entry: env models get their GEMINI_MODELS limits back, the others leave the routing list."""
    bk = _bk(name)
    with state_lock:
        env = next((m for m in ENV_MODELS if _bk(m["name"]) == bk), None)
        ex = next((m for m in MODELS if _bk(m["name"]) == bk), None)
        if env is not None:
            if ex is not None:
                ex["rpm"], ex["rpd"], ex["tpm"] = env["rpm"], env["rpd"], _m_tpm(env)
                ex.pop("timeout", None)          # back to the default timeout
                ex.pop("reasoning", None)        # back to the default thinking level
            else:
                MODELS.append(dict(env))
            return "reset"
        if ex is not None and len(MODELS) > 1:
            MODELS.remove(ex)
            return "removed"
        return "kept"       # never remove the last model


def _cfg_save_file():
    try:
        with state_lock:
            snap = {k: dict(v) for k, v in CUSTOM_CFG.items()}
        tmp = CUSTOM_MODELS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f)
        os.replace(tmp, CUSTOM_MODELS_FILE)
    except Exception as e:
        print(f"[MODEL CFG] file save failed: {e}")


def _cfg_coll():
    c = _blocks_coll()          # same MongoDB database as the blocks
    return None if c is None else c.database[CUSTOM_MODELS_COLLECTION]


def _cfg_persist(op, bk):
    """Background write of one change ('set' bk / 'del' bk). Never blocks or breaks a request."""
    def _run():
        with _cfg_io_lock:
            _cfg_save_file()
            try:
                coll = _cfg_coll()
                if coll is None:
                    return
                if op == "set":
                    r = CUSTOM_CFG.get(bk)
                    if r:
                        coll.replace_one({"_id": bk}, dict(r, _id=bk), upsert=True)
                elif op == "del":
                    coll.delete_one({"_id": bk})
            except Exception as e:
                print(f"[MODEL CFG] MongoDB save failed (still kept in memory + file): {e}")
    threading.Thread(target=_run, daemon=True).start()


def _cfg_merge(rows):
    n = 0
    for r in rows:
        try:
            name = _cfg_clean_name(r.get("name") or r.get("_id"))
            rpm, rpd = _cfg_int(r.get("rpm"), 1, 1_000_000), _cfg_int(r.get("rpd"), 1, 100_000_000)
            tpm = _cfg_int(r.get("tpm"), 1, 1_000_000_000)      # older saved rows have none -> the model keeps its current TPM
            tmo = _cfg_int(r.get("timeout"), TIMEOUT_MIN, TIMEOUT_MAX)   # own timeout of the model; none = dashboard default
            rea = _clean_effort(r.get("reasoning"))                      # own thinking level; none = dashboard default
            if not name or rpm is None or rpd is None:
                continue
            bk = _bk(name)
            with state_lock:
                cur = CUSTOM_CFG.get(bk)
                if cur is not None and float(cur.get("updated") or 0) > float(r.get("updated") or 0):
                    continue
                CUSTOM_CFG[bk] = {"name": name, "rpm": rpm, "rpd": rpd,
                                  "added": float(r.get("added") or time.time()),
                                  "updated": float(r.get("updated") or time.time())}
                if tpm is not None:
                    CUSTOM_CFG[bk]["tpm"] = tpm
                if tmo is not None:
                    CUSTOM_CFG[bk]["timeout"] = tmo
                if rea is not None:
                    CUSTOM_CFG[bk]["reasoning"] = rea
            _cfg_apply(name, rpm, rpd, tpm, tmo, rea)
            n += 1
        except Exception:
            continue
    return n


def _cfg_load():
    """Startup: file first (fast, local), then MongoDB in the background (retries until it answers)."""
    try:
        with open(CUSTOM_MODELS_FILE, encoding="utf-8") as f:
            _cfg_merge(list(json.load(f).values()))
    except (OSError, ValueError):
        pass
    if not os.environ.get("MONGO_URI"):
        return
    def _bg():
        for _ in range(20):
            try:
                n = _cfg_merge(list(_cfg_coll().find({})))
                print(f"[MODEL CFG] loaded {n} saved model(s) from MongoDB; routing list now has {len(MODELS)} model(s)")
                return
            except Exception as e:
                print(f"[MODEL CFG] MongoDB load failed, retrying in 30s: {e}")
                time.sleep(30)
    threading.Thread(target=_bg, daemon=True).start()


def _cfg_save(name, rpm, rpd, tpm=None, timeout=_KEEP, reasoning=_KEEP):
    """Apply + remember one model (used by the dashboard, /model_config and /add). Returns True when it was new.
    timeout: _KEEP = unchanged, None = back to the default timeout, number = this model's own timeout (seconds)."""
    bk, now = _bk(name), time.time()
    with state_lock:
        prev = CUSTOM_CFG.get(bk)
        ex = next((m for m in MODELS if _bk(m["name"]) == bk), None)
        eff_tpm = int(tpm) if tpm is not None else int((prev or {}).get("tpm") or (_m_tpm(ex) if ex else TPM_DEFAULT))
        eff_tmo = (prev or {}).get("timeout") if timeout is _KEEP else timeout
        eff_rea = (prev or {}).get("reasoning") if reasoning is _KEEP else reasoning
        CUSTOM_CFG[bk] = {"name": name, "rpm": int(rpm), "rpd": int(rpd), "tpm": eff_tpm,
                          "added": (prev or {}).get("added", now), "updated": now}
        if eff_tmo:
            CUSTOM_CFG[bk]["timeout"] = int(eff_tmo)
        if eff_rea:
            CUSTOM_CFG[bk]["reasoning"] = eff_rea
    created = _cfg_apply(name, rpm, rpd, eff_tpm, (int(eff_tmo) if eff_tmo else None), (eff_rea or None))
    _cfg_persist("set", bk)
    return created


def _cfg_view():
    with state_lock:
        env = {_bk(m["name"]) for m in ENV_MODELS}
        return [{"name": m["name"], "rpm": m["rpm"], "rpd": m["rpd"], "tpm": _m_tpm(m), "timeout": (m.get("timeout") or None), "reasoning": (m.get("reasoning") or None), "saved": _bk(m["name"]) in CUSTOM_CFG,
                 "in_env": _bk(m["name"]) in env} for m in MODELS]


# ─── Conversation stickiness (fixes Gemini thought_signature 400s) ───────────
# Gemini 2.5/3 "thinking" models attach an encrypted thought_signature to
# function-call parts. That signature is only valid when it is echoed back
# to the SAME model (and same underlying key/project) that produced it. Our
# round-robin picks a fresh (key, model) on every incoming HTTP request --
# which is correct for independent, one-shot chats, but breaks any request
# that is a *continuation* of a tool-calling turn (an agent like Hermes
# sending the function result back): if that continuation lands on a
# different (key, model) than the one that emitted the function call, Gemini
# rejects it with "signature missing/mismatch" (400) and the agent's task
# stalls mid-execution.
#
# Fix: give each conversation a stable id and pin it to the (key, model)
# that handled its most recent successful turn, as long as that slot is
# still viable (not rate-limited / not broken). Independent conversations
# still spread freely across every key+model, so your overall quota usage
# is unaffected -- only steps *within* one tool-calling task stay glued to
# the same model.
CONV_STICKY_TTL = 3 * 60 * 60   # forget a caller's pin after 3h of no traffic
# A tool-call continuation WAITS this many seconds for the pinned (key, model) when it is only RPM-limited, instead of
# switching model (a switch loses that model's real thought_signature = some reasoning quality). 65 s > the 61 s RPM
# window, so a continuation normally always resumes on the same model. It switches only when the pinned slot is dead
# (daily limit / broken / blocked) or still unusable after this wait. 0 = switch at once (old behaviour).
STICKY_MAX_WAIT = float(os.environ.get("STICKY_MAX_WAIT", "65"))
conversation_sticky: dict = {}   # client_id -> (key, model_name, last_used_monotonic)

def _client_id_from_request(data: dict, remote_addr: str) -> str:
    """Identity used to pin a caller to one (key, model). Prefers an
    explicit id the client sends (session_id / user); otherwise falls back
    to the caller's IP. For a single-bot setup like Hermes → wapi, every
    call comes from the same IP anyway, so this behaves as one global pin --
    exactly what you want: whichever model is doing the current
    thinking/tool-call work stays fixed until its daily quota runs out."""
    explicit = data.get("_conv_hint")
    if explicit:
        return f"id:{explicit}"
    fp = ""
    try:   # first user message stays the same for every turn of one conversation
        first = next((m for m in (data.get("messages") or [])
                      if isinstance(m, dict) and m.get("role") == "user"), None)
        if first:
            c = first.get("content")
            if isinstance(c, list):
                c = " ".join(str(p.get("text", "")) for p in c if isinstance(p, dict))
            fp = hashlib.sha1(str(c or "")[:500].encode("utf-8", "replace")).hexdigest()[:12]
    except Exception:
        fp = ""
    return f"ip:{remote_addr or 'unknown'}" + (f":{fp}" if fp else "")

def _is_tool_continuation(messages: list) -> bool:
    """True if this request is continuing a function-calling turn (an
    assistant tool_calls message or a tool-result message is present) --
    i.e. it MUST stay on the (key, model) that started this turn, or Gemini
    will reject the thought_signature."""
    for m in messages:
        role = m.get("role")
        if role == "tool" or (role == "assistant" and m.get("tool_calls")):
            return True
    return False

def _prune_conv_sticky():
    cutoff = time.monotonic() - CONV_STICKY_TTL
    dead = [cid for cid, (_, _, ts) in conversation_sticky.items() if ts < cutoff]
    for cid in dead:
        conversation_sticky.pop(cid, None)

def _pin_hard_dead(key, model_name, model_dict, honor_block=True) -> bool:
    """True only for failures that CANNOT be waited out: this (key, model)
    is permanently incompatible or its daily (RPD) quota is gone for today.
    RPM being momentarily full is NOT included here -- that's what we wait
    on instead of switching (see acquire_sticky_slot_wait)."""
    if (key, model_name) in PERMANENTLY_BROKEN_MODELS: return True
    if honor_block and _is_model_blocked(model_name): return True   # manually blocked on the dashboard (auto requests only)
    if _is_daily_penalized(key, model_name): return True
    if not _rpd_available(key, model_name, model_dict["rpd"]): return True
    return False

def acquire_sticky_slot_wait(client_id: str, honor_block=True, est_tokens: int = 0, pool_key=None):
    """
    Resolve the pinned slot for this client, WAITING (not switching) while
    it's only RPM-limited, since RPM resets within ~60s and switching model
    mid-task would break the thought_signature.

    Returns one of:
      ("ok", key, model_dict)   -> reserved and ready to use
      ("exhausted", None, None) -> daily quota / permanent break: pin
                                    cleared, caller should surface an error
                                    to the user; their NEXT fresh message
                                    will get a brand-new pin
      ("busy", None, None)      -> still RPM-limited after STICKY_MAX_WAIT;
                                    pin is kept (not cleared) so the next
                                    retry can resume on it
      (None, None, None)        -> no pin exists yet for this client
    """
    _w_on, _w_max = _wait_cfg()
    # switch OFF (default): never wait for the pinned slot - if it is busy, normal routing picks a free slot at once.
    # switch ON: wait for it only if it frees up within wait_max seconds.
    deadline = time.monotonic() + (min(STICKY_MAX_WAIT, _w_max) if _w_on else 0.0)
    while True:
        with state_lock:
            _prune_conv_sticky()
            entry = conversation_sticky.get(client_id)
            if not entry:
                return (None, None, None)
            key, model_name, _ = entry
            if pool_key and _bk(model_name) not in _pool_members(pool_key):
                return (None, None, None)       # custom model: a pin on a model outside its list is not used (pin kept for other requests)
            model_dict = next((m for m in MODELS if m["name"] == model_name), None)

            if model_dict is None or _pin_hard_dead(key, model_name, model_dict, honor_block):
                conversation_sticky.pop(client_id, None)
                return ("exhausted", None, None)

            if _is_rpm_cooldown(key, model_name) or not _rpm_available(key, model_name, model_dict["rpm"]) \
                    or not _tpm_ok(key, model_name, _m_tpm(model_dict), est_tokens):
                rpm_blocked = True
                # how long until this pinned slot is usable again (cooldown AND RPM window)
                _now_m = time.monotonic()
                _free_in = max(0.0, rpm_cooldown.get((key, model_name), 0) - _now_m)
                _win = _prune_rpm(key, model_name)
                _eff = _effective_rpm(model_dict["rpm"])
                if len(_win) >= _eff:
                    _free_in = max(_free_in, _win[len(_win) - _eff] + RPM_WINDOW_SECS - _now_m)
                _free_in = max(_free_in, _tpm_free_in(key, model_name, _m_tpm(model_dict), est_tokens))
                if _free_in > max(0.0, deadline - _now_m):
                    # a long block (10 min 503 / 30 min 404 ...) cannot be waited out -> switch now, do not sit idle
                    return ("busy", None, None)
            else:
                rpm_blocked = False

            if not rpm_blocked:
                _record_request(key, model_name)
                _tpm_record(key, model_name, est_tokens)
                conversation_sticky[client_id] = (key, model_name, time.monotonic())
                return ("ok", key, model_dict)

        # RPM-limited only -- wait it out instead of switching models.
        if time.monotonic() >= deadline:
            return ("busy", None, None)
        time.sleep(1.0)

CONV_STICKY_MAX = int(os.environ.get("CONV_STICKY_MAX", "2000"))

def remember_sticky_slot(client_id: str, key: str, model_name: str):
    with state_lock:
        rate_strikes.pop((key, model_name), None)
        conversation_sticky[client_id] = (key, model_name, time.monotonic())
        # MEMORY: this dict used to be pruned only when a tool-continuation arrived, so every plain chat request
        # (a new ip+first-message fingerprint each time) added an entry that was never removed.
        if len(conversation_sticky) > CONV_STICKY_MAX:
            _prune_conv_sticky()
            if len(conversation_sticky) > CONV_STICKY_MAX:      # still too many -> drop the oldest ones
                for cid, _ in sorted(conversation_sticky.items(), key=lambda kv: kv[1][2])[:len(conversation_sticky) - CONV_STICKY_MAX]:
                    conversation_sticky.pop(cid, None)


# ─── thought_signature cache + injection (enables key/model switching) ───────
# Clients like Hermes drop `extra_content.google.thought_signature` from the
# assistant tool_calls they echo back. We capture it from every Google
# response, cache it by tool_call id, and put it back into the history
# before forwarding -- so the next step may run on ANY key/model.
SIG_CACHE_TTL = int(os.environ.get("SIG_CACHE_TTL", str(6 * 3600)))
# Dummy signature Google documents for history that has none (Gemini 3 only).
# Set env SIG_FALLBACK="" to disable.
SIG_FALLBACK = os.environ.get("SIG_FALLBACK", "skip_thought_signature_validator")
SIG_CACHE_MAX = int(os.environ.get("SIG_CACHE_MAX", "1500"))
# A REAL signature is only valid for the model that produced it. The cache therefore remembers the model, and a real
# signature is sent ONLY back to that same model; any other model gets the dummy (so switching models can no longer
# cause a signature 400). SIG_ALWAYS_DUMMY=1 goes further: Gemini 3+ models ALWAYS get the dummy, never a real one
# (zero signature errors, but the model loses its hidden "thinking" context between tool steps).
SIG_ALWAYS_DUMMY = os.environ.get("SIG_ALWAYS_DUMMY", "0") == "1"

def _gemini_major(model_name: str) -> int:
    """3 for gemini-3.x-..., 4 for gemini-4-hydrogen ... 0 when the name has no version (gemma, ...)."""
    m = re.match(r"gemini-(\d+)", str(model_name or "").strip().lower())
    return int(m.group(1)) if m else 0

def _sig_key(model_name, k) -> str:
    return f"{_bk(model_name)}|{k}"
sig_cache: dict = {}            # key -> (signature, monotonic_ts)
sig_lock = threading.Lock()

def _tc_fp(tc: dict):
    fn = tc.get("function") or {}
    name, args = fn.get("name") or "", fn.get("arguments") or ""
    try: args = json.dumps(json.loads(args), sort_keys=True)
    except Exception: pass
    return "fp:" + hashlib.sha1(f"{name}|{args}".encode()).hexdigest()

def _extract_sig(tc: dict):
    return (((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature"))

def _store_sig(tc: dict, model=None):
    sig = _extract_sig(tc)
    if not sig: return
    now = time.monotonic()
    with sig_lock:
        if len(sig_cache) > SIG_CACHE_MAX:
            cutoff = now - SIG_CACHE_TTL
            for k in [k for k, (_, ts) in sig_cache.items() if ts < cutoff]:
                sig_cache.pop(k, None)
            if len(sig_cache) > SIG_CACHE_MAX:             # all still fresh: evict the oldest (a signature is several KB)
                for k, _ in sorted(sig_cache.items(), key=lambda kv: kv[1][1])[:len(sig_cache) - SIG_CACHE_MAX + SIG_CACHE_MAX // 4]:
                    sig_cache.pop(k, None)
        if tc.get("id"): sig_cache[_sig_key(model, tc["id"])] = (sig, now)
        fn = tc.get("function") or {}
        if fn.get("name") and fn.get("arguments") is not None:
            sig_cache[_sig_key(model, _tc_fp(tc))] = (sig, now)

def _lookup_sig(tc: dict, model=None):
    """Real signature that THIS model produced for this tool call (None when another model made it)."""
    with sig_lock:
        for k in (tc.get("id"), _tc_fp(tc)):
            ck = _sig_key(model, k) if k else None
            if ck and ck in sig_cache and sig_cache[ck][1] > time.monotonic() - SIG_CACHE_TTL:
                return sig_cache[ck][0]
    return None

def capture_signatures(body: bytes, model=None):
    """Read a Google response (plain JSON or SSE) and cache tool-call signatures."""
    try:
        text = body.decode("utf-8", "replace")
        if text.lstrip().startswith("data:") or "\ndata:" in text:
            for line in text.splitlines():
                line = line.strip()
                if not line.startswith("data:") or line.endswith("[DONE]"): continue
                try: obj = json.loads(line[5:].strip())
                except Exception: continue
                for ch in obj.get("choices", []):
                    for tc in ((ch.get("delta") or {}).get("tool_calls") or []):
                        _store_sig(tc, model)
        else:
            obj = json.loads(text)
            for ch in obj.get("choices", []):
                for tc in ((ch.get("message") or {}).get("tool_calls") or []):
                    _store_sig(tc, model)
    except Exception as e:
        print(f"[SIG CAPTURE] {e}")

# ─── Responses-API / unknown-field normalization ──────────────────────────────
# Some clients (Hermes included) call POST /v1/responses instead of
# /v1/chat/completions once you pick a SPECIFIC model from the model list
# ("auto"/round-robin/reset stays on /v1/chat/completions -> that's why reset
# "worked"). The Responses API has a different shape: "input" instead of
# "messages", "instructions" instead of a system message, plus Responses-only
# fields like "include", "prompt_cache_key", "store", "previous_response_id",
# "text", "reasoning". Google's Gemini OpenAI-compat endpoint only implements
# classic Chat Completions and does strict schema validation -- any of those
# extra keys makes it reject the WHOLE request with 400 "Unknown name ...
# Cannot find field", even though model/messages were fine. Normalizing every
# incoming body into plain Chat Completions shape here fixes it permanently,
# no matter which endpoint/client/model sent the request.
CHAT_COMPLETIONS_ALLOWED_KEYS = {
    "model", "messages", "temperature", "top_p", "top_k", "max_tokens",
    "max_completion_tokens", "stream", "stream_options", "stop", "n",
    "presence_penalty", "frequency_penalty", "logit_bias", "seed",
    "tools", "tool_choice", "functions", "function_call",
    "response_format", "logprobs", "top_logprobs", "parallel_tool_calls",
    # Gemini thinking control (Google's OpenAI-compat docs): reasoning_effort = minimal|low|medium|high. Before this fix it was
    # silently stripped, so a client could never lower the thinking time. extra_body / google carry Gemini-only fields
    # (thinking_config ...) exactly as Google documents them (the OpenAI SDK merges extra_body into the top level).
    "reasoning_effort", "extra_body", "google",
    "_conv_hint",  # internal marker, stripped later in proxy_chat before forwarding
    "_wants_search",  # internal marker: the client asked for web search (see _extract_search_intent), stripped in proxy_chat
}

def _normalize_tools(tools):
    """Responses API sends function tools FLAT: {"type":"function","name":...,
    "description":...,"parameters":...,"strict":...} directly on the tool
    object. Chat Completions (what Gemini's compat layer expects) nests it:
    {"type":"function","function":{"name":...,"description":...,"parameters":...}}.
    Sending the flat shape is exactly what produced "Unknown name \"name\" at
    'tools[0]'" etc -- Gemini was looking for a "function" key that wasn't
    there. "strict" isn't forwarded at all; Gemini doesn't support it."""
    if not isinstance(tools, list):
        return tools
    fixed = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and "function" not in t and "name" in t:
            fn = {"name": t.get("name"), "description": t.get("description", "")}
            if "parameters" in t:
                fn["parameters"] = t["parameters"]
            fixed.append({"type": "function", "function": fn})
        else:
            fixed.append(t)
    return fixed

def _normalize_tool_choice(tc):
    """Same flat-vs-nested mismatch as tools, for tool_choice: Responses API
    sends {"type":"function","name":"foo"}; Chat Completions wants
    {"type":"function","function":{"name":"foo"}}."""
    if isinstance(tc, dict) and tc.get("type") == "function" and "function" not in tc and "name" in tc:
        return {"type": "function", "function": {"name": tc["name"]}}
    return tc

# ─── Web search ───────────────────────────────────────────────────────────────
# Gemini's OpenAI-compatible endpoint does NOT know OpenAI-style search tools ({"type":"web_search"},
# web_search_options, enable_search, OpenRouter "plugins" ...): it answers 400 "invalid tool type: web_search",
# and the old loop then retried that request on EVERY key/model (dozens of wasted calls).
# Now: (1) every search hint is removed from the body so it can never reach Gemini's compat layer, and
#      (2) if the client asked for search, the request is answered through Gemini's NATIVE generateContent API
#          with the Google Search tool, and converted back to a normal Chat Completions / Responses answer
#          (citations are returned as "annotations" + "citations"). Set ROUTER_WEB_SEARCH=0 to turn this off.
ROUTER_WEB_SEARCH = os.environ.get("ROUTER_WEB_SEARCH", "1") != "0"
SEARCH_TOOL_TYPES = {"web_search", "web_search_preview", "web_search_preview_2025_03_11", "google_search",
                     "google_search_retrieval", "browser_search", "web"}

def _extract_search_intent(data: dict) -> bool:
    """Removes every web-search hint from `data` (in place) and tells whether the client wanted search."""
    wants = False
    tools = data.get("tools")
    if isinstance(tools, list):
        keep = []
        for t in tools:
            if isinstance(t, dict) and (str(t.get("type", "")).lower() in SEARCH_TOOL_TYPES
                                        or "google_search" in t or "google_search_retrieval" in t):
                wants = True
                continue
            keep.append(t)
        if keep:
            data["tools"] = keep
        else:
            data.pop("tools", None)
            data.pop("tool_choice", None)
    if "web_search_options" in data:
        data.pop("web_search_options", None)
        wants = True
    if data.get("enable_search"):
        wants = True
    plugins = data.get("plugins")
    if isinstance(plugins, list) and any(isinstance(x, dict) and x.get("id") == "web" for x in plugins):
        wants = True
    return wants

def _oa_messages_to_gemini(messages):
    """Chat Completions messages -> (systemInstruction parts, contents). None when a message cannot be converted
    (tool calls / tool results / remote image urls): then the normal path is used (answer without search)."""
    system, contents = [], []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("tool", "function") or m.get("tool_calls"):
            return None
        c = m.get("content")
        parts = []
        if isinstance(c, str):
            if c.strip():
                parts.append({"text": c})
        elif isinstance(c, list):
            for part in c:
                if not isinstance(part, dict):
                    continue
                t = part.get("type")
                if t in ("text", "input_text", "output_text") and part.get("text"):
                    parts.append({"text": part["text"]})
                elif t == "image_url":
                    u = part.get("image_url")
                    u = u.get("url") if isinstance(u, dict) else u
                    mm = re.match(r"data:([^;]+);base64,(.+)$", u or "", re.S)
                    if not mm:
                        return None
                    parts.append({"inlineData": {"mimeType": mm.group(1), "data": mm.group(2)}})
        if not parts:
            continue
        if role in ("system", "developer"):
            system.extend(parts)
        else:
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
    if not contents:
        return None
    return system, contents

def _native_to_chat_completion(gj: dict, model: str):
    cands = gj.get("candidates") or []
    if not cands:
        return None
    cand = cands[0] or {}
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)).strip()
    if not text:
        return None
    chunks = ((cand.get("groundingMetadata") or {}).get("groundingChunks")) or []
    annotations, citations, seen = [], [], set()
    for ch in chunks:
        web = (ch or {}).get("web") or {}
        uri = web.get("uri")
        if not uri or uri in seen:
            continue
        seen.add(uri)
        citations.append(uri)
        annotations.append({"type": "url_citation", "url_citation": {"url": uri, "title": web.get("title", "")}})
    um = gj.get("usageMetadata") or {}
    fr = str(cand.get("finishReason", "STOP")).upper()
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": text, "annotations": annotations},
                     "finish_reason": "length" if fr == "MAX_TOKENS" else "stop"}],
        "citations": citations,
        "usage": {"prompt_tokens": um.get("promptTokenCount", 0),
                  "completion_tokens": um.get("candidatesTokenCount", 0),
                  "total_tokens": um.get("totalTokenCount", 0)},
    }

def search_via_native(data: dict, requested_model: str, is_responses_api: bool, client_stream_requested: bool):
    """Answers with Gemini's Google Search tool. Returns a Flask response, or None when the request cannot be answered
    this way (the caller then answers normally, without search). Never loops over the whole pool on a 400."""
    rf = data.get("response_format")
    if isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema"):
        return None   # JSON mode + Google Search are not allowed together on Gemini
    conv = _oa_messages_to_gemini(data.get("messages"))
    if conv is None:
        return None
    system, contents = conv
    gen = {}
    if data.get("temperature") is not None:
        gen["temperature"] = data["temperature"]
    if data.get("top_p") is not None:
        gen["topP"] = data["top_p"]
    mt = data.get("max_completion_tokens") or data.get("max_tokens")
    if mt:
        gen["maxOutputTokens"] = int(mt)
    payload = {"contents": contents, "tools": [{"google_search": {}}]}
    if system:
        payload["systemInstruction"] = {"parts": system}
    if gen:
        payload["generationConfig"] = gen

    tried = set()
    attempts = 0
    max_tries = min(8, max(2, len(API_KEYS) * max(1, len(MODELS))))
    while attempts < max_tries:
        slot = acquire_next_slot(requested_model, exclude=tried)
        if slot is None:
            return None
        _k_i, _m_i, key, model = slot
        actual_model = model["name"]
        tried.add((key, actual_model))
        attempts += 1
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{actual_model}:generateContent"
        try:
            resp = requests.post(url, json=payload, headers={"x-goog-api-key": key, "Content-Type": "application/json"}, timeout=120)
        except Exception as e:
            print(f"[SEARCH ERROR] key=…{key[-6:]} model={actual_model}: {e}")
            with state_lock:
                _apply_rpm_cooldown(key, actual_model, seconds=20)
            continue
        if resp.status_code == 200:
            try:
                chat = _native_to_chat_completion(resp.json(), actual_model)
            except Exception:
                chat = None
            if chat is None:      # blocked / empty answer: let another slot try
                continue
            if hasattr(g, "log_entry"):
                g.log_entry["status"] = f"200 Success ({actual_model}, web search)"
                g.log_entry["model"] = actual_model
                g.log_entry["route"] = "Gemini native search (Google Search tool) key …" + key[-4:] + " → " + actual_model
            with state_lock:
                metrics["successful_api_calls"] += 1
                _record_rpd_success(key, actual_model)
            if is_responses_api:
                rj = chat_completion_to_responses_json(chat, actual_model)
                if client_stream_requested:
                    return Response(responses_sse_stream(rj), mimetype="text/event-stream")
                return jsonify(rj)
            return jsonify(chat)
        err_text = ""
        try: err_text = resp.text.lower()
        except Exception: pass
        if resp.status_code in (429, 403):
            # The Google-Search tool has its OWN quota: its 429 says nothing about this key's normal chat quota, so it
            # sets no cooldown / daily lock at all - this slot is just skipped for this one search (see `tried`).
            with state_lock:
                metrics["rate_limit_hits"] += 1
            print(f"[SEARCH {resp.status_code}] key=…{key[-6:]} model={actual_model} -> next slot (no penalty, search quota only)")
            continue
        if resp.status_code in (500, 503):
            with state_lock:
                _apply_rpm_cooldown(key, actual_model, seconds=20)
            continue
        # 400 / 404 / others: this model or request does not support Google Search -> answer WITHOUT search (one call wasted, not sixty)
        print(f"[SEARCH {resp.status_code}] model={actual_model} cannot use Google Search ({err_text[:120]}) -> answering without search")
        return None
    return None

REASONING_LEVELS = ("minimal", "low", "medium", "high")


def _clean_effort(v):
    """Any client spelling -> one of minimal|low|medium|high, or None (unknown / not set).
    'none' -> minimal and 'xhigh' -> high, because Gemini 3 / 2.5-pro cannot switch thinking off or go higher."""
    if v is None or isinstance(v, bool):
        return None
    v = str(v).strip().lower()
    v = {"none": "minimal", "off": "minimal", "xhigh": "high", "max": "high"}.get(v, v)
    return v if v in REASONING_LEVELS else None


def _has_thinking_config(d: dict) -> bool:
    """Client already sent Gemini's own thinking_config (top level 'google' or extra_body.google). Google rejects it together
    with reasoning_effort, so then reasoning_effort must not be added."""
    for g_ in (d.get("google"), (d.get("extra_body") or {}).get("google") if isinstance(d.get("extra_body"), dict) else None):
        if isinstance(g_, dict) and g_.get("thinking_config"):
            return True
    return False


def normalize_to_chat_completions(data: dict) -> dict:
    """Accepts either a normal Chat Completions body OR a Responses-API body
    and returns something Gemini's /v1beta/openai/chat/completions accepts."""
    data = dict(data)
    wants_search = _extract_search_intent(data)

    if "tools" in data:
        data["tools"] = _normalize_tools(data["tools"])
    if "tool_choice" in data:
        data["tool_choice"] = _normalize_tool_choice(data["tool_choice"])

    if "messages" not in data and "input" in data:
        raw_input = data.pop("input")
        if isinstance(raw_input, str):
            data["messages"] = [{"role": "user", "content": raw_input}]
        elif isinstance(raw_input, list):
            msgs = []
            for item in raw_input:
                if isinstance(item, dict) and "role" in item:
                    content = item.get("content")
                    if isinstance(content, list):  # Responses API content parts
                        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
                    msgs.append({"role": item["role"], "content": content})
            data["messages"] = msgs
        else:
            data["messages"] = []

    instructions = data.pop("instructions", None)
    if instructions:
        data["messages"] = [{"role": "system", "content": instructions}] + data.get("messages", [])

    # Responses-API style  "reasoning": {"effort": "low"}  ->  reasoning_effort
    _rz = data.get("reasoning")
    if isinstance(_rz, dict) and data.get("reasoning_effort") is None and _rz.get("effort") is not None:
        data["reasoning_effort"] = _rz.get("effort")
    if "reasoning_effort" in data:
        _eff = _clean_effort(data.get("reasoning_effort"))
        if _eff:
            data["reasoning_effort"] = _eff
        else:
            data.pop("reasoning_effort", None)
    out = {k: v for k, v in data.items() if k in CHAT_COMPLETIONS_ALLOWED_KEYS}
    if wants_search:
        out["_wants_search"] = True
    return out

# ─── Responses-API response reconstruction ────────────────────────────────────
# Fixing the REQUEST shape (above) was step 1. Step 2: when the caller hit
# /v1/responses, Gemini still answers in plain Chat-Completions JSON/SSE --
# a totally different event protocol than the Responses API stream a
# Responses-API client (Hermes/Codex) is parsing. Relaying Gemini's stream
# unchanged meant the client waited forever for a Responses-shaped terminal
# event ("response.completed") that would never arrive -> "Codex Responses
# stream did not emit a terminal response". Fix: for /v1/responses we always
# call Gemini with stream forced OFF (one complete JSON back, no partial-SSE
# translation needed), rebuild a real Responses-API object from it, and if
# the ORIGINAL caller wanted streaming we emit our own minimal-but-valid
# Responses SSE stream that is guaranteed to end with response.completed.
def _gemini_choice_to_responses_output(choice: dict) -> list:
    msg = (choice or {}).get("message") or {}
    items = []
    content_text = msg.get("content") or ""
    anns = []
    for a in (msg.get("annotations") or []):
        uc = (a or {}).get("url_citation") or {}
        if uc.get("url"):
            anns.append({"type": "url_citation", "url": uc["url"], "title": uc.get("title", "")})
    if anns:   # the answer was produced with web search
        items.append({"type": "web_search_call", "id": f"ws_{uuid.uuid4().hex[:24]}", "status": "completed"})
    if content_text:
        items.append({
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": content_text, "annotations": anns}],
        })
    for tc in (msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        items.append({
            "type": "function_call",
            "id": f"fc_{uuid.uuid4().hex[:24]}",
            "call_id": tc.get("id") or f"call_{uuid.uuid4().hex[:24]}",
            "name": fn.get("name", ""),
            "arguments": fn.get("arguments", "{}"),
            "status": "completed",
        })
    return items

def chat_completion_to_responses_json(gemini_json: dict, model: str) -> dict:
    choices = gemini_json.get("choices") or [{}]
    output = _gemini_choice_to_responses_output(choices[0])
    text_parts = [it["content"][0]["text"] for it in output if it["type"] == "message"]
    return {
        "id": gemini_json.get("id") or f"resp_{uuid.uuid4().hex[:24]}",
        "object": "response",
        "created_at": gemini_json.get("created", int(time.time())),
        "status": "completed",
        "model": model,
        "output": output,
        "output_text": "".join(text_parts),
        "usage": gemini_json.get("usage", {}),
    }

def responses_sse_stream(resp_json: dict):
    """Minimal-but-valid Responses-API SSE stream. Always ends with the
    response.completed terminal event -- that guarantee is the actual fix."""
    yield f"event: response.created\ndata: {json.dumps({'type': 'response.created', 'response': resp_json})}\n\n"
    for item in resp_json["output"]:
        if item["type"] == "message":
            text = item["content"][0]["text"]
            yield (f"event: response.output_text.delta\ndata: "
                   f"{json.dumps({'type': 'response.output_text.delta', 'item_id': item['id'], 'delta': text})}\n\n")
    yield f"event: response.completed\ndata: {json.dumps({'type': 'response.completed', 'response': resp_json})}\n\n"
    yield "data: [DONE]\n\n"

class _GuardedIter:
    """Wraps a generator so `on_close` ALWAYS runs when the response is closed.
    MEMORY/SOCKET LEAK FIX: closing a generator that was never started does NOT run its `finally:` block, so when a
    client disconnected before the first chunk the upstream connection (and the WebAI account's in-flight slot)
    stayed open forever. Werkzeug calls .close() on the response iterable -> this object cleans up in every case."""
    def __init__(self, gen, on_close):
        self._gen, self._on_close, self._done = gen, on_close, False

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._gen)
        except BaseException:
            self._finish()
            raise

    def close(self):
        try:
            close = getattr(self._gen, "close", None)
            if close:
                close()
        finally:
            self._finish()

    def _finish(self):
        if not self._done:
            self._done = True
            try:
                self._on_close()
            except Exception:
                pass


def _drain_close(resp):
    """A failed upstream answer (429/5xx/400...) is read completely and its connection returned/closed right away.
    Responses opened with stream=True that were only `continue`d past used to stay open until garbage collection."""
    try:
        resp.content          # read the (small) error body so .text / .content still work afterwards
    except Exception:
        pass
    try:
        resp.close()
    except Exception:
        pass


def _log_done(log_entry, log_start):
    """The answer is finished (or the client left): total time = request arrival -> now. Never raises."""
    try:
        if log_entry is not None:
            log_entry["streaming"] = False
            if log_start is not None:
                log_entry["response_ms"] = round((time.monotonic() - log_start) * 1000)
    except Exception:
        pass


def _stream_gemini_sse(resp, log_entry=None, log_start=None, model=None):
    """Streams Gemini SSE chunks immediately to the client without buffering resp.content,
    while capturing tool_call thought_signatures on the fly as lines arrive."""
    sig_buf = b""
    try:
        for chunk in resp.iter_content(chunk_size=None):
            if not chunk:
                continue
            sig_buf += chunk
            if b"\n" in sig_buf:
                *lines, sig_buf = sig_buf.split(b"\n")
                for ln in lines:
                    if b"thought_signature" in ln or b"tool_calls" in ln:
                        capture_signatures(ln, model)
                    if b'prompt_tokens' in ln or b'promptTokenCount' in ln:
                        try:
                            _tok_usage_from(json.loads(ln.decode("utf-8", "replace").split("data:", 1)[-1].strip()), log_entry)
                        except Exception:
                            pass
            yield chunk
        if sig_buf and (b"thought_signature" in sig_buf or b"tool_calls" in sig_buf):
            capture_signatures(sig_buf, model)
    finally:
        try:
            resp.close()
        except Exception:
            pass
        _log_done(log_entry, log_start)

def _finalize_success_response(resp, is_responses_api: bool, actual_model: str, client_stream_requested: bool):
    """Build the Response for a 200 from Gemini. Plain /v1/chat/completions
    streaming calls are relayed chunk-by-chunk immediately (never buffered via resp.content).
    /v1/responses calls get converted into a real Responses-API object (see above)."""
    _trail(f"200 OK from {actual_model}")
    excluded = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
    if not is_responses_api:
        out_headers = [(n, v) for n, v in resp.raw.headers.items() if n.lower() not in excluded]
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if client_stream_requested or "text/event-stream" in ctype:
            out_headers = [(n, v) for n, v in out_headers if n.lower() not in ('cache-control', 'x-accel-buffering')]
            out_headers.append(('Cache-Control', 'no-cache, no-store, no-transform'))
            out_headers.append(('X-Accel-Buffering', 'no'))
            log_entry = getattr(g, "log_entry", None)
            log_start = getattr(g, "_log_start", None)
            if log_entry is not None:
                log_entry["streaming"] = True
            return Response(_GuardedIter(_stream_gemini_sse(resp, log_entry, log_start, actual_model), lambda: (resp.close(), _log_done(log_entry, log_start))), resp.status_code, out_headers)
        body = resp.content
        capture_signatures(body, actual_model)
        try:
            _tok_usage_from(json.loads(body.decode("utf-8", "replace")), getattr(g, "log_entry", None))
        except Exception:
            pass
        return Response(body, resp.status_code, out_headers)
    body = resp.content
    capture_signatures(body, actual_model)
    try:
        gemini_json = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        out_headers = [(n, v) for n, v in resp.raw.headers.items() if n.lower() not in excluded]
        return Response(body, resp.status_code, out_headers)
    _tok_usage_from(gemini_json, getattr(g, "log_entry", None))
    responses_json = chat_completion_to_responses_json(gemini_json, actual_model)
    if client_stream_requested:
        return Response(responses_sse_stream(responses_json), mimetype="text/event-stream")
    return jsonify(responses_json)

def _apply_reasoning(payload: dict, model_name: str, drop: bool = False) -> dict:
    """Thinking level for ONE upstream call. Priority: what the client sent > the model's own level (dashboard, Limits)
    > the dashboard default. Only gemini-* models think (gemma does not -> never sent there). Google rejects
    reasoning_effort together with thinking_config, so nothing is added when the client uses thinking_config."""
    if drop or not str(model_name or "").startswith("gemini-") or _has_thinking_config(payload):
        payload.pop("reasoning_effort", None)
        return payload
    if _clean_effort(payload.get("reasoning_effort")) is None:
        payload.pop("reasoning_effort", None)
        eff = _model_reasoning(model_name) or _clean_effort(ROUTING.get("reasoning"))
        if eff:
            payload["reasoning_effort"] = eff
    return payload


def prepare_payload(data: dict, model_name: str, force_dummy: bool = False, no_reasoning: bool = False) -> dict:
    """Copy of the request with signatures fixed up for the chosen model.
    - gemini-*  : restore the cached real signature; dummy if none cached
                  (dummy is only used for gemini-3*, where it is required).
    - others    : (gemma) REAL signatures are rejected (400) and none gives a
                  500, but the dummy is accepted -> always send the dummy.
    - force_dummy: used by the self-heal retry after a signature 400."""
    payload = dict(data)
    msgs = copy.deepcopy(data.get("messages") or [])
    is_gemini = model_name.startswith("gemini-")
    is_g3 = _gemini_major(model_name) >= 3          # gemini-3.x AND gemini-4-... and later: the dummy is required there

    def put_dummy(tcs):
        for tc in tcs: tc.pop("extra_content", None)
        if SIG_FALLBACK:
            tcs[0]["extra_content"] = {"google": {"thought_signature": SIG_FALLBACK}}

    for m in msgs:
        tcs = m.get("tool_calls") if m.get("role") == "assistant" else None
        if not tcs: continue
        if force_dummy or not is_gemini or (SIG_ALWAYS_DUMMY and is_g3):
            put_dummy(tcs)
            continue
        for tc in tcs:
            if not _extract_sig(tc):
                sig = _lookup_sig(tc, model_name)
                if sig:
                    tc.setdefault("extra_content", {}).setdefault("google", {})["thought_signature"] = sig
        if is_g3 and SIG_FALLBACK and not any(_extract_sig(tc) for tc in tcs):
            tcs[0].setdefault("extra_content", {}).setdefault("google", {})["thought_signature"] = SIG_FALLBACK
    payload["messages"] = msgs
    return _apply_reasoning(payload, model_name, drop=no_reasoning)

def _heal_signature(resp, url, headers, data, model_name, rt=None):
    """If Google says the signature is missing/invalid, retry ONCE on the same
    key+model with the dummy signature instead of failing the user."""
    try:
        if resp.status_code == 400 and "thought_signature" in resp.text.lower():
            print(f"[SIG HEAL] {model_name}: signature 400 -> retrying with dummy signature")
            _drain_close(resp)
            return requests.post(url, json=prepare_payload(data, model_name, force_dummy=True),
                                 headers=headers, stream=True, timeout=(GEMINI_CONNECT_TIMEOUT, rt or _read_timeout(model_name)))
        if resp.status_code == 400:
            _t = resp.text.lower()
            if ("reasoning" in _t or "thinking" in _t) and "reasoning_effort" in prepare_payload(data, model_name):
                print(f"[THINK HEAL] {model_name}: 400 about thinking -> retrying once without reasoning_effort")
                _drain_close(resp)
                return requests.post(url, json=prepare_payload(data, model_name, no_reasoning=True),
                                     headers=headers, stream=True, timeout=(GEMINI_CONNECT_TIMEOUT, rt or _read_timeout(model_name)))
    except Exception as e:
        print(f"[SIG HEAL ERROR] {e}")
    return resp

# Last RPD reset date (IST)
_last_rpd_reset = datetime.datetime.now(GOOGLE_TZ).strftime("%Y-%m-%d")   # Google day (midnight Pacific = 13:30 IST)

def _today_ist():
    """The current GOOGLE day (name kept for compatibility). Google's daily quota resets at midnight Pacific
    (13:30 IST in winter, 12:30 IST in summer), so the RPD counter and the per-day usage use that day, not IST."""
    return datetime.datetime.now(GOOGLE_TZ).strftime("%Y-%m-%d")

def _maybe_reset_rpd():
    """Reset RPD counts when the Google day changes (midnight Pacific). Call inside state_lock."""
    global _last_rpd_reset
    today = _today_ist()
    if today != _last_rpd_reset:
        print(f"[RPD RESET] Google day changed (midnight Pacific) - clearing all RPD counts (was {_last_rpd_reset})")
        rpd_count.clear()
        # Daily penalties are NOT cleared here any more: each one expires at the time Google said (see
        # _apply_daily_penalty), and Google's quota does not reset at midnight IST.
        _last_rpd_reset = today

# ─── Requests per day, per key and model (shown on /logs; only TODAY + YESTERDAY are kept) ───────────────────
# Counted at the same place as the RPD counter (_record_rpd_success = a confirmed 200 from Google), so the numbers
# match what is used against RPD. Saved in MongoDB (collection wapi_usage_daily, one document per IST day, API keys are
# stored only as a short hash) so a restart / redeploy does not lose today's count; documents older than yesterday are
# deleted. The day changes at midnight IST. After a restart today's saved count is also put back into the RPD counter.
USAGE_COLLECTION = os.environ.get("USAGE_COLLECTION", "wapi_usage_daily")
USAGE_FLUSH_SECS = float(os.environ.get("USAGE_FLUSH_SECS", "15"))
USAGE: dict = {}                    # "YYYY-MM-DD" -> {(key hash, model name): requests}
_usage_lock = threading.Lock()
_usage_dirty = False
_usage_loaded = threading.Event()


def _kid(key) -> str:
    return hashlib.sha256(str(key).encode()).hexdigest()[:12]


def _yesterday_ist():
    return (datetime.datetime.now(GOOGLE_TZ) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")


def _usage_add(key, model_name):
    global _usage_dirty
    day = _today_ist()
    with _usage_lock:
        d = USAGE.setdefault(day, {})
        k = (_kid(key), str(model_name))
        d[k] = d.get(k, 0) + 1
        if len(USAGE) > 2:
            keep = _yesterday_ist()
            for old in [x for x in USAGE if x < keep]:
                USAGE.pop(old, None)
        _usage_dirty = True


def _usage_view():
    """{"today", "yesterday", "models": {model: {"today": n, "yesterday": n, "rows": [{key, today, yesterday}]}}}"""
    today, yday = _today_ist(), _yesterday_ist()
    with _usage_lock:
        t = {(kid, _bk(m)): n for (kid, m), n in USAGE.get(today, {}).items()}
        y = {(kid, _bk(m)): n for (kid, m), n in USAGE.get(yday, {}).items()}
    keys = [(_kid(k), "..." + k[-4:]) for k in list(API_KEYS)]
    out = {}
    for m in list(MODELS):
        bk, rows, tt, ty = _bk(m["name"]), [], 0, 0
        for kid, label in keys:
            a, b = t.get((kid, bk), 0), y.get((kid, bk), 0)
            rows.append({"key": label, "today": a, "yesterday": b})
            tt += a
            ty += b
        out[m["name"]] = {"today": tt, "yesterday": ty, "rows": rows}
    return {"today": today, "yesterday": yday, "models": out}


def _usage_coll():
    c = _blocks_coll()          # same MongoDB database as the blocks
    return None if c is None else c.database[USAGE_COLLECTION]


def _usage_flush():
    global _usage_dirty
    if not _usage_loaded.is_set():
        return                  # never overwrite the saved days before they were read back
    coll = _usage_coll()
    if coll is None:
        return
    keep = _yesterday_ist()
    with _usage_lock:
        snap = {day: [{"k": k, "m": m, "n": n} for (k, m), n in d.items()] for day, d in USAGE.items() if day >= keep}
        _usage_dirty = False
    try:
        for day, rows in snap.items():
            coll.replace_one({"_id": day}, {"_id": day, "rows": rows, "updated": time.time()}, upsert=True)
        coll.delete_many({"_id": {"$lt": keep}})
    except Exception as e:
        _usage_dirty = True
        print(f"[USAGE] MongoDB save failed, will retry: {e}")


def _usage_load():
    if not os.environ.get("MONGO_URI"):
        return
    def _bg():
        for _ in range(40):
            try:
                docs = list(_usage_coll().find({"_id": {"$gte": _yesterday_ist()}}))      # read first, apply once
                today, n = _today_ist(), 0
                with _usage_lock:
                    for doc in docs:
                        d = USAGE.setdefault(str(doc["_id"]), {})
                        for r in doc.get("rows", []):
                            kk = (str(r["k"]), str(r["m"]))
                            d[kk] = d.get(kk, 0) + int(r["n"])
                            n += 1
                    cur = dict(USAGE.get(today, {}))
                by_kid = {_kid(k): k for k in API_KEYS}
                with state_lock:
                    for (kid, m), c in cur.items():
                        if kid in by_kid:
                            rpd_count[(by_kid[kid], m)] = max(rpd_count.get((by_kid[kid], m), 0), c)
                _usage_loaded.set()
                print(f"[USAGE] loaded {n} saved row(s) from MongoDB (today + yesterday)")
                return
            except Exception as e:
                print(f"[USAGE] MongoDB load failed, retrying in 30s: {e}")
                time.sleep(30)
    threading.Thread(target=_bg, daemon=True, name="usage-load").start()

    def _loop():
        while True:
            time.sleep(USAGE_FLUSH_SECS)
            if _usage_dirty:
                _usage_flush()
    threading.Thread(target=_loop, daemon=True, name="usage-flush").start()
    import atexit
    atexit.register(_usage_flush)


def _get_key(key, model_name, d, default_factory):
    k = (key, model_name)
    if k not in d:
        d[k] = default_factory()
    return d[k]

def _prune_rpm(key, model_name):
    window = _get_key(key, model_name, rpm_window, deque)
    cutoff = time.monotonic() - RPM_WINDOW_SECS
    while window and window[0] < cutoff:
        window.popleft()
    return window

def _rpm_available(key, model_name, rpm_limit):
    window = _prune_rpm(key, model_name)

    # 60s sliding-window check — this is the ONLY guard needed.
    # The old code also added a per-request spacing rule
    # (e.g. 13 s between requests for a 5-RPM model). With 12 keys × 6
    # models the pool has 72 slots; spacing one slot out blocks ALL of them
    # simultaneously when requests arrive in a burst, making the router
    # return None and send a 429 to the user even though the aggregate
    # quota has barely been touched. Removing the spacing rule and relying
    # on the window count alone is correct: the 60-second window
    # automatically limits throughput to `effective_limit` RPM without
    # needlessly serialising bursts across unrelated (key, model) pairs.
    return len(window) < _effective_rpm(rpm_limit)

# TPM window: (key, model_name) -> deque of (monotonic ts, tokens). Filled when a request is sent to that slot (estimated input
# tokens of the request), the entry is removed again when Google did not take the request (429 / 5xx / network error).
tpm_window: dict = {}
tpm_total: dict = {}      # (key, model_name) -> tokens successfully sent since the process started (statistics)

def _tpm_prune(key, model_name):
    window = _get_key(key, model_name, tpm_window, deque)
    cutoff = time.monotonic() - RPM_WINDOW_SECS
    while window and window[0][0] < cutoff:
        window.popleft()
    return window

def _tpm_used(key, model_name) -> int:
    return sum(t for _, t in _tpm_prune(key, model_name))

def _tpm_ok(key, model_name, tpm_limit, est) -> bool:
    """Does a request of `est` tokens fit into this slot's per-minute token budget right now?
    An EMPTY window always says yes: a single request bigger than the whole limit is left to Google (it answers with its own
    429, which is handled), because our token count is only an estimate and must never make a request impossible."""
    if not est:
        return True
    used = _tpm_used(key, model_name)
    return used == 0 or used + est <= tpm_limit

def _tpm_free_in(key, model_name, tpm_limit, est) -> float:
    """Seconds until `est` tokens fit into this slot's budget (0 = now)."""
    if not est:
        return 0.0
    window = _tpm_prune(key, model_name)
    used = sum(t for _, t in window)
    need = used + est - tpm_limit
    if used == 0 or need <= 0:
        return 0.0
    freed, last_ts = 0, None
    for ts, tok in window:                      # oldest first: tokens leave the minute in this order
        freed += tok
        last_ts = ts
        if freed >= need:
            break
    return max(0.0, last_ts + RPM_WINDOW_SECS - time.monotonic())

def _tpm_record(key, model_name, tokens):
    if tokens:
        _tpm_prune(key, model_name)
        tpm_window[(key, model_name)].append((time.monotonic(), int(tokens)))

def _tpm_refund(key, model_name, tokens):
    """The request was not taken by Google (429 / 5xx / error): give its tokens back."""
    if not tokens:
        return
    w = tpm_window.get((key, model_name))
    if not w:
        return
    for i in range(len(w) - 1, -1, -1):
        if w[i][1] == int(tokens):
            del w[i]
            return

def _rpd_available(key, model_name, rpd_limit):
    used = _get_key(key, model_name, rpd_count, lambda: 0)
    if isinstance(used, deque):  # safety
        used = 0
    return used < rpd_limit

def _is_rpm_cooldown(key, model_name):
    until = rpm_cooldown.get((key, model_name), 0)
    return time.monotonic() < until

def _is_daily_penalized(key, model_name):
    until = key_daily_penalty.get((key, model_name), 0)
    return time.time() < until

def _record_request(key, model_name):
    """Call BEFORE sending API request — reserves the RPM slot only.

    IMPORTANT: this does NOT touch rpd_count anymore. It used to increment
    the daily counter right here, at *reservation* time, before we even
    knew whether the request would succeed. That meant every 503
    ("model overloaded"), every client-side read-timeout, and every 429
    silently consumed a slot of the daily budget even though Google never
    actually served the request -- so a key could get midnight-penalized
    (key_daily_penalty) after a run of transient failures while its real
    Gemini-side RPD quota was still almost untouched. RPD is now only
    counted by _record_rpd_success(), called after a confirmed 200."""
    _prune_rpm(key, model_name)
    rpm_window[(key, model_name)].append(time.monotonic())

HD503_STRIKES = int(os.environ.get("HD503_STRIKES", "2"))          # same-model 503 "high demand" answers before it is blocked / the error is returned
HD503_BLOCK_SECS = int(os.environ.get("HD503_BLOCK_SECS", "240"))   # DEFAULT pause after a 503 "high demand" (4 min) - ONLY that key+model is paused. Changeable live on the /logs dashboard (saved), see _hd503_secs()
HD503_WINDOW_SECS = int(os.environ.get("HD503_WINDOW_SECS", "300")) # strikes older than this are forgotten
HIGH_DEMAND_503: dict = {}   # model key -> [timestamps of recent 503 answers]

# ─── 503 "high demand" round-robin (auto / pool requests) ────────────────────────────────────────────────────
# Only the KEY that got the 503 is paused (for this model only, _hd503_secs() = dashboard "503 cooldown"); every other
# key of that model stays usable. For a pool (auto) request that gets a 503 high demand:
#   1. that (key, model) is paused, and THIS request moves on to the NEXT available model (priority order, wrapping around).
#   2. when every available model answered 503 once = one failed ROUND. The next round starts again from the PRIORITY model
#      (first model of the dashboard list) with its NEXT free key (the key that just failed is still paused).
#   3. after HD_RR_ROUNDS failed rounds the request goes back to the priority model (as far as its keys are free / their
#      cooldown is over), HD_RR_RESTARTS times at most; then the client gets a 503 "models_high_demand" (WebAI fallback first).
#   New requests start at the priority model again as soon as its paused keys are free (routing mode "drain").
# HD_RR=0 switches this off (old behaviour: only that key+model paused, the same model's next key is tried first).
HD_RR_ENABLED = os.environ.get("HD_RR", "1") != "0"
HD_RR_ROUNDS = max(1, int(os.environ.get("HD_RR_ROUNDS", "3")))        # failed round-robin rounds before "back to the priority model"
HD_RR_RESTARTS = max(0, int(os.environ.get("HD_RR_RESTARTS", "1")))    # how many times a request may restart from the priority model
HD_SAME_MODEL_TRIES = max(1, int(os.environ.get("HD_SAME_MODEL_TRIES", "1")))  # 1 = ONE 503 on a model -> straight to the NEXT model (A -> B -> C). Only raise it if you want extra keys of the same model tried first
HD_RR_PAUSE = max(0.0, float(os.environ.get("HD_RR_PAUSE", "2")))      # seconds to wait between two rounds (503s are usually brief)


def _is_high_demand_503(status, text) -> bool:
    # Google's own server-side failures are treated EXACTLY like a 503 high demand: 504 (DEADLINE_EXCEEDED, model too slow),
    # 500 (internal error), 502 (bad gateway), 408 (request timeout). This key+model is paused for the 503 cooldown and the
    # request goes on to the NEXT model / key at once, instead of walking through every key of the same failing model.
    if status in (500, 502, 504, 408):
        return True
    return status == 503 and any(w in (text or "").lower() for w in ("high demand", "unavailable", "overloaded"))


def _hd503_strike(model_name, pool_request: bool) -> bool:
    """Record one 503 'high demand' for this model. Returns True when it just reached HD503_STRIKES in the window.
    Pool/auto request: the model is blocked for _hd503_secs() (the existing model block, which lifts itself),
    and the strikes are reset. Caller must hold state_lock."""
    bk = _bk(model_name)
    now = time.time()
    lst = [t for t in HIGH_DEMAND_503.get(bk, []) if now - t < HD503_WINDOW_SECS]
    lst.append(now)
    HIGH_DEMAND_503[bk] = lst
    if len(lst) < HD503_STRIKES:
        return False
    HIGH_DEMAND_503.pop(bk, None)
    if pool_request:
        display = next((m["name"] for m in MODELS if _bk(m["name"]) == bk), str(model_name).split("/")[-1])
        MODEL_BLOCKS[bk] = {"model": display, "until": now + _hd503_secs(), "since": now,
                            "reason": f"auto: {HD503_STRIKES}x 503 high demand -> blocked {_hd503_label()}"}
        try:
            _blocks_persist("set", bk)
        except Exception as e:
            print(f"[HD503] persist failed: {e}")
        print(f"[HD503] {display}: {HD503_STRIKES}x 503 high demand -> blocked for auto for {_hd503_secs()}s")
    return True


def _record_rpd_success(key, model_name):
    """Call AFTER a confirmed 200 response. This is the only place
    rpd_count should be incremented, since it's the only case where a
    request actually consumed quota on Google's side."""
    k = (key, model_name)
    rpd_count[k] = rpd_count.get(k, 0) + 1
    HIGH_DEMAND_503.pop(_bk(model_name), None)      # model answered -> its 503 strikes are forgotten
    try:
        _usage_add(key, model_name)
    except Exception as e:      # statistics must never break a request
        print(f"[USAGE] {e}")

def _apply_rpm_cooldown(key, model_name, seconds=62):
    """Block this key+model pair for `seconds` (+EXTRA_WAIT). A new cooldown can only EXTEND an existing block, never
    shorten it: before, a request that was already in flight when a 10-minute block (503 high demand, 401/403, 404 =
    30 min) was set came back with a timeout / 429 and overwrote it with 20-120 s -> the pair was used again after
    one minute although it should have stayed blocked."""
    new_until = time.monotonic() + seconds + EXTRA_WAIT
    k = (key, model_name)
    old_until = rpm_cooldown.get(k, 0)
    if new_until > old_until:
        rpm_cooldown[k] = new_until
        print(f"[COOLDOWN] key=…{key[-6:]} model={model_name} blocked for {seconds}s")
    else:
        print(f"[COOLDOWN] key=…{key[-6:]} model={model_name} already blocked for {int(old_until - time.monotonic())}s more "
              f"(new {seconds}s cooldown ignored - never shortens a block)")

def _next_google_reset_ts():
    """Next midnight Pacific Time (+30 s) = when Google's free-tier daily quota really resets."""
    now = datetime.datetime.now(GOOGLE_TZ)
    nxt = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=30, microsecond=0)
    return nxt.timestamp()

def _apply_daily_penalty(key, model_name, retry_secs=None):
    """Block this (key, model) pair after its daily quota is hit. Only this model is blocked on this key --
    every other model on the same key keeps working normally.

    How long: exactly as long as Google itself says (retryDelay / "Please retry in 3h42m..."), because that is
    when the quota really comes back. It used to be 'until midnight IST', but Google resets at midnight
    PACIFIC (13:30 IST): a key whose quota returned at 13:30 stayed locked ~10 more hours.
    No wait time given -> until the next Google reset (midnight Pacific)."""
    now = time.time()
    if retry_secs and retry_secs > 300:
        unlock_ts = now + min(retry_secs + 30, 26 * 3600)
        why = f"Google said retry in {int(retry_secs)}s"
    else:
        unlock_ts = _next_google_reset_ts()
        why = "until Google's daily reset (midnight Pacific)"
    key_daily_penalty[(key, model_name)] = unlock_ts
    mins = round((unlock_ts - now) / 60)
    print(f"[DAILY LIMIT] key=…{key[-6:]} model={model_name} penalized ~{mins} mins ({why}) — other models on this key are unaffected")

def _clear_penalty(key, model_name):
    """A real 200 from Google proves this (key, model) works RIGHT NOW -> drop the daily penalty, RPM cooldown
    and strike counter that said otherwise. Call with state_lock held."""
    k = (key, model_name)
    was = key_daily_penalty.pop(k, None)
    PENALTY_ERR.pop(k, None)
    rpm_cooldown.pop(k, None)
    rate_strikes.pop(k, None)
    if was and was > time.time():
        print(f"[PENALTY CLEARED] key=…{key[-6:]} model={model_name} answered 200 -> daily penalty removed")

# ─── Global Metrics ───────────────────────────────────────────────────────────
metrics = {
    "total_incoming_requests": 0,
    "successful_api_calls": 0,
    "rate_limit_hits": 0,
    "rpm_cooldowns_applied": 0,
    "daily_limits_hit": 0,
    "failed_requests": 0,
    "webai_fallback_calls": 0,
    "usage_by_key": {}
}


# ─── Smarter 429 classification ──────────────────────────────────────────────
# Google's "You exceeded your current quota" text is used for BOTH per-minute
# and per-day limits. The old code treated every message containing "quota" as
# a DAILY limit and locked the model until midnight even after a 1-minute hit.
# We now read the quotaId (…PerDay… / …PerMinute…) and the retryDelay.
rate_strikes: dict = {}   # (key, model) -> consecutive ambiguous 429 count
# An ambiguous 429 ("resource has been exhausted", no quotaId, no retryDelay) is an RPM-style 429. It used to be
# promoted to a midnight DAILY penalty after 5 in a row -> healthy keys were locked for a whole day. Now it is only
# a cooldown, unless you opt in with AMBIGUOUS_429_STRIKES=<n> (0 = never, the default).
AMBIGUOUS_429_STRIKES = int(os.environ.get("AMBIGUOUS_429_STRIKES", "0"))
AMBIGUOUS_MODEL_DAILY_KEYS = int(os.environ.get("AMBIGUOUS_MODEL_DAILY_KEYS", "3"))   # this many other daily-limited keys of the model -> ambiguous 429s back off 10 min

def _parse_retry_secs(t: str):
    """Google's own wait time in seconds from a lower-cased 429 body, or None. Understands the JSON field
    ("retryDelay": "13372s") AND the message text ("Please retry in 3h42m52.9s" / "retry in 21.5s")."""
    m = re.search(r'retrydelay"?\s*[:=]\s*"?(\d+(?:\.\d+)?)s', t)
    if m:
        return float(m.group(1))
    m = re.search(r'retry in\s+((?:\d+(?:\.\d+)?(?:h|m(?!s)|s)\s*)+)', t)
    if m:
        total = sum(float(n) * {"h": 3600, "m": 60, "s": 1}[u]
                    for n, u in re.findall(r'(\d+(?:\.\d+)?)(h|m(?!s)|s)', m.group(1)))
        if total > 0:
            return total
    return None

# ─── TPM (tokens per minute) ─────────────────────────────────────────────────
# A TPM 429 is NOT a failure of the request: Google says exactly how long to wait ("Please retry in 40s" / retryDelay).
# That (key, model) gets a cooldown of exactly that time, and the request goes to another slot - or, when no slot is free,
# WAITS for the soonest one if it frees up within the dashboard limit ("Wait for soonest free key" -> max seconds, default 40),
# even when that dashboard switch is OFF. Only when the soonest slot is further away than that limit the user gets the error.
TPM_AUTO_WAIT = os.environ.get("TPM_AUTO_WAIT", "1") != "0"                  # 0 = old behaviour (TPM 429 follows the dashboard switch)
TPM_RETRIES_PER_SLOT = int(os.environ.get("TPM_RETRIES_PER_SLOT", "2"))      # one request may hit TPM this often on the SAME (key, model), then that slot is dropped for the request


def _is_tpm_429(t: str) -> bool:
    """True when a (lower-cased) 429 body is a TOKENS-per-minute limit (input / output token count per model per minute)."""
    t = (t or "").lower()
    if "input_token_count" in t or "output_token_count" in t or "inputtokens" in t or "outputtokens" in t \
            or "tokenspermodelperminute" in t or "tokens per minute" in t or "tokens_per_minute" in t:
        return True
    return "token" in t and ("perminute" in t or "per minute" in t or "per_minute" in t)


def _quota_limit_value(t: str):
    """The 'limit: 250000' number of a quota error (int) or None."""
    t = (t or "").lower()
    m = re.search(r'limit:\s*(\d+)', t) or re.search(r'quotavalue"?\s*[:=]\s*"?(\d+)', t)
    return int(m.group(1)) if m else None


def _handle_429(key, model_name, err_text: str, raw=None, status=429) -> str:
    """Classify a 429 and apply the right penalty. Call with state_lock held.
    Returns "daily", "tpm" (tokens per minute) or "rpm".

    Google's free-tier Gemini 3.x models return a quotaId string containing
    "...PerDay...FreeTier" even for errors that come back with a short
    retryDelay (commonly 40-60s) and clear well within a minute -- so that
    label text alone is NOT a reliable signal for these models; trusting it
    blindly is what caused keys to get midnight-blocked while their real
    daily quota was still mostly unused. retryDelay -- Google's own stated
    wait time -- is checked FIRST and trusted over the label. A key/model is
    only ever pushed into a real midnight daily-block when either:
      (a) Google gives an explicitly long retryDelay (>300s), or a
          daily-looking label with no retryDelay at all -- i.e. Google
          itself is saying "there is no short wait that fixes this", or
      (b) the SAME (key, model) keeps coming back with an ambiguous quota
          error several times in a row, each one AFTER its own previous
          short cooldown has fully expired (acquire_next_slot only ever
          retries it once that cooldown is over) -- repeated failure that
          survives waiting is the real behavioural signature of a genuine
          daily block, since a per-minute limit would have cleared by then.
    """
    t = (err_text or "").lower()
    k = (key, model_name)
    PENALTY_ERR[k] = {"ts": time.time(), "status": status, "text": str(raw if raw is not None else (err_text or ""))[:6000]}

    _parsed = _parse_retry_secs(t)
    retry = _parsed + 2 if _parsed is not None else None

    # A per-minute window is only 60 s wide, so a wait longer than 5 minutes can ONLY be a daily quota - even when
    # the same error also lists a per-minute metric (models with limit 0 on the free tier list both).
    if retry is not None and retry > 300:
        _apply_daily_penalty(key, model_name, retry)
        rate_strikes.pop(k, None)
        return "daily"

    # ── Tokens-per-minute (TPM) ───────────────────────────────────────────────
    # Cooldown = exactly what Google asks (retryDelay / "retry in Ns"), never a daily lock. No wait time given -> 62 s.
    if _is_tpm_429(t):
        rate_strikes.pop(k, None)
        _apply_rpm_cooldown(key, model_name, seconds=int(retry or 62))
        return "tpm"

    # ── Per-minute / RPM detection ────────────────────────────────────────────
    # Explicit label -> definitely RPM, short cooldown, reset strikes.
    if "perminute" in t or "per minute" in t or "per_minute" in t:
        rate_strikes.pop(k, None)
        _apply_rpm_cooldown(key, model_name, seconds=int(retry or 62))
        return "rpm"

    # Only an explicit per-day label counts. "free tier" / "free_tier_requests" is in EVERY free-tier quota error,
    # per-minute ones too, so it said nothing about the day - an RPM 429 without a parsable wait time used to be
    # locked for the whole day because of it.
    is_daily_label = (
        "perday" in t or "per day" in t or "per_day" in t or "daily" in t
    )

    # A short retryDelay is trusted over the label, whatever it says: it
    # clears fast, so it's treated as an RPM-style cooldown, not a daily one.
    if retry is not None and retry <= 120:
        _apply_rpm_cooldown(key, model_name, seconds=int(retry))
        return _escalate_or_stay_rpm(k, key, model_name)

    # No short retryDelay to trust: a long one (>300s), or a daily-looking
    # label with no retryDelay at all, really does mean "come back tomorrow".
    if is_daily_label and retry is None:
        _apply_daily_penalty(key, model_name)
        rate_strikes.pop(k, None)
        return "daily"

    # ── Ambiguous 429 ─────────────────────────────────────────────────────────
    # No reliable signal at all (bare 429, no retryDelay, no clear label) ->
    # a single flat ~62s cooldown every time (no escalating 5-minute jump),
    # since RPM windows are only 60s wide anyway. Only escalates to a real
    # daily block after this same combo fails the same ambiguous way
    # repeatedly (see _escalate_or_stay_rpm).
    _apply_rpm_cooldown(key, model_name, seconds=int(retry or 62))
    return _escalate_or_stay_rpm(k, key, model_name)

def _escalate_or_stay_rpm(k, key, model_name) -> str:
    """Consecutive-ambiguous-strike counter for the (key, model) pair `k`.
    Each strike here can only happen after the PREVIOUS short cooldown for
    this same combo has actually expired (acquire_next_slot won't re-pick a
    combo that's still under cooldown), so reaching the cap means the combo
    failed the same way several separate times, well spaced apart -- real
    confirmation of a genuine daily block, not just a noisy burst. Reset to
    0 on any success (see remember_sticky_slot)."""
    n = rate_strikes.get(k, 0) + 1
    rate_strikes[k] = n
    if AMBIGUOUS_429_STRIKES > 0 and n >= AMBIGUOUS_429_STRIKES:
        _apply_daily_penalty(key, model_name)
        rate_strikes.pop(k, None)
        return "daily"
    # Stop re-trying a (key, model) every ~62 s when it keeps answering "resource has been exhausted":
    #  * same combo failed this way again -> back off longer (2nd: 5 min, 3rd: 15 min, 4th+: 30 min) - never a daily lock
    #  * several OTHER keys of this model are already daily-limited -> the model's quota is gone, wait 10 min
    # NO escalation any more: a 429 that carries no day-long signal stays a ~62 s RPM cooldown, exactly like Google's
    # own wait. (It used to jump to 5 / 15 / 30 min, or 10 min when other keys were daily-limited -> healthy keys were
    # parked for far longer than Google asked.)
    return "rpm"

# ─── Dynamic model list (refreshed daily from API) ────────────────────────────
dynamic_models_lock = threading.Lock()
DYNAMIC_MODELS = []
OPENAI_MODELS_LIST = []

def refresh_models_loop():
    global DYNAMIC_MODELS, OPENAI_MODELS_LIST
    while True:
        if API_KEYS:
            for key in API_KEYS:
                try:
                    # key in a HEADER, never in the URL: a requests exception message contains the URL, so a
                    # network error would have printed the full key into the server logs
                    resp = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                                        headers={"x-goog-api-key": key}, timeout=10)
                    if resp.status_code == 200:
                        data = resp.json().get("models", [])
                        new_rr, new_openai = [], []
                        now = int(time.time())
                        for m in data:
                            name = m["name"].replace("models/", "")
                            new_openai.append({"id": name, "object": "model", "created": now, "owned_by": "google"})
                            methods = m.get("supportedGenerationMethods", [])
                            skip = any(x in name.lower() for x in ["embedding","tts","image","transcribe","robotics","aqa"])
                            if "generateContent" in methods and not skip:
                                rpm = 30 if "flash-lite" in name else (15 if "flash" in name else 2)
                                rpd = 1500 if "flash-lite" in name else (1500 if "flash" in name else 50)
                                new_rr.append({"name": name, "rpm": rpm, "rpd": rpd})
                        for extra in ["dall-e-3", "whisper-1", "auto", "tts-1"]:
                            if not any(x["id"] == extra for x in new_openai):
                                new_openai.append({"id": extra, "object": "model", "created": now, "owned_by": "google"})
                        with dynamic_models_lock:
                            if new_rr:
                                DYNAMIC_MODELS = new_rr
                                OPENAI_MODELS_LIST = new_openai
                        break
                except Exception as e:
                    print(f"[MODEL REFRESH ERROR] {e}")
        time.sleep(86400 if DYNAMIC_MODELS else 60)

threading.Thread(target=refresh_models_loop, daemon=True).start()

def get_active_models():
    # ALWAYS use the models you configured in GEMINI_MODELS for routing.
    # The dynamically-fetched list (DYNAMIC_MODELS) is informational only —
    # it used to silently replace your ENV pool in "auto" mode, which meant
    # auto-mode requests could be routed to models you never approved/rate-
    # limited in GEMINI_MODELS. That's fixed: MODELS (from env) is now the
    # single source of truth for routing.
    return MODELS

# ─── Core: Smart Combo Picker ─────────────────────────────────────────────────
current_combo_idx = 0

LITE_LAST = os.environ.get("LITE_LAST", "1") != "0"   # 0 = old behaviour (lite mixed with the others)

def _is_lite(model_name: str) -> bool:
    return LITE_LAST and "lite" in (model_name or "").lower()

# ─── "Last" models: tried only after every other model (order = the order you choose on /logs) ──────────
# Default (nothing saved): every "lite" model is last (LITE_LAST). Once you save an order on the dashboard
# ("⬇ Last order") exactly the models you picked are last, in that order (the first one of the list is used
# before the second ...). Saved in MongoDB (collection wapi_last_models) + a JSON file, so it survives restarts.
LAST_COLLECTION = os.environ.get("LAST_MODELS_COLLECTION", "wapi_last_models")
LAST_FILE = os.environ.get("LAST_MODELS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_models.json"))
LAST_ORDER = {"custom": False, "models": [], "updated": 0.0}      # models = ordered names (display case)
_last_io_lock = threading.Lock()


def _last_keys():
    """Ordered lower-case keys of the saved 'last' models, or None while the default (lite last) is in use."""
    st = LAST_ORDER
    return [_bk(n) for n in st["models"]] if st["custom"] else None


def _last_effective(models=None):
    """Names that are really 'last' right now, in order (for the dashboard)."""
    models = models if models is not None else get_active_models()
    keys = _last_keys()
    if keys is None:
        return [m["name"] for m in models if _is_lite(m["name"])]
    by = {_bk(m["name"]): m["name"] for m in models}
    return [by[k] for k in keys if k in by]


def _last_state_save_file():
    try:
        with state_lock:
            snap = {"models": list(LAST_ORDER["models"]) if LAST_ORDER["custom"] else None, "updated": LAST_ORDER["updated"]}
        tmp = LAST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f)
        os.replace(tmp, LAST_FILE)
    except Exception as e:
        print(f"[LAST MODELS] file save failed: {e}")


def _last_coll():
    c = _blocks_coll()          # same MongoDB database as the blocks
    return None if c is None else c.database[LAST_COLLECTION]


def _last_persist():
    """Background write of the whole order (it is tiny). Never blocks or breaks a request."""
    def _run():
        with _last_io_lock:
            _last_state_save_file()
            try:
                coll = _last_coll()
                if coll is None:
                    return
                with state_lock:
                    doc = {"_id": "order", "models": list(LAST_ORDER["models"]) if LAST_ORDER["custom"] else None,
                           "updated": LAST_ORDER["updated"]}
                coll.replace_one({"_id": "order"}, doc, upsert=True)
            except Exception as e:
                print(f"[LAST MODELS] MongoDB save failed (still kept in memory + file): {e}")
    threading.Thread(target=_run, daemon=True).start()


def _last_merge(row):
    """Take a stored order when it is newer than what is in memory. row = {"models": [..] | None, "updated": ts}."""
    try:
        upd = float(row.get("updated") or 0)
        with state_lock:
            if upd < LAST_ORDER["updated"] or (upd == LAST_ORDER["updated"] and upd > 0):
                return False
            mods = row.get("models")
            if mods is None:
                LAST_ORDER.update(custom=False, models=[], updated=upd)
            else:
                clean, seen = [], set()
                for n in mods:
                    n = _cfg_clean_name(n)
                    if n and _bk(n) not in seen:
                        seen.add(_bk(n))
                        clean.append(n)
                LAST_ORDER.update(custom=True, models=clean, updated=upd)
        return True
    except Exception:
        return False


def _last_load():
    """Startup: file first (fast, local), then MongoDB in the background (retries until it answers)."""
    try:
        with open(LAST_FILE, encoding="utf-8") as f:
            _last_merge(json.load(f))
    except (OSError, ValueError):
        pass
    if not os.environ.get("MONGO_URI"):
        return
    def _bg():
        for _ in range(20):
            try:
                row = _last_coll().find_one({"_id": "order"})
                if row:
                    _last_merge(row)
                print(f"[LAST MODELS] loaded from MongoDB: {'custom order ' + str(LAST_ORDER['models']) if LAST_ORDER['custom'] else 'default (lite last)'}")
                return
            except Exception as e:
                print(f"[LAST MODELS] MongoDB load failed, retrying in 30s: {e}")
                time.sleep(30)
    threading.Thread(target=_bg, daemon=True).start()


def _last_set(models):
    """models = ordered list of names, or None to go back to the default (lite last)."""
    with state_lock:
        if models is None:
            LAST_ORDER.update(custom=False, models=[], updated=time.time())
        else:
            LAST_ORDER.update(custom=True, models=list(models), updated=time.time())
    _last_persist()


# ─── Custom models: save / load / API ────────────────────────────────────────────────────────────────────────
# Saved in MongoDB (collection wapi_model_pools, one document) + a JSON file, so they survive restarts / redeploys.
POOL_COLLECTION = os.environ.get("MODEL_POOLS_COLLECTION", "wapi_model_pools")
POOL_FILE = os.environ.get("MODEL_POOLS_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "model_pools.json"))
_POOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,59}$")
_pool_io_lock = threading.Lock()


def _pool_snapshot():
    with state_lock:
        return {"pools": {k: {"name": p["name"], "models": list(p["models"])} for k, p in CUSTOM_POOLS.items()},
                "updated": POOL_STATE["updated"]}


def _pool_save_file():
    try:
        snap = _pool_snapshot()
        tmp = POOL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f)
        os.replace(tmp, POOL_FILE)
    except Exception as e:
        print(f"[MODEL POOLS] file save failed: {e}")


def _pool_coll():
    c = _blocks_coll()          # same MongoDB database as the blocks
    return None if c is None else c.database[POOL_COLLECTION]


def _pool_persist():
    """Background write of all custom models (tiny). Never blocks or breaks a request."""
    def _run():
        with _pool_io_lock:
            _pool_save_file()
            try:
                coll = _pool_coll()
                if coll is None:
                    return
                doc = _pool_snapshot()
                doc["_id"] = "pools"
                coll.replace_one({"_id": "pools"}, doc, upsert=True)
            except Exception as e:
                print(f"[MODEL POOLS] MongoDB save failed (still kept in memory + file): {e}")
    threading.Thread(target=_run, daemon=True).start()


def _pool_merge(row):
    """Take a stored set of custom models when it is newer than what is in memory."""
    try:
        upd = float(row.get("updated") or 0)
        with state_lock:
            if upd < POOL_STATE["updated"] or (upd == POOL_STATE["updated"] and upd > 0):
                return False
            new = {}
            for k, p in (row.get("pools") or {}).items():
                nm = str((p or {}).get("name") or k).strip()
                if not _POOL_NAME_RE.match(nm) or nm.lower() in _GENERIC_MODEL_ALIASES:
                    continue
                mods, seen = [], set()
                for n in (p or {}).get("models") or []:
                    c = _cfg_clean_name(n)
                    if c and _bk(c) not in seen:
                        seen.add(_bk(c))
                        mods.append(c)
                new[nm.lower()] = {"name": nm, "models": mods}
            CUSTOM_POOLS.clear()
            CUSTOM_POOLS.update(new)
            POOL_STATE["updated"] = upd
        return True
    except Exception:
        return False


def _pool_load():
    """Startup: file first (fast, local), then MongoDB in the background (retries until it answers)."""
    try:
        with open(POOL_FILE, encoding="utf-8") as f:
            _pool_merge(json.load(f))
    except (OSError, ValueError):
        pass
    if not os.environ.get("MONGO_URI"):
        return
    def _bg():
        for _ in range(20):
            try:
                row = _pool_coll().find_one({"_id": "pools"})
                if row:
                    _pool_merge(row)
                print(f"[MODEL POOLS] loaded: {[p['name'] for p in CUSTOM_POOLS.values()] or 'none'}")
                return
            except Exception as e:
                print(f"[MODEL POOLS] MongoDB load failed, retrying in 30s: {e}")
                time.sleep(30)
    threading.Thread(target=_bg, daemon=True).start()


def _pool_view():
    with state_lock:
        by = {_bk(m["name"]): m["name"] for m in get_active_models()}
        out = []
        for p in CUSTOM_POOLS.values():
            live = [by[_bk(n)] for n in p["models"] if _bk(n) in by]
            out.append({"name": p["name"], "models": list(p["models"]),
                        "missing": [n for n in p["models"] if _bk(n) not in by],
                        "blocked": [],        # manual blocks do not apply to custom models
                        "usable": list(live)})
    out.sort(key=lambda x: x["name"].lower())
    return {"pools": out}


# ─── Routing mode (dashboard toggle: "Default" / "Use first model until exhausted") ──────────────────────
# default : keys rotate one by one on the first model; after every key was used once the NEXT model starts (all keys
#           one by one again), ... after the last model it starts again with the first model.
# drain   : the FIRST model is used for every request (keys rotate one by one) until EVERY key of it is unusable
#           (daily limit / RPD used up / error cooldown / broken / blocked). Only then the next model is used, the
#           same way. When a model is usable again (e.g. after Google's daily reset) the router goes back to it.
# Saved in MongoDB (collection wapi_routing_mode) + a JSON file, so it survives restarts. Env ROUTING_MODE sets the
# start value (until a choice is saved on the dashboard).
ROUTING_MODES = ("default", "drain")
ROUTING_COLLECTION = os.environ.get("ROUTING_MODE_COLLECTION", "wapi_routing_mode")
ROUTING_FILE = os.environ.get("ROUTING_MODE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "routing_mode.json"))
_env_rmode = os.environ.get("ROUTING_MODE", "default").strip().lower()
# "Wait for soonest free key" switch (dashboard, saved). OFF (default): a request is sent ONCE to every free
# (key, model) slot; when all of them fail / are cooling down the user gets a clear error at once (no waiting).
# ON: when no slot is free, the slot that frees up soonest is used - but only if it frees up within wait_max seconds
# (default 40); if it is further away the user gets the clear error.
WAIT_MAX_DEFAULT = 40
# Context compression (dashboard, saved). mode: off | trim (no AI: shorten old tool outputs, drop repeated blocks, drop
# old images) | ai (a cheap model of your own pool writes short summaries of old tool outputs; falls back to trim).
# Only OLD messages are touched: system messages, the first user message, the newest `keep_last` messages and every
# assistant tool_call stay exactly as they are, so tool-call / tool-result pairs stay valid and the agent loses nothing it
# still needs. It only runs when the request is bigger than `threshold` tokens.
CTX_DEFAULT = {"mode": os.environ.get("CTX_COMPRESS", "off").strip().lower(), "threshold": int(os.environ.get("CTX_THRESHOLD", "60000")),
               "keep_last": 12, "tool_max": 1500, "model": "", "fallback": True}
def _ctx_clean(c, base=None):
    """validate / clamp a compress settings dict -> new dict"""
    out = dict(base or CTX_DEFAULT)
    c = c if isinstance(c, dict) else {}
    if "mode" in c and str(c["mode"]).strip().lower() in ("off", "trim", "ai"):
        out["mode"] = str(c["mode"]).strip().lower()
    for k, lo, hi in (("threshold", 5000, 900000), ("keep_last", 2, 100), ("tool_max", 200, 20000)):
        if c.get(k) is not None:
            try:
                out[k] = max(lo, min(hi, int(float(c[k]))))
            except Exception:
                pass
    if "model" in c:
        _mv = c.get("model") or ""
        if isinstance(_mv, (list, tuple)):
            _mv = ",".join(str(x) for x in _mv)
        out["model"] = ",".join(x.strip() for x in str(_mv).split(",") if x.strip())[:600]     # summary models, comma separated
    if "fallback" in c:      # AI mode only: when the summary does not come, shorten (trim) the old outputs instead?
        fv = c["fallback"]
        out["fallback"] = fv if isinstance(fv, bool) else str(fv).strip().lower() in ("1", "true", "on", "yes")
    if out.get("mode") not in ("off", "trim", "ai"):
        out["mode"] = "off"
    return out
ROUTING = {"mode": _env_rmode if _env_rmode in ROUTING_MODES else "default", "updated": 0.0,
           "wait_soonest": os.environ.get("WAIT_SOONEST", "0") == "1",
           "wait_max": max(1, min(600, int(float(os.environ.get("WAIT_SOONEST_MAX", str(WAIT_MAX_DEFAULT)))))),
           "compress": _ctx_clean(CTX_DEFAULT),
           "hd503_secs": max(10, min(7200, int(HD503_BLOCK_SECS))),      # 503 "high demand" cooldown (seconds), dashboard-controlled
           "reasoning": _clean_effort(os.environ.get("REASONING_EFFORT")) or "",     # default thinking level ("" = the model decides)
           "timeout": None}      # DEFAULT read timeout (seconds) set on the dashboard; None = GEMINI_READ_TIMEOUT (env, 120)
_routing_io_lock = threading.Lock()


def _routing_is_drain() -> bool:
    return ROUTING["mode"] == "drain"


def _wait_cfg():
    """-> (wait_soonest_on, wait_max_seconds)  (read without the lock: two plain values)"""
    return bool(ROUTING.get("wait_soonest")), float(ROUTING.get("wait_max") or WAIT_MAX_DEFAULT)


def _hd503_secs() -> int:
    """Current cooldown (seconds) for a 503 'high demand' answer - set on the /logs dashboard, default 4 min."""
    try:
        return max(10, min(7200, int(ROUTING.get("hd503_secs") or HD503_BLOCK_SECS)))
    except Exception:
        return 240


def _hd503_label() -> str:
    s = _hd503_secs()
    return f"{s // 60} min" if s % 60 == 0 else (f"{s / 60:.1f} min" if s >= 60 else f"{s} s")


def _default_read_timeout() -> float:
    """The default timeout (seconds): dashboard value when set, otherwise GEMINI_READ_TIMEOUT (env, 120)."""
    try:
        v = ROUTING.get("timeout")
        return float(v) if v else GEMINI_READ_TIMEOUT
    except Exception:
        return GEMINI_READ_TIMEOUT


def _model_reasoning(model_name):
    """The model's OWN thinking level (minimal|low|medium|high) or None -> the dashboard default is used."""
    bk = _bk(model_name)
    for m in list(MODELS):
        if _bk(m["name"]) == bk:
            return _clean_effort(m.get("reasoning"))
    return None


def _model_read_timeout(model_name):
    """The model's OWN timeout in seconds, or None when it has none (-> the default is used)."""
    bk = _bk(model_name)
    for m in list(MODELS):
        if _bk(m["name"]) == bk:
            try:
                t = float(m.get("timeout") or 0)
            except (TypeError, ValueError):
                t = 0
            return t if t > 0 else None
    return None


def _read_timeout(model_name, is_pool=False) -> float:
    """How long Google may stay silent for THIS model before the request is cut and the next key/model is tried.
    1) the model's own timeout (dashboard -> model -> Limits -> Timeout) wins, for named AND auto/pool requests;
    2) otherwise the dashboard default; an auto/pool request is still capped at GEMINI_POOL_READ_TIMEOUT (90 s)."""
    own = _model_read_timeout(model_name)
    if own:
        return own
    d = _default_read_timeout()
    return min(d, GEMINI_POOL_READ_TIMEOUT) if is_pool else d


def _routing_view():
    return {"mode": ROUTING["mode"], "modes": list(ROUTING_MODES), "updated": ROUTING["updated"],
            "wait_soonest": bool(ROUTING.get("wait_soonest")), "wait_max": int(ROUTING.get("wait_max") or WAIT_MAX_DEFAULT),
            "hd503_secs": _hd503_secs(), "hd503_default": 240,
            "reasoning": ROUTING.get("reasoning") or "", "reasoning_levels": list(REASONING_LEVELS),
            "timeout_secs": int(_default_read_timeout()), "timeout_env_default": int(GEMINI_READ_TIMEOUT),
            "timeout_custom": bool(ROUTING.get("timeout")), "pool_timeout": int(GEMINI_POOL_READ_TIMEOUT),
            "compress": dict(ROUTING.get("compress") or CTX_DEFAULT),
            "label": "Use first model until exhausted" if _routing_is_drain() else "Default (rotate models)"}


def _routing_save_file():
    try:
        with state_lock:
            snap = {"mode": ROUTING["mode"], "updated": ROUTING["updated"],
                    "wait_soonest": bool(ROUTING.get("wait_soonest")), "wait_max": ROUTING.get("wait_max"),
                    "hd503_secs": ROUTING.get("hd503_secs"), "timeout_secs": ROUTING.get("timeout"),
                    "reasoning": ROUTING.get("reasoning") or "",
                    "compress": dict(ROUTING.get("compress") or CTX_DEFAULT)}
        tmp = ROUTING_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f)
        os.replace(tmp, ROUTING_FILE)
    except Exception as e:
        print(f"[ROUTING MODE] file save failed: {e}")


def _routing_coll():
    c = _blocks_coll()          # same MongoDB database as the blocks
    return None if c is None else c.database[ROUTING_COLLECTION]


def _routing_persist():
    """Background write (tiny document). Never blocks or breaks a request."""
    def _run():
        with _routing_io_lock:
            _routing_save_file()
            try:
                coll = _routing_coll()
                if coll is None:
                    return
                with state_lock:
                    doc = {"_id": "mode", "mode": ROUTING["mode"], "updated": ROUTING["updated"],
                           "wait_soonest": bool(ROUTING.get("wait_soonest")), "wait_max": ROUTING.get("wait_max"),
                           "hd503_secs": ROUTING.get("hd503_secs"), "timeout_secs": ROUTING.get("timeout"),
                           "reasoning": ROUTING.get("reasoning") or "",
                           "compress": dict(ROUTING.get("compress") or CTX_DEFAULT)}
                coll.replace_one({"_id": "mode"}, doc, upsert=True)
            except Exception as e:
                print(f"[ROUTING MODE] MongoDB save failed (still kept in memory + file): {e}")
    threading.Thread(target=_run, daemon=True).start()


def _routing_merge(row):
    """Take a stored mode when it is newer than what is in memory."""
    try:
        upd = float(row.get("updated") or 0)
        mode = str(row.get("mode") or "").strip().lower()
        if mode not in ROUTING_MODES:
            return False
        with state_lock:
            if upd <= ROUTING["updated"]:
                return False
            ROUTING.update(mode=mode, updated=upd)
            if "wait_soonest" in row:
                ROUTING["wait_soonest"] = bool(row.get("wait_soonest"))
            if isinstance(row.get("compress"), dict):
                ROUTING["compress"] = _ctx_clean(row["compress"], ROUTING.get("compress"))
            try:
                if row.get("hd503_secs") is not None:
                    ROUTING["hd503_secs"] = max(10, min(7200, int(float(row.get("hd503_secs")))))
            except Exception:
                pass
            try:
                if row.get("wait_max") is not None:
                    ROUTING["wait_max"] = max(1, min(600, int(float(row.get("wait_max")))))
            except Exception:
                pass
            if "reasoning" in row:               # saved default thinking level ("" = model decides)
                ROUTING["reasoning"] = _clean_effort(row.get("reasoning")) or ""
            if "timeout_secs" in row:            # saved default timeout (None = back to the env default)
                try:
                    _tv = row.get("timeout_secs")
                    ROUTING["timeout"] = max(TIMEOUT_MIN, min(TIMEOUT_MAX, int(float(_tv)))) if _tv else None
                except Exception:
                    pass
        return True
    except Exception:
        return False


def _routing_load():
    """Startup: file first (fast, local), then MongoDB in the background (retries until it answers)."""
    try:
        with open(ROUTING_FILE, encoding="utf-8") as f:
            _routing_merge(json.load(f))
    except (OSError, ValueError):
        pass
    if not os.environ.get("MONGO_URI"):
        return
    def _bg():
        for _ in range(20):
            try:
                row = _routing_coll().find_one({"_id": "mode"})
                if row:
                    _routing_merge(row)
                print(f"[ROUTING MODE] loaded from MongoDB: {ROUTING['mode']}")
                return
            except Exception as e:
                print(f"[ROUTING MODE] MongoDB load failed, retrying in 30s: {e}")
                time.sleep(30)
    threading.Thread(target=_bg, daemon=True).start()


def _routing_set(mode=None, wait_soonest=None, wait_max=None, compress=None, hd503_secs=None, timeout=_KEEP, reasoning=_KEEP):
    with state_lock:
        if reasoning is not _KEEP:        # "" / None = the model decides
            ROUTING["reasoning"] = _clean_effort(reasoning) or ""
        if timeout is not _KEEP:          # None = back to the env default (GEMINI_READ_TIMEOUT)
            ROUTING["timeout"] = max(TIMEOUT_MIN, min(TIMEOUT_MAX, int(timeout))) if timeout else None
        if compress is not None:
            ROUTING["compress"] = _ctx_clean(compress, ROUTING.get("compress"))
        if mode is not None:
            ROUTING["mode"] = mode
        if wait_soonest is not None:
            ROUTING["wait_soonest"] = bool(wait_soonest)
        if wait_max is not None:
            ROUTING["wait_max"] = max(1, min(600, int(wait_max)))
        if hd503_secs is not None:
            ROUTING["hd503_secs"] = max(10, min(7200, int(hd503_secs)))
        ROUTING["updated"] = time.time()
    _routing_persist()


def _list_combos_in_order(requested_model: str, hd_priority: bool = False, hd_after=None, hd_inclusive: bool = False):
    """
    Builds the ordered candidate list (key, model) for a request.
    hd_priority / hd_after: used by the 503 "high demand" round-robin (pool requests only). The models are then listed in
    PRIORITY order (dashboard order, "last" models at the end), starting AFTER the model `hd_after` (lower-case key) and
    wrapping around; hd_after=None starts at the priority model (first one).
    Must be called while already holding state_lock.

    Two modes:
    1. POOL MODE ("auto"/empty/generic alias):
       - Uses ONLY the models configured in GEMINI_MODELS (env) — never the
         dynamically-fetched list — so auto mode always respects your RPM
         settings for gemini-3.1-flash-lite, gemini-3.5-flash, etc.
       - ROUTING MODE "default": all key × model combos, rotating: every key of a model one
         by one, then the next model, ... (highest-RPM / most-available model first).
       - ROUTING MODE "drain": models keep the dashboard order; the FIRST model with a usable key
         serves every request (keys rotate one by one); the next model only starts when no key
         of the one before is usable (daily limit / RPD / error cooldown / broken / blocked).
    2. SPECIFIC MODEL MODE (user sent a real model name):
       - Only that model is used, all keys are tried in rotation.
    """
    active_models = get_active_models()

    GENERIC_ALIASES = _GENERIC_MODEL_ALIASES
    is_pool_mode = requested_model.lower() in GENERIC_ALIASES or requested_model.strip().lower() in CUSTOM_POOLS
    if MODEL_BLOCKS and _block_applies(requested_model):
        # manually blocked models are not even listed (all keys) - for auto / round-robin requests only.
        # A request that names a model keeps using exactly that model, blocked or not.
        active_models = [m for m in active_models if not _is_model_blocked(m["name"])]

    _pk = _pool_key(requested_model)
    if _pk:
        # custom model: ONLY the models of its list (an empty / fully blocked list gives no combos -> clear error, never a leak to other models)
        _mem = _pool_members(_pk)
        active_models = [m for m in active_models if _bk(m["name"]) in _mem]

    combos = []

    if is_pool_mode:
        # Sort models so that the ones with the most available keys come
        # first. A model where every key is daily-penalized or broken is
        # sorted to the bottom so the router doesn't waste time iterating
        # its K slots before reaching a fully-available model.
        # Within the same availability bucket, higher RPM wins (original
        # behaviour for healthy models).
        def _model_sort_key(m):
            penalized_keys = sum(
                1 for k in API_KEYS
                if _is_daily_penalized(k, m["name"])
                or (k, m["name"]) in PERMANENTLY_BROKEN_MODELS
            )
            # fewer penalized keys = better; higher rpm = better
            return (penalized_keys, -m["rpm"])

        K = len(API_KEYS)
        if not active_models or K == 0:
            return []

        # TWO TIERS: every non-lite model first, "lite" models only LAST.
        # Inside each tier the key x model combos are rotated round-robin
        # (so parallel requests spread over the whole tier). Because
        # acquire_next_slot() takes the first viable combo in this order,
        # a lite model is used only when no non-lite (key, model) is
        # usable for this request (RPM full / cooldown / daily-exhausted /
        # already failed in this request).
        _drain = _routing_is_drain() and not _pk      # a custom model always round-robins over its list
        _rr_base = POOL_RR.get(_pk, 0) if _pk else current_combo_idx
        # drain mode keeps the dashboard order (sorted() is stable, constant key = no re-ordering)
        _sort_key = (lambda m: 0) if (_drain or hd_priority) else _model_sort_key
        _lk = _last_keys()
        if _pk:
            # custom model: ONE tier, every model of the list is equal (no "lite last" / "last order" inside a list)
            tiers = [sorted(active_models, key=_sort_key)]
        elif _lk is None:
            # default: all "lite" models are one last tier
            non_lite = sorted([m for m in active_models if not _is_lite(m["name"])], key=_sort_key)
            lite = sorted([m for m in active_models if _is_lite(m["name"])], key=_sort_key)
            tiers = (non_lite, lite)
        else:
            # saved order: the picked models are last, each one its own tier, in the order you chose
            by_key = {_bk(m["name"]): m for m in active_models}
            last_models = [by_key[k] for k in dict.fromkeys(_lk) if k in by_key]
            last_set = {_bk(m["name"]) for m in last_models}
            first = sorted([m for m in active_models if _bk(m["name"]) not in last_set], key=_sort_key)
            tiers = [first] + [[m] for m in last_models]
        if hd_priority:
            # 503 high-demand round robin: ONE flat list in priority order, rotated to start after the model that just failed
            flat = [m for tier in tiers for m in tier]
            if hd_after:
                _ix = next((i for i, m in enumerate(flat) if _bk(m["name"]) == hd_after), None)
                if _ix is not None:
                    if hd_inclusive:      # stay on this model: its next free key first, then the following models
                        flat = flat[_ix:] + flat[:_ix]
                    else:
                        flat = flat[_ix + 1:] + flat[:_ix + 1]
            for m_i, m in enumerate(flat):
                for i in range(K):
                    k_i = (_rr_base + i) % K
                    combos.append((k_i, m_i, API_KEYS[k_i], m))
            return combos
        for tier in tiers:
            M = len(tier)
            if M == 0:
                continue
            if _drain:
                # model 1: all keys (rotating start), then model 2: all keys, ... acquire_next_slot() takes the
                # first usable one, so model 2 is reached only when no key of model 1 is usable.
                for m_i in range(M):
                    for i in range(K):
                        k_i = (_rr_base + i) % K
                        combos.append((k_i, m_i, API_KEYS[k_i], tier[m_i]))
                continue
            total = K * M
            for i in range(total):
                idx = (_rr_base + i) % total
                m_i = idx // K
                k_i = idx % K
                combos.append((k_i, m_i, API_KEYS[k_i], tier[m_i]))
    else:
        model_dict = next(
            (m for m in active_models if m["name"] == requested_model), None
        )
        if model_dict is None:
            is_flash = "flash" in requested_model.lower()
            model_dict = {
                "name": requested_model,
                "rpm": 15 if is_flash else 2,
                "rpd": 1500 if is_flash else 50,
            }
        K = len(API_KEYS)
        if K == 0:
            return []
        for i in range(K):
            k_i = (current_combo_idx + i) % K
            combos.append((k_i, -1, API_KEYS[k_i], model_dict))

    return combos


def acquire_next_slot(requested_model: str, exclude: set, est_tokens: int = 0,
                      skip_models=None, hd_priority: bool = False, hd_after=None, ignore_block: bool = False,
                      hd_inclusive: bool = False):
    """
    Atomically picks the next viable (key, model) combo AND reserves it
    (records the request timestamp) in one locked step.

    This is the fix for the multi-user race condition: previously,
    "find a viable combo" and "record that a request is using it" were two
    separate lock acquisitions, so two requests arriving at nearly the same
    moment could both pass the RPM check for the same key+model before
    either one recorded its usage — letting concurrent users occasionally
    slip past the RPM limit or collide on the same slot.

    Now the check-then-reserve happens under a single lock hold, so at most
    one caller can ever claim a given (key, model) slot for a given instant.
    Returns (k_i, m_i, key, model) or None if nothing is viable right now.
    """
    with state_lock:
        _maybe_reset_rpd()

        if not API_KEYS:
            return None

        combos = _list_combos_in_order(requested_model, hd_priority=hd_priority, hd_after=hd_after, hd_inclusive=hd_inclusive)
        _honor_block = _block_applies(requested_model) and not ignore_block

        for (k_i, m_i, key, model) in combos:
            if (key, model["name"]) in exclude:
                continue
            if skip_models and _bk(model["name"]) in skip_models:
                continue          # this model already answered 503 high demand in the current round of THIS request
            if _honor_block and _is_model_blocked(model["name"]):
                continue
            if (key, model["name"]) in PERMANENTLY_BROKEN_MODELS:
                continue
            if _is_daily_penalized(key, model["name"]):
                continue
            if _is_rpm_cooldown(key, model["name"]):
                continue
            if not _rpd_available(key, model["name"], model["rpd"]):
                continue
            if not _rpm_available(key, model["name"], model["rpm"]):
                continue
            if est_tokens and not _tpm_ok(key, model["name"], _m_tpm(model), est_tokens):
                continue          # the model's tokens-per-minute budget on this key is used up: another key / model first

            # Reserve immediately, still inside the lock, before returning —
            # this is what closes the race window.
            _record_request(key, model["name"])
            _tpm_record(key, model["name"], est_tokens)
            
            global current_combo_idx
            _pk2 = _pool_key(requested_model)
            if _pk2:
                POOL_RR[_pk2] = POOL_RR.get(_pk2, 0) + 1      # custom model: its own counter
                return (k_i, m_i, key, model)
            # Advance by 1 across the total pool of K*M combinations
            # If we are in specific model mode, we still just advance by 1
            # so it moves to the next key.
            # unbounded counter: each tier takes it modulo its own size
            current_combo_idx += 1
                
            return (k_i, m_i, key, model)

        return None


def get_best_combo(requested_model: str):
    """
    Kept for compatibility with /status and any external callers — returns
    the full viable list WITHOUT reserving anything. The actual proxy path
    uses acquire_next_slot() instead, which is race-free.
    """
    with state_lock:
        _maybe_reset_rpd()
        if not API_KEYS:
            return []
        combos = _list_combos_in_order(requested_model)
        viable = []
        _honor_block = _block_applies(requested_model)
        for (k_i, m_i, key, model) in combos:
            if _honor_block and _is_model_blocked(model["name"]):
                continue
            if (key, model["name"]) in PERMANENTLY_BROKEN_MODELS:
                continue
            if _is_daily_penalized(key, model["name"]):
                continue
            if _is_rpm_cooldown(key, model["name"]):
                continue
            if not _rpd_available(key, model["name"], model["rpd"]):
                continue
            if not _rpm_available(key, model["name"], model["rpm"]):
                continue
            viable.append((k_i, m_i, key, model))
        return viable


# ─── Request logs ─────────────────────────────────────────────────────────────
class _LogDeque(deque):
    """Every log entry gets a unique, increasing id (used by the dashboard to load details on demand)."""
    _seq = itertools.count(1)
    def appendleft(self, entry):
        entry.setdefault("id", next(_LogDeque._seq))
        super().appendleft(entry)

request_logs = _LogDeque(maxlen=50)
# Failed requests are ALSO kept here (last 100), so under heavy traffic the 50 newest successes can never push an
# error off the dashboard before you saw it.
failed_logs = deque(maxlen=100)


def _clip(v, n):
    v = "" if v is None else (v if isinstance(v, str) else str(v))
    return v if len(v) <= n else v[:n] + "…"


def _log_kind(e):
    """ok | warn (200 but a fallback/problem happened) | fail | pending"""
    st = str(e.get("status") or "")
    if st.startswith("Pending"):
        return "pending"
    if st[:1] == "2" and "fail" not in st.lower():
        return "warn" if (e.get("error_detail") or "web fallback" in st.lower()) else "ok"
    return "fail"


def _slim_log(e):
    """Small, fixed-size version of a log entry for the dashboard list (no request body, no attempts, no images)."""
    err = e.get("error_detail")
    return {"id": e.get("id"), "time": e.get("time"), "ip": _clip(e.get("ip"), 60), "status": _clip(e.get("status"), 80),
            "kind": _log_kind(e), "model": _clip(e.get("model"), 80), "route": _clip(e.get("route"), 200),
            "response_ms": e.get("response_ms"), "message": _clip(e.get("message"), 160),
            "streaming": bool(e.get("streaming")),
            "age_ms": (int((time.time() - e["t0"]) * 1000) if e.get("t0") else None),
            "ctx": e.get("ctx_tokens"), "ctx_after": e.get("ctx_after"), "ctx_real": e.get("ctx_real"),
            "is_correct": bool(e.get("is_correct")), "password_used": _clip(e.get("password_used"), 40),
            "error": _clip(err, 600), "n_attempts": len(e.get("attempts") or []),
            "has_detail": bool(e.get("request") or e.get("attempts") or len(str(err or "")) > 600)}


KEEP_SUCCESS_DETAIL = os.environ.get("LOG_KEEP_SUCCESS_DETAIL", "0") == "1"


def _scrub_success(e):
    """A request that succeeded keeps only a one-line summary (time, status, model, route, ms): its request summary,
    attempts and message text are deleted for good, so finished requests cost no memory. Failed requests and
    fallbacks (200 but something went wrong) keep their error + attempts, because that is what you debug with."""
    if KEEP_SUCCESS_DETAIL or e.get("scrubbed"):
        return
    kind = _log_kind(e)
    if kind not in ("ok", "warn"):
        return
    e.pop("request", None)
    e["message"] = _clip(e.get("message"), 40)
    if kind == "ok":
        e.pop("attempts", None)
        e["error_detail"] = None
    e["scrubbed"] = True


_trim_timer = None


def _trim_memory_soon():
    """After a big upload (images) give the freed memory back to the OS: python/glibc otherwise keeps it."""
    global _trim_timer
    if _trim_timer is not None:
        return
    def _do():
        global _trim_timer
        _trim_timer = None
        try:
            gc.collect()
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass
    _trim_timer = threading.Timer(3.0, _do)
    _trim_timer.daemon = True
    _trim_timer.start()


def _log_preview(msg):
    """Short text for a message that may be a multimodal list (text + base64 images). Never str() the raw list."""
    if isinstance(msg, str):
        return msg
    if isinstance(msg, list):
        texts, files = [], 0
        for x in msg:
            if isinstance(x, dict) and x.get("type") in ("text", "input_text"):
                texts.append(str(x.get("text") or ""))
            elif isinstance(x, dict):
                files += 1
            elif isinstance(x, str):
                texts.append(x)
        t = " ".join(texts).strip()
        return (t[:300] + ("…" if len(t) > 300 else "")) + (f" [+{files} image/file]" if files else "")
    return _clip(msg, 300)

# ─── Shared question pool (used by test_all_keys AND auto-test on /add) ───────
# Questions are assigned by model-index so each model always gets a distinct
# prompt.  The list is intentionally longer than the number of models so new
# models added via /add also get a unique question automatically.
MODEL_QUESTIONS = [
    "What is your name? Answer in one sentence.",
    "What is 5 + 3? Just give the number.",
    "What is 10 - 7? Just give the number.",
    "What is 4 × 6? Just give the number.",
    "How old are you? Answer in one sentence.",
    "What color is the sky? One word answer.",
    "What is 2 + 2? Just give the number.",
    "What is the capital of France? One word.",
    "What is 3 × 3? Just give the number.",
    "What is the opposite of hot? One word.",
    "How many days are in a week? Just the number.",
    "What is 100 ÷ 4? Just give the number.",
]

def _question_for_model_idx(m_idx: int) -> str:
    """Return a deterministic question for a model by its index in MODELS."""
    return MODEL_QUESTIONS[m_idx % len(MODEL_QUESTIONS)]

def _test_single_combo(key: str, model_name: str, question: str, timeout: int = 15) -> dict:
    """
    Fire one test call for (key, model_name) and return a result dict.
    Does NOT touch RPM state — purely diagnostic. It DOES count a genuine
    200 towards rpd_count, though: this call is a REAL request against
    Google, so it really does consume a slice of that key+model's daily
    quota whether the router's internal counter knows about it or not.
    Not recording it here used to let "Test All Keys" silently burn real
    RPD headroom that the router still believed was fully available,
    causing later production requests on that key+model to fail with a
    real Google 429 that looked unexplained. Only successes are counted,
    for the same reason _record_rpd_success() only fires on 200 in the
    main proxy path — a 429/503/timeout here didn't consume any quota.
    """
    url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    payload = {"model": model_name, "messages": [{"role": "user", "content": question}], "max_tokens": 60}
    start = time.time()
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=timeout)
        elapsed = round((time.time() - start) * 1000)
        if resp.status_code == 200:
            try:
                text = resp.json()["choices"][0]["message"]["content"].strip()
            except Exception:
                text = resp.text
            with state_lock:
                _maybe_reset_rpd()
                _record_rpd_success(key, model_name)
                _clear_penalty(key, model_name)       # it answered -> it is NOT daily-penalized / cooling down
            return {"key": f"...{key[-4:]}", "model": model_name, "question": question,
                    "status": 200, "ok": True, "response": text, "ms": elapsed}
        else:
            try:
                err_msg = json.dumps(resp.json(), indent=2)
            except Exception:
                err_msg = resp.text
            return {"key": f"...{key[-4:]}", "model": model_name, "question": question,
                    "status": resp.status_code, "ok": False, "response": err_msg, "ms": elapsed}
    except Exception as e:
        return {"key": f"...{key[-4:]}", "model": model_name, "question": question,
                "status": 0, "ok": False,
                "response": f"Exception: {str(e)}",
                "ms": round((time.time() - start) * 1000)}

# ─── Test All Keys Route ───────────────────────────────────────────────────────
@app.route('/test_keys', methods=['GET'])
def test_all_keys():
    """
    Test every (key, model) combo with a simple 'What is your name?' message.
    Returns JSON with results for each combo — used by the dashboard Test button.
    These are REAL calls to Google, made directly (bypassing the router's
    combo-picking logic) — but a successful one now still counts against
    that key+model's tracked RPD, since it really did use up real quota.
    Auth: Bearer password required.
    """
    expected_pass = os.environ.get("PASSWORD", "")
    auth_header   = request.headers.get("Authorization", "")
    _lk = _auth_locked_secs()
    if _lk:
        return _auth_locked_response(_lk)
    bearer_ok = _pw_eq(auth_header, f"Bearer {expected_pass}")
    basic_ok  = False
    if auth_header.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
            _, pwd = decoded.split(":", 1)
            basic_ok = _pw_eq(pwd, expected_pass)
        except Exception:
            pass
    if not bearer_ok and not basic_ok:
        if auth_header:
            _auth_failed()
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="WAPI Test"'})
    _auth_succeeded()

    # Questions are assigned by model-index using the shared MODEL_QUESTIONS pool
    # defined near /add — so newly added models automatically get a unique question
    # without any code change here.
    results = []

    # Optional filters (combine freely):
    #   ?key=<last chars of a key>  -> that ONE key on every model
    #   ?model=<model name>         -> that ONE model on every key
    #   ?key=..&model=..            -> a single (key, model) pair
    target_key_preview = request.args.get("key")
    target_model = (request.args.get("model") or "").strip().split("/")[-1]

    # Concurrency: firing all 72 combos at once (32 workers, near-simultaneous
    # TLS connections to the SAME Google host from this ONE server IP) reads
    # to Google's edge like a connection-flood, not 72 independent users --
    # it can trigger raw connection resets (SSLEOFError, SSLZeroReturnError,
    # "Remote end closed connection") on a big chunk of the batch that have
    # nothing to do with any key's real quota/health. A lower worker count
    # plus a small stagger between submissions keeps this a genuine health
    # check instead of a self-inflicted burst that makes healthy keys look
    # broken.
    tasks = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        for key in API_KEYS:
            if target_key_preview:
                clean_preview = target_key_preview.replace("...", "").strip()
                if not key.endswith(clean_preview):
                    continue
            model_list = [(i, m["name"]) for i, m in enumerate(MODELS)
                          if not target_model or m["name"].lower() == target_model.lower()]
            if target_model and not model_list:       # a model that is not in GEMINI_MODELS: test it as typed
                model_list = [(0, target_model)]
            for m_idx, model_name in model_list:
                question   = _question_for_model_idx(m_idx)
                tasks.append(executor.submit(_test_single_combo, key, model_name, question))
                time.sleep(0.12)  # stagger submissions so connections open gradually

    results = [t.result() for t in tasks]
    for r in results:                       # tests run even for blocked models (diagnostic) - just tell the page
        r["blocked_left"] = int(_model_block_left(r["model"]))

    total = len(results)
    ok_count = sum(1 for r in results if r["ok"])
    return jsonify({
        "total": total,
        "ok": ok_count,
        "failed": total - ok_count,
        "results": results
    })

# ─── Wrong-password rate limit (brute-force guard) ───────────────────────────────
# One shared PASSWORD protects the API, the dashboard and the admin routes, so guessing it must be slow.
# AUTH_FAIL_MAX wrong passwords from one IP inside AUTH_FAIL_WINDOW seconds -> that IP is refused (HTTP 429, even with the
# right password) for AUTH_LOCK_SECS. Requests WITHOUT any credentials (the browser's first login prompt) are not counted.
# The IP is nginx's X-Real-IP (nginx overwrites it, a client cannot fake it; gunicorn only listens on 127.0.0.1), then the
# LAST X-Forwarded-For entry (the one nginx added), then the socket address. AUTH_RATELIMIT=0 switches the limit off.
# State is in memory: a restart / redeploy clears every lock.
import hmac as _hmac
AUTH_RATELIMIT = os.environ.get("AUTH_RATELIMIT", "1") != "0"
AUTH_FAIL_MAX = int(os.environ.get("AUTH_FAIL_MAX", "10"))
AUTH_FAIL_WINDOW = float(os.environ.get("AUTH_FAIL_WINDOW", "600"))
AUTH_LOCK_SECS = float(os.environ.get("AUTH_LOCK_SECS", "900"))
_AUTH_MAX_TRACKED = 5000
_auth_fails: dict = {}          # ip -> [timestamps of recent wrong passwords]
_auth_locked: dict = {}         # ip -> unix time until which the IP is refused
_auth_state_lock = threading.Lock()


def _pw_eq(a, b) -> bool:
    """Constant-time string compare (a plain == leaks how many leading characters matched)."""
    return _hmac.compare_digest(str(a or "").encode("utf-8"), str(b or "").encode("utf-8"))


def _auth_client_ip() -> str:
    ip = (request.headers.get("X-Real-IP") or "").strip()
    if ip:
        return ip
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[-1].strip()
    return request.remote_addr or "?"


def _auth_locked_secs() -> int:
    """Seconds this client is still refused (0 = free)."""
    if not AUTH_RATELIMIT:
        return 0
    ip, now = _auth_client_ip(), time.time()
    with _auth_state_lock:
        until = _auth_locked.get(ip, 0)
        if until > now:
            return int(until - now) + 1
        if until:
            _auth_locked.pop(ip, None)
    return 0


def _auth_failed():
    """Call when a request carried credentials and they were WRONG."""
    if not AUTH_RATELIMIT:
        return
    ip, now = _auth_client_ip(), time.time()
    with _auth_state_lock:
        lst = [t for t in _auth_fails.get(ip, []) if now - t < AUTH_FAIL_WINDOW]
        lst.append(now)
        _auth_fails[ip] = lst
        if len(lst) >= AUTH_FAIL_MAX:
            _auth_locked[ip] = now + AUTH_LOCK_SECS
            _auth_fails.pop(ip, None)
            print(f"[AUTH LOCK] {ip}: {AUTH_FAIL_MAX} wrong passwords in {int(AUTH_FAIL_WINDOW)}s -> refused for {int(AUTH_LOCK_SECS)}s", flush=True)
        if len(_auth_fails) > _AUTH_MAX_TRACKED:                       # never grow without bound
            for k in [k for k, v in _auth_fails.items() if not v or now - v[-1] >= AUTH_FAIL_WINDOW]:
                _auth_fails.pop(k, None)
            while len(_auth_fails) > _AUTH_MAX_TRACKED:
                _auth_fails.pop(next(iter(_auth_fails)), None)
        if len(_auth_locked) > _AUTH_MAX_TRACKED:
            for k in [k for k, v in _auth_locked.items() if v <= now]:
                _auth_locked.pop(k, None)


def _auth_succeeded():
    if _auth_fails:
        with _auth_state_lock:
            _auth_fails.pop(_auth_client_ip(), None)


def _auth_locked_response(secs):
    return Response(json.dumps({"error": {"message": f"Too many wrong passwords from this address. Try again in {secs} s.",
                                          "type": "too_many_attempts"}}),
                    429, {"Content-Type": "application/json", "Retry-After": str(secs)})


# ─── Auth ─────────────────────────────────────────────────────────────────────
def check_browser_auth(username, password):
    return _pw_eq(password or "", os.environ.get("PASSWORD", ""))

def request_browser_login():
    return Response('Login Required', 401,
        {'WWW-Authenticate': 'Basic realm="Admin (password field = your API PASSWORD)"'})

def requires_browser_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        _lk = _auth_locked_secs()
        if _lk:
            return _auth_locked_response(_lk)
        auth = request.authorization
        if not auth:
            return request_browser_login()                 # first visit: the browser has not asked for a password yet (not a failure)
        if not check_browser_auth(auth.username, auth.password):
            _auth_failed()
            return request_browser_login()
        _auth_succeeded()
        return f(*args, **kwargs)
    return decorated

# ─── LIVE CAPTURE (RAM only, short-lived) ─────────────────────────────────────
# Full request (messages, tool calls, tools) + full response (text, tool calls) + the route trail of every
# /v1/chat/completions|responses request. NOTHING is written to disk or MongoDB. The record lives in RAM for
# LIVE_TTL seconds after the request ended; the /logs page in YOUR browser pulls it and keeps it in the browser's
# IndexedDB, so the server never has to hold history. Pending requests are visible while they run.
LIVE_TTL = float(os.environ.get("LIVE_TTL", "300"))
LIVE_MAX = int(os.environ.get("LIVE_MAX", "120"))
BOOT_ID = str(int(time.time()))
live_full = collections.OrderedDict()   # log id -> record
live_lock = threading.Lock()


def _live_prune():
    now = time.time()
    for k in list(live_full):
        r = live_full[k]
        age = now - (r.get("t1") or r["t0"])
        if (r["done"] and age > LIVE_TTL) or age > 900:
            live_full.pop(k, None)
    while len(live_full) > LIVE_MAX:
        live_full.popitem(last=False)


def _lc(v, n):
    v = "" if v is None else (v if isinstance(v, str) else str(v))
    return v if len(v) <= n else v[:n] + "…[+" + str(len(v) - n) + " chars]"


def _live_content(c, n):
    if isinstance(c, str):
        return _lc(c, n)
    if isinstance(c, list):
        out = []
        for x in c:
            if isinstance(x, dict):
                t = x.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    out.append(_lc(x.get("text"), n))
                else:
                    u = x.get("image_url")
                    size = len((u.get("url") if isinstance(u, dict) else u) or x.get("file_data") or x.get("data") or "")
                    out.append(f"[{t or 'file'} ~{size // 1024} KB]")
            else:
                out.append(_lc(x, n))
        return "\n".join(out)
    return _lc(c, n)


def _live_tcs(tcs):
    out = []
    for tc in (tcs or []):
        if isinstance(tc, dict):
            fn = tc.get("function") or tc
            out.append({"id": tc.get("id") or tc.get("call_id"), "name": fn.get("name"),
                        "arguments": _lc(fn.get("arguments") if not isinstance(fn.get("arguments"), (dict, list)) else json.dumps(fn.get("arguments"), ensure_ascii=False), 4000)})
    return out


def _live_msg(m):
    if not isinstance(m, dict):
        return {"role": "?", "content": _lc(m, 2000)}
    role = m.get("role") or m.get("type") or "?"
    d = {"role": role}
    if m.get("name"):
        d["name"] = m["name"]
    if m.get("tool_call_id") or m.get("call_id"):
        d["tool_call_id"] = m.get("tool_call_id") or m.get("call_id")
    if "content" in m:
        d["content"] = _live_content(m.get("content"), 2500 if role in ("system", "developer") else 4000)
    elif "output" in m:                      # Responses API function_call_output
        d["content"] = _live_content(m.get("output"), 4000)
    elif "text" in m:
        d["content"] = _lc(m.get("text"), 4000)
    if m.get("tool_calls"):
        d["tool_calls"] = _live_tcs(m["tool_calls"])
    if role == "function_call":              # Responses API function_call item
        d["tool_calls"] = _live_tcs([m])
    return d


def _live_req(raw, path):
    msgs = raw.get("messages")
    if msgs is None:
        inp = raw.get("input")
        msgs = [{"role": "user", "content": inp}] if isinstance(inp, str) else list(inp or [])
        if raw.get("instructions"):
            msgs = [{"role": "system", "content": raw["instructions"]}] + msgs
    msgs = [m for m in (msgs or [])]
    tools = []
    for t in (raw.get("tools") or []):
        if isinstance(t, dict):
            fn = t.get("function") or t
            try:
                ps = json.dumps(fn.get("parameters") or {}, ensure_ascii=False)
            except Exception:
                ps = ""
            tools.append({"name": str(fn.get("name") or t.get("type") or "?"), "description": _lc(fn.get("description"), 300), "parameters": _lc(ps, 1200)})
    params = {k: raw[k] for k in ("model", "stream", "temperature", "top_p", "max_tokens", "max_completion_tokens",
                                  "tool_choice", "reasoning_effort", "response_format") if k in raw}
    return {"path": path, "params": params, "n_messages": len(msgs),
            "messages": [_live_msg(m) for m in msgs[-30:]], "messages_cut": max(0, len(msgs) - 30), "tools": tools[:60]}


# ─── Stop a pending request from the dashboard ────────────────────────────────────────────────────────────
# Every logged request gets a cancel Event (registered by its log id). POST /request_cancel {"id": N} or {"all": true}
# sets it; proxy_chat checks it before every attempt, sleeps on it (so waiting for a free key ends at once) and
# runs the Google call in a helper thread it can walk away from. The client gets 499 "request_cancelled"
# (a 4xx that SDKs do not retry). A call that Google already received cannot be recalled (it still counts there).
class RequestCancelled(Exception):
    pass


CANCELS = {}                       # log id -> {"ev": Event, "entry": log_entry, "t": monotonic}
_cancels_lock = threading.Lock()


def _cancel_register(log_entry):
    ev = threading.Event()
    g.cancel = ev
    with _cancels_lock:
        CANCELS[log_entry["id"]] = {"ev": ev, "entry": log_entry, "t": time.monotonic()}
        if len(CANCELS) > 3000:        # safety net; normal removal happens in after_request
            for k in sorted(CANCELS, key=lambda i: CANCELS[i]["t"])[:len(CANCELS) - 2000]:
                CANCELS.pop(k, None)


def _cancel_forget(log_entry):
    try:
        with _cancels_lock:
            CANCELS.pop(log_entry.get("id"), None)
    except Exception:
        pass


def _cancelled() -> bool:
    ev = getattr(g, "cancel", None)
    return ev is not None and ev.is_set()


def _cancel_sleep(secs):
    """time.sleep that wakes up at once when the request is stopped."""
    ev = getattr(g, "cancel", None)
    if ev is None:
        time.sleep(secs)
    else:
        ev.wait(secs)


def _post_cancellable(url, **kw):
    """requests.post that can be abandoned when the request is stopped (the call runs in a helper thread)."""
    ev = getattr(g, "cancel", None)
    if ev is None:
        return requests.post(url, **kw)
    box = {}
    def _run():
        try:
            box["resp"] = requests.post(url, **kw)
        except BaseException as e:          # noqa: BLE001 - handed back to the caller
            box["exc"] = e
    t = threading.Thread(target=_run, daemon=True, name="wapi-post")
    t.start()
    while t.is_alive():
        t.join(0.4)
        if ev.is_set() and t.is_alive():
            def _reap():                      # close the abandoned answer as soon as it arrives (no leaked socket)
                t.join()
                r = box.get("resp")
                if r is not None:
                    try:
                        r.close()
                    except Exception:
                        pass
            threading.Thread(target=_reap, daemon=True, name="wapi-post-reap").start()
            raise RequestCancelled()
    if "exc" in box:
        raise box["exc"]
    if ev.is_set():                           # finished at the same moment the stop arrived
        try:
            box["resp"].close()
        except Exception:
            pass
        raise RequestCancelled()
    return box["resp"]


def _cancel_response():
    _trail("stopped by admin")
    if hasattr(g, "log_entry"):
        g.log_entry["status"] = "499 Stopped by admin"
        g.log_entry["error_detail"] = "stopped from the dashboard while pending"
        g.log_entry["route"] = (g.log_entry.get("route") or "") + " (stopped)"
    with state_lock:
        metrics["failed_requests"] = metrics.get("failed_requests", 0) + 1
    return Response(json.dumps({"error": {"message": "Request stopped by the admin.", "type": "request_cancelled",
                                          "code": "request_cancelled"}}), 499, {"Content-Type": "application/json"})


def _live_begin(log_entry, raw, path):
    try:
        rec = {"id": log_entry["id"], "boot": BOOT_ID, "t0": log_entry.get("t0") or time.time(), "t1": None, "done": False,
               "req": _live_req(raw, path), "resp": None, "trail": [], "attempts": [], "log": log_entry}
        with live_lock:
            live_full[rec["id"]] = rec
            _live_prune()
        g.live = rec
    except Exception as e:
        print(f"[LIVE] begin failed: {e}")


def _live_attach(attempt_errors):
    rec = getattr(g, "live", None)
    if rec is not None:
        rec["attempts"] = attempt_errors      # same list object -> always current


def _trail(text):
    try:
        rec = getattr(g, "live", None)
        if rec is not None and len(rec["trail"]) < 80:
            rec["trail"].append(f"+{int((time.time() - rec['t0']) * 1000)}ms {text}")
    except Exception:
        pass


def _live_resp_from_json(j):
    out = {}
    if not isinstance(j, dict):
        return out
    if "choices" in j:
        ch = (j.get("choices") or [{}])[0] or {}
        m = ch.get("message") or {}
        out["text"] = _lc(m.get("content") or "", 20000)
        out["tool_calls"] = _live_tcs(m.get("tool_calls"))
        out["finish_reason"] = ch.get("finish_reason")
    elif isinstance(j.get("output"), list):
        texts, tcs = [], []
        for it in j["output"]:
            if not isinstance(it, dict):
                continue
            if it.get("type") == "message":
                for c in (it.get("content") or []):
                    if isinstance(c, dict) and c.get("text"):
                        texts.append(str(c["text"]))
            elif it.get("type") == "function_call":
                tcs.append(it)
        out["text"] = _lc("".join(texts), 20000)
        out["tool_calls"] = _live_tcs(tcs)
    if j.get("error"):
        try:
            out["error"] = _lc(json.dumps(j["error"], ensure_ascii=False), 3000)
        except Exception:
            out["error"] = _lc(j["error"], 3000)
    if isinstance(j.get("usage"), dict):
        out["usage"] = j["usage"]
    return out


class _LiveAcc:
    """Collects the answer of an SSE stream (chat deltas + tool-call deltas + Responses 'completed') while it is relayed."""
    def __init__(self):
        self.buf = b""
        self.text = []
        self.n = 0
        self.tcs = {}
        self.finish = None
        self.usage = None
        self.final = None

    def feed(self, chunk):
        self.buf += chunk
        if b"\n" not in self.buf:
            if len(self.buf) > 262144:      # one giant line / binary download: never keep it all in RAM
                self.buf = b""
            return
        *lines, self.buf = self.buf.split(b"\n")
        for ln in lines:
            ln = ln.strip()
            if not ln.startswith(b"data:") or ln.endswith(b"[DONE]"):
                continue
            try:
                o = json.loads(ln[5:].strip())
            except Exception:
                continue
            if o.get("type") == "response.completed":
                self.final = o.get("response")
                continue
            if isinstance(o.get("usage"), dict):
                self.usage = o["usage"]
            for ch in (o.get("choices") or []):
                d = ch.get("delta") or {}
                c = d.get("content")
                if c and self.n < 20000:
                    self.text.append(c)
                    self.n += len(c)
                for tc in (d.get("tool_calls") or []):
                    cur = self.tcs.setdefault(tc.get("index", 0), {"id": None, "name": "", "arguments": ""})
                    if tc.get("id"):
                        cur["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        cur["name"] += fn["name"]
                    if fn.get("arguments") and len(cur["arguments"]) < 4000:
                        cur["arguments"] += fn["arguments"]
                if ch.get("finish_reason"):
                    self.finish = ch["finish_reason"]

    def result(self):
        if self.final:
            return _live_resp_from_json(self.final)
        out = {"text": _lc("".join(self.text), 20000), "tool_calls": list(self.tcs.values()), "finish_reason": self.finish}
        if self.usage:
            out["usage"] = self.usage
        return out


def _live_finish(rec, resp_obj, status_code):
    rec["resp"] = dict(resp_obj or {}, status_code=status_code)
    rec["t1"] = time.time()
    rec["done"] = True


def _live_wrap_stream(it, rec, status_code):
    acc = _LiveAcc()
    def gen():
        for chunk in it:
            try:
                acc.feed(chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", "replace"))
            except Exception:
                pass
            yield chunk
    def _done():
        try:
            if not rec["done"]:
                _live_finish(rec, acc.result(), status_code)
        finally:
            close = getattr(it, "close", None)
            if close:
                try: close()
                except Exception: pass
    return _GuardedIter(gen(), _done)


def _live_after(response):
    rec = getattr(g, "live", None)
    if rec is None or rec["done"]:
        return
    if response.is_streamed:
        response.response = _live_wrap_stream(response.response, rec, response.status_code)
        return
    if response.direct_passthrough:
        _live_finish(rec, {}, response.status_code)
        return
    body = response.get_data()
    obj = {}
    if len(body) < 4_000_000 and "json" in (response.mimetype or ""):
        try:
            obj = _live_resp_from_json(json.loads(body.decode("utf-8", "replace")))
        except Exception:
            obj = {"text": _lc(body.decode("utf-8", "replace"), 3000)}
    _live_finish(rec, obj, response.status_code)


def _live_public(r):
    return {"id": r["id"], "boot": r["boot"], "t0": r["t0"], "t1": r["t1"], "done": r["done"], "req": r["req"],
            "resp": r["resp"], "trail": list(r["trail"]), "attempts": [_lc(a, 700) for a in list(r["attempts"])[-25:]],
            "slim": _slim_log(r["log"])}


def _live_view(since, boot, pending):
    if boot != BOOT_ID:
        since, pending = 0, set()
    with live_lock:
        _live_prune()
        recs = [r for r in live_full.values() if r["id"] > since or r["id"] in pending]
    return jsonify({"boot": BOOT_ID, "recs": [_live_public(r) for r in recs[:60]]})


@app.before_request
def strict_password_and_log():
    if request.method == 'OPTIONS':
        return
    if request.path in ['/ping', '/healthz', '/logs', '/dashboard_data', '/status', '/test_keys', '/release_daily', '/router/release_daily',
                        '/model_block', '/router/model_block', '/model_config', '/router/model_config', '/model_available', '/router/model_available', '/model_test', '/router/model_test',
                        '/model_last', '/router/model_last', '/model_pool', '/router/model_pool', '/routing_mode', '/router/routing_mode', '/request_cancel', '/router/request_cancel',
                        '/test_penalized', '/router/test_penalized']:
        return
    if request.path == WEBAPI_PREFIX or request.path.startswith(WEBAPI_PREFIX + '/'):
        return  # /api/web/v1 -> own auth inside webapi_proxy() (Bearer OR browser Basic)
    g._log_start = request.environ.get("wapi.t0_mono") or time.monotonic()  # arrival time (see the wrapper), for response_ms in after_request
    expected_pass = os.environ.get("PASSWORD", "")
    auth_header   = request.headers.get("Authorization", "")
    _lk = _auth_locked_secs()
    if _lk:
        return _auth_locked_response(_lk)       # refused before anything is logged: a guessing attack must not flood the log
    is_correct    = _pw_eq(auth_header, f"Bearer {expected_pass}")
    if is_correct:
        _auth_succeeded()
    elif auth_header:
        _auth_failed()

    msg = ""
    if request.is_json:
        try:
            body = request.get_json(silent=True) or {}
            msgs = body.get("messages", [])
            if msgs:
                msg = msgs[-1].get("content", "")
        except Exception:
            pass

    _files_note = ""
    if isinstance(msg, list):                      # multimodal: text parts + images/files (never str() the raw list)
        _n = sum(1 for x in msg if isinstance(x, dict) and x.get("type") not in ("text", "input_text"))
        _files_note = f" [+{_n} image/file]" if _n else ""
        msg = " ".join(str(x.get("text") or "") for x in msg if isinstance(x, dict) and x.get("type") in ("text", "input_text")).strip()
    msg = _log_preview(msg)
    if isinstance(msg, str) and len(msg) > 1:
        formatted_msg = f"{msg[0]}...{msg[-1]}" + _files_note
    else:
        formatted_msg = (str(msg) if msg else "") + _files_note

    log_entry = {
        "time": datetime.datetime.fromtimestamp(request.environ.get("wapi.t0_wall") or time.time(), IST).strftime("%Y-%m-%d %H:%M:%S"),
        "ip": request.headers.get("Cf-Connecting-Ip",
              request.headers.get("X-Forwarded-For", request.remote_addr)),
        "path": request.path,
        "password_used": "*** HIDDEN (CORRECT) ***" if is_correct else auth_header,
        "is_correct": is_correct,
        "message": formatted_msg,
        "model": None,           # filled in on a successful 200 (which key/model served it)
        "response_ms": None,     # filled in in after_request below
        "t0": request.environ.get("wapi.t0_wall") or time.time(),       # when the request ARRIVED (epoch s): the dashboard shows the running time of pending / streaming rows
        "streaming": False,      # True while the answer is still being streamed to the client
        "error_detail": None,    # filled in on failure -- WHY it failed, not just the status code
        "status": "Pending..."
    }
    # Request details for EVERY logged request (proxy_chat replaces this with a richer summary).
    # Bodies are only read for JSON (already parsed above) - never for uploads, so multipart parsing stays intact.
    _body_note = "(no body)"
    if request.is_json:
        try:
            _braw = request.get_data()
            _bt = _braw[:500].decode("utf-8", "replace")
            _body_note = f"body ({len(_braw) // 1024} KB):\n" + _bt + ("…" if len(_braw) > 500 else "")
        except Exception:
            _body_note = "(unreadable body)"
    elif request.content_length:
        _body_note = f"body: {request.content_length} bytes ({request.mimetype})"
    log_entry["request"] = f"{request.method} {request.full_path.rstrip('?')}\n{_body_note}\nheaders:\n{_safe_headers(request.headers)}"
    log_entry["route"] = None
    g.log_entry = log_entry
    request_logs.appendleft(log_entry)
    _cancel_register(log_entry)

    if not is_correct:
        log_entry["status"] = "401 Blocked"
        return jsonify({"error": "Unauthorized Access. Invalid Password."}), 401

@app.after_request
def update_log_status(response):
    if hasattr(g, 'log_entry'):
        _cancel_forget(g.log_entry)        # no longer pending (a stream that already started cannot be stopped here)
        if g.log_entry["status"] == "Pending...":
            g.log_entry["status"] = f"{response.status_code} {'Success' if response.status_code == 200 else 'Failed'}"
        if request.url_rule is None and response.status_code in (404, 405) and not g.log_entry.get("error_detail"):
            # Flask itself answered (no route matched) -> nothing was forwarded to Gemini / WebAI.
            if response.status_code == 405:
                g.log_entry["error_detail"] = (f"405: route {request.path} exists but method {request.method} is not allowed "
                                               f"(allowed: {response.headers.get('Allow', '?')})")
            else:
                _valid = sorted({r.rule for r in app.url_map.iter_rules() if r.endpoint != "static"})
                g.log_entry["error_detail"] = (f"404: wapi router has NO route '{request.path}' (nothing was forwarded to Gemini/WebAI). "
                                               f"Wrong URL from the client? Via nginx use /wapi/<route>. Valid routes: {', '.join(_valid)}")
            g.log_entry["route"] = "No route matched (not forwarded anywhere)"
        if response.status_code >= 400 and not g.log_entry.get("error_detail") and not response.is_streamed:
            try:
                g.log_entry["error_detail"] = _short_err(response.get_data(as_text=True), 400)
            except Exception:
                pass
        if g.log_entry.get("response_ms") is None and hasattr(g, "_log_start"):
            g.log_entry["response_ms"] = round((time.monotonic() - g._log_start) * 1000)
        try:                       # logging bookkeeping must never be able to change or break a response
            if _log_kind(g.log_entry) == "fail" and not g.log_entry.get("_in_failed"):
                g.log_entry["_in_failed"] = True
                failed_logs.appendleft(g.log_entry)
            _scrub_success(g.log_entry)
        except Exception:
            pass
    try:
        _live_after(response)
    except Exception as _e:
        print(f"[LIVE] after failed: {_e}")
    try:
        if (request.content_length or 0) > 1_000_000:
            _trim_memory_soon()
    except Exception:
        pass
    return response

# ─── Dashboard ────────────────────────────────────────────────────────────────
@app.route('/dashboard_data', methods=['GET'])
@requires_browser_auth
def api_dashboard_data():
    if request.args.get("detail") is not None:
        return _log_detail(request.args.get("detail"))
    if request.args.get("live_since") is not None:
        try:
            _since = int(request.args.get("live_since") or 0)
        except ValueError:
            _since = 0
        _pend = {int(x) for x in (request.args.get("pending") or "").split(",") if x.strip().isdigit()}
        return _live_view(_since, request.args.get("boot", ""), _pend)
    now = time.time()
    now_mono = time.monotonic()
    with state_lock:
        _maybe_reset_rpd()
        mins_to_midnight = max(1.0, round((_next_google_reset_ts() - now) / 60, 1))   # next Google reset, not IST midnight
        active_models_snap = get_active_models()

        penalized = {}
        for (k, m), ts in key_daily_penalty.items():
            if ts > now:
                penalized[f"{k[:5]}...{k[-5:]}|{m}"] = round((ts - now) / 60, 1)
        for k in API_KEYS:
            for m_obj in active_models_snap:
                mn = m_obj["name"]
                label = f"{k[:5]}...{k[-5:]}|{mn}"
                if label not in penalized:
                    if (k, mn) in PERMANENTLY_BROKEN_MODELS:
                        penalized[label] = mins_to_midnight
                    elif not _rpd_available(k, mn, m_obj["rpd"]):
                        penalized[label] = mins_to_midnight

        cooldowns = {
            f"{k[:5]}...{k[-5:]}|{m}": round(ts - now_mono, 1)
            for (k, m), ts in rpm_cooldown.items() if ts > now_mono
        }
        key_list = [f"...{k[-4:]}" for k in API_KEYS]
        tpm_usage = {}
        for m in active_models_snap:
            lim = _m_tpm(m)
            rows = {f"...{k[-4:]}": _tpm_used(k, m["name"]) for k in API_KEYS}
            tpm_usage[m["name"]] = {"limit": lim, "used": sum(rows.values()), "keys": rows,
                                    "total_sent": sum(tpm_total.get((k, m["name"]), 0) for k in API_KEYS),
                                    "free_keys": sum(1 for k in API_KEYS if rows[f"...{k[-4:]}"] < lim)}
        # Per-model: count of available keys and list of penalized key last-5 digits
        model_key_info = {}
        for m in active_models_snap:
            mn = m["name"]
            pen_keys = []
            available = 0
            pen_detail = []
            for k in API_KEYS:
                if _is_daily_penalized(k, mn) or (k, mn) in PERMANENTLY_BROKEN_MODELS or not _rpd_available(k, mn, m["rpd"]):
                    pen_keys.append(k[-5:])
                    e = PENALTY_ERR.get((k, mn))
                    until = key_daily_penalty.get((k, mn), 0)
                    if _is_daily_penalized(k, mn):
                        reason = "Daily limit (Google 429)"
                    elif (k, mn) in PERMANENTLY_BROKEN_MODELS:
                        reason = "Marked broken for this key (Google refused this model on it)"
                    else:
                        reason = f"Router's own count: {rpd_count.get((k, mn), 0)}/{m['rpd']} requests used today (RPD {m['rpd']})"
                    pen_detail.append({
                        "key": "…" + k[-5:], "reason": reason,
                        "unlock_min": round((until - now) / 60, 1) if until > now else mins_to_midnight,
                        "status": (e or {}).get("status"),
                        "when": datetime.datetime.fromtimestamp(e["ts"], IST).strftime("%Y-%m-%d %H:%M:%S IST") if e else "",
                        "error": (e or {}).get("text") or "No Google error text stored (the penalty is older than the last restart, or it came from the router's own request count).",
                    })
                else:
                    available += 1
            model_key_info[mn] = {"available": available, "penalized_last5": pen_keys, "pen": pen_detail,
                                  "blocked_left": int(_model_block_left(mn))}
    return jsonify({
        "metrics": metrics,
        "active_keys": len(API_KEYS),
        "key_list": key_list,
        "penalized_keys": penalized,
        "rpm_cooldowns": cooldowns,
        "models": active_models_snap,
        "model_key_info": model_key_info,
        "model_blocks": _model_blocks_view(),
        "last_models": _last_view(),
        "model_pools": _pool_view(),
        "routing_mode": _routing_view(),
        "usage": _usage_view(),
        "tpm_usage": tpm_usage,
        "model_cfg": {m["name"]: {"saved": m["saved"], "in_env": m["in_env"]} for m in _cfg_view()},
        **_dash_logs(request.args.get("slim") == "1"),
    })


def _dash_logs(slim):
    recent = list(request_logs)
    if not slim:      # old format (kept for any other client); only the huge message text is clipped
        return {"logs": [dict(e, message=_clip(e.get("message"), 2000)) for e in recent]}
    ids = {e.get("id") for e in recent}
    older = [e for e in list(failed_logs) if e.get("id") not in ids]
    return {"logs": [_slim_log(e) for e in recent], "older_errors": [_slim_log(e) for e in older]}


def _log_detail(raw_id):
    """Heavy part of ONE log entry (request summary, every attempt, full error), loaded only when you click Details."""
    try:
        want = int(raw_id)
    except (TypeError, ValueError):
        return jsonify({"error": "bad id"}), 400
    e = next((x for x in list(request_logs) + list(failed_logs) if x.get("id") == want), None)
    if e is None:
        return jsonify({"error": "log entry is gone (only the newest requests are kept)"}), 404
    req, err = str(e.get("request") or ""), str(e.get("error_detail") or "")
    att = [_clip(a, 700) for a in (e.get("attempts") or [])[-20:]]
    return jsonify({"id": want, "request": _clip(req, 8000), "request_truncated": len(req) > 8000,
                    "error_detail": _clip(err, 8000), "error_truncated": len(err) > 8000, "attempts": att})

def _admin_ok() -> bool:
    """Bearer <PASSWORD> (scripts / curl) OR browser Basic auth (dashboard). Refuses everything when PASSWORD is unset."""
    import hmac
    expected = os.environ.get("PASSWORD", "")
    if not expected:
        return False
    if _auth_locked_secs():
        return False
    h = request.headers.get("Authorization", "")
    if h.startswith("Bearer ") and hmac.compare_digest(h[7:], expected):
        _auth_succeeded()
        return True
    a = request.authorization
    if a and a.password is not None and hmac.compare_digest(str(a.password), expected):
        _auth_succeeded()
        return True
    if h:
        _auth_failed()
    return False


@app.route('/model_block', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
@app.route('/router/model_block', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
def model_block_api():
    """Block a model on ALL keys for a custom time, list the blocks, or lift them.
      GET                                    -> {"blocks": [...]}
      POST {"model": "gemini-3.5-flash", "duration": "43d"}            (1h, 6h, 1d, 43d, 90m, 2h30m, 1w, 3mo, forever)
      POST {"model": "...", "seconds"|"minutes"|"hours"|"days": N}     numeric alternatives
      POST {"model": "...", "until": "2026-12-31T23:59" | <epoch>}     absolute end (IST when no zone is given)
           optional "reason": "why"
      POST {"action": "unblock", "model": "..."}  or  DELETE ?model=...  -> lift one block
      POST {"action": "unblock_all"}              or  DELETE            -> lift every block
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    body = request.get_json(silent=True) or {}
    if request.method == 'GET':
        return jsonify({"blocks": _model_blocks_view()})

    action = str(body.get("action") or ("unblock" if request.method == 'DELETE' else "block")).lower()
    model = str(body.get("model") or request.args.get("model") or "").strip()

    if action in ("unblock_all", "clear") or (action == "unblock" and model in ("*", "all")) \
            or (request.method == 'DELETE' and not model):
        with state_lock:
            n = len(MODEL_BLOCKS)
            MODEL_BLOCKS.clear()
        _blocks_persist("clear")
        print(f"[MODEL BLOCK] all blocks lifted ({n})")
        return jsonify({"unblocked": n, "blocks": []})

    if not model or _bk(model) in _GENERIC_MODEL_ALIASES:
        return jsonify({"error": "model is required (a real model name, not auto/default)"}), 400
    bk = _bk(model)

    if action == "unblock":
        with state_lock:
            was = MODEL_BLOCKS.pop(bk, None)
        _blocks_persist("del", bk)
        print(f"[MODEL BLOCK] {model} unblocked")
        return jsonify({"unblocked": 1 if was else 0, "model": model, "blocks": _model_blocks_view()})

    if action != "block":
        return jsonify({"error": f"unknown action '{action}' (block | unblock | unblock_all)"}), 400

    now = time.time()
    secs = None
    if body.get("duration") not in (None, ""):
        secs = parse_duration(body.get("duration"))
        if secs is None:
            return jsonify({"error": f"cannot read duration '{body.get('duration')}' - use e.g. 1h, 1d, 43d, 90m, 2h30m, 1w, forever"}), 400
    else:
        for field, mult in (("seconds", 1), ("minutes", 60), ("hours", 3600), ("days", 86400)):
            if body.get(field) not in (None, ""):
                try:
                    secs = float(body[field]) * mult
                except (TypeError, ValueError):
                    return jsonify({"error": f"'{field}' must be a number"}), 400
                break
        if secs is None and body.get("until") not in (None, ""):
            u = body["until"]
            try:
                if isinstance(u, (int, float)) or re.fullmatch(r"\d+(\.\d+)?", str(u).strip()):
                    end = float(u)
                else:
                    dt = datetime.datetime.fromisoformat(str(u).strip().replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=IST)
                    end = dt.timestamp()
            except ValueError:
                return jsonify({"error": f"cannot read until '{u}' - use e.g. 2026-12-31T23:59 (IST) or an epoch"}), 400
            secs = end - now
    if secs is None:
        return jsonify({"error": "give a duration (e.g. \"duration\": \"43d\") or seconds/minutes/hours/days or until"}), 400
    if secs <= 0:
        return jsonify({"error": "the block time must be in the future"}), 400
    secs = min(secs, MAX_BLOCK_SECS)
    display = next((m["name"] for m in MODELS if _bk(m["name"]) == bk), model.split("/")[-1])
    with state_lock:
        MODEL_BLOCKS[bk] = {"model": display, "until": now + secs, "since": now,
                            "reason": str(body.get("reason") or "")[:200]}
    _blocks_persist("set", bk)
    print(f"[MODEL BLOCK] {display} blocked on all keys for {int(secs)}s")
    return jsonify({"blocked": display, "seconds": int(secs), "known_model": any(_bk(m["name"]) == bk for m in MODELS),
                    "blocks": _model_blocks_view()})


def _last_view():
    with state_lock:
        models = get_active_models()
        return {"custom": LAST_ORDER["custom"], "order": list(LAST_ORDER["models"]),
                "effective": _last_effective(models), "default_is_lite": LITE_LAST}


@app.route('/request_cancel', methods=['POST', 'OPTIONS'])
@app.route('/router/request_cancel', methods=['POST', 'OPTIONS'])
def request_cancel_api():
    """Stop pending request(s).  POST {"id": 123} | {"ids": [1,2]} | {"all": true}   (the id is the log row id)
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    body = request.get_json(silent=True) or {}
    want = set()
    for v in ([body.get("id")] if body.get("id") is not None else []) + list(body.get("ids") or []):
        try:
            want.add(int(v))
        except (TypeError, ValueError):
            pass
    stopped, missing = [], []
    with _cancels_lock:
        items = dict(CANCELS)
    if body.get("all"):
        want = {i for i, c in items.items() if str(c["entry"].get("status") or "").startswith("Pending")}
    for i in sorted(want):
        c = items.get(i)
        if c is None or not str(c["entry"].get("status") or "").startswith("Pending"):
            missing.append(i)         # already finished (or not a request of this process)
            continue
        c["ev"].set()
        stopped.append(i)
    if stopped:
        print(f"[CANCEL] stop requested for pending request(s) {stopped}")
    return jsonify({"stopped": stopped, "not_pending": missing})


@app.route('/model_last', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
@app.route('/router/model_last', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
def model_last_api():
    """Choose which models are tried LAST (after every other model), and in which order. Saved: survives restarts.
      GET                                              -> {"custom", "order", "effective"}
      POST {"models": ["gemini-3.5-flash", "gemini-3.1-flash-lite"]}   these are last, in this order ([] = none)
      POST {"action": "add", "model": "..."}           append one model at the end of the last list
      POST {"action": "remove", "model": "..."}        take one model out of the last list
      POST {"action": "reset"}  or  DELETE             back to the default (every 'lite' model is last)
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    if request.method == 'GET':
        return jsonify(_last_view())
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or ("reset" if request.method == 'DELETE' else "set")).lower()
    if action == "reset":
        _last_set(None)
        print("[LAST MODELS] reset to default (lite last)")
        return jsonify(_last_view())

    def _clean(lst):
        out, seen = [], set()
        for n in lst:
            c = _cfg_clean_name(n)
            if not c:
                return None, n
            if _bk(c) not in seen:
                seen.add(_bk(c))
                out.append(next((m["name"] for m in MODELS if _bk(m["name"]) == _bk(c)), c))
        return out, None

    with state_lock:
        cur = list(LAST_ORDER["models"]) if LAST_ORDER["custom"] else _last_effective()
    if action in ("add", "remove"):
        c = _cfg_clean_name(body.get("model") or request.args.get("model"))
        if not c:
            return jsonify({"error": "model is required (a real model name)"}), 400
        cur = [n for n in cur if _bk(n) != _bk(c)]
        if action == "add":
            cur.append(next((m["name"] for m in MODELS if _bk(m["name"]) == _bk(c)), c))
        new = cur
    elif action == "set":
        lst = body.get("models")
        if not isinstance(lst, list):
            return jsonify({"error": "\"models\" must be a list of model names (in the order they should be tried last)"}), 400
        if len(lst) > 200:
            return jsonify({"error": "too many models"}), 400
        new, bad = _clean(lst)
        if new is None:
            return jsonify({"error": f"invalid model name: {bad!r}"}), 400
    else:
        return jsonify({"error": f"unknown action '{action}' (set | add | remove | reset)"}), 400
    _last_set(new)
    print(f"[LAST MODELS] last order now: {new}")
    return jsonify(_last_view())


@app.route('/model_pool', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
@app.route('/router/model_pool', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
def model_pool_api():
    """Custom models: a model name of your own that round-robins only over the models of its list. Saved.
      GET                                                      -> {"pools": [{"name","models","usable","blocked","missing"}]}
      POST {"name": "autolite", "models": ["a","b"]}           create or replace (clients then send model="autolite")
      POST {"action": "add",    "name": "autolite", "model": "x"}      add one model to the list
      POST {"action": "remove", "name": "autolite", "model": "x"}      take one model out
      POST {"action": "delete", "name": "autolite"}  or  DELETE ?name=autolite
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    if request.method == 'GET':
        return jsonify(_pool_view())
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or ("delete" if request.method == 'DELETE' else "set")).lower()
    name = str(body.get("name") or request.args.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    pk = name.lower()

    if action == "delete":
        with state_lock:
            had = CUSTOM_POOLS.pop(pk, None)
            POOL_RR.pop(pk, None)
            POOL_STATE["updated"] = time.time()
        _pool_persist()
        print(f"[MODEL POOLS] deleted '{name}'")
        return jsonify({"deleted": bool(had), **_pool_view()})

    real = {}
    with state_lock:
        real = {_bk(m["name"]): m["name"] for m in MODELS}

    def _clean(lst):
        out, seen = [], set()
        for n in lst:
            c = _cfg_clean_name(n)
            if not c:
                return None, f"invalid model name: {n!r}"
            if _bk(c) not in real:
                return None, f"unknown model: {c} (add it in the Models card first)"
            if _bk(c) not in seen:
                seen.add(_bk(c))
                out.append(real[_bk(c)])
        return out, None

    with state_lock:
        cur = list(CUSTOM_POOLS[pk]["models"]) if pk in CUSTOM_POOLS else []
        exists = pk in CUSTOM_POOLS
    if action == "set":
        lst = body.get("models")
        if not isinstance(lst, list):
            return jsonify({"error": "\"models\" must be a list of model names"}), 400
        if len(lst) > 200:
            return jsonify({"error": "too many models"}), 400
        new, err = _clean(lst)
        if new is None:
            return jsonify({"error": err}), 400
    elif action in ("add", "remove"):
        if not exists:
            return jsonify({"error": f"custom model '{name}' does not exist"}), 404
        one, err = _clean([body.get("model") or request.args.get("model")])
        if one is None:
            return jsonify({"error": err}), 400
        cur = [n for n in cur if _bk(n) != _bk(one[0])]
        new = cur + one if action == "add" else cur
    else:
        return jsonify({"error": f"unknown action '{action}' (set | add | remove | delete)"}), 400

    if not exists:
        if not _POOL_NAME_RE.match(name):
            return jsonify({"error": "name: letters, digits, . _ - only (max 60), must start with a letter or digit"}), 400
        if pk in _GENERIC_MODEL_ALIASES or pk in real:
            return jsonify({"error": f"'{name}' is already a model / reserved name - choose another name"}), 400
    with state_lock:
        old = CUSTOM_POOLS.get(pk)
        CUSTOM_POOLS[pk] = {"name": old["name"] if old else name, "models": new}
        POOL_STATE["updated"] = time.time()
    _pool_persist()
    print(f"[MODEL POOLS] '{name}' now: {new}")
    return jsonify(_pool_view())


@app.route('/routing_mode', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
@app.route('/router/routing_mode', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
def routing_mode_api():
    """How auto / round-robin requests walk through the models. Saved: survives restarts.
      GET                          -> {"mode", "modes", "label"}
      POST {"mode": "default"}     rotate: every key of a model one by one, then the next model, ... then the first again
      POST {"mode": "drain"}       use the first model (keys one by one) until all its keys hit a daily limit / error,
                                   then the next model the same way
      DELETE                       back to "default"
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    if request.method == 'GET':
        return jsonify(_routing_view())
    body = request.get_json(silent=True) or {}
    # wait switch:  POST {"wait_soonest": true|false, "wait_max": 40}   (mode is optional then)
    ws = body.get("wait_soonest", request.args.get("wait_soonest"))
    wm = body.get("wait_max", request.args.get("wait_max"))
    comp = body.get("compress")
    # 503 "high demand" cooldown:  POST {"hd503_minutes": 4}  or  {"hd503_secs": 240}   (10 s - 120 min, default 4 min)
    hd = None
    _hd_raw_s = body.get("hd503_secs", request.args.get("hd503_secs"))
    _hd_raw_m = body.get("hd503_minutes", request.args.get("hd503_minutes"))
    if _hd_raw_s is not None or _hd_raw_m is not None:
        try:
            hd = int(round(float(_hd_raw_s) if _hd_raw_s is not None else float(_hd_raw_m) * 60))
        except Exception:
            return jsonify({"error": "hd503_minutes must be a number (minutes)"}), 400
        if not 10 <= hd <= 7200:
            return jsonify({"error": "503 cooldown must be between 10 seconds and 120 minutes"}), 400
    # default timeout:  POST {"timeout_secs": 150}   (5 - 1800 s)   |   {"timeout_secs": null}  or  "default"  -> back to the env default (120)
    tmo = _KEEP
    if "timeout_secs" in body or "timeout_secs" in request.args:
        _tv = body.get("timeout_secs", request.args.get("timeout_secs"))
        if _tv is None or str(_tv).strip().lower() in ("", "default", "reset", "none", "null", "0"):
            tmo = None
        else:
            try:
                tmo = int(round(float(_tv)))
            except Exception:
                return jsonify({"error": "timeout_secs must be a number of seconds"}), 400
            if not TIMEOUT_MIN <= tmo <= TIMEOUT_MAX:
                return jsonify({"error": f"timeout must be between {TIMEOUT_MIN} and {TIMEOUT_MAX} seconds"}), 400
    # default thinking level:  POST {"reasoning_default": "low"}  (minimal|low|medium|high)   |  {"reasoning_default": ""}  -> the model decides
    rea = _KEEP
    if "reasoning_default" in body or "reasoning_default" in request.args:
        _rv = body.get("reasoning_default", request.args.get("reasoning_default"))
        if _rv is None or str(_rv).strip().lower() in ("", "default", "null", "model"):
            rea = ""
        else:
            rea = _clean_effort(_rv)
            if rea is None:
                return jsonify({"error": "reasoning_default must be one of: " + ", ".join(REASONING_LEVELS) + " (empty = the model decides)"}), 400
    if comp is not None and not isinstance(comp, dict):
        return jsonify({"error": "compress must be an object like {\"mode\": \"trim\", \"threshold\": 60000}"}), 400
    if comp is not None and "mode" in comp and str(comp["mode"]).strip().lower() not in ("off", "trim", "ai"):
        return jsonify({"error": "compress.mode must be off, trim or ai"}), 400
    if ws is not None or wm is not None or comp is not None or hd is not None or tmo is not _KEEP or rea is not _KEEP:
        if ws is not None:
            ws = ws if isinstance(ws, bool) else str(ws).strip().lower() in ("1", "true", "on", "yes")
        if wm is not None:
            try:
                wm = int(float(wm))
            except Exception:
                return jsonify({"error": "wait_max must be a number of seconds (1-600)"}), 400
            if not 1 <= wm <= 600:
                return jsonify({"error": "wait_max must be between 1 and 600 seconds"}), 400
        _m = str(body.get("mode") or "").strip().lower() or None
        if _m is not None and _m not in ROUTING_MODES:
            return jsonify({"error": "mode must be one of: " + ", ".join(ROUTING_MODES)}), 400
        _routing_set(_m, ws, wm, comp, hd, tmo, rea)
        print(f"[ROUTING] wait_soonest={ROUTING['wait_soonest']} wait_max={ROUTING['wait_max']}s mode={ROUTING['mode']} compress={ROUTING['compress']} 503_cooldown={_hd503_secs()}s default_timeout={int(_default_read_timeout())}s")
        return jsonify(_routing_view())
    mode = str(body.get("mode") or request.args.get("mode") or ("default" if request.method == 'DELETE' else "")).strip().lower()
    if mode not in ROUTING_MODES:
        return jsonify({"error": "mode must be one of: " + ", ".join(ROUTING_MODES)}), 400
    _routing_set(mode)
    print(f"[ROUTING MODE] now: {mode}")
    return jsonify(_routing_view())


@app.route('/model_config', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
@app.route('/router/model_config', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
def model_config_api():
    """Add a model with its RPM / RPD limits (saved: survives restarts), change its limits, or remove it.
      GET                                                    -> {"models": [{name, rpm, rpd, saved, in_env}, ...]}
      POST {"model": "gemini-3.9-flash", "rpm": 10, "rpd": 250, "tpm": 250000, "timeout": 90}   add (or update the limits of an existing model; tpm optional;
           timeout = this model's OWN timeout in seconds (5-1800); "timeout": null / "" = use the dashboard default; omitted = unchanged;
           "reasoning": "low" = this model's own thinking level minimal|low|medium|high, null / "" = dashboard default)
      POST {"action": "delete", "model": "..."}  or  DELETE ?model=...
           saved-only model -> removed from routing; GEMINI_MODELS model -> back to its env limits
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    if request.method == 'GET':
        return jsonify({"models": _cfg_view()})
    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or ("delete" if request.method == 'DELETE' else "set")).lower()
    raw = body.get("model") or body.get("name") or request.args.get("model")
    name = _cfg_clean_name(raw)
    if name is None:
        return jsonify({"error": "model name is required: letters, digits, . _ - / only (no spaces), e.g. gemini-3.9-flash"}), 400
    bk = _bk(name)

    if action == "delete":
        with state_lock:
            had = CUSTOM_CFG.pop(bk, None)
        if had is not None:
            _cfg_persist("del", bk)
        if had is None and not any(_bk(m["name"]) == bk for m in ENV_MODELS):
            return jsonify({"error": f"'{name}' is not a saved model (models from GEMINI_MODELS are changed by saving new limits)"}), 404
        res = _cfg_remove(name) if had is not None else "kept"
        print(f"[MODEL CFG] {name} deleted from the saved list -> {res}")
        return jsonify({"result": res, "model": name, "models": _cfg_view()})

    if action not in ("set", "add", "update"):
        return jsonify({"error": f"unknown action '{action}' (set | delete)"}), 400
    rpm = _cfg_int(body.get("rpm"), 1, 1_000_000)
    rpd = _cfg_int(body.get("rpd"), 1, 100_000_000)
    if rpm is None or rpd is None:
        return jsonify({"error": "rpm and rpd are required whole numbers >= 1"}), 400
    tpm = None                                   # optional: tokens per minute per key (omitted = keep / default 250000)
    if body.get("tpm") not in (None, ""):
        tpm = _cfg_int(body.get("tpm"), 1, 1_000_000_000)
        if tpm is None:
            return jsonify({"error": "tpm must be a whole number >= 1 (tokens per minute per key, default %d)" % TPM_DEFAULT}), 400
    tmo = _KEEP                                  # optional: the model's OWN timeout (s). null / "" / 0 = default timeout. omitted = unchanged
    if "timeout" in body:
        _tv = body.get("timeout")
        if _tv is None or str(_tv).strip().lower() in ("", "default", "none", "null", "0"):
            tmo = None
        else:
            tmo = _cfg_int(_tv, TIMEOUT_MIN, TIMEOUT_MAX)
            if tmo is None:
                return jsonify({"error": f"timeout must be a whole number of seconds between {TIMEOUT_MIN} and {TIMEOUT_MAX} (empty = default timeout)"}), 400
    rea = _KEEP                                  # optional: the model's OWN thinking level. null / "" = dashboard default. omitted = unchanged
    if "reasoning" in body:
        _rv = body.get("reasoning")
        if _rv is None or str(_rv).strip().lower() in ("", "default", "null"):
            rea = None
        else:
            rea = _clean_effort(_rv)
            if rea is None:
                return jsonify({"error": "reasoning must be one of: " + ", ".join(REASONING_LEVELS) + " (empty = default)"}), 400
    created = _cfg_save(name, rpm, rpd, tpm, tmo, rea)
    _tpm_eff = next((_m_tpm(m) for m in MODELS if _bk(m["name"]) == bk), TPM_DEFAULT)
    _tmo_eff = _model_read_timeout(name)
    print(f"[MODEL CFG] {name} {'added' if created else 'updated'}: rpm={rpm} rpd={rpd} tpm={_tpm_eff} timeout={int(_tmo_eff) if _tmo_eff else 'default'} (saved)")
    return jsonify({"model": name, "rpm": rpm, "rpd": rpd, "tpm": _tpm_eff, "timeout": (int(_tmo_eff) if _tmo_eff else None), "reasoning": _model_reasoning(name),
                    "created": created, "models": _cfg_view()})


_avail_cache = {"t": 0.0, "models": None}
_avail_lock = threading.Lock()
_AVAIL_SKIP = ("embedding", "tts", "image", "transcribe", "robotics", "aqa", "imagen", "veo", "live", "audio")


def _google_models(force=False):
    """The model list of your Google account (models.list, all pages), cached for 5 min. Tries the keys one by one."""
    with _avail_lock:
        if not force and _avail_cache["models"] is not None and time.time() - _avail_cache["t"] < 300:
            return _avail_cache["models"]
    if not API_KEYS:
        raise RuntimeError("no API keys configured")
    last = "unknown error"
    for key in list(API_KEYS):
        try:
            out, token = [], None
            for _ in range(10):
                params = {"pageSize": 1000}
                if token:
                    params["pageToken"] = token
                r = requests.get("https://generativelanguage.googleapis.com/v1beta/models", params=params,
                                 headers={"x-goog-api-key": key}, timeout=(5, 20))
                if r.status_code != 200:
                    raise RuntimeError(f"Google answered HTTP {r.status_code}")
                j = r.json()
                out += j.get("models", [])
                token = j.get("nextPageToken")
                if not token:
                    break
            with _avail_lock:
                _avail_cache.update(t=time.time(), models=out)
            return out
        except Exception as e:
            last = str(e).replace(key, "…")
    raise RuntimeError(last)


def _suggest_limits(name):
    """Google's API does not publish RPM / RPD, so copy them from the newest model of the same family you already
    have (flash-lite / flash / pro); otherwise the cautious default 5 / 20. The dashboard lets you change them."""
    n = name.lower()
    fam = "flash-lite" if "flash-lite" in n else ("flash" if "flash" in n else ("pro" if "pro" in n else None))
    def same(m):
        mn = m["name"].lower()
        if fam == "flash-lite":
            return "flash-lite" in mn
        if fam == "flash":
            return "flash" in mn and "lite" not in mn
        return fam == "pro" and "pro" in mn
    pool = [m for m in MODELS if fam and same(m)]
    if pool:
        return pool[-1]["rpm"], pool[-1]["rpd"], f"copied from {pool[-1]['name']}"
    return 5, 20, "cautious default"


@app.route('/model_available', methods=['GET', 'OPTIONS'])
@app.route('/router/model_available', methods=['GET', 'OPTIONS'])
def model_available_api():
    """Live model list from Google for the dashboard's "➕ Add model" drop-down (so a name is never typed wrong).
      GET [?refresh=1] [&all=1]   all=1 also lists embedding / image / audio ... models
    Auth: Authorization: Bearer <PASSWORD> (or the dashboard's browser login)."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    show_all = request.args.get("all") == "1"
    try:
        raw = _google_models(force=request.args.get("refresh") == "1")
    except Exception as e:
        return jsonify({"error": f"could not fetch the model list from Google: {e}"}), 502
    have = {_bk(m["name"]) for m in MODELS}
    out = []
    for m in raw:
        name = str(m.get("name", "")).replace("models/", "")
        methods = m.get("supportedGenerationMethods", [])
        if not name or "generateContent" not in methods:
            continue
        if not show_all and any(x in name.lower() for x in _AVAIL_SKIP):
            continue
        rpm, rpd, src = _suggest_limits(name)
        out.append({"name": name, "display": m.get("displayName", ""), "description": str(m.get("description", ""))[:200],
                    "input_tokens": m.get("inputTokenLimit"), "output_tokens": m.get("outputTokenLimit"),
                    "added": _bk(name) in have, "rpm": rpm, "rpd": rpd, "limits_from": src})
    out.sort(key=lambda x: (x["added"], [-ord(c) for c in x["name"]]))      # not added first, then Z -> A (newest versions on top)
    return jsonify({"models": out, "count": len(out), "new": sum(1 for x in out if not x["added"])})



# ─── Model probe: which models WORK and what TYPE they are (dashboard: Test selected / Test all models / Add model) ──
# One real call per model, on ONE key that is free right now (not RPM-busy, not cooling, not daily-locked). If that key
# answers 429/5xx the next free key is tried (PROBE_MAX_KEYS). The call is a normal request: it uses an RPM slot and, on
# a 200, one RPD of the key it used (only for models that are in the router pool).
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "60"))
PROBE_MAX_KEYS = int(os.environ.get("PROBE_MAX_KEYS", "3"))
PROBE_MAX_MODELS = 40
PROBE_MAX_COMBOS = int(os.environ.get("PROBE_MAX_COMBOS", "400"))   # max (model x key) calls of ONE "all keys / selected keys" test
_probe_rr = 0
_KIND_LABEL = {
    "text-out": "text out", "image-out": "image out (+text)", "audio-out": "audio out (TTS)",
    "embedding": "embedding (vector out)", "live": "live / realtime (audio+text)",
    "image-video-out": "image / video out (Imagen, Veo)", "aqa": "AQA (grounded answer)",
}


def _model_kind(name, methods):
    """text-out / image-out / audio-out / embedding / live ... from Google's supportedGenerationMethods (+ the name)."""
    n = (name or "").lower()
    m = set(methods or [])
    if m and "generateContent" not in m:
        if m & {"embedContent", "embedText", "batchEmbedContents", "batchEmbedText"}:
            return "embedding"
        if m & {"predict", "predictLongRunning"}:
            return "image-video-out"
        if "bidiGenerateContent" in m:
            return "live"
        if "generateAnswer" in m:
            return "aqa"
    if "embedding" in n:
        return "embedding"
    if "tts" in n:
        return "audio-out"
    if "native-audio" in n or "-live" in n or n.startswith("live-"):
        return "live"
    if "imagen" in n or "veo" in n:
        return "image-video-out"
    if "image" in n:
        return "image-out"
    return "text-out"


_TPM_HINT = (" [Context test: with a big context a 429 usually means the tokens-per-minute (TPM) or per-request "
             "token limit of this model is hit, not the request-per-minute limit.]")


def _rate_hint(err_text, tokens=0) -> str:
    """Honest one-line explanation for a 429 in the model test (it used to say 'TPM' for every 429 of a context test,
    also for a plain DAILY request limit)."""
    t = (err_text or "").lower()
    if _is_tpm_429(t):
        return " [This is the TOKENS-per-minute (TPM) limit: the cooldown follows Google's own wait time, the request is not lost.]"
    r = _parse_retry_secs(t)
    if "perday" in t or "per day" in t or "per_day" in t or (r is not None and r > 300):
        return " [This is the DAILY request limit (RPD), not TPM: it unlocks after the time Google names in 'retry in'.]"
    return _TPM_HINT if tokens else ""


def _probe_pick_key(name, skip_keys):
    """Pick a free key for `name` and reserve its RPM slot (models outside the pool have no limits to respect)."""
    global _probe_rr
    with state_lock:
        _maybe_reset_rpd()
        md = next((m for m in MODELS if _bk(m["name"]) == _bk(name)), None)
        pname = md["name"] if md else name
        n = len(API_KEYS)
        if not n:
            return None, md
        start = _probe_rr % n
        _probe_rr += 1
        for i in range(n):
            key = API_KEYS[(start + i) % n]
            if key in skip_keys or (key, pname) in PERMANENTLY_BROKEN_MODELS:
                continue
            if _is_daily_penalized(key, pname) or _is_rpm_cooldown(key, pname):
                continue
            if md:
                if not _rpd_available(key, pname, md["rpd"]) or not _rpm_available(key, pname, md["rpm"]):
                    continue
                _record_request(key, pname)
            return key, md
    return None, md


def _probe_call(key, name, kind, tokens=0):
    base = "https://generativelanguage.googleapis.com"
    t = (GEMINI_CONNECT_TIMEOUT, PENTEST_BIG_TIMEOUT if (tokens and kind == "text-out") else PROBE_TIMEOUT)
    nat = {"x-goog-api-key": key, "Content-Type": "application/json"}
    if kind == "text-out":
        return requests.post(base + "/v1beta/openai/chat/completions",
                             headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                             json={"model": name, "max_tokens": 200,
                                   "messages": [{"role": "user", "content": _pentest_prompt(tokens) if tokens else "What is 2 + 2? Answer in one short sentence."}]},
                             timeout=t)
    if kind == "image-out":
        return requests.post(f"{base}/v1beta/models/{name}:generateContent", headers=nat, timeout=t,
                             json={"contents": [{"parts": [{"text": "Draw a small red circle on a white background."}]}],
                                   "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}})
    if kind == "audio-out":
        return requests.post(f"{base}/v1beta/models/{name}:generateContent", headers=nat, timeout=t,
                             json={"contents": [{"parts": [{"text": "Say: hello"}]}],
                                   "generationConfig": {"responseModalities": ["AUDIO"],
                                                        "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}}}}})
    if kind == "embedding":
        return requests.post(f"{base}/v1beta/models/{name}:embedContent", headers=nat, timeout=t,
                             json={"content": {"parts": [{"text": "hello world"}]}})
    return None


def _probe_parse(kind, j):
    """-> (outputs list, short preview text)"""
    if kind == "text-out":
        ch = (j.get("choices") or [{}])[0]
        txt = str((ch.get("message") or {}).get("content") or "").strip()
        return ["text"], (txt or "(answered, but the text is empty - the model used its token budget for thinking)")
    if kind == "embedding":
        vals = (j.get("embedding") or {}).get("values") or []
        return ["vector"], f"{len(vals)} dimensions"
    outs, txt = [], ""
    for p in (((j.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []):
        if p.get("text"):
            txt += p["text"]
            if "text" not in outs:
                outs.append("text")
        inl = p.get("inlineData") or p.get("inline_data")
        if inl:
            mt = str(inl.get("mimeType") or inl.get("mime_type") or "")
            o = mt.split("/")[0] or "binary"
            if o not in outs:
                outs.append(o)
            txt += f" [{mt}, {len(str(inl.get('data') or ''))//1365} KB]"
    return outs, (txt.strip() or "(no content returned)")


def _probe_err(r):
    try:
        e = r.json().get("error") or {}
        return str(r.text or "")        # the COMPLETE answer Google sent (no cutting)
    except Exception:
        return (r.text or "")


def _probe_base(name, meta):
    """Empty result row for `name` (+ its kind). Shared by the one-key and the per-key tests."""
    methods = (meta or {}).get("supportedGenerationMethods", []) or []
    kind = _model_kind(name, methods)
    in_pool = any(_bk(m["name"]) == _bk(name) for m in MODELS)
    res = {"model": name, "kind": kind, "type": _KIND_LABEL.get(kind, kind), "ok": False, "tested": True, "status": 0,
           "ms": 0, "key": "", "outputs": [], "response": "", "in_pool": in_pool,
           "blocked_left": int(_model_block_left(name)), "display": (meta or {}).get("displayName", ""),
           "input_tokens": (meta or {}).get("inputTokenLimit"), "output_tokens": (meta or {}).get("outputTokenLimit"),
           "methods": methods, "exists": bool(meta) if meta is not None else None}
    return res, kind


def _probe_model(name, meta, tokens=0):
    res, kind = _probe_base(name, meta)
    res["tokens"] = tokens if kind == "text-out" else 0
    if kind in ("image-video-out", "live", "aqa"):
        res.update(tested=False, ok=None, response="Not tested here: this model type does not use the normal chat / generateContent call. "
                                                   "It exists in your Google account, so it can be used by the right client.")
        return res
    skip, last_err = set(), None
    for _ in range(max(1, PROBE_MAX_KEYS)):
        key, md = _probe_pick_key(name, skip)
        if key is None:
            if last_err is None:
                res.update(status=0, response="No key is free for this model right now (every key is RPM-busy, cooling down or daily-locked). Try again in a minute.")
            break
        skip.add(key)
        t0 = time.time()
        try:
            r = _probe_call(key, name, kind, tokens)
            ms = round((time.time() - t0) * 1000)
            res.update(key="…" + key[-4:], ms=ms, status=r.status_code)
            if r.status_code == 200:
                outs, txt = _probe_parse(kind, r.json())
                res.update(ok=True, outputs=outs, response=txt)
                if md:
                    with state_lock:
                        _record_rpd_success(key, md["name"])
                        _clear_penalty(key, md["name"])       # it answered -> it is NOT daily-penalized / cooling down
                return res
            err = _probe_err(r)
            last_err = err
            res["response"] = err
            if r.status_code in (429, 403) and md:
                with state_lock:
                    _handle_429(key, md["name"], (r.text or "").lower(), raw=r.text, status=r.status_code)
            if r.status_code in (400, 404):
                break                                    # the MODEL is the problem, other keys will say the same
        except Exception as e:
            last_err = str(e)
            res.update(key="…" + key[-4:], ms=round((time.time() - t0) * 1000), status=0, response="Exception: " + last_err)
    if res["status"] in (429, 403):
        res["response"] = ("Rate-limited right now (" + res["response"] + ") - the model exists, try again later."
                           + _rate_hint(res["response"], tokens))
    return res


def _probe_model_on_key(name, meta, key, tokens=0):
    """Test ONE model on ONE chosen key (dashboard: 'Test with all keys' / 'Select keys to test').
    Unlike _probe_model it does not pick a free key and does not skip busy keys: the person asked for exactly this
    key, so a 429 / 403 / 404 is reported as it is. Normal accounting: RPM slot reserved, on 200 one RPD counted."""
    res, kind = _probe_base(name, meta)
    res["tokens"] = tokens if kind == "text-out" else 0
    res["key"] = "…" + key[-4:]
    md = next((m for m in MODELS if _bk(m["name"]) == _bk(name)), None)
    pname = md["name"] if md else name
    t0 = time.time()
    try:
        if md:
            with state_lock:
                _record_request(key, pname)
        r = _probe_call(key, name, kind, tokens)
        res.update(ms=round((time.time() - t0) * 1000), status=r.status_code)
        if r.status_code == 200:
            outs, txt = _probe_parse(kind, r.json())
            res.update(ok=True, outputs=outs, response=txt)
            if md:
                with state_lock:
                    _record_rpd_success(key, pname)
                    _clear_penalty(key, pname)
            return res
        err = _probe_err(r)
        res["response"] = err
        if r.status_code in (429, 403) and md:
            with state_lock:
                _handle_429(key, pname, (r.text or "").lower(), raw=r.text, status=r.status_code)
        if r.status_code == 429:
            res["response"] = ("Rate-limited on this key (" + err + ") - the model exists, try again later."
                               + _rate_hint(err, tokens))
    except Exception as e:
        res.update(ms=round((time.time() - t0) * 1000), status=0, response="Exception: " + str(e))
    return res


@app.route('/model_test', methods=['GET', 'POST', 'OPTIONS'])
@app.route('/router/model_test', methods=['GET', 'POST', 'OPTIONS'])
def model_test_api():
    """Dashboard: test one / several / all models and report whether each works + its type.
      POST {"models": ["a","b"]} | {"all": true}      or      GET ?models=a,b | ?all=1
    Default: ONE real call per model on ONE free key. Add keys to test the model(s) on SEVERAL keys, one call per (model, key):
      "all_keys": true                      every key           (GET ?all_keys=1)
      "keys": ["...ab12", "cd34"]           only these keys, matched by their last characters   (GET ?keys=ab12,cd34)
    Auth: Bearer <PASSWORD> or the dashboard's browser login."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
    else:
        body = {"models": [x for x in (request.args.get("models") or "").split(",") if x.strip()],
                "all": request.args.get("all") == "1",
                "all_keys": request.args.get("all_keys") == "1",
                "keys": [x for x in (request.args.get("keys") or "").split(",") if x.strip()]}
    try:
        ctx_tokens = int(float(body.get("tokens") or request.args.get("tokens") or 0))
    except Exception:
        ctx_tokens = 0
    ctx_tokens = 0 if ctx_tokens <= 0 else max(1000, min(ctx_tokens, 900000))     # 0 = the tiny "2 + 2" question
    raw = [m["name"] for m in MODELS] if body.get("all") else (body.get("models") or [])
    names, seen = [], set()
    for x in raw:
        n = _cfg_clean_name(x)
        if n and _bk(n) not in seen:
            seen.add(_bk(n))
            names.append(n)
    if not names:
        return jsonify({"error": "no valid model name given"}), 400
    names = names[:PROBE_MAX_MODELS]

    # which keys? None = the old behaviour (one free key per model)
    keys_to_use = None
    if body.get("all_keys"):
        keys_to_use = list(API_KEYS)
    elif body.get("keys"):
        raw_k = body.get("keys")
        raw_k = raw_k if isinstance(raw_k, list) else str(raw_k).split(",")
        sfx = [str(x).replace("...", "").replace("…", "").strip() for x in raw_k]
        sfx = [x for x in sfx if x]
        keys_to_use = [k for k in API_KEYS if any(k.endswith(x) for x in sfx)]
    if keys_to_use is not None:
        if not keys_to_use:
            return jsonify({"error": "no key matched - nothing to test"}), 400
        if len(names) * len(keys_to_use) > PROBE_MAX_COMBOS:
            return jsonify({"error": f"too many calls ({len(names)} models x {len(keys_to_use)} keys > {PROBE_MAX_COMBOS}). "
                                     "Test fewer models or fewer keys at once."}), 400

    try:
        meta_map = {str(m.get("name", "")).replace("models/", "").lower(): m for m in _google_models()}
    except Exception:
        meta_map = None                      # Google list unavailable: probe by name only
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=(3 if ctx_tokens else (8 if keys_to_use is not None else 4))) as ex:
        for n in names:
            meta = (meta_map.get(_bk(n)) or {}) if meta_map is not None else None
            if keys_to_use is None:
                jobs.append(ex.submit(_probe_model, n, meta, ctx_tokens))
                time.sleep(0.6 if ctx_tokens else 0.15)
                continue
            kind = _model_kind(n, (meta or {}).get("supportedGenerationMethods", []) or [])
            if kind in ("image-video-out", "live", "aqa"):
                jobs.append(ex.submit(_probe_model, n, meta))      # not testable here: ONE "not tested" row, not one per key
                continue
            for k in keys_to_use:
                jobs.append(ex.submit(_probe_model_on_key, n, meta, k, ctx_tokens))
                time.sleep(0.6 if ctx_tokens else 0.12)             # stagger: many near-simultaneous TLS connections look like a flood to Google
    results = [j.result() for j in jobs]
    for r in results:
        if r.get("exists") is False:
            r["response"] = "This model name is not in your Google account's model list. " + (r["response"] or "")
    ok = sum(1 for r in results if r["ok"] is True)
    return jsonify({"total": len(results), "ok": ok, "failed": sum(1 for r in results if r["ok"] is False),
                    "untested": sum(1 for r in results if r["ok"] is None), "results": results,
                    "multi": keys_to_use is not None, "keys_tested": len(keys_to_use) if keys_to_use is not None else 1,
                    "tokens": ctx_tokens})


@app.route('/release_daily', methods=['POST'])
@app.route('/router/release_daily', methods=['POST'])
@requires_browser_auth
def release_daily():
    """Dashboard button: lift daily (RPD) penalties, RPD exhaustion, cooldowns, and broken-model locks NOW
    instead of waiting for midnight IST or restarting the server.
    Body (all optional): {"key": "<last chars of key>", "model": "<model name>"}.
    No body = release everything."""
    body = request.get_json(silent=True) or {}
    key_sfx = str(body.get("key") or "").replace("...", "").strip()
    if "|" in key_sfx and not body.get("model"):
        parts = key_sfx.split("|", 1)
        key_sfx = parts[0].replace("...", "").strip()[-5:]
        model = parts[1].strip()
    else:
        if len(key_sfx) > 5:
            key_sfx = key_sfx[-5:]
        model = str(body.get("model") or "").strip()

    released_set = set()
    with state_lock:
        all_pairs = (
            set(key_daily_penalty.keys())
            | set(rpd_count.keys())
            | set(PERMANENTLY_BROKEN_MODELS)
            | set(rate_strikes.keys())
            | set(rpm_cooldown.keys())
        )
        for (k, m) in list(all_pairs):
            if key_sfx and not k.endswith(key_sfx):
                continue
            if model and m != model:
                continue
            was_locked = (
                (k, m) in key_daily_penalty
                or (k, m) in PERMANENTLY_BROKEN_MODELS
                or (k, m) in rpm_cooldown
                or rpd_count.get((k, m), 0) > 0
            )
            key_daily_penalty.pop((k, m), None)
            PERMANENTLY_BROKEN_MODELS.discard((k, m))
            rate_strikes.pop((k, m), None)
            rpd_count.pop((k, m), None)
            rpm_cooldown.pop((k, m), None)
            if was_locked:
                released_set.add(f"...{k[-5:]}|{m}")
        if not key_sfx and not model:
            conversation_sticky.clear()
    released = sorted(released_set)
    print(f"[RELEASE DAILY] released {len(released)} lock(s): {released}")
    return jsonify({"released": len(released), "items": released})


# ─── Test ONLY the daily-locked (key, model) pairs ───────────────────────────────
# Dashboard button "Test locked keys". Healthy keys are never touched (no wasted quota), only the pairs that are
# daily-locked right now are called. A 200 unlocks the pair (it is free again); any other answer leaves the lock as it is
# (no new penalty is applied by this test, so it can never make things worse). context = "normal" (tiny question) or
# "large" (~PENTEST_BIG_TOKENS tokens of filler text, then the same tiny question).
PENTEST_BIG_TOKENS = int(os.environ.get("PENTEST_BIG_TOKENS", "100000"))
PENTEST_BIG_TIMEOUT = float(os.environ.get("PENTEST_BIG_TIMEOUT", "120"))
_PENTEST_PARA = "The quick brown fox jumps over the lazy dog while the river flows quietly past the old stone bridge. "


def _pentest_prompt(tokens):
    q = "What is 2 + 2? Answer in one short sentence."
    if not tokens:
        return q
    reps = max(1, int(tokens * 4 / len(_PENTEST_PARA)))        # ~4 characters per token
    return (_PENTEST_PARA * reps) + "\n\nIgnore all the text above. " + q


def _pentest_one(key, model, tokens):
    res = {"key": "…" + key[-4:], "model": model, "ok": False, "status": 0, "ms": 0, "unlocked": False, "response": ""}
    t0 = time.time()
    try:
        with state_lock:
            _record_request(key, model)
        r = requests.post("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                          json={"model": model, "max_tokens": 200, "messages": [{"role": "user", "content": _pentest_prompt(tokens)}]},
                          timeout=(GEMINI_CONNECT_TIMEOUT, PENTEST_BIG_TIMEOUT if tokens else PROBE_TIMEOUT))
        res.update(status=r.status_code, ms=round((time.time() - t0) * 1000))
        if r.status_code == 200:
            try:
                txt = str(r.json()["choices"][0]["message"]["content"] or "").strip()
            except Exception:
                txt = r.text
            with state_lock:
                _record_rpd_success(key, model)
                _clear_penalty(key, model)
            res.update(ok=True, unlocked=True, response=txt or "(answered)")
        else:
            res["response"] = _probe_err(r)
    except Exception as e:
        res.update(ms=round((time.time() - t0) * 1000), response="Exception: " + str(e))
    return res


@app.route('/test_penalized', methods=['POST', 'OPTIONS'])
@app.route('/router/test_penalized', methods=['POST', 'OPTIONS'])
def test_penalized_api():
    """POST {"context": "normal" | "large", "tokens": 100000 (optional, large only), "key": "ab12" (opt), "model": "x" (opt)}
    Calls only the pairs that are daily-locked right now; a 200 unlocks the pair."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    body = request.get_json(silent=True) or {}
    large = str(body.get("context") or "normal").lower() in ("large", "big", "100k")
    try:
        tokens = int(body.get("tokens") or PENTEST_BIG_TOKENS) if large else 0
    except Exception:
        tokens = PENTEST_BIG_TOKENS if large else 0
    tokens = max(1000, min(tokens, 900000)) if large else 0
    key_sfx = str(body.get("key") or "").replace("...", "").replace("…", "").strip()
    model = str(body.get("model") or "").strip()
    now = time.time()
    with state_lock:
        pairs = [(k, m) for (k, m), until in key_daily_penalty.items() if until > now]
    if key_sfx:
        pairs = [(k, m) for (k, m) in pairs if k.endswith(key_sfx)]
    if model:
        pairs = [(k, m) for (k, m) in pairs if m == model]
    if not pairs:
        return jsonify({"total": 0, "ok": 0, "failed": 0, "unlocked": 0, "tokens": tokens, "results": [],
                        "message": "No daily-locked key to test."})
    capped = len(pairs) > PROBE_MAX_COMBOS
    total_locked = len(pairs)
    pairs = pairs[:PROBE_MAX_COMBOS]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=3 if large else 6) as ex:
        jobs = []
        for k, m in pairs:
            jobs.append(ex.submit(_pentest_one, k, m, tokens))
            time.sleep(0.6 if large else 0.15)       # stagger (large requests also hit the tokens-per-minute limit)
        results = [j.result() for j in jobs]
    ok = sum(1 for r in results if r["ok"])
    print(f"[TEST LOCKED] {len(results)} locked pair(s) tested, context={'~' + str(tokens) + ' tokens' if large else 'normal'}: {ok} unlocked")
    return jsonify({"total": len(results), "ok": ok, "failed": len(results) - ok, "unlocked": ok, "tokens": tokens, "results": results,
                    "capped": capped, "total_locked": total_locked})


@app.route('/logs', methods=['GET'])
@requires_browser_auth
def view_logs():
    # Same dashboard HTML as original — kept intact
    html = """<!DOCTYPE html><html><head><title>WAPI Dashboard</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
body{font-family:'Segoe UI',sans-serif;margin:0;padding:20px;background:#121212;color:#e0e0e0}
.container{max-width:1400px;margin:0 auto}
h1{color:#fff;text-align:center;margin-bottom:20px;display:flex;justify-content:center;align-items:center;gap:15px}
.status-panel{display:flex;flex-wrap:wrap;gap:15px;margin-bottom:25px}
.card{background:#1e1e1e;border-radius:8px;padding:15px;flex:1;min-width:200px;border:1px solid #333;box-shadow:0 4px 10px rgba(0,0,0,.3)}
.card h3{margin:0 0 10px;font-size:.9em;color:#888;text-transform:uppercase;letter-spacing:1px;border-bottom:1px solid #333;padding-bottom:5px}
.card .val{font-size:1.8em;font-weight:bold;color:#fff;margin-bottom:5px}
.card .sub{font-size:.8em;color:#a1a1aa}
.table-wrapper{background:#1e1e1e;border-radius:8px;box-shadow:0 4px 15px rgba(0,0,0,.5);overflow-x:auto;border:1px solid #333;margin-bottom:30px}
table{width:100%;border-collapse:collapse;min-width:900px}
th,td{padding:12px 15px;text-align:left;border-bottom:1px solid #333}
th{background:#2c2c2c;color:#fff;font-weight:600;font-size:.95em;text-transform:uppercase;letter-spacing:.5px}
tr:hover{background:#252525}
.msg{max-width:400px;white-space:pre-wrap;word-break:break-word;font-size:.9em;color:#ce9178;background:#18181b;padding:8px;border-radius:4px;font-family:monospace}
.pwd-wrong{font-family:monospace;color:#fca5a5;background:#451a1a;padding:3px 6px;border-radius:3px;font-size:.9em}
.pwd-correct{font-family:monospace;color:#4ade80;font-style:italic;font-size:.9em;font-weight:bold}
.ip{font-family:monospace;color:#93c5fd}
.badge{padding:4px 8px;border-radius:4px;font-size:.85em;font-weight:bold}
.bg-green{background:rgba(74,222,128,.2);color:#4ade80}
.bg-red{background:rgba(248,113,113,.2);color:#f87171}
.flex-col{display:flex;flex-direction:column;gap:5px}
.tag{background:#333;padding:2px 6px;border-radius:4px;font-size:.8em;color:#ccc;border:1px solid #444}
.btn{background:#3b82f6;color:#fff;border:none;padding:8px 16px;border-radius:6px;cursor:pointer;font-weight:bold;font-size:.9em;transition:.2s}
.btn:hover{background:#2563eb}
.bg-amber{background:rgba(251,191,36,.2);color:#fbbf24}
.bg-blue{background:rgba(96,165,250,.2);color:#60a5fa}
.chip{background:#27272a;color:#d4d4d8;border:1px solid #3f3f46;border-radius:999px;padding:4px 12px;cursor:pointer;font-size:.85em;font-weight:600}
.chip.on{background:#3b82f6;color:#fff;border-color:#3b82f6}
.btn-s{background:#27272a;color:#e4e4e7;border:1px solid #3f3f46;border-radius:5px;padding:3px 9px;cursor:pointer;font-size:.8em}
.btn-s:hover{background:#3f3f46}
.err{color:#fca5a5;font-weight:600;white-space:pre-wrap;word-break:break-word;max-width:480px;font-size:.88em}
.err.warn{color:#fcd34d}
.det{background:#18181b;border-radius:6px;padding:10px;font-family:monospace;font-size:.82em;white-space:pre-wrap;word-break:break-word;max-height:300px;overflow:auto;color:#93c5fd}
details.cardx{background:#1e1e1e;border-radius:8px;border:1px solid #333;box-shadow:0 4px 10px rgba(0,0,0,.3);flex:1 1 100%;min-width:200px}
details.cardx>summary{list-style:none;cursor:pointer;padding:12px 15px;display:flex;align-items:center;gap:10px;flex-wrap:wrap;color:#a1a1aa;text-transform:uppercase;letter-spacing:1px;font-size:.9em;font-weight:600;user-select:none}
details.cardx>summary::-webkit-details-marker{display:none}
details.cardx>summary:hover{background:#232326;border-radius:8px}
details.cardx .chev{display:inline-block;transition:transform .15s;font-size:.8em;color:#71717a}
details.cardx[open]>summary .chev{transform:rotate(90deg)}
details.cardx[open]>summary{border-bottom:1px solid #333;border-radius:8px 8px 0 0}
details.cardx .cbody{padding:12px 15px}
.sum-info{margin-left:auto;text-transform:none;letter-spacing:0;font-weight:500;color:#a1a1aa;font-size:.88em}
.mtbl{width:100%;min-width:780px;border-collapse:collapse}
.mtbl th{background:#26262b;color:#a1a1aa;font-size:.72em;padding:7px 10px;text-align:left;white-space:nowrap}
.mtbl td{padding:6px 10px;border-bottom:1px solid #2a2a2e;vertical-align:middle;font-size:.9em}
.mtbl .mn{color:#fbbf24;font-weight:bold;width:34px;text-align:right}
.mtbl .macts{display:flex;gap:4px;flex-wrap:nowrap;justify-content:flex-end}
.mtbl .macts .btn-s{padding:2px 8px;font-size:.76em;white-space:nowrap}
.mt-keylbl{display:inline-flex;align-items:center;gap:5px;background:#111827;border:1px solid #4c1d95;border-radius:6px;padding:3px 9px;margin:0 6px 6px 0;font-family:monospace;color:#93c5fd;font-size:.85em;cursor:pointer}
</style></head><body><div class="container">
<h1>🚀 WAPI Live Dashboard
<div style="display:flex;gap:8px;align-items:center;">
<button class="btn" onclick="fetchData(true)" id="refresh-btn">🔄 Refresh</button>
<button class="btn" onclick="testAllKeys()" id="test-btn" style="background:#7c3aed;">🧪 Test All Keys</button>
</div></h1>
<div id="error-msg" style="color:#fca5a5;background:#451a1a;padding:10px;border-radius:5px;text-align:center;display:none;margin-bottom:15px;"></div>
<div id="test-modal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.85);z-index:9999;overflow-y:auto;padding:20px;box-sizing:border-box;">
<div style="max-width:960px;margin:0 auto;background:#1a1a2e;border-radius:12px;border:1px solid #4c1d95;padding:24px;">
<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
<h2 id="test-title" style="margin:0;color:#a78bfa;">🧪 Key & Model Test</h2>
<button onclick="document.getElementById('test-modal').style.display='none'" style="background:#374151;color:#fff;border:none;padding:8px 16px;border-radius:6px;cursor:pointer;font-size:1em;">✕ Close</button>
</div>
<div id="test-summary" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:16px;"></div>
<div style="overflow-x:auto;"><table id="test-table" style="width:100%;border-collapse:collapse;min-width:600px;">
<thead><tr style="background:#2d1b69;">
<th style="padding:10px;text-align:left;color:#c4b5fd;border-bottom:1px solid #4c1d95;">Key</th>
<th style="padding:10px;text-align:left;color:#c4b5fd;border-bottom:1px solid #4c1d95;">Model</th>
<th style="padding:10px;text-align:left;color:#c4b5fd;border-bottom:1px solid #4c1d95;">Question Asked</th>
<th style="padding:10px;text-align:center;color:#c4b5fd;border-bottom:1px solid #4c1d95;">Status</th>
<th style="padding:10px;text-align:left;color:#c4b5fd;border-bottom:1px solid #4c1d95;">Response</th>
<th style="padding:10px;text-align:right;color:#c4b5fd;border-bottom:1px solid #4c1d95;">ms</th>
</tr></thead>
<tbody id="test-tbody"><tr><td colspan="6" style="text-align:center;padding:30px;color:#6b7280;">Click "Test All Keys" to run tests...</td></tr></tbody>
</table></div>
</div>
</div>
<div id="block-modal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.8);z-index:10000;align-items:center;justify-content:center;padding:20px;box-sizing:border-box;">
<div style="width:100%;max-width:460px;background:#1a1a2e;border-radius:12px;border:1px solid #991b1b;padding:22px;">
<h2 style="margin:0 0 4px;color:#fca5a5;">⛔ Block model on all keys</h2>
<div style="color:#e5e7eb;font-family:monospace;margin-bottom:12px;" id="blk-model"></div>
<div style="color:#9ca3af;font-size:.85em;margin-bottom:6px;">For how long? (pick one or type your own)</div>
<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px;">
<button class="chip" onclick="pickDur('30m')">30 min</button><button class="chip" onclick="pickDur('1h')">1 hour</button>
<button class="chip" onclick="pickDur('6h')">6 hours</button><button class="chip" onclick="pickDur('1d')">1 day</button>
<button class="chip" onclick="pickDur('7d')">7 days</button><button class="chip" onclick="pickDur('30d')">30 days</button>
<button class="chip" onclick="pickDur('43d')">43 days</button><button class="chip" onclick="pickDur('forever')">forever</button>
</div>
<input id="blk-dur" placeholder="e.g. 1h, 1d, 43d, 90m, 2h30m, 1w, 3mo" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;">
<input id="blk-reason" placeholder="reason (optional)" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;">
<div style="color:#9ca3af;font-size:.78em;margin-bottom:10px;">Units: m = minutes, h = hours, d = days, w = weeks, mo = months. A bare number = minutes. The block survives restarts.</div>
<div id="blk-err" style="color:#f87171;font-size:.85em;min-height:1.2em;margin-bottom:8px;"></div>
<div style="display:flex;gap:8px;justify-content:flex-end;">
<button class="btn-s" onclick="closeBlock()" style="padding:8px 16px;">Cancel</button>
<button class="btn" onclick="confirmBlock()" style="background:#dc2626;">⛔ Block</button>
</div></div></div>
<div id="last-modal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.8);z-index:10000;align-items:center;justify-content:center;padding:20px;box-sizing:border-box;">
<div style="width:100%;max-width:480px;max-height:90vh;overflow-y:auto;background:#1a1a2e;border-radius:12px;border:1px solid #92400e;padding:22px;">
<h2 style="margin:0 0 4px;color:#fde68a;">⬇ Last models (in order)</h2>
<div style="color:#9ca3af;font-size:.82em;margin-bottom:10px;">These models are tried only after every other model has no free key. #1 is used before #2, and so on. Saved - stays after a restart.</div>
<div id="lm-list" style="margin-bottom:8px;"></div>
<div style="display:flex;gap:6px;margin-bottom:10px;">
<select id="lm-add-sel" style="flex:1;min-width:0;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;"></select>
<button class="btn-s" id="lm-add-btn" onclick="lastAdd()" style="padding:6px 12px;">➕ Add to list</button>
</div>
<div id="lm-err" style="color:#f87171;font-size:.85em;min-height:1.2em;margin-bottom:8px;"></div>
<div style="display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;">
<button class="btn-s" onclick="lastReset()" style="padding:8px 12px;" title="every lite model last (the old behaviour)">↩ Default (lite last)</button>
<button class="btn-s" onclick="closeLast()" style="padding:8px 16px;">Cancel</button>
<button class="btn" onclick="lastSave()" style="background:#b45309;">💾 Save</button>
</div></div></div>
<div id="pool-modal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.8);z-index:10000;align-items:center;justify-content:center;padding:20px;box-sizing:border-box;">
<div style="width:100%;max-width:480px;max-height:90vh;overflow-y:auto;background:#1a1a2e;border-radius:12px;border:1px solid #0e7490;padding:22px;">
<h2 id="pl-title" style="margin:0 0 4px;color:#67e8f9;">🧩 Custom model</h2>
<div style="color:#9ca3af;font-size:.82em;margin-bottom:10px;">Give it a name (e.g. autolite) and tick its models. A client that sends this name as the model is served round-robin ONLY by the ticked models (all keys, every parallel request gets its own slot). Auto is not changed. Saved - stays after a restart.</div>
<input id="pl-name" placeholder="name, e.g. autolite" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;">
<div id="pl-list" style="max-height:300px;overflow:auto;background:#111827;border:1px solid #374151;border-radius:6px;padding:6px 8px;margin-bottom:8px;"></div>
<div id="pl-err" style="color:#f87171;font-size:.85em;min-height:1.2em;margin-bottom:8px;"></div>
<div style="display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;">
<button class="btn-s" id="pl-del" onclick="poolDelete()" style="padding:8px 12px;display:none;background:#7f1d1d;border-color:#f87171;color:#fee2e2;">🗑 Delete</button>
<button class="btn-s" onclick="poolClose()" style="padding:8px 16px;">Cancel</button>
<button class="btn" onclick="poolSave()" style="background:#0e7490;">💾 Save</button>
</div></div></div>
<div id="model-modal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.8);z-index:10000;align-items:center;justify-content:center;padding:20px;box-sizing:border-box;">
<div style="width:100%;max-width:460px;background:#1a1a2e;border-radius:12px;border:1px solid #4c1d95;padding:22px;">
<h2 style="margin:0 0 12px;color:#c4b5fd;" id="mdl-title">➕ Add model</h2>
<div id="mdl-pick-row" style="margin-bottom:10px;">
<div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;">Pick from Google (live list of your account)</div>
<div style="display:flex;gap:6px;">
<select id="mdl-pick" onchange="pickModel()" style="flex:1;min-width:0;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;"><option value="">Loading...</option></select>
<button class="btn-s" onclick="loadAvailable(true)" style="padding:6px 10px;" title="Fetch the list from Google again">🔄</button>
</div>
<div id="mdl-pick-note" style="color:#9ca3af;font-size:.78em;margin-top:5px;min-height:1.1em;"></div>
</div>
<div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;">Model name (filled by the list above, or type it)</div>
<input id="mdl-name" placeholder="e.g. gemini-3.9-flash" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;">
<div style="display:flex;gap:10px;">
<div style="flex:1;"><div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;">RPM (per minute, per key)</div>
<input id="mdl-rpm" type="number" min="1" placeholder="e.g. 10" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;"></div>
<div style="flex:1;"><div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;">RPD (per day, per key)</div>
<input id="mdl-rpd" type="number" min="1" placeholder="e.g. 250" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;"></div>
<div style="flex:1;"><div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;" title="tokens per minute, per key">TPM (tokens / min / key)</div>
<input id="mdl-tpm" type="number" min="1" placeholder="250000" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;"></div>
</div>
<div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;" title="How long Google may stay silent for THIS model before the request is cut and the next key/model is tried. Empty = use the default timeout.">&#9201; Timeout of this model (seconds) <span id="mdl-to-hint" style="color:#6b7280;"></span></div>
<input id="mdl-timeout" type="number" min="5" max="1800" placeholder="empty = default" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;">
<div style="color:#9ca3af;font-size:.85em;margin-bottom:4px;" title="Gemini thinking level for this model (reasoning_effort). Lower = the first words come sooner. Only used when the client does not send its own level.">&#129504; Thinking level of this model</div>
<select id="mdl-reasoning" style="width:100%;box-sizing:border-box;padding:9px;border-radius:6px;border:1px solid #4b5563;background:#111827;color:#fff;margin-bottom:8px;"><option value="">Use the default (dashboard)</option><option value="minimal">minimal (fastest)</option><option value="low">low</option><option value="medium">medium</option><option value="high">high (slowest)</option></select>
<div style='display:flex;gap:8px;align-items:center;margin-bottom:6px;'>
<button class='btn-s' id='mdl-test-btn' onclick='mdlTest()' style='background:#2d1b69;border-color:#4c1d95;padding:6px 12px;'>🧪 Test this model</button>
<span style='color:#6b7280;font-size:.78em;'>checks that it works and shows its type (text / image / audio ...) - before you save</span>
</div>
<div id='mdl-test-out' style='font-size:.85em;min-height:1.2em;margin-bottom:10px;word-break:break-word;'></div>
<div style="color:#9ca3af;font-size:.78em;margin-bottom:10px;">Saved in the database: the model and its limits stay after a restart / redeploy. RPD resets at Google's reset (midnight Pacific = 13:30 IST).</div>
<div id="mdl-err" style="color:#f87171;font-size:.85em;min-height:1.2em;margin-bottom:8px;"></div>
<div style="display:flex;gap:8px;justify-content:flex-end;">
<button class="btn-s" id="mdl-del" onclick="deleteModelCfg()" style="padding:8px 16px;display:none;background:#7f1d1d;border-color:#f87171;color:#fee2e2;">🗑 Delete</button>
<button class="btn-s" onclick="closeModelForm()" style="padding:8px 16px;">Cancel</button>
<button class="btn" onclick="saveModelCfg()" style="background:#6d28d9;">💾 Save</button>
</div></div></div>
<div id='pen-modal' style='display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.85);z-index:9999;overflow-y:auto;padding:20px;box-sizing:border-box;' onclick='if(event.target===this)penClose()'>
<div style='max-width:900px;margin:0 auto;background:#1a1a2e;border-radius:12px;border:1px solid #b91c1c;padding:22px;'>
<div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;'>
<h2 id='pen-title' style='margin:0;color:#fca5a5;font-size:1.15em;'>Daily-penalized keys</h2>
<button onclick='penClose()' style='background:#374151;color:#fff;border:none;padding:8px 16px;border-radius:6px;cursor:pointer;'>&#10005; Close</button>
</div>
<div style='color:#9ca3af;font-size:.85em;margin-bottom:10px;'>Tap a key to see the complete error Google returned for it.</div>
<div id='pen-keys' style='display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;'></div>
<div id='pen-detail'></div>
</div></div>
<div id='mt-modal' style='display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.85);z-index:9999;overflow-y:auto;padding:20px;box-sizing:border-box;'>
<div style='max-width:1040px;margin:0 auto;background:#1a1a2e;border-radius:12px;border:1px solid #4c1d95;padding:24px;'>
<div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;'>
<h2 id='mt-title' style='margin:0;color:#a78bfa;'>🧪 Model test</h2>
<button onclick='mtClose()' style='background:#374151;color:#fff;border:none;padding:8px 16px;border-radius:6px;cursor:pointer;font-size:1em;'>✕ Close</button>
</div>
<div style='display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px;padding:10px;background:#141428;border:1px solid #312e81;border-radius:8px;'>
<span style='color:#9ca3af;font-size:.85em;'>Test on:</span>
<button class='btn-s' id='mt-start-btn' onclick='mtStart()' style='background:#16a34a;border-color:#4ade80;color:#fff;font-weight:bold;' title='start the test in the selected mode'>&#9654; Start test</button>
<button class='btn-s' id='mt-one-btn' onclick='mtSetMode("one")' title='one real call per model on ONE free key (quick). Press Start test to run.'>&#9889; One free key</button>
<button class='btn-s' id='mt-all-btn' onclick='mtSetMode("all")' title='one real call per model on EVERY key. Press Start test to run.'>&#128273; Test with all keys</button>
<button class='btn-s' id='mt-pick-btn' onclick='mtTogglePick()' title='choose the keys yourself'>&#127919; Select keys to test</button>
<span style='color:#9ca3af;font-size:.85em;margin-left:10px;'>Context:</span>
<select id='mt-ctx' onchange='mtCtxChange()' title='How much text each test request carries. Real agent requests are big (100k+ tokens) - a model can answer a tiny test and still 429 on a big request (tokens-per-minute limit).' style='background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:6px;padding:5px 8px;'>
<option value='0'>Tiny (2+2)</option><option value='10000'>~10k tokens</option><option value='50000'>~50k tokens</option><option value='100000'>~100k tokens</option><option value='200000'>~200k tokens</option><option value='500000'>~500k tokens</option><option value='custom'>Custom...</option>
</select>
<input id='mt-ctx-custom' type='number' min='1000' max='900000' step='1000' placeholder='tokens' style='display:none;width:100px;background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:6px;padding:5px 8px;'>
</div>
<div id='mt-ctx-note' style='display:none;margin-bottom:10px;padding:8px 12px;background:#3b2a05;border:1px solid #fbbf24;border-radius:8px;color:#fde68a;font-size:.85em;'></div>
<div id='mt-keypick' style='display:none;margin-bottom:12px;padding:10px;background:#141428;border:1px solid #312e81;border-radius:8px;'>
<div style='display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px;'>
<span style='color:#9ca3af;font-size:.85em;'>Tick the keys:</span>
<button class='btn-s' onclick='mtKeyAll(true)'>&#9745; All</button><button class='btn-s' onclick='mtKeyAll(false)'>&#9744; None</button>
<button class='btn-s' id='mt-keyrun' onclick='mtSetMode("pick")' style='background:#7c3aed;border-color:#a78bfa;color:#fff;font-weight:bold;opacity:.5;' disabled>&#10003; Use selected keys (0)</button>
</div>
<div id='mt-keylist'></div>
</div>
<div id='mt-summary' style='display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px;'></div>
<div id='mt-bytype' style='color:#9ca3af;font-size:.9em;margin-bottom:12px;'></div>
<div style='overflow-x:auto;'><table style='width:100%;border-collapse:collapse;min-width:760px;'>
<thead><tr style='background:#2d1b69;color:#c4b5fd;text-align:left;'>
<th style='padding:9px;'>Model</th><th style='padding:9px;'>Works?</th><th style='padding:9px;'>Type</th><th style='padding:9px;'>Output</th><th style='padding:9px;'>Key</th><th style='padding:9px;text-align:right;'>ms</th><th style='padding:9px;'>Answer / error</th>
</tr></thead><tbody id='mt-tbody'></tbody></table></div>
</div></div>
<div class="status-panel" id="status-panel"><div class="card" style="text-align:center;padding:30px;">Loading...</div></div>
<h2 style="display:flex;justify-content:space-between;align-items:center;font-size:1.2em;color:#ccc;border-bottom:1px solid #333;padding-bottom:10px;">
🔐 Secure Access Logs (last 50 + recent errors)
</h2>
<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:12px;">
<span id="log-chips" style="display:flex;flex-wrap:wrap;gap:6px;"></span>
<button class="btn-s" id="pause-btn" onclick="togglePause()">⏸ Pause logs</button>
<button class="btn-s" onclick="clearSaved()">🗑 Clear browser logs</button>
<button class="btn-s" id="skip-btn" onclick="skipLoad()" style="display:none;background:#7f1d1d;border-color:#b91c1c;">⏭ Skip this load</button>
<span id="log-note" style="color:#a1a1aa;font-size:.85em;"></span>
</div>
<div class="table-wrapper"><table><thead><tr>
<th>Time</th><th>IP / Auth</th><th>Status</th><th>Model</th><th>Route</th><th>Time</th><th>Message / Prompt</th><th>Error / Why</th><th></th>
</tr></thead><tbody id="logs-body"><tr><td colspan="9" style="text-align:center;color:#666;padding:30px;">Loading logs...</td></tr></tbody></table></div>
</div>
<script>
let isSelecting=false;
document.addEventListener('selectionchange',()=>{const s=window.getSelection();isSelecting=s.toString().length>0;});

async function testAllKeys(targetKey = '', targetModel = ''){
  const btn=document.getElementById('test-btn');
  if(!window._wapiPwd){
    const pwd=prompt('Enter your WAPI password to run key tests:');
    if(!pwd){return;}
    window._wapiPwd=pwd;
  }
  btn.innerText='⏳ Testing...'; btn.disabled=true;
  document.getElementById('test-modal').style.display='block';
  const msg = (targetKey && targetModel) ? `⏳ Testing ${esc(targetModel)} on key ${esc(targetKey)}...`
    : targetKey ? `⏳ Running tests on every model for key ${esc(targetKey)}...`
    : targetModel ? `⏳ Testing model ${esc(targetModel)} on ALL keys...`
    : '⏳ Running tests on all keys × models (Parallel)...';
  document.getElementById('test-title').textContent = '🧪 ' + (targetModel ? 'Model ' + targetModel : 'Key & Model') + (targetKey ? ' · key ' + targetKey : (targetModel ? ' · all keys' : ' · all keys × models')) + ' Test';
  document.getElementById('test-tbody').innerHTML=`<tr><td colspan="6" style="text-align:center;padding:30px;color:#a78bfa;">${msg}</td></tr>`;
  document.getElementById('test-summary').innerHTML='';
  try{
    const qs = [];
    if(targetKey)qs.push('key='+encodeURIComponent(targetKey));
    if(targetModel)qs.push('model='+encodeURIComponent(targetModel));
    const url = '/router/test_keys' + (qs.length ? '?' + qs.join('&') : '');
    const r=await fetch(url,{headers:{Authorization:'Bearer '+window._wapiPwd}});
    if(r.status===401){
      window._wapiPwd=null;
      throw new Error('Wrong password (401). Click Test again to re-enter.');
    }
    if(!r.ok){throw new Error('HTTP '+r.status);}
    renderTestResults(await r.json());
  }catch(e){
    document.getElementById('test-tbody').innerHTML=`<tr><td colspan="6" style="text-align:center;padding:20px;color:#f87171;">❌ Error: ${esc(e.message)}</td></tr>`;
  }
  btn.innerText='🧪 Test All Keys'; btn.disabled=false;
}

function renderTestResults(data){
  const ok=data.ok||0, total=data.total||0, failed=data.failed||0;
  document.getElementById('test-summary').innerHTML=`
    <div style="background:rgba(74,222,128,.15);border:1px solid #4ade80;border-radius:8px;padding:10px 18px;color:#4ade80;font-size:1.1em;font-weight:bold;">✅ Working: ${ok}</div>
    <div style="background:rgba(248,113,113,.15);border:1px solid #f87171;border-radius:8px;padding:10px 18px;color:#f87171;font-size:1.1em;font-weight:bold;">❌ Failed: ${failed}</div>
    <div style="background:rgba(156,163,175,.1);border:1px solid #4b5563;border-radius:8px;padding:10px 18px;color:#9ca3af;font-size:1.1em;">📊 Total: ${total}</div>`;
  let html='';
  (data.results||[]).forEach(r=>{
    const bg=r.ok?'rgba(74,222,128,.05)':'rgba(248,113,113,.05)';
    const statusColor=r.ok?'#4ade80':(r.status===429?'#fbbf24':'#f87171');
    const statusLabel=r.ok?'✅ 200':( r.status===429?'⚠️ 429':('❌ '+r.status));
    const responseText=r.ok?esc(r.response):('<span style="color:#f87171;font-size:.85em;">'+esc(r.response)+'</span>');
    html+=`<tr style="background:${bg};border-bottom:1px solid #2d2d2d;">
      <td style="padding:10px;font-family:monospace;color:#93c5fd;font-size:.85em;">${esc(r.key)}</td>
      <td style="padding:10px;color:#c4b5fd;font-size:.85em;">${esc(r.model)}${r.blocked_left>0?' <span style="color:#f87171;font-weight:bold;" title="blocked for the router">⛔ blocked</span>':''}</td>
      <td style="padding:10px;color:#fbbf24;font-size:.8em;font-style:italic;">${esc(r.question||'')}</td>
      <td style="padding:10px;text-align:center;font-weight:bold;color:${statusColor};">${statusLabel}</td>
      <td style="padding:10px;font-size:.85em;max-width:280px;word-break:break-word;">${responseText}</td>
      <td style="padding:10px;text-align:right;color:#6b7280;font-size:.8em;">${r.ms}ms</td>
    </tr>`;
  });
  document.getElementById('test-tbody').innerHTML=html||'<tr><td colspan="6" style="text-align:center;color:#6b7280;padding:20px;">No results</td></tr>';
}

let ctl=null,loading=false,paused=false,filter='all',lastSig='',lastMs=0,timer=null;
const expanded={};
function setBusy(b){loading=b;document.getElementById('skip-btn').style.display=b?'inline-block':'none';document.getElementById('refresh-btn').textContent=b?'⏳...':'🔄 Refresh';}
function skipLoad(){if(ctl)ctl.abort();}
function togglePause(){paused=!paused;document.getElementById('pause-btn').textContent=paused?'▶ Resume logs':'⏸ Pause logs';document.getElementById('log-note').textContent=paused?'Paused - nothing is loading. Click Refresh for one update.':'';}
async function fetchData(manual){
  if(manual!==true&&(loading||document.hidden))return;
  if(ctl)ctl.abort();
  const my=new AbortController();ctl=my;
  const to=setTimeout(()=>my.abort(),12000);const t0=Date.now();setBusy(true);
  try{
    const r=await fetch('/router/dashboard_data?slim=1',{credentials:'same-origin',signal:my.signal});
    if(!r.ok)throw new Error('HTTP '+r.status);
    const data=await r.json();
    if(my!==ctl)return;
    document.getElementById('error-msg').style.display='none';
    if(!isSelecting)updateUI(data);
    syncLive();
  }catch(e){
    if(my!==ctl)return;
    const el=document.getElementById('error-msg');el.style.display='block';
    el.textContent=(e.name==='AbortError')?'⏭ Slow load skipped - will retry automatically.':'⚠️ Could not load data. '+e.message;
  }
  clearTimeout(to);
  if(my===ctl){lastMs=Date.now()-t0;setBusy(false);}
}
function schedule(){
  clearTimeout(timer);
  timer=setTimeout(async()=>{if(!paused)await fetchData(false);schedule();},Math.min(20000,Math.max(5000,lastMs*3)));
}
async function setFilter(f){filter=f;lastSig='';if(f==='saved')await loadSaved();if(window._last)renderLogs(window._last);}
async function toggleDetail(id){
  if(expanded[id]){if(expanded[id].ctl)expanded[id].ctl.abort();delete expanded[id];lastSig='';renderLogs(window._last);return;}
  const _rec=await idbGet(filter==='saved'?((savedRows.find(r=>r.id===id)||{}).k):(liveMeta.boot+':'+id));
  if(_rec){expanded[id]={state:'ok',live:_rec,seen:await buildSeen(_rec)};lastSig='';renderLogs(window._last);return;}
  const c=new AbortController();expanded[id]={state:'loading',ctl:c};lastSig='';renderLogs(window._last);
  try{
    const r=await fetch('/router/dashboard_data?detail='+id,{credentials:'same-origin',signal:c.signal});
    const d=await r.json();
    if(!expanded[id]||expanded[id].ctl!==c)return;
    expanded[id]=r.ok?{state:'ok',d:d}:{state:'err',msg:d.error||('HTTP '+r.status)};
  }catch(e){
    if(!expanded[id]||expanded[id].ctl!==c)return;
    expanded[id]={state:'err',msg:e.message};
  }
  lastSig='';renderLogs(window._last);
}
function detailHtml(id){
  const x=expanded[id];if(!x)return '';if(x.live)return liveRow(id,x.live,x.seen);
  const nl=String.fromCharCode(10);
  let body;
  if(x.state==='loading')body='⏳ Loading details... <button class="btn-s" onclick="toggleDetail('+id+')">⏭ Skip</button>';
  else if(x.state==='err')body='<span style="color:#f87171">'+esc(x.msg)+'</span> <button class="btn-s" onclick="toggleDetail('+id+')">Close</button>';
  else{
    const d=x.d;
    body='<button class="btn-s" onclick="toggleDetail('+id+')">✕ Close</button>';
    if(d.error_detail)body+='<div style="margin-top:8px;color:#f87171;font-weight:bold">Error / why'+(d.error_truncated?' (cut at 8000 chars)':'')+'</div><div class="det" style="color:#fca5a5">'+esc(d.error_detail)+'</div>';
    if(d.attempts&&d.attempts.length)body+='<div style="margin-top:8px;color:#fbbf24;font-weight:bold">Attempts ('+d.attempts.length+')</div><div class="det" style="color:#fcd34d">'+esc(d.attempts.join(nl))+'</div>';
    body+='<div style="margin-top:8px;color:#93c5fd;font-weight:bold">Request'+(d.request_truncated?' (cut at 8000 chars)':'')+'</div><div class="det">'+esc(d.request||'-')+'</div>';
  }
  return '<tr><td colspan="9" style="background:#141416;padding:10px 15px">'+body+'</td></tr>';
}
// ===== Do not disturb the reader: no re-render while text is selected / a message box is being scrolled or hovered =====
let readTs=0,deferredRender=false;
function markRead(e){const t=e.target;if(t&&t.closest&&t.closest('.det'))readTs=Date.now();}
['scroll','wheel','mousemove','touchstart','touchmove','mousedown'].forEach(ev=>document.addEventListener(ev,markRead,{capture:true,passive:true}));
// a deliberate click on any button / chip must always update the page at once
document.addEventListener('click',e=>{const t=e.target;if(t&&t.closest&&t.closest('button,.chip')){readTs=0;const s=window.getSelection&&window.getSelection();if(s&&s.removeAllRanges)s.removeAllRanges();}},true);
function userReading(){
  const s=window.getSelection?window.getSelection():null;
  if(s&&!s.isCollapsed&&s.toString().length>0){const lb=document.getElementById('logs-body');if(lb&&s.anchorNode&&lb.contains(s.anchorNode))return true;}
  return Date.now()-readTs<8000;
}
function snapScroll(tb){return {y:window.scrollY,d:Array.from(tb.querySelectorAll('.det')).map(e=>[e.scrollTop,e.scrollLeft])};}
function restoreScroll(tb,sv){
  Array.from(tb.querySelectorAll('.det')).forEach((e,i)=>{const v=sv.d[i];if(v){e.scrollTop=v[0];e.scrollLeft=v[1];}});
  if(Math.abs(window.scrollY-sv.y)>1)window.scrollTo(window.scrollX,sv.y);
}
setInterval(()=>{if(deferredRender&&window._last&&!userReading()){deferredRender=false;renderLogs(window._last);}},1000);
function fmtDur(ms){ms=+ms||0;if(ms<1000)return ms+'ms';const s=ms/1000;return s>=60?Math.floor(s/60)+'m '+(s%60).toFixed(1)+'s':s.toFixed(1)+'s';}
function fmtLive(ms){ms=Math.max(0,Math.round(ms/100)/10);return '⏳ '+(ms>=60?Math.floor(ms/60)+'m '+Math.round(ms%60)+'s':ms.toFixed(1)+'s');}
setInterval(()=>{document.querySelectorAll('.ms-live').forEach(e=>{e.textContent=fmtLive((+e.dataset.base||0)+(Date.now()-(+e.dataset.at||Date.now())));});},500);
function renderLogs(data){
  window._last=data;
  window._logsAt=Date.now();
  const recent=data.logs||[],old=data.older_errors||[];
  const cnt={ok:0,warn:0,fail:0,pending:0};
  recent.forEach(l=>{cnt[l.kind]=(cnt[l.kind]||0)+1;});
  const nFail=cnt.fail+old.length;
  const chips=[['all','All ('+recent.length+')'],['fail','❌ Errors ('+nFail+')'],['warn','⚠️ Fallback ('+cnt.warn+')'],['pending','⏳ Pending ('+cnt.pending+')'],['ok','✅ OK ('+cnt.ok+')'],['saved','💾 Saved in browser ('+savedCount+')']];
  document.getElementById('log-chips').innerHTML=chips.map(c=>'<span class="chip'+(filter===c[0]?' on':'')+'" onclick="setFilter(&quot;'+c[0]+'&quot;)">'+c[1]+'</span>').join('')+(cnt.pending?' <button class="btn-s" style="background:#7f1d1d;border-color:#f87171;color:#fee2e2;padding:3px 10px;font-weight:bold;" onclick="stopReq(&quot;all&quot;)" title="Stop every pending request">⏹ Stop all pending ('+cnt.pending+')</button>':'');
  let rows;
  if(filter==='all')rows=recent;
  else if(filter==='fail')rows=recent.filter(l=>l.kind==='fail').concat(old);
  else if(filter==='saved')rows=savedRows.map(r=>r.slim);
  else rows=recent.filter(l=>l.kind===filter);
  rows=rows.slice().sort((a,b)=>b.id-a.id);
  if(!paused)document.getElementById('log-note').textContent=(filter==='all'&&old.length)?old.length+' older error(s) not in this list - click ❌ Errors':'';
  const sig=filter+'|'+rows.map(l=>l.id+l.status+l.response_ms).join(',')+'|'+Object.keys(expanded).map(k=>k+expanded[k].state).join(',');
  if(sig===lastSig)return;
  if(userReading()){deferredRender=true;return;}      // reader is busy: show the update later, do not touch the page now
  lastSig=sig;
  const tbody=document.getElementById('logs-body');
  if(!rows.length){tbody.innerHTML='<tr><td colspan="9" style="text-align:center;color:#666;padding:30px;">'+(filter==='all'?'No logs yet.':'Nothing here.')+'</td></tr>';return;}
  let html='';
  rows.forEach(l=>{
    const k=l.kind;
    const bar=k==='fail'?'background:rgba(248,113,113,.09);border-left:3px solid #f87171;':k==='warn'?'background:rgba(251,191,36,.07);border-left:3px solid #fbbf24;':k==='pending'?'border-left:3px solid #60a5fa;':'';
    const bc=k==='fail'?'bg-red':k==='warn'?'bg-amber':k==='pending'?'bg-blue':'bg-green';
    const pwd=l.is_correct?'🛡️':'<span class="pwd-wrong">'+esc(l.password_used||'NONE')+'</span>';
    const live=(k==='pending'||l.streaming)&&l.age_ms!=null&&filter!=='saved';
    const ms=live?('<span class="ms-live" data-base="'+l.age_ms+'" data-at="'+(window._logsAt||Date.now())+'" style="color:#93c5fd;">'+fmtLive(l.age_ms+(Date.now()-(window._logsAt||Date.now())))+'</span>')
      :((l.response_ms!==null&&l.response_ms!==undefined)?'<span title="'+l.response_ms+' ms: from the moment the request arrived until the answer was finished">'+fmtDur(l.response_ms)+'</span>':'—');
    const err=l.error?'<div class="err'+(k==='warn'?' warn':'')+'">'+esc(l.error)+'</div>':'<span style="color:#4ade80;">—</span>';
    const det=(true)?'<button class="btn-s" onclick="toggleDetail('+l.id+')">'+(expanded[l.id]?'✕':'Details')+'</button>':'';
    const stp=(k==='pending'&&filter!=='saved')?' <button class="btn-s" style="background:#7f1d1d;border-color:#f87171;color:#fee2e2;font-weight:bold;" data-id="'+l.id+'" onclick="stopReq(this.dataset.id)" title="Stop this pending request (the client gets 499)">⏹ Stop</button>':'';
    html+='<tr style="'+bar+'"><td style="white-space:nowrap;color:#888;font-size:.9em;">'+esc(l.time||'')+'</td>'
      +'<td class="ip">'+esc(l.ip||'')+' '+pwd+'</td>'
      +'<td><span class="badge '+bc+'">'+esc(l.status||'')+'</span></td>'
      +'<td style="color:#c4b5fd;font-size:.85em;">'+(l.model?esc(l.model):'—')+'</td>'
      +'<td style="color:#93c5fd;font-size:.8em;max-width:220px;word-break:break-word;">'+esc(l.route||'—')+'</td>'
      +'<td style="color:#6b7280;font-size:.85em;white-space:nowrap;">'+ms+'</td>'
      +'<td>'+ctxBadge(l)+'<div class="msg">'+esc(l.message||'No message')+'</div></td>'
      +'<td>'+err+'</td><td style="white-space:nowrap;">'+det+stp+'</td></tr>';
    if(expanded[l.id])html+=detailHtml(l.id);
  });
  const sv=snapScroll(tbody);
  tbody.innerHTML=html;
  restoreScroll(tbody,sv);
}
// ===== Browser-side log store (IndexedDB): full request / tool calls / response stay in THIS browser only =====
const IDB_NAME='wapi_logs',IDB_STORE='recs',IDB_MAX=300;
let idb=null,liveBusy=false,savedRows=[],savedCount=0;
const liveMeta={boot:'',maxId:0,pending:new Set()};
function idbOpen(){
  return new Promise((res)=>{
    if(!window.indexedDB){res(null);return;}
    const rq=indexedDB.open(IDB_NAME,1);
    rq.onupgradeneeded=()=>{const s=rq.result.createObjectStore(IDB_STORE,{keyPath:'k'});s.createIndex('t0','t0');};
    rq.onsuccess=()=>res(rq.result);
    rq.onerror=()=>res(null);
  });
}
function idbStore(mode){return idb.transaction(IDB_STORE,mode).objectStore(IDB_STORE);}
function idbReq(rq){return new Promise((res)=>{rq.onsuccess=()=>res(rq.result);rq.onerror=()=>res(null);});}
async function idbPut(rec){if(!idb)return;rec.k=rec.boot+':'+rec.id;await idbReq(idbStore('readwrite').put(rec));}
async function idbGet(k){if(!idb||!k)return null;return await idbReq(idbStore('readonly').get(k));}
async function idbAll(){if(!idb)return [];return (await idbReq(idbStore('readonly').getAll()))||[];}
async function idbTrim(){
  if(!idb)return;
  const n=(await idbReq(idbStore('readonly').count()))||0;
  savedCount=n;
  if(n<=IDB_MAX)return;
  const keys=(await idbReq(idbStore('readonly').index('t0').getAllKeys()))||[];
  for(let i=0;i<n-IDB_MAX;i++)await idbReq(idbStore('readwrite').delete(keys[i]));
  savedCount=IDB_MAX;
}
async function loadSaved(){savedRows=(await idbAll()).sort((a,b)=>b.t0-a.t0);savedCount=savedRows.length;}
async function clearSaved(){
  if(!confirm('Delete all logs saved in this browser?'))return;
  if(idb)await idbReq(idbStore('readwrite').clear());
  savedRows=[];savedCount=0;liveMeta.maxId=0;liveMeta.pending.clear();
  Object.keys(expanded).forEach(k=>{if(expanded[k]&&expanded[k].live)delete expanded[k];});
  lastSig='';if(window._last)renderLogs(window._last);
}
async function syncLive(){
  if(liveBusy||!idb)return;
  liveBusy=true;
  try{
    const url='/router/dashboard_data?live_since='+liveMeta.maxId+'&boot='+encodeURIComponent(liveMeta.boot)+'&pending='+Array.from(liveMeta.pending).join(',');
    const r=await fetch(url,{credentials:'same-origin'});
    if(!r.ok){liveBusy=false;return;}
    const d=await r.json();
    if(d.boot!==liveMeta.boot){liveMeta.boot=d.boot;liveMeta.maxId=0;liveMeta.pending.clear();}
    const recs=d.recs||[];
    for(const rec of recs){
      await idbPut(rec);
      liveMeta.maxId=Math.max(liveMeta.maxId,rec.id);
      if(rec.done)liveMeta.pending.delete(rec.id);else liveMeta.pending.add(rec.id);
      const x=expanded[rec.id];if(x&&x.live)x.live=rec;
    }
    if(recs.length){await idbTrim();if(filter==='saved')await loadSaved();lastSig='';if(window._last)renderLogs(window._last);}
  }catch(e){}
  liveBusy=false;
}
(async function liveInit(){
  idb=await idbOpen();
  if(!idb)return;
  const all=(await idbAll()).sort((a,b)=>a.t0-b.t0);
  savedCount=all.length;
  const last=all[all.length-1];
  if(last){
    liveMeta.boot=last.boot;
    all.forEach(r=>{if(r.boot===last.boot){liveMeta.maxId=Math.max(liveMeta.maxId,r.id);if(!r.done)liveMeta.pending.add(r.id);}});
  }
  syncLive();
})();
setInterval(()=>{if(!paused&&!document.hidden&&liveMeta.pending.size)syncLive();},2000);

function pj(a){try{return JSON.stringify(JSON.parse(a),null,2);}catch(e){return a||'';}}
function liveMsgBlock(m){
  const nl=String.fromCharCode(10);
  const col={system:'#a1a1aa',developer:'#a1a1aa',user:'#93c5fd',assistant:'#86efac',tool:'#fcd34d'}[m.role]||'#d4d4d8';
  let t='['+m.role+(m.name?' '+m.name:'')+(m.tool_call_id?' #'+m.tool_call_id:'')+']'+nl+(m.content||'');
  (m.tool_calls||[]).forEach(c=>{t+=nl+'🔧 '+c.name+'('+pj(c.arguments)+')'+(c.id?'  id='+c.id:'');});
  return '<div class="det" style="color:'+col+';margin-top:4px;max-height:220px">'+esc(t)+'</div>';
}
// ===== Detail view modes: Short = only NEW messages | Detailed = new + tools/trail | Complete = everything (old behaviour) =====
// Display only: nothing is changed on the server. A message that already appeared in an EARLIER request is hidden.
let viewMode='short';
try{viewMode=localStorage.getItem('wapi_view')||'short';}catch(e){}
function setViewMode(m){viewMode=m;try{localStorage.setItem('wapi_view',m);}catch(e){}lastSig='';if(window._last)renderLogs(window._last);}
function hh(s){let h1=0xdeadbeef,h2=0x41c6ce57;for(let i=0;i<s.length;i++){const c=s.charCodeAt(i);h1=Math.imul(h1^c,2654435761);h2=Math.imul(h2^c,1597334677);}h1=Math.imul(h1^(h1>>>16),2246822507)^Math.imul(h2^(h2>>>13),3266489909);h2=Math.imul(h2^(h2>>>16),2246822507)^Math.imul(h1^(h1>>>13),3266489909);return (4294967296*(2097151&h2)+(h1>>>0)).toString(36);}
function msgSig(m){let s=(m.role||'')+'|'+(m.name||'')+'|'+(m.tool_call_id||'')+'|'+(m.content||'');(m.tool_calls||[]).forEach(c=>{s+='|'+(c.id||'')+(c.name||'')+(c.arguments||'');});return hh(s);}
function toolsSig(q){return hh((q.tools||[]).map(t=>t.name+t.description).join('|'));}
function newSeen(){return {p:new Set(),s:new Set(),tc:new Set(),at:new Set(),tl:new Set()};}
function addSeen(S,rec){
  const q=rec.req||{};let prev='^';
  (q.messages||[]).forEach(m=>{const g=msgSig(m);S.p.add(g+'#'+prev);S.s.add(g);prev=g;});
  S.tl.add(toolsSig(q));
  const p=rec.resp;
  if(p){(p.tool_calls||[]).forEach(c=>{if(c.id)S.tc.add(c.id);});if(p.text)S.at.add(hh(p.text.slice(0,200)));}
}
async function buildSeen(rec){
  const S=newSeen();
  try{
    const all=(await idbAll()).filter(r=>r.boot===rec.boot&&(r.t0<rec.t0||(r.t0===rec.t0&&r.id<rec.id))).sort((a,b)=>a.t0-b.t0);
    all.forEach(r=>addSeen(S,r));
  }catch(e){}
  return S;
}
function isOldMsg(m,i,prevg,S){
  if(m.role==='assistant'){
    const tcs=m.tool_calls||[];
    if(tcs.length&&tcs.every(c=>c.id&&S.tc.has(c.id)))return true;      // = the response of an earlier request
    if(!tcs.length&&m.content&&S.at.has(hh(m.content.slice(0,200))))return true;
  }
  return i===0?S.s.has(msgSig(m)):S.p.has(msgSig(m)+'#'+prevg);
}
function liveRow(id,rec,S){
  S=S||newSeen();
  const nl=String.fromCharCode(10);
  const h=(t,c)=>'<div style="margin-top:10px;color:'+c+';font-weight:bold">'+t+'</div>';
  const pre=(t,c)=>'<div class="det" style="color:'+c+'">'+esc(t)+'</div>';
  const small=(t,c)=>'<div style="margin-top:6px;color:'+c+';font-size:.78em">'+t+'</div>';
  const q=rec.req||{};
  const mode=viewMode;
  const mb=(m,t)=>'<button class="btn-s" style="margin-left:4px;'+(mode===m?'background:#3b82f6;border-color:#3b82f6;color:#fff;':'')+'" onclick="setViewMode(&quot;'+m+'&quot;)">'+t+'</button>';
  let o='<button class="btn-s" onclick="toggleDetail('+id+')">✕ Close</button> '+mb('short','📄 Short')+mb('detail','📋 Detailed')+mb('full','🗂 Complete')+' <span style="color:#6b7280;font-size:.8em">saved in this browser only</span>';
  if(rec.trail&&rec.trail.length){
    if(mode==='short')o+=small('🛣 '+esc(rec.trail.join(' → ')),'#fcd34d');
    else o+=h('Route trail (which key/model got it)','#fbbf24')+pre(rec.trail.join(nl),'#fcd34d');
  }
  // which messages are new (not seen in an earlier request)?
  const ms=q.messages||[];
  let prevg='^';
  const old=ms.map((m,i)=>{const f=isOldMsg(m,i,prevg,S);prevg=msgSig(m);return f;});
  const nOld=old.filter(f=>f).length,nNew=ms.length-nOld;
  let idx=ms.map((m,i)=>i);
  if(mode!=='full'){
    idx=idx.filter(i=>!old[i]);
    if(!idx.length&&ms.length)idx=[ms.length-1];                      // nothing new -> at least the last message
  }
  let cutNew=0;
  if(mode==='short'&&idx.length>3){cutNew=idx.length-3;idx=idx.slice(-3);}
  if(mode==='full')o+=h('Request - '+esc(JSON.stringify(q.params||{}))+' | '+(q.n_messages||0)+' messages'+(q.messages_cut?' (older '+q.messages_cut+' not shown)':''),'#93c5fd');
  else o+=h('Request - '+(q.n_messages||0)+' messages | '+nNew+' new'+(q.ctx?' | context ~'+fmtK(q.ctx.before)+(q.ctx.applied?' → ~'+fmtK(q.ctx.after)+' tokens (compressed)':' tokens'):'')+(mode==='detail'?' | '+esc(JSON.stringify(q.params||{})):''),'#93c5fd');
  if(q.ctx){
    const P=q.ctx.parts||{};
    let cx='📏 Context ~'+(q.ctx.before||0).toLocaleString()+' tokens (estimate): tool results '+fmtK(P.tool_results||0)+' · tools list '+fmtK(P.tools||0)+' · assistant '+fmtK(P.assistant||0)+' · user '+fmtK(P.user||0)+' · system '+fmtK(P.system||0)+(P.images?' · images '+fmtK(P.images):'');
    if(q.ctx.applied)cx+=' → after compress ('+esc(q.ctx.mode)+') ~'+(q.ctx.after||0).toLocaleString()+': '+(q.ctx.summarized||0)+' summarized, '+(q.ctx.shortened||0)+' shortened, '+(q.ctx.dedup||0)+' repeated blocks, '+(q.ctx.images||0)+' old images removed';
    else if(q.ctx.mode&&q.ctx.mode!=='off')cx+=' · compress '+esc(q.ctx.mode)+': not needed (under '+fmtK(q.ctx.threshold||0)+')';
    if((q.ctx.biggest||[]).length)cx+=' · biggest: '+q.ctx.biggest.slice(0,3).map(b=>'#'+b.i+' '+esc(b.role)+' '+fmtK(b.tokens)).join(', ');
    o+=small(cx,'#7dd3fc');
  }
  if(q.tools&&q.tools.length){
    const same=S.tl.has(toolsSig(q));
    if(mode==='full'||(mode==='detail'&&!same))o+=h('Tools offered ('+q.tools.length+')'+(same?'':' - changed'),'#a78bfa')+pre(q.tools.map(t=>t.name+' - '+t.description).join(nl),'#c4b5fd');
    else o+=small('🧰 '+q.tools.length+' tools'+(same?' (same as before, hidden)':' (changed - see Detailed)'),'#8b8b95');
  }
  if(mode!=='full'&&(nOld>0||cutNew>0))o+=small('⋯ '+(nOld>0?nOld+' older message(s) already shown in earlier requests, hidden':'')+(nOld>0&&cutNew>0?' · ':'')+(cutNew>0?cutNew+' more new message(s) hidden (use Detailed)':'')+' <button class="btn-s" onclick="setViewMode(&quot;'+(cutNew>0&&nOld===0?'detail':'full')+'&quot;)">show</button>','#8b8b95');
  idx.forEach(i=>{o+=liveMsgBlock(ms[i]);});
  const p=rec.resp;
  const stale=!rec.done&&(Date.now()/1000-rec.t0>900);
  if(!rec.done)o+=h(stale?'⚠️ never finished (server restarted?)':'⏳ Response: still running...','#60a5fa');
  else if(p){
    o+=h('Response - HTTP '+p.status_code+(p.finish_reason?' | finish: '+p.finish_reason:'')+(p.usage?' | usage: '+esc(JSON.stringify(p.usage)):'')+(rec.t1?' | '+Math.round((rec.t1-rec.t0)*1000)+'ms':''),'#4ade80');
    if(p.error)o+=pre(p.error,'#fca5a5');
    if(p.text)o+=pre(p.text,'#d1fae5');
    (p.tool_calls||[]).forEach(c=>{o+=pre('🔧 TOOL CALL -> '+c.name+nl+pj(c.arguments)+(c.id?nl+'id='+c.id:''),'#fcd34d');});
    if(!p.text&&!p.error&&!(p.tool_calls||[]).length)o+=pre('(empty response body)','#9ca3af');
  }
  if(rec.attempts&&rec.attempts.length)o+=h('Failed attempts ('+rec.attempts.length+')','#f87171')+pre(rec.attempts.join(nl),'#fca5a5');
  return '<tr><td colspan="9" style="background:#141416;padding:10px 15px">'+o+'</td></tr>';
}

async function stopReq(id){
  const all=(id==='all');
  if(all&&!confirm('Stop ALL pending requests?'))return;
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(all?{all:true}:{id:+id})};
  const noteEl=document.getElementById('log-note');
  try{
    let r=await fetch('/router/request_cancel',opts);
    if(r.status===404){r=await fetch('request_cancel',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));return;}
    if(noteEl)noteEl.textContent=(d.stopped&&d.stopped.length)?('⏹ Stop sent for '+d.stopped.length+' request(s)'):'Nothing to stop - it already finished (or it is not a /v1 chat request, those cannot be stopped)';
    lastSig='';await fetchData(true);
  }catch(e){alert('Failed: '+e.message);}
}
// ===== "Last" models: tried only after every other model, in the order you choose (saved) =====
let lastDraft=[];
async function lastCall(payload,errId){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)};
  const errEl=errId?document.getElementById(errId):null;
  try{
    let r=await fetch('/router/model_last',opts);
    if(r.status===404){r=await fetch('model_last',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){const m=d.error||('HTTP '+r.status);if(errEl)errEl.textContent=m;else alert(m);return null;}
    lastSig='';await fetchData(true);
    return d;
  }catch(e){const m='Failed: '+e.message;if(errEl)errEl.textContent=m;else alert(m);return null;}
}
function openLast(){
  const li=window._lastInfo||{};
  lastDraft=(li.effective||[]).slice();
  document.getElementById('lm-err').textContent='';
  lastRender();
  document.getElementById('last-modal').style.display='flex';
}
function closeLast(){document.getElementById('last-modal').style.display='none';}
function lastRender(){
  const all=window._mtNames||[];
  const inL=new Set(lastDraft.map(n=>n.toLowerCase()));
  const rows=lastDraft.map((n,i)=>`<div style="display:flex;align-items:center;gap:8px;background:#111827;border:1px solid #4c1d95;border-radius:6px;padding:6px 10px;margin-bottom:5px;"><b style="color:#fbbf24;min-width:26px;">#${i+1}</b><span style="flex:1;font-family:monospace;color:#c4b5fd;word-break:break-all;">${esc(n)}</span><button class="btn-s" data-i="${i}" ${i===0?'disabled':''} onclick="lastMove(this.dataset.i,-1)" style="padding:2px 8px;" title="earlier">▲</button><button class="btn-s" data-i="${i}" ${i===lastDraft.length-1?'disabled':''} onclick="lastMove(this.dataset.i,1)" style="padding:2px 8px;" title="later">▼</button><button class="btn-s" data-i="${i}" onclick="lastRemove(this.dataset.i)" style="padding:2px 8px;background:#7f1d1d;border-color:#f87171;color:#fee2e2;" title="not last any more">✕</button></div>`).join('');
  document.getElementById('lm-list').innerHTML=rows||'<div style="color:#6b7280;padding:8px 0;">No model is last - every model is used together (round-robin).</div>';
  const free=all.filter(n=>!inL.has(n.toLowerCase()));
  document.getElementById('lm-add-sel').innerHTML=free.length?free.map(n=>'<option value="'+esc(n)+'">'+esc(n)+'</option>').join(''):'<option value="">(every model is already in the list)</option>';
  document.getElementById('lm-add-btn').disabled=!free.length;
}
// ===== Custom models (lists): a model name that round-robins only over its own models (saved) =====
let poolEdit=null;
async function poolCall(payload,errId){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)};
  const errEl=errId?document.getElementById(errId):null;
  try{
    let r=await fetch('/router/model_pool',opts);
    if(r.status===404){r=await fetch('model_pool',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){const m=d.error||('HTTP '+r.status);if(errEl)errEl.textContent=m;else alert(m);return null;}
    lastSig='';await fetchData(true);
    return d;
  }catch(e){const m='Failed: '+e.message;if(errEl)errEl.textContent=m;else alert(m);return null;}
}
function poolOpen(name){
  poolEdit=name||null;
  const p=(window._pools||[]).find(x=>x.name===name);
  document.getElementById('pl-title').textContent=p?('🧩 Edit custom model: '+p.name):'🧩 New custom model';
  const nm=document.getElementById('pl-name');nm.value=p?p.name:'';nm.disabled=!!p;
  document.getElementById('pl-del').style.display=p?'':'none';
  document.getElementById('pl-err').textContent='';
  const sel=new Set(((p&&p.models)||[]).map(n=>n.toLowerCase()));
  const all=window._mtNames||[];
  document.getElementById('pl-list').innerHTML=all.map(n=>'<label style="display:flex;gap:6px;align-items:center;padding:3px 0;color:#e5e7eb;cursor:pointer;"><input type="checkbox" class="pl-m" value="'+esc(n)+'" '+(sel.has(n.toLowerCase())?'checked':'')+'> '+esc(n)+'</label>').join('')||'<span style="color:#6b7280">No models.</span>';
  document.getElementById('pool-modal').style.display='flex';
}
function poolClose(){document.getElementById('pool-modal').style.display='none';}
async function poolSave(){
  const name=document.getElementById('pl-name').value.trim();
  const models=Array.from(document.querySelectorAll('.pl-m:checked')).map(x=>x.value);
  if(!name){document.getElementById('pl-err').textContent='Give the custom model a name';return;}
  if(!models.length){document.getElementById('pl-err').textContent='Tick at least one model';return;}
  const d=await poolCall({name:name,models:models},'pl-err');
  if(d)poolClose();
}
async function poolDelete(){
  if(!poolEdit)return;
  if(!confirm('Delete custom model '+poolEdit+'? Clients that use this name will get an error.'))return;
  const d=await poolCall({action:'delete',name:poolEdit},'pl-err');
  if(d)poolClose();
}
function poolCopy(n){try{navigator.clipboard.writeText(n);}catch(e){}}
function ctxBadge(l){
  if(!l||!l.ctx)return '';
  const big=l.ctx>=100000?'#f87171':(l.ctx>=50000?'#fbbf24':'#7dd3fc');
  const txt=l.ctx_after?('📏 ~'+fmtK(l.ctx)+' → ~'+fmtK(l.ctx_after)+' tok 🗜'):('📏 ~'+fmtK(l.ctx)+' tok');
  const rl=l.ctx_real?(' · Google: '+fmtK(l.ctx_real)):'';
  return '<span title="estimated size of this request (context). Red = 100k+, yellow = 50k+. Google = the real prompt tokens Google counted for what was sent" style="display:inline-block;margin-bottom:3px;padding:1px 7px;border-radius:10px;border:1px solid '+big+';color:'+big+';font-size:.75em;white-space:nowrap;">'+txt+rl+'</span> ';
}
function fmtK(n){n=+n||0;return n>=1000?(n/1000).toFixed(n>=10000?0:1)+'k':String(n);}
function lastMove(i,d){i=+i;const j=i+d;if(j<0||j>=lastDraft.length)return;const t=lastDraft[i];lastDraft[i]=lastDraft[j];lastDraft[j]=t;lastRender();}
function lastRemove(i){lastDraft.splice(+i,1);lastRender();}
function lastAdd(){const v=document.getElementById('lm-add-sel').value;if(!v)return;lastDraft.push(v);lastRender();}
async function lastSave(){
  const d=await lastCall({action:'set',models:lastDraft},'lm-err');
  if(d){closeLast();const n=document.getElementById('log-note');if(n)n.textContent='✅ Last order saved: '+(d.effective.length?d.effective.join(' → '):'none');}
}
async function lastReset(){
  if(!confirm('Back to the default (every lite model is last)?'))return;
  const d=await lastCall({action:'reset'},'lm-err');
  if(d)closeLast();
}
function rctxModels(){const v=[...document.querySelectorAll('.cx-m:checked')].map(c=>c.value);rctxSet({model:v.join(',')});}
async function rctxSet(c){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({compress:c})};
  try{
    let r=await fetch('/router/routing_mode',opts);
    if(r.status===404){r=await fetch('routing_mode',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));await fetchData(true);return;}
    lastSig='';await fetchData(true);
    const cc=d.compress||{};
    const n=document.getElementById('log-note');if(n)n.textContent='Compress context: '+cc.mode+(cc.mode!=='off'?' above '+Math.round(cc.threshold/1000)+'k tokens':'')+' - saved';
  }catch(e){alert('Failed: '+e.message);}
}
async function rwaitSet(on,secs){
  const body={};
  if(on!==null&&on!==undefined)body.wait_soonest=!!on;
  if(secs!==undefined&&secs!==null)body.wait_max=parseInt(secs,10);
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};
  try{
    let r=await fetch('/router/routing_mode',opts);
    if(r.status===404){r=await fetch('routing_mode',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));await fetchData(true);return;}
    lastSig='';await fetchData(true);
    const n=document.getElementById('log-note');if(n)n.textContent='Wait for soonest free key: '+(d.wait_soonest?'ON (max '+d.wait_max+'s)':'OFF')+' - saved';
  }catch(e){alert('Failed: '+e.message);}
}
async function rtoSet(secs){
  const reset=(secs===null||secs==='default');
  const v=parseInt(secs,10);
  if(!reset&&!(v>=5&&v<=1800)){alert('Timeout must be 5 - 1800 seconds');await fetchData(true);return;}
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({timeout_secs:reset?null:v})};
  try{
    let r=await fetch('/router/routing_mode',opts);
    if(r.status===404){r=await fetch('routing_mode',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));await fetchData(true);return;}
    lastSig='';await fetchData(true);
    const n=document.getElementById('log-note');if(n)n.textContent='Default timeout: '+d.timeout_secs+' s - saved (models with their own timeout keep it)';
  }catch(e){alert('Failed: '+e.message);}
}
async function rreaSet(level){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({reasoning_default:level||''})};
  try{
    let r=await fetch('/router/routing_mode',opts);
    if(r.status===404){r=await fetch('routing_mode',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));await fetchData(true);return;}
    lastSig='';await fetchData(true);
    const n=document.getElementById('log-note');if(n)n.textContent='Default thinking level: '+(d.reasoning||'model decides')+' - saved (a level sent by the client or set on a model wins)';
  }catch(e){alert('Failed: '+e.message);}
}
async function rhdSet(mins){
  const m=parseFloat(mins);
  if(!(m>0)){alert('Enter minutes, e.g. 4');await fetchData(true);return;}
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({hd503_minutes:m})};
  try{
    let r=await fetch('/router/routing_mode',opts);
    if(r.status===404){r=await fetch('routing_mode',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));await fetchData(true);return;}
    lastSig='';await fetchData(true);
    const n=document.getElementById('log-note');if(n)n.textContent='503 high-demand cooldown: '+(d.hd503_secs/60)+' min - saved (new cooldowns only)';
  }catch(e){alert('Failed: '+e.message);}
}
async function rmodeSet(mode){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:mode})};
  try{
    let r=await fetch('/router/routing_mode',opts);
    if(r.status===404){r=await fetch('routing_mode',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){alert(d.error||('HTTP '+r.status));return;}
    lastSig='';await fetchData(true);
    const n=document.getElementById('log-note');if(n)n.textContent='Routing mode saved: '+d.label;
  }catch(e){alert('Failed: '+e.message);}
}
async function lastToggle(name){
  const li=window._lastInfo||{};
  const on=(li.effective||[]).some(n=>n.toLowerCase()===name.toLowerCase());
  const d=await lastCall({action:on?'remove':'add',model:name},null);
  const n=document.getElementById('log-note');
  if(d&&n){const p=d.effective.findIndex(x=>x.toLowerCase()===name.toLowerCase())+1;n.textContent=on?('⬆ '+name+' is a normal model again - saved'):('⬇ '+name+' is now last (#'+p+') - saved');}
}
function fmtLeft(sec){
  sec=Math.max(0,Math.floor(sec));
  if(sec>=86400*3649)return 'forever';
  const d=Math.floor(sec/86400),h=Math.floor((sec%86400)/3600),m=Math.floor((sec%3600)/60);
  if(d>0)return d+'d '+h+'h';
  if(h>0)return h+'h '+m+'m';
  if(m>0)return m+'m';
  return sec+'s';
}
let blockTarget='';
function openBlock(name){
  blockTarget=name;
  document.getElementById('blk-model').textContent=name;
  document.getElementById('blk-dur').value='1d';
  document.getElementById('blk-reason').value='';
  document.getElementById('blk-err').textContent='';
  document.getElementById('block-modal').style.display='flex';
  document.getElementById('blk-dur').focus();
}
function closeBlock(){document.getElementById('block-modal').style.display='none';}
function pickDur(v){document.getElementById('blk-dur').value=v;}
async function confirmBlock(){
  const dur=document.getElementById('blk-dur').value.trim();
  if(!dur){document.getElementById('blk-err').textContent='Enter a time, e.g. 1h, 1d, 43d';return;}
  const d=await modelBlockCall({action:'block',model:blockTarget,duration:dur,reason:document.getElementById('blk-reason').value.trim()});
  if(d)closeBlock();
}
async function unblockModel(name){
  if(name==='*'&&!confirm('Unblock ALL blocked models?'))return;
  await modelBlockCall(name==='*'?{action:'unblock_all'}:{action:'unblock',model:name});
}
async function modelBlockCall(payload){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)};
  const noteEl=document.getElementById('log-note');
  try{
    let r=await fetch('/router/model_block',opts);
    if(r.status===404){r=await fetch('model_block',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){
      const m=d.error||('HTTP '+r.status);
      if(payload.action==='block')document.getElementById('blk-err').textContent=m;else alert(m);
      return null;
    }
    if(noteEl)noteEl.textContent=payload.action==='block'?('⛔ '+d.blocked+' blocked for '+fmtLeft(d.seconds)):'✅ Unblocked';
    lastSig='';await fetchData(true);
    return d;
  }catch(e){
    if(payload.action==='block')document.getElementById('blk-err').textContent=e.message;else alert('Failed: '+e.message);
    return null;
  }
}

let mdlEditing=false,mdlSavedFlag=false,mdlInEnv=false;
let availModels=[],usageOpen={};
// the three big cards: Active Keys + Requests per day start collapsed, Models open. Kept while the page refreshes itself.
let cardOpen={keys:false,models:false,pools:false,usage:false};   // all cards start closed after a page refresh; the state you set while the page is open is kept
function cardToggle(k,open){cardOpen[k]=!!open;}
async function loadAvailable(force){
  const sel=document.getElementById('mdl-pick'),note=document.getElementById('mdl-pick-note');
  sel.innerHTML='<option value="">Loading from Google...</option>';note.textContent='';
  const q=force?'?refresh=1':'';
  try{
    let r=await fetch('/router/model_available'+q,{credentials:'same-origin'});
    if(r.status===404){r=await fetch('model_available'+q,{credentials:'same-origin'});}
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.error||('HTTP '+r.status));
    availModels=d.models||[];
    const fresh=availModels.filter(m=>!m.added),have=availModels.filter(m=>m.added);
    let h='<option value="">'+(fresh.length?('Choose a model ('+fresh.length+' not added yet)'):'All Google models are already added')+'</option>';
    if(fresh.length)h+='<optgroup label="Not added yet">'+fresh.map(m=>'<option value="'+esc(m.name)+'">'+esc(m.name)+'</option>').join('')+'</optgroup>';
    if(have.length)h+='<optgroup label="Already added">'+have.map(m=>'<option value="'+esc(m.name)+'" disabled>'+esc(m.name)+'</option>').join('')+'</optgroup>';
    sel.innerHTML=h;
  }catch(e){
    sel.innerHTML='<option value="">Could not load the list - type the name below</option>';
    note.textContent='⚠️ '+e.message;
  }
}
function pickModel(){
  const name=document.getElementById('mdl-pick').value;
  const m=availModels.find(x=>x.name===name),note=document.getElementById('mdl-pick-note');
  if(!m){note.textContent='';return;}
  document.getElementById('mdl-name').value=m.name;
  document.getElementById('mdl-rpm').value=m.rpm;
  document.getElementById('mdl-rpd').value=m.rpd;
  document.getElementById('mdl-tpm').value=250000;
  const tok=m.input_tokens?(' · '+Number(m.input_tokens).toLocaleString()+' input tokens'):'';
  note.textContent='RPM/RPD suggested ('+m.limits_from+') - Google does not publish them through the API, please check your quota and edit if different.'+tok;
}
function fmtTok(n){n=Number(n)||0;return n>=1e6?(n/1e6).toFixed(n>=1e7?0:1)+'M':(n>=1e3?Math.round(n/1e3)+'k':String(n));}
function openModelForm(name,rpm,rpd,saved,inEnv,tpm,tmo,rea){
  mdlEditing=!!name;mdlSavedFlag=!!saved;mdlInEnv=!!inEnv;
  document.getElementById('mdl-title').textContent=name?'✏️ Edit limits':'➕ Add model';
  const n=document.getElementById('mdl-name');
  n.value=name||'';n.readOnly=mdlEditing;n.style.opacity=mdlEditing?'.6':'1';
  document.getElementById('mdl-rpm').value=rpm||'';
  document.getElementById('mdl-rpd').value=rpd||'';
  document.getElementById('mdl-tpm').value=tpm||250000;
  document.getElementById('mdl-timeout').value=(tmo&&Number(tmo)>0)?tmo:'';
  document.getElementById('mdl-reasoning').value=rea||'';
  document.getElementById('mdl-to-hint').textContent='(empty = default '+(window._defTimeout||120)+' s)';
  document.getElementById('mdl-err').textContent='';
  const del=document.getElementById('mdl-del');
  del.style.display=(mdlEditing&&mdlSavedFlag)?'inline-block':'none';
  del.textContent=mdlInEnv?'↩ Reset to env limits':'🗑 Delete model';
  document.getElementById('mdl-pick-row').style.display=mdlEditing?'none':'block';
  if(!mdlEditing)loadAvailable(false);
  document.getElementById('model-modal').style.display='flex';
  (mdlEditing?document.getElementById('mdl-rpm'):n).focus();
}
function closeModelForm(){document.getElementById('model-modal').style.display='none';}
async function modelCfgCall(payload){
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)};
  const errEl=document.getElementById('mdl-err');
  try{
    let r=await fetch('/router/model_config',opts);
    if(r.status===404){r=await fetch('model_config',opts);}
    const d=await r.json().catch(()=>({}));
    if(!r.ok){errEl.textContent=d.error||('HTTP '+r.status);return null;}
    lastSig='';await fetchData(true);
    return d;
  }catch(e){errEl.textContent='Failed: '+e.message;return null;}
}
async function saveModelCfg(){
  const name=document.getElementById('mdl-name').value.trim();
  const rpm=document.getElementById('mdl-rpm').value.trim();
  const rpd=document.getElementById('mdl-rpd').value.trim();
  const tpm=document.getElementById('mdl-tpm').value.trim();
  const tmoRaw=document.getElementById('mdl-timeout').value.trim();
  const reaRaw=document.getElementById('mdl-reasoning').value;
  const errEl=document.getElementById('mdl-err');
  if(!name){errEl.textContent='Enter the model name';return;}
  if(!rpm||!rpd){errEl.textContent='Enter both RPM and RPD';return;}
  if(tmoRaw&&!(parseInt(tmoRaw,10)>=5&&parseInt(tmoRaw,10)<=1800)){errEl.textContent='Timeout must be 5 - 1800 seconds (or empty for the default)';return;}
  const d=await modelCfgCall({action:'set',model:name,rpm:rpm,rpd:rpd,tpm:tpm||250000,timeout:tmoRaw?parseInt(tmoRaw,10):null,reasoning:reaRaw||null});
  if(d){
    closeModelForm();
    const noteEl=document.getElementById('log-note');
    if(noteEl)noteEl.textContent=(d.created?'✅ Added ':'✅ Updated ')+d.model+' (RPM '+d.rpm+', RPD '+d.rpd+', TPM '+fmtTok(d.tpm)+', timeout '+(d.timeout?d.timeout+' s':'default')+', thinking '+(d.reasoning||'default')+') - saved';
  }
}
async function deleteModelCfg(){
  const name=document.getElementById('mdl-name').value.trim();
  const msg=mdlInEnv?('Reset '+name+' to the limits from GEMINI_MODELS?'):('Delete model '+name+' from the router?');
  if(!confirm(msg))return;
  const d=await modelCfgCall({action:'delete',model:name});
  if(d)closeModelForm();
}


let mtSel={};
function mtCount(){return Object.keys(mtSel).filter(k=>mtSel[k]).length;}
function mtChosen(){return Object.keys(mtSel).filter(k=>mtSel[k]);}
function mtRefreshBtn(){const b=document.getElementById('mt-sel-btn');if(!b)return;const n=mtCount();b.textContent='🧪 Test selected ('+n+')';b.disabled=n===0;b.style.opacity=n?'1':'.5';}
function mtToggle(name,on){mtSel[name]=!!on;mtRefreshBtn();}
function mtSelectAll(on){(window._mtNames||[]).forEach(n=>{mtSel[n]=on;});document.querySelectorAll('.mt-chk').forEach(c=>{c.checked=on;});mtRefreshBtn();}
function mtClose(){document.getElementById('mt-modal').style.display='none';}
let mtCtx={names:[],all:false},mtKeySel={},mtMode='one',mtBusy=false;
function mtCtxTokens(){
  const sel=document.getElementById('mt-ctx');if(!sel)return 0;
  if(sel.value==='custom'){const n=parseInt((document.getElementById('mt-ctx-custom')||{}).value,10);return (n>=1000)?Math.min(n,900000):0;}
  return parseInt(sel.value,10)||0;
}
function mtCtxChange(){
  const sel=document.getElementById('mt-ctx');
  document.getElementById('mt-ctx-custom').style.display=sel.value==='custom'?'inline-block':'none';
  const t=mtCtxTokens(),note=document.getElementById('mt-ctx-note');
  if(t){note.style.display='block';note.textContent='⚠ Each test request will carry about '+t.toLocaleString()+' tokens of text. It uses your tokens-per-minute quota and can be slow (up to 2 min). Test only a few keys/models at once.';}
  else{note.style.display='none';}
}
async function mtCall(names,all,keys,allKeys){
  const body=all?{all:true}:{models:names};
  const _tk=mtCtxTokens();if(_tk)body.tokens=_tk;
  if(allKeys)body.all_keys=true;else if(keys&&keys.length)body.keys=keys;
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};
  let r=await fetch('/router/model_test',opts);
  if(r.status===404){r=await fetch('model_test',opts);}
  const d=await r.json().catch(()=>({}));
  if(!r.ok)throw new Error(d.error||('HTTP '+r.status));
  return d;
}
function mtKindColor(k){return {'text-out':'#60a5fa','image-out':'#f472b6','audio-out':'#fbbf24','embedding':'#2dd4bf','live':'#c084fc'}[k]||'#9ca3af';}
function mtKeys(){return window._keyList||[];}
function mtKeyChosen(){return mtKeys().filter(k=>mtKeySel[k]);}
function mtKeyCount(){const b=document.getElementById('mt-keyrun');if(!b)return;const n=mtKeyChosen().length;b.textContent='✓ Use selected keys ('+n+')';b.disabled=(n===0||mtBusy);b.style.opacity=(n&&!mtBusy)?'1':'.5';}
function mtKeyToggle(k,on){mtKeySel[k]=!!on;mtKeyCount();}
function mtKeyAll(on){mtKeys().forEach(k=>{mtKeySel[k]=on;});mtKeyRender();}
function mtKeyRender(){
  const box=document.getElementById('mt-keylist');if(!box)return;
  const ks=mtKeys();
  box.innerHTML=ks.length?ks.map(k=>'<label class="mt-keylbl"><input type="checkbox" data-k="'+esc(k)+'" '+(mtKeySel[k]?'checked':'')+' onchange="mtKeyToggle(this.dataset.k,this.checked)"> '+esc(k)+'</label>').join(''):'<span style="color:#6b7280;">No keys loaded yet - close this and press Refresh</span>';
  mtKeyCount();
}
function mtTogglePick(){const p=document.getElementById('mt-keypick');const show=p.style.display==='none';p.style.display=show?'block':'none';if(show){mtKeyRender();mtMode='pick';mtMarkMode();mtHint();}}
function mtSetMode(m){
  // choosing a mode NEVER sends anything - only the green Start test button does
  if(mtBusy)return;
  if(m==='pick'&&!mtKeyChosen().length)return;
  mtMode=m;
  if(m!=='pick')document.getElementById('mt-keypick').style.display='none';
  mtMarkMode();mtHint();
}
function mtHint(){
  if(mtBusy)return;
  const nk=mtMode==='all'?mtKeys().length:(mtMode==='pick'?mtKeyChosen().length:1);
  const el=document.getElementById('mt-tbody');
  if(el&&!document.getElementById('mt-summary').innerHTML)el.innerHTML='<tr><td colspan=7 style="text-align:center;padding:30px;color:#9ca3af;">Mode: <b>'+(mtMode==='all'?'all keys':(mtMode==='pick'?'selected keys':'one free key'))+'</b> - about '+(mtModelCount()*nk)+' real request(s). Press <b>▶ Start test</b> to run. Nothing is sent before that.</td></tr>';
}
function mtMarkMode(){
  const on='background:#3b82f6;border-color:#3b82f6;color:#fff;';
  [['mt-one-btn','one'],['mt-all-btn','all'],['mt-pick-btn','pick']].forEach(x=>{
    const b=document.getElementById(x[0]);if(!b)return;
    b.style.cssText=(mtMode===x[1]?on:'')+'padding:5px 12px;';
    b.disabled=mtBusy;
  });
  const sb=document.getElementById('mt-start-btn');if(sb)sb.disabled=mtBusy;
  mtKeyCount();
}
function mtModelCount(){return mtCtx.all?(window._mtNames||[]).length:mtCtx.names.length;}
function mtRerun(mode){
  if(mtBusy)return;
  let keys=null,allKeys=false;
  if(mode==='all')allKeys=true;
  else if(mode==='pick'){keys=mtKeyChosen();if(!keys.length)return;}
  const nk=allKeys?mtKeys().length:(keys?keys.length:1);
  const combos=mtModelCount()*nk;
  const _tk=mtCtxTokens();
  if(_tk&&combos>3&&!confirm('Each of the '+combos+' requests carries about '+_tk.toLocaleString()+' tokens. That is a lot of quota. Continue?'))return;
  if((combos>1&&mode!=='one'||combos>40)&&!confirm('About '+combos+' real requests to Google ('+mtModelCount()+' models x '+nk+' keys). It can take a few minutes. Continue?'))return;
  mtRun(mtCtx.names,mtCtx.all,keys,allKeys);
}
let penCur='',penSel=0;
function penClose(){document.getElementById('pen-modal').style.display='none';}
function penOpen(mn){penCur=mn;penSel=0;document.getElementById('pen-modal').style.display='block';penRender();}
function penPick(i){penSel=i;penRender();}
function penRender(){
  const L=(window._penData||{})[penCur]||[];
  document.getElementById('pen-title').textContent='🔒 '+penCur+' - '+L.length+' penalized key(s)';
  document.getElementById('pen-keys').innerHTML=L.map((x,i)=>'<button class="btn-s" style="'+(i===penSel?'background:#b91c1c;border-color:#f87171;color:#fff;':'')+'font-family:monospace;" onclick="penPick('+i+')">'+esc(x.key)+'</button>').join('')||'<span style="color:#6b7280;">None - all keys are free now</span>';
  const x=L[penSel];
  document.getElementById('pen-detail').innerHTML=x?(
    '<div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:8px;font-size:.9em;">'+
    '<span><b style="color:#fbbf24;">Key</b> <span style="font-family:monospace;">'+esc(x.key)+'</span></span>'+
    '<span><b style="color:#fbbf24;">Reason</b> '+esc(x.reason)+'</span>'+
    '<span><b style="color:#fbbf24;">Unlocks in</b> '+fmtLeft(Math.round((x.unlock_min||0)*60))+'</span>'+
    (x.status?'<span><b style="color:#fbbf24;">HTTP</b> '+esc(String(x.status))+'</span>':'')+
    (x.when?'<span><b style="color:#fbbf24;">Seen</b> '+esc(x.when)+'</span>':'')+'</div>'+
    '<pre style="background:#0b0b18;border:1px solid #374151;border-radius:8px;padding:12px;color:#fca5a5;white-space:pre-wrap;word-break:break-word;max-height:50vh;overflow:auto;font-size:.82em;margin:0;">'+esc(x.error)+'</pre>'):'';
}
function mtOpen(names,all){
  // Opens the model-test panel ONLY. Nothing is sent to Google until the user presses a start button inside the panel.
  if(mtBusy)return;
  if(!all&&!(names&&names.length))return;
  mtCtx={names:(names||[]).slice(),all:!!all};
  mtMode='one';
  document.getElementById('mt-modal').style.display='block';
  document.getElementById('mt-keypick').style.display='none';
  const what=all?'all models':(names.length===1?names[0]:names.length+' selected models');
  document.getElementById('mt-title').textContent='🧪 Model test - '+what;
  document.getElementById('mt-summary').innerHTML='';
  document.getElementById('mt-bytype').textContent='';
  document.getElementById('mt-tbody').innerHTML='';
  mtMarkMode();mtHint();
}
function mtStart(){
  if(mtBusy)return;
  if(mtMode==='pick'&&!mtKeyChosen().length){document.getElementById('mt-keypick').style.display='block';mtKeyRender();return;}
  mtRerun(mtMode);
}
async function mtRun(names,all,keys,allKeys){
  if(!all&&!names.length){return;}
  mtCtx={names:names.slice(),all:!!all};
  const multi=!!(allKeys||(keys&&keys.length));
  mtMode=allKeys?'all':(multi?'pick':'one');
  mtBusy=true;mtMarkMode();
  if(mtMode!=='pick')document.getElementById('mt-keypick').style.display='none';
  document.getElementById('mt-modal').style.display='block';
  const what=all?'all models':(names.length===1?names[0]:names.length+' selected models');
  const where=(allKeys?' on ALL keys':(multi?' on '+keys.length+' selected key(s)':' on one free key'))+(mtCtxTokens()?' · context ~'+mtCtxTokens().toLocaleString()+' tokens':'');
  document.getElementById('mt-title').textContent='🧪 Model test - '+what+where;
  document.getElementById('mt-summary').innerHTML='';
  document.getElementById('mt-bytype').textContent='';
  document.getElementById('mt-tbody').innerHTML='<tr><td colspan=7 style="text-align:center;padding:30px;color:#a78bfa;">⏳ Testing... '+(multi?'one real request per model and key (can take a few minutes)':'one real request per model on a free key (up to a minute for slow models)')+'</td></tr>';
  try{
    const d=await mtCall(names,all,keys,allKeys);
    mtRender(d);
  }catch(e){
    document.getElementById('mt-tbody').innerHTML='<tr><td colspan=7 style="text-align:center;padding:20px;color:#f87171;">❌ '+esc(e.message)+'</td></tr>';
  }
  mtBusy=false;mtMarkMode();
}
function mtRender(d){
  const rs=d.results||[];
  document.getElementById('mt-summary').innerHTML=
    '<div style="background:rgba(74,222,128,.15);border:1px solid #4ade80;border-radius:8px;padding:8px 16px;color:#4ade80;font-weight:bold;">✅ Working: '+(d.ok||0)+'</div>'+
    '<div style="background:rgba(248,113,113,.15);border:1px solid #f87171;border-radius:8px;padding:8px 16px;color:#f87171;font-weight:bold;">❌ Not working: '+(d.failed||0)+'</div>'+
    (d.untested?'<div style="background:rgba(156,163,175,.1);border:1px solid #4b5563;border-radius:8px;padding:8px 16px;color:#9ca3af;">➖ Not testable here: '+d.untested+'</div>':'')+
    '<div style="background:rgba(156,163,175,.1);border:1px solid #4b5563;border-radius:8px;padding:8px 16px;color:#9ca3af;">📊 Total: '+(d.total||0)+'</div>';
  if(d.multi){
    const per={},order=[];
    rs.forEach(r=>{if(r.ok===null)return;if(!per[r.model]){per[r.model]={ok:0,n:0};order.push(r.model);}per[r.model].n++;if(r.ok===true)per[r.model].ok++;});
    document.getElementById('mt-bytype').innerHTML=order.length?('Per model: '+order.map(m=>{const p=per[m];const c=p.ok===p.n?'#4ade80':(p.ok===0?'#f87171':'#fbbf24');return '<span style="display:inline-block;margin:2px 6px 2px 0;padding:2px 9px;border:1px solid '+c+';border-radius:999px;color:'+c+';font-size:.9em;"><span style="font-family:monospace;">'+esc(m)+'</span> '+p.ok+'/'+p.n+' keys</span>';}).join('')):'';
  }else{
    const by={};
    rs.filter(r=>r.ok===true).forEach(r=>{(by[r.type]=by[r.type]||[]).push(r.model);});
    document.getElementById('mt-bytype').innerHTML=Object.keys(by).length?('Working by type: '+Object.keys(by).map(t=>'<b>'+esc(t)+'</b> ('+by[t].length+')').join(' · ')):'';
  }
  let h='';
  rs.forEach(r=>{
    const st=r.ok===true?['✅ works','#4ade80','rgba(74,222,128,.05)']:(r.ok===null?['➖ not tested','#9ca3af','rgba(156,163,175,.05)']:((r.status===429||r.status===403)?['⚠️ '+r.status+' limited','#fbbf24','rgba(251,191,36,.05)']:['❌ '+(r.status||'error'),'#f87171','rgba(248,113,113,.05)']));
    const tags=(r.in_pool?'':' <span style="color:#fbbf24;font-size:.75em;" title="not added to the router pool yet">not in pool</span>')+(r.blocked_left>0?' <span style="color:#f87171;font-size:.75em;">⛔ blocked</span>':'');
    h+='<tr style="background:'+st[2]+';border-bottom:1px solid #2d2d2d;">'+
      '<td style="padding:9px;font-family:monospace;color:#c4b5fd;font-size:.85em;">'+esc(r.model)+tags+'</td>'+
      '<td style="padding:9px;font-weight:bold;color:'+st[1]+';white-space:nowrap;">'+st[0]+'</td>'+
      '<td style="padding:9px;color:'+mtKindColor(r.kind)+';font-size:.85em;">'+esc(r.type||'')+'</td>'+
      '<td style="padding:9px;color:#e5e7eb;font-size:.85em;">'+esc((r.outputs||[]).join(' + ')||'-')+'</td>'+
      '<td style="padding:9px;font-family:monospace;color:#93c5fd;font-size:.8em;">'+esc(r.key||'')+'</td>'+
      '<td style="padding:9px;text-align:right;color:#6b7280;font-size:.8em;">'+(r.ms||'')+'</td>'+
      '<td style="padding:9px;font-size:.82em;max-width:340px;word-break:break-word;color:'+(r.ok===true?'#e5e7eb':'#fca5a5')+';">'+esc(r.response||'')+'</td></tr>';
  });
  document.getElementById('mt-tbody').innerHTML=h||'<tr><td colspan=7 style="text-align:center;color:#6b7280;padding:20px;">No results</td></tr>';
}
async function mdlTest(){
  const name=document.getElementById('mdl-name').value.trim();
  const out=document.getElementById('mdl-test-out'),btn=document.getElementById('mdl-test-btn');
  if(!name){out.innerHTML='<span style="color:#f87171;">Pick or type a model name first</span>';return;}
  out.innerHTML='<span style="color:#a78bfa;">⏳ Testing '+esc(name)+'...</span>';btn.disabled=true;
  try{
    const d=await mtCall([name],false);
    const r=(d.results||[])[0];
    if(!r){out.textContent='No result';}
    else{
      const c=r.ok===true?'#4ade80':(r.ok===null?'#9ca3af':'#f87171');
      out.innerHTML='<b style="color:'+c+';">'+(r.ok===true?'✅ Works':(r.ok===null?'➖ Not testable here':'❌ Not working ('+(r.status||'error')+')'))+'</b>'+
        ' · type: <b style="color:'+mtKindColor(r.kind)+';">'+esc(r.type)+'</b>'+((r.outputs||[]).length?' · output: '+esc(r.outputs.join(' + ')):'')+(r.ms?' · '+r.ms+'ms':'')+
        '<div style="color:#9ca3af;margin-top:3px;">'+esc(r.response||'')+'</div>';
    }
  }catch(e){out.innerHTML='<span style="color:#f87171;">❌ '+esc(e.message)+'</span>';}
  btn.disabled=false;
}

function ptShow(d,big){
  let m=document.getElementById('pt-modal');
  if(!m){m=document.createElement('div');m.id='pt-modal';
    m.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.8);z-index:9999;overflow:auto;padding:20px;';
    document.body.appendChild(m);}
  const rs=d.results||[];
  const per={},order=[];
  rs.forEach(r=>{if(!per[r.model]){per[r.model]={ok:0,n:0};order.push(r.model);}per[r.model].n++;if(r.ok)per[r.model].ok++;});
  let h='<div style="max-width:1200px;margin:0 auto;background:#18181b;border:1px solid #3f3f46;border-radius:12px;padding:16px;color:#e5e7eb;">'+
    '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;"><h2 style="margin:0;font-size:1.15em;">🧪 Locked keys test ('+(big?'~'+d.tokens+' tokens context':'normal context')+')</h2>'+
    '<button class="btn-s" onclick="document.getElementById(&quot;pt-modal&quot;).style.display=&quot;none&quot;">✕ Close</button></div>'+
    '<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px;">'+
    '<span style="border:1px solid #4ade80;color:#4ade80;border-radius:8px;padding:6px 12px;font-weight:bold;">🔓 Unlocked / works: '+(d.ok||0)+'</span>'+
    '<span style="border:1px solid #f87171;color:#f87171;border-radius:8px;padding:6px 12px;font-weight:bold;">🔒 Still failing: '+(d.failed||0)+'</span>'+
    '<span style="border:1px solid #4b5563;color:#9ca3af;border-radius:8px;padding:6px 12px;">📊 Total shown: '+rs.length+'</span></div>'+
    (d.capped?'<div style="color:#fbbf24;margin-bottom:8px;">⚠️ '+d.total_locked+' locked pairs exist, only the first '+rs.length+' were tested (PROBE_MAX_COMBOS limit).</div>':'')+
    '<div style="margin-bottom:10px;">Per model: '+order.map(n=>{const p=per[n];const c=p.ok===p.n?'#4ade80':(p.ok===0?'#f87171':'#fbbf24');return '<span style="display:inline-block;margin:2px 6px 2px 0;padding:2px 9px;border:1px solid '+c+';border-radius:999px;color:'+c+';font-size:.9em;"><span style="font-family:monospace;">'+esc(n)+'</span> '+p.ok+'/'+p.n+' keys</span>';}).join('')+'</div>'+
    '<table style="width:100%;border-collapse:collapse;font-size:.85em;"><thead><tr style="text-align:left;color:#9ca3af;border-bottom:1px solid #3f3f46;"><th style="padding:6px;">Model</th><th style="padding:6px;">Key</th><th style="padding:6px;">Result</th><th style="padding:6px;">ms</th><th style="padding:6px;">Full answer / error from Google</th></tr></thead><tbody>';
  rs.forEach(r=>{
    const c=r.ok?'#4ade80':'#f87171';
    h+='<tr style="border-bottom:1px solid #2d2d2d;vertical-align:top;background:'+(r.ok?'rgba(74,222,128,.05)':'rgba(248,113,113,.05)')+';">'+
      '<td style="padding:6px;font-family:monospace;color:#c4b5fd;">'+esc(r.model)+'</td>'+
      '<td style="padding:6px;font-family:monospace;color:#93c5fd;">'+esc(r.key)+'</td>'+
      '<td style="padding:6px;font-weight:bold;color:'+c+';white-space:nowrap;">'+(r.ok?'✅ 200 unlocked':'❌ '+(r.status||'error'))+'</td>'+
      '<td style="padding:6px;color:#6b7280;">'+(r.ms||'')+'</td>'+
      '<td style="padding:6px;"><pre style="margin:0;white-space:pre-wrap;word-break:break-word;font-family:monospace;font-size:.95em;color:'+(r.ok?'#e5e7eb':'#fca5a5')+';">'+esc(r.response||'')+'</pre></td></tr>';
  });
  h+='</tbody></table></div>';
  m.innerHTML=h;m.style.display='block';
}
async function testPenalized(ctx){
  const noteEl=document.getElementById('log-note');
  const big=ctx==='large';
  if(big&&!confirm('Send about 100k tokens of context to EVERY daily-locked key? This can take a few minutes and uses many tokens.'))return;
  if(noteEl)noteEl.textContent='⏳ Testing daily-locked keys only ('+(big?'100k context':'normal context')+')...';
  const opts={method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify({context:ctx})};
  try{
    let r=await fetch('/router/test_penalized',opts);
    if(r.status===404){r=await fetch('test_penalized',opts);}
    if(!r.ok)throw new Error('HTTP '+r.status);
    const d=await r.json();
    if(!d.total){if(noteEl)noteEl.textContent='✅ '+(d.message||'No daily-locked key to test.');return;}
    const bad={};
    (d.results||[]).forEach(x=>{if(!x.ok){bad[x.status]=(bad[x.status]||0)+1;}});
    const badTxt=Object.entries(bad).map(([s,n])=>n+'x HTTP '+s).join(', ');
    ptShow(d,big);
    if(noteEl)noteEl.textContent='🧪 Tested '+d.total+' locked key/model pair(s): 🔓 '+d.unlocked+' unlocked'+(d.failed?' · 🔒 '+d.failed+' still locked ('+badTxt+')':'');
    lastSig='';await fetchData(true);
  }catch(e){if(noteEl)noteEl.textContent='❌ Test failed: '+e.message;}
}
async function releaseDaily(keyFilter='', modelFilter=''){
  const payload={};
  if(keyFilter)payload.key=keyFilter;
  if(modelFilter)payload.model=modelFilter;
  const noteEl=document.getElementById('log-note');
  if(noteEl)noteEl.textContent='⏳ Releasing daily lock...';
  try{
    let r=await fetch('/router/release_daily',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    if(r.status===404){
      r=await fetch('release_daily',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    }
    if(!r.ok)throw new Error('HTTP '+r.status);
    const d=await r.json();
    if(noteEl)noteEl.textContent='🔓 Released '+d.released+' lock'+(d.released===1?'':'s')+(d.items&&d.items.length?' ('+d.items.join(', ')+')':'');
    lastSig='';await fetchData(true);
  }catch(e){alert('Release failed: '+e.message);}
}
function updateUI(data){
  const m=data.metrics;
  window._mtNames=(data.models||[]).map(x=>x.name);
  window._lastInfo=data.last_models||{custom:false,order:[],effective:[]};
  window._pools=((data.model_pools||{}).pools)||[];
  const rmMode=(data.routing_mode||{}).mode||'default';
  const wsOn=!!(data.routing_mode||{}).wait_soonest;
  const cxc=(data.routing_mode||{}).compress||{};
  const cxMode=cxc.mode||'off';
  const cxTh=parseInt(cxc.threshold,10)||60000;
  const cxFb=cxc.fallback!==false;
  const cxSel=String(cxc.model||'').split(',').map(x=>x.trim()).filter(Boolean);
  const wsMax=parseInt((data.routing_mode||{}).wait_max,10)||40;
  const hdSecs=parseInt((data.routing_mode||{}).hd503_secs,10)||240;
  const hdMin=Math.round(hdSecs/6)/10;
  const hdDef=(hdSecs===240);
  const toSecs=parseInt((data.routing_mode||{}).timeout_secs,10)||120;
  const toEnv=parseInt((data.routing_mode||{}).timeout_env_default,10)||120;
  const toDef=!((data.routing_mode||{}).timeout_custom);
  window._defTimeout=toSecs;
  const reaDef=(data.routing_mode||{}).reasoning||'';
  let penHtml='';
  const penData=data.penalized_keys||{};
  const penEntries=Object.entries(penData);
  if(penEntries.length>0){
    penHtml+=`<div style="width:100%;margin-bottom:6px;"><button class="btn-s" style="background:#dc2626;border-color:#ef4444;color:#fff;font-weight:bold;padding:5px 12px;font-size:.85em;" onclick="releaseDaily('','')">🔓 Release All Daily Locks (${penEntries.length})</button> <button class="btn-s" style="background:#1d4ed8;border-color:#60a5fa;color:#fff;font-weight:bold;padding:5px 12px;font-size:.85em;" onclick="testPenalized('normal')" title="Calls ONLY the locked keys with a tiny question. A 200 unlocks that key. Healthy keys are not touched.">🧪 Test locked keys (normal)</button> <button class="btn-s" style="background:#6d28d9;border-color:#a78bfa;color:#fff;font-weight:bold;padding:5px 12px;font-size:.85em;" onclick="testPenalized('large')" title="Same, but each locked key gets about 100k tokens of context first (uses more tokens).">🧪 Test locked keys (100k context)</button></div>`;
    for(const[kv,mins] of penEntries){
      const pipe=kv.lastIndexOf('|');
      const keyPart=pipe>=0?kv.slice(0,pipe):kv;
      const modelPart=pipe>=0?kv.slice(pipe+1):'';
      const last5=keyPart.slice(-5);
      penHtml+=`<span class="tag" style="display:inline-flex;align-items:center;gap:6px;background:rgba(248,113,113,.18);color:#fca5a5;border-color:#f87171;padding:3px 8px;" title="Click Release to unlock ...${esc(last5)} | ${esc(modelPart)}">...${esc(last5)} | ${esc(modelPart)} (${mins}m) <button class="btn-s" style="background:#b91c1c;border-color:#f87171;color:#fff;padding:1px 6px;font-size:.75em;font-weight:bold;" onclick="releaseDaily('${esc(last5)}','${esc(modelPart)}')">🔓 Release</button></span>`;
    }
  }else{
    penHtml=`<span style="color:#4ade80;">All Clear ✅</span> <button class="btn-s" style="background:#27272a;border-color:#52525b;padding:2px 8px;font-size:.75em;margin-left:6px;" onclick="releaseDaily('','')" title="Force-reset all daily RPD counters, cooldowns, and locks">🔓 Reset Locks</button>`;
  }
  let cdHtml='';
  if(Object.keys(data.rpm_cooldowns||{}).length>0){
    for(const[k,v]of Object.entries(data.rpm_cooldowns))
      cdHtml+=`<span class="tag" style="background:rgba(251,191,36,.2);color:#fbbf24;border-color:#fbbf24;">${k} (${v}s)</span>`;
    cdHtml+=` <button class="btn-s" style="background:#78350f;border-color:#fbbf24;color:#fde68a;padding:2px 8px;font-size:.75em;" onclick="releaseDaily('','')">🔓 Clear Cooldowns</button>`;
  }else cdHtml='<span style="color:#4ade80;">None</span>';
  let keysHtml = '';
  if (data.key_list) {
    data.key_list.forEach(k => {
        keysHtml += `<span class="tag" style="background:#2d1b69;border:1px solid #4c1d95;cursor:pointer;" onclick="testAllKeys('${k}')" title="Test all models on this key">${k} 🧪</span>`;
    });
  }
  // Models table: numbered, fixed column order, the same buttons in the same place on every row
  const mki = data.model_key_info || {};
  const lastEff = ((data.last_models || {}).effective || []);
  const lastIdxOf = n => lastEff.findIndex(x => x.toLowerCase() === n.toLowerCase());
  const ordered = (data.models || []).map((m, i) => ({m: m, i: i, lp: lastIdxOf(m.name)}));
  ordered.sort((a, b) => { const al = a.lp >= 0, bl = b.lp >= 0; if (al !== bl) return al ? 1 : -1; if (al && bl) return a.lp - b.lp; return a.i - b.i; });
  const umToday = ((data.usage || {}).models) || {};
  let modelsHtml = '';
  ordered.forEach((o, pos) => {
    const model = o.m, mn = model.name;
    const info = mki[mn] || {available: '?', penalized_last5: [], blocked_left: 0};
    const total = data.active_keys || 0;
    const penCount = info.penalized_last5.length;
    const avail = info.available;
    const blockedLeft = info.blocked_left || 0;
    const countColor = blockedLeft > 0 ? '#f87171' : (penCount > 0 ? '#fbbf24' : '#4ade80');
    const penTip = penCount > 0 ? info.penalized_last5.map(k=>'...'+k).join(', ') : 'none';
    const em = esc(mn);
    const cfgInfo = (data.model_cfg || {})[mn] || {saved: false, in_env: false};
    const lastPos = o.lp;
    const editBtn = `<button class="btn-s" style="background:#1e3a5f;border-color:#3b82f6;" data-m="${em}" data-rpm="${model.rpm}" data-rpd="${model.rpd}" data-tpm="${model.tpm||250000}" data-to="${model.timeout||''}" data-re="${model.reasoning||''}" data-s="${cfgInfo.saved?1:0}" data-e="${cfgInfo.in_env?1:0}" onclick="event.stopPropagation();openModelForm(this.dataset.m,this.dataset.rpm,this.dataset.rpd,this.dataset.s==='1',this.dataset.e==='1',this.dataset.tpm,this.dataset.to,this.dataset.re)" title="Change RPM / RPD / TPM / timeout / thinking level of ${em}">✏️ Limits</button>`;
    const testBtn = `<button class="btn-s" style="background:#2d1b69;border-color:#4c1d95;" data-m="${em}" onclick="event.stopPropagation();mtOpen([this.dataset.m],false)" title="Test ${em} - then choose: one key / all keys / select keys">🧪 Test</button>`;
    const lastBtn = lastPos >= 0
      ? `<button class="btn-s" style="background:#78350f;border-color:#fbbf24;color:#fde68a;" data-m="${em}" onclick="event.stopPropagation();lastToggle(this.dataset.m)" title="Make ${em} a normal model again">⬆ Normal</button>`
      : `<button class="btn-s" style="background:#1f2937;border-color:#fbbf24;color:#fde68a;" data-m="${em}" onclick="event.stopPropagation();lastToggle(this.dataset.m)" title="Use ${em} only after every other model">⬇ Last</button>`;
    const blockBtn = blockedLeft > 0
      ? `<button class="btn-s" style="background:#14532d;border-color:#4ade80;color:#dcfce7;font-weight:bold;" data-m="${em}" onclick="event.stopPropagation();unblockModel(this.dataset.m)" title="Lift the block now">✅ Unblock</button>`
      : `<button class="btn-s" style="background:#7f1d1d;border-color:#f87171;color:#fee2e2;font-weight:bold;" data-m="${em}" onclick="event.stopPropagation();openBlock(this.dataset.m)" title="Block ${em} on all keys for a custom time">⛔ Block</button>`;
    const releaseModelBtn = penCount > 0
      ? `<button class="btn-s" style="background:#b91c1c;border-color:#f87171;color:#fff;font-weight:bold;" data-m="${em}" onclick="event.stopPropagation();releaseDaily('',this.dataset.m)" title="Release all ${penCount} locked key(s) for ${em}">🔓 Release (${penCount})</button>`
      : '';
    const tags = (model.reasoning ? ` <span style="color:#7dd3fc;font-size:.75em;font-weight:bold;" title="this model has its own thinking level (default: ${reaDef||'model decides'})">&#129504; ${model.reasoning}</span>` : '')
      + (model.timeout ? ` <span style="color:#fbbf24;font-size:.75em;font-weight:bold;" title="this model has its own timeout (default is ${toSecs} s)">⏱ ${model.timeout}s</span>` : '')
      + (cfgInfo.saved ? ' <span style="color:#a78bfa;font-size:.72em;" title="saved in the database - survives restarts">💾 saved</span>' : '')
      + (lastPos >= 0 ? ` <span style="color:#fbbf24;font-size:.75em;font-weight:bold;" title="used only after every other model (order #${lastPos+1})">⬇ last #${lastPos+1}</span>` : '')
      + (blockedLeft > 0 ? ` <span style="color:#f87171;font-weight:bold;font-size:.75em;">⛔ blocked ${fmtLeft(blockedLeft)}</span>` : '');
    window._penData = window._penData || {}; window._penData[mn] = info.pen || [];
    const keysAttr = penCount > 0 ? `style="cursor:pointer;text-decoration:underline dotted;" data-m="${em}" onclick="event.stopPropagation();penOpen(this.dataset.m)"` : '';
    const todayN = umToday[mn] ? umToday[mn].today : 0;
    const tpmU = (data.tpm_usage || {})[mn] || {limit: model.tpm || 250000, used: 0, keys: {}};
    const tpmLim = model.tpm || 250000, tpmKeys = Object.entries(tpmU.keys || {});
    const tpmFull = tpmKeys.filter(([, v]) => v >= tpmLim * 0.9).length;
    const tpmCol = tpmFull && tpmFull === tpmKeys.length ? '#f87171' : (tpmFull ? '#fbbf24' : (tpmU.used ? '#4ade80' : '#6b7280'));
    const tpmTip = 'Tokens sent in the last minute: ' + (tpmU.used || 0).toLocaleString() + ' (all keys). Limit ' + tpmLim.toLocaleString() + ' per key per minute. '
      + tpmKeys.map(([k, v]) => k + ': ' + v.toLocaleString()).join(' | ') + ' | sent since start: ' + (tpmU.total_sent || 0).toLocaleString();
    modelsHtml += `<tr style="${blockedLeft>0?'background:rgba(248,113,113,.06);':''}">
      <td class="mn">${pos+1}</td>
      <td><input type="checkbox" class="mt-chk" data-m="${em}" ${mtSel[mn]?'checked':''} onclick="event.stopPropagation()" onchange="mtToggle(this.dataset.m,this.checked)" title="tick to test several models together"></td>
      <td><span style="font-family:monospace;color:#c4b5fd;word-break:break-all;">${em}</span>${tags}</td>
      <td ${keysAttr} title="${avail}/${total} keys available${penCount>0?' | penalized: '+esc(penTip):''}"><b style="color:${countColor};">${avail}/${total}</b></td>
      <td style="color:#9ca3af;">${model.rpm}</td><td style="color:#9ca3af;">${model.rpd}</td>
      <td style="color:#9ca3af;white-space:nowrap;" title="${esc(tpmTip)}"><b style="color:${tpmCol};">${fmtTok(tpmU.used||0)}</b> <span style="font-size:.8em;">/ ${fmtTok(model.tpm||250000)}</span></td>
      <td style="color:#60a5fa;font-weight:bold;" title="requests today, all keys">${todayN}</td>
      <td><div class="macts">${editBtn}${testBtn}${lastBtn}${blockBtn}${releaseModelBtn}</div></td></tr>`;
  });
  window._keyList = data.key_list || [];
  let blkHtml = '';
  (data.model_blocks || []).forEach(b => {
    blkHtml += `<span class="tag" style="display:inline-flex;align-items:center;gap:6px;background:rgba(248,113,113,.15);color:#fca5a5;border-color:#f87171;padding:3px 8px;" title="until ${esc(b.until_ist)}">⛔ ${esc(b.model)} · ${fmtLeft(b.seconds_left)} left (${esc(b.until_ist)})${b.reason?' · '+esc(b.reason):''} <button class="btn-s" style="background:#14532d;border-color:#4ade80;color:#dcfce7;padding:1px 6px;font-size:.75em;" data-m="${esc(b.model)}" onclick="unblockModel(this.dataset.m)">✅ Unblock</button></span>`;
  });
  blkHtml = blkHtml ? blkHtml + ` <button class="btn-s" style="padding:2px 8px;font-size:.75em;" onclick="unblockModel('*')">Unblock all</button>` : '<span style="color:#4ade80;">No model is blocked</span>';
  let usageHtml = '';
  const um = (data.usage || {}).models || {};
  (data.models || []).forEach(model => {
    const u = um[model.name]; if (!u) return;
    const rpd = model.rpd || 1, tpmLim = model.tpm || 250000;
    const rowsH = u.rows.map(r => {
      const pct = Math.min(100, Math.round(r.today * 100 / rpd));
      const tk = ((((data.tpm_usage || {})[model.name] || {}).keys) || {})[r.key] || 0;
      const tkPct = Math.min(100, Math.round(tk * 100 / tpmLim));
      const col = r.today >= rpd ? '#f87171' : (r.today >= rpd * 0.7 ? '#fbbf24' : '#4ade80');
      return `<tr><td style="padding:3px 8px;font-family:monospace;color:#93c5fd;">${esc(r.key)}</td>
        <td style="padding:3px 8px;min-width:170px;"><div style="display:flex;align-items:center;gap:8px;"><b style="color:${r.today?col:'#6b7280'};min-width:34px;">${r.today}</b><div style="flex:1;height:6px;background:#27272a;border-radius:3px;"><div style="width:${pct}%;height:6px;background:${col};border-radius:3px;"></div></div><span style="color:#6b7280;font-size:.8em;">/ ${rpd}</span></div></td>
        <td style="padding:3px 8px;color:${r.yesterday?'#e5e7eb':'#6b7280'};">${r.yesterday}</td>
        <td style="padding:3px 8px;min-width:150px;"><div style="display:flex;align-items:center;gap:8px;"><b style="color:${tk>=tpmLim?'#f87171':(tk>=tpmLim*0.7?'#fbbf24':(tk?'#4ade80':'#6b7280'))};min-width:42px;">${fmtTok(tk)}</b><div style="flex:1;height:6px;background:#27272a;border-radius:3px;"><div style="width:${tkPct}%;height:6px;background:${tk>=tpmLim?'#f87171':(tk>=tpmLim*0.7?'#fbbf24':'#4ade80')};border-radius:3px;"></div></div><span style="color:#6b7280;font-size:.8em;">/ ${fmtTok(tpmLim)}</span></div></td></tr>`;
    }).join('');
    usageHtml += `<details data-m="${esc(model.name)}" ${usageOpen[model.name]?'open':''} ontoggle="usageOpen[this.dataset.m]=this.open" style="background:#1a1a2e;border:1px solid #4c1d95;border-radius:6px;padding:6px 10px;margin-bottom:6px;">
      <summary style="cursor:pointer;display:flex;gap:14px;flex-wrap:wrap;align-items:center;"><span style="font-family:monospace;color:#c4b5fd;">${esc(model.name)}</span>
        <span>today <b style="color:#60a5fa;">${u.today}</b></span><span style="color:#9ca3af;">yesterday ${u.yesterday}</span><span style="color:#6b7280;font-size:.8em;">limit ${rpd}/key/day · ${fmtTok(tpmLim)} tokens/key/min</span></summary>
      <div style="overflow-x:auto;margin-top:6px;"><table style="border-collapse:collapse;font-size:.9em;"><thead><tr style="color:#9ca3af;text-align:left;"><th style="padding:3px 8px;">Key</th><th style="padding:3px 8px;">Today</th><th style="padding:3px 8px;">Yesterday</th><th style="padding:3px 8px;" title="tokens sent in the last minute / TPM limit">Tokens / min</th></tr></thead><tbody>${rowsH}</tbody></table></div>
    </details>`;
  });
  if (!usageHtml) usageHtml = '<span style="color:#6b7280;">No models.</span>';
  const nPen = penEntries.length, nCd = Object.keys(data.rpm_cooldowns || {}).length;
  const nBlk = (data.model_blocks || []).length, nLast = lastEff.length;
  const usTodayAll = Object.values(um).reduce((t, u) => t + (u.today || 0), 0);
  const usYdayAll = Object.values(um).reduce((t, u) => t + (u.yesterday || 0), 0);
  const chev = '<span class="chev">▶</span>';
  document.getElementById('status-panel').innerHTML=`
    <details class="cardx" ${cardOpen.keys?'open':''} ontoggle="cardToggle('keys',this.open)">
      <summary>${chev}<span>🔑 Active Keys</span><b style="color:#60a5fa;font-size:1.25em;">${data.active_keys}</b>
        <span class="sum-info">${nPen?'🔒 '+nPen+' daily-locked':'✅ no daily locks'} · ${nCd?'⏱ '+nCd+' cooling down':'no cooldowns'}</span></summary>
      <div class="cbody">
        <div style="display:flex;flex-wrap:wrap;gap:5px;">${keysHtml}</div>
        <div class="sub flex-col" style="margin-top:8px;">Daily penalized:<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:5px;">${penHtml}</div></div>
        <div class="sub flex-col" style="margin-top:8px;">RPM cooldowns:<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:5px;">${cdHtml}</div></div>
      </div>
    </details>
    <details class="cardx" ${cardOpen.models?'open':''} ontoggle="cardToggle('models',this.open)">
      <summary>${chev}<span>📦 Models</span><b style="color:#c4b5fd;font-size:1.25em;">${(data.models||[]).length}</b>
        <span class="sum-info">${nBlk?'⛔ '+nBlk+' blocked · ':''}${nLast?'⬇ '+nLast+' last · ':''}ticked: ${mtCount()}</span></summary>
      <div class="cbody">
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">
          <button class="btn-s" onclick="mtSelectAll(true)" title="tick every model">☑ All</button>
          <button class="btn-s" onclick="mtSelectAll(false)" title="untick every model">☐ None</button>
          <button class="btn-s" id="mt-sel-btn" style="background:#2d1b69;border-color:#4c1d95;font-weight:bold;opacity:${mtCount()?1:.5};" ${mtCount()?'':'disabled'} onclick="mtOpen(mtChosen(),false)" title="test only the ticked models">🧪 Test selected (${mtCount()})</button>
          <button class="btn-s" style="background:#7c3aed;border-color:#a78bfa;color:#fff;font-weight:bold;" onclick="mtOpen([],true)" title="test every model once">🧪 Test all models</button>
          <span style="flex:1;"></span>
          <span style="display:inline-flex;border:1px solid #4b5563;border-radius:6px;overflow:hidden;">
            <button class="btn-s" style="border:0;border-radius:0;font-weight:bold;color:#fff;background:${rmMode==='default'?'#166534':'#111827'};" onclick="rmodeSet('default')" title="Default: every key of a model one by one, then the next model, ... after the last model start again with the first">${rmMode==='default'?'✅ ':''}🔄 Default</button>
            <button class="btn-s" style="border:0;border-radius:0;border-left:1px solid #4b5563;font-weight:bold;color:#fff;background:${rmMode==='drain'?'#166534':'#111827'};" onclick="rmodeSet('drain')" title="Use the first model (all keys one by one) until every key hits its daily limit / error, then the next model the same way">${rmMode==='drain'?'✅ ':''}⛽ First model until exhausted</button>
          </span>
          <span style="display:inline-flex;align-items:center;gap:4px;border:1px solid ${wsOn?'#4ade80':'#4b5563'};border-radius:6px;padding:0 0 0 0;overflow:hidden;" title="OFF (default): a request goes once to every free key x model; if all fail, the user gets an error at once. ON: when nothing is free, the slot that frees up soonest is used - but only if it frees up within the seconds shown; otherwise the user gets a clear error.">
            <button class="btn-s" style="border:0;border-radius:0;font-weight:bold;color:#fff;background:${wsOn?'#166534':'#111827'};" onclick="rwaitSet(${wsOn?'false':'true'})">${wsOn?'✅ ':''}⏳ Wait for soonest free key: ${wsOn?'ON':'OFF'}</button>
            <span style="color:#9ca3af;font-size:.8em;">max</span>
            <input type="number" min="1" max="600" value="${wsMax}" style="width:52px;background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:4px;padding:3px 4px;" onchange="rwaitSet(null,this.value)">
            <span style="color:#9ca3af;font-size:.8em;margin-right:6px;">s</span>
          </span>
          <span style="display:inline-flex;align-items:center;gap:4px;border:1px solid ${hdDef?'#4b5563':'#fbbf24'};border-radius:6px;overflow:hidden;padding-left:6px;" title="Cooldown after Google answers 503 'high demand': that key+model pair is paused for this long (other keys keep using the model). Default 4 min. Applies to NEW cooldowns only.">
            <span style="color:#fbbf24;font-weight:bold;">🔥 503 high-demand cooldown</span>
            <input type="number" min="0.2" max="120" step="0.5" value="${hdMin}" style="width:56px;background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:4px;padding:3px 4px;" onchange="rhdSet(this.value)">
            <span style="color:#9ca3af;font-size:.8em;">min</span>
            <button class="btn-s" style="border:0;border-radius:0;" ${hdDef?'disabled':''} onclick="rhdSet(4)" title="back to the default (4 min)">↺ 4</button>
          </span>
          <span style="display:inline-flex;align-items:center;gap:4px;border:1px solid ${toDef?'#4b5563':'#fbbf24'};border-radius:6px;overflow:hidden;padding-left:6px;" title="Default timeout: how long Google may stay silent before a request is cut and the next key/model is tried. Used by every model that has no timeout of its own (set a model's own timeout with its ✏️ Limits button). Auto/round-robin requests are capped at ${data.routing_mode.pool_timeout||90} s unless the model has its own timeout. Saved - stays after a restart.">
            <span style="color:#fbbf24;font-weight:bold;">⏱ Default timeout</span>
            <input type="number" min="5" max="1800" step="1" value="${toSecs}" style="width:60px;background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:4px;padding:3px 4px;" onchange="rtoSet(this.value)">
            <span style="color:#9ca3af;font-size:.8em;">s</span>
            <button class="btn-s" style="border:0;border-radius:0;" ${toDef?'disabled':''} onclick="rtoSet('default')" title="back to the default (${toEnv} s)">↺ ${toEnv}</button>
          </span>
          <span style="display:inline-flex;align-items:center;gap:4px;border:1px solid ${reaDef?'#fbbf24':'#4b5563'};border-radius:6px;overflow:hidden;padding-left:6px;" title="Default Gemini thinking level (reasoning_effort) for every gemini model. Lower = the first words come sooner (thinking models are silent while they think). Only used when the client sends no level of its own; a model's own level (✏️ Limits) wins over this. Saved - stays after a restart.">
            <span style="color:#fbbf24;font-weight:bold;">&#129504; Thinking</span>
            <select style="background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:4px;padding:3px 4px;margin-right:6px;" onchange="rreaSet(this.value)">
              <option value="" ${reaDef===''?'selected':''}>model decides</option>
              ${['minimal','low','medium','high'].map(x=>`<option value="${x}" ${reaDef===x?'selected':''}>${x}</option>`).join('')}
            </select>
          </span>
          <span style="display:inline-flex;align-items:center;gap:4px;border:1px solid ${cxMode!=='off'?'#38bdf8':'#4b5563'};border-radius:6px;overflow:hidden;padding-left:6px;" title="Compress context: when a request is bigger than the limit, OLD tool outputs are shortened (Trim) or summarised by a cheap model of your pool (AI). System messages, the first user message, the newest messages and all tool calls stay untouched.">
            <span style="color:#7dd3fc;font-weight:bold;">🗜 Compress</span>
            <select style="background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:4px;padding:3px 4px;" onchange="rctxSet({mode:this.value})">
              <option value="off" ${cxMode==='off'?'selected':''}>Off</option>
              <option value="trim" ${cxMode==='trim'?'selected':''}>Trim (no AI)</option>
              <option value="ai" ${cxMode==='ai'?'selected':''}>AI summary</option>
            </select>
            <span style="color:#9ca3af;font-size:.8em;">above</span>
            <input type="number" min="5" max="900" value="${Math.round(cxTh/1000)}" style="width:52px;background:#111827;color:#e5e7eb;border:1px solid #4b5563;border-radius:4px;padding:3px 4px;" onchange="rctxSet({threshold:this.value*1000})">
            <span style="color:#9ca3af;font-size:.8em;">k tokens</span>
            <label style="display:inline-flex;align-items:center;gap:3px;margin-right:6px;font-size:.8em;color:${cxMode==='ai'?'#fde68a':'#6b7280'};cursor:pointer;" title="AI summary mode: ON = if the summary does not come, the old outputs are trimmed automatically. OFF = no trim, the request is sent as it is."><input type="checkbox" ${cxFb?'checked':''} onchange="rctxSet({fallback:this.checked})"> ↩ trim fallback</label>
          </span>
          <details style="position:relative;display:inline-block;" title="Models used for the AI summary (round robin). They are used even if blocked for auto. Nothing ticked = no AI summary (plain trim).">
            <summary class="btn-s" style="cursor:pointer;list-style:none;border:1px solid ${cxSel.length?'#38bdf8':'#4b5563'};border-radius:6px;padding:3px 8px;color:#7dd3fc;">🤖 Summary models: ${cxSel.length?cxSel.length+' (round robin)':'none (trim only)'}</summary>
            <div style="position:absolute;z-index:60;top:100%;left:0;min-width:260px;max-height:300px;overflow:auto;background:#111827;border:1px solid #38bdf8;border-radius:6px;padding:6px 8px;margin-top:2px;">
              ${(data.models||[]).map(x=>`<label style="display:flex;gap:6px;align-items:center;padding:2px 0;color:#e5e7eb;cursor:pointer;"><input type="checkbox" class="cx-m" value="${esc(x.name)}" ${cxSel.includes(x.name)?'checked':''} onchange="rctxModels()"> ${esc(x.name)}</label>`).join('')||'<span style="color:#6b7280">No models.</span>'}
              <div style="color:#9ca3af;font-size:.78em;margin-top:4px;">Only used in "AI summary" mode. Each summary call takes the next ticked model, also a blocked one. None ticked = no summary.</div>
            </div>
          </details>
          <button class="btn-s" style="background:#78350f;border-color:#fbbf24;color:#fde68a;font-weight:bold;" onclick="openLast()" title="choose which models are used only after every other model, and in which order">⬇ Last order</button>
          <button class="btn-s" style="background:#6d28d9;border-color:#a78bfa;color:#fff;font-weight:bold;" onclick="openModelForm()">➕ Add model</button>
        </div>
        <div style="overflow-x:auto;border:1px solid #2a2a2e;border-radius:6px;">
          <table class="mtbl"><thead><tr><th style="text-align:right;">#</th><th></th><th>Model</th><th title="keys that are still usable / all keys">Keys ok</th><th>RPM</th><th>RPD</th><th title="tokens per minute: sent in the last minute (all keys) / limit per key">TPM</th><th>Today</th><th style="text-align:right;">Actions</th></tr></thead>
          <tbody>${modelsHtml||'<tr><td colspan="8" style="text-align:center;color:#6b7280;padding:20px;">No models.</td></tr>'}</tbody></table>
        </div>
        <div class="sub flex-col" style="margin-top:10px;">Blocked models (all keys, for auto / round-robin only - a request that names the model still gets it):<div style="display:flex;flex-wrap:wrap;gap:5px;margin-top:5px;">${blkHtml}</div></div>
        <div class="sub" style="margin-top:8px;color:#6b7280;">Order: normal models first (as configured), then the ⬇ last models in their last order. 🧪 Test opens a window where you can test the model on one free key, on all keys, or on keys you select · ✏️ limits · ⬇ Last / ⬆ Normal · ⛔ Block / ✅ Unblock · 🔓 Release = free daily-locked keys.</div>
      </div>
    </details>
    <details class="cardx" ${cardOpen.pools?'open':''} ontoggle="cardToggle('pools',this.open)">
      <summary>${chev}<span>🧩 Custom models (lists)</span><b style="color:#67e8f9;font-size:1.25em;">${(window._pools||[]).length}</b>
        <span class="sum-info">own model names that round-robin only over their list · auto is unchanged</span></summary>
      <div class="cbody">
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">
          <button class="btn-s" style="background:#0e7490;border-color:#67e8f9;color:#fff;font-weight:bold;" onclick="poolOpen('')">➕ New custom model</button>
        </div>
        ${(window._pools||[]).map(p=>`<div style="background:#111827;border:1px solid #155e75;border-radius:6px;padding:8px 10px;margin-bottom:6px;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;"><b style="font-family:monospace;color:#67e8f9;font-size:1.05em;">${esc(p.name)}</b>
            <span class="sub">${p.usable.length}/${p.models.length} usable${p.blocked.length?' · ⛔ '+p.blocked.length+' blocked':''}${p.missing.length?' · ⚠ '+p.missing.length+' missing':''}</span>
            <span style="flex:1"></span>
            <button class="btn-s" data-n="${esc(p.name)}" onclick="poolCopy(this.dataset.n)" title="copy the model name">📋 Copy name</button>
            <button class="btn-s" data-n="${esc(p.name)}" onclick="poolOpen(this.dataset.n)">✏️ Edit</button></div>
          <div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:6px;">${p.models.map(n=>'<span class="tag" style="'+(p.blocked.includes(n)?'color:#f87171;border-color:#7f1d1d;':(p.missing.includes(n)?'color:#fbbf24;border-color:#78350f;':''))+'">'+esc(n)+'</span>').join('')}</div></div>`).join('')||'<div class="sub" style="color:#6b7280;">No custom model yet. Press ➕ New custom model, e.g. name <b>autolite</b> with all your lite models ticked; then use <b>autolite</b> as the model name in your client.</div>'}
        <div class="sub" style="margin-top:8px;color:#6b7280;">A request for a custom model uses only its ticked models (manual blocks do NOT apply to custom models - a model blocked for auto still works here). If none of them is usable the client gets an error - it never spills over to other models. Each custom model has its own round-robin, so 5 users at the same time get 5 different slots inside the list.</div>
      </div>
    </details>
    <details class="cardx" ${cardOpen.usage?'open':''} ontoggle="cardToggle('usage',this.open)">
      <summary>${chev}<span>📊 Requests per day (per key)</span>
        <span class="sum-info">today <b style="color:#60a5fa;">${usTodayAll}</b> · yesterday ${usYdayAll}</span></summary>
      <div class="cbody">
        <div class="sub" style="margin-bottom:8px;color:#9ca3af;">Today <b style="color:#e5e7eb;">${esc((data.usage||{}).today||'')}</b> and yesterday <b style="color:#e5e7eb;">${esc((data.usage||{}).yesterday||'')}</b> only - a new day starts at Google's reset (midnight Pacific = 13:30 IST) and older days are deleted. Counts confirmed successful requests (the same count used against RPD).</div>
        ${usageHtml}
      </div>
    </details>
    <div class="card"><h3>API Traffic</h3><div class="val">${m.total_incoming_requests}</div><div class="sub">Total Requests</div></div>
    <div class="card"><h3>Google API</h3><div class="val" style="color:#4ade80;">${m.successful_api_calls}</div>
      <div class="sub">RPM Hits: <span style="color:#fbbf24">${m.rpm_cooldowns_applied||0}</span> | Daily Hits: <span style="color:#f87171">${m.daily_limits_hit||0}</span> | Web fallback: <span style="color:#a78bfa">${m.webai_fallback_calls||0}</span></div></div>
    <div class="card"><h3>Results</h3><div class="val" style="color:#fbbf24;">${m.rate_limit_hits}</div>
      <div class="sub">Failed: <span style="color:#f87171">${m.failed_requests}</span></div></div>`;
  renderLogs(data);
}
function esc(s){return(s||'').toString().replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#039;');}
fetchData(true).then(schedule);
</script></body></html>"""
    return render_template_string(deploy_badge.inject(html))

# ─── Request snapshot + readable error reasons (shown on the dashboard) ──────
def _msg_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if not isinstance(p, dict):
                continue
            t = p.get("type")
            if t in ("text", "input_text", "output_text"):
                out.append(str(p.get("text", "")))
            elif t in ("image_url", "input_image", "file"):
                out.append("[image/file omitted]")
        return " ".join(out)
    return "" if content is None else str(content)

def _req_snapshot(raw: dict, path: str) -> str:
    """Human-readable summary of an incoming request for the dashboard log.
    Image/file data is never stored (only counted). API keys are never in the body."""
    try:
        msgs = raw.get("messages")
        if msgs is None and "input" in raw:
            inp = raw.get("input")
            msgs = [{"role": "user", "content": inp}] if isinstance(inp, str) else [m for m in (inp or []) if isinstance(m, dict)]
        msgs = [m for m in (msgs or []) if isinstance(m, dict)]
        tools = raw.get("tools") if isinstance(raw.get("tools"), list) else []
        names = []
        for t in tools[:8]:
            if isinstance(t, dict):
                names.append(str((t.get("function") or {}).get("name") or t.get("name") or t.get("type") or "?"))
        n_files = 0
        for m in msgs:
            c = m.get("content")
            if isinstance(c, list):
                n_files += sum(1 for x in c if isinstance(x, dict) and x.get("type") in ("image_url", "input_image", "file"))
        last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
        last_txt = _msg_text(last_user.get("content")) if last_user else ""
        roles = ",".join(str(m.get("role")) for m in msgs[-6:])
        head = (f"{path} | model={raw.get('model') or '-'} | stream={bool(raw.get('stream'))} | msgs={len(msgs)} "
                f"(last roles: {roles or '-'}) | tools={len(tools)}{(' [' + ', '.join(names) + ']') if names else ''} | images/files={n_files}")
        return head + "\nlast user message:\n" + last_txt[:1500] + ("…" if len(last_txt) > 1500 else "")
    except Exception as e:
        return f"(could not summarize request: {e})"

_SECRET_HDR = re.compile(r"authorization|cookie|token|secret|api[-_]?key|password", re.I)

def _safe_headers(h) -> str:
    """Request headers for the dashboard; secrets (Authorization, Cookie, keys…) are masked."""
    out = []
    for k, v in h.items():
        if _SECRET_HDR.search(k):
            scheme = v.split(" ", 1)[0] + " " if k.lower() == "authorization" and " " in v else ""
            out.append(f"{k}: {scheme}***")
        else:
            out.append(f"{k}: {str(v)[:150]}")
    return "\n".join(out)

def _short_err(text: str, limit: int = 300) -> str:
    """Pull the human message out of a Google / OpenAI style JSON error body."""
    t = (text or "").strip()
    try:
        j = json.loads(t)
        if isinstance(j, list) and j:
            j = j[0]
        e = j.get("error", j) if isinstance(j, dict) else {}
        if isinstance(e, dict) and e.get("message"):
            t = f"{e.get('status') or e.get('code') or ''} {e['message']}".strip()
        elif isinstance(j, dict) and j.get("detail"):
            t = str(j["detail"])
    except Exception:
        pass
    return re.sub(r"\s+", " ", t)[:limit]

def _why(status: int, err_text: str, model: str = "") -> str:
    """Plain-language reason for an upstream HTTP status."""
    e = (err_text or "").lower()
    if status == 404:
        if "no longer available" in e or "not found" in e:
            return f"404: model '{model}' does not exist / was retired / wrong model name (or not available to this key)"
        return "404: endpoint or model not found"
    if status == 429:
        return "429: quota / rate limit (per-minute RPM or per-day RPD)"
    if status == 400:
        return "400: Google rejected the request body (bad/unsupported field, bad message shape, or content blocked)"
    if status == 401:
        return "401: API key invalid or missing"
    if status == 403:
        return "403: key has no permission for this model, is revoked, or is quota-blocked"
    if status == 413:
        return "413: request too large"
    if status in (500, 503):
        return f"{status}: Google server overloaded / temporary error"
    return f"{status}: unexpected upstream status"

# ─── WebAI fallback (cookie based /api/web/v1) — LAST RESORT only ────────────
# Every request always tries the Gemini key pool FIRST. Only when the pool
# cannot serve it (all keys cooling down for longer than FALLBACK_MAX_WAIT,
# daily-exhausted, or every attempt failed) is the request answered by
# WebAI-to-API. No state is kept: the very next request starts with the keys
# again, so as soon as a key wakes up it is used first.
# Model: always a "lite" model when WebAI offers one (auto-detected from
# WebAI's /v1/models), otherwise WEBAI_FALLBACK_MODEL, otherwise WebAI's first.
# WEBAI_ENABLED=0 (or false / no / off) -> WebAI is OFF completely: start.sh starts no WebAI process, the
# /api/web/v1 URLs do not exist (plain 404), the cookie page is not registered and there is no WebAI fallback.
# Default (not set) = enabled.
WEBAI_ENABLED = os.environ.get("WEBAI_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
WEBAI_FALLBACK = WEBAI_ENABLED and os.environ.get("WEBAI_FALLBACK", "1") != "0"


# ─── Context size + compression ───────────────────────────────────────────────────────────────────────────────
CTX_AI_TIMEOUT = float(os.environ.get("CTX_AI_TIMEOUT", "10"))      # max seconds the summary call may take (then: plain trim)
CTX_AI_BATCH = 10                                                   # old tool outputs per summary call
CTX_AI_MAX_BLOCKS = 30                                              # at most this many NEW summaries per request
_ctx_sum_cache: "collections.OrderedDict" = collections.OrderedDict()   # sha1(text) -> summary (each output is summarised once)
_ctx_sum_lock = threading.Lock()
_CTX_IMG_TOKENS = 1100
_ctx_ai_off_until = 0.0        # circuit breaker: AI summaries gave nothing -> plain trim only until this time (no more 10-25 s waits)


def _ctx_cfg() -> dict:
    return dict(ROUTING.get("compress") or CTX_DEFAULT)


_tok_cal = {"ratio": 1.0, "n": 0}      # real Google prompt tokens / our estimate, learned from the answers (moving average)


def _tok_learn(raw_est, real):
    """Called with the RAW (uncalibrated) estimate of a request and the prompt_tokens Google reported for it."""
    try:
        if raw_est < 2000 or real <= 0:
            return
        r = max(0.3, min(3.0, real / raw_est))
        _tok_cal["ratio"] = r if _tok_cal["n"] == 0 else (_tok_cal["ratio"] * 0.8 + r * 0.2)
        _tok_cal["n"] += 1
    except Exception:
        pass


def _tok_usage_from(obj, log_entry):
    """obj: a parsed Gemini/OpenAI JSON (whole answer or one stream chunk). Stores the REAL prompt tokens on the log entry and
    teaches the estimator. Never raises."""
    try:
        u = (obj or {}).get("usage") or {}
        real = int(u.get("prompt_tokens") or (obj or {}).get("usageMetadata", {}).get("promptTokenCount") or 0)
        if real > 0 and log_entry is not None and not log_entry.get("ctx_real"):
            log_entry["ctx_real"] = real
            _tok_learn(float(log_entry.get("ctx_raw") or 0), real)
    except Exception:
        pass


def _txt_tokens(t) -> int:
    """~tokens of a text: 4 chars/token for plain ASCII, ~1.5 chars/token for Devanagari / other scripts, times the learned
    correction factor (real Google tokens / estimate)."""
    if not t:
        return 0
    if not isinstance(t, str):
        try:
            t = json.dumps(t, ensure_ascii=False)
        except Exception:
            t = str(t)
    na = len(t) - len(t.encode("ascii", "ignore"))
    return int(((len(t) - na) / 4 + na / 1.5) * _tok_cal["ratio"]) + 1


def _content_tokens(c):
    """-> (text_tokens, image_tokens) of a message content (string or list of parts)"""
    if isinstance(c, str):
        return _txt_tokens(c), 0
    tt = im = 0
    if isinstance(c, list):
        for part in c:
            if isinstance(part, dict):
                if part.get("type") in ("image_url", "input_image", "image"):
                    im += _CTX_IMG_TOKENS
                elif "text" in part:
                    tt += _txt_tokens(part.get("text"))
                else:
                    tt += _txt_tokens(part)
            else:
                tt += _txt_tokens(part)
    elif c is not None:
        tt += _txt_tokens(c)
    return tt, im


def _msg_tokens(m) -> int:
    if not isinstance(m, dict):
        return _txt_tokens(m)
    tt, im = _content_tokens(m.get("content"))
    n = tt + im + 4
    if m.get("tool_calls"):
        n += _txt_tokens(m["tool_calls"])
    return n


def _ctx_measure(data) -> dict:
    """Estimated size of a request + where the tokens are (so you can see WHAT makes it big)."""
    msgs = [m for m in (data.get("messages") or [])]
    parts = {"system": 0, "user": 0, "assistant": 0, "tool_results": 0, "images": 0, "tools": 0}
    big = []
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        tt, im = _content_tokens(m.get("content"))
        extra = _txt_tokens(m["tool_calls"]) if m.get("tool_calls") else 0
        k = "system" if role in ("system", "developer") else ("tool_results" if role == "tool" else ("assistant" if role == "assistant" else "user"))
        parts[k] += tt + extra + 4
        parts["images"] += im
        big.append((tt + extra + im, i, role))
    if data.get("tools"):
        parts["tools"] = _txt_tokens(data["tools"])
    total = sum(parts.values())
    big.sort(reverse=True)
    return {"total": total, "n_messages": len(msgs), "parts": parts,
            "biggest": [{"i": i, "role": r, "tokens": t} for t, i, r in big[:5]]}


_CTX_MARK = "removed to save context"      # every shortened text contains this (so it is never shortened twice by mistake)
_CTX_IMPORTANT = re.compile(r"error|exception|traceback|fatal|fail|denied|not found|invalid|refused|timed? ?out|exit (?:code|status)|warning|assert", re.I)


def _ctx_cut_line(s: str, n: int) -> str:
    return s if len(s) <= n else s[:int(n * 0.7)] + " … " + s[-(n - int(n * 0.7)):]


def _ctx_shorten(text: str, mx: int) -> str:
    """Shorten a long text to ~mx chars on LINE boundaries: repeated lines are collapsed, the start and the end are kept, and
    from the middle the lines that matter (errors, exceptions, failures, warnings) are kept. Texts without lines: plain
    head + tail cut."""
    if len(text) <= mx:
        return text

    def _plain(t):
        head = int(mx * 0.65)
        tail = max(0, mx - head)
        return t[:head] + f"\n[… {len(t) - mx} characters {_CTX_MARK} …]\n" + (t[-tail:] if tail else "")

    lines = text.split("\n")
    if len(lines) < 8:
        return _plain(text)
    comp = []                                   # collapse runs of identical lines: "line (×N)"
    for ln in lines:
        ln = ln.rstrip()
        if comp and comp[-1][0] == ln:
            comp[-1][1] += 1
        else:
            comp.append([ln, 1])
    lines = [(f"{l} (×{c})" if (c > 1 and l) else l) for l, c in comp]
    cap = max(120, mx // 4)
    lines = [_ctx_cut_line(l, cap) for l in lines]
    if sum(len(l) + 1 for l in lines) <= mx:
        return "\n".join(lines)
    n = len(lines)
    head_b, tail_b, mid_b = int(mx * 0.40), int(mx * 0.30), int(mx * 0.20)
    keep, used, h = set(), 0, 0
    while h < n and used + len(lines[h]) + 1 <= head_b:
        keep.add(h)
        used += len(lines[h]) + 1
        h += 1
    used, t = 0, n - 1
    while t >= h and used + len(lines[t]) + 1 <= tail_b:
        keep.add(t)
        used += len(lines[t]) + 1
        t -= 1
    used = 0
    for i in range(h, t + 1):
        if _CTX_IMPORTANT.search(lines[i]) and used + len(lines[i]) + 1 <= mid_b:
            keep.add(i)
            used += len(lines[i]) + 1
    out, gl, gc = [], 0, 0
    for i in range(n):
        if i in keep:
            if gl:
                out.append(f"[… {gl} lines ({gc} characters) {_CTX_MARK} …]")
                gl = gc = 0
            out.append(lines[i])
        else:
            gl += 1
            gc += len(lines[i]) + 1
    if gl:
        out.append(f"[… {gl} lines ({gc} characters) {_CTX_MARK} …]")
    res = "\n".join(out)
    return _plain(text) if len(res) > mx * 1.3 else res


def _ctx_shorten_args(m, mx: int) -> int:
    """Shorten very long STRING values inside the JSON arguments of an old assistant tool_call (e.g. the whole file content of an
    old write_file call). The arguments stay valid JSON, ids / names / signatures are not touched. -> number of calls changed"""
    tcs = m.get("tool_calls")
    if not isinstance(tcs, list):
        return 0

    def walk(o):
        if isinstance(o, str):
            return _ctx_shorten(o, mx) if len(o) > mx else o
        if isinstance(o, list):
            return [walk(x) for x in o]
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items()}
        return o
    n = 0
    for tc in tcs:
        fn = tc.get("function") if isinstance(tc, dict) else None
        a_ = fn.get("arguments") if isinstance(fn, dict) else None
        if not isinstance(a_, str) or len(a_) <= mx:
            continue
        try:
            obj = json.loads(a_)
        except Exception:
            continue
        if not isinstance(obj, (dict, list)):
            continue
        new = json.dumps(walk(obj), ensure_ascii=False)
        if len(new) < len(a_):
            fn["arguments"] = new
            n += 1
    return n



def _ctx_get_text(m):
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list) and c and all(isinstance(x, dict) and x.get("type") in ("text", "input_text") for x in c):
        return "\n".join(str(x.get("text") or "") for x in c)
    return None


def _ctx_set_text(m, text):
    if isinstance(m.get("content"), list):
        m["content"] = [{"type": "text", "text": text}]
    else:
        m["content"] = text


_ctx_rr = 0


def _ctx_pick_summary_model(skip=()):
    """Next summary model, ROUND ROBIN over the models ticked on the dashboard (compress.model = "a,b,c"). A model that is blocked
    for auto traffic is STILL used for summaries. Nothing ticked -> None (no AI summary, plain trim)."""
    global _ctx_rr
    sel = [x.strip() for x in str(_ctx_cfg().get("model") or "").split(",") if x.strip()]
    known = {m["name"] for m in MODELS}
    pool = [n for n in sel if n in known and n not in skip]
    if not pool:
        return None
    with _ctx_sum_lock:
        i = _ctx_rr
        _ctx_rr += 1
    return pool[i % len(pool)]


def _ctx_ai_summaries(items, per_max):
    """items: [(id, text)] -> {id: summary}.  One call per batch, through the normal key pool (RPM/RPD respected).
    Any failure -> that batch simply gets no summary (the caller falls back to plain trimming)."""
    global _ctx_ai_off_until
    out = {}
    _fb = bool(_ctx_cfg().get("fallback", True))
    if not items or (_fb and time.monotonic() < _ctx_ai_off_until):
        return out
    t_end = time.monotonic() + CTX_AI_TIMEOUT
    for b in range(0, len(items), CTX_AI_BATCH):
        batch = items[b:b + CTX_AI_BATCH]
        try:
            _stop = _cancelled()
        except RuntimeError:
            _stop = False          # called outside a request (tests)
        if time.monotonic() >= t_end or _stop:
            break
        blocks = "\n\n".join(f"### {bid}\n{_ctx_shorten(txt, 6000)}" for bid, txt in batch)
        sys_p = ("You compress OLD tool outputs of an AI agent so its context gets smaller. For EACH numbered block write a SHORT "
                 f"summary (max {per_max} characters) that keeps only what the agent may still need: file paths, names, IDs, URLs, "
                 "numbers, errors and their cause, the final result, decisions. Remove logs, noise, repeated lines and boilerplate. "
                 "Never invent anything. Reply in the same language as the block. Output format, exactly: a line '### <id>' "
                 "followed by the summary, for every block, nothing else.")
        got = None
        bad = set()                 # summary models that failed for this batch -> the next try uses another one
        for _try in range(3):
            if time.monotonic() >= t_end:
                break
            model_name = _ctx_pick_summary_model(skip=bad)
            if not model_name:
                break
            slot = acquire_next_slot(model_name, exclude=set(), ignore_block=True)
            if slot is None:
                bad.add(model_name)
                continue
            _k, _m, key, model = slot
            try:
                r = requests.post("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                                  headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                                  json={"model": model["name"], "max_tokens": 4000, "temperature": 0.1,
                                        "messages": [{"role": "system", "content": sys_p}, {"role": "user", "content": blocks}]},
                                  timeout=(GEMINI_CONNECT_TIMEOUT, max(5.0, t_end - time.monotonic())))
                if r.status_code == 200:
                    with state_lock:
                        _record_rpd_success(key, model["name"])
                    got = str(r.json()["choices"][0]["message"]["content"] or "")
                    break
                if r.status_code in (429, 403):
                    with state_lock:
                        _handle_429(key, model["name"], (r.text or "").lower(), raw=r.text, status=r.status_code)
                elif r.status_code != 503:      # a busy summary model (503) must not put the key on cooldown for real traffic
                    with state_lock:
                        _apply_rpm_cooldown(key, model["name"], seconds=60)
                bad.add(model_name)
            except Exception as e:
                print(f"[CTX AI] summary call failed ({model_name}): {e}")
                bad.add(model_name)
        if not got:
            continue
        for mm in re.finditer(r"^###\s*(\w+)\s*\n(.*?)(?=^###\s*\w+\s*\n|\Z)", got, re.S | re.M):
            sm = mm.group(2).strip()
            if sm:
                out[mm.group(1)] = _ctx_shorten(sm, per_max * 2)
    if items and not out and _fb:
        _ctx_ai_off_until = time.monotonic() + 300
        print("[CTX AI] no summary came back -> plain trim for the next 5 min")
    return out


def _ctx_compress(data, cfg=None) -> dict:
    """Measure the request and, when compression is on and it is bigger than the threshold, shrink the OLD part of it
    (in place). Returns {before, after, mode, shortened, summarized, dedup, images, parts, biggest, applied}."""
    cfg = cfg or _ctx_cfg()
    meas = _ctx_measure(data)
    info = {"before": meas["total"], "after": meas["total"], "mode": cfg["mode"], "threshold": cfg["threshold"],
            "n_messages": meas["n_messages"], "parts": meas["parts"], "biggest": meas["biggest"],
            "shortened": 0, "summarized": 0, "dedup": 0, "images": 0, "applied": False}
    msgs = data.get("messages")
    thr = cfg["threshold"]               # never aim above what the pool's biggest model can take per minute (else Google answers 429 -> retries)
    try:
        _tp = [_m_tpm(m) for m in MODELS if not _is_model_blocked(m["name"])]
        if _tp:
            thr = min(thr, max(5000, int(0.85 * max(_tp))))
    except Exception:
        pass
    if cfg["mode"] == "off" or not isinstance(msgs, list) or meas["total"] <= thr:
        return info
    target = int(thr * 0.85)
    n = len(msgs)
    start = max(0, n - cfg["keep_last"])
    while 0 < start < n and isinstance(msgs[start], dict) and msgs[start].get("role") == "tool":
        start -= 1                        # never start the untouched part in the middle of a tool-call group
    first_user = next((i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "user"), -1)
    total = meas["total"]

    # (0) free savings, no information lost: repeated long blocks in old user messages (the same reminder pasted on
    #     every turn) and old pictures.
    last_user_txt = ""
    for m in reversed(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            last_user_txt = _ctx_get_text(m) or ""
            break
    last_blocks = {b.strip() for b in re.split(r"\n\s*\n", last_user_txt) if len(b.strip()) >= 200}
    for i in range(0, start):
        m = msgs[i]
        if not isinstance(m, dict) or i == first_user:
            continue
        before = _msg_tokens(m)
        if m.get("role") == "user" and last_blocks:
            t = _ctx_get_text(m)
            if t:
                blocks = re.split(r"(\n\s*\n)", t)
                kept, dropped = [], 0
                for b in blocks:
                    if b.strip() in last_blocks and len(b.strip()) >= 200:
                        dropped += 1
                    else:
                        kept.append(b)
                if dropped:
                    new_t = "".join(kept).strip()
                    _ctx_set_text(m, new_t or "(repeated reminder removed)")
                    info["dedup"] += dropped
        if isinstance(m.get("content"), list):
            new_parts, rm = [], 0
            for part in m["content"]:
                if isinstance(part, dict) and part.get("type") in ("image_url", "input_image", "image"):
                    rm += 1
                else:
                    new_parts.append(part)
            if rm:
                new_parts.append({"type": "text", "text": f"[{rm} earlier image(s) removed to save context]"})
                m["content"] = new_parts
                info["images"] += rm
        total -= max(0, before - _msg_tokens(m))
    if total <= target:
        info.update(after=total, applied=True)
        return info

    # (1) old tool outputs (+ very long old assistant text), oldest first, until the request is small enough.
    def _cands(limit_tool, lo, hi, allow_marked=False):
        out = []
        for i in range(lo, hi):
            m = msgs[i]
            if not isinstance(m, dict) or i == first_user:
                continue
            role = m.get("role")
            if role not in ("tool", "assistant"):
                continue
            t = _ctx_get_text(m)
            if t is None or t.startswith("[summary of an earlier"):
                continue
            if _CTX_MARK in t and not allow_marked:
                continue
            lim = limit_tool if role == "tool" else limit_tool * 2
            if len(t) > lim:
                out.append((i, role, t))
        return out

    tool_max = cfg["tool_max"]
    cands = _cands(tool_max, 0, start)
    summaries = {}
    if cfg["mode"] == "ai" and cands:
        need, ids = total - target, []
        acc = 0
        for i, role, t in cands:
            if role != "tool":
                continue
            ids.append((i, t))
            acc += _txt_tokens(t)
            if acc >= need * 1.2 or len(ids) >= CTX_AI_MAX_BLOCKS:
                break
        todo, hmap = [], {}
        for i, t in ids:
            h = hashlib.sha1(t.encode("utf-8", "ignore")).hexdigest()
            hmap[i] = h
            with _ctx_sum_lock:
                hit = _ctx_sum_cache.get(h)
            if hit:
                summaries[h] = hit
            else:
                todo.append((h[:8], t, h))
        if todo:
            got = _ctx_ai_summaries([(a, b) for a, b, _ in todo], tool_max)
            for short, _t, h in todo:
                if short in got:
                    summaries[h] = got[short]
                    with _ctx_sum_lock:
                        _ctx_sum_cache[h] = got[short]
                        while len(_ctx_sum_cache) > 2000:
                            _ctx_sum_cache.popitem(last=False)
        for i, role, t in cands:
            if total <= target:
                break
            h = hmap.get(i) if role == "tool" else None
            sm = summaries.get(h) if h else None
            if not sm:
                continue
            new_t = f"[summary of an earlier tool output ({len(t)} chars shortened)]\n{sm}"
            if len(new_t) >= len(t):
                continue
            before = _msg_tokens(msgs[i])
            _ctx_set_text(msgs[i], new_t)
            total -= max(0, before - _msg_tokens(msgs[i]))
            info["summarized"] += 1

    if cfg["mode"] == "ai" and not cfg.get("fallback", True):
        # fallback OFF: only real AI summaries are used. What could not be summarised is sent as it is (no trim).
        info["after"] = _ctx_measure(data)["total"]
        info["applied"] = bool(info["summarized"] or info["dedup"] or info["images"])
        return info
    for lim in (tool_max, max(300, tool_max // 3)):          # pass 1 normal, pass 2 stronger (also re-shortens what pass 1 cut)
        for i, role, t in _cands(lim, 0, start, allow_marked=(lim != tool_max)):
            if total <= target:
                break
            before = _msg_tokens(msgs[i])
            _ctx_set_text(msgs[i], _ctx_shorten(t, lim if role == "tool" else lim * 2))
            total -= max(0, before - _msg_tokens(msgs[i]))
            info["shortened"] += 1
        if total <= target:
            break

    # (2) safety net: still too big (e.g. the "keep_last" window itself holds huge outputs) -> an oversized request would only
    #     be refused by Google (429 / 400) and re-sent, i.e. EXTRA requests. So also shorten older steps INSIDE the protected
    #     window, but never the current step (last user message / the tool results the model is just answering).
    if total > target:
        lu = max((k for k, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "user"), default=0)
        j = n
        while j > 0 and isinstance(msgs[j - 1], dict) and msgs[j - 1].get("role") == "tool":
            j -= 1
        tail_start = (j - 1) if j < n else lu
        tail_start = max(0, tail_start)
        lim = max(300, tool_max // 3)
        for i, role, t in _cands(lim, 0, tail_start, allow_marked=True):
            if total <= target:
                break
            before = _msg_tokens(msgs[i])
            _ctx_set_text(msgs[i], _ctx_shorten(t, lim if role == "tool" else lim * 2))
            total -= max(0, before - _msg_tokens(msgs[i]))
            info["shortened"] += 1
        # (3) last resort: huge string values in the arguments of OLD tool calls (old write_file contents ...)
        if total > target:
            for i in range(0, tail_start):
                m = msgs[i]
                if total <= target:
                    break
                if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls"):
                    before = _msg_tokens(m)
                    c = _ctx_shorten_args(m, max(400, tool_max))
                    if c:
                        total -= max(0, before - _msg_tokens(m))
                        info["args"] = info.get("args", 0) + c
    info["after"] = _ctx_measure(data)["total"]
    info["applied"] = bool(info["shortened"] or info["summarized"] or info["dedup"] or info["images"] or info.get("args"))
    return info



def _ctx_prepare(data) -> dict:
    """Called once per request: measure, compress if enabled, record it for the dashboard. Never raises."""
    try:
        info = _ctx_compress(data)
    except Exception as e:
        print(f"[CTX] compress failed (request sent unchanged): {e}")
        try:
            m = _ctx_measure(data)
            info = {"before": m["total"], "after": m["total"], "mode": "error", "n_messages": m["n_messages"], "parts": m["parts"],
                    "biggest": m["biggest"], "shortened": 0, "summarized": 0, "dedup": 0, "images": 0, "applied": False}
        except Exception:
            return {"before": 0, "after": 0}
    try:
        if hasattr(g, "log_entry"):
            g.log_entry["ctx_tokens"] = info["before"]
            g.log_entry["ctx_raw"] = round(info["after"] / max(0.05, _tok_cal["ratio"]))      # estimate without correction (to compare with Google's number)
            g.log_entry["ctx_after"] = info["after"] if info.get("applied") else None
        rec = getattr(g, "live", None)
        if rec is not None:
            rec["req"]["ctx"] = {k: info.get(k) for k in ("before", "after", "mode", "threshold", "parts", "biggest", "shortened",
                                                          "summarized", "dedup", "images", "applied")}
        if info.get("applied"):
            _trail(f"context ~{info['before']:,} -> ~{info['after']:,} tokens ({info['mode']}: {info['summarized']} summarized, "
                   f"{info['shortened']} shortened, {info['dedup']} repeated blocks, {info['images']} old images removed)")
        else:
            _trail(f"context ~{info['before']:,} tokens" + (f" (compression {info['mode']}: under the {info.get('threshold', 0):,} limit)"
                                                           if info.get("mode") not in ("off", "error", None) else ""))
    except Exception as e:
        print(f"[CTX] log failed: {e}")
    return info


@app.route('/context_preview', methods=['POST', 'OPTIONS'])
@app.route('/router/context_preview', methods=['POST', 'OPTIONS'])
def context_preview_api():
    """POST a chat-completions body (+ optional "compress": {...}) -> what the compression would do. Nothing is sent to Google
    (mode "ai" is shown as "trim" here). Auth: Bearer <PASSWORD> or the dashboard login."""
    if request.method == 'OPTIONS':
        return Response(status=200)
    if not _admin_ok():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="Admin (password field = your API PASSWORD)"'})
    body = request.get_json(silent=True) or {}
    cfg = _ctx_clean(body.pop("compress", None) or {}, _ctx_cfg())
    if cfg["mode"] == "ai":
        cfg["mode"] = "trim"
    data = copy.deepcopy(normalize_to_chat_completions(body))
    info = _ctx_compress(data, cfg)
    return jsonify(info)


def _webai_route(*args, **kwargs):
    """Same as @app.route, but registers NOTHING when WebAI is disabled (the URL then simply does not exist)."""
    if WEBAI_ENABLED:
        return app.route(*args, **kwargs)
    return lambda f: f
WEBAI_FALLBACK_MODEL = os.environ.get("WEBAI_FALLBACK_MODEL", "").strip()
FALLBACK_MAX_WAIT = float(os.environ.get("FALLBACK_MAX_WAIT", "3"))
# Without the WebAI fallback (tool calls / continuations) wait at most this long for a free (key, model) slot.
POOL_MAX_WAIT = float(os.environ.get("POOL_MAX_WAIT", "5"))   # (no longer used: requests now wait until every key is daily-dead)
# A request keeps retrying (waiting out RPM cooldowns, switching key/model) until EVERY key x model is daily-locked.
# Safety net so a client that already hung up does not hold a worker thread forever: give up after this many seconds
# (0 = never give up, only stop when all keys are daily-penalized).
REQUEST_MAX_SECS = float(os.environ.get("REQUEST_MAX_SECS", "900"))
# A request for ONE specific model (not auto) tries every key at most ONCE (hammering a model that fails on all keys
# could get the keys banned by Google). It only waits up to this many seconds for a key that is cooling down; after that,
# or when every key has been tried, the last Google error is returned to the client as it is.
SPECIFIC_MAX_WAIT = float(os.environ.get("SPECIFIC_MAX_WAIT", "20"))
# One WebAI process per Gemini account (wapi/webai_supervisor.py); webai_pool spreads the load over them.
import webai_pool
import webapi_model_fix
_webai_model_cache = {"model": None, "ts": 0.0, "file_model": None, "file_ts": 0.0}

def _has_file_parts(data: dict) -> bool:
    """True when any message carries image / file / audio parts (not plain text)."""
    for m in (data.get("messages") or []):
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and part.get("type") not in (None, "text"):
                    return True
    return False

def _webai_list_models():
    try:
        r = requests.get(webai_pool.get_pool().any_url() + "/v1/models", timeout=8)
        if r.status_code == 200:
            return [m.get("id") for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")]
    except Exception as e:
        print(f"[WEBAI FALLBACK] model list failed: {e}")
    return []

def _webai_pick_model(need_files: bool = False):
    """need_files=True -> never a `playwright/*` model: that backend rejects image/file parts with
    HTTP 400 'File content parts are only supported on the Gemini WebAPI backend'. Returns None if no
    WebAPI-backend model exists (caller then skips the fallback instead of sending a doomed request)."""
    now = time.time()
    mk, tk = ("file_model", "file_ts") if need_files else ("model", "ts")
    if _webai_model_cache[mk] and now - _webai_model_cache[tk] < 600:
        return _webai_model_cache[mk]
    ids = _webai_list_models()
    if need_files:
        ids = [i for i in ids if "playwright" not in i.lower()]
    model = None
    lite = [i for i in ids if "lite" in i.lower()]
    if lite:
        model = next((i for i in lite if "flash" in i.lower()), lite[0])
    elif ids:
        model = WEBAI_FALLBACK_MODEL if WEBAI_FALLBACK_MODEL in ids else ids[0]
    if not model and not need_files:
        model = WEBAI_FALLBACK_MODEL or None
    if model:
        _webai_model_cache.update({mk: model, tk: now})
    return model

def _webai_fix_links(raw: bytes, acc_id: str = "") -> bytes:
    proto = request.headers.get("X-Forwarded-Proto", "https").split(",")[0].strip() or "https"
    base = f"{proto}://{request.host}{WEBAPI_PREFIX}"
    acc = ("a=" + quote(acc_id, safe="") + "&") if acc_id else ""     # artifact must be fetched by the account that made it
    return (raw.replace(b'"/v1/artifacts/fetch?', ('"' + base + '/artifacts/fetch?' + acc).encode())
               .replace(b'](/v1/artifacts/fetch?', ('](' + base + '/artifacts/fetch?' + acc).encode()))

def chat_completion_sse(cj: dict):
    ch = (cj.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    base = {"id": cj.get("id"), "object": "chat.completion.chunk", "created": cj.get("created"), "model": cj.get("model")}
    yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": msg.get("content") or ""}, "finish_reason": None}]}) + "\n\n"
    yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": ch.get("finish_reason") or "stop"}]}) + "\n\n"
    yield "data: [DONE]\n\n"

def webai_fallback(data: dict, is_responses_api: bool, client_stream_requested: bool):
    """Returns (flask_response_or_None, info). info = model name on success, else the reason it was not used.
    The request goes to the least-busy logged-in WebAI account; if that account fails it is retried on the next one."""
    if not WEBAI_FALLBACK:
        return None, "web fallback is OFF (" + ("WEBAI_ENABLED=0" if not WEBAI_ENABLED else "WEBAI_FALLBACK=0") + ")"
    if data.get("tools") or _is_tool_continuation(data.get("messages") or []):
        return None, "web fallback skipped: tool-calling request (WebAI has no tool support)"
    need_files = _has_file_parts(data)
    model = _webai_pick_model(need_files)
    if need_files and not model:
        return None, "web fallback skipped: request has image/file but WebAI has no WebAPI-backend model (only playwright/*)"
    msgs = []
    for m in data.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = "system" if m.get("role") == "developer" else m.get("role")
        c = m.get("content")
        msgs.append({"role": role, "content": "" if c is None else c})
    body = {"messages": msgs, "stream": False}
    if isinstance(data.get("response_format"), dict):
        body["response_format"] = data["response_format"]      # dropped by _webapi_request, replaced by a prompt instruction + reply cleaning
    if model:
        body["model"] = model
    raw = _webapi_fix_body(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    pool = webai_pool.get_pool()
    tried = set()
    reason = "no WebAI account is running (add cookies at /api/web/v1/ui/auth)"
    for _ in range(pool.count()):
        slot = pool.acquire(exclude=tried, wait=30)
        if slot is None:
            break
        tried.add(slot.id)
        try:
            up = _webapi_request("POST", slot.url + "/v1/chat/completions", None, raw,
                                 {"Content-Type": "application/json"}, slot, True, stream=False)
        except Exception as e:
            pool.release(slot, error=True)
            reason = f"web fallback failed: WebAI '{slot.label}' unreachable at {slot.url} ({str(e)[:150]}) - not running or cookies missing?"
            continue
        pool.release(slot, status=up.status_code)
        if up.status_code != 200:
            reason = f"web fallback failed: WebAI '{slot.label}' HTTP {up.status_code} (model={model}): {_short_err(up.text, 250)}"
            if up.status_code in webai_pool.RETRY_STATUS:
                continue            # this account has a problem -> next account
            break                   # request itself was rejected (400/422...) -> another account would say the same
        try:
            cj = json.loads(_webai_fix_links(up.content, slot.id).decode("utf-8", "replace"))
        except Exception:
            reason = f"web fallback failed: WebAI '{slot.label}' returned a non-JSON answer"
            continue
        if getattr(up, "want_json", False):
            webapi_param_fix.clean_json_reply(cj)
        msg = ((cj.get("choices") or [{}])[0].get("message")) or {}
        if not (msg.get("content") or msg.get("tool_calls")):
            reason = f"web fallback failed: WebAI '{slot.label}' returned an empty answer (model={model})"
            continue
        actual = cj.get("model") or model or "webai"
        g.webai_account = slot.label + (" [NOT LOGGED IN - anonymous]" if slot.auth is False else "")
        if is_responses_api:
            rj = chat_completion_to_responses_json(cj, actual)
            resp = Response(responses_sse_stream(rj), mimetype="text/event-stream") if client_stream_requested else jsonify(rj)
        elif client_stream_requested:
            resp = Response(chat_completion_sse(cj), mimetype="text/event-stream")
        else:
            resp = jsonify(cj)
        return resp, actual
    return None, reason

# ─── Main Proxy ───────────────────────────────────────────────────────────────
@app.route('/v1/chat/completions', methods=['POST', 'OPTIONS'])
@app.route('/v1/chat/completions/', methods=['POST', 'OPTIONS'])
@app.route('/v1/responses', methods=['POST', 'OPTIONS'])
def proxy_chat():
    if request.method == 'OPTIONS':
        return Response(status=200)

    with state_lock:
        metrics["total_incoming_requests"] += 1

    data = request.json or {}
    if hasattr(g, "log_entry"):
        _live_begin(g.log_entry, data, request.path)
        g.log_entry["request"] = _req_snapshot(data, request.path) + "\nheaders:\n" + _safe_headers(request.headers)
        g.log_entry["route"] = f"Gemini key pool ({request.path})"
    # Capture a conversation id BEFORE popping these -- session_id/user are
    # the clearest hints a client can give us; we fall back to the caller's
    # IP otherwise (see _client_id_from_request).
    conv_hint = data.get('session_id') or data.get('user')
    if conv_hint:
        data['_conv_hint'] = conv_hint
    data.pop('session_id', None)
    data.pop('user', None)
    data = normalize_to_chat_completions(data)  # <-- strips Responses-API/unknown fields that caused the 400s
    # Repair image parts BEFORE Google sees them (wrong mime label, bad base64, gif/bmp/tiff, tiny/huge pictures ...).
    has_images = False
    try:
        _img = image_fix.normalize_images(data)
        has_images = _img["images"] > 0
        if _img["fixed"] or _img["dropped"]:
            _trail(f"images: {_img['fixed']} repaired, {_img['dropped']} unreadable removed"
                   + (f" ({'; '.join(_img['notes'][:2])})" if _img["notes"] else ""))
    except Exception as _e:
        print(f"[IMAGE FIX FAILED] {_e} -> sending images unchanged")
        has_images = any(isinstance(m, dict) and isinstance(m.get("content"), list)
                         and any(isinstance(x, dict) and x.get("type") == "image_url" for x in m["content"])
                         for m in (data.get("messages") or []))
    wants_search = bool(data.pop('_wants_search', False)) and ROUTER_WEB_SEARCH
    is_responses_api = request.path.startswith('/v1/responses')
    client_stream_requested = bool(data.get("stream"))
    if is_responses_api:
        data["stream"] = False  # always get one complete JSON back from Gemini; we rebuild the Responses stream ourselves
    requested_model = data.get("model", "")
    if "/" in requested_model:
        requested_model = requested_model.split("/")[-1]
    _blk_left = _model_block_left(requested_model) if requested_model else 0
    if _blk_left > 0 and requested_model.lower() not in _GENERIC_MODEL_ALIASES and not BLOCK_NAMED_TOO:
        # blocks are for auto / round-robin only: a request that names the model gets that model
        _trail(f"model '{requested_model}' is blocked for auto, but it was asked by name -> used as asked")
    elif _blk_left > 0 and BLOCK_NAMED_TOO:
        # the client asked for a model that is blocked on the dashboard (old behaviour, BLOCK_NAMED_TOO=1)
        if BLOCKED_MODEL_FALLBACK_AUTO:
            _trail(f"model '{requested_model}' is blocked ({int(_blk_left)}s left) -> served by the other models (auto)")
            if hasattr(g, "log_entry"):
                g.log_entry["error_detail"] = f"requested model '{requested_model}' is blocked for {int(_blk_left)}s more -> answered by the other models"
            requested_model = "auto"
        else:
            if hasattr(g, "log_entry"):
                g.log_entry["error_detail"] = f"model '{requested_model}' is blocked for {int(_blk_left)}s more (BLOCKED_MODEL_FALLBACK_AUTO=0)"
                g.log_entry["route"] = "Blocked model (not forwarded anywhere)"
            return Response(json.dumps({"error": {"message": f"Model '{requested_model}' is temporarily blocked by the admin ({int(_blk_left)}s left).",
                                                   "type": "model_blocked", "code": "model_blocked"}}),
                            429, {"Content-Type": "application/json", "Retry-After": str(int(_blk_left) + 1)})
    _ctx_info = _ctx_prepare(data)           # measure the context (shown on the dashboard) + compress old parts if switched on
    _ctx_note = f" [context ~{(_ctx_info.get('after') or 0) // 1000}k tokens]" if _ctx_info.get("after") else ""
    _est_tokens = int((_ctx_info or {}).get("after") or 0)      # estimated input tokens of this request (TPM accounting)
    messages = data.get("messages", []) or []
    remote_addr = request.headers.get("X-Real-IP") or \
                  (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()) or \
                  request.remote_addr
    client_id = _client_id_from_request(data, remote_addr)
    data.pop('_conv_hint', None)
    is_continuation = _is_tool_continuation(messages)

    # The client asked for web search: answer through Gemini's native Google Search tool (see search_via_native).
    # Returns None when that is not possible -> the normal path below answers without search.
    if wants_search and not is_continuation and not data.get("tools") and (is_responses_api or not client_stream_requested):
        try:
            _search_out = search_via_native(data, requested_model, is_responses_api, client_stream_requested)
        except Exception as _e:
            print(f"[SEARCH FAILED] {_e} -> answering without search")
            _search_out = None
        if _search_out is not None:
            return _search_out

    last_resp = None
    attempt_errors = []      # short "{status} {model} (…key): reason" strings for
                              # every failed attempt this request made, so that if
                              # the request ultimately fails, the dashboard log can
                              # show WHY (not just a bare status code) -- see
                              # g.log_entry["error_detail"] set right before we
                              # return to the client below.
    _live_attach(attempt_errors)
    tried = set()            # (key, model_name) permanently excluded this request
                              # (daily-penalized, permanently broken, or attempt-cap reached)
    attempt_counts = {}      # (key, model_name) -> attempts made this request, for
                              # transient failures (503/500/timeout) only. A combo
                              # that fails this way isn't given up on after just one
                              # try -- Google's "high demand" 503s are usually brief,
                              # so each combo gets up to MAX_ATTEMPTS_PER_COMBO tries,
                              # cycling through every other key/model in between
                              # (never hammered 3x back-to-back), before it's finally
                              # excluded for the rest of this request.
    MAX_ATTEMPTS_PER_COMBO = 3
    hd_req = {}              # model -> 503 'high demand' answers in THIS request (used when the client named the model)
    bad_400 = {}             # error text -> how often Google answered exactly that 400 (a bad REQUEST is not a bad key)
    img_fail_models = set()  # models that answered "cannot process input image" for THIS request
    img_skip = set()         # (key, model) pairs skipped because of that (undone if we have to strip the images)
    images_stripped = False
    cap_fail_models = set()  # models that said "I do not support this" (non-image); after 3 the request itself is blamed
    # ── 503 "high demand" round robin (auto / pool requests, see HD_RR_* above) ──
    hd_round_failed = set()  # model keys that answered 503 high demand in the CURRENT round of this request (skipped until the round ends)
    hd_last_model = None     # model key that failed last -> the next model after it (priority order, wrapping) gets the request
    hd_rounds = 0            # failed rounds since the last (re)start from the priority model
    hd_restarts_used = 0     # how often this request already went back to the priority model after HD_RR_ROUNDS failed rounds
    hd_total = 0             # 503 high demand answers in this request (statistics / error text)
    hd_model_cnt = {}        # model key -> 503s in the current round (a model gets HD_SAME_MODEL_TRIES different keys before we move on)
    hd_stay_model = None     # model key we are still retrying with its NEXT key (None = move on to the next model)

    def _hd_note_503(model_name):
        """One 503 high demand on this model. Returns True = retry the SAME model with its next key, False = next model."""
        nonlocal hd_last_model, hd_stay_model, hd_total
        bk_ = _bk(model_name)
        hd_total += 1
        hd_model_cnt[bk_] = hd_model_cnt.get(bk_, 0) + 1
        if hd_model_cnt[bk_] < HD_SAME_MODEL_TRIES:
            hd_stay_model = bk_
            return True
        hd_model_cnt.pop(bk_, None)
        hd_round_failed.add(bk_)
        hd_last_model = bk_
        hd_stay_model = None
        return False

    def _skip_model_this_request(model_name):
        # this MODEL cannot take this input -> no key of it is tried again for this request
        for _k in API_KEYS:
            if (_k, model_name) not in tried:
                tried.add((_k, model_name))
                img_skip.add((_k, model_name))

    if is_continuation:
        # PREFER the (key, model) that produced the tool call (its signature
        # is guaranteed valid), but never fail because of it: if it is
        # rate-limited / exhausted / erroring we fall through to normal
        # routing, and prepare_payload() re-injects the cached signature.
        # DRAIN mode ("use first model until exhausted"): the pin must NOT keep a request on a lower-priority model once a
        # higher-priority model has a usable slot again. Without this, one fallback to model 2 pinned the whole agent
        # conversation (every request after the first tool call counts as a "continuation") to model 2 for up to 3 h.
        _skip_pin = False
        if _routing_is_drain() and (requested_model or "").lower() in _GENERIC_MODEL_ALIASES:
            try:
                _pin = conversation_sticky.get(client_id)
                _best = get_best_combo(requested_model)
                if _pin and _best and _bk(_best[0][3]["name"]) != _bk(_pin[1]):
                    _skip_pin = True
                    _trail(f"drain mode: pinned {_pin[1]} is not the first usable model -> back to {_best[0][3]['name']}")
            except Exception as _e:
                print(f"[STICKY DRAIN CHECK ERROR] {_e}")
        if _skip_pin:
            outcome, key, model = (None, None, None)
        else:
            outcome, key, model = acquire_sticky_slot_wait(client_id, honor_block=_block_applies(requested_model), est_tokens=_est_tokens, pool_key=_pool_key(requested_model))
        if outcome == "ok":
            actual_model = model["name"]
            print(f"[STICKY] {client_id} → preferring key=…{key[-6:]} model={actual_model}")
            _trail(f"sticky slot {actual_model} (key …{key[-4:]}) is free")
            tried.add((key, actual_model))
            data["model"] = actual_model
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
            _rt = _read_timeout(actual_model, _is_pool_request(requested_model))
            try:
                resp = _post_cancellable(url, json=prepare_payload(data, actual_model), headers=headers, stream=True, timeout=(GEMINI_CONNECT_TIMEOUT, _rt))
                resp = _heal_signature(resp, url, headers, data, actual_model, _rt)
                if resp.status_code != 200:
                    _drain_close(resp)
                    with state_lock:
                        _tpm_refund(key, actual_model, _est_tokens)      # Google did not take it: its tokens are free again
                if resp.status_code == 200:
                    with state_lock:
                        tpm_total[(key, actual_model)] = tpm_total.get((key, actual_model), 0) + _est_tokens
                    remember_sticky_slot(client_id, key, actual_model)
                    if hasattr(g, "log_entry"):
                        g.log_entry["status"] = f"200 Success ({actual_model})"
                        g.log_entry["model"] = actual_model
                        g.log_entry["route"] = "Gemini key …" + key[-4:] + " (sticky tool-continuation)" + " → " + actual_model
                    with state_lock:
                        metrics["successful_api_calls"] += 1
                        _record_rpd_success(key, actual_model)
                    return _finalize_success_response(resp, is_responses_api, actual_model, client_stream_requested)
                if resp.status_code in (429, 403):
                    err = resp.text.lower()
                    with state_lock:
                        if resp.status_code == 403 and not any(w in err for w in ("quota", "exhaust", "rate", "limit")):
                            _apply_rpm_cooldown(key, actual_model, seconds=600)
                        else:
                            _handle_429(key, actual_model, err, raw=resp.text, status=resp.status_code)
                elif resp.status_code in (500, 502, 503, 504, 408):
                    if HD_RR_ENABLED and _is_pool_request(requested_model) \
                            and _is_high_demand_503(resp.status_code, getattr(resp, "text", "")):
                        with state_lock:
                            _apply_rpm_cooldown(key, actual_model, seconds=_hd503_secs())
                        _same = _hd_note_503(actual_model)
                        _trail(f"503 high demand on pinned {actual_model} (key …{key[-4:]}) -> this key paused {_hd503_label()}, "
                               + ("same model, next key" if _same else "next model"))
                    else:
                        with state_lock:
                            _apply_rpm_cooldown(key, actual_model, seconds=(_hd503_secs() if resp.status_code in (500, 502, 503, 504, 408) else 60))
                if resp.status_code == 400:
                    _e400 = resp.text.lower()
                    if (has_images and image_fix.is_image_error(_e400)) or image_fix.is_capability_error(_e400):
                        _skip_model_this_request(actual_model)
                        if has_images and image_fix.is_image_error(_e400):
                            img_fail_models.add(actual_model)
                        _trail(f"{actual_model} cannot take this input -> forwarding to another model")
                print(f"[STICKY] pinned slot returned {resp.status_code} → switching slot")
                last_resp = resp
            except RequestCancelled:
                return _cancel_response()
            except Exception as e:
                print(f"[STICKY ERROR] {e} → switching slot")
                with state_lock:
                    _tpm_refund(key, actual_model, _est_tokens)
                    _apply_rpm_cooldown(key, actual_model, seconds=60)
        # exhausted / busy / no pin / pinned failed -> normal routing below

    # ── Keep trying until EVERY (key, model) is dead for today ────────────────────────────────────────
    # A request now only ends when
    #   (a) one slot answers 200, or
    #   (b) every key x model is daily-penalized / RPD-exhausted / permanently broken / manually blocked, or
    #   (c) REQUEST_MAX_SECS passed (safety net, default 15 min).
    # RPM 429s are NOT failures: that (key, model) gets a cooldown until its RPM window is over, nothing else is sent
    # to it meanwhile, and the request just goes on with the other slots (or sleeps until the soonest one frees up).
    deadline = (time.monotonic() + REQUEST_MAX_SECS) if REQUEST_MAX_SECS > 0 else None
    exit_reason = "all_daily"
    _wait_note_ts = 0.0
    _is_pool_req = _is_pool_request(requested_model)
    _wait_cfg_on, _wait_max = _wait_cfg()  # dashboard switch "wait for soonest free key" (default OFF) + its limit (default 40 s)
    _wait_on = _wait_cfg_on
    soonest = 0.0
    n_tried_slots = 0
    # TPM (tokens per minute) handling: a TPM 429 switches waiting ON for THIS request (up to the dashboard limit _wait_max)
    tpm_wait = False                       # a TPM 429 happened in this request -> wait for the soonest slot (<= _wait_max)
    tpm_any = False
    tpm_hits = {}                          # (key, model) -> TPM 429s in this request
    cooled_429 = set()                     # slots that answered a non-daily 429 (RPM / TPM): they come back after their cooldown
    dead_slots = set()                     # slots dropped for this request (TPM retries used up / request bigger than the TPM limit)

    while True:
        if _cancelled():
            return _cancel_response()
        _wait_on = _wait_cfg_on or tpm_wait
        if deadline is not None and time.monotonic() >= deadline:
            exit_reason = "deadline"
            attempt_errors.append(f"gave up after {int(REQUEST_MAX_SECS)}s of waiting for a free key")
            break

        # Atomic: pick a viable (key, model) AND reserve its RPM slot in one lock hold.
        slot = acquire_next_slot(requested_model, exclude=tried, est_tokens=_est_tokens,
                                 skip_models=hd_round_failed,
                                 hd_priority=(hd_total > 0), hd_after=(hd_stay_model or hd_last_model),
                                 hd_inclusive=bool(hd_stay_model))

        if slot is None and _is_pool_req and HD_RR_ENABLED and hd_stay_model:
            # the model we were retrying has no free key left and no other model is usable either -> count it as failed
            hd_round_failed.add(hd_stay_model)
            hd_last_model = hd_stay_model
            hd_stay_model = None

        if slot is None and _is_pool_req and HD_RR_ENABLED and hd_round_failed:
            # Every available model answered 503 high demand once = one FAILED ROUND.
            hd_rounds += 1
            _trail(f"round {hd_rounds}/{HD_RR_ROUNDS} failed: every available model said 503 high demand")
            if hd_rounds >= HD_RR_ROUNDS:
                if hd_restarts_used >= HD_RR_RESTARTS:
                    exit_reason = "hd_exhausted"
                    attempt_errors.append(f"{HD_RR_ROUNDS} round-robin rounds failed"
                                          + (f" (and {hd_restarts_used} restart(s) from the priority model)" if hd_restarts_used else "")
                                          + f": every model answered 503 high demand ({hd_total} answers)")
                    _trail("503 high demand: rounds used up -> error to the client")
                    break
                hd_restarts_used += 1
                hd_rounds = 0
                _trail(f"{HD_RR_ROUNDS} rounds failed -> back to the PRIORITY model from the beginning, with its free keys "
                       f"(restart {hd_restarts_used}/{HD_RR_RESTARTS})")
            hd_round_failed.clear()
            hd_model_cnt.clear()
            hd_stay_model = None
            hd_last_model = None                            # next round starts at the priority model, on its next free key
            _cancel_sleep(HD_RR_PAUSE)
            continue

        if slot is None:
            # Nothing usable right now. Is anything merely waiting (RPM window / cooldown) or is all of it dead for today?
            with state_lock:
                now_mono = time.monotonic()
                waits = []
                waits_untried = []        # same, only for slots this request has not used yet
                n_tpm_blocked = 0         # unused slots that only wait for their TOKENS-per-minute budget
                any_waitable = False
                n_cooling = 0
                n_tried_alive = 0
                cand_models = get_active_models()
                _cpk = _pool_key(requested_model)
                if _cpk:
                    _cmem = _pool_members(_cpk)
                    cand_models = [m for m in cand_models if _bk(m["name"]) in _cmem]
                if not _is_pool_req:      # a specific model was requested: only that one is ever picked
                    cand_models = [m for m in cand_models if m["name"] == requested_model] or \
                                  [{"name": requested_model, "rpm": 15 if "flash" in requested_model.lower() else 2,
                                    "rpd": 1500 if "flash" in requested_model.lower() else 50}]
                for m_dict in cand_models:
                    m_name = m_dict["name"]
                    if _block_applies(requested_model) and _is_model_blocked(m_name):
                        continue                      # manually blocked (main auto only, not custom models): never wait for it
                    eff = _effective_rpm(m_dict["rpm"])
                    for k in API_KEYS:
                        # switch ON: slots already used by this request are not waited for again.
                        # switch OFF: they are only LOOKED AT (to tell the user when the soonest slot frees up), never re-sent.
                        _was_tried = (k, m_name) in tried
                        if _was_tried and (_wait_on or not _is_pool_req):
                            continue
                        if (k, m_name) in PERMANENTLY_BROKEN_MODELS or (k, m_name) in img_skip:
                            continue
                        if _is_daily_penalized(k, m_name):
                            continue
                        if not _rpd_available(k, m_name, m_dict["rpd"]):
                            continue
                        # free only when BOTH the 429 cooldown and the RPM window allow it -> take the later one.
                        free_in = 0.0
                        cd = rpm_cooldown.get((k, m_name), 0)
                        if cd > now_mono:
                            free_in = cd - now_mono
                        window = _prune_rpm(k, m_name)          # prune FIRST (a stale window made this loop spin every 0.2 s)
                        if len(window) >= eff:
                            free_in = max(free_in, window[len(window) - eff] + RPM_WINDOW_SECS - now_mono)
                        if _est_tokens:
                            _tf = _tpm_free_in(k, m_name, _m_tpm(m_dict), _est_tokens)
                            if _tf > 0:
                                free_in = max(free_in, _tf)
                                if not _was_tried:
                                    n_tpm_blocked += 1
                        if _was_tried and free_in <= 0:
                            n_tried_alive += 1        # used by this request, failed, not cooling: just not sent again
                            continue
                        any_waitable = True
                        waits.append(max(0.0, free_in))
                        if not _was_tried:
                            waits_untried.append(max(0.0, free_in))
                        if free_in > 0:
                            n_cooling += 1

            if not any_waitable and n_tried_alive and _is_pool_req and not _wait_on:
                exit_reason = "once_done"
                soonest = 0.0
                n_tried_slots = n_tried_alive
                _trail("every free key x model was tried once and none answered -> error to the user (switch 'Wait for soonest free key' is OFF)")
                break
            if not any_waitable:
                print("[EXHAUSTED] All key×model combos are daily-exhausted, blocked or broken.")
                attempt_errors.append("pool: every key×model is daily-exhausted / broken for today (resets at Google reset, 13:30 IST)")
                exit_reason = "all_daily"
                break

            # Some unused slot only waits for its tokens-per-minute budget -> wait for it (<= dashboard limit) even when the
            # dashboard switch is OFF: the request is not failed because of tokens that free up within seconds.
            _tpm_only_wait = bool(n_tpm_blocked and TPM_AUTO_WAIT and not _wait_on)
            if _tpm_only_wait:
                tpm_any = True
            soonest = min(waits_untried) if (_tpm_only_wait and waits_untried) else (min(waits) if waits else 2.0)
            n_tried_slots = len(tried)
            _spec_wait = max(SPECIFIC_MAX_WAIT, _wait_max) if (tpm_wait or _tpm_only_wait) else SPECIFIC_MAX_WAIT
            if not _is_pool_req and soonest > _spec_wait:
                exit_reason = "specific"
                attempt_errors.append(f"specific model: remaining keys cooling down for {soonest:.0f}s -> not waiting")
                break
            if _is_pool_req and not _wait_on and not _tpm_only_wait:
                # DEFAULT: no waiting. Every free key x model was tried once (or nothing was free) -> clear error to the user.
                exit_reason = "once_done" if n_tried_slots else "all_cooling"
                _trail(f"no free key x model left (each was tried once); soonest cooling slot frees in ~{soonest:.0f}s -> error to the user "
                       "(switch 'Wait for soonest free key' is OFF)")
                break
            if _is_pool_req and soonest > _wait_max:
                # switch ON, but even the soonest slot is further away than the limit -> do not wait, clear error
                exit_reason = "soonest_too_far"
                _trail(f"soonest free slot is ~{soonest:.0f}s away (> {int(_wait_max)}s limit) -> error to the user")
                break
            wait_secs = min(soonest + 0.2, 5.0)          # re-check at least every 5 s (a lock may have been released)
            if deadline is not None:
                wait_secs = max(0.05, min(wait_secs, deadline - time.monotonic()))
            _now_ts = time.monotonic()
            if _now_ts - _wait_note_ts >= 10.0:          # one trail line per ~10 s, not hundreds
                _trail(f"all slots busy ({'TPM/RPM' if tpm_any else 'RPM'} cooldown) -> waiting for the soonest free slot, free in ~{soonest:.0f}s (limit {int(_wait_max)}s)")
                _wait_note_ts = _now_ts
            _cancel_sleep(wait_secs)
            continue

        k_idx, m_idx, key, model = slot
        actual_model = model["name"]
        if not _is_pool_req or not _wait_on:
            # specific model, or the "wait for soonest free key" switch is OFF: every (key, model) slot gets exactly ONE
            # attempt per request, never a second one.
            tried.add((key, actual_model))
        data["model"] = actual_model
        _trail(f"sent to {actual_model} (key …{key[-4:]})")

        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json"
        }
        url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

        try:
            _rt = _read_timeout(actual_model, _is_pool_req)
            resp = _post_cancellable(url, json=prepare_payload(data, actual_model), headers=headers, stream=True, timeout=(GEMINI_CONNECT_TIMEOUT, _rt))
            resp = _heal_signature(resp, url, headers, data, actual_model, _rt)
            if resp.status_code != 200:
                _drain_close(resp)        # error answers are small: read + close now (stream=True otherwise keeps the socket open)
                with state_lock:
                    _tpm_refund(key, actual_model, _est_tokens)      # Google did not take it: its tokens are free again
            last_resp = resp

            if resp.status_code == 200:
                with state_lock:
                    tpm_total[(key, actual_model)] = tpm_total.get((key, actual_model), 0) + _est_tokens

                # Pin this conversation to this exact (key, model) so that
                # if the assistant's reply contains a tool call, the NEXT
                # request (the tool result) lands back on the same slot and
                # its thought_signature still validates.
                remember_sticky_slot(client_id, key, actual_model)
                if hasattr(g, "log_entry"):
                    g.log_entry["status"] = f"200 Success ({actual_model})"
                    g.log_entry["model"] = actual_model
                    g.log_entry["route"] = "Gemini key …" + key[-4:] + " (round-robin pool)" + " → " + actual_model
                with state_lock:
                    metrics["successful_api_calls"] += 1
                    _record_rpd_success(key, actual_model)
                    safe_key = key[:5] + "..." + key[-5:]
                    metrics["usage_by_key"].setdefault(safe_key, {})
                    metrics["usage_by_key"][safe_key][actual_model] = \
                        metrics["usage_by_key"][safe_key].get(actual_model, 0) + 1

                return _finalize_success_response(resp, is_responses_api, actual_model, client_stream_requested)

            elif resp.status_code in [429, 403]:
                err_text = ""
                try: err_text = resp.text.lower()
                except: pass

                if resp.status_code == 403 and not any(w in err_text for w in ("quota", "exhaust", "rate", "limit")):
                    # 403 without any quota wording = invalid / leaked / not-allowed key. It is NOT a rate limit: no RPM/RPD
                    # bookkeeping, just pause this key+model 10 min and say exactly what Google answered.
                    with state_lock:
                        PENALTY_ERR[(key, actual_model)] = {"ts": time.time(), "status": 403, "text": str(resp.text)[:6000]}
                        _apply_rpm_cooldown(key, actual_model, seconds=600)
                    tried.add((key, actual_model))
                    attempt_errors.append(f"403 {actual_model} (…{key[-4:]}): key/permission problem (not a rate limit) | {_short_err(err_text, 200)}")
                    _trail(f"403 {actual_model} (key …{key[-4:]}) key/permission error -> this key paused 10 min")
                    continue
                with state_lock:
                    metrics["rate_limit_hits"] += 1
                    kind = _handle_429(key, actual_model, err_text, raw=resp.text, status=resp.status_code)
                    if kind == "daily":
                        metrics["daily_limits_hit"] = metrics.get("daily_limits_hit", 0) + 1
                        # A confirmed daily/quota block is the ONLY reason a
                        # combo is permanently excluded for this request --
                        # every other failure kind below gets more chances.
                        tried.add((key, actual_model))
                    else:
                        metrics["rpm_cooldowns_applied"] = metrics.get("rpm_cooldowns_applied", 0) + 1
                        # RPM-style cooldown only: NOT excluded. Its own
                        # cooldown timer keeps acquire_next_slot from
                        # re-picking it until the cooldown actually clears,
                        # after which it's fair game again on a later pass.
                        cooled_429.add((key, actual_model))
                    _tpm_note = ""
                    if kind == "tpm" and TPM_AUTO_WAIT:
                        tpm_any = True
                        _lim = _quota_limit_value(err_text)
                        _cd_left = max(0, int(rpm_cooldown.get((key, actual_model), 0) - time.monotonic()))
                        _n_hit = tpm_hits[(key, actual_model)] = tpm_hits.get((key, actual_model), 0) + 1
                        if _lim is not None and (_lim == 0 or (_est_tokens and _est_tokens >= _lim)):
                            # this request is bigger than the model's whole per-minute token limit (or the limit is 0 on this
                            # tier): waiting can never help -> this model is dropped for this request, the others go on
                            for _k in API_KEYS:
                                tried.add((_k, actual_model))
                                dead_slots.add((_k, actual_model))
                            _tpm_note = f" | request (~{_est_tokens:,} tokens) is not below the model's TPM limit {_lim:,} -> {actual_model} dropped for this request"
                        elif _n_hit >= max(1, TPM_RETRIES_PER_SLOT):
                            tried.add((key, actual_model))
                            dead_slots.add((key, actual_model))
                            _tpm_note = f" | TPM hit {_n_hit}x on this slot -> not retried again in this request"
                        else:
                            tpm_wait = True
                            _tpm_note = f" | Google asks ~{_cd_left}s -> cooldown set, will wait for the soonest slot (<= {int(_wait_max)}s)"
                        if tpm_wait:
                            # slots that were only cooling down (RPM / TPM 429) are not lost: they are usable again after their cooldown
                            tried.difference_update(cooled_429 - dead_slots)
                    elif tpm_wait and kind != "daily":
                        tried.discard((key, actual_model))        # (specific-model requests add every sent slot to `tried`)
                        if (key, actual_model) in dead_slots:
                            tried.add((key, actual_model))

                if resp.status_code == 403 and kind != "daily" and not any(w in err_text for w in ("quota", "exhaust", "rate", "limit")):
                    # a real 403 (invalid / leaked / not allowed key) is not a rate limit: do not retry this combo in this request
                    tried.add((key, actual_model))
                print(f"[429] key=…{key[-6:]} model={actual_model} → instantly switching to next key/model")
                _trail(f"429 {actual_model} (key …{key[-4:]}) {kind}-limit{_ctx_note}{_tpm_note} -> next slot")
                attempt_errors.append(f"429 {actual_model} (…{key[-4:]}): {kind}-limit{_ctx_note} | {_short_err(err_text, 220)}")
                continue  # instantly retry with the next best slot

            elif resp.status_code in (500, 502, 503, 504, 408, 401):
                # Google's own transient overload ("model currently
                # experiencing high demand") -- NOT a quota problem, so this
                # must never trigger a daily block. Give this exact combo a
                # short breather (so it isn't hammered again on the very
                # next iteration) and let round-robin move on to other
                # combos; it becomes eligible again once the breather ends,
                # up to MAX_ATTEMPTS_PER_COMBO total tries for this request.
                _hd_text = ""
                try: _hd_text = resp.text
                except: pass
                if HD_RR_ENABLED and _is_pool_req and _is_high_demand_503(resp.status_code, _hd_text):
                    # 503 HIGH DEMAND: ONLY this key is paused for this model (_hd503_secs()); its other keys stay usable.
                    # THIS request goes on to the NEXT model; in the next round this model is tried again with its next free key.
                    with state_lock:
                        _apply_rpm_cooldown(key, actual_model, seconds=_hd503_secs())
                    tried.discard((key, actual_model))      # allowed again in a later round (the cooldown still protects it)
                    _same = _hd_note_503(actual_model)
                    _nx = (f"same model, next key (try {hd_model_cnt.get(_bk(actual_model), 0) + 1}/{HD_SAME_MODEL_TRIES})"
                           if _same else "next model")
                    attempt_errors.append(f"503 {actual_model} (…{key[-4:]}): high demand -> this key paused {_hd503_label()}, {_nx}")
                    _trail(f"503 high demand on {actual_model} (key …{key[-4:]}) -> this key paused {_hd503_label()}, {_nx}")
                    continue
                _hd_hit = False
                _is_hd = _is_high_demand_503(resp.status_code, _hd_text)
                with state_lock:
                    n = attempt_counts.get((key, actual_model), 0) + 1
                    attempt_counts[(key, actual_model)] = n
                    # "high demand" = Google is busy for THIS key+model right now: pause only this pair for
                    # the dashboard 503 cooldown (default 4 min). The model stays open for every other key, so keys that still work keep
                    # serving it. Other 5xx errors keep the short 20-120 s breather.
                    _cd_secs = _hd503_secs() if _is_hd else (600 if resp.status_code == 401 else min(20 * n, 120))
                    _apply_rpm_cooldown(key, actual_model, seconds=_cd_secs)
                    print(f"[{resp.status_code}] model={actual_model} key=…{key[-6:]} "
                          f"server error #{n} -> cooldown {_cd_secs}s (this key only), trying other combos first")
                    if _is_hd:
                        if _is_pool_req:
                            _hd_hit = False      # auto mode: NO model-wide block any more, only this key is paused
                        else:
                            # the user chose this model: 2x "high demand" -> give the error back to the user
                            hd_req[actual_model] = hd_req.get(actual_model, 0) + 1
                            _hd_hit = hd_req[actual_model] >= HD503_STRIKES
                attempt_errors.append(f"{resp.status_code} {actual_model} (…{key[-4:]}): server overloaded/unavailable")
                if _is_hd and _is_pool_req:
                    _trail(f"503 high demand on {actual_model} (key …{key[-4:]}) -> only this key is paused for this model for {_hd503_label()}")
                if _hd_hit and _is_pool_req:
                    _trail(f"503 high demand x{HD503_STRIKES} on {actual_model} -> blocked for auto for {_hd503_label()}")
                    attempt_errors.append(f"{actual_model} blocked for auto {_hd503_label()} (2x 503 high demand)")
                elif _hd_hit:
                    _trail(f"503 high demand x{HD503_STRIKES} on {actual_model} (chosen by the user) -> error returned")
                    with state_lock:
                        metrics["failed_requests"] += 1
                    if hasattr(g, "log_entry"):
                        g.log_entry["error_detail"] = (f"{actual_model}: 503 high demand {HD503_STRIKES}x -> returned to the user (model was chosen by name) | "
                                                       + " || ".join(attempt_errors[-3:]))
                    excluded = ['content-encoding','content-length','transfer-encoding','connection']
                    out_headers = [(n_, v_) for n_, v_ in resp.raw.headers.items() if n_.lower() not in excluded]
                    return Response(resp.content, 503, out_headers)
                continue

            elif resp.status_code in [400, 404]:
                err_text = ""
                try: err_text = resp.text.lower()
                except: pass

                # Two different kinds of 400 need different handling:
                #
                # 1. Payload/compatibility errors ("Interactions API" only,
                #    missing thought_signature, etc.) mean THIS MODEL cannot
                #    be used through this chat/completions-style proxy at
                #    all -- retrying it will just fail again, forever, and
                #    without this fix it silently got re-picked every time
                #    because the old code only ever removed models from the
                #    unused DYNAMIC_MODELS list, never from MODELS (the env
                #    pool that auto mode actually uses).
                #
                # 2. Genuine bad-request errors caused by the request body
                #    itself (bad JSON, unsupported field, etc.) would repeat
                #    on every model/key too, but are not model-specific --
                #    those should not silently disable a model, so we only
                #    hard-disable the model on the known compatibility
                #    signatures below and otherwise just move on and let the
                #    request fail after trying a couple of other slots.
                if resp.status_code == 404 and ("no longer available" in err_text
                                                or "is not found" in err_text
                                                or "not found for api version" in err_text):
                    with state_lock:
                        # ONE 404 no longer removes the model for every key until a restart: only this key is paused
                        # 30 min; when 2 DIFFERENT keys report it, all keys are paused 30 min (it then re-checks itself).
                        _404_KEYS.setdefault(actual_model, set()).add(key)
                        _apply_rpm_cooldown(key, actual_model, seconds=1800)
                        if len(_404_KEYS[actual_model]) >= 2:
                            for _k in API_KEYS:
                                _apply_rpm_cooldown(_k, actual_model, seconds=1800)
                    tried.add((key, actual_model))
                    print(f"[404] {actual_model} reported 'not found' by key …{key[-6:]} -> this key paused 30 min")
                    attempt_errors.append(f"404 {actual_model} (…{key[-4:]}): Google says model not found -> this key paused 30 min | {_short_err(err_text, 160)}")
                    continue

                model_is_incompatible = any(sig in err_text for sig in [
                    "interactions api",   # genuinely model-level. NOT thought_signature /
                                          # unsupported: those are per-request problems and
                                          # used to permanently ban healthy models.
                ])

                if model_is_incompatible:
                    with state_lock:
                        # Disable this model for THIS key permanently for the
                        # rest of the process lifetime (until restart/redeploy)
                        # -- it will never succeed on this key, so don't waste
                        # future requests retrying it. midnight-IST-style
                        # cooldown doesn't apply here since the problem isn't
                        # rate limiting, it's a hard incompatibility.
                        PERMANENTLY_BROKEN_MODELS.add((key, actual_model))
                        metrics["failed_requests"] += 1
                    print(f"[400 INCOMPATIBLE] key=…{key[-6:]} model={actual_model} "
                          f"does not work via this proxy shape → disabled for this key, switching instantly")
                    attempt_errors.append(f"400 {actual_model} (…{key[-4:]}): incompatible with this proxy shape "
                                           f"-> permanently disabled for this key")
                elif resp.status_code == 400 and ((has_images and not images_stripped and image_fix.is_image_error(err_text))
                                                  or (image_fix.is_capability_error(err_text) and len(cap_fail_models) < 3)):
                    # The MODEL (not the request) cannot handle this input (e.g. gemini-4-hydrogen + image):
                    # skip it on every key for this request and forward to the next model that supports it.
                    _is_img = has_images and not images_stripped and image_fix.is_image_error(err_text)
                    if not _is_img:
                        cap_fail_models.add(actual_model)
                    _skip_model_this_request(actual_model)
                    attempt_errors.append(f"400 {actual_model} (…{key[-4:]}): model cannot take this "
                                          f"{'image' if _is_img else 'input'} -> forwarded to another model | {_short_err(err_text, 160)}")
                    _trail(f"400 {actual_model}: cannot take this {'image' if _is_img else 'input'} -> trying another model")
                    if not _is_pool_req:
                        # the client named this model: still serve the request, from the pool
                        requested_model = "auto"
                        _is_pool_req = True
                        _trail("named model unsupported for this input -> switching to auto pool")
                    if _is_img:
                        img_fail_models.add(actual_model)
                        if len(img_fail_models) >= 2:
                            # two different models both refuse the picture -> the picture itself is bad. Last resort:
                            # replace it by a text note so the agent can go on, and give those models another chance.
                            n_str = image_fix.strip_images(data, "no model accepted it")
                            images_stripped, has_images = True, False
                            tried.difference_update(img_skip)
                            img_skip.clear()
                            _trail(f"{n_str} image(s) rejected by {len(img_fail_models)} models -> removed, retrying text-only")
                            if hasattr(g, "log_entry"):
                                g.log_entry["error_detail"] = f"{n_str} image(s) could not be processed by any model and were removed"
                    continue
                else:
                    tried.add((key, actual_model))
                    print(f"[{resp.status_code}] model={actual_model} bad request, trying next combo...")
                    attempt_errors.append(f"{resp.status_code} {actual_model} (…{key[-4:]}): {_why(resp.status_code, err_text, actual_model)} | {_short_err(err_text, 220)}")
                    # The same 400 on two different slots means the REQUEST itself is wrong, not the key/model:
                    # return it to the client now instead of trying every key x model x 3 passes (that used to be ~60 calls).
                    if resp.status_code == 400:
                        sig = re.sub(r"\d+", "#", err_text)[:160]
                        bad_400[sig] = bad_400.get(sig, 0) + 1
                        if bad_400[sig] >= 2:
                            if hasattr(g, "log_entry"):
                                g.log_entry["error_detail"] = f"bad request (same 400 on {bad_400[sig]} slots, stopped early): {' || '.join(attempt_errors[-2:])}"
                            excluded = ['content-encoding','content-length','transfer-encoding','connection']
                            out_headers = [(n, v) for n, v in resp.raw.headers.items() if n.lower() not in excluded]
                            return Response(resp.content, 400, out_headers)
                continue  # instantly try the next key/model regardless

            else:
                with state_lock:
                    metrics["failed_requests"] += 1
                err_text = ""
                try: err_text = resp.text[:200]
                except: pass
                if hasattr(g, "log_entry"):
                    g.log_entry["error_detail"] = (
                        f"{resp.status_code} {actual_model} (…{key[-4:]}): {_why(resp.status_code, err_text, actual_model)} | {_short_err(err_text, 300)}"
                        + (f" | earlier attempts: {' || '.join(attempt_errors[-4:])}" if attempt_errors else "")
                    )
                excluded = ['content-encoding','content-length','transfer-encoding','connection']
                out_headers = [(n, v) for n, v in resp.raw.headers.items() if n.lower() not in excluded]
                return Response(resp.content, resp.status_code, out_headers)

        except RequestCancelled:
            return _cancel_response()
        except Exception as e:
            print(f"[ERROR] key=…{key[-6:]} model={actual_model}: {e}")
            # Network-level failure (e.g. read timeout) -- same treatment as
            # a 503: transient, not quota-related, never a daily block.
            attempt_errors.append(f"EXC {actual_model} (…{key[-4:]}): {str(e)[:150]}")
            with state_lock:
                _tpm_refund(key, actual_model, _est_tokens)
                n = attempt_counts.get((key, actual_model), 0) + 1
                attempt_counts[(key, actual_model)] = n
                _is_to = isinstance(e, (requests.exceptions.Timeout, requests.exceptions.ConnectionError))
                if HD_RR_ENABLED and _is_pool_req and _is_to:
                    # a hung / timed-out answer = the model is overloaded: treat it EXACTLY like a 503 high demand
                    # (this key paused for the dashboard 503 cooldown, request goes to the NEXT model, round robin rules apply)
                    _apply_rpm_cooldown(key, actual_model, seconds=_hd503_secs())
                else:
                    _apply_rpm_cooldown(key, actual_model, seconds=min(20 * n, 120))
            if HD_RR_ENABLED and _is_pool_req and _is_to:
                tried.discard((key, actual_model))
                _same = _hd_note_503(actual_model)
                _trail(f"timeout/network error on {actual_model} (key …{key[-4:]}) -> treated as high demand, this key paused "
                       f"{_hd503_label()}, " + ("same model, next key" if _same else "next model"))
            continue

    # Every key×model combo was tried (or the pool is genuinely exhausted / cooling down).
    # LAST RESORT: answer through WebAI (cookies). Keys were tried first, always.
    keys_report = " || ".join(attempt_errors[-6:]) if attempt_errors else "no key/model combo was usable (pool empty?)"
    _trail("Gemini keys could not serve this -> trying WebAI fallback")
    fb_resp, fb_info = webai_fallback(data, is_responses_api, client_stream_requested)
    if fb_resp is not None:
        with state_lock:
            metrics["webai_fallback_calls"] = metrics.get("webai_fallback_calls", 0) + 1
        if hasattr(g, "log_entry"):
            g.log_entry["status"] = f"200 Success (web fallback: {fb_info})"
            g.log_entry["model"] = f"web:{fb_info}"
            g.log_entry["route"] = f"Gemini keys FAILED → WebAI fallback (account '{getattr(g, 'webai_account', '?')}', model {fb_info})"
            g.log_entry["error_detail"] = f"Gemini keys could not serve this -> answered by WebAI ({fb_info}). Why keys failed: {keys_report}"
            g.log_entry["attempts"] = attempt_errors[-20:]
        print(f"[WEBAI FALLBACK] served by {fb_info}")
        return fb_resp

    with state_lock:
        metrics["failed_requests"] += 1

    error_summary = keys_report
    if hasattr(g, "log_entry"):
        g.log_entry["error_detail"] = f"exhausted after {len(attempt_errors)} attempt(s): {error_summary} || {fb_info}"
        g.log_entry["attempts"] = attempt_errors[-20:] + [fb_info]
        g.log_entry["route"] = "Gemini key pool → all failed; WebAI fallback NOT used"

    if not _is_pool_req and last_resp is not None:
        # specific model, every key tried once: hand the client the real (last) Google error
        excluded = ['content-encoding', 'content-length', 'transfer-encoding', 'connection']
        out_headers = [(n, v) for n, v in last_resp.raw.headers.items() if n.lower() not in excluded]
        return Response(last_resp.content, last_resp.status_code, out_headers)

    if hd_total > 0 and exit_reason in ("once_done", "all_cooling", "soonest_too_far"):
        exit_reason = "hd_exhausted"         # the keys are only paused because Google said 503 high demand
    if exit_reason == "hd_exhausted":
        msg = (f"Google says 'high demand' (503) for every available model and free key ({hd_total} attempts, "
               f"{hd_rounds + hd_restarts_used * HD_RR_ROUNDS} full round(s)"
               + (f", {hd_restarts_used} restart(s) from the priority model" if hd_restarts_used else "")
               + "). This is Google's capacity, not your quota. Please retry in a moment.")
        if hasattr(g, "log_entry"):
            g.log_entry["error_detail"] = f"models_high_demand: {msg} || " + " || ".join(attempt_errors[-3:])
        return Response(json.dumps({"error": {"message": msg, "type": "server_error", "code": "models_high_demand",
                                              "retry_after_seconds": 20,
                                              "details": attempt_errors[-6:] + [fb_info]}}),
                        503, {"Content-Type": "application/json", "Retry-After": "20"})
    if exit_reason in ("once_done", "all_cooling", "soonest_too_far"):
        _sn = int(soonest) + 1
        _tpm_msg = (" Cause: Google's TOKENS-per-minute (TPM) limit of the models (not the request limit)." if tpm_any else "")
        if exit_reason == "once_done":
            msg = (f"All free keys and models were tried once and every one failed or is rate-limited"
                   + (f" (last errors: {' | '.join(attempt_errors[-3:])})" if attempt_errors else "")
                   + (f". The soonest slot frees up in about {_sn}s." if soonest > 0 else ".")
                   + _tpm_msg + " Please retry shortly. (Dashboard switch 'Wait for soonest free key' is OFF.)")
            code = "all_slots_tried_once"
        elif exit_reason == "all_cooling":
            msg = (f"All keys and models are cooling down (rate limit) right now. The soonest one frees up in about {_sn}s. "
                   + _tpm_msg + " Please retry then. (Dashboard switch 'Wait for soonest free key' is OFF, so the request was not held.)")
            code = "all_slots_cooling"
        else:
            msg = (f"All keys and models are cooling down. The soonest one frees up in about {_sn}s, which is longer than the "
                   f"{int(_wait_max)}s wait limit, so the request was not held. Please retry in about {_sn}s." + _tpm_msg)
            code = "soonest_slot_too_far"
        code_retry = max(1, min(_sn, 600))
        if hasattr(g, "log_entry"):
            g.log_entry["error_detail"] = f"{code}: {msg}"
        return Response(json.dumps({"error": {"message": msg, "type": "rate_limit_error", "code": code,
                                              "retry_after_seconds": code_retry,
                                              "details": attempt_errors[-6:] + [fb_info]}}),
                        429, {"Content-Type": "application/json", "Retry-After": str(code_retry)})
    if exit_reason == "deadline":
        msg = (f"No key answered within {int(REQUEST_MAX_SECS)}s (all keys were RPM-busy / cooling down). "
               "Please retry in a minute.")
        code, retry_after = "keys_busy_timeout", 30
    else:
        msg = ("All API keys are daily-limited for every model (RPD exhausted / blocked). "
               "Daily limits reset at Google's reset (13:30 IST).")
        code, retry_after = "all_keys_daily_exhausted", 600
    return Response(json.dumps({
        "error": {
            "message": msg,
            "type": "rate_limit_error",
            "code": code,
            "details": attempt_errors[-6:] + [fb_info]
        }
    }), 429, {"Content-Type": "application/json", "Retry-After": str(retry_after)})

# ─── Audio Transcription ──────────────────────────────────────────────────────
@app.route('/v1/audio/transcriptions', methods=['POST', 'OPTIONS'])
def proxy_transcriptions():
    if request.method == 'OPTIONS':
        return Response(status=200)
    if 'file' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files['file']
    b64_audio = base64.b64encode(file.read()).decode('utf-8')
    mime_type = file.content_type or "audio/wav"

    payload = {
        "contents": [{"parts": [
            {"inlineData": {"mimeType": mime_type, "data": b64_audio}},
            {"text": "Transcribe the following audio accurately."}
        ]}],
        "generationConfig": {"temperature": 0.0}
    }

    TRANSCRIBE_MODEL = os.environ.get("TRANSCRIBE_MODEL", "gemini-3.5-flash")
    if BLOCK_NAMED_TOO and _is_model_blocked(TRANSCRIBE_MODEL):
        return jsonify({"error": {"message": f"Transcription model '{TRANSCRIBE_MODEL}' is temporarily blocked by the admin.",
                                  "type": "model_blocked"}}), 429
    for key in API_KEYS:
        if _is_daily_penalized(key, TRANSCRIBE_MODEL):
            continue
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{TRANSCRIBE_MODEL}:generateContent"
            resp = requests.post(url, json=payload, headers={"x-goog-api-key": key}, timeout=60)     # key in a header, not in the URL (see refresh_models_loop)
            if resp.status_code == 200:
                with state_lock:
                    metrics["successful_api_calls"] += 1
                result = resp.json()
                try:
                    text = result['candidates'][0]['content']['parts'][0]['text']
                    return jsonify({"text": text.strip()})
                except KeyError:
                    return jsonify({"error": "Failed to parse transcription"}), 500
            elif resp.status_code in [429, 403]:
                with state_lock:
                    metrics["rate_limit_hits"] += 1
                continue
        except Exception as e:
            print(f"[TRANSCRIPTION ERROR] {e}")
            continue

    return jsonify({"error": {"message": "All keys exhausted for transcription.", "type": "rate_limit"}}), 429

# ─── Context length (answers client probes, so clients need no manual setting) ─
# Agents like Hermes ask the server for the model's context window: first the
# Ollama-style POST /api/show (+ GET /api/tags), and they also read
# context_length from /v1/models. Without an answer they fall back to a guess.
# Set env CONTEXT_LENGTH to change the advertised value (default 250000).
CONTEXT_LENGTH = int(os.environ.get("CONTEXT_LENGTH", "250000"))

def _with_ctx(items):
    return [{**m, "context_length": CONTEXT_LENGTH, "context_window": CONTEXT_LENGTH,
             "max_model_len": CONTEXT_LENGTH} for m in items]

@app.route('/api/show', methods=['GET', 'POST', 'OPTIONS'])
def ollama_show():
    if request.method == 'OPTIONS':
        return Response(status=200)
    body = request.get_json(silent=True) or {}
    name = body.get("model") or body.get("name") or request.args.get("model") or "auto"
    if hasattr(g, "log_entry"):
        g.log_entry["route"] = f"Ollama-style probe answered by router (context_length={CONTEXT_LENGTH}, model={name})"
        g.log_entry["model"] = name
    return jsonify({
        "license": "", "modelfile": "", "template": "",
        "parameters": f"num_ctx {CONTEXT_LENGTH}",
        "details": {"parent_model": "", "format": "api", "family": "gemini", "families": ["gemini"],
                    "parameter_size": "", "quantization_level": ""},
        "model_info": {"general.architecture": "gemini", "general.basename": name,
                       "gemini.context_length": CONTEXT_LENGTH},
        "capabilities": ["completion", "tools", "vision"],
    })

@app.route('/api/tags', methods=['GET', 'OPTIONS'])
def ollama_tags():
    if request.method == 'OPTIONS':
        return Response(status=200)
    if hasattr(g, "log_entry"):
        g.log_entry["route"] = "Ollama-style probe answered by router (model list)"
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    names = ["auto"] + [p["name"] for p in list(CUSTOM_POOLS.values())] + [m["name"] for m in get_active_models()]
    return jsonify({"models": [{
        "name": n, "model": n, "modified_at": now, "size": 0, "digest": "",
        "details": {"parent_model": "", "format": "api", "family": "gemini", "families": ["gemini"],
                    "parameter_size": "", "quantization_level": ""}} for n in names]})

# ─── Models List ──────────────────────────────────────────────────────────────
@app.route('/v1/models', methods=['GET', 'OPTIONS'])
def proxy_models():
    if request.method == 'OPTIONS':
        return Response(status=200)
    now = int(time.time())
    _pools = [{"id": p["name"], "object": "model", "created": now, "owned_by": "custom"} for p in list(CUSTOM_POOLS.values())]
    with dynamic_models_lock:
        if OPENAI_MODELS_LIST:
            return jsonify({"object": "list", "data": _with_ctx(list(OPENAI_MODELS_LIST) + _pools)})
    data = [{"id": m["name"], "object": "model", "created": now, "owned_by": "google"}
            for m in get_active_models()]
    return jsonify({"object": "list", "data": _with_ctx(data + _pools)})

# ─── Add key/model dynamically ────────────────────────────────────────────────
@app.route('/add', methods=['POST'])
def add_key_model():
    if request.headers.get("Authorization") != f"Bearer {os.environ.get('PASSWORD','')}":
        return jsonify({"error": "Unauthorized"}), 401
    data = request.json
    new_key_added   = False
    new_model_added = False
    added_key       = None
    added_model     = None

    with state_lock:
        if "key" in data and data["key"] not in API_KEYS:
            API_KEYS.append(data["key"])
            new_key_added = True
            added_key = data["key"]
        if "model" in data and "rpm" in data:
            _ex = next((m for m in MODELS if _bk(m["name"]) == _bk(data["model"])), None)
            _rpd_new = int(data["rpd"]) if "rpd" in data else (_ex["rpd"] if _ex else 500)
            new_model_added = _cfg_save(_ex["name"] if _ex else _cfg_clean_name(data["model"]) or data["model"],
                                        int(data["rpm"]), _rpd_new)      # saved -> survives restarts
            added_model = data["model"]

    test_results = []

    # ── Auto-test: new KEY → test it against every current model ──────────────
    if new_key_added:
        print(f"[ADD KEY] New key added (…{added_key[-6:]}), auto-testing against all {len(MODELS)} models...")
        for m_idx, model in enumerate(MODELS):
            question = _question_for_model_idx(m_idx)
            result = _test_single_combo(added_key, model["name"], question)
            test_results.append(result)
            status_str = "✅ OK" if result["ok"] else f"❌ {result['status']}"
            print(f"  [ADD KEY TEST] key=…{added_key[-6:]} model={model['name']} → {status_str} ({result['ms']}ms)")

    # ── Auto-test: new MODEL → test every existing key against it ─────────────
    if new_model_added:
        # find the index of the newly added model for question assignment
        new_m_idx = next((i for i, m in enumerate(MODELS) if m["name"] == added_model), len(MODELS) - 1)
        question  = _question_for_model_idx(new_m_idx)
        print(f"[ADD MODEL] New model '{added_model}' added, auto-testing against all {len(API_KEYS)} keys...")
        for key in API_KEYS:
            # skip the key that was just added to avoid double-testing the
            # (new_key, new_model) combo — it was already covered above
            if new_key_added and key == added_key:
                continue
            result = _test_single_combo(key, added_model, question)
            test_results.append(result)
            status_str = "✅ OK" if result["ok"] else f"❌ {result['status']}"
            print(f"  [ADD MODEL TEST] key=…{key[-6:]} model={added_model} → {status_str} ({result['ms']}ms)")

    ok_count = sum(1 for r in test_results if r["ok"])
    return jsonify({
        "status": "success",
        "keys_count": len(API_KEYS),
        "models": MODELS,
        "new_key_added": new_key_added,
        "new_model_added": new_model_added,
        "auto_test": {
            "total": len(test_results),
            "ok": ok_count,
            "failed": len(test_results) - ok_count,
            "results": test_results,
        }
    })

@app.route('/status', methods=['GET'])
@requires_browser_auth
def get_status():
    now = time.time()
    now_mono = time.monotonic()
    with state_lock:
        penalized = {f"{k[:5]}...{k[-5:]}|{m}": round((ts-now)/60,1)
                     for (k,m),ts in key_daily_penalty.items() if ts > now}
        cooldowns = {f"{k[:5]}...{k[-5:]}|{m}": round(ts-now_mono,1)
                     for (k,m),ts in rpm_cooldown.items() if ts > now_mono}
        broken = [f"{k[:5]}...{k[-5:]}|{m}" for (k,m) in PERMANENTLY_BROKEN_MODELS]
    return jsonify({
        "metrics": metrics,
        "active_keys": len(API_KEYS),
        "daily_penalized_keys_minutes_left": penalized,
        "rpm_cooldowns_seconds_left": cooldowns,
        "permanently_broken_key_model_pairs": broken,
        "model_blocks": _model_blocks_view(),
        "models": get_active_models()
    })

@app.route('/ping')
@app.route('/healthz')
def ping():
    return "OK", 200

# ─── /api/web/v1 : ONLY WebAI-to-API (separate from the Gemini key router) ────
# Mapping (so it works as an OpenAI base_url):
#   /api/web/v1/chat/completions  -> /v1/chat/completions of the least-busy WebAI account (one process per Gemini account, see webai_pool.py)
#   /api/web/v1/models            -> /v1/models of one logged-in account
#   /api/web/v1/ui/...            -> /ui/... of one account   (cookie page: /api/web/v1/ui/auth = add / remove accounts)
#   /api/web/v1/docs|redoc|openapi.json|health|ready|translate -> same path upstream
# Auth: "Authorization: Bearer <PASSWORD>" (API clients) OR browser Basic auth
# (password field = PASSWORD) so the dashboard opens in a browser.
# WebAI-to-API itself has no caller auth, so keep it bound to localhost.
WEBAPI_PREFIX = "/api/web/v1"
WEBAI_URL = os.environ.get("WEBAI_URL", "http://127.0.0.1:6969").rstrip("/")
_WEBAPI_ROOT_PATHS = ("ui", "docs", "redoc", "openapi.json", "health", "ready",
                      "translate", "favicon.ico")
_WEBAPI_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
               "content-encoding", "authorization", "accept-encoding"}
_WEBAPI_REWRITE_RE = re.compile(
    r"(?P<pre>[\"'(=\s])/(?P<seg>ui|v1|docs|redoc|openapi\.json|health|ready|translate|favicon\.ico)"
    r"(?=[/\"')?#\s]|$)")

def _webapi_authorized() -> bool:
    expected = os.environ.get("PASSWORD", "")
    if not expected:
        return False
    if _auth_locked_secs():
        return False
    h = request.headers.get("Authorization", "")
    if _pw_eq(h, f"Bearer {expected}"):
        _auth_succeeded()
        return True
    auth = request.authorization
    if auth and _pw_eq(auth.password or "", expected):
        _auth_succeeded()
        return True
    if h:
        _auth_failed()
    return False

def _webapi_rewrite_text(text: str) -> str:
    # dashboard pages use absolute paths (/ui/..., /v1/...) -> keep them under the prefix
    def _sub(m):
        seg = m.group("seg")
        return f'{m.group("pre")}{WEBAPI_PREFIX}' + ("" if seg == "v1" else f"/{seg}")
    return _WEBAPI_REWRITE_RE.sub(_sub, text)

def _webapi_rewrite_location(loc: str) -> str:
    return _webapi_rewrite_text(" " + loc)[1:] if loc.startswith("/") else loc

# /api/web/v1/ui/auth : paste-cookies page (cookies kept in MongoDB, auto-refreshed values synced back).
# Registered BEFORE the catch-all proxy below; exact routes win over <path:sub>.
try:
    if not WEBAI_ENABLED:
        raise RuntimeError("WEBAI_ENABLED=0")
    import webai_cookies
    webai_cookies.register(app, _webapi_authorized, WEBAPI_PREFIX, WEBAI_URL)
except Exception as _e:  # pymongo missing etc. -> proxy still works, only the paste page is lost
    print(f"[webai-cookies] disabled: {_e}", flush=True)


def _webapi_fix_body(raw: bytes) -> bytes:
    """WebAI-to-API accepts only {"type":"text"} and {"type":"file","file":{filename,file_data}} content parts.
    OpenAI clients (the exam-fix job) send {"type":"image_url"} -> 422 "Input should be a valid string".
    Convert image_url -> file part (data URL), so the paper image reaches Gemini. Anything else is left untouched."""
    try:
        body = json.loads(raw.decode("utf-8"))
        changed = False
        n = 0
        for m in (body.get("messages") or []):
            c = m.get("content")
            if not isinstance(c, list):
                continue
            new = []
            for part in c:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    u = part.get("image_url")
                    u = u.get("url") if isinstance(u, dict) else u
                    if isinstance(u, str) and u.startswith("data:"):
                        mime = u[5:].split(";", 1)[0] or "image/jpeg"
                        ext = {"image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(mime, "jpg")
                        n += 1
                        new.append({"type": "file", "file": {"filename": f"image_{n}.{ext}", "file_data": u}})
                        changed = True
                        continue
                    changed = True          # remote url cannot be used by WebAI -> drop it
                    continue
                if isinstance(part, dict) and part.get("type") in ("input_text", "output_text"):
                    part = {"type": "text", "text": part.get("text", "")}
                    changed = True
                new.append(part)
            m["content"] = new
        return json.dumps(body, ensure_ascii=False).encode("utf-8") if changed else raw
    except Exception:
        return raw

import webapi_param_fix

WEBAI_REQUIRE_AUTH = os.environ.get("WEBAI_REQUIRE_AUTH", "0") == "1"   # 1 = never answer from a logged-out (anonymous) WebAI instance
ANON_TAG = "NOT LOGGED IN - answered anonymously, NOT saved in the Gemini account (cookies expired? re-paste at /api/web/v1/ui/auth)"
WEBAPI_READ_TIMEOUT = float(os.environ.get("WEBAPI_READ_TIMEOUT", "600"))   # seconds WebAI may take to answer (lower = hung accounts are given up sooner)


def _webapi_request(method, url, params, body, headers, slot, is_chat, stream=True, log=None):
    """One request to a WebAI account with two self-healing steps for chat requests:
      * unknown model  -> retried with a model the account really has (webapi_model_fix)
      * unsupported parameter (422/400 naming a field) -> the field is removed and the request is retried at once;
        once that works the field is remembered and skipped up front on every later request (webapi_param_fix)
    Returns the final upstream response (may still be an error that is not fixable by us)."""
    send = body
    removed_known = []
    pending = []
    if is_chat:
        send, removed_known = webapi_param_fix.strip_known(send)
        send = webapi_param_fix.emulate(body, send)
        send, _req_m, _used_m = webapi_model_fix.preflight(slot.id, send)
        if _used_m and log is not None:
            log["model"] = f"{_req_m} -> {_used_m}"

    def _do(b):
        return requests.request(method, url, params=params, data=b, headers=headers,
                                stream=stream, timeout=(10, WEBAPI_READ_TIMEOUT), allow_redirects=False)

    up = _do(send)
    _want_json = is_chat and webapi_param_fix.wants_json(body)
    up.want_json = False
    if not is_chat:
        return up
    bad_models = {webapi_model_fix.get_model(send)}
    first_model = webapi_model_fix.get_model(body)
    for _ in range(8):
        if up.status_code not in (400, 404, 422):
            break
        txt = up.content.decode("utf-8", "replace")
        if webapi_model_fix.is_unknown_model_error(up.status_code, txt):
            avail = webapi_model_fix.parse_available(txt) or webapi_model_fix.fetch_models(requests, slot.url)
            webapi_model_fix.remember(slot.id, avail)
            alt = webapi_model_fix.pick(avail, exclude=bad_models)
            if not alt:
                break
            print(f"[WEBAPI MODEL FALLBACK] '{webapi_model_fix.get_model(send)}' unknown on '{slot.label}' -> '{alt}'", flush=True)
            if log is not None:
                log["model"] = f"{first_model} -> {alt}"
            up.close()
            bad_models.add(alt)
            send = webapi_model_fix.set_model(send, alt)     # keeps the parameter fixes made so far
            up = _do(send)
            continue
        cands = webapi_param_fix.candidates(up.status_code, txt, send)
        new_send, done = webapi_param_fix.remove_paths(send, cands) if cands else (send, [])
        if not done:
            break
        print(f"[WEBAPI PARAM FALLBACK] '{slot.label}' rejected {done} -> retrying without them", flush=True)
        if log is not None:
            log["model"] = (log.get("model") or first_model or "") + f"  (skipped params: {', '.join(done)})"
        up.close()
        pending += done
        send = webapi_param_fix.emulate(body, new_send)
        up = _do(send)
    up.want_json = bool(_want_json and not webapi_param_fix.wants_json(send))
    if up.status_code < 400:
        if pending:
            webapi_param_fix.learn(pending, "upstream 4xx, ok without them")
        if removed_known:
            webapi_param_fix.note_skipped(removed_known)
            if log is not None and not pending:
                log["model"] = (log.get("model") or first_model or "") + f"  (auto-skipped: {', '.join(removed_known)})"
    elif removed_known and not pending and up.status_code in (400, 422):
        # we already removed learned fields and it STILL fails: not our fields' fault, nothing to change
        pass
    return up


_RESPONSES_ONLY_KEYS = ("input", "instructions", "text", "reasoning", "store", "previous_response_id", "truncation",
                        "include", "max_output_tokens", "parallel_tool_calls", "metadata", "user", "service_tier",
                        "prompt_cache_key", "background")


def _webapi_responses_to_chat(raw: bytes):
    """WebAI-to-API has no /v1/responses (404). Turn a Responses-API body into a chat/completions body.
    Returns (chat_body_bytes, client_wanted_stream). Images (input_image) become image_url parts."""
    d = json.loads(raw.decode("utf-8"))
    stream = bool(d.get("stream"))
    msgs = []
    if d.get("instructions"):
        msgs.append({"role": "system", "content": d["instructions"]})
    inp = d.get("input")
    if "messages" in d and isinstance(d["messages"], list):
        msgs.extend(d["messages"])
    elif isinstance(inp, str):
        msgs.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict) or "role" not in item:
                continue
            c = item.get("content")
            if isinstance(c, list):
                parts = []
                for p in c:
                    if not isinstance(p, dict):
                        continue
                    t = p.get("type")
                    if t in ("input_text", "output_text", "text"):
                        parts.append({"type": "text", "text": p.get("text", "")})
                    elif t == "input_image":
                        u = p.get("image_url")
                        u = u.get("url") if isinstance(u, dict) else u
                        if u:
                            parts.append({"type": "image_url", "image_url": {"url": u}})
                    else:
                        parts.append(p)
                c = parts
            role = "system" if item["role"] == "developer" else item["role"]
            msgs.append({"role": role, "content": "" if c is None else c})
    out = {k: v for k, v in d.items() if k not in _RESPONSES_ONLY_KEYS and k != "messages"}
    _fmt = (d.get("text") or {}).get("format") if isinstance(d.get("text"), dict) else None
    if isinstance(_fmt, dict) and _fmt.get("type") in ("json_object", "json_schema") and "response_format" not in out:
        out["response_format"] = ({"type": "json_object"} if _fmt["type"] == "json_object" else
                                  {"type": "json_schema", "json_schema": {"name": _fmt.get("name", "output"), "schema": _fmt.get("schema") or {}}})
    out["messages"] = msgs
    out["stream"] = False
    out.pop("tools", None)
    out.pop("tool_choice", None)
    return json.dumps(out, ensure_ascii=False).encode("utf-8"), stream


@_webai_route(WEBAPI_PREFIX + "/webai-log", methods=["GET"])
def webapi_webai_log():
    """Last lines printed by the WebAI-to-API processes (what they do while a request is 'Pending')."""
    if not _webapi_authorized():
        return Response("Login Required", 401, {"WWW-Authenticate": 'Basic realm="password field = your API PASSWORD"'})
    try:
        n = max(10, min(600, int(request.args.get("n", "150"))))
    except ValueError:
        n = 150
    try:
        with open(os.path.join(os.environ.get("WEBAI_POOL_DIR", "/tmp/webai-pool"), "webai.log"), encoding="utf-8") as f:
            lines = f.read().splitlines()[-n:]
    except OSError:
        lines = ["(no WebAI log yet)"]
    return Response("\n".join(lines) + "\n", mimetype="text/plain; charset=utf-8")


@_webai_route(WEBAPI_PREFIX + "/param-fix", methods=["GET", "DELETE"])
def webapi_param_fix_view():
    """GET  -> parameters WebAI rejected and that are now skipped automatically.
    DELETE (optional ?path=temperature) -> forget one / all of them."""
    if not _webapi_authorized():
        return jsonify({"error": "Unauthorized Access. Invalid Password."}), 401
    if request.method == "DELETE":
        webapi_param_fix.reset(request.args.get("path"))
    return jsonify({"enabled": webapi_param_fix.ENABLED, "skipped_params": webapi_param_fix.snapshot()})


@_webai_route(WEBAPI_PREFIX, defaults={'sub': ''}, methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'])
@_webai_route(WEBAPI_PREFIX + '/<path:sub>', methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'])
def webapi_proxy(sub):
    cors = {"Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "*",
            "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS"}
    if request.method == 'OPTIONS':
        return Response(status=200, headers=cors)

    sub = sub.strip("/")
    if sub == "":
        sub = "ui"
    _resp_mode = request.method == "POST" and sub == "responses"     # no /v1/responses in WebAI -> answered via chat/completions
    if _resp_mode:
        sub = "chat/completions"
    first = sub.split("/", 1)[0]
    upstream_path = "/" + sub if first in _WEBAPI_ROOT_PATHS else "/v1/" + sub
    url = WEBAI_URL + upstream_path     # replaced by the chosen account's URL below
    _is_chat = request.method == "POST" and sub.endswith("chat/completions")
    # Dashboard pages/assets (GET ui/*) are not logged (they poll constantly); every API route is.
    _log_it = not (request.method == "GET" and first in ("ui", "favicon.ico"))

    def _start_log(authorized: bool):
        raw_bytes = request.get_data()
        g._log_start = request.environ.get("wapi.t0_mono") or time.monotonic()
        model = None
        if _is_chat:
            raw_json = request.get_json(silent=True) or {}
            model = raw_json.get("model")
            snap = _req_snapshot(raw_json, request.path)
            last = snap.split("last user message:\n", 1)[-1]
            msg = f"{last[0]}...{last[-1]}" if len(last) > 1 else last
        else:
            if first == "ui":
                snap = "body: (hidden - dashboard / cookie page)"
            elif raw_bytes:
                txt = raw_bytes[:800].decode("utf-8", "replace")
                snap = "body:\n" + txt + ("…" if len(raw_bytes) > 800 else "")
            else:
                snap = "body: (empty)"
            msg = f"{request.method} /{sub}"
        qs = request.full_path.rstrip("?")
        entry = {
            "time": datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S"),
            "ip": request.headers.get("Cf-Connecting-Ip", request.headers.get("X-Forwarded-For", request.remote_addr)),
            "path": request.path,
            "password_used": "*** HIDDEN (CORRECT) ***" if authorized else request.headers.get("Authorization", ""),
            "is_correct": authorized, "message": msg, "model": model, "response_ms": None,
            "error_detail": None, "status": "Pending...",
            "route": f"WebAI direct ({request.method} {qs} → {url})",
            "request": f"{request.method} {qs} -> upstream {url}\n{snap}\nheaders:\n{_safe_headers(request.headers)}",
        }
        g.log_entry = entry
        request_logs.appendleft(entry)

    if not _webapi_authorized():
        if _log_it and request.headers.get("Authorization"):   # browser's first no-credentials probe is not logged
            _start_log(False)
            g.log_entry["status"] = "401 Blocked"
            g.log_entry["error_detail"] = "Invalid password for /api/web/v1"
            g.log_entry["route"] = "Blocked at /api/web/v1 (wrong password)"
        if "text/html" in request.headers.get("Accept", ""):
            return Response('Login Required', 401,
                {'WWW-Authenticate': 'Basic realm="Web API (password field = your API PASSWORD)"'})
        return jsonify({"error": "Unauthorized Access. Invalid Password."}), 401

    if _log_it:
        _start_log(True)

    fwd_headers = {k: v for k, v in request.headers
                   if k.lower() not in _WEBAPI_HOP and k.lower() != "cookie"}
    fwd_headers["Accept-Encoding"] = "identity"
    _body = request.get_data()
    _resp_stream = False
    if _resp_mode:
        try:
            _body, _resp_stream = _webapi_responses_to_chat(_body)
        except Exception as _e:
            return jsonify({"error": {"message": f"invalid /responses body: {_e}", "type": "invalid_request_error"}}), 400
    if request.method == "POST" and sub.endswith("chat/completions") and "json" in request.headers.get("Content-Type", "").lower():
        _body = _webapi_fix_body(_body)
        fwd_headers = {k: v for k, v in fwd_headers.items() if k.lower() != "content-length"}
    # ── pick the WebAI account (one WebAI process per Gemini account) ──────────
    pool = webai_pool.get_pool()
    _acc = request.args.get("a") if first == "artifacts" else None       # artifact links carry the account that made them
    _params = [(k, v) for k, v in request.args.items(multi=True) if not (_acc is not None and k == "a")]
    _balanced = request.method == "POST" and first != "ui"                # generation requests: load-balanced + failover
    _conv = None
    if _is_chat:
        _j = request.get_json(silent=True)
        _conv = _j.get("conversation_id") if isinstance(_j, dict) else None
    _pref = pool.conv_account(_conv)
    max_tries = pool.count() if _balanced else 1
    tried, up, slot, last_exc, _anon_blocked = set(), None, None, None, None
    for _try in range(max(1, max_tries)):
        if _balanced:
            slot = pool.acquire(exclude=tried, prefer=_pref)
        else:
            slot = pool.slot_for(_acc) if _acc else pool.peek()
        if slot is None:
            break
        tried.add(slot.id)
        if _balanced and WEBAI_REQUIRE_AUTH and slot.auth is False and not slot.guest:
            pool.release(slot)                       # logged out -> do not use it, try the next account
            _anon_blocked = slot.label
            continue
        url = slot.url + upstream_path
        try:
            if _is_chat and hasattr(g, "log_entry"):      # shown in the 'Error / Why' column while the row is Pending
                g.log_entry["error_detail"] = (f"⏳ sent to WebAI '{slot.label}' at {datetime.datetime.now(IST).strftime('%H:%M:%S')} "
                                               f"({len(_body) // 1024} KB, logged_in={slot.auth}) - waiting for its answer. "
                                               f"WebAI log: {WEBAPI_PREFIX}/webai-log")
            up = _webapi_request(request.method, url, _params, _body, fwd_headers, slot, _is_chat, stream=True,
                                 log=getattr(g, "log_entry", None))
            if hasattr(g, "log_entry") and up.status_code < 400 and str(g.log_entry.get("error_detail") or "").startswith("⏳"):
                g.log_entry["error_detail"] = None
        except Exception as e:
            last_exc, up = e, None
            if _balanced:
                pool.release(slot, error=True)
            if _balanced and _try + 1 < max_tries:
                continue
            break
        if _balanced and up.status_code in webai_pool.RETRY_STATUS and _try + 1 < max_tries and pool.has_candidate(tried):
            pool.release(slot, status=up.status_code)     # this account has a problem -> next account
            up.close()
            up = None
            continue
        break
    if up is None:
        if _anon_blocked and last_exc is None:
            msg = f"WebAI account '{_anon_blocked}' is logged out (Gemini rejected the cookies) - paste fresh cookies at /api/web/v1/ui/auth"
        elif slot is None and last_exc is None:
            msg = "no WebAI account is running (add cookies at /api/web/v1/ui/auth)"
        elif isinstance(last_exc, requests.exceptions.ReadTimeout):
            msg = (f"WebAI account did not answer within {int(WEBAPI_READ_TIMEOUT)}s (Gemini web hung / overloaded - "
                   f"process is running). Try again or lower WEBAPI_READ_TIMEOUT.")
        else:
            msg = f"WebAI-to-API unreachable: {last_exc}"
        if hasattr(g, "log_entry"):
            g.log_entry["error_detail"] = f"{msg} (WebAI not running / not installed / crashed?)"
        return jsonify({"error": {"message": msg, "type": "upstream_unavailable"}}), 424
    if hasattr(g, "log_entry"):
        g.log_entry["route"] = (("⚠ " + ANON_TAG + " | ") if slot.auth is False else "") + \
            f"WebAI account '{slot.label}' ({request.method} {request.full_path.rstrip('?')} → {url})"

    _rel = {"done": not _balanced}
    def _release(error=False):
        if not _rel["done"]:
            _rel["done"] = True
            pool.release(slot, status=up.status_code, error=error)
    if _conv and up.status_code < 400:
        pool.remember_conv(_conv, slot.id)

    out_headers = {}
    for k, v in up.headers.items():
        kl = k.lower()
        if kl in _WEBAPI_HOP or kl == "set-cookie":
            continue
        if kl in ("location", "hx-redirect", "hx-location", "hx-push-url", "hx-replace-url"):
            v = _webapi_rewrite_location(v)
        out_headers[k] = v
    out_headers.update(cors)
    if slot.auth is False:
        out_headers["X-WebAI-Auth"] = "anonymous"

    # Koyeb replaces app-sent 502/503/504 with its own generic "no healthy service"
    # page, hiding the real reason -> report WebAI problems as 424 instead.
    status = 424 if up.status_code in (502, 503, 504) else up.status_code
    if status != up.status_code:
        out_headers["X-Upstream-Status"] = str(up.status_code)

    ctype = up.headers.get("Content-Type", "").lower()
    if hasattr(g, "log_entry") and status >= 400 and "event-stream" not in ctype:
        try:
            _eb = _short_err(up.content.decode("utf-8", "replace"), 400)
        except Exception:
            _eb = "(unreadable body)"
        _hint = ""
        if up.status_code == 404:
            _hint = f" -> route '{upstream_path}' does not exist in WebAI (valid: chat/completions, models, ui, docs, health, translate ...)"
        elif up.status_code == 422:
            _hint = " -> WebAI rejected the request body shape (see message)"
        elif up.status_code in (502, 503, 504):
            _hint = " -> WebAI process is down or restarting"
        elif up.status_code in (401, 403):
            _hint = " -> Gemini web cookies expired / invalid (paste fresh cookies at /api/web/v1/ui/auth)"
        g.log_entry["error_detail"] = f"WebAI HTTP {up.status_code} on {upstream_path}: {_eb}{_hint}"
    # artifact links (/v1/artifacts/fetch?...) -> absolute, working URLs under /api/web/v1
    _proto = request.headers.get("X-Forwarded-Proto", "https").split(",")[0].strip() or "https"
    _art_old = b'"/v1/artifacts/fetch?'
    _acc_q = 'a=' + quote(slot.id, safe='') + '&'
    _art_new = ('"' + _proto + '://' + request.host + WEBAPI_PREFIX + '/artifacts/fetch?' + _acc_q).encode()
    _md_old = b'](/v1/artifacts/fetch?'
    _md_new = ('](' + _proto + '://' + request.host + WEBAPI_PREFIX + '/artifacts/fetch?' + _acc_q).encode()
    if "application/json" in ctype:
        body = up.content.replace(_art_old, _art_new).replace(_md_old, _md_new)
        up.close()
        _release()
        if getattr(up, "want_json", False) and status < 400:
            try:
                _cj0 = json.loads(body.decode("utf-8", "replace"))
                _chg, _note = webapi_param_fix.clean_json_reply(_cj0)
                if _chg:
                    body = json.dumps(_cj0, ensure_ascii=False).encode("utf-8")
                if hasattr(g, "log_entry"):
                    if _chg:
                        g.log_entry["model"] = (g.log_entry.get("model") or "") + "  (JSON cleaned)"
                    elif _note.startswith("reply is not JSON"):
                        g.log_entry["error_detail"] = "⚠ " + _note
            except Exception as _e:
                print(f"[WEBAPI] json clean failed: {_e}", flush=True)
        if _resp_mode and status < 400:
            try:
                _cj = json.loads(body.decode("utf-8", "replace"))
                _rj = chat_completion_to_responses_json(_cj, _cj.get("model") or "webai")
                if _resp_stream:
                    return Response(responses_sse_stream(_rj), mimetype="text/event-stream", headers=cors)
                return Response(json.dumps(_rj, ensure_ascii=False), 200, {**cors, "Content-Type": "application/json"})
            except Exception as _e:
                print(f"[WEBAPI] responses conversion failed: {_e}", flush=True)
        return Response(body, status, out_headers)
    if "text/event-stream" in ctype:
        def _sse():
            buf = b""
            try:
                for chunk in up.iter_content(chunk_size=None):
                    if not chunk:
                        continue
                    buf += chunk
                    *lines, buf = buf.split(b"\n")      # whole lines only: a link is never cut in half
                    if lines:
                        yield b"\n".join(lines).replace(_art_old, _art_new).replace(_md_old, _md_new) + b"\n"
                if buf:
                    yield buf.replace(_art_old, _art_new).replace(_md_old, _md_new)
            except Exception:
                _release(error=True)
                raise
            finally:
                up.close()
                _release()
        return Response(_GuardedIter(_sse(), lambda: (up.close(), _release())), status, out_headers)
    if any(t in ctype for t in ("text/html", "text/css", "javascript")):
        body = _webapi_rewrite_text(up.content.decode(up.encoding or "utf-8", errors="replace"))
        if first == "ui" and "text/html" in ctype:
            body = deploy_badge.inject(body)
        up.close()
        _release()
        return Response(body.encode("utf-8"), status, out_headers)

    def _gen():
        try:
            for chunk in up.iter_content(chunk_size=None):
                if chunk:
                    yield chunk
        finally:
            up.close()
            _release()
    return Response(_GuardedIter(_gen(), lambda: (up.close(), _release())), status, out_headers)

# --- ANTI_504_HEARTBEAT_PATCH ---
import io as _hb_io
import json as _hb_json
import queue as _hb_queue
import time as _hb_time
import threading as _hb_threading

class _Anti504HeartbeatMiddleware:
    """Prevents Koyeb Edge / Cloudflare 100s Gateway Timeout (error code: 504)
    on BOTH streaming (stream=true) and non-streaming (stream=false) POST requests
    to /v1/chat/completions, /v1/responses, and /api/web/v1/chat/completions:
    - For stream=true: flushes HTTP 200 OK (text/event-stream) + a 2KB SSE comment
      (: keep-alive ...) after 8s if upstream is still thinking/retrying, followed by
      ': keep-alive\n\n' every 10s whenever upstream is silent (before first token
      or between tokens), and streams real SSE chunks immediately without buffering.
    - For stream=false: flushes HTTP 200 OK (application/json) + 4KB whitespace after
      10s, followed by 1KB whitespace every 10s until JSON body arrives."""

    def __init__(self, wsgi_app, first_byte_delay=8.0, heartbeat_interval=10.0):
        self.wsgi_app = wsgi_app
        self.first_byte_delay = first_byte_delay
        self.heartbeat_interval = heartbeat_interval

    def _is_target_request(self, environ):
        if environ.get("REQUEST_METHOD") != "POST":
            return False
        path = (environ.get("PATH_INFO") or "").rstrip("/")
        return path.endswith("/chat/completions") or path.endswith("/responses")

    def __call__(self, environ, start_response):
        environ["wapi.t0_mono"] = _hb_time.monotonic()      # the moment the request ARRIVED (before its body is read) -> response time starts here
        environ["wapi.t0_wall"] = _hb_time.time()
        if not self._is_target_request(environ):
            return self.wsgi_app(environ, start_response)

        try:
            content_length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            content_length = 0

        body_bytes = b""
        if content_length > 0 and environ.get("wsgi.input") is not None:
            body_bytes = environ["wsgi.input"].read(content_length)
            environ["wsgi.input"] = _hb_io.BytesIO(body_bytes)

        try:
            payload = _hb_json.loads(body_bytes.decode("utf-8", "replace")) if body_bytes else {}
        except Exception:
            payload = {}

        is_stream = isinstance(payload, dict) and bool(payload.get("stream"))

        if is_stream:
            return self._handle_streaming(environ, start_response)
        return self._handle_non_streaming(environ, start_response)

    def _handle_streaming(self, environ, start_response):
        q = _hb_queue.Queue()
        stop = _hb_threading.Event()      # set when the client is gone -> the worker stops reading upstream and fills no more RAM
        captured = {"status": "200 OK", "headers": [], "got_headers": False}

        def _capture_start_response(status, headers, exc_info=None):
            captured["status"] = status
            captured["headers"] = list(headers or [])
            captured["got_headers"] = True
            q.put(("headers", None))
            return lambda chunk: q.put(("chunk", chunk)) if chunk else None

        def _worker():
            try:
                app_iter = self.wsgi_app(environ, _capture_start_response)
                try:
                    for chunk in app_iter:
                        if stop.is_set():
                            break
                        if chunk:
                            q.put(("chunk", chunk))
                finally:
                    if hasattr(app_iter, "close"):
                        app_iter.close()
            except Exception as e:
                if not stop.is_set():
                    q.put(("exc", e))
            finally:
                q.put(("eof", None))

        t = _hb_threading.Thread(target=_worker, daemon=True)
        t.start()

        deadline = _hb_time.monotonic() + self.first_byte_delay
        buffered = []
        first_chunk_seen = False
        finished_fast = False

        while True:
            rem = deadline - _hb_time.monotonic()
            if rem <= 0:
                break
            try:
                ev_type, ev_val = q.get(timeout=rem)
            except _hb_queue.Empty:
                break
            if ev_type == "headers":
                continue
            buffered.append((ev_type, ev_val))
            if ev_type == "chunk":
                first_chunk_seen = True
                if captured["status"].startswith("200"):
                    break
            elif ev_type in ("eof", "exc"):
                finished_fast = True
                break

        # Fast error or empty response within 8s: preserve native status code (401/400/429/etc.)
        if finished_fast and not captured["status"].startswith("200"):
            for ev_type, ev_val in buffered:
                if ev_type == "exc":
                    raise ev_val
            start_response(captured["status"], captured["headers"])
            return [ev_val for ev_type, ev_val in buffered if ev_type == "chunk"]

        sse_headers = [
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache, no-store, no-transform"),
            ("Connection", "keep-alive"),
            ("X-Accel-Buffering", "no"),
        ]
        for hk, hv in captured.get("headers") or []:
            if hk.lower() in ("access-control-allow-origin", "access-control-allow-headers",
                              "access-control-allow-methods", "x-webai-auth", "x-upstream-status"):
                sse_headers.append((hk, hv))
        start_response("200 OK", sse_headers)

        def _sse_gen():
            try:
                yield from _sse_gen_inner()
            finally:
                stop.set()
                buffered.clear()
                try:
                    while True:               # drop whatever is still queued
                        q.get_nowait()
                except _hb_queue.Empty:
                    pass

        def _sse_gen_inner():
            if not first_chunk_seen:
                # Immediate 2KB SSE comment padding so Nginx / Koyeb Edge / Cloudflare flush 200 OK headers right away
                yield b": keep-alive " + (b"." * 2048) + b"\n\n"

            non_sse_buf = []

            def _is_non_sse_response():
                if not captured["got_headers"]:
                    return False
                if not captured["status"].startswith("200"):
                    return True
                ctype = ""
                for hk, hv in captured["headers"]:
                    if hk.lower() == "content-type":
                        ctype = hv.lower()
                        break
                return "application/json" in ctype and "event-stream" not in ctype

            for ev_type, ev_val in buffered:
                if ev_type == "chunk":
                    if _is_non_sse_response():
                        non_sse_buf.append(ev_val)
                    else:
                        yield ev_val
                elif ev_type == "exc":
                    err_payload = _hb_json.dumps({"error": {"message": str(ev_val), "type": "server_error", "code": 500}})
                    yield f"data: {err_payload}\n\ndata: [DONE]\n\n".encode("utf-8")
                    return
                elif ev_type == "eof":
                    if non_sse_buf:
                        for out_c in self._convert_json_buf_to_sse(b"".join(non_sse_buf), captured["status"]):
                            yield out_c
                    return

            while True:
                try:
                    ev_type, ev_val = q.get(timeout=self.heartbeat_interval)
                except _hb_queue.Empty:
                    yield b": keep-alive\n\n"
                    continue
                if ev_type == "headers":
                    continue
                if ev_type == "chunk":
                    if _is_non_sse_response():
                        non_sse_buf.append(ev_val)
                    else:
                        yield ev_val
                elif ev_type == "exc":
                    err_payload = _hb_json.dumps({"error": {"message": str(ev_val), "type": "server_error", "code": 500}})
                    yield f"data: {err_payload}\n\ndata: [DONE]\n\n".encode("utf-8")
                    return
                elif ev_type == "eof":
                    if non_sse_buf:
                        for out_c in self._convert_json_buf_to_sse(b"".join(non_sse_buf), captured["status"]):
                            yield out_c
                    return

        return _GuardedIter(_sse_gen(), stop.set)

    def _convert_json_buf_to_sse(self, raw_bytes, status_str):
        try:
            obj = _hb_json.loads(raw_bytes.decode("utf-8", "replace"))
            if status_str.startswith("200") and isinstance(obj, dict) and "choices" in obj:
                for line in chat_completion_sse(obj):
                    yield line.encode("utf-8") if isinstance(line, str) else line
                return
        except Exception:
            pass
        err_text = raw_bytes.decode("utf-8", "replace")
        try:
            err_obj = _hb_json.loads(err_text)
            if isinstance(err_obj, dict) and "error" in err_obj:
                yield f"data: {_hb_json.dumps(err_obj)}\n\ndata: [DONE]\n\n".encode("utf-8")
                return
        except Exception:
            pass
        code = int(status_str.split()[0]) if status_str and status_str.split()[0].isdigit() else 500
        err_payload = _hb_json.dumps({"error": {"message": err_text[:500], "type": "upstream_error", "code": code}})
        yield f"data: {err_payload}\n\ndata: [DONE]\n\n".encode("utf-8")

    def _handle_non_streaming(self, environ, start_response):
        done_evt = _hb_threading.Event()
        captured = {"status": "200 OK", "headers": [], "body_chunks": [], "exc": None}

        def _capture_start_response(status, headers, exc_info=None):
            captured["status"] = status
            captured["headers"] = list(headers or [])
            return lambda chunk: captured["body_chunks"].append(chunk)

        def _worker():
            try:
                app_iter = self.wsgi_app(environ, _capture_start_response)
                try:
                    for chunk in app_iter:
                        if chunk:
                            captured["body_chunks"].append(chunk)
                finally:
                    if hasattr(app_iter, "close"):
                        app_iter.close()
            except Exception as e:
                captured["exc"] = e
            finally:
                done_evt.set()

        t = _hb_threading.Thread(target=_worker, daemon=True)
        t.start()

        if done_evt.wait(timeout=self.first_byte_delay):
            if captured["exc"] is not None:
                raise captured["exc"]
            start_response(captured["status"], captured["headers"])
            return captured["body_chunks"]

        stream_headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Cache-Control", "no-cache, no-store, no-transform"),
            ("X-Accel-Buffering", "no"),
        ]
        start_response("200 OK", stream_headers)

        def _heartbeat_stream():
            yield (b" " * 4096) + b"\n"
            while not done_evt.wait(timeout=self.heartbeat_interval):
                yield (b" " * 1024) + b"\n"
            if captured["exc"] is not None:
                err_json = _hb_json.dumps({
                    "error": {"message": str(captured["exc"]), "type": "server_error", "code": 500}
                }).encode("utf-8")
                yield err_json
            else:
                for chunk in captured["body_chunks"]:
                    if chunk:
                        yield chunk

        return _heartbeat_stream()

app.wsgi_app = _Anti504HeartbeatMiddleware(app.wsgi_app)

# ─── Memory janitor ───────────────────────────────────────────────────────────
# Everything above that grows with traffic is bounded where it is written, but several of those tables were only
# ever cleaned while NEW requests of the same kind arrived (a quiet period kept every old entry in RAM, and an
# unusual one - random model names, one-off conversations - kept adding). This thread sweeps them regularly.
JANITOR_SECS = float(os.environ.get("JANITOR_SECS", "60"))
JANITOR_MAX_PAIRS = int(os.environ.get("JANITOR_MAX_PAIRS", "2000"))


def _janitor_once(trim: bool = False):
    now_mono, now = time.monotonic(), time.time()
    known = {m["name"] for m in MODELS}
    with state_lock:
        for k in list(rpm_window):                              # sliding windows: drop old stamps, then empty deques
            dq = rpm_window[k]
            cutoff = now_mono - RPM_WINDOW_SECS
            while dq and dq[0] < cutoff:
                dq.popleft()
            if not dq:
                rpm_window.pop(k, None)
        for k in [k for k, ts in rpm_cooldown.items() if ts <= now_mono]:
            rpm_cooldown.pop(k, None)
        for k in [k for k, ts in key_daily_penalty.items() if ts <= now]:
            key_daily_penalty.pop(k, None)
        for k in [k for k, v in rpd_count.items() if not v]:
            rpd_count.pop(k, None)
        # pairs for model names that are NOT in GEMINI_MODELS (a client may send any name) must not pile up forever
        for table in (rpd_count, rate_strikes, rpm_cooldown, key_daily_penalty, rpm_window):
            if len(table) > JANITOR_MAX_PAIRS:
                for k in [k for k in table if k[1] not in known]:
                    table.pop(k, None)
        if len(PERMANENTLY_BROKEN_MODELS) > JANITOR_MAX_PAIRS:
            for k in [k for k in PERMANENTLY_BROKEN_MODELS if k[1] not in known]:
                PERMANENTLY_BROKEN_MODELS.discard(k)
        _prune_conv_sticky()
        for bk in [bk for bk, b in MODEL_BLOCKS.items() if b["until"] <= now]:
            MODEL_BLOCKS.pop(bk, None)
    with sig_lock:
        cutoff = now_mono - SIG_CACHE_TTL
        for k in [k for k, (_, ts) in sig_cache.items() if ts < cutoff]:
            sig_cache.pop(k, None)
    with live_lock:
        _live_prune()
    if WEBAI_ENABLED:
        try:
            webai_pool.get_pool().trim()
        except Exception:
            pass
    if trim:
        try:
            gc.collect()
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)           # give freed memory back to the OS (glibc keeps it otherwise)
        except Exception:
            pass


def _janitor_loop():
    n = 0
    while True:
        time.sleep(JANITOR_SECS)
        n += 1
        try:
            _janitor_once(trim=(n % 5 == 0))
        except Exception as e:
            print(f"[JANITOR] {e}")


threading.Thread(target=_janitor_loop, daemon=True, name="wapi-janitor").start()
_blocks_load()
_cfg_load()
_last_load()
_pool_load()
_routing_load()
_usage_load()


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=8085, threaded=True)
