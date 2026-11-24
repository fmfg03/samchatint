# Captura de Copa Telmex 2026 con elegibilidad pendiente

El alcance funcional y la especificación técnica quedaron aprobados el
24 de noviembre de 2026. La migración, la configuración y la captura real
se verifican de forma independiente.

## Contrato

La edición `47bcc601-929a-4a8a-9005-99f10ee1aa58` admite una facultad técnica
acotada a un operador y al conjunto exacto de fuentes autorizado. Una corrida
solo registra identidades cotejadas en el padrón `copa-telmex-2026` y conserva
las incidencias pendientes. Un campo ausente se mantiene vacío. No se atribuye
revisión humana individual ni se acredita elegibilidad con esta carga.

1. La configuración privada habilita `capture_only_enabled` en los procesos
   de flujo, emisor y escritor. La migración instala fronteras cerradas por
   defecto. El propietario instala únicamente los permisos tipados que requiere
   cada proceso y acredita la facultad de la cuenta y las huellas de fuente.
2. El proceso de flujo valida localmente los manifiestos y reabre los PDF para
   cotejar hashes, páginas y referencias. La opción `--check --stage-capture-only`
   calcula la huella para la acreditación. Sin `--check` guarda el conjunto
   inmutable, vinculado a la facultad exacta. Esta acción no guarda equipos.
3. En `/registration-review-batches/operational/{run_id}` el operador autenticado
   ve el tamaño y la huella de la corrida. Firma con la passkey inscrita,
   una vez por corrida. El emisor independiente verifica la afirmación real,
   el actor, el alcance y la vigencia y registra el consentimiento. La
   revocación evita las transacciones posteriores.
4. La operación privada `--execute-capture-only RUN` del escritor revalida
   la autorización y guarda cada cédula, sus personas y su resultado en una
   transacción. En un reintento recupera las filas previamente confirmadas.
   Las coincidencias exactas y ambiguas quedan registradas sin altas repetidas.
5. El reporte vivo lee el padrón persistido en PostgreSQL, muestra los
   pendientes con los permisos de edición y estado existentes y conserva
   separado el subconjunto habilitado.

## Activación y reversión

Antes del despliegue se conserva un respaldo operativo y se ensaya el escritor
con PostgreSQL aislado. Se valida que el catálogo y las funciones de V2/V3
conservan su contrato, que los roles públicos no pueden insertar y que las
recepciones nuevas no habilitan equipos o personas.

Para detener una carga se revoca la autorización y se deshabilita la modalidad.
Se conservan los registros y los recibos ya confirmados. Una reversión de
esquema se limita a instalaciones sin datos capturados mediante esta modalidad.
