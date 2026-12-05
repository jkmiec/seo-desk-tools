#!/usr/bin/env python3
"""Keyword Planner batch runner (read-only, paced, cached). Two-stage, because no Google Ads API developer token /
OAuth client exists on the box (checked 2026-12-04), so a plain script cannot call the Ads API.

  Stage 1 (script):  python3 kw_planner_batch.py prepare --seeds seeds.csv [--locales us-en,mx-es,es-es] [--name NAME]
                     -> cache hits are reused; misses become batches/pending/<id>.json, each holding the exact
                        connector call. Exit 10 (wake) if any batch is pending, else the output CSV is written, exit 0.
  Stage 2 (agent):   for each batches/pending/*.json: call CallDynamicTool(namespace="<your-google-ads-connector>",
                        toolName="keyword_planner", arguments=<batch["connector_call"]["arguments"]>), and save the raw
                        JSON result to batch["result_path"]. Max 10 batches per turn, a few seconds apart.
                        Only action "historical_metrics" (read-only). Never call mutate or anything else.
  Stage 3 (script):  python3 kw_planner_batch.py merge     -> results -> cache.json, writes every finished job's CSV.
  Also: status | run --seeds (prepare, and merge right away if fully cached)

Seed CSV: header with `keyword` (required) and optional `locales` (e.g. "us-en;mx-es"). Output CSV columns:
  keyword,locale,location,language,avg_monthly_searches,competition,competition_index,low_bid_micros,high_bid_micros,
  date_range,months,close_variants,source,fetched_at
Cache: cache.json keyed "keyword|locale", reused for 30 days (--ttl-days). The Google Ads customer id comes from KW_ADS_CUSTOMER_ID.
"""
from __future__ import annotations
import argparse, csv, hashlib, json, os, sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
import seo_common as C  # noqa: E402

HERE = Path(__file__).resolve().parent
CUSTOMER = os.environ.get("KW_ADS_CUSTOMER_ID", "0000000000")
LOCALES = {  # geo target + language constants (Google Ads API ids)
    "us-en": {"location": "United States", "geo": "geoTargetConstants/2840", "language": "English", "lang": "languageConstants/1000"},
    "mx-es": {"location": "Mexico", "geo": "geoTargetConstants/2484", "language": "Spanish", "lang": "languageConstants/1003"},
    "es-es": {"location": "Spain", "geo": "geoTargetConstants/2724", "language": "Spanish", "lang": "languageConstants/1003"},
}
BATCH_MAX = 100
MONTHS = ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"]
D = {k: HERE / k for k in ("batches/pending", "batches/results", "batches/done", "jobs", "out")}


def norm(k): return " ".join(k.lower().split())


def load_cache(): return C.read_json(HERE / "cache.json", {}) or {}


def fresh(entry, ttl):
    return entry and datetime.fromisoformat(entry["fetched_at"]) > C.now_pt() - timedelta(days=ttl)


def prepare(seeds, locales, name, ttl):
    for p in D.values(): p.mkdir(parents=True, exist_ok=True)
    rows = list(csv.DictReader(open(seeds, newline="", encoding="utf-8-sig")))
    want = []
    for r in rows:
        kw = norm(r.get("keyword") or "")
        if not kw: continue
        locs = [x.strip().lower() for x in (r.get("locales") or "").replace(",", ";").split(";") if x.strip()] or locales
        for l in locs:
            if l not in LOCALES: raise SystemExit(f"unknown locale {l}; use {', '.join(LOCALES)}")
            if (kw, l) not in want: want.append((kw, l))
    cache = load_cache()
    pending_keys = set()
    for f in D["batches/pending"].glob("*.json"):
        b = json.load(open(f)); pending_keys |= {(k, b["locale"]) for k in b["keywords"]}
    miss = [(k, l) for k, l in want if not fresh(cache.get(f"{k}|{l}"), ttl) and (k, l) not in pending_keys]
    made = []
    for l in locales_in(miss):
        kws = [k for k, ll in miss if ll == l]
        for i in range(0, len(kws), BATCH_MAX):
            chunk = kws[i:i + BATCH_MAX]
            bid = f"{C.now_pt():%Y%m%d}_{l}_{hashlib.sha1('|'.join(chunk).encode()).hexdigest()[:8]}"
            loc = LOCALES[l]
            batch = {"batch_id": bid, "locale": l, "keywords": chunk, "created": C.stamp(),
                     "result_path": str(D["batches/results"] / f"{bid}.json"),
                     "connector_call": {"namespace": "<your-google-ads-connector>", "toolName": "keyword_planner", "arguments": {
                         "action": "historical_metrics", "customer_id": CUSTOMER,
                         "request": {"keywords": chunk, "geoTargetConstants": [loc["geo"]], "language": loc["lang"],
                                     "keywordPlanNetwork": "GOOGLE_SEARCH", "historicalMetricsOptions": {"includeAverageCpc": True}}}}}
            C.write_json(D["batches/pending"] / f"{bid}.json", batch); made.append(bid)
    job = name or Path(seeds).stem
    C.write_json(D["jobs"] / f"{job}.json", {"job": job, "seeds": str(Path(seeds).resolve()), "pairs": want, "created": C.stamp(),
                                             "output": str(D["out"] / f"{job}_volumes.csv")})
    return job, want, miss, made


def locales_in(pairs):
    seen = []
    for _, l in pairs:
        if l not in seen: seen.append(l)
    return seen


def parse_result(raw):
    """Accept the connector's JSON ({"results": [...]}) or text with JSON inside it."""
    if isinstance(raw, str):
        raw = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    for wrap in ("result", "response", "data"):
        if isinstance(raw, dict) and wrap in raw and "results" not in raw: raw = raw[wrap]
    return raw.get("results", [])


def merge(ttl):
    for p in D.values(): p.mkdir(parents=True, exist_ok=True)
    cache, merged = load_cache(), 0
    for f in sorted(D["batches/pending"].glob("*.json")):
        b = json.load(open(f)); rp = Path(b["result_path"])
        if not rp.exists(): continue
        text = rp.read_text("utf-8")
        try:
            results = parse_result(text)
        except Exception as e:
            print(f"WARN: {rp.name} unreadable ({e}); leaving batch pending", file=sys.stderr); continue
        got = {}
        for r in results:
            m = r.get("keywordMetrics") or {}
            ms = m.get("monthlySearchVolumes") or []
            rng = (f"{ms[0]['year']}-{MONTHS.index(ms[0]['month']) + 1:02d}..{ms[-1]['year']}-{MONTHS.index(ms[-1]['month']) + 1:02d}" if ms else "")
            entry = {"avg_monthly_searches": m.get("avgMonthlySearches"), "competition": m.get("competition"),
                     "competition_index": m.get("competitionIndex"), "low_bid_micros": m.get("lowTopOfPageBidMicros"),
                     "high_bid_micros": m.get("highTopOfPageBidMicros"), "date_range": rng, "months": len(ms),
                     "close_variants": ";".join(r.get("closeVariants") or []), "fetched_at": C.stamp(), "batch": b["batch_id"]}
            for k in [r.get("text", "")] + list(r.get("closeVariants") or []):
                if norm(k) in b["keywords"]: got[norm(k)] = entry
        for k in b["keywords"]:  # keywords Google returned nothing for are cached as no-data, so they aren't re-asked
            cache[f"{k}|{b['locale']}"] = got.get(k) or {"avg_monthly_searches": None, "no_data": True, "fetched_at": C.stamp(), "batch": b["batch_id"]}
            merged += 1
        f.rename(D["batches/done"] / f.name)
    C.write_json(HERE / "cache.json", cache)
    written = []
    for jf in sorted(D["jobs"].glob("*.json")):
        j = json.load(open(jf))
        if all(fresh(cache.get(f"{k}|{l}"), ttl) for k, l in j["pairs"]):
            with open(j["output"], "w", newline="") as fh:
                wr = csv.writer(fh)
                wr.writerow(["keyword", "locale", "location", "language", "avg_monthly_searches", "competition", "competition_index",
                             "low_bid_micros", "high_bid_micros", "date_range", "months", "close_variants", "source", "fetched_at"])
                for k, l in j["pairs"]:
                    e = cache[f"{k}|{l}"]; loc = LOCALES[l]
                    wr.writerow([k, l, loc["location"], loc["language"], e.get("avg_monthly_searches") if e.get("avg_monthly_searches") is not None else "",
                                 e.get("competition", ""), e.get("competition_index", ""), e.get("low_bid_micros", ""), e.get("high_bid_micros", ""),
                                 e.get("date_range", ""), e.get("months", ""), e.get("close_variants", ""),
                                 f"Google Ads Keyword Planner historical metrics, customer {CUSTOMER}, Google Search", e["fetched_at"]])
            written.append(j["output"])
    return merged, written


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["prepare", "merge", "status", "run"])
    ap.add_argument("--seeds"); ap.add_argument("--locales", default="us-en,mx-es,es-es"); ap.add_argument("--name")
    ap.add_argument("--ttl-days", type=int, default=30)
    a = ap.parse_args()
    locs = [x.strip() for x in a.locales.split(",") if x.strip()]
    if a.cmd in ("prepare", "run"):
        if not a.seeds: print("ERROR: --seeds required", file=sys.stderr); return C.EXIT_ERROR
        job, want, miss, made = prepare(a.seeds, locs, a.name, a.ttl_days)
        print(f"job {job}: {len(want)} keyword×locale pairs, {len(want) - len(miss)} cached, {len(miss)} to fetch in {len(made)} new batches")
    if a.cmd in ("merge", "run"):
        merged, written = merge(a.ttl_days)
        print(f"merged {merged} keyword results; wrote: {', '.join(written) or 'none (waiting on batches)'}")
    pend = sorted(D["batches/pending"].glob("*.json")) if D["batches/pending"].exists() else []
    if a.cmd == "status":
        for p in pend: print("pending", p.name, "->", json.load(open(p))["result_path"])
    if pend:
        return C.finish(True, f"{len(pend)} Keyword Planner batches need an agent turn (see README stage 2): {', '.join(p.stem for p in pend[:5])}")
    return C.finish(False, "nothing pending")


if __name__ == "__main__":
    sys.exit(main())
