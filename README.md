# RhythmiQ

RhythmiQ is a web app for venue song requests. Guests can search and request songs without an account, while venue staff manage requests and the queue.

## Live demo

The live demo can be accessed on [Railway](https://f26-team-blue-production.up.railway.app/)

## Run locally

1. Install and start Docker Desktop.
2. Copy `.env.example` to `.env` and fill in `SECRET_KEY`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD`. For Docker Compose, keep PostgreSQL port `5432`. Optionally set `WEB_PORT`, which defaults to `8000`, and `PUBLIC_BASE_URL` for venue QR codes.
3. Start the app:

   ```powershell
   docker compose up --build
   ```

4. Open `http://localhost:8000`, or use the port set in `WEB_PORT`.

The web service collects static files, applies database migrations, and warms the preview analyzer when it starts. If `DJANGO_SUPERUSER_USERNAME` and `DJANGO_SUPERUSER_PASSWORD` are set, it also creates that admin account the first time. The web image is about 1.2 GB. Back up an existing database before starting an upgraded version. See [database upgrades](docs/database-upgrades.md) for details.

## Documentation

- [Database upgrades](docs/database-upgrades.md): backups, migrations, and legacy data.
- [Venue QR codes](docs/venue-qr-codes.md): public address configuration and phone testing.
- [Backend workflow](docs/backend-workflow.md): venue settings, Vibe Engine, queue, and tests.

Song search uses the iTunes Search API by default. The Vibe Engine can measure tempo and energy from those previews, and the venue player plays 30-second previews of approved songs in queue order. See the [backend workflow](docs/backend-workflow.md) for search providers and playback limits. Stripe payments run in test mode only.

## Team

- jametel - Andrew Behre - abehr003@odu.edu
- alannaiveyyy - Alanna Ivey - aivey004@odu.edu
- spencerhall11 - Spencer Hall - shall053@odu.edu
- hayeslucas1 - Lucas Hayes - Lhaye005@odu.edu
- beggl001 - Bea Eggleston - beggl001@odu.edu
- grmstudent - Gaby Macatangay - gmaca001@odu.edu
- notsosmartt-cmd - Dominick Rodriguez - drodr026@odu.edu
