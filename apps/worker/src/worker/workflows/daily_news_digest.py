"""Daily news digest: NYT, Chicago Tribune and Denver Post -> one cited Outlook email.

Token-lean by design: news is fetched as free RSS (no model tokens), deduplication reads
the previously sent digest emails (no model tokens), and the model is called exactly
twice per run on a small model — once to classify all candidates in a single batched
request, once to summarize only the stories that survive filtering, also batched.
"""

import os
import re
import xml.etree.ElementTree as ET
from datetime import timedelta
from typing import Literal

import mistralai.workflows as workflows
from pydantic import BaseModel

MODEL = "mistral-small-latest"

DIGEST_SUBJECT = "Daily News Digest"

# Free public feeds. NYT serves its own RSS; the Tribune and Denver Post block direct
# feed requests from datacenter IPs, so their latest stories come from Google News RSS
# site: queries, which carry the outlet name in <source>.
FEEDS: dict[str, list[tuple[str, int]]] = {
    "New York Times": [
        ("https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml", 4),
        ("https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", 4),
        ("https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml", 4),
        ("https://rss.nytimes.com/services/xml/rss/nyt/Education.xml", 4),
        ("https://rss.nytimes.com/services/xml/rss/nyt/Climate.xml", 4),
        ("https://rss.nytimes.com/services/xml/rss/nyt/Science.xml", 4),
    ],
    "Chicago Tribune": [
        ("https://news.google.com/rss/search?q=site:chicagotribune.com+when:1d&hl=en-US&gl=US&ceid=US:en", 15),
    ],
    "Denver Post": [
        ("https://news.google.com/rss/search?q=site:denverpost.com+when:1d&hl=en-US&gl=US&ceid=US:en", 15),
    ],
}

SOURCE_ORDER = ["New York Times", "Chicago Tribune", "Denver Post"]
MAX_PER_SOURCE = 5
TITLE_CHARS = 200
SNIPPET_CHARS = 300

Topic = Literal["tech", "legislative", "higher_ed", "environment", "none"]


class Story(BaseModel):
    section: str
    title: str
    link: str
    snippet: str
    key: str


class DailyDigestInput(BaseModel):
    dry_run: bool = False


class DailyDigestOutput(BaseModel):
    sent: bool
    subject: str
    story_count: int
    html: str


class TopicLabel(BaseModel):
    id: int
    topic: Topic


class Classification(BaseModel):
    labels: list[TopicLabel]


class StorySummary(BaseModel):
    id: int
    summary: str


class Summaries(BaseModel):
    items: list[StorySummary]


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _dedup_key(link: str, guid: str) -> str:
    return (guid or link).strip().lower().rstrip("/")


def parse_feed(section: str, xml_bytes: bytes, cap: int) -> list[Story]:
    """Pure RSS 2.0 / Atom parser; kept out of activities so tests need no worker."""
    root = ET.fromstring(xml_bytes)
    atom = "{http://www.w3.org/2005/Atom}"
    entries = root.findall(".//item") or root.findall(f".//{atom}entry")
    items: list[Story] = []
    for entry in entries[:cap]:
        def text(tag: str) -> str:
            el = entry.find(tag)
            if el is None:
                el = entry.find(f"{atom}{tag}")
            return el.text or "" if el is not None else ""

        title = _truncate(_strip_html(text("title")), TITLE_CHARS)
        link = text("link")
        if not link:
            link_el = entry.find(f"{atom}link")
            link = link_el.get("href", "") if link_el is not None else ""
        snippet = _truncate(_strip_html(text("description") or text("summary")), SNIPPET_CHARS)
        guid = text("guid") or text("id")
        if not title or not link:
            continue
        items.append(Story(section=section, title=title, link=link, snippet=snippet, key=_dedup_key(link, guid)))
    return items


def normalize_seen_links(html_bodies: list[str]) -> set[str]:
    seen: set[str] = set()
    for body in html_bodies:
        for url in re.findall(r'href="([^"]+)"', body):
            seen.add(url.strip().lower().rstrip("/"))
    return seen


def compose_html(subject: str, sections: dict[str, list[dict[str, str]]]) -> str:
    """Pure HTML composer: one cited section per outlet, in SOURCE_ORDER."""
    parts = [
        f"<h1>{subject}</h1>",
        "<p>Top stories from the New York Times, Chicago Tribune, and Denver Post, "
        "filtered to tech industry, legislative, higher-education, and environmental news.</p>",
    ]
    for source in SOURCE_ORDER:
        stories = sections.get(source, [])
        parts.append(f"<h2>{source}</h2>")
        if not stories:
            parts.append("<p><em>No qualifying stories today.</em></p>")
            continue
        parts.append("<ul>")
        for story in stories:
            parts.append(
                f'<li><a href="{story["link"]}">{story["title"]}</a> '
                f'<em>(Source: {source})</em><br/>{story["summary"]}</li>'
            )
        parts.append("</ul>")
    return "".join(parts)


def _env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise workflows.WorkflowError(f"missing_config_{name.lower()}", non_retryable=True)
    return value


@workflows.activity(
    name="news-digest-fetch-feed",
    start_to_close_timeout=timedelta(seconds=30),
    retry_policy_max_attempts=3,
    retry_policy_backoff_coefficient=2.0,
)
async def fetch_feed(section: str, url: str, cap: int) -> list[Story]:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            response = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
    except httpx.RequestError:
        raise workflows.WorkflowError("feed_unavailable") from None
    if response.status_code != 200:
        retryable = response.status_code in {429, 502, 503, 504}
        raise workflows.WorkflowError(f"feed_http_{response.status_code}", non_retryable=not retryable)
    return parse_feed(section, response.content, cap)


@workflows.activity(
    name="news-digest-graph-token",
    start_to_close_timeout=timedelta(seconds=20),
    retry_policy_max_attempts=3,
)
async def graph_token() -> str:
    import httpx

    data = {
        "grant_type": "client_credentials",
        "client_id": _env("MS_CLIENT_ID"),
        "client_secret": _env("MS_CLIENT_SECRET"),
        "scope": "https://graph.microsoft.com/.default",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                f"https://login.microsoftonline.com/{_env('MS_TENANT_ID')}/oauth2/v2.0/token", data=data
            )
    except httpx.RequestError:
        raise workflows.WorkflowError("graph_unavailable") from None
    if response.status_code != 200:
        raise workflows.WorkflowError("graph_token_failed", non_retryable=True)
    return response.json()["access_token"]


@workflows.activity(
    name="news-digest-recent-digest-links",
    start_to_close_timeout=timedelta(seconds=30),
    retry_policy_max_attempts=3,
)
async def recent_digest_bodies(token: str) -> list[str]:
    """Bodies of the last digest emails; the workflow turns them into a seen-URL set."""
    import httpx

    mailbox = _env("DIGEST_MAILBOX")
    url = (
        f"https://graph.microsoft.com/v1.0/users/{mailbox}/messages"
        f"?$filter=contains(subject,'{DIGEST_SUBJECT}')"
        "&$select=subject,body,receivedDateTime&$orderby=receivedDateTime desc&$top=10"
    )
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
    except httpx.RequestError:
        raise workflows.WorkflowError("graph_unavailable") from None
    if response.status_code != 200:
        raise workflows.WorkflowError("graph_list_failed", non_retryable=True)
    return [m.get("body", {}).get("content", "") for m in response.json().get("value", [])]


@workflows.activity(
    name="news-digest-classify",
    start_to_close_timeout=timedelta(seconds=90),
    retry_policy_max_attempts=2,
)
async def classify_stories(stories: list[Story]) -> dict[int, Topic]:
    """One batched call: every candidate classified in a single request."""
    from mistralai.workflows.plugins.mistralai import (
        ChatCompletionRequest,
        SystemMessage,
        UserMessage,
        chat_parse_to_model,
    )

    listing = "\n".join(f"{i}. [{s.section}] {s.title} — {s.snippet}" for i, s in enumerate(stories))
    request = ChatCompletionRequest(
        model=MODEL,
        temperature=0,
        messages=[
            SystemMessage(
                content=(
                    "Classify each news item into exactly one topic: tech (technology industry), "
                    "legislative (laws, regulation, government policy), higher_ed (colleges, universities, "
                    "academia), environment (climate, energy, environment), or none (anything else, including "
                    "personal blogs, lifestyle, sports, crime, obituaries). Reply with the JSON schema only."
                )
            ),
            UserMessage(content=listing),
        ],
    )
    result = await chat_parse_to_model(Classification, request)
    return {label.id: label.topic for label in result.labels}


@workflows.activity(
    name="news-digest-summarize",
    start_to_close_timeout=timedelta(seconds=120),
    retry_policy_max_attempts=2,
)
async def summarize_stories(stories: list[Story]) -> dict[int, str]:
    """One batched call: summaries for the kept stories only, max two sentences each."""
    from mistralai.workflows.plugins.mistralai import (
        ChatCompletionRequest,
        SystemMessage,
        UserMessage,
        chat_parse_to_model,
    )

    listing = "\n".join(f"{i}. [{s.section}] {s.title} — {s.snippet}" for i, s in enumerate(stories))
    request = ChatCompletionRequest(
        model=MODEL,
        temperature=0.3,
        max_tokens=1200,
        messages=[
            SystemMessage(
                content=(
                    "Write a 1-2 sentence summary of each news item, grounded only in its title and "
                    "snippet. Do not invent facts. Reply with the JSON schema only."
                )
            ),
            UserMessage(content=listing),
        ],
    )
    result = await chat_parse_to_model(Summaries, request)
    return {item.id: item.summary for item in result.items}


@workflows.activity(
    name="news-digest-send-email",
    start_to_close_timeout=timedelta(seconds=30),
    retry_policy_max_attempts=2,
)
async def send_email(token: str, subject: str, html: str) -> None:
    import httpx

    mailbox = _env("DIGEST_MAILBOX")
    payload = {
        "message": {
            "subject": subject,
            "body": {"contentType": "HTML", "content": html},
            "toRecipients": [{"emailAddress": {"address": mailbox}}],
        }
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(
                f"https://graph.microsoft.com/v1.0/users/{mailbox}/sendMail",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
    except httpx.RequestError:
        raise workflows.WorkflowError("graph_unavailable") from None
    if response.status_code not in {202, 200}:
        raise workflows.WorkflowError("graph_send_failed", non_retryable=True)


@workflows.workflow.define(name="daily-news-digest")
class DailyNewsDigest:
    @workflows.workflow.entrypoint
    async def run(self, data: DailyDigestInput) -> DailyDigestOutput:
        stories: list[Story] = []
        for section, feeds in FEEDS.items():
            for url, cap in feeds:
                stories.extend(await fetch_feed(section, url, cap))

        unique: dict[str, Story] = {}
        for story in stories:
            unique.setdefault(story.key, story)
        candidates = list(unique.values())

        seen: set[str] = set()
        token = ""
        if not data.dry_run:
            token = await graph_token()
            seen = normalize_seen_links(await recent_digest_bodies(token))
        fresh = [s for s in candidates if s.key not in seen and s.link.strip().lower().rstrip("/") not in seen]

        topics = await classify_stories(fresh) if fresh else {}
        kept = [s for i, s in enumerate(fresh) if topics.get(i, "none") != "none"]

        by_section: dict[str, list[Story]] = {section: [] for section in SOURCE_ORDER}
        for story in kept:
            by_section[story.section if story.section in by_section else SOURCE_ORDER[0]].append(story)
        for section in SOURCE_ORDER:
            by_section[section] = by_section[section][:MAX_PER_SOURCE]

        selected = [(section, s) for section in SOURCE_ORDER for s in by_section[section]]
        summaries = await summarize_stories([s for _, s in selected]) if selected else {}

        subject = f"{DIGEST_SUBJECT} — {workflows.workflow.now().date().isoformat()}"
        sections: dict[str, list[dict[str, str]]] = {}
        for idx, (section, story) in enumerate(selected):
            sections.setdefault(section, []).append(
                {"title": story.title, "link": story.link, "summary": summaries.get(idx, story.snippet)}
            )
        html = compose_html(subject, sections)

        sent = False
        if not data.dry_run:
            await send_email(token, subject, html)
            sent = True

        return DailyDigestOutput(sent=sent, subject=subject, story_count=len(selected), html=html)
