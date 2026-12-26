import os
import json
import importlib
import hmac
import hashlib
import base64
import secrets
import struct
import time
import re
import threading
import ipaddress
try:
    import fcntl
except ImportError:
    fcntl = None
from contextlib import contextmanager
from io import BytesIO
from urllib.parse import urlparse
from werkzeug.security import generate_password_hash, check_password_hash

from flask import Flask, render_template_string, request, redirect, url_for, session, send_file, jsonify, g
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from datetime import datetime, timedelta


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JSON_DIR = os.path.join(BASE_DIR, "json")
os.makedirs(JSON_DIR, mode=0o700, exist_ok=True)
try:
    os.chmod(JSON_DIR, 0o700)
except OSError:
    pass
CONFIG_FILE = os.path.join(JSON_DIR, "config.json")
SECRET_FILE = os.path.join(JSON_DIR, ".portal_secret")

# --- Portal coordinator registry -------------------------------------------
# index.py only does unified login / security / coordination. Each mounted
# app owns its operations, data and display. A slot is configured purely by
# its work name + work title in config.json (workshop section): the work
# name maps to <work name>.py beside this file, json/<work name>.json for
# data, and the mount path /<work name>. No job-specific names live here.
APP_SLOTS = (
    {"key": "job1", "slot_label": "散工 1", "required": True,
     "slot_prefix_rewrite": True, "slot_pane_frameless": True},
    {"key": "job2", "slot_label": "散工 2", "required": False,
     "slot_prefix_rewrite": False, "slot_pane_frameless": False},
)
# slot key -> {"module", "app", "manifest"} for currently mounted apps.
MOUNTED_APPS = {}
MOUNT_PATHS = ()

_WORK_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
_RESERVED_WORK_IDS = {
    "index", "config", "json", "files", "login", "logout", "static",
    "save_workshop_settings", "set_language", "passkey", "api",
}

def _clean_work_id(value):
    """Validate a work name used as module/data/mount identifier."""
    name = str(value or "").strip()
    if not _WORK_ID_RE.fullmatch(name) or name.lower() in _RESERVED_WORK_IDS:
        return ""
    try:
        import sys as _sys
        if name in getattr(_sys, "stdlib_module_names", ()):
            return ""
    except Exception:
        pass
    return name

def _clean_title(value, default):
    title = " ".join(str(value or "").split()).strip()
    if not title:
        return default
    if len(title) > 40 or any(ord(ch) < 32 or ord(ch) == 127 for ch in title):
        return None
    return title

def _slot_work_id(settings, slot):
    """Work name for a slot, migrating legacy workshop keys generically.

    New config: <key>_work_name. Legacy config: <key>_py module filename,
    whose stem is the work name. Fresh config defaults to the slot key.
    """
    settings = settings or {}
    raw = settings.get(slot["key"] + "_work_name")
    if raw is not None:
        return _clean_work_id(raw)
    legacy_py = str(settings.get(slot["key"] + "_py", "") or "").strip()
    if legacy_py:
        return _clean_work_id(os.path.splitext(os.path.basename(legacy_py))[0])
    if slot["key"] + "_py" in settings or slot["key"] + "_json" in settings:
        return ""  # legacy blank pair = disabled slot
    return slot["key"]

def _slot_title(settings, slot):
    settings = settings or {}
    raw = settings.get(slot["key"] + "_title")
    if raw is None:
        raw = settings.get(slot["key"] + "_name")  # legacy display name
    return _clean_title(raw, slot["slot_label"]) or slot["slot_label"]

def _slot_url(settings, slot):
    return str((settings or {}).get(slot["key"] + "_url", "") or "").strip()

def _slot_enabled(settings, slot):
    if slot["required"]:
        return True
    if _slot_url(settings, slot):
        return True
    return bool(_slot_work_id(settings, slot))

def _normalize_workshop(settings):
    """Canonical workshop dict: work name + title per slot (config.json)."""
    settings = settings if isinstance(settings, dict) else {}
    out = {}
    for slot in APP_SLOTS:
        out[slot["key"] + "_work_name"] = _slot_work_id(settings, slot)
        out[slot["key"] + "_title"] = _slot_title(settings, slot)
        out[slot["key"] + "_url"] = _slot_url(settings, slot)
    titles = [out[slot["key"] + "_title"] for slot in APP_SLOTS
              if _slot_enabled(out, slot)] or [APP_SLOTS[0]["slot_label"]]
    out["portal_title"] = str(settings.get("portal_title", "") or "").strip() or \
        " + ".join(titles) + " 工資對照控制台"
    out["login_title"] = str(settings.get("login_title", "") or "").strip() or \
        " + ".join(titles) + " 工資系統"
    return out

def _app_manifest(module, slot, settings=None):
    """Merge a mounted module's PORTAL_APP manifest over generic defaults."""
    work_id = _slot_work_id(settings, slot) or slot["key"]
    mount_path = "/" + work_id
    manifest = {
        "id": work_id, "label": _slot_title(settings, slot),
        "mount_path": mount_path,
        "module_file": work_id + ".py",
        "data_file": work_id + ".json",
        "calendar_secret_file": "." + work_id + "_calendar_secret",
        "app_attr": "app", "set_data_file_attr": "",
        "configure_attr": "", "set_work_title_attr": "",
        "portal_secret_env": "IFRAME_SECRET_KEY",
        "public_paths": ("/calendar.ics", "/cyberpunk2077.jpg"),
        "csrf_legacy_cookie_paths": (mount_path,),
        "prefix_rewrite": False, "pane_frameless": False,
    }
    declared = getattr(module, "PORTAL_APP", None) if module is not None else None
    if isinstance(declared, dict):
        for key in ("app_attr", "set_data_file_attr", "configure_attr",
                    "set_work_title_attr", "portal_secret_env", "public_paths"):
            if key in declared:
                manifest[key] = declared[key]
    # Mount path / prefix rewriting / frameless pane are slot bindings:
    # renaming a work keeps the same pane behaviour as before.
    manifest["prefix_rewrite"] = slot["slot_prefix_rewrite"]
    manifest["pane_frameless"] = slot["slot_pane_frameless"]
    return manifest

LOCK_FILE = os.path.join(JSON_DIR, "weblogin_lock.json")
ATTEMPTS_FILE = os.path.join(JSON_DIR, "weblogin_attempts.json")
CHALLENGE_FILE = os.path.join(JSON_DIR, ".passkey_challenges.json")
LOCK_DURATION_MINUTES = 15
TRUST_PROXY = os.environ.get("SALARY_TRUST_PROXY", "") == "1"
def _normalize_host_value(raw, keep_wildcard=False):
    """Normalize a Host / allowed-host entry: strip scheme, path, userinfo,
    port and trailing dot; keep IPv6 (bracketed or bare) and underscores.
    A leading "*." wildcard is kept only when keep_wildcard is set."""
    value = str(raw or "").strip().lower()
    if "://" in value:
        value = urlparse(value).hostname or ""
        return value.rstrip(".")
    value = value.split("/", 1)[0].rsplit("@", 1)[-1].strip()
    wildcard = ""
    if keep_wildcard and value.startswith("*."):
        wildcard, value = "*.", value[2:]
    if value.startswith("["):
        value = value[1:].split("]", 1)[0]
    elif value.count(":") == 1:
        host_part, _, port_part = value.partition(":")
        if port_part.isdigit() or not port_part:
            value = host_part
    # Bare IPv6 (multiple colons) is kept whole; drop any zone id.
    value = value.split("%", 1)[0].strip().rstrip(".")
    return wildcard + value if value else ""
ALLOWED_HOSTS = {_normalize_host_value(h, keep_wildcard=True)
                 for h in os.environ.get("SALARY_ALLOWED_HOSTS", "").split(",")
                 if h.strip()} - {""}
_PURGE_CONFIG_KEYS = ("admin_password", "two_factor_enabled", "two_factor_secret",
                      "trusted_devices", "trusted_device", "totp_secret", "flask_secret_key",
                      "calendar_secret")
_config_lock = threading.RLock()

@contextmanager
def _file_lock(path):
    # Cross-process lock for config / attempts / challenge state files.
    lock_path = path + ".lock"
    fd = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

def _secure_chmod(path, mode=0o600):
    try:
        os.chmod(path, mode)
    except OSError:
        pass

def _atomic_write_json(path, data):
    tmp_file = f"{path}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, path)
        _secure_chmod(path, 0o600)
    finally:
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except OSError:
            pass

def _read_config_file():
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("config.json 必須是 JSON object")
    return cfg

_PASSWORD_HASH_RE = re.compile(
    r"(?:pbkdf2:(?:sha1|sha256|sha512):[1-9][0-9]*|scrypt:[1-9][0-9]*:[1-9][0-9]*:[1-9][0-9]*)"
    r"\$[A-Za-z0-9_.-]+\$[0-9a-fA-F]+")
def _is_password_hash(value):
    # Only a well-formed Werkzeug hash counts; a legacy plaintext password
    # that merely starts with "pbkdf2:"/"scrypt:" is still plaintext.
    return isinstance(value, str) and bool(_PASSWORD_HASH_RE.fullmatch(value.strip()))

def _hash_password(plain):
    return generate_password_hash(str(plain), method="pbkdf2:sha256:600000")

def _verify_password(plain, stored):
    if plain is None or stored is None:
        return False
    plain = str(plain)
    stored = str(stored)
    if not plain or not stored:
        return False
    # New passwords are capped at 256 chars when set; verification allows
    # longer legacy passwords (bounded only to avoid hashing abuse).
    if len(plain) > 8192:
        return False
    if _is_password_hash(stored):
        try:
            return check_password_hash(stored, plain)
        except Exception:
            return False
    # Legacy plaintext (migrated to a hash on successful login / save).
    return secrets.compare_digest(plain.encode("utf-8"), stored.encode("utf-8"))

def _auth_version(cfg):
    try:
        return max(1, int(cfg.get("auth_version", 1)))
    except (TypeError, ValueError):
        return 1

REMEMBER_DAYS_OPTIONS = (1, 3, 7, 14, 30)
REMEMBER_DAYS_DEFAULT = 7
NON_REMEMBER_TTL_SECONDS = 60 * 60 * 12

def _remember_days_value(value):
    try:
        days = int(value)
    except (TypeError, ValueError):
        return REMEMBER_DAYS_DEFAULT
    return days if days in REMEMBER_DAYS_OPTIONS else REMEMBER_DAYS_DEFAULT

def _remember_days(cfg=None):
    if cfg is None:
        cfg = load_portal_config()
    return _remember_days_value(cfg.get("remember_days", REMEMBER_DAYS_DEFAULT))

def _prepare_config_for_write(cfg, hash_plaintext_password=True):
    cfg = dict(cfg)
    for key in list(cfg):
        if key in _PURGE_CONFIG_KEYS or "calendar_secret" in key:
            cfg.pop(key, None)
    cfg["auth_version"] = _auth_version(cfg)
    cfg["remember_days"] = _remember_days_value(cfg.get("remember_days", REMEMBER_DAYS_DEFAULT))
    cfg["layout"] = _layout_value(cfg.get("layout"))
    if hash_plaintext_password and cfg.get("password") and not _is_password_hash(str(cfg["password"])):
        cfg["password"] = _hash_password(cfg["password"])
    return cfg

def _atomic_write_config(cfg, hash_plaintext_password=True):
    if not isinstance(cfg, dict):
        raise ValueError("Invalid config object")
    if not cfg.get("username") or not cfg.get("password"):
        raise ValueError("拒絕儲存：config.json 缺少 username/password，避免清除登入資料")
    cfg = _prepare_config_for_write(cfg, hash_plaintext_password=hash_plaintext_password)
    with _config_lock, _file_lock(CONFIG_FILE):
        _atomic_write_json(CONFIG_FILE, cfg)
    return cfg

def _layout_value(value):
    value = value if isinstance(value, dict) else {}
    mode = value.get("mode") if value.get("mode") in ("stacked", "side-by-side") else "stacked"
    try:
        percentage = float(value.get("percentage", 50))
    except (TypeError, ValueError):
        percentage = 50
    percentage = max(10, min(90, percentage))
    auto = value.get("auto", True)
    return {"mode": mode, "percentage": percentage, "swapped": bool(value.get("swapped", False)), "auto": auto if isinstance(auto, bool) else True}

def load_portal_config():
    try:
        cfg = _read_config_file()
    except (OSError, json.JSONDecodeError, ValueError):
        cfg = {}
    cfg["layout"] = _layout_value(cfg.get("layout"))
    for key in list(cfg):
        if key in _PURGE_CONFIG_KEYS or "calendar_secret" in key:
            cfg.pop(key, None)
    if not isinstance(cfg.get("passkeys"), list):
        cfg["passkeys"] = []
    cfg.setdefault("passkey_user_id", "")
    cfg["auth_version"] = _auth_version(cfg)
    cfg["remember_days"] = _remember_days_value(cfg.get("remember_days", REMEMBER_DAYS_DEFAULT))
    return cfg

def _read_secret_file(path):
    try:
        if os.path.islink(path):
            return ""
        with open(path, "r", encoding="utf-8") as f:
            return f.read(512).strip()
    except OSError:
        return ""

def _write_secret_file(path, value):
    tmp_file = f"{path}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    fd = os.open(tmp_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value + chr(10))
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp_file, path)
        _secure_chmod(path, 0o600)
    finally:
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except OSError:
            pass

def _load_or_create_portal_secret(cfg):
    # Portal secret must be >= 32 chars: mounted apps fail closed on a
    # shorter one. A short IFRAME_SECRET_KEY env value, short secret file or
    # short legacy config secret is rotated to a fresh >=32 secret (stored
    # in .portal_secret, exported to the mounted apps below); that revokes
    # existing sessions/portal tokens, so everyone must log in again.
    env_secret = os.environ.get("IFRAME_SECRET_KEY") or ""
    if len(env_secret) >= 32:
        return env_secret, False
    existing = _read_secret_file(SECRET_FILE)
    if len(existing) >= 32:
        _secure_chmod(SECRET_FILE, 0o600)
        return existing, bool(env_secret)
    migrated = str(cfg.get("flask_secret_key") or "")
    secret_value = migrated if len(migrated) >= 32 else secrets.token_hex(32)
    try:
        _write_secret_file(SECRET_FILE, secret_value)
    except OSError:
        pass
    return secret_value, bool(migrated or env_secret or existing)

def _provision_calendar_secrets(portal_secret, secret_filenames):
    # Independent calendar-feed secret per mounted app (filename declared
    # in each app's PORTAL_APP manifest): created 0600, >=32 chars, distinct
    # from each other and from the portal secret, only when missing/invalid.
    # Valid existing files are kept so subscriptions keep working; secrets
    # never live in config.json. If a file cannot be written the apps fail
    # closed (no calendar feed) rather than deriving from the portal secret.
    used = {portal_secret}
    for filename in secret_filenames:
        path = os.path.join(JSON_DIR, os.path.basename(str(filename)))
        existing = _read_secret_file(path)
        if len(existing) >= 32 and existing not in used:
            _secure_chmod(path, 0o600)
            used.add(existing)
            continue
        value = secrets.token_hex(32)
        while value in used:
            value = secrets.token_hex(32)
        try:
            _write_secret_file(path, value)
        except OSError:
            continue
        used.add(value)

_cfg_raw = {}
try:
    _cfg_raw = _read_config_file()
except Exception:
    _cfg_raw = {}
IFRAME_SECRET_KEY, _secret_migrated = _load_or_create_portal_secret(_cfg_raw)
# Purge legacy secret/admin/2FA/trusted keys from config.json at startup.
# (Password plaintext is NOT hashed here; that happens on login/save.)
if _cfg_raw.get("username") and _cfg_raw.get("password") and (
        _secret_migrated or any(k in _cfg_raw for k in _PURGE_CONFIG_KEYS) or "auth_version" not in _cfg_raw):
    try:
        _atomic_write_config(_cfg_raw, hash_plaintext_password=False)
    except Exception:
        pass
_secure_chmod(CONFIG_FILE, 0o600)
os.environ["IFRAME_SECRET_KEY"] = IFRAME_SECRET_KEY

_RESERVED_JSON = {"config.json", "weblogin_attempts.json", "weblogin_lock.json",
                  ".portal_secret", ".passkey_challenges.json", ".calendar_secret"}

def _work_module_file(work_id):
    """<work name>.py beside index.py, or None if unsafe/missing."""
    if not _clean_work_id(work_id):
        return None
    name = work_id + ".py"
    path = os.path.join(BASE_DIR, name)
    if not os.path.isfile(path) or os.path.islink(path):
        return None
    return name

def _valid_legacy_json(filename):
    name = os.path.basename(str(filename or "").strip())
    if name.lower() in _RESERVED_JSON or name.startswith("."):
        return None
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.json", name):
        return None
    return name

def _copy_file_private(src, dst):
    with open(src, "rb") as f:
        data = f.read()
    fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.remove(dst)
        except OSError:
            pass
        raise
    _secure_chmod(dst, 0o600)

def _migrate_slot_files(settings, slot):
    """Move legacy per-job files to work-name naming (copy, never delete).

    Data: legacy json filename from old config (or salary_<work>.json)
    copied to json/<work>.json when the target does not exist yet.
    Calendar secret: legacy shared name .calendar_secret (first slot)
    copied to .<work>_calendar_secret so subscriptions keep working.
    """
    work_id = _slot_work_id(settings, slot)
    if not work_id:
        return
    target_data = os.path.join(JSON_DIR, work_id + ".json")
    if not os.path.exists(target_data):
        legacy_names = []
        legacy_json = _valid_legacy_json((settings or {}).get(slot["key"] + "_json"))
        if legacy_json:
            legacy_names.append(legacy_json)
        legacy_names.append("salary_" + work_id + ".json")
        for name in legacy_names:
            src = os.path.join(JSON_DIR, name)
            if name != work_id + ".json" and os.path.isfile(src) and not os.path.islink(src):
                try:
                    _copy_file_private(src, target_data)
                except OSError:
                    pass
                break
    target_secret = os.path.join(JSON_DIR, "." + work_id + "_calendar_secret")
    if slot is APP_SLOTS[0] and not os.path.exists(target_secret):
        legacy_secret = os.path.join(JSON_DIR, ".calendar_secret")
        if os.path.isfile(legacy_secret) and not os.path.islink(legacy_secret):
            try:
                _copy_file_private(legacy_secret, target_secret)
            except OSError:
                pass

def _apply_data_file(module, data_path):
    manifest = getattr(module, "PORTAL_APP", None)
    setter_name = manifest.get("set_data_file_attr") if isinstance(manifest, dict) else ""
    setter = getattr(module, setter_name, None) if setter_name else None
    if callable(setter):
        setter(data_path)
        return
    if hasattr(module, "DATA_FILE"):
        module.DATA_FILE = data_path
    if hasattr(module, "DATA_FILE_PATH"):
        module.DATA_FILE_PATH = data_path

def _apply_work_identity(module, settings, slot):
    if module is None:
        return
    work_id = _slot_work_id(settings, slot) or slot["key"]
    title = _slot_title(settings, slot)
    manifest = getattr(module, "PORTAL_APP", None)
    manifest = manifest if isinstance(manifest, dict) else {}
    configure = getattr(module, manifest.get("configure_attr") or "", None)
    if callable(configure):
        configure(work_id, title)
        return
    setter = getattr(module, manifest.get("set_work_title_attr") or "", None)
    if callable(setter):
        setter(title)
    elif hasattr(module, "WORK_TITLE"):
        module.WORK_TITLE = title
    if hasattr(module, "WORK_ID"):
        module.WORK_ID = work_id

def _mounted_app(module):
    manifest = getattr(module, "PORTAL_APP", None)
    attr = manifest.get("app_attr") if isinstance(manifest, dict) else ""
    return getattr(module, attr or "app")

def _load_work_module(settings, slot, reload_module=False):
    work_id = _slot_work_id(settings, slot)
    if not _work_module_file(work_id):
        raise ValueError("找不到工作程式檔案：" + (work_id or slot["key"]) + ".py")
    _migrate_slot_files(settings, slot)
    importlib.invalidate_caches()
    module = importlib.import_module(work_id)
    if reload_module:
        module = importlib.reload(module)
    _apply_data_file(module, os.path.join(JSON_DIR, work_id + ".json"))
    _apply_work_identity(module, settings, slot)
    return module

_initial_cfg = load_portal_config()
_initial_workshop_raw = _initial_cfg.get("workshop", {})
if not isinstance(_initial_workshop_raw, dict):
    _initial_workshop_raw = {}
_initial_workshop = _normalize_workshop(_initial_workshop_raw)
# Persist the migration once: legacy workshop keys become work name/title.
if _initial_workshop_raw != _initial_workshop and \
        _cfg_raw.get("username") and _cfg_raw.get("password"):
    try:
        _migrated_cfg = dict(_cfg_raw)
        _migrated_cfg["workshop"] = _initial_workshop
        _atomic_write_config(_migrated_cfg, hash_plaintext_password=False)
    except Exception:
        pass

def _load_slot_module(settings, slot):
    """Load one slot's module, or None for external-URL / disabled slots."""
    if _slot_url(settings, slot) or not _slot_enabled(settings, slot):
        return None
    return _load_work_module(settings, slot)

def _register_mounted(slot, module, settings=None):
    if module is None:
        MOUNTED_APPS.pop(slot["key"], None)
        return None
    entry = {"module": module, "app": _mounted_app(module),
             "manifest": _app_manifest(module, slot, settings)}
    MOUNTED_APPS[slot["key"]] = entry
    return entry

def _refresh_mount_state(settings):
    global MOUNT_PATHS
    MOUNT_PATHS = tuple(
        MOUNTED_APPS[slot["key"]]["manifest"]["mount_path"]
        if slot["key"] in MOUNTED_APPS
        else "/" + (_slot_work_id(settings, slot) or slot["key"])
        for slot in APP_SLOTS)
    _provision_calendar_secrets(IFRAME_SECRET_KEY, [
        MOUNTED_APPS[slot["key"]]["manifest"]["calendar_secret_file"]
        if slot["key"] in MOUNTED_APPS
        else "." + (_slot_work_id(settings, slot) or slot["key"]) + "_calendar_secret"
        for slot in APP_SLOTS])

for _slot in APP_SLOTS:
    try:
        _register_mounted(_slot, _load_slot_module(_initial_workshop, _slot),
                          _initial_workshop)
    except Exception:
        _register_mounted(_slot, None)
_refresh_mount_state(_initial_workshop)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024

_rate_lock = threading.Lock()
_rate_buckets = {}
_PRIVATE_PROXY_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7"))
def _is_private_proxy_addr(addr):
    try:
        ip = ipaddress.ip_address(str(addr or "").strip().split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_link_local or any(ip in net for net in _PRIVATE_PROXY_NETS)
def _forwarded_header(name):
    return request.headers.get(name, "").split(",")[0].strip()
def _proxy_headers_trusted():
    """Trust X-Forwarded-* when SALARY_TRUST_PROXY=1, or by default when the
    immediate peer is a private/loopback proxy (e.g. Nginx Proxy Manager on
    the LAN) that actually sent forwarded headers. A public peer cannot
    spoof them."""
    if TRUST_PROXY:
        return True
    if not _is_private_proxy_addr(request.remote_addr):
        return False
    return any(request.headers.get(h) for h in
               ("X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host"))
def _client_ip():
    if _proxy_headers_trusted():
        forwarded = _forwarded_header("X-Forwarded-For")
        try:
            return str(ipaddress.ip_address(forwarded.split("%", 1)[0]))[:64]
        except ValueError:
            pass
    return (request.remote_addr or "unknown")[:64]

def _rate_limited(bucket, limit, window_seconds):
    now = time.time()
    key = (bucket, _client_ip())
    with _rate_lock:
        hits = [t for t in _rate_buckets.get(key, []) if now - t < window_seconds]
        if len(hits) >= limit:
            _rate_buckets[key] = hits
            return True
        hits.append(now)
        _rate_buckets[key] = hits
        if len(_rate_buckets) > 5000:
            for stale in [k for k, v in _rate_buckets.items() if not v or now - v[-1] > 3600]:
                _rate_buckets.pop(stale, None)
    return False

def _effective_host():
    raw = ""
    if _proxy_headers_trusted():
        raw = _forwarded_header("X-Forwarded-Host")
    if not raw:
        raw = request.host or ""
    return _normalize_host_value(raw)

def _hostname_format_valid(host):
    if not host or len(host) > 253:
        return False
    if host in ("localhost",):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    # Underscores occur in LAN hostnames; accept them in labels.
    return bool(re.fullmatch(r"(?=.{1,253}$)([a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)(\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*", host))

def _host_is_valid(host):
    host = _normalize_host_value(host)
    if ALLOWED_HOSTS:
        if host in ALLOWED_HOSTS or "*" in ALLOWED_HOSTS:
            return True
        for entry in ALLOWED_HOSTS:
            if entry.startswith("*.") and host.endswith(entry[1:]) and host != entry[2:]:
                return True
        return False
    return _hostname_format_valid(host)

_auth_version_cache = {"key": None, "version": 1}
def _current_auth_version():
    try:
        st = os.stat(CONFIG_FILE)
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
        if _auth_version_cache["key"] != key:
            _auth_version_cache["version"] = _auth_version(load_portal_config())
            _auth_version_cache["key"] = key
        return _auth_version_cache["version"]
    except Exception:
        return _auth_version_cache["version"]

def _request_scheme():
    if _proxy_headers_trusted():
        proto = _forwarded_header("X-Forwarded-Proto").lower()
        if proto in ("http", "https"):
            return proto
        # Trusted proxy that did not send X-Forwarded-Proto: an https
        # Origin/Referer for this same host shows the browser used https.
        if not request.is_secure:
            for source in (request.headers.get("Origin", ""), request.headers.get("Referer", "")):
                parsed = urlparse(source.strip())
                if parsed.scheme == "https" and \
                        _normalize_host_value(parsed.hostname or "") == _effective_host():
                    return "https"
    return "https" if request.is_secure else "http"

def _request_is_https():
    # Secure-cookie flag keys off the actual (or trusted-proxy) scheme only.
    return _request_scheme() == "https"


from games.dinogame import dino_bp
from games.big2 import big2_bp
from games import djdino as djdino_game
app.register_blueprint(dino_bp)
app.register_blueprint(big2_bp)

# DJ dino RUN 3D：直接由 Salary Tool 的 Flask 主伺服器提供，毋須另開 8510 Port。
_djdino_html = djdino_game.HTML.replace('src="audio.js"', 'src="/djdino/audio.js"').replace(
    'src="game.js"', 'src="/djdino/game.js"'
)
_djdino_js = djdino_game.GAME_JS.replace("/api/scores", "/djdino/api/scores")
_CSRF_JS = """<script>(function(){function t(){var m=document.cookie.match(/(?:^|; )csrf_token=([^;]*)/);return m?decodeURIComponent(m[1]):'';}function inject(f){if(!f||(f.method||'').toLowerCase()!=='post')return;var i=f.querySelector('input[name="csrf_token"]');if(!i){i=document.createElement('input');i.type='hidden';i.name='csrf_token';f.appendChild(i);}i.value=t();}document.addEventListener('submit',function(e){inject(e.target);},true);document.addEventListener('DOMContentLoaded',function(){document.querySelectorAll('form').forEach(inject);});var of=window.fetch;window.fetch=function(u,o){o=o||{};var m=(o.method||'GET').toUpperCase();try{var url=new URL(u,location.href);if(m!=='GET'&&m!=='HEAD'&&url.origin===location.origin){o.headers=new Headers(o.headers||{});o.headers.set('X-CSRF-Token',t());o.credentials=o.credentials||'same-origin';}}catch(e){}return of(u,o);};})();</script>"""
if "</head>" in _djdino_html:
    _djdino_html = _djdino_html.replace("</head>", _CSRF_JS + "</head>", 1)
else:
    _djdino_html = _CSRF_JS + _djdino_html

@app.route("/djdino/", methods=["GET"])
@app.route("/djdino", methods=["GET"])
def djdino_home():
    return app.response_class(_djdino_html, mimetype="text/html")

@app.route("/djdino/game.js", methods=["GET"])
def djdino_game_js():
    return app.response_class(_djdino_js, mimetype="application/javascript")

@app.route("/djdino/audio.js", methods=["GET"])
def djdino_audio_js():
    return app.response_class(djdino_game.AUDIO_JS, mimetype="application/javascript")

@app.route("/djdino/api/scores", methods=["GET", "POST"])
def djdino_scores_api():
    if _rate_limited("djdino_scores", 30 if request.method == "POST" else 120, 60):
        return jsonify({"error": "too many requests"}), 429
    if request.method == "GET":
        return jsonify(djdino_game.load_scores()[:5])
    try:
        data = request.get_json(silent=True) or {}
        name = "".join(c for c in str(data.get("name", "PLAYER")) if c.isprintable())[:10].strip() or "PLAYER"
        score = max(0, min(int(data.get("score", 0)), 999999))
    except (TypeError, ValueError):
        return jsonify({"error": "bad request"}), 400
    return jsonify(djdino_game.save_score(name, score)[:5])
app.secret_key = IFRAME_SECRET_KEY
app.config["SESSION_COOKIE_NAME"] = "iframe_session"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = True

# Secure cookies on HTTPS; keep plain-HTTP LAN working.
from flask.sessions import SecureCookieSessionInterface as _SCSI
class _DynamicSecureSessionInterface(_SCSI):
    def get_cookie_secure(self, app):
        try:
            return _request_is_https()
        except Exception:
            return True
    def get_expiration_time(self, app, session):
        if not session.permanent:
            return None
        expires_at = session.get("login_expires_at")
        try:
            expires_at = float(expires_at)
        except (TypeError, ValueError):
            expires_at = 0
        if expires_at > time.time():
            return datetime.fromtimestamp(expires_at)
        # Sessions created before the duration setting keep the old
        # 30-day lifetime until the next login.
        return datetime.now() + timedelta(days=30)
app.session_interface = _DynamicSecureSessionInterface()
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 24 * 30


# Passkey (WebAuthn) helpers. Pure-Python verification, no extra dependency.
def _b64url_encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

def _b64url_decode(value):
    if not isinstance(value, str) or len(value) > 20000 or len(value) % 4 == 1:
        raise ValueError("invalid base64url")
    if not re.fullmatch(r"[A-Za-z0-9_-]*={0,2}", value):
        raise ValueError("invalid base64url")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

def _cbor_decode(data, offset=0, _depth=0):
    if not isinstance(data, (bytes, bytearray)) or len(data) > 65536:
        raise ValueError("CBOR too large")
    if _depth > 10:
        raise ValueError("CBOR too deep")
    if offset < 0 or offset >= len(data):
        raise ValueError("truncated CBOR")
    initial = data[offset]; offset += 1
    major, info = initial >> 5, initial & 31
    if info < 24:
        value = info
    elif info == 24:
        if offset + 1 > len(data): raise ValueError("truncated CBOR")
        value = data[offset]; offset += 1
        if major != 7 and value < 24: raise ValueError("non-canonical CBOR")
    elif info == 25:
        if major == 7: raise ValueError("unsupported CBOR float")
        if offset + 2 > len(data): raise ValueError("truncated CBOR")
        value = int.from_bytes(data[offset:offset+2], "big"); offset += 2
    elif info == 26:
        if major == 7: raise ValueError("unsupported CBOR float")
        if offset + 4 > len(data): raise ValueError("truncated CBOR")
        value = int.from_bytes(data[offset:offset+4], "big"); offset += 4
    elif info == 27:
        if major == 7: raise ValueError("unsupported CBOR float")
        if offset + 8 > len(data): raise ValueError("truncated CBOR")
        value = int.from_bytes(data[offset:offset+8], "big"); offset += 8
    else:
        # 28-30 reserved, 31 indefinite-length: not used by WebAuthn, reject.
        raise ValueError("unsupported CBOR")
    if major == 0:
        return value, offset
    if major == 1:
        return -1 - value, offset
    if major in (2, 3):
        if value > 16384 or offset + value > len(data):
            raise ValueError("truncated CBOR string")
        raw = bytes(data[offset:offset+value])
        return (raw if major == 2 else raw.decode("utf-8")), offset + value
    if major == 4:
        if value > 256: raise ValueError("CBOR array too large")
        items = []
        for _ in range(value):
            item, offset = _cbor_decode(data, offset, _depth + 1); items.append(item)
        return items, offset
    if major == 5:
        if value > 256: raise ValueError("CBOR map too large")
        result = {}
        for _ in range(value):
            key, offset = _cbor_decode(data, offset, _depth + 1)
            if not isinstance(key, (int, str)) or key in result:
                raise ValueError("bad CBOR map key")
            item, offset = _cbor_decode(data, offset, _depth + 1)
            result[key] = item
        return result, offset
    if major == 6:
        if value > 100000: raise ValueError("bad CBOR tag")
        return _cbor_decode(data, offset, _depth + 1)
    if info == 20:
        return False, offset
    if info == 21:
        return True, offset
    if info == 22:
        return None, offset
    raise ValueError("unsupported CBOR simple value")

_P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_P256_A = _P256_P - 3
_P256_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b
_P256_G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
           0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)
_P256_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551

def _p256_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1; x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P256_P == 0:
        return None
    if p1 == p2:
        slope = (3 * x1 * x1 + _P256_A) * pow(2 * y1, -1, _P256_P) % _P256_P
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, _P256_P) % _P256_P
    x3 = (slope * slope - x1 - x2) % _P256_P
    return x3, (slope * (x1 - x3) - y1) % _P256_P

def _p256_mul(k, point):
    result = None
    while k:
        if k & 1:
            result = _p256_add(result, point)
        point = _p256_add(point, point); k >>= 1
    return result

def _verify_es256(public, signed, signature):
    x = int.from_bytes(_b64url_decode(public["x"]), "big")
    y = int.from_bytes(_b64url_decode(public["y"]), "big")
    if not (0 < x < _P256_P and 0 < y < _P256_P):
        return False
    if (y * y - (x * x * x + _P256_A * x + _P256_B)) % _P256_P:
        return False
    # DER ECDSA signature
    if len(signature) < 8 or signature[0] != 0x30 or signature[1] != len(signature) - 2:
        return False
    pos = 2; values = []
    for _ in range(2):
        if pos + 2 > len(signature) or signature[pos] != 0x02:
            return False
        length = signature[pos+1]
        if length == 0 or length > 33 or pos + 2 + length > len(signature):
            return False
        values.append(int.from_bytes(signature[pos+2:pos+2+length], "big"))
        pos += 2 + length
    r, sig_s = values
    if pos != len(signature) or not (0 < r < _P256_N and 0 < sig_s < _P256_N):
        return False
    z = int.from_bytes(hashlib.sha256(signed).digest(), "big")
    w = pow(sig_s, -1, _P256_N)
    point = _p256_add(_p256_mul(z * w % _P256_N, _P256_G), _p256_mul(r * w % _P256_N, (x, y)))
    return point is not None and point[0] % _P256_N == r

def _verify_rs256(public, signed, signature):
    n = int.from_bytes(_b64url_decode(public["n"]), "big")
    e = int.from_bytes(_b64url_decode(public["e"]), "big")
    size = (n.bit_length() + 7) // 8
    if len(signature) != size or e < 3 or e % 2 == 0 or e >= 2**33:
        return False
    if n.bit_length() < 2047 or n.bit_length() > 4096 or n % 2 == 0:
        return False
    if int.from_bytes(signature, "big") >= n:
        return False
    encoded = pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big")
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signed).digest()
    if not encoded.startswith(b"\x00\x01") or not encoded.endswith(digest_info):
        return False
    padding = encoded[2:-len(digest_info)]
    return len(padding) >= 8 and padding == b"\xff" * (len(padding) - 1) + b"\x00"

def _verify_eddsa(public, signed, signature):
    # Ed25519 verification (RFC 8032 equations, pure Python).
    if len(signature) != 64:
        return False
    q = 2**255 - 19
    d = -121665 * pow(121666, -1, q) % q
    def decode_point(raw):
        y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
        sign = raw[31] >> 7
        if y >= q:
            raise ValueError("bad point")
        xx = (y * y - 1) * pow(d * y * y + 1, -1, q) % q
        x = pow(xx, (q + 3) // 8, q)
        if (x * x - xx) % q:
            x = x * pow(2, (q - 1) // 4, q) % q
        if (x * x - xx) % q:
            raise ValueError("bad point")
        if x & 1 != sign:
            x = q - x
        return x, y
    def add(p1, p2):
        x1, y1 = p1; x2, y2 = p2
        t = d * x1 * x2 * y1 * y2 % q
        return ((x1*y2 + x2*y1) * pow(1+t, -1, q) % q,
                (y1*y2 + x1*x2) * pow(1-t, -1, q) % q)
    def mul(k, point):
        result = (0, 1)
        while k:
            if k & 1:
                result = add(result, point)
            point = add(point, point); k >>= 1
        return result
    try:
        pub_raw = _b64url_decode(public["x"])
        pub_point = decode_point(pub_raw)
        r_point = decode_point(signature[:32])
    except Exception:
        return False
    # Reject small-order public key / R points ([8]P == identity).
    if mul(8, pub_point) == (0, 1) or mul(8, r_point) == (0, 1):
        return False
    s_value = int.from_bytes(signature[32:], "little")
    if s_value >= 2**252 + 27742317777372353535851937790883648493:
        return False
    base_y = 4 * pow(5, -1, q) % q
    base = decode_point(base_y.to_bytes(32, "little"))
    # Base point x is even in the standard encoding used above only after sign fix:
    if base[0] & 1:
        base = (q - base[0], base[1])
    h = int.from_bytes(hashlib.sha512(signature[:32] + pub_raw + signed).digest(), "little")
    return mul(s_value, base) == add(r_point, mul(h, pub_point))

def _verify_passkey_signature(public, signed, signature):
    try:
        alg = public.get("alg")
        if alg == -7:
            return _verify_es256(public, signed, signature)
        if alg == -257:
            return _verify_rs256(public, signed, signature)
        if alg == -8:
            return _verify_eddsa(public, signed, signature)
    except Exception:
        return False
    return False

def _cose_key_to_store(cose):
    if not isinstance(cose, dict):
        raise ValueError("bad COSE key")
    kty, alg = cose.get(1), cose.get(3)
    if kty == 2 and alg == -7 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
            raise ValueError("bad EC key")
        return {"kty": kty, "alg": alg, "x": _b64url_encode(x), "y": _b64url_encode(y)}
    if kty == 3 and alg == -257:
        n, e = cose.get(-1), cose.get(-2)
        if not (isinstance(n, bytes) and isinstance(e, bytes) and 256 <= len(n) <= 512 and 1 <= len(e) <= 5):
            raise ValueError("bad RSA key")
        _n, _e = int.from_bytes(n, "big"), int.from_bytes(e, "big")
        if _n.bit_length() < 2047 or _n % 2 == 0 or _e < 3 or _e % 2 == 0 or _e >= 2**33:
            raise ValueError("bad RSA key")
        return {"kty": kty, "alg": alg, "n": _b64url_encode(n), "e": _b64url_encode(e)}
    if kty == 1 and alg == -8 and cose.get(-1) == 6:
        x = cose.get(-2)
        if not (isinstance(x, bytes) and len(x) == 32):
            raise ValueError("bad Ed25519 key")
        if x.hex() in ("0000000000000000000000000000000000000000000000000000000000000000",
                       "0100000000000000000000000000000000000000000000000000000000000000",
                       "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
                       "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
                       "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"):
            raise ValueError("bad Ed25519 key")
        return {"kty": kty, "alg": alg, "x": _b64url_encode(x)}
    raise ValueError("unsupported passkey algorithm")

def _parse_auth_data(auth_data, rp_id, require_attested=False):
    if not isinstance(auth_data, (bytes, bytearray)) or not (37 <= len(auth_data) <= 4096):
        raise ValueError("bad authenticator data")
    auth_data = bytes(auth_data)
    if not rp_id or not hmac.compare_digest(auth_data[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise ValueError("RP ID mismatch")
    flags = auth_data[32]
    if not flags & 0x01 or not flags & 0x04:  # user present + user verified
        raise ValueError("user verification required")
    counter = int.from_bytes(auth_data[33:37], "big")
    result = {"flags": flags, "counter": counter}
    offset = 37
    if flags & 0x40:
        if len(auth_data) < 55:
            raise ValueError("bad attested credential data")
        cred_len = int.from_bytes(auth_data[53:55], "big")
        if not (16 <= cred_len <= 1023):
            raise ValueError("bad credential ID")
        cred_id = auth_data[55:55+cred_len]
        if len(cred_id) != cred_len:
            raise ValueError("bad credential ID")
        cose, offset = _cbor_decode(auth_data, 55 + cred_len)
        result["credential_id"] = cred_id
        result["public_key"] = _cose_key_to_store(cose)
    elif require_attested:
        raise ValueError("attested credential data required")
    if flags & 0x80:  # extension data must consume the rest exactly
        _ext, offset = _cbor_decode(auth_data, offset)
    if offset != len(auth_data):
        raise ValueError("trailing authenticator data")
    return result

def _passkey_rp_id():
    host = _effective_host()
    if not _host_is_valid(host) or "_" in host:
        return ""
    try:
        ipaddress.ip_address(host)
        return ""  # WebAuthn RP IDs cannot be IP addresses (use a domain/localhost)
    except ValueError:
        pass
    return host
def _passkey_available():
    """Passkey needs a domain (or localhost) over https (localhost may use http)."""
    rp_id = _passkey_rp_id()
    if not rp_id:
        return False
    return _request_is_https() or rp_id == "localhost"

def _check_client_data(raw, expected_type, challenge):
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > 8192:
        raise ValueError("bad client data")
    data = json.loads(bytes(raw).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("bad client data")
    if data.get("type") != expected_type or data.get("crossOrigin"):
        raise ValueError("bad client data type")
    if not secrets.compare_digest(str(data.get("challenge", "")).encode(), str(challenge).encode()):
        raise ValueError("challenge mismatch")
    origin = urlparse(str(data.get("origin", "")))
    rp_id = _passkey_rp_id()
    if not rp_id or (origin.hostname or "").lower() != rp_id:
        raise ValueError("origin mismatch")
    if origin.scheme != "https" and not (rp_id == "localhost" and origin.scheme == "http"):
        raise ValueError("Passkey 需要 HTTPS")
    # Only compare against a forwarded proto that was actually sent (and
    # trusted); a proxy that strips it must not break https origins.
    forwarded_proto = _forwarded_header("X-Forwarded-Proto").lower()
    if forwarded_proto in ("http", "https") and _proxy_headers_trusted() \
            and origin.scheme != forwarded_proto:
        raise ValueError("origin scheme mismatch")
    return data

def _challenge_store_update(mutator):
    with _file_lock(CHALLENGE_FILE):
        try:
            with open(CHALLENGE_FILE, "r", encoding="utf-8") as f:
                store = json.load(f)
            if not isinstance(store, dict):
                store = {}
        except Exception:
            store = {}
        now = time.time()
        store = {k: v for k, v in store.items()
                 if isinstance(v, dict) and float(v.get("expires", 0)) > now}
        result = mutator(store)
        # Bound store size: keep newest 200.
        if len(store) > 200:
            store = dict(sorted(store.items(), key=lambda kv: kv[1].get("expires", 0))[-200:])
        _atomic_write_json(CHALLENGE_FILE, store)
        return result

def _new_passkey_challenge(kind, name="", reauthed=False):
    challenge = _b64url_encode(secrets.token_bytes(32))
    challenge_id = secrets.token_urlsafe(24)
    record = {"kind": kind, "challenge": challenge, "rp_id": _passkey_rp_id(),
              "expires": time.time() + 300, "name": str(name)[:40], "reauthed": bool(reauthed)}
    _challenge_store_update(lambda store: store.__setitem__(challenge_id, record))
    session[f"passkey_{kind}_challenge_id"] = challenge_id
    session.pop(f"passkey_{kind}_challenge", None)
    return challenge

class _PasskeyChallengeExpired(ValueError):
    pass
def _take_passkey_challenge(kind):
    challenge_id = session.pop(f"passkey_{kind}_challenge_id", None)
    if not challenge_id:
        raise _PasskeyChallengeExpired("challenge expired")
    def _pop(store):
        return store.pop(str(challenge_id), None)
    saved = _challenge_store_update(_pop)
    if not isinstance(saved, dict) or saved.get("kind") != kind or float(saved.get("expires", 0)) < time.time():
        raise _PasskeyChallengeExpired("challenge expired")
    if saved.get("rp_id") != _passkey_rp_id():
        raise ValueError("RP ID mismatch")
    return saved

def _passkey_list(cfg):
    return [item for item in cfg.get("passkeys", []) if isinstance(item, dict) and item.get("id")]

def _has_passkey_for_current_domain(cfg):
    rp_id = _passkey_rp_id()
    return bool(rp_id) and any(pk.get("rp_id") == rp_id for pk in _passkey_list(cfg))

PAID_REPORT_DIR = os.path.join(BASE_DIR, "export")

@app.route("/cyberpunk2077.jpg")
def cyberpunk2077_background():
    bg_path = os.path.join(BASE_DIR, "cyberpunk2077.jpg")
    if not os.path.isfile(bg_path):
        return "Not found.", 404
    return send_file(bg_path, mimetype="image/jpeg", conditional=True)


_CSRF_COOKIE = "csrf_token"
def _valid_csrf_value(value):
    return bool(value) and bool(re.fullmatch(r"[A-Za-z0-9_-]{32,128}", str(value)))

def _csrf_cookie_values():
    """All csrf_token cookie values sent, in header order.

    Legacy duplicates (per-app paths from before the shared
    path=/ cookie, or a Secure + non-Secure pair from proxy scheme
    changes) make the browser send two values: JS document.cookie
    reads the first, while request.cookies may surface another.
    Accepting a supplied token that matches any cookie the browser
    actually sent keeps double-submit protection (an attacker site
    cannot read either value) without rejecting genuine posts.
    Same approach as the mounted apps."""
    values = []
    for part in (request.headers.get("Cookie", "") or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == _CSRF_COOKIE and value and value not in values:
            values.append(value)
    return values

@app.before_request
def _portal_security_guard():
    host = _effective_host()
    if not _host_is_valid(host):
        return "Bad host.", 400
    raw_cookie_values = _csrf_cookie_values()
    cookie_values = [v for v in raw_cookie_values if _valid_csrf_value(v)]
    cookie_token = cookie_values[0] if cookie_values else ""
    g.csrf_token = cookie_token or secrets.token_urlsafe(32)
    g.csrf_cookie_needs_set = not cookie_values
    g.csrf_cookie_duplicates = len(raw_cookie_values) > 1
    # Session revocation: auth_version bump invalidates other sessions.
    if session.get("portal_logged_in"):
        current_version = _current_auth_version()
        try:
            login_expires_at = float(session.get("login_expires_at") or 0)
        except (TypeError, ValueError):
            login_expires_at = 0
        session_expired = bool(login_expires_at and login_expires_at <= time.time())
        if session_expired or (current_version is not None and session.get("auth_version") != current_version):
            session.clear()
            g.clear_portal_cookie = True  # dead token: clear it on the way out
            if request.method == "POST":
                # Browser form posts go back to the login page; only
                # fetch/API calls get a JSON 401.
                is_api = (request.is_json
                          or request.headers.get("X-Requested-With", "") in ("fetch", "XMLHttpRequest")
                          or request.headers.get("Sec-Fetch-Mode", "").strip().lower() == "cors"
                          or ("application/json" in request.headers.get("Accept", "")
                              and "text/html" not in request.headers.get("Accept", "")))
                if is_api:
                    return jsonify({"ok": False, "error": "登入已失效，請重新登入。"}), 401
                return redirect(url_for("login"))
            if request.path.startswith("/paid-reports"):
                return jsonify({"ok": False, "error": "登入已失效，請重新登入。"}), 401
    if request.method == "POST":
        sec_fetch = request.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch and sec_fetch not in ("same-origin", "same-site", "none"):
            return jsonify({"ok": False, "error": "CSRF check failed"}), 403
        origin = request.headers.get("Origin", "").strip()
        referer = request.headers.get("Referer", "").strip()
        source = origin or referer
        source_host = ""
        if source:
            parsed = urlparse(source)
            source_host = _normalize_host_value(parsed.hostname or "")
            if parsed.scheme not in ("http", "https"):
                return jsonify({"ok": False, "error": "CSRF check failed"}), 403
            # Sec-Fetch-Site: same-origin is browser-generated and cannot
            # be spoofed by a web attacker; behind Nginx Proxy Manager
            # the forwarded/internal Host may differ from Origin, which
            # must not reject genuine posts. The CSRF token check below
            # still applies. Same bypass as the mounted apps and the
            # mounted-app guard.
            if sec_fetch != "same-origin" and source_host != host:
                return jsonify({"ok": False, "error": "CSRF check failed"}), 403
        supplied = request.headers.get("X-CSRF-Token", "") or request.form.get("csrf_token", "")
        # Game blueprints (/big2/, /dinogame/) have no salary data and their
        # own JS; Origin/Sec-Fetch checks above still apply to them.
        game_path = request.path.startswith(("/big2/", "/dinogame/"))
        token_ok = _valid_csrf_value(supplied) and any(
            secrets.compare_digest(str(supplied).encode("utf-8"), value.encode("utf-8"))
            for value in cookie_values)
        if sec_fetch == "same-site":
            # Same-site (e.g. scheme change on the same host) is allowed only
            # with an Origin/Referer host match and, outside the games, a
            # valid CSRF token.
            if source_host != host or (not game_path and not token_ok):
                return jsonify({"ok": False, "error": "CSRF check failed"}), 403
        if not game_path and not token_ok:
            return jsonify({"ok": False, "error": "CSRF token missing or invalid，請重新整理頁面再試。"}), 403
    if request.path == "/paid-reports" or request.path.startswith("/paid-reports/"):
        if not session.get("portal_logged_in"):
            return "需要先登入。", 401
    return None

@app.after_request
def _portal_security_headers(response):
    if getattr(g, "rotate_csrf", False):
        g.csrf_token = secrets.token_urlsafe(32)
        g.csrf_cookie_needs_set = True
    if getattr(g, "csrf_cookie_needs_set", False):
        response.set_cookie(_CSRF_COOKIE, g.csrf_token, httponly=False,
                            secure=_request_is_https(), samesite="Lax", path="/")
    elif getattr(g, "csrf_cookie_duplicates", False):
        # Canonicalise duplicates onto the shared path=/ cookie (first
        # value, the one JS reads), same as the mounted apps.
        response.set_cookie(_CSRF_COOKIE, g.csrf_token,
                            max_age=30 * 24 * 60 * 60, httponly=False,
                            secure=_request_is_https(), samesite="Lax", path="/")
    if getattr(g, "csrf_cookie_duplicates", False) or getattr(g, "rotate_csrf", False):
        # Expire any legacy per-app-path duplicates so browsers stop
        # sending two csrf_token cookies. Delete both Secure variants:
        # a legacy Secure cookie is not reliably removed by an insecure
        # deletion behind a proxy.
        legacy_paths = set(MOUNT_PATHS)
        for entry in MOUNTED_APPS.values():
            legacy_paths.update(entry["manifest"].get("csrf_legacy_cookie_paths") or ())
        for legacy_path in sorted(legacy_paths):
            for secure_flag in (True, False):
                response.delete_cookie(_CSRF_COOKIE, path=legacy_path,
                                       samesite="Lax", secure=secure_flag)
    if getattr(g, "clear_portal_cookie", False) and not any(
            h.lower().startswith("portal_access=") for h in response.headers.getlist("Set-Cookie")):
        response.delete_cookie("portal_access", path="/", secure=_request_is_https(), samesite="Lax")
    if _request_is_https():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
    if request.path.startswith(("/big2/", "/dinogame/", "/djdino/")):
        response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
    else:
        response.headers.setdefault("Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
            "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://cdn.jsdelivr.net https://fonts.googleapis.com; "
            "font-src 'self' data: https://cdnjs.cloudflare.com https://fonts.gstatic.com; "
            "img-src 'self' data: blob:; connect-src 'self'; media-src 'self' blob:; "
            "frame-src 'self' http: https:; frame-ancestors 'self'; base-uri 'self'; "
            "form-action 'self'; object-src 'none'")
    if session.get("portal_logged_in") or request.path in ("/", "/logout") or \
            request.path.startswith(("/paid-reports", "/passkey/", "/save_", "/update_", "/set_language", "/get_language")):
        response.headers["Cache-Control"] = "no-store"
    return response

@app.errorhandler(413)
def _too_large(_error):
    if request.path.startswith("/paid-reports"):
        return jsonify({"ok": False, "message": "檔案太大（上限 10 MB）。"}), 413
    return jsonify({"ok": False, "error": "Request too large"}), 413

@app.route("/paid-reports/")
def paid_reports_page():
    return render_template_string(PAID_REPORT_TEMPLATE, csrf_js=_CSRF_JS)

@app.route("/paid-reports/list")
def list_paid_reports():
                                                                              
    os.makedirs(PAID_REPORT_DIR, exist_ok=True)
    files = []
    for name in os.listdir(PAID_REPORT_DIR):
        full_path = os.path.join(PAID_REPORT_DIR, name)
        if not os.path.isfile(full_path) or os.path.islink(full_path) or name.startswith("."):
            continue
        try:
            stat = os.stat(full_path)
        except OSError:
            continue
        ext = os.path.splitext(name)[1].lower()
        files.append({
            "name": name,
            "modified": stat.st_mtime,
            "modified_text": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            "size": stat.st_size,
            "size_text": (f"{stat.st_size / 1024:.1f} KB" if stat.st_size < 1024 * 1024 else f"{stat.st_size / (1024 * 1024):.2f} MB"),
            "is_image": ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"),
            "is_document": ext in (".xlsx", ".pdf"),
            "preview_url": url_for("preview_paid_report", filename=name),
        })
    files.sort(key=lambda item: item["modified"], reverse=True)
    return jsonify({"files": files, "folder": "export"})

_UPLOAD_EXTS = {".pdf", ".xlsx", ".xls", ".jpg", ".jpeg", ".png", ".csv", ".webp", ".gif"}
_UPLOAD_MAX_BYTES = 10 * 1024 * 1024
_UPLOAD_QUOTA_BYTES = 500 * 1024 * 1024

def _xlsx_zip_ok(path):
    import zipfile
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > 1000:
                return False
            total = 0
            for info in infos:
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/"):
                    return False
                if info.flag_bits & 0x1:
                    return False
                total += info.file_size
                if total > 50 * 1024 * 1024:
                    return False
                if info.compress_size and info.file_size / max(1, info.compress_size) > 100 and info.file_size > 1024 * 1024:
                    return False
            return total > 0
    except Exception:
        return False

def _upload_magic_ok(ext, head, path):
    if ext == ".pdf":
        return head.startswith(b"%PDF-")
    if ext in (".jpg", ".jpeg"):
        return head.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if ext == ".webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == ".xls":
        return head.startswith(b"\xd0\xcf\x11\xe0")
    if ext == ".xlsx":
        return head.startswith(b"PK\x03\x04") and _xlsx_zip_ok(path)
    if ext == ".csv":
        return b"\x00" not in head
    return False

@app.route("/paid-reports/upload", methods=["POST"])
def upload_paid_report():
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify({"ok": False, "message": "請先選擇要上載的檔案。"}), 400
    safe_name = uploaded.filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    ext = os.path.splitext(safe_name)[1].lower()
    if (not safe_name or safe_name in (".", "..") or safe_name.startswith(".")
            or len(safe_name) > 180 or any(ord(c) < 32 for c in safe_name)):
        return jsonify({"ok": False, "message": "檔案名稱無效。"}), 400
    if ext not in _UPLOAD_EXTS:
        return jsonify({"ok": False, "message": "不支援呢種檔案格式（只限 PDF / Excel / JPG / PNG / CSV）。"}), 415
    if request.content_length and request.content_length > _UPLOAD_MAX_BYTES + 65536:
        return jsonify({"ok": False, "message": "檔案太大（上限 10 MB）。"}), 413
    os.makedirs(PAID_REPORT_DIR, mode=0o700, exist_ok=True)
    _secure_chmod(PAID_REPORT_DIR, 0o700)
    destination = os.path.join(PAID_REPORT_DIR, safe_name)
    if os.path.lexists(destination):
        return jsonify({"ok": False, "message": "已有相同名稱的檔案，請改名後再上載（不會覆寫）。"}), 409
    try:
        existing_total = sum(os.path.getsize(os.path.join(PAID_REPORT_DIR, n))
                             for n in os.listdir(PAID_REPORT_DIR)
                             if os.path.isfile(os.path.join(PAID_REPORT_DIR, n))
                             and not os.path.islink(os.path.join(PAID_REPORT_DIR, n)))
    except OSError:
        existing_total = 0
    tmp_path = os.path.join(PAID_REPORT_DIR, f".upload-{secrets.token_hex(8)}.tmp")
    size = 0
    head = b""
    try:
        fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = uploaded.stream.read(65536)
                if not chunk:
                    break
                if len(head) < 512:
                    head += chunk[:512 - len(head)]
                size += len(chunk)
                if size > _UPLOAD_MAX_BYTES:
                    return jsonify({"ok": False, "message": "檔案太大（上限 10 MB）。"}), 413
                if existing_total + size > _UPLOAD_QUOTA_BYTES:
                    return jsonify({"ok": False, "message": "檔案空間已滿（總上限 500 MB）。"}), 413
                out.write(chunk)
        if size == 0 or not _upload_magic_ok(ext, head, tmp_path):
            return jsonify({"ok": False, "message": "檔案內容與格式不符，已拒絕上載。"}), 415
        try:
            os.link(tmp_path, destination)  # atomic no-overwrite
        except FileExistsError:
            return jsonify({"ok": False, "message": "已有相同名稱的檔案，請改名後再上載（不會覆寫）。"}), 409
        _secure_chmod(destination, 0o600)
    except OSError:
        app.logger.exception("Failed to save uploaded paid report")
        return jsonify({"ok": False, "message": "檔案上載失敗，請檢查資料夾權限。"}), 500
    finally:
        try:
            if os.path.lexists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return jsonify({"ok": True, "message": "上載成功。", "name": safe_name})

@app.route("/paid-reports/rename", methods=["POST"])
def rename_paid_report():
                                                        
    payload = request.get_json(silent=True) or {}
    old_name = str(payload.get("name", "")).strip()
    new_name = str(payload.get("new_name", "")).strip()
    safe_old = old_name.replace("\\", "/").rsplit("/", 1)[-1]
    safe_new = new_name.replace("\\", "/").rsplit("/", 1)[-1]
    if (not safe_old or safe_old != old_name or safe_old.startswith(".") or safe_old in (".", "..")
            or not safe_new or safe_new != new_name or safe_new.startswith(".") or safe_new in (".", "..")):
        return jsonify({"ok": False, "message": "檔案名稱無效。"}), 400
    os.makedirs(PAID_REPORT_DIR, exist_ok=True)
    old_path = os.path.join(PAID_REPORT_DIR, safe_old)
    new_path = os.path.join(PAID_REPORT_DIR, safe_new)
    if not os.path.isfile(old_path) or os.path.islink(old_path):
        return jsonify({"ok": False, "message": "找不到要改名的檔案。"}), 404
    if os.path.splitext(safe_new)[1].lower() not in _UPLOAD_EXTS or len(safe_new) > 180:
        return jsonify({"ok": False, "message": "新檔案名稱格式不支援。"}), 415
    if safe_old == safe_new:
        return jsonify({"ok": True, "name": safe_new, "message": "檔案名稱沒有變更。"})
    if os.path.lexists(new_path):
        return jsonify({"ok": False, "message": "已有相同名稱的檔案，請使用其他名稱。"}), 409
    try:
        os.rename(old_path, new_path)
    except OSError:
        app.logger.exception("Failed to rename paid report")
        return jsonify({"ok": False, "message": "檔案改名失敗。"}), 500
    return jsonify({"ok": True, "name": safe_new, "message": "檔案改名成功。"})

@app.route("/paid-reports/delete", methods=["POST"])
def delete_paid_report():
                                                        
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name", "")).strip()
    safe_name = name.replace("\\", "/").rsplit("/", 1)[-1]
    if not safe_name or safe_name != name or safe_name.startswith(".") or safe_name in (".", ".."):
        return jsonify({"ok": False, "message": "檔案名稱無效。"}), 400
    full_path = os.path.join(PAID_REPORT_DIR, safe_name)
    if not os.path.isfile(full_path) or os.path.islink(full_path):
        return jsonify({"ok": False, "message": "找不到要刪除的檔案。"}), 404
    try:
        os.remove(full_path)
    except OSError:
        app.logger.exception("Failed to delete paid report")
        return jsonify({"ok": False, "message": "檔案刪除失敗。"}), 500
    return jsonify({"ok": True, "name": safe_name, "message": "檔案已刪除。"})

@app.route("/paid-reports/download/<path:filename>")
def download_paid_report(filename):
                                                        
    safe_name = os.path.basename(filename)
    if safe_name != filename or safe_name.startswith("."):
        return "找不到檔案。", 404
    full_path = os.path.join(PAID_REPORT_DIR, safe_name)
    if not os.path.isfile(full_path) or os.path.islink(full_path):
        return "找不到檔案。", 404
    return send_file(full_path, as_attachment=True, download_name=safe_name, conditional=True)

@app.route("/paid-reports/preview/<path:filename>")
def preview_paid_report(filename):
                                                                               
    safe_name = os.path.basename(filename)
    if safe_name != filename or safe_name.startswith("."):
        return "找不到檔案。", 404
    full_path = os.path.join(PAID_REPORT_DIR, safe_name)
    if not os.path.isfile(full_path) or os.path.islink(full_path):
        return "找不到檔案。", 404
    ext = os.path.splitext(safe_name)[1].lower()
    mimetypes = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}
    if ext == ".xlsx":
        if not _xlsx_zip_ok(full_path):
            return "無法預覽此 Excel 檔案。", 422
        from openpyxl import load_workbook
        try:
            workbook = load_workbook(full_path, read_only=True, data_only=True)
            try:
                sheets = []
                for sheet in workbook.worksheets:
                    rows = list(sheet.iter_rows(min_row=1, max_row=min(sheet.max_row or 1, 2000), max_col=min(sheet.max_column or 1, 100), values_only=True))
                    sheets.append((sheet.title, rows, (sheet.max_row or 0) > 2000 or (sheet.max_column or 0) > 100))
            finally:
                workbook.close()
        except Exception:
            app.logger.exception("Excel preview failed")
            return "無法預覽此 Excel 檔案。", 422
        return render_template_string(EXCEL_PREVIEW_TEMPLATE, filename=safe_name, sheets=sheets)
    mimetypes[".pdf"] = "application/pdf"
    if ext not in mimetypes:
        return "此檔案格式不支援預覽。", 415
    return send_file(full_path, mimetype=mimetypes[ext], as_attachment=False, download_name=safe_name, conditional=True)

EXCEL_PREVIEW_TEMPLATE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{{ filename }}</title><style>
body{font-family:system-ui,sans-serif;margin:16px;background:#fff;color:#18251c} h1{font-size:18px;overflow-wrap:anywhere} h2{font-size:15px;color:#196c3e} .sheet{overflow:auto;margin-bottom:24px} table{border-collapse:collapse;font-size:13px} td,th{border:1px solid #ccd5ce;padding:7px 10px;white-space:pre-wrap;min-width:45px} th{background:#e6f2e8;color:#285a39} tr:nth-child(even) td{background:#f5f8f5} p{font-size:12px;color:#52655a}</style></head><body><h1>📊 {{ filename }}</h1><p>唯讀預覽（顯示儲存的儲存格數值，非完整 Excel 排版）</p>
{% for name, rows, truncated in sheets %}<h2>{{ name }}</h2>{% if truncated %}<p>預覽最多顯示 2,000 行及 100 欄。</p>{% endif %}<div class="sheet"><table>{% for row in rows %}<tr><th>{{ loop.index }}</th>{% for value in row %}<td>{{ value if value is not none else '' }}</td>{% endfor %}</tr>{% endfor %}</table></div>{% endfor %}</body></html>"""

PAID_REPORT_TEMPLATE = r"""<!DOCTYPE html><html lang="zh-Hant" data-bs-theme="dark" data-theme="cyberpunk"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>🗂️ 檔案</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet" integrity="sha384-9ndCyUaIbzAi2FUVXJi0CjmCapSmO7SnpJef0486qhLnuZ2cdeRhO02iuK6FUUVM" crossorigin="anonymous">
<style>        html, body { width: 100%; height: 100%; margin: 0; }
        body {
            background-color: #0b140e;
            color: #e0e0e0;
            padding: 0 !important;
            overflow: hidden;
            display: flex;
            flex-direction: column;
            transition: background-color 0.3s ease, color 0.3s ease;
        }
        .liquid-glass-card {
            background: rgba(20, 32, 23, 0.65);
            backdrop-filter: blur(16px);
            -webkit-backdrop-filter: blur(16px);
            border: 1px solid rgba(255, 255, 255, 0.08);
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
            border-radius: 12px;
            transition: transform 0.2s ease, box-shadow 0.2s ease;
        }
        .liquid-glass-card:hover {
            box-shadow: 0 15px 35px rgba(40, 167, 69, 0.15);
        }
        /* Cyberpunk 2077 v3 - NIGHT CITY HUD. Poster is the background: light overlay + glass cards, so the poster shows through. Paid/work/off colours kept. Layout unchanged. */
        @keyframes cpTodayPulse { 0%,100% { box-shadow: 0 0 10px rgba(252,238,10,.8); } 50% { box-shadow: 0 0 26px rgba(0,240,255,.9); } }
        html[data-theme="cyberpunk"] { background-color: #05010f !important; min-height: 100% !important; }
        html[data-theme="cyberpunk"] body { background-color: #05010f !important; min-height: 100vh !important; min-height: 100dvh !important; box-sizing: border-box !important; color: #e8f6ff !important; font-family: "Rajdhani", "Orbitron", system-ui, sans-serif !important; }
        html[data-theme="cyberpunk"] body::before { content: "" !important; position: fixed !important; inset: 0 !important; z-index: 0 !important; pointer-events: none !important; background-image: linear-gradient(180deg, rgba(5,1,15,.30) 0%, rgba(5,1,15,.42) 45%, rgba(5,1,15,.58) 100%), repeating-linear-gradient(0deg, rgba(255,255,255,.03) 0 1px, transparent 1px 3px), repeating-linear-gradient(90deg, rgba(0,240,255,.03) 0 1px, transparent 1px 90px), url('/cyberpunk2077.jpg') !important; background-size: cover !important; background-position: center 12% !important; background-repeat: no-repeat !important; }
        html[data-theme="cyberpunk"] .liquid-glass-card { background: rgba(5,1,15,.52) !important; backdrop-filter: blur(6px) saturate(160%) !important; -webkit-backdrop-filter: blur(6px) saturate(160%) !important; border: 1px solid rgba(252,238,10,.85) !important; border-top: 3px solid #fcee0a !important; box-shadow: inset 0 6px 0 rgba(0,240,255,.30), 0 0 0 1px rgba(0,240,255,.35), 0 10px 30px rgba(0,0,0,.5) !important; }
        html[data-theme="cyberpunk"] .liquid-glass-card:hover { box-shadow: inset 0 6px 0 rgba(0,240,255,.45), 0 0 0 1px rgba(0,240,255,.6), 0 0 32px rgba(252,238,10,.35) !important; }
        html[data-theme="cyberpunk"] .paid-file-pane { border-color: rgba(252,238,10,.6) !important; background: rgba(5,1,15,.45) !important; }
        html[data-theme="cyberpunk"] .paid-pane-heading { color: #fcee0a !important; border-bottom-color: rgba(252,238,10,.45) !important; font-family: "Orbitron", "Rajdhani", sans-serif !important; letter-spacing: .08em !important; text-transform: uppercase !important; }
        html[data-theme="cyberpunk"] .paid-file-row { border-bottom-color: rgba(0,240,255,.20) !important; color: #e8f6ff !important; }
        html[data-theme="cyberpunk"] .paid-file-row:hover { background: rgba(0,240,255,.16) !important; }
        html[data-theme="cyberpunk"] .paid-file-row.active { background: rgba(252,238,10,.28) !important; box-shadow: inset 3px 0 #fcee0a !important; }
        html[data-theme="cyberpunk"] .paid-file-name { color: #e8f6ff !important; font-weight: 700 !important; }
        html[data-theme="cyberpunk"] .btn { font-family: "Orbitron", "Rajdhani", sans-serif !important; font-weight: 800 !important; letter-spacing: .06em !important; text-transform: uppercase !important; clip-path: polygon(10px 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%, 0 10px) !important; }
        html[data-theme="cyberpunk"] .btn-success { background: #fcee0a !important; border-color: #fcee0a !important; color: #000 !important; box-shadow: 0 0 18px rgba(252,238,10,.55) !important; }
        html[data-theme="cyberpunk"] .btn-outline-primary, html[data-theme="cyberpunk"] .btn-outline-success { color: #00f0ff !important; border-color: #00f0ff !important; background: rgba(0,240,255,.12) !important; }
        html[data-theme="cyberpunk"] .btn-outline-warning { color: #fcee0a !important; border-color: #fcee0a !important; background: rgba(252,238,10,.12) !important; }
        html[data-theme="cyberpunk"] .btn-outline-danger { color: #ff003c !important; border-color: #ff003c !important; background: rgba(255,0,60,.14) !important; }
        html[data-theme="cyberpunk"] .form-select, html[data-theme="cyberpunk"] .form-control { background-color: rgba(5,1,15,.65) !important; color: #fcee0a !important; border: 1px solid #00f0ff !important; }
        html[data-theme="cyberpunk"] .form-select:focus, html[data-theme="cyberpunk"] .form-control:focus { border-color: #fcee0a !important; box-shadow: 0 0 0 3px rgba(252,238,10,.30) !important; }
        .paid-explorer { display:grid; grid-template-columns:minmax(0, 1fr); flex:1 1 auto; min-height:0; height:auto; }
        .paid-file-pane { min-width:0; min-height:0; border:1px solid var(--bs-border-color); border-radius:10px; overflow:hidden; background:rgba(127,127,127,.045); display:flex; flex-direction:column; }
        .paid-pane-heading { display:flex; justify-content:space-between; align-items:center; gap:8px; padding:10px 12px; font-size:13px; font-weight:700; border-bottom:1px solid var(--bs-border-color); flex:0 0 auto; }
        .paid-file-list { flex:1 1 auto; min-height:0; overflow-y:auto; overflow-x:hidden; overscroll-behavior:contain; -webkit-overflow-scrolling:touch; }
        .paid-file-row { width:100%; display:flex; align-items:center; gap:8px; padding:8px 10px; border:0; border-bottom:1px solid var(--bs-border-color); background:transparent; color:var(--bs-body-color); text-align:left; cursor:pointer; font-size:12px; line-height:1.35; }
        .paid-file-row:hover { background:rgba(25,135,84,.10); }
        .paid-file-row.active { background:rgba(25,135,84,.20); box-shadow:inset 3px 0 #198754; }
        .paid-file-icon { flex:0 0 20px; font-size:16px; }
        .paid-file-info { min-width:0; flex:1; }
        .paid-file-name { display:block; overflow-wrap:anywhere; font-weight:650; }
        .paid-file-meta { display:block; margin-top:3px; opacity:.7; font-size:10px; }
        #paidImageFullscreen { display:none; position:fixed; inset:0; z-index:2147483647; background:rgba(0,0,0,.96); align-items:center; justify-content:center; padding:24px; isolation:isolate; transform:none !important; transform-style:flat !important; perspective:none !important; }
        #paidImageFullscreen.open { display:flex; }
        #paidImageFullscreen img { display:block; width:auto; height:auto; max-width:100%; max-height:100%; object-fit:contain; transform:none !important; filter:none !important; }
        #paidDocumentFullscreen { width:100%; height:100%; border:0; background:white; }
        #paidImageFullscreen [hidden] { display:none !important; }
        #paidImageFullscreen.document-preview { padding:64px 12px 12px; }
        #paidImageFullscreenClose { position:absolute; top:12px; left:12px; z-index:2147483647; width:42px; height:42px; border:1px solid #ffffff88; border-radius:50%; background:#151515e8; color:#fff; font-size:27px; line-height:1; cursor:pointer; transform:none !important; }
        @media (max-width: 767.98px) { #paidReportsCard { padding:12px !important; } .paid-explorer { grid-template-columns:minmax(0, 1fr); min-height:0; } .paid-file-pane { min-height:0; } .paid-file-list { max-height:none; min-height:0; } }


.paid-status{display:none;margin:0 0 10px;padding:10px 12px;border-radius:8px;font-size:14px;font-weight:700;position:relative;z-index:2}
.paid-status.show{display:block}
.paid-status.error{background:rgba(255,0,60,.18);border:1px solid #ff003c;color:#ffd7e0}
.paid-status.success{background:rgba(0,240,255,.14);border:1px solid #00f0ff;color:#d8fbff}
#paidDeleteConfirm{position:fixed;inset:0;z-index:2147483646;background:rgba(0,0,0,.72);display:flex;align-items:center;justify-content:center;padding:20px}
#paidDeleteConfirm[hidden]{display:none !important}
.paid-delete-box{width:min(440px,100%);background:rgba(5,1,15,.96);border:2px solid #ff003c;border-radius:14px;padding:22px;color:#e8f6ff;box-shadow:0 0 32px rgba(255,0,60,.45);box-sizing:border-box}
.paid-delete-box h5{margin:0 0 12px;font-size:20px;font-weight:800;color:#fff}
.paid-delete-name{overflow-wrap:anywhere;background:rgba(255,255,255,.08);border:1px solid rgba(0,240,255,.5);border-radius:8px;padding:10px 12px;font-weight:700;margin:0 0 12px}
.paid-delete-warn{margin:0 0 16px;color:#ffd7e0}
.paid-delete-error{display:none;margin:0 0 14px;padding:10px 12px;border-radius:8px;background:rgba(255,0,60,.18);border:1px solid #ff003c;color:#ffd7e0;font-weight:700;overflow-wrap:anywhere}
.paid-delete-error.show{display:block}
.paid-delete-actions{display:flex;gap:12px;justify-content:flex-end;flex-wrap:wrap}
.paid-delete-actions .btn{min-width:112px;padding:10px 16px;font-size:16px}

#paidReportsCard {flex:1 1 auto; width:100%; height:100%; min-height:0; margin:0 !important; position:relative; z-index:1; display:flex; flex-direction:column; border-radius:0 !important; box-sizing:border-box;}
</style></head><body>
        <!-- 檔案：瀏覽 export 內的歷史匯出檔案 -->
        <div class="card liquid-glass-card p-4 mb-4" id="paidReportsCard">
            <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-3">
                <div class="d-flex align-items-center gap-2">
                    <h4 class="mb-0">🗂️ 檔案</h4>
                    <input type="file" id="paidReportUploadInput" class="d-none" aria-label="選擇要上載的檔案">
                    <button type="button" class="btn btn-success btn-sm" id="paidReportUploadBtn" title="上載檔案" aria-label="上載檔案">⬆️</button>
                    <button type="button" class="btn btn-outline-primary btn-sm" id="paidReportDownloadBtn" title="下載選定檔案" aria-label="下載選定檔案">⬇️</button>
                    <button type="button" class="btn btn-outline-warning btn-sm" id="paidReportRenameBtn" title="重新命名選定檔案" aria-label="重新命名選定檔案">✏️</button>
                    <button type="button" class="btn btn-outline-danger btn-sm" id="paidReportDeleteBtn" title="刪除選定檔案" aria-label="刪除選定檔案">🗑️</button>
                </div>
                <div class="d-flex align-items-center gap-2">
                    <select id="paidReportSort" class="form-select form-select-sm" aria-label="按修改日期排序" title="按修改日期排序" style="width:auto; min-width:145px;">
                        <option value="newest">最新修改在上</option>
                        <option value="oldest">最舊修改在上</option>
                    </select>
                    <button type="button" class="btn btn-success btn-sm paid-whatsapp-btn" id="paidReportWhatsAppBtn" title="以 WhatsApp 發送選定檔案" aria-label="以 WhatsApp 發送選定檔案">
                        <svg viewBox="0 0 32 32" width="20" height="20" aria-hidden="true" focusable="false">
                            <circle cx="16" cy="15" r="12.5" fill="currentColor"/>
                            <path fill="#198754" d="M10.2 8.7c-.4.5-.9 1.3-.9 2.4 0 1.1.8 2.2 1 2.5.1.2 1.7 2.8 4.3 4.1 2.1 1.1 2.6.9 3.1.8.5-.1 1.6-.7 1.8-1.3.2-.6.2-1.1.1-1.2-.1-.1-.4-.2-.8-.4l-1.8-.9c-.2-.1-.4-.2-.6.2l-.8 1c-.2.2-.3.2-.6.1-.3-.1-1.1-.4-2.1-1.3-.8-.7-1.3-1.5-1.5-1.8-.2-.3 0-.4.1-.6l.5-.6c.2-.2.2-.3.3-.5.1-.2 0-.4 0-.5l-.8-1.9c-.2-.5-.4-.4-.6-.4h-.5c-.2 0-.5.1-.7.4Z"/>
                            <path fill="currentColor" d="m5.2 23.4-1.7 6 6.2-1.6z"/>
                        </svg>
                    </button>
                    <button type="button" class="btn btn-outline-success btn-sm" id="refreshPaidReports" title="重新整理" aria-label="重新整理">↻</button>
                </div>
            </div>
            <div id="paidReportStatus" class="paid-status" role="alert" aria-live="polite"></div>
            <div class="paid-explorer">
                <div class="paid-file-pane">
                    <div class="paid-pane-heading">📁 檔案清單 <span id="paidReportCount" class="badge text-bg-secondary">0</span></div>
                    <div id="paidReportFileList" class="paid-file-list" aria-label="檔案清單">
                        <div class="text-secondary small p-3">正在載入檔案…</div>
                    </div>
                </div>
            </div>
        </div>

        
        <div id="paidDeleteConfirm" hidden role="dialog" aria-modal="true" aria-labelledby="paidDeleteTitle">
            <div class="paid-delete-box">
                <h5 id="paidDeleteTitle">🗑️ 確認刪除檔案？</h5>
                <p class="paid-delete-name" id="paidDeleteName"></p>
                <p class="paid-delete-warn">刪除後無法復原，確定要刪除呢個檔案？</p>
                <div class="paid-delete-error" id="paidDeleteError" role="alert"></div>
                <div class="paid-delete-actions">
                    <button type="button" class="btn btn-outline-primary" id="paidDeleteCancelBtn">取消</button>
                    <button type="button" class="btn btn-outline-danger" id="paidDeleteConfirmBtn">確認刪除</button>
                </div>
            </div>
        </div>

<div id="paidImageFullscreen" role="dialog" aria-modal="true" aria-label="全屏檔案預覽">
            <button type="button" id="paidImageFullscreenClose" aria-label="退出全屏預覽" title="退出全屏預覽">×</button>
            <img id="paidImageFullscreenImg" alt="檔案全屏預覽">
            <iframe id="paidDocumentFullscreen" title="Excel / PDF 預覽" hidden sandbox="allow-scripts"></iframe>
        </div>


{{ csrf_js | safe }}
<script>
        (function initPaidReportExplorer() {
            const listEl = document.getElementById('paidReportFileList');
            const sortEl = document.getElementById('paidReportSort');
            const countEl = document.getElementById('paidReportCount');
            const refreshBtn = document.getElementById('refreshPaidReports');
            const uploadBtn = document.getElementById('paidReportUploadBtn');
            const downloadBtn = document.getElementById('paidReportDownloadBtn');
            const renameBtn = document.getElementById('paidReportRenameBtn');
            const deleteBtn = document.getElementById('paidReportDeleteBtn');
            const whatsappBtn = document.getElementById('paidReportWhatsAppBtn');
            const uploadInput = document.getElementById('paidReportUploadInput');
            const statusEl = document.getElementById('paidReportStatus');
            const deleteConfirmEl = document.getElementById('paidDeleteConfirm');
            const deleteNameEl = document.getElementById('paidDeleteName');
            const deleteErrorEl = document.getElementById('paidDeleteError');
            const deleteCancelBtn = document.getElementById('paidDeleteCancelBtn');
            const deleteConfirmBtn = document.getElementById('paidDeleteConfirmBtn');
            let pendingDeleteName = '';
            let deleteInProgress = false;
            function showStatus(message, kind) {
                statusEl.textContent = message;
                statusEl.className = 'paid-status show ' + (kind || 'error');
            }
            function hideStatus() { statusEl.className = 'paid-status'; statusEl.textContent = ''; }
            function closeDeleteConfirm() {
                if (deleteInProgress) return;
                deleteConfirmEl.hidden = true;
                pendingDeleteName = '';
                deleteErrorEl.className = 'paid-delete-error';
                deleteErrorEl.textContent = '';
            }
            const fullscreen = document.getElementById('paidImageFullscreen');
            // Keep the overlay outside transformed cards/containers.
            if (fullscreen && fullscreen.parentElement !== document.body) document.body.appendChild(fullscreen);
            const fullscreenImg = document.getElementById('paidImageFullscreenImg');
            const fullscreenDoc = document.getElementById('paidDocumentFullscreen');
            const closeBtn = document.getElementById('paidImageFullscreenClose');
            let reportFiles = [];
            let selectedName = '';
            let preparedShare = null;

            function escapeHtml(value) {
                return String(value).replace(/[&<>"']/g, function(ch) {
                    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];
                });
            }
            function renderFileList() {
                const newestFirst = sortEl.value !== 'oldest';
                const sorted = reportFiles.slice().sort((a, b) => newestFirst ? b.modified - a.modified : a.modified - b.modified);
                countEl.textContent = String(sorted.length);
                if (!sorted.length) {
                    listEl.innerHTML = '<div class="text-secondary small p-3">export 內暫時沒有檔案。匯出 JPG、Excel 或 PDF 後會自動儲存到這裡。</div>';
                    return;
                }
                listEl.innerHTML = sorted.map(file => `
                    <button type="button" class="paid-file-row ${file.name === selectedName ? 'active' : ''}" data-name="${escapeHtml(file.name)}">
                        <span class="paid-file-icon">${file.is_image ? '🖼️' : '📄'}</span>
                        <span class="paid-file-info"><span class="paid-file-name">${escapeHtml(file.name)}</span><span class="paid-file-meta">${escapeHtml(file.modified_text)} · ${escapeHtml(file.size_text)}</span></span>
                    </button>`).join('');
                listEl.querySelectorAll('.paid-file-row').forEach(btn => {
                    btn.addEventListener('click', () => selectFile(btn.dataset.name));
                    btn.addEventListener('dblclick', () => {
                        const file = reportFiles.find(item => item.name === btn.dataset.name);
                        if (!file) return;
                        selectFile(file.name);
                        if (file.is_image || file.is_document) {
                            const url = file.preview_url + '?v=' + encodeURIComponent(file.modified);
                            openFullscreen(url, file.name, file.is_document);
                        }
                    });
                });
            }
            function selectFile(name) {
                const file = reportFiles.find(item => item.name === name);
                if (!file) return;
                if (selectedName !== name) preparedShare = null;
                selectedName = name;
                listEl.querySelectorAll('.paid-file-row').forEach(btn => {
                    btn.classList.toggle('active', btn.dataset.name === selectedName);
                });
            }
            function openFullscreen(url, name, isDocument) {
                fullscreen.classList.toggle('document-preview', !!isDocument);
                fullscreenImg.hidden = !!isDocument;
                fullscreenDoc.hidden = !isDocument;
                if (isDocument) fullscreenDoc.src = url;
                else fullscreenImg.src = url;
                fullscreenImg.alt = name || '檔案全屏預覽';
                fullscreen.classList.add('open');
                document.body.style.overflow = 'hidden';
                closeBtn.focus();
            }
            function closeFullscreen() {
                fullscreen.classList.remove('open');
                fullscreenImg.removeAttribute('src');
                fullscreenDoc.removeAttribute('src');
                fullscreenDoc.hidden = true;
                fullscreenImg.hidden = false;
                fullscreen.classList.remove('document-preview');
                document.body.style.overflow = '';
            }
            async function loadFiles() {
                preparedShare = null;
                listEl.innerHTML = '<div class="text-secondary small p-3">正在載入檔案…</div>';
                try {
                    const response = await fetch({{ url_for('list_paid_reports') | tojson }}, {cache:'no-store'});
                    if (!response.ok) throw new Error('HTTP ' + response.status);
                    const result = await response.json();
                    reportFiles = Array.isArray(result.files) ? result.files : [];
                    renderFileList();
                    if (selectedName && reportFiles.some(file => file.name === selectedName)) renderFileList();
                    else if (!reportFiles.length) selectedName = '';
                } catch (error) {
                    listEl.innerHTML = '<div class="text-danger small p-3">無法載入 export 檔案清單。</div>';
                }
            }
            function selectedFileExists() {
                return !!selectedName && reportFiles.some(file => file.name === selectedName);
            }
            sortEl.addEventListener('change', renderFileList);
            refreshBtn.addEventListener('click', loadFiles);
            uploadBtn.addEventListener('click', () => uploadInput.click());
            downloadBtn.addEventListener('click', () => {
                if (!selectedFileExists()) {
                    window.alert('請先在左邊檔案清單選定要下載的檔案。');
                    return;
                }
                window.location.href = {{ url_for('download_paid_report', filename='__FILENAME__') | tojson }}.replace('__FILENAME__', encodeURIComponent(selectedName));
            });
            whatsappBtn.addEventListener('click', async () => {
                if (!selectedFileExists()) {
                    window.alert('請先在左邊檔案清單選定要發送的檔案。');
                    return;
                }
                const selectedFile = reportFiles.find(item => item.name === selectedName);
                const extension = (selectedFile.name.match(/\.[^.]+$/) || [''])[0].toLowerCase();
                const shareTypes = {
                    '.jpg': 'image/jpeg',
                    '.jpeg': 'image/jpeg',
                    '.pdf': 'application/pdf',
                    '.xls': 'application/vnd.ms-excel',
                    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
                };
                const mimeType = shareTypes[extension];
                if (!mimeType) {
                    window.alert('WhatsApp 分享功能支援 JPG / JPEG、PDF、XLS / XLSX 檔案。');
                    return;
                }
                if (!navigator.share || !navigator.canShare || typeof File !== 'function') {
                    window.alert('此瀏覽器不支援直接分享檔案，請先下載檔案，再於 WhatsApp 附加原檔發送。');
                    return;
                }
                whatsappBtn.disabled = true;
                let originalFile = null;
                let reusedPreparedFile = false;
                try {
                    if (preparedShare && preparedShare.name === selectedFile.name && preparedShare.modified === selectedFile.modified) {
                        originalFile = preparedShare.file;
                        reusedPreparedFile = true;
                    } else {
                        // Excel 預覽網址回傳 HTML，不可用來分享原檔。
                        const downloadUrl = {{ url_for('download_paid_report', filename='__FILENAME__') | tojson }}.replace('__FILENAME__', encodeURIComponent(selectedFile.name));
                        const response = await fetch(downloadUrl, {cache:'no-store', credentials:'same-origin'});
                        if (!response.ok || response.redirected) throw new Error('無法讀取選定的原始檔案，請重新登入或重新整理後再試。');
                        const blob = await response.blob();
                        originalFile = new File([blob], selectedFile.name, {type:mimeType, lastModified:Math.round(selectedFile.modified * 1000)});
                        if (selectedName !== selectedFile.name) return;
                    }
                    if (!navigator.canShare({files:[originalFile]})) {
                        throw new Error('此裝置或瀏覽器不支援分享此檔案格式，請先下載檔案再於 WhatsApp 附加。');
                    }
                    // Safari 下載較大的檔案後可能失去使用者操作授權；再次點擊即可直接分享。
                    if (!reusedPreparedFile && navigator.userActivation && !navigator.userActivation.isActive) {
                        preparedShare = {name:selectedFile.name, modified:selectedFile.modified, file:originalFile};
                        window.alert('檔案已準備好，請再按一次 WhatsApp 按鈕發送。');
                        return;
                    }
                    preparedShare = null;
                    await navigator.share({files:[originalFile], title:selectedFile.name});
                } catch (error) {
                    if (error && error.name === 'AbortError') return;
                    if (error && error.name === 'NotAllowedError' && originalFile && !reusedPreparedFile && selectedName === selectedFile.name) {
                        preparedShare = {name:selectedFile.name, modified:selectedFile.modified, file:originalFile};
                        window.alert('檔案已準備好，請再按一次 WhatsApp 按鈕發送。');
                        return;
                    }
                    preparedShare = null;
                    if (error && error.name === 'NotAllowedError') {
                        window.alert('瀏覽器未允許直接分享，請先下載檔案，再於 WhatsApp 附加原檔發送。');
                    } else {
                        window.alert(error.message || 'WhatsApp 分享失敗，請稍後再試。');
                    }
                } finally {
                    whatsappBtn.disabled = false;
                }
            });
            renameBtn.addEventListener('click', async () => {
                if (!selectedFileExists()) {
                    window.alert('請先在左邊檔案清單選定要改名的檔案。');
                    return;
                }
                const current = selectedName;
                const proposed = window.prompt('請輸入新的檔案名稱：', current);
                if (proposed === null) return;
                const newName = proposed.trim();
                if (!newName) {
                    window.alert('檔案名稱不可留空。');
                    return;
                }
                renameBtn.disabled = true;
                try {
                    const response = await fetch({{ url_for('rename_paid_report') | tojson }}, {
                        method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({name: current, new_name: newName}), cache: 'no-store'
                    });
                    const result = await response.json();
                    if (!response.ok || !result.ok) throw new Error(result.message || '檔案改名失敗。');
                    selectedName = result.name;
                    await loadFiles();
                    if (reportFiles.some(item => item.name === selectedName)) selectFile(selectedName);
                    window.alert(result.message || '檔案改名成功。');
                } catch (error) {
                    window.alert(error.message || '檔案改名失敗。');
                } finally {
                    renameBtn.disabled = false;
                }
            });
            deleteBtn.addEventListener('click', () => {
                hideStatus();
                if (!selectedFileExists()) {
                    showStatus('請先在檔案清單選定要刪除的檔案。', 'error');
                    return;
                }
                pendingDeleteName = selectedName;
                deleteNameEl.textContent = pendingDeleteName;
                deleteErrorEl.className = 'paid-delete-error';
                deleteErrorEl.textContent = '';
                deleteConfirmBtn.disabled = false;
                deleteCancelBtn.disabled = false;
                deleteConfirmBtn.textContent = '確認刪除';
                deleteConfirmEl.hidden = false;
                deleteCancelBtn.focus();
            });
            deleteCancelBtn.addEventListener('click', closeDeleteConfirm);
            deleteConfirmEl.addEventListener('click', event => {
                if (event.target === deleteConfirmEl) closeDeleteConfirm();
            });
            document.addEventListener('keydown', event => {
                if (event.key === 'Escape' && !deleteConfirmEl.hidden) closeDeleteConfirm();
            });
            deleteConfirmBtn.addEventListener('click', async () => {
                const current = pendingDeleteName;
                if (!current || deleteInProgress) return;
                deleteInProgress = true;
                deleteBtn.disabled = true;
                deleteConfirmBtn.disabled = true;
                deleteCancelBtn.disabled = true;
                deleteConfirmBtn.textContent = '刪除中…';
                deleteErrorEl.className = 'paid-delete-error';
                deleteErrorEl.textContent = '';
                try {
                    const response = await fetch({{ url_for('delete_paid_report') | tojson }}, {
                        method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({name: current}), cache: 'no-store', credentials: 'same-origin'
                    });
                    const text = await response.text();
                    let result = {};
                    try { result = text ? JSON.parse(text) : {}; } catch (e) { result = {}; }
                    if (!response.ok || !result.ok) {
                        throw new Error(result.message || result.error || ('檔案刪除失敗（HTTP ' + response.status + '）。'));
                    }
                    selectedName = '';
                    preparedShare = null;
                    deleteInProgress = false;
                    closeDeleteConfirm();
                    await loadFiles();
                    showStatus(result.message || ('檔案已刪除：' + current), 'success');
                } catch (error) {
                    deleteErrorEl.textContent = error.message || '檔案刪除失敗。';
                    deleteErrorEl.className = 'paid-delete-error show';
                } finally {
                    deleteInProgress = false;
                    deleteBtn.disabled = false;
                    deleteConfirmBtn.disabled = false;
                    deleteCancelBtn.disabled = false;
                    deleteConfirmBtn.textContent = '確認刪除';
                }
            });
            uploadInput.addEventListener('change', async () => {
                const file = uploadInput.files && uploadInput.files[0];
                if (!file) return;
                const formData = new FormData();
                formData.append('file', file, file.name);
                uploadBtn.disabled = true;
                const originalLabel = uploadBtn.textContent;
                uploadBtn.textContent = '上載中…';
                try {
                    const response = await fetch({{ url_for('upload_paid_report') | tojson }}, {
                        method: 'POST', body: formData, cache: 'no-store'
                    });
                    const result = await response.json();
                    if (!response.ok || !result.ok) throw new Error(result.message || '上載失敗。');
                    selectedName = result.name;
                    await loadFiles();
                    if (reportFiles.some(item => item.name === selectedName)) selectFile(selectedName);
                    window.alert('上載成功：' + result.name);
                } catch (error) {
                    window.alert(error.message || '檔案上載失敗，請稍後再試。');
                } finally {
                    uploadBtn.disabled = false;
                    uploadBtn.textContent = originalLabel;
                    uploadInput.value = '';
                }
            });
            closeBtn.addEventListener('click', closeFullscreen);
            document.addEventListener('keydown', event => {
                if (event.key === 'Escape' && fullscreen.classList.contains('open')) closeFullscreen();
            });
            fullscreen.addEventListener('click', event => { if (event.target === fullscreen) closeFullscreen(); });
            loadFiles();
        })();


</script><script>
(async function(){
 const maps={en:{},th:{}};
 // 檔案區域的完整多語言字典（包含動態載入、排序、預覽及上載訊息）。
 Object.assign(maps.en, {
  '以 WhatsApp 發送選定檔案':'Share selected file via WhatsApp','確認刪除檔案？':'Delete this file?','刪除後無法復原，確定要刪除呢個檔案？':'This cannot be undone. Delete this file?','確認刪除':'Delete','刪除中…':'Deleting…','請先在檔案清單選定要刪除的檔案。':'Select a file in the list to delete first.','檔案已刪除：':'File deleted: ',
  '檔案':'Files', '檔案清單':'File List', '修改日期':'Modified Date',
  '最新修改在上':'Newest Modified First', '最舊修改在上':'Oldest Modified First',
  '重新整理':'Refresh', '選擇要上載的檔案':'Choose a file to upload', '上載中…':'Uploading…',
  '上載成功：':'Upload successful: ', '上載失敗。':'Upload failed.', '檔案上載失敗，請稍後再試。':'File upload failed. Please try again later.',
  '正在載入檔案…':'Loading files…', '內暫時沒有檔案。匯出 JPG、Excel 或 PDF 後會自動儲存到這裡。':' has no files yet. Exported JPG, Excel or PDF files will be saved here automatically.',
  '請在左邊選擇 JPG 檔案進行預覽。':'Select a JPG file on the left to preview it.',
  '此檔案不是可預覽的圖片格式。':'This file is not a previewable image format.',
  '圖片載入失敗，請重新整理檔案清單。':'Image failed to load. Please refresh the file list.',
  '請先匯出 JPG，檔案會儲存在':'Export a JPG first. Files will be saved in ',
  '無法載入':'Unable to load ', '檔案清單。':' file list.',
  '載入失敗，請按「重新整理」再試。':'Failed to load. Click “Refresh” and try again.',
  '圖片預覽':'Image preview', '按一下放大至全屏預覽':'Click to enlarge to full-screen preview',
  '全屏圖片預覽':'Full-screen image preview', '退出全屏預覽':'Exit full-screen preview',
  '檔案錄全屏預覽':'File full-screen preview', '圖片載入失敗':'Image failed to load'
 });
 Object.assign(maps.th, {
  '以 WhatsApp 發送選定檔案':'แชร์ไฟล์ที่เลือกผ่าน WhatsApp','確認刪除檔案？':'ลบไฟล์นี้?','刪除後無法復原，確定要刪除呢個檔案？':'ลบแล้วกู้คืนไม่ได้ ยืนยันลบไฟล์นี้?','確認刪除':'ยืนยันลบ','刪除中…':'กำลังลบ…','請先在檔案清單選定要刪除的檔案。':'กรุณาเลือกไฟล์ในรายการที่จะลบก่อน','檔案已刪除：':'ลบไฟล์แล้ว: ',
  '檔案':'ไฟล์', '檔案清單':'รายการไฟล์', '修改日期':'วันที่แก้ไข',
  '最新修改在上':'เรียงจากแก้ไขล่าสุด', '最舊修改在上':'เรียงจากแก้ไขเก่าสุด',
  '重新整理':'รีเฟรช', '選擇要上載的檔案':'เลือกไฟล์ที่จะอัปโหลด', '上載中…':'กำลังอัปโหลด…',
  '上載成功：':'อัปโหลดสำเร็จ: ', '上載失敗。':'อัปโหลดไม่สำเร็จ', '檔案上載失敗，請稍後再試。':'อัปโหลดไฟล์ไม่สำเร็จ กรุณาลองอีกครั้งภายหลัง',
  '正在載入檔案…':'กำลังโหลดไฟล์…', '內暫時沒有檔案。匯出 JPG、Excel 或 PDF 後會自動儲存到這裡。':' ยังไม่มีไฟล์ ไฟล์ JPG, Excel หรือ PDF ที่ส่งออกจะถูกบันทึกที่นี่โดยอัตโนมัติ',
  '請在左邊選擇 JPG 檔案進行預覽。':'เลือกไฟล์ JPG ทางด้านซ้ายเพื่อดูตัวอย่าง',
  '此檔案不是可預覽的圖片格式。':'ไฟล์นี้ไม่ใช่รูปแบบภาพที่สามารถดูตัวอย่างได้',
  '圖片載入失敗，請重新整理檔案清單。':'โหลดรูปภาพไม่สำเร็จ กรุณารีเฟรชรายการไฟล์',
  '請先匯出 JPG，檔案會儲存在':'กรุณาส่งออก JPG ก่อน ไฟล์จะถูกบันทึกไว้ที่ ',
  '無法載入':'ไม่สามารถโหลด ', '檔案清單。':' รายการไฟล์ได้',
  '載入失敗，請按「重新整理」再試。':'โหลดไม่สำเร็จ กรุณากด “รีเฟรช” แล้วลองอีกครั้ง',
  '圖片預覽':'ตัวอย่างรูปภาพ', '按一下放大至全屏預覽':'คลิกเพื่อขยายเป็นภาพเต็มหน้าจอ',
  '全屏圖片預覽':'ดูภาพเต็มหน้าจอ', '退出全屏預覽':'ออกจากการดูเต็มหน้าจอ',
  '檔案錄全屏預覽':'ประวัติการจ่ายเงินแบบเต็มหน้าจอ', '圖片載入失敗':'โหลดรูปภาพไม่สำเร็จ'
 });


 let lang='zh-Hant';
 try { const r=await fetch('/get_language',{cache:'no-store'}); if(r.ok)lang=(await r.json()).language; } catch(e){}
 document.documentElement.lang=lang;
 const map=maps[lang]; if(!map)return;
 const keys=Object.keys(map).sort((a,b)=>b.length-a.length);
 function tr(v){for(const k of keys) v=v.split(k).join(map[k]);return v;}
 function translate(){
  const root=document.getElementById('paidReportsCard');
  const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT); let n;
  while(n=walker.nextNode()){
   if(n.parentElement.closest('.paid-file-name,.paid-file-meta'))continue;
   const v=tr(n.nodeValue);if(v!==n.nodeValue)n.nodeValue=v;
  }
  root.querySelectorAll('[title],[aria-label]').forEach(el=>{for(const a of ['title','aria-label']){const v=el.getAttribute(a);if(v&&tr(v)!==v)el.setAttribute(a,tr(v));}});
 }
 translate(); let queued=false;
 new MutationObserver(()=>{if(!queued){queued=true;requestAnimationFrame(()=>{queued=false;translate();});}}).observe(document.getElementById('paidReportsCard'),{childList:true,subtree:true,characterData:true});
})();

</script></body></html>"""

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-Hant" data-portal-theme="cyberpunk" data-bs-theme="dark">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{ workshop.get('portal_title') }}</title>
    <script src="https://cdn.tailwindcss.com/3.4.17"></script>
    <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Orbitron:wght@500;700;900&family=Rajdhani:wght@500;600;700&display=swap">
    <style>
        html, body { width:100%; height:100%; margin:0; }
        body { font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
        iframe { width:100%; height:100%; border:none; display:block; }
        @keyframes swapEffect {
            0% { transform:scale(1); opacity:1; filter:brightness(1); }
            50% { transform:scale(.97); opacity:.4; filter:brightness(1.3); }
            100% { transform:scale(1); opacity:1; filter:brightness(1); }
        }
        .swap-anim { animation:swapEffect .4s ease-in-out; }

        .login-bg {
            background:
                radial-gradient(circle at 20% 20%, rgba(59,130,246,.22), transparent 35%),
                radial-gradient(circle at 80% 80%, rgba(34,197,94,.18), transparent 35%),
                #111827;
        }
        .glass {
            background:rgba(31,41,55,.82);
            border:1px solid rgba(255,255,255,.10);
            box-shadow:0 25px 70px rgba(0,0,0,.35);
            backdrop-filter:blur(18px);
        }
        .login-input {
            width:100%; box-sizing:border-box; background:#111827;
            color:#f9fafb; border:1px solid #374151; border-radius:10px;
            padding:13px 14px; outline:none; transition:.2s;
        }
        .login-input:focus { border-color:#60a5fa; box-shadow:0 0 0 3px rgba(96,165,250,.15); }

    </style>
    <style>
      /* Cyberpunk 2077 v3 - NIGHT CITY HUD. Poster is the background: light overlay + glass, header/panes transparent so the poster shows through. Layout unchanged. */
      @keyframes cpTodayPulse { 0%,100% { box-shadow: 0 0 10px rgba(252,238,10,.8); } 50% { box-shadow: 0 0 26px rgba(0,240,255,.9); } }
      html[data-portal-theme="cyberpunk"] { background-color: #05010f !important; }
      html[data-portal-theme="cyberpunk"] body { background-color: #05010f !important; background-image: linear-gradient(180deg, rgba(5,1,15,.30) 0%, rgba(5,1,15,.42) 45%, rgba(5,1,15,.58) 100%), repeating-linear-gradient(0deg, rgba(255,255,255,.03) 0 1px, transparent 1px 3px), repeating-linear-gradient(90deg, rgba(0,240,255,.03) 0 1px, transparent 1px 90px), url('/cyberpunk2077.jpg') !important; background-size: cover !important; background-position: center 12% !important; background-attachment: fixed !important; background-repeat: no-repeat !important; color: #e8f6ff !important; font-family: "Rajdhani", "Orbitron", system-ui, sans-serif !important; }
      html[data-portal-theme="cyberpunk"] header { background: rgba(5,1,15,.55) !important; backdrop-filter: blur(8px) !important; border-bottom: 3px solid #fcee0a !important; box-shadow: inset 0 -3px 0 rgba(0,240,255,.5), 0 0 20px rgba(0,240,255,.35) !important; }
      html[data-portal-theme="cyberpunk"] header button, html[data-portal-theme="cyberpunk"] header a { color: #e8f6ff !important; font-family: "Orbitron", "Rajdhani", sans-serif !important; letter-spacing: .05em !important; }
      html[data-portal-theme="cyberpunk"] #pane-1, html[data-portal-theme="cyberpunk"] #pane-2 { background: transparent !important; }
      html[data-portal-theme="cyberpunk"] #main-container { background: transparent !important; }
      html[data-portal-theme="cyberpunk"] .login-bg { background-color: #05010f !important; background-image: linear-gradient(180deg, rgba(5,1,15,.28) 0%, rgba(5,1,15,.55) 100%), url('/cyberpunk2077.jpg') !important; background-size: cover !important; background-position: center 12% !important; background-attachment: fixed !important; }
      html[data-portal-theme="cyberpunk"] .login-bg > .glass { background: rgba(5,1,15,.55) !important; backdrop-filter: blur(8px) saturate(160%) !important; border: 1px solid #fcee0a !important; border-top: 3px solid #fcee0a !important; box-shadow: inset 0 6px 0 rgba(0,240,255,.30), 0 0 0 1px #00f0ff, 0 0 30px rgba(0,240,255,.35) !important; }
      html[data-portal-theme="cyberpunk"] .login-bg h1 a { color: #fcee0a !important; font-family: "Orbitron", "Rajdhani", system-ui, sans-serif !important; letter-spacing: .06em !important; text-shadow: 2px 0 rgba(0,240,255,.8), -2px 0 rgba(255,0,60,.8) !important; }
      html[data-portal-theme="cyberpunk"] .login-bg .login-input { background: rgba(5,1,15,.65) !important; color: #fcee0a !important; border: 1px solid #00f0ff !important; }
      html[data-portal-theme="cyberpunk"] .login-bg .login-input:focus { border-color: #fcee0a !important; box-shadow: 0 0 0 3px rgba(252,238,10,.30) !important; }
      html[data-portal-theme="cyberpunk"] .login-bg button[type="submit"] { background: #fcee0a !important; color: #000 !important; font-family: "Orbitron", sans-serif !important; font-weight: 800 !important; letter-spacing: .08em !important; text-transform: uppercase !important; clip-path: polygon(10px 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%, 0 10px) !important; box-shadow: 0 0 18px rgba(252,238,10,.55) !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard { background: rgba(5,1,15,.60) !important; backdrop-filter: blur(8px) saturate(160%) !important; color: #fcee0a !important; border: 1px solid #fcee0a !important; border-top: 3px solid #fcee0a !important; box-shadow: inset 0 6px 0 rgba(0,240,255,.30), 0 0 0 1px rgba(0,240,255,.5), 0 0 28px rgba(0,240,255,.25) !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard *:not(button):not(input):not(img):not(select):not(option) { color: #e8f6ff !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard select, html[data-portal-theme="cyberpunk"] #securityPanelCard select option { color: #fcee0a !important; background-color: #0d0221 !important; border-color: #00f0ff !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard .login-input { color: #fcee0a !important; background-color: rgba(5,1,15,.65) !important; border-color: #00f0ff !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard .login-input:focus, html[data-portal-theme="cyberpunk"] #securityPanelCard select:focus { border-color: #fcee0a !important; box-shadow: 0 0 0 3px rgba(252,238,10,.30) !important; outline: none !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard details { border-color: rgba(252,238,10,.45) !important; background: rgba(5,1,15,.45) !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard details summary { color: #fcee0a !important; font-family: "Orbitron", sans-serif !important; letter-spacing: .06em !important; }
      html[data-portal-theme="cyberpunk"] #securityPanelCard button { font-family: "Orbitron", sans-serif !important; font-weight: 800 !important; letter-spacing: .05em !important; clip-path: polygon(8px 0, 100% 0, 100% calc(100% - 8px), calc(100% - 8px) 100%, 0 100%, 0 8px) !important; }

/* Frameless pane (declared in that app's PORTAL_APP manifest): remove
   the large enclosing frame around its top selector/viewport. */
.pane-frameless {
    border: 0 !important;
    outline: 0 !important;
    box-shadow: none !important;
    border-radius: 0 !important;
}
.pane-frameless::before,
.pane-frameless::after {
    border: 0 !important;
    outline: 0 !important;
    box-shadow: none !important;
}
.pane-frameless iframe {
    border: 0 !important;
    outline: 0 !important;
    box-shadow: none !important;
    border-radius: 0 !important;
}

</style>
</head>
<body class="bg-gray-900 h-screen overflow-hidden select-none">
{{ csrf_js | safe }}

{% if not logged_in %}
<div class="login-bg min-h-screen w-full flex items-center justify-center p-5 box-border">
    <div class="glass w-full max-w-md rounded-2xl p-7 text-white">
        <div class="text-center mb-6">
            <h1 class="text-xl font-bold"><a href="/big2/" data-random-game="1" target="_blank" rel="noopener noreferrer" title="點擊進入隨機遊戲">{{ workshop.get("login_title") }}</a></h1>
            
        </div>

        {% if error %}
        <div class="mb-4 rounded-lg border border-red-500/30 bg-red-500/10 text-red-300 px-4 py-3 text-sm">
            {{ error }}
        </div>
        {% endif %}

        {% if system_locked %}
        <div class="mb-4 rounded-xl border border-amber-500/30 bg-amber-500/5 p-4 space-y-3">
            <div class="text-sm font-semibold text-amber-300">🔒 系統已安全鎖定</div>
            <div class="text-xs text-gray-400">請稍後再試，鎖定會自動解除。</div>
        </div>
        {% endif %}

        <form method="POST" action="{{ url_for('login') }}" class="space-y-4">
            <div class="rounded-xl border border-gray-700 bg-gray-900/50 p-4 space-y-3">
                <div class="flex items-center justify-between text-sm font-semibold text-gray-200"><span>{% if has_passkey %}🔑 Passkey 登入{% else %}👤 登入名稱與密碼{% endif %}</span><button type="button" id="loginLangToggle" onclick="(function(){var x=document.getElementById('loginLangForm');if(x){x.classList.toggle('hidden');}})()" class="rounded-lg px-2 py-1 hover:bg-gray-700" title="更改語言" aria-label="更改語言">🌏</button></div>
                <div id="loginLangForm" class="hidden !mt-2"><select id="loginLanguageSelect" name="language" class="login-input" aria-label="Language" onchange="changePortalLanguage(this.value)"><option value="zh-Hant">繁體中文</option><option value="en">English</option><option value="th">ภาษาไทย</option></select></div>
                {% if not has_passkey %}
                <div><input class="login-input" type="text" name="username" autocomplete="username webauthn" placeholder="帳號" aria-label="帳號" required autofocus></div>
                <div><input class="login-input" type="password" name="password" autocomplete="current-password" placeholder="密碼" aria-label="密碼" required></div>
                {% endif %}
            </div>
            <label class="flex items-center gap-2 text-sm text-gray-300 select-none">
                <input type="checkbox" id="rememberMe" name="remember_me" value="1" class="w-4 h-4 accent-blue-600">
                <span>記住我的登入狀態</span>
            </label>
            {% if not has_passkey %}
            <button type="submit" class="w-full rounded-lg bg-blue-600 hover:bg-blue-500 py-3 font-semibold transition">🔐 登入</button>
            {% endif %}
        </form>
        <div class="mt-4 space-y-2">
            <button type="button" onclick="loginWithPasskey()" {% if not passkey_available %}disabled title="Passkey 需要以 HTTPS 網域名稱開啟（IP／HTTP 唔支援）"{% endif %} class="w-full rounded-lg bg-emerald-600 hover:bg-emerald-500 py-3 font-semibold transition disabled:opacity-50 disabled:cursor-not-allowed">🔑 使用 Passkey 登入（唔使密碼）</button>
            {% if not passkey_available %}<p class="text-xs text-amber-300">⚠️ Passkey 需要以 HTTPS 網域名稱開啟；用 IP 地址或 HTTP 開啟時唔支援，請用密碼登入。</p>{% endif %}
            <div id="passkeyLoginError" class="hidden text-sm text-red-300"></div>
            {% if not has_passkey %}
            <p class="text-xs text-gray-400">Passkey 要先用密碼登入，喺設定入面登記；每個網域要分別登記。</p>
            {% endif %}
        </div>
    </div>
</div>

{% else %}

<header class="relative bg-gray-800 text-white shadow px-4 py-1 grid grid-cols-[1fr_auto_1fr] items-center z-30 h-[38px] box-border">
    <div class="flex items-center justify-self-start space-x-2">
        {% if not single_pane_mode %}
        <a href="/big2/" data-random-game="1" target="_blank" rel="noopener noreferrer" title="隨機進入 Big 2、Dino 或 DJ dino RUN 3D 遊戲" aria-label="隨機進入 Big 2、Dino 或 DJ dino RUN 3D 遊戲" class="inline-flex items-center justify-center rounded px-1 hover:bg-gray-700 transition"><svg class="text-blue-400" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><rect x="3" y="6" width="18" height="13" rx="2"/><path d="M3 10h18"/><circle cx="17" cy="15" r="1" fill="currentColor"/></svg></a>
        {% endif %}
        <button type="button" onclick="toggleSecurityPanel()" class="text-xs font-bold tracking-wide bg-transparent border-0 text-white p-0" title="⚙️設定" aria-label="⚙️設定">⚙️</button>
        <button type="button" id="portalFilesButton" onclick="togglePortalFiles()" class="text-xs font-bold tracking-wide bg-transparent border-0 text-white p-0" title="檔案" aria-label="檔案" aria-expanded="false">🗂️</button>

    </div>
    <div class="flex items-center justify-self-end space-x-2 {% if single_pane_mode %}absolute left-1/2 -translate-x-1/2{% endif %}">
        {% if not single_pane_mode %}
        <div id="step-adjust-group" class="flex items-center space-x-1 bg-gray-900 p-0.5 rounded border border-gray-700">
            <button onclick="adjustSplit(-5)" id="btn-dec" title="減少 5%" class="px-2 py-0.5 text-[11px] font-medium rounded bg-gray-800 hover:bg-gray-700 text-gray-200 transition">
                <span id="icon-dec" class="inline-flex"><svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg></span>
            </button>
            <span id="step-label" class="text-[10px] text-gray-400 px-1 font-mono">50%</span>
            <button onclick="adjustSplit(5)" id="btn-inc" title="增加 5%" class="px-2 py-0.5 text-[11px] font-medium rounded bg-gray-800 hover:bg-gray-700 text-gray-200 transition">
                <span id="icon-inc" class="inline-flex"><svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M12 5v14"/><path d="m19 12-7 7-7-7"/></svg></span>
            </button>
        </div>

        <div class="flex items-center space-x-1 bg-gray-900 p-0.5 rounded border border-gray-700">
            <button onclick="setLayout('stacked')" id="btn-stack" title="上下排列" aria-label="上下排列" class="px-2 py-1 text-sm rounded bg-blue-600 text-white transition shadow">
                <svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><rect x="4" y="4" width="16" height="7" rx="1.5"/><rect x="4" y="13" width="16" height="7" rx="1.5"/></svg>
            </button>
            <button onclick="setLayout('side-by-side')" id="btn-side" title="左右排列" aria-label="左右排列" class="px-2 py-1 text-sm rounded text-gray-300 hover:text-white transition">
                <svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><rect x="4" y="4" width="7" height="16" rx="1.5"/><rect x="13" y="4" width="7" height="16" rx="1.5"/></svg>
            </button>
            <button onclick="swapPanes()" title="互換兩個網頁位置" aria-label="互換兩個網頁位置" class="px-2 py-1 text-sm rounded text-gray-300 hover:text-white hover:bg-gray-800 transition">
                <svg class="text-amber-400" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M4 7h13"/><path d="m13 3 4 4-4 4"/><path d="M20 17H7"/><path d="m11 13-4 4 4 4"/></svg>
            </button>
            <button type="button" onclick="toggleAutoLayout()" id="btn-auto" title="Auto 自動排列" aria-label="Auto 自動排列" aria-pressed="true" class="px-2 py-1 text-sm rounded bg-blue-600 text-white transition shadow">🅰️</button>
        </div>
        {% endif %}

        <form method="POST" action="{{ url_for('logout') }}" class="inline-flex m-0">
            <button type="submit" title="登出" aria-label="登出" class="inline-flex items-center justify-center w-8 h-8 rounded bg-red-600 hover:bg-red-500 text-white transition border-0 cursor-pointer">
                <svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3"/><path d="m10 8-4 4 4 4"/><path d="M6 12h11"/></svg>
            </button>
        </form>
    </div>
</header>
<div id="portalFilesPanel" hidden style="position:fixed;inset:38px 0 0;z-index:90;background-color:#05010f;background-image:linear-gradient(180deg,rgba(5,1,15,.30),rgba(5,1,15,.58)),url('/cyberpunk2077.jpg');background-size:cover;background-position:center 12%;background-repeat:no-repeat;">
    <iframe id="portalFilesFrame" title="🗂️ 檔案" data-src="{{ url_for('paid_reports_page') }}" allow="web-share" sandbox="allow-scripts allow-same-origin allow-forms allow-downloads allow-popups allow-modals"></iframe>
</div>
<script>
function togglePortalFiles(force){
 const panel=document.getElementById('portalFilesPanel');
 const frame=document.getElementById('portalFilesFrame');
 const btn=document.getElementById('portalFilesButton');
 const show=typeof force==='boolean'?force:panel.hidden;
 panel.hidden=!show;btn.setAttribute('aria-expanded',String(show));
 if(show) { const settings=document.getElementById('securityPanel'); if(settings){settings.classList.add('hidden');settings.classList.remove('block');} frame.src=frame.dataset.src; }
 else frame.removeAttribute('src');
}
window.addEventListener('message',e=>{
 const workFrames=document.querySelectorAll('#pane-1 iframe, #pane-2 iframe');
 if(e.origin===location.origin && Array.from(workFrames).some(frame=>e.source===frame.contentWindow) && e.data && e.data.type==='salary-tool-open-files')togglePortalFiles(true);
});
</script>

<!-- 登入與安全設定：保留原頂部控制列，只額外加入齒輪開啟的設定面板 -->
<div id="securityPanel" class="{% if security_message %}block{% else %}hidden{% endif %} absolute top-[38px] left-2 z-[100] w-[min(680px,calc(100vw-16px))]">
    <div id="securityPanelCard" class="rounded-b-2xl border border-t-0 border-gray-700 bg-gray-900/98 text-white shadow-2xl overflow-visible backdrop-blur-xl">
        <div class="relative flex items-center justify-between px-4 py-2.5 border-b border-gray-700">
            <div class="flex items-center gap-3">
                <button type="button" onclick="showSecuritySettings()" id="settingsTabButton" class="rounded px-3 py-1.5 text-sm font-semibold border border-blue-500/40 bg-gray-800 hover:bg-gray-700 cursor-pointer" aria-label="返回設定">⚙️設定</button>
                <button type="button" onclick="showWorkshopSettings()" id="workshopTabButton" class="rounded px-3 py-1.5 text-sm font-semibold border border-amber-500/30 hover:bg-gray-800/70 cursor-pointer">🛠️ 工作坊</button>

            </div>
        </div>
        <div class="p-3 space-y-2 max-h-[calc(100vh-54px)] overflow-y-auto">            <div id="settingsContent">

            {% if security_message %}<div class="rounded-lg px-3 py-2 text-sm {% if security_error %}bg-red-500/10 text-red-300 border border-red-500/30{% else %}bg-green-500/10 text-green-300 border border-green-500/30{% endif %}">{{ security_message }}</div>{% endif %}

            <details class="rounded-xl border border-gray-700">
                <summary class="cursor-pointer list-none px-4 py-3 text-sm font-semibold hover:bg-gray-800/50">🔑 Passkey 登入</summary>
                <div class="px-4 pb-4 pt-1 space-y-3">
                <div class="text-xs text-gray-400">登記後登入頁可以用 Passkey 直接登入，唔使打密碼。每個網域要分別登記；Passkey 需要 HTTPS。</div>
                {% if passkeys %}
                <div class="space-y-2">
                {% for pk in passkeys %}
                    <div class="flex items-center justify-between gap-2 rounded-lg bg-black/30 px-3 py-2 text-sm">
                        <span>🔑 {{ pk.get('name') or 'Passkey' }} <span class="text-xs text-gray-400">{{ pk.get('rp_id','') }} · {{ pk.get('created','') }}</span></span>
                        <form method="POST" action="{{ url_for('passkey_delete') }}" onsubmit="return confirm('刪除呢個 Passkey？')" class="flex items-center gap-2">
                            <input type="hidden" name="credential_id" value="{{ pk.get('id') }}">
                            <input class="login-input" style="width:11rem;padding:6px 10px" type="password" name="current_password" autocomplete="current-password" placeholder="目前密碼（剛登入可留空）" aria-label="目前密碼">
                            <button class="rounded-lg bg-red-600 hover:bg-red-500 px-3 py-1.5 text-sm font-semibold">刪除</button>
                        </form>
                    </div>
                {% endfor %}
                </div>
                {% else %}
                <div class="text-xs text-gray-400">尚未登記 Passkey。</div>
                {% endif %}
                <div class="flex gap-2 flex-wrap">
                    <input id="passkeyName" class="login-input max-w-xs" type="text" maxlength="40" placeholder="Passkey 名稱（例如 iPhone）">
                    <input id="passkeyCurrentPassword" class="login-input max-w-xs" type="password" autocomplete="current-password" placeholder="目前密碼（登記 Passkey 需要；剛用 Passkey 登入可留空）">
                    <button type="button" onclick="registerPasskey()" {% if not passkey_available %}disabled title="Passkey 需要以 HTTPS 網域名稱開啟（IP／HTTP 唔支援）"{% endif %} class="rounded-lg bg-emerald-600 hover:bg-emerald-500 px-4 py-2 text-sm font-semibold disabled:opacity-50 disabled:cursor-not-allowed">➕ 登記 Passkey</button>
                </div>
                {% if not passkey_available %}<div class="text-xs text-amber-300">⚠️ 而家用緊 IP 地址或 HTTP，Passkey 唔支援；請以 HTTPS 網域名稱開啟先登記。</div>{% endif %}
                <div id="passkeySettingsError" class="hidden text-sm text-red-300"></div>
                </div>
            </details>

            <details class="rounded-xl border border-gray-700">
                <summary class="cursor-pointer list-none px-4 py-3 text-sm font-semibold hover:bg-gray-800/50">⏳ 記住登入狀態</summary>
                <div class="px-4 pb-4 pt-1">
                <form method="POST" action="{{ url_for('update_remember_days') }}" class="flex gap-2 items-center flex-wrap">
                    <select name="remember_days" class="login-input" aria-label="記住登入狀態期限">
                    {% for days in remember_days_options %}<option value="{{ days }}" {% if days == remember_days %}selected{% endif %}>{{ days }} 日{% if days == 7 %}（推介）{% endif %}</option>{% endfor %}
                    </select>
                    <button class="rounded-lg bg-blue-600 hover:bg-blue-500 px-4 py-2 text-sm font-semibold">💾 儲存</button>
                </form>
                <p class="mt-2 text-xs text-gray-400">推介 7 日：夠方便，又唔會太耐。登入時剔選「記住我的登入狀態」先會用呢個期限；唔剔就只記住 12 小時。更改後下次登入先生效，現有登入唔受影響。</p>
                </div>
            </details>

            <details class="rounded-xl border border-blue-500/30" open>
                <summary class="cursor-pointer list-none px-4 py-3 text-sm font-semibold hover:bg-gray-800/50">🌏 更改語言</summary>
                <div class="px-4 pb-4 pt-1"><form method="POST" action="/set_language" class="flex gap-2 items-center"><select name="language" class="login-input" aria-label="更改語言" onchange="changePortalLanguage(this.value)"><option value="zh-Hant">繁體中文</option><option value="en">English</option><option value="th">ภาษาไทย</option></select></form><p class="mt-2 text-xs text-gray-400">選擇後會立即切換語言。</p></div>
            </details>

            <details class="rounded-xl border border-gray-700">
                <summary class="cursor-pointer list-none px-4 py-3 text-sm font-semibold hover:bg-gray-800/50">👤 更改帳號密碼</summary>
                <div class="px-4 pb-4 pt-1">
                <form method="POST" action="{{ url_for('update_login_credentials') }}" class="grid grid-cols-1 md:grid-cols-3 gap-2">
                    <input class="login-input" type="password" name="old_password" placeholder="舊登入密碼" autocomplete="current-password" required>
                    <input class="login-input" type="password" name="new_password" placeholder="新登入密碼" autocomplete="new-password" required>
                    <input class="login-input" type="password" name="confirm_password" placeholder="確認新登入密碼" autocomplete="new-password" required>
                    <button class="md:col-span-3 rounded-lg bg-blue-600 hover:bg-blue-500 py-2 text-sm font-semibold">💾 儲存登入帳密</button>
                </form>
                </div>
            </details>
            </div>
            <div id="workshopContent" class="hidden">
                <div class="flex items-center justify-between mb-3">
                    <h3 class="text-sm font-bold">🛠️ 工作坊</h3>

                </div>
                <form method="POST" action="{{ url_for('save_workshop_settings') }}" class="px-3 pb-3 pt-1 space-y-2">
                    <div class="grid grid-cols-2 gap-2 items-end">
                        <div class="min-w-0">
                            <label class="block text-xs font-semibold mb-1">主頁標題（瀏覽器標題列）</label>
                            <input class="login-input w-full" style="padding:9px 10px" name="portal_title" value="{{ workshop.get('portal_title', '') }}" required>
                        </div>
                        <div class="min-w-0">
                            <label class="block text-xs font-semibold mb-1">登入頁名稱</label>
                            <input class="login-input w-full" style="padding:9px 10px" name="login_title" value="{{ workshop.get('login_title', '') }}" required>
                        </div>
                    </div>
                    <p class="text-xs text-gray-400">點擊登入頁名稱可開啟隨機遊戲。</p>
                    {% for field in workshop_fields %}
                    <div class="rounded-lg border border-gray-700 p-2 space-y-1">
                        <label class="block text-xs font-semibold">{{ field.label }}</label>
                        <div class="grid grid-cols-2 gap-2 items-end">
                            <div class="min-w-0">
                                <label class="block text-xs mb-1">工作名稱</label>
                                <input class="login-input w-full text-sm font-semibold" style="padding:9px 10px" name="{{ field.name_field }}" value="{{ field.name_value }}" placeholder="工作名稱" aria-label="工作名稱" maxlength="40" {% if field.required %}required{% endif %}>
                            </div>
                            <div class="min-w-0">
                                <label class="block text-xs mb-1">工作標題</label>
                                <input class="login-input w-full" style="padding:9px 10px" name="{{ field.title_field }}" value="{{ field.title_value }}" placeholder="工作標題" aria-label="工作標題" maxlength="40" required>
                            </div>
                        </div>
                        <p class="text-xs text-gray-400 break-all">{{ field.hint }}</p>
                    </div>
                    {% endfor %}
                    <div class="flex justify-end gap-2 pt-1">
                        <button type="submit" name="action" value="save" class="rounded-lg bg-blue-600 hover:bg-blue-500 px-4 py-2 text-sm font-semibold">💾 儲存</button>
                    </div>
                </form>
            </div>
        </div>
    </div>
</div>

<main id="main-container" class="flex-1 relative flex flex-col overflow-hidden" style="height:calc(100vh - 38px);">

    {% for pane in panes %}
    <div id="pane-{{ loop.index }}" class="bg-black flex flex-col overflow-hidden relative group{% if pane.frameless %} pane-frameless{% endif %}" style="flex:{% if single_pane_mode %}1 1 100%{% else %}1 1 50%{% endif %};">
        {% if not single_pane_mode %}
        <button onclick="toggleMaximize({{ loop.index }})" id="max-btn-{{ loop.index }}" class="absolute top-2 right-2 z-40 bg-gray-800/80 hover:bg-blue-600 text-white px-2 py-1 rounded text-xs opacity-0 group-hover:opacity-100 transition shadow" title="最大化 / 還原">
            <span id="max-icon-{{ loop.index }}" class="inline-flex"><svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M9 4H4v5"/><path d="m4 4 6 6"/><path d="M15 4h5v5"/><path d="m20 4-6 6"/><path d="M9 20H4v-5"/><path d="m4 20 6-6"/><path d="M15 20h5v-5"/><path d="m20 20-6-6"/></svg></span>
        </button>
        {% endif %}
        <iframe src="{{ pane.src }}" title="{{ pane.title }}" sandbox="allow-scripts allow-same-origin allow-forms allow-downloads allow-popups allow-modals"></iframe>
    </div>
    {% endfor %}
</main>

<script>
const mainContainer = document.getElementById('main-container');
const pane1 = document.getElementById('pane-1');
const pane2 = document.getElementById('pane-2');
const btnSide = document.getElementById('btn-side');
const btnStack = document.getElementById('btn-stack');
const iconDec = document.getElementById('icon-dec');
const iconInc = document.getElementById('icon-inc');
const stepLabel = document.getElementById('step-label');

let currentMode = {{ layout.mode|tojson }};
let currentPercentage = {{ layout.percentage|tojson }};
let swapped = {{ layout.swapped|tojson }};
let autoLayout = {{ layout.auto|default(true)|tojson }};
let maximizedPane = null;
const btnAuto = document.getElementById('btn-auto');
function updateAutoButton() {
    if (!btnAuto) return;
    btnAuto.setAttribute('aria-pressed', String(autoLayout));
    btnAuto.className = autoLayout
        ? "px-2 py-1 text-sm rounded bg-blue-600 text-white transition shadow"
        : "px-2 py-1 text-sm rounded text-gray-300 opacity-40 grayscale hover:text-white hover:bg-gray-800 transition";
}

function updateActiveButton(activeBtn) {
    [btnSide, btnStack].forEach(btn => {
        btn.className = "px-2 py-0.5 text-[11px] font-medium rounded text-gray-300 hover:text-white transition";
    });
    activeBtn.className = "px-2 py-0.5 text-[11px] font-medium rounded bg-blue-600 text-white transition shadow";
}

function updateSplitRatio(newPercent) {
    if (newPercent < 10) newPercent = 10;
    if (newPercent > 90) newPercent = 90;
    currentPercentage = newPercent;
    pane1.style.flex = `1 1 ${currentPercentage}%`;
    pane2.style.flex = `1 1 ${100-currentPercentage}%`;
    stepLabel.textContent = `${Math.round(currentPercentage)}%`;
}

function layoutSnapshot() { return {mode: currentMode, percentage: currentPercentage, swapped: swapped, auto: autoLayout}; }
function restoreLayout(prev) {
    if (!prev || !pane2) return;
    currentPercentage = prev.percentage;
    swapped = prev.swapped;
    autoLayout = prev.auto !== false;
    updateAutoButton();
    if (swapped && pane1.nextElementSibling === pane2) mainContainer.insertBefore(pane2, pane1);
    if (!swapped && pane2.nextElementSibling === pane1) mainContainer.insertBefore(pane1, pane2);
    setLayout(prev.mode, false);
    updateSplitRatio(currentPercentage);
}
function saveLayout(prev) {
    fetch('{{ url_for("save_layout") }}', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({mode: currentMode, percentage: currentPercentage, swapped: swapped, auto: autoLayout})
    }).then(async (r) => {
        if (!r.ok) { const j = await r.json().catch(() => ({})); throw new Error(j.error || ('HTTP ' + r.status)); }
    }).catch((e) => {
        restoreLayout(prev);
        alert('⚠️ 版面儲存失敗，已還原：' + (e && e.message ? e.message : e));
    });
}

function adjustSplit(delta) {
    if (maximizedPane !== null) return;
    const prev = layoutSnapshot();
    updateSplitRatio(currentPercentage + delta);
    saveLayout(prev);
}

const ICON_ARROW_UP = `<svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg>`;
const ICON_ARROW_DOWN = `<svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M12 5v14"/><path d="m19 12-7 7-7-7"/></svg>`;
const ICON_ARROW_LEFT = `<svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M19 12H5"/><path d="m12 19-7-7 7-7"/></svg>`;
const ICON_ARROW_RIGHT = `<svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M5 12h14"/><path d="m12 5 7 7-7 7"/></svg>`;
const ICON_EXPAND = `<svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="M9 4H4v5"/><path d="m4 4 6 6"/><path d="M15 4h5v5"/><path d="m20 4-6 6"/><path d="M9 20H4v-5"/><path d="m4 20 6-6"/><path d="M15 20h5v-5"/><path d="m20 20-6-6"/></svg>`;
const ICON_COMPRESS = `<svg class="" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" style="display:block;pointer-events:none"><path d="m4 9 5-5"/><path d="M9 4v5H4"/><path d="m20 9-5-5"/><path d="M15 4v5h5"/><path d="m4 15 5 5"/><path d="M9 20v-5H4"/><path d="m20 15-5 5"/><path d="M15 20v-5h5"/></svg>`;
function setLayout(mode, persist = true) {
    const prev = layoutSnapshot();
    if (persist && autoLayout) { autoLayout = false; updateAutoButton(); }
    if (maximizedPane !== null) toggleMaximize(maximizedPane);
    currentMode = mode;
    updateSplitRatio(currentPercentage);

    if (mode === 'side-by-side') {
        mainContainer.className = "flex-1 relative flex flex-row overflow-hidden";
        iconDec.innerHTML = ICON_ARROW_LEFT;
        iconInc.innerHTML = ICON_ARROW_RIGHT;
        updateActiveButton(btnSide);
    } else {
        mainContainer.className = "flex-1 relative flex flex-col overflow-hidden";
        iconDec.innerHTML = ICON_ARROW_UP;
        iconInc.innerHTML = ICON_ARROW_DOWN;
        updateActiveButton(btnStack);
    }
    if (persist) saveLayout(prev);
}

function isTabletBrowser() {
    const ua = navigator.userAgent || '';
    return /iPad/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1) || (/Android/i.test(ua) && !/Mobile/i.test(ua));
}
function autoLayoutMode() {
    if (isPhoneBrowser()) return 'stacked';
    if (isTabletBrowser()) return window.innerWidth >= window.innerHeight ? 'side-by-side' : 'stacked';
    return 'side-by-side';
}
function applyAutoLayout() {
    if (!autoLayout || maximizedPane !== null) return;
    const mode = autoLayoutMode();
    if (mode !== currentMode) setLayout(mode, false);
    else { updateActiveButton(mode === 'side-by-side' ? btnSide : btnStack); }
}
function toggleAutoLayout() {
    const prev = layoutSnapshot();
    autoLayout = !autoLayout;
    updateAutoButton();
    if (autoLayout) applyAutoLayout();
    // Turning off saves the currently shown mode/ratio/order as the manual setting.
    saveLayout(prev);
}
let autoResizeTimer = null;
function scheduleAutoLayout() {
    if (!autoLayout) return;
    clearTimeout(autoResizeTimer);
    autoResizeTimer = setTimeout(applyAutoLayout, 80);
}
window.addEventListener('resize', scheduleAutoLayout);
window.addEventListener('orientationchange', scheduleAutoLayout);

function swapPanes() {
    const prev = layoutSnapshot();
    if (pane1.nextElementSibling === pane2) {
        mainContainer.insertBefore(pane2, pane1);
        swapped = true;
    } else {
        mainContainer.insertBefore(pane1, pane2);
        swapped = false;
    }

    [pane1, pane2].forEach(pane => {
        pane.classList.remove('swap-anim');
        void pane.offsetWidth;
        pane.classList.add('swap-anim');
    });
    saveLayout(prev);
}

function showWorkshopSettings() {
    const panel = document.getElementById('securityPanel');
    panel.classList.remove('hidden');
    document.getElementById('settingsContent')?.classList.add('hidden');
    document.getElementById('workshopContent')?.classList.remove('hidden');
}
function showSecuritySettings() {
    const panel = document.getElementById('securityPanel');
    if (panel.classList.contains('hidden')) {
        panel.classList.remove('hidden');
    }
    document.getElementById('workshopContent')?.classList.add('hidden');
    document.getElementById('settingsContent')?.classList.remove('hidden');
}
function toggleSecurityPanel() {
    if (document.getElementById("portalFilesPanel") && !document.getElementById("portalFilesPanel").hidden) togglePortalFiles(false);
    // Top-left ⚙️設定 button toggles the whole panel open/closed.
    const panel = document.getElementById('securityPanel');
    if (!panel) return;
    if (panel.classList.contains('hidden')) {
        showSecuritySettings();
    } else {
        panel.classList.add('hidden');
    }
}

document.addEventListener('click', function(e) {
    const panel = document.getElementById('securityPanel');
    const gear = e.target.closest('[onclick="toggleSecurityPanel()"]');
    if (!panel || panel.classList.contains('hidden') || panel.contains(e.target) || gear) return;
    panel.classList.add('hidden');
});

function toggleMaximize(paneNum) {
    const targetPane = paneNum === 1 ? pane1 : pane2;
    const otherPane = paneNum === 1 ? pane2 : pane1;
    const icon = document.getElementById(`max-icon-${paneNum}`);
    const adjustGroup = document.getElementById('step-adjust-group');

    if (maximizedPane === paneNum) {
        targetPane.style.flex = `1 1 ${currentPercentage}%`;
        otherPane.style.display = "flex";
        otherPane.style.flex = `1 1 ${100-currentPercentage}%`;
        adjustGroup.style.opacity = "1";
        adjustGroup.style.pointerEvents = "auto";
        icon.innerHTML = ICON_EXPAND;
        maximizedPane = null;
        applyAutoLayout();
    } else {
        if (maximizedPane !== null) {
            document.getElementById(`max-icon-${maximizedPane}`).innerHTML = ICON_EXPAND;
        }
        targetPane.style.flex = "1 1 100%";
        otherPane.style.display = "none";
        adjustGroup.style.opacity = "0.4";
        adjustGroup.style.pointerEvents = "none";
        icon.innerHTML = ICON_COMPRESS;
        maximizedPane = paneNum;
    }
}
// 自動偵測裝置：手機上下排列；iPad 及電腦左右排列。
// 以裝置類型判斷，避免 iPadOS 將自己偽裝成桌面瀏覽器時被誤判為手機。
function isPhoneBrowser() {
    const ua = navigator.userAgent || '';
    const isIpad = /iPad/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    if (isIpad) return false;
    return /iPhone|iPod|Android.*Mobile|Windows Phone|Mobile/i.test(ua);
}

// 散工 2 的 Python 與 JSON 都空白時，散工 1 已全屏，不執行 split UI 初始化。
if (!{{ single_pane_mode|tojson }}) {
    updateAutoButton();
    if (autoLayout) {
        // Auto: desktop/iPad landscape side-by-side; iPad portrait/iPhone stacked.
        // Do not overwrite the saved manual mode/ratio/order.
        setLayout(autoLayoutMode(), false);
    } else {
        setLayout(currentMode, false);
    }
    updateSplitRatio(currentPercentage);
    if (swapped && pane1.nextElementSibling === pane2) {
        mainContainer.insertBefore(pane2, pane1);
    }
}
</script>
{% endif %}
<script>
// 點擊登入頁 📦 📶 或主頁 wallet 圖示時，隨機開啟其中一款遊戲。
(function () {
    const gamePaths = ['/dinogame/', '/big2/', '/djdino/'];
    document.querySelectorAll('[data-random-game="1"]').forEach(function (link) {
        link.addEventListener('click', function (event) {
            event.preventDefault();
            const selectedPath = gamePaths[Math.floor(Math.random() * gamePaths.length)];
            // 保留 target="_blank" 行為，並在同一點擊事件內開啟，避免彈窗攔截。
            window.open(selectedPath, '_blank', 'noopener,noreferrer');
        });
    });
})();
</script>
<script>
// Keep language controls independent from the login form and other page scripts.
window.changePortalLanguage = async function(language) {
  if (!['zh-Hant','en','th'].includes(language)) return;
  try { localStorage.setItem('portal_language', language); } catch(e) {}
  const body = new URLSearchParams(); body.set('language', language);
  try {
    const response = await fetch('/set_language', {method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8','X-Requested-With':'fetch'}, body:body.toString(), cache:'no-store'});
    if (!response.ok) throw new Error('Language save failed: ' + response.status);
    window.location.reload();
  } catch (e) {
    // Native form submission is the fallback if fetch is unavailable.
    const f=document.createElement('form'); f.method='POST'; f.action='/set_language';
    const i=document.createElement('input'); i.type='hidden'; i.name='language'; i.value=language;
    f.appendChild(i);
    const m=document.cookie.match(/(?:^|; )csrf_token=([^;]*)/);
    const c=document.createElement('input'); c.type='hidden'; c.name='csrf_token';
    c.value=m?decodeURIComponent(m[1]):''; f.appendChild(c);
    document.body.appendChild(f); f.submit();
  }
};
// Define the gear action in this independent script so earlier UI scripts cannot disable it.
window.toggleSecurityPanel = window.toggleSecurityPanel || function() {
  const panel=document.getElementById('securityPanel');
  if (panel) panel.classList.toggle('hidden');
};
fetch('/get_language', {credentials:'same-origin', cache:'no-store'}).then(r=>r.json()).then(({language:serverLanguage})=>{
 const language = (serverLanguage && ['zh-Hant','en','th'].includes(serverLanguage)) ? serverLanguage : (localStorage.getItem('portal_language') || 'zh-Hant');
 try { localStorage.setItem('portal_language', language); } catch(e) {}
 const dict={
  'zh-Hant':{},
  'en':{'帳號':'Username','密碼':'Password','記住我的登入狀態':'Remember me','👤 登入名稱與密碼':'👤 Username & Password','🔐 登入':'🔐 Sign in','⚙️設定':'⚙️ Settings','👤 更改帳號密碼':'👤 Change account password','🌏 更改語言':'🌏 Change language','選擇後會立即切換語言。':'Language changes immediately after selection.','上下':'Stacked','左右':'Side by side','互換':'Swap','🔒 登出':'🔒 Log out','套用':'Apply','登入與安全設定':'Settings','⚙️設定':'⚙️ Settings','更改帳號密碼':'Change account password','目前登入名稱':'Current username','舊登入密碼':'Old login password','目前密碼':'Current password','新密碼':'New password','確認新密碼':'Confirm new password','儲存設定':'Save settings','取消':'Cancel','關閉':'Close','安全設定':'Security settings','語言':'Language','套用語言':'Apply language','登入':'Sign in','登出':'Log out','記住我':'Remember me','返回':'Back','確認':'Confirm','更新':'Update','更改語言':'Change language','收起':'Collapse','👤 更改帳號密碼':'👤 Change account password','舊登入密碼':'Old login password','新登入密碼':'New login password','確認新登入密碼':'Confirm new login password','💾 儲存登入帳密':'💾 Save login credentials','選擇後會立即切換語言。':'Language changes immediately after selection.','⚠️ 舊密碼／新密碼不能為空，而且兩次新密碼必須一致。':'⚠️ Old and new passwords cannot be empty, and the new passwords must match.','❌ 舊登入密碼唔正確，未有更改。':'❌ The old login password is incorrect. Nothing was changed.','✅ 帳號密碼已更改。':'✅ Account password changed.','❌ 系統已安全鎖定，請稍後再試。':'❌ The system is security-locked. Please try again later.','🔒 系統已安全鎖定':'🔒 System security-locked','請稍後再試，鎖定會自動解除。':'Please try again later; the lock will lift automatically.','🔑 Passkey 登入':'🔑 Passkey sign-in','🔑 使用 Passkey 登入（唔使密碼）':'🔑 Sign in with Passkey (no password)','➕ 登記 Passkey':'➕ Register Passkey','尚未登記 Passkey。':'No passkey registered yet.','刪除':'Delete','🛠️ 工作坊':'🛠️ Workshop','主頁標題（瀏覽器標題列）':'Main page title (browser title bar)','登入頁名稱':'Login page name','點擊登入頁名稱可開啟隨機遊戲。':'Click the login page name to launch a random game.','散工 1':'Worker 1','散工 2':'Worker 2','工作名稱':'Work name','工作標題':'Work title','💾 儲存':'💾 Save','⚠️ 設定已儲存，但指定程式載入失敗：':'⚠️ Settings saved, but the selected module failed to load:','✅ 工作坊設定已儲存。':'✅ Workshop settings saved.','✅ 工作坊設定已還原。':'✅ Workshop settings restored.','工作坊設定已儲存，但指定程式載入失敗':'Workshop settings were saved, but the selected program failed to load','⏳ 記住登入狀態':'⏳ Remember login','記住登入狀態期限':'Remember-login duration','1 日':'1 day','3 日':'3 days','7 日（推介）':'7 days (recommended)','14 日':'14 days','30 日':'30 days','推介 7 日：夠方便，又唔會太耐。登入時剔選「記住我的登入狀態」先會用呢個期限；唔剔就只記住 12 小時。更改後下次登入先生效，現有登入唔受影響。':'7 days is recommended: convenient without lasting too long. This applies only when you tick “Remember me” at sign-in; otherwise you stay signed in for 12 hours. Changes take effect at the next sign-in and do not affect current sessions.','✅ 記住登入狀態期限已儲存，下次登入生效。':'✅ Remember-login duration saved. It takes effect at the next sign-in.','⚠️ 記住登入狀態期限唔正確。':'⚠️ Invalid remember-login duration.'},
  'th':{'帳號':'ชื่อผู้ใช้','密碼':'รหัสผ่าน','記住我的登入狀態':'จดจำการเข้าสู่ระบบ','👤 登入名稱與密碼':'👤 ชื่อผู้ใช้และรหัสผ่าน','🔐 登入':'🔐 เข้าสู่ระบบ','⚙️設定':'⚙️ ตั้งค่า','👤 更改帳號密碼':'👤 เปลี่ยนรหัสผ่านบัญชี','🌏 更改語言':'🌏 เปลี่ยนภาษา','選擇後會立即切換語言。':'ภาษาจะเปลี่ยนทันทีหลังเลือก','上下':'แนวตั้ง','左右':'แนวนอน','互換':'สลับ','🔒 登出':'🔒 ออกจากระบบ','套用':'ใช้','登入與安全設定':'การตั้งค่า','⚙️設定':'⚙️ ตั้งค่า','更改帳號密碼':'เปลี่ยนรหัสผ่านบัญชี','目前登入名稱':'ชื่อผู้ใช้ปัจจุบัน','舊登入密碼':'รหัสผ่านเข้าสู่ระบบเดิม','目前密碼':'รหัสผ่านปัจจุบัน','新密碼':'รหัสผ่านใหม่','確認新密碼':'ยืนยันรหัสผ่านใหม่','儲存設定':'บันทึกการตั้งค่า','取消':'ยกเลิก','關閉':'ปิด','安全設定':'การตั้งค่าความปลอดภัย','語言':'ภาษา','套用語言':'ใช้ภาษา','登入':'เข้าสู่ระบบ','登出':'ออกจากระบบ','記住我':'จดจำฉัน','返回':'กลับ','確認':'ยืนยัน','更新':'อัปเดต','更改語言':'เปลี่ยนภาษา','收起':'ย่อ','👤 更改帳號密碼':'👤 เปลี่ยนรหัสผ่านบัญชี','舊登入密碼':'รหัสผ่านเข้าสู่ระบบเดิม','新登入密碼':'รหัสผ่านเข้าสู่ระบบใหม่','確認新登入密碼':'ยืนยันรหัสผ่านเข้าสู่ระบบใหม่','💾 儲存登入帳密':'💾 บันทึกชื่อผู้ใช้และรหัสผ่าน','選擇後會立即切換語言。':'ภาษาจะเปลี่ยนทันทีหลังเลือก','⚠️ 舊密碼／新密碼不能為空，而且兩次新密碼必須一致。':'⚠️ รหัสผ่านเดิมและรหัสผ่านใหม่ต้องไม่เว้นว่าง และรหัสผ่านใหม่ทั้งสองช่องต้องตรงกัน','❌ 舊登入密碼唔正確，未有更改。':'❌ รหัสผ่านเข้าสู่ระบบเดิมไม่ถูกต้อง ไม่มีการเปลี่ยนแปลง','✅ 帳號密碼已更改。':'✅ เปลี่ยนรหัสผ่านบัญชีแล้ว','❌ 系統已安全鎖定，請稍後再試。':'❌ ระบบถูกล็อกเพื่อความปลอดภัย กรุณาลองอีกครั้งภายหลัง','🔒 系統已安全鎖定':'🔒 ระบบถูกล็อกเพื่อความปลอดภัย','請稍後再試，鎖定會自動解除。':'กรุณาลองอีกครั้งภายหลัง ระบบจะปลดล็อกโดยอัตโนมัติ','🔑 Passkey 登入':'🔑 เข้าสู่ระบบด้วย Passkey','🔑 使用 Passkey 登入（唔使密碼）':'🔑 เข้าสู่ระบบด้วย Passkey (ไม่ต้องใช้รหัสผ่าน)','➕ 登記 Passkey':'➕ ลงทะเบียน Passkey','尚未登記 Passkey。':'ยังไม่ได้ลงทะเบียน Passkey','刪除':'ลบ','🛠️ 工作坊':'🛠️ เวิร์กช็อป','主頁標題（瀏覽器標題列）':'ชื่อหน้าหลัก (แถบชื่อเบราว์เซอร์)','登入頁名稱':'ชื่อหน้าเข้าสู่ระบบ','點擊登入頁名稱可開啟隨機遊戲。':'คลิกชื่อหน้าเข้าสู่ระบบเพื่อเปิดเกมแบบสุ่ม','散工 1':'พนักงาน 1','散工 2':'พนักงาน 2','工作名稱':'ชื่องาน','工作標題':'ชื่องานที่แสดง','💾 儲存':'💾 บันทึก','⚠️ 設定已儲存，但指定程式載入失敗：':'⚠️ บันทึกการตั้งค่าแล้ว แต่โหลดโปรแกรมที่เลือกไม่สำเร็จ:','✅ 工作坊設定已儲存。':'✅ บันทึกการตั้งค่าเวิร์กช็อปแล้ว','✅ 工作坊設定已還原。':'✅ คืนค่าการตั้งค่าเวิร์กช็อปแล้ว','工作坊設定已儲存，但指定程式載入失敗':'บันทึกการตั้งค่าเวิร์กช็อปแล้ว แต่โหลดโปรแกรมที่เลือกไม่สำเร็จ','⏳ 記住登入狀態':'⏳ จดจำการเข้าสู่ระบบ','記住登入狀態期限':'ระยะเวลาจดจำการเข้าสู่ระบบ','1 日':'1 วัน','3 日':'3 วัน','7 日（推介）':'7 วัน (แนะนำ)','14 日':'14 วัน','30 日':'30 วัน','推介 7 日：夠方便，又唔會太耐。登入時剔選「記住我的登入狀態」先會用呢個期限；唔剔就只記住 12 小時。更改後下次登入先生效，現有登入唔受影響。':'แนะนำ 7 วัน สะดวกและไม่นานเกินไป ใช้เฉพาะเมื่อเลือก “จดจำการเข้าสู่ระบบ” ตอนเข้าสู่ระบบ หากไม่เลือกจะอยู่ได้ 12 ชั่วโมง การเปลี่ยนแปลงมีผลครั้งถัดไปและไม่กระทบเซสชันปัจจุบัน','✅ 記住登入狀態期限已儲存，下次登入生效。':'✅ บันทึกระยะเวลาจดจำการเข้าสู่ระบบแล้ว จะมีผลในการเข้าสู่ระบบครั้งถัดไป','⚠️ 記住登入狀態期限唔正確。':'⚠️ ระยะเวลาจดจำการเข้าสู่ระบบไม่ถูกต้อง'}
 }[language]||{};
 document.documentElement.lang=language==='en'?'en':(language==='th'?'th':'zh-Hant');
 document.querySelectorAll('input[placeholder],input[aria-label],select[aria-label]').forEach(el=>{if(dict[el.placeholder])el.placeholder=dict[el.placeholder];if(dict[el.getAttribute('aria-label')])el.setAttribute('aria-label',dict[el.getAttribute('aria-label')]);});
 const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);let n;while(n=walker.nextNode()){if(n.parentElement&&n.parentElement.closest('select[name="language"],#loginLanguageSelect'))continue;let t=n.nodeValue.trim();if(dict[t])n.nodeValue=n.nodeValue.replace(t,dict[t]);}
 document.querySelectorAll('option').forEach(el=>{if(el.closest('select[name="language"],#loginLanguageSelect'))return;if(dict[el.textContent.trim()])el.textContent=dict[el.textContent.trim()];});
 document.querySelectorAll('select[name="language"]').forEach(el=>el.value=language);
}).catch(()=>{
 try { const language=localStorage.getItem('portal_language'); if(language && ['zh-Hant','en','th'].includes(language)) document.documentElement.lang=language==='en'?'en':language==='th'?'th':'zh-Hant'; } catch(e) {}
});
</script>

<script>
(function(){
  // Built-in synthesized click sound: no external MP3/WAV file required.
  let audioContext=null;
  function play(){
    try {
      const AudioCtx=window.AudioContext||window.webkitAudioContext;
      if(!AudioCtx) return;
      if(!audioContext) audioContext=new AudioCtx();
      if(audioContext.state==='suspended') audioContext.resume();
      const now=audioContext.currentTime;
      const volumeScale=1.0;
      const osc=audioContext.createOscillator();
      const gain=audioContext.createGain();
      osc.type='sine';
      osc.frequency.setValueAtTime(1050,now);
      osc.frequency.exponentialRampToValueAtTime(720,now+0.045);
      gain.gain.setValueAtTime(0.0001,now);
      gain.gain.exponentialRampToValueAtTime(0.16*volumeScale,now+0.006);
      gain.gain.exponentialRampToValueAtTime(0.0001,now+0.075);
      osc.connect(gain); gain.connect(audioContext.destination);
      osc.start(now); osc.stop(now+0.08);
    } catch(_) {}
  }
  // Delegated capture listener covers regular and dynamically-created controls.
  document.addEventListener('click',function(e){
    const target=e.target;
    if(!target || !target.closest) return;
    const el=target.closest('button,input,select,textarea,a,summary,label,[role],[onclick],[tabindex],.btn,[data-bs-toggle],td,th,.calendar-card,.calendar-day,.day-cell,.date-cell,.clickable');
    if(el) play();
  },true);
})();
</script>
<script>
function pkB64ToBuf(v){v=v.replace(/-/g,'+').replace(/_/g,'/');while(v.length%4)v+='=';const b=atob(v),a=new Uint8Array(b.length);for(let i=0;i<b.length;i++)a[i]=b.charCodeAt(i);return a.buffer;}
function pkBufToB64(buf){const a=new Uint8Array(buf);let b='';a.forEach(x=>b+=String.fromCharCode(x));return btoa(b).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');}
async function pkPost(url,data){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data||{})});const j=await r.json().catch(()=>({}));if(!r.ok||j.ok===false)throw new Error(j.error||('HTTP '+r.status));return j;}
function pkAvailable(){const h=location.hostname;if(h==='localhost')return true;return location.protocol==='https:'&&!/^[0-9.]+$/.test(h)&&!h.includes(':')&&!h.includes('_');}
async function loginWithPasskey(){
 const err=document.getElementById('passkeyLoginError');err.classList.remove('hidden');err.style.color='#fde047';err.textContent='⏳ Passkey 登入緊，請跟住 Face ID／指紋提示…';
 try{
  if(!pkAvailable())throw new Error('Passkey 需要以 HTTPS 網域名稱開啟（IP／HTTP 唔支援）');
  if(!window.PublicKeyCredential)throw new Error('呢個瀏覽器唔支援 Passkey');
  const opt=await pkPost('/passkey/login/options',{});
  opt.challenge=pkB64ToBuf(opt.challenge);(opt.allowCredentials||[]).forEach(c=>c.id=pkB64ToBuf(c.id));
  const cred=await navigator.credentials.get({publicKey:opt});
  const res=await pkPost('/passkey/login/verify',{id:cred.id,rawId:pkBufToB64(cred.rawId),type:cred.type,remember_me:document.getElementById('rememberMe').checked,response:{clientDataJSON:pkBufToB64(cred.response.clientDataJSON),authenticatorData:pkBufToB64(cred.response.authenticatorData),signature:pkBufToB64(cred.response.signature),userHandle:cred.response.userHandle?pkBufToB64(cred.response.userHandle):null}});
  location.href=res.redirect||'/';
 }catch(e){err.style.color='';err.textContent='❌ Passkey 登入失敗：'+(e&&e.message?e.message:e);err.classList.remove('hidden');}
}
async function registerPasskey(){
 const err=document.getElementById('passkeySettingsError');err.classList.remove('hidden');err.style.color='#fde047';err.textContent='⏳ 登記緊 Passkey，請跟住 Face ID／指紋提示…';
 try{
  if(!pkAvailable())throw new Error('Passkey 需要以 HTTPS 網域名稱開啟（IP／HTTP 唔支援）');
  if(!window.PublicKeyCredential)throw new Error('呢個瀏覽器唔支援 Passkey');
  const name=document.getElementById('passkeyName').value.trim();
  const opt=await pkPost('/passkey/register/options',{name:name,current_password:document.getElementById('passkeyCurrentPassword').value});
  opt.challenge=pkB64ToBuf(opt.challenge);opt.user.id=pkB64ToBuf(opt.user.id);
  (opt.excludeCredentials||[]).forEach(c=>c.id=pkB64ToBuf(c.id));
  const cred=await navigator.credentials.create({publicKey:opt});
  const res=await pkPost('/passkey/register/verify',{id:cred.id,rawId:pkBufToB64(cred.rawId),type:cred.type,response:{clientDataJSON:pkBufToB64(cred.response.clientDataJSON),attestationObject:pkBufToB64(cred.response.attestationObject),transports:(cred.response.getTransports?cred.response.getTransports():[])}});
  err.style.color='#86efac';err.textContent='✅ Passkey 登記成功，重新載入緊…';setTimeout(()=>location.reload(),700);
 }catch(e){err.style.color='';err.textContent='❌ Passkey 登記失敗：'+(e&&e.message?e.message:e);err.classList.remove('hidden');}
}
</script>
</body>
</html>
"""

def load_credentials():
    try:
        cfg = _read_config_file()
        username, password = cfg.get("username"), cfg.get("password")
        if not username or not password:
            return None, None
        return username, password
    except Exception:
        return None, None

# Login lockout: per-IP progressive + high-threshold global progressive.
# Password and passkey failures are separate buckets. State file is
# locked (flock) and 0600; legacy {count,last} format is migrated.
def _attempts_update(mutator):
    with _file_lock(ATTEMPTS_FILE):
        try:
            with open(ATTEMPTS_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                state = {}
        except Exception:
            state = {}
        if "count" in state and "ips" not in state:  # legacy format
            state = {"ips": {}, "global": {"count": int(state.get("count", 0) or 0),
                                           "last": float(state.get("last", 0) or 0),
                                           "lock_until": 0, "level": 0},
                     "passkey_ips": {}, "passkey_global": {}}
        for key in ("ips", "passkey_ips"):
            if not isinstance(state.get(key), dict):
                state[key] = {}
        for key in ("global", "passkey_global"):
            if not isinstance(state.get(key), dict):
                state[key] = {}
        now = time.time()
        for bucket in ("ips", "passkey_ips"):
            state[bucket] = {k: v for k, v in state[bucket].items()
                             if isinstance(v, dict) and now - float(v.get("last", 0)) < 86400}
            if len(state[bucket]) > 1000:
                state[bucket] = dict(sorted(state[bucket].items(),
                    key=lambda kv: kv[1].get("last", 0))[-1000:])
        result = mutator(state, now)
        _atomic_write_json(ATTEMPTS_FILE, state)
        return result

def _lock_remaining(entry, now):
    until = float((entry or {}).get("lock_until", 0) or 0)
    return until if until > now else 0

def _check_lock(kind="password"):
    ip = _client_ip()
    def _read(state, now):
        if kind == "passkey":
            return max(_lock_remaining(state["passkey_ips"].get(ip), now),
                       _lock_remaining(state["passkey_global"], now))
        return max(_lock_remaining(state["ips"].get(ip), now),
                   _lock_remaining(state["global"], now))
    try:
        with open(ATTEMPTS_FILE, "r", encoding="utf-8") as f:
            _state = json.load(f)
        if not isinstance(_state, dict) or "ips" not in _state:
            _state = {"ips": {}, "global": {}, "passkey_ips": {}, "passkey_global": {}}
        for _k in ("ips", "passkey_ips", "global", "passkey_global"):
            if not isinstance(_state.get(_k), dict):
                _state[_k] = {}
        until = _read(_state, time.time())
    except Exception:
        until = 0
    # Legacy global lock file from older versions.
    try:
        with open(LOCK_FILE, "r", encoding="utf-8") as f:
            legacy_until = float(json.load(f).get("lock_until", 0) or 0)
        if legacy_until > time.time():
            until = max(until, legacy_until)
    except Exception:
        pass
    return (until > time.time()), until

def check_system_lock():
    return _check_lock("password")

def _record_failure(kind="password"):
    ip = _client_ip()
    # (per-IP threshold, global threshold, base lock minutes)
    ip_limit, global_limit, base_minutes = (10, 60, 15) if kind == "passkey" else (5, 30, 15)
    def _mutate(state, now):
        ips_key = "passkey_ips" if kind == "passkey" else "ips"
        global_key = "passkey_global" if kind == "passkey" else "global"
        entry = state[ips_key].setdefault(ip, {"count": 0, "last": 0, "lock_until": 0, "level": 0})
        if now - float(entry.get("last", 0)) > LOCK_DURATION_MINUTES * 60 and not _lock_remaining(entry, now):
            entry["count"] = 0
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last"] = now
        if entry["count"] >= ip_limit:
            entry["level"] = int(entry.get("level", 0)) + 1
            minutes = min(base_minutes * (2 ** min(entry["level"] - 1, 3)), 120)
            entry["lock_until"] = now + minutes * 60
            entry["count"] = 0
        glob = state[global_key]
        if now - float(glob.get("last", 0)) > LOCK_DURATION_MINUTES * 60 and not _lock_remaining(glob, now):
            glob["count"] = 0
        glob["count"] = int(glob.get("count", 0)) + 1
        glob["last"] = now
        if glob["count"] >= global_limit:
            glob["level"] = int(glob.get("level", 0)) + 1
            minutes = min(2 ** min(glob["level"], 4), 15)  # 2,4,8,15... progressive
            glob["lock_until"] = now + minutes * 60
            glob["count"] = 0
        return entry, _lock_remaining(entry, now) or _lock_remaining(glob, now)
    try:
        entry, until = _attempts_update(_mutate)
        return int(entry.get("count", 0)) or ip_limit, until
    except Exception:
        return 1, 0

def _record_login_failure():
    count, _until = _record_failure("password")
    return count

def _clear_login_attempts(kind="password"):
    ip = _client_ip()
    def _mutate(state, now):
        ips_key = "passkey_ips" if kind == "passkey" else "ips"
        state[ips_key].pop(ip, None)
        return None
    try:
        _attempts_update(_mutate)
    except Exception:
        pass
    if kind == "password":
        try:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
        except OSError:
            pass

def clear_system_lock():
    _clear_login_attempts("password")

def save_system_lock():
    pass  # lock is recorded atomically by _record_failure

def portal_token(remember=False, auth_version=None, ttl_seconds=None, remember_days=None):
    # One format everywhere (portal + mounted apps): exp.version.hmac, where
    # hmac = HMAC-SHA256(portal secret, "salary-portal:{exp}.{version}").
    # Bumping auth_version (password change / Passkey delete) revokes old
    # tokens; registering a new Passkey deliberately does not bump, so
    # other signed-in devices are not logged out.
    if auth_version is None:
        auth_version = _auth_version(load_portal_config())
    if ttl_seconds is not None:
        ttl = max(1, int(ttl_seconds))
    elif remember:
        ttl = 60 * 60 * 24 * _remember_days_value(remember_days if remember_days is not None else REMEMBER_DAYS_DEFAULT)
    else:
        ttl = NON_REMEMBER_TTL_SECONDS
    exp = int(time.time()) + ttl
    version = int(auth_version)
    sig = hmac.new(IFRAME_SECRET_KEY.encode(),
                   f"salary-portal:{exp}.{version}".encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{version}.{sig}"

def _portal_token_valid(token, current_version):
    """True only for a current exp.version.hmac token (see portal_token)."""
    try:
        parts = str(token or "").split(".")
        if len(parts) != 3:
            return False
        exp = int(parts[0]); version = int(parts[1])
        if exp < int(time.time()) or version != int(current_version):
            return False
        sig = hmac.new(IFRAME_SECRET_KEY.encode(),
                       f"salary-portal:{exp}.{version}".encode(), hashlib.sha256).hexdigest()
        return secrets.compare_digest(parts[2].encode(), sig.encode())
    except Exception:
        return False

def set_portal_cookie(response, remember, auth_version=None, ttl_seconds=None, remember_days=None):
    if ttl_seconds is not None:
        ttl_seconds = max(1, int(ttl_seconds))
    elif remember:
        ttl_seconds = 60 * 60 * 24 * _remember_days_value(
            remember_days if remember_days is not None else REMEMBER_DAYS_DEFAULT)
    else:
        ttl_seconds = NON_REMEMBER_TTL_SECONDS
    # Remembered logins get a persistent cookie for the chosen duration;
    # non-remembered logins keep a browser-session cookie (token: 12h).
    max_age = ttl_seconds if remember else None
    response.set_cookie(
        "portal_access", portal_token(remember, auth_version, ttl_seconds=ttl_seconds),
        max_age=max_age, httponly=True, secure=_request_is_https(), samesite="Lax", path="/"
    )

def _start_login_session(cfg, remember):
    """Snapshot the configured duration into this login session.

    Changing the setting afterwards does not shorten or lengthen an
    existing session; it applies from the next login.
    """
    days = _remember_days(cfg) if remember else 0
    ttl = 60 * 60 * 24 * days if remember else NON_REMEMBER_TTL_SECONDS
    session.permanent = bool(remember)
    session["remember_days"] = days
    session["login_expires_at"] = time.time() + ttl
    return ttl

def _reissue_portal_cookie(response, auth_version):
    """Reissue the portal token without extending this login session."""
    try:
        expires_at = float(session.get("login_expires_at") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at:
        remaining = int(expires_at - time.time())
        if remaining > 0:
            set_portal_cookie(response, bool(session.permanent), auth_version,
                              ttl_seconds=remaining)
        return
    # Pre-setting session: keep its legacy behaviour until re-login.
    set_portal_cookie(response, bool(session.permanent), auth_version,
                      remember_days=30 if session.permanent else None)

def save_config(cfg):
    with _config_lock:
        current = _read_config_file()
        if not current.get("username") or not current.get("password"):
            raise ValueError("現有 config.json 缺少登入資料，已拒絕覆寫")
        merged = dict(current)
        merged.update(cfg)
        if not merged.get("username") or not merged.get("password"):
            raise ValueError("拒絕儲存：登入名稱或密碼為空")
        return _atomic_write_config(merged)

def _bump_auth_version(cfg):
    cfg = dict(cfg)
    cfg["auth_version"] = _auth_version(cfg) + 1
    saved = save_config(cfg)
    session["auth_version"] = saved["auth_version"]
    return saved

@app.route("/save_layout", methods=["POST"])
def save_layout():
                            
    if not session.get("portal_logged_in"):
        return {"ok": False, "error": "未登入"}, 401

    try:
        data = request.get_json(silent=True) or {}
        mode = data.get("mode", "stacked")
        if mode not in ("stacked", "side-by-side"):
            mode = "stacked"

        percentage = float(data.get("percentage", 50))
        percentage = max(10, min(90, percentage))

        swapped = bool(data.get("swapped", False))

        cfg = load_portal_config()
        auto = data.get("auto", cfg["layout"].get("auto", True))
        cfg["layout"] = {
            "mode": mode,
            "percentage": percentage,
            "swapped": swapped,
            "auto": auto if isinstance(auto, bool) else True,
        }
        save_config(cfg)
        return {"ok": True}
    except Exception:
        app.logger.exception("save_layout failed")
        return {"ok": False, "error": "儲存失敗"}, 400

@app.route("/get_language", methods=["GET"])
def get_language():
    lang = request.cookies.get("portal_language", "")
    if lang not in ("zh-Hant", "en", "th"):
        lang = load_portal_config().get("language", "zh-Hant")
    if lang not in ("zh-Hant", "en", "th"):
        lang = "zh-Hant"
    return jsonify({"language": lang})

@app.route("/set_language", methods=["POST"])
def set_language():
    if _rate_limited("set_language", 30, 60):
        return jsonify({"ok": False, "error": "too many requests"}), 429
    lang = request.form.get("language", "zh-Hant")
    if lang not in ("zh-Hant", "en", "th"):
        lang = "zh-Hant"
    # Cookie only: never write config.json from this endpoint (auth or not).
    if request.headers.get("X-Requested-With") == "fetch":
        response = jsonify({"ok": True, "language": lang})
    else:
        target = "/"
        referer = request.referrer or ""
        if referer:
            parsed = urlparse(referer)
            if (parsed.hostname or "").lower() == _effective_host() and parsed.path.startswith("/") \
                    and not parsed.path.startswith("//"):
                target = parsed.path + (("?" + parsed.query) if parsed.query else "")
        response = redirect(target)
    response.set_cookie("portal_language", lang, max_age=60 * 60 * 24 * 365,
                        httponly=False, secure=_request_is_https(), samesite="Lax", path="/")
    return response

WORKSHOP_DEFAULTS = _normalize_workshop({})

def load_workshop_settings():
    cfg = load_portal_config()
    saved = cfg.get("workshop", {})
    if not isinstance(saved, dict):
        saved = {}
    return _normalize_workshop(saved)

def _workshop_fields(settings):
    fields = []
    for slot in APP_SLOTS:
        key = slot["key"]
        work_id = _slot_work_id(settings, slot)
        hint = ("對應 " + work_id + ".py + json/" + work_id + ".json") if work_id else \
            "輸入工作名稱，例如 newjob1，對應 newjob1.py + json/newjob1.json"
        if not slot["required"]:
            hint += "；工作名稱留空可停用" + slot["slot_label"]
        fields.append({
            "label": slot["slot_label"],
            "name_field": key + "_work_name",
            "name_value": work_id,
            "title_field": key + "_title",
            "title_value": _slot_title(settings, slot),
            "required": slot["required"],
            "hint": hint,
        })
    return fields

def _pane_context(settings):
    panes = []
    for slot in APP_SLOTS:
        if not _slot_enabled(settings, slot):
            continue
        key = slot["key"]
        entry = MOUNTED_APPS.get(key)
        manifest = entry["manifest"] if entry else _app_manifest(None, slot, settings)
        src = _slot_url(settings, slot) or manifest["mount_path"] + "/"
        panes.append({"src": src,
                      "title": _slot_title(settings, slot),
                      "frameless": bool(manifest.get("pane_frameless"))})
    return panes

@app.route("/save_workshop_settings", methods=["POST"])
def save_workshop_settings():
    if not session.get("portal_logged_in"):
        return redirect(url_for("login"))
    cfg = _read_config_file()
    if not cfg.get("username") or not cfg.get("password"):
        return "config.json 缺少登入資料，設定未儲存。", 400

    if request.form.get("action") == "reset":
        workshop = dict(WORKSHOP_DEFAULTS)
    else:
        workshop = {}
        try:
            seen_ids = set()
            for slot in APP_SLOTS:
                key = slot["key"]
                raw_id = str(request.form.get(key + "_work_name", "") or "").strip()
                if not raw_id and not slot["required"]:
                    work_id = ""
                else:
                    work_id = _clean_work_id(raw_id)
                    if not work_id:
                        raise ValueError(slot["slot_label"] +
                                         "工作名稱只可用英文字母、數字、底線，唔可以係系統名稱")
                    if work_id in seen_ids:
                        raise ValueError("兩個工作名稱唔可以相同")
                    seen_ids.add(work_id)
                    if not _work_module_file(work_id):
                        raise ValueError("找不到 " + work_id + ".py，請先將程式檔放喺 index.py 同一資料夾")
                title = _clean_title(request.form.get(key + "_title", ""),
                                     slot["slot_label"])
                if title is None:
                    raise ValueError(slot["slot_label"] + "工作標題不可超過 40 個字")
                workshop[key + "_work_name"] = work_id
                workshop[key + "_title"] = title
                workshop[key + "_url"] = ""
        except ValueError as exc:
            session["security_message"] = f"⚠️ {exc}，設定未儲存。"
            session["security_error"] = True
            return redirect(url_for("login"))
        for key in ("portal_title", "login_title"):
            value = str(request.form.get(key, WORKSHOP_DEFAULTS[key])).strip()
            workshop[key] = value or WORKSHOP_DEFAULTS[key]

    cfg["workshop"] = workshop
    save_config(cfg)

    if "mount_workshop_apps" in globals():
        try:
            mount_workshop_apps(workshop)
        except Exception:
            app.logger.exception("工作坊設定已寫入，但載入指定程式失敗")
            session["security_message"] = "⚠️ 設定已儲存，但指定程式載入失敗，請檢查檔案。"
            session["security_error"] = True
            return redirect(url_for("login"))
    session["security_message"] = "✅ 工作坊設定已還原。" if request.form.get("action") == "reset" else "✅ 工作坊設定已儲存。"
    session["security_error"] = False
    return redirect(url_for("login"))

@app.route("/", methods=["GET", "POST"])
def login():
    cfg = load_portal_config()
    layout = _layout_value(cfg.get("layout"))

    def _optional_slot_files_blank(settings=None):
        import tokenize
        import io

        settings = settings or load_workshop_settings()
        slot = next((s for s in APP_SLOTS if not s["required"]), None)
        if slot is None or _slot_url(settings, slot):
            return False
        work_id = _slot_work_id(settings, slot)
        if not work_id:
            return True
        try:
            with open(os.path.join(BASE_DIR, work_id + ".py"), "r", encoding="utf-8-sig") as f:
                py_text = f.read()
            py_tokens = [t for t in tokenize.generate_tokens(io.StringIO(py_text).readline)
                         if t.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE,
                                           tokenize.ENDMARKER, tokenize.INDENT, tokenize.DEDENT)]
            if len(py_tokens) != 0:
                return False
            with open(os.path.join(JSON_DIR, work_id + ".json"), "r", encoding="utf-8-sig") as f:
                json_text = f.read().strip()
            if not json_text:
                return True
            try:
                json_value = json.loads(json_text)
                def has_meaningful_json(value):
                    if value is None or value == "":
                        return False
                    if isinstance(value, dict):
                        return any(has_meaningful_json(v) for v in value.values())
                    if isinstance(value, list):
                        return any(has_meaningful_json(v) for v in value)
                    return True
                return not has_meaningful_json(json_value)
            except json.JSONDecodeError:
                return False
        except (OSError, UnicodeError, tokenize.TokenError, IndentationError):
            return False

    def render_login(logged_in=False, error=None, security_message=None, security_error=False, system_locked=False):
        if security_message is None:
            security_message = session.pop("security_message", None)
            security_error = session.pop("security_error", False)
        return render_template_string(
            HTML_TEMPLATE,
            logged_in=logged_in, error=error, layout=layout,
            passkeys=_passkey_list(cfg) if logged_in else [],
            has_passkey=_has_passkey_for_current_domain(cfg),
            passkey_available=_passkey_available(),
            system_locked=system_locked,
            security_message=security_message,
            security_error=security_error,
            workshop=load_workshop_settings(),
            workshop_fields=_workshop_fields(load_workshop_settings()),
            panes=_pane_context(load_workshop_settings()),
            remember_days=_remember_days(cfg),
            remember_days_options=REMEMBER_DAYS_OPTIONS,
            csrf_js=_CSRF_JS,
            single_pane_mode=_optional_slot_files_blank(load_workshop_settings()),
        )

    if request.method == "GET" and session.get("portal_logged_in"):
        response = app.make_response(render_login(logged_in=True))
        # Session is valid but the portal token for the mounted apps is
        # missing/expired/revoked: reissue it instead of leaving the
        # iframes to 401.
        if not _portal_token_valid(request.cookies.get("portal_access", ""), _current_auth_version()):
            _reissue_portal_cookie(response, _current_auth_version())
        return response

    if request.method == "POST":
        is_locked, lock_until = check_system_lock()
        if is_locked:
            lock_time = datetime.fromtimestamp(lock_until).strftime("%H:%M:%S") if lock_until else ""
            msg = "❌ 系統已安全鎖定，請稍後再試。"
            if lock_time:
                msg += f"（解鎖時間 {lock_time}）"
            return render_login(False, msg, system_locked=True), 429
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        correct_user, correct_pass = load_credentials()
        if correct_user is None or correct_pass is None:
            return render_login(False, "⚠️ 找不到有效的 config.json 帳號密碼。"), 500
        user_ok = bool(username) and secrets.compare_digest(str(username).encode("utf-8"), str(correct_user).encode("utf-8"))
        pass_ok = bool(password) and _verify_password(password, correct_pass)
        if not (user_ok and pass_ok):
            _count, until = _record_failure("password")
            if until:
                return render_login(False, "❌ 失敗次數太多！系統已暫時鎖定，請稍後再試。", system_locked=True), 429
            return render_login(False, "❌ 帳號或密碼錯誤。"), 401
        # Auto-upgrade legacy plaintext password to a hash on successful login.
        if not _is_password_hash(str(correct_pass)):
            try:
                upgrade_cfg = load_portal_config()
                upgrade_cfg["password"] = _hash_password(password)
                save_config(upgrade_cfg)
            except Exception:
                app.logger.exception("password hash migration failed")
        cfg = load_portal_config()
        session.clear()
        session["portal_logged_in"] = True
        session["auth_version"] = _auth_version(cfg)
        session["password_auth_at"] = time.time()
        g.rotate_csrf = True
        clear_system_lock()
        remember = bool(request.form.get("remember_me"))
        ttl = _start_login_session(cfg, remember)
        response = redirect(url_for("login"))
        set_portal_cookie(response, remember, _auth_version(cfg), ttl_seconds=ttl)
        return response

    return render_login(False)

@app.route("/passkey/register/options", methods=["POST"])
def passkey_register_options():
    if not session.get("portal_logged_in"):
        return jsonify({"ok": False, "error": "未登入"}), 401
    if _rate_limited("passkey_options", 30, 60):
        return jsonify({"ok": False, "error": "too many requests"}), 429
    data = request.get_json(silent=True) or {}
    cfg = load_portal_config()
    recent_passkey = time.time() - float(session.get("passkey_auth_at", 0) or 0) < 600
    supplied_password = str(data.get("current_password", "") or "")
    if not recent_passkey and not (supplied_password and _verify_password(supplied_password, cfg.get("password", ""))):
        return jsonify({"ok": False, "error": "登記 Passkey 需要輸入目前密碼（或先用 Passkey 登入）。"}), 403
    if not cfg.get("passkey_user_id"):
        cfg["passkey_user_id"] = _b64url_encode(secrets.token_bytes(32))
        save_config(cfg)
        cfg = load_portal_config()
    rp_id = _passkey_rp_id()
    if not rp_id:
        return jsonify({"ok": False, "error": "網域名稱不正確"}), 400
    return jsonify({
        "challenge": _new_passkey_challenge("register", name=str(data.get("name", "")).strip()[:40], reauthed=True),
        "rp": {"id": rp_id, "name": " + ".join(
            _slot_title(load_workshop_settings(), slot) for slot in APP_SLOTS) + " Salary"},
        "user": {"id": cfg["passkey_user_id"], "name": cfg.get("username", "user"),
                 "displayName": cfg.get("username", "user")},
        "pubKeyCredParams": [{"type": "public-key", "alg": -7},
                             {"type": "public-key", "alg": -8},
                             {"type": "public-key", "alg": -257}],
        "timeout": 120000,
        "attestation": "none",
        "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True,
                                   "userVerification": "required"},
        "excludeCredentials": [{"type": "public-key", "id": pk["id"]}
                               for pk in _passkey_list(cfg) if pk.get("rp_id") == rp_id],
    })

@app.route("/passkey/register/verify", methods=["POST"])
def passkey_register_verify():
    if not session.get("portal_logged_in"):
        return jsonify({"ok": False, "error": "未登入"}), 401
    try:
        data = request.get_json(silent=True) or {}
        response = data.get("response") or {}
        challenge_record = _take_passkey_challenge("register")
        if not challenge_record.get("reauthed"):
            raise ValueError("登記 Passkey 需要重新驗證")
        client_data = _b64url_decode(response.get("clientDataJSON", ""))
        _check_client_data(client_data, "webauthn.create", challenge_record["challenge"])
        attestation_raw = _b64url_decode(response.get("attestationObject", ""))
        attestation, _att_end = _cbor_decode(attestation_raw)
        if _att_end != len(attestation_raw):
            raise ValueError("trailing attestation data")
        if not isinstance(attestation, dict):
            raise ValueError("bad attestation")
        auth_data = attestation.get("authData")
        parsed = _parse_auth_data(auth_data, _passkey_rp_id(), require_attested=True)
        fmt = attestation.get("fmt")
        if fmt == "packed":
            att_stmt = attestation.get("attStmt") or {}
            if att_stmt.get("x5c"):
                raise ValueError("certificate attestation not supported; use attestation none")
            signed = auth_data + hashlib.sha256(client_data).digest()
            if not _verify_passkey_signature(parsed["public_key"], signed, att_stmt.get("sig", b"")):
                raise ValueError("attestation signature invalid")
        elif fmt != "none":
            raise ValueError("unsupported attestation format")
        cred_id = _b64url_encode(parsed["credential_id"])
        if data.get("id") not in (None, cred_id):
            raise ValueError("credential ID mismatch")
        cfg = load_portal_config()
        passkeys = [pk for pk in _passkey_list(cfg) if pk.get("id") != cred_id]
        transports = response.get("transports") if isinstance(response.get("transports"), list) else []
        passkeys.append({
            "id": cred_id,
            "public_key": parsed["public_key"],
            "counter": parsed["counter"],
            "transports": [str(t)[:30] for t in transports[:5]],
            "name": challenge_record.get("name") or "Passkey",
            "rp_id": _passkey_rp_id(),
            "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
        cfg["passkeys"] = passkeys
        save_config(cfg)
        session["security_message"] = "✅ Passkey 登記成功。"
        session["security_error"] = False
        return jsonify({"ok": True, "passkeys": len(passkeys)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)[:200]}), 400

@app.route("/passkey/login/options", methods=["POST"])
def passkey_login_options():
    if _rate_limited("passkey_options", 30, 60):
        return jsonify({"ok": False, "error": "too many requests"}), 429
    is_locked, _ = _check_lock("passkey")
    if is_locked:
        return jsonify({"ok": False, "error": "Passkey 登入已暫時鎖定，請稍後再試。"}), 429
    cfg = load_portal_config()
    rp_id = _passkey_rp_id()
    if not rp_id:
        return jsonify({"ok": False, "error": "網域名稱不正確"}), 400
    return jsonify({
        "challenge": _new_passkey_challenge("login"),
        "rpId": rp_id,
        "timeout": 120000,
        "userVerification": "required",
        "allowCredentials": [{"type": "public-key", "id": pk["id"]}
                             for pk in _passkey_list(cfg) if pk.get("rp_id") == rp_id],
    })

@app.route("/passkey/login/verify", methods=["POST"])
def passkey_login_verify():
    is_locked, _ = _check_lock("passkey")
    if is_locked:
        return jsonify({"ok": False, "error": "Passkey 登入已暫時鎖定，請稍後再試。"}), 429
    try:
        data = request.get_json(silent=True) or {}
        response = data.get("response") or {}
        if not isinstance(response, dict):
            raise ValueError("bad passkey response")
        challenge_record = _take_passkey_challenge("login")
        client_data = _b64url_decode(response.get("clientDataJSON", ""))
        _check_client_data(client_data, "webauthn.get", challenge_record["challenge"])
        cred_id = str(data.get("id") or "")
        if len(cred_id) > 2000:
            raise ValueError("bad credential ID")
        cfg = load_portal_config()
        credential = next((pk for pk in _passkey_list(cfg)
                           if pk.get("id") == cred_id and pk.get("rp_id") == _passkey_rp_id()), None)
        if credential is None:
            raise ValueError("呢個 Passkey 未登記喺呢個網域")
        user_handle = response.get("userHandle")
        if user_handle and cfg.get("passkey_user_id") and not secrets.compare_digest(
                str(user_handle).encode(), str(cfg["passkey_user_id"]).encode()):
            raise ValueError("user handle mismatch")
        auth_data = _b64url_decode(response.get("authenticatorData", ""))
        parsed = _parse_auth_data(auth_data, _passkey_rp_id())
        signed = auth_data + hashlib.sha256(client_data).digest()
        signature = _b64url_decode(response.get("signature", ""))
        if len(signature) > 1024:
            raise ValueError("bad signature")
        if not _verify_passkey_signature(credential.get("public_key", {}), signed, signature):
            raise ValueError("Passkey 簽名驗證失敗")
        old_counter = int(credential.get("counter", 0) or 0)
        if old_counter and (not parsed["counter"] or parsed["counter"] <= old_counter):
            raise ValueError("Passkey counter 異常")
        credential["counter"] = max(old_counter, parsed["counter"])
        credential["last_used"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        cfg["passkeys"] = _passkey_list(cfg)
        save_config(cfg)
    except Exception as exc:
        # Malformed/failed passkey attempts count only in the passkey
        # bucket, never toward the password lockout. An expired/missing
        # challenge (e.g. a stale tab) is not a failed attempt.
        if not isinstance(exc, _PasskeyChallengeExpired):
            _record_failure("passkey")
        return jsonify({"ok": False, "error": str(exc)[:200]}), 401
    remember_me = bool(data.get("remember_me"))
    cfg = load_portal_config()
    session.clear()
    session["portal_logged_in"] = True
    session["auth_version"] = _auth_version(cfg)
    session["passkey_auth_at"] = time.time()
    g.rotate_csrf = True
    _clear_login_attempts("passkey")
    ttl = _start_login_session(cfg, remember_me)
    response = jsonify({"ok": True, "redirect": url_for("login")})
    set_portal_cookie(response, remember_me, _auth_version(cfg), ttl_seconds=ttl)
    return response

@app.route("/passkey/delete", methods=["POST"])
def passkey_delete():
    if not session.get("portal_logged_in"):
        return redirect(url_for("login"))
    cred_id = request.form.get("credential_id", "")
    cfg = load_portal_config()
    recent_auth = max(float(session.get("passkey_auth_at", 0) or 0),
                      float(session.get("password_auth_at", 0) or 0))
    supplied_password = request.form.get("current_password", "")
    if time.time() - recent_auth >= 600 and not (
            supplied_password and _verify_password(supplied_password, cfg.get("password", ""))):
        session["security_message"] = "⚠️ 刪除 Passkey 需要輸入目前密碼（或重新登入後 10 分鐘內再試）。"
        session["security_error"] = True
        return redirect(url_for("login"))
    before = _passkey_list(cfg)
    cfg["passkeys"] = [pk for pk in before if pk.get("id") != cred_id]
    response = redirect(url_for("login"))
    if len(cfg["passkeys"]) != len(before):
        saved = _bump_auth_version(cfg)  # revoke other sessions/tokens
        _reissue_portal_cookie(response, saved["auth_version"])
        session["security_message"] = "✅ Passkey 已刪除。"
        session["security_error"] = False
    else:
        session["security_message"] = "⚠️ 找不到要刪除的 Passkey。"
        session["security_error"] = True
    return response

@app.route("/update_remember_days", methods=["POST"])
def update_remember_days():
    if not session.get("portal_logged_in"):
        return redirect(url_for("login"))
    try:
        days = int(request.form.get("remember_days", ""))
    except (TypeError, ValueError):
        days = 0
    if days not in REMEMBER_DAYS_OPTIONS:
        session["security_message"] = "⚠️ 記住登入狀態期限唔正確。"
        session["security_error"] = True
        return redirect(url_for("login"))
    cfg = load_portal_config()
    cfg["remember_days"] = days
    save_config(cfg)
    session["security_message"] = "✅ 記住登入狀態期限已儲存，下次登入生效。"
    session["security_error"] = False
    return redirect(url_for("login"))

@app.route("/update_login_credentials", methods=["POST"])
def update_login_credentials():
    if not session.get("portal_logged_in"):
        return redirect(url_for("login"))
    old_pass = request.form.get("old_password", "")
    new_pass = request.form.get("new_password", "")
    confirm = request.form.get("confirm_password", "")
    cfg = load_portal_config()
    if not old_pass or not new_pass or new_pass != confirm:
        msg = "⚠️ 舊密碼／新密碼不能為空，而且兩次新密碼必須一致。"
        session["security_message"] = msg; session["security_error"] = True; return redirect(url_for("login"))
    if len(new_pass) < 8:
        session["security_message"] = "⚠️ 新密碼最少要 8 個字元。"
        session["security_error"] = True; return redirect(url_for("login"))
    if len(new_pass) > 256:
        session["security_message"] = "⚠️ 新密碼太長。"
        session["security_error"] = True; return redirect(url_for("login"))
    if not _verify_password(old_pass, cfg.get("password", "")):
        session["security_message"] = "❌ 舊登入密碼唔正確，未有更改。"
        session["security_error"] = True; return redirect(url_for("login"))
    cfg["password"] = _hash_password(new_pass)
    saved = _bump_auth_version(cfg)  # revoke other sessions/tokens
    session["security_message"] = "✅ 帳號密碼已更改。"
    session["security_error"] = False
    response = redirect(url_for("login"))
    _reissue_portal_cookie(response, saved["auth_version"])
    return response

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    g.rotate_csrf = True
    response = redirect(url_for("login"))
    response.delete_cookie("portal_access", path="/", secure=_request_is_https(), samesite="Lax")
    return response

class _PrefixRewriteMiddleware:
                                                       
    def __init__(self, application, prefix):
        self.application = application
        self.prefix = prefix

    def __call__(self, environ, start_response):
        captured = {}
        body_parts = []

        def capture_start_response(status, headers, exc_info=None):
            captured["status"] = status
            captured["headers"] = headers
            captured["exc_info"] = exc_info

        body = self.application(environ, capture_start_response)
        body_parts.extend(body)
        if hasattr(body, "close"):
            body.close()

        headers = captured.get("headers", [])
        content_type = ""
        for k, v in headers:
            if k.lower() == "content-type":
                content_type = v.lower()
                break

        raw = b"".join(
            x if isinstance(x, bytes) else x.encode("utf-8")
            for x in body_parts
        )

        if "text/html" in content_type:
            text = raw.decode("utf-8", errors="replace")
            # Prefix root-absolute attribute URLs that lack the mount
            # prefix. URLs built with url_for already carry it (the
            # dispatcher sets SCRIPT_NAME), so rewriting those again
            # would double the prefix and 404. Protocol-relative URLs
            # (//host/...) are left alone too.
            mount_name = re.escape(self.prefix.lstrip("/"))
            pattern = re.compile(
                r'((?:href|src|action|formaction)=["\'])/'
                r'(?!/|' + mount_name + r'(?:/|\?|#|["\']))'
            )
            text = pattern.sub(r"\g<1>" + self.prefix + "/", text)
            raw = text.encode("utf-8")

            new_headers = []
            for k, v in headers:
                if k.lower() in ("content-length", "transfer-encoding"):
                    continue
                new_headers.append((k, v))
            new_headers.append(("Content-Length", str(len(raw))))
            headers = new_headers

        start_response(
            captured.get("status", "200 OK"),
            headers,
            captured.get("exc_info"),
        )
        return [raw]

BASE_PORTAL_WSGI_APP = app.wsgi_app

def mount_workshop_apps(settings=None):
    settings = _normalize_workshop(settings or load_workshop_settings())
    mounts = {}
    for slot in APP_SLOTS:
        if _slot_url(settings, slot) or not _slot_enabled(settings, slot):
            _register_mounted(slot, None)
            continue
        module = _load_work_module(settings, slot, reload_module=True)
        entry = _register_mounted(slot, module, settings)
        manifest = entry["manifest"]
        application = entry["app"]
        if manifest.get("prefix_rewrite"):
            application = _PrefixRewriteMiddleware(application, manifest["mount_path"])
        mounts[manifest["mount_path"]] = application
    _refresh_mount_state(settings)
    app.wsgi_app = DispatcherMiddleware(BASE_PORTAL_WSGI_APP, mounts)
    if "_MountedAppGuard" in globals():
        app.wsgi_app = _MountedAppGuard(app.wsgi_app)

mount_workshop_apps()

class _MountedAppGuard:
    """Enforce host/origin/revocation/headers on DispatcherMiddleware mounts
    (registry mount paths) which bypass Flask before_request. Portal tokens use
    the one exp.version.hmac format in all three apps, so a valid token is
    passed through unchanged; revoked/legacy tokens are stripped here so
    the mounted app rejects them."""
    def __init__(self, application):
        self.application = application
    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "") or ""
        mounted = any(path == mount or path.startswith(mount + "/")
                      for mount in MOUNT_PATHS)
        environ_https = False
        if mounted:
            # Effective host: forwarded only from a trusted proxy (explicit
            # SALARY_TRUST_PROXY, or a private/loopback peer such as NPM).
            proxy_trusted = TRUST_PROXY or (
                _is_private_proxy_addr(environ.get("REMOTE_ADDR", ""))
                and any(environ.get(h) for h in ("HTTP_X_FORWARDED_FOR",
                        "HTTP_X_FORWARDED_PROTO", "HTTP_X_FORWARDED_HOST")))
            raw_host = ""
            if proxy_trusted:
                raw_host = (environ.get("HTTP_X_FORWARDED_HOST", "") or "").split(",")[0].strip()
            if not raw_host:
                raw_host = environ.get("HTTP_HOST", "") or ""
            host = _normalize_host_value(raw_host)
            forwarded_proto = (environ.get("HTTP_X_FORWARDED_PROTO", "") or "").split(",")[0].strip().lower()
            environ_https = (forwarded_proto == "https" if proxy_trusted and forwarded_proto in ("http", "https")
                             else environ.get("wsgi.url_scheme") == "https")
            def _reject(status, body):
                start_response(status, [("Content-Type", "text/plain; charset=utf-8"),
                                        ("Content-Length", str(len(body))),
                                        ("X-Content-Type-Options", "nosniff"),
                                        ("Cache-Control", "no-store")])
                return [body]
            if not _host_is_valid(host):
                return _reject("400 Bad Request", b"Bad host.")
            if environ.get("REQUEST_METHOD", "GET") == "POST":
                sec_fetch = (environ.get("HTTP_SEC_FETCH_SITE", "") or "").strip().lower()
                if sec_fetch == "cross-site":
                    return _reject("403 Forbidden", b"CSRF check failed")
                origin = (environ.get("HTTP_ORIGIN", "") or "").strip() or \
                    (environ.get("HTTP_REFERER", "") or "").strip()
                origin_host = _normalize_host_value(urlparse(origin).hostname or "") if origin else ""
                # Sec-Fetch-Site: same-origin is browser-generated and
                # cannot be spoofed by a web attacker; behind Nginx
                # Proxy Manager the forwarded/internal Host may differ
                # from Origin, which must not reject genuine mounted-app
                # posts (their own CSRF token check still applies).
                if origin and origin_host != host and sec_fetch != "same-origin":
                    return _reject("403 Forbidden", b"CSRF check failed")
                if sec_fetch == "same-site" and origin_host != host:
                    return _reject("403 Forbidden", b"CSRF check failed")
            mount = next(m for m in MOUNT_PATHS
                         if path == m or path.startswith(m + "/"))
            sub_path = path[len(mount):] or "/"
            public_paths = {"/calendar.ics", "/cyberpunk2077.jpg"}
            for entry in MOUNTED_APPS.values():
                public_paths.update(entry["manifest"].get("public_paths") or ())
            if sub_path not in public_paths:
                cookie_header = environ.get("HTTP_COOKIE", "") or ""
                token = ""
                for part in cookie_header.split(";"):
                    name, _, value = part.strip().partition("=")
                    if name == "portal_access":
                        token = value.strip().strip('"')
                current_version = _current_auth_version()
                if token and not _portal_token_valid(token, current_version):
                    # Revoked/legacy token: strip it so mounted app 401s.
                    parts = [p.strip() for p in cookie_header.split(";")
                             if p.strip() and p.strip().partition("=")[0] != "portal_access"]
                    environ = dict(environ)
                    environ["HTTP_COOKIE"] = "; ".join(parts)
        def _start(status, headers, exc_info=None):
            if mounted:
                names = {k.lower() for k, _v in headers}
                extra = []
                if "x-content-type-options" not in names:
                    extra.append(("X-Content-Type-Options", "nosniff"))
                if "referrer-policy" not in names:
                    extra.append(("Referrer-Policy", "same-origin"))
                if "x-frame-options" not in names:
                    extra.append(("X-Frame-Options", "SAMEORIGIN"))
                if "permissions-policy" not in names:
                    extra.append(("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()"))
                if "content-security-policy" not in names:
                    extra.append(("Content-Security-Policy", "frame-ancestors 'self'"))
                if environ_https and "strict-transport-security" not in names:
                    extra.append(("Strict-Transport-Security", "max-age=31536000"))
                headers = list(headers) + extra
            return start_response(status, headers, exc_info)
        return self.application(environ, _start)

app.wsgi_app = _MountedAppGuard(app.wsgi_app)

if __name__ == "__main__":
               
    # SALARY_HOST defaults to 0.0.0.0 (LAN reachable); set SALARY_HOST=127.0.0.1 to restrict to this machine / a reverse proxy.
    app.run(host=os.environ.get("SALARY_HOST", "0.0.0.0"), port=int(os.environ.get("SALARY_PORT", "8509")), debug=False, use_reloader=False)
