# Bus Checker

Bus Checker tracks the reliability of Auckland buses, trains and ferries. Airflow collects Auckland Transport's realtime feeds every five minutes. dbt validates the data, and Streamlit shows it across 12 pages.

```mermaid
flowchart LR
  AT[AT realtime API<br/>trip updates · vehicles · alerts] -->|every 5 min| C[collect]
  G[AT GTFS static] -->|daily, if changed| R[gtfs]
  C --> RAW[(raw + ops<br/>DuckDB or PostgreSQL)]
  C --> ARC[[gzip archive<br/>replayable]]
  R --> RAW
  RAW --> DBT[dbt build<br/>staging → core → marts<br/>+ data tests]
  DBT --> M[(marts<br/>dashboard contract)]
  M -->|DuckDB| S[[snapshot file]]
  S --> D[Streamlit dashboard]
  M -->|PostgreSQL| D
  M -->|sync-remote| SB[(Supabase)] --> SC[Streamlit Cloud]
```

## Run locally with Docker

Install Docker with Linux containers and get an [Auckland Transport API key](https://dev-portal.at.govt.nz/).

```powershell
Copy-Item .env.example .env
# Set AT_SUB_KEY in .env
docker compose up -d --build
```

| Service | Address or setting |
| --- | --- |
| Dashboard | http://127.0.0.1:8501 |
| Airflow | http://127.0.0.1:8080 · user `admin` · password `admin` |
| Warehouse | PostgreSQL by default. Set `BUS_BACKEND=duckdb` in `.env` to use DuckDB. |

Use `LOCAL_AIRFLOW_ADMIN_PASSWORD` in `.env` to override the local UI password. For an existing stack, run `docker compose up -d --build --force-recreate`. This keeps the database volumes. The local ports bind to loopback.

`bus_realtime` starts enabled. Its first run loads the GTFS timetable. Airflow also runs daily maintenance and schedules remote publication when `BUS_PUBLISH_URL` is set.

## Run without Docker

These commands use PowerShell. Configure `.env` as above. Native runs default to DuckDB under `data/`.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m bus_checker run-once
.\.venv\Scripts\python.exe -m streamlit run streamlit_app.py
```

Use `python -m bus_checker --help` for individual tasks such as `replay`, `build` and `status`. See [`.env.example`](.env.example) for settings and [`Makefile`](Makefile) for shortcuts.

## Read the dashboard

- On time means −60 to +300 seconds inclusive. The rate uses observed stop events. Reports more than 60 seconds ahead of the feed are treated as predictions.
- A trip is tracked once at least one stop is observed. It counts as cancelled when its latest report says cancelled and it has no observed stops.
- Service delivery uses the saved GTFS timetable for each available date. Pipeline health measures successful five-minute API slots. A collection gap leaves some trips unobserved.

See **Methodology** in the dashboard for definitions and data limitations.

## Publish online

1. Run [`deploy/supabase/setup.sql`](deploy/supabase/setup.sql) in Supabase with your own database passwords.
2. Set `BUS_PUBLISH_URL` to the publisher's session-pooler URL in `.env` and recreate the stack. The default publish interval is 15 minutes. Older partitions are updated when their content changes. The hosted size cap keeps the newest dates and leaves local history intact.
3. Deploy `streamlit_app.py` to Streamlit Community Cloud with the read-only connection in [`deploy/streamlit-cloud/secrets.toml.example`](deploy/streamlit-cloud/secrets.toml.example).

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Set `BUS_TEST_POSTGRES_URL` to include PostgreSQL integration tests. Run `bash tests/stack/run_stack.sh` for the Docker fixture stack. GitHub Actions tests both backends.

Data from [Auckland Transport](https://dev-portal.at.govt.nz/) under CC BY 4.0. Map tiles © OpenStreetMap contributors and CARTO.
