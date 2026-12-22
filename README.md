# Musikquiz

Ett musikquiz för fester och fredagsfika. Du gör egna quiz med text, bilder och musikvideor, och lagen svarar A–D från sina mobiler, från vilket nät som helst.

**Öppna [quiz.sbfgid.se](https://quiz.sbfgid.se) och logga in med ditt stadskonto.** Du behöver inte installera något.

[Kom igång (en sida)](docs/kom-igang.md)

## Webbversionen

- Första gången du loggar in får du ett eget quizbibliotek med ett exempelquiz. Biblioteket hör till ditt stadskonto, så du behöver inte spara någon kod eller länk.
- Du gör, redigerar och startar dina quiz i webbläsaren.
- **Lagen går in på `spela.sbfgid.se`.** De skannar QR-koden eller skriver quizets kod på fyra bokstäver. De behöver inget konto och kan sitta på vilket nät som helst.
- **Du väljer var lagen ser quizet:** *På den här skärmen* (en stor skärm, som en projektor eller tv) eller *På sina mobiler*. I mobilläget visar mobilen frågans bild, spelar låten och visar facit när du har avslöjat svaret. Det passar när lagen inte ser din skärm.
- **Dela ett quiz med en kollega** genom att välja *Dela* i quizets meny. Länken gäller i 30 dagar, och kollegan som öppnar den får en egen kopia i sitt bibliotek.
- **Gränser:** 95 MB per fil och 2 GB per bibliotek. Borttagna quiz går att få tillbaka i sju dagar.

### Var dina filer ligger

Musik, video och bilder som du laddar upp ligger på stadens server, privat i ditt bibliotek. Ingen annan inloggad kollega kan se dem. Lagen når bara den fråga som visas just då, och bara om du har valt *På sina mobiler* i ett quiz som pågår. Ett delat quiz är en kopia: kollegan får frågorna och filerna i quizet, inget annat ur ditt bibliotek.

Servern är en enda maskin. Exportera quizet till din dator före en viktig quizkväll, så har du kvar det om servern skulle vara nere. Quizfilen går att importera och köra i skrivbordsappen nedan.

## Utan internet: skrivbordsappen

Skrivbordsappen är reserven för den som vill köra quizet på sin egen dator. Nya funktioner byggs i första hand för webbversionen.

**[Ladda ner senaste versionen](../../releases/latest)** · **[Så installerar du (med bilder)](docs/installera.md)**

- Appen körs **på din egen dator**. När du dubbelklickar öppnas quizbiblioteket i webbläsaren.
- **Lagen ansluter via en tillfällig internetadress** ([Cloudflare Quick Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/)). Den kräver inget konto och visas som QR-kod på storskärmen. Om nätverket blockerar den finns **wifi-läget** som reserv.
- **I skrivbordsappen ligger musik och video kvar på din dator.** Med *På den här skärmen* får mobilerna bara frågor och alternativ. Väljer du *På sina mobiler* skickas den fråga som visas till lagens mobiler.
- Quizen sparas i mappen `Musikquiz` i hemkatalogen. Varje quiz är en mapp med `quiz.json` och `media/`.
- Appen är inte signerad. Därför varnar datorn första gången, och vissa jobbdatorer tillåter den inte.

## Gäller båda versionerna

- **Exportera** ger en `.musikquiz.zip` som går att **importera** i webbversionen eller i appen.
- **Massuppladdning:** dra in alla låtar eller omslag i en runda på en gång. Filnamn som `Artist - Titel.mp4` blir frågor med svaret ifyllt.
- **Färdiga quiz och egna frågor:** 20 faktagranskade quiz läggs till med ett klick (*📚 Färdiga quiz*). Egna frågor kan skrivas som text eller i Excel och klistras in (*📝 Egna frågor*).
- **AI-hjälp utan konto:** *Skapa med AI* ger en instruktion att klistra in i Claude eller ChatGPT. Svaret klistras tillbaka och blir ett färdigt quiz med frågor, svarsalternativ och fakta. AI-frågor märks tills någon har kontrollerat dem. Skrivbordsappen skickar ingenting till någon AI-tjänst själv. I webbversionen kan driften slå på *Föreslå med stadens AI*: fel svarsalternativ hämtas då från stadens egen språkmodell (FormA(I), vLLM i Sverige), och servern underkänner förslag som innehåller rätt svar. I låt- och omslagsrundor väljer modellen bara bland svar som redan finns i biblioteket, så att den inte hittar på titlar. Hela quiz skapas fortfarande med Claude eller ChatGPT, eftersom den lokala modellen hittar på för mycket fakta.

Mer finns på hjälpsidan (`/hjalp`).

## Upphovsrätt

Musikquiz innehåller ingen upphovsrättsskyddad musik, inga videor och inga omslag. Ljudtestets slinga, ljudeffekterna och exempelquizets melodier är egna inspelningar av traditionella visor, skapade med `tools/make_jingle.py` och `tools/make_sounds.py`. Det du laddar upp i egna quiz ansvarar du själv för. Spela gärna låtar på en egen quizkväll, men dela inte quiz med upphovsrättsskyddat material offentligt.

## Utveckling

Bara Pythons standardbibliotek (3.9 eller senare för appen, 3.12 i webbversionens container). Ingen installation behövs för att köra från källkoden:

```bash
python3 src/app.py --dev          # skrivbordsappen: server i förgrunden + webbläsare
MUSIKQUIZ_NO_TUNNEL=1 MUSIKQUIZ_HOME=/tmp/mq python3 src/app.py --dev   # utan internetadress, med testdata
python3 tests/test_server.py      # snabbtest, skrivbordsappen
python3 tests/test_hosted.py      # snabbtest, webbversionen
```

Webbversionen går att prova lokalt utan inloggningsgrind:

```bash
MUSIKQUIZ_QUIZ_URL=http://127.0.0.1:8081 MUSIKQUIZ_PLAY_URL=http://127.0.0.1:8080 \
MUSIKQUIZ_DEV_EMAIL=prov@helsingborg.se MUSIKQUIZ_DATA=/tmp/mq-webb python3 src/hosted.py
```

Quizmastern använder port 8081 och lagen port 8080. `MUSIKQUIZ_DEV_EMAIL` fungerar bara med `http`-adresser.

| Fil | Innehåll |
|---|---|
| `src/app.py` | Startprogram för skrivbordsappen. Startar servern i bakgrunden och öppnar webbläsaren. |
| `src/server.py` | HTTP-server: värdporten (127.0.0.1) och den publika porten (bara mobilsidan) |
| `src/hosted.py` | Webbversionen: ett bibliotek per inloggad adress, quizmasterporten bakom inloggningen, spelporten med kod, delning och adminkommandon |
| `src/library.py` | Quizbibliotek, kontroll, import och export |
| `src/tunnel.py` | Startar och övervakar `cloudflared` (bara skrivbordsappen) |
| `src/static/` | Bibliotek, redigerare, storskärm (`host.html`), mobilsida (`play.html`), spelsidans start (`start.html`) och delning (`share.html`) |
| `deploy/` | Dockerfile, Compose och inloggningsgrinden för webbversionen. Se [docs/drift.md](docs/drift.md) |

### Säkerhet

**Skrivbordsappen**

- **Värdporten** lyssnar bara på `127.0.0.1`. Den kontrollerar `Host`-huvudet (skydd mot DNS-rebinding) och kräver huvudet `X-Musikquiz` på alla ändrande anrop (skydd mot CSRF).
- **Tunneln och wifi-läget** pekar på en separat publik port. Den svarar bara på mobilsidan och lagens API.

**Webbversionen**

- **Quizmasterporten** nås bara genom inloggningsgrinden (oauth2-proxy mot stadens Entra ID). Biblioteket väljs efter den inloggades adress. Porten publiceras inte på värddatorn.
- **Spelporten** är öppen och ger bara lagens sidor. Den läser aldrig något huvud om vem man är. Quizet hittas med koden i adressen.
- I mobilläget lämnas en låt eller bild ut först när frågan visas, och facit först när svaret är avslöjat. Adressen innehåller aldrig filnamnet.
- All media svarar med `Cache-Control: private`, och sidorna har `Content-Security-Policy`.

## Bygga och släppa en ny version

GitHub Actions bygger Mac- och Windows-versionen när du pushar en tagg:

```bash
git tag v2.0
git push origin v2.0
```

Zip-filerna hamnar under **Releases**. Lokalt bygger du med `build/build_mac.sh` (Mac) eller `build/build_windows.ps1` (Windows). Mac-appen kan signeras och notariseras automatiskt, se [docs/signering.md](docs/signering.md).

Webbversionen uppdateras på servern med `git pull` och `docker compose up -d --build`, se [docs/drift.md](docs/drift.md).

## Tredjepartskomponenter

Se [THIRD_PARTY.md](THIRD_PARTY.md).
