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
póliza en cada empresa. El rollback del alta original de Acreedores 1218 exige
tablas vacías. Con evidencia, fijar `accept_new` en `false` conserva las tablas y
su auditoría. Antes de retirar la configuración, resolver los casos abiertos
para poder cerrar los estados que los contienen.

## Devolución y sustitución

| Momento | Acción | Efecto |
| --- | --- | --- |
| Envío pendiente | El remitente de Sports puede retirar su propio envío. Contabilidad 1218 puede devolverlo con motivo. | El cargo vuelve a pendientes de Sports. Un nuevo envío crea otra generación para ese cargo. |
| Envío pendiente | Contabilidad 1218 prepara otra vista previa con el CFDI y tratamiento elegidos. | Sólo la vista previa vigente puede confirmarse. La revisión aún no reserva el CFDI. |
| Decisión confirmada, corte abierto | Sports o Contabilidad 1218 registra una solicitud de devolución. Contabilidad 1218 puede preparar y solicitar sustituciones. | El corte completo se bloquea mientras el expediente siga abierto. La decisión y su reserva mantienen su vigencia. |
| Solicitud abierta | Un supervisor de Finanzas distinto del solicitante autoriza o rechaza. El solicitante puede retirar su expediente. | Una autorización queda pendiente de ejecución. El rechazo o retiro conserva la decisión original, sujeta a revalidación al cerrar. |
| Solicitud autorizada | Contabilidad 1218 ejecuta la resolución con la evidencia aprobada. | La devolución termina el envío. La sustitución registra otra decisión en el mismo envío. La vigencia y las reservas cambian al confirmar la transacción completa. |
| Corte persistido | Tramitar un ajuste contable independiente. | El corte, su póliza, sus consumos y la decisión que identifica el manifiesto quedan congelados. |

Sports ve el estado operativo y su historial dentro del estado de cuenta. La
evidencia fiscal y los datos de las pólizas permanecen en la bandeja restringida
de 1218. El movimiento bancario original permanece inmutable. Si Sports recibe
un cargo devuelto, debe darle un tratamiento válido antes de cerrar el estado.
En una sustitución, Contabilidad 1218 confirma el contenido exacto de la vista
previa al abrir el expediente. Un supervisor de Finanzas distinto del
solicitante aporta la segunda autorización sobre ese mismo contenido.

En un caso `unposted` se reserva el total del CFDI mientras su decisión esté
vigente o congelada. Una devolución ejecutada libera esa reserva. Una
sustitución ejecutada cambia la reserva en la misma transacción, incluso si
ambas decisiones usan el mismo UUID. Los otros dos tratamientos mantienen
la exclusividad en 1218 y conservan las pólizas COI de origen. La devolución
operativa no registra un abono bancario, cancelación fiscal ni reversión COI.
Cuando existan afectaciones externas, Finanzas debe identificar las pólizas
y documentar la conciliación antes de la ejecución. Autoriza el conjunto de
pólizas que ve en el expediente. Si cambia, debe volver a revisarlo.

### Admisión técnica y ratificación de Finanzas

La corrección se entrega deshabilitada. El dueño de PostgreSQL instala
`database/migrations/20261208_amex_direct_1218_corrections.sql` sobre el
esquema de 2026-12-07. Conservar SELECT e INSERT para el rol de ejecución
en envíos, decisiones y eventos, y sólo SELECT en las vistas de vigencia.
Verificar el contrato de esquema y las facultades de cada actor antes de
habilitar las correcciones.

La tabla de autoridad `amex_direct_1218_correction_authority` queda vacía
al instalarse. El dueño de PostgreSQL admite los actores específicos
por UUID y función (`sports`, `p1218`, `finance`) después de la ratificación.
El rol de ejecución sólo consulta esta tabla y la aplicación verifica
la sesión y el alcance de empresa de cada petición.

- `corrections_enabled` tiene valor predeterminado `false`. Finanzas debe
  ratificar las reglas de retiro y devolución de envíos pendientes antes
  de habilitarlas.
- `correction_finance_actor_ids` contiene exclusivamente los supervisores
  autorizados para revisar expedientes. Sus permisos vigentes y la separación
  del solicitante se revalidan al actuar.
- `p1218_expense_account_ids` admite cuentas de gasto explícitamente
  autorizadas, además de la cuenta de gasto predeterminada de 1218.

Con evidencia de corrección, conservar el esquema y el código que interpreta
su vigencia. El rollback SQL restaura el contrato de #544 cuando aún no hay
autorizaciones de corrección ni recibos nuevos de corrección o idempotencia.

## Canon aprobado

El texto se aprobó el 2026-12-07 y quedó incorporado al [canon de producto](../../SAMCHAT_CANON_FOR_CHATGPT_2026-09-10.md).

**Canon unchanged**. La especificación aprobada el 2026-12-08 conserva la
aplicación económica única del cargo, el corte contable inmutable y las
fronteras de evidencia y autoridad de cada empresa. Los recorridos deshabilitados
de corrección previa al corte se detallan en esta guía operativa.
