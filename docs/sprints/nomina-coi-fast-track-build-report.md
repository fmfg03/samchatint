# Nómina COI de Plataforma Sports · entrega local

Fecha de corte: 10 de diciembre de 2026. La historia y la [especificación](nomina-coi-fast-track-spec.md) quedaron aprobadas en conversación. El candidato vive en la rama local `feat/nomina-coi-fast-track` sobre `b6d33de5432ef4b47892d606318783f21fd31b80`, cotejado en modo lectura con `main` remoto. Estado: revisión del diff local. Producción y la póliza real siguen fuera de esta fase.

## Resultado

- **Nómina → Pólizas COI** recibe el Excel, muestra el cuadre y las inconsistencias y conserva cuenta y renglón de origen. La confirmación contable protegida genera la póliza y el XLSX. Las revisiones de conteo y cuenta requieren dejar motivo identificable.
- El real ejercido incluye sólo resultados con partida aprobada y constancia confirmada. La prueba integral con Excel sintético registró $83.49 y comprobó que el real de la partida quedó igual al confirmar la póliza. Tras la autorización presupuestal, pasó de $30.50 a $113.99.
- La identidad de la quincena, huellas del archivo y movimientos, bloqueo compartido y evidencia transaccional protegen contra dobles cargas desde el piloto, prenómina y el importador COI de SamChat. Los editores genéricos excluyen las pólizas confirmadas del piloto.
- La muestra real se usó exclusivamente para lectura y exportación en memoria. Conservó 121 movimientos de 20 cuentas, $489,848.63 por lado y las dos observaciones identificadas en el Excel de referencia.

## Archivos

| Área | Archivos |
| --- | --- |
| Interfaz y guardas de rutas | `src/devnous/gastos/routes/payroll_coi_routes.py`, `user_routes.py`, `admin_routes.py` |
| Contabilidad | `src/devnous/gastos/services/payroll_coi_workbook.py`, `payroll_coi_service.py`, `payroll_coi_identity.py`, `import_coi_service.py`, `payroll_run_service.py` |
| Presupuestos | `src/samchat/budgets/payroll_coi.py`, `service.py` |
| Persistencia | `src/devnous/gastos/models.py`, `amex_schema_policy.py`, `database/migrations/20261210_payroll_coi_fast_track.sql` |
| Inventario | `scripts/private_plugin/inventory.py`, `docs/private-plugin/route-inventory.json`, `route-matrix.csv` |
| Pruebas | `tests/unit/gastos/test_payroll_coi_workbook.py`, `test_payroll_coi_routes.py`, `tests/integration/test_payroll_coi_fast_track_postgres.py`, `test_payroll_coi_budget_postgres.py`, `tests/unit/private_plugin/test_inventory.py` |

## Verificación

Las pruebas de integración usaron PostgreSQL 16 desechable bajo `/tmp` con socket Unix. La migración se ejecutó sobre esquemas de prueba, incluida una segunda ejecución para verificar idempotencia. Se probó transición contable, descarga, quincenas maestras equivalentes, archivo repetido, origen COI con título cambiado, autorizaciones, rollback, concurrencia, impacto presupuestal y repetición sin doble escritura. El caso integral confirmó el presupuesto con UPDATE revocado en ambas tablas de recibos.

- Suite nueva con **57 pruebas aprobadas**, incluidas 10 con PostgreSQL. Cobertura de líneas ejecutables modificadas en `src/` de **87.96%** (1,110 de 1,262).
- **178 pruebas aprobadas** en total, con 94 regresiones de Presupuestos, 18 de Nómina y CFDI y 9 de inventario y canon. Se comprobó el montaje de las siete rutas en el entrypoint de SamChat.
- Pasaron `pytest` con `--import-mode=importlib`, el inventario regenerado con `python scripts/private_plugin/inventory.py`, Black, isort y flake8 en el alcance focalizado, y `git diff --check`. Mypy pasó en los cinco módulos nuevos con `--follow-imports=silent --disable-error-code import-untyped`, excluyendo el aviso por stubs de openpyxl. La CI completa del repositorio corresponde a la publicación.
- La revisión independiente comprobó el control de duplicados en ambos sentidos, la protección de la póliza contra editores genéricos, la autorización presupuestal y sus constancias. Los hallazgos de duplicación se corrigieron y se añadieron regresiones. El checkout también pasó las pruebas con las advertencias heredadas de SQLAlchemy sobre deprecaciones y relaciones cíclicas.

## Decisiones operativas y riesgos

- La revisión contable se firma por actor y sesión. Si Finanzas y Contabilidad intervienen con cuentas distintas, Contabilidad vuelve a seleccionar el Excel y confirma su propia revisión. La interfaz registra el folio del archivo si existe y muestra la referencia interna. La verificación de un folio emitido por COI y la prueba de importación en ese sistema son parte de la validación operativa. Una póliza previa encontrada en SamChat se bloquea para conciliación.
- La aplicación presupuestal conserva la facultad de mutación del dueño canónico de Presupuestos, que en la base inspeccionada exige superadmin. Para activar el piloto se verifica el UUID del patrón Sports en COI, usuarios activos autorizados por etapa mediante `PAYROLL_COI_SPORTS_SCOPE` y los UUID de proyectos mediante `PAYROLL_COI_SPORTS_BUDGET_PROJECT_IDS`. Los roles existentes y los catálogos de accesos no reciben cambios.
- La migración en producción corresponde al dueño de esquema tras verificar presupuestos y nómina instalados. Las tablas de evidencia requieren `SELECT` e `INSERT` para el rol de ejecución, con las modificaciones posteriores controladas por los dueños correspondientes. La primera UAT requiere un periodo abierto, catálogo vigente, destinos autorizados y aprobación expresa del archivo a procesar.
- Antes de la primera escritura real puede revertirse el release del piloto. Después de la primera póliza real, retirar escritura conservando el lector presupuestal y ambas guardas de duplicados. Volver a un lector anterior ya no interpretaría correctamente el origen ni sus constancias. Se preserva la evidencia y se corrigen operaciones mediante conciliación autorizada.
- **Canon unchanged.** El flujo usa los dueños existentes de Contabilidad y Presupuestos, con confirmaciones explícitas y evidencia, y conserva la separación entre registro, aplicación, pago y aceptación de negocio.

## Revisión del PR #549

Se incorporaron tres correcciones de revisión dentro de la historia aprobada. El recibo conserva la descripción confirmada y el editor general de COI protege su cabecera. La proyección presupuestal preserva el gasto aplicado cuando el catálogo cambia un código. El reintento exacto recupera la constancia de la aplicación anterior aunque otros movimientos hayan actualizado el real de la misma partida.

Se verificaron 33 pruebas de Contabilidad y rutas y 5 pruebas de Presupuestos con PostgreSQL desechable. Los casos añadidos cubren edición genérica, alteración de la descripción, cambio posterior de cuenta y recuperación del recibo con cambios posteriores en el real.

## Bloqueo de dependencias del PR #549

El 11 de diciembre de 2026 se reprodujeron en el PR cuatro avisos nuevos de `orjson` que también bloquearon `main`. ChromaDB era una dependencia declarada sin consumidores en el código de SamChat. Se retiró de `requirements.txt` y `requirements-runtime.txt`, junto con sus cuatro excepciones en `.github/workflows/test.yml`. La política se documenta en `docs/engineering/pr-quality-gates.md`.

`pip-audit --requirement` pasó con ambos manifiestos sin excepciones. En ambas resoluciones estuvieron ausentes `chromadb` y `orjson`. Pasaron las 13 pruebas de `test_pr_quality_gate_contract.py`, las verificaciones de contrato de CI y empaquetado, y las guardas de registro y regresiones. El cambio afecta las instalaciones nuevas. Un entorno Python ya instalado conserva su inventario hasta que se reconstruye.

La primera ejecución de Browser UX detectó una referencia residual en `src/samchat_devnous.egg-info/requires.txt`. Los trabajos ponen `src` en `PYTHONPATH`, por lo que `pip check` lee ese metadato. Se retiró exclusivamente la declaración de ChromaDB y se verificó que el error correspondiente desaparece.

**Canon unchanged.** La revisión retira excepciones obsoletas de una dependencia sin uso. Se conserva el requisito de aprobar las auditorías de dependencias y de código en CI.
