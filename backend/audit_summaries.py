# Audit Summaries - 全量卡片摘要质量审计（不抽样）
"""对知识库里**所有**卡片跑摘要质量审计，输出 JSON + Markdown 报告。

报告写在 `backend/logs/summary_audit.{json,md}`（可用 --out-dir 改），内容包含：
- 总览指标：摘要合格率、占位率、过短/截断/重复数量、汉字长度分布、README 覆盖率
- 问题分布：按错误代码统计
- 问题明细：每张问题卡片的 id、标题、问题类型与原文
- 全部卡片的判定结果（便于修复脚本或二次分析）

运行（容器内，数据库与 Qdrant 都在 compose 网络里）：
    docker exec -i ilo-agent-api python /app/audit_summaries.py
    docker exec -i ilo-agent-api python /app/audit_summaries.py --fail-on-error

本地有 .env 且服务可连时也可以直接：
    ./ilo/Scripts/python.exe audit_summaries.py
"""

import argparse
import json
from pathlib import Path
from typing import Dict

from sqlalchemy import text

from src.core.db import get_session_factory, is_database_configured
from src.modules.discovery.summary_audit import (
    ERROR_CODES,
    audit_cards,
    render_markdown,
)
from src.modules.discovery.tech_knowledge import get_knowledge_base

DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "logs"


def _load_raw_content_map() -> Dict[str, bool]:
    """item_id -> 是否已有非空原文快照（README / 正文）"""
    if not is_database_configured():
        return {}
    try:
        with get_session_factory()() as session:
            rows = session.execute(
                text(
                    "select item_id, (raw_content is not null and length(raw_content) > 0) "
                    "from collection_records"
                )
            ).all()
        return {str(r[0]): bool(r[1]) for r in rows}
    except Exception as e:  # noqa: BLE001 - 审计报告不因快照表不可读而失败
        print(f"[WARN] 读取 collection_records 失败，README 覆盖率将显示为 0: {e}")
        return {}


def run_audit() -> dict:
    cards = get_knowledge_base().all_cards()
    report = audit_cards(cards, raw_content_map=_load_raw_content_map())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="全量卡片摘要质量审计")
    parser.add_argument(
        "--out-dir",
        default=str(DEFAULT_OUT_DIR),
        help="报告输出目录（默认 backend/logs）",
    )
    parser.add_argument(
        "--fail-on-error",
        action="store_true",
        help="存在 error 级问题时返回退出码 1（供脚本/定时任务判断）",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="直接把完整 JSON 报告打印到标准输出",
    )
    args = parser.parse_args()

    report = run_audit()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "summary_audit.json"
    md_path = out_dir / "summary_audit.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    t, m = report["totals"], report["metrics"]
    print(f"审计完成：{t['cards']} 张卡片，完全合格 {t['clean_cards']} 张")
    print(
        f"  error: {t['cards_with_errors']} 张 / {t['errors']} 条 | "
        f"warning: {t['cards_with_warnings']} 张 / {t['warnings']} 条 | "
        f"可修复: {t['fixable_cards']} 张"
    )
    print(
        f"  摘要合格率 {m['summary_ok_rate'] * 100:.1f}% | 占位 {m['placeholder_cards']} | "
        f"过短 {m['tooshort_cards']} | 偏短 {m['brief_cards']} | 截断 {m['truncated_cards']} | "
        f"重复 {m['duplicate_summaries']}"
    )
    print(f"  汉字数 avg/P50/P90/min/max = {m['cjk_avg']}/{m['cjk_p50']}/{m['cjk_p90']}/{m['cjk_min']}/{m['cjk_max']}")
    if report["by_code"]:
        print("  按代码：")
        for code, count in sorted(report["by_code"].items(), key=lambda kv: (-kv[1], kv[0])):
            sev = "error" if code in ERROR_CODES else "warning"
            print(f"    {code:<28} {count:>4}  ({sev})")
    print(f"报告已写入：{json_path}")
    print(f"            {md_path}")

    if args.print_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.fail_on_error and t["errors"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
