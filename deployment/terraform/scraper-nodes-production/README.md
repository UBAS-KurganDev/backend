# Production-скрапер-ноды

[Deploy production](../../../.github/workflows/deploy.yml) публикует образ
`ubas-backend:master` через GitHub OIDC от имени `ubas-ci`. Ноды самостоятельно
загружают этот образ через systemd-таймер, как VM основного backend. Для pull каждая
VM получает IAM-токен своего сервисного аккаунта из metadata service.

[Manage production scraper nodes](../../../.github/workflows/scraper-nodes.yml)
запускается вручную на `master`. Workflow создаёт, заменяет и масштабирует VM и
управляет их группой безопасности. Он получает короткоживущий IAM-токен через OIDC
и выпускает временный S3-ключ для Terraform state. `YC_TOKEN`,
`TF_STATE_ACCESS_KEY` и `TF_STATE_SECRET_KEY` в GitHub Secrets не требуются.

## Одноразовая настройка

1. Подготовьте подсеть в VPC production worker. Для нод нужен исходящий доступ через
   NAT gateway к Ubuntu, Docker, Container Registry и agent.ru. У нод нет публичных IP.
   Группа безопасности разрешает TCP 8101 из заданных CIDR worker.
2. Подготовьте отдельный сервисный аккаунт VM с `container-registry.images.puller`
   на registry с образом backend.
3. Создайте GitHub environment `production-scraper-nodes` и разрешите deployment
   только с `master`. Привяжите отдельный сервисный аккаунт Terraform к федерации
   GitHub OIDC с subject
   `repo:UBAS-KurganDev@334516411/backend@1390760795:environment:production-scraper-nodes`.
   Для Terraform нужны `compute.editor` в каталоге нод,
   `vpc.securityGroups.admin` для управления группой в VPC, `vpc.user` для
   подключения VM к сети и `iam.serviceAccounts.user` на аккаунте VM.
4. Подготовьте приватный зашифрованный bucket с версионированием. Сервисному
   аккаунту Terraform нужны права читать/писать state и создавать/удалять
   `.tflock` в этом bucket, например `storage.editor` на bucket. Для выпуска
   временного ключа нужны `iam.serviceAccounts.ephemeralAccessKeyAdmin` в каталоге
   инфраструктурного аккаунта и разрешение политики облака на ephemeral keys.
   State содержит токен нод. Доступ к bucket и VM metadata ограничьте.

Переменные GitHub environment:

| Переменная | Назначение |
| --- | --- |
| `YC_FOLDER_ID` | Каталог VM и группы безопасности |
| `YC_SCRAPER_SUBNET_ID` | Подсеть для нод |
| `YC_SCRAPER_VM_SERVICE_ACCOUNT_ID` | Аккаунт VM для pull |
| `YC_INFRA_SERVICE_ACCOUNT_ID` | Аккаунт Terraform с привязкой к OIDC |
| `UBAS_SCRAPER_NODE_CIDRS` | JSON-список разрешённых IPv4 CIDR worker, например `["10.10.0.5/32"]` |
| `TF_STATE_BUCKET` | Имя bucket для Terraform state |
| `TF_STATE_KEY` | Ключ state, по умолчанию `scraper-nodes/production.tfstate` |

Добавьте в environment secret `UBAS_AGENT_NODE_TOKEN` и задайте то же значение в
`/opt/ubas/.env` на production worker. Подходит токен, сгенерированный
`openssl rand -hex 32`.

## Первый запуск и масштабирование

1. Опубликуйте `master` через **Deploy production**.
2. Запустите **Manage production scraper nodes** с нужным `node_count` от 0 до 10.
   В сводке появится только список приватных URL в формате `UBAS_AGENT_NODE_URLS`.
3. С VM worker проверьте `curl --fail http://<private-ip>:8101/healthz` для каждой
   ноды. Поле `revision` должно совпасть с SHA ожидаемого образа. Terraform
   подтверждает состояние инфраструктуры, а проверка из сети worker подтверждает
   доступность приложения.
4. Обновите `UBAS_AGENT_NODE_URLS` в `/opt/ubas/.env` и пересоздайте worker:

   ```shell
   cd /opt/ubas
   docker compose --env-file .env --env-file .deploy.env --profile worker up -d --no-deps worker
   ```

При уменьшении пула сначала уберите адреса удаляемых VM из worker. При
`node_count=0` заранее очистите `UBAS_AGENT_NODE_URLS`, чтобы worker вернулся к
локальному скраперу. Общая группа безопасности остаётся. Изменения cloud-init
или ротация токена могут пересоздать VM и поменять их адреса. Повторите проверку
из сети worker и обновите список URL после замены.

Если уже применялась прежняя обёртка Terraform, сохраните тот же bucket и ключ,
сделайте резервную копию state и просмотрите plan перед запуском. Переход на
подготовленные подсеть и аккаунт VM удалит ранее управляемые этой обёрткой сеть,
подсеть и аккаунт, а VM будут заменены. Смена формата доступа к S3 не требует
переноса state.

Если VM создана, но `/healthz` недоступен, проверьте маршрутизацию и CIDR
worker, а на ноде — состояние cloud-init и журнал
`journalctl -u ubas-scraper-node.service`.
