"""Zero-cost RSS financial news collector with URL and Jaccard title deduplication."""

from __future__ import annotations

import logging
import re
import time
from calendar import timegm
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import httpx

from src.config_loader import TAIPEI_TZ, AppSettings, get_http_trust_env, now_taipei
from src.schemas.market import NewsItem, RSSCollection, RSSHealth

logger = logging.getLogger(__name__)

UTM_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "oc")


def normalize_url(raw_url: str) -> str:
    """Strip tracking query parameters to normalize URLs for deduplication."""
    try:
        parsed = urlparse(raw_url.strip())
        clean_qs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith(UTM_PREFIXES)
        ]
        normalized = parsed._replace(
            scheme=parsed.scheme.lower(),
            netloc=parsed.netloc.lower(),
            query=urlencode(clean_qs),
            fragment="",
        )
        return urlunparse(normalized)
    except Exception:
        return raw_url.strip()


def _tokenize_title(title: str) -> set[str]:
    """Tokenize English words and CJK bigrams for cross-lingual Jaccard similarity."""
    lower = re.sub(r"\s+", " ", title.lower()).strip()
    en_tokens = set(re.findall(r"[a-z0-9]{2,}", lower))
    cjk_chars = re.findall(r"[\u4e00-\u9fff]", lower)
    cjk_bigrams = {
        cjk_chars[i] + cjk_chars[i + 1] for i in range(max(0, len(cjk_chars) - 1))
    }
    return en_tokens | cjk_bigrams


def title_jaccard_similarity(title_a: str, title_b: str) -> float:
    """Compute Jaccard similarity between two news titles."""
    set_a = _tokenize_title(title_a)
    set_b = _tokenize_title(title_b)
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def deduplicate_news(
    candidates: list[dict[str, Any]],
    jaccard_threshold: float = 0.72,
    max_total_items: int = 25,
) -> list[NewsItem]:
    """Deduplicate news by normalized URL and title Jaccard similarity, preferring Tier 1.

    After deduplicating all candidates, reserves balanced slots between Tier 1 (global/US)
    and Tier 2 (Taiwan local/supply chain) so US volume never starves Taiwan coverage.
    """
    ordered = sorted(
        candidates,
        key=lambda x: (x.get("tier", 2), -x.get("published_ts", 0)),
    )
    seen_urls: set[str] = set()
    unique_items: list[dict[str, Any]] = []

    for item in ordered:
        norm_url = normalize_url(item["url"])
        if norm_url in seen_urls:
            continue
        if any(
            title_jaccard_similarity(item["title"], existing["title"]) >= jaccard_threshold
            for existing in unique_items
        ):
            continue
        seen_urls.add(norm_url)
        unique_items.append({**item, "url": norm_url})

    # Balanced selection: reserve ~40% of slots for Tier 2 (Taiwan) if available
    tier1 = sorted(
        [x for x in unique_items if x.get("tier", 2) == 1],
        key=lambda x: -x.get("published_ts", 0),
    )
    tier2 = sorted(
        [x for x in unique_items if x.get("tier", 2) >= 2],
        key=lambda x: -x.get("published_ts", 0),
    )
    t2_quota = min(len(tier2), max(1, int(max_total_items * 0.4)))
    t1_quota = min(len(tier1), max_total_items - t2_quota)
    kept = tier1[:t1_quota] + tier2[:t2_quota]
    if len(kept) < max_total_items:
        remaining = tier1[t1_quota:] + tier2[t2_quota:]
        kept.extend(remaining[: max_total_items - len(kept)])

    # Re-sort kept items newest-first for analyst readability
    kept.sort(key=lambda x: (-x.get("published_ts", 0), x.get("tier", 2)))
    return [
        NewsItem(
            source_id=f"N{idx:03d}",
            title=entry["title"],
            url=entry["url"],
            source_name=entry["source_name"],
            tier=entry.get("tier", 2),
            category=entry.get("category", "general"),
            published_at_tst=entry["published_at_tst"],
            summary=entry.get("summary", "")[:280],
            matched_keywords=entry.get("matched_keywords", []),
        )
        for idx, entry in enumerate(kept, start=1)
    ]


def _match_keywords(text: str, thresholds_cfg: dict[str, Any]) -> list[str]:
    kw_cfg = thresholds_cfg.get("turbulence_keywords", {})
    all_kws = kw_cfg.get("high_impact", []) + kw_cfg.get("medium_impact", [])
    lower = text.lower()
    return [kw for kw in all_kws if kw.lower() in lower]


def collect_rss_news(
    settings: AppSettings, *, cutoff: datetime | None = None, deadline: float | None = None,
) -> RSSCollection:
    """Fetch and deduplicate financial news from zero-cost RSS feeds."""
    rss_cfg = settings.rss_sources
    feeds = rss_cfg.get("feeds", [])
    dedupe_cfg = rss_cfg.get("deduplication", {})
    lookback_hours = int(dedupe_cfg.get("lookback_hours", 36))
    jaccard_th = float(dedupe_cfg.get("title_jaccard_threshold", 0.72))
    max_per_feed = int(dedupe_cfg.get("max_items_per_feed", 12))
    max_total = int(dedupe_cfg.get("max_total_items", 25))

    cutoff = (cutoff or now_taipei()).astimezone(TAIPEI_TZ)
    lookback_start = cutoff - timedelta(hours=lookback_hours)
    candidates: list[dict[str, Any]] = []
    failed: list[str] = []
    last_success_at = None

    headers = {
        "User-Agent": "TW-US-Financial-AI-ResearchBot/1.0 (+https://github.com/local)"
    }
    with httpx.Client(
        timeout=10.0,
        follow_redirects=True,
        headers=headers,
        trust_env=get_http_trust_env(),
    ) as client:
        for index, feed_meta in enumerate(feeds):
            feed_name = feed_meta["name"]
            remaining = deadline - time.monotonic() if deadline is not None else 10.0
            if remaining <= 0:
                failed.extend(feed["name"] for feed in feeds[index:])
                logger.warning("RSS deadline exhausted with %d feeds remaining.", len(feeds) - index)
                break
            try:
                resp = client.get(feed_meta["url"], timeout=min(10.0, remaining))
                resp.raise_for_status()
                parsed = feedparser.parse(resp.text)
                if not parsed.version or (parsed.bozo and not parsed.entries):
                    raise ValueError("invalid RSS or Atom feed")
            except Exception as exc:
                failed.append(feed_name)
                logger.warning("RSS fetch failed for %s (%s).", feed_name, type(exc).__name__)
                continue
            last_success_at = now_taipei().isoformat(timespec="seconds")

            count = 0
            for entry in parsed.entries:
                title = (entry.get("title") or "").strip()
                link = (entry.get("link") or "").strip()
                if not title or not link:
                    continue

                pub_struct = dict.get(entry, "published_parsed") or dict.get(entry, "updated_parsed")
                if not pub_struct:
                    continue
                pub_dt = datetime.fromtimestamp(timegm(pub_struct), tz=timezone.utc).astimezone(TAIPEI_TZ)
                if not lookback_start <= pub_dt <= cutoff:
                    continue

                summary = re.sub(r"<[^>]+>", "", entry.get("summary") or "").strip()
                matched = _match_keywords(f"{title} {summary}", settings.thresholds)
                candidates.append(
                    {
                        "title": title,
                        "url": link,
                        "source_name": feed_name,
                        "tier": int(feed_meta.get("tier", 2)),
                        "category": feed_meta.get("category", "general"),
                        "published_ts": int(pub_dt.timestamp()),
                        "published_at_tst": pub_dt.strftime("%Y-%m-%d %H:%M"),
                        "summary": summary,
                        "matched_keywords": matched,
                    }
                )
                count += 1
                if count >= max_per_feed:
                    break

    succeeded = len(feeds) - len(failed)
    return RSSCollection(
        news=deduplicate_news(candidates, jaccard_threshold=jaccard_th, max_total_items=max_total),
        health=RSSHealth(
            status=("PARTIAL" if succeeded else "FAILED") if failed else "HEALTHY",
            total_feeds=len(feeds), succeeded_feeds=succeeded, failed_feeds=failed,
            last_success_at=last_success_at,
        ),
    )


def build_mock_news(trade_date_tst: str) -> list[NewsItem]:
    """Deterministic mock news items for CI tests and --mock dry runs."""
    return [
        NewsItem(
            source_id="N001",
            title="AI Cloud CapEx Outlook Lifts Semiconductor Stocks; SOX Rises Nearly 2%",
            url="https://example.com/mock/sox-ai-capex",
            source_name="Mock CNBC Technology",
            tier=1,
            category="us_tech",
            published_at_tst=f"{trade_date_tst} 05:10",
            summary="Major US cloud providers reiterated AI infrastructure spending plans, boosting NVIDIA and TSMC ADR.",
            matched_keywords=["capex"],
        ),
        NewsItem(
            source_id="N002",
            title="10-Year Treasury Yield Edges Up Ahead of Upcoming Inflation Data",
            url="https://example.com/mock/us10y-inflation",
            source_name="Mock Federal Reserve / Markets",
            tier=1,
            category="macro",
            published_at_tst=f"{trade_date_tst} 04:30",
            summary="Bond yields moved modestly higher as investors awaited CPI and Fed officials' remarks.",
            matched_keywords=["inflation", "cpi", "fed"],
        ),
        NewsItem(
            source_id="N003",
            title="台廠 AI 伺服器與 CoWoS 供應鏈關注美股科技龍頭財報與匯率變化",
            url="https://example.com/mock/tw-ai-supply-chain",
            source_name="Mock 中央社產經",
            tier=2,
            category="ai_supply_chain",
            published_at_tst=f"{trade_date_tst} 06:45",
            summary="市場聚焦台積電 ADR 溢價與北美雲端資本支出對台灣 AI 伺服器 ODM 與散熱族群的連動效應。",
            matched_keywords=["cowos", "資本支出"],
        ),
    ]
