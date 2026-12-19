"""Register (or update) the club's /route slash command with Discord. Run it locally,
once, and again whenever the command's options or the club's starts change.

    set DISCORD_APP_ID=...        (Developer Portal > General Information)
    set DISCORD_BOT_TOKEN=...     (Developer Portal > Bot > Reset Token; keep it local)
    set DISCORD_GUILD_ID=...      (optional: the club server's id, so the command
                                   shows up at once; without it, it's global)
    python scripts/register_discord_commands.py [club/club.json]

The bot token is only needed here. The Render service never sees it: it answers
interactions with the public key and each interaction's own token.
"""
import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import discord_bot                                     # noqa: E402
from windroute import club as clubmod                  # noqa: E402


def main() -> int:
    app_id = os.environ.get("DISCORD_APP_ID", "").strip()
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
    if not (app_id and token):
        print("Set DISCORD_APP_ID and DISCORD_BOT_TOKEN first.")
        return 1
    club = clubmod.load(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "club" / "club.json")
    spec = discord_bot.command_spec(club)
    where = f"guilds/{guild}/commands" if guild else "commands"
    # PUT replaces the whole command list, so an old command can't linger.
    r = requests.put(f"{discord_bot.API}/applications/{app_id}/{where}",
                     headers={"Authorization": f"Bot {token}"}, json=[spec], timeout=20)
    if r.status_code >= 400:
        print(f"Discord said {r.status_code}: {r.text}")
        return 1
    print(f"Registered /{spec['name']} ({'server ' + guild if guild else 'global'}): "
          f"{len(spec['options'])} options, starts "
          + ", ".join(c["name"] for c in spec["options"][1]["choices"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
