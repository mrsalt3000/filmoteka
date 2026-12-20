# Filmoteka

Домашний видео хостинг над локальным киноархивом.

Хранит, каталогизирует и воспроизводит локальную медиатеку через браузер.
Поддерживает детские профили, семейное видео, персональные рекомендации,
offline-режим и фоновые операции (импорт, обогащение метаданных, backup).

## Stack

- **Backend:** Python 3.11+ / FastAPI / SQLAlchemy 2.0 / Alembic
- **Database:** PostgreSQL 16
- **Queue:** Redis 7
- **Proxy:** Caddy 2 (автоматические HTTPS, единая точка входа)
- **Deployment:** Docker Compose
- **Frontend:** vanilla JS SPA (без фреймворка)

## Quick start

```bash
# 1. Клонировать репозиторий
git clone https://github.com/mrsalt3000/filmoteka.git
cd filmoteka

# 2. Настроить окружение
cp .env.example .env
# Отредактировать .env — см. раздел "Configuration"

# 3. Запустить стек
docker compose up --build
```

После запуска:
- **Frontend:** http://localhost (Caddy, порт 80)
- **API:** http://localhost:8000 (прямой доступ)
- **Admin:** логин `mrsalt3000` / `dev` (только dev; в production dev-сид отключён)

## Production (внешний сервер)

Production-стек описан в `docker-compose.prod.yml`: наружу публикует только
Caddy (80/443, автоматический HTTPS), API/PostgreSQL/Redis живут во внутренних
сетях, секреты монтируются файлами, контейнеры non-root/read-only с лимитами.
В production обязательны `ENVIRONMENT=production`, `ALLOWED_HOSTS`,
`SECRET_KEY` из файла, надёжные пароли БД/Redis; серверные сессии хранятся в
БД, cookie HttpOnly + CSRF, вход сохраняется между визитами; публичная
регистрация закрыта, первый админ создаётся из `BOOTSTRAP_ADMIN_*`.

- План и матрица разрывов: `docs/production-readiness-plan.md`
- Развёртывание, обновления, инциденты и внешняя приёмка:
  `docs/production-runbook.md`
- Backup/restore: `scripts/prod-backup.sh`, `scripts/prod-restore.sh`,
  `docs/backup-restore.md`

## Configuration

### `.env`

| Переменная | Обязательная | Описание |
|---|---|---|
| `DATABASE_URL` | да | PostgreSQL connection string |
| `REDIS_URL` | да | Redis connection string |
| `SECRET_KEY` | да | Секретный ключ приложения (минимум 32 символа; в production — из `_FILE`) |
| `LIBRARY_ROOT` | да | Путь к папке с медиафайлами |
| `OMDB_API_KEY` | нет | API-ключ OMDB для постеров (http://omdbapi.com) |
| `BACKUP_DIR` | нет | Директория для backup-файлов (по умолч. `/backups`) |
| `HTTP_PROXY` | нет | HTTP proxy для исходящих запросов |
| `HTTPS_PROXY` | нет | HTTPS proxy для исходящих запросов |

Пример:

```ini
DATABASE_URL=postgresql+psycopg://filmoteka:filmoteka@localhost:5432/filmoteka
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=your-32-char-random-secret-here
LIBRARY_ROOT=D:/Filmoteka
OMDB_API_KEY=your-omdb-key
```

### `specs/library.yaml`

Бизнес-правила библиотеки: расширения файлов для импорта, максимальный
размер файла, схема организации папок. Секреты в этот файл не класть.

## Usage

### Импорт библиотеки

После первого запуска библиотека пуста. Импорт запускается вручную:

```bash
# Через admin API (требуется admin-токен)
curl -X POST http://localhost:8000/admin/import/scan \
  -H "Authorization: Bearer <token>"
```

Импорт **только индексирует** файлы в `LIBRARY_ROOT` — ничего не копирует
и не перемещает. Каждый файл становится `MediaFile` внутри `MovieEdition → Film`.
Файлы группируются по названию и году.

Повторный запуск идемпотентен — дубли не создаются.

**Поддерживаемые расширения:** `.mp4`, `.mkv`, `.avi`, `.mov`, `.m4v`, `.ts`.

### Каталог

- `GET /films` — список фильмов с пагинацией, фильтрацией и поиском
- `GET /films/{id}` — карточка фильма (описание, жанры, актёры, версии, файлы)
- `GET /films?q=...` — полнотекстовый поиск по названию, описанию, жанрам,
  актёрам (PostgreSQL FTS, русский словарь, ранжирование по релевантности)
- `GET /films?genre=...&year_from=...&year_to=...` — фильтры
- `GET /films?resolution=...&codec=...&audio_codec=...` — технические фильтры
- `GET /films?has_subtitles=true&audio_lang=...&subtitle_lang=...` — языковые
- `GET /films?is_family_video=true` — семейное видео
- `GET /films?include_family=true` — показать семейное видео в общей выдаче
- `GET /series` — список сериалов с количеством эпизодов
- `GET /series/{id}` — детальная страница сериала (сезоны, эпизоды)
- `GET /series/{id}/episodes?season=N` — эпизоды конкретного сезона

### Просмотр

- `POST /media/{id}/watch/start` — начать просмотр, получить `watch_event_id`
- `PATCH /media/{id}/watch/{event_id}/progress` — сохранить прогресс (`{"position": 120.5}`)
- `GET /media/{id}/watch/state` — получить состояние (для resume)
- `GET /media/watch/history` — история просмотров

Плеер доступен во фронтенде по `#play/{mediaId}`.

Поддерживаемые форматы: MP4 (родной для браузеров), MKV (зависит от
браузера). Для несовместимых форматов используйте функцию
"Transcode audio" в admin UI.

### Рекомендации

- `GET /me/recommendations` — персональные рекомендации на основе истории
- `POST /me/recommendations/by-mood` — рекомендации по настроению
  (LLM + keyword fallback, `LLM_API_URL` в `.env`)
- `GET /admin/recommendations/download` — "что скачать" (админ)

Тумблеры (влияют на рекомендации и каталог):
- exclude-watched, include-external, filter-by-language, exclude-family

### Профили

- `POST /admin/users` — создать пользователя (admin/child)
- `PUT /me/incognito` — инкогнито (просмотры не сохраняются)
- `DELETE /me/watch/history` — очистить историю
- `POST /me/blacklist/{film_id}` — скрыть фильм из выдачи

Child-аккаунты: возрастная группа `age_group` (0_6, 7_12, 13_17),
фильтруется по `age_rating` на фильмах.

### Admin

Все admin-эндпоинты доступны только с ролью `admin`:
- `POST /admin/import/scan` — запустить импорт (фоновый job, 202)
- `POST /admin/import/reconcile` — очистка осиротевших MediaFile/edition/film
- `POST /admin/posters/fill-missing` — заполнить отсутствующие постеры
- `POST /admin/posters/refresh-all` — обновить все постеры (live progress table)
- `POST /admin/aliases/generate` — генерация алиасов через DeepSeek (live progress)
- `POST /admin/aliases/generate-all` — ре-генерация всех алиасов
- `POST /admin/enrich/deepseek` — обогащение метаданных DeepSeek (live progress)
- `POST /admin/enrich/deepseek/all` — переобогатить все фильмы
- `POST /admin/media/transcode-audio` — транскодирование AC3→AAC (live progress)
- `GET /admin/conflicts` — конфликты дедупликации
- `PATCH /admin/conflicts/{id}/resolve` — разрешить конфликт
- `POST /admin/media/reindex` — переиндексация путей
- `POST /admin/backup` — backup БД (pg_dump)
- `GET /admin/backups` — список backup-файлов
- `POST /admin/restore/{filename}` — восстановить из backup
- `GET /admin/jobs` / `GET /admin/jobs/{id}` — статусы фоновых задач
- `POST /admin/jobs/{id}/cancel` — отмена фоновой задачи
- `GET /admin/watch-stats` — статистика просмотров

### Health check

```bash
GET /health
# → {"status":"ok","database":{"status":"ok"},"external":{"status":"ok"},"version":"2.0.0"}
```

Публичный эндпоинт, не требует аутентификации.

### Frontend (SPA)

Одностраничное приложение на vanilla JS. Доступно по `http://localhost/`.

- `#list` — каталог фильмов (сетка)
- `#film/{id}` — карточка фильма
- `#play/{mediaId}` — плеер
- `#admin` — админ-панель (логин/logout, кнопки импорта, постеров, backup)
- Тёмная/светлая тема — переключение в навбаре
- Offline-баннер при недоступности API

## Project layout

```
src/filmoteka/          — backend source
  api/                  — HTTP route handlers
  domain/               — domain logic (catalog, importing, watching, access)
  infrastructure/       — db, config, logging, metadata providers
  tasks/                — background jobs
tests/
  unit/                 — unit tests (144)
  integration/          — integration tests (214+)
  e2e/                  — e2e tests (5)
docker/                 — Dockerfiles (api, worker), Caddyfile
specs/                  — business config (library.yaml)
migrations/             — Alembic migrations (18)
scripts/                — run-all-checks.sh, run-coverage.sh
docs/                   — project docs
```

## 🌐 LAN Access

Доступ к Filmoteka с других устройств в локальной сети (WiFi).

### Quick connect

```bash
# 1. Найти IP вашего Windows-компьютера
ipconfig
# Найдите строку "IPv4-адрес" — например 192.168.1.100

# 2. Открыть на другом устройстве (телефон, планшет, TV)
# → http://<ваш-IP>/
# Например: http://192.168.1.100/
```

Всё должно работать сразу — Docker пробрасывает порт 80 на все сетевые
интерфейсы автоматически.

### Возможные проблемы

**1. Windows Firewall блокирует порт 80**

```powershell
# Windows Admin PowerShell — открыть порт 80 для локальной сети
New-NetFirewallRule -DisplayName "Filmoteka HTTP" -Direction Inbound `
  -Protocol TCP -LocalPort 80 -Action Allow -Profile Private
```

**2. Docker Desktop — WSL2 NAT**

В Docker Desktop → Settings → Resources → Network включите
`Enable host networking` (требуется WSL 2.0+). Без этой опции
некоторые старые версии WSL2 изолируют контейнеры за NAT.

**3. Антивирус блокирует WSL2**

Добавьте исключение для Docker Desktop / WSL2 в настройках
антивируса (Kaspersky, ESET и т.д.).

### Performance notes

- **MP4** — играет напрямую, без нагрузки на сервер
- **MKV** — для браузеров, не поддерживающих MKV, используйте
  функцию "Transcode audio" в admin UI (создаёт .tr.mp4 копию).
  Без транскодирования MKV передаётся как есть — браузер может
  не поддерживать воспроизведение.
- **HD (1080p)** работает без проблем даже по WiFi.
- **4K HDR** с высоким битрейтом может требовать проводного
  подключения сервера к роутеру.

### mDNS (продвинутый вариант)

Чтобы открывать `http://filmoteka.local/` вместо IP-адреса,
на Windows-хосте можно установить **Bonjour** (входит в iTunes
или отдельно от Apple) или **mDNSResponder**. После установки
добавьте в `C:\Windows\System32\drivers\etc\hosts` строку:

```
127.0.0.1  filmoteka.local
```

Это сделает `http://filmoteka.local/` доступным только на
самом Windows-хосте. Для полноценного mDNS в LAN требуется
настроить mDNS reflector на роутере или в локальной сети.

## Development

### Prerequisites

- Python 3.11+
- Docker + Docker Compose
- ffmpeg (опционально, для MKV в браузере)

### Local setup (без Docker)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
# настроить DATABASE_URL на локальный PostgreSQL
alembic upgrade head
filmoteka  # запуск dev-сервера
```

### Tests

```bash
# Полный матрикс (ruff → mypy → unit → integration → e2e)
bash scripts/run-all-checks.sh

# Только unit
pytest tests/unit -v

# Только integration (требуется PostgreSQL)
pytest tests/integration -v

# Только e2e (требуется полный стек)
pytest tests/e2e -v

# Coverage
bash scripts/run-coverage.sh
```

**Известно:** 21 pre-existing test failure (проблемы изоляции данных между
тестами в integration/test_catalog.py, test_importing.py, test_migrations.py).
Не влияют на production-функциональность.

## Known issues

- **Backup:** для production используйте `scripts/prod-backup.sh` /
  `scripts/prod-restore.sh` (pg_dump через контейнер `db`, checksum, ротация,
  off-host hook); admin API backup остаётся для dev/ad-hoc.
- **Постеры** не обогащаются автоматически при re-scan — после первого
  импорта нужно запустить "Fill missing posters" из admin UI.
- **Поиск** — использует PostgreSQL full-text search с русским словарём.
  Поиск по названиям на латинице может работать хуже из-за стемминга.
