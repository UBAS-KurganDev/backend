# Production deployment в Yandex Cloud

Backend разворачивается на одной минимальной VM в Yandex Cloud. Образы хранятся
в публичном GitHub Container Registry: `ghcr.io/ubas-kurgandev/backend`.
Workflow [deploy.yml](../.github/workflows/deploy.yml) запускается при изменениях в `master`
или вручную на `master`, собирает образ с неизменяемым тегом полного Git
SHA, публикует его и обновляет API и worker через Docker Compose.

Автодеплой пропускается, если все изменения входят в `paths-ignore`
(`deployment/terraform/**`, `docs/**`, корневые `README.md` и `AGENTS.md`).
CI и деплой запускаются независимо. Перед слиянием проверьте Quality checks
для последней ревизии PR. Для пропущенного деплоя версия на ВМ может
отличаться от HEAD ветки.

## Ресурсы

- folder: `prod` (`b1g74ku9ruilbkb9ie56`);
- VM: `ubas-backend` (`fv4k2j5mqppooderha86`), `153.51.167.77`;
- GHCR package: `ghcr.io/ubas-kurgandev/backend`, связан с публичным репозиторием
  `UBAS-KurganDev/backend`.

Workflow публикует образ через временный `GITHUB_TOKEN` с `packages: write`.
Постоянные ключи, Yandex IAM-токен и пользовательские GitHub secrets для deployment
не нужны. Job дополнительно проверяет, что ref равен `refs/heads/master`.

Docker запускает BuildKit из `mirror.gcr.io/moby/buildkit:buildx-stable-1`.
При сбое запуска workflow удаляет временный сборщик и один раз повторяет запуск
с образом из Docker Hub. После запуска BuildKit читает
[настройки зеркала](../.github/buildkitd.toml) и сначала запрашивает образы
`docker/dockerfile:1` и `python:3.14-slim-bookworm` через `mirror.gcr.io`.
Если зеркалу недоступен образ, BuildKit обращается к Docker Hub. Загрузка
`uv` и публикация backend идут напрямую через GHCR.

BuildKit собирает образ один раз, использует GitHub Actions cache и одной операцией
публикует тег коммита и тег `master`. На сборку и публикацию отведено 35 минут.
Новый production-run отменяет предыдущий.

Production-образ включает Chromium Headless Shell. Python-зависимости копируются
в образ один раз. Поверх них устанавливается wheel приложения, поэтому правки
в src позволяют переиспользовать слои зависимостей и браузера.

VM раз в минуту анонимно проверяет публичный тег `master` системным timer. После
pull используется digest, поэтому во время запуска mutable-тег уже не участвует.
Unit-файлы находятся в [deployment](../deployment). Шаблон
[nginx-ubas.conf](../deployment/nginx-ubas.conf) обслуживает только backend по HTTP.
При восстановлении ВМ сохраните действующий конфиг сайта из
`/etc/nginx/sites-available/ubas`, включая frontend на 8080, API на 8000,
оба пути версий и HTTPS. Восстановите сертификат или выпустите новый,
проверьте `nginx -t`, `certbot.timer` и `certbot renew --dry-run`.

Проверка использует отдельный пустой Docker config `/opt/ubas/.docker-ghcr`, чтобы
сохранённые credentials других registry не влияли на анонимный GHCR pull. Загрузка
образа ограничена десятью минутами; после ошибки timer повторяет попытку.

## Состояние VM

Постоянные файлы находятся в `/opt/ubas`:

- `.env` — runtime-настройки и пароль PostgreSQL; workflow его не перезаписывает;
- `.deploy.env` — `UBAS_IMAGE` и несекретные release-настройки производительности;
- `current-release` — SHA успешно запущенного релиза, доступный как `/__version`;
- `var/topology-catalog.sqlite3` и topology snapshot — данные планировщика;
- `config/planner.json` — версия из `master`;
- volume `ubas-backend_postgres_data` — очередь и результаты.

Каталог и PostgreSQL volume не входят в образ и не удаляются при деплое. Compose
публикует API только на `127.0.0.1:8000`. Nginx обслуживает HTTPS на ubas.duckdns.org.
Production release фиксирует HTTP-пул в восемь запросов, Playwright fallback в
два браузера, кэш в 1024 ответа и таймаут worker в 3690 секунд. Эти значения
обновляются вместе с кодом и имеют приоритет над устаревшими значениями
постоянного `.env`. Планировщик получает лимит 3600 секунд из `config/planner.json`.

## Скрапер-ноды и очередь

В /opt/ubas/.env включён UBAS_AGENT_NODE_QUEUE. Управляемые Terraform ноды
с заданными ревизией и токеном при запуске читают атрибут ВМ `ubas-queue-host`.
Это адрес частного прокси 10.42.0.22:15432 на backend (systemd
ubas-queue.socket и ubas-queue.service, пересылка на 127.0.0.1:5432).
В группе безопасности backend и в IPAddressAllow файла
/etc/systemd/system/ubas-queue.socket разрешите вход только с внутренних IP нод.
При замене ВМ обновите список и проверьте /healthz каждой ноды (queue=enabled)
и получение заданий. Отсутствие атрибута оставляет прежний режим HTTP.

Роль ubas_scraper в БД ubas имеет SELECT, UPDATE на public.scraper_jobs.
Пароль вычисляется как hex HMAC-SHA256 от UTF-8 строки
`ubas-scraper-v1:<частный IPv4 прокси>` с ключом из UBAS_AGENT_NODE_TOKEN.
При ротации токена обновите пароль роли и ноды согласованно. Не передавайте
пароль администратора на ноды. Облачный режим сохраняет HTTP для проверки
здоровья и отката. Для отката выключите очередь на worker и пересоздайте
его с прежними URL и токеном. Локальный режим с явным флагом на ноде
использует UBAS_DATABASE_URL напрямую и не запускает HTTP.

## Порядок обновления

1. GitHub Actions получает встроенный короткоживущий `GITHUB_TOKEN`.
2. Собираются и публикуются immutable-тег `<git-sha>` и отслеживаемый тег `master`.
3. VM анонимно скачивает публичный `master` из GHCR.
4. Из скачанного образа извлекаются manifest, planner config и deployment scripts;
   для Compose фиксируется immutable digest.
5. Старые API и worker останавливаются, миграции выполняются entrypoint API,
   Compose ждёт healthcheck, затем проверяется `/openapi.json` через Nginx.
6. После успеха обновляется `/__version`, а GitHub job сверяет его с ожидаемым SHA.
7. При ошибке manifest и предыдущий image digest восстанавливаются. Если новая
   миграция БД несовместима со старым кодом, автоматический rollback приложения
   может быть невозможен; такие изменения требуют отдельного плана миграции.

Перед откатом к worker без поддержки режимов пересадок скрипт останавливает
API и worker. Активные задачи с выбранным режимом завершаются с
`release_rollback`, сохраняя UUID. Остальные активные задачи продолжают
обрабатываться после отката, а готовые результаты остаются доступны.
При ручном откате сначала остановите API и worker и выполните следующую
команду на текущем образе backend, до восстановления прежнего manifest.

```shell
docker compose --env-file .env --env-file .deploy.env --profile worker run --rm --no-deps api python -m ubas_backend.query_manager.rollback
```

Одновременные деплои запрещены GitHub concurrency и двумя `flock` на VM. Образы,
которые не используются больше семи дней, очищаются с локального диска VM.
Удаление старых версий GHCR требует отдельного решения о глубине rollback-истории.

Environment `production` используется как граница production job, но secrets и
variables в нём не нужны. Workflow проверяет `/__version` и `/openapi.json`
по HTTPS на домене `VM_HOST`. При замене VM обновите DNS, перенесите TLS,
systemd timer, прокси очереди и постоянный каталог.

## Дополнительные скрапер-ноды

Production VM обслуживает API и worker. Скрапер-ноды скачивают тот же образ
`ghcr.io/ubas-kurgandev/backend:master` анонимно по таймеру. Ручной
workflow **Manage production scraper nodes** создаёт и масштабирует VM в
подготовленной приватной подсети. Для Terraform он использует отдельный
OIDC-аккаунт и временные ключи Object Storage.

Настройка сети, прав и worker описана в
[production-скрапер-нодах](../deployment/terraform/scraper-nodes-production/README.md).
Контракт нод и локальный запуск описаны в [scraper-nodes.md](scraper-nodes.md).
