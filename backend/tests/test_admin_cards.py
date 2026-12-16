# Tests - 管理后台内容运营（卡片下架 / 置顶 / 改摘要）

import asyncio

import pytest

from src.api.routes import discover as discover_routes
from src.core.db import is_database_configured

pytestmark = pytest.mark.skipif(
    not is_database_configured(),
    reason="需要 DATABASE_URL（PATCH 会同步 collection_records 快照）",
)


class _FakeKB:
    def __init__(self):
        self.cards = {
            "gh-1": {
                "id": "gh-1",
                "type": "repo",
                "title": "alpha",
                "summary": "原始摘要",
                "source_platform": "github",
                "hidden": False,
                "pinned": False,
                "published_at": "2026-12-15T00:00:00Z",
            },
            "hn-2": {
                "id": "hn-2",
                "type": "article",
                "title": "beta",
                "summary": "文章摘要",
                "source_platform": "hackernews",
                "hidden": True,
                "pinned": False,
                "published_at": "2026-12-14T00:00:00Z",
            },
        }
        self.updates = []

    def admin_list_cards(self, search="", limit=20, offset=0):
        rows = list(self.cards.values())
        if search:
            rows = [r for r in rows if search.lower() in str(r.get("title")).lower()]
        return {"items": rows[offset : offset + limit], "total": len(rows)}

    def update_card_fields(self, item_id, updates):
        self.updates.append((item_id, dict(updates)))
        card = self.cards.get(item_id)
        if card is None:
            return None
        card.update(updates)
        return dict(card)

    def pinned_cards(self, item_type=None, sources=None, limit=3):
        rows = [
            c
            for c in self.cards.values()
            if c.get("pinned")
            and not c.get("hidden")
            and (item_type is None or c.get("type") == item_type)
            and (not sources or c.get("source_platform") in sources)
        ]
        return rows[:limit]


@pytest.fixture
def fake_kb(monkeypatch):
    kb = _FakeKB()
    import src.modules.discovery.tech_knowledge as tk

    monkeypatch.setattr(tk, "get_knowledge_base", lambda: kb)
    return kb


def test_admin_cards_requires_login(anonymous_client):
    assert anonymous_client.get("/api/v1/admin/cards").status_code == 401


def test_admin_cards_rejects_normal_user(client):
    # 默认夹具注入的是普通用户
    assert client.get("/api/v1/admin/cards").status_code == 403
    assert client.patch("/api/v1/admin/cards/gh-1", json={"hidden": True}).status_code == 403


def test_admin_list_cards(client, as_admin, fake_kb):
    resp = client.get("/api/v1/admin/cards", params={"search": "alpha"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["item_id"] == "gh-1"
    assert item["hidden"] is False


def test_admin_update_card_summary_and_flags(client, as_admin, fake_kb):
    resp = client.patch(
        "/api/v1/admin/cards/gh-1",
        json={"summary": "管理员改写后的摘要", "pinned": True, "hidden": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"] == "管理员改写后的摘要"
    assert body["pinned"] is True
    assert body["hidden"] is True
    assert body["pinned_at"] is not None

    item_id, updates = fake_kb.updates[-1]
    assert item_id == "gh-1"
    assert updates["summary"] == "管理员改写后的摘要"
    assert updates["pinned"] is True and updates["hidden"] is True

    # 取消置顶：pinned_at 清空
    resp = client.patch("/api/v1/admin/cards/gh-1", json={"pinned": False})
    assert resp.status_code == 200
    assert fake_kb.updates[-1][1]["pinned_at"] is None


def test_admin_update_card_errors(client, as_admin, fake_kb):
    resp = client.patch("/api/v1/admin/cards/gh-1", json={})
    assert resp.status_code == 422
    assert resp.json()["code"] == "NO_CHANGES"

    resp = client.patch("/api/v1/admin/cards/not-exist", json={"hidden": True})
    assert resp.status_code == 404
    assert resp.json()["code"] == "CARD_NOT_FOUND"


def test_prepend_pinned_dedupes_and_respects_limit():
    kb = _FakeKB()
    kb.cards["gh-1"]["pinned"] = True
    items = [
        {"id": "gh-1", "title": "alpha"},
        {"id": "gh-3", "title": "gamma"},
    ]
    merged = asyncio.run(
        discover_routes._prepend_pinned(kb, items, limit=2, item_type="repo")
    )
    assert [i["id"] for i in merged] == ["gh-1", "gh-3"]

    # 来源筛选是硬约束：置顶 card 不属于该来源时不出现
    pinned = asyncio.run(
        discover_routes._prepend_pinned(kb, items, limit=2, item_type="repo", sources=["lab_openai"])
    )
    assert [i["id"] for i in pinned] == ["gh-1", "gh-3"]  # 没有置顶匹配 → 原样返回


def test_card_filter_excludes_hidden_by_default():
    from src.modules.discovery.tech_knowledge import _card_filter

    default = _card_filter("repo").model_dump(exclude_none=True)
    keys = [c["key"] for c in default["must_not"]]
    assert "hidden" in keys

    include = _card_filter("repo", include_hidden=True).model_dump(exclude_none=True)
    assert "must_not" not in include


def test_kb_update_card_fields_and_admin_list():
    from src.modules.discovery.tech_knowledge import TechKnowledgeBase

    kb = TechKnowledgeBase.__new__(TechKnowledgeBase)
    kb._pool_cache = {}
    kb._pool_lock = __import__("threading").Lock()
    kb._source_cache = {}
    kb._source_lock = __import__("threading").Lock()
    kb._topic_cache = {}
    kb._topic_lock = __import__("threading").Lock()

    class _Point:
        def __init__(self, pid, payload):
            self.id = pid
            self.payload = payload

    class _FakeQdrant:
        def __init__(self):
            self.points = [
                _Point(11, {"id": "gh-1", "type": "repo", "title": "Alpha", "summary": "a"}),
                _Point(22, {"id": "gh-2", "type": "repo", "title": "Beta", "pinned": True, "pinned_at": "2026-12-16T01:00:00+00:00"}),
            ]
            self.set_calls = []

        def scroll(self, **kwargs):
            if kwargs.get("scroll_filter") is not None:
                cond = kwargs["scroll_filter"].must[0]
                item_id = cond.match.value
                matched = [p for p in self.points if p.payload.get("id") == item_id]
            else:
                matched = list(self.points)
            return matched, None

        def set_payload(self, collection_name, payload, points, timeout=None):
            self.set_calls.append((points, payload))
            for p in self.points:
                if p.id in points:
                    p.payload.update(payload)

    kb.qdrant = _FakeQdrant()

    merged = kb.update_card_fields("gh-1", {"hidden": True, "summary": "新摘要"})
    assert merged["hidden"] is True
    assert kb.qdrant.set_calls == [([11], {"hidden": True, "summary": "新摘要"})]
    assert kb.update_card_fields("missing", {"hidden": True}) is None

    listed = kb.admin_list_cards(search="beta")
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == "gh-2"
    # 下架卡片在后台列表仍可见
    all_cards = kb.admin_list_cards()
    assert {c["id"] for c in all_cards["items"]} == {"gh-1", "gh-2"}
    assert all_cards["items"][0]["id"] == "gh-2"  # 置顶排最前
