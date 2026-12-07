"""Unit tests for URL normalization and news deduplication."""

from src.collectors.news_rss import (
    deduplicate_news,
    normalize_url,
    title_jaccard_similarity,
)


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
