# Käyttöönotto ja päivittäminen Rocky Linux 9.x -virtuaalikoneella

Tämä ohje kuvaa, miten **Ariya** (Fintraffic Digitraffic AFIR -kerääjä) ja **Ariya Web** (latausasemien hinta- ja karttahaku) otetaan tuotantokäyttöön Rocky Linux 9.x -virtuaalikoneella **Podman + systemd Quadlet** -ratkaisulla ja **Apache `httpd`** HTTPS-käänteisproxyllä, sekä miten niitä päivitetään ja ylläpidetään hallitusti.

Suositeltu ajotapa Rocky Linux 9.x -ympäristössä on **Podman + systemd Quadlet**:
- Podman kuuluu suoraan Rocky Linux 9:n peruspaketteihin (ei tarvetta erilliselle Docker-daemonille tai `podman-compose`-paketille).
- Systemd Quadlet käynnistää kontit automaattisesti koneen uudelleenkäynnistyksessä, valvoo tilaa, uudelleenkäynnistää kaatuneen prosessin ja ohjaa lokit suoraan `journalctl`:ään.
- Konttien sisällä sovellukset ajetaan ei-root-käyttäjänä (`ariya`, UID 10001) eikä isäntäkoneen hakemistoja liitetä kontteihin, joten SELinux (`Enforcing`) toimii siististi.
- Molemmat kontit sidotaan vain paikalliseen loopback-osoitteeseen (`127.0.0.1`), ja vain **Apache `httpd`** kuuntelee ulkoista HTTPS-liikennettä (`443/tcp`).

> **Tärkeää:** Ariya-kerääjää (`ariya.service`) tulee aina ajaa **yhtenä instanssina**, jotta MQTT-tilaviestejä ei käsitellä päällekkäin (ks. [backend_architectre.md](backend_architectre.md)). Web-sovelluksen arkkitehtuuri on kuvattu dokumentissa [frontend_architecture.md](frontend_architecture.md).

---

## Esivaatimukset

- **Käyttöjärjestelmä:** Rocky Linux 9.x (suositus päivitetty 9.4+ / Podman 4.9+ Quadlet- ja healthcheck-tuen vuoksi)
- **Oikeudet:** käyttäjätunnus, jolla on `sudo`-oikeudet
- **Verkkoyhteydet (ulospäin, TCP 443):**
  - `afir.digitraffic.fi` (AFIR REST API + MQTT WebSocket `wss://afir.digitraffic.fi:443/mqtt`)
  - `docker.io` (`python:3.12-slim` -peruskuvan hakuun konttien rakennuksen aikana)
  - `pypi.org` / `files.pythonhosted.org` (Python-riippuvuuksien asennus kontin rakennuksen aikana)
  - `github.com` (lähdekoodin hakuun ja päivityksiin)
- **Palomuuri (sisäänpäin):**
  - Pelkkä kerääjä: ulkoisia portteja ei tarvitse avata; tilatarkistus (`/healthz`, `/readyz`) sidotaan osoitteeseen `127.0.0.1:8080`.
  - Web-sovellus Apache-käänteisproxyn takana: avataan `80/tcp` (HTTP → HTTPS -ohjaus ja Let's Encrypt) ja `443/tcp` (HTTPS). `ariya-web` kuuntelee vain osoitteessa `127.0.0.1:5000`.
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

> **Ulkoinen tietokanta:** Jos käytät erillistä PostgreSQL + PostGIS -palvelinta (esim. Azure Flexible Server tai oma tietokantapalvelin), ohita kohdat **2.1** ja **2.2** ja varmista vain kohdan **2.3** mukainen tietokanta, `postgis`-laajennus sekä sovelluskäyttäjien oikeudet.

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

### 2.3 Tietokannan, PostGIS-laajennuksen ja kerääjäkäyttäjän luonti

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

> Jos annat myöhemmin oikeuksia uudelleen olemassa olevalle käyttäjälle, repositoriosta löytyy valmis apuskripti [sqlpermissions.sql](../sqlpermissions.sql). Web-sovelluksen lukuoikeudellinen käyttäjä (`ariya_web_ro`) luodaan kohdassa **6.1** sen jälkeen, kun kerääjä on luonut taulut.

---

## 3. Lähdekoodin haku ja kerääjän ympäristömuuttujat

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

## 4. Kerääjäkontin rakentaminen ja systemd-palvelun käyttöönotto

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
- `Network=host` mahdollistaa yhteyden paikalliseen PostgreSQL:ään osoitteessa `127.0.0.1:5432`.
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

## 5. Kerääjän toiminnan tarkistaminen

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

## 6. Web-sovellus (`ariya-web`) ja Apache `httpd` HTTPS -käänteisproxy

Web-sovellus ajetaan omana Podman-konttinaan (`ariya-web.service`) osoitteessa `127.0.0.1:5000`, ja Rocky Linuxin **Apache `httpd`** hoitaa HTTPS/TLS-salauksen ja käänteisproxyn julkiseen verkkoon (tai sisäverkkoon).

> **Miksi HTTPS tarvitaan?** Selaimen `Geolocation API` toimii vain HTTPS-yhteyden yli (lukuun ottamatta `localhostia`), ja myös HTTP Basic Auth edellyttää salattua yhteyttä, jotta käyttäjätunnus ja salasana eivät kulje selkokielisenä verkossa.

### 6.1 Read-only-tietokantakäyttäjän luonti (`ariya_web_ro`)

Kun kerääjä (`ariya.service`) on käynnistynyt kerran ja luonut tietokantataulut, luo web-sovellukselle oma vain-lukuoikeudellinen tietokantatunnus (vastaa tiedostoa [sql/web_readonly_user.sql](../sql/web_readonly_user.sql)):

```bash
sudo -u postgres psql <<'SQL'
CREATE USER ariya_web_ro WITH PASSWORD 'VAIHDA_WEB_RO_SALASANA';
GRANT CONNECT ON DATABASE afir TO ariya_web_ro;

\c afir
GRANT USAGE ON SCHEMA public TO ariya_web_ro;
GRANT SELECT ON TABLE
    operators,
    locations,
    evses,
    tariffs,
    evse_current_status
TO ariya_web_ro;
SQL
```

### 6.2 Web-sovelluksen ympäristömuuttujat

Luo web-kontille oma asetustiedosto `/etc/ariya/ariya-web.env` (näin web-kontti käyttää vain `ariya_web_ro`-tunnusta eikä sillä ole kirjoitusoikeuksia tietokantaan):

```bash
sudo tee /etc/ariya/ariya-web.env >/dev/null <<'EOF'
# Read-only tietokantayhteys
WEB_PGHOST=127.0.0.1
WEB_PGPORT=5432
WEB_PGDATABASE=afir
WEB_PGUSER=ariya_web_ro
WEB_PGPASSWORD=VAIHDA_WEB_RO_SALASANA
WEB_PGSSLMODE=prefer

# HTTP Basic Auth (vaihda vahva salasana)
WEB_AUTH_USERNAME=ariya
WEB_AUTH_PASSWORD=VAIHDA_WEB_KIRJAUTUMISSALASANA

# Sido vain loopback-liitäntään Apache-käänteisproxyn taakse
WEB_HOST=127.0.0.1
WEB_PORT=5000
WEB_WORKERS=2
WEB_THREADS=4

# Hakuparametrien oletukset
WEB_TIMEZONE=Europe/Helsinki
WEB_DEFAULT_KWH=63
WEB_DEFAULT_DURATION_MINUTES=60
WEB_DEFAULT_RADIUS_KM=20
WEB_DEFAULT_MIN_POWER_KW=100
WEB_DB_POOL_MIN_SIZE=1
WEB_DB_POOL_MAX_SIZE=5

LOG_LEVEL=INFO
LOG_FORMAT=text
EOF
sudo chmod 600 /etc/ariya/ariya-web.env
sudo vi /etc/ariya/ariya-web.env
```

*(Muista: älä käytä lainausmerkkejä arvojen ympärillä.)*

### 6.3 Web-konttikuvan rakentaminen ja systemd Quadlet -yksikkö

Rakenna web-konttikuva tiedostosta [Containerfile.web](../Containerfile.web):

```bash
cd /opt/ariya
sudo podman build -t localhost/ariya-web:latest -f Containerfile.web .
```

Luo Quadlet-yksikkö `/etc/containers/systemd/ariya-web.container`:

```bash
sudo tee /etc/containers/systemd/ariya-web.container >/dev/null <<'EOF'
[Unit]
Description=Ariya Web - EV fast charger price finder
Wants=network-online.target
After=network-online.target postgresql-16.service ariya.service

[Container]
Image=localhost/ariya-web:latest
ContainerName=ariya-web
Network=host
EnvironmentFile=/etc/ariya/ariya-web.env
PodmanArgs=--stop-timeout=15
HealthCmd=python -m ariya.web.healthcheck
HealthInterval=30s
HealthTimeout=5s
HealthStartPeriod=20s
HealthRetries=3
HealthOnFailure=kill

[Service]
Restart=always
RestartSec=10
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
EOF
```

Lataa systemd uudelleen, käynnistä `ariya-web.service` ja testaa paikallinen tilapäätepiste:

```bash
sudo systemctl daemon-reload
sudo systemctl start ariya-web.service
sudo systemctl status ariya-web.service
curl -fsS http://127.0.0.1:5000/health
echo ""
```

Vastauksen pitäisi olla `{"database":"ok","status":"ok"}`.

### 6.4 Apache `httpd` -käänteisproxy ja HTTPS

#### 1. Pakettien, SELinuxin ja palomuurin valmistelu

Varmista, että `httpd` ja `mod_ssl` on asennettu:

```bash
sudo dnf install -y httpd mod_ssl
```

**SELinux (pakollinen Rocky Linux 9:ssä):** Salli Apachen avata verkkoyhteyksiä paikalliseen taustapalveluun (`127.0.0.1:5000`), muuten proxy palauttaa `503 Service Unavailable`:

```bash
sudo setsebool -P httpd_can_network_connect 1
```

Avaa HTTP- ja HTTPS-portit palomuurissa (`firewalld`):

```bash
sudo firewall-cmd --permanent --add-service=http
sudo firewall-cmd --permanent --add-service=https
sudo firewall-cmd --reload
```

Varmista, että tarvittavat Apache-moduulit (`proxy_module`, `proxy_http_module`, `headers_module`, `ssl_module`) ovat käytössä (Rocky Linux 9:ssä nämä ovat päällä oletuksena):

```bash
httpd -M | grep -E 'proxy|headers|ssl'
```

#### 2. Apache VirtualHost -konfiguraatio

Luo tiedosto `/etc/httpd/conf.d/ariya-web.conf` (vaihda `ariya.esimerkki.fi` omaksi verkkotunnukseksesi ja sertifikaattipolut omiesi mukaisiksi):

```apache
<VirtualHost *:80>
    ServerName ariya.esimerkki.fi

    # Salli Let's Encrypt ACME-tarkistus HTTP:n yli, ohjaa kaikki muu HTTPS:ään
    RewriteEngine On
    RewriteCond %{REQUEST_URI} !^/\.well-known/acme-challenge/
    RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [R=301,L]
</VirtualHost>

<VirtualHost *:443>
    ServerName ariya.esimerkki.fi

    SSLEngine on
    SSLCertificateFile /etc/letsencrypt/live/ariya.esimerkki.fi/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/ariya.esimerkki.fi/privkey.pem

    # Suositellut TLS-asetukset
    SSLProtocol all -SSLv3 -TLSv1 -TLSv1.1
    Header always set Strict-Transport-Security "max-age=31536000; includeSubDomains"
    Header always set X-Content-Type-Options "nosniff"
    Header always set X-Frame-Options "DENY"
    Header always set Referrer-Policy "strict-origin-when-cross-origin"

    # Käänteisproxy paikalliseen ariya-web-konttiin (127.0.0.1:5000)
    ProxyPreserveHost On
    ProxyRequests Off
    RequestHeader set X-Forwarded-Proto "https"
    RequestHeader set X-Forwarded-Port "443"

    ProxyPass / http://127.0.0.1:5000/ retry=0 timeout=30
    ProxyPassReverse / http://127.0.0.1:5000/

    ErrorLog logs/ariya-web-error.log
    CustomLog logs/ariya-web-access.log combined
</VirtualHost>
```

> **Huomioita Apache-konfiguraatiosta:**
> - **Basic Auth:** `mod_proxy` välittää selaimen `Authorization`-otsikon automaattisesti `ariya-web`-kontille, joten kirjautuminen toimii suoraan Flaskin kautta (`/etc/ariya/ariya-web.env`-tunnuksilla). Älä määritä samanaikaisesti erillistä `AuthType Basic` -lohkoa Apacheen eri tunnuksilla.
> - **Alipolku (valinnainen):** Jos jaat saman `VirtualHost`:n muiden palveluiden kanssa, käytä mieluiten omaa alidomainia (esim. `ariya.esimerkki.fi`), koska käyttöliittymän JavaScript kutsuu rajapintaa polusta `/api/chargers`.
> - **Ei `no-referrer`-otsikkoa:** Käytä `strict-origin-when-cross-origin`-arvoa.

#### 3. TLS-sertifikaatti (Let's Encrypt / Certbot)

Jos palvelimella on julkinen DNS-nimi (esim. `ariya.esimerkki.fi`), asenna Certbot ja hae maksuton TLS-sertifikaatti ennen `443`-lohkon aktivointia (tai anna Certbotin luoda HTTPS-VirtualHost automaattisesti):

```bash
sudo dnf install -y certbot python3-certbot-apache
sudo systemctl enable --now httpd
sudo certbot --apache -d ariya.esimerkki.fi
sudo systemctl enable --now certbot-renew.timer
```

*(Jos luot ensin vain portin 80 `<VirtualHost *:80>` -lohkon, `certbot --apache` lisää SSL-lohkon ja sertifikaattipolut puolestasi, minkä jälkeen voit lisätä `ProxyPass`- ja `Header`-rivit HTTPS-lohkoon.)*

#### 4. Konfiguraation tarkistus ja Apachen uudelleenlataus

```bash
sudo apachectl configtest
sudo systemctl enable --now httpd
sudo systemctl reload httpd
```

### 6.5 Web-sovelluksen toiminnan tarkistaminen

```bash
# Ilman tunnuksia etusivun täytyy palauttaa HTTP 401 Unauthorized
curl -I https://ariya.esimerkki.fi/

# Healthcheck-päätepiste (200 OK)
curl -fsS https://ariya.esimerkki.fi/health
echo ""

# Tunnuksilla etusivu palauttaa HTTP 200 OK
curl -I -u ariya:VAIHDA_WEB_KIRJAUTUMISSALASANA https://ariya.esimerkki.fi/
```

Avaa `https://ariya.esimerkki.fi/` selaimessa (myös puhelimella), kirjaudu Basic Auth -tunnuksilla ja testaa **Hae sijaintini ja etsi** -painiketta.

---

## 7. Ratkaisun päivittäminen

Ariya-kerääjä ajaa käynnistyessään automaattisesti uudet `migrations/`-hakemiston SQL-migraatiot (`schema_migrations`-taulun avulla). Päivitys tehdään pysäyttämällä vanha instanssi ja käynnistämällä uusi samalla `systemctl restart` -komennolla, jolloin kerääjäinstansseja on aina vain yksi.

### 7.1 Päivitysvaiheet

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

   Vertaa `.env.example`-tiedostoa tuotantoasetuksiin ja lisää mahdolliset uudet muuttujat tiedostoihin `/etc/ariya/ariya.env` ja `/etc/ariya/ariya-web.env`:

   ```bash
   sudo diff -u /opt/ariya/.env.example /etc/ariya/ariya.env || true
   ```

5. **Merkitse edelliset toimivat konttikuvat palautusta varten ja rakenna uudet kuvat**:

   ```bash
   sudo podman tag localhost/ariya:latest localhost/ariya:previous
   sudo podman tag localhost/ariya-web:latest localhost/ariya-web:previous
   cd /opt/ariya
   sudo podman build --pull=newer -t localhost/ariya:latest -f Containerfile .
   sudo podman build --pull=newer -t localhost/ariya-web:latest -f Containerfile.web .
   ```

   *(Jos haluat päivittää myös Python-peruskuvan ja kaikki Python-riippuvuudet puhtaalta pöydältä ilman välimuistia, lisää valitsin `--no-cache`.)*

6. **Käynnistä palvelut uudelleen**:

   Jos muokkasit myös `.container`-tiedostoja hakemistossa `/etc/containers/systemd/`, aja ensin `sudo systemctl daemon-reload`.

   ```bash
   sudo systemctl restart ariya.service
   sudo systemctl restart ariya-web.service
   ```

7. **Varmista päivityksen onnistuminen**:

   ```bash
   sudo systemctl status ariya.service ariya-web.service
   sudo journalctl -u ariya.service -n 50 --no-pager
   sudo journalctl -u ariya-web.service -n 50 --no-pager
   curl -fsS http://127.0.0.1:8080/readyz
   echo ""
   curl -fsS http://127.0.0.1:5000/health
   echo ""
   ```

8. **Siivoa vanhat käyttämättömät välikuvat**:

   ```bash
   sudo podman image prune -f
   ```

### 7.2 Palautus edelliseen versioon (Rollback)

Jos uusi versio ei käynnisty tai toimii virheellisesti (eikä peruuttamatonta tietokantamigraatiota ole ajettu):

```bash
sudo podman tag localhost/ariya:previous localhost/ariya:latest
sudo podman tag localhost/ariya-web:previous localhost/ariya-web:latest
sudo systemctl restart ariya.service ariya-web.service
sudo journalctl -u ariya.service -u ariya-web.service -n 50 --no-pager
```

Jos päivitys sisälsi uuden tietokantamigraation, joka täytyy perua:
1. Pysäytä palvelut: `sudo systemctl stop ariya-web.service ariya.service`
2. Palauta ennen päivitystä otettu tietokantavarmuuskopio (`pg_restore`)
3. Palauta edelliset konttikuvat (`:previous` → `:latest`) ja käynnistä `ariya.service` sekä `ariya-web.service`.

### 7.3 Käyttöjärjestelmän ja peruskuvien tietoturvapäivitykset

- Päivitä Rocky Linux, PostgreSQL ja Apache `httpd` säännöllisesti:
  ```bash
  sudo dnf upgrade -y
  ```
- Rakenna konttikuvat ajoittain uudelleen tuoreemmalla `python:3.12-slim` -peruskuvalla:
  ```bash
  cd /opt/ariya
  sudo podman build --pull=newer --no-cache -t localhost/ariya:latest -f Containerfile .
  sudo podman build --pull=newer --no-cache -t localhost/ariya-web:latest -f Containerfile.web .
  sudo systemctl restart ariya.service ariya-web.service
  ```

---

## 8. Ylläpito ja vianmääritys

### Hyödyllisiä komentoja

```bash
# Palveluiden hallinta
sudo systemctl status ariya.service ariya-web.service httpd.service
sudo systemctl restart ariya.service
sudo systemctl restart ariya-web.service
sudo systemctl reload httpd.service

# Lokien seuranta
sudo journalctl -u ariya.service -f
sudo journalctl -u ariya-web.service -f
sudo tail -f /var/log/httpd/ariya-web-error.log

# Konttien tilatarkistus käsin
sudo podman healthcheck run ariya
sudo podman healthcheck run ariya-web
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
| `Ident authentication failed for user "afir_user"` / `"ariya_web_ro"` | PostgreSQL:n `pg_hba.conf` käyttää vielä `ident`-tunnistusta paikalliselle TCP-yhteydelle | Vaihda `127.0.0.1/32` ja `::1/128` arvoon `scram-sha-256` ja aja `sudo systemctl reload postgresql-16` |
| `permission denied to create extension "postgis"` | `postgis`-laajennusta ei ole otettu käyttöön ennen sovelluksen ensikäynnistystä | Aja `CREATE EXTENSION IF NOT EXISTS postgis;` kerran `postgres`-pääkäyttäjänä `afir`-tietokannassa |
| `permission denied for table ...` `ariya-web`-lokeissa | `ariya_web_ro`-käyttäjältä puuttuu `SELECT`-oikeus tauluihin | Aja kohdan **6.1** `GRANT SELECT` -lauseet (tai [sql/web_readonly_user.sql](../sql/web_readonly_user.sql)) |
| Tietokantayhteys tai tunnistautuminen epäonnistuu salasanan vuoksi | Erikoismerkit `DATABASE_URL`:ssa ilman URL-koodausta tai lainausmerkit `.env`-tiedostossa | Poista lainausmerkit env-tiedostoista ja käytä erillisiä `PG*`/`WEB_PG*`-muuttujia (tai URL-koodaa erikoismerkit, esim. `#` → `%23`) |
| `systemctl enable ariya.service` antaa virheen | Systemd Quadlet -yksikköä ei aktivoida `enable`-komennolla | Tarkista että `[Install] WantedBy=multi-user.target` on `.container`-tiedostossa ja aja `sudo systemctl daemon-reload` |
| `/readyz` palauttaa `503` heti käynnistyksen jälkeen | Alkutilannekuvan (`/locations/statuses/all`) ja MQTT-yhteyden valmistuminen kestää tyypillisesti 10–60 s | Odota hetki ja tarkista tilanne komennolla `sudo journalctl -u ariya.service -n 50` |
| Apache palauttaa `503 Service Unavailable` ja lokissa on `Permission denied: AH00957` | SELinux estää Apachen ulospäin menevät proxy-yhteydet (`127.0.0.1:5000`) | Aja `sudo setsebool -P httpd_can_network_connect 1` |
| Selaimen paikannus (`Geolocation API`) epäonnistuu | Sovellusta käytetään salaamattoman HTTP:n yli | Käytä sovellusta HTTPS-osoitteesta Apache-käänteisproxyn kautta |
| Basic Auth kysyy salasanaa toistuvasti | Sekä Apache että Flask vaativat eri Basic Auth -tunnuksia | Poista erillinen `AuthType Basic` Apachesta ja anna Flaskin hoitaa Basic Auth (`/etc/ariya/ariya-web.env`) |

### Vaihtoehto: `compose.yaml` ja `podman-compose`

Repositoriossa on mukana myös [compose.yaml](../compose.yaml) paikallista testausta tai Compose-pohjaista ajoa varten (sisältää sekä `ariya`- että `ariya-web`-palvelut). Rocky Linux 9:ssä `podman-compose` vaatii EPEL-pakettivaraston (`sudo dnf install -y podman-compose`), eikä `podman compose up -d` yksinään käynnistä kontteja uudelleen virtuaalikoneen bootissa ilman erillistä `podman-restart.service`-palvelua. Tuotantokäyttöön virtuaalikoneella suositellaan siksi yllä kuvattua **systemd Quadlet** -ratkaisua.
