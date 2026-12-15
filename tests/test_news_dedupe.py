"""Unit tests for URL normalization and news deduplication."""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

from src.collectors import news_rss
from src.collectors.news_rss import (
    deduplicate_news,
    normalize_url,
    title_jaccard_similarity,
)
from src.config_loader import TAIPEI_TZ, load_settings


def test_normalize_url_strips_tracking_params():
    raw = "https://Example.COM/article?id=42&utm_source=rss&utm_medium=social&fbclid=abc#section"
    assert normalize_url(raw) == "https://example.com/article?id=42"


def test_deduplicate_prefers_tier1_on_similar_titles():
    candidates = [
        {
            "title": "NVIDIA AI chip demand surges as cloud capex expands rapidly",
            "url": "https://tier2.example.com/nvda?utm_source=x",
            "source_name": "Tier2 Blog",
            "tier": 2,
            "category": "us_tech",
            "published_ts": 1700000100,
            "published_at_tst": "2026-12-07 05:00",
        },
        {
            "title": "NVIDIA AI chip demand surges as cloud capex expands",
            "url": "https://cnbc.example.com/nvda-story",
            "source_name": "CNBC",
            "tier": 1,
            "category": "us_tech",
            "published_ts": 1700000000,
            "published_at_tst": "2026-12-07 04:55",
        },
        {
            "title": "台積電先進封裝 CoWoS 產能持續擴充帶動設備廠動能",
            "url": "https://cna.example.com/tsmc-cowos",
            "source_name": "CNA",
            "tier": 2,
            "category": "ai_supply_chain",
            "published_ts": 1700000200,
            "published_at_tst": "2026-12-07 06:00",
        },
    ]
    sim = title_jaccard_similarity(candidates[0]["title"], candidates[1]["title"])
    assert sim >= 0.72

    items = deduplicate_news(candidates, jaccard_threshold=0.72, max_total_items=10)
    assert len(items) == 2
    sources = {item.source_name for item in items}
    assert "CNBC" in sources
    assert "Tier2 Blog" not in sources
    assert "CNA" in sources
    assert [i.source_id for i in items] == ["N001", "N002"]


def _collect_fixture_feeds(monkeypatch, parsed_feeds, *, max_per_feed=12, max_total=25):
    def parse(feed_index):
        _, _, result = parsed_feeds[int(feed_index)]
        if isinstance(result, Exception):
            raise result
        return result

    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=request.url.path[1:]))
    monkeypatch.setattr(news_rss.httpx, "Client", lambda **kwargs: client(transport=transport))
    monkeypatch.setattr(news_rss.feedparser, "parse", parse)
    settings = replace(load_settings(), rss_sources={
        "feeds": [
            {"name": name, "tier": tier, "url": f"https://feed.example/{index}"}
            for index, (name, tier, _) in enumerate(parsed_feeds)
        ],
        "deduplication": {"max_items_per_feed": max_per_feed, "max_total_items": max_total},
    })
    return news_rss.collect_rss_news(settings, cutoff=datetime(2026, 12, 15, 9, tzinfo=TAIPEI_TZ))


def _entry(title, summary="", minute=45):
    return {
        "title": title, "summary": summary,
        "link": f"https://news.example/{title}",
        "published_parsed": (2026, 12, 15, 0, minute, 0, 0, 0, 0),
    }


@pytest.mark.parametrize("limited", [False, True])
def test_rss_filters_noise_and_prefers_market_coverage_with_tier_balance(monkeypatch, limited):
    tier1 = [
        _entry("Warren Buffett updates estate plans for his heirs", "Berkshire shareholders received a letter."),
        _entry("Social Security and retirement: how to budget next year", "Inflation will affect household budgets."),
        _entry("Untimely drizzle expected on Tuesday"),
        _entry("META", minute=55),
        _entry("The Federal Reserve weighs a rate cut as inflation cools", minute=30),
        _entry("NVIDIA semiconductor earnings lift stocks"),
    ]
    tier2 = [
        _entry("巨城周年慶開跑，百貨推好康優惠"),
        _entry("台積電先進封裝擴產，AI伺服器供應鏈關注 CoWoS"),
        _entry("百貨周年慶之外，台積電股價受半導體財報帶動"),
    ]
    collection = _collect_fixture_feeds(monkeypatch, [
        ("CNBC", 1, {"version": "rss20", "entries": tier1}),
        ("CNA", 2, {"version": "rss20", "entries": tier2}),
    ], max_per_feed=2 if limited else 12, max_total=3 if limited else 25)

    assert collection.health.status == "HEALTHY"
    expected = [*tier1[4:], tier2[1]] if limited else [*tier1[3:], *tier2[1:]]
    assert {item.title for item in collection.news} == {article["title"] for article in expected}


def test_rss_skips_malformed_entries_and_recovers_partial_feeds(monkeypatch):
    valid = _entry("NVIDIA chip earnings rise")
    updated_only = SimpleNamespace(**_entry("聯準會宣布降息"))
    updated_only.updated_parsed = updated_only.published_parsed
    del updated_only.published_parsed
    combined = _collect_fixture_feeds(monkeypatch, [
        ("CNBC", 1, SimpleNamespace(version="rss20", bozo=True, entries=[
            None, {**valid, "title": 123}, {**valid, "title": b"bad"}, {**valid, "published_parsed": (2026,)},
            {**valid, "published_parsed": "invalid", "updated_parsed": valid["published_parsed"]},
            updated_only,
        ])),
        ("Unavailable", 2, AttributeError("broken feed")),
        ("Invalid collection", 2, {"version": "rss20", "entries": None}),
    ])

    assert {item.title for item in combined.news} == {valid["title"], updated_only.title}
    assert combined.health.status == "PARTIAL"
    assert combined.health.failed_feeds == ["Unavailable", "Invalid collection"]
