# API как набор тулов для внешнего агента

Агент (LangChain или другой) сам строит маршрут: выбирает хабы, даты и сегменты,
вызывает точечные синхронные ручки и стыкует рейсы по своим правилам.
Планировщик с очередью (`POST /api/v1/queries`) при этом не меняется и
продолжает отдавать готовый маршрут; агентский путь его не использует.

## Ручки

| Тул агента | HTTP | Назначение |
| --- | --- | --- |
| `list_cities` | `GET /api/v1/cities?q=&min_tourism_score=&limit=&offset=` | Найти код IATA по коду или названию |
| `get_city` | `GET /api/v1/cities/{code}` | Профиль: timezone, tourism_score, визы |
| `city_connections` | `GET /api/v1/cities/{code}/connections` | Города с известной прямой связью — кандидаты в хабы |
| `search_offers` | `GET /api/v1/tickets?origin=&destination=&date=&max_segments=&limit=` | Билеты провайдера по одной паре и одной дате |

Все ручки — `GET`, без авторизации и идемпотентные, поэтому их удобно объявлять
инструментами LLM. OpenAPI со схемами доступен на `/openapi.json`.

## Контракты входа

- `origin`, `destination` — три заглавные латинские буквы (IATA-код города).
- `date` — местная дата вылета в ISO (`2027-06-01`). Один вызов — одна дата.
- `max_segments` — 1..4, по умолчанию 1 (только прямые перелёты).
  У провайдера agent.ru год в ссылке отсутствует, поэтому принимается только
  ближайшее будущее вхождение даты.
- `limit` — 1..200; по умолчанию `max_offers_per_query` из PlannerConfig.
- `q` — подстрока кода или названия без учёта регистра; `offset` — пагинация.

## Ответ `search_offers`

`{offers: [...], complete: bool, warnings: [...]}` — ответ провайдера без
фильтров планировщика. У каждого оффера: `offer_id`, `provider`, `segments`
(аэропорты, время, перевозчик, номер рейса), `total_price` (Decimal-строка в RUB,
общая на все сегменты оффера), `unknown_costs`, `checked_baggage_included`,
`baggage_description`, `fetched_at`.

Дубли не схлопываются. `complete=false` и `warnings` означают неполное покрытие
источника, а не отсутствие билетов. Визы, отели и переезды сюда не входят.

## Ошибки

| Код | Причина |
| --- | --- |
| 422 | Неверный код, дата, `max_segments`, `limit`, одинаковые города |
| 502 | Провайдер отклонил запрос (`agent_unsupported_city`, `agent_unsupported_year`, ...) |
| 504 | Провайдер не ответил за `query_timeout_seconds` |
| 503 | Провайдер не сконфигурирован в процессе API (`UBAS_FLIGHT_PROVIDER_FACTORY`) |

## Что агент делает сам

1. Резолвит коды городов через `list_cities` (`q` по названию или коду).
2. Берёт кандидатов в хабы из `city_connections` и `tourism_score` из `get_city`.
3. Вызывает `search_offers` по сегментам с `max_segments=1` и стыкует их:
   не более одной остановки, пересадка в одном аэропорту — любая положительная,
   при смене аэропорта — не меньше двух часов, остановка от 12 часов требует
   `tourism_score >= 60` (временная политика MVP).
4. Показывает известную сумму и отдельно помечает неизвестные компоненты.

Сервер не проверяет въезд и визы, не перепроверяет цену и не возвращает ссылки
на покупку — агент не должен обещать это пользователю.

## Пример тулов на LangChain

```python
import httpx
from langchain_core.tools import tool

BASE_URL = "http://localhost:8000/api/v1"


@tool
async def list_cities(
    q: str | None = None, limit: int = 50, offset: int = 0
) -> list[dict]:
    """Find city IATA codes by code or name substring, best tourism score first."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        response = await client.get(
            "/cities", params={"q": q, "limit": limit, "offset": offset}
        )
        response.raise_for_status()
        return response.json()


@tool
async def city_connections(city_code: str) -> list[str]:
    """Covered cities reachable from this city by known direct links."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30) as client:
        response = await client.get(f"/cities/{city_code}/connections")
        response.raise_for_status()
        return response.json()


@tool
async def search_offers(
    origin: str, destination: str, date: str, max_segments: int = 1, limit: int = 20
) -> dict:
    """Offer tickets for one IATA city pair on one local departure date."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=60) as client:
        response = await client.get(
            "/tickets",
            params={
                "origin": origin,
                "destination": destination,
                "date": date,
                "max_segments": max_segments,
                "limit": limit,
            },
        )
        response.raise_for_status()
        return response.json()


tools = [list_cities, city_connections, search_offers]
```

Таймаут HTTP-клиента должен быть больше `UBAS_PLANNER_CONFIG` →
`query_timeout_seconds`, иначе агент получит 504 раньше сервера и потеряет
причину. Ответы с `complete=false` нужно передавать модели как предупреждение,
а не как «билетов нет».
