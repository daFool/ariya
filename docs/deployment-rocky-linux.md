# Käyttöönotto ja päivittäminen Rocky Linux 9.x -virtuaalikoneella

Tämä ohje kuvaa, miten **Ariya** (Fintraffic Digitraffic AFIR -kerääjä) otetaan tuotantokäyttöön Rocky Linux 9.x -virtuaalikoneella ja miten sitä päivitetään ja ylläpidetään hallitusti.

Suositeltu ajotapa Rocky Linux 9.x -ympäristössä on **Podman + systemd Quadlet**:
- Podman kuuluu suoraan Rocky Linux 9:n peruspaketteihin (ei tarvetta erilliselle Docker-daemonille tai `podman-compose`-paketille).
- Systemd Quadlet käynnistää kontin automaattisesti koneen uudelleenkäynnistyksessä, valvoo tilaa, uudelleenkäynnistää kaatuneen prosessin ja ohjaa lokit suoraan `journalctl`:ään.
- Kontin sisällä sovellus ajetaan ei-root-käyttäjänä (`ariya`, UID 10001) eikä isäntäkoneen hakemistoja liitetä konttiin, joten SELinux (`Enforcing`) toimii ilman lisämäärityksiä.

> **Tärkeää:** Ariyaa tulee aina ajaa **yhtenä instanssina**, jotta MQTT-tilaviestejä ei käsitellä päällekkäin (ks. [architecture.md](architecture.md)).

---

## Esivaatimukset

- **Käyttöjärjestelmä:** Rocky Linux 9.x (suositus päivitetty 9.4+ / Podman 4.9+ Quadlet- ja healthcheck-tuen vuoksi)
- **Oikeudet:** käyttäjätunnus, jolla on `sudo`-oikeudet
- **Verkkoyhteydet (ulospäin, TCP 443):**
  - `afir.digitraffic.fi` (AFIR REST API + MQTT WebSocket `wss://afir.digitraffic.fi:443/mqtt`)
  - `docker.io` (`python:3.12-slim` -peruskuvan hakuun kontin rakennuksen aikana)
  - `github.com` (lähdekoodin hakuun ja päivityksiin)
- **Palomuuri:** sisäänpäin suuntautuvia portteja ei tarvitse avata julkiseen verkkoon; tilatarkistus (`/healthz`, `/readyz`) sidotaan osoitteeseen `127.0.0.1:8080`.
- **Resurssisuositus:** vähintään 1–2 vCPU ja 2 GB RAM (suositus 4 GB RAM, jos PostgreSQL ajetaan samalla virtuaalikoneella). Varaa tietokannalle riittävästi levytilaa, sillä `evse_status_history`-taulu kasvaa arviolta ~1,8 miljoonaa riviä kuukaudessa.

---

## 1. Peruspakettien asennus

Päivitä järjestelmä ja asenna Podman, Git sekä `curl`:

```bash
sudo dnf update -y
sudo dnf install -y podman git curl
```

Varmista Podmanin versio (suositus ≥ 4.9):

```bash
podman --version
```

---

## 2. PostgreSQL + PostGIS -tietokannan käyttöönotto

> **Ulkoinen tietokanta:** Jos käytät erillistä PostgreSQL + PostGIS -palvelinta (esim. Azure Flexible Server tai oma tietokantapalvelin), ohita kohdat **2.1** ja **2.2** ja varmista vain kohdan **2.3** mukainen tietokanta, `postgis`-laajennus sekä sovelluskäyttäjän oikeudet.

### 2.1 PGDG-pakettivarasto ja asennus

Rocky Linux 9:n oletuspakettivarastot eivät sisällä PostGIS-laajennusta, joten PostgreSQL ja PostGIS asennetaan virallisesta PGDG-pakettivarastosta.

```bash
# Ota EPEL ja CRB (CodeReady Builder) käyttöön PostGIS-riippuvuuksia varten
sudo dnf install -y epel-release
sudo dnf config-manager --set-enabled crb

# Lisää PGDG-pakettivarasto (x86_64; ARM64-koneella vaihda polkuun EL-9-aarch64)
sudo dnf install -y https://download.postgresql.org/pub/repos/yum/reporpms/EL-9-x86_64/pgdg-redhat-repo-latest.noarch.rpm

# Poista käyttöjärjestelmän sisäinen PostgreSQL-moduuli käytöstä
sudo dnf -qy module disable postgresql

# Asenna PostgreSQL 16 ja PostGIS 3.4 (tai uudempi pari, esim. postgresql17 + postgis35_17)
sudo dnf install -y postgresql16-server postgresql16-contrib postgis34_16
```

### 2.2 Tietokannan alustus ja paikallisen salasanatunnistuksen salliminen

Alusta tietokantaklusteri ja käynnistä palvelu:

```bash
sudo /usr/pgsql-16/bin/postgresql-16-setup initdb
sudo systemctl enable --now postgresql-16
```

Rocky Linuxin PGDG-asennus käyttää oletuksena `ident`-tunnistusta paikallisille TCP-yhteyksille (`127.0.0.1` / `::1`), jolloin salasanalla yhdistäminen epäonnistuu. Muokkaa tiedostoa `/var/lib/pgsql/16/data/pg_hba.conf`:

```bash
sudo vi /var/lib/pgsql/16/data/pg_hba.conf
```

Vaihda tiedoston lopusta paikallisten IPv4- ja IPv6-yhteyksien tunnistusmenetelmäksi `scram-sha-256`:

```text
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256
```

Lataa PostgreSQL:n asetukset uudelleen:

```bash
sudo systemctl reload postgresql-16
```

### 2.3 Tietokannan, PostGIS-laajennuksen ja käyttäjän luonti

Ariya ajaa käynnistyessään skeemamigraatiot (`migrations/`), mutta ei-superuser-käyttäjä (`afir_user`) ei voi itse asentaa `postgis`-laajennusta ensimmäistä kertaa. Ota `postgis` käyttöön `postgres`-pääkäyttäjänä ja luo tietokanta sekä sovelluskäyttäjä (vastaa repositorion tiedostoa [sqluser.sql](../sqluser.sql)):

```bash
sudo -u postgres psql <<'SQL'
CREATE DATABASE afir;
CREATE USER afir_user WITH PASSWORD 'VAIHDA_VAHVA_SALASANA';
GRANT CONNECT ON DATABASE afir TO afir_user;

\c afir
CREATE EXTENSION IF NOT EXISTS postgis;

GRANT USAGE, CREATE ON SCHEMA public TO afir_user;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO afir_user;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO afir_user;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO afir_user;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO afir_user;
SQL
```

> Jos annat myöhemmin oikeuksia uudelleen olemassa olevalle käyttäjälle, repositoriosta löytyy valmis apuskripti [sqlpermissions.sql](../sqlpermissions.sql).

---

## 3. Lähdekoodin haku ja ympäristömuuttujat

Kloonaa repositorio hakemistoon `/opt/ariya`:

```bash
sudo git clone https://github.com/daFool/ariya.git /opt/ariya
```

*(Jos käytät SSH-avainta tai yksityistä repositoriota, käytä osoitetta `git@github.com:daFool/ariya.git`.)*

Luo asetushakemisto ja kopioi ympäristömuuttujapohja:

```bash
sudo install -d -m 750 /etc/ariya
sudo cp /opt/ariya/.env.example /etc/ariya/ariya.env
sudo chmod 600 /etc/ariya/ariya.env
sudo vi /etc/ariya/ariya.env
```

Tarkista ja muokkaa vähintään seuraavat asetukset tiedostossa `/etc/ariya/ariya.env`:

```ini
# Suositeltu tapa: erilliset PG*-muuttujat (salasanan erikoismerkit koodataan automaattisesti)
PGHOST=127.0.0.1
PGPORT=5432
PGDATABASE=afir
PGUSER=afir_user
PGPASSWORD=VAIHDA_VAHVA_SALASANA
PGSSLMODE=prefer

# Pakollinen tunniste Digitraffic-rajapinnalle (esim. Organisaatio/sovellus)
DIGITRAFFIC_USER=OmaOrganisaatio/ariya-afir-collector

# Sido healthcheck vain paikalliseen loopback-liitäntään VM:llä
HEALTH_HOST=127.0.0.1
HEALTH_PORT=8080

# Lokitus (text tai json)
LOG_LEVEL=INFO
LOG_FORMAT=text
```

> **Huomioita `/etc/ariya/ariya.env`-tiedostosta:**
> - **Älä käytä lainausmerkkejä** arvojen ympärillä (`"..."` tai `'...'`), sillä Podmanin `EnvironmentFile` tulkitsee lainausmerkit osaksi muuttujan arvoa.
> - Jos käytät `DATABASE_URL`-muuttujaa erillisten `PG*`-muuttujien sijaan, kommentoi `PG*`-rivit pois ja muista URL-koodata salasanan erikoismerkit (esim. `#` → `%23`).
> - Ulkoisen tietokannan (esim. Azure Flexible Server) kanssa aseta `PGHOST=<palvelin>` ja `PGSSLMODE=require`.

---

## 4. Konttikuvan rakentaminen ja systemd-palvelun käyttöönotto

### 4.1 Konttikuvan rakentaminen

Rakenna paikallinen Podman-kuva tiedostosta [Containerfile](../Containerfile):

```bash
cd /opt/ariya
sudo podman build -t localhost/ariya:latest -f Containerfile .
```

### 4.2 Systemd Quadlet -yksikön luonti

Luo tiedosto `/etc/containers/systemd/ariya.container`:

```bash
sudo tee /etc/containers/systemd/ariya.container >/dev/null <<'EOF'
[Unit]
Description=Ariya - Fintraffic Digitraffic AFIR collector
Wants=network-online.target
After=network-online.target postgresql-16.service

[Container]
Image=localhost/ariya:latest
ContainerName=ariya
Network=host
EnvironmentFile=/etc/ariya/ariya.env
PodmanArgs=--stop-timeout=20
HealthCmd=python -m ariya.healthcheck
HealthInterval=30s
HealthTimeout=5s
HealthStartPeriod=60s
HealthRetries=3
HealthOnFailure=kill

[Service]
Restart=always
RestartSec=10
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
```

Huomioita yksikön asetuksista:
- Jos käytät ulkoista tietokantaa (tai toista PostgreSQL-versiota, esim. `postgresql-17.service`), poista tai päivitä `postgresql-16.service` riviltä `After=`.
- `Network=host` vastaa repositorion `compose.yaml`-tiedostoa ja mahdollistaa yhteyden paikalliseen PostgreSQL:ään osoitteessa `127.0.0.1:5432`.
- `PodmanArgs=--stop-timeout=20` ja `TimeoutStopSec=30` antavat Ariyan 15 sekunnin hallitulle sammutukselle (`SIGTERM`) riittävästi aikaa viimeistellä keskeneräiset tietokantatransaktiot.
- `HealthOnFailure=kill` yhdessä `Restart=always`-asetuksen kanssa käynnistää kontin uudelleen, jos tilatarkistus (`/healthz`) epäonnistuu kolme kertaa peräkkäin.

### 4.3 Palvelun aktivointi ja käynnistys

Lataa systemd-generaattorit uudelleen ja käynnistä palvelu:

```bash
sudo systemctl daemon-reload
sudo systemctl start ariya.service
```

> **Huom:** Quadlet-yksiköille ei ajeta `systemctl enable ariya.service` -komentoa. `[Install]`-osion `WantedBy=multi-user.target` huolehtii automaattisesta käynnistymisestä koneen bootissa heti `daemon-reload`-komennon jälkeen.

---

## 5. Toiminnan tarkistaminen

Tarkista palvelun tila ja lokit:

```bash
sudo systemctl status ariya.service
sudo journalctl -u ariya.service -f
```

Ensimmäisessä käynnistyksessä lokista pitäisi näkyä:
1. Tietokantapoolin avautuminen
2. Migraation `001_initial_schema` suoritus (`Applied 1 migration(s): 001_initial_schema`)
3. `evse_status_history`-kuukausiosioiden luonti
4. Healthcheck-palvelimen käynnistyminen (`127.0.0.1:8080`)
5. MQTT-yhteyden avautuminen ja alkutilannekuvien haku (`/operators`, `/locations/all`, `/tariffs/all`, `/locations/statuses/all`)

Tarkista HTTP-tilapäätepisteet:

```bash
curl -s http://127.0.0.1:8080/healthz
echo ""
curl -s http://127.0.0.1:8080/readyz
echo ""
```

Kun sovellus on valmis, `/readyz` palauttaa HTTP `200 OK` ja JSON-vastauksen, jossa `"status": "ready"`, `"database_ok": true`, `"migrations_done": true`, `"mqtt_connected": true` ja `"status_synced": true`.

Tarkista myös Podmanin tila ja tietokannan rivimäärät:

```bash
sudo podman ps
```

```bash
sudo -u postgres psql -d afir -c "
SELECT 'operators' AS tbl, count(*) FROM operators
UNION ALL SELECT 'locations', count(*) FROM locations
UNION ALL SELECT 'evses', count(*) FROM evses
UNION ALL SELECT 'tariffs', count(*) FROM tariffs
UNION ALL SELECT 'evse_current_status', count(*) FROM evse_current_status;
"
```

---

## 6. Ratkaisun päivittäminen

Ariya ajaa käynnistyessään automaattisesti uudet `migrations/`-hakemiston SQL-migraatiot (`schema_migrations`-taulun avulla). Päivitys tehdään pysäyttämällä vanha instanssi ja käynnistämällä uusi samalla `systemctl restart` -komennolla, jolloin instansseja on aina vain yksi.

### 6.1 Päivitysvaiheet

1. **Hae päivitykset ja tarkista, mitä muuttuu** (erityisesti `migrations/` ja `.env.example`):

   ```bash
   cd /opt/ariya
   sudo git fetch origin
   git log HEAD..origin/main --stat
   ```

2. **Ota tietokantavarmuuskopio ennen päivitystä** (erityisen tärkeää, jos päivitys sisältää uusia SQL-migraatioita):

   ```bash
   sudo install -d -m 750 /var/backups/ariya
   sudo -u postgres pg_dump -Fc afir | sudo tee "/var/backups/ariya/afir_$(date +%Y%m%d_%H%M%S).dump" >/dev/null
   ```

3. **Päivitä lähdekoodi**:

   ```bash
   cd /opt/ariya
   sudo git pull --ff-only
   ```

4. **Tarkista uudet tai muuttuneet ympäristömuuttujat**:

   Vertaa `.env.example`-tiedostoa tuotantoasetuksiin ja lisää mahdolliset uudet muuttujat tiedostoon `/etc/ariya/ariya.env`:

   ```bash
   sudo diff -u /opt/ariya/.env.example /etc/ariya/ariya.env || true
   ```

5. **Merkitse edellinen toimiva konttikuva palautusta varten ja rakenna uusi kuva**:

   ```bash
   sudo podman tag localhost/ariya:latest localhost/ariya:previous
   cd /opt/ariya
   sudo podman build --pull=newer -t localhost/ariya:latest -f Containerfile .
   ```

   *(Jos haluat päivittää myös Python-peruskuvan ja kaikki Python-riippuvuudet puhtaalta pöydältä ilman välimuistia, lisää valitsin `--no-cache`.)*

6. **Käynnistä palvelu uudelleen**:

   Jos muokkasit myös tiedostoa `/etc/containers/systemd/ariya.container`, aja ensin `sudo systemctl daemon-reload`.

   ```bash
   sudo systemctl restart ariya.service
   ```

7. **Varmista päivityksen onnistuminen**:

   ```bash
   sudo systemctl status ariya.service
   sudo journalctl -u ariya.service -n 50 --no-pager
   curl -fsS http://127.0.0.1:8080/readyz
   ```

8. **Siivoa vanhat käyttämättömät välikuvat**:

   ```bash
   sudo podman image prune -f
   ```

### 6.2 Palautus edelliseen versioon (Rollback)

Jos uusi versio ei käynnisty tai toimii virheellisesti (eikä peruuttamatonta tietokantamigraatiota ole ajettu):

```bash
sudo podman tag localhost/ariya:previous localhost/ariya:latest
sudo systemctl restart ariya.service
sudo journalctl -u ariya.service -n 50 --no-pager
```

Jos päivitys sisälsi uuden tietokantamigraation, joka täytyy perua:
1. Pysäytä palvelu: `sudo systemctl stop ariya.service`
2. Palauta ennen päivitystä otettu tietokantavarmuuskopio (`pg_restore`)
3. Palauta edellinen konttikuva (`localhost/ariya:previous` → `localhost/ariya:latest`) ja käynnistä `ariya.service`.

### 6.3 Käyttöjärjestelmän ja peruskuvan tietoturvapäivitykset

- Päivitä Rocky Linux ja PostgreSQL säännöllisesti:
  ```bash
  sudo dnf upgrade -y
  ```
- Rakenna konttikuva ajoittain uudelleen tuoreemmalla `python:3.12-slim` -peruskuvalla:
  ```bash
  cd /opt/ariya
  sudo podman build --pull=newer --no-cache -t localhost/ariya:latest -f Containerfile .
  sudo systemctl restart ariya.service
  ```

---

## 7. Ylläpito ja vianmääritys

### Hyödyllisiä komentoja

```bash
# Palvelun hallinta
sudo systemctl status ariya.service
sudo systemctl restart ariya.service
sudo systemctl stop ariya.service

# Lokien seuranta
sudo journalctl -u ariya.service -f
sudo journalctl -u ariya.service --since "1 hour ago"

# Kontin tilatarkistus käsin
sudo podman healthcheck run ariya
```

### Levytilan ja kuukausiosioiden hallinta

Ariya luo tulevat kuukausiosiot (`evse_status_history_YYYY_MM`) automaattisesti, mutta ei poista vanhoja osioita. Voit tarkistaa taulujen ja osioiden koot:

```bash
sudo -u postgres psql -d afir -c "
SELECT relname AS table_name,
       pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_catalog.pg_statio_user_tables
ORDER BY pg_total_relation_size(relid) DESC
LIMIT 20;
"
```

Jos haluat myöhemmin poistaa vanhan säilytysajan ylittäneen kuukausiosion, se onnistuu kevyesti pudottamalla yksittäinen osio (esim. `DROP TABLE evse_status_history_2025_01;`).

### Yleisimmät ongelmatilanteet

| Oire | Syy | Ratkaisu |
| --- | --- | --- |
| `Ident authentication failed for user "afir_user"` | PostgreSQL:n `pg_hba.conf` käyttää vielä `ident`-tunnistusta paikalliselle TCP-yhteydelle | Vaihda `127.0.0.1/32` ja `::1/128` arvoon `scram-sha-256` ja aja `sudo systemctl reload postgresql-16` |
| `permission denied to create extension "postgis"` | `postgis`-laajennusta ei ole otettu käyttöön ennen sovelluksen ensikäynnistystä | Aja `CREATE EXTENSION IF NOT EXISTS postgis;` kerran `postgres`-pääkäyttäjänä `afir`-tietokannassa |
| Tietokantayhteys tai tunnistautuminen epäonnistuu salasanan vuoksi | Erikoismerkit `DATABASE_URL`:ssa ilman URL-koodausta tai lainausmerkit `/etc/ariya/ariya.env`-tiedostossa | Poista lainausmerkit env-tiedostosta ja käytä erillisiä `PG*`-muuttujia (tai URL-koodaa erikoismerkit, esim. `#` → `%23`) |
| `systemctl enable ariya.service` antaa virheen | Systemd Quadlet -yksikköä ei aktivoida `enable`-komennolla | Tarkista että `[Install] WantedBy=multi-user.target` on tiedostossa `/etc/containers/systemd/ariya.container` ja aja `sudo systemctl daemon-reload` |
| `/readyz` palauttaa `503` heti käynnistyksen jälkeen | Alkutilannekuvan (`/locations/statuses/all`) ja MQTT-yhteyden valmistuminen kestää tyypillisesti 10–60 s | Odota hetki ja tarkista tilanne komennolla `sudo journalctl -u ariya.service -n 50` |

### Vaihtoehto: `compose.yaml` ja `podman-compose`

Repositoriossa on mukana myös [compose.yaml](../compose.yaml) paikallista testausta tai Compose-pohjaista ajoa varten. Rocky Linux 9:ssä `podman-compose` vaatii EPEL-pakettivaraston (`sudo dnf install -y podman-compose`), eikä `podman compose up -d` yksinään käynnistä konttia uudelleen virtuaalikoneen bootissa ilman erillistä `podman-restart.service`-palvelua. Tuotantokäyttöön virtuaalikoneella suositellaan siksi yllä kuvattua **systemd Quadlet** -ratkaisua.
