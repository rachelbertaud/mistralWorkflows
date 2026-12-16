import asyncio
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest
from mistralai.workflows.testing import create_test_worker

from worker.workflows import daily_news_digest as dnd
from worker.workflows.daily_news_digest import DailyNewsDigest

RSS_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>{title}</title>
{items}
</channel></rss>"""

ITEM_TEMPLATE = """<item><title>{title}</title><link>{link}</link>
<guid>{link}</guid><description>{desc}</description></item>"""


def _rss(items: list[tuple[str, str, str]]) -> bytes:
    body = "".join(ITEM_TEMPLATE.format(title=t, link=l, desc=d) for t, l, d in items)
    return RSS_TEMPLATE.format(title="feed", items=body).encode()


NYT_ITEMS = [
    ("AI chips maker beats forecast", "https://example.com/nyt-tech-1", "Semiconductor firm XYZ beat earnings on AI demand."),
    ("Senate panel advances data bill", "https://example.com/nyt-pol-1", "A Senate committee advanced a data privacy bill."),
    ("Old story already sent", "https://example.com/old-1", "This one appeared in yesterday's digest."),
]
TRIBUNE_ITEMS = [
    ("Campus protest at state university", "https://example.com/tribune-ed-1", "Students protested at a state university quad."),
]
FEED_ITEMS = NYT_ITEMS + TRIBUNE_ITEMS


def test_parse_feed_rss_caps_and_strips_html() -> None:
    items = dnd.parse_feed("New York Times", _rss(FEED_ITEMS), cap=2)
    assert len(items) == 2
    assert items[0].section == "New York Times"
    assert items[0].key == "https://example.com/nyt-tech-1"
    assert "<" not in items[0].snippet


def test_parse_feed_skips_items_without_link() -> None:
    xml = b'<rss version="2.0"><channel><item><title>No link</title></item></channel></rss>'
    assert dnd.parse_feed("Denver Post", xml, cap=5) == []


def test_normalize_seen_links() -> None:
    seen = dnd.normalize_seen_links(['<a href="https://Example.com/A/">x</a>', '<a href="https://example.com/a">y</a>'])
    assert seen == {"https://example.com/a"}


def test_compose_html_has_cited_section_per_outlet() -> None:
    html = dnd.compose_html(
        "Daily News Digest — 2026-12-16",
        {
            "New York Times": [{"title": "T", "link": "https://example.com/t", "summary": "S."}],
            "Chicago Tribune": [],
            "Denver Post": [{"title": "D", "link": "https://example.com/d", "summary": "R."}],
        },
    )
    assert html.count("<h2>") == 3
    assert "(Source: New York Times)" in html and "(Source: Denver Post)" in html
    assert "No qualifying stories today." in html


async def _fake_send(_self: Any, request: httpx.Request, **kwargs: Any) -> httpx.Response:
    url = str(request.url)
    if "login.microsoftonline.com" in url:
        return httpx.Response(200, json={"access_token": "tok"})
    if "/messages" in url and "$filter" in url:
        body = '<a href="https://example.com/old-1">old</a>'
        return httpx.Response(200, json={"value": [{"body": {"content": body}}]})
    if url.endswith("/sendMail"):
        _fake_send.sent.append(json.loads(request.content))
        return httpx.Response(202)
    if "chicagotribune.com" in url:
        return httpx.Response(200, content=_rss(TRIBUNE_ITEMS))
    if "rss.nytimes.com" in url or "news.google.com" in url:
        return httpx.Response(200, content=_rss(NYT_ITEMS))
    return httpx.Response(404)


_fake_send.sent = []


async def _fake_parse(model_class: type, request: Any) -> Any:
    listing = request.messages[-1].content
    ids = [int(line.split(".")[0]) for line in listing.strip().splitlines() if line.strip()]
    if model_class is dnd.Classification:
        labels = []
        for i, line in enumerate(listing.strip().splitlines()):
            if not line.strip():
                continue
            topic = "none"
            low = line.lower()
            if "ai chips" in low or "data bill" in low:
                topic = "tech" if "ai chips" in low else "legislative"
            elif "university" in low:
                topic = "higher_ed"
            labels.append(dnd.TopicLabel(id=i, topic=topic))
        return dnd.Classification(labels=labels)
    return dnd.Summaries(items=[dnd.StorySummary(id=i, summary=f"Summary {i}.") for i in ids])


@pytest.fixture
def mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    from support.http_clients import patch_http_send

    _fake_send.sent = []
    import mistralai.workflows.plugins.mistralai as mistralai_plugin

    patch_http_send(monkeypatch, _fake_send)
    monkeypatch.setattr(mistralai_plugin, "chat_parse_to_model", _fake_parse)
    monkeypatch.setenv("MS_TENANT_ID", "tenant")
    monkeypatch.setenv("MS_CLIENT_ID", "client")
    monkeypatch.setenv("MS_CLIENT_SECRET", "secret")
    monkeypatch.setenv("DIGEST_MAILBOX", "rachel_bertaud@mines.edu")


async def test_workflow_filters_dedups_and_sends(temporal_env: Any, mocked: None) -> None:
    activities = [
        dnd.fetch_feed,
        dnd.graph_token,
        dnd.recent_digest_bodies,
        dnd.classify_stories,
        dnd.summarize_stories,
        dnd.send_email,
    ]
    async with create_test_worker(temporal_env, workflows=[DailyNewsDigest], activities=activities):
        handle = await temporal_env.client.start_workflow(
            "daily-news-digest",
            {"dry_run": False},
            id="test-daily-news-digest",
            task_queue="test-task-queue",
            execution_timeout=timedelta(seconds=60),
        )
        result = await asyncio.wait_for(handle.result(), timeout=90)
    assert result["sent"] is True
    assert result["story_count"] == 3
    assert len(_fake_send.sent) == 1
    content = _fake_send.sent[0]["message"]["body"]["content"]
    assert "(Source: New York Times)" in content
    assert "(Source: Chicago Tribune)" in content
    assert "https://example.com/old-1" not in content
    assert "AI chips maker beats forecast" in content
    assert "Campus protest at state university" in content
    assert _fake_send.sent[0]["message"]["toRecipients"][0]["emailAddress"]["address"] == "rachel_bertaud@mines.edu"
