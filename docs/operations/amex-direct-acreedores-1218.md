# Cargos AMEX de Sports por cuenta de Plataforma 1218

En AMEX Directo, Contabilidad de Sports selecciona un cargo pendiente y elige
**Enviar a Acreedores de 1218**. Contabilidad de 1218 lo recibe en **Acreedores
de 1218**, desde el Panel. Cada área mantiene sus permisos y su cuenta contable.

1218 revisa el CFDI vigente de su propio RFC por UUID y por el importe completo.
El resultado depende de la evidencia contable disponible en 1218.

| Evidencia | Resultado en 1218 |
| --- | --- |
| CFDI en catálogo, sin póliza ni gasto activo ya vinculado | Póliza de gasto e impuestos con contrapartida a Acreedores–Sports. |
| Póliza del proveedor registrada en COI y saldo identificado | Póliza de reclasificación de Proveedores a Acreedores–Sports por el importe pagado. |
| Póliza de Acreedores–Sports registrada | Vínculo a la póliza existente. |

Al confirmar una póliza de gasto nueva, 1218 reserva el importe completo del
CFDI. Desde ese momento el comprobante queda fuera de otra captura de gasto o
solicitud, incluso si se marca como compartido.

En las dos últimas rutas, Finanzas debe identificar la póliza por su UUID interno.
La importación COI debe pertenecer a la lista verificada de 1218 y la póliza debe
coincidir con el CFDI y con el abono exacto a la cuenta aplicable. La revisión de
saldo debe considerar pagos externos que todavía no estén registrados en el
catálogo. Una discrepancia deja el caso pendiente. Las partidas con presupuesto
enviado o asignado se liberan por su flujo vigente antes de enviarlas. Si existe
un tratamiento activo o declaración Sin CFDI, se retira por su flujo autorizado
antes de enviar. Para un corte cerrado corresponde un ajuste contable separado.

El corte completo de Sports registra el Debe a Cuentas por cobrar a 1218 y el
Haber al pasivo de la tarjeta. Una decisión en 1218 con consulta SAT vencida puede
actualizar la vigencia desde la bandeja. La descarga de 1218 queda disponible
después del corte de Sports cuando corresponde emitir una póliza. Se conserva
una referencia común por cargo para verificar la importación de COI en la
empresa correspondiente. Al importar, el operador de COI verifica el periodo
contra la fecha contable del manifiesto.

## Configuración

Desplegar primero el código compatible con ambos esquemas y con el flujo
deshabilitado. Instalar `database/migrations/20261207_amex_direct_creditor_1218.sql`
con el dueño de la base. Verificar que el rol de ejecución tenga sólo SELECT e
INSERT en las dos tablas nuevas y que los guardas pasen la admisión del esquema
antes de habilitar `AMEX_DIRECT_CREDITOR_1218_CONFIG`. Validar los UUID de
actores, cuentas e importaciones con Finanzas para las entidades correspondientes.

| Clave | Valor |
| --- | --- |
| `accept_new` | `false` deshabilita nuevos envíos mientras se conservan la revisión y el corte de los casos existentes. |
| `sports_actor_ids` y `p1218_actor_ids` | Operadores vigentes autorizados para cada lado. El permiso directo AMEX y los controles de sesión siguen aplicando. |
| `sports_rfc` y `p1218_rfc` | RFC distintos y verificados. El primero debe coincidir con el contexto del estado AMEX. |
| `sports_receivable_account_id` y `p1218_payable_account_id` | UUID de las cuentas activas recíprocas para Sports y 1218. |
| `p1218_expense_account_id` | UUID de la cuenta autorizada para facturas sin póliza. Configurar sólo si Finanzas valida el alcance de esa cuenta. |
| `p1218_supplier_account_ids` | UUID de las cuentas activas de Proveedores admitidas para reclasificación. |
| `p1218_tax_accounts` | Mapeo de impuesto a cuenta autorizada. El IVA federal exige el método explícito del CFDI, por ejemplo, `transfer:002:PUE`; otros traslados usan `transfer:<código SAT>`, retenciones federales `retention:<código SAT>` e impuestos locales `local:<traslado o retencion>:<nombre del impuesto en minúsculas>`. |
| `p1218_coi_import_run_ids` | UUID de importaciones COI completas verificadas como 1218. |

La activación requiere una primera revisión de Finanzas con un cargo real y su
póliza en cada empresa. El rollback SQL está disponible con las tablas nuevas
vacías y restablece los guardas previos. Con evidencia, fijar `accept_new` en `false`
preservando las tablas y su auditoría. Antes de retirar toda
la configuración, resolver los casos abiertos para evitar bloquear los cortes
de los estados que los contienen. Un envío equivocado o una cancelación
posterior a la confirmación queda pendiente de resolución antes de cerrar
el estado. La bandeja todavía carece de una acción de devolución o
sustitución previa al corte. Acordar ese recorrido antes de activar.

## Canon aprobado

El texto se aprobó el 2026-12-07 y quedó incorporado al [canon de producto](../../SAMCHAT_CANON_FOR_CHATGPT_2026-09-10.md).
