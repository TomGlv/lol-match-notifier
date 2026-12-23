# lol-match-notifier

> Riot API match notifier: posts every new League of Legends game and rank update to Discord, on a GitHub Actions cron.

## How it works
- **GitHub Actions** cron, requested every 10 minutes (GitHub often runs it far less, so each run looks back over the last 30 matches)
- Discord **embed** per game:
  - performance **score** out of 100 (own formula, in `stats.py`), place in the lobby, **MVP / ACE**, good or poor team
  - lane result from the match timeline: gold, CS and XP lead at 10 and 15 minutes
  - rank, **LP won or lost**, average LP per win and per loss, LP left to reach Master
  - **lobby elo**: average current rank of allies and enemies, compared with the player
  - DPM and CS/min against the player's own average, recent form, streak, champion win rate and mastery
- State (last match, rank, last 100 games) is saved in `state.json` and committed by the workflow. A monthly heartbeat commit stops GitHub from disabling the cron
- Games older than 48 h are skipped, so a long outage does not flood the channel
- An invalid Riot key or a Discord error makes the run fail, so GitHub sends an email

## Setup
Repository secrets: `RIOT_KEY`, `WEBHOOK`. Players are listed in `players.json`; `webhook_env` names the secret to use (a new one must also be added to the workflow `env`).

```
python OPGG_.py --dry-run    # prints the embeds, posts nothing
python -m unittest           # offline tests
```

Python · requests · Riot Games API · GitHub Actions · Discord webhooks

---
Made by [Tom Galvan](https://tomglv.dev) · Bachelor in AI, ECE Paris

