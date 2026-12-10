# Web-sovellus (Frontend-arkkitehtuuri)

## Tavoite

Web-sovellus vastaa backendin keräämän PostgreSQL + PostGIS -datan (ks. [relations.md](relations.md)) perusteella kysymykseen:

> *"Mikä on selaimen ilmoittaman sijainnin ympärillä alle 20 km säteellä olevista vapaista suurteholatausasemista halvin (ja tasatilanteessa lähin) annetulla latausmäärällä ja -kestolla?"*

Käyttäjälle näytetään edullisin asema sekä haluttaessa järjestetty lista parhaista vaihtoehdoista (hinta + etäisyys + vapaat pisteet).

### Käyttäjän syötteet ja oletukset

1. **Sijainti:** Haetaan selaimen `Geolocation API`:lla (käyttäjän luvalla).
2. **Oletusasetukset:** Käyttäjältä kysytään aluksi latauksen oletusmäärä (esim. `63 kWh`) ja oletettu kesto (esim. `1 h`). Asetukset tallennetaan selaimen `localStorage`-muistiin, jotta ne säilyvät istuntojen yli ja ovat muokattavissa milloin tahansa.
3. **Suodatuskriteerit (oletukset, säädettävissä tarpeen mukaan):**
   - **Säde:** `<= 20 km` (linnuntietä WGS84-ellipsoidilla, PostGIS `ST_DWithin`).
   - **Liitinstandardi:** CCS (`'IEC_62196_T2_COMBO' = ANY(evses.connector_standards)`).
   - **Suurteholataus:** `evses.max_power_kw >= 80` (tai säädettävä kynnysarvo, esim. `100 kW` / `150 kW`).
   - **Saatavuus:** Reaaliaikainen tila `evse_current_status.status = 'AVAILABLE'`.
   - **Aktiivisuus:** `locations.is_active = true`, `evses.is_active = true` ja `tariffs.is_active = true`.
4. **Kartta:** Näytetään käyttäjän sijainti sekä löytyneet latausasemat kartalla maksuttomalla ja rekisteröitymisvapaalla vektorikartalla (**MapLibre GL JS + OpenFreeMap** OpenStreetMap-datalla, ilman `tile.openstreetmap.org`-tiilirajoituksia).

---

## Miten kysymykseen vastataan backendin datalla?

### 1. Paikkatieto- ja saatavuushaku

Koska saatavuustila (`evse_current_status`) päivittyy reaaliaikaisesti MQTT:n kautta ja tariffien laskenta vaatii täydet `tariffs.elements` (`restrictions` + `priceComponents`) -tiedot, sovellus tekee haun suoraan perustietotauluista yhdistelmäavaimia käyttäen:

- `locations` (`ST_DWithin(l.geog, ..., 20000)` hyödyntää `idx_locations_geog` GIST-indeksiä)
- `JOIN evses` avaimella `(country_code, party_id, location_id)`
- `JOIN evse_current_status` avaimella `(evse_id)` (`status = 'AVAILABLE'`)
- `JOIN operators` avaimella `(country_code, party_id)`
- `JOIN tariffs` avaimella `(country_code, party_id)` ja `t.tariff_id = ANY(e.tariff_ids)`

> **Huomio `vmEvses_tariffs_ariya`-näkymästä:** Nykyinen materialisoitu näkymä (`sql/vmEvsePricesAriya.sql`) on tehty analyysikyselyihin eikä sisällä `evse_id`-saraketta, koordinaatteja (`geog`), saatavuustilaa eikä tariffien `restrictions`-ehtoja. Lisäksi materialisoitu näkymä ei päivity automaattisesti reaaliaikaisen tiladatan mukana. Web-sovelluksessa suora indeksoitu kysely on siksi suositeltavampi.

### 2. OCPI-tariffien tulkinta ja hinnan laskenta

Hinnanlaskenta tehdään Pythonissa kunkin latauspisteen (`evse_id`) tariffien (`tariffs.elements` JSONB) perusteella kyselyhetken paikallisessa ajassa (`Europe/Helsinki`).

**Keskeiset OCPI 2.2.1 -säännöt:**
- **`ENERGY`:** `price` on €/kWh, `stepSize` on wattitunteina (Wh).
- **`TIME` ja `PARKING_TIME`:** `price` on **€/tunti** (ei €/min), ja `stepSize` on **sekunteina** (esim. `60` = veloitetaan alkavilta minuuteilta, `1` = sekunnin tarkkuudella).
  - `TIME` koskee aktiivista latausaikaa, `PARKING_TIME` latauksen päättymisen jälkeistä pysäköintiaikaa. Niitä ei lasketa päällekkäin samalta ajanjaksolta — arviossa annettu oletuskesto tulkitaan ensisijaisesti aktiiviseksi latausajaksi (`TIME`).
- **`FLAT`:** Kertaluonteinen aloitusmaksu per latauskerta (€).
- **ALV (`vat` ja `tax_included`):** Vertailu ja näyttö käyttäjälle tehdään aina **verollisina hintoina (sis. ALV)**. Jos `tariffs.tax_included = 'NO'` (tai `NULL` ja komponentissa on `vat`), kerrotaan komponentin hinta kertoimella `1 + vat / 100` (Suomessa tyypillisesti `1,255`). Jos `tax_included = 'YES'`, hinta sisältää jo arvonlisäveron.
- **Rajoitukset (`restrictions`):**
  - `minDuration` / `maxDuration` ovat sekunteja latauksen alusta.
  - `startTime` / `endTime` (ja mahdollinen `dayOfWeek`) arvioidaan Suomen paikallisessa ajassa (`Europe/Helsinki`). Jos oletettu lataus ylittää aikavyöhykkeen hintarajan (esim. klo 20:00), arvio joko jaetaan aikajaksojen suhteessa tai käytetään yksinkertaistettuna aloitushetken tariffia (valittu tapa dokumentoidaan käyttöliittymässä).
- **Useampi tariffi samalla EVSE:llä:** Jos pisteellä on useampi `tariff_id`, ensisijaisesti valitaan kertamaksamiseen/yleiseen käyttöön sopiva tariffi (`AD_HOC_PAYMENT` tai `REGULAR`, ja voimassaoloaika `start_at <= now() <= end_at`). Jos pisteellä ei ole laskettavaa tariffia, se jätetään hintavertailun ulkopuolelle (tai näytetään erikseen ilman hintaa).

#### Esimerkki 1: Aikarajan ylitysmaksu

```sql
SELECT elements, tax_included FROM tariffs WHERE tariff_id = 'tariff-station-CS7SbZ62rVq';
```

Palauttaa `elements`-kentässä:

```json
[
  {
    "restrictions": { "maxDuration": 2700 },
    "priceComponents": [
      { "vat": 25.5, "type": "ENERGY", "price": 0.3107, "stepSize": 1 }
    ]
  },
  {
    "restrictions": { "minDuration": 2700 },
    "priceComponents": [
      { "vat": 25.5, "type": "ENERGY", "price": 0.3107, "stepSize": 1 },
      { "vat": 25.5, "type": "TIME", "price": 9.5617, "stepSize": 60 },
      { "vat": 25.5, "type": "PARKING_TIME", "price": 9.5617, "stepSize": 60 }
    ]
  }
]
```

**Tulkinta (63 kWh, kesto 1 h = 3600 s):**
- Ensimmäiset `2700 s` (45 min): veloitetaan vain energia `0,3107 €/kWh` (alv 0 %) → `0,39 €/kWh` (sis. alv 25,5 %).
- `2700 s` ylittävältä osalta (`3600 - 2700 = 900 s = 15 min = 0,25 h`): energian lisäksi veloitetaan aikamaksua `9,5617 €/h` (alv 0 %) → `12,00 €/h` (sis. alv 25,5 %, eli `0,20 €/min`), pyöristettynä ylöspäin alkaviin 60 sekunnin (`stepSize: 60`) jaksoihin.
- **Laskelma:**
  - Energia (alv 0 %): `63 kWh × 0,3107 €/kWh = 19,57 €` → sis. alv 25,5 %: `24,57 €`
  - Yliaika (alv 0 %): `0,25 h × 9,5617 €/h = 2,39 €` → sis. alv 25,5 %: `3,00 €`
  - **Yhteensä:** `21,96 €` (alv 0 %) = **27,57 € (sis. alv 25,5 %)**

#### Esimerkki 2: Päivä- ja yötariffi + aikaraja

```json
[
  {
    "restrictions": { "startTime": "07:00", "endTime": "20:00" },
    "priceComponents": [
      { "vat": 25.5, "type": "ENERGY", "price": 0.2789, "stepSize": 1 }
    ]
  },
  {
    "restrictions": { "startTime": "20:00", "endTime": "07:00" },
    "priceComponents": [
      { "vat": 25.5, "type": "ENERGY", "price": 0.239, "stepSize": 1 }
    ]
  },
  {
    "restrictions": { "minDuration": 5400 },
    "priceComponents": [
      { "vat": 25.5, "type": "TIME", "price": 9.5618, "stepSize": 1 },
      { "vat": 25.5, "type": "PARKING_TIME", "price": 9.5618, "stepSize": 1 }
    ]
  }
]
```

**Tulkinta (63 kWh, kesto 1 h = 3600 s):**
- Klo `07:00–20:00` (päivä): energia `0,2789 €/kWh` (alv 0 %) → `0,35 €/kWh` (sis. alv 25,5 %).
- Klo `20:00–07:00` (yö): energia `0,239 €/kWh` (alv 0 %) → `0,30 €/kWh` (sis. alv 25,5 %).
- Yli `5400 s` (90 min) ylittävältä ajalta veloitetaan lisäksi `9,5618 €/h` (alv 0 %) → `12,00 €/h` (sis. alv 25,5 %) sekunnin (`stepSize: 1`) tarkkuudella.
- **Laskelma 1 tunnin lataukselle (3600 s <= 5400 s, ei aikamaksua):**
  - Päivällä: `63 kWh × 0,2789 € = 17,57 €` (alv 0 %) = **22,05 € (sis. alv 25,5 %)**
  - Yöllä: `63 kWh × 0,239 € = 15,06 €` (alv 0 %) = **18,90 € (sis. alv 25,5 %)**

---

## Arkkitehtuuri

```mermaid
flowchart LR
    Browser["Selain (HTML/JS + MapLibre/OpenFreeMap + localStorage)"]
    Proxy["Käänteisproxy / TLS (HTTPS)"]
    Web["Python Flask -kontti (Basic Auth + hinnanlaskenta)"]
    DB[("PostgreSQL + PostGIS (read-only tunnus)")]

    Browser -->|"HTTPS + Basic Auth + sijainti/parametrit"| Proxy
    Proxy -->|"HTTP"| Web
    Web -->|"SQL + PostGIS ST_DWithin"| DB
```

### Toteutusperiaatteet

- **Kontti:** Oma OCI/Podman-kontti (`Python + Flask` + tuotantopalvelin, esim. `gunicorn`), erillään AFIR-datankeräyskontista.
- **Tietokantayhteys:** Lukee samaa PostgreSQL + PostGIS -kantaa **read-only**-tietokantatunnuksella (`SELECT`-oikeudet vain tarvittaviin tauluihin).
- **Tunnistautuminen ja HTTPS:** Aluksi HTTP Basic Auth (käyttäjätunnus ja salasana ympäristömuuttujista). Koska sekä selaimen `Geolocation API` että Basic Auth edellyttävät salattua yhteyttä, sovelluksen edessä ajetaan **HTTPS** (esim. Caddy/Nginx-käänteisproxy; paikallisessa kehityksessä `localhost` sallii Geolocationin ilman TLS:ää).
- **Rajapinta:**
  - `GET /`: Käyttöliittymä (asetuslomake + tuloskortit + Leaflet-kartta).
  - `GET /api/chargers?lat=...&lon=...&kwh=63&duration_min=60&radius_km=20&min_kw=100`: Palauttaa JSON-listan ehdot täyttävistä vapaista latausasemista laskettuine kokonaishintoineen, lajiteltuna hinnan (ja tasatilanteessa etäisyyden) mukaan.
  - `GET /health`: Kontin tilatarkistus (tietokantayhteys).
