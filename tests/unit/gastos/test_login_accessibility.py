"""Login accessibility + generic credential error (audit 2026-12-31)."""

import asyncio
import inspect
import os

os.environ.setdefault(
    "SESSION_SECRET_KEY",
    "test-only-session-secret-key-0123456789abcdef",
)

import copa_telmex_dashboard as dashboard  # noqa: E402
from devnous.gastos.routes import auth_routes  # noqa: E402


def _login_html(error=None):
    return asyncio.run(auth_routes.login_page(None, error=error))


def test_login_document_base_and_landmarks():
    html = _login_html()
    assert '<html lang="es">' in html
    assert '<meta charset="utf-8">' in html
    assert '<body class="sam-login-page">' in html
    assert '<main class="container">' in html
    assert '<span aria-hidden="true">🔐</span>' in html


def test_login_inputs_autocomplete_and_no_autofocus():
    html = _login_html()
    assert 'autocomplete="username"' in html
    assert 'inputmode="email"' in html
    assert 'spellcheck="false"' in html
    assert 'autocomplete="current-password"' in html
    assert "autofocus" not in html


def test_credential_errors_are_generic_and_identical():
    banners = {
        auth_routes._login_error_html(code)
        for code in (
            "unknown_account",
            "invalid_password",
            "inactive",
            "no_password",
            "invalid_credentials",
        )
    }
    assert len(banners) == 1
    banner = banners.pop()
    assert "Correo o contraseña incorrectos" in banner
    assert "no está registrado" not in banner
    assert "inactiva" not in banner
    assert 'role="alert"' in banner
    assert 'id="login-error"' in banner


def test_login_error_marks_fields_invalid():
    html = _login_html(error="invalid_credentials")
    assert html.count('aria-invalid="true"') == 2
    assert html.count('aria-describedby="login-error"') == 2
    clean = _login_html()
    assert "aria-invalid" not in clean


def test_login_redirects_use_generic_error_code():
    source = inspect.getsource(auth_routes.login)
    for code in ("unknown_account", "inactive", "no_password", "invalid_password"):
        assert f"error={code}" not in source
    assert "error=invalid_credentials" in source


def test_login_focus_contrast_and_submit_state():
    html = _login_html()
    assert ".btn:focus-visible" in html
    assert "background-color: #2E7D32" in html  # ~5.1:1 with white text
    assert "width: 44px" in html  # password toggle tap target
    assert "Iniciando sesión…" in html
    assert "submit.disabled = true" in html


def test_theme_does_not_stretch_login_card_or_password_toggle():
    theme = dashboard.MODERN_UI_HEAD_INJECTION
    assert "body.sam-login-page .container" in theme
    assert "max-width: 380px !important" in theme
    assert "button:not(.password-toggle)" in theme
    assert "transition: all" not in theme
    assert "prefers-reduced-motion" in theme
    assert ":focus-visible" in theme
