# Drift av Musikquiz på webben

Gäller webbversionen (v3) på Mac Studio. Skrivbordsappen påverkas inte.

## Översikt

| Del | Värde |
|---|---|
| Quizmaster (SSO, `@helsingborg.se`) | `https://quiz.sbfgid.se` → grinden `musikquiz-sso`, `127.0.0.1:4204` |
| Lagen (öppen) | `https://spela.sbfgid.se` → `sbf-musikquiz2`, `127.0.0.1:3102` (spelporten 8080) |
| Quizmasterporten | 8081 i containern. Publiceras aldrig, nås bara av grinden på Compose-nätet |
| Compose-projekt | `musikquiz2`, filen `deploy/docker-compose.yml` |
| Koden | `~/srv/projekt/musikquiz2` (git-klon) |
| Data | `~/srv/musikquiz-data` (monteras som `/data`). Ett bibliotek per adress under `ws/<id>/` |
| Hemligheter | `deploy/.env`, `chmod 600`, aldrig i git. Namnen står i `deploy/env.example` |

Alla kommandon nedan körs på Macen i `~/srv/projekt/musikquiz2` (`DOCKER_CONTEXT=colima` är redan satt).

Skriv aldrig ut `deploy/.env`. Kör inte `docker compose config` utan `--no-interpolate`, eftersom den annars visar hemligheterna.

## Starta, stoppa, starta om

```sh
docker compose -f deploy/docker-compose.yml up -d --build   # starta (bygger vid behov)
docker compose -f deploy/docker-compose.yml stop            # stoppa, containrarna ligger kvar
docker compose -f deploy/docker-compose.yml start           # starta igen efter stop
docker restart sbf-musikquiz2                               # starta om appen, pågående quiz ligger kvar
docker compose -f deploy/docker-compose.yml ps              # läge och hälsa
```

## Uppdatera

```sh
git pull
docker compose -f deploy/docker-compose.yml up -d --build
```

Pågående quiz klarar en omstart: kod, lag, svar och poäng ligger kvar på disken. Undvik ändå att uppdatera under en quizkväll.
Kontrollera efteråt att `docker compose -f deploy/docker-compose.yml ps` visar `healthy` för `sbf-musikquiz2`.

Grinden uppgraderas med `bash ~/srv/Dockers/oauth2-proxy-uppgradera.sh`, som de andra grindarna. Testa den med
`bash ~/srv/Dockers/oauth2-proxy-uppgradera.sh test musikquiz-sso`.

## Adminkommandon

Kommandona arbetar direkt på disken och verkar på en server som är igång.

```sh
docker exec sbf-musikquiz2 python src/hosted.py admin list
docker exec sbf-musikquiz2 python src/hosted.py admin restore <id eller adress>
docker exec sbf-musikquiz2 python src/hosted.py admin restore <id eller adress> --quiz <mappnamn>
docker exec sbf-musikquiz2 python src/hosted.py admin delete <id eller adress> --yes
```

- `list`: en rad per bibliotek (id, adress, skapad, senast använd, antal quiz, storlek) och sist en summa mot taket.
- `restore`: listar bibliotekets papperskorg. Med `--quiz` flyttas quizet tillbaka. Papperskorgen töms efter sju dagar.
- `delete`: tar bort biblioteket och dess delningar. Kräver `--yes`. Går inte att ångra, och media finns inte i backupen.
- `<id>` får vara de första 8 tecknen om de är entydiga.

Taken: 2 GB per bibliotek, högst 300 bibliotek (`MUSIKQUIZ_MAX_WS`, höjt från 40 den 2026-12-22), högst 100 GB sammanlagt. De ändras med `MUSIKQUIZ_QUOTA_GB`,
`MUSIKQUIZ_MAX_WS` och `MUSIKQUIZ_TOTAL_GB` under `environment` i `deploy/docker-compose.yml`.

## Stadens AI

Lägg till `MUSIKQUIZ_AI_KEY` i `deploy/.env` med en nyckel av klassen intern från FormA(I) med scope `ai:chat`.
Starta om med samma Compose-kommando som vid en uppdatering. Utan nyckel är funktionen av. Appen använder
`https://formaapi.sbfgid.se/v1/ai/chat/completions` och modellen `hbg-coder` som förval. Vid behov kan
`MUSIKQUIZ_AI_URL` och `MUSIKQUIZ_AI_MODEL` sättas under appens `environment` i Compose-filen.
Varje bibliotek kan be om felalternativ högst 30 gånger i timmen.

Nyckeln i drift (2026-12-22): FormA(I)-nyckel `36a040bc08bc`, ansökan `2b50da06fef2`, klass intern, `ai:chat`,
modell `hbg-coder`, ägare Andreas. **Går ut 2027-12-22.** Förnya eller rotera på `forma.sbfgid.se/admin/api-nycklar` före dess.
Den nya nyckeln läggs i `deploy/.env` utan att skrivas ut, till exempel med
`read -rs k && sed -i '' '/^MUSIKQUIZ_AI_KEY=/d' deploy/.env && printf 'MUSIKQUIZ_AI_KEY=%s\n' "$k" >> deploy/.env`,
och sedan `docker compose -f deploy/docker-compose.yml up -d` (inte `restart`).

## Loggar

```sh
docker logs --tail 200 sbf-musikquiz2      # appen. Loggar bibliotekets id, aldrig adressen
docker logs --tail 200 musikquiz-sso       # grinden: inloggningar och 401/302
docker logs -f sbf-musikquiz2              # följ i realtid
```

## Backup

Nattbackupen (`~/srv/Dockers/mac-backup.sh`) tar med:

- koden och `deploy/.env` i `~/srv/projekt/musikquiz2`, av sig själv via slingan över `~/srv/projekt`
- datamappen **utan mediafiler**, som `$D/projekt/musikquiz2-data.tar.gz`, med ett eget block efter slingan:

```sh
tar --exclude=media -czf "$D/projekt/musikquiz2-data.tar.gz" -C "$HOME/srv" musikquiz-data
```

Quiz, lägen, delningar och inställningar kommer alltså med. Mediafilerna (mapparna `media`) gör det inte, eftersom de annars
sparas 14 gånger på samma disk. Papperskorgen skyddar mot misstag i sju dagar. Kontrollera med `mac-backup.sh --kontroll`
efter första natten.

Återställa datamappen ur backupen:

```sh
docker compose -f deploy/docker-compose.yml stop musikquiz2
tar -xzf <backup>/projekt/musikquiz2-data.tar.gz -C ~/srv
docker compose -f deploy/docker-compose.yml start musikquiz2
```

Efter en återställning saknas mediafilerna. Ägarna får ladda upp dem igen eller importera quizet från en egen export.

## Kontroller före publicering

Görs på Macen innan `spela` och `quiz` läggs i Cloudflare, och igen efter större ändringar.

```sh
# Containern kan skriva i datamappen
docker exec sbf-musikquiz2 sh -c 'touch /data/.prov && rm /data/.prov'
# Spelporten svarar
curl -s 127.0.0.1:3102/api/health                                         # {"ok": true, ...}
# Spelporten litar inte på inloggningshuvudet
curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-Email: prov@helsingborg.se' 127.0.0.1:3102/api/admin/info   # 404
# Quizmasterporten är inte publicerad
curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:8081/                    # 000 (ingen anslutning)
# Grinden skickar till Entra
curl -s -o /dev/null -w '%{http_code}' -A 'Mozilla/5.0' 127.0.0.1:4204/  # 302 mot login.microsoftonline.com
# Grinden tar bort huvudet och kräver inloggning
curl -s -o /dev/null -w '%{http_code}' -H 'X-Forwarded-Email: prov@helsingborg.se' 127.0.0.1:4204/api/admin/info   # 401
# Grinden i sin helhet
bash ~/srv/Dockers/oauth2-proxy-uppgradera.sh test musikquiz-sso
```

Går skrivprovet inte igenom: avkommentera `user: "501:20"` under `musikquiz2` i `deploy/docker-compose.yml` och kör
`docker compose -f deploy/docker-compose.yml up -d` igen.

Kontroller utifrån efter publicering:

- `https://spela.sbfgid.se/api/health` svarar 200.
- `https://quiz.sbfgid.se/` utan kaka går till Entra. Logga in i ett privat fönster och se biblioteket med exempelquizet.
  Ett 302 bevisar bara att skyddet håller, inte att sidan bakom fungerar.
- Hämta en mediafil två gånger inloggad: svarshuvudet `cf-cache-status` får inte vara `HIT`.

## Backa

```sh
cd ~/srv/Dockers
node cf-macstudio.js bort quiz
node cf-macstudio.js bort spela
cd ~/srv/projekt/musikquiz2
docker compose -f deploy/docker-compose.yml down
```

`down` tar bort containrarna och nätet men inte datamappen. v1 (`musikquiz.sbfgid.se`, projektet `musikquiz`) berörs inte.
Ta också bort raden för `musikquiz2` i `mac-backup.sh` om tjänsten avvecklas för gott, och skriv en rad i
`~/srv/backup/natt/avvecklade.txt`, annars larmar backupen.
