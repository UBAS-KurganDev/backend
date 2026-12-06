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

## 1. Подсеть и выход в интернет

1. В консоли Yandex Cloud откройте **Compute Cloud → Виртуальные машины →
   ubas-backend**. В сетевом интерфейсе запишите VPC и *внутренний* IPv4
   worker. Например, для IPv4 `10.10.0.5` рабочий CIDR будет `10.10.0.5/32`.
2. В **Virtual Private Cloud** выберите подсеть в той же VPC. Если в сети уже
   есть подсеть с исходящим NAT, её можно использовать. Иначе создайте отдельную
   подсеть с непересекающимся IPv4-диапазоном. Зону VM Terraform возьмёт из
   выбранной подсети. Скопируйте её ID.
3. Проверьте таблицу маршрутизации выбранной подсети. Если выхода в интернет ещё
   нет, создайте или переиспользуйте NAT-шлюз, добавьте маршрут `0.0.0.0/0`
   с этим шлюзом в качестве next hop и привяжите таблицу к подсети нод.
   Существующую таблицу production worker без необходимости не меняйте.
   [Настройка NAT-шлюза](https://yandex.cloud/ru/docs/vpc/operations/create-nat-gateway)
4. Ноды получат приватные адреса. Terraform создаст для них группу безопасности,
   которая принимает TCP 8101 из заданного CIDR. Если у worker ограничен
   исходящий трафик, разрешите из его группы безопасности TCP 8101 до подсети
   нод.

## 2. Сервисные аккаунты

В **Identity and Access Management → Сервисные аккаунты** создайте два
аккаунта в выбранном каталоге. В именах ниже можно использовать свой префикс.

| Аккаунт | Где назначить | Роль |
| --- | --- | --- |
| `ubas-scraper-vm` | В **Container Registry → ubas → Права доступа** | `container-registry.images.puller` |
| `ubas-scraper-tf` | В каталоге VM | `compute.editor` |
| `ubas-scraper-tf` | На каталоге и сети, где создаётся группа безопасности | `vpc.securityGroups.admin` |
| `ubas-scraper-tf` | На VPC или каталоге сети | `vpc.user` для подключения VM к сети |
| `ubas-scraper-tf` | На сервисном аккаунте `ubas-scraper-vm` | `iam.serviceAccounts.user` |
| `ubas-scraper-tf` | В каталоге аккаунта Terraform | `iam.serviceAccounts.ephemeralAccessKeyAdmin` |

Если оба аккаунта и сеть находятся в одном каталоге, проверьте наследование
ролей на его ресурсах. Для бакета права добавляются отдельно. Аккаунт
`ubas-ci` продолжает публиковать образ через старое окружение `production`.
[Права Compute Cloud](https://yandex.cloud/ru/docs/compute/security/),
[VPC](https://yandex.cloud/ru/docs/vpc/security/) и
[Container Registry](https://yandex.cloud/ru/docs/container-registry/operations/roles/grant).

## 3. Привязка GitHub OIDC

1. В GitHub откройте **Settings → Environments → New environment**. Создайте
   `production-scraper-nodes`. В **Deployment branches and tags** разрешите
   ветку `master`.
2. В Yandex Cloud откройте **Identity and Access Management → Федерации
   сервисных аккаунтов**. Можно использовать существующую федерацию
   `ubas-github`, если в ней настроены эти значения:

   | Поле | Значение |
   | --- | --- |
   | Issuer | `https://token.actions.githubusercontent.com` |
   | Audience | `https://github.com/UBAS-KurganDev` |
   | JWKS | `https://token.actions.githubusercontent.com/.well-known/jwks` |

3. Откройте настройки аккаунта `ubas-scraper-tf`, добавьте привязку к этой
   федерации и укажите полный subject окружения:

   ```text
   repo:UBAS-KurganDev@334516411/backend@1390760795:environment:production-scraper-nodes
   ```

   Это отдельная привязка. При запуске на другом репозитории сверяйте точный
   `sub` с диагностикой шага обмена в Actions.
   [Настройка привязки GitHub в Yandex IAM](https://yandex.cloud/ru/docs/iam/tutorials/ci-cd-github-functions).

## 4. Object Storage для Terraform state

1. В **Object Storage → Создать бакет** выберите класс **Стандартное**.
   Задайте уникальное имя без точек, доступ к чтению, списку объектов и
   настройкам оставьте **С авторизацией**. Включите версионирование, чтобы можно
   было восстановить предыдущий state. [Создание бакета](https://yandex.cloud/ru/docs/storage/operations/buckets/create)
   и [версионирование](https://yandex.cloud/ru/docs/storage/operations/buckets/versioning).
2. Включите шифрование через симметричный ключ KMS. Если есть подходящий
   ключ, его можно переиспользовать. Для работы с зашифрованными объектами
   документация Yandex Cloud указывает `storage.configurer` на бакет и
   `kms.keys.encrypterDecrypter` на ключ. Дополнительно аккаунту Terraform
   нужны права на чтение, запись и удаление объектов, например `storage.editor`
   на этом бакете. Это позволяет сохранять state и снимать блокировку
   `.tflock`. [Шифрование бакета и IAM](https://yandex.cloud/ru/docs/storage/operations/buckets/encrypt).
3. В политике облака разрешите выпуск эфемерных ключей для аккаунта Terraform.
   Если на бакете включён запрет доступа через статические ключи, используйте
   бакет с разрешённой S3-аутентификацией: этот переключатель блокирует и
   эфемерные ключи. Для блокировки Terraform оставьте возможность удалять
   объект `.tflock`. Версионирование и Object Lock на версии объектов —
   разные настройки.
   [Эфемерные ключи](https://yandex.cloud/en/docs/iam/operations/authentication/manage-ephemeral-keys)
   и [действие запрета на S3-ключи](https://yandex.cloud/ru/docs/storage/operations/buckets/disable-statickey-auth).
4. Запишите имя бакета. Terraform сам создаст объект состояния
   `scraper-nodes/production.tfstate` на первом apply. В состоянии есть токен
   нод, поэтому ограничьте доступ к объекту, его версиям и metadata VM.

## 5. Переменные и секрет GitHub

В **Settings → Environments → production-scraper-nodes** добавьте переменные.

| Переменная | Назначение |
| --- | --- |
| `YC_FOLDER_ID` | ID каталога VM и группы безопасности |
| `YC_SCRAPER_SUBNET_ID` | Подсеть для нод |
| `YC_SCRAPER_VM_SERVICE_ACCOUNT_ID` | Аккаунт VM для pull |
| `YC_INFRA_SERVICE_ACCOUNT_ID` | Аккаунт Terraform с привязкой к OIDC |
| `UBAS_SCRAPER_NODE_CIDRS` | JSON-список разрешённых IPv4 CIDR worker, например `["10.10.0.5/32"]` |
| `TF_STATE_BUCKET` | Имя бакета без URL и префикса |
| `TF_STATE_KEY` | Ключ state, по умолчанию `scraper-nodes/production.tfstate` |

В **Environment secrets** добавьте `UBAS_AGENT_NODE_TOKEN`. Подходит значение
из `openssl rand -hex 32`. При подключении ноды это же значение понадобится
в `/opt/ubas/.env` на worker.

## 6. Первый запуск и проверка

1. Дождитесь успешного **Deploy production** на `master` и запишите SHA релиза.
2. Откройте **Actions → Manage production scraper nodes → Run workflow**.
   Выберите `master`, для первого запуска на пустом state задайте `node_count=1`.
   В сводке появится список приватных URL в формате `UBAS_AGENT_NODE_URLS`.
   В Compute Cloud проверьте, что у созданной VM приватный IPv4 и к ней
   привязан аккаунт `ubas-scraper-vm`.
3. С VM worker проверьте `curl --fail http://<private-ip>:8101/healthz` для каждой
   ноды. Поле `revision` должно совпасть с SHA ожидаемого образа. Terraform
   подтверждает состояние инфраструктуры, а проверка из сети worker подтверждает
   доступность приложения.
4. В `/opt/ubas/.env` заполните `UBAS_AGENT_NODE_URLS` из сводки и
   `UBAS_AGENT_NODE_TOKEN` значением из GitHub environment. Для реального
   поиска у worker должна быть выбрана фабрика
   `UBAS_FLIGHT_PROVIDER_FACTORY=ubas_backend.agent_scraper.provider:create_flight_provider`.
   Пересоздайте worker.

   ```shell
   cd /opt/ubas
   docker compose --env-file .env --env-file .deploy.env --profile worker up -d --no-deps worker
   ```

5. Отправьте свежий поиск через обычный API. В журналах worker проверьте
   запрос `POST /v1/search` к приватному адресу ноды и успешный HTTP-ответ.
   Так проверяются связность контейнера worker, токен и вызов билетного
   источника. `/healthz` проверяет только доступность процесса и ревизию.

## Масштабирование и отключение

При повторном запуске указывайте желаемый итоговый размер пула от 0 до 10.
При уменьшении пула сначала уберите адреса удаляемых VM из worker. При
`node_count=0` заранее очистите `UBAS_AGENT_NODE_URLS`, чтобы worker вернулся к
локальному скраперу, и пересоздайте контейнер worker той же командой.
После apply проверьте в Compute Cloud список VM и их загрузочных дисков.
Общая группа безопасности и state остаются. Изменения cloud-init
или ротация токена могут пересоздать VM и поменять их адреса. Повторите проверку
из сети worker и обновите список URL после замены.

Если уже применялась прежняя обёртка Terraform, сохраните тот же bucket и ключ,
сделайте резервную копию state и просмотрите plan перед запуском. Переход на
подготовленные подсеть и аккаунт VM удалит ранее управляемые этой обёрткой сеть,
подсеть и аккаунт, а VM будут заменены. Смена формата доступа к S3 не требует
переноса state.

## Диагностика

| Симптом | Что проверить |
| --- | --- |
| Ошибка OIDC до Terraform | Сверьте `iss`, `aud` и `sub` в Actions с федерацией. Проверьте ID аккаунта Terraform и привязку к новому environment. |
| Ошибка выпуска S3-ключа | Проверьте `iam.serviceAccounts.ephemeralAccessKeyAdmin` и политику выпуска эфемерных ключей. |
| `AccessDenied` при чтении, записи или снятии блокировки state | Проверьте имя бакета, доступ аккаунта Terraform к объектам, настройку S3-аутентификации и права KMS. |
| VM создана, `/healthz` с worker не доступен | Проверьте VPC, исходящий доступ worker на TCP 8101, CIDR и IP ноды. В Compute Cloud откройте страницу VM и вывод последовательного порта, чтобы проверить загрузку и cloud-init. |
| `/healthz` отвечает, а поиск получает 401 | Сверьте значение `UBAS_AGENT_NODE_TOKEN` на worker и в GitHub environment. После обновления `.env` пересоздайте worker. |
| Нода отвечает старой ревизией | Проверьте тег `master`, право аккаунта VM на pull и исходящий доступ к registry. Если настроен административный доступ на VM, проверьте `journalctl -u ubas-scraper-node.service`. |

[Получение вывода последовательного порта](https://yandex.cloud/ru/docs/compute/operations/vm-info/get-serial-port-output).

## За что начисляется плата

| Ресурс | Где можно сэкономить |
| --- | --- |
| VM | По умолчанию каждая нода работает постоянно на `standard-v3`, 2 vCPU с гарантией 100% и 4 ГБ RAM. По примеру рублёвых ставок Compute Cloud это около 2 736 ₽ за 720 часов за CPU и RAM одной ноды, плюс диск и возможный трафик. Начните с одной VM и сравните время поисков и долю `search_incomplete` с локальным worker. |
| Диск | На каждую ноду выделяется 20 ГБ `network-ssd`. Диск тарифицируется и при остановленной VM. Если нужен краткий эксперимент, после него примените `node_count=0` и проверьте остаточные диски. Для длительной эксплуатации можно проверить HDD, замерив время холодного запуска и скачивания образа. |
| VPC и NAT | У нод нет публичных IPv4. Один управляемый NAT-шлюз можно использовать для подсети всех нод. Для исходящего трафика через NAT действует бесплатный объём 100 ГБ в месяц, после него применяется тариф VPC. |
| Registry | Используется существующий образ backend. Ноды скачивают его по одному тегу. Хранение общих слоёв в реестре повторно не оплачивается. На дисках нод старые локальные образы могут накапливаться. При частых релизах проверяйте `docker system df` на ноде через настроенный административный доступ. |
| Object Storage | В бакете лежит небольшой файл состояния, его версии и блокировка на время Terraform. Для класса STANDARD первый 1 ГБ хранения в месяц не тарифицируется. Редкие ручные apply обычно укладываются и в бесплатный объём операций, если лимиты ещё доступны. KMS тарифицируется отдельно. |

[Тарифы Compute Cloud](https://yandex.cloud/ru/docs/compute/pricing),
[VPC](https://yandex.cloud/ru/docs/vpc/pricing),
[Container Registry](https://yandex.cloud/ru/docs/container-registry/pricing),
[Object Storage](https://yandex.cloud/ru/docs/storage/pricing) и
[KMS](https://yandex.cloud/ru/docs/kms/pricing).

При устойчивой нехватке скорости сначала проверьте масштабирование с одной
ноды на две на одинаковых сценариях. При низкой загрузке CPU можно отдельно
проверить меньшую гарантированную долю vCPU, сохранив 4 ГБ RAM. Более дешёвая
нода имеет смысл, если задержки и доля незавершённых поисков остаются
приемлемыми. Прерываемые VM могут оборвать активный поиск, поэтому их удобнее
проверять на временном стенде.

### Когда можно обойтись без бакета

- **Управление VM через GitHub Actions.** Текущему workflow нужен постоянный
  Terraform state между запусками. S3 здесь означает API Yandex Object Storage.
  Можно переиспользовать подходящий приватный бакет, выделив неизменный ключ
  state и проверив границы доступа. После первого apply сохраняйте тот же
  bucket и ключ. Пустое состояние не знает о существующих VM.
- **Разовый тест отдельной VM.** Запускайте [обычный Terraform-модуль](../scraper-node/README.md)
  с одной машины и храните локальный state в защищённом месте с резервной
  копией. Для приватного теста задайте существующую подсеть, аккаунт VM,
  `public_ip=false` и CIDR worker. Это отдельный набор ресурсов, им нельзя
  параллельно управлять из production workflow.
- **Текущий worker справляется.** Оставьте `UBAS_AGENT_NODE_URLS` пустым.
  Поиск выполняется внутри worker, поэтому отдельные VM, NAT для нод и бакет
  состояния скрапер-нод вообще не нужны.
