import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from urllib.parse import urlencode
from xml.etree import ElementTree

import aiohttp
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PendingPayment, PendingPaymentProvider, SubscriptionSource
from app.db.repositories.events import EventRepository
from app.db.repositories.grants import GrantRepository
from app.db.repositories.pending_payments import PendingPaymentRepository
from app.diagnostics import safe_exception_trace
from app.domain.constants import SUBSCRIPTION_DAYS, SUBSCRIPTION_DESCRIPTION, SUBSCRIPTION_PRICE_RUB
from app.services.course_pass import CoursePassService
from app.services.subscription import PaymentOwnerConflict, SubscriptionService

logger = logging.getLogger(__name__)

# Internal discriminator only. Robokassa receives the numeric pending_payments.id.
COURSE_ORDER_PREFIX = "course:"
ROBOKASSA_PAYMENT_URL = "https://auth.robokassa.ru/Merchant/Index.aspx"
# OpStateExt — официально документированный метод (docs.robokassa.ru/opstate);
# подтверждено живым запросом на активном магазине, что старый "/OpState"
# отдаёт ИДЕНТИЧНУЮ структуру ответа/ошибок — используем задокументированное
# имя на будущее, а не легаси-алиас.
ROBOKASSA_OP_STATE_URL = "https://auth.robokassa.ru/Merchant/WebService/Service.asmx/OpStateExt"

# State/Code из ответа OpStateExt — сверено с официальной документацией
# ПОСЛЕ активации магазина (100 = оплачен полностью, 10 = отменён без
# оплаты, 60 = деньги пришли, но зачисление магазину отклонено и возвращено
# покупателю — тоже FAILED, не просто "отменён", но по сути та же
# невозможность продлить подписку). OpStateExt принципиально не работает
# для тестовых платежей (IsTest=1). В docs/payments.md подтверждён Code=100
# у прежнего платежа. Формат суммы Info/OutSum требует отдельной сверки.
_STATE_CODE_PAID = 100
_STATE_CODE_CANCELLED = 10
_STATE_CODE_REJECTED_AND_REFUNDED = 60

_STATUS_PAID = "paid"
_STATUS_FAILED = "failed"
_STATUS_PENDING = "pending"


class RobokassaAPIError(Exception):
    """Result/Code в ответе OpState — код ошибки самого ЗАПРОСА (неверная
    подпись, конфигурация), не статуса платежа. Пробрасывается, а не
    трактуется как "платёж ещё не оплачен" — иначе неверный пароль
    выглядел бы как вечно висящий pending, а не как заметная ошибка."""

    def __init__(self, code: int, description: str) -> None:
        self.code = code
        self.description = description
        super().__init__(f"Robokassa OpState error {code}: {description}")


class RobokassaClientProtocol(Protocol):
    """Форма, против которой тестируется RobokassaService — фейковая
    реализация в тестах, без обращения к реальному Robokassa API."""

    def build_payment_url(self, *, out_sum: str, inv_id: int, description: str) -> str: ...

    async def get_operation_state(self, inv_id: int, *, expected_rub: int | None) -> str: ...


class RobokassaClient:
    """Тонкая обёртка над Робокассой — без бизнес-логики, только протокол.

    Здесь нет серверного "создания заказа" — ссылка на оплату строится
    локально (подпись MD5 + query-параметры), сеть нужна только для
    проверки статуса (OpState). Работаем по опросу (пуловая архитектура),
    не по вебхуку — без домена/HTTPS у бота принять входящий колбэк негде."""

    def __init__(self, *, merchant_login: str, password_1: str, password_2: str) -> None:
        self._merchant_login = merchant_login
        self._password_1 = password_1
        self._password_2 = password_2

    def build_payment_url(self, *, out_sum: str, inv_id: int, description: str) -> str:
        signature = _signature(self._merchant_login, out_sum, str(inv_id), self._password_1)
        params = {
            "MerchantLogin": self._merchant_login,
            "OutSum": out_sum,
            "InvId": str(inv_id),
            "Description": description,
            "SignatureValue": signature,
        }
        return f"{ROBOKASSA_PAYMENT_URL}?{urlencode(params)}"

    def _op_state_params(self, inv_id: int) -> dict[str, str]:
        # OpStateExt подписывается ПАРОЛЕМ №2, не №1 (в отличие от ссылки
        # оплаты) — подтверждено живым запросом: подпись с password_1
        # отдавала Result/Code=1 "Неверная цифровая подпись запроса",
        # ровно как задокументировано для формулы MerchantLogin:InvId:Пароль#2.
        # Вынесено из get_operation_state отдельным методом ради теста без
        # реального сетевого вызова (тот же приём, что build_payment_url).
        signature = _signature(self._merchant_login, str(inv_id), self._password_2)
        return {"MerchantLogin": self._merchant_login, "InvoiceID": str(inv_id), "Signature": signature}

    async def get_operation_state(self, inv_id: int, *, expected_rub: int | None = None) -> str:
        params = self._op_state_params(inv_id)
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http,
            http.get(ROBOKASSA_OP_STATE_URL, params=params) as response,
        ):
            response.raise_for_status()
            body = await response.text()
        return _parse_operation_state(body, expected_rub=expected_rub)


def _signature(*parts: str) -> str:
    return hashlib.md5(":".join(parts).encode("utf-8")).hexdigest()


def _local_tag(element: ElementTree.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child(element: ElementTree.Element, tag_name: str) -> ElementTree.Element | None:
    matches = [child for child in element if _local_tag(child) == tag_name]
    if len(matches) > 1:
        raise RobokassaAPIError(-1, f"Ambiguous {tag_name} in OpState")
    return matches[0] if matches else None


def _code(section: ElementTree.Element | None) -> int:
    node = _child(section, "Code") if section is not None else None
    if node is None or len(node) or not re.fullmatch(r"-?[0-9]+", (node.text or "").strip()):
        raise RobokassaAPIError(-1, "Missing or invalid code in OpState")
    return int(node.text)


def _parse_operation_state(xml_text: str, *, expected_rub: int | None = None) -> str:
    root = ElementTree.fromstring(xml_text)

    result = _child(root, "Result")
    result_code = _code(result)
    if result_code != 0:
        description_el = _child(result, "Description") if result is not None else None
        description = description_el.text if description_el is not None else ""
        raise RobokassaAPIError(result_code, description or "")

    code = _code(_child(root, "State"))

    if code == _STATE_CODE_PAID:
        # Legacy orders do not store a price. Never guess it from today's tariff.
        if expected_rub is not None:
            info = _child(root, "Info")
            amount = _child(info, "OutSum") if info is not None else None
            # Require exactly one merchant amount, in Info. Never settle a
            # second (possibly conflicting) OutSum elsewhere in the response.
            if sum(_local_tag(node) == "OutSum" for node in root.iter()) != 1:
                raise RobokassaAPIError(-1, "Missing or ambiguous payment amount")
            # Decimal accepts exponents and digit separators. Require one plain decimal.
            value = (amount.text or "").strip() if amount is not None and len(amount) == 0 else ""
            if not re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", value):
                raise RobokassaAPIError(-1, "Invalid payment amount")
            if expected_rub <= 0 or Decimal(value) != expected_rub:
                raise RobokassaAPIError(-1, "Order and payment amounts differ")
        return _STATUS_PAID
    if code in (_STATE_CODE_CANCELLED, _STATE_CODE_REJECTED_AND_REFUNDED):
        return _STATUS_FAILED
    return _STATUS_PENDING


def _order_details(order: PendingPayment) -> tuple[int, str, str, int | None, int]:
    return order.user_id, order.provider, order.external_order_id, order.amount_rub, order.days


class RobokassaService:
    """Оркестрация: create_payment_link() создаёт запись в pending_payments,
    sync_pending_payments() (вызывается воркером) опрашивает OpState и
    продлевает подписку при оплате."""

    def __init__(self, session: AsyncSession, client: RobokassaClientProtocol) -> None:
        self._session = session
        self._pending_payments = PendingPaymentRepository(session)
        self._subscriptions = SubscriptionService(session)
        self._client = client

    async def create_payment_link(
        self,
        user_id: int,
        *,
        amount_rub: int = SUBSCRIPTION_PRICE_RUB,
        days: int = SUBSCRIPTION_DAYS,
        description: str = SUBSCRIPTION_DESCRIPTION,
    ) -> str:
        # amount_rub/days/description параметризованы ради диагностического
        # платежа на 1₽ (app/bot/handlers/admin.py, ADMIN_TEST_PAYMENT_
        # AMOUNT_RUB) — та же ссылка и тот же путь подтверждения
        # (sync_pending_payments), что и у обычной подписки, значения по
        # умолчанию не меняют поведение существующего вызова из
        # subscription.py.
        #
        # InvId у Робокассы обязан быть уникальным числом — вместо
        # отдельного счётчика используем id самой записи pending_payments
        # (её ещё не существует в момент вызова build_payment_url, поэтому
        # сначала создаём с плейсхолдером, потом дописываем настоящий id).
        payment = await self._pending_payments.create(
            user_id=user_id, provider=PendingPaymentProvider.ROBOKASSA, external_order_id="", days=days,
            amount_rub=amount_rub,
        )
        await self._pending_payments.set_external_order_id(payment.id, str(payment.id))
        return self._client.build_payment_url(
            out_sum=f"{amount_rub:.2f}", inv_id=payment.id, description=description,
        )

    async def course_link(self, user_id: int, pending: PendingPayment | None) -> str:
        """Only for the standalone shop after checking access under the user lock."""
        if pending is None:
            pending = await self._pending_payments.create(
                user_id=user_id, provider=PendingPaymentProvider.ROBOKASSA, external_order_id="",
                days=SUBSCRIPTION_DAYS, amount_rub=SUBSCRIPTION_PRICE_RUB,
            )
            await self._pending_payments.set_external_order_id(
                pending.id, f"{COURSE_ORDER_PREFIX}{pending.id}"
            )
            await EventRepository(self._session).create(
                user_id=user_id, event_type="course_rub_invoice_issued",
                payload={"provider": "robokassa", "amount_rub": pending.amount_rub, "order_id": pending.id},
            )
        elif (
            pending.user_id != user_id
            or pending.external_order_id != f"{COURSE_ORDER_PREFIX}{pending.id}"
            or pending.amount_rub != SUBSCRIPTION_PRICE_RUB
            or pending.days != SUBSCRIPTION_DAYS
        ):
            raise ValueError("Incompatible pending order")
        return self._client.build_payment_url(
            out_sum=f"{pending.amount_rub:.2f}", inv_id=pending.id,
            description=f"Турникмэн · {pending.days} дней тренировок",
        )

    async def sync_pending_payments(
        self,
        *,
        now: datetime,
        on_confirmed: Callable[[PendingPayment], Awaitable[None]] | None = None,
    ) -> int:
        """Опрашивает все pending-заказы Робокассы. Возвращает число
        подтверждённых за этот проход (для лога воркера).

        Ошибка запроса (RobokassaAPIError) или сети по ОДНОМУ платежу не
        должна останавливать проверку остальных в этом же проходе —
        ловим и логируем, платёж останется pending и проверится снова
        на следующем цикле."""
        confirmed = 0
        for payment in await self._pending_payments.list_pending(PendingPaymentProvider.ROBOKASSA):
            checked = _order_details(payment)
            try:
                course = payment.external_order_id.startswith(COURSE_ORDER_PREFIX)
                invoice_id = payment.external_order_id.removeprefix(COURSE_ORDER_PREFIX)
                if invoice_id != str(payment.id) or payment.days <= 0:
                    raise ValueError("Invalid order")
                if payment.amount_rub is not None and payment.amount_rub <= 0:
                    raise ValueError("Invalid order amount")
                if course and (payment.amount_rub is None or payment.days != SUBSCRIPTION_DAYS):
                    raise ValueError("Invalid course order")
                status = await self._client.get_operation_state(
                    payment.id, expected_rub=payment.amount_rub
                )
            except (RobokassaAPIError, aiohttp.ClientError, TimeoutError, ValueError, ElementTree.ParseError) as exception:
                logger.warning("robokassa: status check failed; %s", safe_exception_trace(exception))
                continue
            if status not in (_STATUS_PAID, _STATUS_FAILED):
                continue
            try:
                # A conflicting receipt stays pending for reconciliation. Roll back only
                # this order, without expiring the remaining rows loaded for the poll.
                async with self._session.begin_nested():
                    order = await self._pending_payments.pending_for_update(payment.id)
                    # populate_existing refreshes the same ORM object. Apply the result only
                    # to the owner, reference and terms we saw before the provider call.
                    if order is not None and _order_details(order) != checked:
                        logger.error("robokassa: order changed during poll, reconciliation required")
                        order = None
                    if order is not None:
                        if status == _STATUS_FAILED:
                            await self._pending_payments.mark_failed(order.id, resolved_at=now)
                        else:
                            await self._credit(order, now=now, course=course, invoice_id=invoice_id)
            except PaymentOwnerConflict:
                logger.error("robokassa: payment owner conflict, reconciliation required")
                continue
            if order is None or status == _STATUS_FAILED:
                await self._session.commit()
                continue
            # A later order or a Telegram failure must not roll back this payment.
            await self._session.commit()
            confirmed += 1
            if on_confirmed is not None:
                await on_confirmed(order)
        return confirmed

    async def _credit(
        self, order: PendingPayment, *, now: datetime, course: bool, invoice_id: str
    ) -> None:
        if course:
            await CoursePassService(self._session).grant(
                order.user_id, now=now, source=SubscriptionSource.ROBOKASSA,
                payment_reference=invoice_id,
            )
            await EventRepository(self._session).create(
                user_id=order.user_id, event_type="course_invoice_paid",
                payload={"provider": "robokassa", "amount_rub": order.amount_rub, "order_id": order.id},
            )
        else:
            await self._subscriptions.extend(
                order.user_id,
                now=now,
                days=order.days,
                source=SubscriptionSource.ROBOKASSA,
                payment_reference=order.external_order_id,
            )
        await GrantRepository(self._session).mark_paid(order.user_id, now=now)
        await self._pending_payments.mark_confirmed(order.id, resolved_at=now)
