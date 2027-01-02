#!/usr/bin/env python3
"""Fetch Liga Fundão data from the official FPL API and write data/fpl.json.

Runs in GitHub Actions (see .github/workflows/update-data.yml) and needs only
the Python standard library. Run it locally with:

    python scripts/fetch_fpl.py

Final gameweeks (FPL has finished and checked them) come from FPL's season history. A gameweek
that is under way (its deadline has passed but FPL hasn't finalised it) is written too, as
PROVISIONAL: its points are worked out from FPL's live player points, the same way FPL does it
(each player's points x his multiplier, with the automatic substitutions), and the top-level
"provisional" list says how many of its matches are played, so the page can warn that the numbers
may still change. "last_gw" is always the last FINAL gameweek: the notifications rely on that.

Besides the points, it stores each manager's starting XI ("xi": GW -> manager -> 11 FPL
player ids, in pick order) and "xi_names" (id -> player name) for the ids used. Ids,
because two players can share a name ("Gabriel"). Unlike the points, the XIs are also
stored for a gameweek that is under way (its deadline has passed, FPL shows the squads
from then on, and they can no longer change), so they don't wait for the final result.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

LEAGUE_ID = 144341

ROOT = Path(__file__).resolve().parent.parent
OUT_FILE = ROOT / "data" / "fpl.json"
NAMES_FILE = ROOT / "data" / "names.json"

API = "https://fantasy.premierleague.com/api"
HEADERS = {"User-Agent": "Mozilla/5.0 (liga-fundao data updater)"}

# FPL chip ids -> names used on the page
CHIP_NAMES = {
    "wildcard": "Wildcard",
    "bboost": "Bench Boost",
    "3xc": "Triple Captain",
    "freehit": "Free Hit",
}


def get(path, retries=4):
    url = f"{API}/{path}"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == retries - 1:
                raise RuntimeError(f"GET {url} failed: {exc}") from exc
            time.sleep(2 ** (attempt + 1))


def load_name_overrides():
    """data/names.json maps an FPL entry id (or FPL manager name) to the name
    shown on the page, e.g. {"1234567": "Rui Bimba"}."""
    if not NAMES_FILE.exists():
        return {}
    return json.loads(NAMES_FILE.read_text(encoding="utf-8"))


def captain_pick(picks, live_pts, names):
    """Who actually got the armband (FPL moves it to the vice if the captain
    doesn't play) and the best option in the starting XI that week."""
    xi = [p for p in picks if p["position"] <= 11]
    armband = next((p for p in picks if p["multiplier"] > 1), None)
    best = max(xi, key=lambda p: live_pts.get(p["element"], 0))
    return {
        "c": names.get(armband["element"]) if armband else None,
        "pts": live_pts.get(armband["element"], 0) if armband else 0,
        "mult": armband["multiplier"] if armband else 1,
        "best": names.get(best["element"]),
        "best_pts": live_pts.get(best["element"], 0),
    }


def next_deadline(events, now):
    """The earliest gameweek deadline still in the future, as {"gw": 10, "time": "<UTC ISO>"}.
    None when the season is over. Used by scripts/notify.py for the deadline reminder."""
    upcoming = [(e["deadline_time"], e["id"]) for e in events
                if e.get("deadline_time") and parse_utc(e["deadline_time"]) > now]
    if not upcoming:
        return None
    time_, gw = min(upcoming, key=lambda t: parse_utc(t[0]))
    return {"gw": gw, "time": time_}


def parse_utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def starting_xi(picks):
    """The 11 players the manager picked to start (pick positions 1-11, in that order)."""
    return [p["element"] for p in sorted(picks, key=lambda p: p["position"]) if p["position"] <= 11]


def squad_record(resp):
    """One manager's whole squad for a gameweek, compact (it is stored many times): the 15 player ids in
    pick order ("p"), the multipliers as FPL returned them ("m", one digit per pick), the automatic
    substitutions ("s", "out>in" pairs) and the chip. FPL's picks are before the automatic subs while a
    gameweek is under way and after them once it is final; the page treats both the same way."""
    picks = sorted(resp["picks"], key=lambda p: p["position"])
    rec = {"p": ",".join(str(p["element"]) for p in picks), "m": "".join(str(p["multiplier"]) for p in picks)}
    subs = resp.get("automatic_subs") or []
    if subs:
        rec["s"] = ",".join(f"{s['element_out']}>{s['element_in']}" for s in subs)
    if resp.get("active_chip"):
        rec["chip"] = resp["active_chip"]
    return rec


def live_total(picks, subs, live_pts):
    """(points, bench points) of a squad from live player points. FPL's own history gives the same
    numbers once a gameweek is final (checked against all finished gameweeks of the league)."""
    mult = {p["element"]: p["multiplier"] for p in picks}
    for s in subs:  # automatic substitutions: the player who comes in takes the place of the one who goes out
        if s["element_in"] in mult and s["element_out"] in mult:
            if mult[s["element_in"]] == 0:
                mult[s["element_in"]] = mult[s["element_out"]]
            mult[s["element_out"]] = 0
    pts = sum(live_pts.get(el, 0) * m for el, m in mult.items())
    bench = sum(live_pts.get(p["element"], 0) for p in picks if p["position"] > 11 and mult[p["element"]] == 0)
    return pts, bench


# How a player's points were made: FPL's "explain" identifiers -> short codes (the page has the labels).
HOW_CODES = {
    "minutes": "m", "goals_scored": "g", "assists": "a", "clean_sheets": "c", "goals_conceded": "x",
    "saves": "s", "penalties_saved": "ps", "penalties_missed": "pm", "defensive_contribution": "d",
    "own_goals": "o", "yellow_cards": "y", "red_cards": "r", "bonus": "b",
}


def points_detail(element):
    """How a player made his points in a gameweek, compact: "m90/2 g1/4 b3/3" (code, amount, points).
    Two matches in the gameweek are added up. Empty when he didn't play. An identifier FPL adds later
    is kept as "?", so the lines still add up to his points."""
    total = {}
    for match in element.get("explain", []):
        for st in match["stats"]:
            row = total.setdefault(HOW_CODES.get(st["identifier"], "?"), [0, 0])
            row[0] += st["value"]
            row[1] += st["points"]
    return " ".join(f"{code}{v}/{p}" for code, (v, p) in total.items() if v or p)


WILDCARD_WEEKS = 4  # gameweeks a Wildcard is judged over


def kept_squad_points(resp, live, pos):
    """What a squad (a picks response of an earlier gameweek) would have scored in the gameweek of `live`
    had it been kept: same starters, captain and bench order, with FPL's automatic substitutions
    (checked: applied to its own gameweek it gives the real points of every squad of the league)."""
    order = [p["element"] for p in sorted(resp["picks"], key=lambda p: p["position"])]
    for s in resp.get("automatic_subs") or []:  # a final gameweek's picks come after the subs: undo them
        a, b = order.index(s["element_out"]), order.index(s["element_in"])
        if b < a:
            order[a], order[b] = order[b], order[a]
    pts = lambda i: live[i]["stats"]["total_points"] if i in live else 0
    played = lambda i: i in live and live[i]["stats"]["minutes"] > 0
    team = order[:11]
    for sub in order[11:]:
        if not played(sub):
            continue
        for out in team:
            if played(out):
                continue
            new = [sub if i == out else i for i in team]
            n = [sum(pos.get(i) == k for i in new) for k in (1, 2, 3, 4)]
            if n[0] == 1 and n[1] >= 3 and n[2] >= 2 and n[3] >= 1:
                team = new
                break
    captain = next((p["element"] for p in resp["picks"] if p["is_captain"]), None)
    vice = next((p["element"] for p in resp["picks"] if p["is_vice_captain"]), None)
    armband = captain if played(captain) else vice if played(vice) else None
    return sum(pts(i) for i in team) + (pts(armband) if armband in team else 0)


def fixture_progress(gw, club_short):
    """How far a gameweek is: {"gw", "total", "played", "live", "todo"} (played = finished, even if only
    provisionally; todo = the clubs with a match that hasn't started, "ARS,LIV")."""
    fixtures = get(f"fixtures/?event={gw}")
    played = sum(1 for f in fixtures if f.get("finished") or f.get("finished_provisional"))
    live = sum(1 for f in fixtures if f.get("started") and not (f.get("finished") or f.get("finished_provisional")))
    todo = sorted({club_short[t] for f in fixtures if not f.get("started") for t in (f["team_h"], f["team_a"]) if t in club_short})
    return {"gw": gw, "total": len(fixtures), "played": played, "live": live, "todo": ",".join(todo)}


def league_entries():
    entries, page = [], 1
    while True:
        data = get(f"leagues-classic/{LEAGUE_ID}/standings/?page_standings={page}")
        entries.extend(data["standings"]["results"])
        if not data["standings"]["has_next"]:
            return data["league"], entries
        page += 1


def main():
    overrides = load_name_overrides()

    now = datetime.now(timezone.utc)
    boot = get("bootstrap-static/")
    events = boot["events"]
    done = {e["id"] for e in events if e["finished"] and e["data_checked"]}
    # Deadline passed but not final yet: squads are visible and locked, results still moving
    under_way = {e["id"] for e in events
                 if e.get("deadline_time") and parse_utc(e["deadline_time"]) <= now and e["id"] not in done}
    player_names = {e["id"]: e["web_name"] for e in boot["elements"]}
    player_pos = {e["id"]: e["element_type"] for e in boot["elements"]}  # 1 GK, 2 DEF, 3 MID, 4 FWD
    club_short = {t["id"]: t["short_name"] for t in boot["teams"]}
    player_club = {e["id"]: club_short.get(e["team"]) for e in boot["elements"]}  # current club, e.g. "ARS"
    club_names = {t["short_name"]: t["name"] for t in boot["teams"]}
    player_code = {e["id"]: e["code"] for e in boot["elements"]}  # FPL's photo id (Premier League player code)
    def games_played(e):
        """Appearances (any minutes, substitute appearances included). FPL has no such field (`starts` only
        counts starting XIs), but its points_per_game is total points over appearances."""
        ppg = float(e["points_per_game"] or 0)
        if ppg > 0:
            return round(e["total_points"] / ppg)
        return 0 if e["minutes"] == 0 else max(e["starts"], -(-e["minutes"] // 90))  # 0 points: estimate
    # Season so far, as FPL has it now: "games played,total points,points per game,goals,assists"
    player_stats = {e["id"]: f'{games_played(e)},{e["total_points"]},{e["points_per_game"]},{e["goals_scored"]},{e["assists"]}'
                    for e in boot["elements"]}

    # Finished GWs never change, so reuse the captain and XI data we already have. The exception:
    # what was stored while a GW was still provisional is recomputed once, when the GW becomes final.
    old_captains, old_xi, old_provisional, old_chip_gain = {}, {}, set(), {}
    old_squads, old_pts, old_how, old_fix, old_last = {}, {}, {}, {}, 0
    if OUT_FILE.exists():
        old = json.loads(OUT_FILE.read_text(encoding="utf-8"))
        old_captains, old_xi = old.get("captains", {}), old.get("xi", {})
        # Squads are reused only for gameweeks that were already final in the old file; one that has
        # just become final (or was under way) is fetched again, because the substitutions are known now.
        old_squads, old_pts, old_last = old.get("squads", {}), old.get("pts", {}), old.get("last_gw", 0)
        old_fix, old_how = old.get("fix", {}), old.get("how", {})
        old_chip_gain = old.get("chip_gain", {})
        old_provisional = {f"GW{p['gw']}" for p in old.get("provisional", [])}
    live_cache = {}

    def live_elements(gw):
        if gw not in live_cache:
            live_cache[gw] = {e["id"]: e for e in get(f"event/{gw}/live/")["elements"]}
        return live_cache[gw]

    def live_points(gw):
        return {i: e["stats"]["total_points"] for i, e in live_elements(gw).items()}

    # How far each gameweek under way is. Its scores are only written once a match has started
    # (before that everybody has 0 and the page would show an empty gameweek).
    progress = {}
    for gw in sorted(under_way):
        try:
            progress[gw] = fixture_progress(gw, club_short)
        except RuntimeError as exc:
            print(f"No fixture progress for GW{gw}: {exc}")
    scored = {gw for gw, pr in progress.items() if pr["played"] + pr["live"] >= 1}
    prov_rows = {gw: {} for gw in scored}  # gw -> manager -> provisional numbers
    prov_complete = set(scored)            # dropped for a gameweek if any manager's squad is missing

    league, entries = league_entries()

    players, matchweeks, transfers, bench, captains, xi, chips_used = [], {}, {}, {}, {}, {}, {}
    squads = {}  # gw -> manager -> squad_record
    for e in entries:
        entry_id = e["entry"]
        name = overrides.get(str(entry_id)) or overrides.get(e["player_name"]) or e["player_name"]
        players.append({
            "entry": entry_id,
            "name": name,
            "fpl_name": e["player_name"],
            "team": e["entry_name"],
        })

        history = get(f"entry/{entry_id}/history/")
        for gw in history["current"]:
            if gw["event"] not in done:
                continue
            key = f"GW{gw['event']}"
            matchweeks.setdefault(key, {})[name] = gw["points"]
            transfers.setdefault(key, {})[name] = gw["event_transfers_cost"]
            bench.setdefault(key, {})[name] = gw["points_on_bench"]
            cached = None if key in old_provisional else old_captains.get(key, {}).get(name)
            cached_xi = old_xi.get(key, {}).get(name)
            cached_sq = old_squads.get(key, {}).get(name) if gw["event"] <= old_last else None
            if cached is None or cached_xi is None or cached_sq is None:  # one picks call gives all three
                resp = get(f"entry/{entry_id}/event/{gw['event']}/picks/")
                picks = resp["picks"]
                if cached_sq is None:
                    cached_sq = squad_record(resp)
                if cached is None:
                    cached = captain_pick(picks, live_points(gw["event"]), player_names)
                if cached_xi is None:
                    cached_xi = starting_xi(picks)
            captains.setdefault(key, {})[name] = cached
            xi.setdefault(key, {})[name] = cached_xi
            squads.setdefault(key, {})[name] = cached_sq

        # Gameweeks under way (the loop above only covers final ones): the XI, and, once a match has
        # started, the provisional numbers. Squads are fetched every run for those: the multipliers,
        # automatic substitutions and the live points all keep moving.
        for gw in sorted(under_way):
            key = f"GW{gw}"
            cached_xi = old_xi.get(key, {}).get(name)
            cached_sq = old_squads.get(key, {}).get(name)
            picks_resp = None
            if cached_xi is None or cached_sq is None or gw in scored:
                try:
                    picks_resp = get(f"entry/{entry_id}/event/{gw}/picks/")
                except RuntimeError as exc:  # not available (yet): the next run tries again
                    print(f"No squad for {name} in {key}: {exc}")
                    prov_complete.discard(gw)
                    if cached_xi is None:
                        continue
            if cached_xi is None:
                cached_xi = starting_xi(picks_resp["picks"])
            xi.setdefault(key, {})[name] = cached_xi
            if picks_resp is not None:
                squads.setdefault(key, {})[name] = squad_record(picks_resp)
            elif cached_sq is not None:
                squads.setdefault(key, {})[name] = cached_sq
            if gw in scored and picks_resp is not None:
                lp = live_points(gw)
                pts, bench_pts = live_total(picks_resp["picks"], picks_resp.get("automatic_subs", []), lp)
                prov_rows[gw][name] = {
                    "points": pts,
                    "cost": picks_resp["entry_history"]["event_transfers_cost"],
                    "bench": bench_pts,
                    "captain": captain_pick(picks_resp["picks"], lp, player_names),
                    "chip": picks_resp.get("active_chip"),
                }

        used = {}
        for chip in history["chips"]:
            if chip["event"] not in done:
                continue
            label = CHIP_NAMES.get(chip["name"], chip["name"])
            used.setdefault(label, []).append(f"GW{chip['event']}")
        chips_used[name] = used

    # Provisional gameweeks: added to the same tables as the final ones, but only when every manager's
    # numbers are there (a partly filled gameweek would charge somebody 0 points).
    provisional = []
    for gw in sorted(progress):
        key = f"GW{gw}"
        if gw in scored and gw in prov_complete and len(prov_rows[gw]) == len(players):
            for name, r in prov_rows[gw].items():
                matchweeks.setdefault(key, {})[name] = r["points"]
                transfers.setdefault(key, {})[name] = r["cost"]
                bench.setdefault(key, {})[name] = r["bench"]
                captains.setdefault(key, {})[name] = r["captain"]
                chip = CHIP_NAMES.get(r["chip"]) if r["chip"] else None
                if chip:  # chips are locked at the deadline, so they're known from then on
                    chips_used[name].setdefault(chip, []).append(key)
            provisional.append(progress[gw])

    # Points of every player in a squad, per gameweek ("id:points,..."), for final gameweeks and those
    # with a match played, and how he made them ("id:m90/2 g1/4,...", only players who did something).
    # Final ones are reused as they were; the others come from FPL's live points.
    pts, how = {}, {}
    for key in squads:
        gw = int(key[2:])
        if gw in done and gw <= old_last and key in old_pts and key in old_how and all(
                key in old_squads and name in old_squads[key] for name in squads[key]):
            pts[key], how[key] = old_pts[key], old_how[key]
        elif gw in done or gw in scored:
            lp = live_points(gw)
            ids = sorted({int(i) for rec in squads[key].values() for i in rec["p"].split(",")})
            pts[key] = ",".join(f"{i}:{lp.get(i, 0)}" for i in ids)
            detail = {i: points_detail(live_elements(gw)[i]) for i in ids if i in live_elements(gw)}
            how[key] = ",".join(f"{i}:{t}" for i, t in detail.items() if t)

    # Fixtures per gameweek ("CLUB:OPPONENT-H|A,..."; a club with two matches appears twice, none = blank),
    # for the gameweeks that have a squad. Final gameweeks are reused.
    fix = {}
    for key in squads:
        gw = int(key[2:])
        if gw in done and gw <= old_last and key in old_fix:
            fix[key] = old_fix[key]
            continue
        try:
            parts = []
            for fx in get(f"fixtures/?event={gw}"):
                h, a = club_short.get(fx["team_h"]), club_short.get(fx["team_a"])
                if h and a:
                    parts += [f"{h}:{a}-H", f"{a}:{h}-A"]
            fix[key] = ",".join(parts)
        except RuntimeError as exc:
            print(f"No fixtures for {key}: {exc}")

    # What each chip earned compared with not playing it, for final gameweeks:
    #   Bench Boost = the bench's points; Triple Captain = the captain's points once more;
    #   Free Hit = the week's net points - what the previous squad would have scored;
    #   Wildcard = the same summed over its first WILDCARD_WEEKS gameweeks ("n" = how many are in), without
    #   Free Hit weeks and without the gain of another chip played in them. An estimate: later transfers count too.
    # A result never changes once complete, so it is reused.
    chip_gain = {}
    for p in players:
        name, entry_id = p["name"], p["entry"]
        played_in = {int(k[2:]): chip for chip, keys in chips_used[name].items() for k in keys}
        final = sorted(g for g in done if f"GW{g}" in squads and name in squads[f"GW{g}"])
        net = lambda g: matchweeks[f"GW{g}"][name] - transfers[f"GW{g}"][name]

        def bonus(g):
            """Points a Bench Boost or Triple Captain added in a gameweek."""
            if played_in.get(g) == "Bench Boost":
                return sum(live_points(g).get(int(i), 0) for i in squads[f"GW{g}"][name]["p"].split(",")[11:])
            if played_in.get(g) == "Triple Captain":
                c = captains[f"GW{g}"][name]
                return c["pts"] * max(c["mult"] - 2, 0)
            return 0

        for g, chip in sorted(played_in.items()):
            key = f"GW{g}"
            if g not in final:
                continue
            weeks = [g]
            if chip == "Wildcard":
                weeks = [w for w in final if w >= g and played_in.get(w) != "Free Hit"][:WILDCARD_WEEKS]
            old_gain = old_chip_gain.get(name, {}).get(key)
            if old_gain and old_gain["chip"] == chip and old_gain["n"] == len(weeks):
                chip_gain.setdefault(name, {})[key] = old_gain
                continue
            try:
                if chip in ("Free Hit", "Wildcard"):
                    before = g - 1
                    while played_in.get(before) == "Free Hit":  # that squad lasted one week only
                        before -= 1
                    if before not in final:
                        continue
                    resp = get(f"entry/{entry_id}/event/{before}/picks/")
                    gain = sum(net(w) - bonus(w) - kept_squad_points(resp, live_elements(w), player_pos) for w in weeks)
                else:
                    gain = bonus(g)
            except RuntimeError as exc:
                print(f"No {chip} result for {name} in {key}: {exc}")
                continue
            chip_gain.setdefault(name, {})[key] = {"chip": chip, "gain": gain, "n": len(weeks)}

    # When each chip can be played: [[first, last gameweek], ...] per chip, one pair per use
    chip_windows = {}
    for c in sorted(boot.get("chips") or [], key=lambda c: c["start_event"]):
        if c["name"] in CHIP_NAMES:
            chip_windows.setdefault(CHIP_NAMES[c["name"]], []).append([c["start_event"], c["stop_event"]])

    order = lambda d: dict(sorted(d.items(), key=lambda kv: int(kv[0][2:])))
    squad_ids = {int(i) for gw in squads.values() for rec in gw.values() for i in rec["p"].split(",")}
    out = {
        "league": {"id": league["id"], "name": league["name"]},
        "last_gw": max(done) if done else 0,
        "players": players,
        "matchweeks": order(matchweeks),
        "transfers": order(transfers),
        "bench": order(bench),
        "captains": order(captains),
        "xi": order(xi),
        "squads": order(squads),
        "pts": order(pts),
        "how": order(how),
        "fix": order(fix),
        "xi_names": {str(i): player_names.get(i, str(i)) for i in sorted(
            {i for gw in xi.values() for ids in gw.values() for i in ids} | squad_ids)},
        "xi_pos": {str(i): player_pos[i] for i in sorted(squad_ids) if i in player_pos},
        "xi_team": {str(i): player_club[i] for i in sorted(squad_ids) if player_club.get(i)},
        "xi_code": {str(i): player_code[i] for i in sorted(squad_ids) if i in player_code},
        "xi_stats": {str(i): player_stats[i] for i in sorted(squad_ids) if i in player_stats},
        "club_names": club_names,
        "chips_used": chips_used,
        "chip_gain": chip_gain,
        "chip_windows": chip_windows,
        "provisional": provisional,
        "next_deadline": next_deadline(events, now),
    }

    # Only touch the file (and its timestamp) when the data actually changed,
    # so the workflow doesn't commit every run.
    if OUT_FILE.exists():
        old = json.loads(OUT_FILE.read_text(encoding="utf-8"))
        old.pop("updated_at", None)
        if old == out:
            print("No changes.")
            return

    out["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    OUT_FILE.parent.mkdir(exist_ok=True)
    OUT_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    extra = f" + provisional {', '.join('GW%d' % p['gw'] for p in provisional)}" if provisional else ""
    print(f"Wrote data/fpl.json: {len(players)} players, final up to GW{out['last_gw']}{extra}.")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        sys.exit(str(exc))
