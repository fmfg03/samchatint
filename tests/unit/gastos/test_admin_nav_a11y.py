from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from lxml import html

from devnous.gastos.routes import admin_routes, client_executive_routes, user_routes


def _employee():
    return SimpleNamespace(nombre="Usuario", rol="admin", visible_tool_keys=set())


@pytest.mark.parametrize(
    ("render", "active", "path"),
    [
        (user_routes.render_top_navigation, "operacion", "/panel/operaciones-console"),
        (admin_routes.render_admin_navigation, "dashboard", "/admin/gastos"),
    ],
)
def test_module_navigation(render, active, path):
    root = html.fragment_fromstring(render(_employee(), active), create_parent=True)
    assert root.xpath('.//a[@aria-current="page"]/@href') == [path]
    assert root.xpath('.//a[@href="#contenido-principal"]/following::nav')
    assert root.xpath('.//nav/following::div[@id="contenido-principal"][@tabindex="-1"]')
    assert root.xpath('.//details[@class="module-menu"][@open]/summary')
    assert "#334155" in root.xpath('.//a[@href="/logout"]/@style')[0]


@pytest.mark.asyncio
async def test_panel_has_one_title(monkeypatch):
    for module, name, result in [
        (user_routes, "visible_tools_for", set()),
        (client_executive_routes, "direction_entry_visible", False),
        (user_routes, "_can_review_pending_approvals", False),
    ]:
        monkeypatch.setattr(module, name, AsyncMock(return_value=result))
    page = await user_routes.panel(None, object(), _employee())
    root = html.fromstring(page)
    assert root.xpath("//h1/text()") == ["Panel de administración"]
    assert not root.xpath('//div[text()="Panel de administración"]')


def test_accounting_secondary_menu():
    root = html.fragment_fromstring(
        user_routes._contabilidad_subnav("manual"), create_parent=True
    )
    assert root.xpath('.//nav[@aria-label="Contabilidad"]/details/summary')
    assert root.xpath('.//a[@aria-current="page"]/@href') == [
        "/admin/contabilidad/manual"
    ]
