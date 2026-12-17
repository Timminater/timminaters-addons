# Changelog

## 0.2.22

- Alle Timestral-modellen gebruiken met weer standaard zon, wind, weekendinformatie en maximaal 28 dagen prijzen. Vanaf overmorgen geldt overdag een wind- en weekendcorrectie. De oorspronkelijke variant blijft beschikbaar.
- Analyse opent met je eigen voorspelling. Bekijk de afwijking per dag en per termijn, de kwartierprijzen en de kosten van het gekozen verbruiksmoment.
- Vergelijk zelf Timestral-modellen met één voorspelling per ochtend over standaard zeven dagen. Bekijk de afwijking, rekentijd en het geheugengebruik. Ontbrekende modellen worden pas na bevestiging gedownload.
- EpexPredictor gebruikt bij het vergelijken standaard bewaarde voorspellingen. Je kunt ontbrekende dagen apart laten narekenen met historisch weer.
- De automatische A/B-proeven zijn vervallen. Onderzoeksgegevens zoals NED kun je blijven verzamelen en beheren in Data & opslag.
- In Instellingen krijgt elke ingeschakelde methode een eigen onderdeel onder Voorspelling. Data & opslag biedt beheer van losse modellen, onderzoeksgegevens, exports en vergelijkingen.
- Het overzicht toont fouten van elke ingeschakelde methode. EpexPredictor controleert de benodigde bronbestanden en herstelt beschadigde bestanden afzonderlijk. Een historische reconstructie gebruikt eerder uitgegeven GFS-weer voor de doelperiode.
- Compactere opslag van kwartieren en bronopnamen met automatische controle en omzetting. De nieuwe versie kan de oude database blijven gebruiken als er onvoldoende ruimte voor omzetting is.
- Extra weerreeksen per locatie en de gebruikte Epex-invoer worden lokaal bewaard. Langere bewaring van dagscores is een afzonderlijke keuze en staat standaard uit.

## 0.2.21

- Zet een oude database bij de eerste start eenmalig om naar het compacte formaat. Na controle vervangt de app het oorspronkelijke bestand, zodat de bespaarde schijfruimte vrijkomt.
- Tijdens de omzetting toont de app een opstartmelding. Bij onvoldoende ruimte of een mislukte controle start de app met de bestaande database en geeft het logboek de reden.

## 0.2.20

- NED-aanvragen gebruiken kalenderdatums, zoals NED vereist voor reguliere API-sleutels. Stroomvoorspeller filtert de opgehaalde gegevens vervolgens lokaal op de exacte benodigde uren.
- Bij geweigerde aanvraagparameters toont Analyse nu de oorzaak apart van sleutel- en verbindingsfouten.

## 0.2.19

- Stroomvoorspeller identificeert zich bij NED met een eigen clientnaam. De standaard Python-clientnaam werd geblokkeerd voordat NED de API-sleutel kon controleren.
- Bij een mislukte aanvraag maakt de melding onderscheid tussen een blokkade van de verbinding en een ongeldige of verlopen API-sleutel.

## 0.2.18

- Eenvoudigere uitleg op het overzicht, in Analyse en bij Data & opslag.
- Kies in Instellingen eerst de databronnen en daarna de voorspelling. EpexPredictor vereist weer. Timestral gebruikt de weersverwachting als je deze inschakelt.
- Download alle bewaarde analysegegevens of kies een periode. De ZIP-download heeft geen limiet van 32 MiB meer.

## 0.2.17

- Beheer NED-dataverzameling in **Instellingen → NED-gegevens verzamelen**. Na inschakelen verschijnen het sleutelveld, de aanvraaglink en de optionele A/B-test. Het sleutelveld is verhuisd uit de Home Assistant-add-onconfiguratie.
- Als Home Assistant de oude sleutel nog aan de add-on doorgeeft, neemt Stroomvoorspeller deze over. Anders vul je de sleutel opnieuw in bij Instellingen.

## 0.2.16

- Met een eigen `ned_api_key` archiveert de app elke drie uur de beschikbare Nederlandse verbruiks-, zon- en windgegevens en de berekende restvraag. Vul de sleutel in bij de Home Assistant-appconfiguratie en herstart de app.
- Zet voor gepaarde voorspellingen bij Instellingen de regionale weerinformatie voor Timestral en **A/B-test met Nederlandse restvraag** aan. Analyse toont hoe de extra invoer presteert zodra er werkelijke kwartiertarieven beschikbaar zijn.
- Energy-Charts-verwachtingen worden apart verzameld voor latere analyses. Timestral en EpexPredictor blijven afzonderlijke methoden. De documentatie bevat lokale vergelijkingen van Timestral-modellen en weersignalen.
- De grafiek laadt direct uit opgeslagen gegevens. De opslagcontrole start bij het openen van Data & opslag. Runhistorie kan compacter worden opgeslagen en automatische berekeningen houden rekening met gewijzigde invoer.

## 0.2.15

- Goedkoopste momenten beginnen niet meer in het verleden; de volledige gekozen duur blijft beschikbaar.

## 0.2.14

- Database verplaatst naar `/share/stroomvoorspeller`; een bestaande database uit `/media` of `/data` wordt automatisch veilig overgezet.

## 0.2.13

- SQLite-database naar `/media/stroomvoorspeller` verplaatst; bij de eerste start wordt een bestaande database inclusief WAL veilig overgezet.
- De opslagindicator telt de externe database mee. De oude databasebestanden worden bovendien uitgesloten van appback-ups.

## 0.2.12

- Herstelt lege Timestral-weerdata bij het wisselen van weergebied: de regionale cache wordt direct geraadpleegd, zonder extra verouderde uurblokkering. De gedeelde drie-uurscache en aanvraagbudgetten blijven gelden.
- Live Timestral toont de werkelijke weerbronfout of afkoelperiode, in plaats van ten onrechte te adviseren Open-Meteo te kiezen.
- Historisch weer ophalen voor 1, 4 of 10 punten via oude GFS-modelruns (Single Runs API), met historische context voor Timestral. Een keuze bij de historische test bepaalt of ontbrekende snapshots uit het archief mogen worden aangevuld. Archiefscores krijgen een aparte versie en zichtbaar label; uitsluitend destijds opgeslagen verwachtingen blijft een optie.
- Ontbrekende historische verwachtingen worden bij de optie alleen opgeslagen expliciet overgeslagen; dit wordt niet als verkeerde huidige broninstelling gemeld.

## 0.2.11

- Weergebied instelbaar: één lokale locatie, vier Nederlandse punten (standaard) of tien punten inclusief buurlanden. Adaptief/v4 gebruiken een gebiedsgemiddelde; Epex gebruikt kenmerken per punt en een aparte featurecache.
- Optionele, standaard uitgeschakelde Timestral-weerkenmerken: historische en toekomstige zon, wind en temperatuur via dezelfde regionale Open-Meteo-aanvraag. Alle vier modelgroottes ondersteund, aparte scoreversie, zonder extra gewichten te downloaden.
- Gedeelde, persistente Open-Meteo-cache en aanvraaglimieten voor app en Epex-processen. Actuele datasets minimaal drie uur hergebruikt, historische ranges dertig dagen; fouten tellen mee, 429/503 pauzeren aanvragen en respecteren Retry-After. Herstarten en handmatig rekenen omzeilen de limieten niet.
- Historische weerinvoer voor adaptief/v4 en Timestral gebruikt uitsluitend toen opgeslagen snapshots; ontbrekende oude verwachtingen worden niet door actueel weer vervangen. Geen gegarandeerde nauwkeurigheidswinst door meer locaties.

## 0.2.10

- Historische tabel en vergelijkingsgrafieken tonen nu aparte horizons voor elke dag tot zeven dagen vooruit.
- Historische tests hebben een keuze tussen 48 uur en 7 dagen per uitgifte. De zevendaagse test gebruikt maximaal zeven oudere uitgiftes met een volledig verstreken horizon; minimaal 21 dagen prijsarchief nodig. De lichtere 48-uursoptie blijft beschikbaar vanaf 16 dagen.
- Instellingen verduidelijken de weerinvoer per methode: lokale bron voor adaptief/v4, vier vaste punten uit het Epex-NL-profiel en geen weerinvoer voor Timestral. Geen nieuwe weerlocaties of internationale Epex-stap toegevoegd.

## 0.2.9

- De kop van de interface gebruikt weer het echte Stroomvoorspeller-appicoon in plaats van het tijdelijke bliksemteken.

## 0.2.8

- Goedkoopste momenten staan altijd zichtbaar op Overzicht, zonder uitvouwen.
- Begin- en eindtijden van goedkope momenten tonen ook de weekdag, bijvoorbeeld Za 24 okt, 13:15 – Za 24 okt, 14:15.

## 0.2.7

- Rustiger Overzicht met expliciet model en versie bij de prognose; bronnen, kwaliteit en goedkope momenten zijn uitklapbaar.
- Analyse met foutbalken, prognoselijnen naast werkelijke tarieven en dagelijkse fouten, gefilterd op methoden, live/historisch, periode en horizon. Alleen gemeenschappelijke uitgiftes en doelkwartieren worden onderling vergeleken.
- Opslag en export verplaatst naar Data & opslag; oude detailtabellen blijven uitklapbaar beschikbaar.
- Timestral krijgt instelbare expliciete weekendinformatie in Nederlandse tijd, met aparte scores en kalibratie. Bestaande modelgewichten blijven behouden. Geen vaste weekendkorting of nauwkeurigheidsgarantie.

## 0.2.6

- Lokaal adaptief v2 valideert voor 24–48 uur de uiteindelijke mix met v4, inclusief volledig terugvallen op v4. Alleen eerder geëindigde en beschikbare validatiedoelen worden gebruikt; andere horizons houden de v1-berekening.
- Zeven begrensde historische validatie-uitgiftes met gedeelde doelkwartieren voor alle kandidaten; gecachte analogieën en niveaus zonder nieuwe ML-dependencies.
- Historische tests rekenen nu 48 uur per uitgifte door. Analyse toont 0–24 en 24–48 uur apart. Opnieuw uitgevoerde historische runs met dezelfde uitgiftetijd krijgen voorrang.
- Nieuwe modelidentiteit adaptive-quarter-2 houdt scores en kalibratie gescheiden van v1; oude data blijft bewaard.

## 0.2.5

- Opslagindicator met uitsplitsing voor database, Timestral-modellen, Epex-cache en overige appdata.
- Bevestigde opruimacties voor gegevens ouder dan een instelbaar aantal dagen, Epex-cache en ongebruikte Timestral-modellen; gekozen model en instellingen blijven behouden. Database wordt na verwijderen zo mogelijk verkleind.
- Lokale analyse-export als ZIP: prijzen en publicatiehistorie, prognoses, modelversies, relevante weerinvoer en geselecteerde instellingen. Entiteiten geanonimiseerd; geen tokens, locatiecoördinaten, ruwe HA-antwoorden of modelgewichten.
- Export begrensd tot 32 MiB met selecteerbare periode; geen automatische upload. Opslagbeheer werkt ook via ingress en op mobiel.

## 0.2.4

- Timestral-modelkeuze: 5M, 28M, 123M of 209M. Nieuwe installaties krijgen 28M als standaard; bestaande 209M-instellingen, bestanden en scores blijven behouden.
- Handmatige download per variant, eigen modelmap en gepinde revisie met SHA-256 voor gewichten en configuratie. Wisselen start geen download.
- Gekozen variant zichtbaar in de methodevergelijking, met aparte scores en kalibratie per variant. Een lopende berekening met het vorige model wordt gestopt.
- Downloadgrootte en licentielink volgen de selectie; toestemming moet opnieuw worden aangevinkt na wisselen.

## 0.2.3

- 25 leveranciersvoorstellen uit de Tweakers-tabel (peildatum 04-08-2026), met expliciete btw-basis en bronvermelding.
- Eén lokale tarieflijst voor EpexPredictor naar HA en Energy-Charts all-in; die all-in-reeks voedt ook grafiek, modelinvoer, evaluatie en MQTT.
- Nieuwe voorstellen begrensd vanaf de peildatum tot eind 2026; geen onbewezen historische tarieven. Bestaande eigen componenten en het Zonneplan-profiel blijven behouden.
- Energy-Charts-leverancierskeuze vult opslag en periode in; Eigen tarief laat componenten aanpassen. Vattenfalls zes decimalen blijven behouden.

## 0.2.2

- Leverancierskeuze voor de Epex-omrekening naar HA-tarieven: Zonneplan-afname incl. belasting/btw met automatische 2026-waarden, of Eigen tarief.
- Bestaande handmatige omrekeningen blijven behouden; het Zonneplan-profiel wordt buiten 2026 geweigerd.
- Omrekenvelden alleen zichtbaar bij Eigen tarief en HA als prijsbron.

## 0.2.1

- EpexPredictor NL en Timestral-209M rekenen volledig in de add-on; externe service-URL's en de losse Timestral-service verwijderd.
- Ingebouwd Epex NL LightGBM-model, brondata-cache en instelbare trainingsperiode van 30–180 dagen.
- Handmatig bevestigde Timestral-modeldownload met status, voortgang, gepinde gewichten en SHA-256-verificatie; inferentie blijft strikt offline.
- Eén lokaal ML-proces tegelijk, 1–4 instelbare CPU-threads en vrijgave van model-RAM na iedere run; uitschakelen stopt lopend ML-werk.
- Ook Epex kan historisch lokaal terugrekenen, apart van live prestatiemetingen.
- Debian slim-basis met ingebouwde CPU-bibliotheken voor amd64 en aarch64; de modelgewichten blijven optioneel onder /data.

## 0.2.0

- Adaptieve lokale kwartiermethode met historische patroonkeuze en niveaucorrectie.
- Afzonderlijke schakelaars voor Lokaal adaptief, oorspronkelijke v4, EpexPredictor NL en Timestral-209M; keuze van actieve methode voor grafiek/MQTT.
- Optionele aparte Timestral CPU-service met tijdelijk inferentieproces en gepinde modelgewichten.
- Gescheiden live/historische methodevergelijking, gepaarde MAE en begrensde handmatige terugrekening op bestaand kwartierarchief.
- Instelbare initiële HA-historie (14–180 dagen); historische reconstructies tellen niet mee voor live kalibratie.
- Gepubliceerde Energy-Charts-kwartieren tellen ook mee als echte prijzen voor evaluatie en archiefdekking.

## 0.1.7

- Nederlandse Energy-Charts-marktprijzen als onafhankelijke bron, zonder Zonneplan-integratie.
- Keuze voor kale beursprijs of all-in-afnameprijs met instelbare leverancier, energiebelasting, btw, inkoopvergoeding en geldigheidsperiode.
- Zonneplan-tariefvoorstel voor 2026, Tibber met gecontroleerde handmatige vergoeding, en eigen tarief.
- Twee extra MQTT-sensoren bij de marktbron: huidige kale prijs en huidige all-in-prijs in EUR/kWh, met bronmetadata en verval op de kwartiergrens.
- Gescheiden prijsarchieven en modelruns per tariefconfiguratie; beperkte actuele marktsnapshots houden opslaggebruik beheersbaar.
- Bestaande Home Assistant-prijsbron blijft beschikbaar.

All-in betreft afname per kWh; vaste maandkosten, netbeheerkosten, saldering en terugleververgoeding zijn niet inbegrepen.
