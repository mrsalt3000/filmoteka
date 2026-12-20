# Filmoteka — production runbook

Как развернуть и обслуживать Filmoteka на отдельном внешнем сервере.
План и матрица разрывов: `docs/production-readiness-plan.md`;
backup/restore: `docs/backup-restore.md`.
Реальный домен и TLS-сертификаты в этом файле не приводятся — подставляйте
свои значения вместо `films.example.com`.

## 1. Что понадобится

- Сервер с **публичным IPv4 и/или IPv6** (или проброс 80/443 на него).
  За CGNAT без проброса внешний сайт недоступен — нужен VPS/выделенный IP
  либо туннель (Cloudflare Tunnel/Tailscale Funnel).
- Ubuntu 24.04/26.04 или аналог, 2+ vCPU, 2+ ГБ RAM, диск под медиатеку.
- Docker Engine 27+ и Compose v2.
- Домен (например `films.example.com`) с A/AAAA-записью на сервер.
- SSH-доступ **только по ключу**; парольный вход отключён.
- Отдельный непривилегированный пользователь `deploy` в группе `docker`
  (для развёртывания), root — только через sudo по необходимости.

## 2. Подготовка сервера (один раз)

### 2.1. Базовое

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y docker.io docker-compose-v2 git curl ca-certificates ufw unattended-upgrades
sudo usermod -aG docker deploy
sudo systemctl enable --now docker
```

SSH (в `/etc/ssh/sshd_config`):

```text
PasswordAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
```

Перезапустите `ssh`: `sudo systemctl reload ssh`.

### 2.2. Firewall (IPv4 и IPv6)

Разрешаем только SSH и HTTP/HTTPS. Порты API 8000, PostgreSQL 5432 и Redis
6379 **не должны быть доступны снаружи**.

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
sudo ufw status verbose
```

Проверьте, что `docker-compose.prod.yml` не публикует API/БД/Redis: в секции
`api`/`db`/`redis` нет `ports:`.

### 2.3. Каталог приложения

```bash
sudo mkdir -p /opt/filmoteka /etc/filmoteka/secrets /var/backups/filmoteka
sudo chown deploy:deploy /opt/filmoteka
sudo git clone https://github.com/mrsalt3000/filmoteka.git /opt/filmoteka
sudo chown -R deploy:deploy /opt/filmoteka
```

### 2.4. Секреты

Файлы секретов — однострочные, без пробелов и переводов строк. Пароли
генерируйте hex, чтобы не возиться с URL-кодированием.

```bash
cd /etc/filmoteka/secrets
sudo sh -c '
  umask 077
  openssl rand -hex 32 > secret_key
  openssl rand -hex 24 > db_bootstrap_password
  openssl rand -hex 24 > app_db_password
  openssl rand -hex 24 > redis_password
  # пароль первого админа: минимум 15 символов, уникальный
  openssl rand -base64 24 | tr -d "\n" > bootstrap_admin_password
  APP_PW=$(cat app_db_password)
  DB_PW=$(cat db_bootstrap_password)
  REDIS_PW=$(cat redis_password)
  printf "postgresql+psycopg://filmoteka_app:%s@db:5432/filmoteka\n" "$APP_PW" > database_url
  printf "postgresql+psycopg://filmoteka:%s@db:5432/filmoteka\n" "$DB_PW" > migration_database_url
  printf "redis://:%s@redis:6379/0\n" "$REDIS_PW" > redis_url
'
```

Compose монтирует секреты как bind-файлы, поэтому каждый файл должен быть
читаем **нужным UID внутри контейнера** (root читает всё):

```bash
sudo chmod 711 /etc/filmoteka/secrets
cd /etc/filmoteka/secrets
# api + migrate (uid 10001)
sudo chown -R 10001:10001 secret_key database_url migration_database_url redis_url bootstrap_admin_password
sudo chmod 400 secret_key database_url migration_database_url redis_url bootstrap_admin_password
# postgres (uid 70)
sudo chown 70:70 db_bootstrap_password app_db_password
sudo chmod 400 db_bootstrap_password app_db_password
# redis (uid 999)
sudo chown 999:999 redis_password
sudo chmod 400 redis_password
```

Не коммитьте `/etc/filmoteka`, не печатайте содержимое файлов в чат/логи.
Первый администратор (`BOOTSTRAP_ADMIN_USERNAME`, по умолчанию `admin`)
создаётся из `bootstrap_admin_password` только если в БД ещё нет пользователей.
После первого входа пароль администратора можно сменить/удалить (через UI
смены пароля пока не реализовано — см. «Развилки»).

### 2.5. Несекретные переменные окружения

`/etc/filmoteka/prod.env` (права `0640 root:docker` или `0640 deploy:deploy`):

```dotenv
COMPOSE_PROJECT_NAME=filmoteka-prod
SITE_ADDRESS=films.example.com
PUBLIC_HOSTNAME=films.example.com
SECRETS_DIR=/etc/filmoteka/secrets
BOOTSTRAP_ADMIN_USERNAME=admin
LIBRARY_ROOT=/srv/filmoteka/library
OMDB_API_KEY=
DEEPSEEK_API_KEY=
# опционально:
# POSTGRES_IMAGE=postgres:16-alpine
# CADDY_IMAGE=caddy:2-alpine
# REDIS_IMAGE=redis:7-alpine
# API_MEM_LIMIT=1g
# DB_POOL_SIZE=5
# DB_MAX_OVERFLOW=10
# MAX_CONCURRENT_JOBS=2
```

Для TLS/ACME нужен домен в `SITE_ADDRESS` и тот же hostname в
`PUBLIC_HOSTNAME` (иначе API ответит 400 из-за `TrustedHostMiddleware`).
`LIBRARY_ROOT` — каталог с видеофайлами (монтируется в API только для чтения).

### 2.6. Медиатека

Скопируйте/смонтируйте архив в `LIBRARY_ROOT`. Импорт читает только этот
каталог; наружу он не публикуется. Убедитесь, что `deploy` (или Docker)
может читать файлы; `specs/library.yaml` хранится в репозитории и монтируется
root-only.

## 3. Первый запуск

```bash
cd /opt/filmoteka
sudo docker compose --env-file /etc/filmoteka/prod.env \
  -f docker-compose.prod.yml up -d --build
```

Что произойдёт:

1. Соберётся/запустится `db` (Postgres), init-скрипт создаст runtime-роль
   `filmoteka_app` с DML-правами (без superuser/CREATE).
2. Одноразовый `migrate` применит миграции Alembic под ролью-владельцем
   `filmoteka`.
3. `api` запустится одним процессом uvicorn (фоновые задачи — потоки внутри
   API), создаст первого администратора из bootstrap-секрета, если БД пуста.
4. `caddy` получит сертификат Let's Encrypt (для домена) и откроет 80/443.

Проверка:

```bash
sudo docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml ps
sudo docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml logs --tail=100 migrate api caddy
curl -I http://films.example.com/            # 308 редирект на https
curl -I https://films.example.com/           # 200, HSTS/CSP/X-Content-Type-Options
curl -s -o /dev/null -w '%{http_code}\n' https://films.example.com/docs        # 404
curl -s -o /dev/null -w '%{http_code}\n' https://films.example.com/openapi.json # 404
curl -s -o /dev/null -w '%{http_code}\n' https://films.example.com/health      # 401
```

Первый вход: откройте `https://films.example.com/`, войдите как `admin`
с паролем из `/etc/filmoteka/secrets/bootstrap_admin_password` (пароль
запросится один раз — дальше браузер держит HttpOnly-cookie сессию).
Создайте пользователей в админке (публичная регистрация закрыта) и поменяйте
пароль администратора (пока через админ-API/БД; см. развилки).

## 4. Обновление версии

```bash
cd /opt/filmoteka
# 1. Свежий бэкап до изменений
sudo DB_USER=filmoteka DB_PASSWORD_FILE=/etc/filmoteka/secrets/db_bootstrap_password \
  BACKUP_DIR=/var/backups/filmoteka scripts/prod-backup.sh
# 2. Обновить код
sudo -u deploy git pull --ff-only
# 3. Пересобрать и применить миграции
sudo docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml build api
sudo docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml run --rm migrate
sudo docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml up -d api caddy
# 4. Проверить
sudo docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml ps
curl -fsS https://films.example.com/health/live
```

Не используйте `docker compose down -v` на проде: ключ `-v` удаляет volume
`pgdata`, `caddy_data` и постеры. Перед обновлением образов зафиксируйте
проверенные теги/диджесты (`POSTGRES_IMAGE`, `REDIS_IMAGE`, `CADDY_IMAGE`,
`API_IMAGE`) и обновляйте осознанно.

## 5. Бэкапы и восстановление

Кратко (подробно — `docs/backup-restore.md`):

- Ежедневный `scripts/prod-backup.sh` (cron/systemd timer) делает согласованный
  `pg_dump`, gzip + sha256, хранит 7 daily / 4 weekly / 3 monthly, вызывает
  `BACKUP_REMOTE_CMD` для копии вне сервера.
- Медиатека (`LIBRARY_ROOT`) копируется отдельно через `BACKUP_MEDIA_SRC` +
  `BACKUP_MEDIA_REMOTE_CMD` (rsync/rclone/restic) — скрипт пишет манифест.
- Восстановление — только в **чистую** БД от роли-владельца:

  ```bash
  sudo DB_USER=filmoteka DB_PASSWORD_FILE=/etc/filmoteka/secrets/db_bootstrap_password \
    scripts/prod-restore.sh --db filmoteka_restore_YYYYMMDD --create-db \
    --owner filmoteka --yes /var/backups/filmoteka/<dump>.sql.gz
  ```

  После восстановления в новую БД не забудьте выдать гранты runtime-роли
  `filmoteka_app` (SQL в `docs/backup-restore.md`).
- Раз в квартал проводите учебное восстановление на отдельной БД и сверяйте
  `users`/`films`/`watch_events`; фиксируйте RPO (до 24 ч) и RTO.

## 6. Инциденты и отзыв доступа

- **Украли устройство/сессию пользователя:** пользователь нажимает «Выйти
  везде» (`POST /auth/logout-all`) или админ деактивирует пользователя
  (`PUT /admin/users/{id}` с `{"is_active": false}` — все сессии отзываются
  немедленно). Экстренно по БД:

  ```bash
  docker compose --env-file /etc/filmoteka/prod.env -f docker-compose.prod.yml \
    exec -T db psql -U filmoteka -d filmoteka \
    -c "UPDATE user_sessions SET revoked_at = now() WHERE user_id = 42 AND revoked_at IS NULL;"
  ```
- **Подозрение на утечку SECRET_KEY/паролей БД:** остановите `api`, смените
  секреты в `/etc/filmoteka/secrets` (и пароль роли в БД), пересоздайте
  `api`/`migrate`/`db` (пароль БД меняется через `ALTER ROLE`), затем
  `docker compose ... up -d --force-recreate api`. Все сессии при смене
  `SECRET_KEY` не отзываются автоматически (токены хранятся хешами в БД) —
  сделайте `UPDATE user_sessions SET revoked_at=now()`.
- **Скомпрометирован сервер:** снимите DNS/закройте 80/443 firewall, сделайте
  бэкап для разбора, пересоберите сервер с нуля, восстановите данные из
  проверенной копии, смените все секреты и пароли пользователей.
- **Логи:** JSON-логи `api`/`caddy` содержат `request_id`; в `filmoteka.access`
  query-секреты замаскированы, в `filmoteka.audit` — события входа/выхода/
  отзыва сессий и действий администратора. Ищите инцидент по `request_id`,
  `actor_id`, `event_type`, `status=401/403/429`.
- **Лимиты:** 429 означает срабатывание rate limit; `Retry-After` в ответе.
  Лимиты меняются env (`RATE_LIMIT_*`) и требуют перезапуска `api`.

## 7. Ритм обслуживания

- Ежедневно: проверить `docker compose ps`, свободное место, свежий бэкап.
- Ежемесячно: обновления ОС (`unattended-upgrades`), пересборка образов с
  новыми патчами, просмотр audit-логов, ротация паролей по необходимости.
- Раз в квартал: учебное восстановление из бэкапа, проверка внешних портов
  (IPv4/IPv6), проверка срока сертификата.
- Перед любым обновлением — свежий бэкап и план отката (предыдущий тег образа).

## 8. Внешняя приёмка (после развёртывания)

Выполнять только со своих устройств/аккаунтов, без нагрузочных тестов:

- [ ] С внешней сети (не с самого сервера, IPv4 и IPv6) открыты **только**
      22/80/443; 8000/5432/6379 закрыты.
- [ ] HTTP редиректит на HTTPS; сертификат валиден и продлевается (проверить
      `caddy_data`/логи ACME).
- [ ] `/docs`, `/redoc`, `/openapi.json` → 404; `/health` без админа → 401;
      `/health/live` → 200.
- [ ] HTTPS-ответы содержат HSTS, CSP, `X-Content-Type-Options`,
      `X-Frame-Options`, `Referrer-Policy`; заголовок `Server` отсутствует.
- [ ] Два разных пользователя с разных устройств одновременно входят, смотрят
      видео и ведут независимую историю; после перезапуска браузера вход
      сохраняется (пароль не спрашивается).
- [ ] Выход/«Выйти везде»/отзыв сессии в списке сессий немедленно закрывает
      доступ (проверить старую cookie/токен).
- [ ] Аноним не открывает каталог/медиа/постеры; детский профиль не открывает
      и не стримит 18+ по прямому id.
- [ ] POST/PATCH/DELETE с cookie-сессией без `X-CSRF-Token` → 403; с токеном
      (фронтенд ставит сам) — работает; Bearer-клиенты не затронуты.
- [ ] После N неверных логинов приходит 429 с `Retry-After`.
- [ ] В логах нет паролей, токенов и cookie; есть `request_id`/`actor_id`.
- [ ] Восстановление из последнего бэкапа в чистую БД проверено; `users`
      на месте; приложение работает после переключения.
- [ ] `docker compose config` не содержит значений секретов (только пути).

## 9. Развилки, требующие решения владельца

См. раздел 6 `docs/production-readiness-plan.md`:

1. MFA администратора (TOTP / приватный маршрут / внешний IdP) — PROD-014.
2. Политика регистрации (сейчас закрытая; аккаунты создаёт админ).
3. Хеширование паролей (bcrypt сейчас; Argon2id — отдельная задача).
4. Off-host копия медиатеки (выбор хранилища и инструмента).
5. Очередь фоновых задач (сейчас один процесс API; переезд на worker —
   отдельная задача; `docker-compose.prod.yml` намеренно без сервиса worker).
6. CSP и inline-код SPA (`'unsafe-inline'` сейчас; вынос JS/CSS — P2).
7. Caddy сейчас работает от root с единственной capability `NET_BIND_SERVICE`
   (официальный образ без non-root пользователя); вариант с non-root и
   высокими внутренними портами — после решения/проверки на staging.
8. Пиннинг образов по digest (сейчас теги через env-переменные).
9. Транскодирование аудио и удаление оригиналов в production отключены
   (библиотека смонтирована read-only); при необходимости — отдельный
   writable-том для транскодированных копий.
10. Admin API `/admin/backup` и `/admin/restore` в production отключены
    (403); используйте `scripts/prod-backup.sh` / `scripts/prod-restore.sh`.
11. Смена пароля администратора/пользователя через UI пока не реализована:
    пароль bootstrap-админа меняется через БД/повторный bootstrap на пустой БД;
    после первого входа смените его в рамках отдельной задачи.
