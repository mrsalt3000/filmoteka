# scripts/ops — повторяющиеся эксплуатационные процедуры

Скрипты только на стандартной библиотеке Python 3.14 (без установки зависимостей),
кроме `poster_collision_cleanup.py`: он работает с БД и настройками проекта и
запускается через окружение проекта (`.venv/bin/python`). Запускать из корня проекта
или по абсолютному пути:

```bash
python3 scripts/ops/omdb_new_key.py          # новый бесплатный ключ OMDB + .env
python3 scripts/ops/poster_job.py status     # последние фоновые jobs
python3 scripts/ops/poster_job.py fill-missing
python3 scripts/ops/poster_job.py cache-local
python3 scripts/ops/poster_job.py wait 14
python3 scripts/ops/poster_round.py          # ключ → restart → fill → cache → статистика

# аудит и очистка старых коллизий poster_url (сначала всегда dry-run)
.venv/bin/python scripts/ops/poster_collision_cleanup.py
.venv/bin/python scripts/ops/poster_collision_cleanup.py --apply
```

## omdb_new_key.py

Заводит новый бесплатный ключ OMDB через временный ящик: основной провайдер
`temp-mail.io` (перебирает его домены, пока OMDB не примет адрес), запасной —
`mail.tm` (домен `euploading.com` OMDB периодически отклоняет). Проходит форму
`apikey.aspx` (FREE), ждёт письмо, активирует ключ по `VERIFYKEY`, проверяет
его запросом к OMDB и заменяет `OMDB_API_KEY` в `.env` (остальные строки
сохраняются). После запуска нужен перезапуск сервиса:

```bash
systemctl --user restart filmoteka.service
```

Флаги: `--env-file PATH` (по умолчанию `<project>/.env`), `--no-update-env`.

## poster_job.py

Управление админскими фоновыми jobs постеров через API приложения:
`fill-missing` (OMDB, учитывает квоту), `refresh-all` (OMDB), `cache-local`
(докачивает локальные файлы по уже сохранённым `poster_url`, без OMDB).
Показывает прогресс (`/admin/poster-progress/{id}`) и итоговый `result`.

Логин: `FILMOTEKA_ADMIN_USER` / `FILMOTEKA_ADMIN_PASSWORD` (по умолчанию
dev-админ `mrsalt3000` / `dev`). Адрес API: `FILMOTEKA_URL`
(по умолчанию `http://127.0.0.1:8030`). Флаги: `--no-wait`, `--timeout`,
`--poll-interval`, `--limit` (для `status`).

## poster_round.py

Полный круг одной командой: новый ключ OMDB → `.env` → restart
`filmoteka.service` → ожидание `/health/live` → `fill-missing` до завершения →
`cache-local` до завершения → сводка (`films_with_poster_url`,
`local_poster_files`).

Флаги: `--skip-new-key` (взять текущий ключ), `--no-restart`, `--skip-fill`,
`--skip-cache-local`, `--env-file`, `--base-url`, `--username`, `--password`,
`--poll-interval`, `--timeout`.

## poster_collision_cleanup.py

Находит существующие коллизии постеров: фильмы с непустым `poster_url`,
сгруппированные по этому URL, где встречается больше одного различного
`canonical_title` (нормализация из `metadata_providers`: регистр, `ё→е`,
пунктуация, ведущий номер эпизода). Легитимные дубли с одинаковым
нормализованным названием не трогаются.

По умолчанию работает как **dry-run**: печатает число групп, затронутых фильмов
и локальных файлов, примеры групп; БД и диск не изменяются.

`--apply` для всех фильмов из конфликтных групп:
- пишет CSV-аудит в `data/artifacts/poster_collision_cleanup_<YYYYMMDD_HHMMSS>.csv`
  (UTF-8 с BOM, разделитель `;`; колонки `film_id`, `title`, `canonical_title`,
  `poster_url`, `group_size`, `title_variants`);
- в одной транзакции очищает `poster_url = NULL`, `poster_source = NULL` и
  ставит `needs_review = True` (при ошибке — rollback);
- только после успешного commit удаляет локальные файлы `film_<id>.*` из
  `settings.posters_dir` (отсутствующие файлы игнорируются).

**Внимание:** `--apply` необратимо очищает ссылки на постеры и локальные файлы
для конфликтных групп. Запускать только после приёмки и выката строгого
matcher'а POSTER-014 — иначе старые коллизии могут появиться снова. Перед
`--apply` обязательно просмотреть dry-run.

Флаги: `--apply`, `--artifacts-dir PATH` (по умолчанию `data/artifacts` в корне
проекта), `--posters-dir PATH` (по умолчанию `settings.posters_dir`).
