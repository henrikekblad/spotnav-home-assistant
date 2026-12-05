Ämne: SpotNav: test av styrningen av ditt Deye/Sunsynk-batteri

Hej,

Tack för att du vill testa SpotNavs styrning av ditt Deye/Sunsynk-batteri. Så här går det till.

**Hör av dig först.** Styrningen av Deye testas en anläggning i taget, i ordning. Har du inte hört av dig till mig
än, svara på det här mejlet innan du kör testet, så säger jag när det passar. Inget skrivs för styrningen förrän jag
läst ditt test och skickat en kontrollkod för din installation.

**Före testet.** SpotNav tar bara över batteriet medan växelriktarens *Time of Use* står på Disabled (av): med Time
of Use på kör växelriktaren sina egna program och SpotNav bara tittar på. Använder du Sunsynk-tillägget (kellerza),
lägg till sensorgruppen "battery" (eller "advanced") i dess SENSORS-inställning, så att *Battery Max Charge current*
och *Battery Max Discharge current* når Home Assistant. Med Solarman-integrationen (davidrapan) finns de redan.

**Hårdvarutestet.** I SpotNav-kortet: Inställningar → Support → Hårdvarutest, tryck sedan på Start. Det är allt: du
behöver inte göra eller titta på något mer. Testet väntar själv på ett lämpligt tillfälle (huset drar mer än solen
ger, batteriet ligger mellan sina gränser, ingen bil laddar) och körs bara dagtid, 08–21. Det tar ungefär tio
minuter. Medan det pågår får dina telefoner med SpotNavs aviseringar ett meddelande med knappen "Stoppa testet".

Vad det gör på en Deye/Sunsynk, och bara medan Time of Use är av:

1. Hålla: Battery Max Discharging Current till 0 A, så att batteriet slutar täcka huset.
2. Nätladdningen hoppas över här: strömgränserna laddar aldrig en Deye från nätet (det gör bara den valfria delen
   med tidsprogrammet nedan).
3. Täcka huset: urladdningsgränsen tillbaka och Battery Max Charging Current till 0 A, så att batteriet täcker
   huset och inte lagrar något.
4. Lämna tillbaka: Battery Max Charging Current och Battery Max Discharging Current till de värden de hade.

Testet avbryts direkt och lämnar tillbaka om en skrivning inte läses tillbaka, om batteriet inte gör som det blir
tillsagt eller om en fas närmar sig huvudsäkringen. Resultatet skickas till mig av sig självt när testet är klart,
så länge Betatestare är på.

**Nätladdning och försäljning via tidsprogrammet (bara Solarman).** Med Solarman-integrationen lägger hårdvarutestet
till två steg, ungefär 15 minuter till, efter de fyra ovan (inget att slå på; på en modell vars tidsprogram SpotNav
inte kartlagt hoppas de över):

5. tou_mask: SpotNav sparar ditt tidsprogram, veckodagarna, nätladdningsströmmen och max sell power, och skriver
   sedan ett litet nätladdningsprogram över klockslaget just nu (ungefär 1,5 kW, under säkringen). Först med bara
   gårdagens veckodag vald i Time of Use: batteriet får inte ladda från nätet. Sedan med bara dagens: det ska ladda,
   och inte mycket fortare än det ombads. Sedan bara gårdagens igen: laddningen ska sluta. Det är detta som gör att
   ett tidsprogram som SpotNav skrivit upphör av sig självt om Home Assistant stannar.
6. tou_persist: tidsprogrammet ska fortfarande läsas som skrivet efter fem minuter.
7. sale (1-fas, bara i Selling First med ditt eget tidsprogram på; hoppas annars över): ett litet säljprogram över
   klockslaget just nu (ungefär 1 kW, under säkringen), med dagens veckodag vald. Batteriet ska ladda ur ungefär så
   mycket mer än det gjorde för huset, och sluta när bara gårdagens veckodag är vald igen. Det provas först utan programmets
   säljflagga och sedan med den, så loggen visar om din firmware behöver den.

Sedan skrivs ditt eget program, veckodagarna, strömmen och max sell power tillbaka exakt. Försäljning via
tidsprogrammet öppnas först när steg 7 gått igenom.

Nätladdning kräver att växelriktarens egen *Battery Grid Charging* är på; SpotNav slår aldrig på den. Titta gärna i
appen efteråt att sidan för tidsprogrammet ser ut som före testet.

Det som skulle hjälpa mig mest med tidsprogrammet, om du kan:

* Firmware för båda korten (*Device Control Board Firmware Version* och *Communication Board*), 1-fas eller 3-fas,
  LV- eller HV-batteri, och loggern (modell på wifi-stickan).
* Ett strömavbrottstest, bara om du känner dig trygg med det: ändra ett programs SoC i appen, stäng av växelriktaren
  (AC och DC) och slå på igen, och berätta om värdet fanns kvar. Samma sak för *Battery Grid Charging Current* och
  *Export Surplus Power*.
* Om Home Assistant någon gång varit avstängt i två dygn: var Time of Use av av sig självt efteråt, och täckte
  batteriet fortfarande huset eller stod det still?
* På en 1-fas växelriktare i Selling First: exporterar ett program med lägre SoC än batteriets nivå med programmets
  effekt, upp till *Export Surplus Power*? Visar din app en säljflagga per program?
* Hur mycket växelriktarens klocka skiljer från Home Assistants, och om den driver.
* Om någon inställning någon gång försvunnit, eller om wifi-stickan slutat svara efter flera skrivningar i rad.

**Avbryta.** Tryck på "Stoppa testet" i aviseringen, eller "Avbryt testet" i kortets hårdvarutest, när som helst.
Vill du sluta testa helt (då skickas inget mer): avmarkera Betatestare under Support.

**Om något blir kvar** (till exempel om Home Assistant startade om mitt i testet), återställ för hand i Home
Assistant: sätt Battery Max Charging Current och Battery Max Discharging Current till dina värden (ofta batteriets
max), och slå sedan av SpotNavs batteriomkopplare.

Tre saker som hjälper mig att läsa loggen, om du vet dem: växelriktarens modell (till exempel SUN-12K-SG04LP3-EU)
och firmware, vilken integration och version du använder, och om något annat skriver till växelriktaren (Deye- eller
Sunsynk-appens schema, Predbat, evcc, Solar Assistant). Om du vet, eller kan fråga din installatör: säger Deye om
tidsprogrammets inställningar sparas i flashminnet, och hur många skrivningar det tål?

Jag läser testets logg och svarar dig via e-post.

SpotNav

---8<--- code
Ämne: SpotNav: din kontrollkod för Deye/Sunsynk

Hej,

Tack för att du körde hårdvarutestet. Jag har läst loggen och det ser bra ut, så här är kontrollkoden för din
installation:

{code}

Klistra in den i SpotNav-kortet: Inställningar → Support → Hårdvarutest → Kontrollkod, tryck sedan på Skriv in.
Mellanslag och radbrytningar spelar ingen roll. Koden gäller bara din Home Assistant-installation och din
Deye/Sunsynk. Sedan kan du slå på styrningen i avsnittet Hembatteri ("Batteristyrning").

Vad styrningen gör på din Deye/Sunsynk: den sätter bara de två strömgränserna (Battery Max Charging Current och
Battery Max Discharging Current), och bara medan Time of Use är av. Utan delen med tidsprogrammet nedan laddar den
aldrig från nätet, säljer aldrig och ändrar aldrig dina tidsprogram. Den skriver bara när planen ändrar vad
batteriet ska göra, högst 48 skrivningar per dygn (även när en gräns sätts tillbaka), eftersom ingen anger hur ofta
växelriktaren tål att skrivas till. Om Home Assistant stannar ligger en gräns som SpotNav satt kvar tills Home
Assistant är tillbaka; batteriet täcker då mindre av huset, men tar aldrig mer från nätet på grund av det.

Efter en uppdatering av firmware eller integration kontrollerar SpotNav batteriet själv; ingen ny kod behövs. Går
den kontrollen inte igenom ber kortet om hårdvarutestet igen.

I 30 dagar från nu skickar betatestet en rapport per natt, så att jag kan se hur styrningen går. Avmarkera
Betatestare under Support för att stoppa dem när du vill; koden fortsätter att gälla.

Om hårdvarutestet också klarade sina två steg för tidsprogrammet får SpotNav också ladda från nätet (inte i Selling
First, där de andra programmen skulle sälja det som köptes) och (1-fas, Selling First) sälja via tidsprogrammet. Det tar då över hela programmet: skriver bara det som ändras, högst 64
register per dygn, håller Time of Use på bara för i dag och i morgon så att programmet upphör av sig självt inom två
dygn om Home Assistant stannar, och skriver tillbaka ditt eget program när det slutar. Ändrar du eller ett annat
verktyg programmet eller arbetsläget under tiden slutar SpotNav skriva och låter ditt stå som du satt det.

**Återställ för hand** om du någon gång behöver: Battery Max Charging Current och Battery Max Discharging Current
till dina värden, och slå sedan av SpotNavs batteriomkopplare. Med tidsprogrammet: dina program, veckodagarna för
Time of Use, Battery Grid Charging Current och Export Surplus Power tillbaka i appen.

SpotNav
