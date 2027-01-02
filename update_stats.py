import json, math, os, re, sys, time, unicodedata, datetime as dt, statistics as st
from collections import defaultdict

SCHED = "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2.json"
m = lambda v: round(sum(v) / len(v), 2) if v else None


def season_str(d):
    y = d.year if d.month >= 10 else d.year - 1
    return f"{y}-{str(y + 1)[2:]}"


def floor_pct(vals, p):
    s = sorted(vals, reverse=True)
    return s[math.ceil(p * len(s) / 100 - 1e-9) - 1]


def retry(fn, tries=4):
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            print(f"try {i + 1} failed: {e}", file=sys.stderr)
            if i == tries - 1:
                raise
            time.sleep(10 * 3 ** i)


def fetch_log(season):
    from nba_api.stats.endpoints import leaguegamelog
    df = leaguegamelog.LeagueGameLog(
        season=season, player_or_team_abbreviation="P",
        season_type_all_star="Regular Season", timeout=25).get_data_frames()[0]
    return df.to_dict("records")


def fetch_sched():
    import requests
    r = requests.get(SCHED, timeout=30, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.nba.com/",
                                                 "Origin": "https://www.nba.com", "Accept": "application/json"})
    print("NBA schedule:", r.status_code, r.text[:80].replace("\n", " "), file=sys.stderr)
    return r.json()


UA = {"User-Agent": "Mozilla/5.0"}
BOX = "https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{}.json"


def parse_min(s):
    import re
    mm = re.match(r"PT(\d+)M([\d.]+)S", s or "")
    return int(mm[1]) + float(mm[2]) / 60 if mm else 0


def box_rows(j, gid, d):
    rows = []
    for side, oth in (("homeTeam", "awayTeam"), ("awayTeam", "homeTeam")):
        me, op = j[side]["teamTricode"], j[oth]["teamTricode"]
        mu = f"{me} vs. {op}" if side == "homeTeam" else f"{me} @ {op}"
        for p in j[side]["players"]:
            s = p["statistics"]
            rows.append(dict(PLAYER_ID=p["personId"], PLAYER_NAME=p["name"], TEAM_ABBREVIATION=me,
                             GAME_ID=gid, GAME_DATE=d, MATCHUP=mu, MIN=parse_min(s.get("minutes")),
                             PTS=s["points"], REB=s["reboundsTotal"], AST=s["assists"]))
    return rows


def fetch_cdn(sched, path="games_cache.json", budget=720):
    import requests
    from concurrent.futures import ThreadPoolExecutor
    cache = json.load(open(path)) if os.path.exists(path) else {}
    todo = [(str(g["gameId"]), g["gameDateEst"][:10]) for gd in sched["leagueSchedule"]["gameDates"]
            for g in gd["games"] if g["gameStatus"] == 3 and str(g["gameId"]).startswith("002")
            and str(g["gameId"]) not in cache]
    end = time.time() + budget

    def one(t):
        gid, d = t
        if time.time() > end:
            return gid, None
        try:
            j = retry(lambda: requests.get(BOX.format(gid), timeout=20, headers=UA).json(), 3)["game"]
            return gid, box_rows(j, gid, d)
        except Exception:
            return gid, None
    with ThreadPoolExecutor(8) as ex:
        for gid, rows in ex.map(one, todo):
            if rows:
                cache[gid] = rows
    print(f"cache: {len(cache)} games, {len(todo)} were new")
    with open(path + ".tmp", "w") as f:
        json.dump(cache, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    return [r for rows in cache.values() for r in rows]


ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/"
FIX = {"GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "WSH": "WAS", "UTAH": "UTA"}


def getj(url, tries=3):
    import requests

    def go():
        r = requests.get(url, timeout=30, headers=UA)
        print("GET", url[-70:], r.status_code, len(r.content), file=sys.stderr)
        r.raise_for_status()
        return r.json()
    return retry(go, tries)


def num(x):
    try:
        return float(x)
    except Exception:
        return 0.0


def espn_rows(j, eid, ld, h, aw):
    """ESPN game summary -> one row per player who played (same layout as the other sources)."""
    rows = []
    for tm in j["boxscore"]["players"]:
        tab = tm["team"]["abbreviation"]
        tab = FIX.get(tab, tab)
        home = tab == h
        mu = f"{tab} vs. {aw}" if home else f"{tab} @ {h}"
        for grp in tm["statistics"]:
            lab = grp["labels"]
            ix = {k: lab.index(k) for k in ("MIN", "PTS", "REB", "AST")}
            ix.update({k: lab.index(k) for k in ("STL", "BLK") if k in lab})
            for at in grp["athletes"]:
                st_ = at.get("stats") or []
                if not st_ or at.get("didNotPlay"):
                    continue
                rows.append(dict(PLAYER_ID=int(at["athlete"]["id"]), PLAYER_NAME=at["athlete"]["displayName"],
                                 TEAM_ABBREVIATION=tab, GAME_ID="002" + str(eid), GAME_DATE=ld, MATCHUP=mu,
                                 MIN=num(st_[ix["MIN"]]), PTS=int(num(st_[ix["PTS"]])),
                                 REB=int(num(st_[ix["REB"]])), AST=int(num(st_[ix["AST"]])),
                                 STL=int(num(st_[ix["STL"]])) if "STL" in ix else 0,
                                 BLK=int(num(st_[ix["BLK"]])) if "BLK" in ix else 0))
    return rows


def fill_recent(rows, now, days=3):
    """The SportsDataverse file can trail real games by hours or more. Add finished games that ESPN already
    lists but the file does not have yet. Returns (extra rows, number of games added)."""
    have = {r["GAME_ID"] for r in rows}
    today = dt.date.fromisoformat(et_iso(now.strftime("%Y-%m-%dT%H:%M:%SZ")))
    extra, added = [], 0
    for n in range(days + 1):
        d = today - dt.timedelta(days=n)
        try:
            events = getj(f"{ESPN}scoreboard?dates={d:%Y%m%d}", 2).get("events", [])
        except Exception as ex:
            print("recent scoreboard", d, "failed:", ex, file=sys.stderr)
            continue
        for e in events:
            eid = str(e.get("id"))
            try:
                if e.get("season", {}).get("type") != 2 or not e["status"]["type"]["completed"] or "002" + eid in have:
                    continue
                c = e["competitions"][0]["competitors"]
                side = {x["homeAway"]: FIX.get(x["team"]["abbreviation"], x["team"]["abbreviation"]) for x in c}
                got = espn_rows(getj(f"{ESPN}summary?event={eid}", 3), eid, et_iso(e["date"]), side["home"], side["away"])
            except Exception as ex:
                print("recent game", eid, "failed:", ex, file=sys.stderr)
                continue
            if got:
                extra += got
                have.add("002" + eid)
                added += 1
    print(f"recent games added from ESPN: {added}", file=sys.stderr)
    return extra, added


def fetch_espn(now, path="espn_cache.json", budget=720):
    from concurrent.futures import ThreadPoolExecutor
    y = int(season_str(now)[:4])
    d0, d1 = dt.date(y, 10, 1), now.date() + dt.timedelta(days=10)
    days = [d0 + dt.timedelta(n) for n in range((d1 - d0).days + 1)]

    def day(d):
        try:
            return getj(f"{ESPN}scoreboard?dates={d:%Y%m%d}", 2).get("events", [])
        except Exception as ex:
            print("scoreboard", d, "failed:", ex, file=sys.stderr)
            return None
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(day, days))
    if all(r is None for r in res):
        raise RuntimeError("ESPN scoreboard unreachable")
    seen, events = set(), []
    for r in res:
        for e in r or []:
            if e["id"] not in seen:
                seen.add(e["id"])
                events.append(e)
    games, done = [], []
    for e in events:
        if e.get("season", {}).get("type") != 2:
            continue
        c = e["competitions"][0]["competitors"]
        ab = lambda side: FIX.get(ab0 := next(x for x in c if x["homeAway"] == side)["team"]["abbreviation"], ab0)
        h, aw = ab("home"), ab("away")
        t = e["date"]
        ld = (dt.datetime.fromisoformat(t.replace("Z", "+00:00")) - dt.timedelta(hours=6)).date().isoformat()
        fin = e["status"]["type"]["completed"]
        games.append({"gameId": "002" + str(e["id"]), "gameStatus": 3 if fin else 1, "gameDateTimeUTC": t,
                      "homeTeam": {"teamTricode": h}, "awayTeam": {"teamTricode": aw}})
        if fin:
            done.append((str(e["id"]), ld, h, aw))
    sched = {"leagueSchedule": {"gameDates": [{"games": games}]}}
    cache = json.load(open(path)) if os.path.exists(path) else {}
    todo = [t for t in done if t[0] not in cache]
    end = time.time() + budget

    def one(t):
        eid, ld, h, aw = t
        if time.time() > end:
            return eid, None
        try:
            return eid, espn_rows(getj(f"{ESPN}summary?event={eid}", 3), eid, ld, h, aw)
        except Exception as ex:
            print("game", eid, "failed:", ex, file=sys.stderr)
            return eid, None
    with ThreadPoolExecutor(6) as ex:
        for eid, rows in ex.map(one, todo):
            if rows:
                cache[eid] = rows
    print(f"espn cache: {len(cache)} games, {len(todo)} were new")
    with open(path + ".tmp", "w") as f:
        json.dump(cache, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    return sched, [r for rows in cache.values() for r in rows]


SDV = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download/espn_nba_player_boxscores/player_box_{}.csv"


def et_iso(t):
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return t[:10]


def et_date(d, g):
    t = g(d, "game_date_time") or ""
    if t.endswith("Z") or "+00" in t:
        try:
            from zoneinfo import ZoneInfo
            return dt.datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York")).date().isoformat()
        except Exception:
            pass
    return str(g(d, "game_date"))[:10]


def parse_sdv(text):
    import csv, io
    rd = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not rd:
        return []
    print("CSV rows:", len(rd), "columns:", list(rd[0].keys())[:70], file=sys.stderr)
    if "steals" not in rd[0] or "blocks" not in rd[0]:
        print("WARNING: the box-score file has no steals/blocks columns; they will show as 0", file=sys.stderr)
    g = lambda d, *ks: next((d[k] for k in ks if d.get(k) not in (None, "", "NA")), None)
    fx = lambda a: FIX.get(a, a)
    seen, base, teams = set(), [], defaultdict(set)
    for d in rd:
        if str(g(d, "season_type")) not in ("2", "2.0"):
            continue
        if str(g(d, "did_not_play") or "").upper() in ("TRUE", "T", "1"):
            continue
        mins = num(g(d, "minutes"))
        pid, gid = g(d, "athlete_id"), re.sub(r"\.0+$", "", str(g(d, "game_id") or ""))
        if mins <= 0 or not pid or not gid or (gid, pid) in seen:
            continue
        seen.add((gid, pid))
        tm = fx(g(d, "team_abbreviation"))
        teams[gid].add(tm)
        base.append((d, g, gid, pid, tm, mins))
    rows = []
    for d, g_, gid, pid, tm, mins in base:
        op = next((t for t in teams[gid] if t != tm), None)
        if not op:
            continue
        home = str(g_(d, "home_away") or "").lower() == "home"
        rows.append(dict(PLAYER_ID=int(float(pid)), PLAYER_NAME=g_(d, "athlete_display_name", "athlete_short_name"),
                         TEAM_ABBREVIATION=tm, GAME_ID="002" + str(gid), GAME_DATE=et_date(d, g_),
                         MATCHUP=f"{tm} vs. {op}" if home else f"{tm} @ {op}", MIN=mins,
                         PTS=int(num(g_(d, "points"))), REB=int(num(g_(d, "rebounds"))),
                         AST=int(num(g_(d, "assists"))),
                         STL=int(num(g_(d, "steals"))), BLK=int(num(g_(d, "blocks")))))
    return rows


def fetch_sdv(now):
    import requests
    yr = int(season_str(now)[:4]) + 1

    def go():
        r = requests.get(SDV.format(yr), timeout=120, headers=UA)
        print("GET player_box", yr, r.status_code, len(r.content), file=sys.stderr)
        r.raise_for_status()
        return r.content.decode("utf-8", "replace")
    return parse_sdv(retry(go, 3))


NEXT_FAILED = []   # Eastern dates whose ESPN schedule lookup failed on this run


def keep_old_schedule(out, failed, path="data.json"):
    """If ESPN failed for a day, keep that day's games from the previous data.json so Today and Tomorrow never vanish."""
    if not failed:
        return 0
    try:
        old = json.load(open(path)).get("schedule", [])
    except Exception:
        return 0
    have = {(g["date"], g["home"], g["away"]) for g in out.get("schedule", [])}
    keep = [g for g in old if g.get("date") in failed and (g["date"], g["home"], g["away"]) not in have]
    out["schedule"] = sorted(out.get("schedule", []) + keep, key=lambda x: x["utc"])
    print(f"kept {len(keep)} games from the previous schedule for days that failed to load", file=sys.stderr)
    return len(keep)


def fetch_next(now):
    games = []
    today = dt.date.fromisoformat(et_iso(now.strftime("%Y-%m-%dT%H:%M:%SZ")))   # ESPN's scoreboard days are US Eastern
    for n in range(8):
        d = today + dt.timedelta(n)
        try:
            evs = getj(f"{ESPN}scoreboard?dates={d:%Y%m%d}", 2).get("events", [])
        except Exception as ex:
            print("next-game lookup failed:", d, ex, file=sys.stderr)
            NEXT_FAILED.append(d.isoformat())
            continue
        for e in evs:
            if e.get("season", {}).get("type") != 2 or e["status"]["type"]["completed"]:
                continue
            c = e["competitions"][0]["competitors"]
            ab = {x["homeAway"]: FIX.get(x["team"]["abbreviation"], x["team"]["abbreviation"]) for x in c}
            games.append({"gameId": "002" + str(e["id"]), "gameStatus": 1, "gameDateTimeUTC": e["date"],
                          "homeTeam": {"teamTricode": ab["home"]}, "awayTeam": {"teamTricode": ab["away"]}})
    return {"leagueSchedule": {"gameDates": [{"games": games}]}}


def norm_name(n):
    n = unicodedata.normalize("NFKD", str(n or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", "", n.replace("-", " ")).strip()


def fetch_odds_api(key, now):
    import requests
    base = "https://api.the-odds-api.com/v4/sports/basketball_nba"
    r = requests.get(base + "/events", params={"apiKey": key}, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Odds API events: HTTP {r.status_code} {r.text[:60]}")
    evs = []
    for e in r.json():
        t = dt.datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00"))
        if -2 * 3600 <= (t - now).total_seconds() <= 30 * 3600:
            evs.append(e)
    out = {}
    for e in evs[:16]:
        r = requests.get(f"{base}/events/{e['id']}/odds", timeout=30, params={
            "apiKey": key, "regions": "us", "markets": "player_points_rebounds_assists",
            "bookmakers": "draftkings,fanduel", "oddsFormat": "american"})
        if not r.ok:
            raise RuntimeError(f"Odds API odds: HTTP {r.status_code} {r.text[:60]}")
        books = {b["key"]: b for b in r.json().get("bookmakers", [])}
        for bk in ("draftkings", "fanduel"):
            for m in (books.get(bk) or {}).get("markets", []):
                if m.get("key") != "player_points_rebounds_assists":
                    continue
                for o in m.get("outcomes", []):
                    if o.get("point") is not None:
                        out.setdefault(norm_name(o.get("description") or o.get("name")), float(o["point"]))
    print(f"Odds API: {len(evs)} games today, {len(out)} PRA lines", file=sys.stderr)
    if not out:
        raise RuntimeError(f"Odds API: no PRA lines ({len(evs)} games in next 30h)")
    return out


# ---- PropLine: DraftKings and FanDuel PRA lines (key in PROPLINE_API_KEY) ----
BASE = "https://api.prop-line.com/v1"
SPORT = "basketball_nba"
MARKET = "player_points_rebounds_assists"
PREFERRED = ["draftkings", "fanduel"]   # the only books used, in this order of preference
ALLOWED_BOOKS = set(PREFERRED)
DFS_BOOKS = {"prizepicks", "underdog", "sleeper", "dabble", "pick6"}  # pick'em apps: not two-way sportsbook prices


def api_get(path, key, params=None, tries=4):
    """GET with retries. 429/5xx honour Retry-After; 401/403/404 fail immediately with a clear message."""
    import requests
    last = None
    for i in range(tries):
        try:
            r = requests.get(BASE + path, params=params, timeout=30,
                             headers={"X-API-Key": key, "Accept": "application/json", "User-Agent": "pra-lines/1.0"})
        except requests.RequestException as e:
            last = str(e)[:120]
            time.sleep(2 ** i * 2)
            continue
        meta = {k: r.headers.get(k) for k in ("X-Daily-Limit", "X-Daily-Used", "X-Daily-Remaining")}
        print(f"GET {path} -> {r.status_code} {meta}", file=sys.stderr)
        if r.status_code == 200:
            return r.json(), meta
        if r.status_code in (429, 502, 503, 504):
            last = f"HTTP {r.status_code} {r.text[:80]!r}"
            try:
                wait = float(r.headers.get("Retry-After") or 2 ** i * 2)
            except ValueError:
                wait = 2 ** i * 2
            time.sleep(min(wait, 60))
            continue
        raise RuntimeError(f"PropLine HTTP {r.status_code}: {r.text[:160]!r}")
    raise RuntimeError(f"PropLine unreachable after {tries} tries ({last})")


def events_from(j):
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for k in ("events", "data"):
            if isinstance(j.get(k), list):
                return j[k]
        if "bookmakers" in j:
            return [j]
    return []


SEEN = {}   # every line and price received, for add_odds


def parse_events(events, retrieved_at):
    """Event objects (the-odds-api style) -> one record per event/book/player/line with Over and Under prices."""
    recs = {}
    for ev in events:
        eid = str(ev.get("id") or "")
        for bk in ev.get("bookmakers") or []:
            bkey = str(bk.get("key") or "").lower()
            if bkey not in ALLOWED_BOOKS:
                continue
            for m in bk.get("markets") or []:
                if m.get("key") != MARKET or m.get("line_type") == "milestone":
                    continue
                group = {}
                for o in m.get("outcomes") or []:
                    side = str(o.get("name") or "").lower()
                    player = o.get("description")
                    if side not in ("over", "under") or not player or o.get("point") is None:
                        continue
                    try:
                        pt = float(o["point"])
                    except (TypeError, ValueError):
                        continue
                    g = group.setdefault((norm_name(player), pt), {
                        "player": player, "player_id": o.get("player_id"), "team": o.get("player_team"),
                        "line": pt, "over_price": None, "under_price": None})
                    g[side + "_price"] = o.get("price")
                for g in group.values():
                    recs[(eid, bkey, norm_name(g["player"]), g["line"])] = {
                        "event_id": eid, "home_team": ev.get("home_team"), "away_team": ev.get("away_team"),
                        "commence_time": ev.get("commence_time"), "book": bkey, "book_title": bk.get("title") or bkey,
                        "dfs": bkey in DFS_BOOKS, "market": MARKET, "line_type": m.get("line_type") or "unknown",
                        "last_update": m.get("last_update"), "retrieved_at": retrieved_at, **g}
    SEEN.update(recs)
    return list(recs.values())


def _implied(price):
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None
    return 100 / (p + 100) if p > 0 else -p / (-p + 100)


def _balance(rec):
    a, b = _implied(rec.get("over_price")), _implied(rec.get("under_price"))
    return abs((a if a is not None else b if b is not None else 0) - 0.5) if (a is not None or b is not None) else 9


def main_lines(recs):
    """One main line per event/book/player: the book's own 'main' row, else the most balanced two-way price."""
    groups = {}
    for r in recs:
        groups.setdefault((r["event_id"], r["book"], norm_name(r["player"])), []).append(r)
    out = []
    for rows in groups.values():
        mains = [r for r in rows if r["line_type"] == "main"] or rows
        out.append(min(mains, key=_balance))
    return out


def _et_date(t):
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.fromisoformat(str(t).replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        return str(t)[:10]


def _rank(r):
    if r["book"] in PREFERRED:
        return PREFERRED.index(r["book"])
    return 50 if not r["dfs"] else 99


def primary_lines(recs):
    """Per player: the line from the first available book in PREFERRED order, for each game date (US Eastern).
    Returns {normalized name: {"line","book","books","over_price","under_price" (earliest date),
                               "by_date": {date: {"line","book","books","over_price","under_price"}}}}"""
    per = {}
    for r in main_lines(recs):
        per.setdefault(norm_name(r["player"]), {}).setdefault(_et_date(r.get("commence_time")), []).append(r)
    out = {}
    for k, days in per.items():
        by = {}
        for d, rows in days.items():
            r = min(rows, key=_rank)
            by[d] = {"line": r["line"], "book": r["book_title"], "books": len({x["book"] for x in rows}),
                     "over_price": r["over_price"], "under_price": r["under_price"],
                     "per_book": {x["book"]: {"line": x["line"], "over_price": x["over_price"], "under_price": x["under_price"]}
                                  for x in rows}}
        out[k] = dict(by[min(by)], by_date=by)
    return out


def fetch_all(key, now=None):
    """Returns (records, notes). Bulk call first (1 request); per-event fallback if the bulk reply has no PRA rows."""
    now = now or dt.datetime.now(dt.timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    notes = []
    j, meta = api_get(f"/sports/{SPORT}/odds", key, {"markets": MARKET})
    recs = parse_events(events_from(j), stamp)
    if meta.get("X-Daily-Remaining"):
        notes.append(f"requests left today: {meta['X-Daily-Remaining']}")
    if recs:
        return recs, notes
    notes.append("bulk reply had no PRA rows; trying per-event")
    evs, _ = api_get(f"/sports/{SPORT}/events", key)
    n = 0
    for e in events_from(evs):
        try:
            t = dt.datetime.fromisoformat(str(e["commence_time"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if not -2 * 3600 <= (t - now).total_seconds() <= 36 * 3600 or n >= 16:
            continue
        n += 1
        try:
            ej, _ = api_get(f"/sports/{SPORT}/events/{e['id']}/odds", key, {"markets": MARKET})
        except RuntimeError as ex:
            notes.append(f"event {e.get('id')}: {ex}")
            continue
        recs += parse_events(events_from(ej) or [ej], stamp)
    if not recs:
        notes.append("no PRA lines posted yet (books usually post a day ahead)")
    return recs, notes


STAT_MARKETS = {"pts": "player_points", "reb": "player_rebounds", "ast": "player_assists"}


def add_stat_lines(players, now):
    """Points, rebounds and assists lines, saved as p["mk"][stat][date] = {"dk", "fd"}."""
    global MARKET
    key = os.environ.get("PROPLINE_API_KEY", "").strip()
    if not key:
        return
    pra = MARKET
    for stat, market in STAT_MARKETS.items():
        try:
            MARKET = market
            recs, notes = fetch_all(key, now)
            best = primary_lines(recs)
            for p in players:
                v = best.get(norm_name(p["name"]))
                if v:
                    p.setdefault("mk", {})[stat] = {
                        d: {s: x["per_book"][b]["line"] for s, b in (("dk", "draftkings"), ("fd", "fanduel")) if b in x["per_book"]}
                        for d, x in v["by_date"].items()}
            print(f"{stat} lines: {len(best)}; {'; '.join(notes)}")
        except Exception as e:
            print(f"{stat} lines failed: {str(e)[:150]}", file=sys.stderr)
        finally:
            MARKET = pra


def add_odds(players, now):
    """p["od"][stat][date][dk|fd][line] = [over price, under price]."""
    stats = {"player_points_rebounds_assists": "pra", **{m: s for s, m in STAT_MARKETS.items()}}
    limit = (now + dt.timedelta(days=10)).date().isoformat()
    found = {}
    for r in SEEN.values():
        stat, date = stats.get(r["market"]), _et_date(r.get("commence_time"))
        book = {"draftkings": "dk", "fanduel": "fd"}.get(r["book"])
        if stat and book and date <= limit and (r["over_price"] or r["under_price"]):
            d = found.setdefault(norm_name(r["player"]), {}).setdefault(stat, {}).setdefault(date, {})
            d.setdefault(book, {})[f'{r["line"]:g}'] = [r["over_price"], r["under_price"]]
    for p in players:
        if norm_name(p["name"]) in found:
            p["od"] = found[norm_name(p["name"])]
    rows = [b for p in found.values() for s in p.values() for d in s.values() for b in d.values()]
    print(f"odds saved for {len(found)} players; {sum(len(b) > 1 for b in rows)} of {len(rows)} have alternate lines")


def add_injuries(players):
    """Marks p["inj"] with the status from ESPN's unofficial injury feed."""
    try:
        import requests
        j = requests.get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries", timeout=30).json()
        found = {norm_name(i["athlete"]["displayName"]): i.get("status", "")
                 for t in j["injuries"] for i in t.get("injuries", [])}
        n = 0
        for p in players:
            s = found.get(norm_name(p["name"]))
            if s:
                p["inj"] = s
                n += 1
        print(f"injuries matched: {n} of {len(found)}")
    except Exception as e:
        print(f"injuries failed: {str(e)[:150]}", file=sys.stderr)


def get_lines(now):
    """Returns ({normalized name: line or {"line","book","books"}}, source label, [problems])."""
    status = []
    pk = os.environ.get("PROPLINE_API_KEY", "").strip()
    if pk:
        try:
            recs, notes = fetch_all(pk, now)
            best = primary_lines(recs)
            if best:
                print(f"PropLine: {len(recs)} lines from {len({r['book'] for r in recs})} books; {'; '.join(notes)}")
                return best, "PropLine (DraftKings, FanDuel)", status
            status.append("PropLine: no PRA lines returned (" + "; ".join(notes)[:150] + ")")
        except Exception as e:
            status.append(str(e)[:200])
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if key:
        try:
            return fetch_odds_api(key, now), "DraftKings/FanDuel (The Odds API)", status
        except Exception as e:
            status.append(str(e)[:200])
    return {}, None, status


def build(rows, sched, season, now):
    R = []
    for r in rows:
        mins = float(r["MIN"] or 0)
        if mins <= 0:
            continue
        R.append(dict(id=int(r["PLAYER_ID"]), name=r["PLAYER_NAME"], team=r["TEAM_ABBREVIATION"],
                      gid=r["GAME_ID"], date=str(r["GAME_DATE"])[:10], home=" vs. " in r["MATCHUP"],
                      opp=r["MATCHUP"].split()[-1], min=mins, pts=r["PTS"], reb=r["REB"], ast=r["AST"], stl=int(r.get("STL") or 0), blk=int(r.get("BLK") or 0),
                      pra=r["PTS"] + r["REB"] + r["AST"]))
    tdates, allowed = defaultdict(set), defaultdict(float)
    for x in R:
        tdates[x["team"]].add(x["date"])
        allowed[(x["gid"], x["opp"])] += x["pra"]  # PRA the opp's defense gave up this game
    tl = defaultdict(list)
    for (_, o), v in allowed.items():
        tl[o].append(v)
    ta = {t: m(v) for t, v in tl.items()}
    order = sorted(ta, key=lambda t: -ta[t])
    teams = {t: {"allowed": ta[t], "rank": i + 1} for i, t in enumerate(order)}
    rest = {}
    for t, ds in tdates.items():
        ds = sorted(ds)
        for i, d in enumerate(ds):
            rest[(t, d)] = None if i == 0 else (dt.date.fromisoformat(d) - dt.date.fromisoformat(ds[i - 1])).days - 1
    nxt = {}
    for gd in (sched or {}).get("leagueSchedule", {}).get("gameDates", []):
        for g in gd["games"]:
            if g["gameStatus"] == 1 and str(g["gameId"]).startswith("002"):
                h, a, t = g["homeTeam"]["teamTricode"], g["awayTeam"]["teamTricode"], g["gameDateTimeUTC"]
                for me, op, ih in ((h, a, True), (a, h, False)):
                    if me and op and (me not in nxt or t < nxt[me][0]):
                        nxt[me] = (t, {"opp": op, "home": ih, "date": et_iso(t), "utc": t})
    sch = []
    for gd in (sched or {}).get("leagueSchedule", {}).get("gameDates", []):
        for g in gd["games"]:
            if g["gameStatus"] == 1 and str(g["gameId"]).startswith("002"):
                h_, a_, t_ = g["homeTeam"]["teamTricode"], g["awayTeam"]["teamTricode"], g["gameDateTimeUTC"]
                if h_ and a_:
                    sch.append({"utc": t_, "date": et_iso(t_), "home": h_, "away": a_})
    sch.sort(key=lambda x: x["utc"])
    last_day = (dt.date.fromisoformat(et_iso(now.strftime("%Y-%m-%dT%H:%M:%SZ"))) + dt.timedelta(days=2)).isoformat()
    sch = [x for x in sch if x["date"] <= last_day]   # today, tomorrow and the day after (Eastern)
    by = defaultdict(list)
    for x in sorted(R, key=lambda x: x["date"]):
        by[x["id"]].append(x)
    P = []
    for pid, g in by.items():
        if not g:
            continue
        v = [x["pra"] for x in g]
        rs = [rest[(x["team"], x["date"])] for x in g]
        def sub(a):
            return {"avg": m(a), "n": len(a)} if len(a) >= 5 else None
        t = g[-1]["team"]
        P.append(dict(
            id=pid, name=g[0]["name"], team=t, gp=len(g), avg=m(v), med=st.median(v),
            f90=floor_pct(v, 90),
            l5=m(v[-5:]), l10=m(v[-10:]), min=m([x["min"] for x in g]), l5min=m([x["min"] for x in g[-5:]]),
            sd=round(st.stdev(v), 2) if len(v) > 1 else 0.0, mn=min(v), mx=max(v),
            home=m([x["pra"] for x in g if x["home"]]), away=m([x["pra"] for x in g if not x["home"]]),
            b2b=sub([x["pra"] for x, r in zip(g, rs) if r == 0]),
            r2=sub([x["pra"] for x, r in zip(g, rs) if r is not None and r >= 2]),
            next=nxt.get(t, (0, None))[1], pra=v,
            f85=floor_pct(v, 85), pts=m([x["pts"] for x in g]), reb=m([x["reb"] for x in g]), ast=m([x["ast"] for x in g]),
            stl=m([x["stl"] for x in g]), blk=m([x["blk"] for x in g]),
            gl=[[x["date"], x["opp"], int(x["home"]), round(x["min"]), x["pts"], x["reb"], x["ast"], x["stl"], x["blk"]] for x in g] if m(v) >= 8 else []))
    P.sort(key=lambda p: -p["avg"])
    return {"season": season, "updated": now.strftime("%Y-%m-%d %H:%M UTC"), "players": P, "teams": teams,
            "through": max((x["date"] for x in R), default=None), "schedule": sch}


# Saves each shown Lean and Pred before tip-off, then grades it from the game logs (results.json).
# Runs the page's own formulas with Node, so there is only one copy of them.
RECORD_JS = r'''
const fs = require('fs'), vm = require('vm');
const html = fs.readFileSync('index.html', 'utf8');
const js = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join('\n');
const el = () => new Proxy({ style: {}, classList: { toggle() {}, add() {}, remove() {} }, value: '', innerHTML: '' }, { get: (t, k) => k in t ? t[k] : () => {} });
const E = {};
const c = { console, Option: function () {}, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  document: { getElementById: i => E[i] || (E[i] = el()), addEventListener() {}, querySelector: el, querySelectorAll: () => [], documentElement: el(), body: el() },
  window: { addEventListener() {} }, addEventListener() {}, setInterval() {}, setTimeout() {}, fetch: () => new Promise(() => {}),
  location: { hostname: 'x', pathname: '/' }, navigator: {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };
vm.createContext(c);
vm.runInContext(js, c);
c.data = JSON.parse(fs.readFileSync('data.json'));
c.R = fs.existsSync('results.json') ? JSON.parse(fs.readFileSync('results.json')) : {};
vm.runInContext(`
apply(data, true);
const now = Date.now(), all = D.players;
const soon = games().filter(g => { const t = Date.parse(g.utc); return t > now && t - now < 36 * 36e5 });
for (const k of ['pra', 'pts', 'reb', 'ast']) {
  K = 'pra'; D.players = all; env(); const view = k == 'pra' ? all : statPlayers(k);
  K = k; FULL = k == 'pra' ? null : all; D.players = view; OD = null;
  for (const g of soon) for (const p of view) {
    if (p.team != g.home && p.team != g.away) continue;
    const nx = { opp: p.team == g.home ? g.away : g.home, home: p.team == g.home, utc: g.utc, date: g.date };
    const shown = awardOK(p), base = { id: p.id, name: p.name, stat: k, date: g.date, res: null };
    for (const book of ['dk', 'fd']) {
      BK = book; const key = [g.date, p.id, k, book].join('|'), lf = lineFor(p, g), r = shown && lf ? lean(p, lf.l, nx) : null;
      if (r && r.s == 2) R[key] = { ...base, type: 'lean', m: 2, book, side: r.v, line: lf.l }; else delete R[key];
    }
    const key = [g.date, p.id, k, 'pred'].join('|'), line = shown && (hasAny(p, g.date) || p.lines_by_date?.[g.date]), v = line ? predLeg(p, nx).v : null;
    if (v != null) R[key] = { ...base, type: 'pred', line: v }; else delete R[key];
  }
  D.players = all; FULL = null; OD = null;
}
for (const [k, x] of Object.entries(R)) if (x.type == 'lean' && x.m != 2) delete R[k];  // drop picks from the old formula
const byId = new Map(all.map(p => [p.id, p]));
for (const x of Object.values(R)) {
  if (x.res) continue;
  const p = byId.get(x.id); if (!p) continue;
  const log = glog(p).find(y => y.d == x.date);
  if (!log) { if (all.some(q => q.team == p.team && glog(q).some(y => y.d == x.date))) x.res = 'dnp'; continue; }
  const a = log[{ pra: 'pra', pts: 'p', reb: 'r', ast: 'a' }[x.stat]];
  x.actual = a;
  x.res = x.type == 'pred' ? (a >= x.line ? 'win' : 'loss') : a == x.line ? 'push' : (a > x.line) == (x.side == 'Over') ? 'win' : 'loss';
}
`, c);
fs.writeFileSync('results.json', JSON.stringify(c.R));
const v = Object.values(c.R);
console.log(`tracked ${v.length}, graded ${v.filter(x => x.res).length}`);
'''


def record_results():
    try:
        import subprocess
        r = subprocess.run(["node", "-"], input=RECORD_JS, text=True, capture_output=True, timeout=300)
        print(r.stdout.strip() if r.returncode == 0 else "tracking failed: " + r.stderr.strip()[-300:])
    except Exception as e:
        print(f"tracking failed: {str(e)[:150]}", file=sys.stderr)


def _add_snapshot(store, d, when):
    """Adds one data.json snapshot's lines, only for games that had not started at `when` (a UTC datetime)."""
    tips = {(t, g.get("date")): g.get("utc") for g in d.get("schedule", []) for t in (g.get("home"), g.get("away"))}
    for p in d.get("players", []):
        for stat, days in {"pra": p.get("lines_by_date") or {}, **(p.get("mk") or {})}.items():
            for day, v in days.items():
                tip = tips.get((p.get("team"), day))
                if not tip or dt.datetime.fromisoformat(tip.replace("Z", "+00:00")) <= when:
                    continue
                od = ((p.get("od") or {}).get(stat) or {}).get(day) or {}
                for book in ("dk", "fd"):
                    if v.get(book) is not None:
                        price = (od.get(book) or {}).get(f"{v[book]:g}") or [None, None]
                        store.setdefault(f'{day}|{p["id"]}|{stat}', {})[book] = [v[book], *price]


def archive_lines():
    """lines.json keeps the last pre-game line of every player, for testing the Lean. The first run reads git history."""
    try:
        import subprocess

        def git(*a):
            return subprocess.run(["git", *a], capture_output=True, text=True, timeout=120).stdout

        if os.path.exists("lines.json"):
            with open("lines.json") as f:
                store = json.load(f)
        else:
            store = {}
            git("fetch", "--unshallow", "--quiet")
            for row in git("log", "--reverse", "--format=%H %cI", "--", "data.json").split("\n"):
                try:
                    rev, when = row.split()
                    _add_snapshot(store, json.loads(git("show", f"{rev}:data.json")), dt.datetime.fromisoformat(when))
                except Exception:
                    continue
        with open("data.json") as f:
            _add_snapshot(store, json.load(f), dt.datetime.now(dt.timezone.utc))
        with open("lines.json", "w") as f:
            json.dump(store, f, separators=(",", ":"))
        days = sorted({k.split("|")[0] for k in store})
        print(f"lines archive: {len(store)} player lines over {len(days)} game days")
    except Exception as e:
        print(f"lines archive failed: {str(e)[:150]}", file=sys.stderr)


def main():
    now = dt.datetime.now(dt.timezone.utc)
    season = season_str(now)
    sched, rows, recent_added = {}, [], 0
    try:
        rows = fetch_sdv(now)
        if rows:
            sched = fetch_next(now)
            try:
                extra, recent_added = fill_recent(rows, now)
                rows += extra
            except Exception as e:
                print("recent-games fill failed:", e, file=sys.stderr)
    except Exception as e:
        print("SportsDataverse route failed:", e, file=sys.stderr)
    if not rows:
        try:
            sched, rows = fetch_espn(now)
        except Exception as e:
            print("ESPN route failed:", e, file=sys.stderr)
    if not rows:
        try:
            sched = retry(fetch_sched, 2)
            rows = fetch_cdn(sched)
        except Exception as e:
            print("NBA CDN route failed:", e, file=sys.stderr)
    if not rows:
        try:
            rows = retry(lambda: fetch_log(season), 2)
        except Exception as e:
            sys.exit(f"ERROR: no data source reachable, data.json left unchanged ({e})")
    if not rows:
        sys.exit("ERROR: no game data yet for " + season + "; data.json left unchanged")
    out = build(rows, sched, season, now)
    out["recent_games_added"] = recent_added
    keep_old_schedule(out, set(NEXT_FAILED))
    add_injuries(out["players"])
    try:
        lines, src, status = get_lines(now)
    except Exception as e:
        lines, src, status = {}, None, [str(e)[:120]]
    if lines:
        n = 0
        for p in out["players"]:
            v = lines.get(norm_name(p["name"]))
            if v is not None:
                if isinstance(v, dict):
                    p["line"], p["line_book"], p["line_books"] = v["line"], v["book"], v["books"]
                    if v.get("by_date"):
                        p["lines_by_date"] = {
                            d: {k: val for k, val in {
                                "line": x["line"], "book": x["book"],
                                "dk": (x["per_book"].get("draftkings") or {}).get("line"),
                                "fd": (x["per_book"].get("fanduel") or {}).get("line")}.items() if val is not None}
                            for d, x in v["by_date"].items()
                            if d <= (now + dt.timedelta(days=10)).date().isoformat()}   # drop far-off dates
                else:
                    p["line"] = v
                n += 1
        out["lines_source"], out["lines_count"] = src, n
        add_stat_lines(out["players"], now)
        add_odds(out["players"], now)
        print(f"lines matched: {n} of {len(lines)} ({src})")
        if n == 0:
            status.append("lines found but no player names matched, e.g. " + ", ".join(list(lines)[:3]))
    if status and not out.get("lines_count"):
        out["lines_status"] = "; ".join(status)
        print("WARNING: no lines:", out["lines_status"], file=sys.stderr)
    with open("data.json.tmp", "w") as f:
        json.dump(out, f, separators=(",", ":"))
    os.replace("data.json.tmp", "data.json")
    print("OK", len(out["players"]), "players")
    record_results()
    archive_lines()


if __name__ == "__main__":
    main()
