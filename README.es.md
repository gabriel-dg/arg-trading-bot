# arg-trading-bot

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

[English](README.md) | Español

Un bot de trading educativo e independiente del broker para el mercado argentino
(acciones y CEDEARs de BYMA). Corre en **modo paper por defecto**: un mercado
sintético determinista, sin red, sin cuenta y sin credenciales.

Este proyecto se comparte para quien quiera entrar en el trading algorítmico en el
mercado argentino y aprender cómo se arma un bot de este tipo: adaptadores de broker,
conciliación de órdenes, sesiones de mercado, límites de riesgo y una estrategia de
ejemplo. No publica resultados de trading ni afirma que la estrategia funcione; es un
punto de partida para leer, correr, cuestionar y mejorar.

> **Esto no es asesoramiento financiero. El uso es bajo tu propio riesgo.** Este es un
> proyecto de aprendizaje. Nada en este repositorio es una recomendación de compra o
> venta de ningún instrumento. Operar implica riesgo de pérdida; los resultados pasados
> o simulados no garantizan resultados futuros. Quien use este código es el único
> responsable de lo que haga con él, sobre todo en modo live.
>
> **No está afiliado, respaldado ni patrocinado por InvertirOnline (IOL), BYMA ni
> ningún broker.** IOL se menciona solo para describir el primer adaptador de broker.
> Todas las marcas pertenecen a sus dueños.

## Inicio rápido (modo paper, menos de 5 minutos)

Requiere Python 3.10+.

```bash
git clone https://github.com/gabriel-dg/arg-trading-bot.git
cd arg-trading-bot
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

argbot paper --out paper-run      # 3 sesiones simuladas, alrededor de un minuto
```

Se obtiene un informe JSON (órdenes, ejecuciones, posiciones abiertas, equity
marcado) y el estado durable completo en `paper-run/`. Se pueden probar otras
semillas y duraciones:

```bash
argbot paper --out paper-run-2 --days 5 --seed 42
argbot watch-positions --state-dir paper-run --once
argbot monitor --state-dir paper-run --once --dry-run --as-of-heartbeat
argbot check-config --config configs/examples/strategy.example.json
pytest -q                         # suite de pruebas offline
```

Las ejecuciones en paper son optimistas (una orden limit se ejecuta por completo en
su precio limit en cuanto el libro lo alcanza). El modo paper sirve para entender la
mecánica, no para estimar retornos.

## Qué hay adentro

```
argbot/
  brokers/
    base.py        protocolos Broker + MarketData, OrderView, AccountView
    paper.py       SyntheticExchange, PaperBroker, PaperMarket (por defecto)
    iol/           adaptador IOL: auth, cliente, lectores de órdenes/cuenta, datos de mercado, presupuesto (v2, heredada);
                   iolapi*.py, el adaptador por defecto, para la API nueva de IOL, con un simulador offline
  execution.py     libro durable de órdenes, conciliación antes de cada envío, nunca reenvía
  strategy/
    rules.py       reglas puras de entrada y stop (la estrategia de ejemplo)
    candidate.py   sesiones, cotizaciones, límites de riesgo, entradas, stops, recuperación
    daily.py       indicadores diarios (EMA, ATR, caída desde el máximo reciente)
  market.py        validación de cotizaciones e historia diaria, independiente del broker
  exchange.py      calendario de feriados de BCBA y helpers para contar ruedas
  sessions.py      días hábiles de BYMA (calendario de feriados revisado)
  lab/             investigación offline: replay y comparación de perfiles sobre datos CSV
  watch_positions.py  tablero de posiciones en terminal, solo lectura (estado local)
  agents/          monitor técnico y asesor sombra opcionales (apagados por defecto, solo observan)
  files.py         lecturas locales breves y compartidas para los observadores
  live.py          ejecutor live con habilitación explícita (IOL)
configs/examples/  configuración de estrategia de ejemplo y una lista de tickers de ejemplo
examples/          datasets sintéticos para el laboratorio
tests/             pruebas offline (fixtures sintéticos, símbolos de relleno)
```

## Por dónde empezar

Para ver cómo está armado el bot, conviene leer estos archivos en este orden:

1. `argbot/brokers/base.py`: los contratos `Broker` y `MarketData`, y la forma canónica de una cotización.
2. `argbot/brokers/paper.py`: la implementación por defecto, un mercado sintético en el mismo proceso y sin red.
3. `argbot/execution.py`: el libro durable de órdenes. Concilia la cuenta antes de cada envío y nunca reenvía una orden ya mandada.
4. `argbot/strategy/rules.py`: las reglas puras de entrada y stop de la estrategia de ejemplo, sin I/O de broker.
5. `argbot/strategy/candidate.py`: el loop de sesión que conecta esas reglas con cotizaciones, límites de riesgo, entradas, stops y recuperación.
6. `argbot/cli.py` y `argbot/paper_session.py`: cómo arranca una corrida paper. `argbot/live.py` es el camino live, con habilitación explícita.

`argbot/brokers/iol/` es el primer adaptador real de broker. Se lee mejor cuando ya están claros los contratos y el camino paper.

## La estrategia de ejemplo

La estrategia configurada es un ejemplo entre muchos que se pueden armar cambiando
parámetros o escribiendo reglas nuevas. Cada número en
`configs/examples/strategy.example.json` es una ilustración genérica, no un valor
ajustado ni recomendado.

El ejemplo es una estrategia swing, de compra en el retroceso (buy-the-pullback):

1. **Candidatos**: acciones cuyo último cierre está al menos `caida_umbral` (umbral de caída) por debajo de su máximo de
   las últimas `caida_lookback` (ventana de la caída) ruedas, ordenadas por el tamaño de esa caída.
   La lista corta la arma `filtro_candidatos` (filtro de candidatos).
2. **Entrada**: solo en ventanas fijas de entrada (`entry_windows`, antes de `entry_cutoff`), cuando
   el precio está en la parte baja del rango del día (`mec_rango_dia_max`, posición máxima en el rango del día)
   y en o por debajo del VWAP del día (`mec_vwap_max`, desvío máximo respecto del VWAP). Las compras limit pasivas en el bid son opcionales (`compra_pasiva`, compra pasiva).
   `vwap_filtro_pct` (filtro de VWAP) también puede sacar de la lista corta a los nombres que ya se extendieron por encima del VWAP.
3. **Tamaño y riesgo**: como máximo `max_capital_pct` del capital por posición, como máximo
   `max_concurrent` posiciones, un tope de exposición total, un freno de pérdida diaria, un tope
   opcional por sector y un factor de régimen (`regimen_umbral`, umbral de régimen; `regimen_factor`, factor de régimen)
   que achica las posiciones nuevas cuando pocas acciones locales están en tendencia alcista diaria (los CEDEARs quedan afuera de ese breadth).
4. **Salidas**: un stop de protección a `stop_atr_mult` ATR diarios por debajo de la entrada, después un
   stop trailing tipo chandelier, un tope (`trail_giveback_max`) a cuánto puede retroceder el precio desde el
   máximo de la posición, un stop que sube cuando el precio se alejó una distancia fija por encima de la
   entrada (`lock_ganador_umbral`, umbral del lock ganador; `lock_ganador_frac`, fracción del lock ganador),
   confirmaciones opcionales del stop en sondeos consecutivos (`stop_confirm_polls`), y
   una "fase 1" opcional (`stop_fase1_ruedas`, ruedas de fase 1) en la que solo corre el stop de protección durante las primeras ruedas.

Las claves de configuración están en castellano cuando vienen del vocabulario original de trading; las demás siguen en inglés. La traducción aparece entre paréntesis la primera vez que se usa una clave en castellano, y en las tablas de abajo.

### Claves operativas

| Key | English meaning | Qué hace |
| --- | --- | --- |
| `schema` | schema version | Tiene que ser `1`. Identifica esta forma de configuración. |
| `status` | publication status | En el ejemplo es `candidate_not_authorized_for_live`. También se acepta `synthetic` (el modo paper lo asigna). |
| `broker_order_timezone` | broker order timezone | Zona horaria usada para interpretar marcas de tiempo naive en el detalle de órdenes del broker. Solo se acepta `America/Argentina/Buenos_Aires`. |
| `account_id` | account identity | Tiene que ser la identidad de tu cuenta, y es la clave del lease de la cuenta. Cómo se controla depende de la API (ver [La API nueva de IOL](#la-api-nueva-de-iol)). En el ejemplo es `null`; es obligatorio en live y el modo paper lo completa. |
| `external_positions` | external positions | Opcional. Instrumentos de la cuenta que el bot no administra (`{"SIMBOLO": cantidad}`), para que la conciliación los acepte. Se lee al crear la carpeta de estado. |
| `assigned_capital` | assigned capital | Capital usado como base para el tamaño de las posiciones y el tope de exposición. En el ejemplo es `null`; es obligatorio en live y el modo paper lo completa. |
| `fee_reserve` | fee reserve | Fracción reservada en cada compra para comisión, derechos de mercado e IVA. Hay que cargarla con el costo total real del broker. |
| `max_exposure_pct` | maximum exposure | Tope de exposición total como fracción del capital de sizing. |
| `max_daily_loss_pct` | maximum daily loss | Freno de pérdida diaria. Las entradas nuevas se detienen cuando el equity marcado cae esta fracción por debajo de la base del día. |
| `universe` | universe | Símbolos que el bot puede operar. |
| `cedears` | CEDEARs | Símbolos CEDEAR del universo. Quedan afuera de la medición de breadth del régimen. |
| `poll_seconds` | poll interval | Segundos entre rondas regulares. |
| `session_end` | session end | Fin de la sesión del bot (ART). Valores aceptados: `17:00` o `18:00`. Si se omite, el fin es `17:00`. |
| `entry_windows` | entry windows | Horarios (ART) en los que se pueden considerar entradas nuevas, cada uno antes de `entry_cutoff`. |
| `entry_cutoff` | entry cutoff | No hay compras nuevas después de esta hora (ART). |
| `max_quote_age_seconds` | maximum quote age | Las cotizaciones más viejas que esto, o "del futuro", se rechazan para entradas nuevas. |
| `managed_quote_age_seconds` | managed quote age | Tope de antigüedad más holgado al administrar posiciones abiertas (stops). Tiene que quedar entre `max_quote_age_seconds` y `poll_seconds`. |
| `max_spread_pct` | maximum spread | Los spreads anchos bloquean entradas, nunca salidas. |
| `max_scale_change_pct` | maximum scale change | Si el último precio difiere del cierre anterior en más que esto, la cotización se trata como un posible split sin ajustar. |
| `http_session_budget` | HTTP session budget | Máximo de pedidos HTTP por sesión, incluidos lecturas, escrituras y autenticación. Está pensado para v2: una rueda con `iolapi` lo duplica. |
| `http_management_reserve` | HTTP management reserve | Parte de ese presupuesto que se reserva para que los pedidos ordinarios de datos de mercado se corten antes, y quede margen para órdenes, lecturas de cuenta y cotizaciones prioritarias. También se duplica con `iolapi`. |
| `broker_api` | broker API | Opcional. La API de IOL que usa `argbot live` durante toda la rueda: `iolapi`, la API nueva de IOL (por defecto, también si falta la clave), o `v2`, la heredada (ver [La API nueva de IOL](#la-api-nueva-de-iol)). Cualquier otro valor se rechaza. El modo paper no la usa. Es la única clave que el hash de configuración ignora, así que un estado existente puede cambiarla, pero solo entre ruedas, sin órdenes abiertas y sin posiciones, y solo con la clave escrita de forma explícita: un estado que operó con v2 no arranca mientras falte la clave (ver [La API nueva de IOL](#la-api-nueva-de-iol)). |
| `count_trades_from_shares` | trade count from shares | Opcional, apagada salvo `true`, y solo se acepta con `iolapi` (se rechaza con `"broker_api": "v2"`). La API nueva no informa cantidad de operaciones; con esta opción, las acciones negociadas ocupan su lugar. A diferencia de `broker_api`, forma parte del hash de configuración: agregar la clave, aunque sea con `false`, o cambiarla requiere una carpeta de estado nueva. |
| `advisor.capture_enabled` | advisor capture | Opcional, apagada salvo `true`. En cada ventana de entrada el bot además escribe en su propio archivo de estado un lote para un asesor sombra opcional: los símbolos candidatos con cuatro rasgos cada uno (caída, rango del día, precio contra VWAP, spread), más los excluidos y los elegidos por la regla; sin datos de cuenta. Sin red, sin modelo y sin cambios en las órdenes. Agregar el bloque, aunque sea con `false`, cambia el hash de configuración, así que definilo al crear la carpeta de estado. |

### Claves de la estrategia

Estas viven dentro del objeto `strategy`.

| Key | English meaning | Qué hace |
| --- | --- | --- |
| `max_capital_pct` | maximum capital per position | Máxima parte del capital del día para cada posición nueva, antes del factor de régimen. |
| `max_concurrent` | maximum concurrent positions | Máximo de posiciones abiertas (más compras en vuelo) al mismo tiempo. |
| `sizing_overshoot_max` | sizing overshoot | El candidato publicado solo acepta `1.0`, que significa que el tamaño se redondea hacia abajo a acciones enteras. |
| `filtro_candidatos` | candidate filter | Cómo se arma la lista corta. El motor puede ordenar por caída (`caida`), exigir tendencia alcista diaria (`bull`), o tomar el universo tal cual (`ninguno`). El validador publicado solo acepta `caida`. |
| `caida_lookback` | drawdown lookback | Ruedas usadas para el máximo de referencia. |
| `caida_umbral` | drawdown threshold | Caída mínima (negativa) del último cierre respecto de ese máximo para que un símbolo califique. |
| `mec_rango_dia_max` | maximum day-range position | En la entrada, el precio tiene que estar como máximo a esta altura del rango [mínimo, máximo] del día (`0.40` es el 40% inferior). |
| `mec_vwap_max` | maximum VWAP deviation | En la entrada, el precio tiene que estar en o por debajo del VWAP por `(1 + esto)`. |
| `vwap_filtro_pct` | VWAP filter | Al armar la lista corta, se descartan los símbolos que ya están esta distancia por encima del VWAP. `<= 0` lo desactiva. No se aplica en la última ventana de entrada. |
| `regimen_umbral` | regime threshold | Si la proporción de acciones locales en tendencia alcista diaria está por debajo de esto, las posiciones nuevas se achican. |
| `regimen_factor` | regime factor | Multiplicador de tamaño cuando el breadth está por debajo de `regimen_umbral`. Con `1.0` el tamaño no cambiaría. |
| `trail_stop_pct` | trailing stop (percent) | Stop trailing de respaldo, como fracción del precio, cuando no hay ATR diario. |
| `trail_atr_mult` | trailing stop (ATR multiple) | Stop trailing tipo chandelier: el máximo desde la entrada menos esta cantidad de ATR diarios. |
| `stop_atr_mult` | protective stop (ATR multiple) | Stop de protección: la entrada menos esta cantidad de ATR diarios. |
| `trail_giveback_max` | maximum give-back from peak | El stop nunca queda más lejos que esta fracción por debajo del máximo de la posición. |
| `lock_ganador_umbral` | winner-lock threshold | Cuando el máximo está al menos esta fracción por encima de la entrada, entra el lock ganador. |
| `lock_ganador_frac` | winner-lock fraction | Fracción de (máximo menos entrada) que el stop pasa a conservar. |
| `stop_confirm_polls` | stop confirmation polls | Sondeos consecutivos por debajo del stop antes de enviar una venta. |
| `stop_fase1_ruedas` | phase-1 sessions | Primeras ruedas después de la entrada en las que solo corre el stop de protección. `0` lo apaga. |
| `compra_pasiva` | passive buy | Si es true, las compras limit se colocan en el bid y no cruzan el spread. |
| `buy_timeout_min` | buy timeout | Minutos después de los cuales se cancela una compra no ejecutada. |
| `sell_timeout_min` | sell timeout | Minutos después de los cuales se cancela una venta no ejecutada. |
| `max_trades_dia` | maximum trades per day | Cuando ya hubo esta cantidad de cierres en el día, se detienen las entradas nuevas. |
| `cooldown_loss_min` | loss cooldown | Minutos durante los cuales un símbolo queda en pausa después de un cierre con pérdida. |

### Particularidades del mercado argentino que contempla

- **Horario de negociación**: la sesión abre a las 10:30 ART y termina en `session_end`,
  que solo acepta `17:00` o `18:00`. El ejemplo usa `18:00`, el cierre vigente de BYMA para
  acciones y CEDEARs a 24 h (conviene chequear el horario de BYMA). La apertura de las 10:30
  y los dos cierres permitidos están fijos en el código (`argbot/strategy/candidate.py`,
  `argbot/live.py`), así que un cambio de horario obliga a editar código. Las compras se
  cancelan 15 minutos antes del cierre; las ventas de stop siguen activas hasta el final.
  Con `17:00`, nadie vigila los stops ni las órdenes abiertas entre las 17:00 y las 18:00,
  aunque el mercado siga operando.
- **Liquidación**: las órdenes se envían a 24 h (T+1). No se usa contado inmediato (CI). El
  libro admite que el broker registre una venta a 48 h o 72 h y que el efectivo llegue más
  tarde.
- **Costos e impuestos**: `fee_reserve` reserva comisión, derechos de mercado e IVA en cada
  compra. Hay que cargarla con el costo total real del broker. Los impuestos (ganancias,
  Bienes Personales) no se modelan.
- **Lotes y unidades**: solo acciones enteras (lote 1 para acciones y CEDEARs); se rechazan las cotizaciones con
  otro tamaño de lote. En la API nueva de IOL (`iolapi`), los instrumentos cuya cantidad
  mínima no es 1 se rechazan de la misma forma.
- **Liquidez**: los spreads anchos (`max_spread_pct`) y el negocio escaso
  (`entry_liquidity`, operaciones por minuto) bloquean entradas, nunca salidas. `entry_liquidity` es
  opcional y no está en la configuración de ejemplo. En `iolapi` (por defecto) con
  `count_trades_from_shares` apagada, las cotizaciones no traen cantidad de operaciones, así
  que un `entry_liquidity` configurado no admite ninguna entrada; `argbot live` y
  `argbot check-config` lo advierten. Su `min_trades_per_minute` acepta como máximo 1000.
- **Tickers**: símbolos de BYMA, como acciones locales y CEDEARs (`cedears`).
- **Feriados**: el calendario de `argbot/exchange.py` y `argbot/sessions.py` está
  **revisado hasta el 18 de noviembre de 2027** (feriados y cierres anunciados durante el
  año). Hay que actualizarlo a mano todos los años con el calendario oficial de BYMA:
  agregar los cierres y después mover `REVIEWED_THROUGH` en `argbot/sessions.py`. Solo se
  agregan días sin negociación. No hay que agregar los días no laborables con fines
  turísticos salvo que BYMA los publique como cerrados: el 7 de diciembre de 2026 BYMA
  operó, sin liquidación, y un cierre falso además rompe la historia de precios de la rueda
  siguiente. Después del 18 de noviembre de 2027 el modo live, el monitor y el asesor se
  niegan a arrancar, igual que una corrida paper que supere esa fecha. Hay que extender el
  calendario antes: si el bot tiene posiciones, sus stops no se vigilan mientras el modo
  live no pueda arrancar.
- **Higiene de datos**: se rechazan las cotizaciones más viejas que `max_quote_age_seconds` o "del futuro";
  la historia diaria necesita 35 ruedas válidas.
- **Eventos corporativos**: a v2 se le pide la historia diaria sin ajustar. En `iolapi` el
  pedido no lo indica, y no se confirmó si su historia viene ajustada. Con historia sin
  ajustar, un split aparece como un salto entre la cotización y el último cierre (`max_scale_change_pct`); se
  **detecta y se bloquea, no se ajusta**: se rechazan las cotizaciones de ese símbolo, así
  que no tiene entradas y su stop no se evalúa sobre el precio inconsistente. Los dividendos
  en efectivo y los cambios de ratio de los CEDEARs tampoco se ajustan y pueden distorsionar
  la caída, el ATR y los stops alrededor de la fecha de corte.

## Agregar un broker (ALyC)

Hay que implementar dos interfaces chicas de `argbot/brokers/base.py`:

- `Broker`: `submit(intent) -> broker_id`, `order(broker_id) -> OrderView`,
  `cancel(broker_id)`, `account() -> AccountView`. Informar **solo** ejecuciones y costos
  **confirmados**; nunca inferir una ejecución a partir de una orden aceptada.
- `MarketData`: `quote(symbol)` con la forma canónica documentada en `base.py`,
  y `history(symbols, session_date, previous_session)`.

`argbot/brokers/paper.py` es el ejemplo completo más chico; `argbot/brokers/iol/` es uno
real. Se aceptan con gusto aportes de otros adaptadores (ver [CONTRIBUTING.md](CONTRIBUTING.md)).
Los adaptadores tienen que respetar los términos de la API de cada broker.

## Laboratorio offline

```bash
argbot lab compare --data examples/synthetic.csv \
  --configs configs/lab/01_reference.json configs/lab/08_combined.json \
  --events examples/synthetic_events.jsonl --out runs/lab-demo
argbot lab validate-settings
argbot lab import-market --help   # convertir CSVs propios de ticks
```

Los datasets incluidos son sintéticos (empresas y eventos de ficción) y no miden
nada sobre mercados reales.

El laboratorio es un **modelo aparte y simplificado**, no la estrategia live, y no tiene
paridad con ella. `lab compare` usa un horario de sesión fijo definido en
`argbot/lab/engine.py` e ignora `entry_windows` y `session_end` de la estrategia;
`configs/bot_settings.json` acepta horarios de entrada solo hasta las 16:40. Los costos
también difieren: alrededor de 0,42% por lado en el laboratorio (0,30% de comisión más
0,05% de derechos de mercado, más IVA), 0,6% en el broker paper y un `fee_reserve` de 0,9%
en la estrategia de ejemplo. Sirve para comparar ideas entre sí, no para predecir qué haría
el bot live.

## Tablero de posiciones (solo lectura)

`argbot watch-positions` muestra en la terminal caja, posiciones abiertas, stops y
valuación del día leyendo un archivo local `execution-state.json`:

```bash
argbot watch-positions --state-dir paper-run --once
argbot watch-positions --state-dir state/live --config configs/local/my.json
```

Solo corre cuando se lo invoca y es estrictamente de solo lectura: nunca escribe
archivos, nunca toma el candado de la cuenta y nunca consulta a ningún broker ni LLM.
`--config` toma por defecto la configuración de ejemplo (sirve para `paper-run`);
para un estado live o propio, conviene pasar el mismo `--config` con el que corrió el
bot para que coincidan el freno diario, el lock ganador y la reserva de comisión.
Los precios que muestra son los últimos que el bot registró en esa carpeta de estado
(precios simulados en corridas paper, no cotizaciones reales ni asesoramiento
financiero).

## Agentes opcionales: monitor y asesor

`argbot/agents/` contiene dos ayudantes opcionales que corren al lado del bot como
comandos aparte. El bot no los necesita para correr en modo paper ni en live, los dos
vienen apagados y ninguno puede colocar, cancelar ni modificar órdenes.

- **Monitor técnico** (`argbot monitor`): lee el estado local del bot e informa su salud
  técnica (heartbeat, conciliación, órdenes abiertas, demoras de datos, presupuesto HTTP)
  con un diagnóstico breve de un modelo. Detalles en
  [Monitor técnico](#monitor-técnico-opcional-apagado-por-defecto).
- **Asesor sombra** (`argbot advisor`): da una segunda opinión sobre los candidatos de cada
  ventana de entrada a partir de información pública y solo la registra; el bot ignora sus
  veredictos. Detalles en [Asesor sombra](#asesor-sombra-opcional-apagado-por-defecto).

Para usarlos:

1. Instalá Claude Code e iniciá sesión, de modo que `claude` esté en el PATH. Los dos
   agentes lo llaman y usan tu propio plan de Claude Code.
2. Copiá `configs/examples/monitor.example.json` o `configs/examples/advisor.example.json`
   a `configs/local/` y poné `"enabled": true`. Con una política apagada, el comando lo
   avisa y termina con código 2.
3. Solo para el asesor: poné `"advisor": {"capture_enabled": true}` en la config de
   estrategia al crear la carpeta de estado, y escribí el archivo de autorización por rueda
   que se describe en su sección.
4. Arrancá primero el bot. Después corré cada agente en su propia terminal, con el mismo
   `--state-dir` y el mismo `--config` que el bot:

```bash
argbot monitor --state-dir paper-run --once --dry-run --as-of-heartbeat   # vista previa: sin activar, sin modelo
argbot monitor --state-dir state/live --config configs/local/mi.json --policy configs/local/monitor.json
argbot advisor-demo --output runs/advisor-demo                            # prueba del contrato: sin modelo, sin red
argbot advisor --state-dir state/live --config configs/local/mi.json \
  --policy configs/local/advisor.json --authorization configs/local/advisor-authorization.json
```

## Monitor técnico (opcional, apagado por defecto)

`argbot monitor` es un chequeo de salud que solo observa un bot en marcha. Lee el
`execution-state.json` local, calcula señales deterministas (heartbeat viejo, conciliación
sin confirmar, órdenes sin resolver, datos atrasados, presupuesto HTTP, parada anticipada
y otras) y le pide a un modelo, mediante la CLI de Claude Code, un diagnóstico técnico
breve en español. Nunca coloca, cancela ni modifica órdenes, nunca contacta al broker y
nunca reinicia el bot. Los informes quedan en `runs/monitor/<día>/` dentro de la carpeta
del repositorio (ignorado por git), desde cualquier carpeta en que lo corras (con la
instalación editable del inicio rápido): `latest-report.txt`, `alerts.jsonl` para lo que
no esté ok, y una carpeta por chequeo.

Viene apagado. Para activarlo:

1. Instalá Claude Code e iniciá sesión, de modo que `claude` esté en el PATH. El monitor
   usa tu propio login y plan de Claude Code, y su uso cuenta contra ellos.
2. Copiá `configs/examples/monitor.example.json` a `configs/local/monitor.json` y poné
   `"enabled": true`. El resto de los valores es la política revisada (modelo
   `claude-sonnet-5-6`, esfuerzo `low`, un chequeo cada 900 s desde las 10:30 ART, máximo 31
   chequeos, timeout de 120 s, `observe_only`); el monitor se niega a correr si cambia
   alguno. La única excepción: `model` también puede ser `claude-sonnet-5-5`, el modelo
   revisado anterior. El archivo tiene que estar en UTF-8; se acepta un BOM inicial.
3. Correlo junto al bot, con el mismo `--config` que usa el bot:

```bash
argbot monitor --state-dir state/live --config configs/local/my.json --policy configs/local/monitor.json
argbot monitor --state-dir paper-run --once --dry-run --as-of-heartbeat   # vista previa, sin modelo
```

`--once` hace un solo chequeo ahora. `--as-of-heartbeat` observa una corrida paper ya
terminada en su propio último heartbeat. `--dry-run` escribe `snapshot.json` (exactamente
lo que se enviaría) y no llama a ningún modelo; funciona sin activarlo. Corre un solo
monitor por cuenta a la vez, incluidos `--once` y `--dry-run`.

Arrancalo después de que el bot haya arrancado en el día. Mientras el estado no registre
la rueda de hoy, el monitor espera sin chequeos ni alertas (`latest-report.txt` lo
indica), y en un día sin rueda termina. Por eso no detecta un bot que nunca arrancó.

**Qué sale de tu computadora.** Solo si está activado y no es `--dry-run`, cada chequeo
envía un prompt a Anthropic mediante la CLI de Claude Code: instrucciones fijas más un
resumen técnico con la hora de observación, fecha y fin de la rueda, la hora desde la que
se cuentan los incidentes nuevos, fase, hora de parada, si el cierre fue normal y si quedó
registrada una parada programada, código de estado, antigüedad del heartbeat y del último
ciclo, intervalo de sondeo, marcas de pausa, código de bloqueo de entradas, antigüedad de
las cotizaciones de las tenencias y de las tenencias valuadas con sus puntas vivas (sin
símbolos), si la valuación está disponible y cuánto lleva un hueco de datos, si la
telemetría del ciclo está bien, lado, estado y antigüedad de las órdenes activas,
resultado, código de motivo y antigüedad de la conciliación, contadores de pedidos HTTP,
cantidades por código de exclusión, códigos de incidentes con su hora y su cantidad, la
marca de la apertura con las cantidades por código de sus incidentes, una nota fija sobre
los límites de la fuente y las señales deterministas. Nunca envía el id de cuenta,
credenciales, símbolos, cantidades, precios, efectivo, patrimonio ni resultados. Los
errores en texto libre se reemplazan por una lista fija de códigos (`redacted_diagnostic`
en otro caso). Un cierre normal verificado se informa sin llamar al modelo. Lo que enviás
se procesa bajo tus propios términos con Anthropic.

**Cómo se acota al modelo.** La CLI corre desde una carpeta temporal vacía, sin
herramientas, servidores MCP, configuración, comandos de barra ni sesión guardada, y
recibe solo una lista corta de variables de entorno (PATH, HOME, carpetas temporales y de
sistema de Windows, `CLAUDE_CONFIG_DIR`): no recibe las credenciales del broker ni una
`ANTHROPIC_API_KEY`. Solo se acepta una respuesta si corrió el modelo de la política, con la
forma JSON esperada y sin uso de herramientas. El único otro modelo que puede aparecer en la
corrida es un auxiliar revisado de la CLI (`claude-haiku-5-5`); `usage.models`, en el informe,
lista cada modelo con sus tokens. El modelo no puede bajar la severidad de una señal
determinista, y un chequeo fallido se informa como crítico en vez de como bot sano.

**Límites.** Lee solo el estado registrado: no prueba que el proceso siga vivo entre
chequeos ni consulta al broker. Después del fin de la rueda, un bot que murió sin
registrar su parada aparece solo como cierre sin verificar (advertencia). No hay sonido ni
notificación de escritorio; leé `latest-report.txt`. Es una ayuda de diagnóstico, no un
supervisor, y no es asesoramiento financiero.

## Asesor sombra (opcional, apagado por defecto)

`argbot advisor` le pide a un modelo, a través de Claude Code CLI, una segunda opinión sobre
los candidatos de cada ventana de entrada, con información pública que la regla no ve
(noticias de la empresa, eventos corporativos, contexto del sector y del mercado). Es
**solo sombra**: sus veredictos (`ok`, `veto`, `sin_datos`, más un puntaje de 1 a 5) se
registran para evaluarlos después y nunca cambian lo que hace el bot. No tiene ningún
camino de código hacia el broker ni hacia las órdenes. Los informes quedan en
`runs/advisor/<día>/` dentro de la carpeta del repositorio (ignorada por git):
`latest-report.txt`, un `HHMM.report.private.json` por ventana, `health.json` y una carpeta
por cada consulta al modelo.

Necesita dos cosas, las dos apagadas por defecto:

1. Que el bot registre el lote de entradas: poné `"advisor": {"capture_enabled": true}` en
   tu config de estrategia (ver Claves operativas). Eso solo no envía nada a ningún lado.
2. El asesor en sí. Instalá Claude Code e iniciá sesión, para que `claude` esté en tu PATH
   (usa tu propio login y plan de Claude Code). Copiá `configs/examples/advisor.example.json`
   a `configs/local/advisor.json` y poné `"enabled": true`. El resto es la política revisada
   (modelo `claude-sonnet-5-6`, esfuerzo `medium`, `shadow_only`, como máximo 3 consultas por
   rueda, una por ventana de entrada, 300 s de límite, un lote de más de 120 s se saltea,
   `orders_enabled: false`); se pueden editar `allowed_domains`, `aggregator_domains` y las
   páginas de lectura opcionales (`context_url` y `symbol_url_template`, las dos vacías por
   defecto). `model` también puede ser `claude-sonnet-5-5`, el modelo revisado anterior; no se
   acepta ningún otro. Las ventanas de entrada son las de tu estrategia: como máximo 3, y la
   rueda tiene que terminar a las 18:00 o antes.

Cada rueda además necesita tu consentimiento explícito: copiá
`configs/examples/advisor-authorization.example.json` a `configs/local/`, poné en `session`
el día, `real_data_approved` en `true`, un `operator_reference` a tu elección y en
`policy_sha256` el SHA-256 del archivo de política exacto:

```bash
python -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" configs/local/advisor.json
argbot advisor --state-dir state/live --config configs/local/mi.json \
  --policy configs/local/advisor.json --authorization configs/local/advisor-authorization.json
```

El `model` de la autorización tiene que ser el de la política. Los dos archivos tienen que
estar en UTF-8; se acepta un BOM inicial, que Windows PowerShell 5.1 agrega. El hash cubre los
bytes exactos del archivo de política, BOM incluido: volvé a calcularlo cada vez que lo guardes.

`--authorization` es obligatorio. Arrancá el asesor después del primer ciclo del bot en el
día: se niega a arrancar si el estado no es de hoy, si el latido no está fresco o si la
última conciliación no dio bien. Termina a las 18:05 ART. Corre un solo asesor por cuenta a
la vez. `argbot advisor-demo --output <carpeta nueva>` prueba el contrato anónimo v1 contra
una respuesta ficticia, sin modelo y sin red.

**Qué lee.** Lee `execution-state.json` entero para verificar su checksum, la cuenta y la
rueda, y después usa solo el lote de entradas (`advisor_batch`) y los campos de vida (día de
la rueda, estado, latido, último ciclo, resultado y hora de la última conciliación). Nunca
usa las cotizaciones registradas, las posiciones, el efectivo ni las órdenes, y nunca abre
la auditoría privada de ciclos.

**Qué sale de tu computadora.** Solo si está prendido y autorizado, como máximo una vez por
ventana de entrada, va un prompt a Anthropic a través de Claude Code CLI: instrucciones
fijas, la lista de sitios permitidos, una descripción fija de los campos y un pedido JSON
con exactamente estas claves: `schema` (3), `mode`, `request_id`, `requested_at` y
`candidates`, donde cada candidato tiene exactamente `symbol`, `source_at` (la hora de la
cotización), `mechanical_signal` (`candidate` o `not_selected`) y cuatro ratios derivados:
`drawdown_fraction`, `day_range_fraction`, `price_to_vwap` y `spread_fraction`.

**Qué no sale.** No se envía ningún valor crudo de las cotizaciones del broker: ni el último
precio, ni el cierre anterior, la variación del día, la apertura, el máximo, el mínimo, el
monto operado, la cantidad de operaciones o las puntas. Tampoco el id de cuenta,
credenciales, cantidades, posiciones, efectivo, retenciones, patrimonio, órdenes ni
resultados. Si falta o sobra un campo, se rechaza el pedido entero antes de la consulta. Los
umbrales de tu estrategia no están en el prompt. Las versiones anteriores sí enviaban los
primeros ocho de esos valores de cotización, con el alcance `named_public_market_data_v2`.
Ahora el alcance es `named_derived_ratios_v3`, y se rechaza una política o una autorización
con el anterior: volvé a copiar las dos desde `configs/examples/`.

**Las búsquedas web no se limitan a los sitios permitidos.** El modelo tiene dos
herramientas web y solo una está limitada: `WebFetch` puede leer páginas solo de
`allowed_domains`, mientras que `WebSearch` puede buscar en toda la web. Sus consultas, que
suelen incluir los símbolos, van al proveedor de búsqueda, y sus resultados pueden venir de
cualquier sitio. El prompt le pide al modelo que use sitios permitidos, pero eso es una
instrucción, no un control. Además, la CLI puede delegar las búsquedas en un modelo
auxiliar: en una consulta de prueba, `claude-haiku-5-5` las hizo todas. La autorización nombra
solo el modelo de la política, así que al autorizar una rueda también aceptás ese auxiliar.

**Lecturas web y términos.** Si definís `context_url` y
`symbol_url_template` (las dos vacías en el ejemplo), el prompt también nombra esas URLs
https exactas y le dice al modelo que lea la página de contexto del día y una página de
perfil por cada candidato; cada host tiene que estar ya en `allowed_domains`, y la plantilla
tiene que contener `{symbol}` una sola vez, no en el host. Si quedan vacías, solo se le pide
que elija páginas de sitios permitidos. Por eso los símbolos que
operás quedan visibles para Anthropic y, por las búsquedas y por las páginas que lee (con `symbol_url_template`, una URL por símbolo candidato en ese sitio), para terceros. Lo que envíes se
procesa según tus propios términos con Anthropic. En modo live los cuatro ratios y
`source_at` siguen derivando de las cotizaciones de tu broker: revisá sus términos de datos
de mercado antes de enviar datos derivados a un tercero.

**Cómo se acota al modelo.** Igual que en el monitor, la CLI corre desde una carpeta
temporal vacía, sin servidores MCP, configuración, comandos de barra ni sesión guardada, y
con un entorno corto sin credenciales del broker ni `ANTHROPIC_API_KEY`. Sus únicas
herramientas son `WebSearch`, sin límite de sitios, y `WebFetch`, limitada a
`allowed_domains`; cualquier otro intento de herramienta invalida la respuesta. El modelo de
la política tiene que aparecer en la corrida, y el único otro modelo aceptado es el auxiliar
revisado `claude-haiku-5-5`: con cualquier otro falla la respuesta entera. En el informe,
`usage.models` lista todos los modelos que declara la CLI con sus tokens; los tokens que
están directamente en `usage` cubren solo el modelo de la política, mientras que
`total_cost_usd` los cubre a todos. La respuesta tiene que repetir
el id del pedido y respetar el esquema (market_context de hasta 800 caracteres, cada
summary de hasta 500, como máximo 6 sources por candidato, cada url de hasta 400
caracteres y cada date de hasta 40). Si algún campo supera su límite, se rechaza toda
la respuesta del asesor de esa ventana (fail-closed: también se descartan los
veredictos de los otros símbolos). La ventana se consume, no hay reintento, y el bot
de trading no se ve afectado porque el asesor solo observa. Un `veto` sin una fuente
en un sitio permitido pasa a `sin_datos`, y uno apoyado solo en páginas de
`aggregator_domains` queda marcado. Una
consulta fallida consume su ventana: sin reintentos ni recuperación de ventanas pasadas. Su
informe conserva el tipo de excepción (`error_code`), una causa breve (`error_message`: solo
texto fijo y códigos cortos, como el de salida o el nombre de un modelo; nunca rutas, el
prompt ni la respuesta) y los tokens usados, si la CLI los informó.

**Aviso.** El contenido web y la respuesta del modelo pueden estar equivocados, viejos o
manipulados. Los veredictos son un experimento para evaluar después, no son asesoramiento
financiero ni una señal de trading; el bot los ignora. Cada consulta usa tu plan de Claude
Code.

## Pasar a live

El modo live está apagado salvo que se lo encienda de manera deliberada, y la responsabilidad es de quien lo usa.

0. Chequear que los términos del broker permitan el trading automatizado a través de su API.
1. Copiar `configs/examples/strategy.example.json` a `configs/local/` (ignorado por git) y
   cargar el universo propio, `assigned_capital` y cada parámetro. Guardarlo en UTF-8; se
   acepta un BOM inicial, que Windows PowerShell 5.1 agrega.
2. Poner en `account_id` la identidad que el adaptador de IOL informa para la cuenta:
   `IOL:inversion_Argentina_Pesos:<número de cuenta de IOL>`. El adaptador por
   defecto, `iolapi`, no puede leerla de la API nueva, así que la rueda prueba la cuenta de
   otra forma; con una carpeta de estado nueva, es un control de solo lectura contra v2 (ver
   [La API nueva de IOL](#la-api-nueva-de-iol)). Si la cuenta no se confirma, `argbot live`
   se detiene antes de enviar cualquier orden y lo avisa.
3. Si la cuenta tiene instrumentos que el bot no debe administrar, listarlos en
   `external_positions` (`{"SIMBOLO": cantidad}`); si no, la conciliación falla. Se lee solo
   cuando se crea la carpeta de estado.
4. Poner `IOL_USERNAME` e `IOL_PASSWORD` en el entorno del proceso (por ejemplo con
   `export` o `$env:`). El bot lee esas variables él mismo; no carga un archivo `.env`.
   Las dos API usan las mismas dos variables. El adaptador `iolapi` guarda sus tokens solo
   en memoria, y v2 también, salvo que se le pase `token_path` a `IOLAuth` (una caché JSON
   en texto plano; en Windows, `chmod 0600` no tiene efecto). El modo live
   usa siempre la API de producción de IOL; este proyecto no tiene modo sandbox.
5. Arrancarlo y escribir la frase de confirmación cuando se pida. Sin las dos cosas, no se
   envía nada.

   ```bash
   LIVE_TRADING=true argbot live --config configs/local/my.json --state-dir state/live
   ```

   ```powershell
   $env:LIVE_TRADING = "true"; argbot live --config configs/local/my.json --state-dir state/live
   ```

El bot concilia la cuenta antes de cada orden y deja de enviar cuando algo
no coincide. No hay que correr al mismo tiempo otra herramienta que opere la misma cuenta.

**Los stops viven dentro del proceso del bot.** El bot no coloca órdenes stop en el broker,
y no hay supervisor ni reinicio automático (el estado registra una hora `heartbeat_at`;
el `argbot monitor` opcional puede avisar si quedó vieja, pero nada reinicia el bot). Si se detiene el proceso, la
computadora o la conexión, las posiciones abiertas quedan sin stop hasta que el bot vuelva a
correr. Hay que vigilarlo.

## La API nueva de IOL

`argbot/brokers/iol/` contiene dos adaptadores. `iolapi` (`iolapi.py`, `iolapi_readers.py` e
`iolapi_market.py`) habla con la API nueva de IOL (`api.iolinversiones.com`, login en
`/auth/token`) y es el adaptador **por defecto**. v2 (`/api/v2`, login en `/token`) es la
opción **heredada** (legacy).

**Límites conocidos de `iolapi`.** Cada rueda con `iolapi` los registra como advertencia al
arrancar:

- El efectivo disponible para compras a T+1 y el estado de una orden ejecutada en parte no
  se confirmaron contra la API real (ver "Diferencias principales con v2" más abajo).
- No siempre puede confirmar la cuenta sin v2 (ver "Identidad de la cuenta" más abajo).

**Cómo elegir la API.** La define `broker_api` en la config de estrategia (ver Claves
operativas): `"iolapi"`, también si falta la clave, o `"v2"`.

**Si operabas con v2 antes de que `iolapi` fuera la API por defecto**, agregá la clave a tu
config antes de la próxima rueda. Una carpeta de estado que operó con v2 no arranca mientras
falte la clave: `argbot live` se detiene, no envía nada y deja el estado sin cambios. **Hasta
que arranque, nadie controla los stops de las posiciones que tenga.** Poné
`"broker_api": "v2"` para seguir con v2, incluso con una posición o una orden abierta, o
`"broker_api": "iolapi"` para cambiar, como se describe más abajo en "Pasar un estado de v2 a
iolapi". La clave no cambia el hash de configuración.

**Arranque de una rueda.** Las credenciales salen de `IOL_USERNAME` e
`IOL_PASSWORD`, igual que con v2. `argbot live` controla las dos antes de chequear el día
hábil y el reloj y antes de cualquier conexión, y se detiene si falta alguna. Las dos
habilitaciones de live (`LIVE_TRADING=true` y la frase escrita) siguen vigentes. Una rueda
usa una sola API para los datos de mercado, las lecturas de la cuenta y las órdenes: si el adaptador `iolapi`
no se puede cargar, la rueda se detiene y nunca vuelve a v2. Los únicos pedidos a v2 que
puede hacer una rueda con `iolapi` son los del control de identidad de solo lectura que se
describe a continuación.

**Identidad de la cuenta.** La API nueva no informa número de cuenta, así que no puede
confirmar `account_id` como lo hace v2. `account_id` mantiene su forma de v2 y sigue siendo
la clave del lease de la cuenta. Los números de orden son los mismos en las dos APIs, así
que la rueda prueba que es la cuenta configurada con las órdenes del propio estado: toma
hasta 3 de las órdenes terminadas más recientes que tienen número del broker y se crearon en
los últimos 30 días, busca cada una y exige que coincidan número, símbolo, lado, cantidad y
precio límite. La prueba corre después del inicio de la rueda (login y lecturas de historia
diaria) y antes de la primera conciliación o de cualquier orden. Si falla, la rueda se
detiene con `order_not_found`, `order_mismatch` o `read_failed`, y no se consulta a v2.

Una carpeta de estado nueva, o un estado sin ninguna de esas órdenes en los últimos 30 días,
no tiene nada para buscar (`no_recent_orders`). Solo en ese caso, la rueda le pregunta a v2 de
qué cuenta son las credenciales: un login en v2 y una lectura de `estadocuenta`, con los
mismos `IOL_USERNAME` e `IOL_PASSWORD`, antes de pedirle nada a la API nueva. La identidad que
informa v2 tiene que ser igual a `account_id`; así, una carpeta de estado nueva puede arrancar
con `iolapi`.

- **v2 tiene que estar disponible.** Si falla el login o la lectura, la rueda se detiene con
  `v2_check_failed`; si la cuenta es otra, con `v2_account_mismatch`. Esto también vale para un
  estado con una posición abierta: hasta que la rueda pueda arrancar, nadie controla sus stops.
- **Se repite en cada arranque** hasta que el estado tenga una orden terminada reciente propia.
  El resultado nunca se guarda en el estado.
- **Cuenta en el presupuesto de pedidos de la rueda**, y su login cuenta en el tope de 6 logins
  con contraseña, así que cada uno de esos arranques usa dos.
- **Supone que un mismo login llega a la misma cuenta en las dos APIs.** La API nueva no da
  ninguna forma de comprobarlo.

Los logs y los errores nombran solo el motivo, nunca un número de cuenta ni de orden, un token
ni una credencial.

**Pasar un estado de v2 a iolapi.** Una carpeta de estado queda atada a la configuración con
la que se creó, salvo `broker_api`, que el hash de configuración ignora. Para pasar a `iolapi`
un estado existente de v2:

1. Operá el estado con v2 hasta que todas las órdenes estén terminadas y el bot no tenga
   ninguna posición.
2. En un día hábil posterior, antes de que arranque cualquier rueda de ese estado ese día,
   escribí `"broker_api": "iolapi"` en la config. La clave tiene que estar: su valor por
   defecto no cambia la API de un estado. Dejá todas las demás claves exactamente como
   estaban.
3. Arrancá `argbot live` como siempre. Antes del control del reloj, del presupuesto de
   pedidos y de cualquier pedido, compara la API registrada en el estado (si falta, es v2)
   con la configurada. Permite el cambio solo si todas las órdenes del estado están
   terminadas, ninguna rueda del estado arrancó ese día (no hay presupuesto de pedidos
   registrado para ese día) y el bot no tiene ninguna posición. Si no, se detiene con un
   mensaje que nombra la condición que falló, no envía nada y deja el estado sin cambios.

Un cambio permitido queda registrado en el estado: el registro de la estrategia guarda
`broker_api` y una entrada en `broker_api_changes` (desde, hacia y hora), y un evento del
libro durable de órdenes lleva el mismo cambio. Cada rueda registra la API con la que corre.
Después, la prueba de la cuenta busca las órdenes terminadas de v2 del estado. Si ninguna es de
los últimos 30 días, la rueda necesita el control de identidad de solo lectura con v2 que se
describe arriba. Volver a v2 sigue las mismas reglas.

Un estado de v2 puede cambiar solo con `count_trades_from_shares` apagada, es decir, sin la
clave: v2 rechaza la clave en `true`, y el hash la sigue contando, así que agregarla aunque
sea con `false` bloquea el estado. Activarla más adelante requiere una carpeta de estado
nueva, que arranca con el control de identidad de solo lectura con v2.

**Cantidad de operaciones.** Las cotizaciones de la API nueva no traen cantidad de
operaciones. Con `"count_trades_from_shares": true` (solo con `iolapi`), las acciones
negociadas (`volume.shares`) se copian en `cantidadOperaciones`. Entonces
`entry_liquidity` mide acciones por minuto en lugar de operaciones por minuto. Apagada
(por defecto), las cotizaciones no traen cantidad de operaciones, así que un `entry_liquidity` configurado no admite ninguna entrada.
Esa combinación es válida, pero `argbot live` (al arrancar) y `argbot check-config` la
advierten. `min_trades_per_minute` acepta como máximo 1000 por minuto en los dos casos. Ese
tope se pensó para operaciones: cuando se cuentan acciones, 1000 acciones por minuto puede ser
muy poco para filtrar el negocio escaso.

**Cantidad mínima.** El validador de cotizaciones acepta solo instrumentos con lote y
cantidad mínima iguales a 1. La API nueva informa el mínimo en los datos de cada instrumento
(`trading_info.minimum_quantity`), y algunos instrumentos informan un valor mayor. Sus
cotizaciones se rechazan (`unsupported_currency_settlement_units`), así que el bot no los
opera con `iolapi`. No está establecido si ese valor es un múltiplo de lote o un tamaño
mínimo de orden, por eso el control sigue siendo estricto.

**Presupuesto de pedidos.** Una cotización lleva dos pedidos (la cotización y el libro de
puntas) donde v2 usaba uno, más una lectura de datos del instrumento por símbolo. Dejá
`http_session_budget` y `http_management_reserve` con sus valores pensados para v2: una
rueda con `iolapi` duplica los dos. El tope de 6 logins con contraseña por rueda también
rige para el login nuevo (`/auth/token`) y lo comparte el login del control de identidad con
v2; las renovaciones de token no cuentan contra él.

**Logs.** httpx registra la URL completa de cada pedido, y una búsqueda de orden en la API
nueva lleva ahí el número de orden. `argbot live` pone los loggers `httpx` y `httpcore` y
los de los adaptadores de IOL (`argbot.brokers.iol.auth`, `argbot.brokers.iol.client`,
`argbot.brokers.iol.iolapi`) en WARNING y los desactiva, así que ninguna URL, token ni
cuerpo llega al log. Los logins de respaldo se siguen informando en
`argbot.brokers.iol.auth_events`.

**Diferencias principales con v2.**

- Toda respuesta viene envuelta en `{meta, data, error}`. Se rechaza una lista cuyo
  `meta.total_count` no coincide con sus filas, porque la API no documenta paginación.
- Las órdenes nunca se reenvían. Cada una lleva un `X-Idempotency-Key` derivado del id
  local de la orden en el bot. Una respuesta 4xx es un rechazo, salvo 408 y 409, que quedan
  como resultado desconocido, igual que un 401, un 5xx o un timeout.
- El token de acceso se renueva mientras sigue vigente, `poll_seconds` más 180 s antes de
  que venza (como máximo la mitad de su vida). Si se rechaza una renovación, sigue un solo
  login con contraseña.
- El efectivo disponible se lee como `available.t0 + t1`, en lugar del `disponibleOperar`
  de v2. El código lo marca como hipótesis.
- Los costos aparecen solo en las actividades de la cuenta, y pueden registrarse después de
  la ejecución. Hasta que una orden terminada los tiene todos, queda apartada y el bot opera
  solo salidas; una lectura posterior la cierra. Mientras está apartada, su símbolo no tiene
  control de stop.
- Una orden ejecutada en parte que sigue en el libro (`pending` con nominales ejecutados) se
  registra a medida que se ejecuta, con costos provisorios en cero aunque algunos ya
  aparezcan. Una compra conserva la reserva para costos de la parte ejecutada. Los costos
  reales se registran cuando la orden se completa o se cancela. No se midió cómo informa IOL
  una orden así: cualquier otro estado se rechaza.
- Una orden rechazada por el lector deja en el log su estado original, las cantidades
  ejecutada y pedida, y la cantidad y los estados de sus filas de actividad. Nunca registra
  montos, precios ni números de cuenta o de orden.
- `order_date` es el último cambio de la orden, no su envío, así que se omite el control de
  que una ejecución sea posterior a su orden. Las horas sin zona horaria son horas de
  Argentina.
- Las cotizaciones no traen volumen nominal. Las barras diarias traen `volume`, y el día de
  una barra es su fecha en Argentina.

**Simulador offline y prueba de punta a punta.** `argbot/brokers/iol/iolapi_simulated.py`
(`SyntheticNewAPI`) es una imitación offline de la API nueva para `httpx.MockTransport`.
Responde el login, los datos de instrumentos, cotizaciones, libro de puntas, barras
diarias, saldos, posiciones, operaciones, actividades, el envío y la cancelación de
órdenes, con símbolos, precios y números de orden inventados. Imita los costos que llegan
tarde, las ejecuciones parciales sin costos registrados, la búsqueda por número de orden, un
409 ante un `X-Idempotency-Key` repetido e instrumentos con cantidad mínima mayor que 1. No
imita límites de frecuencia, y no está conectado a ningún comando.
`tests/test_iolapi_session.py` lo usa para una rueda de punta a punta sobre el cableado live:
la prueba de la cuenta, una compra, una ejecución cuyos costos llegan tarde y una venta por
stop. También cubre órdenes ejecutadas en parte que se completan o se cancelan, y una carpeta
de estado nueva: arranca después del control de identidad con v2, se rechaza si la cuenta es
otra y más adelante prueba la cuenta con su propia orden.
`tests/test_iolapi_switch.py` opera un estado con el simulador offline de v2, lo pasa a
`iolapi` el día hábil siguiente y sigue con `SyntheticNewAPI`. También cubre cada cambio
rechazado, incluso cuando falta la clave `broker_api`, y el hash de configuración.
Los otros archivos `tests/test_iolapi*.py` cubren el cliente, la renovación del token, los lectores, los datos
de mercado, la cantidad de operaciones, el presupuesto y el cableado live.

```bash
pytest tests/test_iolapi_session.py -q
```

## Comentarios y comunidad

Los comentarios en castellano o en inglés son bienvenidos:

- [Discussions](https://github.com/gabriel-dg/arg-trading-bot/discussions) para ideas,
  charlas de estrategia y preguntas.
- [Issues](https://github.com/gabriel-dg/arg-trading-bot/issues) para errores
  (*Bug report*), propuestas de estrategia (*Strategy proposal*) y preguntas (*Question*).
- Problemas de seguridad: ver [SECURITY.md](SECURITY.md).

Nunca compartir en público credenciales, números de cuenta, saldos ni posiciones.

## Licencia

MIT, ver [LICENSE](LICENSE). Notas de terceros en
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
