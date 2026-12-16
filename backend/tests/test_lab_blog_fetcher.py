"""AI 实验室 feed 抓取器的离线测试。

不依赖外网：所有 feed 内容都是本地构造的样本，保证 CI / 离线环境可复现。
"""

import asyncio

import httpx

from src.modules.discovery.lab_blog_fetcher import (
    FeedSource,
    LabBlogFetcher,
    parse_feed,
)

RSS_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Test Lab</title>
<item>
  <title>Introducing Model X</title>
  <link>https://example.com/model-x</link>
  <description>&lt;p&gt;A &lt;b&gt;new&lt;/b&gt; model for everything.&lt;/p&gt;</description>
  <pubDate>Tue, 18 Nov 2026 10:00:00 GMT</pubDate>
</item>
<item>
  <title>Second post</title>
  <link>https://example.com/second</link>
  <description>Second description.</description>
</item>
</channel></rss>"""

ATOM_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Test Atom</title>
<entry>
  <title>Atom release notes</title>
  <link href="https://example.com/atom-post" rel="alternate"/>
  <summary>&lt;p&gt;Atom body text&lt;/p&gt;</summary>
  <published>2026-11-17T08:00:00Z</published>
</entry>
</feed>"""

SOURCE = FeedSource("testlab", "Test Lab", "https://example.com/feed.xml")


def test_parse_rss_fields_and_provenance():
    items = parse_feed(RSS_FEED, SOURCE, per_feed=10, collected_at="2026-11-19T00:00:00+00:00")

    assert len(items) == 2
    first = items[0]
    assert first["id"] == "lab-" + __import__("hashlib").sha1(
        b"https://example.com/model-x"
    ).hexdigest()[:16]
    assert first["type"] == "article"
    assert first["title"] == "Introducing Model X"
    assert first["link"] == "https://example.com/model-x"
    assert first["source"] == "Test Lab"
    # HTML 必须被剥掉，且实体解码后不留标签
    assert first["raw_description"] == "A new model for everything."
    assert first["summary"] == "A new model for everything."
    assert first["source_platform"] == "lab_testlab"
    assert first["source_url"] == first["link"]
    assert first["collected_at"] == "2026-11-19T00:00:00+00:00"
    assert first["published_at"].startswith("2026-11-18T10:00:00")
    assert first["feed_kind"] == "blog" and first["official_source"] is True


def test_parse_atom_link_href_and_summary():
    items = parse_feed(ATOM_FEED, SOURCE, per_feed=10, collected_at="now")
    assert len(items) == 1
    assert items[0]["link"] == "https://example.com/atom-post"
    assert items[0]["raw_description"] == "Atom body text"
    assert items[0]["published_at"].startswith("2026-11-17T08:00:00")


def test_per_feed_limit():
    items = parse_feed(RSS_FEED, SOURCE, per_feed=1, collected_at="now")
    assert len(items) == 1


def test_empty_description_falls_back_to_title_without_faking_provenance():
    """DeepMind 的 description 全空：摘要可用标题，但溯源原文必须如实留空。"""
    payload = b"""<rss version="2.0"><channel><item>
    <title>Title only</title><link>https://example.com/title-only</link>
    </item></channel></rss>"""
    item = parse_feed(payload, SOURCE, per_feed=1, collected_at="now")[0]
    assert item["summary"] == "Title only"
    assert item["raw_description"] == ""


class _StubClient:
    """按 URL 返回预置响应；未登记的 URL 返回 500，模拟单源失败。"""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def get(self, url, params=None):
        self.calls.append(url)
        content = self.responses.get(url)
        status = 200 if content is not None else 500
        return httpx.Response(status, content=content or b"", request=httpx.Request("GET", url))


def test_fetch_isolates_broken_source():
    good = FeedSource("good", "Good", "https://example.com/good")
    bad = FeedSource("bad", "Bad", "https://example.com/bad")
    client = _StubClient({good.url: RSS_FEED, bad.url: ATOM_FEED})
    # bad 的响应标记成 500：用一个特殊 URL 映射更小，这里直接让 bad 不在表里
    client.responses.pop(bad.url, None)

    items = asyncio.run(LabBlogFetcher(client, per_feed=1).fetch([good, bad]))

    assert len(items) == 1
    assert items[0]["source"] == "Good"


def test_fetch_uses_fallback_url_when_primary_is_down():
    """主源 500 时切备用镜像（如 hf-mirror），仍只产出同一身份的卡片。"""
    source = FeedSource(
        "hf", "Hugging Face", "https://example.com/primary",
        fallback_url="https://example.com/mirror",
    )
    client = _StubClient({source.fallback_url: RSS_FEED})
    items = asyncio.run(LabBlogFetcher(client, per_feed=1).fetch([source]))
    assert len(items) == 1
    assert items[0]["source"] == "Hugging Face"
    assert client.calls == [source.url, source.fallback_url]


def test_fetch_dedups_same_link_across_feeds():
    a = FeedSource("a", "A", "https://example.com/a")
    b = FeedSource("b", "B", "https://example.com/b")
    client = _StubClient({a.url: RSS_FEED, b.url: RSS_FEED})

    items = asyncio.run(LabBlogFetcher(client, per_feed=2).fetch([a, b]))
    assert len(items) == 2  # 同一份 feed 抓两次，按 link 去重后仍是 2 条


def test_lab_per_feed_zero_skips_lab_requests():
    """文章栏默认带实验室源；传 0 时不该发出任何 feed 请求（省 LLM 开销）。"""
    from src.modules.discovery.article_fetcher import ArticleFetcher

    client = _StubClient(
        {
            "https://hn.algolia.com/api/v1/search": b'{"hits":[]}',
            "https://lobste.rs/hottest.json": b"[]",
            "https://dev.to/api/articles": b"[]",
            "https://api.stackexchange.com/2.3/questions": b'{"items":[]}',
        }
    )
    fetcher = ArticleFetcher()
    fetcher.client = client
    asyncio.run(fetcher.fetch_articles(per_platform=1, lab_per_feed=0))
    assert not any("feed" in url or "rss" in url for url in client.calls)

    client.calls.clear()
    client.responses["https://openai.com/news/rss.xml"] = RSS_FEED
    asyncio.run(fetcher.fetch_articles(per_platform=1, lab_per_feed=1))
    assert len(client.calls) > 4  # 第二次多出了实验室 feed 请求
