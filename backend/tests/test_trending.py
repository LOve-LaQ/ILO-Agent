# Tests - GitHub 官方日榜（GET /discover/rankings/trending）
"""覆盖四层：

1. **解析器**：真实页面裁剪样本 → 字段完整、rank 连续、赞助位打标；残页/结构变化拒绝写库
2. **抓取调度**：成功落库、失败不写半截、Redis 锁防重复、当日缺数据补抓
3. **接口契约**：字段齐全、day/scope 参数校验、stale 语义、无快照降级
4. **知识库联动**：命中 `card_payload.title` 的仓库带出 card_id 与中文摘要

全部离线：不打真实 GitHub，不连真实数据库（conftest 已把 trending_store 的
`is_database_configured` 打桩为 False，用例用 monkeypatch 注入快照）。
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.modules.discovery import github_trending as gt

FIXTURE = Path(__file__).parent / "fixtures" / "trending_daily.html"


def _utc_today() -> date:
    """与路由同口径（UTC 日期），避免北京时间 0~8 点本地日期与 UTC 差一天"""
    return datetime.now(timezone.utc).date()


SNAPSHOT_KEYS = (
    "scope",
    "day",
    "captured_at",
    "items",
    "item_count",
    "available_days",
    "source",
    "stale",
    "note",
)
ITEM_KEYS = (
    "rank",
    "full_name",
    "url",
    "description",
    "stars_today",
    "stars_total",
    "language",
    "sponsored",
    "card_id",
    "has_explanation",
    "summary_cn",
)


@pytest.fixture(scope="module")
def fixture_html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


# ================================================================ 解析器
def test_parse_real_fixture_returns_all_rows(fixture_html):
    items = gt.parse_trending_html(fixture_html)
    assert len(items) == 12
    assert [item["rank"] for item in items] == list(range(1, 13))

    top = items[0]
    assert top["full_name"] == "openai/plugins"
    assert top["url"] == "https://github.com/openai/plugins"
    assert top["description"] == "OpenAI Plugins"
    assert top["language"] == "JavaScript"
    assert top["stars_today"] == 620
    assert top["stars_total"] == 10281
    assert top["sponsored"] is False


def test_parse_marks_sponsored_rows(fixture_html):
    items = gt.parse_trending_html(fixture_html)
    sponsored = [item["full_name"] for item in items if item["sponsored"]]
    # 页面上的赞助位带「Sponsor @xxx」按钮，但 h2 仍是正常仓库链接，解析不能丢
    assert "danieldaeschle/rusty-teams" in sponsored
    # 非赞助位不应被误标
    assert "openai/plugins" not in sponsored


def test_parse_rejects_short_or_broken_page():
    with pytest.raises(gt.TrendingParseError):
        gt.parse_trending_html("<html>blocked</html>")
    with pytest.raises(gt.TrendingParseError):
        gt.parse_trending_html("<html>" + "x" * 6000 + "</html>")


def test_parse_rejects_page_with_too_few_items(fixture_html):
    """只剩 3 条有效条目 < MIN_ITEMS：宁可失败也不写不完整快照"""
    blocks = fixture_html.split("<article")[1:4]
    short_html = "<main>" + "".join("<article" + b for b in blocks) + "</main>"
    short_html += " " * 6000
    with pytest.raises(gt.TrendingParseError):
        gt.parse_trending_html(short_html)


def test_parse_skips_rows_without_stars_today(fixture_html):
    """没有「X stars today」的条目对日涨星榜无意义，应跳过而不是填 0 混进榜单"""
    blocks = fixture_html.split("<article")[1:]
    broken = blocks[0].replace("stars today", "stars this month")
    html = "<main><article" + broken + "".join("<article" + b for b in blocks[1:]) + "</main>"
    items = gt.parse_trending_html(html)
    assert len(items) == 11
    assert "openai/plugins" not in [item["full_name"] for item in items]


def test_parse_description_is_not_taken_from_svg_path_tag():
    """真实页面 svg 里有 `<path ...>`：`<p[^>]*>` 会把 path 当成 p 标签匹配，
    描述变成「Star openai / plugins」之类按钮文案（已踩过的坑，回归测试钉死）"""
    block = (
        '<article class="Box-row">'
        '<svg><path d="M8 .25h1"></path></svg>'
        '<h2><a href="/openai/plugins">openai / plugins</a></h2>'
        '<p class="col-9 color-fg-muted my-1 tmp-pr-4">OpenAI Plugins</p>'
        '<div>'
        '<span itemprop="programmingLanguage">JavaScript</span>'
        '<a href="/openai/plugins/stargazers">10,281</a>'
        '<span>620 stars today</span></div></article>'
    )
    html = "<main>" + "".join(block.replace("openai", f"o{i}") for i in range(6)) + "</main>"
    html += " " * 5000
    items = gt.parse_trending_html(html)
    assert items[0]["description"] == "OpenAI Plugins"


def test_build_url_for_scopes():
    assert gt.build_url("all") == "https://github.com/trending?since=daily"
    assert "spoken_language_code=zh" in gt.build_url("zh")


# ================================================================ 抓取与调度
def _fake_items(count: int = 8) -> List[Dict[str, Any]]:
    return [
        {
            "rank": i + 1,
            "full_name": f"owner{i}/repo{i}",
            "url": f"https://github.com/owner{i}/repo{i}",
            "description": f"repo {i}",
            "language": "Python",
            "stars_total": 1000 - i,
            "stars_today": 100 - i,
            "sponsored": False,
        }
        for i in range(count)
    ]


def test_capture_scope_saves_snapshot_and_releases_lock(monkeypatch, fake_redis):
    from src.services import trending_scheduler, trending_store

    saved: List[Dict[str, Any]] = []

    async def _fake_fetch(scope: str):
        assert scope == "all"
        return _fake_items()

    monkeypatch.setattr(gt, "fetch_trending", _fake_fetch)
    monkeypatch.setattr(
        trending_store,
        "save_snapshot",
        lambda day, scope, items, **kwargs: saved.append(
            {"day": day, "scope": scope, "items": items, **kwargs}
        ),
    )

    day = date(2026, 12, 17)
    ok = asyncio.run(trending_scheduler.capture_scope("all", day))
    assert ok is True
    assert len(saved) == 1
    assert saved[0]["day"] == day
    assert saved[0]["scope"] == "all"
    assert len(saved[0]["items"]) == 8
    assert saved[0]["source_url"] == gt.build_url("all")
    # 锁在 finally 里释放，下一次重试才能拿到
    assert fake_redis.get(trending_scheduler.build_lock_key(day, "all")) is None


def test_capture_scope_failure_does_not_write(monkeypatch, fake_redis):
    from src.services import trending_scheduler, trending_store

    calls: List[Any] = []

    async def _fake_fetch(scope: str):
        raise gt.TrendingParseError("结构变了")

    monkeypatch.setattr(gt, "fetch_trending", _fake_fetch)
    monkeypatch.setattr(
        trending_store, "save_snapshot", lambda *a, **k: calls.append("save")
    )

    ok = asyncio.run(trending_scheduler.capture_scope("all", date(2026, 12, 17)))
    assert ok is False
    assert calls == []


def test_capture_scope_skips_when_other_instance_holds_lock(monkeypatch, fake_redis):
    from src.services import trending_scheduler, trending_store

    day = date(2026, 12, 17)
    fake_redis.set(trending_scheduler.build_lock_key(day, "all"), "1", ex=60)

    called: List[Any] = []

    async def _fake_fetch(scope: str):
        called.append(scope)
        return _fake_items()

    monkeypatch.setattr(gt, "fetch_trending", _fake_fetch)
    monkeypatch.setattr(trending_store, "save_snapshot", lambda *a, **k: None)

    ok = asyncio.run(trending_scheduler.capture_scope("all", day))
    assert ok is False
    assert called == []


def test_run_once_captures_only_missing_scopes(monkeypatch, fake_redis):
    from src.services import trending_scheduler, trending_store

    captured: List[str] = []

    async def _fake_capture(scope: str, day=None):
        captured.append(scope)
        return True

    monkeypatch.setattr(trending_scheduler, "capture_scope", _fake_capture)
    monkeypatch.setattr(
        trending_store, "has_snapshot", lambda day, scope: scope == "all"
    )

    saved = asyncio.run(trending_scheduler.run_once(datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc)))
    assert saved == 1
    assert captured == ["zh"]


def test_scheduler_time_helpers():
    from src.services import trending_scheduler as ts

    before = datetime(2026, 12, 17, 0, 5, tzinfo=timezone.utc)
    after = datetime(2026, 12, 17, 0, 25, tzinfo=timezone.utc)
    assert ts.capture_time_passed(before) is False
    assert ts.capture_time_passed(after) is True
    wait = ts.seconds_until_next_capture(datetime(2026, 12, 17, 0, 25, tzinfo=timezone.utc))
    assert 0 < wait <= 86400


# ================================================================ 接口契约
def _snapshot(day: date, items: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    rows = items if items is not None else _fake_items(3)
    return {
        "day": day.isoformat(),
        "scope": "all",
        "captured_at": datetime(day.year, day.month, day.day, 0, 25, tzinfo=timezone.utc),
        "items": rows,
        "item_count": len(rows),
        "parser_version": gt.PARSER_VERSION,
        "source_url": gt.build_url("all"),
    }


@pytest.fixture
def trending_store_fake(monkeypatch):
    from src.services import trending_store

    state: Dict[str, Any] = {
        "snapshot": _snapshot(_utc_today()),
        "days": [_utc_today().isoformat()],
        "mapping": {},
        "day_calls": [],
    }

    def _get(scope: str, day: date | None = None):
        state["day_calls"].append(day)
        snap = state["snapshot"]
        if snap is None:
            return None
        if day is not None and snap["day"] != day.isoformat():
            return None
        return snap

    monkeypatch.setattr(trending_store, "get_snapshot", _get)
    monkeypatch.setattr(trending_store, "list_days", lambda scope, limit=7: state["days"])
    monkeypatch.setattr(
        trending_store,
        "match_in_library",
        lambda names: dict(state["mapping"]),
    )
    return state


def test_trending_contract_returns_snapshot(client, fake_redis, trending_store_fake):
    resp = client.get("/api/v1/discover/rankings/trending")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert set(SNAPSHOT_KEYS) <= set(body)
    assert body["scope"] == "all"
    assert body["source"] == "snapshot"
    assert body["item_count"] == 3
    assert len(body["items"]) == 3
    assert set(ITEM_KEYS) <= set(body["items"][0])
    assert body["day"] == _utc_today().isoformat()
    assert body["stale"] is False
    assert body["available_days"] == [_utc_today().isoformat()]
    assert "GitHub Trending" in body["note"]


def test_trending_stale_flag_and_note(client, fake_redis, trending_store_fake):
    yesterday = _utc_today() - timedelta(days=1)
    trending_store_fake["snapshot"] = _snapshot(yesterday)
    trending_store_fake["days"] = [yesterday.isoformat()]

    body = client.get("/api/v1/discover/rankings/trending").json()
    assert body["stale"] is True
    assert body["day"] == yesterday.isoformat()
    assert yesterday.isoformat() in body["note"]


def test_trending_day_param_is_forwarded(client, fake_redis, trending_store_fake):
    day = _utc_today().isoformat()
    body = client.get(f"/api/v1/discover/rankings/trending?day={day}").json()
    assert body["source"] == "snapshot"
    assert trending_store_fake["day_calls"][-1] == _utc_today()

    # 请求一个不存在的日期 → 降级为 unavailable，且提示可选日期
    body = client.get("/api/v1/discover/rankings/trending?day=2020-01-01").json()
    assert body["source"] == "unavailable"
    assert body["items"] == []
    assert "2020-01-01" in body["note"]


def test_trending_unavailable_when_no_snapshot(client, fake_redis, trending_store_fake):
    trending_store_fake["snapshot"] = None
    body = client.get("/api/v1/discover/rankings/trending?scope=zh").json()
    assert body["source"] == "unavailable"
    assert body["stale"] is False
    assert body["items"] == []
    assert body["note"]


def test_trending_invalid_scope_and_day_are_rejected(client, fake_redis):
    bad_scope = client.get("/api/v1/discover/rankings/trending?scope=python")
    assert bad_scope.status_code == 422
    assert "code" in bad_scope.json()

    bad_day = client.get("/api/v1/discover/rankings/trending?day=not-a-date")
    assert bad_day.status_code == 422


def test_trending_links_explained_cards(client, fake_redis, trending_store_fake, monkeypatch):
    from src.services import card_service

    items = _fake_items(3)
    items[0]["full_name"] = "openai/plugins"
    items[0]["url"] = "https://github.com/openai/plugins"
    trending_store_fake["snapshot"] = _snapshot(_utc_today(), items)
    trending_store_fake["mapping"] = {"openai/plugins": "gh-1"}

    monkeypatch.setattr(
        card_service,
        "find_cards",
        lambda ids: {"gh-1": {"summary": "中文摘要", "id": "gh-1"}} if "gh-1" in ids else {},
    )

    body = client.get("/api/v1/discover/rankings/trending").json()
    matched = body["items"][0]
    assert matched["card_id"] == "gh-1"
    assert matched["has_explanation"] is True
    assert matched["summary_cn"] == "中文摘要"
    assert all(item["card_id"] is None for item in body["items"][1:])
    assert all(item["has_explanation"] is False for item in body["items"][1:])
