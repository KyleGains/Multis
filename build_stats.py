"""Runs on GitHub once or twice a day. Downloads free NBA and NFL player stats and writes
small files the app can read. Uses no API key and no odds credits."""
import csv
import gzip
import io
import json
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
    found, latest, teams = {}, "", set()
    for r in rows((NBA if sport == "nba" else NFL).format(year)):
        if sport == "nba":
            when = r["game_date"]
            latest = max(latest, when)
            teams.add(f'{when} {plain_name(r["team_display_name"]).split()[-1]}')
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
    # two players sharing a name can't be told apart, so neither is used
    players = {n: sorted(next(iter(p.values())), key=lambda g: g[0])[-KEEP:] for n, p in found.items() if len(p) == 1}
    return {"latest": latest, "players": players, "teams": sorted(teams)[-600:]}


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
            data = {"latest": "", "players": {}, "teams": []}
        (OUT / f"{sport}.json").write_text(json.dumps(data, separators=(",", ":")))
        print(f'{sport} {year}: {len(data["players"])} players, up to {data["latest"]}')


if __name__ == "__main__":
    main()
