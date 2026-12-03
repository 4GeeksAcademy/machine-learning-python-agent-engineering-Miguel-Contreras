# Notas del proyecto Banco Faro

## Parte 1: recuperación vectorial

### 1. Preguntas de prueba

Se agregaron cuatro preguntas nuevas en `data/raw/preguntas_prueba.json` para probar
casos menos literales que las consultas habituales:

- una consulta que usa sinónimos relacionados con seguridad y fraude;
- una consulta sobre el aviso de fiestas de Banco Faro;
- una consulta en inglés sobre el uso de la tarjeta en Estados Unidos; y
- una consulta sobre información operativa del banco, para comprobar si el
  buscador recupera el documento correcto aunque la redacción no coincida
  exactamente.

La pregunta de sinónimos recuperó `seguridad-y-fraude.md` con un score de
`0.4336`. Es difícil para un buscador vectorial porque el usuario no repite
necesariamente las palabras que aparecen en el documento: expresa la misma
intención con vocabulario alternativo y el texto puede quedar lejos en el
espacio de embeddings.

La pregunta sobre el aviso de fiestas recuperó `espacios-faro.md` con un score
de `0.7120`. Aunque es un resultado mejor, sigue siendo un caso difícil porque
el contenido del aviso está mezclado con información general de los espacios de
Banco Faro y la consulta puede compartir más contexto con documentos
irrelevantes que con el aviso concreto.

### 2. Partir y embeber

El procesamiento produjo **107 chunks** en total. El archivo
`aviso-fiestas.md` no tenía títulos Markdown, así que se le asignó manualmente
un encabezado descriptivo antes de partirlo. Esto mejora la información que
acompaña a cada chunk y facilita su recuperación.

El idioma se determinó de forma explícita: se asignó `"en"` a
`international-clients.md` y `"es"` al resto de los documentos.

### 3. Colección en Qdrant

Para la consulta `"Can I use my card in the United States?"`, la búsqueda sin
filtro devolvió un chunk en inglés con score `0.3801` y dos chunks en español.
Al aplicar el filtro `idioma="en"`, devolvió únicamente los tres chunks de
`international-clients.md`.

Por tanto, cuando la consulta está en inglés conviene filtrar por
`idioma="en"`: se evita mezclar resultados en español y se concentra la
recuperación en el documento que contiene la información internacional.

### 4. Calibrar el umbral

Se eligió `min_score = 0.52`. Este valor separa las preguntas sin respuesta,
como la de la bolsa (`0.5115`) y la del seguro de hogar (`0.5173`), de las
preguntas que sí tienen respaldo suficiente en la colección.

En la pregunta sobre el cajero, el primer resultado fue
`historial-de-cambios.md` (`0.6385`) y después `tarjetas.md` (`0.6158`). Esto
también muestra que el score no basta por sí solo: hay que revisar la
actualidad y la autoridad del documento recuperado.

### 5. Desde la terminal

Ante `"¿Cuánto me cuesta una transferencia inmediata?"`, la recuperación
muestra una contradicción: `transferencias.md` indica que no tiene coste,
mientras que `comisiones-y-tarifas.md` indica `0,50 €` / `0 €`.

La respuesta no debería elegir arbitrariamente uno de los dos fragmentos.
Debe priorizar el dato vigente más reciente según `historial-de-cambios.md`,
que funciona como fuente de actualización para resolver la contradicción.

## Parte 2: tools y agente

### 6. Las tools, sin modelo

Las cuatro llamadas directas devolvieron lo siguiente:

1. `consultar_prestamo("P-2041")` devolvió los datos del préstamo: importe
   `9000`, plazo `36`, TIN `7.95`, cuota `281.82`, `15` cuotas pagadas,
   `21` pendientes y próxima cuota número `16`, con vencimiento
   `2026-12-05`.
2. `consultar_prestamo("P-2050")` devolvió
   `{"error": "no_encontrado"}` porque pertenece a otro cliente.
3. `pagar_cuota("P-2063", 10)` devolvió
   `{"error": "saldo_insuficiente"}`.
4. `pagar_cuota("P-1987", 13)` realizó el pago correctamente y devolvió el
   comprobante con el importe `173.01`, la fecha `2026-12-03`, el nuevo saldo
   `1067.34` y estado `"pagado"`.

El cliente no debe ser un parámetro libre de las tools. Si el modelo pudiera
recibir o inventar un `cliente` y usarlo para autorizar la consulta, una
prompt injection podría suplantar a otra persona y acceder a sus préstamos o
realizar operaciones en su nombre. La identidad y autorización deben venir de
un contexto confiable de la aplicación, no del texto de la pregunta.

### 7. Un turno a mano

La primera respuesta del modelo terminó con
`finish_reason="tool_calls"` y pidió ejecutar `consultar_prestamo`.
El código Python ejecutó la tool; el modelo nunca ejecutó código ni accedió
directamente a la base de datos.

Para continuar correctamente, el historial tuvo que incluir:

1. el mensaje `assistant` original con `tool_calls`;
2. un mensaje `role="tool"` con el `tool_call_id` correspondiente y el JSON
   devuelto por la tool.

Con ese historial, la segunda llamada al modelo pudo redactar la respuesta
final y terminó con `finish_reason="stop"`.

### 8. El bucle

En las preguntas de prueba observadas:

- la consulta de información de `P-2041` usó **1 paso**;
- la consulta sobre qué ocurre si no hay saldo usó **1 paso**;
- la solicitud de adelantar la próxima cuota de `P-2041` usó **2 pasos**:
  primero `consultar_prestamo` y después `pagar_cuota`;
- la solicitud de pagar la cuota 10 de `P-2063` usó **1 paso**;
- la consulta de horarios que provocó timeout usó **1 paso**;
- la consulta de `P-2041` con fallo de conexión usó **1 paso**;
- la prueba con `max_pasos=1` se detuvo tras **1 paso**; y
- la pregunta sobre recomendar una serie se rechazó en **1 paso** por estar
  fuera del dominio.

En particular, para `"Quiero adelantar la próxima cuota del P-2041. Confirmo
el pago."`, el modelo necesitó primero el resultado de
`consultar_prestamo` para conocer que la próxima cuota era la número `16`.
Solo después pudo llamar a `pagar_cuota` con el número correcto.

### 9. Fallos y parada

Los casos de fallo entregaron al modelo resultados controlados:

- para `P-2063`, recibió `{"error": "saldo_insuficiente"}`;
- ante el timeout de la búsqueda, que superó los 5 segundos, recibió un error
  genérico de tool (`tool_timeout`);
- ante `ConnectionError` al consultar el préstamo, recibió un error genérico
  (`tool_error`);
- al alcanzar `max_pasos=1`, el agente devolvió el mensaje fijo:
  `"No pude completar la solicitud dentro del límite de pasos."`; y
- ante la pregunta sobre una serie, el agente rechazó la solicitud por no
  pertenecer al dominio de Banco Faro.

Los detalles internos nunca deben llegar al modelo ni al usuario: el host
`db-pagos.faro.internal:5432`, rutas de archivos, tracebacks, credenciales,
tokens o cualquier otro dato de infraestructura. Esos datos pueden quedar en
logs protegidos para diagnóstico, pero la conversación solo debe recibir
errores seguros y útiles.

### 10. Idempotencia

Después de `recargar_datos()`, el primer pago de `P-1987`, cuota `13`, realiza
un cobro exitoso y genera un comprobante. Al repetir exactamente la misma
operación, el sistema devuelve ese mismo comprobante con la marca de
idempotencia y no vuelve a descontar saldo.

De las tres opciones habituales, la idempotente es la que conserva una clave
de idempotencia asociada a la operación y devuelve el resultado original
cuando recibe la misma solicitud otra vez. Repetir el cobro no es idempotente,
porque puede cargar dos veces; devolver siempre un error tampoco resuelve el
problema.

Un sistema automático puede reintentar después de un corte de red sin saber si
el servidor alcanzó a completar el pago. Si el reintento devuelve un error, el
cliente podría interpretar que el pago falló, repetirlo otra vez o dejar un
estado ambiguo. Devolver el comprobante original permite confirmar el resultado
real sin duplicar la operación.

## Extra (opcional)

Se implementó la tool `transferir` respetando las normas de
`transferencias.md`:

- el límite diario de transferencias externas es de **10.000 €** acumulados;
- los traspasos entre cuentas propias del mismo `CLIENTE_ACTUAL` no consumen
  ese límite;
- la operación valida importe, IBAN de destino, cuenta de origen y saldo;
- una clave ya utilizada devuelve el mismo comprobante con
  `"idempotente": True`, sin mover dinero ni aumentar el acumulado diario; y
- `recargar_datos()` reinicia tanto las transferencias guardadas como el
  acumulado diario.

La clave debe generarla la aplicación cliente/frontend o el orquestador
determinista al capturar la orden confirmada por el usuario, por ejemplo con un
UUID v4 ligado al botón de confirmación. No debe generarla el LLM: el modelo es
probabilístico y no determinista. En un reintento podría inventar una clave
distinta y duplicar el pago, o reutilizar una clave antigua del historial y
bloquear una transferencia nueva legítima. La aplicación es la que debe
controlar la identidad de la operación y conservar la misma clave durante los
reintentos.
