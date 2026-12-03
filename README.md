# Aigües de Reus — Integració Home Assistant

Integració personalitzada per llegir el consum d'aigua de l'**Oficina Virtual d'Aigües de Reus** (`aiguesdereus.cat`) i mostrar-lo al panell d'energia de Home Assistant.

> ⚠️ Integració no oficial. Funciona fent ús de l'API interna del portal de clients (DotNetNuke). Si la companyia canvia la web, la integració pot deixar de funcionar fins que s'actualitzi.

## Què exposa

Per cada contracte configurat es creen aquests sensors:

| Sensor | `device_class` | `state_class` | Unitat | Ús al panell d'energia |
|---|---|---|---|---|
| Darrer consum horari | `water` | `measurement` | m³ | informatiu |
| Consum d'avui | `water` | `total_increasing` | m³ | informatiu |
| Consum d'aquest mes | `water` | `total_increasing` | m³ | informatiu |
| Lectura del comptador | `water` | `total_increasing` | m³ | _opcional_ |
| Cost d'avui | `monetary` | `total` | EUR | només si actives tarifes |
| Cost d'aquest mes | `monetary` | `total_increasing` | EUR | només si actives tarifes |
| Última sincronització | `timestamp` | — | — | diagnòstic |
| Última lectura | `timestamp` | — | — | diagnòstic |

A més, la integració **importa estadístiques horàries** (mètric extern `aigues_de_reus:water_consumption_<contracte>`) directament al *recorder* de Home Assistant. **Aquesta és l'estadística que has d'afegir al panell d'energia** — mostra l'històric retroactiu sencer i no només des que vas instal·lar la integració.

## Instal·lació

**Requisits:** Home Assistant **2025.4 o superior**.

### Via HACS (recomanat)
1. HACS → **Integracions** → ⋮ → **Custom repositories**.
2. Afegeix l'URL d'aquest repo, categoria *Integration*.
3. Cerca **Aigües de Reus** i instal·la.
4. Reinicia Home Assistant.
5. **Configuració → Dispositius i serveis → Afegir → Aigües de Reus** i introdueix NIF + contrasenya.

### Manual
Copia `custom_components/aigues_de_reus/` a `<config>/custom_components/` i reinicia.

### Si canvies la contrasenya
Si canvies la contrasenya de l'Oficina Virtual, Home Assistant mostrarà un avís a **Configuració → Dispositius i serveis** demanant la nova. Introdueix-la i la integració es reiniciarà sola, sense perdre l'històric.

## Panell d'energia

1. **Configuració → Panells → Energia → Aigua → Afegir consum**.
2. Tria l'estadística `Consum d'aigua (<el-teu-contracte>)`.
3. Opcional: defineix el preu per m³ per veure el cost.

## Granularitat

El portal proporciona dades horàries amb un **retard de fins a ~24h**. La integració actualitza cada 4 hores i fa fetch dels últims 4 dies a cada cicle, així es van omplint els valors a mesura que el portal els publica.

A cada cicle aquests 4 dies es tornen a escriure sencers. Si un cicle anterior no va poder llegir alguna hora, o el portal ha corregit un valor, es corregeix sol. Si el portal falla en un dia concret, la integració s'atura en aquell dia i el torna a provar al cicle següent, en lloc de deixar un forat a l'històric.

## Opcions configurables

Des de **Configuració → Dispositius i serveis → Aigües de Reus → Configurar**:

| Opció | Rang | Per defecte | Què fa |
|---|---|---|---|
| Interval d'actualització (hores) | 1-24 | 4 | Cada quant es consulta el portal |
| Dies d'històric a importar | 7-365 | 60 | Quants dies es baixen el primer cop o quan es força un backfill |

## Servei `force_backfill`

Re-importa les estadístiques horàries del període configurat. Útil si vols ampliar el rang històric o has perdut dades. **Eines de desenvolupament → Serveis → `aigues_de_reus.force_backfill`**.

## Estimació de costos (€)

Si vols veure el **cost** del consum d'aigua a més dels m³, activa l'estimació de tarifes des de **Configuració → Aigües de Reus → Configurar**:

### Al panell d'energia

> ⚠️ **Important:** als sensors `Cost d'avui` i `Cost d'aquest mes` són per a *cards* normals; **NO** els facis servir com a "Costos" al panell d'energia (donen el valor *actual* sigui quina sigui la finestra que triïs).
>
> Al panell d'energia tria sempre l'estadística externa **`Cost d'aigua (<el-teu-contracte>)`** (`aigues_de_reus:water_cost_<contracte>`). HA recalcula el cost de la finestra que tries (avui/setmana/mes/personalitzat) automàticament. La pots posar a **Aigua → Afegir consum → Costos → Utilitzar una entitat amb el cost real**.


1. Marca *Activa l'estimació de costos*.
2. Indica la **data d'inici del període de facturació** actual (la trobes a la teva última factura, p.ex. `2026-02-11`) i la **durada típica del cicle** (Reus: 60 dies). El cicle s'auto-avança quan acaba.
3. Introdueix les **tarifes** de la teva factura. Els valors per defecte són els vigents a Reus el 2026 (eBOPT 30.12.2025 + DOGC 9632 / Llei 3/2026).

En activar les tarifes, la integració calcula el cost de tot el període d'històric configurat (*Dies d'històric a importar*), no només dels dies a partir d'ara. No cal fer `force_backfill`.

| Concepte | Defaults 2026 |
|---|---|
| Aigua — fixa €/dia · tram 1 €/m³ | 0,2640 · 0,4384 |
| Claveguera — fixa €/dia · tram 1 €/m³ | 0,1340 · 0,0755 |
| Cànon — fixa €/dia · tram 1 €/m³ | 0,0329 · 0,5232 |
| IVA | 10% (només aigua + claveguera; cànon exempt) |

Hi ha 3 trams disponibles per cada concepte. Si la teva factura només en té un, deixa els camps `tram 2/3` a `0`. Per modelar trams: `límit tram 1 = X m³` i `tram 2 €/m³ = Y` aplica el preu Y a partir d'X m³ acumulats al període. **Cas pràctic:** la majoria d'habitatges domèstics només tenen un tram, així que pots deixar-ho tot per defecte.

> ⚠️ Limitacions del model:
> - El cànon real té trams per **L/persona/dia** — aquí els configures en m³ totals del període per simplicitat.
> - No detecta canvis de llei a meitat de període (com el del DOGC 9632 a finals de març 2026). Quan canviïn les tarifes, actualitza-les manualment des d'aquesta mateixa pantalla.
> - No s'apliquen bonificacions automàtiques (família nombrosa, etc.). Pots aproximar-ho baixant els preus a mà.

## Limitacions actuals

- Si tens diversos contractes a la mateixa Oficina Virtual, només es pot vincular el contracte que estigui actiu al portal en el moment de la configuració. Per gestionar-ne d'altres, entra primer al portal i selecciona l'altre contracte abans d'afegir una nova entrada de la integració. *(En una versió futura es farà el postback automàticament.)*
- No es desa la contrasenya xifrada més enllà del que fa Home Assistant per defecte amb el `config_entry`.

## Tests

Els tests s'executen contra Home Assistant 2026.12, que necessita **Python 3.14**:

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt   # Windows: .venv\Scripts\pip
.venv/bin/pytest                                  # Windows: .venv\Scripts\pytest
```

Tests unitaris que cobreixen:
- **API client** (`test_api.py`): login DNN, parseig de contractes, re-login quan caduca la sessió (302/HTML), construcció d'URLs.
- **Coordinator** (`test_coordinator.py`): reescriptura de la finestra continuant la suma guardada, aturada quan falla un dia, backfill (també quan s'activen les tarifes), cost mensual i trams amb els dies ja guardats, reautenticació.
- **Tarifes** (`test_tariff.py`): model de costos, inclòs un test que reprodueix una factura real.
- **Config + Options flow** (`test_config_flow.py`): un i diversos contractes, gestió d'errors, reautenticació, opcions i tarifes.
- **Setup** (`test_init.py`): servei `force_backfill` i càrrega/descàrrega de l'entrada.

CI a GitHub Actions corre `pytest` + `hassfest` + validació HACS a cada push i PR.

## Llicència

MIT
