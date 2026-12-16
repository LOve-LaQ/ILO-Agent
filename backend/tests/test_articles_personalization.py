# Tests - /articles 个性化排序
"""验证文章 tab 与仓库 tab 一样走画像排序，且降级路径不被破坏。

打桩 `_personalized_items` 而不是真的连 Qdrant：这里要证明的是**路由参数接对了**
（item_type=article、画像结果被采用、失败回退随机），排序内核本身由
test_recommend_ranking.py 覆盖。
"""

import pytest

from src.api.routes import discover


@pytest.fixture
def stub_personalized(monkeypatch):
    """替换 _personalized_items，记录它收到的参数并可指定返回值"""

    def _install(result=None, raises=None):
        calls = []

        async def _fake(kb, user, limit, deadline=None, item_type="repo", sources=None):
            calls.append(
                {"user": user, "limit": limit, "item_type": item_type, "sources": sources}
            )
            if raises:
                raise raises
            if result is not None:
                return result
            return []

        monkeypatch.setattr(discover, "_personalized_items", _fake)
        return calls

    return _install


def test_articles_passes_article_type_and_uses_personalized(client, stub_personalized):
    """登录用户拿到画像结果时，/articles 直接采用，且候选池类型是 article"""
    personalized = [discover.FALLBACK_ARTICLES[1]]
    calls = stub_personalized(result=personalized)

    response = client.get("/api/v1/discover/articles", params={"limit": 1})

    assert response.status_code == 200, response.text
    assert len(calls) == 1
    assert calls[0]["item_type"] == "article"  # 核心：不能用默认的 repo
    assert calls[0]["limit"] == 1
    body = response.json()
    assert body["items"][0]["id"] == personalized[0]["id"]


def test_articles_falls_back_to_random_when_personalization_empty(client, stub_personalized):
    """新用户/无画像（返回 []）时回退随机，接口仍 200 且契约完整"""
    calls = stub_personalized(result=[])  # 空 = 画像不可用

    response = client.get("/api/v1/discover/articles", params={"limit": 2})

    assert response.status_code == 200, response.text
    assert calls[0]["item_type"] == "article"
    body = response.json()
    # 回退落点取决于库里有没有文章：本地开发库有数据走 knowledge_base；
    # CI 的 Qdrant 是空的，sample() 无数据可采，再降级到示例数据（sample）。
    # 这里断言的是「仍然 200 且契约完整」，不绑死具体落到哪一层。
    assert body["source"] in {"knowledge_base", "sample"}
    assert body["count"] == len(body["items"]) <= 2


def test_articles_falls_back_when_personalization_raises(client, stub_personalized):
    """个性化抛异常也必须降级，不能把 500 暴露给用户"""
    calls = stub_personalized(raises=RuntimeError("qdrant down"))

    response = client.get("/api/v1/discover/articles", params={"limit": 2})

    assert response.status_code == 200, response.text
    assert calls[0]["item_type"] == "article"
    assert response.json()["source"] in {"knowledge_base", "sample"}


def test_articles_rejects_out_of_range_limit(client):
    """limit 越界要被 422 拦住，不再是响应体放大口"""
    for bad in (0, -1, 101):
        response = client.get("/api/v1/discover/articles", params={"limit": bad})
        assert response.status_code == 422, f"limit={bad} 未被拒绝"
