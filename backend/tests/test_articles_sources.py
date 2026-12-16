# Tests - /articles 来源筛选
"""验证文章筛选条的三个契约：

1. 来源列表由后端下发（含展示名与真实条数），前端不维护公司名单
2. `sources=` 会真的下推到知识库取样 / 计数，而不是取完再过滤
3. 未知来源 422、超量 422，降级到内置示例时也必须守住筛选条件
"""

import pytest

from src.api.routes import discover
from src.modules.discovery import tech_knowledge

ARTICLES = [
    {"id": "a-openai", "type": "article", "title": "OpenAI 新模型", "source_platform": "lab_openai", "source": "OpenAI"},
    {"id": "a-xai", "type": "article", "title": "Grok 更新", "source_platform": "lab_xai", "source": "xAI (Grok)"},
    {"id": "a-hn", "type": "article", "title": "HN 讨论", "source_platform": "hackernews", "source": "Hacker News"},
]


class _FakeKB:
    """最小知识库替身：记录调用参数，按 sources 过滤返回"""

    def __init__(self, items=None):
        self.items = items if items is not None else ARTICLES
        self.sample_calls = []
        self.count_calls = []

    def _rows(self, sources):
        if not sources:
            return list(self.items)
        return [i for i in self.items if i.get("source_platform") in sources]

    def count(self, item_type=None, sources=None):
        self.count_calls.append({"item_type": item_type, "sources": sources})
        return len(self._rows(sources))

    def sample(self, n, item_type=None, sources=None):
        self.sample_calls.append({"n": n, "item_type": item_type, "sources": sources})
        return self._rows(sources)[:n]

    def source_counts(self, item_type="article"):
        counter = {}
        for item in self.items:
            key = item.get("source_platform")
            if key:
                counter[key] = counter.get(key, 0) + 1
        return [
            {"source_platform": key, "count": count}
            for key, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
        ]


@pytest.fixture
def fake_kb(monkeypatch):
    kb = _FakeKB()
    monkeypatch.setattr(tech_knowledge, "get_knowledge_base", lambda: kb)
    return kb


@pytest.fixture
def no_kb(monkeypatch):
    def _boom():
        raise RuntimeError("qdrant down")

    monkeypatch.setattr(tech_knowledge, "get_knowledge_base", _boom)


def test_sources_list_uses_real_counts_and_labels(client, fake_kb):
    response = client.get("/api/v1/discover/articles/sources")

    assert response.status_code == 200, response.text
    body = response.json()
    keys = [item["key"] for item in body["items"]]
    assert keys == ["lab_openai", "lab_xai", "hackernews"] or set(keys) == {
        "lab_openai",
        "lab_xai",
        "hackernews",
    }
    labels = {item["key"]: item["name"] for item in body["items"]}
    assert labels["lab_openai"] == "OpenAI"
    assert labels["lab_xai"] == "xAI (Grok)"  # 展示名来自 LAB_FEEDS，不是前端硬编码
    assert labels["hackernews"] == "Hacker News"


def test_sources_list_hides_unknown_platform_keys(client, monkeypatch):
    """知识库里有白名单外的来源（已下线的 feed）时不能下发，否则用户点了必 422"""
    items = ARTICLES + [
        {"id": "a-old", "type": "article", "title": "旧源", "source_platform": "lab_retired_feed"}
    ]
    kb = _FakeKB(items)
    monkeypatch.setattr(tech_knowledge, "get_knowledge_base", lambda: kb)

    response = client.get("/api/v1/discover/articles/sources")

    assert response.status_code == 200, response.text
    keys = {item["key"] for item in response.json()["items"]}
    assert "lab_retired_feed" not in keys
    # 下发的每个 key 都必须能被筛选接口接受
    for key in keys:
        accepted = client.get(f"/api/v1/discover/articles?sources={key}&limit=1")
        assert accepted.status_code == 200, f"{key} 下发却被筛选接口拒绝"


def test_sources_list_falls_back_when_kb_down(client, no_kb):
    """知识库挂了筛选条也不能空着：退到示例文章的真实来源"""
    response = client.get("/api/v1/discover/articles/sources")

    assert response.status_code == 200, response.text
    keys = {item["key"] for item in response.json()["items"]}
    assert keys == {"hackernews", "devto", "lobsters"}


def test_source_filter_pushed_down_to_kb(client, fake_kb):
    """sources 必须传给 kb.sample / kb.count，否则「筛完再截断」会只剩一两条"""
    response = client.get(
        "/api/v1/discover/articles",
        params={"limit": 5, "sources": "lab_openai,lab_xai"},
    )

    assert response.status_code == 200, response.text
    assert fake_kb.sample_calls[0]["sources"] == ["lab_openai", "lab_xai"]
    assert fake_kb.count_calls[0]["sources"] == ["lab_openai", "lab_xai"]
    body = response.json()
    assert {item["source_platform"] for item in body["items"]} == {"lab_openai", "lab_xai"}
    assert body["total"] == 2  # total 是筛选后的条数，不是全库条数


def test_unknown_source_is_rejected(client, fake_kb):
    response = client.get("/api/v1/discover/articles", params={"sources": "lab_nope"})

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "ARTICLE_SOURCE_UNKNOWN"


def test_too_many_sources_is_rejected(client, fake_kb):
    too_many = ",".join(f"lab_x{i}" for i in range(discover.MAX_ARTICLE_SOURCES + 1))

    response = client.get("/api/v1/discover/articles", params={"sources": too_many})

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "ARTICLE_SOURCES_TOO_MANY"


def test_fallback_sample_respects_filter(client, no_kb):
    """知识库不可用退到示例数据时，也不能把不符合筛选的文章塞回来"""
    response = client.get("/api/v1/discover/articles", params={"sources": "hackernews"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] == "sample"
    assert body["items"], "示例数据里应有 hackernews 的文章"
    assert {item["source_platform"] for item in body["items"]} == {"hackernews"}
    assert body["total"] == 1


def test_empty_sources_means_no_filter(client, fake_kb):
    """前端取消全部勾选时传空串，语义应为「全部」而不是「一条都不要」"""
    response = client.get("/api/v1/discover/articles", params={"sources": ""})

    assert response.status_code == 200, response.text
    assert fake_kb.sample_calls[0]["sources"] == []
