# Arkkitehtuuri

```mermaid
flowchart LR
    subgraph Fintraffic["Fintraffic Digitraffic AFIR"]
        REST["REST API<br/>/operators, /locations/all,<br/>/tariffs/all, /locations/statuses/all"]
        MQTT["MQTT WebSocket<br/>wss://afir.digitraffic.fi:443/mqtt<br/>(aihe: status-v1/#)"]
    end

    subgraph Container["Python-sovelluskontti (Podman / Docker / ACA / VM)"]
        direction TB
        MIGRATE["Käynnistyksen migraatiot<br/>(Alembic / SQL-versiot)"]
        SCHED["Ajastin & tilannekuvat<br/>(käynnistys, reconnect, 1h / 24h)"]
        LISTENER["Jatkuva MQTT-kuuntelija<br/>(aiomqtt + puskurointi)"]
        DIFF["Muutostarkistus & DB-pooli<br/>(psycopg async)"]

        SCHED -->|"1. Perustiedot, hinnat & alkutila"| DIFF
        LISTENER -->|"2. Reaaliaikaiset tilaviestit"| DIFF
    end

    subgraph DB["PostgreSQL + PostGIS (Azure Flexible Server / VM / kontti)"]
        direction TB
        REF_CURR[("Perustiedot (nykytila)<br/>operators, locations,<br/>evses, tariffs")]
        REF_HIST[("Perustietojen historia<br/>*_history")]
        STAT_CURR[("Saatavuuden nykytila (~22 000 riviä)<br/>evse_current_status")]
        STAT_HIST[("Saatavuuden muutosloki (~1,8M riviä/kk)<br/>evse_status_history")]
    end

    REST -->|"HTTPS GET (gzip + Digitraffic-User)"| SCHED
    MQTT -->|"WSS tilavirta"| LISTENER

    MIGRATE -.->|"Luo / päivittää skeeman"| DB
    DIFF <-->|"Vertaa & UPSERT"| REF_CURR
    DIFF -->|"INSERT jos muuttui / poistui"| REF_HIST
    DIFF <-->|"Vertaa aikaleima & päivitä"| STAT_CURR
    DIFF -->|"INSERT vain jos tila vaihtui"| STAT_HIST
```

*Kuva 1. Arkkitehtuuri*

## Tavoite

Digitrafficin sivuilta löytyy [AFIR – Alternative Fuels](https://www.digitraffic.fi/en/road-traffic/afir/) REST- ja MQTT-rajapinta Suomen latausasemien tietojen lukemiseen. Tämän sovelluksen tavoitteena on:

- **Operaattorit (CPO Operators):** Lukea ajastetusti (aluksi kerran vuorokaudessa) REST-rajapinnasta tiedot operaattoreista tietokantaan, tallentaen nykytilan omaan tauluunsa (`operators`) ja muutoshistorian omaan tauluunsa (`operators_history`).
- **Latausasemat ja latauspisteet (Charging Point Locations & EVSEs):** Lukea ajastetusti (aluksi kerran vuorokaudessa) REST-rajapinnasta tiedot asemista ja niiden latauspisteistä, tallentaen nykytilan omiin tauluihinsa (`locations`, `evses`) ja muutoshistorian omiin tauluihinsa (`locations_history`, `evses_history`).
- **Hinnastot (Charging Point Tariffs):** Lukea ajastetusti (aluksi kerran tunnissa) REST-rajapinnasta tiedot hinnoista, tallentaen nykytilan omaan tauluunsa (`tariffs`) ja muutoshistorian omaan tauluunsa (`tariffs_history`).
- **Saatavuustiedot (Charging Point Status):** Lukea REST-rajapinnasta käynnistyksessä ja yhteyskatkojen jälkeen saatavuustietojen perustila (`/locations/statuses/all`) ja sen jälkeen vastaanottaa muutokset reaaliaikaisesti MQTT-notifikaatioina. Nykytila ylläpidetään taulussa `evse_current_status` muutosten tunnistamiseksi, ja varsinaiset tilanmuutokset tallennetaan muutoshistoriaan tauluun `evse_status_history`.

## Toteutusperiaatteet ja tekniset reunaehdot

### Kontti, ajoympäristö ja skeemamigraatiot
- Sovellus toteutetaan OCI/Docker-yhteensopivana **Podman-konttina Pythonilla** (yksi asynkroninen prosessi: `asyncio`, `aiomqtt`, `httpx` ja `psycopg` async-yhteyspooli).
- Konttia ajetaan **yhtenä instanssina**, jotta MQTT-tilaviestejä ei käsitellä päällekkäin useasta instanssista.
- Yhteystiedot ja ajastusvälit annetaan ympäristömuuttujina (esim. `DATABASE_URL` tai `PGHOST`/`PGPORT`/`PGDATABASE`/`PGUSER`/`PGPASSWORD`, `DIGITRAFFIC_USER` sekä synkronointivälit).
- Käynnistyessään kontti tarkistaa tietokannan skeemaversion ja ajaa tarvittavat taulujen luonnit ja päivitykset hallitusti migraatiotyökalulla (esim. **Alembic** tai numeroidut SQL-migraatiot `schema_migrations`-taululla).
- Kontti tukee hallittua sammutusta (`SIGTERM`) sekä tilatarkistusta (healthcheck), joka valvoo tietokanta- ja MQTT-yhteyden toimivuutta.

### Digitraffic AFIR -rajapinnan käyttö
- Kaikissa REST-pyynnöissä lähetetään vaaditut otsikot `Accept-Encoding: gzip` sekä sovelluksen tunnistava `Digitraffic-User`.
- Suurille aineistoille hyödynnetään suoria `/all`-tilannekuvapäätepisteitä (`/locations/all`, `/tariffs/all`, `/locations/statuses/all`), jolloin kursorisivutusta (`?cursor=...`) ei normaalitilanteessa tarvita (ja `/operators` palautuu yhtenä taulukkona).

### Synkronointijärjestys ja tietojen eheys
- **Käynnistys ja MQTT-reconnect:** Tapahtumien katoamisen estämiseksi MQTT-kuuntelija tilaa aiheen `status-v1/#` ja puskuroi saapuvat viestit muistiin *ennen* REST-tilannekuvan (`/locations/statuses/all`) hakua. Kun tilannekuva on ajettu tietokantaan, puskuroidut MQTT-viestit käsitellään perään.
- **Aikaleimavertailu:** `evse_current_status`-taulua päivitetään vain, jos tulevan viestin tapahtuma-aikaleima (`lastUpdatedAt` REST:ssä, `time` MQTT:ssä) on uudempi kuin (tai yhtä uusi eri tilalla kuin) kannassa oleva tieto. Näin hitaampi REST-tilannekuva tai väärässä järjestyksessä saapuva viesti ei ylikirjoita uudempaa tilaa eikä luo virheellisiä rivejä `evse_status_history`-tauluun.
- **Viite-eheys uusille latauspisteille:** MQTT:stä voi saapua tilaviesti uudelle EVSE:lle ennen seuraavaa vuorokausittaista `locations`-hakua. Tämän vuoksi saatavuustauluissa (`evse_current_status`, `evse_status_history`) ei käytetä kovaa `FOREIGN KEY` -rajoitetta `evses`-tauluun, vaan tiedot yhdistetään EVSE-tunnisteen perusteella.
- **Perustietojen muutoshistoria ja poistot:** Operaattoreiden, sijaintien, EVSE-pisteiden ja hintojen muutokset tunnistetaan sisällön vertailulla (esim. sisältötiiviste / hash). Jos aiemmin kannassa ollut kohde puuttuu uudemmasta täydestä REST-hauasta, poistuminen tai deaktivoituminen kirjataan vastaavaan `*_history`-tauluun.
