"""README 逐段翻译：增量复用（原文更新后按 src 精确匹配旧译文）与内容接口字段契约"""

from src.modules.discovery.readme_translate import plan_blocks
from translate_readmes import _reuse_missing_units


def test_reuse_matches_exact_src_and_keeps_new_translation():
    raw_old = "## Title\n\nHello world.\n"
    plan_old = plan_blocks(raw_old)
    old_units = [{"src": u.masked, "zh": f"中文-{u.id}"} for u in plan_old.units]

    raw_new = "## Title\n\nHello world.\n\nA new paragraph.\n"
    plan_new = plan_blocks(raw_new)
    assert len(plan_new.units) == len(plan_old.units) + 1

    # 新增段落已自带译文：只补缺，不覆盖调用方提供的译文
    new_id = plan_new.units[-1].id
    units_zh = {new_id: "一个新段落。"}
    reused = _reuse_missing_units(plan_new, units_zh, old_units)

    assert reused == len(plan_old.units)
    assert units_zh[new_id] == "一个新段落。"
    assert all(u.id in units_zh for u in plan_new.units)
    # 占位符编号一致时才复用：旧单元缺了链接占位符就匹配不上
    assert _reuse_missing_units(
        plan_blocks("See [docs](https://example.com).\n"),
        {},
        [{"src": "See docs.", "zh": "见文档。"}],
    ) == 0


def test_reuse_ignores_incomplete_old_entries():
    plan = plan_blocks("Hello world.\n")
    assert _reuse_missing_units(plan, {}, [{"src": "Hello world."}]) == 0
    assert _reuse_missing_units(plan, {}, [{"zh": "你好世界。"}]) == 0
    assert _reuse_missing_units(plan, {}, []) == 0
