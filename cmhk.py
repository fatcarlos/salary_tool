import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from urllib.parse import urlsplit

from flask import Flask, Response, g, redirect, render_template_string, request, send_file, session, url_for
from markupsafe import escape
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JSON_DIR = os.path.join(BASE_DIR, "json")
WORK_ID = os.path.splitext(os.path.basename(os.path.abspath(__file__)))[0]
WORK_TITLE = "散工"
_CALENDAR_STATE_FILE = os.path.join(
    JSON_DIR, f".{WORK_ID}_calendar_feed_state.json")

app = Flask(__name__)
app.secret_key = os.urandom(32)
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024
app.config['MAX_FORM_MEMORY_SIZE'] = 64 * 1024
app.config['MAX_FORM_PARTS'] = 100
app.config['SESSION_COOKIE_NAME'] = f"{WORK_ID}_session"
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = True
app.config['SESSION_COOKIE_HTTPONLY'] = True

# Only trust forwarded headers when the deployment explicitly says a
# trusted reverse proxy is in front of this app.
if os.environ.get('SALARY_TRUST_PROXY', '').strip().lower() in ('1', 'true', 'yes', 'on'):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)

DATA_FILE = os.path.join(JSON_DIR, f"{WORK_ID}.json")
DATA_BACKUP_FILE = DATA_FILE + ".bak"
DATA_CORRUPT_FILE = DATA_FILE + ".corrupt"
CONFIG_FILE = os.path.join(JSON_DIR, "config.json")
PAID_REPORT_DIR = os.path.join(BASE_DIR, "export")

# Generic interface for the portal coordinator: everything job-specific
# the portal needs is supplied at runtime, not hard-coded here.
PORTAL_APP = {
    "prefix_rewrite": False,
    "pane_frameless": False,
    "app_attr": "app",
    "set_data_file_attr": "set_data_file",
    "configure_attr": "configure_work",
    "set_work_title_attr": "set_work_title",
    "public_paths": ("/calendar.ics", "/cyberpunk2077.jpg"),
}

def set_work_title(title):
    global WORK_TITLE
    cleaned = " ".join(str(title or "").split()).strip()
    WORK_TITLE = cleaned[:40].rstrip() if cleaned else "散工"

def configure_work(work_id, title=None):
    """Portal coordinator hook: set this job's id and display title."""
    global WORK_ID, _CALENDAR_STATE_FILE
    candidate = str(work_id or "").strip()
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", candidate):
        WORK_ID = candidate
    set_work_title(title)
    try:
        app.config['SESSION_COOKIE_NAME'] = f"{WORK_ID}_session"
    except Exception:
        pass
    _CALENDAR_STATE_FILE = os.path.join(
        JSON_DIR, f".{WORK_ID}_calendar_feed_state.json")
    return WORK_ID, WORK_TITLE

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

DEFAULT_HOURS = 8
DEFAULT_RATE = 125
CSRF_COOKIE = "csrf_token"
_CSRF_RE = re.compile(r'^[A-Za-z0-9_-]{32,128}$')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_DECIMAL_RE = re.compile(r'^\+?(?:\d+(?:\.\d*)?|\.\d+)$')
_DATA_LOCK = threading.RLock()
_data_thread_lock = _DATA_LOCK
_data_lock_state = threading.local()
DATA_LOCK_FILE = DATA_FILE + ".lock"

@contextmanager
def _data_lock():
    # Reentrant thread lock + cross-process flock, so
    # concurrent processes cannot interleave a read-modify-write.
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
_EXPORT_LOCK = threading.Lock()
_EXPORT_TIMES = defaultdict(deque)
_EXPORT_GLOBAL_TIMES = deque()

PORTAL_ACCESS_COOKIE = "portal_access"
PORTAL_SECRET = os.environ.get("IFRAME_SECRET_KEY", "")

def _read_config():
    """Return (config_dict_or_None, file_present). Never raises."""
    try:
        with open(CONFIG_FILE, "rb") as f:
            raw = f.read(256 * 1024 + 1)
    except FileNotFoundError:
        return {}, False
    except OSError:
        return None, True
    if len(raw) > 256 * 1024:
        return None, True
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, True
    return (cfg if isinstance(cfg, dict) else None), True


def _coerce_version(value):
    """Version int from an int / integral float / digit string, else None.

    Same coercion as the portal: it int()s auth_version, so a
    config value stored as the string "2" must be accepted here too.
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
    cfg, _present = _read_config()
    if cfg is None:
        return None
    out = []
    for key in ("auth_version", "calendar_version"):
        value = _coerce_version(cfg.get(key, 1))
        if value is None:
            return None
        out.append(value)
    return tuple(out)


def _auth_version():
    versions = _config_versions()
    return str(versions[0]) if versions is not None else None


def _is_ascii(value):
    return isinstance(value, str) and value.isascii()


def _portal_access_valid():
    # One format everywhere: exp.version.hmac, hmac =
    # HMAC-SHA256(portal secret, "salary-portal:{exp}.{version}").
    # Legacy/other-variant tokens are rejected so auth_version revokes.
    token = request.cookies.get(PORTAL_ACCESS_COOKIE, "")
    if not token or not isinstance(PORTAL_SECRET, str) or len(PORTAL_SECRET) < 32 or not _is_ascii(token) or len(token) > 256:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    exp_str, version, sig = parts
    if not re.fullmatch(r'[1-9][0-9]{0,11}', exp_str):
        return False
    if not re.fullmatch(r'[0-9a-f]{64}', sig):
        return False
    expected_version = _auth_version()
    if expected_version is None or version != expected_version:
        return False
    exp = int(exp_str)
    now = int(time.time())
    if exp <= now or exp > now + 31 * 24 * 60 * 60:
        return False
    expected = hmac.new(PORTAL_SECRET.encode("utf-8"),
                        f"salary-portal:{exp}.{version}".encode("ascii"),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode("ascii"), expected.encode("ascii"))


def _host_allowed():
    raw = os.environ.get('SALARY_ALLOWED_HOSTS', '')
    allowed = [item.strip().lower().rstrip('.') for item in raw.split(',') if item.strip()]
    if not allowed:
        return True
    host = (request.host or '').strip().lower().rstrip('.')
    hostname = host
    if host.startswith('['):
        hostname = host.split(']', 1)[0] + ']'
    elif ':' in host:
        hostname = host.rsplit(':', 1)[0]
    for item in allowed:
        if item == host or item == hostname:
            return True
        if item.startswith('*.') and hostname.endswith(item[1:]) and hostname != item[2:]:
            return True
    return False


def _csrf_cookie_values():
    """All csrf_token cookie values sent (legacy duplicates included).

    Accepting a supplied token matching any cookie the browser sent
    keeps double-submit protection while duplicate mount-path vs
    path=/ (or Secure/non-Secure) cookies cannot make JS and the
    server read different tokens."""
    values = []
    for part in (request.headers.get('Cookie', '') or '').split(';'):
        name, _, value = part.strip().partition('=')
        if name == CSRF_COOKIE and value and value not in values:
            values.append(value)
    return values

def _csrf_valid():
    supplied = request.form.get(CSRF_COOKIE, "") or request.headers.get('X-CSRF-Token', "")
    if not _CSRF_RE.fullmatch(supplied or ''):
        return False
    return any(_CSRF_RE.fullmatch(v) and hmac.compare_digest(v.encode('ascii'), supplied.encode('ascii'))
               for v in _csrf_cookie_values())

@app.context_processor
def _inject_csrf_token():
    values = [v for v in _csrf_cookie_values() if _CSRF_RE.fullmatch(v)]
    if values:
        return {'csrf_token': values[0]}
    token = getattr(g, 'csrf_token_to_set', None)
    if not token:
        token = secrets.token_urlsafe(32)
        g.csrf_token_to_set = token
    return {'csrf_token': token}


def _origin_valid():
    # CSRF token is primary; Origin and Referer, when present, must each
    # match Host, and a cross-site fetch is rejected outright. Scheme is
    # not compared: a TLS-terminating proxy may present http internally
    # unless SALARY_TRUST_PROXY=1 is set. Host must match.
    fetch_site = request.headers.get('Sec-Fetch-Site', '').strip().lower()
    if fetch_site and fetch_site not in ('same-origin', 'same-site', 'none'):
        return False
    if fetch_site == 'same-origin':
        # Browser fetch metadata cannot be spoofed by a web attacker;
        # proxy Host/port differences must not reject genuine posts.
        # The CSRF token check still applies.
        return True
    for header in ('Origin', 'Referer'):
        value = request.headers.get(header, '').strip()
        if not value:
            continue
        if not _is_ascii(value) or len(value) > 2048:
            return False
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return False
        if parsed.username or parsed.password or parsed.fragment:
            return False
        origin_host = (parsed.hostname or '').lower().rstrip('.')
        hosts = {(request.host or '').lower().rsplit(':', 1)[0].rstrip('.')}
        forwarded = request.headers.get('X-Forwarded-Host', '').split(',')[0].strip().lower()
        if forwarded:
            hosts.add(forwarded.rsplit(':', 1)[0].rstrip('.'))
        if origin_host not in hosts:
            return False
        if header == 'Origin' and (parsed.path not in ('', '/') or parsed.query):
            return False
    return True


def _plain_error(message, status):
    body = ("<!doctype html><html lang=zh-HK><head><meta charset=utf-8>"
            f"<title>{escape(WORK_TITLE or '散工')}</title></head><body style=\"font-family:sans-serif;padding:20px\">"
            f"<p>{escape(message)}</p><p><a href=\"{escape(url_for('index'))}\">返回</a></p>"
            "</body></html>")
    return Response(body, status=status, mimetype='text/html; charset=utf-8')


@app.before_request
def require_portal_login():
    if not _host_allowed():
        return _plain_error('請求被拒絕。', 400)
    # Cyberpunk 背景圖是公開的裝飾圖片，不含薪資資料，免登入都可以載入。
    # /calendar.ics 由 route 入面嘅 token 把關，俾日曆 App 訂閱同步用。
    exempt = request.path in ("/cyberpunk2077.jpg", "/calendar.ics")
    if not exempt and not _portal_access_valid():
        resp = _plain_error('需要先由 iframe.py 登入。', 401)
        if request.cookies.get(PORTAL_ACCESS_COOKIE):
            resp.delete_cookie(PORTAL_ACCESS_COOKIE, path='/', samesite='Lax', secure=bool(request.is_secure))
        return resp
    if request.method == 'POST' and (not _origin_valid() or not _csrf_valid()):
        return _plain_error('CSRF check failed（請求驗證失敗），請重新整理頁面再試。', 403)
    return None


@app.after_request
def add_security_headers(resp):
    resp.headers['Cache-Control'] = 'no-store, private'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['X-Frame-Options'] = 'SAMEORIGIN'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=(), payment=(), usb=()'
    resp.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
    resp.headers['Cross-Origin-Resource-Policy'] = 'same-origin'
    resp.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "font-src 'self' data:; connect-src 'self'; media-src 'self' data: blob:; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
    )
    if request.is_secure:
        resp.headers['Strict-Transport-Security'] = 'max-age=31536000'
    # Double-submit CSRF cookie, one name/path in all apps
    # (csrf_token, path=/) so portal/job frames share it; JS reads
    # it at submit time. Only set when missing/invalid -- never overwrite a
    # valid token another frame may be using. Expire any legacy
    # mount-path duplicate so browsers stop sending two csrf_token cookies.
    if request.script_root:
        for secure_flag in (True, False):
            resp.delete_cookie(CSRF_COOKIE, path=request.script_root,
                               samesite='Lax', secure=secure_flag)
    if (request.method == 'GET' and request.path not in ('/cyberpunk2077.jpg', '/calendar.ics')
            and _portal_access_valid()):
        values = [v for v in _csrf_cookie_values() if _CSRF_RE.fullmatch(v)]
        token_to_set = getattr(g, 'csrf_token_to_set', None)
        if token_to_set and not values:
            resp.set_cookie(
                CSRF_COOKIE, token_to_set, max_age=30 * 24 * 60 * 60,
                path='/', samesite='Lax',
                secure=bool(request.is_secure), httponly=False,
            )
        elif len(values) > 1:
            resp.set_cookie(
                CSRF_COOKIE, values[0], max_age=30 * 24 * 60 * 60,
                path='/', samesite='Lax',
                secure=bool(request.is_secure), httponly=False,
            )
        elif not values:
            resp.set_cookie(
                CSRF_COOKIE, secrets.token_urlsafe(32), max_age=30 * 24 * 60 * 60,
                path='/', samesite='Lax',
                secure=bool(request.is_secure), httponly=False,
            )
    return resp


@app.route("/cyberpunk2077.jpg")
def cyberpunk2077_background():
    bg_path = os.path.join(BASE_DIR, "cyberpunk2077.jpg")
    if not os.path.isfile(bg_path):
        return "Not found.", 404
    return send_file(bg_path, mimetype="image/jpeg", conditional=True)


WEEKDAY_CN = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
WEEKDAY_EXCEL = ["一", "二", "三", "四", "五", "六", "日"]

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
        if _strict_date(record.get("date")) is None:
            raise ValueError("記錄格式無效。")
        _validate_number(record.get("hours"), 0, 24, "工時")
        _validate_number(record.get("rate"), 0, 10000, "時薪")
        note = record.get("note", "")
        if not isinstance(note, str) or len(note) > 100 or \
                any(ord(ch) < 32 or ord(ch) == 127 for ch in note):
            raise ValueError("記錄格式無效。")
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
    directory = os.path.dirname(path) or '.'
    _ensure_private_dir(directory)
    fd, tmp_path = tempfile.mkstemp(prefix='.job-', suffix='.tmp', dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_dir(directory)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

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


def _strict_date(value):
    text = str(value or '').strip()
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
        return None
    try:
        parsed = datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None
    if parsed.isoformat() != text or not (1970 <= parsed.year <= 2100):
        return None
    return parsed


def _strict_int(value, minimum, maximum):
    text = str(value if value is not None else '').strip()
    if not re.fullmatch(r'[0-9]{1,6}', text):
        return None
    number = int(text)
    return number if minimum <= number <= maximum else None


def _strict_number(value, minimum, maximum):
    # Decimal hours/rate from a form field (plain decimal notation).
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = _coerce_number(value, maximum)
    else:
        text = str(value if value is not None else '').strip()
        if not _DECIMAL_RE.match(text):
            return None
        number = _coerce_number(float(text), maximum)
    if number is None or number < minimum:
        return None
    return number


def validate_note_form(form):
    choice = str(form.get('note_type', '')).strip().lower()
    allowed = {'null': 'null', 'paid': 'Paid', 'off': 'Off'}
    if choice in allowed:
        return allowed[choice], None
    if choice != 'other':
        return None, '備註類型不正確。'
    note = str(form.get('custom_note', '')).strip()
    if len(note) > 100 or any(ord(ch) < 32 or ord(ch) == 127 for ch in note):
        return None, '自訂備註最多 100 個字，且不可包含控制字元。'
    if note and note.lower() in allowed:
        return None, '自訂備註不可使用保留字。'
    return note, None


def resolve_note_form(form):
    note, _error = validate_note_form(form)
    return note or ''


def _valid_clock_time(value):
    text = str(value or '').strip()
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', text):
        return None
    return text


def special_work_time_from_record(record):
    if not isinstance(record, dict):
        return None
    raw = record.get("special_work_time")
    if isinstance(raw, dict):
        start = _valid_clock_time(raw.get("start"))
        end = _valid_clock_time(raw.get("end"))
    else:
        start = _valid_clock_time(record.get("special_work_start"))
        end = _valid_clock_time(record.get("special_work_end"))
    if not start or not end or start == end:
        return None
    return {"start": start, "end": end}


def resolve_special_work_time(form, existing=None, preserve_existing=False):
    action = str(form.get("special_work_action", "")).strip().lower()
    if action == "remove":
        return None, False
    if action == "preserve" and preserve_existing:
        if existing and isinstance(existing, dict) and (
                'special_work_time' in existing or 'special_work_start' in existing or 'special_work_end' in existing):
            preserved = special_work_time_from_record(existing)
            return preserved, preserved is None
        return None, False
    if action == "" and not preserve_existing:
        return None, False
    if action == "" and preserve_existing:
        return resolve_special_work_time({'special_work_action': 'preserve'}, existing, True)
    if action != "add":
        return None, True
    start = _valid_clock_time(form.get("special_work_start"))
    end = _valid_clock_time(form.get("special_work_end"))
    if not start or not end or start == end:
        return None, True
    return {"start": start, "end": end}, False


def _validate_record_fields(form, max_hours=24, max_rate=10000, allow_legacy_date=None):
    """Return (date_text, hours, rate, note, error_message)."""
    parsed_date = _strict_date(form.get('date'))
    if parsed_date is None and allow_legacy_date and str(form.get('date', '')).strip() == allow_legacy_date and _stored_date(allow_legacy_date) is not None:
        parsed_date = datetime.strptime(allow_legacy_date, '%Y-%m-%d').date()
    if parsed_date is None:
        return None, None, None, None, '日期不正確（年份須為 1970–2100，格式 YYYY-MM-DD）。'
    note, error = validate_note_form(form)
    if error:
        return None, None, None, None, error
    # New records cap hours at 24; editing a legacy record passes its
    # original hours/rate as the cap so e.g. 30h can be kept unchanged.
    hours = _strict_number(form.get('hours'), 0, max_hours)
    rate = _strict_number(form.get('rate'), 0, max_rate)
    if hours is None:
        return None, None, None, None, f'工時必須為 0–{_display_number(max_hours)} 的數字（可含小數）。'
    if rate is None:
        return None, None, None, None, f'時薪必須為 0–{_display_number(max_rate)} 的數字（可含小數）。'
    if note == 'Off':
        hours = rate = 0
    return parsed_date.isoformat(), hours, rate, note, None


def calc_record(r):
    if not isinstance(r, dict):
        return 0, 0
    note = str(r.get("note", "")).strip().lower()
    if note == "off":
        return 0, 0
    hours = _coerce_number(r.get("hours", DEFAULT_HOURS), 100000)
    rate = _coerce_number(r.get("rate", DEFAULT_RATE), 1000000)
    if hours is None or rate is None:
        return 0, 0
    pay = int(Decimal(str(hours)) * Decimal(str(rate)))
    if pay == 0:
        return 0, 0
    return hours, pay


# --- Calendar app sync (ICS subscription feed) ---
# Work days only: a record counts as work exactly as elsewhere in this
# app (hours > 0 and pay > 0, so Off/Cut records and days with no record
# produce no event). The token is v<calendar_version>.<hmac> (config
# calendar_version; v1 when unset) using an independent secret
# (<WORK_ID>_CALENDAR_SECRET env, id upper-cased, or the
# json/.<WORK_ID>_calendar_secret file provisioned by the portal at
# startup, at least 32 characters and different from the portal
# secret). It fails closed when no such secret is configured. The
# generated HMAC message is "calendar-feed-<WORK_ID>:v<version>"; the
# earlier "<WORK_ID>-calendar-feed:v<version>" message and, while
# calendar_version is 1, the legacy portal-secret token are still
# accepted by _calendar_token_ok so existing subscriptions keep
# updating without re-subscribing.
def _calendar_secret():
    # Independent secret: <WORK_ID>_CALENDAR_SECRET env (>=32, id
    # upper-cased) or the json/.<WORK_ID>_calendar_secret file
    # provisioned by the portal at startup. Fails closed when
    # missing/short/equal to the portal secret; never read from
    # config.json and never derived from the portal secret.
    secret = os.environ.get(f"{WORK_ID.upper()}_CALENDAR_SECRET", '')
    if len(secret) < 32:
        secret = ''
        try:
            secret_path = os.path.join(JSON_DIR, f".{WORK_ID}_calendar_secret")
            if os.path.isfile(secret_path) and not os.path.islink(secret_path):
                with open(secret_path, 'r', encoding='utf-8') as f:
                    secret = f.read(512).strip()
        except OSError:
            return None
    if len(secret) < 32 or secret == PORTAL_SECRET:
        return None
    return secret

def _calendar_feed_token():
    secret = _calendar_secret()
    if not secret:
        return ''
    versions = _config_versions()
    if versions is None:
        return ''
    calendar_version = versions[1]
    digest = hmac.new(secret.encode('utf-8'),
                      f'calendar-feed-{WORK_ID}:v{calendar_version}'.encode('utf-8'),
                      hashlib.sha256).hexdigest()
    return f'v{calendar_version}.' + digest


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
    """Current token, plus legacy tokens so existing subscriptions
    keep updating without re-subscribing: the earlier HMAC message
    "<WORK_ID>-calendar-feed:v<version>" (same independent secret and
    current calendar_version), and while calendar_version is still 1
    the pre-security-update portal-secret token. Bumping
    calendar_version revokes the legacy portal-secret token and any
    token minted for an older version."""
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
    calendar_version = versions[1]
    secret = _calendar_secret()
    if secret:
        earlier = f"v{calendar_version}." + hmac.new(
            secret.encode('utf-8'),
            f"{WORK_ID}-calendar-feed:v{calendar_version}".encode('utf-8'),
            hashlib.sha256).hexdigest()
        if hmac.compare_digest(provided_b, earlier.encode("ascii")):
            return True
    if calendar_version != 1:
        return False
    if not isinstance(PORTAL_SECRET, str) or not PORTAL_SECRET:
        return False
    legacy = hmac.new(PORTAL_SECRET.encode(),
                      f"calendar-feed-{WORK_ID}".encode('utf-8'),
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
    from datetime import timezone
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
            previous = work.get(d)
            if previous is None or h > previous[0]:
                work[d] = (h, r)
    sequence, modified = _calendar_feed_state(json.dumps(
        sorted((d.isoformat(), h, special_work_time_from_record(r))
               for d, (h, r) in work.items()),
        sort_keys=True, default=str))
    stamp = datetime.fromtimestamp(modified, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Default shift (Asia/Hong_Kong): 13:00 to 21:00. A record may
    # carry an optional special_work_time; that day uses those times.
    # The alarm is always two hours before the start time.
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
        special = special_work_time_from_record(work[d][1])
        start_time = special["start"] if special else "13:00"
        end_time = special["end"] if special else "21:00"
        end_date = d + timedelta(days=1) if special and end_time <= start_time else d
        lines += ["BEGIN:VEVENT",
                  "UID:" + WORK_ID + "-work-" + d.strftime("%Y%m%d") + "@salary-tool",
                  "DTSTAMP:" + stamp,
                  "LAST-MODIFIED:" + stamp,
                  "SEQUENCE:%d" % sequence,
                  "STATUS:CONFIRMED",
                  "TRANSP:OPAQUE",
                  "DTSTART;TZID=Asia/Hong_Kong:" + d.strftime("%Y%m%d") + "T" + start_time.replace(":", "") + "00",
                  "DTEND;TZID=Asia/Hong_Kong:" + end_date.strftime("%Y%m%d") + "T" + end_time.replace(":", "") + "00",
                  "SUMMARY:" + _ics_escape(f"💼 {WORK_TITLE} 返工")] + ([
                  "DESCRIPTION:" + _ics_escape("⏰ 特別返工時間 %s-%s，鬧鐘提早2小時" % (start_time, end_time))] if special else []) + [
                  "BEGIN:VALARM",
                  "ACTION:DISPLAY",
                  "DESCRIPTION:" + _ics_escape(f"💼 {WORK_TITLE} 今日返工"),
                  "TRIGGER:-PT2H",
                  "END:VALARM",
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
\
       
    today = date.today()

    if period == "previous":
        if today.month == 1:
            year, month = today.year - 1, 12
        else:
            year, month = today.year, today.month - 1
    else:
        year, month = today.year, today.month

    start = date(year, month, 1)
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    end = next_month - timedelta(days=1)
    return start, end

def filter_period_records(data, period="current"):
    start, end = get_pay_period(data, period)
    records = {}
    total_h = total_t = work_days = 0
    for r in data:
        try:
            d = datetime.strptime(str(r.get("date", "")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if start <= d <= end:
            h, t = calc_record(r)
            if d in records:
                # Legacy duplicate dates: aggregate for display/totals
                # (both records stay in the data file).
                prev_h, prev_t, prev_note = records[d]
                records[d] = (_clean_number(round(prev_h + h, 6)),
                              prev_t + t, prev_note or str(r.get("note", "")))
            else:
                records[d] = (h, t, str(r.get("note", "")))
                if h > 0 and t > 0:
                    work_days += 1
            total_h += h
            total_t += t
    return start, end, records, _clean_number(round(total_h, 6)), total_t, work_days

def generate_excel(data, period="current"):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, PatternFill, Border, Side, Font

    start_date, end_date, records, total_h, total_t, work_days = filter_period_records(data, period)
    wb = Workbook()
    ws = wb.active
    ws.title = "工資表"
    ws.column_dimensions["A"].width = 18
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 30

    center = Alignment(horizontal="center", vertical="center")
    border = Border(left=Side(style="thin"), right=Side(style="thin"), top=Side(style="thin"), bottom=Side(style="thin"))

    def set_cell(cell, value, bg=None):
        c = ws[cell]
        c.value = value
        c.alignment = center
        c.border = border
        if bg:
            c.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")

    row = 1
    ws.merge_cells(f"A{row}:D{row}")
    ws[f"A{row}"] = f"每月工資表（{start_date} ～ {end_date}）"
    ws[f"A{row}"].alignment = center
    ws[f"A{row}"].font = Font(size=14, bold=True)

    row += 2
    set_cell(f"A{row}", "工作日數", "E8F5E9")
    set_cell(f"B{row}", work_days)
    set_cell(f"C{row}", "總工資", "E8F5E9")
    set_cell(f"D{row}", f"$ {int(total_t)}", "FFF45C")

    row += 2
    for col, h in zip(["A", "B", "C", "D"], ["日期", "星期", "工時", "每日工資"]):
        set_cell(f"{col}{row}", h, "7ED957")

    row += 1
    for d in sorted(records.keys()):
        h, t, _ = records[d]
        values = [d.strftime("%m/%d"), f"星期{WEEKDAY_EXCEL[d.weekday()]}", _clean_number(round(h, 6)), f"$ {int(t)}"]
        for col, v in zip(["A", "B", "C", "D"], values):
            set_cell(f"{col}{row}", v)
        row += 1

    ws.merge_cells(f"A{row}:B{row}")
    set_cell(f"A{row}", f"總工時：{_display_number(total_h)}", "E3F2FD")
    ws.merge_cells(f"C{row}:D{row}")
    set_cell(f"C{row}", f"總工資：$ {int(total_t)}", "FFF9C4")

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output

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
    rows = [["Date", "Day", "Hours", "Daily Pay"]]
    for d in sorted(records.keys()):
        h, p, _ = records[d]
        if h > 0:
            rows.append([d.strftime("%m/%d"), d.strftime("%a"), _display_number(h), f"$ {int(p)}"])

    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    styles = getSampleStyleSheet()
    styles["Normal"].fontName = FONT_NAME

    elements = [
        Paragraph(f"Salary Report ({start} to {end})", styles["Normal"]),
        Paragraph(f"Working Days: {work_days} | Total Pay: $ {int(total_pay)}", styles["Normal"]),
        Table(rows, colWidths=[100]*4, style=TableStyle([
            ("FONT", (0, 0), (-1, -1), FONT_NAME),
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#7ED957")),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ]))
    ]
    doc.build(elements)
    output.seek(0)
    return output

def generate_jpg(data, period="current"):
    from PIL import Image, ImageDraw, ImageFont

    start_date, end_date, records, _, total_t, work_days = filter_period_records(data, period)
    filtered_days = [d for d in sorted(records.keys()) if records[d][0] > 0 and records[d][1] > 0]

    row_h = 55
    img_h = 240 + row_h * max(len(filtered_days), 1)
    font_paths = [os.path.join(BASE_DIR, "NotoSansCJK-Regular.ttc")]
    font = None
    for path in font_paths:
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, 26)
                break
            except Exception:
                pass
    if font is None:
        font = ImageFont.load_default()

    img = Image.new("RGB", (760, img_h), "white")
    draw = ImageDraw.Draw(img)

    def draw_cell(x, y, w, h, text, bg="#FFFFFF", border="#000000"):
        draw.rectangle([x, y, x + w, y + h], fill=bg, outline=border)
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((x + (w - tw) // 2, y + (h - th) // 2), text, fill="black", font=font)

    x0, y = 20, 20
    draw.text((x0, y), f"每月工資表（{start_date} ～ {end_date}）", fill="black", font=font)
    y += 60

    draw_cell(x0, y, 160, row_h, "工作日數", bg="#E8F5E9")
    draw_cell(x0 + 160, y, 120, row_h, str(work_days))
    draw_cell(x0 + 280, y, 160, row_h, "總工資", bg="#E8F5E9")
    draw_cell(x0 + 440, y, 260, row_h, f"$ {int(total_t)}", bg="#FFF45C")
    y += row_h + 20

    col_w = [150, 150, 150, 250]
    x = x0
    for i, h_text in enumerate(["日期", "星期", "工時 (Hrs)", "每日工資"]):
        draw_cell(x, y, col_w[i], row_h, h_text, bg="#7ED957")
        x += col_w[i]
    y += row_h

    for d in filtered_days:
        h, t, _ = records[d]
        values = [d.strftime("%m/%d"), f"星期{WEEKDAY_EXCEL[d.weekday()]}", _display_number(h), f"$ {int(t)}"]
        x = x0
        for i, v in enumerate(values):
            draw_cell(x, y, col_w[i], row_h, v)
            x += col_w[i]
        y += row_h

    output = BytesIO()
    img.save(output, format="JPEG", quality=95)
    output.seek(0)
    return output

HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-HK">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{{ work_title }}</title>
    <style>
        body {
            margin: 0;
            padding-top: 50px;
            transition: opacity 0.6s ease, transform 0.6s ease;
        }

        /* Mobile home title: hide the trailing antenna emoji on phones only. */
        @media (max-width: 600px) {
            .job-title-mobile-hide { display: none !important; }
        }
        /* Monthly speech button: maintain contrast and visibility. */
        body.theme-cyberpunk #jobMonthlySpeechBtn {
            opacity: 1 !important;
            filter: none !important;
        }
        body.theme-cyberpunk #jobMonthlySpeechStopBtn {
            background: rgba(58, 25, 28, 0.96) !important;
            color: #ffffff !important;
            border: 1px solid rgba(248, 113, 113, 0.9) !important;
            box-shadow: 0 0 10px rgba(248, 113, 113, 0.25) !important;
        }
        body.theme-cyberpunk #jobMonthlySpeechStopBtn:hover,
        body.theme-cyberpunk #jobMonthlySpeechStopBtn:focus-visible {
            background: rgba(88, 32, 36, 1) !important;
            box-shadow: 0 0 14px rgba(248, 113, 113, 0.45) !important;
            outline: 2px solid rgba(248, 113, 113, 0.55);
            outline-offset: 2px;
        }
        body.theme-cyberpunk #jobMonthlySpeechBtn:hover,
        body.theme-cyberpunk #jobMonthlySpeechBtn:focus-visible {
            background: rgba(38, 62, 46, 1) !important;
            border-color: #81c784 !important;
            box-shadow: 0 0 14px rgba(129, 199, 132, 0.5) !important;
            outline: 2px solid rgba(129, 199, 132, 0.65);
            outline-offset: 2px;
        }

        body.theme-cyberpunk table {
            background: rgba(20, 30, 24, 0.35) !important;
            color: #e2e8f0 !important;
        }
        body.theme-cyberpunk th, body.theme-cyberpunk td {
            border: 1px solid rgba(76, 175, 80, 0.2) !important;
        }
        body.theme-cyberpunk details summary:hover {
            color: #a5d6a7 !important;
        }

        /* Cyberpunk 2077 HUD. Poster is the background: translucent overlay + glass cards, poster shows through. Functional cell colours are NEON (Paid=yellow, work=neon green, off=red). Layout unchanged. */
        @keyframes cpTodayPulse { 0%,100% { filter: drop-shadow(0 0 5px rgba(252,238,10,.85)) drop-shadow(0 0 12px rgba(252,238,10,.55)); outline-color: rgba(252,238,10,.95); } 50% { filter: drop-shadow(0 0 9px rgba(0,240,255,.95)) drop-shadow(0 0 22px rgba(0,240,255,.75)); outline-color: rgba(0,240,255,.95); } }
        body.theme-cyberpunk { background-color: #05010f !important; background-image: linear-gradient(180deg, rgba(5,1,15,.30) 0%, rgba(5,1,15,.42) 45%, rgba(5,1,15,.58) 100%), repeating-linear-gradient(0deg, rgba(255,255,255,.03) 0 1px, transparent 1px 3px), repeating-linear-gradient(90deg, rgba(0,240,255,.03) 0 1px, transparent 1px 90px), url('/cyberpunk2077.jpg') !important; background-size: cover !important; background-position: center 12% !important; background-attachment: fixed !important; background-repeat: no-repeat !important; color: #e8f6ff !important; font-family: "Rajdhani", "Orbitron", system-ui, sans-serif !important; }
        body.theme-cyberpunk .top-console { background: rgba(5,1,15,.58) !important; backdrop-filter: blur(8px) !important; border-bottom: 3px solid #fcee0a !important; box-shadow: inset 0 -3px 0 rgba(0,240,255,.5), 0 0 18px rgba(0,240,255,.35) !important; }
        body.theme-cyberpunk .card, body.theme-cyberpunk .calendar-card { background: rgba(5,1,15,.52) !important; backdrop-filter: blur(6px) saturate(160%) !important; -webkit-backdrop-filter: blur(6px) saturate(160%) !important; border: 1px solid rgba(252,238,10,.85) !important; border-top: 3px solid #fcee0a !important; box-shadow: inset 0 6px 0 rgba(0,240,255,.30), 0 0 0 1px rgba(0,240,255,.35), 0 10px 30px rgba(0,0,0,.5) !important; color: #e8f6ff !important; }
        body.theme-cyberpunk .calendar-card table { background: transparent !important; border: 0 !important; box-shadow: none !important; }
        body.theme-cyberpunk .calendar-card td:not([style*="background-color"]) { background-color: rgba(5,1,15,.30) !important; }
        body.theme-cyberpunk .calendar-card td[style*="background-color: #FFD54F"] { background-color: #fcee0a !important; color: #000 !important; border-color: #fcee0a !important; box-shadow: 0 0 12px rgba(252,238,10,.45) !important; }
        body.theme-cyberpunk .calendar-card td[style*="background-color: #388E3C"] { background-color: #00e676 !important; color: #000 !important; border-color: #00e676 !important; }
        body.theme-cyberpunk .calendar-card td[style*="background-color: #388E3C"] .calendar-pay, body.theme-cyberpunk .calendar-card td[style*="background-color: #388E3C"] b { color: #000 !important; }
        body.theme-cyberpunk .calendar-card td[style*="background-color: #4A2E2B"] { background-color: rgba(255,0,60,.62) !important; color: #fff !important; border-color: #ff003c !important; }
        body.theme-cyberpunk .calendar-card td[style*="background-color: #4A2E2B"] span { color: #fff !important; }
        body.theme-cyberpunk th { background-color: #fcee0a !important; background-image: repeating-linear-gradient(-45deg, rgba(0,0,0,.14) 0 8px, transparent 8px 16px) !important; color: #000 !important; font-family: "Orbitron", "Rajdhani", system-ui, sans-serif !important; font-weight: 800 !important; letter-spacing: .10em !important; }
        body.theme-cyberpunk th, body.theme-cyberpunk td { border-color: rgba(0,240,255,.30) !important; }
        body.theme-cyberpunk .calendar-card td b { font-family: "Orbitron", "Rajdhani", sans-serif !important; }
        body.theme-cyberpunk .stat-box { background: rgba(5,1,15,.52) !important; border: 1px solid rgba(252,238,10,.55) !important; border-left: 5px solid #fcee0a !important; color: #e8f6ff !important; }
        body.theme-cyberpunk .top-console button, body.theme-cyberpunk input, body.theme-cyberpunk select { background-color: rgba(5,1,15,.65) !important; color: #fcee0a !important; border: 1px solid #00f0ff !important; }
        body.theme-cyberpunk input:focus, body.theme-cyberpunk select:focus { border-color: #fcee0a !important; box-shadow: 0 0 0 3px rgba(252,238,10,.30) !important; outline: none !important; }
        body.theme-cyberpunk .btn-success { background: #fcee0a !important; color: #000 !important; border-color: #fcee0a !important; font-family: "Orbitron", sans-serif !important; font-weight: 800 !important; letter-spacing: .06em !important; text-transform: uppercase !important; clip-path: polygon(10px 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%, 0 10px) !important; box-shadow: 0 0 18px rgba(252,238,10,.55) !important; }
        body.theme-cyberpunk .btn-danger { background: #ff003c !important; color: #fff !important; border-color: #ff003c !important; font-family: "Orbitron", sans-serif !important; font-weight: 800 !important; clip-path: polygon(10px 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%, 0 10px) !important; }
        body.theme-cyberpunk #consoleDetails > summary > span:first-of-type { background: linear-gradient(135deg, #fcee0a, #ffd900) !important; color: #000 !important; border-color: #00f0ff !important; text-shadow: 2px 0 rgba(0,240,255,.7), -2px 0 rgba(255,0,60,.7) !important; box-shadow: 0 0 20px rgba(252,238,10,.55) !important; font-family: "Orbitron", sans-serif !important; }
        body.theme-cyberpunk .income-total { background: #fcee0a !important; color: #000 !important; border-color: #00f0ff !important; font-family: "Orbitron", "Rajdhani", system-ui, sans-serif !important; font-weight: 800 !important; box-shadow: 0 0 18px rgba(252,238,10,.55) !important; text-shadow: 1px 0 rgba(0,240,255,.6), -1px 0 rgba(255,0,60,.6) !important; }
        body.theme-cyberpunk #jobDayPopup { background: rgba(5,1,15,.88) !important; border-color: #fcee0a !important; box-shadow: 0 0 24px rgba(0,240,255,.35) !important; }
        body.theme-cyberpunk #jobDayPopup button[data-action] { background: rgba(0,240,255,.14) !important; border: 1px solid rgba(0,240,255,.4) !important; }
        body.theme-cyberpunk details summary { color: #fcee0a !important; font-family: "Orbitron", sans-serif !important; letter-spacing: .06em !important; }
        body.theme-cyberpunk #jobDatePickerPopup { background: rgba(5,1,15,.92) !important; border: 1px solid #fcee0a !important; color: #e8f6ff !important; }
        body.theme-cyberpunk #jobDatePickerPopup .dp-day.dp-selected { background: #fcee0a !important; color: #000 !important; }
        body.theme-cyberpunk #jobDatePickerPopup .dp-day.dp-today { border-color: #00f0ff !important; color: #00f0ff !important; }
        body.theme-cyberpunk #jobMonthlySpeechBtn { background: rgba(5,1,15,.65) !important; color: #fcee0a !important; border: 1px solid #fcee0a !important; box-shadow: 0 0 12px rgba(252,238,10,.4) !important; }
        body.theme-cyberpunk h4 code { color: #fcee0a !important; background: rgba(5,1,15,.6) !important; border: 1px solid rgba(252,238,10,.5) !important; }
        /* Today glow: pulse animates filter/outline because keyframed
           box-shadow is suppressed by !important box-shadow rules on
           calendar cells (Paid cell). The strong selector makes
           the static glow shadow win over those rules. */
        body.theme-cyberpunk .calendar-card td.calendar-day-cell[style*="border: 2px solid #38ef7d"],
        body.theme-cyberpunk .calendar-day-cell[style*="border: 2px solid #38ef7d"] { border-color: #fcee0a !important; box-shadow: 0 0 18px rgba(252,238,10,.75), 0 0 34px rgba(0,240,255,.45), inset 0 0 12px rgba(252,238,10,.55) !important; outline-width: 2px !important; outline-style: solid !important; outline-color: rgba(252,238,10,.95); outline-offset: -2px; border-radius: 8px !important; transform: none !important; position: relative; z-index: 5; animation: cpTodayPulse 1.6s ease-in-out infinite !important; }
        body.fade-out {
            opacity: 0;
            transform: scale(1.05);
        }

        .top-console {
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            background: rgba(255, 255, 255, 0.85);
            backdrop-filter: blur(14px);
            -webkit-backdrop-filter: blur(14px);
            border-bottom: 1px solid rgba(163, 217, 177, 0.6);
            box-shadow: 0 4px 20px rgba(46, 125, 50, 0.08);
            z-index: 9999;
            padding: 0 15px;
            box-sizing: border-box;
        }
        .top-console summary::-webkit-details-marker {
            display: none;
        }
        /* Match the sibling job control title pill: same glass finish, typography and depth. */
        #consoleDetails > summary > span:first-of-type {
            font-family: inherit !important;
            font-size: 0.85rem !important;
            font-weight: 700 !important;
            letter-spacing: 0 !important;
            line-height: 1.2 !important;
            color: #ffffff !important;
            text-shadow: 0 1px 2px rgba(0,0,0,.22);
        }
        #consoleDetails > summary > span:first-of-type > span {
            margin-left: 0.25rem;
        }
        #consoleDetails > summary > span:first-of-type {
            padding: 5px 15px !important;
            border-radius: 999px !important;
            background: linear-gradient(135deg, rgba(70,85,78,.94), rgba(28,40,33,.88)) !important;
            border: 1px solid rgba(220,255,232,.40) !important;
            box-shadow: 0 4px 14px rgba(0,0,0,.24), inset 0 1px 1px rgba(255,255,255,.48) !important;
            -webkit-backdrop-filter: blur(18px) saturate(180%);
            backdrop-filter: blur(18px) saturate(180%);
        }
        .top-console input, .top-console select, .top-console button {
            padding: 4px 6px;
            border: 1px solid rgba(200, 230, 201, 0.8);
            border-radius: 6px;
            font-size: 13px;
            background: rgba(252, 253, 252, 0.7);
            backdrop-filter: blur(4px);
        }

        .top-console button, .btn-success { background: linear-gradient(135deg, #4caf50, #388e3c); color: white; border: none; cursor: pointer; box-shadow: 0 2px 6px rgba(76, 175, 80, 0.2); }
        .top-console button:hover, .btn-success:hover { background: linear-gradient(135deg, #388e3c, #2e7d32); }
        .btn-danger { background: linear-gradient(135deg, #e57373, #d32f2f); color: white; border: none; cursor: pointer; box-shadow: 0 2px 6px rgba(229, 115, 115, 0.2); }
        .btn-danger:hover { background: linear-gradient(135deg, #d32f2f, #c62828); }

        /* iPad / desktop: use the full available viewport width for every main frame. */
        .container { width: 100%; max-width: none; margin: 0; padding: 10px 10px 15px 10px; box-sizing: border-box; }
        .container > .grid-2 { width: 100%; grid-template-columns: minmax(0, 1fr); gap: 12px; }
        .container .card { width: 100%; max-width: none; min-width: 0; box-sizing: border-box; }
        .container .grid-2 > div { width: 100%; min-width: 0; }
        .container table { width: 100%; }

        .card {
            background: rgba(255, 255, 255, 0.45);
            backdrop-filter: blur(14px);
            -webkit-backdrop-filter: blur(14px);
            padding: 15px;
            border-radius: 12px;
            box-shadow: 0 8px 32px 0 rgba(46, 125, 50, 0.08);
            margin-bottom: 15px;
            border: 1px solid rgba(255, 255, 255, 0.6);
        }

        .grid-3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
        .grid-2 { display: grid; grid-template-columns: 2fr 1fr; gap: 15px; }
        @media(max-width: 768px) {
            .grid-3 { grid-template-columns: 1fr; }
            .grid-2 { grid-template-columns: 1fr; }
        }

        .stat-box {
            background: rgba(232, 245, 233, 0.5);
            backdrop-filter: blur(8px);
            -webkit-backdrop-filter: blur(8px);
            padding: 12px;
            border-radius: 8px;
            border-left: 5px solid #4caf50;
            border: 1px solid rgba(200, 230, 201, 0.4);
        }

        table {
            width: 100%;
            border-collapse: collapse;
            margin-top: 10px;
            text-align: center;
            font-size: 14px;
            background: rgba(255, 255, 255, 0.3);
            backdrop-filter: blur(6px);
            border-radius: 8px;
            overflow: hidden;
        }
        th, td { padding: 8px; border: 1px solid rgba(200, 230, 201, 0.5); word-break: normal; overflow-wrap: normal; }
        /* Liquid Glass calendar */
        .calendar-card { background: rgba(255,255,255,0.20) !important; backdrop-filter: blur(24px) saturate(180%); -webkit-backdrop-filter: blur(24px) saturate(180%); border: 1px solid rgba(255,255,255,0.48) !important; box-shadow: 0 8px 32px rgba(31,38,135,0.14), inset 0 1px 0 rgba(255,255,255,0.35) !important; }
        .job-calendar-responsive { width: 100%; max-width: 100%; min-width: 0; overflow-x: clip; overflow-y: visible; padding: 0; margin: 0; }
        .calendar-card table { width: 100%; max-width: 100%; min-width: 0; table-layout: fixed; margin: 0; border-collapse: separate !important; border-spacing: 2px !important; border: 0 !important; border-radius: 0; overflow: visible; background: transparent !important; box-shadow: none !important; }
        .calendar-card th { width: 14.285714%; min-width: 0; max-width: 14.285714%; padding: 4px 1px; box-sizing: border-box; border: 0 !important; border-radius: 7px; box-shadow: 0 3px 0 rgba(0,0,0,.20), 0 6px 10px rgba(0,0,0,.14), inset 0 1px 0 rgba(255,255,255,.12); font-size: clamp(10px, 2.8vw, 13px); white-space: nowrap; }
        .calendar-card td { width: 14.285714%; min-width: 0; max-width: 14.285714%; height: 42px; padding: 1px; box-sizing: border-box; overflow: hidden; overflow-wrap: anywhere; word-break: break-word; background-color: rgba(5,1,15,.30); background-clip: padding-box; border: 1px solid rgba(255,255,255,.07) !important; border-radius: 8px; box-shadow: 0 4px 0 rgba(0,0,0,.25), 0 7px 12px rgba(0,0,0,.18), inset 0 1px 0 rgba(255,255,255,.10); font-size: clamp(10px, 2.8vw, 13px); transition: transform 180ms ease, box-shadow 180ms ease, filter 180ms ease; }
        .calendar-card td span { font-size: clamp(8px, 2.35vw, 11px); }
        @media (max-width: 420px) { .calendar-card th, .calendar-card td { padding: 0; } }
        @media (prefers-reduced-motion: reduce) { .calendar-card td { transition: none !important; } .calendar-card td:hover { transform: none !important; } }
        .calendar-card td[style*="background-color: #FFD54F"] { background-color: #FFD54F !important; }
        .calendar-card td[style*="background-color: #388E3C"] { background-color: #388E3C !important; }
        .calendar-card td[style*="background-color: #4A2E2B"] { background-color: #4A2E2B !important; }
        .calendar-heading { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; margin:0 0 10px 0; font-size:16px; font-weight:bold; }
        .calendar-heading .income-total { display:inline-block; font-size:16px; font-weight:bold; text-align:right; white-space:nowrap; padding:4px 8px; line-height:1.35; color:#664d03; background:#fff3cd; border:1px solid #ffecb5; border-radius:6px; box-shadow:0 2px 6px rgba(0,0,0,.12); }
        .calendar-pay { display:inline-block; white-space:nowrap; word-break:keep-all; overflow-wrap:normal; font-size:clamp(9px, 2.7vw, 11px); }
        .calendar-day-cell { cursor:pointer; transition:filter .15s ease; }
        .calendar-day-cell:hover { position:relative; z-index:3; transform:translateY(-3px) scale(1.025); box-shadow:0 7px 0 rgba(0,0,0,.24), 0 12px 18px rgba(0,0,0,.24), inset 0 1px 0 rgba(255,255,255,.18); filter:brightness(1.08); }
        .calendar-day-cell:focus-visible { outline:2px solid #2196f3; outline-offset:-2px; }
        #jobDayPopup { position:absolute; z-index:10050; display:none; gap:7px; align-items:center; padding:8px; border-radius:13px;
            background:rgba(255,255,255,.94); border:1px solid rgba(100,160,120,.45); box-shadow:0 8px 28px rgba(0,0,0,.24);
            backdrop-filter:blur(18px); -webkit-backdrop-filter:blur(18px); }
        body.theme-cyberpunk #jobDayPopup { background:rgba(20,30,24,.96); border-color:rgba(129,199,132,.45); }
        #jobDayPopup { flex-direction:row !important; flex-wrap:nowrap !important; justify-content:center !important; }
        #jobDayPopup button[data-action] {
            box-sizing:border-box !important;
            display:inline-flex;
            flex:0 0 42px !important;
            width:42px !important;
            min-width:42px !important;
            max-width:42px !important;
            height:42px !important;
            min-height:42px !important;
            max-height:42px !important;
            margin:0 !important;
            padding:0 !important;
            align-items:center !important;
            justify-content:center !important;
            text-align:center !important;
            text-indent:0 !important;
            line-height:1 !important;
            letter-spacing:normal !important;
            font-family:system-ui, -apple-system, "Segoe UI Emoji", "Apple Color Emoji", sans-serif !important;
            font-size:21px !important;
            vertical-align:middle !important;
            border:1px solid rgba(120,150,130,.35) !important;
            border-radius:10px !important;
            background:rgba(120,180,130,.16) !important;
            cursor:pointer !important;
        }
        #jobDayPopup button[data-action]:hover { transform:translateY(-2px); background:rgba(76,175,80,.28) !important; }
        th { background-color: rgba(232, 245, 233, 0.7); color: #2e7d32; }
        .password-container input[type="password"] {
            flex: 1;
            margin: 0;
        }

        .alert-error { color: #d32f2f; background: rgba(255, 235, 238, 0.9); padding: 10px 15px; border-radius: 10px; margin-bottom: 10px; font-size: 16px; text-align: center; }
        .alert-success { color: #2e7d32; background: rgba(232, 245, 233, 0.9); padding: 10px 15px; border-radius: 10px; margin-bottom: 10px; font-size: 16px; text-align: center; }

        details summary { cursor: pointer; font-weight: bold; color: #2e7d32; padding: 5px 0; user-select: none; }
        details summary:hover { color: #1b5e20; }
    </style>

</head>
<body class="theme-cyberpunk">
<script>
(function () {
  function csrfToken() {
    var match = document.cookie.match(/(?:^|; )csrf_token=([^;]*)/);
    return match ? decodeURIComponent(match[1]) : '';
  }
  function inject(form) {
    if (!form || String(form.method || '').toLowerCase() !== 'post') return;
    var token = csrfToken();
    if (!token) return;
    var input = form.querySelector('input[name="csrf_token"]');
    if (!input) {
      input = document.createElement('input');
      input.type = 'hidden';
      input.name = 'csrf_token';
      form.appendChild(input);
    }
    input.value = token;
  }
  function injectAll(root) {
    (root || document).querySelectorAll('form[method="POST"], form[method="post"]').forEach(inject);
  }
  window.jobInjectCsrf = inject;
  document.addEventListener('submit', function (event) { inject(event.target); }, true);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', function () { injectAll(document); });
  else injectAll(document);
  new MutationObserver(function () { injectAll(document); }).observe(document.documentElement, {childList: true, subtree: true});
})();
</script>
{% if request.args.get('exported') in ('jpg', 'excel', 'pdf') %}
<script>
if (window.parent !== window) window.parent.postMessage({type:'salary-tool-open-files'}, window.location.origin);
const exportLocation = new URL(window.location.href);
exportLocation.searchParams.delete('exported');
history.replaceState(null, '', exportLocation.href);
</script>
{% endif %}

    <details class="top-console" id="consoleDetails">
        <summary style="cursor: pointer; position: relative; font-weight: bold; font-size: 14px; display: flex; justify-content: space-between; align-items: center; outline: none; min-height: 26px; line-height: 26px;">
            <div style="display: flex; align-items: center; gap: 4px;" onclick="event.stopPropagation()"></div>
            <span style="position: absolute; left: 50%; transform: translateX(-50%); display: flex; align-items: center; justify-content: center; gap: 6px; white-space: nowrap;">⚙️{{ work_title }} <span>▼</span></span>
        </summary>
        <div style="margin-top: 6px; padding-top: 6px; border-top: 1px dashed rgba(200, 230, 201, 0.6);">
            <div style="margin-bottom: 6px;">
                <a href="{{ url_for('index', mode='add') }}" style="text-decoration: none; font-weight: bold; font-size: 13px; color: {% if mode == 'add' %}#4caf50{% else %}#7f8c8d{% endif %};">➕ 新增</a> |
                <a href="{{ url_for('index', mode='copy') }}" style="margin-left: 4px; text-decoration: none; font-weight: bold; font-size: 13px; color: {% if mode == 'copy' %}#4caf50{% else %}#7f8c8d{% endif %};">📋 複製</a> |
                <a href="{{ url_for('index', mode='edit') }}" style="margin-left: 4px; text-decoration: none; font-weight: bold; font-size: 13px; color: {% if mode == 'edit' %}#4caf50{% else %}#7f8c8d{% endif %};">✏️ 修改/刪除</a> |
            </div>

            {% if flash_error %}
            <div style="background: rgba(244, 67, 54, 0.2); border: 1px solid #f44336; color: #f44336; padding: 4px 8px; border-radius: 6px; font-size: 12px; margin: 4px 0; font-weight: bold;">
                {{ flash_error }}
            </div>
            {% endif %}


            <div>
                {% if mode == 'add' %}
                <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
                <form method="POST" action="{{ url_for('add_record') }}" style="display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin: 0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                    <span style="font-size:12px;">日期:</span><input type="date" name="date" value="{{ selected_date or today_str }}" required>
                    <span style="font-size:12px;">備註:</span><span><select name="note_type" id="add_note_type" onchange="toggleJobCustomNote('add')" style="width:85px;"><option value="null" selected>null</option><option value="Paid">Paid</option><option value="Off">Off</option><option value="other">other</option></select><input type="text" name="custom_note" id="add_custom_note" placeholder="自訂備註" style="display:none;width:100px;margin-top:3px;"></span>
                    <span style="font-size:12px;">工時:</span><input type="number" step="any" name="hours" value="8" style="width: 50px;" min="0">
                    <span style="font-size:12px;">時薪:</span><input type="number" step="any" name="rate" value="125" style="width: 50px;" min="0">
                    <button type="button" id="add_special_work_button" onclick="showJobSpecialWorkTime('add')" style="padding:4px 8px;">⏰ 新增特別返工時間</button>
                    <span id="add_special_work_fields" style="display:none;align-items:center;gap:4px;flex-wrap:wrap;">
                        <input type="hidden" name="special_work_action" id="add_special_work_action" value="">
                        <span style="font-size:12px;">特別返工開始:</span><input type="time" name="special_work_start" id="add_special_work_start" value="09:00">
                        <span style="font-size:12px;">特別返工結束:</span><input type="time" name="special_work_end" id="add_special_work_end" value="17:00">
                        <span style="font-size:12px;">鬧鐘提早2小時</span>
                        <button type="button" onclick="removeJobSpecialWorkTime('add')" style="padding:3px 6px;">移除特別返工時間</button>
                    </span>
                    <button type="submit" class="btn-success" style="padding:4px 8px;">確認新增</button>
                </form>
                </div>
                {% elif mode == 'copy' %}
                {% if data %}
                <form method="POST" action="{{ url_for('copy_record') }}" style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                    <span style="font-size:12px;">📋 複製原有日期:</span><select name="source_date" required style="max-width:190px;">{% for item in data|sort(attribute='date', reverse=True) %}<option value="{{ item.date }}" {% if selected_date == item.date %}selected{% endif %}>{{ item.date }}｜{{ item.hours }}h｜{{ item.note }}{% if item.special_work_time %}｜⏰{{ item.special_work_time.start }}-{{ item.special_work_time.end }}{% endif %}</option>{% endfor %}</select>
                    <span style="font-size:12px;">開始日期:</span><input type="date" name="target_start" value="{{ request.args.get('target_start') or today_str }}" required>
                    <span style="font-size:12px;">結束日期（單日可留空）:</span><input type="date" name="target_end" value="{{ request.args.get('target_end', '') }}">
                    <button type="button" id="copy_special_work_button" onclick="showJobSpecialWorkTime('copy')" style="padding:4px 8px;">⏰ 新增特別返工時間</button>
                    <span id="copy_special_work_fields" style="display:none;align-items:center;gap:4px;flex-wrap:wrap;">
                        <input type="hidden" name="special_work_action" id="copy_special_work_action" value="preserve">
                        <span style="font-size:12px;">特別返工開始:</span><input type="time" name="special_work_start" id="copy_special_work_start" value="09:00">
                        <span style="font-size:12px;">特別返工結束:</span><input type="time" name="special_work_end" id="copy_special_work_end" value="17:00">
                        <span style="font-size:12px;">鬧鐘提早2小時</span>
                        <button type="button" onclick="removeJobSpecialWorkTime('copy')" style="padding:3px 6px;">移除特別返工時間</button>
                    </span>
                    <button type="submit" class="btn-success" style="padding:4px 8px;">📋 批量複製</button>
                </form>
                {% else %}
                <span style="font-size:12px;">暫無記錄可供複製。</span>
                {% endif %}
                {% else %}
                <div style="display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin: 0;">
                    <form method="GET" action="{{ url_for('index') }}" style="margin:0; display:flex; align-items:center; gap:4px;">
                        <input type="hidden" name="mode" value="edit">
                        <span style="font-size:12px;">紀錄:</span>
                        <select name="edit_idx" onchange="this.form.submit()" style="max-width: 200px;">
                            {% for idx, item in sorted_indexed_data %}
                                <option value="{{ idx }}" {% if selected_edit_idx == idx %}selected{% endif %}>
                                    [{{ item.date }}] {{ item.hours }}h ({{ item.note }})
                                </option>
                            {% endfor %}
                        </select>
                    </form>
                    {% if edit_item %}
                    <form method="POST" action="{{ url_for('update_record') }}" style="margin:0; display:flex; align-items:center; gap:6px; flex-wrap:wrap;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}">
                        <input type="hidden" name="idx" value="{{ selected_edit_idx }}"><input type="hidden" name="original_date" value="{{ edit_item.date }}"><input type="hidden" name="confirm_delete" id="edit_confirm_delete" value="">
                        <input type="date" name="date" value="{{ edit_item.date }}" required style="width: 110px;">
                        {% set edit_note_lower = edit_item.note|string|lower %}
                        <span><select name="note_type" id="edit_note_type" onchange="toggleJobCustomNote('edit')" style="width:85px;">{% if edit_note_lower == 'null' %}<option value="null" selected>null</option>{% else %}<option value="null">null</option>{% endif %}{% if edit_note_lower == 'paid' %}<option value="Paid" selected>Paid</option>{% else %}<option value="Paid">Paid</option>{% endif %}{% if edit_note_lower == 'off' %}<option value="Off" selected>Off</option>{% else %}<option value="Off">Off</option>{% endif %}<option value="other" {% if edit_note_lower not in ['null','paid','off'] %}selected{% endif %}>other</option></select><input type="text" name="custom_note" id="edit_custom_note" value="{% if edit_note_lower not in ['null','paid','off'] %}{{ edit_item.note }}{% endif %}" placeholder="自訂備註" style="{% if edit_note_lower in ['null','paid','off'] %}display:none;{% endif %}width:100px;margin-top:3px;"></span>
                        <input type="number" step="any" name="hours" value="{{ edit_item.hours }}" style="width: 45px;" min="0">
                        <input type="number" step="any" name="rate" value="{{ edit_item.rate }}" style="width: 45px;" min="0">
                        <button type="button" id="edit_special_work_button" onclick="showJobSpecialWorkTime('edit')" style="padding:3px 6px;{% if edit_item.special_work_time %}display:none;{% endif %}">⏰ 新增特別返工時間</button>
                        <span id="edit_special_work_fields" style="{% if edit_item.special_work_time %}display:inline-flex;{% else %}display:none;{% endif %}align-items:center;gap:4px;flex-wrap:wrap;">
                            <input type="hidden" name="special_work_action" id="edit_special_work_action" value="{% if edit_item.special_work_time %}add{% endif %}">
                            <span style="font-size:12px;">特別返工開始:</span><input type="time" name="special_work_start" id="edit_special_work_start" value="{{ edit_item.special_work_time.start if edit_item.special_work_time else '09:00' }}">
                            <span style="font-size:12px;">特別返工結束:</span><input type="time" name="special_work_end" id="edit_special_work_end" value="{{ edit_item.special_work_time.end if edit_item.special_work_time else '17:00' }}">
                            <span style="font-size:12px;">鬧鐘提早2小時</span>
                            <button type="button" onclick="removeJobSpecialWorkTime('edit')" style="padding:3px 6px;">移除特別返工時間</button>
                        </span>
                        <button type="submit" name="action" value="update" class="btn-success" style="padding:3px 6px;">更新</button>
                        <button type="submit" name="action" value="delete" class="btn-danger" style="padding:3px 6px;" onclick="return confirmJobDelete(this.form)">刪除</button>
                    </form>
                    {% endif %}
                </div>
                {% endif %}
            </div>
        </div>
    </details>

    <div id="jobDayPopup" role="dialog" aria-label="日曆日期操作">
        <button type="button" data-action="add" title="新增" aria-label="新增">➕</button>
        <button type="button" data-action="copy" title="複製" aria-label="複製">📋</button>
        <button type="button" data-action="edit" title="修改" aria-label="修改">✏️</button>
        <button type="button" data-action="delete" title="刪除" aria-label="刪除">🗑️</button>
    </div>

    <script>
        function confirmJobDelete(form) {
            if (!window.confirm('確定刪除？')) return false;
            var field = form.querySelector('input[name="confirm_delete"]');
            if (field) field.value = '1';
            return true;
        }

        function showJobSpecialWorkTime(which) {
            var fields = document.getElementById(which + '_special_work_fields');
            var action = document.getElementById(which + '_special_work_action');
            var button = document.getElementById(which + '_special_work_button');
            var start = document.getElementById(which + '_special_work_start');
            var end = document.getElementById(which + '_special_work_end');
            if (!fields || !action) return;
            action.value = 'add';
            fields.style.display = 'inline-flex';
            if (button) button.style.display = 'none';
            if (start) { start.required = true; start.focus(); }
            if (end) end.required = true;
        }
        function removeJobSpecialWorkTime(which) {
            var fields = document.getElementById(which + '_special_work_fields');
            var action = document.getElementById(which + '_special_work_action');
            var button = document.getElementById(which + '_special_work_button');
            var start = document.getElementById(which + '_special_work_start');
            var end = document.getElementById(which + '_special_work_end');
            if (!fields || !action) return;
            action.value = which === 'add' ? '' : 'remove';
            fields.style.display = 'none';
            if (button) button.style.display = '';
            if (start) start.required = false;
            if (end) end.required = false;
        }
        function toggleJobCustomNote(which) {
            var select = document.getElementById(which === 'add' ? 'add_note_type' : 'edit_note_type');
            var input = document.getElementById(which === 'add' ? 'add_custom_note' : 'edit_custom_note');
            if (!select || !input) return;
            input.style.display = select.value === 'other' ? '' : 'none';
            input.required = select.value === 'other';
        }
        (function initCalendarDayActions() {
            const popup = document.getElementById('jobDayPopup');
            if (!popup) return;
            document.body.appendChild(popup);
            let activeCell = null;
            function positionPopup(cell) {
                const rect = cell.getBoundingClientRect();
                popup.style.display = 'flex';
                const width = popup.offsetWidth || 190, height = popup.offsetHeight || 55;
                const viewLeft = Math.min(Math.max(8, rect.left + rect.width / 2 - width / 2), Math.max(8, window.innerWidth - width - 8));
                let top = rect.bottom + window.scrollY + 6;
                if (rect.bottom + 6 + height > window.innerHeight - 8 && rect.top - height - 6 >= 8) top = rect.top + window.scrollY - height - 6;
                popup.style.left = (viewLeft + window.scrollX) + 'px';
                popup.style.top = top + 'px';
            }
            function hidePopup() { popup.style.display = 'none'; activeCell = null; }
            function showPopup(cell) {
                activeCell = cell;
                const recordIndex = (cell.getAttribute('data-record-index') || '').trim();
                const hasRecord = recordIndex !== '' && recordIndex !== 'None' && recordIndex !== 'null';
                // Force visibility with inline display so existing button CSS
                // cannot override the no-record state.
                popup.querySelectorAll('button[data-action]').forEach(button => {
                    const shouldShow = button.dataset.action === 'add' || hasRecord;
                    button.hidden = !shouldShow;
                    button.style.display = shouldShow ? 'inline-flex' : 'none';
                });
                positionPopup(cell);
            }
            // Event delegation is required because this script is rendered
            // before the calendar tables later in the HTML document.
            document.addEventListener('click', event => {
                const cell = event.target.closest('.calendar-day-cell');
                if (cell) {
                    event.stopPropagation();
                    showPopup(cell);
                }
            });
            document.addEventListener('keydown', event => {
                const cell = event.target.closest('.calendar-day-cell');
                if (cell && (event.key === 'Enter' || event.key === ' ')) {
                    event.preventDefault();
                    showPopup(cell);
                }
            });
            popup.addEventListener('click', event => {
                const button = event.target.closest('button[data-action]');
                if (!button || !activeCell) return;
                const action = button.dataset.action, date = activeCell.dataset.date;
                const recordIndex = activeCell.dataset.recordIndex;
                const params = new URLSearchParams();
                if (action === 'add') { params.set('mode','add'); params.set('selected_date',date); }
                else if (action === 'copy') { params.set('mode','copy'); params.set('selected_date',date); }
                else {
                    if (!recordIndex) { hidePopup(); return; }
                    if (action === 'delete') {
                        hidePopup();
                        if (!window.confirm('確定刪除？')) return;
                        try { sessionStorage.setItem('jobPanelRestore', JSON.stringify({scrollY: window.scrollY})); } catch (e) {}
                        const deleteForm = document.createElement('form');
                        deleteForm.method = 'POST';
                        deleteForm.action = window.location.pathname.endsWith('/') ? window.location.pathname + 'update' : window.location.pathname + '/update';
                        [['idx', recordIndex], ['original_date', date], ['action', 'delete'], ['confirm_delete', '1']].forEach(function (pair) {
                            const input = document.createElement('input');
                            input.type = 'hidden'; input.name = pair[0]; input.value = pair[1];
                            deleteForm.appendChild(input);
                        });
                        document.body.appendChild(deleteForm);
                        if (window.jobInjectCsrf) window.jobInjectCsrf(deleteForm);
                        deleteForm.requestSubmit();
                        return;
                    }
                    params.set('mode','edit'); params.set('edit_idx',recordIndex); params.set('selected_date',date);
                }
                window.location.href = window.location.pathname + '?' + params.toString();
            });
            document.addEventListener('click', event => {
                if (!popup.contains(event.target) && !event.target.closest('.calendar-day-cell')) hidePopup();
            });
            window.addEventListener('resize', () => { if (activeCell && popup.style.display !== 'none') positionPopup(activeCell); });
        })();

        const consoleDetails = document.getElementById('consoleDetails');
        if (consoleDetails) {
            const savedState = localStorage.getItem('job_console_open');
            const hasCalendarAction = new URLSearchParams(window.location.search).has('selected_date');
            if (hasCalendarAction || savedState === 'true') {
                consoleDetails.open = true;
            } else {
                consoleDetails.open = false;
            }

            function updatePadding() {
                if (consoleDetails.open) {
                    document.body.style.paddingTop = (consoleDetails.offsetHeight + 10) + 'px';
                } else {
                    document.body.style.paddingTop = '38px';
                }
            }

            updatePadding();
            window.addEventListener('resize', updatePadding);

            consoleDetails.addEventListener('toggle', function() {
                localStorage.setItem('job_console_open', consoleDetails.open);
                updatePadding();
            });
            consoleDetails.querySelectorAll('form[method="POST"]').forEach(function (form) {
                form.addEventListener('submit', function () {
                    try { sessionStorage.setItem('jobPanelRestore', JSON.stringify({scrollY: window.scrollY})); } catch (e) {}
                });
            });
            try {
                const savedPanel = sessionStorage.getItem('jobPanelRestore');
                if (savedPanel) {
                    sessionStorage.removeItem('jobPanelRestore');
                    const panelState = JSON.parse(savedPanel);
                    requestAnimationFrame(function () { window.scrollTo(0, Number(panelState.scrollY) || 0); });
                }
            } catch (e) {}
        }
    </script>

    <div class="container">
        <div class="grid-2">
            <div>
                <div class="card calendar-card">
                    <div class="calendar-heading"><span style="display:inline-flex;align-items:center;gap:8px;"><span class="job-home-title">{{ work_title }}</span>{% set speech_month = recent_calendar_months.get(current_ym, {}) %}<button type="button" id="jobMonthlySpeechBtn" style="width:38px;height:38px;font-size:1.15rem;padding:0;border-radius:50%;cursor:pointer;" title="讀出本月薪資摘要" aria-label="讀出本月薪資摘要" data-hours="{{ speech_month.get('hours', 0) }}" data-month-pay="{{ speech_month.get('total_pay', 0) }}" data-total="{{ total_sum }}">🔊</button><button type="button" id="jobMonthlySpeechStopBtn" hidden style="width:38px;height:38px;font-size:1.15rem;padding:0;border-radius:50%;cursor:pointer;background:#fff1f1;color:#b91c1c;border:1px solid #ef4444;" title="停止朗讀" aria-label="停止朗讀">⏹️</button></span><span class="income-total">總金💰 <span style="font-family:monospace;">$ {{ "{:,}".format(total_sum) }} HKD</span></span></div>
                    {% for m, info in recent_calendar_months.items() %}
                        <h4 style="margin: 10px 0 5px 0; font-size: 14px;">📅 【{{ m }}】總工時：<code>{{ info.hours }}h</code> | 月收入：<code>$ {{ info.total_pay }}</code></h4>
                        <div class="job-calendar-responsive">
                            <table>
                                <tr><th>日</th><th>一</th><th>二</th><th>三</th><th>四</th><th>五</th><th>六</th></tr>
                                {% for week in info.cal %}
                                    <tr>
                                        {% for d in week %}
                                            {% if d == 0 %}
                                                <td class="calendar-empty-cell" aria-hidden="true"></td>
                                            {% else %}
                                                {% set day_info = info.days.get(d) %}
                                                {% set is_today = (m == current_ym and d == current_day) %}
                                                <td class="calendar-day-cell" data-date="{{ '%s-%02d'|format(m, d) }}"
                                                    data-record-index="{{ day_info.index if day_info else '' }}" tabindex="0" role="button"
                                                    aria-label="{{ m }}-{{ '%02d'|format(d) }} 日記錄操作" style="
                                                    {% if day_info and day_info.note == 'paid' %}background-color: #FFD54F; color: #000000;
                                                    {% elif day_info and day_info.pay > 0 %}background-color: #388E3C; color: #ffffff;
                                                    {% elif day_info and day_info.note == 'off' %}background-color: #4A2E2B; color: #E57373;{% endif %}
                                                    {% if is_today %}
                                                        border: 2px solid #38ef7d !important; box-shadow: inset 0 0 8px rgba(56, 239, 125, 0.6);
                                                    {% endif %}
                                                ">
                                                    <b style="{% if day_info and day_info.note == 'paid' %}color: {% if day_info.hours == 0 %}#ff0000{% else %}#0000ff{% endif %}; font-size: 15px;{% elif is_today %}color: #38ef7d; font-size: 15px; text-shadow: 0 0 5px rgba(56, 239, 125, 0.8);{% endif %}">{{ d }}</b>
                                                    {% if day_info and day_info.note == 'paid' %}
                                                        <br><span style="color:#000000; font-size:11px;">Paid</span>
                                                    {% elif day_info and day_info.pay > 0 %}
                                                        <br><span class="calendar-pay" style="color:#ffffff;">${{ day_info.pay }}</span>
                                                    {% elif day_info and day_info.note == 'off' %}
                                                        <br><span style="color:#E57373; font-size:11px;">off</span>
                                                    {% endif %}
                                                </td>
                                            {% endif %}
                                        {% endfor %}
                                    </tr>
                                {% endfor %}
                            </table>
                        </div>
                    {% endfor %}

                    {% if older_calendar_months %}
                        <details style="margin-top: 15px; border-top: 1px dashed rgba(200, 230, 201, 0.4); padding-top: 10px;">
                            <summary style="font-size: 14px;">📂 展開所有以往月份的日曆 (共 {{ older_calendar_months|length }} 個月份)</summary>
                            <div style="margin-top: 10px;">
                                {% for m, info in older_calendar_months.items() %}
                                    <h4 style="margin: 15px 0 5px 0; font-size: 14px;">📅 【{{ m }}】總工時：<code>{{ info.hours }}h</code> | 月收入：<code>$ {{ info.total_pay }}</code></h4>
                                    <div class="job-calendar-responsive">
                                        <table>
                                            <tr><th>日</th><th>一</th><th>二</th><th>三</th><th>四</th><th>五</th><th>六</th></tr>
                                            {% for week in info.cal %}
                                                <tr>
                                                    {% for d in week %}
                                                        {% if d == 0 %}
                                                            <td class="calendar-empty-cell" aria-hidden="true"></td>
                                                        {% else %}
                                                            {% set day_info = info.days.get(d) %}
                                                            {% set is_today = (m == current_ym and d == current_day) %}
                                                            <td class="calendar-day-cell" data-date="{{ '%s-%02d'|format(m, d) }}"
                                                                data-record-index="{{ day_info.index if day_info else '' }}" tabindex="0" role="button"
                                                                aria-label="{{ m }}-{{ '%02d'|format(d) }} 日記錄操作" style="
                                                                {% if day_info and day_info.note == 'paid' %}background-color: #FFD54F; color: #000000;
                                                                {% elif day_info and day_info.pay > 0 %}background-color: #388E3C; color: #ffffff;
                                                                {% elif day_info and day_info.note == 'off' %}background-color: #4A2E2B; color: #E57373;{% endif %}
                                                                {% if is_today %}
                                                                    border: 2px solid #38ef7d !important; box-shadow: inset 0 0 8px rgba(56, 239, 125, 0.6);
                                                                {% endif %}
                                                            ">
                                                                <b style="{% if day_info and day_info.note == 'paid' %}color: {% if day_info.hours == 0 %}#ff0000{% else %}#0000ff{% endif %}; font-size: 15px;{% elif is_today %}color: #38ef7d; font-size: 15px; text-shadow: 0 0 5px rgba(56, 239, 125, 0.8);{% endif %}">{{ d }}</b>
                                                                {% if day_info and day_info.note == 'paid' %}
                                                                    <br><span style="color:#000000; font-size:11px;">Paid</span>
                                                                {% elif day_info and day_info.pay > 0 %}
                                                                    <br><span class="calendar-pay" style="color:#ffffff;">${{ day_info.pay }}</span>
                                                                {% elif day_info and day_info.note == 'off' %}
                                                                    <br><span style="color:#E57373; font-size:11px;">off</span>
                                                                {% endif %}
                                                            </td>
                                                        {% endif %}
                                                    {% endfor %}
                                                </tr>
                                            {% endfor %}
                                        </table>
                                    </div>
                                {% endfor %}
                            </div>
                        </details>
                    {% endif %}
                </div>

                <div class="card">
                    <h3 style="margin-top:0; font-size: 16px;">📊 本期出糧週期明細</h3>
                    {% if not data %}
                        <p style="font-size: 13px;">💡 提示：請先在頂部控制台新增第一筆資料！</p>
                    {% else %}
                        <div class="grid-3" style="margin-bottom: 10px;">
                            <div class="stat-box">
                                <span style="font-size: 12px; display: block; opacity: 0.8;">📆 今期（本月）</span>
                                <span style="font-size: 14px; font-weight: bold;">{{ start.strftime('%Y/%m/%d') }} ~ {{ end.strftime('%m/%d') }}</span>
                            </div>
                            <div class="stat-box">
                                <span style="font-size: 12px; display: block; opacity: 0.8;">⏱️ 今期總工時</span>
                                <span style="font-size: 14px; font-weight: bold;">{{ total_h|int }} 小時 ({{ work_days }} 天)</span>
                            </div>
                            <div class="stat-box">
                                <span style="font-size: 12px; display: block; opacity: 0.8;">💰 今期薪水</span>
                                <span style="font-size: 14px; font-weight: bold;">$ {{ total_t|int }}</span>
                            </div>
                        </div>
                        <div class="grid-3">
                            <div class="stat-box">
                                <span style="font-size: 12px; display: block; opacity: 0.8;">📆 上一期（上月）</span>
                                <span style="font-size: 14px; font-weight: bold;">{{ previous_start.strftime('%Y/%m/%d') }} ~ {{ previous_end.strftime('%m/%d') }}</span>
                            </div>
                            <div class="stat-box">
                                <span style="font-size: 12px; display: block; opacity: 0.8;">⏱️ 上一期總工時</span>
                                <span style="font-size: 14px; font-weight: bold;">{{ previous_total_h|int }} 小時 ({{ previous_work_days }} 天)</span>
                            </div>
                            <div class="stat-box">
                                <span style="font-size: 12px; display: block; opacity: 0.8;">💰 上一期薪水</span>
                                <span style="font-size: 14px; font-weight: bold;">$ {{ previous_total_t|int }}</span>
                            </div>
                        </div>
                    {% endif %}
                    <div style="margin-top:12px; padding-top:10px; border-top:1px solid rgba(200,230,201,0.45);">
                        <details>
                            <summary>📥 點擊展開：匯出薪資單 (.xlsx / .pdf / .jpg)</summary>
                            <div style="margin-top: 10px;">
                                {% if data %}
                                    <div style="display:flex; flex-direction:column; gap:8px; width:100%;">
                                        <div style="display:flex; gap:8px; flex-wrap:wrap;">
                                            <form method="POST" action="{{ url_for('download', file_type='excel') }}" style="display:inline;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="current"><button type="submit" class="btn-success" style="padding:6px 10px; text-decoration:none; border-radius:4px; font-size:13px; border:0;cursor:pointer;font-family:inherit;">🟢 Excel｜匯出今期</button></form>
                                            <form method="POST" action="{{ url_for('download', file_type='excel') }}" style="display:inline;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="previous"><button type="submit" class="btn-success" style="padding:6px 10px; text-decoration:none; border-radius:4px; font-size:13px; opacity:.8; border:0;cursor:pointer;font-family:inherit;">🟢 Excel｜匯出上一期</button></form>
                                        </div>
                                        <div style="display:flex; gap:8px; flex-wrap:wrap;">
                                            <form method="POST" action="{{ url_for('download', file_type='pdf') }}" style="display:inline;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="current"><button type="submit" class="btn-danger" style="padding:6px 10px; text-decoration:none; border-radius:4px; font-size:13px; border:0;cursor:pointer;font-family:inherit;">🔴 PDF｜匯出今期</button></form>
                                            <form method="POST" action="{{ url_for('download', file_type='pdf') }}" style="display:inline;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="previous"><button type="submit" class="btn-danger" style="padding:6px 10px; text-decoration:none; border-radius:4px; font-size:13px; opacity:.8; border:0;cursor:pointer;font-family:inherit;">🔴 PDF｜匯出上一期</button></form>
                                        </div>
                                        <div style="display:flex; gap:8px; flex-wrap:wrap;">
                                            <form method="POST" action="{{ url_for('download', file_type='jpg') }}" style="display:inline;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="current"><button type="submit" style="background:#81c784; color:white; padding:6px 10px; text-decoration:none; border-radius:4px; font-size:13px; border:0;cursor:pointer;font-family:inherit;" class="btn-info">🔵 JPG｜匯出今期</button></form>
                                            <form method="POST" action="{{ url_for('download', file_type='jpg') }}" style="display:inline;margin:0;"><input type="hidden" name="csrf_token" value="{{ csrf_token }}"><input type="hidden" name="period" value="previous"><button type="submit" style="background:#81c784; color:white; padding:6px 10px; text-decoration:none; border-radius:4px; font-size:13px; opacity:.8; border:0;cursor:pointer;font-family:inherit;" class="btn-info">🔵 JPG｜匯出上一期</button></form>
                                        </div>
                                        <div style="display:flex; gap:8px; flex-wrap:wrap;">
                                            <button type="button" onclick="copyCalendarSyncUrl(this)" style="background:#4fc3f7; color:#06324a; border:0; padding:6px 10px; border-radius:4px; font-size:13px; cursor:pointer;">📅 同步返工日去日曆 App（只顯示返工日）</button>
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
                                            if (url.indexOf('token=v1.') === -1) { btn.textContent = m.missing; return; }
                                            function done() { btn.textContent = m.done; }
                                            if (navigator.clipboard && navigator.clipboard.writeText) {
                                                navigator.clipboard.writeText(url).then(done, function () { window.prompt(m.prompt, url); });
                                            } else {
                                                window.prompt(m.prompt, url);
                                            }
                                        }
                                        </script>
                                    </div>
                                {% else %}
                                    <p style="opacity:0.6; font-size:13px; margin:5px 0 0 0;">目前無資料可供匯出。</p>
                                {% endif %}
                            </div>
                        </details>
                    </div>
                </div>

                <div class="card">
                    <h3 style="margin-top:0; font-size: 16px;">📋 每日薪資明細表</h3>
                    <div style="overflow-x: auto;">
                        <table>
                            <tr><th>日期</th><th>星期</th><th>工時</th><th>當日薪資</th><th>備註</th></tr>
                            {% for row in table_data %}
                                <tr>
                                    <td>{{ row.date }}</td>
                                    <td>{{ row.weekday }}</td>
                                    <td>{{ row.hours }}</td>
                                    <td>{{ row.pay }}</td>
                                    <td>{{ row.note }}</td>
                                </tr>
                            {% else %}
                                <tr><td colspan="5" style="opacity: 0.6;">本期尚無工作薪資記錄。</td></tr>
                            {% endfor %}
                        </table>
                    </div>
                </div>
            </div>
        </div>
    </div>
    <br><br>
    <p style="opacity: 0.7; margin: 4px 0 0 0; font-size: 12px;">Copyright &copy; 2026 คาร์ลอส. All Rights Reserved. | 系統時間: {{ today_str }}</p>
<script>
(function () {
  const btn = document.getElementById('jobMonthlySpeechBtn');
  const stopBtn = document.getElementById('jobMonthlySpeechStopBtn');
  if (!btn || !stopBtn) return;
  function setSpeaking(isSpeaking) { stopBtn.hidden = !isSpeaking; }
  stopBtn.addEventListener('click', function () {
    try { window.speechSynthesis.cancel(); } catch (_) {}
    setSpeaking(false);
  });
  if (!('speechSynthesis' in window) || !('SpeechSynthesisUtterance' in window)) {
    btn.addEventListener('click', function () { alert('此瀏覽器不支援人聲朗讀。'); });
    return;
  }
  const synth = window.speechSynthesis;
  let voices = [];
  function loadVoices() { try { voices = synth.getVoices() || []; } catch (_) { voices = []; } }
  loadVoices();
  if (typeof synth.addEventListener === 'function') synth.addEventListener('voiceschanged', loadVoices);
  else if ('onvoiceschanged' in synth) synth.onvoiceschanged = loadVoices;
  btn.addEventListener('click', function () {
    let lang = String(document.documentElement.lang || 'zh-Hant').toLowerCase();
    // Fetch the shared language setting synchronously from the already-applied page language when possible.
    lang = lang.startsWith('th') ? 'th' : (lang === 'en' || lang.startsWith('en-')) ? 'en' : 'zh-Hant';
    const hours = Number(btn.dataset.hours || 0), monthPay = Number(btn.dataset.monthPay || 0), total = Number(btn.dataset.total || 0);
    const locale = lang === 'th' ? 'th-TH' : lang === 'en' ? 'en-HK' : 'zh-HK';
    const fmt = n => new Intl.NumberFormat(locale, {maximumFractionDigits: 2}).format(n);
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
    const norm = v => String(v || '').toLowerCase().replace(/_/g, '-');
    let voice = voices.find(v => norm(v.lang) === norm(voiceLang)) || voices.find(v => voicePattern.test(norm(v.lang)));
    if (!voice && lang === 'zh-Hant') voice = voices.find(v => /^zh(-|$)/i.test(norm(v.lang)));
    try {
      synth.cancel();
      const utterance = new SpeechSynthesisUtterance(text);
      utterance.lang = voice ? (voice.lang || voiceLang) : voiceLang;
      if (voice) utterance.voice = voice;
      utterance.rate = 0.9;
      utterance.volume = 1.0;
      utterance.onstart = function () { setSpeaking(true); };
      utterance.onend = function () { setSpeaking(false); };
      utterance.onerror = function (event) {
        setSpeaking(false);
        if (event && event.error !== 'canceled' && event.error !== 'interrupted') alert('朗讀未能開始（' + (event && event.error ? event.error : 'unknown') + '）。請檢查裝置語音及音量設定。');
      };
      setSpeaking(true);
      synth.speak(utterance);
      if (typeof synth.resume === 'function') synth.resume();
    } catch (_) { alert('無法啟動朗讀，請確認裝置有可用語音。'); }
  });
})();
</script>
<script>
(async function(){
 const maps={
 en:{'新增':'Add','修改':'Edit','刪除':'Delete','複製':'Copy','儲存':'Save','取消':'Cancel','搜尋':'Search','清除':'Clear','完成':'Completed','未完成':'Incomplete','Paid':'Paid','休息':'Off','其他':'Other','工時':'Hours','時薪':'Hourly rate','收入':'Income','總收入':'Total income','本月':'This month','上月':'Last month','今日':'Today','日期':'Date','備註':'Notes','選擇月份':'Select month','匯出':'Export','下載':'Download','服務統計':'Service statistics','圖表':'Charts','確定':'Confirm','返回':'Back','複製到日期':'Copy to date','開始日期':'Start date','結束日期':'End date','月份':'Month','年':'Year','月':'Month','日':'Day','時':'Hours','分鐘':'Minutes','新增記錄':'Add record','修改記錄':'Edit record','刪除記錄':'Delete record','選擇日期':'Select date','開始':'Start','結束':'End','上一月':'Previous month','下一月':'Next month','上一期':'Previous period','今期':'Current period','匯出今期':'Export current period','匯出上一期':'Export previous period','目前無資料可供匯出。':'No data available to export.','歷史以來總收入累計金額：':'All-time cumulative income:','系統時間：':'System time:','圖表載入失敗，請稍後再試':'Chart loading failed. Please try again later.','新增成功':'Added successfully','儲存成功':'Saved successfully','確定刪除？':'Are you sure you want to delete this?','備註（可選）':'Notes (optional)','自訂備註':'Custom note','Paid（已出糧）':'Paid','Off（休息）':'Off','其他（自訂）':'Other (custom)','複製記錄':'Copy records','單日':'Single day','日期範圍':'Date range','套用':'Apply','設定':'Settings','收入統計':'Income statistics','工作日':'Work days','總工時':'Total hours','平均工時':'Average hours','總額':'Total','金額':'Amount','操作':'Actions','狀態':'Status','全部':'All','載入中…':'Loading…','載入中...':'Loading...','週一':'Mon','週二':'Tue','週三':'Wed','週四':'Thu','週五':'Fri','週六':'Sat','週日':'Sun','月度工資日曆':'Monthly Salary Calendar','月收入':'Monthly income','總工時':'Total hours','每日工資':'Daily pay','當日薪資':'Daily pay','本期出糧週期明細':'Current pay-period details','本期出糧週期':'Current pay period','本期':'Current period','上一期':'Previous period','今期總工時':'Current period total hours','上一期總工時':'Previous period total hours','點擊展開':'Click to expand','展開所有以往月份的日曆':'Expand all previous monthly calendars','匯出薪資單':'Export payslip','匯出今期':'Export current period','匯出上一期':'Export previous period','半月工資表':'Semi-monthly salary report','工資管理系統':'Salary Management System','輸入自訂備註':'Enter custom note','自訂備註':'Custom note','確認新增':'Confirm add','批量複製':'Copy in bulk','複製原有日期':'Source date to copy','複製開始日期':'Copy start date','複製結束日期':'Copy end date','單日可留空':'Leave blank for a single day','選擇記錄':'Select record','最新在上':'Newest first','暫無記錄可供複製':'No records available to copy','本期尚無工作薪資記錄':'No salary records for this period','提示':'Tip','請先在頂部控制台新增第一筆資料':'Please add the first record in the top control panel','數據統計與圖表分析':'Statistics and chart analysis','查看圖表':'View charts','收起圖表':'Hide charts','正在載入圖表分析':'Loading chart analysis','展開':'Expand','目前無資料可供匯出':'No data available to export','成功新增記錄':'Record added successfully','找不到要複製的原有日期記錄':'Source record to copy was not found','請選擇有效的複製日期範圍':'Please select a valid copy date range','批量複製完成':'Bulk copy completed','記錄已刪除':'Record deleted','成功新增':'Added successfully','新增失敗':'Failed to add','不能重複新增相同日子的記錄':'A record already exists for this date','系統時間':'System time','歷史以來總收入累計金額':'All-time cumulative income','工資神器':'Salary Manager'},
 th:{'新增':'เพิ่ม','修改':'แก้ไข','刪除':'ลบ','複製':'คัดลอก','儲存':'บันทึก','取消':'ยกเลิก','搜尋':'ค้นหา','清除':'ล้าง','完成':'เสร็จแล้ว','未完成':'ยังไม่เสร็จ','Paid':'จ่ายแล้ว','休息':'หยุด','其他':'อื่นๆ','工時':'ชั่วโมงทำงาน','時薪':'ค่าจ้างต่อชั่วโมง','收入':'รายได้','總收入':'รายได้รวม','本月':'เดือนนี้','上月':'เดือนก่อน','今日':'วันนี้','日期':'วันที่','備註':'หมายเหตุ','選擇月份':'เลือกเดือน','匯出':'ส่งออก','下載':'ดาวน์โหลด','服務統計':'สถิติบริการ','圖表':'กราฟ','確定':'ยืนยัน','返回':'กลับ','複製到日期':'คัดลอกไปยังวันที่','開始日期':'วันที่เริ่มต้น','結束日期':'วันที่สิ้นสุด','月份':'เดือน','年':'ปี','月':'เดือน','日':'วัน','新增記錄':'เพิ่มรายการ','修改記錄':'แก้ไขรายการ','刪除記錄':'ลบรายการ','選擇日期':'เลือกวันที่','開始':'เริ่มต้น','結束':'สิ้นสุด','上一月':'เดือนก่อน','下一月':'เดือนถัดไป','上一期':'งวดก่อน','今期':'งวดปัจจุบัน','匯出今期':'ส่งออกงวดปัจจุบัน','匯出上一期':'ส่งออกงวดก่อน','目前無資料可供匯出。':'ไม่มีข้อมูลสำหรับส่งออก','歷史以來總收入累計金額：':'รายได้สะสมทั้งหมด:','系統時間：':'เวลาระบบ:','圖表載入失敗，請稍後再試':'โหลดกราฟไม่สำเร็จ กรุณาลองอีกครั้ง','新增成功':'เพิ่มสำเร็จ','儲存成功':'บันทึกสำเร็จ','確定刪除？':'ยืนยันการลบหรือไม่?','備註（可選）':'หมายเหตุ (ไม่บังคับ)','自訂備註':'หมายเหตุที่กำหนดเอง','Paid（已出糧）':'จ่ายแล้ว','Off（休息）':'หยุด','其他（自訂）':'อื่นๆ (กำหนดเอง)','複製記錄':'คัดลอกรายการ','單日':'วันเดียว','日期範圍':'ช่วงวันที่','套用':'ใช้','設定':'ตั้งค่า','收入統計':'สถิติรายได้','工作日':'วันทำงาน','總工時':'ชั่วโมงรวม','平均工時':'ชั่วโมงเฉลี่ย','總額':'ยอดรวม','金額':'จำนวนเงิน','操作':'การดำเนินการ','狀態':'สถานะ','全部':'ทั้งหมด','載入中…':'กำลังโหลด…','載入中...':'กำลังโหลด...','週一':'จ.','週二':'อ.','週三':'พ.','週四':'พฤ.','週五':'ศ.','週六':'ส.','週日':'อา.','月度工資日曆':'ปฏิทินเงินเดือนรายเดือน','月收入':'รายได้ต่อเดือน','總工時':'ชั่วโมงรวม','每日工資':'ค่าจ้างรายวัน','當日薪資':'ค่าจ้างรายวัน','本期出糧週期明細':'รายละเอียดงวดจ่ายเงินปัจจุบัน','本期出糧週期':'งวดจ่ายเงินปัจจุบัน','本期':'งวดปัจจุบัน','上一期':'งวดก่อนหน้า','今期總工時':'ชั่วโมงรวมงวดปัจจุบัน','上一期總工時':'ชั่วโมงรวมงวดก่อนหน้า','點擊展開':'คลิกเพื่อขยาย','展開所有以往月份的日曆':'ขยายปฏิทินเดือนก่อนหน้าทั้งหมด','匯出薪資單':'ส่งออกสลิปเงินเดือน','匯出今期':'ส่งออกงวดปัจจุบัน','匯出上一期':'ส่งออกงวดก่อนหน้า','半月工資表':'รายงานเงินเดือนรายครึ่งเดือน','工資管理系統':'ระบบจัดการเงินเดือน','輸入自訂備註':'ป้อนหมายเหตุที่กำหนดเอง','自訂備註':'หมายเหตุที่กำหนดเอง','確認新增':'ยืนยันการเพิ่ม','批量複製':'คัดลอกหลายรายการ','複製原有日期':'วันที่ต้นทาง','複製開始日期':'วันที่เริ่มคัดลอก','複製結束日期':'วันที่สิ้นสุดการคัดลอก','單日可留空':'เว้นว่างได้หากเป็นวันเดียว','選擇記錄':'เลือกรายการ','最新在上':'รายการล่าสุดอยู่ด้านบน','暫無記錄可供複製':'ไม่มีรายการให้คัดลอก','本期尚無工作薪資記錄':'ไม่มีบันทึกค่าจ้างในงวดนี้','提示':'คำแนะนำ','請先在頂部控制台新增第一筆資料':'กรุณาเพิ่มรายการแรกที่แผงควบคุมด้านบน','數據統計與圖表分析':'สถิติและการวิเคราะห์กราฟ','查看圖表':'ดูกราฟ','收起圖表':'ซ่อนกราฟ','正在載入圖表分析':'กำลังโหลดการวิเคราะห์กราฟ','展開':'ขยาย','目前無資料可供匯出':'ไม่มีข้อมูลสำหรับส่งออก','成功新增記錄':'เพิ่มรายการสำเร็จ','找不到要複製的原有日期記錄':'ไม่พบรายการต้นทางที่จะคัดลอก','請選擇有效的複製日期範圍':'กรุณาเลือกช่วงวันที่คัดลอกที่ถูกต้อง','批量複製完成':'คัดลอกหลายรายการเสร็จแล้ว','記錄已刪除':'ลบรายการแล้ว','成功新增':'เพิ่มสำเร็จ','新增失敗':'เพิ่มไม่สำเร็จ','不能重複新增相同日子的記錄':'มีรายการของวันที่นี้อยู่แล้ว ไม่สามารถเพิ่มซ้ำได้','系統時間':'เวลาระบบ','歷史以來總收入累計金額':'รายได้สะสมทั้งหมด','工資神器':'ตัวจัดการเงินเดือน'}
 };

 Object.assign(maps.en, {'總金💰':'Total 💰'});
 Object.assign(maps.th, {'總金💰':'ยอดรวม 💰'});
 // Expanded common UI vocabulary so labels, mixed text, and dynamically rendered controls are localized.
 Object.assign(maps.en, {'新增資料': 'Add data', '新增工資': 'Add salary', '工作記錄': 'Work records', '工資記錄': 'Salary records', '工資日曆': 'Salary calendar', '出糧日期': 'Payday', '出糧日': 'Payday', '月薪': 'Monthly salary', '日薪': 'Daily pay', '時薪': 'Hourly pay', '工資': 'Salary', '薪金': 'Wages', '金額': 'Amount', '工作時數': 'Working hours', '總時數': 'Total hours', '收入合計': 'Total income', '本月總收入': "This month's total income", '上月總收入': "Last month's total income", '本期收入': 'Current period income', '上期收入': 'Previous period income', '備註': 'Notes', '狀態': 'Status', '已付款': 'Paid', '未付款': 'Unpaid', '休假': 'Day off', '自訂': 'Custom', '其他': 'Other', '選擇': 'Select', '請選擇': 'Please select', '請輸入': 'Please enter', '新增日期': 'Add date', '修改日期': 'Edit date', '刪除記錄': 'Delete record', '確認刪除': 'Confirm deletion', '確定要刪除嗎？': 'Are you sure you want to delete this?', '複製日期': 'Copy date', '複製記錄至其他日期': 'Copy records to another date', '開始日期': 'Start date', '結束日期': 'End date', '單日複製': 'Copy one day', '批量複製': 'Bulk copy', '複製成功': 'Copied successfully', '複製失敗': 'Copy failed', '儲存成功': 'Saved successfully', '儲存失敗': 'Save failed', '更新成功': 'Updated successfully', '刪除成功': 'Deleted successfully', '載入失敗': 'Failed to load', '資料載入中': 'Loading data', '沒有資料': 'No data', '暫無資料': 'No data available', '服務統計': 'Service statistics', '收入統計': 'Income statistics', '工時統計': 'Hours statistics', '每月統計': 'Monthly statistics', '圖表分析': 'Chart analysis', '顯示圖表': 'Show charts', '隱藏圖表': 'Hide charts', '展開全部': 'Expand all', '收起全部': 'Collapse all', '匯出 Excel': 'Export Excel', '匯出 CSV': 'Export CSV', '匯出 PDF': 'Export PDF', '下載圖片': 'Download image', '設定': 'Settings', '返回主頁': 'Back to home', '上一頁': 'Previous', '下一頁': 'Next', '上個月': 'Previous month', '下個月': 'Next month', '星期日': 'Sunday', '星期一': 'Monday', '星期二': 'Tuesday', '星期三': 'Wednesday', '星期四': 'Thursday', '星期五': 'Friday', '星期六': 'Saturday', '總計': 'Total', '平均': 'Average', '累計': 'Cumulative', '歷史累計收入': 'Historical cumulative income', '系統時間': 'System time', '載入圖表失敗，請稍後再試': 'Chart loading failed. Please try again later.'});
 Object.assign(maps.th, {'新增資料': 'เพิ่มข้อมูล', '新增工資': 'เพิ่มค่าจ้าง', '工作記錄': 'บันทึกการทำงาน', '工資記錄': 'บันทึกเงินเดือน', '工資日曆': 'ปฏิทินเงินเดือน', '出糧日期': 'วันจ่ายเงิน', '出糧日': 'วันจ่ายเงิน', '月薪': 'เงินเดือนรายเดือน', '日薪': 'ค่าจ้างรายวัน', '時薪': 'ค่าจ้างต่อชั่วโมง', '工資': 'เงินเดือน', '薪金': 'ค่าจ้าง', '金額': 'จำนวนเงิน', '工作時數': 'ชั่วโมงทำงาน', '總時數': 'ชั่วโมงรวม', '收入合計': 'รายได้รวม', '本月總收入': 'รายได้รวมเดือนนี้', '上月總收入': 'รายได้รวมเดือนก่อน', '本期收入': 'รายได้งวดปัจจุบัน', '上期收入': 'รายได้งวดก่อน', '備註': 'หมายเหตุ', '狀態': 'สถานะ', '已付款': 'จ่ายแล้ว', '未付款': 'ยังไม่จ่าย', '休假': 'วันหยุด', '自訂': 'กำหนดเอง', '其他': 'อื่นๆ', '選擇': 'เลือก', '請選擇': 'กรุณาเลือก', '請輸入': 'กรุณากรอก', '新增日期': 'เพิ่มวันที่', '修改日期': 'แก้ไขวันที่', '刪除記錄': 'ลบบันทึก', '確認刪除': 'ยืนยันการลบ', '確定要刪除嗎？': 'คุณแน่ใจหรือไม่ว่าต้องการลบ?', '複製日期': 'คัดลอกวันที่', '複製記錄至其他日期': 'คัดลอกบันทึกไปยังวันอื่น', '開始日期': 'วันที่เริ่มต้น', '結束日期': 'วันที่สิ้นสุด', '單日複製': 'คัดลอกวันเดียว', '批量複製': 'คัดลอกหลายรายการ', '複製成功': 'คัดลอกสำเร็จ', '複製失敗': 'คัดลอกไม่สำเร็จ', '儲存成功': 'บันทึกสำเร็จ', '儲存失敗': 'บันทึกไม่สำเร็จ', '更新成功': 'อัปเดตสำเร็จ', '刪除成功': 'ลบสำเร็จ', '載入失敗': 'โหลดไม่สำเร็จ', '資料載入中': 'กำลังโหลดข้อมูล', '沒有資料': 'ไม่มีข้อมูล', '暫無資料': 'ไม่มีข้อมูล', '服務統計': 'สถิติบริการ', '收入統計': 'สถิติรายได้', '工時統計': 'สถิติชั่วโมงทำงาน', '每月統計': 'สถิติรายเดือน', '圖表分析': 'วิเคราะห์กราฟ', '顯示圖表': 'แสดงกราฟ', '隱藏圖表': 'ซ่อนกราฟ', '展開全部': 'ขยายทั้งหมด', '收起全部': 'ย่อทั้งหมด', '匯出 Excel': 'ส่งออก Excel', '匯出 CSV': 'ส่งออก CSV', '匯出 PDF': 'ส่งออก PDF', '下載圖片': 'ดาวน์โหลดรูปภาพ', '設定': 'ตั้งค่า', '返回主頁': 'กลับหน้าหลัก', '上一頁': 'ก่อนหน้า', '下一頁': 'ถัดไป', '上個月': 'เดือนก่อน', '下個月': 'เดือนถัดไป', '星期日': 'วันอาทิตย์', '星期一': 'วันจันทร์', '星期二': 'วันอังคาร', '星期三': 'วันพุธ', '星期四': 'วันพฤหัสบดี', '星期五': 'วันศุกร์', '星期六': 'วันเสาร์', '總計': 'รวม', '平均': 'เฉลี่ย', '累計': 'สะสม', '歷史累計收入': 'รายได้สะสมย้อนหลัง', '系統時間': 'เวลาระบบ', '載入圖表失敗，請稍後再試': 'โหลดกราฟไม่สำเร็จ กรุณาลองอีกครั้ง'});
 // Targeted fixes for labels previously remaining in Chinese.
 Object.assign(maps.en, {'總金💰': 'Total💰', '總金': 'Total', '更新': 'Update', '更新記錄': 'Update record', '更新成功': 'Updated successfully', '更新失敗': 'Update failed', '修改/刪除': 'Edit / Delete', '月度工資日曆': 'Monthly Salary Calendar', '月度工資日曆 (最近)': 'Monthly Salary Calendar (Recent)', '(最近)': '(Recent)', '最近': 'Recent', '星期日': 'Sunday', '星期天': 'Sunday', '星期一': 'Monday', '星期二': 'Tuesday', '星期三': 'Wednesday', '星期四': 'Thursday', '星期五': 'Friday', '星期六': 'Saturday', '星期': 'Day', '每日薪資明細表': 'Daily Salary Details', '日期': 'Date', '工時': 'Hours', '當日薪資': 'Daily Pay', '備註': 'Notes', '本期出糧週期明細': 'Current Pay-period Details', '出糧週期': 'Pay Period', '週期開始': 'Period Start', '週期結束': 'Period End', '總工時': 'Total Hours', '總薪資': 'Total Pay', '本期': 'Current Period', '上期': 'Previous Period', '新增': 'Add', '儲存': 'Save', '取消': 'Cancel', '確定': 'Confirm', '選擇日期': 'Select Date', '日期範圍': 'Date Range', '匯出': 'Export', '下載': 'Download', '操作': 'Actions', '金額': 'Amount', '總計': 'Total', '工資': 'Salary', '薪資': 'Pay', '目前無資料': 'No data available', '沒有資料': 'No data'});
 Object.assign(maps.th, {'總金💰': 'ยอดรวม💰', '總金': 'ยอดรวม', '更新': 'อัปเดต', '更新記錄': 'อัปเดตรายการ', '更新成功': 'อัปเดตสำเร็จ', '更新失敗': 'อัปเดตไม่สำเร็จ', '修改/刪除': 'แก้ไข / ลบ', '月度工資日曆': 'ปฏิทินเงินเดือนรายเดือน', '月度工資日曆 (最近)': 'ปฏิทินเงินเดือนรายเดือน (ล่าสุด)', '(最近)': '(ล่าสุด)', '最近': 'ล่าสุด', '星期日': 'วันอาทิตย์', '星期天': 'วันอาทิตย์', '星期一': 'วันจันทร์', '星期二': 'วันอังคาร', '星期三': 'วันพุธ', '星期四': 'วันพฤหัสบดี', '星期五': 'วันศุกร์', '星期六': 'วันเสาร์', '星期': 'วัน', '每日薪資明細表': 'รายละเอียดค่าจ้างรายวัน', '日期': 'วันที่', '工時': 'ชั่วโมงทำงาน', '當日薪資': 'ค่าจ้างรายวัน', '備註': 'หมายเหตุ', '本期出糧週期明細': 'รายละเอียดงวดจ่ายเงินปัจจุบัน', '出糧週期': 'งวดจ่ายเงิน', '週期開始': 'เริ่มงวด', '週期結束': 'สิ้นสุดงวด', '總工時': 'ชั่วโมงรวม', '總薪資': 'ค่าจ้างรวม', '本期': 'งวดปัจจุบัน', '上期': 'งวดก่อนหน้า', '新增': 'เพิ่ม', '儲存': 'บันทึก', '取消': 'ยกเลิก', '確定': 'ยืนยัน', '選擇日期': 'เลือกวันที่', '日期範圍': 'ช่วงวันที่', '匯出': 'ส่งออก', '下載': 'ดาวน์โหลด', '操作': 'การดำเนินการ', '金額': 'จำนวนเงิน', '總計': 'รวม', '工資': 'ค่าจ้าง', '薪資': 'ค่าจ้าง', '目前無資料': 'ไม่มีข้อมูล', '沒有資料': 'ไม่มีข้อมูล'});
 Object.assign(maps.en, {'📅 同步返工日去日曆 App（只顯示返工日）': '📅 Sync work days to calendar app (work days only)'});
 Object.assign(maps.th, {'📅 同步返工日去日曆 App（只顯示返工日）': '📅 ซิงก์วันทำงานไปยังแอปปฏิทิน (เฉพาะวันทำงาน)'});
 Object.assign(maps.en, {'⏰ 新增特別返工時間':'⏰ Add special work time','新增特別返工時間':'Add special work time','特別返工開始':'Special work start','特別返工結束':'Special work end','移除特別返工時間':'Remove special work time','鬧鐘提早2小時':'Alarm 2 hours before','特別返工時間不正確，請填開始同結束時間':'Special work time is invalid; enter start and end times'});
 Object.assign(maps.th, {'⏰ 新增特別返工時間':'⏰ เพิ่มเวลาทำงานพิเศษ','新增特別返工時間':'เพิ่มเวลาทำงานพิเศษ','特別返工開始':'เริ่มงานพิเศษ','特別返工結束':'เลิกงานพิเศษ','移除特別返工時間':'ลบเวลาทำงานพิเศษ','鬧鐘提早2小時':'เตือนก่อน 2 ชั่วโมง','特別返工時間不正確，請填開始同結束時間':'เวลาทำงานพิเศษไม่ถูกต้อง กรุณากรอกเวลาเริ่มและเวลาเลิก'});
 let lang='zh-Hant';
 try { const r=await fetch('/get_language',{credentials:'same-origin',cache:'no-store'}); if(r.ok){const d=await r.json();lang=d.language||lang;} } catch(e) { console.warn('Cannot read shared language setting',e); }
 document.documentElement.lang=lang==='en'?'en':lang==='th'?'th':'zh-Hant';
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
   // Job edit/delete record selector label.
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
  '📊 本期出糧週期明細':'📊 Current Pay-period Details','📅 工作日數':'📅 Work Days','⏱️ 總工時':'⏱️ Total Hours'
 };
 const extraTh = {
  '總工時':'ชั่วโมงรวม','小時':'ชั่วโมง','工作日數':'วันทำงาน','天':'วัน',
  '週一':'จันทร์','週二':'อังคาร','週三':'พุธ','週四':'พฤหัสบดี','週五':'ศุกร์','週六':'เสาร์','週日':'อาทิตย์',
  '星期一':'วันจันทร์','星期二':'วันอังคาร','星期三':'วันพุธ','星期四':'วันพฤหัสบดี','星期五':'วันศุกร์','星期六':'วันเสาร์','星期日':'วันอาทิตย์',
  '更新':'อัปเดต','修改/刪除':'แก้ไข / ลบ','最近':'ล่าสุด','本期出糧週期明細':'รายละเอียดงวดจ่ายเงินปัจจุบัน',
  '📊 本期出糧週期明細':'📊 รายละเอียดงวดจ่ายเงินปัจจุบัน','📅 工作日數':'📅 วันทำงาน','⏱️ 總工時':'⏱️ ชั่วโมงรวม'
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
  // Built-in synthesized click sound at full volume: no external MP3/WAV file required.
  let audioContext=null;
  function play(){
    try {
      const AudioCtx=window.AudioContext||window.webkitAudioContext;
      if(!AudioCtx) return;
      if(!audioContext) audioContext=new AudioCtx();
      if(audioContext.state==='suspended') audioContext.resume();
      const now=audioContext.currentTime;
      const osc=audioContext.createOscillator();
      const gain=audioContext.createGain();
      osc.type='sine';
      osc.frequency.setValueAtTime(1050,now);
      osc.frequency.exponentialRampToValueAtTime(720,now+0.045);
      gain.gain.setValueAtTime(0.0001,now);
      gain.gain.exponentialRampToValueAtTime(0.16,now+0.006);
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
<style id="jobCustomDatePickerStyles">
#jobDatePickerPopup{position:fixed;z-index:20000;width:270px;padding:12px;border-radius:14px;
 background:var(--card-bg,rgba(255,255,255,.98));color:var(--text-color,#222);
 border:1px solid rgba(120,160,130,.45);box-shadow:0 12px 32px rgba(0,0,0,.28);
 font:14px system-ui,-apple-system,"Segoe UI",sans-serif;box-sizing:border-box}
#jobDatePickerPopup *{box-sizing:border-box}
#jobDatePickerPopup .dp-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px}
#jobDatePickerPopup .dp-title{font-weight:700;flex:1;text-align:center}
#jobDatePickerPopup button{border:0;border-radius:8px;cursor:pointer;color:inherit;background:rgba(120,180,130,.18)}
#jobDatePickerPopup .dp-nav{width:34px;height:32px;font-size:19px}
#jobDatePickerPopup .dp-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:3px;text-align:center}
#jobDatePickerPopup .dp-week{font-size:12px;font-weight:700;opacity:.7;padding:5px 0}
#jobDatePickerPopup .dp-day{height:31px;font-size:13px;background:transparent}
#jobDatePickerPopup .dp-day:hover{background:rgba(76,175,80,.2)}
#jobDatePickerPopup .dp-day.dp-selected{background:#1976d2;color:#fff;font-weight:700}
#jobDatePickerPopup .dp-day.dp-today{outline:1px solid #4caf50}
#jobDatePickerPopup .dp-foot{display:flex;justify-content:space-between;margin-top:9px}
#jobDatePickerPopup .dp-foot button{padding:6px 10px;font-size:12px}
#jobDatePickerPopup.job-datepicker-cyberpunk{background:#17231f!important;color:#e8f1eb!important;border:1px solid rgba(129,199,132,.6)!important;box-shadow:0 12px 34px rgba(0,0,0,.65)!important}
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-title,
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-week,
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-day{color:#e8f1eb!important}
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-nav,
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-foot button{color:#a5e6ad!important;background:rgba(76,175,80,.18)!important}
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-day:hover{background:rgba(129,199,132,.25)!important}
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-day.dp-selected{background:#2e7d32!important;color:#fff!important}
#jobDatePickerPopup.job-datepicker-cyberpunk .dp-day.dp-today{outline-color:#81c784!important}
.job-date-trigger{display:inline-flex!important;align-items:center!important;justify-content:space-between!important;gap:8px;
 min-height:30px;padding:5px 9px!important;border:1px solid #b8c9bd!important;border-radius:6px!important;
 background:#ffffff!important;color:#26352b!important;font:13px system-ui,-apple-system,"Segoe UI",sans-serif!important;
 cursor:pointer;white-space:nowrap}
.job-date-trigger .dp-calendar-icon{font-size:15px;line-height:1}
.job-date-trigger.job-datepicker-cyberpunk{background:#17231f!important;color:#e8f1eb!important;border-color:#81c784!important}

/* Job date picker: Cyberpunk palette */
body.theme-cyberpunk #jobDatePickerPopup {
    background: #17231f !important;
    color: #e8f1eb !important;
    border: 1px solid rgba(129, 199, 132, .55) !important;
    box-shadow: 0 12px 34px rgba(0, 0, 0, .62), 0 0 12px rgba(76, 175, 80, .12) !important;
}
body.theme-cyberpunk #jobDatePickerPopup .dp-title,
body.theme-cyberpunk #jobDatePickerPopup .dp-week,
body.theme-cyberpunk #jobDatePickerPopup .dp-day {
    color: #e8f1eb !important;
}
body.theme-cyberpunk #jobDatePickerPopup .dp-nav,
body.theme-cyberpunk #jobDatePickerPopup .dp-foot button {
    color: #a5e6ad !important;
    background: rgba(76, 175, 80, .16) !important;
}
body.theme-cyberpunk #jobDatePickerPopup .dp-day:hover,
body.theme-cyberpunk #jobDatePickerPopup .dp-nav:hover,
body.theme-cyberpunk #jobDatePickerPopup .dp-foot button:hover {
    background: rgba(129, 199, 132, .24) !important;
}
body.theme-cyberpunk #jobDatePickerPopup .dp-day.dp-selected {
    background: #2e7d32 !important;
    color: #ffffff !important;
}
body.theme-cyberpunk #jobDatePickerPopup .dp-day.dp-today {
    outline-color: #81c784 !important;
}

</style>
<script id="jobCustomDatePickerScript">
(function(){
 function initJobDatePicker(){
  if(window.__jobCustomDatePickerReady)return;
  window.__jobCustomDatePickerReady=true;
  const popup=document.createElement('div');popup.id='jobDatePickerPopup';popup.className='job-datepicker-cyberpunk';popup.hidden=true;
  popup.setAttribute('role','dialog');popup.setAttribute('aria-label','選擇日期');
  document.body.appendChild(popup);
  // Prevent navigation clicks from reaching the outside-click closer.
  // render() replaces popup.innerHTML and detaches the clicked arrow.
  popup.addEventListener('click',e=>e.stopPropagation());
  let activeInput=null,viewYear=0,viewMonth=0;
  const weekdays=['日','一','二','三','四','五','六'];
  const pad=n=>String(n).padStart(2,'0');
  const iso=(y,m,d)=>`${y}-${pad(m+1)}-${pad(d)}`;
  function parseISO(v){const m=/^(\\d{4})-(\\d{2})-(\\d{2})$/.exec(v||'');return m?{y:+m[1],m:+m[2]-1,d:+m[3]}:null;}
  function today(){const d=new Date();return {y:d.getFullYear(),m:d.getMonth(),d:d.getDate()};}
  function format(v){const d=parseISO(v);return d?`${pad(d.d)}/${pad(d.m+1)}/${d.y}`:'選擇日期';}
  function close(){popup.hidden=true;activeInput=null;}
  function render(){
   const selected=parseISO(activeInput.value),first=new Date(viewYear,viewMonth,1).getDay(),days=new Date(viewYear,viewMonth+1,0).getDate();
   popup.innerHTML='';
   const head=document.createElement('div');head.className='dp-head';
   const prev=document.createElement('button');prev.type='button';prev.className='dp-nav';prev.textContent='‹';prev.setAttribute('aria-label','上一個月');
   prev.addEventListener('click',()=>{viewMonth--;if(viewMonth<0){viewMonth=11;viewYear--;}render();});
   const title=document.createElement('div');title.className='dp-title';title.textContent=new Date(viewYear,viewMonth,1).toLocaleDateString('en',{month:'long',year:'numeric'});
   const next=document.createElement('button');next.type='button';next.className='dp-nav';next.textContent='›';next.setAttribute('aria-label','下一個月');
   next.addEventListener('click',()=>{viewMonth++;if(viewMonth>11){viewMonth=0;viewYear++;}render();});
   head.append(prev,title,next);popup.append(head);
   const grid=document.createElement('div');grid.className='dp-grid';
   weekdays.forEach(w=>{const el=document.createElement('div');el.className='dp-week';el.textContent=w;grid.append(el);});
   for(let i=0;i<first;i++){const blank=document.createElement('span');grid.append(blank);}
   for(let d=1;d<=days;d++){
    const b=document.createElement('button');b.type='button';b.className='dp-day';b.textContent=d;
    if(selected&&selected.y===viewYear&&selected.m===viewMonth&&selected.d===d)b.classList.add('dp-selected');
    const t=today();if(t.y===viewYear&&t.m===viewMonth&&t.d===d)b.classList.add('dp-today');
    b.addEventListener('click',()=>{activeInput.value=iso(viewYear,viewMonth,d);activeInput.dispatchEvent(new Event('input',{bubbles:true}));activeInput.dispatchEvent(new Event('change',{bubbles:true}));const tr=activeInput._jobDateTrigger;if(tr)tr.querySelector('.dp-date-label').textContent=format(activeInput.value);close();});
    grid.append(b);
   }
   popup.append(grid);
   const foot=document.createElement('div');foot.className='dp-foot';
   const clear=document.createElement('button');clear.type='button';clear.textContent='清除';clear.addEventListener('click',()=>{activeInput.value='';activeInput.dispatchEvent(new Event('change',{bubbles:true}));const tr=activeInput._jobDateTrigger;if(tr)tr.querySelector('.dp-date-label').textContent='選擇日期';close();});
   const now=document.createElement('button');now.type='button';now.textContent='今天';now.addEventListener('click',()=>{const t=today();activeInput.value=iso(t.y,t.m,t.d);activeInput.dispatchEvent(new Event('input',{bubbles:true}));activeInput.dispatchEvent(new Event('change',{bubbles:true}));const tr=activeInput._jobDateTrigger;if(tr)tr.querySelector('.dp-date-label').textContent=format(activeInput.value);close();});
   foot.append(clear,now);popup.append(foot);
  }
  function open(input,trigger){
   activeInput=input;const d=parseISO(input.value)||today();viewYear=d.y;viewMonth=d.m;render();popup.hidden=false;
   const r=trigger.getBoundingClientRect(),w=270,h=popup.offsetHeight||300;
   popup.style.left=Math.max(8,Math.min(r.left,window.innerWidth-w-8))+'px';
   popup.style.top=(r.bottom+h+8>window.innerHeight?Math.max(8,r.top-h-8):r.bottom+6)+'px';
  }
  document.querySelectorAll('input[type="date"]').forEach(input=>{
   if(input.dataset.jobPickerBound==='1')return;
   input.dataset.jobPickerBound='1';
   const trigger=document.createElement('button');trigger.type='button';trigger.className='job-date-trigger job-datepicker-cyberpunk';
   const label=document.createElement('span');label.className='dp-date-label';label.textContent=format(input.value);
   const icon=document.createElement('span');icon.className='dp-calendar-icon';icon.textContent='📅';
   trigger.append(label,icon);input._jobDateTrigger=trigger;input.dataset.requiredDate=input.required?'1':'0';
   input.type='hidden';input.required=false;input.insertAdjacentElement('afterend',trigger);
   trigger.addEventListener('click',()=>open(input,trigger));
  });
  document.addEventListener('click',e=>{if(!popup.hidden&&!popup.contains(e.target)&&!e.target.closest('.job-date-trigger'))close();});
  document.addEventListener('keydown',e=>{if(e.key==='Escape')close();});
  document.querySelectorAll('form').forEach(form=>form.addEventListener('submit',e=>{
   const empty=[...form.querySelectorAll('input[type="hidden"]')].filter(i=>i._jobDateTrigger&&i.dataset.requiredDate==='1'&&!i.value);
   if(empty.length){e.preventDefault();empty[0]._jobDateTrigger.click();}
  }));
  window.addEventListener('resize',close);window.addEventListener('scroll',close,true);
 }
 if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',initJobDatePicker,{once:true});
 else initJobDatePicker();
})();
</script>

</body>
</html>
"""

@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    if isinstance(exc, HTTPException):
        status = exc.code or 500
        messages = {
            400: '請求不正確。', 401: '需要登入。', 403: '請求被拒絕。',
            404: '找不到頁面。', 405: '不支援呢個請求方法。',
            413: '請求內容太大。', 429: '請求太頻密，請稍後再試。',
        }
        resp = _plain_error(messages.get(status, '請求無法完成。'), status)
        allow = exc.get_response().headers.get('Allow')
        if allow:
            resp.headers['Allow'] = allow
        return resp
    import traceback
    traceback.print_exc()
    return _plain_error(f'{WORK_TITLE or "散工"} 發生程式錯誤，請稍後再試。', 500)


@app.route("/get_language", methods=["GET"])
def get_language():
    cfg, _present = _read_config()
    lang = cfg.get("language", "zh-Hant") if cfg else "zh-Hant"
    if lang not in ("zh-Hant", "en", "th"):
        lang = "zh-Hant"
    from flask import jsonify
    return jsonify({"language": lang})


@app.route("/", methods=["GET"])
def index():
    data = load_data()
    mode = request.args.get("mode", "add")
    if mode not in ("add", "copy", "edit"):
        mode = "add"
    flash_error = session.pop("flash_error", None)
    session.pop("flash_success", None)

    start, end, records_dict, total_h, total_t, work_days = filter_period_records(data)
    previous_start, previous_end, previous_records_dict, previous_total_h, previous_total_t, previous_work_days = filter_period_records(data, "previous")

    indexed_data = [{"original_idx": i, "data": r} for i, r in enumerate(data)]
    sorted_indexed_data = sorted(indexed_data, key=lambda x: str(x["data"].get("date", "")), reverse=True)

    selected_date = request.args.get("selected_date", "").strip()
    if _strict_date(selected_date) is None:
        selected_date = ""
    selected_edit_idx = request.args.get("edit_idx", type=int)
    if selected_edit_idx is None and selected_date:
        selected_edit_idx = next((i for i, item in enumerate(data) if item.get("date") == selected_date), None)
    if selected_edit_idx is None and sorted_indexed_data:
        selected_edit_idx = sorted_indexed_data[0]["original_idx"]

    edit_item = data[selected_edit_idx] if (selected_edit_idx is not None and 0 <= selected_edit_idx < len(data)) else None

    months = {}
    for record_index, r in enumerate(data):
        try:
            d = datetime.strptime(str(r.get("date", "")), "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        h, t = calc_record(r)
        key = d.strftime("%Y-%m")
        months.setdefault(key, {"days": {}, "hours": 0, "total_pay": 0})
        day_info = months[key]["days"].get(d.day)
        if day_info is None:
            months[key]["days"][d.day] = {"pay": int(t), "note": str(r.get("note", "")).lower().strip(), "hours": h, "index": record_index}
        else:
            day_info["pay"] += int(t)
            day_info["hours"] = _clean_number(round(day_info["hours"] + h, 6))
        months[key]["hours"] += h

    all_calendar_months = {}
    sorted_months_keys = sorted(months.keys(), reverse=True)
    for m in sorted_months_keys:
        y, mo = map(int, m.split("-"))
        total_m = sum(info["pay"] for info in months[m]["days"].values())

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

        all_calendar_months[m] = {
            "hours": _clean_number(round(months[m]["hours"], 6)),
            "total_pay": total_m,
            "days": months[m]["days"],
            "cal": cal
        }

    recent_calendar_months = {}
    older_calendar_months = {}
    for i, m in enumerate(sorted_months_keys):
        if i < 2:
            recent_calendar_months[m] = all_calendar_months[m]
        else:
            older_calendar_months[m] = all_calendar_months[m]

    table_data = []
    curr = start
    while curr <= end:
        h, t, note = records_dict.get(curr, (0, 0, ""))
        if h > 0 and t > 0:
            table_data.append({
                "date": curr.strftime("%m/%d"),
                "weekday": WEEKDAY_CN[curr.weekday()],
                "hours": _clean_number(round(h, 6)),
                "pay": f"$ {int(t)}",
                "note": "🟢 Paid" if note.lower().strip() == "paid" else ("" if note.lower().strip() in ("null", "none") else note)
            })
        curr += timedelta(days=1)

    total_sum = sum(calc_record(r)[1] for r in data)

    today_date = date.today()

    return render_template_string(
        HTML_TEMPLATE,
        data=data,
        mode=mode,
        today_str=str(today_date),
        selected_date=selected_date,
        start=start,
        end=end,
        total_h=total_h,
        total_t=total_t,
        work_days=work_days,
        previous_start=previous_start,
        previous_end=previous_end,
        previous_total_h=previous_total_h,
        previous_total_t=previous_total_t,
        previous_work_days=previous_work_days,
        sorted_indexed_data=[(item["original_idx"], item["data"]) for item in sorted_indexed_data],
        selected_edit_idx=selected_edit_idx,
        edit_item=edit_item,
        recent_calendar_months=recent_calendar_months,
        older_calendar_months=older_calendar_months,
        current_ym=today_date.strftime("%Y-%m"),
        current_day=today_date.day,
        table_data=table_data,
        total_sum=total_sum,
        flash_error=flash_error,
        work_title=WORK_TITLE
    )

@app.route("/add", methods=["POST"])
def add_record():
    dt, hours, rate, note, error = _validate_record_fields(request.form)
    if error:
        return _plain_error(error, 400)
    special, special_error = (None, False) if note == 'Off' else resolve_special_work_time(request.form)
    if special_error:
        return _plain_error('特別返工時間不正確，請填開始同結束時間（HH:MM，開始不可等於結束）。', 400)
    with _data_lock():
        data = load_data()
        if any(item.get("date") == dt for item in data):
            return _plain_error(f'新增失敗：日期 {dt} 已經存在，不能重複新增相同日子的記錄！', 400)
        record = {"date": dt, "hours": hours, "rate": rate, "note": note}
        if special:
            record["special_work_time"] = special
        data.append(record)
        data.sort(key=lambda x: str(x.get("date", "")))
        save_data(data)
    return redirect(url_for("index", mode="add", selected_date=dt))


@app.route("/copy", methods=["POST"])
def copy_record():
    source_date = request.form.get("source_date", "").strip()
    target_start = request.form.get("target_start", "").strip()
    target_end = request.form.get("target_end", "").strip() or target_start
    if _stored_date(source_date) is None:
        return _plain_error('複製原有日期不正確。', 400)
    start_d = _strict_date(target_start)
    end_d = _strict_date(target_end)
    if start_d is None or end_d is None or end_d < start_d:
        return _plain_error('請選擇有效的複製日期範圍（結束日期不可早於開始日期）。', 400)
    if (end_d - start_d).days + 1 > 366:
        return _plain_error('批量複製最多 366 日。', 400)
    with _data_lock():
        data = load_data()
        source = next((item for item in data if item.get("date") == source_date), None)
        if not source:
            return _plain_error('找不到要複製的原有日期記錄！', 400)
        # Lenient: preserve legacy source values exactly (decimal/30h
        # hours, decimal rate, empty or long note, extra keys). An Off
        # record keeps its stored hours/rate; calc still counts it 0.
        source = _salvage_record(source)
        if source is None:
            return _plain_error('原有記錄格式無效，無法複製。', 400)
        special, special_error = resolve_special_work_time(
            request.form, existing=source, preserve_existing=True)
        if special_error:
            action = str(request.form.get("special_work_action", "")).strip().lower()
            if action in ("", "preserve"):
                # Invalid legacy special time: copy the record without
                # it rather than failing the whole copy.
                special = None
            else:
                return _plain_error('特別返工時間不正確，請填開始同結束時間（HH:MM，開始不可等於結束）。', 400)
        additions = []
        day = start_d
        while day <= end_d:
            target_date = day.isoformat()
            copied = dict(source)
            copied["date"] = target_date
            copied.pop("special_work_time", None)
            copied.pop("special_work_start", None)
            copied.pop("special_work_end", None)
            if special:
                copied["special_work_time"] = dict(special)
            additions.append(copied)
            day += timedelta(days=1)
        target_dates = {item["date"] for item in additions}
        data = [item for item in data if item.get("date") not in target_dates]
        data.extend(additions)
        data.sort(key=lambda item: str(item.get("date", "")))
        save_data(data)
    return redirect(url_for("index", mode="copy", selected_date=source_date,
                            target_start=target_start,
                            target_end=request.form.get("target_end", "").strip()))


@app.route("/update", methods=["POST"])
def update_record():
    idx = _strict_int(request.form.get("idx"), 0, 1000000)
    action = request.form.get("action", "")
    original_date = request.form.get("original_date", "").strip()
    if idx is None or action not in ("update", "delete") or _stored_date(original_date) is None:
        return _plain_error('記錄參數不正確。', 400)
    if action == "delete" and request.form.get("confirm_delete") != "1":
        return _plain_error('刪除需要明確確認。', 400)
    with _data_lock():
        data = load_data()
        if idx >= len(data) or data[idx].get("date") != original_date:
            return _plain_error('記錄已經變更，請重新整理頁面再試。', 400)
        if action == "delete":
            data.pop(idx)
            save_data(data)
            return redirect(url_for("index", mode="edit", selected_date=original_date))
        original = _salvage_record(data[idx]) or {}
        dt, hours, rate, note, error = _validate_record_fields(
            request.form,
            max_hours=max(24, original.get("hours", 0)),
            max_rate=max(10000, original.get("rate", 0)),
            allow_legacy_date=original_date)
        if error:
            return _plain_error(error, 400)
        if note == 'Off':
            special, special_error = None, False
        elif "special_work_action" not in request.form:
            # No special-time field submitted at all: keep the original.
            special, special_error = special_work_time_from_record(original), False
        else:
            special, special_error = resolve_special_work_time(request.form)
        if special_error:
            return _plain_error('特別返工時間不正確，請填開始同結束時間（HH:MM，開始不可等於結束）。', 400)
        if dt != original_date and any(i != idx and item.get("date") == dt for i, item in enumerate(data)):
            return _plain_error(f'修改失敗：日期 {dt} 已經存在，不能重複。', 400)
        # Preserve any legacy extra keys; special time follows the form.
        record = dict(original)
        record.update({"date": dt, "hours": hours, "rate": rate, "note": note})
        record.pop("special_work_time", None)
        record.pop("special_work_start", None)
        record.pop("special_work_end", None)
        if special:
            record["special_work_time"] = special
        data[idx] = record
        data.sort(key=lambda x: str(x.get("date", "")))
        save_data(data)
        new_idx = next((i for i, item in enumerate(data) if item.get("date") == dt), idx)
    return redirect(url_for("index", mode="edit", edit_idx=new_idx, selected_date=dt))


def _export_rate_limited():
    now = time.monotonic()
    window = 15 * 60
    key = request.remote_addr or 'unknown'
    with _EXPORT_LOCK:
        while _EXPORT_GLOBAL_TIMES and _EXPORT_GLOBAL_TIMES[0] <= now - window:
            _EXPORT_GLOBAL_TIMES.popleft()
        times = _EXPORT_TIMES[key]
        while times and times[0] <= now - window:
            times.popleft()
        if len(times) >= 10 or len(_EXPORT_GLOBAL_TIMES) >= 30:
            return True
        times.append(now)
        _EXPORT_GLOBAL_TIMES.append(now)
        return False


def _export_quota_exceeded():
    try:
        entries = [entry for entry in os.scandir(PAID_REPORT_DIR) if entry.is_file(follow_symlinks=False)]
    except FileNotFoundError:
        return False
    if len(entries) >= 200:
        return True
    total = 0
    for entry in entries:
        try:
            total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        if total >= 200 * 1024 * 1024:
            return True
    return False


def archive_export(content, filename):
    _ensure_private_dir(PAID_REPORT_DIR)
    stem, ext = os.path.splitext(filename)
    candidate = filename
    while True:
        path = os.path.join(PAID_REPORT_DIR, candidate)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            candidate = f"{stem}_{datetime.now():%Y%m%d_%H%M%S_%f}{ext}"
            continue
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        return path


@app.route("/download/<file_type>", methods=["POST"])
def download(file_type):
    if file_type not in ("excel", "pdf", "jpg"):
        return _plain_error('找不到頁面。', 404)
    period = request.form.get("period", "current")
    if period not in ("current", "previous"):
        return _plain_error('匯出時期不正確。', 400)
    if _export_rate_limited():
        return _plain_error('匯出太頻密，請稍後再試。', 429)
    if _export_quota_exceeded():
        return _plain_error('匯出檔案已達上限，請先清理舊匯出檔案。', 507)
    data = load_data()
    start_dl, end_dl, _, _, _, _ = filter_period_records(data, period)
    if file_type == "excel":
        file_obj = generate_excel(data, period)
        archive_export(file_obj.getvalue(), f"{WORK_ID}_pay_{start_dl}_{end_dl}.xlsx")
    elif file_type == "pdf":
        file_obj = generate_pdf(data, period)
        archive_export(file_obj.getvalue(), f"{WORK_ID}_salary_{start_dl}_{end_dl}.pdf")
    else:
        file_obj = generate_jpg(data, period)
        archive_export(file_obj.getvalue(), f"{WORK_ID}_pay_{start_dl}_{end_dl}.jpg")
    return redirect(url_for("index", exported=file_type))


if __name__ == "__main__":
    # SALARY_HOST defaults to 0.0.0.0 (LAN reachable, same as the portal);
    # set SALARY_HOST=127.0.0.1 to restrict to this machine / a reverse proxy.
    app.run(host=os.environ.get("SALARY_HOST", "0.0.0.0"), port=8504,
            debug=False, use_reloader=False)
