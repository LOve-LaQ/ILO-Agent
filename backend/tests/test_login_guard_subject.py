# Tests - 登录分桶主体（账号维度锁定 / 失败计数）
"""回归：email / username 别名必须共用同一个账号锁定桶。

这段逻辑不依赖数据库，干净 clone / CI 也能跑。走真实注册→登录链路的端到端
回归见 test_auth_hardening.py::test_login_alias_shares_lockout_bucket。
"""

import uuid

from src.services.login_guard import (
    account_subject,
    clear_failures,
    current_failures,
    record_failure,
)


def test_aliases_share_one_subject():
    """同一账号的 email / username 两个别名必须产出同一个分桶主体。

    回归此前按用户输入标识分桶的漏洞：换别名=新桶，锁定与强制验证码被绕过。
    """
    user_id = uuid.uuid4()
    by_email = account_subject(user_id, "victim@example.com")
    by_username = account_subject(user_id, "victim_handle")
    assert by_email == by_username == f"user:{user_id}"


def test_unresolved_account_falls_back_to_normalized_identifier():
    """解析不到账号时才退回标识，做大小写/空格归一化，且与 user 桶不碰撞。"""
    assert account_subject(None, " Victim@Example.com ") == account_subject(
        None, "victim@example.com"
    )
    assert account_subject(None, "victim").startswith("identifier:")
    assert account_subject(None, "victim") != account_subject("some-user-id", "victim")


def test_failure_count_shared_across_aliases(fake_redis, monkeypatch):
    """用同一账号的两个别名分别记失败，计数必须落进同一个桶。"""
    monkeypatch.setattr("src.services.login_guard.settings.login_lockout_minutes", 15)
    user_id = uuid.uuid4()

    subject_email = account_subject(user_id, "victim@example.com")
    subject_username = account_subject(user_id, "victim_handle")

    record_failure(subject_email)
    record_failure(subject_username)
    assert current_failures(subject_email) == 2
    assert current_failures(subject_username) == 2

    clear_failures(subject_username)
    assert current_failures(subject_email) == 0
