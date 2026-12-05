#!/usr/bin/env python3
"""Weekly Search Console pull for the configured sites -> CSV with week-over-week diff. Read-only.

  python3 gsc_weekly_pull.py            # all configured sites, this week vs prior week
  ... --sites example,example2  --today 2026-12-07  --out DIR  --fixture DIR (offline: <key>_l7.json/<key>_p7.json)
Schedule: Mondays 7:00 AM local (before the SEO agent's 8 AM report).

Windows (see seo_common.week_windows): L7 = 7 days ending today-3 (GSC lag), P7 = 7 days before.
Per site: page-dimension rows for L7 and P7 -> out/<date>/<site>_pages_wow.csv and all_sites_pages_wow.csv
  columns: site,page,clicks_l7,clicks_p7,clicks_delta,clicks_pct,impressions_l7,impressions_p7,position_l7,position_p7,flag
Wake (exit 10) only on:
  drop      a page with >= min_prior_clicks (default 5) clicks in P7 that lost >= 30% clicks in L7
  striking  a page NEW this week (not in P7 and never seen in an earlier pull, state/seen_pages.json) with average
            position 8-20 and >= min_impressions (default 10) impressions in L7
Otherwise exit 0. Sites without GSC access are listed as blocked in summary.json (not a wake). Exit 2 = could not run.
"""
from __future__ import annotations
import argparse, csv, json, sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
import seo_common as C  # noqa: E402
from seo_common import week_windows, normalize_rows  # noqa: E402

HERE = Path(__file__).resolve().parent
CFG = {"drop_pct": 0.30, "min_prior_clicks": 5, "pos_min": 8.0, "pos_max": 20.0, "min_impressions": 10}


def pull(svc, site, start, end):
    rows, sr = [], 0
    while True:
        r = svc.searchanalytics().query(siteUrl=site, body={"startDate": start, "endDate": end, "dimensions": ["page"],
                                                            "rowLimit": 25000, "startRow": sr, "dataState": "final"}).execute()
        b = r.get("rows", []); rows += b
        if len(b) < 25000: return rows
        sr += 25000


def diff(l7, p7, seen, cfg):
    L = {r["page"]: r for r in normalize_rows(l7, "page")}; P = {r["page"]: r for r in normalize_rows(p7, "page")}
    out, alerts = [], []
    for page in sorted(set(L) | set(P)):
        a, b = L.get(page, {}), P.get(page, {})
        cl, cp = a.get("clicks", 0.0), b.get("clicks", 0.0)
        pct = None if not cp else (cl - cp) / cp
        flag = ""
        if cp >= cfg["min_prior_clicks"] and pct is not None and pct <= -cfg["drop_pct"]:
            flag = "drop"
            alerts.append({"type": "drop", "page": page, "clicks_l7": cl, "clicks_p7": cp, "pct": round(pct * 100, 1)})
        elif page in L and page not in P and page not in seen and cfg["pos_min"] <= a["position"] <= cfg["pos_max"] and a["impressions"] >= cfg["min_impressions"]:
            flag = "striking_new"
            alerts.append({"type": "striking_new", "page": page, "position_l7": round(a["position"], 1), "impressions_l7": a["impressions"]})
        out.append({"page": page, "clicks_l7": cl, "clicks_p7": cp, "clicks_delta": cl - cp, "clicks_pct": "" if pct is None else round(pct * 100, 1),
                    "impressions_l7": a.get("impressions", 0.0), "impressions_p7": b.get("impressions", 0.0),
                    "position_l7": round(a["position"], 2) if a else "", "position_p7": round(b["position"], 2) if b else "", "flag": flag})
    return out, alerts


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sites", default=",".join(s["key"] for s in C.SITES)); ap.add_argument("--today"); ap.add_argument("--out"); ap.add_argument("--fixture")
    a = ap.parse_args()
    cfg = dict(CFG); cfg.update(C.read_json(HERE / "config.json", {}) or {})
    today = date.fromisoformat(a.today) if a.today else C.now_pt().date()
    w = week_windows(today)
    out = Path(a.out) if a.out else HERE / "out" / str(today); out.mkdir(parents=True, exist_ok=True)
    seen_path = HERE / "state" / "seen_pages.json"; seen = C.read_json(seen_path, {}) or {}
    svc, access = None, {}
    if not a.fixture:
        try:
            svc, _ = C.gsc_service(); access = C.gsc_accessible_sites(svc)
        except Exception as e:
            print(f"ERROR: GSC auth: {e}", file=sys.stderr); return C.EXIT_ERROR
    summary = {"generated": C.stamp(), "windows": w, "thresholds": cfg, "sites": {}}
    all_rows, all_alerts = [], []
    for s in [x for x in C.SITES if x["key"] in a.sites.split(",")]:
        k = s["key"]
        if a.fixture:
            fx = Path(a.fixture)
            if not (fx / f"{k}_l7.json").exists():
                summary["sites"][k] = {"status": "blocked", "reason": "no fixture"}; continue
            l7, p7 = json.load(open(fx / f"{k}_l7.json")), json.load(open(fx / f"{k}_p7.json"))
        else:
            if s["gsc"] not in access:
                summary["sites"][k] = {"status": "blocked", "gsc": s["gsc"], "reason": "service account has no access (property not verified or SA not added)"}; continue
            try:
                l7, p7 = pull(svc, s["gsc"], *w["l7"]), pull(svc, s["gsc"], *w["p7"])
            except Exception as e:
                summary["sites"][k] = {"status": "error", "reason": str(e)[:300]}; continue
        rows, alerts = diff(l7, p7, set(seen.get(k, [])), cfg)
        with open(out / f"{k}_pages_wow.csv", "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["page"]); wr.writeheader(); wr.writerows(rows)
        for r in rows: all_rows.append({"site": k, **r})
        for al in alerts: all_alerts.append({"site": k, **al})
        tl, tp = sum(r["clicks_l7"] for r in rows), sum(r["clicks_p7"] for r in rows)
        summary["sites"][k] = {"status": "ok", "gsc": s["gsc"], "pages_l7": sum(1 for r in rows if r["position_l7"] != ""),
                               "clicks_l7": tl, "clicks_p7": tp, "alerts": len(alerts)}
        seen[k] = sorted(set(seen.get(k, [])) | {r["page"] for r in rows})
    if all_rows:
        with open(out / "all_sites_pages_wow.csv", "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=list(all_rows[0].keys())); wr.writeheader(); wr.writerows(all_rows)
    summary["alerts"] = all_alerts
    C.write_json(out / "summary.json", summary)
    if not a.fixture: C.write_json(seen_path, seen)
    print(f"out: {out}  " + "  ".join(f"{k}={v['status']}" + (f"({v['clicks_l7']:.0f} vs {v['clicks_p7']:.0f} clicks)" if v['status'] == 'ok' else '') for k, v in summary["sites"].items()))
    if not any(v["status"] == "ok" for v in summary["sites"].values()):
        print("ERROR: no site could be pulled", file=sys.stderr); return C.EXIT_ERROR
    if all_alerts:
        return C.finish(True, f"{len(all_alerts)} alerts: " + "; ".join(f"{x['site']} {x['type']} {x['page']}" for x in all_alerts[:8]))
    return C.finish(False, "no 30%+ page drops and no new pages in positions 8-20")


if __name__ == "__main__":
    sys.exit(main())
