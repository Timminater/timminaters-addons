# Gegevens en opslag

Open **Data & opslag** om te zien hoeveel ruimte de database, modellen en caches gebruiken. De meting begint bij het openen van dit tabblad. **Vernieuwen** vraagt een nieuwe meting op. De onderliggende schijf kan ook bestanden van andere apps bevatten. Back-ups en de add-on-image vallen buiten deze meting.

## Onderzoeksgegevens verzamelen

De instellingen staan onder **Data & opslag → Gegevens verzamelen**. Gebruik **Verzamelinstellingen opslaan** om de wijzigingen te bewaren. De bronnen hieronder dienen voor onderzoek. Het tarief, de actieve voorspelmethode en de gewone weersverwachting stel je in onder **Instellingen**.

| Onderzoek | Wat de app bewaart |
| --- | --- |
| Nederlandse energiegegevens van NED | Elektriciteitsvraag, zon, wind op land, wind op zee en de afgeleide restvraag, met ophaaltijden en revisietijden |
| Nederlandse energieverwachtingen van Energy-Charts | De beschikbare landelijke verwachtingen voor vraag, zon en wind, afzonderlijk opgeslagen in MW |
| Extra weergegevens per locatie | Beschikbare waarden per locatie, waaronder wind op 80 en 100 meter, luchtdruk en luchtvochtigheid, als de weersverwachting aanstaat |
| Voorspellingen per seizoen vergelijken | Compacte dagscores voor verschillende perioden. Deze instelling staat standaard uit. Tot 400 dagen worden bewaard. Uitzetten wist de dagsamenvattingen |

Voor NED zet je de bron aan. Plak de API-sleutel in het veld dat verschijnt. Met **Sleutel testen** controleer je de toegang tot de vier prognosereeksen zonder de sleutel op te slaan. Sla daarna de verzamelinstellingen op. Een lege invoer laat een eerder opgeslagen sleutel intact wanneer je de bron opnieuw inschakelt. De sleutel blijft in de privéopslag van de add-on. [NED API-sleutel aanvragen](https://ned.nl/nl/api)

De app probeert NED ongeveer elke drie uur bij te werken. Na een mislukte aanvraag wacht hij minstens dertig minuten voor een nieuwe poging. Energy-Charts wordt per reeks ongeveer elke zes uur bijgewerkt. Opeenvolgende opnamen blijven afzonderlijk beschikbaar. Het lokale ophaaltijdstip bepaalt vanaf wanneer een opname bruikbaar is voor een reconstructie. Bij Energy-Charts toont de opslagpagina hoeveel kwartieren al een verwachting hadden vóór prijspublicatie. [Energy-Charts API van Fraunhofer ISE](https://api.energy-charts.info/)

Prijsgegevens blijven beschikbaar totdat je ze zelf opruimt. Voorspelruns en bronopnamen worden standaard 180 dagen bewaard. Vergelijkingstaken hebben een eigen lokale database en kunnen afzonderlijk worden verwijderd.

## Automatische omzetting van bestaande databases

De hoofdopslag staat op `/share/stroomvoorspeller/stroomvoorspeller.sqlite3`. Instellingen, opgebouwde prijsreeksen en opgeslagen prognoses blijven bij een update bewaard.

Bij de eerste start met een ouder formaat maakt de add-on een compacte kandidaat op dezelfde schijf. Hij bewaart herhaalde rungegevens eenmaal en comprimeert bronopnamen zonder verlies. Daarna controleert hij alle omgezette gegevens, verwijzingen en de SQLite-integriteit. Alleen na een geslaagde controle vervangt de add-on het actieve bestand. Dit kan enkele minuten duren. De add-on houdt bij succes geen extra oude database op dezelfde schijf.

Bij onvoldoende vrije ruimte of een fout blijft het oorspronkelijke bestand in gebruik. De reden staat in het logboek. Na een nieuwe start kan de omzetting opnieuw worden geprobeerd. Oudere software kan het nieuwe formaat niet schrijven. Voor teruggaan naar een oudere versie gebruik je een back-up van vóór de omzetting.

De gedeelde database bevat ook de instellingen. Controleer bij een Home Assistant-back-up of de sharemap is inbegrepen. De losse add-on-back-up bevat deze database niet. Eventueel kun je veilig een kopie maken terwijl de add-on is gestopt. Voor oudere installaties zoekt de add-on bij de eerste start naar een database in de oude media- of privémappen als het bestand in de sharemap ontbreekt.

Een beheerder kan een consistente kopie offline omzetten.

```sh
python -m app.compact_database /pad/naar/stroomvoorspeller.sqlite3 /pad/naar/nieuwe-map
```

Bewaar een eventuele SQLite-WAL naast de bronkopie. Verifieer het resultaat en stop de add-on voordat je handmatig een database vervangt.

## Analyse-export

Open **Gegevens exporteren** en kies 1–3650 dagen of **Alle bewaarde gegevens**. **Download ZIP** stelt de ZIP lokaal samen en toont de voortgang. De browser haalt het bestand op via dezelfde Home Assistant-pagina. Een grote export heeft tijdelijk schijfruimte nodig. Er is geen vaste grens van 32 MiB.

| Bestand in de ZIP | Inhoud |
| --- | --- |
| `quarter_prices.jsonl`, `quarter_price_revisions.jsonl` en `hourly_history.jsonl` | Prijzen, inclusief maximaal 90 extra dagen vóór de gekozen prognoseperiode als die beschikbaar zijn. Observatie- en publicatietijden blijven behouden. |
| `forecast_runs.jsonl` en `forecast_points.jsonl` | Uitgifte, modelversie, bron, doelkwartieren, prognose en beschikbare onder- en bovengrenzen. Historische reconstructies zijn als zodanig herkenbaar. |
| `research_forecasts.jsonl` en `weather_by_location.jsonl` | Opgeslagen bronnen voor onderzoek, met tijdstempels en eenheden als ze beschikbaar zijn. |
| `model_comparisons.jsonl` | Voorspellingen uit losse vergelijkingen en beschikbare metingen van rekengebruik. |
| `settings.json`, `manifest.json` en `README.txt` | Geselecteerde actuele instellingen, periode, aantallen en informatie voor koppeling van de bestanden. |

Sleutels, tokens, locatiecoördinaten, originele sensor-ID's, ruwe trainingstabellen van Epex en modelgewichten blijven buiten de ZIP. Reeks-ID's komen binnen dezelfde export overeen. Een andere export gebruikt nieuwe ID's. Let bij delen op persoonlijke patronen in prijzen en weer. De export gaat nergens automatisch heen en is bedoeld voor analyse. Gebruik voor herstel een database- of Home Assistant-back-up.

Voor reproduceerbaar onderzoek mag een model alleen prijzen en voorspellingen krijgen die bij de oorspronkelijke uitgifte beschikbaar waren. Gebruik hiervoor de revisies en de ophaaltijd van bronopnamen.

## Opruimen

De onderhoudspagina toont vooraf wat kan worden verwijderd. Kies zelf de te bewaren periode of de te verwijderen cache, het model of de vergelijking. Maak vooraf een export of back-up van werk dat je wilt bewaren.

- Oudere prijs-, prognose- en brongegevens verdwijnen volgens de gekozen datumgrens. Een volgende synchronisatie kan nog beschikbare recente bronwaarden opnieuw ophalen.
- Het verwijderen van de lokale Epex-cache laat de opgeslagen prijs- en voorspelhistorie staan. Epex bouwt de benodigde gegevens bij een volgende berekening opnieuw op.
- Bij modelverwijdering blijven het actieve model en modellen die een open vergelijking nodig heeft beschermd. Een verwijderd model kun je desgewenst opnieuw downloaden.
- Losse vergelijkingsresultaten verwijder je afzonderlijk. Dit raakt de actieve voorspelling en de gewone historie niet.

Opruimen kan worden geweigerd tijdens een export, berekening, vergelijking of modeldownload. Wanneer gegevens al zijn verwijderd en SQLite de vrije pagina's nog niet aan de schijf kan teruggeven, vermeldt de add-on dit apart.

## API via Ingress

| Aanvraag | Resultaat |
| --- | --- |
| `GET /api/storage?days=90` | Bestandsgroottes, vrije ruimte en aantallen voor de opruimkeuze |
| `GET /api/export?days=30` | Analyse-ZIP. Gebruik `days=all` voor alle beschikbare data. |
| `GET /api/export-status` | Stand van samenstellen en downloaden |
| `GET /api/research-settings` | Onderzoeksinstellingen en bronstatus, zonder de sleutel |
| `PUT /api/research-settings` | Bewaart onderzoekskeuzes en optioneel een nieuwe NED-sleutel |
| `POST /api/research-settings/ned-test` | Test met de meegestuurde of eerder opgeslagen sleutel. Bewaart geen sleutel of brongegevens. |
| `POST /api/storage/cleanup` | Bevestigde onderhoudsactie over een bekende categorie |
