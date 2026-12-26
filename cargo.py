from flask import (
    Flask,
    render_template_string,
    request,
    redirect,
    url_for,
    send_file,
    jsonify,
    g,
)
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

_MODULE_STEM = os.path.splitext(os.path.basename(__file__))[0]
WORK_ID = _MODULE_STEM
WORK_TITLE = "散工"

app = Flask(__name__)
app.secret_key = os.urandom(24)

app.config["SESSION_COOKIE_NAME"] = f"{WORK_ID}_session"
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
app.config["MAX_FORM_MEMORY_SIZE"] = 64 * 1024

def _env_bool(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")

# Only trust X-Forwarded-* when explicitly behind a trusted reverse proxy.
if _env_bool("SALARY_TRUST_PROXY"):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

app.jinja_env.globals.update(enumerate=enumerate)
app.jinja_env.filters["money"] = lambda v: f"{int(v or 0):,}"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JSON_DIR = os.path.join(BASE_DIR, "json")
DATA_FILE = os.path.join(JSON_DIR, f"{_MODULE_STEM}.json")
DATA_BACKUP_FILE = DATA_FILE + ".bak"
DATA_CORRUPT_FILE = DATA_FILE + ".corrupt"
CONFIG_FILE = os.path.join(JSON_DIR, "config.json")
PAID_REPORT_DIR = os.path.join(BASE_DIR, "export")

# Generic manifest for the portal coordinator: only generic hooks and
# flags live here; identity (id, title, mount, data file) is supplied
# by the portal at runtime via configure_work()/set_data_file().
PORTAL_APP = {
    "prefix_rewrite": True,
    "pane_frameless": True,
    "app_attr": "app",
    "set_data_file_attr": "set_data_file",
    "configure_attr": "configure_work",
    "set_work_title_attr": "set_work_title",
    "public_paths": ("/calendar.ics", "/cyberpunk2077.jpg"),
}

CALENDAR_SECRET_FILE = os.path.join(JSON_DIR, f".{WORK_ID}_calendar_secret")
_CALENDAR_STATE_FILE = os.path.join(JSON_DIR, f".{WORK_ID}_calendar_feed_state.json")

_WORK_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

def set_work_title(title):
    global WORK_TITLE
    cleaned = " ".join(str(title or "").split()).strip()
    WORK_TITLE = cleaned[:40] if cleaned else "散工"

def configure_work(work_id, title):
    """Portal coordinator hook: set this job's id and display title.

    A valid id also renames the session cookie and the calendar
    secret/state files; the data file follows the id only while it is
    still the module-stem default (a path set via set_data_file() is
    never overridden). An invalid id keeps the current one.
    """
    global WORK_ID, DATA_FILE, DATA_BACKUP_FILE, DATA_CORRUPT_FILE
    global DATA_LOCK_FILE, CALENDAR_SECRET_FILE, _CALENDAR_STATE_FILE
    candidate = str(work_id or "").strip()
    if _WORK_ID_RE.fullmatch(candidate):
        default_data = os.path.join(JSON_DIR, f"{_MODULE_STEM}.json")
        id_data = os.path.join(JSON_DIR, f"{WORK_ID}.json")
        WORK_ID = candidate
        try:
            app.config["SESSION_COOKIE_NAME"] = f"{WORK_ID}_session"
        except Exception:
            pass
        CALENDAR_SECRET_FILE = os.path.join(JSON_DIR, f".{WORK_ID}_calendar_secret")
        _CALENDAR_STATE_FILE = os.path.join(
            JSON_DIR, f".{WORK_ID}_calendar_feed_state.json")
        if DATA_FILE in (default_data, id_data):
            DATA_FILE = os.path.join(JSON_DIR, f"{WORK_ID}.json")
            DATA_BACKUP_FILE = DATA_FILE + ".bak"
            DATA_CORRUPT_FILE = DATA_FILE + ".corrupt"
            DATA_LOCK_FILE = DATA_FILE + ".lock"
    set_work_title(title)

def set_data_file(path):
    """Portal coordinator hook: point data + derived files at path."""
    global DATA_FILE, DATA_BACKUP_FILE, DATA_CORRUPT_FILE, DATA_LOCK_FILE
    DATA_FILE = path
    DATA_BACKUP_FILE = path + ".bak"
    DATA_CORRUPT_FILE = path + ".corrupt"
    DATA_LOCK_FILE = path + ".lock"

def _ensure_private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass

_ensure_private_dir(JSON_DIR)
try:
    _ensure_private_dir(PAID_REPORT_DIR)
except OSError:
    pass
DEFAULT_HOURS = 10
DEFAULT_RATE = 75
WEEKDAY_CN = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
WEEKDAY_EXCEL = ["一", "二", "三", "四", "五", "六", "日"]

PORTAL_ACCESS_COOKIE = "portal_access"
PORTAL_SECRET = os.environ.get("IFRAME_SECRET_KEY", "")
CSRF_COOKIE = "csrf_token"
_CSRF_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_INT_RE = re.compile(r"^-?\d+$")
_DECIMAL_RE = re.compile(r"^\+?(?:\d+(?:\.\d*)?|\.\d+)$")
# Custom notes may contain ordinary punctuation (& ' " < > etc.);
# only control characters are rejected. Templates escape the note.
_NOTE_BAD_RE = re.compile(r"[\x00-\x1f\x7f]")
ALLOWED_NOTES = ("null", "Paid", "Off", "Cut")

def _read_config():
    """Return config dict, {} if absent, None if present but unreadable/invalid."""
    if not os.path.exists(CONFIG_FILE):
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) else None

def _coerce_version(value):
    """Version int from an int / integral float / digit string, else None.

    index.py coerces auth_version with int(), so a config value stored
    as the string "2" still issues version-2 tokens; accept it here too
    instead of rejecting every portal token.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and re.fullmatch(r"\d{1,7}", value.strip()):
        value = int(value.strip())
    if not isinstance(value, int) or not 1 <= value <= 1000000:
        return None
    return value

def _config_versions():
    """(auth_version, calendar_version) or None to fail closed."""
    cfg = _read_config()
    if cfg is None:
        return None
    out = []
    for key in ("auth_version", "calendar_version"):
        v = _coerce_version(cfg.get(key, 1))
        if v is None:
            return None
        out.append(v)
    return tuple(out)

def _portal_secret_ok():
    return isinstance(PORTAL_SECRET, str) and len(PORTAL_SECRET) >= 32

def _portal_access_valid():
    # One format everywhere (portal and job apps): exp.version.hmac, hmac =
    # HMAC-SHA256(portal secret, "salary-portal:{exp}.{version}").
    # Legacy/other-variant tokens are rejected so auth_version revokes.
    token = request.cookies.get(PORTAL_ACCESS_COOKIE, "")
    if not token or not _portal_secret_ok():
        return False
    versions = _config_versions()
    if versions is None:
        return False
    auth_version = versions[0]
    try:
        token.encode("ascii")
        parts = token.split(".")
        if len(parts) != 3:
            return False
        exp_str, version_str, sig = parts
        if not exp_str.isdigit() or not version_str.isdigit():
            return False
        if len(exp_str) > 12 or len(version_str) > 7:
            return False
        if len(sig) != 64 or any(c not in "0123456789abcdef" for c in sig):
            return False
        exp, version = int(exp_str), int(version_str)
    except (ValueError, UnicodeEncodeError):
        return False
    now = int(time.time())
    # Cap token lifetime at 31 days (index issues at most 30 days), so a
    # leaked/forged far-future expiry is never honoured.
    if version != auth_version or exp <= now or exp > now + 31 * 24 * 60 * 60:
        return False
    expected = hmac.new(PORTAL_SECRET.encode(),
                        f"salary-portal:{exp}.{version}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode("ascii"), expected.encode("ascii"))

def _host_allowed():
    raw = os.environ.get("SALARY_ALLOWED_HOSTS", "").strip()
    if not raw:
        return True
    host = (request.host or "").strip().lower()
    hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    for entry in raw.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if entry.startswith("*."):
            if hostname.endswith(entry[1:]) and hostname != entry[2:]:
                return True
        elif host == entry or hostname == entry:
            return True
    return False

def _origin_ok():
    # CSRF token is primary; Origin and Referer, when present, must each
    # match Host, and a cross-site fetch is rejected outright. Scheme is
    # not compared: a TLS-terminating proxy may present http internally
    # unless SALARY_TRUST_PROXY=1 is set. Host must match.
    fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
        return False
    if fetch_site == "same-origin":
        # Browser-generated fetch metadata cannot be spoofed by a web
        # attacker; a Host/Origin port or proxy-host difference behind
        # Nginx Proxy Manager must not reject a genuine same-origin post.
        # The CSRF token check below still applies.
        return True
    for header in ("Origin", "Referer"):
        value = request.headers.get(header, "").strip()
        if not value:
            continue
        if len(value) > 2048:
            return False
        try:
            value.encode("ascii")
            parsed = urlsplit(value)
        except (ValueError, UnicodeEncodeError):
            return False
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if parsed.username or parsed.password or parsed.fragment:
            return False
        origin_host = (parsed.hostname or "").lower().rstrip(".")
        hosts = {(request.host or "").lower().rsplit(":", 1)[0].rstrip(".")}
        forwarded = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip().lower()
        if forwarded:
            hosts.add(forwarded.rsplit(":", 1)[0].rstrip("."))
        if origin_host not in hosts:
            return False
        if header == "Origin" and (parsed.path not in ("", "/") or parsed.query):
            return False
    return True

def _csrf_cookie_values():
    """All csrf_token cookie values sent, in header order.

    Legacy duplicates (a legacy mount-path duplicate from before the
    shared path=/ cookie,
    or a Secure + non-Secure pair from proxy scheme changes) make the
    browser send two values: JS document.cookie reads the first, while
    request.cookies may surface another. Accepting a supplied token that
    matches any cookie the browser actually sent keeps double-submit
    protection (an attacker site cannot read either value) without
    rejecting genuine posts."""
    values = []
    for part in (request.headers.get("Cookie", "") or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == CSRF_COOKIE and value and value not in values:
            values.append(value)
    return values

def _csrf_ok():
    field = request.form.get(CSRF_COOKIE, "") or request.headers.get("X-CSRF-Token", "")
    if not _CSRF_RE.match(field or ""):
        return False
    return any(_CSRF_RE.match(v) and hmac.compare_digest(v.encode("ascii"), field.encode("ascii"))
               for v in _csrf_cookie_values())

@app.context_processor
def _inject_csrf_token():
    values = [v for v in _csrf_cookie_values() if _CSRF_RE.match(v)]
    if values:
        return {"csrf_token": values[0]}
    token = getattr(g, "csrf_token_to_set", None)
    if not token:
        token = secrets.token_urlsafe(32)
        g.csrf_token_to_set = token
    return {"csrf_token": token}

@app.before_request
def require_portal_login():
    if not _host_allowed():
        return "Bad host.", 400
    # Cyberpunk 背景圖是公開的裝飾圖片，不含薪資資料，免登入都可以載入。
    # /calendar.ics 由 route 入面嘅 token 把關，俾日曆 App 訂閱同步用。
    exempt = request.path in ("/cyberpunk2077.jpg", "/calendar.ics")
    if not exempt and not _portal_access_valid():
        return "需要先由 iframe.py 登入。", 401
    if request.method == "POST":
        if not _origin_ok():
            return "Bad origin.", 403
        if not _csrf_ok():
            return "CSRF check failed（請求驗證失敗），請重新整理頁面再試。", 403
    return None

@app.after_request
def _security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdn.plot.ly; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "img-src 'self' data: blob:; font-src 'self' data: https://cdn.jsdelivr.net; "
        "connect-src 'self'; worker-src 'self' blob:; object-src 'none'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
    )
    if request.is_secure:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.path == "/cyberpunk2077.jpg":
        resp.headers["Cache-Control"] = "public, max-age=3600"
    else:
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Pragma"] = "no-cache"
    # Double-submit CSRF cookie, one name/path in all apps
    # (csrf_token, path=/) so portal and job frames share it; JS reads
    # it at submit time. Only set when missing/invalid -- never overwrite a
    # valid token another frame may be using. Expire any legacy
    # mount-path duplicate so browsers stop sending two csrf_token cookies.
    if request.script_root:
        # Delete both Secure variants: a legacy Secure cookie is not
        # reliably removed by an insecure deletion behind a proxy.
        for secure_flag in (True, False):
            resp.delete_cookie(CSRF_COOKIE, path=request.script_root,
                               samesite="Lax", secure=secure_flag)
    if request.path not in ("/cyberpunk2077.jpg", "/calendar.ics") and _portal_access_valid():
        values = [v for v in _csrf_cookie_values() if _CSRF_RE.match(v)]
        token_to_set = getattr(g, "csrf_token_to_set", None)
        if token_to_set and not values:
            resp.set_cookie(
                CSRF_COOKIE, token_to_set, max_age=30 * 24 * 60 * 60,
                path="/", secure=bool(request.is_secure),
                httponly=False, samesite="Lax",
            )
        elif len(values) > 1:
            # Canonicalise duplicates onto the shared path=/ cookie.
            resp.set_cookie(
                CSRF_COOKIE, values[0], max_age=30 * 24 * 60 * 60,
                path="/", secure=bool(request.is_secure),
                httponly=False, samesite="Lax",
            )
        elif not values:
            resp.set_cookie(
                CSRF_COOKIE, secrets.token_urlsafe(32),
                max_age=30 * 24 * 60 * 60,
                path="/", secure=bool(request.is_secure),
                httponly=False, samesite="Lax",
            )
    return resp

@app.errorhandler(413)
def _too_large(_e):
    return "Request too large.", 413

# --- data storage: lock + atomic write + backup + 0600 ---
_data_thread_lock = threading.RLock()
_data_lock_state = threading.local()
DATA_LOCK_FILE = DATA_FILE + ".lock"

@contextmanager
def _data_lock():
    with _data_thread_lock:
        depth = getattr(_data_lock_state, "depth", 0)
        if depth:
            _data_lock_state.depth = depth + 1
            try:
                yield
            finally:
                _data_lock_state.depth = depth
            return
        _ensure_private_dir(JSON_DIR)
        fd = os.open(DATA_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.chmod(DATA_LOCK_FILE, 0o600)
            except OSError:
                pass
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            _data_lock_state.depth = 1
            try:
                yield
            finally:
                _data_lock_state.depth = 0
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

def _validate_date_str(value):
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValueError("日期格式必須為 YYYY-MM-DD。")
    value = value.strip()
    try:
        d = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("日期無效。")
    if not 2000 <= d.year <= 2100:
        raise ValueError("日期年份必須介乎 2000 至 2100。")
    return d

def _validate_note(note):
    if not isinstance(note, str):
        raise ValueError("備註無效。")
    note = note.strip()
    if len(note) > 100 or _NOTE_BAD_RE.search(note):
        raise ValueError("備註最多 100 字，且不可包含控制字元。")
    for allowed in ALLOWED_NOTES:
        if note.lower() == allowed.lower():
            return allowed
    # An empty note is a legitimate legacy value, distinct from "null".
    return note

def _clean_number(value):
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value

def _display_number(value):
    value = _clean_number(round(float(value), 6))
    return str(value)

def _coerce_number(value, hi):
    """Stored hours/rate as int/float, or None if not a usable number.

    Decimal values and numeric strings from legacy files are accepted;
    booleans, NaN/infinity, negatives and absurd magnitudes are not.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
    elif isinstance(value, str) and _DECIMAL_RE.match(value.strip()):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or not 0 <= number <= hi:
        return None
    return _clean_number(number)

def _validate_number(value, lo, hi, label):
    number = _coerce_number(value, hi)
    if number is None or number < lo:
        raise ValueError(f"{label}必須介乎 {_display_number(lo)} 至 {_display_number(hi)}。")
    return number

def _stored_date(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _DATE_RE.match(text):
        return None
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    return text

def _json_safe(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)

def _salvage_record(record):
    """Normalised copy of a stored record, or None if unusable.

    Lenient on purpose: decimal hours/rate, hours above the 24-hour
    form cap (e.g. a legacy 30), an empty/missing/null note, numeric
    strings and unknown extra keys are all preserved. Only a record
    with no real date or no usable hours/rate is dropped, and the
    original file is preserved to .corrupt before any overwrite.
    """
    if not isinstance(record, dict):
        return None
    date_text = _stored_date(record.get("date"))
    if date_text is None:
        return None
    hours = _coerce_number(record.get("hours", 0), 100000)
    rate = _coerce_number(record.get("rate", 0), 1000000)
    if hours is None or rate is None:
        return None
    note = record.get("note", "")
    if note is None:
        note = ""
    elif not isinstance(note, str):
        if isinstance(note, bool) or not isinstance(note, (int, float)) \
                or not math.isfinite(float(note)):
            return None
        note = str(_clean_number(float(note)))
    if len(note) > 10000:
        return None
    out = {str(k): _json_safe(v) for k, v in record.items()}
    out.update({"date": date_text, "hours": hours, "rate": rate, "note": note})
    return out

def _salvage_data(data):
    """(records, clean) for a parsed list, or (None, False).

    Every salvageable record is kept, including duplicate dates.
    clean is False when anything had to be dropped/coerced or a date
    repeats, meaning the original bytes must be preserved to .corrupt
    before the file is overwritten.
    """
    if not isinstance(data, list):
        return None, False
    records = []
    seen = set()
    clean = True
    for record in data:
        salvaged = _salvage_record(record)
        if salvaged is None:
            clean = False
            continue
        if salvaged["date"] in seen:
            clean = False
        seen.add(salvaged["date"])
        if salvaged != record:
            clean = False
        records.append(salvaged)
    return records, clean

def _validate_record(record, strict=True):
    if strict:
        if not isinstance(record, dict):
            raise ValueError("記錄格式無效。")
        _validate_date_str(record.get("date"))
        _validate_number(record.get("hours"), 0, 24, "工時")
        _validate_number(record.get("rate"), 0, 10000, "時薪")
        _validate_note(record.get("note", ""))
        return record
    salvaged = _salvage_record(record)
    if salvaged is None:
        raise ValueError("記錄格式無效。")
    return salvaged

def _validate_data(data):
    records, _clean = _salvage_data(data)
    if records is None or len(records) != len(data):
        raise ValueError("資料格式無效。")
    return records

def _parse_data_raw(raw):
    """(records_or_None, clean, had_entries) for raw file bytes."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, False, bool(raw.strip())
    if not isinstance(data, list):
        return None, False, True
    records, clean = _salvage_data(data)
    return records, clean, bool(data)

def _salvage_objects_raw(raw):
    """Complete record objects from a syntactically corrupt file."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []
    decoder = json.JSONDecoder()
    records = []
    idx = 0
    attempts = 0
    while idx < len(text) and attempts < 200000:
        start = text.find("{", idx)
        if start < 0:
            break
        attempts += 1
        try:
            obj, end = decoder.raw_decode(text[start:])
        except ValueError:
            idx = start + 1
            continue
        salvaged = _salvage_record(obj) if isinstance(obj, dict) else None
        if salvaged is not None:
            records.append(salvaged)
        idx = start + max(end, 1)
    return records

def _read_raw(path):
    """File bytes, None if absent; other OSErrors propagate."""
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None

def _read_data_file(path):
    raw = _read_raw(path)
    if raw is None:
        raise FileNotFoundError(path)
    records, _clean, _had = _parse_data_raw(raw)
    if records is None:
        raise ValueError("資料格式無效。")
    return records

def load_data():
    with _data_lock():
        for path in (DATA_FILE, DATA_BACKUP_FILE):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        try:
            main_raw = _read_raw(DATA_FILE)
        except OSError:
            main_raw = None
            main_unreadable = True
        else:
            main_unreadable = False
        if main_raw is None and not main_unreadable:
            return []
        if main_raw is not None:
            records, _clean, had_entries = _parse_data_raw(main_raw)
            # A readable list is salvaged record by record; never fall
            # back to the older backup just because some legacy records
            # are decimal, duplicated or invalid. An empty list is a
            # legitimate "all deleted" state, not corruption.
            if records is not None and (records or not had_entries):
                return records
        # Corrupt / unreadable / nothing salvageable: backup first,
        # then complete objects salvaged from the corrupt main file.
        backup_records = None
        try:
            backup_raw = _read_raw(DATA_BACKUP_FILE)
        except OSError:
            backup_raw = None
        if backup_raw is not None:
            backup_records, _clean, _had = _parse_data_raw(backup_raw)
            if backup_records:
                return backup_records
        if main_raw:
            salvaged = _salvage_objects_raw(main_raw)
            if salvaged:
                return salvaged
        if backup_records is not None:
            return backup_records
        if backup_raw:
            salvaged = _salvage_objects_raw(backup_raw)
            if salvaged:
                return salvaged
        return []

def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass

def _preserve_corrupt(path, raw):
    """Keep raw bytes at <path>.corrupt before overwriting path.

    An existing identical copy is reused; a different earlier copy is
    never overwritten (a timestamped sibling is written instead).
    Raises OSError on failure so the caller aborts the overwrite
    rather than silently losing the original data.
    """
    base = path + ".corrupt"
    try:
        existing = _read_raw(base)
    except OSError:
        existing = b"\0unreadable"
    if existing == raw:
        return base
    candidate = base if existing is None else \
        f"{base}.{datetime.now():%Y%m%d%H%M%S%f}"
    for attempt in range(100):
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            candidate = f"{base}.{datetime.now():%Y%m%d%H%M%S%f}.{attempt}"
            continue
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise
        _fsync_dir(os.path.dirname(candidate) or ".")
        return candidate
    raise OSError("無法保留損壞的資料檔備份。")

def _atomic_write_json(path, data):
    fd, tmp = _mkstemp_private(os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_dir(os.path.dirname(path) or ".")
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)

def _mkstemp_private(directory):
    import tempfile
    _ensure_private_dir(directory)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    os.chmod(tmp, 0o600)
    return fd, tmp

def save_data(data):
    records = _validate_data(data)
    with _data_lock():
        _ensure_private_dir(JSON_DIR)
        main_raw = _read_raw(DATA_FILE)
        if main_raw is not None:
            previous, clean, _had = _parse_data_raw(main_raw)
            if clean and previous is not None:
                # Normal generation roll: previous main becomes .bak.
                # Preserve a corrupt .bak first so it is not lost either.
                backup_raw = _read_raw(DATA_BACKUP_FILE)
                if backup_raw is not None:
                    _b_records, backup_clean, _b_had = _parse_data_raw(backup_raw)
                    if not backup_clean:
                        _preserve_corrupt(DATA_BACKUP_FILE, backup_raw)
                _atomic_write_json(DATA_BACKUP_FILE, previous)
            else:
                # Corrupt/legacy main: preserve its exact bytes to
                # .corrupt before overwriting, and leave .bak untouched
                # as the older recovery copy. If preservation fails,
                # _preserve_corrupt raises and main is not overwritten.
                _preserve_corrupt(DATA_FILE, main_raw)
        _atomic_write_json(DATA_FILE, records)

def resolve_note_form(form, allowed=ALLOWED_NOTES):
    choice = form.get("note_type")
    if choice is None:
        return _validate_note(str(form.get("note", "")))
    choice = str(choice).strip()
    if choice.lower() == "other":
        return _validate_note(str(form.get("custom_note", "")))
    allowed_map = {str(x).lower(): str(x) for x in allowed}
    if choice.lower() not in allowed_map:
        raise ValueError("備註選項無效。")
    return allowed_map[choice.lower()]

def _parse_number_field(form, name, lo, hi, label):
    raw = str(form.get(name, "")).strip()
    if not _DECIMAL_RE.match(raw):
        raise ValueError(f"{label}必須為數字（可含小數）。")
    return _validate_number(float(raw), lo, hi, label)

# Backwards-compatible name; decimal values are accepted now.
_parse_int_field = _parse_number_field

def _record_from_form(form, max_hours=24, max_rate=10000, allow_legacy_date=None):
    # New records cap hours at 24; editing a legacy record passes its
    # original hours/rate as the cap so e.g. 30h can be kept unchanged.
    raw_date = str(form.get("date", "")).strip()
    if allow_legacy_date and raw_date == allow_legacy_date and _stored_date(raw_date) is not None:
        d = datetime.strptime(raw_date, "%Y-%m-%d").date()
    else:
        d = _validate_date_str(raw_date)
    note = resolve_note_form(form, ALLOWED_NOTES)
    hours = _parse_number_field(form, "hours", 0, max_hours, "工時")
    rate = _parse_number_field(form, "rate", 0, max_rate, "時薪")
    return {"date": d.isoformat(), "hours": hours, "rate": rate, "note": note}

def calc_record(r):
    if not isinstance(r, dict):
        return 0, 0
    if str(r.get("note", "")).strip().lower() in ("off", "cut"):
        return 0, 0
    hours = _coerce_number(r.get("hours", 0), 100000)
    rate = _coerce_number(r.get("rate", 0), 1000000)
    if hours is None or rate is None:
        return 0, 0
    pay = int(Decimal(str(hours)) * Decimal(str(rate)))
    if pay == 0:
        return 0, 0
    return hours, pay


# --- Calendar app sync (ICS subscription feed) ---
# Work days only: a record counts as work exactly as elsewhere in this
# app (hours > 0 and pay > 0, so Off/Cut records and days with no record
# produce no event). The phone calendar therefore only shows work
# days. The feed is protected by a token derived from an independent
# secret (json/.{WORK_ID}_calendar_secret, provisioned by the portal);
# the subscription URL is shown in the export area after
# portal login, and calendar apps poll it to stay in sync.

def _calendar_secret():
    """Independent secret: the {WORK_ID}_CALENDAR_SECRET env var (>=32)
    or the json/.{WORK_ID}_calendar_secret file provisioned by the
    portal at startup.
    None = fail closed. Never derived from the portal secret and never
    read from config.json, legacy derived-token subscriptions are still
    accepted by _calendar_token_ok while calendar_version is 1."""
    versions = _config_versions()
    if versions is None:
        return None
    secret = os.environ.get(f"{WORK_ID.upper()}_CALENDAR_SECRET", "")
    if len(secret) < 32:
        secret = ""
        try:
            if os.path.isfile(CALENDAR_SECRET_FILE) and not os.path.islink(CALENDAR_SECRET_FILE):
                with open(CALENDAR_SECRET_FILE, "r", encoding="utf-8") as f:
                    secret = f.read(512).strip()
        except OSError:
            return None
    if len(secret) < 32 or secret == PORTAL_SECRET:
        return None
    return secret.encode()

def _calendar_feed_token():
    versions = _config_versions()
    secret = _calendar_secret()
    if versions is None or secret is None:
        return ""
    calendar_version = versions[1]
    digest = hmac.new(
        secret, f"calendar-feed-{WORK_ID}:v{calendar_version}".encode(), hashlib.sha256
    ).hexdigest()
    return f"v{calendar_version}.{digest}"

def _ics_escape(text):
    return (str(text).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\n", "\\n"))

def _ics_fold(line):
    # RFC 5545: fold long lines at 75 octets without splitting UTF-8.
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode("utf-8")) > 75:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return "\r\n".join(out)

def _calendar_token_ok(provided):
    """Current token (either message pattern, so subscriptions issued
    under the legacy pattern keep updating), plus the
    pre-security-update portal-secret legacy token while
    calendar_version is still 1. Bumping calendar_version revokes all
    of them, so existing subscriptions need no re-subscribing."""
    if not provided or len(provided) > 128:
        return False
    try:
        provided_b = provided.encode("ascii")
    except UnicodeEncodeError:
        return False
    expected = _calendar_feed_token()
    if expected and hmac.compare_digest(provided_b, expected.encode("ascii")):
        return True
    versions = _config_versions()
    if versions is None:
        return False
    # Legacy message pattern from before the patterns were unified.
    secret = _calendar_secret()
    if secret is not None:
        alt_digest = hmac.new(
            secret, f"{WORK_ID}-calendar-feed:v{versions[1]}".encode(),
            hashlib.sha256).hexdigest()
        if hmac.compare_digest(
                provided_b, f"v{versions[1]}.{alt_digest}".encode("ascii")):
            return True
    if versions[1] != 1:
        return False
    if not isinstance(PORTAL_SECRET, str) or not PORTAL_SECRET:
        return False
    legacy = hmac.new(PORTAL_SECRET.encode(), f"calendar-feed-{WORK_ID}".encode(),
                      hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(provided_b, legacy.encode("ascii"))


def _calendar_feed_state(content_key):
    """(sequence, modified_epoch) for this exact feed content.

    SEQUENCE must rise when an event changes or calendar clients may
    keep the old copy; it is persisted and bumped only when the work
    records (hence the events) actually change."""
    digest = hashlib.sha256(content_key.encode("utf-8")).hexdigest()
    state = {}
    try:
        with open(_CALENDAR_STATE_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            state = loaded
    except (OSError, ValueError):
        state = {}
    sequence = state.get("sequence")
    modified = state.get("modified")
    if (state.get("digest") == digest and isinstance(sequence, int)
            and sequence >= 1 and isinstance(modified, (int, float))):
        return sequence, float(modified)
    sequence = sequence + 1 if isinstance(sequence, int) and sequence >= 1 else 1
    modified = time.time()
    try:
        _ensure_private_dir(JSON_DIR)
        tmp = _CALENDAR_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"digest": digest, "sequence": sequence,
                        "modified": modified}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, _CALENDAR_STATE_FILE)
    except OSError:
        pass
    return sequence, modified

def _calendar_response(body, modified):
    from email.utils import formatdate
    from flask import Response
    etag = '"' + hashlib.sha256(body.encode("utf-8")).hexdigest() + '"'
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
        "Expires": "0",
        "ETag": etag,
        "Last-Modified": formatdate(modified, usegmt=True),
    }
    inm = request.headers.get("If-None-Match", "")
    candidates = [part.strip().removeprefix("W/") for part in inm.split(",")]
    if etag in candidates or "*" in candidates:
        return Response(status=304, headers=headers)
    resp = Response(body, mimetype="text/calendar; charset=utf-8")
    resp.headers.update(headers)
    return resp

@app.route("/calendar.ics")
def calendar_ics():
    import hmac
    from datetime import timezone
    from flask import Response
    if not _calendar_token_ok(request.args.get("token", "")):
        return "Not found.", 404
    work = {}
    for r in load_data():
        try:
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
            h, t = calc_record(r)
        except (KeyError, TypeError, ValueError):
            continue
        if h > 0 and t > 0:
            work[d] = max(work.get(d, 0), h)
    sequence, modified = _calendar_feed_state(
        json.dumps(sorted((d.isoformat(), h) for d, h in work.items())))
    stamp = datetime.fromtimestamp(modified, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Shift times (Asia/Hong_Kong): this job works 22:30 to
    # 08:30 the next day. Events are timed, not all-day.
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0",
             "PRODID:-//Salary Tool//Work Calendar//ZH-HK",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             "X-WR-CALNAME:" + _ics_escape(f"{WORK_TITLE} 返工"),
             "X-WR-TIMEZONE:Asia/Hong_Kong",
             "REFRESH-INTERVAL;VALUE=DURATION:PT15M",
             "X-PUBLISHED-TTL:PT15M",
             "BEGIN:VTIMEZONE",
             "TZID:Asia/Hong_Kong",
             "BEGIN:STANDARD",
             "DTSTART:19700101T000000",
             "TZOFFSETFROM:+0800",
             "TZOFFSETTO:+0800",
             "TZNAME:HKT",
             "END:STANDARD",
             "END:VTIMEZONE"]
    for d in sorted(work):
        lines += ["BEGIN:VEVENT",
                  "UID:%s-work-%s@salary-tool" % (WORK_ID, d.strftime("%Y%m%d")),
                  "DTSTAMP:" + stamp,
                  "LAST-MODIFIED:" + stamp,
                  "SEQUENCE:%d" % sequence,
                  "STATUS:CONFIRMED",
                  "TRANSP:OPAQUE",
                  "DTSTART;TZID=Asia/Hong_Kong:" + d.strftime("%Y%m%d") + "T223000",
                  "DTEND;TZID=Asia/Hong_Kong:" + (d + timedelta(days=1)).strftime("%Y%m%d") + "T083000",
                  "SUMMARY:" + _ics_escape(f"💼 {WORK_TITLE} 返工"),
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    body = "\r\n".join(_ics_fold(line) for line in lines) + "\r\n"
    resp = _calendar_response(body, modified)
    resp.headers["Content-Disposition"] = f'inline; filename="{WORK_ID}-work.ics"'
    return resp

app.jinja_env.globals.update(calendar_feed_token=_calendar_feed_token)

def get_pay_period(data=None, period="current"):
\
\
\
\
\
\
       
    today = date.today()
    data = data or []
    dated_records = []
    paid_dates = []

    for record in data:
        try:
            record_date = datetime.strptime(record.get("date", ""), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        dated_records.append(record_date)
        if str(record.get("note", "")).strip().lower() == "paid":
            paid_dates.append(record_date)

    paid_dates = sorted(set(paid_dates))
    earliest_date = min(dated_records) if dated_records else today

    if period == "previous":
        if not paid_dates:
                                          
            return today, today - timedelta(days=1)
        latest_paid = paid_dates[-1]
        previous_start = paid_dates[-2] + timedelta(days=1) if len(paid_dates) >= 2 else earliest_date
        return previous_start, latest_paid

    current_start = paid_dates[-1] + timedelta(days=1) if paid_dates else earliest_date
    return current_start, today

def get_display_period_start(start, records):
                                        
    positive_pay_dates = [d for d, values in records.items() if len(values) > 1 and values[1] > 0]
    return min(positive_pay_dates) if positive_pay_dates else start

def filter_period_records(data, period="current"):
    start, end = get_pay_period(data, period)
    records = {}
    total_h = total_t = work_days = 0
    if start > end:
        return start, end, records, total_h, total_t, work_days

    for r in data:
        try:
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        if start <= d <= end:
            h, t = calc_record(r)
                                  
            if t <= 0:
                continue
            if d in records:
                # Legacy duplicate dates: aggregate for display/totals
                # (both records stay in the data file).
                prev_h, prev_t, prev_note = records[d]
                records[d] = (_clean_number(round(prev_h + h, 6)),
                              prev_t + t, prev_note or r.get("note", ""))
            else:
                records[d] = (h, t, r.get("note", ""))
                if h > 0 and t > 0:
                    work_days += 1
            total_h += h
            total_t += t
    return start, end, records, _clean_number(round(total_h, 6)), total_t, work_days

def get_calendar_matrix(y, mo):
    first_day = date(y, mo, 1)
    next_month = date(y + 1, 1, 1) if mo == 12 else date(y, mo + 1, 1)
    last_day = next_month - timedelta(days=1)
    start_wday = (first_day.weekday() + 1) % 7
    cal = []
    current_week = [0] * 7
    slot = start_wday
    for d_num in range(1, last_day.day + 1):
        current_week[slot] = d_num
        slot += 1
        if slot == 7:
            cal.append(current_week)
            current_week = [0] * 7
            slot = 0
    if slot > 0:
        cal.append(current_week)
    return cal

def generate_excel(data, period="current"):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, PatternFill, Border, Side, Font

    start_date, end_date, records, total_h, total_t, work_days = (
        filter_period_records(data, period)
    )
    start_date = get_display_period_start(start_date, records)
    wb = Workbook()
    ws = wb.active
    ws.title = "工資表"
    ws.column_dimensions["A"].width = 18
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 30
    center = Alignment(horizontal="center", vertical="center")
    border = Border(
        left=Side(style="thin"),
        right=Side(style="thin"),
        top=Side(style="thin"),
        bottom=Side(style="thin"),
    )

    def set_cell(cell, value, bg=None):
        c = ws[cell]
        c.value = value
        c.alignment = center
        c.border = border
        if bg:
            c.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")

    row = 1
    ws.merge_cells(f"A{row}:D{row}")
    ws[f"A{row}"] = f"出糧週期工資表（{start_date} ～ {end_date}）"
    ws[f"A{row}"].alignment = center
    ws[f"A{row}"].font = Font(size=14, bold=True)
    row += 2
    set_cell(f"A{row}", "工作日數", "E8F5E9")
    set_cell(f"B{row}", work_days)
    set_cell(f"C{row}", "總工資", "E8F5E9")
    set_cell(f"D{row}", f"$ {int(total_t):,}", "FFF45C")
    row += 2
    for col, h in zip(["A", "B", "C", "D"], ["日期", "星期", "工時", "每日工資"]):
        set_cell(f"{col}{row}", h, "7ED957")
    row += 1
    for d in sorted(records.keys()):
        h, t, _ = records[d]
        values = [
            d.strftime("%m/%d"),
            f"星期{WEEKDAY_EXCEL[d.weekday()]}",
            _clean_number(round(h, 6)),
            f"$ {int(t):,}",
        ]
        for col, v in zip(["A", "B", "C", "D"], values):
            set_cell(f"{col}{row}", v)
        row += 1
    ws.merge_cells(f"A{row}:B{row}")
    set_cell(f"A{row}", f"總工時：{_display_number(total_h)}", "E3F2FD")
    ws.merge_cells(f"C{row}:D{row}")
    set_cell(f"C{row}", f"總工資：$ {int(total_t):,}", "FFF9C4")
    output = BytesIO()
    wb.save(output)
    return output.getvalue()

def generate_pdf(data, period="current"):
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.lib.styles import getSampleStyleSheet

    FONT_NAME = "MSung-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(FONT_NAME))
    start, end, records, _, total_pay, work_days = filter_period_records(data, period)
    start = get_display_period_start(start, records)
    rows = [["Date", "Day", "Hours", "Daily Pay"]]
    for d in sorted(records.keys()):
        h, p, _ = records[d]
        if h > 0:
            rows.append(
                [d.strftime("%m/%d"), d.strftime("%a"), _display_number(h), f"$ {int(p):,}"]
            )
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    styles = getSampleStyleSheet()
    styles["Normal"].fontName = FONT_NAME
    elements = [
        Paragraph(f"Salary Report ({start} to {end})", styles["Normal"]),
        Paragraph(
            f"Working Days: {work_days} | Total Pay: $ {int(total_pay):,}",
            styles["Normal"],
        ),
        Table(
            rows,
            colWidths=[100] * 4,
            style=TableStyle([
                ("FONT", (0, 0), (-1, -1), FONT_NAME),
                ("GRID", (0, 0), (-1, -1), 1, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#7ED957")),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ]),
        ),
    ]
    doc.build(elements)
    return output.getvalue()

def generate_jpg(data, period="current"):
    from PIL import Image, ImageDraw, ImageFont

    start_date, end_date, records, _, total_t, work_days = filter_period_records(
        data, period
    )
    start_date = get_display_period_start(start_date, records)
    filtered_days = [
        d for d in sorted(records.keys()) if records[d][0] > 0 and records[d][1] > 0
    ]
    row_h = 55
    img_h = 240 + row_h * max(len(filtered_days), 1)
    font_path = os.path.join(BASE_DIR, "NotoSansCJK-Regular.ttc")
    try:
        font = ImageFont.truetype(font_path, 26)
    except Exception:
        font = ImageFont.load_default()
    img = Image.new("RGB", (760, img_h), "white")
    draw = ImageDraw.Draw(img)

    def draw_cell(x, y, w, h, text, bg="#FFFFFF", border="#000000"):
        draw.rectangle([x, y, x + w, y + h], fill=bg, outline=border)
        try:
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        except Exception:
            tw, th = 50, 20
        draw.text((x + (w - tw) // 2, y + (h - th) // 2), text, fill="black", font=font)

    x0, y = 20, 20
    draw.text(
        (x0, y),
        f"出糧週期工資表（{start_date} ～ {end_date}）",
        fill="black",
        font=font,
    )
    y += 60
    draw_cell(x0, y, 160, row_h, "工作日數", bg="#E8F5E9")
    draw_cell(x0 + 160, y, 120, row_h, str(work_days))
    draw_cell(x0 + 280, y, 160, row_h, "總工資", bg="#E8F5E9")
    draw_cell(x0 + 440, y, 260, row_h, f"$ {int(total_t):,}", bg="#FFF45C")
    y += row_h + 20
    col_w = [150, 150, 150, 250]
    x = x0
    for i, h_text in enumerate(["日期", "星期", "工時 (Hrs)", "每日工資"]):
        draw_cell(x, y, col_w[i], row_h, h_text, bg="#7ED957")
        x += col_w[i]
    y += row_h
    for d in filtered_days:
        h, t, _ = records[d]
        values = [
            d.strftime("%m/%d"),
            f"星期{WEEKDAY_EXCEL[d.weekday()]}",
            _display_number(h),
            f"$ {int(t):,}",
        ]
        x = x0
        for i, v in enumerate(values):
            draw_cell(x, y, col_w[i], row_h, v)
            x += col_w[i]
        y += row_h
    output = BytesIO()
    img.save(output, format="JPEG", quality=95)
    return output.getvalue()

@app.route("/cyberpunk2077.jpg")
def cyberpunk2077_background():
    bg_path = os.path.join(BASE_DIR, "cyberpunk2077.jpg")
    if not os.path.isfile(bg_path):
        return "Not found.", 404
    return send_file(bg_path, mimetype="image/jpeg", conditional=True)


@app.route("/get_language", methods=["GET"])
def get_language():
                                                                                 
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        lang = cfg.get("language", "zh-Hant")
    except (OSError, ValueError, TypeError):
        lang = "zh-Hant"
    if lang not in ("zh-Hant", "en", "th"):
        lang = "zh-Hant"
    return jsonify({"language": lang})

@app.route("/", methods=["GET", "POST"])
def index():
    msg = None
    msg_type = "success"
    status = 200

    if request.method == "POST":
        # Whole read-modify-write under one lock; validate everything
        # before saving so a bad request never partially applies.
        with _data_lock():
            data = load_data()
            action = request.form.get("action")
            try:
                if action == "add":
                    record = _record_from_form(request.form)
                    if any(r["date"] == record["date"] for r in data):
                        raise ValueError(f"該日期 ({record['date']}) 的記錄已存在！")
                    new_data = sorted(data + [record], key=lambda x: x["date"])
                    save_data(new_data)
                    data = new_data
                    msg = "成功新增記錄！"

                elif action == "copy":
                    source_date = _stored_date(
                        str(request.form.get("source_date", "")).strip())
                    if source_date is None:
                        raise ValueError("複製原有日期不正確。")
                    start_d = _validate_date_str(
                        str(request.form.get("target_start", "")).strip())
                    target_end_raw = str(request.form.get("target_end", "")).strip()
                    end_d = _validate_date_str(target_end_raw) if target_end_raw else start_d
                    if end_d < start_d:
                        raise ValueError("請選擇有效的複製日期範圍（結束日期不可早於開始日期）。")
                    if (end_d - start_d).days + 1 > 366:
                        raise ValueError("批量複製最多 366 日。")
                    source = next((r for r in data if r.get("date") == source_date), None)
                    if not source:
                        raise ValueError("找不到要複製的原有日期記錄！")
                    # Lenient: preserve legacy source values exactly
                    # (decimal/30h hours, decimal rate, empty note).
                    source = _salvage_record(source)
                    if source is None:
                        raise ValueError("原有記錄格式無效，無法複製。")
                    existing = {r.get("date") for r in data}
                    additions = []
                    overwritten = 0
                    day = start_d
                    while day <= end_d:
                        target_date = day.isoformat()
                        if target_date in existing:
                            overwritten += 1
                        copied = dict(source)
                        copied["date"] = target_date
                        additions.append(copied)
                        existing.add(target_date)
                        day += timedelta(days=1)
                    target_dates = {r["date"] for r in additions}
                    kept = [r for r in data if r.get("date") not in target_dates]
                    new_data = sorted(kept + additions, key=lambda x: x["date"])
                    save_data(new_data)
                    data = new_data
                    msg = (f"批量複製完成：新增 {len(additions) - overwritten} 日，"
                           f"覆蓋已有記錄 {overwritten} 日。")

                elif action in ("update", "delete"):
                    raw_index = str(request.form.get("index", "")).strip()
                    if not raw_index.isdigit():
                        raise ValueError("記錄索引無效。")
                    idx = int(raw_index)
                    original_date = _stored_date(
                        str(request.form.get("original_date", "")).strip())
                    if original_date is None:
                        raise ValueError("記錄日期不正確。")
                    if not 0 <= idx < len(data) or data[idx].get("date") != original_date:
                        raise ValueError("記錄已變更，請重新整理後再試。")
                    if action == "delete":
                        new_data = data[:idx] + data[idx + 1:]
                        save_data(new_data)
                        data = new_data
                        msg = "記錄已刪除。"
                        msg_type = "warning"
                    else:
                        original = _salvage_record(data[idx]) or {}
                        record = _record_from_form(
                            request.form,
                            max_hours=max(24, original.get("hours", 0)),
                            max_rate=max(10000, original.get("rate", 0)),
                            allow_legacy_date=original_date)
                        # Preserve any legacy extra keys on the record.
                        merged = dict(original)
                        merged.update(record)
                        record = merged
                        if record["note"].lower() in ("off", "cut"):
                            record["hours"] = 0
                            record["rate"] = 0
                        if record["date"] != original_date and any(
                                i != idx and r["date"] == record["date"]
                                for i, r in enumerate(data)):
                            raise ValueError(f"該日期 ({record['date']}) 的記錄已存在！")
                        new_data = list(data)
                        new_data[idx] = record
                        new_data.sort(key=lambda x: x["date"])
                        save_data(new_data)
                        data = new_data
                        msg = "記錄更新成功！"

                else:
                    raise ValueError("操作無效。")
            except ValueError as e:
                msg, msg_type, status = str(e), "warning", 400
            except OSError:
                msg, msg_type, status = "儲存失敗，請稍後再試。", "warning", 500
    else:
        data = load_data()

    selected_month = request.args.get("month", None)
    months = {}
    for r in data:
        try:
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        h, t = calc_record(r)
        key = d.strftime("%Y-%m")
        months.setdefault(key, {"days": {}, "hours": 0})
        note_val = str(r.get("note", "")).lower().strip()
        day_info = months[key]["days"].get(d.day)
        if day_info is None:
            months[key]["days"][d.day] = {
                "pay": int(t),
                "note": note_val,
                "hours": h,
            }
        else:
            day_info["pay"] += int(t)
            day_info["hours"] = _clean_number(round(day_info["hours"] + h, 6))
        months[key]["hours"] += h

    sorted_months = sorted(months.keys(), reverse=True)
    if not selected_month or selected_month not in months:
        selected_month = (
            sorted_months[0] if sorted_months else datetime.now().strftime("%Y-%m")
        )

    all_calendar_months = {}
    for m in sorted_months:
        y_m, mo_m = map(int, m.split("-"))
        cal_weeks_m = get_calendar_matrix(y_m, mo_m)
        total_pay_m = sum(int(day_info.get("pay", 0)) for day_info in months[m]["days"].values())
        all_calendar_months[m] = {
            "hours": _clean_number(round(months[m]["hours"], 6)),
            "total_pay": total_pay_m,
            "days": months[m]["days"],
            "cal": cal_weeks_m,
        }

    recent_calendar_months = {}
    older_calendar_months = {}
    for i, m in enumerate(sorted_months):
        if i < 2:
            recent_calendar_months[m] = all_calendar_months[m]
        else:
            older_calendar_months[m] = all_calendar_months[m]

    start, end, records_dict, total_h, total_t, work_days = filter_period_records(
        data, "current"
    )
    previous_start, previous_end, previous_records_dict, previous_total_h, previous_total_t, previous_work_days = filter_period_records(
        data, "previous"
    )
    start = get_display_period_start(start, records_dict)
    previous_start = get_display_period_start(previous_start, previous_records_dict)

    reversed_indexed_data = list(reversed(list(enumerate(data))))

    total_income = 0
    for r in data:
        _, pay = calc_record(r)
        total_income += int(pay)

    charts_html = None

    return render_template_string(
        HTML_TEMPLATE,
        data=data,
        reversed_indexed_data=reversed_indexed_data,
        sorted_months=sorted_months,
        selected_month=selected_month,
        months=months,
        recent_calendar_months=recent_calendar_months,
        older_calendar_months=older_calendar_months,
        start=start,
        end=end,
        records_dict=records_dict,
        total_h=total_h,
        total_t=total_t,
        work_days=work_days,
        previous_start=previous_start,
        previous_end=previous_end,
        previous_records_dict=previous_records_dict,
        previous_total_h=previous_total_h,
        previous_total_t=previous_total_t,
        previous_work_days=previous_work_days,
        msg=msg,
        msg_type=msg_type,
        charts=charts_html,
        total_income=total_income,
        WEEKDAY_CN=WEEKDAY_CN,
        now_date=date.today().strftime("%Y-%m-%d"),
        current_year=date.today().year,
        current_month=date.today().month,
        current_day=date.today().day,
        today_str=datetime.now().strftime("%Y-%m-%d"),
        work_title=WORK_TITLE,
    ), status

@app.route("/charts")
def charts():
                               
    data = load_data()
    selected_month = request.args.get("month", "")
    lang = request.args.get("lang", "zh-Hant")
    if lang not in ("zh-Hant", "en", "th"):
        lang = "zh-Hant"

    chart_labels = {
        "zh-Hant": {"正常返工": "正常返工", "放假 (Off)": "放假 (Off)", "被削班 (Cut)": "被削班 (Cut)", "狀態": "狀態", "天數": "天數"},
        "en": {"正常返工": "Working", "放假 (Off)": "Day Off", "被削班 (Cut)": "Cut", "狀態": "Status", "天數": "Days"},
        "th": {"正常返工": "ทำงานปกติ", "放假 (Off)": "วันหยุด", "被削班 (Cut)": "ลดกะ (Cut)", "狀態": "สถานะ", "天數": "จำนวนวัน"},
    }[lang]

    if not data:
        return jsonify({"charts": [], "total_income": 0, "prev_month_str": ""})

    import plotly.express as px

    status_all = {}
    month_status = {}
    total_income = 0

    for r in data:
        try:
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        note = str(r.get("note", "")).lower().strip()
        try:
            hours = float(r.get("hours", 0) or 0)
        except (TypeError, ValueError):
            hours = 0.0
        try:
            rate = float(r.get("rate", 0) or 0)
        except (TypeError, ValueError):
            rate = 0.0
        pay = hours * rate

        if note == "cut":
            status = "被削班 (Cut)"
        elif note == "off" or pay == 0 or hours == 0:
            status = "放假 (Off)"
        else:
            status = "正常返工"
            total_income += int(pay)

        status_all[status] = status_all.get(status, 0) + 1
        month = d.strftime("%Y-%m")
        month_status.setdefault(month, {})
        month_status[month][status] = month_status[month].get(status, 0) + 1

    if not selected_month or selected_month not in month_status:
        selected_month = max(month_status) if month_status else date.today().strftime("%Y-%m")

    curr_date = datetime.strptime(selected_month + "-01", "%Y-%m-%d")
    prev_date = curr_date.replace(day=1) - timedelta(days=1)
    prev_month_str = prev_date.strftime("%Y-%m")

    color_map = {
        "正常返工": "#00F5D4",
        "放假 (Off)": "#00A6FB",
        "被削班 (Cut)": "#FF2E88",
    }

    def make_pie(status_counts):
                                                                            
        rows = [{chart_labels["狀態"]: chart_labels.get(k, k), chart_labels["天數"]: v} for k, v in status_counts.items()]
        translated_colors = {chart_labels.get(k, k): v for k, v in color_map.items()}
        fig = px.pie(
            rows,
            names=chart_labels["狀態"],
            values=chart_labels["天數"],
            color=chart_labels["狀態"],
            color_discrete_map=translated_colors,
            hole=0.3,
        )
        fig.update_layout(
            template="plotly_dark",
            paper_bgcolor="rgba(3, 8, 24, 0.18)",
            plot_bgcolor="rgba(3, 8, 24, 0.08)",
            font=dict(color="#B8F7FF", family="Orbitron, Rajdhani, Arial, sans-serif"),
            margin=dict(t=26, b=38, l=24, r=24),
            height=280,
            legend=dict(
                orientation="h",
                yanchor="bottom",
                y=-0.35,
                xanchor="center",
                x=0.5,
                font=dict(color="#9CFBFF", size=11),
                bgcolor="rgba(0, 12, 30, 0.48)",
                bordercolor="rgba(0, 245, 212, 0.38)",
                borderwidth=1,
            ),
        )
        fig.update_traces(
            textinfo="label+percent+value",
            textfont=dict(size=12, color="#FFFFFF", family="Orbitron, Rajdhani, Arial, sans-serif"),
            pull=[0.055] * len(rows),
            rotation=18,
            sort=False,
            marker=dict(line=dict(color="#07152F", width=3)),
            hovertemplate="<b>%{label}</b><br>數量：%{value}<br>比例：%{percent}<extra></extra>",
        )
        return fig.to_json()

    chart_json = [make_pie(status_all)]
    chart_json.append(make_pie(month_status[selected_month]) if selected_month in month_status else None)
    chart_json.append(make_pie(month_status[prev_month_str]) if prev_month_str in month_status else None)

    return jsonify({
        "charts": chart_json,
        "total_income": total_income,
        "prev_month_str": prev_month_str,
        "selected_month": selected_month,
    })

_export_hits = {}
_export_hits_lock = threading.Lock()
_export_recent = {}

def _export_rate_ok():
    now = time.time()
    key = request.remote_addr or "unknown"
    with _export_hits_lock:
        hits = _export_hits.setdefault(key, deque())
        while hits and hits[0] < now - 600:
            hits.popleft()
        if len(hits) >= 30:
            return False
        hits.append(now)
        return True

def _export_quota_ok():
    try:
        max_files = int(os.environ.get("SALARY_EXPORT_MAX_FILES", "500"))
        max_bytes = int(os.environ.get("SALARY_EXPORT_MAX_BYTES", str(200 * 1024 * 1024)))
    except ValueError:
        max_files, max_bytes = 500, 200 * 1024 * 1024
    if not os.path.isdir(PAID_REPORT_DIR):
        return True
    count = total = 0
    for name in os.listdir(PAID_REPORT_DIR):
        path = os.path.join(PAID_REPORT_DIR, name)
        if os.path.isfile(path):
            count += 1
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
    return count < max_files and total < max_bytes

def archive_export(content, filename):
    _ensure_private_dir(PAID_REPORT_DIR)
    stem, ext = os.path.splitext(filename)
    candidate = filename
    while True:
        path = os.path.join(PAID_REPORT_DIR, candidate)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            candidate = f"{stem}_{datetime.now():%Y%m%d_%H%M%S_%f}{ext}"
            continue
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        return path


@app.route("/export/<file_type>", methods=["POST"])
def export_file(file_type):
    if file_type not in ("excel", "pdf", "jpg"):
        return "Not found.", 404
    period = request.form.get("period", "current")
    if period not in ("current", "previous"):
        return "Bad period.", 400
    if not _export_rate_ok():
        return "Too many exports, please wait.", 429
    data = load_data()
    start_dl, end_dl, export_records, _, _, _ = filter_period_records(data, period)
    start_dl = get_display_period_start(start_dl, export_records)
    formats = {
        "excel": (generate_excel, f"{WORK_ID}_pay_{start_dl}_{end_dl}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        "pdf": (generate_pdf, f"{WORK_ID}_salary_{start_dl}_{end_dl}.pdf", "application/pdf"),
        "jpg": (generate_jpg, f"{WORK_ID}_pay_{start_dl}_{end_dl}.jpg", "image/jpeg"),
    }
    generate, filename, mimetype = formats[file_type]
    content = generate(data, period)
    # Dedupe identical exports within 10 minutes; enforce archive quota.
    digest = hashlib.sha256(content).hexdigest()
    dedupe_key = (file_type, period, digest)
    now = time.time()
    with _export_hits_lock:
        for k in [k for k, ts in _export_recent.items() if ts < now - 600]:
            del _export_recent[k]
        duplicate = dedupe_key in _export_recent
        if not duplicate:
            _export_recent[dedupe_key] = now
    if not duplicate:
        if not _export_quota_ok():
            return "Export archive quota reached.", 507
        archive_export(content, filename)
    return redirect(url_for("index", exported=file_type))

HTML_TEMPLATE = """
<html lang="zh-Hant" data-bs-theme="dark">
<head>
    <meta charset="UTF-8">
    <title>{{ work_title }}</title>
    <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet" integrity="sha384-9ndCyUaIbzAi2FUVXJi0CjmCapSmO7SnpJef0486qhLnuZ2cdeRhO02iuK6FUUVM" crossorigin="anonymous">
    <script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/js/bootstrap.bundle.min.js" integrity="sha384-geWF76RCwLtnZ8qwWowPQNguL3RmwHVBC9FhGdlKrxdiJJigb/j/68SIy3Te4Bkz" crossorigin="anonymous"></script>
    <style>
        body {
            background-color: #0b140e;
            color: #e0e0e0;
            padding-top: 30px !important; /* 避開 iframe 頂部工具列，避免遮住 ⚙️ job 標題 */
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
        .job-calendar {
            background: rgba(14, 22, 16, 0.85);
            border: 1px solid rgba(126, 217, 87, 0.2);
            box-shadow: inset 0 0 15px rgba(0, 0, 0, 0.6);
        }
        /* Calendar day tiles: raised tiles with soft depth shadows. */
        .job-calendar {
            border-collapse: separate !important;
            border-spacing: 3px !important;
            border: 0 !important;
            background: transparent !important;
            box-shadow: none !important;
        }
        .job-calendar thead th {
            border: 0 !important;
            border-radius: 7px;
            box-shadow: 0 3px 0 rgba(0, 0, 0, 0.22), 0 5px 10px rgba(0, 0, 0, 0.12);
        }
        .job-calendar tbody td {
            border: 1px solid rgba(255, 255, 255, 0.12) !important;
            border-radius: 7px;
            overflow: hidden;
            background-clip: padding-box;
            box-shadow: 0 4px 0 rgba(0, 0, 0, 0.24), 0 7px 12px rgba(0, 0, 0, 0.16), inset 0 1px 0 rgba(255, 255, 255, 0.10);
            transition: transform 180ms ease, box-shadow 180ms ease, filter 180ms ease;
        }
        .job-calendar tbody td:not([style*="background:transparent"]):hover {
            position: relative;
            z-index: 3;
            transform: translateY(-3px) scale(1.025);
            box-shadow: 0 7px 0 rgba(0, 0, 0, 0.24), 0 12px 18px rgba(0, 0, 0, 0.24), inset 0 1px 0 rgba(255, 255, 255, 0.18);
            filter: brightness(1.08);
        }
        @media (prefers-reduced-motion: reduce) {
            .job-calendar tbody td { transition: none !important; }
            .job-calendar tbody td:hover { transform: none !important; }
        }
        .job-calendar th {
            background-color: rgba(26, 43, 31, 0.9) !important;
            color: #7ED957 !important;
            border-color: rgba(255, 255, 255, 0.08) !important;
            padding: 4px !important;
            font-size: 0.85rem;
        }
        .job-calendar td {
            border-color: rgba(255, 255, 255, 0.06) !important;
            transition: transform 180ms ease, box-shadow 180ms ease, filter 180ms ease;
        }
        /* 記錄控制台永遠至頂 (Sticky Top) 且緊貼無留白與超精簡字體 */
        .sticky-control-panel,
        .sticky-control-panel.liquid-glass-card,
        .sticky-control-panel > .card-header {
            border: 0 !important;
            border-top: 0 !important;
            border-right: 0 !important;
            border-bottom: 0 !important;
            border-left: 0 !important;
            box-shadow: none !important;
            outline: 0 !important;
            background-image: none !important;
        }
        .sticky-control-panel {
            position: sticky;
            top: 30px; /* iframe 頂部工具列約 30px 高，固定控制台時亦保留空間 */
            z-index: 1030;
            font-size: 0.8rem;
            background: transparent !important;
        }
        .sticky-control-panel::before,
        .sticky-control-panel::after {
            border: 0 !important;
            box-shadow: none !important;
        }
        .sticky-control-panel > .card-header {
            border: 0 !important;
            box-shadow: none !important;
        }
        .sticky-control-panel .form-label {
            font-size: 0.75rem;
            margin-bottom: 0.1rem;
        }
        .sticky-control-panel .form-control, .sticky-control-panel .form-select {
            font-size: 0.8rem;
            padding: 0.2rem 0.4rem;
            height: auto;
        }
        .sticky-control-panel .btn {
            font-size: 0.8rem;
            padding: 0.2rem 0.5rem;
        }
        .sticky-control-panel .nav-link {
            font-size: 0.8rem;
            padding: 0.25rem 0.5rem;
        }
        /* ⚙️ job Liquid Glass 標題膠囊：必須有可見玻璃底色，而非全透明 */
        #jobControlHeaderTitle { color: #ffffff !important; }
        /* 不使用偽元素遮線，避免在頁面頂部形成黑條／黑邊。 */
        #jobControlHeaderTitle::before,
        #jobControlHeaderTitle::after {
            content: none !important;
            display: none !important;
        }
        #jobControlHeaderTitle .job-glass-pill {
            display: inline-flex !important;
            align-items: center;
            justify-content: center;
            gap: 3px;
            padding: 5px 15px;
            border-radius: 999px;
            background: linear-gradient(135deg, rgba(255,255,255,.30), rgba(255,255,255,.10)) !important;
            border: 1px solid rgba(255,255,255,.42);
            box-shadow: 0 4px 14px rgba(0,0,0,.24), inset 0 1px 1px rgba(255,255,255,.48);
            -webkit-backdrop-filter: blur(18px) saturate(180%);
            backdrop-filter: blur(18px) saturate(180%);
            text-shadow: 0 1px 2px rgba(0,0,0,.22);
            white-space: nowrap;
        }
        #jobControlHeaderTitle .job-glass-pill {
            background: linear-gradient(135deg, rgba(70,85,78,.94), rgba(28,40,33,.88)) !important;
            border-color: rgba(220,255,232,.40);
        }

        /* Cyberpunk 2077 - NIGHT CITY HUD (the only theme). Poster is the background: light overlay + glass cards, poster shows through. Functional cell colours match the other app (Paid=yellow, work=neon green, off=red; Cut=magenta) - never covered by a dark overlay. Layout unchanged. */
        @keyframes cpTodayPulse { 0%,100% { filter: drop-shadow(0 0 5px rgba(252,238,10,.85)) drop-shadow(0 0 12px rgba(252,238,10,.55)); outline-color: rgba(252,238,10,.95); } 50% { filter: drop-shadow(0 0 9px rgba(0,240,255,.95)) drop-shadow(0 0 22px rgba(0,240,255,.75)); outline-color: rgba(0,240,255,.95); } }
        html { background-color: #05010f !important; }
        body { background-color: #05010f !important; background-image: linear-gradient(180deg, rgba(5,1,15,.30) 0%, rgba(5,1,15,.42) 45%, rgba(5,1,15,.58) 100%), repeating-linear-gradient(0deg, rgba(255,255,255,.03) 0 1px, transparent 1px 3px), repeating-linear-gradient(90deg, rgba(0,240,255,.03) 0 1px, transparent 1px 90px), url('/cyberpunk2077.jpg') !important; background-size: cover !important; background-position: center 12% !important; background-attachment: fixed !important; background-repeat: no-repeat !important; color: #e8f6ff !important; font-family: "Rajdhani", "Orbitron", system-ui, sans-serif !important; }
        .liquid-glass-card { background: rgba(5,1,15,.52) !important; backdrop-filter: blur(6px) saturate(160%) !important; -webkit-backdrop-filter: blur(6px) saturate(160%) !important; border: 1px solid rgba(252,238,10,.85) !important; border-top: 3px solid #fcee0a !important; box-shadow: inset 0 6px 0 rgba(0,240,255,.30), 0 0 0 1px rgba(0,240,255,.35), 0 10px 30px rgba(0,0,0,.5) !important; }
        .liquid-glass-card:hover { box-shadow: inset 0 6px 0 rgba(0,240,255,.45), 0 0 0 1px rgba(0,240,255,.6), 0 0 32px rgba(252,238,10,.35) !important; }
        .sticky-control-panel { background: rgba(5,1,15,.58) !important; backdrop-filter: blur(8px) !important; border-bottom: 3px solid #fcee0a !important; box-shadow: inset 0 -3px 0 rgba(0,240,255,.5) !important; }
        .job-calendar { background: transparent !important; border-color: rgba(252,238,10,.6) !important; }
        .job-calendar thead th, .job-calendar th { background-color: #fcee0a !important; background-image: repeating-linear-gradient(-45deg, rgba(0,0,0,.14) 0 8px, transparent 8px 16px) !important; color: #000 !important; border-color: #fcee0a !important; font-family: "Orbitron", "Rajdhani", system-ui, sans-serif !important; font-weight: 800 !important; letter-spacing: .10em !important; }
        .job-calendar tbody td:not([style*="background-color"]) { background-color: rgba(5,1,15,.30) !important; border-color: rgba(0,240,255,.30) !important; color: #e8f6ff !important; }
        .job-calendar tbody td[style*="background-color: #FFD54F"] { background-color: #fcee0a !important; color: #000 !important; border-color: #fcee0a !important; box-shadow: 0 0 12px rgba(252,238,10,.45) !important; }
        .job-calendar tbody td[style*="background-color: #388E3C"] { background-color: #00e676 !important; color: #000 !important; border-color: #00e676 !important; }
        .job-calendar tbody td[style*="background-color: #388E3C"] span, .job-calendar tbody td[style*="background-color: #388E3C"] b { color: #000 !important; }
        .job-calendar tbody td[style*="background-color: #4A2E2B"] { background-color: rgba(255,0,60,.62) !important; color: #fff !important; border-color: #ff003c !important; }
        .job-calendar tbody td[style*="background-color: #4A2E2B"] span { color: #fff !important; }
        .job-calendar tbody td[style*="rgba(234, 134, 143"] { background-color: rgba(255,46,136,.62) !important; color: #fff !important; border-color: #ff2e88 !important; }
        .job-calendar tbody td[style*="rgba(234, 134, 143"] span { color: #fff !important; }
        .job-calendar tbody td b { font-family: "Orbitron", "Rajdhani", sans-serif !important; }
        th { background-color: #fcee0a !important; color: #000 !important; }
        .btn, button.btn { font-family: "Orbitron", "Rajdhani", sans-serif !important; font-weight: 800 !important; letter-spacing: .06em !important; text-transform: uppercase !important; clip-path: polygon(10px 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%, 0 10px) !important; }
        .btn-success { background: #fcee0a !important; border-color: #fcee0a !important; color: #000 !important; box-shadow: 0 0 18px rgba(252,238,10,.55) !important; }
        .btn-outline-primary, .btn-outline-success { color: #00f0ff !important; border-color: #00f0ff !important; background: rgba(0,240,255,.12) !important; }
        .btn-outline-danger { color: #ff003c !important; border-color: #ff003c !important; background: rgba(255,0,60,.14) !important; }
        .btn-danger { background: #ff003c !important; border-color: #ff003c !important; color: #fff !important; }
        .btn-outline-info { color: #00f0ff !important; border-color: #00f0ff !important; background: rgba(0,240,255,.12) !important; }
        .form-control, .form-select, input, select { background-color: rgba(5,1,15,.65) !important; color: #fcee0a !important; border: 1px solid #00f0ff !important; }
        .form-control:focus, .form-select:focus, input:focus, select:focus { border-color: #fcee0a !important; box-shadow: 0 0 0 3px rgba(252,238,10,.30) !important; outline: none !important; }
        .form-label { color: #00f0ff !important; font-weight: 700 !important; letter-spacing: .06em !important; text-transform: uppercase !important; }
        .nav-link { color: #e8f6ff !important; border-color: rgba(0,240,255,.3) !important; font-family: "Orbitron", sans-serif !important; letter-spacing: .05em !important; }
        .nav-link.active { background: #fcee0a !important; color: #000 !important; border-color: #fcee0a !important; font-weight: 800 !important; }
        #jobControlHeaderTitle .job-glass-pill { background: linear-gradient(135deg, #fcee0a, #ffd900) !important; color: #000 !important; border-color: #00f0ff !important; text-shadow: 2px 0 rgba(0,240,255,.7), -2px 0 rgba(255,0,60,.7) !important; box-shadow: 0 0 20px rgba(252,238,10,.55) !important; font-family: "Orbitron", sans-serif !important; }
        .alert-warning { background: #fcee0a !important; color: #000 !important; border: 1px solid #00f0ff !important; font-family: "Orbitron", "Rajdhani", sans-serif !important; font-weight: 800 !important; box-shadow: 0 0 18px rgba(252,238,10,.55) !important; }
        .alert-warning b, .alert-warning span { color: #000 !important; }
        h4, h5 { font-family: "Orbitron", "Rajdhani", sans-serif !important; letter-spacing: .05em !important; }
        h4 code { color: #fcee0a !important; background: rgba(5,1,15,.6) !important; border: 1px solid rgba(252,238,10,.5) !important; }
        /* Today glow: the template marks today with an inline green border,
           so target that hook. The pulse animates filter/outline because
           keyframed box-shadow is suppressed by !important box-shadow rules
           on calendar cells. Same glow, outline ring and pulse as the other app
           (the standard); today sits flush, 8px radius. */
        .job-calendar tbody td[style*="border: 2px solid #38ef7d"] { border-color: #fcee0a !important; box-shadow: 0 0 18px rgba(252,238,10,.75), 0 0 34px rgba(0,240,255,.45), inset 0 0 12px rgba(252,238,10,.55) !important; outline-width: 2px !important; outline-style: solid !important; outline-color: rgba(252,238,10,.95); outline-offset: -2px; border-radius: 8px !important; transform: none !important; position: relative; z-index: 5; animation: cpTodayPulse 1.6s ease-in-out infinite !important; }
        /* Today date number in red (e.g. 13 on the 13th), with a red glow. */
        .job-calendar tbody td[style*="border: 2px solid #38ef7d"] b { color: #ff003c !important; font-size: 15px !important; text-shadow: 0 0 6px rgba(255,0,60,.85), 0 0 14px rgba(255,0,60,.55) !important; }
        .job-calendar-popup { background: rgba(5,1,15,.88) !important; border: 1px solid #fcee0a !important; box-shadow: 0 0 24px rgba(0,240,255,.35) !important; }
        .job-calendar-popup button { background: rgba(0,240,255,.14) !important; border: 1px solid rgba(0,240,255,.4) !important; color: #e8f6ff !important; }
        #jobDatePickerPopup { background: rgba(5,1,15,.92) !important; border: 1px solid #fcee0a !important; color: #e8f6ff !important; }
        #jobDatePickerPopup .dp-day.dp-selected { background: #fcee0a !important; color: #000 !important; }
        #jobDatePickerPopup .dp-day.dp-today { border-color: #00f0ff !important; color: #00f0ff !important; }
    
.job-calendar-day { cursor: pointer; user-select: none; }
.job-calendar-day:focus-visible { outline: 2px solid #38ef7d; outline-offset: -2px; }
.job-calendar-popup {
    position: absolute; z-index: 3000; display: flex; gap: 5px; padding: 7px;
    border: 1px solid rgba(255,255,255,.25); border-radius: 12px;
    background: rgba(25,30,38,.96); box-shadow: 0 8px 28px rgba(0,0,0,.35);
    backdrop-filter: blur(12px); -webkit-backdrop-filter: blur(12px);
}
.job-calendar-popup[hidden] { display: none !important; }
.job-calendar-popup button {
    width: 36px; height: 36px; padding: 0; border: 0; border-radius: 9px;
    background: rgba(255,255,255,.12); color: inherit; font-size: 19px;
    display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
}
.job-calendar-popup button:hover { background: rgba(56,239,125,.28); }

</style>
<style>
/* Phone-only compact heading; iPad and desktop keep the full title. */
.job-title-desktop { display: inline; }
.job-title-mobile { display: none; }
@media (max-width: 600px) {
  .job-title-desktop { display: none; }
  .job-title-mobile { display: inline; }
}
/* job add-record form: keep all fields on one line on phones without horizontal scrolling. */
.add-record-wrap { overflow-x: visible; min-width: 0; }
.add-record-form > div { min-width: 0; }
.add-record-date { flex: 1 1 150px; min-width: 120px; }
.add-record-note { flex: 1 1 120px; min-width: 100px; }
.add-record-hours, .add-record-rate { flex: 0 0 90px; }
.add-record-submit { flex: 0 0 110px; }
@media (max-width: 600px) {
  #add-tab { min-width: 0; }
  .add-record-wrap { width: 100%; max-width: 100%; overflow: visible; }
  .add-record-form { width: 100%; min-width: 0 !important; gap: 4px !important; align-items: center !important; }
  .add-record-form > div { min-width: 0 !important; }
  .add-record-form .form-label { display: none !important; }
  .add-record-date { flex: 1.45 1 0 !important; }
  .add-record-note { flex: 1 1 0 !important; }
  .add-record-hours, .add-record-rate { flex: .62 1 0 !important; }
  .add-record-submit { flex: .8 1 0 !important; }
  .add-record-form .form-control,
  .add-record-form .form-select { width: 100% !important; min-width: 0 !important; padding: .25rem .2rem !important; font-size: 11px !important; }
  .add-record-form input[type="date"] { min-width: 0 !important; font-size: 10px !important; }
  .add-record-form input[type="number"] { text-align: center; }
  .add-record-form .btn { padding: .35rem .15rem !important; font-size: 10px !important; overflow: hidden; }
  .add-record-submit-text { display: none !important; }
  #add_custom_note { font-size: 10px !important; }
}
</style>
<style id="jobCustomDatePickerStyles">
.job-date-trigger{display:flex!important;align-items:center!important;justify-content:space-between!important;gap:6px;
 width:100%;min-width:0;min-height:31px;padding:4px 8px!important;border:1px solid var(--bs-border-color,#777)!important;
 border-radius:6px!important;background:var(--bs-body-bg,#fff)!important;color:var(--bs-body-color,#222)!important;
 font:inherit!important;font-size:12px!important;cursor:pointer;text-align:left;white-space:nowrap}
.job-date-trigger .job-date-label{overflow:hidden;text-overflow:ellipsis}
.job-date-trigger .job-date-icon{flex:0 0 auto}
#jobDatePickerPopup{position:fixed;z-index:20000;width:270px;padding:12px;border-radius:13px;
 background:var(--bs-body-bg,#fff);color:var(--bs-body-color,#222);border:1px solid var(--bs-border-color,rgba(120,160,130,.5));
 box-shadow:0 12px 32px rgba(0,0,0,.3);font:14px system-ui,-apple-system,"Segoe UI",sans-serif;box-sizing:border-box}
#jobDatePickerPopup[hidden]{display:none!important}
#jobDatePickerPopup *{box-sizing:border-box}
#jobDatePickerPopup .dp-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px}
#jobDatePickerPopup .dp-title{font-weight:700;flex:1;text-align:center}
#jobDatePickerPopup button{border:0;border-radius:8px;cursor:pointer;color:inherit;background:rgba(120,180,130,.18)}
#jobDatePickerPopup .dp-nav{width:34px;height:32px;font-size:20px}
#jobDatePickerPopup .dp-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:3px;text-align:center}
#jobDatePickerPopup .dp-week{font-size:12px;font-weight:700;opacity:.72;padding:5px 0}
#jobDatePickerPopup .dp-day{height:31px;font-size:13px;background:transparent}
#jobDatePickerPopup .dp-day:hover{background:rgba(56,239,125,.25)}
#jobDatePickerPopup .dp-day.dp-selected{background:#198754;color:#fff;font-weight:700}
#jobDatePickerPopup .dp-day.dp-today{outline:1px solid #38a66a}
#jobDatePickerPopup .dp-foot{display:flex;justify-content:space-between;margin-top:9px}
#jobDatePickerPopup .dp-foot button{padding:6px 10px;font-size:12px}
@media(max-width:600px){.job-date-trigger{font-size:10px!important;padding:4px 5px!important;min-height:29px}}

/* job calendar: seven equal columns, compact edge-to-edge layout.
   Prevent Bootstrap's .table-responsive from creating horizontal scrolling. */
.job-calendar-responsive {
    width: 100% !important;
    max-width: 100% !important;
    min-width: 0 !important;
    overflow-x: clip !important;
    overflow-y: visible !important;
    padding: 0 !important;
    margin-left: 0 !important;
    margin-right: 0 !important;
}
.job-calendar-responsive > .job-calendar {
    width: 100% !important;
    max-width: 100% !important;
    min-width: 0 !important;
    table-layout: fixed !important;
    margin: 0 !important;
    border-collapse: separate !important;
    border-spacing: 1px !important;
}
.job-calendar-responsive > .job-calendar th,
.job-calendar-responsive > .job-calendar td {
    width: 14.285714% !important;
    min-width: 0 !important;
    max-width: 14.285714% !important;
    padding: 1px !important;
    box-sizing: border-box !important;
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
}
.job-calendar-responsive > .job-calendar th {
    font-size: clamp(10px, 2.8vw, 13px) !important;
    white-space: nowrap !important;
}
.job-calendar-responsive > .job-calendar td {
    height: 42px !important;
    font-size: clamp(10px, 2.8vw, 13px) !important;
}
.job-calendar-responsive > .job-calendar td span {
    font-size: clamp(8px, 2.35vw, 11px) !important;
}
@media (max-width: 420px) {
    .job-calendar-responsive > .job-calendar {
        border-spacing: 1px !important;
    }
    .job-calendar-responsive > .job-calendar th,
    .job-calendar-responsive > .job-calendar td {
        padding: 0 !important;
    }
}

/* job calendar refinement: remove the enclosing frame and let each day tile
   carry the raised shadow, creating a lighter, less boxed-in appearance. */
.job-calendar-responsive,
.job-calendar-responsive > .job-calendar,
.job-calendar-responsive > .job-calendar.table,
.job-calendar-responsive > .job-calendar.table-bordered {
    border: 0 !important;
    outline: 0 !important;
    box-shadow: none !important;
    background: transparent !important;
    border-radius: 0 !important;
}
.job-calendar-responsive > .job-calendar {
    border-collapse: separate !important;
    border-spacing: 2px !important;
}
.job-calendar-responsive > .job-calendar thead th {
    border: 0 !important;
    border-radius: 7px !important;
    box-shadow: 0 3px 0 rgba(0,0,0,.20),
                0 6px 10px rgba(0,0,0,.14),
                inset 0 1px 0 rgba(255,255,255,.12) !important;
}
.job-calendar-responsive > .job-calendar tbody td {
    border: 1px solid rgba(255,255,255,.07) !important;
    border-radius: 8px !important;
    box-shadow: 0 4px 0 rgba(0,0,0,.25),
                0 7px 12px rgba(0,0,0,.18),
                inset 0 1px 0 rgba(255,255,255,.10) !important;
}
.job-calendar-responsive > .job-calendar tbody td:hover {
    box-shadow: 0 6px 0 rgba(0,0,0,.25),
                0 10px 16px rgba(0,0,0,.22),
                inset 0 1px 0 rgba(255,255,255,.16) !important;
}
/* job top control strip: remove the large card frame around the ⚙️ job pill.
   This is the job page's own .sticky-control-panel, not the outer iframe. */
.sticky-control-panel,
.sticky-control-panel.liquid-glass-card,
.sticky-control-panel.card,
.sticky-control-panel > .card-header {
    border: 0 !important;
    outline: 0 !important;
    border-radius: 0 !important;
    box-shadow: none !important;
    filter: none !important;
    background: transparent !important;
    background-image: none !important;
}
.sticky-control-panel::before,
.sticky-control-panel::after,
.sticky-control-panel > .card-header::before,
.sticky-control-panel > .card-header::after {
    content: none !important;
    display: none !important;
    border: 0 !important;
    box-shadow: none !important;
}
/* Tighten the gap between the job control pill and the calendar below it. */
body > .sticky-control-panel,
body .sticky-control-panel {
    margin-bottom: 0 !important;
}
/* The calendar section follows the top control panel in the job page. */
body > .container.my-4 {
    margin-top: 0 !important;
}
/* Remove only the calendar card's top whitespace; retain side/bottom padding. */
body > .container.my-4 > .card.liquid-glass-card {
    padding-top: 0 !important;
    margin-top: 0 !important;
}

/* ⚙️ job title: centered in its 38px header row. */
.sticky-control-panel > .card-header {
    height: auto !important;
    min-height: 38px !important;
    overflow: visible !important;
    padding: 4px 8px !important;
    display: flex !important;
    justify-content: center !important;
    align-items: center !important;
}
#jobControlHeaderTitle {
    position: relative !important;
    top: auto !important;
    left: auto !important;
    right: auto !important;
    width: auto !important;
    max-width: 100% !important;
    margin: 0 !important;
    transform: none !important;
    line-height: 1.35 !important;
    z-index: 2 !important;
    pointer-events: auto !important;
}
#jobControlHeaderTitle .job-glass-pill {
    pointer-events: auto !important;
}

/* Place the job control pill in its own row ABOVE the calendar card.
   It must not float over or appear inside the calendar area. */
body > .sticky-control-panel {
    /* Keep the control row in normal document flow.
       Sticky top:30px was shifting it over the calendar content. */
    position: static !important;
    top: auto !important;
    transform: none !important;
    height: auto !important;
    min-height: 38px !important;
    margin: 0 !important;
    padding: 0 !important;
    overflow: visible !important;
}
body > .sticky-control-panel > .card-header {
    position: relative !important;
    top: auto !important;
    transform: none !important;
    display: flex !important;
    align-items: center !important;
    justify-content: center !important;
    height: 38px !important;
    min-height: 38px !important;
    padding: 4px 8px !important;
    overflow: visible !important;
}
body #jobControlHeaderTitle {
    position: relative !important;
    inset: auto !important;
    display: block !important;
    width: auto !important;
    max-width: 100% !important;
    margin: 0 !important;
    transform: none !important;
    line-height: 1.35 !important;
    pointer-events: auto !important;
}
</style>
</head>
<body class="pt-0">
    <div class="card liquid-glass-card mb-4 rounded-0 border-0 sticky-control-panel m-0">
        <div class="card-header bg-transparent d-flex justify-content-between align-items-center rounded-0 px-3 py-0 position-relative" style="height: 1px; min-height: 1px; overflow: visible; border: 0;">
            <div class="d-flex align-items-center gap-2"></div>
            <h6 id="jobControlHeaderTitle" class="mb-0 text-nowrap position-absolute start-50 translate-middle-x w-100 text-center" style="cursor: pointer; font-size: 0.85rem; z-index: 1040; pointer-events: none; top: -19px; line-height: 1.2;" data-bs-toggle="collapse" data-bs-target="#controlPanelCollapse">
                <span class="job-glass-pill" style="pointer-events: auto;">⚙️{{ work_title }} <span class="ms-1">▼</span></span>
            </h6>
        </div>
        <div class="collapse" id="controlPanelCollapse">
            <div class="card-body px-3 py-2">
                <ul class="nav nav-tabs mb-2" id="controlTab" role="tablist">
                    <li class="nav-item"><button class="nav-link active py-1 px-2" data-bs-toggle="tab" data-bs-target="#add-tab" type="button">新增記錄</button></li>
                    <li class="nav-item"><button class="nav-link py-1 px-2" data-bs-toggle="tab" data-bs-target="#copy-tab" type="button">複製記錄</button></li>
                    <li class="nav-item"><button class="nav-link py-1 px-2" data-bs-toggle="tab" data-bs-target="#edit-tab" type="button">修改 / 刪除記錄</button></li>
                </ul>
                <div class="tab-content">
                    <div class="tab-pane fade show active" id="add-tab">
                        <!-- 手機版新增記錄固定單行顯示，不產生左右捲動 -->
                        <div class="w-100 add-record-wrap">
                        <form method="POST" class="d-flex align-items-end gap-2 flex-nowrap add-record-form" style="width:100%;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                            <input type="hidden" name="action" value="add">
                            <div class="add-record-date"><label class="form-label">工作日期</label><input type="date" name="date" class="form-control form-control-sm" aria-label="工作日期" title="工作日期" value="{{ now_date }}" required></div>
                            <div class="add-record-note"><label class="form-label">備註</label><select name="note_type" class="form-select form-select-sm" aria-label="備註" title="備註" id="add_note_type" onchange="toggleCustomNote('add')"><option value="null" selected>null</option><option value="Paid">Paid</option><option value="Off">Off</option><option value="Cut">Cut</option><option value="other">other</option></select><input type="text" name="custom_note" id="add_custom_note" class="form-control form-control-sm mt-1" placeholder="輸入自訂備註" style="display:none;"></div>
                            <div class="add-record-hours"><label class="form-label">工時 (小時)</label><input type="number" step="any" min="0" name="hours" aria-label="工時 (小時)" title="工時 (小時)" class="form-control form-control-sm" value="10"></div>
                            <div class="add-record-rate"><label class="form-label">時薪 (HKD)</label><input type="number" step="any" min="0" name="rate" aria-label="時薪 (HKD)" title="時薪 (HKD)" class="form-control form-control-sm" value="75"></div>
                            <div class="add-record-submit"><button type="submit" class="btn btn-success btn-sm w-100 py-1 text-nowrap" aria-label="確認新增" title="確認新增">➕<span class="add-record-submit-text"> 確認新增</span></button></div>
                        </form>
                        </div>
                    </div>
                    <script>
                        function toggleCustomNote(which) {
                            var select = document.getElementById(which === 'add' ? 'add_note_type' : 'edit_note_type');
                            var input = document.getElementById(which === 'add' ? 'add_custom_note' : 'edit_custom_note');
                            if (!select || !input) return;
                            input.style.display = select.value === 'other' ? '' : 'none';
                            input.required = select.value === 'other';
                        }
                    </script>
                    <div class="tab-pane fade" id="copy-tab">
                        {% if data %}
                        <form method="POST" class="d-flex align-items-end gap-2 flex-wrap"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                            <input type="hidden" name="action" value="copy">
                            <div style="flex:1 1 180px; min-width:160px;"><label class="form-label">📋 複製原有日期</label><select name="source_date" class="form-select form-select-sm" required>{% for r in data|sort(attribute='date', reverse=True) %}<option value="{{ r.date }}">{{ r.date }}｜{{ r.hours }} 小時｜{{ r.note }}</option>{% endfor %}</select></div>
                            <div style="flex:1 1 150px; min-width:140px;"><label class="form-label">複製開始日期</label><input type="date" name="target_start" class="form-control form-control-sm" value="{{ now_date }}" required></div>
                            <div style="flex:1 1 150px; min-width:140px;"><label class="form-label">複製結束日期（單日可留空）</label><input type="date" name="target_end" class="form-control form-control-sm"></div>
                            <div style="flex:0 0 130px;"><button type="submit" class="btn btn-outline-primary btn-sm w-100 py-1 text-nowrap">📋 批量複製</button></div>
                        </form>
                        {% endif %}
                    </div>
                    <div class="tab-pane fade" id="edit-tab">
                        {% if data %}
                        <!-- 修改 / 刪除記錄改為由左向右橫向緊湊排列 -->
                        <div class="d-flex align-items-end gap-2 flex-wrap">
                            <div style="flex: 1 1 180px; min-width: 160px;">
                                <label class="form-label">選擇記錄 (最新在上)</label>
                                <select class="form-select form-select-sm" id="editSelect" onchange="loadEditData(this)">
                                    {% for idx, r in reversed_indexed_data %}
                                    <option value="{{ idx }}" data-date="{{ r.date }}" data-note="{{ r.note }}" data-hours="{{ r.hours }}" data-rate="{{ r.rate }}">{{ r.date }} | 時薪:{{ r.rate }} | 備註:{{ r.note }}</option>
                                    {% endfor %}
                                </select>
                            </div>
                            <form method="POST" id="updateForm" class="d-flex align-items-end gap-2 flex-wrap m-0 p-0 flex-fill"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                                <input type="hidden" name="action" value="update">
                                <input type="hidden" name="index" id="update_index" value="">
                                <input type="hidden" name="original_date" id="update_original_date" value="">
                                <div style="flex: 1 1 130px; min-width: 120px;"><label class="form-label">日期</label><input type="date" name="date" id="edit_date" class="form-control form-control-sm" required></div>
                                <div style="flex: 1 1 130px; min-width: 120px;"><label class="form-label">備註</label><select name="note_type" id="edit_note_type" class="form-select form-select-sm" onchange="toggleCustomNote('edit')"><option value="null" selected>null</option><option value="Paid">Paid</option><option value="Off">Off</option><option value="Cut">Cut</option><option value="other">other</option></select><input type="text" name="custom_note" id="edit_custom_note" class="form-control form-control-sm mt-1" placeholder="輸入自訂備註" style="display:none;"></div>
                                <div style="flex: 0 0 80px;"><label class="form-label">工時</label><input type="number" step="any" min="0" name="hours" id="edit_hours" class="form-control form-control-sm"></div>
                                <div style="flex: 0 0 80px;"><label class="form-label">時薪</label><input type="number" step="any" min="0" name="rate" id="edit_rate" class="form-control form-control-sm"></div>
                                <div class="d-flex gap-1" style="flex: 0 0 130px;">
                                    <button type="submit" class="btn btn-primary btn-sm flex-fill py-1 text-nowrap">更新</button>
                                    <button type="button" class="btn btn-danger btn-sm flex-fill py-1 text-nowrap" onclick="submitDelete()">刪除</button>
                                </div>
                            </form>
                            <!-- 獨立隱藏的刪除表單，透過 JavaScript 觸發送出 -->
                            <form method="POST" id="deleteForm" style="display: none;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                                <input type="hidden" name="action" value="delete">
                                <input type="hidden" name="index" id="delete_index" value="">
                                <input type="hidden" name="original_date" id="delete_original_date" value="">
                            </form>
                        </div>
                        <script>
                            function loadEditData(sel) {
                                var opt = sel.options[sel.selectedIndex];
                                var val = sel.value;
                                document.getElementById('update_index').value = val;
                                document.getElementById('delete_index').value = val;
                                document.getElementById('update_original_date').value = opt.getAttribute('data-date') || '';
                                document.getElementById('delete_original_date').value = opt.getAttribute('data-date') || '';
                                document.getElementById('edit_date').value = opt.getAttribute('data-date');
                                var note = opt.getAttribute('data-note') || '';
                                var known = ['null', 'paid', 'off', 'cut'];
                                var noteType = known.includes(note.toLowerCase()) ? (note.toLowerCase() === 'null' ? 'null' : note.charAt(0).toUpperCase() + note.slice(1).toLowerCase()) : 'other';
                                document.getElementById('edit_note_type').value = noteType;
                                document.getElementById('edit_custom_note').value = noteType === 'other' ? note : '';
                                toggleCustomNote('edit');
                                document.getElementById('edit_hours').value = opt.getAttribute('data-hours');
                                document.getElementById('edit_rate').value = opt.getAttribute('data-rate');
                            }
                            function submitDelete() {
                                var form = document.getElementById('deleteForm');
                                if (form) form.requestSubmit ? form.requestSubmit() : form.submit();
                            }
                            window.addEventListener('DOMContentLoaded', function() { var sel = document.getElementById('editSelect'); if(sel) loadEditData(sel); });
                        </script>
                        {% else %}
                        <p class="text-muted m-0">尚無記錄</p>
                        {% endif %}
                    </div>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <div class="container my-4">

        <!-- 月度月曆：以另一 app 日曆為藍本，最近兩個月直接顯示，其餘月份收起 -->
        <div class="card liquid-glass-card p-3 mb-4">
            <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
                <div class="d-flex align-items-center gap-2">
                    <h5 class="mb-0" style="font-size: 1.05rem;">{{ work_title }}</h5>
                    {% set speech_month = recent_calendar_months.get(now_date[:7], {}) %}
                    <span class="job-speech-controls" style="display:inline-flex;align-items:center;justify-content:center;gap:6px;vertical-align:middle;flex:0 0 auto;white-space:nowrap;">
                        <button type="button" id="jobMonthlySpeechBtn" class="btn btn-outline-info btn-sm rounded-circle" style="display:inline-flex;align-items:center;justify-content:center;flex:0 0 38px;width:38px;height:38px;line-height:1;padding:0;margin:0;box-sizing:border-box;" title="讀出本月薪資摘要" aria-label="讀出本月薪資摘要" data-hours="{{ speech_month.get('hours', 0) }}" data-month-pay="{{ speech_month.get('total_pay', 0) }}" data-total="{{ total_income }}">🔊</button>
                        <button type="button" id="jobMonthlySpeechStopBtn" class="btn btn-outline-danger btn-sm rounded-circle" style="display:none;align-items:center;justify-content:center;flex:0 0 38px;width:38px;height:38px;line-height:1;padding:0;margin:0;box-sizing:border-box;" title="停止朗讀" aria-label="停止朗讀">⏹️</button>
                    </span>
                </div>
                <div class="alert alert-warning mb-0 py-1 px-2" style="font-size:1.05rem; line-height:1.35; white-space:nowrap;">
                    總金💰 <b>$ <span id="totalIncome">{{ total_income | money }}</span> HKD</b>
                </div>
            </div>

            {% for m, info in recent_calendar_months.items() %}
                <h4 style="margin: 10px 0 5px 0; font-size: 14px;">📅 【{{ m }}】總工時：<code>{{ info.hours }}h</code> | 月收入：<code>$ {{ info.total_pay | money }}</code></h4>
                <div class="table-responsive job-calendar-responsive" style="margin-bottom: 12px;">
                    <table class="table table-bordered text-center align-middle job-calendar m-0" style="table-layout: fixed;">
                        <thead class="table-light">
                            <tr><th>日</th><th>一</th><th>二</th><th>三</th><th>四</th><th>五</th><th>六</th></tr>
                        </thead>
                        <tbody>
                        {% for week in info.cal %}
                            <tr>
                            {% for d in week %}
                                {% if d == 0 %}
                                    <td style="background:transparent; height: 42px; padding: 1px;"></td>
                                {% else %}
                                    {% set day_info = info.days.get(d) %}
                                    {% set is_today = (m == current_year|string ~ '-' ~ '%02d' % current_month and d == current_day) %}
                                    <td class="job-calendar-day" data-date="{{ m }}-{{ '%02d' % d }}" data-has-record="{{ '1' if day_info else '0' }}" style="height: 42px; padding: 1px; vertical-align: middle;
                                        {% if day_info and day_info.note == 'paid' %}
                                            background-color: #FFD54F; color: #000000; font-weight: bold;
                                        {% elif day_info and day_info.pay > 0 %}
                                            background-color: #388E3C; color: #ffffff; font-weight: bold;
                                        {% elif day_info and day_info.note == 'off' %}
                                            background-color: #4A2E2B; color: #E57373; font-weight: bold;
                                        {% elif day_info and day_info.note == 'cut' %}
                                            background-color: rgba(234, 134, 143, 0.25); color: #ea868f; font-weight: bold;
                                        {% endif %}
                                        {% if is_today %}
                                            border: 2px solid #38ef7d !important; box-shadow: inset 0 0 8px rgba(56, 239, 125, 0.6);
                                        {% endif %}
                                    ">
                                        <b style="{% if day_info and day_info.note == 'paid' %}color: {% if day_info.hours == 0 %}#ff0000{% else %}#0000ff{% endif %};{% elif is_today %}color: #38ef7d; font-size: 15px; text-shadow: 0 0 5px rgba(56, 239, 125, 0.8);{% endif %}">{{ d }}</b>
                                        {% if day_info and day_info.note == 'paid' %}
                                            <br><span style="color:#000000; font-size:11px;">Paid</span>
                                        {% elif day_info and day_info.pay > 0 %}
                                            <br><span style="color:#000000; font-size:11px;">${{ day_info.pay | money }}</span>
                                        {% elif day_info and day_info.note == 'off' %}
                                            <br><span style="color:#E57373; font-size:11px;">off</span>
                                        {% elif day_info and day_info.note == 'cut' %}
                                            <br><span style="color:#ea868f; font-size:11px;">cut</span>
                                        {% endif %}
                                    </td>
                                {% endif %}
                            {% endfor %}
                            </tr>
                        {% endfor %}
                        </tbody>
                    </table>
                </div>
            {% endfor %}

            {% if older_calendar_months %}
                <details style="margin-top: 15px; border-top: 1px dashed rgba(200, 230, 201, 0.4); padding-top: 10px;">
                    <summary style="font-size: 14px; cursor: pointer;">📂 展開所有以往月份的日曆 (共 {{ older_calendar_months|length }} 個月份)</summary>
                    <div style="margin-top: 10px;">
                        {% for m, info in older_calendar_months.items() %}
                            <h4 style="margin: 15px 0 5px 0; font-size: 14px;">📅 【{{ m }}】總工時：<code>{{ info.hours }}h</code> | 月收入：<code>$ {{ info.total_pay | money }}</code></h4>
                            <div class="table-responsive job-calendar-responsive" style="margin-bottom: 12px;">
                                <table class="table table-bordered text-center align-middle job-calendar m-0" style="table-layout: fixed;">
                                    <thead class="table-light">
                                        <tr><th>日</th><th>一</th><th>二</th><th>三</th><th>四</th><th>五</th><th>六</th></tr>
                                    </thead>
                                    <tbody>
                                    {% for week in info.cal %}
                                        <tr>
                                        {% for d in week %}
                                            {% if d == 0 %}
                                                <td style="background:transparent; height: 42px; padding: 1px;"></td>
                                            {% else %}
                                                {% set day_info = info.days.get(d) %}
                                                {% set is_today = (m == current_year|string ~ '-' ~ '%02d' % current_month and d == current_day) %}
                                                <td class="job-calendar-day" data-date="{{ m }}-{{ '%02d' % d }}" data-has-record="{{ '1' if day_info else '0' }}" style="height: 42px; padding: 1px; vertical-align: middle;
                                                    {% if day_info and day_info.note == 'paid' %}
                                                        background-color: #FFD54F; color: #000000; font-weight: bold;
                                                    {% elif day_info and day_info.pay > 0 %}
                                                        background-color: #388E3C; color: #ffffff; font-weight: bold;
                                                    {% elif day_info and day_info.note == 'off' %}
                                                        background-color: #4A2E2B; color: #E57373; font-weight: bold;
                                                    {% elif day_info and day_info.note == 'cut' %}
                                                        background-color: rgba(234, 134, 143, 0.25); color: #ea868f; font-weight: bold;
                                                    {% endif %}
                                                ">
                                                    <b style="{% if day_info and day_info.note == 'paid' %}color:{% if day_info.hours == 0 %}#ff0000{% else %}#0000ff{% endif %};{% endif %}">{{ d }}</b>
                                                    {% if day_info and day_info.note == 'paid' %}
                                                        <br><span style="color:#000000; font-size:11px;">Paid</span>
                                                    {% elif day_info and day_info.pay > 0 %}
                                                        <br><span style="color:#000000; font-size:11px;">${{ day_info.pay | money }}</span>
                                                    {% elif day_info and day_info.note == 'off' %}
                                                        <br><span style="color:#E57373; font-size:11px;">off</span>
                                                    {% elif day_info and day_info.note == 'cut' %}
                                                        <br><span style="color:#ea868f; font-size:11px;">cut</span>
                                                    {% endif %}
                                                </td>
                                            {% endif %}
                                        {% endfor %}
                                        </tr>
                                    {% endfor %}
                                    </tbody>
                                </table>
                            </div>
                        {% endfor %}
                    </div>
                </details>
            {% endif %}
        </div>

        <!-- 本期及上一期出糧週期明細 -->
        <div class="card liquid-glass-card p-4 mb-4">
            <h4>📊 本期出糧週期明細</h4>

            <div class="row text-center mt-3 g-3">
                <!-- 本期 -->
                <div class="col-md-6">
                    <div class="p-3 rounded border-start border-success border-4 h-100">
                        <h5 class="mb-3">🟢 本期（{{ start.strftime('%m/%d') }} ~ {{ end.strftime('%m/%d') }}）</h5>
                        <div class="row g-2">
                            <div class="col-6"><div class="p-2 bg-transparent rounded border"><span>⏱️ 總工時</span><br><b>{{ total_h }} 小時</b></div></div>
                            <div class="col-6"><div class="p-2 bg-transparent rounded border"><span>📅 工作日數</span><br><b>{{ work_days }} 天</b></div></div>
                            <div class="col-12"><div class="p-2 bg-transparent rounded border"><span>💰 累計薪水</span><br><b>$ {{ total_t | money }} HKD</b></div></div>
                        </div>
                    </div>
                </div>

                <!-- 上一期 -->
                <div class="col-md-6">
                    <div class="p-3 rounded border-start border-secondary border-4 h-100">
                        <h5 class="mb-3">🔵 上一期（{{ previous_start.strftime('%m/%d') }} ~ {{ previous_end.strftime('%m/%d') }}）</h5>
                        <div class="row g-2">
                            <div class="col-6"><div class="p-2 bg-transparent rounded border"><span>⏱️ 總工時</span><br><b>{{ previous_total_h }} 小時</b></div></div>
                            <div class="col-6"><div class="p-2 bg-transparent rounded border"><span>📅 工作日數</span><br><b>{{ previous_work_days }} 天</b></div></div>
                            <div class="col-12"><div class="p-2 bg-transparent rounded border"><span>💰 累計薪水</span><br><b>$ {{ previous_total_t | money }} HKD</b></div></div>
                        </div>
                    </div>
                </div>

                <!-- 匯出 -->
                <div class="col-12 mt-3">
                    <div class="d-flex flex-column gap-2 w-100">
                        <div class="d-flex gap-2">
                            <form method="POST" action="export/excel" class="flex-fill d-flex m-0"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="current"><button type="submit" class="btn btn-success flex-fill py-2 w-100">📥 Excel｜匯出今期</button></form>
                            <form method="POST" action="export/excel" class="flex-fill d-flex m-0"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="previous"><button type="submit" class="btn btn-outline-success flex-fill py-2 w-100">📥 Excel｜匯出上一期</button></form>
                        </div>
                        <div class="d-flex gap-2">
                            <form method="POST" action="export/pdf" class="flex-fill d-flex m-0"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="current"><button type="submit" class="btn btn-primary flex-fill py-2 w-100">📥 PDF｜匯出今期</button></form>
                            <form method="POST" action="export/pdf" class="flex-fill d-flex m-0"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="previous"><button type="submit" class="btn btn-outline-primary flex-fill py-2 w-100">📥 PDF｜匯出上一期</button></form>
                        </div>
                        <div class="d-flex gap-2">
                            <form method="POST" action="export/jpg" class="flex-fill d-flex m-0"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="current"><button type="submit" class="btn btn-warning flex-fill py-2 text-dark w-100">📥 JPG｜匯出今期</button></form>
                            <form method="POST" action="export/jpg" class="flex-fill d-flex m-0"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="previous"><button type="submit" class="btn btn-outline-warning flex-fill py-2 w-100">📥 JPG｜匯出上一期</button></form>
                        </div>
                        <div class="d-flex gap-2">
                            <button type="button" class="btn btn-info flex-fill py-2" onclick="copyCalendarSyncUrl(this)">📅 同步返工日去日曆 App（只顯示返工日）</button>
                        </div>
                        <script>
                        function copyCalendarSyncUrl(btn) {
                            var url = new URL('calendar.ics?token={{ calendar_feed_token() }}', window.location.href).href;
                            var lang = document.documentElement.lang || 'zh-Hant';
                            var msgs = {
                                'en': {done: '✅ Subscription URL copied — paste it into your calendar app to add the subscribed calendar', prompt: 'Copy this subscription URL and paste it into your calendar app:', missing: 'Calendar sync is not configured yet (independent calendar secret missing).'},
                                'th': {done: '✅ คัดลอก URL สำหรับสมัครสมาชิกแล้ว วางในแอปปฏิทินเพื่อเพิ่มปฏิทินที่สมัครสมาชิก', prompt: 'คัดลอก URL นี้แล้ววางในแอปปฏิทิน:', missing: 'ยังไม่ได้ตั้งค่าการซิงค์ปฏิทิน (ไม่มีรหัสลับปฏิทินแยก)'}
                            };
                            var m = msgs[lang] || {done: '✅ 已複製訂閱網址，貼去日曆 App 加入訂閱日曆', prompt: '複製呢條訂閱網址，貼去日曆 App：', missing: '日曆同步未設定（未設定獨立 calendar secret）。'};
                            if (!/[?&]token=[^&]+/.test(url)) { btn.textContent = m.missing; return; }
                            function done() { btn.textContent = m.done; }
                            if (navigator.clipboard && navigator.clipboard.writeText) {
                                navigator.clipboard.writeText(url).then(done, function () { window.prompt(m.prompt, url); });
                            } else {
                                window.prompt(m.prompt, url);
                            }
                        }
                        </script>
                    </div>
                </div>
            </div>
        </div>

        <div id="jobCalendarActionPopup" class="job-calendar-popup" role="dialog" aria-label="日曆日期操作" hidden>
            <button type="button" data-job-action="add" title="新增" aria-label="新增">➕</button>
            <button type="button" data-job-action="copy" data-requires-record="1" title="複製" aria-label="複製">📋</button>
            <button type="button" data-job-action="edit" data-requires-record="1" title="修改" aria-label="修改">✏️</button>
            <button type="button" data-job-action="delete" data-requires-record="1" title="刪除" aria-label="刪除">🗑️</button>
        </div>
        <!-- 每日薪資明細表 -->
        <div class="card liquid-glass-card p-4 mb-4">
            <h4>📋 每日薪資明細表</h4>
            <div class="table-responsive mt-3">
                <table class="table table-striped table-hover align-middle">
                    <thead class="table-success"><tr><th>日期</th><th>星期</th><th>工時</th><th>當日薪資</th><th>備註</th></tr></thead>
                    <tbody>
                        {% for d, val in records_dict.items() %}
                        {% if val[0] > 0 and val[1] > 0 %}
                        <tr>
                            <td>{{ d.strftime('%m/%d') }}</td>
                            <td>{{ WEEKDAY_CN[d.weekday()] }}</td>
                            <td>{{ val[0] }} hrs</td>
                            <td>$ {{ val[1] | money }}</td>
                            <td>{% if val[2] and val[2]|string|lower|trim != 'null' %}{{ val[2] }}{% endif %}</td>
                        </tr>
                        {% endif %}
                        {% endfor %}
                    </tbody>
                </table>
            </div>
        </div>

        <!-- 數據統計與圖表分析：按需要才載入 -->
        <div class="card liquid-glass-card p-4 mb-4" style="overflow:hidden;">
            <div class="d-flex justify-content-between align-items-center flex-wrap gap-2">
                <h4 class="mb-0">📊 數據統計與圖表分析</h4>
                <button type="button" id="loadChartsBtn" class="btn btn-success btn-sm" onclick="toggleCharts()">📊 查看圖表</button>
            </div>
            <div id="chartsLoading" class="text-center text-muted py-4" style="display:none;">⏳ 正在載入圖表分析…</div>
            <div id="chartsContent" style="display:none; width:100%; max-width:100%; overflow:hidden;">
                <div class="row mt-4 g-3" style="margin-left:0; margin-right:0;">
                    <div class="col-12 col-lg-4 text-center" style="min-width:0;">
                        <h6 class="text-success mb-2">📋 歷史所有資料出勤比例</h6>
                        <div class="chart-box" id="chartAll"></div>
                    </div>
                    <div class="col-12 col-lg-4 text-center" style="min-width:0;">
                        <h6 class="text-success mb-2">📅 本月出勤狀態比例 ({{ selected_month }})</h6>
                        <div class="chart-box" id="chartCurr"><p class="text-muted mt-5">本月尚無資料</p></div>
                    </div>
                    <div class="col-12 col-lg-4 text-center" style="min-width:0;">
                        <h6 class="text-success mb-2">⏮️ 上一個月出勤狀態比例</h6>
                        <div class="chart-box" id="chartPrev"><p class="text-muted mt-5">上一個月尚無資料</p></div>
                    </div>
                </div>
            </div>
        </div>
        <br><br>
        <p style="opacity: 0.7; margin: 4px 0 0 0; font-size: 12px;">Copyright &copy; 2026 คาร์ลอส. All Rights Reserved. | 系統時間: {{ today_str }}</p>
    </div>

    <style>
        /* 圖表固定在「數據統計與圖表分析」卡片內，不容許內容向外撐開。 */
        #chartsContent, #chartsContent .row, #chartsContent [class*="col-"] {
            max-width: 100%;
            min-width: 0;
        }
        #chartsContent .chart-box {
            width: 100%;
            max-width: 100%;
            min-width: 0;
            height: 320px;
            overflow: hidden;
            position: relative;
            border: 1px solid rgba(0, 245, 212, .24);
            border-radius: 14px;
            background: radial-gradient(ellipse at 50% 42%, rgba(0, 166, 251, .12), rgba(3, 8, 24, .08) 68%, transparent 100%);
            box-shadow: inset 0 0 22px rgba(0, 245, 212, .07), 0 0 14px rgba(0, 166, 251, .08);
        }
        /* Neon rim, depth shadow and hover lift for the pie slices. */
        #chartsContent .chart-box .surface,
        #chartsContent .chart-box .slices path,
        #chartsContent .chart-box path.slice {
            filter: drop-shadow(0 5px 0 rgba(0, 0, 0, .48)) drop-shadow(0 8px 5px rgba(0, 245, 212, .18));
            transition: filter .22s ease, opacity .22s ease;
        }
        #chartsContent .chart-box .slices path:hover,
        #chartsContent .chart-box path.slice:hover {
            filter: drop-shadow(0 7px 0 rgba(0, 0, 0, .55)) drop-shadow(0 0 10px rgba(0, 245, 212, .58));
            opacity: .96;
        }
        #chartsContent .chart-box .main-svg { overflow: visible; }
        #chartsContent .chart-box .plotly,
        #chartsContent .chart-box .js-plotly-plot,
        #chartsContent .chart-box .plot-container,
        #chartsContent .chart-box .svg-container {
            width: 100% !important;
            max-width: 100% !important;
        }
        @media (max-width: 991.98px) {
            #chartsContent .chart-box { height: 300px; }
        }
    </style>

    <script>
        {% if request.args.get('exported') in ('jpg', 'excel', 'pdf') %}
        if (window.parent !== window) {
            window.parent.postMessage({type:'salary-tool-open-files'}, window.location.origin);
        }
        history.replaceState(null, '', window.location.pathname + window.location.search.replace(/([?&])exported=(?:jpg|excel|pdf)(&|$)/, '$1').replace(/[?&]$/, '') + window.location.hash);
        {% endif %}
        let chartsLoaded = false;
        let chartsVisible = false;
        let plotlyLoading = null;

        // 限制 Plotly 只使用各自欄位內的寬度，避免 SVG / canvas 撐出外框。
        function plotlyConfig() {
            return {responsive:true, displayModeBar:false, scrollZoom:false};
        }

        function fitCharts() {
            if (!window.Plotly) return;
            ['chartAll', 'chartCurr', 'chartPrev'].forEach(function(id) {
                const el = document.getElementById(id);
                if (el && el.data) {
                    try { Plotly.Plots.resize(el); } catch (e) {}
                }
            });
        }

        function loadPlotly() {
            if (window.Plotly) return Promise.resolve();
            if (plotlyLoading) return plotlyLoading;
            plotlyLoading = new Promise((resolve, reject) => {
                const script = document.createElement('script');
                script.src = 'https://cdn.plot.ly/plotly-2.35.2.min.js';
                script.onload = resolve;
                script.onerror = () => reject(new Error('Plotly 載入失敗'));
                document.head.appendChild(script);
            });
            return plotlyLoading;
        }

        async function loadCharts() {
            const loading = document.getElementById('chartsLoading');
            const content = document.getElementById('chartsContent');
            const btn = document.getElementById('loadChartsBtn');
            loading.style.display = 'block';
            content.style.display = 'none';
            btn.disabled = true;

            try {
                await loadPlotly();
                // 本 app 可能掛載在路徑前綴下，不能寫死成網站根目錄 /charts。
                const chartsUrl = {{ url_for('charts') | tojson }};
                const params = new URLSearchParams({
                    month: {{ selected_month | tojson }},
                    lang: (document.documentElement.lang || 'zh-Hant')
                });
                const response = await fetch(chartsUrl + '?' + params.toString(), { cache: 'no-store' });
                if (!response.ok) throw new Error('HTTP ' + response.status);
                const result = await response.json();

                const chartOptions = plotlyConfig();
                Plotly.newPlot('chartAll', JSON.parse(result.charts[0]).data, JSON.parse(result.charts[0]).layout, chartOptions);
                if (result.charts[1]) {
                    const curr = JSON.parse(result.charts[1]);
                    Plotly.newPlot('chartCurr', curr.data, curr.layout, chartOptions);
                }
                if (result.charts[2]) {
                    const prev = JSON.parse(result.charts[2]);
                    Plotly.newPlot('chartPrev', prev.data, prev.layout, chartOptions);
                }
                document.getElementById('totalIncome').textContent = Number(result.total_income || 0).toLocaleString();
                chartsLoaded = true;
                chartsVisible = true;
                loading.style.display = 'none';
                content.style.display = 'block';
                requestAnimationFrame(function() {
                    fitCharts();
                    setTimeout(fitCharts, 80);
                });
                btn.disabled = false;
                btn.textContent = '📉 收起圖表';
            } catch (error) {
                loading.textContent = '⚠️ 圖表載入失敗，請稍後再試。';
                btn.disabled = false;
            }
        }

        function toggleCharts() {
            const content = document.getElementById('chartsContent');
            const btn = document.getElementById('loadChartsBtn');
            if (chartsVisible) {
                content.style.display = 'none';
                chartsVisible = false;
                btn.textContent = '📊 查看圖表';
                return;
            }
            if (chartsLoaded) {
                content.style.display = 'block';
                chartsVisible = true;
                btn.textContent = '📉 收起圖表';
                return;
            }
            loadCharts();
        }

    </script>
<script>
(async function(){
 const maps={
 en:{'新增':'Add','修改':'Edit','刪除':'Delete','複製':'Copy','儲存':'Save','取消':'Cancel','搜尋':'Search','清除':'Clear','完成':'Completed','未完成':'Incomplete','Paid':'Paid','休息':'Off','其他':'Other','工時':'Hours','時薪':'Hourly rate','收入':'Income','總收入':'Total income','本月':'This month','上月':'Last month','今日':'Today','日期':'Date','備註':'Notes','選擇月份':'Select month','匯出':'Export','下載':'Download','服務統計':'Service statistics','圖表':'Charts','確定':'Confirm','返回':'Back','複製到日期':'Copy to date','開始日期':'Start date','結束日期':'End date','月份':'Month','年':'Year','月':'Month','日':'Day','時':'Hours','分鐘':'Minutes','新增記錄':'Add record','修改記錄':'Edit record','刪除記錄':'Delete record','選擇日期':'Select date','開始':'Start','結束':'End','上一月':'Previous month','下一月':'Next month','上一期':'Previous period','今期':'Current period','匯出今期':'Export current period','匯出上一期':'Export previous period','目前無資料可供匯出。':'No data available to export.','歷史以來總收入累計金額：':'All-time cumulative income:','系統時間：':'System time:','圖表載入失敗，請稍後再試':'Chart loading failed. Please try again later.','新增成功':'Added successfully','儲存成功':'Saved successfully','確定刪除？':'Are you sure you want to delete this?','備註（可選）':'Notes (optional)','自訂備註':'Custom note','Paid（已出糧）':'Paid','Off（休息）':'Off','其他（自訂）':'Other (custom)','複製記錄':'Copy records','單日':'Single day','日期範圍':'Date range','套用':'Apply','設定':'Settings','收入統計':'Income statistics','工作日':'Work days','總工時':'Total hours','平均工時':'Average hours','總額':'Total','金額':'Amount','操作':'Actions','狀態':'Status','全部':'All','載入中…':'Loading…','載入中...':'Loading...','週一':'Mon','週二':'Tue','週三':'Wed','週四':'Thu','週五':'Fri','週六':'Sat','週日':'Sun','月度工資日曆':'Monthly Salary Calendar','月收入':'Monthly income','總工時':'Total hours','每日工資':'Daily pay','當日薪資':'Daily pay','本期出糧週期明細':'Current pay-period details','本期出糧週期':'Current pay period','本期':'Current period','上一期':'Previous period','今期總工時':'Current period total hours','上一期總工時':'Previous period total hours','點擊展開':'Click to expand','展開所有以往月份的日曆':'Expand all previous monthly calendars','匯出薪資單':'Export payslip','匯出今期':'Export current period','匯出上一期':'Export previous period','半月工資表':'Semi-monthly salary report','工資管理系統':'Salary Management System','輸入自訂備註':'Enter custom note','自訂備註':'Custom note','確認新增':'Confirm add','批量複製':'Copy in bulk','複製原有日期':'Source date to copy','複製開始日期':'Copy start date','複製結束日期':'Copy end date','單日可留空':'Leave blank for a single day','選擇記錄':'Select record','最新在上':'Newest first','暫無記錄可供複製':'No records available to copy','本期尚無工作薪資記錄':'No salary records for this period','提示':'Tip','請先在頂部控制台新增第一筆資料':'Please add the first record in the top control panel','數據統計與圖表分析':'Statistics and chart analysis','查看圖表':'View charts','收起圖表':'Hide charts','正在載入圖表分析':'Loading chart analysis','展開':'Expand','目前無資料可供匯出':'No data available to export','成功新增記錄':'Record added successfully','找不到要複製的原有日期記錄':'Source record to copy was not found','請選擇有效的複製日期範圍':'Please select a valid copy date range','批量複製完成':'Bulk copy completed','記錄已刪除':'Record deleted','成功新增':'Added successfully','新增失敗':'Failed to add','不能重複新增相同日子的記錄':'A record already exists for this date','系統時間':'System time','歷史以來總收入累計金額':'All-time cumulative income','工資神器':'Salary Manager','薪資管理系統':'Salary Management System','💰 累計薪水':'💰 Cumulative Salary','累計薪水':'Cumulative Salary','系統時間:':'System time:','Copyright © 2026 คาร์ลอส. All Rights Reserved.':'Copyright © 2026 Carlos. All Rights Reserved.'},
 th:{'新增':'เพิ่ม','修改':'แก้ไข','刪除':'ลบ','複製':'คัดลอก','儲存':'บันทึก','取消':'ยกเลิก','搜尋':'ค้นหา','清除':'ล้าง','完成':'เสร็จแล้ว','未完成':'ยังไม่เสร็จ','Paid':'จ่ายแล้ว','休息':'หยุด','其他':'อื่นๆ','工時':'ชั่วโมงทำงาน','時薪':'ค่าจ้างต่อชั่วโมง','收入':'รายได้','總收入':'รายได้รวม','本月':'เดือนนี้','上月':'เดือนก่อน','今日':'วันนี้','日期':'วันที่','備註':'หมายเหตุ','選擇月份':'เลือกเดือน','匯出':'ส่งออก','下載':'ดาวน์โหลด','服務統計':'สถิติบริการ','圖表':'กราฟ','確定':'ยืนยัน','返回':'กลับ','複製到日期':'คัดลอกไปยังวันที่','開始日期':'วันที่เริ่มต้น','結束日期':'วันที่สิ้นสุด','月份':'เดือน','年':'ปี','月':'เดือน','日':'วัน','新增記錄':'เพิ่มรายการ','修改記錄':'แก้ไขรายการ','刪除記錄':'ลบรายการ','選擇日期':'เลือกวันที่','開始':'เริ่มต้น','結束':'สิ้นสุด','上一月':'เดือนก่อน','下一月':'เดือนถัดไป','上一期':'งวดก่อน','今期':'งวดปัจจุบัน','匯出今期':'ส่งออกงวดปัจจุบัน','匯出上一期':'ส่งออกงวดก่อน','目前無資料可供匯出。':'ไม่มีข้อมูลสำหรับส่งออก','歷史以來總收入累計金額：':'รายได้สะสมทั้งหมด:','系統時間：':'เวลาระบบ:','圖表載入失敗，請稍後再試':'โหลดกราฟไม่สำเร็จ กรุณาลองอีกครั้ง','新增成功':'เพิ่มสำเร็จ','儲存成功':'บันทึกสำเร็จ','確定刪除？':'ยืนยันการลบหรือไม่?','備註（可選）':'หมายเหตุ (ไม่บังคับ)','自訂備註':'หมายเหตุที่กำหนดเอง','Paid（已出糧）':'จ่ายแล้ว','Off（休息）':'หยุด','其他（自訂）':'อื่นๆ (กำหนดเอง)','複製記錄':'คัดลอกรายการ','單日':'วันเดียว','日期範圍':'ช่วงวันที่','套用':'ใช้','設定':'ตั้งค่า','收入統計':'สถิติรายได้','工作日':'วันทำงาน','總工時':'ชั่วโมงรวม','平均工時':'ชั่วโมงเฉลี่ย','總額':'ยอดรวม','金額':'จำนวนเงิน','操作':'การดำเนินการ','狀態':'สถานะ','全部':'ทั้งหมด','載入中…':'กำลังโหลด…','載入中...':'กำลังโหลด...','週一':'จ.','週二':'อ.','週三':'พ.','週四':'พฤ.','週五':'ศ.','週六':'ส.','週日':'อา.','月度工資日曆':'ปฏิทินเงินเดือนรายเดือน','月收入':'รายได้ต่อเดือน','總工時':'ชั่วโมงรวม','每日工資':'ค่าจ้างรายวัน','當日薪資':'ค่าจ้างรายวัน','本期出糧週期明細':'รายละเอียดงวดจ่ายเงินปัจจุบัน','本期出糧週期':'งวดจ่ายเงินปัจจุบัน','本期':'งวดปัจจุบัน','上一期':'งวดก่อนหน้า','今期總工時':'ชั่วโมงรวมงวดปัจจุบัน','上一期總工時':'ชั่วโมงรวมงวดก่อนหน้า','點擊展開':'คลิกเพื่อขยาย','展開所有以往月份的日曆':'ขยายปฏิทินเดือนก่อนหน้าทั้งหมด','匯出薪資單':'ส่งออกสลิปเงินเดือน','匯出今期':'ส่งออกงวดปัจจุบัน','匯出上一期':'ส่งออกงวดก่อนหน้า','半月工資表':'รายงานเงินเดือนรายครึ่งเดือน','工資管理系統':'ระบบจัดการเงินเดือน','輸入自訂備註':'ป้อนหมายเหตุที่กำหนดเอง','自訂備註':'หมายเหตุที่กำหนดเอง','確認新增':'ยืนยันการเพิ่ม','批量複製':'คัดลอกหลายรายการ','複製原有日期':'วันที่ต้นทาง','複製開始日期':'วันที่เริ่มคัดลอก','複製結束日期':'วันที่สิ้นสุดการคัดลอก','單日可留空':'เว้นว่างได้หากเป็นวันเดียว','選擇記錄':'เลือกรายการ','最新在上':'รายการล่าสุดอยู่ด้านบน','暫無記錄可供複製':'ไม่มีรายการให้คัดลอก','本期尚無工作薪資記錄':'ไม่มีบันทึกค่าจ้างในงวดนี้','提示':'คำแนะนำ','請先在頂部控制台新增第一筆資料':'กรุณาเพิ่มรายการแรกที่แผงควบคุมด้านบน','數據統計與圖表分析':'สถิติและการวิเคราะห์กราฟ','查看圖表':'ดูกราฟ','收起圖表':'ซ่อนกราฟ','正在載入圖表分析':'กำลังโหลดการวิเคราะห์กราฟ','展開':'ขยาย','目前無資料可供匯出':'ไม่มีข้อมูลสำหรับส่งออก','成功新增記錄':'เพิ่มรายการสำเร็จ','找不到要複製的原有日期記錄':'ไม่พบรายการต้นทางที่จะคัดลอก','請選擇有效的複製日期範圍':'กรุณาเลือกช่วงวันที่คัดลอกที่ถูกต้อง','批量複製完成':'คัดลอกหลายรายการเสร็จแล้ว','記錄已刪除':'ลบรายการแล้ว','成功新增':'เพิ่มสำเร็จ','新增失敗':'เพิ่มไม่สำเร็จ','不能重複新增相同日子的記錄':'มีรายการของวันที่นี้อยู่แล้ว ไม่สามารถเพิ่มซ้ำได้','系統時間':'เวลาระบบ','歷史以來總收入累計金額':'รายได้สะสมทั้งหมด','工資神器':'ตัวจัดการเงินเดือน','薪資管理系統':'ระบบจัดการเงินเดือน','💰 累計薪水':'💰 เงินเดือนสะสม','累計薪水':'เงินเดือนสะสม','系統時間:':'เวลาระบบ:','Copyright © 2026 คาร์ลอส. All Rights Reserved.':'Copyright © 2026 Carlos. All Rights Reserved.'}
 };

 Object.assign(maps.en, {'總金💰':'Total 💰'});
 Object.assign(maps.th, {'總金💰':'ยอดรวม 💰'});
 // Expanded common UI vocabulary so labels, mixed text, and dynamically rendered controls are localized.
 Object.assign(maps.en, {'新增資料': 'Add data', '新增工資': 'Add salary', '工作記錄': 'Work records', '工資記錄': 'Salary records', '工資日曆': 'Salary calendar', '出糧日期': 'Payday', '出糧日': 'Payday', '月薪': 'Monthly salary', '日薪': 'Daily pay', '時薪': 'Hourly pay', '工資': 'Salary', '薪金': 'Wages', '金額': 'Amount', '工作時數': 'Working hours', '總時數': 'Total hours', '收入合計': 'Total income', '本月總收入': "This month's total income", '上月總收入': "Last month's total income", '本期收入': 'Current period income', '上期收入': 'Previous period income', '備註': 'Notes', '狀態': 'Status', '已付款': 'Paid', '未付款': 'Unpaid', '休假': 'Day off', '自訂': 'Custom', '其他': 'Other', '選擇': 'Select', '請選擇': 'Please select', '請輸入': 'Please enter', '新增日期': 'Add date', '修改日期': 'Edit date', '刪除記錄': 'Delete record', '確認刪除': 'Confirm deletion', '確定要刪除嗎？': 'Are you sure you want to delete this?', '複製日期': 'Copy date', '複製記錄至其他日期': 'Copy records to another date', '開始日期': 'Start date', '結束日期': 'End date', '單日複製': 'Copy one day', '批量複製': 'Bulk copy', '複製成功': 'Copied successfully', '複製失敗': 'Copy failed', '儲存成功': 'Saved successfully', '儲存失敗': 'Save failed', '更新成功': 'Updated successfully', '刪除成功': 'Deleted successfully', '載入失敗': 'Failed to load', '資料載入中': 'Loading data', '沒有資料': 'No data', '暫無資料': 'No data available', '服務統計': 'Service statistics', '收入統計': 'Income statistics', '工時統計': 'Hours statistics', '每月統計': 'Monthly statistics', '圖表分析': 'Chart analysis', '顯示圖表': 'Show charts', '隱藏圖表': 'Hide charts', '展開全部': 'Expand all', '收起全部': 'Collapse all', '匯出 Excel': 'Export Excel', '匯出 CSV': 'Export CSV', '匯出 PDF': 'Export PDF', '下載圖片': 'Download image', '設定': 'Settings', '返回主頁': 'Back to home', '上一頁': 'Previous', '下一頁': 'Next', '上個月': 'Previous month', '下個月': 'Next month', '星期日': 'Sunday', '星期一': 'Monday', '星期二': 'Tuesday', '星期三': 'Wednesday', '星期四': 'Thursday', '星期五': 'Friday', '星期六': 'Saturday', '總計': 'Total', '平均': 'Average', '累計': 'Cumulative', '歷史累計收入': 'Historical cumulative income', '系統時間': 'System time', '載入圖表失敗，請稍後再試': 'Chart loading failed. Please try again later.'});
 Object.assign(maps.th, {'新增資料': 'เพิ่มข้อมูล', '新增工資': 'เพิ่มค่าจ้าง', '工作記錄': 'บันทึกการทำงาน', '工資記錄': 'บันทึกเงินเดือน', '工資日曆': 'ปฏิทินเงินเดือน', '出糧日期': 'วันจ่ายเงิน', '出糧日': 'วันจ่ายเงิน', '月薪': 'เงินเดือนรายเดือน', '日薪': 'ค่าจ้างรายวัน', '時薪': 'ค่าจ้างต่อชั่วโมง', '工資': 'เงินเดือน', '薪金': 'ค่าจ้าง', '金額': 'จำนวนเงิน', '工作時數': 'ชั่วโมงทำงาน', '總時數': 'ชั่วโมงรวม', '收入合計': 'รายได้รวม', '本月總收入': 'รายได้รวมเดือนนี้', '上月總收入': 'รายได้รวมเดือนก่อน', '本期收入': 'รายได้งวดปัจจุบัน', '上期收入': 'รายได้งวดก่อน', '備註': 'หมายเหตุ', '狀態': 'สถานะ', '已付款': 'จ่ายแล้ว', '未付款': 'ยังไม่จ่าย', '休假': 'วันหยุด', '自訂': 'กำหนดเอง', '其他': 'อื่นๆ', '選擇': 'เลือก', '請選擇': 'กรุณาเลือก', '請輸入': 'กรุณากรอก', '新增日期': 'เพิ่มวันที่', '修改日期': 'แก้ไขวันที่', '刪除記錄': 'ลบบันทึก', '確認刪除': 'ยืนยันการลบ', '確定要刪除嗎？': 'คุณแน่ใจหรือไม่ว่าต้องการลบ?', '複製日期': 'คัดลอกวันที่', '複製記錄至其他日期': 'คัดลอกบันทึกไปยังวันอื่น', '開始日期': 'วันที่เริ่มต้น', '結束日期': 'วันที่สิ้นสุด', '單日複製': 'คัดลอกวันเดียว', '批量複製': 'คัดลอกหลายรายการ', '複製成功': 'คัดลอกสำเร็จ', '複製失敗': 'คัดลอกไม่สำเร็จ', '儲存成功': 'บันทึกสำเร็จ', '儲存失敗': 'บันทึกไม่สำเร็จ', '更新成功': 'อัปเดตสำเร็จ', '刪除成功': 'ลบสำเร็จ', '載入失敗': 'โหลดไม่สำเร็จ', '資料載入中': 'กำลังโหลดข้อมูล', '沒有資料': 'ไม่มีข้อมูล', '暫無資料': 'ไม่มีข้อมูล', '服務統計': 'สถิติบริการ', '收入統計': 'สถิติรายได้', '工時統計': 'สถิติชั่วโมงทำงาน', '每月統計': 'สถิติรายเดือน', '圖表分析': 'วิเคราะห์กราฟ', '顯示圖表': 'แสดงกราฟ', '隱藏圖表': 'ซ่อนกราฟ', '展開全部': 'ขยายทั้งหมด', '收起全部': 'ย่อทั้งหมด', '匯出 Excel': 'ส่งออก Excel', '匯出 CSV': 'ส่งออก CSV', '匯出 PDF': 'ส่งออก PDF', '下載圖片': 'ดาวน์โหลดรูปภาพ', '設定': 'ตั้งค่า', '返回主頁': 'กลับหน้าหลัก', '上一頁': 'ก่อนหน้า', '下一頁': 'ถัดไป', '上個月': 'เดือนก่อน', '下個月': 'เดือนถัดไป', '星期日': 'วันอาทิตย์', '星期一': 'วันจันทร์', '星期二': 'วันอังคาร', '星期三': 'วันพุธ', '星期四': 'วันพฤหัสบดี', '星期五': 'วันศุกร์', '星期六': 'วันเสาร์', '總計': 'รวม', '平均': 'เฉลี่ย', '累計': 'สะสม', '歷史累計收入': 'รายได้สะสมย้อนหลัง', '系統時間': 'เวลาระบบ', '載入圖表失敗，請稍後再試': 'โหลดกราฟไม่สำเร็จ กรุณาลองอีกครั้ง'});
 // job date-field language optimization: labels and date controls in Add/Copy/Edit tabs.
 Object.assign(maps.en, {
   '工作日期':'Work Date', '複製開始日期':'Copy Start Date',
   '複製結束日期（單日可留空）':'Copy End Date (leave blank for one day)',
   '📋 複製原有日期':'📋 Source Date to Copy', '日期':'Date'
 });
 Object.assign(maps.th, {
   '工作日期':'วันที่ทำงาน', '複製開始日期':'วันที่เริ่มคัดลอก',
   '複製結束日期（單日可留空）':'วันที่สิ้นสุดการคัดลอก (เว้นว่างหากคัดลอกวันเดียว)',
   '📋 複製原有日期':'📋 วันที่ต้นทางสำหรับคัดลอก', '日期':'วันที่'
 });

 // Targeted fixes for labels previously remaining in Chinese.
 Object.assign(maps.en, {'總金💰': 'Total💰', '總金': 'Total', '更新': 'Update', '更新記錄': 'Update record', '更新成功': 'Updated successfully', '更新失敗': 'Update failed', '修改/刪除': 'Edit / Delete', '月度工資日曆': 'Monthly Salary Calendar', '月度工資日曆 (最近)': 'Monthly Salary Calendar (Recent)', '(最近)': '(Recent)', '最近': 'Recent', '星期日': 'Sunday', '星期天': 'Sunday', '星期一': 'Monday', '星期二': 'Tuesday', '星期三': 'Wednesday', '星期四': 'Thursday', '星期五': 'Friday', '星期六': 'Saturday', '星期': 'Day', '每日薪資明細表': 'Daily Salary Details', '日期': 'Date', '工時': 'Hours', '當日薪資': 'Daily Pay', '備註': 'Notes', '本期出糧週期明細': 'Current Pay-period Details', '出糧週期': 'Pay Period', '週期開始': 'Period Start', '週期結束': 'Period End', '總工時': 'Total Hours', '總薪資': 'Total Pay', '本期': 'Current Period', '上期': 'Previous Period', '新增': 'Add', '儲存': 'Save', '取消': 'Cancel', '確定': 'Confirm', '選擇日期': 'Select Date', '日期範圍': 'Date Range', '匯出': 'Export', '下載': 'Download', '操作': 'Actions', '金額': 'Amount', '總計': 'Total', '工資': 'Salary', '薪資': 'Pay', '目前無資料': 'No data available', '沒有資料': 'No data'});
 Object.assign(maps.th, {'總金💰': 'ยอดรวม💰', '總金': 'ยอดรวม', '更新': 'อัปเดต', '更新記錄': 'อัปเดตรายการ', '更新成功': 'อัปเดตสำเร็จ', '更新失敗': 'อัปเดตไม่สำเร็จ', '修改/刪除': 'แก้ไข / ลบ', '月度工資日曆': 'ปฏิทินเงินเดือนรายเดือน', '月度工資日曆 (最近)': 'ปฏิทินเงินเดือนรายเดือน (ล่าสุด)', '(最近)': '(ล่าสุด)', '最近': 'ล่าสุด', '星期日': 'วันอาทิตย์', '星期天': 'วันอาทิตย์', '星期一': 'วันจันทร์', '星期二': 'วันอังคาร', '星期三': 'วันพุธ', '星期四': 'วันพฤหัสบดี', '星期五': 'วันศุกร์', '星期六': 'วันเสาร์', '星期': 'วัน', '每日薪資明細表': 'รายละเอียดค่าจ้างรายวัน', '日期': 'วันที่', '工時': 'ชั่วโมงทำงาน', '當日薪資': 'ค่าจ้างรายวัน', '備註': 'หมายเหตุ', '本期出糧週期明細': 'รายละเอียดงวดจ่ายเงินปัจจุบัน', '出糧週期': 'งวดจ่ายเงิน', '週期開始': 'เริ่มงวด', '週期結束': 'สิ้นสุดงวด', '總工時': 'ชั่วโมงรวม', '總薪資': 'ค่าจ้างรวม', '本期': 'งวดปัจจุบัน', '上期': 'งวดก่อนหน้า', '新增': 'เพิ่ม', '儲存': 'บันทึก', '取消': 'ยกเลิก', '確定': 'ยืนยัน', '選擇日期': 'เลือกวันที่', '日期範圍': 'ช่วงวันที่', '匯出': 'ส่งออก', '下載': 'ดาวน์โหลด', '操作': 'การดำเนินการ', '金額': 'จำนวนเงิน', '總計': 'รวม', '工資': 'ค่าจ้าง', '薪資': 'ค่าจ้าง', '目前無資料': 'ไม่มีข้อมูล', '沒有資料': 'ไม่มีข้อมูล'});
 Object.assign(maps.en, {'📅 同步返工日去日曆 App（只顯示返工日）': '📅 Sync work days to calendar app (work days only)'});
 Object.assign(maps.th, {'📅 同步返工日去日曆 App（只顯示返工日）': '📅 ซิงก์วันทำงานไปยังแอปปฏิทิน (เฉพาะวันทำงาน)'});
 let lang='zh-Hant';
 try { const r=await fetch('/get_language',{credentials:'same-origin',cache:'no-store'}); if(r.ok){const d=await r.json();lang=d.language||lang;} } catch(e) { console.warn('Cannot read shared language setting',e); }
 document.documentElement.lang=lang==='en'?'en':lang==='th'?'th':'zh-Hant';
 document.querySelectorAll('input[type="date"]').forEach(el => {
   el.setAttribute('lang', document.documentElement.lang);
   el.setAttribute('aria-label', lang==='en' ? 'Work Date' : lang==='th' ? 'วันที่ทำงาน' : '工作日期');
 });
 if(lang==='zh-Hant') return;
 const map=maps[lang]||{};
 function translate(root){
  const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT); const nodes=[]; let n;
  while((n=walker.nextNode())) nodes.push(n);
  const keys=Object.keys(map).sort((a,b)=>b.length-a.length);
  for(const node of nodes){
   let raw=node.nodeValue;
   if(!raw || !/[\u3400-\u9fff]/.test(raw)) continue;
   // Translate the complete dynamic label, including the rendered month count.
   const olderMonths = raw.match(/📂\\s*展開所有以往月份的日曆\\s*\\(共\\s*(\\d+)\\s*個月份\\)/);
   if (olderMonths) {
    const count = olderMonths[1];
    const localized = lang === 'en'
      ? `📂 Expand all previous monthly calendars (${count} months)`
      : `📂 ขยายปฏิทินเดือนก่อนหน้าทั้งหมด (${count} เดือน)`;
    raw = raw.replace(olderMonths[0], localized);
   }
   // Edit/delete record selector label.
   if (lang === 'en') raw = raw.replace(/紀錄:/g, 'Record:');
   else if (lang === 'th') raw = raw.replace(/紀錄:/g, 'รายการ:');
   const trimmed=raw.trim();
   const weekdayShort = lang==='en' ? {'一':'Mon','二':'Tue','三':'Wed','四':'Thu','五':'Fri','六':'Sat','日':'Sun'} : {'一':'จ.','二':'อ.','三':'พ.','四':'พฤ.','五':'ศ.','六':'ส.','日':'อา.'};
   if (weekdayShort[trimmed]) { node.nodeValue=raw.replace(trimmed, weekdayShort[trimmed]); continue; }
   for(const key of keys){ if(key && raw.includes(key)) raw=raw.split(key).join(map[key]); }
   if(raw!==node.nodeValue) node.nodeValue=raw;
  }
  root.querySelectorAll('input,textarea,button,option,label,th,a,summary,[title],[aria-label]').forEach(el=>{
   for(const attr of ['placeholder','title','aria-label','value']){let v=el.getAttribute(attr);if(v){for(const key of keys){if(key&&v.includes(key))v=v.split(key).join(map[key]);}el.setAttribute(attr,v);}}
   if(el.children.length===0){let t=el.textContent;for(const key of keys){if(key&&t.includes(key))t=t.split(key).join(map[key]);}if(t!==el.textContent)el.textContent=t;}
  });
 }

 // Targeted fixes for remaining hard-coded Chinese labels and units.
 const extraEn = {
  '總工時':'Total Hours','小時':'hours','工作日數':'Work Days','天':'days',
  '週一':'Monday','週二':'Tuesday','週三':'Wednesday','週四':'Thursday','週五':'Friday','週六':'Saturday','週日':'Sunday',
  '星期一':'Monday','星期二':'Tuesday','星期三':'Wednesday','星期四':'Thursday','星期五':'Friday','星期六':'Saturday','星期日':'Sunday',
  '更新':'Update','修改/刪除':'Edit / Delete','最近':'Recent','本期出糧週期明細':'Current Pay-period Details',
  '📊 本期出糧週期明細':'📊 Current Pay-period Details','💰 累計薪水':'💰 Cumulative Salary','累計薪水':'Cumulative Salary','薪資管理系統':'Salary Management System','系統時間:':'System time:','📅 工作日數':'📅 Work Days','⏱️ 總工時':'⏱️ Total Hours',
  '📋 歷史所有資料出勤比例':'📋 Attendance Ratio — All Historical Data','歷史所有資料出勤比例':'Attendance Ratio — All Historical Data',
  '📅 本月出勤狀態比例':'📅 This Month’s Attendance Status Ratio','本月出勤狀態比例':'This Month’s Attendance Status Ratio',
  '⏮️ 上一個月出勤狀態比例':'⏮️ Previous Month’s Attendance Status Ratio','上一個月出勤狀態比例':'Previous Month’s Attendance Status Ratio',
  '本月尚無資料':'No data for this month yet','上一個月尚無資料':'No data for the previous month yet'
 };
 const extraTh = {
  '總工時':'ชั่วโมงรวม','小時':'ชั่วโมง','工作日數':'วันทำงาน','天':'วัน',
  '週一':'จันทร์','週二':'อังคาร','週三':'พุธ','週四':'พฤหัสบดี','週五':'ศุกร์','週六':'เสาร์','週日':'อาทิตย์',
  '星期一':'วันจันทร์','星期二':'วันอังคาร','星期三':'วันพุธ','星期四':'วันพฤหัสบดี','星期五':'วันศุกร์','星期六':'วันเสาร์','星期日':'วันอาทิตย์',
  '更新':'อัปเดต','修改/刪除':'แก้ไข / ลบ','最近':'ล่าสุด','本期出糧週期明細':'รายละเอียดงวดจ่ายเงินปัจจุบัน',
  '📊 本期出糧週期明細':'📊 รายละเอียดงวดจ่ายเงินปัจจุบัน','💰 累計薪水':'💰 เงินเดือนสะสม','累計薪水':'เงินเดือนสะสม','薪資管理系統':'ระบบจัดการเงินเดือน','系統時間:':'เวลาระบบ:','📅 工作日數':'📅 วันทำงาน','⏱️ 總工時':'⏱️ ชั่วโมงรวม',
  '📋 歷史所有資料出勤比例':'📋 สัดส่วนการเข้างานจากข้อมูลย้อนหลังทั้งหมด','歷史所有資料出勤比例':'สัดส่วนการเข้างานจากข้อมูลย้อนหลังทั้งหมด',
  '📅 本月出勤狀態比例':'📅 สัดส่วนสถานะการเข้างานของเดือนนี้','本月出勤狀態比例':'สัดส่วนสถานะการเข้างานของเดือนนี้',
  '⏮️ 上一個月出勤狀態比例':'⏮️ สัดส่วนสถานะการเข้างานของเดือนก่อน','上一個月出勤狀態比例':'สัดส่วนสถานะการเข้างานของเดือนก่อน',
  '本月尚無資料':'เดือนนี้ยังไม่มีข้อมูล','上一個月尚無資料':'เดือนก่อนยังไม่มีข้อมูล'
 };
 Object.assign(maps.en, extraEn);
 Object.assign(maps.th, extraTh);

 translate(document.body);
 // Also translate UI created later by calendar, modal and chart interactions.
 let queued=false; new MutationObserver(()=>{if(queued)return;queued=true;requestAnimationFrame(()=>{queued=false;translate(document.body);});}).observe(document.body,{childList:true,subtree:true,characterData:true});
})();
</script>
<script>
(function(){
  // Built-in synthesized click sound: no external MP3/WAV file required.
  let audioContext=null;
  function play(){
    // Always plays at full volume (1.0); there is no sound setting.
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
(function () {
  const btn = document.getElementById('jobMonthlySpeechBtn');
  const stopBtn = document.getElementById('jobMonthlySpeechStopBtn');
  if (!btn) return;
  const setSpeechStatus = function (status) {
    btn.dataset.speechStatus = status;
    if (stopBtn) stopBtn.style.display = status === 'playing' ? 'inline-flex' : 'none';
  };
  if (!('speechSynthesis' in window) || !('SpeechSynthesisUtterance' in window)) {
    // Keep the feature silent when speech synthesis is unavailable; do not show alerts.
    btn.addEventListener('click', function () { setSpeechStatus('idle'); });
    return;
  }
  const synth = window.speechSynthesis;
  if (stopBtn) stopBtn.addEventListener('click', function () {
    try { synth.cancel(); } catch (_) {}
    setSpeechStatus('idle');
  });
  let voices = [];
  function loadVoices() { try { voices = synth.getVoices() || []; } catch (_) { voices = []; } }
  loadVoices();
  if (typeof synth.addEventListener === 'function') synth.addEventListener('voiceschanged', loadVoices);
  else if ('onvoiceschanged' in synth) synth.onvoiceschanged = loadVoices;

  btn.addEventListener('click', function () {
    // Keep speechSynthesis.speak() directly inside the user gesture for iOS.
    const langAttr = String(document.documentElement.lang || 'zh-Hant').toLowerCase();
    const lang = langAttr.startsWith('th') ? 'th' : (langAttr === 'en' || langAttr.startsWith('en-')) ? 'en' : 'zh-Hant';
    const hours = Number(btn.dataset.hours || 0);
    const monthPay = Number(btn.dataset.monthPay || 0);
    const total = Number(btn.dataset.total || 0);
    const fmt = n => new Intl.NumberFormat(lang === 'th' ? 'th-TH' : lang === 'en' ? 'en-HK' : 'zh-HK', {maximumFractionDigits: 2}).format(n);
    let text, voiceLang, voicePattern;
    if (lang === 'en') {
      text = `This month's total working hours are ${fmt(hours)}. Monthly income is ${fmt(monthPay)} Hong Kong dollars. Total earnings are ${fmt(total)} Hong Kong dollars. Keep up the good work!`;
      voiceLang = 'en-HK'; voicePattern = /^en(-|$)/i;
    } else if (lang === 'th') {
      text = `ชั่วโมงทำงานรวมของเดือนนี้คือ ${fmt(hours)} ชั่วโมง รายได้ต่อเดือนคือ ${fmt(monthPay)} ดอลลาร์ฮ่องกง ยอดเงินรวมคือ ${fmt(total)} ดอลลาร์ฮ่องกง สู้ ๆ ตั้งใจทำงานต่อไป!`;
      voiceLang = 'th-TH'; voicePattern = /^th(-|$)/i;
    } else {
      text = `今個月總工時係 ${fmt(hours)} 小時，人工係 ${fmt(monthPay)} 港元，總金額係 ${fmt(total)} 港元，加油努力！禮拜六仲有雞翼`;
      voiceLang = 'zh-HK'; voicePattern = /^(zh-hk|yue|zh-mo)(-|$)/i;
    }

    loadVoices();
    const norm = value => String(value || '').toLowerCase().replace(/_/g, '-');
    const wanted = norm(voiceLang);
    let voice = voices.find(v => norm(v.lang) === wanted);
    if (!voice) voice = voices.find(v => voicePattern.test(norm(v.lang)));
    if (!voice && lang === 'zh-Hant') voice = voices.find(v => /^zh(-|$)/i.test(norm(v.lang)));

    // Do not block iOS when its voice list is empty or does not expose a matching
    // voice. Set the BCP-47 language and let the OS choose its own installed voice.
    // If a matching voice exists, prefer it; otherwise still attempt native synthesis.
    try {
      synth.cancel();
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.lang = voice ? (voice.lang || voiceLang) : voiceLang;
      if (voice) utterance.voice = voice;
      utterance.rate = 0.9;
      setSpeechStatus('idle');
      utterance.onstart = function () { setSpeechStatus('playing'); };
      utterance.onend = function () { setSpeechStatus('idle'); };
      utterance.onerror = function () {
        // Fail silently as requested; always hide the stop button on failure.
        setSpeechStatus('idle');
      };
      synth.speak(utterance);
      // Some iOS versions do not start synthesis unless resumed after cancel().
      if (typeof synth.resume === 'function') synth.resume();
    } catch (err) {
      // Fail silently; never interrupt the user with a speech error notification.
      setSpeechStatus('idle');
    }
  });
})();
</script>

<script>
(function () {
    const popup = document.getElementById('jobCalendarActionPopup');
    if (!popup) return;
    document.body.appendChild(popup);
    let selectedDate = '';
    let activeCell = null;
    function positionPopup(cell) {
        const rect = cell.getBoundingClientRect();
        popup.hidden = false;
        const width = popup.offsetWidth || 172;
        const height = popup.offsetHeight || 50;
        const viewLeft = Math.min(Math.max(8, rect.left + rect.width / 2 - width / 2), Math.max(8, window.innerWidth - width - 8));
        let top = rect.bottom + window.scrollY + 6;
        if (rect.bottom + 6 + height > window.innerHeight - 8 && rect.top - height - 6 >= 8) top = rect.top + window.scrollY - height - 6;
        popup.style.left = (viewLeft + window.scrollX) + 'px';
        popup.style.top = top + 'px';
    }
    const panel = document.getElementById('controlPanelCollapse');

    function hidePopup() { popup.hidden = true; activeCell = null; }
    function updatePopupActions(hasRecord) {
        popup.querySelectorAll('[data-requires-record="1"]').forEach(function (button) {
            button.hidden = !hasRecord;
        });
    }
    function openPanel(tabSelector) {
        if (panel && window.bootstrap && bootstrap.Collapse) {
            bootstrap.Collapse.getOrCreateInstance(panel, {toggle:false}).show();
        } else if (panel) {
            panel.classList.add('show');
        }
        if (tabSelector && window.bootstrap && bootstrap.Tab) {
            const tab = document.querySelector('[data-bs-target="' + tabSelector + '"]');
            if (tab) bootstrap.Tab.getOrCreateInstance(tab).show();
        }
    }
    function setDateAndSubmit(action) {
        const addDate = document.querySelector('#add-tab input[name="date"]');
        const source = document.querySelector('#copy-tab select[name="source_date"]');
        const targetStart = document.querySelector('#copy-tab input[name="target_start"]');
        const targetEnd = document.querySelector('#copy-tab input[name="target_end"]');
        const editSelect = document.getElementById('editSelect');

        if (action === 'add') {
            if (addDate) addDate.value = selectedDate;
            openPanel('#add-tab');
        } else if (action === 'copy') {
            if (source) {
                const opt = Array.from(source.options).find(o => o.value === selectedDate);
                if (opt) source.value = selectedDate;
            }
            if (targetStart) targetStart.value = selectedDate;
            if (targetEnd) targetEnd.value = '';
            openPanel('#copy-tab');
        } else if (action === 'edit' || action === 'delete') {
            if (editSelect) {
                const opt = Array.from(editSelect.options).find(o => o.dataset.date === selectedDate);
                if (opt) {
                    editSelect.value = opt.value;
                    if (typeof window.loadEditData === 'function') window.loadEditData(editSelect);
                    openPanel('#edit-tab');
                    if (action === 'delete') {
                        const idx = document.getElementById('delete_index');
                        if (idx) idx.value = opt.value;
                        const form = document.getElementById('deleteForm');
                        if (form) form.requestSubmit ? form.requestSubmit() : form.submit();
                    }
                } else {
                    openPanel('#add-tab');
                    if (addDate) addDate.value = selectedDate;
                }
            } else {
                openPanel('#add-tab');
                if (addDate) addDate.value = selectedDate;
            }
        }
        hidePopup();
    }

    document.addEventListener('click', function (event) {
        const day = event.target.closest('.job-calendar-day');
        if (day) {
            event.preventDefault();
            selectedDate = day.dataset.date || '';
            activeCell = day;
            updatePopupActions(day.dataset.hasRecord === '1');
            positionPopup(day);
            return;
        }
        const actionButton = event.target.closest('[data-job-action]');
        if (actionButton && popup.contains(actionButton)) {
            setDateAndSubmit(actionButton.dataset.jobAction);
            return;
        }
        if (!popup.contains(event.target)) hidePopup();
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') hidePopup();
    });
    window.addEventListener('resize', function () { if (activeCell && !popup.hidden) positionPopup(activeCell); });

    // Keep the control panel, active tab and viewport position after a form action reloads the page.
    document.querySelectorAll('#controlPanelCollapse form[method="POST"]').forEach(function (form) {
        form.addEventListener('submit', function () {
            try {
                const activeTab = document.querySelector('#controlTab .nav-link.active');
                sessionStorage.setItem('jobPanelRestore', JSON.stringify({
                    scrollY: window.scrollY,
                    tab: activeTab ? activeTab.getAttribute('data-bs-target') : '#add-tab'
                }));
            } catch (e) {}
        });
    });
    window.addEventListener('DOMContentLoaded', function () {
        try {
            const saved = sessionStorage.getItem('jobPanelRestore');
            if (!saved) return;
            sessionStorage.removeItem('jobPanelRestore');
            const state = JSON.parse(saved);
            openPanel(state.tab || '#add-tab');
            requestAnimationFrame(function () {
                window.scrollTo(0, Number(state.scrollY) || 0);
            });
        } catch (e) {}
    });
})();
</script>

<script id="jobCustomDatePickerScript">
(function(){
 'use strict';
 if(window.__jobCustomDatePickerReady)return;
 window.__jobCustomDatePickerReady=true;
 const popup=document.createElement('div');popup.id='jobDatePickerPopup';popup.hidden=true;
 document.body.appendChild(popup);
 // Keep clicks inside the picker from reaching the outside-click closer.
 // Month navigation rebuilds the popup DOM and detaches the clicked arrow.
 popup.addEventListener('click',e=>e.stopPropagation());
 let activeInput=null,viewYear=0,viewMonth=0;
 const weekdays=['日','一','二','三','四','五','六'];
 const pad=n=>String(n).padStart(2,'0');
 const toISO=(y,m,d)=>`${y}-${pad(m+1)}-${pad(d)}`;
 function parse(v){const m=/^(\\d{4})-(\\d{2})-(\\d{2})$/.exec(v||'');return m?{y:+m[1],m:+m[2]-1,d:+m[3]}:null;}
 function today(){const d=new Date();return {y:d.getFullYear(),m:d.getMonth(),d:d.getDate()};}
 function display(v){const d=parse(v);return d?`${pad(d.d)}/${pad(d.m+1)}/${d.y}`:'選擇日期';}
 function updateTrigger(input){const t=input._jobDateTrigger;if(t){const label=t.querySelector('.job-date-label');if(label)label.textContent=display(input.value);}}
 function close(){popup.hidden=true;activeInput=null;}
 function commit(value){
   if(!activeInput)return;
   activeInput.value=value;
   activeInput.dispatchEvent(new Event('input',{bubbles:true}));
   activeInput.dispatchEvent(new Event('change',{bubbles:true}));
   updateTrigger(activeInput);close();
 }
 function render(){
   const selected=parse(activeInput.value),first=new Date(viewYear,viewMonth,1).getDay();
   const count=new Date(viewYear,viewMonth+1,0).getDate();
   popup.innerHTML='';
   const head=document.createElement('div');head.className='dp-head';
   const prev=document.createElement('button');prev.type='button';prev.className='dp-nav';prev.textContent='‹';prev.setAttribute('aria-label','上一個月');
   prev.onclick=()=>{viewMonth--;if(viewMonth<0){viewMonth=11;viewYear--;}render();};
   const title=document.createElement('div');title.className='dp-title';
   title.textContent=new Date(viewYear,viewMonth,1).toLocaleDateString(document.documentElement.lang||'zh-Hant',{year:'numeric',month:'long'});
   const next=document.createElement('button');next.type='button';next.className='dp-nav';next.textContent='›';next.setAttribute('aria-label','下一個月');
   next.onclick=()=>{viewMonth++;if(viewMonth>11){viewMonth=0;viewYear++;}render();};
   head.append(prev,title,next);popup.append(head);
   const grid=document.createElement('div');grid.className='dp-grid';
   weekdays.forEach(w=>{const e=document.createElement('div');e.className='dp-week';e.textContent=w;grid.append(e);});
   for(let i=0;i<first;i++){const blank=document.createElement('span');grid.append(blank);}
   for(let day=1;day<=count;day++){
     const b=document.createElement('button');b.type='button';b.className='dp-day';b.textContent=day;
     if(selected&&selected.y===viewYear&&selected.m===viewMonth&&selected.d===day)b.classList.add('dp-selected');
     const t=today();if(t.y===viewYear&&t.m===viewMonth&&t.d===day)b.classList.add('dp-today');
     b.addEventListener('click',()=>commit(toISO(viewYear,viewMonth,day)));
     grid.append(b);
   }
   popup.append(grid);
   const foot=document.createElement('div');foot.className='dp-foot';
   const clear=document.createElement('button');clear.type='button';clear.textContent='清除';clear.onclick=()=>commit('');
   const now=document.createElement('button');now.type='button';now.textContent='今天';now.onclick=()=>{const t=today();commit(toISO(t.y,t.m,t.d));};
   foot.append(clear,now);popup.append(foot);
 }
 function open(input,trigger){
   activeInput=input;const d=parse(input.value)||today();viewYear=d.y;viewMonth=d.m;render();popup.hidden=false;
   const r=trigger.getBoundingClientRect(),w=270,h=popup.offsetHeight;
   popup.style.left=Math.max(8,Math.min(r.left,window.innerWidth-w-8))+'px';
   popup.style.top=(r.bottom+h+8>window.innerHeight?Math.max(8,r.top-h-8):r.bottom+6)+'px';
 }
 document.querySelectorAll('input[type="date"]').forEach(input=>{
   const trigger=document.createElement('button');trigger.type='button';trigger.className='job-date-trigger';
   const label=document.createElement('span');label.className='job-date-label';label.textContent=display(input.value);
   const icon=document.createElement('span');icon.className='job-date-icon';icon.textContent='📅';
   trigger.append(label,icon);input._jobDateTrigger=trigger;
   input.dataset.jobDateRequired=input.required?'1':'0';
   input.type='hidden';input.required=false;
   input.insertAdjacentElement('afterend',trigger);
   trigger.addEventListener('click',()=>open(input,trigger));
   input.addEventListener('change',()=>updateTrigger(input));
 });
 // Keep the visible date label synchronized when existing scripts assign .value directly.
 const editDate=document.getElementById('edit_date');
 if(editDate){
   const original=window.loadEditData;
   if(typeof original==='function'){
     window.loadEditData=function(sel){original(sel);updateTrigger(editDate);};
   }
 }
 document.addEventListener('click',e=>{if(!popup.hidden&&!popup.contains(e.target)&&!e.target.closest('.job-date-trigger'))close();});
 document.addEventListener('keydown',e=>{if(e.key==='Escape')close();});
 window.addEventListener('resize',close);window.addEventListener('scroll',close,true);
 // Reproduce native required-date validation for hidden ISO date fields.
 document.addEventListener('submit',e=>{
   const form=e.target;
   if(!(form instanceof HTMLFormElement))return;
   const missing=[...form.querySelectorAll('input[type="hidden"][data-job-date-required="1"]')].find(i=>!i.value);
   if(missing){e.preventDefault();const trigger=missing._jobDateTrigger;if(trigger)trigger.click();}
 },true);
 // Date values set by the calendar's add/copy/edit actions are reflected on the trigger.
 ['#add-tab input[name="date"]','#copy-tab input[name="target_start"]','#copy-tab input[name="target_end"]','#edit_date'].forEach(sel=>{
   const input=document.querySelector(sel);if(!input)return;
   const desc=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value');
   if(!desc||!desc.get||!desc.set)return;
   let current=input.value;
   Object.defineProperty(input,'value',{
     configurable:true,enumerable:desc.enumerable,
     get(){return desc.get.call(this);},
     set(v){desc.set.call(this,v);updateTrigger(this);}
   });
 });
})();
</script>

<script>
(function () {
    function csrfToken() {
        var m = document.cookie.match(/(?:^|;\\s*)csrf_token=([^;]+)/);
        return m ? decodeURIComponent(m[1]) : '';
    }
    function inject(form) {
        if (!form || (form.method || '').toLowerCase() !== 'post') return;
        var token = csrfToken();
        if (!token) return;
        var field = form.querySelector('input[name="csrf_token"]');
        if (!field) {
            field = document.createElement('input');
            field.type = 'hidden';
            field.name = 'csrf_token';
            form.appendChild(field);
        }
        field.value = token;
    }
    document.addEventListener('DOMContentLoaded', function () {
        document.querySelectorAll('form[method="POST"], form[method="post"]').forEach(inject);
    });
    document.addEventListener('submit', function (e) { inject(e.target); }, true);
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    # SALARY_HOST defaults to 0.0.0.0 (LAN reachable); set SALARY_HOST=127.0.0.1 to restrict to this machine / a reverse proxy.
    app.run(host=os.environ.get("SALARY_HOST", "0.0.0.0"), port=8501, debug=False, use_reloader=False)
