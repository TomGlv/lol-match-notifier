"""Posts new League of Legends games to Discord. Usage: python OPGG_.py [--dry-run]"""
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

import stats

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state.json"
LEGACY_FILE = ROOT / "last_match.txt"
HISTORY = 30          # GitHub often skips crons: look far enough back to lose nothing
MAX_AGE_HOURS = 48    # after a long outage, skip old games instead of flooding Discord
KEEP_GAMES = 100      # games kept per player in state.json, for form and averages
HEARTBEAT_DAYS = 30   # GitHub disables crons after 60 days without a commit

TIERS = ["IRON", "BRONZE", "SILVER", "GOLD", "PLATINUM", "EMERALD", "DIAMOND"]
APEX = ["MASTER", "GRANDMASTER", "CHALLENGER"]
DIVISIONS = {"IV": 0, "III": 100, "II": 200, "I": 300}
MASTER_LP = len(TIERS) * 400
LP_PER_WIN = 20
SOLO, FLEX = "RANKED_SOLO_5x5", "RANKED_FLEX_SR"
QUEUES = {
    400: "Normal Draft", 420: "Ranked Solo/Duo", 430: "Normal Blind", 440: "Ranked Flex",
    450: "ARAM", 480: "Swiftplay", 490: "Quickplay", 700: "Clash", 900: "ARURF",
    1700: "Arena", 1710: "Arena", 1900: "URF", 2400: "ARAM Mayhem",
}
RANKED = {420: SOLO, 440: FLEX}
MULTIKILLS = [("pentaKills", "PENTAKILL"), ("quadraKills", "Quadra kill"), ("tripleKills", "Triple kill")]
NO_SCORE = {"Arena"}  # not two teams of five
GREEN, RED, GREY = 0x2ECC71, 0xE74C3C, 0x95A5A6


class RiotError(Exception):
    pass


def request(method, url, **kwargs):
    """HTTP call that waits on 429 and retries network errors and 5xx."""
    last = "no response"
    for attempt in range(4):
        try:
            res = requests.request(method, url, timeout=15, **kwargs)
        except requests.RequestException as e:
            last = type(e).__name__  # the full message could contain the webhook URL
            time.sleep(2 ** attempt)
            continue
        if res.status_code == 429:
            time.sleep(min(float(res.headers.get("Retry-After", 5)), 125))
        elif res.status_code >= 500:
            time.sleep(2 ** attempt)
        else:
            return res
        last = f"HTTP {res.status_code}"
    raise RiotError(f"{last} after 4 attempts")


def riot(host, path):
    res = request("GET", f"https://{host}.api.riotgames.com{path}",
                  headers={"X-Riot-Token": os.getenv("RIOT_KEY", "")})
    if res.status_code == 404:
        return None
    if res.status_code in (401, 403):
        raise RiotError(f"HTTP {res.status_code}: RIOT_KEY is invalid or expired")
    if res.status_code != 200:
        raise RiotError(f"HTTP {res.status_code} on {path.split('/by-')[0]}")
    return res.json()


def match_number(match_id):
    return int(match_id.split("_")[1])


def ladder(entry):
    """Rank as one number, so LP can be compared across divisions."""
    if entry["tier"] in APEX:
        return MASTER_LP + entry["leaguePoints"]
    return TIERS.index(entry["tier"]) * 400 + DIVISIONS[entry["rank"]] + entry["leaguePoints"]


def ladder_name(value):
    """Inverse of ladder(): 2350 -> 'Emerald I'."""
    if value >= MASTER_LP:
        return f"Master+ {value - MASTER_LP:.0f} LP"
    tier, rest = divmod(int(value), 400)
    return f"{TIERS[tier].title()} {['IV', 'III', 'II', 'I'][rest // 100]}"


def snapshot(entry):
    return {"ladder": ladder(entry), "games": entry["wins"] + entry["losses"]}


def lp_change(entry, previous):
    """LP moved since the last snapshot, or None if unknown."""
    if not entry or not previous:
        return None
    now = snapshot(entry)
    games = now["games"] - previous["games"]
    if games < 1:  # nothing played, or a new season reset the counters
        return None
    text = f"{now['ladder'] - previous['ladder']:+d} LP"
    return text if games == 1 else f"{text} over {games} games"


def road_to_master(entry):
    if entry["tier"] in APEX:
        return f"Reached: {entry['tier'].title()}"
    missing = MASTER_LP - ladder(entry)
    return f"{missing} LP (~{math.ceil(missing / LP_PER_WIN)} net wins)"


def rank_text(entry, change):
    division = "" if entry["tier"] in APEX else f" {entry['rank']}"
    total = entry["wins"] + entry["losses"]
    text = f"**{entry['tier'].title()}{division}** · {entry['leaguePoints']} LP"
    if change:
        text += f"\n**{change}**"
    return text + f"\n{entry['wins']}W {entry['losses']}L ({entry['wins'] / max(1, total):.0%})"


def lobby_ranks(player, info, queue, cache):
    """Current ranks of both teams (ally, enemy) as ladder values, unranked players left out."""
    teams = {}
    for p in info["participants"]:
        puuid = p["puuid"]
        if puuid not in cache:
            cache[puuid] = riot(player["platform"], f"/lol/league/v4/entries/by-puuid/{puuid}") or []
        entry = next((e for e in cache[puuid] if e["queueType"] == queue), None)
        if entry:
            teams.setdefault(p["teamId"], []).append(ladder(entry))
    return teams


def lobby_text(teams, team_id, mine):
    everyone = [v for team in teams.values() for v in team]
    if len(everyone) < 4:
        return None
    average = sum(everyone) / len(everyone)
    lines = [f"Average: **{ladder_name(average)}**"]
    for label, values in (("Allies", teams.get(team_id)),
                          ("Enemies", [v for t, team in teams.items() if t != team_id for v in team])):
        if values:
            lines.append(f"{label}: {ladder_name(sum(values) / len(values))}")
    if mine is not None:
        gap = average - mine
        lines.append("Same level as you" if abs(gap) < 50 else
                     f"{abs(gap):.0f} LP {'above' if gap > 0 else 'below'} you")
    return "\n".join(lines)


def lane_text(timeline, p, rival):
    lines = []
    for minute in (10, 15):
        diff = stats.lane_diff(timeline, p, rival, minute) if timeline else None
        if diff:
            lines.append(f"@{minute}: **{diff['gold']:+,}g** · {diff['cs']:+d} CS · {diff['xp']:+,} XP")
    if lines:
        gold = diff["gold"] if diff else stats.lane_diff(timeline, p, rival, 10)["gold"]
        lines.insert(0, "✅ Won lane" if gold > 500 else "❌ Lost lane" if gold < -500 else "➖ Even lane")
    lines.append(f"Final: {rival['kills']}/{rival['deaths']}/{rival['assists']} · "
                 f"{p['goldEarned'] - rival['goldEarned']:+,}g")
    return "\n".join(lines)


def compare(value, average, digits=0):
    """'392 (avg 610)'"""
    return f"{value:,.{digits}f}" + (f" (avg {average:,.{digits}f})" if average is not None else "")


def form_text(games):
    recent = stats.summary(games[-20:])
    run = stats.streak(games)
    text = (f"{''.join('🟩' if g['win'] else '🟥' for g in games[-10:])}\n"
            f"Last {recent['games']}: **{recent['wins']}W {recent['losses']}L** ({recent['winrate']:.0%})\n"
            f"{recent['kda']:.1f} KDA · score {recent['score']:.0f}")
    if abs(run) >= 3:
        text += f"\n{'🔥' if run > 0 else '🧊'} {abs(run)} {'wins' if run > 0 else 'losses'} in a row"
    return text


def lp_text(games):
    """LP per win and per loss: the visible effect of the hidden MMR."""
    won = [g["lp"] for g in games if g["lp"] is not None and g["win"]][-20:]
    lost = [g["lp"] for g in games if g["lp"] is not None and not g["win"]][-20:]
    parts = [f"{label}: **{sum(v) / len(v):+.0f}**" for label, v in (("Win", won), ("Loss", lost)) if v]
    return " · ".join(parts) + f"\nover {len(won) + len(lost)} tracked games" if parts else None


def build_embed(player, match_id, info, puuid, version, entry=None, change=None, extras=None, games=()):
    """`games` is the player's history in this queue, oldest first, this game included."""
    extras = extras or {}
    p = next(x for x in info["participants"] if x["puuid"] == puuid)
    team = stats.team_of(info, p)
    rival = stats.rival_of(info, p)
    more = p.get("challenges", {})
    minutes = max(1, info["gameDuration"]) / 60
    queue = QUEUES.get(info["queueId"], info.get("gameMode", "Game").title())
    remake = p.get("gameEndedInEarlySurrender", False)
    past = stats.summary(games[:-1]) if len(games) > 5 else None

    if remake:
        result, color = "⬜ REMAKE", GREY
    elif p["win"]:
        result, color = "🟩 WIN", GREEN
    else:
        result, color = "🟥 LOSS", RED
    if queue == "Arena" and p.get("placement"):
        result += f" (#{p['placement']})"

    champion = "Fiddlesticks" if p["championName"] == "FiddleSticks" else p["championName"]
    icon = f"https://ddragon.leagueoflegends.com/cdn/{version}/img/champion/{champion}.png"
    role = p.get("teamPosition")
    header = [queue + (f" · {role.replace('UTILITY', 'SUPPORT').title()}" if role else "")]
    fields = []

    def add(name, value):
        if value:
            fields.append({"name": name, "value": value, "inline": True})

    if not remake and queue not in NO_SCORE:
        r = stats.ranking(info, puuid)
        tag = {"MVP": " · 👑 **MVP**", "ACE": " · 🎖️ **ACE**"}.get(r["tag"], "")
        header.append(f"Score **{r['score']}**/100 · #{r['place']} of {r['players']}{tag}")
        if r["mates"] is not None and r["enemies"] is not None:
            gap = r["mates"] - r["enemies"]
            label = "💪 Good team" if gap > 8 else "🤡 Poor team" if gap < -8 else "⚖️ Even teams"
            header.append(f"{label} (teammates {r['mates']:.0f}, enemies {r['enemies']:.0f})")

    combat = (f"**{p['kills']}/{p['deaths']}/{p['assists']}** ({stats.kda_of(p):.1f} KDA)\n"
              f"Kill participation: {stats.kp_of(info, p):.0%}")
    if more.get("soloKills"):
        combat += f"\nSolo kills: {more['soloKills']}"
    multikill = next((label for key, label in MULTIKILLS if p.get(key)), None)
    if multikill:
        combat += f"\n🔥 {multikill}"
    add("⚔️ Combat", combat)

    damage = p["totalDamageDealtToChampions"]
    share = damage / max(1, sum(x["totalDamageDealtToChampions"] for x in team))
    add("💥 Damage", f"DPM: **{compare(damage / minutes, past and past['dpm'])}**\n"
                     f"{damage:,} · {share:.0%} of the team\nTurrets: {p.get('damageDealtToTurrets', 0):,}")
    add("💰 Farm", f"CS/min: **{compare(stats.cs_of(p) / minutes, past and past['csm'], 1)}**\n"
                   f"{stats.cs_of(p)} CS · {p['goldEarned'] / minutes:.0f} gold/min")

    if rival and not remake:
        add(f"🆚 {rival['championName']}", lane_text(extras.get("timeline"), p, rival))
    vision = f"Score: {p['visionScore']} ({p['visionScore'] / minutes:.1f}/min)"
    vision += f"\nPink wards: {p.get('visionWardsBoughtInGame', 0)}"
    if p.get("totalTimeSpentDead"):
        vision += f"\n💀 Dead {p['totalTimeSpentDead'] / info['gameDuration']:.0%} of the game"
    add("👁️ Vision", vision)
    if extras.get("lobby"):
        add("🎯 Lobby elo", lobby_text(extras["lobby"], p["teamId"], ladder(entry) if entry else None))

    if entry:
        add("🛡️ Rank", rank_text(entry, change))
        if entry["queueType"] == SOLO:
            add("🏆 Road to Master", road_to_master(entry))
        add("📈 LP per game", lp_text(games))
    if len(games) >= 3:
        add("📊 Form", form_text(games))
    champ = [g for g in games if g["champ"] == p["championName"]]
    mastery = extras.get("mastery")
    lines = []
    if len(champ) >= 2:
        c = stats.summary(champ)
        lines.append(f"{c['wins']}W {c['losses']}L ({c['winrate']:.0%}) · {c['kda']:.1f} KDA")
    if mastery:
        lines.append(f"Mastery {mastery['championLevel']} · {mastery['championPoints']:,} pts")
    add(f"🎮 {champion}", "\n".join(lines))

    slug = quote(f"{player['name']}-{player['tag']}")
    server = player["platform"].rstrip("0123456789")
    header.append(f"[OP.GG](https://www.op.gg/summoners/{server}/{slug}) · "
                  f"[DeepLoL](https://www.deeplol.gg/summoner/{server}/{slug}) · [DPM](https://dpm.lol/{slug})")
    ended = info.get("gameEndTimestamp") or info["gameCreation"] + info["gameDuration"] * 1000
    return {
        "author": {"name": f"{player['name']}#{player['tag']}"},
        "title": f"{result} · {champion} · {int(minutes)}m{info['gameDuration'] % 60:02d}",
        "url": f"https://www.leagueofgraphs.com/match/{server}/{match_number(match_id)}",
        "description": "\n".join(header),
        "color": color,
        "thumbnail": {"url": icon},
        "fields": fields,
        "footer": {"text": match_id},
        "timestamp": datetime.fromtimestamp(ended / 1000, timezone.utc).isoformat(),
    }


def send(webhook, embed, dry_run):
    if dry_run:
        print(json.dumps(embed, indent=2, ensure_ascii=False))
        return
    res = request("POST", webhook, json={"embeds": [embed]})
    if res.status_code not in (200, 204):
        raise RiotError(f"Discord refused the message: HTTP {res.status_code}")
    time.sleep(1)


def check_player(player, state, version, dry_run):
    """Post new games, oldest first. `state` advances after each one, so a crash never reposts."""
    webhook = os.getenv(player["webhook_env"], "")
    if not webhook and not dry_run:
        raise RiotError(f"secret {player['webhook_env']} is missing")

    account = riot(player["region"], "/riot/account/v1/accounts/by-riot-id/"
                                     f"{quote(player['name'])}/{quote(player['tag'])}")
    if not account:
        raise RiotError("Riot ID not found (renamed?)")
    puuid = account["puuid"]
    ids = riot(player["region"], f"/lol/match/v5/matches/by-puuid/{puuid}/ids?start=0&count={HISTORY}") or []
    ids.sort(key=match_number)

    entries = {e["queueType"]: e for e in
               riot(player["platform"], f"/lol/league/v4/entries/by-puuid/{puuid}") or []}
    ranks = state.setdefault("ranks", {})

    last = state.get("last_match")
    if last is None:  # new player: start from now
        new = []
        if ids:
            state["last_match"] = ids[-1]
    else:
        new = [i for i in ids if match_number(i) > match_number(last)]

    # Fetch the new games, plus older ones the first time, to fill the history
    history = state.setdefault("history", [])
    known = {g["id"] for g in history}
    wanted = [i for i in ids if i in new or (not history and i not in known)]
    games = []
    for match_id in wanted:
        match = riot(player["region"], f"/lol/match/v5/matches/{match_id}")
        games.append((match_id, match["info"] if match else None))
    # Riot only gives the current rank, so it goes on the newest game of each queue.
    newest = {RANKED.get(info["queueId"]): match_id for match_id, info in games if info}

    posted = 0
    ranks_cache = {}
    for match_id, info in games:
        if info:
            me = next(x for x in info["participants"] if x["puuid"] == puuid)
            queue = RANKED.get(info["queueId"])
            entry = entries.get(queue) if queue and newest[queue] == match_id else None
            change = lp_change(entry, ranks.get(queue)) if match_id in new else None
            exact = None
            if change and snapshot(entry)["games"] - ranks[queue]["games"] == 1:
                exact = ladder(entry) - ranks[queue]["ladder"]
            if not me.get("gameEndedInEarlySurrender") and match_id not in known:
                history.append(stats.record(match_id, info, me, exact))
            ended = info.get("gameEndTimestamp") or info["gameCreation"]
            if match_id in new and time.time() - ended / 1000 < MAX_AGE_HOURS * 3600:
                extras = {
                    "timeline": riot(player["region"], f"/lol/match/v5/matches/{match_id}/timeline"),
                    "mastery": riot(player["platform"], "/lol/champion-mastery/v4/champion-masteries/by-puuid/"
                                                        f"{puuid}/by-champion/{me['championId']}"),
                    "lobby": lobby_ranks(player, info, queue, ranks_cache) if queue else None,
                }
                same_queue = [g for g in history if g["queue"] == info["queueId"]]
                embed = build_embed(player, match_id, info, puuid, version, entry, change, extras, same_queue)
                try:
                    send(webhook, embed, dry_run)
                except RiotError:
                    if history and history[-1]["id"] == match_id:
                        history.pop()  # it will be recorded when the post succeeds
                    raise
                posted += 1
        if match_id in new:
            state["last_match"] = match_id
    del history[:-KEEP_GAMES]

    for queue in (SOLO, FLEX):
        if queue in entries:
            ranks[queue] = snapshot(entries[queue])
    print(f"{player['name']}#{player['tag']}: {len(new)} new, {posted} posted")


def load_state(players):
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text("utf-8"))
    state = {"players": {}}
    if LEGACY_FILE.exists() and len(players) == 1:
        key = f"{players[0]['name']}#{players[0]['tag']}"
        state["players"][key] = {"last_match": LEGACY_FILE.read_text("utf-8").strip()}
    return state


def main():
    dry_run = "--dry-run" in sys.argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # emojis on Windows consoles
    players = json.loads((ROOT / "players.json").read_text("utf-8"))
    state = load_state(players)
    version = request("GET", "https://ddragon.leagueoflegends.com/api/versions.json").json()[0]

    failed = False
    for player in players:
        key = f"{player['name']}#{player['tag']}"
        try:
            check_player(player, state["players"].setdefault(key, {}), version, dry_run)
        except RiotError as e:
            failed = True
            print(f"::error::{key}: {e}")

    if time.time() - state.get("heartbeat", 0) > HEARTBEAT_DAYS * 86400:
        state["heartbeat"] = int(time.time())
    if not dry_run:
        STATE_FILE.write_text(json.dumps(state, separators=(",", ":")).replace('{"id"', '\n{"id"') + "\n", "utf-8")
    return 1 if failed else 0  # a red run makes GitHub send an email


if __name__ == "__main__":
    sys.exit(main())
