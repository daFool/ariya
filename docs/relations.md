# Tietokantarakenne

Tämä dokumentti kuvaa [arkkitehtuurin](architecture.md) mukaisen PostgreSQL + PostGIS -tietokantarakenteen Fintraffic Digitraffic AFIR -datan tallentamiseen. Rakenne ja sarakemäppäykset on vahvistettu elävän rajapinnan (`/api/charging-network/v1/*`) täysiä tilannekuvia vasten.

## Suunnitteluperiaatteet

1. **Vahvistetut luonnolliset avaimet:**
   - `operators`: `(country_code, party_id)` (vastaa myös API:n `id`-arvoa `countryCode*partyId`).
   - `locations`: `(country_code, party_id, location_id)` — **yhdistelmäavain on välttämätön**, koska pelkkä `properties.id` esiintyy tuotantodatassa samoilla arvoilla eri operaattoreiden välillä.
   - `evses`, `evse_current_status` ja `evse_status_history`: **`evse_id`** — globaalisti yksilöllinen tunniste (ISO 15118 / eMI3). `/locations/statuses/all` palauttaa ainoastaan `evseId`-kentän (ilman operaattori- tai sijaintitunnisteita), joten `evse_id`-pääavain yhdistää REST-tilannekuvat, MQTT-viestit ja `evses`-taulun suoraan 1:1.
   - `tariffs`: `(country_code, party_id, tariff_id)`.
2. **Hybridimalli (tyypitetyt sarakkeet + `JSONB`):** Kyselyissä ja suodatuksessa tarvittavat kentät (koordinaatit, kaupunki, pysäköintityyppi, maksimiteho kW, virtatyypit, liitinstandardit, kyvykkyydet, valuutta, verollisuus) nostetaan omiksi sarakkeikseen, ja alkuperäinen rajapintaobjekti talletetaan `raw_payload JSONB` -sarakkeeseen. Muutostarkistus tehdään sisältötiivisteen (`content_hash`) avulla.
3. **Eheys vs. reaaliaikaisen datan sietokyky:**
   - `evses` → `locations` käyttää kovaa `FOREIGN KEY` -rajoitetta, koska EVSE-tiedot saapuvat saman `/locations/all`-vastauksen sisällä.
   - `evse_current_status` ja `evse_status_history` **eivät** käytä kovaa `FOREIGN KEY` -rajoitetta `evses`-tauluun, jotta MQTT:stä saapuva tilaviesti uudelle latauspisteelle tallentuu myös ennen seuraavaa vuorokausittaista `locations`-hakua.
   - `locations` ja `tariffs` → `operators` sekä kaikki `*_history`-taulut käyttävät loogista viittausta ilman kovaa vierasavainta, jotta puuttuva operaattoritieto ei pysäytä sijaintien tai hintojen tallennusta ja muutoshistoria säilyy itsenäisenä.
4. **Poistojen käsittely:** Perustietotauluissa rivejä ei poisteta fyysisesti (`DELETE`), vaan katoaminen täydestä REST-hauasta merkitään kentillä `is_active = false` ja `removed_at = now()`, ja vastaavaan `*_history`-tauluun kirjataan `REMOVED`-rivi.
5. **Paikkatieto (PostGIS) säde- ja reittihakuja varten:** `locations`-tauluun sisällytetään heti PostGIS-laajennuksen generoitu `GEOGRAPHY(Point, 4326)` -sarake (`geog`) ja `GIST`-indeksi. `GEOGRAPHY`-tyyppi laskee etäisyydet metreinä WGS84-ellipsoidilla ilman pohjoisten leveysasteiden projektiovääristymää.
6. **Aikasarjan osiointi:** `evse_status_history` (~1,8 M riviä/kk) osioidaan kuukausittain (`PARTITION BY RANGE (status_at)`), jolloin indeksit pysyvät pieninä ja vanhan historian arkistointi tai poisto onnistuu kevyesti osioittain.

---

## ER-kaavio

```mermaid
erDiagram
    operators ||..o{ locations : "looginen (country_code, party_id)"
    operators ||..o{ tariffs : "looginen (country_code, party_id)"
    locations ||--o{ evses : "FK (country_code, party_id, location_id)"

    operators ||..o{ operators_history : "muutoshistoria"
    locations ||..o{ locations_history : "muutoshistoria"
    evses ||..o{ evses_history : "muutoshistoria"
    tariffs ||..o{ tariffs_history : "muutoshistoria"

    evses |o..o| evse_current_status : "looginen (evse_id, ei FK)"
    evses |o..o{ evse_status_history : "looginen (evse_id, ei FK)"

    operators {
        text country_code PK
        text party_id PK
        text operator_id
        text name
        text website
        text content_hash
        jsonb raw_payload
        boolean is_active
        timestamptz first_seen_at
        timestamptz last_seen_at
        timestamptz removed_at
    }

    operators_history {
        bigint id PK
        text country_code
        text party_id
        text change_type
        text content_hash
        jsonb payload
        timestamptz observed_at
    }

    locations {
        text country_code PK
        text party_id PK
        text location_id PK
        text name
        text street
        text city
        text postal_code
        text address_country_code
        text parking_type
        boolean charging_when_closed
        double_precision latitude
        double_precision longitude
        geography geog
        text content_hash
        jsonb raw_payload
        boolean is_active
        timestamptz source_created_at
        timestamptz source_updated_at
        timestamptz first_seen_at
        timestamptz last_seen_at
        timestamptz removed_at
    }

    locations_history {
        bigint id PK
        text country_code
        text party_id
        text location_id
        text change_type
        text content_hash
        jsonb payload
        timestamptz source_updated_at
        timestamptz observed_at
    }

    evses {
        text evse_id PK
        text country_code FK
        text party_id FK
        text location_id FK
        text physical_reference
        text floor_level
        numeric max_power_kw
        text_array power_types
        text_array connector_standards
        text_array capabilities
        text_array tariff_ids
        jsonb connectors
        text content_hash
        jsonb raw_payload
        boolean is_active
        timestamptz source_created_at
        timestamptz source_updated_at
        timestamptz first_seen_at
        timestamptz last_seen_at
        timestamptz removed_at
    }

    evses_history {
        bigint id PK
        text evse_id
        text country_code
        text party_id
        text location_id
        text change_type
        text content_hash
        jsonb payload
        timestamptz source_updated_at
        timestamptz observed_at
    }

    tariffs {
        text country_code PK
        text party_id PK
        text tariff_id PK
        text currency
        text tariff_type
        text tax_included
        timestamptz start_at
        timestamptz end_at
        jsonb elements
        text content_hash
        jsonb raw_payload
        boolean is_active
        timestamptz source_updated_at
        timestamptz first_seen_at
        timestamptz last_seen_at
        timestamptz removed_at
    }

    tariffs_history {
        bigint id PK
        text country_code
        text party_id
        text tariff_id
        text change_type
        text content_hash
        jsonb payload
        timestamptz source_updated_at
        timestamptz observed_at
    }

    evse_current_status {
        text evse_id PK
        text status
        timestamptz status_at
        timestamptz api_modified_at
        text source
        timestamptz updated_at
    }

    evse_status_history {
        bigint id PK
        timestamptz status_at PK
        text evse_id
        text previous_status
        text status
        text source
        timestamptz observed_at
    }
```

*Kuva 1. Tietokannan taulut ja suhteet (yhtenäinen viiva = FK, katkoviiva = looginen yhteys)*

---

## Taulukohtainen yhteenveto

| Taulu | Rooli | Pääavain | Mitattu / arvioitu koko | Päivitystapa |
|---|---|---|---|---|
| `operators` | CPO-operaattorien nykytila | `(country_code, party_id)` | ~20 riviä | REST `/operators` 1x/24h |
| `operators_history` | Operaattoritietojen muutoshistoria | `(id)` | pieni | INSERT muutoksessa / poistossa |
| `locations` | Latausasemien nykytila | `(country_code, party_id, location_id)` | ~4 000 riviä | REST `/locations/all` 1x/24h |
| `locations_history` | Asematietojen muutoshistoria | `(id)` | maltillinen | INSERT muutoksessa / poistossa |
| `evses` | Latauspisteiden (EVSE) nykytila | `(evse_id)` | ~22 000 riviä | REST `/locations/all` 1x/24h |
| `evses_history` | Latauspisteiden muutoshistoria | `(id)` | maltillinen | INSERT muutoksessa / poistossa |
| `tariffs` | Hinnastojen nykytila | `(country_code, party_id, tariff_id)` | ~1 850 riviä | REST `/tariffs/all` 1x/1h |
| `tariffs_history` | Hinnastojen muutoshistoria | `(id)` | kohtuullinen | INSERT muutoksessa / poistossa |
| `evse_current_status` | EVSE-saatavuuden nykytila | `(evse_id)` | ~22 000 riviä | REST `/locations/statuses/all` + MQTT |
| `evse_status_history` | EVSE-saatavuuden muutosloki (osioitu) | `(id, status_at)` | ~1,8 M riviä/kk | INSERT vain tilan vaihtuessa |
| `schema_migrations` | Tietokantaskeeman versioseuranta | `(version)` | muutamia rivejä | Käynnistyksen migraatiot |

---

## API → SQL -sarakemäppäykset

Kaikki päätepisteet sijaitsevat osoitteessa `https://afir.digitraffic.fi/api/charging-network/v1/`.

### 1. `GET /operators` → `operators`

Palauttaa juuritason JSON-taulukon. Rajapinta ei sisällä aikaleimakenttää (`modifiedAt`/`lastUpdated`), joten muutokset tunnistetaan `content_hash`-tiivisteellä.

| SQL-sarake | JSON-polku | Tyyppi / muunnos | Huomio |
|---|---|---|---|
| `country_code` | `countryCode` | `TEXT NOT NULL` | ISO-3166-1 alpha-2 (esim. `FI`, `NO`) |
| `party_id` | `partyId` | `TEXT NOT NULL` | CPO-tunnus (esim. `001`, `HLN`, `ABC`) |
| `operator_id` | `id` | `TEXT NOT NULL` | Yhdistetty tunnus (esim. `FI*001`) |
| `name` | `details.name` | `TEXT` | Operaattorin nimi |
| `website` | `details.website` | `TEXT` | Verkkosivu |
| `raw_payload` | *(koko objekti)* | `JSONB NOT NULL` | Sisältää myös mahdollisen `details.logo`-objektin |

### 2. `GET /locations/all` → `locations` ja `evses`

Palauttaa GeoJSON `FeatureCollection` -objektin (`features[]`). Yksi feature sisältää aseman (`locations`) ja sen sisäkkäiset latauspisteet (`properties.evses[]` → `evses`).

**`locations` (`features[]`):**

| SQL-sarake | JSON-polku | Tyyppi / muunnos | Huomio |
|---|---|---|---|
| `country_code` | `properties.operator.countryCode` | `TEXT NOT NULL` | ISO-2 (`FI`, `NO`) |
| `party_id` | `properties.operator.partyId` | `TEXT NOT NULL` | Operaattoritunnus |
| `location_id` | `properties.id` | `TEXT NOT NULL` | Ei globaalisti yksilöllinen yksinään (esiintyy samoja eri CPO:illa) |
| `name` | `properties.name` | `TEXT` | Voi olla `NULL` |
| `street` | `properties.address.street` | `TEXT` | Katuosoite |
| `city` | `properties.address.city` | `TEXT` | Kaupunki / kunta |
| `postal_code` | `properties.address.postalCode` | `TEXT` | Voi olla `NULL` |
| `address_country_code` | `properties.address.countryCode` | `TEXT` | ISO-3 (`FIN`), eri muoto kuin operaattorin `countryCode` |
| `parking_type` | `properties.parkingType` | `TEXT` | Valinnainen (`PARKING_LOT`, `ON_STREET`, `ALONG_MOTORWAY`, ...) |
| `charging_when_closed` | `properties.chargingWhenClosed` | `BOOLEAN` | Valinnainen |
| `longitude` | `geometry.coordinates[0]` | `DOUBLE PRECISION` | GeoJSON-järjestys on `[lon, lat]` |
| `latitude` | `geometry.coordinates[1]` | `DOUBLE PRECISION` | |
| `geog` | *(generoitu)* | `GEOGRAPHY(Point, 4326)` | `ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography` |
| `source_created_at` | `properties.createdAt` | `TIMESTAMPTZ` | |
| `source_updated_at` | `properties.modifiedAt` | `TIMESTAMPTZ` | |
| `raw_payload` | *(feature ilman `properties.evses`-listaa)* | `JSONB NOT NULL` | `evses` poistetaan ennen hashin ja `raw_payload`-kentän muodostusta, jotteivät EVSE-muutokset luo turhia `locations_history`-rivejä |

**`evses` (`features[].properties.evses[]`):**

| SQL-sarake | JSON-polku | Tyyppi / muunnos | Huomio |
|---|---|---|---|
| `evse_id` | `id` | `TEXT NOT NULL` | Globaalisti yksilöllinen (esim. `FI*911*E*PDC*FI1000061*0000001`), ei sisällä `/`-merkkejä |
| `country_code` | *(emo-location)* | `TEXT NOT NULL` | FK `locations`-tauluun |
| `party_id` | *(emo-location)* | `TEXT NOT NULL` | FK `locations`-tauluun |
| `location_id` | *(emo-location)* | `TEXT NOT NULL` | FK `locations`-tauluun |
| `physical_reference` | `physicalReference` | `TEXT` | Voi olla tyhjä / `NULL` |
| `floor_level` | `floorLevel` | `TEXT` | Valinnainen (esim. pysäköintihallin kerros) |
| `max_power_kw` | `connectors[].maxElectricPower` | `NUMERIC(8, 2)` | **API antaa tehon watteina (W)** (esim. `22170`, `400000`) → muunnos `MAX(maxElectricPower) / 1000.0` |
| `power_types` | `connectors[].powerType` | `TEXT[]` | Uniikit, lajitellut arvot (`DC`, `AC_3_PHASE`, `AC_1_PHASE`) |
| `connector_standards` | `connectors[].standard` | `TEXT[]` | Uniikit, lajitellut arvot (`IEC_62196_T2_COMBO`, `IEC_62196_T2`, `CHADEMO`, `DOMESTIC_F`, ...) |
| `capabilities` | `capabilities` | `TEXT[]` | Lajiteltu taulukko (`CREDIT_CARD_PAYABLE`, `CONTACTLESS_CARD_SUPPORT`, `RFID_READER`, ...); `NULL` → `'{}'` |
| `tariff_ids` | `connectors[].tariffIds[]` | `TEXT[]` | Uniikit, lajitellut tariffitunnisteet liittimiltä |
| `connectors` | `connectors` | `JSONB NOT NULL` | Täydet liitintiedot (`maxVoltage`, `maxAmperage`, `format`, `tariffIds`, ...) |
| `source_created_at` | `createdAt` | `TIMESTAMPTZ` | |
| `source_updated_at` | `modifiedAt` | `TIMESTAMPTZ` | |
| `raw_payload` | *(koko EVSE-objekti)* | `JSONB NOT NULL` | Sisältää myös mahdollisen EVSE-tason `geometry`- ja `directions`-kentän |

### 3. `GET /tariffs/all` → `tariffs`

Palauttaa objektin `{ pagination, modifiedAt, tariffs: [...] }`.

| SQL-sarake | JSON-polku | Tyyppi / muunnos | Huomio |
|---|---|---|---|
| `country_code` | `countryCode` | `TEXT NOT NULL` | ISO-2 |
| `party_id` | `partyId` | `TEXT NOT NULL` | CPO-tunnus |
| `tariff_id` | `id` | `TEXT NOT NULL` | Tariffitunnus |
| `currency` | `currency` | `TEXT` | Valuutta (esim. `EUR`) |
| `tariff_type` | `type` | `TEXT` | Valinnainen (`REGULAR`, `AD_HOC_PAYMENT` tai `NULL`) |
| `tax_included` | `taxIncluded` | `TEXT` | `YES`, `NO`, `N/A` |
| `start_at` | `startDateTime` | `TIMESTAMPTZ` | Valinnainen voimassaolon alku |
| `end_at` | `endDateTime` | `TIMESTAMPTZ` | Valinnainen voimassaolon loppu |
| `elements` | `elements` | `JSONB NOT NULL` | Hintakomponentit ja rajoitukset |
| `source_updated_at` | `lastUpdated` | `TIMESTAMPTZ` | |
| `raw_payload` | *(koko tariffiobjekti)* | `JSONB NOT NULL` | Sisältää myös mahdolliset `tariffAltText`- ja `tariffAltUrl`-kentät |

### 4. `GET /locations/statuses/all` ja MQTT `status-v1/#` → `evse_current_status` & `evse_status_history`

- **REST (`/locations/statuses/all`)** palauttaa `{ pagination, modifiedAt, statuses: [...] }`, jossa jokainen kohde on:
  `{ "evseId": "...", "status": "AVAILABLE", "lastUpdatedAt": "...", "modifiedAt": "..." }`
  - `lastUpdatedAt` on CPO:n raportoima tapahtuma-aikaleima (vastaa MQTT:n `time`-kenttää).
  - `modifiedAt` on Digitrafficin palvelinpuolen muutoshetki.
- **MQTT (`wss://afir.digitraffic.fi:443/mqtt`)** käyttää aihetta:
  `status-v1/<operatorCountryCode>/<operatorPartyId>/<locationId>/<evseId>`
  ja JSON-viestiä `{ "status": "CHARGING", "time": "2026-11-29T12:00:00.000Z" }`.

| SQL-sarake | REST-polku | MQTT-lähde | Huomio |
|---|---|---|---|
| `evse_id` | `evseId` | aiheen 5. segmentti (`topic.split("/")[4]`) | Pääavain |
| `status` | `status` | `status` | `AVAILABLE`, `CHARGING`, `BLOCKED`, `OUTOFORDER`, `INOPERATIVE`, `RESERVED`, `PLANNED`, `UNKNOWN`, `REMOVED` |
| `status_at` | `lastUpdatedAt` | `time` | Vertailuaikaleima RESTin ja MQTT:n välillä |
| `api_modified_at` | `modifiedAt` | `NULL` | Vain `evse_current_status`-taulussa diagnostiikkaa varten |
| `source` | `'REST'` | `'MQTT'` | |

---

## PostgreSQL DDL

Alla oleva skeema on yhteensopiva PostgreSQL 15+ -versioiden ja **PostGIS 3+** -laajennuksen kanssa. (Paikallisessa kontissa käytetään esim. `postgis/postgis`-kuvaa ja Azure Flexible Serverissä sallitaan `postgis`-laajennus.)

### 1. Laajennukset ja skeeman versioseuranta

```sql
CREATE EXTENSION IF NOT EXISTS postgis;

-- Jos käytetään kevyitä SQL-migraatioita (Alembic luo vastaavan alembic_version-taulun automaattisesti):
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

### 2. Operaattorit (`operators` & `operators_history`)

```sql
CREATE TABLE operators (
    country_code  TEXT NOT NULL,
    party_id      TEXT NOT NULL,
    operator_id   TEXT NOT NULL,
    name          TEXT,
    website       TEXT,
    content_hash  TEXT NOT NULL,
    raw_payload   JSONB NOT NULL,
    is_active     BOOLEAN NOT NULL DEFAULT true,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    removed_at    TIMESTAMPTZ,
    PRIMARY KEY (country_code, party_id)
);

CREATE TABLE operators_history (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code TEXT NOT NULL,
    party_id     TEXT NOT NULL,
    change_type  TEXT NOT NULL CHECK (change_type IN ('CREATED', 'UPDATED', 'REMOVED', 'RESTORED')),
    content_hash TEXT,
    payload      JSONB,
    observed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_operators_history_key_time
    ON operators_history (country_code, party_id, observed_at DESC);
CREATE INDEX idx_operators_history_observed_at
    ON operators_history (observed_at DESC);
```

### 3. Latausasemat (`locations` & `locations_history`)

```sql
CREATE TABLE locations (
    country_code         TEXT NOT NULL,
    party_id             TEXT NOT NULL,
    location_id          TEXT NOT NULL,
    name                 TEXT,
    street               TEXT,
    city                 TEXT,
    postal_code          TEXT,
    address_country_code TEXT,
    parking_type         TEXT,
    charging_when_closed BOOLEAN,
    latitude             DOUBLE PRECISION,
    longitude            DOUBLE PRECISION,
    geog                 GEOGRAPHY(Point, 4326) GENERATED ALWAYS AS (
        CASE
            WHEN latitude BETWEEN -90 AND 90
             AND longitude BETWEEN -180 AND 180
            THEN ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)::geography
        END
    ) STORED,
    content_hash         TEXT NOT NULL,
    raw_payload          JSONB NOT NULL,
    is_active            BOOLEAN NOT NULL DEFAULT true,
    source_created_at    TIMESTAMPTZ,
    source_updated_at    TIMESTAMPTZ,
    first_seen_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    removed_at           TIMESTAMPTZ,
    PRIMARY KEY (country_code, party_id, location_id)
);

CREATE INDEX idx_locations_city
    ON locations (city) WHERE is_active;
CREATE INDEX idx_locations_geog
    ON locations USING GIST (geog)
    WHERE is_active AND geog IS NOT NULL;

CREATE TABLE locations_history (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code      TEXT NOT NULL,
    party_id          TEXT NOT NULL,
    location_id       TEXT NOT NULL,
    change_type       TEXT NOT NULL CHECK (change_type IN ('CREATED', 'UPDATED', 'REMOVED', 'RESTORED')),
    content_hash      TEXT,
    payload           JSONB,
    source_updated_at TIMESTAMPTZ,
    observed_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_locations_history_key_time
    ON locations_history (country_code, party_id, location_id, observed_at DESC);
CREATE INDEX idx_locations_history_observed_at
    ON locations_history (observed_at DESC);
```

### 4. Latauspisteet (`evses` & `evses_history`)

```sql
CREATE TABLE evses (
    evse_id             TEXT PRIMARY KEY,
    country_code        TEXT NOT NULL,
    party_id            TEXT NOT NULL,
    location_id         TEXT NOT NULL,
    physical_reference  TEXT,
    floor_level         TEXT,
    max_power_kw        NUMERIC(8, 2),
    power_types         TEXT[] NOT NULL DEFAULT '{}',
    connector_standards TEXT[] NOT NULL DEFAULT '{}',
    capabilities        TEXT[] NOT NULL DEFAULT '{}',
    tariff_ids          TEXT[] NOT NULL DEFAULT '{}',
    connectors          JSONB NOT NULL DEFAULT '[]'::jsonb,
    content_hash        TEXT NOT NULL,
    raw_payload         JSONB NOT NULL,
    is_active           BOOLEAN NOT NULL DEFAULT true,
    source_created_at   TIMESTAMPTZ,
    source_updated_at   TIMESTAMPTZ,
    first_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    removed_at          TIMESTAMPTZ,
    FOREIGN KEY (country_code, party_id, location_id)
        REFERENCES locations (country_code, party_id, location_id)
);

CREATE INDEX idx_evses_location
    ON evses (country_code, party_id, location_id) WHERE is_active;
CREATE INDEX idx_evses_power_types
    ON evses USING GIN (power_types);
CREATE INDEX idx_evses_connector_standards
    ON evses USING GIN (connector_standards);
CREATE INDEX idx_evses_capabilities
    ON evses USING GIN (capabilities);
CREATE INDEX idx_evses_tariff_ids
    ON evses USING GIN (tariff_ids);

CREATE TABLE evses_history (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    evse_id           TEXT NOT NULL,
    country_code      TEXT NOT NULL,
    party_id          TEXT NOT NULL,
    location_id       TEXT NOT NULL,
    change_type       TEXT NOT NULL CHECK (change_type IN ('CREATED', 'UPDATED', 'REMOVED', 'RESTORED')),
    content_hash      TEXT,
    payload           JSONB,
    source_updated_at TIMESTAMPTZ,
    observed_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_evses_history_evse_time
    ON evses_history (evse_id, observed_at DESC);
CREATE INDEX idx_evses_history_observed_at
    ON evses_history (observed_at DESC);
```

### 5. Hinnastot (`tariffs` & `tariffs_history`)

```sql
CREATE TABLE tariffs (
    country_code      TEXT NOT NULL,
    party_id          TEXT NOT NULL,
    tariff_id         TEXT NOT NULL,
    currency          TEXT,
    tariff_type       TEXT,
    tax_included      TEXT,
    start_at          TIMESTAMPTZ,
    end_at            TIMESTAMPTZ,
    elements          JSONB NOT NULL DEFAULT '[]'::jsonb,
    content_hash      TEXT NOT NULL,
    raw_payload       JSONB NOT NULL,
    is_active         BOOLEAN NOT NULL DEFAULT true,
    source_updated_at TIMESTAMPTZ,
    first_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    removed_at        TIMESTAMPTZ,
    PRIMARY KEY (country_code, party_id, tariff_id)
);

CREATE TABLE tariffs_history (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code      TEXT NOT NULL,
    party_id          TEXT NOT NULL,
    tariff_id         TEXT NOT NULL,
    change_type       TEXT NOT NULL CHECK (change_type IN ('CREATED', 'UPDATED', 'REMOVED', 'RESTORED')),
    content_hash      TEXT,
    payload           JSONB,
    source_updated_at TIMESTAMPTZ,
    observed_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_tariffs_history_key_time
    ON tariffs_history (country_code, party_id, tariff_id, observed_at DESC);
CREATE INDEX idx_tariffs_history_observed_at
    ON tariffs_history (observed_at DESC);
```

### 6. Saatavuustiedot (`evse_current_status` & `evse_status_history`)

```sql
CREATE TABLE evse_current_status (
    evse_id         TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    status_at       TIMESTAMPTZ NOT NULL,
    api_modified_at TIMESTAMPTZ,
    source          TEXT NOT NULL CHECK (source IN ('REST', 'MQTT')),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_evse_current_status_status
    ON evse_current_status (status);

CREATE TABLE evse_status_history (
    id              BIGINT GENERATED ALWAYS AS IDENTITY,
    evse_id         TEXT NOT NULL,
    previous_status TEXT,
    status          TEXT NOT NULL,
    status_at       TIMESTAMPTZ NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('REST', 'MQTT')),
    observed_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (id, status_at)
) PARTITION BY RANGE (status_at);

CREATE INDEX idx_evse_status_history_evse_time
    ON evse_status_history (evse_id, status_at DESC);
CREATE INDEX idx_evse_status_history_status_at
    ON evse_status_history USING BRIN (status_at);
```

#### Kuukausiosioiden hallinta (`evse_status_history`)

Sovellus varmistaa käynnistyksessä ja kerran vuorokaudessa, että kuluvan sekä vähintään kahden seuraavan kuukauden osiot ovat olemassa (sekä varaosio poikkeaville aikaleimoille):

```sql
CREATE TABLE IF NOT EXISTS evse_status_history_2026_11
    PARTITION OF evse_status_history
    FOR VALUES FROM ('2026-11-01 00:00:00+00') TO ('2026-12-01 00:00:00+00');

CREATE TABLE IF NOT EXISTS evse_status_history_default
    PARTITION OF evse_status_history DEFAULT;
```

> **Huom:** Jos käytetään `DEFAULT`-osiota, uudet kuukausiosiot kannattaa luoda hyvissä ajoin etukäteen ennen kuukauden vaihtumista, koska PostgreSQL tarkistaa osiota luotaessa ettei `DEFAULT`-osio sisällä uuden aikavälin rivejä.

---

## Päivitys- ja muutoslogiikka

### 1. Saatavuuden tilanmuutos (REST ja MQTT)

Tilan päivitys ja lokitus voidaan tehdä yhdessä transaktiossa seuraavalla periaatteella:

1. Haetaan nykytila rivin lukituksella (`SELECT status, status_at FROM evse_current_status WHERE evse_id = :evse_id FOR UPDATE`).
2. **Jos riviä ei ole:**
   - `INSERT INTO evse_current_status ...`
   - `INSERT INTO evse_status_history (evse_id, previous_status, status, status_at, source) VALUES (:evse_id, NULL, :new_status, :new_status_at, :source)`
3. **Jos rivi löytyy:**
   - Jos `:new_status_at < old_status_at` → **ohitetaan** (vanhentunut viesti tai hidas REST-tilannekuva).
   - Jos `:new_status_at = old_status_at` ja `:new_status = old_status` → **ohitetaan** (duplikaatti).
   - Muuten päivitetään `evse_current_status` (`status`, `status_at`, `api_modified_at`, `source`, `updated_at = now()`).
   - Jos `:new_status IS DISTINCT FROM old_status`, lisätään rivi `evse_status_history`-tauluun arvolla `previous_status = old_status`.

> **Suorituskykyvinkki:** Suurissa REST-tilannekuvissa (`/locations/statuses/all`, ~22 000 EVSE:ä) yksittäisten `SELECT ... FOR UPDATE` -kyselyiden sijaan koko erä kannattaa ajaa yhdellä väliaikaisella taululla (`CREATE TEMP TABLE ... ON COMMIT DROP` + `COPY`) ja yhdellä `MERGE` / `INSERT ... ON CONFLICT DO UPDATE` -lauseella, mikä kestää PostgreSQL:ssä tyypillisesti alle sekunnin.

### 2. Perustietojen synkronointi ja muutoshistoria

Operaattoreille, sijainneille, EVSE-pisteille ja hinnoille käytetään yhtenäistä algoritmia per täysi synkronointikierros:

1. Lasketaan jokaiselle API-objektille deterministinen `content_hash` (SHA-256 kanonisesti järjestetystä JSON:sta; `locations`-objektista poistetaan sisäkkäinen `evses`-taulukko ennen laskentaa).
2. Kirjataan kierroksen aikaleima `sync_started_at = now()`.
3. Verrataan saapunutta joukkoa nykytauluun:
   - **Uusi avain:** `INSERT` nykytauluun (`is_active = true`) + `INSERT` `*_history`-tauluun (`change_type = 'CREATED'`).
   - **Olemassa oleva, `is_active = false`:** `UPDATE` nykytauluun (`is_active = true`, `removed_at = NULL`, `last_seen_at = sync_started_at`, uusi `content_hash`/`raw_payload`) + `INSERT` `*_history` (`change_type = 'RESTORED'`).
   - **Olemassa oleva, `is_active = true` ja `content_hash` muuttui:** `UPDATE` nykytauluun + `INSERT` `*_history` (`change_type = 'UPDATED'`).
   - **Olemassa oleva, `is_active = true` ja `content_hash` sama:** päivitetään vain `last_seen_at = sync_started_at` (ei historiakirjausta).
4. **Poistuneet kohteet** (vain jos koko täysi REST-haku onnistui virheettä):
   - Rivit, joilla `is_active = true` ja `last_seen_at < sync_started_at`, merkitään `is_active = false`, `removed_at = sync_started_at`, ja `*_history`-tauluun lisätään rivi arvolla `change_type = 'REMOVED'` (edellinen `content_hash` ja `payload = NULL`).

---

## Paikkatietokyselyt (säde- ja reittihaut)

Koska `locations.geog` on generoitu `GEOGRAPHY(Point, 4326)` -sarake `GIST`-indeksillä ja liitokset `locations → evses → evse_current_status` osuvat suoraan indekseihin ja `evse_id`-pääavaimeen, sekä säde- että reittihaut toimivat tehokkaasti:

### 1. Sädehaku: lähimmät vapaat CCS-pikalaturit (5 km säteellä, >= 150 kW)

```sql
SELECT
    l.name,
    l.street,
    l.city,
    ST_Distance(l.geog, ST_SetSRID(ST_MakePoint(:lon, :lat), 4326)::geography) AS distance_m,
    e.evse_id,
    e.max_power_kw,
    s.status
FROM locations l
JOIN evses e
  ON e.country_code = l.country_code
 AND e.party_id     = l.party_id
 AND e.location_id  = l.location_id
 AND e.is_active
JOIN evse_current_status s
  ON s.evse_id = e.evse_id
WHERE l.is_active
  AND l.geog IS NOT NULL
  AND ST_DWithin(l.geog, ST_SetSRID(ST_MakePoint(:lon, :lat), 4326)::geography, 5000)
  AND e.max_power_kw >= 150
  AND 'IEC_62196_T2_COMBO' = ANY(e.connector_standards)
  AND s.status = 'AVAILABLE'
ORDER BY distance_m;
```

### 2. Reittihaku: latausasemat reittikäytävän varrella (1 km etäisyydellä reittiviivasta)

Reitti annetaan `LINESTRING`-geometriana (esim. reitityspalvelun palauttama GeoJSON WGS84-koordinaateissa). `ST_DWithin` suodattaa asemat `GIST`-indeksillä ja `ST_LineLocatePoint` järjestää ne etenemissuuntaan reitin alusta loppuun (`0.0` → `1.0`):

```sql
WITH route AS (
    SELECT ST_SetSRID(ST_GeomFromGeoJSON(:route_geojson), 4326) AS geom
)
SELECT
    l.country_code,
    l.party_id,
    l.location_id,
    l.name,
    ST_Distance(l.geog, r.geom::geography) AS detour_m,
    ST_LineLocatePoint(r.geom, l.geog::geometry) AS route_progress,
    COUNT(*) FILTER (WHERE s.status = 'AVAILABLE') AS available_evses,
    MAX(e.max_power_kw) AS max_power_kw
FROM route r
JOIN locations l
  ON l.is_active
 AND l.geog IS NOT NULL
 AND ST_DWithin(l.geog, r.geom::geography, 1000)
JOIN evses e
  ON e.country_code = l.country_code
 AND e.party_id     = l.party_id
 AND e.location_id  = l.location_id
 AND e.is_active
LEFT JOIN evse_current_status s
  ON s.evse_id = e.evse_id
GROUP BY l.country_code, l.party_id, l.location_id, l.name, l.geog, r.geom
ORDER BY route_progress;
```

---

## Jatkokehitysmahdollisuudet (valinnaiset)

- **Lataustapahtumien aggregointi:** `evse_status_history`-taulun `previous_status` + `status` + `status_at` -kenttien avulla voidaan rakentaa suoraan näkymä tai materialisoitu näkymä käyttöasteille ja lataussessioiden kestoille (`CHARGING` → `AVAILABLE`).
- **Ehdolliset HTTP-haut (`ETag`):** `/locations/all`, `/tariffs/all` ja `/locations/statuses/all` tarjoillaan S3/CloudFrontista `ETag`- ja `Last-Modified`-otsikoilla, joten `If-None-Match` voi haluttaessa välttää turhan latauksen ja jäsentämisen muuttumattomalle aineistolle.
