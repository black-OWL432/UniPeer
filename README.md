# UniPeer

Peer tutoring and academic support platform.

## Prerequisites

- Node.js & npm (frontend)
- [uv](https://docs.astral.sh/uv/) (backend)
- Docker & Docker Compose

## Local Development

### Database

```bash
docker compose up -d db
```

### Backend (`backend/`)

```bash
cd backend
uv sync
uv run python manage.py migrate
uv run python manage.py runserver
```

Add Python dependencies with `uv add <package>`.

### Frontend (`frontend/`)

```bash
cd frontend
npm install
npm run dev
```

## Docker / Deployment

1. Copy `.env.example` to `.env` and set up your environment variables (e.g., `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`):

```bash
cp .env.example .env
```

2. Build locally or pull images from GHCR and start the services:

```bash
# Build locally
docker compose build
docker compose up -d

# Or pull images from GHCR
docker compose pull
docker compose up -d
```
