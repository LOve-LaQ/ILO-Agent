# SummarySpec - 技术卡片结构化总结规范
"""
定义技术卡片的结构化总结规范（类似 skill 约束）：
- 受控分类词表（LLM 只能从指定分类里选，保证归档一致）
- 输出 JSON schema（结构化字段，供知识库存储与前端展示）
- prompt 模板（指导 LLM 生成高质量技术卡片）

设计目标：
1. 技术用户第一眼就能知道项目是什么、解决什么问题、用什么技术栈
2. 分类标签受控，便于归档到知识库、后续按分类检索
"""

import re

# 汉字区间：中文化判据的唯一依据
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 一张卡片的中文简介至少要含这么多汉字，才算「中文化」成功。
# 刻意不用「汉字占比」当判据：技术简介天然夹带大量英文术语
# （如 "WP2Shell PoC ... WordPress ... CVE-2026-6013"），占比会被拉到 0.2 以下，
# 按占比卡会把合格的中文简介误杀；而英文原文的汉字数为 0，两者一刀两断。
MIN_SUMMARY_CJK_CHARS = 10

# 送入摘要 prompt 的 README 摘录上限：摘要只要 40~90 字，开头几段足以定调；
# 截太长会让一批 20 条的 prompt 膨胀，也会稀释一句描述的权重。
MAX_SUMMARY_README_CHARS = 1200

# 摘要里出现这些模式，说明模型没有拿到/没有读懂素材，只写了免责声明。
# 收集自实际库存卡片（2026-12 全量审计），用正则表达上下文（例如「未提供」只在
# 后接信息/细节/描述等词时才判占位，避免把「未提供 API」这类正常问题描述误杀）。
PLACEHOLDER_PATTERNS = (
    r"无描述", r"没有描述", r"缺少描述", r"缺乏描述", r"描述为空", r"描述缺失",
    r"仓库描述为空", r"描述信息缺失", r"仅标题", r"仅有标题", r"只有标题",
    r"仅提供标题", r"仅给出标题", r"无实质", r"无可用", r"无具体", r"无详细",
    r"无更多", r"无其他信息", r"无额外", r"无任何功能", r"无功能说明",
    r"无技术细节", r"无有效信息", r"无法确认", r"无法确定", r"无法判断",
    r"无法得知", r"无法获知", r"无法获取", r"无从得知", r"无法进一步",
    r"未能确认", r"未明确", r"未具体", r"未详细", r"未提及", r"未提到",
    r"未说明", r"未给出", r"未披露", r"未介绍", r"未描述",
    r"未注明", r"未列出", r"未展示", r"未涵盖", r"未涉及",
    r"未提供[^。；，]{0,10}(?:细节|描述|说明|信息|内容|功能|资料)",
    r"未在素材", r"未在描述", r"未在标题", r"素材中未", r"素材未",
    r"素材不足", r"素材仅", r"素材有限", r"输入素材", r"信息不足",
    r"信息有限", r"细节不足", r"细节未", r"具体细节未", r"技术细节未",
    r"功能细节未", r"具体功能未", r"具体内容未", r"具体更新未",
    r"具体实施未", r"具体增强未", r"具体特性未", r"尚不明确",
    r"待补充", r"暂无", r"仅凭标题", r"仅根据", r"根据标题", r"根据描述",
    r"根据提供", r"根据上述", r"从标题看", r"从描述看", r"从名称看",
    r"基于现有信息", r"仅从标题", r"根据现有",
)
_PLACEHOLDER_RE = re.compile("|".join(f"(?:{p})" for p in PLACEHOLDER_PATTERNS))


def find_placeholder_terms(text: str) -> list[str]:
    """返回文本命中的「素材不足免责声明」措辞列表（空列表 = 通过）"""
    return _PLACEHOLDER_RE.findall(text or "")


def looks_like_placeholder(text: str) -> bool:
    """摘要/字段是否属于「无描述、无法确定」类占位文案"""
    return bool(find_placeholder_terms(text))


_OPEN_TO_CLOSE = {"（": "）", "(": ")", "「": "」", "“": "”", "《": "》", "【": "】"}
_TRAILING_STOPWORDS = "的了是在与和及为就都而并或但很又将把其对向从以等"


def _balance_tail(text: str) -> str:
    """去掉未闭合括号之后的残句，并清理尾部悬空标点"""
    stack: list[int] = []
    for i, ch in enumerate(text):
        if ch in _OPEN_TO_CLOSE:
            stack.append(i)
        elif ch in _OPEN_TO_CLOSE.values():
            if stack and _OPEN_TO_CLOSE[text[stack[-1]]] == ch:
                stack.pop()
    if stack:
        text = text[: stack[0]]
    return text.rstrip("，,；;、：:（(「“《【-—/ ")


def safe_truncate_summary(text: str, max_len: int = 90) -> str:
    """把超长摘要安全截断到 max_len 内，避免断在英文单词/括号中间。

    优先级：句号收尾 > 句内标点收尾 > 英文词边界/去悬空连接词后硬截。
    """
    intro = (text or "").strip()
    if len(intro) <= max_len:
        return intro

    for end in ("。", "！", "？"):
        idx = intro.rfind(end, 30, max_len)
        if idx != -1:
            return intro[: idx + 1]

    for sep in ("；", "，", ",", "、", "：", ":"):
        idx = intro.rfind(sep, 50, max_len)
        if idx != -1:
            head = _balance_tail(intro[:idx])
            if head:
                return head + "。"

    head = intro[: max_len - 1]
    # 避免把英文词从中间截断：最后一个字符与后一个字符都是 ASCII 字母数字时，回退到词首
    if re.match(r"[A-Za-z0-9]", head[-1:] or "") and re.match(
        r"[A-Za-z0-9]", intro[len(head) : len(head) + 1] or ""
    ):
        match = re.search(r"[A-Za-z0-9][A-Za-z0-9._/+\-]*$", head)
        if match and match.start() > 0:
            head = head[: match.start()]
    head = _balance_tail(head).rstrip(_TRAILING_STOPWORDS)
    return (head + "。") if head else intro[:max_len]


def is_chinese_text(text, min_cjk: int = MIN_SUMMARY_CJK_CHARS) -> bool:
    """判断一段文案是否「以中文书写」。

    用于卡片简介的中文化闸门：LLM 偶尔会照抄英文原文（输入本身是英文描述时尤甚），
    一旦放过，卡片介绍就直接变成英文，而且因为已经写进知识库，只有下一轮采集
    再次碰到同一个仓库时才有机会被覆盖 —— 绝大多数情况下就是永久英文。
    """
    text = (text or "").strip()
    if not text:
        return False
    return len(_CJK_RE.findall(text)) >= min_cjk


# 受控分类词表（LLM 只能从这些分类里选）
CATEGORIES = [
    "backend",    # 后端 / 服务端
    "frontend",   # 前端 / UI
    "ai_ml",      # AI / 机器学习
    "devops",     # 运维 / 基础设施
    "database",   # 数据库 / 存储
    "mobile",     # 移动端
    "security",   # 安全
    "tools",      # 开发工具 / 效率
    "other",      # 其他
]

# 分类中文说明（用于 prompt 和前端展示）
CATEGORY_LABELS = {
    "backend": "后端",
    "frontend": "前端",
    "ai_ml": "AI/机器学习",
    "devops": "运维",
    "database": "数据库",
    "mobile": "移动端",
    "security": "安全",
    "tools": "工具",
    "other": "其他",
}

# 新用户 onboarding 可选的技术方向（= 受控分类去掉兜底的 other）。
# 主题直接映射到卡片 payload 的 category，因此不需要额外维护「主题 -> 关键词」表，
# 兴趣画像按所选分类下的卡片向量求质心即可。
ONBOARDING_TOPICS = [c for c in CATEGORIES if c != "other"]

TOPIC_DESCRIPTIONS = {
    "backend": "服务端框架、API 设计、编程语言与工程实践",
    "frontend": "React / Vue、构建工具、浏览器与交互体验",
    "ai_ml": "大模型、Agent、RAG、训练与推理工具",
    "devops": "容器、K8s、CI/CD、可观测性与云原生",
    "database": "数据库、存储引擎、缓存与检索系统",
    "mobile": "iOS / Android / 跨端框架与客户端工具",
    "security": "漏洞分析、认证授权、攻防与合规",
    "tools": "CLI、IDE、效率工具与开发者基础设施",
}


def _readme_excerpt_for_summary(readme: str, limit: int = MAX_SUMMARY_README_CHARS) -> str:
    """把 README 压成摘要 prompt 可用的短摘录。

    很多仓库的 GitHub 描述为空，真正说明「这是什么」的是 README 开头的几段；
    只给它一行标题时模型只能写「无描述、无法确定」。这里去掉图片/badge/HTML
    和链接语法，保留正文前若干字符。
    """
    text = (readme or "").strip()
    if not text:
        return ""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    lines = []
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("#").strip()
        if line:
            lines.append(line)
    compact = re.sub(r"\s+", " ", " ".join(lines)).strip()
    return compact[:limit]


def build_summary_prompt(items, kind: str = "repo") -> str:
    """构建批量结构化摘要的 prompt（kind: repo=仓库 / article=技术文章）"""
    lines = []
    for i, r in enumerate(items):
        # 参考文本（原始描述/正文）统一截断，避免超长内容稀释模型注意力
        desc = (r.get("summary") or r.get("description") or "").strip()[:220]
        lang = r.get("language") or ""
        topics = ", ".join((r.get("core_concepts") or [])[:4])
        line = f"{i + 1}. {r['title']} | 描述: {desc} | 语言: {lang} | topics: {topics}"
        if kind != "article":
            excerpt = _readme_excerpt_for_summary(r.get("raw_content") or "")
            if excerpt:
                line += f" | README摘录: {excerpt}"
        else:
            # 文章一般没有结构化描述；抓到的正文摘录（修复脚本/后续采集可带入）是主要素材
            excerpt = _readme_excerpt_for_summary(r.get("raw_content") or "")
            if excerpt:
                line += f" | 正文摘录: {excerpt}"
        lines.append(line)

    categories = "、".join(CATEGORIES)

    # 写作质量硬约束（对仓库和文章同时生效）：
    # - summary 是面向展示与向量检索的主文案，必须完整成句、自然收尾，且控制长度以便卡片三行内展示
    # - 提示词会告知模型该字段将用于向量化语义检索，促使它自然带上领域关键词
    quality_rules = "\n语言要求：除 category 外，所有字段必须用简体中文书写。输入里的英文描述/标题只是素材，必须阅读理解后**改写成中文**，严禁原样照抄或直接搬运英文句子。仅专有名词与业界通用技术术语（如 Kubernetes、Rust、Docker、API、RAG）可保留英文，其余一律中文化；只要出现成句的英文，就视为不合格。\n\n事实边界要求：只能依据素材里给出的标题、描述、README 摘录、语言、topics 来写。README 摘录存在时以其为主，不要因为仓库描述为空就写「无描述、无法确定」之类的免责声明——那是没读 README 的表现。素材没提到的功能、性能数字、对比结论、适用场景一律不许写，也不要把“常识推断”当素材事实来写（例如把 “C/C++” 推成“CPU 原生加速”、把 “workflow” 推成“可视化编排”、给只列出部分模型的仓库补上没提到的模型名）。当素材不足以支撑 problem/highlights 时，就写保守或留空，宁可少写也不要编造。\n\n写作要求：summary 原则上控制在 40~90 个中文字符之间（按中文字数计）；素材确实单薄时允许更短，但任何情况下都不得为凑字数而添加材料外信息。如果内容较多，请拆成 2 个短句并尽早使用句号收束，切忌写成一句超过 90 字的超长单句，也不要用分号硬凑；每一条文案语意完整、自然收尾，禁止用省略号或写到一半截断；禁止‘这是一个/该项目/本文’式的空洞开头。summary 会被用于向量化语义检索，请自然融入所属领域与技术关键词（如 RAG、向量数据库、k8s、编译器），不要写泛泛的套话。"

    if kind == "article":
        head = f"你是技术情报整理助手，负责把技术文章整理成结构化的中文技术卡片。\n\n下面有 {len(items)} 篇文章。请为每篇输出一个 JSON 对象，字段如下："
        schema_desc = f"""- category: 从 [{categories}] 里选最合适的一个
- summary: 完整中文简介，40~90 字，用 1~2 句讲清“文章主题/讲了什么 + 核心观点或价值”；只写素材支持的内容，素材没说的价值/人群不要强凑
- one_liner: 一句话主题概括，不超过 40 字，语意完整
- problem: 文章讨论的核心问题/观点，不超过 45 字；素材明确给出时才写，否则留空
- tech_stack: 文章涉及的核心技术/关键词数组（2~5 个）
- highlights: 核心干货/亮点数组（2~3 个，每个不超过 18 字）
- use_cases: 适合谁看/典型场景数组（0~2 个）；素材明确支持时才写，否则给空数组"""
        subject = "文章"
    else:
        head = f"你是技术情报整理助手，负责把 GitHub 仓库整理成结构化的中文技术卡片。\n\n下面有 {len(items)} 个仓库。请为每个仓库输出一个 JSON 对象，字段如下："
        schema_desc = f"""- category: 从 [{categories}] 里选最合适的一个
- summary: 完整中文简介，40~90 字，用 1~2 句讲清“这是什么 + 主要能做什么”；只写素材支持的内容，素材没说的价值/适用场景不要强凑
- one_liner: 一句话定位，不超过 40 字，语意完整不截断
- problem: 解决什么问题/痛点，不超过 45 字；素材明确提到时才写，否则留空
- tech_stack: 核心技术栈数组（2~5 个，如编程语言、框架、关键依赖）
- highlights: 核心亮点数组（2~3 个，每个不超过 18 字）；只列素材里出现的能力
- use_cases: 典型适用场景数组（0~2 个）；素材明确支持时才写，否则给空数组"""
        subject = "仓库"

    prompt = f"""{head}
{schema_desc}

只输出一个 JSON 数组，不要输出任何其他文字，格式：
[
  {{"category": "...", "summary": "...", "one_liner": "...", "problem": "...", "tech_stack": ["..."], "highlights": ["..."], "use_cases": ["..."]}},
  ...
]

{quality_rules}

{subject}列表：
{chr(10).join(lines)}"""
    return prompt


# ==================== 中文导读（无中文 README 的兜底） ====================

# 送入导读的 README 素材上限：README 动辄上万行，全量送既贵又会让模型抓不住重点。
# 取前 N 字符足够覆盖「项目是干什么的」—— README 开头通常就是介绍与快速上手。
MAX_DIGEST_SOURCE_CHARS = 8000

# 导读正文的目标长度（按中文字符计）
DIGEST_MIN_CHARS = 300
DIGEST_MAX_CHARS = 500


def build_digest_prompt(title: str, raw_description: str, readme: str) -> str:
    """构建「中文导读」的 prompt。

    与 build_summary_prompt 的分工：
    - 摘要的素材只有 GitHub 一行描述，只能写 40~90 字，用于卡片三行内展示；
    - 导读的素材是 README 原文，目标是让中文读者**不读原文也能判断值不值得看**，
      所以要求长得多、也要分节。两者共用的硬约束是中文化。

    「只基于给定材料」这条是刻意的：README 素材不足时，模型最省事的做法就是拿
    GitHub 描述里的几个词扩写，很容易编出功能与性能数字。宁可少写一节。
    """
    excerpt = (readme or "").strip()[:MAX_DIGEST_SOURCE_CHARS]
    desc = (raw_description or "").strip()[:300]
    return f"""你是技术情报编辑，负责为中文读者写一份仓库 README 的**中文导读**。

目标：让读者在不读英文原文的情况下，判断这个项目是什么、解决什么问题、值不值得进一步了解。

写作要求：
1. 必须用简体中文书写。仅专有名词与业界通用技术术语（如 Kubernetes、Rust、Docker、API、RAG）可保留英文，其余一律中文化，禁止出现成句的英文。
2. 用 Markdown 组织，总长 {DIGEST_MIN_CHARS}~{DIGEST_MAX_CHARS} 个中文字符：开头一段总述（这是什么、能做什么）；随后**按素材实际情况**选写 `### 它解决什么问题`、`### 核心能力`（无序列表，每项一句话）、`### 适合谁 / 典型场景`——某节素材不足就整节省略，不要为凑结构而编造。
3. **只基于给定材料（最重要）**。材料没提到的功能、性能数字、对比结论、适用场景、竞品对比一律不许写，也不要把「行业常识 / 对同类项目的印象」当成材料事实——例如材料没写「会话存储/排行榜」「替代 Node.js」「与 Electron 对比」「兼容 pip 配置」就一律不能出现。信息不足的小节就整节省略，宁可短也不要编造。
4. 不要写「以下是导读」「按要求输出」之类的开场白或元话语，直接输出正文；不要输出代码块。
5. 不要整段照抄英文原文，理解后用自己的话概括。

仓库：{title}
GitHub 描述：{desc or "（无）"}

README 原文（可能被截断）：
{excerpt or "（未取到 README 原文，只能依据上面的仓库名与描述推断；信息不足处请如实说明，不要编造。）"}
"""
