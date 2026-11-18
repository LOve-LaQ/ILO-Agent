# Retention Cleanup CLI（薄壳）
"""命令行入口。真实实现在 `src/services/retention_cleanup.py`（Docker 镜像只带 src/）。

用法：
    python backend/retention_cleanup.py            # 实际执行
    python backend/retention_cleanup.py --dry-run  # 只统计不删除
"""

import argparse

# re-export：既有测试 `import retention_cleanup` 并调用 anonymize_expired_deletions /
# 读取 UNUSABLE_PASSWORD，全部指向 src 里的同一份实现，避免两套代码漂移。
from src.services.retention_cleanup import (  # noqa: F401
    UNUSABLE_PASSWORD,
    anonymize_expired_deletions,
    purge_activities,
    purge_email_outbox,
    purge_password_reset_tokens,
    purge_sessions,
    run_cleanup,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="ILO 数据保留期清理与账号注销执行")
    parser.add_argument(
        "--dry-run", action="store_true", help="只统计将要处理的行数，不实际修改"
    )
    args = parser.parse_args()
    summary = run_cleanup(dry_run=args.dry_run)
    for key, value in summary.items():
        print(f"{key}: {value}")


if __name__ == "__main__":
    main()
