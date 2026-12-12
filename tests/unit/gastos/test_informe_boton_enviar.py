"""Un solo botón "Enviar" en el detalle del informe de gastos.

Los usuarios confundían "Editar informe" (principal, a la izquierda) con
"Cerrar informe" y el informe se quedaba en borrador. La acción evidente
ahora es "Enviar" (primary, mismo POST /cerrar) y "Editar informe" queda
como enlace secundario. La ruta no cambia: sin concepto presupuestal va a
Control Presupuestal; con todo asignado va directo a aprobación.
"""

from pathlib import Path


def _source() -> str:
    return Path("src/devnous/gastos/routes/user_routes.py").read_text()


def _detail() -> str:
    source = _source()
    start = source.index("async def cuenta_de_gastos_detail(")
    end = source.index('@router.get("/informes-de-gastos/{cuenta_id}/editar"', start)
    return source[start:end]


def test_detalle_muestra_un_solo_boton_enviar_primary():
    detail = _detail()

    assert 'action="/informes-de-gastos/{cuenta.id}/cerrar"' in detail
    assert detail.count(">Enviar</button>") == 2  # normal y saldo a favor
    assert "¿Enviar este informe de gastos para" in detail
    assert ">Cerrar informe</button>" not in detail
    assert "¿Cerrar este informe de gastos" not in detail


def test_enviar_con_saldo_a_favor_conserva_selector_y_aviso_de_reembolso():
    detail = _detail()

    assert "Cuenta del beneficiario para el reembolso" in detail
    assert '<select name="proveedor_cliente_id" required' in detail
    assert "Se generará una solicitud de transferencia por el" in detail
    assert "saldo a favor del beneficiario." in detail


def test_editar_informe_es_secundario_no_principal():
    detail = _detail()

    assert 'class="button secondary">Editar informe</a>' in detail
    assert 'class="button primary">Editar informe</a>' not in detail


def test_vista_documento_tambien_dice_enviar():
    source = _source()
    start = source.index("close_linked_informe_html = ")
    end = source.index("cancel_linked_informe_html = ", start)
    linked = source[start:end]

    assert 'action="/informes-de-gastos/{documento.cuenta_gastos_id}/cerrar"' in linked
    assert 'class="button primary"' in linked
    assert ">Enviar</button>" in linked
    assert ">Cerrar informe</button>" not in linked


def test_ruta_de_envio_no_cambia():
    source = _source()
    start = source.index("async def _sync_informe_documento_to_enviado(")
    end = source.index("\nasync def ", start + 1)
    sync = source[start:end]

    # Sin concepto presupuestal o con partidas sin asignar: Control Presupuestal.
    assert "_informe_has_unassigned_budget_lines" in sync
    assert 'informe_doc.estado = "control_presupuestal"' in sync
    assert 'aprobacion_accion = "enviar_control_presupuestal"' in sync
    # Todo asignado: directo a aprobación.
    assert 'informe_doc.estado = "enviado"' in sync


def test_cierre_final_de_comprobacion_parcial_no_se_renombra():
    # "Cerrar informe saldado" es el cierre final tras lotes parciales
    # aprobados, no un envío a aprobación: conserva su nombre.
    assert "Cerrar informe saldado</button>" in _source()
