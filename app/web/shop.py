"""Independent storefront ASGI entry point. Never mounted on the Telegram Mini App."""

import hashlib
import hmac
import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import settings
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.db.repositories.users import UserRepository
from app.domain.constants import SUBSCRIPTION_PRICE_RUB
from app.services.course_shop import checkout
from app.services.robokassa import COURSE_ORDER_PREFIX, RobokassaClient
from app.web.db import get_session
from app.web.private_errors import PrivateErrorMiddleware
from app.web.rate_limit import TokenBucketLimiter

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(PrivateErrorMiddleware)
_limiter = TokenBucketLimiter(capacity=12, refill_per_second=0.2)
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "strict-origin",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; connect-src 'self'",
}


def _shop_host(request: Request) -> None:
    origin = settings.shop_origin
    try:
        mini_host = (urlsplit(settings.mini_app_url).hostname or "").rstrip(".")
    except ValueError:
        raise HTTPException(404) from None
    if (
        not origin
        or urlsplit(origin).hostname == mini_host
        or request.headers.get("host", "").lower() != urlsplit(origin).netloc
        or not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", settings.bot_username.lstrip("@"))
        or not settings.bot_token.strip()
    ):
        raise HTTPException(404)


def _enabled(request: Request) -> None:
    _shop_host(request)
    if (
        not settings.paid_course_enabled
        or settings.course_sales_paused
        or not settings.course_documents_ready
        or not settings.course_audience_configured
        or not settings.robokassa_available
    ):
        raise HTTPException(404)


def _identity(data: object, now: datetime) -> tuple[int, datetime]:
    """Telegram Login Widget signature, distinct from WebApp initData."""
    invalid = HTTPException(401, "Войди через Telegram ещё раз.")
    fields = {"id", "first_name", "last_name", "username", "photo_url", "auth_date", "hash"}
    if not isinstance(data, dict) or not data.keys() <= fields:
        raise invalid
    if any(type(v) not in (str, int) or "\n" in str(v) or "\r" in str(v) for v in data.values()):
        raise invalid
    supplied = data.get("hash")
    if not isinstance(supplied, str) or not re.fullmatch("[0-9a-f]{64}", supplied):
        raise invalid
    check = "\n".join(f"{key}={data[key]}" for key in sorted(data) if key != "hash")
    secret = hashlib.sha256(settings.bot_token.encode()).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied, expected):
        raise invalid
    uid, stamp = data.get("id"), data.get("auth_date")
    if type(uid) is not int or not 0 < uid < 2**63 or type(stamp) is not int:
        raise invalid
    if not 0 <= now.timestamp() - stamp <= 300:
        raise invalid
    return uid, datetime.fromtimestamp(stamp, UTC)


@app.get("/health", dependencies=[Depends(_enabled)])
async def health() -> dict[str, str]:
    """Configuration and process only, not a payment provider check."""
    return {"status": "ok"}


@app.get("/return", dependencies=[Depends(_shop_host)])
@app.get("/", dependencies=[Depends(_enabled)])
async def shop() -> HTMLResponse:
    template = Path(__file__).with_name("shop.html").read_text(encoding="utf-8")
    page = template.replace("__PRICE__", str(SUBSCRIPTION_PRICE_RUB)).replace(
        "__BOT__", settings.bot_username.lstrip("@")
    )
    if settings.course_documents_ready:
        documents = (
            f'Продавец — {html.escape(settings.course_seller)}. '
            f'<a href="{settings.course_offer_url}" target="_blank" rel="noopener noreferrer">'
            'Оферта, чек и возврат</a> · '
            f'<a href="{settings.course_privacy_url}" target="_blank" rel="noopener noreferrer">'
            'Обработка данных</a>'
        )
    else:
        documents = ""
    return HTMLResponse(page.replace("<!-- documents -->", documents), headers=_HEADERS)


async def _login(request: Request, field: str) -> tuple[int, datetime, datetime, object]:
    if request.headers.get("origin", "").lower() != settings.shop_origin:
        raise HTTPException(403)
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 8192:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(400) from None
    if not isinstance(payload, dict) or not payload.keys() <= {"login", field}:
        raise HTTPException(400)
    now = datetime.now(UTC)
    uid, authenticated_at = _identity(payload.get("login"), now)
    if _limiter.acquire(uid):
        raise HTTPException(429)
    return uid, authenticated_at, now, payload.get(field)


@app.post("/status", dependencies=[Depends(_shop_host)])
async def payment_status(request: Request, session=Depends(get_session, scope="function")) -> JSONResponse:
    """A provider redirect is not a receipt. Read only the signed-in buyer's own order."""
    uid, _, _, invoice = await _login(request, "invoice")
    if invoice is not None and (
        not isinstance(invoice, str)
        or not re.fullmatch("[1-9][0-9]{0,18}", invoice)
        or int(invoice) >= 2**63
    ):
        raise HTTPException(400)
    user = await UserRepository(session).get_by_telegram_id(uid)
    state = None
    if user:
        state = await PendingPaymentRepository(session).course_order_status(
            user.id, prefix=COURSE_ORDER_PREFIX, invoice_id=int(invoice) if invoice else None,
        )
    return JSONResponse({"state": state.value if state else "unknown"}, headers=_HEADERS)


@app.post("/checkout", dependencies=[Depends(_enabled)])
async def order(request: Request, session=Depends(get_session, scope="function")) -> JSONResponse:
    uid, authenticated_at, now, action = await _login(request, "action")
    if not settings.course_sales_allowed(uid):
        raise HTTPException(403, "Sales are limited to the pilot group")
    client = RobokassaClient(
        merchant_login=settings.robokassa_merchant_login,
        password_1=settings.robokassa_password_1,
        password_2=settings.robokassa_password_2,
    )
    quote = await checkout(
        session, client, telegram_id=uid, authenticated_at=authenticated_at,
        now=now, action=action, source=request.query_params.get("source"),
    )
    return JSONResponse(
        {"terms": quote.terms, "action": quote.action, "url": quote.url}, headers=_HEADERS,
    )
