import os
import aiohttp
from dotenv import load_dotenv

load_dotenv()

PAYINAJA_BASE_URL = os.getenv("PAYINAJA_BASE_URL", "https://payinaja.com").rstrip("/")
PAYINAJA_API_KEY = os.getenv("PAYINAJA_API_KEY", "")


class PayinajaClient:
    def __init__(self, base_url: str = PAYINAJA_BASE_URL, api_key: str = PAYINAJA_API_KEY, timeout: int = 20):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def create_qris(self, amount: int, reference_id: str, customer_name: str = "Customer") -> dict:
        payload = {
            "amount": int(amount),
            "reference_id": reference_id,
            "customer_name": customer_name,
        }
        endpoints = ["/api/v1/qris/create2", "/api/v1/qris/create"]

        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            last_data = {}
            last_status = 0
            for ep in endpoints:
                async with session.post(f"{self.base_url}{ep}", headers=self._headers(), json=payload) as resp:
                    last_status = resp.status
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        text = await resp.text()
                        data = {"success": False, "message": text}
                    last_data = data
                    if resp.status == 200 and data.get("success") is not False:
                        return {"ok": True, "http_status": resp.status, "endpoint": ep, "data": data}
                    if resp.status != 404:
                        break
            return {"ok": False, "http_status": last_status, "data": last_data}

    async def get_transaction(self, trx_id: str) -> dict:
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.get(
                f"{self.base_url}/api/v1/transaction/{trx_id}",
                headers={"x-api-key": self.api_key, "Accept": "application/json"},
            ) as resp:
                data = await resp.json(content_type=None)
                return {"http_status": resp.status, "data": data}

    async def cancel_transaction(self, trx_id: str) -> dict:
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(
                f"{self.base_url}/api/v1/transaction/{trx_id}/cancel",
                headers={"x-api-key": self.api_key, "Accept": "application/json"},
            ) as resp:
                data = await resp.json(content_type=None)
                return {"http_status": resp.status, "data": data}


def extract_qris_info(create_resp: dict) -> dict:
    raw = create_resp.get("data") or {}
    d = raw.get("data") if isinstance(raw.get("data"), dict) else raw

    trx_id = (
        d.get("trx_id")
        or d.get("payinaja_trx_id")
        or d.get("id")
        or ""
    )
    qr_string = (
        d.get("qr_string")
        or d.get("qris_string")
        or d.get("qr_content")
        or d.get("emv")
        or ""
    )
    qr_url = (
        d.get("qr_url")
        or d.get("qris_image_url")
        or d.get("qris_url")
        or d.get("qr_image")
        or d.get("payment_url")
        or d.get("checkout_url")
        or ""
    )
    total_amount = d.get("total_amount") or d.get("amount") or 0

    return {
        "trx_id": str(trx_id),
        "qr_string": str(qr_string),
        "qr_url": str(qr_url),
        "total_amount": total_amount,
    }
