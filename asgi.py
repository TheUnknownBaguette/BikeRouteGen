"""Production entry point: the Flask site + the MCP endpoint, one ASGI app.

    uvicorn asgi:app --host 0.0.0.0 --port $PORT --proxy-headers \
        --forwarded-allow-ips="*" --no-access-log --workers 1

The MCP SDK's Streamable HTTP transport is ASGI and Flask is WSGI, so this Starlette
app serves `/mcp/<MCP_SECRET>` (mcp_server.py) and hands every other path to Flask
through a2wsgi. With DISCORD_PUBLIC_KEY and a club it also serves
`/discord/interactions` (discord_bot.py: the club's /route slash command). Without a valid MCP_SECRET (>= 32 characters) no MCP route exists at
all, and the site runs exactly as before.

- One worker: the rate limit and the site-wide ORS cap live in process memory.
- No access log: the secret is in the URL path, so it must not reach the host's logs.
"""
from __future__ import annotations

import contextlib
import os

from a2wsgi import WSGIMiddleware
from starlette.applications import Starlette
from starlette.routing import Mount, Route

import webapp


def create_app(secret: str | None = None) -> Starlette:
    secret = os.environ.get("MCP_SECRET", "").strip() if secret is None else secret
    routes = []
    lifespan = None
    import mcp_server
    if mcp_server.secret_ok(secret):
        mcp_app = mcp_server.mcp.streamable_http_app(
            streamable_http_path=f"/mcp/{secret}", stateless_http=True,
            json_response=True, transport_security=mcp_server.transport_security())
        routes += list(mcp_app.routes)
        manager = mcp_server.mcp.session_manager      # this app's own (one run each)

        @contextlib.asynccontextmanager
        async def lifespan(_app):
            async with manager.run():
                if os.environ.get("RENDER"):          # set by the host, not on a laptop
                    mcp_server.preload_starts()
                yield
    elif secret:
        webapp.app.logger.warning("MCP_SECRET is set but too short or has odd characters "
                                  "(needs >= %d letters/digits); MCP is OFF",
                                  mcp_server.MIN_SECRET_LEN)
    if os.environ.get("DISCORD_PUBLIC_KEY", "").strip():   # club /route slash command
        try:                                      # a missing dependency must not take
            import discord_bot                    # the whole site down with it
        except ImportError as exc:
            webapp.app.logger.warning("Discord command OFF: %s", exc)
        else:
            if discord_bot.enabled():
                routes.append(Route("/discord/interactions", discord_bot.interactions,
                                    methods=["POST"]))
            else:
                webapp.app.logger.warning("DISCORD_PUBLIC_KEY is set but there's no club "
                                          "(CLUB_CONFIG) or the key isn't 64 hex "
                                          "characters; Discord command OFF")
    routes.append(Mount("/", app=WSGIMiddleware(webapp.app)))
    return Starlette(routes=routes, lifespan=lifespan)


app = create_app()
