"""Offline tests (fake server). Run: python test_propline_lines.py
These prove the parsing/retry logic only. They do NOT prove the real PropLine API behaves this way."""
import datetime as dt, json, os, sys, types, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import propline_lines as pl

NOW = dt.datetime(2026, 11, 20, 15, 0, tzinfo=dt.timezone.utc)
M = pl.MARKET


def out(player, side, price, point, team=None):
    return {"name": side, "description": player, "price": price, "point": point, "player_team": team}


def book(key, title, outcomes, line_type="main"):
    return {"key": key, "title": title, "markets": [{"key": M, "line_type": line_type, "last_update": "2026-11-20T14:59:00Z", "outcomes": outcomes}]}


BULK = [
    {"id": "e1", "home_team": "Dallas Mavericks", "away_team": "Boston Celtics", "commence_time": "2026-11-21T00:30:00Z", "bookmakers": [
        book("fanduel", "FanDuel", [out("Luka Dončić", "Over", -110, 47.5), out("Luka Dončić", "Under", -110, 47.5)]),
        book("draftkings", "DraftKings", [out("Luka Dončić", "Over", -115, 48.5), out("Luka Dončić", "Under", -105, 48.5),
                                          out("Luka Dončić", "Over", 190, 55.5), out("Luka Dončić", "Under", -260, 55.5)]),
        book("prizepicks", "PrizePicks", [out("Luka Dončić", "Over", 100, 46.5), out("Luka Dončić", "Under", 100, 46.5)]),
        book("draftkings", "DraftKings", [out("Jayson Tatum", "Over", 300, 5.5)], line_type="milestone"),
        book("draftkings", "DraftKings", [out("Jayson Tatum", "Over", -120, 41.5)]),   # Under missing
        book("betmgm", "BetMGM", [out("Jayson Tatum", "Over", -125, 43.5), out("Jayson Tatum", "Under", 100, 43.5)]),  # ignored book
    ]},
    {"id": "e2", "home_team": "Miami Heat", "away_team": "Orlando Magic", "commence_time": "2026-11-22T02:00:00Z", "bookmakers": [
        book("fanduel", "FanDuel", [out("Jayson Tatum", "Over", -110, 40.5), out("Jayson Tatum", "Under", -110, 40.5)]),
    ]},
]


class FakeResp:
    def __init__(self, code, body=None, headers=None, text=""):
        self.status_code, self._b, self.headers, self.text = code, body, headers or {}, text or json.dumps(body)

    def json(self):
        return self._b


def fake_requests(handler):
    m = types.ModuleType("requests")

    class RequestException(Exception):
        pass
    m.RequestException = RequestException
    m.get = handler
    sys.modules["requests"] = m
    return m


class Tests(unittest.TestCase):
    def setUp(self):
        pl.time.sleep = lambda s: None

    def test_parse_keeps_each_book_and_line(self):
        recs = pl.parse_events(BULK, "t")
        keys = {(r["book"], r["player"], r["line"]) for r in recs}
        self.assertIn(("fanduel", "Luka Dončić", 47.5), keys)
        self.assertIn(("draftkings", "Luka Dončić", 48.5), keys)
        self.assertIn(("draftkings", "Luka Dončić", 55.5), keys)          # alternate line kept separately
        self.assertFalse(any(r["line_type"] == "milestone" for r in recs))  # N+ ladders dropped
        r = [x for x in recs if x["book"] == "draftkings" and x["line"] == 48.5][0]
        self.assertEqual((r["over_price"], r["under_price"]), (-115, -105))
        self.assertEqual(r["retrieved_at"], "t")
        self.assertEqual({r["book"] for r in recs}, {"draftkings", "fanduel"})   # other books are ignored
        tat = [x for x in recs if x["book"] == "draftkings" and x["player"] == "Jayson Tatum"][0]
        self.assertIsNone(tat["under_price"])                              # missing side handled

    def test_dedupe(self):
        dup = json.loads(json.dumps(BULK))
        dup[0]["bookmakers"] += dup[0]["bookmakers"]
        self.assertEqual(len(pl.parse_events(dup, "t")), len(pl.parse_events(BULK, "t")))

    def test_main_line_choice(self):
        main = pl.main_lines(pl.parse_events(BULK, "t"))
        dk = [r for r in main if r["book"] == "draftkings" and norm(r) == "luka doncic"]
        self.assertEqual([r["line"] for r in dk], [48.5])                  # not the 55.5 alternate

    def test_primary_prefers_draftkings_then_fanduel_and_skips_dfs(self):
        best = pl.primary_lines(pl.parse_events(BULK, "t"))
        self.assertEqual((best["luka doncic"]["line"], best["luka doncic"]["book"]), (48.5, "DraftKings"))
        self.assertEqual(best["luka doncic"]["books"], 2)                  # DK and FD only
        t = best["jayson tatum"]                                           # earliest game (e1) only
        self.assertEqual((t["line"], t["book"]), (41.5, "DraftKings"))
        self.assertEqual(sorted(t["by_date"]), ["2026-11-20", "2026-11-21"])      # one line per game date (US Eastern)
        self.assertEqual((t["by_date"]["2026-11-21"]["line"], t["by_date"]["2026-11-21"]["book"]), (40.5, "FanDuel"))

    def test_both_books_kept_per_date(self):
        best = pl.primary_lines(pl.parse_events(BULK, "t"))
        pb = best["luka doncic"]["by_date"]["2026-11-20"]["per_book"]
        self.assertEqual((pb["draftkings"]["line"], pb["fanduel"]["line"]), (48.5, 47.5))
        self.assertNotIn("prizepicks", pb)
        tat = best["jayson tatum"]["by_date"]
        self.assertEqual(sorted(tat["2026-11-20"]["per_book"]), ["draftkings"])   # FanDuel has no line that day
        self.assertEqual(sorted(tat["2026-11-21"]["per_book"]), ["fanduel"])

    def test_retry_on_429_then_ok(self):
        calls = []

        def h(url, **k):
            calls.append(url)
            return FakeResp(429, text="slow down", headers={"Retry-After": "1"}) if len(calls) < 3 else FakeResp(200, BULK, {"X-Daily-Remaining": "990"})
        fake_requests(h)
        recs, notes = pl.fetch_all("KEY", NOW)
        self.assertEqual(len(calls), 3)
        self.assertTrue(recs)
        self.assertIn("990", notes[0])

    def test_auth_error_not_retried(self):
        calls = []
        fake_requests(lambda url, **k: calls.append(1) or FakeResp(401, text='{"error":"bad key"}'))
        with self.assertRaises(RuntimeError) as c:
            pl.fetch_all("BAD", NOW)
        self.assertEqual(len(calls), 1)
        self.assertIn("401", str(c.exception))

    def test_key_sent_in_header_not_url(self):
        seen = {}

        def h(url, **k):
            seen.update(url=url, params=k.get("params"), headers=k.get("headers"))
            return FakeResp(200, BULK)
        fake_requests(h)
        pl.fetch_all("SECRET123", NOW)
        self.assertNotIn("SECRET123", seen["url"] + json.dumps(seen["params"]))
        self.assertEqual(seen["headers"]["X-API-Key"], "SECRET123")

    def test_per_event_fallback_when_bulk_has_no_props(self):
        no_props = [{"id": "e1", "commence_time": "2026-11-21T00:30:00Z", "home_team": "A", "away_team": "B", "bookmakers": []}]

        def h(url, **k):
            if url.endswith("/odds") and "events" not in url:
                return FakeResp(200, no_props)
            if url.endswith("/events"):
                return FakeResp(200, no_props)
            return FakeResp(200, BULK[0])
        fake_requests(h)
        recs, notes = pl.fetch_all("K", NOW)
        self.assertTrue(recs)
        self.assertTrue(any("per-event" in n for n in notes))

    def test_no_markets_posted(self):
        fake_requests(lambda url, **k: FakeResp(200, []))
        recs, notes = pl.fetch_all("K", NOW)
        self.assertEqual(recs, [])
        self.assertTrue(any("no PRA lines" in n for n in notes))


def norm(r):
    return pl.norm_name(r["player"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
