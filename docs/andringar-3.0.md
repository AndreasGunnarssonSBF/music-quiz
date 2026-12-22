# Musikquiz 3.0 jämfört med 2.3

2.3 är den senast publicerade versionen (taggen `v2.3`, november 2026): en skrivbordsapp för Mac och Windows.
3.0 ligger på grenen `webb` och är inte publicerad än. Ingen tagg är satt.

## Det stora: Musikquiz blir en webbtjänst

| | 2.3 (skrivbordsappen) | 3.0 (webbversionen) |
|---|---|---|
| Komma igång | Ladda ner, gå förbi säkerhetsvarningen, starta appen | Öppna `quiz.sbfgid.se` och logga in med stadskontot |
| Jobbdatorer | Ofta stoppade, eftersom appen inte är signerad | Fungerar i webbläsaren |
| Var quizen ligger | Mappen `Musikquiz` på den egna datorn | Ett eget bibliotek på stadens server, kopplat till stadskontot |
| Hur lagen går in | Tillfällig tunneladress som quizmastern startar, eller wifi-läget | `spela.sbfgid.se` med en kod på fyra bokstäver eller QR-kod, från vilket nät som helst |
| Dela ett quiz | Exportera en zip-fil på upp till 150 MB och skicka den | Välj Dela och skicka en länk som gäller i 30 dagar. Kollegan får en egen kopia |
| Flera quizmästare samtidigt | Varje quizmästare kör sin egen dator | Många kan köra samtidigt utan att se varandras lag, svar eller filer |

Skrivbordsappen finns kvar som reserv för den som vill köra utan internet.

## Nytt för quizmastern

- **Lagen kan spela på sina mobiler.** På välkomstsidan väljer quizmastern "På den här skärmen" eller "På sina mobiler". Valet går att
  byta mitt i quizet. I mobilläget visar mobilen frågans bild, spelar låten och visar facit, fakta och video efter avslöjandet. Ett lag
  som inte ser quizmasterns skärm kan alltså spela hela quizet. Läget är av från början. Det finns i både webbversionen och appen.
- **Värdsidan förladdar musik och video,** upp till 600 MB, så att låtarna inte hackar på ett svagt nät. Kontrollraden visar
  "Förladdar 12 av 80" och sedan "Allt förladdat".
- **Utloggad mitt i quizet:** sidan visar "Du har loggats ut. Logga in igen" och fortsätter där den var efter ny inloggning.
  Redigeraren behåller det som inte hunnit sparas.
- **Import i delar:** stora quizfiler skickas i bitar om 32 MB, med förlopp och ett nytt försök per bit. Det gäller också i appen.
- **Papperskorgen:** ett borttaget quiz finns kvar i sju dagar.
- **Gränser i webbversionen:** 95 MB per fil, 2 GB per bibliotek och 300 bibliotek (100 GB sammanlagt). Biblioteket visar hur mycket som är använt.
- **📚 Färdiga quiz:** 20 färdiga quiz med 24 textfrågor var, till exempel Melodifestivalen, ABBA, 60- till 90-talet, rock, julmusik
  och Eurovision. De läggs till i biblioteket med ett klick och går att ändra där. Varje fråga är skriven och kontrollerad mot
  Wikipedia av en agent och sedan kontrollerad igen av en annan. 134 av 480 frågor rättades i den andra kontrollen, och dubbletter mellan
  quizen byttes ut. Finns i både webbversionen och appen.
- **📝 Egna frågor:** skriv frågorna som text eller i Excel (Fråga, Rätt svar, Fel 1–3, Fakta), klistra in och få ett quiz.
  `Titel:` ger quizet ett namn och `#` startar en ny runda. Fel anges med radnummer.
- **Bättre AI-instruktion** för *Skapa med AI*: varierade frågetyper, stigande svårighet, lekfulla rundnamn, inga textcitat och
  faktakontroll. Den fungerar i Claude, ChatGPT och Copilot och kan kopieras direkt från hjälpsidan ("Så får du ett riktigt bra quiz").
- **Föreslå med stadens AI** (bara webbversionen, när driften har lagt in en nyckel): i redigeraren fyller stadens egen språkmodell
  i tomma fel svarsalternativ för en runda, på ungefär en sekund. I låt- och omslagsrundor får modellen bara välja bland låtar,
  artister och album som redan finns i quizmasterns bibliotek, eftersom den annars hittade på svenska visnamn. Servern
  kontrollerar varje alternativ mot den listan. Servern underkänner också förslag som innehåller rätt svar, dubbletter
  eller för lång text, frågar om en gång och säger annars vilka frågor quizmastern får skriva själv. Det quizmastern redan skrivit
  skrivs aldrig över. Frågorna lämnar inte staden. Hela quiz skapas fortfarande med Claude eller ChatGPT: i provet hittade den lokala
  modellen på årtal och låtar när den fick skriva frågor själv.

## Nytt för lagen

- Startsidan `spela.sbfgid.se` har ett fält för koden. Koden är okänslig för versaler och gemener.
- Mobilen behåller sitt lag om servern startas om mitt i quizet. Koden, lagen, svaren och poängen ligger kvar.
- I mobilläget spelar låten upp av sig själv där mobilen tillåter det, annars med knappen "Tryck för att spela". Tidigare låtar i
  rundan kan spelas igen så länge svaren går att ändra.

## Säkerhet och integritet

- Quizmasterns sidor nås bara genom stadens inloggning (Entra ID). Lagens sidor är en egen, öppen port som aldrig lämnar ut något av
  quizmasterns, inte heller om någon förfalskar inloggningshuvudet.
- Lagen får en låt först när frågan visas och facit först när svaret är avslöjat. Adressen innehåller aldrig filnamnet.
  MP3-filer lämnas ut utan inbyggda taggar under frågan, så att låttiteln inte syns i förväg.
- Allt som kommer från ett delat quiz eller ett lag visas som text. Skadlig text i titel, fråga, fakta eller lagnamn körs aldrig.
- Säkerhetshuvuden (Content-Security-Policy med flera), inga sökmotorer, media märkt som privat så att Cloudflare inte ska cacha den (provas vid driftsättningen), och spärrar mot att
  gissa koder.
- Loggen innehåller inga e-postadresser, lagtoken eller delningslänkar.

## Ändrat i texterna

- Hjälpen sa att ingen musik eller video lämnar datorn. Nu står det att det bara gäller läget "På den här skärmen". I mobilläget
  lämnas den fråga som visas ut till lagen.
- README, `docs/kom-igang.md` (ny), `docs/installera.md` och `docs/inbjudan.md` (ny) beskriver webbversionen först.

## För den som sköter tjänsten

- Ny modul `src/hosted.py` med två portar i en process, och `deploy/` med Dockerfile, Compose och oauth2-proxy-grinden för Mac Studio.
- Adminkommandon: `admin list`, `admin restore` och `admin delete`. Se `docs/drift.md`.
- AI-hjälpen slås på med `MUSIKQUIZ_AI_KEY` i `deploy/.env`: en FormA(I)-nyckel med klassen intern och scope `ai:chat`. Modellen är
  `hbg-coder`. Spärrar: 30 anrop per bibliotek och timme, högst 2 samtidiga och 40 frågor per anrop. Utan nyckel syns ingen knapp.
- Testerna: `tests/test_server.py` (32 kontroller, oförändrad) och nya `tests/test_hosted.py` (302 kontroller, varav AI-hjälpen mot en låtsad tjänst och formatet i alla 20 färdiga quiz). Båda körs i
  release-flödet.

## Inte provat än

- Riktiga mobiler (iPhone och Android): ljud som startar av sig själv, klipptider och video.
- Inloggningsgrinden, Docker-imagen och Cloudflare på Mac Studio (uppgift 9B i planen). Där görs också provet på jobbdator och
  mobilnät.
