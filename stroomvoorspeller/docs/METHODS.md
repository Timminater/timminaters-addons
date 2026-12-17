# Lokale rekenmethoden

Timestral en EpexPredictor berekenen hun eigen kwartierprijzen in de add-on. Onder **Instellingen → Voorspelling** kies je welke methoden rekenen. De actieve methode levert de grafiek en de optionele MQTT-uitvoer. De andere methode kan zijn eigen uitkomsten opslaan als die is ingeschakeld. Als je beide uitschakelt, blijven bekende tarieven zichtbaar. Historische uitkomsten van Lokaal adaptief en oorspronkelijke v4 blijven alleen in het archief beschikbaar.

## Timestral

Kies onder **Instellingen → Timestral** het model dat je wilt gebruiken. Open de modellicentie en bevestig het downloaden. Een gewone berekening downloadt geen gewichten. De app controleert de versie en bestandshashes en meldt het als de modelbestanden ontbreken of beschadigd zijn.

| Model | Afgeronde downloadgrootte | Gebruik |
| --- | ---: | --- |
| 5M | 21 MB | Kleinste model |
| 28M | 111 MB | Standaardmodel bij een nieuwe installatie |
| 123M | 490 MB | Middelgroot model |
| 209M | 837 MB | Grootste model |

Gewichten komen van Hugging Face en blijven lokaal beschikbaar in `/data/models`. Een update wist de modellen niet. De downloadgrootte zegt weinig over het werkgeheugen. Het grotere model vraagt doorgaans meer tijd en geheugen. De gewichten hebben een Modified MIT-licentie met voorwaarden voor bedrijven boven de beschreven omzetgrens. [Modellicentie](https://huggingface.co/mistralai/Timestral-123M/blob/main/LICENSE)

### Met weersverwachting

Voor alle vier modelgroottes gebruikt **Zon en wind met weekendcorrectie** maximaal 28 dagen kwartierprijzen, zonnestraling, wind op 10 meter en Nederlandse weekenddagen. Temperatuur wordt in deze variant overgeslagen. Vanaf overmorgen geldt tussen 06.00 en 20.00 uur in Nederland de volgende aanpassing.

1. Trek de windsnelheid in m/s af van 4. Begrens het resultaat tot −2 tot +2 cent/kWh.
2. Trek op zaterdag en zondag nog 3 cent/kWh af.
3. Pas het totale verschil toe op de prijs en op beide grenzen van de onzekerheidsband.

Kies onder **Geavanceerd** de variant **Oorspronkelijk** om de zelf gekozen prijshistorie, kalenderkeuze en temperaturen weer te gebruiken. De versie-identiteit verschilt per modelgrootte en configuratie. Terugschakelen kan weer eerder bewaarde voorspellingen van diezelfde versie beschikbaar maken.

Zonder weersverwachting gebruikt Timestral de ingestelde prijshistorie en kalenderkeuze zonder de windcorrectie. Voor een berekening zijn minimaal 192 bekende kwartieren nodig. Het model gebruikt ook al gepubliceerde, aaneengesloten tarieven als context. Ontbrekende prijzen blijven ontbrekend en negatieve prijzen zijn toegestaan. De getoonde onder- en bovengrens zijn modeluitkomsten. Het werkelijke tarief kan erbuiten vallen.

## EpexPredictor NL

Epex gebruikt een lokaal getraind LightGBM-model voor de Nederlandse markt. Het leest marktprijzen van Energy-Charts en weersverwachtingen van Open-Meteo. Het Nederlandse model heeft geen ENTSO-E-token nodig. Er worden geen voorspellingen opgehaald bij een externe Epex-server. [Upstream EpexPredictor, BSD 3-Clause](https://github.com/b3nn0/EpexPredictor)

De training gebruikt alleen marktkwartieren die aan het begin van de berekening zijn verstreken. De instelling **Trainingsdagen** staat standaard op 180 en kan tussen 30 en 180 liggen. Voor de training moeten minimaal veertien dagen aan complete prijs- en weerkwartieren beschikbaar zijn. Bij dezelfde trainingsgegevens en modelparameters kan Epex het getrainde model uit de cache hergebruiken.

Met Energy-Charts gebruikt Epex de ingestelde kale prijs of de ingestelde gedateerde tariefcomponenten. Voor een kwartiertarief uit Home Assistant is een expliciet bevestigde omrekening vereist. Controleer het belastingveld en je leverancier.

```text
HA-prijs in EUR/kWh = marktprijs in EUR/kWh × vermenigvuldiger + vaste opslag
```

Onder **Instellingen → EpexPredictor NL** kun je de benodigde markt- en weergegevens controleren. De diagnose vertelt welke lokale bronbestanden gebruikt kunnen worden. Als een cachebestand beschadigd is, probeert Epex de betreffende afgeleide gegevens opnieuw op te bouwen. Bij een bronstoring of gebrek aan vrije ruimte kan deze poging mislukken. De historische prijzen en voorspellingen blijven bewaard. Kijk bij de status naar de laatste geslaagde uitgifte en de meest recente fout.

## Weerlocaties per methode

| Weergebied | Locaties |
| --- | --- |
| Nederland | Vier punten verdeeld over Nederland en de Noordzee |
| Nederland en buurlanden | Tien punten, inclusief grensgebieden en windgebieden |
| Eén lokale locatie | De opgeslagen breedtegraad en lengtegraad |

Timestral gebruikt gemiddelden van de geselecteerde locaties per uur voor de relevante weersvariabelen. Epex gebruikt aparte waarden per locatie voor onder meer wind op 80 meter, temperatuur, instraling, luchtdruk en luchtvochtigheid. De twee methoden gebruiken verschillende kenmerken en kunnen daarom verschillende bronopnamen nodig hebben. Kies **Extra weergegevens per locatie** bij **Data & opslag** om uitgebreidere weeropnamen voor latere analyse te bewaren.

Een verkeerde of oude weersopname geeft een bronmelding. De app kan bij een probleem bruikbare, passende weergegevens uit de cache lezen. Voor een Timestral-prognose met weer is een volledige verwachting voor de gevraagde doelperiode vereist. Ontbrekende waarden worden niet verzonnen.

De toepassingen delen een Open-Meteo-cache en een aanvraagbudget. Bij een afkoelperiode toont de app de reden. Herstarten en handmatig opnieuw rekenen omzeilen die periode niet. Houd rekening met de voorwaarden en limieten van de bron. [Open-Meteo](https://open-meteo.com/)

## Rekentijd en modelvergelijking

Timestral en Epex draaien in aparte tijdelijke processen. Er rekent maximaal één model of modeldownload tegelijk. De instelling **CPU-threads** begrenst dat proces tot één tot vier threads. Een gewoon live verzoek krijgt voorrang op een losse vergelijking.

De automatische controle kan een bestaande run hergebruiken. Normaal geldt een minimumafstand van vijftien minuten voor Timestral en een uur voor Epex. Als beide methoden zijn ingeschakeld, probeert de add-on bij de eerste geschikte cyclus vanaf 08.00 UTC een gemeenschappelijke ochtenduitgifte te maken. Een recente bronfout kan een methode tijdelijk tegenhouden.

De afzonderlijke vergelijking in Analyse gebruikt opgeslagen prijscontext en weerverwachtingen uit de gekozen periode. Een optionele Epex-reconstructie gebruikt voor de toekomst een eerder GFS-weerbericht. De oorspronkelijke live uitkomst en een achteraf berekende uitkomst krijgen afzonderlijke labels. [Uitleg van de vergelijking](VERGELIJKEN.md)

## Lokale vergelijking van de vier Timestral-modellen

Een historische test van november 2026 vergeleek zeven bewaarde uitgiftes met hun oorspronkelijke context. Alle vier modellen kregen dezelfde invoer en werden met dezelfde later opgeslagen tarieven vergeleken. De tabel vat 4.316 gemeenschappelijke uitgifte-kwartierparen samen.

| Model | Gemiddelde prijsfout in ct/kWh | Verstreken seconden | CPU-seconden | Piekgeheugen in MiB |
| --- | ---: | ---: | ---: | ---: |
| 5M | 6,83 | 4,51 | 4,08 | 265 |
| 28M | 5,76 | 5,47 | 6,34 | 406 |
| 123M | 4,68 | 11,04 | 16,75 | 1.130 |
| 209M | 5,06 | 16,05 | 26,04 | 1.792 |

Gemeten op Windows met een Ryzen 7 7735HS, PyTorch 2.6.0 CPU en twee rekenthreads. Elke uitgifte startte een nieuw proces. De tijd en piek omvatten het laden en controleren van de modelbestanden. Het resultaat beschrijft deze steekproef en testmachine.

![Vier Timestral-modellen naast latere kwartiertarieven](timestral-vergelijking.png)

De [historische brondatatest](TIMESTRAL-BRONDATATEST.md) beschrijft aanvullende proeven met weerlocaties, weergegevens en kalenderinformatie. `tools/benchmark_timestral.py` kan de vier modellen lokaal vergelijken op een afgesloten databasekopie.

## Oorsprong en licenties

De add-on bevat de officiële Timestral-inferentiecode op commit `a534bdbd244d64f3d9d743f46c7bf6fc330ed4ff` en EpexPredictor-modules op commit `676ed37da4968c4a94d3fece39b948d5988ff580`. De rekenregels en licentiebestanden staan in [de ingebouwde broncode](../app/vendor/README.md). De Nederlandse marktdata komen van Energy-Charts, Fraunhofer ISE, Bundesnetzagentur en SMARD.de onder CC BY 4.0. [Energy-Charts API](https://api.energy-charts.info/)
