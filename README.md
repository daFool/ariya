# Ariya — Fintraffic Digitraffic AFIR -kerääjä

Asynkroninen Python-konttisovellus Suomen sähköautojen latausasematietojen (operaattorit, sijainnit, latauspisteet, hinnastot ja reaaliaikainen saatavuus) keräämiseen [Fintraffic Digitraffic AFIR](https://www.digitraffic.fi/en/road-traffic/afir/) REST- ja MQTT-rajapinnoista PostgreSQL + PostGIS -tietokantaan.

Katso yksityiskohtainen suunnittelu dokumenteista:
- [docs/backend_architectre.md](docs/backend_architectre.md) — kerääjän arkkitehtuuri, synkronointijärjestys ja reunaehdot
- [docs/relations.md](docs/relations.md) — PostgreSQL + PostGIS -tietokantarakenne, mäppäykset ja paikkatietokyselyt
- [docs/frontend_architecture.md](docs/frontend_architecture.md) — Flask-web-sovellus, OCPI-hinnanlaskenta ja karttanäkymä
- [docs/deployment-rocky-linux.md](docs/deployment-rocky-linux.md) — käyttöönotto ja päivittäminen Rocky Linux 9.x -virtuaalikoneella

## Ominaisuudet

- **Käynnistyksen SQL-migraatiot (`schema_migrations`)** ja automaattinen `evse_status_history`-kuukausiosioiden hallinta (kuluva + tulevat kuukaudet + `DEFAULT`-osio).
- **Ajastettu perustietojen synkronointi:**
  - `/operators` (oletus 24 h) → `operators` & `operators_history`
  - `/locations/all` (oletus 24 h) → `locations`, `evses` & `*_history` (yhdessä transaktiossa, PostGIS `geog` generoituu automaattisesti)
  - `/tariffs/all` (oletus 1 h) → `tariffs` & `tariffs_history`
  - Ehdollinen `ETag` (`If-None-Match`), `Accept-Encoding: gzip` ja `Digitraffic-User`-otsikot.
- **Reaaliaikainen saatavuusseuranta (`status-v1/#`):**
  - Tilaa MQTT WebSocket -virran (`wss://afir.digitraffic.fi:443/mqtt`) ja puskuroi viestit muistiin *ennen* `/locations/statuses/all`-tilannekuvan hakua sekä käynnistyksessä että yhteyskatkojen jälkeen.
  - Aikaleimavertailu (`lastUpdatedAt` / `time`) estää vanhentuneita viestejä ylikirjoittamasta uudempaa tilaa ja kirjaa `evse_status_history`-tauluun vain todelliset tilanvaihdokset.
- **Käytettävyys:** hallittu sammutus (`SIGTERM`/`SIGINT`) sekä HTTP-tilatarkistukset (`/healthz`, `/readyz`) ja konttisisäinen `python -m ariya.healthcheck`.

## Käyttöönotto Podmanilla / Dockerilla

1. Kopioi ympäristömuuttujapohja ja aseta tietokantayhteys sekä oma `DIGITRAFFIC_USER`-tunniste:
   ```bash
   cp .env.example .env
   ```
   Huomaa: jos käytät paikallista PostgreSQL-palvelinta ei-superuser-tunnuksella, varmista että `postgis`-laajennus on otettu käyttöön kohdetietokannassa (`CREATE EXTENSION IF NOT EXISTS postgis;`).
2. Käynnistä sovelluskontti (yhtenä instanssina, `network_mode: host` paikallisen PostgreSQL:n käyttöä varten):
   ```bash
   podman compose up --build -d
   ```
3. Tarkista tila:
   ```bash
   curl http://localhost:8080/healthz
   curl http://localhost:8080/readyz
   curl http://localhost:5000/health
   ```

## Web-sovellus (`ariya-web`)

`compose.yaml` sisältää oman konttipalvelun `ariya-web` ([Containerfile.web](Containerfile.web)), joka etsii selaimen sijainnin perusteella halvimmat vapaat CCS-suurteholatausasemat ja näyttää ne MapLibre GL JS + OpenFreeMap -kartalla:

- Suojattu HTTP Basic Authilla (`WEB_AUTH_USERNAME` ja `WEB_AUTH_PASSWORD` `.env`-tiedostossa).
- Suositeltu read-only-tietokantakäyttäjä: [sql/web_readonly_user.sql](sql/web_readonly_user.sql) (`WEB_DATABASE_URL`).
- Selaimen `Geolocation API` ja Basic Auth edellyttävät tuotannossa **HTTPS**-käänteisproxya (paikallisesti `http://localhost:5000` toimii ilman TLS:ää).

## Paikallinen kehitys ja testaus

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python -m unittest discover -s tests -v
```
