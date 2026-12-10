-- Read-only PostgreSQL user for the Ariya Flask web application (ariya-web).
-- Run as a PostgreSQL superuser / database owner.

CREATE USER ariya_web_ro WITH PASSWORD '<change_me>';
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
