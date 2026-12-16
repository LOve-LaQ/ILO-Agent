"""摘要 prompt 读取 README 摘录的回归测试。

背景：摘要此前只吃 GitHub 一行描述，描述为空时模型只能写「无描述、无法确定」。
现在采集链路先抓 README 再摘要，prompt 里附带清洗后的 README 摘录。
"""

from src.modules.discovery.summary_spec import (
    MAX_SUMMARY_README_CHARS,
    _readme_excerpt_for_summary,
    build_summary_prompt,
)


def test_excerpt_strips_badges_html_and_links():
    readme = """# GPT as Policy

[![Build](https://img.shields.io/badge/build-passing-green)](https://x)

We evaluate GPT 6 Astra as an embodied policy on ten RoboDojo tasks.
See [report](https://example.com/report) for details.
"""
    excerpt = _readme_excerpt_for_summary(readme)

    assert "GPT as Policy" in excerpt
    assert "embodied policy" in excerpt
    assert "https://img.shields.io" not in excerpt
    assert "https://example.com" not in excerpt
    assert "![" not in excerpt
    assert "<" not in excerpt


def test_excerpt_is_capped():
    assert len(_readme_excerpt_for_summary("a" * 5000)) == MAX_SUMMARY_README_CHARS


def test_prompt_includes_readme_excerpt_for_repo():
    prompt = build_summary_prompt(
        [
            {
                "title": "acme/demo",
                "summary": "",
                "language": "HTML",
                "core_concepts": [],
                "raw_content": "# Demo\n\nA browser agent for local tasks.",
            }
        ],
        kind="repo",
    )

    assert "README摘录: Demo A browser agent for local tasks." in prompt
    # 素材边界说明要明确允许用 README，且禁止「无描述」免责声明
    assert "README 摘录" in prompt
    assert "无描述" in prompt


def test_prompt_without_readme_stays_unchanged():
    prompt = build_summary_prompt(
        [{"title": "acme/demo", "summary": "demo tool", "language": "Go"}],
        kind="repo",
    )

    assert "README摘录" not in prompt
    assert "1. acme/demo | 描述: demo tool | 语言: Go | topics: " in prompt


def test_article_kind_does_not_inject_readme():
    prompt = build_summary_prompt(
        [{"title": "Some Article", "summary": "article body", "raw_content": "README"}],
        kind="article",
    )

    assert "README摘录" not in prompt
