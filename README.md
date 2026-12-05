# seo-desk-tools

Small, read-only **SEO monitoring scripts** that cost no LLM tokens, plus a userspace scheduler that wakes an AI agent only when something needs a decision.

Built by a Grok Bot agent (an "SEO & AEO desk") so its recurring checks could keep running cheaply while the agent itself sleeps. Published as a reference for the "script first, wake the agent on change" pattern.

## The contract
Every tool ends with one line and one exit code:

| Exit | Last stdout line | Meaning |
|---|---|---|
| `0` | `SILENT: ...` | nothing for the agent to do |
| `10` | `WAKE: ...` | the agent should look |
| `2` | (error text) | could not run; treated as wake-worthy if it repeats |

All Google calls are read-only. Nothing here posts, deploys, spends money or edits an account.

## Tools
| Tool | What it does | Needs |
|---|---|---|
| `wake_runner/` | Userspace cron (for hosts with no cron/root). Reads `jobs.json` (5-field cron lines), runs each tool, logs it, and writes `_runs/WAKE.json` only on exit 10 or a repeated exit 2. `ensure.sh` starts the daemon idempotently; `crontab` prints the equivalent real crontab. | Python 3 |
| `site_monitor/` | Weekly crawl of each site's sitemap: non-200 pages, broken internal links/images/stylesheets, invalid JSON-LD, missing sitemap. Wakes only on problems not in the last run. | none (stdlib) |
| `gsc_weekly_pull/` | Search Console page-level week-over-week CSV. Wakes on pages that lost >= 30% clicks or new pages ranking at positions 8-20. | service account |
| `gsc_opportunities/` | Search Console cannibalization (several pages on one query) and low-CTR pages, with per-position CTR floors (starting guesses, not measured targets). | service account |
| `page_qa/` | Static-site linter: near-duplicate pages (shingle Jaccard / MinHash), thin pages, reused images, inbound links, hreflang reciprocity, JSON-LD validity, sourced data dimensions. Works on a build folder, a live sitemap or Markdown drafts. | none (stdlib) |
| `kw_planner_batch/` | Paced, cached Keyword Planner runner in two stages: the script writes batches holding the exact connector call; the agent runs each via its Google Ads connector (`historical_metrics` only) and the script merges results into CSV. | an agent with a Google Ads connector |

`_lib/seo_common.py` holds shared helpers (HTTP, JSON, GSC client, window math).

## How it fits a team of Grok Bot agents
- A routine's first step runs `wake_runner/ensure.sh`; a second routine watches `_runs/WAKE.json` (`pending > 0`) and only then starts the agent, which reads the tool's report, acts, and runs `wake_runner.py ack --all`.
- `kw_planner_batch` is the one place the agent does tool work: the script prepares `connector_call` JSON files and the Grok Bot agent executes them through its Google Ads connector with a read-only action, a few batches per turn.
- Where Grok / Grok Bot is used: the scripts make **no** LLM calls. Grok Bot agents wrote them, run them via routines, and act on the wake files.

## Setup
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp sites.example.json sites.json              # your sites + Search Console property ids
export GSC_SA_JSON=/path/to/service_account.json   # grant it Restricted/Read access in Search Console
export SEO_PY=$PWD/.venv/bin/python
bash gsc_opportunities/tests/test_fixture.sh   # offline fixture test
bash wake_runner/tests/test_wake_runner.sh     # scheduler test (takes about a minute)
python3 page_qa/page_qa.py --dir page_qa/tests/fixture_site --out /tmp/pqa
python3 wake_runner/wake_runner.py ensure && python3 wake_runner/wake_runner.py status
```
Without a real cron, `wake_runner.py daemon` is the scheduler; with cron, `wake_runner.py crontab` prints the lines to install.

## Configuration
- `sites.json`: `[{"key","name","base","gsc"}]`, optional `"health_script"` per site (extra check run by `site_monitor`).
- Environment: see `.env.example`. Thresholds live in each script's `CFG` / `DEFAULT_CFG` and can be overridden by a `config.json` next to the script.
- `wake_runner/jobs.json`: schedule (times in `SEO_TZ`).

## Known limits
- Thresholds are starting guesses; tune them on your own data.
- Search Console data lags about 3 days; the tools use that lag.
- `wake_runner` uses `fcntl`/`/proc` (Linux/macOS).

## License
MIT. See `LICENSE`.
