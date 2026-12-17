# README 逐段中文翻译 —— 切分 / 占位保护 / 重建 / 校验
"""把一篇英文 README 拆成「可翻译单元」，翻译完再按原结构拼回中文 Markdown。

【为什么是「切块 + 占位符」而不是整篇丢给模型】
1. 代码块、徽章、图片、URL、行内代码**不能翻**，一旦被模型改写（哪怕只改坏一个
   `](url)`），重建出来的 Markdown 就断链甚至变成 XSS 面。这里先把它们换成
   `⟨n⟩` 占位符，模型只看到自然语言，还原时按编号原样填回；
2. 整篇翻译一旦某段出错就得重来，按块翻译能精确定位问题段、也方便复跑；
3. 解析与重建都是**纯函数**：同一份原文 + 同一份译文 → 同一份结果，导入脚本才能
   做幂等校验（item_id + source_fingerprint）。

【覆盖范围：主体 + 标题结构】
- 正文按原文字符预算（默认 6000，去占位符后的可见字符）累计，超预算即停；
- 遇到附录类标题（License / Contributing / Contributors / Citation / Changelog /
  Sponsor / Code of Conduct / Credits / Acknowledgements）直接停，**附录不翻**；
- 停止点记在 plan.stopped_at（'budget' | 'appendix' | None）和 appendix_skipped，
  落库时写入 meta，事后能回答「这篇译文覆盖到哪、为什么停」。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# 默认正文字符预算（去占位符后的原文可见字符；20 字以内的小段不会因预算被单独截断）
DEFAULT_BUDGET = 6000

# 占位符：⟨n⟩（U+27E8 / U+27E9），在 Markdown 里不会与语法冲突，模型也不容易改坏
PLACEHOLDER_RE = re.compile(r"⟨(\d+)⟩")
_PLACEHOLDER_FULL_RE = re.compile(r"^⟨\d+⟩$")

FENCE_RE = re.compile(r"^\s{0,3}(```+|~~~+)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$")

# 附录类章节标题（命中即停止翻译，其后全部跳过）
APPENDIX_RE = re.compile(
    r"^(?:license|licence|licensing|contributing|contributors?|contribution|"
    r"how to contribute|acknowledg(?:e)?ments?|citation|citing|how to cite|"
    r"changelog|change ?log|release history|release notes|star history|stars? history|"
    r"sponsors?|sponsorship|code of conduct|credits)\b",
    re.I,
)

# 用于判断「这篇 README 本来就是中文」的阈值：正文（去掉代码/标签/URL）里
# 汉字占字母类字符的比例超过它就不再翻译。
# 除了 154 篇 meta.lang=zh 的纯中文 README，还有一批「中英双语」文档（如
# XiaoDuoYa/codex-with-chatgpt：中文导语 + README.zh-CN.md 链接 + 英文长文），
# 它们的中文占比只有 5%~15%，按 0.15 会漏过去、翻完变成中英双语各一份；
# 实测全库落在 0.05~0.15 的只有 5 篇，统一按「原本有中文」跳过。
CHINESE_RATIO_THRESHOLD = 0.05


# ==================== 中文检测与指纹 ====================


def _prose_for_language_detection(text: str) -> str:
    """去掉代码块 / 行内代码 / 标签 / URL / 徽章后的正文，用于判断语种"""
    s = re.sub(r"```.*?```", " ", text or "", flags=re.S)
    s = re.sub(r"~~~.*?~~~", " ", s, flags=re.S)
    s = re.sub(r"`[^`\n]*`", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"https?://\S+", " ", s)
    return s


def chinese_ratio(text: str) -> float:
    """正文里汉字占「字母类字符」的比例（0~1）；用于识别原本就是中文的 README"""
    prose = _prose_for_language_detection(text)
    cjk = sum(1 for ch in prose if "\u4e00" <= ch <= "\u9fff")
    letters = sum(1 for ch in prose if ch.isalpha())
    return cjk / max(letters, 1)


def is_chinese_readme(meta_lang: Optional[str], content: str) -> bool:
    """是否「原本就有中文」：meta 标了 zh，或正文中文占比超过阈值（未标 lang 的存量卡片）"""
    if (meta_lang or "").lower() == "zh":
        return True
    return chinese_ratio(content or "") > CHINESE_RATIO_THRESHOLD


def content_fingerprint(meta: Optional[Dict[str, Any]], content: str) -> str:
    """原文指纹：绑定「译文译的是哪一版原文」。与 collection_service._content_fingerprint 同口径。"""
    sha = (meta or {}).get("sha")
    if sha:
        return str(sha)
    return hashlib.md5((content or "").encode("utf-8")).hexdigest()


# ==================== 占位符保护 / 还原 ====================


def mask_text(text: str) -> Tuple[str, List[str]]:
    """把不可翻译的片段替换成 ⟨n⟩ 占位符，返回 (masked, placeholders)。

    顺序很重要：先整体（徽章/图片/行内代码/引用式链接）→ 再链接（只保护 URL）
    → 再 HTML 标签 → 最后裸 URL。行内代码里出现的 `[x](y)` 会被先保护掉，
    不会再被链接正则二次拆开。
    """
    holders: List[str] = []

    def add(s: str) -> str:
        holders.append(s)
        return f"⟨{len(holders) - 1}⟩"

    s = text
    # 1) 带链接的徽章 [![alt](img)](url) —— 必须先于普通图片
    s = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", lambda m: add(m.group(0)), s)
    # 2) 图片 ![alt](url)
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", lambda m: add(m.group(0)), s)
    # 3) 行内代码 `code` / ``code``
    s = re.sub(r"(`+)(.+?)\1", lambda m: add(m.group(0)), s)
    # 4) 引用式链接 [text][ref]
    s = re.sub(r"\[([^\]]+)\]\[([^\]]+)\]", lambda m: add(m.group(0)), s)
    # 5) 行内链接 [label](url "title")：只把 URL 换成占位符，label 仍可翻译
    def _link(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        if _PLACEHOLDER_FULL_RE.match(url):
            return m.group(0)
        return f"[{label}]({add(url)})"

    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", _link, s)
    # 6) HTML 标签（含 <https://...> 自动链接）
    s = re.sub(r"<[^>]+>", lambda m: add(m.group(0)), s)
    # 7) 裸 URL
    s = re.sub(r"https?://[^\s<>\)\]\"']+", lambda m: add(m.group(0)), s)
    return s, holders


def restore_text(text: str, placeholders: List[str]) -> str:
    """把 ⟨n⟩ 还原成原文片段（迭代数次，兼容占位符内嵌套占位符）"""
    s = text
    for _ in range(4):
        new = PLACEHOLDER_RE.sub(
            lambda m: placeholders[int(m.group(1))]
            if 0 <= int(m.group(1)) < len(placeholders)
            else m.group(0),
            s,
        )
        if new == s:
            break
        s = new
    return s


def visible_len(masked: str) -> int:
    """去掉占位符与多余空白后的可见字符数（预算按它累计）"""
    s = PLACEHOLDER_RE.sub("", masked)
    s = re.sub(r"\s+", " ", s).strip()
    return len(s)


def has_letters(masked: str) -> bool:
    """去掉占位符后是否还有自然语言字母（纯数字/符号/链接的块不需要翻译）"""
    return bool(re.search(r"[A-Za-z]", PLACEHOLDER_RE.sub("", masked)))


# ==================== Markdown 块切分 ====================


def _split_table_row(row: str) -> List[str]:
    s = row.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def parse_blocks(raw: str) -> List[Dict[str, Any]]:
    """按行把 Markdown 切成块（块级结构：代码/HTML/标题/列表/引用/表格/段落/分隔线/空行）

    块类型：
    - 原样保留：blank / hr / code / html
    - 可翻译：heading / para / list / quote / table（单元格级）
    """
    lines = (raw or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: List[Dict[str, Any]] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]

        if line.strip() == "":
            blocks.append({"kind": "blank", "raw": line})
            i += 1
            continue

        # 围栏代码块（``` / ~~~）：整体原样保留
        m = FENCE_RE.match(line)
        if m:
            fence = m.group(1)
            start = i
            i += 1
            while i < n and not lines[i].strip().startswith(fence[:3]):
                i += 1
            if i < n:
                i += 1
            blocks.append({"kind": "code", "raw": "\n".join(lines[start:i])})
            continue

        # HTML 块（从行首 < 开始到空行）：徽章 / logo / 居中标题等，整体原样保留
        if line.lstrip().startswith("<"):
            start = i
            i += 1
            while i < n and lines[i].strip() != "":
                i += 1
            blocks.append({"kind": "html", "raw": "\n".join(lines[start:i])})
            continue

        m = HEADING_RE.match(line)
        if m:
            blocks.append(
                {"kind": "heading", "level": len(m.group(1)), "text": m.group(2), "raw": line}
            )
            i += 1
            continue

        if HR_RE.match(line):
            blocks.append({"kind": "hr", "raw": line})
            i += 1
            continue

        # 表格：当前行含 | 且下一行是分隔行（|---|）
        if "|" in line and i + 1 < n and "|" in lines[i + 1] and TABLE_SEP_RE.match(lines[i + 1]):
            start = i
            rows = [line]
            i += 1
            rows.append(lines[i])
            i += 1
            while i < n and lines[i].strip() != "" and "|" in lines[i]:
                rows.append(lines[i])
                i += 1
            blocks.append({"kind": "table", "rows": rows})
            continue

        # 引用块：逐行处理（多行引用拆成多行单元，结构更稳）
        m = QUOTE_RE.match(line)
        if m:
            blocks.append({"kind": "quote", "prefix": "> ", "text": m.group(1).strip(), "raw": line})
            i += 1
            continue

        # 列表项
        m = LIST_RE.match(line)
        if m:
            indent, marker, rest = m.groups()
            prefix = f"{indent}{marker} "
            parts = [rest.strip()]
            start = i
            i += 1
            while i < n:
                nxt = lines[i]
                if nxt.strip() == "":
                    break
                if (
                    LIST_RE.match(nxt)
                    or HEADING_RE.match(nxt)
                    or QUOTE_RE.match(nxt)
                    or FENCE_RE.match(nxt)
                    or HR_RE.match(nxt)
                    or nxt.lstrip().startswith("<")
                ):
                    break
                if nxt.startswith(" ") or nxt.startswith("\t"):
                    parts.append(nxt.strip())
                    i += 1
                else:
                    break
            blocks.append(
                {
                    "kind": "list",
                    "prefix": prefix,
                    "text": " ".join(parts),
                    "raw": "\n".join(lines[start:i]),
                }
            )
            continue

        # 普通段落：合并连续行，直到空行或新块开始
        start = i
        parts = [line.strip()]
        i += 1
        while i < n:
            nxt = lines[i]
            if nxt.strip() == "":
                break
            if (
                HEADING_RE.match(nxt)
                or QUOTE_RE.match(nxt)
                or FENCE_RE.match(nxt)
                or LIST_RE.match(nxt)
                or HR_RE.match(nxt)
                or nxt.lstrip().startswith("<")
            ):
                break
            if "|" in nxt and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1]):
                break
            parts.append(nxt.strip())
            i += 1
        blocks.append({"kind": "para", "text": " ".join(parts), "raw": "\n".join(lines[start:i])})
    return blocks


# ==================== 规划（决定翻哪些、在哪停） ====================


@dataclass
class Unit:
    id: str
    kind: str  # heading | para | list | quote | table_cell
    prefix: str
    masked: str
    placeholders: List[str] = field(default_factory=list)
    level: int = 0
    chars: int = 0


@dataclass
class Plan:
    units: List[Unit] = field(default_factory=list)
    slots: List[Dict[str, Any]] = field(default_factory=list)
    stopped_at: Optional[str] = None  # budget | appendix | None（翻完）
    appendix_skipped: List[str] = field(default_factory=list)
    translated_source_chars: int = 0
    budget: int = DEFAULT_BUDGET

    def as_units_payload(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": u.id,
                "kind": u.kind,
                "level": u.level,
                "prefix": u.prefix,
                "src": u.masked,
            }
            for u in self.units
        ]


def _appendix_title(text: str) -> bool:
    # 去掉标题里的 emoji / 标点 / 强调符号后做前缀匹配
    cleaned = re.sub(r"^[\W_]+", "", text or "").strip().lower()
    return bool(APPENDIX_RE.match(cleaned))


def plan_blocks(raw: str, budget: int = DEFAULT_BUDGET) -> Plan:
    """扫描块列表，产出翻译单元与重建槽位（纯函数，导入端会用同样的输入复算）"""
    blocks = parse_blocks(raw)
    plan = Plan(budget=budget)
    used = 0

    def add_unit(kind: str, prefix: str, text: str, level: int = 0) -> Tuple[str, int]:
        nonlocal used
        masked, holders = mask_text(text)
        vis = visible_len(masked)
        uid = f"u{len(plan.units)}"
        plan.units.append(
            Unit(
                id=uid,
                kind=kind,
                prefix=prefix,
                masked=masked,
                placeholders=holders,
                level=level,
                chars=vis,
            )
        )
        used += vis
        return uid, vis

    for blk in blocks:
        if plan.stopped_at:
            break
        kind = blk["kind"]

        if kind in ("blank", "hr", "code", "html"):
            plan.slots.append({"kind": "verbatim", "raw": blk["raw"]})
            continue

        if kind == "heading":
            if _appendix_title(blk["text"]):
                plan.appendix_skipped.append(blk["text"].strip())
                plan.stopped_at = "appendix"
                break
            masked, holders = mask_text(blk["text"])
            vis = visible_len(masked)
            if not has_letters(masked):
                plan.slots.append({"kind": "verbatim", "raw": blk["raw"]})
                continue
            if used > 0 and used + vis > budget:
                plan.stopped_at = "budget"
                break
            uid, _ = add_unit("heading", "#" * blk["level"] + " ", blk["text"], blk["level"])
            plan.slots.append({"kind": "unit", "id": uid})
            continue

        if kind == "table":
            rows = blk["rows"]
            # 先扫描出所有待译单元格并估算字符，超预算则整表停（不拆半张表）
            est = 0
            row_plans: List[List[Tuple[str, Any]]] = []
            for ri, row in enumerate(rows):
                if ri == 1:  # 分隔行 |---|---|
                    row_plans.append([("raw", row)])
                    continue
                cells: List[Tuple[str, Any]] = []
                for cell in _split_table_row(row):
                    masked, _ = mask_text(cell)
                    if has_letters(masked):
                        est += visible_len(masked)
                        cells.append(("unit", cell))
                    else:
                        cells.append(("raw", cell))
                row_plans.append(cells)
            if est == 0:
                plan.slots.append({"kind": "verbatim", "raw": "\n".join(rows)})
                continue
            if used > 0 and used + est > budget:
                plan.stopped_at = "budget"
                break
            for cells in row_plans:
                out_cells: List[Dict[str, str]] = []
                for ckind, cval in cells:
                    if ckind == "raw":
                        out_cells.append({"raw": cval})
                    else:
                        uid, _ = add_unit("table_cell", "", cval)
                        out_cells.append({"unit": uid})
                plan.slots.append({"kind": "table_row", "cells": out_cells})
            continue

        # para / list / quote：单文本块
        text = blk.get("text", "")
        prefix = blk.get("prefix", "")
        # GitHub 提示块标识 > [!NOTE] 不翻译
        if kind == "quote" and ALERT_RE.match(text.strip()):
            plan.slots.append({"kind": "verbatim", "raw": blk["raw"]})
            continue
        masked, holders = mask_text(text)
        vis = visible_len(masked)
        if not has_letters(masked):
            plan.slots.append({"kind": "verbatim", "raw": blk["raw"]})
            continue
        if used > 0 and used + vis > budget:
            plan.stopped_at = "budget"
            break
        uid, _ = add_unit(kind if kind in ("para", "list", "quote") else "para", prefix, text)
        plan.slots.append({"kind": "unit", "id": uid})

    plan.translated_source_chars = used
    return plan


# ==================== 重建 ====================


def rebuild_markdown(plan: Plan, translations: Dict[str, str]) -> str:
    """按原槽位结构，用译文替换可译单元，原样拼回中文 Markdown"""
    by_id = {u.id: u for u in plan.units}
    lines: List[str] = []
    for slot in plan.slots:
        sk = slot["kind"]
        if sk == "verbatim":
            lines.append(slot["raw"])
        elif sk == "unit":
            u = by_id[slot["id"]]
            zh = restore_text(translations[slot["id"]], u.placeholders)
            lines.append(u.prefix + zh)
        elif sk == "table_row":
            cells: List[str] = []
            for c in slot["cells"]:
                if "raw" in c:
                    cells.append(c["raw"])
                else:
                    u = by_id[c["unit"]]
                    zh = restore_text(translations[c["unit"]], u.placeholders)
                    cells.append(zh)
            lines.append("| " + " | ".join(cells) + " |")
    out = "\n".join(lines).strip("\n")
    return out + "\n"


# ==================== 校验 ====================


def _word_count(text: str) -> int:
    """英文词计数：标识符里的数字不能把词拆碎（如 `laya-mlx`、`aac6fef` 各算 1 个词）"""
    return len(re.findall(r"[A-Za-z][A-Za-z0-9'\-]*", text))


def validate_unit(unit: Unit, zh: Any) -> Tuple[List[str], List[str], Optional[str]]:
    """校验单个单元的译文，返回 (errors, warnings, normalized_zh)"""
    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(zh, str) or not zh.strip():
        return ["译文为空或不是字符串"], warnings, None
    # 单元必须是单行（模型偶尔带换行，压成空格；占位符内代码在还原时不受影响）
    norm = re.sub(r"\s+", " ", zh).strip()

    # 1) 占位符必须一一对应（少一个 = 丢链接/丢代码，多一个 = 凭空编造）
    src_ph = sorted(re.findall(r"⟨(\d+)⟩", unit.masked))
    zh_ph = sorted(re.findall(r"⟨(\d+)⟩", norm))
    if src_ph != zh_ph:
        errors.append(f"占位符不一致: 原文 {len(src_ph)} 个, 译文 {len(zh_ph)} 个")

    # 2) 是否真的翻了：原文 >= 3 个英文词而译文一个汉字都没有 → 判未翻译
    #    （例外：命令/代码行如 `sudo xattr -cr /Applications/AirCard.app`，7 词以内且
    #    译文与原文逐字一致时允许原样保留）
    src_words = _word_count(PLACEHOLDER_RE.sub("", unit.masked))
    zh_cjk = len(re.findall(r"[\u4e00-\u9fff]", PLACEHOLDER_RE.sub("", norm)))
    unchanged = norm.strip() == unit.masked.strip()
    if src_words >= 3 and zh_cjk == 0 and not (unchanged and src_words <= 7):
        errors.append("译文不含中文（疑似未翻译）")

    # 3) 长度比例（中文一般比英文短，字符数 0.15~2.5 算合理）
    zh_vis = visible_len(norm)
    if unit.chars >= 30:
        ratio = zh_vis / max(unit.chars, 1)
        if ratio < 0.12:
            errors.append(f"译文过短: {zh_vis}/{unit.chars} 字符（{ratio:.2f}）")
        elif ratio > 2.5:
            errors.append(f"译文过长: {zh_vis}/{unit.chars} 字符（{ratio:.2f}）")
        elif ratio < 0.25:
            warnings.append(f"译文偏短: 比例 {ratio:.2f}")

    # 4) 残留英文比例（专有名词/术语/代码名会保留英文，超过 7 成给警告）
    if src_words >= 6:
        residual = _word_count(PLACEHOLDER_RE.sub("", norm)) / src_words
        if residual > 0.75:
            warnings.append(f"残留英文词偏多: {residual:.0%}")

    return errors, warnings, norm


def validate_and_rebuild(
    raw: str, plan: Plan, units_zh: Dict[str, str]
) -> Tuple[Optional[str], List[str], List[str]]:
    """校验整篇译文并重建 Markdown，返回 (content_zh | None, errors, warnings)"""
    errors: List[str] = []
    warnings: List[str] = []
    expected_ids = {u.id for u in plan.units}
    got_ids = set((units_zh or {}).keys())
    missing = sorted(expected_ids - got_ids)
    extra = sorted(got_ids - expected_ids)
    if missing:
        errors.append(f"缺少单元译文: {', '.join(missing[:8])}" + (" ..." if len(missing) > 8 else ""))
    if extra:
        errors.append(f"多出未知单元: {', '.join(extra[:8])}")

    normalized: Dict[str, str] = {}
    if not missing:
        for u in plan.units:
            e, w, norm = validate_unit(u, units_zh.get(u.id))
            for msg in e:
                errors.append(f"{u.id}: {msg}")
            for msg in w:
                warnings.append(f"{u.id}: {msg}")
            if norm is not None:
                normalized[u.id] = norm

    if errors:
        return None, errors, warnings
    return rebuild_markdown(plan, normalized), errors, warnings
