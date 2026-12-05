#!/usr/bin/env python3
"""gsc_opportunities: Search Console cannibalization + low-CTR pages. Read-only. Mondays 7:05 AM PT.

  python3 gsc_opportunities.py [--sites a,b] [--today YYYY-MM-DD] [--out DIR] [--fixture DIR]

Windows: CUR = 28 days ending today-3 (GSC lag), PRIOR = the 28 days before. dataState=final. Per site (blocked sites are listed, not woken):
 (a) cannibalization: a query where >= 2 distinct pages of one site got impressions in CUR (urls normalised: no fragment/query/www/
     trailing slash). Pages that are EN/ES twins (same path after dropping a leading /es/) are marked `locale_twins` and do not wake.
 (b) low-CTR pages: CUR average position <= pos_max (10), impressions >= min_impressions, CTR below the per-position floor.
     Each row carries the page's live <title> and meta description (one GET) plus its top queries and the query words missing from the title.
Output: <out>/<site>_cannibalization.csv, <site>_low_ctr.csv, opportunities.csv (both types), summary.json.
Wake: exit 10 when a row key is new vs state/seen_rows.json (first run included). Exit 0 otherwise. Exit 2: no site could be pulled.
Thresholds in config.json next to this file. They are starting guesses, not measured targets.
"""
from __future__ import annotations
import argparse, csv, json, re, sys
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
import seo_common as C  # noqa: E402

HERE = Path(__file__).resolve().parent
CFG = {"lag_days": 3, "window_days": 28, "min_query_impressions": 3, "min_page_impressions_each": 1, "max_cannibal_rows_per_site": 200,
       "pos_max": 10.0, "min_impressions": 10,
       # CTR floors by rounded average position. GUESSES (not measured); tune in config.json
       "ctr_floor": {"1": 0.10, "2": 0.05, "3": 0.03, "4": 0.02, "5": 0.02, "6": 0.02, "7": 0.01, "8": 0.01, "9": 0.01, "10": 0.01},
       "fetch_meta": True, "max_meta_fetch": 60}


def windows(today: date, cfg):
    end = today - timedelta(days=cfg["lag_days"]); n = cfg["window_days"]
    cs = end - timedelta(days=n - 1); pe = cs - timedelta(days=1); ps = pe - timedelta(days=n - 1)
    return {"cur": (str(cs), str(end)), "prior": (str(ps), str(pe))}


def pull(svc, site, start, end, dims):
    rows, sr = [], 0
    while True:
        r = svc.searchanalytics().query(siteUrl=site, body={"startDate": start, "endDate": end, "dimensions": dims, "rowLimit": 25000,
                                                            "startRow": sr, "dataState": "final"}).execute()
        b = r.get("rows", []); rows += b
        if len(b) < 25000: return rows
        sr += 25000


def norm_url(u: str) -> str:
    p = urlparse(u); host = p.netloc.lower().removeprefix("www."); path = re.sub(r"/+$", "", p.path) or "/"
    return f"{host}{path}"

def strip_locale(path: str) -> str:
    return re.sub(r"^/(es|en)(/|$)", "/", path) or "/"

def is_twins(urls) -> bool:
    paths = {strip_locale("/" + n.split("/", 1)[1]) if "/" in n else "/" for n in urls}
    return len(paths) == 1


def cannibalization(q_page_cur, q_page_prior, cfg):
    def group(rows):
        g = {}
        for r in rows:
            q, pg = r["keys"][0], norm_url(r["keys"][1]); d = g.setdefault(q, {}).setdefault(pg, {"clicks": 0.0, "impr": 0.0, "pos_w": 0.0, "raw": r["keys"][1]})
            d["clicks"] += r.get("clicks", 0); d["impr"] += r.get("impressions", 0); d["pos_w"] += r.get("position", 0) * r.get("impressions", 0)
        return g
    cur, prior = group(q_page_cur), group(q_page_prior)
    out = []
    for q, pages in cur.items():
        pages = {p: d for p, d in pages.items() if d["impr"] >= cfg["min_page_impressions_each"]}
        tot = sum(d["impr"] for d in pages.values())
        if len(pages) < 2 or tot < cfg["min_query_impressions"]: continue
        ranked = sorted(pages.items(), key=lambda kv: (-kv[1]["impr"], kv[0]))
        pp = {p for p, d in prior.get(q, {}).items() if d["impr"] >= 1}
        out.append({"query": q, "pages": len(pages), "impressions": int(tot), "clicks": int(sum(d["clicks"] for d in pages.values())),
                    "top_page": ranked[0][1]["raw"], "prior_pages": len(pp),
                    "note": "locale_twins" if is_twins(pages) else "",
                    "page_detail": " | ".join(f"{d['raw']} (impr {int(d['impr'])}, clk {int(d['clicks'])}, pos {d['pos_w']/d['impr']:.1f})" for _, d in ranked)})
    out.sort(key=lambda r: (-r["impressions"], r["query"]))
    return out[: cfg["max_cannibal_rows_per_site"]]


class Meta(HTMLParser):
    def __init__(self): super().__init__(); self.title, self.desc, self._t = "", "", False
    def handle_starttag(self, tag, a):
        a = dict(a)
        if tag == "title": self._t = True
        if tag == "meta" and (a.get("name") or "").lower() == "description": self.desc = a.get("content") or ""
    def handle_endtag(self, tag):
        if tag == "title": self._t = False
    def handle_data(self, d):
        if self._t: self.title += d

def fetch_meta(url):
    st, ct, body, _ = C.http_get(url, timeout=20, max_bytes=600_000)
    if st != 200 or "html" not in ct: return {"status": st, "title": "", "meta": ""}
    m = Meta()
    try: m.feed(body.decode("utf-8", "replace"))
    except Exception: pass
    return {"status": st, "title": re.sub(r"\s+", " ", m.title).strip(), "meta": re.sub(r"\s+", " ", m.desc).strip()}

def tokens(s): return [t for t in re.findall(r"[\wáéíóúñü]+", s.lower()) if len(t) > 2]

def low_ctr(page_cur, page_prior, q_page_cur, cfg):
    prior = {norm_url(r["keys"][0]): r for r in page_prior}
    topq = {}
    for r in q_page_cur: topq.setdefault(norm_url(r["keys"][1]), []).append((r.get("impressions", 0), r["keys"][0]))
    cand = []
    for r in page_cur:
        pos, impr = r.get("position", 0), r.get("impressions", 0)
        if not (1 <= pos <= cfg["pos_max"]) or impr < cfg["min_impressions"]: continue
        floor = cfg["ctr_floor"].get(str(min(10, max(1, round(pos)))))
        ctr = r.get("clicks", 0) / impr if impr else 0
        if floor is None or ctr >= floor: continue
        pr = prior.get(norm_url(r["keys"][0]), {})
        qs = sorted(topq.get(norm_url(r["keys"][0]), []), reverse=True)[:3]
        cand.append({"page": r["keys"][0], "position": round(pos, 1), "impressions": int(impr), "clicks": int(r.get("clicks", 0)), "ctr_pct": round(ctr * 100, 2),
                     "ctr_floor_pct": round(floor * 100, 2), "prior_impressions": int(pr.get("impressions", 0)), "prior_clicks": int(pr.get("clicks", 0)),
                     "prior_position": round(pr["position"], 1) if pr else "", "top_queries": "; ".join(f"{q} ({int(i)})" for i, q in qs), "_qs": [q for _, q in qs]})
    cand.sort(key=lambda r: (-r["impressions"], r["page"]))
    for i, r in enumerate(cand):
        m = fetch_meta(r["page"]) if cfg["fetch_meta"] and i < cfg["max_meta_fetch"] else {"title": "", "meta": "", "status": ""}
        tt = set(tokens(m["title"]))
        miss = sorted({t for q in r.pop("_qs") for t in tokens(q)} - tt) if m["title"] else []
        r.update(live_title=m["title"], live_meta=m["meta"], title_len=len(m["title"]), meta_len=len(m["meta"]), query_words_missing_from_title=" ".join(miss))
    return cand


def write_csv(path, rows, cols):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore"); w.writeheader(); [w.writerow(r) for r in rows]

CAN_COLS = ["site", "type", "query", "pages", "impressions", "clicks", "top_page", "prior_pages", "note", "page_detail"]
LOW_COLS = ["site", "type", "page", "position", "impressions", "clicks", "ctr_pct", "ctr_floor_pct", "prior_impressions", "prior_clicks", "prior_position",
            "top_queries", "live_title", "title_len", "live_meta", "meta_len", "query_words_missing_from_title"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sites", default=",".join(s["key"] for s in C.SITES)); ap.add_argument("--today"); ap.add_argument("--out"); ap.add_argument("--fixture")
    ap.add_argument("--state", default=str(HERE / "state" / "seen_rows.json")); ap.add_argument("--no-meta", action="store_true")
    a = ap.parse_args()
    cfg = dict(CFG); cfg.update(C.read_json(HERE / "config.json", {}) or {})
    if a.no_meta: cfg["fetch_meta"] = False
    today = date.fromisoformat(a.today) if a.today else C.now_pt().date(); w = windows(today, cfg)
    out = Path(a.out) if a.out else HERE / "out" / str(today); out.mkdir(parents=True, exist_ok=True)
    svc, access = None, {}
    if not a.fixture:
        try:
            svc, email = C.gsc_service(); access = C.gsc_accessible_sites(svc)
        except Exception as e:
            print(f"ERROR: GSC auth failed: {str(e)[:200]}", file=sys.stderr); return C.EXIT_ERROR
    seen = set(C.read_json(a.state, []) or []); keys_now, allrows, summ, pulled = set(), [], {}, 0
    for s in [x for x in C.SITES if x["key"] in a.sites.split(",")]:
        k = s["key"]
        try:
            if a.fixture:
                fx = lambda n: json.load(open(Path(a.fixture) / f"{k}_{n}.json"))
                qp_c, qp_p, pg_c, pg_p = fx("qp_cur"), fx("qp_prior"), fx("pg_cur"), fx("pg_prior")
            else:
                if s["gsc"] not in access: summ[k] = {"status": "blocked", "reason": "not a verified GSC property / no access"}; continue
                qp_c = pull(svc, s["gsc"], *w["cur"], ["query", "page"]); qp_p = pull(svc, s["gsc"], *w["prior"], ["query", "page"])
                pg_c = pull(svc, s["gsc"], *w["cur"], ["page"]); pg_p = pull(svc, s["gsc"], *w["prior"], ["page"])
        except Exception as e:
            summ[k] = {"status": "error", "reason": str(e)[:200]}; continue
        pulled += 1
        can = [dict(r, site=k, type="cannibalization") for r in cannibalization(qp_c, qp_p, cfg)]
        low = [dict(r, site=k, type="low_ctr") for r in low_ctr(pg_c, pg_p, qp_c, cfg)]
        write_csv(out / f"{k}_cannibalization.csv", can, CAN_COLS); write_csv(out / f"{k}_low_ctr.csv", low, LOW_COLS)
        allrows += can + low
        new_rows = []
        for r in can + low:
            key = f"{k}|{r['type']}|{r.get('query') or r['page']}" + (f"|{r['top_page']}" if r["type"] == "cannibalization" else "")
            r["_key"] = key; keys_now.add(key)
            if key not in seen and r.get("note") != "locale_twins": new_rows.append(r)
        summ[k] = {"status": "ok", "query_page_rows_cur": len(qp_c), "page_rows_cur": len(pg_c), "cannibalization_rows": len(can),
                   "cannibalization_excluding_locale_twins": sum(1 for r in can if r["note"] != "locale_twins"), "low_ctr_rows": len(low), "new_rows": len(new_rows)}
    if pulled == 0:
        print("ERROR: no site could be pulled: " + json.dumps(summ)[:300], file=sys.stderr); return C.EXIT_ERROR
    write_csv(out / "opportunities.csv", allrows, ["site", "type", "query", "page", "top_page", "pages", "position", "impressions", "clicks", "ctr_pct", "ctr_floor_pct",
                                                    "note", "top_queries", "live_title", "live_meta", "query_words_missing_from_title", "page_detail"])
    total_new = sum(v.get("new_rows", 0) for v in summ.values())
    C.write_json(out / "summary.json", {"generated": C.stamp(), "windows": w, "config": cfg, "sites": summ, "new_rows": total_new})
    C.write_json(a.state, sorted(seen | keys_now))
    print(f"out: {out}  " + "  ".join(f"{k}={v.get('cannibalization_rows','-')} cannibal/{v.get('low_ctr_rows','-')} low-ctr" if v["status"] == "ok" else f"{k}={v['status']}" for k, v in summ.items()))
    return C.finish(total_new > 0, f"{total_new} new opportunity rows (cannibalization + low CTR), windows {w['cur'][0]}..{w['cur'][1]}" if total_new else "no new cannibalization or low-CTR rows")


if __name__ == "__main__":
    sys.exit(main())
