"""Regression tests for Sentry initialization.

The app calls ``sentry_sdk.init`` at import time. Sentry validates its options
and raises ``TypeError`` for unknown ones, which used to crash the whole
service: sentry-sdk 3.x removed ``send_default_pii`` and ``enable_logs``.
"""

from sentry_sdk.client import _get_options
from sentry_sdk.integrations.logging import LoggingIntegration

from app import settings as settings_module

DSN = "https://public@example.invalid/1"


def test_sentry_options_are_supported_by_installed_sdk(monkeypatch):
    """Every option we pass must be one the installed SDK actually accepts."""
    monkeypatch.setattr(settings_module.settings, "sentry_dsn", DSN)

    options = settings_module.sentry_init_options()

    # This is the exact validation ``sentry_sdk.init`` performs; it raises
    # TypeError for unknown options instead of silently ignoring them.
    resolved = _get_options(**options)
    assert resolved["dsn"] == DSN
    assert resolved["traces_sample_rate"] == settings_module.settings.sentry_sample_rate


def test_sentry_logs_toggle_controls_logging_integration(monkeypatch):
    monkeypatch.setattr(settings_module.settings, "sentry_dsn", DSN)

    monkeypatch.setattr(settings_module.settings, "sentry_logs", True)
    enabled = settings_module.sentry_init_options()["integrations"]

    monkeypatch.setattr(settings_module.settings, "sentry_logs", False)
    disabled = settings_module.sentry_init_options()["integrations"]

    assert any(isinstance(i, LoggingIntegration) for i in enabled)
    assert disabled == []


def test_sentry_init_skipped_without_dsn(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("sentry_sdk.init must not be called without a DSN")

    monkeypatch.setattr(settings_module.settings, "sentry_dsn", "")
    monkeypatch.setattr(settings_module.sentry_sdk, "init", fail)

    settings_module.init_sentry()


def test_sentry_init_forwards_options(monkeypatch):
    captured = {}
    monkeypatch.setattr(settings_module.settings, "sentry_dsn", DSN)
    monkeypatch.setattr(
        settings_module.sentry_sdk, "init", lambda **kwargs: captured.update(kwargs)
    )

    settings_module.init_sentry()

    assert captured["dsn"] == DSN
    assert captured["traces_sample_rate"] == settings_module.settings.sentry_sample_rate
    assert any(isinstance(i, LoggingIntegration) for i in captured["integrations"])


def test_dsn_is_read_from_the_sentry_dsn_environment_variable(monkeypatch):
    monkeypatch.setenv("SENTRY_DSN", DSN)

    assert settings_module.Settings().sentry_dsn == DSN


def test_unset_dsn_disables_sentry(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)

    assert settings_module.Settings().sentry_dsn == ""
