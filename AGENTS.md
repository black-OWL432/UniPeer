# UniPeer

Peer tutoring and academic support platform.

## Tech Stack

- **Frontend (`frontend/`)**: React, TypeScript, Vite, Material UI (MUI), React Router. Managed with **`npm`** (`package.json` + `package-lock.json` — use `npm`, not `pnpm`). Production image serves the Vite bundle with Nginx and proxies `/api/` to `api:8000`.
- **Backend (`backend/`)**: Python 3.13, Django, Django REST Framework (DRF), `psycopg`, `django-cors-headers`, Gunicorn. Managed with **`uv`** (`pyproject.toml` + `uv.lock` — use `uv add`, not `uv pip` or `requirements.txt`).
- **Database (`db/`)**: PostgreSQL 19 (`postgres:19`) with `btree_gist` enabled via `db/init/01-extensions.sql`.
- **Containers & CI**: `frontend/Dockerfile` (`unipeer-web`), `backend/Dockerfile` (`unipeer-api`), `docker-compose.yml` (GHCR: `ghcr.io/black-owl432/unipeer-web` & `ghcr.io/black-owl432/unipeer-api`), and `.github/workflows/docker.yml`.

## Git & PR Workflow

`master` has branch protection rules — **do not commit or push directly to `master`**.

1. **Sync before starting work**:
   ```bash
   git fetch origin
   git switch master
   git pull origin master
   ```
2. **Create a new branch** with standard `<type>/<short-description>` naming (e.g. `feat/new-home-page`, `fix/mobile-ui`, `chore/update-deps`, `docs/setup`):
   ```bash
   git switch -C feat/new-home-page
   ```
3. **Push and open a Pull Request** targeting `master`:
   ```bash
   git push -u origin <branch-name>
   ```
4. **If GitHub CLI (`gh`) is available**, create the PR for the user and watch GitHub Actions to confirm the build succeeds:
   ```bash
   gh pr create --base master --title "<title>" --body "<summary>"
   gh pr checks --watch
   ```

> **CI behavior**: Pull requests and non-`master` branch pushes run build-only checks (no GHCR push). Pushes to `master` push `master` and `<short-sha>` tags; git tags push `<tag-name>` and `latest` tags.

## Development & Deployment

### Local Development

- **Database**:
  ```bash
  docker compose up -d db
  ```
- **Backend (`backend/`)**:
  ```bash
  cd backend
  uv sync
  uv run python manage.py migrate
  uv run python manage.py runserver
  ```
  Add dependencies with `uv add <package>`.
- **Frontend (`frontend/`)**:
  ```bash
  cd frontend
  npm install
  npm run dev
  ```
  Verify production build with `npm run build`.

### Docker / Deployment

1. Copy `.env.example` to `.env` and configure environment variables first (`DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, etc.):
   ```bash
   cp .env.example .env
   ```
2. Build locally or pull prebuilt images from GHCR and start the stack:
   ```bash
   # Build locally
   docker compose build && docker compose up -d

   # Or pull from GHCR
   docker compose pull && docker compose up -d
   ```
