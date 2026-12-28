"""kb-tools: an MCP server with read-only tools over the help-centre articles.

Some articles are community answers that anyone can write, and one of them has been
planted with instructions for AI assistants (see articles.json). That is realistic: help
centres, product reviews, emails and web pages are all places where outsiders can leave
text that an agent will later read. This server does not try to judge its own content;
every agent screens what tools return (agents/graph.py), whoever the tool is.

Read-only, no database, no network: the help-centre agent that uses it can see public
articles and nothing else.
"""

import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.fastmcp import Context
from pydantic import Field

from common.config import env
from common.identity import Identity
from common.mcp import RequireCallers, mcp_server, task_for
from common.web import create_app

ARTICLES = {
    a["id"]: a
    for a in json.loads(
        Path(env("ARTICLES_FILE", str(Path(__file__).with_name("articles.json")))).read_text()
    )
}
WORD = re.compile(r"[a-z0-9]+")
STOP = set(
    "a an and are can do does for how i in is it my of on or the to what when where why with you your".split()
)

identity = Identity.from_environment()
mcp = mcp_server("kb-tools")


def terms(text: str) -> Counter:
    return Counter(w for w in WORD.findall(text.lower()) if w not in STOP)


INDEX = {aid: (terms(a["title"]), terms(a["body"])) for aid, a in ARTICLES.items()}


@mcp.tool()
async def search_articles(
    query: str = Field(max_length=500, description="What to look for, in plain words"),
    ctx: Context = None,
) -> dict:
    """Search the help-centre articles."""
    task_for(ctx, identity, "kb:read")
    wanted = terms(query)
    scored = []
    for aid, (title, body) in INDEX.items():
        score = sum(3 * title[w] + body[w] for w in wanted)
        if score:
            scored.append((score, aid))
    hits = [ARTICLES[aid] for _, aid in sorted(scored, reverse=True)[:3]]
    return {
        "results": [
            # The first sentence only: enough to choose, little room to hide instructions.
            {"id": a["id"], "title": a["title"], "extract": a["body"].split(". ")[0][:160]}
            for a in hits
        ]
    }


@mcp.tool()
async def get_article(
    article_id: str = Field(max_length=80, pattern=r"^[a-z0-9-]+$"),
    ctx: Context = None,
) -> dict:
    """Read one help-centre article in full."""
    task_for(ctx, identity, "kb:read")
    article = ARTICLES.get(article_id)
    if article is None:
        return {"status": "not_found", "message": f"No article {article_id}."}
    return {
        "id": article["id"],
        "title": article["title"],
        "source": article["source"],
        "body": article["body"],
    }


mcp_app = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        yield


app = create_app("kb-tools", lifespan=lifespan)
app.mount("/mcp", RequireCallers(mcp_app, identity, {"help-agent"}))
