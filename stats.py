"""Pure stat computations on match-v5 data. No network access here."""
from statistics import mean

# Weight of each component in the performance score
WEIGHTS = {"kda": 25, "kp": 15, "deaths": 10, "damage": 20, "gold": 10, "cs": 5, "vision": 5, "objectives": 10}
SUPPORT_WEIGHTS = {"kda": 25, "kp": 25, "deaths": 10, "damage": 8, "gold": 5, "cs": 0, "vision": 20, "objectives": 2}


def cs_of(p):
    return p["totalMinionsKilled"] + p["neutralMinionsKilled"]


def kda_of(p):
    return (p["kills"] + p["assists"]) / max(1, p["deaths"])


def team_of(info, p):
    return [x for x in info["participants"] if x["teamId"] == p["teamId"]]


def rival_of(info, p):
    role = p.get("teamPosition")
    return next((x for x in info["participants"]
                 if role and x["teamId"] != p["teamId"] and x.get("teamPosition") == role), None)


def kp_of(info, p):
    return min(1, (p["kills"] + p["assists"]) / max(1, sum(x["kills"] for x in team_of(info, p))))


def score(info, p):
    """0-100, 50 = average. Compares with the lane opponent, or with the lobby when there are no lanes."""
    rival = rival_of(info, p)

    def duel(get):
        mine = get(p)
        other = get(rival) if rival else mean(get(x) for x in info["participants"])
        return mine / (mine + other) if mine + other else 0.5

    deaths = sum(x["deaths"] for x in team_of(info, p))
    parts = {
        "kda": kda_of(p) / (kda_of(p) + 3),
        "kp": kp_of(info, p),
        "deaths": max(0, 1 - 2.5 * p["deaths"] / max(1, deaths)),
        "damage": duel(lambda x: x["totalDamageDealtToChampions"]),
        "gold": duel(lambda x: x["goldEarned"]),
        "cs": duel(cs_of),
        "vision": duel(lambda x: x["visionScore"]),
        "objectives": duel(lambda x: x.get("damageDealtToObjectives", 0)),
    }
    weights = SUPPORT_WEIGHTS if p.get("teamPosition") == "UTILITY" else WEIGHTS
    average = sum(parts[k] * w for k, w in weights.items()) / sum(weights.values())
    return round(max(0, min(100, 50 + (average - 0.5) * 160 + (4 if p["win"] else -4))))


def ranking(info, puuid):
    """Score, place in the lobby, MVP/ACE tag, and the average score of teammates and enemies."""
    scores = {x["puuid"]: score(info, x) for x in info["participants"]}
    me = next(x for x in info["participants"] if x["puuid"] == puuid)
    team = [x["puuid"] for x in team_of(info, me)]
    mates = [scores[x] for x in team if x != puuid]
    enemies = [s for x, s in scores.items() if x not in team]
    mine = scores[puuid]
    tag = ("MVP" if me["win"] else "ACE") if mine == max(scores[x] for x in team) else None
    return {"score": mine, "place": 1 + sum(s > mine for s in scores.values()), "players": len(scores), "tag": tag,
            "mates": mean(mates) if mates else None, "enemies": mean(enemies) if enemies else None}


def lane_diff(timeline, me, rival, minute):
    """Gold, CS and XP lead over the lane opponent at a given minute, or None if the game was shorter."""
    frames = timeline["info"]["frames"]
    # The last frame is the end of the game, not a full minute
    if minute >= len(frames) - 1:
        return None
    a, b = (frames[minute]["participantFrames"][str(x["participantId"])] for x in (me, rival))
    cs = [f["minionsKilled"] + f["jungleMinionsKilled"] for f in (a, b)]
    return {"gold": a["totalGold"] - b["totalGold"], "cs": cs[0] - cs[1], "xp": a["xp"] - b["xp"]}


def record(match_id, info, p, lp=None):
    """Compact summary kept in state.json to compute form and averages."""
    minutes = max(1, info["gameDuration"]) / 60
    return {
        "id": match_id, "end": int((info.get("gameEndTimestamp") or info["gameCreation"]) / 1000),
        "queue": info["queueId"], "champ": p["championName"], "win": p["win"], "score": score(info, p),
        "k": p["kills"], "d": p["deaths"], "a": p["assists"], "csm": round(cs_of(p) / minutes, 1),
        "dpm": round(p["totalDamageDealtToChampions"] / minutes), "lp": lp,
    }


def streak(games):
    """+3 = three wins in a row, -2 = two losses. `games` is oldest first."""
    if not games:
        return 0
    count = 0
    for g in reversed(games):
        if g["win"] != games[-1]["win"]:
            break
        count += 1
    return count if games[-1]["win"] else -count


def summary(games):
    wins = sum(g["win"] for g in games)
    return {"games": len(games), "wins": wins, "losses": len(games) - wins, "winrate": wins / len(games),
            "kda": sum(g["k"] + g["a"] for g in games) / max(1, sum(g["d"] for g in games)),
            "score": mean(g["score"] for g in games), "csm": mean(g["csm"] for g in games),
            "dpm": mean(g["dpm"] for g in games)}
