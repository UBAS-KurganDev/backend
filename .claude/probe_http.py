import asyncio
import datetime

import httpx

from ubas_backend.agent_scraper.http_transport import BASE, SITE_HASH


async def main() -> None:
    async with httpx.AsyncClient(timeout=20) as c:
        try:
            r = await c.get(
                f"{BASE}/api/login/b2c/{SITE_HASH}",
                params={"tz": "Asia/Yekaterinburg", "locale": "ru", "currency": "RUB"},
            )
            print("login", r.status_code, r.text[:200])
        except Exception as e:  # noqa: BLE001
            print("login exc", type(e).__name__, str(e)[:300])
    print(datetime.date.today())


asyncio.run(main())
