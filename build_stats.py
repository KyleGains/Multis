"""Runs on GitHub once or twice a day. Downloads free NBA and NFL player stats and writes
small files the app can read. Uses no API key and no odds credits."""
import csv
import gzip
import io
import json
import math
import os
import statistics
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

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


# ---- NBA price history, used to test and correct the app's percentages
SCORES = "https://site.api.espn.com/apis/site/v2/sports/{}/scoreboard?limit=100&dates={}"
ODDS = "https://sports.core.api.espn.com/v2/sports/{1}/events/{0}/competitions/{0}/odds"
LEAGUES = {"nba": ("basketball/nba", "basketball/leagues/nba"), "nfl": ("football/nfl", "football/leagues/nfl")}
MAIN = {"Total Points": "P", "Total Rebounds": "R", "Total Assists": "A", "Total Passing Yards (incl. overtime)": "pass",
        "Total Rushing Yards (incl. overtime)": "rush", "Total Receiving Yards (incl. overtime)": "rec"}
LADDER = {"Points Milestones": "P", "Rebounds Milestones": "R", "Assists Milestones": "A"}
TIME_LIMIT = 480   # seconds; anything left over is collected on the next run


def fetch(url, tries=3):
    for n in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=40) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            error = e
        except OSError as e:
            error = e
        time.sleep(2 * (n + 1))
    raise error


def fetch_json(url):
    raw = fetch(url)
    return None if raw is None else json.loads(raw)


def price(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def game_prices(gid, path):
    """Main over/under lines (opening and latest) and every "X or more" price for one game."""
    main, ladder, page, pages = [], [], 1, 1
    while page <= min(pages, 8):
        data = fetch_json(ODDS.format(gid, path) + f"/100/propBets?limit=1000&page={page}")
        if data is None:
            break
        pages = data.get("pageCount") or 1
        for x in data.get("items", []):
            kind, who = (x.get("type") or {}).get("name"), (x.get("athlete") or {}).get("$ref", "")
            if "/athletes/" not in who or (kind not in MAIN and kind not in LADDER):
                continue
            who, odds = who.split("/athletes/")[1].split("?")[0], (x.get("odds") or {}).get("decimal") or {}
            now = ((x.get("current") or {}).get("target") or {}).get("value")
            first = ((x.get("open") or {}).get("target") or {}).get("value")
            if kind in MAIN:   # over and under arrive as a pair with no labels, so their order is kept
                main.append([who, MAIN[kind], first, price(odds.get("open")), now, price(odds.get("value")),
                             x.get("lastUpdated", "")])
            else:
                ladder.append([who, LADDER[kind], now, price(odds.get("value")), x.get("lastUpdated", "")])
        page += 1
    return main, ladder


def game_lines(gid, path):
    """Winner and handicap prices, opening and latest."""
    data = fetch_json(ODDS.format(gid, path))
    o = next((i for i in (data or {}).get("items", []) if (i.get("provider") or {}).get("id") == "100"), None)
    if not o:
        return None
    out = {}
    for side in ("home", "away"):
        t = o.get(side + "TeamOdds") or {}
        for when in ("open", "close", "current"):
            w = t.get(when) or {}
            out[f"{side}_{when}"] = [(w.get("pointSpread") or {}).get("american"), (w.get("spread") or {}).get("decimal"),
                                     (w.get("moneyLine") or {}).get("decimal")]
    return out


def prices(seasons):
    """Adds to the saved history: finished games once, and upcoming games until they start."""
    began, now = time.time(), datetime.now(timezone.utc)
    games, done, name = {}, set(), OUT / "prices.zip"
    owner, _, repo = os.environ.get("GITHUB_REPOSITORY", "").partition("/")
    site = os.environ.get("PRICES_URL") or (f"https://{owner.lower()}.github.io/{repo}/stats/prices.zip" if repo else "")
    if site:
        old = fetch(f"{site}?t={int(began)}")   # a failure here stops the run, so the saved history is never lost
        if old:
            with zipfile.ZipFile(io.BytesIO(old)) as z:
                saved = json.loads(z.read("prices.json"))
            games, done = saved["games"], set(saved["days"])
    have = len(games)

    def save():
        with zipfile.ZipFile(name, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("prices.json", json.dumps({"updated": now.isoformat(), "days": sorted(done), "games": games}, separators=(",", ":")))

    save()
    for sport, (site_path, path) in LEAGUES.items():   # days already finished are remembered, NFL ones with a tag
        year, tag = seasons[sport], "" if sport == "nba" else sport + ":"
        first = datetime(year - 1, 10, 1, tzinfo=timezone.utc) if sport == "nba" else datetime(year, 9, 1, tzinfo=timezone.utc)
        days = [(now + timedelta(days=1 - i)).strftime("%Y%m%d") for i in range((now - first).days + 2)]
        days = [d for i, d in enumerate(days) if i < 5 or tag + d not in done]   # newest first

        def listing(day):
            try:
                return day, (fetch_json(SCORES.format(site_path, day)) or {}).get("events", [])
            except (OSError, ValueError):
                return day, None

        todo, listed = {}, {}
        with ThreadPoolExecutor(5) as pool:
            for day, events in pool.map(listing, days):
                if events is None:
                    continue
                listed[day] = [e["id"] for e in events]
                for e in events:
                    state = e["competitions"][0]["status"]["type"]
                    start = datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
                    if e.get("season", {}).get("type") == 1 or games.get(e["id"], {}).get("final"):
                        continue
                    teams = {c["homeAway"]: c["team"]["displayName"] for c in e["competitions"][0]["competitors"]}
                    if state.get("completed"):
                        todo[e["id"]] = dict(sport=sport, day=day, start=e["date"], final=True, **teams)
                    elif now < start < now + timedelta(hours=30):
                        todo[e["id"]] = dict(sport=sport, day=day, start=e["date"], final=False, **teams)

            def one(item):
                gid, info = item
                if time.time() - began > TIME_LIMIT:
                    return None
                try:
                    main, ladder = game_prices(gid, path)
                    info["lines"] = game_lines(gid, path)
                except (OSError, ValueError, AttributeError, TypeError):
                    return None
                old = games.get(gid, {})
                info["main"] = main
                if info["final"]:   # a finished game has lost its ladder, so keep the one saved before it started
                    info["ladder"], info["taken"] = old.get("ladder", []), old.get("taken", "")
                    info["pre"], info["pre_lines"] = old.get("pre", []), old.get("pre_lines")
                elif datetime.now(timezone.utc) < datetime.fromisoformat(info["start"].replace("Z", "+00:00")):
                    info["ladder"], info["taken"] = ladder, datetime.now(timezone.utc).isoformat()
                    info["pre"], info["pre_lines"] = main, info["lines"]
                else:
                    return None
                return gid, info

            for got in pool.map(one, todo.items()):
                if got:
                    games[got[0]] = got[1]
        done |= {tag + d for d, ids in listed.items() if d < (now - timedelta(days=3)).strftime("%Y%m%d")
                 and all(games.get(i, {}).get("final") for i in ids)}   # days with nothing left to collect
        mine = [g for g in games.values() if g.get("sport", "nba") == sport and g["final"]]
        print(f'{sport} prices: {len(mine)} finished games saved, {sum(1 for g in mine if g["main"])} with player lines, {len(todo)} checked')
    save()
    print(f"price history: {len(games)} games, {len(games) - have} new, {name.stat().st_size // 1024} KB, {time.time() - began:.0f}s")


# ---- EPL cards: how many each team and each referee usually gets, and who referees the coming games
FD = "https://www.football-data.co.uk/mmz4281/{}/E0.csv"
FD_COPY = "https://raw.githubusercontent.com/datasets/football-datasets/main/datasets/premier-league/season-{}.csv"
PL = "https://sdp-prem-prod.premier-league-prod.pulselive.com/api/"
FULL_NAMES = {"Man United": "Manchester United", "Man City": "Manchester City", "Nott'm Forest": "Nottingham Forest",
              "Wolves": "Wolverhampton Wanderers", "Tottenham": "Tottenham Hotspur", "Newcastle": "Newcastle United",
              "Leeds": "Leeds United", "West Ham": "West Ham United", "Brighton": "Brighton and Hove Albion",
              "Hull": "Hull City", "Ipswich": "Ipswich Town", "Coventry": "Coventry City", "Leicester": "Leicester City"}
TEAM_K, REF_K, LEARN = 20, 25, .02   # chosen by testing on past seasons


def web_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def epl_season(tag):
    """One season's games as (date, home, away, referee, home cards, away cards)."""
    best = []
    for url in (FD, FD_COPY):
        try:
            req = urllib.request.Request(url.format(tag), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=40) as r:
                table = list(csv.DictReader(io.StringIO(r.read().decode("utf-8-sig", "replace"))))
            games = []
            for g in table:
                if not (g.get("HY") and g.get("AY") and g.get("Referee")):
                    continue
                d = g["Date"]
                if "/" in d:
                    day, month, year = d.split("/")
                    d = f"{year if len(year) == 4 else '20' + year}-{month.zfill(2)}-{day.zfill(2)}"
                games.append((d, g["HomeTeam"], g["AwayTeam"], g["Referee"].strip(),
                              int(num(g["HY"]) + num(g["HR"])), int(num(g["AY"]) + num(g["AR"]))))
            if len(games) > len(best):
                best = games
            if len(best) >= 380:
                break
        except (OSError, KeyError, ValueError) as e:
            print(f"epl {tag}: {url.split('/')[2]} unavailable ({e})")
    return sorted(best)


def ref_key(name):
    w = plain_name(name).split()
    return f"{w[0][0]} {w[-1]}"


def card_averages(seasons):
    """Each team and referee against the league average, newest games counting most."""
    lg, team, ref = 3.5, {}, {}
    for games in seasons:
        for t in team.values():
            t[:] = [x * .5 for x in t]
        for t in ref.values():
            t[:] = [x * .8 for x in t]
        for day in sorted({g[0] for g in games}):
            today = [g for g in games if g[0] == day]
            for _, home, away, who, h, a in today:
                for key, n in (((home, "for"), h), ((home, "against"), a), ((away, "for"), a), ((away, "against"), h)):
                    t = team.setdefault(key, [0, 0])
                    t[0] += n / (lg / 2)
                    t[1] += 1
                t = ref.setdefault(ref_key(who), [0, 0])
                t[0] += (h + a) / lg
                t[1] += 1
            for g in today:
                lg += LEARN * (g[4] + g[5] - lg)
    log_rate = lambda t, k: math.log((t[0] + k) / (t[1] + k))
    now, recent = seasons[-1], [g for s in seasons[-2:] for g in s]
    teams, refs = {}, {}
    for name in sorted({g[1] for g in now} | {g[2] for g in now}):
        mine = [g[4] + g[5] for g in now if name in g[1:3]]
        teams[FULL_NAMES.get(name, name)] = [round(log_rate(team[name, "for"], TEAM_K) + log_rate(team[name, "against"], TEAM_K), 4),
                                             round(sum(mine) / len(mine), 1), len(mine)]
    for key, t in ref.items():
        mine = [g[4] + g[5] for g in recent if ref_key(g[3]) == key]
        if mine:
            refs[key] = [round(log_rate(t, REF_K), 4), round(sum(mine) / len(mine), 1), len(mine)]
    return lg, teams, refs


def epl_referees(season, played):
    """[kick-off, home, away, referee] for the next 10 days, from the Premier League's own fixture list."""
    now, week = datetime.now(timezone.utc), played // 10
    london, soon = ZoneInfo("Europe/London"), []
    for w in range(max(1, week - 3), min(38, week + 5) + 1):
        for m in web_json(f"{PL}v2/matches?competition=8&season={season}&matchweek={w}&_limit=20").get("data", []):
            start = datetime.strptime(m["kickoff"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=london).astimezone(timezone.utc)
            if now - timedelta(hours=3) < start < now + timedelta(days=10):
                soon.append((start, m))
    out = []
    for start, m in sorted(soon, key=lambda x: x[0]):
        who = ""
        try:
            for o in web_json(f"{PL}v1/matches/{m['matchId']}/officials").get("matchOfficials", []):
                if o.get("type") == "Referee":
                    who = o["official"]["name"]
        except (OSError, KeyError, ValueError):
            pass
        out.append([start.strftime("%Y-%m-%dT%H:%M:%SZ"), m["homeTeam"]["name"], m["awayTeam"]["name"], who])
    return out


def epl_cards(now):
    year = now.year - (now.month < 8)
    seasons = [s for s in (epl_season(f"{y % 100:02d}{(y + 1) % 100:02d}") for y in range(year - 8, year + 1)) if s]
    if not seasons:
        raise ValueError("no past games")
    started = seasons[-1][0][0] >= f"{year}-07"
    lg, teams, refs = card_averages(seasons)
    games = []
    try:
        games = epl_referees(year, len(seasons[-1]) if started else 0)
    except (OSError, KeyError, ValueError, TypeError) as e:
        print(f"epl referees: unavailable ({e!r})")
    print(f"epl cards: {sum(map(len, seasons))} games up to {seasons[-1][-1][0]}, {len(teams)} teams, {len(refs)} referees, "
          f"{sum(1 for g in games if g[3])} of {len(games)} coming games have a referee")
    return {"latest": seasons[-1][-1][0], "lg": round(lg, 3), "teams": teams, "refs": refs, "games": games}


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
    try:
        (OUT / "epl.json").write_text(json.dumps(epl_cards(now), separators=(",", ":")))
    except Exception as e:   # the app still works without it, just with no cards legs
        print(f"epl cards: unavailable ({e!r})")
    try:
        prices(seasons)
    except Exception as e:
        if not (OUT / "prices.zip").exists():   # publishing now would wipe the saved history
            sys.exit(f"couldn't read the saved price history ({e!r}), so nothing was published. The next run will retry")
        print(f"price history not updated this time ({e!r})")


if __name__ == "__main__":
    main()
