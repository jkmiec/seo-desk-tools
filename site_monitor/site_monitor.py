#!/usr/bin/env python3
"""Weekly 404 / broken-link / schema monitor for the configured sites. Read-only GETs, polite. Silent unless something breaks.

  python3 site_monitor.py                         # all configured sites
  python3 site_monitor.py --sites example --max-pages 50 --wake-on-any
Schedule: weekly, Mondays 6:30 AM local (before the 7 AM GSC pull and the 8 AM report).

Per site: robots.txt -> sitemap(s) (sitemap indexes followed) -> every sitemap URL fetched (<= --max-pages, default 400):
  page_status   sitemap URL not HTTP 200
  broken_link   internal <a href> / <img src> / stylesheet target returning 4xx/5xx or no response (each target checked
                once per site, <= --max-links, default 1500); listed with the first page that links it
  schema        <script type=application/ld+json> that does not parse, or lacks schema.org @context / @type
  sitemap       sitemap missing / unparsable / empty
HTTP 429 and network errors are retried twice with back-off; a 429 that persists is then counted in info.rate_limited — never reported as broken.
A site with a "health_script" in sites.json additionally runs that script (--no-alert --json); its problems are merged as type extra_health.
Writes out/<date>/report.json + report.md. Exit 10 (wake) only when a problem appears that was not in the last run
(state/known.json) — or any problem with --wake-on-any; 0 otherwise (persisting problems stay listed in the report);
2 if no site could be checked. Fixed problems are listed as "resolved".
"""
from __future__ import annotations
import argparse, concurrent.futures as cf, json, re, subprocess, sys, xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
import seo_common as C  # noqa: E402

HERE = Path(__file__).resolve().parent
import time
# Optional per-site extra health script: set "health_script": "/path/to/script.py" on a site in sites.json.
# It is run as `script --no-alert --json` and must print a JSON object with a "problems" list.


class P(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.refs = set(); self.ld = []; self._ld = None
    def handle_starttag(self, t, a):
        d = {k: v or "" for k, v in a}
        if t == "a" and d.get("href"): self.refs.add(d["href"])
        if t == "img" and d.get("src"): self.refs.add(d["src"])
        if t == "link" and "stylesheet" in d.get("rel", "") and d.get("href"): self.refs.add(d["href"])
        if t == "script" and d.get("type", "").lower() == "application/ld+json": self._ld = []
    def handle_endtag(self, t):
        if t == "script" and self._ld is not None: self.ld.append("".join(self._ld)); self._ld = None
    def handle_data(self, x):
        if self._ld is not None: self._ld.append(x)


def sitemap_urls(url, depth=0):
    for i in range(4):  # retry network blips (HTTP 0) and 429 with back-off; a sitemap blip must not look like a dead site
        st, _, body, _ = C.http_get(url, timeout=25)
        if st not in (0, 429, 500, 502, 503): break
        time.sleep(3 * (i + 1))
    if st != 200: raise RuntimeError(f"{url} HTTP {st}")
    root = ET.fromstring(body); locs = [e.text.strip() for e in root.iter() if e.tag.endswith("loc") and e.text]
    if root.tag.endswith("sitemapindex") and depth < 2:
        out = []
        for l in locs: out += sitemap_urls(l, depth + 1)
        return out
    return locs


def schema_errors(raw):
    try:
        d = json.loads(raw)
    except json.JSONDecodeError as e:
        return [f"JSON-LD does not parse ({e.msg})"]
    errs = []
    for r in d if isinstance(d, list) else [d]:
        if not isinstance(r, dict): errs.append("JSON-LD root not an object"); continue
        if "schema.org" not in str(r.get("@context", "")): errs.append("JSON-LD missing schema.org @context")
        nodes = r.get("@graph") if isinstance(r.get("@graph"), list) else [r]
        if any(isinstance(n, dict) and "@type" not in n for n in nodes): errs.append("JSON-LD node without @type")
    return errs


def check_site(s, a):
    base = s["base"]; host = urlparse(base).netloc.replace("www.", "")
    probs, info = [], {"pages": 0, "links_checked": 0}
    st, _, rb, _ = C.http_get(base + "/robots.txt")
    sms = re.findall(r"(?im)^sitemap:\s*(\S+)", rb.decode("utf-8", "replace")) if st == 200 else []
    try:
        urls = []
        for sm in sms or [base + "/sitemap.xml"]: urls += sitemap_urls(sm)
    except Exception as e:
        return [{"type": "sitemap", "url": base, "detail": str(e)[:200]}], info
    urls = list(dict.fromkeys(urls))[: a.max_pages]
    if not urls: return [{"type": "sitemap", "url": base, "detail": "sitemap has no URLs"}], info
    pacer = C.Pacer(a.gap)
    info["rate_limited"] = 0
    def get(u, **kw):
        for i in range(3):  # back off on 429 (Shopify rate limits bursts)
            pacer.wait(); r = C.http_get(u, **kw)
            if r[0] not in (0, 429): return r
            time.sleep((5 if r[0] == 429 else 3) * (i + 1))  # 429 = rate limit, 0 = network blip: retry
        return r
    def fetch(u):
        return u, get(u, timeout=25)
    targets = {}
    with cf.ThreadPoolExecutor(3) as ex:
        for u, (st, ct, body, _) in ex.map(fetch, urls):
            info["pages"] += 1
            if st == 429: info["rate_limited"] += 1; continue
            if st != 200:
                probs.append({"type": "page_status", "url": u, "detail": f"HTTP {st}"}); continue
            if "html" not in ct: continue
            p = P(); p.feed(body.decode("utf-8", "replace"))
            for raw in p.ld:
                for e in schema_errors(raw): probs.append({"type": "schema", "url": u, "detail": e})
            for r in p.refs:
                if r.startswith(("mailto:", "tel:", "javascript:", "#", "data:")): continue
                t = urldefrag(urljoin(u, r))[0]
                if urlparse(t).netloc.replace("www.", "") == host and t not in urls: targets.setdefault(t, u)
    tlist = list(targets.items())[: a.max_links]
    def head(item):
        t, src = item; st, _, _, _ = get(t, timeout=20, max_bytes=1, headers={"Accept-Encoding": "identity"}); return t, src, st
    with cf.ThreadPoolExecutor(3) as ex:
        for t, src, st in ex.map(head, tlist):
            info["links_checked"] += 1
            if st == 429: info["rate_limited"] += 1; continue
            if st == 0 or st >= 400: probs.append({"type": "broken_link", "url": t, "detail": f"HTTP {st or 'no response'} (linked from {src})"})
    info["sitemap_urls"] = len(urls); info["link_targets"] = len(targets)
    if s.get("health_script") and Path(s["health_script"]).exists():
        LL_HEALTH = s["health_script"]
        r = subprocess.run([sys.executable, LL_HEALTH, "--no-alert", "--json"], capture_output=True, text=True, timeout=600)
        try:
            rep = json.loads(r.stdout[r.stdout.index("{"):])
            for pr in rep.get("problems", []): probs.append({"type": "extra_health", "url": base, "detail": str(pr)[:300]})
            info["extra_health_rc"] = r.returncode
        except Exception:
            info["extra_health_rc"] = r.returncode
            if r.returncode not in (0, 1): probs.append({"type": "extra_health", "url": base, "detail": f"health_script could not run (rc {r.returncode})"})
    return probs, info


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sites", default=",".join(s["key"] for s in C.SITES)); ap.add_argument("--max-pages", type=int, default=400)
    ap.add_argument("--max-links", type=int, default=1500); ap.add_argument("--gap", type=float, default=0.3)
    ap.add_argument("--wake-on-any", action="store_true"); ap.add_argument("--out"); ap.add_argument("--state", default=str(HERE / "state" / "known.json"))
    a = ap.parse_args()
    rep = {"generated": C.stamp(), "sites": {}}; allp = []
    for s in [x for x in C.SITES if x["key"] in a.sites.split(",")]:
        try:
            probs, info = check_site(s, a)
        except Exception as e:
            probs, info = [{"type": "error", "url": s["base"], "detail": str(e)[:200]}], {}
        rep["sites"][s["key"]] = {"base": s["base"], "info": info, "problems": probs}
        allp += [f"{s['key']}|{p['type']}|{p['url']}|{re.sub(r' [(]linked from .*', '', p['detail'])}" for p in probs]
    if all(not v["info"] for v in rep["sites"].values()):
        print("ERROR: no site could be checked", file=sys.stderr); return C.EXIT_ERROR
    checked = set(rep["sites"])
    known_all = set(C.read_json(a.state, []) or [])
    other = {x for x in known_all if x.split("|", 1)[0] not in checked}  # sites not checked this run keep their state
    known = known_all - other
    new, resolved = sorted(set(allp) - known), sorted(known - set(allp))
    rep.update(new_problems=new, resolved=resolved, total_problems=len(allp))
    out = Path(a.out) if a.out else HERE / "out" / C.now_pt().strftime("%Y-%m-%d"); out.mkdir(parents=True, exist_ok=True)
    C.write_json(out / "report.json", rep)
    md = [f"# Site monitor — {rep['generated']} (PT)", "", "| site | sitemap URLs | links checked | problems |", "|---|---|---|---|"]
    md += [f"| {k} | {v['info'].get('sitemap_urls', '-')} | {v['info'].get('links_checked', '-')} | {len(v['problems'])} |" for k, v in rep["sites"].items()]
    md += ["", f"## New since last run ({len(new)})"] + [f"- {x}" for x in new] + ["", f"## Resolved ({len(resolved)})"] + [f"- {x}" for x in resolved]
    for k, v in rep["sites"].items():
        if v["problems"]: md += ["", f"## {k} — all problems"] + [f"- **{p['type']}** {p['url']}: {p['detail']}" for p in v["problems"]]
    (out / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    Path(a.state).parent.mkdir(parents=True, exist_ok=True); C.write_json(a.state, sorted(set(allp) | other))
    print(f"report: {out}/report.md  " + "  ".join(f"{k}: {v['info'].get('sitemap_urls', 0)} urls/{len(v['problems'])} problems" for k, v in rep["sites"].items()))
    wake = bool(new) or (a.wake_on_any and bool(allp))
    return C.finish(wake, f"{len(new)} new problems ({len(allp)} total, {len(resolved)} resolved)")


if __name__ == "__main__":
    sys.exit(main())
