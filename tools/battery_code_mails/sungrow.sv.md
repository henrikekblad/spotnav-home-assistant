Ämne: SpotNav: test av styrningen av din Sungrow-växelriktare

Hej,

Tack för att du vill testa SpotNavs styrning av din Sungrow-hybrid. Så här går det till.

**Före testet.** SpotNav styr en Sungrow bara via mkaisers Sungrow Modbus-YAML-paket, och bara medan inget annat styr
batteriet: EMS mode ska visa "Self-consumption mode (default)" och Battery forced charge discharge "Stop (default)".
Styr en aggregator eller ett VPP (EMS mode "VPP"), ett annat EMS eller ett schema i iSolarCloud batteriet, så bara
tittar SpotNav och skriver ingenting; testet väntar då. Sätt inte Forced mode för hand runt testet: SpotNav tar det för
ett annat system och håller sig borta i två dygn (en administratör kan häva det i kortets batteriavsnitt).

**Hårdvarutestet.** I SpotNav-kortet: Inställningar → Support → Hårdvarutest, tryck sedan på Start. Det är allt: du
behöver inte göra eller titta på något mer. Testet väntar själv på ett lämpligt tillfälle (huset drar mer än solen
ger, batteriet ligger mellan sina gränser, ingen bil laddar) och körs bara dagtid, 08–21. Det tar ungefär femton
minuter. Medan det pågår får dina telefoner med SpotNavs aviseringar ett meddelande med knappen "Stoppa testet".

Vad det gör, via paketets entiteter:

1. Hålla: Battery max discharge power till 10 W; batteriet slutar ladda ur (det lagrar fortfarande sol).
2. En liten nätladdning: Battery forced charge discharge power med testets effekt (högst 2 kW, mindre om säkringen
   kräver det), EMS mode "Forced mode", Battery forced charge discharge "Forced charge". Steget underkänns om
   växelriktaren själv slår tillbaka Forced mode, eller om batteriet laddar långt över den effekt det blev ombett.
3. Täcka huset: Battery forced charge discharge "Stop (default)", EMS mode "Self-consumption mode (default)", Battery
   max discharge power tillbaka.
4. En liten försäljning: tvångseffekten på 1 kW (mindre om exportsidan kräver det), EMS mode "Forced mode", Battery
   forced charge discharge "Forced discharge", sedan "Stop (default)" och self-consumption igen. Kontrolleras på
   samma sätt som laddningen.
5. Lämna tillbaka: allt som det var före testet.

Testet avbryts direkt och lämnar tillbaka om en skrivning inte läses tillbaka, om batteriet inte gör som det blir
tillsagt eller om en fas närmar sig huvudsäkringen. Resultatet skickas till mig av sig självt när testet är klart, så
länge Betatestare är på.

**Några frågor**, om du har tid (svara gärna på det här mejlet):

1. Din växelriktarmodell (SH-RS, SH-RT eller SH-T, och storlek), din batterimodell och de firmwaresträngar paketet
   visar (Inverter Firmware Version, ARM- och DSP-mjukvara, Communication Module Firmware Version).
2. Paketets releasedatum (överst i modbus_sungrow.yaml), om du använder filerna för flera växelriktare (`_inv_1`),
   och om Home Assistant når växelriktaren via dess LAN-port eller en WiNet-S, med eller utan Modbus-proxy.
3. Stämmer Battery level med procenten i iSolarCloud-appen, också när din min- och max-SoC inte är 0 och 100?
4. När appen visar att batteriet laddar, är Battery power negativ då?
5. Med sol på panelerna: tar en tvångsladdning med en viss effekt allt från nätet, eller räknas solen in? Är "Max.
   permitted charging power from AC" eller "Import power limit" satta i iSolarCloud?
6. Bara trefas: hur mycket visade din elmätare på L1, L2 och L3 under testets nätladdning?
7. Skriver något annat till växelriktaren: ett schema i iSolarCloud, installatörens tvångsladdningsfönster, en
   aggregator, ett annat EMS eller en laddboxstyrning?
8. Behåller Battery max discharge power sitt värde efter en omstart av växelriktaren?
9. Har Modbus-avläsningen någon gång fått växelriktaren att starta om? Vilket avläsningsintervall använder du?

**Avbryta.** Tryck på "Stoppa testet" i aviseringen, eller "Avbryt testet" i kortets hårdvarutest, när som helst.
Vill du sluta testa helt (då skickas inget mer): avmarkera Betatestare under Support.

**Om något blir kvar** (till exempel om Home Assistant startade om mitt i testet), återställ för hand i Home
Assistant: Battery forced charge discharge till "Stop (default)", sedan EMS mode till "Self-consumption mode
(default)", Battery max discharge power till ditt värde (ofta batteriets fulla effekt), och slå sedan av SpotNavs
batteriomkopplare.

Jag läser testets logg och svarar dig via e-post.

SpotNav

---8<--- code
Ämne: SpotNav: din kontrollkod för Sungrow

Hej,

Tack för att du körde hårdvarutestet. Jag har läst loggen och det ser bra ut, så här är kontrollkoden för din
installation:

{code}

Klistra in den i SpotNav-kortet: Inställningar → Support → Hårdvarutest → Kontrollkod, tryck sedan på Skriv in.
Mellanslag och radbrytningar spelar ingen roll. Koden gäller bara din Home Assistant-installation och din Sungrow.
Sedan kan du slå på styrningen i avsnittet Hembatteri ("Batteristyrning").

Vad styrningen gör på din Sungrow: en hållning sätter Battery max discharge power till 10 W; en nätladdning sätter
tvångseffekten, EMS mode "Forced mode" och "Forced charge"; en försäljning (bara i ett läge som säljer) likadant
med "Forced discharge"; varje återlämning sätter "Stop (default)", sedan
"Self-consumption mode (default)", och effekterna tillbaka. Växelriktaren har ingen dödmansgrepp-funktion i Forced
mode: en tvångsladdning fortsätter tills den blir tillsagd något annat, så SpotNav begränsar varje nätladdning för
fallet att Home Assistant stannar, och räknar hela laddningen på en fas. En försäljning som blir stående så fortsätter
tills batteriet når sin min-SoC: den ökar aldrig importen, men säljer till det pris timmarna råkar ha. När ett annat system (ett VPP, ett annat EMS,
ett schema) styr batteriet tittar SpotNav bara.

Efter en uppdatering av firmware eller paketet kontrollerar SpotNav batteriet själv; ingen ny kod behövs. Går den
kontrollen inte igenom ber kortet om hårdvarutestet igen.

I 30 dagar från nu skickar betatestet en rapport per natt, så att jag kan se hur styrningen går. Avmarkera
Betatestare under Support för att stoppa dem när du vill; koden fortsätter att gälla.

**Återställ för hand** om du någon gång behöver: Battery forced charge discharge till "Stop (default)", EMS mode till
"Self-consumption mode (default)", Battery max discharge power till ditt värde, och slå sedan av SpotNavs
batteriomkopplare.

SpotNav
