import copy
import time
import unittest
from unittest import mock

import OPGG_ as bot
import stats

PLAYER = {"name": "Me", "tag": "669", "region": "europe", "platform": "euw1", "webhook_env": "HOOK"}


def entry(tier="DIAMOND", rank="II", lp=40, wins=11, losses=10, queue=bot.SOLO):
    return {"queueType": queue, "tier": tier, "rank": rank, "leaguePoints": lp, "wins": wins, "losses": losses}


def match(queue=420, age_hours=1, win=True, **extra):
    def one(puuid, team):
        return {"puuid": puuid, "teamId": team, "championName": "Ahri", "win": win, "kills": 5, "deaths": 0,
                "assists": 5, "totalMinionsKilled": 200, "neutralMinionsKilled": 0, "goldEarned": 12000,
                "visionScore": 20, "totalDamageDealtToChampions": 20000, "teamPosition": "MIDDLE",
                "participantId": team // 100, "championId": 103}
    me = {**one("me", 100), **extra}
    end = (time.time() - age_hours * 3600) * 1000
    return {"info": {"queueId": queue, "gameDuration": 1805, "gameCreation": end - 1805000,
                     "gameEndTimestamp": end, "participants": [me, one("foe", 200)]}}


class Notifier(unittest.TestCase):
    def play(self, matches, entries=(), state=None, fail_after=None):
        sent = []

        def riot(host, path):
            if "by-riot-id" in path:
                return {"puuid": "me"}
            if "/ids" in path:
                return list(reversed(list(matches)))
            if "/entries/" in path:
                return copy.deepcopy(list(entries))
            if path.endswith("/timeline"):
                frame = {str(i): {"totalGold": 5000 * i, "minionsKilled": 90, "jungleMinionsKilled": 0, "xp": 6000}
                         for i in (1, 2)}
                return {"info": {"frames": [{"participantFrames": frame}] * 31}}
            if "/champion-masteries/" in path:
                return {"championLevel": 7, "championPoints": 100000}
            return matches[path.rsplit("/", 1)[1]]

        def send(webhook, embed, dry_run):
            if fail_after is not None and len(sent) >= fail_after:
                raise bot.RiotError("discord down")
            sent.append(embed)

        state = {"last_match": "EUW1_0"} if state is None else state
        with mock.patch.object(bot, "riot", riot), mock.patch.object(bot, "send", send), \
                mock.patch.dict("os.environ", {"HOOK": "x"}):
            try:
                bot.check_player(PLAYER, state, "1.0", False)
            except bot.RiotError:
                pass
        return sent, state

    def names(self, embed):
        return [f["name"] for f in embed["fields"]]

    def test_no_game_lost_and_chronological(self):
        sent, state = self.play({f"EUW1_{i}": match() for i in range(1, 11)})
        self.assertEqual([e["footer"]["text"] for e in sent], [f"EUW1_{i}" for i in range(1, 11)])
        self.assertEqual(state["last_match"], "EUW1_10")

    def test_unranked_player_is_posted(self):
        sent, _ = self.play({"EUW1_1": match()})
        self.assertEqual(len(sent), 1)
        self.assertNotIn("🛡️ Rank", self.names(sent[0]))

    def test_old_games_skipped(self):
        sent, state = self.play({"EUW1_1": match(age_hours=500), "EUW1_2": match()})
        self.assertEqual(len(sent), 1)
        self.assertEqual(state["last_match"], "EUW1_2")

    def test_new_player_does_not_flood(self):
        sent, state = self.play({"EUW1_1": match(), "EUW1_2": match()}, state={})
        self.assertEqual((sent, state["last_match"]), ([], "EUW1_2"))

    def test_crash_resumes_without_repost(self):
        games = {f"EUW1_{i}": match() for i in (1, 2, 3)}
        _, state = self.play(games, fail_after=1)
        self.assertEqual(state["last_match"], "EUW1_1")
        sent, _ = self.play(games, state=state)
        self.assertEqual([e["footer"]["text"] for e in sent], ["EUW1_2", "EUW1_3"])

    def test_deleted_match_does_not_block(self):
        sent, _ = self.play({"EUW1_1": None, "EUW1_2": match()})
        self.assertEqual(len(sent), 1)

    def test_rank_only_on_newest_ranked_game(self):
        before = {bot.SOLO: bot.snapshot(entry(rank="III", lp=90, wins=10))}
        sent, _ = self.play({"EUW1_1": match(), "EUW1_2": match(), "EUW1_3": match(queue=450)}, [entry(rank="II", lp=10)],
                            {"last_match": "EUW1_0", "ranks": before})
        self.assertEqual(["🛡️ Rank" in self.names(e) for e in sent], [False, True, False])
        self.assertIn("+20 LP", str(sent[1]))

    def test_ladder(self):
        self.assertEqual(bot.road_to_master(entry("DIAMOND", "I", 80)), "20 LP (~1 net wins)")
        self.assertEqual(bot.road_to_master(entry("EMERALD", "I", 100)), "400 LP (~20 net wins)")
        self.assertEqual(bot.road_to_master(entry("MASTER", "I", 50)), "Reached: Master")

    def test_lp_change(self):
        old = bot.snapshot(entry(lp=20, wins=8))
        self.assertEqual(bot.lp_change(entry(), old), "+20 LP over 3 games")
        self.assertIsNone(bot.lp_change(entry(wins=1, losses=0), old))
        self.assertIsNone(bot.lp_change(entry(), None))

    def test_exact_lp_recorded_once(self):
        before = {bot.SOLO: bot.snapshot(entry(lp=20, wins=10))}
        _, state = self.play({"EUW1_1": match()}, [entry()], {"last_match": "EUW1_0", "ranks": before})
        self.assertEqual([g["lp"] for g in state["history"]], [20])
        sent, state = self.play({"EUW1_1": match()}, [entry()], state)
        self.assertEqual((sent, len(state["history"])), ([], 1))

    def test_failed_post_not_in_history(self):
        _, state = self.play({"EUW1_1": match(), "EUW1_2": match()}, fail_after=1)
        self.assertEqual([g["id"] for g in state["history"]], ["EUW1_1"])

    def test_discord_limits(self):
        sent, _ = self.play({f"EUW1_{i}": match() for i in range(1, 11)}, [entry()])
        for e in sent:
            self.assertLessEqual(len(e["fields"]), 25)
            self.assertTrue(all(0 < len(f["value"]) <= 1024 for f in e["fields"]))

    def test_lane_and_streak(self):
        sent, _ = self.play({"EUW1_1": match()})
        self.assertIn("Lost lane", str(sent[0]))
        self.assertEqual(stats.streak([{"win": w} for w in (True, False, False)]), -2)

    def test_ladder_name(self):
        self.assertEqual(bot.ladder_name(bot.ladder(entry("EMERALD", "I", 26))), "Emerald I")
        self.assertEqual(bot.ladder_name(2800), "Master+ 0 LP")

    def test_remake(self):
        sent, _ = self.play({"EUW1_1": match(win=False, gameEndedInEarlySurrender=True)})
        self.assertIn("REMAKE", sent[0]["title"])


if __name__ == "__main__":
    unittest.main()
