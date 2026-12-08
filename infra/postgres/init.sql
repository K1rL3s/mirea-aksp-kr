\getenv auth_password POSTGRES_AUTH_PASSWORD
\getenv fleet_password POSTGRES_FLEET_PASSWORD
\getenv rental_password POSTGRES_RENTAL_PASSWORD
\getenv analytics_password POSTGRES_ANALYTICS_PASSWORD
\getenv grafana_password POSTGRES_GRAFANA_PASSWORD

CREATE ROLE auth LOGIN PASSWORD :'auth_password';
CREATE ROLE fleet LOGIN PASSWORD :'fleet_password';
CREATE ROLE rental LOGIN PASSWORD :'rental_password';
CREATE ROLE analytics LOGIN PASSWORD :'analytics_password';
CREATE ROLE grafana LOGIN PASSWORD :'grafana_password';

CREATE DATABASE auth OWNER auth;
CREATE DATABASE fleet OWNER fleet;
CREATE DATABASE rental OWNER rental;
CREATE DATABASE analytics OWNER analytics;

REVOKE ALL ON DATABASE auth, fleet, rental, analytics,
    postgres, template1, template_postgis FROM PUBLIC;
GRANT CONNECT ON DATABASE analytics TO grafana;

\connect fleet
CREATE EXTENSION postgis;
