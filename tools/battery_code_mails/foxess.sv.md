Ämne: SpotNav: test av styrningen av ditt FoxESS-batteri

Hej,

Tack för att du vill testa SpotNavs styrning av ditt FoxESS-batteri. Så här går det till.

**Före testet.** SpotNav styr en FoxESS bara via integrationen foxess_modbus (nathanmarlor), och bara medan
arbetsläget är Self Use. Kör Fox-appen eller molnet ett eget schema eller läge tittar SpotNav bara på, och testet
väntar. Sätt inte Back-up eller Force Discharge för hand runt testet: det tar SpotNav för ett annat system och håller
sig borta. Var nära Home Assistant eller Fox-appen medan testet körs, om något skulle behöva sättas tillbaka för hand.

**Hårdvarutestet.** I SpotNav-kortet: Inställningar → Support → Hårdvarutest, tryck sedan på Start. Det är allt: du
behöver inte göra eller titta på något mer. Testet väntar själv på ett lämpligt tillfälle (huset drar mer än solen
ger, batteriet ligger mellan sina gränser, ingen bil laddar) och körs bara dagtid, 08–21. Det tar ungefär en kvart.
Medan det pågår får dina telefoner med SpotNavs aviseringar ett meddelande med knappen "Stoppa testet".

Vad det gör på en FoxESS, via integrationens entiteter:

1. Hålla: Max Discharge Current till 0, så att batteriet slutar täcka huset.
2. En liten nätladdning: Max Charge Current till strömmen för ungefär 2 kW (mindre om säkringen kräver det), sedan
   arbetsläget Back-up, som laddar från nätet med den strömmen. Det är också vad som skulle bli kvar om Home Assistant
   stannade under en laddning, så testet underkänner steget med namn om batteriet laddar långt över det som begärdes
   (Back-up som struntar i Max Charge Current), eller inte alls.
3. Täcka huset: arbetsläget tillbaka till Self Use, Max Charge Current till 0, så att batteriet täcker huset.
4. En liten försäljning: Max Discharge Current till strömmen för ungefär 1 kW, Force Discharge Power till 1 kW,
   arbetsläget Force Discharge (integrationens fjärrstyrning). Kontrolleras på samma sätt som laddningen.
5. Lämna tillbaka: arbetsläget till Self Use först, sedan Max Charge Current, Max Discharge Current och Force
   Discharge Power till de värden de hade.

Testet avbryts direkt och lämnar tillbaka om en skrivning inte läses tillbaka, om batteriet inte gör som det blir
tillsagt eller om en fas närmar sig huvudsäkringen. Resultatet skickas till mig av sig självt när testet är klart, så
länge Betatestare är på.

**Några frågor**, om du har tid (svara gärna på det här mejlet):

1. Din växelriktares modell och storlek (H1, KH, H3, H3-Pro, H3-Smart, AC eller en 1KOMMA5-enhet), dina batteripaket
   och den firmware integrationen visar (Master, Slave och Manager). Hur Home Assistant når den (RS485, LAN,
   W610-dongel) och integrationens avläsningsintervall.
2. Under testets nätladdning: hur mycket tog batteriet, och vad visade din elmätare på varje fas?
3. Två batteripaket (H3-Pro, H3-Smart): begränsar Max Charge Current varje paket för sig eller båda tillsammans?
4. Skriver något annat till växelriktaren: ett schema i Fox-appen eller molnet, 1KOMMA5:s Heartbeat, en aggregator,
   ett annat EMS?
5. Efter en omstart av Home Assistant: vad visar arbetsläget, och stämmer det med Fox-appen?

**Avbryta.** Tryck på "Stoppa testet" i aviseringen, eller "Avbryt testet" i kortets hårdvarutest, när som helst. Vill
du sluta testa helt (då skickas inget mer): avmarkera Betatestare under Support.

**Om något blir kvar** (till exempel om Home Assistant startade om mitt i testet), återställ för hand i Home Assistant
eller Fox-appen: arbetsläget till Self Use först, sedan Max Charge Current och Max Discharge Current till dina värden
(ofta batteriets max), och slå sedan av SpotNavs batteriomkopplare.

Jag läser testets logg och svarar dig via e-post.

SpotNav

---8<--- code
Ämne: SpotNav: din kontrollkod för FoxESS

Hej,

Tack för att du körde hårdvarutestet. Jag har läst loggen och det ser bra ut, så här är kontrollkoden för din
installation:

{code}

Klistra in den i SpotNav-kortet: Inställningar → Support → Hårdvarutest → Kontrollkod, tryck sedan på Skriv in.
Mellanslag och radbrytningar spelar ingen roll. Koden gäller bara din Home Assistant-installation och ditt FoxESS.
Sedan kan du slå på styrningen i avsnittet Hembatteri ("Batteristyrning").

Vad styrningen gör på ditt FoxESS, bara från arbetsläget Self Use: att hålla sätter Max Discharge Current till 0, att
täcka huset utan att lagra sätter Max Charge Current till 0, en nätladdning sätter Max Charge Current till laddningens
ström och arbetsläget till Back-up, en försäljning (bara i Balanserat eller Max vinst) använder integrationens Force
Discharge med Max Discharge Current på försäljningens ström. Allt lämnas tillbaka med Self Use först.

**Om Home Assistant stannar** under en nätladdning fortsätter batteriet ladda i Back-up med den ström SpotNav satte,
som är räknad för just det fallet under din huvudsäkring, tills det är fullt. Under en försäljning faller
växelriktaren tillbaka till Feed-in First efter en halv minut: det kostar lite pengar, men exporterar aldrig mer än
växelriktarens märkeffekt. När Home Assistant är tillbaka lämnar SpotNav tillbaka av sig själv; förblir det nere, sätt
arbetsläget till Self Use i Fox-appen.

Efter en uppdatering av firmware eller integration kontrollerar SpotNav batteriet själv; ingen ny kod behövs. Går
den kontrollen inte igenom ber kortet om hårdvarutestet igen.

I 30 dagar från nu skickar betatestet en rapport per natt, så att jag kan se hur styrningen går. Avmarkera
Betatestare under Support för att stoppa dem när du vill; koden fortsätter att gälla.

**Återställ för hand** om du någon gång behöver: arbetsläget till Self Use, Max Charge Current och Max Discharge
Current till dina värden, och slå sedan av SpotNavs batteriomkopplare.

SpotNav
