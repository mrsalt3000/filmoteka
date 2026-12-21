# scripts/ops — повторяющиеся эксплуатационные процедуры

Скрипты только на стандартной библиотеке Python 3.14 (без установки зависимостей).
Запускать из корня проекта или по абсолютному пути:

```bash
python3 scripts/ops/omdb_new_key.py          # новый бесплатный ключ OMDB + .env
python3 scripts/ops/poster_job.py status     # последние фоновые jobs
python3 scripts/ops/poster_job.py fill-missing
python3 scripts/ops/poster_job.py cache-local
python3 scripts/ops/poster_job.py wait 14
python3 scripts/ops/poster_round.py          # ключ → restart → fill → cache → статистика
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
