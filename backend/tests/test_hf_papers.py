# Tests - Hugging Face Daily Papers 抓取器

import asyncio

from src.modules.discovery import hf_papers_fetcher as hf


def _sample_payload():
    return [
        {
            "paper": {
                "id": "2612.21921",
                "title": "Fish Audio Automatic Turn Detection Technical Report",
                "summary": "Natural spoken interaction\nwith a voice agent.",
                "upvotes": 42,
                "ai_keywords": ["turn detection", "voice-agent"],
                "publishedAt": "2026-12-14T00:00:00.000Z",
            },
            "numComments": 3,
        },
        {
            "paper": {"id": "2612.00001", "title": "No upvotes paper", "summary": "abs"},
        },
        {"paper": {"id": "2612.00002", "title": ""}},
    ]


def test_parse_daily_papers_maps_fields():
    items = hf.parse_daily_papers(_sample_payload(), per_day=5, collected_at="2026-12-16T00:00:00+00:00")
    assert len(items) == 2
    first = items[0]
    assert first["id"] == "hfpaper-2612.21921"
    assert first["type"] == "article"
    assert first["source"] == "Hugging Face Papers"
    assert first["source_platform"] == "hf_papers"
    assert first["link"] == "https://huggingface.co/papers/2612.21921"
    assert first["score"] == 42
    assert first["comments"] == 3
    assert first["tags"] == ["turn detection", "voice-agent"]
    assert "\n" not in first["raw_description"]
    assert first["published_at"] == "2026-12-14T00:00:00.000Z"
    assert first["feed_kind"] == "paper"


def test_parse_daily_papers_respects_limit_and_dedupes():
    payload = _sample_payload() + [_sample_payload()[0]]
    items = hf.parse_daily_papers(payload, per_day=1)
    assert [i["id"] for i in items] == ["hfpaper-2612.21921"]
    assert hf.parse_daily_papers("not a list") == []


def test_hf_papers_can_be_disabled(monkeypatch):
    from src.modules.discovery.article_fetcher import ArticleFetcher

    async def _empty(*_args, **_kwargs):
        return []

    fetcher = ArticleFetcher()
    monkeypatch.setattr(fetcher, "_hn", _empty)
    monkeypatch.setattr(fetcher, "_lobsters", _empty)
    monkeypatch.setattr(fetcher, "_devto", _empty)
    monkeypatch.setattr(fetcher, "_stackoverflow", _empty)

    called = []

    class _FakeHF:
        def __init__(self, client, per_day=5):
            called.append(per_day)

        async def fetch(self):
            return [{"id": "hfpaper-x"}]

    monkeypatch.setattr(hf, "HFPaperFetcher", _FakeHF)

    async def _run():
        off = await fetcher.fetch_articles(per_platform=1, lab_per_feed=0, hf_papers=0)
        on = await fetcher.fetch_articles(per_platform=1, lab_per_feed=0, hf_papers=3)
        return off, on

    off, on = asyncio.run(_run())
    assert off == []
    assert [i["id"] for i in on] == ["hfpaper-x"]
    assert called == [3]
