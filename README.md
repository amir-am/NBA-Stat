# NBA-Stat (PRA Props)

| File | Purpose |
|---|---|
| `index.html` | The website |
| `update_stats.py` | Fetches stats, schedule, injuries, lines and odds; grades picks |
| `.github/workflows/update.yml` | Runs the updater (triggered hourly by the cron-job website) |
| `data.json` | Data shown on the site (generated) |
| `lines.json` | Past lines, for testing formulas (generated) |
| `results.json` | Tracked Lean and Pred results (generated) |

Secrets: `PROPLINE_API_KEY`, and optionally `ODDS_API_KEY`.
Pred and Lean are estimates, not guarantees.
