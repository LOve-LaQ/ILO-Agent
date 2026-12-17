# Tests - API 契约边界
"""
阶段 1「契约边界」验收测试。

覆盖三件事：
1. OpenAPI 里每个接口都声明了明确的 2xx 响应 schema —— 前端 `npm run gen:api`
   才能派生类型，`/docs` 也才无空洞；
2. 统一错误契约 {code, message, detail} 在 400/404/409/422 各分支真实生效；
3. discover / learning 主链路的真实往返（离线可复现，见 conftest 的 LLM 降级夹具）。

运行：cd backend && .\\ilo\\Scripts\\python.exe -m pytest tests -v
"""

import pytest

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
CATEGORY_CODES = {
    "backend",
    "frontend",
    "ai_ml",
    "devops",
    "database",
    "mobile",
    "security",
    "tools",
    "other",
}


def _operations(openapi: dict):
    """遍历 OpenAPI 中的所有 (path, method, operation)"""
    for path, item in openapi["paths"].items():
        for method, operation in item.items():
            if method in HTTP_METHODS:
                yield path, method, operation


@pytest.fixture(scope="module")
def openapi(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200
    return response.json()


def _create_session(client, item_id: str = "test-item-1", topic: str = "pytest 契约测试主题") -> str:
    response = client.post(
        "/api/v1/learning/session",
        json={
            "news_item_id": item_id,
            "title": topic,
            "summary": "用于验证学习会话契约",
            "core_concepts": ["fixture", "断言"],
            "time_budget": 15,
            "preferred_depth": "medium",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "created"
    assert set(body["context"]) == {"topic", "time_budget_minutes", "current_state"}
    return body["session_id"]


# ---------------------------------------------------------------- 契约完整性


def test_every_operation_declares_success_schema(openapi):
    """每个接口的 2xx 响应都必须有明确 schema，不允许出现 unknown / 空 schema"""
    missing = []
    for path, method, operation in _operations(openapi):
        success = {
            status: response
            for status, response in operation["responses"].items()
            if status.isdigit() and 200 <= int(status) < 300
        }
        schema = None
        for response in success.values():
            schema = response.get("content", {}).get("application/json", {}).get("schema")
            if schema:
                break
        if not schema:
            missing.append(f"{method.upper()} {path}")
    assert not missing, f"以下接口缺少 2xx 响应 schema: {missing}"


def test_every_business_operation_declares_error_contract(openapi):
    """业务接口必须把统一错误信封写进契约，前端才有类型可用"""
    schemas = openapi["components"]["schemas"]
    assert "ErrorResponse" in schemas, "ErrorResponse 未进入 OpenAPI"
    assert set(schemas["ErrorResponse"]["required"]) == {"code", "message"}

    missing = []
    for path, method, operation in _operations(openapi):
        if not path.startswith("/api/v1/"):
            continue
        for status in ("400", "401", "403", "404", "422", "500"):
            if status not in operation["responses"]:
                missing.append(f"{method.upper()} {path} -> {status}")
    assert not missing, f"以下接口缺少错误响应声明: {missing}"


def test_card_contract_fields_are_typed(openapi):
    """TechCard 必须是收敛后的字段集，不能再出现 created_at / updated_at 双命名"""
    tech_card = openapi["components"]["schemas"]["TechCard"]
    properties = tech_card["properties"]
    assert "created_at" not in properties
    assert "updated_at" not in properties
    assert "published_at" in properties
    assert "source_updated_at" in properties
    # type / category 必须是受控枚举，而不是自由字符串
    assert tech_card["properties"]["type"]["enum"] == ["repo", "article"]
    assert set(tech_card["properties"]["category"]["enum"]) == CATEGORY_CODES


# ---------------------------------------------------------------- discover


def test_news_returns_card_list_contract(client):
    response = client.get("/api/v1/discover/news", params={"limit": 3})
    assert response.status_code == 200, response.text
    body = response.json()

    assert set(body) >= {"items", "count", "total", "has_more", "source"}
    assert body["count"] == len(body["items"])
    assert body["count"] <= 3

    for card in body["items"]:
        assert isinstance(card["id"], str) and card["id"]
        assert isinstance(card["title"], str) and card["title"]
        assert card["type"] in {"repo", "article"}
        assert card["category"] in CATEGORY_CODES


def test_articles_keep_contract_and_degrade_gracefully(client):
    """文章接口不得再抛 503：知识库为空时回退内置示例并用 source 标识"""
    response = client.get("/api/v1/discover/articles", params={"limit": 3})
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["source"] in {"knowledge_base", "sample"}
    if body["source"] == "sample":
        assert body["count"] > 0, "降级到 sample 时不应返回空列表"
    assert all(card["type"] == "article" for card in body["items"])
    assert all(card["category"] in CATEGORY_CODES for card in body["items"])


# ---------------------------------------------------------------- 错误契约


def test_validation_error_uses_error_envelope(client):
    response = client.post("/api/v1/learning/complete", json={})
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert body["message"]
    assert "detail" in body


def test_unknown_session_returns_404_envelope(client):
    response = client.post("/api/v1/learning/complete", json={"session_id": "sess_not_exist"})
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "SESSION_NOT_FOUND"
    assert "重新打开卡片" in body["message"]


def test_quiz_before_explanation_returns_409(client):
    session_id = _create_session(client, item_id="quiz-not-ready")
    response = client.post(
        "/api/v1/learning/quiz", json={"session_id": session_id, "user_answers": [0]}
    )
    assert response.status_code == 409
    assert response.json()["code"] == "QUIZ_NOT_READY"


def test_missing_message_returns_400_envelope(client):
    # 空白问题：必须在读取会话上下文之前被拦下
    session_id = _create_session(client, item_id="blank-msg")
    response = client.post(
        "/api/v1/learning/chat", json={"session_id": session_id, "message": "   "}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "MESSAGE_REQUIRED"

    # session_id 是必填：缺了就在 schema 层被挡（422），
    # 而不是退化成某个默认/临时会话继续作答
    missing_session = client.post("/api/v1/learning/chat", json={"message": "hi"})
    assert missing_session.status_code == 422


# ---------------------------------------------------------------- learning 主链路


def test_session_chat_complete_lifecycle(client):
    session_id = _create_session(client, item_id="lifecycle-item")

    chat = client.post(
        "/api/v1/learning/chat",
        json={
            "session_id": session_id,
            "message": "什么是 fixture？",
            "conversation_history": [{"role": "user", "content": "你好"}],
        },
    )
    assert chat.status_code == 200, chat.text
    chat_body = chat.json()
    assert chat_body["session_id"] == session_id
    assert chat_body["response"]
    # sources 必须回填真实会话上下文，而非硬编码占位
    assert chat_body["sources"]["topic"] == "pytest 契约测试主题"
    # 检索默认关闭（见 conftest 的 `_disable_rag_in_chat`），但字段必须在 ——
    # 前端的类型是从 OpenAPI 派生的，字段缺席会让生成出来的类型与运行时不一致。
    assert chat_body["sources"]["references"] == []
    assert len(chat_body["conversation_history"]) == 3

    done = client.post("/api/v1/learning/complete", json={"session_id": session_id})
    assert done.status_code == 200, done.text
    done_body = done.json()
    assert done_body["status"] == "completed"
    assert done_body["topic"] == "pytest 契约测试主题"
    assert done_body["elapsed_minutes"] >= 0

    # 会话结束后应被清理，再次操作返回 404 而不是 500
    again = client.post("/api/v1/learning/complete", json={"session_id": session_id})
    assert again.status_code == 404
    assert again.json()["code"] == "SESSION_NOT_FOUND"


def test_chat_surfaces_block_level_references_when_retrieval_injects(client, monkeypatch):
    """检索真的注入时，响应要带**块级**引用（可溯源到卡 + 小节 + 链接）。

    这里把 `build_chat_context` 换成假件：真检索会调 embedding API 再连本机
    Qdrant，违背「单测离线可复现」。本用例要验的是**接线** ——
    注入的东西有没有走到提示词和响应字段里；检索本身的行为由
    `test_chat_context.py` 覆盖。
    """
    from src.core.config import settings
    from src.modules.rag import chat_context as cc

    session_id = _create_session(client, item_id="rag-chat-item")

    async def _fake_build(message, **kwargs):
        # 顺带断言路由把**本轮提问原话**传下去了（查询不做改写、不拼主题锚点）
        assert message == "它怎么安装？"
        return cc.ChatContext(
            query=message,
            block="【参考资料】（来自项目知识库，按相关度从高到低）\n[1] 某仓库\n正文内容",
            references=(
                cc.ChatReference(
                    ordinal=1,
                    card_id="card-1",
                    title="某仓库",
                    source_url="https://example.com/repo",
                    score=0.66,
                    heading_path=("Usage", "Install"),
                    excerpt="正文内容",
                ),
            ),
            reason="ok",
        )

    monkeypatch.setattr(settings, "rag_chat_enabled", True)
    monkeypatch.setattr(cc, "build_chat_context", _fake_build)

    resp = client.post(
        "/api/v1/learning/chat",
        json={"session_id": session_id, "message": "它怎么安装？"},
    )
    assert resp.status_code == 200, resp.text
    refs = resp.json()["sources"]["references"]
    assert len(refs) == 1
    assert refs[0]["ordinal"] == 1
    assert refs[0]["card_id"] == "card-1"
    assert refs[0]["heading_path"] == ["Usage", "Install"]
    assert refs[0]["source_url"] == "https://example.com/repo"


def test_push_and_response_use_real_session_context(client):
    topic = "pytest 推送上下文主题"
    session_id = _create_session(client, item_id="push-item", topic=topic)

    push = client.post("/api/v1/learning/push", json={"session_id": session_id})
    assert push.status_code == 200, push.text
    push_body = push.json()
    assert push_body["state"] == "pushed"
    assert topic in push_body["message"]
    assert push_body["actions"]

    learn = client.post(
        "/api/v1/learning/response", json={"session_id": session_id, "user_input": "展开讲讲"}
    )
    assert learn.status_code == 200, learn.text
    learn_body = learn.json()
    assert learn_body["state"] == "quiz"
    assert learn_body["explanation"]
    assert len(learn_body["quiz"]["questions"]) == learn_body["quiz"]["total"]


def test_quiz_response_shape(client):
    session_id = _create_session(client, item_id="quiz-item")
    learn = client.post(
        "/api/v1/learning/response", json={"session_id": session_id, "user_input": "展开讲讲"}
    )
    questions = learn.json()["quiz"]["questions"]

    response = client.post(
        "/api/v1/learning/quiz",
        json={
            "session_id": session_id,
            "user_answers": [q["correct_answer"] for q in questions],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "fsrs_update"
    assert body["score"] == 1.0
    assert len(body["explanations"]) == len(questions)
    assert body["review_data"]["new_interval"] > 0


def test_learning_health_contract(client):
    response = client.get("/api/v1/learning/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert isinstance(body["state_machine_ready"], bool)


# ---------------------------------------------------------------- 根路由


def test_root_and_health_contracts(client):
    root = client.get("/")
    assert root.status_code == 200
    assert set(root.json()) == {"service", "version", "status", "docs", "health"}

    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert set(body) == {"status", "service", "checks"}
    # 健康检查必须真实探测依赖（而非硬编码 healthy）：checks 要如实列出每个依赖状态
    assert set(body["checks"]) == {"redis", "postgres", "qdrant"}
    assert body["status"] in {"healthy", "degraded"}


def test_health_detects_redis_that_died_after_cache(monkeypatch):
    """Redis 在首次连接成功后挂掉：get_redis() 仍返回缓存 client，但 ping 失败。

    /health 必须如实报 unavailable —— 旧实现用 `get_redis() is not None` 判断，
    运行中故障会一路报 ok，监控看不见限流与会话撤销已静默降级。
    """
    from src.api import main as main_mod
    from src.core import redis_client

    class _DeadClient:
        def ping(self):
            raise ConnectionError("redis went away")

    monkeypatch.setattr(redis_client, "get_redis", lambda: _DeadClient())
    checks = main_mod._probe_dependencies()
    assert checks["redis"] == "unavailable"


# ---------------------------------------------------------------- 权限边界


PROTECTED_CALLS = [
    ("post", "/api/v1/learning/session", {"news_item_id": "x"}),
    ("post", "/api/v1/learning/push", {"session_id": "sess_x"}),
    ("post", "/api/v1/learning/chat", {"message": "hi"}),
    ("post", "/api/v1/learning/response", {"session_id": "sess_x", "user_input": "讲讲"}),
    ("post", "/api/v1/learning/quiz", {"session_id": "sess_x", "user_answers": []}),
    ("post", "/api/v1/learning/complete", {"session_id": "sess_x"}),
    ("get", "/api/v1/auth/me", None),
    # 个人中心：全部只看 current_user 自己的数据，未登录必须 401
    ("get", "/api/v1/me/profile", None),
    ("get", "/api/v1/me/bookmarks", None),
    ("post", "/api/v1/me/bookmarks/article-001", None),
    ("delete", "/api/v1/me/bookmarks/article-001", None),
    ("get", "/api/v1/me/sessions", None),
    ("get", "/api/v1/me/sessions/sess_x", None),
    ("get", "/api/v1/me/activities", None),
]


@pytest.mark.parametrize(
    "method,path,payload", PROTECTED_CALLS, ids=[f"{m} {p}" for m, p, _ in PROTECTED_CALLS]
)
def test_protected_endpoints_require_login(anonymous_client, method, path, payload):
    """未登录访问受保护接口必须是 401（而不是 500 或静默放行）"""
    send = getattr(anonymous_client, method)
    response = send(path, json=payload) if payload is not None else send(path)
    assert response.status_code == 401, f"{method.upper()} {path} -> {response.status_code}"
    body = response.json()
    assert body["code"] in {"NOT_AUTHENTICATED", "TOKEN_INVALID", "USER_NOT_FOUND"}
    assert body["message"]


def test_discover_and_learning_health_stay_anonymous(anonymous_client):
    """边界另一侧：资讯浏览与健康探针不要求登录"""
    news = anonymous_client.get("/api/v1/discover/news", params={"limit": 1})
    assert news.status_code == 200
    health = anonymous_client.get("/api/v1/learning/health")
    assert health.status_code == 200


def test_session_owner_comes_from_token_not_request_body(client, test_user_id):
    """会话归属者取自 access token，请求体里的 user_id 不再被信任"""
    response = client.post(
        "/api/v1/learning/session",
        json={"news_item_id": "owner-check", "user_id": "attacker-supplied-id"},
    )
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]

    from src.api.routes.learning import get_state_machine

    context = get_state_machine().active_sessions[session_id]
    assert context["user_id"] == str(test_user_id)


def test_another_users_session_is_forbidden(client):
    """拿到别人的 session_id 也不能读其内容"""
    created = client.post(
        "/api/v1/learning/session", json={"news_item_id": "cross-user-check"}
    )
    session_id = created.json()["session_id"]

    from src.api.routes.learning import get_state_machine

    get_state_machine().active_sessions[session_id]["user_id"] = "someone-else"

    response = client.post("/api/v1/learning/complete", json={"session_id": session_id})
    assert response.status_code == 403
    assert response.json()["code"] == "SESSION_FORBIDDEN"


def test_auth_contract_is_exposed(openapi):
    """认证接口必须进入契约，且 refresh 走 httpOnly Cookie"""
    paths = openapi["paths"]
    assert "/api/v1/auth/register" in paths
    assert "/api/v1/auth/login" in paths
    assert "/api/v1/auth/refresh" in paths
    assert "/api/v1/auth/logout" in paths
    assert "/api/v1/auth/me" in paths

    session_schema = openapi["components"]["schemas"]["SessionCreateRequest"]
    assert "user_id" not in session_schema["properties"], (
        "SessionCreateRequest 不应包含 user_id —— 身份只能来自 token"
    )


def test_me_and_provenance_contracts_are_exposed(openapi):
    """个人中心与内容溯源必须进入契约，前端才能据此生成类型"""
    paths = openapi["paths"]
    for path in (
        "/api/v1/me/profile",
        "/api/v1/me/bookmarks",
        "/api/v1/me/bookmarks/{item_id}",
        "/api/v1/me/sessions",
        "/api/v1/me/sessions/{session_id}",
        "/api/v1/me/activities",
        "/api/v1/discover/cards/{card_id}",
        "/api/v1/discover/cards/{card_id}/provenance",
    ):
        assert path in paths, f"契约缺少 {path}"


def test_card_detail_is_readable_anonymously(anonymous_client):
    """学习页独立路由按 id 回查卡片：匿名可读，不存在时返回统一错误信封"""
    response = anonymous_client.get("/api/v1/discover/cards/article-001")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == "article-001"

    missing = anonymous_client.get("/api/v1/discover/cards/no-such-card")
    assert missing.status_code == 404
    assert missing.json()["code"] == "CARD_NOT_FOUND"


def test_provenance_is_readable_anonymously(anonymous_client):
    """内容溯源是公开的卡片元数据：匿名可读，且没有记录时也照常返回卡片"""
    response = anonymous_client.get("/api/v1/discover/cards/article-001/provenance")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["known"] is False
    assert body["card"] is not None


# ---------------------------------------------------------------- 个性化推荐字段


def test_news_declares_recommend_fields_in_contract(openapi):
    """推荐字段必须进契约（且为可选），前端才能派生类型"""
    properties = openapi["components"]["schemas"]["TechCard"]["properties"]
    assert "recommend_score" in properties
    assert "recommend_reason" in properties


def test_news_recommend_fields_are_null_without_profile(client):
    """登录但拿不到画像（新用户 / 无行为 / 库不可用）→ 字段存在且为 null

    字段必须始终存在：前端只需一套渲染逻辑，「本次不是个性化」用 null 表达，
    而不是靠缺字段。
    """
    response = client.get("/api/v1/discover/news", params={"limit": 2})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["source"] in {"knowledge_base", "github", "sample"}

    for card in body["items"]:
        assert "recommend_score" in card
        assert "recommend_reason" in card
        assert card["recommend_score"] is None
        assert card["recommend_reason"] is None


def test_news_recommend_fields_are_null_for_anonymous(anonymous_client):
    """未登录不看画像，但也必须照常返回卡片（个性化不能变成登录墙）"""
    response = anonymous_client.get("/api/v1/discover/news", params={"limit": 1})
    assert response.status_code == 200, response.text

    for card in response.json()["items"]:
        assert card["recommend_score"] is None
        assert card["recommend_reason"] is None
