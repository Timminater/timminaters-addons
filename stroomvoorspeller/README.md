# Stroomvoorspeller voor Home Assistant

Bekijk bekende en verwachte Nederlandse stroomprijzen per kwartier. De add-on draait lokaal in Home Assistant. Hij haalt prijs- en weergegevens op, bewaart de historie op je installatie en berekent de prognose op je eigen apparaat.

![Stroomvoorspeller in Home Assistant](docs/screenshot-1080p.png)

## Installeren

Voeg `https://github.com/Timminater/timminaters-addons` toe als repository in de Home Assistant-appwinkel. Vernieuw de winkel en kies **Stroomvoorspeller**. Open de pagina vanuit de zijbalk. Home Assistant verzorgt de toegang via Ingress.

## Instellen en gebruiken

1. Kies bij **Instellingen → Stroomprijzen** een kwartiertarief uit Home Assistant of de Nederlandse marktprijs van Energy-Charts. Controleer het belastingveld en de gekozen eenheid. [Prijsbronnen en tariefcomponenten](docs/PRICES.md)
2. Kies bij **Voorspelling** welke methoden rekenen en welke methode het overzicht levert. Timestral gebruikt een model dat je na bevestiging downloadt. EpexPredictor gebruikt de Nederlandse marktprijs en vereist **Weersverwachting**. Voor een Home Assistant-tarief vraagt Epex om een bevestigde omrekening. [Installatie, weer en rekenmethoden](docs/METHODS.md)
3. Bekijk het prijsverloop en kies onder **Goedkoopste momenten** een blok van 1, 2, 3 of 5 uur. Bekende prijzen en voorspellingen zijn herkenbaar in de grafiek. De getoonde onzekerheidsband is indicatief.
4. Met **Bereken nu** laat je de ingeschakelde methoden opnieuw rekenen. Onder **Geavanceerd** stel je het controle-interval en het aantal rekenthreads in. Een automatische controle kan bestaande resultaten hergebruiken.

Timestral en EpexPredictor rekenen onafhankelijk. De actieve methode levert de getoonde voorspelling en de optionele prijs- en statusentiteiten via MQTT. Bij een bron- of modelprobleem zie je de fout en de laatste geslaagde berekening.

Timestral gebruikt met weer standaard zon, wind, weekenddagen en maximaal 28 dagen prijshistorie. Vanaf overmorgen komt er overdag een wind- en weekendcorrectie bij. **Oorspronkelijk** blijft beschikbaar onder **Geavanceerd**. De keuze geldt voor alle vier modelgroottes en verandert de modelbestanden op schijf niet.

## Mijn voorspelling en Modellen vergelijken

Onder **Analyse → Mijn voorspelling** zie je hoe goed je actieve methode het eerder deed. Klik een dag aan om de voorspelde prijzen naast de later gepubliceerde tarieven te bekijken. Je kunt ook zien hoeveel het gekozen goedkope blok in werkelijkheid afweek van het goedkoopst beschikbare blok.

Met **Modellen vergelijken** start je op eigen verzoek een afzonderlijke vergelijking. Kies meerdere modellen, een periode en een termijn. De app toont vooraf wat kan worden berekend en of een modeldownload nodig is. Vergelijk prijsfouten, rekentijd, processortijd, geheugen en de keuze van goedkope uren. [Meetmethode en uitleg bij de resultaten](docs/VERGELIJKEN.md)

## Data en opslag

Onder **Data & opslag** kun je bestanden bekijken, onderzoeksbronnen instellen, gegevens exporteren en lokale resultaten opruimen. NED, aanvullende verwachtingen van Energy-Charts en extra weergegevens dienen voor onderzoek. De opslagcontrole begint wanneer je dit tabblad opent.

De database staat in `/share/stroomvoorspeller`. De app zet een oud formaat bij de start gecontroleerd om. Er is tijdelijk schijfruimte nodig voor de omzetting. De analyse-export is een ZIP voor onderzoek en bevat onder meer prijzen, prognoses en beschikbare onderzoeks- en vergelijkingsgegevens. [Opslag, export en back-ups](docs/DATA.md)

## Lokale ontwikkeling

Bouw de Docker-image vanuit deze map.

```sh
docker build -t stroomvoorspeller-ha-app:local .
```

Gebruik voor lokale tests een tijdelijke map in de repository.

```sh
pytest --basetemp .pytest-tmp/stroomvoorspeller tests
```

[Architectuur](docs/ARCHITECTUUR.md) · [Historische modelcode en herkomst](docs/MODEL.md)
