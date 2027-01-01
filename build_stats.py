"""Runs on GitHub once or twice a day. Downloads free NBA and NFL player stats and writes
small files the app can read. Uses no API key and no odds credits."""
import csv
import gzip
import io
import json
import statistics
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "site/stats")
KEEP = 25   # recent games kept per player
NBA = ("https://github.com/sportsdataverse/sportsdataverse-data/releases/download/"
       "espn_nba_player_boxscores/player_box_{}.csv")
NFL = ("https://github.com/nflverse/nflverse-data/releases/download/"
       "stats_player/stats_player_week_{}.csv.gz")

NFL_GAMES = "https://github.com/nflverse/nflverse-data/releases/download/schedules/games.csv"
NFL_TEAMS = dict(ARI="cardinals", ATL="falcons", BAL="ravens", BUF="bills", CAR="panthers", CHI="bears",
                 CIN="bengals", CLE="browns", DAL="cowboys", DEN="broncos", DET="lions", GB="packers",
                 HOU="texans", IND="colts", JAX="jaguars", KC="chiefs", LA="rams", LAR="rams", LAC="chargers",
                 LV="raiders", MIA="dolphins", MIN="vikings", NE="patriots", NO="saints", NYG="giants",
                 NYJ="jets", PHI="eagles", PIT="steelers", SEA="seahawks", SF="49ers", TB="buccaneers",
                 TEN="titans", WAS="commanders")


def plain_name(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = "".join(c if c.isalnum() or c in " -" else "" for c in text).replace("-", " ").split()
    while len(words) > 2 and words[-1] in ("jr", "sr", "ii", "iii", "iv", "v"):
        words.pop()
    return " ".join(words)


def rows(url):
    with urllib.request.urlopen(url, timeout=120) as r:
        raw = r.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return csv.DictReader(io.StringIO(raw.decode("utf-8")))


def num(x):
    return float(x or 0)


def collect(sport, year):
    found, latest, teams, games = {}, "", set(), {}
    table = list(rows((NBA if sport == "nba" else NFL).format(year)))
    for r in table:
        if sport == "nba":
            when = r["game_date"]
            latest = max(latest, when)
            teams.add(f'{when} {plain_name(r["team_display_name"]).split()[-1]}')
            if r["home_away"] == "home" and r["team_winner"] and num(r["team_score"]) != num(r["opponent_team_score"]):
                games[r["game_id"]] = [when, plain_name(r["team_display_name"]).split()[-1],
                                       plain_name(r["opponent_team_display_name"]).split()[-1],
                                       int(num(r["team_score"])), int(num(r["opponent_team_score"]))]
            if r["did_not_play"].lower() == "true" or not num(r["minutes"]):
                continue
            who, pid = r["athlete_display_name"], r["athlete_id"]
            values = {"points": num(r["points"]), "rebounds": num(r["rebounds"]), "assists": num(r["assists"])}
        else:
            when = r["week"].zfill(2)
            latest = max(latest, when)
            if r["position"] not in ("QB", "RB", "FB", "HB", "WR", "TE"):
                continue
            who, pid = r["player_display_name"], r["player_id"]
            values = {"receiving yards": num(r["receiving_yards"]), "rushing yards": num(r["rushing_yards"])}
            if num(r["attempts"]):
                values["passing yards"] = num(r["passing_yards"])
        found.setdefault(plain_name(who), {}).setdefault(pid, []).append([when, values])
    if sport == "nfl":
        for r in rows(NFL_GAMES):
            if r["season"] == str(year) and r["home_score"] and r["away_score"]:
                games[r["game_id"]] = [r["gameday"], NFL_TEAMS.get(r["home_team"], r["home_team"]),
                                       NFL_TEAMS.get(r["away_team"], r["away_team"]),
                                       int(num(r["home_score"])), int(num(r["away_score"]))]
    # two players sharing a name can't be told apart, so neither is used
    players = {n: sorted(next(iter(p.values())), key=lambda g: g[0])[-KEEP:] for n, p in found.items() if len(p) == 1}
    return {"latest": latest, "players": players, "teams": sorted(teams)[-600:],
            "games": sorted(games.values())[-200:],
            **(nba_form(table) if sport == "nba" else {})}


STATS = ("points", "rebounds", "assists")
# absences for these reasons are not injuries
NOT_INJURY = ("COACH", "SUSPEN", "REST", "PERSONAL", "NOT WITH TEAM", "TRADE", "G LEAGUE")
INJURIES = "https://site.api.espn.com/apis/site/v2/sports/{}/injuries"


def nba_form(table):
    """For the app's second opinion: each player's averages, recent trend and absences, and how
    much each opponent allows. The app turns these into a chance for any line."""
    table = [r for r in table if r["season_type"] in ("2", "3", "5")]
    dates, by_player, allowed = {}, {}, {}
    for r in table:
        dates.setdefault(r["team_abbreviation"], set()).add(r["game_date"])
    dates = {t: sorted(d) for t, d in dates.items() if len(d) > 5}   # leaves out All-Star teams
    for r in table:
        if r["team_abbreviation"] in dates:
            by_player.setdefault(r["athlete_id"], {})[r["game_date"]] = r
    players, seen = {}, {}
    for rows_by_date in by_player.values():
        played = [rows_by_date[d] for d in sorted(rows_by_date)
                  if rows_by_date[d]["did_not_play"] != "true" and num(rows_by_date[d]["minutes"])]
        for r in played:
            opp = plain_name(r["opponent_team_display_name"]).split()[-1]
            for k in STATS:
                day = allowed.setdefault(opp, {}).setdefault(k, {})
                day[r["game_date"]] = day.get(r["game_date"], 0) + num(r[k])
        if not played:
            continue
        last = played[-1]
        name = plain_name(last["athlete_display_name"])
        seen[name] = seen.get(name, 0) + 1
        team = last["team_abbreviation"]

        def missed(after, before):
            return sum(1 for d in dates[team] if after < d < before and not (
                d in rows_by_date and any(w in rows_by_date[d]["reason"].upper() for w in NOT_INJURY)))

        # games played since the last absence of two or more team games
        back, gap = None, missed(last["game_date"], "9999")
        if gap >= 2:
            back = [0, gap]   # still out: the next game would be the first back
        else:
            for i in range(len(played) - 1, 0, -1):
                if played[i]["team_abbreviation"] != played[i - 1]["team_abbreviation"]:
                    break
                gap = missed(played[i - 1]["game_date"], played[i]["game_date"])
                if gap >= 2:
                    back = [len(played) - i, gap]
                    break
        mins = [num(r["minutes"]) for r in played]
        info = {"n": len(played), "t": plain_name(last["team_display_name"]).split()[-1],
                "name": last["athlete_display_name"],
                "m": round(statistics.mean(mins[-5:]) / statistics.mean(mins), 4)}
        if back and back[0] <= 2:
            info["back"] = back
        if len(played) >= 2:
            weight = [0.94 ** (len(played) - 1 - i) for i in range(len(played))]
            for k in STATS:
                v = [num(r[k]) for r in played]
                info[k] = [round(x, 4) for x in (statistics.mean(v), max(statistics.stdev(v), 1), statistics.mean(v[-5:]),
                                                 sum(a * b for a, b in zip(weight, v)) / sum(weight))]
        players[name] = info
    opp = {t: {k: statistics.mean(d.values()) for k, d in x.items()} for t, x in allowed.items()
           if len(x["points"]) >= 8}
    league = {k: statistics.mean(x[k] for x in opp.values()) for k in STATS} if opp else {}
    return {"form": {n: i for n, i in players.items() if seen[n] == 1},
            "opp": {t: {k: round(x[k] / league[k] - 1, 4) for k in STATS} for t, x in opp.items()}}


def injuries():
    out = {"time": datetime.now(timezone.utc).isoformat()}
    for sport, path in (("nba", "basketball/nba"), ("nfl", "football/nfl")):
        try:
            with urllib.request.urlopen(INJURIES.format(path), timeout=60) as r:
                data = json.load(r)
            out[sport] = {}
            for team in data["injuries"]:
                for i in team["injuries"]:
                    d = i.get("details") or {}
                    what = " ".join(x for x in (d.get("side"), d.get("type"), d.get("detail"))
                                    if x and x != "Not Specified")
                    out[sport][plain_name(i["athlete"]["displayName"])] = [
                        i.get("status", ""), what, i.get("date", "")[:10], d.get("returnDate", "")]
            print(f"{sport} injuries: {len(out[sport])} players")
        except (OSError, KeyError, ValueError, TypeError) as e:
            print(f"{sport} injuries unavailable ({e})")
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    seasons = {"nba": now.year + (now.month >= 10), "nfl": now.year - (now.month < 9)}
    for sport, year in seasons.items():
        try:
            data = collect(sport, year)
        except (OSError, KeyError, ValueError) as e:
            # before a season starts there is no file yet; the app then shows "no recent stats"
            print(f"{sport} {year}: unavailable ({e})")
            data = {"latest": "", "players": {}, "teams": [], "games": []}
        (OUT / f"{sport}.json").write_text(json.dumps(data, separators=(",", ":")))
        print(f'{sport} {year}: {len(data["players"])} players, {len(data["games"])} results, up to {data["latest"]}')
    (OUT / "injuries.json").write_text(json.dumps(injuries(), separators=(",", ":")))


if __name__ == "__main__":
    main()
