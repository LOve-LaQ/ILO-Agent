# Tests - 新用户兴趣 onboarding（真实 PostgreSQL + 画像构建单测）

import uuid

import pytest
from sqlalchemy import delete, select

from src.core.db import get_session_factory, is_database_configured
from src.models.engagement import UserActivity, UserBookmark
from src.models.interest import UserInterestProfile
from src.models.user import User
from tests._auth_helpers import register_and_login

pytestmark = pytest.mark.skipif(
    not is_database_configured(),
    reason="需要 DATABASE_URL（本机 PostgreSQL + backend/.env）",
)

EMAIL_PREFIX = "onb_"
PASSWORD = "Str0ng-Passw0rd"


def _payload() -> dict:
    token = uuid.uuid4().hex[:10]
    return {
        "email": f"{EMAIL_PREFIX}{token}@example.com",
        "username": f"onb_{token}",
        "password": PASSWORD,
    }


def _hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _purge() -> None:
    with get_session_factory()() as session:
        user_ids = (
            session.execute(select(User.id).where(User.email.like(f"{EMAIL_PREFIX}%")))
            .scalars()
            .all()
        )
        if user_ids:
            session.execute(
                delete(UserInterestProfile).where(UserInterestProfile.user_id.in_(user_ids))
            )
            session.execute(delete(UserBookmark).where(UserBookmark.user_id.in_(user_ids)))
            session.execute(delete(UserActivity).where(UserActivity.user_id.in_(user_ids)))
            session.execute(delete(User).where(User.id.in_(user_ids)))
        session.commit()


@pytest.fixture(scope="module", autouse=True)
def _cleanup():
    _purge()
    yield
    _purge()


def test_new_user_needs_onboarding_and_lists_options(anonymous_client):
    client = anonymous_client
    data = register_and_login(client, _payload())
    token = data["access_token"]
    assert data["user"]["onboarded"] is False
    assert data["user"]["interest_topics"] == []

    resp = client.get("/api/v1/me/interests", headers=_hdr(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["onboarded"] is False
    assert body["max_topics"] == 6
    keys = [o["key"] for o in body["options"]]
    assert "ai_ml" in keys and "backend" in keys
    assert "other" not in keys
    assert all(o["label"] and o["description"] for o in body["options"])


def test_save_interests_then_onboarded(anonymous_client):
    client = anonymous_client
    data = register_and_login(client, _payload())
    token = data["access_token"]

    resp = client.put(
        "/api/v1/me/interests",
        headers=_hdr(token),
        json={"topics": ["ai_ml", "backend", "ai_ml"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["topics"] == ["ai_ml", "backend"]  # 去重、保序
    assert body["onboarded"] is True

    me = client.get("/api/v1/auth/me", headers=_hdr(token)).json()
    assert me["onboarded"] is True
    assert me["interest_topics"] == ["ai_ml", "backend"]

    # 跳过引导：空数组也标记 onboarded，不再重复弹引导
    resp = client.put("/api/v1/me/interests", headers=_hdr(token), json={"topics": []})
    assert resp.status_code == 200
    assert resp.json()["topics"] == []
    assert resp.json()["onboarded"] is True


def test_interests_validation(anonymous_client):
    client = anonymous_client
    data = register_and_login(client, _payload())
    token = data["access_token"]

    resp = client.put(
        "/api/v1/me/interests", headers=_hdr(token), json={"topics": ["other"]}
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "INTEREST_TOPIC_UNKNOWN"

    resp = client.put(
        "/api/v1/me/interests",
        headers=_hdr(token),
        json={"topics": ["ai_ml", "backend", "frontend", "devops", "database", "mobile", "security"]},
    )
    assert resp.status_code == 422
    assert resp.json()["code"] == "TOO_MANY_INTERESTS"


def test_interests_require_login(anonymous_client):
    assert anonymous_client.get("/api/v1/me/interests").status_code == 401
    assert (
        anonymous_client.put("/api/v1/me/interests", json={"topics": []}).status_code
        == 401
    )


def test_build_profile_uses_topics_when_no_behaviour(monkeypatch):
    """零行为新用户：仅凭 onboarding 主题也能构建出归一化画像向量"""
    from src.services import interest_profile as ip

    class _FakeKB:
        def topic_vectors(self, categories, per_topic=20):
            assert categories == ["ai_ml"]
            return {"c1": [3.0, 4.0], "c2": [0.0, 5.0]}

        def get_vectors_by_ids(self, ids, deadline=None):
            raise AssertionError("主题向量已覆盖全部候选，不应再次查向量")

    monkeypatch.setattr(ip, "is_database_configured", lambda: True)
    monkeypatch.setattr(ip, "embedding_fingerprint", lambda: "fake:model:2")
    monkeypatch.setattr(ip, "collect_signals", lambda uid: [])
    monkeypatch.setattr(ip, "load_user_topics", lambda uid: ["ai_ml"])
    monkeypatch.setattr(ip, "_load_stored", lambda uid: None)
    saved = {}
    monkeypatch.setattr(
        ip, "_save_profile", lambda uid, vec, fp, cnt: saved.update(vec=vec, fp=fp, cnt=cnt)
    )
    import src.modules.discovery.tech_knowledge as tk

    monkeypatch.setattr(tk, "get_knowledge_base", lambda: _FakeKB())

    uid = str(uuid.uuid4())
    vec = ip.build_user_profile(uid)
    assert vec is not None
    norm = sum(v * v for v in vec) ** 0.5
    assert abs(norm - 1.0) < 1e-9
    assert saved["cnt"] == 2
    assert "|t:" in saved["fp"]


def test_build_profile_returns_none_without_signals_or_topics(monkeypatch):
    from src.services import interest_profile as ip

    monkeypatch.setattr(ip, "is_database_configured", lambda: True)
    monkeypatch.setattr(ip, "embedding_fingerprint", lambda: "fake:model:2")
    monkeypatch.setattr(ip, "collect_signals", lambda uid: [])
    monkeypatch.setattr(ip, "load_user_topics", lambda uid: [])
    assert ip.build_user_profile(str(uuid.uuid4())) is None
