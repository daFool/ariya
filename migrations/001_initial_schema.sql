-- Initial PostgreSQL + PostGIS schema for Fintraffic Digitraffic AFIR collector.
-- Matches docs/relations.md.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 1. CPO Operators
CREATE TABLE IF NOT EXISTS operators (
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

CREATE TABLE IF NOT EXISTS operators_history (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    country_code TEXT NOT NULL,
    party_id     TEXT NOT NULL,
    change_type  TEXT NOT NULL CHECK (change_type IN ('CREATED', 'UPDATED', 'REMOVED', 'RESTORED')),
    content_hash TEXT,
    payload      JSONB,
    observed_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_operators_history_key_time
    ON operators_history (country_code, party_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_operators_history_observed_at
    ON operators_history (observed_at DESC);

-- 2. Charging Point Locations
CREATE TABLE IF NOT EXISTS locations (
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

CREATE INDEX IF NOT EXISTS idx_locations_city
    ON locations (city) WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_locations_geog
    ON locations USING GIST (geog)
    WHERE is_active AND geog IS NOT NULL;

CREATE TABLE IF NOT EXISTS locations_history (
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

CREATE INDEX IF NOT EXISTS idx_locations_history_key_time
    ON locations_history (country_code, party_id, location_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_locations_history_observed_at
    ON locations_history (observed_at DESC);

-- 3. EVSEs (Charging Points)
CREATE TABLE IF NOT EXISTS evses (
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

CREATE INDEX IF NOT EXISTS idx_evses_location
    ON evses (country_code, party_id, location_id) WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_evses_power_types
    ON evses USING GIN (power_types);
CREATE INDEX IF NOT EXISTS idx_evses_connector_standards
    ON evses USING GIN (connector_standards);
CREATE INDEX IF NOT EXISTS idx_evses_capabilities
    ON evses USING GIN (capabilities);
CREATE INDEX IF NOT EXISTS idx_evses_tariff_ids
    ON evses USING GIN (tariff_ids);

CREATE TABLE IF NOT EXISTS evses_history (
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

CREATE INDEX IF NOT EXISTS idx_evses_history_evse_time
    ON evses_history (evse_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_evses_history_observed_at
    ON evses_history (observed_at DESC);

-- 4. Tariffs
CREATE TABLE IF NOT EXISTS tariffs (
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

CREATE TABLE IF NOT EXISTS tariffs_history (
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

CREATE INDEX IF NOT EXISTS idx_tariffs_history_key_time
    ON tariffs_history (country_code, party_id, tariff_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_tariffs_history_observed_at
    ON tariffs_history (observed_at DESC);

-- 5. EVSE Availability Status (current + monthly partitioned history)
CREATE TABLE IF NOT EXISTS evse_current_status (
    evse_id         TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    status_at       TIMESTAMPTZ NOT NULL,
    api_modified_at TIMESTAMPTZ,
    source          TEXT NOT NULL CHECK (source IN ('REST', 'MQTT')),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_evse_current_status_status
    ON evse_current_status (status);

CREATE TABLE IF NOT EXISTS evse_status_history (
    id              BIGINT GENERATED ALWAYS AS IDENTITY,
    evse_id         TEXT NOT NULL,
    previous_status TEXT,
    status          TEXT NOT NULL,
    status_at       TIMESTAMPTZ NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('REST', 'MQTT')),
    observed_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (id, status_at)
) PARTITION BY RANGE (status_at);

CREATE INDEX IF NOT EXISTS idx_evse_status_history_evse_time
    ON evse_status_history (evse_id, status_at DESC);
CREATE INDEX IF NOT EXISTS idx_evse_status_history_status_at
    ON evse_status_history USING BRIN (status_at);
