# Test Summary Audit - 全量摘要审计规则与修复辅助函数
"""锁住审计判据与截断逻辑，避免误报/漏报。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fix_summaries import _extract_page_excerpt  # noqa: E402
from src.modules.discovery.summary_audit import (  # noqa: E402
    ERROR_CODES,
    audit_card,
    audit_cards,
)
from src.modules.discovery.summary_spec import (  # noqa: E402
    find_placeholder_terms,
    looks_like_placeholder,
    safe_truncate_summary,
)


# ---------------------------------------------------------------- 占位措辞识别

def test_placeholder_detects_disclaimers():
    for text in (
        "Gunshot 是一款针对 Google Photos 的功能增强工具，具体增强点未在素材中说明。",
        "仓库描述为空，无可用技术信息。",
        "Skills 管理器，具体功能未在素材中说明。",
        "项目仅提供指向另一个仓库的链接，无法确定技术属性。",
        "就近期安全事件发布通报，但未披露细节。",
    ):
        assert looks_like_placeholder(text), text


def test_placeholder_does_not_flag_legit_sentences():
    # 正常问题描述里的「未提供 API」不是素材不足免责声明
    assert not looks_like_placeholder("多数 macOS 原生应用未提供API，难以被 AI Agent 操控。")
    assert not looks_like_placeholder("无需配置即可运行的静态站点生成器。")
    assert not looks_like_placeholder("一个高性能的 Rust 异步运行时。")
    assert find_placeholder_terms("未提供具体功能细节的插件。") == ["未提供具体功能细节"]


# ---------------------------------------------------------------- 安全截断

def test_safe_truncate_keeps_short_text_untouched():
    assert safe_truncate_summary("短摘要。", max_len=90) == "短摘要。"


def test_safe_truncate_ends_with_sentence_punctuation():
    text = "甲" * 120
    out = safe_truncate_summary(text, max_len=90)
    assert len(out) <= 90
    assert out.endswith("。")


def test_safe_truncate_does_not_break_english_word_or_language():
    # 模拟真实坏样例：长度到 88 时断在 Hyprland 中间
    text = (
        "Try-Omarchy-Windows 是一个 Go 编写的工具，用于在 Windows 系统上无缝运行 "
        "Omarchy Linux（基于 Arch Linux 与 Hyprland 的桌面环境），并支持更多选项与扩展配置。"
    )
    out = safe_truncate_summary(text, max_len=90)
    assert out.endswith("。")
    assert "Hyprl" not in out  # 不能断在英文词中间
    # 括号不能只开不闭
    assert out.count("（") == out.count("）")


# ---------------------------------------------------------------- 单卡审计

def _clean_card(**overrides):
    card = {
        "id": "gh-1",
        "type": "repo",
        "title": "acme/tool",
        "summary": "acme/tool 是一个用 Go 编写的本地优先命令行工具，支持把 Markdown 文档批量转换为静态网页并自动部署到任意对象存储。",
        "one_liner": "Go 编写的 Markdown 静态站构建工具",
        "problem": "解决手动导出与部署网页的重复劳动。",
        "highlights": ["批量转换", "自动部署"],
        "use_cases": ["个人博客发布"],
        "tech_stack": ["Go"],
        "category": "tools",
        "source_platform": "github",
        "source_url": "https://github.com/acme/tool",
    }
    card.update(overrides)
    return card


def test_audit_clean_card_has_no_issues():
    assert audit_card(_clean_card()) == []


def test_audit_flags_placeholder_truncated_and_short():
    card = _clean_card(
        summary="该项目功能细节未在素材中说明。",
        one_liner="信息不足",
    )
    codes = {i["code"] for i in audit_card(card)}
    assert "summary_placeholder" in codes
    assert "one_liner_placeholder" in codes
    assert "summary_too_short" in codes

    trunc = _clean_card(summary="Try-Omarchy-Windows 是一个 Go 工具，用于在 Windows 上运行 Omarchy Linux（基于 Arch 与 Hyprl")
    codes2 = {i["code"] for i in audit_card(trunc)}
    assert "summary_truncated" in codes2
    assert all(i["severity"] == "error" for i in audit_card(trunc) if i["code"] in ERROR_CODES)


def test_audit_flags_brief_and_missing_one_liner_as_warnings():
    card = _clean_card(summary="这是一个用 Go 编写的静态站点构建工具，支持自动部署。", one_liner="")
    issues = audit_card(card)
    by_code = {i["code"]: i for i in issues}
    assert by_code["summary_brief"]["severity"] == "warning"
    assert "one_liner_missing" in by_code
    assert not (set(by_code) & ERROR_CODES)


def test_audit_marks_duplicate_summaries():
    a = _clean_card(id="gh-1")
    b = _clean_card(id="gh-2", title="fork/tool")
    report = audit_cards([a, b])
    dup_rows = [r for r in report["cards"] if "summary_duplicate" in r["codes"]]
    assert len(dup_rows) == 2
    assert report["by_code"]["summary_duplicate"] == 2


def test_audit_report_totals_and_metrics():
    clean = _clean_card(id="gh-clean")
    bad = _clean_card(id="gh-bad", summary="仓库描述为空，无可用技术信息。", one_liner="")
    report = audit_cards([clean, bad])
    assert report["totals"]["cards"] == 2
    assert report["totals"]["cards_with_errors"] == 1
    assert report["totals"]["clean_cards"] == 1
    assert report["metrics"]["placeholder_cards"] == 1
    assert report["metrics"]["cjk_min"] >= 10


# ---------------------------------------------------------------- 文章正文抽取

def test_extract_page_excerpt_reads_meta_and_paragraphs():
    html = """
    <html><head>
      <meta name="description" content="A new multimodal model for agents.">
      <meta property="og:title" content="Introducing Muse Spark 1.1">
      <style>.hidden { display: none; }</style>
    </head><body>
      <script>var x = 1;</script>
      <p>Muse Spark 1.1 improves tool calling and computer use for agent tasks.</p>
      <p>It is available today in the developer API with lower latency.</p>
    </body></html>
    """
    excerpt = _extract_page_excerpt(html)
    assert "multimodal model" in excerpt
    assert "tool calling" in excerpt
    assert "var x" not in excerpt
