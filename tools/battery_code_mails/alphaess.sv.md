Ämne: SpotNav: test av styrningen av ditt Alpha ESS-batteri

Hej,

Tack för att du vill testa SpotNavs styrning av ditt Alpha ESS-batteri. Så här går det till.

**Före testet.** Uppdatera integrationen Alpha ESS Modbus till 1.17 eller senare. Sätt dess Inverter AC Limit till
din växelriktares storlek (den börjar på 3 kW, vilket också är det mesta SpotNav får be om) och låt Dispatch PV
Enabled vara på. Styr ett annat system batteriet (en energistyrning, eller elhandlarens eller AlphaClouds egen
dispatch), pausa det först: SpotNav skriver aldrig medan någon annans dispatch pågår, och testet vägrar då att köras.

**Hårdvarutestet.** I SpotNav-kortet: Inställningar → Support → Hårdvarutest, tryck sedan på Start. Det är allt: du
behöver inte göra eller titta på något mer. Testet väntar själv på ett lämpligt tillfälle (huset drar mer än solen
ger, batteriet ligger mellan sina gränser, ingen bil laddar) och körs bara dagtid, 08–21. Det tar ungefär tjugo
minuter. Medan det pågår får dina telefoner med SpotNavs aviseringar ett meddelande med knappen "Stoppa testet".

Vad det gör, via integrationens Dispatch och bara när ingen dispatch pågår:

1. Hålla: en dispatch i läget "Battery only Charges from PV" med 0 kW och Dispatch Duration 5 minuter; batteriet
   slutar täcka huset (det lagrar fortfarande sol).
2. Slutar av sig själv: hållningen förnyad en gång och sedan lämnad i fred, och tiden mäts tills växelriktaren själv
   börjar täcka huset (ungefär fem minuter väntas).
3. En liten nätladdning: en dispatch i läget "State of Charge Control" med låg effekt (högst 2 kW, inom Dispatch
   Powers intervall, mindre om säkringen kräver det) som stannar vid 100 %.
4. Täcka huset: dispatchen stoppad, växelriktarens egen egenförbrukning.
5. Lämna tillbaka: dispatchen stoppad, sedan Dispatch Power, Dispatch Mode, Dispatch Stop at SoC och Dispatch
   Duration som de var.

Testet avbryts direkt och lämnar tillbaka om en skrivning inte läses tillbaka, om batteriet inte gör som det blir
tillsagt eller om en fas närmar sig huvudsäkringen. Resultatet skickas till mig av sig självt när testet är klart,
så länge Betatestare är på.

**Avbryta.** Tryck på "Stoppa testet" i aviseringen, eller "Avbryt testet" i kortets hårdvarutest, när som helst.
Vill du sluta testa helt (då skickas inget mer): avmarkera Betatestare under Support.

**Om något blir kvar** (till exempel om Home Assistant startade om mitt i testet), återställ för hand i Home
Assistant: slå av Dispatch (eller tryck på Dispatch Reset), och slå sedan av SpotNavs batteriomkopplare. En dispatch
som blir kvar slutar också av sig själv när dess fem minuter har gått.

Jag läser testets logg och svarar dig via e-post.

SpotNav

---8<--- code
Ämne: SpotNav: din kontrollkod för Alpha ESS

Hej,

Tack för att du körde hårdvarutestet. Jag har läst loggen och det ser bra ut, så här är kontrollkoden för din
installation:

{code}

Klistra in den i SpotNav-kortet: Inställningar → Support → Hårdvarutest → Kontrollkod, tryck sedan på Skriv in.
Mellanslag och radbrytningar spelar ingen roll. Koden gäller bara din Home Assistant-installation och din Alpha ESS.
Sedan kan du slå på styrningen i avsnittet Hembatteri ("Batteristyrning").

Vad styrningen gör på din Alpha ESS: en hållning är en dispatch i läget "Battery only Charges from PV" med 0 kW, en
nätladdning en dispatch i läget "State of Charge Control" med den planerade effekten (inom Dispatch Powers
intervall), var och en med Dispatch Duration 5 minuter; SpotNav förnyar dispatchen varannan minut, så den slutar av
sig själv inom fem minuter om Home Assistant stannar. Att täcka huset och varje återlämning stoppar dispatchen, så
att växelriktaren kör sin egen egenförbrukning. Medan någon annans dispatch pågår bara tittar SpotNav.

Efter en uppdatering av firmware eller integration kontrollerar SpotNav batteriet själv; ingen ny kod behövs. Går
den kontrollen inte igenom ber kortet om hårdvarutestet igen.

I 30 dagar från nu skickar betatestet en rapport per natt, så att jag kan se hur styrningen går. Avmarkera
Betatestare under Support för att stoppa dem när du vill; koden fortsätter att gälla.

**Återställ för hand** om du någon gång behöver: slå av Dispatch (eller tryck på Dispatch Reset), och slå sedan av
SpotNavs batteriomkopplare.

SpotNav
