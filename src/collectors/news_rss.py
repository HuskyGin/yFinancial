"""Zero-cost RSS financial news collector with URL and Jaccard title deduplication."""

from __future__ import annotations

import logging
import re
import time
from calendar import timegm
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from html import unescape
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import httpx

from src.config_loader import TAIPEI_TZ, AppSettings, get_http_trust_env, now_taipei
from src.schemas.market import NewsItem, RSSCollection, RSSHealth

logger = logging.getLogger(__name__)

UTM_PREFIXES = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "oc")

_MARKET_TERMS = (
    "stock market", "stocks", "equities", "stock futures", "shares", "wall street", "nasdaq", "s&p 500", "dow jones", "vix",
    "台股", "美股", "加權指數", "費半", "股市", "股價", "台指期", "上市櫃", "三大法人",
    "semiconductor", "semiconductors", "chipmaker", "chipmakers", "ai", "data center", "data centers",
    "tsmc", "foundry", "advanced packaging", "asic", "半導體", "晶片", "晶圓代工", "先進封裝", "伺服器", "供應鏈",
    "federal reserve", "fed", "fomc", "bank of japan", "central bank", "treasury yield", "treasury yields",
    "interest rate", "interest rates", "rate cut", "rate cuts", "rate hike", "rate hikes", "inflation",
    "dollar index", "exchange rate", "forex", "tariffs", "export controls", "earnings", "guidance", "capex",
    "聯準會", "央行", "美債", "殖利率", "匯率", "美元指數", "日圓", "新台幣",
    "降息", "升息", "通膨", "財報", "營收", "法說會", "資本支出",
)
_NOISE_TERMS = (
    "周年慶", "週年慶", "百貨", "美食", "旅遊", "遺產", "樂透", "信用卡", "房貸", "食譜", "抽獎",
    "social security", "retirement", "estate", "inheritance", "credit card", "credit cards", "mortgage",
    "mortgages", "horoscope", "recipe", "recipes", "giveaway", "shopping deals", "travel deals",
)


def _term_pattern(terms: set[str] | tuple[str, ...]) -> re.Pattern[str]:
    alternatives = []
    for term in sorted({term.casefold() for term in terms if term}, key=lambda term: (-len(term), term)):
        literal = re.escape(term)
        alternatives.append(rf"(?<![a-z0-9_]){literal}(?![a-z0-9_])" if term.isascii() else literal)
    return re.compile("|".join(alternatives) or r"(?!)")


_MARKET_PATTERN = _term_pattern(_MARKET_TERMS)
_NOISE_PATTERN = _term_pattern(_NOISE_TERMS)


def _relevance_score(
    title: str, summary: str, keyword_pattern: re.Pattern[str], watch_pattern: re.Pattern[str],
) -> int:
    title = " ".join(title.casefold().split())
    summary = " ".join(summary.casefold().split())
    title_market = set(_MARKET_PATTERN.findall(title))
    summary_market = set(_MARKET_PATTERN.findall(summary))
    if _NOISE_PATTERN.search(f"{title} {summary}") and len(title_market) < 2 and len(title_market | summary_market) < 3:
        return 0

    title_terms = title_market | set(keyword_pattern.findall(title)) | set(watch_pattern.findall(title))
    summary_terms = summary_market | set(keyword_pattern.findall(summary)) | set(watch_pattern.findall(summary))
    return 3 * len(title_terms) + len(summary_terms - title_terms)


def _relevance_order(candidate: dict[str, Any]) -> tuple[int, int]:
    return -candidate.get("relevance_score", 0), -candidate.get("published_ts", 0)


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
    *,
    preserve_independent_coverage: bool = False,
) -> list[NewsItem]:
    """Deduplicate news by normalized URL and title Jaccard similarity, preferring Tier 1.

    After deduplicating all candidates, reserves balanced slots between Tier 1 (global/US)
    and Tier 2 (Taiwan local/supply chain) so US volume never starves Taiwan coverage.
    """
    ordered = sorted(
        candidates,
        key=lambda x: (x.get("tier", 2), *_relevance_order(x)),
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
            if not preserve_independent_coverage or item["source_name"] == existing["source_name"]
        ):
            continue
        seen_urls.add(norm_url)
        unique_items.append({**item, "url": norm_url})

    # Balanced selection: reserve ~40% of slots for Tier 2 (Taiwan) if available
    tier1 = sorted(
        [x for x in unique_items if x.get("tier", 2) == 1],
        key=_relevance_order,
    )
    tier2 = sorted(
        [x for x in unique_items if x.get("tier", 2) >= 2],
        key=_relevance_order,
    )
    t2_quota = min(len(tier2), max(1, int(max_total_items * 0.4)))
    t1_quota = min(len(tier1), max_total_items - t2_quota)
    kept = tier1[:t1_quota] + tier2[:t2_quota]
    if len(kept) < max_total_items:
        remaining = tier1[t1_quota:] + tier2[t2_quota:]
        kept.extend(remaining[: max_total_items - len(kept)])

    kept.sort(key=lambda x: (*_relevance_order(x), x.get("tier", 2)))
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


def _feed_field(item: Any, key: str) -> Any:
    get = getattr(item, "get", None)
    return get(key) if callable(get) else getattr(item, key, None)


def _entry_published_at(entry: Any) -> datetime | None:
    for field in ("published_parsed", "updated_parsed"):
        # FeedParserDict can alias a missing updated_parsed back to published_parsed.
        if isinstance(entry, Mapping) and field not in entry:
            continue
        parsed = _feed_field(entry, field)
        if not parsed:
            continue
        try:
            return datetime.fromtimestamp(timegm(parsed), tz=timezone.utc).astimezone(TAIPEI_TZ)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
    return None


def collect_rss_news(
    settings: AppSettings, *, cutoff: datetime | None = None, deadline: float | None = None,
    lookback_hours: int | None = None,
) -> RSSCollection:
    """Fetch and deduplicate financial news from zero-cost RSS feeds."""
    rss_cfg = settings.rss_sources
    feeds = rss_cfg.get("feeds", [])
    dedupe_cfg = rss_cfg.get("deduplication", {})
    sentinel = lookback_hours is not None
    if lookback_hours is None:
        lookback_hours = int(dedupe_cfg.get("lookback_hours", 36))
    jaccard_th = float(dedupe_cfg.get("title_jaccard_threshold", 0.72))
    max_per_feed = int(dedupe_cfg.get("max_items_per_feed", 12))
    max_total = int(dedupe_cfg.get("max_total_items", 25))
    keywords = settings.thresholds.get("turbulence_keywords", {})
    keyword_pattern = _term_pattern(set(keywords.get("high_impact", []) + keywords.get("medium_impact", [])))
    watch_pattern = _term_pattern({
        item[field]
        for group in ("us_indices", "macro_indicators", "us_tech_bellwethers", "tw_benchmarks", "tw_ai_supply_chain")
        for item in settings.watchlist.get(group, [])
        for field in ("ticker", "name")
        if item.get(field)
    })

    cutoff = (cutoff or now_taipei()).astimezone(TAIPEI_TZ)
    lookback_start = cutoff - timedelta(hours=lookback_hours)
    candidates: list[dict[str, Any]] = []
    failed: list[str] = []
    last_success_at = None

    headers = {
        "User-Agent": "TW-US-Financial-AI-ResearchBot/1.0 (+https://github.com/local)"
    }
    with ExitStack() as resources:
        client = resources.enter_context(httpx.Client(
            timeout=10.0, follow_redirects=True, headers=headers, trust_env=get_http_trust_env(),
        ))

        def fetch(feed_meta):
            remaining = deadline - time.monotonic() if deadline is not None else 10.0
            if remaining <= 0:
                raise TimeoutError
            return client.get(feed_meta["url"], timeout=min(10.0, remaining))

        futures = []
        if sentinel and feeds:
            pool = resources.enter_context(ThreadPoolExecutor(max_workers=min(8, len(feeds))))
            futures = [pool.submit(fetch, feed) for feed in feeds]
        for index, feed_meta in enumerate(feeds):
            feed_name = feed_meta["name"]
            remaining = deadline - time.monotonic() if deadline is not None else 10.0
            if not futures and remaining <= 0:
                failed.extend(feed["name"] for feed in feeds[index:])
                logger.warning("RSS deadline exhausted with %d feeds remaining.", len(feeds) - index)
                break
            try:
                resp = futures[index].result() if futures else fetch(feed_meta)
                resp.raise_for_status()
                parsed = feedparser.parse(resp.text)
                entries = _feed_field(parsed, "entries")
                if not _feed_field(parsed, "version") or not isinstance(entries, (list, tuple)):
                    raise ValueError("invalid RSS or Atom feed")
                if _feed_field(parsed, "bozo") and not entries:
                    raise ValueError("invalid RSS or Atom feed")
            except Exception as exc:
                failed.append(feed_name)
                logger.warning("RSS fetch failed for %s (%s).", feed_name, type(exc).__name__)
                continue
            last_success_at = now_taipei().isoformat(timespec="seconds")

            feed_candidates = []
            for entry_index, entry in enumerate(entries, start=1):
                try:
                    title = _feed_field(entry, "title")
                    link = _feed_field(entry, "link")
                    if not isinstance(title, str) or not isinstance(link, str):
                        continue
                    title, link = title.strip(), link.strip()
                    if not title or not link:
                        continue
                    pub_dt = _entry_published_at(entry)
                    if pub_dt is None or not lookback_start <= pub_dt <= cutoff:
                        continue
                    summary = unescape(re.sub(r"<[^>]+>", " ", _feed_field(entry, "summary") or "")).strip()
                except Exception as exc:
                    logger.debug("Skipping malformed RSS entry %d from %s (%s).", entry_index, feed_name, type(exc).__name__)
                    continue

                relevance_score = _relevance_score(title, summary, keyword_pattern, watch_pattern)
                if not relevance_score:
                    continue
                feed_candidates.append(
                    {
                        "title": title,
                        "url": link,
                        "source_name": feed_name,
                        "tier": int(feed_meta.get("tier", 2)),
                        "category": feed_meta.get("category", "general"),
                        "published_ts": int(pub_dt.timestamp()),
                        "published_at_tst": pub_dt.strftime("%Y-%m-%d %H:%M"),
                        "summary": summary,
                        "matched_keywords": sorted(set(keyword_pattern.findall(f"{title} {summary}".casefold()))),
                        "relevance_score": relevance_score,
                    }
                )
            candidates.extend(sorted(feed_candidates, key=_relevance_order)[:max_per_feed])

    succeeded = len(feeds) - len(failed)
    return RSSCollection(
        news=deduplicate_news(
            candidates, jaccard_threshold=jaccard_th, max_total_items=max_total,
            preserve_independent_coverage=sentinel,
        ),
        health=RSSHealth(
            status=("PARTIAL" if succeeded else "FAILED") if failed else "HEALTHY",
            total_feeds=len(feeds), succeeded_feeds=succeeded, failed_feeds=failed,
            last_success_at=last_success_at,
        ),
    )


def build_mock_sentinel_news(trade_date_tst: str, scenario: str = "l3") -> list[NewsItem]:
    """以虚构新闻覆盖平静、传闻及两种高危等级。"""
    titles = {
        "calm": [],
        "rumor": [("市場論壇", 3, "匿名爆料：據稱晶片關稅升級並引發砍單")],
        "l3": [("官方新聞稿（模擬）", 1, "美國公布半導體出口管制細則")],
        "l4": [("官方新聞稿（模擬）", 1, "美國突發宣布全面晶片關稅與出口管制")],
    }[scenario]
    return [NewsItem(
        source_id=f"N{index:03d}", title=title, url=f"https://example.com/sentinel/{index}",
        source_name=source, tier=tier, published_at_tst=f"{trade_date_tst} 21:00",
    ) for index, (source, tier, title) in enumerate(titles, start=1)]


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
