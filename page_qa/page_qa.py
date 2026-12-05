#!/usr/bin/env python3
"""Programmatic page QA linter (works on any static site).

  python3 page_qa.py --dir ./out/release          # a build folder (default)
  python3 page_qa.py --sitemap https://example.com/sitemap.xml                # the live site
  python3 page_qa.py --md-dir ./drafts/pages   # Markdown drafts (read-only)
  options: --out DIR  --config FILE  --quiet-known  --fingerprint  --json

Checks every indexable HTML page (noindex, 404 and config "exempt" pages skipped):
  similar        5-word shingle Jaccard >= 0.70 against any other page (exact pairwise <= 400 pages, MinHash+LSH above)
  thin           < 300 unique words in the page's own content (site chrome removed: <header>/<nav>/<footer>/<script>/<style>,
                 and any text line that appears on >= 50% of pages)
  reused_image   a content image (Product JSON-LD image, or an <img> not inside a link to another page) that is also a
                 content image on another page; in --dir mode identical bytes under different names count too
  inbound        < 3 distinct other pages link to it (home page exempt)
  hreflang       missing <link rel=alternate hreflang> for en, es or x-default; or an alternate that does not link back
  schema         JSON-LD that fails to parse, lacks schema.org @context/@type, or misses required fields
                 (Product: name+image, offers need price+priceCurrency; FAQPage: Question name+acceptedAnswer.text;
                 BreadcrumbList: ListItem position+name+item)
  dimensions     < 4 sourced dimensions on data-driven pages (config "dimension_pages" regex). A sourced dimension is one
                 of: an element with data-dim + data-source attributes; a spec-table row/<dt> whose row carries a
                 <cite>/data-source/link in a "source" cell; or a JSON-LD PropertyValue (additionalProperty or
                 width/height/depth/weight) that has a "valueReference"/"description" naming the source or a "url".
Writes report.md + report.json to --out (default ./runs/<date>/). Exit 0 all pass (silent), 10 failures (wake), 2 error.
--quiet-known: exit 0 if the failure set is identical to the last run that woke (state/known_failures.json).
"""
from __future__ import annotations
import argparse, hashlib, json, random, re, sys, xml.etree.ElementTree as ET
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_lib"))
import seo_common as C  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_CFG = {
    "base": "https://example.com",
    "similarity_threshold": 0.70, "shingle": 5, "min_unique_words": 300, "min_inbound": 3,
    "required_hreflang": ["en", "es", "x-default"], "min_sourced_dimensions": 4,
    "dimension_pages": r"/(products|productos)/[^/]+/$",
    "exempt": [r"/404(\.html)?$", r"/(contact|contacto|privacy|privacidad)/$"],
    "skip_checks_for": {"thin": [r"^/$", r"^/es/$"], "similar": [], "inbound": [r"^/$"], "hreflang": [], "dimensions": []},
    "chrome_images": [r"/assets/(logo|og|noise)\.", r"\.svg$"],
}
WORD = re.compile(r"[a-záéíóúñü0-9]+(?:['’-][a-záéíóúñü0-9]+)*", re.I)
SKIP_TAGS = {"script", "style", "header", "nav", "footer", "noscript", "template", "svg"}


class Parsed(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.cur, self.skip, self.links, self.imgs, self.alts = [], [], 0, [], [], {}
        self.canonical = None; self.robots = ""; self.ld = []; self._ld = None; self.a_stack = []
        self.src_attr_dims = 0; self.rows = []; self._row = None; self._cell = None; self.dt = 0
    BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th", "dt", "dd", "section", "article", "br", "figcaption", "summary", "details", "main"}
    def _flush(self):
        t = " ".join("".join(self.cur).split())
        if t: self.lines.append(t)
        self.cur = []
    def handle_starttag(self, tag, attrs):
        d = {k: (v or "") for k, v in attrs}
        if tag == "script" and d.get("type", "").lower() == "application/ld+json":
            self._ld = []
        if tag in SKIP_TAGS: self.skip += 1
        if tag in self.BLOCK: self._flush()
        if tag == "a":
            self.a_stack.append(d.get("href", ""))
            if d.get("href"): self.links.append(d["href"])
        if tag == "img" and d.get("src") and not self.skip:
            self.imgs.append((d["src"], next((h for h in reversed(self.a_stack) if h), None)))
        if tag == "link":
            rel = d.get("rel", "").lower()
            if "canonical" in rel: self.canonical = d.get("href")
            if "alternate" in rel and d.get("hreflang"): self.alts[d["hreflang"].lower()] = d.get("href", "")
        if tag == "meta" and d.get("name", "").lower() == "robots": self.robots = d.get("content", "").lower()
        if "data-dim" in d and d.get("data-source"): self.src_attr_dims += 1
        if tag == "tr": self._row = {"cells": [], "sourced": bool(d.get("data-source"))}
        if tag in ("td", "th") and self._row is not None:
            self._cell = []
            if d.get("data-source"): self._row["sourced"] = True
        if tag == "cite" and self._row is not None: self._row["sourced"] = True
        if tag == "a" and self._row is not None and self._cell is not None: self._row["sourced"] = True
        if tag == "dt": self.dt_row = {"cells": [], "sourced": bool(d.get("data-source"))}; self._row = self.dt_row; self._cell = []
    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.ld.append("".join(self._ld)); self._ld = None
        if tag in SKIP_TAGS: self.skip = max(0, self.skip - 1)
        if tag in self.BLOCK: self._flush()
        if tag == "a" and self.a_stack: self.a_stack.pop()
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row["cells"].append("".join(self._cell).strip()); self._cell = None
        if tag in ("tr", "dd") and self._row is not None:
            if self._row["cells"]: self.rows.append(self._row)
            self._row = None
        if tag == "dt" and self._row is not None and self._cell is not None:
            self._row["cells"].append("".join(self._cell).strip()); self._cell = None
    def handle_data(self, data):
        if self._ld is not None: self._ld.append(data); return
        if self._cell is not None: self._cell.append(data)
        if not self.skip: self.cur.append(data)
    def close(self):
        super().close(); self._flush()


def norm_path(url: str, base: str) -> str | None:
    u = urlparse(urljoin(base + "/", url))
    if u.scheme not in ("http", "https", "") or (u.netloc and u.netloc.replace("www.", "") != urlparse(base).netloc.replace("www.", "")):
        return None
    p = u.path or "/"
    if p.endswith("/index.html"): p = p[:-10]
    if not p.endswith("/") and "." not in p.rsplit("/", 1)[-1]: p += "/"
    return p


PLACEHOLDER = re.compile(r"\[[A-ZÁÉÍÓÚÑ]{3,}[^\]]*\]")


def md_to_html(md: str):
    """Minimal Markdown -> HTML for draft pages: paragraphs + tables. A table row counts as a sourced dimension when the
    table has a Source/Fuente column, that cell is filled, and the value cell has no [PLACEHOLDER]."""
    out, url, lines, i = [], None, md.splitlines(), 0
    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            hdr = [c.strip().lower() for c in ln.strip().strip("|").split("|")]
            src_col = next((k for k, h in enumerate(hdr) if h in ("source", "fuente")), None)
            out.append("<table>"); i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if cells and cells[0].strip("`* ").lower() == "url" and len(cells) > 1: url = cells[1].strip("` ")
                ok = src_col is not None and src_col < len(cells) and cells[src_col] and not any(PLACEHOLDER.search(c) for c in cells[:src_col])
                out.append(f'<tr{" data-source=1" if ok else ""}>' + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"); i += 1
            out.append("</table>"); continue
        out.append(f"<p>{re.sub(r'[#>*`|]', ' ', ln)}</p>"); i += 1
    return "<html><body><main>" + "\n".join(out) + "</main></body></html>", url


def load_pages(args, cfg):
    base = cfg["base"].rstrip("/")
    pages = {}  # path -> (html, source_file or url)
    img_bytes = {}
    if args.md_dir:
        for f in sorted(Path(args.md_dir).rglob("*.md")):
            text = f.read_text("utf-8", "replace")
            html, url = md_to_html(text)
            p = norm_path(url, base) if url else "/" + f.stem + "/"
            pages[p] = (html, str(f))
            n_ph = len(PLACEHOLDER.findall(text))
            if n_ph: cfg.setdefault("_placeholders", {})[p] = n_ph
        return pages, img_bytes
    if args.sitemap:
        st, _, body, _ = C.http_get(args.sitemap)
        if st != 200: raise RuntimeError(f"sitemap {args.sitemap} returned {st}")
        locs = [e.text.strip() for e in ET.fromstring(body).iter() if e.tag.endswith("loc") and e.text]
        pacer = C.Pacer(0.25)
        for loc in locs:
            pacer.wait(); st, ct, b, _ = C.http_get(loc)
            if st == 200 and "html" in ct: pages[norm_path(loc, base)] = (b.decode("utf-8", "replace"), loc)
    else:
        root = Path(args.dir)
        for f in sorted(root.rglob("*.html")):
            rel = "/" + str(f.relative_to(root)).replace("\\", "/")
            p = norm_path(rel, base)
            pages[p] = (f.read_text("utf-8", "replace"), str(f))
        for f in root.rglob("*"):
            if f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"):
                img_bytes["/" + str(f.relative_to(root))] = hashlib.sha256(f.read_bytes()).hexdigest()
    return pages, img_bytes


def shingles(words, k):
    return {" ".join(words[i:i + k]) for i in range(max(1, len(words) - k + 1))} if words else set()


def minhash_pairs(sets: dict, threshold, n_perm=128, bands=32):
    rnd = random.Random(7); P = (1 << 61) - 1
    coeffs = [(rnd.randrange(1, P), rnd.randrange(0, P)) for _ in range(n_perm)]
    sigs = {}
    for k, s in sets.items():
        hs = [int(hashlib.md5(x.encode()).hexdigest()[:15], 16) for x in s] or [0]
        sigs[k] = [min((a * h + b) % P for h in hs) for a, b in coeffs]
    rows = n_perm // bands; buckets = defaultdict(set); cands = set()
    for k, sg in sigs.items():
        for bi in range(bands):
            buckets[(bi, tuple(sg[bi * rows:(bi + 1) * rows]))].add(k)
    for ks in buckets.values():
        ks = sorted(ks)
        for i in range(len(ks)):
            for j in range(i + 1, len(ks)): cands.add((ks[i], ks[j]))
    return cands


def check_schema(raw: str):
    errs = []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        return [f"JSON-LD does not parse: {e.msg} at char {e.pos}"], []
    roots = data if isinstance(data, list) else [data]
    nodes = []
    for r in roots:
        if not isinstance(r, dict): errs.append("JSON-LD root is not an object"); continue
        ctx = str(r.get("@context", ""))
        if "schema.org" not in ctx: errs.append("JSON-LD missing schema.org @context")
        nodes += r.get("@graph", [r]) if isinstance(r.get("@graph", [r]), list) else []
    for n in nodes:
        if not isinstance(n, dict) or "@type" not in n: errs.append("JSON-LD node without @type"); continue
        t = n["@type"] if isinstance(n["@type"], str) else ",".join(n["@type"])
        if "Product" in t:
            if not n.get("name"): errs.append("Product missing name")
            if not n.get("image"): errs.append("Product missing image")
            offers = n.get("offers")
            for o in (offers if isinstance(offers, list) else [offers] if offers else []):
                if not (o.get("price") or o.get("lowPrice")) or not o.get("priceCurrency"): errs.append("Product offer missing price/priceCurrency")
        if "FAQPage" in t:
            qs = n.get("mainEntity") or []
            if not qs: errs.append("FAQPage has no mainEntity")
            for q in qs if isinstance(qs, list) else [qs]:
                if not q.get("name") or not ((q.get("acceptedAnswer") or {}).get("text")): errs.append("FAQPage Question missing name or acceptedAnswer.text")
        if "BreadcrumbList" in t:
            for li in n.get("itemListElement") or []:
                if not all(li.get(k) for k in ("position", "name")) or ("item" not in li and li is not n["itemListElement"][-1]):
                    errs.append("BreadcrumbList ListItem missing position/name/item")
    return errs, nodes


def sourced_ld_dims(nodes):
    n = 0
    for node in nodes:
        props = list(node.get("additionalProperty") or []) if isinstance(node, dict) else []
        for key in ("width", "height", "depth", "weight"):
            if isinstance(node, dict) and isinstance(node.get(key), dict): props.append(node[key])
        for pv in props:
            if isinstance(pv, dict) and (pv.get("valueReference") or pv.get("url") or "source" in str(pv.get("description", "")).lower()):
                n += 1
    return n


def matches(path, pats):
    return any(re.search(p, path) for p in pats)


def run(args):
    cfg = dict(DEFAULT_CFG)
    if args.config: cfg.update(json.load(open(args.config)))
    if args.base: cfg["base"] = args.base
    if args.md_dir:  # drafts have no head/links/images yet: only content checks apply
        cfg["skip_checks_for"] = dict(cfg["skip_checks_for"], inbound=[".*"], hreflang=[".*"])
        cfg["_md"] = True
    base = cfg["base"].rstrip("/")
    pages, img_bytes = load_pages(args, cfg)
    if not pages: raise RuntimeError("no HTML pages found")
    parsed = {}
    for path, (html, src) in pages.items():
        p = Parsed(); p.feed(html); p.close(); parsed[path] = (p, src)
    indexable = sorted(path for path, (p, _) in parsed.items() if "noindex" not in p.robots and not matches(path, cfg["exempt"]))
    # boilerplate lines: on >= 50% of pages
    line_freq = defaultdict(int)
    for path in indexable:
        for ln in set(parsed[path][0].lines): line_freq[ln] += 1
    boiler = {ln for ln, c in line_freq.items() if len(indexable) >= 4 and c >= 0.5 * len(indexable)}
    words = {path: [w.lower() for ln in parsed[path][0].lines if ln not in boiler for w in WORD.findall(ln)] for path in indexable}
    fails = defaultdict(list); stats = {}
    # inbound links
    inbound = defaultdict(set)
    for path, (p, _) in parsed.items():
        for href in p.links:
            t = norm_path(urldefrag(href)[0], base) if not href.startswith(("mailto:", "tel:", "#", "javascript:")) else None
            if t and t != path: inbound[t].add(path)
    # content images
    content_imgs = defaultdict(set)
    for path in indexable:
        p = parsed[path][0]
        for src, link in p.imgs:
            if matches(src, cfg["chrome_images"]): continue
            lt = norm_path(link, base) if link else None
            if lt and lt != path: continue  # card linking elsewhere: not this page's own image
            content_imgs[path].add(norm_path(src, base).rstrip("/"))
    schema_nodes = {}
    for path in indexable:
        p = parsed[path][0]
        nodes = []
        if not p.ld and not cfg.get("_md"): fails[path].append(("schema", "no JSON-LD block"))
        for raw in p.ld:
            errs, ns = check_schema(raw); nodes += ns
            for e in errs: fails[path].append(("schema", e))
        schema_nodes[path] = nodes
        for n in nodes:
            if isinstance(n, dict) and "Product" in str(n.get("@type")):
                for im in (n.get("image") if isinstance(n.get("image"), list) else [n.get("image")]):
                    if isinstance(im, str) and not matches(im, cfg["chrome_images"]): content_imgs[path].add(norm_path(im, base).rstrip("/"))
    owners = defaultdict(set)
    for path, imgs in content_imgs.items():
        for im in imgs:
            owners[("src", im)].add(path)
            if im in img_bytes: owners[("bytes", img_bytes[im])].add(path)
    alt_group = {}  # translations (hreflang alternates) may share images
    for path in indexable:
        grp = {path} | {norm_path(h, base) for h in parsed[path][0].alts.values()}
        alt_group[path] = grp
    reuse_seen = set()
    for (kind, key), ps in sorted(owners.items(), key=lambda kv: kv[0][0] != "src"):
        for path in ps:
            others = sorted(x for x in ps - alt_group[path] if path not in alt_group.get(x, ()))
            sig = (path, tuple(others))
            if others and not (kind == "bytes" and sig in reuse_seen):
                reuse_seen.add(sig)
                fails[path].append(("reused_image", f"{'identical image bytes' if kind == 'bytes' else key} also a content image on {', '.join(others[:3])}"))
    # per-page checks
    for path in indexable:
        p = parsed[path][0]
        uw = len(set(words[path]))
        stats[path] = {"unique_words": uw, "inbound": len(inbound.get(path, ())), "hreflang": sorted(p.alts), "content_images": len(content_imgs.get(path, ()))}
        sk = cfg["skip_checks_for"]
        if uw < cfg["min_unique_words"] and not matches(path, sk.get("thin", [])):
            fails[path].append(("thin", f"{uw} unique words (< {cfg['min_unique_words']})"))
        if len(inbound.get(path, ())) < cfg["min_inbound"] and not matches(path, sk.get("inbound", [])):
            fails[path].append(("inbound", f"{len(inbound.get(path, ()))} inbound internal links (< {cfg['min_inbound']})"))
        if not matches(path, sk.get("hreflang", [])):
            miss = [h for h in cfg["required_hreflang"] if h not in p.alts]
            if miss: fails[path].append(("hreflang", "missing hreflang " + ", ".join(miss)))
            for lang, href in p.alts.items():
                t = norm_path(href, base)
                if t and t != path and t in parsed and path not in {norm_path(h, base) for h in parsed[t][0].alts.values()}:
                    fails[path].append(("hreflang", f"{lang} alternate {t} does not link back"))
        if re.search(cfg["dimension_pages"], path) and not matches(path, sk.get("dimensions", [])):
            table_dims = sum(1 for r in p.rows if r["sourced"] and len(r["cells"]) >= 1)
            dims = p.src_attr_dims + table_dims + sourced_ld_dims(schema_nodes[path])
            stats[path]["sourced_dimensions"] = dims
            if dims < cfg["min_sourced_dimensions"]:
                fails[path].append(("dimensions", f"{dims} sourced dimensions (< {cfg['min_sourced_dimensions']})"))
    # similarity
    sim_pages = [x for x in indexable if not matches(x, cfg["skip_checks_for"].get("similar", []))]
    sets = {x: shingles(words[x], cfg["shingle"]) for x in sim_pages}
    pairs = ((a, b) for i, a in enumerate(sim_pages) for b in sim_pages[i + 1:]) if len(sim_pages) <= 400 else minhash_pairs(sets, cfg["similarity_threshold"])
    sim_hits = []
    for a, b in pairs:
        sa, sb = sets[a], sets[b]
        if not sa or not sb: continue
        j = len(sa & sb) / len(sa | sb)
        if j >= cfg["similarity_threshold"]:
            sim_hits.append((a, b, round(j, 3)))
            fails[a].append(("similar", f"{j:.0%} shingle-Jaccard with {b}")); fails[b].append(("similar", f"{j:.0%} shingle-Jaccard with {a}"))
    for path, n in cfg.pop("_placeholders", {}).items():
        fails[path].append(("placeholders", f"{n} unfilled [BRACKET] placeholders (fill before publish)"))
    return cfg, indexable, sorted(set(parsed) - set(indexable)), dict(fails), stats, sim_hits


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dir"); g.add_argument("--sitemap"); g.add_argument("--md-dir", help="Markdown drafts (Drop folders): thin/similar/dimensions/placeholders only")
    ap.add_argument("--base"); ap.add_argument("--config"); ap.add_argument("--out")
    ap.add_argument("--quiet-known", action="store_true"); ap.add_argument("--fingerprint", action="store_true")
    a = ap.parse_args()
    if not a.dir and not a.sitemap and not a.md_dir: a.dir = "./out/release"
    try:
        cfg, indexable, skipped, fails, stats, sims = run(a)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr); return C.EXIT_ERROR
    flat = sorted(f"{p} | {c} | {m}" for p, items in fails.items() for c, m in items)
    if a.fingerprint:
        print("\n".join(flat)); return 0
    by_check = defaultdict(int)
    for p, items in fails.items():
        for c in {c for c, _ in items}: by_check[c] += 1
    out = Path(a.out) if a.out else HERE / "runs" / C.now_pt().strftime("%Y-%m-%d_%H%M")
    out.mkdir(parents=True, exist_ok=True)
    rep = {"generated": C.stamp(), "source": a.sitemap or a.dir or a.md_dir, "config": cfg, "pages_checked": len(indexable),
           "pages_skipped": skipped, "pages_failing": len(fails), "failures_by_check": dict(by_check),
           "failures": {p: [{"check": c, "detail": m} for c, m in v] for p, v in sorted(fails.items())},
           "similar_pairs": sims, "stats": stats, "fingerprint": C.fingerprint(flat)}
    C.write_json(out / "report.json", rep)
    md = [f"# Page QA — {rep['source']}", "", f"Generated {rep['generated']} (PT). Checked {len(indexable)} indexable pages; "
          f"skipped {len(skipped)} (noindex/exempt). **{len(fails)} pages fail.**", "", "| check | pages failing |", "|---|---|"]
    md += [f"| {c} | {n} |" for c, n in sorted(by_check.items())] or ["| (none) | 0 |"]
    md.append("")
    for p, items in sorted(fails.items()):
        md.append(f"## {p}"); md += [f"- **{c}**: {m}" for c, m in items]; md.append("")
    md += ["## Per-page stats", "", "| page | unique words | inbound | hreflang | sourced dims |", "|---|---|---|---|---|"]
    md += [f"| {p} | {s['unique_words']} | {s['inbound']} | {','.join(s['hreflang']) or '-'} | {s.get('sourced_dimensions', 'n/a')} |" for p, s in sorted(stats.items())]
    (out / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"report: {out}/report.md")
    if not fails:
        return C.finish(False, f"all {len(indexable)} pages pass")
    state = HERE / "state" / "known_failures.json"
    if a.quiet_known and (C.read_json(state) or {}).get("fingerprint") == rep["fingerprint"]:
        return C.finish(False, f"{len(fails)} pages fail, same set as last wake (--quiet-known)")
    C.write_json(state, {"fingerprint": rep["fingerprint"], "at": rep["generated"], "count": len(flat)})
    return C.finish(True, f"{len(fails)}/{len(indexable)} pages fail: " + ", ".join(f"{c}={n}" for c, n in sorted(by_check.items())))


if __name__ == "__main__":
    sys.exit(main())
