"""Shared helpers for SEO & AEO Desk script tools. Stdlib only (GSC helpers lazily import google libs).

Exit-code contract for every tool:  0 = silent (nothing needs AI),  10 = wake (AI should look),  2 = could not run.
Secrets: read from files only, never printed.
"""
from __future__ import annotations
import hashlib, json, os, sys, time, urllib.request, urllib.error, gzip
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("SEO_TZ", "America/Los_Angeles"))
PT = TZ  # kept as an alias; schedules and stamps use SEO_TZ
EXIT_SILENT, EXIT_WAKE, EXIT_ERROR = 0, 10, 2
TOOLS_DIR = Path(__file__).resolve().parents[1]
SEO_PY = os.environ.get("SEO_PY", sys.executable)   # interpreter that has google-api-python-client
UA = "Mozilla/5.0 (compatible; SEODeskTools/1.0)"

GSC_SA_CANDIDATES = [os.environ.get("GSC_SA_JSON", ""), str(TOOLS_DIR / ".secrets" / "gsc_service_account.json")]

# Sites come from sites.json (override the path with SEO_SITES_FILE). See sites.example.json.
_EXAMPLE_SITES = [
    {"key": "example", "name": "Example Site", "base": "https://example.com", "gsc": "sc-domain:example.com"},
]


def _load_sites():
    p = os.environ.get("SEO_SITES_FILE") or str(TOOLS_DIR / "sites.json")
    try:
        data = json.load(open(p, encoding="utf-8"))
        if isinstance(data, list) and data:
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return _EXAMPLE_SITES


SITES = _load_sites()


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write_json(path: str, obj) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


LAG_DAYS = 3


def week_windows(today, lag_days=LAG_DAYS):
    """GSC data typically lags ~2-3 days. L7 ends today-lag; P7 is the 7 days before that."""
    end = today - timedelta(days=int(lag_days))
    l7_start = end - timedelta(days=6)
    p7_end = l7_start - timedelta(days=1)
    p7_start = p7_end - timedelta(days=6)
    return {"end": str(end), "l7": (str(l7_start), str(end)), "p7": (str(p7_start), str(p7_end)), "lag_days": int(lag_days)}


def normalize_rows(rows, key_name):
    """Search Console rows -> [{key_name, clicks, impressions, ctr, position}]."""
    out = []
    for row in rows or []:
        if not row:
            continue
        keys = row.get("keys")
        key = row.get(key_name)
        if key is None and isinstance(keys, list) and keys:
            key = keys[0]
        if not key:
            continue
        clicks = float(row.get("clicks") or 0)
        impressions = float(row.get("impressions") or 0)
        ctr = row.get("ctr")
        if ctr is None and impressions:
            ctr = clicks / impressions
        out.append({key_name: key, "clicks": clicks, "impressions": impressions,
                    "ctr": float(ctr or 0), "position": float(row.get("position") or 0)})
    return out


def now_pt() -> datetime:
    return datetime.now(PT)


def stamp() -> str:
    return now_pt().isoformat(timespec="seconds")


def write_json(path, obj) -> None:
    atomic_write_json(str(path), obj)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def fingerprint(obj) -> str:
    return hash_text(json.dumps(obj, sort_keys=True, ensure_ascii=False))


def http_get(url, timeout=20, headers=None, max_bytes=8_000_000):
    """Return (status, content_type, bytes, final_url). Never raises for HTTP errors."""
    h = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(max_bytes)
            if r.headers.get("Content-Encoding") == "gzip" and len(body) < max_bytes:
                try:
                    body = gzip.decompress(body)
                except OSError:
                    pass
            return r.status, r.headers.get("Content-Type", ""), body, r.geturl()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else "", b"", url
    except Exception as e:  # network error
        return 0, "", str(e).encode()[:300], url


class Pacer:
    """Polite rate limiter: at most one call per `gap` seconds."""
    def __init__(self, gap: float):
        self.gap, self.last = gap, 0.0
    def wait(self):
        d = self.gap - (time.monotonic() - self.last)
        if d > 0:
            time.sleep(d)
        self.last = time.monotonic()


def gsc_sa_path():
    for p in GSC_SA_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    return None


def gsc_service():
    """Read-only Search Console client from the service-account file. Returns (service, sa_email) or raises."""
    p = gsc_sa_path()
    if not p:
        raise RuntimeError("no GSC service-account file found (set GSC_SA_JSON to a service-account key file)")
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_file(
        p, scopes=["https://www.googleapis.com/auth/webmasters.readonly"])
    email = json.load(open(p)).get("client_email")
    return build("searchconsole", "v1", credentials=creds, cache_discovery=False), email


def gsc_accessible_sites(service) -> dict:
    return {s["siteUrl"]: s.get("permissionLevel") for s in service.sites().list().execute().get("siteEntry", [])}


def finish(wake: bool, msg: str) -> int:
    print(("WAKE: " if wake else "SILENT: ") + msg)
    return EXIT_WAKE if wake else EXIT_SILENT
