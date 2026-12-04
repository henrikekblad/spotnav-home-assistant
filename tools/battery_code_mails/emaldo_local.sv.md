Ämne: SpotNav: test av styrningen av Emaldo med Local control for Emaldo

Hej,

Tack för att du vill testa SpotNavs styrning av din Emaldo Power Core med den fristående programvaran Local control for
Emaldo. Så här går det till.

**Skriv till mig först.** Svara på det här mejlet innan du gör något av det som står nedan, och vänta på mitt svar.
Styrningen har aldrig körts på en enhet, och jag vill gå igenom din uppsättning med dig före det första testet.

**Före testet.** SpotNav styr enheten bara via programvarans drivrutinsroll (driver), version 0.5.5 till 0.6.x (en
nyare version bevakas bara tills SpotNav tar upp den), över MQTT (Home Assistants MQTT-integration med enhetens
discovery), och bara medan:

- enhetens arbetsläge (Optimizer) visar auto, och drivrutinens skrivningar är på (inte skrivskyddad);
- enhetens rollämne säger driver, och ingen bridge-roll publicerar på samma MQTT-prefix;
- enhetens egen tabell är en daglig tabell som täcker huset varje kvart (96 platser med 101, som upprepas). Den
  tabellen är enhetens normalläge under SpotNav: den täcker huset och lagrar solen, och varje återlämning skriver
  tillbaka den. SpotNavs dokumentation (hembatterier, Emaldo) visar det MQTT-meddelande som sätter den. På en
  programvara som har inställningen override_default gör den inställningen på 101 med en tom tabell samma sak;
- Max charge power är satt på enheten (SpotNav kan inte sätta den; en nätladdning går med laddeffekten, och den
  måste rymmas under taket för säkringen, annars görs den inte).

SpotNav säljer inte från enheten ännu: en urladdningsplats skulle gå med enhetens egen urladdningseffekt, som SpotNav
inte kan begränsa till ett exporttak.

Stämmer något av detta inte, så bara tittar SpotNav på enheten och skriver inget; kortet säger varför.

**Hårdvarutestet.** I SpotNav-kortet: Inställningar → Support → Hårdvarutest, tryck sedan på Start. Testet väntar
själv på ett lämpligt tillfälle (huset drar mer än solen ger, batteriet ligger mellan sina gränser, ingen bil laddar)
och körs bara dagtid, 08–21. Det tar ungefär femtio minuter, mest det sista steget. Medan det pågår får dina telefoner
med SpotNavs aviseringar ett meddelande med knappen "Stoppa testet".

Vad det gör: varje skrivning är en tabell som skickas till enheten, och den räknas som tagen först när enheten har
svarat ok och publicerat den tillbaka. Varje tabell från SpotNav gäller en gång och tar slut av sig själv: åtgärden
slutar vid en kvartsgräns minst tre minuter före tidsgränsen, 30 minuter efter att den skickades, sedan står enheten
still och tömmer tabellen. SpotNav skickar den igen var femte minut medan den körs.

1. Hålla: en tabell med vilo-platsen; batteriet ska sluta täcka huset.
2. En liten nätladdning: en tabell med en laddplats, med enhetens egen laddeffekt.
3. Täcka huset: enhetens dagliga tabell (inget nytt skrivs).
4. Tidsgränsen: SpotNav håller, skickar tabellen en gång till, slutar sedan skicka den och tar tid på hur länge det
   dröjer innan enheten tömmer den själv (ungefär 30 minuter), och kontrollerar att enheten höll batteriet på 0 W
   före tömningen.
5. Lämna tillbaka: enhetens dagliga tabell.

Testet avbryts direkt och lämnar tillbaka om enheten inte svarar, om batteriet inte gör som det blir tillsagt eller om
en fas närmar sig huvudsäkringen. Resultatet skickas till mig av sig självt när testet är klart, så länge Betatestare
är på.

**Avbryta.** Tryck på "Stoppa testet" i aviseringen, eller "Avbryt testet" i kortets hårdvarutest, när som helst.
Vill du sluta testa helt (då skickas inget mer): avmarkera Betatestare under Support.

**Om något blir kvar** (till exempel om Home Assistant startade om mitt i testet): enheten tömmer SpotNavs tabell själv
inom 30 minuter och står sedan still. Sätt den dagliga tabellen igen som i dokumentationen, och slå sedan av SpotNavs
batteriomkopplare.

Jag läser testets logg och svarar dig via e-post.

SpotNav

---8<--- code
Ämne: SpotNav: din kontrollkod för Emaldo (Local control for Emaldo)

Hej,

Tack för att du körde hårdvarutestet. Jag har läst loggen och det ser bra ut, så här är kontrollkoden för din
installation:

{code}

Klistra in den i SpotNav-kortet: Inställningar → Support → Hårdvarutest → Kontrollkod, tryck sedan på Skriv in.
Mellanslag och radbrytningar spelar ingen roll. Koden gäller bara din Home Assistant-installation och din enhet.
Sedan kan du slå på styrningen i avsnittet Hembatteri ("Batteristyrning").

Vad styrningen gör på din enhet: en hållning och en nätladdning är tabeller som gäller en gång (vilo-platsen, en
laddplats med enhetens laddeffekt) och skickas igen var femte minut; den säljer inte från enheten ännu; att täcka huset och varje återlämning är din dagliga tabell. Stannar Home Assistant tar åtgärden slut
av sig själv inom 27 minuter, sedan står enheten still och tömmer tabellen. En nätladdning hålls alltid under taket
för säkringen, räknad som om allt gick på en fas. Står någon annans tabell kvar, eller kör enheten sitt eget läge,
startar SpotNav inte.

Efter en uppdatering av firmware eller integration kontrollerar SpotNav batteriet själv; ingen ny kod behövs. Går
den kontrollen inte igenom ber kortet om hårdvarutestet igen.

I 30 dagar från nu skickar betatestet en rapport per natt, så att jag kan se hur styrningen går. Avmarkera
Betatestare under Support för att stoppa dem när du vill; koden fortsätter att gälla.

**Återställ för hand** om du någon gång behöver: sätt den dagliga tabellen igen som i dokumentationen, och slå sedan
av SpotNavs batteriomkopplare.

SpotNav
