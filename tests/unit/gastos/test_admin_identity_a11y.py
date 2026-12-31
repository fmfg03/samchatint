from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from devnous.gastos.routes import auth_routes


@pytest.mark.asyncio
async def test_identity_cancel_is_secondary(monkeypatch):
    for name in ("_require_identity_switch_authority", "_load_session_employee"):
        monkeypatch.setattr(auth_routes, name, AsyncMock(return_value={}))
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(fetchall=list))
    )
    response = await auth_routes.identity_switch_page(
        SimpleNamespace(session={}), session=session
    )
    html = response.body.decode()
    assert '<button type="submit">Cambiar identidad</button>' in html
    assert '<a class="link" href="/panel">Cancelar</a>' in html
    assert ".link {\n                background:#e2e8f0;" in html
