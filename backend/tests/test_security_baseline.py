# Tests - 生产安全基线与最稳加固回归
"""验证「生产默认 fail-closed」这组不变量，防止后续改动把它们改回去。

覆盖：
- 默认生产判定（空值 / 拼错 / 单端口部署）；
- JWT_SECRET / captcha / 邮件 / IP_HASH_SECRET / FRONTEND_BASE_URL 的生产门禁；
- 开发环境降级为告警而非阻断；
- Cookie Secure 自动推导；
- 登录时间侧信道抹平（账号不存在也走一次 bcrypt）。
"""

import pytest

from src.api.routes.auth import _verify_password_constant_time
from src.core.config import settings
from src.core.errors import ILOException
from src.core.security import DUMMY_PASSWORD_HASH, verify_password
from src.services.captcha_service import assert_security_config


@pytest.fixture
def production_posture(monkeypatch):
    """构造一套「各项都合法」的生产配置，再逐项破坏验证门禁。"""
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "serve_frontend", True)
    monkeypatch.setattr(settings, "jwt_secret", "x" * 48)
    monkeypatch.setattr(settings, "captcha_provider", "vaptcha")
    # 非占位形态的假值：只为通过自检的「非空/非占位」判定，不做真实验签。
    monkeypatch.setattr(settings, "vaptcha_vid", "abcdef1234567890abcdef")
    monkeypatch.setattr(settings, "vaptcha_key", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(settings, "email_provider", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(settings, "smtp_user", "bot@example.com")
    monkeypatch.setattr(settings, "smtp_password", "secret")
    monkeypatch.setattr(settings, "smtp_from", "bot@example.com")
    monkeypatch.setattr(settings, "ip_hash_secret", "z" * 32)
    monkeypatch.setattr(settings, "frontend_base_url", "https://ilo.example.com")
    monkeypatch.setattr(settings, "cookie_secure", None)
    yield


def test_blank_environment_counts_as_production(monkeypatch):
    monkeypatch.setattr(settings, "environment", "")
    monkeypatch.setattr(settings, "serve_frontend", False)
    assert settings.is_production is True


def test_single_port_deployment_forces_production(monkeypatch):
    """即使 ENVIRONMENT 写成 development，单端口部署仍按生产 —— 堵住忘改环境变量。"""
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "serve_frontend", True)
    assert settings.is_production is True


@pytest.mark.parametrize("value,expected", [(None, True), (True, True), (False, False)])
def test_cookie_secure_derivation(monkeypatch, value, expected):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "serve_frontend", False)
    monkeypatch.setattr(settings, "cookie_secure", value)
    assert settings.effective_cookie_secure is expected


def test_production_rejects_missing_jwt_secret(production_posture):
    settings.jwt_secret = ""
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        assert_security_config()


def test_production_rejects_captcha_off(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "captcha_provider", "off")
    with pytest.raises(RuntimeError, match="CAPTCHA_PROVIDER=off"):
        assert_security_config()


def test_production_rejects_placeholder_vaptcha(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "captcha_provider", "vaptcha")
    monkeypatch.setattr(settings, "vaptcha_vid", "your_vid_here")
    monkeypatch.setattr(settings, "vaptcha_key", "key_realvalue")
    with pytest.raises(RuntimeError, match="VAPTCHA_VID"):
        assert_security_config()


def test_production_rejects_console_email(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "email_provider", "console")
    with pytest.raises(RuntimeError, match="EMAIL_PROVIDER=console"):
        assert_security_config()


def test_production_rejects_incomplete_smtp(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "smtp_password", "")
    with pytest.raises(RuntimeError, match="SMTP_PASSWORD"):
        assert_security_config()


def test_production_rejects_missing_ip_hash_secret(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "ip_hash_secret", "")
    with pytest.raises(RuntimeError, match="IP_HASH_SECRET"):
        assert_security_config()


def test_production_rejects_localhost_base_url(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "frontend_base_url", "http://127.0.0.1:5173")
    with pytest.raises(RuntimeError, match="FRONTEND_BASE_URL"):
        assert_security_config()


def test_production_rejects_explicit_insecure_cookie(production_posture, monkeypatch):
    monkeypatch.setattr(settings, "cookie_secure", False)
    with pytest.raises(RuntimeError, match="COOKIE_SECURE=false"):
        assert_security_config()


def test_development_only_warns(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "serve_frontend", False)
    monkeypatch.setattr(settings, "jwt_secret", "")
    monkeypatch.setattr(settings, "captcha_provider", "off")
    # 不应抛异常
    assert_security_config()


def test_dummy_hash_never_matches_real_password():
    assert verify_password("correct horse battery staple", DUMMY_PASSWORD_HASH) is False


def test_constant_time_verify_handles_missing_user():
    """账号不存在时走 dummy 哈希而非短路，两条路径都返回 False。"""
    assert _verify_password_constant_time("anything", None) is False
