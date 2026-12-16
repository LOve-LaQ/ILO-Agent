"""采集富化的可见性：`collection_batches.stats`。

【为什么这组测试非加不可】富化（补 README 原文快照）的失败被刻意设计成
**不影响采集**：`attach_readmes` 吞掉异常返回原列表，`collect_items` 只打一句
warning，批次状态照样是 `succeeded`。

代价是系统「知道发生了什么，却没有任何一处把它记下来」——「50 张卡片全抓到
README」和「一张都没抓到」在数据库里长得一模一样。README 缺失能藏半年，靠的
就是这个结构。

stats 就是把那个数字留下来。这里锁住四件事：
1. 失败率能算出来（target / filled 都落库）
2. 富化钩子整体抛异常时，分母仍在（否则失败率变成 0/0，看起来像没问题）
3. 内部标记不泄漏到溯源记录或知识库
4. 没做富化时不写 stats（空对象会被 UI 读成「做了但全成功」）
"""

import asyncio
from typing import Any, Dict, List

import pytest

from src.services import collection_service as cs


def _patch_side_effects(monkeypatch) -> dict:
    """把批次表 / 去重 / Redis 标记换成内存桩（同 test_qdrant_timeout 的做法）"""
    captured: dict = {}
    monkeypatch.setattr(cs, "start_batch", lambda *a, **kw: None)
    monkeypatch.setattr(cs, "finish_batch", lambda batch_id, **kw: captured.update(kw))
    monkeypatch.setattr(cs, "get_collected_ids", lambda ids: set())
    return captured


def _items(count: int = 2) -> List[Dict[str, Any]]:
    return [
        {
            "id": f"gh-{i}",
            "type": "repo",
            "title": f"t{i}",
            "source_url": f"https://github.com/acme/r{i}",
        }
        for i in range(count)
    ]


def _collect(monkeypatch, enrich, item_count: int = 2):
    """跑一次 collect_items，返回 (CollectResult, items, 落批次时的 kwargs)"""
    captured = _patch_side_effects(monkeypatch)
    items = _items(item_count)

    async def fetch():
        return items

    result = asyncio.run(
        cs.collect_items(
            kind="repo",
            fetch=fetch,
            store=None,
            summarize=False,
            persist=False,
            enrich=enrich,
        )
    )
    return result, items, captured


def _enrich_with(filled: int):
    """模拟 attach_readmes：全部打标记，前 filled 张挂上原文"""

    async def enrich(items):
        for index, item in enumerate(items):
            item["_readme_target"] = True
            if index < filled:
                item["raw_content"] = "# README"
        return items

    return enrich


def test_stats_record_target_and_filled(monkeypatch):
    """部分成功：3 张里 2 张拿到，失败率才算得出来"""
    result, _items_out, captured = _collect(monkeypatch, _enrich_with(2), item_count=3)

    assert result.stats == {"readme_target": 3, "readme_filled": 2}
    assert captured["stats"] == {"readme_target": 3, "readme_filled": 2}, (
        "stats 必须同时落进批次表，否则重启后前端只能看到 succeeded"
    )


def test_zero_filled_is_recorded_not_silently_dropped(monkeypatch):
    """全部失败：这正是「代理端口变了」的真正形状，绝不能记成 0/0 或干脆不写"""
    result, _items_out, captured = _collect(monkeypatch, _enrich_with(0), item_count=4)

    assert result.stats == {"readme_target": 4, "readme_filled": 0}
    assert captured["stats"]["readme_filled"] == 0


def test_enrich_raising_still_keeps_denominator(monkeypatch):
    """富化钩子整体抛异常（比如 import 失败 / client 构造失败）时必须留下分母

    没有分母就只剩 `filled=0`，而 0/0 在界面上既可能是「全失败」也可能是
    「本次没富化」，两种结论差着一个运维动作。
    """

    async def explode(items):
        for item in items:
            item["_readme_target"] = True
        raise RuntimeError("proxy unreachable")

    result, _items_out, captured = _collect(monkeypatch, explode, item_count=2)

    assert result.stats == {"readme_target": 2, "readme_filled": 0}
    assert captured["stats"]["readme_target"] == 2


def test_enrich_marker_does_not_leak(monkeypatch):
    """`_readme_target` 是内部标记，统计完必须 pop —— 它会跟着 item 一路走下去"""
    _result, items_out, _captured = _collect(monkeypatch, _enrich_with(1), item_count=2)

    for item in items_out:
        assert "_readme_target" not in item, "内部标记泄漏到了卡片对象上"


def test_no_enrich_means_no_stats(monkeypatch):
    """根本没传富化钩子时 stats 为 None，而不是 {} —— 两者在 UI 上要说不同的话"""
    result, _items_out, captured = _collect(monkeypatch, None)

    assert result.stats is None
    assert captured["stats"] is None
