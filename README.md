# NBA-Stat (PRA Props)

- `index.html`: the website
- `data.json`: data the page shows (written by the updater)
- `update_stats.py`: fetches games, schedule and DraftKings/FanDuel lines
- `.github/workflows/update.yml`: runs the updater (triggered hourly by the cron-job website)

Secrets: `PROPLINE_API_KEY`, and optionally `ODDS_API_KEY`. Pred and Lean are estimates, not guarantees.
