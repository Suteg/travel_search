# Viajante ×100 · Misión de ingeniería persistente

Trabaja en la raíz del repositorio de Viajante. Empieza ahora. Tienes autorización para investigar, implementar, probar y corregir localmente. Habla conmigo en español y conserva el inglés del producto. Quiero una herramienta que permita a un agente investigar miles de combinaciones de viaje, contrastar precios verificables y devolver opciones útiles con pocas llamadas. Cada ciclo debe acabar en una mejora comprobada o en evidencia de por qué se descartó una hipótesis.

## Cómo trabajar

Usa $astra-persistent-mode para la misión, $astra-overnight solo dentro de experimentos locales de una métrica y $astra-verify-done para cerrar cada hito. Referencia fijada en https://github.com/51bodila/101-percent-of-astra-6.3/tree/9a169a78d07850f09da5a276dd472f3ea27cb02a/skills . Si no están instaladas, sigue el procedimiento completo de este documento. No instales perfiles ni cambies la configuración global. No necesitas otros agentes.

Presupuesto propuesto de esta ejecución: hasta 8 horas o 200.000 tokens generados si hay contador, lo que ocurra antes. Reserva el último 10 % para integrar y verificar. El presupuesto es un techo, nunca una obligación de consumirlo. No programes otra ejecución. Si el entorno interrumpe el trabajo, deja una continuación exacta. Al reanudar, lee el estado y comprueba el disco antes de decidir por dónde seguir.

1. Lee AGENTS.md, AGENT-MAP.md, PRODUCT.md, docs/usage.md, docs/architecture.md y los contratos y pruebas de lo que toques. Comprueba git status, versiones reales de CLI, biblioteca y MCP, y posibles procesos activos. Hay trabajo local previo de hoteles, vuelos y telemetría. Consérvalo íntegro. Nunca limpies, guardes en stash, reviertas o incluyas cambios ajenos en tus commits. No edites README.md. Sin push, publicación, despliegue, reservas, pagos, altas de cuentas ni uso de credenciales privadas.
2. Usa runs/viajante-x100/ para ESTADO.md, PLAN.md, results.tsv, run.log y el informe. No sobrescribas PROMPT.md. Para datos privados y volcados usa el directorio de estado de Viajante. Consulta los diagnósticos locales si están disponibles. Son evidencia histórica, nunca precios actuales ni material para subir al repositorio.
3. En los primeros 20 minutos escribe un plan de una página, fija la línea base y reproduce una consulta de extremo a extremo. Acto seguido implementa. No te quedes esperando aprobación del plan. Haz que el primer incremento útil llegue a una interfaz real antes de construir abstracciones para el resto.
4. Si el árbol está limpio, puedes usar una rama local nueva para experimentar. Con cambios previos, mide sobre el árbol actual y conserva parches incrementales privados, tomando una instantánea de cada archivo antes de tocarlo. Solo revierte tu propio cambio si el archivo sigue exactamente como lo dejaste. No ejecutes reset, clean ni restauraciones globales.

## Objetivos y prueba de éxito

Elige el siguiente trabajo por impacto para el viajero, con fiabilidad y cobertura por delante de velocidad. ×100 es la meta de escala. No prometas multiplicar cada métrica. Lleva un registro separado de cada objetivo y su denominador.

### A. Búsqueda masiva y reanudable

Construye una búsqueda por lotes que acepte listas de orígenes, destinos, ventanas de fechas, duraciones, ocupación, filtros, proveedores y presupuesto. Primero muestra cuántas combinaciones son válidas, duplicadas y descartadas y el intervalo estimado de peticiones. Permite ejecutar por olas, cancelar, guardar y continuar con la misma identidad de consulta, versión de esquema y vigencia. Mantén un solo trabajo activo por proceso, las pausas compartidas y los límites por proveedor. Evita reservar toda la matriz en memoria.

Prueba reproducible sin red: 10 orígenes × 20 destinos distintos × 31 salidas × 3 duraciones = 18.600 combinaciones antes de filtros. Repite el lote con duplicados y simula corte al 37 %, vencimiento de precios, cancelación y bloqueo. Exige cero pérdidas, cero dobles envíos evitables y cero precios inventados. Modela aparte las peticiones cuyo envío quedó incierto. Compara los resultados completos con una ejecución simple de referencia. Ensaya al menos 100 veces el tamaño del lote de referencia y publica los tamaños exactos. Distingue planificar, resolver con datos grabados y consultar en vivo. Nunca envíes esa matriz a proveedores reales.

### B. Más fuentes independientes

Investiga al menos seis candidatos y entrega como objetivo dos integraciones nuevas de extremo a extremo, una para vuelos y otra para alojamientos. Prioriza APIs documentadas, fuentes públicas permitidas, proveedores directos y formatos de importación reproducibles. Considera trenes, autobuses, traslados y aeropuertos alternativos como siguiente expansión. Para cada candidato registra documentación primaria, alcance geográfico, acceso, cuotas, licencias, actualización, coste, moneda, impuestos, ocupación y enlaces. Descarta rápidamente las integraciones inviables y prueba la siguiente.

Una segunda vista de Google, otro orden, un espejo o un enlace de afiliado no cuentan como fuente independiente. Una API sin credenciales verificadas queda pendiente. Una importación local se etiqueta como tal. Solo cuenta como fuente operativa aquella que devuelva datos reales por la interfaz normal con evidencia de origen, prueba de contrato y manejo de errores. Si es imposible llegar a dos, documenta cada impedimento y completa las demás áreas. Nada de eludir bloqueos, automatizar desafíos ni contratar servicios.

### C. Más información que permita decidir

Conserva por oferta proveedor, hora de consulta, antigüedad, moneda, alcance del precio, viajeros, impuestos conocidos, restricciones y enlace con su nivel de precisión. En vuelos añade, si hay evidencia, segmentos, operador real, terminal, horarios locales y UTC, cambios de aeropuerto, escalas nocturnas, equipaje, clase y protección de conexión. En alojamientos incluye total de estancia, gastos obligatorios, ocupación consultada y acreditada, habitaciones, camas, cancelación y plazo, régimen, dirección, coordenadas y distancia al punto pedido. Los campos ausentes permanecen desconocidos. Distingue tarifa observada, cálculo derivado y condición por verificar.

Unifica identidades sin perder las ofertas originales. El mismo vuelo vendido por varios proveedores conserva sus condiciones y precios. No fusiones alojamientos por similitud de título únicamente. Un enlace de búsqueda, una ida seleccionada y una reserva exacta son tres evidencias diferentes.

### D. Comparativas componibles

Implementa matrices por ruta, proveedor, fecha, duración y ocupación. Incluye diferencias absolutas y porcentuales con referencia explícita, alternativas no dominadas por precio, tiempo y escalas, y coste conjunto solo con componentes compatibles. Separa monedas, impuestos desconocidos, tarifas por persona o por grupo, billetes independientes, condiciones de devolución y ocupaciones distintas. No conviertas divisas. Nunca presentes la suma de dos idas como tarifa de ida y vuelta. Respeta las restricciones de Skiplagged y los contratos de split tickets.

Entrega pruebas donde la opción aparentemente más barata pierde al comprobar ocupación o gastos, donde dos proveedores discrepan y donde una opción más rápida cuesta más. La salida debe permitir inspeccionar la evidencia de cada celda. Mantén los resultados como datos, sin redactar recomendaciones nuevas.

### E. Velocidad, coste y utilidad para agentes

Mide tiempo hasta la primera oferta útil, p50 y p95 total, combinaciones válidas por segundo, memoria máxima, bytes transferidos, llamadas por consulta, resultados únicos, cobertura con precio, fallos, bloqueos y tamaño de respuesta MCP. Separa caché fría, caliente, repetición offline y red real. Reporta la muestra. Objetivos experimentales: duplicar el rendimiento offline, reducir un 50 % las solicitudes redundantes y reducir un 50 % los bytes de una respuesta resumida recuperable sin perder evidencia. Si el valor base es cero, informa el valor absoluto.

Optimiza primero la eliminación de trabajo repetido, planificación por presupuesto, lectura incremental, reutilización de parseos, índices, caché exacta, paginación estable y recuperación por identificador. No aceleres aumentando tráfico ni reduciendo cobertura. El benchmark del proyecto controla regresiones y no mide la latencia de los proveedores. No cambies score_ms ni bench-baseline.json.

Expón capacidades coherentes en Python, CLI y MCP. Reutiliza primitivas existentes antes de crear herramientas nuevas. Para lotes grandes, devuelve una primera página pequeña, progreso, cursores y acceso a la evidencia completa. Conserva campos públicos, esquemas, errores, ayuda, guía y documentación. Prueba llamadas MCP por stdio desde un cliente real y la CLI desde un paquete instalado en un entorno temporal.

## Casos que deben guiar el trabajo

- Repetir una ruta nacional en EUR. Separar carga intermedia, consentimiento, bloqueo, moneda ausente y resultados válidos.
- En una ida y vuelta internacional, reabrir una ida seleccionada y comprobar que el regreso y el precio pertenecen al paquete. Nunca presentar un enlace que abre la portada como reserva.
- Probar rutas de baja frecuencia. Comparar paquete y billetes independientes solo con elección explícita. Conservar fallos de cada tramo. Comprobar escalas con margen y protección visibles.
- Calendario intercontinental de dos adultos, 31 salidas y 14 noches. Reproducir offline 29 errores y 2 vacíos. Ninguna búsqueda fallida puede figurar como cobertura completa.
- Doce ubicaciones de esquí. Adultos 2 y 6, una y dos habitaciones, vivienda completa, cancelación y radio. Incluir nombres con guiones, tildes y homónimos. Distinguir centro, remonte, distancia a pie y acceso esquiando. Contrastar la ocupación que devuelve realmente la fuente.
- Añade casos inéditos en otros continentes, monedas y zonas horarias. Reserva un conjunto de control sin usarlo para ajustar el código. Si las fechas históricas han caducado, conserva la reproducción offline y usa fechas futuras documentadas en las pruebas vivas.

## Bucle obligatorio

Mientras quede presupuesto y trabajo útil autorizado:

1. Lee ESTADO.md y el último resultado. Selecciona un problema reproducible o una capacidad ausente. Declara hipótesis, métrica principal, dirección de mejora, comando exacto, umbral y controles que no pueden empeorar.
2. Crea antes del cambio una prueba que pueda fallar. Para rendimiento, crea un comando offline que imprima una sola métrica numérica y congela su código, datos y prueba de referencia con hashes. Mide cinco ejecuciones o más con la misma carga y condiciones. Si cambia el evaluador por un defecto, abre una serie nueva y vuelve a medir ambos estados.
3. Implementa una idea acotada. Para optimización apunta a cinco minutos por ensayo y limita el comando experimental a diez. Para integraciones divide el trabajo en hitos verificables. Ejecuta las pruebas afectadas y examina resultados reales, incluidos errores y casos negativos.
4. Conserva el cambio si cumple el criterio y no rompe contratos. Descártalo si empeora la calidad o la mejora queda dentro del ruido. Ante un fallo investiga el motivo. Después de dos intentos con la misma causa cambia de estrategia. No repitas una petición bloqueada. Usa trabajo offline o una fuente independiente mientras dure la pausa.
5. Registra en results.tsv fecha, ID, hipótesis, commit o parche, comando, métrica, unidad, base, resultado, duración, muestra, estado keep/discard/crash/blocked y motivo. Guarda en ESTADO.md la mejor versión, pruebas pendientes, presupuesto restante, impedimentos concretos y próxima acción. Sigue inmediatamente con ella.
6. Cada tres ciclos revisa si la mejora llega al usuario por la interfaz normal. Cada hito debe incluir una demostración reproducible. Informa en español cada minuto aproximadamente cuando haya avances. No cierres el turno para comunicar progreso ni preguntes si debes continuar.

Para verificaciones vivas establece un presupuesto conservador por proveedor, contabiliza peticiones físicas y evita interferir con otros procesos. Detén esa fuente en el primer bloqueo y respeta Retry-After, los límites del proyecto y las condiciones del servicio. No lances calendarios completos ni pruebas de carga en vivo. Nunca desactives protecciones, alteres cookies de consentimiento, fuerces proveedores distintos de los pedidos o envíes datos privados a terceros.

## Cierre

No cierres por tener un plan, una suite verde, un primer resultado útil o una fuente bloqueada. Termina cuando todos los objetivos estén acreditados, se agote el presupuesto o cada tarea pendiente tenga un impedimento concreto sin alternativa autorizada. Si queda una mejora independiente que puedes implementar o verificar dentro del presupuesto, hazla ahora.

En cada hito importante y al final ejecuta los controles aplicables del repositorio. Antes de entregar:

    uv sync --locked
    uv run --locked python -m unittest discover -s tests -v
    uv run --locked ruff check src tests scripts
    uv run --locked mypy
    uv run --locked viajante bench
    git diff --check

Revisa el diff, la compatibilidad con los cambios locales previos, las pruebas omitidas y el paquete final. No debilites pruebas para pasar. Entrega los comandos y resultados, una tabla antes/después, fuentes operativas y pendientes, coste observado, ejemplos CLI/MCP listos para copiar, logs saneados y límites reales. Clasifica cada objetivo como cumplido, parcial, bloqueado o sin verificar. Si queda trabajo, deja en ESTADO.md el comando exacto que retoma el primer punto pendiente, sin afirmar que el proceso sigue activo.
