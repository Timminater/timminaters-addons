# Voorspellingen beoordelen en modellen vergelijken

Onder **Analyse** kun je terugkijken op de actieve methode of zelf een afzonderlijke modelvergelijking starten.

## Mijn voorspelling

Kies 7, 14, 30, 45, 90 of 180 dagen. De app beoordeelt het actieve model op zijn bewaarde ochtenduitgiftes, met de laatste live uitgifte vóór 12.00 uur per Nederlandse uitgiftedag. Als de prijs toen al bekend was, telt het kwartier niet mee. De app vergelijkt steeds met het tarief dat later voor datzelfde kwartier beschikbaar kwam.

- **Gemiddelde afwijking** geeft aan hoeveel de prognose en het later bekende tarief gemiddeld absolute verschillen.
- **Eerste 24 uur** telt alleen voorspellingen voor minder dan 24 uur vanaf hun uitgifte. De tabel toont ook de daaropvolgende blokken van 24 uur, tot zeven dagen vooruit.
- **Beoordeelde kwartieren** telt unieke leveringskwartieren. Hetzelfde leveringskwartier kan in meerdere ochtenduitgiftes voorkomen en dan meermaals meetellen in de gemiddelde fout.
- **Afwijking per dag** groepeert die fouten op de Nederlandse kalenderdag waarop de stroom geleverd wordt. Een lege dag heeft onvoldoende vergelijkbare prijsgegevens. Klik een dag aan om per kwartier de laatst geldige voorspelling, het bekende tarief en de oorspronkelijke uitgiftetijd te bekijken.
- **Het goedkoopste moment** meet de meerprijs van een voorspeld blok van 1, 2, 3 of 5 uur ten opzichte van het goedkoopst beschikbare blok van dezelfde lengte. De app telt voor elke leveringsdag alleen de laatste uitgifte met een volledige lokale dag aan vergelijkbare kwartieren. Zo'n dag bevat 92, 96 of 100 kwartieren. Bij gelijke voorspelde kosten kiest de app het vroegste blok. De uitkomst geldt voor gelijkmatig stroomverbruik tijdens het blok.

Bij een modelwissel begint de beoordeling met de gekozen versie. Als die geen ochtenduitgiftes heeft binnen de periode, kan de laatst bewaarde versie van dezelfde methode en hetzelfde tarief zichtbaar zijn. De gegevens vermelden welke versie je bekijkt. Een foutmelding toont de recente modelstatus en het laatste succes. Kies een ruimere periode als de laatst werkende resultaten buiten beeld vallen.

## Modellen vergelijken

1. Open **Modellen vergelijken → Nieuwe vergelijking**.
2. Selecteer minstens twee modellen. Kies een vooraf ingestelde periode of vul een datumbereik in. Kies de voorspelduur van 24, 48, 72 of 168 uur.
3. Bekijk hoeveel bruikbare uitgiftes de app heeft gevonden en welke bestanden ontbreken. De getoonde ruimte en rekentijd zijn schattingen. Bevestig zo nodig de Timestral-download en de licentie.
4. Start de vergelijking. De app verwerkt maximaal één model tegelijk en laat live berekeningen voorgaan. Je kunt een vergelijking pauzeren, hervatten of annuleren. Na een onderbreking door een herstart moet je zelf hervatten.
5. Kies een opgeslagen vergelijking en bekijk de tabel en grafieken per uitgifte, dag of voorspeltermijn. Via de onderhoudsopties kun je resultaten later verwijderen.

Een vergelijking gebruikt per bruikbare ochtend één opgeslagen uitgifte. De Timestral-modellen krijgen dezelfde prijshistorie, kalender en eventuele weerinvoer uit die uitgifte. Epex hergebruikt waar mogelijk de bestaande, gelijktijdige live voorspelling. Vink **Ontbrekende Epex-voorspellingen achteraf berekenen met archiefweer** alleen aan als je een reconstructie wilt. Dan gebruikt Epex voor de doeluren een eerder uitgegeven weerbericht uit het GFS-archief. Het weer en trainingsarchief kunnen afwijken van de oorspronkelijke live bron.

Voor de onderlinge vergelijking krijgen de geselecteerde modellen dezelfde uitgiftetijden en doelkwartieren waar ze allemaal een geldig resultaat voor hebben. Minder dekking betekent minder vergelijkingsparen. De tabellen houden opgeslagen livevoorspellingen, opnieuw berekende Timestral-uitkomsten en Epex-reconstructies herkenbaar. Een vergelijking wijzigt de actieve methode, grafiek en MQTT-uitvoer niet.

### Wat betekenen de cijfers?

| Cijfer | Uitleg |
| --- | --- |
| Gemiddelde prijsfout | De gemiddelde absolute afstand tot het later gepubliceerde tarief. Een lagere waarde betekent dat de voorspelling gemiddeld dichterbij zit. |
| Richting van de fout | Gemiddelde voorspelde prijs min het bekende tarief. Een positieve waarde betekent een overschatting. |
| Goedkoopste twee uur | De gemiddelde meerprijs van het gekozen blok tegenover het goedkoopste blok dat werkelijk beschikbaar was. |
| Verstreken tijd | De tijd die het rekenproces nodig had, inclusief opstarten en laden. |
| Processortijd | Opgetelde rekentijd van de gebruikte threads. Deze kan hoger zijn dan de verstreken tijd. |
| Piekgeheugen | Het hoogste gemeten geheugengebruik van het rekenproces. |

Een streepje betekent dat de betreffende meting ontbreekt. Dit kan voorkomen bij een fout of bij eerder opgeslagen voorspellingen zonder oude resourcemeting. Twee methoden kunnen qua gemiddelde fout dicht bij elkaar liggen en toch verschillende goedkope uren aanwijzen. Bekijk daarom ook de meerprijs als je apparatuur op voordelige momenten wilt laten draaien.

## Wat eerder is gemeten

Een historische test van Timestral 123M vergeleek 14.974 voorspelde kwartieren uit 27 uitgiftes. Met zon, wind, 28 dagen prijshistorie en de wind- en weekendcorrectie daalde de gemiddelde prijsfout van 6,730 naar 6,155 cent/kWh. De meerprijs bij de keuze van twee aaneengesloten goedkope uren liep in dezelfde proef op van 0,796 naar 0,943 cent/kWh. In andere perioden kunnen de resultaten verschillen. [Rekenmethoden en andere lokale modelmetingen](METHODS.md)

Extra Nederlandse energie- en weergegevens kun je bewaren onder **Data & opslag**. Deze opslag is bedoeld om latere experimenten mogelijk te maken. [Bronnen beheren en gegevens exporteren](DATA.md)
