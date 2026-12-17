# SummaryAudit - 全量卡片摘要质量审计（规则检查，不由模型打分）
"""对知识库里的**每一张**卡片跑规则审计，产出可机读指标与人工可读报告。

为什么要有这一层：
- 采集时的中文化闸门只保证「是中文」，拦不住「无描述、无法确定」这类
  素材不足免责声明、写到一半被截断、过短到几乎没有信息量的摘要；
- 抽检只能靠运气管一周后碰运气，问题卡片会持续混在推荐与搜索结果里；
- 修复脚本需要同一套判据来决定「修完是否合格」，所以判据只在这里维护一份。

严重级别：
- error：必须修复。占位/免责声明、非中文、空摘要、过短（<15 汉字）、截断。
- warning：建议补充。偏短（15~24 汉字）、缺 one_liner / one_liner 超长、
  亮点超长、整段摘要重复（多为同源刷榜仓库，重写也只会得到相同文案）。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from src.modules.discovery.summary_spec import (
    find_placeholder_terms,
    is_chinese_text,
)

CJK_RE = re.compile(r"[\u4e00-\u9fff]")
ASCII_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9.+#/-]*")
_OPEN_TO_CLOSE = {"（": "）", "(": ")", "「": "」", "“": "”", "《": "》", "【": "】"}

# 「信息量」= 汉字数 + 英文技术词数（封顶 6）。技术摘要天然夹带
# Kubernetes / NVIDIA / TypeScript 等词，只看汉字数会把「13 个汉字 + 9 个英文术语」
# 这种信息完整的摘要误判为过短。
INFO_UNITS_MIN = 15
INFO_UNITS_BRIEF = 25
# 摘要规范写 40~90 字，超 100 几乎一定是模型没听约束
MAX_SUMMARY_LEN = 100
# 以下为展示溢出的告警阈值（对齐中文宽度并容忍英文术语）
MAX_ONE_LINER_LEN = 60
MAX_HIGHLIGHT_LEN = 32
MAX_USE_CASE_LEN = 36

ERROR_CODES = frozenset(
    {
        "summary_missing",
        "summary_not_chinese",
        "summary_placeholder",
        "summary_too_short",
        "summary_truncated",
        "one_liner_not_chinese",
        "one_liner_placeholder",
        "problem_placeholder",
        "highlights_placeholder",
        "use_cases_placeholder",
    }
)
WARNING_CODES = frozenset(
    {
        "summary_brief",
        "summary_too_long",
        "summary_duplicate",
        "summary_same_as_title",
        "one_liner_missing",
        "one_liner_too_long",
        "highlights_too_long",
        "use_case_too_long",
    }
)
# 修复脚本默认处理 error + 可补充的 warning（重复摘要重写无用，排除）
FIXABLE_CODES = (
    ERROR_CODES
    | {
        "summary_brief",
        "summary_too_long",
        "summary_same_as_title",
        "one_liner_missing",
        "one_liner_too_long",
        "highlights_too_long",
        "use_case_too_long",
    }
)


def _cjk_count(text: Optional[str]) -> int:
    return len(CJK_RE.findall(text or ""))


def _info_units(text: Optional[str]) -> int:
    """衡量摘要实际信息量：汉字 + 英文技术词（封顶 6）"""
    raw = text or ""
    return _cjk_count(raw) + min(len(ASCII_WORD_RE.findall(raw)), 6)


def _is_balanced(text: str) -> bool:
    stack: list[str] = []
    for ch in text:
        if ch in _OPEN_TO_CLOSE:
            stack.append(ch)
        elif ch in _OPEN_TO_CLOSE.values():
            if stack and _OPEN_TO_CLOSE[stack[-1]] == ch:
                stack.pop()
    return not stack


def _issue(
    card: dict,
    code: str,
    field: str,
    detail: str,
    *,
    severity: Optional[str] = None,
    item_id: Optional[str] = None,
) -> dict:
    if severity is None:
        severity = "error" if code in ERROR_CODES else "warning"
    return {
        "item_id": item_id or str(card.get("id") or ""),
        "title": card.get("title") or "",
        "type": card.get("type") or "",
        "source_platform": card.get("source_platform") or "",
        "url": card.get("source_url") or card.get("link") or "",
        "code": code,
        "severity": severity,
        "field": field,
        "detail": detail,
        "summary": card.get("summary") or "",
    }


def audit_card(
    card: dict,
    *,
    has_raw_content: bool = False,
    duplicate_summary_count: int = 1,
    item_id: Optional[str] = None,
) -> list[dict]:
    """审计单张卡片，返回问题列表（空列表 = 完全合格）"""
    issues: list[dict] = []
    summary = (card.get("summary") or "").strip()
    title = (card.get("title") or "").strip()
    one_liner = (card.get("one_liner") or "").strip()
    problem = (card.get("problem") or "").strip()
    highlights = [str(x).strip() for x in (card.get("highlights") or []) if str(x).strip()]
    use_cases = [str(x).strip() for x in (card.get("use_cases") or []) if str(x).strip()]

    def add(code: str, field: str, detail: str) -> None:
        issues.append(_issue(card, code, field, detail, item_id=item_id))

    # ---- 主摘要 ----
    if not summary:
        add("summary_missing", "summary", "summary 为空")
    else:
        if not is_chinese_text(summary):
            add("summary_not_chinese", "summary", f"汉字不足或非中文: {summary[:60]!r}")
        cjk = _cjk_count(summary)
        units = _info_units(summary)
        if units < INFO_UNITS_MIN:
            add(
                "summary_too_short",
                "summary",
                f"信息量仅 {units}（{cjk} 汉字，< {INFO_UNITS_MIN}）: {summary[:60]}",
            )
        elif units < INFO_UNITS_BRIEF:
            add("summary_brief", "summary", f"信息量 {units}（{cjk} 汉字，建议 {INFO_UNITS_BRIEF}+）")
        if len(summary) > MAX_SUMMARY_LEN:
            add("summary_too_long", "summary", f"总长 {len(summary)} 字符（> {MAX_SUMMARY_LEN}）")
        terms = find_placeholder_terms(summary)
        if terms:
            add("summary_placeholder", "summary", f"命中占位/免责措辞: {', '.join(sorted(set(terms)))}")
        elif summary in {title, one_liner}:
            add("summary_same_as_title", "summary", "摘要与标题/一句话定位完全相同")
        # 截断：不以句末标点收尾、括号未闭合、或带省略号
        if summary.endswith(("...", "…")):
            add("summary_truncated", "summary", "摘要以省略号结尾")
        elif summary[-1] not in "。！？!?)）":
            add("summary_truncated", "summary", f"摘要未以句末标点结尾，尾部: {summary[-18:]!r}")
        elif not _is_balanced(summary):
            add("summary_truncated", "summary", "摘要括号未闭合")
        if duplicate_summary_count > 1:
            add(
                "summary_duplicate",
                "summary",
                f"相同摘要共 {duplicate_summary_count} 张卡片（同源重复仓库）",
            )

    # ---- one_liner ----
    if not one_liner:
        add("one_liner_missing", "one_liner", "one_liner 为空")
    else:
        if not is_chinese_text(one_liner, min_cjk=4):
            add("one_liner_not_chinese", "one_liner", f"非中文: {one_liner[:50]!r}")
        terms = find_placeholder_terms(one_liner)
        if terms:
            add("one_liner_placeholder", "one_liner", f"命中占位措辞: {', '.join(sorted(set(terms)))}")
        if len(one_liner) > MAX_ONE_LINER_LEN:
            add("one_liner_too_long", "one_liner", f"长度 {len(one_liner)}（> {MAX_ONE_LINER_LEN}）")

    # ---- problem（可为空，写出来就不能是占位） ----
    if problem:
        terms = find_placeholder_terms(problem)
        if terms:
            add("problem_placeholder", "problem", f"命中占位措辞: {', '.join(sorted(set(terms)))}")

    # ---- highlights / use_cases ----
    hl_terms = find_placeholder_terms(" ".join(highlights))
    if hl_terms:
        add("highlights_placeholder", "highlights", f"命中占位措辞: {', '.join(sorted(set(hl_terms)))}")
    for h in highlights:
        if len(h) > MAX_HIGHLIGHT_LEN:
            add("highlights_too_long", "highlights", f"亮点过长（{len(h)}）: {h[:30]}")

    uc_terms = find_placeholder_terms(" ".join(use_cases))
    if uc_terms:
        add("use_cases_placeholder", "use_cases", f"命中占位措辞: {', '.join(sorted(set(uc_terms)))}")
    for u in use_cases:
        if len(u) > MAX_USE_CASE_LEN:
            add("use_case_too_long", "use_cases", f"场景过长（{len(u)}）: {u[:30]}")

    return issues


def _percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return float(ordered[idx])


def audit_cards(
    cards: Iterable[dict],
    *,
    raw_content_map: Optional[dict[str, bool]] = None,
) -> dict[str, Any]:
    """对全部卡片执行审计，返回可直接 JSON 序列化的报告"""
    raw_content_map = raw_content_map or {}
    cards = list(cards)

    summary_counts = Counter((c.get("summary") or "").strip() for c in cards if (c.get("summary") or "").strip())

    issues: list[dict] = []
    card_rows: list[dict] = []
    for card in cards:
        item_id = str(card.get("id") or "")
        card_issues = audit_card(
            card,
            has_raw_content=raw_content_map.get(item_id, False),
            duplicate_summary_count=summary_counts.get((card.get("summary") or "").strip(), 1),
            item_id=item_id,
        )
        issues.extend(card_issues)
        codes = sorted({i["code"] for i in card_issues})
        card_rows.append(
            {
                "item_id": item_id,
                "title": card.get("title") or "",
                "type": card.get("type") or "",
                "source_platform": card.get("source_platform") or "",
                "url": card.get("source_url") or card.get("link") or "",
                "codes": codes,
                "errors": [c for c in codes if c in ERROR_CODES],
                "warnings": [c for c in codes if c in WARNING_CODES],
                "fixable": any(c in FIXABLE_CODES for c in codes),
                "has_raw_content": bool(raw_content_map.get(item_id)),
            }
        )

    error_rows = [r for r in card_rows if r["errors"]]
    warn_rows = [r for r in card_rows if r["warnings"]]
    clean_rows = [r for r in card_rows if not r["codes"]]
    by_code = Counter(i["code"] for i in issues)
    by_severity = Counter(i["severity"] for i in issues)

    cjk_lengths = [_cjk_count(c.get("summary")) for c in cards]
    total = len(cards)
    summary_ok = total - sum(1 for r in card_rows if "summary_missing" in r["errors"]
                             or "summary_not_chinese" in r["errors"]
                             or "summary_placeholder" in r["errors"]
                             or "summary_too_short" in r["errors"]
                             or "summary_truncated" in r["errors"])

    type_counts = Counter(c.get("type") or "unknown" for c in cards)
    source_counts = Counter(c.get("source_platform") or "unknown" for c in cards)

    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generated_by": "src.modules.discovery.summary_audit",
        "thresholds": {
            "info_units_min": INFO_UNITS_MIN,
            "info_units_brief": INFO_UNITS_BRIEF,
            "max_summary_len": MAX_SUMMARY_LEN,
            "max_one_liner_len": MAX_ONE_LINER_LEN,
            "max_highlight_len": MAX_HIGHLIGHT_LEN,
        },
        "totals": {
            "cards": total,
            "repos": type_counts.get("repo", 0),
            "articles": type_counts.get("article", 0),
            "issues": len(issues),
            "errors": by_severity.get("error", 0),
            "warnings": by_severity.get("warning", 0),
            "cards_with_errors": len(error_rows),
            "cards_with_warnings": len(warn_rows),
            "clean_cards": len(clean_rows),
            "fixable_cards": sum(1 for r in card_rows if r["fixable"]),
        },
        "metrics": {
            "summary_ok_rate": round(summary_ok / total, 4) if total else 0,
            "placeholder_cards": by_code.get("summary_placeholder", 0),
            "placeholder_rate": round(by_code.get("summary_placeholder", 0) / total, 4) if total else 0,
            "tooshort_cards": by_code.get("summary_too_short", 0),
            "brief_cards": by_code.get("summary_brief", 0),
            "truncated_cards": by_code.get("summary_truncated", 0),
            "duplicate_summaries": by_code.get("summary_duplicate", 0),
            "cjk_avg": round(sum(cjk_lengths) / total, 1) if total else 0,
            "cjk_p50": _percentile(cjk_lengths, 0.5),
            "cjk_p90": _percentile(cjk_lengths, 0.9),
            "cjk_min": min(cjk_lengths) if cjk_lengths else 0,
            "cjk_max": max(cjk_lengths) if cjk_lengths else 0,
            "raw_content_coverage_repo": round(
                sum(1 for r in card_rows if r["type"] == "repo" and r["has_raw_content"])
                / max(1, sum(1 for r in card_rows if r["type"] == "repo")),
                4,
            ),
        },
        "by_code": dict(by_code),
        "by_severity": dict(by_severity),
        "by_type": dict(type_counts),
        "by_source": dict(source_counts),
        "issues": issues,
        "cards": card_rows,
    }
    return report


def render_markdown(report: dict[str, Any], *, max_examples: int = 200) -> str:
    """把审计报告渲染成人工可读的 Markdown"""
    t = report["totals"]
    m = report["metrics"]
    lines = [
        "# 摘要质量审计报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 卡片总数：{t['cards']}（仓库 {t['repos']} / 文章 {t['articles']}）",
        f"- 完全合格：{t['clean_cards']} 张",
        f"- 含 error：{t['cards_with_errors']} 张（{t['errors']} 条）",
        f"- 含 warning：{t['cards_with_warnings']} 张（{t['warnings']} 条）",
        "",
        "## 关键指标",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 摘要合格率 | {m['summary_ok_rate'] * 100:.1f}% |",
        f"| 占位/免责声明卡片 | {m['placeholder_cards']}（{m['placeholder_rate'] * 100:.1f}%） |",
        f"| 摘要过短（信息量 < {report['thresholds']['info_units_min']}） | {m['tooshort_cards']} |",
        f"| 摘要偏短（信息量 < {report['thresholds']['info_units_brief']}） | {m['brief_cards']} |",
        f"| 摘要截断 | {m['truncated_cards']} |",
        f"| 整段摘要重复 | {m['duplicate_summaries']} |",
        f"| 汉字数 平均 / P50 / P90 / 最小 / 最大 | {m['cjk_avg']} / {m['cjk_p50']} / {m['cjk_p90']} / {m['cjk_min']} / {m['cjk_max']} |",
        f"| 仓库 README 快照覆盖率 | {m['raw_content_coverage_repo'] * 100:.1f}% |",
        "",
        "## 问题分布",
        "",
        "| 代码 | 数量 | 级别 | 说明 |",
        "|---|---|---|---|",
    ]
    descriptions = {
        "summary_missing": "summary 为空",
        "summary_not_chinese": "摘要非中文",
        "summary_placeholder": "占位/免责声明措辞",
        "summary_too_short": f"摘要信息量 < {INFO_UNITS_MIN}",
        "summary_truncated": "摘要截断/未闭合",
        "summary_brief": f"摘要信息量 < {INFO_UNITS_BRIEF}（建议补充）",
        "summary_too_long": f"摘要总长 > {MAX_SUMMARY_LEN}",
        "summary_duplicate": "同源重复摘要",
        "summary_same_as_title": "摘要与标题相同",
        "one_liner_missing": "缺少 one_liner",
        "one_liner_not_chinese": "one_liner 非中文",
        "one_liner_placeholder": "one_liner 占位措辞",
        "one_liner_too_long": f"one_liner > {MAX_ONE_LINER_LEN} 字",
        "problem_placeholder": "problem 占位措辞",
        "highlights_placeholder": "highlights 占位措辞",
        "highlights_too_long": f"亮点 > {MAX_HIGHLIGHT_LEN} 字",
        "use_cases_placeholder": "use_cases 占位措辞",
        "use_case_too_long": f"场景 > {MAX_USE_CASE_LEN} 字",
    }
    for code, count in sorted(report["by_code"].items(), key=lambda kv: (-kv[1], kv[0])):
        sev = "error" if code in ERROR_CODES else "warning"
        lines.append(f"| `{code}` | {count} | {sev} | {descriptions.get(code, '')} |")

    errors = [i for i in report["issues"] if i["severity"] == "error"]
    if errors:
        lines += ["", "## 问题卡片明细（error）", ""]
        grouped: dict[str, list[dict]] = defaultdict(list)
        seen: set[tuple[str, str]] = set()
        for i in errors:
            key = (i["item_id"], i["code"])
            if key in seen:
                continue
            seen.add(key)
            grouped[i["code"]].append(i)
        for code in sorted(grouped, key=lambda c: -len(grouped[c])):
            rows = grouped[code]
            lines.append(f"### {code}（{len(rows)} 张）")
            lines.append("")
            for row in rows[:max_examples]:
                detail = row["detail"].replace("\n", " ")
                lines.append(
                    f"- `{row['item_id']}` {row['title'][:48]} — {detail}"
                    + (f"（{row['url']}）" if row["url"] else "")
                )
            if len(rows) > max_examples:
                lines.append(f"- …… 其余 {len(rows) - max_examples} 张见 JSON 报告")
            lines.append("")
    return "\n".join(lines) + "\n"
